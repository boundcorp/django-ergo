"""Background failures stay out of partner group rooms (durable rule).

Failed or interrupted turns, delegated/worker errors, undelivered approvals,
uncertain uploads and unhandled messages bound for a group room are logged
and noted once in the owner's main chat (a non-waking Ergo note), never
posted. Requested replies still go out once; a request that needs a decision
gets exactly one concise reply. A captured fake Telegram API stands in for
the network: nothing is really sent.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync

from django_ergo.bots.runtime import TurnResult
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import TelegramNotice
from django_ergo.conversation.models import ThreadMessage
from django_ergo.plugins.telegram import TelegramPlugin
from django_ergo.plugins.telegram import is_group_target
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


def _owner_notes(bot, user) -> list[str]:
    main = async_to_sync(bot.main_session)(user)
    return [
        block.text
        for m in main.messages.filter(role="user").order_by("sequence")
        if (m.author or {}).get("kind") == "system"
        for block in m.content_blocks.all()
        if "kept out of the room" in (block.text or "")
    ]


def _result(session, user, *, text="", error="", target=None, **meta):
    call = StructuredCall.objects.create(
        session=session,
        user=user,
        kind="chat_reply",
        status=StructuredCallStatus.FAILED if error else StructuredCallStatus.COMPLETED,
        request="x",
        error=error,
        metadata={"telegram_reply_target": target, **meta} if target else meta,
    )
    reply = SimpleNamespace(text=text, attachments=[], suggestions=[], unchanged=False)
    return TurnResult(session=session, call=call, reply=reply)


def test_is_group_target():
    assert is_group_target({"chat_id": QA_CHAT_ID})
    assert is_group_target(QA_CHAT_ID) and is_group_target(str(QA_CHAT_ID))
    assert not is_group_target({"chat_id": int(LEE_ID)})
    assert not is_group_target({"chat_id": True}) and not is_group_target(None)


@pytest.mark.django_db
def test_delegated_worker_failure_stays_internal(tmp_path, lee):  # noqa: F811
    """A worker/delegated turn's error bound for the room is noted for the owner."""
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg)
    qa = _qa_session(lee, bot)
    target = _env(bot, GABE_ID)["telegram_reply_target"]
    message = ThreadMessage.objects.create(
        sender_session=qa,
        recipient_session=qa,
        text="worker done",
        metadata={"worker_finished": True},
    )
    result = _result(
        qa,
        lee,
        error="Worker crashed: OOM",
        target=target,
        thread_message=str(message.pk),
    )
    async_to_sync(tg.after_turn)(qa, "worker done", result)
    async_to_sync(tg.after_turn)(qa, "worker done", result)  # replay: still once
    assert _room_texts(sent) == []
    (note,) = _owner_notes(bot, lee)
    assert "Worker crashed: OOM" in note


@pytest.mark.django_db
def test_failed_requested_turn_sends_reply_text_but_not_the_error(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg, dm_closed=False)
    qa = _qa_session(lee, bot)
    target = _env(bot, GABE_ID)["telegram_reply_target"]
    with_text = _result(
        qa, lee, text="Here is B1.", error="tool timeout", target=target
    )
    async_to_sync(tg.send_result)(QA_CHAT_ID, with_text, reply_target=target)
    async_to_sync(tg.send_result)(QA_CHAT_ID, with_text, reply_target=target)
    assert _room_texts(sent) == ["Here is B1."]  # requested reply, exactly once
    error_only = _result(qa, lee, error="tool timeout", target=target)
    async_to_sync(tg.deliver)(QA_CHAT_ID, error_only, reply_target=target)
    async_to_sync(tg.deliver)(QA_CHAT_ID, error_only, reply_target=target)
    assert _room_texts(sent) == ["Here is B1."]
    assert len(_owner_notes(bot, lee)) == 2  # one per failed call, not per rerun
    # A private chat still gets its error.
    dm = _result(qa, lee, error="tool timeout")
    async_to_sync(tg.deliver)(int(LEE_ID), dm)
    assert _room_texts(sent, int(LEE_ID)) == [
        "Sorry, something went wrong: tool timeout"
    ]


@pytest.mark.django_db
def test_user_decision_gets_exactly_one_concise_room_reply(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg)
    qa = _qa_session(lee, bot)
    _call, result, target = _escalation(bot, lee, qa)
    async_to_sync(tg.send_result)(QA_CHAT_ID, result, reply_target=target)
    async_to_sync(tg.send_result)(QA_CHAT_ID, result, reply_target=target)
    for _ in range(5):
        async_to_sync(tg.retry_undelivered_escalations)(force=True)
        async_to_sync(tg.sweep_notices)()
    (reply,) = _room_texts(sent)
    assert "requires super_admin approval" in reply and "nothing has run" in reply
    assert "/start" not in reply and "INTERNAL PREVIEW" not in reply
    notes = _owner_notes(bot, lee)
    assert any("/start" in n for n in notes)  # the backend reason, for the owner
    assert not TelegramNotice.objects.exclude(notice="suppressed").exists()


@pytest.mark.django_db
def test_unhandled_room_message_is_not_answered_with_an_error(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg)
    update = {"update_id": 1, "message": _msg(QA_CHAT_ID, LEE_ID, "@storytime hi")}
    async_to_sync(tg._failed)(update, RuntimeError("db down"))
    assert _room_texts(sent) == []
    assert any("db down" in n for n in _owner_notes(bot, lee))


@pytest.mark.django_db
def test_owner_note_never_lands_in_a_running_turn(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    _capture(tg)
    main = async_to_sync(bot.main_session)(lee)
    StructuredCall.objects.create(
        session=main,
        user=lee,
        kind="chat_reply",
        status=StructuredCallStatus.IN_PROGRESS,
        request="x",
    )
    async_to_sync(tg.keep_internal)({"chat_id": QA_CHAT_ID}, "x", kind="turn error")
    assert _owner_notes(bot, lee) == []
    assert ConversationSession.objects.filter(pk=main.pk).exists()
