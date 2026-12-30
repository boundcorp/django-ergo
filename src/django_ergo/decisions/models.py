"""Durable audit & cost model for Decisions API calls."""

from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models

from django_ergo.mixins import TimeStampedMixin


class DecisionCall(TimeStampedMixin):
    """Audit record for one Decisions API (``gemini-decision-2``) call."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=64, db_index=True)
    rubric_hash = models.CharField(max_length=64, db_index=True)
    model = models.CharField(max_length=128)
    request_fingerprint = models.CharField(
        max_length=64, db_index=True, blank=True, default=""
    )
    cached_response = models.JSONField(default=dict, blank=True)
    reserved_usd = models.DecimalField(
        max_digits=16, decimal_places=10, null=True, blank=True
    )
    cost_usd = models.DecimalField(
        max_digits=16, decimal_places=10, null=True, blank=True
    )
    cost_status = models.CharField(max_length=16, default="pending")
    inference_request_id = models.UUIDField(null=True, blank=True)
    replayed = models.BooleanField(default=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="decision_calls",
    )
    input_tokens = models.IntegerField(null=True, blank=True)
    input_tokens_by_modality = models.JSONField(default=dict, blank=True)
    output_tokens = models.IntegerField(default=0)
    estimated_cost_usd = models.DecimalField(
        max_digits=16, decimal_places=10, null=True, blank=True
    )
    latency_ms = models.IntegerField(default=0)
    ok = models.BooleanField(default=False, db_index=True)
    error_code = models.CharField(max_length=64, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    http_status = models.IntegerField(null=True, blank=True)
    answers_json = models.JSONField(default=dict, blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        app_label = "ergo_decisions"
        db_table = "django_ergo_decisioncall"
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["kind", "-created_at"], name="django_ergo_kind_d5dc52_idx"
            ),
            models.Index(
                fields=["rubric_hash", "-created_at"],
                name="django_ergo_rubric__fb6314_idx",
            ),
        ]

    def __str__(self) -> str:
        status = "ok" if self.ok else (self.error_code or "error")
        return f"{self.kind} [{status}] ({self.model})"
