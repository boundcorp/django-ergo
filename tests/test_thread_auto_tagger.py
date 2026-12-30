"""Tests for ThreadAutoTaggerDecision, tags.py integration, and auto_tag_sessions."""

from __future__ import annotations

import io
import json
import math
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.core.management import CommandError
from django.core.management import call_command
from django.test import override_settings

from django_ergo.bots import pools
from django_ergo.bots import tags as tags_mod
from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.tags import TagHints
from django_ergo.bots.tags import auto_tag_session
from django_ergo.bots.tags import backfill_auto_tags
from django_ergo.bots.tags import derive_project_tag
from django_ergo.bots.tags import parse_tag_hints
from django_ergo.bots.tags import schedule_auto_tag_session
from django_ergo.bots.tags import set_tags
from django_ergo.conversation.models import ContentBlockType
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import MessageBlock
from django_ergo.conversation.models import SessionMessage
from django_ergo.conversation.models import SessionMessageRole
from django_ergo.conversation.models import ThreadTag
from django_ergo.decisions import NO_PROJECT_CHOICE
from django_ergo.decisions import ChoiceAnswer
from django_ergo.decisions import DecisionErrorCode
from django_ergo.decisions import FakeDecisionClient
from django_ergo.decisions import ThreadAutoTaggerDecision
from django_ergo.decisions import ThreadTagCandidate
from django_ergo.decisions import aclassify_thread_tags
from django_ergo.decisions import build_thread_tag_questions
from django_ergo.decisions import classify_thread_tags
from django_ergo.decisions import classify_threads_batch

pytestmark = pytest.mark.django_db(transaction=True)
User = get_user_model()


def _make_session(
    user,
    *,
    bot_name="helper",
    title="Fix login crash",
    role="thread",
    **extras,
):
    user_text = extras.pop("user_text", "")
    assistant_text = extras.pop("assistant_text", "")
    metadata_extra = extras.pop("metadata_extra", None)
    meta = {"bot_role": role, **(metadata_extra or {})}
    if title:
        meta["title"] = title
    session = ConversationSession.objects.create(
        user=user,
        bot_name=bot_name,
        engine_type="claude",
        transport_type="api",
        status="active",
        metadata=meta,
    )
    seq = 1
    if user_text:
        msg = SessionMessage.objects.create(
            session=session, role=SessionMessageRole.USER, sequence=seq
        )
        MessageBlock.objects.create(
            message=msg,
            block_type=ContentBlockType.TEXT,
            sequence=1,
            text=user_text,
        )
        seq += 1
    if assistant_text:
        msg = SessionMessage.objects.create(
            session=session, role=SessionMessageRole.ASSISTANT, sequence=seq
        )
        MessageBlock.objects.create(
            message=msg,
            block_type=ContentBlockType.TEXT,
            sequence=1,
            text=assistant_text,
        )
    return session


def test_build_thread_tag_questions_respects_hints_and_strict_mode():
    default_qs = build_thread_tag_questions()
    assert set(default_qs) == {"kind", "priority"}

    with_projects = build_thread_tag_questions(
        known_projects=["Storytime", "django-ergo"]
    )
    assert set(with_projects) == {"kind", "priority", "project"}
    assert NO_PROJECT_CHOICE in with_projects["project"].criteria
    assert "storytime" in with_projects["project"].criteria
    assert "django-ergo" in with_projects["project"].criteria

    strict_hints = parse_tag_hints(
        {
            "strict": True,
            "keys": {
                "kind": {"exclusive": True, "values": ["fix", "feature"]},
                "bare_only": {"description": "Bare flag"},
            },
        }
    )
    strict_qs = build_thread_tag_questions(
        strict_hints, known_projects=["ignored-in-strict"]
    )
    assert set(strict_qs) == {"kind"}
    assert set(strict_qs["kind"].criteria) == {"fix", "feature"}


def test_classify_thread_tags_single_and_fail_safe(monkeypatch):
    hints = parse_tag_hints(
        {"keys": {"project": {"values": ["storytime", "django-ergo"]}}}
    )
    client = FakeDecisionClient(
        answers={
            "kind": ChoiceAnswer(
                choice="fix",
                probabilities={"fix": 0.88, "feature": 0.12},
                confidence=0.88,
            ),
            "priority": ChoiceAnswer(
                choice="high",
                probabilities={"high": 0.81, "medium": 0.19},
                confidence=0.81,
            ),
            "project": ChoiceAnswer(
                choice="storytime",
                probabilities={
                    "storytime": 0.90,
                    "django-ergo": 0.05,
                    NO_PROJECT_CHOICE: 0.05,
                },
                confidence=0.90,
            ),
        }
    )
    pred = classify_thread_tags(
        "Title: Fix storytime OAuth crash",
        hints=hints,
        client=client,
        persist=False,
    )
    assert pred.used_fallback is False
    assert pred.tags == ("kind:fix", "priority:high", "project:storytime")

    # NO_PROJECT_CHOICE omits project:* cleanly.
    no_proj_client = FakeDecisionClient(
        answers={
            "kind": ChoiceAnswer(
                choice="question", probabilities={"question": 0.85}, confidence=0.85
            ),
            "priority": ChoiceAnswer(
                choice="low", probabilities={"low": 0.8}, confidence=0.8
            ),
            "project": ChoiceAnswer(
                choice=NO_PROJECT_CHOICE,
                probabilities={NO_PROJECT_CHOICE: 0.9},
                confidence=0.9,
            ),
        }
    )
    no_proj = classify_thread_tags(
        "General question", hints=hints, client=no_proj_client, persist=False
    )
    assert no_proj.tags == ("kind:question", "priority:low")

    # Unconfigured API key -> fail safe.
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with override_settings(DJANGO_ERGO={}):
        missing = classify_thread_tags("Fix bug", persist=False)
    assert missing.used_fallback is True
    assert missing.tags == ()
    assert missing.fallback_reason == "missing_credentials"

    # Provider timeout -> fail safe.
    err_client = FakeDecisionClient(error_code=DecisionErrorCode.TIMEOUT)
    failed = classify_thread_tags("Fix bug", client=err_client, persist=False)
    assert failed.used_fallback is True
    assert failed.tags == ()
    assert failed.fallback_reason == "timeout"


def test_auto_tag_session_preserves_worker_and_user_tags_and_updated_at():
    user = User.objects.create_user(username="autotag-user-1")
    session = _make_session(
        user,
        title="Resolve storytime login 500",
        user_text="Users hit 500 on OAuth callback in storytime.",
    )
    before_updated = session.updated_at

    # Simulate worker-derived project tag (#513) and user-set kind tag.
    derive_project_tag(session, "storytime")
    set_tags(session, add=["kind:fix"], source="user", actor="lee")

    seen_questions = []

    def handler(input_data, questions, model):
        seen_questions.append(set(questions.keys()))
        return {
            "priority": ChoiceAnswer(
                choice="urgent",
                probabilities={"urgent": 0.91, "high": 0.09},
                confidence=0.91,
            )
        }

    client = FakeDecisionClient(handler=handler)
    added = auto_tag_session(
        session,
        known_projects=["storytime", "django-ergo"],
        client=client,
        persist=False,
    )
    assert seen_questions == []
    assert added == []
    session.refresh_from_db()
    assert session.tags == ["kind:fix", "project:storytime"]
    assert session.updated_at == before_updated


def test_auto_tag_session_fail_safe_when_unconfigured_or_error(monkeypatch):
    user = User.objects.create_user(username="autotag-failsafe")
    session = _make_session(user, title="Deploy fix")

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with override_settings(DJANGO_ERGO={}):
        assert auto_tag_session(session, persist=False) == []

    err_client = FakeDecisionClient(error_code=DecisionErrorCode.UPSTREAM_ERROR)
    assert auto_tag_session(session, client=err_client, persist=False) == []
    session.refresh_from_db()
    assert session.tags == []


def test_batch_classification_chunking_and_replay_cache():
    cache: dict[str, dict] = {}

    def handler(input_data, questions, model):
        out = {}
        for q_id in questions:
            if q_id.endswith("__kind"):
                out[q_id] = ChoiceAnswer(
                    choice="ops",
                    probabilities={"ops": 0.9, "fix": 0.1},
                    confidence=0.9,
                )
            elif q_id.endswith("__priority"):
                out[q_id] = ChoiceAnswer(
                    choice="medium",
                    probabilities={"medium": 0.85, "low": 0.15},
                    confidence=0.85,
                )
        return out

    client = FakeDecisionClient(handler=handler)
    candidates = [
        ThreadTagCandidate(
            session_id=f"id-{i}",
            text=f"Session {i}: restart staging service",
            include_keys=("kind", "priority"),
        )
        for i in range(5)
    ]
    # 5 sessions * 2 questions = 10 questions; batch_size=4 -> 2, 2, 1 sessions per chunk -> 3 calls
    preds = classify_threads_batch(
        candidates,
        client=client,
        batch_size=4,
        persist=False,
        replay_cache=cache,
    )
    assert len(preds) == 5
    assert all(p.tags == ("kind:ops", "priority:medium") for p in preds)
    assert [len(c["questions"]) for c in client.calls] == [4, 4, 2]

    # Replay cache hit avoids any additional client calls.
    replayed = classify_threads_batch(
        candidates,
        client=client,
        batch_size=4,
        persist=False,
        replay_cache=cache,
    )
    assert all(p.replayed is True for p in replayed)
    assert len(client.calls) == 3


def test_backfill_auto_tags_respects_existing_dry_run_limit_and_bot_hints():
    user = User.objects.create_user(username="autotag-backfill")
    bot_def = BotDefinition.from_dict(
        {
            "name": "devbox",
            "tags": {
                "keys": {
                    "kind": {
                        "exclusive": True,
                        "values": {"fix": "Bug fix", "ops": "Ops work"},
                    },
                    "priority": {
                        "exclusive": True,
                        "values": ["low", "high"],
                    },
                }
            },
        }
    )
    bot_hints = {"devbox": bot_def.tags}

    # Main chat (TOP) should not be picked up by default backfill query.
    _make_session(user, bot_name="devbox", title="Main chat", role="main")
    # Already fully tagged session -> skipped_already_tagged.
    s_done = _make_session(user, bot_name="devbox", title="Done thread")
    set_tags(s_done, add=["kind:fix", "priority:high", "project:pds"], source="user")
    # Worker-tagged project only -> should get kind & priority, preserving project:storytime.
    s_worker = _make_session(
        user,
        bot_name="devbox",
        title="Fix storytime worker crash",
        user_text="Worker fails on startup.",
    )
    derive_project_tag(s_worker, "storytime")
    # Completely untagged session.
    s_new = _make_session(
        user,
        bot_name="devbox",
        title="Rotate staging deploy keys",
        user_text="Rotate keys on staging.",
    )
    # Privacy-restricted session -> skipped_private.
    _make_session(
        user,
        bot_name="devbox",
        title="Secret thread",
        metadata_extra={pools.ORIGIN_KEY: ["private_policy"]},
    )

    def handler(input_data, questions, model):
        out = {}
        for q_id in questions:
            if q_id.endswith("__kind"):
                out[q_id] = ChoiceAnswer(
                    choice="fix", probabilities={"fix": 0.9, "ops": 0.1}, confidence=0.9
                )
            elif q_id.endswith("__priority"):
                out[q_id] = ChoiceAnswer(
                    choice="high",
                    probabilities={"high": 0.85, "low": 0.15},
                    confidence=0.85,
                )
            elif q_id.endswith("__project"):
                out[q_id] = ChoiceAnswer(
                    choice="pds",
                    probabilities={"pds": 0.8, NO_PROJECT_CHOICE: 0.2},
                    confidence=0.8,
                )
        return out

    client = FakeDecisionClient(handler=handler)
    cache: dict[str, dict] = {}

    dry = backfill_auto_tags(
        bot_name="devbox",
        hints_by_bot=bot_hints,
        known_projects=["pds", "storytime"],
        client=client,
        dry_run=True,
        persist=False,
        replay_cache=cache,
    )
    assert dry.dry_run is True
    assert dry.scanned == 4
    assert dry.skipped_already_tagged == 2
    assert dry.skipped_private == 1
    assert dry.eligible == 1
    assert dry.tagged_sessions == 1
    assert set(dry.applied) == {str(s_new.pk)}
    s_worker.refresh_from_db()
    s_new.refresh_from_db()
    assert s_worker.tags == ["project:storytime"]
    assert s_new.tags == []

    # Real apply reuses replay cache (0 extra calls!) and writes tags cleanly.
    applied = backfill_auto_tags(
        bot_name="devbox",
        hints_by_bot=bot_hints,
        known_projects=["pds", "storytime"],
        client=client,
        dry_run=False,
        persist=False,
        replay_cache=cache,
    )
    assert applied.tagged_sessions == 1
    assert len(client.calls) == 1
    s_worker.refresh_from_db()
    s_new.refresh_from_db()
    assert s_worker.tags == ["project:storytime"]
    assert s_new.tags == ["kind:fix", "priority:high", "project:pds"]


def test_auto_tag_sessions_management_command(monkeypatch):
    import django_ergo.management.commands.auto_tag_sessions  # noqa: F401

    user = User.objects.create_user(username="autotag-cli")
    s1 = _make_session(user, bot_name="cli_bot", title="Investigate slow query")
    _make_session(user, bot_name="other_bot", title="Other bot thread")

    def fake_backfill(**kwargs):
        return tags_mod.AutoTagBackfillResult(
            scanned=1,
            eligible=1,
            tagged_sessions=1,
            tags_added=2,
            dry_run=kwargs["dry_run"],
            applied={str(s1.pk): ["kind:research", "priority:medium"]},
        )

    captured = {}

    def spy_backfill(**kwargs):
        captured.update(kwargs)
        return fake_backfill(**kwargs)

    monkeypatch.setattr("django_ergo.bots.tags.backfill_auto_tags", spy_backfill)
    monkeypatch.setattr(
        "django_ergo.management.commands.auto_tag_sessions.backfill_auto_tags",
        spy_backfill,
    )

    out = io.StringIO()
    call_command(
        "auto_tag_sessions",
        "--bot",
        "cli_bot",
        "--limit",
        "10",
        "--batch-size",
        "500",
        "--project",
        "storytime",
        "--dry-run",
        "--json",
        stdout=out,
    )
    payload = json.loads(out.getvalue())
    assert payload["dry_run"] is True
    assert payload["tagged_sessions"] == 1
    assert captured["bot_name"] == "cli_bot"
    assert captured["limit"] == 10
    assert captured["batch_size"] == 500
    assert captured["known_projects"] == ["storytime"]

    with pytest.raises(CommandError, match="between 1 and 1000"):
        call_command("auto_tag_sessions", "--batch-size", "1001")


def test_schedule_auto_tag_session_lifecycle_guards(monkeypatch):
    user = User.objects.create_user(username="autotag-sched")
    top = _make_session(user, title="Main", role="main")
    thread = _make_session(user, title="Fix CI")
    bot = SimpleNamespace(
        name="helper", registry=None, definition=SimpleNamespace(tags=TagHints())
    )
    ok_result = SimpleNamespace(
        error="",
        needs_approval=False,
        text="Fixed the workflow.",
        call=SimpleNamespace(request="Please fix CI"),
    )

    submitted = []
    monkeypatch.setattr(
        tags_mod._auto_tag_pool,
        "submit",
        lambda fn, *args: submitted.append((fn, args)),
    )

    # Unconfigured API key -> does not submit.
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with override_settings(DJANGO_ERGO={}):
        assert schedule_auto_tag_session(bot, thread, ok_result) is False
    assert submitted == []

    # With API key configured: skips TOP chats, submits untagged thread.
    with override_settings(DJANGO_ERGO={"DECISIONS_API_KEY": "test-offline-key"}):
        assert schedule_auto_tag_session(bot, top, ok_result) is False
        assert schedule_auto_tag_session(bot, thread, ok_result) is True
    assert len(submitted) == 1
    assert isinstance(ThreadAutoTaggerDecision(), ThreadAutoTaggerDecision)


def test_auto_tag_background_closes_worker_connections_on_failure(monkeypatch):
    closed = []
    monkeypatch.setattr(tags_mod.connections, "close_all", lambda: closed.append(True))
    tags_mod._run_auto_tag_background(None, None, "", "")
    assert closed == [True]


@pytest.mark.parametrize("mode", ["single", "backfill"])
def test_worker_tag_created_during_classification_blocks_all_writes(mode):
    user = User.objects.create_user(username=f"race-{mode}")
    session = _make_session(user)

    def handler(input_data, questions, model):
        derive_project_tag(session, "worker-project")
        return {
            key: ChoiceAnswer(
                choice="fix" if key.endswith("kind") else "high",
                probabilities={"fix" if key.endswith("kind") else "high": 0.9},
                confidence=0.9,
            )
            for key in questions
        }

    client = FakeDecisionClient(handler=handler)
    if mode == "single":
        assert auto_tag_session(session, client=client, persist=False) == []
    else:
        result = backfill_auto_tags([session], client=client, persist=False)
        assert result.tags_added == 0
    session.refresh_from_db()
    assert session.tags == ["project:worker-project"]
    assert len(client.calls) == 1


@pytest.mark.parametrize("worker_kind", ["worker", "tag"])
def test_worker_backed_sessions_are_never_auto_tagged(worker_kind, monkeypatch):
    from django_ergo.conversation.models import Worker

    user = User.objects.create_user(username=f"eligible-{worker_kind}")
    session = _make_session(user)
    if worker_kind == "worker":
        Worker.objects.create(
            session=session, bot_name="helper", title="job", function="task:x"
        )
    else:
        derive_project_tag(session, "worker-project")
    client = FakeDecisionClient()
    assert auto_tag_session(session, client=client, persist=False) == []
    result = backfill_auto_tags([session], client=client, persist=False)
    assert result.skipped_already_tagged == 1
    assert result.tags_added == 0
    monkeypatch.setattr(
        tags_mod._auto_tag_pool, "submit", lambda *a: pytest.fail("scheduled")
    )
    turn = SimpleNamespace(
        error="", needs_approval=False, text="done", call=SimpleNamespace(request="hi")
    )
    with override_settings(DJANGO_ERGO={"DECISIONS_API_KEY": "key"}):
        assert not schedule_auto_tag_session(None, session, turn)
    assert not client.calls
    assert not ThreadTag.objects.filter(
        session=session, actor=tags_mod.AUTO_TAG_ACTOR
    ).exists()


def test_backfill_bot_policy_and_missing_registry_fail_closed(monkeypatch):
    from tests.test_model_pools import POOLS
    from tests.test_model_pools import registry_of

    user = User.objects.create_user(username="private-backfill")
    session = _make_session(user, bot_name="devbox")
    policy = POOLS.replace(
        "private_pools:", "privacy:\n  personal:\n    bots: [devbox]\nprivate_pools:"
    )
    registry, _ = registry_of(policy)
    client = FakeDecisionClient()
    result = backfill_auto_tags(
        [session], hints_by_bot=registry, client=client, persist=False
    )
    assert result.skipped_private == 1
    assert not client.calls
    monkeypatch.setattr(
        "django_ergo.management.commands.auto_tag_sessions._load_registry_hints",
        lambda: None,
    )
    monkeypatch.setattr(
        "django_ergo.decisions.client.resolve_decisions_api_key", lambda: "key"
    )
    monkeypatch.setattr(
        "django_ergo.decisions.thread_tagger.classify_threads_batch",
        lambda *a, **k: pytest.fail("private session classified"),
    )
    out = io.StringIO()
    call_command("auto_tag_sessions", "--bot", "devbox", "--json", stdout=out)
    assert json.loads(out.getvalue())["skipped_private"] == 1
    assert not ThreadTag.objects.filter(session=session).exists()


def test_backfill_chunks_and_bounded_messages(monkeypatch):
    user = User.objects.create_user(username="chunks")
    sessions = [_make_session(user, user_text="opening") for _ in range(51)]
    for session in sessions:
        for seq in range(2, 10):
            msg = SessionMessage.objects.create(
                session=session, role=SessionMessageRole.USER, sequence=seq
            )
            MessageBlock.objects.create(
                message=msg,
                block_type=ContentBlockType.TEXT,
                sequence=1,
                text=f"message-{seq}",
            )
    calls = []
    original = tags_mod._session_messages_for_tagging

    def bounded(session, maximum):
        messages = original(session, maximum)
        assert len(messages) <= 6
        return messages

    monkeypatch.setattr(tags_mod, "_session_messages_for_tagging", bounded)

    def handler(input_data, questions, model):
        calls.append(ThreadTag.objects.filter(actor=tags_mod.AUTO_TAG_ACTOR).count())
        return {
            key: ChoiceAnswer(
                choice="fix" if key.endswith("kind") else "high",
                probabilities={"fix" if key.endswith("kind") else "high": 0.9},
                confidence=0.9,
            )
            for key in questions
        }

    result = backfill_auto_tags(
        ConversationSession.objects.filter(pk__in=[s.pk for s in sessions]),
        client=FakeDecisionClient(handler=handler),
        persist=False,
        batch_size=150,
    )
    assert result.tagged_sessions == 51
    assert len(calls) == 2 and calls[0] == 0 and calls[1] == 100


def test_real_bot_registry_handles_unregistered_and_empty_bot_name():
    from tests.test_model_pools import POOLS
    from tests.test_model_pools import registry_of

    user = User.objects.create_user(username="real-registry-edge")
    registry, _ = registry_of(POOLS)
    s_unregistered = _make_session(
        user, bot_name="nonexistent-bot", title="Unregistered bot thread"
    )
    s_empty = _make_session(user, bot_name="", title="Empty bot name thread")

    assert (
        tags_mod._resolve_session_hints(s_unregistered, hints_by_bot=registry)
        == TagHints()
    )
    assert tags_mod._resolve_session_hints(s_empty, hints_by_bot=registry) == TagHints()

    def handler(input_data, questions, model):
        return {
            key: ChoiceAnswer(
                choice="fix" if key.endswith("kind") else "high",
                probabilities={"fix" if key.endswith("kind") else "high": 0.9},
                confidence=0.9,
            )
            for key in questions
        }

    client = FakeDecisionClient(handler=handler)
    fail_closed = backfill_auto_tags(
        [s_unregistered],
        hints_by_bot=registry,
        client=client,
        persist=False,
        fail_closed_on_missing_bot=True,
    )
    assert fail_closed.skipped_private == 1
    assert fail_closed.tagged_sessions == 0
    assert not client.calls

    empty_closed = backfill_auto_tags(
        [s_empty],
        hints_by_bot=registry,
        client=client,
        dry_run=True,
        persist=False,
        fail_closed_on_missing_bot=True,
    )
    assert empty_closed.skipped_private == 1
    assert empty_closed.tagged_sessions == 0
    assert not client.calls

    allowed = backfill_auto_tags(
        [s_unregistered, s_empty],
        hints_by_bot=registry,
        client=client,
        persist=False,
        allow_private=True,
    )
    assert allowed.skipped_private == 0
    assert allowed.tagged_sessions == 2
    s_unregistered.refresh_from_db()
    s_empty.refresh_from_db()
    assert set(s_unregistered.tags) == {"kind:fix", "priority:high"}
    assert set(s_empty.tags) == {"kind:fix", "priority:high"}


def test_backfill_default_queryset_includes_null_bot_role_and_excludes_top():
    user = User.objects.create_user(username="null-bot-role")
    s_empty_meta = ConversationSession.objects.create(
        user=user,
        bot_name="helper",
        engine_type="claude",
        transport_type="api",
        status="active",
        metadata={},
    )
    msg = SessionMessage.objects.create(
        session=s_empty_meta, role=SessionMessageRole.USER, sequence=1
    )
    MessageBlock.objects.create(
        message=msg,
        block_type=ContentBlockType.TEXT,
        sequence=1,
        text="Fix null metadata role handling",
    )
    s_task = _make_session(user, bot_name="helper", title="Task session", role="task")
    s_main = _make_session(user, bot_name="helper", title="Main chat", role="main")
    s_chat = _make_session(user, bot_name="helper", title="Named chat", role="chat")

    def handler(input_data, questions, model):
        return {
            key: ChoiceAnswer(
                choice="fix" if key.endswith("kind") else "medium",
                probabilities={"fix" if key.endswith("kind") else "medium": 0.9},
                confidence=0.9,
            )
            for key in questions
        }

    result = backfill_auto_tags(
        sessions=None,
        client=FakeDecisionClient(handler=handler),
        persist=False,
    )
    assert result.scanned == 2
    assert result.tagged_sessions == 2
    assert set(result.applied) == {str(s_empty_meta.pk), str(s_task.pk)}
    s_empty_meta.refresh_from_db()
    s_task.refresh_from_db()
    s_main.refresh_from_db()
    s_chat.refresh_from_db()
    assert set(s_empty_meta.tags) == {"kind:fix", "priority:medium"}
    assert set(s_task.tags) == {"kind:fix", "priority:medium"}
    assert s_main.tags == []
    assert s_chat.tags == []


@pytest.mark.parametrize("bad_threshold", [float("nan"), float("inf"), float("-inf")])
def test_thread_tagger_rejects_non_finite_thresholds(bad_threshold):
    import asyncio

    client = FakeDecisionClient()
    with pytest.raises(ValueError, match="confidence_threshold"):
        classify_thread_tags(
            "Fix bug", client=client, confidence_threshold=bad_threshold
        )
    with pytest.raises(ValueError, match="confidence_threshold"):
        asyncio.run(
            aclassify_thread_tags(
                "Fix bug", client=client, confidence_threshold=bad_threshold
            )
        )
    with pytest.raises(ValueError, match="confidence_threshold"):
        classify_threads_batch(
            [ThreadTagCandidate(session_id="1", text="Fix bug")],
            client=client,
            confidence_threshold=bad_threshold,
        )


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_thread_tagger_ignores_non_finite_confidence_and_probabilities(bad_value):
    client = FakeDecisionClient(
        answers={
            "kind": ChoiceAnswer(
                choice="fix",
                probabilities={"fix": 0.9, "feature": 0.1},
                confidence=bad_value,
            ),
            "priority": ChoiceAnswer(
                choice="high",
                probabilities={"high": bad_value, "low": 0.1},
                confidence=None,
            ),
        }
    )
    pred = classify_thread_tags(
        "Fix critical crash",
        client=client,
        confidence_threshold=0.0,
        persist=False,
    )
    assert pred.tags == ()
    assert dict(pred.answers) == {}
    assert all(math.isfinite(v) and v == 0.0 for v in pred.confidences.values())

    batch_client = FakeDecisionClient(
        handler=lambda input_data, questions, model: {
            q_id: ChoiceAnswer(
                choice="fix" if q_id.endswith("__kind") else "high",
                probabilities={"fix": bad_value}
                if q_id.endswith("__kind")
                else {"high": 0.9},
                confidence=None if q_id.endswith("__kind") else bad_value,
            )
            for q_id in questions
        }
    )
    batch_preds = classify_threads_batch(
        [ThreadTagCandidate(session_id="s1", text="Fix critical crash")],
        client=batch_client,
        confidence_threshold=0.0,
        persist=False,
    )
    assert len(batch_preds) == 1
    assert batch_preds[0].tags == ()
    assert all(
        math.isfinite(v) and v == 0.0 for v in batch_preds[0].confidences.values()
    )
