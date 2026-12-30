"""Bot plugins: add toolkits and context, and hook into the bot lifecycle.

A plugin is a class with any of these hooks::

    class MyPlugin(BotPlugin):
        name = "my_plugin"

        def on_load(self): ...                         # bot constructed
        def toolkits(self, ctx): return [...]          # tools for a session
        def context_sources(self, ctx, message): ...   # context for a turn
        async def on_session_created(self, session): ...
        async def before_turn(self, session, message): ...
        async def after_turn(self, session, message, result): ...
        async def on_session_closed(self, session): ...
        async def serve(self): ...                     # long-running, e.g. a channel
        def webhooks(self): return {"update": handler} # see django_ergo.bots.webhooks
        def agent_managers(self): return {"name": m}   # see django_ergo.bots.agents

``bot.yaml`` names plugins by short name (official plugins in
``django_ergo.plugins``, listed below, or
``DJANGO_ERGO["BOT_PLUGINS"]``) or by dotted path ``module:Class``. Every
other key in the plugin entry is passed as ``config``.
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

if TYPE_CHECKING:
    from collections.abc import Callable

    from django_ergo.bots.agents import AgentManager
    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.runtime import TurnResult
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.context import ContextSource
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.toolkit import Toolkit

OFFICIAL_PLUGINS = {
    "analysis": "django_ergo.plugins.analysis.AnalysisPlugin",
    "dev": "django_ergo.plugins.dev.DevPlugin",
    "ergo_kb": "django_ergo.plugins.kb.ErgoKBPlugin",
    "hindsight_memory": "django_ergo.plugins.hindsight_memory.HindsightMemoryPlugin",
    "bot_management": "django_ergo.plugins.bot_management.BotManagementPlugin",
    "telegram": "django_ergo.plugins.telegram.TelegramPlugin",
    "orca": "django_ergo.plugins.orca.OrcaPlugin",
    "local_shell": "django_ergo.plugins.local_shell.LocalShellPlugin",
    "bash": "django_ergo.plugins.bash.BashPlugin",
    "browser": "django_ergo.plugins.browser.BrowserPlugin",
    "kubectl": "django_ergo.plugins.kubectl.KubectlPlugin",
    "attachments": "django_ergo.plugins.attachments.AttachmentsPlugin",
    "private_exports": "django_ergo.plugins.private_exports.PrivateExportsPlugin",
    "pages": "django_ergo.plugins.pages.PagesPlugin",
    "web_search": "django_ergo.plugins.web_search.WebSearchPlugin",
    "runpod": "django_ergo.plugins.runpod.plugin.RunpodPlugin",
    "observability": "django_ergo.plugins.observability.ObservabilityPlugin",
    "service_intake": "django_ergo.plugins.service_intake.ServiceIntakePlugin",
}


@dataclass(frozen=True)
class PluginRequirement:
    """Optional extra and Django app requirements for an official plugin."""

    extra: str = ""
    installed_app: str = ""
    packages: tuple[str, ...] = ()


OFFICIAL_PLUGIN_REQUIREMENTS: dict[str, PluginRequirement] = {
    "analysis": PluginRequirement(installed_app="django_ergo"),
    "dev": PluginRequirement(extra="bots", packages=("yaml",)),
    "hindsight_memory": PluginRequirement(extra="bots", packages=("httpx",)),
    "telegram": PluginRequirement(extra="telegram"),
    "orca": PluginRequirement(extra="orca"),
    "browser": PluginRequirement(extra="browser", packages=("playwright",)),
    "kubectl": PluginRequirement(extra="kubectl"),
    "pages": PluginRequirement(extra="bots", packages=("jinja2", "markdown_it")),
    "private_exports": PluginRequirement(installed_app="django_ergo"),
    "runpod": PluginRequirement(
        extra="runpod", installed_app="django_ergo.plugins.runpod"
    ),
    "observability": PluginRequirement(extra="observability", packages=("matplotlib",)),
}


def available_plugins() -> dict[str, str]:
    """Return registered plugin short-name -> dotted path without importing them."""
    from django_ergo.settings import api_settings

    custom = getattr(api_settings, "BOT_PLUGINS", None) or {}
    return {**OFFICIAL_PLUGINS, **custom}


def _official_requirement(name: str, path: str) -> PluginRequirement | None:
    official = OFFICIAL_PLUGINS.get(name)
    if official and path.replace(":", ".") == official.replace(":", "."):
        return OFFICIAL_PLUGIN_REQUIREMENTS.get(name)
    return None


def check_plugin_available(name: str) -> tuple[bool, str]:
    """Check whether ``name``'s declared extra/app prerequisites are satisfied
    without importing the plugin module."""
    plugins = available_plugins()
    if name not in plugins:
        return False, f"Unknown bot plugin {name!r}"
    req = _official_requirement(name, plugins[name])
    if req is None:
        return True, ""
    if (
        req.installed_app
        and settings.configured
        and not apps.is_installed(req.installed_app)
    ):
        return (
            False,
            f"Bot plugin {name!r} requires {req.installed_app!r} in INSTALLED_APPS.",
        )
    missing = [pkg for pkg in req.packages if importlib.util.find_spec(pkg) is None]
    if missing:
        extra_hint = f" (install 'django-ergo[{req.extra}]')" if req.extra else ""
        return (
            False,
            f"Bot plugin {name!r} is missing optional package(s): "
            f"{', '.join(missing)}{extra_hint}.",
        )
    return True, ""


class BotPlugin:
    name: str = ""
    # A plugin that adds tools is a skill (see bots.skillset): loaded on
    # request, with this description in the listing.
    description: str = ""

    # Plugins that take a ``root_only`` option set this from their config:
    # True keeps their tools to main and named chats (not threads).
    root_only: bool = False

    def __init__(self, bot: Bot, config: dict[str, Any] | None = None):
        self.bot = bot
        self.config = dict(config or {})

    def _applies(self, ctx: ToolContext) -> bool:
        """False in a thread when ``root_only`` is on."""
        return not (self.root_only and ctx.bot and not ctx.bot.is_root(ctx.session))

    def delegate_unapproved_exec(self) -> bool:
        """Whether this plugin exposes unapproved execution that could bypass approvals.

        Fail-closed by default: unknown or custom plugins are treated as
        capable of unapproved execution unless they explicitly declare
        otherwise, so pairing them with approval-gated tools is refused on
        delegated turns.
        """
        return True

    def on_load(self) -> None:
        """Called once, after the bot and all its plugins are constructed."""

    def toolkits(self, ctx: ToolContext) -> list[Toolkit]:
        return []

    def context_sources(self, ctx: ToolContext, message: str) -> list[ContextSource]:
        """Context for a turn, while the plugin's skill is loaded."""
        return []

    def always_context_sources(
        self, ctx: ToolContext, message: str
    ) -> list[ContextSource]:
        """Context for every turn, loaded or not (e.g. a KB's root article)."""
        return []

    def skill_hint(self, ctx: ToolContext) -> str:
        """A short note for the skill listing while it's not loaded."""
        return ""

    @property
    def skill_name(self) -> str:
        return self.name

    def worker_functions(self) -> dict[str, Callable]:
        """Functions this plugin's tools start as workers, by name ("<plugin>:<name>")."""
        return {}

    def agent_managers(self) -> dict[str, AgentManager]:
        """Agent managers this plugin adds (where coding agents run), by name.
        Return the same instances on every call."""
        return {}

    def worker_log(self, worker) -> dict | None:
        """The recent output of one of this plugin's workers, read now, as
        ``{"source", "entries": [{"kind", "text", "at"}]}``; None if it has none."""
        return None

    @property
    def skill_instructions(self) -> str:
        """What the model reads when it loads this plugin's skill."""
        return ""

    @property
    def skill_requires(self) -> list[str]:
        """Skills loaded along with this one."""
        return []

    async def on_session_created(self, session: ConversationSession) -> None:
        pass

    async def before_turn(self, session: ConversationSession, message: str) -> None:
        pass

    async def after_turn(
        self, session: ConversationSession, message: str, result: TurnResult
    ) -> None:
        pass

    async def on_session_closed(self, session: ConversationSession) -> None:
        pass

    async def serve(self) -> None:
        """Long-running work, such as polling a chat channel. Optional."""

    def webhooks(self) -> dict[str, Callable]:
        """Webhook handlers by name: ``async handler(request) -> response``.

        Served at ``<BOT_WEBHOOK_BASE_URL>/<bot>/<plugin>/<name>/`` when the
        project includes ``django_ergo.bots.urls``. A handler returns an
        ``HttpResponse``, a JSON-able value, or None for an empty 200.
        """
        return {}

    def webhook_url(self, name: str) -> str | None:
        """This plugin's public URL for one of its webhooks, if one is set."""
        from django_ergo.settings import api_settings

        base = api_settings.BOT_WEBHOOK_BASE_URL
        if not base:
            return None
        return f"{base.rstrip('/')}/{self.bot.name}/{self.name}/{name}/"


def _missing_plugin_import_error(
    name: str, exc: ImportError, req: PluginRequirement | None
) -> ImportError:
    if isinstance(exc, ModuleNotFoundError):
        missing = exc.name or "an optional dependency"
        root = missing.split(".")[0]
        if root in {"psycopg", "psycopg2", "pgvector"}:
            msg = (
                f"Bot plugin {name!r} requires legacy database dependencies "
                f"({missing!r}); install 'django-ergo[legacy]'."
            )
            return ImportError(msg)
        if req and req.extra:
            msg = (
                f"Bot plugin {name!r} requires optional dependency {missing!r}; "
                f"install 'django-ergo[{req.extra}]'."
            )
            return ImportError(msg)
        msg = f"Bot plugin {name!r} requires optional dependency {missing!r}."
        return ImportError(msg)
    if req and req.extra:
        msg = (
            f"Bot plugin {name!r} could not be loaded ({exc}); "
            f"install 'django-ergo[{req.extra}]'."
        )
        return ImportError(msg)
    msg = f"Bot plugin {name!r} could not be loaded: {exc}"
    return ImportError(msg)


def resolve_plugin_class(name: str) -> type[BotPlugin]:
    from django_ergo.settings import api_settings

    custom = getattr(api_settings, "BOT_PLUGINS", None) or {}
    is_known = name in custom or name in OFFICIAL_PLUGINS
    path = (custom.get(name) or OFFICIAL_PLUGINS.get(name) or name).replace(":", ".")
    req = _official_requirement(name, path)
    if (
        req
        and req.installed_app
        and settings.configured
        and not apps.is_installed(req.installed_app)
    ):
        msg = f"Bot plugin {name!r} requires {req.installed_app!r} in INSTALLED_APPS."
        raise ImproperlyConfigured(msg)
    try:
        cls = import_string(path)
    except ImportError as e:
        if not is_known:
            msg = f"Unknown bot plugin {name!r}"
            raise ValueError(msg) from e
        raise _missing_plugin_import_error(name, e, req) from e
    except RuntimeError as e:
        if "INSTALLED_APPS" in str(e):
            app_name = req.installed_app if req and req.installed_app else "django_ergo"
            msg = f"Bot plugin {name!r} requires {app_name!r} in INSTALLED_APPS."
            raise ImproperlyConfigured(msg) from e
        raise
    if not (isinstance(cls, type) and issubclass(cls, BotPlugin)):
        msg = f"{path} is not a BotPlugin"
        raise ValueError(msg)  # noqa: TRY004
    return cls
