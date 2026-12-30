"""Celery-only Django async task model mixin, reaper, and admin helpers.

Importing ``django_ergo.async_tasks`` does not require Celery to be installed;
Celery tasks (``run_model_async_task``, ``run_model_async_task_acks_late``,
``run_model_async_task_idempotent``, ``reap_stale_async_tasks``) are loaded
lazily on attribute access or when importing ``django_ergo.async_tasks.tasks``.
"""

from __future__ import annotations

from typing import Any

from django_ergo.async_tasks.admin import AsyncTaskAdminMixin
from django_ergo.async_tasks.admin import make_async_task_admin_mixin
from django_ergo.async_tasks.mixin import make_async_task_mixin
from django_ergo.async_tasks.reaper import reap_all_stale_tasks
from django_ergo.async_tasks.reaper import reap_stale_tasks
from django_ergo.async_tasks.reaper import recover_all_stale
from django_ergo.async_tasks.reaper import recover_stale
from django_ergo.async_tasks.registry import get_registered_async_tasks
from django_ergo.async_tasks.registry import register_async_task
from django_ergo.async_tasks.registry import unregister_async_task
from django_ergo.async_tasks.types import ACTIVE_STATUSES
from django_ergo.async_tasks.types import EXECUTION_PRESETS
from django_ergo.async_tasks.types import STARTABLE_STATUSES
from django_ergo.async_tasks.types import TERMINAL_STATUSES
from django_ergo.async_tasks.types import AlreadyRunningError
from django_ergo.async_tasks.types import AsyncTaskAlreadyRunningError
from django_ergo.async_tasks.types import AsyncTaskContinuation
from django_ergo.async_tasks.types import AsyncTaskError
from django_ergo.async_tasks.types import AsyncTaskInvalidStateError
from django_ergo.async_tasks.types import AsyncTaskLeaseActiveError
from django_ergo.async_tasks.types import AsyncTaskPreset
from django_ergo.async_tasks.types import AsyncTaskSpec
from django_ergo.async_tasks.types import AsyncTaskStatus
from django_ergo.async_tasks.types import ExecutionLease
from django_ergo.async_tasks.types import advisory_lock_id
from django_ergo.async_tasks.types import resolve_worker_hostname
from django_ergo.async_tasks.types import strip_nul
from django_ergo.async_tasks.types import validate_task_name

__all__ = [
    "ACTIVE_STATUSES",
    "EXECUTION_PRESETS",
    "STARTABLE_STATUSES",
    "TERMINAL_STATUSES",
    "AlreadyRunningError",
    "AsyncTaskAdminMixin",
    "AsyncTaskAlreadyRunningError",
    "AsyncTaskContinuation",
    "AsyncTaskError",
    "AsyncTaskInvalidStateError",
    "AsyncTaskLeaseActiveError",
    "AsyncTaskPreset",
    "AsyncTaskSpec",
    "AsyncTaskStatus",
    "ExecutionLease",
    "advisory_lock_id",
    "get_registered_async_tasks",
    "make_async_assistant_mixin",
    "make_async_task_admin_mixin",
    "make_async_task_mixin",
    "reap_all_stale_tasks",
    "reap_stale_async_tasks",
    "reap_stale_tasks",
    "recover_all_stale",
    "recover_stale",
    "register_async_task",
    "resolve_worker_hostname",
    "run_model_async_task",
    "run_model_async_task_acks_late",
    "run_model_async_task_idempotent",
    "strip_nul",
    "unregister_async_task",
    "validate_task_name",
]


def __getattr__(name: str) -> Any:
    if name == "make_async_assistant_mixin":
        from django_ergo.assistants.async_task import make_async_assistant_mixin

        return make_async_assistant_mixin
    if name in (
        "run_model_async_task",
        "run_model_async_task_acks_late",
        "run_model_async_task_idempotent",
        "reap_stale_async_tasks",
    ):
        from django_ergo.async_tasks import tasks

        return getattr(tasks, name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
