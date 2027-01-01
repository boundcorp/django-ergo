# ruff: noqa: SLF001

"""Bot runtime implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._facade import facade as _facade

if TYPE_CHECKING:
    from django_ergo.bots.skillset import SkillSet
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.history import SessionSource
    from django_ergo.conversation.models import ConversationSession


class SessionsMixin:
    def always_loaded_chars(self) -> int:
        """Characters paid on every turn: the longest chat's instructions, the
        bodies of ``always_load`` skills and every skill's description."""
        chats = [None, *self.definition.chats]
        longest = max(len(self.instructions_for(chat)) for chat in chats)
        skills = sum(
            len(s.description) + (len(s.body) if s.always_load else 0)
            for s in self.skills
        )
        return longest + skills

    def warn_if_instructions_large(self) -> None:
        """Log (never fail) when always-loaded text passes
        ``DJANGO_ERGO["BOT_INSTRUCTIONS_WARN_CHARS"]``; 0 disables."""
        from django_ergo.settings import api_settings

        limit = int(api_settings.BOT_INSTRUCTIONS_WARN_CHARS or 0)
        size = self.always_loaded_chars()
        if limit and size > limit:
            _facade().logger.warning(
                "%s: always-loaded instructions are %d characters (warn above %d), "
                "paid on every turn. Move procedures into skills and reference "
                "material into docs or kb/ (see docs/building-bots.md, "
                "'Token budget').",
                self.name,
                size,
                limit,
            )

    def instructions_for(self, chat: str | None) -> str:
        """The bot's instructions, plus a chat's own when it has any."""
        extra = self.definition.chat(chat).instructions if chat else ""
        return "\n\n".join(
            part for part in (self.definition.instructions, extra) if part
        )

    @staticmethod
    def chat_name(session: ConversationSession) -> str | None:
        """``main``, a named chat's name, or None for a thread."""
        role = _facade().roles.role(session)
        if role == _facade().MAIN_ROLE:
            return _facade().MAIN
        if role == _facade().CHAT_ROLE:
            return (session.metadata or {}).get("chat")
        return None

    async def create_session(  # noqa: PLR0913
        self,
        user,
        *,
        parent: ConversationSession | None = None,
        title: str = "",
        compaction_mode: str | None = None,
        compaction_config: dict | None = None,
        system_prompt: str | None = None,
        metadata: dict | None = None,
    ) -> ConversationSession:
        """Start a thread session for this bot."""
        mode = _facade().normalize_compaction_mode(
            compaction_mode or self.definition.default_compaction_mode
        )
        if mode not in _facade().CompactionMode.values:
            msg = f"Unknown compaction mode {mode!r}"
            raise ValueError(msg)
        if compaction_config is None:
            compaction_config = (
                dict(self.definition.default_compaction_config)
                if mode == self.definition.default_compaction_mode
                else {}
            )
        return await self._create(
            user=user,
            parent=parent,
            role=_facade().THREAD_ROLE,
            compaction_mode=mode,
            compaction_config=compaction_config,
            system_prompt=system_prompt,
            metadata={**(metadata or {}), **({"title": title} if title else {})},
        )

    def _initial_message_tagging_enabled(self) -> bool:
        raw = getattr(self.definition, "raw", None) or {}
        if (
            "message_tagging_enabled" in raw
            and raw["message_tagging_enabled"] is not None
        ):
            return bool(self.definition.message_tagging_enabled)
        registry = getattr(self, "registry", None)
        reg_default = (
            getattr(registry, "message_tagging_enabled", None)
            if registry is not None
            else None
        )
        if reg_default is not None:
            return bool(reg_default)
        return bool(self.definition.message_tagging_enabled)

    async def _create(  # noqa: PLR0913
        self,
        *,
        user,
        parent,
        role,
        compaction_mode,
        compaction_config,
        system_prompt=None,
        metadata=None,
    ) -> ConversationSession:
        metadata = dict(metadata or {})
        origin = self.inherited_origin(
            parent, metadata.pop(_facade().pools.ORIGIN_KEY, None)
        )
        if origin:
            metadata[_facade().pools.ORIGIN_KEY] = origin
        model = self.session_model_ref(metadata.pop("model", ""))
        engine = await _facade().sync_to_async(self.make_engine, thread_sensitive=True)(
            model=model
        )
        engine_type = (
            getattr(engine, "engine_type", None)
            or (
                await _facade().sync_to_async(self.engine_spec, thread_sensitive=True)(
                    model=model
                )
            ).engine_type
        )
        session = await _facade().ConversationSession.objects.acreate(
            user=user,
            parent=parent,
            bot_name=self.name,
            model=model,
            engine_type=engine_type,
            transport_type=getattr(engine, "transport_type", "api"),
            status="active",
            is_permanent=role in _facade().roles.TOP
            or bool(metadata.get("telegram_thread"))
            or bool(metadata.get("telegram_room")),
            message_tagging_enabled=self._initial_message_tagging_enabled(),
            metadata={**(metadata or {}), "bot_role": role},
            compaction_mode=compaction_mode,
            compaction_config=compaction_config or {},
            system_prompt=(
                self.definition.instructions if system_prompt is None else system_prompt
            ),
        )
        session.session_id = await engine.start_session(session) or ""
        await session.asave(update_fields=["session_id"])
        for plugin in self.plugins:
            await _facade()._maybe_await(plugin.on_session_created(session))
        return session

    def inherited_origin(
        self, parent: ConversationSession | None, given=None
    ) -> list[str]:
        """Privacy policies a new session of this bot inherits: its parent's
        (recorded origin and the parent bot's own), the turn being handled and
        ``given``. PolicyError when this bot isn't approved by them (a
        privacy-restricted chat delegating to a bot outside its policy)."""
        names = list(given or [])
        if parent is not None:
            names += _facade().pools.session_origin(parent)
            registry = getattr(self, "registry", None)
            parent_bot = (
                registry.bots.get(parent.bot_name) if registry is not None else None
            )
            if parent_bot is None and parent.bot_name == self.name:
                parent_bot = self
            if parent_bot is not None:
                names += _facade().pools.bot_policy_names(parent_bot)
            elif parent.bot_name and parent.bot_name != self.name:
                names += [
                    name
                    for name, policy in self.providers.pools.privacy.items()
                    if parent.bot_name in policy.bots
                ]
        names += list(_facade().pools.current_origin())
        names = list(dict.fromkeys(str(n) for n in names))
        if names:
            privacy = _facade().pools.privacy_for(self, None, names)
            _facade().pools.check_delegation(
                _facade().pools.lineage(self), privacy, what=f"bot {self.name!r}"
            )
        own = set(_facade().pools.bot_policy_names(self))
        return [n for n in names if n not in own]

    async def close_session(self, session: ConversationSession) -> None:
        from django_ergo.bots import archival

        await _facade().sync_to_async(archival.archive)(
            session, resolved_by=f"bot:{self.name}", check_pending=True
        )
        for plugin in self.plugins:
            await _facade()._maybe_await(plugin.on_session_closed(session))

    def tool_context(self, session: ConversationSession) -> ToolContext:
        return _facade().ToolContext(
            bot=self,
            session=session,
            user=session.user,
            chat=self.chat_name(session),
        )

    @staticmethod
    def is_root(session: ConversationSession) -> bool:
        """A top-level chat: main or a named chat (not a thread)."""
        return _facade().roles.is_top(session)

    @staticmethod
    def is_main(session: ConversationSession) -> bool:
        return _facade().roles.is_main(session)

    @staticmethod
    def is_window(session: ConversationSession) -> bool:
        """A window chat: only the current turn goes to the model natively."""
        return (session.compaction_config or {}).get("native_history") == "turn"

    def history_sources(
        self,
        session: ConversationSession,
        *,
        ctx: ToolContext | None = None,
        limit: int | None = None,
    ) -> list[SessionSource]:
        """Sessions the history tools can read: all of this user's sessions
        with the bot, from any chat or thread (or current session only for
        restricted actors; verified owner-only sessions for delegated turns)."""
        from django_ergo.bots.policy_review import is_restricted_actor
        from django_ergo.bots.registry import privacy_readable

        if is_restricted_actor(ctx):
            return [_facade().SessionSource(session)]
        delegate_owner = str(
            ((getattr(ctx, "turn", None) or {}).get("delegate_owner")) or ""
        )
        if delegate_owner:
            from django_ergo.bots.delegate import session_owner_only_refusal

            return [
                _facade().SessionSource(s)
                for s in self.sessions()
                .filter(user_id=session.user_id)
                .order_by("-created_at" if limit is not None else "created_at")[:limit]
                if privacy_readable(self, s)
                and not session_owner_only_refusal(
                    s, delegate_owner, registry=self.registry
                )
            ]
        return [
            _facade().SessionSource(s)
            for s in self.sessions()
            .filter(user_id=session.user_id)
            .order_by("-created_at" if limit is not None else "created_at")[:limit]
            if privacy_readable(self, s)
        ]

    def history_scope_note(self, ctx: ToolContext | None) -> str:
        """For a restricted actor: the generic history tools read only this
        chat, and which tool reads the bot's other chats instead (so a model
        does not try them and end up at an approval prompt)."""
        from django_ergo.bots.policy_review import is_restricted_actor
        from django_ergo.bots.policy_review import one_protected_snapshot

        with one_protected_snapshot(self):  # the redirect of the same policy
            if not is_restricted_actor(ctx):
                return ""
            plugin = self.plugin("telegram")
            redirect = str(
                (getattr(plugin, "config", None) or {}).get("history_redirect") or ""
            ).strip()
        note = (
            "On this turn ergo_chat_history_* read only this chat; other chats "
            "cannot be opened with them."
        )
        return f"{note} {redirect}" if redirect else note

    def linked_source(
        self,
        session: ConversationSession,
        session_id: str,
        *,
        ctx: ToolContext | None = None,
    ) -> SessionSource | None:
        """A chat someone linked to (ergo_chat_history_open_link): any bot's chat
        of the same person, which is what they can open in the web app. A chat
        of a private bot opens only for that bot. Restricted actors may only
        open their current session; delegated turns only open verified
        owner-only sessions of owner-only bots."""
        from django_ergo.bots.policy_review import is_restricted_actor
        from django_ergo.bots.registry import closed_to

        if is_restricted_actor(ctx):
            return (
                _facade().SessionSource(session)
                if str(session_id) == str(session.pk)
                else None
            )
        if session.user_id is None:
            return None
        linked = (
            _facade()
            .ConversationSession.objects.filter(pk=session_id, user_id=session.user_id)
            .exclude(bot_name="")
            .first()
        )
        if linked is None or closed_to(self, linked):
            return None
        delegate_owner = str(
            ((getattr(ctx, "turn", None) or {}).get("delegate_owner")) or ""
        )
        if delegate_owner:
            from django_ergo.bots.delegate import delegate_bot_owner_only
            from django_ergo.bots.delegate import session_owner_only_refusal

            target_bot = (
                self
                if linked.bot_name == self.name
                else (
                    self.registry.get(linked.bot_name)
                    if self.registry is not None and linked.bot_name in self.registry
                    else None
                )
            )
            if not delegate_bot_owner_only(target_bot, delegate_owner):
                return None
            if session_owner_only_refusal(
                linked, delegate_owner, registry=self.registry
            ):
                return None
        return _facade().SessionSource(linked)

    def skillset(
        self, session: ConversationSession, *, turn: dict | None = None
    ) -> SkillSet:
        """The chat's skills for this turn (see bots.skillset).

        ``turn`` is the turn's metadata, given to its tools as ``ctx.turn`` (and
        so ``ctx.owner_turn``); a resumed turn carries only immutable provenance.
        """
        from django_ergo.bots.policy_review import allowed_skills_for_actor
        from django_ergo.bots.skillset import ALWAYS

        ctx = self.tool_context(session)
        ctx.turn = dict(turn or {})
        message = ctx.turn.pop("_skill_message", "")
        chat = self.chat_name(session)
        always = set(
            self.definition.chat(chat).skills if chat else self.definition.thread_skills
        )
        # A session can name its own (a channel's thread, see plugins.telegram).
        always |= set((session.metadata or {}).get("always_skills") or [])
        turn_count = (
            session.structured_calls.filter(kind="chat_reply").count()
            if session.pk is not None
            else 0
        )

        def save(state: dict) -> None:
            _facade().update_metadata(session, updates={_facade().STATE_KEY: state})

        def save_auto(auto_list: list[str]) -> None:
            _facade().update_metadata(
                session, updates={_facade().AUTO_STATE_KEY: auto_list}
            )

        skill_defs = self.skill_defs
        state = (session.metadata or {}).get(_facade().STATE_KEY)
        auto_state = (session.metadata or {}).get(_facade().AUTO_STATE_KEY)
        persist_fn = save if session.pk is not None else None
        persist_auto_fn = save_auto if session.pk is not None else None
        allowed = allowed_skills_for_actor(ctx)
        if allowed is not None:
            permitted = allowed | {ALWAYS}
            skill_defs = [s for s in skill_defs if s.name in permitted]
            always &= permitted
            if isinstance(state, dict):
                order = [n for n in state.get("_active_order", []) if n in permitted]
                state = {k: v for k, v in state.items() if k in permitted}
                state["_active_order"] = order
            elif isinstance(state, list):
                state = [name for name in state if name in permitted]
            else:
                state = {}
            if isinstance(auto_state, list):
                auto_state = [name for name in auto_state if name in permitted]
            else:
                auto_state = []
            # Restricted turns must neither see nor overwrite super_admin skill state.
            persist_fn = None
            persist_auto_fn = None

        return _facade().SkillSet(
            ctx,
            skill_defs,
            offered=_facade()._service_turn_tools(ctx),
            message=message,
            always=always,
            unload_after_turns=self.definition.unload_after_turns,
            auto_idle_turns=self.definition.preturn_router.idle_turns,
            turn=turn_count,
            save=persist_fn,
            state=state,
            auto_skills=auto_state if isinstance(auto_state, list) else (),
            save_auto=persist_auto_fn,
        )
