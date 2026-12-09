"""Storytime image queue access for the Studio render bridge receiver.

Writes: the receiver never writes the queue. Enqueue, free authorization and
auto-drain happen only inside the restricted service turn that PR #457's
intake runs, through the bot's own ``ryan_image_queue_*`` tools, each one
reviewed by the role policy reviewer. ``StorytimeBotQueueAdapter``'s write
methods therefore still fail closed.

Reads: ``StorytimeBotQueueAdapter.read_status`` is a read-only projection of
the loaded Storytime bot's queue tables (``ImageJob``, ``ImageJobEvent``,
``RyanImageApproval``, ``ImageQueueControl``) for the exact globally bound
queue intent ids of one bridge job. It runs no tool, builds no
``ToolContext`` and takes no actor, and changes nothing.

``FixtureRenderQueueAdapter`` is an in-memory, test-only queue the test bot's
tools write through (with the real service turn's ``ToolContext``).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import wave
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from PIL import Image

from ergonaut.studio_bridge.config import BridgeError
from ergonaut.studio_bridge.kinds import ALL_BOT_TOOLS, IMAGE, SPEECH, VIDEO, spec_for
from ergonaut.studio_bridge.queue_ids import queue_intent_id

FREE_COST_BASIS = "lee_2026-11-30_1824_utc_ryan_hosted_free_v1"
ALLOWLISTED_BOT_TOOLS = ALL_BOT_TOOLS  # derived from the single kinds table
RECONCILIATION_STATES = frozenset(
    {
        "ambiguous",
        "unknown",
        "remote_missing",
        "download_failed",
        "dispatching",
        "budget_denied",
        "done_unreconciled",
        "charge_settled_output_unknown",
    }
)


class RenderQueueAdapter(Protocol):
    """Minimal queue contract between the Studio render bridge receiver and the Storytime queue."""

    is_fixture: bool

    def enqueue(self, ctx: Any, *, items_json: str, job: str, kind: str = IMAGE) -> dict[str, Any]: ...

    def authorize_free(
        self, ctx: Any, *, project: str, episode: str, intent_ids_json: str, job: str, kind: str = IMAGE
    ) -> dict[str, Any]: ...

    def set_auto(
        self, ctx: Any, *, project: str, episode: str, enabled: bool, reason: str, kind: str = IMAGE
    ) -> dict[str, Any]: ...

    def preflight(self, bot: Any, *, required_tools: tuple[str, ...] = (), kind: str = IMAGE) -> None: ...

    def read_status(
        self, bot: Any, *, project: str, episode: str, intent_ids: list[str], job: str, kind: str = IMAGE
    ) -> dict[str, Any]: ...

    def artifact_root(self, bot: Any) -> Path: ...


class StorytimeBotQueueAdapter:
    """Legitimate adapter invoking the loaded Storytime bot's H3 queue facade functions."""

    is_fixture: bool = False

    def _iter_tool_modules(self, bot: Any) -> Iterator[Any]:
        yield from getattr(bot, "tool_modules", ()) or ()
        skill_modules = getattr(bot, "skill_tool_modules", None)
        if isinstance(skill_modules, dict):
            yield from skill_modules.values()

    def _resolve_tool(self, ctx: Any, name: str):
        if name not in ALLOWLISTED_BOT_TOOLS:
            raise BridgeError(403, "tool_not_allowed", f"Tool {name!r} is not on the bridge allowlist")
        bot = getattr(ctx, "bot", None)
        if bot is None:
            raise BridgeError(503, "queue_unavailable", "Storytime bot is not loaded")
        for module in self._iter_tool_modules(bot):
            for tool in getattr(module, "tools", ()) or ():
                if getattr(tool, "name", "") == name:
                    return tool.function
        raise BridgeError(503, "queue_unavailable", f"Storytime queue tool {name!r} is not available on loaded bot")

    def _call(self, ctx: Any, name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        # PR #453 refuses service actors; direct calls would bypass its policy gates.
        raise BridgeError(
            503,
            "service_actor_policy_unsupported",
            "Service actor queue dispatch requires an integrated runtime policy gate",
        )

    def enqueue(self, ctx: Any, *, items_json: str, job: str, kind: str = IMAGE) -> dict[str, Any]:
        return self._call(ctx, spec_for(kind).enqueue_tool, items_json=items_json, job=job)

    def authorize_free(
        self, ctx: Any, *, project: str, episode: str, intent_ids_json: str, job: str, kind: str = IMAGE
    ) -> dict[str, Any]:
        return self._call(
            ctx,
            spec_for(kind).authorize_tool,
            project=project,
            episode=episode,
            intent_ids_json=intent_ids_json,
            job=job,
        )

    def set_auto(
        self, ctx: Any, *, project: str, episode: str, enabled: bool, reason: str, kind: str = IMAGE
    ) -> dict[str, Any]:
        tool = spec_for(kind).auto_tool
        if not tool:
            raise BridgeError(403, "tool_not_allowed", f"No auto-drain tool exists for {kind} jobs")
        return self._call(ctx, tool, project=project, episode=episode, enabled=enabled, reason=reason)

    def _resolve_tables(self, bot: Any) -> tuple[Any, Any, Any, Any]:
        if bot is None or not callable(getattr(bot, "table", None)):
            raise BridgeError(503, "queue_unavailable", "Storytime bot is not loaded")
        try:
            return (
                bot.table("ImageJob"),
                bot.table("ImageJobEvent"),
                bot.table("RyanImageApproval"),
                bot.table("ImageQueueControl"),
            )
        except LookupError as exc:
            raise BridgeError(503, "queue_unavailable", "Storytime queue tables are not available") from exc

    def _has_tool(self, bot: Any, name: str) -> bool:
        for module in self._iter_tool_modules(bot):
            for tool in getattr(module, "tools", ()) or ():
                if getattr(tool, "name", "") == name:
                    return True
        return False

    def preflight(self, bot: Any, *, required_tools: tuple[str, ...] = (), kind: str = IMAGE) -> None:
        """Read-only check that the loaded Storytime bot exposes required queue tables and tools.

        Video and speech stay CLOSED here: the real bot's status tables for them are not
        confirmed, so the read-only projection is unavailable until it is added deliberately.
        """
        if kind != IMAGE:
            raise BridgeError(503, "kind_unavailable", f"Storytime {kind} queue is not available on this bridge")
        self._resolve_tables(bot)
        for name in required_tools:
            if name not in ALLOWLISTED_BOT_TOOLS:
                raise BridgeError(403, "tool_not_allowed", f"Tool {name!r} is not on the bridge allowlist")
            if not self._has_tool(bot, name):
                raise BridgeError(
                    503, "queue_unavailable", f"Storytime queue tool {name!r} is not available on loaded bot"
                )

    def read_status(
        self, bot: Any, *, project: str, episode: str, intent_ids: list[str], job: str, kind: str = IMAGE
    ) -> dict[str, Any]:
        """Read-only projection of the bound intents' queue rows (no tool, no actor)."""
        if kind != IMAGE:
            raise BridgeError(503, "kind_unavailable", f"Storytime {kind} queue is not available on this bridge")
        jobs_t, events_t, approvals_t, control_t = self._resolve_tables(bot)
        wanted = sorted(set(intent_ids))
        rows = []
        for row in jobs_t.objects.filter(project=project, episode=episode, intent_id__in=wanted).order_by("intent_id"):
            origin = events_t.objects.filter(job=row, note="Ryan source scope").order_by("pk").first()
            evidence = origin.evidence if origin is not None and isinstance(origin.evidence, dict) else {}
            rows.append(
                {
                    "intent_id": row.intent_id,
                    "state": row.state,
                    "fingerprint": row.fingerprint,
                    "provider_ref": row.provider_ref,
                    "output": row.output,
                    "sha256": row.sha256,
                    "job": str(evidence.get("job") or ""),
                    "closed_out": False,
                }
            )
        free = [
            grant
            for grant in approvals_t.objects.filter(project=project, episode=episode, job=job, revoked=False)
            if grant.approval_decision == {"cost_basis": FREE_COST_BASIS} and grant.card == FREE_COST_BASIS
        ]
        covered = {intent for grant in free for intent in (grant.members or {})}
        control = control_t.objects.filter(project=project, episode=episode).first()
        return {
            "jobs": rows,
            "paused": control.paused if control is not None else True,
            "pause_reason": (control.reason if control is not None else "") or "",
            "free_authorization": {
                "authorized": bool(wanted) and set(wanted) <= covered,
                "authorization_id": str(free[0].pk) if free else "",
                "cost_basis": FREE_COST_BASIS if free else "",
            },
        }

    def artifact_root(self, bot: Any) -> Path:
        plugin = bot.plugin("local_shell") if bot is not None and callable(getattr(bot, "plugin", None)) else None
        root = getattr(plugin, "root", None)
        if not root:
            raise BridgeError(503, "artifact_root_unavailable", "Storytime workspace root is not configured")
        resolved = Path(root).resolve()
        if not resolved.is_dir():
            raise BridgeError(503, "artifact_root_unavailable", "Storytime workspace root directory does not exist")
        return resolved


@dataclass
class _FixtureRow:
    intent_id: str
    project: str
    episode: str
    fingerprint: str
    job: str
    state: str = "queued"
    provider_ref: str = ""
    output: str = ""
    sha256: str = ""
    closed_out: bool = False
    kind: str = IMAGE
    provider: str = ""
    model: str = ""
    has_audio: bool | None = None


# Item keys the fixture (a thin fake of the expected bot tools) accepts per kind.
FIXTURE_ITEM_KEYS: dict[str, frozenset[str]] = {
    IMAGE: frozenset(
        {
            "intent_id",
            "project",
            "episode",
            "shot",
            "revision",
            "attempt",
            "provider",
            "model",
            "prompt",
            "params",
            "references",
        }
    ),
    VIDEO: frozenset(
        {
            "intent_id",
            "project",
            "episode",
            "shot",
            "revision",
            "attempt",
            "provider",
            "model",
            "prompt",
            "seconds",
            "aspect_ratio",
            "speed",
            "first_frame",
            "first_frame_sha256",
            "job",
        }
    ),
    SPEECH: frozenset(
        {
            "intent_id",
            "project",
            "episode",
            "revision",
            "attempt",
            "provider",
            "model",
            "text",
            "language",
            "seed",
            "voice",
            "instruct",
            "voice_description",
        }
    ),
}


class FixtureRenderQueueAdapter:
    """Explicitly segregated offline/test fixture queue adapter.

    NEVER enabled in production. Produces synthetic PNG fixtures marked
    ``is_fixture=True`` / ``artifact_kind='synthetic_fixture'`` strictly under an
    isolated temporary directory so fixture runs can never be confused with live
    provider renders.
    """

    is_fixture: bool = True

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.rows: dict[tuple[str, str, str], _FixtureRow] = {}
        self.authorizations: dict[int, dict[str, Any]] = {}
        self.auto_scopes: dict[tuple[str, str], dict[str, Any]] = {}
        self.paused_scopes: dict[tuple[str, str], tuple[bool, str]] = {}
        self._next_auth_id = 1
        self.enqueue_calls: int = 0
        self.enqueue_calls_by_kind: list[str] = []
        self.authorize_calls_by_kind: list[str] = []
        self.missing_tools: set[str] = set()
        self.authorize_calls: int = 0
        self.auto_calls: int = 0
        self.last_ctx: Any = None
        self.status_reads: int = 0

    def enqueue(self, ctx: Any, *, items_json: str, job: str, kind: str = IMAGE) -> dict[str, Any]:
        self.enqueue_calls += 1
        self.last_ctx = ctx
        spec = spec_for(kind)
        allowed_keys = FIXTURE_ITEM_KEYS[kind]
        items = json.loads(items_json)
        created, existing = [], []
        for item in items:
            if set(item) - allowed_keys:
                raise BridgeError(400, "queue_validation_failed", f"Unsupported {kind} intent keys in enqueue payload")
            if (item.get("provider"), item.get("model")) != (spec.route_provider, spec.route_model):
                raise BridgeError(403, "queue_route_forbidden", "Queue refuses a route other than the fixed binding")
            if kind == VIDEO and (item.get("seconds"), item.get("aspect_ratio")) != (5, "9:16"):
                raise BridgeError(400, "queue_validation_failed", "Video recipe is fixed at 5s 9:16")
            row_job = str(item.get("job") or job) if kind == VIDEO else job
            project = item["project"]
            episode = item["episode"]
            intent_id = item["intent_id"]
            if kind == IMAGE:
                req_body = {
                    "provider": item["provider"],
                    "model": item["model"],
                    "prompt": item["prompt"],
                    "params": item["params"],
                    "references": item["references"],
                }
            else:
                req_body = {k: v for k, v in item.items() if k != "job"}
            fingerprint = hashlib.sha256(
                json.dumps(req_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            ).hexdigest()
            key = (project, episode, intent_id)
            if key in self.rows:
                row = self.rows[key]
                if row.fingerprint != fingerprint or row.job != row_job or row.kind != kind:
                    raise BridgeError(409, "intent_conflict", "Intent already exists with different fingerprint or job")
                existing.append(intent_id)
                continue
            self.rows[key] = _FixtureRow(
                intent_id=intent_id,
                project=project,
                episode=episode,
                fingerprint=fingerprint,
                job=row_job,
                kind=kind,
                provider=item["provider"],
                model=item["model"],
            )
            self.paused_scopes.setdefault((project, episode), (True, ""))
            created.append(intent_id)
        self.enqueue_calls_by_kind.append(kind)
        return {"created": created, "existing": existing, "job": job}

    def authorize_free(
        self, ctx: Any, *, project: str, episode: str, intent_ids_json: str, job: str, kind: str = IMAGE
    ) -> dict[str, Any]:
        self.authorize_calls += 1
        self.authorize_calls_by_kind.append(kind)
        self.last_ctx = ctx
        ids = json.loads(intent_ids_json)
        for intent_id in ids:
            row = self.rows.get((project, episode, intent_id))
            if row is None or row.job != job or row.state != "queued" or row.kind != kind:
                raise BridgeError(403, "queue_permission_denied", "Free authorization requires exact queued intents")
        auth_id = self._next_auth_id
        self._next_auth_id += 1
        self.authorizations[auth_id] = {
            "project": project,
            "episode": episode,
            "intents": list(ids),
            "kind": kind,
            "job": job,
            "cost_basis": FREE_COST_BASIS,
            "revoked": False,
        }
        paused, reason = self.paused_scopes.get((project, episode), (True, ""))
        if paused and not reason:
            self.paused_scopes[(project, episode)] = (False, "")
        return {"authorization_id": auth_id, "intents": ids, "cost_basis": FREE_COST_BASIS}

    def set_auto(
        self, ctx: Any, *, project: str, episode: str, enabled: bool, reason: str, kind: str = IMAGE
    ) -> dict[str, Any]:
        self.auto_calls += 1
        self.last_ctx = ctx
        if not spec_for(kind).auto_tool:
            raise BridgeError(403, "tool_not_allowed", f"No auto-drain tool exists for {kind} jobs")
        self.auto_scopes[(project, episode)] = {"enabled": enabled, "reason": reason}
        paused, _ = self.paused_scopes.get((project, episode), (False, ""))
        return {"project": project, "episode": episode, "auto": enabled, "paused": paused, "max_in_flight": 2}

    def complete_intent_with_synthetic_png(
        self,
        *,
        project: str,
        episode: str,
        intent_id: str,
        color: tuple[int, int, int] = (40, 120, 200),
        size: tuple[int, int] = (64, 64),
        provider_ref: str = "gj_fixture_0001",
    ) -> tuple[str, str]:
        """Write a deterministic synthetic PNG fixture under the isolated fixture root."""
        row = self.rows[(project, episode, queue_intent_id(intent_id))]
        buf = io.BytesIO()
        img = Image.new("RGB", size, color=color)
        img.save(buf, format="PNG")
        raw = buf.getvalue()
        digest = hashlib.sha256(raw).hexdigest()
        relpath = f"fixtures/{project}/{episode}/{intent_id}.png"
        target = self.root / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        row.state = "done"
        row.provider_ref = provider_ref
        row.output = relpath
        row.sha256 = digest
        return relpath, digest

    def _complete_media(
        self, *, project: str, episode: str, intent_id: str, raw: bytes, suffix: str, provider_ref: str
    ) -> tuple[str, str]:
        row = self.rows[(project, episode, queue_intent_id(intent_id))]
        digest = hashlib.sha256(raw).hexdigest()
        relpath = f"fixtures/{project}/{episode}/{intent_id}{suffix}"
        target = self.root / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        row.state = "done"
        row.provider_ref = provider_ref
        row.output = relpath
        row.sha256 = digest
        return relpath, digest

    def complete_intent_with_synthetic_mp4(
        self,
        *,
        project: str,
        episode: str,
        intent_id: str,
        has_audio: bool | None = False,
        provider_ref: str = "sj_fixture_0001",
    ) -> tuple[str, str]:
        raw = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 256
        out = self._complete_media(
            project=project, episode=episode, intent_id=intent_id, raw=raw, suffix=".mp4", provider_ref=provider_ref
        )
        self.rows[(project, episode, queue_intent_id(intent_id))].has_audio = has_audio
        return out

    def complete_intent_with_synthetic_wav(
        self, *, project: str, episode: str, intent_id: str, frames: int = 2400, provider_ref: str = "sp_fixture_0001"
    ) -> tuple[str, str]:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            w.writeframes(b"\0\0" * frames)
        return self._complete_media(
            project=project,
            episode=episode,
            intent_id=intent_id,
            raw=buf.getvalue(),
            suffix=".wav",
            provider_ref=provider_ref,
        )

    def mark_intent_state(
        self,
        *,
        project: str,
        episode: str,
        intent_id: str,
        state: str,
        provider_ref: str = "",
        output: str = "",
        sha256: str = "",
        closed_out: bool = False,
    ) -> None:
        row = self.rows[(project, episode, queue_intent_id(intent_id))]
        row.state = state
        row.provider_ref = provider_ref
        row.output = output
        row.sha256 = sha256
        row.closed_out = closed_out

    def pause_scope(self, *, project: str, episode: str, reason: str) -> None:
        self.paused_scopes[(project, episode)] = (True, reason)

    def preflight(self, bot: Any, *, required_tools: tuple[str, ...] = (), kind: str = IMAGE) -> None:
        for name in required_tools:
            if name not in ALLOWLISTED_BOT_TOOLS:
                raise BridgeError(403, "tool_not_allowed", f"Tool {name!r} is not on the bridge allowlist")
            if name in self.missing_tools:
                raise BridgeError(503, "queue_unavailable", f"Storytime queue tool {name!r} is not available")

    def read_status(
        self, bot: Any, *, project: str, episode: str, intent_ids: list[str], job: str, kind: str = IMAGE
    ) -> dict[str, Any]:
        self.status_reads += 1
        wanted = set(intent_ids)
        rows = [
            {
                "intent_id": row.intent_id,
                "state": row.state,
                "fingerprint": row.fingerprint,
                "provider_ref": row.provider_ref,
                "output": row.output,
                "sha256": row.sha256,
                "job": row.job,
                "closed_out": row.closed_out,
                **({"provider": row.provider, "model": row.model} if kind != IMAGE else {}),
                **({"has_audio": row.has_audio} if kind == VIDEO and row.has_audio is not None else {}),
            }
            for (proj, ep, intent), row in sorted(self.rows.items())
            if proj == project and ep == episode and intent in wanted and row.kind == kind
        ]
        paused, pause_reason = self.paused_scopes.get((project, episode), (True, ""))
        auth = next(
            (
                (auth_id, a)
                for auth_id, a in self.authorizations.items()
                if a["project"] == project
                and a["episode"] == episode
                and a["job"] == job
                and a.get("kind", IMAGE) == kind
                and not a["revoked"]
            ),
            None,
        )
        auto = self.auto_scopes.get((project, episode))
        return {
            "jobs": rows,
            "paused": paused,
            "pause_reason": pause_reason,
            "free_authorization": {
                "authorized": auth is not None and bool(wanted) and wanted <= set(auth[1]["intents"]),
                "authorization_id": str(auth[0]) if auth else "",
                "cost_basis": FREE_COST_BASIS if auth else "",
            },
            "auto_drain": {"enabled": bool(auto and auto["enabled"])},
        }

    def artifact_root(self, bot: Any) -> Path:
        return self.root


_ADAPTER_OVERRIDE: RenderQueueAdapter | None = None


@contextlib.contextmanager
def override_queue_adapter(adapter: RenderQueueAdapter) -> Iterator[RenderQueueAdapter]:
    """Test-only helper to inject a fixture or mock queue adapter."""
    global _ADAPTER_OVERRIDE
    previous = _ADAPTER_OVERRIDE
    _ADAPTER_OVERRIDE = adapter
    try:
        yield adapter
    finally:
        _ADAPTER_OVERRIDE = previous


def get_queue_adapter(*, allow_fixture: bool) -> RenderQueueAdapter:
    """Return the active queue adapter, failing closed if fixture mode is disallowed."""
    if _ADAPTER_OVERRIDE is not None:
        if getattr(_ADAPTER_OVERRIDE, "is_fixture", False) and not allow_fixture:
            raise BridgeError(
                403,
                "fixture_adapter_forbidden",
                "Synthetic fixture queue adapter is disabled in this environment",
            )
        return _ADAPTER_OVERRIDE
    return StorytimeBotQueueAdapter()
