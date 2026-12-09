"""Authenticated Studio-to-Ergonaut render bridge API endpoints.

Mounted at ``/api/studio-render-bridge/v1/``. Uses its own isolated digest-only
bearer authenticator + direct-TLS enforcement + durable replay protection. Never
accepts Ergonaut user API keys, JWTs, or session cookies, and bridge credentials
are never accepted by any non-bridge Ergonaut endpoint.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django_ergo.bots import webhooks
from ninja import Router, Schema
from pydantic import ConfigDict, Field, ValidationError

from ergonaut.studio_bridge import kinds
from ergonaut.studio_bridge.config import (
    BridgeError,
    BridgeRuntimeConfig,
    VerifiedCredential,
    load_runtime_config,
    verify_bearer_token,
)
from ergonaut.studio_bridge.policy_seam import assert_registry_bot_fresh
from ergonaut.studio_bridge.service import (
    get_bridge_job_by_idempotency,
    get_bridge_job_status,
    read_bridge_artifact,
    submit_bridge_job,
)
from ergonaut.studio_bridge.transport import assert_direct_tls_and_host, validate_replay_headers

log = logging.getLogger(__name__)
router = Router(tags=["studio-render-bridge"])


class BridgeIntentIn(Schema):
    """Strict executable H3 intent schema; spoofed provider/model/actor/url/path keys are rejected."""

    model_config = ConfigDict(extra="forbid")

    kind: str | None = Field(default=None, max_length=16)  # optional echo; a mismatch is a mixed-kind 400
    intent_id: str = Field(..., min_length=1, max_length=64)
    shot: str = Field(default="", max_length=80)
    revision: int = Field(default=1, ge=1)
    attempt: int = Field(default=1, ge=1, le=4)
    prompt: str = Field(..., min_length=1, max_length=8000)
    aspect_ratio: str = Field(default="16:9", max_length=16)
    megapixels: str = Field(default="", max_length=16)
    expand_prompt: bool = False
    seed: int | None = Field(default=None, ge=0, le=0xFFFFFFFF)


class BridgeVideoIntentIn(Schema):
    """Video shot on the queue's fixed recipe (5s, 9:16). seed, seconds, aspect and routes are rejected."""

    model_config = ConfigDict(extra="forbid")

    kind: str | None = Field(default=None, max_length=16)
    intent_id: str = Field(..., min_length=1, max_length=64)
    shot: str = Field(default="", max_length=80)
    revision: int = Field(default=1, ge=1)
    attempt: int = Field(default=1, ge=1, le=4)
    prompt: str = Field(..., min_length=1, max_length=kinds.VIDEO_MAX_PROMPT_CHARS)
    speed: Literal["quality", "balanced", "fast", "turbo"] = kinds.VIDEO_DEFAULT_SPEED
    first_frame_artifact_id: str = Field(..., min_length=1, max_length=64)
    first_frame_sha256: str = Field(..., min_length=64, max_length=64)


class BridgeSpeechIntentIn(Schema):
    """Speech line: exactly one voice mode (voice [+ instruct] or voice_description)."""

    model_config = ConfigDict(extra="forbid")

    kind: str | None = Field(default=None, max_length=16)
    intent_id: str = Field(..., min_length=1, max_length=64)
    shot: str = Field(default="", max_length=80)
    revision: int = Field(default=1, ge=1)
    attempt: int = Field(default=1, ge=1, le=4)
    text: str = Field(..., min_length=1, max_length=kinds.SPEECH_MAX_TEXT_CHARS)
    voice: str = Field(default="", max_length=64)
    instruct: str = Field(default="", max_length=kinds.SPEECH_MAX_INSTRUCT_CHARS)
    voice_description: str = Field(default="", max_length=kinds.SPEECH_MAX_VOICE_DESCRIPTION_CHARS)
    language: str = Field(default="auto", min_length=2, max_length=16)
    seed: int | None = Field(default=None, ge=0, le=0xFFFFFFFF)


class BridgeSubmitIn(Schema):
    """Strict submit payload; caller cannot declare actor, role, session, provider, paid mode, or URLs."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["image"] = "image"
    studio_project_id: str = Field(..., min_length=1, max_length=128)
    episode: str = Field(..., min_length=1, max_length=40)
    handoff_id: str = Field(..., min_length=1, max_length=128)
    script_revision: int = Field(..., ge=1)
    script_content_sha256: str = Field(..., min_length=64, max_length=64)
    bible_content_sha256: str = Field(default="", max_length=64)
    season_content_sha256: str = Field(default="", max_length=64)
    script_approval_ref: str = Field(default="", max_length=255)
    origin_request_id: str = Field(default="", max_length=128)
    authorize_free: bool = False
    enable_auto_drain: bool = False
    max_in_flight: int = Field(default=2, ge=1, le=2)
    max_attempts: int = Field(default=1, ge=1, le=4)
    # A closed job this submit retries (see docs/studio-no-work-fence-rollout.md).
    successor_of: str = Field(default="", max_length=36)
    intents: list[BridgeIntentIn] = Field(..., min_length=1, max_length=500)


class BridgeVideoSubmitIn(BridgeSubmitIn):
    kind: Literal["video"]  # type: ignore[assignment]
    intents: list[BridgeVideoIntentIn] = Field(..., min_length=1, max_length=kinds.MAX_INTENTS_HARD["video"])  # type: ignore[assignment]


class BridgeSpeechSubmitIn(BridgeSubmitIn):
    kind: Literal["speech"]  # type: ignore[assignment]
    intents: list[BridgeSpeechIntentIn] = Field(..., min_length=1, max_length=kinds.MAX_INTENTS_HARD["speech"])  # type: ignore[assignment]


SUBMIT_MODELS: dict[str, type[BridgeSubmitIn]] = {
    kinds.IMAGE: BridgeSubmitIn,
    kinds.VIDEO: BridgeVideoSubmitIn,
    kinds.SPEECH: BridgeSpeechSubmitIn,
}


def _json_error(exc: BridgeError) -> JsonResponse:
    resp = JsonResponse(exc.as_payload(), status=exc.status_code)
    resp["Cache-Control"] = "no-store"
    return resp


def _require_json_content_type(request) -> None:
    """Require Content-Type: application/json (optional charset=utf-8 only); reject others with 415."""
    raw = str(request.headers.get("Content-Type", "") or "").strip()
    if not raw:
        raise BridgeError(
            415,
            "unsupported_media_type",
            "Content-Type must be application/json (UTF-8)",
        )
    parts = [part.strip() for part in raw.split(";")]
    media_type = parts[0].lower()
    if media_type != "application/json":
        raise BridgeError(
            415,
            "unsupported_media_type",
            "Content-Type must be application/json (UTF-8)",
        )
    seen_charset = False
    for param in parts[1:]:
        if not param:
            continue
        if "=" not in param:
            raise BridgeError(
                415,
                "unsupported_media_type",
                "Content-Type contains a malformed parameter",
            )
        key, value = param.split("=", 1)
        key = key.strip().lower()
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1].strip()
        if key == "charset":
            if seen_charset or value.lower() != "utf-8":
                raise BridgeError(
                    415,
                    "unsupported_media_type",
                    "Content-Type charset must be utf-8",
                )
            seen_charset = True
        else:
            raise BridgeError(
                415,
                "unsupported_media_type",
                "Content-Type must be application/json (optional charset=utf-8)",
            )


def _authenticate_bridge_request(
    request, *, operation: str
) -> tuple[BridgeRuntimeConfig, VerifiedCredential, str, Any, tuple[int, str, Any]]:
    """Read-only enforcement of kill switch, direct TLS, Host allowlist, digest-only bearer auth,
    replay headers, account header, and bot freshness. Performs ZERO database writes."""
    config = load_runtime_config()
    assert_direct_tls_and_host(request, config)

    auth_header = str(request.headers.get("Authorization", "") or "")
    if not auth_header.startswith("Bearer "):
        log.warning("Studio bridge %s denied: missing_bearer", operation)
        raise BridgeError(401, "unauthorized", "Authorization: Bearer token is required")
    raw_token = auth_header[7:]
    try:
        credential = verify_bearer_token(raw_token, config)
    except BridgeError as exc:
        log.warning("Studio bridge %s denied: %s", operation, exc.code)
        raise

    try:
        replay_ctx = validate_replay_headers(
            request,
            service_id=credential.service_id,
            skew_seconds=config.timestamp_skew_seconds,
        )
    except BridgeError as exc:
        log.warning(
            "Studio bridge %s replay denied for service=%s fp=%s: %s",
            operation,
            credential.service_id,
            credential.fingerprint,
            exc.code,
        )
        raise

    studio_account_id = str(request.headers.get("X-Studio-Account-Id", "") or "").strip()
    if not studio_account_id or len(studio_account_id) > 128:
        raise BridgeError(400, "missing_studio_account_id", "X-Studio-Account-Id header is required")

    registry = webhooks.get_registry()
    if registry is None or config.policy.bot_name not in registry:
        raise BridgeError(503, "bot_unavailable", f"Target bot {config.policy.bot_name!r} is not loaded")
    # Force ReloadingRegistry freshness check when available so role policy cannot lag behind disk changes.
    if hasattr(registry, "_checked"):
        registry._checked = 0.0
    bot = registry.get(config.policy.bot_name)
    if bot is None:
        raise BridgeError(503, "bot_unavailable", f"Target bot {config.policy.bot_name!r} is not loaded")
    assert_registry_bot_fresh(registry, bot)
    return config, credential, studio_account_id, bot, replay_ctx


@router.post("/submit")
def submit_render_job(request):
    """Submit 1..500 finite H3 preview intents for a verified Studio account and approved project."""
    try:
        config, credential, studio_account_id, bot, replay_ctx = _authenticate_bridge_request(
            request, operation="submit"
        )
        _require_json_content_type(request)
        try:
            body = request.read(4 * 1024 * 1024 + 1)
            if len(body) > 4 * 1024 * 1024:
                raise BridgeError(413, "payload_too_large", "Request body exceeds 4 MiB")
            raw_body = json.loads((body or b"").decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BridgeError(400, "invalid_json", "Request body must be valid UTF-8 JSON") from exc
        if not isinstance(raw_body, dict):
            raise BridgeError(400, "invalid_json", "Request body must be a JSON object")
        raw_kind = raw_body.get("kind", kinds.DEFAULT_KIND)
        if not isinstance(raw_kind, str) or raw_kind not in SUBMIT_MODELS:
            raise BridgeError(
                400, "invalid_payload", "Request payload failed strict schema validation", extra={"fields": ["kind"]}
            )
        try:
            validated = SUBMIT_MODELS[raw_kind].model_validate(raw_body)
        except ValidationError as exc:
            # Never echo raw values that could contain sensitive caller input.
            fields = sorted({".".join(str(p) for p in err.get("loc", ())) for err in exc.errors()})
            raise BridgeError(
                400,
                "invalid_payload",
                "Request payload failed strict schema validation",
                extra={"fields": fields},
            ) from None

        idempotency_key = str(request.headers.get("Idempotency-Key", "") or "").strip()
        job_data, is_replay = submit_bridge_job(
            config=config,
            credential=credential,
            bot=bot,
            studio_account_id=studio_account_id,
            idempotency_key=idempotency_key,
            payload=validated.model_dump(),
            replay_nonce=replay_ctx,
        )
        resp = JsonResponse(job_data, status=200 if is_replay else 201)
        resp["Cache-Control"] = "no-store"
        if is_replay:
            resp["X-Idempotent-Replay"] = "true"
        return resp
    except BridgeError as exc:
        return _json_error(exc)


@router.get("/jobs/by-idempotency/{idempotency_key}")
def job_status_by_idempotency(request, idempotency_key: str, studio_project_id: str | None = None):
    """Look up an existing bridge job by Idempotency-Key (for safe unknown-POST reconciliation)."""
    try:
        config, credential, studio_account_id, bot, replay_ctx = _authenticate_bridge_request(
            request, operation="status"
        )
        data = get_bridge_job_by_idempotency(
            config=config,
            credential=credential,
            bot=bot,
            studio_account_id=studio_account_id,
            idempotency_key=idempotency_key,
            expected_project_id=studio_project_id.strip() if studio_project_id else None,
            replay_nonce=replay_ctx,
        )
        resp = JsonResponse(data, status=200)
        resp["Cache-Control"] = "no-store"
        return resp
    except BridgeError as exc:
        return _json_error(exc)


@router.get("/jobs/{job_id}")
def job_status(request, job_id: str, studio_project_id: str | None = None):
    """Query live status and verified artifact metadata for a bound bridge job."""
    try:
        config, credential, studio_account_id, bot, replay_ctx = _authenticate_bridge_request(
            request, operation="status"
        )
        data = get_bridge_job_status(
            config=config,
            credential=credential,
            bot=bot,
            studio_account_id=studio_account_id,
            job_id=job_id,
            expected_project_id=studio_project_id.strip() if studio_project_id else None,
            replay_nonce=replay_ctx,
        )
        resp = JsonResponse(data, status=200)
        resp["Cache-Control"] = "no-store"
        return resp
    except BridgeError as exc:
        return _json_error(exc)


@router.get("/jobs/{job_id}/artifacts/{artifact_id}")
def read_artifact(request, job_id: str, artifact_id: str, studio_project_id: str | None = None):
    """Stream verified bounded bytes for a completed artifact bound to the originating job and project."""
    try:
        config, credential, studio_account_id, bot, replay_ctx = _authenticate_bridge_request(
            request, operation="artifact_read"
        )
        artifact, verified = read_bridge_artifact(
            config=config,
            credential=credential,
            bot=bot,
            studio_account_id=studio_account_id,
            job_id=job_id,
            artifact_id=artifact_id,
            expected_project_id=studio_project_id.strip() if studio_project_id else None,
            replay_nonce=replay_ctx,
        )
        if verified.is_streaming:
            # MP4/WAV stream from the private verified snapshot (never the source path).
            resp = StreamingHttpResponse(
                verified.iter_chunks(close=True), content_type=verified.content_type, status=200
            )
            resp["Content-Length"] = str(verified.size_bytes)
        else:
            resp = HttpResponse(verified.raw, content_type=verified.content_type, status=200)
        resp["Cache-Control"] = "no-store"
        resp["X-Content-Type-Options"] = "nosniff"
        resp["X-Artifact-SHA256"] = verified.sha256
        resp["X-Artifact-Size"] = str(verified.size_bytes)
        resp["X-Artifact-Kind"] = artifact.artifact_kind
        resp["X-Bridge-Synthetic-Fixture"] = "true" if artifact.is_fixture else "false"
        resp["X-Bridge-Job-Id"] = str(artifact.job_id)
        resp["X-Bridge-Intent-Id"] = artifact.intent.intent_id
        resp["X-Bridge-Project-Id"] = artifact.studio_project_id
        resp["X-Bridge-Script-SHA256"] = artifact.script_content_sha256
        return resp
    except BridgeError as exc:
        return _json_error(exc)
