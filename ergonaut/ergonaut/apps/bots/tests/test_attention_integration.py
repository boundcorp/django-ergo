"""Ergonaut integration tests for django_ergo.attention."""

from __future__ import annotations

import importlib.util
import json
import textwrap

import django_ergo.bots
import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_ergo.attention import AttentionInbox, AttentionItem, compute_payload_hash
from django_ergo.bots import webhooks
from django_ergo.conversation.models import (
    AdmissionDrain,
    ConversationSession,
    MessageBlock,
    SessionMessage,
    StructuredCall,
)

from ergonaut.apps.bots import tasks
from ergonaut.apps.bots.loading import load_registry
from ergonaut.apps.bots.tests.fakes import fake_registry, say
from ergonaut.apps.bots.tests.test_api import cook  # noqa: F401
from ergonaut.apps.bots.tests.test_dead_turns import Exists
from ergonaut.apps.users.models import ApiKey

SCRIPT = django_ergo.bots.__path__[0] + "/skill_library/ergo-client/scripts/ergonaut_remote.py"


@pytest.fixture(autouse=True)
def _disable_external_auto_tagging(monkeypatch):
    # Attention tests must not start unrelated background DB work or use host credentials.
    monkeypatch.setattr("django_ergo.decisions.client.resolve_decisions_api_key", lambda: "")


@pytest.fixture(autouse=True)
def _ensure_admission_drain_singleton(request):
    marker = request.node.get_closest_marker("django_db")
    if marker is not None:
        request.getfixturevalue("transactional_db" if marker.kwargs.get("transaction") else "db")
        AdmissionDrain.objects.get_or_create(pk=1)


@pytest.fixture
def kitchen_bot(tmp_path):
    folder = tmp_path / "kitchen"
    (folder / "tools").mkdir(parents=True)
    (folder / "agents.md").write_text("You run the kitchen.")
    (folder / "tools" / "pantry.py").write_text(
        textwrap.dedent(
            """\
            from django_ergo.bots import bot_tool

            @bot_tool(repeat_safe=True)
            def check_pantry(item: str) -> str:
                return f"checked {item}"

            @bot_tool(requires_approval=False)
            def buy_item(item: str) -> str:
                return f"bought {item}"

            @bot_tool(requires_approval=True)
            def deploy_menu(name: str) -> str:
                return f"deployed {name}"
            """
        )
    )
    (folder / "bot.yaml").write_text(
        textwrap.dedent(
            """\
            name: kitchen
            description: Runs the kitchen
            engine: {type: claude}
            tools: [tools/pantry.py]
            """
        )
    )

    def install(*responses):
        registry, client = fake_registry(folder, *responses)
        webhooks.set_registry(registry)
        return registry, client

    yield install
    webhooks.set_registry(load_registry)


@pytest.mark.django_db(transaction=True)
def test_session_list_attention_items_no_n_plus_one_and_no_zombie_on_resolved(client, cook, kitchen_bot):  # noqa: F811
    kitchen_bot(say("hi"))
    s1 = ConversationSession.objects.create(
        user=cook, bot_name="kitchen", metadata={"bot_role": "thread", "title": "Blocking thread"}
    )
    s2 = ConversationSession.objects.create(
        user=cook, bot_name="kitchen", metadata={"bot_role": "thread", "title": "Advisory thread"}
    )
    resolved_with_failed_call = ConversationSession.objects.create(
        user=cook,
        bot_name="kitchen",
        status="completed",
        metadata={"bot_role": "thread", "title": "Already resolved"},
    )
    StructuredCall.objects.create(
        kind="chat_reply", session=resolved_with_failed_call, user=cook, status="failed", error="boom"
    )

    AttentionInbox.emit(
        subject_type="conversation_session",
        subject_id=str(s1.id),
        scope="bot:kitchen",
        kind="approval",
        stage="blocking",
        urgency="high",
        title="Approve menu",
    )
    AttentionInbox.emit(
        subject_type="conversation_session",
        subject_id=str(s2.id),
        scope="bot:kitchen",
        kind="review",
        stage="advisory",
        urgency="normal",
        title="FYI menu tweak",
    )
    # Even if a stale open item existed on a completed session, SessionOut must not show zombie attention.
    AttentionInbox.emit(
        subject_type="conversation_session",
        subject_id=str(resolved_with_failed_call.id),
        scope="bot:kitchen",
        kind="exception",
        stage="blocking",
        title="Stale zombie",
    )

    with CaptureQueriesContext(connection) as q_small:
        resp = client.get("/api/sessions")
    assert resp.status_code == 200
    by_id = {row["id"]: row for row in resp.json()}

    assert by_id[str(s1.id)]["attention"] is True
    assert by_id[str(s1.id)]["bucket"] == "waiting"
    assert by_id[str(s1.id)]["waiting_for"] == "approval"
    assert by_id[str(s1.id)]["attention_blocking_count"] == 1

    # Advisory item never triggers blocking badge or waiting bucket.
    assert by_id[str(s2.id)]["attention"] is False
    assert by_id[str(s2.id)]["bucket"] == "idle"
    assert by_id[str(s2.id)]["waiting_for"] == ""
    assert by_id[str(s2.id)]["attention_advisory_count"] == 1
    assert len(by_id[str(s2.id)]["attention_items"]) == 1

    # Completed session never shows zombie attention=True.
    zombie = by_id[str(resolved_with_failed_call.id)]
    assert (zombie["bucket"], zombie["attention"], zombie["waiting_for"]) == ("resolved", False, "")

    # Adding 15 more sessions + attention items keeps query count bounded (no N+1).
    for idx in range(15):
        extra = ConversationSession.objects.create(
            user=cook, bot_name="kitchen", metadata={"bot_role": "thread", "title": f"Extra {idx}"}
        )
        AttentionInbox.emit(
            subject_type="conversation_session",
            subject_id=str(extra.id),
            scope="bot:kitchen",
            stage="blocking",
            title=f"Item {idx}",
        )
    with CaptureQueriesContext(connection) as q_large:
        resp_large = client.get("/api/sessions")
    assert resp_large.status_code == 200
    assert len(q_large.captured_queries) == len(q_small.captured_queries)

    # Closing s1 via API auto-closes its open AttentionItem.
    closed = client.post(f"/api/sessions/{s1.id}/close")
    assert closed.status_code == 200
    assert closed.json()["attention"] is False
    assert closed.json()["attention_items"] == []
    assert AttentionItem.objects.filter(subject_id=str(s1.id), status="open").count() == 0

    # Direct model save to completed also triggers auto-close signal.
    s2.status = "completed"
    s2.save()
    assert AttentionItem.objects.filter(subject_id=str(s2.id), status="open").count() == 0


@pytest.mark.django_db
def test_attention_api_endpoints_auth_ownership_payload_hash_and_choices(client, cook):  # noqa: F811
    user_model = get_user_model()
    other = user_model.objects.create_user("other", "other@example.com", "pw")
    admin = user_model.objects.create_superuser("boss", "boss@example.com", "pw")

    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    payload = {"action": "purchase", "amount_usd": 120}
    digest = compute_payload_hash(payload)

    item = AttentionInbox.emit(
        subject_type="conversation_session",
        subject_id=str(session.id),
        scope="bot:kitchen",
        kind="approval",
        stage="blocking",
        urgency="high",
        title="Approve purchase",
        choices=[
            {"id": "approve", "label": "Approve", "style": "primary"},
            {"id": "reject", "label": "Reject", "style": "danger"},
        ],
        payload_hash=digest,
        idempotency_key="buy-1",
    )
    advisory = AttentionInbox.emit(
        subject_type="conversation_session",
        subject_id=str(session.id),
        scope="bot:other",
        kind="review",
        stage="advisory",
        urgency="low",
        title="Low advisory",
    )

    # Unauthenticated is rejected.
    anon = type(client)()
    assert anon.get("/api/attention/inbox").status_code == 401

    # Non-owner cannot see or resolve cook's item.
    _, other_key = ApiKey.issue(other, "other-cli")
    other_headers = {"HTTP_AUTHORIZATION": f"Bearer {other_key}"}
    other_inbox = anon.get("/api/attention/inbox", **other_headers).json()
    assert other_inbox["blocking_count"] == 0
    assert (
        anon.post(
            f"/api/attention/{item.id}/resolve",
            data=json.dumps({"choice_id": "approve", "payload_hash": digest}),
            content_type="application/json",
            **other_headers,
        ).status_code
        == 403
    )

    # Owner with API key sees items & can filter by scope/stage/urgency.
    _, cook_key = ApiKey.issue(cook, "cook-cli")
    cook_headers = {"HTTP_AUTHORIZATION": f"Bearer {cook_key}"}
    inbox = anon.get("/api/attention/inbox?scope=bot:kitchen&stage=blocking", **cook_headers).json()
    assert inbox["blocking_count"] == 1
    assert inbox["advisory_count"] == 0
    assert [row["id"] for row in inbox["items"]] == [str(item.id)]

    # Missing or wrong payload_hash fails with 409.
    assert (
        anon.post(
            f"/api/attention/{item.id}/resolve",
            data=json.dumps({"choice_id": "approve"}),
            content_type="application/json",
            **cook_headers,
        ).status_code
        == 409
    )
    assert (
        anon.post(
            f"/api/attention/{item.id}/resolve",
            data=json.dumps({"choice_id": "approve", "payload_hash": "wrong"}),
            content_type="application/json",
            **cook_headers,
        ).status_code
        == 409
    )

    # Invalid choice_id fails with 400.
    assert (
        anon.post(
            f"/api/attention/{item.id}/resolve",
            data=json.dumps({"choice_id": "bogus", "payload_hash": digest}),
            content_type="application/json",
            **cook_headers,
        ).status_code
        == 400
    )

    # Valid choice + matching payload_hash resolves cleanly.
    res = anon.post(
        f"/api/attention/{item.id}/resolve",
        data=json.dumps({"choice_id": "approve", "payload_hash": digest}),
        content_type="application/json",
        **cook_headers,
    )
    assert res.status_code == 200
    assert res.json()["status"] == "resolved"
    assert res.json()["resolved_by"] == cook.username
    assert res.json()["resolution_payload"]["choice_id"] == "approve"

    # Superuser can dismiss remaining item.
    _, admin_key = ApiKey.issue(admin, "admin-cli")
    admin_headers = {"HTTP_AUTHORIZATION": f"Bearer {admin_key}"}
    dis = anon.post(
        f"/api/attention/{advisory.id}/dismiss",
        data=json.dumps({"reason": "handled"}),
        content_type="application/json",
        **admin_headers,
    )
    assert dis.status_code == 200
    assert dis.json()["status"] == "dismissed"


@pytest.mark.django_db(transaction=True)
def test_ergonaut_remote_inbox_resolve_and_dismiss(tmp_path, monkeypatch, live_server, cook, capsys):  # noqa: F811
    spec = importlib.util.spec_from_file_location("ergo_client_cli_attn", SCRIPT)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setattr(cli, "CONFIG", tmp_path / "client.json")
    monkeypatch.delenv("ERGONAUT_URL", raising=False)
    monkeypatch.delenv("ERGONAUT_API_KEY", raising=False)
    _, key = ApiKey.issue(cook, "test")
    assert cli.main(["login", live_server.url, "--name", "test", "--key", key]) == 0
    capsys.readouterr()

    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    item1 = AttentionInbox.emit(
        subject_type="conversation_session",
        subject_id=str(session.id),
        scope="bot:kitchen",
        kind="decision",
        stage="blocking",
        urgency="high",
        title="Choose oven temp",
        choices=[{"id": "350", "label": "350F"}, {"id": "400", "label": "400F"}],
    )
    item2 = AttentionInbox.emit(
        subject_type="conversation_session",
        subject_id=str(session.id),
        scope="bot:kitchen",
        kind="review",
        stage="advisory",
        title="Check timer",
    )

    assert cli.main(["inbox", "--scope", "bot:kitchen"]) == 0
    out = capsys.readouterr().out
    assert "1 blocking, 1 advisory" in out
    assert "Choose oven temp" in out

    assert cli.main(["attention-resolve", str(item1.id), "--choice", "350"]) == 0
    assert "Resolved" in capsys.readouterr().out
    item1.refresh_from_db()
    assert item1.status == "resolved"

    assert cli.main(["attention-dismiss", str(item2.id), "--reason", "ok"]) == 0
    assert "Dismissed" in capsys.readouterr().out
    item2.refresh_from_db()
    assert item2.status == "dismissed"


@pytest.mark.django_db
def test_recover_dead_turns_failsafe_stage1_auto_retry_and_escalation(cook, kitchen_bot, monkeypatch):  # noqa: F811
    kitchen_bot(say("ok"))
    monkeypatch.setattr(tasks, "redis_client", lambda: Exists(set()))
    enqueued: list[tuple] = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *args: enqueued.append(args))

    old_ts = timezone.now() - timezone.timedelta(minutes=30)

    def make_dead_call(session, *, first_sequence=0, metadata=None, tools=None):
        msg = SessionMessage.objects.create(session=session, role="user", sequence=0)
        if tools:
            asst = SessionMessage.objects.create(session=session, role="assistant", sequence=1)
            for idx, (tname, tinput) in enumerate(tools):
                MessageBlock.objects.create(
                    message=asst,
                    sequence=idx,
                    block_type="tool_use",
                    tool_use_id=f"tu_{idx}",
                    tool_name=tname,
                    tool_input=tinput,
                )
        row = StructuredCall.objects.create(
            kind="chat_reply",
            session=session,
            user=cook,
            engine_type="claude",
            request="Do work",
            first_sequence=first_sequence,
            metadata=metadata or {},
        )
        StructuredCall.objects.filter(pk=row.pk).update(updated_at=old_ts)
        return row, msg

    # Zero recorded calls and read-only recorded calls are unsafe when the
    # active skillset also exposes mutating tools or the dynamic skill loader.
    s_zero = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    c_zero, _ = make_dead_call(s_zero, first_sequence=0)
    assert tasks.recover_dead_turns() == 1
    c_zero.refresh_from_db()
    assert c_zero.status == "failed"
    assert not c_zero.metadata.get("dead_turn_auto_retried")
    assert enqueued == []
    assert AttentionItem.objects.get(subject_id=str(s_zero.pk), status="open").stage == "blocking"

    s_ro = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    c_ro, _ = make_dead_call(
        s_ro,
        first_sequence=0,
        tools=[("check_pantry", {"item": "eggs"}), ("ergo_skills_list", {})],
    )
    assert tasks.recover_dead_turns() == 1
    c_ro.refresh_from_db()
    assert not c_ro.metadata.get("dead_turn_auto_retried")
    assert enqueued == []
    assert AttentionItem.objects.get(subject_id=str(s_ro.pk), status="open").stage == "blocking"

    # 3. Unverified/mutating tool (repeat_safe=False) -> IMMEDIATELY Stage 3 needs_human, ZERO retry!
    enqueued.clear()
    s_mut = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    c_mut, _ = make_dead_call(
        s_mut,
        first_sequence=0,
        tools=[("check_pantry", {"item": "eggs"}), ("buy_item", {"item": "milk"})],
    )
    assert tasks.recover_dead_turns() == 1
    c_mut.refresh_from_db()
    assert "dead_turn_auto_retried" not in (c_mut.metadata or {})
    assert enqueued == []
    item_mut = AttentionItem.objects.get(subject_id=str(s_mut.pk), status="open")
    assert item_mut.stage == "blocking"
    assert "buy_item" in item_mut.summary

    # 4. Approval-gated tool or authenticated approval metadata -> IMMEDIATELY Stage 3 needs_human!
    enqueued.clear()
    s_app = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    c_app, _ = make_dead_call(
        s_app,
        first_sequence=0,
        metadata={"authenticated_approval_decisions": [{"id": "a1"}]},
    )
    assert tasks.recover_dead_turns() == 1
    assert enqueued == []
    assert AttentionItem.objects.get(subject_id=str(s_app.pk), status="open").stage == "blocking"

    # 5. Stop button (recover_stopped_session) NEVER auto-retries even for zero-tool turns.
    enqueued.clear()
    s_stop = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    c_stop, _ = make_dead_call(s_stop, first_sequence=0)
    assert tasks.recover_stopped_session(s_stop.id) == 1
    c_stop.refresh_from_db()
    assert c_stop.status == "failed"
    assert "dead_turn_auto_retried" not in (c_stop.metadata or {})
    assert enqueued == []
    assert AttentionItem.objects.filter(subject_id=str(s_stop.pk)).count() == 0


@pytest.mark.django_db(transaction=True)
def test_untrusted_context_does_not_authorize_attention(client, cook):  # noqa: F811
    from ergonaut.api.attention import _visible_attention_qs

    other = get_user_model().objects.create_user("other-owner", password="pw")
    own = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    foreign = ConversationSession.objects.create(user=other, bot_name="kitchen")
    own_item = AttentionInbox.emit(subject_type="conversation_session", subject_id=str(own.pk), title="Own")
    foreign_item = AttentionInbox.emit(
        subject_type="conversation_session",
        subject_id=str(foreign.pk),
        title="Foreign",
        context={"user_id": str(cook.pk)},
    )
    non_session = AttentionInbox.emit(
        subject_type="untrusted", subject_id="1", title="Untrusted", context={"user_id": str(cook.pk)}
    )
    assert set(_visible_attention_qs(cook).values_list("id", flat=True)) == {own_item.pk}
    for item in (foreign_item, non_session):
        for action in ("resolve", "dismiss"):
            response = client.post(f"/api/attention/{item.pk}/{action}", data="{}", content_type="application/json")
            assert response.status_code == 403
    response = client.post(f"/api/attention/{own_item.pk}/resolve", data="{}", content_type="application/json")
    assert response.status_code == 200


@pytest.mark.django_db
def test_attach_attention_matches_both_uuid_encodings(cook):  # noqa: F811
    from ergonaut.api.bots import attach_attention

    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    for encoded in (str(session.pk), session.pk.hex):
        AttentionInbox.emit(
            subject_type="conversation_session",
            subject_id=encoded,
            kind="question",
            stage="blocking",
            title="UUID matching",
        )
    attach_attention([session])
    assert len(session.open_attention_items) == 2
    assert AttentionInbox.close_for_subject("conversation_session", session.pk) == 2


@pytest.mark.django_db
def test_custom_adapter_controls_visibility_and_resolution(cook):  # noqa: F811
    from django_ergo.attention.adapters import register_subject_adapter, unregister_subject_adapter

    from ergonaut.api.attention import _visible_attention_qs
    from ergonaut.apps.bots.attention import ergonaut_resolution_validator

    class Adapter:
        def can_act(self, item, principal):
            return item.subject_id == "allowed" and principal.pk == cook.pk

    register_subject_adapter("custom-test", Adapter())
    try:
        allowed = AttentionInbox.emit(
            subject_type="custom-test", subject_id="allowed", kind="question", stage="blocking", title="Allowed"
        )
        denied = AttentionInbox.emit(
            subject_type="custom-test", subject_id="denied", kind="question", stage="blocking", title="Denied"
        )
        assert set(_visible_attention_qs(cook).values_list("pk", flat=True)) == {allowed.pk}
        ergonaut_resolution_validator(allowed, principal=cook)
        with pytest.raises(PermissionError):
            ergonaut_resolution_validator(denied, principal=cook)
    finally:
        unregister_subject_adapter("custom-test")


def test_ergonaut_api_initializes_without_attention_app(tmp_path):
    import os
    import subprocess
    import sys

    script = """
import os
import pytest  # noqa: F401 - select the isolated test database settings
os.environ['ERGO_TEST_ISOLATED'] = '0'
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'ergonaut.settings.project')
from django.conf import settings
settings.INSTALLED_APPS = [app for app in settings.INSTALLED_APPS if app != 'django_ergo.attention']
import django
django.setup()
from ergonaut.api import api
assert 'ergonaut.api.attention' not in __import__('sys').modules
assert all('/attention/' not in str(route) for _, router in api._routers for route in router.path_operations)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "DATA_DIR": str(tmp_path),
            "ERGO_TEST_ISOLATED": "0",
            "DJANGO_SETTINGS_MODULE": "ergonaut.settings.test_settings",
            "TEST_USE_ENV": "1",
            "DATABASE_URL": "postgresql://test@127.0.0.1:1/test",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.django_db
def test_read_only_verification_checks_all_active_tools(cook):  # noqa: F811
    from types import SimpleNamespace

    from ergonaut.apps.bots.attention import turn_is_verified_read_only

    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    call = StructuredCall.objects.create(kind="chat_reply", session=session, user=cook, first_sequence=1)

    class Skillset:
        names = ["read"]

        def get_tools_schema(self, adapter):
            return [{"name": name} for name in self.names]

        def requires_approval(self, name):
            return name == "approved"

        def repeat_safe(self, name):
            return name in {"read", "approved"}

        def owner_of(self, name):
            return None

    skills = Skillset()
    bot = SimpleNamespace(skillset=lambda session: skills)
    loader = lambda session: bot  # noqa: E731
    assert turn_is_verified_read_only(call, bot_loader=loader)[0]
    for unsafe in ("mutate", "approved", "ergo_skills_load"):
        skills.names = ["read", unsafe]
        assert not turn_is_verified_read_only(call, bot_loader=loader)[0]


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["resolve", "dismiss"])
def test_attention_continuation_commits_once(cook, monkeypatch, django_capture_on_commit_callbacks, action):  # noqa: F811
    from django.db import transaction
    from django_ergo.attention.types import AttentionStateError

    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    item = AttentionInbox.emit(
        subject_type="conversation_session",
        subject_id=session.pk.hex,
        stage="blocking",
        title="Choose",
        choices=[{"id": "yes", "label": "Yes"}],
    )
    call = StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user=cook,
        status="awaiting_approval",
        metadata={"pending_attention": {"item_id": str(item.pk), "tool_use_id": "t1", "title": "Choose"}},
    )
    enqueued = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *args, **kwargs: enqueued.append((args, kwargs)))
    with django_capture_on_commit_callbacks(execute=True), transaction.atomic():
        if action == "resolve":
            AttentionInbox.resolve(
                item.pk, principal=cook, resolved_by=cook.username, resolution_payload={"choice_id": "yes", "value": 4}
            )
        else:
            AttentionInbox.dismiss(item.pk, principal=cook, resolved_by=cook.username, reason="No longer needed")
        assert not enqueued
        call.refresh_from_db()
        assert "pending_attention" not in call.metadata
        decision = call.metadata["attention_resolution"]
        assert decision["resolved_by"] == cook.username
        assert decision["status"] == ("resolved" if action == "resolve" else "dismissed")
        assert decision["resolution_payload"] == (
            {"choice_id": "yes", "value": 4} if action == "resolve" else {"reason": "No longer needed"}
        )
    assert enqueued == [((str(session.pk),), {"attention_call_id": str(call.pk)})]
    with pytest.raises(AttentionStateError):
        AttentionInbox.dismiss(item.pk, principal=cook)
    assert len(enqueued) == 1
    # A stale item cannot consume a call waiting on a different item.
    stale = AttentionInbox.emit(
        subject_type="conversation_session", subject_id=str(session.pk), stage="blocking", title="Stale"
    )
    with django_capture_on_commit_callbacks(execute=True):
        AttentionInbox.dismiss(stale.pk, principal=cook)
    assert len(enqueued) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("close_session", [False, True])
def test_closing_attention_cancels_suspension(cook, monkeypatch, django_capture_on_commit_callbacks, close_session):  # noqa: F811
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    item = AttentionInbox.emit(
        subject_type="conversation_session", subject_id=str(session.pk), stage="blocking", title="Wait"
    )
    call = StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user=cook,
        status="awaiting_approval",
        metadata={"pending_attention": {"item_id": str(item.pk)}},
    )
    enqueued = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *args, **kwargs: enqueued.append((args, kwargs)))
    with django_capture_on_commit_callbacks(execute=True):
        if close_session:
            session.status = "completed"
            session.save()
        else:
            AttentionInbox.close_for_subject("conversation_session", session.pk.hex, reason="custom_close")
    call.refresh_from_db()
    assert call.status == "completed"
    assert "pending_attention" not in call.metadata
    assert call.metadata["attention_continuation"]["state"] == "cancelled"
    assert not enqueued


class ReadOnlySkills:
    def get_tools_schema(self, adapter):
        return [{"name": "read"}]

    def requires_approval(self, name):
        return name == "approved"

    def repeat_safe(self, name):
        return name in {"read", "approved"}

    def owner_of(self, name):
        return None


@pytest.fixture
def read_only_dead_turn(cook, monkeypatch):  # noqa: F811
    from types import SimpleNamespace

    skills = ReadOnlySkills()
    bot = SimpleNamespace(skillset=lambda session: skills)
    monkeypatch.setattr(tasks, "loaded_bot", lambda session: bot)
    monkeypatch.setattr(tasks, "redis_client", lambda: Exists(set()))
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    call = StructuredCall.objects.create(
        kind="chat_reply", session=session, user=cook, first_sequence=0, request="Read"
    )
    StructuredCall.objects.filter(pk=call.pk).update(updated_at=timezone.now() - timezone.timedelta(minutes=30))
    return session, call, bot


@pytest.mark.django_db
@pytest.mark.parametrize("broker_returns", [True, False])
def test_dead_turn_retry_outbox_reconciles_broker_loss(
    read_only_dead_turn, monkeypatch, django_capture_on_commit_callbacks, broker_returns
):
    session, call, _ = read_only_dead_turn
    attempts = []

    def dispatch(*args, **kwargs):
        attempts.append((args, kwargs))
        if len(attempts) == 1 or not broker_returns:
            raise ConnectionError("broker unavailable")

    monkeypatch.setattr(tasks.run_turn, "delay", dispatch)
    with django_capture_on_commit_callbacks(execute=True):
        assert tasks.recover_dead_turns() == 1
        assert not attempts  # never dispatch in the marking transaction
    call.refresh_from_db()
    outbox = call.metadata["dead_turn_retry_outbox"]
    assert outbox["state"] == "pending"
    assert outbox["origin_call_id"] == str(call.pk)
    assert outbox["attempt"] == 1
    assert tasks.recover_dead_turns() == 1
    call.refresh_from_db()
    assert call.metadata["dead_turn_retry_outbox"]["state"] == ("enqueued" if broker_returns else "escalated")
    assert len(attempts) == 2
    tasks.recover_dead_turns()
    assert len(attempts) == 2
    if broker_returns:
        assert not AttentionItem.objects.filter(subject_id=str(session.pk), stage="blocking").exists()
    else:
        item = AttentionItem.objects.get(subject_id=str(session.pk), status="open")
        assert item.stage == "blocking"
        assert item.context["escalation_stage"] == "needs_human"


@pytest.mark.django_db(transaction=True)
def test_read_only_retry_lineage_survives_interleaved_calls(read_only_dead_turn, monkeypatch):
    from contextlib import contextmanager

    from asgiref.sync import sync_to_async

    session, original, bot = read_only_dead_turn
    enqueued = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *args, **kwargs: enqueued.append((args, kwargs)))
    assert tasks.recover_dead_turns() == 1
    assert len(enqueued) == 1
    lineage = enqueued[0][1]["dead_turn_retry"]
    assert lineage == {
        "dead_turn_retry_origin_call_id": str(original.pk),
        "dead_turn_retry_parent_call_id": str(original.pk),
        "dead_turn_retry_attempt": 1,
    }

    async def ask(session, message, **kwargs):
        await sync_to_async(StructuredCall.objects.create)(
            kind="chat_reply",
            session=session,
            user_id=session.user_id,
            first_sequence=0,
            request=message,
            metadata=kwargs["turn_metadata"],
        )

    bot.ask = ask

    @contextmanager
    def lock(*args, **kwargs):
        yield True

    monkeypatch.setattr(tasks, "session_lock", lock)
    tasks.run_turn(*enqueued[0][0], **enqueued[0][1])
    tasks.run_turn(*enqueued[0][0], **enqueued[0][1])  # broker redelivery
    retry = StructuredCall.objects.get(metadata__dead_turn_retry_parent_call_id=str(original.pk))
    StructuredCall.objects.create(kind="chat_reply", session=session, user_id=session.user_id, status="completed")
    StructuredCall.objects.filter(pk=retry.pk).update(updated_at=timezone.now() - timezone.timedelta(minutes=30))
    tasks.recover_dead_turns()
    retry.refresh_from_db()
    assert retry.status == "failed"
    assert len(enqueued) == 1
    item = AttentionItem.objects.get(subject_id=str(session.pk), status="open")
    assert item.stage == "blocking"
    assert item.context["attempt"] == 1
    assert item.context["escalation_stage"] == "needs_human"


@pytest.mark.django_db
@pytest.mark.parametrize("unsafe", ["mutate", "approved", "unknown"])
@pytest.mark.parametrize("where", ["recorded", "transcript", "active"])
def test_dead_turn_unsafe_tools_never_retry(read_only_dead_turn, monkeypatch, unsafe, where):
    session, call, bot = read_only_dead_turn
    if where == "recorded":
        message = SessionMessage.objects.create(session=session, role="assistant", sequence=0)
        MessageBlock.objects.create(
            message=message, sequence=0, block_type="tool_use", tool_name=unsafe, tool_use_id="unsafe", tool_input={}
        )
    elif where == "transcript":
        call.transcript = [{"role": "assistant", "content": [{"type": "tool_use", "name": unsafe}]}]
        call.save(update_fields=["transcript"])
    else:
        skills = bot.skillset(session)
        skills.get_tools_schema = lambda adapter: [{"name": "read"}, {"name": unsafe}]
    enqueued = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *args, **kwargs: enqueued.append((args, kwargs)))
    assert tasks.recover_dead_turns() == 1
    call.refresh_from_db()
    assert not call.metadata.get("dead_turn_auto_retried")
    assert not enqueued
    item = AttentionItem.objects.get(subject_id=str(session.pk), status="open")
    assert item.stage == "blocking"
    assert item.context["escalation_stage"] == "needs_human"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["resolve", "dismiss"])
def test_blocking_attention_resumes_same_call_with_decision(client, cook, kitchen_bot, monkeypatch, action):  # noqa: F811
    from asgiref.sync import async_to_sync
    from django.db import transaction

    from ergonaut.apps.bots.tests.fakes import tool_call

    registry, sdk = kitchen_bot(
        tool_call("ergo_ask_human", {"title": "Choose", "choices": [{"id": "yes", "label": "Yes"}]}),
        say("Decision received"),
    )
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    bot = registry.get("kitchen")
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    result = async_to_sync(bot.ask)(session, "Ask first")
    call = result.call
    assert result.needs_approval
    assert call.status == "awaiting_approval"
    assert len(sdk.calls) == 1
    row = client.get(f"/api/sessions/{session.pk}").json()["session"]
    assert row["busy"] is False
    assert row["bucket"] == "waiting"
    assert row["attention_blocking_count"] == 1
    assert tasks.queue_inbox_turn(str(session.pk)) is False
    item = AttentionItem.objects.get(subject_id=str(session.pk), status="open")
    enqueued = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *args, **kwargs: enqueued.append((args, kwargs)))
    with transaction.atomic():
        if action == "resolve":
            AttentionInbox.resolve(
                item.pk,
                principal=cook,
                resolved_by=cook.username,
                resolution_payload={"choice_id": "yes", "details": {"answer": 42}},
            )
        else:
            AttentionInbox.dismiss(item.pk, principal=cook, resolved_by=cook.username, reason="Skip it")
        assert not enqueued
    assert len(enqueued) == 1
    tasks.run_turn(*enqueued[0][0], **enqueued[0][1])
    tasks.run_turn(*enqueued[0][0], **enqueued[0][1])
    call.refresh_from_db()
    assert call.status == "completed", call.error
    assert "pending_attention" not in call.metadata
    assert call.metadata["attention_continuation"]["state"] == "consumed"
    assert session.structured_calls.count() == 1
    assert len(sdk.calls) == 2
    request = json.dumps(sdk.calls[-1])
    assert "Human attention decision" in request
    assert ("yes" if action == "resolve" else "Skip it") in request


@pytest.mark.django_db
@pytest.mark.parametrize("reserved_state", ["dispatching", "enqueued"])
def test_dead_turn_outbox_reconciles_lost_enqueued_retry(
    read_only_dead_turn, monkeypatch, django_capture_on_commit_callbacks, reserved_state
):
    session, call, _ = read_only_dead_turn
    enqueued = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *args, **kwargs: enqueued.append((args, kwargs)))
    with django_capture_on_commit_callbacks(execute=True):
        tasks.recover_dead_turns()
    call.refresh_from_db()
    outbox = call.metadata["dead_turn_retry_outbox"]
    assert outbox["state"] == "enqueued"
    assert len(enqueued) == 1
    outbox["state"] = reserved_state
    call.save(update_fields=["metadata"])
    assert tasks.recover_dead_turns() == 0  # broker grace period
    outbox["dispatched_at"] = (timezone.now() - timezone.timedelta(minutes=3)).isoformat()
    call.save(update_fields=["metadata"])
    assert tasks.recover_dead_turns() == 1
    call.refresh_from_db()
    assert len(enqueued) == 2
    assert call.metadata["dead_turn_retry_outbox"]["state"] == "enqueued"
    # A spawned child suppresses further broker sends even after grace expires.
    StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user_id=session.user_id,
        status="completed",
        metadata=enqueued[0][1]["dead_turn_retry"],
    )
    call.metadata["dead_turn_retry_outbox"]["dispatched_at"] = outbox["dispatched_at"]
    call.save(update_fields=["metadata"])
    tasks.recover_dead_turns()
    call.refresh_from_db()
    assert call.metadata["dead_turn_retry_outbox"]["state"] == "consumed"
    assert len(enqueued) == 2


@pytest.mark.django_db(transaction=True)
def test_read_only_dead_turn_retry_creates_real_call_with_lineage(cook, kitchen_bot, monkeypatch):  # noqa: F811
    from contextlib import contextmanager

    registry, sdk = kitchen_bot(say("Recovered"))
    bot = registry.get("kitchen")
    full_skillset = bot.skillset

    def read_only_skillset(session, **kwargs):
        skills = full_skillset(session, **kwargs)
        schema = skills.get_tools_schema
        skills.get_tools_schema = lambda adapter: [
            entry for entry in schema(adapter) if entry["name"] == "ergo_skills_list"
        ]
        return skills

    monkeypatch.setattr(bot, "skillset", read_only_skillset)
    monkeypatch.setattr(tasks, "redis_client", lambda: Exists(set()))
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    original = StructuredCall.objects.create(
        kind="chat_reply", session=session, user=cook, request="Read", first_sequence=0
    )
    StructuredCall.objects.filter(pk=original.pk).update(updated_at=timezone.now() - timezone.timedelta(minutes=30))
    enqueued = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *args, **kwargs: enqueued.append((args, kwargs)))
    assert tasks.recover_dead_turns() == 1
    assert len(enqueued) == 1

    @contextmanager
    def lock(*args, **kwargs):
        yield True

    monkeypatch.setattr(tasks, "session_lock", lock)
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    # The actual bot runtime, structured engine and ORM create the retry call.
    tasks.run_turn(*enqueued[0][0], **enqueued[0][1])
    retry = StructuredCall.objects.get(metadata__dead_turn_retry_parent_call_id=str(original.pk))
    assert retry.status == "completed", retry.error
    assert retry.metadata["dead_turn_retry_origin_call_id"] == str(original.pk)
    assert retry.metadata["dead_turn_retry_attempt"] == 1
    tasks.run_turn(*enqueued[0][0], **enqueued[0][1])
    assert len(sdk.calls) == 1
    assert session.structured_calls.count() == 2


@pytest.mark.django_db
def test_session_close_cancels_decision_before_broker_continuation(
    cook,  # noqa: F811
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    from django.db import transaction

    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    item = AttentionInbox.emit(
        subject_type="conversation_session", subject_id=str(session.pk), stage="blocking", title="Wait"
    )
    call = StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user=cook,
        status="awaiting_approval",
        metadata={"pending_attention": {"item_id": str(item.pk)}},
    )
    enqueued = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *args, **kwargs: enqueued.append((args, kwargs)))
    with django_capture_on_commit_callbacks(execute=True), transaction.atomic():
        AttentionInbox.dismiss(item.pk, principal=cook, reason="Done")
        session.status = "completed"
        session.save()
    call.refresh_from_db()
    assert call.status == "completed"
    assert "pending_attention" not in call.metadata
    assert call.metadata["attention_continuation"]["state"] == "cancelled"
    assert not enqueued


@pytest.mark.django_db
def test_attention_resolution_rollback_keeps_suspension(cook, monkeypatch, django_capture_on_commit_callbacks):  # noqa: F811
    from django.db import transaction

    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    item = AttentionInbox.emit(
        subject_type="conversation_session", subject_id=str(session.pk), stage="blocking", title="Wait"
    )
    call = StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user=cook,
        status="awaiting_approval",
        metadata={"pending_attention": {"item_id": str(item.pk)}},
    )
    enqueued = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *args, **kwargs: enqueued.append((args, kwargs)))
    with (
        django_capture_on_commit_callbacks(execute=True),
        pytest.raises(RuntimeError, match="rollback"),
        transaction.atomic(),
    ):
        AttentionInbox.dismiss(item.pk, principal=cook, reason="Done")
        raise RuntimeError("rollback")
    call.refresh_from_db()
    item.refresh_from_db()
    assert item.status == "open"
    assert call.metadata["pending_attention"]["item_id"] == str(item.pk)
    assert not enqueued


@pytest.mark.django_db
def test_attention_continuation_reconciles_broker_failure(cook, monkeypatch, django_capture_on_commit_callbacks):  # noqa: F811
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    item = AttentionInbox.emit(
        subject_type="conversation_session", subject_id=str(session.pk), stage="blocking", title="Wait"
    )
    call = StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user=cook,
        status="awaiting_approval",
        metadata={"pending_attention": {"item_id": str(item.pk)}},
    )
    enqueued = []

    def dispatch(*args, **kwargs):
        enqueued.append((args, kwargs))
        if len(enqueued) == 1:
            raise ConnectionError("broker unavailable")

    monkeypatch.setattr(tasks.run_turn, "delay", dispatch)
    monkeypatch.setattr(tasks, "redis_client", lambda: Exists(set()))
    with django_capture_on_commit_callbacks(execute=True):
        AttentionInbox.dismiss(item.pk, principal=cook, reason="Done")
    call.refresh_from_db()
    assert call.metadata["attention_continuation"]["state"] == "pending"
    with django_capture_on_commit_callbacks(execute=True):
        tasks.recover_dead_turns()
    call.refresh_from_db()
    assert call.metadata["attention_continuation"]["state"] == "enqueued"
    assert len(enqueued) == 2
    with django_capture_on_commit_callbacks(execute=True):
        tasks.recover_dead_turns()
    assert len(enqueued) == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("approval_resumed", [False, True])
def test_attention_decision_before_suspension_persistence(cook, kitchen_bot, monkeypatch, approval_resumed):  # noqa: F811
    from asgiref.sync import async_to_sync

    from ergonaut.apps.bots.tests.fakes import tool_call

    registry, sdk = kitchen_bot(tool_call("ergo_ask_human", {"title": "Choose"}), say("Decision received"))
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    original_emit = AttentionInbox.emit
    enqueued = []
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *args, **kwargs: enqueued.append((args, kwargs)))

    def emit_then_dismiss(*args, **kwargs):
        item = original_emit(*args, **kwargs)
        AttentionInbox.dismiss(item.pk, principal=cook, reason="Already decided")
        return item

    monkeypatch.setattr(AttentionInbox, "emit", emit_then_dismiss)
    bot = registry.get("kitchen")
    if approval_resumed:
        from django_ergo.conversation.structured import _Run

        original_needs_approval = _Run.needs_approval
        monkeypatch.setattr(
            _Run,
            "needs_approval",
            lambda run, name: name == "ergo_ask_human" or original_needs_approval(run, name),
        )
    result = async_to_sync(bot.ask)(session, "Ask first")
    if approval_resumed:
        assert "pending_attention" not in result.call.metadata
        decisions = {item["id"]: True for item in result.call.metadata["pending_approvals"]}
        result = async_to_sync(bot.resume)(session, decisions, call_id=str(result.call.pk))
    assert result.needs_approval  # the decision's continuation is still pending
    assert len(sdk.calls) == 1
    assert len(enqueued) == 1
    call = result.call
    call.refresh_from_db()
    assert call.status == "awaiting_approval"
    assert "pending_attention" not in call.metadata
    assert call.metadata["attention_resolution"]["resolution_payload"]["reason"] == "Already decided"
    tasks.run_turn(*enqueued[0][0], **enqueued[0][1])
    call.refresh_from_db()
    assert call.status == "completed", call.error
    assert len(sdk.calls) == 2


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["resolve", "dismiss"])
@pytest.mark.parametrize("state", ["open", "resolved", "dismissed", "expired"])
@pytest.mark.parametrize("supplied_hash", [None, "", "wrong", "correct"])
def test_attention_api_authorization_precedes_conflicts(client, cook, action, state, supplied_hash):  # noqa: F811
    other = get_user_model().objects.create_user("intruder")
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    item = AttentionInbox.emit(
        subject_type="conversation_session", subject_id=str(session.pk), title="Private", payload_hash="correct"
    )
    if state == "expired":
        item.expires_at = timezone.now() - timezone.timedelta(seconds=1)
    else:
        item.status = state
    item.save()
    client.force_login(other)
    response = client.post(
        f"/api/attention/{item.pk}/{action}",
        data=json.dumps({"payload_hash": supplied_hash}),
        content_type="application/json",
    )
    assert response.status_code == 403, response.content
    item.refresh_from_db()
    assert item.status == ("open" if state == "expired" else state)


@pytest.mark.django_db
@pytest.mark.parametrize("stored_hash", ["", "correct"])
@pytest.mark.parametrize("supplied_hash", [None, "", "wrong", "correct"])
def test_attention_api_requires_locked_hash(client, cook, stored_hash, supplied_hash):  # noqa: F811
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    item = AttentionInbox.emit(
        subject_type="conversation_session",
        subject_id=str(session.pk),
        title="Private",
        payload_hash=stored_hash,
        choices=[{"id": "yes", "label": "Yes"}],
    )
    client.force_login(cook)
    payload = {"payload_hash": supplied_hash, "choice_id": "yes"}
    with CaptureQueriesContext(connection) as queries:
        response = client.post(
            f"/api/attention/{item.pk}/resolve",
            data=json.dumps(payload),
            content_type="application/json",
        )
    item_reads = [
        query["sql"]
        for query in queries
        if query["sql"].startswith("SELECT") and f'"{AttentionItem._meta.db_table}"' in query["sql"]
    ]
    assert len(item_reads) == 1
    assert "FOR UPDATE" in item_reads[0]
    expected = 200 if (supplied_hash or "") == stored_hash else 409
    assert response.status_code == expected, response.content
    item.refresh_from_db()
    assert item.status == ("resolved" if expected == 200 else "open")
    if expected == 200:
        again = client.post(
            f"/api/attention/{item.pk}/resolve",
            data=json.dumps(payload),
            content_type="application/json",
        )
        assert again.status_code == 409


@pytest.mark.django_db
def test_attention_disabled_recovery_does_not_query(monkeypatch, django_assert_num_queries):
    original = tasks.apps.is_installed
    monkeypatch.setattr(
        tasks.apps, "is_installed", lambda name: False if name == "django_ergo.attention" else original(name)
    )
    with django_assert_num_queries(0):
        assert tasks.reconcile_attention_continuations() is None
        assert tasks.reconcile_dead_turn_retries() == 0
        assert tasks.continue_attention("not-a-call") is False
        assert tasks.dispatch_dead_turn_retry("not-a-call") is False
        assert tasks.answer_attention(None, "not-a-call") is None
        assert tasks.attention_waiting("not-a-session") is False


@pytest.mark.django_db(transaction=True)
def test_local_recovery_reconciles_attention_and_dead_retry_without_redis(cook, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ERGONAUT_RUNTIME", "local")
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    tasks._RECOVERY_CURSORS.clear()
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    call = StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user=cook,
        status="awaiting_approval",
        metadata={"attention_continuation": {"state": "pending"}},
    )
    retry_session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    retry = StructuredCall.objects.create(kind="chat_reply", session=retry_session, user=cook, status="failed")
    retry.metadata = {
        "dead_turn_retry_outbox": {
            "state": "pending",
            "origin_call_id": str(retry.pk),
            "parent_call_id": str(retry.pk),
            "session_id": str(retry_session.pk),
            "attempt": 1,
            "prompt": "Try again",
        }
    }
    retry.save(update_fields=["metadata"])
    dispatched = []
    monkeypatch.setattr(tasks, "_dispatch", lambda *args, **kwargs: dispatched.append((args, kwargs)))
    assert tasks.turn_running(session.pk) is False
    assert tasks.recover_dead_turns() == 1
    call.refresh_from_db()
    retry.refresh_from_db()
    assert call.metadata["attention_continuation"]["state"] == "enqueued"
    assert retry.metadata["dead_turn_retry_outbox"]["state"] == "enqueued"
    assert len(dispatched) == 2
    tasks.recover_dead_turns()
    assert len(dispatched) == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("error_type", [RuntimeError, ValueError, LookupError, KeyError, "structured"])
@pytest.mark.parametrize("during_resume", [False, True])
def test_preclaim_attention_failures_are_bounded_and_unblock_session(cook, monkeypatch, error_type, during_resume):  # noqa: F811
    from django_ergo.conversation.structured import StructuredCallError

    if error_type == "structured":
        error_type = StructuredCallError
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    session = ConversationSession.objects.create(user=cook, bot_name="missing-bot")
    call = StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user=cook,
        status="awaiting_approval",
        metadata={"attention_continuation": {"state": "pending", "tracking": "keep"}},
    )

    async def broken_resume(*args, **kwargs):
        raise error_type("cannot load bot")

    def broken_bot(session):
        from types import SimpleNamespace

        if during_resume:
            return SimpleNamespace(resume=broken_resume)
        raise error_type("cannot load bot")

    monkeypatch.setattr(tasks, "loaded_bot", broken_bot)
    enqueued = []
    monkeypatch.setattr(tasks, "_dispatch", lambda *args, **kwargs: enqueued.append((args, kwargs)))
    retryable = error_type is RuntimeError or (during_resume and error_type is not StructuredCallError)
    limit = tasks.ATTENTION_CONTINUATION_MAX_ATTEMPTS if retryable else 1
    for attempt in range(1, limit + 1):
        assert tasks.continue_attention(str(call.pk))
        tasks.answer_attention(session, str(call.pk))
        call.refresh_from_db()
        cont = call.metadata["attention_continuation"]
        assert cont["attempts"] == attempt
        assert cont["tracking"] == "keep"
        assert cont["error"] == f"{error_type.__name__}: {error_type('cannot load bot')}"
    assert call.status == "failed"
    assert call.error == cont["error"]
    assert cont["state"] == "failed"
    enqueued.clear()
    tasks.reconcile_attention_continuations()
    assert enqueued == []
    assert tasks.continue_attention(str(call.pk)) is False
    # Failed continuations no longer trigger queue_inbox_turn's approval guard.
    assert tasks.queue_inbox_turn(str(session.pk)) is True
    assert len(enqueued) == 1


@pytest.mark.django_db(transaction=True)
def test_transient_preclaim_attention_error_preserves_attempts_and_resumes(cook, kitchen_bot, monkeypatch):  # noqa: F811
    from asgiref.sync import async_to_sync

    from ergonaut.apps.bots.tests.fakes import tool_call

    registry, sdk = kitchen_bot(tool_call("ergo_ask_human", {"title": "Wait"}), say("Resumed"))
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    bot = registry.get("kitchen")
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    call = async_to_sync(bot.ask)(session, "Ask").call
    monkeypatch.setattr(tasks, "_dispatch", lambda *args, **kwargs: None)
    item = AttentionItem.objects.get(subject_id=str(session.pk))
    AttentionInbox.resolve(item.pk, principal=cook)

    def unavailable(session):
        raise RuntimeError("temporary failure")

    monkeypatch.setattr(tasks, "loaded_bot", unavailable)
    tasks.answer_attention(session, str(call.pk))
    call.refresh_from_db()
    assert call.metadata["attention_continuation"]["attempts"] == 1
    assert call.metadata["attention_continuation"]["state"] == "pending"

    def broker_down(*args, **kwargs):
        raise ConnectionError("broker down")

    monkeypatch.setattr(tasks, "_dispatch", broker_down)
    assert tasks.continue_attention(str(call.pk))
    call.refresh_from_db()
    assert call.metadata["attention_continuation"]["attempts"] == 1
    assert call.metadata["attention_continuation"]["state"] == "pending"
    monkeypatch.setattr(tasks, "_dispatch", lambda *args, **kwargs: None)
    assert tasks.continue_attention(str(call.pk))
    call.refresh_from_db()
    assert call.metadata["attention_continuation"]["attempts"] == 1
    assert call.metadata["attention_continuation"]["state"] == "enqueued"
    monkeypatch.setattr(tasks, "loaded_bot", lambda session: bot)
    tasks.answer_attention(session, str(call.pk))
    call.refresh_from_db()
    assert call.status == "completed", call.error
    assert call.metadata["attention_continuation"]["state"] == "consumed"
    assert len(sdk.calls) == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("claimed_status", "claimed_state"),
    [
        ("in_progress", "pending"),
        ("in_progress", "consumed"),
        ("awaiting_approval", "consumed"),
        ("awaiting_approval", "cancelled"),
        ("failed", "failed"),
    ],
)
def test_postclaim_attention_error_preserves_terminal_state(cook, monkeypatch, claimed_status, claimed_state):  # noqa: F811
    from types import SimpleNamespace

    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    call = StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user=cook,
        status="awaiting_approval",
        metadata={"attention_continuation": {"state": "pending"}},
    )

    async def claimed_resume(*args, **kwargs):
        await StructuredCall.objects.filter(pk=call.pk).aupdate(
            status=claimed_status,
            metadata={"attention_continuation": {"state": claimed_state}},
        )
        raise RuntimeError("after claim")

    monkeypatch.setattr(tasks, "loaded_bot", lambda session: SimpleNamespace(resume=claimed_resume))
    with pytest.raises(RuntimeError, match="after claim"):
        tasks.answer_attention(session, str(call.pk))
    call.refresh_from_db()
    assert call.status == claimed_status
    assert call.metadata["attention_continuation"] == {"state": claimed_state}


@pytest.mark.django_db(transaction=True)
def test_real_resume_propagates_attention_error_and_stops_reconciliation(cook, kitchen_bot, monkeypatch):  # noqa: F811
    from asgiref.sync import async_to_sync
    from django_ergo.bots import runtime
    from django_ergo.conversation.structured import StructuredCallError

    from ergonaut.apps.bots.tests.fakes import tool_call

    registry, _ = kitchen_bot(tool_call("ergo_ask_human", {"title": "Wait"}), say("Resumed"))
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    bot = registry.get("kitchen")
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    call = async_to_sync(bot.ask)(session, "Ask").call
    monkeypatch.setattr(tasks, "_dispatch", lambda *args, **kwargs: None)
    item = AttentionItem.objects.get(subject_id=str(session.pk))
    AttentionInbox.resolve(item.pk, principal=cook)

    async def reject(*args, **kwargs):
        raise StructuredCallError("pre-claim rejection")

    monkeypatch.setattr(runtime, "resume_structured_call", reject)
    assert async_to_sync(bot.resume)(session, {}, call_id=str(call.pk)).call is None
    with pytest.raises(StructuredCallError, match="pre-claim rejection"):
        async_to_sync(bot.resume)(session, {}, call_id=str(call.pk), raise_on_call_error=True)
    monkeypatch.setattr(tasks, "loaded_bot", lambda session: bot)
    tasks.answer_attention(session, str(call.pk))
    call.refresh_from_db()
    assert call.status == "failed"
    assert call.metadata["attention_continuation"]["state"] == "failed"
    assert "pre-claim rejection" in call.error
    dispatched = []
    monkeypatch.setattr(tasks, "_dispatch", lambda *args, **kwargs: dispatched.append(args))
    tasks.reconcile_attention_continuations()
    assert not dispatched


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("claim", ["status", "state"])
def test_attention_structured_error_after_concurrent_claim_is_ignored(cook, monkeypatch, claim):  # noqa: F811
    from types import SimpleNamespace

    from django_ergo.conversation.structured import StructuredCallError

    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    call = StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user=cook,
        status="awaiting_approval",
        metadata={"attention_continuation": {"state": "enqueued"}},
    )

    async def claimed_resume(*args, **kwargs):
        if claim == "status":
            await StructuredCall.objects.filter(pk=call.pk).aupdate(status="in_progress")
        else:
            await StructuredCall.objects.filter(pk=call.pk).aupdate(
                metadata={"attention_continuation": {"state": "consumed"}}
            )
        raise StructuredCallError("another worker claimed")

    monkeypatch.setattr(tasks, "loaded_bot", lambda session: SimpleNamespace(resume=claimed_resume))
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    tasks.answer_attention(session, str(call.pk))
    call.refresh_from_db()
    assert call.status == ("in_progress" if claim == "status" else "awaiting_approval")
    assert call.metadata["attention_continuation"]["state"] == ("enqueued" if claim == "status" else "consumed")


@pytest.mark.django_db(transaction=True)
def test_attention_silent_resume_is_bounded(cook, monkeypatch):  # noqa: F811
    from types import SimpleNamespace

    from django_ergo.bots.runtime import TurnResult

    session = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    call = StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user=cook,
        status="awaiting_approval",
        metadata={"attention_continuation": {"state": "enqueued"}},
    )

    async def no_claim(*args, **kwargs):
        return TurnResult(session=session)

    monkeypatch.setattr(tasks, "loaded_bot", lambda session: SimpleNamespace(resume=no_claim))
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    for attempt in range(1, tasks.ATTENTION_CONTINUATION_MAX_ATTEMPTS + 1):
        tasks.answer_attention(session, str(call.pk))
        call.refresh_from_db()
        assert call.metadata["attention_continuation"]["attempts"] == attempt
    assert call.status == "failed"
    assert call.metadata["attention_continuation"]["state"] == "failed"
    assert "without claiming" in call.error
