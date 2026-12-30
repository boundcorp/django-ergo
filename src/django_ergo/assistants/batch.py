"""Prefix-cache-friendly, concurrency-bounded, and tiered-funnel batch runners.

Provides:
- ``BatchItem``, ``BatchItemResult``, ``BatchRunResult``, ``BatchChunkResult``
- ``run_batch`` / ``arun_batch`` for ``Assistant`` and ``DecisionAssistant``
- ``run_batch_chunk`` / ``arun_batch_chunk`` and ``run_batch_continuation`` /
  ``arun_batch_continuation`` returning ``AsyncTaskContinuation`` for Celery chunking
- ``TieredBatchFunnel`` (Tier-1 ``DecisionAssistant`` with 900-question packing +
  replay cache -> auto-accept high confidence -> escalate ambiguous/flagged items
  to Tier-2/3/4 ``Assistant``)

Kept strictly inside the embeddable core: ``django_ergo.async_tasks`` and
``django_ergo.decisions`` are imported lazily only when used.
"""

from __future__ import annotations

import asyncio
import datetime
import enum
import hashlib
import inspect
import json
import logging
import sys
import uuid
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from dataclasses import fields
from dataclasses import is_dataclass
from dataclasses import replace
from decimal import Decimal
from pathlib import PurePath
from types import MappingProxyType
from typing import TYPE_CHECKING
from typing import Any

from django_ergo.assistants.assistant import _run_coro_sync
from django_ergo.assistants.spend import SpendDeniedError
from django_ergo.conversation.structured_types import is_uncertain_transport_error

if TYPE_CHECKING:
    from django_ergo.assistants.assistant import Assistant
    from django_ergo.assistants.spend import SpendHook
    from django_ergo.decisions.assistant import DecisionAssistant
    from django_ergo.decisions.types import DecisionQuestion
    from django_ergo.decisions.types import DecisionResult

logger = logging.getLogger(__name__)

_DEFAULT_CONFIDENCE_THRESHOLD = 0.85
_DEFAULT_DECISION_CHUNK_SIZE = 900


@dataclass(frozen=True)
class BatchItem:
    """One item in a batch run with a stable ``item_id`` for idempotent tracking."""

    item_id: str
    input: Any
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.item_id, str) or not self.item_id.strip():
            msg = "BatchItem.item_id must be a non-empty string"
            raise ValueError(msg)
        object.__setattr__(self, "item_id", self.item_id.strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata or {}))
        )

    @property
    def payload(self) -> Any:
        """Alias for ``input``."""
        return self.input


@dataclass(frozen=True)
class BatchItemResult:
    """Outcome for one item in a batch run."""

    item_id: str
    index: int
    ok: bool
    status: str
    parsed: Any = None
    result: Any = None
    error: str = ""
    error_type: str = ""
    uncertain_transport: bool = False
    spend_denied: bool = False
    skipped_from_cache: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: Decimal | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class BatchRunResult:
    """Aggregated outcome and token/cost telemetry for a completed batch."""

    items: tuple[BatchItemResult, ...]
    total_count: int
    succeeded_count: int
    failed_count: int
    skipped_count: int = 0
    uncertain_count: int = 0
    spend_denied_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: Decimal | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def ok(self) -> bool:
        """True when zero items failed."""
        return self.failed_count == 0

    @property
    def by_id(self) -> dict[str, BatchItemResult]:
        """Mapping from ``item_id`` to ``BatchItemResult``."""
        return {item.item_id: item for item in self.items}

    @property
    def failed_items(self) -> tuple[BatchItemResult, ...]:
        """Items that did not succeed."""
        return tuple(item for item in self.items if not item.ok)

    @property
    def uncertain_items(self) -> tuple[BatchItemResult, ...]:
        """Items that encountered ``UncertainTransportError`` (never auto-retried)."""
        return tuple(item for item in self.items if item.uncertain_transport)

    def get(self, item_id: str, default: Any = None) -> BatchItemResult | Any:
        """Look up one item result by ``item_id``."""
        for item in self.items:
            if item.item_id == item_id:
                return item
        return default


@dataclass(frozen=True)
class BatchChunkResult:
    """Result of executing one bounded chunk, with optional ``AsyncTaskContinuation``."""

    batch_result: BatchRunResult
    offset: int
    next_offset: int
    total_items: int
    has_more: bool
    continuation: Any = None

    def as_task_result(self) -> Any:
        """Return ``continuation`` if items remain, else ``batch_result``."""
        if self.has_more and self.continuation is not None:
            return self.continuation
        return self.batch_result


def _validate_max_concurrency(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = "max_concurrency must be a positive integer"
        raise ValueError(msg)
    return value


def _validate_chunk_params(offset: int, chunk_size: int) -> tuple[int, int]:
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        msg = "offset must be a non-negative integer"
        raise ValueError(msg)
    if (
        isinstance(chunk_size, bool)
        or not isinstance(chunk_size, int)
        or chunk_size <= 0
    ):
        msg = "chunk_size must be a positive integer"
        raise ValueError(msg)
    return offset, chunk_size


def normalize_batch_items(
    items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
    *,
    start_index: int = 0,
) -> list[BatchItem]:
    """Normalize raw payloads, mappings, or ``BatchItem`` objects with unique IDs."""
    if isinstance(items, str | bytes | bytearray):
        msg = "items must be a sequence or mapping of batch inputs, not a raw string/bytes"
        raise TypeError(msg)

    normalized: list[BatchItem] = []
    seen_ids: set[str] = set()

    if isinstance(items, Mapping):
        entries = [
            BatchItem(item_id=str(key), input=value) for key, value in items.items()
        ]
    else:
        entries = []
        for idx, entry in enumerate(items):
            if isinstance(entry, BatchItem):
                entries.append(entry)
            else:
                entries.append(BatchItem(item_id=str(start_index + idx), input=entry))

    for item in entries:
        if item.item_id in seen_ids:
            msg = f"Duplicate batch item_id: {item.item_id!r}"
            raise ValueError(msg)
        seen_ids.add(item.item_id)
        normalized.append(item)
    return normalized


def _is_decision_assistant(runner: Any) -> bool:
    return hasattr(runner, "decision_client") and hasattr(runner, "rubric_hash")


def _build_shared_instructions(
    runner: Any,
    *,
    shared_prefix: str = "",
    instructions_override: str | None = None,
) -> str | None:
    base = (
        instructions_override
        if instructions_override is not None
        else getattr(runner, "instructions", "")
    )
    prefix = shared_prefix.strip() if isinstance(shared_prefix, str) else ""
    if prefix and base:
        return f"{base}\n\n{prefix}"
    if prefix:
        return prefix
    return instructions_override


class _UncacheableRequestError(Exception):
    """Raised when a request component lacks a deterministic cross-process identity."""


_NON_REQUEST_KWARGS = frozenset(
    {"spend_hook", "replay_cache", "spend_guard", "credential_resolver"}
)
_IGNORED_DATACLASS_FIELDS = _NON_REQUEST_KWARGS
_REQUEST_CONFIG_ATTRS = (
    "engine_type",
    "transport_type",
    "endpoint",
    "base_url",
    "model",
    "config",
    "instructions",
    "response_format",
    "temperature",
    "max_tokens",
    "thinking_level",
    "thinking_budget",
)


def _canonical_temporal(
    value: datetime.datetime | datetime.date | datetime.time, kind: str
) -> Any:
    if isinstance(value, datetime.datetime):
        tz = value.tzinfo
        if tz is not None:
            offset = value.utcoffset()
            tz_info: Any = [
                tz.tzname(value),
                offset.total_seconds() if offset is not None else None,
            ]
        else:
            tz_info = None
        return [kind, value.isoformat(), value.fold, tz_info]
    if isinstance(value, datetime.time):
        tz = value.tzinfo
        if tz is not None:
            offset = value.utcoffset()
            tz_info = [
                tz.tzname(None),
                offset.total_seconds() if offset is not None else None,
            ]
        else:
            tz_info = None
        return [kind, value.isoformat(), value.fold, tz_info]
    return [kind, value.isoformat()]


def _canonical_object(value: Any, kind: str) -> Any:
    django_models = sys.modules.get("django.db.models")
    if django_models is not None and isinstance(value, django_models.Model):
        if value.pk is None:
            msg = f"Unsaved Django model {kind} cannot be hashed deterministically"
            raise _UncacheableRequestError(msg)
        return [
            "django_model",
            value._meta.label_lower,  # noqa: SLF001 - Django model metadata API
            _canonical_request(value.pk),
        ]

    request_fields: dict[str, Any] = {}
    for name in _REQUEST_CONFIG_ATTRS:
        if hasattr(value, name):
            attr = getattr(value, name)
            if not callable(attr):
                request_fields[name] = _canonical_request(attr)
    if request_fields:
        return [kind, request_fields]

    msg = f"Object of type {kind} has no deterministic cache identity"
    raise _UncacheableRequestError(msg)


def _canonical_scalar(value: Any, kind: str) -> tuple[bool, Any]:
    result: Any = None
    matched = True
    if isinstance(value, enum.Enum):
        result = [kind, value.name, _canonical_request(value.value)]
    elif value is None or isinstance(value, str | int | float | bool):
        result = [kind, value]
    elif isinstance(value, bytes | bytearray | memoryview):
        raw = value.tobytes() if isinstance(value, memoryview) else bytes(value)
        result = ["bytes", len(raw), hashlib.sha256(raw).hexdigest()]
    elif isinstance(value, Decimal | uuid.UUID):
        result = [kind, str(value)]
    elif isinstance(value, datetime.datetime | datetime.date | datetime.time):
        result = _canonical_temporal(value, kind)
    elif isinstance(value, PurePath):
        result = [kind, str(value)]
    else:
        matched = False
    return matched, result


def _canonical_request(value: Any) -> Any:
    """Typed deterministic canonical JSON without ever hashing memory addresses."""
    kind = f"{type(value).__module__}.{type(value).__qualname__}"
    matched, result = _canonical_scalar(value, kind)
    if matched:
        return result
    if isinstance(value, Mapping):
        pairs = [
            [_canonical_request(k), _canonical_request(v)] for k, v in value.items()
        ]
        result = [
            "mapping",
            sorted(
                pairs,
                key=lambda pair: json.dumps(
                    pair[0], sort_keys=True, separators=(",", ":")
                ),
            ),
        ]
    elif isinstance(value, list | tuple):
        result = [kind, [_canonical_request(v) for v in value]]
    elif isinstance(value, set | frozenset):
        elements = [_canonical_request(v) for v in value]
        result = [
            kind,
            sorted(
                elements,
                key=lambda el: json.dumps(el, sort_keys=True, separators=(",", ":")),
            ),
        ]
    elif isinstance(value, type) and hasattr(value, "model_json_schema"):
        result = ["schema", _canonical_request(value.model_json_schema())]
    elif hasattr(value, "model_dump") and callable(value.model_dump):
        result = [kind, _canonical_request(value.model_dump())]
    elif is_dataclass(value) and not isinstance(value, type):
        result = [
            kind,
            {
                f.name: _canonical_request(getattr(value, f.name))
                for f in fields(value)
                if f.name not in _IGNORED_DATACLASS_FIELDS
            },
        ]
    else:
        result = _canonical_object(value, kind)
    return result


def _request_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            _canonical_request(value), sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


_UNSET = object()


def _default_decision_transport_identity(spec: Any, effective_model: str) -> str:
    from django.conf import settings

    from django_ergo.conversation.transport_identity import identity
    from django_ergo.decisions.constants import DECISIONS_API_URL

    cfg = (getattr(settings, "DJANGO_ERGO", None) or {}) if settings.configured else {}
    key_env = str(cfg.get("GEMINI_API_KEY_ENV") or "").strip()
    if getattr(spec, "credential_resolver", None) is not None:
        msg = "Dynamic credential resolver is not cacheable"
        raise _UncacheableRequestError(msg)
    inline = not key_env and bool(cfg.get("DECISIONS_API_KEY"))
    return identity(
        "google",
        "api",
        {"api_key": inline, "base_url": DECISIONS_API_URL.removesuffix("/decisions")},
        key_env=key_env,
        account="",
        model=effective_model,
    )


def _validate_decision_transport_identity(transport_id: str) -> None:
    try:
        _, _, source, account, _, _ = json.loads(transport_id)
    except (ValueError, TypeError):
        msg = "Invalid transport identity"
        raise _UncacheableRequestError(msg) from None
    if source == "unidentified-inline-credential" and not str(account or "").strip():
        msg = "Inline credential has no account identity"
        raise _UncacheableRequestError(msg)


def _decision_client_identity(
    client: Any,
    spec: Any,
    *,
    timeout_seconds: Any = None,
) -> dict[str, Any]:
    """Return a deterministic, secret-free outer cache identity for a decision client.

    Fails closed by raising ``_UncacheableRequestError`` when the client is
    custom/opaque or non-deterministic (e.g. ``FakeDecisionClient`` with a
    callable ``handler`` or mutable ``results`` queue).
    """
    from django_ergo.decisions.client import FakeDecisionClient
    from django_ergo.decisions.client import GeminiDecision2Client
    from django_ergo.decisions.constants import DECISIONS_API_URL
    from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
    from django_ergo.decisions.constants import DEFAULT_TIMEOUT_SECONDS

    spec_model = getattr(spec, "model", None) or DEFAULT_DECISIONS_MODEL
    spec_timeout = getattr(spec, "timeout_seconds", None)
    if client is None:
        effective_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else (spec_timeout or DEFAULT_TIMEOUT_SECONDS)
        )
        if isinstance(effective_timeout, bool):
            msg = "Default decision client timeout is not a valid number"
            raise _UncacheableRequestError(msg)
        try:
            transport_id = _default_decision_transport_identity(spec, spec_model)
            timeout_val = float(effective_timeout)
        except (ValueError, TypeError):
            msg = "Default decision client configuration has no deterministic cache identity"
            raise _UncacheableRequestError(msg) from None
        _validate_decision_transport_identity(transport_id)
        return {
            "mode": "live",
            "provider": "google",
            "client_class": (
                f"{GeminiDecision2Client.__module__}."
                f"{GeminiDecision2Client.__qualname__}"
            ),
            "model": spec_model,
            "endpoint": DECISIONS_API_URL,
            "account_ref": "",
            "timeout_seconds": timeout_val,
            "transport_identity": transport_id,
            "transports": (None, None, None, None),
        }

    client_cls = type(client)
    client_class_name = f"{client_cls.__module__}.{client_cls.__qualname__}"

    if client_cls is FakeDecisionClient:
        if client.handler is not None or client.results:
            msg = "Dynamic FakeDecisionClient has no deterministic cache identity"
            raise _UncacheableRequestError(msg)
        return {
            "mode": "offline",
            "provider": "fake",
            "client_class": client_class_name,
            "model": client.model,
            "answers": client.answers,
            "input_tokens": client.input_tokens,
            "input_tokens_by_modality": client.input_tokens_by_modality,
            "latency_ms": client.latency_ms,
            "error_code": client.error_code,
            "error_message": client.error_message,
            "http_status": client.http_status,
        }

    if client_cls is GeminiDecision2Client:
        if any(
            getattr(client, name, None) is not None
            for name in (
                "_transport",
                "_async_transport",
                "_http_client",
                "_async_http_client",
                "_credential_resolver",
            )
        ):
            msg = "Opaque Gemini configuration is not cacheable"
            raise _UncacheableRequestError(msg)
        if (
            getattr(client, "_api_key", None) is not None
            and not str(getattr(client, "account_ref", "") or "").strip()
        ):
            msg = "Inline credential has no account identity"
            raise _UncacheableRequestError(msg)
        try:
            transport_id = client.get_transport_identity(model=spec_model)
        except (ValueError, TypeError):
            msg = "GeminiDecision2Client transport identity could not be resolved"
            raise _UncacheableRequestError(msg) from None
        _validate_decision_transport_identity(transport_id)
        return {
            "mode": "live",
            "provider": "google",
            "client_class": client_class_name,
            "model": client.model,
            "endpoint": client.endpoint,
            "account_ref": client.account_ref,
            "timeout_seconds": client.timeout_seconds,
            "transport_identity": transport_id,
            "transports": (None, None, None, None),
        }

    msg = f"Decision client of type {client_class_name} has no deterministic cache identity"
    raise _UncacheableRequestError(msg)


class _RequestCache:
    """Store and validate identity even when a caller's key function collides."""

    def __init__(  # noqa: PLR0913
        self,
        cache: Any,
        items: Sequence[BatchItem],
        runner: Any,
        context: Any,
        namespace: str | None,
        *,
        is_decision: bool | None = None,
        decision_client: Any = _UNSET,
        decision_timeout_override: Any = None,
    ):
        self.cache = cache
        self.identities: dict[str, str | None] = {}
        if cache is None:
            return
        if namespace is None:
            namespace = uuid.uuid4().hex
        config = {
            name: getattr(runner, name, None)
            for name in (
                "model",
                "tier",
                "instructions",
                "output",
                "output_parser",
                "output_check",
                "text_output",
                "output_tool_name",
                "engine",
                "spec",
                "params",
                "temperature",
                "engine_spec",
                "thinking_level",
                "thinking_budget",
                "toolkits",
                "pre_seeds",
                "budget",
                "metadata",
                "max_tokens",
            )
        }
        engine = getattr(runner, "engine", None)
        config["engine_request"] = {
            name: getattr(engine, name, None)
            for name in (
                "model",
                "config",
                "temperature",
                "max_tokens",
                "thinking_level",
                "thinking_budget",
            )
        }
        effective_is_decision = (
            _is_decision_assistant(runner) if is_decision is None else is_decision
        )
        if effective_is_decision:
            active_client = (
                getattr(runner, "decision_client", None)
                if decision_client is _UNSET
                else decision_client
            )
            try:
                config["decision_client"] = _decision_client_identity(
                    active_client,
                    getattr(runner, "spec", None),
                    timeout_seconds=decision_timeout_override,
                )
            except _UncacheableRequestError:
                for item in items:
                    self.identities[item.item_id] = None
                return
        for item in items:
            try:
                self.identities[item.item_id] = _request_digest(
                    (namespace, config, context, item.input, item.metadata)
                )
            except _UncacheableRequestError:
                self.identities[item.item_id] = None

    def identity(self, item: BatchItem) -> str | None:
        return self.identities.get(item.item_id)

    def read(self, key: str, item: BatchItem) -> Any:
        if self.cache is None:
            return None
        identity = self.identity(item)
        if identity is None:
            return None
        entry = _cache_get(self.cache, _request_digest((key, item.item_id, identity)))
        if (
            isinstance(entry, dict)
            and entry.get("identity") == identity
            and entry.get("item_id") == item.item_id
        ):
            return entry.get("result")
        return None

    def write(self, key: str, item: BatchItem, result: BatchItemResult) -> None:
        if self.cache is None:
            return
        identity = self.identity(item)
        if identity is None:
            return
        _cache_set(
            self.cache,
            _request_digest((key, item.item_id, identity)),
            {"identity": identity, "item_id": item.item_id, "result": result},
        )


def _cache_key(item: BatchItem, cache_key_fn: Callable[[BatchItem], str] | None) -> str:
    if cache_key_fn is not None:
        return str(cache_key_fn(item))
    return item.item_id


def _cache_get(result_cache: Any, key: str) -> Any:
    if result_cache is None:
        return None
    getter = getattr(result_cache, "get", None)
    if callable(getter):
        return getter(key)
    try:
        return result_cache[key]
    except KeyError:
        return None


def _cache_set(result_cache: Any, key: str, value: Any) -> None:
    if result_cache is None:
        return
    setter = getattr(result_cache, "set", None)
    if callable(setter):
        setter(key, value)
        return
    result_cache[key] = value


def _cached_item_result(
    cached: Any, item: BatchItem, index: int
) -> BatchItemResult | None:
    if cached is None:
        return None
    if isinstance(cached, BatchItemResult):
        if cached.uncertain_transport:
            return replace(
                cached,
                item_id=item.item_id,
                index=index,
                skipped_from_cache=True,
                input_tokens=0,
                output_tokens=0,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
                reasoning_tokens=0,
                cost_usd=None,
            )
        if cached.ok:
            return replace(
                cached,
                item_id=item.item_id,
                index=index,
                status="skipped_cached",
                skipped_from_cache=True,
                input_tokens=0,
                output_tokens=0,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
                reasoning_tokens=0,
                cost_usd=Decimal(0),
            )
        return None
    if getattr(cached, "ok", None) is True:
        parsed = getattr(cached, "parsed", getattr(cached, "answers", cached))
        return BatchItemResult(
            item_id=item.item_id,
            index=index,
            ok=True,
            status="skipped_cached",
            parsed=parsed,
            result=cached,
            skipped_from_cache=True,
            cost_usd=Decimal(0),
            metadata=item.metadata,
        )
    return None


def _sum_optional_costs(items: Sequence[BatchItemResult]) -> Decimal | None:
    costs = [item.cost_usd for item in items if item.cost_usd is not None]
    if not costs:
        return None
    return sum(costs, Decimal(0))


def summarize_batch_results(
    results: Sequence[BatchItemResult],
    *,
    metadata: Mapping[str, Any] | None = None,
) -> BatchRunResult:
    """Aggregate per-item ``BatchItemResult`` entries into a ``BatchRunResult``."""
    ordered = tuple(sorted(results, key=lambda r: r.index))
    return BatchRunResult(
        items=ordered,
        total_count=len(ordered),
        succeeded_count=sum(1 for r in ordered if r.ok),
        failed_count=sum(1 for r in ordered if not r.ok),
        skipped_count=sum(1 for r in ordered if r.skipped_from_cache),
        uncertain_count=sum(1 for r in ordered if r.uncertain_transport),
        spend_denied_count=sum(1 for r in ordered if r.spend_denied),
        input_tokens=sum(r.input_tokens for r in ordered),
        output_tokens=sum(r.output_tokens for r in ordered),
        cache_creation_input_tokens=sum(r.cache_creation_input_tokens for r in ordered),
        cache_read_input_tokens=sum(r.cache_read_input_tokens for r in ordered),
        reasoning_tokens=sum(r.reasoning_tokens for r in ordered),
        cost_usd=_sum_optional_costs(ordered),
        metadata=MappingProxyType(dict(metadata or {})),
    )


def _item_result_from_structured(
    item: BatchItem,
    index: int,
    res: Any,
) -> BatchItemResult:
    call = getattr(res, "call", None)
    ok = bool(getattr(res, "ok", False))
    error = str(getattr(res, "error", "") or "")
    error_cat = str(getattr(call, "error_category", "") or "")
    spend_denied = (not ok) and error_cat == "spend"
    uncertain = (not ok) and error_cat == "uncertain_transport"
    status = str(getattr(res, "status", "") or ("completed" if ok else "failed"))
    if spend_denied:
        status = "spend_denied"
    elif uncertain:
        status = "uncertain_transport"
    return BatchItemResult(
        item_id=item.item_id,
        index=index,
        ok=ok,
        status=status,
        parsed=getattr(res, "parsed", None),
        result=res,
        error=error,
        error_type=error_cat,
        uncertain_transport=uncertain,
        spend_denied=spend_denied,
        input_tokens=int(getattr(call, "input_tokens", 0) or 0),
        output_tokens=int(getattr(call, "output_tokens", 0) or 0),
        cache_creation_input_tokens=int(
            getattr(call, "cache_creation_input_tokens", 0) or 0
        ),
        cache_read_input_tokens=int(getattr(call, "cache_read_input_tokens", 0) or 0),
        reasoning_tokens=int(getattr(call, "reasoning_tokens", 0) or 0),
        cost_usd=getattr(call, "cost_usd", None),
        metadata=item.metadata,
    )


def _item_result_from_decision(
    item: BatchItem,
    index: int,
    res: DecisionResult,
) -> BatchItemResult:
    from django_ergo.decisions.types import DecisionErrorCode

    err_code = getattr(res, "error_code", None)
    spend_denied = (not res.ok) and err_code == DecisionErrorCode.SPEND_DENIED
    uncertain = (not res.ok) and err_code in {
        DecisionErrorCode.TRANSPORT_ERROR,
        DecisionErrorCode.TIMEOUT,
    }
    if res.ok:
        status = "completed"
    elif spend_denied:
        status = "spend_denied"
    elif uncertain:
        status = "uncertain_transport"
    else:
        status = "failed"
    return BatchItemResult(
        item_id=item.item_id,
        index=index,
        ok=res.ok,
        status=status,
        parsed=dict(res.answers) if res.ok else None,
        result=res,
        error=res.error_message,
        error_type=err_code.value if err_code is not None else "",
        uncertain_transport=uncertain,
        spend_denied=spend_denied,
        input_tokens=int(res.input_tokens or 0),
        output_tokens=int(res.output_tokens or 0),
        cost_usd=res.cost_usd,
        metadata=item.metadata,
    )


def _item_result_from_exception(
    item: BatchItem,
    index: int,
    exc: BaseException,
) -> BatchItemResult:
    if isinstance(exc, SpendDeniedError):
        return BatchItemResult(
            item_id=item.item_id,
            index=index,
            ok=False,
            status="spend_denied",
            error="Batch item execution failed",
            error_type=type(exc).__name__,
            spend_denied=True,
            metadata=item.metadata,
        )
    if is_uncertain_transport_error(exc):
        return BatchItemResult(
            item_id=item.item_id,
            index=index,
            ok=False,
            status="uncertain_transport",
            error="Batch item execution failed",
            error_type=type(exc).__name__,
            uncertain_transport=True,
            metadata=item.metadata,
        )
    return BatchItemResult(
        item_id=item.item_id,
        index=index,
        ok=False,
        status="failed",
        error="Batch item execution failed",
        error_type=type(exc).__name__,
        metadata=item.metadata,
    )


async def _emit_item_callback(
    callback: Callable[[BatchItemResult], Any] | None,
    item_result: BatchItemResult,
) -> None:
    if callback is None:
        return
    try:
        outcome = callback(item_result)
        if inspect.isawaitable(outcome):
            await outcome
    except Exception:  # noqa: BLE001 - callback failure must never abort sibling items
        logger.warning(
            "on_item_result callback failed",
        )


async def _execute_single_item(  # noqa: PLR0913
    runner: Any,
    item: BatchItem,
    index: int,
    *,
    is_decision: bool,
    active_decision_client: Any = None,
    shared_instructions: str | None,
    base_metadata: Mapping[str, Any],
    call_kwargs: dict[str, Any],
    result_cache: Any,
    cache_key_fn: Callable[[BatchItem], str] | None,
    on_item_result: Callable[[BatchItemResult], Any] | None,
    sync_decision_dispatch: bool,
) -> BatchItemResult:
    key = _cache_key(item, cache_key_fn)
    cached = _cached_item_result(result_cache.read(key, item), item, index)
    if cached is not None:
        await _emit_item_callback(on_item_result, cached)
        return cached

    item_metadata = {
        **dict(base_metadata),
        **dict(item.metadata),
        "batch_item_id": item.item_id,
    }
    try:
        if is_decision:
            from django_ergo.decisions.assistant import arun_decision_call

            per_call = dict(call_kwargs)
            per_call.pop("client", None)
            res = await arun_decision_call(
                runner.spec,
                item.input,
                client=active_decision_client,
                metadata=item_metadata,
                _sync_dispatch=sync_decision_dispatch,
                **per_call,
            )
            item_result = _item_result_from_decision(item, index, res)
        else:
            per_call = dict(call_kwargs)
            if shared_instructions is not None:
                per_call["instructions"] = shared_instructions
            res = await runner.arun(
                item.input,
                metadata=item_metadata,
                **per_call,
            )
            item_result = _item_result_from_structured(item, index, res)
    except Exception as exc:  # noqa: BLE001 - isolate every item failure
        item_result = _item_result_from_exception(item, index, exc)

    if item_result.ok or item_result.uncertain_transport:
        result_cache.write(key, item, item_result)
    await _emit_item_callback(on_item_result, item_result)
    return item_result


async def arun_batch(  # noqa: PLR0913
    assistant: Assistant | DecisionAssistant,
    items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
    *,
    max_concurrency: int = 5,
    shared_prefix: str = "",
    instructions: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    result_cache: Any = None,
    cache_key_fn: Callable[[BatchItem], str] | None = None,
    on_item_result: Callable[[BatchItemResult], Any] | None = None,
    cache_namespace: str | None = None,
    warm_prefix: bool = True,
    _sync_decision_dispatch: bool = False,
    **call_kwargs: Any,
) -> BatchRunResult:
    """Asynchronously execute ``items`` through an ``Assistant`` or ``DecisionAssistant``.

    Keeps the shared ``instructions`` / ``shared_prefix`` / tool schema prefix
    identical across all items to maximize provider prompt-cache hit rates,
    bounds concurrency with ``asyncio.Semaphore(max_concurrency)``, isolates
    per-item failures (never aborting siblings and never retrying
    ``UncertainTransportError``), and supports idempotent resume via
    ``result_cache``. ``cache_namespace`` should identify the tenant/run; the
    default scope is fresh for each run; pass a stable namespace for resume. Identity includes the
    input, instructions, schema, model, metadata and effective call parameters.
    ``warm_prefix=True`` completes item zero before starting the concurrent window.
    """
    concurrency = _validate_max_concurrency(max_concurrency)
    normalized = normalize_batch_items(items)
    base_metadata = dict(metadata or {})
    cache_namespace = (
        cache_namespace
        or base_metadata.get("batch_cache_namespace")
        or uuid.uuid4().hex
    )
    base_metadata["batch_cache_namespace"] = cache_namespace
    if not normalized:
        return summarize_batch_results((), metadata=base_metadata)

    is_decision = _is_decision_assistant(assistant)
    active_decision_client = None
    if is_decision:
        client_override = call_kwargs.get("client")
        active_decision_client = (
            assistant.decision_client if client_override is None else client_override
        )
    shared_instructions = (
        None
        if is_decision
        else _build_shared_instructions(
            assistant,
            shared_prefix=shared_prefix,
            instructions_override=instructions,
        )
    )
    cache_call_kwargs = {
        k: v
        for k, v in call_kwargs.items()
        if k not in _NON_REQUEST_KWARGS and not (is_decision and k == "client")
    }
    result_cache = _RequestCache(
        result_cache,
        normalized,
        assistant,
        (shared_instructions, base_metadata, cache_call_kwargs),
        cache_namespace,
        is_decision=is_decision,
        decision_client=active_decision_client,
        decision_timeout_override=(
            call_kwargs.get("timeout_seconds") if is_decision else None
        ),
    )
    semaphore = asyncio.Semaphore(concurrency)

    async def _bounded(index: int, item: BatchItem) -> BatchItemResult:
        async with semaphore:
            return await _execute_single_item(
                assistant,
                item,
                index,
                is_decision=is_decision,
                active_decision_client=active_decision_client,
                shared_instructions=shared_instructions,
                base_metadata=base_metadata,
                call_kwargs=call_kwargs,
                result_cache=result_cache,
                cache_key_fn=cache_key_fn,
                on_item_result=on_item_result,
                sync_decision_dispatch=_sync_decision_dispatch,
            )

    primed = (
        [await _bounded(0, normalized[0])]
        if warm_prefix and len(normalized) > 1
        else []
    )
    results = primed + list(
        await asyncio.gather(
            *(
                _bounded(idx, item)
                for idx, item in enumerate(normalized)
                if not primed or idx > 0
            )
        )
    )
    return summarize_batch_results(results, metadata=base_metadata)


def run_batch(
    assistant: Assistant | DecisionAssistant,
    items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
    *,
    max_concurrency: int = 5,
    **kwargs: Any,
) -> BatchRunResult:
    """Synchronously execute ``items`` through an ``Assistant`` or ``DecisionAssistant``."""
    return _run_coro_sync(
        arun_batch,
        assistant,
        items,
        max_concurrency=max_concurrency,
        _sync_decision_dispatch=True,
        **kwargs,
    )


async def arun_batch_chunk(  # noqa: PLR0913
    assistant: Assistant | DecisionAssistant,
    items: Sequence[Any] | Mapping[str, Any],
    *,
    offset: int = 0,
    chunk_size: int = 50,
    countdown: float | None = None,
    args: tuple[Any, ...] = (),
    kwargs: Mapping[str, Any] | None = None,
    continuation_kwargs_key: str = "offset",
    apply_options: Mapping[str, Any] | None = None,
    dispatch: Callable[[], Any] | None = None,
    **batch_kwargs: Any,
) -> BatchChunkResult:
    """Run one slice of ``items`` and build an ``AsyncTaskContinuation`` if more remain."""
    clean_offset, clean_chunk_size = _validate_chunk_params(offset, chunk_size)
    all_items = normalize_batch_items(items)
    total = len(all_items)
    window = all_items[clean_offset : clean_offset + clean_chunk_size]
    batch_result = await arun_batch(assistant, window, **batch_kwargs)
    next_offset = clean_offset + len(window)
    has_more = next_offset < total

    continuation = None
    if has_more:
        from django_ergo.async_tasks.types import AsyncTaskContinuation

        next_kwargs = {**dict(kwargs or {}), continuation_kwargs_key: next_offset}
        continuation = AsyncTaskContinuation(
            dispatch=dispatch,
            args=args,
            kwargs=next_kwargs,
            countdown=countdown,
            apply_options=apply_options,
        )

    return BatchChunkResult(
        batch_result=batch_result,
        offset=clean_offset,
        next_offset=next_offset,
        total_items=total,
        has_more=has_more,
        continuation=continuation,
    )


def run_batch_chunk(
    assistant: Assistant | DecisionAssistant,
    items: Sequence[Any] | Mapping[str, Any],
    **kwargs: Any,
) -> BatchChunkResult:
    """Synchronous wrapper for ``arun_batch_chunk``."""
    kwargs.setdefault("_sync_decision_dispatch", True)
    return _run_coro_sync(arun_batch_chunk, assistant, items, **kwargs)


async def arun_batch_continuation(
    assistant: Assistant | DecisionAssistant,
    items: Sequence[Any] | Mapping[str, Any],
    **kwargs: Any,
) -> Any:
    """Run a chunk and return ``AsyncTaskContinuation`` if more remain, else ``BatchRunResult``."""
    chunk = await arun_batch_chunk(assistant, items, **kwargs)
    return chunk.as_task_result()


def run_batch_continuation(
    assistant: Assistant | DecisionAssistant,
    items: Sequence[Any] | Mapping[str, Any],
    **kwargs: Any,
) -> Any:
    """Synchronous wrapper for ``arun_batch_continuation``."""
    kwargs.setdefault("_sync_decision_dispatch", True)
    return _run_coro_sync(arun_batch_continuation, assistant, items, **kwargs)


BatchChunkContinuation = run_batch_continuation


# ---------------------------------------------------------------------------
# TieredBatchFunnel (Tier-1 DecisionAssistant -> Tier-2/3/4 Assistant)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TieredFunnelItemResult:
    """Per-item outcome through ``TieredBatchFunnel``."""

    item_id: str
    index: int
    tier: str
    accepted_at_tier1: bool
    escalated: bool
    ok: bool
    status: str
    output: Any = None
    tier1_result: DecisionResult | None = None
    tier2_result: BatchItemResult | None = None
    error: str = ""
    spend_denied: bool = False
    uncertain_transport: bool = False
    skipped_from_cache: bool = False
    cost_usd: Decimal | None = None


@dataclass(frozen=True)
class TieredFunnelResult:
    """Structured funnel summary with acceptance/escalation counts and cost savings."""

    items: tuple[TieredFunnelItemResult, ...]
    total_count: int
    accepted_count: int
    escalated_count: int
    succeeded_count: int
    failed_count: int
    tier1_batch: BatchRunResult | None = None
    tier2_batches: Mapping[str, BatchRunResult] = field(
        default_factory=lambda: MappingProxyType({})
    )
    tier1_cost_usd: Decimal | None = None
    tier2_cost_usd: Decimal | None = None
    total_cost_usd: Decimal | None = None
    tier1_calls: int = 0
    tier2_calls: int = 0
    tier1_packed_calls_saved: int = 0
    tier2_calls_avoided: int = 0
    calls_saved: int = 0
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def ok(self) -> bool:
        """True when all items succeeded."""
        return self.failed_count == 0

    @property
    def acceptance_rate(self) -> float:
        """Fraction of items auto-accepted at Tier 1."""
        return (self.accepted_count / self.total_count) if self.total_count else 0.0

    @property
    def escalation_rate(self) -> float:
        """Fraction of items escalated to Tier 2+."""
        return (self.escalated_count / self.total_count) if self.total_count else 0.0

    @property
    def tier2_batch(self) -> BatchRunResult | None:
        """Convenience accessor when a single escalation tier (``tier2``) was used."""
        if "tier2" in self.tier2_batches:
            return self.tier2_batches["tier2"]
        if len(self.tier2_batches) == 1:
            return next(iter(self.tier2_batches.values()))
        return None

    @property
    def by_id(self) -> dict[str, TieredFunnelItemResult]:
        """Mapping from ``item_id`` to ``TieredFunnelItemResult``."""
        return {item.item_id: item for item in self.items}

    def get(self, item_id: str, default: Any = None) -> TieredFunnelItemResult | Any:
        """Look up a funnel item result by ``item_id``."""
        for item in self.items:
            if item.item_id == item_id:
                return item
        return default


def _binary_confidence(answer: Any) -> tuple[float, bool]:
    from django_ergo.decisions.types import is_finite_float

    if answer.confidence is not None:
        return (
            (float(answer.confidence), True)
            if is_finite_float(answer.confidence)
            else (0.0, False)
        )
    if is_finite_float(answer.noul):
        p = float(answer.noul)
        return max(p, 1.0 - p), True
    return 0.0, False


def _score_confidence(answer: Any) -> tuple[float, bool]:
    from django_ergo.decisions.types import is_finite_float

    if answer.confidence is not None:
        return (
            (float(answer.confidence), True)
            if is_finite_float(answer.confidence)
            else (0.0, False)
        )
    if answer.probabilities and all(
        is_finite_float(v) for v in answer.probabilities.values()
    ):
        return max(float(v) for v in answer.probabilities.values()), True
    return (1.0, True) if is_finite_float(answer.score) else (0.0, False)


def _answer_confidence(answer: Any) -> tuple[float, bool]:
    from django_ergo.decisions.types import BinaryAnswer
    from django_ergo.decisions.types import ChoiceAnswer
    from django_ergo.decisions.types import ScoreAnswer
    from django_ergo.decisions.types import extract_choice_confidence

    if isinstance(answer, ChoiceAnswer):
        return extract_choice_confidence(answer)
    if isinstance(answer, BinaryAnswer):
        return _binary_confidence(answer)
    if isinstance(answer, ScoreAnswer):
        return _score_confidence(answer)
    return 0.0, False


def _default_accepts_tier1(
    result: DecisionResult,
    *,
    threshold: float,
    question_key: str | None,
) -> bool:
    if not result.ok:
        return False
    if question_key is not None:
        answer = result.answers.get(question_key)
        conf, valid = _answer_confidence(answer)
        return valid and conf >= threshold
    if not result.answers:
        return False
    for answer in result.answers.values():
        conf, valid = _answer_confidence(answer)
        if not valid or conf < threshold:
            return False
    return True


def _item_to_decision_blocks(item_label: str, raw_input: Any) -> list[Any]:
    from django_ergo.decisions.types import DecisionTextInput

    header = DecisionTextInput(f"[Item {item_label}]")
    if isinstance(raw_input, str):
        return [DecisionTextInput(f"[Item {item_label}]\n{raw_input}")]
    return [header, *list(raw_input)]


def _split_packed_chunk_results(
    chunk: Sequence[tuple[int, BatchItem]],
    key_map: list[tuple[int, BatchItem, dict[str, str]]],
    chunk_result: DecisionResult,
    *,
    result_cache: Any,
    cache_key_fn: Callable[[BatchItem], str] | None,
) -> list[BatchItemResult]:
    from django_ergo.decisions.types import DecisionErrorCode
    from django_ergo.decisions.types import DecisionResult

    n = len(chunk)
    per_item_cost = (
        (chunk_result.cost_usd / Decimal(n))
        if chunk_result.cost_usd is not None and n > 0
        else None
    )
    per_item_tokens = (
        (chunk_result.input_tokens // n)
        if chunk_result.input_tokens is not None and n > 0
        else 0
    )
    out: list[BatchItemResult] = []
    for idx, item, q_map in key_map:
        if chunk_result.ok:
            item_answers = {
                orig_key: chunk_result.answers[packed_key]
                for orig_key, packed_key in q_map.items()
                if packed_key in chunk_result.answers
            }
            item_ok = len(item_answers) == len(q_map)
            sub_res = DecisionResult(
                ok=item_ok,
                model=chunk_result.model,
                rubric_hash=chunk_result.rubric_hash,
                answers=item_answers,
                input_tokens=per_item_tokens,
                output_tokens=0,
                cost_usd=per_item_cost,
                replayed=chunk_result.replayed,
                error_code=(None if item_ok else DecisionErrorCode.MALFORMED_RESPONSE),
                error_message=""
                if item_ok
                else f"Missing packed answers for item {item.item_id}",
            )
        else:
            sub_res = DecisionResult(
                ok=False,
                model=chunk_result.model,
                rubric_hash=chunk_result.rubric_hash,
                input_tokens=per_item_tokens,
                output_tokens=0,
                cost_usd=per_item_cost,
                replayed=chunk_result.replayed,
                error_code=chunk_result.error_code,
                error_message=chunk_result.error_message,
                http_status=chunk_result.http_status,
            )
        item_res = _item_result_from_decision(item, idx, sub_res)
        if item_res.ok or item_res.uncertain_transport:
            result_cache.write(_cache_key(item, cache_key_fn), item, item_res)
        out.append(item_res)
    return out


class TieredBatchFunnel:
    """Two-stage cost-saving batch funnel:

    1. Run all N items through a cheap Tier-1 ``DecisionAssistant`` (using
       900-question packed chunks + replay cache by default).
    2. Auto-accept items meeting the confidence threshold / predicate.
    3. Escalate ONLY ambiguous or flagged items to a Tier-2/3/4 ``Assistant``
       via ``arun_batch`` / ``run_batch`` (preserving shared prefix caching).
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        tier1: DecisionAssistant,
        tier2: Assistant | None = None,
        escalation_assistants: Mapping[str, Assistant] | None = None,
        confidence_threshold: float = _DEFAULT_CONFIDENCE_THRESHOLD,
        question_key: str | None = None,
        decision_predicate: Callable[[DecisionResult, BatchItem], bool] | None = None,
        escalation_predicate: Callable[[DecisionResult, BatchItem], bool | str | None]
        | None = None,
        tier_selector: Callable[[BatchItem, DecisionResult | None], str] | None = None,
        escalation_prompt_builder: Callable[[BatchItem, DecisionResult | None], Any]
        | None = None,
        escalate_on_error: bool = True,
        pack_questions: bool = True,
        batch_size: int = _DEFAULT_DECISION_CHUNK_SIZE,
        max_concurrency: int = 5,
        shared_prefix: str = "",
        spend_hook: SpendHook | None = None,
        tier1_spend_hook: SpendHook | None = None,
        tier2_spend_hook: SpendHook | None = None,
        metadata: Mapping[str, Any] | None = None,
    ):
        from django_ergo.decisions.constants import MAX_QUESTIONS_PER_REQUEST
        from django_ergo.decisions.types import is_finite_float

        if (
            not is_finite_float(confidence_threshold)
            or not 0.0 <= confidence_threshold <= 1.0
        ):
            msg = "confidence_threshold must be between 0.0 and 1.0"
            raise ValueError(msg)
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or not 1 <= batch_size <= MAX_QUESTIONS_PER_REQUEST
        ):
            msg = f"batch_size must be an integer between 1 and {MAX_QUESTIONS_PER_REQUEST}"
            raise ValueError(msg)
        if decision_predicate is not None and escalation_predicate is not None:
            msg = "Pass decision_predicate or escalation_predicate, not both"
            raise ValueError(msg)

        assistants_map: dict[str, Assistant] = dict(escalation_assistants or {})
        if tier2 is not None and "tier2" not in assistants_map:
            assistants_map["tier2"] = tier2
        if not assistants_map:
            msg = "Provide tier2 or escalation_assistants"
            raise ValueError(msg)

        self.tier1 = tier1
        self.tier2 = tier2 or next(iter(assistants_map.values()))
        self.escalation_assistants: Mapping[str, Assistant] = MappingProxyType(
            assistants_map
        )
        self.default_escalation_tier = (
            "tier2" if "tier2" in assistants_map else next(iter(assistants_map))
        )
        self.confidence_threshold = float(confidence_threshold)
        self.question_key = question_key
        self.decision_predicate = decision_predicate
        self.escalation_predicate = escalation_predicate
        self.tier_selector = tier_selector
        self.escalation_prompt_builder = escalation_prompt_builder
        self.escalate_on_error = bool(escalate_on_error)
        self.pack_questions = bool(pack_questions)
        self.batch_size = batch_size
        self.max_concurrency = _validate_max_concurrency(max_concurrency)
        self.shared_prefix = shared_prefix
        self.tier1_spend_hook = (
            tier1_spend_hook if tier1_spend_hook is not None else spend_hook
        )
        self.tier2_spend_hook = (
            tier2_spend_hook if tier2_spend_hook is not None else spend_hook
        )
        self.metadata = MappingProxyType(dict(metadata or {}))

    def _selected_tier(self, item: BatchItem, res: DecisionResult | None) -> str:
        if self.tier_selector is not None:
            return self.tier_selector(item, res)
        return self.default_escalation_tier

    def _classify_escalation(
        self,
        item: BatchItem,
        tier1_item: BatchItemResult,
    ) -> tuple[bool, str]:
        """Return ``(should_escalate, target_tier_name)`` for one Tier-1 item."""
        if tier1_item.spend_denied or tier1_item.uncertain_transport:
            return False, "tier1"

        res: DecisionResult | None = tier1_item.result
        if res is None or not res.ok:
            return (
                (True, self._selected_tier(item, res))
                if self.escalate_on_error
                else (False, "tier1")
            )

        if self.escalation_predicate is not None:
            decision = self.escalation_predicate(res, item)
            if isinstance(decision, str):
                return True, decision
            return (
                (True, self._selected_tier(item, res)) if decision else (False, "tier1")
            )

        accepted = (
            bool(self.decision_predicate(res, item))
            if self.decision_predicate is not None
            else _default_accepts_tier1(
                res,
                threshold=self.confidence_threshold,
                question_key=self.question_key,
            )
        )
        return (False, "tier1") if accepted else (True, self._selected_tier(item, res))

    def _build_packed_chunk(
        self,
        chunk: Sequence[tuple[int, BatchItem]],
    ) -> tuple[
        list[Any],
        dict[str, DecisionQuestion],
        list[tuple[int, BatchItem, dict[str, str]]],
    ]:
        blocks: list[Any] = []
        packed_questions: dict[str, DecisionQuestion] = {}
        key_map: list[tuple[int, BatchItem, dict[str, str]]] = []
        for idx, item in chunk:
            label = f"i{idx}"
            blocks.extend(_item_to_decision_blocks(label, item.input))
            q_map: dict[str, str] = {}
            for q_key, question in self.tier1.spec.questions.items():
                packed_key = f"{label}__{q_key}"
                q_map[q_key] = packed_key
                packed_questions[packed_key] = replace(
                    question,
                    instructions=(
                        f"Evaluate ONLY [Item {label}]. Ignore all other items.\n"
                        f"{question.instructions}"
                    ),
                )
            key_map.append((idx, item, q_map))
        return blocks, packed_questions, key_map

    async def _run_tier1_packed(  # noqa: PLR0913
        self,
        normalized: list[BatchItem],
        *,
        user: Any,
        tier1_client: Any,
        tier1_cache: Any,
        cache_key_fn: Callable[[BatchItem], str] | None,
        metadata: Mapping[str, Any],
        sync_decision_dispatch: bool,
    ) -> tuple[BatchRunResult, int]:
        from django_ergo.decisions.assistant import arun_decision_call

        q_count = len(self.tier1.spec.questions)
        chunk_limit = min(self.batch_size, self.tier1.spec.max_questions_per_batch)
        active_client = (
            self.tier1.decision_client if tier1_client is None else tier1_client
        )
        tier1_cache = _RequestCache(
            tier1_cache,
            normalized,
            self.tier1,
            (metadata, user, self.shared_prefix, "packed", chunk_limit),
            metadata.get("batch_cache_namespace"),
            is_decision=True,
            decision_client=active_client,
        )
        results_by_index: dict[int, BatchItemResult] = {}
        pending: list[tuple[int, BatchItem]] = []
        for idx, item in enumerate(normalized):
            cached = _cached_item_result(
                tier1_cache.read(_cache_key(item, cache_key_fn), item), item, idx
            )
            if cached is not None:
                results_by_index[idx] = cached
            else:
                pending.append((idx, item))

        # If a single item has more questions than chunk_limit, run unpacked.
        if q_count > chunk_limit:
            unpacked = await arun_batch(
                self.tier1,
                [item for _, item in pending],
                max_concurrency=self.max_concurrency,
                user=user,
                client=active_client,
                spend_hook=self.tier1_spend_hook,
                metadata=metadata,
                result_cache=tier1_cache.cache,
                cache_key_fn=cache_key_fn,
                _sync_decision_dispatch=sync_decision_dispatch,
            )
            for (orig_idx, _), item_res in zip(pending, unpacked.items, strict=True):
                results_by_index[orig_idx] = replace(item_res, index=orig_idx)
            return summarize_batch_results(
                list(results_by_index.values()), metadata=metadata
            ), len(pending)

        items_per_chunk = max(1, chunk_limit // q_count)
        tier1_calls = 0
        for start in range(0, len(pending), items_per_chunk):
            chunk = pending[start : start + items_per_chunk]
            blocks, packed_questions, key_map = self._build_packed_chunk(chunk)
            chunk_spec = self.tier1.build_spec(
                questions=packed_questions,
                max_questions_per_batch=chunk_limit,
                spend_hook=self.tier1_spend_hook,
            )
            tier1_calls += 1
            try:
                chunk_res = await arun_decision_call(
                    chunk_spec,
                    blocks,
                    user=user,
                    client=active_client,
                    metadata=metadata,
                    _sync_dispatch=sync_decision_dispatch,
                )
                split_items = _split_packed_chunk_results(
                    chunk,
                    key_map,
                    chunk_res,
                    result_cache=tier1_cache,
                    cache_key_fn=cache_key_fn,
                )
            except Exception as exc:  # noqa: BLE001 - isolate chunk errors
                split_items = []
                for idx, item, _ in key_map:
                    err_res = _item_result_from_exception(item, idx, exc)
                    if err_res.uncertain_transport:
                        tier1_cache.write(_cache_key(item, cache_key_fn), item, err_res)
                    split_items.append(err_res)

            for item_res in split_items:
                results_by_index[item_res.index] = item_res

        return summarize_batch_results(
            list(results_by_index.values()), metadata=metadata
        ), tier1_calls

    async def _run_tier1_stage(  # noqa: PLR0913
        self,
        normalized: list[BatchItem],
        *,
        user: Any,
        tier1_client: Any,
        tier1_cache: Any,
        cache_key_fn: Callable[[BatchItem], str] | None,
        metadata: Mapping[str, Any],
        sync_decision_dispatch: bool,
    ) -> tuple[BatchRunResult, int]:
        active_client = (
            self.tier1.decision_client if tier1_client is None else tier1_client
        )
        if self.pack_questions:
            return await self._run_tier1_packed(
                normalized,
                user=user,
                tier1_client=active_client,
                tier1_cache=tier1_cache,
                cache_key_fn=cache_key_fn,
                metadata=metadata,
                sync_decision_dispatch=sync_decision_dispatch,
            )
        tier1_batch = await arun_batch(
            self.tier1,
            normalized,
            max_concurrency=self.max_concurrency,
            user=user,
            client=active_client,
            spend_hook=self.tier1_spend_hook,
            metadata=metadata,
            result_cache=tier1_cache,
            cache_key_fn=cache_key_fn,
            _sync_decision_dispatch=sync_decision_dispatch,
        )
        tier1_calls = sum(1 for r in tier1_batch.items if not r.skipped_from_cache)
        return tier1_batch, tier1_calls

    async def _run_escalation_tier(  # noqa: PLR0913
        self,
        tier_name: str,
        pairs: list[tuple[BatchItem, BatchItemResult]],
        *,
        user: Any,
        tier2_engine: Any,
        tier2_cache: Any,
        cache_key_fn: Callable[[BatchItem], str] | None,
        metadata: Mapping[str, Any],
        tier2_kwargs: dict[str, Any],
    ) -> tuple[BatchRunResult, list[TieredFunnelItemResult], int]:
        target_assistant = self.escalation_assistants[tier_name]
        esc_items = [
            BatchItem(
                item_id=item.item_id,
                input=(
                    self.escalation_prompt_builder(item, t1_res.result)
                    if self.escalation_prompt_builder is not None
                    else item.input
                ),
                metadata=item.metadata,
            )
            for item, t1_res in pairs
        ]
        extra = dict(tier2_kwargs)
        if tier2_engine is not None and "engine" not in extra:
            extra["engine"] = tier2_engine
        if self.tier2_spend_hook is not None and "spend_hook" not in extra:
            extra["spend_hook"] = self.tier2_spend_hook

        t2_batch = await arun_batch(
            target_assistant,
            esc_items,
            max_concurrency=self.max_concurrency,
            shared_prefix=self.shared_prefix,
            user=user,
            metadata=metadata,
            result_cache=tier2_cache,
            cache_key_fn=cache_key_fn,
            **extra,
        )
        calls = sum(1 for r in t2_batch.items if not r.skipped_from_cache)
        mapped: list[TieredFunnelItemResult] = []
        for (_, t1_res), t2_res in zip(pairs, t2_batch.items, strict=True):
            t1_cost = t1_res.cost_usd
            t2_cost = t2_res.cost_usd
            if t1_cost is not None and t2_cost is not None:
                item_cost: Decimal | None = t1_cost + t2_cost
            else:
                item_cost = t2_cost if t2_cost is not None else t1_cost
            mapped.append(
                TieredFunnelItemResult(
                    item_id=t1_res.item_id,
                    index=t1_res.index,
                    tier=tier_name,
                    accepted_at_tier1=False,
                    escalated=True,
                    ok=t2_res.ok,
                    status=t2_res.status,
                    output=t2_res.parsed if t2_res.ok else None,
                    tier1_result=t1_res.result,
                    tier2_result=t2_res,
                    error=t2_res.error,
                    spend_denied=t2_res.spend_denied,
                    uncertain_transport=t2_res.uncertain_transport,
                    skipped_from_cache=t2_res.skipped_from_cache,
                    cost_usd=item_cost,
                )
            )
        return t2_batch, mapped, calls

    async def arun(  # noqa: PLR0913
        self,
        items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
        *,
        user: Any = None,
        tier1_client: Any = None,
        tier2_engine: Any = None,
        tier1_cache: Any = None,
        tier2_cache: Any = None,
        cache_key_fn: Callable[[BatchItem], str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        cache_namespace: str | None = None,
        _sync_decision_dispatch: bool = False,
        **tier2_kwargs: Any,
    ) -> TieredFunnelResult:
        """Asynchronously execute the 2-stage funnel across ``items``."""
        normalized = normalize_batch_items(items)
        merged_meta = {**dict(self.metadata), **dict(metadata or {})}
        merged_meta["batch_cache_namespace"] = cache_namespace or uuid.uuid4().hex
        if not normalized:
            return TieredFunnelResult(
                items=(),
                total_count=0,
                accepted_count=0,
                escalated_count=0,
                succeeded_count=0,
                failed_count=0,
                metadata=MappingProxyType(merged_meta),
            )

        tier1_batch, tier1_calls = await self._run_tier1_stage(
            normalized,
            user=user,
            tier1_client=tier1_client,
            tier1_cache=tier1_cache,
            cache_key_fn=cache_key_fn,
            metadata=merged_meta,
            sync_decision_dispatch=_sync_decision_dispatch,
        )

        escalations_by_tier: dict[str, list[tuple[BatchItem, BatchItemResult]]] = {}
        results_by_index: dict[int, TieredFunnelItemResult] = {}

        for item, t1_res in zip(normalized, tier1_batch.items, strict=True):
            should_escalate, target_tier = self._classify_escalation(item, t1_res)
            if should_escalate:
                if target_tier not in self.escalation_assistants:
                    msg = f"Unknown escalation tier {target_tier!r}"
                    raise ValueError(msg)
                escalations_by_tier.setdefault(target_tier, []).append((item, t1_res))
            else:
                results_by_index[t1_res.index] = TieredFunnelItemResult(
                    item_id=item.item_id,
                    index=t1_res.index,
                    tier="tier1",
                    accepted_at_tier1=t1_res.ok,
                    escalated=False,
                    ok=t1_res.ok,
                    status=t1_res.status,
                    output=t1_res.parsed if t1_res.ok else None,
                    tier1_result=t1_res.result,
                    error=t1_res.error,
                    spend_denied=t1_res.spend_denied,
                    uncertain_transport=t1_res.uncertain_transport,
                    skipped_from_cache=t1_res.skipped_from_cache,
                    cost_usd=t1_res.cost_usd,
                )

        tier2_batches: dict[str, BatchRunResult] = {}
        tier2_calls = 0
        for tier_name, pairs in escalations_by_tier.items():
            t2_batch, mapped, calls = await self._run_escalation_tier(
                tier_name,
                pairs,
                user=user,
                tier2_engine=tier2_engine,
                tier2_cache=tier2_cache,
                cache_key_fn=cache_key_fn,
                metadata=merged_meta,
                tier2_kwargs=tier2_kwargs,
            )
            tier2_batches[tier_name] = t2_batch
            tier2_calls += calls
            for entry in mapped:
                results_by_index[entry.index] = entry

        ordered_items = tuple(results_by_index[idx] for idx in sorted(results_by_index))
        accepted_count = sum(1 for r in ordered_items if r.accepted_at_tier1)
        escalated_count = sum(1 for r in ordered_items if r.escalated)
        tier1_cost = tier1_batch.cost_usd
        tier2_costs = [
            b.cost_usd for b in tier2_batches.values() if b.cost_usd is not None
        ]
        tier2_cost = sum(tier2_costs, Decimal(0)) if tier2_costs else None
        if tier1_cost is not None and tier2_cost is not None:
            total_cost: Decimal | None = tier1_cost + tier2_cost
        else:
            total_cost = tier2_cost if tier2_cost is not None else tier1_cost

        uncached_tier1 = sum(1 for r in tier1_batch.items if not r.skipped_from_cache)
        packed_saved = max(0, uncached_tier1 - tier1_calls)

        return TieredFunnelResult(
            items=ordered_items,
            total_count=len(ordered_items),
            accepted_count=accepted_count,
            escalated_count=escalated_count,
            succeeded_count=sum(1 for r in ordered_items if r.ok),
            failed_count=sum(1 for r in ordered_items if not r.ok),
            tier1_batch=tier1_batch,
            tier2_batches=MappingProxyType(tier2_batches),
            tier1_cost_usd=tier1_cost,
            tier2_cost_usd=tier2_cost,
            total_cost_usd=total_cost,
            tier1_calls=tier1_calls,
            tier2_calls=tier2_calls,
            tier1_packed_calls_saved=packed_saved,
            tier2_calls_avoided=accepted_count,
            calls_saved=packed_saved + accepted_count,
            metadata=MappingProxyType(merged_meta),
        )

    def run(
        self,
        items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
        **kwargs: Any,
    ) -> TieredFunnelResult:
        """Synchronously execute the 2-stage funnel across ``items``."""
        return _run_coro_sync(
            self.arun,
            items,
            _sync_decision_dispatch=True,
            **kwargs,
        )
