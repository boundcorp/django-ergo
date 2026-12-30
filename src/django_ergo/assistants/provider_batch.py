"""50%-off asynchronous Provider Batch API client, adapters, and Celery poller.

Provides:
- ``BatchState``, ``BatchSubmission``, ``BatchStatus``, ``ProviderBatchError``,
  ``ProviderBatchAuthError``
- ``ProviderBatchClient`` protocol + ``ProviderBatchRouter`` + ``get_provider_batch_client``
- ``OpenAIBatchAdapter`` (``/v1/files`` JSONL upload + ``/v1/batches``)
- ``AnthropicBatchAdapter`` (``/v1/messages/batches``)
- ``GeminiBatchAdapter`` (``v1beta/models/<model>:batchGenerateContent``)
- ``FakeBatchClient`` (deterministic 100% offline test double)
- ``poll_provider_batch_step`` / ``apoll_provider_batch_step`` returning
  ``AsyncTaskContinuation(countdown=60)`` while pending/in_progress
- ``record_provider_batch_cost`` passive ``django_ergo.costs`` observation helper

Strict invariants:
- Fail-closed API-key env isolation (``OPENAI_API_KEY_ENV``,
  ``ANTHROPIC_API_KEY_ENV``, ``GEMINI_API_KEY_ENV`` or per-adapter ``api_key_env``)
- ``zero_cash_mode()`` refusal BEFORE any HTTP call
- ``SpendHook`` pre-submit reservation & ``UncertainTransportError`` protection
  (zero automatic retries on submit transport failures)
- Injectable ``httpx.Client`` / ``httpx.BaseTransport`` for 100% offline testing
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol
from typing import runtime_checkable
from urllib.parse import quote
from urllib.parse import unquote
from urllib.parse import urlsplit

try:
    import httpx
except ImportError:  # pragma: no cover - optional HTTP transport for minimal core
    httpx = None  # type: ignore[assignment]

from django_ergo.assistants.assistant import _run_coro_sync
from django_ergo.assistants.assistant import resolve_engine_spec
from django_ergo.assistants.batch import BatchItem
from django_ergo.assistants.batch import BatchItemResult
from django_ergo.assistants.batch import BatchRunResult
from django_ergo.assistants.batch import normalize_batch_items
from django_ergo.assistants.batch import summarize_batch_results
from django_ergo.assistants.spend import SpendContext
from django_ergo.assistants.spend import SpendDeniedError
from django_ergo.assistants.spend import SpendHook
from django_ergo.assistants.spend import SpendRecord
from django_ergo.assistants.spend import apply_before_call_result
from django_ergo.assistants.spend import invoke_async_hook
from django_ergo.assistants.spend import invoke_sync_hook
from django_ergo.conversation.inference_policy import assert_public_endpoint
from django_ergo.conversation.inference_policy import effective_anthropic_base_url
from django_ergo.conversation.inference_policy import effective_openai_base_url
from django_ergo.conversation.spend_guard import is_zero_cash_mode
from django_ergo.conversation.structured_types import UncertainTransportError

if TYPE_CHECKING:
    from django_ergo.assistants.assistant import Assistant

logger = logging.getLogger(__name__)

DEFAULT_BATCH_DISCOUNT = Decimal("0.5")
DEFAULT_POLL_COUNTDOWN_SECONDS = 60.0
_DEFAULT_HTTP_TIMEOUT = 60.0
_DEFAULT_ANTHROPIC_MAX_TOKENS = 4096
_ANTHROPIC_API_VERSION = "2023-06-01"
_OPENAI_DEFAULT_BASE_URL = "https://api.openai.com"
_ANTHROPIC_DEFAULT_BASE_URL = "https://api.anthropic.com"
_GEMINI_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com"
_GEMINI_API_VERSION = "v1beta"
_HTTP_REDIRECT_MIN = 300
_HTTP_ERROR_MIN = 400
_HTTP_UNAUTHORIZED = 401
_HTTP_FORBIDDEN = 403
_UNCERTAIN_HTTP_STATUSES = frozenset(range(500, 600))
_SAFE_CODE_RE = re.compile(r"[^A-Za-z0-9_.:-]+")
_SAFE_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_SAFE_GEMINI_FILE_RE = re.compile(r"^files/[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_MAX_BATCH_COUNT = 10**12
_NONNEGATIVE_INT_RE = re.compile(r"^[0-9]{1,15}$")

_SyncBaseTransport = httpx.BaseTransport if httpx is not None else object
_AsyncBaseTransport = httpx.AsyncBaseTransport if httpx is not None else object


class ProviderBatchError(RuntimeError):
    """Definite non-uncertain error from a provider Batch API."""

    def __init__(
        self,
        message: str,
        *,
        provider: str = "",
        status_code: int | None = None,
    ):
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code


class ProviderBatchAuthError(ProviderBatchError):
    """Missing, isolated, or rejected provider API credentials."""


class BatchState(StrEnum):
    """Normalized provider batch job lifecycle states."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in {
            BatchState.COMPLETED,
            BatchState.FAILED,
            BatchState.EXPIRED,
            BatchState.CANCELLED,
        }


@dataclass(frozen=True)
class BatchSubmission:
    """Receipt returned when a batch job is submitted to a provider."""

    batch_id: str
    provider: str
    model: str = ""
    item_count: int = 0
    item_ids: tuple[str, ...] = ()
    input_file_id: str = ""
    raw_status: str = ""
    reservation: Any = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class BatchStatus:
    """Normalized status snapshot from ``poll_batch``."""

    batch_id: str
    provider: str
    status: BatchState
    raw_status: str = ""
    total_count: int = 0
    completed_count: int = 0
    failed_count: int = 0
    pending_count: int = 0
    output_file_id: str = ""
    error_file_id: str = ""
    results_url: str = ""
    raw: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def is_terminal(self) -> bool:
        return self.status.is_terminal

    @property
    def is_completed(self) -> bool:
        return self.status == BatchState.COMPLETED


@runtime_checkable
class ProviderBatchClient(Protocol):
    """Unified contract implemented by all provider batch adapters and ``FakeBatchClient``."""

    provider: str

    def submit_batch(
        self,
        assistant: Assistant,
        items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
        **kwargs: Any,
    ) -> BatchSubmission: ...

    def poll_batch(self, batch_id: str, **kwargs: Any) -> BatchStatus: ...

    def collect_results(
        self,
        batch_id: str,
        assistant: Assistant,
        **kwargs: Any,
    ) -> BatchRunResult: ...


class _NonClosingTransport(_SyncBaseTransport):
    def __init__(self, inner: Any):
        self._inner = inner

    def handle_request(self, request: Any) -> Any:
        return self._inner.handle_request(request)

    def close(self) -> None:
        return None


class _NonClosingAsyncTransport(_AsyncBaseTransport):
    def __init__(self, inner: Any):
        self._inner = inner

    async def handle_async_request(self, request: Any) -> Any:
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        return None


def _require_httpx() -> None:
    if httpx is None:
        msg = (
            "HTTP provider batch adapters require optional dependency 'httpx'; "
            "install 'django-ergo[decisions]', 'django-ergo[openai]', or 'django-ergo[google]'."
        )
        raise ImportError(msg)


def _host_setting_str(name: str) -> str:
    with contextlib.suppress(Exception):
        from django.conf import settings as django_settings

        if django_settings.configured:
            from django_ergo.settings import api_settings

            return str(getattr(api_settings, name, "") or "").strip()
    return ""


def _resolve_openai_key(
    *, explicit_key: str | None = None, api_key_env: str = ""
) -> str:
    if explicit_key is not None and str(explicit_key).strip():
        return str(explicit_key).strip()
    selector = (api_key_env or "").strip() or _host_setting_str("OPENAI_API_KEY_ENV")
    if selector:
        from django_ergo.openai_env import register_openai_alias

        register_openai_alias(selector)
        val = os.environ.get(selector, "").strip()
        if not val:
            msg = (
                f"OpenAI API key is required: environment variable {selector} "
                "is not set"
            )
            raise ProviderBatchAuthError(msg, provider="openai")
        return val
    val = os.environ.get("OPENAI_API_KEY", "").strip()
    if not val:
        msg = (
            "OpenAI API key is required: environment variable OPENAI_API_KEY is not set"
        )
        raise ProviderBatchAuthError(msg, provider="openai")
    return val


def _resolve_anthropic_key(
    *, explicit_key: str | None = None, api_key_env: str = ""
) -> str:
    if explicit_key is not None and str(explicit_key).strip():
        return str(explicit_key).strip()
    selector = (api_key_env or "").strip() or _host_setting_str("ANTHROPIC_API_KEY_ENV")
    if selector:
        val = os.environ.get(selector, "").strip()
        if not val:
            msg = f"No Anthropic API key: set {selector} in the environment"
            raise ProviderBatchAuthError(msg, provider="claude")
        return val
    val = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not val:
        msg = "No Anthropic API key: set ANTHROPIC_API_KEY in the environment"
        raise ProviderBatchAuthError(msg, provider="claude")
    return val


def _resolve_gemini_key(
    *, explicit_key: str | None = None, api_key_env: str = ""
) -> str:
    if explicit_key is not None and str(explicit_key).strip():
        return str(explicit_key).strip()
    selector = (api_key_env or "").strip() or _host_setting_str("GEMINI_API_KEY_ENV")
    if selector:
        val = os.environ.get(selector, "").strip()
        if not val:
            msg = f"No Gemini API key: set {selector} in the environment"
            raise ProviderBatchAuthError(msg, provider="google")
        return val
    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        if val := os.environ.get(env_name, "").strip():
            return val
    msg = "No Gemini API key: set GEMINI_API_KEY or GOOGLE_API_KEY"
    raise ProviderBatchAuthError(msg, provider="google")


def _assistant_model_and_provider(
    assistant: Any,
    *,
    model: str | None = None,
    default_provider: str = "",
) -> tuple[str, str]:
    override_model = (model or "").strip()
    if override_model:
        spec = resolve_engine_spec(model=override_model)
        if spec is not None:
            return spec.engine_type, str(spec.config.get("model") or override_model)
        return default_provider, override_model

    if getattr(assistant, "engine", None) is not None:
        eng = assistant.engine
        eng_type = str(getattr(eng, "engine_type", "") or default_provider)
        eng_model = str(getattr(eng, "model", "") or "")
        if eng_model:
            return eng_type, eng_model

    spec = resolve_engine_spec(
        model=getattr(assistant, "model", None),
        tier=getattr(assistant, "tier", None),
        engine_spec=getattr(assistant, "engine_spec", None),
    )
    if spec is not None:
        return spec.engine_type, str(spec.config.get("model") or "")
    return default_provider, ""


def _assistant_message_text(item: BatchItem) -> str:
    payload = item.input
    if isinstance(payload, str):
        return payload
    if isinstance(payload, Sequence) and not isinstance(payload, bytes | bytearray):
        parts = [p for p in payload if isinstance(p, str)]
        if parts:
            return "\n".join(parts)
    return str(payload)


def _assistant_schema(assistant: Any) -> dict[str, Any] | None:
    output = getattr(assistant, "output", None)
    if output is not None:
        return output.model_json_schema()
    return None


def _parse_structured_output(
    assistant: Any,
    raw_payload: Any,
    raw_text: str = "",
) -> Any:
    output_model = getattr(assistant, "output", None)
    output_parser = getattr(assistant, "output_parser", None)
    text_output = getattr(assistant, "text_output", None)
    output_check = getattr(assistant, "output_check", None)

    if output_model is not None:
        candidate = raw_payload
        if candidate is None:
            if text_output is not None and raw_text:
                candidate = text_output(raw_text)
            elif raw_text.strip():
                candidate = json.loads(raw_text)
        elif isinstance(candidate, str):
            candidate = json.loads(candidate)
        if candidate is None:
            msg = "Model response contained no structured output payload"
            raise ValueError(msg)
        parsed = output_model.model_validate(candidate)
        if output_check is not None:
            output_check(parsed)
        return parsed

    if output_parser is not None:
        source = raw_text if raw_text else json.dumps(raw_payload)
        return output_parser(source)

    return raw_payload if raw_payload is not None else raw_text


def _price_batch_item(  # noqa: PLR0913
    model: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_creation_input_tokens: int,
    cache_read_input_tokens: int,
    discount: Decimal = DEFAULT_BATCH_DISCOUNT,
) -> Decimal | None:
    from django_ergo.pricing import price_for

    price = price_for(model)
    if price is None:
        return None
    parts = price.parts(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_input_tokens=cache_creation_input_tokens,
        cache_read_input_tokens=cache_read_input_tokens,
    )
    standard_total = Decimal(str(round(sum(parts.values()), 8)))
    return (standard_total * discount).quantize(Decimal("0.00000001"))


def _safe_cost_code(value: str, fallback: str) -> str:
    cleaned = _SAFE_CODE_RE.sub(":", (value or "").strip()).strip(":.-_")
    if not cleaned:
        return fallback
    if not cleaned[0].isalnum():
        cleaned = f"b{cleaned}"
    return cleaned[:128]


def record_provider_batch_cost(  # noqa: PLR0913
    batch_result: BatchRunResult,
    *,
    batch_id: str,
    provider: str,
    model: str = "",
    actor: Any = None,
    owner: Any = None,
    system: bool = False,
    reserved_usd: Decimal | None = None,
    operation_key: str = "",
    bot_name: str = "",
    project_ref: str = "",
    job_ref: str = "",
) -> list[Any]:
    """Lazily record a completed batch run into ``django_ergo.costs`` if installed.

    Returns ``[(CostObservation, created)]``, or ``[]`` when ``django_ergo``
    is not installed/configured for database cost tracking.
    """
    from django.conf import settings as django_settings

    if not django_settings.configured:
        return []
    from django.apps import apps

    if not apps.is_installed("django_ergo"):
        return []

    from django_ergo.costs.adapters import record_standalone_cost

    safe_batch_id = _safe_cost_code(batch_id, "batch")
    op_key = _safe_cost_code(
        operation_key or f"provider-batch:{provider}:{safe_batch_id}",
        f"provider-batch:{provider}",
    )
    use_system = system or (actor is None and owner is None)
    cost_status = "priced" if batch_result.cost_usd is not None else "unknown"
    return record_standalone_cost(
        operation_key=op_key,
        provider=_safe_cost_code(provider, "unknown"),
        model=model,
        actor=actor,
        owner=owner,
        system=use_system,
        bot_name=bot_name,
        project_ref=project_ref,
        job_ref=job_ref,
        reserved_usd=reserved_usd,
        cost_usd=batch_result.cost_usd,
        cost_status=cost_status,
        input_tokens=batch_result.input_tokens,
        input_semantics="uncached",
        cache_write_tokens=batch_result.cache_creation_input_tokens,
        cache_read_tokens=batch_result.cache_read_input_tokens,
        output_tokens=batch_result.output_tokens,
        reasoning_tokens=batch_result.reasoning_tokens,
        source="provider-batch-v1",
        source_event_prefix=op_key,
        provenance={"evidence_ref": safe_batch_id},
    )


def _check_zero_cash_before_submit(provider: str) -> None:
    if is_zero_cash_mode():
        msg = f"Zero-cash mode is active; paid {provider} batch submission is disabled"
        raise SpendDeniedError(msg, code="zero_cash_mode")


def _classify_http_failure(
    response: Any,
    *,
    provider: str,
    model: str,
) -> Exception:
    status_code = getattr(response, "status_code", None)
    if status_code in _UNCERTAIN_HTTP_STATUSES:
        msg = f"{provider} batch HTTP {status_code} with uncertain execution"
        return UncertainTransportError(
            msg,
            provider=provider,
            model=model,
            status_code=status_code,
        )
    if status_code in {_HTTP_UNAUTHORIZED, _HTTP_FORBIDDEN}:
        msg = f"{provider} batch authentication failed ({status_code})"
        return ProviderBatchAuthError(msg, provider=provider, status_code=status_code)
    msg = f"{provider} batch API failed ({status_code})"
    return ProviderBatchError(msg, provider=provider, status_code=status_code)


def _parse_jsonl(raw_text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError):
            parsed = None
        if not isinstance(parsed, dict):
            msg = "Provider output contains malformed JSONL or a non-object row"
            raise ProviderBatchError(msg)
        rows.append(parsed)
    return rows


def _uploaded_file_id(response: Any) -> str:
    identifier = None
    with contextlib.suppress(ValueError, TypeError, AttributeError):
        identifier = response.json().get("id")
    if not isinstance(identifier, str) or not identifier.strip():
        msg = "Provider returned an invalid upload receipt"
        raise ProviderBatchError(msg)
    return identifier


def _validate_provider_id(value: str, *, label: str, provider: str) -> str:
    if not isinstance(value, str) or not _SAFE_RESOURCE_ID_RE.fullmatch(value):
        msg = f"Invalid provider {label}"
        raise ProviderBatchError(msg, provider=provider)
    return value


def _optional_mapping(
    container: Mapping[str, Any],
    key: str,
    *,
    provider: str,
    what: str = "status response",
) -> Mapping[str, Any]:
    value = container.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        msg = f"{provider} batch {what} returned invalid nested object"
        raise ProviderBatchError(msg, provider=provider) from None
    return value


def _optional_str(
    value: Any,
    *,
    provider: str,
    what: str = "status response",
) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        msg = f"{provider} batch {what} returned invalid string field"
        raise ProviderBatchError(msg, provider=provider) from None
    return value


def _parse_nonnegative_count(
    value: Any,
    *,
    provider: str,
    default: int = 0,
    what: str = "status response",
) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        msg = f"{provider} batch {what} returned invalid count"
        raise ProviderBatchError(msg, provider=provider) from None
    if isinstance(value, int):
        if 0 <= value <= _MAX_BATCH_COUNT:
            return value
        msg = f"{provider} batch {what} returned invalid count"
        raise ProviderBatchError(msg, provider=provider) from None
    if isinstance(value, str):
        if _NONNEGATIVE_INT_RE.fullmatch(value):
            parsed = int(value)
            if parsed <= _MAX_BATCH_COUNT:
                return parsed
        msg = f"{provider} batch {what} returned invalid count"
        raise ProviderBatchError(msg, provider=provider) from None
    msg = f"{provider} batch {what} returned invalid count"
    raise ProviderBatchError(msg, provider=provider) from None


def _validate_gemini_usage(metadata: Any, *, provider: str) -> None:
    if metadata is None:
        return
    if not isinstance(metadata, Mapping):
        msg = "Invalid output response usageMetadata"
        raise ProviderBatchError(msg, provider=provider)
    for count_field in (
        "promptTokenCount",
        "candidatesTokenCount",
        "cachedContentTokenCount",
        "thoughtsTokenCount",
        "totalTokenCount",
    ):
        if metadata.get(count_field) is not None:
            _parse_nonnegative_count(
                metadata[count_field], provider=provider, what="output response"
            )


class _InMemorySettlementStore:
    """Thread-safe in-memory at-most-once settlement store for ``FakeBatchClient``."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._states: dict[str, str] = {}

    def claim(self, key: str) -> bool:
        with self._cond:
            if key not in self._states:
                self._states[key] = "pending"
                return True
            deadline = time.monotonic() + 5.0
            while True:
                state = self._states.get(key)
                if state == "settled":
                    return False
                if state is None or state == "uncertain":
                    msg = "Prior batch settlement requires reconciliation"
                    raise UncertainTransportError(msg)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    msg = "Prior batch settlement requires reconciliation"
                    raise UncertainTransportError(msg)
                self._cond.wait(timeout=min(remaining, 0.05))

    def mark(self, key: str, state: str) -> None:
        with self._cond:
            if self._states.get(key) == "pending":
                self._states[key] = state
                self._cond.notify_all()


class SQLiteSettlementStore:
    """Durable atomic at-most-once claims, shared by threads and worker processes.

    Pass a shared durable store implementing atomic ``claim(key) -> bool`` and durable
    ``mark(key, state)`` for workers
    on multiple hosts. The default SQLite file is rooted in Django's BASE_DIR;
    ERGO_PROVIDER_BATCH_SETTLEMENT_PATH selects a persistent shared volume.
    A claim is committed BEFORE invoking the external spend hook. A crash or
    hook failure leaves a permanent hold for operator reconciliation, since an
    external side effect cannot safely be retried without its own idempotency.
    Never delete claims while provider jobs can still be redelivered.
    """

    def __init__(self, path: Any = None):
        if path is None:
            from django.conf import settings as django_settings

            if django_settings.configured:
                path = getattr(
                    django_settings,
                    "ERGO_PROVIDER_BATCH_SETTLEMENT_PATH",
                    None,
                )
            if path is None:
                env_path = os.environ.get(
                    "ERGO_PROVIDER_BATCH_SETTLEMENT_PATH", ""
                ).strip()
                if env_path:
                    path = env_path
            if path is None and django_settings.configured:
                base_dir = getattr(django_settings, "BASE_DIR", None)
                if base_dir is not None:
                    path = Path(base_dir) / ".ergo-batch-settlements.sqlite3"
            if path is None:
                msg = "Configure a durable provider batch settlement store or path"
                raise ProviderBatchError(msg)
        self.path = str(path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            deadline = time.monotonic() + 2.0
            while True:
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError as exc:
                    if (
                        not any(word in str(exc).lower() for word in ("locked", "busy"))
                        or time.monotonic() >= deadline
                    ):
                        raise
                    time.sleep(0.05)
        except Exception:
            conn.close()
            raise
        return conn

    def claim(self, key: str) -> bool:
        with contextlib.closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS settlements (identity TEXT PRIMARY KEY, state TEXT NOT NULL)"
                )
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO settlements (identity, state) VALUES (?, 'pending')",
                    (key,),
                )
                claimed = cursor.rowcount == 1
            if claimed:
                return True
            # Wait outside the write transaction, so the owner can finish its hook.
            deadline = time.monotonic() + 5.0
            while True:
                with contextlib.closing(
                    conn.execute(
                        "SELECT state FROM settlements WHERE identity = ?", (key,)
                    )
                ) as cur:
                    row = cur.fetchone()
                state = row[0] if row is not None else None
                if state == "settled":
                    return False
                if (
                    state is None
                    or state == "uncertain"
                    or time.monotonic() >= deadline
                ):
                    msg = "Prior batch settlement requires reconciliation"
                    raise UncertainTransportError(msg)
                time.sleep(0.01)

    def mark(self, key: str, state: str) -> None:
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE settlements SET state = ? WHERE identity = ? AND state = 'pending'",
                (state, key),
            )


def _expected_items(items: Any, submission: BatchSubmission | None) -> list[BatchItem]:
    normalized = normalize_batch_items(items) if items is not None else None
    if submission is not None:
        expected = list(submission.item_ids)
        if (
            any(
                not isinstance(item_id, str)
                or not item_id.strip()
                or item_id != item_id.strip()
                for item_id in expected
            )
            or len(set(expected)) != len(expected)
            or len(expected) != submission.item_count
        ):
            msg = "Invalid authoritative submission item IDs"
            raise ProviderBatchError(msg)
        if normalized is not None and [item.item_id for item in normalized] != expected:
            msg = "Items disagree with authoritative submission item IDs"
            raise ProviderBatchError(msg)
        return (
            normalized
            if normalized is not None
            else [BatchItem(item_id, None) for item_id in expected]
        )
    if normalized is None:
        msg = "Collection requires items or authoritative submission item IDs"
        raise ProviderBatchError(msg)
    return normalized


def _require_terminal(
    status: BatchStatus,
    batch_id: str,
    provider: str,
    submission: BatchSubmission | None,
) -> None:
    if (
        status.batch_id != batch_id
        or status.provider != provider
        or not status.is_terminal
        or (
            submission is not None
            and (submission.batch_id != batch_id or submission.provider != provider)
        )
    ):
        msg = "Collection requires a matching terminal batch status"
        raise ProviderBatchError(msg)


def _reconcile_results(
    results: Sequence[BatchItemResult], items: Sequence[BatchItem] | None, provider: str
) -> BatchRunResult:
    if items is None:
        msg = "Authoritative expected item IDs are required"
        raise ProviderBatchError(msg)
    expected = {item.item_id: idx for idx, item in enumerate(items)}
    by_id = {}
    for result in results:
        if result.item_id not in expected:
            msg = "Provider output contains an unknown item ID"
            raise ProviderBatchError(msg)
        if result.item_id in by_id:
            msg = "Provider output contains a duplicate item ID"
            raise ProviderBatchError(msg)
        by_id[result.item_id] = replace(result, index=expected[result.item_id])
    ordered = [
        by_id.get(item.item_id)
        or BatchItemResult(
            item_id=item.item_id,
            index=idx,
            ok=False,
            status="missing",
            error="Provider returned no output for expected item",
            error_type="MissingProviderOutput",
        )
        for idx, item in enumerate(items)
    ]
    return summarize_batch_results(ordered, metadata={"provider": provider})


def _execution_result(result: BatchRunResult, status: BatchStatus) -> BatchRunResult:
    executed = any(
        item.ok
        or item.result is not None
        or item.input_tokens
        or item.output_tokens
        or item.cache_creation_input_tokens
        or item.cache_read_input_tokens
        or item.reasoning_tokens
        or item.cost_usd
        for item in result.items
    )
    observed = sum(
        bool(
            item.ok
            or item.result is not None
            or item.input_tokens
            or item.output_tokens
            or item.cache_creation_input_tokens
            or item.cache_read_input_tokens
            or item.reasoning_tokens
            or item.cost_usd
        )
        for item in result.items
    )
    ambiguous = status.completed_count > observed or (
        not executed and not status.total_count
    )
    if not status.is_completed:
        result = replace(
            result,
            items=tuple(
                replace(item, status=status.status.value)
                if item.status == "missing"
                else item
                for item in result.items
            ),
        )
    return replace(
        result,
        metadata=MappingProxyType(
            {
                **result.metadata,
                "batch_status": status.status.value,
                "executed": executed,
                "execution_ambiguous": ambiguous,
            }
        ),
    )


class _BaseHTTPBatchAdapter:
    """Shared HTTP client, zero-cash guard, SpendHook, and cost logic for adapters."""

    provider: str = ""
    default_base_url: str = ""

    def __init__(  # noqa: PLR0913
        self,
        *,
        api_key: str | None = None,
        api_key_env: str = "",
        base_url: str | None = None,
        http_client: Any = None,
        async_http_client: Any = None,
        transport: Any = None,
        async_transport: Any = None,
        timeout: float = _DEFAULT_HTTP_TIMEOUT,
        batch_discount: Decimal = DEFAULT_BATCH_DISCOUNT,
        settlement_store: Any = None,
    ):
        self.api_key = api_key
        self.api_key_env = str(api_key_env or "").strip()
        self.base_url = str(base_url or self.default_base_url).rstrip("/")
        self._explicit_base_url = base_url is not None
        self._http_client = http_client
        self._async_http_client = async_http_client
        self._transport = transport
        self._async_transport = async_transport
        self.timeout = float(timeout)
        self.batch_discount = batch_discount
        self.settlement_store = settlement_store

    def _resolve_key(self) -> str:
        raise NotImplementedError

    def _validated_base_url(self) -> str:
        self._validate_request_url(self.base_url)
        if not (
            self._explicit_base_url
            and urlsplit(self.base_url).hostname in {"localhost", "127.0.0.1", "::1"}
        ):
            assert_public_endpoint(self.base_url, what=f"{self.provider} batch adapter")
        return self.base_url

    def _validate_request_url(self, url: str) -> None:
        base = urlsplit(self.base_url)
        target = urlsplit(url)
        local = base.hostname in {"localhost", "127.0.0.1", "::1"}
        base_prefix = base.path.rstrip("/") + "/"
        decoded_path = unquote(target.path)
        double_decoded = unquote(decoded_path)
        lowered_path = target.path.lower()
        if (
            base.query
            or base.fragment
            or target.fragment
            or base.username is not None
            or base.password is not None
            or target.username is not None
            or target.password is not None
            or base.scheme
            not in (
                {"https", "http"} if local and self._explicit_base_url else {"https"}
            )
            or (target.scheme, target.netloc) != (base.scheme, base.netloc)
            or (not target.path.startswith(base_prefix) and target.path != base.path)
            or (not decoded_path.startswith(base_prefix) and decoded_path != base.path)
            or "%2f" in lowered_path
            or "%5c" in lowered_path
            or "\\" in decoded_path
            or "\\" in double_decoded
            or "\x00" in decoded_path
            or any(
                segment in {".", ".."}
                for path_str in (target.path, decoded_path, double_decoded)
                for segment in path_str.split("/")
            )
        ):
            msg = "Refusing untrusted provider request URL"
            raise ProviderBatchError(msg, provider=self.provider)

    def _settlement_identity(self, batch_id: str, reservation: Any) -> tuple[Any, str]:
        key = self._resolve_key() if self.provider != "fake" else self.default_base_url
        identity = hashlib.sha256(
            json.dumps(
                (
                    self.provider,
                    hashlib.sha256((self.base_url + "\0" + key).encode()).hexdigest(),
                    batch_id,
                    json.dumps(reservation, sort_keys=True, default=str),
                ),
                sort_keys=True,
            ).encode()
        ).hexdigest()
        store = (
            self.settlement_store
            if self.settlement_store is not None
            else SQLiteSettlementStore()
        )
        return store, identity

    def _claim_settlement(self, batch_id: str, reservation: Any) -> bool:
        store, identity = self._settlement_identity(batch_id, reservation)
        return store.claim(identity)

    def _mark_settlement(self, batch_id: str, reservation: Any, state: str) -> None:
        store, identity = self._settlement_identity(batch_id, reservation)
        marker = getattr(store, "mark", None)
        if marker is not None:
            marker(identity, state)

    def _sync_request(
        self,
        method: str,
        url: str,
        *,
        is_submit: bool = False,
        model: str = "",
        **kwargs: Any,
    ) -> Any:
        _require_httpx()
        self._validate_request_url(url)
        transport_error = None
        try:
            if self._http_client is not None:
                response = self._http_client.request(
                    method,
                    url,
                    timeout=self.timeout,
                    follow_redirects=False,
                    **kwargs,
                )
            else:
                transport = (
                    _NonClosingTransport(self._transport)
                    if self._transport is not None
                    else None
                )
                with httpx.Client(
                    transport=transport,
                    timeout=self.timeout,
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    response = client.request(method, url, **kwargs)
        except Exception:  # noqa: BLE001 - discard credential-bearing transport context
            if is_submit:
                msg = f"{self.provider} batch submit transport failure"
                transport_error = UncertainTransportError(
                    msg, provider=self.provider, model=model
                )
            else:
                msg = f"{self.provider} batch HTTP transport error"
                transport_error = ProviderBatchError(msg, provider=self.provider)
        if transport_error is not None:
            raise transport_error from None

        if _HTTP_REDIRECT_MIN <= response.status_code < _HTTP_ERROR_MIN:
            error = UncertainTransportError if is_submit else ProviderBatchError
            msg = "Provider batch redirect refused"
            raise error(msg, provider=self.provider)
        if response.status_code >= _HTTP_ERROR_MIN:
            err = _classify_http_failure(response, provider=self.provider, model=model)
            if not is_submit and isinstance(err, UncertainTransportError):
                raise ProviderBatchError(
                    str(err),
                    provider=self.provider,
                    status_code=err.status_code,
                )
            raise err
        if is_submit:
            self._validate_submission_receipt(response, model)
        return response

    async def _async_request(
        self,
        method: str,
        url: str,
        *,
        is_submit: bool = False,
        model: str = "",
        **kwargs: Any,
    ) -> Any:
        _require_httpx()
        self._validate_request_url(url)
        transport_error = None
        try:
            if self._async_http_client is not None:
                response = await self._async_http_client.request(
                    method,
                    url,
                    timeout=self.timeout,
                    follow_redirects=False,
                    **kwargs,
                )
            else:
                transport = (
                    _NonClosingAsyncTransport(self._async_transport)
                    if self._async_transport is not None
                    else None
                )
                async with httpx.AsyncClient(
                    transport=transport,
                    timeout=self.timeout,
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    response = await client.request(method, url, **kwargs)
        except Exception:  # noqa: BLE001 - discard credential-bearing transport context
            if is_submit:
                msg = f"{self.provider} batch submit transport failure"
                transport_error = UncertainTransportError(
                    msg, provider=self.provider, model=model
                )
            else:
                msg = f"{self.provider} batch HTTP transport error"
                transport_error = ProviderBatchError(msg, provider=self.provider)
        if transport_error is not None:
            raise transport_error from None

        if _HTTP_REDIRECT_MIN <= response.status_code < _HTTP_ERROR_MIN:
            error = UncertainTransportError if is_submit else ProviderBatchError
            msg = "Provider batch redirect refused"
            raise error(msg, provider=self.provider)
        if response.status_code >= _HTTP_ERROR_MIN:
            err = _classify_http_failure(response, provider=self.provider, model=model)
            if not is_submit and isinstance(err, UncertainTransportError):
                raise ProviderBatchError(
                    str(err),
                    provider=self.provider,
                    status_code=err.status_code,
                )
            raise err
        if is_submit:
            self._validate_submission_receipt(response, model)
        return response

    def _validate_submission_receipt(self, response: Any, model: str) -> None:
        identifier = None
        try:
            data = response.json()
            identifier = data.get("name" if self.provider == "google" else "id")
        except (ValueError, TypeError, AttributeError):
            pass
        if not isinstance(identifier, str) or not identifier.strip():
            msg = f"{self.provider} batch submission returned an invalid receipt"
            raise UncertainTransportError(msg, provider=self.provider, model=model)

    def _parse_json_object(
        self, response: Any, *, what: str = "status response"
    ) -> dict[str, Any]:
        payload: Any = None
        try:
            payload = response.json()
        except (ValueError, TypeError, AttributeError):
            payload = None
        if not isinstance(payload, dict):
            msg = f"{self.provider} batch {what} returned invalid JSON"
            raise ProviderBatchError(msg, provider=self.provider) from None
        return payload

    def _prepare_spend(  # noqa: PLR0913
        self,
        assistant: Any,
        *,
        model: str,
        item_count: int,
        spend_hook: SpendHook | None,
        user: Any,
        metadata: Mapping[str, Any],
    ) -> tuple[SpendHook | None, SpendContext]:
        hook = (
            spend_hook
            if spend_hook is not None
            else getattr(assistant, "spend_hook", None)
        )
        ctx = SpendContext(
            kind=getattr(assistant, "kind", "batch"),
            surface="provider_batch",
            model=model,
            user=user,
            metadata={
                **dict(metadata),
                "provider": self.provider,
                "item_count": item_count,
            },
        )
        return hook, ctx

    def _begin_spend_sync(  # noqa: PLR0913
        self,
        assistant: Any,
        *,
        model: str,
        item_count: int,
        spend_hook: SpendHook | None,
        user: Any,
        metadata: Mapping[str, Any],
    ) -> tuple[SpendHook | None, SpendContext]:
        hook, ctx = self._prepare_spend(
            assistant,
            model=model,
            item_count=item_count,
            spend_hook=spend_hook,
            user=user,
            metadata=metadata,
        )
        if hook is not None:
            outcome = invoke_sync_hook(hook, "before_call", ctx)
            apply_before_call_result(ctx, outcome)
        return hook, ctx

    async def _begin_spend_async(  # noqa: PLR0913
        self,
        assistant: Any,
        *,
        model: str,
        item_count: int,
        spend_hook: SpendHook | None,
        user: Any,
        metadata: Mapping[str, Any],
    ) -> tuple[SpendHook | None, SpendContext]:
        hook, ctx = self._prepare_spend(
            assistant,
            model=model,
            item_count=item_count,
            spend_hook=spend_hook,
            user=user,
            metadata=metadata,
        )
        if hook is not None:
            outcome = await invoke_async_hook(hook, "before_call", ctx)
            apply_before_call_result(ctx, outcome)
        return hook, ctx

    def _finish_submit_error_sync(
        self, hook: SpendHook | None, ctx: SpendContext, exc: BaseException
    ) -> None:
        if hook is None:
            return
        if isinstance(exc, UncertainTransportError):
            if (
                getattr(hook, "on_uncertain_error", None) is not None
                and getattr(type(hook), "on_uncertain_error", None)
                is not SpendHook.on_uncertain_error
            ):
                invoke_sync_hook(hook, "on_uncertain_error", ctx, exc)
        else:
            invoke_sync_hook(hook, "on_error", ctx, exc)

    async def _finish_submit_error_async(
        self, hook: SpendHook | None, ctx: SpendContext, exc: BaseException
    ) -> None:
        if hook is None:
            return
        if isinstance(exc, UncertainTransportError):
            if (
                getattr(hook, "on_uncertain_error", None) is not None
                and getattr(type(hook), "on_uncertain_error", None)
                is not SpendHook.on_uncertain_error
            ):
                await invoke_async_hook(hook, "on_uncertain_error", ctx, exc)
        else:
            await invoke_async_hook(hook, "on_error", ctx, exc)

    def _finalize_collect_sync(  # noqa: PLR0913
        self,
        result: BatchRunResult,
        *,
        batch_id: str,
        assistant: Any,
        model: str,
        spend_hook: SpendHook | None,
        reservation: Any,
        user: Any,
        record_costs: bool,
        cost_actor: Any,
        cost_owner: Any,
        cost_system: bool,
        operation_key: str,
        reserved_usd: Decimal | None,
    ) -> BatchRunResult:
        hook = (
            spend_hook
            if spend_hook is not None
            else getattr(assistant, "spend_hook", None)
        )
        if hook is not None and result.metadata.get("execution_ambiguous"):
            msg = "Terminal job reports execution without available output"
            raise UncertainTransportError(msg, provider=self.provider)
        if hook is not None and self._claim_settlement(batch_id, reservation):
            ctx = SpendContext(
                kind=getattr(assistant, "kind", "batch"),
                surface="provider_batch",
                model=model,
                user=user,
                reservation=reservation,
                metadata={"batch_id": batch_id, "provider": self.provider},
            )
            ctx.record = SpendRecord(
                kind=ctx.kind,
                surface="provider_batch",
                model=model,
                ok=result.ok,
                status="completed" if result.ok else "failed",
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                cache_creation_input_tokens=result.cache_creation_input_tokens,
                cache_read_input_tokens=result.cache_read_input_tokens,
                reasoning_tokens=result.reasoning_tokens,
                cost_usd=result.cost_usd,
                call_id=batch_id,
                reservation=reservation,
                metadata=MappingProxyType(dict(ctx.metadata)),
            )
            settlement_failed = False
            try:
                if result.metadata.get("executed", True):
                    invoke_sync_hook(hook, "after_call", ctx, result)
                else:
                    invoke_sync_hook(
                        hook,
                        "on_error",
                        ctx,
                        ProviderBatchError("Terminal batch confirmed zero execution"),
                    )
                self._mark_settlement(batch_id, reservation, "settled")
            except Exception:  # noqa: BLE001 - a hook side effect may already have occurred
                with contextlib.suppress(Exception):
                    self._mark_settlement(batch_id, reservation, "uncertain")
                settlement_failed = True
            if settlement_failed:
                msg = "Batch settlement requires reconciliation"
                raise UncertainTransportError(msg, provider=self.provider) from None

        if record_costs or cost_actor is not None or cost_system:
            try:
                record_provider_batch_cost(
                    result,
                    batch_id=batch_id,
                    provider=self.provider,
                    model=model,
                    actor=cost_actor if cost_actor is not None else user,
                    owner=cost_owner,
                    system=cost_system,
                    reserved_usd=reserved_usd,
                    operation_key=operation_key,
                )
            except Exception:  # noqa: BLE001 - passive observation must preserve collected output
                logger.warning("Provider batch passive cost observation failed")
        return result

    async def _finalize_collect_async(  # noqa: PLR0913
        self,
        result: BatchRunResult,
        *,
        batch_id: str,
        assistant: Any,
        model: str,
        spend_hook: SpendHook | None,
        reservation: Any,
        user: Any,
        record_costs: bool,
        cost_actor: Any,
        cost_owner: Any,
        cost_system: bool,
        operation_key: str,
        reserved_usd: Decimal | None,
    ) -> BatchRunResult:
        hook = (
            spend_hook
            if spend_hook is not None
            else getattr(assistant, "spend_hook", None)
        )
        from asgiref.sync import sync_to_async

        if hook is not None and result.metadata.get("execution_ambiguous"):
            msg = "Terminal job reports execution without available output"
            raise UncertainTransportError(msg, provider=self.provider)
        claimed = hook is not None and await sync_to_async(
            self._claim_settlement, thread_sensitive=False
        )(batch_id, reservation)
        if claimed:
            ctx = SpendContext(
                kind=getattr(assistant, "kind", "batch"),
                surface="provider_batch",
                model=model,
                user=user,
                reservation=reservation,
                metadata={"batch_id": batch_id, "provider": self.provider},
            )
            ctx.record = SpendRecord(
                kind=ctx.kind,
                surface="provider_batch",
                model=model,
                ok=result.ok,
                status="completed" if result.ok else "failed",
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                cache_creation_input_tokens=result.cache_creation_input_tokens,
                cache_read_input_tokens=result.cache_read_input_tokens,
                reasoning_tokens=result.reasoning_tokens,
                cost_usd=result.cost_usd,
                call_id=batch_id,
                reservation=reservation,
                metadata=MappingProxyType(dict(ctx.metadata)),
            )
            settlement_failed = False
            try:
                if result.metadata.get("executed", True):
                    await invoke_async_hook(hook, "after_call", ctx, result)
                else:
                    await invoke_async_hook(
                        hook,
                        "on_error",
                        ctx,
                        ProviderBatchError("Terminal batch confirmed zero execution"),
                    )
                await sync_to_async(self._mark_settlement, thread_sensitive=False)(
                    batch_id, reservation, "settled"
                )
            except Exception:  # noqa: BLE001 - a hook side effect may already have occurred
                with contextlib.suppress(Exception):
                    await sync_to_async(self._mark_settlement, thread_sensitive=False)(
                        batch_id, reservation, "uncertain"
                    )
                settlement_failed = True
            if settlement_failed:
                msg = "Batch settlement requires reconciliation"
                raise UncertainTransportError(msg, provider=self.provider) from None

        if record_costs or cost_actor is not None or cost_system:
            from asgiref.sync import sync_to_async

            try:
                await sync_to_async(record_provider_batch_cost, thread_sensitive=True)(
                    result,
                    batch_id=batch_id,
                    provider=self.provider,
                    model=model,
                    actor=cost_actor if cost_actor is not None else user,
                    owner=cost_owner,
                    system=cost_system,
                    reserved_usd=reserved_usd,
                    operation_key=operation_key,
                )
            except Exception:  # noqa: BLE001 - passive observation must preserve collected output
                logger.warning("Provider batch passive cost observation failed")
        return result


# ---------------------------------------------------------------------------
# OpenAI Batch Adapter (/v1/files + /v1/batches)
# ---------------------------------------------------------------------------

_OPENAI_STATUS_MAP = {
    "validating": BatchState.PENDING,
    "in_progress": BatchState.IN_PROGRESS,
    "finalizing": BatchState.IN_PROGRESS,
    "completed": BatchState.COMPLETED,
    "failed": BatchState.FAILED,
    "expired": BatchState.EXPIRED,
    "cancelling": BatchState.IN_PROGRESS,
    "cancelled": BatchState.CANCELLED,
}


def _openai_usage_counts(usage: Mapping[str, Any] | None) -> dict[str, int]:
    if not isinstance(usage, Mapping):
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "reasoning_tokens": 0,
        }
    raw_prompt = (
        usage.get("prompt_tokens")
        if usage.get("prompt_tokens") is not None
        else usage.get("input_tokens")
    )
    raw_output = (
        usage.get("completion_tokens")
        if usage.get("completion_tokens") is not None
        else usage.get("output_tokens")
    )
    prompt = _parse_nonnegative_count(
        raw_prompt, provider="openai", what="output response"
    )
    output = _parse_nonnegative_count(
        raw_output, provider="openai", what="output response"
    )
    details = (
        _optional_mapping(
            usage, "prompt_tokens_details", provider="openai", what="output response"
        )
        if usage.get("prompt_tokens_details") is not None
        else _optional_mapping(
            usage, "input_tokens_details", provider="openai", what="output response"
        )
    )
    out_details = (
        _optional_mapping(
            usage,
            "completion_tokens_details",
            provider="openai",
            what="output response",
        )
        if usage.get("completion_tokens_details") is not None
        else _optional_mapping(
            usage, "output_tokens_details", provider="openai", what="output response"
        )
    )
    cached = _parse_nonnegative_count(
        details.get("cached_tokens"), provider="openai", what="output response"
    )
    written = _parse_nonnegative_count(
        details.get("cache_write_tokens"), provider="openai", what="output response"
    )
    reasoning = _parse_nonnegative_count(
        out_details.get("reasoning_tokens"), provider="openai", what="output response"
    )
    return {
        "input_tokens": max(0, prompt - cached - written),
        "output_tokens": output,
        "cache_creation_input_tokens": written,
        "cache_read_input_tokens": cached,
        "reasoning_tokens": reasoning,
    }


class OpenAIBatchAdapter(_BaseHTTPBatchAdapter):
    """50%-off OpenAI Batch API adapter (``/v1/files`` JSONL + ``/v1/batches``)."""

    provider = "openai"
    default_base_url = _OPENAI_DEFAULT_BASE_URL

    def __init__(self, **kwargs: Any):
        if kwargs.get("base_url"):
            kwargs["base_url"] = effective_openai_base_url(kwargs["base_url"])
        super().__init__(**kwargs)

    def _resolve_key(self) -> str:
        return _resolve_openai_key(
            explicit_key=self.api_key, api_key_env=self.api_key_env
        )

    def _build_jsonl(
        self, assistant: Assistant, items: list[BatchItem], *, model: str
    ) -> bytes:
        schema = _assistant_schema(assistant)
        tool_name = getattr(assistant, "output_tool_name", "submit_output")
        system_prompt = getattr(assistant, "instructions", "")
        max_tokens = getattr(assistant, "max_tokens", None)

        lines: list[str] = []
        for item in items:
            messages: list[dict[str, Any]] = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": _assistant_message_text(item)})
            body: dict[str, Any] = {"model": model, "messages": messages}
            if max_tokens is not None:
                body["max_completion_tokens"] = max_tokens
            if schema is not None:
                body["tools"] = [
                    {
                        "type": "function",
                        "function": {
                            "name": tool_name,
                            "description": f"Return structured {assistant.output.__name__}",
                            "parameters": schema,
                        },
                    }
                ]
                body["tool_choice"] = {
                    "type": "function",
                    "function": {"name": tool_name},
                }
            lines.append(
                json.dumps(
                    {
                        "custom_id": item.item_id,
                        "method": "POST",
                        "url": "/v1/chat/completions",
                        "body": body,
                    },
                    ensure_ascii=False,
                )
            )
        return ("\n".join(lines) + "\n").encode("utf-8")

    def _parse_status_payload(self, data: Mapping[str, Any]) -> BatchStatus:
        raw_status = _optional_str(data.get("status"), provider=self.provider)
        counts = _optional_mapping(data, "request_counts", provider=self.provider)
        total = _parse_nonnegative_count(counts.get("total"), provider=self.provider)
        completed = _parse_nonnegative_count(
            counts.get("completed"), provider=self.provider
        )
        failed = _parse_nonnegative_count(counts.get("failed"), provider=self.provider)
        return BatchStatus(
            batch_id=_optional_str(data.get("id"), provider=self.provider),
            provider=self.provider,
            status=_OPENAI_STATUS_MAP.get(raw_status, BatchState.IN_PROGRESS),
            raw_status=raw_status,
            total_count=total,
            completed_count=completed,
            failed_count=failed,
            pending_count=max(0, total - completed - failed),
            output_file_id=_optional_str(
                data.get("output_file_id"), provider=self.provider
            ),
            error_file_id=_optional_str(
                data.get("error_file_id"), provider=self.provider
            ),
            raw=MappingProxyType(dict(data)),
        )

    def _parse_output_rows(
        self,
        assistant: Assistant,
        model: str,
        output_rows: list[dict[str, Any]],
        error_rows: list[dict[str, Any]],
        items: list[BatchItem] | None,
    ) -> BatchRunResult:
        tool_name = getattr(assistant, "output_tool_name", "submit_output")
        index_by_id = (
            {item.item_id: idx for idx, item in enumerate(items)}
            if items is not None
            else {}
        )
        results: list[BatchItemResult] = []
        seen_ids: set[str] = set()

        for pos, row in enumerate(output_rows + error_rows):
            item_id = str(row.get("custom_id") or "")
            if item_id in seen_ids:
                msg = "Provider output contains a duplicate item ID"
                raise ProviderBatchError(msg)
            seen_ids.add(item_id)
            idx = index_by_id.get(item_id, pos)

            err_obj = row.get("error")
            resp_obj = _optional_mapping(
                row, "response", provider=self.provider, what="output response"
            )
            status_code = resp_obj.get("status_code")
            body = resp_obj.get("body") if isinstance(resp_obj, Mapping) else None

            if err_obj is not None or (
                isinstance(status_code, int) and status_code >= _HTTP_ERROR_MIN
            ):
                results.append(
                    BatchItemResult(
                        item_id=item_id,
                        index=idx,
                        ok=False,
                        status="failed",
                        error="Provider batch item failed",
                        error_type="ProviderItemError",
                    )
                )
                continue

            usage = _openai_usage_counts(
                body.get("usage") if isinstance(body, Mapping) else None
            )
            cost_usd = _price_batch_item(
                model,
                input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"],
                cache_creation_input_tokens=usage["cache_creation_input_tokens"],
                cache_read_input_tokens=usage["cache_read_input_tokens"],
                discount=self.batch_discount,
            )
            try:
                choices = (body or {}).get("choices") or []
                message = choices[0].get("message") or {} if choices else {}
                raw_payload: Any = None
                raw_text = str(message.get("content") or "")
                for tc in message.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    if fn.get("name") == tool_name or raw_payload is None:
                        raw_payload = fn.get("arguments")
                        if fn.get("name") == tool_name:
                            break
                parsed = _parse_structured_output(assistant, raw_payload, raw_text)
                results.append(
                    BatchItemResult(
                        item_id=item_id,
                        index=idx,
                        ok=True,
                        status="completed",
                        parsed=parsed,
                        result=body,
                        cost_usd=cost_usd,
                        **usage,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - isolate per-item parse error
                results.append(
                    BatchItemResult(
                        item_id=item_id,
                        index=idx,
                        ok=False,
                        status="validation_error",
                        result=body,
                        error="Provider output validation failed",
                        error_type=type(exc).__name__,
                        cost_usd=cost_usd,
                        **usage,
                    )
                )
        return _reconcile_results(results, items, self.provider)

    def submit_batch(  # noqa: PLR0913
        self,
        assistant: Assistant,
        items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
        *,
        model: str | None = None,
        completion_window: str = "24h",
        spend_hook: SpendHook | None = None,
        user: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> BatchSubmission:
        normalized = normalize_batch_items(items)
        if not normalized:
            msg = "items must be non-empty for provider batch submission"
            raise ValueError(msg)
        _check_zero_cash_before_submit(self.provider)
        key = self._resolve_key()
        base = self._validated_base_url()
        _, resolved_model = _assistant_model_and_provider(
            assistant, model=model, default_provider=self.provider
        )
        resolved_model = resolved_model or "gpt-6-luna"
        meta = dict(metadata or {})
        jsonl_bytes = self._build_jsonl(assistant, normalized, model=resolved_model)
        hook, spend_ctx = self._begin_spend_sync(
            assistant,
            model=resolved_model,
            item_count=len(normalized),
            spend_hook=spend_hook,
            user=user,
            metadata=meta,
        )
        headers = {"Authorization": f"Bearer {key}"}
        try:
            file_resp = self._sync_request(
                "POST",
                f"{base}/v1/files",
                is_submit=False,
                model=resolved_model,
                headers=headers,
                data={"purpose": "batch"},
                files={"file": ("batch.jsonl", jsonl_bytes, "application/jsonl")},
            )
            input_file_id = _uploaded_file_id(file_resp)
            batch_body: dict[str, Any] = {
                "input_file_id": input_file_id,
                "endpoint": "/v1/chat/completions",
                "completion_window": completion_window,
            }
            if meta:
                batch_body["metadata"] = {str(k): str(v) for k, v in meta.items()}
            batch_resp = self._sync_request(
                "POST",
                f"{base}/v1/batches",
                is_submit=True,
                model=resolved_model,
                headers={**headers, "Content-Type": "application/json"},
                json=batch_body,
            )
            data = batch_resp.json()
        except Exception as exc:
            self._finish_submit_error_sync(hook, spend_ctx, exc)
            raise

        return BatchSubmission(
            batch_id=str(data["id"]),
            provider=self.provider,
            model=resolved_model,
            item_count=len(normalized),
            item_ids=tuple(item.item_id for item in normalized),
            input_file_id=input_file_id,
            raw_status=str(data.get("status") or ""),
            reservation=spend_ctx.reservation,
            metadata=MappingProxyType(meta),
        )

    async def asubmit_batch(  # noqa: PLR0913
        self,
        assistant: Assistant,
        items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
        *,
        model: str | None = None,
        completion_window: str = "24h",
        spend_hook: SpendHook | None = None,
        user: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> BatchSubmission:
        normalized = normalize_batch_items(items)
        if not normalized:
            msg = "items must be non-empty for provider batch submission"
            raise ValueError(msg)
        _check_zero_cash_before_submit(self.provider)
        key = self._resolve_key()
        base = self._validated_base_url()
        _, resolved_model = _assistant_model_and_provider(
            assistant, model=model, default_provider=self.provider
        )
        resolved_model = resolved_model or "gpt-6-luna"
        meta = dict(metadata or {})
        jsonl_bytes = self._build_jsonl(assistant, normalized, model=resolved_model)
        hook, spend_ctx = await self._begin_spend_async(
            assistant,
            model=resolved_model,
            item_count=len(normalized),
            spend_hook=spend_hook,
            user=user,
            metadata=meta,
        )
        headers = {"Authorization": f"Bearer {key}"}
        try:
            file_resp = await self._async_request(
                "POST",
                f"{base}/v1/files",
                is_submit=False,
                model=resolved_model,
                headers=headers,
                data={"purpose": "batch"},
                files={"file": ("batch.jsonl", jsonl_bytes, "application/jsonl")},
            )
            input_file_id = _uploaded_file_id(file_resp)
            batch_body: dict[str, Any] = {
                "input_file_id": input_file_id,
                "endpoint": "/v1/chat/completions",
                "completion_window": completion_window,
            }
            if meta:
                batch_body["metadata"] = {str(k): str(v) for k, v in meta.items()}
            batch_resp = await self._async_request(
                "POST",
                f"{base}/v1/batches",
                is_submit=True,
                model=resolved_model,
                headers={**headers, "Content-Type": "application/json"},
                json=batch_body,
            )
            data = batch_resp.json()
        except Exception as exc:
            await self._finish_submit_error_async(hook, spend_ctx, exc)
            raise

        return BatchSubmission(
            batch_id=str(data["id"]),
            provider=self.provider,
            model=resolved_model,
            item_count=len(normalized),
            item_ids=tuple(item.item_id for item in normalized),
            input_file_id=input_file_id,
            raw_status=str(data.get("status") or ""),
            reservation=spend_ctx.reservation,
            metadata=MappingProxyType(meta),
        )

    def poll_batch(self, batch_id: str) -> BatchStatus:
        key = self._resolve_key()
        safe_batch_id = _validate_provider_id(
            batch_id, label="batch ID", provider=self.provider
        )
        base = self._validated_base_url()
        resp = self._sync_request(
            "GET",
            f"{base}/v1/batches/{quote(safe_batch_id, safe='')}",
            headers={"Authorization": f"Bearer {key}"},
        )
        return self._parse_status_payload(self._parse_json_object(resp))

    async def apoll_batch(self, batch_id: str) -> BatchStatus:
        key = self._resolve_key()
        safe_batch_id = _validate_provider_id(
            batch_id, label="batch ID", provider=self.provider
        )
        base = self._validated_base_url()
        resp = await self._async_request(
            "GET",
            f"{base}/v1/batches/{quote(safe_batch_id, safe='')}",
            headers={"Authorization": f"Bearer {key}"},
        )
        return self._parse_status_payload(self._parse_json_object(resp))

    def collect_results(  # noqa: PLR0913
        self,
        batch_id: str,
        assistant: Assistant,
        *,
        items: Sequence[Any] | Mapping[str, Any] | None = None,
        submission: BatchSubmission | None = None,
        status: BatchStatus | None = None,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        reservation: Any = None,
        user: Any = None,
        record_costs: bool = False,
        cost_actor: Any = None,
        cost_owner: Any = None,
        cost_system: bool = False,
        operation_key: str = "",
        reserved_usd: Decimal | None = None,
    ) -> BatchRunResult:
        key = self._resolve_key()
        safe_batch_id = _validate_provider_id(
            batch_id, label="batch ID", provider=self.provider
        )
        base = self._validated_base_url()
        headers = {"Authorization": f"Bearer {key}"}
        current_status = (
            status if status is not None else self.poll_batch(safe_batch_id)
        )
        _require_terminal(current_status, safe_batch_id, self.provider, submission)
        _, resolved_model = _assistant_model_and_provider(
            assistant,
            model=model or (submission.model if submission else None),
            default_provider=self.provider,
        )
        output_rows: list[dict[str, Any]] = []
        error_rows: list[dict[str, Any]] = []
        if current_status.output_file_id:
            safe_out_id = _validate_provider_id(
                current_status.output_file_id,
                label="output file ID",
                provider=self.provider,
            )
            out_resp = self._sync_request(
                "GET",
                f"{base}/v1/files/{quote(safe_out_id, safe='')}/content",
                headers=headers,
            )
            output_rows = _parse_jsonl(out_resp.text)
        if current_status.error_file_id:
            safe_err_id = _validate_provider_id(
                current_status.error_file_id,
                label="error file ID",
                provider=self.provider,
            )
            err_resp = self._sync_request(
                "GET",
                f"{base}/v1/files/{quote(safe_err_id, safe='')}/content",
                headers=headers,
            )
            error_rows = _parse_jsonl(err_resp.text)

        normalized = _expected_items(items, submission)
        result = self._parse_output_rows(
            assistant, resolved_model, output_rows, error_rows, normalized
        )
        result = _execution_result(result, current_status)
        effective_res = (
            reservation
            if reservation is not None
            else (submission.reservation if submission is not None else None)
        )
        return self._finalize_collect_sync(
            result,
            batch_id=safe_batch_id,
            assistant=assistant,
            model=resolved_model,
            spend_hook=spend_hook,
            reservation=effective_res,
            user=user,
            record_costs=record_costs,
            cost_actor=cost_actor,
            cost_owner=cost_owner,
            cost_system=cost_system,
            operation_key=operation_key,
            reserved_usd=reserved_usd,
        )

    async def acollect_results(  # noqa: PLR0913
        self,
        batch_id: str,
        assistant: Assistant,
        *,
        items: Sequence[Any] | Mapping[str, Any] | None = None,
        submission: BatchSubmission | None = None,
        status: BatchStatus | None = None,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        reservation: Any = None,
        user: Any = None,
        record_costs: bool = False,
        cost_actor: Any = None,
        cost_owner: Any = None,
        cost_system: bool = False,
        operation_key: str = "",
        reserved_usd: Decimal | None = None,
    ) -> BatchRunResult:
        key = self._resolve_key()
        safe_batch_id = _validate_provider_id(
            batch_id, label="batch ID", provider=self.provider
        )
        base = self._validated_base_url()
        headers = {"Authorization": f"Bearer {key}"}
        current_status = (
            status if status is not None else await self.apoll_batch(safe_batch_id)
        )
        _require_terminal(current_status, safe_batch_id, self.provider, submission)
        _, resolved_model = _assistant_model_and_provider(
            assistant,
            model=model or (submission.model if submission else None),
            default_provider=self.provider,
        )
        output_rows: list[dict[str, Any]] = []
        error_rows: list[dict[str, Any]] = []
        if current_status.output_file_id:
            safe_out_id = _validate_provider_id(
                current_status.output_file_id,
                label="output file ID",
                provider=self.provider,
            )
            out_resp = await self._async_request(
                "GET",
                f"{base}/v1/files/{quote(safe_out_id, safe='')}/content",
                headers=headers,
            )
            output_rows = _parse_jsonl(out_resp.text)
        if current_status.error_file_id:
            safe_err_id = _validate_provider_id(
                current_status.error_file_id,
                label="error file ID",
                provider=self.provider,
            )
            err_resp = await self._async_request(
                "GET",
                f"{base}/v1/files/{quote(safe_err_id, safe='')}/content",
                headers=headers,
            )
            error_rows = _parse_jsonl(err_resp.text)

        normalized = _expected_items(items, submission)
        result = self._parse_output_rows(
            assistant, resolved_model, output_rows, error_rows, normalized
        )
        result = _execution_result(result, current_status)
        effective_res = (
            reservation
            if reservation is not None
            else (submission.reservation if submission is not None else None)
        )
        return await self._finalize_collect_async(
            result,
            batch_id=batch_id,
            assistant=assistant,
            model=resolved_model,
            spend_hook=spend_hook,
            reservation=effective_res,
            user=user,
            record_costs=record_costs,
            cost_actor=cost_actor,
            cost_owner=cost_owner,
            cost_system=cost_system,
            operation_key=operation_key,
            reserved_usd=reserved_usd,
        )


# ---------------------------------------------------------------------------
# Anthropic Batch Adapter (/v1/messages/batches)
# ---------------------------------------------------------------------------


def _anthropic_headers(key: str) -> dict[str, str]:
    return {
        "x-api-key": key,
        "anthropic-version": _ANTHROPIC_API_VERSION,
        "content-type": "application/json",
    }


def _anthropic_counts(
    data: Mapping[str, Any], *, provider: str = "claude"
) -> tuple[int, int, int, int, int]:
    counts = _optional_mapping(data, "request_counts", provider=provider)
    processing = _parse_nonnegative_count(counts.get("processing"), provider=provider)
    succeeded = _parse_nonnegative_count(counts.get("succeeded"), provider=provider)
    errored = _parse_nonnegative_count(counts.get("errored"), provider=provider)
    canceled = _parse_nonnegative_count(counts.get("canceled"), provider=provider)
    expired = _parse_nonnegative_count(counts.get("expired"), provider=provider)
    return processing, succeeded, errored, canceled, expired


def _anthropic_status_from_counts(
    raw_status: str,
    counts: tuple[int, int, int, int, int],
) -> BatchState:
    processing, succeeded, errored, canceled, expired = counts
    total = processing + succeeded + errored + canceled + expired

    if raw_status in {"in_progress", "canceling"}:
        return BatchState.IN_PROGRESS
    if raw_status != "ended":
        return BatchState.PENDING
    if total > 0 and canceled == total:
        return BatchState.CANCELLED
    if total > 0 and expired == total:
        return BatchState.EXPIRED
    if total > 0 and errored == total:
        return BatchState.FAILED
    return BatchState.COMPLETED


def _anthropic_status_from_payload(data: Mapping[str, Any]) -> BatchState:
    raw_status = _optional_str(data.get("processing_status"), provider="claude")
    return _anthropic_status_from_counts(raw_status, _anthropic_counts(data))


class AnthropicBatchAdapter(_BaseHTTPBatchAdapter):
    """50%-off Anthropic Message Batches adapter (``/v1/messages/batches``)."""

    provider = "claude"
    default_base_url = _ANTHROPIC_DEFAULT_BASE_URL

    def __init__(self, **kwargs: Any):
        if kwargs.get("base_url"):
            kwargs["base_url"] = effective_anthropic_base_url(kwargs["base_url"])
        super().__init__(**kwargs)

    def _resolve_key(self) -> str:
        return _resolve_anthropic_key(
            explicit_key=self.api_key, api_key_env=self.api_key_env
        )

    def _build_requests_payload(
        self, assistant: Assistant, items: list[BatchItem], *, model: str
    ) -> dict[str, Any]:
        schema = _assistant_schema(assistant)
        tool_name = getattr(assistant, "output_tool_name", "submit_output")
        system_prompt = getattr(assistant, "instructions", "")
        max_tokens = (
            getattr(assistant, "max_tokens", None) or _DEFAULT_ANTHROPIC_MAX_TOKENS
        )

        requests_list: list[dict[str, Any]] = []
        for item in items:
            params: dict[str, Any] = {
                "model": model,
                "max_tokens": max_tokens,
                "messages": [
                    {"role": "user", "content": _assistant_message_text(item)}
                ],
            }
            if system_prompt:
                params["system"] = [
                    {
                        "type": "text",
                        "text": system_prompt,
                        "cache_control": {"type": "ephemeral"},
                    }
                ]
            if schema is not None:
                params["tools"] = [
                    {
                        "name": tool_name,
                        "description": f"Return structured {assistant.output.__name__}",
                        "input_schema": schema,
                    }
                ]
                params["tool_choice"] = {"type": "tool", "name": tool_name}
            requests_list.append({"custom_id": item.item_id, "params": params})
        return {"requests": requests_list}

    def _parse_status_payload(self, data: Mapping[str, Any]) -> BatchStatus:
        raw_status = _optional_str(
            data.get("processing_status"), provider=self.provider
        )
        counts = _anthropic_counts(data, provider=self.provider)
        processing, succeeded, errored, canceled, expired = counts
        total = processing + succeeded + errored + canceled + expired
        return BatchStatus(
            batch_id=_optional_str(data.get("id"), provider=self.provider),
            provider=self.provider,
            status=_anthropic_status_from_counts(raw_status, counts),
            raw_status=raw_status,
            total_count=total,
            completed_count=succeeded,
            failed_count=errored + canceled + expired,
            pending_count=processing,
            results_url=_optional_str(data.get("results_url"), provider=self.provider),
            raw=MappingProxyType(dict(data)),
        )

    def _parse_results_rows(
        self,
        assistant: Assistant,
        model: str,
        rows: list[dict[str, Any]],
        items: list[BatchItem] | None,
    ) -> BatchRunResult:
        tool_name = getattr(assistant, "output_tool_name", "submit_output")
        index_by_id = (
            {item.item_id: idx for idx, item in enumerate(items)}
            if items is not None
            else {}
        )
        results: list[BatchItemResult] = []
        for pos, row in enumerate(rows):
            item_id = str(row.get("custom_id") or "")
            idx = index_by_id.get(item_id, pos)
            res_obj = _optional_mapping(
                row, "result", provider=self.provider, what="output response"
            )
            res_type = str(res_obj.get("type") or "")
            if res_type != "succeeded":
                results.append(
                    BatchItemResult(
                        item_id=item_id,
                        index=idx,
                        ok=False,
                        status="failed",
                        error="Provider batch item failed",
                        error_type="ProviderItemError",
                    )
                )
                continue

            message = _optional_mapping(
                res_obj, "message", provider=self.provider, what="output response"
            )
            usage_raw = _optional_mapping(
                message, "usage", provider=self.provider, what="output response"
            )
            inp = _parse_nonnegative_count(
                usage_raw.get("input_tokens"),
                provider=self.provider,
                what="output response",
            )
            out = _parse_nonnegative_count(
                usage_raw.get("output_tokens"),
                provider=self.provider,
                what="output response",
            )
            cache_write = _parse_nonnegative_count(
                usage_raw.get("cache_creation_input_tokens"),
                provider=self.provider,
                what="output response",
            )
            cache_read = _parse_nonnegative_count(
                usage_raw.get("cache_read_input_tokens"),
                provider=self.provider,
                what="output response",
            )
            cost_usd = _price_batch_item(
                model,
                input_tokens=inp,
                output_tokens=out,
                cache_creation_input_tokens=cache_write,
                cache_read_input_tokens=cache_read,
                discount=self.batch_discount,
            )
            try:
                raw_payload: Any = None
                text_parts: list[str] = []
                for block in message.get("content") or []:
                    if not isinstance(block, Mapping):
                        continue
                    if block.get("type") == "tool_use":
                        if block.get("name") == tool_name or raw_payload is None:
                            raw_payload = block.get("input")
                            if block.get("name") == tool_name:
                                break
                    elif block.get("type") == "text":
                        text_parts.append(str(block.get("text") or ""))
                parsed = _parse_structured_output(
                    assistant, raw_payload, "".join(text_parts)
                )
                results.append(
                    BatchItemResult(
                        item_id=item_id,
                        index=idx,
                        ok=True,
                        status="completed",
                        parsed=parsed,
                        result=message,
                        input_tokens=inp,
                        output_tokens=out,
                        cache_creation_input_tokens=cache_write,
                        cache_read_input_tokens=cache_read,
                        cost_usd=cost_usd,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                results.append(
                    BatchItemResult(
                        item_id=item_id,
                        index=idx,
                        ok=False,
                        status="validation_error",
                        result=message,
                        error="Provider output validation failed",
                        error_type=type(exc).__name__,
                        input_tokens=inp,
                        output_tokens=out,
                        cache_creation_input_tokens=cache_write,
                        cache_read_input_tokens=cache_read,
                        cost_usd=cost_usd,
                    )
                )
        return _reconcile_results(results, items, self.provider)

    def submit_batch(  # noqa: PLR0913
        self,
        assistant: Assistant,
        items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
        *,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        user: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> BatchSubmission:
        normalized = normalize_batch_items(items)
        if not normalized:
            msg = "items must be non-empty for provider batch submission"
            raise ValueError(msg)
        _check_zero_cash_before_submit(self.provider)
        key = self._resolve_key()
        base = self._validated_base_url()
        _, resolved_model = _assistant_model_and_provider(
            assistant, model=model, default_provider=self.provider
        )
        resolved_model = resolved_model or "claude-sonnet-5-5"
        meta = dict(metadata or {})
        body = self._build_requests_payload(assistant, normalized, model=resolved_model)
        hook, spend_ctx = self._begin_spend_sync(
            assistant,
            model=resolved_model,
            item_count=len(normalized),
            spend_hook=spend_hook,
            user=user,
            metadata=meta,
        )
        try:
            resp = self._sync_request(
                "POST",
                f"{base}/v1/messages/batches",
                is_submit=True,
                model=resolved_model,
                headers=_anthropic_headers(key),
                json=body,
            )
            data = resp.json()
        except Exception as exc:
            self._finish_submit_error_sync(hook, spend_ctx, exc)
            raise

        return BatchSubmission(
            batch_id=str(data["id"]),
            provider=self.provider,
            model=resolved_model,
            item_count=len(normalized),
            item_ids=tuple(item.item_id for item in normalized),
            raw_status=str(data.get("processing_status") or ""),
            reservation=spend_ctx.reservation,
            metadata=MappingProxyType(meta),
        )

    async def asubmit_batch(  # noqa: PLR0913
        self,
        assistant: Assistant,
        items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
        *,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        user: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> BatchSubmission:
        normalized = normalize_batch_items(items)
        if not normalized:
            msg = "items must be non-empty for provider batch submission"
            raise ValueError(msg)
        _check_zero_cash_before_submit(self.provider)
        key = self._resolve_key()
        base = self._validated_base_url()
        _, resolved_model = _assistant_model_and_provider(
            assistant, model=model, default_provider=self.provider
        )
        resolved_model = resolved_model or "claude-sonnet-5-5"
        meta = dict(metadata or {})
        body = self._build_requests_payload(assistant, normalized, model=resolved_model)
        hook, spend_ctx = await self._begin_spend_async(
            assistant,
            model=resolved_model,
            item_count=len(normalized),
            spend_hook=spend_hook,
            user=user,
            metadata=meta,
        )
        try:
            resp = await self._async_request(
                "POST",
                f"{base}/v1/messages/batches",
                is_submit=True,
                model=resolved_model,
                headers=_anthropic_headers(key),
                json=body,
            )
            data = resp.json()
        except Exception as exc:
            await self._finish_submit_error_async(hook, spend_ctx, exc)
            raise

        return BatchSubmission(
            batch_id=str(data["id"]),
            provider=self.provider,
            model=resolved_model,
            item_count=len(normalized),
            item_ids=tuple(item.item_id for item in normalized),
            raw_status=str(data.get("processing_status") or ""),
            reservation=spend_ctx.reservation,
            metadata=MappingProxyType(meta),
        )

    def poll_batch(self, batch_id: str) -> BatchStatus:
        key = self._resolve_key()
        safe_batch_id = _validate_provider_id(
            batch_id, label="batch ID", provider=self.provider
        )
        base = self._validated_base_url()
        resp = self._sync_request(
            "GET",
            f"{base}/v1/messages/batches/{quote(safe_batch_id, safe='')}",
            headers=_anthropic_headers(key),
        )
        return self._parse_status_payload(self._parse_json_object(resp))

    async def apoll_batch(self, batch_id: str) -> BatchStatus:
        key = self._resolve_key()
        safe_batch_id = _validate_provider_id(
            batch_id, label="batch ID", provider=self.provider
        )
        base = self._validated_base_url()
        resp = await self._async_request(
            "GET",
            f"{base}/v1/messages/batches/{quote(safe_batch_id, safe='')}",
            headers=_anthropic_headers(key),
        )
        return self._parse_status_payload(self._parse_json_object(resp))

    def collect_results(  # noqa: PLR0913
        self,
        batch_id: str,
        assistant: Assistant,
        *,
        items: Sequence[Any] | Mapping[str, Any] | None = None,
        submission: BatchSubmission | None = None,
        status: BatchStatus | None = None,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        reservation: Any = None,
        user: Any = None,
        record_costs: bool = False,
        cost_actor: Any = None,
        cost_owner: Any = None,
        cost_system: bool = False,
        operation_key: str = "",
        reserved_usd: Decimal | None = None,
    ) -> BatchRunResult:
        key = self._resolve_key()
        safe_batch_id = _validate_provider_id(
            batch_id, label="batch ID", provider=self.provider
        )
        base = self._validated_base_url()
        current_status = (
            status if status is not None else self.poll_batch(safe_batch_id)
        )
        _require_terminal(current_status, safe_batch_id, self.provider, submission)
        _, resolved_model = _assistant_model_and_provider(
            assistant,
            model=model or (submission.model if submission else None),
            default_provider=self.provider,
        )
        results_url = (
            f"{base}/v1/messages/batches/{quote(safe_batch_id, safe='')}/results"
        )
        if current_status.results_url:
            self._validate_request_url(current_status.results_url)
            if current_status.results_url != results_url:
                msg = "Refusing untrusted provider results path"
                raise ProviderBatchError(msg)
        assert_public_endpoint(results_url, what="Anthropic batch results")
        rows = []
        if (
            current_status.results_url
            or current_status.completed_count
            or current_status.is_completed
        ):
            resp = self._sync_request(
                "GET", results_url, headers=_anthropic_headers(key)
            )
            rows = _parse_jsonl(resp.text)
        normalized = _expected_items(items, submission)
        result = self._parse_results_rows(assistant, resolved_model, rows, normalized)
        result = _execution_result(result, current_status)
        effective_res = (
            reservation
            if reservation is not None
            else (submission.reservation if submission is not None else None)
        )
        return self._finalize_collect_sync(
            result,
            batch_id=safe_batch_id,
            assistant=assistant,
            model=resolved_model,
            spend_hook=spend_hook,
            reservation=effective_res,
            user=user,
            record_costs=record_costs,
            cost_actor=cost_actor,
            cost_owner=cost_owner,
            cost_system=cost_system,
            operation_key=operation_key,
            reserved_usd=reserved_usd,
        )

    async def acollect_results(  # noqa: PLR0913
        self,
        batch_id: str,
        assistant: Assistant,
        *,
        items: Sequence[Any] | Mapping[str, Any] | None = None,
        submission: BatchSubmission | None = None,
        status: BatchStatus | None = None,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        reservation: Any = None,
        user: Any = None,
        record_costs: bool = False,
        cost_actor: Any = None,
        cost_owner: Any = None,
        cost_system: bool = False,
        operation_key: str = "",
        reserved_usd: Decimal | None = None,
    ) -> BatchRunResult:
        key = self._resolve_key()
        safe_batch_id = _validate_provider_id(
            batch_id, label="batch ID", provider=self.provider
        )
        base = self._validated_base_url()
        current_status = (
            status if status is not None else await self.apoll_batch(safe_batch_id)
        )
        _require_terminal(current_status, safe_batch_id, self.provider, submission)
        _, resolved_model = _assistant_model_and_provider(
            assistant,
            model=model or (submission.model if submission else None),
            default_provider=self.provider,
        )
        results_url = (
            f"{base}/v1/messages/batches/{quote(safe_batch_id, safe='')}/results"
        )
        if current_status.results_url:
            self._validate_request_url(current_status.results_url)
            if current_status.results_url != results_url:
                msg = "Refusing untrusted provider results path"
                raise ProviderBatchError(msg)
        assert_public_endpoint(results_url, what="Anthropic batch results")
        rows = []
        if (
            current_status.results_url
            or current_status.completed_count
            or current_status.is_completed
        ):
            resp = await self._async_request(
                "GET", results_url, headers=_anthropic_headers(key)
            )
            rows = _parse_jsonl(resp.text)
        normalized = _expected_items(items, submission)
        result = self._parse_results_rows(assistant, resolved_model, rows, normalized)
        result = _execution_result(result, current_status)
        effective_res = (
            reservation
            if reservation is not None
            else (submission.reservation if submission is not None else None)
        )
        return await self._finalize_collect_async(
            result,
            batch_id=batch_id,
            assistant=assistant,
            model=resolved_model,
            spend_hook=spend_hook,
            reservation=effective_res,
            user=user,
            record_costs=record_costs,
            cost_actor=cost_actor,
            cost_owner=cost_owner,
            cost_system=cost_system,
            operation_key=operation_key,
            reserved_usd=reserved_usd,
        )


# ---------------------------------------------------------------------------
# Gemini Batch Adapter (google_wire conventions + v1beta batchGenerateContent)
# ---------------------------------------------------------------------------

_GEMINI_STATE_MAP = {
    "BATCH_STATE_PENDING": BatchState.PENDING,
    "JOB_STATE_PENDING": BatchState.PENDING,
    "PENDING": BatchState.PENDING,
    "BATCH_STATE_RUNNING": BatchState.IN_PROGRESS,
    "JOB_STATE_RUNNING": BatchState.IN_PROGRESS,
    "RUNNING": BatchState.IN_PROGRESS,
    "IN_PROGRESS": BatchState.IN_PROGRESS,
    "BATCH_STATE_SUCCEEDED": BatchState.COMPLETED,
    "JOB_STATE_SUCCEEDED": BatchState.COMPLETED,
    "SUCCEEDED": BatchState.COMPLETED,
    "COMPLETED": BatchState.COMPLETED,
    "BATCH_STATE_FAILED": BatchState.FAILED,
    "JOB_STATE_FAILED": BatchState.FAILED,
    "FAILED": BatchState.FAILED,
    "BATCH_STATE_EXPIRED": BatchState.EXPIRED,
    "JOB_STATE_EXPIRED": BatchState.EXPIRED,
    "EXPIRED": BatchState.EXPIRED,
    "BATCH_STATE_CANCELLING": BatchState.IN_PROGRESS,
    "BATCH_STATE_CANCELLED": BatchState.CANCELLED,
    "JOB_STATE_CANCELLED": BatchState.CANCELLED,
    "CANCELLED": BatchState.CANCELLED,
}


def _gemini_batch_path(batch_id: str) -> str:
    if not isinstance(batch_id, str):
        msg = "Invalid provider batch ID"
        raise ProviderBatchError(msg, provider="google")
    cleaned = batch_id
    if "/" not in cleaned:
        cleaned = f"batches/{cleaned}"
    if not cleaned.startswith("batches/"):
        msg = "Invalid provider batch ID"
        raise ProviderBatchError(msg, provider="google")
    suffix = cleaned.removeprefix("batches/")
    if not _SAFE_RESOURCE_ID_RE.fullmatch(suffix):
        msg = "Invalid provider batch ID"
        raise ProviderBatchError(msg, provider="google")
    return f"batches/{suffix}"


def _gemini_entry_key(entry: Mapping[str, Any]) -> tuple[bool, str]:
    """Return ``(has_key_field, stripped_key)`` for one Gemini batch response entry."""
    meta = entry.get("metadata") if isinstance(entry.get("metadata"), Mapping) else {}
    has_key_field = "key" in entry or "key" in meta
    raw_key = entry.get("key")
    if not isinstance(raw_key, str) or not raw_key.strip():
        raw_key = meta.get("key")
    if isinstance(raw_key, str) and raw_key.strip():
        return True, raw_key.strip()
    return has_key_field, ""


def _gemini_inline_responses(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    resp = data.get("response") or data.get("dest") or {}
    if isinstance(resp, Mapping):
        inlined = resp.get("inlinedResponses")
        if isinstance(inlined, Mapping):
            items = inlined.get("inlinedResponses")
            if isinstance(items, list):
                return items
        if isinstance(inlined, list):
            return inlined
    top_inlined = data.get("inlinedResponses")
    if isinstance(top_inlined, list):
        return top_inlined
    return []


def _gemini_responses_file(data: Mapping[str, Any]) -> str:
    for container_key in ("response", "dest"):
        container = data.get(container_key)
        if isinstance(container, Mapping):
            file_ref = container.get("responsesFile") or container.get("fileName")
            if file_ref:
                return str(file_ref)
    return ""


class GeminiBatchAdapter(_BaseHTTPBatchAdapter):
    """50%-off Gemini Batch API adapter matching ``google_api`` / ``google_wire``."""

    provider = "google"
    default_base_url = _GEMINI_DEFAULT_BASE_URL

    def _resolve_key(self) -> str:
        return _resolve_gemini_key(
            explicit_key=self.api_key, api_key_env=self.api_key_env
        )

    def _build_batch_body(
        self, assistant: Assistant, items: list[BatchItem], *, model: str
    ) -> dict[str, Any]:
        from django_ergo.conversation.engines import google_wire as wire

        clean_model = model.removeprefix("models/")
        schema = _assistant_schema(assistant)
        tool_name = getattr(assistant, "output_tool_name", "submit_output")
        system_prompt = getattr(assistant, "instructions", "")
        max_tokens = getattr(assistant, "max_tokens", None)
        thinking_level = getattr(assistant, "thinking_level", None)
        thinking_budget = getattr(assistant, "thinking_budget", None)

        tools = None
        force_tool = None
        if schema is not None:
            tools = [
                {
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "description": f"Return structured {assistant.output.__name__}",
                        "parameters": schema,
                    },
                }
            ]
            force_tool = tool_name

        requests_list: list[dict[str, Any]] = []
        for item in items:
            req_body = wire.build_request(
                [{"role": "user", "content": _assistant_message_text(item)}],
                model=clean_model,
                tools=tools,
                max_tokens=max_tokens,
                thinking_level=thinking_level,
                thinking_budget=thinking_budget,
                force_tool=force_tool,
                system=system_prompt,
            )
            requests_list.append(
                {
                    "request": req_body,
                    "metadata": {"key": item.item_id},
                }
            )

        return {
            "batch": {
                "display_name": f"{getattr(assistant, 'kind', 'assistant')}-batch",
                "input_config": {
                    "requests": {"requests": requests_list},
                },
            }
        }

    def _parse_status_payload(
        self, data: Mapping[str, Any], *, fallback_id: str = ""
    ) -> BatchStatus:
        meta = _optional_mapping(data, "metadata", provider=self.provider)
        meta_state = _optional_str(meta.get("state"), provider=self.provider)
        top_state = _optional_str(data.get("state"), provider=self.provider)
        raw_state = meta_state or top_state
        done = data.get("done")
        if done is not None and not isinstance(done, bool):
            msg = f"{self.provider} batch status response returned invalid field type"
            raise ProviderBatchError(msg, provider=self.provider) from None
        err = data.get("error")
        if err is not None and not isinstance(err, Mapping):
            msg = (
                f"{self.provider} batch status response returned invalid nested object"
            )
            raise ProviderBatchError(msg, provider=self.provider) from None
        if not raw_state and done is True:
            raw_state = (
                "BATCH_STATE_FAILED" if err is not None else "BATCH_STATE_SUCCEEDED"
            )
        mapped = _GEMINI_STATE_MAP.get(raw_state, BatchState.PENDING)
        if "batchStats" in meta and meta["batchStats"] is not None:
            stats = _optional_mapping(meta, "batchStats", provider=self.provider)
        else:
            stats = _optional_mapping(data, "batchStats", provider=self.provider)
        total = _parse_nonnegative_count(
            stats.get("requestCount"), provider=self.provider
        )
        completed = _parse_nonnegative_count(
            stats.get("successfulRequestCount"), provider=self.provider
        )
        failed = _parse_nonnegative_count(
            stats.get("failedRequestCount"), provider=self.provider
        )
        pending = _parse_nonnegative_count(
            stats.get("pendingRequestCount"),
            provider=self.provider,
            default=max(0, total - completed - failed),
        )
        name = _optional_str(data.get("name"), provider=self.provider)
        return BatchStatus(
            batch_id=name or fallback_id,
            provider=self.provider,
            status=mapped,
            raw_status=raw_state,
            total_count=total,
            completed_count=completed,
            failed_count=failed,
            pending_count=pending,
            raw=MappingProxyType(dict(data)),
        )

    def _parse_response_items(
        self,
        assistant: Assistant,
        model: str,
        entries: list[dict[str, Any]],
        items: list[BatchItem] | None,
        *,
        allow_positional: bool = False,
    ) -> BatchRunResult:
        from django_ergo.conversation.engines import google_wire as wire

        tool_name = getattr(assistant, "output_tool_name", "submit_output")
        index_by_id = (
            {item.item_id: idx for idx, item in enumerate(items)}
            if items is not None
            else {}
        )
        parsed_keys: list[tuple[bool, str]] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                msg = "Provider output contains a non-object response entry"
                raise ProviderBatchError(msg, provider=self.provider)
            parsed_keys.append(_gemini_entry_key(entry))

        use_positional = (
            allow_positional
            and items is not None
            and len(entries) == len(items)
            and len(entries) > 0
            and all(not has_key for has_key, _ in parsed_keys)
        )

        results: list[BatchItemResult] = []
        for pos, (entry, (_has_key, explicit_key)) in enumerate(
            zip(entries, parsed_keys, strict=True)
        ):
            item_id = (
                items[pos].item_id
                if use_positional and items is not None
                else explicit_key
            )
            idx = index_by_id.get(item_id, pos)

            err_obj = entry.get("error")
            if err_obj is not None:
                results.append(
                    BatchItemResult(
                        item_id=item_id,
                        index=idx,
                        ok=False,
                        status="failed",
                        error="Provider batch item failed",
                        error_type="ProviderItemError",
                    )
                )
                continue

            resp_data = _optional_mapping(
                entry, "response", provider=self.provider, what="output response"
            )
            metadata = resp_data.get("usageMetadata")
            _validate_gemini_usage(metadata, provider=self.provider)
            usage_raw = wire.usage_parts(metadata)
            inp = _parse_nonnegative_count(
                usage_raw.get("input_tokens"),
                provider=self.provider,
                what="output response",
            )
            out = _parse_nonnegative_count(
                usage_raw.get("output_tokens"),
                provider=self.provider,
                what="output response",
            )
            cache_read = _parse_nonnegative_count(
                usage_raw.get("cache_read_input_tokens"),
                provider=self.provider,
                what="output response",
            )
            reasoning = _parse_nonnegative_count(
                usage_raw.get("reasoning_tokens"),
                provider=self.provider,
                what="output response",
            )
            cost_usd = _price_batch_item(
                model,
                input_tokens=inp,
                output_tokens=out,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=cache_read,
                discount=self.batch_discount,
            )
            try:
                reply = wire.parse_response(resp_data)
                raw_payload: Any = None
                for call in reply.calls:
                    if call.get("name") == tool_name or raw_payload is None:
                        raw_payload = call.get("input")
                        if call.get("name") == tool_name:
                            break
                parsed = _parse_structured_output(assistant, raw_payload, reply.text)
                results.append(
                    BatchItemResult(
                        item_id=item_id,
                        index=idx,
                        ok=True,
                        status="completed",
                        parsed=parsed,
                        result=resp_data,
                        input_tokens=inp,
                        output_tokens=out,
                        cache_read_input_tokens=cache_read,
                        reasoning_tokens=reasoning,
                        cost_usd=cost_usd,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                results.append(
                    BatchItemResult(
                        item_id=item_id,
                        index=idx,
                        ok=False,
                        status="validation_error",
                        result=resp_data,
                        error="Provider output validation failed",
                        error_type=type(exc).__name__,
                        input_tokens=inp,
                        output_tokens=out,
                        cache_read_input_tokens=cache_read,
                        reasoning_tokens=reasoning,
                        cost_usd=cost_usd,
                    )
                )
        return _reconcile_results(results, items, self.provider)

    def submit_batch(  # noqa: PLR0913
        self,
        assistant: Assistant,
        items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
        *,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        user: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> BatchSubmission:
        normalized = normalize_batch_items(items)
        if not normalized:
            msg = "items must be non-empty for provider batch submission"
            raise ValueError(msg)
        _check_zero_cash_before_submit(self.provider)
        key = self._resolve_key()
        base = self._validated_base_url()
        _, resolved_model = _assistant_model_and_provider(
            assistant, model=model, default_provider=self.provider
        )
        resolved_model = (resolved_model or "gemini-3.5-flash-lite").removeprefix(
            "models/"
        )
        meta = dict(metadata or {})
        body = self._build_batch_body(assistant, normalized, model=resolved_model)
        hook, spend_ctx = self._begin_spend_sync(
            assistant,
            model=resolved_model,
            item_count=len(normalized),
            spend_hook=spend_hook,
            user=user,
            metadata=meta,
        )
        url = (
            f"{base}/{_GEMINI_API_VERSION}/models/"
            f"{quote(resolved_model, safe='')}:batchGenerateContent"
        )
        headers = {"x-goog-api-key": key, "content-type": "application/json"}
        try:
            resp = self._sync_request(
                "POST",
                url,
                is_submit=True,
                model=resolved_model,
                headers=headers,
                json=body,
            )
            data = resp.json()
        except Exception as exc:
            self._finish_submit_error_sync(hook, spend_ctx, exc)
            raise

        status_obj = self._parse_status_payload(data)
        return BatchSubmission(
            batch_id=status_obj.batch_id,
            provider=self.provider,
            model=resolved_model,
            item_count=len(normalized),
            item_ids=tuple(item.item_id for item in normalized),
            raw_status=status_obj.raw_status,
            reservation=spend_ctx.reservation,
            metadata=MappingProxyType(meta),
        )

    async def asubmit_batch(  # noqa: PLR0913
        self,
        assistant: Assistant,
        items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
        *,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        user: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> BatchSubmission:
        normalized = normalize_batch_items(items)
        if not normalized:
            msg = "items must be non-empty for provider batch submission"
            raise ValueError(msg)
        _check_zero_cash_before_submit(self.provider)
        key = self._resolve_key()
        base = self._validated_base_url()
        _, resolved_model = _assistant_model_and_provider(
            assistant, model=model, default_provider=self.provider
        )
        resolved_model = (resolved_model or "gemini-3.5-flash-lite").removeprefix(
            "models/"
        )
        meta = dict(metadata or {})
        body = self._build_batch_body(assistant, normalized, model=resolved_model)
        hook, spend_ctx = await self._begin_spend_async(
            assistant,
            model=resolved_model,
            item_count=len(normalized),
            spend_hook=spend_hook,
            user=user,
            metadata=meta,
        )
        url = (
            f"{base}/{_GEMINI_API_VERSION}/models/"
            f"{quote(resolved_model, safe='')}:batchGenerateContent"
        )
        headers = {"x-goog-api-key": key, "content-type": "application/json"}
        try:
            resp = await self._async_request(
                "POST",
                url,
                is_submit=True,
                model=resolved_model,
                headers=headers,
                json=body,
            )
            data = resp.json()
        except Exception as exc:
            await self._finish_submit_error_async(hook, spend_ctx, exc)
            raise

        status_obj = self._parse_status_payload(data)
        return BatchSubmission(
            batch_id=status_obj.batch_id,
            provider=self.provider,
            model=resolved_model,
            item_count=len(normalized),
            item_ids=tuple(item.item_id for item in normalized),
            raw_status=status_obj.raw_status,
            reservation=spend_ctx.reservation,
            metadata=MappingProxyType(meta),
        )

    def poll_batch(self, batch_id: str) -> BatchStatus:
        key = self._resolve_key()
        base = self._validated_base_url()
        path = _gemini_batch_path(batch_id)
        resp = self._sync_request(
            "GET",
            f"{base}/{_GEMINI_API_VERSION}/{path}",
            headers={"x-goog-api-key": key},
        )
        return self._parse_status_payload(
            self._parse_json_object(resp), fallback_id=batch_id
        )

    async def apoll_batch(self, batch_id: str) -> BatchStatus:
        key = self._resolve_key()
        base = self._validated_base_url()
        path = _gemini_batch_path(batch_id)
        resp = await self._async_request(
            "GET",
            f"{base}/{_GEMINI_API_VERSION}/{path}",
            headers={"x-goog-api-key": key},
        )
        return self._parse_status_payload(
            self._parse_json_object(resp), fallback_id=batch_id
        )

    def collect_results(  # noqa: PLR0913
        self,
        batch_id: str,
        assistant: Assistant,
        *,
        items: Sequence[Any] | Mapping[str, Any] | None = None,
        submission: BatchSubmission | None = None,
        status: BatchStatus | None = None,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        reservation: Any = None,
        user: Any = None,
        record_costs: bool = False,
        cost_actor: Any = None,
        cost_owner: Any = None,
        cost_system: bool = False,
        operation_key: str = "",
        reserved_usd: Decimal | None = None,
    ) -> BatchRunResult:
        key = self._resolve_key()
        _gemini_batch_path(batch_id)
        base = self._validated_base_url()
        current_status = status if status is not None else self.poll_batch(batch_id)
        _require_terminal(current_status, batch_id, self.provider, submission)
        _, resolved_model = _assistant_model_and_provider(
            assistant,
            model=model or (submission.model if submission else None),
            default_provider=self.provider,
        )
        raw_data = current_status.raw
        entries = _gemini_inline_responses(raw_data)
        from_inline = bool(entries)
        if not entries and (file_ref := _gemini_responses_file(raw_data)):
            if not _SAFE_GEMINI_FILE_RE.fullmatch(file_ref):
                msg = "Invalid provider output file reference"
                raise ProviderBatchError(msg, provider=self.provider)
            file_path = "/".join(
                quote(seg, safe="") for seg in file_ref.lstrip("/").split("/")
            )
            dl_resp = self._sync_request(
                "GET",
                f"{base}/download/{_GEMINI_API_VERSION}/{file_path}:download?alt=media",
                headers={"x-goog-api-key": key},
            )
            entries = _parse_jsonl(dl_resp.text)
            from_inline = False

        normalized = _expected_items(items, submission)
        result = self._parse_response_items(
            assistant,
            resolved_model,
            entries,
            normalized,
            allow_positional=from_inline and current_status.is_completed,
        )
        result = _execution_result(result, current_status)
        effective_res = (
            reservation
            if reservation is not None
            else (submission.reservation if submission is not None else None)
        )
        return self._finalize_collect_sync(
            result,
            batch_id=batch_id,
            assistant=assistant,
            model=resolved_model,
            spend_hook=spend_hook,
            reservation=effective_res,
            user=user,
            record_costs=record_costs,
            cost_actor=cost_actor,
            cost_owner=cost_owner,
            cost_system=cost_system,
            operation_key=operation_key,
            reserved_usd=reserved_usd,
        )

    async def acollect_results(  # noqa: PLR0913
        self,
        batch_id: str,
        assistant: Assistant,
        *,
        items: Sequence[Any] | Mapping[str, Any] | None = None,
        submission: BatchSubmission | None = None,
        status: BatchStatus | None = None,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        reservation: Any = None,
        user: Any = None,
        record_costs: bool = False,
        cost_actor: Any = None,
        cost_owner: Any = None,
        cost_system: bool = False,
        operation_key: str = "",
        reserved_usd: Decimal | None = None,
    ) -> BatchRunResult:
        key = self._resolve_key()
        _gemini_batch_path(batch_id)
        base = self._validated_base_url()
        current_status = (
            status if status is not None else await self.apoll_batch(batch_id)
        )
        _require_terminal(current_status, batch_id, self.provider, submission)
        _, resolved_model = _assistant_model_and_provider(
            assistant,
            model=model or (submission.model if submission else None),
            default_provider=self.provider,
        )
        raw_data = current_status.raw
        entries = _gemini_inline_responses(raw_data)
        from_inline = bool(entries)
        if not entries and (file_ref := _gemini_responses_file(raw_data)):
            if not _SAFE_GEMINI_FILE_RE.fullmatch(file_ref):
                msg = "Invalid provider output file reference"
                raise ProviderBatchError(msg, provider=self.provider)
            file_path = "/".join(
                quote(seg, safe="") for seg in file_ref.lstrip("/").split("/")
            )
            dl_resp = await self._async_request(
                "GET",
                f"{base}/download/{_GEMINI_API_VERSION}/{file_path}:download?alt=media",
                headers={"x-goog-api-key": key},
            )
            entries = _parse_jsonl(dl_resp.text)
            from_inline = False

        normalized = _expected_items(items, submission)
        result = self._parse_response_items(
            assistant,
            resolved_model,
            entries,
            normalized,
            allow_positional=from_inline and current_status.is_completed,
        )
        result = _execution_result(result, current_status)
        effective_res = (
            reservation
            if reservation is not None
            else (submission.reservation if submission is not None else None)
        )
        return await self._finalize_collect_async(
            result,
            batch_id=batch_id,
            assistant=assistant,
            model=resolved_model,
            spend_hook=spend_hook,
            reservation=effective_res,
            user=user,
            record_costs=record_costs,
            cost_actor=cost_actor,
            cost_owner=cost_owner,
            cost_system=cost_system,
            operation_key=operation_key,
            reserved_usd=reserved_usd,
        )


# ---------------------------------------------------------------------------
# FakeBatchClient (Deterministic 100% offline test double)
# ---------------------------------------------------------------------------


@dataclass
class _FakeBatchRecord:
    batch_id: str
    assistant: Any
    model: str
    items: list[BatchItem]
    polls_remaining: int
    reservation: Any
    terminal_state: BatchState
    metadata: dict[str, Any]


class FakeBatchClient(_BaseHTTPBatchAdapter):
    """In-memory deterministic test double implementing ``ProviderBatchClient``."""

    provider = "fake"
    default_base_url = "https://fake.batch.invalid"

    def __init__(  # noqa: PLR0913
        self,
        *,
        responses: Mapping[str, Any] | None = None,
        handler: Callable[[Any, BatchItem], Any] | None = None,
        default_response: Any = None,
        polls_before_complete: int = 0,
        terminal_state: BatchState = BatchState.COMPLETED,
        fail_submit_error: BaseException | None = None,
        enforce_zero_cash: bool = False,
        per_item_tokens: tuple[int, int, int, int] = (100, 20, 0, 50),
        model: str = "gemini-3.5-flash-lite",
        settlement_store: Any = None,
    ):
        super().__init__(
            settlement_store=(
                settlement_store
                if settlement_store is not None
                else _InMemorySettlementStore()
            )
        )
        self.responses = dict(responses or {})
        self.handler = handler
        self.default_response = default_response
        self.polls_before_complete = max(0, int(polls_before_complete))
        self.terminal_state = terminal_state
        self.fail_submit_error = fail_submit_error
        self.enforce_zero_cash = bool(enforce_zero_cash)
        self.per_item_tokens = per_item_tokens
        self.default_model = model
        self._batches: dict[str, _FakeBatchRecord] = {}
        self.submissions: list[BatchSubmission] = []
        self.poll_calls: list[str] = []

    def _record_submission(
        self,
        *,
        assistant: Assistant,
        normalized: list[BatchItem],
        resolved_model: str,
        reservation: Any,
        meta: dict[str, Any],
    ) -> BatchSubmission:
        batch_id = f"fakebatch_{uuid.uuid4().hex[:12]}"
        self._batches[batch_id] = _FakeBatchRecord(
            batch_id=batch_id,
            assistant=assistant,
            model=resolved_model,
            items=normalized,
            polls_remaining=self.polls_before_complete,
            reservation=reservation,
            terminal_state=self.terminal_state,
            metadata=meta,
        )
        submission = BatchSubmission(
            batch_id=batch_id,
            provider=self.provider,
            model=resolved_model,
            item_count=len(normalized),
            item_ids=tuple(item.item_id for item in normalized),
            raw_status="pending" if self.polls_before_complete > 0 else "completed",
            reservation=reservation,
            metadata=MappingProxyType(meta),
        )
        self.submissions.append(submission)
        return submission

    def submit_batch(  # noqa: PLR0913
        self,
        assistant: Assistant,
        items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
        *,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        user: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> BatchSubmission:
        normalized = normalize_batch_items(items)
        if not normalized:
            msg = "items must be non-empty for batch submission"
            raise ValueError(msg)
        if self.enforce_zero_cash:
            _check_zero_cash_before_submit(self.provider)

        _, resolved_model = _assistant_model_and_provider(
            assistant, model=model, default_provider=self.provider
        )
        resolved_model = resolved_model or self.default_model
        meta = dict(metadata or {})
        hook, spend_ctx = self._begin_spend_sync(
            assistant,
            model=resolved_model,
            item_count=len(normalized),
            spend_hook=spend_hook,
            user=user,
            metadata=meta,
        )
        if self.fail_submit_error is not None:
            msg = "Fake provider batch submission failed"
            error = (
                UncertainTransportError(msg, provider=self.provider)
                if isinstance(self.fail_submit_error, UncertainTransportError)
                else ProviderBatchError(msg, provider=self.provider)
            )
            self._finish_submit_error_sync(hook, spend_ctx, error)
            raise error from None

        return self._record_submission(
            assistant=assistant,
            normalized=normalized,
            resolved_model=resolved_model,
            reservation=spend_ctx.reservation,
            meta=meta,
        )

    async def asubmit_batch(  # noqa: PLR0913
        self,
        assistant: Assistant,
        items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
        *,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        user: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> BatchSubmission:
        normalized = normalize_batch_items(items)
        if not normalized:
            msg = "items must be non-empty for batch submission"
            raise ValueError(msg)
        if self.enforce_zero_cash:
            _check_zero_cash_before_submit(self.provider)

        _, resolved_model = _assistant_model_and_provider(
            assistant, model=model, default_provider=self.provider
        )
        resolved_model = resolved_model or self.default_model
        meta = dict(metadata or {})
        hook, spend_ctx = await self._begin_spend_async(
            assistant,
            model=resolved_model,
            item_count=len(normalized),
            spend_hook=spend_hook,
            user=user,
            metadata=meta,
        )
        if self.fail_submit_error is not None:
            msg = "Fake provider batch submission failed"
            error = (
                UncertainTransportError(msg, provider=self.provider)
                if isinstance(self.fail_submit_error, UncertainTransportError)
                else ProviderBatchError(msg, provider=self.provider)
            )
            await self._finish_submit_error_async(hook, spend_ctx, error)
            raise error from None

        return self._record_submission(
            assistant=assistant,
            normalized=normalized,
            resolved_model=resolved_model,
            reservation=spend_ctx.reservation,
            meta=meta,
        )

    def poll_batch(self, batch_id: str) -> BatchStatus:
        self.poll_calls.append(batch_id)
        record = self._batches.get(batch_id)
        if record is None:
            msg = "Unknown fake batch ID"
            raise ProviderBatchError(msg, provider=self.provider, status_code=404)

        total = len(record.items)
        if record.polls_remaining > 0:
            record.polls_remaining -= 1
            state = (
                BatchState.PENDING
                if record.polls_remaining > 0
                else BatchState.IN_PROGRESS
            )
            return BatchStatus(
                batch_id=batch_id,
                provider=self.provider,
                status=state,
                raw_status=state.value,
                total_count=total,
                pending_count=total,
            )

        return BatchStatus(
            batch_id=batch_id,
            provider=self.provider,
            status=record.terminal_state,
            raw_status=record.terminal_state.value,
            total_count=total,
            completed_count=total
            if record.terminal_state == BatchState.COMPLETED
            else 0,
            failed_count=0 if record.terminal_state == BatchState.COMPLETED else total,
            pending_count=0,
        )

    async def apoll_batch(self, batch_id: str) -> BatchStatus:
        return self.poll_batch(batch_id)

    def collect_results(  # noqa: PLR0913, C901, PLR0912
        self,
        batch_id: str,
        assistant: Assistant,
        *,
        items: Sequence[Any] | Mapping[str, Any] | None = None,
        submission: BatchSubmission | None = None,
        status: BatchStatus | None = None,
        model: str | None = None,
        spend_hook: SpendHook | None = None,
        reservation: Any = None,
        user: Any = None,
        record_costs: bool = False,
        cost_actor: Any = None,
        cost_owner: Any = None,
        cost_system: bool = False,
        operation_key: str = "",
        reserved_usd: Decimal | None = None,
        _defer_finalize: bool = False,
    ) -> BatchRunResult:
        record = self._batches.get(batch_id)
        if record is None:
            msg = "Unknown fake batch ID"
            raise ProviderBatchError(msg, provider=self.provider, status_code=404)

        current_status = status if status is not None else self.poll_batch(batch_id)
        _require_terminal(current_status, batch_id, self.provider, submission)
        if submission is not None:
            _expected_items(items, submission)
        if set(self.responses) - {item.item_id for item in record.items}:
            msg = "Provider output contains an unknown item ID"
            raise ProviderBatchError(msg)
        active_items = (
            normalize_batch_items(items) if items is not None else record.items
        )
        if [item.item_id for item in active_items] != [
            item.item_id for item in record.items
        ]:
            msg = "Items disagree with authoritative submission item IDs"
            raise ProviderBatchError(msg)
        resolved_model = model or record.model
        inp, out, cache_write, cache_read = self.per_item_tokens

        results: list[BatchItemResult] = []
        for idx, item in enumerate(active_items):
            if item.item_id not in self.responses and (
                not current_status.is_completed
                or (self.handler is None and self.default_response is None)
            ):
                continue
            cost_usd = _price_batch_item(
                resolved_model,
                input_tokens=inp,
                output_tokens=out,
                cache_creation_input_tokens=cache_write,
                cache_read_input_tokens=cache_read,
                discount=self.batch_discount,
            )
            if self.handler is not None:
                try:
                    raw = self.handler(assistant, item)
                except Exception as exc:  # noqa: BLE001
                    raw = exc
            elif item.item_id in self.responses:
                raw = self.responses[item.item_id]
            else:
                raw = self.default_response

            if isinstance(raw, BaseException):
                results.append(
                    BatchItemResult(
                        item_id=item.item_id,
                        index=idx,
                        ok=False,
                        status="failed",
                        error="Fake provider item failed",
                        error_type=type(raw).__name__,
                        input_tokens=inp,
                        output_tokens=out,
                        cache_creation_input_tokens=cache_write,
                        cache_read_input_tokens=cache_read,
                        cost_usd=cost_usd,
                        metadata=item.metadata,
                    )
                )
                continue
            if isinstance(raw, BatchItemResult):
                results.append(raw)
                continue

            try:
                raw_text = raw if isinstance(raw, str) else ""
                raw_payload = None if isinstance(raw, str) else raw
                parsed = _parse_structured_output(assistant, raw_payload, raw_text)
                results.append(
                    BatchItemResult(
                        item_id=item.item_id,
                        index=idx,
                        ok=True,
                        status="completed",
                        parsed=parsed,
                        result=raw,
                        input_tokens=inp,
                        output_tokens=out,
                        cache_creation_input_tokens=cache_write,
                        cache_read_input_tokens=cache_read,
                        cost_usd=cost_usd,
                        metadata=item.metadata,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                results.append(
                    BatchItemResult(
                        item_id=item.item_id,
                        index=idx,
                        ok=False,
                        status="validation_error"
                        if "ValidationError" in type(exc).__name__
                        else "failed",
                        error="Provider output validation failed",
                        error_type=type(exc).__name__,
                        input_tokens=inp,
                        output_tokens=out,
                        cache_creation_input_tokens=cache_write,
                        cache_read_input_tokens=cache_read,
                        cost_usd=cost_usd,
                        metadata=item.metadata,
                    )
                )

        batch_result = _execution_result(
            _reconcile_results(results, active_items, self.provider), current_status
        )
        effective_res = (
            reservation
            if reservation is not None
            else (
                submission.reservation if submission is not None else record.reservation
            )
        )
        if _defer_finalize:
            return batch_result
        return self._finalize_collect_sync(
            batch_result,
            batch_id=batch_id,
            assistant=assistant,
            model=resolved_model,
            spend_hook=spend_hook,
            reservation=effective_res,
            user=user,
            record_costs=record_costs,
            cost_actor=cost_actor,
            cost_owner=cost_owner,
            cost_system=cost_system,
            operation_key=operation_key,
            reserved_usd=reserved_usd,
        )

    async def acollect_results(
        self,
        batch_id: str,
        assistant: Assistant,
        **kwargs: Any,
    ) -> BatchRunResult:
        result = self.collect_results(
            batch_id, assistant, _defer_finalize=True, **kwargs
        )
        record = self._batches[batch_id]
        submission = kwargs.get("submission")
        reservation = kwargs.get("reservation")
        if reservation is None:
            reservation = (
                submission.reservation if submission is not None else record.reservation
            )
        return await self._finalize_collect_async(
            result,
            batch_id=batch_id,
            assistant=assistant,
            model=kwargs.get("model") or record.model,
            reservation=reservation,
            spend_hook=kwargs.get("spend_hook"),
            user=kwargs.get("user"),
            record_costs=kwargs.get("record_costs", False),
            cost_actor=kwargs.get("cost_actor"),
            cost_owner=kwargs.get("cost_owner"),
            cost_system=kwargs.get("cost_system", False),
            operation_key=kwargs.get("operation_key", ""),
            reserved_usd=kwargs.get("reserved_usd"),
        )


# ---------------------------------------------------------------------------
# Factory / Router
# ---------------------------------------------------------------------------

_PROVIDER_NORMALIZE = {
    "openai": "openai",
    "claude": "claude",
    "anthropic": "claude",
    "google": "google",
    "gemini": "google",
    "fake": "fake",
}


def get_provider_batch_client(
    provider_or_assistant: str | Assistant,
    **kwargs: Any,
) -> ProviderBatchClient:
    """Instantiate the matching ``ProviderBatchClient`` for a provider name or ``Assistant``."""
    if isinstance(provider_or_assistant, str):
        provider_key = _PROVIDER_NORMALIZE.get(provider_or_assistant.strip().lower())
    else:
        provider_name, _ = _assistant_model_and_provider(provider_or_assistant)
        provider_key = _PROVIDER_NORMALIZE.get(provider_name.strip().lower())

    if provider_key == "openai":
        return OpenAIBatchAdapter(**kwargs)
    if provider_key == "claude":
        return AnthropicBatchAdapter(**kwargs)
    if provider_key == "google":
        return GeminiBatchAdapter(**kwargs)
    if provider_key == "fake":
        return FakeBatchClient(**kwargs)
    msg = "Unsupported batch provider; expected openai, claude/anthropic, google/gemini, or fake"
    raise ValueError(msg)


class ProviderBatchRouter:
    """Routes ``submit_batch``, ``poll_batch``, and ``collect_results`` across providers."""

    provider = "router"

    def __init__(
        self,
        adapters: Mapping[str, ProviderBatchClient] | None = None,
        *,
        default_kwargs: Mapping[str, Any] | None = None,
    ):
        self._adapters: dict[str, ProviderBatchClient] = {}
        for k, v in (adapters or {}).items():
            norm = _PROVIDER_NORMALIZE.get(k.strip().lower(), k.strip().lower())
            self._adapters[norm] = v
        self._default_kwargs = dict(default_kwargs or {})
        self._batch_providers: dict[str, str] = {}

    def _resolve_adapter_key(self, provider_or_assistant: str | Assistant) -> str:
        if isinstance(provider_or_assistant, str):
            raw = provider_or_assistant
        else:
            raw, _ = _assistant_model_and_provider(provider_or_assistant)
        return _PROVIDER_NORMALIZE.get(raw.strip().lower(), raw.strip().lower())

    def adapter_for(
        self, provider_or_assistant: str | Assistant
    ) -> ProviderBatchClient:
        key = self._resolve_adapter_key(provider_or_assistant)
        if key not in self._adapters:
            self._adapters[key] = get_provider_batch_client(key, **self._default_kwargs)
        return self._adapters[key]

    def submit_batch(
        self,
        assistant: Assistant,
        items: Sequence[Any] | Mapping[str, Any] | Iterable[Any],
        *,
        provider: str | None = None,
        **kwargs: Any,
    ) -> BatchSubmission:
        target = provider if provider is not None else assistant
        key = self._resolve_adapter_key(target)
        adapter = self.adapter_for(key)
        submission = adapter.submit_batch(assistant, items, **kwargs)
        self._batch_providers[submission.batch_id] = key
        return submission

    def poll_batch(
        self,
        batch_id: str,
        *,
        provider: str | None = None,
        **kwargs: Any,
    ) -> BatchStatus:
        resolved = provider or self._batch_providers.get(batch_id)
        if not resolved:
            msg = "Cannot infer provider for batch ID; pass provider=..."
            raise ValueError(msg)
        return self.adapter_for(resolved).poll_batch(batch_id, **kwargs)

    def collect_results(
        self,
        batch_id: str,
        assistant: Assistant,
        *,
        provider: str | None = None,
        **kwargs: Any,
    ) -> BatchRunResult:
        resolved = provider or self._batch_providers.get(batch_id)
        if not resolved:
            resolved, _ = _assistant_model_and_provider(assistant)
        return self.adapter_for(resolved).collect_results(batch_id, assistant, **kwargs)


# ---------------------------------------------------------------------------
# Celery AsyncTaskContinuation Polling Helper (24h SLA, non-blocking)
# ---------------------------------------------------------------------------


def poll_provider_batch_step(  # noqa: PLR0913
    client: ProviderBatchClient,
    batch_id: str,
    assistant: Assistant,
    *,
    countdown: float = DEFAULT_POLL_COUNTDOWN_SECONDS,
    args: tuple[Any, ...] = (),
    kwargs: Mapping[str, Any] | None = None,
    apply_options: Mapping[str, Any] | None = None,
    dispatch: Callable[[], Any] | None = None,
    poll_kwargs: Mapping[str, Any] | None = None,
    collect_kwargs: Mapping[str, Any] | None = None,
) -> Any:
    """Poll a 24h-SLA provider batch once without blocking a Celery worker.

    - While ``PENDING`` or ``IN_PROGRESS``: lazily returns
      ``AsyncTaskContinuation(countdown=countdown, ...)``.
    - When ``COMPLETED``: collects and returns ``BatchRunResult``.
    - When ``FAILED`` / ``EXPIRED`` / ``CANCELLED``: returns a failed ``BatchRunResult``.
    """
    status = client.poll_batch(batch_id, **dict(poll_kwargs or {}))
    if not status.is_terminal:
        from django_ergo.async_tasks.types import AsyncTaskContinuation

        return AsyncTaskContinuation(
            dispatch=dispatch,
            args=args,
            kwargs=kwargs,
            countdown=countdown,
            apply_options=apply_options,
        )
    return client.collect_results(
        batch_id, assistant, status=status, **dict(collect_kwargs or {})
    )


async def apoll_provider_batch_step(  # noqa: PLR0913
    client: ProviderBatchClient,
    batch_id: str,
    assistant: Assistant,
    *,
    countdown: float = DEFAULT_POLL_COUNTDOWN_SECONDS,
    args: tuple[Any, ...] = (),
    kwargs: Mapping[str, Any] | None = None,
    apply_options: Mapping[str, Any] | None = None,
    dispatch: Callable[[], Any] | None = None,
    poll_kwargs: Mapping[str, Any] | None = None,
    collect_kwargs: Mapping[str, Any] | None = None,
) -> Any:
    """Async counterpart to ``poll_provider_batch_step``."""
    apoll = getattr(client, "apoll_batch", None)
    if callable(apoll):
        status = await apoll(batch_id, **dict(poll_kwargs or {}))
    else:
        status = client.poll_batch(batch_id, **dict(poll_kwargs or {}))

    if not status.is_terminal:
        from django_ergo.async_tasks.types import AsyncTaskContinuation

        return AsyncTaskContinuation(
            dispatch=dispatch,
            args=args,
            kwargs=kwargs,
            countdown=countdown,
            apply_options=apply_options,
        )
    acollect = getattr(client, "acollect_results", None)
    if callable(acollect):
        return await acollect(
            batch_id, assistant, status=status, **dict(collect_kwargs or {})
        )
    return client.collect_results(
        batch_id, assistant, status=status, **dict(collect_kwargs or {})
    )


def run_provider_batch_poll_sync(
    fn: Callable[..., Any], *args: Any, **kwargs: Any
) -> Any:
    """Bridge helper when calling async provider batch methods from sync contexts."""
    return _run_coro_sync(fn, *args, **kwargs)
