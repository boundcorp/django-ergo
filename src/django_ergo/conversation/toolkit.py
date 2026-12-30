"""Toolkit protocol — base class for all scoped tool bundles."""

from __future__ import annotations

import collections.abc
import contextlib
import copy
import datetime
import decimal
import difflib
import enum
import functools
import hashlib
import inspect
import json
import logging
import re
import secrets
import sys
import types
import uuid
from abc import ABC
from abc import abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field
from dataclasses import is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Annotated
from typing import Any
from typing import Literal
from typing import Union
from typing import get_args
from typing import get_origin
from typing import get_type_hints

from asgiref.sync import async_to_sync
from asgiref.sync import sync_to_async

logger = logging.getLogger(__name__)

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


def _mro_source_digests(cls: type) -> list[list[str]]:
    sources = []
    for base in cls.__mro__:
        if base is object:
            continue
        if src := _module_source_sha256(base.__module__, base):
            sources.append([f"{base.__module__}.{base.__qualname__}", src])
    return sources


def _is_framework_handle(value) -> bool:
    cls = type(value)
    mod = getattr(cls, "__module__", "")
    if mod.startswith("django.db.models") or hasattr(value, "_meta"):
        return True
    return mod in {
        "django_ergo.bots.runtime",
        "django_ergo.bots.tools",
        "django_ergo.bots.registry",
        "django_ergo.bots.plugins",
    } or cls.__name__ in {"Bot", "BotContext", "ToolContext", "BotRegistry"}


def _object_state_fingerprint(  # noqa: C901, PLR0912
    value, *, _seen: set[int], _depth: int
):
    """Fingerprint an object instance's deterministic state or fail closed."""
    cls = type(value)
    type_name = f"{cls.__module__}.{cls.__qualname__}"
    if _is_framework_handle(value):
        summary: dict = {"type": type_name}
        if isinstance(getattr(value, "name", None), str):
            summary["name"] = value.name
        if isinstance(getattr(value, "config", None), dict):
            summary["config"] = _value_fingerprint(
                value.config, _seen=_seen, _depth=_depth + 1
            )
        if getattr(value, "pk", None) is not None and hasattr(value, "_meta"):
            summary["pk"] = str(value.pk)
        return ["framework_object", summary]
    # BotPlugin subclasses expose deterministic config + name + MRO sources.
    if isinstance(getattr(value, "config", None), dict) and isinstance(
        getattr(value, "name", None), str
    ):
        return [
            "configured_object",
            {
                "type": type_name,
                "name": value.name,
                "config": _value_fingerprint(
                    value.config, _seen=_seen, _depth=_depth + 1
                ),
                "sources": _mro_source_digests(cls),
            },
        ]
    state: dict = {}
    has_inspectable_storage = False
    if hasattr(value, "__dict__") and isinstance(value.__dict__, dict):
        has_inspectable_storage = True
        for k, v in sorted(value.__dict__.items()):
            state[str(k)] = _value_fingerprint(v, _seen=_seen, _depth=_depth + 1)
    for base in cls.__mro__:
        slots = getattr(base, "__slots__", ())
        if isinstance(slots, str):
            slots = (slots,)
        for slot in slots or ():
            if slot in {"__dict__", "__weakref__"}:
                continue
            has_inspectable_storage = True
            if hasattr(value, slot):
                state[str(slot)] = _value_fingerprint(
                    getattr(value, slot), _seen=_seen, _depth=_depth + 1
                )
            else:
                state[str(slot)] = ["unset_slot"]
    if not has_inspectable_storage:
        return ["unsupported_object", type_name, secrets.token_hex(16)]
    return [
        "object_state",
        {"type": type_name, "sources": _mro_source_digests(cls), "state": state},
    ]


def _value_fingerprint(  # noqa: C901, PLR0911, PLR0912
    value, *, _seen: set[int] | None = None, _depth: int = 0
):
    """Deterministic, memory-address-free fingerprint of defaults/closure/state values."""
    if value is None or isinstance(value, bool | int | float | str):
        return ["prim", type(value).__name__, value]
    if isinstance(value, bytes | bytearray):
        return ["bytes", bytes(value).hex()]
    if isinstance(value, Path):
        return ["path", str(value)]
    if isinstance(value, uuid.UUID | decimal.Decimal):
        return [type(value).__name__, str(value)]
    if isinstance(value, datetime.datetime | datetime.date | datetime.time):
        return [type(value).__name__, value.isoformat()]
    if isinstance(value, datetime.timedelta):
        return ["timedelta", value.total_seconds()]
    if isinstance(value, re.Pattern):
        return ["regex", value.pattern, value.flags]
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
    return _object_state_fingerprint(value, _seen=next_seen, _depth=_depth + 1)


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


def _single_callable_fingerprint(  # noqa: C901
    obj, *, _seen: set[int], _depth: int
) -> dict:
    """Fingerprint one callable layer without unwrapping ``__wrapped__``."""
    if isinstance(obj, functools.partial):
        return {
            "kind": "partial",
            "func": callable_fingerprint(obj.func, _seen=_seen, _depth=_depth + 1),
            "args": _value_fingerprint(obj.args, _seen=_seen, _depth=_depth + 1),
            "keywords": _value_fingerprint(
                obj.keywords or {}, _seen=_seen, _depth=_depth + 1
            ),
        }
    if inspect.ismethod(obj):
        return {
            "kind": "method",
            "func": callable_fingerprint(obj.__func__, _seen=_seen, _depth=_depth + 1),
            "self": _value_fingerprint(obj.__self__, _seen=_seen, _depth=_depth + 1),
        }
    code = getattr(obj, "__code__", None)
    if code is not None:
        module_name = getattr(obj, "__module__", "")
        data: dict = {
            "kind": "function",
            "module": module_name,
            "qualname": getattr(obj, "__qualname__", type(obj).__qualname__),
            "code": _code_fingerprint(code),
        }
        if source_sha := _module_source_sha256(module_name, obj):
            data["module_source_sha256"] = source_sha
        defaults = getattr(obj, "__defaults__", None)
        if defaults is not None:
            data["defaults"] = _value_fingerprint(
                defaults, _seen=_seen, _depth=_depth + 1
            )
        kwdefaults = getattr(obj, "__kwdefaults__", None)
        if kwdefaults is not None:
            data["kwdefaults"] = _value_fingerprint(
                kwdefaults, _seen=_seen, _depth=_depth + 1
            )
        closure = _closure_fingerprint(obj, _seen=_seen, _depth=_depth + 1)
        if closure:
            data["closure"] = closure
        return data
    if not isinstance(obj, type) and callable(obj):
        cls = type(obj)
        call_attr = getattr(cls, "__call__", None)  # noqa: B004
        if call_attr is not None and (
            hasattr(call_attr, "__code__")
            or isinstance(call_attr, functools.partial)
            or hasattr(call_attr, "__wrapped__")
        ):
            return {
                "kind": "callable_instance",
                "type": f"{cls.__module__}.{cls.__qualname__}",
                "sources": _mro_source_digests(cls),
                "call": callable_fingerprint(call_attr, _seen=_seen, _depth=_depth + 1),
                "state": _object_state_fingerprint(obj, _seen=_seen, _depth=_depth + 1),
            }
    if isinstance(obj, type):
        init_fn = getattr(obj, "__init__", None)
        new_fn = getattr(obj, "__new__", None)
        if hasattr(init_fn, "__code__") or hasattr(new_fn, "__code__"):
            return {
                "kind": "class",
                "module": obj.__module__,
                "qualname": obj.__qualname__,
                "sources": _mro_source_digests(obj),
                "init": callable_fingerprint(init_fn, _seen=_seen, _depth=_depth + 1)
                if hasattr(init_fn, "__code__")
                else None,
                "new": callable_fingerprint(new_fn, _seen=_seen, _depth=_depth + 1)
                if hasattr(new_fn, "__code__")
                else None,
            }
    # Conservative fail-closed identity for uninspectable C/opaque callables.
    return {
        "kind": "unsupported_callable",
        "type": f"{type(obj).__module__}.{type(obj).__qualname__}",
        "qualname": getattr(obj, "__qualname__", ""),
        "unverifiable_nonce": secrets.token_hex(16),
    }


def callable_fingerprint(fn, *, _seen: set[int] | None = None, _depth: int = 0) -> dict:
    """Deterministic implementation fingerprint for a callable across reloads.

    Fingerprints the entire executing ``__wrapped__`` decorator chain (including
    each wrapper's bytecode, defaults, closures, and source digest), partials,
    bound methods, and Python callable instances (``__call__`` + instance state).
    Uninspectable/opaque callables receive a fail-closed nonce so revision
    verification never silently accepts an unverifiable implementation.
    """
    if fn is None:
        return {}
    if _depth >= _FINGERPRINT_MAX_DEPTH:
        return {"type": f"{type(fn).__module__}.{type(fn).__qualname__}"}
    seen = set() if _seen is None else _seen
    obj_id = id(fn)
    if obj_id in seen:
        return {"cycle": f"{type(fn).__module__}.{type(fn).__qualname__}"}
    next_seen = seen | {obj_id}
    chain: list[dict] = []
    visited_chain: set[int] = set()
    current = fn
    while current is not None and id(current) not in visited_chain:
        visited_chain.add(id(current))
        chain.append(
            _single_callable_fingerprint(current, _seen=next_seen, _depth=_depth + 1)
        )
        nxt = getattr(current, "__wrapped__", None)
        if nxt is current:
            break
        current = nxt
    if len(chain) == 1:
        return chain[0]
    return {"kind": "wrapped_chain", "chain": chain}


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
    from collections.abc import Callable
    from collections.abc import Iterable

    from django_ergo.conversation.adapters import ToolAdapter
    from django_ergo.conversation.images import ToolResult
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

    def active_skill_names(self) -> list[str]:
        """Return active skill names exposed by this toolkit for telemetry."""
        return []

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


# ---------------------------------------------------------------------------
# Bot-free @tool decorator, rich JSON Schema inference & FunctionToolkit
# ---------------------------------------------------------------------------

_JSON_TYPES: dict[Any, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}

_ARRAY_ORIGINS = (
    list,
    set,
    frozenset,
    tuple,
    collections.abc.Sequence,
    collections.abc.MutableSequence,
)
_MAPPING_ORIGINS = (
    dict,
    collections.abc.Mapping,
    collections.abc.MutableMapping,
)

_SPHINX_PARAM_RE = re.compile(r"^\s*:param\s+(?:[^:\s]+\s+)?(\w+)\s*:\s*(.+)$")
_GOOGLE_SECTION_RE = re.compile(
    r"^\s*(?:Args|Arguments|Parameters|Params)\s*:\s*$", re.IGNORECASE
)
_GOOGLE_END_SECTION_RE = re.compile(
    r"^\s*(?:Returns?|Raises?|Yields?|Examples?|Notes?|Attributes?)\s*:\s*$",
    re.IGNORECASE,
)
_GOOGLE_ENTRY_RE = re.compile(r"^(\s+)(\w+)(?:\s*\([^)]*\))?\s*:\s*(.*)$")


def _parse_docstring_params(docstring: str | None) -> dict[str, str]:  # noqa: C901
    """Extract parameter descriptions from Google-style or Sphinx-style docstrings."""
    if not docstring:
        return {}
    descriptions: dict[str, str] = {}
    lines = docstring.splitlines()
    for line in lines:
        match = _SPHINX_PARAM_RE.match(line)
        if match:
            descriptions.setdefault(match.group(1), match.group(2).strip())

    in_section = False
    base_indent: int | None = None
    current_param: str | None = None
    current_parts: list[str] = []

    def _flush() -> None:
        nonlocal current_param, current_parts
        if current_param and current_parts:
            descriptions.setdefault(current_param, " ".join(current_parts).strip())
        current_param = None
        current_parts = []

    for line in lines:
        if _GOOGLE_SECTION_RE.match(line):
            _flush()
            in_section = True
            base_indent = None
            continue
        if not in_section:
            continue
        if not line.strip():
            continue
        if _GOOGLE_END_SECTION_RE.match(line):
            _flush()
            in_section = False
            continue
        indent = len(line) - len(line.lstrip())
        if base_indent is not None and indent < base_indent:
            _flush()
            in_section = False
            continue
        entry = _GOOGLE_ENTRY_RE.match(line)
        if entry and (base_indent is None or len(entry.group(1)) == base_indent):
            _flush()
            base_indent = len(entry.group(1))
            current_param = entry.group(2)
            text = entry.group(3).strip()
            current_parts = [text] if text else []
        elif current_param is not None and indent > (base_indent or 0):
            current_parts.append(line.strip())
    _flush()
    return descriptions


def _is_pydantic_model(hint: Any) -> bool:
    if not isinstance(hint, type):
        return False
    from pydantic import BaseModel

    return issubclass(hint, BaseModel)


def _is_enum_type(hint: Any) -> bool:
    return isinstance(hint, type) and issubclass(hint, enum.Enum)


def _enum_json_schema(values: list[Any]) -> dict[str, Any]:
    non_none = [v for v in values if v is not None]
    has_none = len(non_none) != len(values)
    inferred_type: str | None = None
    if non_none:
        if all(isinstance(v, bool) for v in non_none):
            inferred_type = "boolean"
        elif all(isinstance(v, int) and not isinstance(v, bool) for v in non_none):
            inferred_type = "integer"
        elif all(
            isinstance(v, int | float) and not isinstance(v, bool) for v in non_none
        ):
            inferred_type = "number"
        elif all(isinstance(v, str) for v in non_none):
            inferred_type = "string"
    schema: dict[str, Any] = {"enum": values}
    if inferred_type is not None:
        schema["type"] = [inferred_type, "null"] if has_none else inferred_type
    return schema


def _apply_annotated_metadata(
    schema: dict[str, Any], metadata: tuple[Any, ...]
) -> dict[str, Any]:
    result = dict(schema)
    items: list[Any] = []
    for entry in metadata:
        items.append(entry)
        nested = getattr(entry, "metadata", None)
        if isinstance(nested, list | tuple):
            items.extend(nested)
    is_array = result.get("type") == "array"
    for item in items:
        if isinstance(item, str):
            result.setdefault("description", item)
            continue
        desc = getattr(item, "description", None)
        if isinstance(desc, str) and desc:
            result.setdefault("description", desc)
        for attr, key in (
            ("gt", "exclusiveMinimum"),
            ("ge", "minimum"),
            ("lt", "exclusiveMaximum"),
            ("le", "maximum"),
            ("multiple_of", "multipleOf"),
            ("pattern", "pattern"),
        ):
            val = getattr(item, attr, None)
            if val is not None:
                result[key] = val
        min_len = getattr(item, "min_length", None)
        if min_len is not None:
            result["minItems" if is_array else "minLength"] = min_len
        max_len = getattr(item, "max_length", None)
        if max_len is not None:
            result["maxItems" if is_array else "maxLength"] = max_len
    return result


def parameter_schema(  # noqa: C901, PLR0911, PLR0912
    hint: Any, *, defs: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Infer a JSON Schema object for a Python type annotation.

    Supports Pydantic ``BaseModel``, ``Enum``, ``Literal``, ``Annotated``,
    ``Optional``, ``Union``, ``list`` / ``Sequence`` / ``set`` / ``tuple``,
    ``dict`` / ``Mapping``, and standard primitives.
    """
    if hint is Any or hint is object:
        return {}
    if hint is None or hint is type(None):
        return {"type": "null"}

    origin = get_origin(hint)
    args = get_args(hint)

    if origin is Annotated:
        base = parameter_schema(args[0], defs=defs)
        return _apply_annotated_metadata(base, args[1:])

    if origin is Literal:
        return _enum_json_schema(list(args))

    if origin in (Union, types.UnionType):
        has_none = type(None) in args
        choices = [item for item in args if item is not type(None)]
        if not choices:
            return {"type": "null"}
        if len(choices) == 1:
            return parameter_schema(choices[0], defs=defs)
        variants = [parameter_schema(item, defs=defs) for item in choices]
        if has_none:
            variants.append({"type": "null"})
        return {"anyOf": variants}

    if _is_pydantic_model(hint):
        raw = dict(hint.model_json_schema())
        if defs is not None and "$defs" in raw:
            sub_defs = raw.pop("$defs")
            if isinstance(sub_defs, dict):
                defs.update(sub_defs)
        return raw

    if _is_enum_type(hint):
        return _enum_json_schema([member.value for member in hint])

    if origin in _ARRAY_ORIGINS or hint in (list, set, frozenset, tuple):
        schema: dict[str, Any] = {"type": "array"}
        if origin is tuple and args:
            if len(args) == 2 and args[1] is Ellipsis:  # noqa: PLR2004
                schema["items"] = parameter_schema(args[0], defs=defs)
            else:
                schema["prefixItems"] = [
                    parameter_schema(item, defs=defs) for item in args
                ]
        else:
            schema["items"] = parameter_schema(args[0], defs=defs) if args else {}
        if origin in (set, frozenset) or hint in (set, frozenset):
            schema["uniqueItems"] = True
        return schema

    if origin in _MAPPING_ORIGINS or hint is dict:
        schema = {"type": "object"}
        if len(args) == 2 and args[1] is not Any:  # noqa: PLR2004
            schema["additionalProperties"] = parameter_schema(args[1], defs=defs)
        return schema

    return {"type": _JSON_TYPES.get(origin or hint, "string")}


def _json_default(value: Any) -> tuple[bool, Any]:
    if value is None:
        return False, None
    if isinstance(value, enum.Enum):
        return True, value.value
    if isinstance(value, bool | int | float | str):
        return True, value
    if _is_pydantic_model(type(value)):
        return True, value.model_dump(mode="json")
    if isinstance(value, list | tuple | dict):
        with contextlib.suppress(TypeError, ValueError):
            return True, json.loads(json.dumps(value))
    return False, None


def infer_parameters(
    func: Callable,
    *,
    skip_first: bool = False,
    include_defaults: bool = True,
) -> tuple[dict[str, dict[str, Any]], list[str], dict[str, Any], dict[str, Any]]:
    """Infer ``(properties, required, defs, param_types)`` from ``func``."""
    signature = inspect.signature(func)
    try:
        hints = get_type_hints(func, include_extras=True)
    except Exception:  # noqa: BLE001 — unresolvable annotations fall back to strings
        hints = {}
    doc_params = _parse_docstring_params(inspect.getdoc(func))
    properties: dict[str, dict[str, Any]] = {}
    required: list[str] = []
    defs: dict[str, Any] = {}
    param_types: dict[str, Any] = {}

    params = list(signature.parameters.values())
    if skip_first and params:
        params = params[1:]
    for param in params:
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        hint = hints.get(param.name, str)
        param_types[param.name] = hint
        prop = parameter_schema(hint, defs=defs)
        if param.name in doc_params and "description" not in prop:
            prop = {**prop, "description": doc_params[param.name]}
        if param.default is inspect.Parameter.empty:
            required.append(param.name)
        elif include_defaults and "default" not in prop:
            ok, default_val = _json_default(param.default)
            if ok:
                prop = {**prop, "default": default_val}
        properties[param.name] = prop
    return properties, required, defs, param_types


DEFAULT_MAX_OUTPUT_BYTES = 32_768
_STR_SHRINK_THRESHOLD_BYTES = 64
_STR_MIN_CLIP_BYTES = 32


@dataclass
class ToolDef:
    """Metadata and schema for a Python callable exposed as a tool."""

    name: str
    description: str
    function: Callable
    parameters: dict
    required: list[str]
    defs: dict[str, Any] = field(default_factory=dict)
    requires_approval: bool = False
    approval_preview: Callable | None = None
    takes_context: bool = False
    seed: bool = False
    auto_approve: Callable | None = None
    revalidate_pending: bool = False
    repeat_safe: bool = False
    param_types: dict[str, Any] = field(default_factory=dict)
    max_output_bytes: int | None = None
    aliases: dict[str, str] = field(default_factory=dict)

    def json_schema(self) -> dict[str, Any]:
        schema: dict[str, Any] = {
            "type": "object",
            "properties": self.parameters,
            "required": self.required,
        }
        if self.defs:
            schema["$defs"] = self.defs
        return schema


def _defaulted_names(tool_def: ToolDef) -> set[str]:
    try:
        params = inspect.signature(tool_def.function).parameters.values()
    except (TypeError, ValueError):
        return set()
    return {p.name for p in params if p.default is not p.empty}


def _accepted_names(tool_def: ToolDef) -> list[str]:
    names = set(tool_def.parameters)
    try:
        params = list(inspect.signature(tool_def.function).parameters.values())
    except (TypeError, ValueError):
        return sorted(names)
    if tool_def.takes_context and params:
        params = params[1:]
    names.update(
        p.name for p in params if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
    )
    return sorted(names)


def _unknown_arguments(tool_def: ToolDef, arguments: dict) -> list[str]:
    try:
        params = inspect.signature(tool_def.function).parameters.values()
    except (TypeError, ValueError):
        return []
    if any(p.kind is p.VAR_KEYWORD for p in params):
        return []
    accepted = set(_accepted_names(tool_def))
    return sorted(name for name in arguments if name not in accepted)


def _values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) is not isinstance(right, bool):
        return False
    return left == right


def normalize_arguments(tool_def: ToolDef, arguments: dict) -> dict:
    """Resolve declared parameter aliases onto canonical names.

    Raises ``ToolError`` when a canonical parameter and an alias (or multiple
    aliases for the same canonical parameter) supply conflicting values.
    """
    if not isinstance(arguments, dict) or not tool_def.aliases:
        return arguments
    from django_ergo.conversation.tool_dispatch import ToolError

    aliases = tool_def.aliases
    targets = set(aliases.values())
    grouped: dict[str, list[tuple[str, Any]]] = {}
    passthrough: dict[str, Any] = {}
    for key, value in arguments.items():
        if key in aliases:
            canon = aliases[key]
            grouped.setdefault(canon, []).append((key, value))
        elif key in targets:
            grouped.setdefault(key, []).append((key, value))
        else:
            passthrough[key] = value

    normalized = dict(passthrough)
    for canon, entries in grouped.items():
        first_src, first_val = entries[0]
        for other_src, other_val in entries[1:]:
            if not _values_equal(first_val, other_val):
                msg = (
                    f"conflicting values for '{canon}': received both "
                    f"'{first_src}' and '{other_src}' with different values"
                )
                raise ToolError(
                    msg,
                    tool=tool_def.name,
                    category="invalid_arguments",
                    retryable=True,
                    state_changed="no",
                    conflicting=[first_src, other_src],
                    canonical=canon,
                )
        normalized[canon] = first_val
    return normalized


def check_arguments(tool_def: ToolDef, arguments: dict) -> None:
    """Refuse a call that can't bind, before the function runs."""
    from django_ergo.conversation.tool_dispatch import ToolError

    if not isinstance(arguments, dict):
        msg = "arguments must be an object"
        raise ToolError(
            msg,
            tool=tool_def.name,
            category="invalid_arguments",
            retryable=True,
            state_changed="no",
        )
    arguments = normalize_arguments(tool_def, arguments)
    defaulted = _defaulted_names(tool_def)
    missing = [
        name
        for name in tool_def.required
        if name not in arguments and name not in defaulted
    ]
    problems = []
    fields: dict[str, Any] = {}
    if missing:
        problems.append(f"missing required argument(s): {', '.join(missing)}")
        fields["missing"] = missing
    unknown = _unknown_arguments(tool_def, arguments)
    if unknown:
        known = _accepted_names(tool_def)
        notes = []
        for name in unknown:
            close = difflib.get_close_matches(name, known, n=1)
            notes.append(f"{name} (did you mean {close[0]}?)" if close else name)
        problems.append(f"unknown argument(s): {', '.join(notes)}")
        fields["unknown"] = unknown
    if problems:
        if known_names := sorted(tool_def.parameters):
            problems.append(f"{tool_def.name} takes: {', '.join(known_names)}")
        raise ToolError(
            "; ".join(problems),
            tool=tool_def.name,
            category="invalid_arguments",
            retryable=True,
            state_changed="no",
            **fields,
        )


def _unwrap_annotation(hint: Any) -> Any:
    while True:
        origin = get_origin(hint)
        if origin is Annotated:
            hint = get_args(hint)[0]
            continue
        if origin in (Union, types.UnionType):
            non_none = [a for a in get_args(hint) if a is not type(None)]
            if len(non_none) == 1:
                hint = non_none[0]
                continue
        return hint


def _coerce_value(hint: Any, value: Any, *, tool_name: str, param_name: str) -> Any:  # noqa: C901, PLR0911
    if value is None or hint is None:
        return value
    target = _unwrap_annotation(hint)
    if _is_pydantic_model(target):
        if isinstance(value, target):
            return value
        from pydantic import ValidationError

        from django_ergo.conversation.tool_dispatch import ToolError

        try:
            return target.model_validate(value)
        except ValidationError as exc:
            msg = f"invalid argument {param_name!r}: {exc}"
            raise ToolError(
                msg,
                tool=tool_name,
                category="invalid_arguments",
                retryable=True,
                state_changed="no",
            ) from exc
    if _is_enum_type(target):
        if isinstance(value, target):
            return value
        from django_ergo.conversation.tool_dispatch import ToolError

        try:
            return target(value)
        except ValueError as exc:
            msg = f"invalid argument {param_name!r}: {exc}"
            raise ToolError(
                msg,
                tool=tool_name,
                category="invalid_arguments",
                retryable=True,
                state_changed="no",
            ) from exc
    origin = get_origin(target)
    if origin in (list, tuple, set) and isinstance(value, list):
        elem_args = get_args(target)
        if elem_args and elem_args[0] is not Ellipsis:
            coerced_items = [
                _coerce_value(
                    elem_args[0], item, tool_name=tool_name, param_name=param_name
                )
                for item in value
            ]
            if origin is tuple:
                return tuple(coerced_items)
            if origin is set:
                return set(coerced_items)
            return coerced_items
    return value


def _coerce_arguments(tool_def: ToolDef, arguments: dict) -> dict:
    if not tool_def.param_types:
        return arguments
    return {
        key: _coerce_value(
            tool_def.param_types.get(key),
            value,
            tool_name=tool_def.name,
            param_name=key,
        )
        for key, value in arguments.items()
    }


def _validate_max_output_bytes(value: int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = "max_output_bytes must be a positive integer or None"
        raise ValueError(msg)
    return value


_UNSET = object()
_MIN_CONTAINER_BYTES = 2


def _json_dumps(value: Any, *, compact: bool = False) -> str:
    kwargs: dict[str, Any] = {"default": str, "ensure_ascii": False, "allow_nan": False}
    if compact:
        kwargs["separators"] = (",", ":")
    try:
        return json.dumps(value, **kwargs)
    except ValueError:
        # Python 3.11+ raises ValueError when int > sys.get_int_max_str_digits() (4300).
        import pydantic_core

        return pydantic_core.to_json(value, fallback=str, inf_nan_mode="null").decode(
            "utf-8"
        )


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate ``text`` cleanly on a UTF-8 character boundary within ``max_bytes``."""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _truncate_text_output(text: str, *, orig_bytes: int, max_bytes: int) -> str:
    pointer = (
        f"\n\n[Output truncated: {orig_bytes} bytes exceeded "
        f"max_output_bytes={max_bytes}. Request a narrower slice, filter, "
        "or specific item.]"
    )
    pointer_bytes = len(pointer.encode("utf-8"))
    if pointer_bytes < max_bytes:
        return _truncate_utf8(text, max_bytes - pointer_bytes) + pointer
    if pointer_bytes == max_bytes:
        return pointer
    short = f"[truncated: {orig_bytes}>{max_bytes}B; narrow query]"
    short_bytes = len(short.encode("utf-8"))
    if short_bytes <= max_bytes:
        head_budget = max_bytes - short_bytes
        if head_budget > 1:
            return _truncate_utf8(text, head_budget - 1) + "\n" + short
        return short
    tiny = f"[truncated:{orig_bytes}>{max_bytes}B]"
    if len(tiny.encode("utf-8")) <= max_bytes:
        return tiny
    return _truncate_utf8(tiny, max_bytes)


def _minimal_json_fallback(
    meta: dict[str, Any],
    *,
    orig_bytes: int,
    max_bytes: int,
    as_list: bool = False,
) -> str:
    def _wrap(obj: dict[str, Any]) -> Any:
        return [obj] if as_list else obj

    encoded = _json_dumps(_wrap(meta))
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded
    note = str(meta.get("note") or "")
    if note:
        empty_note = {**meta, "note": ""}
        base_len = len(_json_dumps(_wrap(empty_note)).encode("utf-8"))
        if base_len < max_bytes:
            trimmed = {**meta, "note": _truncate_utf8(note, max_bytes - base_len)}
            encoded = _json_dumps(_wrap(trimmed))
            if len(encoded.encode("utf-8")) <= max_bytes:
                return encoded
    compact_meta = {
        "truncated": True,
        "original_bytes": orig_bytes,
        "max_output_bytes": max_bytes,
    }
    encoded = _json_dumps(_wrap(compact_meta), compact=True)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded
    encoded = _json_dumps(_wrap({"truncated": True}), compact=True)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded
    empty = "[]" if as_list else "{}"
    if max_bytes >= len(empty):
        return empty
    return "0"


def _truncate_json_string(
    value: str,
    *,
    orig_bytes: int,
    max_bytes: int,
    meta: dict[str, Any],
    allow_fallback: bool = True,
) -> str | None:
    suffixes = (
        f"… [Output truncated: {orig_bytes} bytes exceeded "
        f"max_output_bytes={max_bytes}. Request a narrower slice, filter, "
        "or specific item.]",
        f"… [Output truncated: {orig_bytes} bytes exceeded max_output_bytes={max_bytes}]",
        f"… [truncated: {orig_bytes}>{max_bytes}B]",
    )
    for suffix in suffixes:
        if len(_json_dumps(suffix).encode("utf-8")) > max_bytes:
            continue
        lo, hi, best = 0, min(len(value), max_bytes), 0
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = _json_dumps(value[:mid] + suffix)
            if len(candidate.encode("utf-8")) <= max_bytes:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return _json_dumps(value[:best] + suffix)
    if allow_fallback:
        return _minimal_json_fallback(
            meta, orig_bytes=orig_bytes, max_bytes=max_bytes, as_list=False
        )
    return None


def _shrink_single_item_json(
    item: Any, meta: dict[str, Any] | None, *, orig_bytes: int, max_bytes: int
) -> str | None:
    if max_bytes < _MIN_CONTAINER_BYTES:
        return None
    if isinstance(item, dict):
        return _truncate_json_dict(item, meta, max_bytes=max_bytes)
    if isinstance(item, str):
        return _truncate_json_string(
            item,
            orig_bytes=orig_bytes,
            max_bytes=max_bytes,
            meta=meta or {},
            allow_fallback=False,
        )
    if isinstance(item, list):
        inner_meta = meta or {
            "truncated": True,
            "original_bytes": orig_bytes,
            "max_output_bytes": max_bytes,
        }
        shrunk = _truncate_json_list(
            item, inner_meta, orig_bytes=orig_bytes, max_bytes=max_bytes
        )
        return shrunk if shrunk != "0" else None
    return None


def _pick_list_sentinel_meta(
    value: list, meta: dict[str, Any], *, orig_bytes: int, max_bytes: int
) -> dict[str, Any] | None:
    compact_meta = {
        "truncated": True,
        "original_bytes": orig_bytes,
        "max_output_bytes": max_bytes,
    }
    for candidate_meta in (meta, compact_meta):
        probe = _json_dumps(
            [
                {
                    "_truncation": {
                        **candidate_meta,
                        "total_items": len(value),
                        "returned_items": 0,
                    }
                }
            ]
        )
        if len(probe.encode("utf-8")) <= max_bytes:
            return candidate_meta
    return None


def _shrink_first_list_item(
    value: list,
    sentinel_meta: dict[str, Any],
    sentinel_json: str,
    *,
    orig_bytes: int,
    max_bytes: int,
) -> str | None:
    first_budget = max_bytes - (4 + len(sentinel_json.encode("utf-8")))
    shrunk_first = _shrink_single_item_json(
        value[0], None, orig_bytes=orig_bytes, max_bytes=first_budget
    )
    if shrunk_first is not None:
        candidate = f"[{shrunk_first}, {sentinel_json}]"
        if len(candidate.encode("utf-8")) <= max_bytes:
            return candidate
    if isinstance(value[0], dict):
        dict_meta = {**sentinel_meta, "total_items": len(value), "returned_items": 1}
        shrunk_dict = _truncate_json_dict(
            value[0], dict_meta, max_bytes=max_bytes - _MIN_CONTAINER_BYTES
        )
        if shrunk_dict is not None:
            candidate = f"[{shrunk_dict}]"
            if len(candidate.encode("utf-8")) <= max_bytes:
                return candidate
    return None


def _truncate_multi_item_list(
    value: list, meta: dict[str, Any], *, orig_bytes: int, max_bytes: int
) -> str:
    sentinel_meta = _pick_list_sentinel_meta(
        value, meta, orig_bytes=orig_bytes, max_bytes=max_bytes
    )
    if sentinel_meta is None:
        return _minimal_json_fallback(
            meta, orig_bytes=orig_bytes, max_bytes=max_bytes, as_list=True
        )

    def _sentinel(returned: int) -> dict[str, Any]:
        return {
            "_truncation": {
                **sentinel_meta,
                "total_items": len(value),
                "returned_items": returned,
            }
        }

    lo, hi, best = 0, len(value), 0
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = [*value[:mid], _sentinel(mid)]
        if len(_json_dumps(candidate).encode("utf-8")) <= max_bytes:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if best > 0:
        return _json_dumps([*value[:best], _sentinel(best)])

    sentinel_json = _json_dumps(_sentinel(1))
    shrunk = _shrink_first_list_item(
        value,
        sentinel_meta,
        sentinel_json,
        orig_bytes=orig_bytes,
        max_bytes=max_bytes,
    )
    return shrunk if shrunk is not None else _json_dumps([_sentinel(0)])


def _truncate_json_list(
    value: list, meta: dict[str, Any], *, orig_bytes: int, max_bytes: int
) -> str:
    # An empty array requires two bytes; 0 is the smallest valid JSON fallback.
    if max_bytes < _MIN_CONTAINER_BYTES:
        return "0"
    if not value:
        return "[]"
    if len(value) == 1:
        shrunk = _shrink_single_item_json(
            value[0],
            meta,
            orig_bytes=orig_bytes,
            max_bytes=max_bytes - _MIN_CONTAINER_BYTES,
        )
        if shrunk is not None:
            candidate = f"[{shrunk}]"
            if len(candidate.encode("utf-8")) <= max_bytes:
                return candidate
        return _minimal_json_fallback(
            meta, orig_bytes=orig_bytes, max_bytes=max_bytes, as_list=True
        )
    return _truncate_multi_item_list(
        value, meta, orig_bytes=orig_bytes, max_bytes=max_bytes
    )


def _shrink_list_action(target_list: list) -> Callable[[], bool]:
    def _action() -> bool:
        target_list[:] = target_list[: max(1, len(target_list) // 2)]
        return True

    return _action


def _shrink_nested_dict_action(target: dict) -> Callable[[], bool]:
    def _action() -> bool:
        keys = [key for key in target if key != "_truncation"]
        for key in keys[max(1, len(keys) // 2) :]:
            del target[key]
        return True

    return _action


def _shrink_str_action(
    parent: dict | list, key_or_index: str | int, value: str, cur_bytes: int
) -> Callable[[], bool]:
    def _action() -> bool:
        clipped = _truncate_utf8(value, max(_STR_MIN_CLIP_BYTES, cur_bytes // 2))
        replacement = f"{clipped}…"
        if len(replacement.encode("utf-8")) >= cur_bytes:
            return False
        parent[key_or_index] = replacement
        return True

    return _action


def _iter_shrink_candidates(
    node: dict[str, Any] | list[Any],
) -> collections.abc.Iterator[tuple[int, Callable[[], bool]]]:
    stack: list[dict[str, Any] | list[Any]] = [node]
    while stack:
        current = stack.pop()
        items = (
            ((k, v) for k, v in current.items() if k != "_truncation")
            if isinstance(current, dict)
            else enumerate(current)
        )
        for key_or_index, val in items:
            if isinstance(val, list):
                if len(val) > 1:
                    yield (
                        len(_json_dumps(val).encode("utf-8")),
                        _shrink_list_action(val),
                    )
                stack.append(val)
            elif isinstance(val, dict):
                if sum(key != "_truncation" for key in val) > 1:
                    yield (
                        len(_json_dumps(val).encode("utf-8"))
                        - max(
                            len(_json_dumps(v).encode("utf-8")) for v in val.values()
                        ),
                        _shrink_nested_dict_action(val),
                    )
                stack.append(val)
            elif isinstance(val, str):
                cur_bytes = len(val.encode("utf-8"))
                if cur_bytes > _STR_SHRINK_THRESHOLD_BYTES:
                    yield (
                        cur_bytes,
                        _shrink_str_action(current, key_or_index, val, cur_bytes),
                    )


def _best_shrink_target(
    node: dict[str, Any] | list[Any],
) -> Callable[[], bool] | None:
    best = max(_iter_shrink_candidates(node), key=lambda pair: pair[0], default=None)
    return best[1] if best is not None else None


def _shrink_dict_step(working: dict[str, Any]) -> bool:
    keys = [k for k in working if k != "_truncation"]
    if not keys:
        return False
    action = _best_shrink_target(working)
    if action is not None and action():
        return True
    drop_key = max(keys, key=lambda k: len(_json_dumps(working[k]).encode("utf-8")))
    del working[drop_key]
    return True


def _truncate_json_dict(
    value: dict, meta: dict[str, Any] | None, *, max_bytes: int
) -> str | None:
    working = copy.deepcopy({k: v for k, v in value.items() if k != "_truncation"})
    if meta is not None:
        working["_truncation"] = dict(meta)
    encoded = _json_dumps(working)
    while len(encoded.encode("utf-8")) > max_bytes:
        if not _shrink_dict_step(working):
            break
        encoded = _json_dumps(working)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded
    return None


def _truncate_json_output(value: Any, *, orig_bytes: int, max_bytes: int) -> str:
    pointer = (
        f"Output truncated: {orig_bytes} bytes exceeded "
        f"max_output_bytes={max_bytes}. Request a narrower slice, filter, "
        "or specific item."
    )
    meta = {
        "truncated": True,
        "original_bytes": orig_bytes,
        "max_output_bytes": max_bytes,
        "note": pointer,
    }
    if isinstance(value, list):
        return _truncate_json_list(
            value, meta, orig_bytes=orig_bytes, max_bytes=max_bytes
        )
    if isinstance(value, dict):
        fitted = _truncate_json_dict(value, meta, max_bytes=max_bytes)
        if fitted is not None:
            return fitted
    if isinstance(value, str):
        return _truncate_json_string(
            value,
            orig_bytes=orig_bytes,
            max_bytes=max_bytes,
            meta=meta,
            allow_fallback=True,
        ) or _minimal_json_fallback(
            meta, orig_bytes=orig_bytes, max_bytes=max_bytes, as_list=False
        )
    return _minimal_json_fallback(
        meta, orig_bytes=orig_bytes, max_bytes=max_bytes, as_list=False
    )


def _reject_non_standard_json_constant(value: str) -> None:
    msg = f"Non-standard JSON constant: {value}"
    raise ValueError(msg)


def _enforce_max_output_bytes(
    text: str,
    max_bytes: int,
    *,
    is_json: bool = False,
    structured_value: Any = _UNSET,
) -> str:
    orig_bytes = len(text.encode("utf-8"))
    if orig_bytes <= max_bytes:
        return text
    parsed = structured_value
    if parsed is _UNSET:
        try:
            parsed = json.loads(text, parse_constant=_reject_non_standard_json_constant)
        except (ValueError, TypeError):
            stripped = text.strip()
            if stripped.lstrip("-").isdigit() and len(stripped.lstrip("-")) > 0:
                parsed = 0
            elif is_json:
                parsed = None
            else:
                return _truncate_text_output(
                    text, orig_bytes=orig_bytes, max_bytes=max_bytes
                )
    return _truncate_json_output(parsed, orig_bytes=orig_bytes, max_bytes=max_bytes)


def _format_tool_output(
    raw: Any, *, max_output_bytes: int | None = None
) -> str | ToolResult:
    from django_ergo.conversation.images import ToolResult
    from django_ergo.conversation.images import as_tool_result

    result = as_tool_result(raw)
    if isinstance(result, ToolResult):
        if max_output_bytes is not None:
            clipped = _enforce_max_output_bytes(result.text, max_output_bytes)
            if clipped != result.text:
                return ToolResult(text=clipped, images=result.images)
        return result
    structured: Any = _UNSET
    is_json = False
    if isinstance(result, str):
        serialized = result
    elif _is_pydantic_model(type(result)):
        serialized = result.model_dump_json()
        is_json = True
        if max_output_bytes is not None:
            structured = result.model_dump(mode="json")
    else:
        serialized = _json_dumps(result)
        is_json = True
        if isinstance(result, dict | list | str | int | float | bool) or result is None:
            structured = result
    if max_output_bytes is not None:
        return _enforce_max_output_bytes(
            serialized,
            max_output_bytes,
            is_json=is_json,
            structured_value=structured,
        )
    return serialized


def _signature_parameter_info(
    fn: Callable, *, takes_context: bool
) -> tuple[set[str], bool]:
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return set(), True
    if takes_context and params:
        params = params[1:]
    has_var_kw = any(p.kind is p.VAR_KEYWORD for p in params)
    sig_names = {
        p.name for p in params if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
    }
    return sig_names, has_var_kw


def _validate_aliases(
    fn: Callable,
    props: dict[str, Any],
    *,
    takes_context: bool,
    aliases: dict[str, str] | None,
) -> dict[str, str]:
    if aliases is None:
        return {}
    if not isinstance(aliases, collections.abc.Mapping):
        msg = "aliases must be a mapping of alias_name -> canonical_name"
        raise ValueError(msg)  # noqa: TRY004 — decoration validation contract uses ValueError
    schema_names = set(props.keys())
    sig_names, has_var_kw = _signature_parameter_info(fn, takes_context=takes_context)
    canonical_names = schema_names | sig_names
    validated: dict[str, str] = {}
    for alias, target in aliases.items():
        if not isinstance(alias, str) or not alias:
            msg = f"alias name must be a non-empty string, got {alias!r}"
            raise ValueError(msg)
        if not isinstance(target, str) or not target:
            msg = f"canonical target for alias {alias!r} must be a non-empty string"
            raise ValueError(msg)
        if alias == target:
            msg = f"alias {alias!r} cannot map to itself"
            raise ValueError(msg)
        if alias in canonical_names:
            msg = f"alias {alias!r} collides with canonical parameter {alias!r}"
            raise ValueError(msg)
        if target not in schema_names or (not has_var_kw and target not in sig_names):
            msg = (
                f"alias {alias!r} maps to unknown canonical parameter {target!r} "
                f"(known: {', '.join(sorted(schema_names)) or 'none'})"
            )
            raise ValueError(msg)
        validated[alias] = target
    return validated


def build_tool_def(  # noqa: PLR0913
    fn: Callable,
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
    include_defaults: bool = True,
    max_output_bytes: int | None = None,
    aliases: dict[str, str] | None = None,
    tool_cls: type[ToolDef] = ToolDef,
) -> ToolDef:
    """Build a ``ToolDef`` (or subclass) for ``fn`` with inferred or explicit schema."""
    validated_cap = _validate_max_output_bytes(max_output_bytes)
    if parameters is not None:
        props = parameters
        req = list(parameters.keys()) if required is None else list(required)
        defs: dict[str, Any] = {}
        param_types: dict[str, Any] = {}
    else:
        props, req, defs, param_types = infer_parameters(
            fn, skip_first=takes_context, include_defaults=include_defaults
        )
    validated_aliases = _validate_aliases(
        fn, props, takes_context=takes_context, aliases=aliases
    )
    fn_name = getattr(fn, "__name__", type(fn).__name__)
    if seed and req:
        msg = f"{fn_name}: a seeded tool can't have required parameters"
        raise ValueError(msg)
    return tool_cls(
        name=name or fn_name,
        description=description or (inspect.getdoc(fn) or fn_name),
        function=fn,
        parameters=props,
        required=req,
        defs=defs,
        requires_approval=requires_approval,
        auto_approve=auto_approve,
        revalidate_pending=revalidate_pending,
        repeat_safe=repeat_safe,
        approval_preview=approval_preview,
        takes_context=takes_context,
        seed=seed,
        param_types=param_types,
        max_output_bytes=validated_cap,
        aliases=validated_aliases,
    )


def tool(  # noqa: PLR0913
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
    """Mark a sync or async Python function as a bot-free tool.

    Usable bare (``@tool``) or with options (``@tool(description="...")``).
    Parameter JSON Schemas are inferred from type annotations including
    Pydantic ``BaseModel``, ``Enum``, ``Literal``, ``Annotated``, ``Optional``,
    ``Union``, standard collections, defaults, and docstrings.
    """

    def decorate(fn: Callable) -> Callable:
        fn.__ergo_tool__ = build_tool_def(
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
            include_defaults=True,
        )
        return fn

    return decorate(func) if func is not None else decorate


async def _await_value(awaitable: Any) -> Any:
    return await awaitable


class FunctionToolkit(Toolkit):
    """A bot-free ``Toolkit`` built from ``@tool`` / ``ToolDef`` Python callables.

    Accepts either ``ToolDef`` objects or Python callables (decorated with
    ``@tool`` / ``@bot_tool`` or plain annotated functions) and supports both
    sync and async callables.
    """

    def __init__(
        self,
        tools: Iterable[ToolDef | Callable],
        context: Any = None,
        *,
        seed: list[str] | None = None,
    ):
        resolved: list[ToolDef] = []
        for item in tools:
            if isinstance(item, ToolDef):
                resolved.append(item)
            elif callable(item):
                existing = getattr(item, "__ergo_tool__", None) or getattr(
                    item, "__bot_tool__", None
                )
                if existing is None:
                    tool(item)
                    existing = item.__ergo_tool__
                resolved.append(existing)
            else:
                msg = f"Expected ToolDef or callable, got {type(item).__name__}"
                raise TypeError(msg)
        self.tools = {t.name: t for t in resolved}
        if len(self.tools) != len(resolved):
            msg = "Duplicate tool names"
            raise ValueError(msg)
        self.context = context
        if seed is None:
            seed = [t.name for t in resolved if t.seed]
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
        cls, functions: Iterable[Callable], context: Any = None
    ) -> FunctionToolkit:
        return cls(functions, context)

    def has_tool(self, tool_name: str) -> bool:
        return tool_name in self.tools

    def requires_approval(self, tool_name: str) -> bool:
        return self.tools[tool_name].requires_approval

    def repeat_safe(self, tool_name: str) -> bool:
        t = self.tools.get(tool_name)
        return bool(t and t.repeat_safe is True and not t.requires_approval)

    def supports_pending_revalidation(self, tool_name: str) -> bool:
        t = self.tools.get(tool_name)
        return bool(
            t and t.requires_approval and t.auto_approve and t.revalidate_pending
        )

    def _plugin_revision_payload(self) -> dict | None:
        plugin = getattr(self, "plugin", None)
        if plugin is None:
            return None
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
        return {
            "name": getattr(plugin, "name", ""),
            "type": f"{plugin_cls.__module__}.{plugin_cls.__qualname__}",
            "config": getattr(plugin, "config", None),
            "sources": plugin_sources,
            "methods": plugin_methods,
        }

    def tool_revision(self, tool_name: str) -> str:
        t = self.tools.get(tool_name)
        if t is None:
            return ""
        payload = {
            "toolkit": f"{type(self).__module__}.{type(self).__qualname__}",
            "tool_name": t.name,
            "description": t.description,
            "schema": t.json_schema(),
            "requires_approval": bool(t.requires_approval),
            "repeat_safe": bool(t.repeat_safe),
            "revalidate_pending": bool(t.revalidate_pending),
            "takes_context": bool(t.takes_context),
            "fn": callable_fingerprint(t.function),
            "auto_approve": callable_fingerprint(t.auto_approve),
            "approval_preview": callable_fingerprint(t.approval_preview),
            "plugin": self._plugin_revision_payload(),
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=str
        )
        return hashlib.sha256(encoded.encode()).hexdigest()

    async def auto_approve(
        self, tool_name: str, arguments: dict, tool_id: str
    ) -> bool | AutoApproveDecision:
        t = self.tools.get(tool_name)
        if t is None or not t.requires_approval or t.auto_approve is None:
            return False
        try:
            normalized = normalize_arguments(t, arguments or {})
            reviewed = copy.deepcopy(normalized)
            if inspect.iscoroutinefunction(t.auto_approve):
                verdict = await t.auto_approve(
                    self.context, tool_name, reviewed, tool_id
                )
            else:
                verdict = await sync_to_async(t.auto_approve, thread_sensitive=True)(
                    self.context, tool_name, reviewed, tool_id
                )
                if inspect.isawaitable(verdict):
                    verdict = await verdict
            if reviewed != normalized:
                return False
            if isinstance(verdict, AutoApproveDecision):
                return verdict
            return verdict is True
        except Exception:  # noqa: BLE001 — review failures require human approval
            logger.warning("Automatic tool review failed")
            return False

    def approval_preview(
        self, tool_name: str, arguments: dict
    ) -> ApprovalPreview | None:
        t = self.tools[tool_name]
        if t.approval_preview is None:
            return None
        normalized = normalize_arguments(t, arguments or {})
        args = [self.context] if t.takes_context else []
        preview = t.approval_preview(*args, **normalized)
        return (
            preview
            if isinstance(preview, ApprovalPreview)
            else ApprovalPreview(str(preview))
        )

    def get_tools_schema(self, adapter: ToolAdapter) -> list[dict]:
        from django_ergo.conversation.adapters import OpenAIToolAdapter

        schemas = []
        for t in self.tools.values():
            if isinstance(adapter, OpenAIToolAdapter):
                schemas.append(
                    {
                        "type": "function",
                        "function": {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.json_schema(),
                        },
                    }
                )
            else:
                schemas.append(
                    {
                        "name": t.name,
                        "description": t.description,
                        "input_schema": t.json_schema(),
                    }
                )
        return schemas

    def _prepare_call(
        self, tool_name: str, arguments: dict
    ) -> tuple[ToolDef, list, dict]:
        t = self.tools.get(tool_name)
        if t is None:
            msg = f"Unknown tool: {tool_name}"
            raise ValueError(msg)
        arguments = arguments or {}
        normalized = normalize_arguments(t, arguments)
        check_arguments(t, normalized)
        coerced = _coerce_arguments(t, normalized)
        args = [self.context] if t.takes_context else []
        return t, args, coerced

    def execute_tool(self, tool_name: str, arguments: dict) -> str | ToolResult:
        t, args, coerced = self._prepare_call(tool_name, arguments)
        if inspect.iscoroutinefunction(t.function):
            raw = async_to_sync(t.function)(*args, **coerced)
        else:
            raw = t.function(*args, **coerced)
            if inspect.isawaitable(raw):
                raw = async_to_sync(_await_value)(raw)
        return _format_tool_output(raw, max_output_bytes=t.max_output_bytes)

    async def aexecute_tool(self, tool_name: str, arguments: dict) -> str | ToolResult:
        """Async-native tool execution for sync and async tool callables."""
        t, args, coerced = self._prepare_call(tool_name, arguments)
        if inspect.iscoroutinefunction(t.function):
            raw = await t.function(*args, **coerced)
        else:
            raw = await sync_to_async(t.function, thread_sensitive=True)(
                *args, **coerced
            )
            if inspect.isawaitable(raw):
                raw = await raw
        return _format_tool_output(raw, max_output_bytes=t.max_output_bytes)

    def render_overview(self) -> str:
        return ""
