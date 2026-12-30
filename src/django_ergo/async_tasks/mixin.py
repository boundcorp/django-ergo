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
from django.db.models import Q
from django.db.models import Value
from django.db.models import When
from django.db.models.functions import Coalesce
from django.db.models.functions import Greatest
from django.utils import timezone

from django_ergo.async_tasks.reaper import reap_stale_tasks
from django_ergo.async_tasks.registry import TASK_NAME_ATTR
from django_ergo.async_tasks.types import ACTIVE_STATUSES
from django_ergo.async_tasks.types import APP_RETRIES_HEADER
from django_ergo.async_tasks.types import CLAIM_TOKEN_HANDOFF
from django_ergo.async_tasks.types import CLAIM_TOKEN_MAX_LENGTH
from django_ergo.async_tasks.types import CLAIM_TOKEN_OWNER_PREFIX
from django_ergo.async_tasks.types import CLAIM_TOKEN_PENDING
from django_ergo.async_tasks.types import CLAIM_TOKEN_RETRY_PENDING_PREFIX
from django_ergo.async_tasks.types import CURRENT_CELERY_EXECUTION
from django_ergo.async_tasks.types import CURRENT_CELERY_TASK_ID
from django_ergo.async_tasks.types import CURRENT_DISPATCH_EXECUTION_FLAG
from django_ergo.async_tasks.types import DEFAULT_LEASE_TIMEOUT_SECONDS
from django_ergo.async_tasks.types import DEFAULT_PROGRESS_MIN_INTERVAL_SECONDS
from django_ergo.async_tasks.types import DEFAULT_PROGRESS_MIN_PCT_DELTA
from django_ergo.async_tasks.types import EXECUTION_PRESETS
from django_ergo.async_tasks.types import LEASE_DEFERRALS_HEADER
from django_ergo.async_tasks.types import MAX_PROGRESS_PCT
from django_ergo.async_tasks.types import MIN_PROGRESS_PCT
from django_ergo.async_tasks.types import RUN_ID_MAX_LENGTH
from django_ergo.async_tasks.types import STARTABLE_STATUSES
from django_ergo.async_tasks.types import TERMINAL_STATUSES
from django_ergo.async_tasks.types import WORKER_HOSTNAME_MAX_LENGTH
from django_ergo.async_tasks.types import AsyncTaskAlreadyRunningError
from django_ergo.async_tasks.types import AsyncTaskContinuation
from django_ergo.async_tasks.types import AsyncTaskInvalidStateError
from django_ergo.async_tasks.types import AsyncTaskLeaseActiveError
from django_ergo.async_tasks.types import AsyncTaskPreset
from django_ergo.async_tasks.types import AsyncTaskSpec
from django_ergo.async_tasks.types import AsyncTaskStatus
from django_ergo.async_tasks.types import CeleryExecutionContext
from django_ergo.async_tasks.types import ExecutionLease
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
_PROGRESS_STORE_LOCK = threading.Lock()
_PROGRESS_STATE_ATTR = "_django_ergo_progress_state"
_ACTIVE_LEASE_ATTR = "_django_ergo_active_leases"
_HANDOFF_AUTH_ATTR = "_django_ergo_handoff_auth"
_MIN_RECLAIM_BACKOFF_SECONDS = 0.5


def _to_pascal_case(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_") if part)


def _make_owner_token(retry_generation: int = 0) -> str:
    gen = max(0, int(retry_generation))
    if gen > 0:
        return f"{CLAIM_TOKEN_OWNER_PREFIX}{gen}:{uuid.uuid4().hex}"
    return f"{CLAIM_TOKEN_OWNER_PREFIX}{uuid.uuid4().hex}"


def _parse_retry_generation(claim_token: str | None) -> int:
    if not claim_token:
        return 0
    if claim_token.startswith(CLAIM_TOKEN_RETRY_PENDING_PREFIX):
        raw_gen = claim_token[len(CLAIM_TOKEN_RETRY_PENDING_PREFIX) :]
    elif claim_token.startswith(CLAIM_TOKEN_OWNER_PREFIX):
        rest = claim_token[len(CLAIM_TOKEN_OWNER_PREFIX) :]
        if ":" not in rest:
            return 0
        raw_gen, _, _ = rest.partition(":")
    else:
        return 0
    try:
        return max(0, int(raw_gen))
    except ValueError:
        return 0


def _mark_dispatch_execution_entered() -> None:
    flag = CURRENT_DISPATCH_EXECUTION_FLAG.get()
    if flag is not None:
        flag[0] = True


def _get_active_lease(
    instance: models.Model,
    task_name: str,
) -> ExecutionLease | None:
    store = getattr(instance, _ACTIVE_LEASE_ATTR, None)
    if isinstance(store, dict):
        lease = store.get(task_name)
        if isinstance(lease, ExecutionLease):
            return lease
    return None


def _set_active_lease(
    instance: models.Model,
    task_name: str,
    lease: ExecutionLease,
) -> None:
    store = getattr(instance, _ACTIVE_LEASE_ATTR, None)
    if not isinstance(store, dict):
        store = {}
        setattr(instance, _ACTIVE_LEASE_ATTR, store)
    store[task_name] = lease


def _get_handoff_auth(
    instance: models.Model,
    task_name: str,
) -> str | None:
    store = getattr(instance, _HANDOFF_AUTH_ATTR, None)
    if isinstance(store, dict):
        run_id = store.get(task_name)
        if isinstance(run_id, str) and run_id:
            return run_id
    return None


def _set_handoff_auth(
    instance: models.Model,
    task_name: str,
    run_id: str,
) -> None:
    store = getattr(instance, _HANDOFF_AUTH_ATTR, None)
    if not isinstance(store, dict):
        store = {}
        setattr(instance, _HANDOFF_AUTH_ATTR, store)
    store[task_name] = run_id


def _clear_handoff_auth(instance: models.Model, task_name: str) -> None:
    store = getattr(instance, _HANDOFF_AUTH_ATTR, None)
    if isinstance(store, dict):
        store.pop(task_name, None)


def _sync_fields(instance: models.Model, values: Mapping[str, Any]) -> None:
    for field_name, value in values.items():
        setattr(instance, field_name, value)


def _get_progress_state(
    instance: models.Model,
    spec: AsyncTaskSpec,
) -> dict[str, Any]:
    with _PROGRESS_STORE_LOCK:
        store = getattr(instance, _PROGRESS_STATE_ATTR, None)
        if not isinstance(store, dict):
            store = {}
            setattr(instance, _PROGRESS_STATE_ATTR, store)
        state = store.get(spec.task_name)
        if state is None:
            raw_pct = getattr(instance, spec.progress_pct_field, MIN_PROGRESS_PCT)
            initial_pct = max(
                MIN_PROGRESS_PCT,
                min(MAX_PROGRESS_PCT, int(raw_pct or MIN_PROGRESS_PCT)),
            )
            state = {
                "lock": threading.Lock(),
                "max_pct": initial_pct,
                "last_flush_mono": None,
                "last_flushed_pct": None,
                "dirty": False,
                "dirty_text": False,
                "pending_text": None,
            }
            store[spec.task_name] = state
        return state


def _reset_progress_state(instance: models.Model, task_name: str) -> None:
    with _PROGRESS_STORE_LOCK:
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
        spec.run_id_field: "",
        spec.claim_token_field: "",
    }


def _queued_values(
    spec: AsyncTaskSpec,
    *,
    task_id: str,
    run_id: str,
) -> dict[str, Any]:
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
        spec.run_id_field: run_id,
        spec.claim_token_field: "",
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


def _raise_leased_start_rejected(
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    lease: ExecutionLease,
    *,
    force: bool,
) -> None:
    if (
        not force
        and cls.objects.filter(**_lease_control_filters(pk, spec, lease)).exists()
    ):
        msg = (
            f"Async task {task_path_for(cls, spec.task_name)}({pk}) is "
            f"already active (status={AsyncTaskStatus.IN_PROGRESS}, "
            f"task_id={lease.task_id})."
        )
        raise AsyncTaskAlreadyRunningError(msg)
    msg = (
        f"Async task {task_path_for(cls, spec.task_name)}({pk}) cannot start "
        "(execution lease is no longer active or run ownership changed)."
    )
    raise AsyncTaskInvalidStateError(msg)


def _apply_start_transition(  # noqa: PLR0913 - explicit atomic CAS start parameters
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    queued_values: Mapping[str, Any],
    *,
    lease: ExecutionLease | None,
    force: bool,
) -> None:
    if lease is not None:
        updated = cls.objects.filter(
            **_lease_control_filters(pk, spec, lease),
        ).update(**queued_values)
        if not updated:
            _raise_leased_start_rejected(cls, pk, spec, lease, force=True)
        return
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


def _mark_dispatch_failed(  # noqa: PLR0913 - explicit DB CAS parameters
    cls: type[models.Model],
    instance: models.Model,
    spec: AsyncTaskSpec,
    pk: Any,
    exc: Exception,
    *,
    expected_statuses: tuple[str, ...],
    task_id: str | None = None,
    run_id: str | None = None,
    expected_claim_token: str | None = None,
) -> bool:
    """Atomically mark an un-claimed or continuing row FAILED after dispatch failure.

    Returns True when this call transitioned the row to FAILED, False if the row
    was deleted, cancelled, superseded, or already claimed.
    """
    fail_now = timezone.now()
    error_text = strip_nul(str(exc)) or type(exc).__name__
    tb_text = strip_nul(traceback.format_exc())
    fail_values = {
        spec.status_field: AsyncTaskStatus.FAILED,
        spec.completed_at_field: fail_now,
        spec.error_field: error_text,
        spec.traceback_field: tb_text,
        spec.claim_token_field: "",
    }
    filters: dict[str, Any] = {
        "pk": pk,
        f"{spec.status_field}__in": expected_statuses,
    }
    if task_id is not None:
        filters[spec.task_id_field] = task_id
    if run_id:
        filters[spec.run_id_field] = run_id
    if expected_claim_token is not None:
        filters[spec.claim_token_field] = expected_claim_token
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
    run_id: str,
    expected_claim_token: str,
    effective_options: dict[str, Any],
    continuation: bool,
    expected_statuses: tuple[str, ...],
    dispatcher: Callable[..., Any] | None = None,
) -> Any:
    meta = model_meta(cls)
    path = task_path_for(cls, spec.task_name)
    execution_flag = [False]
    flag_token = CURRENT_DISPATCH_EXECUTION_FLAG.set(execution_flag)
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
        if execution_flag[0]:
            _safe_refresh_task_fields(instance, spec)
            raise
        try:
            marked = _mark_dispatch_failed(
                cls,
                instance,
                spec,
                pk,
                exc,
                expected_statuses=expected_statuses,
                task_id=task_id,
                run_id=run_id,
                expected_claim_token=expected_claim_token,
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
        logger.warning(
            "Failed to dispatch async task %s(%s) [task_id=%s]; row was already "
            "deleted, cancelled, or superseded (0 rows updated)",
            path,
            pk,
            task_id,
            exc_info=True,
        )
        _safe_refresh_task_fields(instance, spec)
        return None
    finally:
        CURRENT_DISPATCH_EXECUTION_FLAG.reset(flag_token)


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

    pk = instance.pk
    lease = _get_active_lease(instance, spec.task_name)
    if lease is not None and not force:
        _raise_leased_start_rejected(cls, pk, spec, lease, force=False)

    task_id, effective_options = _build_effective_apply_options(spec, apply_options)
    run_id = uuid.uuid4().hex

    def _enqueue() -> Any:
        return _dispatch_with_failure_guard(
            cls,
            instance,
            spec,
            pk,
            args=args,
            kwargs=kwargs,
            task_id=task_id,
            run_id=run_id,
            expected_claim_token="",
            effective_options=effective_options,
            continuation=False,
            expected_statuses=(AsyncTaskStatus.PENDING, AsyncTaskStatus.QUEUED),
            dispatcher=dispatcher,
        )

    with transaction.atomic():
        queued_values = _queued_values(spec, task_id=task_id, run_id=run_id)
        _apply_start_transition(
            cls,
            pk,
            spec,
            queued_values,
            lease=lease,
            force=force,
        )
        _sync_fields(instance, queued_values)
        _clear_handoff_auth(instance, spec.task_name)
        _reset_progress_state(instance, spec.task_name)
        if use_on_commit:
            transaction.on_commit(_enqueue)

    if not use_on_commit:
        _enqueue()

    return task_id


def _continuation_owner_filters(
    instance: models.Model,
    spec: AsyncTaskSpec,
) -> tuple[dict[str, Any], str]:
    handoff_run_id = _get_handoff_auth(instance, spec.task_name)
    if handoff_run_id is not None:
        return (
            {
                "pk": instance.pk,
                spec.status_field: AsyncTaskStatus.IN_PROGRESS,
                spec.run_id_field: handoff_run_id,
                spec.claim_token_field: CLAIM_TOKEN_HANDOFF,
            },
            handoff_run_id,
        )

    lease = _get_active_lease(instance, spec.task_name)
    if lease is not None:
        return (
            {
                "pk": instance.pk,
                spec.status_field: AsyncTaskStatus.IN_PROGRESS,
                spec.run_id_field: lease.run_id,
                spec.claim_token_field: lease.claim_token,
            },
            lease.run_id,
        )

    inst_claim = getattr(instance, spec.claim_token_field, "") or ""
    inst_run_id = getattr(instance, spec.run_id_field, "") or ""
    filters: dict[str, Any] = {
        "pk": instance.pk,
        spec.status_field: AsyncTaskStatus.IN_PROGRESS,
    }
    if inst_run_id:
        filters[spec.run_id_field] = inst_run_id
    if inst_claim.startswith(CLAIM_TOKEN_OWNER_PREFIX):
        filters[spec.claim_token_field] = inst_claim
    else:
        filters[f"{spec.claim_token_field}__in"] = ("", CLAIM_TOKEN_HANDOFF)
    return filters, inst_run_id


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
    owner_filters, run_id = _continuation_owner_filters(instance, spec)

    # Atomically consume active owner/handoff state into pending expected delivery.
    now = timezone.now()
    updated = cls.objects.filter(**owner_filters).update(
        **{
            spec.task_id_field: task_id,
            spec.claim_token_field: CLAIM_TOKEN_PENDING,
            spec.heartbeat_at_field: now,
        }
    )
    if not updated:
        msg = (
            f"Async task {task_path_for(cls, spec.task_name)}({pk}) cannot enqueue "
            "a continuation (not IN_PROGRESS or run ownership changed)."
        )
        raise AsyncTaskInvalidStateError(msg)
    setattr(instance, spec.task_id_field, task_id)
    setattr(instance, spec.claim_token_field, CLAIM_TOKEN_PENDING)
    setattr(instance, spec.heartbeat_at_field, now)
    _clear_handoff_auth(instance, spec.task_name)

    def _enqueue_next() -> Any:
        return _dispatch_with_failure_guard(
            cls,
            instance,
            spec,
            pk,
            args=args,
            kwargs=kwargs,
            task_id=task_id,
            run_id=run_id,
            expected_claim_token=CLAIM_TOKEN_PENDING,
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


def _defer_active_lease(  # noqa: PLR0913 - explicit lease deferral context
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    *,
    delivery_task_id: str,
    exec_ctx: CeleryExecutionContext | None,
    last_activity: datetime | None,
    now: datetime,
) -> Any:
    path = task_path_for(cls, spec.task_name)
    lease_td = timedelta(seconds=spec.lease_timeout)
    if last_activity is not None:
        remaining = (last_activity + lease_td - now).total_seconds()
        countdown = max(
            _MIN_RECLAIM_BACKOFF_SECONDS,
            min(remaining, spec.lease_timeout),
        )
    else:
        countdown = max(_MIN_RECLAIM_BACKOFF_SECONDS, min(30.0, spec.lease_timeout))

    msg = (
        f"Async task {path}({pk}) [task_id={delivery_task_id}] still has an "
        f"active worker lease; deferring redelivery by {countdown:.1f}s."
    )
    lease_exc = AsyncTaskLeaseActiveError(msg)
    _mark_dispatch_execution_entered()
    if exec_ctx is not None and exec_ctx.retry_fn is not None and not exec_ctx.is_eager:
        next_headers = dict(exec_ctx.headers)
        next_headers[LEASE_DEFERRALS_HEADER] = exec_ctx.lease_deferrals + 1
        next_headers[APP_RETRIES_HEADER] = exec_ctx.effective_app_retries
        raise exec_ctx.retry_fn(
            exc=lease_exc,
            countdown=countdown,
            max_retries=None,
            headers=next_headers,
        ) from lease_exc
    raise lease_exc


def _try_enter_advisory_lock(  # noqa: PLR0913 - explicit lock & redelivery parameters
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    *,
    expected_statuses: tuple[str, ...],
    delivery_task_id: str | None = None,
    exec_ctx: CeleryExecutionContext | None = None,
) -> tuple[bool, int | None]:
    if spec.advisory_lock_key is None:
        return True, None
    instance = cls.objects.filter(pk=pk).first()
    if (
        instance is None
        or getattr(instance, spec.status_field) not in expected_statuses
    ):
        return False, None
    raw_key = (
        spec.advisory_lock_key(instance)
        if callable(spec.advisory_lock_key)
        else spec.advisory_lock_key
    )
    lock_id = advisory_lock_id(str(raw_key))
    if not _acquire_advisory_lock(lock_id):
        if (
            spec.reject_on_worker_lost
            and delivery_task_id
            and getattr(instance, spec.status_field) == AsyncTaskStatus.IN_PROGRESS
            and getattr(instance, spec.task_id_field) == delivery_task_id
        ):
            last_activity = getattr(instance, spec.heartbeat_at_field) or getattr(
                instance,
                spec.started_at_field,
            )
            _defer_active_lease(
                cls,
                pk,
                spec,
                delivery_task_id=delivery_task_id,
                exec_ctx=exec_ctx,
                last_activity=last_activity,
                now=timezone.now(),
            )
        logger.warning(
            "Skipping %s(%s): advisory lock %r (%s) is already held",
            task_path_for(cls, spec.task_name),
            pk,
            raw_key,
            lock_id,
        )
        return False, None
    return True, lock_id


def _resolve_claim_identity(
    *,
    task_id: str | None,
    exec_ctx: CeleryExecutionContext | None,
    allow_direct: bool,
) -> tuple[str | None, bool, bool]:
    """Return ``(delivery_task_id, is_direct_mode, refused)`` for worker claiming."""
    is_celery_delivery = exec_ctx is not None and not exec_ctx.called_directly
    delivery_task_id = (
        task_id
        if task_id is not None
        else (
            (exec_ctx.task_id if exec_ctx is not None else None)
            or CURRENT_CELERY_TASK_ID.get()
        )
    )
    if is_celery_delivery and not delivery_task_id:
        return None, False, True
    if delivery_task_id:
        return delivery_task_id, False, False
    is_direct = allow_direct or exec_ctx is None or exec_ctx.called_directly
    return None, is_direct, not is_direct


def _claim_initial_delivery(  # noqa: PLR0913 - explicit claim CAS arguments
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    *,
    delivery_task_id: str | None,
    is_direct: bool,
    resolved_hostname: str,
    now: datetime,
) -> str | None:
    new_claim_token = _make_owner_token()
    fallback_run_id = uuid.uuid4().hex
    filters: dict[str, Any] = {
        "pk": pk,
        spec.status_field: AsyncTaskStatus.QUEUED,
        spec.claim_token_field: "",
    }
    if not is_direct:
        filters[spec.task_id_field] = delivery_task_id

    updates: dict[str, Any] = {
        spec.status_field: AsyncTaskStatus.IN_PROGRESS,
        spec.claim_token_field: new_claim_token,
        spec.run_id_field: Case(
            When(**{spec.run_id_field: ""}, then=Value(fallback_run_id)),
            default=F(spec.run_id_field),
            output_field=models.CharField(),
        ),
        spec.started_at_field: now,
        spec.heartbeat_at_field: now,
        spec.worker_hostname_field: resolved_hostname,
        spec.completed_at_field: None,
        spec.error_field: None,
        spec.traceback_field: None,
        spec.progress_pct_field: MIN_PROGRESS_PCT,
        spec.progress_text_field: None,
    }
    claimed = cls.objects.filter(**filters).update(**updates)
    return new_claim_token if claimed > 0 else None


def _claim_continuation_delivery(  # noqa: PLR0913 - explicit claim CAS arguments
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    *,
    delivery_task_id: str | None,
    is_direct: bool,
    resolved_hostname: str,
    now: datetime,
    expected_claim_token: str = CLAIM_TOKEN_PENDING,
    retry_generation: int = 0,
) -> str | None:
    effective_gen = max(
        0,
        int(retry_generation),
        _parse_retry_generation(expected_claim_token),
    )
    new_claim_token = _make_owner_token(retry_generation=effective_gen)
    fallback_run_id = uuid.uuid4().hex
    filters: dict[str, Any] = {
        "pk": pk,
        spec.status_field: AsyncTaskStatus.IN_PROGRESS,
        spec.claim_token_field: expected_claim_token,
    }
    if not is_direct:
        filters[spec.task_id_field] = delivery_task_id

    updates: dict[str, Any] = {
        spec.status_field: AsyncTaskStatus.IN_PROGRESS,
        spec.claim_token_field: new_claim_token,
        spec.run_id_field: Case(
            When(**{spec.run_id_field: ""}, then=Value(fallback_run_id)),
            default=F(spec.run_id_field),
            output_field=models.CharField(),
        ),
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
    claimed = cls.objects.filter(**filters).update(**updates)
    return new_claim_token if claimed > 0 else None


def _try_reclaim_idempotent_redelivery(  # noqa: PLR0913 - explicit reclaim inputs
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    *,
    delivery_task_id: str,
    resolved_hostname: str,
    exec_ctx: CeleryExecutionContext | None,
    now: datetime,
) -> str | None:
    row = (
        cls.objects.filter(pk=pk)
        .values(
            spec.status_field,
            spec.task_id_field,
            spec.claim_token_field,
            spec.heartbeat_at_field,
            spec.started_at_field,
        )
        .first()
    )
    if (
        row is None
        or row[spec.status_field] != AsyncTaskStatus.IN_PROGRESS
        or row[spec.task_id_field] != delivery_task_id
    ):
        return None
    prior_claim = row[spec.claim_token_field] or ""
    if prior_claim in (CLAIM_TOKEN_PENDING, CLAIM_TOKEN_HANDOFF):
        return None

    cutoff = now - timedelta(seconds=spec.lease_timeout)
    expired_q = (
        Q(**{f"{spec.heartbeat_at_field}__lt": cutoff})
        | Q(
            **{
                f"{spec.heartbeat_at_field}__isnull": True,
                f"{spec.started_at_field}__lt": cutoff,
            }
        )
        | Q(
            **{
                f"{spec.heartbeat_at_field}__isnull": True,
                f"{spec.started_at_field}__isnull": True,
            }
        )
    )
    header_app_retries = exec_ctx.effective_app_retries if exec_ctx is not None else 0
    reclaimed_retry_generation = max(
        header_app_retries,
        _parse_retry_generation(prior_claim),
    )
    new_claim_token = _make_owner_token(retry_generation=reclaimed_retry_generation)
    fallback_run_id = uuid.uuid4().hex
    reclaimed = cls.objects.filter(
        expired_q,
        pk=pk,
        **{
            spec.status_field: AsyncTaskStatus.IN_PROGRESS,
            spec.task_id_field: delivery_task_id,
            spec.claim_token_field: prior_claim,
        },
    ).update(
        **{
            spec.claim_token_field: new_claim_token,
            spec.run_id_field: Case(
                When(**{spec.run_id_field: ""}, then=Value(fallback_run_id)),
                default=F(spec.run_id_field),
                output_field=models.CharField(),
            ),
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
    )
    if reclaimed > 0:
        logger.info(
            "Reclaimed expired lease for idempotent task %s(%s) [task_id=%s]",
            task_path_for(cls, spec.task_name),
            pk,
            delivery_task_id,
        )
        return new_claim_token

    current = (
        cls.objects.filter(pk=pk)
        .values(
            spec.status_field,
            spec.task_id_field,
            spec.claim_token_field,
            spec.heartbeat_at_field,
            spec.started_at_field,
        )
        .first()
    )
    if (
        current is not None
        and current[spec.status_field] == AsyncTaskStatus.IN_PROGRESS
        and current[spec.task_id_field] == delivery_task_id
        and (current[spec.claim_token_field] or "")
        not in (CLAIM_TOKEN_PENDING, CLAIM_TOKEN_HANDOFF)
    ):
        last_activity = (
            current[spec.heartbeat_at_field] or current[spec.started_at_field]
        )
        _defer_active_lease(
            cls,
            pk,
            spec,
            delivery_task_id=delivery_task_id,
            exec_ctx=exec_ctx,
            last_activity=last_activity,
            now=now,
        )
    return None


def _claim_for_execution(  # noqa: PLR0913 - explicit claim identity and mode
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    *,
    continuation: bool = False,
    task_id: str | None = None,
    worker_hostname: str | None = None,
    allow_direct: bool = False,
    allow_idempotent_reclaim: bool = False,
    exec_ctx: CeleryExecutionContext | None = None,
) -> str | None:
    now = timezone.now()
    ctx = exec_ctx if exec_ctx is not None else CURRENT_CELERY_EXECUTION.get()
    delivery_task_id, is_direct, refused = _resolve_claim_identity(
        task_id=task_id,
        exec_ctx=ctx,
        allow_direct=allow_direct,
    )
    if refused:
        logger.warning(
            "Refusing claim for %s(%s): Celery delivery missing task_id",
            task_path_for(cls, spec.task_name),
            pk,
        )
        return None
    resolved_hostname = resolve_worker_hostname(worker_hostname)

    app_retries = ctx.effective_app_retries if ctx is not None else 0
    if continuation:
        expected_claim_token = (
            f"{CLAIM_TOKEN_RETRY_PENDING_PREFIX}{app_retries}"
            if app_retries > 0
            else CLAIM_TOKEN_PENDING
        )
        claim_token = _claim_continuation_delivery(
            cls,
            pk,
            spec,
            delivery_task_id=delivery_task_id,
            is_direct=is_direct,
            resolved_hostname=resolved_hostname,
            now=now,
            expected_claim_token=expected_claim_token,
            retry_generation=app_retries,
        )
    else:
        claim_token = _claim_initial_delivery(
            cls,
            pk,
            spec,
            delivery_task_id=delivery_task_id,
            is_direct=is_direct,
            resolved_hostname=resolved_hostname,
            now=now,
        )

    if (
        claim_token is None
        and allow_idempotent_reclaim
        and spec.reject_on_worker_lost
        and delivery_task_id
    ):
        claim_token = _try_reclaim_idempotent_redelivery(
            cls,
            pk,
            spec,
            delivery_task_id=delivery_task_id,
            resolved_hostname=resolved_hostname,
            exec_ctx=ctx,
            now=now,
        )
    return claim_token


def _mark_in_progress(  # noqa: PLR0913 - explicit claim identity and continuation flag
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    *,
    continuation: bool = False,
    task_id: str | None = None,
    worker_hostname: str | None = None,
    allow_direct: bool = False,
) -> bool:
    claim_token = _claim_for_execution(
        cls,
        pk,
        spec,
        continuation=continuation,
        task_id=task_id,
        worker_hostname=worker_hostname,
        allow_direct=allow_direct,
        allow_idempotent_reclaim=False,
    )
    return claim_token is not None


def _start_heartbeat_thread(
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    worker_hostname: str,
    lease: ExecutionLease,
) -> tuple[threading.Event, threading.Thread]:
    stop_event = threading.Event()
    path = task_path_for(cls, spec.task_name)

    def _loop() -> None:
        try:
            while not stop_event.wait(timeout=spec.heartbeat_interval):
                try:
                    updated = cls.objects.filter(
                        pk=pk,
                        **{
                            spec.status_field: AsyncTaskStatus.IN_PROGRESS,
                            spec.run_id_field: lease.run_id,
                            spec.claim_token_field: lease.claim_token,
                        },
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


def _progress_update_filters(
    instance: models.Model,
    spec: AsyncTaskSpec,
    lease: ExecutionLease | None,
) -> dict[str, Any]:
    if lease is not None:
        return {
            "pk": instance.pk,
            spec.status_field: AsyncTaskStatus.IN_PROGRESS,
            spec.run_id_field: lease.run_id,
            spec.claim_token_field: lease.claim_token,
        }
    return {"pk": instance.pk}


def _write_progress_to_db(  # noqa: PLR0913 - explicit progress write parameters
    instance: models.Model,
    spec: AsyncTaskSpec,
    pct: int,
    *,
    text_to_write: str | None,
    update_text: bool,
    lease: ExecutionLease | None,
) -> bool:
    now = timezone.now()
    hostname = resolve_worker_hostname()
    values: dict[str, Any] = {
        spec.progress_pct_field: Greatest(
            F(spec.progress_pct_field),
            Value(pct, output_field=models.IntegerField()),
        ),
        spec.heartbeat_at_field: now,
        spec.worker_hostname_field: hostname,
    }
    if update_text:
        values[spec.progress_text_field] = Case(
            When(
                **{f"{spec.progress_pct_field}__lte": pct},
                then=Value(text_to_write, output_field=models.TextField()),
            ),
            default=F(spec.progress_text_field),
            output_field=models.TextField(),
        )
    updated = (
        type(instance)
        .objects.filter(**_progress_update_filters(instance, spec, lease))
        .update(**values)
    )
    if updated:
        setattr(instance, spec.heartbeat_at_field, now)
        setattr(instance, spec.worker_hostname_field, hostname)
        return True
    return False


def _flush_progress_task(
    instance: models.Model,
    spec: AsyncTaskSpec,
    *,
    lease: ExecutionLease | None = None,
) -> bool:
    """Persist any pending debounced progress values to the database."""
    state = _get_progress_state(instance, spec)
    effective_lease = lease or _get_active_lease(instance, spec.task_name)
    with state["lock"]:
        if not state["dirty"] or instance.pk is None:
            return False

        pct = state["max_pct"]
        update_text = bool(state["dirty_text"])
        text_to_write = (
            state["pending_text"]
            if update_text
            else getattr(instance, spec.progress_text_field)
        )
        wrote = _write_progress_to_db(
            instance,
            spec,
            pct,
            text_to_write=text_to_write,
            update_text=update_text,
            lease=effective_lease,
        )
        if wrote:
            state["last_flush_mono"] = time.monotonic()
            state["last_flushed_pct"] = pct
        state["dirty"] = False
        state["dirty_text"] = False
        return wrote


def _mark_failed(
    cls: type[models.Model],
    instance: models.Model,
    spec: AsyncTaskSpec,
    exc: Exception,
    *,
    lease: ExecutionLease,
) -> None:
    _flush_progress_task(instance, spec, lease=lease)
    fail_status = getattr(instance, f"{spec.prefix}_classify_exception")(exc)
    fail_now = timezone.now()
    error_text = strip_nul(str(exc)) or type(exc).__name__
    tb_text = strip_nul(traceback.format_exc())
    fail_values = {
        spec.status_field: fail_status,
        spec.completed_at_field: fail_now,
        spec.error_field: error_text,
        spec.traceback_field: tb_text,
        spec.claim_token_field: "",
    }
    updated = cls.objects.filter(
        pk=instance.pk,
        **{
            spec.status_field: AsyncTaskStatus.IN_PROGRESS,
            spec.run_id_field: lease.run_id,
            spec.claim_token_field: lease.claim_token,
        },
    ).update(**fail_values)
    if updated:
        _sync_fields(instance, fail_values)
        _clear_handoff_auth(instance, spec.task_name)


def _should_retry_exception(
    instance: models.Model,
    spec: AsyncTaskSpec,
    exc: Exception,
    exec_ctx: CeleryExecutionContext | None,
    *,
    effective_app_retries: int | None = None,
) -> bool:
    if spec.max_retries <= 0 or not spec.retry_on:
        return False
    if not isinstance(exc, spec.retry_on):
        return False
    if exec_ctx is None or exec_ctx.retry_fn is None:
        return False
    current_app_retries = (
        exec_ctx.effective_app_retries
        if effective_app_retries is None
        else max(0, int(effective_app_retries))
    )
    if current_app_retries >= spec.max_retries:
        return False
    return not _is_cancel_requested_task(instance, spec)


def _handle_continuation_result(
    cls: type[models.Model],
    instance: models.Model,
    spec: AsyncTaskSpec,
    continuation: AsyncTaskContinuation,
    *,
    lease: ExecutionLease,
) -> Any:
    path = task_path_for(cls, spec.task_name)
    if _is_cancel_requested_task(instance, spec):
        logger.info(
            "Skipping continuation for cancelled/superseded %s(%s)",
            path,
            instance.pk,
        )
        return None

    _flush_progress_task(instance, spec, lease=lease)

    if continuation.dispatch is not None:
        dispatch_fn = continuation.dispatch
        now = timezone.now()
        updated = cls.objects.filter(
            pk=instance.pk,
            **{
                spec.status_field: AsyncTaskStatus.IN_PROGRESS,
                spec.run_id_field: lease.run_id,
                spec.claim_token_field: lease.claim_token,
            },
        ).update(
            **{
                spec.claim_token_field: CLAIM_TOKEN_HANDOFF,
                spec.heartbeat_at_field: now,
            }
        )
        if not updated:
            logger.info(
                "Skipping custom continuation for %s(%s): run ownership lost",
                path,
                instance.pk,
            )
            return None
        setattr(instance, spec.claim_token_field, CLAIM_TOKEN_HANDOFF)
        setattr(instance, spec.heartbeat_at_field, now)

        def _run_custom_dispatch() -> Any:
            execution_flag = [False]
            flag_token = CURRENT_DISPATCH_EXECUTION_FLAG.set(execution_flag)
            _set_handoff_auth(instance, spec.task_name, lease.run_id)
            try:
                return dispatch_fn()
            except Exception as exc:
                if execution_flag[0]:
                    _safe_refresh_task_fields(instance, spec)
                    raise
                marked = _mark_dispatch_failed(
                    cls,
                    instance,
                    spec,
                    instance.pk,
                    exc,
                    expected_statuses=(AsyncTaskStatus.IN_PROGRESS,),
                    run_id=lease.run_id,
                    expected_claim_token=CLAIM_TOKEN_HANDOFF,
                )
                if marked:
                    logger.exception(
                        "Failed to dispatch custom continuation for %s(%s)",
                        path,
                        instance.pk,
                    )
                    return None
                logger.warning(
                    "Failed to dispatch custom continuation for %s(%s); "
                    "row was already deleted, cancelled, or superseded (0 rows updated)",
                    path,
                    instance.pk,
                    exc_info=True,
                )
                _safe_refresh_task_fields(instance, spec)
                return None
            finally:
                _clear_handoff_auth(instance, spec.task_name)
                CURRENT_DISPATCH_EXECUTION_FLAG.reset(flag_token)

        transaction.on_commit(_run_custom_dispatch)
        return None

    try:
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
    except AsyncTaskInvalidStateError:
        logger.info(
            "Skipping self-continuation for %s(%s): run ownership lost",
            path,
            instance.pk,
        )
        return None


def _finalize_completed(
    cls: type[models.Model],
    instance: models.Model,
    spec: AsyncTaskSpec,
    *,
    lease: ExecutionLease,
) -> None:
    path = task_path_for(cls, spec.task_name)
    state = _get_progress_state(instance, spec)
    complete_now = timezone.now()
    with state["lock"]:
        complete_values: dict[str, Any] = {
            spec.status_field: AsyncTaskStatus.COMPLETED,
            spec.completed_at_field: complete_now,
            spec.heartbeat_at_field: complete_now,
            spec.progress_pct_field: MAX_PROGRESS_PCT,
            spec.error_field: None,
            spec.traceback_field: None,
            spec.claim_token_field: "",
        }
        if state["dirty_text"]:
            complete_values[spec.progress_text_field] = state["pending_text"]
        updated = cls.objects.filter(
            pk=instance.pk,
            **{
                spec.status_field: AsyncTaskStatus.IN_PROGRESS,
                spec.run_id_field: lease.run_id,
                spec.claim_token_field: lease.claim_token,
            },
        ).update(**complete_values)
        state["dirty"] = False
        state["dirty_text"] = False
    if updated:
        _sync_fields(instance, complete_values)
        _clear_handoff_auth(instance, spec.task_name)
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


def _prepare_retry_handoff(  # noqa: PLR0913 - explicit retry handoff CAS inputs
    cls: type[models.Model],
    instance: models.Model,
    spec: AsyncTaskSpec,
    worker_hostname: str,
    lease: ExecutionLease,
    *,
    next_app_retry: int = 1,
) -> bool:
    _flush_progress_task(instance, spec, lease=lease)
    now = timezone.now()
    retry_claim_token = (
        f"{CLAIM_TOKEN_RETRY_PENDING_PREFIX}{max(1, int(next_app_retry))}"
    )
    updated = cls.objects.filter(
        pk=instance.pk,
        **{
            spec.status_field: AsyncTaskStatus.IN_PROGRESS,
            spec.run_id_field: lease.run_id,
            spec.claim_token_field: lease.claim_token,
        },
    ).update(
        **{
            spec.claim_token_field: retry_claim_token,
            spec.heartbeat_at_field: now,
            spec.worker_hostname_field: worker_hostname,
        }
    )
    if updated:
        setattr(instance, spec.claim_token_field, retry_claim_token)
        setattr(instance, spec.heartbeat_at_field, now)
        setattr(instance, spec.worker_hostname_field, worker_hostname)
        _clear_handoff_auth(instance, spec.task_name)
        return True
    return False


def _invoke_celery_retry(
    spec: AsyncTaskSpec,
    exec_ctx: CeleryExecutionContext,
    exc: Exception,
    *,
    effective_app_retries: int | None = None,
) -> Any:
    assert exec_ctx.retry_fn is not None
    current_app_retries = (
        exec_ctx.effective_app_retries
        if effective_app_retries is None
        else max(0, int(effective_app_retries))
    )
    next_app_retries = current_app_retries + 1
    next_headers = dict(exec_ctx.headers)
    next_headers[APP_RETRIES_HEADER] = next_app_retries
    if exec_ctx.lease_deferrals > 0:
        next_headers[LEASE_DEFERRALS_HEADER] = exec_ctx.lease_deferrals
    remaining_app_retries = max(1, spec.max_retries - current_app_retries)
    celery_max_retries = exec_ctx.retries + remaining_app_retries
    if exec_ctx.is_eager:
        return exec_ctx.retry_fn(
            exc=exc,
            max_retries=celery_max_retries,
            headers=next_headers,
            throw=False,
        )
    raise exec_ctx.retry_fn(
        exc=exc,
        max_retries=celery_max_retries,
        headers=next_headers,
    ) from exc


def _expected_lock_statuses(
    spec: AsyncTaskSpec,
    *,
    is_continuation: bool,
    delivery_task_id: str | None,
) -> tuple[str, ...]:
    if is_continuation:
        return (AsyncTaskStatus.IN_PROGRESS,)
    if spec.reject_on_worker_lost and delivery_task_id:
        return (AsyncTaskStatus.QUEUED, AsyncTaskStatus.IN_PROGRESS)
    return (AsyncTaskStatus.QUEUED,)


def _run_task(  # noqa: PLR0911,PLR0913 - orchestrates full guarded run lifecycle
    cls: type[models.Model],
    pk: Any,
    spec: AsyncTaskSpec,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    allow_direct: bool = False,
) -> Any:
    path = task_path_for(cls, spec.task_name)
    exec_ctx = CURRENT_CELERY_EXECUTION.get()
    is_continuation = bool(exec_ctx is not None and exec_ctx.continuation)
    delivery_task_id = (
        exec_ctx.task_id if exec_ctx is not None else None
    ) or CURRENT_CELERY_TASK_ID.get()
    expected_statuses = _expected_lock_statuses(
        spec,
        is_continuation=is_continuation,
        delivery_task_id=delivery_task_id,
    )

    should_proceed, lock_id = _try_enter_advisory_lock(
        cls,
        pk,
        spec,
        expected_statuses=expected_statuses,
        delivery_task_id=delivery_task_id,
        exec_ctx=exec_ctx,
    )
    if not should_proceed:
        return None

    stop_event: threading.Event | None = None
    heartbeat_thread: threading.Thread | None = None
    try:
        claim_token = _claim_for_execution(
            cls,
            pk,
            spec,
            continuation=is_continuation,
            allow_direct=allow_direct,
            allow_idempotent_reclaim=True,
            exec_ctx=exec_ctx,
        )
        if not claim_token:
            logger.info(
                "Skipping %s(%s): row could not be claimed for delivery",
                path,
                pk,
            )
            return None

        instance = cls.objects.filter(
            pk=pk,
            **{spec.claim_token_field: claim_token},
        ).first()
        if instance is None:
            logger.warning("Row %s(%s) disappeared or lost claim after claim", path, pk)
            return None

        durable_retry_generation = _parse_retry_generation(claim_token)
        lease = ExecutionLease(
            run_id=getattr(instance, spec.run_id_field) or "",
            claim_token=claim_token,
            task_id=getattr(instance, spec.task_id_field),
            retry_generation=durable_retry_generation,
        )
        _set_active_lease(instance, spec.task_name, lease)
        effective_app_retries = max(
            exec_ctx.effective_app_retries if exec_ctx is not None else 0,
            durable_retry_generation,
        )

        worker_hostname = (
            getattr(instance, spec.worker_hostname_field) or resolve_worker_hostname()
        )
        if spec.heartbeat_interval > 0:
            stop_event, heartbeat_thread = _start_heartbeat_thread(
                cls,
                pk,
                spec,
                worker_hostname,
                lease,
            )

        _mark_dispatch_execution_entered()
        try:
            result = getattr(instance, f"{spec.prefix}_run_async_impl")(*args, **kwargs)
        except Exception as exc:
            if _should_retry_exception(
                instance,
                spec,
                exc,
                exec_ctx,
                effective_app_retries=effective_app_retries,
            ):
                assert exec_ctx is not None
                if not _prepare_retry_handoff(
                    cls,
                    instance,
                    spec,
                    worker_hostname,
                    lease,
                    next_app_retry=effective_app_retries + 1,
                ):
                    logger.info(
                        "Skipping retry for %s(%s): run ownership lost",
                        path,
                        pk,
                    )
                    return None
                _cleanup_run_resources(stop_event, heartbeat_thread, lock_id, path, pk)
                stop_event = None
                heartbeat_thread = None
                lock_id = None
                return _invoke_celery_retry(
                    spec,
                    exec_ctx,
                    exc,
                    effective_app_retries=effective_app_retries,
                )
            _mark_failed(cls, instance, spec, exc, lease=lease)
            raise
    finally:
        _cleanup_run_resources(stop_event, heartbeat_thread, lock_id, path, pk)

    if isinstance(result, AsyncTaskContinuation):
        return _handle_continuation_result(cls, instance, spec, result, lease=lease)

    _finalize_completed(cls, instance, spec, lease=lease)
    return result


def _lease_control_filters(
    pk: Any,
    spec: AsyncTaskSpec,
    lease: ExecutionLease,
) -> dict[str, Any]:
    return {
        "pk": pk,
        spec.status_field: AsyncTaskStatus.IN_PROGRESS,
        spec.run_id_field: lease.run_id,
        spec.claim_token_field: lease.claim_token,
        spec.task_id_field: lease.task_id,
    }


def _lease_matches_row(
    row: models.Model,
    spec: AsyncTaskSpec,
    lease: ExecutionLease,
) -> bool:
    return (
        getattr(row, spec.status_field) == AsyncTaskStatus.IN_PROGRESS
        and (getattr(row, spec.run_id_field) or "") == lease.run_id
        and (getattr(row, spec.claim_token_field) or "") == lease.claim_token
        and getattr(row, spec.task_id_field) == lease.task_id
    )


def _resolve_cancel_target(
    locked: models.Model,
    spec: AsyncTaskSpec,
    lease: ExecutionLease | None,
    cancellable: tuple[str, ...],
) -> tuple[dict[str, Any], str | None] | None:
    if lease is not None:
        if not _lease_matches_row(locked, spec, lease):
            return None
        return _lease_control_filters(locked.pk, spec, lease), lease.task_id
    if getattr(locked, spec.status_field) not in cancellable:
        return None
    cancelled_task_id = getattr(locked, spec.task_id_field)
    filters = {
        "pk": locked.pk,
        f"{spec.status_field}__in": cancellable,
        spec.task_id_field: cancelled_task_id,
    }
    return filters, cancelled_task_id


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
    lease = _get_active_lease(instance, spec.task_name)

    with transaction.atomic():
        locked = cls.objects.select_for_update().filter(pk=instance.pk).first()
        if locked is None:
            return False
        target = _resolve_cancel_target(locked, spec, lease, cancellable)
        if target is None:
            return False
        cancel_filters, cancelled_task_id = target
        cancel_values = {
            spec.status_field: AsyncTaskStatus.CANCELLED,
            spec.completed_at_field: now,
            spec.error_field: clean_reason,
            spec.claim_token_field: "",
        }
        updated = cls.objects.filter(**cancel_filters).update(**cancel_values)
        if not updated:
            return False

        _sync_fields(instance, cancel_values)
        _clear_handoff_auth(instance, spec.task_name)

        def _after_cancel_commit() -> None:
            if cancelled_task_id:
                if revoker is not None:
                    try:
                        revoker(
                            cancelled_task_id,
                            terminate=terminate,
                            signal=signal,
                        )
                    except Exception:  # noqa: BLE001 - revoker errors must not abort post-commit
                        logger.warning(
                            "Custom revoker failed for task %s "
                            "(DB status already CANCELLED)",
                            cancelled_task_id,
                            exc_info=True,
                        )
                else:
                    from django_ergo.async_tasks.tasks import revoke_celery_task

                    revoke_celery_task(
                        cancelled_task_id,
                        terminate=terminate,
                        signal=signal,
                    )
            getattr(instance, f"{spec.prefix}_on_cancelled")(clean_reason)

        transaction.on_commit(_after_cancel_commit)

    return True


def _reset_task(instance: models.Model, spec: AsyncTaskSpec) -> bool:
    values = _reset_values(spec, task_id=None)
    lease = _get_active_lease(instance, spec.task_name)
    if lease is not None:
        if instance.pk is None:
            return False
        updated = (
            type(instance)
            .objects.filter(**_lease_control_filters(instance.pk, spec, lease))
            .update(**values)
        )
        if not updated:
            return False
        _sync_fields(instance, values)
        _clear_handoff_auth(instance, spec.task_name)
        _reset_progress_state(instance, spec.task_name)
        return True
    if instance.pk is not None:
        updated = type(instance).objects.filter(pk=instance.pk).update(**values)
        if not updated:
            return False
    _sync_fields(instance, values)
    _clear_handoff_auth(instance, spec.task_name)
    _reset_progress_state(instance, spec.task_name)
    return True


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
    state = _get_progress_state(instance, spec)
    lease = _get_active_lease(instance, spec.task_name)
    eff_interval = (
        spec.progress_min_interval_seconds
        if min_interval_seconds is None
        else float(min_interval_seconds)
    )
    eff_delta = (
        spec.progress_min_pct_delta if min_pct_delta is None else int(min_pct_delta)
    )

    with state["lock"]:
        current_floor = max(
            state["max_pct"],
            int(getattr(instance, spec.progress_pct_field, MIN_PROGRESS_PCT) or 0),
        )
        is_regression = clamped < current_floor
        effective_pct = max(clamped, current_floor)
        state["max_pct"] = effective_pct
        setattr(instance, spec.progress_pct_field, effective_pct)

        clean_text: str | None = None
        text_updated = False
        if text is not None and not is_regression:
            clean_text = strip_nul(text)
            setattr(instance, spec.progress_text_field, clean_text)
            state["pending_text"] = clean_text
            text_updated = True

        now_mono = time.monotonic()
        last_mono = state["last_flush_mono"]
        last_pct = state["last_flushed_pct"]

        should_flush = (
            force
            or effective_pct >= MAX_PROGRESS_PCT
            or last_mono is None
            or last_pct is None
            or abs(effective_pct - last_pct) >= eff_delta
            or (now_mono - last_mono) >= eff_interval
        )
        if not should_flush:
            state["dirty"] = True
            if text_updated:
                state["dirty_text"] = True
            return effective_pct

        update_text = text_updated or bool(state["dirty_text"])
        text_to_write = (
            clean_text
            if text_updated
            else (
                state["pending_text"]
                if state["dirty_text"]
                else getattr(instance, spec.progress_text_field)
            )
        )
        if instance.pk is not None:
            wrote = _write_progress_to_db(
                instance,
                spec,
                effective_pct,
                text_to_write=text_to_write,
                update_text=update_text,
                lease=lease,
            )
        else:
            now = timezone.now()
            setattr(instance, spec.heartbeat_at_field, now)
            setattr(instance, spec.worker_hostname_field, resolve_worker_hostname())
            wrote = True

        if wrote:
            state["last_flush_mono"] = now_mono
            state["last_flushed_pct"] = effective_pct
        state["dirty"] = False
        state["dirty_text"] = False
        return effective_pct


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


def _is_cancel_requested_task(instance: models.Model, spec: AsyncTaskSpec) -> bool:
    lease = _get_active_lease(instance, spec.task_name)
    if instance.pk is None:
        if lease is not None:
            return True
        return getattr(instance, spec.status_field) == AsyncTaskStatus.CANCELLED
    db = instance._state.db or "default"  # noqa: SLF001
    if lease is not None:
        still_owned = (
            type(instance)  # noqa: SLF001
            ._default_manager.using(db)
            .filter(
                pk=instance.pk,
                **{
                    spec.status_field: AsyncTaskStatus.IN_PROGRESS,
                    spec.run_id_field: lease.run_id,
                    spec.claim_token_field: lease.claim_token,
                },
            )
            .exists()
        )
        return not still_owned
    status = (
        type(instance)  # noqa: SLF001
        ._default_manager.using(db)
        .filter(pk=instance.pk)
        .values_list(spec.status_field, flat=True)
        .first()
    )
    if status is None:
        return True
    return status == AsyncTaskStatus.CANCELLED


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
        spec.run_id_field: models.CharField(
            max_length=RUN_ID_MAX_LENGTH,
            blank=True,
            default="",
        ),
        spec.claim_token_field: models.CharField(
            max_length=CLAIM_TOKEN_MAX_LENGTH,
            blank=True,
            default="",
        ),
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
        return _is_cancel_requested_task(self, spec)

    def reset(self: models.Model) -> bool:
        return _reset_task(self, spec)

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
    def mark_in_progress(  # noqa: PLR0913 - mirrors explicit claim keyword controls
        cls: type[models.Model],
        pk: Any,
        *,
        continuation: bool = False,
        task_id: str | None = None,
        worker_hostname: str | None = None,
        allow_direct: bool = False,
    ) -> bool:
        return _mark_in_progress(
            cls,
            pk,
            spec,
            continuation=continuation,
            task_id=task_id,
            worker_hostname=worker_hostname,
            allow_direct=allow_direct,
        )

    @classmethod
    def run(cls: type[models.Model], pk: Any, *args: Any, **kwargs: Any) -> Any:
        return _run_task(cls, pk, spec, args, kwargs, allow_direct=False)

    @classmethod
    def run_direct(cls: type[models.Model], pk: Any, *args: Any, **kwargs: Any) -> Any:
        return _run_task(cls, pk, spec, args, kwargs, allow_direct=True)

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
        f"{prefix}_run_direct": run_direct,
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
    lease_timeout: float | timedelta,
) -> tuple[tuple[type[BaseException], ...], float]:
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
    resolved_lease_timeout = (
        lease_timeout.total_seconds()
        if isinstance(lease_timeout, timedelta)
        else float(lease_timeout)
    )
    if resolved_lease_timeout <= 0:
        msg = f"lease_timeout must be > 0, got {lease_timeout!r}."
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
    return retry_tuple, resolved_lease_timeout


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
    lease_timeout: float | timedelta = DEFAULT_LEASE_TIMEOUT_SECONDS,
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
    lease_timeout:
        Lease expiry duration in seconds (or ``timedelta``) used to decide when an
        ``idempotent`` (``reject_on_worker_lost=True``) redelivery may safely reclaim
        an abandoned ``IN_PROGRESS`` run versus deferring while a live worker holds
        the lease (default ``300.0`` seconds).
    """
    clean_name = validate_task_name(task_name)
    resolved_acks_late, resolved_reject, resolved_retries = _resolve_execution_contract(
        preset=preset,
        acks_late=acks_late,
        reject_on_worker_lost=reject_on_worker_lost,
        max_retries=max_retries,
    )
    retry_tuple, resolved_lease_timeout = _validate_mixin_options(
        heartbeat_interval=heartbeat_interval,
        max_retries=resolved_retries,
        soft_time_limit=soft_time_limit,
        time_limit=time_limit,
        retry_on=retry_on,
        advisory_lock_key=advisory_lock_key,
        progress_min_interval_seconds=progress_min_interval_seconds,
        progress_min_pct_delta=progress_min_pct_delta,
        lease_timeout=lease_timeout,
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
        lease_timeout=resolved_lease_timeout,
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
