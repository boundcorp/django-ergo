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

import contextlib
import logging
import secrets
import threading
from datetime import timedelta

from django.db import connection
from django.utils import timezone

from ergonaut.apps.bots.models import StudioBridgeJob
from ergonaut.studio_bridge import intake
from ergonaut.studio_bridge.config import BridgeError
from ergonaut.studio_bridge.service import OPEN_STATUSES

log = logging.getLogger(__name__)

SWEEP_LIMIT = 200
SWEEP_MAX_AGE = timedelta(days=14)
SWEEP_CURSOR_KEY = "ergonaut:sweep_bridge_jobs:cursor"
SWEEP_LOCK_KEY = "ergonaut:sweep_bridge_jobs:lock"
SWEEP_LOCK_TTL_SECONDS = 55
# Signed 64-bit PostgreSQL advisory lock key derived from ASCII "STBRIDGE".
SWEEP_ADVISORY_LOCK_KEY = 0x5354425249444745
_REDIS_RELEASE_LUA = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
_REDIS_LOCK_FALLBACK = object()
_LOCAL_SWEEP_LOCK = threading.Lock()


@contextlib.contextmanager
def _sweep_lock():
    """Serialize ``sweep_bridge_jobs`` across beat workers and threads without blocking.

    Uses a non-blocking Redis lock (when Redis supports ``SET NX EX``) layered
    with a dedicated non-pooled PostgreSQL session advisory lock connection (or
    an in-process lock on non-PG backends) so concurrent beat replicas never
    scan the same page twice or regress the shared cursor even across Redis
    resets, aborted transactions, pooled connections, or fake test clients.
    """
    from ergonaut.apps.bots import tasks

    redis_client = tasks.redis_client()
    redis_token = secrets.token_hex(16)
    redis_acquired = False
    pg_holder = None
    pg_acquired = False
    local_acquired = False

    try:
        if redis_client is not None and callable(getattr(redis_client, "set", None)):
            acquired: object = _REDIS_LOCK_FALLBACK
            try:
                acquired = redis_client.set(SWEEP_LOCK_KEY, redis_token, ex=SWEEP_LOCK_TTL_SECONDS, nx=True)
            except TypeError:
                # Minimal test stand-ins that omit ``nx`` fall through to PG/local locking.
                acquired = _REDIS_LOCK_FALLBACK
            except Exception:  # noqa: BLE001 — fall through to PG/local locking if Redis is degraded
                log.warning("Studio bridge sweep Redis lock failed; falling back to DB advisory lock", exc_info=True)
                acquired = _REDIS_LOCK_FALLBACK
            if acquired is not _REDIS_LOCK_FALLBACK:
                if not acquired:
                    yield False
                    return
                redis_acquired = True

        if connection.vendor == "postgresql":
            pg_holder = connection.copy()
            pg_holder.settings_dict["OPTIONS"] = dict(pg_holder.settings_dict.get("OPTIONS", {}))
            pg_holder.settings_dict["OPTIONS"].pop("pool", None)
            pg_holder.settings_dict["CONN_MAX_AGE"] = 0
            with pg_holder.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(%s)", [SWEEP_ADVISORY_LOCK_KEY])
                row = cur.fetchone()
                pg_acquired = bool(row and row[0])
            if not pg_acquired:
                yield False
                return
        else:
            local_acquired = _LOCAL_SWEEP_LOCK.acquire(blocking=False)
            if not local_acquired:
                yield False
                return
        yield True
    finally:
        if pg_holder is not None:
            try:
                if pg_acquired:
                    try:
                        with pg_holder.cursor() as cur:
                            cur.execute("SELECT pg_advisory_unlock(%s)", [SWEEP_ADVISORY_LOCK_KEY])
                    except Exception:  # noqa: BLE001 — closing the dedicated connection releases the session lock
                        log.warning(
                            "Could not unlock Studio bridge sweep advisory lock; closing dedicated connection",
                            exc_info=True,
                        )
            finally:
                with contextlib.suppress(Exception):
                    pg_holder.close()
        if local_acquired:
            _LOCAL_SWEEP_LOCK.release()
        if redis_acquired and redis_client is not None:
            with contextlib.suppress(Exception):
                eval_fn = getattr(redis_client, "eval", None)
                if callable(eval_fn):
                    eval_fn(_REDIS_RELEASE_LUA, 1, SWEEP_LOCK_KEY, redis_token)
                elif callable(getattr(redis_client, "get", None)) and callable(getattr(redis_client, "delete", None)):
                    current = redis_client.get(SWEEP_LOCK_KEY)
                    if isinstance(current, bytes):
                        current = current.decode("utf-8", errors="ignore")
                    if current == redis_token:
                        redis_client.delete(SWEEP_LOCK_KEY)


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


def sync_job(
    job: StudioBridgeJob,
    *,
    registry=None,
    open_only: bool = False,
    skip_locked: bool = False,
    changed_only: bool = False,
) -> StudioBridgeJob | None:
    """Refresh one job from its intake row and the queue (None if bot not loaded, unadmitted, unchanged, or row invalid)."""
    from ergonaut.studio_bridge.service import _intake_row, _is_unadmitted_uncertain, sync_job_from_queue

    bot = _bot(job.bot_name, registry)
    if bot is None or getattr(bot, "name", None) != job.bot_name:
        return None
    row = _intake_row(job)
    if row is None and _is_unadmitted_uncertain(job):
        return None
    try:
        return sync_job_from_queue(
            job=job,
            bot=bot,
            adapter=_adapter(),
            outbox=row,
            open_only=open_only,
            skip_locked=skip_locked,
            changed_only=changed_only,
        )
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
    """Refresh open jobs for loaded bots using serialized, bounded fair cursor pagination.

    Scoped strictly to loaded bots so unloaded/other bots' rows never enter the
    scan window and are never mutated. Paginates on immutable ``("created_at", "pk")``
    (Redis-backed with no stale process-local fallback after another worker resets
    it) and serializes concurrent beat workers with a non-blocking sweep lock plus
    per-row ``select_for_update(skip_locked=True)`` + open-status re-check so open
    rows, stuck rows, or concurrent beat workers never cause starvation or
    duplicate processing.
    """
    from ergonaut.apps.bots import tasks

    if limit <= 0:
        return 0
    reg = _resolve_registry(registry)
    loaded = _loaded_bots(reg)
    if not loaded:
        return 0
    with _sweep_lock() as acquired:
        if not acquired:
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
            ts_field="created_at",
            handle_row=lambda job: (
                sync_job(job, registry=reg, open_only=True, skip_locked=True, changed_only=True) is not None
            ),
            page_size=limit,
            max_scan=limit,
            max_actions=limit,
        )
