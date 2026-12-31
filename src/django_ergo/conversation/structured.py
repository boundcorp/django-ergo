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

log = logging.getLogger(__name__)

DEFAULT_OUTPUT_TOOL = "submit_output"
MAX_VALIDATION_RETRIES = 10
# Seconds to wait before each retry of a transient API failure.
RETRY_DELAYS = (1, 2, 4)
MAX_ERROR_CHARS = 4000
STOPPED_NOTICE = "Stopped by the user"

# Matched against exception class names (and their bases) so neither SDK
# has to be importable.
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
# A provider's safety system declined the request (Claude's ``refusal``,
# OpenAI's ``content_filter``). Asking again gets the same answer.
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
# A tool call's result when the request changed (a message or stop) after the
# call was approved automatically and before it ran.
_NOT_RUN = "Not run: the request changed or was stopped before this tool call started."
# What ``_Run.run_tool`` returns when its fence kept the tool from starting.
_REVOKED = object()


def _submit_nudge(tool_name: str, events) -> str:
    """Ask for the output tool after a plain-text answer, keeping that answer.

    Without the text, models often resubmit an earlier turn's answer. An
    empty response isn't an answer: asking for a "final answer" there makes
    the model give up on work it was in the middle of, so it is asked to
    carry on instead.
    """
    text = "".join(e.text for e in events if e.event_type == "text" and e.text)
    text = text.strip()
    if not text:
        return (
            "Your last response was empty. Carry on with the latest message: "
            f"use your tools for any work that's left, then call {tool_name} "
            "when you're done."
        )
    return (
        f"Your last message was plain text, which isn't delivered. Call the "
        f"{tool_name} tool now with that answer to the latest message (not an "
        f"earlier one). Your plain text was:\n\n{text[:4000]}"
    )


class StructuredCallError(RuntimeError):
    """Raised for misuse (bad spec, revising across engines), not model failures.

    Model and tool failures are recorded on the StructuredCall row.
    """


@dataclass
class PreSeedCall:
    """A tool call run by the server and written into history before the first model call.

    The model sees the result as if it had called the tool itself. A handler
    that raises is logged and skipped.
    """

    tool_name: str
    tool_input: dict
    handler: Callable[[dict], Any]
    per_turn: bool = False


@dataclass
class StructuredCallSpec:
    kind: str
    system_prompt: str = ""
    response_model: type[BaseModel] | None = None
    output_parser: Callable[[str], Any] | None = None
    toolkits: list[Toolkit] = field(default_factory=list)
    pre_seeds: list[PreSeedCall] = field(default_factory=list)
    # Seed every turn instead of once per session, for sessions whose model
    # calls only carry the current turn natively (window chats).
    pre_seed_each_turn: bool = False
    max_turns: int = 10
    # Spend the last allowed turn on the answer: only the output tool is
    # offered, with a note to report what was done and what's left, so a long
    # turn ends with a reply instead of TURN_LIMITED.
    wrap_up: bool = False
    max_tokens: int | None = None
    # Optional explicit thinking configuration (0 is valid for thinking_budget).
    thinking_level: str | None = None
    thinking_budget: int | None = None
    # Optional cap on output validation retries (0..MAX_VALIDATION_RETRIES).
    # None preserves legacy behavior (bounded only by max_turns).
    max_validation_retries: int | None = None
    # When True, retry non-exhausted 429 RateLimitError responses as transport retries.
    # Defaults to False on legacy StructuredCallSpec so multi-model routing fails over fast.
    retry_rate_limits: bool = False
    output_tool_name: str = DEFAULT_OUTPUT_TOOL
    # Turns a plain-text answer into the output tool's arguments. With it, a
    # response that ends in text instead of the output tool is taken as the
    # answer (stored as that tool call) rather than nudged to call the tool.
    text_output: Callable[[str], dict] | None = None
    # Runs on a valid output before it is accepted (on the tool's thread);
    # a ValueError is returned to the model, which can call the tool again.
    output_check: Callable[[BaseModel], None] | None = None
    # An opt-in hard budget (see conversation.budget). None = the call runs as it
    # always did. With one, the loop enforces turns, input and output tokens, a
    # deadline and an allowlist of tools, never retries and never pauses for approval.
    budget: TurnBudget | None = None

    def all_pre_seeds(self) -> list[PreSeedCall]:
        """The spec's own pre-seeds, then each toolkit's."""
        return [*self.pre_seeds, *(s for kit in self.toolkits for s in kit.pre_seeds())]

    def __post_init__(self):
        if self.response_model is not None and self.output_parser is not None:
            msg = "Pass response_model or output_parser, not both"
            raise StructuredCallError(msg)
        if self.max_validation_retries is not None:
            if (
                isinstance(self.max_validation_retries, bool)
                or not isinstance(self.max_validation_retries, int)
                or self.max_validation_retries < 0
                or self.max_validation_retries > MAX_VALIDATION_RETRIES
            ):
                msg = (
                    "max_validation_retries must be an integer between 0 and "
                    f"{MAX_VALIDATION_RETRIES}"
                )
                raise StructuredCallError(msg)
        if self.thinking_budget is not None:
            self.thinking_budget = validate_thinking_budget(self.thinking_budget)
        if self.thinking_level is not None:
            self.thinking_level = validate_thinking_level(self.thinking_level)

    def parse_text(self, text: str) -> Any:
        parser = self.output_parser or json.loads
        return parser(text)


@dataclass
class SteeringMessage:
    """A message from the user that arrived while the call was running."""

    text: str
    attachments: list[Attachment] | None = None
    author: dict | None = None


@dataclass
class TurnSignal:
    """What a TurnControl wants at a step boundary.

    With ``stop``, any ``messages`` are still added to the history, then the call stops.
    """

    stop: bool = False
    messages: list[SteeringMessage] = field(default_factory=list)


class TurnControl(Protocol):
    """Checked before each model call; see the module docstring.

    A control may also have a synchronous ``pending() -> bool``: whether a
    stop or message is waiting, without taking it. An automatically approved
    tool call checks it on the tool's thread right before it starts; with a
    control that lacks it, nothing is approved automatically.
    """

    async def check(self) -> TurnSignal: ...


@dataclass
class StructuredCallResult:
    call: StructuredCall
    parsed: Any = None
    approvals: list[PendingApproval] = field(default_factory=list)
    attempts: tuple[AttemptTelemetry, ...] = ()

    @property
    def session(self) -> ConversationSession | None:
        return self.call.session

    @property
    def status(self) -> str:
        return self.call.status

    @property
    def ok(self) -> bool:
        return self.call.status == StructuredCallStatus.COMPLETED

    @property
    def error(self) -> str:
        return self.call.error


def _wants_container(annotation: Any) -> bool:
    """True when a field takes a list, dict or model and never a plain str."""
    args = get_args(annotation)
    if args and str not in args and get_origin(annotation) not in (list, dict):
        # Optional[...] and other unions: look through to the members.
        return any(_wants_container(a) for a in args if a is not type(None))
    origin = get_origin(annotation) or annotation
    return origin in (list, dict) or (
        isinstance(origin, type) and issubclass(origin, BaseModel)
    )


def _decode_json_fields(response_model: type[BaseModel], arguments: dict) -> dict:
    """Unwrap list, dict and model fields the model sent as JSON strings.

    Models sometimes pass ``"[\\"a\\", \\"b\\"]"`` where the schema asks for a
    list. Decoding it here saves a validation round trip that would resend
    the whole output.
    """
    if not isinstance(arguments, dict):
        return arguments
    fixed = dict(arguments)
    for name, info in response_model.model_fields.items():
        key = info.alias or name
        value = fixed.get(key)
        if not isinstance(value, str) or not _wants_container(info.annotation):
            continue
        try:
            decoded = json.loads(value)
        except ValueError:
            continue
        if isinstance(decoded, list | dict):
            fixed[key] = decoded
    return fixed


class StructuredOutputToolkit(Toolkit):
    """Exposes one tool whose input schema is a Pydantic model.

    A valid call is kept in ``accepted``; an invalid one raises ValueError so
    the runner returns the validation error to the model.
    """

    def __init__(
        self,
        response_model: type[BaseModel],
        tool_name: str,
        check: Callable[[BaseModel], None] | None = None,
    ):
        self.response_model = response_model
        self.tool_name = tool_name
        self.check = check
        self.accepted: BaseModel | None = None
        self.validation_failures: int = 0

    def has_tool(self, tool_name: str) -> bool:
        return tool_name == self.tool_name

    def get_tools_schema(self, adapter: ToolAdapter) -> list[dict]:
        schema = self.response_model.model_json_schema()
        description = (
            f"Submit your final answer as a {self.response_model.__name__}. "
            "Call this exactly once, when you are done."
        )
        if isinstance(adapter, OpenAIToolAdapter):
            return [
                {
                    "type": "function",
                    "function": {
                        "name": self.tool_name,
                        "description": description,
                        "parameters": schema,
                    },
                }
            ]
        return [
            {
                "name": self.tool_name,
                "description": description,
                "input_schema": schema,
            }
        ]

    def execute_tool(self, tool_name: str, arguments: dict) -> str:
        arguments = _decode_json_fields(self.response_model, arguments)
        try:
            parsed = self.response_model.model_validate(arguments)
        except ValidationError as e:
            self.validation_failures += 1
            msg = (
                f"Output failed validation: {e}. "
                f"Fix the errors and call {self.tool_name} again."
            )
            raise ValueError(msg) from e
        if self.check is not None:
            # The spec's own rule (a ValueError goes back to the model).
            try:
                self.check(parsed)
            except ValueError:
                self.validation_failures += 1
                raise
        self.accepted = parsed
        return OUTPUT_ACCEPTED

    def render_overview(self) -> str:
        return ""


def _policy_refusal(exc: BaseException | None) -> bool:
    """A private-inference PolicyError, itself or wrapped (an SDK turns
    transport errors into APIConnectionError)."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        if any(cls.__name__ == "PolicyError" for cls in type(exc).__mro__):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def _error_category(exc: BaseException) -> str:
    if _policy_refusal(exc):
        return "policy"
    if is_uncertain_transport_error(exc):
        return "uncertain_transport"
    for cls in type(exc).__mro__:
        if cls.__name__ in _ERROR_CATEGORIES:
            return _ERROR_CATEGORIES[cls.__name__]
    return "other"


def _is_transient(exc: BaseException) -> bool:
    if _policy_refusal(exc) or is_uncertain_transport_error(exc):
        return False
    return any(cls.__name__ in _TRANSIENT_ERRORS for cls in type(exc).__mro__)


def _is_retryable_rate_limit(exc: BaseException) -> bool:
    """True for transient 429 rate limits (never daily/billing quota exhaustion)."""
    if _policy_refusal(exc) or is_uncertain_transport_error(exc):
        return False
    if getattr(exc, "exhausted", False):
        return False
    if any(cls.__name__ == "RateLimitError" for cls in type(exc).__mro__):
        return True
    return extract_status_code(exc) == 429  # noqa: PLR2004


async def _record_tools(call: StructuredCall, spec: StructuredCallSpec) -> None:
    """Keep the names of the tools this call could use, for inspection later."""
    adapter = ClaudeToolAdapter()

    def names():
        # The output tool is how the call returns its result, not a tool the
        # model chooses to use, so it isn't listed.
        return [
            schema["name"]
            for toolkit in spec.toolkits
            for schema in toolkit.get_tools_schema(adapter)
        ]

    tools = await sync_to_async(names)()
    if tools or "tools" in (call.metadata or {}):
        call.metadata = {**(call.metadata or {}), "tools": tools}
        await call.asave(update_fields=["metadata"])


async def _run_pre_seeds(pre_seeds: list[PreSeedCall]) -> list[SeededToolCall]:
    calls = []
    # Unique per run: seeds repeat in every turn that pre-seeds, and a chat's tool ids should not.
    batch = uuid.uuid4().hex[:8]
    for index, seed in enumerate(pre_seeds):
        try:
            result = await sync_to_async(seed.handler, thread_sensitive=True)(
                seed.tool_input
            )
        except Exception:  # noqa: BLE001
            log.warning("pre-seed %r raised; skipping", seed.tool_name, exc_info=True)
            continue
        calls.append(
            SeededToolCall(
                tool_use_id=f"preseed_{batch}_{index}",
                name=seed.tool_name,
                input=seed.tool_input,
                result=result,
            )
        )
    return calls


async def _with_retry(
    make_call,
    *,
    initial_kind: AttemptKind = "initial",
    retry_rate_limits: bool = False,
    on_attempt: Callable[..., None] | None = None,
):
    """Await ``make_call()``, retrying transient failures.

    Neither transcript writes anything until the call succeeds, so a retry
    never duplicates history. ``UncertainTransportError`` (and uncertain
    post-dispatch transport errors) NEVER retry.
    """
    attempt = 0
    while True:
        kind: AttemptKind = initial_kind if attempt == 0 else "transport_retry"
        try:
            result = await make_call()
        except BaseException as e:
            if on_attempt is not None:
                on_attempt(kind=kind, succeeded=False, err=e)
            if is_uncertain_transport_error(e) or not isinstance(e, Exception):
                raise
            if not automatic_request_retries.get():
                raise
            retryable = _is_transient(e) or (
                retry_rate_limits and _is_retryable_rate_limit(e)
            )
            if not retryable or attempt >= len(RETRY_DELAYS):
                raise
            delay = RETRY_DELAYS[attempt]
            attempt += 1
            log.warning(
                "structured call attempt %d failed, retrying in %ss: %s",
                attempt,
                delay,
                e,
            )
            await asyncio.sleep(delay)
        else:
            if on_attempt is not None:
                on_attempt(kind=kind, succeeded=True, err=None)
            return result


def _normalize_message_and_media(
    message: str | Sequence[str | MediaPart],
    media: Sequence[MediaPart] | None = None,
) -> tuple[str, list[MediaPart]]:
    """Normalize ``message`` (str or sequence of str/MediaPart) plus explicit ``media``."""
    extracted_media: list[MediaPart] = []
    if isinstance(message, str):
        text = message
    elif isinstance(message, bytes | bytearray):
        msg = "message must be a str or sequence of str/MediaPart, not bytes"
        raise TypeError(msg)
    else:
        text_parts: list[str] = []
        for item in message:
            if isinstance(item, str):
                text_parts.append(item)
            elif isinstance(item, MediaPart):
                extracted_media.append(item)
            else:
                msg = (
                    "sequence message items must be str or MediaPart, "
                    f"got {type(item).__name__}"
                )
                raise TypeError(msg)
        text = "\n".join(part for part in text_parts if part)
    for part in media or ():
        if not isinstance(part, MediaPart):
            msg = f"media items must be MediaPart, got {type(part).__name__}"
            raise TypeError(msg)
        extracted_media.append(part)
    return text, extracted_media


def _media_to_attachments(media: Sequence[MediaPart]) -> list[Attachment]:
    from django_ergo.conversation.attachments import Attachment

    return [
        Attachment(
            media_type=part.mime_type,
            data=part.data,
            url=part.uri or "",
            filename=part.filename,
            metadata={
                "media_part": {
                    "mime_type": part.mime_type,
                    **({"uri": part.uri} if part.uri is not None else {}),
                    **({"filename": part.filename} if part.filename else {}),
                }
            },
        )
        for part in media
    ]


# ---------------------------------------------------------------------------
# Transcripts: where a call's messages go
# ---------------------------------------------------------------------------


class _MemoryTranscript:
    """A standalone call's messages, kept in memory and saved on the row."""

    def __init__(self, engine: Engine, call: StructuredCall, history: list[dict]):
        self.engine = engine
        self.call = call
        self.messages = list(history)
        self.last_attempt_usage: dict[str, Any] | None = None

    async def append_user(
        self, text: str, attachments=None, *, system=False, author=None, media=None
    ) -> None:
        if media:
            self.messages.append(
                self.engine.user_message(text, attachments, media=media)
            )
        else:
            self.messages.append(self.engine.user_message(text, attachments))

    async def append_tool_exchange(self, calls: list[SeededToolCall]) -> None:
        self.messages.extend(self.engine.tool_exchange_messages(calls))

    async def append_tool_results(self, results) -> None:
        self.messages.extend(self.engine.tool_result_messages(results))

    async def append_response_text(self, text: str) -> None:
        self.messages.append(self.engine.assistant_text_message(text))

    async def answer_as_tool_call(self, call_id: str, name: str, arguments: dict):
        self.messages.pop()
        self.messages.extend(
            self.engine.tool_exchange_messages(
                [SeededToolCall(call_id, name, arguments, OUTPUT_ACCEPTED)]
            )
        )

    async def respond(self, tool_schemas, note: str = "") -> list[EngineResponse]:
        self.last_attempt_usage = None
        system = "\n\n".join(p for p in (self.call.system_prompt, note) if p)
        # Older large tool results become stubs and image references become
        # image parts (only the latest few of each); self.messages keeps all.
        messages = trim_tool_results(
            self.messages,
            keep=getattr(self.engine, "tool_results_in_context", None),
            max_chars=budget_chars(self.engine),
        )
        messages = await sync_to_async(prepare_messages, thread_sensitive=True)(
            messages, getattr(self.engine, "engine_type", "")
        )
        completion = await self.engine.complete(
            messages, system=system, tools=tool_schemas
        )
        self.messages.append(completion.message)
        call = self.call
        call.input_tokens += completion.input_tokens
        call.output_tokens += completion.output_tokens
        call.cache_creation_input_tokens += completion.cache_creation_input_tokens
        call.cache_read_input_tokens += completion.cache_read_input_tokens
        call.reasoning_tokens += completion.reasoning_tokens
        call.model_name = completion.model or call.model_name
        receipt = (
            completion.receipt
            if completion.receipt is not None
            else getattr(self.engine, "last_response_receipt", None)
        )
        self.last_attempt_usage = {
            "provider": getattr(self.engine, "engine_type", "") or "",
            "model": (
                completion.model
                or getattr(self.engine, "model", "")
                or call.model_name
                or ""
            ),
            "receipt": receipt,
            "input_tokens": int(completion.input_tokens or 0),
            "output_tokens": int(completion.output_tokens or 0),
            "cached_tokens": int(completion.cache_read_input_tokens or 0),
            "thinking_tokens": int(completion.reasoning_tokens or 0),
        }
        add_request_cost(call, call.model_name, completion)
        await _save_usage(call)
        return completion.events

    async def finish(self) -> None:
        self.call.transcript = _storable(self.messages)


class _SessionTranscript:
    """An in-session call: messages go into the session's tables."""

    def __init__(
        self, engine: Engine, call: StructuredCall, extra_system: tuple[str, list[dict]]
    ):
        self.engine = engine
        self.call = call
        self.session = call.session
        self.extra_system, self.sections = extra_system
        self.last_attempt_usage: dict[str, Any] | None = None

    def _rows(self):
        return self.session.messages

    async def append_user(
        self, text: str, attachments=None, *, system=False, author=None, media=None
    ) -> None:
        # Ergo's own nudges are stored as authored by Ergo, not the chat's user.
        identity = (
            {"author": system_identity() if system else author}
            if system or author
            else {}
        )
        merged_attachments = list(attachments or [])
        if media:
            merged_attachments.extend(_media_to_attachments(media))
        await self.engine.append_user_message(
            self.session, text, merged_attachments or None, **identity
        )

    async def append_initial_user(
        self, text: str, attachments=None, media=None
    ) -> None:
        metadata = self.call.metadata or {}
        identity = {
            key: metadata[f"message_{key}"]
            for key in ("author", "provenance")
            if f"message_{key}" in metadata
        }
        merged_attachments = list(attachments or [])
        if media:
            merged_attachments.extend(_media_to_attachments(media))
        await self.engine.append_user_message(
            self.session, text, merged_attachments or None, **identity
        )

    async def append_tool_exchange(self, calls: list[SeededToolCall]) -> None:
        await self.engine.append_tool_exchange(self.session, calls)

    async def append_tool_results(self, results) -> None:
        await self.engine.append_tool_results(self.session, results)

    async def append_response_text(self, text: str) -> None:
        await self.engine.append_assistant_text(self.session, text)

    async def answer_as_tool_call(self, call_id: str, name: str, arguments: dict):
        await text_to_tool_use(self.session, call_id, name, arguments)
        await self.append_tool_results([(call_id, OUTPUT_ACCEPTED, False)])

    async def respond(self, tool_schemas, note: str = "") -> list[EngineResponse]:
        # The spec's instructions (and any note) apply to this turn only.
        self.last_attempt_usage = None
        self.engine.ephemeral_context = "\n\n".join(
            p for p in (self.extra_system, note) if p
        )
        self.engine.context_sections = self.sections
        self.engine.last_request_info = None
        self.engine.last_response_receipt = None
        before = await anext_sequence(self.session)
        try:
            return [
                event async for event in self.engine.respond(self.session, tool_schemas)
            ]
        finally:
            info = self.engine.last_request_info
            if info is not None:
                existing_ctx = (self.call.metadata or {}).get("context")
                if not isinstance(existing_ctx, dict) or "sections" not in existing_ctx:
                    merged_ctx = {
                        **(existing_ctx if isinstance(existing_ctx, dict) else {}),
                        **info,
                    }
                    self.call.metadata = {
                        **(self.call.metadata or {}),
                        "context": merged_ctx,
                    }
            self.engine.ephemeral_context = ""
            self.engine.context_sections = []
            # Count this request now, so a long turn's usage shows as it goes and a
            # turn that crashes or pauses for approval keeps what it used.
            await self._add_usage(since=before)

    async def finish(self) -> None:
        call = self.call
        following = await anext_sequence(self.session)
        call.last_sequence = following - 1 if following else None

    async def _add_usage(self, since: int) -> None:
        call = self.call
        context = (call.metadata or {}).get("context")
        req_input = 0
        req_output = 0
        req_cached = 0
        req_thinking = 0
        req_model = ""
        async for row in self._rows().filter(sequence__gte=since, role="assistant"):
            if context is not None:
                # The turn total adds up every request; the context panel
                # compares the largest single one with the window.
                prompt = sum(
                    getattr(row, name, None) or 0
                    for name in (
                        "input_tokens",
                        "cache_creation_input_tokens",
                        "cache_read_input_tokens",
                    )
                )
                context["requests"] = context.get("requests", 0) + 1
                context["largest_request_tokens"] = max(
                    context.get("largest_request_tokens", 0), prompt
                )
            row_in = row.input_tokens or 0
            row_out = row.output_tokens or 0
            row_cache_write = getattr(row, "cache_creation_input_tokens", None) or 0
            row_cache_read = getattr(row, "cache_read_input_tokens", None) or 0
            row_reasoning = getattr(row, "reasoning_tokens", None) or 0
            call.input_tokens += row_in
            call.output_tokens += row_out
            call.cache_creation_input_tokens += row_cache_write
            call.cache_read_input_tokens += row_cache_read
            call.reasoning_tokens += row_reasoning
            req_input += row_in
            req_output += row_out
            req_cached += row_cache_read
            req_thinking += row_reasoning
            if row.model_name:
                call.model_name = row.model_name
                req_model = row.model_name
            add_request_cost(call, row.model_name or call.model_name, row)
        self.last_attempt_usage = {
            "provider": getattr(self.engine, "engine_type", "") or "",
            "model": req_model
            or getattr(self.engine, "model", "")
            or call.model_name
            or "",
            "receipt": getattr(self.engine, "last_response_receipt", None),
            "input_tokens": req_input,
            "output_tokens": req_output,
            "cached_tokens": req_cached,
            "thinking_tokens": req_thinking,
        }
        await _save_usage(call)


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


async def _save_usage(call: StructuredCall) -> None:
    """Save a call's running usage and cost (it's saved in full when it ends)."""
    if call.pk is not None:
        await call.asave(update_fields=USAGE_FIELDS)


def _storable(messages: list[dict]) -> list[dict]:
    """Messages for the transcript field, with attachment bytes left out."""
    stored = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            message = {**message, "content": [_strip_bytes(b) for b in content]}  # noqa: PLW2901
        stored.append(message)
    return stored


def _strip_bytes(block: dict) -> dict:  # noqa: PLR0911
    kind = block.get("type")
    if is_ref(block):
        return storable_ref(block)
    if isinstance(block.get("content"), list):  # a tool_result's text and images
        return {**block, "content": [_strip_bytes(b) for b in block["content"]]}
    if kind == "media_part" and block.get("data"):
        mime = block.get("mime_type") or "application/octet-stream"
        return {"type": "text", "text": f"[media attachment ({mime}), not stored]"}
    if kind in {"image", "document"} and block.get("source", {}).get("type") == (
        "base64"
    ):
        return {"type": "text", "text": f"[{kind} attachment, not stored]"}
    if kind == "image_url" and block["image_url"]["url"].startswith("data:"):
        return {"type": "text", "text": "[image attachment, not stored]"}
    if kind in {"file", "input_audio"}:
        return {"type": "text", "text": f"[{kind} attachment, not stored]"}
    return block


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------


def _fail(call: StructuredCall, error: str, category: str = "other") -> None:
    call.status = StructuredCallStatus.FAILED
    call.error = error
    call.error_category = category


def _stop(call: StructuredCall) -> None:
    call.status = StructuredCallStatus.STOPPED
    call.error = STOPPED_NOTICE


_BUDGET_NOT_RUN = (
    "Not run: the request budget was reached before this tool call could run. "
    "Nothing happened."
)


def _budget_stop(
    call: StructuredCall, meter: BudgetMeter, stop: BudgetExceeded
) -> None:
    """End a budgeted call at a limit: failed, with what was reached and used (not model-written)."""
    meter.stopped = stop.limit
    _fail(call, meter.explain(call, stop), BUDGET_ERROR_CATEGORY)


MIN_SOFT_BUDGET_TURNS = 5


def soft_budget_threshold(total_budget: int) -> int | None:
    """Return the 80% call/step threshold when the budget is large enough."""
    if total_budget < MIN_SOFT_BUDGET_TURNS:
        return None
    threshold = (total_budget * 4) // MIN_SOFT_BUDGET_TURNS
    return threshold if threshold < total_budget else None


def soft_budget_warning(remaining: int) -> str:
    """Concise wrap-up notice shown once when 80% of a turn budget is used."""
    return (
        f"{remaining} tool calls remaining in this turn — "
        "dispatch your worker or wrap up cleanly"
    )


def _wrap_up_note(spec: StructuredCallSpec, max_turns: int) -> str:
    return (
        f"This is your last step for this turn ({max_turns} steps used). "
        f"No other tools are available now. Call {spec.output_tool_name} with what "
        'you finished, what is left, and that the user can say "continue" to '
        "carry on."
    )


def _response_text(parsed: Any, response: Any) -> str:
    """How a response reads as the turn's final assistant message."""
    as_message = getattr(parsed, "as_message", None)
    if callable(as_message):
        return as_message()
    return json.dumps(response, indent=2)


@dataclass
class _Run:
    """Everything one call's loop needs, so it can stop and resume."""

    engine: Engine
    transcript: Any
    call: StructuredCall
    spec: StructuredCallSpec
    user: Any
    workflow: Any
    allow_approvals: bool
    control: TurnControl | None = None
    meter: BudgetMeter | None = field(init=False, default=None)
    review_signal: TurnSignal | None = field(init=False, default=None)
    attempts: list[AttemptTelemetry] = field(init=False, default_factory=list)

    def record_attempt(
        self,
        *,
        kind: AttemptKind,
        succeeded: bool,
        error: BaseException | None = None,
        usage: dict[str, Any] | None = None,
    ) -> AttemptTelemetry:
        info = usage or {}
        entry = AttemptTelemetry(
            attempt_number=len(self.attempts) + 1,
            kind=kind,
            provider=str(
                info.get("provider") or getattr(self.engine, "engine_type", "") or ""
            ),
            model=str(
                info.get("model")
                or getattr(self.engine, "model", "")
                or self.call.model_name
                or ""
            ),
            receipt=info.get("receipt"),
            input_tokens=int(info.get("input_tokens") or 0),
            output_tokens=int(info.get("output_tokens") or 0),
            cached_tokens=int(info.get("cached_tokens") or 0),
            thinking_tokens=int(info.get("thinking_tokens") or 0),
            succeeded=succeeded,
            error_type="" if error is None else type(error).__name__,
            status_code=extract_status_code(error),
        )
        self.attempts.append(entry)
        return entry

    def __post_init__(self):
        spec = self.spec
        self.submit = (
            StructuredOutputToolkit(
                spec.response_model, spec.output_tool_name, spec.output_check
            )
            if spec.response_model is not None
            else None
        )
        self.toolkits = [*spec.toolkits, *([self.submit] if self.submit else [])]
        self.adapter = self.engine.get_tool_adapter()
        if spec.budget is not None:
            # The meter the ``budgeted`` wrapper started, so its clock began before the setup;
            # a budgeted call never waits for a person: nothing could resume it under the budget.
            self.meter = current_meter.get() or BudgetMeter(spec.budget)
            self.meter.tools = next(
                (t for t in spec.toolkits if isinstance(t, AllowlistToolkit)), None
            )
            self.allow_approvals = False

    @property
    def tool_schemas(self) -> list[dict] | None:
        # Rebuilt for every model call: a toolkit's tools can change mid-turn
        # (loading a skill adds its tools to the next call).
        return collect_toolkit_schemas(self.toolkits, self.adapter) or None

    def needs_approval(self, name: str) -> bool:
        return requires_approval(name, self.toolkits)

    @property
    def fence(self) -> Callable[[], bool] | None:
        return getattr(self.control, "pending", None)

    async def autoapprove(  # noqa: C901, PLR0911
        self, name: str, args: dict, tool_id: str
    ) -> AutoApproveDecision:
        """The toolkit's automatic review of this exact call.

        Returns ``AutoApproveDecision("allow" | "deny" | "escalate", reason)``.
        Any failure or unexpected result fails closed to ``escalate``.
        """
        toolkit = find_toolkit(self.toolkits, name)
        if toolkit is None:
            return AutoApproveDecision("escalate")
        if self.control is not None and not callable(self.fence):
            # A control that can't say what's waiting can't stop the tool right
            # before it starts: a person decides.
            return AutoApproveDecision("escalate")
        original = copy.deepcopy(args)
        try:
            verdict = await toolkit.auto_approve(name, copy.deepcopy(args), tool_id)
        except Exception as exc:  # noqa: BLE001 — any reviewer failure needs a person
            # The type only: an exception's text can carry the command or the task.
            log.warning(
                "Automatic review failed (%s): call=%s",
                type(exc).__name__,
                self.call.pk,
            )
            return AutoApproveDecision("escalate")
        if args != original:
            return AutoApproveDecision("escalate")
        if isinstance(verdict, AutoApproveDecision):
            decision, reason = verdict.decision, verdict.reason
        elif verdict is True:
            decision, reason = "allow", ""
        else:
            decision, reason = "escalate", ""
        if decision == "deny":
            log.info(
                "Automatic policy denial: call=%s tool_use=%s",
                self.call.pk,
                tool_id,
            )
            return AutoApproveDecision("deny", reason)
        if decision != "allow":
            return AutoApproveDecision("escalate", reason)
        if self.control is not None:
            signal = await self.control.check()
            if signal.stop or signal.messages:
                # The request changed during the review; the loop closes the
                # batch with results before the messages go in.
                self.review_signal = signal
                log.info(
                    "Automatic approval superseded by a message or stop: call=%s",
                    self.call.pk,
                )
                return AutoApproveDecision("escalate")
        log.info("Automatic approval: call=%s tool_use=%s", self.call.pk, tool_id)
        return AutoApproveDecision("allow", reason)

    async def run_tool(  # noqa: PLR0913
        self,
        name: str,
        args: dict,
        tool_id: str,
        *,
        fence: Callable[[], bool] | None = None,
        automatically_approved: bool = False,
        force_once: bool = False,
    ) -> tuple[Any, bool]:
        """Run one tool call. With ``fence``, the call first checks it on the
        tool's thread and returns ``(_REVOKED, True)`` without running when
        it's true (or fails)."""
        retry_token = automatic_request_retries.set(
            automatic_request_retries.get()
            and (self.call.metadata or {}).get("model_retry_policy") != "never"
        )
        # Output validation has no external effect and must repopulate the
        # fresh submit toolkit's accepted value after approval continuation.
        once = force_once or (
            (self.call.metadata or {}).get("tool_execution_policy") == "at_most_once"
            and (
                self.submit is None
                or find_toolkit(self.toolkits, name) is not self.submit
            )
        )

        def start() -> tuple[Any, bool]:
            if fence is not None:
                try:
                    revoked = fence()
                except Exception:  # noqa: BLE001 — can't tell: don't start it
                    revoked = True
                if revoked:
                    return _REVOKED, True
            token = auto_approved.set(automatically_approved)
            call_token = current_tool_use_id.set(tool_id)
            try:
                if once:
                    return dispatch_tool_once(
                        self.call,
                        tool_id,
                        name,
                        args,
                        self.toolkits,
                        fence=fence,
                        revoked=_REVOKED,
                    )
                return dispatch_tool(name, args, self.toolkits)
            finally:
                current_tool_use_id.reset(call_token)
                auto_approved.reset(token)

        try:
            return await sync_to_async(start, thread_sensitive=True)()
        finally:
            automatic_request_retries.reset(retry_token)

    async def approval_preview(self, name: str, args: dict) -> ApprovalPreview | None:
        toolkit = find_toolkit(self.toolkits, name)
        preview = getattr(toolkit, "approval_preview", None)
        if not callable(preview):
            return None
        try:
            return await sync_to_async(preview, thread_sensitive=True)(name, args)
        except Exception:  # noqa: BLE001 -- preview errors must never permit execution
            return ApprovalPreview(
                "Preview failed before approval; this tool call will not run.",
                is_error=True,
            )

    async def steer(self) -> bool:
        """Add any steering messages to the call; True when the control says stop."""
        if self.control is None:
            return False
        signal = await self.control.check()
        for message in signal.messages:
            await self.transcript.append_user(
                message.text, message.attachments, author=message.author
            )
        return signal.stop


# The structured call whose model requests are being made, so a per-request
# ledger (the private engine's InferenceRequest rows) can link to it.
current_call: ContextVar[StructuredCall | None] = ContextVar(
    "ergo_current_structured_call", default=None
)


def _lifecycle_approvals(call, approvals, stage):
    """Record approval evidence without persisting tool arguments or decisions."""
    try:
        from django_ergo.conversation.lifecycle import record_event

        for item in approvals:
            tool_id = (
                item.tool_use_id if isinstance(item, PendingApproval) else item["id"]
            )
            question_id = hashlib.sha256(f"{call.pk}:{tool_id}".encode()).hexdigest()
            record_event(
                stage,
                key=f"{stage}:{question_id}",
                task_id=str((call.metadata or {}).get("thread_message") or call.pk),
                thread_id=str(call.session_id or ""),
                turn_id=str(call.pk),
                question_id=question_id,
                tool_id=question_id,
                category="approval",
            )
    except Exception:  # noqa: BLE001 - instrumentation must never affect the turn
        log.debug("Could not record approval lifecycle")


def _lifecycle_thread_turn(call, stage):
    """Record the input boundary, not semantic acceptance of the message."""
    try:
        from django_ergo.conversation.lifecycle import record_event
        from django_ergo.conversation.models import ThreadMessage
        from django_ergo.settings import api_settings

        message_id = (call.metadata or {}).get("thread_message")
        if not message_id or not api_settings.LIFECYCLE_EVENTS_ENABLED:
            return
        message = ThreadMessage.objects.filter(pk=message_id).first()
        if message is None:
            return
        record_event(
            stage,
            key=f"{stage}:{message.pk}:{call.pk}",
            task_id=str(message.pk),
            message_id=str(message.pk),
            thread_id=str(call.session_id or ""),
            related_thread_id=str(message.sender_session_id or ""),
            turn_id=str(call.pk),
            category="handoff",
        )
        metadata = message.metadata or {}
        if (
            stage == "resumed"
            and metadata.get("worker_finished")
            and metadata.get("worker")
        ):
            record_event(
                stage,
                key=f"{stage}:{message.pk}:{call.pk}:{metadata['worker']}",
                task_id=str(metadata["worker"]),
                worker_id=str(metadata["worker"]),
                message_id=str(message.pk),
                thread_id=str(call.session_id or ""),
                turn_id=str(call.pk),
                category="worker_result",
            )
    except Exception:  # noqa: BLE001 - instrumentation must never affect the turn
        log.debug("Could not record thread turn lifecycle")


_TOKEN_FIELDS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cache_write": "cache_creation_input_tokens",
    "cache_read": "cache_read_input_tokens",
    "reasoning": "reasoning_tokens",
}


def _call_bot_name(call: StructuredCall) -> str:
    """The session's bot, without a query (this runs on the event loop)."""
    if call.session_id is None:
        return (call.metadata or {}).get("bot_name") or ""
    if not StructuredCall.session.is_cached(call):
        return ""
    return call.session.bot_name or ""


@contextlib.contextmanager
def _observed(call: StructuredCall):
    """Tell observers (Ergonaut's metrics) what this run of the loop used."""
    bot_name = _call_bot_name(call)
    before = {key: getattr(call, field) or 0 for key, field in _TOKEN_FIELDS.items()}
    cost_before = call.cost_usd
    turns_before = call.turns_used
    start = time.monotonic()
    structured_call_started.send_robust(
        sender=StructuredCall, call=call, bot_name=bot_name
    )
    try:
        yield
    finally:
        cost = None
        if call.cost_usd is not None:
            cost = float(call.cost_usd - (cost_before or 0))
        structured_call_finished.send_robust(
            sender=StructuredCall,
            call=call,
            bot_name=bot_name,
            duration=time.monotonic() - start,
            tokens={
                key: max(0, (getattr(call, field) or 0) - before[key])
                for key, field in _TOKEN_FIELDS.items()
            },
            cost_usd=cost,
            requests=max(0, call.turns_used - turns_before),
        )


@contextlib.contextmanager
def _scoped_max_tokens(engine: Engine, max_tokens: int | None):
    """Temporarily apply spec.max_tokens to a caller-supplied engine and restore it."""
    if max_tokens is None or not hasattr(engine, "max_tokens"):
        yield
        return
    previous = engine.max_tokens
    engine.max_tokens = max_tokens
    try:
        yield
    finally:
        engine.max_tokens = previous


@contextlib.contextmanager
def _scoped_thinking(
    engine: Engine,
    thinking_level: str | None,
    thinking_budget: int | None,
):
    """Temporarily apply spec thinking settings to a caller-supplied engine and restore them.

    Uses explicit ``is not None`` checks so ``thinking_budget=0`` is preserved.
    """
    has_level = thinking_level is not None and hasattr(engine, "thinking_level")
    has_budget = thinking_budget is not None and hasattr(engine, "thinking_budget")
    if not has_level and not has_budget:
        yield
        return
    prev_level = engine.thinking_level if has_level else None
    prev_budget = engine.thinking_budget if has_budget else None
    if has_level:
        engine.thinking_level = thinking_level
    if has_budget:
        engine.thinking_budget = thinking_budget
    try:
        yield
    finally:
        if has_level:
            engine.thinking_level = prev_level
        if has_budget:
            engine.thinking_budget = prev_budget


def _blocking_attention_payload(name: str, result: Any, is_error: bool) -> dict | None:
    """Recognize the human gate consistently for every tool execution path."""
    if name != "ergo_ask_human" or is_error:
        return None
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (TypeError, ValueError):
            return None
    if (
        isinstance(result, dict)
        and result.get("stage") == "blocking"
        and result.get("id")
    ):
        return result
    return None


async def _loop(run: _Run) -> StructuredCallResult:
    """Run the call to its end; a crash marks it FAILED instead of leaving it in progress."""
    with (
        _observed(run.call),
        _scoped_max_tokens(run.engine, run.spec.max_tokens),
        _scoped_thinking(run.engine, run.spec.thinking_level, run.spec.thinking_budget),
    ):
        return await _loop_inner(run)


async def _loop_inner(run: _Run) -> StructuredCallResult:
    token = current_call.set(run.call)
    retry_token = automatic_request_retries.set(
        automatic_request_retries.get()
        and (run.call.metadata or {}).get("model_retry_policy") != "never"
    )
    try:
        return await _run_loop(run)
    except BaseException as e:
        call = run.call
        if call.status == StructuredCallStatus.IN_PROGRESS:
            _fail(call, f"Crashed: {e!r}"[:MAX_ERROR_CHARS], "crash")
            try:
                await call.asave()
            except Exception:
                log.exception("Could not record the crash of call %s", call.pk)
        raise
    finally:
        current_call.reset(token)
        automatic_request_retries.reset(retry_token)


async def _run_loop(run: _Run) -> StructuredCallResult:  # noqa: C901, PLR0912, PLR0915
    call, spec, transcript, meter = run.call, run.spec, run.transcript, run.meter
    max_turns = (
        spec.max_turns if meter is None else min(spec.max_turns, meter.budget.max_turns)
    )
    threshold = soft_budget_threshold(max_turns)
    soft_warned = bool((call.metadata or {}).get("soft_budget_warning_sent", False))
    parsed = None
    approvals: list[PendingApproval] = []
    finished = False
    text_validation_failures = 0
    next_attempt_kind: AttemptKind = "initial"
    while call.turns_used < max_turns:
        if await run.steer():
            _stop(call)
            finished = True
            break
        if meter is not None and (halted := meter.before_request(call, run.engine)):
            _budget_stop(call, meter, halted)
            finished = True
            break
        call.turns_used += 1
        turn_kind: AttemptKind = next_attempt_kind
        next_attempt_kind = "initial"
        schemas, note = run.tool_schemas, ""
        if spec.wrap_up and run.submit is not None and call.turns_used == max_turns:
            schemas = collect_toolkit_schemas([run.submit], run.adapter) or None
            note = _wrap_up_note(spec, max_turns)
        elif (
            not soft_warned
            and threshold is not None
            and threshold <= call.turns_used < max_turns
        ):
            note = soft_budget_warning(max_turns - call.turns_used)
            soft_warned = True
            call.metadata = {
                **(call.metadata or {}),
                "soft_budget_warning_sent": True,
            }
        try:
            if meter is None:

                def _record_retry_attempt(
                    *,
                    kind: AttemptKind,
                    succeeded: bool,
                    err: BaseException | None,
                ) -> None:
                    run.record_attempt(
                        kind=kind,
                        succeeded=succeeded,
                        error=err,
                        usage=getattr(transcript, "last_attempt_usage", None)
                        if succeeded
                        else None,
                    )

                events = await _with_retry(
                    lambda schemas=schemas, note=note: transcript.respond(
                        schemas, note
                    ),
                    initial_kind=turn_kind,
                    retry_rate_limits=spec.retry_rate_limits,
                    on_attempt=_record_retry_attempt,
                )
            else:  # no retry: a retried request is a second, unbudgeted request
                try:
                    events = await meter.respond(
                        transcript, run.engine, call, schemas, note
                    )
                except BaseException as meter_exc:
                    if not isinstance(meter_exc, BudgetExceeded):
                        run.record_attempt(
                            kind=turn_kind, succeeded=False, error=meter_exc
                        )
                    raise
                else:
                    run.record_attempt(
                        kind=turn_kind,
                        succeeded=True,
                        usage=getattr(transcript, "last_attempt_usage", None),
                    )
        except BudgetExceeded as e:
            _budget_stop(call, meter, e)
            finished = True
            break
        except Exception as e:
            if is_uncertain_transport_error(e):
                if isinstance(e, UncertainTransportError):
                    uncertain = e
                    uncertain.attempts = tuple(run.attempts)
                else:
                    uncertain = UncertainTransportError(
                        f"API call failed with uncertain transport outcome: {e}",
                        provider=str(getattr(run.engine, "engine_type", "") or ""),
                        model=str(
                            getattr(run.engine, "model", "") or call.model_name or ""
                        ),
                        status_code=extract_status_code(e),
                        cause=e,
                        attempts=tuple(run.attempts),
                    )
                _fail(call, f"API call failed: {uncertain}", "uncertain_transport")
                await transcript.finish()
                call.error = call.error[:MAX_ERROR_CHARS]
                await call.asave()
                if uncertain is e:
                    raise
                raise uncertain from e
            _fail(call, f"API call failed: {e}", _error_category(e))
            finished = True
            break

        if call.turns_used == 1:
            await sync_to_async(_lifecycle_thread_turn, thread_sensitive=True)(
                call, "resumed"
            )

        stop = next(
            (
                e.raw.get("stop_reason") or e.raw.get("finish_reason")
                for e in events
                if e.event_type == "done"
            ),
            None,
        )
        if stop in _REFUSAL_STOPS:
            # Nothing in the response is usable (a refusal can come mid-stream,
            # after partial output), and nudging only repeats the refusal or
            # makes the model give up on its task. Fail so the chat can offer
            # the turn on another model.
            category = next(
                (
                    e.raw.get("refusal_category")
                    for e in events
                    if e.event_type == "done"
                ),
                None,
            )
            detail = f": {category}" if category else ""
            _fail(call, f"{REFUSAL_ERROR}{detail}). Try another model.", "refusal")
            finished = True
            break

        tool_events = [e for e in events if e.event_type == "tool_use"]
        if meter is not None and (over := meter.after_request(call)):
            # A tool call the model made must be answered in the history even though it won't run.
            if tool_events:
                await transcript.append_tool_results(
                    [(e.tool_use["id"], _BUDGET_NOT_RUN, True) for e in tool_events]
                )
            _budget_stop(call, meter, over)
            finished = True
            break
        if tool_events:
            prev_validation_failures = (
                run.submit.validation_failures if run.submit is not None else 0
            )
            results = []
            interrupted = False
            for index, event in enumerate(tool_events):
                name, args = run.adapter.parse_tool_call(event.tool_use)
                tool_id = event.tool_use["id"]
                if stop in _MAX_TOKENS_STOPS:
                    # The reply was cut off, so this call's arguments may be
                    # incomplete (often {}): never run or ask approval for it.
                    chars = event.tool_use.get("argument_chars")
                    detail = (
                        f" Received {chars} argument characters before truncation."
                        if chars is not None
                        else ""
                    )
                    results.append((tool_id, _TRUNCATED_TOOL_CALL + detail, True))
                    continue
                if event.tool_use.get("invalid_arguments"):
                    # The engine couldn't parse the arguments: don't guess.
                    results.append((tool_id, _INVALID_TOOL_ARGUMENTS, True))
                    continue
                needs_approval = run.needs_approval(name)
                executed = False
                if needs_approval and run.allow_approvals:
                    verdict = await run.autoapprove(name, args, tool_id)
                    if verdict.decision == "allow":
                        result, is_error = await run.run_tool(
                            name,
                            args,
                            tool_id,
                            fence=run.fence,
                            automatically_approved=True,
                        )
                        if result is not _REVOKED:
                            executed = True
                        else:
                            # A message or stop arrived between review and execution.
                            run.review_signal = await run.control.check()
                    elif verdict.decision == "deny":
                        detail = f": {verdict.reason}" if verdict.reason else ""
                        results.append(
                            (tool_id, f"{name} denied by policy{detail}", True)
                        )
                        continue
                if run.review_signal is not None:
                    signal, run.review_signal = run.review_signal, None
                    # Every tool call gets its result before the messages that
                    # changed the request go into the history.
                    results.extend((a.tool_use_id, _NOT_RUN, True) for a in approvals)
                    approvals.clear()
                    results.extend(
                        (pending.tool_use["id"], _NOT_RUN, True)
                        for pending in tool_events[index:]
                    )
                    await transcript.append_tool_results(results)
                    for message in signal.messages:
                        await transcript.append_user(
                            message.text, message.attachments, author=message.author
                        )
                    if signal.stop:
                        _stop(call)
                        finished = True
                    interrupted = True
                    break
                if needs_approval and not executed:
                    if run.allow_approvals:
                        preview = await run.approval_preview(name, args)
                        approvals.append(
                            PendingApproval(
                                tool_use_id=tool_id,
                                tool_name=name,
                                arguments=args,
                                preview=preview.text if preview else "",
                                preview_error=preview.is_error if preview else False,
                            )
                        )
                        continue
                    result, is_error = (
                        f"{name} requires approval, which this call cannot request",
                        True,
                    )
                elif not executed:
                    result, is_error = await run.run_tool(name, args, tool_id)
                results.append((tool_id, result, is_error))
                attention = _blocking_attention_payload(name, result, is_error)
                if attention is not None:
                    call.metadata = {
                        **(call.metadata or {}),
                        "pending_attention": {
                            **attention,
                            "item_id": str(attention["id"]),
                            "tool_use_id": tool_id,
                            "tool_name": name,
                        },
                    }
                    # Close every announced call without executing tools after
                    # the human gate (including earlier deferred approvals).
                    results.extend((a.tool_use_id, _NOT_RUN, True) for a in approvals)
                    approvals.clear()
                    results.extend(
                        (pending.tool_use["id"], _NOT_RUN, True)
                        for pending in tool_events[index + 1 :]
                    )
                    call.status = StructuredCallStatus.AWAITING_APPROVAL
                    finished = True
                    break
            if interrupted:
                if finished:
                    break
                continue
            if results:
                await transcript.append_tool_results(results)
            if (call.metadata or {}).get("pending_attention"):
                break
            if approvals:
                call.status = StructuredCallStatus.AWAITING_APPROVAL
                call.metadata = {
                    **call.metadata,
                    "pending_approvals": [
                        {
                            "id": a.tool_use_id,
                            "name": a.tool_name,
                            "input": a.arguments,
                            **({"preview": a.preview} if a.preview else {}),
                            **({"preview_error": True} if a.preview_error else {}),
                        }
                        for a in approvals
                    ],
                }
                finished = True
                break
            if run.submit is not None and run.submit.accepted is not None:
                parsed = await _accept(run)
                finished = True
                break
            if (
                run.submit is not None
                and spec.max_validation_retries is not None
                and run.submit.validation_failures > spec.max_validation_retries
            ):
                _fail(
                    call,
                    (
                        f"Output failed validation {run.submit.validation_failures} "
                        f"time(s) (limit: {spec.max_validation_retries} retries)"
                    ),
                    "validation",
                )
                finished = True
                break
            if (
                run.submit is not None
                and run.submit.validation_failures > prev_validation_failures
            ):
                next_attempt_kind = "schema_repair"
            continue

        if stop in _MAX_TOKENS_STOPS:
            if meter is not None:
                left = max(
                    meter.budget.max_output_tokens - (call.output_tokens or 0), 0
                )
                cut = f"the response was cut off at its output limit ({left} output tokens were left)"
                _budget_stop(call, meter, BudgetExceeded(cut, limit="output_tokens"))
                finished = True
                break
            budget = getattr(transcript.engine, "max_tokens", None)
            limit = f" ({budget} tokens)" if budget is not None else ""
            _fail(
                call,
                "The model's response was cut off at the max_tokens output "
                f"limit{limit}. The unfinished tool call was not saved. Write "
                "long content in smaller pieces: one file per call, and split "
                "documents into parts of about 2,000 words.",
                "model",
            )
            finished = True
            break

        if run.submit is not None:
            accepted, text_validation_error = await _take_text_answer(run, events)
            if accepted:
                parsed = await _accept(run)
                finished = True
                break
            if (
                text_validation_error is not None
                and spec.max_validation_retries is not None
                and run.submit.validation_failures > spec.max_validation_retries
            ):
                _fail(
                    call,
                    (
                        f"Output failed validation {run.submit.validation_failures} "
                        f"time(s) (limit: {spec.max_validation_retries} retries): "
                        f"{text_validation_error}"
                    ),
                    "validation",
                )
                finished = True
                break
            nudge = _submit_nudge(spec.output_tool_name, events)
            if text_validation_error is not None:
                nudge = f"{nudge}\n\n{text_validation_error}"
            await transcript.append_user(nudge, system=True)
            next_attempt_kind = "schema_repair"
            continue

        text = "".join(e.text for e in events if e.event_type == "text" and e.text)
        try:
            parsed = spec.parse_text(text)
        except Exception as e:  # noqa: BLE001 — fed back to the model
            text_validation_failures += 1
            if (
                spec.max_validation_retries is not None
                and text_validation_failures > spec.max_validation_retries
            ):
                _fail(
                    call,
                    (
                        f"Output failed validation {text_validation_failures} "
                        f"time(s) (limit: {spec.max_validation_retries} retries): {e}"
                    ),
                    "validation",
                )
                finished = True
                break
            await transcript.append_user(
                f"Your response failed validation: {e}. "
                "Please correct your output and try again.",
                system=True,
            )
            next_attempt_kind = "schema_repair"
            continue
        call.response = parsed
        call.status = StructuredCallStatus.COMPLETED
        finished = True
        break

    if not finished:
        if meter is not None:
            reached = f"reached the limit of {max_turns} model turns"
            _budget_stop(call, meter, BudgetExceeded(reached, limit="max_turns"))
        else:
            call.status = StructuredCallStatus.TURN_LIMITED
            call.error = f"No valid output after {spec.max_turns} turns"

    if meter is not None:
        call.metadata = {**(call.metadata or {}), "budget": meter.summary(call)}
    await transcript.finish()
    call.error = call.error[:MAX_ERROR_CHARS]
    if (call.metadata or {}).get("pending_attention") and apps.is_installed(
        "django_ergo.attention"
    ):
        # Serialize persistence against item closure when attention is installed.
        from django_ergo.attention.service import persist_attention_suspension

        await sync_to_async(persist_attention_suspension, thread_sensitive=True)(call)
    else:
        await call.asave()
    if approvals:
        await sync_to_async(_lifecycle_approvals, thread_sensitive=True)(
            call, approvals, "blocker_created"
        )
    return StructuredCallResult(
        call=call,
        parsed=parsed,
        approvals=approvals,
        attempts=tuple(run.attempts),
    )


async def _accept(run: _Run) -> BaseModel:
    """Complete the call with the output tool's accepted answer."""
    call, parsed = run.call, run.submit.accepted
    call.response = parsed.model_dump(mode="json")
    call.status = StructuredCallStatus.COMPLETED
    # Close the turn with the response as plain assistant text, so chat turns
    # and history readers see the answer.
    response_text = _response_text(parsed, call.response)
    if response_text:
        await run.transcript.append_response_text(response_text)
        if isinstance(run.transcript, _SessionTranscript):
            from django_ergo.conversation.message_tags import notify_message_created

            reply_msg = (
                await run.transcript.session.messages.filter(role="assistant")
                .prefetch_related("content_blocks")
                .order_by("-sequence")
                .afirst()
            )
            if reply_msg is not None:
                await sync_to_async(notify_message_created, thread_sensitive=True)(
                    reply_msg
                )
    return parsed


async def _take_text_answer(run: _Run, events) -> tuple[bool, str | None]:
    """Take a plain-text answer as the output tool's call, if the spec allows it.

    Models sometimes answer in plain text even when every turn in their
    history ends with the output tool. Nudging them costs a second model call
    for the same answer; storing the text as the tool call keeps the history
    showing only answers given through the tool.

    Returns ``(accepted, validation_error)``.
    """
    spec = run.spec
    text = "".join(e.text for e in events if e.event_type == "text" and e.text)
    if spec.text_output is None or not text.strip():
        return False, None
    try:
        arguments = spec.text_output(text.strip())
    except ValueError as exc:
        run.submit.validation_failures += 1
        return False, str(exc)
    try:
        run.submit.execute_tool(spec.output_tool_name, arguments)
    except ValueError as exc:
        return False, str(exc)
    call_id = f"ergo_text_{uuid.uuid4().hex[:16]}"
    await run.transcript.answer_as_tool_call(call_id, spec.output_tool_name, arguments)
    run.call.metadata = {**(run.call.metadata or {}), "text_answer": True}
    return True, None


def _engine(spec: StructuredCallSpec, engine_spec: EngineSpec | None) -> Engine:
    base = engine_spec or get_default_engine_spec()
    config = dict(base.config)
    if spec.max_tokens is not None:
        config["max_tokens"] = spec.max_tokens
    if spec.thinking_level is not None:
        config["thinking_level"] = spec.thinking_level
    if spec.thinking_budget is not None:
        config["thinking_budget"] = spec.thinking_budget
    return build_engine(EngineSpec(base.engine_type, base.transport_type, config))


async def _session_engine(
    spec: StructuredCallSpec,
    session: ConversationSession,
    engine: Engine | None,
    engine_spec: EngineSpec | None = None,
) -> Engine:
    if engine is None and engine_spec is not None:
        engine = _engine(spec, engine_spec)
    elif engine is None:
        from django_ergo.conversation.manager import SessionManager

        engine = await SessionManager().get_engine(session)
        if spec.max_tokens is not None:
            engine.max_tokens = spec.max_tokens
        if spec.thinking_level is not None and hasattr(engine, "thinking_level"):
            engine.thinking_level = spec.thinking_level
        if spec.thinking_budget is not None and hasattr(engine, "thinking_budget"):
            engine.thinking_budget = spec.thinking_budget
    # Any engine can take a session's next turn (messages are engine-neutral);
    # note the one this turn runs on.
    engine_type = getattr(engine, "engine_type", "") or session.engine_type
    transport = getattr(engine, "transport_type", "") or session.transport_type
    if (engine_type, transport) != (session.engine_type, session.transport_type):
        session.engine_type, session.transport_type = engine_type, transport
        await session.asave(update_fields=["engine_type", "transport_type"])
    return engine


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


def _append_nonempty_str(value: Any, parts: list[str]) -> None:
    if isinstance(value, str) and value:
        parts.append(value)


def _collect_tool_call_names(call: dict[str, Any], parts: list[str]) -> None:
    _append_nonempty_str(call.get("tool_name"), parts)
    _append_nonempty_str(call.get("name"), parts)
    fn = call.get("function")
    if isinstance(fn, dict):
        _append_nonempty_str(fn.get("tool_name"), parts)
        _append_nonempty_str(fn.get("name"), parts)


def _collect_nested_text_fields(
    block: dict[str, Any], keys: tuple[str, ...], parts: list[str]
) -> None:
    for key in keys:
        nested = block.get(key)
        if isinstance(nested, str | list | tuple):
            _collect_text_values(nested, parts)


def _collect_dict_text_values(block: dict[str, Any], parts: list[str]) -> None:
    raw_type = block.get("type")
    block_type = raw_type if isinstance(raw_type, str) or raw_type is None else ""
    if block_type in _NON_TEXT_BLOCK_TYPES:
        return
    if block_type in _TOOL_CALL_BLOCK_TYPES or isinstance(block.get("function"), dict):
        _collect_tool_call_names(block, parts)
        return
    if block_type == "tool_result" or block.get("role") == "tool":
        _append_nonempty_str(block.get("tool_name"), parts)
        _append_nonempty_str(block.get("name"), parts)
        _append_nonempty_str(block.get("text"), parts)
        _collect_nested_text_fields(block, ("content",), parts)
        return
    if block_type not in _TEXT_BLOCK_TYPES:
        return

    _append_nonempty_str(block.get("text"), parts)
    _append_nonempty_str(block.get("tool_name"), parts)
    _collect_nested_text_fields(block, ("content", "parts"), parts)
    tool_calls = block.get("tool_calls")
    if isinstance(tool_calls, list | tuple):
        for tool_call in tool_calls:
            if isinstance(tool_call, dict):
                _collect_tool_call_names(tool_call, parts)


def _collect_text_values(value: Any, parts: list[str]) -> None:
    """Extract only conversational text and tool names for skill-pruning checks."""
    if isinstance(value, str):
        _append_nonempty_str(value, parts)
    elif isinstance(value, list | tuple):
        for item in value:
            _collect_text_values(item, parts)
    elif isinstance(value, dict):
        _collect_dict_text_values(value, parts)


def _prune_compacted_skills(toolkits, session, engine, upto_sequence, message):
    """Keep skills named in the retained tail or the incoming turn."""
    skills = [
        kit for kit in toolkits if callable(getattr(kit, "prune_compacted", None))
    ]
    if not skills:
        return
    try:
        rows = engine.history_rows(session, upto_sequence)
        parts: list[str] = []
        _collect_text_values([message, *[item for _, item in rows]], parts)
        retained = "\n".join(parts)
        for skillset in skills:
            skillset.prune_compacted(retained)
    except Exception:
        log.exception(
            "Could not prune skills after compaction for session %s", session.pk
        )


async def _extra_system(
    spec: StructuredCallSpec, context_builder
) -> tuple[str, list[dict]]:
    parts = []
    sections = []
    if context_builder is not None:
        built = await sync_to_async(context_builder.build, thread_sensitive=True)()
        parts.append(built.text)
        sections = [
            {
                "title": section.title,
                "tokens": section.tokens,
                "complete": section.complete,
                "text": section.body[:20_000],
                **({"details": section.details} if section.details else {}),
            }
            for section in built.sections
        ]
    parts.append(spec.system_prompt)
    return "\n\n".join(p for p in parts if p), sections


async def _session_people(session: ConversationSession):
    def load():
        return session.user, session.workflow

    return await sync_to_async(load, thread_sensitive=True)()


def _should_skip_delegated_compaction(
    session: ConversationSession, active: Engine, metadata: dict | None
) -> bool:
    from django_ergo.conversation.delegate import DELEGATE_FORBIDDEN_ENVELOPE_KEYS
    from django_ergo.conversation.delegate import owner_only_decision

    if getattr(active, "hard_refusal", ""):
        return True
    if any(key in (metadata or {}) for key in DELEGATE_FORBIDDEN_ENVELOPE_KEYS):
        return True
    reason, _ = owner_only_decision(
        session,
        str(getattr(active, "owner", "") or ""),
        bot_owner_only=getattr(active, "bot_owner_only", None),
    )
    return bool(reason)


async def _resolve_session_pre_seeds(
    session: ConversationSession,
    spec: StructuredCallSpec,
    pre_seeds: list[PreSeedCall],
) -> tuple[list[PreSeedCall], bool, bool]:
    from django_ergo.conversation.compaction import latest_compaction

    current = await sync_to_async(latest_compaction)(session)
    seeded = session.structured_calls.filter(kind=spec.kind, metadata__seeded=True)
    if current:
        seeded = seeded.filter(first_sequence__gt=current.upto_sequence)
    session_seeds = [s for s in pre_seeds if not getattr(s, "per_turn", False)]
    turn_seeds = [s for s in pre_seeds if getattr(s, "per_turn", False)]
    run_session_seeds = bool(session_seeds) and (
        spec.pre_seed_each_turn or not await seeded.aexists()
    )
    resolved = [*(session_seeds if run_session_seeds else ()), *turn_seeds]
    return resolved, bool(resolved), run_session_seeds


@budgeted
async def run_structured_call(  # noqa: C901, PLR0913
    spec: StructuredCallSpec,
    message: str | Sequence[str | MediaPart],
    *,
    user=None,
    session: ConversationSession | None = None,
    engine: Engine | None = None,
    engine_spec: EngineSpec | None = None,
    workflow=None,
    metadata: dict | None = None,
    attachments: list[Attachment] | None = None,
    media: Sequence[MediaPart] | None = None,
    parent: StructuredCall | None = None,
    context_builder: ContextBuilder | None = None,
    allow_approvals: bool = False,
    control: TurnControl | None = None,
    compaction_engine_factory: Callable[[], Engine] | None = None,
    allow_public_compaction_factory: bool = False,
) -> StructuredCallResult:
    """Make one structured call, standalone or as a turn of ``session``.

    Failures (API errors, turn limit, unparseable output) are recorded on the
    returned call rather than raised. With ``allow_approvals``, a tool that
    needs approval pauses the call (status ``awaiting_approval``) and
    ``resume_structured_call`` continues it; otherwise such tools are
    refused. ``context_builder`` (sessions only) adds its context to every
    model call of this turn. ``control`` can steer or stop the call between
    steps (see the module docstring). A spec with a ``budget`` is held to it
    (see ``conversation.budget``): no compaction, retries or approvals, only its
    allowed tools, and each limit ends the call as ``failed`` (category ``budget``).
    """
    message_text, normalized_media = _normalize_message_and_media(message, media)
    pre_seeds = await sync_to_async(spec.all_pre_seeds, thread_sensitive=True)()
    if session is not None:
        active = await _session_engine(spec, session, engine, engine_spec)
        # A summary is a model request outside the budget. Delegated turns
        # launch a fresh headless subprocess each turn and still need rolling
        # compaction (via a non-delegated ancillary engine), except when the
        # turn is already refused or carries private/forbidden envelopes.
        delegated = bool(getattr(active, "delegates_turn", False))
        skip_delegated_compaction = False
        if delegated and spec.budget is None:
            skip_delegated_compaction = await sync_to_async(
                _should_skip_delegated_compaction, thread_sensitive=True
            )(session, active, metadata)
        if spec.budget is None and not skip_delegated_compaction:
            compacted = await maybe_compact(
                session,
                active,
                engine_factory=compaction_engine_factory,
                allow_public_factory=allow_public_compaction_factory,
            )
            if compacted is not None:
                await sync_to_async(_prune_compacted_skills, thread_sensitive=True)(
                    spec.toolkits,
                    session,
                    active,
                    compacted.upto_sequence,
                    message_text,
                )
        pre_seeds, seed, mark_seeded = await _resolve_session_pre_seeds(
            session, spec, pre_seeds
        )
        metadata = dict(metadata or {})
        metadata["subscription"] = (
            getattr(active, "transport_type", "") == "cli"
            or getattr(active, "engine_type", "") == "antigravity"
        )
        if not delegated and mark_seeded:
            metadata["seeded"] = True
        call = await StructuredCall.objects.acreate(
            kind=spec.kind,
            user_id=session.user_id,
            session=session,
            parent=parent,
            request=message_text,
            engine_type=session.engine_type,
            model_name=(getattr(active, "model", "") or "")[:100],
            first_sequence=None if delegated else await anext_sequence(session),
            metadata=metadata,
        )
        if spec.toolkits:
            await record_kb_usage(session, spec.toolkits)
        transcript = _SessionTranscript(
            active, call, await _extra_system(spec, context_builder)
        )
        session_user, workflow = await _session_people(session)
        user = session_user
    else:
        active = engine or _engine(spec, engine_spec)
        history = list(parent.transcript) if parent is not None else []
        seed = not history or any(getattr(s, "per_turn", False) for s in pre_seeds)
        mark_seeded = False
        if history:
            pre_seeds = [s for s in pre_seeds if getattr(s, "per_turn", False)]
        call = await StructuredCall.objects.acreate(
            kind=spec.kind,
            user=user,
            parent=parent,
            request=message_text,
            engine_type=getattr(active, "engine_type", ""),
            model_name=(getattr(active, "model", "") or "")[:100],
            system_prompt=spec.system_prompt,
            metadata={
                **(metadata or {}),
                "subscription": (
                    getattr(active, "transport_type", "") == "cli"
                    or getattr(active, "engine_type", "") == "antigravity"
                ),
            },
        )
        transcript = _MemoryTranscript(active, call, history)

    run = _Run(active, transcript, call, spec, user, workflow, allow_approvals, control)
    await _record_tools(call, spec)

    seeded_once = False

    async def _seed_initial_turn() -> None:
        nonlocal seeded_once
        if seeded_once:
            return
        seeded_once = True
        await _seed_initial_call(
            session=session,
            call=call,
            transcript=transcript,
            message=message_text,
            attachments=attachments,
            media=normalized_media,
            seed=seed,
            mark_seeded=mark_seeded,
            pre_seeds=pre_seeds,
            tag_catalog=getattr(context_builder, "tag_catalog", None),
        )

    if getattr(active, "delegates_turn", False):
        return await _delegated_or_fallback(
            run,
            session=session,
            initial_seed=_seed_initial_turn,
            compaction_engine_factory=compaction_engine_factory,
            allow_public_compaction_factory=allow_public_compaction_factory,
            context_builder=context_builder,
        )
    await _seed_initial_turn()
    return await _loop(run)


async def _seed_initial_call(  # noqa: PLR0913
    *,
    session: ConversationSession | None,
    call: StructuredCall,
    transcript,
    message: str,
    attachments: list[Attachment] | None,
    media: list[MediaPart] | None = None,
    seed: bool,
    mark_seeded: bool = False,
    pre_seeds: list,
    tag_catalog=None,
) -> None:
    if session is not None:
        if (
            call.first_sequence is not None
            and await session.messages.filter(
                sequence__gte=call.first_sequence, role="user"
            ).aexists()
        ):
            return
        if call.first_sequence is None:
            call.first_sequence = await anext_sequence(session)
            update_fields = ["first_sequence"]
            if mark_seeded:
                call.metadata = {**(call.metadata or {}), "seeded": True}
                update_fields.append("metadata")
            await call.asave(update_fields=update_fields)
        await transcript.append_initial_user(message, attachments, media=media)
        active_tag_scope = (call.metadata or {}).get("active_tag_scope") or ()
        if active_tag_scope:
            from django_ergo.conversation.message_tags import set_message_tags

            user_msg = (
                await session.messages.filter(
                    sequence__gte=call.first_sequence, role="user"
                )
                .order_by("sequence")
                .afirst()
            )
            if user_msg is not None:
                await sync_to_async(set_message_tags, thread_sensitive=True)(
                    user_msg,
                    add=list(active_tag_scope),
                    source="lens",
                    catalog=tag_catalog,
                    ignore_unknown=tag_catalog is None,
                )
        if (call.metadata or {}).get("thread_message"):
            await sync_to_async(_lifecycle_thread_turn, thread_sensitive=True)(
                call, "started"
            )
    else:
        await transcript.append_user(message, attachments, media=media)
    if seed and pre_seeds:
        await transcript.append_tool_exchange(await _run_pre_seeds(pre_seeds))


async def _delegated_or_fallback(  # noqa: PLR0913
    run: _Run,
    *,
    session,
    initial_seed=None,
    compaction_engine_factory=None,
    allow_public_compaction_factory: bool = False,
    context_builder: ContextBuilder | None = None,
) -> StructuredCallResult:
    from django_ergo.conversation.delegate import DelegatePreStartFallback

    try:
        return await _delegated(run, initial_seed=initial_seed)
    except DelegatePreStartFallback as fb:
        fb_spec = EngineSpec(**fb.fallback_spec)
        fb_engine = _engine(run.spec, fb_spec)
        compacted = None
        if session is not None:
            fb_engine = await _session_engine(run.spec, session, fb_engine)
            if run.spec.budget is None:
                compacted = await maybe_compact(
                    session,
                    fb_engine,
                    engine_factory=compaction_engine_factory,
                    allow_public_factory=allow_public_compaction_factory,
                )
                if compacted is not None:
                    await sync_to_async(_prune_compacted_skills, thread_sensitive=True)(
                        run.spec.toolkits,
                        session,
                        fb_engine,
                        compacted.upto_sequence,
                        run.call.request or "",
                    )
        call = run.call
        call.engine_type = getattr(fb_engine, "engine_type", "") or call.engine_type
        call.model_name = (getattr(fb_engine, "model", "") or "")[:100]
        call.metadata = {
            **(call.metadata or {}),
            "subscription": (
                getattr(fb_engine, "transport_type", "") == "cli"
                or getattr(fb_engine, "engine_type", "") == "antigravity"
            ),
            "delegate_skipped": {
                "reason": fb.reason,
                "stage": fb.stage,
                "fallback_engine": f"{fb_spec.engine_type}/{fb_spec.transport_type}",
            },
        }
        await call.asave(update_fields=["engine_type", "model_name", "metadata"])
        run.transcript.engine = fb_engine
        if compacted is not None:
            run.transcript.extra_system, run.transcript.sections = await _extra_system(
                run.spec, context_builder
            )
            await _record_tools(call, run.spec)
        if initial_seed is not None:
            await initial_seed()
        fb_run = _Run(
            fb_engine,
            run.transcript,
            call,
            run.spec,
            run.user,
            run.workflow,
            run.allow_approvals,
            run.control,
        )
        return await _loop(fb_run)


async def _delegated(
    run: _Run, *, continuation=None, initial_seed=None
) -> StructuredCallResult:
    """An external agent runs the whole turn (conversation.delegate)."""
    from django_ergo.conversation.delegate import DelegatePreStartFallback
    from django_ergo.conversation.delegate import run_delegated

    call = run.call
    token = current_call.set(call)
    try:
        with _observed(call):
            return await run_delegated(
                run, continuation=continuation, initial_seed=initial_seed
            )
    except DelegatePreStartFallback:
        raise
    except BaseException as e:
        if call.status == StructuredCallStatus.IN_PROGRESS:
            _fail(call, f"Crashed: {e!r}"[:MAX_ERROR_CHARS], "crash")
            with contextlib.suppress(Exception):
                await call.asave()
        raise
    finally:
        current_call.reset(token)


def _current_pending_review(call_id, pending, *, claimed=False, tool_id=None):  # noqa: PLR0911
    """Verify the current unexecuted batch against its durable transcript."""
    from django_ergo.conversation.tool_dispatch import current_tool_invocation

    row = StructuredCall.objects.select_related("session").get(pk=call_id)
    expected = (
        StructuredCallStatus.IN_PROGRESS
        if claimed
        else StructuredCallStatus.AWAITING_APPROVAL
    )
    metadata = row.metadata or {}
    if (
        row.status != expected
        or row.session_id is None
        or row.first_sequence is None
        or row.last_sequence is None
        or not isinstance(pending, list)
        or not pending
        or approval_pending_digest(metadata.get("pending_approvals"))
        != approval_pending_digest(pending)
    ):
        return False
    if any(
        not isinstance(item, dict)
        or not isinstance(item.get("id"), str)
        or not item["id"]
        or not isinstance(item.get("name"), str)
        or not isinstance(item.get("input"), dict)
        or item.get("preview_error")
        for item in pending
    ):
        return False
    ids = [item["id"] for item in pending]
    if len(ids) != len(set(ids)) or (tool_id is not None and tool_id not in ids):
        return False
    receipts = metadata.get("tool_invocations", {})
    if not isinstance(receipts, dict) or any(
        key in receipts
        and not (
            receipts[key].get("status") == "claimed"
            and current_tool_invocation.get()
            == (str(row.pk), key, receipts[key].get("signature"))
        )
        for key in ([tool_id] if tool_id else ids)
    ):
        return False
    if (
        row.session.structured_calls.exclude(pk=row.pk)
        .filter(created_at__gte=row.created_at)
        .exists()
        or row.session.messages.filter(sequence__gt=row.last_sequence).exists()
    ):
        return False
    blocks = MessageBlock.objects.filter(message__session_id=row.session_id)
    for item in pending:
        uses = list(
            blocks.filter(block_type="tool_use", tool_use_id=item["id"]).values_list(
                "message__sequence", "tool_name", "tool_input"
            )
        )
        if (
            len(uses) != 1
            or not row.first_sequence <= uses[0][0] <= row.last_sequence
            or uses[0][1] != item["name"]
            or approval_pending_digest(uses[0][2])
            != approval_pending_digest(item["input"])
            or blocks.filter(
                block_type="tool_result", tool_result_for=item["id"]
            ).exists()
        ):
            return False
    return True


def _delegate_tool_revision_matches(toolkits, item: dict, revisions) -> bool:
    """Verify the live tool implementation/config matches the approved digest."""
    import hmac

    from django_ergo.conversation.toolkit import tool_revision_for

    if not isinstance(revisions, dict):
        return False
    expected = revisions.get(item.get("id"))
    if not isinstance(expected, str) or not expected:
        return False
    current = tool_revision_for(toolkits, str(item.get("name") or ""))
    return bool(current) and hmac.compare_digest(current, expected)


def _delegate_approval_expired(metadata: dict | None, *, now=None) -> bool:
    """Whether a delegated approval card is missing or past its expiry timestamp."""
    from datetime import UTC
    from datetime import datetime

    meta = metadata or {}
    raw = meta.get("delegate_approval_expires_at") or (
        (meta.get("delegate_approval_recovery") or {}).get("expires_at")
    )
    if not raw or not isinstance(raw, str):
        return True
    try:
        expires = datetime.fromisoformat(raw)
    except ValueError:
        return True
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    current = timezone.now() if now is None else now
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return expires <= current


def _claim_pending_review(call, pending, claimed_at, *, delegate_batch=None):
    with transaction.atomic():
        row = StructuredCall.objects.select_for_update().get(pk=call.pk)
        if not _current_pending_review(call.pk, pending):
            return False
        metadata = dict(row.metadata or {})
        if delegate_batch is not None:
            from django_ergo.conversation.delegate import (
                DELEGATE_FORBIDDEN_ENVELOPE_KEYS,
            )

            revisions = metadata.get("delegate_tool_revisions")
            approving_any = any(
                value is True
                for value in (delegate_batch.get("decisions") or {}).values()
            )
            if (
                any(key in metadata for key in DELEGATE_FORBIDDEN_ENVELOPE_KEYS)
                or (
                    approving_any
                    and _delegate_approval_expired(metadata, now=claimed_at)
                )
                or delegate_batch
                not in metadata.get("authenticated_approval_decisions", [])
                or delegate_batch.get("call_id") != str(call.pk)
                or delegate_batch.get("pending_sha256")
                != approval_pending_digest(pending)
                or delegate_batch.get("shown_verified") is not True
                or not delegate_batch.get("id")
                or not row.session.user_id
                or not row.session.user.is_active
                or str(delegate_batch.get("actor_id")) != str(row.session.user_id)
                or (
                    approving_any
                    and (
                        not isinstance(revisions, dict)
                        or any(
                            delegate_batch["decisions"].get(item.get("id")) is True
                            and not (
                                isinstance(revisions.get(item.get("id")), str)
                                and revisions.get(item.get("id"))
                            )
                            for item in pending
                        )
                    )
                )
            ):
                return False
            metadata["delegate_approval_recovery"] = {
                "batch_id": delegate_batch["id"],
                "pending": copy.deepcopy(pending),
                "decisions": copy.deepcopy(delegate_batch["decisions"]),
                "tool_revisions": copy.deepcopy(revisions)
                if isinstance(revisions, dict)
                else {},
                "expires_at": metadata.get("delegate_approval_expires_at", ""),
                "phase": "approval_claimed",
            }
        return bool(
            StructuredCall.objects.filter(
                pk=call.pk, status=StructuredCallStatus.AWAITING_APPROVAL
            ).update(
                status=StructuredCallStatus.IN_PROGRESS,
                updated_at=claimed_at,
                metadata=metadata,
            )
        )


def _mark_delegate_continuation(call, *, fence=None):
    """Reserve the fresh delegate segment once before it can have effects."""
    with transaction.atomic():
        ConversationSession.objects.select_for_update(no_key=True).get(
            pk=call.session_id
        )
        row = StructuredCall.objects.select_for_update().get(pk=call.pk)
        metadata = dict(row.metadata or {})
        journal = dict(metadata.get("delegate_approval_recovery") or {})
        if (
            row.status != StructuredCallStatus.IN_PROGRESS
            or journal.get("phase") != "result_persisted"
        ):
            return False
        if fence is not None:
            try:
                if fence():
                    return False
            except Exception:  # noqa: BLE001 — uncertain control fails closed
                return False
        pending = journal.get("pending") or []
        if len(pending) != 1:
            return False
        later = list(
            MessageBlock.objects.filter(
                message__session_id=row.session_id,
                message__sequence__gt=row.last_sequence,
            ).values_list("block_type", "tool_result_for")
        )
        if later != [("tool_result", pending[0].get("id"))]:
            return False
        journal["phase"] = "delegate_started"
        metadata["delegate_approval_recovery"] = journal
        row.metadata = metadata
        row.save(update_fields=["metadata"])
        call.metadata = metadata
        return True


def _persist_delegate_result_marker(call):
    """Merge the result phase into the durable row without losing tool receipts."""
    expected = ((call.metadata or {}).get("delegate_approval_recovery") or {}).get(
        "batch_id"
    )
    with transaction.atomic():
        row = StructuredCall.objects.select_for_update().get(pk=call.pk)
        metadata = dict(row.metadata or {})
        journal = dict(metadata.get("delegate_approval_recovery") or {})
        if (
            row.status != StructuredCallStatus.IN_PROGRESS
            or not expected
            or journal.get("batch_id") != expected
            or journal.get("phase") not in {"approval_claimed", "result_persisted"}
        ):
            return False
        metadata.pop("pending_approvals", None)
        journal["phase"] = "result_persisted"
        metadata["delegate_approval_recovery"] = journal
        row.metadata = metadata
        row.save(update_fields=["metadata"])
        call.metadata = metadata
        return True


async def _append_delegate_result_once(call, item, result, is_error):
    """Store one result under the session lock, or accept an identical prior one."""
    from django_ergo.conversation.messages import next_sequence
    from django_ergo.conversation.messages import tool_result_content
    from django_ergo.conversation.models import SessionMessage

    content = await tool_result_content(call.session, result)

    def store():
        with transaction.atomic():
            session = ConversationSession.objects.select_for_update(no_key=True).get(
                pk=call.session_id
            )
            row = StructuredCall.objects.select_for_update().get(pk=call.pk)
            journal = (row.metadata or {}).get("delegate_approval_recovery") or {}
            if (
                row.status != StructuredCallStatus.IN_PROGRESS
                or journal.get("phase") not in {"approval_claimed", "result_persisted"}
                or journal.get("pending") != [item]
            ):
                return False
            existing = list(
                MessageBlock.objects.filter(
                    message__session_id=session.pk,
                    block_type="tool_result",
                    tool_result_for=item["id"],
                ).values_list("tool_result_content", "is_error")
            )
            if existing:
                return existing == [(content, is_error)]
            message = SessionMessage.objects.create(
                session=session, role="user", sequence=next_sequence(session)
            )
            MessageBlock.objects.create(
                message=message,
                sequence=0,
                block_type="tool_result",
                tool_result_for=item["id"],
                tool_result_content=content,
                is_error=is_error,
            )
            return True

    return await sync_to_async(store, thread_sensitive=True)()


def _delegated_recovery_evidence(call_id):  # noqa: C901, PLR0911, PLR0912
    """Validate one abandoned approval without trusting its model or caller."""
    import hashlib
    import json

    from django_ergo.conversation.delegate import DELEGATE_FORBIDDEN_ENVELOPE_KEYS

    row = StructuredCall.objects.select_related("session").get(pk=call_id)
    meta = row.metadata or {}
    if any(key in meta for key in DELEGATE_FORBIDDEN_ENVELOPE_KEYS):
        return None
    journal = meta.get("delegate_approval_recovery") or {}
    pending = journal.get("pending")
    decisions = journal.get("decisions")
    if (
        row.status != StructuredCallStatus.IN_PROGRESS
        or row.engine_type != "antigravity"
        or row.session_id is None
        or row.session.user_id is None
        or not row.session.user.is_active
        or row.first_sequence is None
        or row.last_sequence is None
        or journal.get("phase") not in {"approval_claimed", "result_persisted"}
        or not isinstance(pending, list)
        or len(pending) != 1
        or not isinstance(pending[0], dict)
        or not isinstance(decisions, dict)
    ):
        return None
    item = pending[0]
    tool_id = item.get("id")
    name = item.get("name")
    args = item.get("input")
    if (
        not isinstance(tool_id, str)
        or not tool_id
        or not isinstance(name, str)
        or not isinstance(args, dict)
        or item.get("preview_error")
        or set(decisions) != {tool_id}
        or type(decisions[tool_id]) is not bool
    ):
        return None
    batch = next(
        (
            b
            for b in meta.get("authenticated_approval_decisions", [])
            if isinstance(b, dict) and b.get("id") == journal.get("batch_id")
        ),
        None,
    )
    if (
        not batch
        or batch.get("shown_verified") is not True
        or batch.get("call_id") != str(row.pk)
        or str(batch.get("actor_id")) != str(row.session.user_id)
        or batch.get("decisions") != decisions
        or batch.get("pending_sha256") != approval_pending_digest(pending)
        or row.session.structured_calls.exclude(pk=row.pk)
        .filter(created_at__gte=row.created_at)
        .exists()
    ):
        return None
    blocks = MessageBlock.objects.filter(message__session_id=row.session_id)
    uses = list(
        blocks.filter(block_type="tool_use", tool_use_id=tool_id).values_list(
            "message__sequence", "tool_name", "tool_input"
        )
    )
    if (
        len(uses) != 1
        or not row.first_sequence <= uses[0][0] <= row.last_sequence
        or uses[0][1] != name
        or approval_pending_digest(uses[0][2]) != approval_pending_digest(args)
    ):
        return None
    later = list(
        blocks.filter(message__sequence__gt=row.last_sequence).values_list(
            "block_type", "tool_result_for", "tool_result_content", "is_error"
        )
    )
    if len(later) > 1 or any(b[0] != "tool_result" or b[1] != tool_id for b in later):
        return None
    receipt = (meta.get("tool_invocations") or {}).get(tool_id)
    if receipt is not None:
        signature = hashlib.sha256(
            json.dumps([name, args], sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        if (
            not isinstance(receipt, dict)
            or receipt.get("signature") != signature
            or decisions[tool_id] is not True
        ):
            return None
        if receipt.get("status") == "claimed":
            return {"state": "unknown"}
        if (
            receipt.get("status") != "completed"
            or receipt.get("recoverable") is not True
        ):
            return {"state": "unknown"}
        result, is_error = receipt.get("result"), receipt.get("is_error")
        if type(is_error) is not bool:
            return None
    elif decisions[tool_id]:
        revisions = journal.get("tool_revisions")
        if not isinstance(revisions, dict):
            revisions = meta.get("delegate_tool_revisions")
        if (
            later
            or journal["phase"] != "approval_claimed"
            or not isinstance(revisions, dict)
            or not isinstance(revisions.get(tool_id), str)
            or not revisions.get(tool_id)
        ):
            return None
        return {
            "state": "unstarted",
            "pending": pending,
            "batch": batch,
            "tool_revisions": dict(revisions),
        }
    else:
        result, is_error = "The user declined this tool call.", True
    if later and (later[0][2] != str(result) or later[0][3] is not is_error):
        return None
    if journal["phase"] == "result_persisted" and not later:
        return None
    return {
        "state": "result",
        "pending": pending,
        "batch": batch,
        "result": result,
        "is_error": is_error,
        "recorded": bool(later),
    }


def _fail_delegated_in_progress(call, error: str, category: str) -> bool:
    """Conditionally fail an IN_PROGRESS delegated call without overwriting metadata.

    Using a narrow, locked UPDATE preserves any concurrently written durable
    receipts (such as ``metadata["tool_invocations"]``) and avoids clobbering
    an already-terminal call status.
    """
    now = timezone.now()
    with transaction.atomic():
        updated = StructuredCall.objects.filter(
            pk=call.pk, status=StructuredCallStatus.IN_PROGRESS
        ).update(
            status=StructuredCallStatus.FAILED,
            error=error[:MAX_ERROR_CHARS],
            error_category=category,
            updated_at=now,
        )
    call.refresh_from_db()
    return bool(updated)


@budgeted
async def recover_delegated_approval(  # noqa: C901, PLR0912, PLR0913, PLR0915
    spec: StructuredCallSpec,
    call: StructuredCall,
    *,
    engine: Engine,
    workflow=None,
    context_builder: ContextBuilder | None = None,
    control: TurnControl | None = None,
) -> StructuredCallResult:
    """Resume a dead approval without re-executing a started tool or delegate."""
    from django_ergo.conversation.delegate import owner_only_refusal

    evidence = await sync_to_async(_delegated_recovery_evidence, thread_sensitive=True)(
        call.pk
    )
    call = await StructuredCall.objects.select_related("session").aget(pk=call.pk)
    if call.status != StructuredCallStatus.IN_PROGRESS:
        msg = "Delegated approval is no longer in progress"
        raise StructuredCallError(msg)
    session = call.session
    reason = ""
    category = "reconciliation"
    if not evidence or session is None or not getattr(engine, "delegates_turn", False):
        reason = "Delegated approval recovery could not validate the original decision and transcript."
    elif getattr(engine, "hard_refusal", ""):
        reason = f"Refused to run this turn on agy: {engine.hard_refusal}."
        category = "policy"
    elif evidence["state"] == "unknown":
        reason = "The approved tool may have started; its outcome is unknown. Reconcile the external action before retrying."
    elif await sync_to_async(owner_only_refusal, thread_sensitive=True)(
        session,
        engine.owner,
        bot_owner_only=getattr(engine, "bot_owner_only", None),
    ):
        reason = "Delegated approval recovery no longer has owner-only scope."
    elif (
        callable(getattr(control, "pending", None))
        and await sync_to_async(control.pending, thread_sensitive=True)()
    ):
        reason = "The request changed before delegated approval recovery."
    if reason:
        await sync_to_async(_fail_delegated_in_progress, thread_sensitive=True)(
            call, reason, category
        )
        return StructuredCallResult(call=call, parsed=None)

    transcript = _SessionTranscript(
        engine, call, await _extra_system(spec, context_builder)
    )
    user, workflow = await _session_people(session)
    run = _Run(
        engine,
        transcript,
        call,
        spec,
        user,
        workflow,
        allow_approvals=True,
        control=control,
    )
    item = evidence["pending"][0]
    batch = evidence["batch"]
    if evidence["state"] == "unstarted":
        if _delegate_approval_expired(call.metadata):
            await sync_to_async(_fail_delegated_in_progress, thread_sensitive=True)(
                call,
                "The delegated approval expired before recovery; the tool was not run.",
                "reconciliation",
            )
            return StructuredCallResult(call=call, parsed=None)
        if not run.needs_approval(item["name"]):
            await sync_to_async(_fail_delegated_in_progress, thread_sensitive=True)(
                call,
                "The approved tool is no longer approval-gated; it was not run.",
                "reconciliation",
            )
            return StructuredCallResult(call=call, parsed=None)
        if not _delegate_tool_revision_matches(
            run.toolkits, item, evidence.get("tool_revisions")
        ):
            await sync_to_async(_fail_delegated_in_progress, thread_sensitive=True)(
                call,
                "The approved tool's implementation or configuration changed before recovery; it was not run.",
                "reconciliation",
            )
            return StructuredCallResult(call=call, parsed=None)

        def fence():
            return (
                (callable(getattr(control, "pending", None)) and control.pending())
                or _delegate_approval_expired(call.metadata)
                or not _delegate_tool_revision_matches(
                    run.toolkits, item, evidence.get("tool_revisions")
                )
                or not _current_pending_review(
                    call.pk, evidence["pending"], claimed=True, tool_id=item["id"]
                )
            )

        token = approval_decision.set(
            {
                "id": batch["id"],
                "actor_id": batch["actor_id"],
                "call_id": batch["call_id"],
                "tool_use_id": item["id"],
            }
        )
        batch_token = authenticated_approval_batch.set(batch)
        try:
            result, is_error = await run.run_tool(
                item["name"], item["input"], item["id"], fence=fence, force_once=True
            )
        finally:
            authenticated_approval_batch.reset(batch_token)
            approval_decision.reset(token)
        if result is _REVOKED:
            await sync_to_async(_fail_delegated_in_progress, thread_sensitive=True)(
                call,
                "The request changed before the approved tool started.",
                "reconciliation",
            )
            return StructuredCallResult(call=call, parsed=None)
        recorded = False
    else:
        result, is_error, recorded = (
            evidence["result"],
            evidence["is_error"],
            evidence["recorded"],
        )
    if not recorded:
        if not await _append_delegate_result_once(call, item, result, is_error):
            msg = "Delegated approval result was superseded"
            raise StructuredCallError(msg)
    if not await sync_to_async(_persist_delegate_result_marker, thread_sensitive=True)(
        call
    ):
        msg = "Delegated approval result was superseded"
        raise StructuredCallError(msg)
    if not await sync_to_async(_mark_delegate_continuation, thread_sensitive=True)(
        call, fence=getattr(control, "pending", None)
    ):
        msg = "Delegated approval recovery was already continued"
        raise StructuredCallError(msg)
    return await _delegated(
        run,
        continuation=[{"name": item["name"], "result": result, "is_error": is_error}],
    )


@budgeted
async def resume_structured_call(  # noqa: C901, PLR0912, PLR0913, PLR0915
    spec: StructuredCallSpec,
    call: StructuredCall,
    decisions: dict[str, bool],
    *,
    engine: Engine | None = None,
    engine_spec: EngineSpec | None = None,
    workflow=None,
    context_builder: ContextBuilder | None = None,
    control: TurnControl | None = None,
    revalidate_digest: str = "",
) -> StructuredCallResult:
    """Continue a call that stopped for approval.

    ``decisions`` maps tool_use_id to True (approved) or False (denied).
    Approved tools run; the rest go back to the model as declined.
    ``control`` works as in ``run_structured_call``.
    """
    if call.status != StructuredCallStatus.AWAITING_APPROVAL:
        msg = f"Call {call.pk} is not waiting for approval"
        raise StructuredCallError(msg)
    if (call.metadata or {}).get("pending_attention"):
        msg = "Call is waiting for an attention decision"
        raise StructuredCallError(msg)
    pending = (call.metadata or {}).get("pending_approvals", [])
    if revalidate_digest and (
        decisions
        or authenticated_approval_batch.get() is not None
        or revalidate_digest != approval_pending_digest(pending)
        or control is None
        or not callable(getattr(control, "pending", None))
        or not await sync_to_async(_current_pending_review, thread_sensitive=True)(
            call.pk, pending
        )
    ):
        msg = "Pending call is not eligible for revalidation"
        raise StructuredCallError(msg)

    if call.session_id is not None:
        session = await ConversationSession.objects.aget(pk=call.session_id)
        call.session = session
        active = await _session_engine(spec, session, engine, engine_spec)
        transcript = _SessionTranscript(
            active, call, await _extra_system(spec, context_builder)
        )
        user, workflow = await _session_people(session)
    else:
        active = engine or _engine(spec, engine_spec)
        transcript = _MemoryTranscript(active, call, call.transcript)
        user = await sync_to_async(lambda: call.user, thread_sensitive=True)()

    active_model = (getattr(active, "model", "") or "")[:100]
    if active_model and active_model != call.model_name:
        call.model_name = active_model
        await call.asave(update_fields=["model_name"])

    run = _Run(
        active,
        transcript,
        call,
        spec,
        user,
        workflow,
        allow_approvals=True,
        control=control,
    )
    delegated = call.engine_type == "antigravity"
    if not delegated and getattr(active, "delegates_turn", False):
        msg = "Cannot resume a non-delegated call on a delegate engine"
        raise StructuredCallError(msg)
    if delegated:
        from django_ergo.conversation.delegate import DELEGATE_FORBIDDEN_ENVELOPE_KEYS
        from django_ergo.conversation.delegate import owner_only_refusal

        batch = authenticated_approval_batch.get()
        revisions = (call.metadata or {}).get("delegate_tool_revisions")
        approving_any = any(value is True for value in decisions.values())
        reasons: list[str] = []
        if revalidate_digest:
            reasons.append("revalidate_digest")
        if bool(getattr(active, "hard_refusal", "")):
            reasons.append("hard_refusal")
        if any(
            key in (call.metadata or {}) for key in DELEGATE_FORBIDDEN_ENVELOPE_KEYS
        ):
            reasons.append("forbidden_envelope_keys")
        if approving_any and _delegate_approval_expired(call.metadata):
            reasons.append("expired")
        if not getattr(active, "delegates_turn", False):
            reasons.append("engine_not_delegated")
        if call.session_id is None:
            reasons.append("missing_session")
        if not isinstance(pending, list) or len(pending) != 1:
            reasons.append("invalid_pending_count")
        if not isinstance(batch, dict):
            reasons.append("missing_batch")
        else:
            if batch.get("shown_verified") is not True:
                reasons.append("shown_verified")
            if call.session_id is not None and str(batch.get("actor_id")) != str(
                session.user_id
            ):
                reasons.append("actor_mismatch")
            if batch.get("decisions") != decisions:
                reasons.append("decisions_mismatch")
        if isinstance(pending, list):
            for item in pending:
                if not isinstance(item, dict):
                    reasons.append("invalid_pending_item")
                elif decisions.get(item.get("id")) is True:
                    if not run.needs_approval(item.get("name", "")):
                        reasons.append("approval_gate_removed")
                    if not _delegate_tool_revision_matches(
                        run.toolkits, item, revisions
                    ):
                        reasons.append("tool_revision_mismatch")
        if (
            call.session_id is not None
            and getattr(active, "delegates_turn", False)
            and await sync_to_async(owner_only_refusal, thread_sensitive=True)(
                session,
                active.owner,
                bot_owner_only=getattr(active, "bot_owner_only", None),
            )
        ):
            reasons.append("owner_only_refusal")
        if (
            isinstance(pending, list)
            and len(pending) == 1
            and not await sync_to_async(_current_pending_review, thread_sensitive=True)(
                call.pk, pending
            )
        ):
            reasons.append("not_current_pending_review")
        if reasons:
            log.warning(
                "Delegated approval resume rejected for call=%s session=%s reasons=%s",
                call.pk,
                call.session_id,
                ",".join(reasons),
            )
            msg = "Delegated approval requires the authenticated owner and the current displayed call"
            raise StructuredCallError(msg)
    if revalidate_digest:
        for item in pending:
            toolkit = find_toolkit(run.toolkits, item["name"])
            supports = getattr(toolkit, "supports_pending_revalidation", None)
            if (
                not run.needs_approval(item["name"])
                or not callable(supports)
                or supports(item["name"]) is not True
            ):
                msg = "Pending call cannot be automatically approved"
                raise StructuredCallError(msg)
            review_input = copy.deepcopy(item["input"])
            try:
                allowed = await toolkit.auto_approve(
                    item["name"], review_input, item["id"]
                )
            except Exception as exc:
                msg = "Pending call was not automatically approved"
                raise StructuredCallError(msg) from exc
            allowed_ok = allowed is True or (
                isinstance(allowed, AutoApproveDecision) and allowed.decision == "allow"
            )
            if (
                not allowed_ok
                or review_input != item["input"]
                or await sync_to_async(control.pending, thread_sensitive=True)()
            ):
                msg = "Pending call was not automatically approved"
                raise StructuredCallError(msg)
    claimed_at = timezone.now()
    if revalidate_digest or delegated:
        claimed = await sync_to_async(_claim_pending_review, thread_sensitive=True)(
            call, pending, claimed_at, delegate_batch=batch if delegated else None
        )
    else:
        claimed = await StructuredCall.objects.filter(
            pk=call.pk, status=StructuredCallStatus.AWAITING_APPROVAL
        ).aupdate(status=StructuredCallStatus.IN_PROGRESS, updated_at=claimed_at)
    if not claimed:
        msg = f"Call {call.pk} was already answered or superseded"
        raise StructuredCallError(msg)
    call.status = StructuredCallStatus.IN_PROGRESS
    if (call.metadata or {}).get("attention_continuation", {}).get("state") in {
        "pending",
        "enqueued",
    }:
        call.metadata = {
            **call.metadata,
            "attention_continuation": {"state": "consumed"},
        }
    call.updated_at = claimed_at
    batch = authenticated_approval_batch.get()
    if batch is not None:
        fresh = await StructuredCall.objects.aget(pk=call.pk)
        fresh_metadata = fresh.metadata or {}
        if (
            not isinstance(batch, dict)
            or approval_pending_digest(fresh_metadata.get("pending_approvals"))
            != approval_pending_digest(pending)
            or batch not in fresh_metadata.get("authenticated_approval_decisions", [])
            or batch.get("call_id") != str(call.pk)
            or batch.get("decisions") != decisions
            or batch.get("pending_sha256") != approval_pending_digest(pending)
            or not batch.get("id")
            or not batch.get("actor_id")
        ):
            await StructuredCall.objects.filter(
                pk=call.pk, status=StructuredCallStatus.IN_PROGRESS
            ).aupdate(status=StructuredCallStatus.AWAITING_APPROVAL)
            call.status = StructuredCallStatus.AWAITING_APPROVAL
            msg = "Authenticated approval no longer matches the pending call"
            raise StructuredCallError(msg)
        call.metadata = fresh_metadata
    await sync_to_async(_lifecycle_approvals, thread_sensitive=True)(
        call, pending, "answer_received"
    )
    authenticated = (
        isinstance(batch, dict)
        and batch.get("shown_verified") is True
        and batch.get("call_id") == str(call.pk)
        and batch.get("decisions") == decisions
        and batch.get("pending_sha256") == approval_pending_digest(pending)
        and bool(batch.get("id"))
        and bool(batch.get("actor_id"))
    )
    results = []
    blocking_attention = None
    for index, item in enumerate(pending):
        if revalidate_digest:

            def fence(item=item):
                return control.pending() or not _current_pending_review(
                    call.pk, pending, claimed=True, tool_id=item["id"]
                )

            result, is_error = await run.run_tool(
                item["name"],
                item["input"],
                item["id"],
                fence=fence,
                automatically_approved=True,
                force_once=True,
            )
            if result is _REVOKED:
                result, is_error = _NOT_RUN, True
        elif decisions.get(item["id"]) and not item.get("preview_error"):
            token = approval_decision.set(
                {
                    "id": batch["id"],
                    "actor_id": batch["actor_id"],
                    "call_id": batch["call_id"],
                    "tool_use_id": item["id"],
                }
                if authenticated and batch["decisions"].get(item["id"]) is True
                else None
            )
            try:

                def delegate_fence(item=item):
                    revs = (call.metadata or {}).get("delegate_tool_revisions")
                    return (
                        (
                            callable(getattr(control, "pending", None))
                            and control.pending()
                        )
                        or _delegate_approval_expired(call.metadata)
                        or not _delegate_tool_revision_matches(run.toolkits, item, revs)
                        or not _current_pending_review(
                            call.pk, pending, claimed=True, tool_id=item["id"]
                        )
                    )

                result, is_error = await run.run_tool(
                    item["name"],
                    item["input"],
                    item["id"],
                    fence=delegate_fence if delegated else None,
                    force_once=delegated,
                )
                if result is _REVOKED:
                    if delegated:
                        await sync_to_async(
                            _fail_delegated_in_progress, thread_sensitive=True
                        )(
                            call,
                            "Delegated approval was revoked before execution; the tool was not run.",
                            "reconciliation",
                        )
                        return StructuredCallResult(call=call, parsed=None)
                    result, is_error = _NOT_RUN, True
            finally:
                approval_decision.reset(token)
        elif item.get("preview_error"):
            result, is_error = "The preview failed; the tool was not executed.", True
        else:
            result, is_error = "The user declined this tool call.", True
        results.append((item["id"], result, is_error))
        attention = (
            _blocking_attention_payload(item["name"], result, is_error)
            if not delegated
            else None
        )
        if attention is not None:
            blocking_attention = {
                **attention,
                "item_id": str(attention["id"]),
                "tool_use_id": item["id"],
                "tool_name": item["name"],
            }
            results.extend(
                (rest["id"], _NOT_RUN, True) for rest in pending[index + 1 :]
            )
            break

    deferred_closed = bool((call.metadata or {}).get("deferred_tool_result_closed"))
    if delegated:
        item = pending[0]
        _, result, is_error = results[0]
        if not await _append_delegate_result_once(call, item, result, is_error):
            msg = "Delegated approval result was superseded"
            raise StructuredCallError(msg)
    elif deferred_closed:
        lines = []
        by_id = {item["id"]: item for item in pending}
        for tool_use_id, tool_result, is_err in results:
            tool_name = (by_id.get(tool_use_id) or {}).get("name", tool_use_id)
            if decisions.get(tool_use_id):
                prefix = (
                    f"[super_admin approved {tool_name}; execution error]"
                    if is_err
                    else f"[super_admin approved and executed {tool_name}]"
                )
            else:
                prefix = f"[super_admin declined {tool_name}]"
            lines.append(f"{prefix}\n{tool_result}")
        await transcript.append_user(
            "\n\n".join(lines) or "[super_admin decision recorded]",
            system=True,
        )
    else:
        await transcript.append_tool_results(results)
    # A standalone transcript is only in memory until the call row is saved;
    # session transcripts have already persisted their results above.
    fields = ["metadata"]
    if call.session_id is None:
        await transcript.finish()
        fields.append("transcript")
    if delegated:
        if not await sync_to_async(
            _persist_delegate_result_marker, thread_sensitive=True
        )(call):
            msg = "Delegated approval result was superseded"
            raise StructuredCallError(msg)
    if not delegated:
        call.metadata = {
            k: v
            for k, v in call.metadata.items()
            if k
            not in (
                "pending_approvals",
                "telegram_non_blocking_escalation",
                "deferred_tool_result_closed",
            )
        }
        if blocking_attention is not None:
            call.metadata["pending_attention"] = blocking_attention
            call.status = StructuredCallStatus.AWAITING_APPROVAL
            fields.append("status")
        if blocking_attention is not None and apps.is_installed(
            "django_ergo.attention"
        ):
            from django_ergo.attention.service import persist_attention_suspension

            await sync_to_async(persist_attention_suspension, thread_sensitive=True)(
                call, update_fields=fields
            )
        else:
            await call.asave(update_fields=fields)
    await sync_to_async(_lifecycle_approvals, thread_sensitive=True)(
        call, pending, "resumed"
    )
    if blocking_attention is not None:
        return StructuredCallResult(call=call, parsed=None)
    await sync_to_async(_lifecycle_approvals, thread_sensitive=True)(
        call, pending, "blocker_resolved"
    )
    if delegated:
        if not await sync_to_async(_mark_delegate_continuation, thread_sensitive=True)(
            call, fence=getattr(control, "pending", None)
        ):
            msg = "Delegated approval continuation was already started"
            raise StructuredCallError(msg)
        return await _delegated(
            run,
            continuation=[
                {"name": item["name"], "result": result, "is_error": error}
                for item, (_, result, error) in zip(pending, results, strict=True)
            ],
        )
    resolution = (call.metadata or {}).get("attention_resolution")
    if resolution:
        await transcript.append_user(
            "[Human attention decision]\n" + json.dumps(resolution, sort_keys=True),
            system=True,
        )
    return await _loop(run)


async def revise_structured_call(  # noqa: PLR0913
    spec: StructuredCallSpec,
    call: StructuredCall,
    message: str | Sequence[str | MediaPart],
    *,
    engine: Engine | None = None,
    engine_spec: EngineSpec | None = None,
    workflow=None,
    attachments: list[Attachment] | None = None,
    media: Sequence[MediaPart] | None = None,
) -> StructuredCallResult:
    """Correct a call with a follow-up message ("make the title shorter").

    The result is a new call whose ``parent`` is ``call``. A standalone call
    replays its transcript; a call inside a session simply adds another
    structured turn to that session.
    """
    if call.session_id is not None:
        session = await ConversationSession.objects.aget(pk=call.session_id)
        return await run_structured_call(
            spec,
            message,
            session=session,
            engine=engine,
            engine_spec=engine_spec,
            parent=call,
            attachments=attachments,
            media=media,
        )
    active = engine or _engine(spec, engine_spec)
    if call.engine_type and call.engine_type != getattr(active, "engine_type", ""):
        msg = (
            f"Call {call.pk} ran on {call.engine_type}; its transcript can't be "
            f"replayed on {active.engine_type}"
        )
        raise StructuredCallError(msg)
    user = await sync_to_async(lambda: call.user, thread_sensitive=True)()
    return await run_structured_call(
        spec,
        message,
        user=user,
        engine=active,
        workflow=workflow,
        attachments=attachments,
        media=media,
        parent=call,
    )


def render_call(call: StructuredCall) -> str:
    """Short text form of a call, for logs and history readers."""
    body = json.dumps(call.response) if call.response is not None else call.error
    return f"[{call.kind} {call.status}] {call.request[:80]!r} -> {body}"
