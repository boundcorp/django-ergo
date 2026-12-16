"""One authenticated group-room request gets at most one bot reply there.

Incident 2026-12-10 02:12Z (Storytime QA room, call 2cdc0e6a): Lee's one
tagged request got four bot messages. The turn's own ``ergo_telegram_message``
(72), the B2 forward's answer and the new B1 thread's answer (both
``delegated_reply`` notices, 73 and 74), and B1's answer to B2's reply to
its own sub-request (``after_turn``, 75). Now the origin turn's reply is the
room's one reply (``bots.room_replies``); handed-off work answers in its
thread and never posts room text. Requested files, cross-bot answers and DMs
are unchanged.
Synthetic only: Telegram's API is faked, no network and no model calls.
"""

from __future__ import annotations

import contextlib

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model

from django_ergo.bots import messaging
from django_ergo.bots.room_replies import ROOM_REPLY_REFUSAL
from django_ergo.bots.runtime import TurnResult
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.attachments import save_session_file
from django_ergo.conversation.chat_reply import ChatReply
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import NoticeDeliveryReceipt
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import TelegramNotice
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import ThreadMessageStatus
from django_ergo.conversation.structured import current_call
from django_ergo.conversation.tool_dispatch import ToolError
from django_ergo.plugins.telegram import DELIVERIES_KEY
from tests.test_crossbot_delegation_provenance import _answer
from tests.test_crossbot_delegation_provenance import _dm_env
from tests.test_crossbot_delegation_provenance import _run
from tests.test_crossbot_delegation_provenance import _send
from tests.test_crossbot_delegation_provenance import world  # noqa: F401
from tests.test_telegram_policy_trust_boundary import ADMIN_CHAT_ID
from tests.test_telegram_policy_trust_boundary import LEE_ID
from tests.test_telegram_policy_trust_boundary import QA_CHAT_ID
from tests.test_telegram_policy_trust_boundary import _bot
from tests.test_telegram_policy_trust_boundary import _env
from tests.test_telegram_revocation_and_upload_ledger import FakeTelegram


@pytest.fixture
def qa(tmp_path, settings):
    """Storytime (``replies: tool``, as in ergo-bots) with Lee's QA room."""
    settings.MEDIA_ROOT = tmp_path / "media"
    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    tg.api = FakeTelegram()
    user = get_user_model().objects.create_user(username="lee", is_superuser=True)
    room = ConversationSession.objects.create(
        user=user, bot_name=bot.name, metadata={"telegram_room": "qa"}
    )
    return bot, tg, room, _env(bot, LEE_ID)


def _call(session, env, *, status=StructuredCallStatus.IN_PROGRESS, **meta):
    return StructuredCall.objects.create(
        session=session,
        user=session.user,
        kind="chat_reply",
        status=status,
        request="re-cut B1 from Gabe's notes, pause B2",
        metadata={**env, **meta},
    )


@contextlib.contextmanager
def _turn(call):
    token = current_call.set(call)
    try:
        yield
    finally:
        current_call.reset(token)


def _tools(bot, session, env):
    ctx = ToolContext(bot=bot, session=session, user=session.user, turn=dict(env))
    return FunctionToolkit(bot.plugin("telegram")._tools(), ctx)


def _finish(call, status=StructuredCallStatus.COMPLETED):
    call.status = status
    call.save(update_fields=["status"])


def _deliver(tg, call, text, target):
    result = TurnResult(session=call.session, call=call, reply=ChatReply(text=text))
    async_to_sync(tg.deliver)(target["chat_id"], result, reply_target=target)
    return result


def _thread(bot, room, title):
    return ConversationSession.objects.create(
        user=room.user,
        bot_name=bot.name,
        metadata={"started_by": str(room.pk), "title": title},
    )


def _forward(room, thread, env, **meta):
    """``ergo_thread_forward`` from the room (a one-way report)."""
    return ThreadMessage.objects.create(
        sender_session=room,
        recipient_session=thread,
        text="re-cut B1 from Gabe's notes, pause B2",
        status=ThreadMessageStatus.DELIVERED,
        metadata={**env, "forwarded": True, "report": True, **meta},
    )


def _texts(tg) -> list[str]:
    return [m["text"] for m in tg.api.messages]


def _slot_events(key: str) -> set[str]:
    return set(
        NoticeDeliveryReceipt.objects.filter(
            kind="room_reply", notice_key=key
        ).values_list("event_key", flat=True)
    )


# -- the incident: room request + 2 forwards + thread replies => 1 message ---


@pytest.mark.django_db
def test_room_request_with_two_forwards_and_thread_replies_posts_once(qa):
    bot, tg, room, env = qa
    target = env["telegram_reply_target"]
    origin = _call(room, env)
    b1 = _thread(bot, room, "B1 full re-cut and polish from Gabe QA notes")
    b2 = _thread(bot, room, "B2 completion")
    with _turn(origin):
        to_b1 = _forward(room, b1, env, new_work_signature="sig")
        to_b2 = _forward(room, b2, env, lifecycle_intent="followup")
        # A thread finishing while the origin turn still runs stays put.
        _answer(bot, to_b2, "I've stopped B2.")
        assert _texts(tg) == []
        _tools(bot, room, env).execute_tool(
            "ergo_telegram_message",
            {"text": "Queued the B1 re-cut and a B2 pause.", "reply": True},
        )
    _finish(origin)
    _deliver(tg, origin, "I passed your request to a new B1 thread...", target)
    # The new B1 thread answers in its thread, not in the room.
    _answer(bot, to_b1, "I've started the B1 re-cut and asked B2 to pause.")
    # B1 asked B2 itself; B2's reply comes back and B1's turn answers it.
    sub = ThreadMessage.objects.create(
        sender_session=b1,
        recipient_session=b2,
        text="halt B2 until B1 is sorted",
        status=ThreadMessageStatus.ANSWERED,
        metadata={**env, "reply_mode": "response"},
    )
    back = ThreadMessage.objects.create(
        sender_session=b2,
        recipient_session=b1,
        in_reply_to=sub,
        text="B2 is paused, nothing in flight.",
        status=ThreadMessageStatus.DELIVERED,
        metadata=dict(env),
    )
    b1_turn = _call(
        b1, env, status=StructuredCallStatus.COMPLETED, thread_message=str(back.pk)
    )
    async_to_sync(tg.after_turn)(
        b1,
        back.text,
        TurnResult(session=b1, call=b1_turn, reply=ChatReply(text="B2 is paused.")),
    )

    async_to_sync(tg.sweep_notices)()
    assert _texts(tg) == ["Queued the B1 re-cut and a B2 pause."]
    assert tg.api.messages[0]["chat_id"] == QA_CHAT_ID
    # Both forwards' answers (B2's while the origin ran, B1's after) are
    # recorded kept in their threads, never posted.
    assert set(
        TelegramNotice.objects.filter(kind="delegated_reply").values_list(
            "notice_key", "notice"
        )
    ) == {
        (f"delegated_reply:{to_b1.pk}", "kept_in_thread"),
        (f"delegated_reply:{to_b2.pk}", "kept_in_thread"),
    }
    b1_turn.refresh_from_db()
    assert b1_turn.metadata[DELIVERIES_KEY]["reply"]["state"] == "kept_in_thread"
    # Each answer is kept in its thread.
    for message in (to_b1, to_b2):
        message.refresh_from_db()
        assert message.status == ThreadMessageStatus.ANSWERED
        assert message.reply_text
    # One durable reply for the request: claimed once, sent once.
    assert _slot_events(f"room_reply:{QA_CHAT_ID}:10") == {"attempt:1", "sent:1"}


@pytest.mark.django_db
def test_handoff_answers_stay_in_their_threads_after_a_quiet_origin(qa):
    """Since #472 (superseding #466's P2-2 for group rooms): even when the
    origin turn posted no text, a handoff's answer is not the room's reply.
    Under ``replies: auto``, the origin's final reply is ("handed to the B1 thread")."""
    bot, tg, room, env = qa
    tg.replies = "auto"
    origin = _call(room, env, status=StructuredCallStatus.COMPLETED)
    first = _forward(room, _thread(bot, room, "B1"), env)
    second = _forward(room, _thread(bot, room, "B2"), env)
    _answer(bot, first, "B1 re-cut started.")
    _answer(bot, second, "B2 paused.")
    async_to_sync(tg.sweep_notices)()
    assert _texts(tg) == []
    # Replayed, nothing posts either.
    messaging.finish_turn(
        bot,
        first.recipient_session,
        TurnResult(
            session=first.recipient_session,
            call=StructuredCall.objects.get(metadata__thread_message=str(first.pk)),
            reply=ChatReply(text="B1 re-cut started."),
        ),
    )
    assert _texts(tg) == []

    _deliver(
        tg, origin, "Handed to the B1 and B2 threads.", env["telegram_reply_target"]
    )
    assert _texts(tg) == ["Handed to the B1 and B2 threads."]
    assert set(
        TelegramNotice.objects.filter(kind="delegated_reply").values_list(
            "notice", flat=True
        )
    ) == {"kept_in_thread"}


# -- a requested deliverable from a forwarded thread: delivered once ---------


@pytest.mark.django_db
def test_requested_deliverable_from_a_forwarded_thread_is_delivered_once(qa):
    bot, tg, room, env = qa
    target = env["telegram_reply_target"]
    origin = _call(room, env)
    b1 = _thread(bot, room, "B1 re-cut")
    with _turn(origin):
        to_b1 = _forward(room, b1, env, new_work_signature="sig")
        _tools(bot, room, env).execute_tool(
            "ergo_telegram_message",
            {"text": "Started the B1 re-cut; I'll post the cut here."},
        )
    _finish(origin)
    _deliver(tg, origin, "Started the B1 re-cut.", target)
    # The thread sends the cut Lee asked for, then finishes its turn.
    cut = save_session_file(b1, "b1-v6.mp4", b"video", media_type="video/mp4")
    b1_turn = _call(b1, env, thread_message=str(to_b1.pk))
    with _turn(b1_turn):
        _tools(bot, b1, env).execute_tool(
            "ergo_telegram_file",
            {"attachment_id": str(cut.id), "caption": "B1 re-cut v6, captioned."},
        )
    _finish(b1_turn)
    _answer(bot, to_b1, "Posted the B1 re-cut v6 to the QA room.")
    _answer(bot, to_b1, "Posted the B1 re-cut v6 to the QA room.")

    assert [u["filename"] for u in tg.api.uploads] == ["b1-v6.mp4"]
    assert tg.api.uploads[0]["chat_id"] == QA_CHAT_ID
    assert _texts(tg) == ["Started the B1 re-cut; I'll post the cut here."]


# -- the origin turn itself: one text reply per room request -----------------


@pytest.mark.django_db
def test_mid_turn_text_and_final_reply_post_one_room_message(qa):
    bot, tg, room, env = qa
    tg.replies = "auto"
    target = env["telegram_reply_target"]
    origin = _call(room, env)
    with _turn(origin):
        _tools(bot, room, env).execute_tool(
            "ergo_telegram_message", {"text": "On it.", "reply": True}
        )
    _finish(origin)
    _deliver(tg, origin, "Here is the longer answer.", target)
    _deliver(tg, origin, "Here is the longer answer.", target)

    assert _texts(tg) == ["On it."]
    origin.refresh_from_db()
    assert origin.metadata[DELIVERIES_KEY]["reply"]["state"] == "superseded"
    # Not a failure: no owner note, nothing else posted.
    assert not TelegramNotice.objects.exists()


@pytest.mark.django_db
def test_a_second_mid_turn_text_is_refused(qa):
    bot, tg, room, env = qa
    origin = _call(room, env)
    tools = _tools(bot, room, env)
    with _turn(origin):
        assert "message 7001" in tools.execute_tool(
            "ergo_telegram_message", {"text": "Queued both."}
        )
        with pytest.raises(ToolError) as refused:
            tools.execute_tool("ergo_telegram_message", {"text": "Also: B2 paused."})
    assert str(refused.value) == ROOM_REPLY_REFUSAL
    assert refused.value.retryable is False
    assert refused.value.state_changed == "no"
    assert _texts(tg) == ["Queued both."]
    origin.refresh_from_db()
    assert origin.status == StructuredCallStatus.IN_PROGRESS  # not a failed turn


@pytest.mark.django_db
def test_text_and_requested_file_are_both_delivered_once(qa):
    bot, tg, room, env = qa
    origin = _call(room, env)
    clip = save_session_file(room, "a1-fix.mp4", b"video", media_type="video/mp4")
    tools = _tools(bot, room, env)
    with _turn(origin):
        tools.execute_tool("ergo_telegram_message", {"text": "Here's the A1 fix."})
        tools.execute_tool(
            "ergo_telegram_file",
            {"attachment_id": str(clip.id), "caption": "A1 fix, real motion."},
        )
    _finish(origin)
    _deliver(tg, origin, "Sent the A1 fix.", env["telegram_reply_target"])

    assert _texts(tg) == ["Here's the A1 fix."]
    assert [u["filename"] for u in tg.api.uploads] == ["a1-fix.mp4"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("replies", "expected"),
    [("auto", ["Done: B1 crest fixed."]), ("tool", [])],
)
def test_a_final_reply_only_turn_still_delivers_once(qa, replies, expected):
    bot, tg, room, env = qa
    tg.replies = replies
    origin = _call(room, env, status=StructuredCallStatus.COMPLETED)
    _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])
    _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])
    assert _texts(tg) == expected


# -- unchanged: DMs and cross-bot handoffs ------------------------------------


@pytest.mark.django_db
def test_dm_behaviour_is_unchanged(qa):
    bot, tg, room, _qa_env = qa
    tg.replies = "auto"
    env = _dm_env(bot, LEE_ID)
    dm = ConversationSession.objects.create(user=room.user, bot_name=bot.name)
    origin = _call(dm, env)
    tools = _tools(bot, dm, env)
    with _turn(origin):
        tools.execute_tool("ergo_telegram_message", {"text": "On it."})
        tools.execute_tool("ergo_telegram_message", {"text": "And a second note."})
    _finish(origin)
    _deliver(tg, origin, "The full answer.", env["telegram_reply_target"])

    assert _texts(tg) == ["On it.", "And a second note.", "The full answer."]
    assert all(m["chat_id"] == int(LEE_ID) for m in tg.api.messages)
    assert not NoticeDeliveryReceipt.objects.filter(kind="room_reply").exists()


@pytest.mark.django_db
def test_ads_cross_bot_handoff_reply_still_delivers_once(world):  # noqa: F811
    """The admin room's turn replied ("I asked Ads"); Ads' answer is what Lee
    asked for and Storytime cannot relay it otherwise: it posts, once."""
    registry, storytime, ads, _devbox, tg = world
    message, env, room = _send(storytime, ads)
    origin = _call(room, env)
    with _turn(origin):
        _tools(storytime, room, env).execute_tool(
            "ergo_telegram_message", {"text": "Asked Ads to check coin packs."}
        )
    _finish(origin)
    assert _run(message, registry, ads).await_count == 1

    result = _answer(ads, message)
    assert messaging.route_delegated_reply(ads, result) is False
    messaging.finish_turn(ads, message.recipient_session, result)

    assert len(tg.api.messages) == 2
    assert tg.api.messages[0]["text"] == "Asked Ads to check coin packs."
    posted = tg.api.messages[1]
    assert posted["chat_id"] == ADMIN_CHAT_ID
    assert posted["text"].startswith("ads (asked via @storytime)")
    assert "Play shows 3 coin-pack orders." in posted["text"]
    assert TelegramNotice.objects.filter(kind="delegated_reply").count() == 1
