"""Python tools for bots: the @bot_tool decorator and FunctionToolkit.

A bot's tool module is a plain Python file::

    from django_ergo.bots import bot_tool

    @bot_tool(description="Find a recipe by name")
    def find_recipe(query: str, limit: int = 5) -> list[dict]:
        ...

    @bot_tool(description="Add to the shopping list", requires_approval=True,
              takes_context=True)
    def add_to_list(ctx, item: str) -> str:
        ...   # ctx.user, ctx.session, ctx.bot

Parameters come from the signature (str, int, float, bool, list, dict),
or pass ``parameters=`` as a JSON Schema ``properties`` mapping. A module
may also define ``toolkits(ctx) -> list[Toolkit]``.

``@page_action`` marks a function a ``.jhtml`` page may call as the viewer
(``ergo.call("restock", {...})`` in the page); see ``django_ergo.bots.page_actions``::

    @page_action(requires_approval=True, approval_preview=lambda ctx, item, qty: f"Order {qty} x {item}")
    def restock(ctx, item: str, qty: int = 1) -> dict:
        ctx.table("Pantry").objects.filter(name=item).update(on_order=qty)
        ctx.table("Pantry").touch()
        return {"message": f"Ordered {qty} {item}"}

``@bot_context`` marks a function whose text goes into the model's context
on every turn, such as live data the bot should always see::

    @bot_context(title="Shopping list")
    def shopping_list(ctx, message: str) -> str:
        return render(tandoor(ctx).shopping_list())

Tools and context functions read per-user credentials with
``ctx.secret("TANDOOR_API_KEY")``: the environment variable
``TANDOOR_API_KEY__<USERNAME>`` if set, else ``TANDOOR_API_KEY``. Protected
names (``FIREWORKS_*``, ``DJANGO_ERGO["PROTECTED_ENV_PREFIXES"]``) raise
PolicyError: they belong to private inference, not tools.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import inspect
import logging
import os
import re
import sys
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import MutableMapping
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any

from django_ergo.conversation.images import ToolResult  # noqa: F401
from django_ergo.conversation.images import as_tool_result  # noqa: F401
from django_ergo.conversation.inference_policy import PolicyError
from django_ergo.conversation.tool_dispatch import ToolError  # noqa: F401
from django_ergo.conversation.toolkit import _JSON_TYPES  # noqa: F401
from django_ergo.conversation.toolkit import DEFAULT_MAX_OUTPUT_BYTES
from django_ergo.conversation.toolkit import ApprovalPreview  # noqa: F401
from django_ergo.conversation.toolkit import AutoApproveDecision  # noqa: F401
from django_ergo.conversation.toolkit import FunctionToolkit as BaseFunctionToolkit
from django_ergo.conversation.toolkit import ToolDef
from django_ergo.conversation.toolkit import Toolkit  # noqa: F401
from django_ergo.conversation.toolkit import approval_decision
from django_ergo.conversation.toolkit import auto_approved
from django_ergo.conversation.toolkit import build_tool_def
from django_ergo.conversation.toolkit import check_arguments  # noqa: F401
from django_ergo.conversation.toolkit import infer_parameters
from django_ergo.conversation.toolkit import parameter_schema
from django_ergo.protected_env import is_protected_env

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable
    from pathlib import Path

    from django_ergo.bots.runtime import Bot
    from django_ergo.conversation.models import ConversationSession

logger = logging.getLogger(__name__)


_CORE_CONTEXT_KEYS = (
    "bot",
    "session",
    "user",
    "page",
    "turn",
    "run",
    "result",
    "chat",
    "request",
    "params",
    "steps",
)
_CORE_CONTEXT_KEY_SET = frozenset(_CORE_CONTEXT_KEYS)


@dataclass
class BotContext(MutableMapping[str, Any]):
    """Unified context for bot tools, page actions, and schedule workflow steps.

    Supports both attribute access (``ctx.bot``, ``ctx.user``, ``ctx.session``,
    ``ctx.table(...)``, ``ctx.result``, ``ctx.vars``, ``ctx.run``, ``ctx.page``,
    ``ctx.chat``, ``ctx.request``, ``ctx.params``, ``ctx.steps``) and mapping
    access (``ctx['bot']``, ``ctx['user']``, ``ctx.get(...)``, ``'key' in ctx``,
    ``ctx['foo'] = bar``).
    """

    bot: Bot | None = None
    session: ConversationSession | None = None
    user: Any = None
    # The page a page action was called from: a bot-folder path or a chat file's id.
    page: str | None = None
    # The metadata of the turn this context is built for (``message_author``,
    # ``message_provenance``, ``recurring_wake`` ...). Empty outside a turn.
    turn: dict = field(default_factory=dict)
    # Schedule workflow / run state (populated in schedule python/run steps).
    run: Any = None
    result: Any = None
    vars: dict[str, Any] = field(default_factory=dict)
    # Optional contextual metadata shared across tools, pages, and workflows.
    chat: str | None = None
    request: Any = None
    params: dict[str, Any] = field(default_factory=dict)
    steps: list[dict[str, Any]] = field(default_factory=list)

    def __getitem__(self, key: str) -> Any:
        if key in self.vars:
            return self.vars[key]
        if key in _CORE_CONTEXT_KEY_SET:
            return getattr(self, key)
        raise KeyError(key)

    def __setitem__(self, key: str, value: Any) -> None:
        if key in self.vars:
            self.vars[key] = value
        elif key in _CORE_CONTEXT_KEY_SET:
            setattr(self, key, value)
        else:
            self.vars[key] = value

    def __delitem__(self, key: str) -> None:
        if key in self.vars:
            del self.vars[key]
            return
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        yield from _CORE_CONTEXT_KEYS
        for key in self.vars:
            if key not in _CORE_CONTEXT_KEY_SET:
                yield key

    def __len__(self) -> int:
        return len(_CORE_CONTEXT_KEYS) + sum(
            1 for key in self.vars if key not in _CORE_CONTEXT_KEY_SET
        )

    def __contains__(self, key: object) -> bool:
        return key in _CORE_CONTEXT_KEY_SET or key in self.vars

    def copy(self) -> dict[str, Any]:
        return dict(self)

    @classmethod
    def from_mapping(
        cls, data: Mapping[str, Any], *, bot: Bot | None = None
    ) -> BotContext:
        """Build a ``BotContext`` from a plain mapping (or return it if already one)."""
        if isinstance(data, cls):
            if bot is not None and data.bot is None:
                data.bot = bot
            return data
        kwargs: dict[str, Any] = {}
        extra: dict[str, Any] = {}
        for key, value in data.items():
            if key in _CORE_CONTEXT_KEY_SET:
                kwargs[key] = value
            elif key == "vars" and isinstance(value, Mapping):
                extra.update(value)
            else:
                extra[key] = value
        if bot is not None and kwargs.get("bot") is None:
            kwargs["bot"] = bot
        kwargs["vars"] = extra
        return cls(**kwargs)

    @property
    def owner_turn(self) -> bool:
        """Whether this turn answers a message the session's owner wrote themselves.

        True only when the turn's author is the session's Django user, as
        authenticated by the channel (Ergonaut's web app sets it), and the
        message didn't come from another chat, bot, worker, schedule, Telegram,
        service handoff, or wake. Anything else, including an unknown or resumed
        turn, is False, so an ``auto_approve`` predicate can rely on it::

            auto_approve=lambda ctx, *_: ctx.owner_turn
        """
        from django_ergo.bots.policy_review import AUTHENTICATED_BY

        turn = self.turn or {}
        author = turn.get("message_author")
        user_id = getattr(self.session, "user_id", None)
        return bool(
            user_id is not None
            and "thread_message" not in turn
            and "message_provenance" not in turn
            and "telegram_actor" not in turn
            and "telegram_reply_target" not in turn
            and "service_actor" not in turn
            and "untrusted_envelope" not in turn
            and not turn.get("resumed")
            and isinstance(author, dict)
            and author.get("kind") == "django_user"
            and author.get("ref") == str(user_id)
            and author.get("authenticated_by") == AUTHENTICATED_BY
        )

    @property
    def telegram_actor(self) -> dict | None:
        """Defensive copy of the verified ``telegram_actor`` envelope, if present."""
        from django_ergo.bots.policy_review import verified_actor

        turn = self.turn or {}
        raw = turn.get("telegram_actor")
        if not isinstance(raw, dict):
            return None
        actor = verified_actor(self)
        if actor is None or actor.kind != "telegram_user":
            return None
        return copy.deepcopy(raw)

    @property
    def telegram_reply_target(self) -> dict | None:
        """Defensive copy of the immutable ``telegram_reply_target``, if present."""
        raw = (self.turn or {}).get("telegram_reply_target")
        return copy.deepcopy(raw) if isinstance(raw, dict) else None

    @property
    def actor_role(self) -> str | None:
        """Verified role for this turn (never derived from shared session.user)."""
        from django_ergo.bots.policy_review import verified_actor

        actor = verified_actor(self)
        return actor.role if actor is not None else None

    @property
    def is_restricted_actor(self) -> bool:
        """Whether deterministic non-super_admin scope isolation applies to this turn."""
        from django_ergo.bots.policy_review import is_restricted_actor

        return is_restricted_actor(self)

    @property
    def auto_approved(self) -> bool:
        """Whether this execution was automatically, rather than human, approved."""
        return auto_approved.get()

    @property
    def approval_decision(self) -> dict | None:
        """Authenticated human decision for this exact tool call, if available.

        Session ownership and automatic approval do not constitute evidence of
        a human decision. Other approval channels may not provide provenance.
        """
        return approval_decision.get()

    @property
    def tasks(self):
        """Start this bot's ``@bot_task`` functions in the background."""
        from django_ergo.bots.background import BotTasks

        return BotTasks(self.bot)

    @property
    def workers(self):
        """Start this chat's workers (see bots.workers)."""
        from django_ergo.bots.workers import WorkerStarter

        return WorkerStarter(self.bot, self.session)

    def table(self, name: str):
        """One of the bot's tables (a Django model), e.g. ``ctx.table("AdStat").objects.update_or_create(...)``.

        Saving or deleting a row refreshes pages that show the table; after a bulk write
        (``.update()``, ``bulk_create``, a queryset's ``.delete()``, raw SQL) call
        ``ctx.table("AdStat").touch()``.
        """
        if self.bot is None:
            msg = "No bot in context"
            raise LookupError(msg)
        return self.bot.table(name)

    @property
    def is_root(self) -> bool:
        return bool(self.session and self.session.parent_id is None)

    def secret(self, name: str, default: str | None = None) -> str | None:
        """An environment value, preferring the user's own ``NAME__<USERNAME>``.

        Protected names raise PolicyError. That stops tools asking for them by
        name (defense-in-depth): it is not a sandbox for code in this process.
        """
        if is_protected_env(name):
            msg = f"{name} is reserved for private inference and can't be read by tools"
            raise PolicyError(msg)
        if self.user is not None:
            username = re.sub(r"\W", "_", self.user.get_username()).upper()
            per_user = f"{name}__{username}"
            if is_protected_env(per_user):
                msg = f"{per_user} is reserved for private inference and can't be read by tools"
                raise PolicyError(msg)
            if value := os.environ.get(per_user):
                return value
        return os.environ.get(name) or default

    @property
    def timezone(self):
        """The user's ``timezone`` attribute, else the bot's, else Django's."""
        from zoneinfo import ZoneInfo
        from zoneinfo import ZoneInfoNotFoundError

        from django.conf import settings

        names = [
            getattr(self.user, "timezone", None),
            self.bot.definition.timezone if self.bot else None,
            settings.TIME_ZONE,
        ]
        for name in names:
            if name and isinstance(name, str):
                try:
                    return ZoneInfo(name)
                except (ZoneInfoNotFoundError, ValueError):
                    continue
        return ZoneInfo("UTC")

    def now(self):
        from datetime import datetime

        return datetime.now(self.timezone)


# Backward-compatible alias for existing imports (``from django_ergo.bots import ToolContext``).
ToolContext = BotContext


@dataclass
class BotTool(ToolDef):
    """Bot-scoped tool definition (thin subclass of ``conversation.toolkit.ToolDef``)."""


@dataclass
class PageAction:
    """A function a page may call as the viewer (see ``page_action``)."""

    name: str
    function: Callable
    parameters: dict
    required: list[str]
    description: str = ""
    requires_approval: bool = False
    approval_preview: Callable | None = None

    def json_schema(self) -> dict:
        return {
            "type": "object",
            "properties": self.parameters,
            "required": self.required,
        }


def _parameter_schema(hint) -> dict:
    """Infer the supported JSON shape, delegating to ``conversation.toolkit``."""
    return parameter_schema(hint)


def _infer_parameters(func: Callable, skip_first: bool) -> tuple[dict, list[str]]:
    props, req, _defs, _types = infer_parameters(
        func, skip_first=skip_first, include_defaults=False
    )
    return props, req


def bot_tool(  # noqa: PLR0913
    func: Callable | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    parameters: dict | None = None,
    required: list[str] | None = None,
    requires_approval: bool = False,
    auto_approve: Callable | None = None,
    revalidate_pending: bool = False,
    repeat_safe: bool = False,
    approval_preview: Callable | None = None,
    takes_context: bool = False,
    seed: bool = False,
    max_output_bytes: int | None = DEFAULT_MAX_OUTPUT_BYTES,
    aliases: dict[str, str] | None = None,
):
    """Mark a function as a bot tool. Usable bare (@bot_tool) or with options.

    Thin wrapper over ``django_ergo.conversation.toolkit.build_tool_def``.

    ``seed=True`` (for a tool without required parameters) runs it before the
    chat's first model call while its skill is loaded, and writes the result
    into the history as if the model had called it (every turn in window
    chats).

    ``auto_approve(ctx, tool_name, arguments, tool_id)`` may synchronously
    approve an exact call requiring approval. Anything other than True, or an
    error, leaves the usual human approval in place.

    ``repeat_safe=True`` opts a read-only tool into repeated identical calls
    in a delegated turn. Approval-gated tools can never opt out of replay guards.

    ``max_output_bytes`` caps the UTF-8 serialized output (default 32 KB; pass
    ``None`` to opt out or a positive integer to override).

    ``aliases`` maps alternative incoming parameter names to canonical
    parameter names without adding duplicate fields to the exported JSON schema.
    """

    def decorate(fn: Callable) -> Callable:
        tool_def = build_tool_def(
            fn,
            name=name,
            description=description,
            parameters=parameters,
            required=required,
            requires_approval=requires_approval,
            auto_approve=auto_approve,
            revalidate_pending=revalidate_pending,
            repeat_safe=repeat_safe,
            approval_preview=approval_preview,
            takes_context=takes_context,
            seed=seed,
            include_defaults=False,
            max_output_bytes=max_output_bytes,
            aliases=aliases,
            tool_cls=BotTool,
        )
        fn.__bot_tool__ = tool_def
        fn.__ergo_tool__ = tool_def
        return fn

    return decorate(func) if func is not None else decorate


def page_action(  # noqa: PLR0913
    func: Callable | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    parameters: dict | None = None,
    required: list[str] | None = None,
    requires_approval: bool = False,
    approval_preview: Callable | None = None,
):
    """Mark ``fn(ctx, ...)`` as an action pages of this bot may call as the viewer.

    The first parameter is always the ``ToolContext`` (``ctx.user`` is the
    viewer, ``ctx.session`` the chat the page was opened from, ``ctx.page`` the
    page). The rest are inferred like ``bot_tool``'s. The return value must be
    JSON-serializable; ``message`` (a toast), ``reload`` (re-render now) and
    ``open`` (a URL for the viewer to open) are acted on, the rest goes to the
    page. ``requires_approval`` makes the viewer confirm first, showing
    ``approval_preview(ctx, **args)``. Plain tools are never callable from pages.
    """

    def decorate(fn: Callable) -> Callable:
        if parameters is not None:
            props = parameters
            req = list(parameters.keys()) if required is None else list(required)
        else:
            props, req = _infer_parameters(fn, skip_first=True)
        fn.__page_action__ = PageAction(
            name=name or fn.__name__,
            function=fn,
            parameters=props,
            required=req,
            description=description or (inspect.getdoc(fn) or fn.__name__),
            requires_approval=requires_approval,
            approval_preview=approval_preview,
        )
        return fn

    return decorate(func) if func is not None else decorate


def bot_task(
    func: Callable | None = None,
    *,
    name: str | None = None,
    requires_approval: bool = False,
):
    """Mark a function as a background task of the bot whose tool file defines it.

    Tools start it with ``ctx.tasks`` (see ``django_ergo.bots.background``) or
    as a worker (``ctx.workers``). The ``workers`` skill's ``ergo_worker_start``
    can start it directly, unless ``requires_approval``: then only the bot's own
    tools can, so a tool that asks first (``@bot_tool(requires_approval=True)``)
    can't be sidestepped.
    """

    def decorate(fn: Callable) -> Callable:
        fn.__bot_task__ = name or fn.__name__
        fn.__bot_task_requires_approval__ = requires_approval
        return fn

    return decorate(func) if func is not None else decorate


@dataclass
class BotContextSource:
    title: str
    function: Callable
    weight: float = 1.0

    def render(self, ctx: BotContext, message: str) -> str:
        """The function's text; a failure is logged and gives no text."""
        try:
            return self.function(ctx, message) or ""
        except Exception:
            logger.exception("Bot context %r failed", self.title)
            return ""


def bot_context(
    func: Callable | None = None, *, title: str | None = None, weight: float = 1.0
):
    """Mark ``fn(ctx, message) -> str`` as context for every turn."""

    def decorate(fn: Callable) -> Callable:
        heading = title or fn.__name__.replace("_", " ").capitalize()
        fn.__bot_context__ = BotContextSource(heading, fn, weight)
        return fn

    return decorate(func) if func is not None else decorate


class FunctionToolkit(BaseFunctionToolkit):
    """A Toolkit made of @bot_tool functions, bound to a ToolContext."""

    def __init__(
        self,
        tools: Iterable[ToolDef | Callable],
        context: ToolContext | None = None,
        *,
        seed: list[str] | None = None,
    ):
        super().__init__(tools, context=context or ToolContext(), seed=seed)

    @classmethod
    def from_functions(
        cls, functions: Iterable[Callable], context: ToolContext | None = None
    ) -> FunctionToolkit:
        tools = []
        for fn in functions:
            tool = getattr(fn, "__bot_tool__", None) or getattr(
                fn, "__ergo_tool__", None
            )
            if tool is None:
                bot_tool(fn)
                tool = fn.__bot_tool__
            tools.append(tool)
        return cls(tools, context)


@dataclass
class ToolModule:
    path: Path
    tools: list[BotTool]
    toolkit_factory: Callable | None = None
    contexts: list[BotContextSource] = field(default_factory=list)
    tasks: dict[str, Callable] = field(default_factory=dict)
    page_actions: dict[str, PageAction] = field(default_factory=dict)
    module: Any = None  # the imported module (its docstring describes the skill)


def load_tool_module(path: Path, bot_name: str) -> ToolModule:
    """Import one tool file and collect its @bot_tool functions."""
    digest = hashlib.sha1(str(path).encode(), usedforsecurity=False).hexdigest()[:8]
    module_name = f"ergo_bot_tools.{bot_name}.{path.stem}_{digest}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        msg = f"Cannot load tool module {path}"
        raise ImportError(msg)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    tools = [
        value.__bot_tool__
        for value in vars(module).values()
        if callable(value) and hasattr(value, "__bot_tool__")
    ]
    contexts = [
        value.__bot_context__
        for value in vars(module).values()
        if callable(value) and hasattr(value, "__bot_context__")
    ]
    tasks = {
        value.__bot_task__: value
        for value in vars(module).values()
        if callable(value) and hasattr(value, "__bot_task__")
    }
    page_actions = {}
    for value in vars(module).values():
        if callable(value) and hasattr(value, "__page_action__"):
            action = value.__page_action__
            if page_actions.get(action.name, action) is not action:
                msg = f"{path.name}: two page actions named {action.name!r}"
                raise ValueError(msg)
            page_actions[action.name] = action
    factory = getattr(module, "toolkits", None)
    return ToolModule(
        path=path,
        tools=tools,
        toolkit_factory=factory,
        contexts=contexts,
        tasks=tasks,
        page_actions=page_actions,
        module=module,
    )
