"""Offline tests for CostOperation nullable owner, SYSTEM_ACTOR, and new cost adapters."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied

from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.costs.adapters import record_standalone_cost
from django_ergo.costs.adapters import record_structured_call
from django_ergo.costs.ledger import effective_observations
from django_ergo.costs.ledger import latest_observations
from django_ergo.costs.ledger import record_observation
from django_ergo.costs.ledger import summarize_costs
from django_ergo.costs.models import CostObservation
from django_ergo.costs.models import CostOperation
from django_ergo.costs.types import SYSTEM_ACTOR
from django_ergo.costs.types import CostConflictError
from django_ergo.costs.types import CostKind
from django_ergo.costs.types import ObservationSpec
from django_ergo.costs.types import OperationSpec

User = get_user_model()
D = Decimal
T0 = datetime(2026, 12, 1, 12, 0)  # noqa: DTZ001


@pytest.fixture
def accounts(db):
    alice = User.objects.create_user(username="cost-alice", password="pw")
    bob = User.objects.create_user(username="cost-bob", password="pw")
    admin = User.objects.create_superuser(username="cost-admin", password="pw")
    return alice, bob, admin


def test_system_actor_and_nullable_owner_isolation(accounts):
    alice, bob, admin = accounts
    assert bool(SYSTEM_ACTOR) is False

    sys_op = OperationSpec(
        provider="google",
        account_ref="shared-gemini",
        operation_key="sys-job-1",
        currency="USD",
        project_ref="proj-alpha",
        job_ref="job-42",
    )
    sys_obs = ObservationSpec(
        source="decision-v1",
        source_event_id="sys-job-1:est",
        kind=CostKind.ESTIMATE,
        revision=1,
        occurred_at=T0,
        amount=D("0.045"),
    )
    obs, created = record_observation(
        actor=SYSTEM_ACTOR, operation=sys_op, observation=sys_obs
    )
    assert created is True
    assert obs.operation.owner is None
    assert obs.operation.project_ref == "proj-alpha"
    assert obs.operation.job_ref == "job-42"

    # Idempotent replay with system=True works identically.
    obs_replay, created_replay = record_observation(
        system=True, operation=sys_op, observation=sys_obs
    )
    assert created_replay is False
    assert obs_replay.pk == obs.pk

    # Regular users CANNOT read system-owned rows and CANNOT write system-owned rows.
    assert CostOperation.objects.for_owner(alice).count() == 0
    assert effective_observations(alice).count() == 0
    assert summarize_costs(alice) == []
    with pytest.raises(PermissionDenied):
        record_observation(
            actor=alice,
            system=True,
            operation=OperationSpec("google", "acct", "bad-sys", "USD"),
            observation=ObservationSpec("s", "e1", CostKind.ESTIMATE, 1, amount=D("1")),
        )

    # SYSTEM_ACTOR CANNOT write user-owned rows.
    with pytest.raises(PermissionDenied):
        record_observation(
            actor=SYSTEM_ACTOR,
            owner=alice,
            operation=OperationSpec("google", "acct", "bad-user", "USD"),
            observation=ObservationSpec("s", "e2", CostKind.ESTIMATE, 1, amount=D("1")),
        )

    # User-owned record stays completely isolated from SYSTEM_ACTOR and other users.
    user_op = OperationSpec("google", "acct-a", "user-job-1", "USD", bot_name="helper")
    user_obs = ObservationSpec("s", "user-1", CostKind.ESTIMATE, 1, amount=D("1.25"))
    record_observation(actor=alice, operation=user_op, observation=user_obs)

    assert CostOperation.objects.for_owner(SYSTEM_ACTOR).count() == 1
    assert CostOperation.objects.for_owner(alice).count() == 1
    assert CostOperation.objects.for_owner(bob).count() == 0
    assert CostOperation.objects.for_owner(admin).count() == 2
    assert latest_observations(SYSTEM_ACTOR).count() == 1
    assert summarize_costs(
        SYSTEM_ACTOR, project_ref="proj-alpha", job_ref="job-42"
    ) == [
        {
            "kind": "estimate",
            "currency": "USD",
            "known_amount": D("0.045"),
            "known_count": 1,
            "unknown_count": 0,
            "operation_count": 1,
        }
    ]

    # User cannot collide with existing system-owned operation identity (and vice versa).
    with pytest.raises(CostConflictError):
        record_observation(
            actor=alice,
            operation=sys_op,
            observation=ObservationSpec(
                "decision-v1", "sys-job-1:other", CostKind.ESTIMATE, 2, amount=D("0.5")
            ),
        )
    with pytest.raises(CostConflictError):
        record_observation(
            actor=SYSTEM_ACTOR,
            operation=user_op,
            observation=ObservationSpec(
                "s", "user-1-conflict", CostKind.ESTIMATE, 2, amount=D("0.5")
            ),
        )

    # Superuser can explicitly record system-owned rows (owner=None).
    admin_sys, admin_created = record_observation(
        actor=admin,
        system=True,
        operation=OperationSpec("claude", "acct-sys", "admin-sys-1", "USD"),
        observation=ObservationSpec(
            "s", "admin-sys-1", CostKind.FINAL, 1, amount=D("0.1")
        ),
    )
    assert admin_created is True
    assert admin_sys.operation.owner is None


def test_record_structured_call_user_owned_and_system_owned(accounts):
    alice, bob, _admin = accounts
    session = ConversationSession.objects.create(
        user=alice, bot_name="planner", engine_type="claude"
    )
    call = StructuredCall.objects.create(
        kind="plan",
        user=alice,
        session=session,
        status=StructuredCallStatus.COMPLETED,
        engine_type="claude",
        model_name="claude-sonnet-5-5",
        turns_used=1,
        input_tokens=100,
        cache_creation_input_tokens=20,
        cache_read_input_tokens=30,
        output_tokens=40,
        reasoning_tokens=10,
        cost_usd=D("0.0123"),
        metadata={"bot": "planner", "project_ref": "proj-1", "job_ref": "job-9"},
    )

    # Cross-owner and system spoofing on user-owned call are refused.
    with pytest.raises(PermissionDenied):
        record_structured_call(call=call, actor=bob)
    with pytest.raises(PermissionDenied):
        record_structured_call(call=call, actor=SYSTEM_ACTOR)
    with pytest.raises(PermissionDenied):
        record_structured_call(call=call, system=True)

    rows = record_structured_call(
        call=call,
        actor=alice,
        account_ref="anthropic-main",
        reserved_usd=D("0.05"),
    )
    assert [r.kind for r, _ in rows] == ["reservation", "estimate"]
    assert all(created for _, created in rows)
    est = rows[1][0]
    assert est.operation.owner_id == alice.pk
    assert est.operation.project_ref == "proj-1"
    assert est.operation.job_ref == "job-9"
    assert est.operation.bot_name == "planner"
    assert est.tokens_uncached_input == 100
    assert est.tokens_cache_write == 20
    assert est.tokens_cache_read == 30
    assert est.tokens_output == 40
    assert est.tokens_reasoning == 10

    # Idempotent replay
    replay = record_structured_call(
        call=call,
        actor=alice,
        account_ref="anthropic-main",
        reserved_usd=D("0.05"),
    )
    assert all(not created for _, created in replay)

    # Foreign session rejected
    bob_session = ConversationSession.objects.create(
        user=bob, bot_name="planner", engine_type="claude"
    )
    mixed_call = StructuredCall.objects.create(
        kind="plan",
        user=alice,
        session=bob_session,
        status=StructuredCallStatus.COMPLETED,
        engine_type="claude",
        cost_usd=D("0.01"),
    )
    with pytest.raises(PermissionDenied):
        record_structured_call(call=mixed_call, actor=alice)

    # Unowned / background StructuredCall requires explicit system=True or SYSTEM_ACTOR.
    bg_call = StructuredCall.objects.create(
        kind="bg_classifier",
        user=None,
        status=StructuredCallStatus.FAILED,
        engine_type="google",
        model_name="gemini-2.5-flash",
        turns_used=1,
        input_tokens=50,
        output_tokens=0,
        cost_usd=None,
    )
    with pytest.raises(PermissionDenied):
        record_structured_call(call=bg_call, actor=alice)

    bg_rows = record_structured_call(
        call=bg_call,
        system=True,
        project_ref="proj-bg",
        job_ref="job-bg-7",
        reserved_usd=D("0.02"),
    )
    assert [r.kind for r, _ in bg_rows] == ["reservation", "unknown"]
    assert bg_rows[1][0].operation.owner is None
    assert bg_rows[1][0].amount is None
    assert (
        summarize_costs(SYSTEM_ACTOR, project_ref="proj-bg", job_ref="job-bg-7")[0][
            "kind"
        ]
        == "reservation"
    )


def test_record_standalone_cost_for_decisions_and_metered_jobs(accounts):
    alice, bob, _admin = accounts

    # System-owned standalone call (e.g. PR 1B DecisionAssistant in Celery worker)
    rows = record_standalone_cost(
        operation_key="decision-run-101",
        provider="google",
        account_ref="gemini-decisions",
        model="google/gemini-2.5-flash",
        system=True,
        bot_name="triage",
        project_ref="proj-decisions",
        job_ref="batch-77",
        occurred_at=T0,
        reserved_usd=D("0.10"),
        cost_usd=D("0.008"),
        input_tokens=400,
        cache_read_tokens=100,
        output_tokens=50,
    )
    assert [r.kind for r, _ in rows] == ["reservation", "estimate"]
    assert rows[0][0].operation.owner is None
    assert rows[1][0].operation.project_ref == "proj-decisions"
    assert rows[1][0].operation.job_ref == "batch-77"
    assert rows[1][0].provenance["model"] == "google/gemini-2.5-flash"
    assert rows[1][0].tokens_uncached_input == 400
    assert rows[1][0].tokens_cache_read == 100
    assert rows[1][0].tokens_output == 50

    # Idempotent replay
    replay = record_standalone_cost(
        operation_key="decision-run-101",
        provider="google",
        account_ref="gemini-decisions",
        model="google/gemini-2.5-flash",
        actor=SYSTEM_ACTOR,
        bot_name="triage",
        project_ref="proj-decisions",
        job_ref="batch-77",
        occurred_at=T0,
        reserved_usd=D("0.10"),
        cost_usd=D("0.008"),
        input_tokens=400,
        cache_read_tokens=100,
        output_tokens=50,
    )
    assert all(not created for _, created in replay)

    # Released reservation before send (no unknown/estimate row)
    rel_rows = record_standalone_cost(
        operation_key="decision-refused-102",
        provider="google",
        account_ref="gemini-decisions",
        system=True,
        project_ref="proj-decisions",
        occurred_at=T0,
        reserved_usd=D("0.05"),
        released=True,
        cost_usd=None,
    )
    assert [r.kind for r, _ in rel_rows] == ["reservation", "release"]

    # User-owned standalone call enforces owner isolation
    user_rows = record_standalone_cost(
        operation_key="user-call-201",
        provider="claude",
        account_ref="claude-prod",
        model="claude-sonnet-5-5",
        actor=alice,
        project_ref="proj-alice",
        job_ref="job-a1",
        occurred_at=T0,
        cost_usd=D("0.25"),
        input_tokens=1000,
        output_tokens=200,
    )
    assert user_rows[0][0].operation.owner_id == alice.pk
    assert summarize_costs(alice, project_ref="proj-alice", job_ref="job-a1")[0][
        "known_amount"
    ] == D("0.25")
    assert summarize_costs(bob, project_ref="proj-alice") == []

    # Cross-owner standalone attempt refused
    with pytest.raises(PermissionDenied):
        record_standalone_cost(
            operation_key="user-call-202",
            provider="claude",
            actor=bob,
            owner=alice,
            cost_usd=D("0.1"),
        )
    assert not CostObservation.objects.filter(
        operation__operation_key="user-call-202"
    ).exists()
