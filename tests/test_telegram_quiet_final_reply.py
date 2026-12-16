"""Deterministic quiet delivery for Telegram group rooms (``replies: tool``)
and file delivery, which leaves the room's one text reply available.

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
from django_ergo.plugins.telegram import _resume_confirmation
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


def _seeded_files(tmp_path, *names, replies="tool", chat=None):
    """Attachments saved in the chat's session before the scripted turn."""
    bot, _engine, plugin = _build_room_bot(tmp_path / "seed", say("x"), replies=replies)
    if chat is None:
        session = async_to_sync(plugin.session_for)(
            {"id": LEE_ID}, {"id": QUIET_CHAT, "type": "supergroup"}
        )
    else:
        session = async_to_sync(bot.main_session)(chat)
    return session, [
        save_session_file(
            session, name, b"%PDF-1.4 " + name.encode(), media_type="application/pdf"
        )
        for name in names
    ]


def _file(attachment, *, tool="ergo_telegram_file", tool_id="file1"):
    return claude_tool(tool, {"attachment_id": str(attachment.id)}, tool_id=tool_id)


def _message(text, tool_id="msg1"):
    return claude_tool("ergo_telegram_message", {"text": text}, tool_id=tool_id)


def _ask(plugin, update_id=20):
    job = _intake(
        plugin,
        _group_update(update_id, text="@StorytimeBot send the cut", sender_id=LEE_ID),
    )
    assert job.status == "completed"


def _texts(plugin):
    return [m["text"] for m in plugin.api.sent()]


def _filenames(plugin):
    return [u["filename"] for u in plugin.api.uploads]


# -- 5: Requested files in a quiet room ---------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("tool", ["ergo_telegram_file", "deliver_custom_artifact"])
def test_quiet_room_file_then_final_text_sends_file_only(tmp_path, settings, tool):
    settings.MEDIA_ROOT = tmp_path / "media"
    User.objects.create(username="lee", is_superuser=True)
    session, [cut] = _seeded_files(tmp_path, "cut.pdf")
    _bot, _engine, plugin = _build_room_bot(
        tmp_path / "run", _file(cut, tool=tool), say("Attached.")
    )

    _ask(plugin)

    assert _filenames(plugin) == ["cut.pdf"]
    assert _texts(plugin) == []
    call = StructuredCall.objects.filter(session=session).latest("created_at")
    assert any(
        entry.get("call_id") == str(call.pk) and entry.get("kind") == "document"
        for entry in plugin.sent_messages(session)
    )
    assert slot_state(room_request(call.metadata))[0] == "free"


@pytest.mark.django_db
def test_quiet_room_file_then_explicit_answer_sends_both_once(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path / "media"
    User.objects.create(username="lee", is_superuser=True)
    _session, [cut] = _seeded_files(tmp_path, "cut.pdf")
    _bot, _engine, plugin = _build_room_bot(
        tmp_path / "run",
        _file(cut),
        _message("Page 3 is wrong; should I fix it?"),
        say("Attached."),
    )

    _ask(plugin)

    assert _filenames(plugin) == ["cut.pdf"]
    assert _texts(plugin) == ["Page 3 is wrong; should I fix it?"]


@pytest.mark.django_db
def test_quiet_room_partial_failure_answer_posts_once(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path / "media"
    User.objects.create(username="lee", is_superuser=True)
    _session, [cut] = _seeded_files(tmp_path, "cut.pdf")
    _bot, _engine, plugin = _build_room_bot(
        tmp_path / "run",
        _file(cut),
        claude_tool("ergo_telegram_file", {"attachment_id": "gone.pdf"}, tool_id="f2"),
        _message("Only one file was sent; gone.pdf is missing."),
        say("Done."),
    )

    _ask(plugin)

    assert _filenames(plugin) == ["cut.pdf"]
    assert _texts(plugin) == ["Only one file was sent; gone.pdf is missing."]


@pytest.mark.django_db
def test_quiet_room_multiple_and_repeated_files_upload_once_each(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path / "media"
    User.objects.create(username="lee", is_superuser=True)
    session, [one, two] = _seeded_files(tmp_path, "one.pdf", "two.pdf")
    _bot, _engine, plugin = _build_room_bot(
        tmp_path / "run",
        _file(one, tool_id="f1"),
        _file(two, tool_id="f2"),
        _file(one, tool_id="f3"),
        say("Attached both."),
    )

    _ask(plugin)

    assert _filenames(plugin) == ["one.pdf", "two.pdf"]
    assert _texts(plugin) == []
    ids = [entry["message_id"] for entry in plugin.sent_messages(session)]
    assert len(ids) == len(set(ids)) == 2


@pytest.mark.django_db
def test_quiet_room_uncertain_upload_is_not_resent(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path / "media"
    User.objects.create(username="lee", is_superuser=True)
    _session, [cut] = _seeded_files(tmp_path, "cut.pdf")
    _bot, _engine, plugin = _build_room_bot(
        tmp_path / "run",
        _file(cut, tool_id="f1"),
        _file(cut, tool_id="f2"),
        _message("The upload may not have arrived."),
        say("Done."),
    )
    attempts = []

    async def lost(*args, **params):
        attempts.append(args)
        msg = "reset after the request was sent"
        raise ConnectionResetError(msg)

    plugin.api.upload = lost

    _ask(plugin)

    assert len(attempts) == 1
    assert _texts(plugin).count("The upload may not have arrived.") == 1


@pytest.mark.django_db
@pytest.mark.parametrize("chat", ["dm", "auto_room", "auto_dm"])
def test_file_then_substantive_final_text_is_posted_once(tmp_path, settings, chat):
    """DMs and ``replies: auto`` keep their final text after a file."""
    settings.MEDIA_ROOT = tmp_path / "media"
    lee = User.objects.create(username="lee", is_superuser=True)
    # A ``replies: tool`` policy bot's DM posts its un-sent final reply too.
    replies = "tool" if chat == "dm" else "auto"
    _session, [doc] = _seeded_files(
        tmp_path,
        "notes.pdf",
        replies=replies,
        chat=None if chat == "auto_room" else lee,
    )
    answer = "Here it is. Page 3 is wrong; should I fix it?"
    _bot, _engine, plugin = _build_room_bot(
        tmp_path / "run", _file(doc), say(answer), replies=replies
    )

    if chat == "auto_room":
        _ask(plugin)
    else:
        _intake(plugin, _dm_update(41, text="send notes.pdf", sender_id=LEE_ID))

    assert _filenames(plugin) == ["notes.pdf"]
    # In a DM, the file tool already counts as this turn's send under
    # ``replies: tool`` (unchanged from 3f8db7fc).
    assert _texts(plugin) == ([] if chat == "dm" else [answer])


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


@pytest.mark.parametrize(
    ("posts", "delivery", "expected"),
    [
        ([("-1", "", "sent")], None, "Approved — update sent to QA."),
        ([("-2", "", "sent")], None, "Approved; no message was posted to QA."),
        (
            [("-1", "", "uncertain")],
            None,
            "Approved; a message to QA may or may not have been posted.",
        ),
        ([], "queued", "Approved; the message for QA is queued, not posted yet."),
    ],
    ids=["sent", "other-chat", "uncertain", "queued"],
)
def test_resume_confirmation_says_what_was_posted(posts, delivery, expected):
    metadata = {DELIVERIES_KEY: {"reply": {"state": delivery}}} if delivery else {}
    call = SimpleNamespace(metadata=metadata)
    target = {"chat_id": -1}

    assert _resume_confirmation("Approved", "QA", call, target, posts) == expected
