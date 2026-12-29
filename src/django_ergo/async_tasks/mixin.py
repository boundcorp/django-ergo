"""Abstract Django model mixin factory for Celery-backed async tasks."""

from __future__ import annotations

import contextlib
import logging
import threading
import traceback
import uuid
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any

from django.db import connections
from django.db import models
from django.db import transaction
from django.db.models import Case
from django.db.models import F
from django.db.models import Value
from django.db.models import When
from django.utils import timezone

from django_ergo.async_tasks.registry import TASK_NAME_ATTR
from django_ergo.async_tasks.types import CURRENT_CELERY_TASK_ID
from django_ergo.async_tasks.types import MAX_PROGRESS_PCT
from django_ergo.async_tasks.types import MIN_PROGRESS_PCT
from django_ergo.async_tasks.types import TERMINAL_STATUSES
from django_ergo.async_tasks.types import AsyncTaskAlreadyRunningError
from django_ergo.async_tasks.types import AsyncTaskContinuation
from django_ergo.async_tasks.types import AsyncTaskInvalidStateError
from django_ergo.async_tasks.types import AsyncTaskStatus
from django_ergo.async_tasks.types import model_meta
from django_ergo.async_tasks.types import strip_nul
from django_ergo.async_tasks.types import task_path_for
from django_ergo.async_tasks.types import validate_task_name

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Mapping

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _TaskSpec:
    """Immutable specification of field names and options for a mixin task."""

    task_name: str
    prefix: str
    heartbeat_interval: float
    allow_restart: bool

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
    def all_fields(self) -> tuple[str, ...]:
        return (
            self.status_field,
            self.started_at_field,
            self.completed_at_field,
            self.heartbeat_at_field,
            self.task_id_field,
            self.error_field,
            self.traceback_field,
            self.progress_pct_field,
            self.progress_text_field,
        )


def _to_pascal_case(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_") if part)


def _sync_fields(instance: models.Model, values: Mapping[str, Any]) -> None:
    for field_name, value in values.items():
        setattr(instance, field_name, value)


def _reset_values(spec: _TaskSpec, *, task_id: str | None = None) -> dict[str, Any]:
    return {
        spec.status_field: AsyncTaskStatus.PENDING,
        spec.started_at_field: None,
        spec.completed_at_field: None,
        spec.heartbeat_at_field: None,
        spec.task_id_field: task_id,
        spec.error_field: None,
        spec.traceback_field: None,
        spec.progress_pct_field: MIN_PROGRESS_PCT,
        spec.progress_text_field: None,
    }


def _safe_refresh_task_fields(instance: models.Model, spec: _TaskSpec) -> None:
    cls = type(instance)
    with contextlib.suppress(cls.DoesNotExist):
        instance.refresh_from_db(fields=list(spec.all_fields))


def _check_start_allowed(
    cls: type[models.Model],
    locked: models.Model,
    spec: _TaskSpec,
    *,
    force: bool,
) -> None:
    if force:
        return
    current_status = getattr(locked, spec.status_field)
    current_task_id = getattr(locked, spec.task_id_field)
    is_active = current_status == AsyncTaskStatus.IN_PROGRESS or (
        current_status == AsyncTaskStatus.PENDING and bool(current_task_id)
    )
    if is_active:
        msg = (
            f"Async task {task_path_for(cls, spec.task_name)}({locked.pk}) is "
            f"already active (status={current_status}, task_id={current_task_id})."
        )
        raise AsyncTaskAlreadyRunningError(msg)
    if current_status in TERMINAL_STATUSES and not spec.allow_restart:
        msg = (
            f"Async task {task_path_for(cls, spec.task_name)}({locked.pk}) is in "
            f"terminal state {current_status!r} and allow_restart=False."
        )
        raise AsyncTaskInvalidStateError(msg)


def _enqueue_via_celery(
    instance: models.Model,
    spec: _TaskSpec,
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


def _start_task(  # noqa: PLR0913 - public start() exposes explicit options cleanly
    instance: models.Model,
    spec: _TaskSpec,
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

    options = dict(apply_options or {})
    explicit_task_id = options.pop("task_id", None)
    task_id = str(explicit_task_id) if explicit_task_id else str(uuid.uuid4())
    meta = model_meta(cls)
    pk = instance.pk

    def _enqueue() -> Any:
        if dispatcher is not None:
            return dispatcher(
                app_label=meta.app_label,
                model_name=meta.model_name,
                pk=pk,
                task_name=spec.task_name,
                args=args,
                kwargs=kwargs,
                task_id=task_id,
                apply_options=options,
            )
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
                apply_options=options,
            ),
        )

    with transaction.atomic():
        locked = cls.objects.select_for_update().get(pk=pk)
        _check_start_allowed(cls, locked, spec, force=force)
        pending_values = _reset_values(spec, task_id=task_id)
        cls.objects.filter(pk=pk).update(**pending_values)
        _sync_fields(instance, pending_values)
        if use_on_commit:
            transaction.on_commit(_enqueue)

    if not use_on_commit:
        _enqueue()

    return task_id


def _claim_row(cls: type[models.Model], pk: Any, spec: _TaskSpec) -> bool:
    now = timezone.now()
    celery_task_id = CURRENT_CELERY_TASK_ID.get()
    updates: dict[str, Any] = {
        spec.status_field: AsyncTaskStatus.IN_PROGRESS,
        spec.started_at_field: now,
        spec.heartbeat_at_field: now,
        spec.completed_at_field: None,
        spec.error_field: None,
        spec.traceback_field: None,
        spec.progress_pct_field: MIN_PROGRESS_PCT,
        spec.progress_text_field: None,
    }
    if celery_task_id:
        updates[spec.task_id_field] = Case(
            When(
                **{f"{spec.task_id_field}__isnull": True},
                then=Value(celery_task_id),
            ),
            When(
                **{spec.task_id_field: ""},
                then=Value(celery_task_id),
            ),
            default=F(spec.task_id_field),
            output_field=models.CharField(),
        )
    claimed = cls.objects.filter(
        pk=pk,
        **{spec.status_field: AsyncTaskStatus.PENDING},
    ).update(**updates)
    return claimed > 0


def _start_heartbeat_thread(
    cls: type[models.Model],
    pk: Any,
    spec: _TaskSpec,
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
                    ).update(**{spec.heartbeat_at_field: timezone.now()})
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


def _mark_failed(
    cls: type[models.Model],
    instance: models.Model,
    spec: _TaskSpec,
    exc: Exception,
) -> None:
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


def _run_task(
    cls: type[models.Model],
    pk: Any,
    spec: _TaskSpec,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    path = task_path_for(cls, spec.task_name)
    if not _claim_row(cls, pk, spec):
        logger.info("Skipping %s(%s): row is not in PENDING state", path, pk)
        return None

    try:
        instance = cls.objects.get(pk=pk)
    except cls.DoesNotExist:
        logger.warning("Row %s(%s) disappeared immediately after claim", path, pk)
        return None

    stop_event: threading.Event | None = None
    heartbeat_thread: threading.Thread | None = None
    if spec.heartbeat_interval > 0:
        stop_event, heartbeat_thread = _start_heartbeat_thread(cls, pk, spec)

    try:
        impl = getattr(instance, f"{spec.prefix}_run_async_impl")
        result = impl(*args, **kwargs)
    except Exception as exc:
        _mark_failed(cls, instance, spec, exc)
        raise
    finally:
        if stop_event is not None and heartbeat_thread is not None:
            stop_event.set()
            heartbeat_thread.join(timeout=2.0)

    if isinstance(result, AsyncTaskContinuation):
        if getattr(instance, f"{spec.prefix}_is_cancelled")():
            logger.info("Skipping continuation for cancelled %s(%s)", path, pk)
            return None
        try:
            return result.dispatch()
        except Exception as exc:
            _mark_failed(cls, instance, spec, exc)
            raise

    complete_now = timezone.now()
    complete_values = {
        spec.status_field: AsyncTaskStatus.COMPLETED,
        spec.completed_at_field: complete_now,
        spec.heartbeat_at_field: complete_now,
        spec.progress_pct_field: MAX_PROGRESS_PCT,
        spec.error_field: None,
        spec.traceback_field: None,
    }
    updated = cls.objects.filter(
        pk=pk,
        **{spec.status_field: AsyncTaskStatus.IN_PROGRESS},
    ).update(**complete_values)
    if updated:
        _sync_fields(instance, complete_values)
        getattr(instance, f"{spec.prefix}_on_complete")()
    else:
        logger.info(
            "Task %s(%s) completed work after concurrent transition; "
            "preserving existing status",
            path,
            pk,
        )
    return result


def _cancel_task(  # noqa: PLR0913 - mirrors cancel() explicit parameters
    instance: models.Model,
    spec: _TaskSpec,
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
    cancellable = (AsyncTaskStatus.PENDING, AsyncTaskStatus.IN_PROGRESS)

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


def _reset_task(instance: models.Model, spec: _TaskSpec) -> None:
    values = _reset_values(spec, task_id=None)
    if instance.pk is not None:
        type(instance).objects.filter(pk=instance.pk).update(**values)
    _sync_fields(instance, values)


def _on_progress_task(
    instance: models.Model,
    spec: _TaskSpec,
    progress_pct: int,
    text: str | None = None,
) -> int:
    clamped = max(MIN_PROGRESS_PCT, min(MAX_PROGRESS_PCT, int(progress_pct)))
    now = timezone.now()
    setattr(instance, spec.progress_pct_field, clamped)
    setattr(instance, spec.heartbeat_at_field, now)
    update_fields = [spec.progress_pct_field, spec.heartbeat_at_field]
    if text is not None:
        setattr(instance, spec.progress_text_field, strip_nul(text))
        update_fields.append(spec.progress_text_field)
    if instance.pk is not None:
        instance.save(update_fields=update_fields)
    return clamped


def _get_eta_remaining(instance: models.Model, spec: _TaskSpec) -> float | None:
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


def _get_eta_datetime(instance: models.Model, spec: _TaskSpec) -> datetime | None:
    remaining = _get_eta_remaining(instance, spec)
    if remaining is None:
        return None
    return timezone.now() + timedelta(seconds=remaining)


def _is_cancelled_task(instance: models.Model, spec: _TaskSpec) -> bool:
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


def _build_mixin_fields(spec: _TaskSpec) -> dict[str, Any]:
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


def _build_lifecycle_methods(spec: _TaskSpec) -> dict[str, Any]:
    prefix = spec.prefix

    @classmethod
    def get_task_path(cls: type[models.Model]) -> str:
        return task_path_for(cls, spec.task_name)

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

    @classmethod
    def run(cls: type[models.Model], pk: Any, *args: Any, **kwargs: Any) -> Any:
        return _run_task(cls, pk, spec, args, kwargs)

    def run_async_impl(self: models.Model, *args: Any, **kwargs: Any) -> Any:
        msg = (
            f"{type(self).__name__} must implement "
            f"{spec.prefix}_run_async_impl(*args, **kwargs)."
        )
        raise NotImplementedError(msg)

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

    return {
        f"{prefix}_get_task_path": get_task_path,
        f"{prefix}_start": start,
        f"{prefix}_run": run,
        f"{prefix}_run_async_impl": run_async_impl,
        f"{prefix}_cancel": cancel,
        f"{prefix}_is_cancelled": is_cancelled,
        f"{prefix}_reset": reset,
    }


def _build_hook_and_eta_methods(spec: _TaskSpec) -> dict[str, Any]:
    prefix = spec.prefix

    def on_progress(
        self: models.Model,
        progress_pct: int,
        text: str | None = None,
    ) -> int:
        return _on_progress_task(self, spec, progress_pct, text=text)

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
        f"{prefix}_on_complete": on_complete,
        f"{prefix}_on_cancelled": on_cancelled,
        f"{prefix}_on_reaped": on_reaped,
        f"{prefix}_classify_exception": classify_exception,
        f"{prefix}_get_eta_remaining": get_eta_remaining,
        f"{prefix}_get_eta_datetime": get_eta_datetime,
    }


def make_async_task_mixin(
    task_name: str,
    *,
    heartbeat_interval: float = 0.0,
    allow_restart: bool = True,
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
    """
    clean_name = validate_task_name(task_name)
    if heartbeat_interval < 0:
        msg = f"heartbeat_interval must be >= 0, got {heartbeat_interval!r}."
        raise ValueError(msg)

    spec = _TaskSpec(
        task_name=clean_name,
        prefix=f"async_{clean_name}",
        heartbeat_interval=float(heartbeat_interval),
        allow_restart=bool(allow_restart),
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
