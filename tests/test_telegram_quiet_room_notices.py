"""Background failure notices never reach a partner group room.

Replays the three unsolicited messages the Storytime QA room got on
2026-12-09 (a delegated-request refusal and two "still waiting on approval"
follow-ups) against a captured fake Telegram API: nothing is posted to the
room, the notice is settled ``suppressed`` and logged, and sweeper reruns
(including from a fresh plugin, as after a pod restart) never post it.
Requested replies still go out once. Synthetic only: no network.
"""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync

from django_ergo.bots.policy_review import announce_refusal
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import TelegramNotice
from django_ergo.plugins.telegram import ESCALATION_DELIVERY_KEY
from django_ergo.plugins.telegram import TelegramPlugin
from django_ergo.plugins.telegram import quiet_room_notice
from tests.test_telegram_policy_trust_boundary import ADMIN_CHAT_ID
from tests.test_telegram_policy_trust_boundary import GABE_ID
from tests.test_telegram_policy_trust_boundary import LEE_ID
from tests.test_telegram_policy_trust_boundary import QA_CHAT_ID
from tests.test_telegram_policy_trust_boundary import _bot
from tests.test_telegram_policy_trust_boundary import _env
from tests.test_telegram_policy_trust_boundary import _escalation
from tests.test_telegram_policy_trust_boundary import lee  # noqa: F401


def _capture(tg: TelegramPlugin, *, dm_closed: bool = True, fail_room=False):
    sent: list[tuple[str, dict]] = []

    async def fake_call(method, **params):
        sent.append((method, params))
        if method == "sendMessage" and dm_closed and str(params["chat_id"]) == LEE_ID:
            msg = "Telegram HTTP 403: Forbidden: bot can't initiate conversation"
            raise RuntimeError(msg)
        if method == "sendMessage" and fail_room and params["chat_id"] < 0:
            msg = "Telegram HTTP 500"
            raise RuntimeError(msg)
        return {"message_id": 100 + len(sent)}

    tg.api = SimpleNamespace(token="12345:TEST", call=fake_call)
    return sent


def _room_texts(sent, chat_id=QA_CHAT_ID):
    return [
        p["text"] for m, p in sent if m == "sendMessage" and p["chat_id"] == chat_id
    ]


def _qa_session(lee_user, bot):
    return ConversationSession.objects.create(
        user=lee_user,
        bot_name=bot.name,
        metadata={"telegram_room": "qa", "telegram_chat_id": QA_CHAT_ID},
    )


def test_quiet_room_notice_rule():
    assert quiet_room_notice("refusal:abc", {"chat_id": QA_CHAT_ID})
    assert quiet_room_notice("escalation-undelivered:x", {"chat_id": ADMIN_CHAT_ID})
    # Private chats and requested deliveries are not covered.
    assert not quiet_room_notice("refusal:abc", {"chat_id": int(LEE_ID)})
    assert not quiet_room_notice("delegated_reply:x", {"chat_id": QA_CHAT_ID})
    assert not quiet_room_notice("service:x", {"chat_id": QA_CHAT_ID})
    assert not quiet_room_notice("refusal:abc", {"chat_id": True})
    assert not quiet_room_notice("refusal:abc", None)


@pytest.mark.django_db
def test_delegated_refusal_is_kept_out_of_the_room(tmp_path, lee, caplog):  # noqa: F811
    """QA 16:02:34: ``Delegated request: Stopped before running ...``."""
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg)
    env = _env(bot, GABE_ID)
    text = "Delegated request: Stopped before running: access changed."
    with caplog.at_level("WARNING"):
        assert announce_refusal(bot, env, text, key="thread_message:1") is False
    assert _room_texts(sent) == []
    row = TelegramNotice.objects.get()
    assert row.notice == "suppressed"
    assert any("kept internal" in r.getMessage() for r in caplog.records)
    # Announcing again, sweeping, and a fresh plugin (pod restart) post nothing.
    assert announce_refusal(bot, env, text, key="thread_message:1") is False
    assert async_to_sync(tg.sweep_notices)() == 0
    restarted = _bot(tmp_path).plugin("telegram")
    sent2 = _capture(restarted)
    assert async_to_sync(restarted.sweep_notices)() == 0
    assert sent == [] and sent2 == []
    assert TelegramNotice.objects.get().notice == "suppressed"


@pytest.mark.django_db
def test_due_backlog_is_never_flushed_into_the_room(tmp_path, lee):  # noqa: F811
    """A notice recorded before this change (``due``, or ``unconfirmed``) is
    settled by the next sweep without a post or a follow-up."""
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg)
    for key, state in (("refusal:due", "due"), ("refusal:unc", "unconfirmed")):
        TelegramNotice.objects.create(
            notice_key=key,
            bot_name=bot.name,
            kind="refusal",
            text="old refusal",
            notice=state,
            notice_target={"chat_id": QA_CHAT_ID, "room_id": "qa"},
        )
    for _ in range(3):
        assert async_to_sync(tg.sweep_notices)() == 0
    # The unconfirmed one became a follow-up, which is suppressed too.
    async_to_sync(tg.post_runtime_notice)(
        "refusal:unc", {"chat_id": QA_CHAT_ID}, "old refusal"
    )
    assert sent == []
    assert set(TelegramNotice.objects.values_list("notice", flat=True)) == {
        "suppressed"
    }


@pytest.mark.django_db
def test_undelivered_escalation_followup_stays_internal(tmp_path, lee, caplog):  # noqa: F811
    """QA 20:16:52 / 20:42:58: ``Still waiting on super_admin approval ...``."""
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    qa = _qa_session(lee, bot)
    sent = _capture(tg)
    call, result, target = _escalation(bot, lee, qa)
    async_to_sync(tg.send_result)(QA_CHAT_ID, result, reply_target=target)
    # The one reply to the explicit request (it needs a decision) goes out once.
    assert len(_room_texts(sent)) == 1
    sent.clear()
    with caplog.at_level("ERROR"):
        for _ in range(6):
            assert async_to_sync(tg.retry_undelivered_escalations)(force=True) == 0
    assert _room_texts(sent) == []  # only DM attempts, never the room
    assert {str(p["chat_id"]) for m, p in sent if m == "sendMessage"} == {LEE_ID}
    assert sum("still undelivered" in r.getMessage() for r in caplog.records) == 1
    call.refresh_from_db()
    assert call.metadata[ESCALATION_DELIVERY_KEY]["persistent_notice"]
    assert TelegramNotice.objects.get().notice == "suppressed"
    assert async_to_sync(tg.sweep_notices)() == 0
    assert _room_texts(sent) == []


@pytest.mark.django_db
def test_requested_delegated_reply_still_delivered_once(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg)
    target = {"chat_id": QA_CHAT_ID, "room_id": "qa"}
    tg.record_notice("delegated_reply:1", target, "Here is B1.", kind="delegated_reply")
    assert async_to_sync(tg.sweep_notices)() == 1
    assert async_to_sync(tg.sweep_notices)() == 0
    assert _room_texts(sent) == ["Here is B1."]


@pytest.mark.django_db
def test_failing_room_send_does_not_loop(tmp_path, lee):  # noqa: F811
    """A notice whose post fails is retried with bounded backoff and never
    produces another notice."""
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg, fail_room=True)
    target = {"chat_id": QA_CHAT_ID, "room_id": "qa"}
    tg.record_notice("delegated_reply:2", target, "reply", kind="delegated_reply")
    for _ in range(3):
        TelegramNotice.objects.update(notice_retry_at=None)
        async_to_sync(tg.sweep_notices)()
    assert TelegramNotice.objects.count() == 1
    assert {p["text"] for m, p in sent if m == "sendMessage"} == {"reply"}


# -- retiring a stale approval: no resume, no tool, no notice -----------------


@pytest.mark.django_db
def test_retire_stale_approval_runs_nothing_and_sends_nothing(tmp_path, lee):  # noqa: F811
    from django.core.management import call_command

    from django_ergo.bots import approval_retire
    from django_ergo.conversation.models import StructuredCallStatus
    from django_ergo.plugins import telegram as telegram_plugin

    assert approval_retire.ESCALATION_DELIVERY_KEY == (
        telegram_plugin.ESCALATION_DELIVERY_KEY
    )
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    qa = _qa_session(lee, bot)
    sent = _capture(tg)
    call, result, target = _escalation(bot, lee, qa)
    async_to_sync(tg.send_result)(QA_CHAT_ID, result, reply_target=target)
    sent.clear()
    tool_runs = []
    bot.resume = lambda *a, **k: tool_runs.append(a)  # must never be called

    dry = approval_retire.retire_approval(str(call.pk), "B1 delivered", dry_run=True)
    assert dry["result"] == "would_retire"
    call.refresh_from_db()
    assert call.status == StructuredCallStatus.AWAITING_APPROVAL

    out = io.StringIO()
    call_command(
        "ergo_retire_approval",
        str(call.pk),
        "--reason",
        "superseded: B1 delivered as QA msg 63",
        "--by",
        "lee",
        stdout=out,
    )
    assert '"result": "retired"' in out.getvalue()
    call.refresh_from_db()
    assert call.status == StructuredCallStatus.STOPPED
    assert call.error_category == "approval_retired"
    audit = call.metadata["approval_retired"]
    assert audit["by"] == "lee" and "B1" in audit["reason"]
    assert audit["pending_approvals"] == [call.metadata["pending_approvals"][0]["id"]]
    assert call.metadata[ESCALATION_DELIVERY_KEY]["status"] == "retired"
    assert "text" not in call.metadata[ESCALATION_DELIVERY_KEY]

    # Nothing retries, sweeps or announces it afterwards, and nothing ran.
    for _ in range(3):
        assert async_to_sync(tg.retry_undelivered_escalations)(force=True) == 0
        assert async_to_sync(tg.sweep_notices)() == 0
    assert sent == [] and tool_runs == []
    assert not TelegramNotice.objects.exists()
    assert async_to_sync(bot.pending_call)(qa) is None
    # Idempotent.
    again = approval_retire.retire_approval(str(call.pk), "again")
    assert again["result"] == "not_awaiting_approval"


@pytest.mark.django_db
def test_retire_closes_open_tool_uses_and_refuses_unknown(tmp_path, lee):  # noqa: F811
    from django_ergo.bots import approval_retire
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.models import StructuredCallStatus

    bot = _bot(tmp_path)
    qa = _qa_session(lee, bot)
    call = StructuredCall.objects.create(
        session=qa,
        user=lee,
        kind="chat_reply",
        status=StructuredCallStatus.AWAITING_APPROVAL,
        request="x",
        metadata={"pending_approvals": [{"id": "tu_1", "name": "t", "input": {}}]},
    )
    assert approval_retire.retire_approval(str(call.pk), "r")["result"] == "retired"
    results = [
        b
        for m in qa.messages.all()
        for b in m.content_blocks.all()
        if b.block_type == "tool_result"
    ]
    assert [b.tool_result_for for b in results] == ["tu_1"]
    assert approval_retire.retire_approval(
        "00000000-0000-0000-0000-000000000000", "r"
    ) == {"call": "00000000-0000-0000-0000-000000000000", "result": "not_found"}
    svc = StructuredCall.objects.create(
        session=qa,
        user=lee,
        kind="chat_reply",
        status=StructuredCallStatus.AWAITING_APPROVAL,
        request="x",
        metadata={"service_actor": {"kind": "service"}},
    )
    assert approval_retire.retire_approval(str(svc.pk), "r")["result"] == (
        "refused_service_call"
    )
