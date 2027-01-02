"""Declarative Decisions runners with committed holds, replay and deterministic batching."""

from __future__ import annotations

import json
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from types import MappingProxyType
from typing import TYPE_CHECKING
from typing import Any

from asgiref.sync import sync_to_async

from django_ergo.assistants.assistant import _run_coro_sync
from django_ergo.assistants.spend import SpendContext
from django_ergo.assistants.spend import SpendDeniedError
from django_ergo.assistants.spend import SpendHook
from django_ergo.assistants.spend import SpendRecord
from django_ergo.assistants.spend import apply_before_call_result
from django_ergo.assistants.spend import invoke_async_hook
from django_ergo.assistants.spend import invoke_async_uncertain_error_hook
from django_ergo.conversation.spend_guard import SpendDenied
from django_ergo.conversation.spend_guard import is_zero_cash_mode
from django_ergo.conversation.structured_types import UncertainTransportError
from django_ergo.decisions import accounting
from django_ergo.decisions.client import FakeDecisionClient
from django_ergo.decisions.client import GeminiDecision2Client
from django_ergo.decisions.client import estimate_decision_cost
from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
from django_ergo.decisions.constants import DEFAULT_MAX_QUESTIONS_PER_BATCH
from django_ergo.decisions.constants import DEFAULT_TIMEOUT_SECONDS
from django_ergo.decisions.constants import MAX_QUESTIONS_PER_REQUEST
from django_ergo.decisions.requests import compute_request_fingerprint
from django_ergo.decisions.requests import estimate_worst_case_cost_usd
from django_ergo.decisions.requests import replay_result
from django_ergo.decisions.requests import response_payload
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

_KIND_MAX_LENGTH = 64


def _validate_batch_size(value):
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= MAX_QUESTIONS_PER_REQUEST
    ):
        msg = "max_questions_per_batch must be an integer between 1 and 1000"
        raise ValueError(msg)
    return value


@dataclass(frozen=True)
class DecisionSpec:
    """Immutable rubric and policy; large rubrics are chunked at dispatch."""

    kind: str
    questions: Mapping[str, DecisionQuestion]
    model: str = DEFAULT_DECISIONS_MODEL
    timeout_seconds: float | None = None
    persist: bool = True
    spend_hook: SpendHook | None = None
    spend_guard: Any = None
    credential_resolver: Callable[[], str] | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    max_questions_per_batch: int = DEFAULT_MAX_QUESTIONS_PER_BATCH
    use_cache: bool = True
    replay_cache: Any = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.kind, str)
            or not self.kind.strip()
            or len(self.kind.strip()) > _KIND_MAX_LENGTH
        ):
            msg = (
                "DecisionSpec.kind must be a non-empty string of at most 64 characters"
            )
            raise ValueError(msg)
        if not isinstance(self.model, str) or not self.model.strip():
            msg = "DecisionSpec.model must be a non-empty string"
            raise ValueError(msg)
        if self.timeout_seconds is not None and (
            isinstance(self.timeout_seconds, bool)
            or not is_finite_float(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            msg = "DecisionSpec.timeout_seconds must be a positive finite number"
            raise ValueError(msg)
        _validate_batch_size(self.max_questions_per_batch)
        validate_and_serialize_questions(self.questions, enforce_limit=False)
        object.__setattr__(self, "kind", self.kind.strip())
        object.__setattr__(self, "model", self.model.strip())
        object.__setattr__(self, "questions", MappingProxyType(dict(self.questions)))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def rubric_hash(self) -> str:
        return compute_rubric_hash(self.questions, model=self.model)


def _build_default_client(spec):
    from django_ergo.conversation.inference_policy import PolicyError
    from django_ergo.conversation.inference_policy import names_private_model

    if names_private_model(spec.model):
        msg = "Private models require an explicit private client"
        raise PolicyError(msg)
    return GeminiDecision2Client(
        credential_resolver=spec.credential_resolver,
        model=spec.model,
        timeout_seconds=spec.timeout_seconds or DEFAULT_TIMEOUT_SECONDS,
    )


def _cache_scope_metadata(metadata):
    # Match the persisted replay contract: absent/null/empty refs share a scope.
    return {
        key: value
        for key, value in metadata.items()
        if not (key in {"project_ref", "job_ref"} and (value is None or value == ""))
    }


def _cache_key(spec, fingerprint, user, metadata, paid):
    from django_ergo.assistants.batch import _request_digest

    parts = (
        spec.kind,
        "live" if paid else "offline",
        str(getattr(user, "pk", "")),
        accounting.reference(metadata, "project_ref"),
        accounting.reference(metadata, "job_ref"),
        fingerprint,
        _request_digest(_cache_scope_metadata(metadata)),
    )
    digest = sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()
    return f"ergo:decisions:{digest}"


def _cache_get(spec, fingerprint, user, metadata, paid):
    if not spec.use_cache or spec.replay_cache is False:
        return None
    if spec.replay_cache is not None and spec.replay_cache is not True:
        from django_ergo.assistants.batch import _UncacheableRequestError

        try:
            key = _cache_key(spec, fingerprint, user, metadata, paid)
        except _UncacheableRequestError:
            return None
        payload = spec.replay_cache.get(key)
        if (
            isinstance(payload, dict)
            and payload.get("_request_fingerprint") == fingerprint
            and payload.get("_cache_scope") == key
        ):
            return payload
        return None
    if spec.persist:
        return accounting.lookup(spec, fingerprint, user, metadata, paid)
    return None


def _cache_store(spec, fingerprint, user, metadata, result, paid):  # noqa: PLR0913
    cache = spec.replay_cache
    if (
        spec.use_cache
        and cache is not None
        and cache is not True
        and cache is not False
        and result.ok
    ):
        from django_ergo.assistants.batch import _UncacheableRequestError

        try:
            key = _cache_key(spec, fingerprint, user, metadata, paid)
        except _UncacheableRequestError:
            return
        payload = {
            **response_payload(result),
            "_request_fingerprint": fingerprint,
            "_cache_scope": key,
        }
        if hasattr(cache, "set"):
            cache.set(key, payload)
        else:
            cache[key] = payload


def _record(ctx, result):
    ctx.record = SpendRecord(
        kind=ctx.kind,
        surface="decision",
        model=result.model,
        ok=result.ok,
        status="ok" if result.ok else str(result.error_code),
        input_tokens=result.input_tokens or 0,
        output_tokens=result.output_tokens,
        cost_usd=result.cost_usd,
        call_id=str(result.call_id or ""),
        reservation=ctx.reservation,
        metadata=MappingProxyType(dict(ctx.metadata)),
    )


async def _denied(spec, message, fingerprint, user, metadata):
    result = DecisionResult(
        ok=False,
        model=spec.model,
        rubric_hash=spec.rubric_hash,
        error_code=DecisionErrorCode.SPEND_DENIED,
        error_message=str(message),
        cost_usd=Decimal(0),
        estimated_cost_usd=Decimal(0),
        request_fingerprint=fingerprint,
    )
    if spec.persist:
        row = await sync_to_async(accounting.persist_denial)(
            spec, result, fingerprint, user=user, metadata=metadata
        )
        result = replace(result, call_id=row.pk)
    return result


def _check_guard_client(spec, client):
    identity_getter = getattr(client, "get_transport_identity", None)
    if identity_getter is None:
        message = "Guarded Decisions clients must expose get_transport_identity()"
        raise SpendDeniedError(message)
    client_identity = identity_getter(model=spec.model)
    spec.spend_guard.check_transport(client_identity)
    current_identity = getattr(spec.spend_guard.current, "identity", "")
    if current_identity and current_identity != client_identity:
        message = "Decisions client identity does not match spend authority"
        raise SpendDeniedError(message)
    refresh = getattr(spec.spend_guard.current, "refresh", None)
    if callable(refresh):
        refresh()
    current_identity = getattr(spec.spend_guard.current, "identity", "")
    if current_identity and current_identity != client_identity:
        message = "Decisions client identity does not match spend authority"
        raise SpendDeniedError(message)


async def _run_chunk(spec, input_data, *, user, client, metadata, sync_dispatch):  # noqa: C901, PLR0912, PLR0913, PLR0915
    fingerprint = compute_request_fingerprint(
        input_data, spec.questions, model=spec.model
    )
    cacheable_scope = True
    if metadata.get("batch_cache_namespace"):
        from django_ergo.assistants.batch import _request_digest
        from django_ergo.assistants.batch import _UncacheableRequestError

        try:
            fingerprint = _request_digest(
                (fingerprint, _cache_scope_metadata(metadata))
            )
        except _UncacheableRequestError:
            cacheable_scope = False
    paid = not isinstance(client, FakeDecisionClient)
    payload = (
        await sync_to_async(_cache_get)(spec, fingerprint, user, metadata, paid)
        if cacheable_scope
        else None
    )
    if payload is not None:
        return replay_result(payload, fingerprint)
    if paid and is_zero_cash_mode():
        return await _denied(
            spec,
            "zero_cash_mode refuses live Decisions calls",
            fingerprint,
            user,
            metadata,
        )
    from django_ergo.decisions.fireworks_client import FireworksDecisionClient

    grant = None
    if paid and isinstance(client, FireworksDecisionClient):
        grant = client._authorize(spec.model)  # noqa: SLF001 -- repeat immediately before send
    amount = (
        estimate_worst_case_cost_usd(
            input_data,
            spec.questions,
            model=spec.model,
            max_output_tokens=getattr(client, "max_output_tokens", 0),
        )
        if paid
        else Decimal(0)
    )
    ctx = SpendContext(
        kind=spec.kind,
        surface="decision",
        model=spec.model,
        user=user,
        rubric_hash=spec.rubric_hash,
        estimated_cost_usd=amount,
        metadata=dict(metadata),
    )
    hook = spec.spend_hook
    # A caller's transaction must not enclose the hook's or our reservation.
    if paid:
        try:
            await sync_to_async(accounting.assert_dispatch_outside_atomic)()
        except SpendDeniedError as exc:
            return await _denied(spec, exc, fingerprint, user, metadata)
    if hook is not None:
        try:
            apply_before_call_result(
                ctx, await invoke_async_hook(hook, "before_call", ctx)
            )
        except SpendDeniedError as exc:
            return await _denied(spec, exc, fingerprint, user, metadata)
    try:
        if paid and spec.spend_guard is not None:
            await sync_to_async(_check_guard_client)(spec, client)
        hold = await sync_to_async(accounting.begin)(
            spec,
            fingerprint,
            amount,
            user=user,
            metadata=metadata,
            persist=spec.persist,
            paid=paid,
            guard=spec.spend_guard,
            grant=grant,
            max_output_tokens=getattr(client, "max_output_tokens", 0),
            identity=getattr(client, "get_transport_identity", lambda **kw: "")(
                model=spec.model
            ),
        )
    except (SpendDeniedError, SpendDenied) as exc:
        if hook is not None:
            await invoke_async_hook(hook, "on_error", ctx, exc)
        return await _denied(spec, exc, fingerprint, user, metadata)
    except BaseException as exc:
        if hook is not None:
            await invoke_async_hook(hook, "on_error", ctx, exc)
        raise
    try:
        dispatch_kwargs = (
            {"_after_ledger": True}
            if isinstance(client, FireworksDecisionClient)
            else {}
        )
        if sync_dispatch:
            result = await sync_to_async(client.decide)(
                input_data,
                spec.questions,
                model=spec.model,
                timeout_seconds=spec.timeout_seconds,
                **dispatch_kwargs,
            )
        else:
            result = await client.adecide(
                input_data,
                spec.questions,
                model=spec.model,
                timeout_seconds=spec.timeout_seconds,
                **dispatch_kwargs,
            )
    except BaseException as exc:
        failure = DecisionResult(
            ok=False,
            model=spec.model,
            rubric_hash=spec.rubric_hash,
            error_code=DecisionErrorCode.TRANSPORT_ERROR,
            error_message=f"{type(exc).__name__}: uncertain outcome",
            cost_usd=None if paid else Decimal(0),
            reserved_usd=hold.amount,
            request_fingerprint=fingerprint,
        )
        await sync_to_async(accounting.finish)(
            hold, spec, failure, user=user, metadata=metadata
        )
        _record(ctx, failure)
        if hook is not None:
            if isinstance(exc, UncertainTransportError) or paid:
                await invoke_async_uncertain_error_hook(hook, ctx, exc)
            else:
                await invoke_async_hook(hook, "on_error", ctx, exc)
        raise
    safe_refusal = result.error_code in {
        DecisionErrorCode.MISSING_CREDENTIALS,
        DecisionErrorCode.INVALID_INPUT,
        DecisionErrorCode.SPEND_DENIED,
    }
    cost = (
        Decimal(0)
        if not paid or safe_refusal
        else result.cost_usd
        if spec.model.startswith("accounts/fireworks/")
        else estimate_decision_cost(spec.model, result.input_tokens)
    )
    result = replace(
        result,
        cost_usd=cost,
        reserved_usd=hold.amount,
        request_fingerprint=fingerprint,
        call_id=hold.row.pk if hold.row else None,
    )
    await sync_to_async(accounting.finish)(
        hold, spec, result, user=user, metadata=metadata
    )
    _record(ctx, result)
    if hook is not None:
        if result.error_code in {
            DecisionErrorCode.TIMEOUT,
            DecisionErrorCode.TRANSPORT_ERROR,
        } or result.http_status in {502, 504}:
            error = UncertainTransportError(
                result.error_message, provider="google", model=spec.model
            )
            await invoke_async_uncertain_error_hook(hook, ctx, error)
        else:
            await invoke_async_hook(hook, "after_call", ctx, result)
    if cacheable_scope:
        await sync_to_async(_cache_store)(
            spec, fingerprint, user, metadata, result, paid
        )
    return result


def _combine(spec, results):
    if len(results) == 1 and len(spec.questions) <= spec.max_questions_per_batch:
        return results[0]
    failed = next(((i, r) for i, r in enumerate(results) if not r.ok), None)
    modalities = {}
    answers = {}
    for result in results:
        answers.update(result.answers)
        for modality, count in result.input_tokens_by_modality.items():
            modalities[modality] = modalities.get(modality, 0) + count
    return DecisionResult(
        ok=failed is None,
        model=spec.model,
        rubric_hash=spec.rubric_hash,
        answers=answers,
        input_tokens=sum(r.input_tokens for r in results)
        if all(r.input_tokens is not None for r in results)
        else None,
        input_tokens_by_modality=modalities,
        output_tokens=sum(r.output_tokens for r in results),
        estimated_cost_usd=sum((r.estimated_cost_usd for r in results), Decimal(0))
        if all(r.estimated_cost_usd is not None for r in results)
        else None,
        cost_usd=sum((r.cost_usd for r in results), Decimal(0))
        if all(r.cost_usd is not None for r in results)
        else None,
        reserved_usd=sum((r.reserved_usd or Decimal(0) for r in results), Decimal(0)),
        replayed=all(r.replayed for r in results),
        latency_ms=sum(r.latency_ms for r in results),
        chunk_results=tuple(results),
        http_status=failed[1].http_status if failed else None,
        error_code=failed[1].error_code if failed else None,
        error_message=f"Chunk {failed[0] + 1} failed: {failed[1].error_message}"
        if failed
        else "",
    )


async def arun_decision_call(  # noqa: PLR0913
    spec: DecisionSpec,
    input_data: DecisionInput,
    *,
    user: Any = None,
    client: Any = None,
    persist: bool | None = None,
    metadata: Mapping[str, Any] | None = None,
    spend_hook: SpendHook | None = None,
    spend_guard: Any = None,
    timeout_seconds: float | None = None,
    use_cache: bool | None = None,
    replay_cache: Any = None,
    max_questions_per_batch: int | None = None,
    _sync_dispatch: bool = False,
) -> DecisionResult:
    """Execute ordered chunks; each chunk reserves, dispatches once and settles."""
    overrides = {
        name: value
        for name, value in {
            "persist": persist,
            "spend_hook": spend_hook,
            "spend_guard": spend_guard,
            "timeout_seconds": timeout_seconds,
            "use_cache": use_cache,
            "replay_cache": replay_cache,
            "max_questions_per_batch": max_questions_per_batch,
        }.items()
        if value is not None
    }
    spec = replace(spec, **overrides)
    active = client if client is not None else _build_default_client(spec)
    if spec.model.startswith("accounts/fireworks/"):
        from django_ergo.conversation.inference_policy import PolicyError
        from django_ergo.decisions.fireworks_client import FireworksDecisionClient

        if not isinstance(active, FireworksDecisionClient | FakeDecisionClient):
            msg = "Private Fireworks models require a FireworksDecisionClient"
            raise PolicyError(msg)
    merged = {**dict(spec.metadata), **dict(metadata or {})}
    items = list(spec.questions.items())
    results = []
    for start in range(0, len(items), spec.max_questions_per_batch):
        chunk = replace(
            spec, questions=dict(items[start : start + spec.max_questions_per_batch])
        )
        result = await _run_chunk(
            chunk,
            input_data,
            user=user,
            client=active,
            metadata=merged,
            sync_dispatch=_sync_dispatch,
        )
        results.append(result)
        if not result.ok:
            break
    combined = _combine(spec, results)
    if len(spec.questions) > spec.max_questions_per_batch:
        combined = replace(
            combined,
            request_fingerprint=compute_request_fingerprint(
                input_data, spec.questions, model=spec.model
            ),
        )
    return combined


def run_decision_call(
    spec: DecisionSpec, input_data: DecisionInput, **kwargs
) -> DecisionResult:
    """WSGI/Celery/ASGI-safe synchronous API, preserving contextvars."""
    return _run_coro_sync(
        arun_decision_call, spec, input_data, _sync_dispatch=True, **kwargs
    )


run_decision_call_sync = run_decision_call


class DecisionAssistant:
    """Reusable declarative rubric with sync, async, replay and ranking APIs."""

    kind = ""
    questions: Mapping[str, DecisionQuestion] = MappingProxyType({})
    model = DEFAULT_DECISIONS_MODEL
    timeout_seconds = None
    persist = True
    spend_hook = None
    spend_guard = None
    credential_resolver = None
    metadata: Mapping[str, Any] = MappingProxyType({})
    client = None
    use_cache = True
    replay_cache = None
    max_questions_per_batch = DEFAULT_MAX_QUESTIONS_PER_BATCH

    def __init__(self, *, client=None, **options):
        from dataclasses import fields

        cls = type(self)
        known = {f.name for f in fields(DecisionSpec)}
        unknown = set(options) - known
        if unknown:
            msg = f"Unknown DecisionAssistant options: {sorted(unknown)}"
            raise TypeError(msg)
        values = {name: options.get(name, getattr(cls, name)) for name in known}
        from django_ergo.decisions.fireworks_client import FireworksDecisionClient

        active_client = cls.client if client is None else client
        if (
            isinstance(active_client, FireworksDecisionClient)
            and "model" not in options
            and cls.model == DEFAULT_DECISIONS_MODEL
        ):
            values["model"] = active_client.model
        values["metadata"] = {
            **dict(cls.metadata),
            **dict(options.get("metadata") or {}),
        }
        self._spec = DecisionSpec(**values)
        self._client = cls.client if client is None else client

    @property
    def decision_client(self):
        return self._client

    @property
    def spec(self) -> DecisionSpec:
        return self._spec

    @property
    def rubric_hash(self) -> str:
        return self._spec.rubric_hash

    def build_spec(self, **overrides) -> DecisionSpec:
        if overrides.get("metadata") is not None:
            overrides["metadata"] = {**self._spec.metadata, **overrides["metadata"]}
        return replace(
            self._spec, **{k: v for k, v in overrides.items() if v is not None}
        )

    def run(self, input_data: DecisionInput, **kwargs) -> DecisionResult:
        client = kwargs.pop("client", None)
        return run_decision_call(
            self._spec,
            input_data,
            client=self._client if client is None else client,
            **kwargs,
        )

    run_sync = run

    async def arun(self, input_data: DecisionInput, **kwargs) -> DecisionResult:
        client = kwargs.pop("client", None)
        return await arun_decision_call(
            self._spec,
            input_data,
            client=self._client if client is None else client,
            **kwargs,
        )

    async def arun_batch(self, items: Any, **kwargs: Any) -> Any:
        """Asynchronously execute a batch of items through this DecisionAssistant."""
        from django_ergo.assistants.batch import arun_batch

        return await arun_batch(self, items, **kwargs)

    def run_batch(self, items: Any, **kwargs: Any) -> Any:
        """Synchronously execute a batch of items through this DecisionAssistant."""
        from django_ergo.assistants.batch import run_batch

        return run_batch(self, items, **kwargs)

    def rank_candidates(self, candidates, rubric, **kwargs):
        from django_ergo.decisions.ranking import rank_candidates

        return rank_candidates(candidates, rubric, assistant=self, **kwargs)

    rank_candidates_sync = rank_candidates

    async def arank_candidates(self, candidates, rubric, **kwargs):
        from django_ergo.decisions.ranking import arank_candidates

        return await arank_candidates(candidates, rubric, assistant=self, **kwargs)
