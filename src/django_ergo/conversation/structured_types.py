"""Lightweight, dependency-free types shared by ``structured`` and ``assistants``.

This module intentionally avoids importing Django models, ``pgvector``, or any
provider SDK so lightweight consumers (including ``django_ergo.assistants``)
can import these types without pulling in database or vector dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from typing import Literal

AttemptKind = Literal["initial", "transport_retry", "schema_repair"]

# Exception class names that represent post-dispatch transport uncertainty where
# provider execution or billing may already have occurred.
_UNCERTAIN_TRANSPORT_ERROR_NAMES = frozenset(
    {
        "UncertainTransportError",
        "ReadTimeout",
        "ReadError",
        "RemoteProtocolError",
    }
)


@dataclass(frozen=True)
class AttemptTelemetry:
    """Per-LLM-call telemetry distinguishing initial, transport-retry, and schema-repair attempts."""

    attempt_number: int
    kind: AttemptKind
    provider: str = ""
    model: str = ""
    receipt: str | dict[str, Any] | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    thinking_tokens: int = 0
    succeeded: bool = False
    error_type: str = ""
    status_code: int | None = None


class UncertainTransportError(RuntimeError):
    """Transport/request failure where provider execution or billing is uncertain.

    Examples include a read timeout or connection drop after the request was
    dispatched to the provider. Callers and runners MUST enforce zero automatic
    retry (neither transport retry nor schema-repair retry) on this error.
    """

    def __init__(  # noqa: PLR0913
        self,
        message: str = "Transport failure with uncertain provider execution",
        *,
        provider: str = "",
        model: str = "",
        status_code: int | None = None,
        cause: BaseException | None = None,
        attempts: tuple[AttemptTelemetry, ...] = (),
    ):
        super().__init__(message)
        self.provider = provider
        self.model = model
        self.status_code = status_code
        self.cause = cause
        self.attempts: tuple[AttemptTelemetry, ...] = tuple(attempts)


def is_uncertain_transport_error(exc: BaseException | None) -> bool:
    """Return True if ``exc`` (or its explicit ``__cause__`` chain) indicates
    uncertain post-dispatch transport failure."""
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, UncertainTransportError):
            return True
        if any(
            cls.__name__ in _UNCERTAIN_TRANSPORT_ERROR_NAMES
            for cls in type(current).__mro__
        ):
            return True
        seen.add(id(current))
        current = current.__cause__
    return False


def extract_status_code(exc: BaseException | None) -> int | None:
    """Extract an HTTP status code from a provider/SDK/transport exception, if any."""
    if exc is None:
        return None
    for attr in ("status_code", "status"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    response = getattr(exc, "response", None)
    if response is not None:
        val = getattr(response, "status_code", None)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    cause = getattr(exc, "__cause__", None)
    if cause is not None and cause is not exc:
        return extract_status_code(cause)
    return None


@dataclass(frozen=True)
class MediaPart:
    """Native multimodal input part: either raw ``data`` bytes or a ``uri``, plus ``mime_type``."""

    mime_type: str
    data: bytes | None = None
    uri: str | None = None
    filename: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.mime_type, str) or not self.mime_type.strip():
            msg = "MediaPart.mime_type must be a non-empty string"
            raise ValueError(msg)
        object.__setattr__(self, "mime_type", self.mime_type.strip())

        has_data = self.data is not None
        if self.uri is not None:
            if not isinstance(self.uri, str) or not self.uri.strip():
                msg = "MediaPart.uri must be a non-empty string when provided"
                raise ValueError(msg)
            object.__setattr__(self, "uri", self.uri.strip())
        has_uri = self.uri is not None

        if has_data and has_uri:
            msg = "MediaPart must specify either data or uri, not both"
            raise ValueError(msg)
        if not has_data and not has_uri:
            msg = "MediaPart must specify either data or uri"
            raise ValueError(msg)
        if has_data:
            if not isinstance(self.data, bytes | bytearray):
                msg = "MediaPart.data must be bytes"
                raise ValueError(msg)
            if len(self.data) == 0:
                msg = "MediaPart.data must be non-empty bytes"
                raise ValueError(msg)
            if isinstance(self.data, bytearray):
                object.__setattr__(self, "data", bytes(self.data))

    @classmethod
    def from_bytes(
        cls, data: bytes, mime_type: str, *, filename: str = ""
    ) -> MediaPart:
        """Construct a ``MediaPart`` backed by raw bytes."""
        return cls(mime_type=mime_type, data=data, filename=filename)

    @classmethod
    def from_uri(cls, uri: str, mime_type: str, *, filename: str = "") -> MediaPart:
        """Construct a ``MediaPart`` backed by a URI (e.g. ``gs://...`` or ``https://...``)."""
        return cls(mime_type=mime_type, uri=uri, filename=filename)


def validate_thinking_budget(value: Any) -> int:
    """Validate ``thinking_budget`` as a non-negative int (explicit ``0`` allowed; ``bool`` rejected)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        msg = "thinking_budget must be a non-negative integer (0 disables thinking)"
        raise ValueError(msg)
    return value


def validate_thinking_level(value: Any) -> str:
    """Validate ``thinking_level`` as a non-empty string."""
    if not isinstance(value, str) or not value.strip():
        msg = "thinking_level must be a non-empty string"
        raise ValueError(msg)
    return value.strip()
