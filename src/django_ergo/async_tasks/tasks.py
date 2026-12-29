"""Generic Celery tasks and broker helpers for ``django_ergo.async_tasks``."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from types import MethodType
from typing import TYPE_CHECKING
from typing import Any

from django.apps import apps

from django_ergo.async_tasks.reaper import reap_all_stale_tasks
from django_ergo.async_tasks.types import CURRENT_CELERY_TASK_ID
from django_ergo.async_tasks.types import AsyncTaskError
from django_ergo.async_tasks.types import AsyncTaskStatus
from django_ergo.async_tasks.types import validate_task_name

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)

try:
    from celery import current_app
    from celery import shared_task
except ImportError:
    current_app = None
    shared_task = None


@dataclass(frozen=True)
class DispatchRequest:
    """Parameters describing a Celery task dispatch for a model async task."""

    app_label: str
    model_name: str
    pk: Any
    task_name: str
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    task_id: str
    apply_options: Mapping[str, Any]


def _execute_model_async_task(
    app_label: str,
    model_name: str,
    pk: Any,
    task_name: str,
    *args: Any,
    celery_task_id: str | None = None,
    **kwargs: Any,
) -> Any:
    """Resolve ``(app_label, model_name)`` and invoke ``async_<task_name>_run``."""
    clean_name = validate_task_name(task_name)
    model_cls = apps.get_model(app_label, model_name)
    runner_name = f"async_{clean_name}_run"
    runner = getattr(model_cls, runner_name, None)
    if not callable(runner):
        msg = (
            f"Model {app_label}.{model_name} does not define callable {runner_name!r}."
        )
        raise AsyncTaskError(msg)

    token = CURRENT_CELERY_TASK_ID.set(celery_task_id)
    try:
        return runner(pk, *args, **kwargs)
    finally:
        CURRENT_CELERY_TASK_ID.reset(token)


if shared_task is not None:

    @shared_task(
        bind=True,
        name="django_ergo.async_tasks.run_model_async_task",
    )
    def run_model_async_task(
        self: Any,
        app_label: str,
        model_name: str,
        pk: Any,
        task_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Generic Celery task dispatching to ``Model.async_<task_name>_run``."""
        celery_task_id = getattr(getattr(self, "request", None), "id", None)
        return _execute_model_async_task(
            app_label,
            model_name,
            pk,
            task_name,
            *args,
            celery_task_id=celery_task_id,
            **kwargs,
        )

    @shared_task(name="django_ergo.async_tasks.reap_stale_async_tasks")
    def reap_stale_async_tasks(
        stale_after_seconds: float = 300.0,
        status: str = AsyncTaskStatus.TIMED_OUT,
    ) -> dict[str, list[Any]]:
        """Periodic Celery task reaping stale ``IN_PROGRESS`` model async tasks."""
        return reap_all_stale_tasks(
            stale_after=timedelta(seconds=stale_after_seconds),
            status=status,
        )

else:

    def run_model_async_task(
        app_label: str,
        model_name: str,
        pk: Any,
        task_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Fallback runner when Celery is not installed."""
        return _execute_model_async_task(
            app_label,
            model_name,
            pk,
            task_name,
            *args,
            **kwargs,
        )

    def reap_stale_async_tasks(
        stale_after_seconds: float = 300.0,
        status: str = AsyncTaskStatus.TIMED_OUT,
    ) -> dict[str, list[Any]]:
        """Fallback reaper when Celery is not installed."""
        return reap_all_stale_tasks(
            stale_after=timedelta(seconds=stale_after_seconds),
            status=status,
        )


def is_celery_eager() -> bool:
    """Return True if Celery is installed and configured for eager execution."""
    if current_app is None:
        return False
    return bool(getattr(current_app.conf, "task_always_eager", False))


def dispatch_model_async_task(request: DispatchRequest) -> Any:
    """Enqueue ``run_model_async_task`` via Celery ``apply_async``."""
    if shared_task is None:
        msg = (
            "Celery is required to dispatch async tasks. "
            "Install 'django-ergo[async-tasks]' or pass a custom dispatcher."
        )
        raise AsyncTaskError(msg)

    options = dict(request.apply_options)
    options.pop("task_id", None)
    return run_model_async_task.apply_async(
        args=[
            request.app_label,
            request.model_name,
            request.pk,
            request.task_name,
            *request.args,
        ],
        kwargs=request.kwargs,
        task_id=request.task_id,
        **options,
    )


def revoke_celery_task(
    task_id: str,
    *,
    terminate: bool = True,
    signal: str = "SIGTERM",
) -> None:
    """Best-effort revoke of a Celery task ID via ``current_app.control.revoke``."""
    if current_app is None or not task_id:
        return
    revoke_fn = getattr(current_app.control, "revoke", None)
    if (
        is_celery_eager()
        and not current_app.conf.broker_url
        and isinstance(revoke_fn, MethodType)
    ):
        return
    try:
        current_app.control.revoke(task_id, terminate=terminate, signal=signal)
    except Exception:  # noqa: BLE001 - broker failures must not roll back DB cancellation
        logger.warning(
            "Failed to revoke Celery task %s (DB status already CANCELLED)",
            task_id,
            exc_info=True,
        )
