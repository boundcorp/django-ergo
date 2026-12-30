"""Declarative ``Assistant`` / ``StructuredAssistant`` package."""

from __future__ import annotations

from django_ergo.assistants.assistant import DEFAULT_MAX_VALIDATION_RETRIES
from django_ergo.assistants.assistant import DEFAULT_TIER_MODELS
from django_ergo.assistants.assistant import MAX_VALIDATION_RETRIES
from django_ergo.assistants.assistant import Assistant
from django_ergo.assistants.assistant import StructuredAssistant
from django_ergo.assistants.assistant import resolve_engine_spec
from django_ergo.assistants.spend import SpendCheckResult
from django_ergo.assistants.spend import SpendContext
from django_ergo.assistants.spend import SpendDeniedError
from django_ergo.assistants.spend import SpendHook
from django_ergo.assistants.spend import SpendRecord
from django_ergo.conversation.spend_guard import is_zero_cash_mode
from django_ergo.conversation.spend_guard import zero_cash_mode
from django_ergo.conversation.structured_types import AttemptKind
from django_ergo.conversation.structured_types import AttemptTelemetry
from django_ergo.conversation.structured_types import MediaPart
from django_ergo.conversation.structured_types import UncertainTransportError
from django_ergo.conversation.toolkit import FunctionToolkit
from django_ergo.conversation.toolkit import ToolDef
from django_ergo.conversation.toolkit import tool

__all__ = [
    "DEFAULT_BATCH_DISCOUNT",
    "DEFAULT_MAX_VALIDATION_RETRIES",
    "DEFAULT_POLL_COUNTDOWN_SECONDS",
    "DEFAULT_TIER_MODELS",
    "MAX_VALIDATION_RETRIES",
    "AnthropicBatchAdapter",
    "Assistant",
    "AttemptKind",
    "AttemptTelemetry",
    "BatchChunkContinuation",
    "BatchChunkResult",
    "BatchItem",
    "BatchItemResult",
    "BatchRunResult",
    "BatchState",
    "BatchStatus",
    "BatchSubmission",
    "BotReplyAssistant",
    "FakeBatchClient",
    "FunctionToolkit",
    "GeminiBatchAdapter",
    "MediaPart",
    "OpenAIBatchAdapter",
    "ProviderBatchAuthError",
    "ProviderBatchClient",
    "ProviderBatchError",
    "ProviderBatchRouter",
    "SQLiteSettlementStore",
    "SpendCheckResult",
    "SpendContext",
    "SpendDeniedError",
    "SpendHook",
    "SpendRecord",
    "StructuredAssistant",
    "StructuredCall",
    "TieredBatchFunnel",
    "TieredFunnelItemResult",
    "TieredFunnelResult",
    "ToolDef",
    "UncertainTransportError",
    "apoll_provider_batch_step",
    "arun_batch",
    "arun_batch_chunk",
    "arun_batch_continuation",
    "get_provider_batch_client",
    "get_structured_call_model",
    "is_zero_cash_mode",
    "make_async_assistant_mixin",
    "normalize_batch_items",
    "poll_provider_batch_step",
    "record_provider_batch_cost",
    "resolve_engine_spec",
    "run_batch",
    "run_batch_chunk",
    "run_batch_continuation",
    "tool",
    "zero_cash_mode",
]

_LAZY_BATCH_EXPORTS = frozenset(
    {
        "BatchChunkContinuation",
        "BatchChunkResult",
        "BatchItem",
        "BatchItemResult",
        "BatchRunResult",
        "TieredBatchFunnel",
        "TieredFunnelItemResult",
        "TieredFunnelResult",
        "arun_batch",
        "arun_batch_chunk",
        "arun_batch_continuation",
        "normalize_batch_items",
        "run_batch",
        "run_batch_chunk",
        "run_batch_continuation",
    }
)

_LAZY_PROVIDER_BATCH_EXPORTS = frozenset(
    {
        "DEFAULT_BATCH_DISCOUNT",
        "DEFAULT_POLL_COUNTDOWN_SECONDS",
        "AnthropicBatchAdapter",
        "BatchState",
        "BatchStatus",
        "BatchSubmission",
        "FakeBatchClient",
        "GeminiBatchAdapter",
        "OpenAIBatchAdapter",
        "ProviderBatchAuthError",
        "ProviderBatchClient",
        "ProviderBatchError",
        "ProviderBatchRouter",
        "SQLiteSettlementStore",
        "apoll_provider_batch_step",
        "get_provider_batch_client",
        "poll_provider_batch_step",
        "record_provider_batch_cost",
    }
)


def __getattr__(name: str):
    if name in {"StructuredCall", "get_structured_call_model"}:
        from django_ergo.assistants.persistence import get_structured_call_model

        return (
            get_structured_call_model()
            if name == "StructuredCall"
            else get_structured_call_model
        )
    if name == "BotReplyAssistant":
        from django_ergo.assistants.bot_reply import BotReplyAssistant

        return BotReplyAssistant
    if name == "make_async_assistant_mixin":
        from django_ergo.assistants.async_task import make_async_assistant_mixin

        return make_async_assistant_mixin
    if name in _LAZY_BATCH_EXPORTS:
        from django_ergo.assistants import batch

        return getattr(batch, name)
    if name in _LAZY_PROVIDER_BATCH_EXPORTS:
        from django_ergo.assistants import provider_batch

        return getattr(provider_batch, name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
