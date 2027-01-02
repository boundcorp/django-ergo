# ruff: noqa: SLF001

"""Bot runtime implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django_ergo.bots.admission_drain import async_execution

from ._facade import facade as _facade

if TYPE_CHECKING:
    from django_ergo.conversation.attachments import Attachment
    from django_ergo.conversation.budget import TurnBudget
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.structured import TurnControl

    from . import TurnResult


class TurnsMixin:
    @async_execution
    async def ask(  # noqa: PLR0913
        self,
        session: ConversationSession,
        message: str,
        *,
        attachments: list[Attachment] | None = None,
        thread_message: ThreadMessage | None = None,
        author: dict | None = None,
        control: TurnControl | None = None,
        budget: TurnBudget | None = None,
        turn_metadata: dict | None = None,
        active_tag_scope: list[str] | tuple[str, ...] | None = None,
    ) -> TurnResult:
        """Answer one message with a ChatReply. Plugins see before/after hooks.

        The turn runs under its privacy origin (``bots.pools``): the bot's
        policies, the chat's recorded origin and the handled message's, so
        tools, background tasks and workers it starts inherit them."""
        carried = (
            (thread_message.metadata or {}).get(_facade().pools.ORIGIN_KEY)
            if thread_message is not None
            else None
        ) or []
        # The turn's own origin replaces whatever context called it (an inline,
        # eager-mode delivery), so unrelated work never leaks into it.
        with _facade().pools.origin_scope(
            [
                *_facade().pools.bot_policy_names(self),
                *_facade().pools.session_origin(session),
                *(str(n) for n in carried if isinstance(carried, list)),
            ],
            replace=True,
        ):
            return await self._ask(
                session,
                message,
                attachments=attachments,
                thread_message=thread_message,
                author=author,
                control=control,
                budget=budget,
                turn_metadata=turn_metadata,
                active_tag_scope=active_tag_scope,
            )

    async def _ask(  # noqa: C901, PLR0912, PLR0913, PLR0915
        self,
        session: ConversationSession,
        message: str,
        *,
        attachments: list[Attachment] | None = None,
        thread_message: ThreadMessage | None = None,
        author: dict | None = None,
        control: TurnControl | None = None,
        budget: TurnBudget | None = None,
        turn_metadata: dict | None = None,
        active_tag_scope: list[str] | tuple[str, ...] | None = None,
    ) -> TurnResult:
        """Answer one message with a ChatReply. Plugins see before/after hooks.

        With ``thread_message`` (another session's message, see
        ``django_ergo.bots.messaging``) the reply is routed back to its sender.
        ``control`` steers or stops the turn between steps (see
        ``conversation.structured``).
        ``budget`` holds the turn to a hard budget (``conversation.budget``):
        its tools only, no approvals, no model routing, no compaction.
        ``author`` identifies the actual external sender; otherwise ordinary
        human text belongs to the session's Django user. Delegated messages
        carry their original author and origin separately from their raw body.
        """
        metadata = dict(turn_metadata or {})
        raw_scope = (
            list(active_tag_scope)
            if active_tag_scope is not None
            else list(metadata.get("active_tag_scope") or ())
        )
        if raw_scope:
            from django_ergo.conversation.tag_syntax import TagError

            if not self.definition.message_tags:
                msg = f"Bot {self.name!r} has no message_tags catalog configured"
                raise TagError(msg)
            metadata["active_tag_scope"] = self.definition.message_tags.normalize_many(
                raw_scope
            )
        else:
            metadata.pop("active_tag_scope", None)
        if thread_message is not None:
            metadata["thread_message"] = str(thread_message.id)
            for key in (
                "voice_session_id",
                "voice_event_id",
                "voice_execution_mode",
                "tool_execution_policy",
                "model_retry_policy",
                "recurring_wake",
                "recurring_occurrence",
                "periodic_checkins",
                "telegram_actor",
                "telegram_reply_target",
                "service_actor",
                "untrusted_envelope",
            ):
                if key in (thread_message.metadata or {}):
                    metadata[key] = thread_message.metadata[key]
            author, provenance = await _facade().sync_to_async(
                _facade().thread_message_identity, thread_sensitive=True
            )(thread_message)
            if provenance:
                message = thread_message.text
                metadata["message_provenance"] = provenance
            else:
                message = thread_message.text
                author = author or None
        if author is not None:
            metadata["message_author"] = author
        for plugin in self.plugins:
            await _facade()._maybe_await(plugin.before_turn(session, message))
        from django_ergo.bots.delegate import delegate_enabled
        from django_ergo.bots.delegate import select_delegate

        delegate_handles_turn = False
        if delegate_enabled(self) and budget is None and self._pooled():
            delegated, _ = await _facade().sync_to_async(
                select_delegate, thread_sensitive=True
            )(self, session=session, turn=metadata, allow_fallback=True)
            delegate_handles_turn = delegated is not None
        if not delegate_handles_turn and (budget is None or self._pooled()):
            # Routing may move the chat to another (priced) model. With pools
            # it is also the turn's spend and route authority, so it always runs
            # unless agy delegate owns this chat turn.
            await _facade().sync_to_async(self.route, thread_sensitive=True)(session)

        if delegate_enabled(self):
            turn_engine = await _facade().sync_to_async(
                self.make_engine, thread_sensitive=True
            )(session, turn=metadata, allow_delegate=budget is None)
        else:
            turn_engine = await _facade().sync_to_async(
                self.make_engine, thread_sensitive=True
            )(session)
        if skipped := getattr(turn_engine, "_delegate_skipped", None):
            metadata["delegate_skipped"] = skipped
        if (
            "service_actor" in metadata
            and not getattr(turn_engine, "hard_refusal", "")
            and (problem := await self._service_spend_problem(session, turn_engine))
        ):
            raise _facade().PolicyError(problem)
        prepare_turn = (
            {**metadata, "delegate_owner": getattr(turn_engine, "owner", "")}
            if getattr(turn_engine, "delegates_turn", False)
            else metadata
        )
        toolkits, builder = await self._prepare(session, message, turn=prepare_turn)
        preturn_telemetry = (
            getattr(toolkits[0], "_preturn_telemetry", None) if toolkits else None
        )
        if preturn_telemetry is not None:
            ctx_meta = (
                dict(metadata.get("context") or {})
                if isinstance(metadata.get("context"), dict)
                else {}
            )
            ctx_meta["preturn_router"] = preturn_telemetry
            metadata["context"] = ctx_meta
        if (
            budget is not None
            and thread_message is not None
            and (thread_message.metadata or {}).get("context_policy")
            == "current_chat_only"
        ):
            from django_ergo.bots.overview import OverviewSource

            # Explicitly scoped requests query other chats on demand instead of
            # receiving the ordinary orchestration overview as implicit context.
            builder.sources = [
                source
                for source in builder.sources
                if not isinstance(source, OverviewSource)
            ]
            builder.exclude_type(OverviewSource)
            metadata["context_policy"] = "current_chat_only"
        from django_ergo.bots.recurring_reply import apply_notification_policy

        spec = apply_notification_policy(
            self.reply_spec(toolkits, session, budget), metadata
        )
        compaction_factory = None
        allow_public_compaction_factory = False
        if self.private_pool:
            compaction_factory = lambda: self.make_ancillary_engine(  # noqa: E731
                session, purpose="compaction"
            )
        elif getattr(turn_engine, "delegates_turn", False) or (
            not self.providers.is_private(
                self.session_model(session) or self.model_ref()
            )
            and (
                self.providers.compaction
                or self.providers.knows("auto/cheap")
                or not self.providers.pools.legacy
            )
        ):
            compaction_factory = self._public_compaction_engine_factory(session)
            allow_public_compaction_factory = True
        prev_scope = getattr(session, "active_tag_scope", None)
        prev_catalog = getattr(session, "active_tag_catalog", None)
        session.active_tag_scope = tuple(metadata.get("active_tag_scope") or ())
        session.active_tag_catalog = self.definition.message_tags
        try:
            outcome = await _facade().run_structured_call(
                spec,
                message,
                session=session,
                engine=turn_engine,
                compaction_engine_factory=compaction_factory,
                allow_public_compaction_factory=allow_public_compaction_factory,
                attachments=attachments,
                context_builder=builder,
                allow_approvals=budget is None,
                control=control,
                metadata=metadata,
            )
        finally:
            if prev_catalog is None:
                session.__dict__.pop("active_tag_catalog", None)
            else:
                session.active_tag_catalog = prev_catalog
            if prev_scope is None:
                session.__dict__.pop("active_tag_scope", None)
            else:
                session.active_tag_scope = prev_scope
        result = _facade().TurnResult.from_call(session, outcome)
        for plugin in self.plugins:
            await _facade()._maybe_await(plugin.after_turn(session, message, result))
        await _facade().sync_to_async(
            _facade().messaging.finish_turn, thread_sensitive=True
        )(self, session, result)
        return result

    async def pending_call(self, session: ConversationSession) -> StructuredCall | None:
        """The session's latest turn if it is waiting for approval."""
        return (
            await session.structured_calls.filter(
                _facade().messaging.awaiting_approval()
            )
            .order_by("-created_at")
            .afirst()
        )
