"""Transactional service layer for the authenticated Studio render bridge."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from ergonaut.apps.bots.models import (
    StudioBridgeArtifact,
    StudioBridgeAuditEvent,
    StudioBridgeClosure,
    StudioBridgeIntent,
    StudioBridgeJob,
    StudioBridgeQueueBinding,
)
from ergonaut.studio_bridge import intake, kinds
from ergonaut.studio_bridge.artifacts import (
    ARTIFACT_KIND_SYNTHETIC_FIXTURE,
    ARTIFACT_KIND_VERIFIED_RENDER,
    VerifiedArtifactBytes,
    infer_content_type,
    verify_artifact_file,
)
from ergonaut.studio_bridge.config import (
    MAX_ATTEMPTS_HARD_CAP,
    MAX_IN_FLIGHT_HARD_CAP,
    MAX_INTENTS_HARD_CAP,
    BridgeError,
    BridgeRuntimeConfig,
    VerifiedCredential,
    is_valid_sha256,
)
from ergonaut.studio_bridge.policy_seam import (
    VerifiedBridgeActor,
    resolve_verified_actor,
)
from ergonaut.studio_bridge.queue_adapter import (
    FREE_COST_BASIS,
    RECONCILIATION_STATES,
    RenderQueueAdapter,
    get_queue_adapter,
)
from ergonaut.studio_bridge.queue_ids import queue_intent_id
from ergonaut.studio_bridge.transport import record_replay_nonce

log = logging.getLogger(__name__)

ROUTE_PROVIDER = kinds.KIND_SPECS[kinds.IMAGE].route_provider
ROUTE_MODEL = kinds.KIND_SPECS[kinds.IMAGE].route_model
ALLOWED_ASPECTS = frozenset({"1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9"})
ALLOWED_MEGAPIXELS = frozenset({"", "1", "2"})
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
INFLIGHT_QUEUE_STATES = frozenset(
    {
        "claiming",
        "claimed",
        "reserving",
        "reserved",
        "dispatching",
        "submitting",
        "submitted",
        "running",
        "downloading",
        "observing",
        "output_verified",
        "settling",
        "cancel_requested",
    }
)


@dataclass(frozen=True)
class NormalizedIntent:
    position: int
    intent_id: str
    shot: str
    revision: int
    attempt: int
    prompt: str
    aspect_ratio: str
    megapixels: str
    expand_prompt: bool
    seed: int
    fingerprint: str
    kind: str = kinds.IMAGE
    spec: dict[str, Any] = field(default_factory=dict)

    def queue_item(
        self, *, storytime_project: str, episode: str, job_label: str = "", first_frame: str = ""
    ) -> dict[str, Any]:
        if self.kind == kinds.VIDEO:
            route = kinds.spec_for(kinds.VIDEO)
            return {
                "intent_id": queue_intent_id(self.intent_id),
                "project": storytime_project,
                "episode": episode,
                "shot": self.shot,
                "revision": self.revision,
                "attempt": self.attempt,
                "provider": route.route_provider,
                "model": route.route_model,
                "prompt": self.prompt,
                "seconds": kinds.VIDEO_SECONDS,
                "aspect_ratio": kinds.VIDEO_ASPECT,
                "speed": self.spec["speed"],
                "first_frame": first_frame,
                "first_frame_sha256": self.spec["first_frame_sha256"],
                "job": job_label,
            }
        if self.kind == kinds.SPEECH:
            route = kinds.spec_for(kinds.SPEECH)
            item = {
                "intent_id": queue_intent_id(self.intent_id),
                "project": storytime_project,
                "episode": episode,
                "revision": self.revision,
                "attempt": self.attempt,
                "provider": route.route_provider,
                "model": route.route_model,
                "text": self.prompt,
                "language": self.spec["language"],
                "seed": self.seed,
            }
            if self.spec["voice"]:
                item["voice"] = self.spec["voice"]
                if self.spec["instruct"]:
                    item["instruct"] = self.spec["instruct"]
            else:
                item["voice_description"] = self.spec["voice_description"]
            return item
        params: dict[str, Any] = {
            "aspect_ratio": self.aspect_ratio,
            "expand_prompt": self.expand_prompt,
            "seed": self.seed,
        }
        if self.megapixels:
            params["megapixels"] = self.megapixels
        return {
            "intent_id": queue_intent_id(self.intent_id),
            "project": storytime_project,
            "episode": episode,
            "shot": self.shot,
            "revision": self.revision,
            "attempt": self.attempt,
            "provider": ROUTE_PROVIDER,
            "model": ROUTE_MODEL,
            "prompt": self.prompt,
            "params": params,
            "references": [],
        }


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _validate_id(value: str, *, field: str, max_len: int) -> str:
    if not isinstance(value, str) or not value or len(value) > max_len or not SAFE_ID_RE.fullmatch(value):
        raise BridgeError(400, "invalid_input", f"{field} must match [A-Za-z0-9][A-Za-z0-9_.-]* (max {max_len})")
    if value in (".", ".."):
        raise BridgeError(400, "invalid_input", f"{field} is invalid")
    return value


def record_audit(
    *,
    operation: str,
    outcome: str,
    reason_code: str = "",
    detail: str = "",
    credential: VerifiedCredential | None = None,
    studio_account_id: str = "",
    mapped_telegram_user_id: int | None = None,
    mapped_role: str = "",
    studio_project_id: str = "",
    job: StudioBridgeJob | None = None,
) -> None:
    StudioBridgeAuditEvent.objects.create(
        job=job,
        service_id=credential.service_id if credential else "",
        credential_slot=credential.slot if credential else "",
        credential_fingerprint=credential.fingerprint if credential else "",
        studio_account_id=studio_account_id[:128],
        mapped_telegram_user_id=mapped_telegram_user_id,
        mapped_role=mapped_role[:64],
        studio_project_id=studio_project_id[:128],
        operation=operation[:32],
        outcome=outcome[:32],
        reason_code=reason_code[:64],
        detail=detail[:500],
    )


def normalize_intents(
    raw_intents: list[dict[str, Any]],
    *,
    max_intents: int,
    max_attempts: int,
) -> list[NormalizedIntent]:
    if not isinstance(raw_intents, list) or not 1 <= len(raw_intents) <= min(max_intents, MAX_INTENTS_HARD_CAP):
        raise BridgeError(
            400,
            "invalid_intent_count",
            f"Submit request must contain between 1 and {min(max_intents, MAX_INTENTS_HARD_CAP)} executable intents",
        )
    seen_ids: set[str] = set()
    normalized: list[NormalizedIntent] = []
    for pos, raw in enumerate(raw_intents):
        if raw.get("kind") not in (None, kinds.IMAGE):
            raise BridgeError(400, "mixed_kinds_rejected", "A submit must contain exactly one kind of intent")
        intent_id = _validate_id(raw["intent_id"], field="intent_id", max_len=64)
        if intent_id in seen_ids:
            raise BridgeError(400, "duplicate_intent_id", f"Duplicate intent_id {intent_id!r} in submit batch")
        seen_ids.add(intent_id)

        shot = _validate_id(raw.get("shot") or intent_id, field="shot", max_len=80)
        revision = raw.get("revision", 1)
        attempt = raw.get("attempt", 1)
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise BridgeError(400, "invalid_input", "intent revision must be a positive integer")
        if isinstance(attempt, bool) or not isinstance(attempt, int) or not 1 <= attempt <= max_attempts:
            raise BridgeError(400, "invalid_input", f"intent attempt must be between 1 and {max_attempts}")

        prompt = str(raw.get("prompt") or "").strip()
        if not prompt or len(prompt) > 8000:
            raise BridgeError(400, "invalid_input", "intent prompt is required and must be at most 8000 characters")

        aspect_ratio = str(raw.get("aspect_ratio") or "16:9").strip()
        if aspect_ratio not in ALLOWED_ASPECTS:
            raise BridgeError(400, "invalid_input", f"Unsupported aspect_ratio {aspect_ratio!r}")

        megapixels = str(raw.get("megapixels") or "").strip()
        if megapixels not in ALLOWED_MEGAPIXELS:
            raise BridgeError(400, "invalid_input", f"Unsupported megapixels {megapixels!r}")

        expand_prompt = raw.get("expand_prompt", False)
        if not isinstance(expand_prompt, bool):
            raise BridgeError(400, "invalid_input", "expand_prompt must be a boolean")

        raw_seed = raw.get("seed")
        if raw_seed is None:
            seed = int(hashlib.sha256(intent_id.encode("utf-8")).hexdigest()[:8], 16)
        else:
            if isinstance(raw_seed, bool) or not isinstance(raw_seed, int) or not 0 <= raw_seed <= 0xFFFFFFFF:
                raise BridgeError(400, "invalid_input", "seed must be an integer between 0 and 4294967295")
            seed = raw_seed

        canonical_req = {
            "provider": ROUTE_PROVIDER,
            "model": ROUTE_MODEL,
            "prompt": prompt,
            "params": {
                "aspect_ratio": aspect_ratio,
                "megapixels": megapixels,
                "expand_prompt": expand_prompt,
                "seed": seed,
            },
            "references": [],
        }
        fingerprint = hashlib.sha256(canonical_json(canonical_req).encode("utf-8")).hexdigest()
        normalized.append(
            NormalizedIntent(
                position=pos,
                intent_id=intent_id,
                shot=shot,
                revision=revision,
                attempt=attempt,
                prompt=prompt,
                aspect_ratio=aspect_ratio,
                megapixels=megapixels,
                expand_prompt=expand_prompt,
                seed=seed,
                fingerprint=fingerprint,
            )
        )
    return normalized


_VOICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_LANG_RE = re.compile(r"^(auto|[a-z]{2,3}(-[A-Za-z]{2,4})?)$")


def _kind_fingerprint(kind: str, canonical_req: dict[str, Any]) -> str:
    """Kind-bound request fingerprint: the kind and fixed route are part of the hashed bytes."""
    return hashlib.sha256(canonical_json({"kind": kind, **canonical_req}).encode("utf-8")).hexdigest()


def _common_intent_fields(raw: dict[str, Any], *, kind: str, seen_ids: set[str], max_attempts: int):
    declared = raw.get("kind")
    if declared is not None and declared != kind:
        raise BridgeError(400, "mixed_kinds_rejected", "A submit must contain exactly one kind of intent")
    intent_id = _validate_id(raw["intent_id"], field="intent_id", max_len=64)
    if intent_id in seen_ids:
        raise BridgeError(400, "duplicate_intent_id", f"Duplicate intent_id {intent_id!r} in submit batch")
    seen_ids.add(intent_id)
    shot = _validate_id(raw.get("shot") or intent_id, field="shot", max_len=80)
    revision = raw.get("revision", 1)
    attempt = raw.get("attempt", 1)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise BridgeError(400, "invalid_input", "intent revision must be a positive integer")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or not 1 <= attempt <= max_attempts:
        raise BridgeError(400, "invalid_input", f"intent attempt must be between 1 and {max_attempts}")
    return intent_id, shot, revision, attempt


def _derived_seed(intent_id: str, raw_seed: Any) -> int:
    if raw_seed is None:
        return int(hashlib.sha256(intent_id.encode("utf-8")).hexdigest()[:8], 16)
    if isinstance(raw_seed, bool) or not isinstance(raw_seed, int) or not 0 <= raw_seed <= 0xFFFFFFFF:
        raise BridgeError(400, "invalid_input", "seed must be an integer between 0 and 4294967295")
    return raw_seed


def normalize_video_intents(
    raw_intents: list[dict[str, Any]], *, max_intents: int, max_attempts: int, max_seconds: int = kinds.VIDEO_SECONDS
) -> list[NormalizedIntent]:
    """Video: fixed 5s 9:16 recipe, speed enum (default turbo), no seed, source first frame required."""
    cap = min(max_intents, kinds.MAX_INTENTS_HARD[kinds.VIDEO])
    if not isinstance(raw_intents, list) or not 1 <= len(raw_intents) <= cap:
        raise BridgeError(400, "invalid_intent_count", f"Video submit must contain between 1 and {cap} intents")
    if max_seconds < kinds.VIDEO_SECONDS:
        raise BridgeError(400, "invalid_input", "Project policy max_video_seconds is below the fixed 5s video recipe")
    route = kinds.spec_for(kinds.VIDEO)
    seen: set[str] = set()
    out: list[NormalizedIntent] = []
    for pos, raw in enumerate(raw_intents):
        if set(raw) - {
            "kind",
            "intent_id",
            "shot",
            "revision",
            "attempt",
            "prompt",
            "speed",
            "first_frame_artifact_id",
            "first_frame_sha256",
        }:
            raise BridgeError(400, "invalid_input", "Video intents accept only the fixed video recipe fields")
        intent_id, shot, revision, attempt = _common_intent_fields(
            raw, kind=kinds.VIDEO, seen_ids=seen, max_attempts=max_attempts
        )
        prompt = str(raw.get("prompt") or "").strip()
        if not prompt or len(prompt) > kinds.VIDEO_MAX_PROMPT_CHARS:
            raise BridgeError(400, "invalid_input", f"video prompt must be 1-{kinds.VIDEO_MAX_PROMPT_CHARS} characters")
        speed = raw.get("speed") or kinds.VIDEO_DEFAULT_SPEED
        if speed not in kinds.VIDEO_SPEEDS:
            raise BridgeError(400, "invalid_input", f"Unsupported video speed {speed!r}")
        try:
            frame_id = str(uuid.UUID(str(raw.get("first_frame_artifact_id") or "")))
        except ValueError:
            raise BridgeError(
                400, "source_artifact_invalid", "first_frame_artifact_id must be a bridge artifact id"
            ) from None
        frame_sha = str(raw.get("first_frame_sha256") or "").strip()
        if not is_valid_sha256(frame_sha):
            raise BridgeError(400, "invalid_input", "first_frame_sha256 must be a 64-character lowercase hex SHA-256")
        spec = {"speed": speed, "first_frame_artifact_id": frame_id, "first_frame_sha256": frame_sha}
        fingerprint = _kind_fingerprint(
            kinds.VIDEO,
            {
                "provider": route.route_provider,
                "model": route.route_model,
                "prompt": prompt,
                "params": {"seconds": kinds.VIDEO_SECONDS, "aspect_ratio": kinds.VIDEO_ASPECT, "speed": speed},
                "first_frame": {"artifact_id": frame_id, "sha256": frame_sha},
            },
        )
        out.append(
            NormalizedIntent(
                position=pos,
                intent_id=intent_id,
                shot=shot,
                revision=revision,
                attempt=attempt,
                prompt=prompt,
                aspect_ratio=kinds.VIDEO_ASPECT,
                megapixels="",
                expand_prompt=False,
                seed=0,
                fingerprint=fingerprint,
                kind=kinds.VIDEO,
                spec=spec,
            )
        )
    return out


def normalize_speech_intents(
    raw_intents: list[dict[str, Any]], *, max_intents: int, max_attempts: int, max_chars: int = 2000
) -> list[NormalizedIntent]:
    """Speech: text, exactly one voice mode, language and seed."""
    cap = min(max_intents, kinds.MAX_INTENTS_HARD[kinds.SPEECH])
    if not isinstance(raw_intents, list) or not 1 <= len(raw_intents) <= cap:
        raise BridgeError(400, "invalid_intent_count", f"Speech submit must contain between 1 and {cap} intents")
    route = kinds.spec_for(kinds.SPEECH)
    text_cap = min(max_chars, kinds.SPEECH_MAX_TEXT_CHARS)
    seen: set[str] = set()
    out: list[NormalizedIntent] = []
    for pos, raw in enumerate(raw_intents):
        if set(raw) - {
            "kind",
            "intent_id",
            "shot",
            "revision",
            "attempt",
            "text",
            "voice",
            "instruct",
            "voice_description",
            "language",
            "seed",
        }:
            raise BridgeError(400, "invalid_input", "Speech intents accept only text, voice, language and seed fields")
        intent_id, shot, revision, attempt = _common_intent_fields(
            raw, kind=kinds.SPEECH, seen_ids=seen, max_attempts=max_attempts
        )
        text = str(raw.get("text") or "").strip()
        if not text or len(text) > text_cap:
            raise BridgeError(400, "invalid_input", f"speech text must be 1-{text_cap} characters")
        voice = str(raw.get("voice") or "").strip()
        instruct = str(raw.get("instruct") or "").strip()
        description = str(raw.get("voice_description") or "").strip()
        if bool(voice) == bool(description) or (instruct and not voice):
            raise BridgeError(
                400,
                "invalid_voice_mode",
                "Exactly one voice mode is required: voice (with optional instruct) or voice_description",
            )
        if voice and not _VOICE_RE.fullmatch(voice):
            raise BridgeError(400, "invalid_input", "voice must be a preset name")
        if (
            len(instruct) > kinds.SPEECH_MAX_INSTRUCT_CHARS
            or len(description) > kinds.SPEECH_MAX_VOICE_DESCRIPTION_CHARS
        ):
            raise BridgeError(400, "invalid_input", "voice instruct/description is too long")
        language = str(raw.get("language") or "auto").strip()
        if not _LANG_RE.fullmatch(language):
            raise BridgeError(400, "invalid_input", "language must be 'auto' or a language code")
        seed = _derived_seed(intent_id, raw.get("seed"))
        spec = {"voice": voice, "instruct": instruct, "voice_description": description, "language": language}
        fingerprint = _kind_fingerprint(
            kinds.SPEECH,
            {
                "provider": route.route_provider,
                "model": route.route_model,
                "text": text,
                "params": {**spec, "seed": seed},
            },
        )
        out.append(
            NormalizedIntent(
                position=pos,
                intent_id=intent_id,
                shot=shot,
                revision=revision,
                attempt=attempt,
                prompt=text,
                aspect_ratio="",
                megapixels="",
                expand_prompt=False,
                seed=seed,
                fingerprint=fingerprint,
                kind=kinds.SPEECH,
                spec=spec,
            )
        )
    return out


def resolve_video_sources(
    intents: list[NormalizedIntent],
    *,
    credential: VerifiedCredential,
    config: BridgeRuntimeConfig,
    studio_account_id: str,
    studio_project_id: str,
    storytime_project: str,
    is_fixture: bool,
) -> dict[str, str]:
    """Read-only: each first frame must be a verified, done IMAGE artifact of the same bridge project.

    Returns ``artifact_id -> storage_relpath``. One uniform error for every failure so ids of
    other projects/accounts cannot be probed.
    """
    ids = {item.spec["first_frame_artifact_id"] for item in intents}
    found = {
        str(a.id): a
        for a in StudioBridgeArtifact.objects.select_related("intent__job").filter(id__in=[uuid.UUID(i) for i in ids])
    }
    image_types = set(kinds.spec_for(kinds.IMAGE).content_types)
    out: dict[str, str] = {}
    for item in intents:
        art = found.get(item.spec["first_frame_artifact_id"])
        job = art.intent.job if art is not None else None
        if (
            art is None
            or job is None
            or art.studio_project_id != studio_project_id
            or art.storytime_project != storytime_project
            or job.service_id != credential.service_id
            or job.studio_account_id != studio_account_id
            or job.bot_name != config.policy.bot_name
            or job.kind != kinds.IMAGE
            or art.content_type not in image_types
            or art.is_fixture != is_fixture
            or art.intent.state != "done"
            or art.intent.reconciliation_required
            or art.sha256 != item.spec["first_frame_sha256"]
        ):
            raise BridgeError(
                400,
                "source_artifact_invalid",
                "First frame must be a verified image artifact of this bridge project",
            )
        out[str(art.id)] = art.storage_relpath
    return out


def _compute_request_sha256(
    *,
    studio_account_id: str,
    studio_project_id: str,
    episode: str,
    handoff_id: str,
    script_revision: int,
    script_content_sha256: str,
    bible_content_sha256: str,
    season_content_sha256: str,
    script_approval_ref: str,
    authorize_free: bool,
    enable_auto_drain: bool,
    max_in_flight: int,
    max_attempts: int,
    intents: list[NormalizedIntent],
    kind: str = kinds.IMAGE,
    successor_of: str = "",
) -> str:
    payload: dict[str, Any] = {
        "studio_account_id": studio_account_id,
        "studio_project_id": studio_project_id,
        "episode": episode,
        "handoff_id": handoff_id,
        "script_revision": script_revision,
        "script_content_sha256": script_content_sha256,
        "bible_content_sha256": bible_content_sha256,
        "season_content_sha256": season_content_sha256,
        "script_approval_ref": script_approval_ref,
        "authorize_free": authorize_free,
        "enable_auto_drain": enable_auto_drain,
        "max_in_flight": max_in_flight,
        "max_attempts": max_attempts,
        "intents": [
            {
                "intent_id": item.intent_id,
                "shot": item.shot,
                "revision": item.revision,
                "attempt": item.attempt,
                "fingerprint": item.fingerprint,
            }
            for item in intents
        ],
    }
    if kind != kinds.IMAGE:
        # Image hashes stay byte-identical to pre-kind jobs; other kinds are kind-bound.
        payload["kind"] = kind
        payload["route"] = [kinds.spec_for(kind).route_provider, kinds.spec_for(kind).route_model]
    if successor_of:
        payload["successor_of"] = successor_of
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


# Intake outbox status -> bridge job status while the queue has nothing to say.
_INTAKE_OPEN = {"admitted": "admitted", "running": "in_progress", "awaiting_approval": "awaiting_approval"}
_KNOWN_INTAKE_STATUSES = frozenset({*_INTAKE_OPEN, "completed", "failed", "refused"})
OPEN_STATUSES = (
    StudioBridgeJob.Status.UNCERTAIN,
    StudioBridgeJob.Status.ADMITTED,
    StudioBridgeJob.Status.AWAITING_APPROVAL,
    StudioBridgeJob.Status.IN_PROGRESS,
    StudioBridgeJob.Status.ENQUEUED,
    StudioBridgeJob.Status.AUTHORIZED_FREE,
    StudioBridgeJob.Status.PAUSED,
)


def _preflight_adapter(
    adapter: RenderQueueAdapter, bot: Any, *, required_tools: tuple[str, ...] = (), kind: str = kinds.IMAGE
) -> None:
    preflight = getattr(adapter, "preflight", None)
    if not callable(preflight):
        return
    extra = {"kind": kind} if kind != kinds.IMAGE else {}
    if required_tools:
        preflight(bot, required_tools=required_tools, **extra)
    else:
        preflight(bot, **extra)


def _derive_job_status(
    job: StudioBridgeJob,
    intents: list[StudioBridgeIntent],
    *,
    artifact_intent_ids: set[Any] | None = None,
) -> str:  # noqa: PLR0911
    if job.last_error_code in {"admission_pending"} or job.intake_status not in _KNOWN_INTAKE_STATUSES:
        return StudioBridgeJob.Status.UNCERTAIN
    observed = [i for i in intents if i.state != "unknown"]
    if job.intake_status == "refused":
        return StudioBridgeJob.Status.UNCERTAIN if observed else StudioBridgeJob.Status.REFUSED
    if job.intake_status in _INTAKE_OPEN and not observed:
        return _INTAKE_OPEN[job.intake_status]
    if job.intake_status == "failed" and not observed:
        return StudioBridgeJob.Status.FAILED
    if job.intake_status == "completed" and not observed:
        # The turn ended but none of the bound intents reached the queue.
        return StudioBridgeJob.Status.UNCERTAIN
    if any(i.reconciliation_required or i.state in RECONCILIATION_STATES for i in observed):
        return StudioBridgeJob.Status.UNCERTAIN
    if job.intake_status in {"completed", "failed"} and len(observed) != len(intents):
        return StudioBridgeJob.Status.UNCERTAIN

    def _has_artifact(intent: StudioBridgeIntent) -> bool:
        if artifact_intent_ids is not None:
            return intent.pk in artifact_intent_ids
        return hasattr(intent, "artifact")

    if intents and all(i.state == "done" and _has_artifact(i) for i in intents):
        return StudioBridgeJob.Status.COMPLETED
    if job.paused and (job.pause_reason or job.authorized_free):
        return StudioBridgeJob.Status.PAUSED
    if any(i.state in INFLIGHT_QUEUE_STATES for i in intents):
        return StudioBridgeJob.Status.IN_PROGRESS
    if intents and all(i.state in {"done", "failed", "cancelled"} for i in intents):
        if any(i.state == "done" for i in intents):
            return StudioBridgeJob.Status.PARTIAL
        return StudioBridgeJob.Status.FAILED
    if any(i.state == "done" for i in intents):
        return StudioBridgeJob.Status.IN_PROGRESS
    if job.authorized_free:
        return StudioBridgeJob.Status.AUTHORIZED_FREE
    return StudioBridgeJob.Status.ENQUEUED


def _is_unadmitted_uncertain(job: StudioBridgeJob) -> bool:
    return job.intake_status == "" and job.status == StudioBridgeJob.Status.UNCERTAIN and bool(job.last_error_code)


def _verify_job_intake_integrity(
    job: StudioBridgeJob,
    *,
    bot: Any,
    credential: VerifiedCredential | None = None,
) -> dict[str, Any]:
    """Fail closed with zero writes if a stored ``StudioBridgeJob`` is tampered or cross-bot."""
    from django_ergo.bots import service_intake

    if bot is None or getattr(bot, "name", None) != job.bot_name:
        raise BridgeError(403, "bot_scope_mismatch", "Bridge job bot does not match loaded bot")
    if credential is not None and job.service_id != credential.service_id:
        raise BridgeError(403, "credential_account_scope_denied", "Bridge job service does not match credential")
    expected_request_id = intake.intake_request_id(job.id)
    if job.intake_request_id != expected_request_id:
        raise BridgeError(409, "intake_body_mismatch", "Stored intake request id does not match bridge job")
    parsed = intake.parse_stored_body(job.intake_body, job.intake_body_sha256)
    if parsed is None:
        raise BridgeError(409, "intake_body_mismatch", "Stored intake request no longer matches its digest")
    if (
        parsed.get("schema_version") != service_intake.SCHEMA_VERSION
        or parsed.get("issuer") != job.service_id
        or parsed.get("request_id") != expected_request_id
        or parsed.get("project") != job.studio_project_id
        or str(parsed.get("human_id")) != str(job.mapped_telegram_user_id)
        or str(parsed.get("script_revision")) != str(job.script_revision)
        or parsed.get("script_sha256") != job.script_content_sha256
    ):
        raise BridgeError(409, "intake_body_mismatch", "Stored intake request bindings do not match bridge job")
    return parsed


def _verify_intake_row_matches_job(row: Any, job: StudioBridgeJob, *, bot: Any) -> None:
    """Fail closed with zero writes if the ``ExternalServiceRequest`` fails seal or binding checks."""
    if not intake.is_valid_intake_row(row):
        raise BridgeError(
            409,
            "intake_request_integrity_error",
            "Stored service intake request failed integrity verification",
        )
    if (
        row.bot_name != job.bot_name
        or getattr(bot, "name", None) != row.bot_name
        or row.issuer_id != job.service_id
        or row.request_id != job.intake_request_id
        or row.project_id != job.studio_project_id
        or row.human_platform_id != str(job.mapped_telegram_user_id)
        or row.script_revision != str(job.script_revision)
        or row.script_sha256 != job.script_content_sha256
        or row.body_sha256 != job.intake_body_sha256
    ):
        raise BridgeError(
            409,
            "intake_request_integrity_error",
            "Stored service intake request does not match bridge job bindings",
        )


def _intake_row(job: StudioBridgeJob):
    from django_ergo.conversation.models import ExternalServiceRequest

    if not job.intake_request_id:
        return None
    return (
        ExternalServiceRequest.objects.select_related("session")
        .filter(bot_name=job.bot_name, issuer_id=job.service_id, request_id=job.intake_request_id)
        .first()
    )


def is_closed(job: StudioBridgeJob) -> bool:
    """Read the database, never the (possibly stale) object."""
    return StudioBridgeClosure.objects.filter(job_id=job.pk).exists()


def _save_unless_closed(job: StudioBridgeJob, update_fields: list[str]) -> None:
    """Save admission fields under the job lock; a closure that won the race stays untouched."""
    with transaction.atomic():
        StudioBridgeJob.objects.select_for_update().filter(pk=job.pk).first()
        if is_closed(job):
            job.refresh_from_db()
            return
        job.save(update_fields=update_fields)


def _record_admission(job: StudioBridgeJob, result) -> None:
    row = result.request
    job.intake_status = str(getattr(row, "status", "") or "")[:32]
    job.intake_response = dict(getattr(row, "response", None) or {})
    job.last_error_code = ""
    job.last_error_message = ""
    _save_unless_closed(
        job, ["intake_status", "intake_response", "last_error_code", "last_error_message", "updated_at"]
    )


def _commit_replay_nonce(
    *,
    config: BridgeRuntimeConfig,
    credential: VerifiedCredential,
    replay_nonce: tuple[int, str, Any] | None,
) -> None:
    if replay_nonce is None:
        return
    request_ts, nonce, now_dt = replay_nonce
    record_replay_nonce(
        service_id=credential.service_id,
        nonce=nonce,
        request_timestamp=request_ts,
        skew_seconds=config.timestamp_skew_seconds,
        now_dt=now_dt,
    )


def admit_job(job: StudioBridgeJob, *, credential: VerifiedCredential, bot: Any) -> StudioBridgeJob:
    """Admit (or re-admit, byte-identically) the job's stored intake body.

    Only called on an authenticated request: the capability names this
    request's transport-verified credential. A same-key replay after a lost
    admission response sends the same bytes; the intake answers
    ``duplicate`` and starts nothing new. Tampered rows and 4xx credential/
    issuer/policy rejections fail closed with zero writes and zero sends.
    """
    _verify_job_intake_integrity(job, bot=bot, credential=credential)
    if is_closed(job):
        job.refresh_from_db()
        return job
    body = job.intake_body.encode("utf-8")
    result = intake.admit(credential, bot=bot, body=body)
    if result.status in (200, 201) and result.request is not None:
        _verify_intake_row_matches_job(result.request, job, bot=bot)
        _record_admission(job, result)
        return job
    error = intake.admission_error(result)
    if result.status < 500 or result.code == "request_integrity_error":
        raise error
    if job.last_error_code != "admission_pending" or job.last_error_message != error.message[:500]:
        job.last_error_code = "admission_pending"
        job.last_error_message = error.message[:500]
        _save_unless_closed(job, ["last_error_code", "last_error_message", "updated_at"])
    raise error


def sync_job_from_queue(
    *,
    job: StudioBridgeJob,
    bot: Any,
    adapter: RenderQueueAdapter,
    outbox: Any = None,
    open_only: bool = False,
    skip_locked: bool = False,
    changed_only: bool = False,
    on_ready: Callable[[], None] | None = None,
) -> StudioBridgeJob | None:
    """Refresh job/intent/artifact state from the intake outbox and a read-only queue projection.

    Acquires ``select_for_update`` on the job row BEFORE reading the queue or
    writing anything, re-checking open status and integrity under the lock so
    concurrent beat workers never double-process a job. Skips all DB writes
    (no ``updated_at`` churn) when nothing changed. Runs all read-only queue
    and artifact checks before invoking ``on_ready`` or issuing any SQL write
    so ``503`` / ``409`` failures write nothing.
    """
    _verify_job_intake_integrity(job, bot=bot)
    if open_only and job.status not in OPEN_STATUSES:
        return None

    with transaction.atomic():
        locked_job = StudioBridgeJob.objects.select_for_update(skip_locked=skip_locked).filter(pk=job.pk).first()
        if locked_job is None:
            if skip_locked:
                return None
            raise BridgeError(404, "job_not_found", "Bridge job not found")
        if locked_job.status == StudioBridgeJob.Status.CLOSED_NO_WORK:
            if not hasattr(locked_job, "closure"):
                raise BridgeError(409, "closure_integrity_error", "Closed job has no closure record")
            return None if (open_only or changed_only) else locked_job
        if open_only and locked_job.status not in OPEN_STATUSES:
            return None
        _verify_job_intake_integrity(locked_job, bot=bot)
        _preflight_adapter(adapter, bot, kind=locked_job.kind)

        row = _intake_row(locked_job)
        if row is None and outbox is not None and getattr(outbox, "pk", None) is None:
            row = outbox
        if row is None:
            if _is_unadmitted_uncertain(locked_job):
                if on_ready is not None:
                    on_ready()
                return None if (open_only or changed_only) else locked_job
            raise BridgeError(
                409,
                "intake_request_integrity_error",
                "Bridge job references a missing service intake request",
            )
        _verify_intake_row_matches_job(row, locked_job, bot=bot)

        locked_intents = list(
            StudioBridgeIntent.objects.select_for_update().filter(job=locked_job).order_by("position")
        )
        existing_artifacts = {art.intent_id: art for art in StudioBridgeArtifact.objects.filter(job=locked_job)}

        kind_extra = {"kind": locked_job.kind} if locked_job.kind != kinds.IMAGE else {}
        queue_status = adapter.read_status(
            bot,
            project=locked_job.storytime_project,
            episode=locked_job.episode,
            intent_ids=[queue_intent_id(i.intent_id) for i in locked_intents],
            job=locked_job.source_job_label,
            **kind_extra,
        )
        job_route = kinds.spec_for(locked_job.kind)

        rows_by_id: dict[str, dict[str, Any]] = {}
        for qrow in queue_status.get("jobs") or []:
            if qrow.get("job") == locked_job.source_job_label and isinstance(qrow.get("intent_id"), str):
                rows_by_id[qrow["intent_id"]] = qrow
        foreign = {
            qrow.get("intent_id")
            for qrow in queue_status.get("jobs") or []
            if qrow.get("job") != locked_job.source_job_label
        }

        artifact_root: Path | None = None
        artifact_intent_ids = set(existing_artifacts)
        pending_artifact_upserts: list[tuple[StudioBridgeIntent, dict[str, Any]]] = []
        pending_intent_saves: list[tuple[StudioBridgeIntent, list[str]]] = []

        for intent in locked_intents:
            orig_intent = (
                intent.queue_fingerprint,
                intent.state,
                intent.provider_ref,
                intent.closed_out,
                intent.reconciliation_required,
                json.dumps(intent.spec, sort_keys=True),
            )
            qid = queue_intent_id(intent.intent_id)
            qrow = rows_by_id.get(qid)
            if qrow is None:
                if qid in foreign and not intent.reconciliation_required:
                    # The globally bound id belongs to another source job: never adopt it.
                    intent.reconciliation_required = True
                    pending_intent_saves.append((intent, ["reconciliation_required", "updated_at"]))
                continue
            row_fp = str(qrow.get("fingerprint") or "").strip()
            if row_fp:
                if not is_valid_sha256(row_fp):
                    if not intent.reconciliation_required:
                        intent.reconciliation_required = True
                        pending_intent_saves.append((intent, ["reconciliation_required", "updated_at"]))
                    continue
                if not intent.queue_fingerprint:
                    intent.queue_fingerprint = row_fp
                elif intent.queue_fingerprint != row_fp:
                    if not intent.reconciliation_required:
                        intent.reconciliation_required = True
                        pending_intent_saves.append((intent, ["reconciliation_required", "updated_at"]))
                    continue

            if locked_job.kind != kinds.IMAGE and (
                qrow.get("provider") not in (None, job_route.route_provider)
                or qrow.get("model") not in (None, job_route.route_model)
            ):
                # The queue reports a route other than the fixed server-side binding: never adopt it.
                if not intent.reconciliation_required:
                    intent.reconciliation_required = True
                    pending_intent_saves.append((intent, ["reconciliation_required", "updated_at"]))
                continue

            state = str(qrow.get("state") or intent.state)[:40]
            intent.state = state
            intent.provider_ref = str(qrow.get("provider_ref") or "")[:128]
            intent.closed_out = bool(qrow.get("closed_out", False))
            intent.reconciliation_required = state in RECONCILIATION_STATES

            if state == "done" and not intent.reconciliation_required:
                output_rel = str(qrow.get("output") or "").strip()
                output_sha = str(qrow.get("sha256") or "").strip()
                if output_rel and is_valid_sha256(output_sha):
                    if artifact_root is None:
                        artifact_root = adapter.artifact_root(bot)
                    try:
                        content_type = infer_content_type(output_rel)
                        if content_type not in job_route.content_types:
                            raise BridgeError(409, "artifact_verification_failed", "Artifact type does not match kind")
                        verified = verify_artifact_file(
                            artifact_root,
                            output_rel,
                            expected_sha256=output_sha,
                            content_type=content_type,
                        )
                        claimed_type = qrow.get("content_type")
                        claimed_size = qrow.get("size_bytes")
                        if (claimed_type is not None and claimed_type != verified.content_type) or (
                            claimed_size is not None and claimed_size != verified.size_bytes
                        ):
                            verified.close()
                            raise BridgeError(409, "artifact_verification_failed", "Queue row disagrees with artifact")
                    except BridgeError:
                        intent.reconciliation_required = True
                    else:
                        verified.close()  # only the verified metadata is recorded here; bytes are served later
                        artifact_kind = (
                            ARTIFACT_KIND_SYNTHETIC_FIXTURE if locked_job.is_fixture else ARTIFACT_KIND_VERIFIED_RENDER
                        )
                        artifact_fields = {
                            "job_id": locked_job.pk,
                            "studio_project_id": locked_job.studio_project_id,
                            "storytime_project": locked_job.storytime_project,
                            "episode": locked_job.episode,
                            "script_revision": locked_job.script_revision,
                            "script_content_sha256": locked_job.script_content_sha256,
                            "artifact_kind": artifact_kind,
                            "is_fixture": locked_job.is_fixture,
                            "content_type": verified.content_type,
                            "sha256": verified.sha256,
                            "size_bytes": verified.size_bytes,
                            "width": verified.width or None,
                            "height": verified.height or None,
                            "storage_relpath": output_rel,
                        }
                        if locked_job.kind == kinds.VIDEO:
                            # Audio is reported only from probe evidence; absent evidence stays None.
                            has_audio = qrow.get("has_audio")
                            intent.spec = {
                                **intent.spec,
                                "has_audio": has_audio if isinstance(has_audio, bool) else None,
                            }
                        elif locked_job.kind == kinds.SPEECH and verified.duration_ms is not None:
                            intent.spec = {**intent.spec, "duration_ms": verified.duration_ms}
                        existing_art = existing_artifacts.get(intent.pk)
                        art_unchanged = existing_art is not None and all(
                            getattr(existing_art, key) == val for key, val in artifact_fields.items()
                        )
                        if not art_unchanged:
                            pending_artifact_upserts.append((intent, artifact_fields))
                        artifact_intent_ids.add(intent.pk)
                else:
                    intent.reconciliation_required = True

            new_intent = (
                intent.queue_fingerprint,
                intent.state,
                intent.provider_ref,
                intent.closed_out,
                intent.reconciliation_required,
                json.dumps(intent.spec, sort_keys=True),
            )
            if new_intent != orig_intent:
                pending_intent_saves.append(
                    (
                        intent,
                        [
                            "queue_fingerprint",
                            "state",
                            "provider_ref",
                            "closed_out",
                            "reconciliation_required",
                            "spec",
                            "updated_at",
                        ],
                    )
                )

        orig_job = (
            locked_job.intake_status,
            locked_job.intake_response,
            locked_job.last_error_code,
            locked_job.paused,
            locked_job.pause_reason,
            locked_job.authorized_free,
            locked_job.free_authorization_id,
            locked_job.cost_basis,
            locked_job.auto_drain_enabled,
            locked_job.status,
        )
        locked_job.intake_status = str(row.status or "")[:32]
        locked_job.intake_response = dict(row.response or {})
        if locked_job.last_error_code == "admission_pending":
            locked_job.last_error_code = ""
        if queue_status:
            locked_job.paused = bool(queue_status.get("paused", False))
            locked_job.pause_reason = str(queue_status.get("pause_reason") or "")[:500]
            free = queue_status.get("free_authorization") or {}
            if isinstance(free, dict) and free.get("authorized"):
                locked_job.authorized_free = True
                locked_job.free_authorization_id = str(free.get("authorization_id") or "")[:64]
                locked_job.cost_basis = str(free.get("cost_basis") or FREE_COST_BASIS)[:128]
            auto_info = queue_status.get("auto_drain") or {}
            if isinstance(auto_info, dict) and "enabled" in auto_info:
                locked_job.auto_drain_enabled = bool(auto_info["enabled"])
        locked_job.status = _derive_job_status(locked_job, locked_intents, artifact_intent_ids=artifact_intent_ids)
        new_job = (
            locked_job.intake_status,
            locked_job.intake_response,
            locked_job.last_error_code,
            locked_job.paused,
            locked_job.pause_reason,
            locked_job.authorized_free,
            locked_job.free_authorization_id,
            locked_job.cost_basis,
            locked_job.auto_drain_enabled,
            locked_job.status,
        )
        job_changed = new_job != orig_job

        if on_ready is not None:
            on_ready()

        changed = False
        for intent, defaults in pending_artifact_upserts:
            StudioBridgeArtifact.objects.update_or_create(
                intent=intent,
                defaults={**defaults, "verified_at": timezone.now()},
            )
            changed = True
        for intent, update_fields in pending_intent_saves:
            intent.save(update_fields=update_fields)
            changed = True
        if job_changed:
            locked_job.save(
                update_fields=[
                    "intake_status",
                    "intake_response",
                    "last_error_code",
                    "paused",
                    "pause_reason",
                    "authorized_free",
                    "free_authorization_id",
                    "cost_basis",
                    "auto_drain_enabled",
                    "status",
                    "updated_at",
                ]
            )
            changed = True

        if changed_only and not changed:
            return None
        return locked_job


def _sync_with_outbox(
    job: StudioBridgeJob,
    *,
    config: BridgeRuntimeConfig,
    credential: VerifiedCredential,
    bot: Any,
    adapter,
    replay_nonce: tuple[int, str, Any] | None = None,
) -> StudioBridgeJob:
    """Status for an authenticated read: the intake re-checks the live issuer credential."""
    _verify_job_intake_integrity(job, bot=bot, credential=credential)
    closed = is_closed(job)
    if not closed:
        _preflight_adapter(adapter, bot, kind=job.kind)
    result = intake.outbox_status(credential, bot=bot, issuer=job.service_id, request_id=job.intake_request_id)
    if result.status == 404 and result.code == "unknown_request":
        if _is_unadmitted_uncertain(job):
            _commit_replay_nonce(config=config, credential=credential, replay_nonce=replay_nonce)
            return job
        raise BridgeError(
            409,
            "intake_request_integrity_error",
            "Bridge job references a missing service intake request",
        )
    if result.status != 200:
        raise intake.admission_error(result)
    _verify_intake_row_matches_job(result.request, job, bot=bot)
    if closed:
        _commit_replay_nonce(config=config, credential=credential, replay_nonce=replay_nonce)
        job.refresh_from_db()
        return job
    refreshed = sync_job_from_queue(
        job=job,
        bot=bot,
        adapter=adapter,
        outbox=result.request,
        on_ready=lambda: _commit_replay_nonce(config=config, credential=credential, replay_nonce=replay_nonce),
    )
    assert refreshed is not None
    return refreshed


def _media_summary(kind: str, intent: StudioBridgeIntent) -> dict[str, Any]:
    if kind == kinds.VIDEO:
        return {"has_audio": (intent.spec or {}).get("has_audio")}
    if kind == kinds.SPEECH:
        return {"duration_ms": (intent.spec or {}).get("duration_ms")}
    return {}


def serialize_job(job: StudioBridgeJob) -> dict[str, Any]:
    intents = list(job.intents.select_related("artifact").order_by("position"))
    intents_out = []
    artifacts_out = []
    for intent in intents:
        artifact = getattr(intent, "artifact", None)
        artifact_summary = None
        if artifact is not None and intent.state == "done" and not intent.reconciliation_required:
            artifact_summary = {
                "artifact_id": str(artifact.id),
                "intent_id": intent.intent_id,
                "artifact_kind": artifact.artifact_kind,
                "is_fixture": artifact.is_fixture,
                "content_type": artifact.content_type,
                "sha256": artifact.sha256,
                "size_bytes": artifact.size_bytes,
                "width": artifact.width,
                "height": artifact.height,
                **_media_summary(job.kind, intent),
                "script_revision": artifact.script_revision,
                "script_content_sha256": artifact.script_content_sha256,
                "download_path": f"/api/studio-render-bridge/v1/jobs/{job.id}/artifacts/{artifact.id}",
                "verified_at": artifact.verified_at.isoformat(),
            }
            artifacts_out.append(artifact_summary)
        intents_out.append(
            {
                "intent_id": intent.intent_id,
                "shot": intent.shot,
                "revision": intent.revision,
                "attempt": intent.attempt,
                "max_attempts": intent.max_attempts,
                "aspect_ratio": intent.aspect_ratio,
                "seed": intent.seed,
                "fingerprint": intent.fingerprint,
                "state": intent.state,
                "provider_ref": intent.provider_ref,
                "closed_out": intent.closed_out,
                "reconciliation_required": intent.reconciliation_required,
                "artifact": artifact_summary,
                **({"spec": intent.spec} if job.kind != kinds.IMAGE else {}),
            }
        )
    links: dict[str, Any] = {}
    reconcile = job.status == StudioBridgeJob.Status.UNCERTAIN or any(i["reconciliation_required"] for i in intents_out)
    if job.successor_of_id:
        links["successor_of"] = str(job.successor_of_id)
    if job.status == StudioBridgeJob.Status.CLOSED_NO_WORK:
        closure = StudioBridgeClosure.objects.get(job_id=job.pk)
        links["closure"] = {
            "closure_id": str(closure.pk),
            "label": closure.criterion,
            "evidence_sha256": closure.evidence_sha256,
            "closed_at": closure.created_at.isoformat(),
        }
        successor = StudioBridgeJob.objects.filter(successor_of_id=job.pk).values_list("pk", flat=True).first()
        if successor:
            links["successor_job_id"] = str(successor)
    return {
        **links,
        "job_id": str(job.id),
        "idempotency_key": job.idempotency_key,
        "request_sha256": job.request_sha256,
        "service_id": job.service_id,
        "studio_account_id": job.studio_account_id,
        "mapped_telegram_user_id": job.mapped_telegram_user_id,
        "mapped_role": job.mapped_role,
        "policy_version": job.policy_version,
        "studio_project_id": job.studio_project_id,
        "storytime_project": job.storytime_project,
        "episode": job.episode,
        "handoff_id": job.handoff_id,
        "script_revision": job.script_revision,
        "script_content_sha256": job.script_content_sha256,
        "bible_content_sha256": job.bible_content_sha256,
        "season_content_sha256": job.season_content_sha256,
        "script_approval_ref": job.script_approval_ref,
        "origin_channel": job.origin_channel,
        "origin_request_id": job.origin_request_id,
        **({"kind": job.kind} if job.kind != kinds.IMAGE else {}),
        "route": {"provider": job.route_provider, "model": job.route_model},
        "cost_basis": job.cost_basis,
        "authorized_free": job.authorized_free,
        "free_authorization_id": job.free_authorization_id,
        "auto_drain_enabled": job.auto_drain_enabled,
        "max_in_flight": job.max_in_flight,
        "max_attempts": job.max_attempts,
        "is_fixture": job.is_fixture,
        "status": job.status,
        "paused": job.paused,
        "pause_reason": job.pause_reason,
        "reconciliation_required": reconcile,
        "intents": intents_out,
        "artifacts": artifacts_out,
        "created_at": job.created_at.isoformat(),
        "updated_at": job.updated_at.isoformat(),
    }


def _refuse_closed_intents(intents: list[NormalizedIntent]) -> None:
    """A closed intent id is never admitted again, under any key."""
    closed = StudioBridgeIntent.objects.filter(intent_id__in=[i.intent_id for i in intents], job__closure__isnull=False)
    if closed.exists():
        raise BridgeError(409, "intent_closed", "This intent id belongs to a closed job; use a new intent id")


def _refuse_second_successor(predecessor: StudioBridgeJob) -> None:
    if StudioBridgeJob.objects.filter(successor_of_id=predecessor.pk).exists():
        raise BridgeError(409, "successor_exists", "The closed job already has its one successor")


def _check_successor(
    successor_of: str,
    *,
    config: BridgeRuntimeConfig,
    credential: VerifiedCredential,
    intents: list[NormalizedIntent],
    max_attempts: int,
    expected: dict[str, Any],
) -> StudioBridgeJob:
    """One linked retry of a closed job: same author, scope and script; new ids; one attempt each.

    Nothing is copied from the predecessor: authorization and auto-drain are this request's own.
    """
    predecessor = StudioBridgeJob.objects.filter(
        pk=successor_of, service_id=credential.service_id, bot_name=config.policy.bot_name
    ).first()
    if predecessor is None or predecessor.studio_account_id != expected["studio_account_id"]:
        raise BridgeError(404, "predecessor_not_found", "No such predecessor job")
    if not is_closed(predecessor):
        raise BridgeError(409, "predecessor_not_closed", "Only a closed job can have a successor")
    differing = sorted(name for name, value in expected.items() if getattr(predecessor, name) != value)
    if differing:
        raise BridgeError(409, "successor_mismatch", f"A successor must keep: {', '.join(differing)}")
    new_ids = [i.intent_id for i in intents]
    if StudioBridgeQueueBinding.objects.filter(queue_intent_id__in=[queue_intent_id(i) for i in new_ids]).exists():
        raise BridgeError(409, "successor_reuses_intent", "A successor needs new intent ids")
    if len(intents) != predecessor.intents.count() or max_attempts != 1 or any(i.attempt != 1 for i in intents):
        raise BridgeError(
            409, "successor_not_single_attempt", "A successor repeats each intent once, with max_attempts 1"
        )
    _refuse_second_successor(predecessor)
    return predecessor


def submit_bridge_job(
    *,
    config: BridgeRuntimeConfig,
    credential: VerifiedCredential,
    bot: Any,
    studio_account_id: str,
    idempotency_key: str,
    payload: dict[str, Any],
    replay_nonce: tuple[int, str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Authenticate, validate, bind, deduplicate, and admit a Studio render job.

    Every validation check (credential/fingerprint binding, bot.yaml key_id and
    issuer/project/human bindings, schema, script/episode allowlists, intake
    body size limit, idempotency conflict, and queue-binding conflict) runs
    read-only BEFORE the first database write so rejected submissions leave
    zero rows anywhere.
    """
    if not idempotency_key or len(idempotency_key) > 128 or any(c.isspace() for c in idempotency_key):
        raise BridgeError(400, "invalid_idempotency_key", "Idempotency-Key header is required (1-128 non-space chars)")

    studio_project_id = str(payload["studio_project_id"]).strip()
    episode = _validate_id(str(payload["episode"]).strip(), field="episode", max_len=40)
    handoff_id = _validate_id(str(payload["handoff_id"]).strip(), field="handoff_id", max_len=128)
    script_revision = int(payload["script_revision"])
    if script_revision < 1:
        raise BridgeError(400, "invalid_input", "script_revision must be a positive integer")

    script_sha = str(payload["script_content_sha256"]).strip()
    bible_sha = str(payload.get("bible_content_sha256") or "").strip()
    season_sha = str(payload.get("season_content_sha256") or "").strip()
    if not is_valid_sha256(script_sha):
        raise BridgeError(400, "invalid_input", "script_content_sha256 must be a 64-character lowercase hex SHA-256")
    if bible_sha and not is_valid_sha256(bible_sha):
        raise BridgeError(400, "invalid_input", "bible_content_sha256 must be empty or a 64-character hex SHA-256")
    if season_sha and not is_valid_sha256(season_sha):
        raise BridgeError(400, "invalid_input", "season_content_sha256 must be empty or a 64-character hex SHA-256")

    script_approval_ref = str(payload.get("script_approval_ref") or "").strip()
    origin_request_id = str(payload.get("origin_request_id") or "").strip()[:128]
    authorize_free = bool(payload.get("authorize_free", False))
    enable_auto_drain = bool(payload.get("enable_auto_drain", False))
    kind = payload.get("kind") or kinds.DEFAULT_KIND
    if kind not in kinds.KINDS:
        raise BridgeError(400, "invalid_payload", "Request payload failed strict schema validation")
    kind_spec = kinds.spec_for(kind)
    successor_of = str(payload.get("successor_of") or "").strip()
    if successor_of:
        try:
            successor_of = str(uuid.UUID(successor_of))
        except ValueError:
            raise BridgeError(400, "invalid_input", "successor_of must be a bridge job id") from None

    try:
        actor = resolve_verified_actor(
            config=config,
            credential=credential,
            bot=bot,
            studio_account_id=studio_account_id,
            operation="submit",
            studio_project_id=studio_project_id,
        )
    except BridgeError as exc:
        log.warning(
            "Studio bridge submit denied for service=%s fp=%s account=%s project=%s: %s",
            credential.service_id,
            credential.fingerprint,
            studio_account_id,
            studio_project_id,
            exc.code,
        )
        raise

    assert actor.project_binding is not None
    proj = actor.project_binding
    if episode not in proj.allowed_episodes:
        log.warning(
            "Studio bridge submit denied (episode_not_approved) for service=%s project=%s episode=%s",
            credential.service_id,
            studio_project_id,
            episode,
        )
        raise BridgeError(403, "episode_not_approved", "Episode is not on the approved project allowlist")

    if script_sha not in proj.approved_script_sha256s:
        log.warning(
            "Studio bridge submit denied (script_not_approved) for service=%s project=%s",
            credential.service_id,
            studio_project_id,
        )
        raise BridgeError(403, "script_not_approved", "Script hash is not on the approved project allowlist")

    if kind not in proj.allowed_kinds:
        raise BridgeError(503, "kind_unavailable", f"{kind.capitalize()} intents are not available for this project")

    if proj.require_script_approval_ref and not script_approval_ref:
        raise BridgeError(400, "script_approval_ref_required", "script_approval_ref is required for approved scripts")

    if authorize_free and not proj.auto_authorize_free:
        log.warning(
            "Studio bridge submit denied (free_authorization_not_permitted) for service=%s project=%s",
            credential.service_id,
            studio_project_id,
        )
        raise BridgeError(
            403,
            "free_authorization_not_permitted",
            "Authenticated enqueue does not grant execution approval; auto_authorize_free is disabled for this project",
        )
    if enable_auto_drain and not (authorize_free and proj.auto_drain_enabled and kind_spec.auto_tool):
        raise BridgeError(
            403,
            "auto_drain_not_permitted",
            "Automatic draining requires authorize_free=true and server-side auto_drain_enabled=true",
        )

    req_max_in_flight = int(payload.get("max_in_flight", proj.max_in_flight))
    if not 1 <= req_max_in_flight <= min(proj.max_in_flight, MAX_IN_FLIGHT_HARD_CAP):
        raise BridgeError(
            400,
            "invalid_max_in_flight",
            f"max_in_flight must be between 1 and {min(proj.max_in_flight, MAX_IN_FLIGHT_HARD_CAP)}",
        )
    req_max_attempts = int(payload.get("max_attempts", proj.max_attempts))
    if not 1 <= req_max_attempts <= min(proj.max_attempts, MAX_ATTEMPTS_HARD_CAP):
        raise BridgeError(
            400,
            "invalid_max_attempts",
            f"max_attempts must be between 1 and {min(proj.max_attempts, MAX_ATTEMPTS_HARD_CAP)}",
        )

    kind_cap = min(proj.max_intents_per_request, proj.max_intents_by_kind[kind])
    if kind == kinds.VIDEO:
        intents = normalize_video_intents(
            payload["intents"], max_intents=kind_cap, max_attempts=req_max_attempts, max_seconds=proj.max_video_seconds
        )
    elif kind == kinds.SPEECH:
        intents = normalize_speech_intents(
            payload["intents"], max_intents=kind_cap, max_attempts=req_max_attempts, max_chars=proj.max_speech_chars
        )
    else:
        intents = normalize_intents(payload["intents"], max_intents=kind_cap, max_attempts=req_max_attempts)
    request_sha = _compute_request_sha256(
        studio_account_id=studio_account_id,
        studio_project_id=studio_project_id,
        episode=episode,
        handoff_id=handoff_id,
        script_revision=script_revision,
        script_content_sha256=script_sha,
        bible_content_sha256=bible_sha,
        season_content_sha256=season_sha,
        script_approval_ref=script_approval_ref,
        authorize_free=authorize_free,
        enable_auto_drain=enable_auto_drain,
        max_in_flight=req_max_in_flight,
        max_attempts=req_max_attempts,
        intents=intents,
        kind=kind,
        successor_of=successor_of,
    )

    # Read-only preflight against live bot.yaml service_intake issuer/key_id/project/human/policy
    # bindings BEFORE any database write.
    intake.preflight_admission(
        credential,
        bot=bot,
        issuer_id=credential.service_id,
        project_id=studio_project_id,
        human_id=actor.account_binding.telegram_user_id,
    )

    adapter = get_queue_adapter(allow_fixture=config.allow_fixture_adapter)
    required_tools = list(kind_spec.always_required)
    if authorize_free and proj.auto_authorize_free and proj.free_route_only:
        if kind_spec.authorize_tool not in required_tools:
            required_tools.append(kind_spec.authorize_tool)
        if enable_auto_drain and proj.auto_drain_enabled and kind_spec.auto_tool:
            required_tools.append(kind_spec.auto_tool)
    _preflight_adapter(adapter, bot, required_tools=tuple(required_tools), kind=kind)
    first_frames: dict[str, str] = {}
    if kind == kinds.VIDEO:
        first_frames = resolve_video_sources(
            intents,
            credential=credential,
            config=config,
            studio_account_id=studio_account_id,
            studio_project_id=studio_project_id,
            storytime_project=proj.storytime_project,
            is_fixture=bool(adapter.is_fixture),
        )

    # Atomic idempotency check & durable creation (handles concurrent races cleanly).
    existing = StudioBridgeJob.objects.filter(
        service_id=credential.service_id,
        idempotency_key=idempotency_key,
    ).first()
    if existing is not None:
        if (
            existing.bot_name != config.policy.bot_name
            or existing.studio_account_id != studio_account_id
            or existing.studio_project_id != studio_project_id
            or existing.request_sha256 != request_sha
        ):
            log.warning(
                "Studio bridge submit denied (idempotency_conflict) for service=%s project=%s",
                credential.service_id,
                studio_project_id,
            )
            raise BridgeError(
                409,
                "idempotency_conflict",
                "Idempotency-Key was already used with a different request payload",
            )
        _verify_job_intake_integrity(existing, bot=bot, credential=credential)
        if not existing.intake_status:
            # Admission outcome unknown (lost response, crash): re-send the stored bytes.
            existing_row = _intake_row(existing)
            if existing_row is not None:
                _verify_intake_row_matches_job(existing_row, existing, bot=bot)
            admit_job(existing, credential=credential, bot=bot)
            refreshed = _sync_with_outbox(
                existing,
                config=config,
                credential=credential,
                bot=bot,
                adapter=adapter,
                replay_nonce=replay_nonce,
            )
        else:
            refreshed = _sync_with_outbox(
                existing,
                config=config,
                credential=credential,
                bot=bot,
                adapter=adapter,
                replay_nonce=replay_nonce,
            )
        record_audit(
            operation="submit",
            outcome="allowed",
            reason_code="idempotent_replay",
            detail="Returned existing job for idempotent submit replay",
            credential=credential,
            studio_account_id=studio_account_id,
            mapped_telegram_user_id=actor.account_binding.telegram_user_id,
            mapped_role=actor.resolved_role,
            studio_project_id=studio_project_id,
            job=refreshed,
        )
        return serialize_job(refreshed), True

    # Build and size-check the canonical intake body BEFORE any database write (enforces 413).
    job_id = uuid.uuid4()
    source_job_label = f"studio-bridge:{job_id}"
    queue_items = [
        item.queue_item(
            storytime_project=proj.storytime_project,
            episode=episode,
            job_label=source_job_label,
            first_frame=first_frames.get(str(item.spec.get("first_frame_artifact_id", "")), ""),
        )
        for item in intents
    ]
    plan = intake.build_plan(
        kind=kind,
        source_job_label=source_job_label,
        storytime_project=proj.storytime_project,
        episode=episode,
        queue_items=queue_items,
        authorize_free=bool(authorize_free and proj.auto_authorize_free and proj.free_route_only),
        enable_auto_drain=bool(enable_auto_drain and proj.auto_drain_enabled),
        auto_reason=f"Studio bridge job {job_id} ({script_approval_ref or handoff_id})",
    )
    intake_body = intake.build_body(
        issuer=credential.service_id,
        job_id=job_id,
        intake_project=studio_project_id,
        human_id=actor.account_binding.telegram_user_id,
        script_revision=script_revision,
        script_sha256=script_sha,
        text=intake.build_text(
            job_id=job_id,
            studio_project_id=studio_project_id,
            episode=episode,
            handoff_id=handoff_id,
            plan=plan,
            kind=kind,
            items_sha256=hashlib.sha256(canonical_json(queue_items).encode("utf-8")).hexdigest(),
        ),
    )

    # Read-only pre-check for queue-binding collisions before issuing any SQL write.
    qids = [queue_intent_id(item.intent_id) for item in intents]
    _refuse_closed_intents(intents)
    predecessor = None
    if successor_of:
        predecessor = _check_successor(
            successor_of,
            credential=credential,
            config=config,
            intents=intents,
            max_attempts=req_max_attempts,
            expected={
                "studio_account_id": studio_account_id,
                "mapped_telegram_user_id": actor.account_binding.telegram_user_id,
                "studio_project_id": studio_project_id,
                "storytime_project": proj.storytime_project,
                "episode": episode,
                "script_revision": script_revision,
                "script_content_sha256": script_sha,
                "kind": kind,
            },
        )
    existing_bindings = {
        b.queue_intent_id: b for b in StudioBridgeQueueBinding.objects.filter(queue_intent_id__in=qids)
    }
    for item in intents:
        existing_binding = existing_bindings.get(queue_intent_id(item.intent_id))
        if existing_binding is not None and (
            existing_binding.storytime_project != proj.storytime_project
            or existing_binding.episode != episode
            or existing_binding.original_intent_id != item.intent_id
            or existing_binding.fingerprint != item.fingerprint
        ):
            raise BridgeError(409, "intent_conflict", "Queue intent ID or fingerprint conflicts with a prior binding")

    # Commit queue bindings, job, intents, and replay nonce together in ONE durable transaction.
    # No queue writes occur during /submit; any race or error rolls back all rows atomically.
    try:
        with transaction.atomic(durable=True):
            if predecessor is not None:
                # One successor: serialize on the predecessor row (unique constraint as backstop).
                StudioBridgeJob.objects.select_for_update().get(pk=predecessor.pk)
                _refuse_second_successor(predecessor)
            for item in intents:
                binding, _ = StudioBridgeQueueBinding.objects.get_or_create(
                    queue_intent_id=queue_intent_id(item.intent_id),
                    defaults={
                        "storytime_project": proj.storytime_project,
                        "episode": episode,
                        "original_intent_id": item.intent_id,
                        "fingerprint": item.fingerprint,
                    },
                )
                if (
                    binding.storytime_project != proj.storytime_project
                    or binding.episode != episode
                    or binding.original_intent_id != item.intent_id
                    or binding.fingerprint != item.fingerprint
                ):
                    raise BridgeError(
                        409, "intent_conflict", "Queue intent ID or fingerprint conflicts with a prior binding"
                    )
            # Lock every binding in one order, then re-check under the lock a closure also takes.
            list(
                StudioBridgeQueueBinding.objects.select_for_update()
                .filter(queue_intent_id__in=qids)
                .order_by("queue_intent_id")
            )
            _refuse_closed_intents(intents)
            job = StudioBridgeJob.objects.create(
                id=job_id,
                successor_of=predecessor,
                intake_request_id=intake.intake_request_id(job_id),
                intake_body=intake_body.decode("utf-8"),
                intake_body_sha256=intake.body_sha256(intake_body),
                service_id=credential.service_id,
                credential_slot=credential.slot,
                credential_fingerprint=credential.fingerprint,
                idempotency_key=idempotency_key,
                request_sha256=request_sha,
                studio_account_id=studio_account_id,
                mapped_telegram_user_id=actor.account_binding.telegram_user_id,
                mapped_role=actor.resolved_role,
                policy_version=actor.policy_version,
                policy_sha256=actor.policy_sha256,
                owning_user=actor.owning_user,
                owning_session=actor.owning_session,
                bot_name=config.policy.bot_name,
                studio_project_id=studio_project_id,
                storytime_project=proj.storytime_project,
                episode=episode,
                handoff_id=handoff_id,
                script_revision=script_revision,
                script_content_sha256=script_sha,
                bible_content_sha256=bible_sha,
                season_content_sha256=season_sha,
                script_approval_ref=script_approval_ref,
                origin_channel="studio",
                origin_request_id=origin_request_id,
                source_job_label=source_job_label,
                kind=kind,
                route_provider=kind_spec.route_provider,
                route_model=kind_spec.route_model,
                cost_basis="",
                authorized_free=False,
                auto_drain_enabled=False,
                max_in_flight=req_max_in_flight,
                max_attempts=req_max_attempts,
                is_fixture=bool(adapter.is_fixture),
                status=StudioBridgeJob.Status.UNCERTAIN,
                last_error_code="admission_pending",
            )
            StudioBridgeIntent.objects.bulk_create(
                [
                    StudioBridgeIntent(
                        job=job,
                        position=item.position,
                        intent_id=item.intent_id,
                        shot=item.shot,
                        revision=item.revision,
                        attempt=item.attempt,
                        max_attempts=req_max_attempts,
                        prompt=item.prompt,
                        aspect_ratio=item.aspect_ratio,
                        megapixels=item.megapixels,
                        expand_prompt=item.expand_prompt,
                        seed=item.seed,
                        spec=item.spec,
                        fingerprint=item.fingerprint,
                        state="unknown",
                        reconciliation_required=True,
                    )
                    for item in intents
                ]
            )
            _commit_replay_nonce(config=config, credential=credential, replay_nonce=replay_nonce)
    except IntegrityError as exc:
        # Concurrent race on the same (service_id, idempotency_key): resolve deterministically.
        raced = StudioBridgeJob.objects.filter(
            service_id=credential.service_id,
            idempotency_key=idempotency_key,
        ).first()
        if (
            raced is not None
            and raced.bot_name == config.policy.bot_name
            and raced.studio_account_id == studio_account_id
            and raced.studio_project_id == studio_project_id
            and raced.request_sha256 == request_sha
        ):
            _verify_job_intake_integrity(raced, bot=bot, credential=credential)
            if not raced.intake_status:
                raced_row = _intake_row(raced)
                if raced_row is not None:
                    _verify_intake_row_matches_job(raced_row, raced, bot=bot)
                admit_job(raced, credential=credential, bot=bot)
                refreshed = _sync_with_outbox(
                    raced,
                    config=config,
                    credential=credential,
                    bot=bot,
                    adapter=adapter,
                    replay_nonce=replay_nonce,
                )
            else:
                refreshed = _sync_with_outbox(
                    raced,
                    config=config,
                    credential=credential,
                    bot=bot,
                    adapter=adapter,
                    replay_nonce=replay_nonce,
                )
            return serialize_job(refreshed), True
        if predecessor is not None:
            _refuse_second_successor(predecessor)
        raise BridgeError(
            409,
            "idempotency_conflict",
            "Concurrent submission collided on Idempotency-Key with a different payload",
        ) from exc

    # The job, its exact intake bytes and its uncertainty marker are committed
    # before admission. A lost response must never start a second turn: a
    # same-key replay re-sends the same bytes and the intake answers duplicate.
    admit_job(job, credential=credential, bot=bot)
    refreshed = sync_job_from_queue(job=job, bot=bot, adapter=adapter)
    assert refreshed is not None
    record_audit(
        operation="submit",
        outcome="allowed",
        reason_code="service_request_admitted",
        detail=f"Admitted {len(intents)} intent(s) for {proj.storytime_project}/{episode} as service request",
        credential=credential,
        studio_account_id=studio_account_id,
        mapped_telegram_user_id=actor.account_binding.telegram_user_id,
        mapped_role=actor.resolved_role,
        studio_project_id=studio_project_id,
        job=refreshed,
    )
    return serialize_job(refreshed), False


def _load_owned_job(
    *,
    config: BridgeRuntimeConfig,
    credential: VerifiedCredential,
    bot: Any,
    studio_account_id: str,
    operation: str,
    job_id: str | None = None,
    idempotency_key: str | None = None,
    expected_project_id: str | None = None,
) -> tuple[VerifiedBridgeActor, StudioBridgeJob]:
    try:
        actor = resolve_verified_actor(
            config=config,
            credential=credential,
            bot=bot,
            studio_account_id=studio_account_id,
            operation=operation,
            studio_project_id=expected_project_id,
        )
    except BridgeError as exc:
        log.warning(
            "Studio bridge %s denied for service=%s fp=%s account=%s: %s",
            operation,
            credential.service_id,
            credential.fingerprint,
            studio_account_id,
            exc.code,
        )
        raise

    qs = StudioBridgeJob.objects.filter(
        service_id=credential.service_id,
        studio_account_id=studio_account_id,
        bot_name=config.policy.bot_name,
    )
    if job_id is not None:
        try:
            parsed_uuid = uuid.UUID(str(job_id))
        except ValueError as exc:
            raise BridgeError(404, "job_not_found", "Bridge job not found") from exc
        job = qs.filter(id=parsed_uuid).first()
    else:
        job = qs.filter(idempotency_key=str(idempotency_key or "")).first()

    if job is None:
        raise BridgeError(404, "job_not_found", "Bridge job not found")

    # Enforce server-side approved project binding on every read (even if project was later removed!).
    if job.studio_project_id not in actor.account_binding.approved_projects:
        log.warning(
            "Studio bridge %s denied (project_not_approved) for service=%s job=%s",
            operation,
            credential.service_id,
            job.id,
        )
        raise BridgeError(403, "project_not_approved", "Project is not approved for this bound account")

    if expected_project_id is not None and job.studio_project_id != expected_project_id:
        raise BridgeError(404, "job_not_found", "Bridge job not found for requested project")

    project = actor.account_binding.approved_projects[job.studio_project_id]
    if job.storytime_project != project.storytime_project or job.episode not in project.allowed_episodes:
        raise BridgeError(403, "project_not_approved", "Job scope is no longer approved")
    if job.script_content_sha256 not in project.approved_script_sha256s:
        raise BridgeError(403, "script_not_approved", "Job script hash is no longer approved")

    return actor, job


def get_bridge_job_status(
    *,
    config: BridgeRuntimeConfig,
    credential: VerifiedCredential,
    bot: Any,
    studio_account_id: str,
    job_id: str,
    expected_project_id: str | None = None,
    replay_nonce: tuple[int, str, Any] | None = None,
) -> dict[str, Any]:
    actor, job = _load_owned_job(
        config=config,
        credential=credential,
        bot=bot,
        studio_account_id=studio_account_id,
        operation="status",
        job_id=job_id,
        expected_project_id=expected_project_id,
    )
    adapter = get_queue_adapter(allow_fixture=config.allow_fixture_adapter)
    refreshed = _sync_with_outbox(
        job,
        config=config,
        credential=credential,
        bot=bot,
        adapter=adapter,
        replay_nonce=replay_nonce,
    )
    record_audit(
        operation="status",
        outcome="allowed",
        reason_code=refreshed.status,
        credential=credential,
        studio_account_id=studio_account_id,
        mapped_telegram_user_id=actor.account_binding.telegram_user_id,
        mapped_role=actor.resolved_role,
        studio_project_id=refreshed.studio_project_id,
        job=refreshed,
    )
    return serialize_job(refreshed)


def get_bridge_job_by_idempotency(
    *,
    config: BridgeRuntimeConfig,
    credential: VerifiedCredential,
    bot: Any,
    studio_account_id: str,
    idempotency_key: str,
    expected_project_id: str | None = None,
    replay_nonce: tuple[int, str, Any] | None = None,
) -> dict[str, Any]:
    actor, job = _load_owned_job(
        config=config,
        credential=credential,
        bot=bot,
        studio_account_id=studio_account_id,
        operation="status",
        idempotency_key=idempotency_key,
        expected_project_id=expected_project_id,
    )
    adapter = get_queue_adapter(allow_fixture=config.allow_fixture_adapter)
    refreshed = _sync_with_outbox(
        job,
        config=config,
        credential=credential,
        bot=bot,
        adapter=adapter,
        replay_nonce=replay_nonce,
    )
    record_audit(
        operation="status",
        outcome="allowed",
        reason_code="idempotency_lookup",
        credential=credential,
        studio_account_id=studio_account_id,
        mapped_telegram_user_id=actor.account_binding.telegram_user_id,
        mapped_role=actor.resolved_role,
        studio_project_id=refreshed.studio_project_id,
        job=refreshed,
    )
    return serialize_job(refreshed)


def read_bridge_artifact(
    *,
    config: BridgeRuntimeConfig,
    credential: VerifiedCredential,
    bot: Any,
    studio_account_id: str,
    job_id: str,
    artifact_id: str,
    expected_project_id: str | None = None,
    replay_nonce: tuple[int, str, Any] | None = None,
) -> tuple[StudioBridgeArtifact, VerifiedArtifactBytes]:
    """Verify live role, job/project ownership, containment, and SHA-256 before returning artifact bytes."""
    actor, job = _load_owned_job(
        config=config,
        credential=credential,
        bot=bot,
        studio_account_id=studio_account_id,
        operation="artifact_read",
        job_id=job_id,
        expected_project_id=expected_project_id,
    )
    _verify_job_intake_integrity(job, bot=bot, credential=credential)
    outbox_result = intake.outbox_status(credential, bot=bot, issuer=job.service_id, request_id=job.intake_request_id)
    if outbox_result.status != 200 or outbox_result.request is None:
        raise intake.admission_error(outbox_result)
    _verify_intake_row_matches_job(outbox_result.request, job, bot=bot)
    if outbox_result.request.status == "refused":
        raise BridgeError(409, "artifact_not_verified", "Originating service request was refused")

    try:
        parsed_art_uuid = uuid.UUID(str(artifact_id))
    except ValueError as exc:
        raise BridgeError(404, "artifact_not_found", "Artifact not found") from exc

    artifact = (
        StudioBridgeArtifact.objects.select_related("intent", "job")
        .filter(id=parsed_art_uuid, job=job, studio_project_id=job.studio_project_id)
        .first()
    )
    if artifact is None:
        raise BridgeError(404, "artifact_not_found", "Artifact not found")

    if (
        artifact.script_content_sha256 != job.script_content_sha256
        or artifact.storytime_project != job.storytime_project
        or artifact.episode != job.episode
        or artifact.is_fixture != job.is_fixture
    ):
        raise BridgeError(409, "artifact_verification_failed", "Artifact metadata does not match originating job")

    expected_kind = ARTIFACT_KIND_SYNTHETIC_FIXTURE if artifact.is_fixture else ARTIFACT_KIND_VERIFIED_RENDER
    if artifact.artifact_kind != expected_kind:
        raise BridgeError(409, "artifact_verification_failed", "Artifact fixture classification mismatch")

    if artifact.intent.state != "done" or artifact.intent.reconciliation_required:
        raise BridgeError(409, "artifact_not_verified", "Artifact intent is not in a verified completed state")

    adapter = get_queue_adapter(allow_fixture=config.allow_fixture_adapter)
    _preflight_adapter(adapter, bot, kind=job.kind)
    root = adapter.artifact_root(bot)

    verified = verify_artifact_file(
        root,
        artifact.storage_relpath,
        expected_sha256=artifact.sha256,
        content_type=artifact.content_type,
        expected_size=artifact.size_bytes,
    )
    _commit_replay_nonce(config=config, credential=credential, replay_nonce=replay_nonce)
    record_audit(
        operation="artifact_read",
        outcome="allowed",
        reason_code=artifact.artifact_kind,
        detail=f"Served verified {artifact.content_type} ({verified.size_bytes} bytes)",
        credential=credential,
        studio_account_id=studio_account_id,
        mapped_telegram_user_id=actor.account_binding.telegram_user_id,
        mapped_role=actor.resolved_role,
        studio_project_id=job.studio_project_id,
        job=job,
    )
    return artifact, verified
