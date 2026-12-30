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
    "DEFAULT_MAX_VALIDATION_RETRIES",
    "DEFAULT_TIER_MODELS",
    "MAX_VALIDATION_RETRIES",
    "Assistant",
    "AttemptKind",
    "AttemptTelemetry",
    "BotReplyAssistant",
    "FunctionToolkit",
    "MediaPart",
    "SpendCheckResult",
    "SpendContext",
    "SpendDeniedError",
    "SpendHook",
    "SpendRecord",
    "StructuredAssistant",
    "StructuredCall",
    "ToolDef",
    "UncertainTransportError",
    "get_structured_call_model",
    "is_zero_cash_mode",
    "make_async_assistant_mixin",
    "resolve_engine_spec",
    "tool",
    "zero_cash_mode",
]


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
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
