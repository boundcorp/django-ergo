"""Reusable Django Admin mixin factory for ``django_ergo.async_tasks``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any

from django.contrib import admin
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from django.utils.html import format_html

from django_ergo.async_tasks.reaper import reap_stale_tasks
from django_ergo.async_tasks.types import AsyncTaskAlreadyRunningError
from django_ergo.async_tasks.types import AsyncTaskInvalidStateError
from django_ergo.async_tasks.types import AsyncTaskStatus
from django_ergo.async_tasks.types import validate_task_name

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.http import HttpRequest

_STATUS_COLORS: dict[str, str] = {
    AsyncTaskStatus.PENDING: "#6b7280",
    AsyncTaskStatus.QUEUED: "#0891b2",
    AsyncTaskStatus.IN_PROGRESS: "#2563eb",
    AsyncTaskStatus.COMPLETED: "#16a34a",
    AsyncTaskStatus.FAILED: "#dc2626",
    AsyncTaskStatus.CANCELLED: "#d97706",
    AsyncTaskStatus.TIMED_OUT: "#9333ea",
}

_RETRYABLE_ADMIN_STATUSES: frozenset[str] = frozenset(
    {
        AsyncTaskStatus.FAILED,
        AsyncTaskStatus.TIMED_OUT,
    }
)

_SECONDS_PER_MINUTE = 60
_SECONDS_PER_HOUR = 3600
_ERROR_PREVIEW_MAX_LEN = 120


class AsyncTaskAdminMixin:
    """Base class inherited by all admin mixins from ``make_async_task_admin_mixin``."""


@dataclass(frozen=True)
class _AdminTaskSpec:
    task_name: str
    prefix: str
    label: str
    stale_after: timedelta
    field_names: tuple[str, ...]
    start_action_name: str
    cancel_action_name: str
    retry_failed_action_name: str
    reset_action_name: str
    reap_action_name: str

    @property
    def action_names(self) -> tuple[str, str, str, str, str]:
        return (
            self.start_action_name,
            self.cancel_action_name,
            self.retry_failed_action_name,
            self.reset_action_name,
            self.reap_action_name,
        )


def _to_pascal_case(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_") if part)


def _format_duration(seconds: float) -> str:
    total = max(0, round(seconds))
    if total < _SECONDS_PER_MINUTE:
        return f"{total}s"
    if total < _SECONDS_PER_HOUR:
        minutes, secs = divmod(total, _SECONDS_PER_MINUTE)
        return f"{minutes}m {secs}s"
    hours, rem = divmod(total, _SECONDS_PER_HOUR)
    minutes = rem // _SECONDS_PER_MINUTE
    return f"{hours}h {minutes}m"


def _render_status_badge(obj: Any, spec: _AdminTaskSpec) -> str:
    status = getattr(obj, f"{spec.prefix}_status", AsyncTaskStatus.PENDING)
    color = _STATUS_COLORS.get(status, "#6b7280")
    display_getter = getattr(obj, f"get_{spec.prefix}_status_display", None)
    text = display_getter() if callable(display_getter) else str(status)
    return format_html(
        '<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
        'background:{};color:#fff;font-size:11px;font-weight:600;">{}</span>',
        color,
        text,
    )


def _render_progress_display(obj: Any, spec: _AdminTaskSpec) -> str:
    pct = getattr(obj, f"{spec.prefix}_progress_pct", 0) or 0
    text = getattr(obj, f"{spec.prefix}_progress_text", None)
    eta_getter = getattr(obj, f"{spec.prefix}_get_eta_remaining", None)
    eta = eta_getter() if callable(eta_getter) else None

    parts = [f"{pct}%"]
    if text:
        parts.append(str(text))
    if eta is not None:
        parts.append(f"ETA ~{_format_duration(eta)}")
    return " — ".join(parts)


def _render_duration_display(obj: Any, spec: _AdminTaskSpec) -> str:
    started = getattr(obj, f"{spec.prefix}_started_at", None)
    if started is None:
        return "—"
    completed = getattr(obj, f"{spec.prefix}_completed_at", None)
    end = completed if completed is not None else timezone.now()
    return _format_duration(max(0.0, (end - started).total_seconds()))


def _render_task_id_display(obj: Any, spec: _AdminTaskSpec) -> str:
    task_id = getattr(obj, f"{spec.prefix}_task_id", None)
    return str(task_id) if task_id else "—"


def _render_error_preview(obj: Any, spec: _AdminTaskSpec) -> str:
    raw = getattr(obj, f"{spec.prefix}_error", None)
    if not raw:
        tb = getattr(obj, f"{spec.prefix}_traceback", None) or ""
        lines = [line.strip() for line in tb.splitlines() if line.strip()]
        raw = lines[-1] if lines else ""
    if not raw:
        return "—"
    compact = " ".join(str(raw).split())
    if len(compact) <= _ERROR_PREVIEW_MAX_LEN:
        return compact
    return f"{compact[: _ERROR_PREVIEW_MAX_LEN - 1]}…"


def _render_worker_hostname_display(obj: Any, spec: _AdminTaskSpec) -> str:
    hostname = getattr(obj, f"{spec.prefix}_worker_hostname", "") or ""
    return str(hostname) if hostname else "—"


def _render_heartbeat_display(obj: Any, spec: _AdminTaskSpec) -> str:
    hb = getattr(obj, f"{spec.prefix}_heartbeat_at", None)
    if hb is None:
        return "—"
    local_hb = timezone.localtime(hb) if timezone.is_aware(hb) else hb
    return local_hb.strftime("%Y-%m-%d %H:%M:%S")


def _filter_permitted_objects(
    model_admin: Any,
    request: HttpRequest,
    queryset: QuerySet[Any],
    spec: _AdminTaskSpec,
) -> list[Any]:
    if not model_admin.has_change_permission(request):
        msg = f"User lacks change permission for {spec.label} task action."
        raise PermissionDenied(msg)
    permitted: list[Any] = []
    denied = 0
    for obj in queryset:
        if model_admin.has_change_permission(request, obj):
            permitted.append(obj)
        else:
            denied += 1
    if denied:
        model_admin.message_user(
            request,
            f"Skipped {denied} {spec.label} task(s) (no change permission).",
            level=messages.WARNING,
        )
    return permitted


def _run_start_action(
    model_admin: Any,
    request: HttpRequest,
    queryset: QuerySet[Any],
    spec: _AdminTaskSpec,
) -> None:
    permitted = _filter_permitted_objects(model_admin, request, queryset, spec)
    started = 0
    skipped = 0
    for obj in permitted:
        try:
            getattr(obj, f"{spec.prefix}_start")()
            started += 1
        except (AsyncTaskAlreadyRunningError, AsyncTaskInvalidStateError):
            skipped += 1
    if started:
        model_admin.message_user(
            request,
            f"Started {started} {spec.label} task(s).",
            level=messages.SUCCESS,
        )
    if skipped:
        model_admin.message_user(
            request,
            f"Skipped {skipped} {spec.label} task(s) (already running or not restartable).",
            level=messages.WARNING,
        )


def _run_cancel_action(
    model_admin: Any,
    request: HttpRequest,
    queryset: QuerySet[Any],
    spec: _AdminTaskSpec,
) -> None:
    permitted = _filter_permitted_objects(model_admin, request, queryset, spec)
    cancelled = 0
    skipped = 0
    for obj in permitted:
        if getattr(obj, f"{spec.prefix}_cancel")():
            cancelled += 1
        else:
            skipped += 1
    if cancelled:
        model_admin.message_user(
            request,
            f"Cancelled {cancelled} {spec.label} task(s).",
            level=messages.SUCCESS,
        )
    if skipped:
        model_admin.message_user(
            request,
            f"Skipped {skipped} {spec.label} task(s) (already in a terminal state).",
            level=messages.INFO,
        )


def _run_retry_failed_action(
    model_admin: Any,
    request: HttpRequest,
    queryset: QuerySet[Any],
    spec: _AdminTaskSpec,
) -> None:
    permitted = _filter_permitted_objects(model_admin, request, queryset, spec)
    retried = 0
    skipped = 0
    for obj in permitted:
        current_status = getattr(obj, f"{spec.prefix}_status", None)
        if current_status not in _RETRYABLE_ADMIN_STATUSES:
            skipped += 1
            continue
        try:
            getattr(obj, f"{spec.prefix}_start")()
            retried += 1
        except (AsyncTaskAlreadyRunningError, AsyncTaskInvalidStateError):
            skipped += 1
    if retried:
        model_admin.message_user(
            request,
            f"Retried {retried} failed {spec.label} task(s).",
            level=messages.SUCCESS,
        )
    if skipped:
        model_admin.message_user(
            request,
            f"Skipped {skipped} {spec.label} task(s) (not failed/timed out or not restartable).",
            level=messages.INFO,
        )


def _run_reset_action(
    model_admin: Any,
    request: HttpRequest,
    queryset: QuerySet[Any],
    spec: _AdminTaskSpec,
) -> None:
    permitted = _filter_permitted_objects(model_admin, request, queryset, spec)
    count = 0
    for obj in permitted:
        getattr(obj, f"{spec.prefix}_reset")()
        count += 1
    if count:
        model_admin.message_user(
            request,
            f"Reset {count} {spec.label} task(s) to pending.",
            level=messages.SUCCESS,
        )


def _run_reap_action(
    model_admin: Any,
    request: HttpRequest,
    queryset: QuerySet[Any],
    spec: _AdminTaskSpec,
) -> None:
    permitted = _filter_permitted_objects(model_admin, request, queryset, spec)
    selected_pks = {obj.pk for obj in permitted}
    if not selected_pks:
        return
    reaped = reap_stale_tasks(
        queryset.model,
        spec.task_name,
        stale_after=spec.stale_after,
        pks=selected_pks,
    )
    reaped_count = len(reaped)
    skipped_count = len(selected_pks) - reaped_count
    if reaped_count:
        model_admin.message_user(
            request,
            f"Reaped {reaped_count} stale {spec.label} task(s).",
            level=messages.SUCCESS,
        )
    if skipped_count:
        model_admin.message_user(
            request,
            f"Skipped {skipped_count} {spec.label} task(s) "
            "(not stale or not in progress).",
            level=messages.INFO,
        )


def _build_admin_displays(spec: _AdminTaskSpec) -> dict[str, Any]:
    prefix = spec.prefix
    label = spec.label

    @admin.display(description=f"{label} status", ordering=f"{prefix}_status")
    def status_badge(self: Any, obj: Any) -> str:
        return _render_status_badge(obj, spec)

    @admin.display(description=f"{label} progress", ordering=f"{prefix}_progress_pct")
    def progress_display(self: Any, obj: Any) -> str:
        return _render_progress_display(obj, spec)

    @admin.display(description=f"{label} duration", ordering=f"{prefix}_started_at")
    def duration_display(self: Any, obj: Any) -> str:
        return _render_duration_display(obj, spec)

    @admin.display(description=f"{label} task ID", ordering=f"{prefix}_task_id")
    def task_id_display(self: Any, obj: Any) -> str:
        return _render_task_id_display(obj, spec)

    @admin.display(description=f"{label} error")
    def error_preview(self: Any, obj: Any) -> str:
        return _render_error_preview(obj, spec)

    @admin.display(description=f"{label} worker", ordering=f"{prefix}_worker_hostname")
    def worker_hostname_display(self: Any, obj: Any) -> str:
        return _render_worker_hostname_display(obj, spec)

    @admin.display(description=f"{label} heartbeat", ordering=f"{prefix}_heartbeat_at")
    def heartbeat_display(self: Any, obj: Any) -> str:
        return _render_heartbeat_display(obj, spec)

    return {
        f"{prefix}_status_badge": status_badge,
        f"{prefix}_progress_display": progress_display,
        f"{prefix}_duration_display": duration_display,
        f"{prefix}_task_id_display": task_id_display,
        f"{prefix}_error_preview": error_preview,
        f"{prefix}_worker_hostname_display": worker_hostname_display,
        f"{prefix}_heartbeat_display": heartbeat_display,
    }


def _build_admin_actions(spec: _AdminTaskSpec) -> dict[str, Any]:
    @admin.action(
        description=f"Start selected {spec.label} tasks",
        permissions=["change"],
    )
    def action_start(
        self: Any,
        request: HttpRequest,
        queryset: QuerySet[Any],
    ) -> None:
        _run_start_action(self, request, queryset, spec)

    @admin.action(
        description=f"Cancel selected {spec.label} tasks",
        permissions=["change"],
    )
    def action_cancel(
        self: Any,
        request: HttpRequest,
        queryset: QuerySet[Any],
    ) -> None:
        _run_cancel_action(self, request, queryset, spec)

    @admin.action(
        description=f"Retry failed selected {spec.label} tasks",
        permissions=["change"],
    )
    def action_retry_failed(
        self: Any,
        request: HttpRequest,
        queryset: QuerySet[Any],
    ) -> None:
        _run_retry_failed_action(self, request, queryset, spec)

    @admin.action(
        description=f"Reset selected {spec.label} tasks",
        permissions=["change"],
    )
    def action_reset(
        self: Any,
        request: HttpRequest,
        queryset: QuerySet[Any],
    ) -> None:
        _run_reset_action(self, request, queryset, spec)

    @admin.action(
        description=f"Reap stale selected {spec.label} tasks",
        permissions=["change"],
    )
    def action_reap(
        self: Any,
        request: HttpRequest,
        queryset: QuerySet[Any],
    ) -> None:
        _run_reap_action(self, request, queryset, spec)

    return {
        spec.start_action_name: action_start,
        spec.cancel_action_name: action_cancel,
        spec.retry_failed_action_name: action_retry_failed,
        spec.reset_action_name: action_reset,
        spec.reap_action_name: action_reap,
    }


def _action_entry_name(entry: Any) -> str:
    return entry.name if hasattr(entry, "name") else entry[1]


def _merge_base_task_actions(
    model_admin: Any,
    base_actions: list[Any],
    spec: _AdminTaskSpec,
    extra_args: tuple[Any, ...],
    extra_kwargs: dict[str, Any],
) -> list[Any]:
    existing_names = {_action_entry_name(entry) for entry in base_actions}
    merged = list(base_actions)
    for action_name in spec.action_names:
        if action_name not in existing_names:
            resolved = model_admin.get_action(action_name, *extra_args, **extra_kwargs)
            if resolved is not None:
                merged.append(resolved)
                existing_names.add(_action_entry_name(resolved))
    return merged


def make_async_task_admin_mixin(
    task_name: str,
    *,
    stale_after: timedelta = timedelta(minutes=5),
) -> type[AsyncTaskAdminMixin]:
    """Create a ``ModelAdmin`` mixin for monitoring and controlling an async task.

    Provides:
    - ``async_{task_name}_status_badge``: color-coded HTML status badge (including ``QUEUED``)
    - ``async_{task_name}_progress_display``: percentage, progress text, and ETA
    - ``async_{task_name}_duration_display``: elapsed/total run duration (or ``—``)
    - ``async_{task_name}_task_id_display``: Celery task UUID (or ``—``)
    - ``async_{task_name}_error_preview``: truncated error / traceback preview (or ``—``)
    - ``async_{task_name}_worker_hostname_display``: executing worker hostname (or ``—``)
    - ``async_{task_name}_heartbeat_display``: last heartbeat timestamp (or ``—``)
    - Automatic readonly protection via ``get_readonly_fields()`` plus
      ``get_async_{task_name}_readonly_fields()`` for all 12 task fields
    - ``get_async_{task_name}_fieldset()``: collapsible fieldset definition
    - Safe change-permissioned admin actions to start, cancel, retry failed, reset,
      and reap stale rows (registered via ``_get_base_actions`` so Django's
      permission checks, inherited ``get_actions`` filtering, and multi-mixin
      composition all work natively).
    """
    clean_name = validate_task_name(task_name)
    prefix = f"async_{clean_name}"
    label = clean_name.replace("_", " ").title()
    spec = _AdminTaskSpec(
        task_name=clean_name,
        prefix=prefix,
        label=label,
        stale_after=stale_after,
        field_names=(
            f"{prefix}_status",
            f"{prefix}_started_at",
            f"{prefix}_completed_at",
            f"{prefix}_heartbeat_at",
            f"{prefix}_worker_hostname",
            f"{prefix}_task_id",
            f"{prefix}_error",
            f"{prefix}_traceback",
            f"{prefix}_progress_pct",
            f"{prefix}_progress_text",
            f"{prefix}_run_id",
            f"{prefix}_claim_token",
        ),
        start_action_name=f"{prefix}_action_start",
        cancel_action_name=f"{prefix}_action_cancel",
        retry_failed_action_name=f"{prefix}_action_retry_failed",
        reset_action_name=f"{prefix}_action_reset",
        reap_action_name=f"{prefix}_action_reap",
    )

    def get_readonly_task_fields(self: Any) -> tuple[str, ...]:
        return spec.field_names

    def get_readonly_fields(
        self: Any,
        request: HttpRequest,
        obj: Any = None,
    ) -> tuple[str, ...]:
        existing = tuple(super(mixin_cls, self).get_readonly_fields(request, obj))  # type: ignore[misc]
        additions = tuple(f for f in spec.field_names if f not in existing)
        return (*existing, *additions)

    def get_task_fieldset(
        self: Any,
        *,
        title: str | None = None,
        collapsed: bool = True,
    ) -> tuple[str, dict[str, Any]]:
        options: dict[str, Any] = {"fields": spec.field_names}
        if collapsed:
            options["classes"] = ("collapse",)
        return (title or f"{label} Async Task", options)

    def _get_base_actions(
        self: Any,
        *args: Any,
        **kwargs: Any,
    ) -> list[Any]:
        base_actions = super(mixin_cls, self)._get_base_actions(*args, **kwargs)  # type: ignore[misc]
        return _merge_base_task_actions(self, base_actions, spec, args, kwargs)

    class_name = f"Async{_to_pascal_case(clean_name)}TaskAdminMixin"
    attrs: dict[str, Any] = {
        "__module__": __name__,
        "__qualname__": class_name,
        f"get_{prefix}_readonly_fields": get_readonly_task_fields,
        f"get_{prefix}_fieldset": get_task_fieldset,
        "get_readonly_fields": get_readonly_fields,
        "_get_base_actions": _get_base_actions,
        **_build_admin_displays(spec),
        **_build_admin_actions(spec),
    }
    mixin_cls: type[AsyncTaskAdminMixin] = type(
        class_name,
        (AsyncTaskAdminMixin,),
        attrs,
    )
    return mixin_cls
