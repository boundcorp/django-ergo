"""Retire a stale approval quietly (``manage.py ergo_retire_approval``).

For a call parked in ``awaiting_approval`` whose request was already met
another way, or is otherwise superseded. Retiring never resumes the bot: no
tool runs, no model is called and nothing is posted to Telegram or any other
channel. The call ends ``stopped`` with an audit record in its metadata
(``approval_retired``: when, why, by whom, and what was pending); its
undelivered approval prompt stops being retried; open tool uses in the
transcript get a "not run" result so the chat stays well formed; a delegated
message waiting on it fails without a reply to its sender.

Service requests (``service_actor``) are refused: they settle through their
own outbox, so deny those normally.
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import MessageBlock
from django_ergo.conversation.models import SessionMessage
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import ThreadMessageStatus

RETIRED_KEY = "approval_retired"
RETIRED_CATEGORY = "approval_retired"
# ``plugins.telegram.ESCALATION_DELIVERY_KEY`` (bots must not import plugins).
ESCALATION_DELIVERY_KEY = "telegram_approval_delivery"


def retire_approval(
    call_id: str, reason: str, *, actor: str = "operator", dry_run: bool = False
) -> dict:
    """Retire one awaiting-approval call. Returns what was (or would be) done.

    Idempotent: a call no longer awaiting approval is reported and left alone.
    """
    from django_ergo.bots import messaging
    from django_ergo.conversation.messages import next_sequence

    reason = (reason or "").strip() or "superseded"
    with transaction.atomic():
        call = (
            StructuredCall.objects.select_for_update(of=("self",))
            .select_related("session")
            .filter(pk=call_id)
            .first()
        )
        if call is None:
            return {"call": call_id, "result": "not_found"}
        report = {"call": str(call.pk), "session": str(call.session_id)}
        if call.status != StructuredCallStatus.AWAITING_APPROVAL:
            return {
                **report,
                **_settle_stopped(call, dry_run=dry_run),
                "result": "not_awaiting_approval",
                "status": call.status,
            }
        meta = dict(call.metadata or {})
        if "service_actor" in meta:
            return {**report, "result": "refused_service_call"}
        pending = [
            item.get("id")
            for item in meta.get("pending_approvals") or []
            if isinstance(item, dict) and item.get("id")
        ]
        close_tool_uses = (
            bool(pending)
            and call.session_id is not None
            and not meta.get("deferred_tool_result_closed")
        )
        delivery = dict(meta.get(ESCALATION_DELIVERY_KEY) or {})
        report.update(
            pending_approvals=pending,
            escalation_delivery=delivery.get("status", ""),
            close_tool_uses=close_tool_uses,
            thread_message=meta.get("thread_message") or "",
        )
        if dry_run:
            return {**report, "result": "would_retire"}

        now = timezone.now()
        meta[RETIRED_KEY] = {
            "at": now.isoformat(),
            "reason": reason[:500],
            "by": actor[:100],
            "pending_approvals": pending,
            "escalation_delivery": delivery.get("status", ""),
        }
        if delivery:
            delivery.pop("text", None)  # the prompt text was only kept to retry
            meta[ESCALATION_DELIVERY_KEY] = {**delivery, "status": "retired"}
        call.metadata = meta
        report["settled_notices"] = _settle_queued_notices(call, save=False)
        call.status = StructuredCallStatus.STOPPED
        call.error = f"Approval retired without running: {reason[:300]}"
        call.error_category = RETIRED_CATEGORY
        call.save(
            update_fields=[
                "metadata",
                "status",
                "error",
                "error_category",
                "updated_at",
            ]
        )
        message = None
        if meta.get("thread_message"):
            message = (
                ThreadMessage.objects.select_for_update()
                .filter(pk=meta["thread_message"])
                .exclude(
                    status__in=[
                        ThreadMessageStatus.ANSWERED,
                        ThreadMessageStatus.FAILED,
                    ]
                )
                .first()
            )
        if close_tool_uses:
            # In the same transaction as the stop, so no turn can start on an
            # open tool_use in between and a crash leaves neither half.
            # Sequence writers serialize on the session row (``add_message``).
            ConversationSession.objects.select_for_update(no_key=True).only("pk").get(
                pk=call.session_id
            )
            closing = SessionMessage.objects.create(
                session_id=call.session_id,
                role="user",
                sequence=next_sequence(call.session),
            )
            for i, tool_use_id in enumerate(pending):
                MessageBlock.objects.create(
                    message=closing,
                    sequence=i,
                    block_type="tool_result",
                    tool_result_for=tool_use_id,
                    tool_result_content=f"Not run: {call.error}",
                    is_error=True,
                )
        if message is not None:
            messaging.fail(message, call.error, notify_sender=False)
    return {**report, "result": "retired"}


def _settle_stopped(call, *, dry_run: bool) -> dict:
    """An already stopped call: an earlier retire (or stop) may have left its
    notice queued; settle it (not on a dry run)."""
    if dry_run or call.status != StructuredCallStatus.STOPPED:
        return {}
    return {"settled_notices": _settle_queued_notices(call)}


def _settle_queued_notices(call, *, save: bool = True) -> int:
    """Settle the stopped call's queued Telegram notice (its undelivered-approval
    follow-up) as ``suppressed`` and clear its retry marker, so nothing
    announces a retired call later. Returns how many notices were settled.
    ``save=False``: the caller saves ``call.metadata``.
    """
    from django_ergo.conversation.models import TelegramNotice

    meta = dict(call.metadata or {})
    delivery = dict(meta.get(ESCALATION_DELIVERY_KEY) or {})
    if delivery and (
        "next_attempt_at" in delivery or delivery.get("persistent_notice") == "due"
    ):
        delivery.pop("next_attempt_at", None)
        if delivery.get("persistent_notice") == "due":
            delivery["persistent_notice"] = "settled"
        meta[ESCALATION_DELIVERY_KEY] = delivery
        call.metadata = meta
        if save:
            call.save(update_fields=["metadata", "updated_at"])
    now = timezone.now()
    # ``plugins.telegram.SUPPRESSED_NOTICE`` and its queued states.
    return TelegramNotice.objects.filter(
        notice_key=f"escalation-undelivered:{call.pk}",
        notice__in=["due", "followup_due", "unconfirmed"],
    ).update(notice="suppressed", notice_at=now, notice_retry_at=None, updated_at=now)
