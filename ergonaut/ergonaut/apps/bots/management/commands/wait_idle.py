"""Wait until no bot turn or worker is running, so a restart doesn't cut one off.

    ergonaut manage wait_idle && systemctl restart ergonaut   # or your run script

Exits 0 once no session holds its turn lock, no worker-tracked call is in
progress and no worker (``ergo_worker_start``, Orca) is queued or running, or 1
after ``--timeout`` seconds (default 30 minutes). ``--ignore-workers`` waits
for turns, and for ``local_shell`` jobs whose agent is running (they run in
this pod and a restart kills them), but not other workers. ``--quiet-for`` makes it wait until it has seen nothing running
for that many seconds in a row, so a chat that answers in a few quick turns
isn't caught between two of them.

``ergonaut upgrade`` uses the same gate (``wait_until_idle``).
"""

from __future__ import annotations

import time
from collections.abc import Callable

from django.core.management.base import BaseCommand


def running_sessions() -> list[str]:
    """Sessions with a turn running now: a held turn lock, or a running call
    (``messaging.running_turn``)."""
    from django_ergo.bots.messaging import running_turn
    from django_ergo.conversation.models import StructuredCall

    from ergonaut.apps.bots import tasks

    ids = {
        str(sid)
        for sid in StructuredCall.objects.filter(running_turn(), session__isnull=False).values_list(
            "session_id", flat=True
        )
    }
    client = tasks.redis_client()
    if client is not None:
        ids = {sid for sid in ids if tasks.turn_running(sid)}
        for key in client.scan_iter("ergonaut:turn:*"):
            name = key.decode() if isinstance(key, bytes) else key
            sid = name.split(":")[2]
            if name == f"ergonaut:turn:{sid}":
                ids.add(sid)
    return sorted(ids)


def active_workers(*, draining=False) -> list[str]:
    """Workers queued or running, as ``bot: title``."""
    from django.db.models import Q
    from django_ergo.conversation.models import Worker, WorkerStatus

    rows = Worker.objects.filter(status__in=[WorkerStatus.QUEUED, WorkerStatus.RUNNING])
    if draining:
        rows = rows.filter(
            Q(status=WorkerStatus.RUNNING)
            | Q(started_at__isnull=False)
            | Q(function__startswith="agent:")
            | Q(function="orca:watch")
        )
    rows = rows.values_list("bot_name", "title")
    return sorted(f"{bot}: {title}" for bot, title in rows)


def running_local_jobs() -> list[str]:
    """``local_shell`` jobs whose agent is running now, as ``bot: title``. Unlike
    Orca agents, these run inside the pod that launched them and die with it, so
    they count even when the gate ignores workers. A job waiting for an answer
    has no live run and doesn't count."""
    from pathlib import Path

    from django_ergo.conversation.models import Worker, WorkerStatus
    from django_ergo.plugins.local_shell import job_running

    rows = Worker.objects.filter(status__in=[WorkerStatus.QUEUED, WorkerStatus.RUNNING], function="agent:local")
    found = []
    for worker in rows:
        folder = ((worker.args or {}).get("handle") or {}).get("dir")
        if folder and job_running(Path(folder)):
            found.append(f"{worker.bot_name}: {worker.title}")
    return sorted(found)


def running_sessionless_calls() -> list[str]:
    """In-progress standalone StructuredCalls that have no ConversationSession."""
    from django_ergo.bots.messaging import running_turn
    from django_ergo.conversation.models import StructuredCall

    ids = StructuredCall.objects.filter(running_turn(), session__isnull=True).values_list("id", flat=True)
    return sorted(str(cid) for cid in ids)


def active_voice_sessions(*, draining: bool = False) -> list[str]:
    """Live realtime voice sessions that a voice-bridge restart would disconnect."""
    from datetime import timedelta

    from django.utils import timezone

    from ergonaut.api.realtime_voice import BRIDGE_LEASE_SECONDS, bridge_lease_expired
    from ergonaut.apps.bots.models import RealtimeVoiceSession

    now = timezone.now()
    found = []
    rows = RealtimeVoiceSession.objects.filter(status="active").exclude(standby_state="standby")
    for row in rows:
        if row.bridge_started_at is not None:
            if not bridge_lease_expired(row, now):
                found.append(str(row.id))
        elif not draining and row.created_at and row.created_at >= now - timedelta(seconds=BRIDGE_LEASE_SECONDS):
            found.append(str(row.id))
    return sorted(found)


def active_illustrations() -> list[str]:
    """In-flight standalone illustration generation jobs."""
    from ergonaut.apps.bots.models import IllustrationJob

    ids = IllustrationJob.objects.filter(status=IllustrationJob.Status.RUNNING).values_list("id", flat=True)
    return sorted(str(iid) for iid in ids)


def queued_dispatches() -> list[str]:
    """Turn or thread-message dispatches currently queued in Redis."""
    from ergonaut.apps.bots import tasks

    client = tasks.redis_client()
    if client is None:
        return []
    found = set()
    for key in client.scan_iter("ergonaut:turn:*:pending:*"):
        name = key.decode() if isinstance(key, bytes) else key
        parts = name.split(":")
        if len(parts) == 5 and parts[0] == "ergonaut" and parts[1] == "turn" and parts[3] == "pending":
            found.add(f"{parts[4]}:{parts[2]}")
    return sorted(found)


def busy(*, workers: bool = True, draining: bool = False) -> list[str]:
    """What would be cut off by a restart now; empty when idle."""
    from django_ergo.bots.admission_drain import enabled, executions_active

    items = [f"turn {sid}" for sid in running_sessions()]
    items += [f"call {cid}" for cid in running_sessionless_calls()]
    items += [f"voice {vid}" for vid in active_voice_sessions(draining=draining)]
    items += [f"illustration {iid}" for iid in active_illustrations()]
    if not draining:
        items += [f"queued {qid}" for qid in queued_dispatches()]
    if enabled() and executions_active():
        items.append("admitted execution")
    if workers:
        items += [f"worker {w}" for w in active_workers(draining=draining)]
    else:
        items += [f"job {j}" for j in running_local_jobs()]
    return items


def wait_until_idle(
    *,
    timeout: float = 30 * 60,
    quiet_for: float = 20,
    poll: float = 5,
    workers: bool = True,
    log: Callable[[str], None] = print,
    observe=None,
) -> bool:
    """Block until nothing has been running for ``quiet_for`` seconds; False after ``timeout``."""
    deadline = time.monotonic() + timeout
    quiet_since = None
    last = None
    while True:
        items = (observe or busy)(workers=workers)
        now = time.monotonic()
        if items:
            quiet_since = None
            if items != last:
                log(f"waiting for {len(items)}: {', '.join(items)}")
            last = items
        else:
            quiet_since = quiet_since or now
            if now - quiet_since >= quiet_for:
                return True
        if now >= deadline:
            log(f"still busy after {timeout:.0f}s: {', '.join(items)}")
            return False
        time.sleep(poll)


class Command(BaseCommand):
    help = "Wait until no bot turn or worker is running (run before restarting Ergonaut)."

    def add_arguments(self, parser):
        parser.add_argument("--timeout", type=float, default=30 * 60)
        parser.add_argument("--quiet-for", type=float, default=20)
        parser.add_argument("--poll", type=float, default=5)
        parser.add_argument("--ignore-workers", action="store_true", help="wait for turns only")

    def handle(self, *args, timeout, quiet_for, poll, ignore_workers, **options):
        idle = wait_until_idle(
            timeout=timeout,
            quiet_for=quiet_for,
            poll=poll,
            workers=not ignore_workers,
            log=self.stdout.write,
        )
        if not idle:
            raise SystemExit(1)
        self.stdout.write("idle")
