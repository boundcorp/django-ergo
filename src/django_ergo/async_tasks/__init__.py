"""Celery-only Django async task model mixin, reaper, and admin helpers.

Importing ``django_ergo.async_tasks`` does not require Celery to be installed;
Celery tasks (``run_model_async_task``, ``reap_stale_async_tasks``) are loaded
lazily on attribute access or when importing ``django_ergo.async_tasks.tasks``.
"""

from __future__ import annotations

from typing import Any

from django_ergo.async_tasks.admin import make_async_task_admin_mixin
from django_ergo.async_tasks.mixin import make_async_task_mixin
from django_ergo.async_tasks.reaper import reap_all_stale_tasks
from django_ergo.async_tasks.reaper import reap_stale_tasks
from django_ergo.async_tasks.registry import get_registered_async_tasks
from django_ergo.async_tasks.registry import register_async_task
from django_ergo.async_tasks.registry import unregister_async_task
from django_ergo.async_tasks.types import TERMINAL_STATUSES
from django_ergo.async_tasks.types import AsyncTaskAlreadyRunningError
from django_ergo.async_tasks.types import AsyncTaskContinuation
from django_ergo.async_tasks.types import AsyncTaskError
from django_ergo.async_tasks.types import AsyncTaskInvalidStateError
from django_ergo.async_tasks.types import AsyncTaskStatus
from django_ergo.async_tasks.types import strip_nul
from django_ergo.async_tasks.types import validate_task_name

__all__ = [
    "TERMINAL_STATUSES",
    "AsyncTaskAlreadyRunningError",
    "AsyncTaskContinuation",
    "AsyncTaskError",
    "AsyncTaskInvalidStateError",
    "AsyncTaskStatus",
    "get_registered_async_tasks",
    "make_async_task_admin_mixin",
    "make_async_task_mixin",
    "reap_all_stale_tasks",
    "reap_stale_async_tasks",
    "reap_stale_tasks",
    "register_async_task",
    "run_model_async_task",
    "strip_nul",
    "unregister_async_task",
    "validate_task_name",
]


def __getattr__(name: str) -> Any:
    if name in ("run_model_async_task", "reap_stale_async_tasks"):
        from django_ergo.async_tasks import tasks

        return getattr(tasks, name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
