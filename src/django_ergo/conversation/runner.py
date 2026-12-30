"""Conversation turn runner — tool execution loop above the engine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async

from django_ergo.conversation.compaction import maybe_compact
from django_ergo.conversation.message_tags import notify_message_created
from django_ergo.conversation.message_tags import set_message_tags
from django_ergo.conversation.messages import anext_sequence
from django_ergo.conversation.tool_dispatch import collect_toolkit_schemas
from django_ergo.conversation.tool_dispatch import dispatch_tool
from django_ergo.conversation.tool_dispatch import record_kb_usage
from django_ergo.conversation.tool_dispatch import requires_approval

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from collections.abc import Sequence
    from typing import Any

    from django_ergo.conversation.context import ContextBuilder
    from django_ergo.conversation.engine import Engine
    from django_ergo.conversation.engine import EngineResponse
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.toolkit import Toolkit

MAX_TOOL_ROUNDS = 30


@dataclass
class PendingApproval:
    """Yielded when a tool requires user approval before execution."""

    tool_use_id: str
    tool_name: str
    arguments: dict
    preview: str = ""
    preview_error: bool = False


async def _split_events(
    event_iter,
) -> tuple[list[EngineResponse], list[EngineResponse]]:
    """Consume an event iterator, separating tool_use events from others."""
    other_events = []
    tool_events = []
    async for response in event_iter:
        if response.event_type == "tool_use":
            tool_events.append(response)
        else:
            other_events.append(response)
    return other_events, tool_events


async def run_conversation_turn(  # noqa: PLR0913
    engine: Engine,
    session: ConversationSession,
    message: str,
    extra_tools: list[Toolkit] | None = None,
    max_rounds: int = MAX_TOOL_ROUNDS,
    attachments: list | None = None,
    context_builder: ContextBuilder | None = None,
    active_tag_scope: Sequence[str] = (),
) -> AsyncIterator[EngineResponse | PendingApproval]:
    """Send a message and handle multi-round tool calls until the LLM is done.

    Collects all tool_use events per round, executes them, and submits results
    as a batch before the next API call. This handles engines like OpenAI that
    require all tool results before continuing.
    """
    adapter = engine.get_tool_adapter()
    toolkits = extra_tools or []
    additional_tool_schemas = (
        collect_toolkit_schemas(toolkits, adapter) if toolkits else None
    )
    if toolkits:
        await record_kb_usage(session, toolkits)
    await maybe_compact(session, engine)

    scope = list(active_tag_scope or getattr(context_builder, "active_tag_scope", ()))
    tag_catalog = getattr(context_builder, "tag_catalog", None)
    pre_seq = await anext_sequence(session)
    if context_builder is not None:
        built = await sync_to_async(context_builder.build, thread_sensitive=True)()
        engine.ephemeral_context = built.text
    saw_pending = False
    try:
        async for event in _run_rounds(
            engine,
            session,
            message,
            toolkits,
            adapter,
            additional_tool_schemas,
            max_rounds,
            attachments,
            active_tag_scope=scope,
            tag_catalog=tag_catalog,
            pre_seq=pre_seq,
        ):
            if isinstance(event, PendingApproval):
                saw_pending = True
            yield event
        if not saw_pending:
            reply_msg = (
                await session.messages.filter(role="assistant", sequence__gte=pre_seq)
                .prefetch_related("content_blocks")
                .order_by("-sequence")
                .afirst()
            )
            if (
                reply_msg is not None
                and not await reply_msg.content_blocks.filter(
                    block_type="tool_use"
                ).aexists()
            ):
                await sync_to_async(notify_message_created, thread_sensitive=True)(
                    reply_msg
                )
    finally:
        if context_builder is not None:
            engine.ephemeral_context = ""


async def _run_rounds(  # noqa: PLR0913
    engine: Engine,
    session: ConversationSession,
    message: str,
    toolkits: list[Toolkit],
    adapter,
    additional_tool_schemas: list[dict] | None,
    max_rounds: int,
    attachments: list | None,
    *,
    active_tag_scope: Sequence[str] = (),
    tag_catalog: Any = None,
    pre_seq: int = 0,
) -> AsyncIterator[EngineResponse | PendingApproval]:
    send_kwargs = {"additional_tools": additional_tool_schemas}
    if attachments:
        send_kwargs["attachments"] = attachments
    async for event in _drive(
        engine,
        session,
        engine.send(session, message, **send_kwargs),
        toolkits,
        adapter,
        additional_tool_schemas,
        max_rounds,
        active_tag_scope=active_tag_scope,
        tag_catalog=tag_catalog,
        pre_seq=pre_seq,
    ):
        yield event


async def _drive(  # noqa: C901, PLR0913
    engine: Engine,
    session: ConversationSession,
    first_response,
    toolkits: list[Toolkit],
    adapter,
    additional_tool_schemas: list[dict] | None,
    max_rounds: int,
    *,
    active_tag_scope: Sequence[str] = (),
    tag_catalog: Any = None,
    pre_seq: int = 0,
) -> AsyncIterator[EngineResponse | PendingApproval]:
    """Run tool rounds until the model stops calling tools or approval is needed.

    Tools that need approval are not run. Their PendingApproval events are
    yielded after the rest of the batch has run and been stored, and the
    turn ends there. (Bots resume approvals through ``structured``.)
    """
    other_events, tool_events = await _split_events(first_response)
    if active_tag_scope:
        user_msg = (
            await session.messages.filter(role="user", sequence__gte=pre_seq)
            .order_by("sequence")
            .afirst()
        )
        if user_msg is not None:
            await sync_to_async(set_message_tags, thread_sensitive=True)(
                user_msg,
                add=list(active_tag_scope),
                source="lens",
                catalog=tag_catalog,
                ignore_unknown=tag_catalog is None,
            )
    for event in other_events:
        yield event

    for _round in range(max_rounds):
        if not tool_events:
            break

        pending: list[PendingApproval] = []
        results: list[tuple[str, Any, bool]] = []
        for response in tool_events:
            name, args = adapter.parse_tool_call(response.tool_use)
            tool_id = response.tool_use["id"]

            if requires_approval(name, toolkits):
                pending.append(
                    PendingApproval(tool_use_id=tool_id, tool_name=name, arguments=args)
                )
                continue

            yield response

            result, is_error = await sync_to_async(
                dispatch_tool, thread_sensitive=True
            )(name, args, toolkits)
            results.append((tool_id, result, is_error))

        if pending:
            if results:
                await engine.append_tool_results(session, results)
            for approval in pending:
                yield approval
            return
        if not results:
            return

        other_events, tool_events = await _split_events(
            engine.submit_tool_results_batch(
                session, results, additional_tools=additional_tool_schemas
            )
        )
        for event in other_events:
            yield event
