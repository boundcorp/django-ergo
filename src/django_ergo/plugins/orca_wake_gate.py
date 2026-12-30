"""Orca pre-wake liveness gate for ``django_ergo.bots.wakes``."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any

from django.utils import timezone

from django_ergo.bots.wakes import PreWakeGateContext
from django_ergo.bots.wakes import PreWakeGateDecision
from django_ergo.conversation.models import Worker
from django_ergo.conversation.models import WorkerStatus
from django_ergo.conversation.spend_guard import is_zero_cash_mode
from django_ergo.decisions.client import resolve_decisions_api_key
from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
from django_ergo.decisions.worker_liveness import MAX_TERMINAL_LINES
from django_ergo.decisions.worker_liveness import WORKER_LIVENESS_PROGRESSING
from django_ergo.decisions.worker_liveness import WorkerLivenessClassifierDecision
from django_ergo.plugins import orca_screen
from django_ergo.settings import api_settings

if TYPE_CHECKING:
    from django_ergo.bots.registry import BotRegistry

logger = logging.getLogger(__name__)

ORCA_WORKER_FUNCTIONS = ("agent:orca", "orca:watch")
SETTLED_DISPATCH_STATUSES = frozenset({"completed", "failed", "cancelled", "abandoned"})
DEFAULT_MIN_CONFIDENCE = 0.80
DEFAULT_MAX_EXTENSIONS = 12
DEFAULT_MAX_WALL_CLOCK_SECONDS = 4 * 60 * 60


@dataclass(frozen=True)
class _WorkerSnapshot:
    agent: str
    dispatch_id: str
    dispatch_status: str
    worker_state: str
    liveness: str
    tail_lines: list[str]
    fingerprint: str
    elapsed_seconds: float
    since_last_output_seconds: float | None
    settled: bool = False


def _to_epoch(dt: datetime) -> float:
    aware = dt if timezone.is_aware(dt) else dt.replace(tzinfo=UTC)
    return aware.timestamp()


def _elapsed_seconds(now: datetime, then: datetime) -> float:
    return max(0.0, _to_epoch(now) - _to_epoch(then))


def _active_orca_workers(session):
    return Worker.objects.filter(
        session=session,
        status__in=(WorkerStatus.QUEUED, WorkerStatus.RUNNING),
        function__in=ORCA_WORKER_FUNCTIONS,
    ).order_by("created_at")


def _find_orca_plugin(bot_name: str, registry: BotRegistry | None):
    from django_ergo.bots import messaging
    from django_ergo.bots import webhooks

    reg = registry or webhooks.get_registry()
    bot = None
    if reg is not None and bot_name in reg:
        bot = reg.get(bot_name)
    elif bot_name in messaging.KNOWN_BOTS:
        bot = messaging.KNOWN_BOTS[bot_name]
    if bot is None:
        return None
    return bot.plugin("orca")


def _decisions_configured(plugin: Any = None) -> bool:
    if not getattr(api_settings, "WAKE_LIVENESS_GATE_ENABLED", True):
        return False
    if plugin is not None and getattr(plugin, "liveness_client", None) is not None:
        return True
    if is_zero_cash_mode():
        return False
    return bool(resolve_decisions_api_key())


def _worker_handle(plugin: Any, worker: Worker) -> dict[str, Any]:
    if worker.function == "orca:watch" and hasattr(plugin, "manager"):
        handle = plugin.manager.worker_handle(worker)
        if isinstance(handle, dict):
            return dict(handle)
    return dict((worker.args or {}).get("handle") or {})


def _read_worker_snapshot(
    plugin: Any, worker: Worker, *, now: datetime
) -> _WorkerSnapshot:
    handle = _worker_handle(plugin, worker)
    dispatch = str(handle.get("dispatch") or "").strip()
    if not dispatch:
        msg = "missing Orca dispatch handle"
        raise ValueError(msg)

    shown = plugin.worker_show_full(dispatch)
    shown_dispatch = shown.get("dispatch") or {}
    shown_worker = shown.get("worker") or {}
    dispatch_status = str(shown_dispatch.get("status") or worker.status or "")
    worker_state = str(shown_worker.get("state") or "")
    liveness = str(
        (shown.get("observation") or {}).get("status")
        or ((shown.get("projection") or {}).get("liveness") or {}).get("verdict")
        or ""
    )
    agent = str(handle.get("agent") or (worker.state or {}).get("agent") or "")
    elapsed = _elapsed_seconds(now, worker.started_at or worker.created_at)

    if dispatch_status in SETTLED_DISPATCH_STATUSES:
        return _WorkerSnapshot(
            agent=agent,
            dispatch_id=dispatch,
            dispatch_status=dispatch_status,
            worker_state=worker_state,
            liveness=liveness,
            tail_lines=[],
            fingerprint="",
            elapsed_seconds=elapsed,
            since_last_output_seconds=None,
            settled=True,
        )

    terminal = str(
        shown_worker.get("agent_terminal_handle")
        or shown_dispatch.get("assignee_handle")
        or handle.get("terminal")
        or handle.get("agy_terminal")
        or ""
    ).strip()
    if not terminal:
        msg = "no agent terminal handle"
        raise ValueError(msg)

    read = plugin.cli_json(
        ["terminal", "read", "--terminal", terminal, "--limit", "100"]
    )
    raw_tail = (read.get("terminal") or {}).get("tail") or []
    clean = orca_screen.clean_lines(raw_tail)[-MAX_TERMINAL_LINES:]
    fingerprint = (
        hashlib.sha256("\n".join(clean).encode("utf-8")).hexdigest() if clean else ""
    )

    timestamps: list[float] = []
    activity_at = ((worker.state or {}).get("activity") or {}).get("at")
    if isinstance(activity_at, int | float) and not isinstance(activity_at, bool):
        timestamps.append(float(activity_at))
    if hasattr(plugin, "epoch"):
        hb = plugin.epoch(shown_dispatch.get("last_heartbeat_at"))
        if hb is not None:
            timestamps.append(hb)
    now_epoch = _to_epoch(now)
    since_last = max(0.0, now_epoch - max(timestamps)) if timestamps else None

    return _WorkerSnapshot(
        agent=agent,
        dispatch_id=dispatch,
        dispatch_status=dispatch_status,
        worker_state=worker_state,
        liveness=liveness,
        tail_lines=clean,
        fingerprint=fingerprint,
        elapsed_seconds=elapsed,
        since_last_output_seconds=since_last,
        settled=False,
    )


def orca_pre_wake_gate_applies(wake: Any, registry: BotRegistry | None = None) -> bool:
    """True when the wake's session has active Orca workers and Decisions is ready."""
    if not getattr(api_settings, "WAKE_LIVENESS_GATE_ENABLED", True):
        return False
    if not _active_orca_workers(wake.session).exists():
        return False
    plugin = _find_orca_plugin(wake.bot_name, registry)
    if plugin is None:
        return False
    return _decisions_configured(plugin)


def _worker_label(worker: Worker, agent: str = "") -> str:
    return agent or worker.title or worker.function


def _evaluate_worker(  # noqa: PLR0911
    worker: Worker,
    plugin: Any,
    classifier: WorkerLivenessClassifierDecision,
    ctx: PreWakeGateContext,
    *,
    min_confidence: float,
) -> tuple[bool, str, str, str]:
    """Evaluate one worker. Returns ``(should_fire, reason, diagnosis_line, fp)``."""
    worker_id = str(worker.pk)
    try:
        snap = _read_worker_snapshot(plugin, worker, now=ctx.now)
    except Exception as exc:  # noqa: BLE001 — fail open on any Orca read failure
        label = _worker_label(worker)
        return (
            True,
            "orca_read_failed",
            f"- worker {worker_id} ({label}): Orca read failed ({exc}); failing open.",
            "",
        )

    label = _worker_label(worker, snap.agent)
    if snap.settled:
        return (
            True,
            "worker_settled",
            f"- worker {worker_id} ({label}): Orca dispatch already {snap.dispatch_status}; waking coordinator.",
            "",
        )
    if not snap.tail_lines:
        return (
            True,
            "empty_terminal",
            f"- worker {worker_id} ({label}): terminal output is empty or unavailable; failing open.",
            "",
        )

    prev_fp = ctx.fingerprints.get(worker_id)
    output_changed = True if prev_fp is None else (snap.fingerprint != prev_fp)
    if not output_changed:
        return (
            True,
            "stale_output",
            f"- worker {worker_id} ({label}): state=stale — terminal output unchanged since last check.",
            snap.fingerprint,
        )

    try:
        result = classifier.classify(
            snap.tail_lines,
            worker_id=worker_id,
            agent=snap.agent,
            worker_status=snap.dispatch_status,
            worker_state=snap.worker_state,
            liveness=snap.liveness,
            elapsed_seconds=snap.elapsed_seconds,
            since_last_output_seconds=snap.since_last_output_seconds,
            output_changed=output_changed,
            extension_count=ctx.extension_count,
            user=ctx.wake.session.user,
            metadata={"wake_id": str(ctx.wake.id), "worker_id": worker_id},
        )
    except Exception as exc:  # noqa: BLE001 — fail open on classifier exception
        return (
            True,
            "classifier_error",
            f"- worker {worker_id} ({label}): liveness classifier raised {type(exc).__name__} ({exc}); failing open.",
            snap.fingerprint,
        )

    if not result.ok:
        detail = result.error_message or (
            result.error_code.value if result.error_code else "unavailable"
        )
        return (
            True,
            "classifier_unavailable",
            f"- worker {worker_id} ({label}): liveness classifier unavailable ({detail}); failing open.",
            snap.fingerprint,
        )

    if result.state != WORKER_LIVENESS_PROGRESSING:
        return (
            True,
            f"worker_{result.state}",
            f"- worker {worker_id} ({label}): state={result.state}, confidence={result.confidence:.2f} — {result.reason}",
            snap.fingerprint,
        )

    if result.confidence < min_confidence:
        return (
            True,
            "low_confidence",
            f"- worker {worker_id} ({label}): state={result.state}, confidence={result.confidence:.2f} (< {min_confidence:.2f}) — {result.reason}",
            snap.fingerprint,
        )

    return (
        False,
        "",
        f"- worker {worker_id} ({label}): state=progressing, confidence={result.confidence:.2f} — {result.reason}",
        snap.fingerprint,
    )


def _ceiling_fire_decision(ctx: PreWakeGateContext) -> PreWakeGateDecision | None:
    max_extensions = int(
        getattr(
            api_settings,
            "WAKE_LIVENESS_MAX_EXTENSIONS",
            DEFAULT_MAX_EXTENSIONS,
        )
    )
    if ctx.extension_count >= max_extensions:
        return PreWakeGateDecision(
            action="fire",
            reason="max_extensions_reached",
            diagnosis=(
                f"- safety ceiling reached: {ctx.extension_count}/{max_extensions} "
                "silent extensions used — forcing coordinator wake."
            ),
        )

    max_wall_clock = float(
        getattr(
            api_settings,
            "WAKE_LIVENESS_MAX_WALL_CLOCK_SECONDS",
            DEFAULT_MAX_WALL_CLOCK_SECONDS,
        )
    )
    wall_elapsed = _elapsed_seconds(ctx.now, ctx.watch_started_at)
    if wall_elapsed >= max_wall_clock:
        return PreWakeGateDecision(
            action="fire",
            reason="max_wall_clock_reached",
            diagnosis=(
                f"- safety ceiling reached: {round(wall_elapsed)}s elapsed "
                f"(>= {round(max_wall_clock)}s limit) — forcing coordinator wake."
            ),
        )
    return None


def _evaluate_all_workers(
    workers: list[Worker],
    plugin: Any,
    classifier: WorkerLivenessClassifierDecision,
    ctx: PreWakeGateContext,
    *,
    min_confidence: float,
) -> PreWakeGateDecision:
    should_fire = False
    fire_reason = ""
    diagnoses: list[str] = []
    new_fingerprints: dict[str, str] = {}

    for worker in workers:
        worker_fire, reason, line, fp = _evaluate_worker(
            worker,
            plugin,
            classifier,
            ctx,
            min_confidence=min_confidence,
        )
        if fp:
            new_fingerprints[str(worker.pk)] = fp
        if line:
            diagnoses.append(line)
        if worker_fire:
            should_fire = True
            fire_reason = fire_reason or reason

    if should_fire:
        return PreWakeGateDecision(
            action="fire",
            reason=fire_reason,
            diagnosis="\n".join(diagnoses),
            fingerprints=new_fingerprints,
        )
    return PreWakeGateDecision(
        action="extend",
        reason="all_workers_progressing",
        fingerprints=new_fingerprints,
    )


def orca_pre_wake_gate(ctx: PreWakeGateContext) -> PreWakeGateDecision:
    """Evaluate active Orca workers before firing a due self-wake."""
    if not getattr(api_settings, "WAKE_LIVENESS_GATE_ENABLED", True):
        return PreWakeGateDecision(action="skip")

    workers = list(_active_orca_workers(ctx.wake.session))
    if not workers:
        return PreWakeGateDecision(action="skip")

    plugin = _find_orca_plugin(ctx.wake.bot_name, ctx.registry)
    if plugin is None or not _decisions_configured(plugin):
        return PreWakeGateDecision(action="skip")

    if ceiling := _ceiling_fire_decision(ctx):
        return ceiling

    min_confidence = float(
        getattr(
            api_settings,
            "WAKE_LIVENESS_MIN_CONFIDENCE",
            DEFAULT_MIN_CONFIDENCE,
        )
    )
    model = (
        str(getattr(api_settings, "WAKE_LIVENESS_DECISIONS_MODEL", "") or "").strip()
        or DEFAULT_DECISIONS_MODEL
    )
    classifier = WorkerLivenessClassifierDecision(
        client=getattr(plugin, "liveness_client", None),
        model=model,
    )
    return _evaluate_all_workers(
        workers,
        plugin,
        classifier,
        ctx,
        min_confidence=min_confidence,
    )
