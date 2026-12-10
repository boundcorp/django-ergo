"""#468 re-review regressions: group rooms stay quiet for failed handoffs and
approvals only super_admin can decide, on every delivery path. All Telegram
methods are faked."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from asgiref.sync import async_to_sync

from django_ergo.bots import messaging
from django_ergo.bots.runtime import TurnResult
from django_ergo.conversation.models import BotJob
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import TelegramNotice
from django_ergo.conversation.models import ThreadMessage
from django_ergo.plugins import telegram
from tests.test_telegram_background_failures_internal import _owner_notes
from tests.test_telegram_background_failures_internal import _result
from tests.test_telegram_policy_trust_boundary import GABE_ID
from tests.test_telegram_policy_trust_boundary import LEE_ID
from tests.test_telegram_policy_trust_boundary import QA_CHAT_ID
from tests.test_telegram_policy_trust_boundary import _bot
from tests.test_telegram_policy_trust_boundary import _env
from tests.test_telegram_policy_trust_boundary import _escalation
from tests.test_telegram_policy_trust_boundary import _msg
from tests.test_telegram_policy_trust_boundary import lee  # noqa: F401
from tests.test_telegram_quiet_room_notices import _capture
from tests.test_telegram_quiet_room_notices import _qa_session
from tests.test_telegram_quiet_room_notices import _room_texts

pytestmark = pytest.mark.django_db


def _lee_approval(bot, user, session):
    """A super_admin's (Lee's) request in the QA room, awaiting one approval."""
    env = _env(bot, LEE_ID)
    result = _result(
        session,
        user,
        target=env["telegram_reply_target"],
        telegram_actor=env["telegram_actor"],
        pending_approvals=[{"id": "tu_lee", "name": "sensitive_action", "input": {}}],
    )
    result.call.status = StructuredCallStatus.AWAITING_APPROVAL
    result.call.save(update_fields=["status"])
    result.approvals = [
        SimpleNamespace(tool_use_id="tu_lee", tool_name="sensitive_action", preview="")
    ]
    return result, env["telegram_reply_target"]


def _rooms_only(bot):
    """The QA bot with its rooms but no policy."""
    tg = telegram.TelegramPlugin(
        bot=bot, config={**bot.plugin("telegram").config, "policy": None}
    )
    tg.on_load()
    assert tg.policy is None and tg.rooms
    return tg


# P1-2: a handoff that failed on its budget (``fail``: the message is FAILED).


def test_budget_failed_handoff_reply_is_kept_internal(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    sent = _capture(tg)
    qa = _qa_session(lee, bot)
    delegate = async_to_sync(bot.main_session)(lee)
    env = _env(bot, GABE_ID)
    request = ThreadMessage.objects.create(
        sender_session=qa, recipient_session=delegate, text="handoff", metadata=env
    )
    failed = _result(
        delegate, lee, error="budget exhausted", thread_message=str(request.pk)
    )
    failed.call.error_category = messaging.BUDGET_ERROR_CATEGORY
    failed.call.save(update_fields=["error_category"])
    messaging._route_reply(
        bot, delegate, TurnResult(session=delegate, call=failed.call)
    )
    request.refresh_from_db()
    assert request.status == "failed"
    answer = ThreadMessage.objects.get(in_reply_to=request)
    assert "budget exhausted" in answer.text
    result = _result(
        qa,
        lee,
        text="The handoff failed because its budget was exhausted.",
        target=env["telegram_reply_target"],
        thread_message=str(answer.pk),
    )
    async_to_sync(tg.after_turn)(qa, answer.text, result)
    assert _room_texts(sent) == []
    assert len(_owner_notes(bot, lee)) == 1
    # The same incident from the failed message itself and from its reply.
    assert messaging.origin_failure(request.pk) == (
        "delegated handoff failed",
        f"handoff-failed:{request.pk}",
    )
    assert messaging.origin_failure(answer.pk)[1] == f"handoff-failed:{request.pk}"


def test_answered_handoff_is_not_a_failed_origin(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    qa = _qa_session(lee, bot)
    request = ThreadMessage.objects.create(
        sender_session=qa,
        recipient_session=qa,
        text="handoff",
        status="answered",
        reply_text="done",
    )
    answer = ThreadMessage.objects.create(
        recipient_session=qa, text="done", in_reply_to=request
    )
    assert messaging.origin_failure(request.pk) == ("", "")
    assert messaging.origin_failure(answer.pk) == ("", "")


# P1-3a: rooms configured, no policy: only super_admin can decide in a room.


def test_rooms_without_policy_keep_a_writers_approval_out_of_the_room(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg = _rooms_only(bot)
    sent = _capture(tg, dm_closed=False)
    qa = _qa_session(lee, bot)
    _, result, _ = _escalation(bot, lee, qa)
    message = _msg(QA_CHAT_ID, GABE_ID)
    room = tg.rooms["qa"]
    target = tg.reply_target_for_message(message, room=room)
    actor = tg.actor_envelope_for(message, room=room)
    assert actor["role"] == "writer"
    result.call.metadata.update(telegram_actor=actor, telegram_reply_target=target)
    result.call.save(update_fields=["metadata"])
    async_to_sync(tg.deliver)(QA_CHAT_ID, result, reply_target=target)
    assert _room_texts(sent) == []
    assert len(_room_texts(sent, int(LEE_ID))) == 1  # the approver's prompt


def test_rooms_without_policy_still_prompt_a_super_admin_in_the_room(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg = _rooms_only(bot)
    sent = _capture(tg, dm_closed=False)
    result, target = _lee_approval(bot, lee, _qa_session(lee, bot))
    async_to_sync(tg.deliver)(QA_CHAT_ID, result, reply_target=target)
    assert len(_room_texts(sent)) == 1
    assert _room_texts(sent, int(LEE_ID)) == []


# P1-3b: the callback's ``deliver`` keeps the original background classification.


def test_scheduled_approval_stays_quiet_on_callback_delivery_after_a_claim_fault(
    tmp_path,
    lee,  # noqa: F811
    monkeypatch,
):
    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    sent = _capture(tg, dm_closed=False)
    qa = _qa_session(lee, bot)
    result, target = _lee_approval(bot, lee, qa)
    wake = ThreadMessage.objects.create(
        recipient_session=qa, text="scheduled", metadata={"schedule": "nightly"}
    )
    result.call.metadata["thread_message"] = str(wake.pk)
    result.call.save(update_fields=["metadata"])
    with monkeypatch.context() as patch:
        patch.setattr(
            tg, "_claim_delivery", AsyncMock(side_effect=RuntimeError("claim fault"))
        )
        async_to_sync(tg.after_turn)(qa, wake.text, result)
    assert sent == []
    # The callback then delivers to the original chat.
    async_to_sync(tg.deliver)(QA_CHAT_ID, result, reply_target=target)
    assert _room_texts(sent) == []
    assert len(_room_texts(sent, int(LEE_ID))) == 1


def test_requested_handoff_reply_approval_still_prompts_the_room_on_callback(
    tmp_path,
    lee,  # noqa: F811
):
    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    sent = _capture(tg, dm_closed=False)
    qa = _qa_session(lee, bot)
    result, target = _lee_approval(bot, lee, qa)
    request = ThreadMessage.objects.create(
        sender_session=qa, recipient_session=qa, text="handoff"
    )
    answer = ThreadMessage.objects.create(
        recipient_session=qa, text="done", in_reply_to=request
    )
    result.call.metadata["thread_message"] = str(answer.pk)
    result.call.save(update_fields=["metadata"])
    async_to_sync(tg.deliver)(QA_CHAT_ID, result, reply_target=target)
    assert len(_room_texts(sent)) == 1


# P1-4: the room's one approval prompt failing to send stays an approval incident.


def test_room_approval_send_failure_stays_in_the_approval_path(
    tmp_path,
    lee,  # noqa: F811
    monkeypatch,
):
    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    sent = _capture(tg, dm_closed=False, fail_room=True)
    qa = _qa_session(lee, bot)
    result, _ = _lee_approval(bot, lee, qa)
    tg._username = "storytime"
    monkeypatch.setattr(bot, "pending_call", AsyncMock(return_value=None))
    monkeypatch.setattr(bot, "ask", AsyncMock(return_value=result))
    monkeypatch.setattr(tg, "_reset_connections", AsyncMock())
    update = {"update_id": 654, "message": _msg(QA_CHAT_ID, LEE_ID)}
    job = BotJob.objects.create(
        bot_name=bot.name,
        name="review",
        target=telegram.JOB_TARGET,
        status="pending",
        args={"update": update},
    )
    async_to_sync(tg.process)(job)
    job.refresh_from_db()
    assert job.status != "failed"
    result.call.refresh_from_db()
    ledger = result.call.metadata[telegram.DELIVERIES_KEY]
    assert any(v["state"] == "uncertain" for v in ledger.values())
    assert len(_room_texts(sent)) == 1  # the one attempted room prompt
    notes = _owner_notes(bot, lee)
    assert len(notes) == 1
    assert f"Approval prompt for call {result.call.pk}" in notes[0]
    assert "not handled" not in notes[0]


def test_private_approval_send_failure_still_raises(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    _capture(tg, dm_closed=True)
    result, _ = _lee_approval(bot, lee, async_to_sync(bot.main_session)(lee))
    with pytest.raises(RuntimeError):  # unchanged: the update's own failure path
        async_to_sync(tg.send_result)(int(LEE_ID), result, reply_target=None)


# P2-1: a call stopped after the notice claim announces nothing.


def test_call_stopped_after_notice_claim_is_suppressed(tmp_path, lee, monkeypatch):  # noqa: F811
    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    sent = _capture(tg, dm_closed=False)
    result, _ = _lee_approval(bot, lee, _qa_session(lee, bot))
    call = result.call
    call.metadata[telegram.ESCALATION_DELIVERY_KEY] = {"status": "undelivered"}
    call.save(update_fields=["metadata"])
    key = f"escalation-undelivered:{call.pk}"
    tg.record_notice(key, {"chat_id": int(LEE_ID)}, "still waiting", kind="escalation")
    claim = telegram._claim_notice

    def stop_after_claim(model, lookup):
        phase = claim(model, lookup)
        if phase and lookup.get("notice_key") == key:
            type(call).objects.filter(pk=call.pk).update(
                status=StructuredCallStatus.STOPPED
            )
        return phase

    monkeypatch.setattr(telegram, "_claim_notice", stop_after_claim)
    assert async_to_sync(tg.sweep_notices)() == 0
    assert async_to_sync(tg.sweep_notices)() == 0
    assert sent == []
    assert TelegramNotice.objects.get(notice_key=key).notice == "suppressed"
