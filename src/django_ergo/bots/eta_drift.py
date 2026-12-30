"""Persist ETA drift in a conversation's existing metadata."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from django_ergo.conversation.metadata import save_other_metadata  # noqa: F401
from django_ergo.conversation.models import ConversationSession

if TYPE_CHECKING:
    from datetime import datetime

LEDGER_KEY = "eta_drift"
SLIP_THRESHOLD = 1.5
RESET_THRESHOLD = 2
REASONS = frozenset(
    {"scope_change", "bug_hotfix", "uncalibrated_stage", "infra_wait", "slow_rate"}
)


def _minutes(value: float, name: str) -> float:
    value = float(value)
    if not math.isfinite(value) or value < 0:
        msg = f"{name} must be a finite nonnegative number"
        raise ValueError(msg)
    return value


def describe(ledger: dict, now: datetime | None = None) -> dict:
    """Return the persistent ledger and a projection, without changing its baseline."""
    now = now or timezone.now()
    initial = ledger["initial_eta_min"]
    start = parse_datetime(ledger["initial_at"])
    if start is None:
        msg = "Invalid ETA baseline timestamp"
        raise ValueError(msg)
    elapsed = max(0.0, (now - start).total_seconds() / 60)
    remaining = ledger["current_eta_min"]
    total = elapsed + remaining
    ratio = total / initial if initial > 0 else None
    triggered = (ratio is not None and ratio > SLIP_THRESHOLD) or ledger[
        "reset_count"
    ] >= RESET_THRESHOLD
    grouped: dict[str, list[dict]] = {}
    for event in ledger.get("slip_events", []):
        grouped.setdefault(event["reason_kind"], []).append(event)
    return {
        **ledger,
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


def update(  # noqa: C901
    session_id,
    *,
    current_eta_min: float | None = None,
    slip_event: dict | None = None,
    now: datetime | None = None,
) -> dict | None:
    """Read or update one session's ledger under a database row lock.

    An event requires an established baseline. Each supplied remaining estimate
    after the first is an explicit revision; a read does not count as a reset.
    """
    now = now or timezone.now()
    if current_eta_min is not None:
        current_eta_min = _minutes(current_eta_min, "current_eta_min")
    event = None
    if slip_event is not None:
        reason = slip_event.get("reason_kind")
        if reason not in REASONS:
            msg = "Invalid slip event reason_kind"
            raise ValueError(msg)
        event = {
            "reason_kind": reason,
            "reason_code": reason,
            "delta_minutes": _minutes(
                slip_event.get("delta_minutes", 0), "delta_minutes"
            ),
            "note": str(slip_event.get("note") or ""),
            "recorded_at": now.isoformat(),
            "timestamp": now.isoformat(),
        }
    with transaction.atomic():
        session = ConversationSession.objects.select_for_update().get(pk=session_id)
        metadata = dict(session.metadata or {})
        ledger = metadata.get(LEDGER_KEY)
        if ledger is None:
            if current_eta_min is None:
                if event is not None:
                    msg = "Set an ETA baseline before recording a slip event"
                    raise ValueError(msg)
                return None
            if current_eta_min == 0:
                msg = "initial ETA must be greater than zero"
                raise ValueError(msg)
            ledger = {
                "initial_eta_min": current_eta_min,
                "initial_at": now.isoformat(),
                "current_eta_min": current_eta_min,
                "updated_at": now.isoformat(),
                "reset_count": 0,
                "slip_events": [],
            }
        else:
            ledger = dict(ledger)
            if current_eta_min is not None:
                candidate = {
                    **ledger,
                    "current_eta_min": current_eta_min,
                    "reset_count": ledger["reset_count"] + 1,
                }
                if describe(candidate, now)["attribution_required"] and event is None:
                    msg = (
                        "Slip attribution required; allowed reason codes: "
                        + ", ".join(sorted(REASONS))
                    )
                    raise ValueError(msg)
                ledger["current_eta_min"] = current_eta_min
                ledger["updated_at"] = now.isoformat()
                ledger["reset_count"] += 1
        if event is not None:
            ledger["slip_events"] = [*ledger.get("slip_events", []), event]
        if current_eta_min is not None or event is not None:
            metadata[LEDGER_KEY] = ledger
            session.metadata = metadata
            session.save(update_fields=["metadata", "updated_at"])
        return describe(ledger, now)
