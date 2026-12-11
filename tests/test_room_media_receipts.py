"""A room upload's durable receipt (review-reports/dj-472-confirm2.md, NO-GO on
daf75619).

Each ``TelegramMediaDelivery`` row records the room request it was made for
(``room_request``) and the bytes it sent (``content_sha256``). A confirmed
upload is reused only for the same bytes: a revised file at the same saved
path, or under the same attachment id, uploads again. The same bytes for the
same request are found from those columns, so the receipt survives the
conversation's sent-message history rolling over (``KEEP_SENT``); the same
bytes for another request upload. A row recorded before 0072 (both columns
NULL) keeps the earlier lookups, with its receipt's hash checked when it has
one.

Each fails on daf75619. Synthetic only: ``FakeTelegram``, no network, no model
calls.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from asgiref.sync import async_to_sync

from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.attachments import save_session_file
from django_ergo.conversation.models import TelegramMediaDelivery
from django_ergo.plugins.telegram import KEEP_SENT
from django_ergo.plugins.telegram import TelegramDeliveryUncertainError
from tests.test_room_single_reply import _call
from tests.test_room_single_reply import _tools
from tests.test_room_single_reply import _turn
from tests.test_room_single_reply import qa  # noqa: F401
from tests.test_telegram_policy_trust_boundary import LEE_ID
from tests.test_telegram_policy_trust_boundary import _msg


def _save(room, data=b"synthetic render"):
    return save_session_file(room, "render.mp4", data, media_type="video/mp4")


def _origin(bot, tg, room, env, asset, monkeypatch, *, key="attachment"):  # noqa: PLR0913
    """The request's origin call sends the saved file by attachment id, its
    row keyed as an earlier build keyed it: by the attachment's id
    (``attachment``) or by the call's per-operation key (``operation``)."""
    new_key = tg._media_operation_key

    def earlier_key(*args, **kwargs):
        if kwargs.get("room_scope"):
            if key == "attachment":
                kwargs["asset"] = f"attachment:{asset.pk}"
            else:
                kwargs = {}
        return new_key(*args, **kwargs)

    with _turn(_call(room, env)), monkeypatch.context() as earlier:
        earlier.setattr(tg, "_media_operation_key", earlier_key)
        _tools(bot, room, env).execute_tool(
            "ergo_telegram_file",
            {"attachment_id": str(asset.pk), "caption": "From the origin"},
        )
    return TelegramMediaDelivery.objects.get()


def _worker(bot, tg, room, env, **media):
    """A worker of the request, outside a call."""
    ctx = ToolContext(bot=bot, session=room, user=room.user, turn=dict(env))
    return async_to_sync(tg.deliver_media)(ctx, caption="From the worker", **media)


def _request_scope(tg, env):
    return tg._media_request_scope(None, env["telegram_reply_target"]["chat_id"], env)


@pytest.mark.django_db
@pytest.mark.parametrize("named_by", ["path", "attachment"])
def test_revised_bytes_at_the_same_saved_file_upload(
    qa,  # noqa: F811
    monkeypatch,
    named_by,
):
    bot, tg, room, env = qa
    asset = _save(room)
    old = _origin(bot, tg, room, env, asset, monkeypatch)
    assert old.state == "sent"
    Path(asset.file.path).write_bytes(b"revised synthetic render")

    media = (
        {"file_path": asset.file.path}
        if named_by == "path"
        else {"attachment_id": str(asset.pk)}
    )
    receipt = _worker(bot, tg, room, env, **media)

    assert len(tg.api.uploads) == 2
    assert receipt["repeated"] is False
    assert receipt["operation_key"] != old.operation_key
    new = TelegramMediaDelivery.objects.get(operation_key=receipt["operation_key"])
    assert new.state == "sent"
    assert new.content_sha256 == receipt["source_sha256"] != old.content_sha256
    assert new.room_request == old.room_request == _request_scope(tg, env)


@pytest.mark.django_db
def test_identical_bytes_reuse_the_receipt_after_sent_history_rolls_over(
    qa,  # noqa: F811
    monkeypatch,
):
    bot, tg, room, env = qa
    target = env["telegram_reply_target"]
    asset = _save(room)
    # Keyed per operation (the origin call and its caption): the worker can't
    # recompute that key, so only the row's provenance links the two.
    old = _origin(bot, tg, room, env, asset, monkeypatch, key="operation")
    assert old.room_request == _request_scope(tg, env)
    assert old.content_sha256 == old.receipt["source_sha256"]
    for _ in range(KEEP_SENT + 5):
        sent = async_to_sync(tg.api.call)(
            "sendMessage", chat_id=target["chat_id"], text="Later synthetic reply"
        )
        tg.sent_note(room, target, sent, "text")
    assert all(n["message_id"] != old.message_id for n in tg.sent_messages(room))

    receipt = _worker(bot, tg, room, env, file_path=asset.file.path)

    assert len(tg.api.uploads) == 1
    assert receipt["repeated"] is True
    assert receipt["operation_key"] == old.operation_key
    assert list(TelegramMediaDelivery.objects.values_list("state", flat=True)) == [
        "sent"
    ]


@pytest.mark.django_db
def test_identical_bytes_for_another_room_request_upload(
    qa,  # noqa: F811
    monkeypatch,
):
    bot, tg, room, env = qa
    asset = _save(room)
    first = _origin(bot, tg, room, env, asset, monkeypatch, key="operation")
    message = {**_msg(env["telegram_reply_target"]["chat_id"], LEE_ID)}
    message["message_id"] = 11
    room_cfg = tg.rooms["qa"]
    later = {
        "telegram_actor": tg.actor_envelope_for(message, room=room_cfg),
        "telegram_reply_target": tg.reply_target_for_message(message, room=room_cfg),
    }

    receipt = _worker(bot, tg, room, later, file_path=asset.file.path)

    assert len(tg.api.uploads) == 2
    assert receipt["repeated"] is False
    second = TelegramMediaDelivery.objects.get(operation_key=receipt["operation_key"])
    assert second.content_sha256 == first.content_sha256
    assert second.room_request == _request_scope(tg, later) != first.room_request


@pytest.mark.django_db
@pytest.mark.parametrize("bytes_", ["same", "revised"])
def test_a_row_recorded_before_0072_keeps_its_earlier_lookups(
    qa,  # noqa: F811
    monkeypatch,
    bytes_,
):
    bot, tg, room, env = qa
    asset = _save(room)
    old = _origin(bot, tg, room, env, asset, monkeypatch)
    TelegramMediaDelivery.objects.update(room_request=None, content_sha256=None)
    if bytes_ == "revised":
        Path(asset.file.path).write_bytes(b"revised synthetic render")

    receipt = _worker(bot, tg, room, env, file_path=asset.file.path)

    old.refresh_from_db()
    assert (old.room_request, old.content_sha256) == (None, None)
    if bytes_ == "same":
        # The attachment-keyed alias, its receipt of these bytes: reused.
        assert len(tg.api.uploads) == 1
        assert receipt["repeated"] is True
        assert receipt["operation_key"] == old.operation_key
    else:
        # Its receipt's hash is known and differs: another asset.
        assert len(tg.api.uploads) == 2
        assert receipt["repeated"] is False
        assert TelegramMediaDelivery.objects.count() == 2


@pytest.mark.django_db
def test_an_unconfirmed_row_recorded_before_0072_is_still_not_resent(
    qa,  # noqa: F811
    monkeypatch,
):
    bot, tg, room, env = qa
    asset = _save(room)
    _origin(bot, tg, room, env, asset, monkeypatch)
    TelegramMediaDelivery.objects.update(
        state="uncertain",
        message_id=None,
        receipt={},
        room_request=None,
        content_sha256=None,
    )

    # Named by its attachment id, its bytes unknown: uncertain, as before.
    with pytest.raises(TelegramDeliveryUncertainError):
        _worker(bot, tg, room, env, attachment_id=str(asset.pk))
    assert len(tg.api.uploads) == 1

    # Matched only by its saved path (the file was revised), never suppressed.
    Path(asset.file.path).write_bytes(b"revised synthetic render")
    receipt = _worker(bot, tg, room, env, file_path=asset.file.path)
    assert len(tg.api.uploads) == 2
    assert receipt["repeated"] is False


# review-reports/dj-472-confirm3.md (NO-GO on 140e4e0c): each below fails on
# 140e4e0c.


@pytest.mark.django_db
@pytest.mark.parametrize("state", ["uncertain", "sending"])
def test_an_unconfirmed_upload_stands_only_for_its_own_forum_topic(
    qa,  # noqa: F811
    state,
):
    """A row with no receipt is compared by the topic of the target it was
    claimed for, so it never suppresses the same request's upload of the
    same bytes to another topic, and still suppresses its own."""
    bot, tg, room, env = qa
    asset = _save(room)
    target = env["telegram_reply_target"]
    topic = {**target, "is_topic_message": True, "message_thread_id": 44}
    other = {**target, "is_topic_message": True, "message_thread_id": 45}

    async def lost_ack():
        raise TimeoutError  # a synthetic lost upload acknowledgement

    tg.api.upload_behavior = lost_ack
    with pytest.raises(TelegramDeliveryUncertainError):
        _worker(bot, tg, room, env, file_path=asset.file.path, reply_target=topic)
    first = TelegramMediaDelivery.objects.get()
    assert first.receipt == {}
    assert first.room_request == _request_scope(tg, env)
    if state == "sending":
        TelegramMediaDelivery.objects.update(state="sending", reason="")
    tg.api.upload_behavior = None

    receipt = _worker(bot, tg, room, env, file_path=asset.file.path, reply_target=other)

    assert receipt["repeated"] is False
    assert receipt["message_thread_id"] == 45
    assert [u["message_thread_id"] for u in tg.api.uploads] == [44, 45]
    second = TelegramMediaDelivery.objects.get(operation_key=receipt["operation_key"])
    assert second.room_request == first.room_request
    assert second.content_sha256 == first.content_sha256

    # Its own topic is still held: never uploaded again there.
    with pytest.raises(TelegramDeliveryUncertainError):
        _worker(bot, tg, room, env, file_path=asset.file.path, reply_target=topic)
    assert len(tg.api.uploads) == 2


@pytest.mark.django_db
def test_an_unconfirmed_row_before_0072_does_not_hold_revised_bytes_by_id(
    qa,  # noqa: F811
    monkeypatch,
):
    """The attachment named by id was revised since it was saved (its
    recorded hash is not these bytes'): an earlier build's row keyed by its id,
    of unknown bytes, does not stand for them."""
    bot, tg, room, env = qa
    asset = _save(room)
    _origin(bot, tg, room, env, asset, monkeypatch)
    TelegramMediaDelivery.objects.update(
        state="uncertain",
        message_id=None,
        receipt={},
        room_request=None,
        content_sha256=None,
    )
    Path(asset.file.path).write_bytes(b"revised synthetic render")

    receipt = _worker(bot, tg, room, env, attachment_id=str(asset.pk))

    assert receipt["repeated"] is False
    assert len(tg.api.uploads) == 2
