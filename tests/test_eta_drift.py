from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from django_ergo.bots import eta_drift
from django_ergo.conversation.models import ConversationSession


@pytest.mark.django_db
def test_ledger_preserves_baseline_and_groups_slips():
    user = get_user_model().objects.create(username="eta-drift")
    session = ConversationSession.objects.create(user=user, metadata={"other": "keep"})
    now = timezone.now()
    initial = eta_drift.update(session.pk, current_eta_min=10, now=now)
    assert initial["reset_count"] == 0
    assert not initial["anti_zeno_triggered"]
    revised = eta_drift.update(
        session.pk,
        current_eta_min=12,
        slip_event={"reason_kind": "infra_wait", "delta_minutes": 3, "note": "CI"},
        now=now + timedelta(minutes=4),
    )
    assert revised["initial_eta_min"] == 10
    assert revised["slip_ratio"] == 1.6
    assert revised["anti_zeno_triggered"]
    assert revised["slip_attribution"]["infra_wait"][0]["note"] == "CI"
    read = eta_drift.update(session.pk, now=now + timedelta(minutes=4))
    assert read == revised
    revised = eta_drift.update(
        session.pk,
        current_eta_min=1,
        now=now,
        slip_event={"reason_kind": "slow_rate"},
    )
    assert revised["reset_count"] == 2
    assert revised["anti_zeno_triggered"]
    session.refresh_from_db()
    assert session.metadata["other"] == "keep"


@pytest.mark.django_db
def test_zero_baseline_and_invalid_inputs():
    user = get_user_model().objects.create(username="eta-zero")
    session = ConversationSession.objects.create(user=user)
    assert eta_drift.update(session.pk) is None
    with pytest.raises(ValueError, match="finite nonnegative"):
        eta_drift.update(session.pk, current_eta_min=-1)
    with pytest.raises(ValueError, match="reason_kind"):
        eta_drift.update(
            session.pk, current_eta_min=1, slip_event={"reason_kind": "bad"}
        )
    with pytest.raises(ValueError, match="greater than zero"):
        eta_drift.update(session.pk, current_eta_min=0)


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
    with pytest.raises(ValueError, match="allowed reason codes"):
        eta_drift.update(session.pk, current_eta_min=12, now=now + timedelta(minutes=4))
    eta_drift.update(session.pk, current_eta_min=10, now=now)
    with pytest.raises(ValueError, match="allowed reason codes"):
        eta_drift.update(session.pk, current_eta_min=1, now=now)
    assert eta_drift.update(session.pk, now=now)["reset_count"] == 1


@pytest.mark.django_db
def test_stale_metadata_writer_preserves_drift():
    user = get_user_model().objects.create(username="eta-stale")
    session = ConversationSession.objects.create(user=user, metadata={"effort": "low"})
    stale = ConversationSession.objects.get(pk=session.pk)
    eta_drift.update(session.pk, current_eta_min=10)
    stale.metadata["effort"] = "high"
    eta_drift.save_other_metadata(stale)
    session.refresh_from_db()
    assert session.metadata["effort"] == "high"
    assert session.metadata["eta_drift"]["initial_eta_min"] == 10


@pytest.mark.django_db(transaction=True)
def test_concurrent_metadata_save_cannot_erase_ledger():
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
                ConversationSession.objects.select_for_update().get(pk=session.pk)
                eta_drift.update(session.pk, current_eta_min=10)
                locked.set()
                assert release.wait(5)
        finally:
            close_old_connections()

    def write_stale():
        close_old_connections()
        try:
            assert locked.wait(5)
            stale.metadata["other"] = "new"
            eta_drift.save_other_metadata(stale)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(write_ledger)
        assert locked.wait(5)
        other = pool.submit(write_stale)
        release.set()
        writer.result(timeout=10)
        other.result(timeout=10)
    session.refresh_from_db()
    assert session.metadata["other"] == "new"
    assert session.metadata["eta_drift"]["initial_eta_min"] == 10
