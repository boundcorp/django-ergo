"""Toolkit protocol — base class for all scoped tool bundles."""

from __future__ import annotations

import hashlib
import json
from abc import ABC
from abc import abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass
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


def callable_fingerprint(fn) -> dict:
    """Deterministic implementation fingerprint for a callable across reloads."""
    if fn is None:
        return {}
    target = getattr(fn, "__wrapped__", fn)
    code = getattr(target, "__code__", None)
    data = {
        "module": getattr(target, "__module__", ""),
        "qualname": getattr(target, "__qualname__", type(target).__qualname__),
    }
    if code is not None:
        data["code"] = _code_fingerprint(code)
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
