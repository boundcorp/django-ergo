"""Chats left busy by a turn that died (see tasks.recover_dead_turns)."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from django.utils import timezone
from django_ergo.conversation.models import ConversationSession, StructuredCall, ThreadMessage

from ergonaut.apps.bots import tasks
from ergonaut.apps.bots.tests.test_api import cook  # noqa: F401


class Exists:
    def __init__(self, held):
        self.held = held

    def exists(self, key):
        return key in self.held

    def publish(self, *args):
        pass

    def llen(self, key):
        return 0


def call(session, minutes_ago):
    row = StructuredCall.objects.create(kind="chat_reply", session=session, user_id=session.user_id, request="hi")
    when = timezone.now() - timezone.timedelta(minutes=minutes_ago)
    StructuredCall.objects.filter(id=row.id).update(updated_at=when)
    return row


@pytest.mark.django_db
def test_a_dead_turn_is_failed_and_a_live_one_kept(cook, monkeypatch):  # noqa: F811
    dead = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    live = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    fresh = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    monkeypatch.setattr(tasks, "redis_client", lambda: Exists({f"ergonaut:turn:{live.id}"}))
    dead_call, live_call, fresh_call = call(dead, 30), call(live, 30), call(fresh, 1)

    assert tasks.recover_dead_turns() == 1

    dead_call.refresh_from_db()
    assert dead_call.status == "failed"
    assert "stopped without finishing" in dead_call.error
    for row in (live_call, fresh_call):
        row.refresh_from_db()
        assert row.status == "in_progress"


@pytest.mark.django_db
def test_without_redis_nothing_is_touched(cook, monkeypatch):  # noqa: F811
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    row = call(session, 60)

    assert tasks.recover_dead_turns() == 0
    row.refresh_from_db()
    assert row.status == "in_progress"


@pytest.mark.django_db
@pytest.mark.parametrize("phase", ["approval_claimed", "result_persisted", "delegate_started"])
def test_dead_delegate_approval_recovery_is_scheduled_only_before_continuation(cook, monkeypatch, phase):  # noqa: F811
    session = ConversationSession.objects.create(user=cook, bot_name="ficsit")
    row = call(session, 30)
    StructuredCall.objects.filter(pk=row.pk).update(
        engine_type="antigravity", metadata={"delegate_approval_recovery": {"phase": phase}}
    )
    queued = []
    monkeypatch.setattr(tasks, "redis_client", lambda: Exists(set()))
    monkeypatch.setattr(tasks.recover_delegate_approval, "delay", lambda *args: queued.append(args))
    assert tasks.recover_dead_turns() == 1
    row.refresh_from_db()
    if phase == "delegate_started":
        assert row.status == "failed"
        assert "reconcile" in row.error
        assert not queued
    else:
        assert row.status == "in_progress"
        assert queued == [(str(session.pk), str(row.pk))]


@pytest.mark.django_db(transaction=True)
def test_delegate_recovery_rechecks_admin_authority(cook, recovery, monkeypatch):  # noqa: F811
    session = ConversationSession.objects.create(user=cook, bot_name="ficsit")
    row = call(session, 30)
    StructuredCall.objects.filter(pk=row.pk).update(
        engine_type="antigravity",
        metadata={"delegate_approval_recovery": {"phase": "approval_claimed", "decisions": {"tool": True}}},
    )
    bot = SimpleNamespace(
        plugin=lambda _name: True, recover_delegate_approval=lambda *_args, **_kwargs: pytest.fail("must not execute")
    )
    monkeypatch.setattr(tasks, "loaded_bot", lambda _session: bot)
    monkeypatch.setattr(tasks, "queue_waiting", lambda _session_id: None)
    tasks.recover_delegate_approval.run(str(session.pk), str(row.pk))
    row.refresh_from_db()
    assert row.status == "failed"
    assert "authority changed" in row.error


@pytest.mark.django_db
def test_stop_fails_a_dead_turn_at_once(cook, monkeypatch):  # noqa: F811
    """A worker killed mid-turn (OOM) leaves no lock; pressing stop shouldn't wait for beat."""
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    other = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    monkeypatch.setattr(tasks, "redis_client", lambda: Exists(set()))
    dead, just_started, elsewhere = call(session, 3), call(session, 0), call(other, 3)

    assert tasks.recover_stopped_session(session.id) == 1

    dead.refresh_from_db()
    assert dead.status == "failed"
    for row in (just_started, elsewhere):  # too new to judge, or another chat
        row.refresh_from_db()
        assert row.status == "in_progress"


@pytest.mark.django_db
def test_stop_keeps_a_turn_that_holds_its_lock(cook, monkeypatch):  # noqa: F811
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    monkeypatch.setattr(tasks, "redis_client", lambda: Exists({f"ergonaut:turn:{session.id}"}))
    row = call(session, 30)

    assert tasks.recover_stopped_session(session.id) == 0
    row.refresh_from_db()
    assert row.status == "in_progress"


@pytest.fixture
def recovery(monkeypatch, settings):
    held = set()
    queued = []
    monkeypatch.setattr(tasks, "redis_client", lambda: Exists(held))

    @contextmanager
    def lock(session_id, *, wait):
        assert not wait
        yield f"ergonaut:turn:{session_id}" not in held

    monkeypatch.setattr(tasks, "session_lock", lock)
    settings.DJANGO_ERGO = {**settings.DJANGO_ERGO, "THREAD_MESSAGE_RUNNER": queued.append}
    return held, queued


def delivery(user, *, status="delivered"):
    sender = ConversationSession.objects.create(user=user, bot_name="kitchen")
    recipient = ConversationSession.objects.create(
        user=user, bot_name="kitchen", parent=sender, metadata={"bot_role": "thread"}
    )
    message = ThreadMessage.objects.create(
        sender_session=sender, recipient_session=recipient, text="Do the work", status=status
    )
    attempt = call(recipient, 30)
    attempt.metadata = {"thread_message": str(message.pk)}
    attempt.save(update_fields=["metadata"])
    return message, attempt


@pytest.mark.django_db(transaction=True)
def test_dead_delivery_is_failed_and_reports_upward_once(cook, recovery):  # noqa: F811
    message, attempt = delivery(cook)
    assert tasks.recover_dead_turns() == 1
    message.refresh_from_db()
    assert message.status == "failed"
    assert message.error == tasks.DEAD_TURN_ERROR
    reply = ThreadMessage.objects.get(in_reply_to=message)
    assert reply.recipient_session_id == message.sender_session_id
    assert "Could not deliver" in reply.text
    assert recovery[1] == [str(reply.pk)]
    assert tasks.recover_dead_deliveries() == 0
    assert ThreadMessage.objects.filter(in_reply_to=message).count() == 1


@pytest.mark.django_db(transaction=True)
def test_old_orphan_blocks_self_resolve_until_recovered(cook, recovery):  # noqa: F811
    """Nov 28: a reply turn was blocked by a Nov 15 delivery whose turn died."""
    from django_ergo.bots import orchestrator
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.tool_dispatch import ToolError

    message, attempt = delivery(cook)
    StructuredCall.objects.filter(pk=attempt.pk).update(status="failed", error=tasks.DEAD_TURN_ERROR)
    incoming = ThreadMessage.objects.create(
        recipient_session=message.recipient_session,
        sender_session=message.sender_session,
        in_reply_to=message,
        text="Handoff complete",
        status="delivered",
    )
    current = call(message.recipient_session, 0)
    current.metadata = {"thread_message": str(incoming.pk)}
    current.save(update_fields=["metadata"])
    ctx = ToolContext(bot=SimpleNamespace(name="kitchen"), session=message.recipient_session, user=cook)
    with pytest.raises(ToolError, match="still working on a request"):
        orchestrator.resolve(ctx)
    # Recovery must wait while this turn holds its lock, then clean the historical
    # orphan on the next sweep. The current reply is never settled by recovery.
    recovery[0].add(f"ergonaut:turn:{message.recipient_session_id}")
    assert tasks.recover_dead_deliveries() == 0
    recovery[0].clear()
    assert tasks.recover_dead_deliveries() == 1
    assert orchestrator.resolve(ctx, summary="handoff complete")["status"] == "resolved"
    incoming.refresh_from_db()
    assert incoming.status == "delivered"


@pytest.mark.django_db
@pytest.mark.parametrize("latest_status", ["in_progress", "awaiting_approval", "completed", "stopped", "turn_limited"])
def test_recovery_preserves_newer_attempts(cook, recovery, latest_status):  # noqa: F811
    message, attempt = delivery(cook, status="waiting")
    StructuredCall.objects.filter(pk=attempt.pk).update(status="failed", error=tasks.DEAD_TURN_ERROR)
    StructuredCall.objects.create(
        session=message.recipient_session,
        user=cook,
        kind="chat_reply",
        request="retry",
        metadata=attempt.metadata,
        status=latest_status,
    )
    assert tasks.recover_dead_deliveries() == 0
    message.refresh_from_db()
    assert message.status == "waiting"


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["queued", "answered", "failed"])
def test_recovery_preserves_other_message_states(cook, recovery, status):  # noqa: F811
    message, attempt = delivery(cook, status=status)
    StructuredCall.objects.filter(pk=attempt.pk).update(status="failed", error=tasks.DEAD_TURN_ERROR)
    assert tasks.recover_dead_deliveries() == 0
    message.refresh_from_db()
    assert message.status == status


@pytest.mark.django_db
def test_recovery_rechecks_after_lock_acquisition(cook, recovery, monkeypatch):  # noqa: F811
    message, attempt = delivery(cook)
    StructuredCall.objects.filter(pk=attempt.pk).update(status="failed", error=tasks.DEAD_TURN_ERROR)

    @contextmanager
    def lock(*args, **kwargs):
        # A retry finished between selecting the orphan and acquiring its lock.
        ThreadMessage.objects.filter(pk=message.pk).update(status="answered")
        yield True

    monkeypatch.setattr(tasks, "session_lock", lock)
    assert tasks.recover_dead_deliveries() == 0
    message.refresh_from_db()
    assert message.status == "answered"


@pytest.mark.django_db
def test_recovery_requires_a_matching_dead_attempt(cook, recovery, monkeypatch):  # noqa: F811
    message, attempt = delivery(cook)
    # An ordinary failure must not be mistaken for an abandoned worker.
    StructuredCall.objects.filter(pk=attempt.pk).update(status="failed", error="model failed")
    assert tasks.recover_dead_deliveries() == 0
    # Nor can a dead call belonging to a different session fail this delivery.
    StructuredCall.objects.filter(pk=attempt.pk).update(session=message.sender_session, error=tasks.DEAD_TURN_ERROR)
    assert tasks.recover_dead_deliveries() == 0
    # Without a shared lock service even a matching orphan is left alone.
    StructuredCall.objects.filter(pk=attempt.pk).update(session=message.recipient_session)
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    assert tasks.recover_dead_deliveries() == 0
    message.refresh_from_db()
    assert message.status == "delivered"


@pytest.mark.django_db(transaction=True)
def test_stop_recovers_only_its_own_orphaned_delivery(cook, recovery):  # noqa: F811
    message, attempt = delivery(cook)
    other, other_attempt = delivery(cook)
    StructuredCall.objects.filter(pk__in=[attempt.pk, other_attempt.pk]).update(
        status="failed", error=tasks.DEAD_TURN_ERROR
    )
    assert tasks.recover_stopped_session(message.recipient_session_id) == 0
    message.refresh_from_db()
    other.refresh_from_db()
    assert message.status == "failed"
    assert other.status == "delivered"


@pytest.mark.django_db(transaction=True)
def test_recover_delegate_approval_task_runs_envelope_refusal_before_admin_gate(cook, recovery, monkeypatch):  # noqa: F811
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.conversation.models import ThreadMessageStatus

    from ergonaut.api import bots as api_bots

    cook.is_superuser = False
    cook.save(update_fields=["is_superuser"])
    message, row = delivery(cook, status=ThreadMessageStatus.WAITING)
    row.engine_type = "antigravity"
    row.status = "in_progress"
    row.metadata = {
        **(row.metadata or {}),
        "thread_message": str(message.pk),
        "telegram_actor": {"verified": True, "bot_name": "storytime", "role": "writer"},
        "delegate_approval_recovery": {
            "phase": "approval_claimed",
            "decisions": {"tu_1": True},
        },
    }
    row.save(update_fields=["engine_type", "status", "metadata"])

    admin_gate_called = []

    def fail_admin(_bot, _user):
        admin_gate_called.append(True)
        raise PermissionError("admin required")

    bot = SimpleNamespace(
        plugin=lambda _name: None,
        registry=None,
        recover_delegate_approval=lambda *_a, **_kw: pytest.fail("must not execute"),
    )
    monkeypatch.setattr(tasks, "loaded_bot", lambda _session: bot)
    monkeypatch.setattr(tasks, "queue_waiting", lambda _session_id: None)
    monkeypatch.setattr(api_bots, "require_admin_for_risky_tools", fail_admin)
    tasks.recover_delegate_approval.run(str(message.recipient_session_id), str(row.pk))

    row.refresh_from_db()
    message.refresh_from_db()
    assert row.status == "failed"
    assert row.error_category == POLICY_REFUSED_CATEGORY
    assert message.status == ThreadMessageStatus.FAILED
    # Envelope refusal ran before admin gate.
    assert admin_gate_called == []


@pytest.mark.django_db(transaction=True)
def test_recover_delegate_approval_task_admin_gate_uses_shared_durable_refusal(cook, recovery, monkeypatch):  # noqa: F811
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.conversation.models import ThreadMessageStatus

    from ergonaut.api import bots as api_bots

    cook.is_superuser = False
    cook.save(update_fields=["is_superuser"])
    message, row = delivery(cook, status=ThreadMessageStatus.WAITING)
    row.engine_type = "antigravity"
    row.status = "in_progress"
    row.metadata = {
        **(row.metadata or {}),
        "thread_message": str(message.pk),
        "delegate_approval_recovery": {
            "phase": "approval_claimed",
            "decisions": {"tu_1": True},
        },
    }
    row.save(update_fields=["engine_type", "status", "metadata"])

    def fail_admin(_bot, _user):
        raise PermissionError("admin required")

    bot = SimpleNamespace(
        plugin=lambda _name: True,
        registry=None,
        recover_delegate_approval=lambda *_a, **_kw: pytest.fail("must not execute"),
    )
    monkeypatch.setattr(tasks, "loaded_bot", lambda _session: bot)
    monkeypatch.setattr(tasks, "queue_waiting", lambda _session_id: None)
    monkeypatch.setattr(api_bots, "require_admin_for_risky_tools", fail_admin)
    tasks.recover_delegate_approval.run(str(message.recipient_session_id), str(row.pk))

    row.refresh_from_db()
    message.refresh_from_db()
    assert row.status == "failed"
    assert row.error_category == POLICY_REFUSED_CATEGORY
    assert "Approval authority changed" in row.error
    assert message.status == ThreadMessageStatus.FAILED


@pytest.mark.django_db(transaction=True)
def test_delegate_recovery_and_dead_turn_sweep_respect_admission_drain(cook, recovery, settings, monkeypatch):  # noqa: F811
    from datetime import timedelta

    from celery.exceptions import Retry
    from django_ergo.bots import admission_drain
    from django_ergo.conversation.models import AdmissionDrain

    AdmissionDrain.objects.get_or_create(pk=1)
    settings.DJANGO_ERGO = {**getattr(settings, "DJANGO_ERGO", {}), "ADMISSION_DRAIN_ENABLED": True}
    token = admission_drain.acquire(timedelta(seconds=30), timedelta(seconds=60))
    assert token is not None
    try:
        session = ConversationSession.objects.create(user=cook, bot_name="ficsit")
        row = call(session, 30)
        StructuredCall.objects.filter(pk=row.pk).update(
            engine_type="antigravity",
            metadata={"delegate_approval_recovery": {"phase": "approval_claimed", "decisions": {"tool": True}}},
        )
        queued = []
        monkeypatch.setattr(tasks.recover_delegate_approval, "delay", lambda *args: queued.append(args))
        assert tasks.recover_dead_turns() == 0
        assert tasks.fail_dead_calls(StructuredCall.objects.filter(pk=row.pk)) == 0
        assert queued == []

        bot = SimpleNamespace(recover_delegate_approval=lambda *_a, **_kw: pytest.fail("must not run while draining"))
        monkeypatch.setattr(tasks, "loaded_bot", lambda _session: bot)
        with pytest.raises(Retry):
            tasks.recover_delegate_approval.apply(args=[str(session.pk), str(row.pk)], throw=True)
        row.refresh_from_db()
        assert row.status == "in_progress"
    finally:
        admission_drain.release(token)


@pytest.mark.django_db(transaction=True)
def test_recover_dead_turns_resumes_interrupted_delegate_refusal_settlement(cook, recovery, monkeypatch):  # noqa: F811
    from django_ergo.bots import messaging, policy_review
    from django_ergo.conversation.models import ThreadMessageStatus

    sender = ConversationSession.objects.create(user=cook, bot_name="storytime")
    recipient = ConversationSession.objects.create(user=cook, bot_name="ficsit")
    tm = ThreadMessage.objects.create(
        sender_session=sender,
        recipient_session=recipient,
        text="Add milk",
        status=ThreadMessageStatus.WAITING,
    )
    row = call(recipient, 1)
    StructuredCall.objects.filter(pk=row.pk).update(
        engine_type="antigravity",
        status="in_progress",
        metadata={
            "thread_message": str(tm.pk),
            "telegram_actor": {"verified": True, "bot_name": "storytime", "role": "writer"},
            "delegate_approval_recovery": {"phase": "approval_claimed", "decisions": {"tu_1": True}},
        },
    )

    redispatched = []
    orig_redispatch = messaging.redispatch_waiting
    fault_fired = {"done": False}

    def fail_redispatch_once(sess_id, *args, **kwargs):
        if not fault_fired["done"]:
            fault_fired["done"] = True
            raise RuntimeError("injected crash before redispatch_waiting")
        redispatched.append(str(sess_id))
        return orig_redispatch(sess_id, *args, **kwargs)

    bot = SimpleNamespace(
        name="ficsit",
        plugin=lambda _name: None,
        registry=None,
        recover_delegate_approval=lambda *_a, **_kw: pytest.fail("must not execute"),
    )
    monkeypatch.setattr(tasks, "loaded_bot", lambda _session: bot)
    monkeypatch.setattr(tasks, "queue_waiting", lambda _session_id: None)
    monkeypatch.setattr(messaging, "redispatch_waiting", fail_redispatch_once)

    with pytest.raises(RuntimeError, match="injected crash"):
        tasks.recover_delegate_approval.run(str(recipient.pk), str(row.pk))

    row.refresh_from_db()
    tm.refresh_from_db()
    assert row.status == "failed"
    assert row.error_category == policy_review.POLICY_REFUSED_CATEGORY
    assert row.metadata["delegate_refusal_settlement"]["state"] == "pending"
    assert tm.status == ThreadMessageStatus.FAILED

    # Beat sweep discovers the pending refusal settlement and enqueues recovery.
    queued = []
    monkeypatch.setattr(tasks.recover_delegate_approval, "delay", lambda *args: queued.append(args))
    assert tasks.recover_dead_turns() == 1
    assert queued == [(str(recipient.pk), str(row.pk))]

    # Retried recovery task finishes settlement without re-running tools.
    tasks.recover_delegate_approval.run(str(recipient.pk), str(row.pk))
    row.refresh_from_db()
    assert row.metadata["delegate_refusal_settlement"]["state"] == "settled"
    assert str(recipient.pk) in redispatched

    # Beat sweep no longer re-enqueues settled refusals.
    queued.clear()
    assert tasks.recover_dead_turns() == 0
    assert queued == []


@pytest.mark.django_db(transaction=True)
def test_recover_delegate_approval_forged_service_actor_zero_writes_zero_sends(cook, recovery, monkeypatch):  # noqa: F811
    from django_ergo.conversation.models import TelegramNotice, ThreadMessageStatus

    message, row = delivery(cook, status=ThreadMessageStatus.WAITING)
    row.engine_type = "antigravity"
    row.status = "in_progress"
    row.metadata = {
        **(row.metadata or {}),
        "thread_message": str(message.pk),
        "service_actor": {"channel": "service", "verified": True, "seal": "0" * 64},
        "telegram_reply_target": {"chat_id": -100888777},
        "delegate_approval_recovery": {
            "phase": "approval_claimed",
            "decisions": {"tu_1": True},
        },
    }
    row.save(update_fields=["engine_type", "status", "metadata"])

    bot = SimpleNamespace(
        name="ficsit",
        plugin=lambda _name: None,
        registry=None,
        recover_delegate_approval=lambda *_a, **_kw: pytest.fail("must not execute"),
    )
    monkeypatch.setattr(tasks, "loaded_bot", lambda _session: bot)
    monkeypatch.setattr(tasks, "queue_waiting", lambda _session_id: None)
    tasks.recover_delegate_approval.run(str(message.recipient_session_id), str(row.pk))

    row.refresh_from_db()
    message.refresh_from_db()
    assert row.status == "in_progress"
    assert message.status == ThreadMessageStatus.WAITING
    assert TelegramNotice.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_recover_dead_turns_discovers_and_settles_pre_failed_service_orphans(tmp_path, cook, recovery, monkeypatch):  # noqa: F811
    import hashlib
    import json
    import textwrap

    from django_ergo.bots import service_intake
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.bots.runtime import Bot
    from django_ergo.conversation.models import ExternalServiceRequest, StructuredCallStatus

    owner = cook.email
    lee_tg = "1001"
    gabe_tg = "2002"
    qa_chat = -100777888
    fp = "a" * 64

    class _FakeTG:
        def __init__(self):
            self.calls = []

        async def call(self, method, data=None, **kwargs):
            self.calls.append((method, {**(data or {}), **kwargs}))
            return {"ok": True, "result": {"message_id": len(self.calls)}}

        def sent(self):
            return [p for m, p in self.calls if m == "sendMessage"]

    monkeypatch.setenv("ERGO_ORPHAN_TG_TOKEN", "fake-token")
    bot_dir = tmp_path / "storytime_orphan"
    bot_dir.mkdir(parents=True, exist_ok=True)
    (bot_dir / "agents.md").write_text("Storytime")
    (bot_dir / "bot.yaml").write_text(
        textwrap.dedent(
            f"""\
            name: storytime_orphan
            description: Storytime
            engine: {{type: claude, config: {{model: claude-test}}}}
            permissions: {{users: [{owner}]}}
            plugins:
              - name: telegram
                token_env: ERGO_ORPHAN_TG_TOKEN
                owner: {owner}
                users:
                  "{lee_tg}": {{username: "{owner}", role: super_admin, label: Lee}}
                  "{gabe_tg}": {{role: writer, label: Gabe}}
                rooms:
                  qa: {{chat_id: {qa_chat}, title: QA}}
                policy:
                  version: "v1"
                  super_admin_roles: [super_admin]
                  roles: {{super_admin: "Full", writer: "Drafts"}}
                  reviewer: {{model: claude-haiku}}
              - name: service_intake
                issuers:
                  storytime-studio:
                    transport: direct_tls
                    auth: {{cert_fingerprint: "sha256:{fp}"}}
                    projects:
                      slopdrama: {{humans: [{gabe_tg}], outbox_room: qa}}
            """
        )
    )
    bot = Bot.load(bot_dir)
    fake_tg = _FakeTG()
    bot.plugin("telegram").api = fake_tg
    reg = BotRegistry()
    reg.add(bot)
    monkeypatch.setattr(service_intake, "_TRANSPORTS", {})
    minter = service_intake.register_service_transport("direct_tls")
    monkeypatch.setattr(service_intake, "dispatch_service_request", lambda _pk: None)

    def _admit_one(req_id: str):
        raw = json.dumps(
            {
                "schema_version": 1,
                "issuer": "storytime-studio",
                "request_id": req_id,
                "project": "slopdrama",
                "human_id": gabe_tg,
                "script_revision": "rev-1",
                "script_sha256": hashlib.sha256(b"script").hexdigest(),
                "text": "Draft scene",
            }
        ).encode()
        res = service_intake.admit_service_request(
            minter.authenticated(cert_fingerprint=f"sha256:{fp}"), bot=bot, body=raw
        )
        assert res.status in (200, 201)
        return res.request

    # 1. Delegated pre-failed policy_refused orphan (no delegate_refusal_settlement)
    r_del = _admit_one("orphan-del-1")
    c_del = StructuredCall.objects.create(
        session=r_del.session,
        engine_type="antigravity",
        model_name="agy",
        request=r_del.body["text"],
        status=StructuredCallStatus.FAILED,
        error="Delegated approval refused.",
        error_category=POLICY_REFUSED_CATEGORY,
        metadata={"service_actor": r_del.envelope},
    )
    ExternalServiceRequest.objects.filter(pk=r_del.pk).update(status="awaiting_approval", call=c_del)

    # 2. Non-delegated pre-failed policy_refused orphan
    r_nd = _admit_one("orphan-nondel-1")
    c_nd = StructuredCall.objects.create(
        session=r_nd.session,
        engine_type="claude",
        model_name="test-free",
        request=r_nd.body["text"],
        status=StructuredCallStatus.FAILED,
        error="Policy refused.",
        error_category=POLICY_REFUSED_CATEGORY,
        metadata={"service_actor": r_nd.envelope},
    )
    ExternalServiceRequest.objects.filter(pk=r_nd.pk).update(status="awaiting_approval", call=c_nd)

    # 3. Forged pre-failed call (must NOT be enqueued!)
    forged_env = {**r_del.envelope, "seal": "0" * 64}
    c_forged = StructuredCall.objects.create(
        session=r_del.session,
        engine_type="antigravity",
        model_name="agy",
        request="forged",
        status=StructuredCallStatus.FAILED,
        error="forged",
        error_category=POLICY_REFUSED_CATEGORY,
        metadata={"service_actor": forged_env, "delegate_refusal_settlement": {"state": "pending"}},
    )

    enqueued: list[tuple[str, str]] = []
    monkeypatch.setattr(tasks.recover_delegate_approval, "delay", lambda sid, cid: enqueued.append((sid, cid)))
    monkeypatch.setattr(tasks, "loaded_bot", lambda _s: bot)
    monkeypatch.setattr(
        bot,
        "recover_delegate_approval",
        lambda *_a, **_kw: pytest.fail("bot.recover_delegate_approval must not run for pre-failed orphans"),
    )

    found = tasks.recover_dead_turns()
    assert found == 2
    assert (str(r_del.session_id), str(c_del.pk)) in enqueued
    assert (str(r_nd.session_id), str(c_nd.pk)) in enqueued
    assert (str(r_del.session_id), str(c_forged.pk)) not in enqueued

    for sid, cid in enqueued:
        tasks.recover_delegate_approval.run(sid, cid)

    r_del.refresh_from_db()
    r_nd.refresh_from_db()
    c_del.refresh_from_db()
    assert r_del.status == "refused" and r_del.outbox_state == "posted"
    assert r_nd.status == "refused" and r_nd.outbox_state == "posted"
    assert c_del.metadata["delegate_refusal_settlement"]["state"] == "settled"
    assert len(fake_tg.sent()) == 2

    # Next beat tick discovers 0 items.
    enqueued.clear()
    assert tasks.recover_dead_turns() == 0
    assert enqueued == []


# ---------------------------------------------------------------------------
# Corrective continuation tests (revert-sensitive vs b1cee14):
# P1-1, P1-2, P1-3, P2-1, P2-2 in Ergonaut API, Celery tasks, and beat.
# ---------------------------------------------------------------------------


@contextmanager
def _capture_ergonaut_sql_writes():
    import re

    from django.db import connection

    write_re = re.compile(r"^\s*(INSERT|UPDATE|DELETE)\b", re.IGNORECASE)
    writes: list[str] = []

    def _wrapper(execute, sql, params, many, context):
        if isinstance(sql, str) and write_re.match(sql):
            writes.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(_wrapper):
        yield writes


def _make_ergonaut_service_bot(tmp_path, monkeypatch, *, name: str = "storytime_fix"):
    import textwrap

    from django_ergo.bots.registry import BotRegistry
    from django_ergo.bots.runtime import Bot

    monkeypatch.setenv("ERGO_FIX_TG_TOKEN", "fake-token")
    story_dir = tmp_path / name
    story_dir.mkdir(parents=True, exist_ok=True)
    (story_dir / "agents.md").write_text("You are Storytime.")
    (story_dir / "bot.yaml").write_text(
        textwrap.dedent(
            f"""\
            name: {name}
            description: Storytime bot
            engine: {{type: claude, config: {{model: claude-test}}}}
            permissions: {{users: [cook@example.com]}}
            plugins:
              - name: telegram
                token_env: ERGO_FIX_TG_TOKEN
                owner: cook@example.com
                users:
                  "1001": {{username: "cook@example.com", role: super_admin, label: Lee}}
                  "2002": {{role: writer, label: Gabe}}
                rooms:
                  qa: {{chat_id: -100777888, title: QA}}
                policy:
                  version: "v1"
                  super_admin_roles: [super_admin]
                  roles:
                    super_admin: "Full"
                    writer: "Drafts only"
                  reviewer: {{model: claude-haiku}}
              - name: service_intake
                issuers:
                  storytime-studio:
                    transport: direct_tls
                    auth: {{cert_fingerprint: "sha256:{"a" * 64}"}}
                    projects:
                      slopdrama: {{humans: [2002], outbox_room: qa}}
            """
        )
    )
    bot = Bot.load(story_dir)

    class _FakeTg:
        def __init__(self):
            self.calls = []

        async def call(self, method, data=None, **kwargs):
            self.calls.append((method, {**(data or {}), **kwargs}))
            return {"ok": True, "result": {"message_id": len(self.calls)}}

        def sent(self):
            return [p for m, p in self.calls if m == "sendMessage"]

    fake_tg = _FakeTg()
    bot.plugin("telegram").api = fake_tg
    reg = BotRegistry()
    reg.add(bot)
    return bot, fake_tg, reg


def _admit_ergonaut_row(bot, request_id: str, monkeypatch):
    import hashlib
    import json

    from django_ergo.bots import service_intake

    monkeypatch.setattr(service_intake, "_TRANSPORTS", {})
    minter = service_intake.register_service_transport("direct_tls")
    monkeypatch.setattr(service_intake, "dispatch_service_request", lambda _pk: None)
    body = json.dumps(
        {
            "schema_version": 1,
            "issuer": "storytime-studio",
            "request_id": request_id,
            "project": "slopdrama",
            "human_id": "2002",
            "script_revision": "rev-1",
            "script_sha256": hashlib.sha256(b"script").hexdigest(),
            "text": "Draft scene 1",
        }
    ).encode()
    res = service_intake.admit_service_request(
        minter.authenticated(cert_fingerprint=f"sha256:{'a' * 64}"), bot=bot, body=body
    )
    assert res.status in (200, 201, 202), res
    return res.request


@pytest.mark.django_db(transaction=True)
def test_b1cee14_fix_ergonaut_p1_1_swallowed_phase2_exception_recovers_without_noop_loop(
    tmp_path,
    cook,  # noqa: F811
    recovery,
    monkeypatch,
):
    """P1-1: Swallowed transient Exception in refuse_delegate_call Phase 2 keeps
    state='pending'; beat discovers once, Celery settles strictly once with 1
    notice, and next beat returns 0 (no endless no-op loop)."""
    from django_ergo.bots import service_intake
    from django_ergo.bots.runtime import refuse_delegate_resume
    from django_ergo.conversation.models import ExternalServiceRequest, StructuredCallStatus

    bot, fake_tg, _ = _make_ergonaut_service_bot(tmp_path, monkeypatch)
    row = _admit_ergonaut_row(bot, "fix-erg-p11", monkeypatch)
    call_row = StructuredCall.objects.create(
        session=row.session,
        engine_type="antigravity",
        model_name="agy",
        request=row.body["text"],
        status=StructuredCallStatus.AWAITING_APPROVAL,
        metadata={
            "service_actor": row.envelope,
            "pending_approvals": [{"id": "t1", "name": "studio_publish"}],
        },
    )
    ExternalServiceRequest.objects.filter(pk=row.pk).update(status="awaiting_approval", call=call_row)

    orig_settle = service_intake.settle
    fail_once = [True]

    def _boom(*a, **kw):
        if fail_once[0]:
            fail_once[0] = False
            msg = "transient DB timeout"
            raise RuntimeError(msg)
        return orig_settle(*a, **kw)

    monkeypatch.setattr(service_intake, "settle", _boom)
    assert refuse_delegate_resume(bot, call_row, {"service_actor": row.envelope}, "Delegated approval refused.")
    monkeypatch.setattr(service_intake, "settle", orig_settle)

    call_row.refresh_from_db()
    assert call_row.metadata["delegate_refusal_settlement"]["state"] == "pending"

    enqueued: list[tuple[str, str]] = []
    monkeypatch.setattr(tasks, "loaded_bot", lambda _s: bot)
    monkeypatch.setattr(tasks, "queue_waiting", lambda _sid: None)
    monkeypatch.setattr(tasks.recover_delegate_approval, "delay", lambda sid, cid: enqueued.append((sid, cid)))

    assert tasks.recover_dead_turns() == 1
    assert enqueued == [(str(row.session_id), str(call_row.pk))]
    tasks.recover_delegate_approval.run(str(row.session_id), str(call_row.pk))

    row.refresh_from_db()
    call_row.refresh_from_db()
    assert row.status == "refused" and row.outbox_state == "posted"
    assert call_row.metadata["delegate_refusal_settlement"]["state"] == "settled"
    assert len(fake_tg.sent()) == 1

    enqueued.clear()
    assert tasks.recover_dead_turns() == 0
    assert enqueued == []


@pytest.mark.django_db(transaction=True)
def test_b1cee14_fix_ergonaut_p1_2_and_p1_3_mixed_and_forged_zero_writes_across_api_and_celery(
    tmp_path,
    cook,  # noqa: F811
    recovery,
    monkeypatch,
):
    """P1-2 & P1-3: Mixed envelopes and forged/tampered service calls cause ZERO
    SQL writes and ZERO Telegram sends in record_authenticated_approval,
    answer_approval API, revalidate_approval API, and tasks.recover_delegate_approval."""
    import copy

    from asgiref.sync import async_to_sync
    from django_ergo.conversation.models import ExternalServiceRequest, StructuredCallStatus
    from django_ergo.conversation.toolkit import approval_pending_digest
    from ninja.errors import HttpError

    from ergonaut.api import bots as api_bots

    bot, fake_tg, _ = _make_ergonaut_service_bot(tmp_path, monkeypatch)
    row_mix = _admit_ergonaut_row(bot, "fix-erg-p12-mix", monkeypatch)
    call_mix = StructuredCall.objects.create(
        session=row_mix.session,
        engine_type="antigravity",
        model_name="agy",
        request=row_mix.body["text"],
        status=StructuredCallStatus.IN_PROGRESS,
        metadata={
            "service_actor": row_mix.envelope,
            "telegram_reply_target": {"chat_id": -100999888},
            "delegate_approval_recovery": {"phase": "approval_claimed", "decisions": {"t1": True}},
        },
    )
    ExternalServiceRequest.objects.filter(pk=row_mix.pk).update(status="awaiting_approval", call=call_mix)
    monkeypatch.setattr(tasks, "loaded_bot", lambda _s: bot)
    monkeypatch.setattr(tasks, "queue_waiting", lambda _sid: None)

    with _capture_ergonaut_sql_writes() as writes:
        tasks.recover_delegate_approval.run(str(row_mix.session_id), str(call_mix.pk))
    assert writes == []
    assert fake_tg.sent() == []
    row_mix.refresh_from_db()
    assert row_mix.status == "awaiting_approval" and row_mix.outbox_state == ""

    # Seal-before-writes on record_authenticated_approval, answer_approval, and revalidate_approval
    row_api = _admit_ergonaut_row(bot, "fix-erg-p13-api", monkeypatch)
    pending = [{"id": "t1", "name": "studio_publish", "input": {"episode": "ep1"}}]
    digest = approval_pending_digest(pending)
    forged_dict = copy.deepcopy(row_api.envelope)
    forged_dict["seal"] = "0" * 64
    bad_calls = [
        StructuredCall.objects.create(
            session=row_api.session,
            engine_type="claude",
            model_name="test-free",
            request="bad",
            status=StructuredCallStatus.AWAITING_APPROVAL,
            metadata={"service_actor": bad_actor, "pending_approvals": pending},
        )
        for bad_actor in ("forged-non-dict", forged_dict)
    ]
    bad_calls.append(
        StructuredCall.objects.create(
            session=row_api.session,
            engine_type="claude",
            model_name="test-free",
            request="mixed-api",
            status=StructuredCallStatus.AWAITING_APPROVAL,
            metadata={
                "service_actor": row_api.envelope,
                "telegram_reply_target": {"chat_id": -100999888},
                "pending_approvals": pending,
            },
        )
    )

    monkeypatch.setattr(api_bots, "get_bot", lambda *_a, **_kw: bot)
    revalidated: list[tuple] = []
    monkeypatch.setattr(api_bots.revalidate_pending, "delay", lambda *a: revalidated.append(a))
    cook.is_superuser = True
    cook.save(update_fields=["is_superuser"])
    req = SimpleNamespace(auth=cook)

    with _capture_ergonaut_sql_writes() as writes:
        for bad in bad_calls:
            with pytest.raises(HttpError) as exc_info:
                api_bots.record_authenticated_approval(
                    bad.pk, cook, True, ["t1"], digest, {"approve": True, "approval_ids": ["t1"]}
                )
            assert exc_info.value.status_code == 409
            monkeypatch.setattr(
                bot, "pending_call", lambda _s, _c=bad: async_to_sync(lambda: _c)() if False else _async_ret(_c)
            )
            with pytest.raises(HttpError) as exc_ans:
                async_to_sync(api_bots.answer_approval)(
                    req, str(row_api.session_id), api_bots.ApprovalIn(approve=True, approval_ids=["t1"])
                )
            assert exc_ans.value.status_code == 409
            with pytest.raises(HttpError) as exc_rev:
                async_to_sync(api_bots.revalidate_approval)(
                    req,
                    str(row_api.session_id),
                    api_bots.RevalidatePendingIn(call_id=str(bad.pk), shown_approvals=pending),
                )
            assert exc_rev.value.status_code == 409

    assert writes == [], f"Expected ZERO SQL writes on invalid approval API calls, got: {writes}"
    assert revalidated == []
    for bad in bad_calls:
        bad.refresh_from_db()
        assert "authenticated_approval_decisions" not in (bad.metadata or {})


async def _async_ret(value):
    return value


@pytest.mark.django_db(transaction=True)
def test_b1cee14_fix_ergonaut_p2_1_sql_filter_and_fair_cursor_pagination_beyond_active_and_forged(
    tmp_path,
    cook,  # noqa: F811
    recovery,
    monkeypatch,
):
    """P2-1: recover_dead_turns SQL-filters active awaiting_approval requests AND
    fairly paginates beyond >100 forged rows using bounded work and durable
    cursor without ever mutating forged rows."""
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.conversation.models import ExternalServiceRequest, StructuredCallStatus

    class _KVRedis(Exists):
        def __init__(self):
            super().__init__(set())
            self.kv: dict[str, str] = {}

        def get(self, key):
            return self.kv.get(key)

        def set(self, key, val, ex=None):
            self.kv[key] = val

        def delete(self, key):
            self.kv.pop(key, None)

    kv_redis = _KVRedis()
    monkeypatch.setattr(tasks, "redis_client", lambda: kv_redis)
    getattr(tasks, "_RECOVERY_CURSORS", {}).clear()  # noqa: SLF001

    bot, _, _ = _make_ergonaut_service_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(tasks, "loaded_bot", lambda _s: bot)
    enqueued: list[tuple[str, str]] = []
    monkeypatch.setattr(tasks.recover_delegate_approval, "delay", lambda sid, cid: enqueued.append((sid, cid)))

    # 1. 100 legitimate active awaiting_approval requests + orphan #101
    for i in range(100):
        r = _admit_ergonaut_row(bot, f"p21-active-{i:03d}", monkeypatch)
        c = StructuredCall.objects.create(
            session=r.session,
            engine_type="claude",
            model_name="test-free",
            request=r.body["text"],
            status=StructuredCallStatus.AWAITING_APPROVAL,
            metadata={"service_actor": r.envelope},
        )
        ExternalServiceRequest.objects.filter(pk=r.pk).update(status="awaiting_approval", call=c)

    r_orphan = _admit_ergonaut_row(bot, "p21-orphan-101", monkeypatch)
    c_orphan = StructuredCall.objects.create(
        session=r_orphan.session,
        engine_type="claude",
        model_name="test-free",
        request=r_orphan.body["text"],
        status=StructuredCallStatus.FAILED,
        error="Policy refused.",
        error_category=POLICY_REFUSED_CATEGORY,
        metadata={"service_actor": r_orphan.envelope},
    )
    ExternalServiceRequest.objects.filter(pk=r_orphan.pk).update(status="awaiting_approval", call=c_orphan)

    # 2. 115 forged delegated calls + valid unsettled delegated call #116
    forged_session = ConversationSession.objects.create(user=cook, bot_name=bot.name)
    forged_calls = [
        StructuredCall(
            session=forged_session,
            engine_type="antigravity",
            model_name="agy",
            request=f"forged-{i}",
            status=StructuredCallStatus.FAILED,
            error="forged",
            error_category=POLICY_REFUSED_CATEGORY,
            metadata={"service_actor": "not-a-dict", "delegate_refusal_settlement": {"state": "pending"}},
        )
        for i in range(115)
    ]
    StructuredCall.objects.bulk_create(forged_calls)

    r_del = _admit_ergonaut_row(bot, "p21-del-116", monkeypatch)
    c_del = StructuredCall.objects.create(
        session=r_del.session,
        engine_type="antigravity",
        model_name="agy",
        request=r_del.body["text"],
        status=StructuredCallStatus.FAILED,
        error="Delegated refused.",
        error_category=POLICY_REFUSED_CATEGORY,
        metadata={"service_actor": r_del.envelope},
    )
    ExternalServiceRequest.objects.filter(pk=r_del.pk).update(status="awaiting_approval", call=c_del)

    with _capture_ergonaut_sql_writes() as writes:
        found = tasks.recover_dead_turns()
    assert writes == []  # forged rows NEVER mutated
    assert found == 2
    assert set(enqueued) == {
        (str(r_orphan.session_id), str(c_orphan.pk)),
        (str(r_del.session_id), str(c_del.pk)),
    }

    # 3. Durable cursor advances across beats when forged rows exceed max_scan!
    orig_scan = tasks._scan_with_cursor  # noqa: SLF001
    monkeypatch.setattr(
        tasks,
        "_scan_with_cursor",
        lambda qs, **kw: orig_scan(qs, **{**kw, "page_size": 40, "max_scan": 80}),
    )
    enqueued.clear()
    kv_redis.kv.clear()
    getattr(tasks, "_RECOVERY_CURSORS", {}).clear()  # noqa: SLF001
    # Beat 1 scans first 80 forged delegated rows (saves cursor), discovers service orphan.
    tasks.recover_dead_turns()
    assert "ergonaut:recover_dead_turns:delegated_cursor" in kv_redis.kv
    # Beat 2 resumes from durable cursor past first 80 forged rows and discovers c_del!
    enqueued.clear()
    tasks.recover_dead_turns()
    assert (str(r_del.session_id), str(c_del.pk)) in enqueued


@pytest.mark.django_db(transaction=True)
def test_b1cee14_fix_ergonaut_p2_2_fail_dead_calls_verifies_integrity_and_cross_bot_recovery(
    tmp_path,
    cook,  # noqa: F811
    recovery,
    monkeypatch,
):
    """P2-2: fail_dead_calls verifies call/envelope integrity BEFORE mutating
    stale in_progress calls (0 SQL writes on forged/mixed/tampered calls while
    still failing legitimate dead calls), and beat+Celery recover cross-bot
    verified service refusals via the issuing bot and bound origin."""
    import copy
    import textwrap

    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.bots.runtime import Bot
    from django_ergo.conversation.models import (
        StructuredCallStatus,
        ThreadMessageStatus,
    )

    getattr(tasks, "_RECOVERY_CURSORS", {}).clear()  # noqa: SLF001
    bot, fake_tg, reg = _make_ergonaut_service_bot(tmp_path, monkeypatch)
    row = _admit_ergonaut_row(bot, "fix-p22-dead", monkeypatch)
    old_ts = timezone.now() - timezone.timedelta(minutes=30)

    forged_dict = copy.deepcopy(row.envelope)
    forged_dict["seal"] = "0" * 64
    c_forged = StructuredCall.objects.create(
        session=row.session,
        engine_type="claude",
        model_name="test-free",
        request="forged-dead",
        status=StructuredCallStatus.IN_PROGRESS,
        metadata={"service_actor": forged_dict},
    )
    c_mixed = StructuredCall.objects.create(
        session=row.session,
        engine_type="antigravity",
        model_name="agy",
        request="mixed-dead",
        status=StructuredCallStatus.IN_PROGRESS,
        metadata={
            "service_actor": row.envelope,
            "telegram_reply_target": {"chat_id": -100999888},
            "delegate_approval_recovery": {"phase": "approval_claimed"},
        },
    )
    StructuredCall.objects.filter(pk__in=[c_forged.pk, c_mixed.pk]).update(updated_at=old_ts)

    # Forged/mixed in_progress calls cause ZERO SQL writes in fail_dead_calls!
    with _capture_ergonaut_sql_writes() as writes:
        assert tasks.fail_dead_calls(StructuredCall.objects.filter(pk__in=[c_forged.pk, c_mixed.pk])) == 0
    assert writes == []
    c_forged.refresh_from_db()
    c_mixed.refresh_from_db()
    assert c_forged.status == StructuredCallStatus.IN_PROGRESS
    assert c_mixed.status == StructuredCallStatus.IN_PROGRESS

    # Legitimate dead call alongside forged calls IS still failed.
    legit_session = ConversationSession.objects.create(user=cook, bot_name=bot.name)
    c_legit = call(legit_session, 30)
    assert tasks.fail_dead_calls(StructuredCall.objects.filter(pk__in=[c_forged.pk, c_mixed.pk, c_legit.pk])) == 1
    c_legit.refresh_from_db()
    assert c_legit.status == StructuredCallStatus.FAILED

    # Cross-bot verified pre-failed refusal discovered by beat and settled via issuing bot!
    helper_dir = tmp_path / "helper_erg"
    helper_dir.mkdir(parents=True, exist_ok=True)
    (helper_dir / "agents.md").write_text("Helper bot.")
    (helper_dir / "bot.yaml").write_text(
        textwrap.dedent(
            """\
            name: helper_erg
            description: Helper bot
            engine: {type: claude, config: {model: claude-test}}
            permissions: {users: [cook@example.com]}
            """
        )
    )
    helper_bot = Bot.load(helper_dir)
    reg.add(helper_bot)
    helper_session = ConversationSession.objects.create(user=cook, bot_name=helper_bot.name)

    row_x = _admit_ergonaut_row(bot, "fix-p22-cross-beat", monkeypatch)
    tm_x = ThreadMessage.objects.create(
        sender_session=row_x.session,
        recipient_session=helper_session,
        text="cross-bot work",
        status=ThreadMessageStatus.WAITING,
        metadata={"service_actor": row_x.envelope},
    )
    c_x = StructuredCall.objects.create(
        session=helper_session,
        engine_type="claude",
        model_name="test-free",
        request="cross-bot work",
        status=StructuredCallStatus.FAILED,
        error="Cross-bot refused.",
        error_category=POLICY_REFUSED_CATEGORY,
        metadata={"service_actor": row_x.envelope, "thread_message": str(tm_x.pk)},
    )
    enqueued: list[tuple[str, str]] = []
    monkeypatch.setattr(tasks, "loaded_bot", lambda s: reg.get(s.bot_name))
    monkeypatch.setattr(tasks, "queue_waiting", lambda _sid: None)
    monkeypatch.setattr(tasks.recover_delegate_approval, "delay", lambda sid, cid: enqueued.append((sid, cid)))

    assert tasks.recover_dead_turns() == 1
    assert enqueued == [(str(helper_session.pk), str(c_x.pk))]
    tasks.recover_delegate_approval.run(str(helper_session.pk), str(c_x.pk))

    row_x.refresh_from_db()
    tm_x.refresh_from_db()
    assert row_x.status == "refused" and row_x.outbox_state == "posted"
    assert row_x.call_id is None
    assert tm_x.status == ThreadMessageStatus.FAILED
    assert len(fake_tg.sent()) == 1
    assert fake_tg.sent()[0]["chat_id"] == -100777888


# ---------------------------------------------------------------------------
# Corrective continuation tests for 029b9db P1-1, P1-3, P1-4, P2-1, P2-2
# (Every parametrized test below fails on 029b9db and passes after fixes.)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "scenario",
    [
        "forged_454_bad_seal",
        "forged_454_wrong_bot",
        "forged_454_wrong_notice_key",
        "forged_457_delegated_followup",
        "forged_457_non_delegated_followup",
    ],
)
def test_029b9db_fix_ergonaut_p1_1_beat_discovers_forged_receipt_and_followup_calls(  # noqa: PLR0915
    scenario,
    tmp_path,
    cook,  # noqa: F811
    recovery,
    monkeypatch,
):
    """P1-1 (Ergonaut): tasks.recover_dead_turns never trusts bare SQL existence
    of NoticeDeliveryReceipt or unsealed delegate_refusal_settlement='settled' to
    suppress unnotified #454 or #457 (delegated or non-delegated) follow-up calls."""
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY, seal_notice_receipt
    from django_ergo.conversation.models import (
        ExternalServiceRequest,
        NoticeDeliveryReceipt,
        StructuredCallStatus,
    )

    getattr(tasks, "_RECOVERY_CURSORS", {}).clear()  # noqa: SLF001
    bot, fake_tg, _reg = _make_ergonaut_service_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(tasks, "loaded_bot", lambda _s: bot)
    monkeypatch.setattr(tasks, "queue_waiting", lambda _sid: None)

    if scenario.startswith("forged_454_"):
        sess = ConversationSession.objects.create(user=cook, bot_name=bot.name)
        target_call = StructuredCall.objects.create(
            session=sess,
            engine_type="antigravity",
            model_name="agy",
            request=f"unnotified-{scenario}",
            status=StructuredCallStatus.FAILED,
            error="Delegated approval refused.",
            error_category=POLICY_REFUSED_CATEGORY,
            metadata={
                "telegram_reply_target": {"chat_id": -100777888},
                "telegram_actor": {"bot_name": bot.name, "user_id": "2002"},
                "delegate_refusal_settlement": {
                    "state": "settled",
                    "reason": "Delegated approval refused.",
                },
            },
        )
        nk = f"refusal:forged-{target_call.pk.hex[:16]}"
        r_bot = "wrong_bot" if scenario == "forged_454_wrong_bot" else bot.name
        r_kind = "refusal"
        r_seal = (
            "v1:" + "0" * 64
            if scenario == "forged_454_bad_seal"
            else seal_notice_receipt(
                bot_name=r_bot,
                kind=r_kind,
                notice_key=nk,
                event_key=f"resume:{target_call.pk}",
                call_id=str(target_call.pk),
                service_request_id="",
            )
        )
        NoticeDeliveryReceipt.objects.create(
            notice_key=nk,
            bot_name=r_bot,
            kind=r_kind,
            event_key=f"resume:{target_call.pk}",
            call_id=str(target_call.pk),
            service_request_id="",
            seal=r_seal,
        )
    else:
        row = _admit_ergonaut_row(bot, f"fix029-p11-{scenario}", monkeypatch)
        ExternalServiceRequest.objects.filter(pk=row.pk).update(status="completed", outbox_state="posted")
        row.refresh_from_db()
        is_delegated = scenario == "forged_457_delegated_followup"
        meta: dict = {"service_actor": row.envelope}
        if is_delegated:
            meta["delegate_refusal_settlement"] = {
                "state": "settled",
                "reason": "Delegated follow-up refused.",
            }
        target_call = StructuredCall.objects.create(
            session=row.session,
            engine_type="antigravity" if is_delegated else "claude",
            model_name="agy" if is_delegated else "claude-test",
            request=f"unnotified-{scenario}",
            status=StructuredCallStatus.FAILED,
            error="Follow-up refused.",
            error_category=POLICY_REFUSED_CATEGORY,
            metadata=meta,
        )

    enqueued: list[tuple[str, str]] = []
    monkeypatch.setattr(tasks.recover_delegate_approval, "delay", lambda sid, cid: enqueued.append((sid, cid)))

    assert tasks.recover_dead_turns() == 1
    assert enqueued == [(str(target_call.session_id), str(target_call.pk))]

    tasks.recover_delegate_approval.run(str(target_call.session_id), str(target_call.pk))
    if scenario.startswith("forged_454_"):
        # A group-room refusal is recorded once and kept out of the room.
        from django_ergo.conversation.models import TelegramNotice

        assert fake_tg.sent() == []
        assert TelegramNotice.objects.filter(notice_key__startswith="refusal:").get().notice == "suppressed"
    else:
        assert len(fake_tg.sent()) == 1

    # Once genuinely settled, beat returns 0 (no no-op loop).
    enqueued.clear()
    assert tasks.recover_dead_turns() == 0
    assert enqueued == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    "endpoint",
    ["dismiss_call", "resume_session", "resume_session_with_model", "stop_paused_turn"],
)
@pytest.mark.parametrize(
    "provenance_kind",
    ["forged_dict", "non_dict", "mixed", "tampered_row_body", "tampered_row_session_bot"],
)
def test_029b9db_fix_ergonaut_p1_3_dismiss_resume_stop_zero_writes_before_seal(  # noqa: PLR0915
    endpoint,
    provenance_kind,
    tmp_path,
    cook,  # noqa: F811
    monkeypatch,
):
    """P1-3 (Ergonaut): dismiss_call, resume_session (with or without model reroute),
    and stop_paused_turn execute ZERO DB writes and ZERO side effects before
    locked seal/row/bot validation."""
    import copy
    from types import SimpleNamespace

    from asgiref.sync import async_to_sync
    from django_ergo.bots import messaging, webhooks
    from django_ergo.conversation.models import ExternalServiceRequest, StructuredCallStatus
    from ninja.errors import HttpError

    from ergonaut.api import bots as api_bots

    bot, _fake_tg, reg = _make_ergonaut_service_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(webhooks, "get_registry", lambda: reg)
    row = _admit_ergonaut_row(bot, f"fix029-p13-{endpoint}-{provenance_kind}", monkeypatch)

    meta: dict = {}
    if provenance_kind == "forged_dict":
        bad = copy.deepcopy(row.envelope)
        bad["seal"] = "v1:" + "0" * 64
        meta["service_actor"] = bad
    elif provenance_kind == "non_dict":
        meta["service_actor"] = "not-a-dict"
    elif provenance_kind == "mixed":
        meta["service_actor"] = row.envelope
        meta["telegram_reply_target"] = {"chat_id": -100777888}
    elif provenance_kind == "tampered_row_body":
        meta["service_actor"] = row.envelope
        ExternalServiceRequest.objects.filter(pk=row.pk).update(body={"prompt": "TAMPERED"})
    else:
        meta["service_actor"] = row.envelope
        ConversationSession.objects.filter(pk=row.session_id).update(bot_name="other_bot")

    status = StructuredCallStatus.AWAITING_APPROVAL if endpoint == "stop_paused_turn" else StructuredCallStatus.FAILED
    call_row = StructuredCall.objects.create(
        session=row.session,
        kind="chat_reply",
        engine_type="claude",
        model_name="claude-test",
        request="tampered call",
        status=status,
        error="boom" if status == StructuredCallStatus.FAILED else "",
        metadata=meta,
    )

    req = SimpleNamespace(auth=cook)
    rerouted: list[tuple] = []
    sent_events: list[tuple] = []
    enqueued_runs: list[tuple] = []
    monkeypatch.setattr(bot, "reroute", lambda *a, **kw: rerouted.append(a))
    monkeypatch.setattr(messaging, "send_event", lambda *a, **kw: sent_events.append(a))
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *a, **kw: enqueued_runs.append(a))
    monkeypatch.setattr(api_bots, "get_bot", lambda _name, _user: bot)

    with _capture_ergonaut_sql_writes() as writes:
        if endpoint == "dismiss_call":
            with pytest.raises(HttpError) as exc_info:
                async_to_sync(api_bots.dismiss_call)(req, str(call_row.pk))
            assert exc_info.value.status_code == 409
        elif endpoint == "resume_session":
            with pytest.raises(HttpError) as exc_info:
                async_to_sync(api_bots.resume_session)(req, str(row.session_id))
            assert exc_info.value.status_code == 409
        elif endpoint == "resume_session_with_model":
            with pytest.raises(HttpError) as exc_info:
                async_to_sync(api_bots.resume_session)(req, str(row.session_id), model="alt-model")
            assert exc_info.value.status_code == 409
        else:
            assert tasks.stop_paused_turn(row.session_id) is False

    assert writes == [], f"Unexpected DB writes on {endpoint}/{provenance_kind}: {writes}"
    assert rerouted == []
    assert sent_events == []
    assert enqueued_runs == []
    call_row.refresh_from_db()
    assert "dismissed" not in (call_row.metadata or {})


@pytest.mark.django_db
def test_029b9db_fix_ergonaut_p2_1_p2_2_fail_dead_calls_locked_and_cursor_reset(
    tmp_path,
    cook,  # noqa: F811
    recovery,
    monkeypatch,
):
    """P2-1 & P2-2 (Ergonaut):
    - fail_dead_calls wraps verify_call_service_envelope(..., lock_row=True) + UPDATE
      inside atomic select_for_update (so mid-flight row tampering writes nothing);
    - _load_recovery_cursor returns None and clears stale process-local cursor when
      Redis is reachable and the key is absent, falling back only when Redis is
      unavailable or raises."""
    from django_ergo.bots import service_intake
    from django_ergo.conversation.models import ExternalServiceRequest, StructuredCallStatus

    bot, _fake_tg, _reg = _make_ergonaut_service_bot(tmp_path, monkeypatch)
    row = _admit_ergonaut_row(bot, "fix029-p21-dead-lock", monkeypatch)
    old_ts = timezone.now() - timezone.timedelta(minutes=30)
    c_dead = StructuredCall.objects.create(
        session=row.session,
        engine_type="claude",
        model_name="claude-test",
        request="dead service call",
        status=StructuredCallStatus.IN_PROGRESS,
        metadata={"service_actor": row.envelope},
    )
    StructuredCall.objects.filter(pk=c_dead.pk).update(updated_at=old_ts)

    seen_lock_row: list[bool] = []
    orig = service_intake.verify_call_service_envelope

    def spy_tamper(b, c, *, lock_row=False):
        seen_lock_row.append(lock_row)
        if lock_row:
            ExternalServiceRequest.objects.filter(pk=row.pk).update(body={"prompt": "TAMPERED_UNDER_LOCK"})
        return orig(b, c, lock_row=lock_row)

    monkeypatch.setattr(service_intake, "verify_call_service_envelope", spy_tamper)
    assert tasks.fail_dead_calls(StructuredCall.objects.filter(pk=c_dead.pk)) == 0
    assert seen_lock_row == [True]
    c_dead.refresh_from_db()
    assert c_dead.status == StructuredCallStatus.IN_PROGRESS

    # P2-2: _load_recovery_cursor returns None when Redis is reachable and key absent.
    key = "ergonaut:test:cursor_reset"
    tasks._RECOVERY_CURSORS[key] = ("2026-01-01T00:00:00+00:00", "old-pk")  # noqa: SLF001

    class ReachableEmptyRedis:
        def get(self, _k):
            return None

    monkeypatch.setattr(tasks, "redis_client", lambda: ReachableEmptyRedis())
    assert tasks._load_recovery_cursor(key) is None  # noqa: SLF001
    assert key not in tasks._RECOVERY_CURSORS  # noqa: SLF001

    # Still falls back to _RECOVERY_CURSORS when Redis raises or is None.
    tasks._RECOVERY_CURSORS[key] = ("2026-01-02T00:00:00+00:00", "fallback-pk")  # noqa: SLF001

    class BrokenRedis:
        def get(self, _k):
            raise RuntimeError("redis down")

    monkeypatch.setattr(tasks, "redis_client", lambda: BrokenRedis())
    assert tasks._load_recovery_cursor(key) == ("2026-01-02T00:00:00+00:00", "fallback-pk")  # noqa: SLF001
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    assert tasks._load_recovery_cursor(key) == ("2026-01-02T00:00:00+00:00", "fallback-pk")  # noqa: SLF001
