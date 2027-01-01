"""Bot runtime implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._facade import facade as _facade

if TYPE_CHECKING:
    from typing import Any

    from django_ergo.bots.skillset import SkillSet
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.budget import TurnBudget
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.toolkit import Toolkit


class RetrieversMixin:
    def _table_retriever(self, max_exact: int, *, ctx: ToolContext):
        from django_ergo.bots.tables import table_tools
        from django_ergo.decisions.router import ExactEntry
        from django_ergo.decisions.router import RAGRetriever
        from django_ergo.decisions.router import run_router_read

        readable = [t for t in self.tables if getattr(t, "generic_reads", True) is True]
        if not readable:
            return None
        entries = (
            [
                ExactEntry(
                    entry_id=t.__name__,
                    title=t.__name__,
                    summary=((t.__doc__ or "").strip().splitlines() or [""])[0],
                    store_key="bot_table",
                )
                for t in readable
            ]
            if len(readable) < max_exact
            else []
        )

        async def table_search(
            query: str, *, selected_entries: list[str] | None = None, top_k: int = 5
        ) -> list[dict]:
            def _run():
                import json

                from django.core.serializers.json import DjangoJSONEncoder

                from django_ergo.conversation.toolkit import DEFAULT_MAX_OUTPUT_BYTES

                remaining_bytes = DEFAULT_MAX_OUTPUT_BYTES
                targets = (
                    [t for t in readable if t.__name__ in selected_entries]
                    if selected_entries
                    else readable[:top_k]
                )
                hits = []
                for table in targets[:top_k]:
                    tool = next(
                        t for t in table_tools([table]) if t.name == "ergo_table_query"
                    )
                    rows = tool.function(ctx, table=table.__name__, limit=top_k)
                    body = json.dumps(rows, cls=DjangoJSONEncoder, ensure_ascii=False)
                    size = len((f"### {table.__name__}\n{body}\n\n").encode())
                    if size > remaining_bytes:
                        continue
                    remaining_bytes -= size
                    hits.append(
                        {"id": table.__name__, "title": table.__name__, "text": body}
                    )
                return hits

            return await run_router_read(_run)

        return RAGRetriever(
            store_key="bot_table",
            description="Structured bot database tables and records",
            read_only=True,
            handler=table_search,
            tool_name="ergo_table_query",
            entries=entries,
        )

    def _history_retriever(self, session: ConversationSession, ctx: ToolContext):
        from django_ergo.decisions.router import RAGRetriever
        from django_ergo.decisions.router import run_router_read

        async def history_search(query: str, *, top_k: int = 5) -> str:
            def _run():
                from django.db import connection
                from django.db import transaction

                # Explicit source/row caps; do not load attachment history or all sessions.
                with transaction.atomic():
                    if connection.vendor == "postgresql":
                        with connection.cursor() as cursor:
                            cursor.execute("SET LOCAL statement_timeout = '500ms'")
                    hits = []
                    terms = query.lower().split()[:16]
                    for source in self.history_sources(session, ctx=ctx, limit=8):
                        bounded = _facade().SessionSource(source.session, last_rows=64)
                        for message in bounded._rows():  # noqa: SLF001
                            text = message.searchable_text()
                            if all(term in text.lower() for term in terms):
                                hits.append(
                                    f"[{source.source_id} L{message.line}] {text[:1200]}"
                                )
                    return "\n".join(hits[-min(top_k, 5) :])

            return await run_router_read(_run)

        return RAGRetriever(
            store_key="chat_history_cross_thread",
            description="Search past chat messages across this user's conversations",
            read_only=True,
            handler=history_search,
            tool_name="ergo_chat_history_search",
        )

    def _build_preturn_router(  # noqa: C901
        self,
        ctx: ToolContext,
        session: ConversationSession,
        skillset: SkillSet,
        message: str,
        *,
        turn: dict | None = None,
    ):
        from django_ergo.decisions.client import FakeDecisionClient
        from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
        from django_ergo.decisions.router import DecisionRAGRouter
        from django_ergo.decisions.router import DecisionToolkitSelector
        from django_ergo.decisions.router import PreTurnDecisionRouter
        from django_ergo.decisions.router import SkillDescriptor

        client = (turn or {}).get(
            "preturn_router_client"
        ) or self._preturn_router_client
        provider = next(
            (
                name
                for name, item in self.providers.providers.items()
                if item.type == "google"
            ),
            "gemini",
        )
        ref = f"{provider}/{DEFAULT_DECISIONS_MODEL}"
        privacy = _facade().pools.privacy_for(self, session)
        if self.private_pool or not privacy.permits(ref):
            return None
        guard = None
        if not isinstance(client, FakeDecisionClient):
            if not self.providers.pools.legacy:
                try:
                    decision = _facade().pools.select_route(
                        self,
                        session,
                        ref=ref,
                        consumer=_facade().pools.BACKGROUND,
                        record=False,
                    )
                except _facade().pools.PoolRefusal:
                    return None
                if decision is None or decision.route != ref:
                    return None
                guard = decision.guard(self, session, purpose="preturn_router")
                if guard is None or guard.deny_reason:
                    return None
                from django_ergo.conversation.spend_guard import authorize

                authorize(
                    grant_id=guard.grant_id,
                    user_id=session.user_id,
                    current=guard.current,
                )
            elif _facade().pools.paid_dispatch_problem(legacy=True):
                return None

        cfg = self.definition.preturn_router
        descriptors = []
        for name, skill in skillset.skills.items():
            hint = ""
            if skill.hint is not None and not skillset.is_loaded(name):
                try:
                    hint = skill.hint(ctx) or ""
                except Exception:  # noqa: BLE001
                    hint = ""
            t_names = tuple(skillset.tool_names(name))
            descriptors.append(
                SkillDescriptor(
                    name=name,
                    description=skill.description,
                    tool_count=len(t_names),
                    tool_names=t_names,
                    loaded=skillset.is_loaded(name),
                    always=name in skillset.always,
                    requires=tuple(skill.requires),
                    hint=hint,
                )
            )
        client = (turn or {}).get("preturn_router_client")
        if client is None:
            client = self._preturn_router_client
        selector = DecisionToolkitSelector(
            descriptors,
            auto_threshold=cfg.auto_threshold,
            suggest_threshold=cfg.suggest_threshold,
            max_auto_skills_per_turn=cfg.max_auto_skills_per_turn,
            max_active_tools=cfg.max_active_tools,
            timeout_seconds=cfg.timeout_seconds,
            client=client,
            persist=False,
            spend_guard=guard,
        )
        retrievers = self._build_preturn_retrievers(ctx, session, skillset, message)
        rag_router = DecisionRAGRouter(
            retrievers,
            auto_threshold=cfg.auto_threshold,
            suggest_threshold=cfg.suggest_threshold,
            max_preseed_tokens=cfg.max_preseed_tokens,
            gate_hindsight=cfg.gate_hindsight,
            timeout_seconds=cfg.timeout_seconds,
            client=client,
            persist=False,
            spend_guard=guard,
        )
        return PreTurnDecisionRouter(
            skill_selector=selector,
            rag_router=rag_router,
            config=cfg,
            client=client,
            persist=False,
            spend_guard=guard,
        )

    def _apply_preturn_result(
        self,
        session: ConversationSession,
        message: str,
        skillset: SkillSet,
        router_result: Any,
        options: dict[str, Any],
    ):
        incoming = bool(options["incoming"])
        turn = options["turn"]
        effective_turn = dict(turn or {})
        if router_result is not None:
            if router_result.mode == "auto" and not router_result.used_fallback:
                loaded = []
                for skill_name in router_result.auto_loaded_skills:
                    loaded.extend(
                        skillset.auto_load(
                            skill_name,
                            max_active_tools=self.definition.preturn_router.max_active_tools,
                        )
                    )
                from dataclasses import replace

                router_result = replace(
                    router_result, auto_loaded_skills=tuple(dict.fromkeys(loaded))
                )
            if router_result.hindsight_skipped:
                effective_turn["preturn_hindsight_skip"] = True
            if any(item.store_key == "kb_docs" for item in router_result.rag_preseeds):
                effective_turn["preturn_kb_handled"] = True
            skillset._extra_pre_seeds = router_result.to_pre_seed_calls()  # noqa: SLF001
            skillset._preturn_telemetry = router_result.to_telemetry()  # noqa: SLF001
        builder = self.context_builder(
            session,
            message,
            skillset,
            incoming=incoming,
            turn=effective_turn,
        )
        for name in skillset.active:
            instructions = skillset.skills[name].instructions
            if instructions and name not in skillset.always:
                builder.add(
                    _facade().TextContextSource(
                        f"Active skill: {name}", instructions, weight=1.0
                    )
                )
        if router_result is not None and router_result.hint_text:
            builder.add(
                _facade().TextContextSource(
                    "Pre-turn routing hints",
                    router_result.hint_text,
                    weight=0.5,
                )
            )
        return [skillset], builder

    async def _prepare(
        self,
        session: ConversationSession,
        message: str,
        *,
        incoming: bool = True,
        turn: dict | None = None,
    ):
        def setup():
            # Touch the user so sync tool code can use ctx.user.
            _ = session.user
            self._refresh_instructions(session)
            self._refresh_compaction(session)
            return self.skillset(
                session, turn={**(turn or {}), "_skill_message": message}
            )

        skillset = await _facade().sync_to_async(setup, thread_sensitive=True)()

        async def route_optional():
            from django_ergo.decisions.router import run_router_read

            if not (
                incoming
                and isinstance(message, str)
                and message.strip()
                and self.definition.preturn_router.mode != "off"
            ):
                return None
            router = await run_router_read(
                self._build_preturn_router,
                skillset.ctx,
                session,
                skillset,
                message,
                turn=turn,
            )
            if router is None:
                return None
            base_tools = await run_router_read(skillset.active_tool_count)
            return await router.aroute(
                message,
                user=session.user,
                loaded_skills=skillset.active,
                allowed_skills=tuple(skillset.skills),
                base_tool_count=base_tools,
                metadata={"bot": self.name, "session_id": str(session.pk or "")},
            )

        original_state = (
            dict(skillset.loaded),
            list(skillset.active_order),
            set(skillset.auto_skills),
        )

        def apply_optional(result):
            from django.db import transaction

            if result is None or result.used_fallback:
                return self._apply_preturn_result(
                    session,
                    message,
                    skillset,
                    result,
                    {"incoming": incoming, "turn": turn},
                )
            original_metadata = _facade().copy.deepcopy(session.metadata)
            try:
                with transaction.atomic():
                    return self._apply_preturn_result(
                        session,
                        message,
                        skillset,
                        result,
                        {"incoming": incoming, "turn": turn},
                    )
            except Exception:
                session.metadata = original_metadata
                raise

        from django_ergo.decisions.router import _ROUTE_DEADLINE

        deadline_token = _ROUTE_DEADLINE.set(
            _facade().time.monotonic() + self.definition.preturn_router.timeout_seconds
        )
        try:
            router_result = await _facade().asyncio.wait_for(
                route_optional(), self.definition.preturn_router.timeout_seconds
            )

            return await _facade().sync_to_async(apply_optional, thread_sensitive=True)(
                router_result
            )
        except Exception:  # noqa: BLE001 - routing is optional
            _facade().logger.warning("Pre-turn route/apply failed open", exc_info=True)
            skillset.loaded, skillset.active_order, skillset.auto_skills = (
                original_state
            )
            skillset._extra_pre_seeds = []  # noqa: SLF001
            skillset._preturn_telemetry = None  # noqa: SLF001
            return await _facade().sync_to_async(
                self._apply_preturn_result, thread_sensitive=True
            )(session, message, skillset, None, {"incoming": incoming, "turn": turn})
        finally:
            _ROUTE_DEADLINE.reset(deadline_token)

    def _refresh_instructions(self, session: ConversationSession) -> None:
        """Keep a chat's instructions current with agents.md and bot.yaml."""
        meta = session.metadata or {}
        if meta.get("custom_instructions"):
            return
        wanted = self.instructions_for(self.chat_name(session))
        if session.pk is not None and session.system_prompt != wanted:
            session.system_prompt = wanted
            _facade().ConversationSession.objects.filter(pk=session.pk).update(
                system_prompt=wanted
            )

    def _refresh_compaction(self, session: ConversationSession) -> None:
        """Keep a chat's compaction settings current with bot.yaml.

        Only the keys bot.yaml set (remembered in ``bot_compaction``) are
        replaced, so a chat's other compaction settings stay.
        """
        chat = self.chat_name(session)
        if chat is None or session.pk is None:
            return
        wanted = self.definition.chat(chat).compaction
        applied = (session.metadata or {}).get(_facade().COMPACTION_KEY) or {}
        if wanted == applied:
            return
        config = {
            key: value
            for key, value in (session.compaction_config or {}).items()
            if key not in applied
        }
        session.compaction_config = {**config, **wanted}
        _facade().update_metadata(
            session,
            updates={_facade().COMPACTION_KEY: wanted},
            update_fields=["compaction_config", "metadata"],
        )

    def reply_spec(
        self,
        toolkits: list[Toolkit],
        session: ConversationSession | None = None,
        budget: TurnBudget | None = None,
    ):
        updates = session if session is not None and session.reply_updates else None
        spec = _facade().chat_reply_spec(
            toolkits, max_turns=self.definition.max_turns, updates=updates
        )
        # Toolkits pre-seed what every session should start knowing; window
        # sessions need user-defined seeds again on each turn.
        spec.pre_seed_each_turn = session is not None and self.is_window(session)
        return spec if budget is None else _facade().apply_budget(spec, budget)
