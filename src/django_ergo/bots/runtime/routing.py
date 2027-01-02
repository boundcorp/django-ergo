"""Bot runtime implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._facade import facade as _facade

if TYPE_CHECKING:
    from django_ergo.bots.providers import Providers
    from django_ergo.conversation.inference_policy import PrivatePool
    from django_ergo.conversation.models import ConversationSession


class RoutingMixin:
    @property
    def providers(self) -> Providers:
        """providers.yaml as it is now: a bot built before a reload reads the
        registry that replaced its own (``BotRegistry.latest``)."""
        registry = getattr(self, "registry", None)
        if registry is None:
            return _facade().Providers()
        latest = getattr(registry, "latest", None)
        return (latest() if callable(latest) else registry).providers

    @property
    def private_pool(self) -> PrivatePool | None:
        """The private pool this bot is allowlisted in (providers.yaml), if any:
        its ancillary calls and compaction then stay in that pool. A bot nested
        in an allowlisted bot's folder inherits its pool."""
        return self.providers.private_pool_for(
            self.name, tuple(_facade().pools.lineage(self)[1:])
        )

    def model_ref(self) -> str:
        """The ``provider/model`` this bot uses by default, when providers.yaml
        names it. A private selector (``personal``, ``personal/heavy``) is
        returned as is: :meth:`engine_spec` allows it for an allowlisted bot or
        refuses it, and never falls back to the public default."""
        model = str(self.definition.engine_config.get("model") or "")
        if self.providers.is_private(model):
            return model
        if "/" in model and self.providers.knows(model):
            return model
        if not self.definition.engine_type and self.providers.default:
            return self.providers.default
        return ""

    def private_target(self, ref: str) -> tuple[PrivatePool, str, str]:
        """(pool, alias, exact model ID) for a private selector this bot may
        use now; PolicyError when the pool isn't configured, has no such
        member, is disabled, or doesn't list this bot in ``allowed_bots``."""
        pool, alias, model_id = self.providers.private(ref)
        pool.check_bot(self.name, tuple(_facade().pools.lineage(self)[1:]))
        return pool, alias, model_id

    def session_model(self, session: ConversationSession | None) -> str:
        """The model picked for this chat, if it's still enabled."""
        if session is None:
            return ""
        return self.session_model_ref(session.model)

    def pick_model(self, session: ConversationSession, model: str) -> None:
        """Set the model a chat's next turns use ("" = the bot's default).

        Messages are stored the same way for every engine, so a model on
        another engine just takes the next turn. Runs the ORM.
        """
        from django_ergo.bots.model_choice import MODEL
        from django_ergo.bots.model_choice import check

        if self.private_pool:
            check(self, model, MODEL)
        ref = self.session_model_ref(model)
        if self.providers.is_private(ref):
            self.private_target(ref)  # refuse before changing anything
        elif ref and not self.providers.pools.legacy and not _facade().is_auto(ref):
            # A pin must be a route of the chat's active pool (and privacy).
            _facade().pools.select_route(self, session, ref=ref, record=False)
        elif ref:
            self._check_switched_on(ref)
        session.model = ref
        spec = self.engine_spec(session)
        fields = ["model", "updated_at"]
        if "retry_route" in (session.metadata or {}):
            session.metadata = {**session.metadata}
            session.metadata.pop("retry_route")
            fields.append("metadata")
        if (spec.engine_type, spec.transport_type) != (
            session.engine_type,
            session.transport_type,
        ):
            session.engine_type = spec.engine_type
            session.transport_type = spec.transport_type
            session.session_id = ""  # an engine-native session doesn't carry over
            fields += ["engine_type", "transport_type", "session_id"]
        if "metadata" in fields:
            _facade().update_metadata(
                session, remove=("retry_route",), update_fields=fields
            )
        else:
            session.save(update_fields=fields)

    def session_effort(self, session: ConversationSession | None) -> str:
        """The reasoning effort picked for this chat ("" = the default)."""
        effort = (getattr(session, "metadata", None) or {}).get("effort", "")
        return effort if effort in _facade().EFFORTS else ""

    def pick_effort(self, session: ConversationSession, effort: str) -> None:
        """Set the reasoning effort a chat's next turns use ("" = the default,
        medium). It applies on whichever model the chat is on. Runs the ORM."""
        if effort and effort not in _facade().EFFORTS:
            msg = f"Effort must be one of {', '.join(_facade().EFFORTS)}"
            raise ValueError(msg)
        meta = dict(session.metadata or {})
        if effort:
            meta["effort"] = effort
            session.metadata = meta
            _facade().update_metadata(
                session,
                updates={"effort": effort},
                update_fields=["metadata", "updated_at"],
            )
        else:
            meta.pop("effort", None)
            session.metadata = meta
            _facade().update_metadata(
                session,
                remove=("effort",),
                update_fields=["metadata", "updated_at"],
            )

    def session_model_ref(self, picked) -> str:
        picked = str(picked or "")
        if picked and self.private_pool:
            return picked  # Preserve even stale overrides so policy can reject them.
        if picked and self.providers.is_private(picked):
            # Kept even when it can't be used, so the chat fails instead of
            # quietly moving to a public model (engine_spec decides).
            return picked
        return picked if picked and self.providers.knows(picked) else ""

    def route(self, session: ConversationSession) -> str:
        """For a chat on ``auto/<tier>``, pick this turn's model from what's
        left on each subscription and remember it (``bots.routing``). Returns
        the model, or "" for a chat with a fixed model. Runs the ORM."""
        ref = self.session_model(session) or self.model_ref()
        if self.private_pool:
            from django_ergo.bots.model_choice import MODEL
            from django_ergo.bots.model_choice import check

            check(self, ref, MODEL)
        if (
            ref
            and not self.providers.pools.legacy
            and not self.providers.is_private(ref)
        ):
            return self._route_pools(session, ref)
        self._check_switched_on(ref)
        if not _facade().is_auto(ref):
            if "retry_route" in (session.metadata or {}):
                session.metadata = {**session.metadata}
                session.metadata.pop("retry_route")
                _facade().update_metadata(
                    session,
                    remove=("retry_route",),
                    update_fields=["metadata", "updated_at"],
                )
            return ""
        _facade().ensure_compiled(
            self.providers,
            lambda: self.make_engine(model=self.resolve_ref("auto/small", None)),
        )
        pending = (session.metadata or {}).get("retry_route")
        if pending is not None:
            meta = dict(session.metadata)
            meta.pop("retry_route")
            session.metadata = meta
            _facade().update_metadata(
                session,
                remove=("retry_route",),
                update_fields=["metadata", "updated_at"],
            )
            if isinstance(pending, dict):
                model = pending.get("model", "")
                found = self.providers.find(model)
                if (
                    pending.get("ref") == ref
                    and model == meta.get("routed_model")
                    and model
                    in self.providers.routing.tiers.get(_facade().tier_of(ref), [])
                    and not self.providers.is_private(model)
                    and found
                    and found[0].available
                ):
                    return self.providers.check_public(model, where=ref)
        before = (session.metadata or {}).get("routed_model", "")
        picked = self.providers.check_public(
            _facade().route_model(self.providers, _facade().tier_of(ref), before),
            where=ref,
        )
        self._set_routed(session, _facade().tier_of(ref), picked)
        return picked

    def _check_switched_on(self, ref: str) -> None:
        """PoolRefusal for a pinned model whose provider is switched off."""
        if not ref or _facade().is_auto(ref) or self.providers.is_private(ref):
            return
        found = self.providers.find(ref)
        if found is None:
            return
        provider = found[0]
        if not _facade().pools.provider_enabled(provider):
            msg = f"{ref}: {provider.name} is switched off; pick another model"
            raise _facade().pools.PoolRefusal(_facade().pools.PROVIDER_DISABLED, msg)

    def _route_pools(self, session: ConversationSession, ref: str) -> str:
        """``route`` with pools configured: the chat's active pool decides the
        model (or refuses with a ``PoolRefusal``, kept on the chat for the UI)."""
        meta = dict(session.metadata or {})
        pending = meta.pop("retry_route", None)
        before = meta.get("routed_model", "")
        exclude = ()
        try:
            if (
                isinstance(pending, dict)
                and pending.get("ref") == ref
                and pending.get("model") == before
            ):
                # A retry the person accepted: that model, if it's still allowed.
                decision = _facade().pools.select_route(
                    self, session, ref=before, current=before
                )
                decision.tier = _facade().tier_of(ref)
            else:
                decision = _facade().pools.select_route(
                    self, session, ref=ref, current=before, exclude=exclude
                )
        except _facade().pools.PoolRefusal as refusal:
            meta[_facade().pools.SESSION_REFUSAL_KEY] = refusal.as_dict()
            session.metadata = meta
            _facade().update_metadata(
                session,
                updates={_facade().pools.SESSION_REFUSAL_KEY: refusal.as_dict()},
                remove=("retry_route",),
                update_fields=["metadata", "updated_at"],
            )
            raise
        # select_route may update session.metadata (chat-scoped rollover or auto-return).
        route_summary = decision.summary()
        meta = dict(session.metadata or {})
        meta.pop("retry_route", None)
        meta.pop(_facade().pools.SESSION_REFUSAL_KEY, None)
        meta[_facade().pools.SESSION_ROUTE_KEY] = route_summary
        session.metadata = meta
        session._ergo_decision = decision  # noqa: SLF001 - this turn's spend authority
        if not _facade().is_auto(ref):
            _facade().update_metadata(
                session,
                updates={_facade().pools.SESSION_ROUTE_KEY: route_summary},
                remove=("retry_route", _facade().pools.SESSION_REFUSAL_KEY),
                update_fields=["metadata", "updated_at"],
            )
            return ""
        if decision.route == before:
            _facade().update_metadata(
                session,
                updates={_facade().pools.SESSION_ROUTE_KEY: route_summary},
                remove=("retry_route", _facade().pools.SESSION_REFUSAL_KEY),
                update_fields=["metadata", "updated_at"],
            )
            return decision.route
        self._set_routed(
            session,
            _facade().tier_of(ref),
            decision.route,
            decision.reason,
            extra_updates={_facade().pools.SESSION_ROUTE_KEY: route_summary},
            extra_remove=("retry_route", _facade().pools.SESSION_REFUSAL_KEY),
        )
        return decision.route

    def _set_routed(  # noqa: PLR0913
        self,
        session: ConversationSession,
        tier: str,
        picked: str,
        reason: str = "",
        retry_ref: str = "",
        *,
        extra_updates: dict | None = None,
        extra_remove: tuple[str, ...] = (),
    ) -> None:
        meta = session.metadata or {}
        before = meta.get("routed_model", "")
        if (
            picked == before
            and not retry_ref
            and not extra_updates
            and not extra_remove
        ):
            return
        if before and picked != before:
            _facade().record_switch(
                self.providers, session, tier, before, picked, reason
            )
        updates = {**(extra_updates or {}), "routed_model": picked}
        if retry_ref:
            updates["retry_route"] = {"ref": retry_ref, "model": picked}
        remove = tuple(key for key in extra_remove if key not in updates)
        new_meta = {**meta, **updates}
        for key in remove:
            new_meta.pop(key, None)
        session.metadata = new_meta
        spec = self.engine_spec(session)
        session.engine_type = spec.engine_type
        session.transport_type = spec.transport_type
        _facade().update_metadata(
            session,
            updates=updates,
            remove=remove,
            update_fields=["metadata", "engine_type", "transport_type", "updated_at"],
        )

    def retry_model(self, session: ConversationSession, error: str) -> str:
        """For an ``auto/<tier>`` chat whose turn failed with ``error``: the
        model to offer a retry on when its provider refused for a limit, or
        "". Never applied on its own (see :meth:`reroute`). Runs the ORM."""
        ref = self.session_model(session) or self.model_ref()
        if self.private_pool:
            from django_ergo.bots.model_choice import MODEL
            from django_ergo.bots.model_choice import check

            check(self, ref, MODEL)
        if not _facade().is_auto(ref):
            return ""
        failed = self.resolve_ref(ref, session)
        if not self.providers.pools.legacy and not self.providers.is_private(ref):
            from django_ergo.bots.routing import is_limit_error
            from django_ergo.bots.routing import is_refusal_error

            if not (is_limit_error(error) or is_refusal_error(error)):
                return ""
            try:
                decision = _facade().pools.select_route(
                    self, session, ref=ref, exclude=(failed,), record=False
                )
            except _facade().pools.PoolRefusal:
                return ""  # nothing else allowed (other pools only through the rollover gates)
            return decision.route
        retry = _facade().routing_retry_model(
            self.providers, _facade().tier_of(ref), failed, error
        )
        return self.providers.check_public(retry, where="A retry") if retry else ""

    def reroute(self, session: ConversationSession, model: str, reason: str) -> None:
        """Move an ``auto/<tier>`` chat to a tier candidate for its next turn.
        Later turns use normal routing. Runs the ORM."""
        ref = self.session_model(session) or self.model_ref()
        if self.private_pool:
            from django_ergo.bots.model_choice import MODEL
            from django_ergo.bots.model_choice import check

            check(self, ref, MODEL)
            check(self, model, MODEL)
        if not self.providers.pools.legacy and _facade().is_auto(ref):
            # The retry target must still be a usable route of the active pool.
            _facade().pools.select_route(self, session, ref=model, record=False)
            tier_models = [model]
        else:
            tier_models = self.providers.routing.tiers.get(_facade().tier_of(ref), [])
        if (
            not _facade().is_auto(ref)
            or model not in tier_models
            or self.providers.is_private(model)
        ):
            msg = f"{model!r} isn't a model in this chat's tier"
            raise ValueError(msg)
        self._set_routed(session, _facade().tier_of(ref), model, reason, retry_ref=ref)

    def resolve_ref(self, ref: str, session: ConversationSession | None) -> str:
        """``auto/<tier>`` as a concrete model: the one routed for this chat,
        else the tier's first available one. Never a private model. No ORM."""
        if not _facade().is_auto(ref):
            return ref
        routed = ((session.metadata or {}) if session else {}).get("routed_model")
        if self._pooled():
            # The pool chose the route (bots.pools); it needn't be in a global
            # tier, and it is never swapped for one.
            current = getattr(session, "_ergo_decision", None)
            if current is not None and not current.legacy:
                return self.providers.check_public(current.route, where=ref)
            if routed:
                return self.providers.check_public(routed, where=ref)
        tier = self.providers.routing.tiers.get(_facade().tier_of(ref), [])
        picked = ""
        if routed in tier:
            picked = routed
        else:
            for candidate in tier:
                found = self.providers.find(candidate)
                if found and found[0].available:
                    picked = candidate
                    break
            else:
                picked = tier[0] if tier else ""
        return self.providers.check_public(picked, where=ref) if picked else ""
