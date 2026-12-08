"""Bridge-side outbox recovery: keep Studio-visible job status in step with
the intake outbox and the queue after the service turn runs, crashes or is
revoked.

Never admits, never re-runs a turn and never writes the queue. A job whose
admission outcome is unknown (``admission_pending``) stays uncertain until
either its sealed ``ExternalServiceRequest`` is observed (crash after
admission) or Studio replays the same request over the authenticated transport,
which re-sends the stored bytes (see ``service.admit_job``). Tampered rows fail
closed with zero writes and zero sends.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone

from ergonaut.apps.bots.models import StudioBridgeJob
from ergonaut.studio_bridge import intake
from ergonaut.studio_bridge.config import BridgeError

log = logging.getLogger(__name__)

OPEN_STATUSES = (
    StudioBridgeJob.Status.UNCERTAIN,
    StudioBridgeJob.Status.ADMITTED,
    StudioBridgeJob.Status.AWAITING_APPROVAL,
    StudioBridgeJob.Status.IN_PROGRESS,
    StudioBridgeJob.Status.ENQUEUED,
    StudioBridgeJob.Status.AUTHORIZED_FREE,
    StudioBridgeJob.Status.PAUSED,
)
SWEEP_LIMIT = 200
SWEEP_MAX_AGE = timedelta(days=14)
SWEEP_CURSOR_KEY = "ergonaut:sweep_bridge_jobs:cursor"


def _adapter():
    from django.conf import settings

    from ergonaut.studio_bridge.queue_adapter import get_queue_adapter

    allow = bool(getattr(settings, "STORYTIME_RENDER_BRIDGE_ALLOW_FIXTURE_ADAPTER", False))
    return get_queue_adapter(allow_fixture=allow)


def _resolve_registry(registry=None):
    from django_ergo.bots import webhooks

    reg = registry if registry is not None else webhooks.get_registry()
    if reg is None:
        return None
    if callable(getattr(reg, "latest", None)):
        reg = reg.latest()
    return reg


def _loaded_bots(registry=None) -> dict[str, object]:
    reg = _resolve_registry(registry)
    if reg is None:
        return {}
    loaded: dict[str, object] = {}
    for entry in list(reg):
        bot = reg.get(entry) if isinstance(entry, str) else entry
        name = getattr(bot, "name", None)
        if bot is not None and isinstance(name, str) and name:
            loaded[name] = bot
    return loaded


def _bot(name: str, registry=None):
    from django_ergo.bots.background import find_bot

    try:
        return find_bot(name, registry)
    except LookupError:
        return None


def sync_job(job: StudioBridgeJob, *, registry=None) -> StudioBridgeJob | None:
    """Refresh one job from its intake row and the queue (None if bot not loaded, unadmitted, or row invalid)."""
    from ergonaut.studio_bridge.service import _intake_row, _is_unadmitted_uncertain, sync_job_from_queue

    bot = _bot(job.bot_name, registry)
    if bot is None or getattr(bot, "name", None) != job.bot_name:
        return None
    row = _intake_row(job)
    if row is None and _is_unadmitted_uncertain(job):
        return None
    try:
        return sync_job_from_queue(job=job, bot=bot, adapter=_adapter(), outbox=row)
    except BridgeError as exc:
        log.warning("Studio bridge job %s not synced: %s", job.pk, exc.code)
        return None


def sync_for_service_request(request_pk: str, *, registry=None) -> StudioBridgeJob | None:
    """After a service turn settles, refresh the bridge job it belongs to (if any)."""
    from django.core.exceptions import ValidationError
    from django_ergo.conversation.models import ExternalServiceRequest

    try:
        row = ExternalServiceRequest.objects.select_related("session").filter(pk=request_pk).first()
    except (ValueError, ValidationError):
        return None
    if row is None:
        return None
    if not intake.is_valid_intake_row(row):
        log.error(
            "ExternalServiceRequest %s failed integrity check in sync_for_service_request; refusing to sync",
            row.pk,
        )
        return None
    job = StudioBridgeJob.objects.filter(
        bot_name=row.bot_name, service_id=row.issuer_id, intake_request_id=row.request_id
    ).first()
    return sync_job(job, registry=registry) if job is not None else None


def sweep_bridge_jobs(*, registry=None, limit: int = SWEEP_LIMIT) -> int:
    """Refresh open jobs for loaded bots using bounded fair cursor pagination.

    Scoped strictly to loaded bots so unloaded/other bots' rows never enter the
    scan window and are never mutated. Uses a durable cursor over
    ``("updated_at", "pk")`` (Redis-backed with no stale process-local fallback
    after another worker resets it) so stuck, tampered, or unadmitted rows can
    never starve newer healthy bridge jobs.
    """
    from ergonaut.apps.bots import tasks

    if limit <= 0:
        return 0
    reg = _resolve_registry(registry)
    loaded = _loaded_bots(reg)
    if not loaded:
        return 0
    since = timezone.now() - SWEEP_MAX_AGE
    qs = StudioBridgeJob.objects.filter(
        bot_name__in=list(loaded),
        status__in=OPEN_STATUSES,
        created_at__gte=since,
    ).exclude(intake_request_id="")
    return tasks._scan_with_cursor(
        qs,
        cursor_key=SWEEP_CURSOR_KEY,
        ts_field="updated_at",
        handle_row=lambda job: sync_job(job, registry=reg) is not None,
        page_size=limit,
        max_scan=limit,
        max_actions=limit,
    )
