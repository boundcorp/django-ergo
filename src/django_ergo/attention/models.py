from __future__ import annotations

import uuid
from typing import Any

from django.db import models
from django.db.models import Q
from django.utils import timezone

from django_ergo.attention.types import TERMINAL_STATUSES
from django_ergo.attention.types import URGENCY_ORDER
from django_ergo.attention.types import VALID_STATUSES
from django_ergo.attention.types import AttentionError
from django_ergo.attention.types import AttentionKind
from django_ergo.attention.types import AttentionPayloadHashError
from django_ergo.attention.types import AttentionStateError
from django_ergo.attention.types import AttentionValidationError
from django_ergo.attention.types import compute_payload_hash
from django_ergo.attention.types import verify_payload_hash

__all__ = [
    "TERMINAL_STATUSES",
    "URGENCY_ORDER",
    "VALID_STATUSES",
    "AttentionError",
    "AttentionItem",
    "AttentionKind",
    "AttentionPayloadHashError",
    "AttentionStage",
    "AttentionStateError",
    "AttentionStatus",
    "AttentionUrgency",
    "AttentionValidationError",
    "compute_payload_hash",
    "verify_payload_hash",
]


class AttentionStage(models.TextChoices):
    ADVISORY = "advisory", "Advisory"
    BLOCKING = "blocking", "Blocking"


class AttentionUrgency(models.TextChoices):
    LOW = "low", "Low"
    NORMAL = "normal", "Normal"
    HIGH = "high", "High"
    CRITICAL = "critical", "Critical"


class AttentionStatus(models.TextChoices):
    OPEN = "open", "Open"
    RESOLVED = "resolved", "Resolved"
    DISMISSED = "dismissed", "Dismissed"
    EXPIRED = "expired", "Expired"
    SUPERSEDED = "superseded", "Superseded"


class AttentionItem(models.Model):
    """A structured attention item bound polymorphically to a host subject."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    subject_type = models.CharField(max_length=120, db_index=True)
    subject_id = models.CharField(max_length=255, db_index=True)
    scope = models.CharField(max_length=255, blank=True, default="", db_index=True)
    idempotency_key = models.CharField(max_length=255, blank=True, default="")
    # Free-form string: standard values are in AttentionKind, custom kinds allowed.
    kind = models.CharField(
        max_length=100, default=AttentionKind.DECISION, db_index=True
    )
    stage = models.CharField(
        max_length=20,
        choices=AttentionStage.choices,
        default=AttentionStage.BLOCKING,
        db_index=True,
    )
    urgency = models.CharField(
        max_length=20,
        choices=AttentionUrgency.choices,
        default=AttentionUrgency.NORMAL,
        db_index=True,
    )
    title = models.CharField(max_length=255)
    summary = models.TextField(blank=True, default="")
    choices = models.JSONField(default=list, blank=True)
    context = models.JSONField(default=dict, blank=True)
    payload_hash = models.CharField(max_length=128, blank=True, default="")
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    status = models.CharField(
        max_length=20,
        choices=AttentionStatus.choices,
        default=AttentionStatus.OPEN,
        db_index=True,
    )
    resolved_by = models.CharField(max_length=255, blank=True, default="")
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["subject_type", "subject_id", "idempotency_key"],
                condition=Q(status=AttentionStatus.OPEN) & ~Q(idempotency_key=""),
                name="ergo_attention_open_idempotency",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "scope", "stage"],
                name="ergo_attn_status_scope_stage",
            ),
            models.Index(
                fields=["status", "subject_type", "subject_id"],
                name="ergo_attn_status_subject",
            ),
            models.Index(
                fields=["status", "expires_at"],
                name="ergo_attn_status_expires",
            ),
            models.Index(
                fields=["status", "-created_at"],
                name="ergo_attn_status_created",
            ),
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._original_status = self.status

    def __str__(self) -> str:
        return (
            f"[{self.stage}/{self.urgency}] {self.title} "
            f"({self.subject_type}:{self.subject_id} - {self.status})"
        )

    def save(self, *args, **kwargs):
        if self.status not in VALID_STATUSES:
            msg = f"Invalid attention status: {self.status!r}"
            raise AttentionStateError(msg)
        if not self._state.adding and self._original_status != self.status:
            if (
                self._original_status != AttentionStatus.OPEN
                or self.status not in TERMINAL_STATUSES
            ):
                msg = (
                    f"Cannot transition attention item {self.pk} from "
                    f"{self._original_status!r} to {self.status!r}"
                )
                raise AttentionStateError(msg)
        super().save(*args, **kwargs)
        self._original_status = self.status

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "status" in field_names:
            instance._original_status = values[field_names.index("status")]  # noqa: SLF001
        return instance

    def is_expired(self, now=None) -> bool:
        """Return whether this item has an expiration timestamp at or before ``now``."""
        if self.expires_at is None:
            return False
        return self.expires_at <= (now or timezone.now())

    def transition_to(
        self,
        new_status: str,
        *,
        resolved_by: str = "",
        resolution_payload: dict[str, Any] | None = None,
        resolved_at=None,
    ) -> None:
        """Transition an open item to a terminal state, validating invariants."""
        if new_status not in TERMINAL_STATUSES:
            msg = f"Invalid terminal attention status: {new_status!r}"
            raise AttentionStateError(msg)
        if self.status != AttentionStatus.OPEN:
            msg = (
                f"Cannot transition attention item {self.pk} from "
                f"{self.status!r} to {new_status!r}"
            )
            raise AttentionStateError(msg)
        self.status = new_status
        self.resolved_by = resolved_by
        self.resolved_at = resolved_at or timezone.now()
        if resolution_payload is not None:
            self.resolution_payload = resolution_payload

    def to_dict(self) -> dict[str, Any]:
        """Serialize this item into a JSON-compatible dictionary."""
        return {
            "id": str(self.id),
            "subject_type": self.subject_type,
            "subject_id": self.subject_id,
            "scope": self.scope,
            "idempotency_key": self.idempotency_key,
            "kind": self.kind,
            "stage": self.stage,
            "urgency": self.urgency,
            "title": self.title,
            "summary": self.summary,
            "choices": list(self.choices or []),
            "context": dict(self.context or {}),
            "payload_hash": self.payload_hash,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "status": self.status,
            "resolved_by": self.resolved_by,
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            "resolution_payload": dict(self.resolution_payload or {}),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
