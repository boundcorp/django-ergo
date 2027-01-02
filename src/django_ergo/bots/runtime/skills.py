# ruff: noqa: SLF001

"""Bot runtime implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._facade import facade as _facade

if TYPE_CHECKING:
    from pathlib import Path

    from django_ergo.bots.definition import PluginSpec
    from django_ergo.bots.plugins import BotPlugin
    from django_ergo.bots.skillset import SkillDef
    from django_ergo.bots.tools import ToolContext
    from django_ergo.bots.tools import ToolModule
    from django_ergo.conversation.toolkit import Toolkit

    from . import Bot


class SkillsMixin:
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
        specs = [_facade().PluginSpec(spec.name, dict(spec.config)) for spec in specs]
        for skill in list(self.skills):
            wanted_specs = []
            clash = ""
            for name, wanted in skill.plugins.items():
                cls = _facade().resolve_plugin_class(name)
                spec = next(
                    (s for s in specs if _facade().resolve_plugin_class(s.name) is cls),
                    None,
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
                    _facade().logger.warning(
                        "%s: leaving out default skill (%s)", self.name, clash
                    )
                    self.skills.remove(skill)
                    continue
                raise ValueError(clash)
            for name, spec, wanted in wanted_specs:
                if spec is None:
                    specs.append(_facade().PluginSpec(name, dict(wanted)))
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
            _facade().SkillDef(
                "history",
                "Read and search this conversation and your other chats with this person",
                toolkits=lambda ctx: [
                    _facade().MessageHistoryToolkit(
                        [_facade().SessionSource(ctx.session)],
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
            _facade().SkillDef(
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
            _facade().SkillDef(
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
            _facade().SkillDef(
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
                _facade().SkillDef(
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
                _facade().SkillDef(
                    "introspection",
                    "Read your own config, instructions, tool code and files (read-only), "
                    "and Ergo's source",
                    toolkits=lambda ctx: [introspection_toolkit(self, ctx)],
                    source="built-in",
                )
            )
        if self.definition.orchestration:
            defs.append(
                _facade().SkillDef(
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
                _facade().SkillDef(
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
            doc = (
                _facade().inspect.getdoc(module.module) if module.module else ""
            ) or ""
            defs.append(
                _facade().SkillDef(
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
                _facade().SkillDef(
                    name,
                    (_facade().inspect.getdoc(factory) or "").split("\n")[0]
                    or f"Tools from {path}",
                    toolkits=lambda ctx, factory=factory: _facade()._as_list(
                        factory(ctx)
                    ),
                    requires=requires.get(name, []),
                    source=path,
                )
            )
        for plugin in self.plugins:
            if type(plugin).toolkits is _facade().BotPlugin.toolkits:
                continue  # a plugin without tools (e.g. telegram) isn't a skill
            defs.append(
                _facade().SkillDef(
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
                _facade().SkillDef(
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
            cache[path] = _facade().load_tool_module(path, self.name).module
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
            [_facade().FunctionToolkit(module.tools, ctx)] if module.tools else []
        )
        if module.toolkit_factory is not None:
            toolkits.extend(_facade()._as_list(module.toolkit_factory(ctx)))
        return toolkits

    @classmethod
    def load(cls, path: str | Path, **kwargs) -> Bot:
        return cls(_facade().BotDefinition.load(path), **kwargs)

    def plugin(self, name: str) -> BotPlugin | None:
        for plugin in self.plugins:
            if plugin.name == name:
                return plugin
        return None
