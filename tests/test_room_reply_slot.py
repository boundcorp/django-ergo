"""The room reply slot (``bots.room_replies``): review of #472.

One authenticated tagged request in a Telegram group room gets exactly one
text reply there, whatever path produces it. The slot is claimed, then the
message is sent, then the slot is settled: a send Telegram definitively
refused releases it (the next viable reply posts), a send with no answer
stays uncertain (never resent). Handed-off work answers in its thread unless
it is the request's one reply; an answer arriving while the origin turn runs
is deferred, not dropped. One regression test per review finding (P1-1 to
P1-9, P2-1, P2-2). Synthetic only: Telegram's API is faked.
"""

from __future__ import annotations

import urllib.error
from datetime import timedelta

import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone

from django_ergo.bots import messaging
from django_ergo.bots.room_replies import HANDOFF_REFUSAL
from django_ergo.bots.room_replies import ROOM_REPLY_REFUSAL
from django_ergo.bots.runtime import TurnResult
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.attachments import save_session_file
from django_ergo.conversation.chat_reply import ChatReply
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import TelegramNotice
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import ThreadMessageStatus
from django_ergo.conversation.models import Worker
from django_ergo.conversation.tool_dispatch import ToolError
from django_ergo.plugins.telegram import DELIVERIES_KEY
from django_ergo.plugins.telegram import TelegramRejectedError
from tests.test_crossbot_delegation_provenance import _answer
from tests.test_crossbot_delegation_provenance import _run
from tests.test_crossbot_delegation_provenance import _send
from tests.test_crossbot_delegation_provenance import world  # noqa: F401
from tests.test_room_single_reply import _call
from tests.test_room_single_reply import _deliver
from tests.test_room_single_reply import _finish
from tests.test_room_single_reply import _forward
from tests.test_room_single_reply import _slot_events
from tests.test_room_single_reply import _texts
from tests.test_room_single_reply import _thread
from tests.test_room_single_reply import _tools
from tests.test_room_single_reply import _turn
from tests.test_room_single_reply import qa  # noqa: F401
from tests.test_telegram_policy_trust_boundary import ADMIN_CHAT_ID
from tests.test_telegram_policy_trust_boundary import LEE_ID
from tests.test_telegram_policy_trust_boundary import QA_CHAT_ID
from tests.test_telegram_policy_trust_boundary import _msg
from tests.test_telegram_revocation_and_upload_ledger import FakeTelegram

SLOT = f"room_reply:{QA_CHAT_ID}:10"


class FlakyTelegram(FakeTelegram):
    """``FakeTelegram`` whose next sendMessage calls raise queued errors (a
    refused one posts nothing; a timed-out one did arrive)."""

    def __init__(self):
        super().__init__()
        self.failures: list[BaseException] = []

    async def call(self, method, **params):
        if method == "sendMessage" and self.failures:
            error = self.failures.pop(0)
            if isinstance(error, TimeoutError):
                self.messages.append(params)  # it arrived; the answer was lost
            raise error
        return await super().call(method, **params)


def _rejected(code: int = 400) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://api", code, "Bad Request", {}, None)


@pytest.fixture
def flaky(qa):  # noqa: F811
    bot, tg, room, env = qa
    tg.api = FlakyTelegram()
    return bot, tg, room, env


def _send_text(bot, session, env, text, **extra):
    return _tools(bot, session, env).execute_tool(
        "ergo_telegram_message", {"text": text, **extra}
    )


# -- P1-1: a definitively failed send does not consume the reply --------------


@pytest.mark.django_db
def test_p1_1_rejected_tool_text_releases_the_slot_for_the_final_reply(flaky):
    bot, tg, room, env = flaky
    tg.replies = "auto"
    origin = _call(room, env)
    tg.api.failures.append(TelegramRejectedError("Bad Request: can't parse"))
    with _turn(origin), pytest.raises(TelegramRejectedError):
        _send_text(bot, room, env, "On it.")
    _finish(origin)
    _deliver(tg, origin, "Here is the answer.", env["telegram_reply_target"])

    assert _texts(tg) == ["Here is the answer."]
    assert _slot_events(SLOT) == {"attempt:1", "released:1", "attempt:2", "sent:2"}


@pytest.mark.django_db
def test_p1_1_rejected_final_reply_can_be_delivered_again(flaky):
    bot, tg, room, env = flaky
    tg.replies = "auto"
    origin = _call(room, env, status=StructuredCallStatus.COMPLETED)
    tg.api.failures.append(_rejected(400))
    with pytest.raises(urllib.error.HTTPError):
        _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])
    origin.refresh_from_db()
    assert origin.metadata[DELIVERIES_KEY]["reply"]["state"] == "rejected"

    _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])
    _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])
    assert _texts(tg) == ["Done: B1 crest fixed."]
    origin.refresh_from_db()
    assert origin.metadata[DELIVERIES_KEY]["reply"]["state"] == "sent"


@pytest.mark.django_db
def test_p1_1_timed_out_send_stays_uncertain_and_is_never_resent(flaky):
    bot, tg, room, env = flaky
    tg.replies = "auto"
    origin = _call(room, env)
    tg.api.failures.append(TimeoutError("read timed out"))
    with _turn(origin):
        with pytest.raises(TimeoutError):  # not reported as sent
            _send_text(bot, room, env, "On it.")
        with pytest.raises(ToolError):
            _send_text(bot, room, env, "On it (again).")
    _finish(origin)
    _deliver(tg, origin, "Here is the answer.", env["telegram_reply_target"])

    assert _texts(tg) == ["On it."]  # the one that may have arrived, once
    assert _slot_events(SLOT) == {"attempt:1"}  # held: uncertain


@pytest.mark.django_db
def test_p1_1_failed_handoff_does_not_take_the_reply(qa):  # noqa: F811
    bot, tg, room, env = qa
    _call(room, env, status=StructuredCallStatus.COMPLETED)  # posted nothing
    failed = _forward(room, _thread(bot, room, "B1"), env)
    good = _forward(room, _thread(bot, room, "B2"), env)
    # The B1 handoff's turn ended without a reply: a background failure.
    session = failed.recipient_session
    call = _call(
        session,
        env,
        status=StructuredCallStatus.FAILED,
        thread_message=str(failed.pk),
    )
    call.error = "model overloaded"
    call.save(update_fields=["error"])
    messaging.finish_turn(bot, session, TurnResult(session=session, call=call))
    assert _texts(tg) == []  # kept internal
    assert _slot_events(SLOT) == set()  # and it did not claim the reply

    _answer(bot, good, "B2 paused.")
    texts = _texts(tg)
    assert len(texts) == 1
    assert "B2 paused." in texts[0]


@pytest.mark.django_db
def test_p1_1_claim_and_outbox_row_commit_together(qa, monkeypatch):  # noqa: F811
    bot, tg, room, env = qa
    _call(room, env, status=StructuredCallStatus.COMPLETED)
    first = _forward(room, _thread(bot, room, "B1"), env)

    def lost(*_args, **_kwargs):
        raise RuntimeError

    with monkeypatch.context() as patch:
        patch.setattr(tg, "record_notice", lost)
        _answer(bot, first, "B1 re-cut started.")  # recording it failed
    assert _texts(tg) == []
    assert _slot_events(SLOT) == set()  # no claim without its outbox row

    second = _forward(room, _thread(bot, room, "B2"), env)
    _answer(bot, second, "B2 paused.")
    assert len(_texts(tg)) == 1


# -- P1-2: a reply returning into the room session goes through the slot -----


@pytest.mark.django_db
def test_p1_2_return_turn_into_the_room_session_is_not_a_second_reply(qa):  # noqa: F811
    bot, tg, room, env = qa
    origin = _call(room, env)
    b1 = _thread(bot, room, "B1")
    ask = ThreadMessage.objects.create(
        sender_session=room,
        recipient_session=b1,
        text="what is B1's status?",
        status=ThreadMessageStatus.ANSWERED,
        metadata={**env, "reply_mode": "response"},
    )
    with _turn(origin):
        _send_text(bot, room, env, "Asked B1; one moment.")
    _finish(origin)
    back = ThreadMessage.objects.create(
        sender_session=b1,
        recipient_session=room,
        in_reply_to=ask,
        text="B1 is at v6.",
        status=ThreadMessageStatus.DELIVERED,
        metadata=dict(env),
    )
    turn = _call(
        room, env, status=StructuredCallStatus.COMPLETED, thread_message=str(back.pk)
    )
    for _ in range(2):
        async_to_sync(tg.after_turn)(
            room,
            back.text,
            TurnResult(session=room, call=turn, reply=ChatReply(text="B1 is at v6.")),
        )
    assert _texts(tg) == ["Asked B1; one moment."]


# -- P1-3: a fast forward's answer is deferred, not dropped -------------------


@pytest.mark.django_db
def test_p1_3_answer_deferred_while_origin_runs_posts_when_it_ends_quietly(qa):  # noqa: F811
    bot, tg, room, env = qa
    origin = _call(room, env)
    first = _forward(room, _thread(bot, room, "B1"), env, new_work_signature="sig")
    second = _forward(room, _thread(bot, room, "B2"), env)
    _answer(bot, first, "B1 re-cut started.")
    _answer(bot, second, "B2 paused.")
    assert _texts(tg) == []  # the origin turn still runs

    _finish(origin)
    _deliver(tg, origin, "", env["telegram_reply_target"])  # no room text
    texts = _texts(tg)
    assert len(texts) == 1
    assert "B1 re-cut started." in texts[0]  # the earliest
    # Replays and the sweep post nothing more.
    _deliver(tg, origin, "", env["telegram_reply_target"])
    async_to_sync(tg.sweep_notices)()
    assert len(tg.api.messages) == 1


@pytest.mark.django_db
def test_p1_3_an_origin_upload_is_not_room_text(qa):  # noqa: F811
    """The legacy ledger fallback counts the origin's room text, not files."""
    bot, tg, room, env = qa
    origin = _call(room, env)
    clip = save_session_file(room, "a1.mp4", b"video", media_type="video/mp4")
    with _turn(origin):
        _tools(bot, room, env).execute_tool(
            "ergo_telegram_file", {"attachment_id": str(clip.id)}
        )
    _finish(origin)
    _deliver(tg, origin, "", env["telegram_reply_target"])
    forward = _forward(room, _thread(bot, room, "B1"), env)
    _answer(bot, forward, "B1 re-cut started.")

    assert [u["filename"] for u in tg.api.uploads] == ["a1.mp4"]
    texts = _texts(tg)
    assert len(texts) == 1
    assert "B1 re-cut started." in texts[0]


# -- P1-4: one claimed reply is one Telegram message --------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["tool", "final"])
def test_p1_4_a_long_room_reply_is_one_bounded_message(qa, path):  # noqa: F811
    bot, tg, room, env = qa
    tg.replies = "auto"
    origin = _call(room, env)
    long = "x" * 4097
    if path == "tool":
        with _turn(origin):
            _send_text(bot, room, env, long)
    _finish(origin)
    _deliver(tg, origin, long, env["telegram_reply_target"])

    [message] = tg.api.messages
    assert len(message["text"]) <= 4096
    assert message["text"].endswith("(full reply in the thread)")


# -- P1-5: the sweep never repeats or drains a handoff answer into the room ---


@pytest.mark.django_db
def test_p1_5_ads_answer_with_a_lost_ack_is_not_posted_again(world):  # noqa: F811
    registry, storytime, ads, _devbox, tg = world
    message, _env, _room = _send(storytime, ads)
    assert _run(message, registry, ads).await_count == 1
    _answer(ads, message)
    assert len(tg.api.messages) == 1
    assert tg.api.messages[0]["chat_id"] == ADMIN_CHAT_ID
    # Posted, but the process died before recording it: a stale claim.
    TelegramNotice.objects.filter(kind="delegated_reply").update(
        notice="sending", notice_at=timezone.now() - timedelta(days=1)
    )
    async_to_sync(tg.sweep_notices)()
    async_to_sync(tg.sweep_notices)()
    assert len(tg.api.messages) == 1


@pytest.mark.django_db
def test_p1_5_sweep_rechecks_a_queued_same_bot_answer(qa):  # noqa: F811
    bot, tg, room, env = qa
    origin = _call(room, env)
    with _turn(origin):
        _send_text(bot, room, env, "Queued the B1 re-cut.")
    _finish(origin)
    forward = _forward(room, _thread(bot, room, "B1"), env)
    forward.status = ThreadMessageStatus.ANSWERED
    forward.reply_text = "B1 re-cut started."
    forward.save()
    # An outbox row queued without the slot (before this rule, or a lost race).
    tg.record_notice(
        f"delegated_reply:{forward.pk}",
        env["telegram_reply_target"],
        "B1: B1 re-cut started.",
        kind="delegated_reply",
    )
    async_to_sync(tg.sweep_notices)()

    assert _texts(tg) == ["Queued the B1 re-cut."]
    assert TelegramNotice.objects.get(kind="delegated_reply").notice == "suppressed"


# -- P1-6: the completion after a same-room decision gets its reply -----------


@pytest.mark.django_db
@pytest.mark.parametrize("replies", ["auto", "tool"])
def test_p1_6_completion_after_a_decision_gets_one_reply(qa, replies):  # noqa: F811
    bot, tg, room, env = qa
    tg.replies = replies
    origin = _call(room, env)
    with _turn(origin):
        _send_text(bot, room, env, "Checking; this needs approval.")
    # Lee approved in the room; the call resumed and finished.
    origin.metadata = {
        **origin.metadata,
        "authenticated_approval_decisions": [
            {"id": "telegram:5f1c", "call_id": str(origin.pk)}
        ],
    }
    origin.save(update_fields=["metadata"])
    _finish(origin)
    _deliver(tg, origin, "Approved and done: B2 paused.", env["telegram_reply_target"])
    _deliver(tg, origin, "Approved and done: B2 paused.", env["telegram_reply_target"])

    assert _texts(tg) == [
        "Checking; this needs approval.",
        "Approved and done: B2 paused.",
    ]


# -- P1-7: a refused text is not offered again in that turn -------------------


@pytest.mark.django_db
def test_p1_7_refused_call_is_no_longer_offered_the_text_tool(qa):  # noqa: F811
    bot, tg, room, env = qa
    origin = _call(room, env)
    other = _call(room, env)
    ctx = ToolContext(bot=bot, session=room, user=room.user, turn=dict(env))
    [toolkit] = tg.toolkits(ctx)

    def offered(call) -> bool:
        with _turn(call):
            names = {s["name"] for s in toolkit.get_tools_schema(object())}
        return "ergo_telegram_message" in names

    with _turn(origin):
        toolkit.execute_tool("ergo_telegram_message", {"text": "Queued both."})
        assert offered(origin)
        with pytest.raises(ToolError) as refused:
            toolkit.execute_tool("ergo_telegram_message", {"text": "Also this."})
    assert str(refused.value) == ROOM_REPLY_REFUSAL
    assert not offered(origin)  # the loop's next step has no text tool
    assert offered(other)
    assert _texts(tg) == ["Queued both."]


# -- P1-8: a legacy room alias keeps the request's identity -------------------


@pytest.mark.django_db
def test_p1_8_request_through_a_legacy_alias_gets_one_reply(qa):  # noqa: F811
    bot, tg, room, _env = qa
    active = -1009999999999
    tg._remember_chat_alias("qa", str(QA_CHAT_ID), str(active))
    message = _msg(QA_CHAT_ID, LEE_ID)
    env = {
        "telegram_actor": tg.actor_envelope_for(message, room=tg.rooms["qa"]),
        "telegram_reply_target": tg.reply_target_for_message(
            message, room=tg.rooms["qa"]
        ),
    }
    assert env["telegram_actor"]["chat_id"] == active
    origin = _call(room, env)
    with _turn(origin):
        _send_text(bot, room, env, "On it.")
        with pytest.raises(ToolError):
            _send_text(bot, room, env, "And more.")
    assert _texts(tg) == ["On it."]
    assert tg.api.messages[0]["chat_id"] == active
    assert _slot_events(SLOT) == {"attempt:1", "sent:1"}  # source chat + message


# -- P1-9: a rooms-only bot still posts a final-only reply --------------------


@pytest.mark.django_db
def test_p1_9_rooms_only_tool_mode_final_reply_posts_once(qa):  # noqa: F811
    _bot, tg, room, env = qa
    tg.policy = None  # rooms only (#468)
    assert tg.replies == "tool"
    origin = _call(room, env, status=StructuredCallStatus.COMPLETED)
    _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])
    _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])
    assert _texts(tg) == ["Done: B1 crest fixed."]


# -- P2-1 / P2-2: forwarded threads' workers and texts use the slot -----------


@pytest.mark.django_db
def test_p2_1_worker_results_in_a_forwarded_thread_do_not_post(qa):  # noqa: F811
    bot, tg, room, env = qa
    origin = _call(room, env)
    with _turn(origin):
        _send_text(bot, room, env, "Started the B1 re-cut.")
    _finish(origin)
    b1 = _thread(bot, room, "B1")
    worker = Worker.objects.create(
        session=b1,
        bot_name=bot.name,
        title="B1 re-cut",
        function="task:recut",
        status="completed",
    )
    for meta in (
        {"worker": str(worker.pk), "update": True},
        {"worker": str(worker.pk), "worker_finished": True},
    ):
        event = ThreadMessage.objects.create(
            sender_session=b1,
            recipient_session=b1,
            text="B1 progress",
            status=ThreadMessageStatus.DELIVERED,
            metadata={**env, **meta},
        )
        turn = _call(
            b1, env, status=StructuredCallStatus.COMPLETED, thread_message=str(event.pk)
        )
        async_to_sync(tg.after_turn)(
            b1,
            event.text,
            TurnResult(session=b1, call=turn, reply=ChatReply(text="B1 at 60%.")),
        )
    assert _texts(tg) == ["Started the B1 re-cut."]


@pytest.mark.django_db
def test_p2_2_delegate_text_in_a_forwarded_thread_is_refused(qa):  # noqa: F811
    bot, tg, room, env = qa
    origin = _call(room, env)
    with _turn(origin):
        _send_text(bot, room, env, "Queued the B1 re-cut.")
    _finish(origin)
    b1 = _thread(bot, room, "B1")
    forward = _forward(room, b1, env)
    turn = _call(b1, env, thread_message=str(forward.pk))
    with _turn(turn), pytest.raises(ToolError) as refused:
        _send_text(bot, b1, env, "B1 re-cut started.")
    assert str(refused.value) == HANDOFF_REFUSAL
    assert _texts(tg) == ["Queued the B1 re-cut."]


@pytest.mark.django_db
def test_p2_2_delegate_text_is_the_reply_when_the_origin_posted_none(qa):  # noqa: F811
    bot, tg, room, env = qa
    _call(room, env, status=StructuredCallStatus.COMPLETED)
    b1 = _thread(bot, room, "B1")
    forward = _forward(room, b1, env)
    turn = _call(b1, env, thread_message=str(forward.pk))
    with _turn(turn):
        _send_text(bot, b1, env, "B1 re-cut started.")
        with pytest.raises(ToolError):
            _send_text(bot, b1, env, "And B2 paused.")
    assert _texts(tg) == ["B1 re-cut started."]


# -- unchanged: a DM's long reply is still chunked ----------------------------


@pytest.mark.django_db
def test_dm_long_reply_still_chunks(qa):  # noqa: F811
    _bot, tg, room, _env = qa
    tg.replies = "auto"
    from tests.test_crossbot_delegation_provenance import _dm_env

    env = _dm_env(_bot, LEE_ID)
    dm = ConversationSession.objects.create(user=room.user, bot_name=_bot.name)
    origin = _call(dm, env, status=StructuredCallStatus.COMPLETED)
    _deliver(tg, origin, "y" * 5000, env["telegram_reply_target"])
    assert [len(t) for t in _texts(tg)] == [4096, 904]
