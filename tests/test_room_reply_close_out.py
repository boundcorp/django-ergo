"""The room reply rule (``bots.room_replies``): the close-out of #472
(review-reports/dj-472-final2.md, NO-GO on 7bcc25a7).

``test_close_1_*``: Telegram's refusal in an HTTP 200 body carries its
``error_code`` and ``retry_after``; a body 429 queues the final reply for the
sweep exactly as an HTTP 429 does (posted once, the model not run again).
``test_close_2_*``: an HTTP 200 body that is not Telegram's answer (no ``ok``,
not JSON) is ambiguous: the slot stays held and nothing is resent, on the
origin path and in the sweep.
``test_close_3_*``: a group room's cross-bot handoff answer whose send may
have arrived (HTTP 408 or 502) is never posted again by the sweep.
``test_close_4_*``: a requested file uploads once per room request whether it
is named by attachment id or by its local path, and an upload an earlier
build recorded under its per-operation key is honoured.

``test_close_5_*`` (review-reports/dj-472-confirm.md, NO-GO on ea633fa1): an
upload an earlier build recorded for a saved file by its attachment id (the
attachment-keyed request key, or the origin's per-operation key) is honoured
when a worker of the same request names that file by its local path.

Each fails on 7bcc25a7 (``test_close_5_*`` on ea633fa1). Synthetic only: Telegram's HTTP endpoint is a local
stub (``urlopen`` patched) or ``FakeTelegram``; no network, no model calls.
"""

from __future__ import annotations

import io
import json
import urllib.error
from urllib import request

import pytest
from asgiref.sync import async_to_sync

from django_ergo.bots.room_replies import room_request
from django_ergo.bots.room_replies import slot_state
from django_ergo.bots.runtime import TurnResult
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.attachments import save_session_file
from django_ergo.conversation.chat_reply import ChatReply
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import TelegramMediaDelivery
from django_ergo.conversation.models import TelegramNotice
from django_ergo.plugins.telegram import TelegramAPI
from django_ergo.plugins.telegram import TelegramRejectedError
from django_ergo.plugins.telegram import TelegramUnrecognizedResponseError
from django_ergo.plugins.telegram import _notice_failure
from django_ergo.plugins.telegram import _room_send_outcome
from django_ergo.plugins.telegram import _telegram_result
from tests.test_crossbot_delegation_provenance import _answer
from tests.test_crossbot_delegation_provenance import _run
from tests.test_crossbot_delegation_provenance import _send
from tests.test_crossbot_delegation_provenance import world  # noqa: F401
from tests.test_room_reply_final_review import GatewayTelegram
from tests.test_room_reply_final_review import _intake
from tests.test_room_reply_final_review import _sweep
from tests.test_room_single_reply import _call
from tests.test_room_single_reply import _deliver
from tests.test_room_single_reply import _finish
from tests.test_room_single_reply import _tools
from tests.test_room_single_reply import _turn
from tests.test_room_single_reply import qa  # noqa: F401
from tests.test_telegram_policy_trust_boundary import ADMIN_CHAT_ID


def _http_stub(monkeypatch, tg, answers):
    """Telegram's HTTP endpoint as a local stub: each sendMessage takes the
    next of ``answers`` (``(body or exception, arrived)``; ``ok: true`` once
    they run out). Returns the texts that arrived and every sendMessage."""
    posted: list[str] = []
    calls: list[dict] = []

    def urlopen(req, **_kwargs):
        if not req.full_url.endswith("/sendMessage"):
            return io.BytesIO(b'{"ok":true,"result":{"photos":[]}}')
        params = json.loads(req.data)
        calls.append(params)
        answer, arrived = (
            answers.pop(0) if answers else ({"ok": True, "result": {}}, True)
        )
        if arrived:
            posted.append(params["text"])
        if isinstance(answer, BaseException):
            raise answer
        raw = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return io.BytesIO(raw)

    monkeypatch.setattr(request, "urlopen", urlopen)
    tg.api = TelegramAPI("synthetic", base="https://mock.invalid")
    return posted, calls


GATEWAY_JSON = {"error": "upstream acknowledgement was lost"}
BODY_429 = {
    "ok": False,
    "error_code": 429,
    "description": "Too Many Requests: retry after 3",
    "parameters": {"retry_after": 3},
}


# -- 1: a refusal in the response body keeps its code and wait ---------------


def test_close_1_parser_carries_error_code_and_retry_after():
    with pytest.raises(TelegramRejectedError) as raised:
        _telegram_result("sendMessage", json.dumps(BODY_429).encode())
    assert (raised.value.error_code, raised.value.retry_after) == (429, 3)
    assert _room_send_outcome(raised.value) == ("retry", 3)
    assert _notice_failure(raised.value) == ("retry", 3)

    with pytest.raises(TelegramRejectedError) as raised:
        _telegram_result(
            "sendMessage",
            b'{"ok":false,"error_code":400,"description":"Bad Request"}',
        )
    assert (raised.value.error_code, raised.value.retry_after) == (400, 0)
    assert _room_send_outcome(raised.value) == ("released", 0)
    assert _telegram_result("getMe", b'{"ok":true,"result":{"id":1}}') == {"id": 1}


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["auto", "tool"])
def test_close_1_body_429_final_reply_is_posted_once_by_the_sweep(
    qa,  # noqa: F811
    monkeypatch,
    mode,
):
    bot, tg, room, env = qa
    tg.replies = mode
    posted, calls = _http_stub(monkeypatch, tg, [(BODY_429, False)])
    origin = _call(room, env, status=StructuredCallStatus.COMPLETED)
    result = TurnResult(
        session=room, call=origin, reply=ChatReply(text="Origin answer")
    )

    job, ask, _update = _intake(monkeypatch, bot, tg, result)
    assert posted == []
    assert TelegramNotice.objects.filter(kind="room_reply_retry").count() == 1

    _sweep(tg, times=3)

    assert posted == ["Origin answer"]
    assert len(calls) == 2
    assert job.status == "completed"
    assert ask.await_count == 1  # the model never ran again
    assert list(
        TelegramNotice.objects.filter(kind="room_reply_retry").values_list(
            "notice", flat=True
        )
    ) == ["sent"]
    assert slot_state(room_request(env))[0] == "sent"


# -- 2: a body that is not Telegram's answer is ambiguous ---------------------


def test_close_2_unrecognized_bodies_are_ambiguous():
    for raw in (
        json.dumps(GATEWAY_JSON).encode(),
        b"<html>502 Bad Gateway</html>",
        b"[]",
        b'{"ok":null}',
        b'{"ok":true}',
    ):
        with pytest.raises(TelegramUnrecognizedResponseError) as raised:
            _telegram_result("sendMessage", raw)
        assert not isinstance(raised.value, TelegramRejectedError)
        assert _room_send_outcome(raised.value) == ("uncertain", 0)
        assert _notice_failure(raised.value) == ("unsure", 0)
    # ``ok: false`` without a 4xx code proves nothing either.
    for body in ({"ok": False}, {"ok": False, "error_code": 502}):
        with pytest.raises(TelegramRejectedError) as raised:
            _telegram_result("sendMessage", json.dumps(body).encode())
        assert _room_send_outcome(raised.value) == ("uncertain", 0)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body", [GATEWAY_JSON, b"<html>bad gateway</html>"], ids=["json", "html"]
)
def test_close_2_origin_slot_stays_held_after_an_unrecognized_200(
    qa,  # noqa: F811
    monkeypatch,
    body,
):
    bot, tg, room, env = qa
    posted, calls = _http_stub(monkeypatch, tg, [(body, True)])
    origin = _call(room, env)
    with _turn(origin), pytest.raises(TelegramUnrecognizedResponseError):
        _tools(bot, room, env).execute_tool(
            "ergo_telegram_message", {"text": "First reply"}
        )
    assert slot_state(room_request(env)) == ("held", 1)
    _finish(origin)
    _deliver(tg, origin, "Final reply", env["telegram_reply_target"])

    assert posted == ["First reply"]
    assert len(calls) == 1


@pytest.mark.django_db
def test_close_2_sweep_never_resends_after_an_unrecognized_200(
    qa,  # noqa: F811
    monkeypatch,
):
    bot, tg, room, env = qa
    tg.replies = "auto"
    posted, calls = _http_stub(
        monkeypatch,
        tg,
        [
            (urllib.error.HTTPError("https://x", 429, "rate", {}, None), False),
            (GATEWAY_JSON, True),
        ],
    )
    origin = _call(room, env, status=StructuredCallStatus.COMPLETED)
    result = TurnResult(
        session=room, call=origin, reply=ChatReply(text="Origin answer")
    )
    _intake(monkeypatch, bot, tg, result)

    _sweep(tg, times=4)

    assert posted == ["Origin answer"]
    assert len(calls) == 2
    assert slot_state(room_request(env)) == ("held", 2)


# -- 3: a group handoff answer that may have arrived is not resent ------------


@pytest.mark.django_db
@pytest.mark.parametrize("status", [408, 502])
def test_close_3_lost_gateway_ack_on_the_ads_answer_posts_once(
    world,  # noqa: F811
    status,
):
    registry, storytime, ads, _, tg = world
    tg.api = GatewayTelegram()
    message, _, _ = _send(storytime, ads)
    assert _run(message, registry, ads).await_count == 1
    tg.api.failures.append(
        (urllib.error.HTTPError("https://x", status, "lost ack", {}, None), True)
    )
    _answer(ads, message)
    assert [m["chat_id"] for m in tg.api.messages] == [ADMIN_CHAT_ID]

    _sweep(tg, times=4)

    assert len(tg.api.messages) == 1
    [row] = TelegramNotice.objects.filter(kind="delegated_reply")
    assert row.notice in ("unconfirmed", "suppressed")


@pytest.mark.django_db
def test_close_3_a_refused_ads_answer_is_still_posted_by_the_sweep(
    world,  # noqa: F811
):
    """Control: Telegram's own refusal (nothing posted) is retried, once."""
    registry, storytime, ads, _, tg = world
    tg.api = GatewayTelegram()
    message, _, _ = _send(storytime, ads)
    _run(message, registry, ads)
    tg.api.failures.append(
        (TelegramRejectedError("Too Many Requests", error_code=429), False)
    )
    _answer(ads, message)
    assert tg.api.messages == []

    _sweep(tg, times=4)

    assert [m["chat_id"] for m in tg.api.messages] == [ADMIN_CHAT_ID]
    [row] = TelegramNotice.objects.filter(kind="delegated_reply")
    assert row.notice == "sent"


# -- 4: one upload per requested asset, however it is named or recorded -------


@pytest.mark.django_db
def test_close_4_local_path_of_the_saved_file_reuses_the_upload(qa):  # noqa: F811
    bot, tg, room, env = qa
    asset = save_session_file(
        room, "render.mp4", b"synthetic render", media_type="video/mp4"
    )
    with _turn(_call(room, env)):
        _tools(bot, room, env).execute_tool(
            "ergo_telegram_file",
            {"attachment_id": str(asset.pk), "caption": "From the origin"},
        )
    # A worker of the same request, outside a call, names the file by path.
    ctx = ToolContext(bot=bot, session=room, user=room.user, turn=dict(env))
    receipt = async_to_sync(tg.deliver_media)(
        ctx, file_path=asset.file.path, caption="From the worker"
    )

    assert len(tg.api.uploads) == 1
    assert receipt["repeated"] is True
    assert TelegramMediaDelivery.objects.count() == 1


@pytest.mark.django_db
def test_close_4_an_upload_recorded_by_the_previous_build_is_honoured(
    qa,  # noqa: F811
    monkeypatch,
):
    bot, tg, room, env = qa
    asset = save_session_file(
        room, "render.mp4", b"synthetic render", media_type="video/mp4"
    )
    args = {"attachment_id": str(asset.pk), "caption": "Requested render"}
    with _turn(_call(room, env)):
        with monkeypatch.context() as previous_build:
            # Before #472 every upload used its per-operation key.
            previous_build.setattr(tg, "_room_media_scope", lambda *_a, **_k: "")
            first = _tools(bot, room, env).execute_tool("ergo_telegram_file", args)
        [old_key] = TelegramMediaDelivery.objects.values_list(
            "operation_key", flat=True
        )
        second = _tools(bot, room, env).execute_tool("ergo_telegram_file", args)

    assert len(tg.api.uploads) == 1
    assert first == second
    assert list(
        TelegramMediaDelivery.objects.values_list("operation_key", "state")
    ) == [(old_key, "sent")]


@pytest.mark.django_db
def test_close_4_an_uncertain_previous_build_upload_is_not_resent(
    qa,  # noqa: F811
    monkeypatch,
):
    bot, tg, room, env = qa
    asset = save_session_file(
        room, "render.mp4", b"synthetic render", media_type="video/mp4"
    )
    args = {"attachment_id": str(asset.pk), "caption": "Requested render"}
    with _turn(_call(room, env)):
        with monkeypatch.context() as previous_build:
            previous_build.setattr(tg, "_room_media_scope", lambda *_a, **_k: "")
            _tools(bot, room, env).execute_tool("ergo_telegram_file", args)
        TelegramMediaDelivery.objects.update(state="uncertain")
        with pytest.raises(RuntimeError):
            _tools(bot, room, env).execute_tool("ergo_telegram_file", args)

    assert len(tg.api.uploads) == 1
    assert TelegramMediaDelivery.objects.count() == 1


# -- 5: a saved file the previous build keyed by attachment id, now by path ---


def _worker_sends_by_path(bot, tg, room, env, asset):
    """A worker of the same request, outside a call, names the file by path."""
    ctx = ToolContext(bot=bot, session=room, user=room.user, turn=dict(env))
    return async_to_sync(tg.deliver_media)(
        ctx, file_path=asset.file.path, caption="From the worker"
    )


@pytest.mark.django_db
def test_close_5_attachment_keyed_request_upload_is_honoured_by_path(
    qa,  # noqa: F811
    monkeypatch,
):
    bot, tg, room, env = qa
    asset = save_session_file(
        room, "render.mp4", b"synthetic render", media_type="video/mp4"
    )
    new_key = tg._media_operation_key

    def attachment_keyed(*args, **kwargs):
        # d7d8104a keyed a request's upload by the attachment's id.
        if kwargs.get("room_scope"):
            kwargs["asset"] = f"attachment:{asset.pk}"
        return new_key(*args, **kwargs)

    with _turn(_call(room, env)), monkeypatch.context() as previous_build:
        previous_build.setattr(tg, "_media_operation_key", attachment_keyed)
        _tools(bot, room, env).execute_tool(
            "ergo_telegram_file",
            {"attachment_id": str(asset.pk), "caption": "From the origin"},
        )
    [old_key] = TelegramMediaDelivery.objects.values_list("operation_key", flat=True)

    receipt = _worker_sends_by_path(bot, tg, room, env, asset)

    assert len(tg.api.uploads) == 1
    assert receipt["repeated"] is True
    assert receipt["operation_key"] == old_key
    assert list(
        TelegramMediaDelivery.objects.values_list("operation_key", "state")
    ) == [(old_key, "sent")]


@pytest.mark.django_db
def test_close_5_per_operation_upload_of_the_request_is_honoured_by_path(
    qa,  # noqa: F811
    monkeypatch,
):
    bot, tg, room, env = qa
    asset = save_session_file(
        room, "render.mp4", b"synthetic render", media_type="video/mp4"
    )
    with _turn(_call(room, env)), monkeypatch.context() as previous_build:
        # Before #472 every upload used its per-operation key (the origin
        # call and its caption: the worker can't recompute it).
        previous_build.setattr(tg, "_room_media_scope", lambda *_a, **_k: "")
        _tools(bot, room, env).execute_tool(
            "ergo_telegram_file",
            {"attachment_id": str(asset.pk), "caption": "From the origin"},
        )
    [old_key] = TelegramMediaDelivery.objects.values_list("operation_key", flat=True)

    receipt = _worker_sends_by_path(bot, tg, room, env, asset)

    assert len(tg.api.uploads) == 1
    assert receipt["repeated"] is True
    assert receipt["operation_key"] == old_key
    assert list(
        TelegramMediaDelivery.objects.values_list("operation_key", "state")
    ) == [(old_key, "sent")]
