"""Toolkit protocol — base class for all scoped tool bundles."""

from __future__ import annotations

import enum
import functools
import hashlib
import inspect
import json
import sys
from abc import ABC
from abc import abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING

auto_approved = ContextVar("tool_auto_approved", default=False)
authenticated_approval_batch = ContextVar("authenticated_approval_batch", default=None)
approval_decision = ContextVar("tool_approval_decision", default=None)


def approval_pending_digest(pending: list[dict]) -> str:
    """Bind an authenticated answer to the exact displayed pending batch."""
    encoded = json.dumps(
        pending, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _code_fingerprint(code) -> dict:
    """Deterministic, memory-address-free fingerprint of a Python code object."""
    consts = []
    for const in code.co_consts:
        if hasattr(const, "co_code"):
            consts.append({"code": _code_fingerprint(const)})
        elif isinstance(const, str | int | float | bool | type(None)):
            consts.append(const)
        elif isinstance(const, bytes):
            consts.append({"bytes": const.hex()})
        elif isinstance(const, tuple | frozenset):
            consts.append(
                [
                    {"code": _code_fingerprint(item)}
                    if hasattr(item, "co_code")
                    else repr(item)
                    for item in const
                ]
            )
        else:
            consts.append(type(const).__qualname__)
    return {
        "name": code.co_name,
        "code": code.co_code.hex(),
        "names": list(code.co_names),
        "varnames": list(code.co_varnames),
        "freevars": list(code.co_freevars),
        "cellvars": list(code.co_cellvars),
        "consts": consts,
    }


def _module_source_sha256(module_name: str, target=None) -> str:
    """SHA-256 of the Python source file backing ``module_name`` / ``target``."""
    path_str = ""
    if module_name:
        mod = sys.modules.get(module_name)
        path_str = getattr(mod, "__file__", "") or ""
    if not path_str and target is not None:
        try:
            path_str = inspect.getsourcefile(target) or ""
        except (TypeError, OSError):
            path_str = ""
    if not path_str:
        return ""
    path = Path(path_str)
    if path.suffix in {".pyc", ".pyo"}:
        py = path.with_suffix(".py")
        if py.is_file():
            path = py
    try:
        if path.is_file():
            return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""
    return ""


_FINGERPRINT_MAX_DEPTH = 8


def _value_fingerprint(  # noqa: C901, PLR0911, PLR0912
    value, *, _seen: set[int] | None = None, _depth: int = 0
):
    """Deterministic, memory-address-free fingerprint of defaults/closure values."""
    if value is None or isinstance(value, bool | int | float | str):
        return ["prim", type(value).__name__, value]
    if isinstance(value, bytes | bytearray):
        return ["bytes", bytes(value).hex()]
    if isinstance(value, Path):
        return ["path", str(value)]
    if isinstance(value, enum.Enum):
        return [
            "enum",
            f"{type(value).__module__}.{type(value).__qualname__}",
            value.name,
            _value_fingerprint(value.value, _seen=_seen, _depth=_depth + 1),
        ]
    if _depth >= _FINGERPRINT_MAX_DEPTH:
        return ["depth_limit", f"{type(value).__module__}.{type(value).__qualname__}"]
    seen = set() if _seen is None else _seen
    obj_id = id(value)
    if obj_id in seen:
        return ["cycle", f"{type(value).__module__}.{type(value).__qualname__}"]
    next_seen = seen | {obj_id}
    if isinstance(value, tuple | list):
        return [
            type(value).__name__,
            [_value_fingerprint(v, _seen=next_seen, _depth=_depth + 1) for v in value],
        ]
    if isinstance(value, set | frozenset):
        items = [
            _value_fingerprint(v, _seen=next_seen, _depth=_depth + 1) for v in value
        ]
        items.sort(key=lambda item: json.dumps(item, sort_keys=True))
        return [type(value).__name__, items]
    if isinstance(value, dict):
        pairs = [
            [
                _value_fingerprint(k, _seen=next_seen, _depth=_depth + 1),
                _value_fingerprint(v, _seen=next_seen, _depth=_depth + 1),
            ]
            for k, v in value.items()
        ]
        pairs.sort(key=lambda pair: json.dumps(pair[0], sort_keys=True))
        return ["dict", pairs]
    if hasattr(value, "co_code"):
        return ["code", _code_fingerprint(value)]
    if callable(value):
        return [
            "callable",
            callable_fingerprint(value, _seen=next_seen, _depth=_depth + 1),
        ]
    if is_dataclass(value) and not isinstance(value, type):
        return [
            "dataclass",
            f"{type(value).__module__}.{type(value).__qualname__}",
            {
                field_name: _value_fingerprint(
                    getattr(value, field_name), _seen=next_seen, _depth=_depth + 1
                )
                for field_name in value.__dataclass_fields__
            },
        ]
    summary: dict = {
        "type": f"{type(value).__module__}.{type(value).__qualname__}",
    }
    if isinstance(getattr(value, "name", None), str):
        summary["name"] = value.name
    if isinstance(getattr(value, "config", None), dict):
        summary["config"] = _value_fingerprint(
            value.config, _seen=next_seen, _depth=_depth + 1
        )
    return ["object", summary]


def _closure_fingerprint(fn, *, _seen: set[int], _depth: int) -> list:
    closure = getattr(fn, "__closure__", None)
    code = getattr(fn, "__code__", None)
    if not closure:
        return []
    freevars = list(getattr(code, "co_freevars", ()) or ())
    items = []
    for idx, cell in enumerate(closure):
        name = freevars[idx] if idx < len(freevars) else f"cell_{idx}"
        try:
            contents = cell.cell_contents
        except ValueError:
            items.append([name, ["empty_cell"]])
        else:
            items.append(
                [name, _value_fingerprint(contents, _seen=_seen, _depth=_depth + 1)]
            )
    return items


def callable_fingerprint(  # noqa: C901, PLR0912
    fn, *, _seen: set[int] | None = None, _depth: int = 0
) -> dict:
    """Deterministic implementation fingerprint for a callable across reloads."""
    if fn is None:
        return {}
    if _depth >= _FINGERPRINT_MAX_DEPTH:
        return {"type": f"{type(fn).__module__}.{type(fn).__qualname__}"}
    seen = set() if _seen is None else _seen
    obj_id = id(fn)
    if obj_id in seen:
        return {"cycle": f"{type(fn).__module__}.{type(fn).__qualname__}"}
    next_seen = seen | {obj_id}
    if isinstance(fn, functools.partial):
        return {
            "partial": True,
            "func": callable_fingerprint(fn.func, _seen=next_seen, _depth=_depth + 1),
            "args": _value_fingerprint(fn.args, _seen=next_seen, _depth=_depth + 1),
            "keywords": _value_fingerprint(
                fn.keywords or {}, _seen=next_seen, _depth=_depth + 1
            ),
        }
    target = inspect.unwrap(fn)
    code = getattr(target, "__code__", None)
    module_name = getattr(target, "__module__", "")
    data: dict = {
        "module": module_name,
        "qualname": getattr(target, "__qualname__", type(target).__qualname__),
    }
    if source_sha := _module_source_sha256(module_name, target):
        data["module_source_sha256"] = source_sha
    if code is not None:
        data["code"] = _code_fingerprint(code)
    defaults = getattr(target, "__defaults__", None)
    if defaults is not None:
        data["defaults"] = _value_fingerprint(
            defaults, _seen=next_seen, _depth=_depth + 1
        )
    kwdefaults = getattr(target, "__kwdefaults__", None)
    if kwdefaults is not None:
        data["kwdefaults"] = _value_fingerprint(
            kwdefaults, _seen=next_seen, _depth=_depth + 1
        )
    closure = _closure_fingerprint(target, _seen=next_seen, _depth=_depth + 1)
    if closure:
        data["closure"] = closure
    if fn is not target:
        wrapper_defaults = getattr(fn, "__defaults__", None)
        wrapper_kwdefaults = getattr(fn, "__kwdefaults__", None)
        wrapper_closure = _closure_fingerprint(fn, _seen=next_seen, _depth=_depth + 1)
        if wrapper_defaults is not None:
            data["wrapper_defaults"] = _value_fingerprint(
                wrapper_defaults, _seen=next_seen, _depth=_depth + 1
            )
        if wrapper_kwdefaults is not None:
            data["wrapper_kwdefaults"] = _value_fingerprint(
                wrapper_kwdefaults, _seen=next_seen, _depth=_depth + 1
            )
        if wrapper_closure:
            data["wrapper_closure"] = wrapper_closure
    if inspect.ismethod(fn):
        data["self"] = _value_fingerprint(
            fn.__self__, _seen=next_seen, _depth=_depth + 1
        )
    return data


def tool_revision_for(toolkits: list[Toolkit], tool_name: str) -> str:
    """Cryptographic revision digest binding an approval to the exact tool."""
    from django_ergo.conversation.tool_dispatch import find_toolkit

    toolkit = find_toolkit(toolkits, tool_name)
    if toolkit is None:
        return ""
    rev = getattr(toolkit, "tool_revision", None)
    if callable(rev):
        return str(rev(tool_name) or "")
    return ""


@dataclass(frozen=True)
class ApprovalPreview:
    """Bounded, safe information shown before an approval decision."""

    text: str
    is_error: bool = False


@dataclass(frozen=True)
class AutoApproveDecision:
    """Structured outcome from ``Toolkit.auto_approve``.

    Plain ``bool`` remains valid (``True`` = allow, ``False`` = escalate).
    ``decision == "deny"`` refuses the tool call cleanly as a tool error
    without pausing for human approval.
    """

    decision: str  # "allow" | "deny" | "escalate"
    reason: str = ""

    def __post_init__(self) -> None:
        if self.decision not in ("allow", "deny", "escalate"):
            msg = f"Invalid auto-approve decision: {self.decision!r}"
            raise ValueError(msg)


if TYPE_CHECKING:
    from django_ergo.conversation.adapters import ToolAdapter
    from django_ergo.conversation.structured import PreSeedCall


class Toolkit(ABC):
    """Abstract base for scoped tool bundles.

    A toolkit is a set of tools bound to specific data (e.g., knowledgebases,
    conversation sessions) with a defined capability scope. Toolkits plug into
    the conversation runner via the extra_tools parameter.
    """

    @abstractmethod
    def has_tool(self, tool_name: str) -> bool:
        """Check if this toolkit handles a given tool name."""

    @abstractmethod
    def execute_tool(self, tool_name: str, arguments: dict) -> str:
        """Execute a toolkit tool and return the result string."""

    @abstractmethod
    def get_tools_schema(self, adapter: ToolAdapter) -> list[dict]:
        """Return tool schemas in engine-native format."""

    @abstractmethod
    def render_overview(self) -> str:
        """Render initial context for the agent (e.g., TOC, summaries)."""

    def requires_approval(self, tool_name: str) -> bool:
        """Whether a person must approve this call before it runs.

        A bot turn (a structured call) pauses for the decision. The plain
        runner yields PendingApproval instead of running it and stops.
        """
        return False

    def repeat_safe(self, tool_name: str) -> bool:
        """Whether identical calls can run again without repeating side effects."""
        return False

    def supports_pending_revalidation(self, tool_name: str) -> bool:
        """Opt in only when execution revalidates mutable authority under its own locks."""
        return False

    def tool_revision(self, tool_name: str) -> str:
        """Deterministic digest of this tool's implementation and configuration."""
        if not self.has_tool(tool_name):
            return ""
        from django_ergo.conversation.adapters import OpenAIToolAdapter

        schema = None
        for entry in self.get_tools_schema(OpenAIToolAdapter()) or []:
            fn = entry.get("function") if isinstance(entry, dict) else None
            name = fn.get("name") if isinstance(fn, dict) else entry.get("name")
            if name == tool_name:
                schema = entry
                break
        plugin = getattr(self, "plugin", None)
        payload = {
            "toolkit": f"{type(self).__module__}.{type(self).__qualname__}",
            "tool_name": tool_name,
            "requires_approval": bool(self.requires_approval(tool_name)),
            "repeat_safe": bool(self.repeat_safe(tool_name)),
            "supports_pending_revalidation": bool(
                self.supports_pending_revalidation(tool_name)
            ),
            "schema": schema,
            "execute": callable_fingerprint(type(self).execute_tool),
            "auto_approve": callable_fingerprint(type(self).auto_approve),
            "approval_preview": callable_fingerprint(type(self).approval_preview),
            "requires_approval_fn": callable_fingerprint(type(self).requires_approval),
            "plugin": _value_fingerprint(plugin) if plugin is not None else None,
            "config": _value_fingerprint(getattr(self, "config", None)),
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=str
        )
        return hashlib.sha256(encoded.encode()).hexdigest()

    async def auto_approve(
        self, tool_name: str, arguments: dict, tool_id: str
    ) -> bool | AutoApproveDecision:
        """Whether a call that requires approval may run without asking.

        Called once per call, with a copy of its exact arguments, before the
        call would pause for a person. True (or ``AutoApproveDecision("allow")``)
        only after reviewing that exact call; ``AutoApproveDecision("deny", ...)``
        refuses cleanly as a tool error; any doubt or error must give False or
        ``escalate``, and the call then waits for a person as usual. Never cache
        a decision across calls.
        """
        return False

    def approval_preview(
        self, tool_name: str, arguments: dict
    ) -> ApprovalPreview | None:
        """Return information to show before approving a tool call, if any."""
        return None

    def pre_seeds(self) -> list[PreSeedCall]:
        """Tool calls to run and write into the chat before the first model call.

        The model sees each result as if it had made the call itself, so it
        starts a session already knowing, say, which bots or skills exist.
        """
        return []

    def get_bound_knowledgebases(self) -> list[tuple]:
        """Return [(knowledgebase, mode), ...] for usage tracking.

        Override in KB toolkits. Default returns empty list.
        """
        return []
