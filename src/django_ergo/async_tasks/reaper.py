"""Stale-task reaper for model-backed async tasks."""

from __future__ import annotations

import logging
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any

from django.db.models import Q
from django.utils import timezone

from django_ergo.async_tasks.registry import get_registered_async_tasks
from django_ergo.async_tasks.types import AsyncTaskError
from django_ergo.async_tasks.types import AsyncTaskStatus
from django_ergo.async_tasks.types import model_meta
from django_ergo.async_tasks.types import task_path_for
from django_ergo.async_tasks.types import validate_task_name

if TYPE_CHECKING:
    from django.db import models

logger = logging.getLogger(__name__)

DEFAULT_STALE_REASON = "Task timed out (stale heartbeat)"


def reap_stale_tasks(
    model_cls: type[models.Model],
    task_name: str,
    *,
    stale_after: timedelta = timedelta(minutes=5),
    now: datetime | None = None,
    status: str = AsyncTaskStatus.TIMED_OUT,
) -> list[Any]:
    """Atomically mark stale ``IN_PROGRESS`` rows as timed out and invoke ``on_reaped``.

    A row is considered stale when its ``heartbeat_at`` is older than ``now - stale_after``,
    or when ``heartbeat_at`` is ``None`` and ``started_at`` is older than ``now - stale_after``.
    """
    clean_name = validate_task_name(task_name)
    prefix = f"async_{clean_name}"
    status_field = f"{prefix}_status"
    started_at_field = f"{prefix}_started_at"
    heartbeat_at_field = f"{prefix}_heartbeat_at"
    completed_at_field = f"{prefix}_completed_at"
    error_field = f"{prefix}_error"

    meta = model_meta(model_cls)
    field_names = {f.name for f in meta.get_fields()}
    if status_field not in field_names:
        msg = (
            f"Model {meta.app_label}.{meta.model_name} does not define "
            f"async task field {status_field!r}."
        )
        raise AsyncTaskError(msg)

    current_time = now if now is not None else timezone.now()
    cutoff = current_time - stale_after
    reason = DEFAULT_STALE_REASON

    stale_q = Q(**{f"{heartbeat_at_field}__lt": cutoff}) | Q(
        **{
            f"{heartbeat_at_field}__isnull": True,
            f"{started_at_field}__lt": cutoff,
        }
    )

    candidate_pks = list(
        model_cls.objects.filter(
            stale_q,
            **{status_field: AsyncTaskStatus.IN_PROGRESS},
        ).values_list("pk", flat=True)
    )

    reaped_pks: list[Any] = []
    for pk in candidate_pks:
        updated = model_cls.objects.filter(
            stale_q,
            pk=pk,
            **{status_field: AsyncTaskStatus.IN_PROGRESS},
        ).update(
            **{
                status_field: status,
                completed_at_field: current_time,
                error_field: reason,
            }
        )
        if not updated:
            continue
        reaped_pks.append(pk)
        instance = model_cls.objects.filter(pk=pk).first()
        if instance is not None:
            hook = getattr(instance, f"{prefix}_on_reaped", None)
            if callable(hook):
                try:
                    hook(reason)
                except Exception:
                    logger.exception(
                        "on_reaped hook failed for %s(%s)",
                        task_path_for(model_cls, clean_name),
                        pk,
                    )

    return reaped_pks


def reap_all_stale_tasks(
    *,
    stale_after: timedelta = timedelta(minutes=5),
    now: datetime | None = None,
    status: str = AsyncTaskStatus.TIMED_OUT,
) -> dict[str, list[Any]]:
    """Run ``reap_stale_tasks`` across every concrete model registered in the process."""
    results: dict[str, list[Any]] = {}
    for model_cls, task_name in get_registered_async_tasks():
        key = task_path_for(model_cls, task_name)
        results[key] = reap_stale_tasks(
            model_cls,
            task_name,
            stale_after=stale_after,
            now=now,
            status=status,
        )
    return results
