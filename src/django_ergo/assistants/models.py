"""Standalone call persistence, with no factory app or database driver imports."""

from django.conf import settings
from django.db import models

from .base_models import AbstractStructuredCall
from .base_models import StructuredCallStatus  # noqa: F401
from .persistence import get_structured_call_model  # noqa: F401


class StructuredCall(AbstractStructuredCall):
    """A standalone call; an optional external session is an opaque UUID."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="standalone_structured_calls",
    )
    session_id = models.UUIDField(null=True, blank=True, db_index=True)

    class Meta:
        app_label = "ergo_assistants"
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["kind", "-created_at"], name="ergo_call_kind_created"),
            models.Index(
                fields=["session_id", "created_at"], name="ergo_call_session_created"
            ),
        ]
