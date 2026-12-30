"""Offline chat reply assistant configuration tests."""

from unittest.mock import Mock

import pytest

from django_ergo.assistants import BotReplyAssistant
from django_ergo.conversation.chat_reply import ChatReply
from django_ergo.conversation.chat_reply import UpdatingChatReply


def test_chat_reply_spec():
    assistant = BotReplyAssistant(engine=Mock(), instructions="Be concise")
    spec = assistant.spec
    assert spec.response_model is ChatReply
    assert "Be concise" in spec.system_prompt
    assert spec.output_tool_name == "send_reply"
    question = ChatReply(
        type="question",
        text="Which?",
        suggestions=["A", "B"],
        status="Waiting",
        attachments=["a.png"],
    )
    assert question.is_question and question.attachments == ["a.png"]


def test_updates_spec():
    assistant = BotReplyAssistant(engine=Mock(), updates=Mock())
    assert assistant.spec.response_model is UpdatingChatReply


def test_message_and_question_validation():
    for kind in ("message", "question"):
        reply = ChatReply(
            type=kind,
            text="Hello",
            suggestions=["Yes"],
            status="Ready",
            attachments=["file"],
        )
        assert reply.type == kind
        assert reply.suggestions == ["Yes"]
        assert reply.status == "Ready"
        assert reply.attachments == ["file"]


@pytest.mark.django_db(transaction=True)
def test_standalone_and_threaded_turns():
    from django.contrib.auth import get_user_model

    from django_ergo.conversation.models import ConversationSession
    from tests.test_assistants import _claude_tool
    from tests.test_assistants import _fake_engine

    engine = _fake_engine(
        _claude_tool(
            "send_reply",
            {
                "type": "message",
                "text": "Hello",
                "status": "Ready",
                "attachments": ["file"],
            },
        ),
        _claude_tool(
            "send_reply",
            {"type": "question", "text": "Choose", "suggestions": ["A", "B"]},
        ),
        _claude_tool("send_reply", {"type": "message", "text": "Done"}),
    )
    bot = BotReplyAssistant(engine=engine)
    user = get_user_model().objects.create_user(username="bot-reply-test")
    session = ConversationSession.objects.create(
        user=user, engine_type="claude", transport_type="api", status="active"
    )
    first = bot.run("hello", user=user)
    second = bot.run("ask", session=session)
    third = bot.run("A", session=session)
    assert first.ok and first.parsed.attachments == ["file"]
    assert second.ok and second.parsed.type == "question"
    assert second.parsed.suggestions == ["A", "B"]
    assert third.ok and third.parsed.text == "Done"
    assert session.messages.count() >= 4


def test_subclass_defaults_and_kind():
    updates = Mock()

    class CustomBot(BotReplyAssistant):
        kind = "custom"
        instructions = "Subclass instructions"
        toolkits = ()
        max_turns = 12
        max_tokens = 123

    bot = CustomBot(engine=Mock())
    assert bot.kind == "custom"
    assert "Subclass instructions" in bot.spec.system_prompt
    assert bot.max_turns == 12 and bot.max_tokens == 123
    assert CustomBot(engine=Mock(), kind="override").kind == "override"
    CustomBot.updates = updates
    assert CustomBot(engine=Mock()).spec.response_model is UpdatingChatReply


@pytest.mark.parametrize(
    "name",
    [
        "output",
        "response_model",
        "wrap_up",
        "output_tool_name",
        "text_output",
        "output_check",
    ],
)
def test_controlled_kwargs_rejected(name):
    with pytest.raises(TypeError, match="Chat reply spec controls"):
        BotReplyAssistant(engine=Mock(), **{name: object()})
