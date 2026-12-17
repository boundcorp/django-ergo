"""Durable conversation, turn and message records for embedded chatbots.

These tables are host-neutral: tenant and owner are opaque strings the host
supplies, there is no foreign key to a user model, and nothing here stores a
credential. Only a *reference* to a host-registered engine is persisted.
"""

import uuid

from django.db import models
from django.db.models import Q


class TurnStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    RUNNING = "running", "Running"
    STOP_REQUESTED = "stop_requested", "Stop requested"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"
    STOPPED = "stopped", "Stopped"


ACTIVE_STATUSES = (
    TurnStatus.QUEUED,
    TurnStatus.RUNNING,
    TurnStatus.STOP_REQUESTED,
)
TERMINAL_STATUSES = (TurnStatus.COMPLETED, TurnStatus.FAILED, TurnStatus.STOPPED)


class EmbedConversation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.CharField(max_length=128, db_index=True)
    owner = models.CharField(max_length=128)
    # A key of the host's engine allowlist. Never a credential or kwargs.
    engine_ref = models.CharField(max_length=64)
    # Opaque host-supplied pointer, e.g. a legacy ConversationSession id.
    runtime_ref = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["tenant", "owner", "-created_at"])]


class EmbedTurn(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        EmbedConversation, on_delete=models.CASCADE, related_name="turns"
    )
    seq = models.PositiveIntegerField()
    # Client-chosen; a repeat submit with the same key returns the same turn.
    idempotency_key = models.CharField(max_length=128, blank=True, default="")
    status = models.CharField(
        max_length=16, choices=TurnStatus.choices, default=TurnStatus.QUEUED
    )
    attempts = models.PositiveIntegerField(default=0)
    claimed_by = models.CharField(max_length=128, blank=True, default="")
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    # Fixed code plus a generic message: never exception text.
    error_code = models.CharField(max_length=32, blank=True, default="")
    error_message = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "seq"], name="ergo_embed_turn_seq"
            ),
            models.UniqueConstraint(
                fields=["conversation", "idempotency_key"],
                condition=~Q(idempotency_key=""),
                name="ergo_embed_turn_idempotency",
            ),
            # One non-terminal turn per conversation: turns run in order and a
            # racing second submit is rejected by the database.
            models.UniqueConstraint(
                fields=["conversation"],
                condition=Q(status__in=["queued", "running", "stop_requested"]),
                name="ergo_embed_one_active_turn",
            ),
        ]
        indexes = [models.Index(fields=["status", "lease_expires_at"])]


class MessageRole(models.TextChoices):
    USER = "user", "User"
    ASSISTANT = "assistant", "Assistant"


class EmbedMessage(models.Model):
    # The auto id is the history cursor: strictly increasing within a table.
    id = models.BigAutoField(primary_key=True)
    conversation = models.ForeignKey(
        EmbedConversation, on_delete=models.CASCADE, related_name="messages"
    )
    turn = models.ForeignKey(
        EmbedTurn, on_delete=models.CASCADE, related_name="messages"
    )
    role = models.CharField(max_length=16, choices=MessageRole.choices)
    text = models.TextField()
    # An assistant reply cut short by a stop.
    partial = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["turn", "role"], name="ergo_embed_message_once"
            )
        ]
        indexes = [models.Index(fields=["conversation", "id"])]
