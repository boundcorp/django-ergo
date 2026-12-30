"""Archive bot threads nobody has used for a while.

A thread (never a root chat) is idle when its last turn, and the session
itself, are older than its bot's ``sessions.archive_after_days`` (default 7,
0 = never). Threads with a turn in progress or waiting for approval, a
thread message still being answered, or a worker still running are left
alone. Archiving closes the session, records ``archived_at`` and cancels the
workers it still has (stopping the coding agents they watch): a resolved
thread leaves nothing running. Idle archives resume on messages; explicit
resolution requires a direct user reply or typed same-outcome followup.

Run ``archive_idle_threads(registry)`` on a schedule (Ergonaut's Celery beat
does it hourly).
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Max
from django.db.models import Q
from django.db.models.functions import Greatest
from django.utils import timezone

from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import PermanentChatError
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import ThreadMessageStatus
from django_ergo.conversation.models import Worker
from django_ergo.conversation.models import WorkerStatus

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from django_ergo.bots.runtime import Bot

BUSY_CALLS = [StructuredCallStatus.IN_PROGRESS, StructuredCallStatus.AWAITING_APPROVAL]
OPEN_MESSAGES = [
    ThreadMessageStatus.QUEUED,
    ThreadMessageStatus.DELIVERED,
    ThreadMessageStatus.WAITING,
]


class AutomaticResolutionDisabledError(ValueError):
    """The schedule requires the thread to stay open."""


def self_resolve_disabled(session: ConversationSession) -> bool:
    """Scheduled threads remain open unless their schedule opted in."""
    metadata = session.metadata or {}
    return (
        bool(metadata.get("schedule"))
        and metadata.get("allow_self_resolve") is not True
    )


def explicitly_resolved(session: ConversationSession) -> bool:
    """Legacy resolved_by rows count; unmarked completed rows remain idle archives."""
    meta = session.metadata or {}
    reason = str(meta.get("archived_reason") or "")
    return session.status == "completed" and bool(
        meta.get("resolved_at")
        or meta.get("resolved_by")
        or reason == "archived by the user"
        or reason.startswith("resolved by ")
    )


def archive(  # noqa: PLR0913
    session: ConversationSession,
    reason: str = "",
    *,
    automatic: bool = False,
    resolved_by: str = "",
    summary: str = "",
    check_pending: bool = False,
) -> None:
    from django_ergo.bots.recurring_wakes import cancel_session

    with transaction.atomic():
        locked = ConversationSession.objects.select_for_update(no_key=True).get(
            pk=session.pk
        )
        locked.require_closable()
        if check_pending:
            from django_ergo.bots.messaging import busy

            if (
                busy(locked)
                or locked.thread_messages.filter(status__in=OPEN_MESSAGES).exists()
                or locked.sent_thread_messages.filter(
                    status__in=OPEN_MESSAGES, in_reply_to__isnull=True
                )
                .filter(~Q(metadata__report=True) | Q(metadata__report__isnull=True))
                .exists()
                or Worker.objects.filter(
                    session=locked,
                    status__in=[WorkerStatus.QUEUED, WorkerStatus.RUNNING],
                )
                .exclude(function="browser:session")
                .exists()
            ):
                msg = "This thread has pending work or approvals; stop or finish them before resolving."
                raise ValueError(msg)
        if automatic and self_resolve_disabled(locked):
            raise AutomaticResolutionDisabledError
        locked.status = "completed"
        locked.metadata = {
            **(locked.metadata or {}),
            "archived_at": timezone.now().isoformat(),
            **(
                {
                    "resolved_at": timezone.now().isoformat(),
                    "resolved_by": resolved_by,
                    "resolved_summary": summary[:2000],
                }
                if resolved_by
                else {}
            ),
            **({"archived_reason": reason} if reason else {}),
        }
        locked.save(update_fields=["status", "metadata", "updated_at"])
        cancel_session(locked)
        from django_ergo.bots.attention import close_session_attention

        close_session_attention(
            locked,
            reason=reason or ("resolved" if resolved_by else "archived"),
            status="resolved" if resolved_by else "dismissed",
            resolved_by=resolved_by or "system",
        )
        session.status = locked.status
        session.metadata = locked.metadata
        session.updated_at = locked.updated_at
        if resolved_by:
            # Do not cancel workers started by a legitimate reopen after commit.
            worker_ids = list(
                Worker.objects.filter(
                    session=locked,
                    status__in=[WorkerStatus.QUEUED, WorkerStatus.RUNNING],
                ).values_list("pk", flat=True)
            )
            transaction.on_commit(lambda: stop_workers(session, worker_ids=worker_ids))
        else:
            transaction.on_commit(lambda: stop_workers(session))


def stop_workers(session: ConversationSession, *, worker_ids=None) -> list[str]:
    """Cancel the session's queued and running workers, and stop the coding agents
    they watch when the session's bot is loaded. Returns what each cancel said."""
    from django_ergo.bots import webhooks
    from django_ergo.bots import workers

    registry = webhooks.get_registry()
    bot = (
        registry.get(session.bot_name)
        if registry and session.bot_name in registry
        else None
    )
    active = Worker.objects.filter(
        session=session, status__in=[WorkerStatus.QUEUED, WorkerStatus.RUNNING]
    )
    if worker_ids is not None:
        active = active.filter(pk__in=worker_ids)
    return [workers.cancel(worker, bot) for worker in active]


def reopen(session: ConversationSession) -> bool:
    """Make an archived thread active again. Returns whether it was archived."""
    with transaction.atomic():
        locked = ConversationSession.objects.select_for_update(no_key=True).get(
            pk=session.pk
        )
        changed = locked.status == "completed"
        if changed:
            locked.status = "active"
            locked.metadata = {
                k: v
                for k, v in (locked.metadata or {}).items()
                if k
                not in (
                    "archived_at",
                    "archived_reason",
                    "resolved_by",
                    "resolved_summary",
                    "resolved_at",
                )
            }
            locked.save(update_fields=["status", "metadata", "updated_at"])
        session.status, session.metadata = locked.status, locked.metadata
        session.updated_at = locked.updated_at
        return changed


def idle_threads(bot: Bot, now: datetime | None = None):
    days = bot.definition.archive_after_days
    if days <= 0:
        return ConversationSession.objects.none()
    cutoff = (now or timezone.now()) - timedelta(days=days)
    return (
        bot.sessions()
        .filter(metadata__bot_role="thread")
        .exclude(status="completed")
        .exclude(structured_calls__status__in=BUSY_CALLS)
        .exclude(thread_messages__status__in=OPEN_MESSAGES)
        .exclude(
            pk__in=Worker.objects.filter(
                status__in=[WorkerStatus.QUEUED, WorkerStatus.RUNNING]
            )
            .exclude(function="browser:session")
            .values("session_id")
        )
        .annotate(last_turn=Max("structured_calls__updated_at"))
        .annotate(last_activity=Greatest("updated_at", "last_turn"))
        .filter(last_activity__lt=cutoff)
        .distinct()
    )


def archive_idle_threads(bots: Iterable[Bot], now: datetime | None = None) -> list[str]:
    """Archive every idle thread of ``bots``. Returns the archived session ids."""
    archived = []
    for bot in bots:
        for session in idle_threads(bot, now):
            try:
                archive(session, reason="idle", automatic=True)
            except (PermanentChatError, AutomaticResolutionDisabledError):
                import logging

                logging.getLogger(__name__).info(
                    "Skipped protected chat during idle archival"
                )
                continue
            archived.append(str(session.id))
    return archived
