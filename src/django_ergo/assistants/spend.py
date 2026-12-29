"""Shared pluggable spend/ledger hook interface for Assistants.

Apps with external rolling spend caps (for example, a weekly dollar ceiling
across generative and structured calls) can implement ``SpendHook`` and attach
it to an ``Assistant`` without duplicating provider HTTP or pricing glue.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from dataclasses import field
from types import MappingProxyType
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol
from typing import runtime_checkable

from asgiref.sync import sync_to_async

if TYPE_CHECKING:
    from collections.abc import Mapping
    from decimal import Decimal

    from django_ergo.conversation.structured_types import AttemptTelemetry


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


@dataclass(frozen=True)
class SpendCheckResult:
    """Structured admission outcome optionally returned by ``SpendHook.before_call``.

    Returning ``SpendCheckResult(allowed=False, reason=...)`` refuses the call
    before network I/O just like raising ``SpendDeniedError``.
    """

    allowed: bool = True
    reason: str = ""
    reservation: Any = None
    code: str = "spend_denied"
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class SpendRecord:
    """Reconciled usage and cost summary for a finished assistant call."""

    kind: str
    surface: str
    model: str = ""
    ok: bool = False
    status: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: Decimal | None = None
    call_id: str = ""
    reservation: Any = None
    attempts: tuple[AttemptTelemetry, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    @classmethod
    def from_structured_result(cls, context: SpendContext, result: Any) -> SpendRecord:
        call = getattr(result, "call", None)
        attempts = tuple(getattr(result, "attempts", ()) or context.attempts or ())
        return cls(
            kind=context.kind,
            surface=context.surface,
            model=str(getattr(call, "model_name", "") or context.model or ""),
            ok=bool(getattr(result, "ok", False)),
            status=str(getattr(call, "status", "") or ""),
            input_tokens=int(getattr(call, "input_tokens", 0) or 0),
            output_tokens=int(getattr(call, "output_tokens", 0) or 0),
            cache_creation_input_tokens=int(
                getattr(call, "cache_creation_input_tokens", 0) or 0
            ),
            cache_read_input_tokens=int(
                getattr(call, "cache_read_input_tokens", 0) or 0
            ),
            reasoning_tokens=int(getattr(call, "reasoning_tokens", 0) or 0),
            cost_usd=getattr(call, "cost_usd", None),
            call_id=str(getattr(call, "pk", "") or ""),
            reservation=context.reservation,
            attempts=attempts,
            metadata=MappingProxyType(dict(context.metadata)),
        )


@dataclass
class SpendContext:
    """Context passed through ``before_call`` -> ``after_call`` / ``on_error`` / ``on_uncertain_error``."""

    kind: str
    surface: str
    model: str = ""
    user: Any = None
    estimated_cost_usd: Decimal | None = None
    rubric_hash: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    reservation: Any = None
    record: SpendRecord | None = None
    attempts: tuple[AttemptTelemetry, ...] = ()


def apply_before_call_result(context: SpendContext, outcome: Any) -> None:
    """Apply ``SpendHook.before_call``'s return value to ``context``.

    Handles ``SpendCheckResult`` (raising ``SpendDeniedError`` when denied)
    as well as opaque reservation tokens returned directly by simple hooks.
    """
    if isinstance(outcome, SpendCheckResult):
        if not outcome.allowed:
            raise SpendDeniedError(
                outcome.reason or "Spend cap denied this call",
                code=outcome.code,
                metadata=outcome.metadata,
            )
        context.reservation = (
            outcome.reservation if outcome.reservation is not None else outcome
        )
        return
    context.reservation = outcome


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

    def on_uncertain_error(self, context: SpendContext, error: BaseException) -> Any:
        """Optional: handle ``UncertainTransportError`` where provider execution/billing
        is uncertain. If not implemented on a hook, falls back to ``on_error``."""
        return self.on_error(context, error)


def invoke_sync_uncertain_error_hook(
    hook: Any, context: SpendContext, error: BaseException
) -> Any:
    """Invoke ``on_uncertain_error`` if defined on ``hook``, else fall back to ``on_error``."""
    if getattr(hook, "on_uncertain_error", None) is not None:
        return invoke_sync_hook(hook, "on_uncertain_error", context, error)
    return invoke_sync_hook(hook, "on_error", context, error)


async def invoke_async_uncertain_error_hook(
    hook: Any, context: SpendContext, error: BaseException
) -> Any:
    """Invoke ``on_uncertain_error`` (sync or async) if defined on ``hook``, else ``on_error``."""
    if getattr(hook, "on_uncertain_error", None) is not None:
        return await invoke_async_hook(hook, "on_uncertain_error", context, error)
    return await invoke_async_hook(hook, "on_error", context, error)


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
