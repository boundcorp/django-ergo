"""Lease-aware stale-task reaper for model-backed async tasks."""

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
    from collections.abc import Collection

    from django.db import models

logger = logging.getLogger(__name__)

DEFAULT_STALE_REASON = "Task timed out (stale heartbeat)"
DEFAULT_QUEUED_STALE_REASON = "Task timed out (stuck in queued state)"


def _reap_candidates(  # noqa: PLR0913 - internal helper mirrors explicit reaper inputs
    model_cls: type[models.Model],
    clean_name: str,
    prefix: str,
    filter_q: Q,
    *,
    current_time: datetime,
    target_status: str,
    reason: str,
) -> list[Any]:
    status_field = f"{prefix}_status"
    completed_at_field = f"{prefix}_completed_at"
    error_field = f"{prefix}_error"
    claim_token_field = f"{prefix}_claim_token"
    field_names = {f.name for f in model_meta(model_cls).get_fields()}
    reap_updates: dict[str, Any] = {
        status_field: target_status,
        completed_at_field: current_time,
        error_field: reason,
    }
    if claim_token_field in field_names:
        reap_updates[claim_token_field] = ""

    candidate_pks = list(
        model_cls.objects.filter(filter_q).values_list("pk", flat=True)
    )
    reaped_pks: list[Any] = []
    for pk in candidate_pks:
        updated = model_cls.objects.filter(filter_q, pk=pk).update(**reap_updates)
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


def reap_stale_tasks(  # noqa: PLR0913 - public reaper exposes explicit lease filters
    model_cls: type[models.Model],
    task_name: str,
    *,
    stale_after: timedelta = timedelta(minutes=5),
    now: datetime | None = None,
    status: str = AsyncTaskStatus.TIMED_OUT,
    worker_hostname: str | None = None,
    queued_stale_after: timedelta | None = None,
    pks: Collection[Any] | None = None,
) -> list[Any]:
    """Atomically mark lease-expired ``IN_PROGRESS`` (and optionally ``QUEUED``) rows timed out.

    A running row is considered lease-expired only when its ``heartbeat_at`` is older
    than ``now - stale_after``, or when ``heartbeat_at`` is ``None`` and ``started_at``
    is older than ``now - stale_after``. Healthy rows with fresh heartbeats (including
    rows executing on other pods during rolling deploys) are never reaped.

    When ``worker_hostname`` is provided, only expired ``IN_PROGRESS`` rows owned by
    that worker hostname are reaped (useful when a restarting pod cleans up its own
    orphaned runs without touching other pods).

    When ``queued_stale_after`` is provided (and ``worker_hostname`` is ``None``),
    ``QUEUED`` rows whose queue timestamp (``heartbeat_at``) is older than
    ``now - queued_stale_after`` are also reaped.
    """
    clean_name = validate_task_name(task_name)
    prefix = f"async_{clean_name}"
    status_field = f"{prefix}_status"
    started_at_field = f"{prefix}_started_at"
    heartbeat_at_field = f"{prefix}_heartbeat_at"
    worker_hostname_field = f"{prefix}_worker_hostname"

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

    in_progress_q = Q(**{status_field: AsyncTaskStatus.IN_PROGRESS}) & (
        Q(**{f"{heartbeat_at_field}__lt": cutoff})
        | Q(
            **{
                f"{heartbeat_at_field}__isnull": True,
                f"{started_at_field}__lt": cutoff,
            }
        )
    )
    if worker_hostname is not None:
        in_progress_q &= Q(**{worker_hostname_field: worker_hostname})
    if pks is not None:
        in_progress_q &= Q(pk__in=pks)

    reaped_pks = _reap_candidates(
        model_cls,
        clean_name,
        prefix,
        in_progress_q,
        current_time=current_time,
        target_status=status,
        reason=DEFAULT_STALE_REASON,
    )

    if queued_stale_after is not None and worker_hostname is None:
        queued_cutoff = current_time - queued_stale_after
        queued_q = Q(**{status_field: AsyncTaskStatus.QUEUED}) & (
            Q(**{f"{heartbeat_at_field}__lt": queued_cutoff})
            | Q(
                **{
                    f"{heartbeat_at_field}__isnull": True,
                    f"{started_at_field}__lt": queued_cutoff,
                }
            )
        )
        if pks is not None:
            queued_q &= Q(pk__in=pks)
        reaped_pks.extend(
            _reap_candidates(
                model_cls,
                clean_name,
                prefix,
                queued_q,
                current_time=current_time,
                target_status=status,
                reason=DEFAULT_QUEUED_STALE_REASON,
            )
        )

    return reaped_pks


def reap_all_stale_tasks(
    *,
    stale_after: timedelta = timedelta(minutes=5),
    now: datetime | None = None,
    status: str = AsyncTaskStatus.TIMED_OUT,
    worker_hostname: str | None = None,
    queued_stale_after: timedelta | None = None,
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
            worker_hostname=worker_hostname,
            queued_stale_after=queued_stale_after,
        )
    return results


recover_stale = reap_stale_tasks
recover_all_stale = reap_all_stale_tasks
