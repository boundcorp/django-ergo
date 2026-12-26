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
    from django_ergo.plugins.telegram import GROUP_TURN_ERROR_NOTICE

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.replies = "auto"
    sent = _capture(tg, dm_closed=False)
    qa = _qa_session(lee, bot)
    target = _env(bot, GABE_ID)["telegram_reply_target"]
    with_text = _result(
        qa, lee, text="Here is B1.", error="tool timeout", target=target
    )
    async_to_sync(tg.send_result)(QA_CHAT_ID, with_text, reply_target=target)
    async_to_sync(tg.send_result)(QA_CHAT_ID, with_text, reply_target=target)
    assert _room_texts(sent) == ["Here is B1."]  # requested reply, exactly once
    # A foreground requested turn with an error and no text sends a brief, safe
    # notice once (never leaking the raw internal error) while keeping details internal.
    error_only = _result(qa, lee, error="tool timeout", target=target)
    async_to_sync(tg.deliver)(QA_CHAT_ID, error_only, reply_target=target)
    async_to_sync(tg.deliver)(QA_CHAT_ID, error_only, reply_target=target)
    assert _room_texts(sent) == ["Here is B1.", GROUP_TURN_ERROR_NOTICE]
    assert not any("tool timeout" in t for t in _room_texts(sent))
    assert len(_owner_notes(bot, lee)) == 2  # one per failed call, not per rerun
    # A private chat still gets its error.
    dm = _result(qa, lee, error="tool timeout")
    async_to_sync(tg.deliver)(int(LEE_ID), dm)
    assert _room_texts(sent, int(LEE_ID)) == [
        "Sorry, something went wrong: tool timeout"
    ]


@pytest.mark.django_db
def test_super_admin_only_approval_posts_no_room_status(tmp_path, lee):  # noqa: F811
    """P1-3/P1-4: only super_admin can act, so the room gets nothing; the
    undelivered approval is noted for the owner once, across both paths
    (the first send and the persistent follow-up) and every retry."""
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
    assert _room_texts(sent) == []
    (note,) = _owner_notes(bot, lee)
    assert "/start" in note  # the backend reason, for the owner only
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
def test_owner_note_is_written_while_a_turn_runs(tmp_path, lee):  # noqa: F811
    """The note is a passive record, so a running turn no longer drops it;
    its incident key keeps it to one."""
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
    for _ in range(2):
        async_to_sync(tg.keep_internal)(
            {"chat_id": QA_CHAT_ID}, "x", kind="turn error", key="turn-error:1"
        )
    assert len(_owner_notes(bot, lee)) == 1
    assert ConversationSession.objects.filter(pk=main.pk).exists()


@pytest.mark.django_db
def test_owner_note_admitted_mid_tool_pair_stays_out_of_it(
    tmp_path,
    lee,  # noqa: F811
    monkeypatch,
):
    """P1-5: a turn admitted around the note write puts its tool use before
    the note and its result after; the provider history still keeps the pair
    together (the note follows it)."""
    from django_ergo.conversation import messages

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg)
    main = async_to_sync(bot.main_session)(lee)
    write_note = messages.add_note_once

    def turn_admitted_around_the_note(session, text, **fields):
        async_to_sync(messages.add_message)(
            main,
            "assistant",
            [
                {
                    "block_type": "tool_use",
                    "tool_name": "synthetic",
                    "tool_use_id": "call_a",
                    "tool_input": {},
                }
            ],
        )
        note = write_note(session, text, **fields)
        async_to_sync(messages.add_tool_results)(main, [("call_a", "done", False)])
        return note

    monkeypatch.setattr(messages, "add_note_once", turn_admitted_around_the_note)
    async_to_sync(tg.keep_internal)(
        {"chat_id": QA_CHAT_ID}, "background failure", kind="turn error", key="k"
    )
    stored = [
        row.content_blocks.first().block_type
        for row in main.messages.order_by("sequence")
    ]
    assert stored == ["tool_use", "text", "tool_result"]
    to_model = [
        row.content_blocks.first().block_type
        for row in messages.model_rows(main.messages.order_by("sequence"))
    ]
    assert to_model == ["tool_use", "tool_result", "text"]
    assert not sent


# -- review of #468: the probes, turned around --------------------------------


def _lee_approval(bot, lee_user, session, tool_id="tu_lee"):
    """An approval Lee (super_admin) can decide himself, asked in the QA room."""
    tg: TelegramPlugin = bot.plugin("telegram")
    message = _msg(QA_CHAT_ID, LEE_ID, "@storytime do sensitive")
    target = tg.reply_target_for_message(message, room=tg.rooms["qa"])
    call = StructuredCall.objects.create(
        session=session,
        user=lee_user,
        kind="chat_reply",
        status=StructuredCallStatus.AWAITING_APPROVAL,
        request="do sensitive",
        metadata={
            "telegram_actor": tg.actor_envelope_for(message, room=tg.rooms["qa"]),
            "telegram_reply_target": target,
            "pending_approvals": [
                {"id": tool_id, "name": "sensitive_action", "input": {}}
            ],
        },
    )
    approval = SimpleNamespace(
        tool_use_id=tool_id, tool_name="sensitive_action", preview=""
    )
    result = TurnResult(
        session=session,
        call=call,
        reply=SimpleNamespace(text="", attachments=[], suggestions=[]),
        approvals=[approval],
    )
    return call, result, target


def _second_batch(call, result, tool_id="tu_second"):
    result.approvals[0].tool_use_id = tool_id
    call.refresh_from_db()
    call.metadata["pending_approvals"][0]["id"] = tool_id
    call.save(update_fields=["metadata"])


@pytest.mark.django_db
def test_old_uncertain_upload_rows_are_settled_not_posted(tmp_path, lee):  # noqa: F811
    """P1-1: legacy ``uncertain`` upload rows with a queued notice aimed at a
    group room are settled under their operation key by the sweep; the owner
    is noted once per operation."""
    from django_ergo.conversation.models import TelegramMediaDelivery

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg)
    target = {"chat_id": QA_CHAT_ID, "room_id": "qa"}
    for key, notice in (("f" * 32, "due"), ("e" * 32, "unconfirmed")):
        tg._claim_media(None, key, QA_CHAT_ID, "old.mp4", target=target)
        tg._settle_media(None, key, {"state": "uncertain", "reason": "lost"})
        TelegramMediaDelivery.objects.filter(operation_key=key).update(notice=notice)
    for _ in range(3):
        assert async_to_sync(tg.sweep_notices)() == 0
    assert sent == []
    assert set(TelegramMediaDelivery.objects.values_list("notice", flat=True)) == {
        "suppressed"
    }
    assert set(TelegramMediaDelivery.objects.values_list("state", flat=True)) == {
        "uncertain"
    }
    assert len(_owner_notes(bot, lee)) == 2


@pytest.mark.django_db
def test_background_wake_approval_posts_nothing_to_the_room(tmp_path, lee):  # noqa: F811
    """P1-3: a scheduled wake's approval goes to the approver, never the room,
    even when the requester could decide it."""
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg, dm_closed=False)
    qa = _qa_session(lee, bot)
    for make in (_escalation, _lee_approval):
        call, result, _target = make(bot, lee, qa)
        wake = ThreadMessage.objects.create(
            recipient_session=qa,
            text="scheduled maintenance",
            metadata={"schedule": "synthetic"},
        )
        call.metadata["thread_message"] = str(wake.pk)
        call.save(update_fields=["metadata"])
        async_to_sync(tg.after_turn)(qa, wake.text, result)
        async_to_sync(tg.after_turn)(qa, wake.text, result)
    assert _room_texts(sent) == []
    prompts = _room_texts(sent, int(LEE_ID))
    assert len(prompts) == 2
    assert all("Approve sensitive_action?" in t for t in prompts)


@pytest.mark.django_db
def test_requested_room_prompt_is_once_per_call_not_per_batch(tmp_path, lee):  # noqa: F811
    """P1-3: the requester's own decision gets one room prompt per call; a
    later batch on the same call goes to the approver only."""
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg, dm_closed=False)
    qa = _qa_session(lee, bot)
    call, result, target = _lee_approval(bot, lee, qa)
    async_to_sync(tg.send_result)(QA_CHAT_ID, result, reply_target=target)
    async_to_sync(tg.send_result)(QA_CHAT_ID, result, reply_target=target)
    (prompt,) = _room_texts(sent)
    assert "Approve sensitive_action?" in prompt
    _second_batch(call, result)
    async_to_sync(tg.send_result)(QA_CHAT_ID, result, reply_target=target)
    assert len(_room_texts(sent)) == 1
    assert len(_room_texts(sent, int(LEE_ID))) == 1  # the approver's prompt


@pytest.mark.django_db
def test_restricted_batches_post_nothing_to_the_room(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg)
    qa = _qa_session(lee, bot)
    call, result, target = _escalation(bot, lee, qa)
    async_to_sync(tg.send_result)(QA_CHAT_ID, result, reply_target=target)
    _second_batch(call, result)
    async_to_sync(tg.send_result)(QA_CHAT_ID, result, reply_target=target)
    assert _room_texts(sent) == []
    assert len(_owner_notes(bot, lee)) == 1  # per call, not per batch


@pytest.mark.django_db
def test_failed_worker_with_a_successful_reporting_turn_stays_internal(
    tmp_path,
    lee,  # noqa: F811
):
    """P1-2: gated on the worker's own status, not the reporting turn's error;
    a completed worker's report is still delivered once."""
    from django_ergo.conversation.models import Worker

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg)
    qa = _qa_session(lee, bot)
    target = _env(bot, GABE_ID)["telegram_reply_target"]
    worker = Worker.objects.create(
        session=qa, bot_name=bot.name, title="render", function="x", status="failed"
    )
    event = ThreadMessage.objects.create(
        recipient_session=qa,
        text="Worker failed: timeout",
        metadata={"worker_finished": True, "worker": str(worker.pk)},
    )
    result = _result(
        qa,
        lee,
        text="The background worker timed out.",
        target=target,
        thread_message=str(event.pk),
    )
    for _ in range(2):
        async_to_sync(tg.after_turn)(qa, event.text, result)
    assert _room_texts(sent) == []
    (note,) = _owner_notes(bot, lee)
    assert "timed out" in note

    worker.status = "completed"
    worker.save(update_fields=["status"])
    tg.replies = "auto"
    done = _result(
        qa,
        lee,
        text="The cut is ready.",
        target=target,
        thread_message=str(event.pk),
    )
    for _ in range(2):
        async_to_sync(tg.after_turn)(qa, event.text, done)
    assert _room_texts(sent) == ["The cut is ready."]


@pytest.mark.django_db
def test_failed_handoff_notice_is_kept_from_groups_but_told_in_private(
    tmp_path,
    lee,  # noqa: F811
):
    """P1-2: a "(no reply: ...)" delegated reply, including a row queued
    before this rule, never reaches a group room; a private chat still gets it."""
    from django_ergo.bots import messaging

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg, dm_closed=False)
    qa = _qa_session(lee, bot)
    marked = ThreadMessage.objects.create(
        recipient_session=qa,
        text="x",
        reply_text="(no reply: the model timed out)",
        metadata={messaging.HANDOFF_FAILED_KEY: True},
    )
    legacy = ThreadMessage.objects.create(
        recipient_session=qa, text="x", reply_text="(no reply: timeout)"
    )
    text = "ads:\n\n(no reply: timeout)"
    for message in (marked, legacy):
        tg.record_notice(
            f"delegated_reply:{message.pk}",
            {"chat_id": QA_CHAT_ID, "room_id": "qa"},
            text,
            kind="delegated_reply",
        )
    dm = ThreadMessage.objects.create(
        recipient_session=qa, text="x", reply_text="(no reply: timeout)"
    )
    tg.record_notice(
        f"delegated_reply:{dm.pk}",
        {"chat_id": int(LEE_ID)},
        text,
        kind="delegated_reply",
    )
    for _ in range(2):
        async_to_sync(tg.sweep_notices)()
    assert _room_texts(sent) == []
    assert _room_texts(sent, int(LEE_ID)) == [text]
    assert len(_owner_notes(bot, lee)) == 2


@pytest.mark.django_db
def test_replayed_recovery_and_intake_note_once(tmp_path, lee, monkeypatch):  # noqa: F811
    """P1-4: a lost terminal write and a replay of the same job note once."""
    from unittest.mock import AsyncMock

    from django.db.models.query import QuerySet

    from django_ergo.conversation.models import BotJob
    from django_ergo.plugins.telegram import JOB_TARGET

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg)
    qa = _qa_session(lee, bot)
    update = {"update_id": 654, "message": _msg(QA_CHAT_ID, LEE_ID, "@storytime hi")}
    job = BotJob.objects.create(
        bot_name=bot.name,
        name="review",
        target=JOB_TARGET,
        status="in_progress",
        args={"update": update, "session_id": str(qa.pk)},
    )
    real_aupdate = QuerySet.aupdate

    async def lose_settlement(qs, **fields):
        if qs.model is BotJob and fields.get("status") == "failed":
            msg = "transient settlement loss"
            raise RuntimeError(msg)
        return await real_aupdate(qs, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(QuerySet, "aupdate", lose_settlement)
        with pytest.raises(RuntimeError, match="transient settlement loss"):
            async_to_sync(tg._recover_interrupted)(job)
    async_to_sync(tg._recover_interrupted)(job)
    intake = BotJob.objects.create(
        bot_name=bot.name,
        name="intake",
        target=JOB_TARGET,
        status="pending",
        args={"update": {**update, "update_id": 655}},
    )
    monkeypatch.setattr(
        tg, "dispatch", AsyncMock(side_effect=RuntimeError("intake failed"))
    )
    monkeypatch.setattr(tg, "_reset_connections", AsyncMock())
    with monkeypatch.context() as patch:
        patch.setattr(QuerySet, "aupdate", lose_settlement)
        async_to_sync(tg.process)(intake)
    async_to_sync(tg.process)(intake)
    assert _room_texts(sent) == []
    notes = _owner_notes(bot, lee)
    assert sum("interrupted turn" in n for n in notes) == 1
    assert sum("intake failure" in n for n in notes) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("chat_id", [int(LEE_ID), QA_CHAT_ID])
def test_queued_notice_for_a_stopped_call_is_settled_not_posted(
    tmp_path,
    lee,  # noqa: F811
    chat_id,
):
    """P2-1: re-checked at dispatch, a stopped call is never announced, in a
    private chat or a group, and the owner gets no note about it either."""
    from datetime import timedelta

    from django.utils import timezone

    from django_ergo.plugins.telegram import ESCALATION_DELIVERY_KEY

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg, dm_closed=False)
    qa = _qa_session(lee, bot)
    call = StructuredCall.objects.create(
        session=qa,
        user=lee,
        kind="chat_reply",
        request="synthetic stopped call",
        status=StructuredCallStatus.STOPPED,
        metadata={
            ESCALATION_DELIVERY_KEY: {
                "status": "retired",
                "persistent_notice": "due",
                "next_attempt_at": (timezone.now() + timedelta(days=1)).isoformat(),
            }
        },
    )
    key = f"escalation-undelivered:{call.pk}"
    tg.record_notice(key, {"chat_id": chat_id}, "still waiting", kind="escalation")
    assert async_to_sync(tg.retry_undelivered_escalations)(force=True) == 0
    assert async_to_sync(tg.sweep_notices)() == 0
    assert sent == []
    assert TelegramNotice.objects.get(notice_key=key).notice == "suppressed"
    assert _owner_notes(bot, lee) == []


@pytest.mark.django_db
def test_retire_approval_settles_the_queued_notice(tmp_path, lee):  # noqa: F811
    """P2-1: ``ergo_retire_approval`` settles a queued notice and the retry
    marker, so nothing announces the retired call."""
    from django_ergo.bots.approval_retire import retire_approval
    from django_ergo.plugins.telegram import ESCALATION_DELIVERY_KEY

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    sent = _capture(tg)
    qa = _qa_session(lee, bot)
    call, result, target = _escalation(bot, lee, qa)
    async_to_sync(tg.send_result)(QA_CHAT_ID, result, reply_target=target)
    call.refresh_from_db()
    record = call.metadata[ESCALATION_DELIVERY_KEY]
    record.update(persistent_notice="due", next_attempt_at="2026-12-10T06:45:00Z")
    call.save(update_fields=["metadata"])
    key = f"escalation-undelivered:{call.pk}"
    tg.record_notice(key, {"chat_id": int(LEE_ID)}, "still waiting", kind="escalation")
    sent.clear()

    report = retire_approval(str(call.pk), "met another way")
    assert (report["result"], report["settled_notices"]) == ("retired", 1)
    call.refresh_from_db()
    record = call.metadata[ESCALATION_DELIVERY_KEY]
    assert record["status"] == "retired"
    assert record["persistent_notice"] == "settled"
    assert "next_attempt_at" not in record
    assert TelegramNotice.objects.get(notice_key=key).notice == "suppressed"
    assert async_to_sync(tg.sweep_notices)() == 0
    assert sent == []
    # Already stopped: retiring again settles only what is still queued.
    again = retire_approval(str(call.pk), "again")
    assert (again["result"], again["settled_notices"]) == ("not_awaiting_approval", 0)


@pytest.mark.django_db
def test_foreground_group_turn_error_under_tool_replies_sends_safe_notice_once(
    tmp_path,
    lee,  # noqa: F811
):
    """Bug 3b: under replies=tool too, a foreground user-triggered turn that
    errors before calling ergo_telegram_message posts a brief non-leaky notice
    once; a turn that already sent a tool reply does not double-post."""
    from django_ergo.conversation.structured import current_call
    from django_ergo.plugins.telegram import GROUP_TURN_ERROR_NOTICE

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.replies = "tool"
    sent = _capture(tg, dm_closed=False)
    qa = _qa_session(lee, bot)
    target = _env(bot, GABE_ID)["telegram_reply_target"]

    # (a) Crashed before calling ergo_telegram_message -> safe notice once.
    failed = _result(qa, lee, error="SpendDenied: secret token detail", target=target)
    async_to_sync(tg.deliver)(QA_CHAT_ID, failed, reply_target=target)
    async_to_sync(tg.deliver)(QA_CHAT_ID, failed, reply_target=target)
    assert _room_texts(sent) == [GROUP_TURN_ERROR_NOTICE]
    assert not any("SpendDenied" in t for t in _room_texts(sent))
    assert len(_owner_notes(bot, lee)) == 1

    # (b) Already sent via ergo_telegram_message during the turn -> no second message.
    already = _result(qa, lee, error="late tool crash", target=target)
    tok = current_call.set(already.call)
    try:
        tg.sent_note(qa, target, {"message_id": 999}, "text")
    finally:
        current_call.reset(tok)
    async_to_sync(tg.deliver)(QA_CHAT_ID, already, reply_target=target)
    assert _room_texts(sent) == [GROUP_TURN_ERROR_NOTICE]
    assert len(_owner_notes(bot, lee)) == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("exc_factory", "secret_text"),
    [
        (
            lambda: __import__(
                "django_ergo.bots.pools", fromlist=["PoolRefusal"]
            ).PoolRefusal("exhausted", "secret pool quota detail"),
            "secret pool quota detail",
        ),
        (
            lambda: __import__(
                "django_ergo.conversation.inference_policy", fromlist=["PolicyError"]
            ).PolicyError("secret private policy detail"),
            "secret private policy detail",
        ),
        (
            lambda: __import__(
                "django_ergo.conversation.spend_guard", fromlist=["SpendDenied"]
            ).SpendDenied("secret spend balance detail"),
            "secret spend balance detail",
        ),
    ],
)
def test_pre_turn_group_message_failure_sends_safe_notice_once_via_room_gate(
    tmp_path,
    lee,  # noqa: F811
    monkeypatch,
    exc_factory,
    secret_text,
):
    """P1-4: foreground group messages failing inside Bot._ask before
    run_structured_call deliver GROUP_TURN_ERROR_NOTICE once through the room
    reply gate while keeping raw details internal."""
    from django_ergo.bots.room_replies import room_request
    from django_ergo.bots.room_replies import slot_state
    from django_ergo.conversation.models import BotJob
    from django_ergo.plugins.telegram import GROUP_TURN_ERROR_NOTICE

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg._username = "storytime"
    sent = _capture(tg, dm_closed=False)
    _qa_session(lee, bot)
    message = _msg(QA_CHAT_ID, GABE_ID, "@storytime check budget")
    update = {"update_id": 701, "message": message}
    job = async_to_sync(tg.accept)(update)

    def fail_pre_turn(session):
        raise exc_factory()

    monkeypatch.setattr(bot, "route", fail_pre_turn)
    async_to_sync(tg.process)(job)
    job.refresh_from_db()
    assert job.status == "failed"
    assert _room_texts(sent) == [GROUP_TURN_ERROR_NOTICE]
    assert not any(secret_text in text for text in _room_texts(sent))
    notes = _owner_notes(bot, lee)
    assert len(notes) == 1
    assert secret_text in notes[0]

    # Room reply slot is settled "sent": replay cannot double-post.
    request = room_request(_env(bot, GABE_ID))
    assert slot_state(request) == ("sent", 1)
    BotJob.objects.filter(pk=job.pk).update(status="pending")
    async_to_sync(tg.process)(job)
    assert _room_texts(sent) == [GROUP_TURN_ERROR_NOTICE]


@pytest.mark.django_db
def test_pre_turn_group_callback_failure_sends_safe_notice_once(
    tmp_path,
    lee,  # noqa: F811
    monkeypatch,
):
    """P1-4: foreground group callbacks failing in Bot.resume before
    run_structured_call also deliver GROUP_TURN_ERROR_NOTICE once."""
    from django_ergo.bots.pools import EXHAUSTED
    from django_ergo.bots.pools import PoolRefusal
    from django_ergo.plugins.telegram import GROUP_TURN_ERROR_NOTICE
    from django_ergo.plugins.telegram import approvals_stamp

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg._username = "storytime"
    sent = _capture(tg, dm_closed=False)
    qa = _qa_session(lee, bot)
    call, _result, _target = _lee_approval(bot, lee, qa)
    stamp = approvals_stamp(["tu_lee"])
    callback = {
        "update_id": 702,
        "callback_query": {
            "id": "cb_702",
            "from": {"id": int(LEE_ID), "is_bot": False, "first_name": "Lee"},
            "data": f"ok:{call.pk}:{stamp}",
            "message": _msg(QA_CHAT_ID, LEE_ID, "Approve?"),
        },
    }
    job = async_to_sync(tg.accept)(callback)
    monkeypatch.setattr(
        bot,
        "route",
        lambda _s: (_ for _ in ()).throw(PoolRefusal(EXHAUSTED, "pool out")),
    )
    async_to_sync(tg.process)(job)
    job.refresh_from_db()
    assert job.status == "failed"
    assert _room_texts(sent) == [GROUP_TURN_ERROR_NOTICE]
    assert not any("pool out" in text for text in _room_texts(sent))
    assert any("pool out" in note for note in _owner_notes(bot, lee))


@pytest.mark.django_db
def test_pre_turn_suppression_preserves_unwanted_background_service_and_taken_slot(
    tmp_path,
    lee,  # noqa: F811
    monkeypatch,
):
    """P1-4: unwanted/unauthorized updates, background thread_message/service_actor
    callbacks, and updates whose room slot is already taken stay silent in room."""
    from django_ergo.bots.pools import EXHAUSTED
    from django_ergo.bots.pools import PoolRefusal
    from django_ergo.bots.room_replies import claim_room_reply
    from django_ergo.bots.room_replies import room_request
    from django_ergo.bots.room_replies import settle_room_reply
    from django_ergo.plugins.telegram import approvals_stamp

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg._username = "storytime"
    sent = _capture(tg, dm_closed=False)
    qa = _qa_session(lee, bot)
    monkeypatch.setattr(
        bot,
        "route",
        lambda _s: (_ for _ in ()).throw(PoolRefusal(EXHAUSTED, "pool out")),
    )

    # 1. Unwanted (untagged) and unauthorized sender updates stay silent.
    unwanted = {
        "update_id": 703,
        "message": _msg(QA_CHAT_ID, GABE_ID, "just chatting"),
    }
    unauthorized = {
        "update_id": 704,
        "message": _msg(QA_CHAT_ID, "999999999", "@storytime hi"),
    }
    for upd in (unwanted, unauthorized):
        job = async_to_sync(tg.accept)(upd)
        async_to_sync(tg.process)(job)
    assert _room_texts(sent) == []

    # 2. Background thread_message and service_actor callbacks stay silent in room.
    for idx, extra_meta in enumerate(
        (
            {"thread_message": "00000000-0000-0000-0000-000000000001"},
            {"service_actor": {"channel": "service", "name": "svc"}},
        ),
        start=705,
    ):
        call, _result, _target = _lee_approval(bot, lee, qa, tool_id=f"tu_{idx}")
        call.metadata = {**call.metadata, **extra_meta}
        call.save(update_fields=["metadata"])
        stamp = approvals_stamp([f"tu_{idx}"])
        cb = {
            "update_id": idx,
            "callback_query": {
                "id": f"cb_{idx}",
                "from": {"id": int(LEE_ID), "is_bot": False, "first_name": "Lee"},
                "data": f"ok:{call.pk}:{stamp}",
                "message": _msg(QA_CHAT_ID, LEE_ID, "Approve?"),
            },
        }
        job = async_to_sync(tg.accept)(cb)
        async_to_sync(tg.process)(job)
    assert _room_texts(sent) == []

    # 3. Room reply slot already claimed/sent -> never double-post on pre-turn failure.
    taken_msg = _msg(QA_CHAT_ID, GABE_ID, "@storytime already replied")
    taken_msg["message_id"] = 77
    env = {
        "telegram_actor": tg.actor_envelope_for(taken_msg, room=tg.rooms["qa"]),
        "telegram_reply_target": tg.reply_target_for_message(
            taken_msg, room=tg.rooms["qa"]
        ),
    }
    req = room_request(env)
    attempt = claim_room_reply(req)
    settle_room_reply(req, attempt, "sent")
    job = async_to_sync(tg.accept)({"update_id": 707, "message": taken_msg})
    async_to_sync(tg.process)(job)
    assert _room_texts(sent) == []
    assert any("pool out" in note for note in _owner_notes(bot, lee))
