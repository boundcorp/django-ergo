# ruff: noqa: SLF001

"""Bot runtime implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._facade import facade as _facade

if TYPE_CHECKING:
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import StructuredCall


async def _carried_origin_for_call(call) -> list[str]:
    """Privacy origins carried on the ThreadMessage linked to ``call``, if any."""
    tm_id = (call.metadata or {}).get("thread_message")
    if not tm_id:
        return []
    from django_ergo.conversation.models import ThreadMessage

    tm = await ThreadMessage.objects.filter(pk=tm_id).afirst()
    if tm is None:
        return []
    raw_origin = (tm.metadata or {}).get(_facade().pools.ORIGIN_KEY)
    return [str(n) for n in raw_origin] if isinstance(raw_origin, list) else []


def _notice_target_fields(target) -> dict:
    """JSON-safe routing fields matching TelegramPlugin._notice_target."""
    if not isinstance(target, dict):
        return {}
    keys = (
        "chat_id",
        "room_id",
        "message_thread_id",
        "is_topic_message",
        "message_id",
        "reply_threading",
    )
    return {k: target[k] for k in keys if isinstance(target.get(k), str | int | bool)}


def _refusal_notice_outbox_spec(  # noqa: PLR0911
    bot, env: dict | None, text: str, *, key: str
) -> tuple[str, str, dict] | None:
    """Compute the exact TelegramNotice outbox key/bot/target for ``announce_refusal``.

    Returns ``None`` for service, mixed, untrusted, malformed, or unauthenticated
    bare-target envelopes so generic Telegram refusal notices are never created
    or leaked for them.
    """
    from django_ergo.bots.policy_review import UNTRUSTED_ENVELOPE_KEY
    from django_ergo.bots.policy_review import _issuing_telegram_plugin
    from django_ergo.bots.policy_review import _refusal_notice_key
    from django_ergo.bots.policy_review import _requires_authenticated_telegram_actor

    if not isinstance(env, dict) or not env:
        return None
    if UNTRUSTED_ENVELOPE_KEY in env or "service_actor" in env:
        return None
    target = env.get("telegram_reply_target")
    if bot is None or not isinstance(target, dict) or target.get("chat_id") is None:
        return None
    actor = env.get("telegram_actor")
    if "telegram_actor" in env and not isinstance(actor, dict):
        return None
    if not isinstance(actor, dict) and _requires_authenticated_telegram_actor(bot):
        return None
    issuer = actor.get("bot_name") if isinstance(actor, dict) else ""
    plugin = _issuing_telegram_plugin(bot, str(issuer or ""))
    if plugin is None:
        plugin_fn = getattr(bot, "plugin", None)
        plugin = plugin_fn("telegram") if callable(plugin_fn) else None
    if not callable(getattr(plugin, "announce", None)):
        return None
    bot_name = getattr(getattr(plugin, "bot", None), "name", "") or ""
    notice_key = _refusal_notice_key(bot_name, target, text, key)
    return notice_key, bot_name, _facade()._notice_target_fields(target)


def _refusal_side_effects_settled(
    call, bot, resume_turn: dict, reason: str, service_row
) -> bool:
    """Whether every durable refusal side effect (linked ``ThreadMessage``,
    ``ExternalServiceRequest`` / outbox or follow-up notice, and ``#454``
    Telegram refusal notice/receipt) has actually settled."""
    from django_ergo.bots.policy_review import has_verified_notice_receipt
    from django_ergo.bots.service_intake import service_refusal_delivery_settled
    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import TelegramNotice
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus

    meta = call.metadata or {}
    message_id = meta.get("thread_message")
    if message_id:
        tm_status = (
            ThreadMessage.objects.filter(id=message_id)
            .values_list("status", flat=True)
            .first()
        )
        if tm_status is not None and tm_status not in (
            ThreadMessageStatus.ANSWERED,
            ThreadMessageStatus.FAILED,
        ):
            return False
    event_key = f"resume:{call.pk}"
    if service_row is not None:
        fresh_row = ExternalServiceRequest.objects.filter(pk=service_row.pk).first()
        return service_refusal_delivery_settled(fresh_row, bot, event_key)
    if reason:
        spec = _facade()._refusal_notice_outbox_spec(
            bot, resume_turn, f"Approval not resumed: {reason}", key=event_key
        )
        if spec is not None:
            notice_key, bot_name, _target = spec
            if TelegramNotice.objects.filter(
                notice_key=notice_key, bot_name=bot_name
            ).exists():
                return True
            return has_verified_notice_receipt(
                bot_name=bot_name,
                kind="refusal",
                notice_key=notice_key,
                event_key=event_key,
                call_id=str(call.pk),
                service_request_id="",
            )
    return True


def delegate_refusal_needs_settlement(call, *, bot=None) -> bool:
    """Whether a FAILED policy_refused delegated call still has unfinished settlement."""
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import StructuredCallStatus

    if (
        call.engine_type != "antigravity"
        or call.status != StructuredCallStatus.FAILED
        or call.error_category != POLICY_REFUSED_CATEGORY
    ):
        return False
    integrity_ok, service_row = verify_call_service_envelope(bot, call)
    if not integrity_ok:
        return False
    meta = call.metadata or {}
    settlement = meta.get("delegate_refusal_settlement")
    resume_turn = envelope_from_metadata(meta)
    reason = str(
        (settlement.get("reason") if isinstance(settlement, dict) else "")
        or call.error
        or ""
    )
    # Check authoritative linked state and delivery receipts BEFORE honoring
    # metadata["delegate_refusal_settlement"]["state"] == "settled", so forged
    # tombstones or swallowed Phase 2 exceptions can never strand settlement.
    if not _facade()._refusal_side_effects_settled(
        call, bot, resume_turn, reason, service_row
    ):
        return True
    return isinstance(settlement, dict) and settlement.get("state") == "pending"


def service_refusal_needs_settlement(call, *, bot=None) -> bool:
    """Whether a FAILED policy_refused non-delegated service call still has an
    unsettled ``ExternalServiceRequest``, unposted outbox, missing follow-up
    notice/receipt, or unsettled ``ThreadMessage``."""
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import StructuredCallStatus

    if (
        call.engine_type == "antigravity"
        or call.status != StructuredCallStatus.FAILED
        or call.error_category != POLICY_REFUSED_CATEGORY
    ):
        return False
    integrity_ok, service_row = verify_call_service_envelope(bot, call)
    if not integrity_ok or service_row is None:
        return False
    resume_turn = envelope_from_metadata(call.metadata)
    return not _facade()._refusal_side_effects_settled(
        call, bot, resume_turn, str(call.error or ""), service_row
    )


def settle_failed_service_call(bot, call) -> bool:
    """Finish settlement for a verified pre-failed ``policy_refused`` non-delegated
    service call without running any engine or tool.

    Same-bot/same-session calls settle via ``settle_call``; cross-bot or
    cross-session verified service calls settle/notify via ``announce_refusal``
    using the issuing bot and bound origin without attaching another session's
    call to ``ExternalServiceRequest.call``."""
    from django.db import transaction

    from django_ergo.bots.policy_review import announce_refusal
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.service_intake import settle_call
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus

    integrity_ok, service_row = verify_call_service_envelope(bot, call)
    if not integrity_ok or service_row is None:
        return False
    if not _facade().service_refusal_needs_settlement(call, bot=bot):
        return False
    reason = call.error or "refused by policy"
    message_id = (call.metadata or {}).get("thread_message")
    if message_id:
        with transaction.atomic():
            locked_call = (
                _facade()
                .StructuredCall.objects.select_for_update(of=("self",))
                .select_related("session")
                .filter(pk=call.pk)
                .first()
            )
            if locked_call is None:
                return False
            locked_ok, locked_row = verify_call_service_envelope(
                bot, locked_call, lock_row=True
            )
            if not locked_ok or locked_row is None:
                return False
            message = (
                ThreadMessage.objects.select_for_update().filter(id=message_id).first()
            )
            if message is not None and message.status not in (
                ThreadMessageStatus.ANSWERED,
                ThreadMessageStatus.FAILED,
            ):
                _facade().messaging.fail(message, reason, notify_sender=False)
    same_origin = (
        bot is not None
        and getattr(bot, "name", None) == service_row.bot_name
        and str(call.session_id) == str(service_row.session_id)
    )
    if same_origin:
        settle_call(bot, call)
        if _facade().service_refusal_needs_settlement(call, bot=bot):
            resume_turn = envelope_from_metadata(call.metadata)
            announce_refusal(
                bot,
                resume_turn,
                f"Approval not resumed: {reason}",
                key=f"resume:{call.pk}",
            )
    else:
        resume_turn = envelope_from_metadata(call.metadata)
        announce_refusal(
            bot,
            resume_turn,
            f"Approval not resumed: {reason}",
            key=f"resume:{call.pk}",
        )
    _facade().messaging.redispatch_waiting(
        call.session_id, registry=getattr(bot, "registry", None)
    )
    return True


def _resume_pending_delegate_refusal(
    bot, session: ConversationSession, *, call_id: str = ""
) -> StructuredCall | None:
    """Finish settlement for an interrupted delegated or service policy refusal on ``session``."""
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.service_intake import settle_call
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import StructuredCallStatus

    qs = session.structured_calls.filter(
        status=StructuredCallStatus.FAILED,
        error_category=POLICY_REFUSED_CATEGORY,
    ).order_by("-created_at")
    if call_id:
        qs = qs.filter(pk=call_id)
    for candidate in qs[:5]:
        integrity_ok, service_row = verify_call_service_envelope(bot, candidate)
        if not integrity_ok:
            continue
        if candidate.engine_type == "antigravity":
            if _facade().delegate_refusal_needs_settlement(candidate, bot=bot):
                resume_turn = envelope_from_metadata(candidate.metadata)
                if _facade().refuse_delegate_call(
                    bot,
                    candidate,
                    resume_turn,
                    candidate.error or "Delegated approval refused.",
                    from_statuses=(),
                ):
                    if service_row is not None:
                        settle_call(bot, candidate)
                    return candidate
        elif service_row is not None and _facade().settle_failed_service_call(
            bot, candidate
        ):
            return candidate
    return None


def refuse_delegate_call(  # noqa: C901, PLR0915
    bot,
    call,
    resume_turn: dict,
    reason: str,
    *,
    from_statuses: tuple[str, ...],
) -> bool:
    """Atomically fail and durably settle a delegated approval refusal across crash boundaries.

    Phase 1 (single DB transaction under row lock): transitions ``call`` from
    ``from_statuses`` to ``FAILED`` (preserving existing metadata such as
    ``tool_invocations``), fails any unsettled linked ``ThreadMessage`` with
    ``notify_sender=False``, and records the durable ``TelegramNotice`` outbox row
    so notice retry survives crashes immediately after commit. If ``call`` is
    already ``FAILED`` (``policy_refused``) with unfinished settlement from a
    prior interrupted attempt, resumes idempotently without re-running tools.

    Phase 2 (post-commit, resumable on retry): delivers the deduplicated origin
    notice via ``announce_refusal``, calls ``messaging.redispatch_waiting``, and
    marks ``metadata["delegate_refusal_settlement"]["state"] = "settled"``.
    """
    from django.db import transaction
    from django.utils import timezone

    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.bots.policy_review import announce_refusal
    from django_ergo.bots.policy_review import record_notice_receipt
    from django_ergo.bots.service_intake import _envelope_integrity_error
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import StructuredCallStatus
    from django_ergo.conversation.models import TelegramNotice
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus

    if _envelope_integrity_error(resume_turn):
        return False
    effective_reason = reason
    should_finalize = False
    with transaction.atomic():
        locked = (
            _facade()
            .StructuredCall.objects.select_for_update()
            .filter(pk=call.pk)
            .first()
        )
        if locked is None:
            return False
        integrity_ok, _service_row = verify_call_service_envelope(
            bot, locked, lock_row=True
        )
        if not integrity_ok:
            return False
        meta = dict(locked.metadata or {})
        settlement = meta.get("delegate_refusal_settlement")
        if locked.status in from_statuses:
            effective_reason = reason
            meta["delegate_refusal_settlement"] = {
                "state": "pending",
                "reason": effective_reason,
            }
            locked.status = StructuredCallStatus.FAILED
            locked.error = effective_reason
            locked.error_category = POLICY_REFUSED_CATEGORY
            locked.metadata = meta
            locked.updated_at = timezone.now()
            locked.save(
                update_fields=[
                    "status",
                    "error",
                    "error_category",
                    "metadata",
                    "updated_at",
                ]
            )
            should_finalize = True
        elif (
            locked.status == StructuredCallStatus.FAILED
            and locked.error_category == POLICY_REFUSED_CATEGORY
        ):
            effective_reason = str(
                (settlement.get("reason") if isinstance(settlement, dict) else "")
                or locked.error
                or reason
            )
            if _facade().delegate_refusal_needs_settlement(locked, bot=bot):
                if (
                    not isinstance(settlement, dict)
                    or settlement.get("state") != "pending"
                ):
                    meta["delegate_refusal_settlement"] = {
                        "state": "pending",
                        "reason": effective_reason,
                    }
                    locked.metadata = meta
                    locked.updated_at = timezone.now()
                    locked.save(update_fields=["metadata", "updated_at"])
                should_finalize = True
        if not should_finalize:
            return False

        message_id = meta.get("thread_message")
        message = (
            ThreadMessage.objects.select_for_update().filter(id=message_id).first()
            if message_id
            else None
        )
        if message is not None and message.status not in (
            ThreadMessageStatus.ANSWERED,
            ThreadMessageStatus.FAILED,
        ):
            _facade().messaging.fail(message, effective_reason, notify_sender=False)

        notice_text = f"Approval not resumed: {effective_reason}"
        event_key = f"resume:{call.pk}"
        outbox = _facade()._refusal_notice_outbox_spec(
            bot, resume_turn, notice_text, key=event_key
        )
        if outbox is not None:
            notice_key, bot_name, notice_target = outbox
            notice_target_meta = {
                **notice_target,
                "event_key": event_key,
                "call_id": str(call.pk),
            }
            TelegramNotice.objects.get_or_create(
                notice_key=notice_key,
                defaults={
                    "bot_name": bot_name,
                    "kind": "refusal",
                    "text": notice_text,
                    "notice_target": notice_target_meta,
                },
            )
            record_notice_receipt(
                bot_name=bot_name,
                kind="refusal",
                notice_key=notice_key,
                event_key=event_key,
                call_id=str(call.pk),
                service_request_id="",
            )

    call.refresh_from_db()
    announce_refusal(
        bot,
        resume_turn,
        f"Approval not resumed: {effective_reason}",
        key=f"resume:{call.pk}",
    )
    _facade().messaging.redispatch_waiting(
        call.session_id, registry=getattr(bot, "registry", None)
    )
    with transaction.atomic():
        locked = (
            _facade()
            .StructuredCall.objects.select_for_update()
            .filter(pk=call.pk)
            .first()
        )
        if locked is not None:
            integrity_ok, fresh_service_row = verify_call_service_envelope(
                bot, locked, lock_row=True
            )
            if integrity_ok and _facade()._refusal_side_effects_settled(
                locked, bot, resume_turn, effective_reason, fresh_service_row
            ):
                meta = dict(locked.metadata or {})
                meta["delegate_refusal_settlement"] = {
                    "state": "settled",
                    "reason": effective_reason,
                }
                locked.metadata = meta
                locked.updated_at = timezone.now()
                locked.save(update_fields=["metadata", "updated_at"])
    call.refresh_from_db()
    return True


def refuse_delegate_resume(bot, call, resume_turn: dict, reason: str) -> bool:
    """Atomically fail and durably settle an AWAITING_APPROVAL delegated call."""
    from django_ergo.conversation.models import StructuredCallStatus

    return _facade().refuse_delegate_call(
        bot,
        call,
        resume_turn,
        reason,
        from_statuses=(StructuredCallStatus.AWAITING_APPROVAL,),
    )


def refuse_delegate_recovery(bot, call, resume_turn: dict, reason: str) -> bool:
    """Atomically fail and durably settle an IN_PROGRESS delegated approval call."""
    from django_ergo.conversation.models import StructuredCallStatus

    return _facade().refuse_delegate_call(
        bot,
        call,
        resume_turn,
        reason,
        from_statuses=(StructuredCallStatus.IN_PROGRESS,),
    )
