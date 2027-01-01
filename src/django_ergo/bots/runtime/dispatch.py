"""Bot runtime implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._facade import facade as _facade

if TYPE_CHECKING:
    from django_ergo.bots import pools
    from django_ergo.conversation.engine import Engine
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.runtime import EngineSpec

from django_ergo.bots.definition import MAIN


class DispatchMixin:
    def _try_delegate_spec(  # noqa: PLR0913
        self,
        session: ConversationSession | None,
        model: str,
        *,
        purpose: str,
        turn: dict | None,
        allow_fallback: bool,
        allow_delegate: bool,
    ) -> tuple[EngineSpec | None, dict | None]:
        if model or not allow_delegate or purpose != "chat":
            return None, None
        from django_ergo.bots.delegate import delegate_enabled
        from django_ergo.bots.delegate import select_delegate

        if not delegate_enabled(self):
            return None, None
        fallback_mode = self.definition.delegate.get("fallback") or "none"
        fallback_spec = (
            self._normal_engine_spec(session=session, model=model)
            if allow_fallback and fallback_mode == "engine" and not self._pooled()
            else None
        )
        return select_delegate(
            self,
            session=session,
            turn=turn,
            fallback_spec=fallback_spec,
            allow_fallback=allow_fallback,
        )

    def make_engine(  # noqa: C901, PLR0912, PLR0913
        self,
        session: ConversationSession | None = None,
        model: str = "",
        *,
        purpose: str = "chat",
        decision: pools.Decision | None = None,
        privacy_session: ConversationSession | None = None,
        turn: dict | None = None,
        allow_fallback: bool = True,
        allow_delegate: bool = True,
    ) -> Engine:
        """The engine for a call. With pools configured, a metered (API-billed)
        route gets the spend guard of ``decision`` (or of the chat's routed
        decision); without one it refuses to send (``conversation.spend_guard``)."""
        if privacy_session is not None and session is None:
            privacy = _facade().pools.privacy_for(self, privacy_session)
            if privacy.restricted and not self.private_pool:
                msg = f"Privacy policy {privacy.label()} covers this chat"
                raise _facade().PolicyError(msg)
        delegated, skipped = self._try_delegate_spec(
            session,
            model,
            purpose=purpose,
            turn=turn,
            allow_fallback=allow_fallback,
            allow_delegate=allow_delegate,
        )
        if delegated is not None:
            spec = delegated
            decision = None
        else:
            decision, model = self._pool_dispatch(session, model, decision, purpose)
            spec, extra_skipped = self._select_engine_spec(
                session,
                model,
                turn=turn,
                allow_fallback=allow_fallback,
                allow_delegate=False,
            )
            if skipped is not None:
                skipped = {
                    **skipped,
                    "fallback_engine": (
                        f"{spec.engine_type}/{spec.config.get('model') or ''}"
                    ),
                }
            elif extra_skipped is not None:
                skipped = extra_skipped
            if decision is not None:
                self._check_dispatch(spec, decision)
        if self._engine_factory is not None:
            if self.private_pool:
                msg = "Private pool engines cannot use an engine factory override"
                raise _facade().PolicyError(msg)
            engine = self._engine_factory()
        else:
            engine = _facade().build_engine(spec)
        if getattr(engine, "delegates_turn", False):
            from django_ergo.bots.delegate import make_bot_owner_only_checker

            engine.bot_owner_only = make_bot_owner_only_checker(self.registry)
        if skipped is not None:
            engine._delegate_skipped = skipped  # noqa: SLF001
        # The route this engine was built for: a service turn's free-only check
        # reads it here rather than selecting a route a second time.
        engine._ergo_engine_spec = spec  # noqa: SLF001
        if spec.engine_type == _facade().FIREWORKS and hasattr(engine, "authorize"):
            # The only place a grant is minted: from this bot's own reviewed
            # config or its chat's selection, for this engine (this turn) only.
            ref = model or self.session_model(session) or self.model_ref()
            pool, _alias, _model_id = self.private_target(ref)
            engine.authorize(
                _facade().mint_grant(
                    pool,
                    bot=self.name,
                    selector=ref,
                    user_id=getattr(session, "user_id", None),
                    session_id=getattr(session, "pk", None),
                    purpose=purpose,
                    lineage=tuple(_facade().pools.lineage(self)[1:]),
                )
            )
        self._attach_spend_guard(engine, spec, session, decision, purpose)
        if self.definition.tool_results_in_context is not None:
            engine.tool_results_in_context = self.definition.tool_results_in_context
        config = spec.config
        name = str(config.get("model") or getattr(engine, "model", ""))
        engine.context_window = int(
            config.get("context_window")
            or (1_000_000 if name.endswith("[1m]") else 200_000)
        )
        if self.definition.tool_results_tokens is not None:
            engine.tool_results_tokens = self.definition.tool_results_tokens
        if self.definition.current_time:
            # Earlier messages carry their send time, in the current time's zone.
            # _prepare loaded the user; don't query it here, in async code.
            cached = (
                session is not None
                and _facade().ConversationSession.user.is_cached(session)
            )
            user = session.user if cached else None
            engine.message_timezone = (
                _facade().ToolContext(bot=self, user=user).timezone
            )
        return engine

    def _pooled(self) -> bool:
        return not self.providers.pools.legacy and not self.private_pool

    def _pool_dispatch(
        self,
        session: ConversationSession | None,
        model: str,
        decision: pools.Decision | None,
        purpose: str,
    ) -> tuple[pools.Decision | None, str]:
        """With pools: the decision this engine sends under and the exact
        route to build it from. A chat turn's engine is built from the turn's
        decision (``route``), never re-resolved from global tiers; a chat
        engine without a decision refuses."""
        if not self._pooled():
            return None, model
        if decision is None and session is not None:
            current = getattr(session, "_ergo_decision", None)
            if current is not None and model in ("", current.route):
                decision = current
        if decision is None or decision.legacy or decision.mode == "private":
            ref = model or self.session_model(session) or self.model_ref()
            if (
                decision is None
                and session is not None
                and (model or purpose == "chat")
                and ref
                and not self.providers.is_private(ref)
            ):
                msg = (
                    f"Bot {self.name!r}: {ref} has no pool decision for this "
                    f"{purpose} call; it must be routed through the chat's active "
                    "pool before sending"
                )
                raise _facade().PolicyError(msg)
            return decision, model
        if model and model != decision.route:
            msg = (
                f"Pool {decision.pool!r} selected {decision.route}, not {model}; "
                "refusing to build another engine"
            )
            raise _facade().PolicyError(msg)
        return decision, decision.route

    def _check_dispatch(self, spec: EngineSpec, decision: pools.Decision) -> None:
        """The engine about to send must be exactly the decision's route: same
        pool membership, provider (account), model, engine type, transport and
        billing. PolicyError otherwise (nothing is sent)."""
        if decision.legacy or decision.mode == "private":
            return
        provider = self.providers.providers.get(decision.provider)
        pool = self.providers.pools.get(decision.pool)
        expected_type, expected, _ = (
            self.providers.engine(decision.route)
            if provider is not None
            else ("", {}, "")
        )
        problems = []
        if provider is None:
            problems.append(f"{decision.provider} isn't a provider")
        if pool is None or not pool.contains_ref(decision.route):
            problems.append(f"{decision.route} isn't in pool {decision.pool!r}")
        if f"{decision.provider}/{decision.model}" != decision.route:
            problems.append("the decision's provider/model don't match its route")
        if str(spec.config.get("provider") or "") != decision.provider:
            problems.append(f"the engine is for {spec.config.get('provider')!r}")
        if spec.engine_type != expected_type or spec.config.get(
            "model"
        ) != expected.get("model"):
            problems.append(
                f"the engine is {spec.engine_type}/{spec.config.get('model')}"
            )
        if provider is not None and spec.transport_type != provider.transport:
            problems.append(f"the engine's transport is {spec.transport_type}")
        if provider is not None and provider.billing != decision.billing:
            problems.append(f"{decision.provider} now bills as {provider.billing}")
        if problems:
            msg = (
                f"Refusing to send: pool {decision.pool!r} selected {decision.route} "
                f"but {'; '.join(problems)}"
            )
            raise _facade().PolicyError(msg)

    def _attach_spend_guard(self, engine, spec, session, decision, purpose) -> None:
        """Metered public routes send only with a pool decision's guard, on an
        engine that enforces it (``spend_adapter``); anything else refuses."""
        if spec.engine_type in _facade().PRIVATE_ENGINE_TYPES:
            return
        if self.providers.pools.legacy:
            return  # API adapters re-read the durable latch at each unguarded send.
        provider_name = str(spec.config.get("provider") or "")
        model = str(spec.config.get("model") or "")
        provider = self.providers.providers.get(provider_name)
        if (
            provider is not None
            and provider.metered
            and (getattr(engine, "spend_adapter", None) is None)
        ):
            msg = (
                f"{provider_name}/{model} bills per token but its "
                f"{spec.engine_type} {spec.transport_type} engine can't enforce a "
                "spend bound; refusing to send"
            )
            raise _facade().PolicyError(msg)
        if spec.transport_type != "api":
            return
        if provider is None:
            engine.spend_guard = _facade().pools.deny_guard(
                provider_name,
                model,
                f"Bot {self.name!r}: an API engine outside providers.yaml can't send "
                "while pools are configured",
            )
            return
        if not provider.metered:
            return
        decision = decision or getattr(session, "_ergo_decision", None)
        if decision is not None and decision.route == f"{provider_name}/{model}":
            engine.spend_guard = decision.guard(self, session, purpose=purpose)
            if engine.spend_guard is not None:
                from django_ergo.conversation.transport_identity import identity

                engine.spend_guard.check_transport(
                    identity(
                        spec.engine_type,
                        spec.transport_type,
                        spec.config,
                        account=spec.config.get("_pool_account", ""),
                        model=model,
                    )
                )
            return
        engine.spend_guard = _facade().pools.deny_guard(
            provider_name,
            model,
            f"{provider_name}/{model} is metered and wasn't selected through a pool "
            "for this call; refusing to send",
        )

    def ancillary_decision(
        self, session: ConversationSession | None, consumer: str
    ) -> pools.Decision | None:
        """With pools configured: the route for a title or other ancillary
        call on the bot's default model, in the chat's active pool. Runs the ORM."""
        if self.providers.pools.legacy or self.private_pool:
            return None
        ref = self.model_ref()
        if consumer == _facade().pools.COMPACTION:
            ref = self._compaction_ref(self.session_model(session) or ref)
        if not ref or self.providers.is_private(ref):
            return None
        return _facade().pools.select_route(self, session, ref=ref, consumer=consumer)

    def sessions(self, user=None):
        """This bot's sessions, optionally for one user."""
        qs = _facade().ConversationSession.objects.filter(bot_name=self.name)
        if user is not None:
            qs = qs.filter(user=user)
        return qs

    async def main_session(self, user) -> ConversationSession:
        """Get or create the user's main chat with this bot."""
        return await self.chat_session(user, _facade().MAIN)

    async def chat_session(self, user, name: str = MAIN) -> ConversationSession:
        """Get an existing chat, or create one declared in bot.yaml."""
        if name in _facade().roles.MAIN_NAMES:
            name, role = _facade().MAIN, _facade().MAIN_ROLE
            qs = self.sessions(user).filter(
                parent__isnull=True, metadata__bot_role=_facade().MAIN_ROLE
            )
        else:
            role = _facade().CHAT_ROLE
            qs = self.sessions(user).filter(
                metadata__bot_role=_facade().CHAT_ROLE, metadata__chat=name
            )
        existing = await qs.exclude(status="completed").order_by("created_at").afirst()
        if existing is not None:
            return existing
        if name not in self.definition.chats:
            msg = f"{self.name} has no chat named {name!r}"
            raise ValueError(msg)
        chat = self.definition.chat(name)
        metadata = (
            {}
            if role == _facade().MAIN_ROLE
            else {
                "chat": name,
                "title": chat.description or name.replace("-", " ").title(),
            }
        )
        return await self._create(
            user=user,
            parent=None,
            role=role,
            compaction_mode=_facade().CompactionMode.CONTEXT_SIZE,
            compaction_config={},
            metadata=metadata,
            system_prompt=self.instructions_for(name),
        )
