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


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def with_effort(config: dict, engine_type: str, transport: str, picked: str) -> None:
    """Put a chat's reasoning effort in an engine config. Subscription CLIs
    (Claude Code, Codex) run at ``picked``, else the configured effort, else
    medium. The OpenAI API takes ``picked`` as ``reasoning_effort``; other
    engines have no effort setting."""
    if transport == "cli":
        config["effort"] = (
            picked
            or config.get("effort")
            or config.get("reasoning_effort")
            or DEFAULT_EFFORT
        )
    elif engine_type in ("openai", "google") and picked:
        config["reasoning_effort"] = picked


class Bot:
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

    def _named_skills(self) -> set[str]:
        """Every skill name bot.yaml or the bot's skills mention (for the library)."""
        definition = self.definition
        names = set(definition.skill_includes) | set(definition.thread_skills)
        for chat in definition.chats.values():
            names |= set(chat.skills)
        for required in definition.skill_requires.values():
            names |= set(required)
        for skill in self.skills:
            names |= set(skill.requires)
        return names

    def _default_skills(self) -> set[str]:
        """``DJANGO_ERGO["DEFAULT_SKILLS"]`` for this bot, minus what bot.yaml excludes."""
        from django_ergo.settings import api_settings

        definition = self.definition
        if definition.root_dir is None or not definition.use_default_skills:
            return set()
        return {str(n) for n in api_settings.DEFAULT_SKILLS or []} - set(
            definition.skill_excludes
        )

    def _with_skill_plugins(self, specs: list[PluginSpec]) -> list[PluginSpec]:
        """Add the plugins skills ask for; refuse settings that contradict bot.yaml."""
        specs = [PluginSpec(spec.name, dict(spec.config)) for spec in specs]
        for skill in list(self.skills):
            wanted_specs = []
            clash = ""
            for name, wanted in skill.plugins.items():
                cls = resolve_plugin_class(name)
                spec = next(
                    (s for s in specs if resolve_plugin_class(s.name) is cls), None
                )
                for key, value in wanted.items():
                    if spec is not None and key in spec.config:
                        if spec.config[key] != value:
                            clash = (
                                f"Skill {skill.name} needs {name} with {key}: {value}, "
                                f"but bot.yaml sets {key}: {spec.config[key]}"
                            )
                wanted_specs.append((name, spec, wanted))
            if clash:
                if skill.name in self.default_skills:
                    logger.warning(
                        "%s: leaving out default skill (%s)", self.name, clash
                    )
                    self.skills.remove(skill)
                    continue
                raise ValueError(clash)
            for name, spec, wanted in wanted_specs:
                if spec is None:
                    specs.append(PluginSpec(name, dict(wanted)))
                else:
                    spec.config.update(wanted)
        return specs

    def _skill_defs(self) -> list[SkillDef]:
        """Everything this bot can load, as skills (see bots.skillset)."""
        from django_ergo.bots.orchestrator import ORCHESTRATION_INSTRUCTIONS
        from django_ergo.bots.orchestrator import orchestrator_toolkit
        from django_ergo.bots.orchestrator import upward_toolkit
        from django_ergo.bots.overview import OverviewSource

        requires = self.definition.skill_requires
        defs = [
            SkillDef(
                "history",
                "Read and search this conversation and your other chats with this person",
                toolkits=lambda ctx: [
                    MessageHistoryToolkit(
                        [SessionSource(ctx.session)],
                        source_loader=lambda ctx=ctx: self.history_sources(
                            ctx.session, ctx=ctx
                        ),
                        link_loader=lambda session_id, ctx=ctx: self.linked_source(
                            ctx.session, session_id, ctx=ctx
                        ),
                        scope_note=self.history_scope_note(ctx),
                        tag_catalog=self.definition.message_tags or None,
                    )
                ],
                always=True,
                source="built-in",
            )
        ]
        from django_ergo.bots.workers import worker_toolkit

        defs.append(
            SkillDef(
                "workers",
                "Long-running background work this chat started: list, start and cancel it",
                toolkits=lambda ctx: [worker_toolkit(self, ctx)],
                always=True,
                source="built-in",
            )
        )
        from django_ergo.bots.cycle_time import ETA_INSTRUCTIONS
        from django_ergo.bots.cycle_time import eta_toolkit

        defs.append(
            SkillDef(
                "eta",
                "Estimate delivery time and track ETA drift",
                instructions=ETA_INSTRUCTIONS,
                toolkits=lambda ctx: [eta_toolkit(ctx)],
                always=True,
                source="built-in",
            )
        )

        from django_ergo.bots.todos import todo_skills

        defs.extend(todo_skills(self))
        from django_ergo.bots.wakes import wake_skills

        defs.extend(wake_skills())
        from django_ergo.bots.live_watch import live_skills

        defs.extend(live_skills())
        from django_ergo.bots.attention import attention_skills

        defs.extend(attention_skills())
        from django_ergo.bots.agents import AGENTS_INSTRUCTIONS
        from django_ergo.bots.agents import agent_toolkit
        from django_ergo.bots.agents import managers
        from django_ergo.bots.model_choice import MODELS_INSTRUCTIONS
        from django_ergo.bots.model_choice import models_toolkit

        defs.append(
            SkillDef(
                "models",
                "List the model tiers and models you may hand a sub-agent or task "
                "you start, and what routing picks for each now",
                instructions=MODELS_INSTRUCTIONS,
                toolkits=lambda ctx: [models_toolkit(self, ctx)],
                requires=requires.get("models", []),
                source="built-in",
            )
        )
        if managers(self):
            defs.append(
                SkillDef(
                    "agents",
                    "Start coding agents (Codex, Claude Code, omp) on tasks, answer "
                    "their questions and stop them",
                    instructions=AGENTS_INSTRUCTIONS,
                    toolkits=lambda ctx: [agent_toolkit(self, ctx)],
                    requires=["models", *requires.get("agents", [])],
                    source="built-in",
                )
            )
        if self.definition.root_dir is not None:
            from django_ergo.bots.introspection import introspection_toolkit

            defs.append(
                SkillDef(
                    "introspection",
                    "Read your own config, instructions, tool code and files (read-only), "
                    "and Ergo's source",
                    toolkits=lambda ctx: [introspection_toolkit(self, ctx)],
                    source="built-in",
                )
            )
        if self.definition.orchestration:
            defs.append(
                SkillDef(
                    "orchestration",
                    "Delegate to your threads and to other bots, and check on them",
                    instructions=ORCHESTRATION_INSTRUCTIONS,
                    toolkits=lambda ctx: [orchestrator_toolkit(ctx)],
                    context=lambda ctx, message: [OverviewSource(ctx)],
                    source="built-in",
                )
            )
        else:
            # Upward messages are always allowed (bots.orchestrator).
            defs.append(
                SkillDef(
                    "upward",
                    "Message your main chat, or your parent bot's main chat",
                    toolkits=lambda ctx: [upward_toolkit(ctx)],
                    always=True,
                    source="built-in",
                )
            )
        from django_ergo.bots.tables import table_skill

        if skill := table_skill(self.tables, requires.get("tables", [])):
            defs.append(skill)
        for module in self.tool_modules:
            name = module.path.stem
            doc = (inspect.getdoc(module.module) if module.module else "") or ""
            defs.append(
                SkillDef(
                    name,
                    doc.splitlines()[0] if doc else f"Tools from {module.path.name}",
                    toolkits=lambda ctx, module=module: self._module_toolkits(
                        module, ctx
                    ),
                    requires=requires.get(name, []),
                    source=f"tools/{module.path.name}",
                )
            )
        for path, factory in zip(
            self.definition.toolkit_factories, self.toolkit_factories, strict=True
        ):
            name = path.replace(":", ".").rsplit(".", 1)[-1]
            defs.append(
                SkillDef(
                    name,
                    (inspect.getdoc(factory) or "").split("\n")[0]
                    or f"Tools from {path}",
                    toolkits=lambda ctx, factory=factory: _as_list(factory(ctx)),
                    requires=requires.get(name, []),
                    source=path,
                )
            )
        for plugin in self.plugins:
            if type(plugin).toolkits is BotPlugin.toolkits:
                continue  # a plugin without tools (e.g. telegram) isn't a skill
            defs.append(
                SkillDef(
                    plugin.skill_name,
                    plugin.description or f"The {plugin.name} plugin",
                    instructions=plugin.skill_instructions,
                    toolkits=lambda ctx, plugin=plugin: plugin.toolkits(ctx) or [],
                    context=lambda ctx, message, plugin=plugin: (
                        plugin.context_sources(ctx, message) or []
                    ),
                    hint=plugin.skill_hint,
                    requires=[
                        *plugin.skill_requires,
                        *requires.get(plugin.skill_name, []),
                    ],
                    source=f"plugin {plugin.name}",
                )
            )
        for skill in self.skills:
            module = self.skill_tool_modules.get(skill.name)
            defs.append(
                SkillDef(
                    skill.name,
                    skill.description,
                    instructions=skill.body,
                    toolkits=(
                        lambda ctx, module=module: self._module_toolkits(module, ctx)
                    )
                    if module
                    else None,
                    requires=[*skill.requires, *requires.get(skill.name, [])],
                    always=skill.always_load,
                    source=("ergo:skill_library/" if skill.library else "skills/")
                    + (
                        skill.path.parent.name
                        if skill.path.name == "SKILL.md"
                        else skill.path.name
                    ),
                )
            )
        return defs

    def code(self, relative: str):
        """A Python file inside the bot folder, imported once (for schedule ``run`` steps)."""
        from django_ergo.bots.definition import _inside

        root = self.definition.root_dir
        if root is None:
            msg = "This bot wasn't loaded from a folder"
            raise ValueError(msg)
        path = _inside(root, relative)
        if path.suffix != ".py" or not path.is_file():
            msg = f"No Python file {relative} in the bot folder"
            raise ValueError(msg)
        for module in self.tool_modules:
            if module.path == path:
                return module.module
        if path in self.definition.table_files:
            from django_ergo.bots.tables import MODULES

            return MODULES[path]
        cache = self.__dict__.setdefault("_code", {})
        if path not in cache:
            cache[path] = load_tool_module(path, self.name).module
        return cache[path]

    def table(self, name: str):
        """One of this bot's tables (a Django model) by class name, any case."""
        for model in self.tables:
            if model.__name__.lower() == str(name).lower():
                return model
        known = ", ".join(t.__name__ for t in self.tables) or "none"
        msg = f"{self.name} has no table {name!r} (tables: {known})"
        raise LookupError(msg)

    @staticmethod
    def _module_toolkits(module: ToolModule, ctx: ToolContext) -> list[Toolkit]:
        toolkits: list[Toolkit] = (
            [FunctionToolkit(module.tools, ctx)] if module.tools else []
        )
        if module.toolkit_factory is not None:
            toolkits.extend(_as_list(module.toolkit_factory(ctx)))
        return toolkits

    @classmethod
    def load(cls, path: str | Path, **kwargs) -> Bot:
        return cls(BotDefinition.load(path), **kwargs)

    def plugin(self, name: str) -> BotPlugin | None:
        for plugin in self.plugins:
            if plugin.name == name:
                return plugin
        return None

    # -- engines -----------------------------------------------------------

    @property
    def providers(self) -> Providers:
        """providers.yaml as it is now: a bot built before a reload reads the
        registry that replaced its own (``BotRegistry.latest``)."""
        registry = getattr(self, "registry", None)
        if registry is None:
            return Providers()
        latest = getattr(registry, "latest", None)
        return (latest() if callable(latest) else registry).providers

    @property
    def private_pool(self) -> PrivatePool | None:
        """The private pool this bot is allowlisted in (providers.yaml), if any:
        its ancillary calls and compaction then stay in that pool. A bot nested
        in an allowlisted bot's folder inherits its pool."""
        return self.providers.private_pool_for(
            self.name, tuple(pools.lineage(self)[1:])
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
        pool.check_bot(self.name, tuple(pools.lineage(self)[1:]))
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
        elif ref and not self.providers.pools.legacy and not is_auto(ref):
            # A pin must be a route of the chat's active pool (and privacy).
            pools.select_route(self, session, ref=ref, record=False)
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
            update_metadata(session, remove=("retry_route",), update_fields=fields)
        else:
            session.save(update_fields=fields)

    def session_effort(self, session: ConversationSession | None) -> str:
        """The reasoning effort picked for this chat ("" = the default)."""
        effort = (getattr(session, "metadata", None) or {}).get("effort", "")
        return effort if effort in EFFORTS else ""

    def pick_effort(self, session: ConversationSession, effort: str) -> None:
        """Set the reasoning effort a chat's next turns use ("" = the default,
        medium). It applies on whichever model the chat is on. Runs the ORM."""
        if effort and effort not in EFFORTS:
            msg = f"Effort must be one of {', '.join(EFFORTS)}"
            raise ValueError(msg)
        meta = dict(session.metadata or {})
        if effort:
            meta["effort"] = effort
            session.metadata = meta
            update_metadata(
                session,
                updates={"effort": effort},
                update_fields=["metadata", "updated_at"],
            )
        else:
            meta.pop("effort", None)
            session.metadata = meta
            update_metadata(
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
        if not is_auto(ref):
            if "retry_route" in (session.metadata or {}):
                session.metadata = {**session.metadata}
                session.metadata.pop("retry_route")
                update_metadata(
                    session,
                    remove=("retry_route",),
                    update_fields=["metadata", "updated_at"],
                )
            return ""
        ensure_compiled(
            self.providers,
            lambda: self.make_engine(model=self.resolve_ref("auto/small", None)),
        )
        pending = (session.metadata or {}).get("retry_route")
        if pending is not None:
            meta = dict(session.metadata)
            meta.pop("retry_route")
            session.metadata = meta
            update_metadata(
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
                    and model in self.providers.routing.tiers.get(tier_of(ref), [])
                    and not self.providers.is_private(model)
                    and found
                    and found[0].available
                ):
                    return self.providers.check_public(model, where=ref)
        before = (session.metadata or {}).get("routed_model", "")
        picked = self.providers.check_public(
            route_model(self.providers, tier_of(ref), before), where=ref
        )
        self._set_routed(session, tier_of(ref), picked)
        return picked

    def _check_switched_on(self, ref: str) -> None:
        """PoolRefusal for a pinned model whose provider is switched off."""
        if not ref or is_auto(ref) or self.providers.is_private(ref):
            return
        found = self.providers.find(ref)
        if found is None:
            return
        provider = found[0]
        if not pools.provider_enabled(provider):
            msg = f"{ref}: {provider.name} is switched off; pick another model"
            raise pools.PoolRefusal(pools.PROVIDER_DISABLED, msg)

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
                decision = pools.select_route(self, session, ref=before, current=before)
                decision.tier = tier_of(ref)
            else:
                decision = pools.select_route(
                    self, session, ref=ref, current=before, exclude=exclude
                )
        except pools.PoolRefusal as refusal:
            meta[pools.SESSION_REFUSAL_KEY] = refusal.as_dict()
            session.metadata = meta
            update_metadata(
                session,
                updates={pools.SESSION_REFUSAL_KEY: refusal.as_dict()},
                remove=("retry_route",),
                update_fields=["metadata", "updated_at"],
            )
            raise
        # select_route may update session.metadata (chat-scoped rollover or auto-return).
        route_summary = decision.summary()
        meta = dict(session.metadata or {})
        meta.pop("retry_route", None)
        meta.pop(pools.SESSION_REFUSAL_KEY, None)
        meta[pools.SESSION_ROUTE_KEY] = route_summary
        session.metadata = meta
        session._ergo_decision = decision  # noqa: SLF001 - this turn's spend authority
        if not is_auto(ref):
            update_metadata(
                session,
                updates={pools.SESSION_ROUTE_KEY: route_summary},
                remove=("retry_route", pools.SESSION_REFUSAL_KEY),
                update_fields=["metadata", "updated_at"],
            )
            return ""
        if decision.route == before:
            update_metadata(
                session,
                updates={pools.SESSION_ROUTE_KEY: route_summary},
                remove=("retry_route", pools.SESSION_REFUSAL_KEY),
                update_fields=["metadata", "updated_at"],
            )
            return decision.route
        self._set_routed(
            session,
            tier_of(ref),
            decision.route,
            decision.reason,
            extra_updates={pools.SESSION_ROUTE_KEY: route_summary},
            extra_remove=("retry_route", pools.SESSION_REFUSAL_KEY),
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
            record_switch(self.providers, session, tier, before, picked, reason)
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
        update_metadata(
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
        if not is_auto(ref):
            return ""
        failed = self.resolve_ref(ref, session)
        if not self.providers.pools.legacy and not self.providers.is_private(ref):
            from django_ergo.bots.routing import is_limit_error
            from django_ergo.bots.routing import is_refusal_error

            if not (is_limit_error(error) or is_refusal_error(error)):
                return ""
            try:
                decision = pools.select_route(
                    self, session, ref=ref, exclude=(failed,), record=False
                )
            except pools.PoolRefusal:
                return ""  # nothing else allowed (other pools only through the rollover gates)
            return decision.route
        retry = routing_retry_model(self.providers, tier_of(ref), failed, error)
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
        if not self.providers.pools.legacy and is_auto(ref):
            # The retry target must still be a usable route of the active pool.
            pools.select_route(self, session, ref=model, record=False)
            tier_models = [model]
        else:
            tier_models = self.providers.routing.tiers.get(tier_of(ref), [])
        if (
            not is_auto(ref)
            or model not in tier_models
            or self.providers.is_private(model)
        ):
            msg = f"{model!r} isn't a model in this chat's tier"
            raise ValueError(msg)
        self._set_routed(session, tier_of(ref), model, reason, retry_ref=ref)

    def resolve_ref(self, ref: str, session: ConversationSession | None) -> str:
        """``auto/<tier>`` as a concrete model: the one routed for this chat,
        else the tier's first available one. Never a private model. No ORM."""
        if not is_auto(ref):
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
        tier = self.providers.routing.tiers.get(tier_of(ref), [])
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
        default = get_default_engine_spec()
        ref = model or self.session_model(session) or self.model_ref()
        privacy = pools.privacy_for(self, session)
        if privacy.restricted and not privacy.permits(ref):
            msg = (
                f"Bot {self.name!r}: privacy policy {privacy.label()} doesn't allow "
                f"{ref or 'its default engine'} for this work"
            )
            raise PolicyError(msg)
        configured = str(self.definition.engine_config.get("model") or "")
        if not self.private_pool and self.providers.is_private(configured):
            self.private_target(configured)
        if self.private_pool:
            from django_ergo.bots.model_choice import MODEL
            from django_ergo.bots.model_choice import check

            if not ref:
                msg = f"Bot {self.name!r} needs a private pool model"
                raise PolicyError(msg)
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
        if engine_type in PRIVATE_ENGINE_TYPES:
            msg = (
                f"Bot {self.name!r}: the {engine_type} engine is only reachable "
                "through a private pool selector (private_pools in providers.yaml)"
            )
            raise PolicyError(msg)
        if is_protected_env(key_env) and not (
            engine_type == "fireworks_metered" and key_env == "FIREWORKS_API_KEY"
        ):
            msg = f"Bot {self.name!r}: {key_env} is reserved for private inference"
            raise PolicyError(msg)
        with_effort(config, engine_type, transport, self.session_effort(session))
        if key_env:
            self._add_key(config, engine_type, key_env)
        if ref and self.providers.find(ref) and self.providers.find(ref)[0].account:
            config["_pool_account"] = self.providers.find(ref)[0].account
        return EngineSpec(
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
            if not os.environ.get(key_env):
                msg = f"Bot {self.name!r} needs the {key_env} environment variable"
                raise RuntimeError(msg)
            config["api_key_env"] = key_env
            return
        key = os.environ.get(key_env)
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
        reserved = sorted(PRIVATE_RESERVED_CONFIG & set(extra))
        if reserved or self.definition.api_key_env:
            names = ", ".join(reserved) or "api_key_env"
            msg = (
                f"Bot {self.name!r}: {names} can't be set for a private pool model "
                "(its endpoint, key and model come from providers.yaml)"
            )
            raise PolicyError(msg)
        return EngineSpec(
            engine_type=FIREWORKS,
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
        result = await run_structured_call(
            spec,
            text[:4000],
            user=user,
            engine=self.make_ancillary_engine(
                session,
                purpose="new_thread_metadata",
                use_session=False,
                decision=await sync_to_async(
                    self.ancillary_decision, thread_sensitive=True
                )(session, pools.TITLE),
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
                raise PolicyError(msg)
            return self.make_engine(session, model=pool.name, purpose=purpose)
        selected_session = session if use_session else None
        ref = self.session_model(selected_session) or self.model_ref()
        if self.providers.is_private(ref):
            msg = "Private ancillary inference is restricted to a private pool's allowed_bots"
            raise PolicyError(msg)
        privacy = pools.privacy_for(self, session)
        if privacy.restricted:
            msg = (
                f"Privacy policy {privacy.label()} covers this chat; {self.name} has "
                "no approved model for its ancillary calls"
            )
            raise PolicyError(msg)
        model = decision.route if decision is not None else ""
        if purpose == "compaction" and decision is None:
            model = self._compaction_ref(ref)
            if model and not self.providers.pools.legacy:
                decision = pools.select_route(
                    self, session, ref=model, consumer=pools.COMPACTION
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
            decision = self.ancillary_decision(session, pools.COMPACTION)
            return self.make_ancillary_engine(
                session, purpose="compaction", decision=decision
            )

        return build

    def _delegate_compaction_engine_factory(
        self, session: ConversationSession
    ) -> Callable[[], Engine]:
        return self._public_compaction_engine_factory(session)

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
            privacy = pools.privacy_for(self, privacy_session)
            if privacy.restricted and not self.private_pool:
                msg = f"Privacy policy {privacy.label()} covers this chat"
                raise PolicyError(msg)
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
                raise PolicyError(msg)
            engine = self._engine_factory()
        else:
            engine = build_engine(spec)
        if getattr(engine, "delegates_turn", False):
            from django_ergo.bots.delegate import make_bot_owner_only_checker

            engine.bot_owner_only = make_bot_owner_only_checker(self.registry)
        if skipped is not None:
            engine._delegate_skipped = skipped  # noqa: SLF001
        # The route this engine was built for: a service turn's free-only check
        # reads it here rather than selecting a route a second time.
        engine._ergo_engine_spec = spec  # noqa: SLF001
        if spec.engine_type == FIREWORKS and hasattr(engine, "authorize"):
            # The only place a grant is minted: from this bot's own reviewed
            # config or its chat's selection, for this engine (this turn) only.
            ref = model or self.session_model(session) or self.model_ref()
            pool, _alias, _model_id = self.private_target(ref)
            engine.authorize(
                mint_grant(
                    pool,
                    bot=self.name,
                    selector=ref,
                    user_id=getattr(session, "user_id", None),
                    session_id=getattr(session, "pk", None),
                    purpose=purpose,
                    lineage=tuple(pools.lineage(self)[1:]),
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
            cached = session is not None and ConversationSession.user.is_cached(session)
            user = session.user if cached else None
            engine.message_timezone = ToolContext(bot=self, user=user).timezone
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
                raise PolicyError(msg)
            return decision, model
        if model and model != decision.route:
            msg = (
                f"Pool {decision.pool!r} selected {decision.route}, not {model}; "
                "refusing to build another engine"
            )
            raise PolicyError(msg)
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
            raise PolicyError(msg)

    def _attach_spend_guard(self, engine, spec, session, decision, purpose) -> None:
        """Metered public routes send only with a pool decision's guard, on an
        engine that enforces it (``spend_adapter``); anything else refuses."""
        if spec.engine_type in PRIVATE_ENGINE_TYPES:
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
            raise PolicyError(msg)
        if spec.transport_type != "api":
            return
        if provider is None:
            engine.spend_guard = pools.deny_guard(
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
        engine.spend_guard = pools.deny_guard(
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
        if consumer == pools.COMPACTION:
            ref = self._compaction_ref(self.session_model(session) or ref)
        if not ref or self.providers.is_private(ref):
            return None
        return pools.select_route(self, session, ref=ref, consumer=consumer)

    # -- sessions ----------------------------------------------------------

    def sessions(self, user=None):
        """This bot's sessions, optionally for one user."""
        qs = ConversationSession.objects.filter(bot_name=self.name)
        if user is not None:
            qs = qs.filter(user=user)
        return qs

    async def main_session(self, user) -> ConversationSession:
        """Get or create the user's main chat with this bot."""
        return await self.chat_session(user, MAIN)

    root_session = main_session  # the main chat used to be called the root

    async def chat_session(self, user, name: str = MAIN) -> ConversationSession:
        """Get an existing chat, or create one declared in bot.yaml."""
        if name in roles.MAIN_NAMES:
            name, role = MAIN, MAIN_ROLE
            qs = self.sessions(user).filter(
                parent__isnull=True, metadata__bot_role=MAIN_ROLE
            )
        else:
            role = CHAT_ROLE
            qs = self.sessions(user).filter(
                metadata__bot_role=CHAT_ROLE, metadata__chat=name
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
            if role == MAIN_ROLE
            else {
                "chat": name,
                "title": chat.description or name.replace("-", " ").title(),
            }
        )
        return await self._create(
            user=user,
            parent=None,
            role=role,
            compaction_mode=CompactionMode.CONTEXT_SIZE,
            compaction_config={},
            metadata=metadata,
            system_prompt=self.instructions_for(name),
        )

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
            logger.warning(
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
        role = roles.role(session)
        if role == MAIN_ROLE:
            return MAIN
        if role == CHAT_ROLE:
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
        mode = normalize_compaction_mode(
            compaction_mode or self.definition.default_compaction_mode
        )
        if mode not in CompactionMode.values:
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
            role=THREAD_ROLE,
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
        origin = self.inherited_origin(parent, metadata.pop(pools.ORIGIN_KEY, None))
        if origin:
            metadata[pools.ORIGIN_KEY] = origin
        model = self.session_model_ref(metadata.pop("model", ""))
        engine = await sync_to_async(self.make_engine, thread_sensitive=True)(
            model=model
        )
        engine_type = (
            getattr(engine, "engine_type", None)
            or (
                await sync_to_async(self.engine_spec, thread_sensitive=True)(
                    model=model
                )
            ).engine_type
        )
        session = await ConversationSession.objects.acreate(
            user=user,
            parent=parent,
            bot_name=self.name,
            model=model,
            engine_type=engine_type,
            transport_type=getattr(engine, "transport_type", "api"),
            status="active",
            is_permanent=role in roles.TOP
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
            await _maybe_await(plugin.on_session_created(session))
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
            names += pools.session_origin(parent)
            registry = getattr(self, "registry", None)
            parent_bot = (
                registry.bots.get(parent.bot_name) if registry is not None else None
            )
            if parent_bot is None and parent.bot_name == self.name:
                parent_bot = self
            if parent_bot is not None:
                names += pools.bot_policy_names(parent_bot)
            elif parent.bot_name and parent.bot_name != self.name:
                names += [
                    name
                    for name, policy in self.providers.pools.privacy.items()
                    if parent.bot_name in policy.bots
                ]
        names += list(pools.current_origin())
        names = list(dict.fromkeys(str(n) for n in names))
        if names:
            privacy = pools.privacy_for(self, None, names)
            pools.check_delegation(
                pools.lineage(self), privacy, what=f"bot {self.name!r}"
            )
        own = set(pools.bot_policy_names(self))
        return [n for n in names if n not in own]

    async def close_session(self, session: ConversationSession) -> None:
        from django_ergo.bots import archival

        await sync_to_async(archival.archive)(
            session, resolved_by=f"bot:{self.name}", check_pending=True
        )
        for plugin in self.plugins:
            await _maybe_await(plugin.on_session_closed(session))

    # -- per-turn wiring ---------------------------------------------------

    def tool_context(self, session: ConversationSession) -> ToolContext:
        return ToolContext(
            bot=self,
            session=session,
            user=session.user,
            chat=self.chat_name(session),
        )

    @staticmethod
    def is_root(session: ConversationSession) -> bool:
        """A top-level chat: main or a named chat (not a thread)."""
        return roles.is_top(session)

    @staticmethod
    def is_main(session: ConversationSession) -> bool:
        return roles.is_main(session)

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
            return [SessionSource(session)]
        delegate_owner = str(
            ((getattr(ctx, "turn", None) or {}).get("delegate_owner")) or ""
        )
        if delegate_owner:
            from django_ergo.bots.delegate import session_owner_only_refusal

            return [
                SessionSource(s)
                for s in self.sessions()
                .filter(user_id=session.user_id)
                .order_by("-created_at" if limit is not None else "created_at")[:limit]
                if privacy_readable(self, s)
                and not session_owner_only_refusal(
                    s, delegate_owner, registry=self.registry
                )
            ]
        return [
            SessionSource(s)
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
                SessionSource(session) if str(session_id) == str(session.pk) else None
            )
        if session.user_id is None:
            return None
        linked = (
            ConversationSession.objects.filter(pk=session_id, user_id=session.user_id)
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
        return SessionSource(linked)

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
            update_metadata(session, updates={STATE_KEY: state})

        def save_auto(auto_list: list[str]) -> None:
            update_metadata(session, updates={AUTO_STATE_KEY: auto_list})

        skill_defs = self.skill_defs
        state = (session.metadata or {}).get(STATE_KEY)
        auto_state = (session.metadata or {}).get(AUTO_STATE_KEY)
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

        return SkillSet(
            ctx,
            skill_defs,
            offered=_service_turn_tools(ctx),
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

    def _function_context_sources(
        self, ctx: ToolContext, session: ConversationSession, message: str
    ) -> list[TextContextSource]:
        """@bot_context functions of the tool files, and the page actions people ran since the last reply."""
        from django_ergo.bots.policy_review import allowed_skills_for_actor
        from django_ergo.bots.policy_review import is_restricted_actor

        allowed = allowed_skills_for_actor(ctx)
        sources = [
            TextContextSource(
                item.title,
                lambda item=item: item.render(ctx, message),
                weight=item.weight,
            )
            for module in self.tool_modules
            if allowed is None or module.path.stem in allowed
            for item in module.contexts
        ]
        if not is_restricted_actor(ctx):
            if text := page_actions.context_text(session):
                sources.append(TextContextSource(page_actions.CONTEXT_TITLE, text))
            from django_ergo.bots.messaging import recorded_reports

            if reports := recorded_reports(session):
                sources.append(
                    TextContextSource("Recorded reports since your last turn", reports)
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
            window_source = MessageContextSource(
                SessionSource(session),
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
                AutoRecallContextSource(
                    SessionSource(session),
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
        builder = ContextBuilder(
            budget_tokens=self.definition.budget_tokens,
            tag_catalog=catalog,
            active_tag_scope=normalized_scope,
        )
        from django_ergo.bots.orchestrator import chat_identity

        builder.add(
            TextContextSource("This chat", chat_identity(session, self), weight=3)
        )
        builder.add(TextContextSource("Skills", skills.context_summary, weight=1))
        if self.definition.current_time:
            builder.add(
                TextContextSource(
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
                TextContextSource(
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
                and type(plugin).toolkits is not BotPlugin.toolkits
                and plugin.skill_name not in allowed_skills
            ):
                continue
            for source in plugin.always_context_sources(ctx, message) or []:
                builder.add(source)
            if type(plugin).toolkits is BotPlugin.toolkits:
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
                                logger.debug("Skipping unreadable KB article %s", path)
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
                        bounded = SessionSource(source.session, last_rows=64)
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
        privacy = pools.privacy_for(self, session)
        if self.private_pool or not privacy.permits(ref):
            return None
        guard = None
        if not isinstance(client, FakeDecisionClient):
            if not self.providers.pools.legacy:
                try:
                    decision = pools.select_route(
                        self, session, ref=ref, consumer=pools.BACKGROUND, record=False
                    )
                except pools.PoolRefusal:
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
            elif pools.paid_dispatch_problem(legacy=True):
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
                    TextContextSource(f"Active skill: {name}", instructions, weight=1.0)
                )
        if router_result is not None and router_result.hint_text:
            builder.add(
                TextContextSource(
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

        skillset = await sync_to_async(setup, thread_sensitive=True)()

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
            original_metadata = copy.deepcopy(session.metadata)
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
            time.monotonic() + self.definition.preturn_router.timeout_seconds
        )
        try:
            router_result = await asyncio.wait_for(
                route_optional(), self.definition.preturn_router.timeout_seconds
            )

            return await sync_to_async(apply_optional, thread_sensitive=True)(
                router_result
            )
        except Exception:  # noqa: BLE001 - routing is optional
            logger.warning("Pre-turn route/apply failed open", exc_info=True)
            skillset.loaded, skillset.active_order, skillset.auto_skills = (
                original_state
            )
            skillset._extra_pre_seeds = []  # noqa: SLF001
            skillset._preturn_telemetry = None  # noqa: SLF001
            return await sync_to_async(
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
            ConversationSession.objects.filter(pk=session.pk).update(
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
        applied = (session.metadata or {}).get(COMPACTION_KEY) or {}
        if wanted == applied:
            return
        config = {
            key: value
            for key, value in (session.compaction_config or {}).items()
            if key not in applied
        }
        session.compaction_config = {**config, **wanted}
        update_metadata(
            session,
            updates={COMPACTION_KEY: wanted},
            update_fields=["compaction_config", "metadata"],
        )

    # -- turns -------------------------------------------------------------

    def reply_spec(
        self,
        toolkits: list[Toolkit],
        session: ConversationSession | None = None,
        budget: TurnBudget | None = None,
    ):
        updates = session if session is not None and session.reply_updates else None
        spec = chat_reply_spec(
            toolkits, max_turns=self.definition.max_turns, updates=updates
        )
        # Toolkits pre-seed what every session should start knowing; window
        # sessions need user-defined seeds again on each turn.
        spec.pre_seed_each_turn = session is not None and self.is_window(session)
        return spec if budget is None else apply_budget(spec, budget)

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
            (thread_message.metadata or {}).get(pools.ORIGIN_KEY)
            if thread_message is not None
            else None
        ) or []
        # The turn's own origin replaces whatever context called it (an inline,
        # eager-mode delivery), so unrelated work never leaks into it.
        with pools.origin_scope(
            [
                *pools.bot_policy_names(self),
                *pools.session_origin(session),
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
            author, provenance = await sync_to_async(
                thread_message_identity, thread_sensitive=True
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
            await _maybe_await(plugin.before_turn(session, message))
        from django_ergo.bots.delegate import delegate_enabled
        from django_ergo.bots.delegate import select_delegate

        delegate_handles_turn = False
        if delegate_enabled(self) and budget is None and self._pooled():
            delegated, _ = await sync_to_async(select_delegate, thread_sensitive=True)(
                self, session=session, turn=metadata, allow_fallback=True
            )
            delegate_handles_turn = delegated is not None
        if not delegate_handles_turn and (budget is None or self._pooled()):
            # Routing may move the chat to another (priced) model. With pools
            # it is also the turn's spend and route authority, so it always runs
            # unless agy delegate owns this chat turn.
            await sync_to_async(self.route, thread_sensitive=True)(session)

        if delegate_enabled(self):
            turn_engine = await sync_to_async(self.make_engine, thread_sensitive=True)(
                session, turn=metadata, allow_delegate=budget is None
            )
        else:
            turn_engine = await sync_to_async(self.make_engine, thread_sensitive=True)(
                session
            )
        if skipped := getattr(turn_engine, "_delegate_skipped", None):
            metadata["delegate_skipped"] = skipped
        if (
            "service_actor" in metadata
            and not getattr(turn_engine, "hard_refusal", "")
            and (problem := await self._service_spend_problem(session, turn_engine))
        ):
            raise PolicyError(problem)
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
            outcome = await run_structured_call(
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
        result = TurnResult.from_call(session, outcome)
        for plugin in self.plugins:
            await _maybe_await(plugin.after_turn(session, message, result))
        await sync_to_async(messaging.finish_turn, thread_sensitive=True)(
            self, session, result
        )
        return result

    async def pending_call(self, session: ConversationSession) -> StructuredCall | None:
        """The session's latest turn if it is waiting for approval."""
        return (
            await session.structured_calls.filter(messaging.awaiting_approval())
            .order_by("-created_at")
            .afirst()
        )

    @async_execution
    async def resume(  # noqa: C901, PLR0911, PLR0912, PLR0913, PLR0915
        self,
        session: ConversationSession,
        decisions: dict[str, bool] | bool,
        *,
        control: TurnControl | None = None,
        revalidate_call_id: str = "",
        revalidate_digest: str = "",
        call_id: str = "",
        raise_on_call_error: bool = False,
    ) -> TurnResult:
        """Continue a turn that stopped for approval.

        ``decisions`` maps tool_use_id to approve/deny, or is one bool for
        every pending tool call. ``control`` works as in ``ask``.
        When ``call_id`` is supplied, resumes that exact awaiting call (including
        non-blocking parked escalations) instead of only the latest blocking call.
        ``raise_on_call_error`` propagates structured call rejections to the caller.
        """
        if call_id:
            from django_ergo.conversation.models import StructuredCallStatus

            call = (
                await session.structured_calls.filter(
                    pk=call_id, status=StructuredCallStatus.AWAITING_APPROVAL
                )
                .order_by("-created_at")
                .afirst()
            )
        else:
            call = await self.pending_call(session)
        if call is None:
            settled_call = await sync_to_async(
                _resume_pending_delegate_refusal, thread_sensitive=True
            )(self, session, call_id=call_id)
            return TurnResult(session=session, call=settled_call)
        if revalidate_digest and str(call.pk) != revalidate_call_id:
            return TurnResult(session=session)
        if isinstance(decisions, bool):
            pending = (call.metadata or {}).get("pending_approvals", [])
            decisions = {item["id"]: decisions for item in pending}
        from django_ergo.bots.policy_review import envelope_from_metadata
        from django_ergo.bots.policy_review import envelope_refusal
        from django_ergo.bots.service_intake import verify_call_service_envelope

        is_delegated = call.engine_type == "antigravity"
        from django_ergo.conversation.models import StructuredCallStatus

        await call.arefresh_from_db()
        integrity_ok, _service_row = await sync_to_async(
            verify_call_service_envelope, thread_sensitive=True
        )(self, call)
        if not integrity_ok:
            # Forged/malformed actor or tampered ExternalServiceRequest row:
            # abort immediately with zero DB writes, zero sends, zero tool runs.
            return TurnResult(session=session)
        resume_turn = envelope_from_metadata(call.metadata)
        if call.status == StructuredCallStatus.FAILED:
            if is_delegated:
                refused = await sync_to_async(
                    refuse_delegate_recovery, thread_sensitive=True
                )(
                    self,
                    call,
                    resume_turn,
                    call.error or "Delegated approval refused.",
                )
                if refused:
                    await self._settle_service_call(call, resume_turn)
                return TurnResult(session=session, call=call if refused else None)
            settled = await sync_to_async(
                settle_failed_service_call, thread_sensitive=True
            )(self, call)
            return TurnResult(session=session, call=call if settled else None)
        refusal = envelope_refusal(resume_turn, self)
        if not refusal and is_delegated and resume_turn:
            refusal = "Delegated approval resume does not accept Telegram or external-service envelopes."
        if refusal:
            # The actor it paused for no longer verifies (or an external envelope
            # reached a delegated call): fail it durably and tell its origin room,
            # before any preparation, routing or model call.
            if is_delegated:
                refused = await sync_to_async(
                    refuse_delegate_resume, thread_sensitive=True
                )(self, call, resume_turn, refusal)
            else:
                refused = await sync_to_async(
                    messaging.refuse_resume, thread_sensitive=True
                )(self, call, resume_turn, refusal)
            await self._settle_service_call(call, resume_turn)
            return TurnResult(session=session, call=call if refused else None)
        from django_ergo.bots.policy_review import ENVELOPE_KEYS
        from django_ergo.bots.policy_review import OWNER_AUTHENTICATED_BY

        call_meta = call.metadata if isinstance(call.metadata, dict) else {}
        if resume_turn or call_meta.get("thread_message"):
            resume_turn["resumed"] = True
            # A delegated turn stays delegated when resumed (policy authorization
            # reads its delegated request messages, and verified internal bot
            # thread turns retain their thread_message/provenance across resume).
            if thread_message := call_meta.get("thread_message"):
                resume_turn["thread_message"] = thread_message
                for key in ("message_author", "message_provenance"):
                    if key in call_meta:
                        resume_turn[key] = call_meta[key]
        elif (
            not any(k in call_meta for k in (*ENVELOPE_KEYS, "message_provenance"))
            and isinstance((call_author := call_meta.get("message_author")), dict)
            and call_author.get("kind") == "django_user"
            and str(call_author.get("ref") or "") == str(session.user_id)
            and call_author.get("authenticated_by") in OWNER_AUTHENTICATED_BY
        ):
            resume_turn = {
                "resumed": True,
                "message_author": copy.deepcopy(call_author),
            }
        carried_origin = await _carried_origin_for_call(call)
        with pools.origin_scope(
            [
                *pools.bot_policy_names(self),
                *pools.session_origin(session),
                *carried_origin,
            ],
        ):
            from django_ergo.bots.delegate import delegate_enabled

            try:
                await sync_to_async(self.route, thread_sensitive=True)(session)
                if is_delegated:
                    if self._engine_factory is None and not delegate_enabled(self):
                        refused = await sync_to_async(
                            refuse_delegate_resume, thread_sensitive=True
                        )(
                            self,
                            call,
                            resume_turn,
                            "Delegated execution was disabled before approval resumed.",
                        )
                        return TurnResult(
                            session=session, call=call if refused else None
                        )
                    turn_engine = await sync_to_async(
                        self.make_engine, thread_sensitive=True
                    )(
                        session,
                        turn=resume_turn or None,
                        allow_fallback=False,
                    )
                    if hard_refusal := str(
                        getattr(turn_engine, "hard_refusal", "") or ""
                    ):
                        refused = await sync_to_async(
                            refuse_delegate_resume, thread_sensitive=True
                        )(
                            self,
                            call,
                            resume_turn,
                            f"Refused to run this turn on agy: {hard_refusal}.",
                        )
                        return TurnResult(
                            session=session, call=call if refused else None
                        )
                    if not getattr(turn_engine, "delegates_turn", False):
                        refused = await sync_to_async(
                            refuse_delegate_resume, thread_sensitive=True
                        )(
                            self,
                            call,
                            resume_turn,
                            "Delegated execution was disabled before approval resumed.",
                        )
                        return TurnResult(
                            session=session, call=call if refused else None
                        )
                elif delegate_enabled(self):
                    turn_engine = await sync_to_async(
                        self.make_engine, thread_sensitive=True
                    )(
                        session,
                        allow_delegate=False,
                    )
                else:
                    turn_engine = await sync_to_async(
                        self.make_engine, thread_sensitive=True
                    )(session)
                if "service_actor" in resume_turn and (
                    problem := await self._service_spend_problem(session, turn_engine)
                ):
                    refused = await sync_to_async(
                        messaging.refuse_resume, thread_sensitive=True
                    )(self, call, resume_turn, problem)
                    await self._settle_service_call(call, resume_turn)
                    return TurnResult(session=session, call=call if refused else None)
                prepare_turn = dict(resume_turn)
                if getattr(turn_engine, "delegates_turn", False):
                    prepare_turn["delegate_owner"] = getattr(turn_engine, "owner", "")
                toolkits, builder = await self._prepare(
                    session, "", incoming=False, turn=prepare_turn or None
                )
            except PolicyError as exc:
                if not is_delegated:
                    raise
                refused = await sync_to_async(
                    refuse_delegate_resume, thread_sensitive=True
                )(self, call, resume_turn, str(exc))
                return TurnResult(session=session, call=call if refused else None)
            from django_ergo.bots.recurring_reply import apply_notification_policy

            spec = apply_notification_policy(
                self.reply_spec(toolkits, session), call.metadata or {}
            )
            try:
                outcome = await resume_structured_call(
                    spec,
                    call,
                    decisions,
                    engine=turn_engine,
                    context_builder=builder,
                    control=control,
                    revalidate_digest=revalidate_digest,
                )
            except StructuredCallError as exc:
                logger.warning(
                    "Bot.resume rejected for session %s call %s (engine_type=%s): %s",
                    session.id,
                    call.pk,
                    call.engine_type,
                    exc,
                )
                if raise_on_call_error:
                    raise
                return TurnResult(session=session)  # someone else answered it first
            result = TurnResult.from_call(session, outcome)
            for plugin in self.plugins:
                await _maybe_await(plugin.after_turn(session, call.request, result))
            await sync_to_async(messaging.finish_turn, thread_sensitive=True)(
                self, session, result
            )
            return result

    @async_execution
    async def recover_delegate_approval(  # noqa: C901, PLR0911, PLR0912
        self, session, call, *, control=None
    ) -> TurnResult:
        """Recover a dead delegated approval under the host's session lock."""
        from django_ergo.bots.delegate import delegate_enabled
        from django_ergo.bots.policy_review import envelope_from_metadata
        from django_ergo.bots.policy_review import envelope_refusal
        from django_ergo.bots.recurring_reply import apply_notification_policy
        from django_ergo.bots.service_intake import verify_call_service_envelope
        from django_ergo.conversation.models import StructuredCallStatus
        from django_ergo.conversation.structured import recover_delegated_approval

        await call.arefresh_from_db()
        integrity_ok, _service_row = await sync_to_async(
            verify_call_service_envelope, thread_sensitive=True
        )(self, call)
        if not integrity_ok:
            return TurnResult(session=session)
        resume_turn = envelope_from_metadata(call.metadata)
        if call.status == StructuredCallStatus.FAILED:
            if call.engine_type == "antigravity":
                refused = await sync_to_async(
                    refuse_delegate_recovery, thread_sensitive=True
                )(
                    self,
                    call,
                    resume_turn,
                    call.error or "Delegated approval refused.",
                )
                if refused:
                    await self._settle_service_call(call, resume_turn)
                return TurnResult(session=session, call=call if refused else None)
            settled = await sync_to_async(
                settle_failed_service_call, thread_sensitive=True
            )(self, call)
            return TurnResult(session=session, call=call if settled else None)
        refusal = envelope_refusal(resume_turn, self)
        if not refusal and resume_turn:
            refusal = "Delegated approval recovery does not accept Telegram or external-service envelopes."
        if refusal:
            refused = await sync_to_async(
                refuse_delegate_recovery, thread_sensitive=True
            )(self, call, resume_turn, refusal)
            await self._settle_service_call(call, resume_turn)
            return TurnResult(session=session, call=call if refused else None)

        carried_origin = await _carried_origin_for_call(call)
        with pools.origin_scope(
            [
                *pools.bot_policy_names(self),
                *pools.session_origin(session),
                *carried_origin,
            ],
        ):
            try:
                if self._engine_factory is None and not delegate_enabled(self):
                    refused = await sync_to_async(
                        refuse_delegate_recovery, thread_sensitive=True
                    )(
                        self,
                        call,
                        resume_turn,
                        "Delegated execution was disabled before approval recovery.",
                    )
                    return TurnResult(session=session, call=call if refused else None)
                turn_engine = await sync_to_async(
                    self.make_engine, thread_sensitive=True
                )(session, allow_fallback=False)
                if hard_refusal := str(getattr(turn_engine, "hard_refusal", "") or ""):
                    refused = await sync_to_async(
                        refuse_delegate_recovery, thread_sensitive=True
                    )(
                        self,
                        call,
                        resume_turn,
                        f"Refused to run this turn on agy: {hard_refusal}.",
                    )
                    return TurnResult(session=session, call=call if refused else None)
                if not getattr(turn_engine, "delegates_turn", False):
                    refused = await sync_to_async(
                        refuse_delegate_recovery, thread_sensitive=True
                    )(
                        self,
                        call,
                        resume_turn,
                        "Delegated execution was disabled before approval recovery.",
                    )
                    return TurnResult(session=session, call=call if refused else None)
                prepare_turn: dict = {"resumed": True}
                if thread_message := (call.metadata or {}).get("thread_message"):
                    prepare_turn["thread_message"] = thread_message
                if getattr(turn_engine, "delegates_turn", False):
                    prepare_turn["delegate_owner"] = getattr(turn_engine, "owner", "")
                toolkits, builder = await self._prepare(
                    session, "", incoming=False, turn=prepare_turn
                )
            except PolicyError as exc:
                refused = await sync_to_async(
                    refuse_delegate_recovery, thread_sensitive=True
                )(self, call, resume_turn, str(exc))
                return TurnResult(session=session, call=call if refused else None)
            spec = apply_notification_policy(
                self.reply_spec(toolkits, session), call.metadata or {}
            )
            outcome = await recover_delegated_approval(
                spec,
                call,
                engine=turn_engine,
                context_builder=builder,
                control=control,
            )
            result = TurnResult.from_call(session, outcome)
            for plugin in self.plugins:
                await _maybe_await(plugin.after_turn(session, call.request, result))
            await sync_to_async(messaging.finish_turn, thread_sensitive=True)(
                self, session, result
            )
            return result

    async def _settle_service_call(self, call, envelope: dict) -> None:
        """A refused resume of a service turn settles its request's outbox."""
        if (
            not isinstance(envelope, dict)
            or "service_actor" not in envelope
            or "telegram_actor" in envelope
            or "telegram_reply_target" in envelope
        ):
            return
        from django_ergo.bots.service_intake import settle_call
        from django_ergo.bots.service_intake import verify_call_service_envelope

        integrity_ok, _service_row = await sync_to_async(
            verify_call_service_envelope, thread_sensitive=True
        )(self, call)
        if not integrity_ok:
            return
        await sync_to_async(settle_call, thread_sensitive=True)(self, call)

    async def _service_spend_problem(self, session, engine) -> str:
        """A service-originated turn runs only on a free route (``bots.service_intake``)."""
        from django_ergo.bots.service_intake import service_spend_problem

        return await sync_to_async(service_spend_problem, thread_sensitive=True)(
            self, session, engine
        )

    async def serve(self) -> None:
        """Run every plugin's long-running ``serve`` (e.g. chat channels)."""
        await asyncio.gather(*(plugin.serve() for plugin in self.plugins))


async def _carried_origin_for_call(call) -> list[str]:
    """Privacy origins carried on the ThreadMessage linked to ``call``, if any."""
    tm_id = (call.metadata or {}).get("thread_message")
    if not tm_id:
        return []
    from django_ergo.conversation.models import ThreadMessage

    tm = await ThreadMessage.objects.filter(pk=tm_id).afirst()
    if tm is None:
        return []
    raw_origin = (tm.metadata or {}).get(pools.ORIGIN_KEY)
    return [str(n) for n in raw_origin] if isinstance(raw_origin, list) else []


def _notice_target_fields(target) -> dict:
    """JSON-safe routing fields matching TelegramPlugin._notice_target."""
    if not isinstance(target, dict):
        return {}
    keys = (
        "chat_id",
        "room_id",
        "message_thread_id",
        "is_topic_message",
        "message_id",
        "reply_threading",
    )
    return {k: target[k] for k in keys if isinstance(target.get(k), str | int | bool)}


def _refusal_notice_outbox_spec(  # noqa: PLR0911
    bot, env: dict | None, text: str, *, key: str
) -> tuple[str, str, dict] | None:
    """Compute the exact TelegramNotice outbox key/bot/target for ``announce_refusal``.

    Returns ``None`` for service, mixed, untrusted, malformed, or unauthenticated
    bare-target envelopes so generic Telegram refusal notices are never created
    or leaked for them.
    """
    from django_ergo.bots.policy_review import UNTRUSTED_ENVELOPE_KEY
    from django_ergo.bots.policy_review import _issuing_telegram_plugin
    from django_ergo.bots.policy_review import _refusal_notice_key
    from django_ergo.bots.policy_review import _requires_authenticated_telegram_actor

    if not isinstance(env, dict) or not env:
        return None
    if UNTRUSTED_ENVELOPE_KEY in env or "service_actor" in env:
        return None
    target = env.get("telegram_reply_target")
    if bot is None or not isinstance(target, dict) or target.get("chat_id") is None:
        return None
    actor = env.get("telegram_actor")
    if "telegram_actor" in env and not isinstance(actor, dict):
        return None
    if not isinstance(actor, dict) and _requires_authenticated_telegram_actor(bot):
        return None
    issuer = actor.get("bot_name") if isinstance(actor, dict) else ""
    plugin = _issuing_telegram_plugin(bot, str(issuer or ""))
    if plugin is None:
        plugin_fn = getattr(bot, "plugin", None)
        plugin = plugin_fn("telegram") if callable(plugin_fn) else None
    if not callable(getattr(plugin, "announce", None)):
        return None
    bot_name = getattr(getattr(plugin, "bot", None), "name", "") or ""
    notice_key = _refusal_notice_key(bot_name, target, text, key)
    return notice_key, bot_name, _notice_target_fields(target)


def _refusal_side_effects_settled(
    call, bot, resume_turn: dict, reason: str, service_row
) -> bool:
    """Whether every durable refusal side effect (linked ``ThreadMessage``,
    ``ExternalServiceRequest`` / outbox or follow-up notice, and ``#454``
    Telegram refusal notice/receipt) has actually settled."""
    from django_ergo.bots.policy_review import has_verified_notice_receipt
    from django_ergo.bots.service_intake import service_refusal_delivery_settled
    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import TelegramNotice
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus

    meta = call.metadata or {}
    message_id = meta.get("thread_message")
    if message_id:
        tm_status = (
            ThreadMessage.objects.filter(id=message_id)
            .values_list("status", flat=True)
            .first()
        )
        if tm_status is not None and tm_status not in (
            ThreadMessageStatus.ANSWERED,
            ThreadMessageStatus.FAILED,
        ):
            return False
    event_key = f"resume:{call.pk}"
    if service_row is not None:
        fresh_row = ExternalServiceRequest.objects.filter(pk=service_row.pk).first()
        return service_refusal_delivery_settled(fresh_row, bot, event_key)
    if reason:
        spec = _refusal_notice_outbox_spec(
            bot, resume_turn, f"Approval not resumed: {reason}", key=event_key
        )
        if spec is not None:
            notice_key, bot_name, _target = spec
            if TelegramNotice.objects.filter(
                notice_key=notice_key, bot_name=bot_name
            ).exists():
                return True
            return has_verified_notice_receipt(
                bot_name=bot_name,
                kind="refusal",
                notice_key=notice_key,
                event_key=event_key,
                call_id=str(call.pk),
                service_request_id="",
            )
    return True


def delegate_refusal_needs_settlement(call, *, bot=None) -> bool:
    """Whether a FAILED policy_refused delegated call still has unfinished settlement."""
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import StructuredCallStatus

    if (
        call.engine_type != "antigravity"
        or call.status != StructuredCallStatus.FAILED
        or call.error_category != POLICY_REFUSED_CATEGORY
    ):
        return False
    integrity_ok, service_row = verify_call_service_envelope(bot, call)
    if not integrity_ok:
        return False
    meta = call.metadata or {}
    settlement = meta.get("delegate_refusal_settlement")
    resume_turn = envelope_from_metadata(meta)
    reason = str(
        (settlement.get("reason") if isinstance(settlement, dict) else "")
        or call.error
        or ""
    )
    # Check authoritative linked state and delivery receipts BEFORE honoring
    # metadata["delegate_refusal_settlement"]["state"] == "settled", so forged
    # tombstones or swallowed Phase 2 exceptions can never strand settlement.
    if not _refusal_side_effects_settled(call, bot, resume_turn, reason, service_row):
        return True
    return isinstance(settlement, dict) and settlement.get("state") == "pending"


def service_refusal_needs_settlement(call, *, bot=None) -> bool:
    """Whether a FAILED policy_refused non-delegated service call still has an
    unsettled ``ExternalServiceRequest``, unposted outbox, missing follow-up
    notice/receipt, or unsettled ``ThreadMessage``."""
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import StructuredCallStatus

    if (
        call.engine_type == "antigravity"
        or call.status != StructuredCallStatus.FAILED
        or call.error_category != POLICY_REFUSED_CATEGORY
    ):
        return False
    integrity_ok, service_row = verify_call_service_envelope(bot, call)
    if not integrity_ok or service_row is None:
        return False
    resume_turn = envelope_from_metadata(call.metadata)
    return not _refusal_side_effects_settled(
        call, bot, resume_turn, str(call.error or ""), service_row
    )


def settle_failed_service_call(bot, call) -> bool:
    """Finish settlement for a verified pre-failed ``policy_refused`` non-delegated
    service call without running any engine or tool.

    Same-bot/same-session calls settle via ``settle_call``; cross-bot or
    cross-session verified service calls settle/notify via ``announce_refusal``
    using the issuing bot and bound origin without attaching another session's
    call to ``ExternalServiceRequest.call``."""
    from django.db import transaction

    from django_ergo.bots.policy_review import announce_refusal
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.service_intake import settle_call
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus

    integrity_ok, service_row = verify_call_service_envelope(bot, call)
    if not integrity_ok or service_row is None:
        return False
    if not service_refusal_needs_settlement(call, bot=bot):
        return False
    reason = call.error or "refused by policy"
    message_id = (call.metadata or {}).get("thread_message")
    if message_id:
        with transaction.atomic():
            locked_call = (
                StructuredCall.objects.select_for_update(of=("self",))
                .select_related("session")
                .filter(pk=call.pk)
                .first()
            )
            if locked_call is None:
                return False
            locked_ok, locked_row = verify_call_service_envelope(
                bot, locked_call, lock_row=True
            )
            if not locked_ok or locked_row is None:
                return False
            message = (
                ThreadMessage.objects.select_for_update().filter(id=message_id).first()
            )
            if message is not None and message.status not in (
                ThreadMessageStatus.ANSWERED,
                ThreadMessageStatus.FAILED,
            ):
                messaging.fail(message, reason, notify_sender=False)
    same_origin = (
        bot is not None
        and getattr(bot, "name", None) == service_row.bot_name
        and str(call.session_id) == str(service_row.session_id)
    )
    if same_origin:
        settle_call(bot, call)
        if service_refusal_needs_settlement(call, bot=bot):
            resume_turn = envelope_from_metadata(call.metadata)
            announce_refusal(
                bot,
                resume_turn,
                f"Approval not resumed: {reason}",
                key=f"resume:{call.pk}",
            )
    else:
        resume_turn = envelope_from_metadata(call.metadata)
        announce_refusal(
            bot,
            resume_turn,
            f"Approval not resumed: {reason}",
            key=f"resume:{call.pk}",
        )
    messaging.redispatch_waiting(
        call.session_id, registry=getattr(bot, "registry", None)
    )
    return True


def _resume_pending_delegate_refusal(
    bot, session: ConversationSession, *, call_id: str = ""
) -> StructuredCall | None:
    """Finish settlement for an interrupted delegated or service policy refusal on ``session``."""
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.service_intake import settle_call
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import StructuredCallStatus

    qs = session.structured_calls.filter(
        status=StructuredCallStatus.FAILED,
        error_category=POLICY_REFUSED_CATEGORY,
    ).order_by("-created_at")
    if call_id:
        qs = qs.filter(pk=call_id)
    for candidate in qs[:5]:
        integrity_ok, service_row = verify_call_service_envelope(bot, candidate)
        if not integrity_ok:
            continue
        if candidate.engine_type == "antigravity":
            if delegate_refusal_needs_settlement(candidate, bot=bot):
                resume_turn = envelope_from_metadata(candidate.metadata)
                if refuse_delegate_call(
                    bot,
                    candidate,
                    resume_turn,
                    candidate.error or "Delegated approval refused.",
                    from_statuses=(),
                ):
                    if service_row is not None:
                        settle_call(bot, candidate)
                    return candidate
        elif service_row is not None and settle_failed_service_call(bot, candidate):
            return candidate
    return None


def refuse_delegate_call(  # noqa: C901, PLR0915
    bot,
    call,
    resume_turn: dict,
    reason: str,
    *,
    from_statuses: tuple[str, ...],
) -> bool:
    """Atomically fail and durably settle a delegated approval refusal across crash boundaries.

    Phase 1 (single DB transaction under row lock): transitions ``call`` from
    ``from_statuses`` to ``FAILED`` (preserving existing metadata such as
    ``tool_invocations``), fails any unsettled linked ``ThreadMessage`` with
    ``notify_sender=False``, and records the durable ``TelegramNotice`` outbox row
    so notice retry survives crashes immediately after commit. If ``call`` is
    already ``FAILED`` (``policy_refused``) with unfinished settlement from a
    prior interrupted attempt, resumes idempotently without re-running tools.

    Phase 2 (post-commit, resumable on retry): delivers the deduplicated origin
    notice via ``announce_refusal``, calls ``messaging.redispatch_waiting``, and
    marks ``metadata["delegate_refusal_settlement"]["state"] = "settled"``.
    """
    from django.db import transaction
    from django.utils import timezone

    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.bots.policy_review import announce_refusal
    from django_ergo.bots.policy_review import record_notice_receipt
    from django_ergo.bots.service_intake import _envelope_integrity_error
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import StructuredCallStatus
    from django_ergo.conversation.models import TelegramNotice
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus

    if _envelope_integrity_error(resume_turn):
        return False
    effective_reason = reason
    should_finalize = False
    with transaction.atomic():
        locked = StructuredCall.objects.select_for_update().filter(pk=call.pk).first()
        if locked is None:
            return False
        integrity_ok, _service_row = verify_call_service_envelope(
            bot, locked, lock_row=True
        )
        if not integrity_ok:
            return False
        meta = dict(locked.metadata or {})
        settlement = meta.get("delegate_refusal_settlement")
        if locked.status in from_statuses:
            effective_reason = reason
            meta["delegate_refusal_settlement"] = {
                "state": "pending",
                "reason": effective_reason,
            }
            locked.status = StructuredCallStatus.FAILED
            locked.error = effective_reason
            locked.error_category = POLICY_REFUSED_CATEGORY
            locked.metadata = meta
            locked.updated_at = timezone.now()
            locked.save(
                update_fields=[
                    "status",
                    "error",
                    "error_category",
                    "metadata",
                    "updated_at",
                ]
            )
            should_finalize = True
        elif (
            locked.status == StructuredCallStatus.FAILED
            and locked.error_category == POLICY_REFUSED_CATEGORY
        ):
            effective_reason = str(
                (settlement.get("reason") if isinstance(settlement, dict) else "")
                or locked.error
                or reason
            )
            if delegate_refusal_needs_settlement(locked, bot=bot):
                if (
                    not isinstance(settlement, dict)
                    or settlement.get("state") != "pending"
                ):
                    meta["delegate_refusal_settlement"] = {
                        "state": "pending",
                        "reason": effective_reason,
                    }
                    locked.metadata = meta
                    locked.updated_at = timezone.now()
                    locked.save(update_fields=["metadata", "updated_at"])
                should_finalize = True
        if not should_finalize:
            return False

        message_id = meta.get("thread_message")
        message = (
            ThreadMessage.objects.select_for_update().filter(id=message_id).first()
            if message_id
            else None
        )
        if message is not None and message.status not in (
            ThreadMessageStatus.ANSWERED,
            ThreadMessageStatus.FAILED,
        ):
            messaging.fail(message, effective_reason, notify_sender=False)

        notice_text = f"Approval not resumed: {effective_reason}"
        event_key = f"resume:{call.pk}"
        outbox = _refusal_notice_outbox_spec(
            bot, resume_turn, notice_text, key=event_key
        )
        if outbox is not None:
            notice_key, bot_name, notice_target = outbox
            notice_target_meta = {
                **notice_target,
                "event_key": event_key,
                "call_id": str(call.pk),
            }
            TelegramNotice.objects.get_or_create(
                notice_key=notice_key,
                defaults={
                    "bot_name": bot_name,
                    "kind": "refusal",
                    "text": notice_text,
                    "notice_target": notice_target_meta,
                },
            )
            record_notice_receipt(
                bot_name=bot_name,
                kind="refusal",
                notice_key=notice_key,
                event_key=event_key,
                call_id=str(call.pk),
                service_request_id="",
            )

    call.refresh_from_db()
    announce_refusal(
        bot,
        resume_turn,
        f"Approval not resumed: {effective_reason}",
        key=f"resume:{call.pk}",
    )
    messaging.redispatch_waiting(
        call.session_id, registry=getattr(bot, "registry", None)
    )
    with transaction.atomic():
        locked = StructuredCall.objects.select_for_update().filter(pk=call.pk).first()
        if locked is not None:
            integrity_ok, fresh_service_row = verify_call_service_envelope(
                bot, locked, lock_row=True
            )
            if integrity_ok and _refusal_side_effects_settled(
                locked, bot, resume_turn, effective_reason, fresh_service_row
            ):
                meta = dict(locked.metadata or {})
                meta["delegate_refusal_settlement"] = {
                    "state": "settled",
                    "reason": effective_reason,
                }
                locked.metadata = meta
                locked.updated_at = timezone.now()
                locked.save(update_fields=["metadata", "updated_at"])
    call.refresh_from_db()
    return True


def refuse_delegate_resume(bot, call, resume_turn: dict, reason: str) -> bool:
    """Atomically fail and durably settle an AWAITING_APPROVAL delegated call."""
    from django_ergo.conversation.models import StructuredCallStatus

    return refuse_delegate_call(
        bot,
        call,
        resume_turn,
        reason,
        from_statuses=(StructuredCallStatus.AWAITING_APPROVAL,),
    )


def refuse_delegate_recovery(bot, call, resume_turn: dict, reason: str) -> bool:
    """Atomically fail and durably settle an IN_PROGRESS delegated approval call."""
    from django_ergo.conversation.models import StructuredCallStatus

    return refuse_delegate_call(
        bot,
        call,
        resume_turn,
        reason,
        from_statuses=(StructuredCallStatus.IN_PROGRESS,),
    )


def _as_list(made) -> list:
    if made is None:
        return []
    return list(made) if isinstance(made, list | tuple) else [made]


def _service_turn_tools(ctx: ToolContext) -> set[str]:
    """The tools a service turn is offered without loading their skill."""
    if "service_actor" not in (ctx.turn or {}):
        return set()
    from django_ergo.settings import api_settings

    provider = api_settings.SERVICE_TURN_TOOLS
    if provider is None:
        return set()
    try:
        return {str(name) for name in provider(ctx)}
    except Exception:
        logger.exception("Could not read the service turn's tools; offering none")
        return set()
