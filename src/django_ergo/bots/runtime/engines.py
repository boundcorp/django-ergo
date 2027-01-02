"""Bot runtime implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._facade import facade as _facade

if TYPE_CHECKING:
    from collections.abc import Callable

    from django_ergo.bots import pools
    from django_ergo.conversation.engine import Engine
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.runtime import EngineSpec


class EnginesMixin:
    def _select_engine_spec(
        self,
        session: ConversationSession | None = None,
        model: str = "",
        *,
        turn: dict | None = None,
        allow_fallback: bool = True,
        allow_delegate: bool = True,
    ) -> tuple[EngineSpec, dict | None]:
        """The engine for a chat plus optional ``delegate_skipped`` metadata."""
        if not model and allow_delegate:
            from django_ergo.bots.delegate import delegate_enabled
            from django_ergo.bots.delegate import select_delegate

            if delegate_enabled(self):
                fallback_mode = self.definition.delegate.get("fallback") or "none"
                fallback_spec = (
                    self._normal_engine_spec(session=session, model=model)
                    if allow_fallback and fallback_mode == "engine"
                    else None
                )
                delegated, skipped = select_delegate(
                    self,
                    session=session,
                    turn=turn,
                    fallback_spec=fallback_spec,
                    allow_fallback=allow_fallback,
                )
                if delegated is not None:
                    return delegated, None
                if skipped is not None and fallback_spec is not None:
                    return fallback_spec, {
                        **skipped,
                        "fallback_engine": (
                            f"{fallback_spec.engine_type}/{fallback_spec.transport_type}"
                        ),
                    }
        return self._normal_engine_spec(session=session, model=model), None

    def engine_spec(
        self, session: ConversationSession | None = None, model: str = ""
    ) -> EngineSpec:
        """The engine for a chat: the model picked for it (or ``model``), else the bot's."""
        spec, _ = self._select_engine_spec(session=session, model=model)
        return spec

    def _normal_engine_spec(  # noqa: C901
        self, session: ConversationSession | None = None, model: str = ""
    ) -> EngineSpec:
        default = _facade().get_default_engine_spec()
        ref = model or self.session_model(session) or self.model_ref()
        privacy = _facade().pools.privacy_for(self, session)
        if privacy.restricted and not privacy.permits(ref):
            msg = (
                f"Bot {self.name!r}: privacy policy {privacy.label()} doesn't allow "
                f"{ref or 'its default engine'} for this work"
            )
            raise _facade().PolicyError(msg)
        configured = str(self.definition.engine_config.get("model") or "")
        if not self.private_pool and self.providers.is_private(configured):
            self.private_target(configured)
        if self.private_pool:
            from django_ergo.bots.model_choice import MODEL
            from django_ergo.bots.model_choice import check

            if not ref:
                msg = f"Bot {self.name!r} needs a private pool model"
                raise _facade().PolicyError(msg)
            check(self, ref, MODEL)
        if self.providers.is_private(ref):
            return self._private_spec(ref)
        ref = self.resolve_ref(ref, session)
        transport = default.transport_type
        if ref:
            engine_type, config, key_env = self.providers.engine(ref)
            transport = self.providers.find(ref)[0].transport
            config["provider"] = ref.partition("/")[
                0
            ]  # usage windows are kept by provider
            extra = {
                k: v for k, v in self.definition.engine_config.items() if k != "model"
            }
            if self.definition.engine_type in ("", engine_type):
                config = {**config, **extra}  # e.g. the bot's max_tokens
        else:
            engine_type = self.definition.engine_type or default.engine_type
            # The settings default config only applies to the default engine type.
            config = {} if self.definition.engine_type else dict(default.config)
            config.update(self.definition.engine_config)
            key_env = self.definition.api_key_env
            transport = self.definition.engine_transport or transport
        if engine_type in _facade().PRIVATE_ENGINE_TYPES:
            msg = (
                f"Bot {self.name!r}: the {engine_type} engine is only reachable "
                "through a private pool selector (private_pools in providers.yaml)"
            )
            raise _facade().PolicyError(msg)
        if _facade().is_protected_env(key_env) and not (
            engine_type == "fireworks_metered" and key_env == "FIREWORKS_API_KEY"
        ):
            msg = f"Bot {self.name!r}: {key_env} is reserved for private inference"
            raise _facade().PolicyError(msg)
        _facade().with_effort(
            config, engine_type, transport, self.session_effort(session)
        )
        if key_env:
            self._add_key(config, engine_type, key_env)
        if ref and self.providers.find(ref) and self.providers.find(ref)[0].account:
            config["_pool_account"] = self.providers.find(ref)[0].account
        return _facade().EngineSpec(
            engine_type=engine_type,
            transport_type=transport,
            config=config,
        )

    def _add_key(self, config: dict, engine_type: str, key_env: str) -> None:
        """Put the API key (or, for Gemini, the name of its env var) in ``config``."""
        if engine_type == "google":
            # Gemini reads only this named variable at send time; the key itself
            # never enters the config.
            from django_ergo.conversation.engines.google_wire import configured

            if not configured(key_env):
                msg = f"Bot {self.name!r} needs the {key_env} environment variable"
                raise RuntimeError(msg)
            config["api_key_env"] = key_env
            return
        if engine_type == "fireworks_metered":
            # Metered Fireworks reads FIREWORKS_API_KEY at send time inside its
            # guarded transport; the key itself never enters config.
            if not _facade().os.environ.get(key_env):
                msg = f"Bot {self.name!r} needs the {key_env} environment variable"
                raise RuntimeError(msg)
            config["api_key_env"] = key_env
            return
        key = _facade().os.environ.get(key_env)
        if not key:
            msg = f"Bot {self.name!r} needs the {key_env} environment variable"
            raise RuntimeError(msg)
        config["api_key"] = key
        config["api_key_env"] = key_env

    def _private_spec(self, ref: str) -> EngineSpec:
        """The engine for an allowlisted bot's private selector. Its endpoint,
        key and model come from the pool; bot config can't change them."""
        _pool, _alias, model_id = self.private_target(ref)
        extra = {k: v for k, v in self.definition.engine_config.items() if k != "model"}
        reserved = sorted(_facade().PRIVATE_RESERVED_CONFIG & set(extra))
        if reserved or self.definition.api_key_env:
            names = ", ".join(reserved) or "api_key_env"
            msg = (
                f"Bot {self.name!r}: {names} can't be set for a private pool model "
                "(its endpoint, key and model come from providers.yaml)"
            )
            raise _facade().PolicyError(msg)
        return _facade().EngineSpec(
            engine_type=_facade().FIREWORKS,
            transport_type="api",
            config={**extra, "model": model_id},
        )

    async def thread_metadata(
        self, text: str, *, user=None, session: ConversationSession | None = None
    ) -> dict:
        """A title for a new thread from its first message (structured call
        ``new_thread_metadata``). Returns {} when the model gives none."""
        from pydantic import BaseModel
        from pydantic import Field

        from django_ergo.conversation.structured import StructuredCallSpec

        class ThreadMetadata(BaseModel):
            title: str = Field(
                description="A short title for the thread: 2 to 6 words, no quotes, no final period"
            )

        spec = StructuredCallSpec(
            kind="new_thread_metadata",
            system_prompt=(
                "Someone is starting a new conversation thread with an assistant. Read their "
                "first message and give the thread a short, specific title, like an email "
                "subject: 2 to 6 words, in the message's language, no quotes."
            ),
            response_model=ThreadMetadata,
            max_turns=2,
        )
        result = await _facade().run_structured_call(
            spec,
            text[:4000],
            user=user,
            engine=self.make_ancillary_engine(
                session,
                purpose="new_thread_metadata",
                use_session=False,
                decision=await _facade().sync_to_async(
                    self.ancillary_decision, thread_sensitive=True
                )(session, _facade().pools.TITLE),
            ),
            metadata={"bot": self.name, "session": str(session.id) if session else ""},
        )
        title = (
            (result.parsed.title if result.parsed else "")
            .strip()
            .strip('"')
            .rstrip(".")
        )
        return {"title": title[:80]} if title else {}

    def make_ancillary_engine(
        self,
        session: ConversationSession | None,
        *,
        purpose: str,
        use_session: bool = True,
        decision: pools.Decision | None = None,
    ) -> Engine:
        """The engine for an ancillary text call (titles, compaction, ...).

        A bot in a private pool's ``allowed_bots`` always gets that pool's
        default model, bound to its own session; any other bot gets a public one.
        """
        if pool := self.private_pool:
            if session is None or session.pk is None or session.bot_name != self.name:
                msg = "Private ancillary inference requires the bot's own session"
                raise _facade().PolicyError(msg)
            return self.make_engine(session, model=pool.name, purpose=purpose)
        selected_session = session if use_session else None
        ref = self.session_model(selected_session) or self.model_ref()
        if self.providers.is_private(ref):
            msg = "Private ancillary inference is restricted to a private pool's allowed_bots"
            raise _facade().PolicyError(msg)
        privacy = _facade().pools.privacy_for(self, session)
        if privacy.restricted:
            msg = (
                f"Privacy policy {privacy.label()} covers this chat; {self.name} has "
                "no approved model for its ancillary calls"
            )
            raise _facade().PolicyError(msg)
        model = decision.route if decision is not None else ""
        if purpose == "compaction" and decision is None:
            model = self._compaction_ref(ref)
            if model and not self.providers.pools.legacy:
                decision = _facade().pools.select_route(
                    self, session, ref=model, consumer=_facade().pools.COMPACTION
                )
                model = decision.route
        return self.make_engine(
            selected_session,
            model,
            purpose=purpose,
            decision=decision,
            privacy_session=session,
        )

    def _compaction_ref(self, ref: str) -> str:
        if self.providers.compaction:
            return self.providers.compaction
        if self.providers.knows("auto/cheap"):
            return "auto/cheap"
        return ref

    def _public_compaction_engine_factory(
        self, session: ConversationSession
    ) -> Callable[[], Engine]:
        """Build a public, non-delegated ancillary engine for compaction."""

        def build() -> Engine:
            decision = self.ancillary_decision(session, _facade().pools.COMPACTION)
            return self.make_ancillary_engine(
                session, purpose="compaction", decision=decision
            )

        return build

    def _delegate_compaction_engine_factory(
        self, session: ConversationSession
    ) -> Callable[[], Engine]:
        return self._public_compaction_engine_factory(session)
