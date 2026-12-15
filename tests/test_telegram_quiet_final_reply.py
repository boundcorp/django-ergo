"""Deterministic quiet delivery for Telegram group rooms (``replies: tool``)
and closing the reply after a delivered file in any mode.

Exercises the real durable intake (``accept`` -> ``process``), turn execution
(stubbed model, real tool dispatch), ``deliver``, ``deliver_media``, and
``after_turn`` against a fake Telegram transport with zero network calls.
"""

from __future__ import annotations

import textwrap
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model

from django_ergo.bots.room_replies import room_request
from django_ergo.bots.room_replies import slot_state
from django_ergo.bots.runtime import TurnResult
from django_ergo.conversation.attachments import save_session_file
from django_ergo.conversation.chat_reply import ChatReply
from django_ergo.conversation.models import ConversationAttachment
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import ThreadMessage
from django_ergo.plugins.telegram import DELIVERIES_KEY
from tests.test_bot_plugins import FakeTelegram
from tests.test_bot_plugins import claude_tool
from tests.test_bot_plugins import make_bot
from tests.test_bot_plugins import say

User = get_user_model()

QUIET_CHAT = -1005632426809
LEE_ID = 1001
GABE_ID = 3003


class RecordingTelegram(FakeTelegram):
    """Fake Telegram transport recording both text sends and media uploads."""

    def __init__(self):
        super().__init__()
        self.uploads: list[dict] = []

    async def call(self, method, **params):
        if method == "getMe":
            self.calls.append((method, params))
            return {"id": 4242, "username": "StorytimeBot"}
        return await super().call(method, **params)

    async def upload(self, method, field, filename, media_type, data, **params):
        msg_id = 7000 + len(self.uploads) + 1
        self.uploads.append(
            {
                "method": method,
                "field": field,
                "filename": filename,
                "media_type": media_type,
                "data": data,
                "params": params,
                "message_id": msg_id,
            }
        )
        return {"message_id": msg_id, "chat": {"id": params["chat_id"]}}


CUSTOM_DELIVER_TOOLS = textwrap.dedent(
    """
    from asgiref.sync import async_to_sync
    from django_ergo.bots import bot_tool

    @bot_tool(takes_context=True)
    def deliver_custom_artifact(ctx, attachment_id: str, caption: str = "") -> str:
        plugin = ctx.bot.plugin("telegram")
        receipt = async_to_sync(plugin.deliver_media)(
            ctx,
            attachment_id=attachment_id,
            caption=caption,
        )
        return f"delivered:{receipt['sent_message_id']}"
    """
)


def _room_yaml(*, replies: str = "tool", with_policy: bool = True) -> str:
    policy_block = (
        """
    policy:
      version: "2026-12-15.1"
      super_admin_roles: [super_admin]
      non_super_admin_skills: [attachments, telegram, pantry]
      review_exempt_tools: [ergo_telegram_message, ergo_telegram_file, deliver_custom_artifact]
      reviewer:
        model: claude/small
        timeout: 15
      roles:
        super_admin: Full authority.
        writer: QA collaborator.
"""
        if with_policy
        else ""
    )
    return f"""
name: quiet_test
tools: [tools/pantry.py]
chats:
  main:
    skills: [attachments, telegram, pantry]
plugins:
  - name: attachments
  - name: telegram
    token_env: TEST_TELEGRAM_TOKEN
    owner: lee
    replies: {replies}
    notify_delegations: false
    users:
      {LEE_ID}: {{username: lee, role: super_admin, label: Lee}}
      {GABE_ID}: {{role: writer, label: Gabe}}
    rooms:
      qa:
        chat_id: {QUIET_CHAT}
        title: "Telegram: Quiet QA"
        passive_capture: true
        respond_to: {{roles: [super_admin, writer], messages: tags}}
        non_super_admin_skills: [attachments, telegram, pantry]
{policy_block}
"""


def _build_room_bot(
    tmp_path, *responses, replies: str = "tool", with_policy: bool = True
):
    bot, engine = make_bot(
        tmp_path,
        *responses,
        yaml_text=_room_yaml(replies=replies, with_policy=with_policy),
        tools=CUSTOM_DELIVER_TOOLS,
    )
    plugin = bot.plugin("telegram")
    plugin.api = RecordingTelegram()
    return bot, engine, plugin


def _intake(plugin, update: dict):
    """Run an update through the real durable accept -> process intake path."""
    job = async_to_sync(plugin.accept)(update)
    assert job is not None
    async_to_sync(plugin.process)(job)
    job.refresh_from_db()
    return job


def _group_update(
    update_id: int,
    *,
    text: str | None = None,
    sender_id: int = LEE_ID,
    message_id: int | None = None,
    extra_message: dict | None = None,
) -> dict:
    msg: dict = {
        "message_id": message_id or (100 + update_id),
        "chat": {"id": QUIET_CHAT, "type": "supergroup", "title": "Quiet QA"},
        "from": {"id": sender_id, "is_bot": False, "first_name": "Sender"},
    }
    if text is not None:
        msg["text"] = text
    if extra_message:
        msg.update(extra_message)
    return {"update_id": update_id, "message": msg}


def _dm_update(
    update_id: int,
    *,
    text: str,
    sender_id: int = LEE_ID,
    message_id: int | None = None,
) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id or (200 + update_id),
            "chat": {"id": sender_id, "type": "private", "first_name": "Lee"},
            "from": {"id": sender_id, "is_bot": False, "first_name": "Lee"},
            "text": text,
        },
    }


# -- 1 & 2: Passive untagged text & passive file -> 0 sends ------------------


@pytest.mark.django_db
def test_passive_untagged_text_and_file_post_nothing(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path / "media"
    User.objects.create(username="lee", is_superuser=True)
    _bot, engine, plugin = _build_room_bot(
        tmp_path, say("Should never run."), replies="tool"
    )

    _intake(
        plugin,
        _group_update(1, text="just chatting about episode 1", sender_id=GABE_ID),
    )
    _intake(
        plugin,
        _group_update(
            2,
            sender_id=GABE_ID,
            extra_message={
                "caption": "reference screenshot",
                "document": {
                    "file_id": "doc-passive-1",
                    "file_name": "ref.png",
                    "mime_type": "image/png",
                },
            },
        ),
    )

    assert len(plugin.api.sent()) == 0
    assert len(plugin.api.uploads) == 0
    assert len(engine._client.calls) == 0
    assert ConversationAttachment.objects.filter(filename="ref.png").exists()


# -- 3: Tagged routine turn with final text "Done." / "Got it." -> 0 sends ---


@pytest.mark.django_db
@pytest.mark.parametrize("final_text", ["Done.", "Got it."])
def test_quiet_room_tagged_final_text_does_not_auto_post(tmp_path, final_text):
    User.objects.create(username="lee", is_superuser=True)
    _bot, engine, plugin = _build_room_bot(tmp_path, say(final_text), replies="tool")

    job = _intake(
        plugin,
        _group_update(10, text="@StorytimeBot log this note", sender_id=GABE_ID),
    )

    assert job.status == "completed"
    assert len(engine._client.calls) == 1
    assert len(plugin.api.sent()) == 0
    assert len(plugin.api.uploads) == 0
    # The final text is still recorded internally in the session transcript.
    call = StructuredCall.objects.order_by("-created_at").first()
    assert call is not None
    assert call.status == StructuredCallStatus.COMPLETED


# -- 4: Tagged turn calling ergo_telegram_message -> exactly 1 send ----------


@pytest.mark.django_db
def test_quiet_room_explicit_message_tool_posts_exactly_once(tmp_path):
    User.objects.create(username="lee", is_superuser=True)
    _bot, _engine, plugin = _build_room_bot(
        tmp_path,
        claude_tool(
            "ergo_telegram_message",
            {"text": "B1 cut is 42 seconds long.", "reply": True},
            tool_id="msg1",
        ),
        say("Done."),
        replies="tool",
    )

    job = _intake(
        plugin,
        _group_update(11, text="@StorytimeBot how long is B1?", sender_id=GABE_ID),
    )

    assert job.status == "completed"
    assert [m["text"] for m in plugin.api.sent()] == ["B1 cut is 42 seconds long."]
    assert plugin.api.sent()[0]["chat_id"] == QUIET_CHAT
    assert len(plugin.api.uploads) == 0


# -- 5: Requested file + final text "Attached." -> file only, 0 text ---------


@pytest.mark.django_db
@pytest.mark.parametrize("replies", ["tool", "auto"])
@pytest.mark.parametrize(
    "tool_name",
    ["ergo_telegram_file", "deliver_custom_artifact"],
)
def test_requested_file_plus_final_text_sends_file_only(
    tmp_path, settings, replies, tool_name
):
    """Both ``ergo_telegram_file`` and direct ``deliver_media`` callers close
    the reply in both ``tool`` and ``auto`` modes so trailing commentary text
    like ``"Attached."`` never posts."""
    settings.MEDIA_ROOT = tmp_path / "media"
    User.objects.create(username="lee", is_superuser=True)
    bot, _engine, plugin = _build_room_bot(
        tmp_path,
        say("unused"),
        replies=replies,
    )
    qa_session = async_to_sync(plugin.session_for)(
        {"id": LEE_ID}, {"id": QUIET_CHAT, "type": "supergroup"}
    )
    cut = save_session_file(
        qa_session, "b1-cut.mp4", b"\x00\x00\x00\x18ftypmp42", media_type="video/mp4"
    )
    # Re-create with the attachment ID ready for the stubbed tool call.
    bot, _engine, plugin = _build_room_bot(
        tmp_path / f"{replies}-{tool_name}",
        claude_tool(
            tool_name,
            {"attachment_id": str(cut.id), "caption": "B1 cut"},
            tool_id="file1",
        ),
        say("Attached."),
        replies=replies,
    )

    job = _intake(
        plugin,
        _group_update(
            20,
            text="@StorytimeBot send the B1 cut",
            sender_id=LEE_ID,
            message_id=220,
        ),
    )

    assert job.status == "completed"
    assert len(plugin.api.uploads) == 1
    assert plugin.api.uploads[0]["filename"] == "b1-cut.mp4"
    assert plugin.api.uploads[0]["params"]["chat_id"] == QUIET_CHAT
    assert len(plugin.api.sent()) == 0

    call = (
        StructuredCall.objects.filter(session=qa_session)
        .order_by("-created_at")
        .first()
    )
    assert call is not None
    # deliver_media recorded call_id in telegram_sent AND closed the room reply slot.
    sent_entries = plugin.sent_messages(qa_session)
    assert any(
        entry.get("call_id") == str(call.pk) and entry.get("kind") == "video"
        for entry in sent_entries
    )
    req = room_request(call.metadata)
    assert req is not None
    assert slot_state(req)[0] == "sent"
    if replies == "auto":
        assert call.metadata[DELIVERIES_KEY]["reply"]["state"] == "superseded"


@pytest.mark.django_db
@pytest.mark.parametrize("replies", ["tool", "auto"])
def test_multiple_requested_files_all_deliver_and_suppress_final_text(
    tmp_path, settings, replies
):
    """Closing the reply slot after the first file never blocks additional
    requested files in the same turn, while still suppressing trailing text."""
    settings.MEDIA_ROOT = tmp_path / "media"
    User.objects.create(username="lee", is_superuser=True)
    _bot, _engine, plugin0 = _build_room_bot(
        tmp_path / "seed", say("x"), replies=replies
    )
    qa_session = async_to_sync(plugin0.session_for)(
        {"id": LEE_ID}, {"id": QUIET_CHAT, "type": "supergroup"}
    )
    f1 = save_session_file(
        qa_session, "frame1.png", b"\x89PNGone", media_type="image/png"
    )
    f2 = save_session_file(
        qa_session, "frame2.png", b"\x89PNGtwo", media_type="image/png"
    )

    _bot, _engine, plugin = _build_room_bot(
        tmp_path / f"multi-{replies}",
        claude_tool("ergo_telegram_file", {"attachment_id": str(f1.id)}, tool_id="f1"),
        claude_tool("ergo_telegram_file", {"attachment_id": str(f2.id)}, tool_id="f2"),
        say("Attached both."),
        replies=replies,
    )

    _intake(
        plugin,
        _group_update(21, text="@StorytimeBot send both frames", sender_id=LEE_ID),
    )

    assert [u["filename"] for u in plugin.api.uploads] == ["frame1.png", "frame2.png"]
    assert len(plugin.api.sent()) == 0


# -- 6: Background job completion in a quiet room -> 0 sends -----------------


@pytest.mark.django_db
def test_background_job_completion_in_quiet_room_posts_nothing(tmp_path):
    lee = User.objects.create(username="lee", is_superuser=True)
    bot, _engine, plugin = _build_room_bot(tmp_path, say("ok"), replies="tool")
    qa = ConversationSession.objects.create(
        user=lee,
        bot_name=bot.name,
        engine_type="claude",
        status="active",
        metadata={"telegram_room": "qa", "telegram_chat_id": QUIET_CHAT},
    )
    reply_target = {
        "schema_version": 1,
        "channel": "telegram",
        "bot_name": bot.name,
        "room_id": "qa",
        "chat_id": QUIET_CHAT,
        "source_chat_id": QUIET_CHAT,
        "title": "Telegram: Quiet QA",
        "message_id": 42,
        "is_topic_message": False,
        "message_thread_id": None,
        "reply_threading": True,
    }

    # (a) Worker completion without telegram_actor (plain background job).
    tm_done = ThreadMessage.objects.create(
        sender_session=None,
        recipient_session=qa,
        text="Worker finished",
        metadata={"worker_finished": True, "telegram_reply_target": reply_target},
    )
    call_done = StructuredCall.objects.create(
        session=qa,
        kind="chat_reply",
        status=StructuredCallStatus.COMPLETED,
        metadata={
            "thread_message": str(tm_done.pk),
            "telegram_reply_target": reply_target,
        },
    )
    async_to_sync(plugin.after_turn)(
        qa,
        "",
        TurnResult(
            session=qa,
            call=call_done,
            reply=SimpleNamespace(text="Job complete.", attachments=[], suggestions=[]),
        ),
    )

    # (b) Worker progress update in a quiet room.
    tm_upd = ThreadMessage.objects.create(
        sender_session=None,
        recipient_session=qa,
        text="Worker update",
        metadata={
            "worker": "w-1",
            "update": True,
            "telegram_reply_target": reply_target,
        },
    )
    call_upd = StructuredCall.objects.create(
        session=qa,
        kind="chat_reply",
        status=StructuredCallStatus.COMPLETED,
        metadata={
            "thread_message": str(tm_upd.pk),
            "telegram_reply_target": reply_target,
        },
    )
    async_to_sync(plugin.after_turn)(
        qa,
        "",
        TurnResult(
            session=qa,
            call=call_upd,
            reply=SimpleNamespace(text="50% done.", attachments=[], suggestions=[]),
        ),
    )

    # (c) Turn error with partial text in a quiet room stays internal.
    call_err = StructuredCall.objects.create(
        session=qa,
        kind="chat_reply",
        status=StructuredCallStatus.FAILED,
        error="ffmpeg exit 1",
        metadata={
            "thread_message": str(tm_done.pk),
            "telegram_reply_target": reply_target,
        },
    )
    async_to_sync(plugin.after_turn)(
        qa,
        "",
        TurnResult(
            session=qa,
            call=call_err,
            reply=ChatReply(text="Partial text before crash."),
        ),
    )

    assert len(plugin.api.sent()) == 0
    assert len(plugin.api.uploads) == 0


# -- 7: Non-quiet bot (replies: auto) -> unchanged from 3f8db7fc -------------


@pytest.mark.django_db
def test_non_quiet_bot_in_group_room_still_auto_posts_final_text(tmp_path):
    User.objects.create(username="lee", is_superuser=True)
    _bot, _engine, plugin = _build_room_bot(tmp_path, say("Done."), replies="auto")

    job = _intake(
        plugin,
        _group_update(30, text="@StorytimeBot status?", sender_id=LEE_ID),
    )

    assert job.status == "completed"
    assert [m["text"] for m in plugin.api.sent()] == ["Done."]
    assert plugin.api.sent()[0]["chat_id"] == QUIET_CHAT


# -- 8: DMs -> unchanged from 3f8db7fc ---------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("replies", "with_policy", "expected"),
    [
        ("auto", True, ["Hello Lee!"]),
        ("auto", False, ["Hello Lee!"]),
        ("tool", True, ["Hello Lee!"]),
        ("tool", False, []),
    ],
)
def test_dm_behavior_unchanged_from_3f8db7fc(tmp_path, replies, with_policy, expected):
    User.objects.create(username="lee", is_superuser=True)
    _bot, _engine, plugin = _build_room_bot(
        tmp_path,
        say("Hello Lee!"),
        replies=replies,
        with_policy=with_policy,
    )

    job = _intake(plugin, _dm_update(40, text="hi", sender_id=LEE_ID))

    assert job.status == "completed"
    assert [m["text"] for m in plugin.api.sent()] == expected


@pytest.mark.django_db
def test_dm_file_delivery_suppresses_trailing_commentary_in_auto_mode(
    tmp_path, settings
):
    settings.MEDIA_ROOT = tmp_path / "media"
    lee = User.objects.create(username="lee", is_superuser=True)
    bot0, _engine0, _plugin0 = _build_room_bot(
        tmp_path / "seed", say("x"), replies="auto", with_policy=False
    )
    dm_session = async_to_sync(bot0.main_session)(lee)
    doc = save_session_file(
        dm_session, "notes.pdf", b"%PDF-1.4", media_type="application/pdf"
    )

    _bot, _engine, plugin = _build_room_bot(
        tmp_path / "run",
        claude_tool("ergo_telegram_file", {"attachment_id": str(doc.id)}, tool_id="d1"),
        say("Attached."),
        replies="auto",
        with_policy=False,
    )

    _intake(plugin, _dm_update(41, text="send notes.pdf", sender_id=LEE_ID))

    assert [u["filename"] for u in plugin.api.uploads] == ["notes.pdf"]
    assert len(plugin.api.sent()) == 0
