"""Core types, status enum, exceptions, and helpers for django_ergo.async_tasks."""

from __future__ import annotations

import re
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any

from django.db import models

if TYPE_CHECKING:
    from collections.abc import Callable

_TASK_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

MIN_PROGRESS_PCT = 0
MAX_PROGRESS_PCT = 100

CURRENT_CELERY_TASK_ID: ContextVar[str | None] = ContextVar(
    "django_ergo_current_celery_task_id",
    default=None,
)


class AsyncTaskStatus(models.TextChoices):
    """Canonical lifecycle statuses for model-backed async tasks."""

    PENDING = "pending", "Pending"
    IN_PROGRESS = "in_progress", "In Progress"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"
    CANCELLED = "cancelled", "Cancelled"
    TIMED_OUT = "timed_out", "Timed Out"


TERMINAL_STATUSES: frozenset[str] = frozenset(
    {
        AsyncTaskStatus.COMPLETED,
        AsyncTaskStatus.FAILED,
        AsyncTaskStatus.CANCELLED,
        AsyncTaskStatus.TIMED_OUT,
    }
)


class AsyncTaskError(Exception):
    """Base exception for ``django_ergo.async_tasks`` errors."""


class AsyncTaskAlreadyRunningError(AsyncTaskError):
    """Raised when starting a task that is already queued or running."""


class AsyncTaskInvalidStateError(AsyncTaskError):
    """Raised when a requested transition is invalid for the task's current state."""


@dataclass(frozen=True)
class AsyncTaskContinuation:
    """Return value from ``async_<name>_run_async_impl`` to hand off to a follow-up step.

    When ``run_async_impl`` returns an ``AsyncTaskContinuation``, the runner invokes
    ``dispatch()`` without marking the task ``COMPLETED``.
    """

    dispatch: Callable[[], Any]


def strip_nul(value: str | None) -> str | None:
    """Remove NUL bytes (``\\x00``) so values are safe for PostgreSQL text columns."""
    if value is None:
        return None
    return value.replace("\x00", "")


def validate_task_name(task_name: str) -> str:
    """Validate that ``task_name`` produces deterministic, safe field & method names."""
    if (
        not isinstance(task_name, str)
        or not _TASK_NAME_RE.match(task_name)
        or "__" in task_name
        or task_name.endswith("_")
    ):
        msg = (
            f"Invalid async task_name {task_name!r}: must match "
            "'^[a-z][a-z0-9_]*$', must not contain '__', and must not end with '_'."
        )
        raise ValueError(msg)
    return task_name


def model_meta(model_or_instance: Any) -> Any:
    """Return Django's model ``_meta`` options object."""
    return model_or_instance._meta  # noqa: SLF001


def task_path_for(model_cls: type[models.Model], task_name: str) -> str:
    """Return canonical ``app_label.model_name:task_name`` identifier."""
    meta = model_meta(model_cls)
    return f"{meta.app_label}.{meta.model_name}:{task_name}"
