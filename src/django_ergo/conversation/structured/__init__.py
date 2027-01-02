# ruff: noqa: F401, E402, TC001

"""Structured calls: a request in, a validated response out.

A structured call sends a prompt, lets the model use tools, and ends with a
validated response. Every call is a ``StructuredCall`` row with a ``kind``.

- **Standalone** (no session): the tool loop runs in memory and is stored on
  the row as ``transcript``. ``revise_structured_call(call, "fix X")``
  replays that transcript plus the correction as a new call whose
  ``parent`` is the original.
- **In a session**: pass ``session=``. The call becomes one turn of that
  conversation. Its messages go into the session like any chat turn, the
  row records their span, and the response is added as the turn's final
  assistant message so later chat turns, history tools and context
  builders see it. Sessions can mix structured calls and ordinary chat.

Usage::

    class Plan(BaseModel):
        title: str
        steps: list[str]

    spec = StructuredCallSpec(
        kind="planner",
        system_prompt="Plan the work.",
        response_model=Plan,
        toolkits=[my_toolkit],
    )
    result = await run_structured_call(spec, "Plan X", user=user)
    result.parsed  # Plan(...)
    fixed = await revise_structured_call(spec, result.call, "Drop step 3")

    # As a turn of an existing conversation:
    result = await run_structured_call(spec, "Plan it", session=session)

Response modes:

- ``response_model`` (a Pydantic model): the model gets a ``submit_output``
  tool whose input schema is the model's JSON schema. Validation errors go
  back to the model as tool errors so it can fix them.
- ``output_parser`` (a callable on the final text, ``json.loads`` by default):
  the final assistant text is parsed; a parse failure is sent back as a
  correction message.

Turn control: pass ``control=`` (anything with an async ``check()`` returning
a ``TurnSignal``) to steer or stop a call while it runs. The loop checks it
before every model call, so after a tool step's results are in::

    class Inbox:
        async def check(self) -> TurnSignal:
            if user_pressed_stop():
                return TurnSignal(stop=True)
            return TurnSignal(messages=[SteeringMessage(t) for t in new_messages()])

    result = await run_structured_call(spec, "Plan it", session=session, control=Inbox())

- ``messages`` go into the call as ordinary user messages (with any
  attachments), so the model sees them on its next step and they stay in the
  history like any other message.
- ``stop`` ends the call with status ``stopped``. A tool that is already
  running finishes first; the call stops at the next step.

Automatic approval: a tool that requires approval asks its toolkit's
``auto_approve`` first. A True answer runs it without pausing, but only if
the control has nothing waiting: a message or stop that arrived during the
review (``check()``), or right before the tool starts (``pending()``), means
the request changed. The call's remaining tool calls then get "not run"
results, before the messages go into the history, and the model decides
again.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import logging
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol
from typing import get_args
from typing import get_origin

from asgiref.sync import sync_to_async
from django.apps import apps
from django.db import transaction
from django.utils import timezone
from pydantic import BaseModel
from pydantic import ValidationError

from django_ergo.conversation.adapters import ClaudeToolAdapter
from django_ergo.conversation.adapters import OpenAIToolAdapter
from django_ergo.conversation.budget import ERROR_CATEGORY as BUDGET_ERROR_CATEGORY
from django_ergo.conversation.budget import AllowlistToolkit
from django_ergo.conversation.budget import BudgetExceeded
from django_ergo.conversation.budget import BudgetMeter
from django_ergo.conversation.budget import TurnBudget
from django_ergo.conversation.budget import budgeted
from django_ergo.conversation.budget import current_meter
from django_ergo.conversation.compaction import maybe_compact
from django_ergo.conversation.engine import SeededToolCall
from django_ergo.conversation.engine import automatic_request_retries
from django_ergo.conversation.identity import system_identity
from django_ergo.conversation.images import is_ref
from django_ergo.conversation.images import prepare_messages
from django_ergo.conversation.images import storable_ref
from django_ergo.conversation.messages import OUTPUT_ACCEPTED
from django_ergo.conversation.messages import anext_sequence
from django_ergo.conversation.messages import text_to_tool_use
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import MessageBlock
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.runner import PendingApproval
from django_ergo.conversation.runtime import EngineSpec
from django_ergo.conversation.runtime import build_engine
from django_ergo.conversation.runtime import get_default_engine_spec
from django_ergo.conversation.structured_types import AttemptKind
from django_ergo.conversation.structured_types import AttemptTelemetry
from django_ergo.conversation.structured_types import MediaPart
from django_ergo.conversation.structured_types import UncertainTransportError
from django_ergo.conversation.structured_types import extract_status_code
from django_ergo.conversation.structured_types import is_uncertain_transport_error
from django_ergo.conversation.structured_types import validate_thinking_budget
from django_ergo.conversation.structured_types import validate_thinking_level
from django_ergo.conversation.tool_dispatch import collect_toolkit_schemas
from django_ergo.conversation.tool_dispatch import current_tool_use_id
from django_ergo.conversation.tool_dispatch import dispatch_tool
from django_ergo.conversation.tool_dispatch import dispatch_tool_once
from django_ergo.conversation.tool_dispatch import find_toolkit
from django_ergo.conversation.tool_dispatch import record_kb_usage
from django_ergo.conversation.tool_dispatch import requires_approval
from django_ergo.conversation.tool_results import budget_chars
from django_ergo.conversation.tool_results import trim_tool_results
from django_ergo.conversation.toolkit import ApprovalPreview
from django_ergo.conversation.toolkit import AutoApproveDecision
from django_ergo.conversation.toolkit import Toolkit
from django_ergo.conversation.toolkit import approval_decision
from django_ergo.conversation.toolkit import approval_pending_digest
from django_ergo.conversation.toolkit import authenticated_approval_batch
from django_ergo.conversation.toolkit import auto_approved
from django_ergo.pricing import add_request_cost
from django_ergo.signals import structured_call_finished
from django_ergo.signals import structured_call_started

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Sequence

    from django_ergo.conversation.adapters import ToolAdapter
    from django_ergo.conversation.attachments import Attachment
    from django_ergo.conversation.context import ContextBuilder
    from django_ergo.conversation.engine import Engine
    from django_ergo.conversation.engine import EngineResponse


logger = logging.getLogger("django_ergo.conversation.structured")
log = logger
DEFAULT_OUTPUT_TOOL = "submit_output"

MAX_VALIDATION_RETRIES = 10

RETRY_DELAYS = (1, 2, 4)

MAX_ERROR_CHARS = 4000

STOPPED_NOTICE = "Stopped by the user"

_TRANSIENT_ERRORS = {
    "APIConnectionError",
    "APITimeoutError",
    "InternalServerError",
    "OverloadedError",
    "ConnectError",
}

_ERROR_CATEGORIES = {
    "AuthenticationError": "auth",
    "PermissionDeniedError": "auth",
    "APIConnectionError": "network",
    "APITimeoutError": "network",
    "RateLimitError": "network",
    "ConnectError": "network",
    "ReadTimeout": "uncertain_transport",
    "UncertainTransportError": "uncertain_transport",
    "BadRequestError": "model",
    "InternalServerError": "model",
    "OverloadedError": "model",
    "UnprocessableEntityError": "model",
}

_MAX_TOKENS_STOPS = {"max_tokens", "length"}

_REFUSAL_STOPS = {"refusal", "content_filter"}

REFUSAL_ERROR = "The model declined to continue (refusal"

_TRUNCATED_TOOL_CALL = (
    "Not run: your reply hit the output token limit before this tool call's "
    "arguments were complete. Nothing happened. Retry with smaller arguments, "
    "for example by splitting a large file or text across several calls."
)

_INVALID_TOOL_ARGUMENTS = (
    "Not run: this tool call's arguments weren't a valid JSON object. Nothing "
    "happened. Retry the call with valid JSON arguments; if they are long, "
    "split the work across several smaller calls."
)

_NOT_RUN = "Not run: the request changed or was stopped before this tool call started."

_REVOKED = object()

USAGE_FIELDS = [
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "reasoning_tokens",
    "model_name",
    "cost_usd",
    "metadata",
    "updated_at",
]

_BUDGET_NOT_RUN = (
    "Not run: the request budget was reached before this tool call could run. "
    "Nothing happened."
)

MIN_SOFT_BUDGET_TURNS = 5

current_call: ContextVar[StructuredCall | None] = ContextVar(
    "ergo_current_structured_call", default=None
)

_TOKEN_FIELDS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cache_write": "cache_creation_input_tokens",
    "cache_read": "cache_read_input_tokens",
    "reasoning": "reasoning_tokens",
}

_NON_TEXT_BLOCK_TYPES = frozenset(
    {
        "image",
        "image_url",
        "image_ref",
        "media_part",
        "document",
        "file",
        "input_audio",
        "audio",
        "video",
        "binary",
        "thinking",
        "redacted_thinking",
    }
)

_TOOL_CALL_BLOCK_TYPES = frozenset(
    {"tool_use", "tool_call", "function_call", "function"}
)

_TEXT_BLOCK_TYPES = frozenset({None, "message", "text", "input_text", "output_text"})

from ._facade import initialize_annotations as _initialize_annotations
from .approval import _append_delegate_result_once
from .approval import _claim_pending_review
from .approval import _current_pending_review
from .approval import _delegate_approval_expired
from .approval import _delegate_tool_revision_matches
from .approval import _mark_delegate_continuation
from .approval import _persist_delegate_result_marker
from .calls import _seed_initial_call
from .calls import run_structured_call
from .completion import _accept
from .completion import _engine
from .completion import _session_engine
from .completion import _take_text_answer
from .context import _append_nonempty_str
from .context import _collect_dict_text_values
from .context import _collect_nested_text_fields
from .context import _collect_text_values
from .context import _collect_tool_call_names
from .context import _extra_system
from .context import _prune_compacted_skills
from .context import _resolve_session_pre_seeds
from .context import _session_people
from .context import _should_skip_delegated_compaction
from .delegation import _delegated
from .delegation import _delegated_or_fallback
from .execution import _run_loop
from .lifecycle import _blocking_attention_payload
from .lifecycle import _call_bot_name
from .lifecycle import _lifecycle_approvals
from .lifecycle import _lifecycle_thread_turn
from .lifecycle import _observed
from .lifecycle import _scoped_max_tokens
from .lifecycle import _scoped_thinking
from .loop import _loop
from .loop import _loop_inner
from .preparation import _error_category
from .preparation import _is_retryable_rate_limit
from .preparation import _is_transient
from .preparation import _media_to_attachments
from .preparation import _normalize_message_and_media
from .preparation import _policy_refusal
from .preparation import _record_tools
from .preparation import _run_pre_seeds
from .preparation import _with_retry
from .recovery import _delegated_recovery_evidence
from .recovery import _fail_delegated_in_progress
from .recovery import recover_delegated_approval
from .results import _budget_stop
from .results import _fail
from .results import _response_text
from .results import _save_usage
from .results import _stop
from .results import _storable
from .results import _strip_bytes
from .results import _wrap_up_note
from .results import soft_budget_threshold
from .results import soft_budget_warning
from .resume import resume_structured_call
from .revision import render_call
from .revision import revise_structured_call
from .run import _Run
from .transcripts import _MemoryTranscript
from .transcripts import _SessionTranscript
from .types import PreSeedCall
from .types import SteeringMessage
from .types import StructuredCallError
from .types import StructuredCallResult
from .types import StructuredCallSpec
from .types import StructuredOutputToolkit
from .types import TurnControl
from .types import TurnSignal
from .types import _decode_json_fields
from .types import _submit_nudge
from .types import _wants_container

_initialize_annotations()
del _initialize_annotations
