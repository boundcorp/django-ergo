"""The room reply rule (``bots.room_replies``): the final review of #472
(review-reports/dj-472-final.md, NO-GO on 85c3f8be).

``test_final_p1_1_*``: an origin's final room reply Telegram refused for now
(429) or that never left is kept and posted once by the notice sweep, under
the request's slot, without re-running the model.
``test_final_p1_2_*``: a room-slot send whose outcome is unknown (a gateway
5xx or 408, a timeout or reset after the request left) keeps the slot; only
Telegram's own refusal releases it.
``test_final_p1_3_*``: a queued same-bot handoff answer stays in its thread
after its sessions or thread message are gone; a cross-bot answer still
posts once, decided from the notice row.
``test_final_p1_4_*``: a requested file is uploaded once per room request and
asset, whoever sends it and with whatever caption.

Each fails on 85c3f8be. Synthetic only: Telegram's API is faked, no network
and no model calls.
"""

from __future__ import annotations

import socket
import urllib.error
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone

from django_ergo.bots.runtime import TurnResult
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.attachments import save_session_file
from django_ergo.conversation.chat_reply import ChatReply
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import TelegramMediaDelivery
from django_ergo.conversation.models import TelegramNotice
from django_ergo.conversation.models import ThreadMessageStatus
from django_ergo.plugins.telegram import DELIVERIES_KEY
from django_ergo.plugins.telegram import TelegramRejectedError
from django_ergo.plugins.telegram import TelegramUnrecognizedResponseError
from django_ergo.plugins.telegram import _notice_failure
from tests.test_crossbot_delegation_provenance import _answer
from tests.test_crossbot_delegation_provenance import _run
from tests.test_crossbot_delegation_provenance import _send
from tests.test_crossbot_delegation_provenance import world  # noqa: F401
from tests.test_room_reply_slot import _gateway
from tests.test_room_reply_slot import _rejected
from tests.test_room_reply_slot import _send_text
from tests.test_room_single_reply import _call
from tests.test_room_single_reply import _deliver
from tests.test_room_single_reply import _finish
from tests.test_room_single_reply import _forward
from tests.test_room_single_reply import _slot_events
from tests.test_room_single_reply import _texts
from tests.test_room_single_reply import _thread
from tests.test_room_single_reply import _turn
from tests.test_room_single_reply import qa  # noqa: F401
from tests.test_telegram_policy_trust_boundary import ADMIN_CHAT_ID
from tests.test_telegram_policy_trust_boundary import LEE_ID
from tests.test_telegram_policy_trust_boundary import QA_CHAT_ID
from tests.test_telegram_policy_trust_boundary import _msg
from tests.test_telegram_revocation_and_upload_ledger import FakeTelegram

SLOT = f"room_reply:{QA_CHAT_ID}:10"


class GatewayTelegram(FakeTelegram):
    """``FakeTelegram`` whose next sendMessage calls fail with queued errors,
    each either after the message arrived (its answer was lost) or not."""

    def __init__(self):
        super().__init__()
        self.failures: list[tuple[BaseException, bool]] = []

    async def call(self, method, **params):
        if method == "sendMessage" and self.failures:
            error, arrived = self.failures.pop(0)
            if arrived:
                self.messages.append(params)
            raise error
        return await super().call(method, **params)


@pytest.fixture
def gw(qa):  # noqa: F811
    bot, tg, room, env = qa
    tg.api = GatewayTelegram()
    return bot, tg, room, env


def _not_connected() -> urllib.error.URLError:
    return urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))


def _due_now() -> None:
    """Time passes: queued notices are ready for the sweep."""
    TelegramNotice.objects.filter(notice__in=["due", "followup_due"]).update(
        notice_retry_at=timezone.now() - timedelta(seconds=1)
    )


def _sweep(tg, times: int = 1) -> None:
    for _ in range(times):
        _due_now()
        async_to_sync(tg.sweep_notices)()


def _intake(monkeypatch, bot, tg, result, update_id=4720):
    """Lee's tagged message through durable intake (``accept``, then
    ``process``), its turn stubbed to ``result``. Returns the job and the
    stubbed model."""
    tg._username = "storytime"
    ask = AsyncMock(return_value=result)
    monkeypatch.setattr(bot, "pending_call", AsyncMock(return_value=None))
    monkeypatch.setattr(bot, "ask", ask)
    monkeypatch.setattr(tg, "_reset_connections", AsyncMock())
    update = {"update_id": update_id, "message": _msg(QA_CHAT_ID, LEE_ID)}
    job = async_to_sync(tg.accept)(update)
    assert job is not None
    async_to_sync(tg.process)(job)
    job.refresh_from_db()
    return job, ask, update


# -- P1-1: a final reply refused for now is retried by the sweep, once --------


@pytest.mark.django_db
@pytest.mark.parametrize("replies", ["auto", "tool"])
@pytest.mark.parametrize(
    "refusal",
    [lambda: _rejected(429, retry_after=3), _not_connected],
    ids=["429", "not_connected"],
)
def test_final_p1_1_refused_final_reply_is_posted_by_the_sweep_once(
    gw, monkeypatch, replies, refusal
):
    bot, tg, room, env = gw
    tg.replies = replies
    origin = _call(room, env, status=StructuredCallStatus.COMPLETED)
    result = TurnResult(
        session=room, call=origin, reply=ChatReply(text="Done: B1 crest fixed.")
    )
    tg.api.failures.append((refusal(), False))

    job, ask, update = _intake(monkeypatch, bot, tg, result)

    assert _texts(tg) == []
    assert job.status != "failed"
    origin.refresh_from_db()
    assert origin.metadata[DELIVERIES_KEY]["reply"]["state"] == "queued"
    [queued] = TelegramNotice.objects.filter(kind="room_reply_retry")
    assert queued.notice == "due"
    assert queued.text == "Done: B1 crest fixed."
    # Redelivery of the same update is deduplicated at intake.
    assert async_to_sync(tg.accept)(update) is None

    _sweep(tg, times=3)

    assert _texts(tg) == ["Done: B1 crest fixed."]
    assert tg.api.messages[0]["chat_id"] == QA_CHAT_ID
    assert ask.await_count == 1  # the model never ran again
    assert _slot_events(SLOT) == {"attempt:1", "released:1", "attempt:2", "sent:2"}
    queued.refresh_from_db()
    assert queued.notice == "sent"


@pytest.mark.django_db
def test_final_p1_1_queued_reply_rate_limited_again_still_posts_once(gw, monkeypatch):
    bot, tg, room, env = gw
    tg.replies = "auto"
    origin = _call(room, env, status=StructuredCallStatus.COMPLETED)
    result = TurnResult(session=room, call=origin, reply=ChatReply(text="Done."))
    tg.api.failures += [(_rejected(429), False), (_rejected(429), False)]

    _intake(monkeypatch, bot, tg, result)
    _sweep(tg)  # refused again: released, due again
    assert _texts(tg) == []
    _sweep(tg, times=2)

    assert _texts(tg) == ["Done."]


@pytest.mark.django_db
def test_final_p1_1_queued_reply_after_an_uncertain_send_is_never_resent(
    gw, monkeypatch
):
    bot, tg, room, env = gw
    tg.replies = "auto"
    origin = _call(room, env, status=StructuredCallStatus.COMPLETED)
    result = TurnResult(session=room, call=origin, reply=ChatReply(text="Done."))
    # Refused now; the sweep's post arrives but its answer is lost (a 502).
    tg.api.failures += [(_rejected(429), False), (_gateway(502), True)]

    _intake(monkeypatch, bot, tg, result)
    _sweep(tg, times=4)

    assert _texts(tg) == ["Done."]
    assert _slot_events(SLOT) == {"attempt:1", "released:1", "attempt:2"}


@pytest.mark.django_db
def test_final_p1_1_queued_reply_never_posts_after_the_slot_is_used(gw, monkeypatch):
    """The queue only ever retries the slot it was refused: a reply that
    posted meanwhile takes it, and the queued text settles suppressed."""
    bot, tg, room, env = gw
    tg.replies = "auto"
    origin = _call(room, env, status=StructuredCallStatus.COMPLETED)
    result = TurnResult(session=room, call=origin, reply=ChatReply(text="Done."))
    tg.api.failures.append((_rejected(429), False))
    _intake(monkeypatch, bot, tg, result)
    # Another reply of the same request took the slot meanwhile.
    second = _call(room, env)
    with _turn(second):
        _send_text(bot, room, env, "Already answered.")

    _sweep(tg, times=2)

    assert _texts(tg) == ["Already answered."]
    assert TelegramNotice.objects.get(kind="room_reply_retry").notice == "suppressed"


@pytest.mark.django_db
def test_final_p1_1_a_dm_final_reply_failure_is_unchanged(gw):
    bot, tg, room, env = gw
    tg.replies = "auto"
    dm = ConversationSession.objects.create(user=room.user, bot_name=bot.name)
    origin = _call(dm, {}, status=StructuredCallStatus.COMPLETED)
    tg.api.failures.append((_rejected(429), False))
    result = TurnResult(session=dm, call=origin, reply=ChatReply(text="hi"))
    with pytest.raises(urllib.error.HTTPError):
        async_to_sync(tg.deliver)(int(LEE_ID), result)
    assert not TelegramNotice.objects.filter(kind="room_reply_retry").exists()


# -- P1-2: an unknown outcome keeps the slot; Telegram's refusal releases it ---


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error",
    [
        lambda: _gateway(502),
        lambda: _gateway(500),
        lambda: _gateway(504),
        lambda: _rejected(408),
        lambda: TimeoutError("read timed out"),
        lambda: ConnectionResetError(104, "Connection reset by peer"),
    ],
    ids=["502", "500", "504", "408", "timeout", "reset"],
)
def test_final_p1_2_unknown_outcome_after_the_post_keeps_the_slot(gw, error):
    bot, tg, room, env = gw
    tg.replies = "tool"
    origin = _call(room, env)
    tg.api.failures.append((error(), True))  # it arrived; the answer was lost
    with _turn(origin), pytest.raises(Exception):  # noqa: B017, PT011
        _send_text(bot, room, env, "On it: B1 crest fixed.")
    _finish(origin)
    _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])
    _sweep(tg, times=2)

    assert _texts(tg) == ["On it: B1 crest fixed."]
    assert _slot_events(SLOT) == {"attempt:1"}
    origin.refresh_from_db()
    assert origin.metadata[DELIVERIES_KEY]["reply"]["state"] == "superseded"


@pytest.mark.django_db
@pytest.mark.parametrize("code", [400, 403])
def test_final_p1_2_telegram_refusal_releases_and_the_final_posts_once(gw, code):
    bot, tg, room, env = gw
    tg.replies = "tool"
    origin = _call(room, env)
    tg.api.failures.append((_rejected(code), False))
    with _turn(origin), pytest.raises(urllib.error.HTTPError):
        _send_text(bot, room, env, "On it.")
    _finish(origin)
    _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])
    _deliver(tg, origin, "Done: B1 crest fixed.", env["telegram_reply_target"])

    assert _texts(tg) == ["Done: B1 crest fixed."]
    assert _slot_events(SLOT) == {"attempt:1", "released:1", "attempt:2", "sent:2"}


def test_final_p1_2_room_send_classification():
    from django_ergo.plugins.telegram import _room_send_outcome

    assert _room_send_outcome(_rejected(429, retry_after=7)) == ("retry", 7)
    assert _room_send_outcome(_not_connected()) == ("retry", 0)
    assert _room_send_outcome(urllib.error.URLError(socket.gaierror(-2, "x"))) == (
        "retry",
        0,
    )
    assert _room_send_outcome(_rejected(400))[0] == "released"
    assert _room_send_outcome(_rejected(403))[0] == "released"
    assert (
        _room_send_outcome(TelegramRejectedError("ok: false", error_code=400))[0]
        == "released"
    )
    # The same refusal carried in an HTTP 200 body.
    assert _room_send_outcome(
        TelegramRejectedError("ok: false", error_code=429, retry_after=3)
    ) == ("retry", 3)
    for uncertain in (
        _gateway(502),
        _gateway(503),
        _rejected(408),
        _gateway(400),  # a 4xx without Telegram's own body
        TelegramRejectedError("ok: false"),  # no error_code: not provable
        TelegramRejectedError("ok: false", error_code=502),
        TelegramUnrecognizedResponseError("not Telegram's answer"),
        urllib.error.URLError(TimeoutError("timed out")),
        urllib.error.URLError(ConnectionResetError(104, "reset")),
        TimeoutError(),
        ConnectionResetError(),
    ):
        assert _room_send_outcome(uncertain)[0] == "uncertain", uncertain
    # Other sends (DMs, notices) keep their own classification.
    assert _notice_failure(_gateway(502))[0] == "retry"
    assert _notice_failure(_rejected(400))[0] == "failed"


# -- P1-3: a same-bot answer stays in its thread without its sessions ---------


def _queued_same_bot_answer(bot, tg, room, env, *, provenance: bool):
    """The origin replied; a same-bot forward's answer is queued ``due``: a
    row from before provenance was stored, or one that has it."""
    origin = _call(room, env)
    with _turn(origin):
        _send_text(bot, room, env, "Queued the B1 re-cut.")
    _finish(origin)
    thread = _thread(bot, room, "B1")
    forward = _forward(room, thread, env)
    forward.status = ThreadMessageStatus.ANSWERED
    forward.reply_text = "B1 re-cut started."
    forward.save()
    key = f"delegated_reply:{forward.pk}"
    tg.record_notice(
        key,
        env["telegram_reply_target"],
        "B1: B1 re-cut started.",
        kind="delegated_reply",
    )
    if provenance:
        row = TelegramNotice.objects.get(notice_key=key)
        row.notice_target = {
            **row.notice_target,
            "handoff": {"issuer": bot.name, "answered_by": bot.name},
        }
        row.save()
    return key, thread


@pytest.mark.django_db
@pytest.mark.parametrize("provenance", [False, True], ids=["legacy", "stored"])
@pytest.mark.parametrize("deleted", ["sender", "recipient", "thread_message"])
def test_final_p1_3_same_bot_answer_stays_kept_after_deletion(
    qa,  # noqa: F811
    provenance,
    deleted,
):
    bot, tg, room, env = qa
    key, thread = _queued_same_bot_answer(bot, tg, room, env, provenance=provenance)
    if deleted == "sender":
        room.delete()  # clears the thread message's sender
    elif deleted == "recipient":
        thread.delete()  # cascades the thread message
    else:
        from django_ergo.conversation.models import ThreadMessage

        ThreadMessage.objects.filter(pk=key.split(":", 1)[1]).delete()

    _sweep(tg, times=2)

    assert _texts(tg) == ["Queued the B1 re-cut."]
    assert TelegramNotice.objects.get(notice_key=key).notice == "kept_in_thread"


@pytest.mark.django_db
def test_final_p1_3_ads_answer_records_its_provenance_and_posts_once(world):  # noqa: F811
    """The Ads answer to the admin room is refused for now, then its sessions
    are gone before the sweep: the row itself says it is cross-bot, so it
    still posts, once (also after a lost acknowledgement)."""
    registry, storytime, ads, _devbox, tg = world
    tg.api = GatewayTelegram()
    message, _env, room = _send(storytime, ads)
    assert _run(message, registry, ads).await_count == 1
    tg.api.failures.append((_rejected(429), False))
    _answer(ads, message)
    assert tg.api.messages == []
    [row] = TelegramNotice.objects.filter(kind="delegated_reply")
    assert row.notice_target["handoff"] == {"issuer": "storytime", "answered_by": "ads"}
    message.recipient_session.delete()
    room.delete()

    tg.api.failures.append((TimeoutError("read timed out"), True))  # lost ack
    _sweep(tg, times=4)

    assert len(tg.api.messages) == 1
    assert tg.api.messages[0]["chat_id"] == ADMIN_CHAT_ID
    assert "Play shows 3 coin-pack orders." in tg.api.messages[0]["text"]


@pytest.mark.django_db
def test_final_p1_3_legacy_cross_bot_row_with_its_thread_still_posts_once(world):  # noqa: F811
    registry, storytime, ads, _devbox, tg = world
    tg.api = GatewayTelegram()
    message, _env, _room = _send(storytime, ads)
    _run(message, registry, ads)
    tg.api.failures.append((_rejected(429), False))
    _answer(ads, message)
    row = TelegramNotice.objects.get(kind="delegated_reply")
    target = dict(row.notice_target)
    target.pop("handoff", None)  # queued before provenance was stored
    row.notice_target = target
    row.save()

    _sweep(tg, times=2)

    assert len(tg.api.messages) == 1
    assert tg.api.messages[0]["chat_id"] == ADMIN_CHAT_ID


# -- P1-4: one upload per room request and asset --------------------------------


def _upload(bot, session, env, attachment_id, *, caption="", reply=False):  # noqa: PLR0913
    ctx = ToolContext(bot=bot, session=session, user=session.user, turn=dict(env))
    from django_ergo.bots.tools import FunctionToolkit

    return FunctionToolkit(bot.plugin("telegram")._tools(), ctx).execute_tool(
        "ergo_telegram_file",
        {"attachment_id": attachment_id, "caption": caption, "reply": reply},
    )


@pytest.mark.django_db
def test_final_p1_4_same_asset_with_another_caption_uploads_once(qa):  # noqa: F811
    bot, tg, room, env = qa
    render = save_session_file(
        room, "render.mp4", b"\x00\x00video", media_type="video/mp4"
    )
    origin = _call(room, env)
    with _turn(origin):
        _upload(bot, room, env, str(render.pk), caption="B1 render")
        _upload(bot, room, env, str(render.pk), caption="Here it is", reply=True)

    # The second call gets the first upload's receipt; nothing is sent again.
    assert len(tg.api.uploads) == 1
    assert TelegramMediaDelivery.objects.count() == 1


@pytest.mark.django_db
def test_final_p1_4_origin_and_room_worker_upload_the_asset_once(qa):  # noqa: F811
    bot, tg, room, env = qa
    render = save_session_file(
        room, "render.mp4", b"\x00\x00video", media_type="video/mp4"
    )
    origin = _call(room, env)
    with _turn(origin):
        _upload(bot, room, env, str(render.pk), caption="B1 render")
    _finish(origin)
    # A worker of the same request (a forwarded thread's turn), same file.
    thread = _thread(bot, room, "B1")
    forward = _forward(room, thread, env)
    worker = _call(thread, env, thread_message=str(forward.pk))
    with _turn(worker):
        async_to_sync(tg.deliver_media)(
            ToolContext(bot=bot, session=thread, user=thread.user, turn=dict(env)),
            attachment_row=render,
            caption="Please send the render once",
        )
    assert len(tg.api.uploads) == 1


@pytest.mark.django_db
def test_final_p1_4_a_worker_step_outside_a_call_reuses_the_upload(qa):  # noqa: F811
    """A worker step (no running call) under the request's sealed envelope
    sends the asset the origin already uploaded: nothing is sent again."""
    bot, tg, room, env = qa
    render = save_session_file(
        room, "render.mp4", b"\x00\x00video", media_type="video/mp4"
    )
    origin = _call(room, env)
    with _turn(origin):
        _upload(bot, room, env, str(render.pk), caption="B1 render")
    _finish(origin)
    receipt = async_to_sync(tg.deliver_media)(
        ToolContext(bot=bot, session=room, user=room.user, turn=dict(env)),
        attachment_row=render,
        caption="render done",
    )
    assert receipt["repeated"] is True
    assert len(tg.api.uploads) == 1


@pytest.mark.django_db
def test_final_p1_4_two_different_files_both_upload(qa):  # noqa: F811
    bot, tg, room, env = qa
    one = save_session_file(room, "b1.mp4", b"\x00\x00one", media_type="video/mp4")
    two = save_session_file(room, "b2.mp4", b"\x00\x00two", media_type="video/mp4")
    origin = _call(room, env)
    with _turn(origin):
        _upload(bot, room, env, str(one.pk), caption="B1")
        _upload(bot, room, env, str(two.pk), caption="B1")
    assert [u["filename"] for u in tg.api.uploads] == ["b1.mp4", "b2.mp4"]


@pytest.mark.django_db
def test_final_p1_4_a_dm_keeps_its_per_operation_identity(qa):  # noqa: F811
    bot, tg, room, _env = qa
    dm = ConversationSession.objects.create(user=room.user, bot_name=bot.name)
    tg.users = {**tg.users, str(LEE_ID): "lee"}
    target = {"chat_id": int(LEE_ID)}
    render = save_session_file(
        dm, "render.mp4", b"\x00\x00video", media_type="video/mp4"
    )
    origin = _call(dm, {})
    ctx = ToolContext(bot=bot, session=dm, user=dm.user, turn={})
    with _turn(origin):
        for caption in ("first", "first", "second"):
            async_to_sync(tg.deliver_media)(
                ctx, attachment_row=render, caption=caption, reply_target=target
            )
    # Identical retries repeat the receipt; another caption is another upload.
    assert [u.get("caption") for u in tg.api.uploads] == ["first", "second"]
    assert TelegramMediaDelivery.objects.count() == 2


@pytest.mark.django_db
def test_final_p2_auto_mode_guidance_has_no_second_room_message(tmp_path):
    from tests.test_telegram_policy_trust_boundary import _bot

    tg = _bot(tmp_path).plugin("telegram")
    for replies in ("auto", "tool"):
        tg.replies = replies
        text = tg.skill_instructions
        assert "second message" not in text
        assert "exactly one text reply" in text
