"""Shared pluggable spend/ledger hook interface for Assistant and DecisionAssistant.

Apps with external rolling spend caps (for example, a weekly dollar ceiling
across both generative and Decisions API calls) can implement ``SpendHook``
and attach it to an ``Assistant``, ``DecisionAssistant``, or ``DecisionSpec``
without duplicating provider HTTP or pricing glue.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol
from typing import runtime_checkable

from asgiref.sync import sync_to_async

if TYPE_CHECKING:
    from collections.abc import Mapping
    from decimal import Decimal


class SpendDeniedError(RuntimeError):
    """Raised by ``SpendHook.before_call`` to refuse a call before network I/O."""

    def __init__(
        self,
        reason: str = "Spend cap denied this call",
        *,
        code: str = "spend_denied",
        metadata: Mapping[str, Any] | None = None,
    ):
        super().__init__(reason)
        self.reason = reason
        self.code = code
        self.metadata = dict(metadata or {})


@dataclass
class SpendContext:
    """Context passed through ``before_call`` -> ``after_call`` / ``on_error``."""

    kind: str
    surface: str
    model: str = ""
    user: Any = None
    estimated_cost_usd: Decimal | None = None
    rubric_hash: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    reservation: Any = None


@runtime_checkable
class SpendHook(Protocol):
    """Pluggable admission and reconciliation hook for model calls.

    Hook methods may be synchronous or ``async def``. Sync call paths require
    synchronous hook methods; async call paths await coroutines directly and
    run synchronous hooks via ``sync_to_async(thread_sensitive=True)`` so Django
    ORM queries inside hooks work cleanly.
    """

    def before_call(self, context: SpendContext) -> Any:
        """Return an optional admission/reservation token, or raise SpendDeniedError."""
        ...

    def after_call(self, context: SpendContext, result: Any) -> Any:
        """Record or reconcile actual usage and cost after the call completes."""
        ...

    def on_error(self, context: SpendContext, error: BaseException) -> Any:
        """Release or reconcile a reservation if the call raises unexpectedly."""
        ...


def invoke_sync_hook(hook: Any, method_name: str, *args: Any) -> Any:
    """Invoke a SpendHook method synchronously; reject coroutine methods."""
    fn = getattr(hook, method_name, None)
    if fn is None:
        return None
    if inspect.iscoroutinefunction(fn):
        msg = (
            f"SpendHook.{method_name}() is async and cannot be called from a "
            "synchronous call path; use the async arun()/arun_decision_call() API."
        )
        raise TypeError(msg)
    result = fn(*args)
    if inspect.isawaitable(result):
        close = getattr(result, "close", None)
        if callable(close):
            close()
        msg = (
            f"SpendHook.{method_name}() returned an awaitable in a synchronous "
            "call path; use the async arun()/arun_decision_call() API."
        )
        raise TypeError(msg)
    return result


async def invoke_async_hook(hook: Any, method_name: str, *args: Any) -> Any:
    """Invoke a SpendHook method (sync or async) from an async call path."""
    fn = getattr(hook, method_name, None)
    if fn is None:
        return None
    if inspect.iscoroutinefunction(fn):
        return await fn(*args)
    result = await sync_to_async(fn, thread_sensitive=True)(*args)
    if inspect.isawaitable(result):
        return await result
    return result
