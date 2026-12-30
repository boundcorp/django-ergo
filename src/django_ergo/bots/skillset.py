"""Skills: one way to give a bot instructions and tools, loaded when needed.

Everything a bot can do beyond answering is a skill:

- a skill folder (``skills/<name>/SKILL.md``, optionally with ``tools.py``),
- a tool file listed in bot.yaml (``tools/tandoor.py`` is the ``tandoor`` skill),
- a plugin that adds tools (``orca``, ``bash``, ``attachments``, ``ergo_kb``...),
- built-ins: ``history`` (reading past conversations), ``todos`` (the chat's
  todo list, see ``bots.todos``) and ``orchestration``
  (messaging threads and other bots).

A chat's per-turn context lists its skills before answering.
``ergo_skill_load`` returns a skill's
instructions and offers its tools from the next model call on, in the same
turn. A skill whose tools go ``unload_after_turns`` turns unused (default 8,
counting every turn in the chat) is dropped again; ``ergo_skill_unload``
drops one sooner. Loaded skills are kept per chat in the session's metadata.

``history`` is always loaded, and so are the skills a chat lists in bot.yaml
(``chats: {main: {skills: [...]}}``, ``threads: {skills: [...]}``) and skill
folders marked ``always_load``. Loading a skill also loads the skills it
``requires`` (front matter, or ``skills: {requires: {...}}`` in bot.yaml).

While unloaded, a plugin skill can still show a one-line hint in the
listing (e.g. "3 files in this chat"), and its instructions and context
arrive with it when it loads.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any

from django_ergo.conversation.toolkit import AutoApproveDecision
from django_ergo.conversation.toolkit import Toolkit

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Collection

    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.adapters import ToolAdapter
    from django_ergo.conversation.context import ContextSource
    from django_ergo.conversation.structured import PreSeedCall

logger = logging.getLogger(__name__)

LIST_TOOL = "ergo_skills_list"
LOAD_TOOL = "ergo_skill_load"
UNLOAD_TOOL = "ergo_skill_unload"
STATE_KEY = "skills"
AUTO_STATE_KEY = "auto_skills"
ALWAYS = "history"
SKILL_DESCRIPTION_CHARS = 120


@dataclass
class SkillDef:
    """One skill of a bot. ``toolkits``, ``context`` and ``hint`` take the turn's ToolContext."""

    name: str
    description: str
    instructions: str = ""
    toolkits: Callable[[ToolContext], list[Toolkit]] | None = None
    context: Callable[[ToolContext, str], list[ContextSource]] | None = None
    hint: Callable[[ToolContext], str] | None = None
    requires: list[str] = field(default_factory=list)
    always: bool = False
    source: str = ""


def _bot_dir_security_digest(bot) -> str:
    """SHA-256 over the bot's config, instructions, skill files, and Python modules."""
    import hashlib
    import json
    from pathlib import Path

    definition = getattr(bot, "definition", None)
    root = getattr(definition, "root_dir", None)
    if root is None:
        return ""
    root_path = Path(root)
    if not root_path.is_dir():
        return ""
    skip_dirs = {"__pycache__", ".git", ".venv", "node_modules"}
    extensions = {".py", ".yaml", ".yml", ".md"}
    entries: list[tuple[str, str]] = []
    for path in sorted(root_path.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in extensions:
            continue
        rel = path.relative_to(root_path)
        if any(part in skip_dirs or part.startswith(".") for part in rel.parts):
            continue
        try:
            entries.append(
                (rel.as_posix(), hashlib.sha256(path.read_bytes()).hexdigest())
            )
        except OSError:
            entries.append((rel.as_posix(), "unreadable"))
    encoded = json.dumps(entries, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


class SkillSet(Toolkit):
    """A chat's skills for one turn: the loader tools, plus the tools of loaded skills."""

    def __init__(  # noqa: PLR0913
        self,
        ctx: ToolContext,
        skills: list[SkillDef],
        *,
        always: set[str] | None = None,
        unload_after_turns: int = 8,
        auto_idle_turns: int = 5,
        turn: int = 0,
        save: Callable[[dict], None] | None = None,
        state: dict | None = None,
        auto_skills: Collection[str] | None = None,
        save_auto: Callable[[list[str]], None] | None = None,
        offered: set[str] | None = None,
        message: str = "",
    ):
        # Single tools offered without loading their skill (a service turn's plan).
        self.offered = frozenset(offered or ())
        self.ctx = ctx
        self.skills = {s.name: s for s in skills}
        self.turn = turn
        self.unload_after_turns = unload_after_turns
        self.auto_idle_turns = auto_idle_turns
        self._save = save
        self._save_auto = save_auto
        self._toolkits: dict[str, list[Toolkit]] = {}
        self._extra_pre_seeds: list[PreSeedCall] = []
        self.always = {n for n in (always or set()) | {ALWAYS} if n in self.skills}
        self.always |= {s.name for s in skills if s.always}
        self.always = self.closure(self.always)
        # Legacy sessions stored only names; start their idle clock now.
        if isinstance(state, list):
            loaded = {name: turn for name in state if name in self.skills}
        else:
            loaded = {k: int(v) for k, v in (state or {}).items() if k in self.skills}
        order = state.get("_active_order", []) if isinstance(state, dict) else []
        self.active_order = list(
            dict.fromkeys(
                [n for n in order if n in loaded] + sorted(set(loaded) - set(order))
            )
        )
        self.auto_skills: set[str] = {
            str(name) for name in (auto_skills or ()) if str(name) in loaded
        }
        referenced = self._refresh_referenced_skills(loaded, message)
        if unload_after_turns > 0 or auto_idle_turns > 0:
            stale = self._stale_skills(loaded, referenced)
            for name in stale:
                loaded.pop(name)
                self.auto_skills.discard(name)
            self.loaded = loaded
            if stale or referenced or isinstance(state, list):
                if stale:
                    logger.info("Auto-pruned idle skills: %s", ", ".join(sorted(stale)))
                self.persist()
        else:
            self.loaded = loaded

    def _refresh_referenced_skills(
        self, loaded: dict[str, int], message: str
    ) -> set[str]:
        referenced: set[str] = set()
        if not isinstance(message, str) or not message:
            return referenced
        import re

        for name in loaded:
            names = [name, *self.tool_names(name)]
            if any(
                re.search(
                    r"(?<![\w-])" + re.escape(n) + r"(?![\w-])",
                    message,
                    re.IGNORECASE,
                )
                for n in names
            ):
                referenced.add(name)
                loaded[name] = self.turn
        return referenced

    def _stale_skills(self, loaded: dict[str, int], referenced: set[str]) -> list[str]:
        stale: list[str] = []
        for k, last in loaded.items():
            if k in self.always or k in referenced:
                continue
            ttl = (
                self.auto_idle_turns
                if (k in self.auto_skills and self.auto_idle_turns > 0)
                else self.unload_after_turns
            )
            if ttl > 0 and self.turn - last > ttl:
                stale.append(k)
        protected = self.closure(set(loaded) - set(stale) | self.always)
        return [name for name in stale if name not in protected]

    # -- state -------------------------------------------------------------

    def closure(self, names: set[str]) -> set[str]:
        """``names`` plus everything they require, transitively."""
        found, todo = set(), list(names)
        while todo:
            name = todo.pop()
            if name in found or name not in self.skills:
                continue
            found.add(name)
            todo.extend(self.skills[name].requires)
        return found

    def is_loaded(self, name: str) -> bool:
        return name in self.always or name in self.loaded

    @property
    def active(self) -> list[str]:
        base = [n for n in self.skills if n in self.always]
        dynamic = [
            n
            for n in self.active_order
            if n in self.loaded and n not in self.always and n in self.skills
        ]
        return [*base, *dynamic]

    def active_skill_names(self) -> list[str]:
        return self.active

    def active_tool_count(self) -> int:
        """Total number of active tool schemas currently exposed by this SkillSet."""
        from django_ergo.conversation.adapters import ClaudeToolAdapter

        return len(self.get_tools_schema(ClaudeToolAdapter()))

    def persist(self) -> None:
        self.active_order = [n for n in self.active_order if n in self.loaded]
        if self._save is not None:
            try:
                self._save({**self.loaded, "_active_order": list(self.active_order)})
            except Exception:
                logger.exception("Could not save loaded skills")
        if self._save_auto is not None:
            try:
                self._save_auto(sorted(self.auto_skills))
            except Exception:
                logger.exception("Could not save auto-loaded skills")

    def load(self, name: str) -> list[str]:
        """Load a skill and what it requires. Returns the names newly loaded."""
        if name not in self.skills:
            known = ", ".join(sorted(self.skills)) or "none"
            msg = f"No skill named {name!r}. Skills: {known}"
            raise ValueError(msg)
        added = []
        for each in sorted(self.closure({name})):
            if not self.is_loaded(each):
                added.append(each)
                self.active_order.append(each)
            if each not in self.always:
                self.loaded[each] = self.turn
                self.auto_skills.discard(each)
        self.persist()
        return added

    def auto_load(self, name: str, *, max_active_tools: int | None = None) -> list[str]:
        """Auto-load ``name`` (and its dependencies) at the end of active schemas."""
        if name not in self.skills:
            return []
        closure_names = [
            each for each in sorted(self.closure({name})) if each not in self.always
        ]
        newly_added = [each for each in closure_names if not self.is_loaded(each)]
        if max_active_tools is not None and newly_added:
            added_tools = sum(len(self.tool_names(each)) for each in newly_added)
            if self.active_tool_count() + added_tools > max_active_tools:
                return []
        for each in closure_names:
            if not self.is_loaded(each):
                self.auto_skills.add(each)
                self.active_order.append(each)
            self.loaded[each] = self.turn
        self.persist()
        return newly_added

    def unload(self, name: str) -> str:
        if name in self.always:
            return f"{name} is always loaded in this chat."
        if self.loaded.pop(name, None) is None:
            return f"{name} wasn't loaded."
        self.auto_skills.discard(name)
        self.persist()
        return f"Unloaded {name}; load it again any time."

    def prune_compacted(self, retained_text: str) -> None:
        """Drop idle skills absent from retained history, preserving dependencies."""
        import re

        protected = set(self.always)
        for name, last in self.loaded.items():
            if last >= self.turn or any(
                re.search(
                    r"(?<![\w-])" + re.escape(value) + r"(?![\w-])",
                    retained_text,
                    re.IGNORECASE,
                )
                for value in [name, *self.tool_names(name)]
            ):
                protected.add(name)
        protected = self.closure(protected)
        stale = set(self.loaded) - protected
        if stale:
            for name in stale:
                self.loaded.pop(name, None)
                self.auto_skills.discard(name)
            logger.info("Auto-pruned compacted skills: %s", ", ".join(sorted(stale)))
            self.persist()

    def toolkits_of(self, name: str) -> list[Toolkit]:
        if name not in self._toolkits:
            factory = self.skills[name].toolkits
            try:
                self._toolkits[name] = list(factory(self.ctx) or []) if factory else []
            except Exception:
                logger.exception("Skill %s couldn't build its tools", name)
                self._toolkits[name] = []
        return self._toolkits[name]

    def owner_of(self, tool_name: str) -> tuple[str, Toolkit] | None:
        for name in self.skills:
            for toolkit in self.toolkits_of(name):
                if toolkit.has_tool(tool_name):
                    return name, toolkit
        return None

    def tool_names(self, name: str) -> list[str]:
        from django_ergo.conversation.adapters import ClaudeToolAdapter

        adapter = ClaudeToolAdapter()
        return [
            schema["name"]
            for kit in self.toolkits_of(name)
            for schema in kit.get_tools_schema(adapter)
        ]

    def _listable_skills(self):
        """Yield the skills shown by the list tool and per-turn context."""
        for name, skill in self.skills.items():
            if name == ALWAYS or (not self.tool_names(name) and not skill.instructions):
                continue
            yield name, skill

    def context_summary(self) -> str:
        """A compact per-turn listing of skills and their current loaded state."""
        lines = []
        for name, skill in self._listable_skills():
            description = " ".join((skill.description or "no description").split())
            if len(description) > SKILL_DESCRIPTION_CHARS:
                description = f"{description[: SKILL_DESCRIPTION_CHARS - 3]}..."
            state = "loaded" if self.is_loaded(name) else "not loaded"
            lines.append(f"- {name} ({state}): {description}")
        return "\n".join(lines)

    def listing(self) -> str:
        lines = [
            (
                "Skills (ergo_skill_load gives you a skill's instructions and tools; "
                "load one before doing that kind of task):"
            )
        ]
        for name, skill in self._listable_skills():
            tools = self.tool_names(name)
            state = "loaded" if self.is_loaded(name) else "not loaded"
            line = f"- {name} [{state}]: {skill.description or 'no description'}"
            if tools:
                line += f" ({len(tools)} tools)"
            if skill.hint is not None and not self.is_loaded(name):
                try:
                    if hint := skill.hint(self.ctx):
                        line += f" — {hint}"
                except Exception:
                    logger.exception("Skill %s hint failed", name)
            lines.append(line)
        if len(lines) == 1:
            return "This bot has no skills to load."
        return "\n".join(lines)

    def load_result(self, name: str) -> str:
        added = self.load(name)
        parts = []
        for each in [name, *[a for a in added if a != name]]:
            skill = self.skills[each]
            block = [f"# Skill: {each}"]
            if skill.instructions:
                block.append(skill.instructions)
            for source in self._context_of(each, ""):
                section = source.render(4000)
                if section is not None:
                    block.append(f"## {section.title}\n{section.body}")
            tools = self.tool_names(each)
            if tools:
                block.append("Tools now available: " + ", ".join(tools))
            parts.append("\n\n".join(block))
        return "\n\n".join(parts)

    def _context_of(self, name: str, message: str) -> list[ContextSource]:
        context = self.skills[name].context
        if context is None:
            return []
        try:
            return list(context(self.ctx, message) or [])
        except Exception:
            logger.exception("Skill %s context failed", name)
            return []

    def context_sources(self, message: str) -> list[ContextSource]:
        """The context of every loaded skill, for this turn."""
        return [
            source for name in self.active for source in self._context_of(name, message)
        ]

    def _loader_schemas(self, adapter: ToolAdapter) -> list[dict]:
        from django_ergo.bots.tools import BotTool
        from django_ergo.bots.tools import FunctionToolkit

        name_param = {
            "name": {"type": "string", "description": "A skill name from the listing"}
        }
        tools = [
            BotTool(
                LIST_TOOL,
                "List this bot's skills and which are loaded.",
                lambda: None,
                {},
                [],
            ),
            BotTool(
                LOAD_TOOL,
                "Load a skill: returns its instructions and makes its tools available.",
                lambda name: None,
                name_param,
                ["name"],
            ),
            BotTool(
                UNLOAD_TOOL,
                "Drop a loaded skill you no longer need.",
                lambda name: None,
                name_param,
                ["name"],
            ),
        ]
        return FunctionToolkit(tools).get_tools_schema(adapter)

    # -- Toolkit -------------------------------------------------------------

    def has_tool(self, tool_name: str) -> bool:
        return (
            tool_name in (LIST_TOOL, LOAD_TOOL, UNLOAD_TOOL)
            or self.owner_of(tool_name) is not None
        )

    def get_tools_schema(self, adapter: ToolAdapter) -> list[dict]:
        schemas = self._loader_schemas(adapter)
        for name in self.active:
            for toolkit in self.toolkits_of(name):
                schemas.extend(toolkit.get_tools_schema(adapter))
        if self.offered:
            schemas.extend(self._offered_schemas(adapter))
        return schemas

    def _offered_schemas(self, adapter: ToolAdapter) -> list[dict]:
        """The offered tools of skills that aren't loaded (``self.skills`` holds
        only the skills this actor may use)."""
        from django_ergo.conversation.adapters import ClaudeToolAdapter

        names = ClaudeToolAdapter()
        return [
            schema
            for skill in self.skills
            if not self.is_loaded(skill)
            for toolkit in self.toolkits_of(skill)
            for named, schema in zip(
                toolkit.get_tools_schema(names),
                toolkit.get_tools_schema(adapter),
                strict=True,
            )
            if named["name"] in self.offered
        ]

    def execute_tool(self, tool_name: str, arguments: dict) -> Any:
        if tool_name == LIST_TOOL:
            return self.listing()
        if tool_name == LOAD_TOOL:
            return self.load_result(str(arguments.get("name", "")))
        if tool_name == UNLOAD_TOOL:
            return self.unload(str(arguments.get("name", "")))
        found = self.owner_of(tool_name)
        if found is None:
            msg = f"Unknown tool: {tool_name}"
            raise ValueError(msg)
        name, toolkit = found
        if name not in self.always and (
            name in self.loaded or tool_name not in self.offered
        ):
            # Using a tool keeps its skill loaded (and loads it if it wasn't);
            # an offered tool stays the only one offered.
            for each in sorted(self.closure({name}) - self.always):
                if each not in self.loaded:
                    self.active_order.append(each)
                self.loaded[each] = self.turn
            self.persist()
        return toolkit.execute_tool(tool_name, arguments)

    def _policy_review_required(self, tool_name: str) -> bool:
        """Whether this tool must pass canonical plain-text policy review.

        Applies to ALL actual tools (including ``requires_approval=False``
        effects and reads, and tools declaring ``auto_approve``) on restricted
        actor turns when ``telegram.policy`` is configured. Skill-loader
        meta-tools and ``policy.review_exempt_tools`` (default:
        ``ergo_telegram_message``) are excluded. ``super_admin`` turns keep
        their exact existing behavior.
        """
        if tool_name in (LIST_TOOL, LOAD_TOOL, UNLOAD_TOOL):
            return False
        from django_ergo.bots.policy_review import is_restricted_actor
        from django_ergo.bots.policy_review import policy_for_bot

        policy = policy_for_bot(getattr(self.ctx, "bot", None))
        if policy is None or not is_restricted_actor(self.ctx):
            return False
        if tool_name in policy.review_exempt_tools:
            return False
        return self.owner_of(tool_name) is not None

    def requires_approval(self, tool_name: str) -> bool:
        if self._policy_review_required(tool_name):
            return True
        found = self.owner_of(tool_name)
        return bool(found and found[1].requires_approval(tool_name))

    def repeat_safe(self, tool_name: str) -> bool:
        found = self.owner_of(tool_name)
        checker = getattr(found[1], "repeat_safe", None) if found else None
        return bool(callable(checker) and checker(tool_name) is True)

    def supports_pending_revalidation(self, tool_name: str) -> bool:
        found = self.owner_of(tool_name)
        return bool(found and found[1].supports_pending_revalidation(tool_name))

    def tool_revision(self, tool_name: str) -> str:
        import hashlib
        import json

        found = self.owner_of(tool_name)
        if found is None:
            return ""
        skill_name, toolkit = found
        inner = toolkit.tool_revision(tool_name)
        if not inner:
            return ""
        bot = getattr(self.ctx, "bot", None)
        plugin_configs = [
            {
                "name": getattr(plugin, "name", ""),
                "type": f"{type(plugin).__module__}.{type(plugin).__qualname__}",
                "config": getattr(plugin, "config", None),
            }
            for plugin in (getattr(bot, "plugins", ()) or () if bot is not None else ())
            if getattr(plugin, "skill_name", "") == skill_name
            or getattr(plugin, "name", "") == skill_name
        ]
        definition = getattr(bot, "definition", None)
        bot_config = (
            {
                "allowed_users": getattr(definition, "allowed_users", None),
                "delegate": getattr(definition, "delegate", None),
                "chats": getattr(definition, "chats", None),
                "skill_includes": getattr(definition, "skill_includes", None),
                "skill_requires": getattr(definition, "skill_requires", None),
            }
            if definition is not None
            else None
        )
        payload = {
            "skill": skill_name,
            "inner": inner,
            "requires_approval": bool(self.requires_approval(tool_name)),
            "plugins": plugin_configs,
            "bot_config": bot_config,
            "bot_dir_digest": _bot_dir_security_digest(bot),
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=str
        )
        return hashlib.sha256(encoded.encode()).hexdigest()

    async def auto_approve(
        self, tool_name: str, arguments: dict, tool_id: str
    ) -> bool | AutoApproveDecision:
        found = self.owner_of(tool_name)
        if found is None:
            return False
        _skill_name, toolkit = found
        if not self._policy_review_required(tool_name):
            return await toolkit.auto_approve(tool_name, arguments, tool_id)
        from django_ergo.bots.policy_review import policy_auto_approve

        # Deterministic native security gates (e.g. attachments.import) cannot
        # be weakened by the policy reviewer, and bespoke auto_approve=True
        # hooks cannot bypass canonical policy review.
        tool = (
            toolkit.tools.get(tool_name)
            if hasattr(toolkit, "tools") and isinstance(toolkit.tools, dict)
            else None
        )
        if (
            toolkit.requires_approval(tool_name)
            and (tool is None or tool.auto_approve is None)
            and "service_actor" in (getattr(self.ctx, "turn", None) or {})
        ):
            # A human-approval-only tool: a service request never has it
            # approved by the reviewer; it goes to the super_admin approval route.
            return False
        if toolkit.requires_approval(tool_name) and (
            tool is None or tool.auto_approve not in (None, policy_auto_approve)
        ):
            native = await toolkit.auto_approve(tool_name, arguments, tool_id)
            if isinstance(native, AutoApproveDecision):
                if native.decision != "allow":
                    return native
            elif native is not True:
                return False
        return await self._review_policy_call(tool, tool_name, arguments, tool_id)

    async def _review_policy_call(
        self, tool, tool_name: str, arguments: dict, tool_id: str
    ) -> bool | AutoApproveDecision:
        from django_ergo.bots.policy_review import review_tool_call

        if tool is not None and getattr(tool, "aliases", None):
            from django_ergo.conversation.tool_dispatch import ToolError
            from django_ergo.conversation.toolkit import normalize_arguments

            try:
                arguments = normalize_arguments(tool, arguments or {})
            except ToolError:
                return False
        return await review_tool_call(self.ctx, tool_name, arguments, tool_id)

    def approval_preview(self, tool_name: str, arguments: dict):
        found = self.owner_of(tool_name)
        return found[1].approval_preview(tool_name, arguments) if found else None

    def render_overview(self) -> str:
        return ""

    def pre_seeds(self) -> list[PreSeedCall]:
        return [
            *self._extra_pre_seeds,
            *(
                seed
                for name in self.active
                for toolkit in self.toolkits_of(name)
                for seed in toolkit.pre_seeds()
            ),
        ]

    def get_bound_knowledgebases(self) -> list[tuple]:
        return [
            kb
            for name in self.active
            for kit in self.toolkits_of(name)
            for kb in kit.get_bound_knowledgebases()
        ]
