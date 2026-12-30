"""First-class Google Decisions API (``gemini-decision-2``) library for django-ergo."""

from __future__ import annotations

from django_ergo.assistants.spend import SpendContext
from django_ergo.assistants.spend import SpendDeniedError
from django_ergo.assistants.spend import SpendHook
from django_ergo.decisions.assistant import DecisionAssistant
from django_ergo.decisions.assistant import DecisionSpec
from django_ergo.decisions.assistant import arun_decision_call
from django_ergo.decisions.assistant import run_decision_call
from django_ergo.decisions.assistant import run_decision_call_sync
from django_ergo.decisions.client import FakeDecisionClient
from django_ergo.decisions.client import GeminiDecision2Client
from django_ergo.decisions.client import StubDecisionClient
from django_ergo.decisions.client import estimate_decision_cost
from django_ergo.decisions.client import resolve_decisions_api_key
from django_ergo.decisions.client import validate_decisions_endpoint
from django_ergo.decisions.constants import AUDIO_TOKEN_UPPER_BOUND
from django_ergo.decisions.constants import DECISIONS_ALLOWED_HOST
from django_ergo.decisions.constants import DECISIONS_ALLOWED_PATH
from django_ergo.decisions.constants import DECISIONS_API_URL
from django_ergo.decisions.constants import DECISIONS_PRICE_PER_MILLION_INPUT_TOKENS_USD
from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
from django_ergo.decisions.constants import DEFAULT_MAX_QUESTIONS_PER_BATCH
from django_ergo.decisions.constants import DEFAULT_TIMEOUT_SECONDS
from django_ergo.decisions.constants import IMAGE_TOKEN_UPPER_BOUND
from django_ergo.decisions.constants import MAX_AUDIO_BYTES
from django_ergo.decisions.constants import MAX_CHOICE_OPTION_CHARS
from django_ergo.decisions.constants import MAX_CHOICE_OPTION_UTF8_BYTES
from django_ergo.decisions.constants import MAX_CRITERIA_COUNT
from django_ergo.decisions.constants import MAX_IMAGE_BYTES
from django_ergo.decisions.constants import MAX_QUESTIONS_PER_REQUEST
from django_ergo.decisions.constants import MAX_TOTAL_IMAGE_BYTES
from django_ergo.decisions.constants import MAX_VIDEO_BYTES
from django_ergo.decisions.constants import MIN_CRITERIA_COUNT
from django_ergo.decisions.constants import TEXT_TOKEN_UPPER_BOUND
from django_ergo.decisions.constants import VALID_AUDIO_MIME_TYPES
from django_ergo.decisions.constants import VALID_IMAGE_MIME_TYPES
from django_ergo.decisions.constants import VALID_IMAGE_RESOLUTIONS
from django_ergo.decisions.constants import VALID_VIDEO_MIME_TYPES
from django_ergo.decisions.constants import VIDEO_TOKEN_UPPER_BOUND
from django_ergo.decisions.ranking import Candidate
from django_ergo.decisions.ranking import RankedCandidate
from django_ergo.decisions.ranking import RankingResult
from django_ergo.decisions.ranking import arank_candidates
from django_ergo.decisions.ranking import rank_candidates
from django_ergo.decisions.ranking import rank_candidates_sync
from django_ergo.decisions.requests import compute_request_fingerprint
from django_ergo.decisions.requests import estimate_worst_case_cost_usd
from django_ergo.decisions.requests import estimate_worst_case_input_tokens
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
from django_ergo.decisions.types import DecisionURIInput
from django_ergo.decisions.types import DecisionVideoInput
from django_ergo.decisions.types import NoulAnswer
from django_ergo.decisions.types import NoulQuestion
from django_ergo.decisions.types import ScoreAnswer
from django_ergo.decisions.types import ScoreQuestion
from django_ergo.decisions.types import compute_rubric_hash
from django_ergo.decisions.worker_liveness import WORKER_LIVENESS_DONE_UNREPORTED
from django_ergo.decisions.worker_liveness import WORKER_LIVENESS_ENV_BROKEN
from django_ergo.decisions.worker_liveness import WORKER_LIVENESS_PROGRESSING
from django_ergo.decisions.worker_liveness import WORKER_LIVENESS_STATES
from django_ergo.decisions.worker_liveness import WORKER_LIVENESS_STUCK_LOOP
from django_ergo.decisions.worker_liveness import WORKER_LIVENESS_WAITING_PROMPT
from django_ergo.decisions.worker_liveness import WorkerLivenessClassifierDecision
from django_ergo.decisions.worker_liveness import WorkerLivenessResult
from django_ergo.decisions.worker_liveness import bound_terminal_lines
from django_ergo.decisions.worker_liveness import format_worker_liveness_input

__all__ = [
    "AUDIO_TOKEN_UPPER_BOUND",
    "DECISIONS_ALLOWED_HOST",
    "DECISIONS_ALLOWED_PATH",
    "DECISIONS_API_URL",
    "DECISIONS_PRICE_PER_MILLION_INPUT_TOKENS_USD",
    "DEFAULT_DECISIONS_MODEL",
    "DEFAULT_MAX_QUESTIONS_PER_BATCH",
    "DEFAULT_TIMEOUT_SECONDS",
    "IMAGE_TOKEN_UPPER_BOUND",
    "MAX_AUDIO_BYTES",
    "MAX_CHOICE_OPTION_CHARS",
    "MAX_CHOICE_OPTION_UTF8_BYTES",
    "MAX_CRITERIA_COUNT",
    "MAX_IMAGE_BYTES",
    "MAX_QUESTIONS_PER_REQUEST",
    "MAX_TOTAL_IMAGE_BYTES",
    "MAX_VIDEO_BYTES",
    "MIN_CRITERIA_COUNT",
    "TEXT_TOKEN_UPPER_BOUND",
    "VALID_AUDIO_MIME_TYPES",
    "VALID_IMAGE_MIME_TYPES",
    "VALID_IMAGE_RESOLUTIONS",
    "VALID_VIDEO_MIME_TYPES",
    "VIDEO_TOKEN_UPPER_BOUND",
    "WORKER_LIVENESS_DONE_UNREPORTED",
    "WORKER_LIVENESS_ENV_BROKEN",
    "WORKER_LIVENESS_PROGRESSING",
    "WORKER_LIVENESS_STATES",
    "WORKER_LIVENESS_STUCK_LOOP",
    "WORKER_LIVENESS_WAITING_PROMPT",
    "BinaryAnswer",
    "BinaryQuestion",
    "Candidate",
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
    "DecisionURIInput",
    "DecisionVideoInput",
    "FakeDecisionClient",
    "GeminiDecision2Client",
    "NoulAnswer",
    "NoulQuestion",
    "RankedCandidate",
    "RankingResult",
    "ScoreAnswer",
    "ScoreQuestion",
    "SpendContext",
    "SpendDeniedError",
    "SpendHook",
    "StubDecisionClient",
    "WorkerLivenessClassifierDecision",
    "WorkerLivenessResult",
    "arank_candidates",
    "arun_decision_call",
    "bound_terminal_lines",
    "compute_request_fingerprint",
    "compute_rubric_hash",
    "estimate_decision_cost",
    "estimate_worst_case_cost_usd",
    "estimate_worst_case_input_tokens",
    "format_worker_liveness_input",
    "rank_candidates",
    "rank_candidates_sync",
    "resolve_decisions_api_key",
    "run_decision_call",
    "run_decision_call_sync",
    "validate_decisions_endpoint",
]


def __getattr__(name: str):
    if name == "DecisionCall":
        from django_ergo.decisions.models import DecisionCall

        return DecisionCall
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
