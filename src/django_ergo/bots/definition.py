"""Bot definitions: a folder with agents.md, bot.yaml and Python tool modules.

    kitchen/
      agents.md          # instructions (system prompt)
      bot.yaml           # configuration, see below
      tools/tandoor.py   # tool modules, listed explicitly in bot.yaml

bot.yaml::

    name: kitchen
    description: Household kitchen manager
    icon: "🍳"                          # shown before the name in apps (default: its first letter)
    color: amber                       # a palette name (see COLORS) or a hex like "#f59e0b"
                                       # (default: one picked from the name)
    instructions: agents.md            # default
    engine:
      type: claude                     # or openai
      config: {model: claude-sonnet-4-5}
      api_key_env: KITCHEN_ANTHROPIC_KEY   # read at runtime, never stored
      # transport: cli                 # the logged-in Claude Code (claude) or Codex (openai) CLI
      # or, with a providers.yaml (django_ergo.bots.providers):
      # config: {model: anthropic/claude-sonnet-5-5}
      # or a private pool member, only for a bot its allowed_bots lists:
      # config: {model: personal/heavy}
    delegate:                          # agy runs whole turns (docs/agy-delegate-engine.md)
      agent: antigravity
      enabled: false                   # also needs DJANGO_ERGO["AGY_DELEGATE_ENABLED"]
      owner: lee@example.com           # the subscription holder; must be permissions.users exactly
      model: gemini-4-neon-high        # optional agy slug (default: agy's own)
      timeout_seconds: 600             # the whole turn; agy is stopped after it
      instructions_via: prompt         # rules are not loaded in headless agy; or rules
      history_messages: 40             # recent messages passed as context
      fallback: none                   # or engine: fall back to bot's engine before agy starts
      allow_unapproved_exec: false     # explicit opt-in to pair unapproved bash/orca with approval-gated tools
    root:                              # context budget for main and named chats
      recent: 15
      budget_tokens: 8000
      granularity: conversation
    orchestration: true                # may the bot delegate downward (default true; upward always works)
    private: true                      # no other bot may list, message, read or open files of this bot's
                                       # chats, its parent included (default false). It still messages the
                                       # bots it may call, and chats it started may answer and ask back.
    timezone: America/Los_Angeles      # for the current time in context
    current_time: true                 # current time in context, send time on user messages
    todos: true                        # the built-in todo list tools in every chat (bots.todos)
    max_turns: 100                     # model calls one reply may use, tool calls included
    tool_results_in_context: 6         # large tool results each model call keeps in full
    tool_results_tokens: 40000         # optional budget for older ones; default 20% of window
    permanent_chats: []                # session UUIDs to protect on bot load
    self_health:                       # owner's classification for ergo_self_health_metrics
      scope: non_personal              # or personal; unset = unclassified, so excluded
      include_sessions: []             # session UUIDs counted although the bot is unclassified
      exclude_sessions: []             # session UUIDs never counted (wins over everything)
    chats:
      main:                            # every user's main chat (always there)
        skills: [orchestration, tandoor]   # loaded from the start (default: orchestration)
        pins: [pages/dashboard.jhtml]      # bot-folder files pinned in this chat (see bots.pages)
        # or with a title and icon: [{path: pages/dashboard.jhtml, title: Dashboard, icon: "📊"}]
        compaction: {compact_at_tokens: 80000, keep_tokens: 25000}  # default: 75% / 25% of the window
      reports:                         # a named chat: one per user, its own purpose
        description: Weekly analytics
        instructions: Keep each report short.   # added to agents.md in this chat
        skills: [analytics]
    threads:                           # child threads of any chat
      skills: []
      allow_create: true               # may chats (any bot's) start threads of this bot?
      archive_after_days: 7            # archive threads idle this long (0 = never)
      default_compaction: {mode: context_size, config: {}} # rolling/stream aliases
    skills:                            # see django_ergo.bots.skillset
      folder: skills                   # default
      unload_after_turns: 8           # drop a lazily loaded skill unused this long
      requires: {meal-planning: [tandoor]}
      include: [skillbuilder]          # skills from Ergo's library (bots.skills)
      exclude: [skillbuilder]          # leave out some of DJANGO_ERGO["DEFAULT_SKILLS"]
      defaults: true                   # false: none of the default skills
    tags:                              # optional autocomplete hints (open by default; see docs/tags.md)
      keys:
        kind:
          exclusive: true
          values: {fix: "Bug fix", feature: "New capability"}
    tools: [tools/tandoor.py]
    tables: [tables.py]                # BotTable models (see django_ergo.bots.tables)
    toolkits: ["myapp.toolkits:make_toolkit"]   # factory(ctx) -> Toolkit
    plugins:
      - name: ergo_kb
        knowledgebase: Kitchen
      - name: telegram
        token_env: KITCHEN_TELEGRAM_TOKEN
    schedules:                         # see django_ergo.bots.schedules
      - {name: weekly-plan, cron: "0 17 * * sun", message: Plan next week's dinners}
        # allow_self_resolve: true     # default false: leave scheduled threads open
    pull_requests: [boundcorp/ergo-bots]   # repos whose open PRs orchestrating chats see (gh CLI)
    permissions:
      call_bots: [sysadmin]            # other bots this bot may message
      users: [lee]                     # who may use it in apps like Ergonaut (default: everyone)

Only files listed under ``tools`` are imported, and only from inside the bot
folder, so reading a bot definition never runs code it didn't name.

The older spellings still work: ``sessions:`` for ``threads:``, and
``skills: <folder>`` for ``skills: {folder: ...}``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any

from django_ergo.bots.tags import TagError
from django_ergo.bots.tags import TagHints
from django_ergo.bots.tags import parse_tag_hints
from django_ergo.conversation.history import Granularity
from django_ergo.conversation.models import CompactionMode
from django_ergo.conversation.models import normalize_compaction_mode
from django_ergo.conversation.tag_syntax import MessageTagCatalog
from django_ergo.conversation.tag_syntax import parse_message_tags
from django_ergo.decisions.router import DEFAULT_AUTO_THRESHOLD
from django_ergo.decisions.router import DEFAULT_IDLE_TURNS
from django_ergo.decisions.router import DEFAULT_MAX_ACTIVE_TOOLS
from django_ergo.decisions.router import DEFAULT_MAX_AUTO_SKILLS_PER_TURN
from django_ergo.decisions.router import DEFAULT_MAX_PRESEED_TOKENS
from django_ergo.decisions.router import DEFAULT_ROUTER_TIMEOUT_SECONDS
from django_ergo.decisions.router import DEFAULT_SUGGEST_THRESHOLD
from django_ergo.decisions.router import PreTurnRouterConfig

CONFIG_FILE = "bot.yaml"
# Named colors for ``color:`` (Tailwind's palette names; apps map them to a shade).
COLORS = (
    "slate",
    "red",
    "orange",
    "amber",
    "yellow",
    "lime",
    "green",
    "emerald",
    "teal",
    "cyan",
    "sky",
    "blue",
    "indigo",
    "violet",
    "purple",
    "fuchsia",
    "pink",
    "rose",
)
MAX_ICON_LENGTH = 8  # an emoji with modifiers, or a few letters
HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
DEFAULT_INSTRUCTIONS = "agents.md"


class BotDefinitionError(ValueError):
    pass


@dataclass
class PluginSpec:
    name: str
    config: dict = field(default_factory=dict)


CHAT_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,40}$")
MAIN = "main"


@dataclass
class ChatDefinition:
    """A chat every user has with the bot: ``main``, or a named one."""

    name: str
    description: str = ""
    retired: bool = False
    instructions: str = ""  # added to the bot's instructions in this chat
    skills: list[str] = field(default_factory=list)  # loaded from the start
    pins: list[str] = field(
        default_factory=list
    )  # bot-folder files shown pinned in the chat
    # Titles and icons given for pins, by path: {"title": ..., "icon": ...}.
    pin_labels: dict[str, dict] = field(default_factory=dict)
    # Compaction settings for this chat (compact_at_tokens, keep_tokens),
    # kept current on its sessions; empty = the window-relative defaults.
    compaction: dict = field(default_factory=dict)


def _permanent_chats(value):
    from uuid import UUID

    if not isinstance(value, list):
        msg = "permanent_chats must be a list of session UUIDs"
        raise BotDefinitionError(msg)
    try:
        return [str(UUID(str(item))) for item in value]
    except (ValueError, TypeError, AttributeError) as exc:
        msg = "permanent_chats must contain session UUIDs"
        raise BotDefinitionError(msg) from exc


HEALTH_SCOPES = ("non_personal", "personal")


@dataclass(frozen=True)
class SelfHealth:
    """Owner-declared classification for self-health metrics.

    Nothing is inferred: a bot is counted only when ``scope`` is
    ``non_personal`` or the session is listed in ``include_sessions``.
    """

    scope: str = ""  # "": unclassified
    include_sessions: tuple[str, ...] = ()
    exclude_sessions: tuple[str, ...] = ()


def _self_health(value) -> SelfHealth:
    from uuid import UUID

    if value is None:
        return SelfHealth()
    if not isinstance(value, dict):
        msg = "self_health must be a mapping"
        raise BotDefinitionError(msg)
    unknown = set(value) - {"scope", "include_sessions", "exclude_sessions"}
    if unknown:
        msg = f"Unknown self_health keys: {', '.join(sorted(map(str, unknown)))}"
        raise BotDefinitionError(msg)
    scope = str(value.get("scope") or "")
    if scope and scope not in HEALTH_SCOPES:
        msg = f"self_health.scope must be one of {', '.join(HEALTH_SCOPES)}"
        raise BotDefinitionError(msg)
    lists = {}
    for key in ("include_sessions", "exclude_sessions"):
        items = value.get(key) or []
        if not isinstance(items, list):
            msg = f"self_health.{key} must be a list of session UUIDs"
            raise BotDefinitionError(msg)
        try:
            lists[key] = tuple(str(UUID(str(item))) for item in items)
        except (ValueError, TypeError, AttributeError) as exc:
            msg = f"self_health.{key} must contain session UUIDs"
            raise BotDefinitionError(msg) from exc
    return SelfHealth(scope, lists["include_sessions"], lists["exclude_sessions"])


@dataclass
class BotDefinition:
    name: str
    root_dir: Path | None = None
    description: str = ""
    icon: str = ""  # an emoji or a few characters; "" = the app's default
    color: str = ""  # a COLORS name or a hex color; "" = the app's default
    instructions: str = ""
    engine_type: str = ""
    engine_config: dict = field(default_factory=dict)
    engine_transport: str = ""  # "cli": Claude Code or Codex on a subscription login
    api_key_env: str = ""
    recent: int = 15
    budget_tokens: int = 8000
    granularity: Granularity = Granularity.CONVERSATION
    orchestration: bool = True
    private: bool = False  # closed to other bots (registry.may_call, closed_to)
    timezone: str = ""
    current_time: bool = True
    todos: bool = True
    allow_create_sessions: bool = False
    archive_after_days: int = 7
    permanent_chats: list[str] = field(default_factory=list)
    self_health: SelfHealth = field(default_factory=SelfHealth)
    default_compaction_mode: str = CompactionMode.CONTEXT_SIZE
    default_compaction_config: dict = field(default_factory=dict)
    tool_files: list[Path] = field(default_factory=list)
    table_files: list[Path] = field(default_factory=list)
    skills_dir: Path | None = None
    toolkit_factories: list[str] = field(default_factory=list)
    plugins: list[PluginSpec] = field(default_factory=list)
    call_bots: list[str] = field(default_factory=list)
    pull_requests: list[str] = field(default_factory=list)
    allowed_users: list[str] = field(default_factory=list)  # empty: everyone
    schedules: list = field(default_factory=list)  # bots.schedules.Schedule
    chats: dict[str, ChatDefinition] = field(default_factory=dict)  # main + named
    thread_skills: list[str] = field(default_factory=list)
    unload_after_turns: int = 8
    max_turns: int = 100  # model calls one reply may use (tool calls and all)
    # Large tool results each model call carries in full (None: the
    # DJANGO_ERGO["TOOL_RESULTS_IN_CONTEXT"] setting); see conversation.tool_results.
    tool_results_in_context: int | None = None
    tool_results_tokens: int | None = None
    skill_requires: dict[str, list[str]] = field(default_factory=dict)
    skill_includes: list[str] = field(default_factory=list)
    skill_excludes: list[str] = field(default_factory=list)
    use_default_skills: bool = True
    tags: TagHints = field(default_factory=TagHints)
    message_tags: MessageTagCatalog = field(default_factory=MessageTagCatalog)
    message_tagging_enabled: bool = True
    # A delegate agent that runs whole turns (docs/agy-delegate-engine.md),
    # parsed by ``_delegate``; {} = none.
    delegate: dict = field(default_factory=dict)
    preturn_router: PreTurnRouterConfig = field(default_factory=PreTurnRouterConfig)

    def __post_init__(self):
        from django_ergo.openai_env import default_engine_is_openai
        from django_ergo.openai_env import register_openai_alias

        # The effective type: a bot naming no engine inherits the host default.
        if self.engine_type == "openai" or (
            not self.engine_type and default_engine_is_openai()
        ):
            register_openai_alias(self.api_key_env)
            register_openai_alias(self.engine_config.get("api_key_env"))

    def chat(self, name: str) -> ChatDefinition:
        return self.chats.get(name) or ChatDefinition(name=name)

    raw: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict, root_dir: Path | None = None) -> BotDefinition:
        if not isinstance(data, dict):
            msg = f"{CONFIG_FILE} must be a mapping"
            raise BotDefinitionError(msg)
        name = data.get("name") or (root_dir.name if root_dir else "")
        if not name:
            msg = "Bot needs a name"
            raise BotDefinitionError(msg)

        engine = _mapping(data, "engine")
        root = _mapping(data, "root")
        sessions = {**_mapping(data, "sessions"), **_mapping(data, "threads")}
        skills_config = data.get("skills")
        if not isinstance(skills_config, dict):
            skills_config = {"folder": skills_config} if skills_config else {}
        orchestration = bool(data.get("orchestration", True))
        compaction = sessions.get("default_compaction") or {}
        # Legacy rolling/stream values use token-based compaction.
        mode = normalize_compaction_mode(
            compaction.get("mode", CompactionMode.CONTEXT_SIZE)
        )
        if mode not in CompactionMode.values:
            msg = f"Unknown compaction mode {mode!r}"
            raise BotDefinitionError(msg)

        permanent_chats = _permanent_chats(data.get("permanent_chats", []))

        chats = _chats(data.get("chats") or {}, orchestration=orchestration)
        schedules = _schedules(data.get("schedules") or [])
        for schedule in schedules:
            for chat in {c for action in schedule.actions for c in action.chats}:
                if chat not in chats:
                    msg = f"schedules: {schedule.name} targets {chat!r}, which isn't in chats"
                    raise BotDefinitionError(msg)
                if chats[chat].retired:
                    msg = f"schedules: {schedule.name} targets retired chat {chat!r}"
                    raise BotDefinitionError(msg)
        return cls(
            name=name,
            root_dir=root_dir,
            description=data.get("description", ""),
            icon=_icon(data.get("icon")),
            color=_color(data.get("color")),
            instructions=_instructions(data, root_dir),
            engine_type=engine.get("type", ""),
            engine_config=dict(engine.get("config") or {}),
            engine_transport=str(engine.get("transport") or ""),
            api_key_env=engine.get("api_key_env", ""),
            recent=int(root.get("recent", 15)),
            budget_tokens=int(root.get("budget_tokens", 8000)),
            granularity=Granularity.parse(root.get("granularity")),
            orchestration=orchestration,
            private=bool(data.get("private", False)),
            timezone=str(data.get("timezone") or ""),
            current_time=bool(data.get("current_time", True)),
            todos=bool(data.get("todos", True)),
            allow_create_sessions=bool(sessions.get("allow_create", False)),
            archive_after_days=int(sessions.get("archive_after_days", 7) or 0),
            permanent_chats=permanent_chats,
            self_health=_self_health(data.get("self_health")),
            default_compaction_mode=mode,
            default_compaction_config=dict(compaction.get("config") or {}),
            tool_files=[_tool_path(p, root_dir) for p in data.get("tools") or []],
            table_files=[_tool_path(p, root_dir) for p in data.get("tables") or []],
            skills_dir=_inside(root_dir, str(skills_config.get("folder") or "skills"))
            if root_dir
            else None,
            toolkit_factories=list(data.get("toolkits") or []),
            plugins=[_plugin(spec) for spec in data.get("plugins") or []],
            call_bots=list(_mapping(data, "permissions").get("call_bots") or []),
            pull_requests=[str(r) for r in data.get("pull_requests") or []],
            allowed_users=[
                str(u) for u in _mapping(data, "permissions").get("users") or []
            ],
            chats=chats,
            thread_skills=[str(s) for s in sessions.get("skills") or []],
            unload_after_turns=int(skills_config.get("unload_after_turns", 8) or 0),
            skill_requires={
                str(k): [str(v) for v in (vs or [])]
                for k, vs in (skills_config.get("requires") or {}).items()
            },
            skill_includes=[str(s) for s in skills_config.get("include") or []],
            skill_excludes=[str(s) for s in skills_config.get("exclude") or []],
            use_default_skills=bool(skills_config.get("defaults", True)),
            schedules=schedules,
            max_turns=max(1, int(data.get("max_turns", 100) or 100)),
            tool_results_in_context=_optional_int(data, "tool_results_in_context"),
            tool_results_tokens=_optional_int(data, "tool_results_tokens"),
            delegate=_delegate(data),
            preturn_router=_preturn_router(data.get("preturn_router")),
            tags=_tags(data.get("tags")),
            message_tags=_message_tags(data.get("message_tags")),
            message_tagging_enabled=_message_tagging_enabled(
                data.get("message_tagging_enabled")
            ),
            raw=data,
        )

    @classmethod
    def load(cls, path: str | Path) -> BotDefinition:
        """Load a bot folder (or its bot.yaml)."""
        try:
            import yaml
        except ImportError as e:  # pragma: no cover - optional dependency
            msg = "Bot definitions need PyYAML: pip install 'django-ergo[bots]'"
            raise BotDefinitionError(msg) from e

        path = Path(path)
        config_path = path / CONFIG_FILE if path.is_dir() else path
        if not config_path.exists():
            msg = f"No {CONFIG_FILE} at {config_path}"
            raise BotDefinitionError(msg)
        data = yaml.safe_load(config_path.read_text()) or {}
        return cls.from_dict(data, root_dir=config_path.parent.resolve())


DELEGATE_KEYS = (
    "agent",
    "enabled",
    "owner",
    "model",
    "timeout_seconds",
    "wall_clock_warning_ratio",
    "instructions_via",
    "history_messages",
    "fallback",
    "allow_unapproved_exec",
)
DELEGATE_AGENTS = ("antigravity",)
_DELEGATE_MODEL = re.compile(r"[a-z0-9][a-z0-9.-]*")


def _parse_wall_clock_warning_ratio(raw_ratio: Any) -> float | None:
    if raw_ratio is None or raw_ratio == "":
        return None
    if isinstance(raw_ratio, bool):
        msg = "delegate: wall_clock_warning_ratio must be a number in [0, 1)"
        raise BotDefinitionError(msg)
    try:
        ratio = float(raw_ratio)
    except (TypeError, ValueError):
        msg = "delegate: wall_clock_warning_ratio must be a number in [0, 1)"
        raise BotDefinitionError(msg) from None
    if not math.isfinite(ratio) or not (0.0 <= ratio < 1.0):
        msg = "delegate: wall_clock_warning_ratio must be in [0, 1)"
        raise BotDefinitionError(msg)
    return ratio


def _delegate(data: dict) -> dict:
    """``delegate:``: agy runs whole turns of this bot (docs/agy-delegate-engine.md).

    Off unless ``enabled: true`` and the host's ``AGY_DELEGATE_ENABLED``;
    ``owner`` is the one subscription holder allowed to chat with it."""
    raw = data.get("delegate")
    if raw is None:
        return {}
    if not isinstance(raw, dict) or set(raw) - set(DELEGATE_KEYS):
        msg = f"delegate takes {', '.join(DELEGATE_KEYS)}"
        raise BotDefinitionError(msg)
    agent = str(raw.get("agent") or "")
    if agent not in DELEGATE_AGENTS:
        msg = f"delegate: agent must be one of {', '.join(DELEGATE_AGENTS)}"
        raise BotDefinitionError(msg)
    model = str(raw.get("model") or "").removeprefix("antigravity/")
    if model and not _DELEGATE_MODEL.fullmatch(model):
        msg = f"delegate: model must be one agy model slug, not {model!r}"
        raise BotDefinitionError(msg)
    via = str(raw.get("instructions_via") or "prompt")
    if via not in ("rules", "prompt"):
        msg = "delegate: instructions_via is rules or prompt"
        raise BotDefinitionError(msg)
    fallback = str(raw.get("fallback") or "none")
    if fallback not in ("none", "engine"):
        msg = "delegate: fallback is none or engine"
        raise BotDefinitionError(msg)
    wall_clock_warning_ratio = _parse_wall_clock_warning_ratio(
        raw.get("wall_clock_warning_ratio")
    )
    return {
        "agent": agent,
        "enabled": raw.get("enabled") is True,
        "owner": str(raw.get("owner") or ""),
        "model": model,
        "timeout_seconds": float(raw.get("timeout_seconds") or 600),
        **(
            {"wall_clock_warning_ratio": wall_clock_warning_ratio}
            if wall_clock_warning_ratio is not None
            else {}
        ),
        "instructions_via": via,
        "history_messages": int(raw.get("history_messages") or 40),
        "fallback": fallback,
        "allow_unapproved_exec": raw.get("allow_unapproved_exec") is True,
    }


def _tags(value) -> TagHints:
    try:
        return parse_tag_hints(value)
    except TagError as exc:
        raise BotDefinitionError(str(exc)) from exc


def _message_tags(value) -> MessageTagCatalog:
    try:
        return parse_message_tags(value)
    except TagError as exc:
        raise BotDefinitionError(str(exc)) from exc


def _message_tagging_enabled(value) -> bool:
    if value is None:
        return True
    if not isinstance(value, bool):
        msg = "message_tagging_enabled must be true or false"
        raise BotDefinitionError(msg)
    return value


_PRETURN_ROUTER_KEYS = frozenset(
    {
        "mode",
        "auto_threshold",
        "suggest_threshold",
        "max_auto_skills_per_turn",
        "max_active_tools",
        "max_preseed_tokens",
        "idle_turns",
        "timeout_seconds",
        "gate_hindsight",
    }
)


def _preturn_float(raw: dict, key: str, default: float) -> float:
    val = raw.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int | float):
        msg = f"preturn_router.{key} must be a number"
        raise BotDefinitionError(msg)
    return float(val)


def _preturn_int(raw: dict, key: str, default: int) -> int:
    val = raw.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int):
        msg = f"preturn_router.{key} must be an integer"
        raise BotDefinitionError(msg)
    return val


def _preturn_router(raw: Any) -> PreTurnRouterConfig:
    if raw is None:
        return PreTurnRouterConfig()
    if not isinstance(raw, dict):
        msg = "preturn_router must be a mapping"
        raise BotDefinitionError(msg)
    unknown = set(raw) - _PRETURN_ROUTER_KEYS
    if unknown:
        msg = f"Unknown preturn_router keys: {', '.join(sorted(map(str, unknown)))}"
        raise BotDefinitionError(msg)
    raw_mode = raw.get("mode", "auto")
    if raw_mode is False:
        mode = "off"
    elif isinstance(raw_mode, str):
        mode = raw_mode.strip()
    else:
        msg = "preturn_router.mode must be auto, suggest, or off"
        raise BotDefinitionError(msg)
    gate_hindsight = raw.get("gate_hindsight", True)
    if not isinstance(gate_hindsight, bool):
        msg = "preturn_router.gate_hindsight must be a boolean"
        raise BotDefinitionError(msg)
    try:
        return PreTurnRouterConfig(
            mode=mode,
            auto_threshold=_preturn_float(
                raw, "auto_threshold", DEFAULT_AUTO_THRESHOLD
            ),
            suggest_threshold=_preturn_float(
                raw, "suggest_threshold", DEFAULT_SUGGEST_THRESHOLD
            ),
            max_auto_skills_per_turn=_preturn_int(
                raw, "max_auto_skills_per_turn", DEFAULT_MAX_AUTO_SKILLS_PER_TURN
            ),
            max_active_tools=_preturn_int(
                raw, "max_active_tools", DEFAULT_MAX_ACTIVE_TOOLS
            ),
            max_preseed_tokens=_preturn_int(
                raw, "max_preseed_tokens", DEFAULT_MAX_PRESEED_TOKENS
            ),
            idle_turns=_preturn_int(raw, "idle_turns", DEFAULT_IDLE_TURNS),
            timeout_seconds=_preturn_float(
                raw, "timeout_seconds", DEFAULT_ROUTER_TIMEOUT_SECONDS
            ),
            gate_hindsight=gate_hindsight,
        )
    except (ValueError, TypeError) as exc:
        raise BotDefinitionError(str(exc)) from exc


def _optional_int(data: dict, key: str) -> int | None:
    value = data.get(key)
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        msg = f"{key} must be a number, not {value!r}"
        raise BotDefinitionError(msg) from None


def _mapping(data: dict, key: str) -> dict:
    value = data.get(key) or {}
    if not isinstance(value, dict):
        msg = f"{key} must be a mapping"
        raise BotDefinitionError(msg)
    return value


def _instructions(data: dict, root_dir: Path | None) -> str:
    if "instructions_text" in data:
        return str(data["instructions_text"])
    filename = data.get("instructions", DEFAULT_INSTRUCTIONS)
    if root_dir is None:
        return ""
    path = _inside(root_dir, filename)
    if not path.exists():
        if "instructions" in data:
            msg = f"Instructions file {filename} not found"
            raise BotDefinitionError(msg)
        return ""
    return path.read_text()


def _inside(root_dir: Path, relative: str) -> Path:
    path = (root_dir / relative).resolve()
    if not path.is_relative_to(root_dir.resolve()):
        msg = f"{relative} is outside the bot folder"
        raise BotDefinitionError(msg)
    return path


def _tool_path(value: Any, root_dir: Path | None) -> Path:
    if root_dir is None:
        msg = "Tool files need a bot folder"
        raise BotDefinitionError(msg)
    path = _inside(root_dir, str(value))
    if path.suffix != ".py":
        msg = f"Tool file {value} must be a .py file"
        raise BotDefinitionError(msg)
    return path


def _plugin(spec: Any) -> PluginSpec:
    if isinstance(spec, str):
        return PluginSpec(name=spec)
    if isinstance(spec, dict) and spec.get("name"):
        config = {k: v for k, v in spec.items() if k != "name"}
        return PluginSpec(name=spec["name"], config=config)
    msg = f"Invalid plugin entry: {spec!r}"
    raise BotDefinitionError(msg)


def _schedules(items: list) -> list:
    from django_ergo.bots.schedules import Schedule
    from django_ergo.bots.schedules import ScheduleError

    found, names, owners = [], set(), {}
    for item in items:
        try:
            schedule = Schedule.from_config(item)
        except ScheduleError as e:
            msg = f"schedules: {e}"
            raise BotDefinitionError(msg) from e
        if schedule.name in names:
            msg = f"schedules: two named {schedule.name!r}"
            raise BotDefinitionError(msg)
        names.add(schedule.name)
        for key in schedule.keys:
            if owners.setdefault(key, schedule.name) != schedule.name:
                msg = (
                    f"schedules: id or alias {key!r} is used by both "
                    f"{owners[key]!r} and {schedule.name!r}"
                )
                raise BotDefinitionError(msg)
        found.append(schedule)
    return found


def _icon(value: Any) -> str:
    icon = str(value or "").strip()
    if len(icon) > MAX_ICON_LENGTH:
        msg = f"icon: {value!r} is too long; use an emoji or a few characters"
        raise BotDefinitionError(msg)
    return icon


def _color(value: Any) -> str:
    color = str(value or "").strip()
    if color and color.lower() not in COLORS and not HEX_COLOR.match(color):
        msg = f"color: {value!r} must be a hex color like '#f59e0b' or one of {', '.join(COLORS)}"
        raise BotDefinitionError(msg)
    return color.lower() if color.lower() in COLORS else color


def _pin(chat: str, value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("path", "")
    pin = str(value).strip().lstrip("./")
    if not pin or pin.startswith("/") or ".." in pin.split("/"):
        msg = f"chats: {chat} pins {value!r}; pins are paths inside the bot folder"
        raise BotDefinitionError(msg)
    return pin


def _pin_labels(chat: str, values: list) -> dict[str, dict]:
    """The ``title`` and ``icon`` of pins written as mappings, by path."""
    labels = {}
    for value in values:
        if not isinstance(value, dict):
            continue
        label = {
            "title": str(value.get("title") or "").strip(),
            "icon": _icon(value.get("icon")),
        }
        if any(label.values()):
            labels[_pin(chat, value)] = label
    return labels


CHAT_COMPACTION_KEYS = ("compact_at_tokens", "keep_tokens")


def _chat_compaction(name: str, data) -> dict:
    if not data:
        return {}
    if not isinstance(data, dict) or set(data) - set(CHAT_COMPACTION_KEYS):
        msg = f"chats: {name}: compaction takes {', '.join(CHAT_COMPACTION_KEYS)}"
        raise BotDefinitionError(msg)
    return {key: int(value) for key, value in data.items()}


def _chats(data: dict, *, orchestration: bool) -> dict[str, ChatDefinition]:
    if not isinstance(data, dict):
        msg = "chats must map chat names to their settings"
        raise BotDefinitionError(msg)
    chats = {}
    for key, value in {MAIN: {}, **data}.items():
        name, config = str(key), value or {}
        if not CHAT_NAME.match(name):
            msg = f"chats: {name!r} must be lowercase letters, digits, - or _"
            raise BotDefinitionError(msg)
        retired = config.get("retired", False)
        if not isinstance(retired, bool):
            msg = f"chats: {name}: retired must be a boolean"
            raise BotDefinitionError(msg)
        if name == MAIN and retired:
            msg = "chats: main cannot be retired"
            raise BotDefinitionError(msg)
        default_skills = ["orchestration"] if name == MAIN and orchestration else []
        chats[name] = ChatDefinition(
            name=name,
            description=str(config.get("description") or ""),
            retired=retired,
            instructions=str(config.get("instructions") or ""),
            skills=[str(s) for s in config.get("skills", default_skills) or []],
            pins=[_pin(name, p) for p in config.get("pins") or []],
            pin_labels=_pin_labels(name, config.get("pins") or []),
            compaction=_chat_compaction(name, config.get("compaction")),
        )
    return chats
