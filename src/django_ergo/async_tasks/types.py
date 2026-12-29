"""Core types, status enum, presets, spec, exceptions, and helpers for django_ergo.async_tasks."""

from __future__ import annotations

import hashlib
import re
import socket
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any

from django.db import models

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Mapping

_TASK_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

MIN_PROGRESS_PCT = 0
MAX_PROGRESS_PCT = 100
WORKER_HOSTNAME_MAX_LENGTH = 255
RUN_ID_MAX_LENGTH = 64
CLAIM_TOKEN_MAX_LENGTH = 64
CLAIM_TOKEN_OWNER_PREFIX = "owner:"  # noqa: S105 - DB lease state marker, not a credential
CLAIM_TOKEN_PENDING = "pending"  # noqa: S105 - DB lease state marker, not a credential
CLAIM_TOKEN_RETRY_PENDING_PREFIX = "retry_pending:"  # noqa: S105 - DB lease state marker, not a credential
CLAIM_TOKEN_HANDOFF = "handoff"  # noqa: S105 - DB lease state marker, not a credential
CONTINUATION_HEADER = "django_ergo_continuation"
LEASE_DEFERRALS_HEADER = "django_ergo_lease_deferrals"
APP_RETRIES_HEADER = "django_ergo_app_retries"
DEFAULT_PROGRESS_MIN_INTERVAL_SECONDS = 1.0
DEFAULT_PROGRESS_MIN_PCT_DELTA = 5
DEFAULT_LEASE_TIMEOUT_SECONDS = 300.0


class AsyncTaskPreset:
    """First-class execution contract preset names for ``make_async_task_mixin``."""

    IDEMPOTENT = "idempotent"
    NON_IDEMPOTENT_PAID = "non_idempotent_paid"


EXECUTION_PRESETS: dict[str, dict[str, Any]] = {
    AsyncTaskPreset.IDEMPOTENT: {
        "acks_late": True,
        "reject_on_worker_lost": True,
    },
    AsyncTaskPreset.NON_IDEMPOTENT_PAID: {
        "acks_late": False,
        "reject_on_worker_lost": False,
        "max_retries": 0,
    },
}


@dataclass(frozen=True)
class CeleryExecutionContext:
    """Execution metadata bound by the Celery task runner for the current call."""

    task_id: str | None = None
    hostname: str | None = None
    retries: int = 0
    lease_deferrals: int = 0
    app_retries: int | None = None
    is_eager: bool = False
    called_directly: bool = False
    continuation: bool = False
    has_continuation_header: bool = False
    headers: Mapping[str, Any] = field(default_factory=dict)
    retry_fn: Callable[..., Any] | None = None

    @property
    def effective_app_retries(self) -> int:
        """Return application retry count excluding lease-active deferrals."""
        if self.app_retries is not None:
            return max(0, self.app_retries)
        return max(0, self.retries - max(0, self.lease_deferrals))


@dataclass(frozen=True)
class ExecutionLease:
    """Immutable run generation and active delivery ownership captured at claim time."""

    run_id: str
    claim_token: str
    task_id: str | None = None
    retry_generation: int = 0


CURRENT_CELERY_TASK_ID: ContextVar[str | None] = ContextVar(
    "django_ergo_current_celery_task_id",
    default=None,
)

CURRENT_CELERY_EXECUTION: ContextVar[CeleryExecutionContext | None] = ContextVar(
    "django_ergo_current_celery_execution",
    default=None,
)

CURRENT_DISPATCH_EXECUTION_FLAG: ContextVar[list[bool] | None] = ContextVar(
    "django_ergo_dispatch_execution_flag",
    default=None,
)


class AsyncTaskStatus(models.TextChoices):
    """Canonical lifecycle statuses for model-backed async tasks."""

    PENDING = "pending", "Pending"
    QUEUED = "queued", "Queued"
    IN_PROGRESS = "in_progress", "In Progress"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"
    CANCELLED = "cancelled", "Cancelled"
    TIMED_OUT = "timed_out", "Timed Out"


ACTIVE_STATUSES: frozenset[str] = frozenset(
    {
        AsyncTaskStatus.QUEUED,
        AsyncTaskStatus.IN_PROGRESS,
    }
)

TERMINAL_STATUSES: frozenset[str] = frozenset(
    {
        AsyncTaskStatus.COMPLETED,
        AsyncTaskStatus.FAILED,
        AsyncTaskStatus.CANCELLED,
        AsyncTaskStatus.TIMED_OUT,
    }
)

STARTABLE_STATUSES: frozenset[str] = frozenset(
    {
        AsyncTaskStatus.PENDING,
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


AlreadyRunningError = AsyncTaskAlreadyRunningError


class AsyncTaskInvalidStateError(AsyncTaskError):
    """Raised when a requested transition is invalid for the task's current state."""


class AsyncTaskLeaseActiveError(AsyncTaskError):
    """Raised when an idempotent redelivery encounters a live worker lease."""


@dataclass(frozen=True)
class AsyncTaskContinuation:
    """Return value from ``async_<name>_run_async_impl`` to hand off to a follow-up batch.

    Two usage modes are supported:
    1. **Self-continuation (batching)**: leave ``dispatch=None`` and pass ``args``,
       ``kwargs``, ``countdown``, and/or ``apply_options``. The runner keeps status
       ``IN_PROGRESS`` and re-enqueues the task in continuation mode via
       ``transaction.on_commit(...)``, preserving ``started_at`` and ``progress_pct``.
    2. **Custom handoff callable**: pass ``dispatch=callable`` to enqueue a custom
       follow-up step without marking the row ``COMPLETED``.
    """

    dispatch: Callable[[], Any] | None = None
    args: tuple[Any, ...] = ()
    kwargs: Mapping[str, Any] | None = None
    countdown: float | None = None
    apply_options: Mapping[str, Any] | None = None
    dispatcher: Callable[..., Any] | None = None


@dataclass(frozen=True)
class AsyncTaskSpec:
    """Immutable specification of field names and Celery options for a mixin task."""

    task_name: str
    prefix: str
    heartbeat_interval: float = 0.0
    allow_restart: bool = True
    preset: str | None = None
    acks_late: bool = False
    reject_on_worker_lost: bool = False
    max_retries: int = 0
    soft_time_limit: int | None = None
    time_limit: int | None = None
    retry_on: tuple[type[BaseException], ...] = ()
    advisory_lock_key: str | Callable[[models.Model], str] | None = None
    progress_min_interval_seconds: float = DEFAULT_PROGRESS_MIN_INTERVAL_SECONDS
    progress_min_pct_delta: int = DEFAULT_PROGRESS_MIN_PCT_DELTA
    lease_timeout: float = DEFAULT_LEASE_TIMEOUT_SECONDS

    @property
    def status_field(self) -> str:
        return f"{self.prefix}_status"

    @property
    def started_at_field(self) -> str:
        return f"{self.prefix}_started_at"

    @property
    def completed_at_field(self) -> str:
        return f"{self.prefix}_completed_at"

    @property
    def heartbeat_at_field(self) -> str:
        return f"{self.prefix}_heartbeat_at"

    @property
    def worker_hostname_field(self) -> str:
        return f"{self.prefix}_worker_hostname"

    @property
    def task_id_field(self) -> str:
        return f"{self.prefix}_task_id"

    @property
    def error_field(self) -> str:
        return f"{self.prefix}_error"

    @property
    def traceback_field(self) -> str:
        return f"{self.prefix}_traceback"

    @property
    def progress_pct_field(self) -> str:
        return f"{self.prefix}_progress_pct"

    @property
    def progress_text_field(self) -> str:
        return f"{self.prefix}_progress_text"

    @property
    def run_id_field(self) -> str:
        return f"{self.prefix}_run_id"

    @property
    def claim_token_field(self) -> str:
        return f"{self.prefix}_claim_token"

    @property
    def all_fields(self) -> tuple[str, ...]:
        return (
            self.status_field,
            self.started_at_field,
            self.completed_at_field,
            self.heartbeat_at_field,
            self.worker_hostname_field,
            self.task_id_field,
            self.error_field,
            self.traceback_field,
            self.progress_pct_field,
            self.progress_text_field,
            self.run_id_field,
            self.claim_token_field,
        )


def strip_nul(value: str | None) -> str | None:
    """Remove NUL bytes (``\\x00``) so values are safe for PostgreSQL text columns."""
    if value is None:
        return None
    return value.replace("\x00", "")


def advisory_lock_id(key: str) -> int:
    """Return a deterministic signed 64-bit integer lock ID for PostgreSQL advisory locks."""
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def resolve_worker_hostname(explicit: str | None = None) -> str:
    """Resolve the executing worker hostname (Celery request.hostname or socket hostname)."""
    if explicit:
        return (strip_nul(explicit) or "")[:WORKER_HOSTNAME_MAX_LENGTH]
    ctx = CURRENT_CELERY_EXECUTION.get()
    if ctx is not None and ctx.hostname:
        return (strip_nul(ctx.hostname) or "")[:WORKER_HOSTNAME_MAX_LENGTH]
    return (strip_nul(socket.gethostname()) or "")[:WORKER_HOSTNAME_MAX_LENGTH]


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
