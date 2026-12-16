"""The room reply rule (``bots.room_replies``): reviews of #472.

One authenticated tagged request in a Telegram group room gets exactly one
text reply there. The origin turn owns it: its first text post or its final
reply, claimed, then sent, then settled. A send Telegram definitively
refused releases the slot (the turn's next text posts); a send with no
answer stays uncertain (never resent). Work the request handed off (same-bot
forwards, sub-replies, returns into the room session, forwarded threads'
workers, a delegate's own text) never posts room text: it stays in its
thread, ``kept_in_thread``. Requested files, a decision's completion,
cross-bot answers and DMs are the exceptions.

``test_p1_*`` / ``test_p2_*``: the first review (review-reports/dj-472.md).
``test_rereview_p1_*``: the re-review of 8c473f2c (dj-472-rereview.md);
each fails on 8c473f2c, or (where the deferred-answer design it probed is
gone) asserts the rule that replaced it. Synthetic only: Telegram's API is
faked.
"""

from __future__ import annotations

import io
import json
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
from django_ergo.conversation.models import NoticeDeliveryReceipt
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


def _rejected(code: int = 400, **parameters) -> urllib.error.HTTPError:
    """Telegram's own refusal: its ``ok: false`` body with the error code."""
    body = {"ok": False, "error_code": code, "description": "Bad Request"}
    if parameters:
        body["parameters"] = parameters
    return urllib.error.HTTPError(
        "https://api", code, "Bad Request", {}, io.BytesIO(json.dumps(body).encode())
    )


def _gateway(code: int = 502) -> urllib.error.HTTPError:
    """A gateway's error page (no Telegram body): the post may have arrived."""
    return urllib.error.HTTPError(
        "https://api", code, "Bad Gateway", {}, io.BytesIO(b"<html>502</html>")
    )


@pytest.fixture
def flaky(qa):  # noqa: F811
    bot, tg, room, env = qa
    tg.api = FlakyTelegram()
    return bot, tg, room, env


def _send_text(bot, session, env, text, **extra):
    return _tools(bot, session, env).execute_tool(
        "ergo_telegram_message", {"text": text, **extra}
    )


def _kept(*messages) -> None:
    """Each forward's answer is recorded ``kept_in_thread`` (never posted)."""
    for message in messages:
        row = TelegramNotice.objects.get(notice_key=f"delegated_reply:{message.pk}")
        assert row.notice == "kept_in_thread"


def _no_slot_for_handoffs() -> None:
    """Handed-off work never claims a room reply (no ``room_handoff`` rows,
    no deferred rows)."""
    assert not TelegramNotice.objects.filter(notice_key__startswith="room_handoff:")
    assert not TelegramNotice.objects.filter(notice="deferred")


def _decided(call, decision="telegram:5f1c") -> None:
    """Record an authenticated approval decision on ``call`` (as the
    callback does before resuming it)."""
    call.metadata = {
        **call.metadata,
        "authenticated_approval_decisions": [{"id": decision, "call_id": str(call.pk)}],
    }
    call.save(update_fields=["metadata"])


def _return_into_room(bot, room, env, text="what is B1's status?"):
    """A response-style ask from the room to B1, and B1's reply coming back
    into the room session (``in_reply_to``)."""
    b1 = _thread(bot, room, "B1")
    ask = ThreadMessage.objects.create(
        sender_session=room,
        recipient_session=b1,
        text=text,
        status=ThreadMessageStatus.ANSWERED,
        metadata={**env, "reply_mode": "response"},
    )
    return ThreadMessage.objects.create(
        sender_session=b1,
        recipient_session=room,
        in_reply_to=ask,
        text="B1 is at v6.",
        status=ThreadMessageStatus.DELIVERED,
        metadata=dict(env),
    )


def _after_turn(tg, session, call, text):
    async_to_sync(tg.after_turn)(
        session,
        "",
        TurnResult(session=session, call=call, reply=ChatReply(text=text)),
    )


# -- P1-1: a definitively failed send does not consume the reply --------------


@pytest.mark.django_db
def test_p1_1_rejected_tool_text_releases_the_slot_for_the_final_reply(flaky):
    bot, tg, room, env = flaky
    tg.replies = "auto"
    origin = _call(room, env)
    tg.api.failures.append(
        TelegramRejectedError("Bad Request: can't parse", error_code=400)
    )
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
def test_p1_1_failed_handoff_stays_internal_and_takes_no_reply(qa):  # noqa: F811
    bot, tg, room, env = qa
    tg.replies = "auto"
    origin = _call(room, env)
    failed = _forward(room, _thread(bot, room, "B1"), env)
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
    assert _texts(tg) == []  # kept internal (owner noted, #468)
    assert _slot_events(SLOT) == set()

    _finish(origin)
    _deliver(tg, origin, "Handed it to B1.", env["telegram_reply_target"])
    assert _texts(tg) == ["Handed it to B1."]


# -- P1-2: a reply returning into the room session is not a second reply -----


@pytest.mark.django_db
def test_p1_2_return_turn_into_the_room_session_is_not_a_second_reply(qa):  # noqa: F811
    bot, tg, room, env = qa
    origin = _call(room, env)
    with _turn(origin):
        _send_text(bot, room, env, "Asked B1; one moment.")
    _finish(origin)
    back = _return_into_room(bot, room, env)
    turn = _call(
        room, env, status=StructuredCallStatus.COMPLETED, thread_message=str(back.pk)
    )
    for _ in range(2):
        _after_turn(tg, room, turn, "B1 is at v6.")
    assert _texts(tg) == ["Asked B1; one moment."]
    turn.refresh_from_db()
    assert turn.metadata[DELIVERIES_KEY]["reply"]["state"] == "kept_in_thread"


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
def test_p1_5_sweep_keeps_a_queued_same_bot_answer_in_its_thread(qa):  # noqa: F811
    bot, tg, room, env = qa
    origin = _call(room, env)
    with _turn(origin):
        _send_text(bot, room, env, "Queued the B1 re-cut.")
    _finish(origin)
    forward = _forward(room, _thread(bot, room, "B1"), env)
    forward.status = ThreadMessageStatus.ANSWERED
    forward.reply_text = "B1 re-cut started."
    forward.save()
    # An outbox row queued before this rule.
    tg.record_notice(
        f"delegated_reply:{forward.pk}",
        env["telegram_reply_target"],
        "B1: B1 re-cut started.",
        kind="delegated_reply",
    )
    async_to_sync(tg.sweep_notices)()

    assert _texts(tg) == ["Queued the B1 re-cut."]
    _kept(forward)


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
    _decided(origin)
    if replies == "tool":
        with _turn(origin):
            _send_text(bot, room, env, "Approved and done: B2 paused.")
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
    """Under ``replies: tool``, a rooms-only bot stays quiet on final-only text;
    under ``replies: auto``, it posts once."""
    _bot, tg, room, env = qa
    tg.policy = None  # rooms only (#468)
    assert tg.replies == "tool"
    origin = _call(room, env, status=StructuredCallStatus.COMPLETED)
    _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])
    assert _texts(tg) == []

    tg.replies = "auto"
    _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])
    _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])
    assert _texts(tg) == ["Done: B1 crest fixed."]


# -- P2-1 / P2-2: forwarded threads' workers and texts never post -------------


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
        _after_turn(tg, b1, turn, "B1 at 60%.")
    assert _texts(tg) == ["Started the B1 re-cut."]


@pytest.mark.django_db
@pytest.mark.parametrize("origin_posted", [True, False])
def test_p2_2_delegate_text_in_a_forwarded_thread_is_refused(qa, origin_posted):  # noqa: F811
    bot, tg, room, env = qa
    origin = _call(room, env)
    if origin_posted:
        with _turn(origin):
            _send_text(bot, room, env, "Queued the B1 re-cut.")
    _finish(origin)
    b1 = _thread(bot, room, "B1")
    forward = _forward(room, b1, env)
    turn = _call(b1, env, thread_message=str(forward.pk))
    ctx = ToolContext(bot=bot, session=b1, user=b1.user, turn=dict(env))
    [toolkit] = tg.toolkits(ctx)
    with _turn(turn), pytest.raises(ToolError) as refused:
        toolkit.execute_tool("ergo_telegram_message", {"text": "B1 re-cut started."})
    assert str(refused.value) == HANDOFF_REFUSAL
    with _turn(turn):
        names = {s["name"] for s in toolkit.get_tools_schema(object())}
    assert "ergo_telegram_message" not in names
    assert _texts(tg) == (["Queued the B1 re-cut."] if origin_posted else [])
    assert _slot_events(SLOT) <= {"attempt:1", "sent:1"}


# -- re-review of 8c473f2c ----------------------------------------------------


@pytest.mark.django_db
def test_rereview_p1_1_forward_answers_never_post_so_a_rejection_costs_nothing(
    flaky,
):
    """Was: a rejected handoff send held the slot while a second forward's
    answer was suppressed, leaving the room with no text. Handoffs no longer
    post: the origin's own reply survives a rejected first send."""
    bot, tg, room, env = flaky
    tg.replies = "auto"
    origin = _call(room, env)
    first = _forward(room, _thread(bot, room, "B1"), env, new_work_signature="sig")
    second = _forward(room, _thread(bot, room, "B2"), env)
    tg.api.failures.append(_rejected(400))
    with _turn(origin), pytest.raises(urllib.error.HTTPError):
        _send_text(bot, room, env, "Queued B1 and B2.")
    _answer(bot, first, "B1 re-cut started.")  # while the origin runs
    _finish(origin)
    _answer(bot, second, "B2 paused.")  # after it finished
    async_to_sync(tg.sweep_notices)()
    assert _texts(tg) == []

    _deliver(
        tg, origin, "Handed to the B1 and B2 threads.", env["telegram_reply_target"]
    )
    async_to_sync(tg.sweep_notices)()
    assert _texts(tg) == ["Handed to the B1 and B2 threads."]
    _kept(first, second)
    _no_slot_for_handoffs()
    assert _slot_events(SLOT) == {"attempt:1", "released:1", "attempt:2", "sent:2"}


@pytest.mark.django_db
@pytest.mark.parametrize("replies", ["auto", "tool"])
def test_rereview_p1_2_return_turn_upload_does_not_short_circuit_the_slot(
    qa,  # noqa: F811
    replies,
):
    """A return turn completing a decision uploads the requested file, then
    gives its text. ``auto`` delivers both, once; a ``replies: tool`` room gets
    the file and no final text."""
    bot, tg, room, env = qa
    tg.replies = replies
    origin = _call(room, env)
    with _turn(origin):
        _send_text(bot, room, env, "Asked B1 for the cut.")
    _finish(origin)
    back = _return_into_room(bot, room, env)
    turn = _call(room, env, thread_message=str(back.pk))
    _decided(turn)
    cut = save_session_file(room, "b1-v6.mp4", b"video", media_type="video/mp4")
    with _turn(turn):
        _tools(bot, room, env).execute_tool(
            "ergo_telegram_file", {"attachment_id": str(cut.id), "caption": "B1 v6"}
        )
    _finish(turn)
    for _ in range(2):
        _after_turn(tg, room, turn, "Approved: here is B1 v6.")

    assert [u["filename"] for u in tg.api.uploads] == ["b1-v6.mp4"]
    completion = ["Approved: here is B1 v6."] if replies == "auto" else []
    assert _texts(tg) == ["Asked B1 for the cut.", *completion]


@pytest.mark.django_db
def test_rereview_p1_2_return_turn_without_a_decision_posts_only_its_file(qa):  # noqa: F811
    bot, tg, room, env = qa
    origin = _call(room, env)
    with _turn(origin):
        _send_text(bot, room, env, "Asked B1 for the cut.")
    _finish(origin)
    back = _return_into_room(bot, room, env)
    turn = _call(room, env, thread_message=str(back.pk))
    cut = save_session_file(room, "b1-v6.mp4", b"video", media_type="video/mp4")
    with _turn(turn):
        _tools(bot, room, env).execute_tool(
            "ergo_telegram_file", {"attachment_id": str(cut.id)}
        )
    _finish(turn)
    _after_turn(tg, room, turn, "Here is B1 v6.")

    assert [u["filename"] for u in tg.api.uploads] == ["b1-v6.mp4"]
    assert _texts(tg) == ["Asked B1 for the cut."]


@pytest.mark.django_db
def test_rereview_p1_3_empty_auto_reply_posts_no_placeholder(qa):  # noqa: F811
    """An origin turn ending with no text posts nothing (never "(no reply)"),
    and the forward's answer stays in its thread."""
    bot, tg, room, env = qa
    tg.replies = "auto"
    origin = _call(room, env)
    forward = _forward(room, _thread(bot, room, "B1"), env, new_work_signature="sig")
    _answer(bot, forward, "B1 re-cut started.")
    _finish(origin)
    _deliver(tg, origin, "", env["telegram_reply_target"])
    _deliver(tg, origin, "", env["telegram_reply_target"])
    async_to_sync(tg.sweep_notices)()

    assert _texts(tg) == []
    origin.refresh_from_db()
    assert origin.metadata[DELIVERIES_KEY]["reply"]["state"] == "empty"
    assert _slot_events(SLOT) == set()  # still free
    _kept(forward)


@pytest.mark.django_db
def test_rereview_p1_4_sweep_before_the_origin_delivers_takes_nothing(qa):  # noqa: F811
    """The origin's model call is complete before its final reply is
    delivered; a sweep in between posts nothing, and the final posts once."""
    bot, tg, room, env = qa
    tg.replies = "auto"
    origin = _call(room, env)
    forward = _forward(room, _thread(bot, room, "B1"), env)
    _answer(bot, forward, "B1 re-cut started.")
    _finish(origin)  # complete, final reply not delivered yet
    async_to_sync(tg.sweep_notices)()
    assert _texts(tg) == []

    _deliver(tg, origin, "Done: B1 re-cut is running.", env["telegram_reply_target"])
    async_to_sync(tg.sweep_notices)()
    assert _texts(tg) == ["Done: B1 re-cut is running."]
    origin.refresh_from_db()
    assert origin.metadata[DELIVERIES_KEY]["reply"]["state"] == "sent"
    _kept(forward)


@pytest.mark.django_db
def test_rereview_p1_5_legacy_due_row_while_the_origin_runs_is_kept(qa):  # noqa: F811
    bot, tg, room, env = qa
    tg.replies = "auto"
    origin = _call(room, env)
    forward = _forward(room, _thread(bot, room, "B1"), env)
    tg.record_notice(
        f"delegated_reply:{forward.pk}",
        env["telegram_reply_target"],
        "B1: B1 re-cut started.",
        kind="delegated_reply",
    )
    async_to_sync(tg.sweep_notices)()  # the origin is still running
    assert _texts(tg) == []
    _kept(forward)

    _finish(origin)
    _deliver(tg, origin, "B1 re-cut is running.", env["telegram_reply_target"])
    async_to_sync(tg.sweep_notices)()
    assert _texts(tg) == ["B1 re-cut is running."]


@pytest.mark.django_db
def test_rereview_p1_5_legacy_alias_actor_without_a_message_id_is_never_ungated(
    qa,  # noqa: F811
):
    """A pre-upgrade alias actor (``message_id`` None, no
    ``source_message_id``): its queued answer, a new answer and a delegate's
    text all stay out of the room, after the origin replied."""
    bot, tg, room, env = qa
    old = {
        **env,
        "telegram_actor": {
            k: v
            for k, v in {**env["telegram_actor"], "message_id": None}.items()
            if k != "source_message_id"
        },
    }
    origin = _call(room, env)
    with _turn(origin):
        _send_text(bot, room, env, "Queued the B1 re-cut.")
    _finish(origin)
    queued = _forward(room, _thread(bot, room, "B1"), old)
    queued.status = ThreadMessageStatus.ANSWERED
    queued.reply_text = "B1 re-cut started."
    queued.save()
    tg.record_notice(
        f"delegated_reply:{queued.pk}",
        old["telegram_reply_target"],
        "B1: B1 re-cut started.",
        kind="delegated_reply",
    )
    async_to_sync(tg.sweep_notices)()
    fresh = _forward(room, _thread(bot, room, "B2"), old)
    _answer(bot, fresh, "B2 paused.")
    delegate = _call(fresh.recipient_session, old, thread_message=str(fresh.pk))
    with _turn(delegate), pytest.raises(ToolError):
        _send_text(bot, fresh.recipient_session, old, "B2 paused (again).")
    async_to_sync(tg.sweep_notices)()

    assert _texts(tg) == ["Queued the B1 re-cut."]
    _kept(queued, fresh)


@pytest.mark.django_db
def test_rereview_p1_6_forwarded_worker_update_never_posts(qa):  # noqa: F811
    """Was: a forwarded worker's progress was deferred, then posted after the
    worker failed. Worker text from a forwarded thread never posts."""
    bot, tg, room, env = qa
    origin = _call(room, env)
    b1 = _thread(bot, room, "B1")
    worker = Worker.objects.create(
        session=b1,
        bot_name=bot.name,
        title="B1 re-cut",
        function="task:recut",
        status="running",
    )
    event = ThreadMessage.objects.create(
        sender_session=b1,
        recipient_session=b1,
        text="B1 progress",
        status=ThreadMessageStatus.DELIVERED,
        metadata={**env, "worker": str(worker.pk), "update": True},
    )
    turn = _call(
        b1, env, status=StructuredCallStatus.COMPLETED, thread_message=str(event.pk)
    )
    _after_turn(tg, b1, turn, "B1 at 60%.")
    Worker.objects.filter(pk=worker.pk).update(status="failed")
    _finish(origin)
    _deliver(tg, origin, "", env["telegram_reply_target"])  # a quiet origin
    async_to_sync(tg.sweep_notices)()
    assert _texts(tg) == []  # 8c473f2c posted the stale "B1 at 60%."

    _no_slot_for_handoffs()


@pytest.mark.django_db
@pytest.mark.parametrize("replies", ["auto", "tool"])
@pytest.mark.parametrize("path", ["after_turn", "callback"])
def test_rereview_p1_7_decision_on_a_returned_turn_gets_its_completion(
    qa,  # noqa: F811
    replies,
    path,
):
    bot, tg, room, env = qa
    tg.replies = replies
    origin = _call(room, env)
    with _turn(origin):
        _send_text(bot, room, env, "Asked B1; one moment.")
    _finish(origin)
    back = _return_into_room(bot, room, env)
    turn = _call(room, env, thread_message=str(back.pk))
    _decided(turn)  # B1's answer asked a decision in the room; Lee approved
    if replies == "tool":
        with _turn(turn):
            _send_text(bot, room, env, "Approved: B1 v6 published.")
    _finish(turn)
    for _ in range(2):
        if path == "after_turn":
            _after_turn(tg, room, turn, "Approved: B1 v6 published.")
        else:
            _deliver(
                tg, turn, "Approved: B1 v6 published.", env["telegram_reply_target"]
            )

    assert _texts(tg) == ["Asked B1; one moment.", "Approved: B1 v6 published."]
    decision_slots = NoticeDeliveryReceipt.objects.filter(
        kind="room_reply", notice_key__startswith=f"{SLOT}:d"
    )
    assert set(decision_slots.values_list("event_key", flat=True)) == {
        "attempt:1",
        "sent:1",
    }


# -- controls ------------------------------------------------------------------


@pytest.mark.django_db
def test_forum_topic_origin_reply_posts_once_in_its_topic(qa):  # noqa: F811
    bot, tg, room, _env = qa
    tg.replies = "auto"
    message = {
        **_msg(QA_CHAT_ID, LEE_ID),
        "is_topic_message": True,
        "message_thread_id": 42,
    }
    env = {
        "telegram_actor": tg.actor_envelope_for(message, room=tg.rooms["qa"]),
        "telegram_reply_target": tg.reply_target_for_message(
            message, room=tg.rooms["qa"]
        ),
    }
    origin = _call(room, env)
    forward = _forward(room, _thread(bot, room, "B1"), env)
    _answer(bot, forward, "B1 re-cut started.")
    _finish(origin)
    _deliver(tg, origin, "Handed to the B1 thread.", env["telegram_reply_target"])
    _deliver(tg, origin, "Handed to the B1 thread.", env["telegram_reply_target"])

    [posted] = tg.api.messages
    assert posted["text"] == "Handed to the B1 thread."
    assert posted["message_thread_id"] == 42
    _kept(forward)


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
