"""WindowChat: a long-running chat whose context is rebuilt every turn.

Instead of replaying its whole history, a window chat sends the model:

- the system prompt,
- a context block from a ``ContextBuilder``: the latest ``recent`` messages
  of this chat (conversation granularity by default) plus any extra sources,
- the current turn only, natively (the new message and its tool calls),

and gives it ``MessageHistoryToolkit`` over its own history (plus any other
sources), so it can page further back or ask for more detail when the
recent window isn't enough. Context size stays flat however long the chat
runs.

Bots use native history with token compaction; this window policy remains
available for library callers.

(Formerly ``StreamChat`` in ``conversation.stream``; that import still works.)

    chat = await WindowChat.create(user=user, recent=15)
    async for event in chat.send("What did we decide about the fridge?"):
        ...
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django_ergo.conversation.context import AutoRecallContextSource
from django_ergo.conversation.context import ContextBuilder
from django_ergo.conversation.context import MessageContextSource
from django_ergo.conversation.history import Granularity
from django_ergo.conversation.history import SessionSource
from django_ergo.conversation.history_search_toolkit import MessageHistoryToolkit
from django_ergo.conversation.manager import SessionManager
from django_ergo.conversation.runner import run_conversation_turn
from django_ergo.conversation.runtime import get_default_engine_spec

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from collections.abc import Sequence
    from typing import Any

    from django_ergo.conversation.attachments import Attachment
    from django_ergo.conversation.context import ContextSource
    from django_ergo.conversation.engine import Engine
    from django_ergo.conversation.engine import EngineResponse
    from django_ergo.conversation.history import MessageSource
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.runner import PendingApproval
    from django_ergo.conversation.runtime import EngineSpec
    from django_ergo.conversation.tag_syntax import MessageTagCatalog
    from django_ergo.conversation.toolkit import Toolkit

DEFAULT_RECENT = 15
DEFAULT_BUDGET_TOKENS = 8000
WINDOW_CONFIG = {"native_history": "turn"}


class WindowChat:
    def __init__(  # noqa: PLR0913
        self,
        session: ConversationSession,
        engine: Engine,
        *,
        recent: int = DEFAULT_RECENT,
        granularity: Granularity | str = Granularity.CONVERSATION,
        budget_tokens: int = DEFAULT_BUDGET_TOKENS,
        context_sources: list[ContextSource] | None = None,
        history_sources: list[MessageSource] | None = None,
        toolkits: list[Toolkit] | None = None,
        tag_catalog: MessageTagCatalog | None = None,
        message_tagging_enabled: bool = True,
        decision_client: Any = None,
    ):
        self.session = session
        self.engine = engine
        self.recent = recent
        self.granularity = Granularity.parse(granularity)
        self.budget_tokens = budget_tokens
        self.context_sources = list(context_sources or [])
        self.history_sources = list(history_sources or [])
        self.toolkits = list(toolkits or [])
        self.tag_catalog = tag_catalog
        self.message_tagging_enabled = message_tagging_enabled
        self.decision_client = decision_client
        self.own_source = SessionSource(session)

    @classmethod
    async def create(  # noqa: PLR0913
        cls,
        *,
        user,
        workflow=None,
        engine: Engine | None = None,
        engine_spec: EngineSpec | None = None,
        system_prompt: str = "",
        metadata: dict | None = None,
        **options,
    ) -> WindowChat:
        spec = engine_spec or get_default_engine_spec()
        manager = SessionManager()
        session = await manager.create_session(
            user=user,
            workflow=workflow,
            engine_type=getattr(engine, "engine_type", None) or spec.engine_type,
            transport_type=spec.transport_type,
            metadata=metadata,
            compaction_config=dict(WINDOW_CONFIG),
            system_prompt=system_prompt,
        )
        active_engine = engine or await manager.get_engine(session)
        return cls(session, active_engine, **options)

    @classmethod
    async def resume(
        cls, session: ConversationSession, engine: Engine | None = None, **options
    ) -> WindowChat:
        """Wrap an existing session, switching it to per-turn native history."""
        config = dict(session.compaction_config or {})
        if config.get("native_history") != "turn":
            config.update(WINDOW_CONFIG)
            session.compaction_config = config
            await session.asave(update_fields=["compaction_config", "updated_at"])
        active_engine = engine or await SessionManager().get_engine(session)
        return cls(session, active_engine, **options)

    def context_builder(
        self,
        *,
        active_tag_scope: Sequence[str] = (),
        incoming_message: str = "",
    ) -> ContextBuilder:
        normalized_scope = (
            self.tag_catalog.normalize_many(active_tag_scope)
            if active_tag_scope and self.tag_catalog
            else list(active_tag_scope or ())
        )
        builder = ContextBuilder(
            budget_tokens=self.budget_tokens,
            tag_catalog=self.tag_catalog,
            active_tag_scope=normalized_scope,
        )
        window_source = MessageContextSource(
            self.own_source,
            weight=3,
            title="Recent messages in this conversation",
            min_messages=self.recent,
            max_messages=self.recent,
            max_granularity=self.granularity,
            # The new message and its turn go natively, not here too.
            skip_native_turn=True,
            tags=normalized_scope,
            tag_catalog=self.tag_catalog,
        )
        builder.add(window_source)
        for source in self.context_sources:
            builder.add(source)
        if (
            not normalized_scope
            and self.tag_catalog
            and self.message_tagging_enabled
            and getattr(self.session, "message_tagging_enabled", True)
            and incoming_message.strip()
        ):
            builder.add(
                AutoRecallContextSource(
                    self.own_source,
                    incoming_message=incoming_message,
                    catalog=self.tag_catalog,
                    window_source=window_source,
                    skip_native_turn=True,
                    incoming=True,
                    decision_client=self.decision_client,
                    user=getattr(self.session, "user", None),
                )
            )
        return builder

    def history_toolkit(self) -> MessageHistoryToolkit:
        return MessageHistoryToolkit(
            [self.own_source, *self.history_sources],
            tag_catalog=self.tag_catalog,
        )

    async def send(
        self,
        message: str,
        *,
        attachments: list[Attachment] | None = None,
        active_tag_scope: Sequence[str] = (),
    ) -> AsyncIterator[EngineResponse | PendingApproval]:
        self.own_source.refresh()
        normalized_scope = (
            self.tag_catalog.normalize_many(active_tag_scope)
            if active_tag_scope and self.tag_catalog
            else list(active_tag_scope or ())
        )
        async for event in run_conversation_turn(
            self.engine,
            self.session,
            message,
            extra_tools=[self.history_toolkit(), *self.toolkits],
            attachments=attachments,
            context_builder=self.context_builder(
                active_tag_scope=normalized_scope,
                incoming_message=message,
            ),
            active_tag_scope=normalized_scope,
        ):
            yield event
