"""Broker-neutral turn worker.

``run_turn(turn_id)`` is a plain callable. Celery, Django-Q, a management
command or a cron sweep may all call it; see ``adapters``. Delivery is
at-least-once: a duplicate delivery is a no-op, but a turn recovered after a
worker crash runs its engine again, so engines must tolerate a repeat. Nothing
here claims exactly-once execution.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import connection
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from django_ergo.embed.host import EngineFailure
from django_ergo.embed.host import EngineUnavailable
from django_ergo.embed.host import TurnControl
from django_ergo.embed.host import TurnRequest
from django_ergo.embed.host import TurnResult
from django_ergo.embed.host import get_host
from django_ergo.embed.models import EmbedMessage
from django_ergo.embed.models import EmbedTurn
from django_ergo.embed.models import MessageRole
from django_ergo.embed.models import TurnStatus
from django_ergo.embed.service import enqueue_turn

logger = logging.getLogger(__name__)

# Fixed client-safe failure texts; exception text is never stored.
FAILURES = {
    "engine_error": "The assistant could not complete this turn.",
    "engine_unavailable": "The assistant is not available.",
    "not_configured": "The assistant is not configured.",
    "approval_required": "This request needs an approval the assistant cannot ask for.",
    "worker_lost": "The worker stopped before finishing this turn.",
}


def _opt(name: str, default: int) -> int:
    return int(getattr(settings, "ERGO_EMBED", {}).get(name, default))


def _worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def run_turn(turn_id, *, worker_id: str | None = None) -> str:
    """Claim and run one turn. Returns the outcome: a turn status or "skipped"."""
    worker_id = worker_id or _worker_id()
    lease = timedelta(seconds=_opt("LEASE_SECONDS", 120))
    now = timezone.now()
    # Conditional update is the claim: exactly one delivery flips QUEUED.
    claimed = EmbedTurn.objects.filter(pk=turn_id, status=TurnStatus.QUEUED).update(
        status=TurnStatus.RUNNING,
        attempts=F("attempts") + 1,
        claimed_by=worker_id,
        lease_expires_at=now + lease,
        started_at=now,
    )
    if not claimed:
        return "skipped"
    turn = EmbedTurn.objects.select_related("conversation").get(pk=turn_id)
    attempt = turn.attempts
    conversation = turn.conversation

    def mine():
        return EmbedTurn.objects.filter(
            pk=turn_id, claimed_by=worker_id, attempts=attempt
        )

    def renew() -> bool:
        """Extend the lease if we still hold the claim; False once it is lost."""
        return bool(
            mine()
            .filter(status__in=(TurnStatus.RUNNING, TurnStatus.STOP_REQUESTED))
            .update(lease_expires_at=timezone.now() + lease)
        )

    def should_stop() -> bool:
        # A lost claim (recovered elsewhere) stops us too.
        row = mine().values_list("status", flat=True).first()
        if row is None:
            return True
        renew()
        return row != TurnStatus.RUNNING

    # The lease is renewed on a timer, not only when the engine yields, so one
    # long provider call cannot expire it and let recover_stale start a second
    # live run. One thread per running turn; it is stopped and joined below.
    stop_beat = threading.Event()
    beat = threading.Thread(
        target=_heartbeat,
        args=(renew, stop_beat, _heartbeat_interval(lease)),
        name=f"embed-lease-{turn_id}",
        daemon=True,
    )
    beat.start()
    try:
        return _run_claimed(turn, conversation, mine, should_stop)
    finally:
        stop_beat.set()
        beat.join(timeout=10)


def _heartbeat_interval(lease: timedelta) -> float:
    configured = getattr(settings, "ERGO_EMBED", {}).get("HEARTBEAT_SECONDS")
    interval = float(configured) if configured else lease.total_seconds() / 3
    return max(0.05, min(interval, lease.total_seconds() / 2))


def _heartbeat(renew, stop: threading.Event, interval: float) -> None:
    try:
        while not stop.wait(interval):
            try:
                if not renew():
                    return  # claim lost or turn settled: nothing to extend
            except Exception as exc:  # a transient DB error must not kill it
                logger.error("embed lease renewal failed: %s", type(exc).__name__)
    finally:
        connection.close()  # this thread's own connection


def _run_claimed(turn, conversation, mine, should_stop) -> str:
    turn_id = turn.pk
    try:
        host = get_host()
        engine = host.engines().get(conversation.engine_ref)
        if engine is None:
            raise EngineUnavailable
        prior = tuple(
            conversation.messages.exclude(turn=turn)
            .filter(turn__status=TurnStatus.COMPLETED)
            .order_by("id")
            .values_list("role", "text")
        )
        message = turn.messages.get(role=MessageRole.USER).text
        result = engine(
            TurnRequest(
                conversation_id=str(conversation.id),
                turn_id=str(turn.id),
                tenant=conversation.tenant,
                owner=conversation.owner,
                engine_ref=conversation.engine_ref,
                runtime_ref=conversation.runtime_ref,
                message=message,
                history=prior,
            ),
            TurnControl(should_stop),
        )
        if isinstance(result, str):
            result = TurnResult(text=result)
        return _finish(mine, turn, result)
    except EngineUnavailable:
        return _fail(mine, "engine_unavailable")
    except EngineFailure as exc:
        return _fail(mine, exc.code if exc.code in FAILURES else "engine_error")
    except Exception as exc:
        # Log the type only: engine errors can carry credentials in text.
        logger.error("embed turn %s failed: %s", turn_id, type(exc).__name__)
        code = (
            "not_configured"
            if type(exc).__name__ == "EmbedConfigurationError"
            else "engine_error"
        )
        return _fail(mine, code)


def _finish(mine, turn: EmbedTurn, result: TurnResult) -> str:
    text = (result.text or "")[: _opt("MAX_REPLY_CHARS", 32000)]
    with transaction.atomic():
        now = timezone.now()
        # Stop wins a race with completion: the reply is kept, marked partial.
        for src, dst, partial in (
            (TurnStatus.RUNNING, TurnStatus.COMPLETED, False),
            (TurnStatus.STOP_REQUESTED, TurnStatus.STOPPED, True),
        ):
            if (
                mine()
                .filter(status=src)
                .update(status=dst, finished_at=now, lease_expires_at=None)
            ):
                if text:
                    EmbedMessage.objects.create(
                        conversation_id=turn.conversation_id,
                        turn=turn,
                        role=MessageRole.ASSISTANT,
                        text=text,
                        partial=partial,
                    )
                if result.runtime_ref and dst == TurnStatus.COMPLETED:
                    type(turn.conversation).objects.filter(
                        pk=turn.conversation_id
                    ).update(runtime_ref=result.runtime_ref[:64])
                return dst
    return "skipped"  # the claim was lost (recovered and re-run elsewhere)


def _fail(mine, code: str) -> str:
    now = timezone.now()
    if (
        mine()
        .filter(status=TurnStatus.RUNNING)
        .update(
            status=TurnStatus.FAILED,
            error_code=code,
            error_message=FAILURES[code],
            finished_at=now,
            lease_expires_at=None,
        )
    ):
        return TurnStatus.FAILED
    if (
        mine()
        .filter(status=TurnStatus.STOP_REQUESTED)
        .update(status=TurnStatus.STOPPED, finished_at=now, lease_expires_at=None)
    ):
        return TurnStatus.STOPPED
    return "skipped"


def recover_stale(*, max_attempts: int | None = None) -> dict:
    """Crash recovery: settle turns whose worker lease expired.

    A stop-requested turn becomes stopped; a running turn goes back to queued
    (and is re-enqueued) until ``max_attempts``, then fails as ``worker_lost``.
    Run it periodically (cron, Celery beat, Django-Q schedule).
    """
    max_attempts = max_attempts or _opt("MAX_ATTEMPTS", 3)
    now = timezone.now()
    out = {"requeued": 0, "failed": 0, "stopped": 0}
    stale = EmbedTurn.objects.filter(lease_expires_at__lt=now)
    out["stopped"] = stale.filter(status=TurnStatus.STOP_REQUESTED).update(
        status=TurnStatus.STOPPED, finished_at=now, lease_expires_at=None
    )
    out["failed"] = stale.filter(
        status=TurnStatus.RUNNING, attempts__gte=max_attempts
    ).update(
        status=TurnStatus.FAILED,
        error_code="worker_lost",
        error_message=FAILURES["worker_lost"],
        finished_at=now,
        lease_expires_at=None,
    )
    ids = list(
        stale.filter(status=TurnStatus.RUNNING, attempts__lt=max_attempts).values_list(
            "id", flat=True
        )
    )
    for turn_id in ids:
        if EmbedTurn.objects.filter(
            pk=turn_id, status=TurnStatus.RUNNING, lease_expires_at__lt=now
        ).update(status=TurnStatus.QUEUED, claimed_by="", lease_expires_at=None):
            out["requeued"] += 1
            enqueue_turn(get_host(), str(turn_id))
    return out


def dispatch_queued(*, older_than_seconds: int = 60) -> int:
    """Re-enqueue turns still queued after a lost or failed hand-off."""
    cutoff = timezone.now() - timedelta(seconds=older_than_seconds)
    host = get_host()
    ids = list(
        EmbedTurn.objects.filter(status=TurnStatus.QUEUED, created_at__lt=cutoff)
        .order_by("created_at")
        .values_list("id", flat=True)[:100]
    )
    for turn_id in ids:
        enqueue_turn(host, str(turn_id))
    return len(ids)
