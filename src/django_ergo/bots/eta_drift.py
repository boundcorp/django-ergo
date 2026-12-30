"""Persist ETA drift in a conversation's existing metadata."""

from __future__ import annotations

import math
from datetime import UTC
from typing import TYPE_CHECKING
from typing import Any

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from django_ergo.conversation.metadata import save_other_metadata  # noqa: F401
from django_ergo.conversation.metadata import update_metadata  # noqa: F401
from django_ergo.conversation.models import ConversationSession

if TYPE_CHECKING:
    from datetime import datetime

LEDGER_KEY = "eta_drift"
DEFAULT_TASK_KEY = "default"
MAX_TASK_KEY_LENGTH = 120
MAX_HISTORY = 20
SLIP_THRESHOLD = 1.5
RESET_THRESHOLD = 2
# Tolerance (minutes) so clock/rounding jitter on an on-time countdown does not
# falsely count as a schedule extension; prev_projected_total never creeps up
# inside this band.
RESET_TOLERANCE_MINUTES = 0.5
REASONS = frozenset(
    {"scope_change", "bug_hotfix", "uncalibrated_stage", "infra_wait", "slow_rate"}
)


def _to_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _minutes(value: Any, name: str) -> float:
    if isinstance(value, bool):
        msg = f"{name} must be a finite nonnegative number"
        raise ValueError(msg)  # noqa: TRY004
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        msg = f"{name} must be a finite nonnegative number"
        raise ValueError(msg) from exc
    if not math.isfinite(numeric) or numeric < 0:
        msg = f"{name} must be a finite nonnegative number"
        raise ValueError(msg)
    return numeric


def _normalize_task_key(task_key: Any) -> str:
    if task_key is None:
        return DEFAULT_TASK_KEY
    if not isinstance(task_key, str):
        msg = "task_key must be a string"
        raise TypeError(msg)
    cleaned = task_key.strip() or DEFAULT_TASK_KEY
    if len(cleaned) > MAX_TASK_KEY_LENGTH:
        msg = f"task_key must be at most {MAX_TASK_KEY_LENGTH} characters"
        raise ValueError(msg)
    return cleaned


def _load_store(raw: Any) -> dict[str, Any]:
    """Load task-scoped drift store, transparently reading legacy flat ledgers."""
    if not isinstance(raw, dict) or not raw:
        return {"version": 2, "tasks": {}, "history": []}
    if isinstance(raw.get("tasks"), dict):
        return {
            "version": 2,
            "tasks": dict(raw["tasks"]),
            "history": list(raw.get("history") or []),
        }
    if "initial_eta_min" in raw:
        legacy = dict(raw)
        legacy.setdefault("task_key", DEFAULT_TASK_KEY)
        legacy.setdefault("status", "active")
        legacy.setdefault("completed_at", None)
        return {"version": 2, "tasks": {DEFAULT_TASK_KEY: legacy}, "history": []}
    return {"version": 2, "tasks": {}, "history": []}


def _prev_projected_total(ledger: dict[str, Any], start_utc: datetime) -> float:
    if ledger.get("prev_projected_total") is not None:
        return float(ledger["prev_projected_total"])
    updated = parse_datetime(ledger.get("updated_at") or ledger["initial_at"])
    prev_elapsed = (
        max(0.0, (_to_utc(updated) - start_utc).total_seconds() / 60)
        if updated is not None
        else 0.0
    )
    return prev_elapsed + float(ledger["current_eta_min"])


def describe(ledger: dict, now: datetime | None = None) -> dict:
    """Return the persistent ledger and a projection, without changing its baseline."""
    now_utc = _to_utc(now or timezone.now())
    initial = ledger["initial_eta_min"]
    start = parse_datetime(ledger["initial_at"])
    if start is None:
        msg = "Invalid ETA baseline timestamp"
        raise ValueError(msg)
    start_utc = _to_utc(start)
    ref_dt = now_utc
    if ledger.get("status") == "completed" and ledger.get("completed_at"):
        completed_dt = parse_datetime(ledger["completed_at"])
        if completed_dt is not None:
            ref_dt = _to_utc(completed_dt)
    elapsed = max(0.0, (ref_dt - start_utc).total_seconds() / 60)
    remaining = ledger["current_eta_min"]
    total = elapsed + remaining
    ratio = total / initial if initial > 0 else None
    triggered = (ratio is not None and ratio > SLIP_THRESHOLD) or ledger[
        "reset_count"
    ] >= RESET_THRESHOLD
    grouped: dict[str, list[dict]] = {}
    for event in ledger.get("slip_events", []):
        grouped.setdefault(event["reason_kind"], []).append(event)
    prev_projected = _prev_projected_total(ledger, start_utc)
    return {
        **ledger,
        "task_key": ledger.get("task_key", DEFAULT_TASK_KEY),
        "status": ledger.get("status", "active"),
        "completed_at": ledger.get("completed_at"),
        "prev_projected_total": prev_projected,
        "reset_tolerance_minutes": RESET_TOLERANCE_MINUTES,
        "initial_eta_minutes": initial,
        "current_eta_minutes": remaining,
        "started_at": ledger["initial_at"],
        "elapsed_minutes": elapsed,
        "remaining_minutes": remaining,
        "projected_total_minutes": total,
        "drift_ratio": ratio,
        "attribution_required": triggered,
        "elapsed_min": elapsed,
        "total_projected_min": total,
        "slip_ratio": ratio,
        "anti_zeno_triggered": triggered,
        "slip_attribution": grouped,
    }


def _build_slip_event(slip_event: Any, now_utc: datetime) -> dict[str, Any]:
    if not isinstance(slip_event, dict):
        msg = "slip_event must be a mapping"
        raise TypeError(msg)
    reason = slip_event.get("reason_kind")
    if not isinstance(reason, str) or reason not in REASONS:
        msg = "Invalid slip event reason_kind"
        raise ValueError(msg)
    raw_delta = slip_event.get("delta_minutes")
    delta = _minutes(0 if raw_delta is None else raw_delta, "delta_minutes")
    return {
        "reason_kind": reason,
        "reason_code": reason,
        "delta_minutes": delta,
        "note": str(slip_event.get("note") or ""),
        "recorded_at": now_utc.isoformat(),
        "timestamp": now_utc.isoformat(),
    }


def _apply_active_update(
    ledger: dict[str, Any],
    *,
    effective_eta: float | None,
    event: dict[str, Any] | None,
    complete: bool,
    now_utc: datetime,
) -> dict[str, Any]:
    updated = dict(ledger)
    updated.setdefault("status", "active")
    updated.setdefault("completed_at", None)
    if effective_eta is not None:
        start = parse_datetime(updated["initial_at"])
        if start is None:
            msg = "Invalid ETA baseline timestamp"
            raise ValueError(msg)
        start_utc = _to_utc(start)
        elapsed = max(0.0, (now_utc - start_utc).total_seconds() / 60)
        new_projected = elapsed + effective_eta
        prev_projected = _prev_projected_total(updated, start_utc)
        is_extension = new_projected > prev_projected + RESET_TOLERANCE_MINUTES
        next_reset_count = updated["reset_count"] + (1 if is_extension else 0)
        candidate = {
            **updated,
            "current_eta_min": effective_eta,
            "reset_count": next_reset_count,
        }
        candidate_desc = describe(candidate, now_utc)
        slip_exceeded = (
            candidate_desc["slip_ratio"] is not None
            and candidate_desc["slip_ratio"] > SLIP_THRESHOLD
        )
        needs_attribution = (
            is_extension and candidate_desc["attribution_required"]
        ) or (slip_exceeded and not updated.get("slip_events"))
        if needs_attribution and event is None:
            msg = "Slip attribution required; allowed reason codes: " + ", ".join(
                sorted(REASONS)
            )
            raise ValueError(msg)
        updated["current_eta_min"] = effective_eta
        updated["updated_at"] = now_utc.isoformat()
        updated["reset_count"] = next_reset_count
        if is_extension or new_projected < prev_projected:
            updated["prev_projected_total"] = new_projected
        else:
            updated["prev_projected_total"] = prev_projected
    if complete:
        updated["status"] = "completed"
        updated["completed_at"] = now_utc.isoformat()
        updated["updated_at"] = now_utc.isoformat()
    if event is not None:
        updated["slip_events"] = [*updated.get("slip_events", []), event]
    return updated


def _apply_store_write(  # noqa: PLR0913
    store: dict[str, Any],
    task_key: str,
    *,
    current_eta_min: float | None,
    event: dict[str, Any] | None,
    complete: bool,
    now_utc: datetime,
) -> tuple[dict[str, Any], bool]:
    """Mutate ``store`` for one task write; return ``(ledger, changed)``."""
    ledger = store["tasks"].get(task_key)
    if ledger is not None and ledger.get("status") == "completed":
        if current_eta_min is None:
            if event is None:
                return ledger, False
            ledger = dict(ledger)
            ledger["slip_events"] = [*ledger.get("slip_events", []), event]
            ledger["updated_at"] = now_utc.isoformat()
            store["tasks"][task_key] = ledger
            return ledger, True
        if complete:
            msg = "Set an ETA baseline before completing a task"
            raise ValueError(msg)
        if current_eta_min == 0:
            msg = "initial ETA must be greater than zero"
            raise ValueError(msg)
        store["history"] = [*store["history"], dict(ledger)][-MAX_HISTORY:]
        ledger = None

    if ledger is None:
        if current_eta_min is None or complete:
            msg = (
                "Set an ETA baseline before completing a task"
                if complete
                else "Set an ETA baseline before recording a slip event"
            )
            raise ValueError(msg)
        if current_eta_min == 0:
            msg = "initial ETA must be greater than zero"
            raise ValueError(msg)
        ledger = {
            "task_key": task_key,
            "status": "active",
            "initial_eta_min": current_eta_min,
            "initial_at": now_utc.isoformat(),
            "current_eta_min": current_eta_min,
            "prev_projected_total": current_eta_min,
            "updated_at": now_utc.isoformat(),
            "completed_at": None,
            "reset_count": 0,
            "slip_events": [event] if event is not None else [],
        }
    else:
        ledger = dict(ledger)
        ledger.setdefault("task_key", task_key)
        effective_eta = 0.0 if complete else current_eta_min
        ledger = _apply_active_update(
            ledger,
            effective_eta=effective_eta,
            event=event,
            complete=complete,
            now_utc=now_utc,
        )

    store["tasks"][task_key] = ledger
    return ledger, True


def update(  # noqa: PLR0913
    session_id,
    *,
    current_eta_min: float | None = None,
    slip_event: dict | None = None,
    task_key: str = DEFAULT_TASK_KEY,
    complete: bool = False,
    now: datetime | None = None,
) -> dict | None:
    """Read, update, or complete a task-scoped ETA drift ledger.

    Read-only calls (``current_eta_min is None and slip_event is None and not
    complete``) run lock-free. Write calls acquire ``FOR NO KEY UPDATE`` on the
    session row and return ``None`` if the session does not exist.

    Only revisions that extend the projected finish beyond the prior projection
    plus ``RESET_TOLERANCE_MINUTES`` (0.5 min) increment ``reset_count``;
    on-time and early countdown updates do not. ``slip_ratio > 1.5`` is checked
    independently of ``reset_count``.
    """
    if not isinstance(complete, bool):
        msg = "complete must be a boolean"
        raise TypeError(msg)
    normalized_key = _normalize_task_key(task_key)
    now_utc = _to_utc(now or timezone.now())
    if current_eta_min is not None:
        current_eta_min = _minutes(current_eta_min, "current_eta_min")
    if complete and current_eta_min is not None and current_eta_min > 0:
        msg = "current_eta_min must be 0 when completing a task"
        raise ValueError(msg)
    event = _build_slip_event(slip_event, now_utc) if slip_event is not None else None
    if session_id is None:
        return None

    # Lock-free read path.
    if current_eta_min is None and event is None and not complete:
        session = (
            ConversationSession.objects.filter(pk=session_id).only("metadata").first()
        )
        if session is None:
            return None
        store = _load_store((session.metadata or {}).get(LEDGER_KEY))
        ledger = store["tasks"].get(normalized_key)
        return describe(ledger, now_utc) if ledger is not None else None

    with transaction.atomic():
        session = (
            ConversationSession.objects.select_for_update(no_key=True)
            .filter(pk=session_id)
            .first()
        )
        if session is None:
            return None
        metadata = dict(session.metadata or {})
        store = _load_store(metadata.get(LEDGER_KEY))
        ledger, changed = _apply_store_write(
            store,
            normalized_key,
            current_eta_min=current_eta_min,
            event=event,
            complete=complete,
            now_utc=now_utc,
        )
        if changed:
            metadata[LEDGER_KEY] = store
            session.metadata = metadata
            session.save(update_fields=["metadata", "updated_at"])
        return describe(ledger, now_utc)
