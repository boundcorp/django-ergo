"""Read-only and privacy contracts; runs under full PostgreSQL or minimal SQLite."""

import json
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import DatabaseError
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from django_ergo.bots.self_health import classify_definition
from django_ergo.observability import build_usage_report
from django_ergo.observability import serialize_usage_report
from django_ergo.observability.usage_report import read_only_transaction

pytestmark = pytest.mark.django_db(transaction=True)


def definition(name="shop", scope="non_personal", private=False, denied=()):
    return SimpleNamespace(
        name=name,
        private=private,
        self_health=SimpleNamespace(
            scope=scope, include_sessions=[], exclude_sessions=list(denied)
        ),
        engine_config={},
    )


@pytest.fixture
def full():
    if not apps.is_installed("django_ergo"):
        pytest.skip("requires legacy conversation models")


@pytest.fixture
def seeded(full):
    from django.contrib.auth import get_user_model

    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import InferenceRequest
    from django_ergo.conversation.models import MessageBlock
    from django_ergo.conversation.models import SessionMessage

    user = get_user_model().objects.create(
        username="SENTINEL_USERNAME", email="SENTINEL_EMAIL@example.invalid"
    )
    sessions = {}
    for name in ("shop", "private", "personal", "unknown", "denied"):
        session = ConversationSession.objects.create(
            user=user,
            bot_name="shop" if name == "denied" else name,
            user_title="SENTINEL_CHAT_TITLE",
            engine_type="openai",
            transport_type="api",
            status="active",
        )
        sessions[name] = session
        InferenceRequest.objects.create(
            session=session,
            bot_name=session.bot_name,
            selector="x",
            pool="x",
            provider="openai",
            model="gpt-4o-test",
            prompt_tokens=10,
            cached_tokens=2,
            output_tokens=4,
            cost_usd="0.0001000000",
            outcome="ok",
            error="SENTINEL_RAW_ERROR",
        )
        message = SessionMessage.objects.create(
            session=session, role="assistant", sequence=1
        )
        MessageBlock.objects.create(
            message=message,
            block_type="text",
            sequence=1,
            text="SENTINEL_MESSAGE_TEXT",
            thinking="SENTINEL_THINKING",
        )
        MessageBlock.objects.create(
            message=message,
            block_type="tool_use",
            sequence=2,
            tool_name="example_tool",
            tool_use_id="call-1",
            tool_input={"secret": "SENTINEL_TOOL_ARGS🦄"},
        )
        MessageBlock.objects.create(
            message=message,
            block_type="tool_result",
            sequence=3,
            tool_result_for="call-1",
            is_error=True,
            tool_result_content="SENTINEL_TOOL_RESULT",
        )
    defs = {
        "shop": definition(denied=[str(sessions["denied"].pk)]),
        "private": definition("private", private=True),
        "personal": definition("personal", scope="personal"),
    }
    return sessions, defs


def test_minimal_and_empty_report():
    with CaptureQueriesContext(connection) as captured:
        report = build_usage_report(bot_definitions={})
    assert report["schema_version"] == 1
    assert report["coverage"] in {"partial", "empty"}
    assert report["window_days"] == 30
    assert report["scope"]["bots_included"] == []
    if not apps.is_installed("django_ergo"):
        assert "InferenceRequest" in report["scope"]["unavailable_modules"]
        assert report["coverage"] == "empty"
    assert not any(
        query["sql"]
        .lstrip()
        .upper()
        .startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER"))
        for query in captured
    )
    if connection.vendor == "postgresql":
        assert any("SET TRANSACTION READ ONLY" in query["sql"] for query in captured)
        assert any("statement_timeout" in query["sql"] for query in captured)


def test_read_only_enforced(full):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL enforcement; SELECT-only fallback tested separately")
    from django.contrib.auth import get_user_model

    with pytest.raises(DatabaseError, match=r"read.only"), read_only_transaction():
        get_user_model().objects.create(username="write-must-fail")
    assert not get_user_model().objects.filter(username="write-must-fail").exists()


def test_privacy_and_null_accounting(seeded):
    from django_ergo.conversation.models import InferenceRequest

    sessions, defs = seeded
    InferenceRequest.objects.create(
        session=sessions["shop"],
        bot_name="shop",
        selector="x",
        pool="x",
        provider="openai",
        model="unknown-usage",
        outcome="error",
    )
    report = build_usage_report(bot_definitions=defs)
    usage = report["llm_usage"]["inference_requests"]
    assert usage["calls"] == 2
    assert usage["input_tokens"] == 10
    assert usage["missing_token_count_rows"] == 1
    assert usage["missing_cost_rows"] == 1
    assert usage["error_rate"] == 0.5
    assert report["scope"]["denied_sessions"] == 1
    excluded = {
        item["bot"]: item["reason"] for item in report["scope"]["excluded_bots"]
    }
    assert excluded == {
        "private": "private_bot",
        "personal": "personal_bot",
        "unknown": "unclassified",
    }
    assert [row["bot_name"] for row in report["bots_efficiency"]["bots"]] == ["shop"]
    assert report["bots_efficiency"]["bots"][0]["turns"] == 1
    tool = report["bots_efficiency"]["tools"][0]
    assert tool["calls"] == tool["failures"] == 1
    assert tool["payload_bytes"]["p95"] > 0
    assert "gpt-4o-test" in report["runtime"]["deprecated_model_flags"]
    assert "SENTINEL" not in serialize_usage_report(report)


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("private", "private_bot"),
        ("personal", "personal_bot"),
        ("unknown", "unclassified"),
    ],
)
def test_requested_excluded_bot_has_no_metrics(seeded, name, reason):
    _, defs = seeded
    report = build_usage_report(bot=name, bot_definitions=defs)
    assert report["scope"]["requested_bot_excluded"] is True
    assert {"bot": name, "reason": reason} in report["scope"]["excluded_bots"]
    assert report["scope"]["bots_included"] == []
    assert report["llm_usage"]["inference_requests"]["calls"] == 0
    assert report["bots_efficiency"]["bots"] == []


def test_nonbot_inference_and_window_filter(seeded):
    from django_ergo.conversation.models import InferenceRequest

    _, defs = seeded
    standalone = InferenceRequest.objects.create(
        bot_name="",
        selector="x",
        pool="x",
        provider="openai",
        model="standalone",
        outcome="not_sent",
    )
    old = InferenceRequest.objects.create(
        bot_name="", selector="x", pool="x", provider="openai", model="too-old"
    )
    InferenceRequest.objects.filter(pk=old.pk).update(
        created_at=timezone.now() - timedelta(days=40)
    )
    report = build_usage_report(bot_definitions={})
    usage = report["llm_usage"]["inference_requests"]
    assert usage["calls"] == 1
    assert usage["denial_rows"] == 1
    assert usage["groups"][0]["model"] == standalone.model
    assert (
        build_usage_report(bot="shop", bot_definitions=defs)["llm_usage"][
            "inference_requests"
        ]["calls"]
        == 1
    )


def test_max_bytes_and_deterministic_trimming():
    defs = {f"bot-{i:04d}-" + "x" * 100: definition() for i in range(100)}
    report = build_usage_report(bot_definitions=defs, max_bytes=4096)
    payload = serialize_usage_report(report)
    assert len(payload.encode()) + 1 <= 4096
    assert json.loads(payload)["truncated"] is True
    assert report["truncation_notes"]
    assert report["coverage"] == "partial"
    report = build_usage_report(bot_definitions=defs, max_bytes=1, bot="y" * 10000)
    assert len(serialize_usage_report(report).encode()) + 1 <= 4096


def test_missing_tables_are_explicit(monkeypatch):
    monkeypatch.setattr(connection.introspection, "table_names", list)
    report = build_usage_report(bot_definitions={})
    assert "InferenceRequest" in report["scope"]["unavailable_modules"]
    assert report["coverage"] == "empty"
    assert report["bots_efficiency"] == {}


def test_no_bot_registry_or_sync_calls(full, tmp_path, monkeypatch):
    from django_ergo.bots import registry

    def forbidden(*args, **kwargs):
        pytest.fail("report loaded runtime bots or synchronized chats")

    monkeypatch.setattr(registry.BotRegistry, "load", forbidden)
    monkeypatch.setattr(registry.BotRegistry, "add", forbidden)
    monkeypatch.setattr(registry, "_sync_permanent_chats", forbidden)
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "bot.yaml").write_text(
        "name: shop\nself_health: {scope: non_personal}\npermanent_chats: ['"
        + str(uuid4())
        + "']\nplugins: [nonexistent_plugin]\n"
    )
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "bot.yaml").write_text("name: [invalid yaml")
    report = build_usage_report(bots_dirs=[tmp_path])
    assert report["scope"]["bots_included"] == ["shop"]
    assert report["scope"]["definition_load_failures"] == 1


def test_manifest_and_env_discovery(full, tmp_path, monkeypatch):
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "bot.yaml").write_text("name: shop\nself_health: {scope: non_personal}\n")
    (tmp_path / "ergonaut.yaml").write_text(
        "bots: [shop]\npeople: {SENTINEL_USER: {email: SENTINEL_EMAIL}}\n"
    )
    monkeypatch.setenv("ERGONAUT_BOTS", str(tmp_path))
    with override_settings(ERGO_BOTS_DIRS=None):
        report = build_usage_report()
    assert report["scope"]["bots_included"] == ["shop"]
    assert "SENTINEL" not in serialize_usage_report(report)


def test_cli(full, seeded, tmp_path):
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "bot.yaml").write_text("name: shop\nself_health: {scope: non_personal}\n")
    with override_settings(ERGO_BOTS_DIRS=[tmp_path]):
        output = StringIO()
        call_command(
            "ergo_usage_report",
            "--days",
            "7",
            "--json",
            "--max-bytes",
            "4096",
            stdout=output,
        )
        report = json.loads(output.getvalue())
        assert report["window_days"] == 7
        assert len(output.getvalue().encode()) <= 4096
        output = StringIO()
        call_command("ergo_usage_report", "--days", "7", stdout=output)
        assert "Ergo usage: 7 days" in output.getvalue()
        assert "SENTINEL" not in output.getvalue()
        output = StringIO()
        call_command("ergo_usage_report", "--max-bytes", "4096", stdout=output)
        assert "Ergo usage" in output.getvalue()


def test_classification_precedence():
    sid = str(uuid4())
    declared = definition(denied=[sid])
    declared.private = True
    assert classify_definition(declared, sid) == (False, "private_bot")
    declared.private = False
    assert classify_definition(declared, sid) == (False, "denied_session")
    declared.self_health.exclude_sessions = []
    declared.self_health.scope = "personal"
    declared.self_health.include_sessions = [sid]
    assert classify_definition(declared, sid) == (False, "personal_bot")
    declared.self_health.scope = "non_personal"
    assert classify_definition(declared, sid) == (True, "bot_non_personal")
    declared.self_health.scope = ""
    assert classify_definition(declared, sid) == (True, "session_allowed")
    assert classify_definition(declared) == (False, "unclassified")


def test_unclassified_session_allowlist_does_not_grant_bot_scope(seeded):
    sessions, defs = seeded
    defs["unknown"] = definition("unknown", scope="")
    defs["unknown"].self_health.include_sessions = [str(sessions["unknown"].pk)]
    report = build_usage_report(bot_definitions=defs)
    assert "unknown" not in report["scope"]["bots_included"]
    assert report["llm_usage"]["inference_requests"]["calls"] == 1


def test_minimal_cli_and_optional_dependency_resilience(monkeypatch):
    if apps.is_installed("django_ergo"):
        pytest.skip("standalone knowledge contract")
    import builtins

    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name.split(".")[0] in {
            "yaml",
            "pgvector",
            "psycopg",
            "psycopg2",
            "openai",
            "anthropic",
            "httpx",
        }:
            pytest.fail(f"optional dependency imported: {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    output = StringIO()
    call_command("ergo_usage_report", "--json", stdout=output)
    assert json.loads(output.getvalue())["coverage"] == "empty"
    output = StringIO()
    call_command("ergo_usage_report", stdout=output)
    assert "Ergo usage" in output.getvalue()


def test_native_events_and_telemetry_privacy(seeded):
    from django_ergo.attention.models import AttentionItem
    from django_ergo.conversation.models import AgentRunSession
    from django_ergo.conversation.models import AgentSession
    from django_ergo.conversation.models import AgentUsageEvent
    from django_ergo.conversation.models import ConversationCompaction
    from django_ergo.conversation.models import RouteDecision
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.models import Worker
    from django_ergo.decisions.models import DecisionCall

    sessions, defs = seeded
    for name in ("shop", "private", "personal", "unknown", "denied"):
        session = sessions[name]
        worker = Worker.objects.create(
            session=session,
            bot_name=session.bot_name,
            title="SENTINEL_WORKER_TITLE",
            function="test",
            status="failed",
            args={"secret": "SENTINEL_WORKER_ARGS"},
            error="SENTINEL_WORKER_ERROR",
        )
        DecisionCall.objects.create(
            kind="preturn_decision_router",
            rubric_hash="test",
            model="router-model",
            ok=False,
            error_code="provider",
            error_message="SENTINEL_ROUTER_ERROR",
            metadata={
                "bot": session.bot_name,
                "session_id": str(session.pk),
                "secret": "SENTINEL_ROUTER_METADATA",
            },
        )
        native = AgentSession.objects.create(
            owner=session.user,
            cli="codex",
            host_namespace="test",
            native_session_id=name,
        )
        run = AgentRunSession.objects.create(
            session=native, worker=worker, launch_key=name, segment_key=name
        )
        AgentUsageEvent.objects.create(
            session=native,
            run_session=run,
            source_event_key=name,
            occurred_at=timezone.now(),
            input_tokens=12,
            output_tokens=None,
            provider="openai",
            model="test-agent",
            requests=1,
        )
        call = StructuredCall.objects.create(
            session=session,
            kind="compaction",
            status="failed",
            engine_type="openai",
            error_category="provider",
            error="SENTINEL_COMPACTION_ERROR",
            request="SENTINEL_COMPACTION_REQUEST",
        )
        ConversationCompaction.objects.create(
            session=session,
            mode="context_size",
            from_sequence=1,
            upto_sequence=2,
            summary="SENTINEL_SUMMARY",
            reason="SENTINEL_COMPACTION_REASON",
            structured_call=call,
        )
        RouteDecision.objects.create(
            session=session,
            bot_name=session.bot_name,
            consumer="chat",
            outcome="refused",
            code="budget",
            reason="SENTINEL_ROUTING_REASON",
        )
        AttentionItem.objects.create(
            subject_type="conversation_session",
            subject_id=str(session.pk),
            scope=f"bot:{session.bot_name}",
            title="SENTINEL_ATTENTION_TITLE",
            summary="SENTINEL_ATTENTION_SUMMARY",
            status="open",
            expires_at=timezone.now() - timedelta(seconds=1),
        )
    report = build_usage_report(bot_definitions=defs)
    native = report["llm_usage"]["agent_usage_events"]
    assert native["calls"] == 1
    assert native["input_tokens"] == 12
    assert native["missing_token_count_rows"] == 1
    assert native["missing_cost_rows"] == 1
    assert report["attention_and_reliability"]["attention_items"]["expired"] == 1
    assert report["attention_and_reliability"]["attention_items"]["open"] == 0
    assert report["bots_efficiency"]["compaction_attempts"][0]["calls"] == 1
    assert report["bots_efficiency"]["router"][0]["calls"] == 1
    assert (
        report["bots_efficiency"]["preturn_decision_router"]["groups"][0]["calls"] == 1
    )
    assert "SENTINEL" not in serialize_usage_report(report)
    AgentUsageEvent.objects.filter(
        run_session__worker__session=sessions["shop"]
    ).update(requests=None)
    missing = build_usage_report(bot_definitions=defs)["llm_usage"][
        "agent_usage_events"
    ]
    assert missing["calls"] is None
    assert missing["missing_request_count_rows"] == 1
    assert missing["event_rows"] == 1


def test_duplicate_declarations_fail_closed(full, tmp_path):
    for folder_name in ("first", "second", "third"):
        folder = tmp_path / folder_name
        folder.mkdir()
        (folder / "bot.yaml").write_text(
            "name: duplicate\nself_health: {scope: non_personal}\n"
        )
    report = build_usage_report(bots_dirs=[tmp_path])
    assert report["scope"]["bots_included"] == []
    assert report["scope"]["definition_load_failures"] == 2


def test_inference_without_session_tables_remains_visible(seeded, monkeypatch):
    from django_ergo.conversation.models import InferenceRequest

    InferenceRequest.objects.create(
        bot_name="", selector="x", pool="x", provider="openai", model="standalone"
    )
    monkeypatch.setattr(
        connection.introspection,
        "table_names",
        lambda: [InferenceRequest._meta.db_table],
    )
    report = build_usage_report(bot_definitions={})
    assert "ConversationSession" in report["scope"]["unavailable_modules"]
    assert report["llm_usage"]["inference_requests"]["calls"] == 1


def test_provider_defaults_are_model_only(full, tmp_path):
    (tmp_path / "providers.yaml").write_text(
        "default: google/gemini-2.5-flash\ncompaction: anthropic/claude-3-5-sonnet\nproviders: {secret: {api_key: SENTINEL_PROVIDER_SECRET}}\n"
    )
    with override_settings(DJANGO_ERGO={"OPENAI_API_KEY": "SENTINEL_SETTINGS_SECRET"}):
        report = build_usage_report(bot_definitions={}, bots_dirs=[tmp_path])
    assert "google/gemini-2.5-flash" in report["runtime"]["deprecated_model_flags"]
    assert "anthropic/claude-3-5-sonnet" in report["runtime"]["deprecated_model_flags"]
    assert "SENTINEL" not in serialize_usage_report(report)


def test_partially_migrated_join_tables(seeded, monkeypatch):
    tables = set(connection.introspection.table_names())
    absent = {"SessionMessage", "AgentRunSession", "StructuredCall", "RecurringWake"}
    for name in absent:
        tables.discard(apps.get_model("django_ergo", name)._meta.db_table)
    monkeypatch.setattr(connection.introspection, "table_names", lambda: sorted(tables))
    _, defs = seeded
    report = build_usage_report(bot_definitions=defs)
    assert "MessageBlock" in report["scope"]["unavailable_modules"]
    assert "AgentUsageEvent" in report["scope"]["unavailable_modules"]
    assert "ConversationCompaction" in report["scope"]["unavailable_modules"]
    assert report["bots_efficiency"]["bots"][0]["turns"] is None
    assert report["llm_usage"]["inference_requests"]["calls"] == 1


def test_ranked_groups_are_capped_with_complete_totals(full):
    from django_ergo.conversation.models import InferenceRequest

    InferenceRequest.objects.bulk_create(
        [
            InferenceRequest(
                bot_name="",
                selector="x",
                pool="x",
                provider="openai",
                model=f"gpt-4o-{i:03d}",
            )
            for i in range(35)
        ]
    )
    report = build_usage_report(bot_definitions={})
    usage = report["llm_usage"]["inference_requests"]
    assert usage["calls"] == 35
    assert usage["missing_token_count_rows"] == 35
    assert len(usage["groups"]) == 25
    assert usage["groups"][0]["model"] == "gpt-4o-000"
    assert report["truncated"] is True
    assert any("top 25" in note for note in report["truncation_notes"])


def test_tool_metrics_are_scoped_deduplicated_and_bounded(seeded, monkeypatch):
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import MessageBlock
    from django_ergo.conversation.models import SessionMessage
    from django_ergo.observability import usage_report

    sessions, defs = seeded
    monkeypatch.setattr(usage_report, "TOOL_SIZE_SAMPLE_CAP", 2)
    message = SessionMessage.objects.get(session=sessions["shop"])
    other = ConversationSession.objects.create(
        user=sessions["shop"].user,
        bot_name="shop",
        engine_type="openai",
        transport_type="api",
        status="active",
    )
    other_message = SessionMessage.objects.create(
        session=other, role="assistant", sequence=1
    )
    now = timezone.now()

    def block(msg, sequence, kind, **kwargs):
        item = MessageBlock.objects.create(
            message=msg, sequence=sequence, block_type=kind, **kwargs
        )
        MessageBlock.objects.filter(pk=item.pk).update(
            created_at=now + timedelta(seconds=sequence - 100)
        )
        return item

    # Duplicate identifiers in one session must not multiply matching results.
    block(
        message,
        4,
        "tool_use",
        tool_name="other",
        tool_use_id="same",
        tool_input={"x": "old and longer"},
    )
    block(
        message,
        5,
        "tool_use",
        tool_name="other",
        tool_use_id="same",
        tool_input={"x": "a"},
    )
    block(
        message,
        6,
        "tool_use",
        tool_name="other",
        tool_use_id="same",
        tool_input={"x": "bb"},
    )
    block(
        message,
        7,
        "tool_result",
        tool_result_for="same",
        is_error=True,
        tool_result_content="old and longer",
    )
    block(message, 8, "tool_result", tool_result_for="same", tool_result_content="a")
    block(message, 9, "tool_result", tool_result_for="same", tool_result_content="bb")
    # Same identifier in another session cannot match this tool's results.
    block(other_message, 1, "tool_result", tool_result_for="same", is_error=True)
    for name in ("private", "personal", "denied"):
        msg = SessionMessage.objects.get(session=sessions[name])
        block(msg, 4, "tool_use", tool_name="other", tool_use_id="same")
        block(msg, 5, "tool_result", tool_result_for="same", is_error=True)
    with CaptureQueriesContext(connection) as captured:
        report = build_usage_report(bot_definitions=defs)
    initial_count = len(captured)
    tools = {row["tool_name"]: row for row in report["bots_efficiency"]["tools"]}
    assert tools["example_tool"]["result_blocks"] == 1
    assert tools["other"]["result_blocks"] == 3
    assert tools["other"]["failures"] == 1
    assert tools["other"]["failure_rate"] == 1 / 3
    assert tools["other"]["payload_bytes"]["p95"] < len('{"x": "old and longer"}')
    assert tools["other"]["result_payload_bytes"]["p95"] < len('"old and longer"')
    assert (
        sum("most recent 2 rows only" in note for note in report["truncation_notes"])
        >= 2
    )
    for i in range(10):
        block(message, 20 + i, "tool_use", tool_name=f"tool-{i}", tool_use_id=f"id-{i}")
    with CaptureQueriesContext(connection) as captured:
        build_usage_report(bot_definitions=defs)
    assert len(captured) == initial_count


def test_latency_samples_most_recent_and_bare_gpt4o(seeded, monkeypatch):
    from django_ergo.conversation.models import InferenceRequest
    from django_ergo.observability import usage_report

    sessions, defs = seeded
    monkeypatch.setattr(usage_report, "SAMPLE_CAP", 2)
    existing = InferenceRequest.objects.get(session=sessions["shop"])
    existing.delete()
    now = timezone.now()
    for i, duration in enumerate((100, 2, 4)):
        request = InferenceRequest.objects.create(
            session=sessions["shop"],
            bot_name="shop",
            selector="x",
            pool="x",
            provider="openai",
            model="gpt-4o",
            outcome="ok",
        )
        created = now - timedelta(minutes=3 - i)
        InferenceRequest.objects.filter(pk=request.pk).update(
            created_at=created, finished_at=created + timedelta(seconds=duration)
        )
    report = build_usage_report(bot_definitions=defs)
    assert report["llm_usage"]["inference_requests"]["latency_ms"]["p95"] == 4000
    assert "gpt-4o" in report["runtime"]["deprecated_model_flags"]
