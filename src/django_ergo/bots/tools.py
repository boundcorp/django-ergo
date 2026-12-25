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
import difflib
import hashlib
import importlib.util
import inspect
import json
import logging
import os
import re
import sys
import types
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any
from typing import Union
from typing import get_args
from typing import get_origin
from typing import get_type_hints

from asgiref.sync import sync_to_async

from django_ergo.conversation.adapters import OpenAIToolAdapter
from django_ergo.conversation.images import ToolResult
from django_ergo.conversation.images import as_tool_result
from django_ergo.conversation.inference_policy import PolicyError
from django_ergo.conversation.tool_dispatch import ToolError
from django_ergo.conversation.toolkit import ApprovalPreview
from django_ergo.conversation.toolkit import AutoApproveDecision
from django_ergo.conversation.toolkit import Toolkit
from django_ergo.conversation.toolkit import approval_decision
from django_ergo.conversation.toolkit import auto_approved
from django_ergo.protected_env import is_protected_env

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from django_ergo.bots.runtime import Bot
    from django_ergo.conversation.adapters import ToolAdapter
    from django_ergo.conversation.models import ConversationSession

logger = logging.getLogger(__name__)

_JSON_TYPES = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}


@dataclass
class ToolContext:
    """What a tool knows about the call: which bot, session and user."""

    bot: Bot | None = None
    session: ConversationSession | None = None
    user: Any = None
    # The page a page action was called from: a bot-folder path or a chat file's id.
    page: str | None = None
    # The metadata of the turn this context is built for (``message_author``,
    # ``message_provenance``, ``recurring_wake`` ...). Empty outside a turn.
    turn: dict = field(default_factory=dict)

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


@dataclass
class BotTool:
    name: str
    description: str
    function: Callable
    parameters: dict
    required: list[str]
    requires_approval: bool = False
    approval_preview: Callable | None = None
    takes_context: bool = False
    seed: bool = False  # run before the chat's first model call (see FunctionToolkit)
    auto_approve: Callable | None = None
    revalidate_pending: bool = False
    repeat_safe: bool = False

    def json_schema(self) -> dict:
        return {
            "type": "object",
            "properties": self.parameters,
            "required": self.required,
        }


def check_arguments(tool: BotTool, arguments: dict) -> None:
    """Refuse a call that can't bind, before the function runs.

    Missing required arguments always fail. Unknown names fail only when the
    function takes no ``**kwargs`` and the name isn't declared either, so a
    tool that accepts extras keeps working. Types are not checked.
    """
    if not isinstance(arguments, dict):
        msg = "arguments must be an object"
        raise ToolError(
            msg,
            tool=tool.name,
            category="invalid_arguments",
            retryable=True,
            state_changed="no",
        )
    defaulted = _defaulted_names(tool)
    missing = [
        name
        for name in tool.required
        if name not in arguments and name not in defaulted
    ]
    problems = []
    fields: dict[str, Any] = {}
    if missing:
        problems.append(f"missing required argument(s): {', '.join(missing)}")
        fields["missing"] = missing
    unknown = _unknown_arguments(tool, arguments)
    if unknown:
        known = _accepted_names(tool)
        notes = []
        for name in unknown:
            close = difflib.get_close_matches(name, known, n=1)
            notes.append(f"{name} (did you mean {close[0]}?)" if close else name)
        problems.append(f"unknown argument(s): {', '.join(notes)}")
        fields["unknown"] = unknown
    if problems:
        if known_names := sorted(tool.parameters):
            problems.append(f"{tool.name} takes: {', '.join(known_names)}")
        raise ToolError(
            "; ".join(problems),
            tool=tool.name,
            category="invalid_arguments",
            retryable=True,
            state_changed="no",
            **fields,
        )


def _defaulted_names(tool: BotTool) -> set[str]:
    """Parameters the function fills in itself, even if the schema lists them.

    A schema's ``required`` can be wider than the signature (an explicit
    ``parameters=`` with no ``required=`` lists every parameter), and calls
    that omit those have always worked, so they stay valid.
    """
    try:
        params = inspect.signature(tool.function).parameters.values()
    except (TypeError, ValueError):
        return set()
    return {p.name for p in params if p.default is not p.empty}


def _accepted_names(tool: BotTool) -> list[str]:
    names = set(tool.parameters)
    try:
        params = list(inspect.signature(tool.function).parameters.values())
    except (TypeError, ValueError):
        return sorted(names)
    if tool.takes_context and params:
        params = params[1:]
    names.update(
        p.name for p in params if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
    )
    return sorted(names)


def _unknown_arguments(tool: BotTool, arguments: dict) -> list[str]:
    try:
        params = inspect.signature(tool.function).parameters.values()
    except (TypeError, ValueError):
        return []  # can't inspect it: leave it to the function
    if any(p.kind is p.VAR_KEYWORD for p in params):
        return []
    accepted = set(_accepted_names(tool))
    return sorted(name for name in arguments if name not in accepted)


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
    """Infer the supported JSON shape, including optional typed lists."""
    origin = get_origin(hint)
    if origin in (Union, types.UnionType):
        choices = [item for item in get_args(hint) if item is not type(None)]
        if len(choices) == 1:
            return _parameter_schema(choices[0])
    schema = {"type": _JSON_TYPES.get(origin or hint, "string")}
    if schema["type"] == "array":
        args = get_args(hint)
        schema["items"] = _parameter_schema(args[0]) if args else {}
    return schema


def _infer_parameters(func: Callable, skip_first: bool) -> tuple[dict, list[str]]:
    signature = inspect.signature(func)
    try:
        hints = get_type_hints(func)
    except Exception:  # noqa: BLE001 — unresolvable annotations: fall back to strings
        hints = {}
    properties: dict[str, dict] = {}
    required: list[str] = []
    params = list(signature.parameters.values())
    if skip_first and params:
        params = params[1:]
    for param in params:
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        hint = hints.get(param.name, str)
        properties[param.name] = _parameter_schema(hint)
        if param.default is inspect.Parameter.empty:
            required.append(param.name)
    return properties, required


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
):
    """Mark a function as a bot tool. Usable bare (@bot_tool) or with options.

    ``seed=True`` (for a tool without required parameters) runs it before the
    chat's first model call while its skill is loaded, and writes the result
    into the history as if the model had called it (every turn in window
    chats).

    ``auto_approve(ctx, tool_name, arguments, tool_id)`` may synchronously
    approve an exact call requiring approval. Anything other than True, or an
    error, leaves the usual human approval in place.

    ``repeat_safe=True`` opts a read-only tool into repeated identical calls
    in a delegated turn. Approval-gated tools can never opt out of replay guards.
    """

    def decorate(fn: Callable) -> Callable:
        if parameters is not None:
            props = parameters
            req = list(parameters.keys()) if required is None else list(required)
        else:
            props, req = _infer_parameters(fn, skip_first=takes_context)
        fn_name = getattr(fn, "__name__", type(fn).__name__)
        if seed and req:
            msg = f"{fn_name}: a seeded tool can't have required parameters"
            raise ValueError(msg)
        fn.__bot_tool__ = BotTool(
            name=name or fn_name,
            description=description or (inspect.getdoc(fn) or fn_name),
            function=fn,
            parameters=props,
            required=req,
            requires_approval=requires_approval,
            auto_approve=auto_approve,
            revalidate_pending=revalidate_pending,
            repeat_safe=repeat_safe,
            approval_preview=approval_preview,
            takes_context=takes_context,
            seed=seed,
        )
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
class BotContext:
    title: str
    function: Callable
    weight: float = 1.0

    def render(self, ctx: ToolContext, message: str) -> str:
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
        fn.__bot_context__ = BotContext(heading, fn, weight)
        return fn

    return decorate(func) if func is not None else decorate


class FunctionToolkit(Toolkit):
    """A Toolkit made of @bot_tool functions, bound to a ToolContext."""

    def __init__(
        self,
        tools: list[BotTool],
        context: ToolContext | None = None,
        *,
        seed: list[str] | None = None,
    ):
        self.tools = {tool.name: tool for tool in tools}
        if len(self.tools) != len(tools):
            msg = "Duplicate bot tool names"
            raise ValueError(msg)
        self.context = context or ToolContext()
        # Tools (taking no arguments) whose results start every session.
        if seed is None:
            seed = [tool.name for tool in tools if tool.seed]
        self.seed = [name for name in seed if name in self.tools]

    def pre_seeds(self):
        from django_ergo.conversation.structured import PreSeedCall

        return [
            PreSeedCall(
                name,
                {},
                lambda arguments, name=name: self.execute_tool(name, arguments),
            )
            for name in self.seed
        ]

    @classmethod
    def from_functions(
        cls, functions: list[Callable], context: ToolContext | None = None
    ) -> FunctionToolkit:
        tools = []
        for fn in functions:
            tool = getattr(fn, "__bot_tool__", None)
            if tool is None:
                bot_tool(fn)
                tool = fn.__bot_tool__
            tools.append(tool)
        return cls(tools, context)

    def has_tool(self, tool_name: str) -> bool:
        return tool_name in self.tools

    def requires_approval(self, tool_name: str) -> bool:
        return self.tools[tool_name].requires_approval

    def repeat_safe(self, tool_name: str) -> bool:
        tool = self.tools.get(tool_name)
        return bool(tool and tool.repeat_safe is True and not tool.requires_approval)

    def supports_pending_revalidation(self, tool_name: str) -> bool:
        tool = self.tools.get(tool_name)
        return bool(
            tool
            and tool.requires_approval
            and tool.auto_approve
            and tool.revalidate_pending
        )

    def tool_revision(self, tool_name: str) -> str:
        from django_ergo.conversation.toolkit import _module_source_sha256
        from django_ergo.conversation.toolkit import callable_fingerprint

        tool = self.tools.get(tool_name)
        if tool is None:
            return ""
        plugin = getattr(self, "plugin", None)
        plugin_payload = None
        if plugin is not None:
            plugin_cls = type(plugin)
            plugin_methods = {}
            plugin_sources = []
            for cls in plugin_cls.__mro__:
                if cls is object:
                    continue
                if src := _module_source_sha256(cls.__module__, cls):
                    plugin_sources.append([f"{cls.__module__}.{cls.__qualname__}", src])
                if cls.__module__ == "django_ergo.bots.plugins":
                    continue
                for attr_name, attr_val in sorted(vars(cls).items()):
                    if attr_name.startswith("__"):
                        continue
                    if callable(attr_val) and attr_name not in plugin_methods:
                        plugin_methods[attr_name] = callable_fingerprint(attr_val)
            plugin_payload = {
                "name": getattr(plugin, "name", ""),
                "type": f"{plugin_cls.__module__}.{plugin_cls.__qualname__}",
                "config": getattr(plugin, "config", None),
                "sources": plugin_sources,
                "methods": plugin_methods,
            }
        payload = {
            "toolkit": f"{type(self).__module__}.{type(self).__qualname__}",
            "tool_name": tool.name,
            "description": tool.description,
            "schema": tool.json_schema(),
            "requires_approval": bool(tool.requires_approval),
            "repeat_safe": bool(tool.repeat_safe),
            "revalidate_pending": bool(tool.revalidate_pending),
            "takes_context": bool(tool.takes_context),
            "fn": callable_fingerprint(tool.function),
            "auto_approve": callable_fingerprint(tool.auto_approve),
            "approval_preview": callable_fingerprint(tool.approval_preview),
            "plugin": plugin_payload,
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=str
        )
        return hashlib.sha256(encoded.encode()).hexdigest()

    async def auto_approve(
        self, tool_name: str, arguments: dict, tool_id: str
    ) -> bool | AutoApproveDecision:
        tool = self.tools.get(tool_name)
        if tool is None or not tool.requires_approval or tool.auto_approve is None:
            return False
        try:
            reviewed = copy.deepcopy(arguments)
            if inspect.iscoroutinefunction(tool.auto_approve):
                verdict = await tool.auto_approve(
                    self.context, tool_name, reviewed, tool_id
                )
            else:
                verdict = await sync_to_async(tool.auto_approve, thread_sensitive=True)(
                    self.context, tool_name, reviewed, tool_id
                )
                if inspect.isawaitable(verdict):
                    verdict = await verdict
            if reviewed != arguments:
                return False
            if isinstance(verdict, AutoApproveDecision):
                return verdict
            return verdict is True
        except Exception:  # noqa: BLE001 — review failures require human approval
            logger.warning("Automatic bot tool review failed")
            return False

    def approval_preview(
        self, tool_name: str, arguments: dict
    ) -> ApprovalPreview | None:
        tool = self.tools[tool_name]
        if tool.approval_preview is None:
            return None
        args = [self.context] if tool.takes_context else []
        preview = tool.approval_preview(*args, **(arguments or {}))
        return (
            preview
            if isinstance(preview, ApprovalPreview)
            else ApprovalPreview(str(preview))
        )

    def get_tools_schema(self, adapter: ToolAdapter) -> list[dict]:
        schemas = []
        for tool in self.tools.values():
            if isinstance(adapter, OpenAIToolAdapter):
                schemas.append(
                    {
                        "type": "function",
                        "function": {
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": tool.json_schema(),
                        },
                    }
                )
            else:
                schemas.append(
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": tool.json_schema(),
                    }
                )
        return schemas

    def execute_tool(self, tool_name: str, arguments: dict) -> str | ToolResult:
        tool = self.tools.get(tool_name)
        if tool is None:
            msg = f"Unknown tool: {tool_name}"
            raise ValueError(msg)
        arguments = arguments or {}
        check_arguments(tool, arguments)
        args = [self.context] if tool.takes_context else []
        result = as_tool_result(tool.function(*args, **arguments))
        if isinstance(result, str | ToolResult):
            return result
        return json.dumps(result, default=str)

    def render_overview(self) -> str:
        return ""


@dataclass
class ToolModule:
    path: Path
    tools: list[BotTool]
    toolkit_factory: Callable | None = None
    contexts: list[BotContext] = field(default_factory=list)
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
