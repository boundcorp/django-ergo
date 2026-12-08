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
