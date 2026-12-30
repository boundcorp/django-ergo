"""Tests for ThreadAutoTaggerDecision, tags.py integration, and auto_tag_sessions."""

from __future__ import annotations

import io
import json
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
    # Only missing key ('priority') was queried and written.
    assert seen_questions == [{"priority"}]
    assert added == ["priority:urgent"]
    session.refresh_from_db()
    assert session.tags == ["kind:fix", "priority:urgent", "project:storytime"]
    assert session.updated_at == before_updated

    # Verify sources: user & worker-derived untouched, new tag has source='derived'.
    assert (
        ThreadTag.objects.get(
            session=session, key="kind", removed_at__isnull=True
        ).source
        == "user"
    )
    assert (
        ThreadTag.objects.get(
            session=session, key="project", removed_at__isnull=True
        ).source
        == "derived"
    )
    prio_row = ThreadTag.objects.get(
        session=session, key="priority", removed_at__isnull=True
    )
    assert prio_row.source == "derived"
    assert prio_row.value == "urgent"

    # Re-running when all target keys exist does zero client calls.
    added_again = auto_tag_session(
        session,
        known_projects=["storytime", "django-ergo"],
        client=client,
        persist=False,
    )
    assert added_again == []
    assert len(client.calls) == 1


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
    assert dry.skipped_already_tagged == 1
    assert dry.skipped_private == 1
    assert dry.eligible == 2
    assert dry.tagged_sessions == 2
    assert set(dry.applied) == {str(s_worker.pk), str(s_new.pk)}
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
    assert applied.tagged_sessions == 2
    assert len(client.calls) == 1
    s_worker.refresh_from_db()
    s_new.refresh_from_db()
    assert s_worker.tags == ["kind:fix", "priority:high", "project:storytime"]
    assert s_new.tags == ["kind:fix", "priority:high", "project:pds"]


def test_auto_tag_sessions_management_command(monkeypatch):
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
