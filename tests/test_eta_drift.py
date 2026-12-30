from datetime import UTC
from datetime import datetime
from datetime import timedelta
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from django_ergo.bots import eta_drift
from django_ergo.conversation.metadata import save_other_metadata
from django_ergo.conversation.metadata import update_metadata
from django_ergo.conversation.models import ConversationAttachment
from django_ergo.conversation.models import ConversationSession


@pytest.mark.django_db
def test_ledger_preserves_baseline_and_groups_slips():
    user = get_user_model().objects.create(username="eta-drift")
    session = ConversationSession.objects.create(user=user, metadata={"other": "keep"})
    now = timezone.now()
    initial = eta_drift.update(session.pk, current_eta_min=10, now=now)
    assert initial["reset_count"] == 0
    assert initial["task_key"] == "default"
    assert initial["status"] == "active"
    assert not initial["anti_zeno_triggered"]

    revised = eta_drift.update(
        session.pk,
        current_eta_min=12,
        slip_event={"reason_kind": "infra_wait", "delta_minutes": 3, "note": "CI"},
        now=now + timedelta(minutes=4),
    )
    assert revised["initial_eta_min"] == 10
    assert revised["reset_count"] == 1
    assert revised["slip_ratio"] == 1.6
    assert revised["anti_zeno_triggered"]
    assert revised["slip_attribution"]["infra_wait"][0]["note"] == "CI"

    read = eta_drift.update(session.pk, now=now + timedelta(minutes=4))
    assert read == revised

    # Second schedule extension (projected 18 > 16 + 0.5) increments reset_count to 2.
    revised = eta_drift.update(
        session.pk,
        current_eta_min=12,
        now=now + timedelta(minutes=6),
        slip_event={"reason_kind": "slow_rate"},
    )
    assert revised["reset_count"] == 2
    assert revised["anti_zeno_triggered"]
    session.refresh_from_db()
    assert session.metadata["other"] == "keep"


@pytest.mark.django_db
def test_on_time_and_early_countdown_never_triggers_false_resets():
    user = get_user_model().objects.create(username="eta-countdown")
    session = ConversationSession.objects.create(user=user)
    now = timezone.now()
    eta_drift.update(session.pk, current_eta_min=30, now=now)

    # Normal on-time countdown: 30m -> 20m at t=10 -> 10m at t=20 -> 0m at t=30.
    t10 = eta_drift.update(
        session.pk, current_eta_min=20, now=now + timedelta(minutes=10)
    )
    assert t10["reset_count"] == 0
    assert not t10["anti_zeno_triggered"]

    # Small rounding jitter within RESET_TOLERANCE_MINUTES (0.5m) does not reset,
    # and does not let prev_projected_total creep upward.
    t20_jitter = eta_drift.update(
        session.pk, current_eta_min=10, now=now + timedelta(minutes=20.4)
    )
    assert t20_jitter["reset_count"] == 0
    assert t20_jitter["prev_projected_total"] == 30.0

    # Early finish (current_eta_min == 0 while on-time) succeeds with reset_count == 0.
    t25_done = eta_drift.update(
        session.pk, current_eta_min=0, now=now + timedelta(minutes=25)
    )
    assert t25_done["reset_count"] == 0
    assert t25_done["prev_projected_total"] == 25.0
    assert not t25_done["anti_zeno_triggered"]


@pytest.mark.django_db
def test_on_time_countdown_after_attributed_slip_succeeds_without_duplicate_event():
    user = get_user_model().objects.create(username="eta-after-slip")
    session = ConversationSession.objects.create(user=user)
    now = timezone.now()
    eta_drift.update(session.pk, current_eta_min=10, now=now)
    eta_drift.update(
        session.pk,
        current_eta_min=12,
        now=now + timedelta(minutes=4),
        slip_event={"reason_kind": "infra_wait", "note": "CI queue"},
    )
    # Tracking cleanly on the revised 16m target (t=10, remaining=6 -> projected=16).
    progress = eta_drift.update(
        session.pk, current_eta_min=6, now=now + timedelta(minutes=10)
    )
    assert progress["reset_count"] == 1
    assert progress["projected_total_minutes"] == 16.0
    # Extending again past 16.5m DOES require a new attribution.
    with pytest.raises(ValueError, match="allowed reason codes"):
        eta_drift.update(session.pk, current_eta_min=8, now=now + timedelta(minutes=12))


@pytest.mark.django_db
def test_zero_baseline_and_invalid_inputs():
    user = get_user_model().objects.create(username="eta-zero")
    session = ConversationSession.objects.create(user=user)
    assert eta_drift.update(session.pk) is None
    with pytest.raises(ValueError, match="finite nonnegative"):
        eta_drift.update(session.pk, current_eta_min=-1)
    with pytest.raises(ValueError, match="finite nonnegative"):
        eta_drift.update(session.pk, current_eta_min=True)
    with pytest.raises(ValueError, match="reason_kind"):
        eta_drift.update(
            session.pk, current_eta_min=1, slip_event={"reason_kind": "bad"}
        )
    with pytest.raises(ValueError, match="finite nonnegative"):
        eta_drift.update(
            session.pk,
            current_eta_min=10,
            slip_event={"reason_kind": "infra_wait", "delta_minutes": False},
        )
    with pytest.raises(ValueError, match="greater than zero"):
        eta_drift.update(session.pk, current_eta_min=0)
    with pytest.raises(TypeError, match="boolean"):
        eta_drift.update(session.pk, complete="yes")  # type: ignore[arg-type]


@pytest.mark.django_db
def test_event_validation_and_exact_threshold():
    user = get_user_model().objects.create(username="eta-validation")
    session = ConversationSession.objects.create(user=user)
    with pytest.raises(ValueError, match="baseline"):
        eta_drift.update(session.pk, slip_event={"reason_kind": "infra_wait"})
    now = timezone.now()
    eta_drift.update(session.pk, current_eta_min=10, now=now)
    at_threshold = eta_drift.update(session.pk, now=now + timedelta(minutes=5))
    assert at_threshold["slip_ratio"] == 1.5
    assert not at_threshold["anti_zeno_triggered"]
    with pytest.raises(ValueError, match="finite nonnegative"):
        eta_drift.update(
            session.pk,
            current_eta_min=1,
            slip_event={"reason_kind": "infra_wait", "delta_minutes": -2},
        )
    assert eta_drift.update(session.pk, now=now)["reset_count"] == 0


@pytest.mark.django_db
def test_update_requires_attribution_at_both_thresholds():
    user = get_user_model().objects.create(username="eta-attribution")
    session = ConversationSession.objects.create(user=user)
    now = timezone.now()
    eta_drift.update(session.pk, current_eta_min=10, now=now)
    # Threshold 1: single slip > 1.5x without attribution fails.
    with pytest.raises(ValueError, match="allowed reason codes"):
        eta_drift.update(session.pk, current_eta_min=12, now=now + timedelta(minutes=4))

    # Threshold 2: two schedule extensions (reset_count >= 2) while slip_ratio <= 1.5.
    ext1 = eta_drift.update(
        session.pk, current_eta_min=11, now=now + timedelta(minutes=1)
    )
    assert ext1["reset_count"] == 1
    with pytest.raises(ValueError, match="allowed reason codes"):
        eta_drift.update(session.pk, current_eta_min=11, now=now + timedelta(minutes=3))
    assert eta_drift.update(session.pk, now=now)["reset_count"] == 1

    # Single large slip on a tiny baseline (below 0.5m tolerance) still triggers slip_ratio > 1.5.
    eta_drift.update(session.pk, current_eta_min=0.5, task_key="tiny", now=now)
    with pytest.raises(ValueError, match="allowed reason codes"):
        eta_drift.update(session.pk, current_eta_min=0.8, task_key="tiny", now=now)


@pytest.mark.django_db
def test_task_scoping_completion_lifecycle_and_legacy_migration():
    user = get_user_model().objects.create(username="eta-lifecycle")
    now = timezone.now()
    # Legacy flat metadata under eta_drift must still be readable under task_key="default".
    legacy_session = ConversationSession.objects.create(
        user=user,
        metadata={
            "eta_drift": {
                "initial_eta_min": 20.0,
                "initial_at": now.isoformat(),
                "current_eta_min": 20.0,
                "updated_at": now.isoformat(),
                "reset_count": 0,
                "slip_events": [],
            }
        },
    )
    legacy_read = eta_drift.update(legacy_session.pk, now=now + timedelta(minutes=5))
    assert legacy_read["task_key"] == "default"
    assert legacy_read["status"] == "active"
    assert legacy_read["elapsed_minutes"] == 5.0

    # Multiple tasks in one persistent chat are isolated.
    eta_drift.update(legacy_session.pk, current_eta_min=30, task_key="day1", now=now)
    eta_drift.update(legacy_session.pk, current_eta_min=15, task_key="day2", now=now)
    assert (
        eta_drift.update(legacy_session.pk, task_key="day2", now=now)["initial_eta_min"]
        == 15
    )

    # Completing day1 on time freezes elapsed_minutes at completed_at.
    done = eta_drift.update(
        legacy_session.pk,
        task_key="day1",
        complete=True,
        now=now + timedelta(minutes=22),
    )
    assert done["status"] == "completed"
    assert done["completed_at"] is not None
    assert done["current_eta_min"] == 0.0
    later = eta_drift.update(
        legacy_session.pk, task_key="day1", now=now + timedelta(days=2)
    )
    assert later["elapsed_minutes"] == 22.0

    # Restarting under the same task_key archives the completed ledger and starts fresh.
    restarted = eta_drift.update(
        legacy_session.pk,
        current_eta_min=12,
        task_key="day1",
        now=now + timedelta(days=1),
    )
    assert restarted["status"] == "active"
    assert restarted["initial_eta_min"] == 12.0
    assert restarted["reset_count"] == 0
    legacy_session.refresh_from_db()
    assert len(legacy_session.metadata["eta_drift"]["history"]) == 1

    # Cannot silently complete an unattributed slipped active task.
    with pytest.raises(ValueError, match="allowed reason codes"):
        eta_drift.update(
            legacy_session.pk,
            task_key="day2",
            complete=True,
            now=now + timedelta(minutes=30),
        )
    # Completing with attribution succeeds cleanly.
    slipped_done = eta_drift.update(
        legacy_session.pk,
        task_key="day2",
        complete=True,
        slip_event={"reason_kind": "scope_change", "note": "extra migration"},
        now=now + timedelta(minutes=30),
    )
    assert slipped_done["status"] == "completed"
    assert (
        slipped_done["slip_attribution"]["scope_change"][0]["note"] == "extra migration"
    )


def test_describe_normalizes_naive_and_aware_datetimes():
    naive_start = datetime(2026, 12, 30, 10, 0, 0)  # noqa: DTZ001
    aware_now = datetime(2026, 12, 30, 10, 10, 0, tzinfo=UTC)
    ledger_naive = {
        "initial_eta_min": 20.0,
        "initial_at": naive_start.isoformat(),
        "current_eta_min": 10.0,
        "updated_at": naive_start.isoformat(),
        "reset_count": 0,
        "slip_events": [],
    }
    res1 = eta_drift.describe(ledger_naive, now=aware_now)
    assert res1["elapsed_minutes"] == 10.0

    ledger_aware = {**ledger_naive, "initial_at": aware_now.isoformat()}
    naive_later = datetime(2026, 12, 30, 10, 25, 0)  # noqa: DTZ001
    res2 = eta_drift.describe(ledger_aware, now=naive_later)
    assert res2["elapsed_minutes"] == 15.0


@pytest.mark.django_db
def test_read_only_eta_drift_is_lock_free_and_write_uses_no_key_update():
    user = get_user_model().objects.create(username="eta-lock")
    session = ConversationSession.objects.create(user=user)
    with CaptureQueriesContext(connection) as write_ctx:
        eta_drift.update(session.pk, current_eta_min=10)
    write_sql = "\n".join(q["sql"] for q in write_ctx)
    assert "FOR NO KEY UPDATE" in write_sql.upper()

    with CaptureQueriesContext(connection) as read_ctx:
        ledger = eta_drift.update(session.pk)
    assert ledger is not None
    assert len(read_ctx) == 1
    assert "FOR UPDATE" not in read_ctx[0]["sql"].upper()
    assert "FOR NO KEY UPDATE" not in read_ctx[0]["sql"].upper()


@pytest.mark.django_db
def test_deleted_and_unsaved_sessions_do_not_crash():
    user = get_user_model().objects.create(username="eta-missing")
    unsaved = ConversationSession(
        user=user, engine_type="openai", transport_type="api", status="active"
    )
    assert update_metadata(unsaved, updates={"k": "v"}) is False
    assert save_other_metadata(unsaved) is False

    missing_id = uuid4()
    assert eta_drift.update(missing_id) is None
    assert eta_drift.update(missing_id, current_eta_min=10) is None

    session = ConversationSession.objects.create(user=user, metadata={"k": "old"})
    stale = ConversationSession.objects.get(pk=session.pk)
    session.delete()
    assert update_metadata(stale, updates={"k": "new"}) is False
    assert save_other_metadata(stale) is False
    assert eta_drift.update(stale.pk, current_eta_min=10) is None


@pytest.mark.django_db
def test_update_metadata_preserves_concurrent_non_drift_keys():
    user = get_user_model().objects.create(username="eta-stale-keys")
    session = ConversationSession.objects.create(
        user=user, metadata={"effort": "low", "keep": "yes"}
    )
    stale_a = ConversationSession.objects.get(pk=session.pk)
    stale_b = ConversationSession.objects.get(pk=session.pk)

    eta_drift.update(session.pk, current_eta_min=10)
    assert update_metadata(stale_a, updates={"effort": "high"}) is True
    assert update_metadata(stale_b, updates={"todos": ["ship"]}) is True

    session.refresh_from_db()
    assert session.metadata["effort"] == "high"
    assert session.metadata["todos"] == ["ship"]
    assert session.metadata["keep"] == "yes"
    assert session.metadata["eta_drift"]["tasks"]["default"]["initial_eta_min"] == 10

    # Fallback save_other_metadata also preserves eta_drift.
    stale_a.metadata["effort"] = "medium"
    assert save_other_metadata(stale_a) is True
    session.refresh_from_db()
    assert session.metadata["effort"] == "medium"
    assert session.metadata["eta_drift"]["tasks"]["default"]["initial_eta_min"] == 10


@pytest.mark.django_db(transaction=True)
def test_concurrent_metadata_save_and_fk_insert_cannot_erase_ledger():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections
    from django.db import transaction

    user = get_user_model().objects.create(username="eta-race")
    session = ConversationSession.objects.create(user=user, metadata={"other": "old"})
    stale = ConversationSession.objects.get(pk=session.pk)
    locked = Event()
    release = Event()

    def write_ledger():
        close_old_connections()
        try:
            with transaction.atomic():
                ConversationSession.objects.select_for_update(no_key=True).get(
                    pk=session.pk
                )
                eta_drift.update(session.pk, current_eta_min=10)
                locked.set()
                assert release.wait(5)
        finally:
            close_old_connections()

    def insert_child_attachment():
        close_old_connections()
        try:
            assert locked.wait(5)
            # FOR NO KEY UPDATE must allow concurrent FK child inserts without blocking!
            ConversationAttachment.objects.create(
                session=session,
                source="bot",
                kind="document",
                url="https://github.com/owner/repo/pull/99",
                metadata={"link": "github_pr", "repo": "owner/repo", "number": 99},
            )
            release.set()
        finally:
            close_old_connections()

    def write_stale():
        close_old_connections()
        try:
            assert locked.wait(5)
            update_metadata(stale, updates={"other": "new"})
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=3) as pool:
        writer = pool.submit(write_ledger)
        assert locked.wait(5)
        child = pool.submit(insert_child_attachment)
        other = pool.submit(write_stale)
        child.result(timeout=10)
        writer.result(timeout=10)
        other.result(timeout=10)
    session.refresh_from_db()
    assert session.metadata["other"] == "new"
    assert session.metadata["eta_drift"]["tasks"]["default"]["initial_eta_min"] == 10


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_session_manager_close_session_preserves_metadata():
    from asgiref.sync import sync_to_async

    from django_ergo.conversation.manager import SessionManager

    user = await get_user_model().objects.acreate(username="eta-close-session")
    session = await ConversationSession.objects.acreate(
        user=user,
        engine_type="openai",
        transport_type="api",
        status="active",
        metadata={"other": "initial"},
    )
    stale = await ConversationSession.objects.aget(pk=session.pk)
    await sync_to_async(eta_drift.update)(session.pk, current_eta_min=20)
    await sync_to_async(update_metadata)(session, updates={"other": "updated"})

    await SessionManager().close_session(stale)
    await session.arefresh_from_db()
    assert session.status == "completed"
    assert session.metadata["other"] == "updated"
    assert session.metadata["eta_drift"]["tasks"]["default"]["initial_eta_min"] == 20
