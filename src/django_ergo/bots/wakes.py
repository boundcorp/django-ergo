"""Self-wakes: a bot schedules one later turn of its own in a chat or thread.

The built-in ``wake`` skill is loaded in every chat and thread. It gives the
model two tools:

- ``ergo_wake_later`` schedules a wake ``delay_minutes`` from now or ``at`` a
  time, with a note the bot leaves itself,
- ``ergo_wake_cancel`` cancels this chat's pending wake.

It is for work the bot can't finish now and can't hand to anyone: waiting out a
rate limit ("try again in a few minutes") or a long external job. When a wake
is due, ``fire_due`` (Ergonaut's beat runs it every 30 seconds) sends the chat
an automated event (``messaging.send_event``) with the note and whether a human
wrote since; a busy chat keeps it queued like any thread message.

Each wake is a ``Wake`` row, and nothing about it can loop:

- It fires at most once. ``fire`` claims the row with a conditional UPDATE
  (pending -> fired) in the same transaction that creates its ThreadMessage, so
  a duplicate task, a double beat tick or a restart finds it already fired, and
  a crash before the commit leaves neither. The ThreadMessage is claimed once
  for delivery too (``messaging._claim_next``).
- A failure is final: a send that raises, a delivery that fails or a turn that
  ends without answering marks the wake ``failed``; nothing retries it.
- A chat holds at most one pending wake (a partial unique constraint).
- A delay is between ``MIN_DELAY`` and ``MAX_DELAY``.
- ``chain`` counts wakes in a row: a wake scheduled after one fired, with no
  human message and no bot.yaml schedule prompt in the chat since, is one more.
  Past ``MAX_CHAIN`` the bot is refused and has to tell the user instead.
  Messages the bot can cause itself (replies from threads, worker results)
  don't reset the count.
- A wake's message keeps the delegation depth of the message its scheduling
  turn answered, so waking never resets ``messaging.MAX_DEPTH``: a thread that
  a wake turn started can't wake and start another thread forever.
- A human message doesn't cancel a pending wake; the wake message says whether
  one came in, and the bot can cancel it with ``ergo_wake_cancel``.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import suppress
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any
from typing import Literal

from django.db import IntegrityError
from django.db import transaction
from django.utils import timezone

from django_ergo.conversation.budget import forbid
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import SessionMessage
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import ThreadMessageStatus
from django_ergo.conversation.models import Wake
from django_ergo.conversation.models import WakeStatus

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Mapping
    from datetime import tzinfo

    from django_ergo.bots.registry import BotRegistry
    from django_ergo.bots.skillset import SkillDef
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import ToolContext

logger = logging.getLogger(__name__)

MIN_DELAY = timedelta(minutes=1)
MAX_DELAY = timedelta(hours=24)
MAX_CHAIN = 8
MAX_NOTE_CHARS = 2000
# Authors of messages a person wrote (django_ergo.conversation.identity).
HUMAN_KINDS = ("django_user", "telegram_user")
SOURCE = "wake"
SOURCE_LABEL = "Self-wake"
FIRE_BATCH = 100
GATE_CLAIM_LEASE_SECONDS = 90
DEFAULT_GATE_EXTENSION_SECONDS = 5 * 60
_GATE_METADATA_KEY = "_wake_gate"


@dataclass(frozen=True)
class PreWakeGateContext:
    """Inputs supplied to a registered pre-wake gate."""

    wake: Wake
    now: datetime
    registry: BotRegistry | None
    extension_count: int
    watch_started_at: datetime
    fingerprints: Mapping[str, str]


@dataclass(frozen=True)
class PreWakeGateDecision:
    """Outcome of a pre-wake gate evaluation."""

    action: Literal["skip", "extend", "fire"]
    reason: str = ""
    diagnosis: str = ""
    fingerprints: Mapping[str, str] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _RegisteredPreWakeGate:
    name: str
    evaluate: Callable[[PreWakeGateContext], PreWakeGateDecision]
    applies: Callable[[Wake, BotRegistry | None], bool] | None = None
    recheck: (
        Callable[[PreWakeGateContext, PreWakeGateDecision], PreWakeGateDecision | None]
        | None
    ) = None


_PRE_WAKE_GATES: dict[str, _RegisteredPreWakeGate] = {}


def register_pre_wake_gate(
    name: str,
    gate: Callable[[PreWakeGateContext], PreWakeGateDecision],
    *,
    applies: Callable[[Wake, BotRegistry | None], bool] | None = None,
    recheck: Callable[
        [PreWakeGateContext, PreWakeGateDecision], PreWakeGateDecision | None
    ]
    | None = None,
) -> None:
    """Register a pluggable pre-wake gate evaluated before firing a due wake."""
    _PRE_WAKE_GATES[name] = _RegisteredPreWakeGate(
        name=name, evaluate=gate, applies=applies, recheck=recheck
    )


def unregister_pre_wake_gate(name: str) -> None:
    """Remove a registered pre-wake gate by name."""
    _PRE_WAKE_GATES.pop(name, None)


def clear_pre_wake_gates() -> None:
    """Remove all registered pre-wake gates (primarily for test isolation)."""
    _PRE_WAKE_GATES.clear()


LATER_DESCRIPTION = f"""\
Schedule one automated turn of your own in this chat, delay_minutes from now
({MIN_DELAY.seconds // 60} to {int(MAX_DELAY.total_seconds() // 60)}) or at a
time, to carry on with work you can't finish now: waiting out a rate limit
("try again in a few minutes") or a long external job (a deploy, an import, a
report being generated). When it fires you get a message marked as an automated
self-wake (not the user) with your note and whether the user wrote meanwhile;
then continue. Write the note for your future self: what you were doing, what to
retry and what comes next. Tell the user when you'll be back, then end the turn.
Don't use it to wait for a person's answer (end the turn; they will write), to
remind anyone, for a worker you started (its result comes back on its own), or
to poll a long-running Kubernetes job when ergo_watch_k8s_job is available.
A chat has one pending wake at most; it fires once and is never retried. A wake
turn may schedule another, but at most {MAX_CHAIN} run in a row before the user
writes; past that, tell the user what is blocked."""

CANCEL_DESCRIPTION = """\
Cancel this chat's pending self-wake (from ergo_wake_later): the work it waited
for is done, the user asked you to stop, or you want a different time (cancel,
then schedule again)."""


# -- reading -----------------------------------------------------------------


def pending_wake(session: ConversationSession | None) -> Wake | None:
    if session is None:
        return None
    return Wake.objects.filter(session=session, status=WakeStatus.PENDING).first()


def pending_wakes(session: ConversationSession | None) -> list[dict]:
    """The chat's pending wakes, for apps to show with it."""
    wake = pending_wake(session)
    return [describe(wake)] if wake else []


def describe(wake: Wake) -> dict:
    return {
        "id": str(wake.id),
        "due_at": wake.due_at,
        "note": wake.note,
        "chain": wake.chain,
        "status": wake.status,
    }


def human_wrote_since(session: ConversationSession, since: datetime) -> bool:
    """A person (web, API or Telegram) wrote in the chat after ``since``."""
    return SessionMessage.objects.filter(
        session=session,
        role="user",
        created_at__gt=since,
        author__kind__in=HUMAN_KINDS,
    ).exists()


def _outside_input_since(session: ConversationSession, since: datetime) -> bool:
    """Something the bot can't cause itself came in: a person's message or a
    bot.yaml schedule prompt."""
    return (
        human_wrote_since(session, since)
        or ThreadMessage.objects.filter(
            recipient_session=session,
            sender_session__isnull=True,
            created_at__gt=since,
            metadata__has_key="schedule",
        ).exists()
    )


def next_chain(session: ConversationSession) -> int:
    """The chain number a wake scheduled now would get (1: a fresh chain)."""
    last = (
        Wake.objects.filter(session=session, fired_at__isnull=False)
        .order_by("-fired_at")
        .first()
    )
    if last is None or _outside_input_since(session, last.fired_at):
        return 1
    return last.chain + 1


# -- scheduling --------------------------------------------------------------


def due_time(
    now: datetime,
    *,
    delay_minutes: float | None = None,
    at: str = "",
    tz: tzinfo = UTC,
) -> datetime:
    """When a wake asked for with ``delay_minutes`` or ``at`` is due; ValueError
    when neither or both are given, or it is outside MIN_DELAY..MAX_DELAY."""
    if (delay_minutes is None) == (not at):
        msg = "Give delay_minutes or at (one of them)"
        raise ValueError(msg)
    if at:
        try:
            due = datetime.fromisoformat(at.strip())
        except ValueError:
            msg = f"at must be an ISO 8601 time like 2026-11-07T15:30, not {at!r}"
            raise ValueError(msg) from None
        if due.tzinfo is None:
            due = due.replace(tzinfo=tz)
        if timezone.is_naive(now):  # USE_TZ = False: naive server-local times
            due = timezone.make_naive(due)
    else:
        try:
            due = now + timedelta(minutes=float(delay_minutes))
        except (TypeError, ValueError, OverflowError):
            msg = "delay_minutes must be a number of minutes"
            raise ValueError(msg) from None
    # A few seconds of slack, for an `at` worked out from the turn's own clock.
    if due < now + MIN_DELAY - timedelta(seconds=5):
        msg = f"A wake must be at least {MIN_DELAY.seconds // 60} minute ahead"
        raise ValueError(msg)
    if due > now + MAX_DELAY:
        hours = int(MAX_DELAY.total_seconds() // 3600)
        msg = f"A wake can be at most {hours} hours ahead"
        raise ValueError(msg)
    return due


def schedule(  # noqa: PLR0913
    session: ConversationSession,
    note: str,
    *,
    delay_minutes: float | None = None,
    at: str = "",
    tz: tzinfo = UTC,
    now: datetime | None = None,
) -> Wake:
    """Schedule the chat's one pending wake; ValueError (for the model) when it
    breaks a limit."""
    # A wake fires later as a message that starts a turn with no budget.
    forbid("schedule a wake")
    now = now or timezone.now()
    note = (note or "").strip()
    if not note:
        msg = "Leave yourself a note: what you were doing and what to do on waking"
        raise ValueError(msg)
    due = due_time(now, delay_minutes=delay_minutes, at=at, tz=tz)
    chain = next_chain(session)
    if chain > MAX_CHAIN:
        msg = (
            f"{MAX_CHAIN} wakes have already run in a row with no message from the "
            "user. Don't schedule another: tell the user what is blocked and what "
            "you'll do once they reply."
        )
        raise ValueError(msg)
    if existing := pending_wake(session):
        raise ValueError(_already_pending(existing))
    from django_ergo.bots.messaging import current_thread_message

    # The wake continues whatever chain of delegation this turn is part of, so
    # waking can't reset messaging.MAX_DEPTH across threads.
    handling = current_thread_message(session)
    if handling and (
        (handling.metadata or {}).get("recurring_wake")
        or (handling.metadata or {}).get("recurring_origin")
    ):
        msg = (
            "A recurring check cannot schedule one-shot wakes to extend its "
            "finite lifetime. Ask the user for a new schedule instead."
        )
        raise ValueError(msg)
    try:
        with transaction.atomic():
            wake = Wake.objects.create(
                session=session,
                bot_name=session.bot_name,
                note=note[:MAX_NOTE_CHARS],
                due_at=due,
                chain=chain,
                depth=handling.depth if handling else 0,
            )
    except IntegrityError:  # another call in this turn got there first
        raise ValueError(_already_pending(pending_wake(session))) from None
    _notify(session)
    return wake


def _already_pending(wake: Wake | None) -> str:
    when = f" (due {wake.due_at.isoformat(timespec='minutes')})" if wake else ""
    return (
        f"This chat already has a wake pending{when}. A chat has one at a time: "
        "cancel it with ergo_wake_cancel first to schedule a different one."
    )


def _cancel_queued_fired(
    session: ConversationSession, *, wake_id: uuid.UUID | None = None
) -> list[uuid.UUID]:
    qs = Wake.objects.filter(
        session=session,
        status=WakeStatus.FIRED,
        thread_message__status=ThreadMessageStatus.QUEUED,
    )
    if wake_id is not None:
        qs = qs.filter(id=wake_id)
    cancelled_ids: list[uuid.UUID] = []
    for wake in qs:
        if ThreadMessage.objects.filter(
            id=wake.thread_message_id, status=ThreadMessageStatus.QUEUED
        ).update(status=ThreadMessageStatus.FAILED, error="cancelled by the bot"):
            Wake.objects.filter(id=wake.id, status=WakeStatus.FIRED).update(
                status=WakeStatus.CANCELLED, updated_at=timezone.now()
            )
            cancelled_ids.append(wake.id)
    return cancelled_ids


def _wake_mismatch_message(session: ConversationSession, target_id: str) -> str:
    active = pending_wake(session)
    if active is not None:
        return (
            f"Wake {target_id} does not match this chat's active pending wake "
            f"({active.id}); nothing was cancelled."
        )
    return f"No pending wake matching wake_id {target_id} in this chat."


def cancel(session: ConversationSession, wake_id: str | None = None) -> int:
    """Cancel the chat's pending wake, and a fired one whose message is still
    queued behind a busy turn. Returns how many were cancelled.

    When ``wake_id`` is provided, only a matching pending (or fired-but-queued)
    wake in ``session`` is cancelled; mismatches or missing IDs raise
    ``ValueError`` without touching any other wake.
    """
    target_id = str(wake_id).strip() if wake_id is not None else ""
    if target_id:
        try:
            target_uuid = uuid.UUID(target_id)
        except (ValueError, AttributeError):
            raise ValueError(_wake_mismatch_message(session, target_id)) from None

        pending_ids = list(
            Wake.objects.filter(
                session=session, id=target_uuid, status=WakeStatus.PENDING
            ).values_list("id", flat=True)
        )
        cancelled = Wake.objects.filter(
            session=session, id=target_uuid, status=WakeStatus.PENDING
        ).update(status=WakeStatus.CANCELLED, updated_at=timezone.now())
        queued_ids = _cancel_queued_fired(session, wake_id=target_uuid)
        cancelled += len(queued_ids)
        if not cancelled:
            raise ValueError(_wake_mismatch_message(session, target_id))
        _clear_gate_state(session.pk, [*pending_ids, *queued_ids])
        _notify(session)
        return cancelled

    pending_ids = list(
        Wake.objects.filter(session=session, status=WakeStatus.PENDING).values_list(
            "id", flat=True
        )
    )
    cancelled = Wake.objects.filter(session=session, status=WakeStatus.PENDING).update(
        status=WakeStatus.CANCELLED, updated_at=timezone.now()
    )
    queued_ids = _cancel_queued_fired(session)
    cancelled += len(queued_ids)
    if cancelled:
        _clear_gate_state(session.pk, [*pending_ids, *queued_ids])
        _notify(session)
    return cancelled


# -- gate state & firing -----------------------------------------------------


def _aligned_datetime(dt: datetime, ref: datetime) -> datetime:
    if timezone.is_aware(ref) and timezone.is_naive(dt):
        return dt.replace(tzinfo=UTC)
    if timezone.is_naive(ref) and timezone.is_aware(dt):
        return timezone.make_naive(dt)
    return dt


def _read_gate_state(
    session: ConversationSession, wake_id: uuid.UUID
) -> dict[str, Any]:
    meta = session.metadata if isinstance(session.metadata, dict) else {}
    gates = meta.get(_GATE_METADATA_KEY)
    if not isinstance(gates, dict):
        return {}
    entry = gates.get(str(wake_id))
    return dict(entry) if isinstance(entry, dict) else {}


def _write_gate_state(
    session_id: uuid.UUID, wake_id: uuid.UUID, state: dict[str, Any]
) -> None:
    with transaction.atomic():
        locked = ConversationSession.objects.select_for_update().get(pk=session_id)
        meta = dict(locked.metadata or {})
        gates = dict(meta.get(_GATE_METADATA_KEY) or {})
        gates[str(wake_id)] = state
        meta[_GATE_METADATA_KEY] = gates
        locked.metadata = meta
        locked.save(update_fields=["metadata", "updated_at"])


def _clear_gate_state(session_id: uuid.UUID, wake_ids: list[uuid.UUID]) -> None:
    if not wake_ids:
        return
    keys = [str(wid) for wid in wake_ids]
    with transaction.atomic():
        locked = (
            ConversationSession.objects.select_for_update()
            .filter(pk=session_id)
            .first()
        )
        if locked is None or not isinstance(locked.metadata, dict):
            return
        gates = locked.metadata.get(_GATE_METADATA_KEY)
        if not isinstance(gates, dict) or not any(k in gates for k in keys):
            return
        meta = dict(locked.metadata)
        updated_gates = dict(gates)
        for key in keys:
            updated_gates.pop(key, None)
        if updated_gates:
            meta[_GATE_METADATA_KEY] = updated_gates
        else:
            meta.pop(_GATE_METADATA_KEY, None)
        locked.metadata = meta
        locked.save(update_fields=["metadata", "updated_at"])


def _resolve_extension_delay_seconds(
    original_due_at: datetime,
    created_at: datetime,
    gate_state: dict[str, Any],
) -> float:
    from django_ergo.settings import api_settings

    raw = gate_state.get("delay_seconds")
    if isinstance(raw, int | float) and not isinstance(raw, bool) and raw > 0:
        seconds = float(raw)
    else:
        aligned_created = _aligned_datetime(created_at, original_due_at)
        seconds = (original_due_at - aligned_created).total_seconds()
        if seconds <= 0:
            default_seconds = getattr(
                api_settings,
                "WAKE_LIVENESS_DEFAULT_EXTENSION_SECONDS",
                DEFAULT_GATE_EXTENSION_SECONDS,
            )
            seconds = float(default_seconds or DEFAULT_GATE_EXTENSION_SECONDS)
    min_s = MIN_DELAY.total_seconds()
    max_s = MAX_DELAY.total_seconds()
    return min(max(seconds, min_s), max_s)


def _gate_applies(
    entry: _RegisteredPreWakeGate, wake: Wake, registry: BotRegistry | None
) -> bool:
    if entry.applies is None:
        return True
    try:
        return bool(entry.applies(wake, registry))
    except Exception:  # noqa: BLE001 — fail-open to normal wake
        logger.warning(
            "Pre-wake gate %s applies() failed for wake %s; failing open",
            entry.name,
            wake.id,
            exc_info=True,
        )
        return False


def _evaluate_gates(
    gates: list[_RegisteredPreWakeGate],
    ctx: PreWakeGateContext,
    extended: list[tuple[_RegisteredPreWakeGate, PreWakeGateDecision]],
) -> PreWakeGateDecision:
    decisions: list[PreWakeGateDecision] = []
    for entry in gates:
        try:
            result = entry.evaluate(ctx)
            decisions.append(result)
            if result.action == "extend":
                extended.append((entry, result))
        except Exception as exc:  # noqa: BLE001 — fail-open to immediate wake
            logger.warning(
                "Pre-wake gate %s failed for wake %s; failing open",
                entry.name,
                ctx.wake.id,
                exc_info=True,
            )
            decisions.append(
                PreWakeGateDecision(
                    action="fire",
                    reason="gate_error",
                    diagnosis=(
                        f"Pre-wake gate {entry.name!r} failed ({type(exc).__name__}); "
                        "failing open to coordinator wake."
                    ),
                )
            )

    fires = [d for d in decisions if d.action == "fire"]
    if fires:
        diagnoses = [d.diagnosis for d in fires if d.diagnosis]
        return PreWakeGateDecision(
            action="fire",
            reason=fires[0].reason,
            diagnosis="\n".join(diagnoses),
        )
    extends = [d for d in decisions if d.action == "extend"]
    if extends:
        merged_fps: dict[str, str] = {}
        merged_metadata: dict[str, Any] = {}
        for d in extends:
            merged_fps.update(d.fingerprints)
            merged_metadata.update(d.metadata)
        return PreWakeGateDecision(
            action="extend",
            reason=extends[0].reason,
            fingerprints=merged_fps,
            metadata=merged_metadata,
        )
    return PreWakeGateDecision(action="skip")


def _prime_registry(registry, *, failed=None):
    from django_ergo.bots import webhooks

    try:
        reg = registry if registry is not None else webhooks.get_registry()
        current = getattr(reg, "current", None)
        return current() if callable(current) else reg
    except Exception:  # noqa: BLE001
        if failed is not None:
            failed.append(True)
        logger.warning("Failed to initialize bot registry before wake", exc_info=True)
        return None


def fire_due(
    now: datetime | None = None, registry: BotRegistry | None = None
) -> list[str]:
    """Fire every pending wake that is due. Returns the ids of those fired here
    (a wake another process fired first or silently extended is skipped)."""
    now = now or timezone.now()
    due = Wake.objects.filter(status=WakeStatus.PENDING, due_at__lte=now).order_by(
        "due_at"
    )
    return [
        str(wake_id)
        for wake_id in list(due.values_list("id", flat=True)[:FIRE_BATCH])
        if fire(wake_id, now=now, registry=registry) is not None
    ]


def _commit_fire(
    wake: Wake,
    now: datetime,
    registry: BotRegistry | None,
    *,
    diagnosis: str = "",
) -> Wake:
    wake.status = WakeStatus.FIRED
    wake.fired_at = now
    wake.updated_at = now
    try:
        with transaction.atomic():
            wake.thread_message = _send(wake, now, registry, diagnosis=diagnosis)
    except Exception as exc:
        logger.exception("Sending wake %s failed", wake.id)
        wake.status = WakeStatus.FAILED
        wake.error = str(exc) or type(exc).__name__
    wake.save(
        update_fields=[
            "status",
            "fired_at",
            "due_at",
            "thread_message",
            "error",
            "updated_at",
        ]
    )
    return wake


def _fire(  # noqa: C901, PLR0912, PLR0915
    wake_id, *, now: datetime | None = None, registry: BotRegistry | None = None
) -> tuple[Wake, bool] | None:
    """Process a due wake and return it with whether it fired, if changed."""
    registry_failed = []
    registry = _prime_registry(registry, failed=registry_failed)
    now = now or timezone.now()
    gates = list(_PRE_WAKE_GATES.values())
    wake_snapshot: Wake | None = None
    applicable: list[_RegisteredPreWakeGate] = []
    original_due_at: datetime | None = None
    lease_due_at: datetime | None = None
    gate_state: dict[str, Any] = {}

    with transaction.atomic():
        # Claim under row lock; skip_locked prevents concurrent beat ticks from
        # duplicating either pre-wake classification or firing.
        wake = (
            Wake.objects.select_for_update(skip_locked=True, of=("self",))
            .select_related("session__user")
            .filter(id=wake_id, status=WakeStatus.PENDING, due_at__lte=now)
            .first()
        )
        if wake is None:
            return None

        gate_state = _read_gate_state(wake.session, wake.id)
        if gate_state.get("claim_active"):
            with suppress(KeyError, TypeError, ValueError):
                wake.due_at = datetime.fromisoformat(
                    gate_state["claim_original_due_at"]
                )
            _clear_gate_state(wake.session_id, [wake.id])
            return (
                _commit_fire(
                    wake,
                    now,
                    registry,
                    diagnosis="Previous pre-wake gate evaluation timed out; failing open.",
                ),
                True,
            )

        if (
            not registry_failed
            and gates
            and not human_wrote_since(wake.session, wake.created_at)
        ):
            applicable = [g for g in gates if _gate_applies(g, wake, registry)]

        if not applicable:
            if _GATE_METADATA_KEY in (wake.session.metadata or {}):
                _clear_gate_state(wake.session_id, [wake.id])
            return (_commit_fire(wake, now, registry), True)

        # Hold a short lease on due_at so external classifier/Orca reads run
        # outside transaction.atomic() (required by Decisions spend accounting).
        original_due_at = wake.due_at
        lease_due_at = now + timedelta(seconds=GATE_CLAIM_LEASE_SECONDS)
        wake.due_at = lease_due_at
        wake.updated_at = now
        wake.save(update_fields=["due_at", "updated_at"])
        wake_snapshot = wake
        _write_gate_state(
            wake.session_id,
            wake.id,
            {
                **gate_state,
                "claim_active": True,
                "claim_original_due_at": original_due_at.isoformat(),
                "claim_started_at": now.isoformat(),
            },
        )

    assert wake_snapshot is not None
    assert original_due_at is not None
    assert lease_due_at is not None

    watch_started_raw = gate_state.get("watch_started_at")
    watch_started_at = wake_snapshot.created_at
    if isinstance(watch_started_raw, str) and watch_started_raw:
        try:
            watch_started_at = datetime.fromisoformat(watch_started_raw)
        except ValueError:
            watch_started_at = wake_snapshot.created_at

    gate_ctx = PreWakeGateContext(
        wake=wake_snapshot,
        now=now,
        registry=registry,
        extension_count=int(gate_state.get("extensions") or 0),
        watch_started_at=watch_started_at,
        fingerprints=dict(gate_state.get("fingerprints") or {}),
    )
    extended = []
    decision = _evaluate_gates(applicable, gate_ctx, extended)

    with transaction.atomic():
        wake = (
            Wake.objects.select_for_update(of=("self",))
            .select_related("session__user")
            .filter(id=wake_id, status=WakeStatus.PENDING)
            .first()
        )
        if wake is None or wake.due_at != lease_due_at:
            return None

        if decision.action == "extend" and human_wrote_since(
            wake.session, wake.created_at
        ):
            decision = PreWakeGateDecision(
                action="fire",
                reason="human_wrote_since",
                diagnosis=(
                    "Human message arrived in chat since wake was scheduled; "
                    "waking coordinator."
                ),
            )

        if decision.action == "extend":
            for entry, individual_decision in extended:
                if entry.recheck is None:
                    continue
                try:
                    checked = entry.recheck(gate_ctx, individual_decision)
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "Pre-wake recheck failed; failing open", exc_info=True
                    )
                    checked = PreWakeGateDecision(
                        action="fire",
                        reason="recheck_error",
                        diagnosis="Pre-wake recheck failed; failing open.",
                    )
                if checked is not None and checked.action == "fire":
                    decision = checked
                    break

        if decision.action == "extend":
            delay_seconds = _resolve_extension_delay_seconds(
                original_due_at, wake.created_at, gate_state
            )
            wake.due_at = now + timedelta(seconds=delay_seconds)
            wake.updated_at = now
            wake.save(update_fields=["due_at", "updated_at"])
            new_state = {
                "extensions": int(gate_state.get("extensions") or 0) + 1,
                "delay_seconds": delay_seconds,
                "watch_started_at": _aligned_datetime(
                    watch_started_at, now
                ).isoformat(),
                "fingerprints": {
                    **dict(gate_state.get("fingerprints") or {}),
                    **dict(decision.fingerprints),
                },
            }
            _write_gate_state(wake.session_id, wake.id, new_state)
            return (wake, False)

        wake.due_at = original_due_at
        _clear_gate_state(wake.session_id, [wake.id])
        return (_commit_fire(wake, now, registry, diagnosis=decision.diagnosis), True)


def fire(
    wake_id, *, now: datetime | None = None, registry: BotRegistry | None = None
) -> Wake | None:
    """Fire or extend a due wake and notify after its transaction commits."""
    result = _fire(wake_id, now=now, registry=registry)
    if result is None:
        return None
    wake, fired = result
    _notify(wake.session)
    return wake if fired else None


def _send(
    wake: Wake,
    now: datetime,
    registry: BotRegistry | None,
    *,
    diagnosis: str = "",
) -> ThreadMessage:
    from django_ergo.bots import messaging

    return messaging.send_event(
        wake.session,
        wake_text(wake, now, diagnosis=diagnosis),
        source=SOURCE,
        source_label=SOURCE_LABEL,
        registry=registry,
        metadata={"wake": str(wake.id)},
        depth=wake.depth,
    )


def wake_text(wake: Wake, now: datetime, *, diagnosis: str = "") -> str:
    """The message a fired wake sends: the bot's note and what changed since."""
    tz = _user_timezone(wake.session)
    scheduled = _local(wake.created_at, tz)
    minutes = max(0, round((now - wake.created_at).total_seconds() / 60))
    if human_wrote_since(wake.session, wake.created_at):
        meanwhile = (
            "The user has written in this chat since you scheduled it: read what "
            "they said first, it may change or replace your plan."
        )
    else:
        meanwhile = "Nobody has written in this chat since you scheduled it."
    if wake.chain >= MAX_CHAIN:
        more = (
            f"This is wake {wake.chain} in a row, the last allowed before the user "
            "writes: finish now, or tell the user what is blocked."
        )
    else:
        more = f"This is wake {wake.chain} in a row (at most {MAX_CHAIN})."
    text = (
        f"[Self-wake: you scheduled this turn with ergo_wake_later at "
        f"{scheduled:%Y-%m-%d %H:%M %Z} ({minutes} min ago). It is not a message "
        "from the user.]\n"
        f"{meanwhile} {more}\n\n"
        f"Your note:\n{wake.note}"
    )
    if diagnosis.strip():
        text += f"\n\nPre-wake worker liveness check:\n{diagnosis.strip()}"
    return text


def _user_timezone(session: ConversationSession) -> tzinfo:
    from django_ergo.bots.tools import ToolContext

    return ToolContext(user=session.user).timezone


def _local(moment: datetime, tz: tzinfo) -> datetime:
    """``moment`` in ``tz``; a naive one (USE_TZ = False) is server-local already."""
    return moment.astimezone(tz) if timezone.is_aware(moment) else moment


def delivery_failed(message: ThreadMessage, error: str) -> None:
    """A wake's message failed to deliver, or its turn failed: mark the wake failed.
    Nothing sends it again."""
    wake_id = (message.metadata or {}).get("wake")
    if not wake_id:
        return
    if Wake.objects.filter(id=wake_id, status=WakeStatus.FIRED).update(
        status=WakeStatus.FAILED,
        error=error or "the turn did not answer",
        updated_at=timezone.now(),
    ):
        _notify(message.recipient_session)


def _notify(session: ConversationSession) -> None:
    from django_ergo.bots.todos import notify_session

    notify_session(session)


# -- the skill ---------------------------------------------------------------


def wake_toolkit(ctx: ToolContext) -> FunctionToolkit:  # noqa: C901 - tool registration
    """The ``wake`` skill's tools for one chat."""
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import bot_tool

    @bot_tool(
        name="ergo_wake_later",
        description=LATER_DESCRIPTION,
        parameters={
            "note": {
                "type": "string",
                "description": "For your future self: what you were doing, what to "
                "retry, what comes next",
            },
            "delay_minutes": {
                "type": "number",
                "description": "Minutes from now; give this or at",
            },
            "at": {
                "type": "string",
                "description": "An ISO 8601 time instead, e.g. 2026-11-07T15:30 "
                "(without an offset: the user's timezone)",
            },
        },
        required=["note"],
        aliases={"minutes": "delay_minutes", "reason": "note"},
    )
    def later(note: str, delay_minutes: float | None = None, at: str = "") -> dict:
        tz = ctx.timezone
        wake = schedule(
            ctx.session, note, delay_minutes=delay_minutes, at=at or "", tz=tz
        )
        minutes = round((wake.due_at - timezone.now()).total_seconds() / 60)
        return {
            "wake_id": str(wake.id),
            "due_at": _local(wake.due_at, tz).isoformat(timespec="minutes"),
            "in_minutes": minutes,
            "chain": wake.chain,
            "note": (
                "Scheduled. Tell the user when you'll be back, then end your turn. "
                "It fires once; cancel it with ergo_wake_cancel."
            ),
        }

    @bot_tool(
        name="ergo_wake_cancel",
        description=CANCEL_DESCRIPTION,
        parameters={
            "wake_id": {
                "type": "string",
                "description": (
                    "Optional wake_id from ergo_wake_later; omit to cancel this "
                    "chat's active pending wake."
                ),
            },
        },
        required=[],
        aliases={"id": "wake_id"},
    )
    def cancel_wake(wake_id: str | None = None) -> dict:
        target_id = str(wake_id).strip() if wake_id is not None else ""
        count = cancel(ctx.session, wake_id=target_id or None)
        out: dict[str, Any] = {
            "cancelled": count,
            "note": "Cancelled." if count else "This chat had no pending wake.",
        }
        if target_id and count:
            out["wake_id"] = target_id
        return out

    from django_ergo.bots import recurring_wakes

    @bot_tool(
        name="ergo_wake_recurring",
        description=(
            "Check this chat repeatedly only when the user asks for recurring "
            "checks, e.g. every 5 minutes for 10 hours. Give a finite duration, "
            "explicit-offset expiry, or max_occurrences; never renew it yourself. "
            f"The platform stops the schedule after {recurring_wakes.INVOCATION_LIMIT} checks, even when "
            "periodic_checkins is true. Worker/task results already arrive "
            "naturally; don't poll for them. This grants no permissions, "
            "approvals, or spend authority."
        ),
        parameters={
            "note": {
                "type": "string",
                "description": "What to check and what changes matter",
            },
            "interval_minutes": {"type": "number"},
            "duration_minutes": {
                "type": "number",
                "description": "Finite elapsed duration from now",
            },
            "expires_at": {
                "type": "string",
                "description": "ISO 8601 expiry with UTC offset",
            },
            "max_occurrences": {
                "type": "integer",
                "description": "Maximum dispatched checks",
            },
            "periodic_checkins": {
                "type": "boolean",
                "description": "Only true if user asks for unchanged updates",
            },
        },
        required=["note", "interval_minutes"],
    )
    def recurring(  # noqa: PLR0913 - tool schema
        note: str,
        interval_minutes: float,
        duration_minutes: float | None = None,
        expires_at: str = "",
        max_occurrences: int | None = None,
        periodic_checkins: bool = False,
    ) -> dict:
        now = datetime.now(UTC)
        if duration_minutes is not None and expires_at:
            msg = "Give duration_minutes or expires_at, not both"
            raise ValueError(msg)
        expiry = None
        if duration_minutes is not None:
            try:
                expiry = now + timedelta(minutes=float(duration_minutes))
            except (TypeError, ValueError, OverflowError):
                msg = "duration_minutes must be a finite positive number"
                raise ValueError(msg) from None
        elif expires_at:
            try:
                expiry = datetime.fromisoformat(expires_at)
            except ValueError:
                msg = "expires_at must be an ISO 8601 time with UTC offset"
                raise ValueError(msg) from None
            if timezone.is_naive(expiry):
                msg = "expires_at requires an explicit UTC offset"
                raise ValueError(msg)
        return recurring_wakes.create(
            ctx.session,
            note,
            interval_minutes=interval_minutes,
            expires_at=expiry,
            max_occurrences=max_occurrences,
            periodic_checkins=periodic_checkins,
            now=now,
        )

    @bot_tool(
        name="ergo_wake_recurring_list",
        description="List this chat's recurring checks, finite limits, next run and blocking reason.",
        parameters={},
    )
    def recurring_list() -> dict:
        return {"schedules": recurring_wakes.list_schedules(ctx.session)}

    @bot_tool(
        name="ergo_wake_recurring_control",
        description=(
            "Pause, resume, or cancel a recurring check in this chat by schedule_id. "
            "Resume never extends expiry or count or approves blocked tools. "
            "Cancellation prevents queued checks; a running turn must be stopped separately."
        ),
        parameters={
            "schedule_id": {"type": "string"},
            "action": {"type": "string", "enum": ["pause", "resume", "cancel"]},
        },
        required=["schedule_id", "action"],
    )
    def recurring_control(schedule_id: str, action: str) -> dict:
        return recurring_wakes.control(ctx.session, schedule_id, action)

    return FunctionToolkit(
        [
            later.__bot_tool__,
            cancel_wake.__bot_tool__,
            recurring.__bot_tool__,
            recurring_list.__bot_tool__,
            recurring_control.__bot_tool__,
        ],
        ctx,
    )


def wake_context(ctx: ToolContext, message: str) -> list:
    """The pending wake in the turn's context, while there is one."""
    from django_ergo.conversation.context import TextContextSource

    def text() -> str:
        wake = pending_wake(ctx.session)
        if wake is None:
            return ""
        due = _local(wake.due_at, ctx.timezone)
        return (
            f"Due {due:%Y-%m-%d %H:%M %Z}; your note: {wake.note}\n"
            "It still fires if the user writes; cancel it with ergo_wake_cancel "
            "if it is no longer needed."
        )

    def recurring_text() -> str:
        import json

        from django_ergo.bots.recurring_wakes import list_schedules

        return json.dumps(list_schedules(ctx.session), default=str)

    return [
        TextContextSource("Pending self-wake", text, weight=2),
        TextContextSource("Recurring checks", recurring_text, weight=2),
    ]


def wake_skills() -> list[SkillDef]:
    """The built-in ``wake`` skill, loaded in every chat and thread."""
    from django_ergo.bots.skillset import SkillDef

    return [
        SkillDef(
            "wake",
            "Schedule one later turn of your own in this chat, to wait out a rate "
            "limit or a long external job",
            toolkits=lambda ctx: [wake_toolkit(ctx)],
            context=wake_context,
            always=True,
            source="built-in",
        )
    ]
