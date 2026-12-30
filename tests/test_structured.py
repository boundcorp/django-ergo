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


async def test_autoapproved_attention_closes_all_other_tools(monkeypatch):
    from unittest.mock import AsyncMock

    user = await get_user_model().objects.acreate(username="auto-attention")
    session = await ConversationSession.objects.acreate(user=user, bot_name="test")
    context = ToolContext(session=session, user=user)
    toolkit = attention_toolkit(context)
    monkeypatch.setattr(toolkit, "requires_approval", lambda name: True)
    monkeypatch.setattr(toolkit, "auto_approve", AsyncMock(return_value=True))
    executed = []

    @bot_tool(requires_approval=True)
    def earlier() -> str:
        executed.append("earlier")
        return "ran"

    @bot_tool
    def later() -> str:
        executed.append("later")
        return "ran"

    response = claude_tool("earlier", {}, tool_id="earlier")
    response.content.extend(
        claude_tool("ergo_ask_human", {"title": "Wait"}, tool_id="ask").content
    )
    response.content.extend(claude_tool("later", {}, tool_id="later").content)
    spec = StructuredCallSpec(
        kind="chat_reply",
        output_parser=str,
        toolkits=[
            toolkit,
            FunctionToolkit.from_functions([earlier, later], context),
        ],
    )
    engine = claude_engine(response, claude_text("Done"))
    result = await run_structured_call(
        spec, "Ask", session=session, engine=engine, allow_approvals=True
    )
    await result.call.arefresh_from_db()
    assert result.call.status == "awaiting_approval"
    assert result.call.metadata["pending_attention"]["tool_use_id"] == "ask"
    assert "pending_approvals" not in result.call.metadata
    assert executed == []
    assert len(engine._client.calls) == 1
    blocks = await sync_to_async(list)(
        MessageBlock.objects.filter(message__session=session, block_type="tool_result")
    )
    assert {block.tool_result_for for block in blocks} == {"earlier", "ask", "later"}
    assert all(block.is_error for block in blocks if block.tool_result_for != "ask")


@pytest.mark.parametrize(
    ("standalone", "revalidated"), [(False, False), (True, False), (False, True)]
)
@pytest.mark.parametrize("deferred_closed", [False, True])
async def test_approval_resumed_attention_suspends_and_continues(  # noqa: PLR0915
    monkeypatch, standalone, deferred_closed, revalidated
):
    from unittest.mock import AsyncMock

    from django_ergo.attention import AttentionInbox
    from django_ergo.conversation.structured import StructuredCallError
    from django_ergo.conversation.structured import resume_structured_call
    from django_ergo.conversation.toolkit import approval_pending_digest

    user = await get_user_model().objects.acreate(username="resume-attention")
    session = await ConversationSession.objects.acreate(user=user, bot_name="test")
    ctx = ToolContext(session=session, user=user)
    toolkit = attention_toolkit(ctx)
    monkeypatch.setattr(toolkit, "requires_approval", lambda name: True)
    executed = []

    @bot_tool(requires_approval=True)
    def later() -> str:
        executed.append(True)
        return "ran"

    trailing = FunctionToolkit.from_functions([later], ctx)
    response = claude_tool("ergo_ask_human", {"title": "Choose"}, tool_id="ask")
    response.content.extend(claude_tool("later", {}, tool_id="later").content)
    engine = claude_engine(response, claude_text("Decision received"))
    spec = StructuredCallSpec(
        kind="chat_reply", output_parser=str, toolkits=[toolkit, trailing]
    )
    result = await run_structured_call(
        spec,
        "Ask",
        user=user,
        session=None if standalone else session,
        engine=engine,
        allow_approvals=True,
    )
    call = result.call
    assert call.status == "awaiting_approval"
    assert "pending_attention" not in call.metadata
    pending = call.metadata["pending_approvals"]
    if deferred_closed:
        call.metadata["deferred_tool_result_closed"] = True
        call.metadata["telegram_non_blocking_escalation"] = True
        await call.asave(update_fields=["metadata"])
    kwargs = {}
    if revalidated:

        class Control:
            def pending(self):
                return False

        for tk in (toolkit, trailing):
            monkeypatch.setattr(tk, "supports_pending_revalidation", lambda name: True)
            monkeypatch.setattr(tk, "auto_approve", AsyncMock(return_value=True))
        kwargs = {
            "control": Control(),
            "revalidate_digest": approval_pending_digest(pending),
        }
    result = await resume_structured_call(
        spec,
        call,
        {} if revalidated else {"ask": True, "later": True},
        engine=engine,
        **kwargs,
    )
    await call.arefresh_from_db()
    assert result.call.status == call.status == "awaiting_approval"
    assert call.metadata["pending_attention"]["tool_use_id"] == "ask"
    assert (
        not {
            "pending_approvals",
            "telegram_non_blocking_escalation",
            "deferred_tool_result_closed",
        }
        & call.metadata.keys()
    )
    assert executed == []
    assert len(engine._client.calls) == 1
    if standalone:
        transcript_text = str(call.transcript)
    else:
        blocks = await sync_to_async(list)(
            MessageBlock.objects.filter(message__session=session)
        )
        transcript_text = str(
            [
                (b.text, b.tool_result_content, b.tool_result_for, b.is_error)
                for b in blocks
            ]
        )
    from django_ergo.conversation.structured import _NOT_RUN

    assert _NOT_RUN in transcript_text
    with pytest.raises(StructuredCallError, match="waiting for an attention decision"):
        await resume_structured_call(spec, call, {}, engine=engine)
    item = await AttentionItem.objects.aget(
        pk=call.metadata["pending_attention"]["item_id"]
    )
    await sync_to_async(AttentionInbox.resolve)(item.pk, resolved_by=user.username)
    # Hosts consume the item transition and persist the continuation before resuming.
    call.metadata.pop("pending_attention")
    call.metadata["attention_resolution"] = {
        "item_id": str(item.pk),
        "status": "resolved",
    }
    call.metadata["attention_continuation"] = {"state": "pending"}
    await call.asave(update_fields=["metadata"])
    done = await resume_structured_call(spec, call, {}, engine=engine)
    assert done.call.status == "completed", done.call.error
    assert done.call.metadata["attention_continuation"]["state"] == "consumed"
    assert executed == []
    assert len(engine._client.calls) == 2


async def test_delegated_approved_blocking_attention_continues(monkeypatch):
    from unittest.mock import AsyncMock

    from django_ergo.conversation import structured
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    user = await get_user_model().objects.acreate(username="delegated-attention")
    session = await ConversationSession.objects.acreate(user=user, bot_name="test")
    toolkit = attention_toolkit(ToolContext(session=session, user=user))
    monkeypatch.setattr(toolkit, "requires_approval", lambda name: True)
    engine = claude_engine(
        claude_tool(
            "ergo_ask_human", {"title": "Choose", "stage": "blocking"}, tool_id="ask"
        )
    )
    spec = StructuredCallSpec(kind="chat_reply", output_parser=str, toolkits=[toolkit])
    call = (
        await run_structured_call(
            spec, "Ask", session=session, engine=engine, allow_approvals=True
        )
    ).call
    pending = call.metadata["pending_approvals"]
    batch = {
        "id": "batch",
        "actor_id": str(user.pk),
        "call_id": str(call.pk),
        "decisions": {"ask": True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.engine_type = "antigravity"
    call.metadata["authenticated_approval_decisions"] = [batch]
    await call.asave(update_fields=["engine_type", "metadata"])
    engine.delegates_turn = True
    engine.owner = user.username
    from django_ergo.conversation import delegate

    monkeypatch.setattr(delegate, "owner_only_refusal", lambda *a, **k: "")
    monkeypatch.setattr(structured, "_delegate_approval_expired", lambda *a, **k: False)
    monkeypatch.setattr(structured, "_delegate_tool_revision_matches", lambda *a: True)
    monkeypatch.setattr(structured, "_current_pending_review", lambda *a, **k: True)
    monkeypatch.setattr(structured, "_claim_pending_review", lambda *a, **k: True)
    monkeypatch.setattr(
        structured, "_append_delegate_result_once", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(structured, "_persist_delegate_result_marker", lambda *a: True)
    monkeypatch.setattr(structured, "_mark_delegate_continuation", lambda *a, **k: True)
    continuation = AsyncMock(
        return_value=structured.StructuredCallResult(call=call, parsed=None)
    )
    monkeypatch.setattr(structured, "_delegated", continuation)
    original = structured._Run.run_tool

    async def run_tool(self, name, args, tool_id, **kwargs):
        return await original(self, name, args, tool_id)

    monkeypatch.setattr(structured._Run, "run_tool", run_tool)
    token = authenticated_approval_batch.set(batch)
    try:
        await structured.resume_structured_call(
            spec, call, {"ask": True}, engine=engine
        )
    finally:
        authenticated_approval_batch.reset(token)
    await call.arefresh_from_db()
    item = await AttentionItem.objects.aget(subject_id=str(session.pk))
    assert "pending_attention" not in call.metadata
    result = continuation.await_args.kwargs["continuation"][0]
    assert result["name"] == "ergo_ask_human"
    assert result["is_error"] is False
    assert str(item.pk) in str(result["result"])
