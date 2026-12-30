"""Backend-neutral call schema shared by standalone and factory persistence."""

import uuid

from django.conf import settings
from django.db import models

from django_ergo.mixins import TimeStampedMixin


class StructuredCallStatus(models.TextChoices):
    IN_PROGRESS = "in_progress", "In progress"
    AWAITING_APPROVAL = "awaiting_approval", "Awaiting approval"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"
    TURN_LIMITED = "turn_limited", "Turn limited"
    STOPPED = "stopped", "Stopped"


class AbstractStructuredCall(TimeStampedMixin):
    """One structured call: a request, a kind, and a validated response.

    A call stands on its own. Its tool loop is kept in ``transcript``
    (engine-native messages) so it can be audited and revised. A call made
    inside a conversation is a turn of that session instead: ``session`` is
    set, the loop lives in the session's messages, and first_sequence and
    last_sequence give its span. Sessions can mix structured calls with
    ordinary chat turns.

    ``parent`` links a revision ("make the title shorter") to the call it
    corrects.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Free-form label for the job ("planner", "summarizer"). A varchar so new
    # kinds don't need migrations.
    kind = models.CharField(max_length=64)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="structured_calls",
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="revisions",
    )
    request = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=20,
        choices=StructuredCallStatus.choices,
        default=StructuredCallStatus.IN_PROGRESS,
    )
    response = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True, default="")
    error_category = models.CharField(max_length=20, blank=True, default="")
    turns_used = models.IntegerField(default=0)
    engine_type = models.CharField(max_length=20, blank=True, default="")
    model_name = models.CharField(max_length=100, blank=True, default="")
    # Standalone calls: what was sent, so revisions can replay it.
    system_prompt = models.TextField(blank=True, default="")
    transcript = models.JSONField(default=list, blank=True)
    # Calls inside a session: the span of session messages this call wrote.
    first_sequence = models.IntegerField(null=True, blank=True)
    last_sequence = models.IntegerField(null=True, blank=True)
    input_tokens = models.IntegerField(default=0)
    output_tokens = models.IntegerField(default=0)
    cache_creation_input_tokens = models.IntegerField(default=0)
    cache_read_input_tokens = models.IntegerField(default=0)
    reasoning_tokens = models.IntegerField(default=0)  # included in output_tokens
    # What the call cost, priced request by request as it ran, so per-request tiers
    # (the long-context surcharge) apply. None: unpriced, or recorded before this.
    cost_usd = models.DecimalField(
        max_digits=14, decimal_places=8, null=True, blank=True
    )
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        abstract = True
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.kind} call {self.id} ({self.status})"
