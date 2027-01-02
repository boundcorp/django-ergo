# ruff: noqa: F401, E402, TC001

"""Bot runtime: a loaded bot definition with its tools, plugins and sessions.

    bot = Bot.load("bots/kitchen")
    main = await bot.main_session(user)
    result = await bot.ask(main, "What's for dinner?")
    result.reply   # ChatReply: a message, or a question with suggestions

Every turn is a chat reply: a structured call against the session (see
``conversation.chat_reply``). The bot uses its tools, then answers with a
``ChatReply``.

Each (bot, user) pair has a main chat, plus one chat per named chat in
bot.yaml (``chats:``). All keep native history with token-based compaction.
Main and named chats can read every session this bot has with the user.
Threads are child sessions using the bot's default compaction policy. A chat's tools come from its skills (see
``bots.skillset``), loaded when needed.

Engines are built per turn from the definition. The API key is read from
the environment variable named in ``engine.api_key_env`` and is never
written to the session.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import os
import time
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async
from django.utils.module_loading import import_string

from django_ergo.bots import messaging
from django_ergo.bots import page_actions
from django_ergo.bots import pools
from django_ergo.bots.admission_drain import async_execution
from django_ergo.bots.definition import MAIN
from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.definition import PluginSpec
from django_ergo.bots.plugins import BotPlugin
from django_ergo.bots.plugins import resolve_plugin_class
from django_ergo.bots.providers import Providers
from django_ergo.bots.routing import DEFAULT_EFFORT
from django_ergo.bots.routing import EFFORTS
from django_ergo.bots.routing import ensure_compiled
from django_ergo.bots.routing import is_auto
from django_ergo.bots.routing import pick_model as route_model
from django_ergo.bots.routing import record_switch
from django_ergo.bots.routing import retry_model as routing_retry_model
from django_ergo.bots.routing import tier_of
from django_ergo.bots.skills import Skill
from django_ergo.bots.skills import library_skills
from django_ergo.bots.skills import load_skills
from django_ergo.bots.skillset import AUTO_STATE_KEY
from django_ergo.bots.skillset import STATE_KEY
from django_ergo.bots.skillset import SkillDef
from django_ergo.bots.skillset import SkillSet
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.bots.tools import ToolContext
from django_ergo.bots.tools import load_tool_module
from django_ergo.conversation import roles
from django_ergo.conversation.budget import TurnBudget
from django_ergo.conversation.budget import apply_budget
from django_ergo.conversation.chat_reply import ChatReply
from django_ergo.conversation.chat_reply import chat_reply_spec
from django_ergo.conversation.context import AutoRecallContextSource
from django_ergo.conversation.context import ContextBuilder
from django_ergo.conversation.context import MessageContextSource
from django_ergo.conversation.context import TextContextSource
from django_ergo.conversation.history import SessionSource
from django_ergo.conversation.history_search_toolkit import MessageHistoryToolkit
from django_ergo.conversation.identity import thread_message_identity
from django_ergo.conversation.inference_policy import FIREWORKS
from django_ergo.conversation.inference_policy import PRIVATE_ENGINE_TYPES
from django_ergo.conversation.inference_policy import PRIVATE_RESERVED_CONFIG
from django_ergo.conversation.inference_policy import PolicyError
from django_ergo.conversation.inference_policy import mint_grant
from django_ergo.conversation.metadata import update_metadata
from django_ergo.conversation.models import CompactionMode
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import normalize_compaction_mode
from django_ergo.conversation.runtime import EngineSpec
from django_ergo.conversation.runtime import build_engine
from django_ergo.conversation.runtime import get_default_engine_spec
from django_ergo.conversation.structured import StructuredCallError
from django_ergo.conversation.structured import resume_structured_call
from django_ergo.conversation.structured import run_structured_call
from django_ergo.protected_env import is_protected_env

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from typing import Any

    from django_ergo.bots.registry import BotRegistry
    from django_ergo.bots.tools import PageAction
    from django_ergo.bots.tools import ToolModule
    from django_ergo.conversation.attachments import Attachment
    from django_ergo.conversation.engine import Engine
    from django_ergo.conversation.inference_policy import PrivatePool
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.runner import PendingApproval
    from django_ergo.conversation.structured import StructuredCallResult
    from django_ergo.conversation.structured import TurnControl
    from django_ergo.conversation.toolkit import Toolkit

logger = logging.getLogger(__name__)

MAIN_ROLE = roles.MAIN
CHAT_ROLE = roles.CHAT
THREAD_ROLE = roles.THREAD
# Session metadata: the compaction settings bot.yaml last gave a chat.
COMPACTION_KEY = "bot_compaction"
ROOT_ROLE = MAIN_ROLE  # the main chat was called the root


@dataclass
class TurnResult:
    session: ConversationSession
    call: StructuredCall | None = None
    reply: ChatReply | None = None
    approvals: list[PendingApproval] = field(default_factory=list)

    @classmethod
    def from_call(cls, session, result: StructuredCallResult) -> TurnResult:
        return cls(
            session=session,
            call=result.call,
            reply=result.parsed,
            approvals=list(result.approvals),
        )

    @property
    def text(self) -> str:
        return self.reply.text if self.reply else ""

    @property
    def suggestions(self) -> list[str]:
        return list(self.reply.suggestions) if self.reply else []

    @property
    def needs_approval(self) -> bool:
        metadata = (self.call.metadata or {}) if self.call is not None else {}
        return (
            bool(self.approvals)
            or bool(metadata.get("pending_attention"))
            or (
                metadata.get("attention_continuation", {}).get("state")
                in {"pending", "enqueued"}
            )
        )

    @property
    def error(self) -> str:
        return self.call.error if self.call else ""


from .context import ContextMixin
from .continuations import ContinuationsMixin
from .dispatch import DispatchMixin
from .engines import EnginesMixin
from .helpers import _as_list
from .helpers import _maybe_await
from .helpers import _service_turn_tools
from .helpers import with_effort
from .refusal import _carried_origin_for_call
from .refusal import _notice_target_fields
from .refusal import _refusal_notice_outbox_spec
from .refusal import _refusal_side_effects_settled
from .refusal import _resume_pending_delegate_refusal
from .refusal import delegate_refusal_needs_settlement
from .refusal import refuse_delegate_call
from .refusal import refuse_delegate_recovery
from .refusal import refuse_delegate_resume
from .refusal import service_refusal_needs_settlement
from .refusal import settle_failed_service_call
from .retrievers import RetrieversMixin
from .routing import RoutingMixin
from .sessions import SessionsMixin
from .skills import SkillsMixin
from .turns import TurnsMixin


class Bot(
    SkillsMixin,
    RoutingMixin,
    EnginesMixin,
    DispatchMixin,
    SessionsMixin,
    ContextMixin,
    RetrieversMixin,
    TurnsMixin,
    ContinuationsMixin,
):
    root_session = DispatchMixin.main_session  # The main chat used to be the root.

    def __init__(
        self,
        definition: BotDefinition,
        *,
        engine_factory: Callable[[], Engine] | None = None,
        registry: BotRegistry | None = None,
        preturn_router_client: Any = None,
    ):
        self.definition = definition
        self.name = definition.name
        self.registry = registry
        self.parent_name = ""  # set by the registry for nested bot folders
        self._engine_factory = engine_factory
        self._preturn_router_client = preturn_router_client
        self.tool_modules: list[ToolModule] = [
            load_tool_module(path, definition.name) for path in definition.tool_files
        ]
        # @bot_task functions from the tool files, by name (see bots.background).
        self.tasks = {
            name: fn
            for module in self.tool_modules
            for name, fn in module.tasks.items()
        }
        self.skills: list[Skill] = load_skills(definition.skills_dir)
        named = self._named_skills()
        # Default skills nothing named: left out quietly if they don't fit.
        self.default_skills = self._default_skills() - named
        self.skills += library_skills(
            named | self.default_skills, exclude={s.name for s in self.skills}
        )
        self.tables = []
        if definition.table_files:
            from django_ergo.bots.tables import load_tables

            self.tables = load_tables(
                definition.name, definition.root_dir, definition.table_files
            )
        self.toolkit_factories = [
            import_string(path.replace(":", "."))
            for path in definition.toolkit_factories
        ]
        specs = list(definition.plugins)
        kb_folder = definition.root_dir / "kb" if definition.root_dir else None
        if (
            kb_folder is not None
            and kb_folder.is_dir()
            and not any(spec.name == "ergo_kb" for spec in specs)
        ):
            # A kb/ folder in the bot folder is its knowledge base.
            specs.append(PluginSpec("ergo_kb", {"path": "kb"}))
        specs = self._with_skill_plugins(specs)
        messaging.KNOWN_BOTS[definition.name] = self
        from django_ergo.bots.message_tags import install_auto_tag_hook

        install_auto_tag_hook()
        self.warn_if_instructions_large()
        self.plugins: list[BotPlugin] = [
            resolve_plugin_class(spec.name)(self, spec.config) for spec in specs
        ]
        for plugin in self.plugins:
            plugin.on_load()
        # Skill folders that ship tools.py
        self.skill_tool_modules = {
            skill.name: load_tool_module(skill.tools_file, definition.name)
            for skill in self.skills
            if skill.tools_file is not None
        }
        for module in self.skill_tool_modules.values():
            self.tasks.update(module.tasks)
        # @page_action functions pages may call as the viewer, by name (see bots.page_actions).
        self.page_actions: dict[str, PageAction] = {}
        for module in [*self.tool_modules, *self.skill_tool_modules.values()]:
            for action_name, action in module.page_actions.items():
                if self.page_actions.setdefault(action_name, action) is not action:
                    msg = f"{definition.name}: two page actions named {action_name!r}"
                    raise ValueError(msg)
        self.skill_defs: list[SkillDef] = self._skill_defs()
