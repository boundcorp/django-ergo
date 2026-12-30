from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any


class AttentionError(ValueError):
    """Base error for invalid attention inbox operations."""


class AttentionStateError(AttentionError):
    """Raised when an AttentionItem lifecycle transition is invalid."""


class AttentionPayloadHashError(AttentionError):
    """Raised when resolution fails payload integrity verification."""


class AttentionValidationError(AttentionError):
    """Raised when a registered resolution validator rejects a resolution."""


class AttentionKind:
    """Standard attention item kinds; custom string kinds are also permitted."""

    APPROVAL = "approval"
    DECISION = "decision"
    REVIEW = "review"
    EXCEPTION = "exception"

    STANDARD = (APPROVAL, DECISION, REVIEW, EXCEPTION)


STAGE_ADVISORY = "advisory"
STAGE_BLOCKING = "blocking"

URGENCY_LOW = "low"
URGENCY_NORMAL = "normal"
URGENCY_HIGH = "high"
URGENCY_CRITICAL = "critical"

URGENCY_ORDER: dict[str, int] = {
    URGENCY_LOW: 0,
    URGENCY_NORMAL: 1,
    URGENCY_HIGH: 2,
    URGENCY_CRITICAL: 3,
}

STATUS_OPEN = "open"
STATUS_RESOLVED = "resolved"
STATUS_DISMISSED = "dismissed"
STATUS_EXPIRED = "expired"
STATUS_SUPERSEDED = "superseded"

TERMINAL_STATUSES: frozenset[str] = frozenset(
    {STATUS_RESOLVED, STATUS_DISMISSED, STATUS_EXPIRED, STATUS_SUPERSEDED}
)
VALID_STATUSES: frozenset[str] = frozenset({STATUS_OPEN, *TERMINAL_STATUSES})


def compute_payload_hash(payload: Any) -> str:
    """Return a canonical SHA-256 hex digest for approval/decision payloads."""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def verify_payload_hash(expected_hash: str, payload: Any) -> bool:
    """Verify ``payload`` against ``expected_hash`` in constant time."""
    if not expected_hash:
        return False
    actual = compute_payload_hash(payload)
    return hmac.compare_digest(expected_hash, actual)
