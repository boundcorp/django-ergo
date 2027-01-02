"""Bot runtime implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._facade import facade as _facade

if TYPE_CHECKING:
    from django_ergo.bots.skillset import SkillSet
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.context import ContextBuilder
    from django_ergo.conversation.context import TextContextSource
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.toolkit import Toolkit


class ContextMixin:
    def _function_context_sources(
        self, ctx: ToolContext, session: ConversationSession, message: str
    ) -> list[TextContextSource]:
        """@bot_context functions of the tool files, and the page actions people ran since the last reply."""
        from django_ergo.bots.policy_review import allowed_skills_for_actor
        from django_ergo.bots.policy_review import is_restricted_actor

        allowed = allowed_skills_for_actor(ctx)
        sources = [
            _facade().TextContextSource(
                item.title,
                lambda item=item: item.render(ctx, message),
                weight=item.weight,
            )
            for module in self.tool_modules
            if allowed is None or module.path.stem in allowed
            for item in module.contexts
        ]
        if not is_restricted_actor(ctx):
            if text := _facade().page_actions.context_text(session):
                sources.append(
                    _facade().TextContextSource(
                        _facade().page_actions.CONTEXT_TITLE, text
                    )
                )
            from django_ergo.bots.messaging import recorded_reports

            if reports := recorded_reports(session):
                sources.append(
                    _facade().TextContextSource(
                        "Recorded reports since your last turn", reports
                    )
                )
        return sources

    def toolkits(self, session: ConversationSession) -> list[Toolkit]:
        return [self.skillset(session)]

    def _attach_message_tag_sources(
        self,
        builder: ContextBuilder,
        session: ConversationSession,
        message: str,
        *,
        incoming: bool,
        normalized_scope: list[str],
    ) -> None:
        catalog = self.definition.message_tags or None
        window_source = None
        if self.is_window(session) or normalized_scope:
            window_source = _facade().MessageContextSource(
                _facade().SessionSource(session),
                weight=3,
                title=(
                    f"Recent messages tagged {', '.join(normalized_scope)}"
                    if normalized_scope
                    else "Recent messages in this conversation"
                ),
                min_messages=self.definition.recent,
                max_messages=self.definition.recent,
                max_granularity=self.definition.granularity,
                # What the engine sends natively isn't repeated here.
                skip_native_turn=True,
                incoming=incoming,
                tags=normalized_scope,
                tag_catalog=catalog,
            )
            builder.add(window_source)
        if (
            normalized_scope
            or catalog is None
            or not getattr(session, "message_tagging_enabled", True)
            or session.pk is None
            or not message.strip()
        ):
            return
        before_line = None
        if window_source is None:
            from django_ergo.conversation.compaction import latest_compaction

            compacted = latest_compaction(session)
            if compacted is not None:
                before_line = compacted.upto_sequence
        if window_source is not None or before_line is not None:
            builder.add(
                _facade().AutoRecallContextSource(
                    _facade().SessionSource(session),
                    incoming_message=message,
                    catalog=catalog,
                    window_source=window_source,
                    before_line=before_line,
                    skip_native_turn=True,
                    incoming=incoming,
                    user=getattr(session, "user", None),
                    metadata={"bot": self.name, "session_id": str(session.pk)},
                )
            )

    def context_builder(
        self,
        session: ConversationSession,
        message: str,
        skillset: SkillSet | None = None,
        *,
        incoming: bool = True,
        turn: dict | None = None,
    ) -> ContextBuilder:
        """The turn's context. ``incoming`` is False when resuming a stored turn.

        ``turn`` is the turn's metadata (author, provenance), for plugins that
        treat machine turns differently (``ToolContext.turn``).
        """
        ctx = self.tool_context(session)
        ctx.turn = dict(turn or {})
        skills = skillset or self.skillset(session, turn=turn)
        catalog = self.definition.message_tags or None
        raw_scope = (turn or {}).get("active_tag_scope") or ()
        normalized_scope = (
            catalog.normalize_many(raw_scope)
            if raw_scope and catalog is not None
            else ([] if not raw_scope else list(raw_scope))
        )
        builder = _facade().ContextBuilder(
            budget_tokens=self.definition.budget_tokens,
            tag_catalog=catalog,
            active_tag_scope=normalized_scope,
        )
        from django_ergo.bots.orchestrator import chat_identity

        builder.add(
            _facade().TextContextSource(
                "This chat", chat_identity(session, self), weight=3
            )
        )
        builder.add(
            _facade().TextContextSource("Skills", skills.context_summary, weight=1)
        )
        if self.definition.current_time:
            builder.add(
                _facade().TextContextSource(
                    "Current time",
                    lambda: ctx.now().strftime("%A, %B %d, %Y at %H:%M %Z"),
                    weight=0.2,
                )
            )
        for source in self._function_context_sources(ctx, session, message):
            builder.add(source)
        if session.reply_updates and session.pk is not None:
            from django_ergo.conversation import reply_updates

            builder.add(
                _facade().TextContextSource(
                    "Your replies you can update",
                    reply_updates.context_text(session),
                    weight=1,
                )
            )
        self._attach_message_tag_sources(
            builder,
            session,
            message,
            incoming=incoming,
            normalized_scope=normalized_scope,
        )
        from django_ergo.bots.policy_review import allowed_skills_for_actor

        allowed_skills = allowed_skills_for_actor(ctx)
        for plugin in self.plugins:
            if (
                allowed_skills is not None
                and type(plugin).toolkits is not _facade().BotPlugin.toolkits
                and plugin.skill_name not in allowed_skills
            ):
                continue
            for source in plugin.always_context_sources(ctx, message) or []:
                builder.add(source)
            if type(plugin).toolkits is _facade().BotPlugin.toolkits:
                # Not a skill (e.g. telegram): its context is always on.
                for source in plugin.context_sources(ctx, message) or []:
                    builder.add(source)
        builder.add_dynamic(lambda: skills.context_sources(message))
        return builder

    def _build_preturn_retrievers(
        self,
        ctx: ToolContext,
        session: ConversationSession,
        skillset: SkillSet,
        message: str,
    ) -> list:
        from django_ergo.bots.policy_review import allowed_skills_for_actor
        from django_ergo.decisions.router import DEFAULT_MAX_EXACT_ENTRIES
        from django_ergo.decisions.router import RAGRetriever

        cfg = self.definition.preturn_router
        allowed = allowed_skills_for_actor(ctx)
        retrievers: list[RAGRetriever] = []

        hindsight = self.plugin("hindsight_memory")
        if (
            hindsight is not None
            and cfg.gate_hindsight
            and hasattr(hindsight, "can_prefetch")
            and hindsight.can_prefetch(ctx, message)
        ):
            retrievers.append(
                RAGRetriever(
                    store_key="hindsight",
                    description="Long-term working memory facts and user preferences",
                    read_only=True,
                    gate_only=True,
                )
            )

        kb = self.plugin("ergo_kb")
        if kb is not None and (allowed is None or kb.skill_name in allowed):
            retrievers.append(self._kb_retriever(kb, ctx, DEFAULT_MAX_EXACT_ENTRIES))

        if self.tables and (allowed is None or "tables" in allowed):
            if table_retriever := self._table_retriever(
                DEFAULT_MAX_EXACT_ENTRIES, ctx=ctx
            ):
                retrievers.append(table_retriever)

        if "history" in skillset.skills and (allowed is None or "history" in allowed):
            retrievers.append(self._history_retriever(session, ctx))

        return retrievers

    @staticmethod
    def _kb_retriever(kb, ctx: ToolContext, max_exact: int):
        from django_ergo.decisions.router import ExactEntry
        from django_ergo.decisions.router import RAGRetriever
        from django_ergo.decisions.router import run_router_read

        entries: list[ExactEntry] = []
        if getattr(kb, "folder", None) is not None:
            articles = kb.folder.articles()
            non_root = [a for a in articles if a.path not in ("index.md", "README.md")]
            if 0 < len(non_root) < max_exact:
                entries = [
                    ExactEntry(
                        entry_id=a.path,
                        title=a.title,
                        summary=" ".join(a.body.split())[:180],
                        content=f"# {a.path}\n\n{a.body}",
                        store_key="kb_docs",
                    )
                    for a in non_root
                ]

            async def kb_search(
                query: str, *, selected_entries: list[str] | None = None, top_k: int = 5
            ) -> list[dict]:
                def _run():
                    if selected_entries:
                        out = []
                        for path in selected_entries[:top_k]:
                            try:
                                art = kb.folder.read(path)
                                out.append(
                                    {
                                        "id": art.path,
                                        "title": art.title,
                                        "text": art.body,
                                    }
                                )
                            except (OSError, ValueError):
                                _facade().logger.debug(
                                    "Skipping unreadable KB article %s", path
                                )
                        if out:
                            return out
                    return [
                        {"id": a.path, "title": a.title, "text": a.body}
                        for a, _score in kb.folder.search(query, top_k)
                    ]

                return await run_router_read(_run)

            kb_search.__wrapped__ = kb.folder.search
            return RAGRetriever(
                store_key="kb_docs",
                description="Bot markdown knowledge base articles and reference notes",
                read_only=True,
                handler=kb_search,
                tool_name="ergo_kb_search",
                entries=entries,
            )

        async def legacy_kb_search(query: str, *, top_k: int = 5) -> str:
            return await run_router_read(kb._search, ctx, query)  # noqa: SLF001

        legacy_kb_search.__wrapped__ = kb._search  # noqa: SLF001
        return RAGRetriever(
            store_key="kb_docs",
            description="Bot knowledge base documents and reference notes",
            read_only=True,
            handler=legacy_kb_search,
            tool_name=getattr(kb, "search_tool", "kb_search"),
        )
