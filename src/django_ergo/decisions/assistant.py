"""Declarative DecisionSpec, DecisionAssistant, and sync/async runners."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from decimal import ROUND_HALF_UP
from decimal import Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING
from typing import Any

from django_ergo.assistants.spend import SpendContext
from django_ergo.assistants.spend import SpendDeniedError
from django_ergo.assistants.spend import SpendHook
from django_ergo.assistants.spend import invoke_async_hook
from django_ergo.assistants.spend import invoke_sync_hook
from django_ergo.decisions.client import GeminiDecision2Client
from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
from django_ergo.decisions.constants import DEFAULT_TIMEOUT_SECONDS
from django_ergo.decisions.types import DecisionErrorCode
from django_ergo.decisions.types import DecisionInput
from django_ergo.decisions.types import DecisionQuestion
from django_ergo.decisions.types import DecisionResult
from django_ergo.decisions.types import compute_rubric_hash
from django_ergo.decisions.types import is_finite_float
from django_ergo.decisions.types import validate_and_serialize_questions

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Mapping

    from django_ergo.decisions.models import DecisionCall

_KIND_MAX_LENGTH = 64
_COST_QUANT = Decimal("0.000001")


def _quantize_cost(cost: Decimal | None) -> Decimal | None:
    if cost is None:
        return None
    return cost.quantize(_COST_QUANT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class DecisionSpec:
    """Declarative specification for a Decisions API evaluation."""

    kind: str
    questions: Mapping[str, DecisionQuestion]
    model: str = DEFAULT_DECISIONS_MODEL
    timeout_seconds: float | None = None
    persist: bool = True
    spend_hook: SpendHook | None = None
    credential_resolver: Callable[[], str] | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or not self.kind.strip():
            msg = "DecisionSpec.kind must be a non-empty string"
            raise ValueError(msg)
        cleaned_kind = self.kind.strip()
        if len(cleaned_kind) > _KIND_MAX_LENGTH:
            msg = f"DecisionSpec.kind must be at most {_KIND_MAX_LENGTH} characters"
            raise ValueError(msg)
        if not isinstance(self.model, str) or not self.model.strip():
            msg = "DecisionSpec.model must be a non-empty string"
            raise ValueError(msg)
        if self.timeout_seconds is not None and (
            isinstance(self.timeout_seconds, bool)
            or not is_finite_float(self.timeout_seconds)
            or float(self.timeout_seconds) <= 0
        ):
            msg = "DecisionSpec.timeout_seconds must be a positive finite number"
            raise ValueError(msg)
        validate_and_serialize_questions(self.questions)
        object.__setattr__(self, "kind", cleaned_kind)
        object.__setattr__(self, "model", self.model.strip())
        object.__setattr__(self, "questions", MappingProxyType(dict(self.questions)))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def rubric_hash(self) -> str:
        """Deterministic SHA-256 hex digest of ``(model, questions)``."""
        return compute_rubric_hash(self.questions, model=self.model)


def _decision_call_kwargs(
    spec: DecisionSpec,
    result: DecisionResult,
    *,
    user: Any,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    return {
        "kind": spec.kind,
        "rubric_hash": result.rubric_hash or spec.rubric_hash,
        "model": result.model or spec.model,
        "user": user,
        "input_tokens": result.input_tokens,
        "input_tokens_by_modality": dict(result.input_tokens_by_modality),
        "output_tokens": result.output_tokens,
        "estimated_cost_usd": _quantize_cost(result.estimated_cost_usd),
        "latency_ms": result.latency_ms,
        "ok": result.ok,
        "error_code": result.error_code.value if result.error_code else "",
        "error_message": result.error_message,
        "http_status": result.http_status,
        "answers_json": result.answers_to_json(),
        "metadata": metadata,
    }


def _persist_decision_call(
    spec: DecisionSpec,
    result: DecisionResult,
    *,
    user: Any,
    metadata: dict[str, Any],
) -> DecisionCall:
    from django_ergo.decisions.models import DecisionCall

    return DecisionCall.objects.create(
        **_decision_call_kwargs(spec, result, user=user, metadata=metadata)
    )


async def _apersist_decision_call(
    spec: DecisionSpec,
    result: DecisionResult,
    *,
    user: Any,
    metadata: dict[str, Any],
) -> DecisionCall:
    from django_ergo.decisions.models import DecisionCall

    return await DecisionCall.objects.acreate(
        **_decision_call_kwargs(spec, result, user=user, metadata=metadata)
    )


def _build_default_client(spec: DecisionSpec) -> GeminiDecision2Client:
    return GeminiDecision2Client(
        credential_resolver=spec.credential_resolver,
        model=spec.model,
        timeout_seconds=spec.timeout_seconds or DEFAULT_TIMEOUT_SECONDS,
    )


def run_decision_call(  # noqa: PLR0913
    spec: DecisionSpec,
    input_data: DecisionInput,
    *,
    user: Any = None,
    client: Any = None,
    persist: bool | None = None,
    metadata: Mapping[str, Any] | None = None,
    spend_hook: SpendHook | None = None,
    timeout_seconds: float | None = None,
) -> DecisionResult:
    """Synchronously execute a ``DecisionSpec`` with spend hooks and audit persistence.

    Network I/O runs strictly outside any DB transaction; ``DecisionCall`` is
    persisted afterwards when ``persist`` is enabled.
    """
    merged_metadata = {**dict(spec.metadata), **dict(metadata or {})}
    effective_persist = spec.persist if persist is None else bool(persist)
    effective_hook = spend_hook if spend_hook is not None else spec.spend_hook
    effective_timeout = (
        spec.timeout_seconds if timeout_seconds is None else timeout_seconds
    )
    rubric_hash = spec.rubric_hash

    spend_ctx = SpendContext(
        kind=spec.kind,
        surface="decision",
        model=spec.model,
        user=user,
        rubric_hash=rubric_hash,
        metadata=dict(merged_metadata),
    )
    if effective_hook is not None:
        try:
            spend_ctx.reservation = invoke_sync_hook(
                effective_hook, "before_call", spend_ctx
            )
        except SpendDeniedError as exc:
            denied = DecisionResult(
                ok=False,
                model=spec.model,
                rubric_hash=rubric_hash,
                error_code=DecisionErrorCode.SPEND_DENIED,
                error_message=str(exc) or "Spend cap denied this call",
            )
            if effective_persist:
                row = _persist_decision_call(
                    spec, denied, user=user, metadata=merged_metadata
                )
                denied = replace(denied, call_id=row.id)
            return denied

    active_client = client if client is not None else _build_default_client(spec)
    try:
        result = active_client.decide(
            input_data,
            spec.questions,
            model=spec.model,
            timeout_seconds=effective_timeout,
        )
    except BaseException as exc:
        if effective_hook is not None:
            invoke_sync_hook(effective_hook, "on_error", spend_ctx, exc)
        raise

    if effective_persist:
        row = _persist_decision_call(spec, result, user=user, metadata=merged_metadata)
        result = replace(result, call_id=row.id)

    if effective_hook is not None:
        invoke_sync_hook(effective_hook, "after_call", spend_ctx, result)

    return result


async def arun_decision_call(  # noqa: PLR0913
    spec: DecisionSpec,
    input_data: DecisionInput,
    *,
    user: Any = None,
    client: Any = None,
    persist: bool | None = None,
    metadata: Mapping[str, Any] | None = None,
    spend_hook: SpendHook | None = None,
    timeout_seconds: float | None = None,
) -> DecisionResult:
    """Asynchronously execute a ``DecisionSpec`` with spend hooks and audit persistence.

    Network I/O runs strictly outside any DB transaction; ``DecisionCall`` is
    persisted afterwards when ``persist`` is enabled.
    """
    merged_metadata = {**dict(spec.metadata), **dict(metadata or {})}
    effective_persist = spec.persist if persist is None else bool(persist)
    effective_hook = spend_hook if spend_hook is not None else spec.spend_hook
    effective_timeout = (
        spec.timeout_seconds if timeout_seconds is None else timeout_seconds
    )
    rubric_hash = spec.rubric_hash

    spend_ctx = SpendContext(
        kind=spec.kind,
        surface="decision",
        model=spec.model,
        user=user,
        rubric_hash=rubric_hash,
        metadata=dict(merged_metadata),
    )
    if effective_hook is not None:
        try:
            spend_ctx.reservation = await invoke_async_hook(
                effective_hook, "before_call", spend_ctx
            )
        except SpendDeniedError as exc:
            denied = DecisionResult(
                ok=False,
                model=spec.model,
                rubric_hash=rubric_hash,
                error_code=DecisionErrorCode.SPEND_DENIED,
                error_message=str(exc) or "Spend cap denied this call",
            )
            if effective_persist:
                row = await _apersist_decision_call(
                    spec, denied, user=user, metadata=merged_metadata
                )
                denied = replace(denied, call_id=row.id)
            return denied

    active_client = client if client is not None else _build_default_client(spec)
    try:
        result = await active_client.adecide(
            input_data,
            spec.questions,
            model=spec.model,
            timeout_seconds=effective_timeout,
        )
    except BaseException as exc:
        if effective_hook is not None:
            await invoke_async_hook(effective_hook, "on_error", spend_ctx, exc)
        raise

    if effective_persist:
        row = await _apersist_decision_call(
            spec, result, user=user, metadata=merged_metadata
        )
        result = replace(result, call_id=row.id)

    if effective_hook is not None:
        await invoke_async_hook(effective_hook, "after_call", spend_ctx, result)

    return result


class DecisionAssistant:
    """Declarative Decisions API assistant — cohesive sibling of ``Assistant``.

    Supports both direct instantiation and subclassing with class attributes::

        class StorySafetyClassifier(DecisionAssistant):
            kind = "story_safety"
            questions = {
                "safe": BinaryQuestion("Is this story appropriate for children?"),
            }

        result = StorySafetyClassifier().run(story_text, user=user)
    """

    kind: str = ""
    questions: Mapping[str, DecisionQuestion] = MappingProxyType({})
    model: str = DEFAULT_DECISIONS_MODEL
    timeout_seconds: float | None = None
    persist: bool = True
    spend_hook: SpendHook | None = None
    credential_resolver: Callable[[], str] | None = None
    metadata: Mapping[str, Any] = MappingProxyType({})
    client: Any = None

    def __init__(  # noqa: PLR0913
        self,
        *,
        kind: str | None = None,
        questions: Mapping[str, DecisionQuestion] | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        persist: bool | None = None,
        spend_hook: SpendHook | None = None,
        credential_resolver: Callable[[], str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        client: Any = None,
    ):
        cls = type(self)
        resolved_kind = cls.kind if kind is None else kind
        resolved_questions = cls.questions if questions is None else questions
        resolved_model = cls.model if model is None else model
        resolved_timeout = (
            cls.timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        resolved_persist = cls.persist if persist is None else persist
        resolved_hook = cls.spend_hook if spend_hook is None else spend_hook
        resolved_cred = (
            cls.credential_resolver
            if credential_resolver is None
            else credential_resolver
        )
        resolved_meta = {**dict(cls.metadata or {}), **dict(metadata or {})}
        self._client = cls.client if client is None else client
        self._spec = DecisionSpec(
            kind=resolved_kind,
            questions=resolved_questions,
            model=resolved_model,
            timeout_seconds=resolved_timeout,
            persist=resolved_persist,
            spend_hook=resolved_hook,
            credential_resolver=resolved_cred,
            metadata=resolved_meta,
        )

    @property
    def spec(self) -> DecisionSpec:
        """The underlying immutable ``DecisionSpec``."""
        return self._spec

    @property
    def rubric_hash(self) -> str:
        """Deterministic SHA-256 hex digest of this assistant's model and questions."""
        return self._spec.rubric_hash

    def build_spec(
        self,
        *,
        model: str | None = None,
        timeout_seconds: float | None = None,
        persist: bool | None = None,
        spend_hook: SpendHook | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> DecisionSpec:
        """Return a derived ``DecisionSpec`` with optional per-call overrides."""
        base = self._spec
        return DecisionSpec(
            kind=base.kind,
            questions=base.questions,
            model=base.model if model is None else model,
            timeout_seconds=(
                base.timeout_seconds if timeout_seconds is None else timeout_seconds
            ),
            persist=base.persist if persist is None else persist,
            spend_hook=base.spend_hook if spend_hook is None else spend_hook,
            credential_resolver=base.credential_resolver,
            metadata={**dict(base.metadata), **dict(metadata or {})},
        )

    def run(  # noqa: PLR0913
        self,
        input_data: DecisionInput,
        *,
        user: Any = None,
        metadata: Mapping[str, Any] | None = None,
        client: Any = None,
        persist: bool | None = None,
        spend_hook: SpendHook | None = None,
        timeout_seconds: float | None = None,
    ) -> DecisionResult:
        """Synchronously evaluate ``input_data`` against this assistant's rubric."""
        return run_decision_call(
            self._spec,
            input_data,
            user=user,
            client=client if client is not None else self._client,
            persist=persist,
            metadata=metadata,
            spend_hook=spend_hook,
            timeout_seconds=timeout_seconds,
        )

    async def arun(  # noqa: PLR0913
        self,
        input_data: DecisionInput,
        *,
        user: Any = None,
        metadata: Mapping[str, Any] | None = None,
        client: Any = None,
        persist: bool | None = None,
        spend_hook: SpendHook | None = None,
        timeout_seconds: float | None = None,
    ) -> DecisionResult:
        """Asynchronously evaluate ``input_data`` against this assistant's rubric."""
        return await arun_decision_call(
            self._spec,
            input_data,
            user=user,
            client=client if client is not None else self._client,
            persist=persist,
            metadata=metadata,
            spend_hook=spend_hook,
            timeout_seconds=timeout_seconds,
        )
