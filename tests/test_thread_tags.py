"""Open key-value thread tagging, filtering, tools, and Orca derivation."""

from __future__ import annotations

import json
import subprocess

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.contrib.postgres.indexes import GinIndex
from django.db import IntegrityError
from django.db import connection

from django_ergo.bots import orchestrator
from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.definition import BotDefinitionError
from django_ergo.bots.registry import BotRegistry
from django_ergo.bots.tags import MAX_TAGS_PER_THREAD
from django_ergo.bots.tags import VALUE_MAX
from django_ergo.bots.tags import TagError
from django_ergo.bots.tags import derive_project_tag
from django_ergo.bots.tags import filter_sessions
from django_ergo.bots.tags import parse_tag
from django_ergo.bots.tags import parse_tag_filter
from django_ergo.bots.tags import set_tags
from django_ergo.bots.tags import slugify_tag_value
from django_ergo.bots.tags import tag_hints_for
from django_ergo.bots.tags import update_tags
from django_ergo.bots.tags import validate_key
from django_ergo.bots.tools import ToolContext
from django_ergo.bots.workers import WorkerContext
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import ThreadTag
from django_ergo.conversation.models import Worker
from django_ergo.conversation.tool_dispatch import ToolError
from tests.test_bots import write_bot
from tests.test_conversation_structured import claude_engine

pytestmark = pytest.mark.django_db(transaction=True)
User = get_user_model()


def _make_session(user, bot_name="helper", title="Demo thread", **kwargs):
    return ConversationSession.objects.create(
        user=user,
        bot_name=bot_name,
        engine_type="claude",
        transport_type="api",
        status=kwargs.pop("status", "active"),
        metadata=kwargs.pop("metadata", {"bot_role": "thread", "title": title}),
        **kwargs,
    )


def test_model_gin_index_and_partial_unique_constraint():
    indexes = ConversationSession._meta.indexes
    assert any(
        isinstance(idx, GinIndex) and list(idx.fields) == ["tags"] for idx in indexes
    )
    user = User.objects.create_user(username="tag-model-user")
    session = _make_session(user)
    ThreadTag.objects.create(session=session, key="kind", value="fix", source="user")
    with pytest.raises(IntegrityError):
        ThreadTag.objects.create(
            session=session, key="kind", value="fix", source="agent"
        )
    # Removed rows do not block re-adding the same (session, key, value).
    ThreadTag.objects.filter(session=session, key="kind", value="fix").delete()
    row = ThreadTag.objects.create(
        session=session,
        key="kind",
        value="fix",
        source="user",
        removed_at="2026-01-01T00:00:00Z",
    )
    live = ThreadTag.objects.create(
        session=session, key="kind", value="fix", source="user"
    )
    assert row.pk != live.pk


def test_validation_key_value_and_max_tags_limit():
    assert parse_tag("project:storytime") == ("project", "storytime")
    assert parse_tag("urgent") == ("urgent", "")
    assert parse_tag("repo:boundcorp/django-ergo") == (
        "repo",
        "boundcorp/django-ergo",
    )
    assert parse_tag("a.b_c-1:v1.2") == ("a.b_c-1", "v1.2")

    for bad in [
        "",
        "   ",
        "BadKey:val",
        "-bad:val",
        "_bad:val",
        ".bad:val",
        "a" * 65 + ":val",
        "foo\n:bar",
        "project:",
        "project:has space",
        "project:a,b",
        "project:a*b",
        "project:bad\x00ctrl",
        f"project:{'x' * (VALUE_MAX + 1)}",
    ]:
        with pytest.raises(TagError):
            parse_tag(bad)

    for bad_key in ["foo\n", "foo\r\n", "\nfoo"]:
        with pytest.raises(TagError):
            validate_key(bad_key)

    user = User.objects.create_user(username="tag-limit-user")
    session = _make_session(user)
    too_many = [f"k{i}:v{i}" for i in range(MAX_TAGS_PER_THREAD + 1)]
    with pytest.raises(TagError, match=str(MAX_TAGS_PER_THREAD)):
        set_tags(session, add=too_many, source="user")
    session.refresh_from_db()
    assert session.tags == []
    assert ThreadTag.objects.filter(session=session).count() == 0

    exact_max = [f"k{i}:v{i}" for i in range(MAX_TAGS_PER_THREAD)]
    tags = set_tags(session, add=exact_max, source="user")
    assert len(tags) == MAX_TAGS_PER_THREAD
    # Replacing one tag at the cap succeeds because final active count <= MAX.
    tags = set_tags(session, remove=["k0:v0"], add=["extra:ok"], source="user")
    assert len(tags) == MAX_TAGS_PER_THREAD
    assert "extra:ok" in tags
    assert "k0:v0" not in tags


def test_set_tags_precedence_history_and_preserves_updated_at():
    user = User.objects.create_user(username="tag-prec-user")
    session = _make_session(user)
    before_updated = session.updated_at

    tags = set_tags(
        session,
        add=["project:storytime", "topic:auth", "topic:db", "urgent"],
        source="user",
        actor="lee",
        reason="initial triage",
    )
    assert tags == ["project:storytime", "topic:auth", "topic:db", "urgent"]
    session.refresh_from_db()
    assert session.tags == tags
    assert session.updated_at == before_updated

    # Stale full save() must not wipe tags.
    stale = ConversationSession.objects.get(pk=session.pk)
    stale.tags = []
    stale.save()
    session.refresh_from_db()
    assert session.tags == tags

    # Derived and agent cannot remove user tags.
    with pytest.raises(TagError, match="cannot remove"):
        set_tags(session, remove=["urgent"], source="derived")
    with pytest.raises(TagError, match="cannot remove"):
        set_tags(session, remove=["project:storytime"], source="agent")

    # Adding same tag with lower source keeps higher source untouched.
    set_tags(session, add=["urgent"], source="agent", actor="helper")
    assert (
        ThreadTag.objects.get(
            session=session, key="urgent", removed_at__isnull=True
        ).source
        == "user"
    )

    # Derived -> agent -> user upgrade path.
    set_tags(session, add=["env:staging"], source="derived", actor="orca")
    set_tags(session, add=["env:staging"], source="agent", actor="helper")
    assert (
        ThreadTag.objects.get(
            session=session, key="env", value="staging", removed_at__isnull=True
        ).source
        == "agent"
    )
    # Derived cannot remove agent tag.
    with pytest.raises(TagError, match="cannot remove"):
        set_tags(session, remove=["env:staging"], source="derived")

    # User upgrades agent tag and can remove anything.
    update_tags(session, add=["env:staging"], source="user", actor="lee")
    assert (
        ThreadTag.objects.get(
            session=session, key="env", value="staging", removed_at__isnull=True
        ).source
        == "user"
    )
    set_tags(session, remove=["env:staging"], source="user", actor="lee")
    removed = ThreadTag.objects.get(
        session=session, key="env", value="staging", removed_at__isnull=False
    )
    assert removed.removed_by == "lee"

    # Replace mode respects precedence for lower sources and succeeds for user.
    set_tags(session, add=["agent_only:yes"], source="agent")
    with pytest.raises(TagError, match="cannot remove"):
        set_tags(session, add=["agent_only:yes"], replace=True, source="agent")
    final = set_tags(session, add=["project:pds"], replace=True, source="user")
    assert final == ["project:pds"]


def test_bot_yaml_hints_open_by_default_and_opt_in_strict(tmp_path):
    open_bot = BotDefinition.from_dict(
        {
            "name": "open_bot",
            "tags": {
                "keys": {
                    "kind": {
                        "description": "Work type",
                        "exclusive": True,
                        "values": {"fix": "Bug fix", "feature": "New feature"},
                    },
                    "urgent": {"description": "Urgent work"},
                }
            },
        }
    )
    assert open_bot.tags.strict is False
    user = User.objects.create_user(username="tag-hints-user")
    session = _make_session(user, bot_name="open_bot")
    # Open by default: ad-hoc keys and values are allowed!
    tags = set_tags(
        session,
        add=["kind:fix", "custom:anything"],
        source="user",
        hints=open_bot.tags,
    )
    assert tags == ["custom:anything", "kind:fix"]
    # Exclusive key from hints keeps one active value.
    tags = set_tags(session, add=["kind:feature"], source="user", hints=open_bot.tags)
    assert tags == ["custom:anything", "kind:feature"]

    strict_bot = BotDefinition.from_dict(
        {
            "name": "strict_bot",
            "tags": {
                "strict": True,
                "keys": {
                    "kind": {"values": ["fix", "ops"]},
                    "note": {"open": True},
                },
            },
        }
    )
    with pytest.raises(TagError, match="strict"):
        set_tags(session, add=["unknown:x"], source="user", hints=strict_bot.tags)
    with pytest.raises(TagError, match="strict"):
        set_tags(session, add=["kind:other"], source="user", hints=strict_bot.tags)
    # Key marked open: true inside strict mode accepts arbitrary values.
    set_tags(
        session,
        add=["kind:ops", "note:freeform"],
        replace=True,
        source="user",
        hints=strict_bot.tags,
    )
    assert session.tags == ["kind:ops", "note:freeform"]

    with pytest.raises(BotDefinitionError, match="Unknown tags keys"):
        BotDefinition.from_dict({"name": "bad", "tags": {"bogus": True}})

    # Registry + bot hints merge cleanly.
    bot_dir = write_bot(
        tmp_path,
        "name: merged\ntags:\n  keys:\n    kind: {values: [fix]}\n",
        name="merged",
    )
    registry = BotRegistry()
    from django_ergo.bots.tags import parse_tag_hints

    registry.tag_hints = parse_tag_hints(
        {"keys": {"project": {"description": "Project"}}}
    )
    bot = registry.load(bot_dir, engine_factory=claude_engine)
    merged = tag_hints_for(bot)
    assert [k.key for k in merged.keys] == ["project", "kind"]


def test_filter_grammar_exact_bare_wildcard_negation_or_and_malformed():
    user = User.objects.create_user(username="tag-filter-user")
    s1 = _make_session(user, title="s1")
    s2 = _make_session(user, title="s2")
    s3 = _make_session(user, title="s3")
    s4 = _make_session(user, title="s4")
    s5 = _make_session(user, title="s5")

    set_tags(s1, add=["project:storytime", "kind:fix", "urgent"], source="user")
    set_tags(s2, add=["project:pds", "kind:ops", "env:prod"], source="user")
    set_tags(s3, add=["project", "kind:test", "env:prod"], source="user")
    set_tags(s4, add=["my_key:val"], source="user")
    set_tags(s5, add=["kind:ops", "kind:test"], source="user")

    qs = ConversationSession.objects.filter(user=user)
    assert set(filter_sessions(qs, "project:storytime")) == {s1}
    assert set(filter_sessions(qs, "urgent")) == {s1}
    assert set(filter_sessions(qs, "project:*")) == {s1, s2, s3}
    # Underscore key wildcard must not falsely match other keys.
    assert set(filter_sessions(qs, "my_key:*")) == {s4}
    assert set(filter_sessions(qs, "-project:*")) == {s4, s5}
    assert set(filter_sessions(qs, "-kind:ops")) == {s1, s3, s4}
    assert set(filter_sessions(qs, "project:storytime,project:pds")) == {s1, s2}
    # Comma strictly means OR over individually evaluated atoms:
    # -kind:ops,-kind:test matches sessions missing kind:ops OR missing kind:test.
    assert set(filter_sessions(qs, "-kind:ops,-kind:test")) == {s1, s2, s3, s4}
    # Repeated terms are ANDed, so ["-kind:ops", "-kind:test"] excludes both.
    assert set(filter_sessions(qs, ["-kind:ops", "-kind:test"])) == {s1, s4}
    # Mixed positive + negative comma OR: kind:ops OR not env:prod.
    assert set(filter_sessions(qs, "kind:ops,-env:prod")) == {s1, s2, s4, s5}
    assert set(filter_sessions(qs, ["project:*", "-kind:ops"])) == {s1, s3}
    assert set(filter_sessions(qs, ["project:storytime,project:pds", "-kind:ops"])) == {
        s1
    }

    # Verify exact lookup SQL uses GIN-indexed @> / && operators.
    exact_sql = str(filter_sessions(qs, "project:storytime").query)
    assert "@>" in exact_sql
    or_sql = str(filter_sessions(qs, "project:storytime,project:pds").query)
    assert "&&" in or_sql

    for bad in [
        "",
        "  ",
        "-",
        "*",
        "project:",
        "project:foo*",
        "a,,b",
        ",a",
        "a,",
        "BadKey:val",
        "- project:a",
    ]:
        with pytest.raises(TagError):
            parse_tag_filter(bad)
    with pytest.raises(TagError):
        filter_sessions(qs, ["project:storytime", "bad:"])


def test_orchestrator_tools_and_portfolio_status(tmp_path):
    parent = write_bot(tmp_path, "name: hub\n", name="hub")
    write_bot(parent, "name: dev\n", name="dev")
    write_bot(parent, "name: vault\nprivate: true\n", name="vault")
    registry = BotRegistry.discover(parent, engine_factory=claude_engine)
    user = User.objects.create_user(username="tag-orch-user")

    hub = registry.get("hub")
    dev = registry.get("dev")
    vault = registry.get("vault")
    hub_root = async_to_sync(hub.root_session)(user)
    t1 = async_to_sync(dev.create_session)(user, title="Storytime fix")
    t2 = async_to_sync(dev.create_session)(user, title="PDS ops")
    t_priv = async_to_sync(vault.create_session)(user, title="Secret")

    set_tags(t1, add=["project:storytime", "kind:fix"], source="user")
    set_tags(t2, add=["project:pds", "kind:ops"], source="derived")
    set_tags(t_priv, add=["project:storytime"], source="user")

    ctx = ToolContext(bot=hub, session=hub_root, user=user)
    kit = orchestrator.orchestrator_toolkit(ctx)
    assert "ergo_thread_tag" in kit.tools

    rows = orchestrator.ergo_thread_list(ctx, bot="dev", tags=["project:storytime"])
    assert [r["id"] for r in rows] == [str(t1.id)]
    assert rows[0]["tags"] == ["kind:fix", "project:storytime"]

    with pytest.raises(ToolError, match="Malformed"):
        orchestrator.ergo_thread_list(ctx, bot="dev", tags="project:")

    snap = orchestrator.ergo_portfolio_status(ctx, tags=["project:*", "-kind:ops"])
    assert [r["session_id"] for r in snap["threads"]] == [str(t1.id)]
    assert snap["threads"][0]["tags"] == ["kind:fix", "project:storytime"]
    # Private bot thread is never exposed.
    assert str(t_priv.id) not in json.dumps(snap)

    # ergo_thread_tag writes as source='agent' and cannot override user tags.
    tagged = orchestrator.ergo_thread_tag(
        ctx,
        bot="dev",
        thread_id=str(t2.id),
        add=["priority:high"],
        remove=["kind:ops"],
        reason="triaged",
    )
    assert tagged["tags"] == ["priority:high", "project:pds"]

    with pytest.raises(ToolError, match="cannot remove"):
        orchestrator.ergo_thread_tag(
            ctx, bot="dev", thread_id=str(t1.id), remove=["kind:fix"]
        )

    # Private thread cannot be tagged from hub.
    with pytest.raises(ToolError):
        orchestrator.ergo_thread_tag(
            ctx, bot="vault", thread_id=str(t_priv.id), add=["kind:fix"]
        )


def test_orca_project_auto_derivation_and_non_override(tmp_path, monkeypatch):
    from django_ergo.plugins.orca import OrcaPlugin

    bot_dir = write_bot(
        tmp_path,
        "name: devbox\nplugins:\n  - name: orca\n",
        name="devbox",
    )
    registry = BotRegistry()
    bot = registry.load(bot_dir, engine_factory=claude_engine)
    plugin = bot.plugin("orca")
    assert isinstance(plugin, OrcaPlugin)

    user = User.objects.create_user(username="tag-orca-user")
    session = _make_session(user, bot_name="devbox", title="Orca worker")
    worker = Worker.objects.create(
        session=session,
        function="agent:orca",
        args={"handle": {"path": str(tmp_path)}},
        state={"agent": "codex", "worktree": str(tmp_path)},
    )
    payload = {
        "project": {
            "name": "Storytime App",
            "remote": "github.com/boundcorp/storytime",
            "confidence": "remote",
        },
        "models": {
            "gpt-6-codex": {
                "input": 10,
                "output": 5,
                "requests": 1,
            }
        },
    }
    monkeypatch.setattr(
        "django_ergo.plugins.orca.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps(payload), stderr=""
        ),
    )

    assert slugify_tag_value("Storytime App") == "storytime-app"
    plugin.scan_usage(WorkerContext(bot, worker), settled=True)
    session.refresh_from_db()
    assert session.tags == ["project:storytime-app"]
    row = ThreadTag.objects.get(session=session, key="project", removed_at__isnull=True)
    assert row.source == "derived"

    # Re-scanning a different repo replaces stale derived project tag.
    payload["project"]["name"] = "django-ergo"
    plugin.scan_usage(WorkerContext(bot, worker), settled=True)
    session.refresh_from_db()
    assert session.tags == ["project:django-ergo"]

    # If user or agent has an active project tag, derived MUST NOT override it.
    set_tags(
        session,
        add=["project:storytime"],
        source="user",
        actor="lee",
        exclusive_keys=("project",),
    )
    payload["project"]["name"] = "ergo-bots"
    plugin.scan_usage(WorkerContext(bot, worker), settled=True)
    session.refresh_from_db()
    assert session.tags == ["project:storytime"]

    # Agent project tag also blocks derived override.
    s_agent = _make_session(user, bot_name="devbox", title="Agent tagged")
    set_tags(s_agent, add=["project:pds"], source="agent", actor="devbox")
    derive_project_tag(s_agent, "other-repo")
    s_agent.refresh_from_db()
    assert s_agent.tags == ["project:pds"]

    # Defensive: unresolved project is skipped and errors never break scan_usage.
    s_unres = _make_session(user, bot_name="devbox", title="Unresolved")
    w2 = Worker.objects.create(
        session=s_unres,
        function="agent:orca",
        args={"handle": {"path": str(tmp_path)}},
        state={"agent": "codex", "worktree": str(tmp_path)},
    )
    payload["project"] = {"name": "tmp", "remote": "", "confidence": "unresolved"}
    plugin.scan_usage(WorkerContext(bot, w2), settled=True)
    s_unres.refresh_from_db()
    assert s_unres.tags == []

    def boom(*_a, **_kw):
        msg = "tag write failed"
        raise RuntimeError(msg)

    monkeypatch.setattr("django_ergo.bots.tags.derive_project_tag", boom)
    payload["project"] = {
        "name": "storytime",
        "remote": "github.com/boundcorp/storytime",
        "confidence": "remote",
    }
    plugin.scan_usage(WorkerContext(bot, w2), settled=True)
    assert w2.agent_usage.exists()
    assert connection.vendor == "postgresql"
