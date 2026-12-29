"""Generic Celery tasks and broker helpers for ``django_ergo.async_tasks``."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from types import MethodType
from typing import Any

from django.apps import apps

from django_ergo.async_tasks.reaper import reap_all_stale_tasks
from django_ergo.async_tasks.types import APP_RETRIES_HEADER
from django_ergo.async_tasks.types import CONTINUATION_HEADER
from django_ergo.async_tasks.types import CURRENT_CELERY_EXECUTION
from django_ergo.async_tasks.types import CURRENT_CELERY_TASK_ID
from django_ergo.async_tasks.types import LEASE_DEFERRALS_HEADER
from django_ergo.async_tasks.types import AsyncTaskError
from django_ergo.async_tasks.types import AsyncTaskStatus
from django_ergo.async_tasks.types import CeleryExecutionContext
from django_ergo.async_tasks.types import validate_task_name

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
    acks_late: bool = False
    reject_on_worker_lost: bool = False
    continuation: bool = False


def _parse_non_negative_int(value: Any, default: int = 0) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, parsed)


def _context_from_celery_task(task_self: Any) -> CeleryExecutionContext:
    req = getattr(task_self, "request", None)
    task_id = getattr(req, "id", None)
    hostname = getattr(req, "hostname", None)
    retries = _parse_non_negative_int(getattr(req, "retries", 0), default=0)
    is_eager = bool(getattr(req, "is_eager", False))
    called_directly = bool(getattr(req, "called_directly", False))
    raw_headers = getattr(req, "headers", None)
    headers = dict(raw_headers) if isinstance(raw_headers, Mapping) else {}
    has_continuation_header = bool(headers.get(CONTINUATION_HEADER, False))
    lease_deferrals = _parse_non_negative_int(
        headers.get(LEASE_DEFERRALS_HEADER, 0),
        default=0,
    )
    if APP_RETRIES_HEADER in headers:
        app_retries = _parse_non_negative_int(
            headers.get(APP_RETRIES_HEADER, 0),
            default=0,
        )
    else:
        app_retries = max(0, retries - lease_deferrals)
    continuation = has_continuation_header or app_retries > 0
    retry_fn = None if called_directly else getattr(task_self, "retry", None)
    return CeleryExecutionContext(
        task_id=task_id,
        hostname=hostname,
        retries=retries,
        lease_deferrals=lease_deferrals,
        app_retries=app_retries,
        is_eager=is_eager,
        called_directly=called_directly,
        continuation=continuation,
        has_continuation_header=has_continuation_header,
        headers=headers,
        retry_fn=retry_fn,
    )


def _execute_model_async_task(
    app_label: str,
    model_name: str,
    pk: Any,
    task_name: str,
    *args: Any,
    execution_context: CeleryExecutionContext | None = None,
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

    ctx = execution_context or CeleryExecutionContext(called_directly=True)
    id_token = CURRENT_CELERY_TASK_ID.set(ctx.task_id)
    ctx_token = CURRENT_CELERY_EXECUTION.set(ctx)
    try:
        return runner(pk, *args, **kwargs)
    finally:
        CURRENT_CELERY_EXECUTION.reset(ctx_token)
        CURRENT_CELERY_TASK_ID.reset(id_token)


if shared_task is not None:

    @shared_task(
        bind=True,
        acks_late=False,
        reject_on_worker_lost=False,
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
        return _execute_model_async_task(
            app_label,
            model_name,
            pk,
            task_name,
            *args,
            execution_context=_context_from_celery_task(self),
            **kwargs,
        )

    @shared_task(
        bind=True,
        acks_late=True,
        reject_on_worker_lost=False,
        name="django_ergo.async_tasks.run_model_async_task_acks_late",
    )
    def run_model_async_task_acks_late(
        self: Any,
        app_label: str,
        model_name: str,
        pk: Any,
        task_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Generic Celery task (``acks_late=True``) dispatching to ``Model.async_<task_name>_run``."""
        return _execute_model_async_task(
            app_label,
            model_name,
            pk,
            task_name,
            *args,
            execution_context=_context_from_celery_task(self),
            **kwargs,
        )

    @shared_task(
        bind=True,
        acks_late=True,
        reject_on_worker_lost=True,
        max_retries=None,
        name="django_ergo.async_tasks.run_model_async_task_idempotent",
    )
    def run_model_async_task_idempotent(
        self: Any,
        app_label: str,
        model_name: str,
        pk: Any,
        task_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Generic Celery task for ``idempotent`` preset (``acks_late=True, reject_on_worker_lost=True``)."""
        return _execute_model_async_task(
            app_label,
            model_name,
            pk,
            task_name,
            *args,
            execution_context=_context_from_celery_task(self),
            **kwargs,
        )

    @shared_task(name="django_ergo.async_tasks.reap_stale_async_tasks")
    def reap_stale_async_tasks(
        stale_after_seconds: float = 300.0,
        status: str = AsyncTaskStatus.TIMED_OUT,
        worker_hostname: str | None = None,
        queued_stale_after_seconds: float | None = None,
    ) -> dict[str, list[Any]]:
        """Periodic Celery task reaping stale ``IN_PROGRESS`` (and optionally ``QUEUED``) tasks."""
        queued_stale_after = (
            timedelta(seconds=queued_stale_after_seconds)
            if queued_stale_after_seconds is not None
            else None
        )
        return reap_all_stale_tasks(
            stale_after=timedelta(seconds=stale_after_seconds),
            status=status,
            worker_hostname=worker_hostname,
            queued_stale_after=queued_stale_after,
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

    def run_model_async_task_acks_late(
        app_label: str,
        model_name: str,
        pk: Any,
        task_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Fallback acks_late runner when Celery is not installed."""
        return _execute_model_async_task(
            app_label,
            model_name,
            pk,
            task_name,
            *args,
            **kwargs,
        )

    def run_model_async_task_idempotent(
        app_label: str,
        model_name: str,
        pk: Any,
        task_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Fallback idempotent runner when Celery is not installed."""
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
        worker_hostname: str | None = None,
        queued_stale_after_seconds: float | None = None,
    ) -> dict[str, list[Any]]:
        """Fallback reaper when Celery is not installed."""
        queued_stale_after = (
            timedelta(seconds=queued_stale_after_seconds)
            if queued_stale_after_seconds is not None
            else None
        )
        return reap_all_stale_tasks(
            stale_after=timedelta(seconds=stale_after_seconds),
            status=status,
            worker_hostname=worker_hostname,
            queued_stale_after=queued_stale_after,
        )


def is_celery_eager() -> bool:
    """Return True if Celery is installed and configured for eager execution."""
    if current_app is None:
        return False
    return bool(getattr(current_app.conf, "task_always_eager", False))


def select_celery_task(
    *,
    acks_late: bool = False,
    reject_on_worker_lost: bool = False,
) -> Any:
    """Select the shared Celery task matching ``(acks_late, reject_on_worker_lost)``."""
    if acks_late and reject_on_worker_lost:
        return run_model_async_task_idempotent
    if acks_late:
        return run_model_async_task_acks_late
    return run_model_async_task


def dispatch_model_async_task(request: DispatchRequest) -> Any:
    """Enqueue the appropriate shared Celery task via ``apply_async``."""
    if shared_task is None:
        msg = (
            "Celery is required to dispatch async tasks. "
            "Install 'django-ergo[celery]' or pass a custom dispatcher."
        )
        raise AsyncTaskError(msg)

    target_task = select_celery_task(
        acks_late=request.acks_late,
        reject_on_worker_lost=request.reject_on_worker_lost,
    )
    options = dict(request.apply_options)
    options.pop("task_id", None)
    if request.continuation:
        headers = dict(options.pop("headers", None) or {})
        headers[CONTINUATION_HEADER] = True
        options["headers"] = headers

    return target_task.apply_async(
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
