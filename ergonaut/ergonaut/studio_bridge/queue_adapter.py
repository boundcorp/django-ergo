"""Adapter facade to the Storytime durable Ryan H3 image queue and segregated test fixture adapter.

Production mode uses ``StorytimeBotQueueAdapter``, which calls ONLY the four
explicitly allowlisted queue facade functions on the loaded ``storytime`` bot
(``ryan_image_queue_enqueue``, ``ryan_image_queue_authorize_free``,
``ryan_image_queue_status``, ``ryan_image_queue_auto``) with a legitimate
``ToolContext`` bound to the previously authenticated owner session.

Paid functions (``ryan_image_queue_approve``, ``image_queue_grant``) and
arbitrary tools are never resolved or exposed.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from PIL import Image

from ergonaut.studio_bridge.config import BridgeError

FREE_COST_BASIS = "lee_2026-11-30_1824_utc_ryan_hosted_free_v1"
ALLOWLISTED_BOT_TOOLS = frozenset(
    {
        "ryan_image_queue_enqueue",
        "ryan_image_queue_authorize_free",
        "ryan_image_queue_status",
        "ryan_image_queue_auto",
    }
)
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

    def enqueue(self, ctx: Any, *, items_json: str, job: str) -> dict[str, Any]: ...

    def authorize_free(
        self, ctx: Any, *, project: str, episode: str, intent_ids_json: str, job: str
    ) -> dict[str, Any]: ...

    def set_auto(self, ctx: Any, *, project: str, episode: str, enabled: bool, reason: str) -> dict[str, Any]: ...

    def status(self, ctx: Any, *, project: str, episode: str) -> dict[str, Any]: ...

    def artifact_root(self, ctx: Any) -> Path: ...


class StorytimeBotQueueAdapter:
    """Legitimate adapter invoking the loaded Storytime bot's H3 queue facade functions."""

    is_fixture: bool = False

    def _resolve_tool(self, ctx: Any, name: str):
        if name not in ALLOWLISTED_BOT_TOOLS:
            raise BridgeError(403, "tool_not_allowed", f"Tool {name!r} is not on the bridge allowlist")
        bot = getattr(ctx, "bot", None)
        if bot is None:
            raise BridgeError(503, "queue_unavailable", "Storytime bot is not loaded")
        for module in getattr(bot, "tool_modules", ()) or ():
            for tool in getattr(module, "tools", ()) or ():
                if getattr(tool, "name", "") == name:
                    return tool.function
        raise BridgeError(503, "queue_unavailable", f"Storytime queue tool {name!r} is not available on loaded bot")

    def _call(self, ctx: Any, name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        func = self._resolve_tool(ctx, name)
        try:
            result = func(ctx, *args, **kwargs)
        except BridgeError:
            raise
        except PermissionError as exc:
            raise BridgeError(403, "queue_permission_denied", str(exc) or "Queue refused operation") from exc
        except ValueError as exc:
            raise BridgeError(400, "queue_validation_failed", str(exc) or "Queue rejected request") from exc
        except Exception as exc:  # noqa: BLE001 — fail closed without leaking internals
            raise BridgeError(502, "queue_adapter_error", f"Storytime queue error: {type(exc).__name__}") from exc
        if not isinstance(result, dict):
            raise BridgeError(502, "queue_adapter_error", f"Storytime queue tool {name!r} returned non-dict response")
        return result

    def enqueue(self, ctx: Any, *, items_json: str, job: str) -> dict[str, Any]:
        return self._call(ctx, "ryan_image_queue_enqueue", items_json=items_json, job=job)

    def authorize_free(self, ctx: Any, *, project: str, episode: str, intent_ids_json: str, job: str) -> dict[str, Any]:
        return self._call(
            ctx,
            "ryan_image_queue_authorize_free",
            project=project,
            episode=episode,
            intent_ids_json=intent_ids_json,
            job=job,
        )

    def set_auto(self, ctx: Any, *, project: str, episode: str, enabled: bool, reason: str) -> dict[str, Any]:
        return self._call(
            ctx,
            "ryan_image_queue_auto",
            project=project,
            episode=episode,
            enabled=enabled,
            reason=reason,
        )

    def status(self, ctx: Any, *, project: str, episode: str) -> dict[str, Any]:
        return self._call(ctx, "ryan_image_queue_status", project=project, episode=episode)

    def artifact_root(self, ctx: Any) -> Path:
        bot = getattr(ctx, "bot", None)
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
        self.authorize_calls: int = 0
        self.auto_calls: int = 0
        self.last_ctx: Any = None

    def enqueue(self, ctx: Any, *, items_json: str, job: str) -> dict[str, Any]:
        self.enqueue_calls += 1
        self.last_ctx = ctx
        allowed_keys = {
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
        items = json.loads(items_json)
        created, existing = [], []
        for item in items:
            if set(item) - allowed_keys:
                raise BridgeError(400, "queue_validation_failed", "Unsupported H3 intent keys in enqueue payload")
            project = item["project"]
            episode = item["episode"]
            intent_id = item["intent_id"]
            req_body = {
                "provider": item["provider"],
                "model": item["model"],
                "prompt": item["prompt"],
                "params": item["params"],
                "references": item["references"],
            }
            fingerprint = hashlib.sha256(
                json.dumps(req_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            ).hexdigest()
            key = (project, episode, intent_id)
            if key in self.rows:
                row = self.rows[key]
                if row.fingerprint != fingerprint or row.job != job:
                    raise BridgeError(409, "intent_conflict", "Intent already exists with different fingerprint or job")
                existing.append(intent_id)
                continue
            self.rows[key] = _FixtureRow(
                intent_id=intent_id,
                project=project,
                episode=episode,
                fingerprint=fingerprint,
                job=job,
            )
            self.paused_scopes.setdefault((project, episode), (True, ""))
            created.append(intent_id)
        return {"created": created, "existing": existing, "job": job}

    def authorize_free(self, ctx: Any, *, project: str, episode: str, intent_ids_json: str, job: str) -> dict[str, Any]:
        self.authorize_calls += 1
        self.last_ctx = ctx
        ids = json.loads(intent_ids_json)
        for intent_id in ids:
            row = self.rows.get((project, episode, intent_id))
            if row is None or row.job != job or row.state != "queued":
                raise BridgeError(403, "queue_permission_denied", "Free authorization requires exact queued intents")
        auth_id = self._next_auth_id
        self._next_auth_id += 1
        self.authorizations[auth_id] = {
            "project": project,
            "episode": episode,
            "intents": list(ids),
            "job": job,
            "cost_basis": FREE_COST_BASIS,
            "revoked": False,
        }
        paused, reason = self.paused_scopes.get((project, episode), (True, ""))
        if paused and not reason:
            self.paused_scopes[(project, episode)] = (False, "")
        return {"authorization_id": auth_id, "intents": ids, "cost_basis": FREE_COST_BASIS}

    def set_auto(self, ctx: Any, *, project: str, episode: str, enabled: bool, reason: str) -> dict[str, Any]:
        self.auto_calls += 1
        self.last_ctx = ctx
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
        row = self.rows[(project, episode, intent_id)]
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
        row = self.rows[(project, episode, intent_id)]
        row.state = state
        row.provider_ref = provider_ref
        row.output = output
        row.sha256 = sha256
        row.closed_out = closed_out

    def pause_scope(self, *, project: str, episode: str, reason: str) -> None:
        self.paused_scopes[(project, episode)] = (True, reason)

    def status(self, ctx: Any, *, project: str, episode: str) -> dict[str, Any]:
        self.last_ctx = ctx
        rows = [
            {
                "intent_id": row.intent_id,
                "state": row.state,
                "fingerprint": row.fingerprint,
                "provider_ref": row.provider_ref,
                "reservation_ref": "",
                "exposure_bound_usd": "0",
                "actual_usd": "0",
                "output": row.output,
                "sha256": row.sha256,
                "job": row.job,
                "closed_out": row.closed_out,
            }
            for (proj, ep, _), row in sorted(self.rows.items())
            if proj == project and ep == episode
        ]
        paused, pause_reason = self.paused_scopes.get((project, episode), (False, ""))
        auto = self.auto_scopes.get((project, episode), {"enabled": False, "reason": ""})
        blocked = [r["intent_id"] for r in rows if r["state"] in RECONCILIATION_STATES]
        return {
            "jobs": rows,
            "paused": paused,
            "pause_reason": pause_reason,
            "auto_drain": {"enabled": bool(auto["enabled"]), "reason": auto["reason"], "max_in_flight": 2},
            "blocked_for_reconciliation": blocked,
        }

    def artifact_root(self, ctx: Any) -> Path:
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
