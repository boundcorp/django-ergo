"""Comprehensive tests for YAML-driven message tagging, auto-tagger, history, and context scoping."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import IntegrityError
from django.db import connection
from django.db import transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import override_settings

from django_ergo.bots import message_tags as msg_tags_mod
from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.definition import BotDefinitionError
from django_ergo.bots.message_tags import MAX_TAGS_PER_MESSAGE
from django_ergo.bots.message_tags import TagError
from django_ergo.bots.message_tags import auto_tag_message
from django_ergo.bots.message_tags import schedule_auto_tag_message
from django_ergo.bots.message_tags import set_message_tags
from django_ergo.bots.message_tags import update_message_tags
from django_ergo.bots.registry import BotRegistry
from django_ergo.conversation.context import AutoRecallContextSource
from django_ergo.conversation.context import ContextBuilder
from django_ergo.conversation.history import HistoryMessage
from django_ergo.conversation.history import MessageSource
from django_ergo.conversation.history import SessionSource
from django_ergo.conversation.history_search_toolkit import MessageHistoryToolkit
from django_ergo.conversation.messages import add_note_once
from django_ergo.conversation.messages import add_tool_results
from django_ergo.conversation.messages import add_user_text
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import MessageBlock
from django_ergo.conversation.models import MessageTag
from django_ergo.conversation.models import SessionMessage
from django_ergo.conversation.spend_guard import is_zero_cash_mode
from django_ergo.conversation.spend_guard import zero_cash_mode
from django_ergo.conversation.structured import StructuredCallSpec
from django_ergo.conversation.structured import run_structured_call
from django_ergo.conversation.tag_syntax import parse_message_tags
from django_ergo.conversation.window import WindowChat
from django_ergo.decisions import BinaryAnswer
from django_ergo.decisions import FakeDecisionClient
from django_ergo.decisions import MessageAutoTaggerDecision
from django_ergo.decisions import classify_message_tags
from tests.test_bots import write_bot
from tests.test_conversation_structured import VALID_PLAN
from tests.test_conversation_structured import Plan
from tests.test_conversation_structured import claude_engine
from tests.test_conversation_structured import claude_text
from tests.test_conversation_structured import claude_tool

pytestmark = pytest.mark.django_db(transaction=True)
User = get_user_model()

T0 = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolated_decisions_credentials(monkeypatch):
    # Live credentials must not schedule background workers in offline tests.
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GOOGLE_API_KEY", "")


def _sample_catalog_raw():
    return [
        {
            "slug": "audiographic",
            "label": "AudioGraphic",
            "description": "Audio visualizations, waveforms, and music graphic design.",
            "icon": "🎨",
            "aliases": ["audio-graphic", "waveform"],
        },
        {
            "slug": "release-ops",
            "label": "Release Ops",
            "description": "Deployments, CI pipelines, and release management.",
            "icon": "🚀",
            "aliases": ["deploy"],
        },
    ]


def _make_session(user, bot_name="helper", **kwargs):
    return ConversationSession.objects.create(
        user=user,
        bot_name=bot_name,
        engine_type="claude",
        transport_type="api",
        status="active",
        metadata=kwargs.pop("metadata", {"bot_role": "main"}),
        **kwargs,
    )


def _add_conv_msg(session, role: str, text: str, *, seq: int | None = None):
    if seq is None:
        last = session.messages.order_by("-sequence").first()
        seq = 0 if last is None else last.sequence + 1
    msg = SessionMessage.objects.create(session=session, role=role, sequence=seq)
    MessageBlock.objects.create(message=msg, sequence=0, block_type="text", text=text)
    return msg


def test_yaml_message_tags_catalog_validation_and_defaults(tmp_path):
    defn = BotDefinition.from_dict(
        {
            "name": "studio",
            "message_tags": _sample_catalog_raw(),
        }
    )
    assert defn.message_tagging_enabled is True
    assert defn.message_tags.slugs() == ("audiographic", "release-ops")
    assert defn.message_tags.normalize("waveform") == "audiographic"
    assert defn.message_tags.normalize("deploy") == "release-ops"

    with pytest.raises(TagError, match="not in the bot's"):
        defn.message_tags.normalize("unconfigured")

    disabled = BotDefinition.from_dict(
        {"name": "quiet", "message_tagging_enabled": False}
    )
    assert disabled.message_tagging_enabled is False

    # Reject malformed / duplicate / colliding configs cleanly.
    bad_cases = [
        {"name": "b1", "message_tagging_enabled": "yes"},
        {"name": "b2", "message_tags": "not-a-list"},
        {
            "name": "b3",
            "message_tags": [{"slug": "BadSlug", "label": "Bad", "description": "Bad"}],
        },
        {
            "name": "b4",
            "message_tags": [{"slug": "a:b", "label": "Bad", "description": "Bad"}],
        },
        {
            "name": "b5",
            "message_tags": [{"slug": "ok", "label": "", "description": "Desc"}],
        },
        {
            "name": "b6",
            "message_tags": [{"slug": "ok", "label": "Ok", "description": ""}],
        },
        {
            "name": "b7",
            "message_tags": [
                {"slug": "dup", "label": "A", "description": "A"},
                {"slug": "dup", "label": "B", "description": "B"},
            ],
        },
        {
            "name": "b8",
            "message_tags": [
                {
                    "slug": "alpha",
                    "label": "A",
                    "description": "A",
                    "aliases": ["shared"],
                },
                {
                    "slug": "beta",
                    "label": "B",
                    "description": "B",
                    "aliases": ["shared"],
                },
            ],
        },
        {
            "name": "b9",
            "message_tags": [
                {"slug": "alpha", "label": "A", "description": "A"},
                {
                    "slug": "beta",
                    "label": "B",
                    "description": "B",
                    "aliases": ["alpha"],
                },
            ],
        },
        {
            "name": "b10",
            "message_tags": [
                {
                    "slug": "alpha",
                    "label": "A",
                    "description": "A",
                    "aliases": ["BadAlias"],
                }
            ],
        },
    ]
    for bad in bad_cases:
        with pytest.raises(BotDefinitionError):
            BotDefinition.from_dict(bad)

    # Bot._create honors message_tagging_enabled default (True by default, False when configured).
    bot_dir = write_bot(
        tmp_path,
        "name: quietbot\nmessage_tagging_enabled: false\n",
        name="quietbot",
    )
    registry = BotRegistry()
    bot = registry.load(bot_dir, engine_factory=claude_engine)
    user = User.objects.create_user(username="cfg-user")
    main = async_to_sync(bot.main_session)(user)
    assert main.message_tagging_enabled is False


def test_message_tag_model_gin_index_and_partial_unique_constraint():
    indexes = SessionMessage._meta.indexes
    assert any(
        isinstance(idx, GinIndex) and list(idx.fields) == ["tags"] for idx in indexes
    )
    user = User.objects.create_user(username="msg-model-user")
    session = _make_session(user)
    assert session.message_tagging_enabled is True
    msg = _add_conv_msg(session, "user", "hello")

    MessageTag.objects.create(
        message=msg, session=session, key="audiographic", value="", source="user"
    )
    with pytest.raises(IntegrityError):
        MessageTag.objects.create(
            message=msg, session=session, key="audiographic", value="", source="lens"
        )
    # Tombstoned rows do not block re-adding the same active tag.
    MessageTag.objects.filter(message=msg, key="audiographic").delete()
    removed = MessageTag.objects.create(
        message=msg,
        session=session,
        key="audiographic",
        value="",
        source="decision",
        removed_at=T0,
        removed_by="lee",
    )
    live = MessageTag.objects.create(
        message=msg, session=session, key="audiographic", value="", source="user"
    )
    assert removed.pk != live.pk


def test_canonical_writer_precedence_tombstone_aliases_and_cap():
    catalog = parse_message_tags(
        [
            {
                "slug": f"tag-{i}",
                "label": f"Tag {i}",
                "description": f"Tag {i} desc",
                "aliases": [f"alias-{i}"],
            }
            for i in range(10)
        ]
    )
    user = User.objects.create_user(username="writer-user")
    session = _make_session(user)
    msg = _add_conv_msg(session, "user", "Make a waveform graphic")

    # Rejects unknown tags and unconfigured catalogs.
    with pytest.raises(TagError):
        set_message_tags(msg, add=["tag-0"], source="user", catalog=None)
    with pytest.raises(TagError):
        set_message_tags(msg, add=["unknown-slug"], source="user", catalog=catalog)

    # Normalizes aliases to canonical slug.
    tags = set_message_tags(
        msg,
        add=["alias-0"],
        source="decision",
        catalog=catalog,
        confidences={"tag-0": 0.91},
    )
    assert tags == ["tag-0"]
    msg.refresh_from_db()
    assert msg.tags == ["tag-0"]

    # Stale full save() never wipes message tags.
    stale = SessionMessage.objects.get(pk=msg.pk)
    stale.tags = []
    stale.save()
    msg.refresh_from_db()
    assert msg.tags == ["tag-0"]

    # Precedence: decision < agent < lens < user.
    set_message_tags(msg, add=["tag-0"], source="agent", catalog=catalog)
    assert (
        MessageTag.objects.get(message=msg, key="tag-0", removed_at__isnull=True).source
        == "agent"
    )
    set_message_tags(msg, add=["tag-0"], source="lens", catalog=catalog)
    assert (
        MessageTag.objects.get(message=msg, key="tag-0", removed_at__isnull=True).source
        == "lens"
    )
    # Lower precedence cannot remove or downgrade lens tag.
    with pytest.raises(TagError, match="cannot remove"):
        set_message_tags(msg, remove=["tag-0"], source="agent", catalog=catalog)
    set_message_tags(msg, add=["tag-0"], source="decision", catalog=catalog)
    assert (
        MessageTag.objects.get(message=msg, key="tag-0", removed_at__isnull=True).source
        == "lens"
    )

    # User upgrades lens tag and removes it -> tombstone blocks async decision re-add.
    update_message_tags(msg, add=["tag-0"], source="user", actor="lee", catalog=catalog)
    set_message_tags(msg, remove=["tag-0"], source="user", actor="lee", catalog=catalog)
    msg.refresh_from_db()
    assert msg.tags == []

    # Async decision attempt MUST NOT re-add user-removed tag.
    set_message_tags(
        msg,
        add=["tag-0", "tag-1"],
        source="decision",
        catalog=catalog,
        ignore_unknown=True,
    )
    msg.refresh_from_db()
    assert msg.tags == ["tag-1"]

    # Enforce MAX_TAGS_PER_MESSAGE = 8 for explicit writes.
    too_many = [f"tag-{i}" for i in range(MAX_TAGS_PER_MESSAGE + 1)]
    with pytest.raises(TagError, match=str(MAX_TAGS_PER_MESSAGE)):
        set_message_tags(msg, add=too_many, source="user", catalog=catalog)


def test_message_auto_tagger_decision_offline_replay_zero_cash_and_cap():
    catalog = parse_message_tags(
        [
            {
                "slug": f"topic-{i}",
                "label": f"Topic {i}",
                "description": f"Conversation about topic {i}.",
            }
            for i in range(10)
        ]
    )
    assert isinstance(MessageAutoTaggerDecision(), MessageAutoTaggerDecision)

    # Returns top 8 deterministically by confidence.
    answers = {f"topic-{i}": BinaryAnswer(noul=0.5 + i * 0.04) for i in range(10)}
    answers["topic-0"] = BinaryAnswer(noul=0.2)
    client = FakeDecisionClient(answers=answers)
    cache: dict = {}

    with zero_cash_mode(True):
        # FakeDecisionClient works offline under zero_cash_mode and populates replay cache.
        pred = classify_message_tags(
            "yes do that",
            catalog=catalog,
            role="user",
            recent_turns=[
                ("user", "Can we render the topic 9 audio graphic?"),
                ("assistant", "Sure, shall I start?"),
            ],
            client=client,
            persist=False,
            replay_cache=cache,
        )
        assert not pred.used_fallback
        assert len(pred.tags) == MAX_TAGS_PER_MESSAGE
        assert pred.tags[0] == "topic-9"
        assert "topic-0" not in pred.tags
        assert "Recent context:" in client.calls[0]["input_data"][0].text
        assert "yes do that" in client.calls[0]["input_data"][0].text
        assert len(client.calls) == 1

        # Replay cache hit avoids re-calling client.
        replayed = classify_message_tags(
            "yes do that",
            catalog=catalog,
            role="user",
            recent_turns=[
                ("user", "Can we render the topic 9 audio graphic?"),
                ("assistant", "Sure, shall I start?"),
            ],
            client=client,
            persist=False,
            replay_cache=cache,
        )
        assert replayed.replayed is True
        assert replayed.tags == pred.tags
        assert len(client.calls) == 1

        # Uncached live call (no FakeDecisionClient) under zero_cash_mode fails safe without network.
        with override_settings(DJANGO_ERGO={"DECISIONS_API_KEY": "live-key-not-used"}):
            denied = classify_message_tags(
                "something completely new",
                catalog=catalog,
                persist=False,
            )
            assert denied.used_fallback is True
            assert denied.tags == ()


def test_post_commit_auto_tagger_wiring_and_skip_guards(tmp_path, monkeypatch):
    bot_dir = write_bot(
        tmp_path,
        """
name: tagbot
message_tags:
  - slug: audiographic
    label: AudioGraphic
    description: Audio visualizations and waveforms
    aliases: [waveform]
  - slug: release-ops
    label: Release Ops
    description: Releases and deployments
""",
        name="tagbot",
    )
    registry = BotRegistry()
    bot = registry.load(bot_dir, engine_factory=claude_engine)
    user = User.objects.create_user(username="hook-user")
    session = async_to_sync(bot.main_session)(user)

    scheduled_pks = []
    monkeypatch.setattr(
        msg_tags_mod._message_tag_pool,
        "submit",
        lambda fn, task, pk, *_args: scheduled_pks.append(pk),
    )

    with override_settings(DJANGO_ERGO={"DECISIONS_API_KEY": "offline-test-key"}):
        # 1. Human message created inside atomic block only schedules AFTER commit.
        with transaction.atomic():
            human_msg = async_to_sync(add_user_text)(
                session, "Generate a waveform visual"
            )
            assert scheduled_pks == []
        assert scheduled_pks == [human_msg.pk]

        # 2. Internal tool_result and passive/plumbing rows NEVER schedule.
        scheduled_pks.clear()
        async_to_sync(add_tool_results)(session, [("t1", "ok", False)])
        add_note_once(session, "passive note", note_key="n1")
        tool_msg = SessionMessage.objects.create(
            session=session, role="assistant", sequence=99
        )
        MessageBlock.objects.create(
            message=tool_msg,
            sequence=0,
            block_type="tool_use",
            tool_use_id="t99",
            tool_name="lookup",
            tool_input={},
        )
        assert scheduled_pks == []
        assert schedule_auto_tag_message(tool_msg) is False

        # 3. Full structured turn tags BOTH human message and final assistant reply.
        scheduled_pks.clear()
        engine = claude_engine(
            claude_tool(
                "submit_output",
                VALID_PLAN,
            )
        )
        spec = StructuredCallSpec(
            kind="chat_reply",
            response_model=Plan,
            text_output=lambda t: {"title": t, "steps": ["done"]},
        )
        result = async_to_sync(run_structured_call)(
            spec,
            "Deploy the release",
            session=session,
            engine=engine,
        )
        assert result.ok
        # Scheduled human message + final assistant reply (not the intermediate tool call).
        assert len(scheduled_pks) == 2
        scheduled_roles = list(
            SessionMessage.objects.filter(pk__in=scheduled_pks)
            .order_by("sequence")
            .values_list("role", flat=True)
        )
        assert scheduled_roles == ["user", "assistant"]

        # 4. Disabled session skips cleanly.
        scheduled_pks.clear()
        session.message_tagging_enabled = False
        session.save(update_fields=["message_tagging_enabled"])
        async_to_sync(add_user_text)(session, "Should not auto-tag")
        assert scheduled_pks == []

    # auto_tag_message persists with source="decision" and skips disabled sessions.
    session.message_tagging_enabled = True
    session.save(update_fields=["message_tagging_enabled"])
    fake_client = FakeDecisionClient(
        answers={
            "audiographic": BinaryAnswer(0.95),
            "release-ops": BinaryAnswer(0.1),
        }
    )
    applied = auto_tag_message(human_msg, bot=bot, client=fake_client, persist=False)
    assert applied == ["audiographic"]
    human_msg.refresh_from_db()
    assert human_msg.tags == ["audiographic"]
    row = MessageTag.objects.get(
        message=human_msg, key="audiographic", removed_at__isnull=True
    )
    assert row.source == "decision"
    assert row.confidence == pytest.approx(0.95)


def test_history_toolkit_tag_filtering_inventory_and_by_tag():
    catalog = parse_message_tags(_sample_catalog_raw())
    user = User.objects.create_user(username="hist-tag-user")
    session = _make_session(user)

    m0 = _add_conv_msg(session, "user", "Let us design a waveform visual")
    m1 = _add_conv_msg(session, "assistant", "Here is the AudioGraphic layout")
    m2 = _add_conv_msg(session, "user", "Now deploy to staging")
    SessionMessage.objects.filter(pk__in=[m0.pk, m1.pk, m2.pk]).update(created_at=T0)
    m2.created_at = T0 + timedelta(minutes=5)
    m2.save(update_fields=["created_at"])

    set_message_tags(m0, add=["waveform"], source="user", catalog=catalog)
    set_message_tags(m1, add=["audiographic"], source="decision", catalog=catalog)
    set_message_tags(m2, add=["deploy"], source="user", catalog=catalog)

    toolkit = MessageHistoryToolkit([SessionSource(session)], tag_catalog=catalog)

    # Search, tail, by_date accept tags (with alias normalization).
    search_out = toolkit.execute_tool(
        "ergo_chat_history_search", {"query": "waveform", "tags": ["audio-graphic"]}
    )
    assert "design a waveform visual" in search_out
    assert "deploy to staging" not in search_out

    tail_out = toolkit.execute_tool("ergo_chat_history_tail", {"tags": ["waveform"]})
    assert "AudioGraphic layout" in tail_out
    assert "deploy to staging" not in tail_out

    by_date_out = toolkit.execute_tool(
        "ergo_chat_history_by_date", {"tags": ["deploy"]}
    )
    assert "deploy to staging" in by_date_out
    assert "AudioGraphic layout" not in by_date_out

    # ergo_chat_history_tags returns inventory + counts + last_used + catalog metadata.
    inv_out = toolkit.execute_tool("ergo_chat_history_tags", {})
    assert "audiographic" in inv_out
    assert "AudioGraphic" in inv_out
    assert "2 messages" in inv_out
    assert "release-ops" in inv_out
    assert "1 messages" in inv_out

    # ergo_chat_history_by_tag returns conversational turns carrying the tag (alias-normalized).
    by_tag_out = toolkit.execute_tool("ergo_chat_history_by_tag", {"tag": "waveform"})
    assert "design a waveform visual" in by_tag_out
    assert "AudioGraphic layout" in by_tag_out
    assert "deploy to staging" not in by_tag_out


def test_tag_lens_context_scoping_and_unfiltered_auto_recall(tmp_path):
    catalog = parse_message_tags(_sample_catalog_raw())
    bot_dir = write_bot(
        tmp_path,
        """
name: lensbot
root:
  recent: 2
message_tags:
  - slug: audiographic
    label: AudioGraphic
    description: Audio visualizations and waveforms
    aliases: [waveform]
  - slug: release-ops
    label: Release Ops
    description: Releases and deployments
""",
        name="lensbot",
    )
    registry = BotRegistry()
    bot = registry.load(bot_dir, engine_factory=claude_engine)
    user = User.objects.create_user(username="lens-user")
    session = async_to_sync(bot.main_session)(user)

    # Older turns tagged audiographic + recent untagged/other turns.
    old_u = _add_conv_msg(session, "user", "Early waveform palette choice: teal")
    old_a = _add_conv_msg(session, "assistant", "Teal waveform palette saved.")
    mid_u = _add_conv_msg(session, "user", "Deploy release 1.0")
    mid_a = _add_conv_msg(session, "assistant", "Deployed 1.0.")
    _add_conv_msg(session, "user", "Check CI status")
    _add_conv_msg(session, "assistant", "CI is green.")

    set_message_tags(old_u, add=["audiographic"], source="user", catalog=catalog)
    set_message_tags(old_a, add=["audiographic"], source="decision", catalog=catalog)
    set_message_tags(mid_u, add=["release-ops"], source="user", catalog=catalog)
    set_message_tags(mid_a, add=["release-ops"], source="decision", catalog=catalog)

    # 1. Tag Lens via Bot.ask(active_tag_scope=["waveform"]):
    #    - stamps human message synchronously with source="lens" (normalized to audiographic)
    #    - scopes context in ContextBuilder and native history to audiographic turns only
    engine = claude_engine(claude_tool("send_reply", {"text": "Updated teal waveform"}))
    bot._engine_factory = lambda: engine
    turn = async_to_sync(bot.ask)(
        session,
        "Make the bars thicker",
        active_tag_scope=["waveform"],
    )
    assert turn.text == "Updated teal waveform"

    human_msg = SessionMessage.objects.get(session=session, sequence=6)
    assert human_msg.tags == ["audiographic"]
    lens_row = MessageTag.objects.get(
        message=human_msg, key="audiographic", removed_at__isnull=True
    )
    assert lens_row.source == "lens"

    sent_payload = engine._client.calls[0]
    rendered_context = sent_payload["messages"][0]["content"][0]["text"]
    assert "Early waveform palette choice: teal" in rendered_context
    assert "Teal waveform palette saved." in rendered_context
    assert "Deploy release 1.0" not in rendered_context
    assert "Check CI status" not in rendered_context
    # Current message and system instructions are preserved.
    assert any("Make the bars thicker" in str(m) for m in sent_payload["messages"])
    assert sent_payload["system"]


def test_unfiltered_auto_recall(tmp_path):
    """Unfiltered turns auto-recall matching out-of-window turns with deduplication."""
    catalog = parse_message_tags(_sample_catalog_raw())
    user = User.objects.create_user(username="recall-user")
    w_session = _make_session(user, bot_name="lensbot")
    wu0 = _add_conv_msg(w_session, "user", "Old waveform choice: amber")
    wa0 = _add_conv_msg(w_session, "assistant", "Amber waveform saved.")
    _add_conv_msg(w_session, "user", "Recent chat 1")
    _add_conv_msg(w_session, "assistant", "Recent reply 1")
    set_message_tags(wu0, add=["audiographic"], source="user", catalog=catalog)
    set_message_tags(wa0, add=["audiographic"], source="decision", catalog=catalog)

    fake_recall_client = FakeDecisionClient(
        answers={
            "audiographic": BinaryAnswer(0.92),
            "release-ops": BinaryAnswer(0.05),
        }
    )
    wchat = WindowChat(
        w_session,
        claude_engine(),
        recent=2,
        tag_catalog=catalog,
        decision_client=fake_recall_client,
    )
    with zero_cash_mode(True):
        built = wchat.context_builder(
            incoming_message="Revisit the amber waveform"
        ).build()
    assert "Old waveform choice: amber" in built.text
    assert "Amber waveform saved." in built.text
    assert "Recent chat 1" in built.text
    # Deduplicated: recent window messages never appear twice in auto-recall section.
    assert built.text.count("Recent chat 1") == 1
    assert any(s.details.get("auto_recall") for s in built.sections)

    # When zero_cash_mode is active with no client and no cache, auto-recall fails open cleanly.
    class _ListSrc(MessageSource):
        @property
        def source_id(self):
            return "test:src"

        def load(self):
            return [
                HistoryMessage(
                    "test:src",
                    0,
                    "user",
                    [{"type": "text", "text": "Old item"}],
                    T0,
                    tags=["audiographic"],
                )
            ]

    with zero_cash_mode(True):
        builder = ContextBuilder(budget_tokens=4000)
        builder.add(
            AutoRecallContextSource(
                _ListSrc(),
                incoming_message="Something",
                catalog=catalog,
                before_line=0,
                persist=False,
            )
        )
        assert builder.build().sections == []


def test_message_tag_migration_supports_old_workers_and_concurrent_index():
    migration = import_module("django_ergo.migrations.0078_message_tags").Migration
    assert migration.atomic is False
    assert any(isinstance(op, AddIndexConcurrently) for op in migration.operations)
    user = User.objects.create_user(username="migration-user")
    session = _make_session(user)
    original = _add_conv_msg(session, "user", "Old worker insert")
    # Copy a real row while omitting the new column, as a pre-rollout worker does.
    quote = connection.ops.quote_name
    columns = [
        f.column for f in SessionMessage._meta.concrete_fields if f.name != "tags"
    ]
    selected = ["%s" if col == "id" else quote(col) for col in columns]
    table = quote(SessionMessage._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {table} ({', '.join(map(quote, columns))}) "
            f"SELECT {', '.join(selected)} FROM {table} WHERE id = %s RETURNING tags",
            [uuid4(), original.pk],
        )
        assert cursor.fetchone()[0] == []
        cursor.execute(
            "SELECT indisvalid FROM pg_index JOIN pg_class ON pg_class.oid = indexrelid "
            "WHERE relname = %s",
            ["message_tags_gin"],
        )
        assert cursor.fetchone() == (True,)


def test_message_tag_migration_reverses_and_backfills_existing_rows():
    user = User.objects.create_user(username="migration-reverse")
    session = _make_session(user)
    message = _add_conv_msg(session, "user", "Predates tagging")
    old = [("django_ergo", "0077_decisioncall")]
    new = [("django_ergo", "0078_message_tags")]
    try:
        MigrationExecutor(connection).migrate(old)
        with connection.cursor() as cursor:
            columns = connection.introspection.get_table_description(
                cursor, SessionMessage._meta.db_table
            )
        assert "tags" not in {column.name for column in columns}
    finally:
        MigrationExecutor(connection).migrate(new)
    message.refresh_from_db()
    session.refresh_from_db()
    assert message.tags == []
    assert session.message_tagging_enabled is True


@pytest.mark.parametrize("actor", ["alice", "decision-maker", "decisions:admin"])
@pytest.mark.parametrize("removal", ["existing", "absent", "replace"])
def test_manual_removal_wins_over_inflight_predictions(actor, removal):
    catalog = parse_message_tags(_sample_catalog_raw())
    user = User.objects.create_user(username="race-user")
    message = _add_conv_msg(_make_session(user), "user", "Waveform")
    if removal == "existing":
        set_message_tags(message, add=["waveform"], source="decision", catalog=catalog)
    set_message_tags(
        message,
        remove=[] if removal == "replace" else ["waveform"],
        replace=removal == "replace",
        source="user",
        actor=actor,
        catalog=catalog,
    )
    for source in ("decision", "agent", "lens"):
        assert (
            set_message_tags(message, add=["waveform"], source=source, catalog=catalog)
            == []
        )
    assert MessageTag.objects.filter(message=message, removed_at__isnull=False).exists()
    assert set_message_tags(
        message, add=["waveform"], source="user", catalog=catalog
    ) == ["audiographic"]


def test_background_tagger_preserves_zero_cash_context_after_commit(monkeypatch):
    catalog = parse_message_tags(_sample_catalog_raw())
    user = User.objects.create_user(username="zero-cash-worker")
    message = _add_conv_msg(_make_session(user), "user", "Waveform")
    bot = SimpleNamespace(
        name="helper", definition=SimpleNamespace(message_tags=catalog)
    )
    observed = []
    futures = []
    monkeypatch.setattr(
        msg_tags_mod,
        "_run_message_tag_background",
        lambda *_: observed.append(is_zero_cash_mode()),
    )
    monkeypatch.setattr(
        "django_ergo.decisions.client.resolve_decisions_api_key", lambda: "test-key"
    )
    with ThreadPoolExecutor(max_workers=1) as pool:

        def submit(*args):
            future = pool.submit(*args)
            futures.append(future)
            return future

        monkeypatch.setattr(msg_tags_mod._message_tag_pool, "submit", submit)
        with transaction.atomic():
            with zero_cash_mode():
                assert schedule_auto_tag_message(message, bot=bot)
            assert observed == []
        for future in futures:
            future.result(timeout=5)
    assert observed == [True]


def test_writer_rejects_internal_tool_messages():
    user = User.objects.create_user(username="internal-message")
    session = _make_session(user)
    message = SessionMessage.objects.create(
        session=session, role="assistant", sequence=0
    )
    MessageBlock.objects.create(
        message=message,
        sequence=0,
        block_type="tool_use",
        tool_name="lookup",
        tool_use_id="t1",
    )
    with pytest.raises(TagError, match="Only conversational"):
        set_message_tags(
            message,
            add=["waveform"],
            source="user",
            catalog=parse_message_tags(_sample_catalog_raw()),
        )
    assert not MessageTag.objects.filter(message=message).exists()


def test_window_lens_stamps_before_provider_and_excludes_unrelated_native_history():
    catalog = parse_message_tags(_sample_catalog_raw())
    user = User.objects.create_user(username="window-native-lens")
    session = _make_session(user)
    unrelated = _add_conv_msg(session, "user", "UNRELATED PRIVATE TOPIC")
    related = _add_conv_msg(session, "user", "Relevant waveform")
    set_message_tags(related, add=["waveform"], source="user", catalog=catalog)
    engine = claude_engine(claude_text("Done"))
    original_create = engine._client.messages.create
    tags_at_dispatch = []

    async def create(**kwargs):
        latest = await session.messages.order_by("-sequence").afirst()
        tags_at_dispatch.append(latest.tags)
        assert "UNRELATED PRIVATE TOPIC" not in str(kwargs["messages"])
        return await original_create(**kwargs)

    engine._client.messages.create = create
    chat = WindowChat(session, engine, tag_catalog=catalog)

    async def send():
        return [
            event
            async for event in chat.send("More waveform", active_tag_scope=["waveform"])
        ]

    async_to_sync(send)()
    assert tags_at_dispatch == [["audiographic"]]
    assert "active_tag_scope" not in session.__dict__
    assert session.messages.get(pk=unrelated.pk).tags == []
