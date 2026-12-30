"""Blocking attention gates in the structured tool loop."""

from __future__ import annotations

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model

from django_ergo.attention.models import AttentionItem
from django_ergo.bots.attention import attention_toolkit
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.bots.tools import ToolContext
from django_ergo.bots.tools import bot_tool
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import MessageBlock
from django_ergo.conversation.structured import StructuredCallSpec
from django_ergo.conversation.structured import run_structured_call
from tests.test_conversation_structured import claude_engine
from tests.test_conversation_structured import claude_text
from tests.test_conversation_structured import claude_tool

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("stage", ["blocking", "advisory"])
async def test_ask_human_suspends_only_blocking_turns(stage):
    user = await get_user_model().objects.acreate(username=f"attention-{stage}")
    session = await ConversationSession.objects.acreate(user=user, bot_name="test")
    context = ToolContext(session=session, user=user)
    trailing_calls = []

    @bot_tool
    def trailing() -> str:
        trailing_calls.append(True)
        return "ran"

    response = claude_tool(
        "ergo_ask_human", {"title": "Choose", "stage": stage}, tool_id="attention"
    )
    response.content.extend(claude_tool("trailing", {}, tool_id="trailing").content)
    engine = claude_engine(response, claude_text("Done"))
    spec = StructuredCallSpec(
        kind="chat_reply",
        output_parser=str,
        toolkits=[
            attention_toolkit(context),
            FunctionToolkit([trailing.__bot_tool__], context),
        ],
    )
    result = await run_structured_call(spec, "Ask", session=session, engine=engine)
    item = await AttentionItem.objects.aget(subject_id=str(session.pk))
    call = result.call
    await call.arefresh_from_db()
    if stage == "blocking":
        assert call.status == "awaiting_approval"
        assert call.metadata["pending_attention"]["item_id"] == str(item.pk)
        assert call.metadata["pending_attention"]["tool_use_id"] == "attention"
        assert call.metadata["pending_attention"]["title"] == "Choose"
        assert len(engine._client.calls) == 1
        assert trailing_calls == []
    else:
        assert call.status == "completed", call.error
        assert "pending_attention" not in call.metadata
        assert len(engine._client.calls) == 2
        assert trailing_calls == [True]
    results = await sync_to_async(list)(
        MessageBlock.objects.filter(
            message__session=session, block_type="tool_result"
        ).order_by("message__sequence", "sequence")
    )
    assert [block.tool_result_for for block in results] == ["attention", "trailing"]
