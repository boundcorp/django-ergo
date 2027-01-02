"""Strict fail-closed HTTP client and offline fake for Gemini Decisions API."""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import time
import unicodedata
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
from typing import Any
from urllib.parse import quote
from urllib.parse import urlsplit

from asgiref.sync import sync_to_async

try:
    import httpx
except ImportError:  # pragma: no cover - optional decisions HTTP transport
    httpx = None  # type: ignore[assignment]

try:
    import idna
except ImportError:  # pragma: no cover - optional decisions HTTP transport
    idna = None  # type: ignore[assignment]

from django_ergo.conversation.inference_policy import assert_public_endpoint
from django_ergo.decisions.constants import DECISIONS_ALLOWED_HOST
from django_ergo.decisions.constants import DECISIONS_ALLOWED_PATH
from django_ergo.decisions.constants import DECISIONS_API_URL
from django_ergo.decisions.constants import DECISIONS_PRICE_PER_MILLION_INPUT_TOKENS_USD
from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
from django_ergo.decisions.constants import DEFAULT_TIMEOUT_SECONDS
from django_ergo.decisions.types import BinaryAnswer
from django_ergo.decisions.types import BinaryQuestion
from django_ergo.decisions.types import ChoiceAnswer
from django_ergo.decisions.types import ChoiceQuestion
from django_ergo.decisions.types import DecisionAnswer
from django_ergo.decisions.types import DecisionErrorCode
from django_ergo.decisions.types import DecisionInput
from django_ergo.decisions.types import DecisionQuestion
from django_ergo.decisions.types import DecisionResult
from django_ergo.decisions.types import ScoreAnswer
from django_ergo.decisions.types import ScoreQuestion
from django_ergo.decisions.types import compute_rubric_hash
from django_ergo.decisions.types import is_finite_float
from django_ergo.decisions.types import serialize_decision_input
from django_ergo.decisions.types import validate_and_serialize_questions
from django_ergo.pricing import exact_price
from django_ergo.pricing import price_for

_HTTPS_PORT = 443
_HTTP_OK_MIN = 200
_HTTP_OK_MAX = 300
_HTTP_BAD_REQUEST = 400
_HTTP_UNAUTHORIZED = 401
_HTTP_FORBIDDEN = 403
_HTTP_REQUEST_TIMEOUT = 408
_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_CLIENT_ERROR_MAX = 500
_CONTROL_OR_SPACE_MAX = 0x20
_DEL_CHAR = 0x7F
_SCORE_EPSILON = 1e-6
_MAX_ERROR_MESSAGE_CHARS = 1000

_SAFETY_MARKERS = frozenset(
    {
        "safety",
        "prohibited_content",
        "blocklist",
        "image_safety",
        "content_blocked",
        "recitation",
        "unsafe",
        "harm_category",
    }
)

_FLAT_MODALITY_KEYS = {
    "text_input_tokens": "text",
    "image_input_tokens": "image",
    "audio_input_tokens": "audio",
    "video_input_tokens": "video",
    "document_input_tokens": "document",
}


_SyncBaseTransport = httpx.BaseTransport if httpx is not None else object
_AsyncBaseTransport = httpx.AsyncBaseTransport if httpx is not None else object


def _require_decisions_http() -> None:
    if httpx is None or idna is None:
        msg = (
            "GeminiDecision2Client requires optional dependencies 'httpx' and 'idna'; "
            "install 'django-ergo[decisions]'."
        )
        raise ImportError(msg)


class _NonClosingTransport(_SyncBaseTransport):
    """Wraps a caller-supplied sync transport so ``httpx.Client.close()`` keeps it open."""

    def __init__(self, inner: httpx.BaseTransport):
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self._inner.handle_request(request)

    def close(self) -> None:
        return None


class _NonClosingAsyncTransport(_AsyncBaseTransport):
    """Wraps a caller-supplied async transport so ``AsyncClient.aclose()`` keeps it open."""

    def __init__(self, inner: httpx.AsyncBaseTransport):
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        return None


def _validate_default_endpoint(parsed, port: int | None) -> None:
    if parsed.scheme.lower() != "https":
        msg = "Decisions API endpoint must use HTTPS"
        raise ValueError(msg)
    host = (parsed.hostname or "").lower()
    if host != DECISIONS_ALLOWED_HOST:
        msg = (
            f"Decisions API endpoint host must be {DECISIONS_ALLOWED_HOST!r} "
            f"(got {host!r})"
        )
        raise ValueError(msg)
    if port not in (None, _HTTPS_PORT):
        msg = f"Decisions API endpoint port must be 443 (got {port})"
        raise ValueError(msg)
    if parsed.path != DECISIONS_ALLOWED_PATH:
        msg = (
            f"Decisions API endpoint path must be {DECISIONS_ALLOWED_PATH!r} "
            f"(got {parsed.path!r})"
        )
        raise ValueError(msg)


def validate_decisions_endpoint(  # noqa: C901, PLR0912, PLR0915 -- ordered fail-closed URL checks
    endpoint: str, *, allow_custom_endpoint: bool = False
) -> str:
    """Validate the Decisions API endpoint URL (fail closed)."""
    _require_decisions_http()
    if not isinstance(endpoint, str) or not endpoint:
        msg = "Decisions API endpoint must be a non-empty URL string"
        raise ValueError(msg)
    if any(
        ch.isspace()
        or ord(ch) <= _CONTROL_OR_SPACE_MAX
        or ord(ch) == _DEL_CHAR
        or unicodedata.category(ch).startswith("C")
        for ch in endpoint
    ):
        msg = "Decisions API endpoint must not contain whitespace or control characters"
        raise ValueError(msg)

    if "?" in endpoint or "#" in endpoint:
        msg = "Decisions API endpoint must not contain a query string or fragment"
        raise ValueError(msg)
    try:
        url = httpx.URL(endpoint)
        host = url.host
        if ":" not in host:
            host = idna.encode(host, uts46=True).decode("ascii").lower()
        url = url.copy_with(host=host)
    except (httpx.InvalidURL, ValueError, idna.IDNAError) as exc:
        msg = "Decisions API endpoint has an invalid host or port"
        raise ValueError(msg) from exc
    if not host:
        msg = "Decisions API endpoint must include a host"
        raise ValueError(msg)
    if url.userinfo or "@" in urlsplit(endpoint).netloc:
        msg = "Decisions API endpoint must not contain userinfo credentials"
        raise ValueError(msg)
    if url.scheme != "https":
        msg = "Decisions API endpoint must use HTTPS"
        raise ValueError(msg)
    normalized = str(url)
    assert_public_endpoint(normalized, what="GeminiDecision2Client")
    if not allow_custom_endpoint:
        _validate_default_endpoint(urlsplit(normalized), url.port)
        return normalized
    if host.rstrip(".") == "localhost" or host.rstrip(".").endswith(".localhost"):
        msg = "Custom Decisions API endpoint must use a public host"
        raise ValueError(msg)
    bare = host.rstrip(".").strip("[]")
    try:
        address = ipaddress.ip_address(bare)
    except ValueError:
        address = None
        try:
            socket.inet_aton(bare)
        except OSError:
            pass
        else:
            msg = "Custom Decisions API endpoint must use canonical IP addresses"
            raise ValueError(msg) from None
    if address is not None and (
        not address.is_global or address.is_multicast or address.is_reserved
    ):
        msg = "Custom Decisions API endpoint must use a public IP address"
        raise ValueError(msg)
    return normalized


def resolve_decisions_api_key(
    *,
    api_key: str | None = None,
    credential_resolver: Callable[[], str] | None = None,
) -> str:
    """Resolve at send time, with strict host-selected environment isolation."""
    if api_key is not None:
        return str(api_key).strip()
    cfg = {}
    from django.conf import settings

    if settings.configured:
        cfg = getattr(settings, "DJANGO_ERGO", None) or {}
    isolated_env = str(cfg.get("GEMINI_API_KEY_ENV") or "").strip()
    if isolated_env:
        return os.environ.get(isolated_env, "").strip()
    if credential_resolver is not None:
        return str(credential_resolver() or "").strip()
    if configured := str(cfg.get("DECISIONS_API_KEY") or "").strip():
        return configured
    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        if val := os.environ.get(env_name, "").strip():
            return val
    return ""


def redact_secret(text: str, secret: str) -> str:
    """Remove any occurrence of ``secret`` (raw or URL-encoded) from error text."""
    if not text:
        return ""
    cleaned = text
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
        encoded = quote(secret, safe="")
        if encoded and encoded != secret:
            cleaned = cleaned.replace(encoded, "[REDACTED]")
    return cleaned[:_MAX_ERROR_MESSAGE_CHARS]


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _first_int_field(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> int | None:
    for field_name in keys:
        if field_name in mapping:
            candidate = _non_negative_int(mapping.get(field_name))
            if candidate is not None:
                return candidate
    return None


_TOKEN_FIELD_NAMES = ("tokens", "token_count", "tokenCount", "count")


def _extract_modality_dict(raw: Any) -> dict[str, int]:
    """Extract modality -> non-negative token counts from list or dict wire shapes."""
    out: dict[str, int] = {}
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            modality = str(item.get("modality") or "").strip().lower()
            tokens = _first_int_field(item, _TOKEN_FIELD_NAMES)
            if modality and tokens is not None:
                out[modality] = out.get(modality, 0) + tokens
    elif isinstance(raw, Mapping):
        for key, value in raw.items():
            modality = str(key or "").strip().lower()
            if not modality:
                continue
            tokens = _non_negative_int(value)
            if tokens is None and isinstance(value, Mapping):
                tokens = _first_int_field(value, _TOKEN_FIELD_NAMES)
            if tokens is not None:
                out[modality] = out.get(modality, 0) + tokens
    return out


def _valid_modality_counts(raw):
    if isinstance(raw, Mapping):
        if any(not str(key).strip() for key in raw):
            return False
        values = raw.values()
    elif isinstance(raw, list):
        if any(
            not isinstance(item, Mapping)
            or not isinstance(item.get("modality"), str)
            or not item["modality"].strip()
            for item in raw
        ):
            return False
        values = raw
    else:
        return False
    for value in values:
        if isinstance(value, Mapping):
            counts = [
                v
                for k, v in value.items()
                if k in _TOKEN_FIELD_NAMES or "token" in k.lower()
            ]
            if (
                not any(key in value for key in _TOKEN_FIELD_NAMES)
                or any(_non_negative_int(v) is None for v in counts)
                or len(set(counts)) != 1
            ):
                return False
        elif _non_negative_int(value) is None:
            return False
    return True


def extract_usage(payload: Mapping[str, Any]) -> tuple[int | None, dict[str, int], int]:  # noqa: C901, PLR0912, PLR0911
    """Extract ``(input_tokens, input_tokens_by_modality, output_tokens)`` without double-counting."""
    usage = payload.get("usage")
    if not isinstance(usage, Mapping):
        usage = payload.get("usageMetadata")
    if not isinstance(usage, Mapping):
        return None, {}, 0

    structured_keys = (
        "input_tokens_by_modality",
        "prompt_tokens_details",
        "promptTokensDetails",
    )
    detail_keys = structured_keys + (
        "candidatesTokensDetails",
        "candidates_tokens_details",
        "cacheTokensDetails",
        "cache_tokens_details",
        "toolUsePromptTokensDetails",
        "tool_use_prompt_tokens_details",
        "output_tokens_by_modality",
    )
    for key, value in usage.items():
        if key in detail_keys:
            if not _valid_modality_counts(value):
                return None, {}, 0
        elif (
            "token" in key.lower() or key in _TOKEN_FIELD_NAMES
        ) and _non_negative_int(value) is None:
            return None, {}, 0
    for aliases in (
        (
            "total_input_tokens",
            "input_tokens",
            "prompt_token_count",
            "promptTokenCount",
        ),
        (
            "total_output_tokens",
            "output_tokens",
            "candidates_token_count",
            "candidatesTokenCount",
        ),
    ):
        if len({usage[key] for key in aliases if key in usage}) > 1:
            return None, {}, 0
    by_modality: dict[str, int] = {}
    structured = [
        _extract_modality_dict(usage[key]) for key in structured_keys if key in usage
    ]
    if structured:
        by_modality = structured[0]
        if any(source != by_modality for source in structured[1:]):
            return None, {}, 0
    for flat_key, modality in _FLAT_MODALITY_KEYS.items():
        if flat_key in usage:
            count = usage[flat_key]
            if modality in by_modality and by_modality[modality] != count:
                return None, {}, 0
            by_modality[modality] = count

    input_tokens = _first_int_field(
        usage,
        (
            "total_input_tokens",
            "input_tokens",
            "prompt_token_count",
            "promptTokenCount",
        ),
    )
    if input_tokens is None and by_modality:
        input_tokens = sum(by_modality.values())

    output_tokens = (
        _first_int_field(
            usage,
            (
                "total_output_tokens",
                "output_tokens",
                "candidates_token_count",
                "candidatesTokenCount",
            ),
        )
        or 0
    )
    if (
        input_tokens is None
        or input_tokens <= 0
        or input_tokens < sum(by_modality.values())
    ):
        return None, {}, 0
    return input_tokens, by_modality, output_tokens


def estimate_decision_cost(
    model: str,
    input_tokens: int | None,
    *,
    output_tokens: int = 0,
    cached_input_tokens: int = 0,
) -> Decimal | None:
    """Compute exact USD cost for a Decisions API call via ``django_ergo.pricing``."""
    if input_tokens is None or input_tokens < 0:
        return None
    if model.startswith("accounts/fireworks/"):
        exact = exact_price("fireworks", model)
        if (
            exact is None
            or cached_input_tokens < 0
            or cached_input_tokens > input_tokens
            or output_tokens < 0
        ):
            return None
        return (
            (input_tokens - cached_input_tokens) * exact.input
            + cached_input_tokens * exact.cached
            + output_tokens * exact.output
        ) / Decimal(1_000_000)
    exact = exact_price("google", model)
    price = price_for(model)
    if exact is not None:
        rate = exact.input
    elif price is not None:
        rate = Decimal(str(price.input))
    elif model == DEFAULT_DECISIONS_MODEL or model.startswith(DEFAULT_DECISIONS_MODEL):
        rate = DECISIONS_PRICE_PER_MILLION_INPUT_TOKENS_USD
    else:
        return None
    return (Decimal(input_tokens) * rate) / Decimal(1_000_000)


def _contains_safety_marker(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _SAFETY_MARKERS)


def _collect_error_markers(err: Any, feedback: Any) -> tuple[str, list[str]]:
    markers: list[str] = []
    message = ""
    if isinstance(err, Mapping):
        markers.extend(
            str(err[k]) for k in ("code", "status", "reason") if err.get(k) is not None
        )
        msg_val = err.get("message")
        if isinstance(msg_val, str) and msg_val.strip():
            message = msg_val.strip()
    elif isinstance(err, str) and err.strip():
        message = err.strip()
        markers.append(message)
    if isinstance(feedback, Mapping):
        for field_name in ("block_reason", "blockReason", "block_reason_message"):
            val = feedback.get(field_name)
            if val is not None:
                markers.append(str(val))
                message = message or str(val)
    return message, markers


def _extract_error_detail(body: Any, fallback: str) -> tuple[str, bool]:
    """Return ``(message, is_safety_blocked)`` from an HTTP error payload."""
    if isinstance(body, Mapping):
        feedback = body.get("prompt_feedback") or body.get("promptFeedback")
        message, markers = _collect_error_markers(body.get("error"), feedback)
        is_safety = any(_contains_safety_marker(m) for m in markers) or (
            bool(message) and _contains_safety_marker(message)
        )
        return message or fallback, is_safety
    text = str(body or "").strip()
    return text or fallback, _contains_safety_marker(text)


def _classify_http_error(
    status_code: int, raw_text: str, secret: str
) -> tuple[DecisionErrorCode, str]:
    try:
        parsed_body: Any = json.loads(raw_text) if raw_text else {}
    except ValueError:
        parsed_body = raw_text
    fallback = f"HTTP {status_code} from Decisions API"
    detail, is_safety = _extract_error_detail(parsed_body, fallback)
    message = redact_secret(detail, secret)

    if status_code in (_HTTP_UNAUTHORIZED, _HTTP_FORBIDDEN):
        return DecisionErrorCode.AUTH_ERROR, message
    if status_code == _HTTP_TOO_MANY_REQUESTS:
        return DecisionErrorCode.RATE_LIMITED, message
    if status_code in (_HTTP_REQUEST_TIMEOUT, 504):
        return DecisionErrorCode.TIMEOUT, message
    if _HTTP_BAD_REQUEST <= status_code < _HTTP_CLIENT_ERROR_MAX:
        if is_safety:
            return DecisionErrorCode.SAFETY_BLOCKED, message
        return DecisionErrorCode.INVALID_REQUEST, message
    return DecisionErrorCode.UPSTREAM_ERROR, message


def _parse_optional_confidence(raw: Mapping[str, Any], key: str) -> float | None:
    if "confidence" not in raw or raw["confidence"] is None:
        return None
    val = raw["confidence"]
    if not is_finite_float(val) or not 0.0 <= float(val) <= 1.0:
        msg = f"Answer {key!r} has invalid confidence {val!r}"
        raise ValueError(msg)
    return float(val)


def _parse_probabilities(
    raw_probs: Any, key: str, *, expected_keys: set[str] | None = None
) -> dict[str, float]:
    if not isinstance(raw_probs, Mapping) or not raw_probs:
        msg = f"Answer {key!r} is missing a non-empty probabilities map"
        raise ValueError(msg)
    probs: dict[str, float] = {}
    for option, value in raw_probs.items():
        if not isinstance(option, str):
            msg = f"Answer {key!r} has non-string probability key {option!r}"
            raise TypeError(msg)
        if not is_finite_float(value) or not 0.0 <= float(value) <= 1.0:
            msg = (
                f"Answer {key!r} has out-of-range probability for {option!r}: {value!r}"
            )
            raise ValueError(msg)
        probs[option] = float(value)
    if expected_keys is not None and set(probs.keys()) != expected_keys:
        msg = f"Answer {key!r} probabilities keys do not match question criteria"
        raise ValueError(msg)
    return probs


def _parse_binary_answer(
    key: str, raw: Mapping[str, Any], confidence: float | None
) -> BinaryAnswer:
    raw_type = raw.get("type")
    if raw_type is not None and raw_type != "noul":
        msg = f"Answer {key!r} expected type 'noul', got {raw_type!r}"
        raise ValueError(msg)
    noul = raw.get("noul")
    if not is_finite_float(noul) or not 0.0 <= float(noul) <= 1.0:
        msg = f"Answer {key!r} has invalid noul probability {noul!r}"
        raise ValueError(msg)
    return BinaryAnswer(noul=float(noul), confidence=confidence)


def _parse_choice_answer(
    key: str,
    question: ChoiceQuestion,
    raw: Mapping[str, Any],
    confidence: float | None,
) -> ChoiceAnswer:
    raw_type = raw.get("type")
    if raw_type is not None and raw_type != "choice":
        msg = f"Answer {key!r} expected type 'choice', got {raw_type!r}"
        raise ValueError(msg)
    choice = raw.get("choice")
    expected_options = set(question.criteria.keys())
    if not isinstance(choice, str) or choice not in expected_options:
        msg = f"Answer {key!r} returned unknown choice {choice!r}"
        raise ValueError(msg)
    probs = _parse_probabilities(
        raw.get("probabilities"), key, expected_keys=expected_options
    )
    return ChoiceAnswer(choice=choice, probabilities=probs, confidence=confidence)


def _parse_score_answer(
    key: str,
    question: ScoreQuestion,
    raw: Mapping[str, Any],
    confidence: float | None,
) -> ScoreAnswer:
    raw_type = raw.get("type")
    if raw_type is not None and raw_type != "score":
        msg = f"Answer {key!r} expected type 'score', got {raw_type!r}"
        raise ValueError(msg)
    level_count = len(question.criteria)
    raw_score = raw.get("score")
    max_score = float(level_count - 1)
    if not is_finite_float(raw_score):
        msg = f"Answer {key!r} has non-finite score {raw_score!r}"
        raise ValueError(msg)
    score_val = float(raw_score)
    if score_val < -_SCORE_EPSILON or score_val > max_score + _SCORE_EPSILON:
        msg = (
            f"Answer {key!r} score {score_val} is outside valid range "
            f"[0.0, {max_score}]"
        )
        raise ValueError(msg)
    score_val = min(max(score_val, 0.0), max_score)
    probs = _parse_probabilities(raw.get("probabilities"), key)
    if len(probs) != level_count:
        msg = (
            f"Answer {key!r} returned {len(probs)} probability entries "
            f"for {level_count} rubric levels"
        )
        raise ValueError(msg)
    legend = raw.get("legend")
    if legend is not None and not isinstance(legend, Mapping):
        msg = f"Answer {key!r} legend must be a mapping when present"
        raise ValueError(msg)
    return ScoreAnswer(
        score=score_val,
        probabilities=probs,
        level_count=level_count,
        legend=dict(legend) if isinstance(legend, Mapping) else None,
        confidence=confidence,
    )


def _parse_answer(key: str, question: DecisionQuestion, raw: Any) -> DecisionAnswer:
    if not isinstance(raw, Mapping):
        msg = f"Answer {key!r} must be a JSON object"
        raise TypeError(msg)
    confidence = _parse_optional_confidence(raw, key)
    if isinstance(question, BinaryQuestion):
        return _parse_binary_answer(key, raw, confidence)
    if isinstance(question, ChoiceQuestion):
        return _parse_choice_answer(key, question, raw, confidence)
    if isinstance(question, ScoreQuestion):
        return _parse_score_answer(key, question, raw, confidence)
    msg = f"Unsupported question type for {key!r}"
    raise ValueError(msg)


def _parse_response_payload(  # noqa: PLR0913
    payload: Any,
    questions: Mapping[str, DecisionQuestion],
    *,
    model: str,
    rubric_hash: str,
    latency_ms: int,
    http_status: int,
) -> DecisionResult:
    if not isinstance(payload, Mapping):
        return DecisionResult(
            ok=False,
            model=model,
            rubric_hash=rubric_hash,
            latency_ms=latency_ms,
            error_code=DecisionErrorCode.MALFORMED_RESPONSE,
            error_message="Decisions API returned a non-object JSON payload",
            http_status=http_status,
        )

    input_tokens, by_modality, output_tokens = extract_usage(payload)
    cost = estimate_decision_cost(model, input_tokens)

    feedback = payload.get("prompt_feedback") or payload.get("promptFeedback")
    raw_answers = payload.get("answers")
    if isinstance(feedback, Mapping) and (
        feedback.get("block_reason") or feedback.get("blockReason")
    ):
        reason = str(
            feedback.get("block_reason_message")
            or feedback.get("block_reason")
            or feedback.get("blockReason")
        )
        return DecisionResult(
            ok=False,
            model=model,
            rubric_hash=rubric_hash,
            input_tokens=input_tokens,
            input_tokens_by_modality=by_modality,
            output_tokens=output_tokens,
            estimated_cost_usd=cost,
            latency_ms=latency_ms,
            error_code=DecisionErrorCode.SAFETY_BLOCKED,
            error_message=reason,
            http_status=http_status,
        )

    if not isinstance(raw_answers, Mapping):
        return DecisionResult(
            ok=False,
            model=model,
            rubric_hash=rubric_hash,
            input_tokens=input_tokens,
            input_tokens_by_modality=by_modality,
            output_tokens=output_tokens,
            estimated_cost_usd=cost,
            latency_ms=latency_ms,
            error_code=DecisionErrorCode.MALFORMED_RESPONSE,
            error_message="Decisions API response is missing an 'answers' object",
            http_status=http_status,
        )

    expected_keys = set(questions.keys())
    actual_keys = set(raw_answers.keys())
    if actual_keys != expected_keys:
        missing = sorted(expected_keys - actual_keys)
        extra = sorted(actual_keys - expected_keys)
        return DecisionResult(
            ok=False,
            model=model,
            rubric_hash=rubric_hash,
            input_tokens=input_tokens,
            input_tokens_by_modality=by_modality,
            output_tokens=output_tokens,
            estimated_cost_usd=cost,
            latency_ms=latency_ms,
            error_code=DecisionErrorCode.MALFORMED_RESPONSE,
            error_message=(
                f"Decisions API answer keys mismatch (missing={missing}, extra={extra})"
            ),
            http_status=http_status,
        )

    parsed_answers: dict[str, DecisionAnswer] = {}
    try:
        for key, question in questions.items():
            parsed_answers[key] = _parse_answer(key, question, raw_answers[key])
    except (ValueError, TypeError) as exc:
        return DecisionResult(
            ok=False,
            model=model,
            rubric_hash=rubric_hash,
            input_tokens=input_tokens,
            input_tokens_by_modality=by_modality,
            output_tokens=output_tokens,
            estimated_cost_usd=cost,
            latency_ms=latency_ms,
            error_code=DecisionErrorCode.MALFORMED_RESPONSE,
            error_message=str(exc),
            http_status=http_status,
        )

    return DecisionResult(
        ok=True,
        model=model,
        rubric_hash=rubric_hash,
        answers=parsed_answers,
        input_tokens=input_tokens,
        input_tokens_by_modality=by_modality,
        output_tokens=output_tokens,
        estimated_cost_usd=cost,
        latency_ms=latency_ms,
        http_status=http_status,
    )


def _dispatch_problem() -> str:
    from django.conf import settings

    from django_ergo.conversation.spend_guard import is_zero_cash_mode

    if is_zero_cash_mode():
        return "zero_cash_mode refuses live Decisions calls"
    if settings.configured:
        from django_ergo.assistants.spend import SpendDeniedError
        from django_ergo.decisions.accounting import assert_dispatch_outside_atomic

        try:
            assert_dispatch_outside_atomic()
        except SpendDeniedError as exc:
            return str(exc)
    return ""


def _assert_no_transport_retries(*roots):
    pending = list(roots)
    seen = set()
    while pending:
        item = pending.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        for name in ("_retries", "retries"):
            retries = getattr(item, name, 0)
            if isinstance(retries, int | float) and retries > 0:
                msg = "Decisions transports must disable automatic retries"
                raise ValueError(msg)
        pending.extend(
            getattr(item, name, None) for name in ("_transport", "_pool", "_inner")
        )
        pending.extend((getattr(item, "_mounts", None) or {}).values())


class GeminiDecision2Client:
    """Strict, fail-closed sync + async HTTP client for Google Decisions API."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        api_key: str | None = None,
        credential_resolver: Callable[[], str] | None = None,
        endpoint: str = DECISIONS_API_URL,
        allow_custom_endpoint: bool = False,
        model: str = DEFAULT_DECISIONS_MODEL,
        account_ref: str = "",
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        http_client: httpx.Client | None = None,
        async_http_client: httpx.AsyncClient | None = None,
        transport: httpx.BaseTransport | None = None,
        async_transport: httpx.AsyncBaseTransport | None = None,
    ):
        _require_decisions_http()
        _assert_no_transport_retries(
            transport, async_transport, http_client, async_http_client
        )
        self.endpoint = validate_decisions_endpoint(
            endpoint, allow_custom_endpoint=allow_custom_endpoint
        )
        if not isinstance(model, str) or not model.strip():
            msg = "model must be a non-empty string"
            raise ValueError(msg)
        if (
            isinstance(timeout_seconds, bool)
            or not is_finite_float(timeout_seconds)
            or float(timeout_seconds) <= 0
        ):
            msg = "timeout_seconds must be a positive finite number"
            raise ValueError(msg)
        self.account_ref = account_ref
        self.model = model.strip()
        self.timeout_seconds = float(timeout_seconds)
        self._api_key = api_key
        self._credential_resolver = credential_resolver
        self._http_client = http_client
        self._async_http_client = async_http_client
        self._transport = (
            _NonClosingTransport(transport) if transport is not None else None
        )
        self._async_transport = (
            _NonClosingAsyncTransport(async_transport)
            if async_transport is not None
            else None
        )

    def __repr__(self) -> str:
        # Never expose API keys in repr or logs.
        return (
            f"<GeminiDecision2Client model={self.model!r} endpoint={self.endpoint!r}>"
        )

    def get_transport_identity(self, *, model: str | None = None) -> str:
        """Credential source identity for MeteredGuard, without key values."""
        from django.conf import settings

        from django_ergo.conversation.transport_identity import identity

        cfg = (
            (getattr(settings, "DJANGO_ERGO", None) or {})
            if settings.configured
            else {}
        )
        key_env = str(cfg.get("GEMINI_API_KEY_ENV") or "").strip()
        inline = self._api_key is not None or (
            not key_env
            and (
                self._credential_resolver is not None
                or bool(cfg.get("DECISIONS_API_KEY"))
            )
        )
        return identity(
            "google",
            "api",
            {"api_key": inline, "base_url": self.endpoint.removesuffix("/decisions")},
            key_env="" if self._api_key is not None else key_env,
            account=self.account_ref,
            model=model or self.model,
        )

    def _prepare(
        self,
        input_data: DecisionInput,
        questions: Mapping[str, DecisionQuestion],
        *,
        model: str | None,
        timeout_seconds: float | None,
    ) -> tuple[str, str, float, dict[str, Any] | None, str, DecisionResult | None]:
        effective_model = (self.model if model is None else str(model)).strip()
        if not effective_model:
            return (
                self.model,
                "",
                self.timeout_seconds,
                None,
                "",
                DecisionResult(
                    ok=False,
                    model=self.model,
                    rubric_hash="",
                    error_code=DecisionErrorCode.INVALID_INPUT,
                    error_message="model must be a non-empty string",
                ),
            )

        effective_timeout = (
            self.timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        if (
            isinstance(effective_timeout, bool)
            or not is_finite_float(effective_timeout)
            or float(effective_timeout) <= 0
        ):
            return (
                effective_model,
                "",
                self.timeout_seconds,
                None,
                "",
                DecisionResult(
                    ok=False,
                    model=effective_model,
                    rubric_hash="",
                    error_code=DecisionErrorCode.INVALID_INPUT,
                    error_message="timeout_seconds must be a positive finite number",
                ),
            )

        try:
            serialized_questions = validate_and_serialize_questions(questions)
            rubric_hash = compute_rubric_hash(questions, model=effective_model)
            serialized_input = serialize_decision_input(input_data)
        except (ValueError, TypeError) as exc:
            return (
                effective_model,
                "",
                float(effective_timeout),
                None,
                "",
                DecisionResult(
                    ok=False,
                    model=effective_model,
                    rubric_hash="",
                    error_code=DecisionErrorCode.INVALID_INPUT,
                    error_message=str(exc)[:_MAX_ERROR_MESSAGE_CHARS],
                ),
            )

        secret = resolve_decisions_api_key(
            api_key=self._api_key,
            credential_resolver=self._credential_resolver,
        )
        if not secret:
            return (
                effective_model,
                rubric_hash,
                float(effective_timeout),
                None,
                "",
                DecisionResult(
                    ok=False,
                    model=effective_model,
                    rubric_hash=rubric_hash,
                    error_code=DecisionErrorCode.MISSING_CREDENTIALS,
                    error_message=(
                        "Missing Decisions credentials: configure the selected GEMINI_API_KEY_ENV "
                        "variable, or DECISIONS_API_KEY / GEMINI_API_KEY / GOOGLE_API_KEY when isolation is unset"
                    ),
                ),
            )

        body = {
            "model": effective_model,
            "input": serialized_input,
            "questions": serialized_questions,
        }
        return (
            effective_model,
            rubric_hash,
            float(effective_timeout),
            body,
            secret,
            None,
        )

    def _handle_response(  # noqa: PLR0913
        self,
        response: httpx.Response,
        questions: Mapping[str, DecisionQuestion],
        *,
        model: str,
        rubric_hash: str,
        latency_ms: int,
        secret: str,
    ) -> DecisionResult:
        status = response.status_code
        raw_text = response.text
        if not (_HTTP_OK_MIN <= status < _HTTP_OK_MAX):
            code, msg = _classify_http_error(status, raw_text, secret)
            return DecisionResult(
                ok=False,
                model=model,
                rubric_hash=rubric_hash,
                latency_ms=latency_ms,
                error_code=code,
                error_message=msg,
                http_status=status,
            )
        try:
            payload = response.json()
        except ValueError:
            return DecisionResult(
                ok=False,
                model=model,
                rubric_hash=rubric_hash,
                latency_ms=latency_ms,
                error_code=DecisionErrorCode.MALFORMED_RESPONSE,
                error_message="Decisions API returned invalid JSON",
                http_status=status,
            )
        result = _parse_response_payload(
            payload,
            questions,
            model=model,
            rubric_hash=rubric_hash,
            latency_ms=latency_ms,
            http_status=status,
        )
        return replace(
            result, error_message=redact_secret(result.error_message, secret)
        )

    def decide(
        self,
        input_data: DecisionInput,
        questions: Mapping[str, DecisionQuestion],
        *,
        model: str | None = None,
        timeout_seconds: float | None = None,
    ) -> DecisionResult:
        """Synchronously evaluate ``questions`` against ``input_data``."""
        (
            effective_model,
            rubric_hash,
            effective_timeout,
            body,
            secret,
            early_error,
        ) = self._prepare(
            input_data, questions, model=model, timeout_seconds=timeout_seconds
        )
        if early_error is not None or body is None:
            return early_error  # type: ignore[return-value]

        if problem := _dispatch_problem():
            return DecisionResult(
                ok=False,
                model=effective_model,
                rubric_hash=rubric_hash,
                error_code=DecisionErrorCode.SPEND_DENIED,
                error_message=problem,
            )
        headers = {
            "x-goog-api-key": secret,
            "Content-Type": "application/json",
        }
        started = time.monotonic()
        try:
            if self._http_client is not None:
                response = self._http_client.post(
                    self.endpoint,
                    json=body,
                    headers=headers,
                    timeout=effective_timeout,
                    follow_redirects=False,
                )
            else:
                with httpx.Client(
                    transport=self._transport,
                    timeout=effective_timeout,
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    response = client.post(self.endpoint, json=body, headers=headers)
        except (TimeoutError, httpx.TimeoutException) as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            return DecisionResult(
                ok=False,
                model=effective_model,
                rubric_hash=rubric_hash,
                latency_ms=latency_ms,
                error_code=DecisionErrorCode.TIMEOUT,
                error_message=redact_secret(
                    f"Decisions API request timed out after {effective_timeout:g}s: {exc}",
                    secret,
                ),
            )
        except httpx.HTTPError as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            return DecisionResult(
                ok=False,
                model=effective_model,
                rubric_hash=rubric_hash,
                latency_ms=latency_ms,
                error_code=DecisionErrorCode.TRANSPORT_ERROR,
                error_message=redact_secret(
                    f"Decisions API transport error: {exc}", secret
                ),
            )

        latency_ms = int((time.monotonic() - started) * 1000)
        return self._handle_response(
            response,
            questions,
            model=effective_model,
            rubric_hash=rubric_hash,
            latency_ms=latency_ms,
            secret=secret,
        )

    async def adecide(
        self,
        input_data: DecisionInput,
        questions: Mapping[str, DecisionQuestion],
        *,
        model: str | None = None,
        timeout_seconds: float | None = None,
    ) -> DecisionResult:
        """Asynchronously evaluate ``questions`` against ``input_data``."""
        (
            effective_model,
            rubric_hash,
            effective_timeout,
            body,
            secret,
            early_error,
        ) = self._prepare(
            input_data, questions, model=model, timeout_seconds=timeout_seconds
        )
        if early_error is not None or body is None:
            return early_error  # type: ignore[return-value]

        if problem := await sync_to_async(_dispatch_problem)():
            return DecisionResult(
                ok=False,
                model=effective_model,
                rubric_hash=rubric_hash,
                error_code=DecisionErrorCode.SPEND_DENIED,
                error_message=problem,
            )
        headers = {
            "x-goog-api-key": secret,
            "Content-Type": "application/json",
        }
        started = time.monotonic()
        try:
            if self._async_http_client is not None:
                response = await self._async_http_client.post(
                    self.endpoint,
                    json=body,
                    headers=headers,
                    timeout=effective_timeout,
                    follow_redirects=False,
                )
            else:
                async with httpx.AsyncClient(
                    transport=self._async_transport,
                    timeout=effective_timeout,
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    response = await client.post(
                        self.endpoint, json=body, headers=headers
                    )
        except (TimeoutError, httpx.TimeoutException) as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            return DecisionResult(
                ok=False,
                model=effective_model,
                rubric_hash=rubric_hash,
                latency_ms=latency_ms,
                error_code=DecisionErrorCode.TIMEOUT,
                error_message=redact_secret(
                    f"Decisions API request timed out after {effective_timeout:g}s: {exc}",
                    secret,
                ),
            )
        except httpx.HTTPError as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            return DecisionResult(
                ok=False,
                model=effective_model,
                rubric_hash=rubric_hash,
                latency_ms=latency_ms,
                error_code=DecisionErrorCode.TRANSPORT_ERROR,
                error_message=redact_secret(
                    f"Decisions API transport error: {exc}", secret
                ),
            )

        latency_ms = int((time.monotonic() - started) * 1000)
        return self._handle_response(
            response,
            questions,
            model=effective_model,
            rubric_hash=rubric_hash,
            latency_ms=latency_ms,
            secret=secret,
        )


class FakeDecisionClient:
    """Zero-cost offline fake client for unit tests (sync and async).

    Pass ``answers`` for a static response, ``results`` for a scripted sequence
    of ``DecisionResult``s, ``handler`` for dynamic logic, or ``error_code`` to
    simulate a failure. Every invocation is recorded in ``self.calls``.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        answers: Mapping[str, DecisionAnswer] | None = None,
        results: list[DecisionResult] | None = None,
        handler: Callable[
            [DecisionInput, Mapping[str, DecisionQuestion], str],
            DecisionResult | Mapping[str, DecisionAnswer],
        ]
        | None = None,
        model: str = DEFAULT_DECISIONS_MODEL,
        input_tokens: int = 100,
        input_tokens_by_modality: Mapping[str, int] | None = None,
        latency_ms: int = 1,
        error_code: DecisionErrorCode | None = None,
        error_message: str = "",
        http_status: int | None = 200,
    ):
        self.answers = dict(answers or {})
        self.results = list(results or [])
        self.handler = handler
        self.model = model
        self.input_tokens = input_tokens
        self.input_tokens_by_modality = dict(
            input_tokens_by_modality
            if input_tokens_by_modality is not None
            else {"text": input_tokens}
        )
        self.latency_ms = latency_ms
        self.error_code = error_code
        self.error_message = error_message
        self.http_status = http_status
        self.calls: list[dict[str, Any]] = []

    def _ok_result(
        self,
        model: str,
        rubric_hash: str,
        answers: Mapping[str, DecisionAnswer],
    ) -> DecisionResult:
        return DecisionResult(
            ok=True,
            model=model,
            rubric_hash=rubric_hash,
            answers=dict(answers),
            input_tokens=self.input_tokens,
            input_tokens_by_modality=dict(self.input_tokens_by_modality),
            output_tokens=0,
            estimated_cost_usd=estimate_decision_cost(model, self.input_tokens),
            latency_ms=self.latency_ms,
            http_status=self.http_status,
        )

    def decide(
        self,
        input_data: DecisionInput,
        questions: Mapping[str, DecisionQuestion],
        *,
        model: str | None = None,
        timeout_seconds: float | None = None,
    ) -> DecisionResult:
        effective_model = (self.model if model is None else str(model)).strip()
        try:
            validate_and_serialize_questions(questions)
            rubric_hash = compute_rubric_hash(questions, model=effective_model)
            serialize_decision_input(input_data)
        except (ValueError, TypeError) as exc:
            return DecisionResult(
                ok=False,
                model=effective_model or self.model,
                rubric_hash="",
                error_code=DecisionErrorCode.INVALID_INPUT,
                error_message=str(exc),
            )

        self.calls.append(
            {
                "input_data": input_data,
                "questions": dict(questions),
                "model": effective_model,
                "rubric_hash": rubric_hash,
                "timeout_seconds": timeout_seconds,
            }
        )

        if self.results:
            return self.results.pop(0)
        if self.handler is not None:
            outcome = self.handler(input_data, questions, effective_model)
            return (
                outcome
                if isinstance(outcome, DecisionResult)
                else self._ok_result(effective_model, rubric_hash, outcome)
            )
        if self.error_code is not None:
            return DecisionResult(
                ok=False,
                model=effective_model,
                rubric_hash=rubric_hash,
                latency_ms=self.latency_ms,
                error_code=self.error_code,
                error_message=self.error_message or self.error_code.value,
                http_status=self.http_status,
            )
        if set(self.answers.keys()) != set(questions.keys()):
            return DecisionResult(
                ok=False,
                model=effective_model,
                rubric_hash=rubric_hash,
                latency_ms=self.latency_ms,
                error_code=DecisionErrorCode.MALFORMED_RESPONSE,
                error_message="FakeDecisionClient answers keys do not match questions",
                http_status=self.http_status,
            )
        return self._ok_result(effective_model, rubric_hash, self.answers)

    async def adecide(
        self,
        input_data: DecisionInput,
        questions: Mapping[str, DecisionQuestion],
        *,
        model: str | None = None,
        timeout_seconds: float | None = None,
    ) -> DecisionResult:
        return self.decide(
            input_data,
            questions,
            model=model,
            timeout_seconds=timeout_seconds,
        )


StubDecisionClient = FakeDecisionClient
