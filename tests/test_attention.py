from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from datetime import timedelta

import pytest
from django.db import IntegrityError
from django.db import connection
from django.db import transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone


def test_opt_in_isolation_and_zero_legacy_or_ergonaut_imports():
    """Verify django_ergo.attention works standalone on SQLite and never imports heavy/host deps."""
    script = """
import importlib.abc
import sys

class BlockForbidden(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        for prefix in (
            'ergonaut', 'telegram', 'orca', 'kubernetes', 'pgvector',
            'psycopg', 'openai', 'yaml', 'django_ergo.models', 'django_ergo.conversation',
        ):
            if fullname == prefix or fullname.startswith(prefix + '.'):
                raise AssertionError('Unexpected dependency imported: ' + fullname)

sys.meta_path.insert(0, BlockForbidden())
from django.conf import settings
settings.configure(
    INSTALLED_APPS=['django_ergo.attention'],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    SECRET_KEY='attention-boundary-test',
    USE_TZ=True,
)
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0)

from django_ergo.attention import (
    AttentionInbox, AttentionItem, EscalationContext, EscalationLadderPolicy,
    EscalationStage, compute_payload_hash, escalate,
)

h = compute_payload_hash({'deploy': 'prod', 'v': 1})
item = AttentionInbox.emit(
    subject_type='job', subject_id='j1', scope='app:main',
    kind='custom_gate', stage='blocking', urgency='high',
    title='Approve deploy', payload_hash=h, idempotency_key='deploy-1',
)
assert AttentionItem.objects.count() == 1
assert AttentionInbox.summary(scopes=['app:main'])['blocking_count'] == 1
resolved = AttentionInbox.resolve(item.id, resolved_by='alice', expected_payload_hash=h)
assert resolved.status == 'resolved'

# Both UUID encodings must close the same subject on SQLite.
import uuid
subject_uuid = uuid.uuid4()
for encoded in (str(subject_uuid), subject_uuid.hex):
    AttentionInbox.emit(subject_type='uuid-subject', subject_id=encoded, kind='question',
                        stage='blocking', title='UUID matching')
assert AttentionInbox.close_for_subject('uuid-subject', subject_uuid.hex) == 2
same1 = AttentionInbox.emit(subject_type='uuid-subject', subject_id=subject_uuid.hex,
                            title='First', idempotency_key='same')
same2 = AttentionInbox.emit(subject_type='uuid-subject', subject_id=str(subject_uuid),
                            title='Second', idempotency_key='same')
assert same1.pk == same2.pk

policy = EscalationLadderPolicy(max_auto_attempts=1)
d1 = escalate(policy, EscalationContext(subject_type='job', subject_id='j2', attempt=0, error='boom'))
assert d1.decision.stage == EscalationStage.AUTO_RETRY
assert d1.item is None
d2 = escalate(policy, EscalationContext(subject_type='job', subject_id='j2', attempt=1, error='boom'))
assert d2.decision.stage == EscalationStage.NEEDS_HUMAN
assert d2.item is not None
"""
    from pathlib import Path

    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    res = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        cwd=tempfile.gettempdir(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr


def test_omitted_from_installed_apps_has_zero_tables_hooks_or_bot_skill():
    """When django_ergo.attention is omitted from INSTALLED_APPS, zero tables or bot skills exist."""
    script = """
from django.conf import settings
settings.configure(
    INSTALLED_APPS=['django.contrib.contenttypes', 'django.contrib.auth'],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    SECRET_KEY='omitted-test',
)
import django
django.setup()
from django.apps import apps
from django.db import connection
from django.core.management import call_command

assert not apps.is_installed('django_ergo.attention')
call_command('migrate', verbosity=0)
assert 'ergo_attention_attentionitem' not in connection.introspection.table_names()

from django_ergo.bots.attention import attention_skills, close_session_attention
assert attention_skills() == []
assert close_session_attention(None) == 0
"""
    from pathlib import Path

    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    res = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        cwd=tempfile.gettempdir(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr


@pytest.mark.django_db
def test_attention_item_crud_idempotency_payload_hash_state_and_expiry():
    from django_ergo.attention import AttentionInbox
    from django_ergo.attention import AttentionItem
    from django_ergo.attention import AttentionPayloadHashError
    from django_ergo.attention import AttentionStateError
    from django_ergo.attention import compute_payload_hash
    from django_ergo.attention import verify_payload_hash

    payload = {"amount": 250, "target": "prod"}
    digest = compute_payload_hash(payload)
    assert verify_payload_hash(digest, {"target": "prod", "amount": 250})
    assert not verify_payload_hash(digest, {"amount": 999})

    # Custom kind is accepted at both DB and service layers.
    first, created1 = AttentionInbox.emit_or_update(
        subject_type="deploy",
        subject_id="d1",
        scope="pds:prod",
        kind="custom_budget_gate",
        stage="blocking",
        urgency="high",
        title="Initial title",
        summary="Initial summary",
        choices=[{"id": "go", "label": "Go", "style": "primary"}],
        payload_hash=digest,
        idempotency_key="gate-1",
    )
    assert created1 is True
    first.full_clean()

    # Retry with same idempotency_key updates the existing open item rather than duplicating.
    updated, created2 = AttentionInbox.emit_or_update(
        subject_type="deploy",
        subject_id="d1",
        scope="pds:prod",
        kind="custom_budget_gate",
        stage="blocking",
        urgency="critical",
        title="Updated title",
        summary="Updated summary",
        payload_hash=digest,
        idempotency_key="gate-1",
    )
    assert created2 is False
    assert updated.id == first.id
    assert updated.title == "Updated title"
    assert updated.urgency == "critical"
    assert AttentionItem.objects.count() == 1

    # Conditional unique constraint blocks raw duplicate open rows with non-empty idempotency_key.
    with pytest.raises(IntegrityError), transaction.atomic():
        AttentionItem.objects.create(
            subject_type="deploy",
            subject_id="d1",
            title="Duplicate",
            idempotency_key="gate-1",
        )

    # Empty idempotency_key allows multiple open items for the same subject.
    AttentionInbox.emit(subject_type="deploy", subject_id="d1", title="Extra 1")
    AttentionInbox.emit(subject_type="deploy", subject_id="d1", title="Extra 2")
    assert AttentionItem.objects.filter(subject_id="d1", status="open").count() == 3

    # Payload hash mismatch fails closed.
    with pytest.raises(AttentionPayloadHashError):
        AttentionInbox.resolve(
            first.id, resolved_by="lee", expected_payload_hash="bad" * 16
        )

    # Valid resolution transitions to resolved.
    resolved = AttentionInbox.resolve(
        first.id,
        resolved_by="lee",
        resolution_payload={"choice_id": "go"},
        expected_payload_hash=digest,
    )
    assert resolved.status == "resolved"
    assert resolved.resolved_by == "lee"
    assert resolved.resolved_at is not None

    # Terminal -> terminal or terminal -> open transitions raise AttentionStateError.
    with pytest.raises(AttentionStateError):
        AttentionInbox.dismiss(first.id, resolved_by="lee")
    resolved.status = "open"
    with pytest.raises(AttentionStateError):
        resolved.save()

    # Closed item does not block future open items with the same idempotency_key.
    reopened, created3 = AttentionInbox.emit_or_update(
        subject_type="deploy",
        subject_id="d1",
        title="Next cycle",
        idempotency_key="gate-1",
    )
    assert created3 is True
    assert reopened.id != first.id

    # Expiration excludes from summary, blocks resolution, and expire_stale sweeps it.
    past = timezone.now() - timedelta(minutes=5)
    expiring = AttentionInbox.emit(
        subject_type="deploy",
        subject_id="d2",
        title="Expiring",
        expires_at=past,
        idempotency_key="exp-1",
    )
    summary = AttentionInbox.summary(subject_type="deploy")
    assert expiring.id not in [item.id for item in summary["items"]]
    with pytest.raises(AttentionStateError):
        AttentionInbox.resolve(expiring.id, resolved_by="lee")
    assert AttentionInbox.expire_stale() == 1
    expiring.refresh_from_db()
    assert expiring.status == "expired"


@pytest.mark.django_db
def test_escalation_ladder_stages_mutator_scars_and_registry():
    from django_ergo.attention import AttentionItem
    from django_ergo.attention import DictScarTracker
    from django_ergo.attention import EscalationContext
    from django_ergo.attention import EscalationLadderPolicy
    from django_ergo.attention import EscalationStage
    from django_ergo.attention import clear_policies
    from django_ergo.attention import escalate
    from django_ergo.attention import get_policy
    from django_ergo.attention import list_policies
    from django_ergo.attention import register_policy
    from django_ergo.attention import unregister_policy

    clear_policies()
    scars: dict[str, int] = {}
    tracker = DictScarTracker(scars)

    def mutate_vars(_failure, attempt, control_vars):
        return {
            **control_vars,
            "temperature": round(
                control_vars.get("temperature", 0.8) - 0.2 * attempt, 2
            ),
        }

    policy = EscalationLadderPolicy(
        max_auto_attempts=2,
        scar_threshold=3,
        exhausted_stage=EscalationStage.BUBBLE_UP,
        scar_promoted_stage=EscalationStage.NEEDS_HUMAN,
        control_mutator=mutate_vars,
        scar_tracker=tracker,
        accept_predicate=lambda ctx: ctx.metadata.get("score", 0) >= 0.95,
    )
    register_policy("shot-qc", policy)
    assert get_policy("shot-qc") is policy
    assert "shot-qc" in list_policies()

    # Stage 0: auto_accept
    r0 = escalate(
        "shot-qc",
        EscalationContext(
            subject_type="shot",
            subject_id="s1",
            scope="ep:1",
            metadata={"score": 0.99},
        ),
    )
    assert r0.decision.stage == EscalationStage.AUTO_ACCEPT
    assert r0.item is None

    # Stage 1: auto_retry with control variable mutation
    r1 = escalate(
        "shot-qc",
        EscalationContext(
            subject_type="shot",
            subject_id="s2",
            scope="ep:1",
            attempt=0,
            error="blurry_frame",
            control_vars={"temperature": 0.8},
        ),
    )
    assert r1.decision.stage == EscalationStage.AUTO_RETRY
    assert r1.decision.next_attempt == 1
    assert r1.decision.control_vars["temperature"] == 0.6
    assert r1.item is None

    # Exhausted max_auto_attempts -> Stage 2 bubble_up (advisory AttentionItem)
    r2 = escalate(
        "shot-qc",
        EscalationContext(
            subject_type="shot",
            subject_id="s2",
            scope="ep:1",
            attempt=2,
            error="different_error",
            idempotency_key="shot-s2",
        ),
    )
    assert r2.decision.stage == EscalationStage.BUBBLE_UP
    assert r2.item is not None
    assert r2.item.stage == "advisory"

    # Repeat identical signature reaches scar_threshold=3 -> Stage 3 needs_human (blocking)
    escalate(
        "shot-qc",
        EscalationContext(
            subject_type="shot", subject_id="s3", scope="ep:1", error="cuda_oom"
        ),
    )
    escalate(
        "shot-qc",
        EscalationContext(
            subject_type="shot", subject_id="s3", scope="ep:1", error="cuda_oom"
        ),
    )
    r3 = escalate(
        "shot-qc",
        EscalationContext(
            subject_type="shot",
            subject_id="s3",
            scope="ep:1",
            attempt=0,
            error="cuda_oom",
            idempotency_key="shot-s3",
        ),
    )
    assert r3.decision.stage == EscalationStage.NEEDS_HUMAN
    assert r3.decision.scar_count == 3
    assert r3.decision.promoted_from == EscalationStage.AUTO_RETRY
    assert r3.item is not None
    assert r3.item.stage == "blocking"
    assert AttentionItem.objects.count() == 2

    assert unregister_policy("shot-qc") is True
    clear_policies()


@pytest.mark.django_db(transaction=True)
def test_sinks_dispatch_on_commit_filtering_and_exception_isolation():
    from django_ergo.attention import AttentionInbox
    from django_ergo.attention import SinkFilter
    from django_ergo.attention import clear_sinks
    from django_ergo.attention import list_sinks
    from django_ergo.attention import register_sink
    from django_ergo.attention import unregister_sink

    clear_sinks()
    seen_all: list[tuple[str, str]] = []
    seen_high: list[tuple[str, str]] = []

    class BrokenSink:
        def notify(self, event, item):
            msg = "sink exploded"
            raise RuntimeError(msg)

    class RecordingSink:
        def __init__(self, target):
            self.target = target

        def notify(self, event, item):
            self.target.append((event, str(item.id)))

    register_sink("broken", BrokenSink())
    register_sink(
        "all",
        RecordingSink(seen_all),
        sink_filter=SinkFilter(scopes=["bot:*"], stages={"blocking"}),
    )
    register_sink(
        "high-only",
        RecordingSink(seen_high),
        sink_filter=SinkFilter(min_urgency="high", events={"opened", "resolved"}),
    )
    assert len(list_sinks()) == 3

    # Rollback suppresses on_commit sink delivery.
    def _emit_and_abort():
        with transaction.atomic():
            AttentionInbox.emit(
                subject_type="s",
                subject_id="rollback",
                scope="bot:alpha",
                urgency="critical",
                title="Rolled back",
            )
            msg = "abort"
            raise ValueError(msg)

    with pytest.raises(ValueError, match="abort"):
        _emit_and_abort()
    assert seen_all == []
    assert seen_high == []

    # Commit triggers matching sinks despite BrokenSink raising.
    with transaction.atomic():
        low_item = AttentionInbox.emit(
            subject_type="s",
            subject_id="1",
            scope="bot:alpha",
            urgency="low",
            stage="blocking",
            title="Low item",
        )
        # Inside atomic block before commit: not delivered yet.
        assert seen_all == []
    assert len(seen_all) == 1
    assert seen_high == []

    high_item = AttentionInbox.emit(
        subject_type="s",
        subject_id="2",
        scope="other:beta",
        urgency="critical",
        stage="advisory",
        title="High advisory",
    )
    assert seen_high == [("opened", str(high_item.id))]
    AttentionInbox.resolve(low_item.id, resolved_by="u")
    assert ("resolved", str(low_item.id)) in seen_all

    assert unregister_sink("broken") is True
    clear_sinks()


@pytest.mark.django_db
def test_summary_query_count_adapters_auto_close_signal_and_validators():
    from django.contrib.auth import get_user_model

    from django_ergo.attention import AttentionInbox
    from django_ergo.attention import AttentionValidationError
    from django_ergo.attention import bind_auto_close_signal
    from django_ergo.attention import clear_resolution_validators
    from django_ergo.attention import clear_subject_adapters
    from django_ergo.attention import register_resolution_validator
    from django_ergo.attention import register_subject_adapter
    from django_ergo.attention import unbind_auto_close_signal

    clear_subject_adapters()
    clear_resolution_validators()
    user_model = get_user_model()
    user = user_model.objects.create_user(
        "adapter_user", "a@example.com", "pw", is_active=True
    )

    class UserAdapter:
        subject_type = "auth_user"

        def subject_id(self, subject):
            return str(subject.pk)

        def derive_scope(self, subject):
            return f"user:{subject.username}"

        def display_metadata(self, subject):
            return {"email": subject.email}

    register_subject_adapter("auth_user", UserAdapter())

    for idx in range(25):
        AttentionInbox.emit(
            subject=user,
            subject_type="auth_user",
            stage="blocking" if idx % 2 == 0 else "advisory",
            title=f"Item {idx}",
        )

    # Summary executes bounded queries (2 SQL queries: 1 GROUP BY + 1 items slice), never N+1.
    with CaptureQueriesContext(connection) as ctx:
        summary = AttentionInbox.summary(scopes=["user:adapter_user"], limit=10)
    assert len(ctx.captured_queries) <= 2
    assert summary["blocking_count"] == 13
    assert summary["advisory_count"] == 12
    assert summary["by_scope"]["user:adapter_user"] == {"blocking": 13, "advisory": 12}
    assert len(summary["items"]) == 10
    assert summary["items"][0].context["email"] == "a@example.com"

    # Custom resolution validator rejects disallowed principal.
    def require_staff(_item, *, principal=None, **_kw):
        if not getattr(principal, "is_staff", False):
            msg = "Staff required"
            raise AttentionValidationError(msg)

    register_resolution_validator("staff-only", require_staff, subject_type="auth_user")
    target = summary["items"][0]
    with pytest.raises(AttentionValidationError, match="Staff required"):
        AttentionInbox.resolve(target.id, resolved_by="adapter_user", principal=user)

    # Auto-close signal closes remaining open items when user becomes inactive.
    uid = bind_auto_close_signal(
        user_model,
        subject_type="auth_user",
        should_close=lambda u, **_: not u.is_active,
        reason="user_deactivated",
    )
    try:
        user.is_active = False
        user.save()
        after = AttentionInbox.summary(scopes=["user:adapter_user"])
        assert after["blocking_count"] == 0
        assert after["advisory_count"] == 0
    finally:
        unbind_auto_close_signal(user_model, dispatch_uid=uid)
        clear_subject_adapters()
        clear_resolution_validators()


@pytest.mark.django_db
def test_ergo_ask_human_bot_tool_and_session_archive_auto_close(tmp_path):
    from django.contrib.auth import get_user_model

    from django_ergo.attention import AttentionInbox
    from django_ergo.bots import archival
    from django_ergo.bots.runtime import Bot
    from django_ergo.conversation.models import ConversationSession

    bot_dir = tmp_path / "helper"
    bot_dir.mkdir()
    (bot_dir / "agents.md").write_text("Helper bot")
    (bot_dir / "bot.yaml").write_text(
        "name: helper\ndescription: Helper\nengine: {type: claude, config: {model: claude-test}}\n"
    )
    bot = Bot.load(bot_dir)
    skill = next(d for d in bot.skill_defs if d.name == "attention")
    assert skill.always is True

    user_model = get_user_model()
    user = user_model.objects.create_user("botuser", "b@example.com", "pw")
    session = ConversationSession.objects.create(
        user=user, bot_name="helper", metadata={"bot_role": "thread"}
    )
    import json

    kit = bot.skillset(session).toolkits_of("attention")[0]
    out = json.loads(
        kit.execute_tool(
            "ergo_ask_human",
            {
                "title": "Pick deployment window",
                "summary": "Can we deploy at 18:00 UTC?",
                "kind": "decision",
                "stage": "blocking",
                "urgency": "high",
                "choices": [{"id": "now", "label": "Deploy now"}, "later"],
                "idempotency_key": "deploy-win",
            },
        )
    )
    assert out["subject_type"] == "conversation_session"
    assert out["subject_id"] == str(session.pk)
    assert out["scope"] == "bot:helper"
    assert out["choices"][1] == {"id": "later", "label": "later"}
    assert AttentionInbox.summary(scopes=["bot:helper"])["blocking_count"] == 1

    # Archiving/resolving the session automatically closes its open AttentionItems.
    archival.archive(session, reason="done", resolved_by="helper · Main")
    assert AttentionInbox.summary(scopes=["bot:helper"])["blocking_count"] == 0


@pytest.mark.django_db(transaction=True)
def test_raising_sink_filter_does_not_skip_other_sinks():
    from django_ergo.attention import AttentionInbox
    from django_ergo.attention import clear_sinks
    from django_ergo.attention import register_sink

    seen = []

    class BrokenFilter:
        def matches(self, event, item):
            msg = "bad filter"
            raise ValueError(msg)

    class Sink:
        def notify(self, event, item):
            seen.append(event)

    clear_sinks()
    try:
        register_sink("bad-filter", Sink(), sink_filter=BrokenFilter())
        register_sink("good", Sink())
        AttentionInbox.emit(subject_type="test", subject_id="1", title="Test")
        assert seen == ["opened"]
    finally:
        clear_sinks()


@pytest.mark.django_db(transaction=True)
def test_scar_tracker_and_sink_registry_are_thread_safe():
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from django_ergo.attention.escalation import DictScarTracker
    from django_ergo.attention.sinks import dispatch_sinks
    from django_ergo.attention.sinks import list_sinks
    from django_ergo.attention.sinks import register_sink
    from django_ergo.attention.sinks import unregister_sink

    tracker = DictScarTracker()
    sink = SimpleNamespace(notify=lambda event, item: None)
    item = SimpleNamespace(id="thread-test")

    def exercise(worker):
        from django.db import connections

        name = f"thread-test-{worker}"
        for _ in range(100):
            tracker.record("failure", scope="thread-test")
            register_sink(name, sink)
            snapshot = list_sinks()
            assert name in snapshot
            dispatch_sinks("emitted", item)
            unregister_sink(name)
        connections.close_all()

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(exercise, range(8)))
    assert tracker.count("failure", scope="thread-test") == 800
    assert not any(name.startswith("thread-test-") for name in list_sinks())


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["resolve", "dismiss"])
@pytest.mark.parametrize("state", ["open", "resolved", "dismissed", "expired"])
@pytest.mark.parametrize("supplied_hash", [None, "", "wrong", "correct"])
def test_authorization_precedes_state_expiry_and_hash(action, state, supplied_hash):
    from django_ergo.attention import AttentionInbox
    from django_ergo.attention import register_resolution_authorizer
    from django_ergo.attention import unregister_resolution_authorizer

    item = AttentionInbox.emit(
        subject_type="private", subject_id="1", title="Gate", payload_hash="correct"
    )
    if state == "expired":
        item.expires_at = timezone.now() - timedelta(seconds=1)
    else:
        item.status = state
    item.save()
    seen = []

    def authorize(locked_item, *, resolved_by, principal):
        assert connection.in_atomic_block
        seen.append((locked_item.pk, resolved_by, principal))
        raise PermissionError("private item")  # noqa: EM101, TRY003

    register_resolution_authorizer("test-private", authorize)
    try:
        kwargs = (
            {"expected_payload_hash": supplied_hash, "require_payload_hash": True}
            if action == "resolve"
            else {}
        )
        with pytest.raises(PermissionError, match="private item"):
            getattr(AttentionInbox, action)(
                item.pk, resolved_by="intruder", principal="intruder", **kwargs
            )
        assert seen == [(item.pk, "intruder", "intruder")]
        item.refresh_from_db()
        assert item.status == ("open" if state == "expired" else state)
    finally:
        assert unregister_resolution_authorizer("test-private")


@pytest.mark.django_db
@pytest.mark.parametrize("require_hash", [False, True])
@pytest.mark.parametrize("stored_hash", ["", "correct"])
@pytest.mark.parametrize("supplied_hash", [None, "", "wrong", "correct"])
def test_locked_resolution_hash_validation(require_hash, stored_hash, supplied_hash):
    from django_ergo.attention import AttentionInbox
    from django_ergo.attention import AttentionPayloadHashError

    item = AttentionInbox.emit(
        subject_type="job", subject_id="1", title="Gate", payload_hash=stored_hash
    )
    fails = (
        (not stored_hash or supplied_hash != stored_hash)
        if supplied_hash is not None
        else (require_hash and bool(stored_hash))
    )
    kwargs = {
        "expected_payload_hash": supplied_hash,
        "require_payload_hash": require_hash,
    }
    if fails:
        with pytest.raises(AttentionPayloadHashError):
            AttentionInbox.resolve(item.pk, **kwargs)
        item.refresh_from_db()
        assert item.status == "open"
    else:
        assert AttentionInbox.resolve(item.pk, **kwargs).status == "resolved"
