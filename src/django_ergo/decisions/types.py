"""Typed question, answer, multimodal input, and result primitives for Decisions API."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING
from typing import Any
from typing import Literal

from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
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

if TYPE_CHECKING:
    import uuid
    from decimal import Decimal

QUESTION_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CONTROL_CODE_MAX = 0x20
_DEL_CODE = 0x7F


def _validate_non_empty_utf8(value: Any, label: str) -> str:
    if not isinstance(value, str):
        msg = f"{label} must be a string"
        raise TypeError(msg)
    if not value.strip():
        msg = f"{label} must be a non-empty string"
        raise ValueError(msg)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        msg = f"{label} must be valid UTF-8"
        raise ValueError(msg) from exc
    return value


def _validate_choice_option_key(key: Any) -> str:
    if not isinstance(key, str):
        msg = "Choice option keys must be strings"
        raise TypeError(msg)
    if not key:
        msg = "Choice option keys must be non-empty"
        raise ValueError(msg)
    if key != key.strip():
        msg = f"Choice option key {key!r} must not have leading or trailing whitespace"
        raise ValueError(msg)
    if len(key) > MAX_CHOICE_OPTION_CHARS:
        msg = f"Choice option key {key!r} exceeds {MAX_CHOICE_OPTION_CHARS} characters"
        raise ValueError(msg)
    for char in key:
        code = ord(char)
        if (
            code < _CONTROL_CODE_MAX
            or code == _DEL_CODE
            or unicodedata.category(char).startswith("C")
        ):
            msg = f"Choice option key {key!r} contains control characters"
            raise ValueError(msg)
    try:
        encoded = key.encode("utf-8")
    except UnicodeEncodeError as exc:
        msg = f"Choice option key {key!r} must be valid UTF-8"
        raise ValueError(msg) from exc
    if len(encoded) > MAX_CHOICE_OPTION_UTF8_BYTES:
        msg = (
            f"Choice option key {key!r} exceeds {MAX_CHOICE_OPTION_UTF8_BYTES} "
            "UTF-8 bytes"
        )
        raise ValueError(msg)
    return key


def _coerce_raw_bytes(data: Any, label: str, max_bytes: int) -> bytes:
    if isinstance(data, memoryview):
        raw = data.tobytes()
    elif isinstance(data, bytes | bytearray):
        raw = bytes(data)
    else:
        msg = f"{label} data must be bytes, bytearray, or memoryview"
        raise TypeError(msg)
    if not raw:
        msg = f"{label} data must be non-empty"
        raise ValueError(msg)
    if len(raw) > max_bytes:
        msg = f"{label} exceeds maximum size of {max_bytes} bytes ({len(raw)} bytes)"
        raise ValueError(msg)
    return raw


def _validate_mime_type(mime_type: Any, valid: frozenset[str], label: str) -> str:
    if not isinstance(mime_type, str):
        msg = f"{label} mime_type must be a string"
        raise TypeError(msg)
    normalized = mime_type.strip().lower()
    if normalized not in valid:
        allowed = ", ".join(sorted(valid))
        msg = f"Unsupported {label} mime_type {mime_type!r} (allowed: {allowed})"
        raise ValueError(msg)
    return normalized


# ---------------------------------------------------------------------------
# Question primitives
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BinaryQuestion:
    """Boolean (``noul``) decision question returning calibrated P(true)."""

    instructions: str
    true_description: str | None = None
    false_description: str | None = None

    def __post_init__(self) -> None:
        _validate_non_empty_utf8(self.instructions, "BinaryQuestion.instructions")
        if self.true_description is not None:
            _validate_non_empty_utf8(
                self.true_description, "BinaryQuestion.true_description"
            )
        if self.false_description is not None:
            _validate_non_empty_utf8(
                self.false_description, "BinaryQuestion.false_description"
            )

    def to_wire(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": "noul",
            "instructions": self.instructions,
        }
        if self.true_description is not None or self.false_description is not None:
            criteria: dict[str, str] = {}
            if self.true_description is not None:
                criteria["true_description"] = self.true_description
            if self.false_description is not None:
                criteria["false_description"] = self.false_description
            payload["criteria"] = criteria
        return payload


NoulQuestion = BinaryQuestion


@dataclass(frozen=True)
class ScoreQuestion:
    """Ordered rubric scoring question with 2..255 level descriptions."""

    instructions: str
    criteria: Sequence[str]

    def __post_init__(self) -> None:
        _validate_non_empty_utf8(self.instructions, "ScoreQuestion.instructions")
        if isinstance(self.criteria, str | bytes | bytearray) or not isinstance(
            self.criteria, Sequence
        ):
            msg = "ScoreQuestion.criteria must be a sequence of strings"
            raise TypeError(msg)
        items = tuple(self.criteria)
        if not MIN_CRITERIA_COUNT <= len(items) <= MAX_CRITERIA_COUNT:
            msg = (
                f"ScoreQuestion.criteria must contain between {MIN_CRITERIA_COUNT} "
                f"and {MAX_CRITERIA_COUNT} levels (got {len(items)})"
            )
            raise ValueError(msg)
        for index, item in enumerate(items):
            _validate_non_empty_utf8(item, f"ScoreQuestion.criteria[{index}]")
        object.__setattr__(self, "criteria", items)

    def to_wire(self) -> dict[str, Any]:
        return {
            "type": "score",
            "instructions": self.instructions,
            "criteria": list(self.criteria),
        }


@dataclass(frozen=True)
class ChoiceQuestion:
    """Single-choice classification question with 2..255 labeled options."""

    instructions: str
    criteria: Mapping[str, str]

    def __post_init__(self) -> None:
        _validate_non_empty_utf8(self.instructions, "ChoiceQuestion.instructions")
        if not isinstance(self.criteria, Mapping):
            msg = "ChoiceQuestion.criteria must be a mapping of option keys to descriptions"
            raise TypeError(msg)
        if not MIN_CRITERIA_COUNT <= len(self.criteria) <= MAX_CRITERIA_COUNT:
            msg = (
                f"ChoiceQuestion.criteria must contain between {MIN_CRITERIA_COUNT} "
                f"and {MAX_CRITERIA_COUNT} options (got {len(self.criteria)})"
            )
            raise ValueError(msg)
        validated: dict[str, str] = {}
        for key, description in self.criteria.items():
            clean_key = _validate_choice_option_key(key)
            clean_desc = _validate_non_empty_utf8(
                description, f"ChoiceQuestion.criteria[{clean_key!r}]"
            )
            validated[clean_key] = clean_desc
        object.__setattr__(self, "criteria", MappingProxyType(validated))

    def to_wire(self) -> dict[str, Any]:
        return {
            "type": "choice",
            "instructions": self.instructions,
            "criteria": dict(self.criteria),
        }


DecisionQuestion = BinaryQuestion | ScoreQuestion | ChoiceQuestion


def validate_and_serialize_questions(
    questions: Mapping[str, DecisionQuestion],
    *,
    enforce_limit: bool = True,
) -> dict[str, dict[str, Any]]:
    """Validate a question mapping and serialize each question to wire format."""
    if not isinstance(questions, Mapping) or not questions:
        msg = "questions must be a non-empty mapping"
        raise ValueError(msg)
    if enforce_limit and len(questions) > MAX_QUESTIONS_PER_REQUEST:
        msg = (
            f"questions exceeds the maximum of {MAX_QUESTIONS_PER_REQUEST} "
            f"questions per request (got {len(questions)})"
        )
        raise ValueError(msg)
    serialized: dict[str, dict[str, Any]] = {}
    for key, question in questions.items():
        if not isinstance(key, str) or not QUESTION_KEY_PATTERN.fullmatch(key):
            msg = (
                f"Invalid question key {key!r}: must match "
                f"{QUESTION_KEY_PATTERN.pattern}"
            )
            raise ValueError(msg)
        if not isinstance(question, BinaryQuestion | ScoreQuestion | ChoiceQuestion):
            msg = (
                f"Question {key!r} must be a BinaryQuestion, ScoreQuestion, "
                f"or ChoiceQuestion (got {type(question).__name__})"
            )
            raise TypeError(msg)
        serialized[key] = question.to_wire()
    return serialized


def compute_rubric_hash(
    questions: Mapping[str, DecisionQuestion],
    *,
    model: str | None = None,
) -> str:
    """Deterministic 64-char SHA-256 hex digest of a decision model + rubric."""
    raw_model = DEFAULT_DECISIONS_MODEL if model is None else model
    effective_model = _validate_non_empty_utf8(raw_model, "model").strip()
    serialized_questions = validate_and_serialize_questions(
        questions, enforce_limit=False
    )
    canonical = json.dumps(
        {"model": effective_model, "questions": serialized_questions},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Answer primitives
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BinaryAnswer:
    """Calibrated boolean (``noul``) decision answer."""

    noul: float
    confidence: float | None = None
    type: Literal["noul"] = "noul"

    @property
    def probability(self) -> float:
        """Calibrated P(true) in [0.0, 1.0]."""
        return self.noul

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type, "noul": self.noul}
        if self.confidence is not None:
            out["confidence"] = self.confidence
        return out


NoulAnswer = BinaryAnswer


@dataclass(frozen=True)
class ChoiceAnswer:
    """Single-choice decision answer with calibrated per-option probabilities."""

    choice: str
    probabilities: dict[str, float]
    confidence: float | None = None
    type: Literal["choice"] = "choice"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": self.type,
            "choice": self.choice,
            "probabilities": dict(self.probabilities),
        }
        if self.confidence is not None:
            out["confidence"] = self.confidence
        return out


@dataclass(frozen=True)
class ScoreAnswer:
    """Rubric score answer with expected 0-based score and per-level distribution."""

    score: float
    probabilities: dict[str, float]
    level_count: int = 0
    legend: dict[str, Any] | None = None
    confidence: float | None = None
    type: Literal["score"] = "score"

    @property
    def _effective_levels(self) -> int:
        if self.level_count > 0:
            return self.level_count
        return len(self.probabilities)

    @property
    def normalized_score(self) -> float:
        """Expected score scaled to [0.0, 1.0] across the rubric levels."""
        levels = self._effective_levels
        if levels <= 1:
            return 0.0
        return self.score / (levels - 1)

    @property
    def top_level_index(self) -> int | None:
        """0-based index of the highest-probability rubric level."""
        if not self.probabilities:
            return None
        indexed: list[tuple[int, float]] = []
        for position, (key, prob) in enumerate(self.probabilities.items()):
            try:
                level_idx = int(key)
            except (TypeError, ValueError):
                level_idx = position
            indexed.append((level_idx, prob))
        # Highest probability wins; ties break deterministically toward lower index.
        best_idx, _ = max(indexed, key=lambda item: (item[1], -item[0]))
        return best_idx

    @property
    def one_based_score(self) -> float:
        """Continuous expected score on a 1..N scale."""
        return self.score + 1.0

    @property
    def one_based_level(self) -> int | None:
        """1-based index of the highest-probability rubric level (1..N)."""
        idx = self.top_level_index
        return None if idx is None else idx + 1

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": self.type,
            "score": self.score,
            "probabilities": dict(self.probabilities),
            "level_count": self._effective_levels,
        }
        if self.legend is not None:
            out["legend"] = dict(self.legend)
        if self.confidence is not None:
            out["confidence"] = self.confidence
        return out


DecisionAnswer = BinaryAnswer | ChoiceAnswer | ScoreAnswer


# ---------------------------------------------------------------------------
# Multimodal input helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DecisionTextInput:
    """Text input block for a Decisions API request."""

    text: str

    def __post_init__(self) -> None:
        _validate_non_empty_utf8(self.text, "DecisionTextInput.text")

    def to_wire_blocks(self) -> list[dict[str, Any]]:
        return [{"type": "text", "text": self.text}]


@dataclass(frozen=True)
class DecisionImageInput:
    """Image input block (raw bytes or strict base64 string) with optional label."""

    data: bytes | bytearray | memoryview | str
    mime_type: str = "image/png"
    resolution: str = "medium"
    label: str | None = None
    _base64_data: str = field(init=False, repr=False, compare=False)
    _byte_size: int = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        mime = _validate_mime_type(
            self.mime_type, VALID_IMAGE_MIME_TYPES, "DecisionImageInput"
        )
        if not isinstance(self.resolution, str) or (
            self.resolution not in VALID_IMAGE_RESOLUTIONS
        ):
            allowed = ", ".join(sorted(VALID_IMAGE_RESOLUTIONS))
            msg = (
                f"Invalid DecisionImageInput.resolution {self.resolution!r} "
                f"(allowed: {allowed})"
            )
            raise ValueError(msg)
        if self.label is not None:
            _validate_non_empty_utf8(self.label, "DecisionImageInput.label")

        if isinstance(self.data, str):
            stripped = self.data.strip()
            if not stripped:
                msg = "DecisionImageInput.data base64 string must be non-empty"
                raise ValueError(msg)
            try:
                decoded = base64.b64decode(stripped.encode("ascii"), validate=True)
            except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
                msg = "DecisionImageInput.data must be valid base64"
                raise ValueError(msg) from exc
            if not decoded:
                msg = "DecisionImageInput.data decoded to empty bytes"
                raise ValueError(msg)
            if len(decoded) > MAX_IMAGE_BYTES:
                msg = (
                    f"DecisionImageInput exceeds maximum size of {MAX_IMAGE_BYTES} "
                    f"bytes ({len(decoded)} bytes)"
                )
                raise ValueError(msg)
            b64 = base64.b64encode(decoded).decode("ascii")
            byte_size = len(decoded)
        else:
            raw = _coerce_raw_bytes(self.data, "DecisionImageInput", MAX_IMAGE_BYTES)
            b64 = base64.b64encode(raw).decode("ascii")
            byte_size = len(raw)

        object.__setattr__(self, "mime_type", mime)
        object.__setattr__(self, "_base64_data", b64)
        object.__setattr__(self, "_byte_size", byte_size)

    @property
    def byte_size(self) -> int:
        return self._byte_size

    def to_wire_blocks(self) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        if self.label is not None:
            blocks.append({"type": "text", "text": self.label})
        blocks.append(
            {
                "type": "image",
                "data": self._base64_data,
                "mime_type": self.mime_type,
                "resolution": self.resolution,
            }
        )
        return blocks


@dataclass(frozen=True)
class DecisionVideoInput:
    """Video input block (raw bytes) with optional text label."""

    data: bytes | bytearray | memoryview
    mime_type: str = "video/mp4"
    label: str | None = None
    _base64_data: str = field(init=False, repr=False, compare=False)
    _byte_size: int = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        mime = _validate_mime_type(
            self.mime_type, VALID_VIDEO_MIME_TYPES, "DecisionVideoInput"
        )
        if self.label is not None:
            _validate_non_empty_utf8(self.label, "DecisionVideoInput.label")
        raw = _coerce_raw_bytes(self.data, "DecisionVideoInput", MAX_VIDEO_BYTES)
        object.__setattr__(self, "mime_type", mime)
        object.__setattr__(self, "_base64_data", base64.b64encode(raw).decode("ascii"))
        object.__setattr__(self, "_byte_size", len(raw))

    @property
    def byte_size(self) -> int:
        return self._byte_size

    def to_wire_blocks(self) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        if self.label is not None:
            blocks.append({"type": "text", "text": self.label})
        blocks.append(
            {
                "type": "video",
                "data": self._base64_data,
                "mime_type": self.mime_type,
            }
        )
        return blocks


@dataclass(frozen=True)
class DecisionAudioInput:
    """Audio input block (raw bytes) with optional text label."""

    data: bytes | bytearray | memoryview
    mime_type: str = "audio/wav"
    label: str | None = None
    _base64_data: str = field(init=False, repr=False, compare=False)
    _byte_size: int = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        mime = _validate_mime_type(
            self.mime_type, VALID_AUDIO_MIME_TYPES, "DecisionAudioInput"
        )
        if self.label is not None:
            _validate_non_empty_utf8(self.label, "DecisionAudioInput.label")
        raw = _coerce_raw_bytes(self.data, "DecisionAudioInput", MAX_AUDIO_BYTES)
        object.__setattr__(self, "mime_type", mime)
        object.__setattr__(self, "_base64_data", base64.b64encode(raw).decode("ascii"))
        object.__setattr__(self, "_byte_size", len(raw))

    @property
    def byte_size(self) -> int:
        return self._byte_size

    def to_wire_blocks(self) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        if self.label is not None:
            blocks.append({"type": "text", "text": self.label})
        blocks.append(
            {
                "type": "audio",
                "data": self._base64_data,
                "mime_type": self.mime_type,
            }
        )
        return blocks


@dataclass(frozen=True)
class DecisionURIInput:
    """Provider-accessible media URI; callers must trust the URI's content stability."""

    uri: str
    mime_type: str
    modality: Literal["image", "video", "audio"] = "image"
    resolution: str = "medium"

    def __post_init__(self) -> None:
        _validate_non_empty_utf8(self.uri, "DecisionURIInput.uri")
        from urllib.parse import urlsplit

        parsed = urlsplit(self.uri)
        if parsed.scheme not in {"https", "gs"}:
            msg = "Media URI must use https or gs"
            raise ValueError(msg)
        if (
            not parsed.netloc
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            msg = "Media URI requires a host and must not contain userinfo credentials"
            raise ValueError(msg)
        allowed = {
            "image": VALID_IMAGE_MIME_TYPES,
            "video": VALID_VIDEO_MIME_TYPES,
            "audio": VALID_AUDIO_MIME_TYPES,
        }
        if self.modality not in allowed:
            msg = "Unknown URI modality"
            raise ValueError(msg)
        object.__setattr__(
            self,
            "mime_type",
            _validate_mime_type(
                self.mime_type, allowed[self.modality], "DecisionURIInput"
            ),
        )
        if self.resolution not in VALID_IMAGE_RESOLUTIONS:
            msg = "Invalid media resolution"
            raise ValueError(msg)

    def to_wire_blocks(self) -> list[dict[str, Any]]:
        block = {"type": self.modality, "uri": self.uri, "mime_type": self.mime_type}
        if self.modality == "image":
            block["resolution"] = self.resolution
        return [block]


DecisionInputBlock = (
    DecisionTextInput
    | DecisionImageInput
    | DecisionVideoInput
    | DecisionAudioInput
    | DecisionURIInput
)
DecisionInput = str | Sequence[DecisionInputBlock]


def serialize_decision_input(input_data: DecisionInput) -> list[dict[str, Any]]:
    """Validate and serialize ``input_data`` into wire content blocks."""
    if isinstance(input_data, str):
        return DecisionTextInput(input_data).to_wire_blocks()
    if isinstance(input_data, bytes | bytearray | memoryview) or not isinstance(
        input_data, Sequence
    ):
        msg = (
            "input_data must be a non-empty string or sequence of decision input blocks"
        )
        raise TypeError(msg)
    if not input_data:
        msg = "input_data sequence must be non-empty"
        raise ValueError(msg)

    blocks: list[dict[str, Any]] = []
    total_image_bytes = 0
    for index, item in enumerate(input_data):
        if isinstance(item, DecisionImageInput):
            total_image_bytes += item.byte_size
            if total_image_bytes > MAX_TOTAL_IMAGE_BYTES:
                msg = (
                    f"Total image payload exceeds {MAX_TOTAL_IMAGE_BYTES} bytes "
                    f"({total_image_bytes} bytes)"
                )
                raise ValueError(msg)
        if not isinstance(
            item,
            DecisionTextInput
            | DecisionImageInput
            | DecisionVideoInput
            | DecisionAudioInput
            | DecisionURIInput,
        ):
            msg = (
                f"input_data[{index}] must be a DecisionTextInput, "
                "DecisionImageInput, DecisionVideoInput, or DecisionAudioInput "
                f"(got {type(item).__name__})"
            )
            raise TypeError(msg)
        blocks.extend(item.to_wire_blocks())
    return blocks


# ---------------------------------------------------------------------------
# Error codes & results
# ---------------------------------------------------------------------------


class DecisionErrorCode(StrEnum):
    MISSING_CREDENTIALS = "missing_credentials"
    INVALID_INPUT = "invalid_input"
    SAFETY_BLOCKED = "safety_blocked"
    AUTH_ERROR = "auth_error"
    RATE_LIMITED = "rate_limited"
    INVALID_REQUEST = "invalid_request"
    UPSTREAM_ERROR = "upstream_error"
    TIMEOUT = "timeout"
    TRANSPORT_ERROR = "transport_error"
    MALFORMED_RESPONSE = "malformed_response"
    SPEND_DENIED = "spend_denied"


@dataclass(frozen=True)
class DecisionResult:
    """Typed result of one Decisions API call (never raises on provider errors)."""

    ok: bool
    model: str
    rubric_hash: str
    answers: Mapping[str, DecisionAnswer] = field(default_factory=dict)
    input_tokens: int | None = None
    input_tokens_by_modality: Mapping[str, int] = field(default_factory=dict)
    output_tokens: int = 0
    estimated_cost_usd: Decimal | None = None
    latency_ms: int = 0
    error_code: DecisionErrorCode | None = None
    error_message: str = ""
    http_status: int | None = None
    call_id: uuid.UUID | None = None
    cost_usd: Decimal | None = None
    reserved_usd: Decimal | None = None
    replayed: bool = False
    request_fingerprint: str = ""
    chunk_results: tuple[DecisionResult, ...] = ()

    @property
    def cached(self) -> bool:
        return self.replayed

    @property
    def modality_tokens(self) -> Mapping[str, int]:
        return self.input_tokens_by_modality

    def get(self, key: str, default: Any = None) -> Any:
        return self.answers.get(key, default)

    def __getitem__(self, key: str) -> DecisionAnswer:
        return self.answers[key]

    def answers_to_json(self) -> dict[str, Any]:
        return {key: answer.to_dict() for key, answer in self.answers.items()}


def is_finite_float(value: Any) -> bool:
    """True when ``value`` is a finite int/float (excluding bool)."""
    return (
        not isinstance(value, bool)
        and isinstance(value, int | float)
        and math.isfinite(value)
    )


def extract_choice_confidence(answer: ChoiceAnswer) -> tuple[float, bool]:
    """Return ``(confidence, is_valid)``, treating non-finite values as invalid ``0.0``."""
    if any(not is_finite_float(v) for v in answer.probabilities.values()):
        return 0.0, False
    if answer.confidence is not None:
        if is_finite_float(answer.confidence):
            return float(answer.confidence), True
        return 0.0, False
    return max((float(v) for v in answer.probabilities.values()), default=0.0), True
