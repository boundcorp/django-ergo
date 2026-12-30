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
from django_ergo.conversation.models import ConversationSession, MessageBlock, SessionMessage, StructuredCall

from ergonaut.apps.bots import tasks
from ergonaut.apps.bots.loading import load_registry
from ergonaut.apps.bots.tests.fakes import fake_registry, say
from ergonaut.apps.bots.tests.test_api import cook  # noqa: F401
from ergonaut.apps.bots.tests.test_dead_turns import Exists
from ergonaut.apps.users.models import ApiKey

SCRIPT = django_ergo.bots.__path__[0] + "/skill_library/ergo-client/scripts/ergonaut_remote.py"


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


def test_ergonaut_api_initializes_without_attention_app():
    import os
    import subprocess
    import sys

    script = """
import os
import pytest  # noqa: F401 - select the isolated test database settings
os.environ['ERGO_TEST_ISOLATED'] = '1'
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
        [sys.executable, "-c", script], env=os.environ.copy(), capture_output=True, text=True, check=False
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
