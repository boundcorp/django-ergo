"""First-class Google Decisions API (``gemini-decision-2``) library for django-ergo."""

from __future__ import annotations

from django_ergo.assistants.spend import SpendContext
from django_ergo.assistants.spend import SpendDeniedError
from django_ergo.assistants.spend import SpendHook
from django_ergo.decisions.assistant import DecisionAssistant
from django_ergo.decisions.assistant import DecisionSpec
from django_ergo.decisions.assistant import arun_decision_call
from django_ergo.decisions.assistant import run_decision_call
from django_ergo.decisions.client import FakeDecisionClient
from django_ergo.decisions.client import GeminiDecision2Client
from django_ergo.decisions.client import StubDecisionClient
from django_ergo.decisions.client import estimate_decision_cost
from django_ergo.decisions.client import resolve_decisions_api_key
from django_ergo.decisions.client import validate_decisions_endpoint
from django_ergo.decisions.constants import DECISIONS_ALLOWED_HOST
from django_ergo.decisions.constants import DECISIONS_ALLOWED_PATH
from django_ergo.decisions.constants import DECISIONS_API_URL
from django_ergo.decisions.constants import DECISIONS_PRICE_PER_MILLION_INPUT_TOKENS_USD
from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
from django_ergo.decisions.constants import DEFAULT_TIMEOUT_SECONDS
from django_ergo.decisions.constants import MAX_AUDIO_BYTES
from django_ergo.decisions.constants import MAX_CHOICE_OPTION_CHARS
from django_ergo.decisions.constants import MAX_CHOICE_OPTION_UTF8_BYTES
from django_ergo.decisions.constants import MAX_CRITERIA_COUNT
from django_ergo.decisions.constants import MAX_IMAGE_BYTES
from django_ergo.decisions.constants import MAX_QUESTIONS_PER_REQUEST
from django_ergo.decisions.constants import MAX_TOTAL_IMAGE_BYTES
from django_ergo.decisions.constants import MAX_VIDEO_BYTES
from django_ergo.decisions.constants import MIN_CRITERIA_COUNT
from django_ergo.decisions.constants import VALID_AUDIO_MIME_TYPES
from django_ergo.decisions.constants import VALID_IMAGE_MIME_TYPES
from django_ergo.decisions.constants import VALID_IMAGE_RESOLUTIONS
from django_ergo.decisions.constants import VALID_VIDEO_MIME_TYPES
from django_ergo.decisions.types import BinaryAnswer
from django_ergo.decisions.types import BinaryQuestion
from django_ergo.decisions.types import ChoiceAnswer
from django_ergo.decisions.types import ChoiceQuestion
from django_ergo.decisions.types import DecisionAnswer
from django_ergo.decisions.types import DecisionAudioInput
from django_ergo.decisions.types import DecisionErrorCode
from django_ergo.decisions.types import DecisionImageInput
from django_ergo.decisions.types import DecisionInput
from django_ergo.decisions.types import DecisionInputBlock
from django_ergo.decisions.types import DecisionQuestion
from django_ergo.decisions.types import DecisionResult
from django_ergo.decisions.types import DecisionTextInput
from django_ergo.decisions.types import DecisionVideoInput
from django_ergo.decisions.types import NoulAnswer
from django_ergo.decisions.types import NoulQuestion
from django_ergo.decisions.types import ScoreAnswer
from django_ergo.decisions.types import ScoreQuestion
from django_ergo.decisions.types import compute_rubric_hash

__all__ = [
    "DECISIONS_ALLOWED_HOST",
    "DECISIONS_ALLOWED_PATH",
    "DECISIONS_API_URL",
    "DECISIONS_PRICE_PER_MILLION_INPUT_TOKENS_USD",
    "DEFAULT_DECISIONS_MODEL",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_AUDIO_BYTES",
    "MAX_CHOICE_OPTION_CHARS",
    "MAX_CHOICE_OPTION_UTF8_BYTES",
    "MAX_CRITERIA_COUNT",
    "MAX_IMAGE_BYTES",
    "MAX_QUESTIONS_PER_REQUEST",
    "MAX_TOTAL_IMAGE_BYTES",
    "MAX_VIDEO_BYTES",
    "MIN_CRITERIA_COUNT",
    "VALID_AUDIO_MIME_TYPES",
    "VALID_IMAGE_MIME_TYPES",
    "VALID_IMAGE_RESOLUTIONS",
    "VALID_VIDEO_MIME_TYPES",
    "BinaryAnswer",
    "BinaryQuestion",
    "ChoiceAnswer",
    "ChoiceQuestion",
    "DecisionAnswer",
    "DecisionAssistant",
    "DecisionAudioInput",
    "DecisionCall",
    "DecisionErrorCode",
    "DecisionImageInput",
    "DecisionInput",
    "DecisionInputBlock",
    "DecisionQuestion",
    "DecisionResult",
    "DecisionSpec",
    "DecisionTextInput",
    "DecisionVideoInput",
    "FakeDecisionClient",
    "GeminiDecision2Client",
    "NoulAnswer",
    "NoulQuestion",
    "ScoreAnswer",
    "ScoreQuestion",
    "SpendContext",
    "SpendDeniedError",
    "SpendHook",
    "StubDecisionClient",
    "arun_decision_call",
    "compute_rubric_hash",
    "estimate_decision_cost",
    "resolve_decisions_api_key",
    "run_decision_call",
    "validate_decisions_endpoint",
]


def __getattr__(name: str):
    if name == "DecisionCall":
        from django_ergo.decisions.models import DecisionCall

        return DecisionCall
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
