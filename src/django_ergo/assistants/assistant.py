"""Declarative ``Assistant`` wrapper over ``StructuredCallSpec`` / ``run_structured_call``.

``Assistant`` (and its alias ``StructuredAssistant``) is the primary user-facing
abstraction for structured generative calls:

- Declarative definition via direct instantiation or subclassing.
- First-class sync ``.run(...)`` / ``.revise(...)`` and async ``.arun(...)`` /
  ``.arevise(...)`` with an explicit running-event-loop guard on sync methods.
- Clean ``model`` / ``tier`` defaults, ``max_tokens`` propagation even when an
  explicit engine instance is passed, bounded ``max_validation_retries``,
  bot-free ``toolkits``, and shared ``SpendHook`` admission & reconciliation.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import threading
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from types import MappingProxyType
from typing import TYPE_CHECKING
from typing import Any

from asgiref.sync import async_to_sync

from django_ergo.assistants.spend import SpendContext
from django_ergo.assistants.spend import SpendDeniedError
from django_ergo.assistants.spend import SpendHook
from django_ergo.assistants.spend import SpendRecord
from django_ergo.assistants.spend import apply_before_call_result
from django_ergo.assistants.spend import invoke_async_hook
from django_ergo.assistants.spend import invoke_async_uncertain_error_hook
from django_ergo.conversation.runtime import EngineSpec
from django_ergo.conversation.runtime import get_default_engine_spec
from django_ergo.conversation.structured_types import MediaPart
from django_ergo.conversation.structured_types import UncertainTransportError
from django_ergo.conversation.structured_types import validate_thinking_budget
from django_ergo.conversation.structured_types import validate_thinking_level

if TYPE_CHECKING:
    from pydantic import BaseModel

    from django_ergo.conversation.attachments import Attachment
    from django_ergo.conversation.budget import TurnBudget
    from django_ergo.conversation.context import ContextBuilder
    from django_ergo.conversation.engine import Engine
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.structured import PreSeedCall
    from django_ergo.conversation.structured import StructuredCallResult
    from django_ergo.conversation.structured import StructuredCallSpec
    from django_ergo.conversation.structured import TurnControl
    from django_ergo.conversation.toolkit import Toolkit

DEFAULT_OUTPUT_TOOL = "submit_output"
MAX_VALIDATION_RETRIES = 10
DEFAULT_MAX_VALIDATION_RETRIES = 2

DEFAULT_TIER_MODELS: Mapping[str, str] = MappingProxyType(
    {
        "small": "google/gemini-2.5-flash-lite",
        "medium": "google/gemini-3.5-flash-lite",
        "large": "claude/claude-sonnet-5-5",
        "xlarge": "claude/claude-opus-5-5",
    }
)
_TIER_ALIASES = {"low": "small", "high": "large"}

_PROVIDER_ALIASES = {
    "google": "google",
    "gemini": "google",
    "claude": "claude",
    "anthropic": "claude",
    "openai": "openai",
}


def _validate_positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"{label} must be a positive integer"
        raise ValueError(msg)
    return value


def _validate_validation_retries(value: Any) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        or value > MAX_VALIDATION_RETRIES
    ):
        msg = (
            "max_validation_retries must be an integer between 0 and "
            f"{MAX_VALIDATION_RETRIES}"
        )
        raise ValueError(msg)
    return value


def _configured_tier_models() -> dict[str, str]:
    merged = dict(DEFAULT_TIER_MODELS)
    with contextlib.suppress(Exception):
        from django.conf import settings as django_settings

        if django_settings.configured:
            ergo_cfg = getattr(django_settings, "DJANGO_ERGO", None) or {}
            if isinstance(ergo_cfg, Mapping):
                overrides = ergo_cfg.get("ASSISTANT_TIER_MODELS") or {}
                if isinstance(overrides, Mapping):
                    for key, value in overrides.items():
                        if (
                            isinstance(key, str)
                            and isinstance(value, str)
                            and value.strip()
                        ):
                            merged[key.strip().lower()] = value.strip()
    return merged


def _infer_engine_type(model: str) -> str | None:
    lowered = model.lower()
    if lowered.startswith("gemini"):
        return "google"
    if lowered.startswith("claude"):
        return "claude"
    if lowered.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai"
    return None


def _resolve_tier_model(tier: str) -> str:
    raw_tier = str(tier).strip().lower().removeprefix("auto/")
    normalized_tier = _TIER_ALIASES.get(raw_tier, raw_tier)
    tier_models = _configured_tier_models()
    if normalized_tier not in tier_models:
        known = ", ".join(sorted(tier_models))
        msg = f"Unknown assistant tier {tier!r} (known: {known})"
        raise ValueError(msg)
    return tier_models[normalized_tier]


def _engine_spec_for_model(
    selected_model: str,
    *,
    max_tokens: int | None,
    thinking_level: str | None = None,
    thinking_budget: int | None = None,
) -> EngineSpec:
    extra: dict[str, Any] = {}
    if max_tokens is not None:
        extra["max_tokens"] = max_tokens
    if thinking_level is not None:
        extra["thinking_level"] = thinking_level
    if thinking_budget is not None:
        extra["thinking_budget"] = thinking_budget
    if "/" in selected_model:
        provider, _, model_name = selected_model.partition("/")
        engine_type = _PROVIDER_ALIASES.get(provider.strip().lower())
        if engine_type is None or not model_name.strip():
            msg = (
                f"Unsupported assistant model reference {selected_model!r}; "
                "use google/<model>, claude/<model>, openai/<model>, or pass engine_spec"
            )
            raise ValueError(msg)
        return EngineSpec(
            engine_type=engine_type,
            transport_type="api",
            config={"model": model_name.strip(), **extra},
        )
    inferred = _infer_engine_type(selected_model)
    if inferred is not None:
        return EngineSpec(
            engine_type=inferred,
            transport_type="api",
            config={"model": selected_model, **extra},
        )
    base = get_default_engine_spec()
    return EngineSpec(
        engine_type=base.engine_type,
        transport_type=base.transport_type,
        config={**base.config, "model": selected_model, **extra},
    )


def resolve_engine_spec(  # noqa: PLR0913
    *,
    model: str | None = None,
    tier: str | None = None,
    engine_spec: EngineSpec | None = None,
    max_tokens: int | None = None,
    thinking_level: str | None = None,
    thinking_budget: int | None = None,
) -> EngineSpec | None:
    """Resolve ``model`` / ``tier`` / ``engine_spec`` into an ``EngineSpec``."""
    resolved_level = (
        None if thinking_level is None else validate_thinking_level(thinking_level)
    )
    resolved_budget = (
        None if thinking_budget is None else validate_thinking_budget(thinking_budget)
    )
    if engine_spec is not None:
        config = dict(engine_spec.config)
        if model:
            _, sep, bare = model.strip().partition("/")
            config["model"] = bare if sep else model.strip()
        if max_tokens is not None:
            config["max_tokens"] = max_tokens
        if resolved_level is not None:
            config["thinking_level"] = resolved_level
        if resolved_budget is not None:
            config["thinking_budget"] = resolved_budget
        return EngineSpec(
            engine_type=engine_spec.engine_type,
            transport_type=engine_spec.transport_type,
            config=config,
        )

    selected_model = (model or "").strip()
    if not selected_model and tier:
        selected_model = _resolve_tier_model(tier)
    if not selected_model:
        return None
    return _engine_spec_for_model(
        selected_model,
        max_tokens=max_tokens,
        thinking_level=resolved_level,
        thinking_budget=resolved_budget,
    )


def _close_worker_db_connections() -> None:
    """Close any Django DB connections opened on a dedicated sync worker thread."""
    with contextlib.suppress(Exception):
        from django.conf import settings as django_settings

        if django_settings.configured:
            from django.db import connections

            connections.close_all()


def _run_coro_sync(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run an async callable synchronously from WSGI, Celery, OR an active event loop.

    When no event loop is running in the current thread, runs via ``async_to_sync``
    so thread-sensitive Django ORM calls share the caller's thread/transaction.
    When an asyncio event loop IS already running in the current thread (e.g. ASGI),
    executes the coroutine in a dedicated worker thread while propagating
    ``contextvars.Context`` (preserving ``zero_cash_mode`` and similar ContextVars)
    and closing Django DB connections before the worker thread exits.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return async_to_sync(fn)(*args, **kwargs)

    ctx = contextvars.copy_context()
    result_box: list[Any] = []
    error_box: list[BaseException] = []

    def _worker() -> None:
        try:
            result_box.append(
                ctx.run(lambda: async_to_sync(fn, force_new_loop=True)(*args, **kwargs))
            )
        except BaseException as exc:  # noqa: BLE001
            error_box.append(exc)
        finally:
            _close_worker_db_connections()

    thread = threading.Thread(
        target=_worker, name="ergo-assistant-run-sync", daemon=True
    )
    thread.start()
    thread.join()
    if error_box:
        raise error_box[0]
    return result_box[0]


def _message_request_text(message: str | Sequence[str | MediaPart]) -> str:
    if isinstance(message, str):
        return message
    if isinstance(message, bytes | bytearray):
        return ""
    return "\n".join(part for part in message if isinstance(part, str) and part)


def _model_label(
    *,
    engine: Engine | None,
    engine_spec: EngineSpec | None,
    model: str | None,
    tier: str | None,
) -> str:
    if engine is not None:
        name = str(getattr(engine, "model", "") or "")
        if name:
            return name
    if engine_spec is not None:
        name = str(engine_spec.config.get("model") or "")
        if name:
            return name
    return (model or tier or "").strip()


async def _record_spend_denied_call(  # noqa: PLR0913
    *,
    spec: StructuredCallSpec,
    message: str,
    user: Any,
    session: ConversationSession | None,
    parent: StructuredCall | None,
    model_name: str,
    error_message: str,
    metadata: dict[str, Any],
) -> StructuredCallResult:
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.models import StructuredCallStatus
    from django_ergo.conversation.structured import StructuredCallResult

    call = await StructuredCall.objects.acreate(
        kind=spec.kind,
        user_id=session.user_id if session is not None else getattr(user, "pk", None),
        session=session,
        parent=parent,
        request=message,
        status=StructuredCallStatus.FAILED,
        error=error_message or "Spend cap denied this call",
        error_category="spend",
        model_name=model_name[:100],
        system_prompt="" if session is not None else spec.system_prompt,
        metadata=metadata,
    )
    return StructuredCallResult(call=call, parsed=None)


class Assistant:
    """Declarative structured generative assistant with sync + async ergonomics.

    Supports both direct instantiation and subclassing with class attributes::

        class Planner(Assistant):
            kind = "planner"
            instructions = "Break work into concrete steps."
            output = Plan
            tier = "medium"
            max_tokens = 2000
            max_validation_retries = 2

        result = Planner().run("Ship Decisions API", user=user)
        result = await Planner().arun("Ship Decisions API", user=user)
    """

    kind: str = ""
    instructions: str = ""
    system_prompt: str = ""
    output: type[BaseModel] | None = None
    response_model: type[BaseModel] | None = None
    output_parser: Callable[[str], Any] | None = None
    toolkits: Sequence[Toolkit] = ()
    pre_seeds: Sequence[PreSeedCall] = ()
    pre_seed_each_turn: bool = False
    model: str | None = None
    tier: str | None = None
    engine_spec: EngineSpec | None = None
    engine: Engine | None = None
    max_turns: int = 10
    wrap_up: bool = False
    max_tokens: int | None = None
    thinking_level: str | None = None
    thinking_budget: int | None = None
    max_validation_retries: int = DEFAULT_MAX_VALIDATION_RETRIES
    retry_rate_limits: bool = True
    output_tool_name: str = DEFAULT_OUTPUT_TOOL
    text_output: Callable[[str], dict] | None = None
    output_check: Callable[[BaseModel], None] | None = None
    budget: TurnBudget | None = None
    spend_hook: SpendHook | None = None
    metadata: Mapping[str, Any] = MappingProxyType({})

    def __init__(  # noqa: PLR0913, PLR0915
        self,
        *,
        kind: str | None = None,
        instructions: str | None = None,
        system_prompt: str | None = None,
        output: type[BaseModel] | None = None,
        response_model: type[BaseModel] | None = None,
        output_parser: Callable[[str], Any] | None = None,
        toolkits: Sequence[Toolkit] | None = None,
        pre_seeds: Sequence[PreSeedCall] | None = None,
        pre_seed_each_turn: bool | None = None,
        model: str | None = None,
        tier: str | None = None,
        engine_spec: EngineSpec | None = None,
        engine: Engine | None = None,
        max_turns: int | None = None,
        wrap_up: bool | None = None,
        max_tokens: int | None = None,
        thinking_level: str | None = None,
        thinking_budget: int | None = None,
        max_validation_retries: int | None = None,
        retry_rate_limits: bool | None = None,
        output_tool_name: str | None = None,
        text_output: Callable[[str], dict] | None = None,
        output_check: Callable[[BaseModel], None] | None = None,
        budget: TurnBudget | None = None,
        spend_hook: SpendHook | None = None,
        metadata: Mapping[str, Any] | None = None,
    ):
        cls = type(self)
        resolved_kind = (cls.kind if kind is None else kind).strip()
        if not resolved_kind:
            msg = "Assistant.kind must be a non-empty string"
            raise ValueError(msg)
        if instructions is not None and system_prompt is not None:
            msg = "Pass instructions or system_prompt, not both"
            raise ValueError(msg)
        if output is not None and response_model is not None:
            msg = "Pass output or response_model, not both"
            raise ValueError(msg)

        resolved_instructions = (
            instructions
            if instructions is not None
            else (
                system_prompt
                if system_prompt is not None
                else (cls.instructions or cls.system_prompt)
            )
        )
        resolved_output = (
            output
            if output is not None
            else (
                response_model
                if response_model is not None
                else (cls.output or cls.response_model)
            )
        )
        resolved_parser = cls.output_parser if output_parser is None else output_parser
        resolved_max_turns = _validate_positive_int(
            cls.max_turns if max_turns is None else max_turns, "max_turns"
        )
        resolved_max_tokens = cls.max_tokens if max_tokens is None else max_tokens
        if resolved_max_tokens is not None:
            resolved_max_tokens = _validate_positive_int(
                resolved_max_tokens, "max_tokens"
            )
        resolved_thinking_level = (
            cls.thinking_level if thinking_level is None else thinking_level
        )
        if resolved_thinking_level is not None:
            resolved_thinking_level = validate_thinking_level(resolved_thinking_level)
        resolved_thinking_budget = (
            cls.thinking_budget if thinking_budget is None else thinking_budget
        )
        if resolved_thinking_budget is not None:
            resolved_thinking_budget = validate_thinking_budget(
                resolved_thinking_budget
            )
        resolved_retries = _validate_validation_retries(
            cls.max_validation_retries
            if max_validation_retries is None
            else max_validation_retries
        )

        self.kind = resolved_kind
        self.instructions = resolved_instructions
        self.output = resolved_output
        self.output_parser = resolved_parser
        self.toolkits = tuple(cls.toolkits if toolkits is None else toolkits)
        self.pre_seeds = tuple(cls.pre_seeds if pre_seeds is None else pre_seeds)
        self.pre_seed_each_turn = (
            cls.pre_seed_each_turn
            if pre_seed_each_turn is None
            else bool(pre_seed_each_turn)
        )
        self.model = cls.model if model is None else model
        self.tier = cls.tier if tier is None else tier
        self.engine_spec = cls.engine_spec if engine_spec is None else engine_spec
        self.engine = cls.engine if engine is None else engine
        self.max_turns = resolved_max_turns
        self.wrap_up = cls.wrap_up if wrap_up is None else bool(wrap_up)
        self.max_tokens = resolved_max_tokens
        self.thinking_level = resolved_thinking_level
        self.thinking_budget = resolved_thinking_budget
        self.max_validation_retries = resolved_retries
        self.retry_rate_limits = (
            cls.retry_rate_limits
            if retry_rate_limits is None
            else bool(retry_rate_limits)
        )
        self.output_tool_name = (
            cls.output_tool_name if output_tool_name is None else output_tool_name
        )
        self.text_output = cls.text_output if text_output is None else text_output
        self.output_check = cls.output_check if output_check is None else output_check
        self.budget = cls.budget if budget is None else budget
        self.spend_hook = cls.spend_hook if spend_hook is None else spend_hook
        self.metadata = MappingProxyType(
            {**dict(cls.metadata or {}), **dict(metadata or {})}
        )

        # Validate output/parser and tier/model up front so misconfiguration fails fast.
        if self.output is not None and self.output_parser is not None:
            msg = "Pass output or output_parser, not both"
            raise ValueError(msg)
        if self.engine is None:
            resolve_engine_spec(
                model=self.model,
                tier=self.tier,
                engine_spec=self.engine_spec,
                max_tokens=self.max_tokens,
                thinking_level=self.thinking_level,
                thinking_budget=self.thinking_budget,
            )

    @property
    def spec(self) -> StructuredCallSpec:
        """Inspect the underlying ``StructuredCallSpec``."""
        return self.build_spec()

    def build_spec(  # noqa: PLR0913
        self,
        *,
        instructions: str | None = None,
        response_model: type[BaseModel] | None = None,
        toolkits: Sequence[Toolkit] | None = None,
        pre_seeds: Sequence[PreSeedCall] | None = None,
        max_turns: int | None = None,
        max_tokens: int | None = None,
        thinking_level: str | None = None,
        thinking_budget: int | None = None,
        max_validation_retries: int | None = None,
        budget: TurnBudget | None = None,
    ) -> StructuredCallSpec:
        """Build a ``StructuredCallSpec`` for this assistant with optional overrides."""
        resolved_response_model = (
            self.output if response_model is None else response_model
        )
        if resolved_response_model is not None and self.output_parser is not None:
            msg = "Pass response_model or output_parser, not both"
            raise ValueError(msg)
        resolved_max_turns = (
            self.max_turns
            if max_turns is None
            else _validate_positive_int(max_turns, "max_turns")
        )
        resolved_max_tokens = (
            self.max_tokens
            if max_tokens is None
            else _validate_positive_int(max_tokens, "max_tokens")
        )
        resolved_thinking_level = (
            self.thinking_level
            if thinking_level is None
            else validate_thinking_level(thinking_level)
        )
        resolved_thinking_budget = (
            self.thinking_budget
            if thinking_budget is None
            else validate_thinking_budget(thinking_budget)
        )
        resolved_retries = (
            self.max_validation_retries
            if max_validation_retries is None
            else _validate_validation_retries(max_validation_retries)
        )
        from django_ergo.conversation.structured import StructuredCallSpec

        return StructuredCallSpec(
            kind=self.kind,
            system_prompt=(self.instructions if instructions is None else instructions),
            response_model=resolved_response_model,
            output_parser=self.output_parser,
            toolkits=list(self.toolkits if toolkits is None else toolkits),
            pre_seeds=list(self.pre_seeds if pre_seeds is None else pre_seeds),
            pre_seed_each_turn=self.pre_seed_each_turn,
            max_turns=resolved_max_turns,
            wrap_up=self.wrap_up,
            max_tokens=resolved_max_tokens,
            thinking_level=resolved_thinking_level,
            thinking_budget=resolved_thinking_budget,
            max_validation_retries=resolved_retries,
            retry_rate_limits=self.retry_rate_limits,
            output_tool_name=self.output_tool_name,
            text_output=self.text_output,
            output_check=self.output_check,
            budget=self.budget if budget is None else budget,
        )

    def _resolve_call_engine(
        self,
        spec: StructuredCallSpec,
        *,
        engine: Engine | None,
        engine_spec: EngineSpec | None,
        model: str | None,
        tier: str | None,
    ) -> tuple[Engine | None, EngineSpec | None]:
        has_spec_override = (
            model is not None or tier is not None or engine_spec is not None
        )
        effective_engine = (
            engine
            if engine is not None
            else (None if has_spec_override else self.engine)
        )
        if effective_engine is not None:
            return effective_engine, None
        effective_spec = resolve_engine_spec(
            model=self.model if model is None else model,
            tier=self.tier if (tier is None and model is None) else tier,
            engine_spec=(
                engine_spec
                if engine_spec is not None
                else (
                    None
                    if (model is not None or tier is not None)
                    else self.engine_spec
                )
            ),
            max_tokens=spec.max_tokens,
            thinking_level=spec.thinking_level,
            thinking_budget=spec.thinking_budget,
        )
        return None, effective_spec

    async def arun(  # noqa: PLR0913
        self,
        message: str | Sequence[str | MediaPart],
        *,
        user: Any = None,
        session: ConversationSession | None = None,
        engine: Engine | None = None,
        engine_spec: EngineSpec | None = None,
        model: str | None = None,
        tier: str | None = None,
        workflow: Any = None,
        metadata: Mapping[str, Any] | None = None,
        attachments: list[Attachment] | None = None,
        media: Sequence[MediaPart] | None = None,
        parent: StructuredCall | None = None,
        context_builder: ContextBuilder | None = None,
        allow_approvals: bool = False,
        control: TurnControl | None = None,
        compaction_engine_factory: Callable[[], Engine] | None = None,
        toolkits: Sequence[Toolkit] | None = None,
        pre_seeds: Sequence[PreSeedCall] | None = None,
        instructions: str | None = None,
        response_model: type[BaseModel] | None = None,
        max_turns: int | None = None,
        max_tokens: int | None = None,
        thinking_level: str | None = None,
        thinking_budget: int | None = None,
        max_validation_retries: int | None = None,
        budget: TurnBudget | None = None,
        spend_hook: SpendHook | None = None,
    ) -> StructuredCallResult:
        """Asynchronously execute this assistant."""
        spec = self.build_spec(
            instructions=instructions,
            response_model=response_model,
            toolkits=toolkits,
            pre_seeds=pre_seeds,
            max_turns=max_turns,
            max_tokens=max_tokens,
            thinking_level=thinking_level,
            thinking_budget=thinking_budget,
            max_validation_retries=max_validation_retries,
            budget=budget,
        )
        effective_engine, effective_engine_spec = self._resolve_call_engine(
            spec,
            engine=engine,
            engine_spec=engine_spec,
            model=model,
            tier=tier,
        )
        merged_metadata = {**dict(self.metadata), **dict(metadata or {})}
        effective_hook = self.spend_hook if spend_hook is None else spend_hook
        model_hint = _model_label(
            engine=effective_engine,
            engine_spec=effective_engine_spec,
            model=self.model if model is None else model,
            tier=self.tier if tier is None else tier,
        )

        spend_ctx = SpendContext(
            kind=spec.kind,
            surface="assistant",
            model=model_hint,
            user=user,
            metadata=dict(merged_metadata),
        )
        if effective_hook is not None:
            try:
                outcome = await invoke_async_hook(
                    effective_hook, "before_call", spend_ctx
                )
                apply_before_call_result(spend_ctx, outcome)
            except SpendDeniedError as exc:
                return await _record_spend_denied_call(
                    spec=spec,
                    message=_message_request_text(message),
                    user=user,
                    session=session,
                    parent=parent,
                    model_name=model_hint,
                    error_message=str(exc),
                    metadata=merged_metadata,
                )

        try:
            from django_ergo.conversation.structured import run_structured_call

            result = await run_structured_call(
                spec,
                message,
                user=user,
                session=session,
                engine=effective_engine,
                engine_spec=effective_engine_spec,
                workflow=workflow,
                metadata=merged_metadata,
                attachments=attachments,
                media=media,
                parent=parent,
                context_builder=context_builder,
                allow_approvals=allow_approvals,
                control=control,
                compaction_engine_factory=compaction_engine_factory,
            )
        except UncertainTransportError as exc:
            spend_ctx.attempts = tuple(exc.attempts)
            if effective_hook is not None:
                await invoke_async_uncertain_error_hook(effective_hook, spend_ctx, exc)
            raise
        except BaseException as exc:
            if effective_hook is not None:
                await invoke_async_hook(effective_hook, "on_error", spend_ctx, exc)
            raise

        spend_ctx.attempts = tuple(getattr(result, "attempts", ()) or ())
        spend_ctx.record = SpendRecord.from_structured_result(spend_ctx, result)
        if effective_hook is not None:
            await invoke_async_hook(effective_hook, "after_call", spend_ctx, result)

        return result

    def run_sync(
        self, message: str | Sequence[str | MediaPart], **kwargs: Any
    ) -> StructuredCallResult:
        """Synchronously execute this assistant (safe in WSGI, Celery, and running ASGI loops)."""
        return _run_coro_sync(self.arun, message, **kwargs)

    def run(
        self, message: str | Sequence[str | MediaPart], **kwargs: Any
    ) -> StructuredCallResult:
        """Synchronously execute this assistant (delegates to ``run_sync``)."""
        return self.run_sync(message, **kwargs)

    async def arun_batch(
        self,
        items: Sequence[Any] | Mapping[str, Any],
        **kwargs: Any,
    ) -> Any:
        """Asynchronously execute a batch of items through this assistant."""
        from django_ergo.assistants.batch import arun_batch

        return await arun_batch(self, items, **kwargs)

    def run_batch(
        self,
        items: Sequence[Any] | Mapping[str, Any],
        **kwargs: Any,
    ) -> Any:
        """Synchronously execute a batch of items through this assistant."""
        from django_ergo.assistants.batch import run_batch

        return run_batch(self, items, **kwargs)

    async def arevise(  # noqa: PLR0913
        self,
        call: StructuredCall,
        message: str | Sequence[str | MediaPart],
        *,
        engine: Engine | None = None,
        engine_spec: EngineSpec | None = None,
        model: str | None = None,
        tier: str | None = None,
        workflow: Any = None,
        attachments: list[Attachment] | None = None,
        media: Sequence[MediaPart] | None = None,
        response_model: type[BaseModel] | None = None,
        max_tokens: int | None = None,
        max_turns: int | None = None,
        thinking_level: str | None = None,
        thinking_budget: int | None = None,
        max_validation_retries: int | None = None,
        spend_hook: SpendHook | None = None,
    ) -> StructuredCallResult:
        """Asynchronously revise a previous call from this assistant."""
        spec = self.build_spec(
            response_model=response_model,
            max_turns=max_turns,
            max_tokens=max_tokens,
            thinking_level=thinking_level,
            thinking_budget=thinking_budget,
            max_validation_retries=max_validation_retries,
        )
        effective_engine, effective_engine_spec = self._resolve_call_engine(
            spec,
            engine=engine,
            engine_spec=engine_spec,
            model=model,
            tier=tier,
        )
        effective_hook = self.spend_hook if spend_hook is None else spend_hook
        model_hint = _model_label(
            engine=effective_engine,
            engine_spec=effective_engine_spec,
            model=self.model if model is None else model,
            tier=self.tier if tier is None else tier,
        )
        spend_ctx = SpendContext(
            kind=spec.kind,
            surface="assistant",
            model=model_hint,
            metadata={"revision_of": str(call.pk)},
        )
        if effective_hook is not None:
            try:
                outcome = await invoke_async_hook(
                    effective_hook, "before_call", spend_ctx
                )
                apply_before_call_result(spend_ctx, outcome)
            except SpendDeniedError as exc:
                return await _record_spend_denied_call(
                    spec=spec,
                    message=_message_request_text(message),
                    user=None,
                    session=None,
                    parent=call,
                    model_name=model_hint,
                    error_message=str(exc),
                    metadata={"revision_of": str(call.pk)},
                )
        try:
            from django_ergo.conversation.structured import revise_structured_call

            result = await revise_structured_call(
                spec,
                call,
                message,
                engine=effective_engine,
                engine_spec=effective_engine_spec,
                workflow=workflow,
                attachments=attachments,
                media=media,
            )
        except UncertainTransportError as exc:
            spend_ctx.attempts = tuple(exc.attempts)
            if effective_hook is not None:
                await invoke_async_uncertain_error_hook(effective_hook, spend_ctx, exc)
            raise
        except BaseException as exc:
            if effective_hook is not None:
                await invoke_async_hook(effective_hook, "on_error", spend_ctx, exc)
            raise
        spend_ctx.attempts = tuple(getattr(result, "attempts", ()) or ())
        spend_ctx.record = SpendRecord.from_structured_result(spend_ctx, result)
        if effective_hook is not None:
            await invoke_async_hook(effective_hook, "after_call", spend_ctx, result)
        return result

    def revise_sync(
        self,
        call: StructuredCall,
        message: str | Sequence[str | MediaPart],
        **kwargs: Any,
    ) -> StructuredCallResult:
        """Synchronously revise a previous call (safe in WSGI, Celery, and running ASGI loops)."""
        return _run_coro_sync(self.arevise, call, message, **kwargs)

    def revise(
        self,
        call: StructuredCall,
        message: str | Sequence[str | MediaPart],
        **kwargs: Any,
    ) -> StructuredCallResult:
        """Synchronously revise a previous call (delegates to ``revise_sync``)."""
        return self.revise_sync(call, message, **kwargs)


StructuredAssistant = Assistant
