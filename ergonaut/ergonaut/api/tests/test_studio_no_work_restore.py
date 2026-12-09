"""The runbook's fence replay (docs/studio-no-work-fence-export.sql) after a restore that lost the fence.

The loss is simulated on the test database by removing the closure and tombstones with TRUNCATE,
which the row guards do not stop, and putting the job and intents back as they were.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from django.db import DatabaseError, connection, transaction
from django_ergo.conversation.models import ExternalServiceRequest

from ergonaut.api.tests.studio_closure_support import INTENT, no_network, studio  # noqa: F401
from ergonaut.apps.bots.models import StudioBridgeClosure, StudioBridgeIntent, StudioBridgeJob
from ergonaut.studio_bridge.closure import close_no_work
from ergonaut.studio_bridge.queue_ids import queue_intent_id

EXPORT = Path(__file__).resolve().parents[4] / "docs" / "studio-no-work-fence-export.sql"
QID = queue_intent_id(INTENT)


def _close(studio, job):  # noqa: F811
    dry = close_no_work(job_id=str(job.pk), bot=studio.bot)
    close_no_work(
        job_id=str(job.pk),
        bot=studio.bot,
        apply=True,
        operator="test",
        authorization_ref="approval 'quoted' 100% \\ test",
        expect_digest=dry["evidence_sha256"],
    )
    return StudioBridgeClosure.objects.filter(job=job).values().get()


def _export() -> list[str]:
    with connection.cursor() as cursor:
        cursor.execute(EXPORT.read_text())
        return [line for (line,) in cursor.fetchall()]


def _replay(script: list[str]) -> None:
    """One statement at a time, stopping at the first error, like ``psql -v ON_ERROR_STOP=1``."""
    with connection.cursor() as cursor:
        try:
            for statement in script:
                cursor.execute(statement)
        except DatabaseError:
            cursor.execute("ROLLBACK")
            raise


def _lose_the_fence(studio, job):  # noqa: F811
    tombstones = studio.table("ClosedQueueIntent")._meta.db_table
    with connection.cursor() as cursor:
        cursor.execute(f"TRUNCATE {tombstones}, {StudioBridgeClosure._meta.db_table}")
    StudioBridgeJob.objects.filter(pk=job.pk).update(status="uncertain")
    StudioBridgeIntent.objects.filter(job=job).update(state="unknown", closed_out=False, reconciliation_required=True)


def _can_queue(studio) -> bool:  # noqa: F811
    """Whether the queue accepts a row for the intent. Writes nothing."""
    try:
        with transaction.atomic():
            studio.table("ImageJob").objects.create(
                intent_id=QID, project="elsewhere", episode="x", shot="S9", fingerprint="f" * 64
            )
            transaction.set_rollback(True)
    except DatabaseError:
        return False
    return True


def test_replay_restores_a_lost_fence(studio):  # noqa: F811
    job = studio.stalled()
    closed = _close(studio, job)
    script = _export()
    _lose_the_fence(studio, job)
    assert _can_queue(studio)

    _replay(script)
    _replay(script)  # a second run changes nothing

    assert StudioBridgeClosure.objects.filter(job=job).values().get() == closed
    job.refresh_from_db()
    assert job.status == "closed_no_work"
    assert [(i.state, i.closed_out) for i in job.intents.all()] == [("closed_no_work", True)]
    assert studio.table("ClosedQueueIntent").objects.get().intent_id == QID
    assert not _can_queue(studio)


def test_replay_fails_loudly_but_keeps_tombstones_when_the_job_is_gone(studio):  # noqa: F811
    job = studio.stalled()
    _close(studio, job)
    script = _export()
    _lose_the_fence(studio, job)
    with connection.cursor() as cursor:
        cursor.execute(f"TRUNCATE {StudioBridgeJob._meta.db_table} CASCADE")

    with pytest.raises(DatabaseError, match="not in a closable state"):
        _replay(script)

    assert not StudioBridgeClosure.objects.exists()
    assert not _can_queue(studio)


def test_replay_reports_an_intake_request_left_open(studio):  # noqa: F811
    job = studio.stalled()
    _close(studio, job)
    script = _export()
    _lose_the_fence(studio, job)
    ExternalServiceRequest.objects.filter(request_id=job.intake_request_id).update(status="admitted")

    with pytest.raises(DatabaseError, match="intake request"):
        _replay(script)

    assert not _can_queue(studio)
