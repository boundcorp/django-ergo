"""Abstract Django model mixin factory for Celery-backed async tasks."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
import traceback
import uuid
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any

from django.db import connection
from django.db import connections
from django.db import models
from django.db import transaction
from django.db.models import Case
from django.db.models import F
from django.db.models import Value
from django.db.models import When
from django.db.models.functions import Coalesce
from django.utils import timezone

from django_ergo.async_tasks.reaper import reap_stale_tasks
from django_ergo.async_tasks.registry import TASK_NAME_ATTR
from django_ergo.async_tasks.types import ACTIVE_STATUSES
from django_ergo.async_tasks.types import CURRENT_CELERY_EXECUTION
from django_ergo.async_tasks.types import CURRENT_CELERY_TASK_ID
from django_ergo.async_tasks.types import DEFAULT_PROGRESS_MIN_INTERVAL_SECONDS
from django_ergo.async_tasks.types import DEFAULT_PROGRESS_MIN_PCT_DELTA
from django_ergo.async_tasks.types import EXECUTION_PRESETS
from django_ergo.async_tasks.types import MAX_PROGRESS_PCT
from django_ergo.async_tasks.types import MIN_PROGRESS_PCT
from django_ergo.async_tasks.types import STARTABLE_STATUSES
from django_ergo.async_tasks.types import TERMINAL_STATUSES
from django_ergo.async_tasks.types import WORKER_HOSTNAME_MAX_LENGTH
from django_ergo.async_tasks.types import AsyncTaskAlreadyRunningError
from django_ergo.async_tasks.types import AsyncTaskContinuation
from django_ergo.async_tasks.types import AsyncTaskInvalidStateError
from django_ergo.async_tasks.types import AsyncTaskPreset
from django_ergo.async_tasks.types import AsyncTaskSpec
from django_ergo.async_tasks.types import AsyncTaskStatus
from django_ergo.async_tasks.types import CeleryExecutionContext
from django_ergo.async_tasks.types import advisory_lock_id
from django_ergo.async_tasks.types import model_meta
from django_ergo.async_tasks.types import resolve_worker_hostname
from django_ergo.async_tasks.types import strip_nul
from django_ergo.async_tasks.types import task_path_for
from django_ergo.async_tasks.types import validate_task_name

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Collection
    from collections.abc import Mapping
    from collections.abc import Sequence

logger = logging.getLogger(__name__)

_IN_PROCESS_LOCKS_GUARD = threading.Lock()
_IN_PROCESS_LOCKS: set[int] = set()
_PROGRESS_STATE_ATTR = "_django_ergo_progress_state"


def _to_pascal_case(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_") if part)


def _sync_fields(instance: models.Model, values: Mapping[str, Any]) -> None:
    for field_name, value in values.items():
        setattr(instance, field_name, value)


def _get_progress_state(instance: models.Model, task_name: str) -> dict[str, Any]:
    store = getattr(instance, _PROGRESS_STATE_ATTR, None)
    if not isinstance(store, dict):
        store = {}
        setattr(instance, _PROGRESS_STATE_ATTR, store)
    return store.setdefault(
        task_name,
        {
            "last_flush_mono": None,
            "last_flushed_pct": None,
            "dirty": False,
            "dirty_text": False,
        },
    )


def _reset_progress_state(instance: models.Model, task_name: str) -> None:
    store = getattr(instance, _PROGRESS_STATE_ATTR, None)
    if isinstance(store, dict):
        store.pop(task_name, None)


def _reset_values(
    spec: AsyncTaskSpec,
    *,
    task_id: str | None = None,
) -> dict[str, Any]:
    return {
        spec.status_field: AsyncTaskStatus.PENDING,
        spec.started_at_field: None,
        spec.completed_at_field: None,
        spec.heartbeat_at_field: None,
        spec.worker_hostname_field: "",
        spec.task_id_field: task_id,
        spec.error_field: None,
        spec.traceback_field: None,
        spec.progress_pct_field: MIN_PROGRESS_PCT,
        spec.progress_text_field: None,
    }


def _queued_values(spec: AsyncTaskSpec, *, task_id: str) -> dict[str, Any]:
    return {
        spec.status_field: AsyncTaskStatus.QUEUED,
        spec.started_at_field: None,
        spec.completed_at_field: None,
        spec.heartbeat_at_field: timezone.now(),
        spec.worker_hostname_field: "",
        spec.task_id_field: task_id,
        spec.error_field: None,
        spec.traceback_field: None,
        spec.progress_pct_field: MIN_PROGRESS_PCT,
        spec.progress_text_field: None,
    }


def _safe_refresh_task_fields(instance: models.Model, spec: AsyncTaskSpec) -> None:
    cls = type(instance)
    with contextlib.suppress(cls.DoesNotExist):
        instance.refresh_from_db(fields=list(spec.all_fields))


def _build_effective_apply_options(
    spec: AsyncTaskSpec,
    apply_options: Mapping[str, Any] | None,
    *,
    countdown: float | None = None,
) -> tuple[str, dict[str, Any]]:
    raw = dict(apply_options or {})
    explicit_task_id = raw.pop("task_id", None)
    task_id = str(explicit_task_id) if explicit_task_id else str(uuid.uuid4())
    effective: dict[str, Any] = {}
    if spec.soft_time_limit is not None:
        effective["soft_time_limit"] = spec.soft_time_limit
    if spec.time_limit is not None:
        effective["time_limit"] = spec.time_limit
    if countdown is not None:
        effective["countdown"] = countdown
    effective.update(raw)
    return task_id, effective


def _raise_start_rejected(
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
) -> None:
    current = cls.objects.filter(pk=pk).first()
    if current is None:
        msg = f"{cls.__name__}({pk}) does not exist."
        raise cls.DoesNotExist(msg)
    current_status = getattr(current, spec.status_field)
    current_task_id = getattr(current, spec.task_id_field)
    if current_status in ACTIVE_STATUSES:
        msg = (
            f"Async task {task_path_for(cls, spec.task_name)}({pk}) is "
            f"already active (status={current_status}, task_id={current_task_id})."
        )
        raise AsyncTaskAlreadyRunningError(msg)
    if current_status in TERMINAL_STATUSES and not spec.allow_restart:
        msg = (
            f"Async task {task_path_for(cls, spec.task_name)}({pk}) is in "
            f"terminal state {current_status!r} and allow_restart=False."
        )
        raise AsyncTaskInvalidStateError(msg)
    msg = (
        f"Async task {task_path_for(cls, spec.task_name)}({pk}) cannot start "
        f"from status {current_status!r}."
    )
    raise AsyncTaskAlreadyRunningError(msg)


def _mark_dispatch_failed(  # noqa: PLR0913 - explicit DB CAS parameters
    cls: type[models.Model],
    instance: models.Model,
    spec: AsyncTaskSpec,
    pk: Any,
    exc: Exception,
    *,
    expected_statuses: tuple[str, ...],
    task_id: str | None = None,
) -> bool:
    """Atomically mark an un-claimed or continuing row FAILED after dispatch failure.

    Returns True when this call transitioned the row to FAILED, False if the row
    already transitioned (e.g. an eager worker ran and recorded its own outcome).
    """
    fail_now = timezone.now()
    error_text = strip_nul(str(exc)) or type(exc).__name__
    tb_text = strip_nul(traceback.format_exc())
    fail_values = {
        spec.status_field: AsyncTaskStatus.FAILED,
        spec.completed_at_field: fail_now,
        spec.error_field: error_text,
        spec.traceback_field: tb_text,
    }
    filters: dict[str, Any] = {
        "pk": pk,
        f"{spec.status_field}__in": expected_statuses,
    }
    if task_id is not None:
        filters[spec.task_id_field] = task_id
    updated = cls.objects.filter(**filters).update(**fail_values)
    if updated:
        _sync_fields(instance, fail_values)
        return True
    return False


def _enqueue_via_celery(
    instance: models.Model,
    spec: AsyncTaskSpec,
    request: Any,
) -> Any:
    from django_ergo.async_tasks.tasks import dispatch_model_async_task
    from django_ergo.async_tasks.tasks import is_celery_eager

    try:
        result = dispatch_model_async_task(request)
    except Exception:
        if is_celery_eager():
            _safe_refresh_task_fields(instance, spec)
        raise
    if type(result).__name__ == "EagerResult":
        _safe_refresh_task_fields(instance, spec)
    return result


def _dispatch_with_failure_guard(  # noqa: PLR0913 - bundles dispatch and error handling
    cls: type[models.Model],
    instance: models.Model,
    spec: AsyncTaskSpec,
    pk: Any,
    *,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    task_id: str,
    effective_options: dict[str, Any],
    continuation: bool,
    expected_statuses: tuple[str, ...],
    dispatcher: Callable[..., Any] | None = None,
) -> Any:
    meta = model_meta(cls)
    path = task_path_for(cls, spec.task_name)
    try:
        if dispatcher is not None:
            dispatch_kwargs: dict[str, Any] = {
                "app_label": meta.app_label,
                "model_name": meta.model_name,
                "pk": pk,
                "task_name": spec.task_name,
                "args": args,
                "kwargs": kwargs,
                "task_id": task_id,
                "apply_options": effective_options,
            }
            if continuation:
                dispatch_kwargs["continuation"] = True
            return dispatcher(**dispatch_kwargs)

        from django_ergo.async_tasks.tasks import DispatchRequest

        return _enqueue_via_celery(
            instance,
            spec,
            DispatchRequest(
                app_label=meta.app_label,
                model_name=meta.model_name,
                pk=pk,
                task_name=spec.task_name,
                args=args,
                kwargs=kwargs,
                task_id=task_id,
                apply_options=effective_options,
                acks_late=spec.acks_late,
                reject_on_worker_lost=spec.reject_on_worker_lost,
                continuation=continuation,
            ),
        )
    except Exception as exc:
        try:
            marked = _mark_dispatch_failed(
                cls,
                instance,
                spec,
                pk,
                exc,
                expected_statuses=expected_statuses,
                task_id=task_id,
            )
        except Exception:
            logger.exception(
                "Failed to dispatch async task %s(%s) [task_id=%s] "
                "and failed to persist FAILED status",
                path,
                pk,
                task_id,
            )
            return None
        if marked:
            logger.exception(
                "Failed to dispatch async task %s(%s) [task_id=%s]",
                path,
                pk,
                task_id,
            )
            return None
        _safe_refresh_task_fields(instance, spec)
        raise


def _start_task(  # noqa: PLR0913 - public start() exposes explicit options cleanly
    instance: models.Model,
    spec: AsyncTaskSpec,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    apply_options: Mapping[str, Any] | None = None,
    force: bool = False,
    use_on_commit: bool = True,
    dispatcher: Callable[..., Any] | None = None,
) -> str:
    cls = type(instance)
    if instance.pk is None:
        msg = (
            f"Cannot start async task {spec.task_name!r} on an unsaved "
            f"{cls.__name__} instance."
        )
        raise AsyncTaskInvalidStateError(msg)

    task_id, effective_options = _build_effective_apply_options(spec, apply_options)
    pk = instance.pk

    def _enqueue() -> Any:
        return _dispatch_with_failure_guard(
            cls,
            instance,
            spec,
            pk,
            args=args,
            kwargs=kwargs,
            task_id=task_id,
            effective_options=effective_options,
            continuation=False,
            expected_statuses=(AsyncTaskStatus.PENDING, AsyncTaskStatus.QUEUED),
            dispatcher=dispatcher,
        )

    with transaction.atomic():
        queued_values = _queued_values(spec, task_id=task_id)
        if force:
            updated = cls.objects.filter(pk=pk).update(**queued_values)
        else:
            allowed = (
                STARTABLE_STATUSES if spec.allow_restart else (AsyncTaskStatus.PENDING,)
            )
            updated = cls.objects.filter(
                pk=pk,
                **{f"{spec.status_field}__in": allowed},
            ).update(**queued_values)
        if not updated:
            _raise_start_rejected(cls, pk, spec)
        _sync_fields(instance, queued_values)
        _reset_progress_state(instance, spec.task_name)
        if use_on_commit:
            transaction.on_commit(_enqueue)

    if not use_on_commit:
        _enqueue()

    return task_id


def _continue_task(  # noqa: PLR0913 - mirrors continue() explicit options
    instance: models.Model,
    spec: AsyncTaskSpec,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    countdown: float | None = None,
    apply_options: Mapping[str, Any] | None = None,
    use_on_commit: bool = True,
    dispatcher: Callable[..., Any] | None = None,
) -> str:
    cls = type(instance)
    if instance.pk is None:
        msg = (
            f"Cannot continue async task {spec.task_name!r} on an unsaved "
            f"{cls.__name__} instance."
        )
        raise AsyncTaskInvalidStateError(msg)

    task_id, effective_options = _build_effective_apply_options(
        spec,
        apply_options,
        countdown=countdown,
    )
    pk = instance.pk

    # Record next task_id while staying IN_PROGRESS so cancel() can revoke the pending batch.
    updated = cls.objects.filter(
        pk=pk,
        **{spec.status_field: AsyncTaskStatus.IN_PROGRESS},
    ).update(
        **{
            spec.task_id_field: task_id,
            spec.heartbeat_at_field: timezone.now(),
        }
    )
    if not updated:
        msg = (
            f"Async task {task_path_for(cls, spec.task_name)}({pk}) is not "
            "IN_PROGRESS and cannot enqueue a continuation."
        )
        raise AsyncTaskInvalidStateError(msg)
    setattr(instance, spec.task_id_field, task_id)

    def _enqueue_next() -> Any:
        return _dispatch_with_failure_guard(
            cls,
            instance,
            spec,
            pk,
            args=args,
            kwargs=kwargs,
            task_id=task_id,
            effective_options=effective_options,
            continuation=True,
            expected_statuses=(AsyncTaskStatus.IN_PROGRESS,),
            dispatcher=dispatcher,
        )

    if use_on_commit:
        transaction.on_commit(_enqueue_next)
    else:
        _enqueue_next()

    return task_id


def _acquire_advisory_lock(lock_id: int) -> bool:
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [lock_id])
            row = cursor.fetchone()
            return bool(row and row[0])
    with _IN_PROCESS_LOCKS_GUARD:
        if lock_id in _IN_PROCESS_LOCKS:
            return False
        _IN_PROCESS_LOCKS.add(lock_id)
        return True


def _release_advisory_lock(lock_id: int) -> None:
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [lock_id])
        return
    with _IN_PROCESS_LOCKS_GUARD:
        _IN_PROCESS_LOCKS.discard(lock_id)


def _try_enter_advisory_lock(
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    *,
    expected_status: str,
) -> tuple[bool, int | None]:
    if spec.advisory_lock_key is None:
        return True, None
    instance = cls.objects.filter(pk=pk).first()
    if instance is None or getattr(instance, spec.status_field) != expected_status:
        return False, None
    raw_key = (
        spec.advisory_lock_key(instance)
        if callable(spec.advisory_lock_key)
        else spec.advisory_lock_key
    )
    lock_id = advisory_lock_id(str(raw_key))
    if not _acquire_advisory_lock(lock_id):
        logger.warning(
            "Skipping %s(%s): advisory lock %r (%s) is already held",
            task_path_for(cls, spec.task_name),
            pk,
            raw_key,
            lock_id,
        )
        return False, None
    return True, lock_id


def _mark_in_progress(  # noqa: PLR0913 - explicit claim identity and continuation flag
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    *,
    continuation: bool = False,
    task_id: str | None = None,
    worker_hostname: str | None = None,
) -> bool:
    now = timezone.now()
    ctx = CURRENT_CELERY_EXECUTION.get()
    resolved_task_id = (
        task_id
        or (ctx.task_id if ctx is not None else None)
        or CURRENT_CELERY_TASK_ID.get()
    )
    resolved_hostname = resolve_worker_hostname(worker_hostname)

    if continuation:
        updates: dict[str, Any] = {
            spec.status_field: AsyncTaskStatus.IN_PROGRESS,
            spec.started_at_field: Coalesce(
                F(spec.started_at_field),
                Value(now, output_field=models.DateTimeField()),
            ),
            spec.heartbeat_at_field: now,
            spec.worker_hostname_field: resolved_hostname,
            spec.completed_at_field: None,
            spec.error_field: None,
            spec.traceback_field: None,
        }
        if resolved_task_id:
            updates[spec.task_id_field] = resolved_task_id
        claimed = cls.objects.filter(
            pk=pk,
            **{spec.status_field: AsyncTaskStatus.IN_PROGRESS},
        ).update(**updates)
        return claimed > 0

    updates = {
        spec.status_field: AsyncTaskStatus.IN_PROGRESS,
        spec.started_at_field: now,
        spec.heartbeat_at_field: now,
        spec.worker_hostname_field: resolved_hostname,
        spec.completed_at_field: None,
        spec.error_field: None,
        spec.traceback_field: None,
        spec.progress_pct_field: MIN_PROGRESS_PCT,
        spec.progress_text_field: None,
    }
    if resolved_task_id:
        updates[spec.task_id_field] = Case(
            When(
                **{f"{spec.task_id_field}__isnull": True},
                then=Value(resolved_task_id),
            ),
            When(
                **{spec.task_id_field: ""},
                then=Value(resolved_task_id),
            ),
            default=F(spec.task_id_field),
            output_field=models.CharField(),
        )
    claimed = cls.objects.filter(
        pk=pk,
        **{spec.status_field: AsyncTaskStatus.QUEUED},
    ).update(**updates)
    return claimed > 0


def _start_heartbeat_thread(
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    worker_hostname: str,
) -> tuple[threading.Event, threading.Thread]:
    stop_event = threading.Event()
    path = task_path_for(cls, spec.task_name)

    def _loop() -> None:
        try:
            while not stop_event.wait(timeout=spec.heartbeat_interval):
                try:
                    updated = cls.objects.filter(
                        pk=pk,
                        **{spec.status_field: AsyncTaskStatus.IN_PROGRESS},
                    ).update(
                        **{
                            spec.heartbeat_at_field: timezone.now(),
                            spec.worker_hostname_field: worker_hostname,
                        }
                    )
                    if updated == 0:
                        break
                except Exception:
                    logger.exception("Heartbeat update failed for %s(%s)", path, pk)
        finally:
            connections.close_all()

    thread = threading.Thread(
        target=_loop,
        name=f"async-hb-{spec.task_name}-{pk}",
        daemon=True,
    )
    thread.start()
    return stop_event, thread


def _flush_progress_task(instance: models.Model, spec: AsyncTaskSpec) -> bool:
    """Persist any pending debounced progress values to the database."""
    state = _get_progress_state(instance, spec.task_name)
    if not state["dirty"] or instance.pk is None:
        return False

    now = timezone.now()
    hostname = resolve_worker_hostname()
    pct = getattr(instance, spec.progress_pct_field)
    values: dict[str, Any] = {
        spec.progress_pct_field: pct,
        spec.heartbeat_at_field: now,
        spec.worker_hostname_field: hostname,
    }
    if state["dirty_text"]:
        values[spec.progress_text_field] = getattr(instance, spec.progress_text_field)

    type(instance).objects.filter(pk=instance.pk).update(**values)
    setattr(instance, spec.heartbeat_at_field, now)
    setattr(instance, spec.worker_hostname_field, hostname)
    state["last_flush_mono"] = time.monotonic()
    state["last_flushed_pct"] = pct
    state["dirty"] = False
    state["dirty_text"] = False
    return True


def _mark_failed(
    cls: type[models.Model],
    instance: models.Model,
    spec: AsyncTaskSpec,
    exc: Exception,
) -> None:
    _flush_progress_task(instance, spec)
    fail_status = getattr(instance, f"{spec.prefix}_classify_exception")(exc)
    fail_now = timezone.now()
    error_text = strip_nul(str(exc)) or type(exc).__name__
    tb_text = strip_nul(traceback.format_exc())
    fail_values = {
        spec.status_field: fail_status,
        spec.completed_at_field: fail_now,
        spec.error_field: error_text,
        spec.traceback_field: tb_text,
    }
    updated = cls.objects.filter(
        pk=instance.pk,
        **{spec.status_field: AsyncTaskStatus.IN_PROGRESS},
    ).update(**fail_values)
    if updated:
        _sync_fields(instance, fail_values)


def _should_retry_exception(
    instance: models.Model,
    spec: AsyncTaskSpec,
    exc: Exception,
    exec_ctx: CeleryExecutionContext | None,
) -> bool:
    if spec.max_retries <= 0 or not spec.retry_on:
        return False
    if not isinstance(exc, spec.retry_on):
        return False
    if exec_ctx is None or exec_ctx.retry_fn is None:
        return False
    if exec_ctx.retries >= spec.max_retries:
        return False
    return not getattr(instance, f"{spec.prefix}_is_cancelled")()


def _handle_continuation_result(
    cls: type[models.Model],
    instance: models.Model,
    spec: AsyncTaskSpec,
    continuation: AsyncTaskContinuation,
) -> Any:
    path = task_path_for(cls, spec.task_name)
    if getattr(instance, f"{spec.prefix}_is_cancelled")():
        logger.info("Skipping continuation for cancelled %s(%s)", path, instance.pk)
        return None

    _flush_progress_task(instance, spec)

    if continuation.dispatch is not None:
        dispatch_fn = continuation.dispatch

        def _run_custom_dispatch() -> Any:
            try:
                return dispatch_fn()
            except Exception as exc:
                marked = _mark_dispatch_failed(
                    cls,
                    instance,
                    spec,
                    instance.pk,
                    exc,
                    expected_statuses=(AsyncTaskStatus.IN_PROGRESS,),
                )
                if marked:
                    logger.exception(
                        "Failed to dispatch custom continuation for %s(%s)",
                        path,
                        instance.pk,
                    )
                    return None
                _safe_refresh_task_fields(instance, spec)
                raise

        transaction.on_commit(_run_custom_dispatch)
        return None

    return _continue_task(
        instance,
        spec,
        tuple(continuation.args),
        dict(continuation.kwargs or {}),
        countdown=continuation.countdown,
        apply_options=continuation.apply_options,
        use_on_commit=True,
        dispatcher=continuation.dispatcher,
    )


def _finalize_completed(
    cls: type[models.Model],
    instance: models.Model,
    spec: AsyncTaskSpec,
) -> None:
    path = task_path_for(cls, spec.task_name)
    state = _get_progress_state(instance, spec.task_name)
    complete_now = timezone.now()
    complete_values: dict[str, Any] = {
        spec.status_field: AsyncTaskStatus.COMPLETED,
        spec.completed_at_field: complete_now,
        spec.heartbeat_at_field: complete_now,
        spec.progress_pct_field: MAX_PROGRESS_PCT,
        spec.error_field: None,
        spec.traceback_field: None,
    }
    if state["dirty_text"]:
        complete_values[spec.progress_text_field] = getattr(
            instance,
            spec.progress_text_field,
        )
    updated = cls.objects.filter(
        pk=instance.pk,
        **{spec.status_field: AsyncTaskStatus.IN_PROGRESS},
    ).update(**complete_values)
    state["dirty"] = False
    state["dirty_text"] = False
    if updated:
        _sync_fields(instance, complete_values)
        getattr(instance, f"{spec.prefix}_on_complete")()
    else:
        logger.info(
            "Task %s(%s) completed work after concurrent transition; "
            "preserving existing status",
            path,
            instance.pk,
        )


def _cleanup_run_resources(
    stop_event: threading.Event | None,
    heartbeat_thread: threading.Thread | None,
    lock_id: int | None,
    path: str,
    pk: Any,
) -> None:
    if stop_event is not None and heartbeat_thread is not None:
        stop_event.set()
        heartbeat_thread.join(timeout=2.0)
    if lock_id is not None:
        try:
            _release_advisory_lock(lock_id)
        except Exception:
            logger.exception(
                "Failed to release advisory lock %s for %s(%s)",
                lock_id,
                path,
                pk,
            )


def _retry_with_celery(
    instance: models.Model,
    spec: AsyncTaskSpec,
    worker_hostname: str,
    exec_ctx: CeleryExecutionContext,
    exc: Exception,
) -> Any:
    assert exec_ctx.retry_fn is not None
    _flush_progress_task(instance, spec)
    type(instance).objects.filter(
        pk=instance.pk,
        **{spec.status_field: AsyncTaskStatus.IN_PROGRESS},
    ).update(
        **{
            spec.heartbeat_at_field: timezone.now(),
            spec.worker_hostname_field: worker_hostname,
        }
    )
    if exec_ctx.is_eager:
        return exec_ctx.retry_fn(
            exc=exc,
            max_retries=spec.max_retries,
            throw=False,
        )
    raise exec_ctx.retry_fn(exc=exc, max_retries=spec.max_retries) from exc


def _run_task(
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    path = task_path_for(cls, spec.task_name)
    exec_ctx = CURRENT_CELERY_EXECUTION.get()
    is_continuation = bool(exec_ctx is not None and exec_ctx.continuation)
    expected_status = (
        AsyncTaskStatus.IN_PROGRESS if is_continuation else AsyncTaskStatus.QUEUED
    )

    should_proceed, lock_id = _try_enter_advisory_lock(
        cls,
        pk,
        spec,
        expected_status=expected_status,
    )
    if not should_proceed:
        return None

    stop_event: threading.Event | None = None
    heartbeat_thread: threading.Thread | None = None
    try:
        if not _mark_in_progress(cls, pk, spec, continuation=is_continuation):
            logger.info(
                "Skipping %s(%s): row is not in %s state",
                path,
                pk,
                expected_status,
            )
            return None

        instance = cls.objects.filter(pk=pk).first()
        if instance is None:
            logger.warning("Row %s(%s) disappeared immediately after claim", path, pk)
            return None

        worker_hostname = (
            getattr(instance, spec.worker_hostname_field) or resolve_worker_hostname()
        )
        if spec.heartbeat_interval > 0:
            stop_event, heartbeat_thread = _start_heartbeat_thread(
                cls,
                pk,
                spec,
                worker_hostname,
            )

        try:
            result = getattr(instance, f"{spec.prefix}_run_async_impl")(*args, **kwargs)
        except Exception as exc:
            if _should_retry_exception(instance, spec, exc, exec_ctx):
                assert exec_ctx is not None
                return _retry_with_celery(
                    instance, spec, worker_hostname, exec_ctx, exc
                )
            _mark_failed(cls, instance, spec, exc)
            raise
    finally:
        _cleanup_run_resources(stop_event, heartbeat_thread, lock_id, path, pk)

    if isinstance(result, AsyncTaskContinuation):
        return _handle_continuation_result(cls, instance, spec, result)

    _finalize_completed(cls, instance, spec)
    return result


def _cancel_task(  # noqa: PLR0913 - mirrors cancel() explicit parameters
    instance: models.Model,
    spec: AsyncTaskSpec,
    reason: str = "Cancelled",
    *,
    terminate: bool = True,
    signal: str = "SIGTERM",
    revoker: Callable[..., Any] | None = None,
) -> bool:
    cls = type(instance)
    if instance.pk is None:
        return False

    now = timezone.now()
    clean_reason = strip_nul(reason) or "Cancelled"
    cancellable = (
        AsyncTaskStatus.PENDING,
        AsyncTaskStatus.QUEUED,
        AsyncTaskStatus.IN_PROGRESS,
    )

    with transaction.atomic():
        locked = cls.objects.select_for_update().filter(pk=instance.pk).first()
        if locked is None:
            return False
        if getattr(locked, spec.status_field) not in cancellable:
            return False
        task_id = getattr(locked, spec.task_id_field)
        cancel_values = {
            spec.status_field: AsyncTaskStatus.CANCELLED,
            spec.completed_at_field: now,
            spec.error_field: clean_reason,
        }
        updated = cls.objects.filter(
            pk=instance.pk,
            **{f"{spec.status_field}__in": cancellable},
        ).update(**cancel_values)

    if not updated:
        return False

    _sync_fields(instance, cancel_values)
    if task_id:
        if revoker is not None:
            try:
                revoker(task_id, terminate=terminate, signal=signal)
            except Exception:  # noqa: BLE001 - revoker errors must not roll back DB cancellation
                logger.warning(
                    "Custom revoker failed for task %s (DB status already CANCELLED)",
                    task_id,
                    exc_info=True,
                )
        else:
            from django_ergo.async_tasks.tasks import revoke_celery_task

            revoke_celery_task(task_id, terminate=terminate, signal=signal)

    getattr(instance, f"{spec.prefix}_on_cancelled")(clean_reason)
    return True


def _reset_task(instance: models.Model, spec: AsyncTaskSpec) -> None:
    values = _reset_values(spec, task_id=None)
    if instance.pk is not None:
        type(instance).objects.filter(pk=instance.pk).update(**values)
    _sync_fields(instance, values)
    _reset_progress_state(instance, spec.task_name)


def _on_progress_task(  # noqa: PLR0913 - explicit progress debounce controls
    instance: models.Model,
    spec: AsyncTaskSpec,
    progress_pct: int,
    text: str | None = None,
    *,
    force: bool = False,
    min_interval_seconds: float | None = None,
    min_pct_delta: int | None = None,
) -> int:
    clamped = max(MIN_PROGRESS_PCT, min(MAX_PROGRESS_PCT, int(progress_pct)))
    setattr(instance, spec.progress_pct_field, clamped)
    if text is not None:
        setattr(instance, spec.progress_text_field, strip_nul(text))

    state = _get_progress_state(instance, spec.task_name)
    now_mono = time.monotonic()
    eff_interval = (
        spec.progress_min_interval_seconds
        if min_interval_seconds is None
        else float(min_interval_seconds)
    )
    eff_delta = (
        spec.progress_min_pct_delta if min_pct_delta is None else int(min_pct_delta)
    )
    last_mono = state["last_flush_mono"]
    last_pct = state["last_flushed_pct"]

    should_flush = (
        force
        or clamped >= MAX_PROGRESS_PCT
        or last_mono is None
        or last_pct is None
        or abs(clamped - last_pct) >= eff_delta
        or (now_mono - last_mono) >= eff_interval
    )
    if not should_flush:
        state["dirty"] = True
        if text is not None:
            state["dirty_text"] = True
        return clamped

    now = timezone.now()
    hostname = resolve_worker_hostname()
    setattr(instance, spec.heartbeat_at_field, now)
    setattr(instance, spec.worker_hostname_field, hostname)
    update_fields = [
        spec.progress_pct_field,
        spec.heartbeat_at_field,
        spec.worker_hostname_field,
    ]
    if text is not None or state["dirty_text"]:
        update_fields.append(spec.progress_text_field)
    if instance.pk is not None:
        instance.save(update_fields=update_fields)
    state["last_flush_mono"] = now_mono
    state["last_flushed_pct"] = clamped
    state["dirty"] = False
    state["dirty_text"] = False
    return clamped


def _get_eta_remaining(instance: models.Model, spec: AsyncTaskSpec) -> float | None:
    if getattr(instance, spec.status_field) != AsyncTaskStatus.IN_PROGRESS:
        return None
    started_at = getattr(instance, spec.started_at_field)
    progress = getattr(instance, spec.progress_pct_field)
    if started_at is None or progress is None or progress <= MIN_PROGRESS_PCT:
        return None
    if progress >= MAX_PROGRESS_PCT:
        return 0.0
    elapsed = max(0.0, (timezone.now() - started_at).total_seconds())
    return elapsed * (MAX_PROGRESS_PCT - progress) / progress


def _get_eta_datetime(instance: models.Model, spec: AsyncTaskSpec) -> datetime | None:
    remaining = _get_eta_remaining(instance, spec)
    if remaining is None:
        return None
    return timezone.now() + timedelta(seconds=remaining)


def _is_cancelled_task(instance: models.Model, spec: AsyncTaskSpec) -> bool:
    if instance.pk is None:
        return getattr(instance, spec.status_field) == AsyncTaskStatus.CANCELLED
    return (
        type(instance)
        .objects.filter(
            pk=instance.pk,
            **{spec.status_field: AsyncTaskStatus.CANCELLED},
        )
        .exists()
    )


def _build_mixin_fields(spec: AsyncTaskSpec) -> dict[str, Any]:
    return {
        spec.status_field: models.CharField(
            max_length=32,
            choices=AsyncTaskStatus.choices,
            default=AsyncTaskStatus.PENDING,
            db_index=True,
        ),
        spec.started_at_field: models.DateTimeField(null=True, blank=True),
        spec.completed_at_field: models.DateTimeField(null=True, blank=True),
        spec.heartbeat_at_field: models.DateTimeField(null=True, blank=True),
        spec.worker_hostname_field: models.CharField(
            max_length=WORKER_HOSTNAME_MAX_LENGTH,
            blank=True,
            default="",
        ),
        spec.task_id_field: models.CharField(
            max_length=255,
            null=True,
            blank=True,
        ),
        spec.error_field: models.TextField(null=True, blank=True),
        spec.traceback_field: models.TextField(null=True, blank=True),
        spec.progress_pct_field: models.IntegerField(default=MIN_PROGRESS_PCT),
        spec.progress_text_field: models.TextField(null=True, blank=True),
    }


def _build_control_methods(spec: AsyncTaskSpec) -> dict[str, Any]:
    prefix = spec.prefix

    def cancel(
        self: models.Model,
        reason: str = "Cancelled",
        *,
        terminate: bool = True,
        signal: str = "SIGTERM",
        revoker: Callable[..., Any] | None = None,
    ) -> bool:
        return _cancel_task(
            self,
            spec,
            reason,
            terminate=terminate,
            signal=signal,
            revoker=revoker,
        )

    def is_cancelled(self: models.Model) -> bool:
        return _is_cancelled_task(self, spec)

    def reset(self: models.Model) -> None:
        _reset_task(self, spec)

    @classmethod
    def recover_stale_cls(  # noqa: PLR0913 - mirrors reap_stale_tasks keyword options
        cls: type[models.Model],
        *,
        stale_after: timedelta = timedelta(minutes=5),
        now: datetime | None = None,
        status: str = AsyncTaskStatus.TIMED_OUT,
        worker_hostname: str | None = None,
        queued_stale_after: timedelta | None = None,
        pks: Collection[Any] | None = None,
    ) -> list[Any]:
        return reap_stale_tasks(
            cls,
            spec.task_name,
            stale_after=stale_after,
            now=now,
            status=status,
            worker_hostname=worker_hostname,
            queued_stale_after=queued_stale_after,
            pks=pks,
        )

    return {
        f"{prefix}_cancel": cancel,
        f"{prefix}_is_cancelled": is_cancelled,
        f"{prefix}_is_cancel_requested": is_cancelled,
        f"{prefix}_reset": reset,
        f"{prefix}_recover_stale": recover_stale_cls,
    }


def _build_lifecycle_methods(spec: AsyncTaskSpec) -> dict[str, Any]:
    prefix = spec.prefix

    @classmethod
    def get_task_path(cls: type[models.Model]) -> str:
        return task_path_for(cls, spec.task_name)

    @classmethod
    def get_spec(cls: type[models.Model]) -> AsyncTaskSpec:
        return spec

    def start(
        self: models.Model,
        *args: Any,
        apply_options: Mapping[str, Any] | None = None,
        force: bool = False,
        use_on_commit: bool = True,
        dispatcher: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> str:
        return _start_task(
            self,
            spec,
            args,
            kwargs,
            apply_options=apply_options,
            force=force,
            use_on_commit=use_on_commit,
            dispatcher=dispatcher,
        )

    def continue_task(
        self: models.Model,
        *args: Any,
        countdown: float | None = None,
        apply_options: Mapping[str, Any] | None = None,
        use_on_commit: bool = True,
        dispatcher: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> str:
        return _continue_task(
            self,
            spec,
            args,
            kwargs,
            countdown=countdown,
            apply_options=apply_options,
            use_on_commit=use_on_commit,
            dispatcher=dispatcher,
        )

    @classmethod
    def mark_in_progress(
        cls: type[models.Model],
        pk: Any,
        *,
        continuation: bool = False,
        task_id: str | None = None,
        worker_hostname: str | None = None,
    ) -> bool:
        return _mark_in_progress(
            cls,
            pk,
            spec,
            continuation=continuation,
            task_id=task_id,
            worker_hostname=worker_hostname,
        )

    @classmethod
    def run(cls: type[models.Model], pk: Any, *args: Any, **kwargs: Any) -> Any:
        return _run_task(cls, pk, spec, args, kwargs)

    def run_async_impl(self: models.Model, *args: Any, **kwargs: Any) -> Any:
        msg = (
            f"{type(self).__name__} must implement "
            f"{spec.prefix}_run_async_impl(*args, **kwargs)."
        )
        raise NotImplementedError(msg)

    return {
        f"{prefix}_get_task_path": get_task_path,
        f"{prefix}_get_spec": get_spec,
        f"{prefix}_start": start,
        f"{prefix}_continue": continue_task,
        f"{prefix}_mark_in_progress": mark_in_progress,
        f"{prefix}_run": run,
        f"{prefix}_run_async_impl": run_async_impl,
        **_build_control_methods(spec),
    }


def _build_hook_and_eta_methods(spec: AsyncTaskSpec) -> dict[str, Any]:
    prefix = spec.prefix

    def on_progress(  # noqa: PLR0913 - explicit progress debounce overrides
        self: models.Model,
        progress_pct: int,
        text: str | None = None,
        *,
        force: bool = False,
        min_interval_seconds: float | None = None,
        min_pct_delta: int | None = None,
    ) -> int:
        return _on_progress_task(
            self,
            spec,
            progress_pct,
            text=text,
            force=force,
            min_interval_seconds=min_interval_seconds,
            min_pct_delta=min_pct_delta,
        )

    def flush_progress(self: models.Model) -> bool:
        return _flush_progress_task(self, spec)

    def on_complete(self: models.Model) -> None:
        return None

    def on_cancelled(self: models.Model, reason: str) -> None:
        return None

    def on_reaped(self: models.Model, reason: str) -> None:
        return None

    def classify_exception(self: models.Model, exc: Exception) -> str:
        return AsyncTaskStatus.FAILED

    def get_eta_remaining(self: models.Model) -> float | None:
        return _get_eta_remaining(self, spec)

    def get_eta_datetime(self: models.Model) -> datetime | None:
        return _get_eta_datetime(self, spec)

    return {
        f"{prefix}_on_progress": on_progress,
        f"{prefix}_flush_progress": flush_progress,
        f"{prefix}_on_complete": on_complete,
        f"{prefix}_on_cancelled": on_cancelled,
        f"{prefix}_on_reaped": on_reaped,
        f"{prefix}_classify_exception": classify_exception,
        f"{prefix}_get_eta_remaining": get_eta_remaining,
        f"{prefix}_get_eta_datetime": get_eta_datetime,
    }


def _resolve_execution_contract(
    *,
    preset: str | None,
    acks_late: bool | None,
    reject_on_worker_lost: bool | None,
    max_retries: int | None,
) -> tuple[bool, bool, int]:
    if preset is not None and preset not in EXECUTION_PRESETS:
        valid = ", ".join(sorted(EXECUTION_PRESETS))
        msg = f"Invalid async task preset {preset!r}: expected one of {valid}."
        raise ValueError(msg)

    if preset == AsyncTaskPreset.NON_IDEMPOTENT_PAID:
        if acks_late is True:
            msg = "preset='non_idempotent_paid' forbids acks_late=True."
            raise ValueError(msg)
        if reject_on_worker_lost is True:
            msg = "preset='non_idempotent_paid' forbids reject_on_worker_lost=True."
            raise ValueError(msg)
        if max_retries is not None and max_retries > 0:
            msg = "preset='non_idempotent_paid' forbids max_retries > 0."
            raise ValueError(msg)
        return False, False, 0

    defaults = EXECUTION_PRESETS.get(preset or "", {})
    resolved_acks_late = (
        bool(defaults.get("acks_late", False)) if acks_late is None else bool(acks_late)
    )
    resolved_reject = (
        bool(defaults.get("reject_on_worker_lost", False))
        if reject_on_worker_lost is None
        else bool(reject_on_worker_lost)
    )
    resolved_retries = (
        int(defaults.get("max_retries", 0)) if max_retries is None else int(max_retries)
    )
    return resolved_acks_late, resolved_reject, resolved_retries


def _validate_time_limits(
    soft_time_limit: int | None,
    time_limit: int | None,
) -> None:
    if soft_time_limit is not None and soft_time_limit <= 0:
        msg = f"soft_time_limit must be > 0, got {soft_time_limit!r}."
        raise ValueError(msg)
    if time_limit is not None and time_limit <= 0:
        msg = f"time_limit must be > 0, got {time_limit!r}."
        raise ValueError(msg)
    if (
        soft_time_limit is not None
        and time_limit is not None
        and soft_time_limit > time_limit
    ):
        msg = (
            f"soft_time_limit ({soft_time_limit}) cannot exceed "
            f"time_limit ({time_limit})."
        )
        raise ValueError(msg)


def _validate_mixin_options(  # noqa: PLR0913 - validates public factory options
    *,
    heartbeat_interval: float,
    max_retries: int,
    soft_time_limit: int | None,
    time_limit: int | None,
    retry_on: Sequence[type[BaseException]],
    advisory_lock_key: str | Callable[[models.Model], str] | None,
    progress_min_interval_seconds: float,
    progress_min_pct_delta: int,
) -> tuple[type[BaseException], ...]:
    if heartbeat_interval < 0:
        msg = f"heartbeat_interval must be >= 0, got {heartbeat_interval!r}."
        raise ValueError(msg)
    if max_retries < 0:
        msg = f"max_retries must be >= 0, got {max_retries!r}."
        raise ValueError(msg)
    if progress_min_interval_seconds < 0:
        msg = (
            "progress_min_interval_seconds must be >= 0, "
            f"got {progress_min_interval_seconds!r}."
        )
        raise ValueError(msg)
    if progress_min_pct_delta < 0:
        msg = f"progress_min_pct_delta must be >= 0, got {progress_min_pct_delta!r}."
        raise ValueError(msg)
    _validate_time_limits(soft_time_limit, time_limit)
    retry_tuple = tuple(retry_on)
    for exc_type in retry_tuple:
        if not isinstance(exc_type, type) or not issubclass(exc_type, BaseException):
            msg = f"retry_on entries must be exception classes, got {exc_type!r}."
            raise TypeError(msg)
    if advisory_lock_key is not None and not callable(advisory_lock_key):
        if not isinstance(advisory_lock_key, str) or not advisory_lock_key:
            msg = "advisory_lock_key must be a non-empty string, a callable, or None."
            raise ValueError(msg)
    return retry_tuple


def make_async_task_mixin(  # noqa: PLR0913 - public factory exposes explicit Celery options
    task_name: str,
    *,
    heartbeat_interval: float = 0.0,
    allow_restart: bool = True,
    preset: str | None = None,
    acks_late: bool | None = None,
    reject_on_worker_lost: bool | None = None,
    max_retries: int | None = None,
    soft_time_limit: int | None = None,
    time_limit: int | None = None,
    retry_on: tuple[type[BaseException], ...] = (),
    advisory_lock_key: str | Callable[[models.Model], str] | None = None,
    progress_min_interval_seconds: float = DEFAULT_PROGRESS_MIN_INTERVAL_SECONDS,
    progress_min_pct_delta: int = DEFAULT_PROGRESS_MIN_PCT_DELTA,
) -> type[models.Model]:
    """Create an abstract Django model mixin tracking a Celery-backed async task.

    Parameters
    ----------
    task_name:
        Lowercase identifier (e.g. ``"render"`` or ``"transcribe"``). All fields and
        methods are prefixed with ``async_{task_name}_`` so multiple mixins can be
        combined on the same model without collisions.
    heartbeat_interval:
        Optional background heartbeat interval in seconds while ``run_async_impl``
        executes. Set ``0.0`` (default) to disable background heartbeat threads and
        rely on ``on_progress()`` heartbeats.
    allow_restart:
        When ``True`` (default), calling ``start()`` on a terminal task automatically
        resets state and starts a fresh run. When ``False``, ``start()`` raises
        ``AsyncTaskInvalidStateError`` unless ``force=True`` or ``reset()`` is called.
    preset:
        Optional execution contract preset: ``"idempotent"`` (``acks_late=True,
        reject_on_worker_lost=True``) or ``"non_idempotent_paid"`` (enforces
        ``acks_late=False, reject_on_worker_lost=False, max_retries=0`` for paid
        LLM batch tasks).
    acks_late:
        When ``True``, dispatches via an ``acks_late=True`` shared Celery task.
    reject_on_worker_lost:
        When ``True`` (with ``acks_late=True``), dispatches via the idempotent shared
        Celery task configured with ``reject_on_worker_lost=True``.
    max_retries:
        Maximum automatic retries when an exception matching ``retry_on`` is raised.
    soft_time_limit:
        Optional per-task Celery ``soft_time_limit`` in seconds forwarded via
        ``apply_async``.
    time_limit:
        Optional per-task Celery ``time_limit`` in seconds forwarded via
        ``apply_async``.
    retry_on:
        Tuple of exception classes eligible for automatic Celery retries up to
        ``max_retries``.
    advisory_lock_key:
        Optional static key string or ``callable(instance) -> str``. When set, the
        runner acquires a PostgreSQL session advisory lock (``pg_try_advisory_lock``)
        for the duration of execution (with an in-process fallback on non-PostgreSQL
        backends) and skips safely without corrupting state if already held.
    progress_min_interval_seconds:
        Minimum wall-clock seconds between debounced ``on_progress()`` DB writes
        (default ``1.0``).
    progress_min_pct_delta:
        Minimum percentage-point delta to trigger an immediate ``on_progress()`` DB
        write before ``progress_min_interval_seconds`` elapses (default ``5``).
    """
    clean_name = validate_task_name(task_name)
    resolved_acks_late, resolved_reject, resolved_retries = _resolve_execution_contract(
        preset=preset,
        acks_late=acks_late,
        reject_on_worker_lost=reject_on_worker_lost,
        max_retries=max_retries,
    )
    retry_tuple = _validate_mixin_options(
        heartbeat_interval=heartbeat_interval,
        max_retries=resolved_retries,
        soft_time_limit=soft_time_limit,
        time_limit=time_limit,
        retry_on=retry_on,
        advisory_lock_key=advisory_lock_key,
        progress_min_interval_seconds=progress_min_interval_seconds,
        progress_min_pct_delta=progress_min_pct_delta,
    )

    spec = AsyncTaskSpec(
        task_name=clean_name,
        prefix=f"async_{clean_name}",
        heartbeat_interval=float(heartbeat_interval),
        allow_restart=bool(allow_restart),
        preset=preset,
        acks_late=resolved_acks_late,
        reject_on_worker_lost=resolved_reject,
        max_retries=resolved_retries,
        soft_time_limit=soft_time_limit,
        time_limit=time_limit,
        retry_on=retry_tuple,
        advisory_lock_key=advisory_lock_key,
        progress_min_interval_seconds=float(progress_min_interval_seconds),
        progress_min_pct_delta=int(progress_min_pct_delta),
    )

    class Meta:
        abstract = True

    class_name = f"Async{_to_pascal_case(clean_name)}TaskMixin"
    attrs: dict[str, Any] = {
        "__module__": __name__,
        "__qualname__": class_name,
        "Meta": Meta,
        TASK_NAME_ATTR: clean_name,
        "_django_ergo_async_task_spec": spec,
        **_build_mixin_fields(spec),
        **_build_lifecycle_methods(spec),
        **_build_hook_and_eta_methods(spec),
    }

    return type(class_name, (models.Model,), attrs)
