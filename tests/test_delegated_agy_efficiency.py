"""Tests for delegated agy efficiency: Thread State header, rolling compaction,
80% wall-clock wrap-up warning, and hard-timeout structured summary."""

from __future__ import annotations

import stat
import sys
import textwrap
from datetime import timedelta
from types import SimpleNamespace

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.utils import timezone

from django_ergo.bots.definition import BotDefinitionError
from django_ergo.bots.runtime import Bot
from django_ergo.conversation.compaction import decide_compaction
from django_ergo.conversation.compaction import maybe_compact
from django_ergo.conversation.compaction import structured_summarizer
from django_ergo.conversation.delegate import DelegateToolBridge
from django_ergo.conversation.delegate import build_prompt
from django_ergo.conversation.delegate import render_history
from django_ergo.conversation.delegate import wall_clock_warning
from django_ergo.conversation.delegate import wall_clock_warning_threshold
from django_ergo.conversation.engines.agy_delegate import AgyDelegateEngine
from django_ergo.conversation.inference_policy import PolicyError
from django_ergo.conversation.links import GITHUB_PR
from django_ergo.conversation.messages import add_message
from django_ergo.conversation.models import AgentLaunch
from django_ergo.conversation.models import ConversationAttachment
from django_ergo.conversation.models import ConversationCompaction
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import RecurringWake
from django_ergo.conversation.models import RecurringWakeStatus
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import Wake
from django_ergo.conversation.models import WakeStatus
from django_ergo.conversation.models import Worker
from django_ergo.conversation.models import WorkerStatus
from django_ergo.conversation.renderer import ConversationRenderer
from django_ergo.conversation.thread_state import MAX_ACTIVE_WORKERS
from django_ergo.conversation.thread_state import MAX_OPEN_PRS
from django_ergo.conversation.thread_state import MAX_RECENT_WORKERS
from django_ergo.conversation.thread_state import MAX_TODOS
from django_ergo.conversation.thread_state import build_timeout_summary
from django_ergo.conversation.thread_state import format_timeout_summary
from django_ergo.conversation.thread_state import render_thread_state
from tests.test_agy_delegate import FAKE_AGY
from tests.test_agy_delegate import FICSIT_YAML
from tests.test_agy_delegate import OWNER
from tests.test_agy_delegate import _fake_bridge_run
from tests.test_agy_delegate import load_bot
from tests.test_agy_delegate import owner_chat
from tests.test_agy_delegate import providers
from tests.test_agy_delegate import quota
from tests.test_agy_delegate import reply
from tests.test_conversation_compaction import chat as add_chat
from tests.test_conversation_structured import claude_engine
from tests.test_conversation_structured import claude_tool

User = get_user_model()
sync = sync_to_async

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def agy_env(tmp_path, settings, monkeypatch):
    """Fake agy command + plan/log helpers (mirrors test_agy_delegate.agy)."""
    command = tmp_path / "agy"
    command.write_text(f'#!/bin/sh\nexec {sys.executable} {FAKE_AGY} "$@"\n')
    command.chmod(command.stat().st_mode | stat.S_IEXEC)
    settings.DJANGO_ERGO = {
        **getattr(settings, "DJANGO_ERGO", {}),
        "AGY_DELEGATE_ENABLED": True,
        "AGY_DELEGATE_COMMAND": str(command),
    }
    monkeypatch.setattr(Bot, "providers", property(lambda self: providers()))
    plan, log = tmp_path / "plan.json", tmp_path / "agy.log"
    monkeypatch.setenv("FAKE_AGY_PLAN", str(plan))
    monkeypatch.setenv("FAKE_AGY_LOG", str(log))

    def set_plan(*steps):
        plan.write_text(__import__("json").dumps(list(steps)))

    def entries():
        if not log.exists():
            return []
        return [__import__("json").loads(line) for line in log.read_text().splitlines()]

    def clear_log():
        if log.exists():
            log.unlink()

    return SimpleNamespace(
        plan=set_plan, log=entries, clear_log=clear_log, command=str(command)
    )


# ---------------------------------------------------------------------------
# 1. Thread State block rendering & bounds
# ---------------------------------------------------------------------------


def test_render_thread_state_degrades_gracefully_when_empty_or_unsaved():
    assert render_thread_state(None) == ""
    assert render_thread_state(SimpleNamespace(pk=None)) == ""

    user = User.objects.create_user(username="empty-ts", password="x")
    session = ConversationSession.objects.create(
        user=user,
        engine_type="antigravity",
        transport_type="delegate",
        status="active",
    )
    assert render_thread_state(session) == ""


def test_render_thread_state_includes_all_live_sections():
    user = User.objects.create_user(username="full-ts", password="x")
    session = ConversationSession.objects.create(
        user=user,
        bot_name="devbox",
        engine_type="antigravity",
        transport_type="delegate",
        status="active",
        compaction_mode="context_size",
        metadata={
            "todos": [
                {"content": "Fix delegated compaction", "status": "in_progress"},
                {"content": "Add wall-clock warning", "status": "pending"},
                {"content": "Inspect telemetry", "status": "completed"},
            ]
        },
    )
    now = timezone.now()

    ConversationCompaction.objects.create(
        session=session,
        mode="context_size",
        from_sequence=0,
        upto_sequence=42,
        message_count=43,
        summary="Investigated thread e9c36d12; agreed to fix rolling compaction.",
    )

    active_worker = Worker.objects.create(
        session=session,
        bot_name="devbox",
        title="antigravity: Implement Thread State",
        function="agent:orca",
        status=WorkerStatus.RUNNING,
        progress="Writing unit tests",
        args={
            "handle": {
                "path": "/home/dev/orca/workspaces/django-ergo/feat-ts",
                "branch": "leewardbound/feat-ts",
            }
        },
    )
    completed_worker = Worker.objects.create(
        session=session,
        bot_name="devbox",
        title="claude: Audit compaction",
        function="agent:orca",
        status=WorkerStatus.COMPLETED,
        completed_at=now - timedelta(minutes=5),
        result={
            "work_disposition": "completed",
            "summary": "Found delegates_turn skip in structured.py",
            "pr_url": "https://github.com/boundcorp/django-ergo/pull/501",
            "commit": "abcdef1234567890",
        },
    )
    AgentLaunch.objects.create(
        session=session,
        bot_name="devbox",
        key="audit-compaction",
        spec_hash="deadbeef",
        status="running",
        handle={
            "path": "/home/dev/orca/workspaces/django-ergo/audit-wt",
            "branch": "leewardbound/audit-branch",
        },
        worker=completed_worker,
    )

    one_shot = Wake.objects.create(
        session=session,
        bot_name="devbox",
        note="Check worker progress and open PR",
        due_at=now + timedelta(minutes=15),
        status=WakeStatus.PENDING,
        chain=2,
    )
    recurring = RecurringWake.objects.create(
        session=session,
        bot_name="devbox",
        note="Poll CI checks",
        status=RecurringWakeStatus.ACTIVE,
        interval_seconds=600,
        next_run_at=now + timedelta(minutes=10),
        max_occurrences=6,
        occurrences=2,
    )

    ConversationAttachment.objects.create(
        session=session,
        source="bot",
        kind="document",
        media_type="text/uri-list",
        url="https://github.com/boundcorp/django-ergo/pull/501",
        filename="django-ergo#501",
        metadata={
            "link": GITHUB_PR,
            "repo": "boundcorp/django-ergo",
            "number": 501,
            "title": "Delegated agy efficiency",
            "state": "open",
            "checks": "passing",
        },
    )
    # Merged PR must be excluded.
    ConversationAttachment.objects.create(
        session=session,
        source="bot",
        kind="document",
        media_type="text/uri-list",
        url="https://github.com/boundcorp/django-ergo/pull/498",
        filename="django-ergo#498",
        metadata={
            "link": GITHUB_PR,
            "repo": "boundcorp/django-ergo",
            "number": 498,
            "title": "Old merged PR",
            "state": "merged",
            "checks": "passing",
        },
    )

    timeout_summary = build_timeout_summary(
        elapsed_seconds=600.2,
        timeout_seconds=600.0,
        total_calls=62,
        segment_calls=62,
        steps=[
            {"tool": "ergo_chat_history_read", "outcome": "ran", "is_error": False}
            for _ in range(26)
        ],
        wall_clock_warning_sent=True,
    )
    StructuredCall.objects.create(
        kind="chat_reply",
        user=user,
        session=session,
        status=StructuredCallStatus.FAILED,
        error="agy did not finish within 600 seconds",
        error_category="timeout",
        metadata={"delegate_timeout_summary": timeout_summary},
    )

    rendered = render_thread_state(session)
    assert rendered.startswith("<thread-state>")
    assert rendered.endswith("</thread-state>")

    # Timeout summary
    assert "### Previous Turn Timeout" in rendered
    assert "elapsed=600.2s/600.0s" in rendered
    assert "tool_calls=62" in rendered
    assert "ergo_chat_history_readx26" in rendered

    # Active & recent workers with ID, status, worktree, branch, summary
    assert "### Active Workers" in rendered
    assert str(active_worker.pk) in rendered
    assert "[running]" in rendered
    assert "/home/dev/orca/workspaces/django-ergo/feat-ts" in rendered
    assert "branch=leewardbound/feat-ts" in rendered
    assert "Writing unit tests" in rendered

    assert "### Recent Workers" in rendered
    assert str(completed_worker.pk) in rendered
    assert "[completed]" in rendered
    assert "/home/dev/orca/workspaces/django-ergo/audit-wt" in rendered
    assert "branch=leewardbound/audit-branch" in rendered
    assert "Found delegates_turn skip" in rendered

    # Wakes
    assert "### Pending Wakes" in rendered
    assert str(one_shot.id) in rendered
    assert "Check worker progress" in rendered
    assert str(recurring.id) in rendered
    assert "Poll CI checks" in rendered
    assert "runs 2/6" in rendered

    # Todos
    assert "### Active Todos" in rendered
    assert "[~] Fix delegated compaction" in rendered
    assert "[ ] Add wall-clock warning" in rendered
    assert "(1 completed)" in rendered
    assert "Inspect telemetry" not in rendered

    # Open PRs (open included, merged excluded)
    assert "### Open Pull Requests" in rendered
    assert "boundcorp/django-ergo#501" in rendered
    assert "checks=passing" in rendered
    assert "boundcorp/django-ergo#498" not in rendered

    # Compacted summary
    assert "### Latest Thread Summary" in rendered
    assert "Compactions: 1 (through message #42)" in rendered
    assert "Investigated thread e9c36d12" in rendered


def test_render_thread_state_clears_timeout_after_subsequent_success():
    user = User.objects.create_user(username="clear-ts", password="x")
    session = ConversationSession.objects.create(
        user=user,
        engine_type="antigravity",
        transport_type="delegate",
        status="active",
    )
    StructuredCall.objects.create(
        kind="chat_reply",
        user=user,
        session=session,
        status=StructuredCallStatus.FAILED,
        error="timed out",
        error_category="timeout",
        metadata={
            "delegate_timeout_summary": build_timeout_summary(
                elapsed_seconds=600,
                timeout_seconds=600,
                total_calls=12,
                segment_calls=12,
                steps=[],
            )
        },
    )
    assert "### Previous Turn Timeout" in render_thread_state(session)

    # Next turn completes cleanly -> stale timeout is no longer shown.
    StructuredCall.objects.create(
        kind="chat_reply",
        user=user,
        session=session,
        status=StructuredCallStatus.COMPLETED,
        response={"type": "message", "text": "Recovered cleanly."},
    )
    assert "### Previous Turn Timeout" not in render_thread_state(session)


def test_render_thread_state_enforces_item_caps_and_hard_char_budget():
    user = User.objects.create_user(username="bound-ts", password="x")
    session = ConversationSession.objects.create(
        user=user,
        bot_name="devbox",
        engine_type="antigravity",
        transport_type="delegate",
        status="active",
        compaction_mode="context_size",
        metadata={
            "todos": [
                {"content": f"Todo #{i} " + ("x" * 300), "status": "pending"}
                for i in range(MAX_TODOS + 8)
            ]
        },
    )
    ConversationCompaction.objects.create(
        session=session,
        mode="context_size",
        from_sequence=0,
        upto_sequence=100,
        message_count=101,
        summary="Long summary " + ("S" * 5000),
    )
    for i in range(MAX_ACTIVE_WORKERS + 3):
        Worker.objects.create(
            session=session,
            bot_name="devbox",
            title=f"Active worker {i} " + ("A" * 160),
            function="agent:orca",
            status=WorkerStatus.RUNNING,
            progress="P" * 400,
        )
    for i in range(MAX_RECENT_WORKERS + 4):
        Worker.objects.create(
            session=session,
            bot_name="devbox",
            title=f"Done worker {i}",
            function="agent:orca",
            status=WorkerStatus.COMPLETED,
            result={"summary": "R" * 400},
        )
    for i in range(MAX_OPEN_PRS + 4):
        ConversationAttachment.objects.create(
            session=session,
            source="bot",
            kind="document",
            media_type="text/uri-list",
            url=f"https://github.com/boundcorp/django-ergo/pull/{600 + i}",
            filename=f"django-ergo#{600 + i}",
            metadata={
                "link": GITHUB_PR,
                "repo": "boundcorp/django-ergo",
                "number": 600 + i,
                "title": "T" * 300,
                "state": "open",
            },
        )

    rendered_default = render_thread_state(session)
    assert len(rendered_default) <= 4_000
    assert rendered_default.startswith("<thread-state>")
    assert rendered_default.endswith("</thread-state>")
    assert "more active workers" in rendered_default

    rendered_tight = render_thread_state(session, max_chars=700)
    assert len(rendered_tight) <= 700
    assert rendered_tight.startswith("<thread-state>")
    assert rendered_tight.endswith("</thread-state>")
    assert "truncated" in rendered_tight


def test_build_prompt_injects_thread_state_before_conversation():
    state = "<thread-state>\n## Thread State\n\n### Active Todos\n- 1. [ ] Ship\n</thread-state>"
    prompt = build_prompt("user: hi", "send_reply", thread_state=state)
    assert state in prompt
    assert prompt.index("<thread-state>") < prompt.index("<conversation>")
    assert build_prompt("user: hi", "send_reply") == build_prompt(
        "user: hi", "send_reply", thread_state=""
    )


def test_render_history_preserves_leading_compaction_summary():
    summary_msg = {
        "role": "user",
        "content": [
            {
                "type": "text",
                "text": "<conversation-summary>\nKey facts from earlier.\n</conversation-summary>",
            }
        ],
    }
    tail = [{"role": "user", "content": f"turn {i}"} for i in range(60)]
    rendered = render_history([summary_msg, *tail], keep=10)
    assert "<conversation-summary>" in rendered
    assert "Key facts from earlier." in rendered
    assert "turn 59" in rendered
    assert "turn 0" not in rendered


# ---------------------------------------------------------------------------
# 2. Delegated rolling compaction root-cause fix
# ---------------------------------------------------------------------------


async def test_decide_compaction_triggers_on_delegated_message_and_token_limits():
    user = await sync(User.objects.create_user)(username="del-decide", password="x")
    session = await sync(ConversationSession.objects.create)(
        user=user,
        engine_type="antigravity",
        transport_type="delegate",
        status="active",
        compaction_mode="context_size",
        compaction_config={},
    )
    # 84 short messages: below 22.5k tokens, above delegated 80-message cap.
    await sync(add_chat)(session, 42)
    assert await decide_compaction(session, delegated=False) is None

    decision = await decide_compaction(session, delegated=True, history_messages=40)
    assert decision is not None
    assert "84 messages" in decision.reason
    assert decision.keep_recent == 20

    # Explicit compact_at_tokens overrides default delegated heuristics.
    session.compaction_config = {"compact_at_tokens": 50_000}
    await session.asave(update_fields=["compaction_config"])
    assert await decide_compaction(session, delegated=True, history_messages=40) is None

    # Mode "none" never compacts delegated sessions.
    session.compaction_mode = "none"
    await session.asave(update_fields=["compaction_mode"])
    assert await decide_compaction(session, delegated=True, history_messages=40) is None


async def test_delegated_structured_summarizer_uses_public_ancillary_engine_and_guards():
    user = await sync(User.objects.create_user)(username="del-sum", password="x")
    session = await sync(ConversationSession.objects.create)(
        user=user,
        bot_name="ficsit",
        engine_type="antigravity",
        transport_type="delegate",
        status="active",
        compaction_mode="context_size",
    )
    del_engine = AgyDelegateEngine({"owner": OWNER, "model": "gemini-4-neon-high"})

    # No factory and no fallback_spec -> PolicyError (caught by maybe_compact).
    with pytest.raises(PolicyError, match="non-delegated compaction engine"):
        await structured_summarizer(del_engine, session)("", "chunk")

    # Factory returning a delegated engine -> PolicyError.
    with pytest.raises(PolicyError, match="non-delegated engine"):
        await structured_summarizer(del_engine, session, lambda: del_engine)(
            "", "chunk"
        )

    # Factory returning a public Claude engine succeeds.
    public_claude = claude_engine(
        claude_tool(
            "submit_output",
            {
                "summary": "Compacted delegated facts",
                "decisions": ["keep tests fast"],
                "open_items": ["verify push"],
            },
        )
    )
    outcome = await structured_summarizer(del_engine, session, lambda: public_claude)(
        "", "chunk text"
    )
    assert outcome.ok
    assert "Compacted delegated facts" in outcome.parsed.render()


async def test_delegated_bot_ask_triggers_rolling_compaction_and_preserves_transcript(
    tmp_path, agy_env, monkeypatch
):
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    session.compaction_mode = "context_size"
    session.compaction_config = {"compact_at_tokens": 120, "keep_tokens": 20}
    await session.asave(update_fields=["compaction_mode", "compaction_config"])

    # Seed earlier turns authored by the owner so owner_only_decision passes.
    owner_author = {"kind": "django_user", "ref": str(session.user_id)}
    for i in range(6):
        await add_message(
            session,
            "user",
            [
                {
                    "block_type": "text",
                    "text": f"Owner request #{i}: " + ("detail " * 15),
                }
            ],
            author=owner_author,
        )
        await add_message(
            session,
            "assistant",
            [{"block_type": "text", "text": f"Bot reply #{i}: " + ("result " * 15)}],
        )

    summaries_engine = claude_engine(
        claude_tool(
            "submit_output",
            {
                "summary": "First rolling summary of requests 0..4",
                "decisions": ["Use rolling compaction"],
                "open_items": ["Run turn 2"],
            },
        ),
        claude_tool(
            "submit_output",
            {
                "summary": "Second rolling summary folding turn 1 forward",
                "decisions": ["Use rolling compaction"],
                "open_items": ["Done"],
            },
        ),
    )
    monkeypatch.setattr(
        bot,
        "make_ancillary_engine",
        lambda _session, *, purpose, **_kw: summaries_engine,
    )

    agy_env.plan(reply("Handled turn 1"))
    res1 = await bot.ask(session, "Follow up turn 1 " + ("context " * 20))
    assert res1.call.status == StructuredCallStatus.COMPLETED
    assert await session.compactions.acount() == 1
    c1 = (
        await session.compactions.select_related("structured_call")
        .order_by("upto_sequence")
        .alast()
    )
    assert "First rolling summary" in c1.summary
    assert c1.structured_call is not None
    assert c1.structured_call.kind == "compaction"

    # Prompt delivered to agy contains both Thread State summary and compacted conversation.
    first_prompt = agy_env.log()[0]["prompt"]
    assert "<thread-state>" in first_prompt
    assert "Compactions: 1" in first_prompt
    assert "First rolling summary" in first_prompt
    assert "<conversation-summary>" in first_prompt

    # Transcript fidelity: every original message is still stored and readable.
    full_transcript = await sync(ConversationRenderer(detail="full").render)(session)
    assert "Owner request #0" in full_transcript
    assert "Bot reply #0" in full_transcript

    # Add more turns and run a second delegated turn -> compactions rolls to 2.
    for i in range(6, 10):
        await add_message(
            session,
            "user",
            [{"block_type": "text", "text": f"Owner request #{i}: " + ("more " * 15)}],
            author=owner_author,
        )
        await add_message(
            session,
            "assistant",
            [{"block_type": "text", "text": f"Bot reply #{i}: " + ("done " * 15)}],
        )
    agy_env.clear_log()
    agy_env.plan(reply("Handled turn 2"))
    res2 = await bot.ask(session, "Follow up turn 2")
    assert res2.call.status == StructuredCallStatus.COMPLETED
    assert await session.compactions.acount() == 2
    c2 = await session.compactions.order_by("upto_sequence").alast()
    assert c2.from_sequence == c1.upto_sequence + 1
    assert "Second rolling summary" in c2.summary
    # Second compaction call received the previous summary.
    compaction_calls = [
        c
        async for c in StructuredCall.objects.filter(kind="compaction").order_by(
            "created_at"
        )
    ]
    assert len(compaction_calls) == 2
    assert "First rolling summary" in compaction_calls[1].request


async def test_delegated_maybe_compact_fallback_spec_works_without_bot(tmp_path):
    user = await sync(User.objects.create_user)(username="del-fb", password="x")
    session = await sync(ConversationSession.objects.create)(
        user=user,
        engine_type="antigravity",
        transport_type="delegate",
        status="active",
        compaction_mode="context_size",
        compaction_config={"compact_at_tokens": 50, "keep_tokens": 10},
    )
    await sync(add_chat)(session, 5)
    del_engine = AgyDelegateEngine({"owner": OWNER, "model": "gemini-4-neon-high"})

    compacted = await maybe_compact(
        session,
        del_engine,
        engine_factory=lambda: claude_engine(
            claude_tool("submit_output", {"summary": "Standalone compacted"})
        ),
    )
    assert compacted is not None
    assert compacted.summary == "Standalone compacted"
    assert await session.compactions.acount() == 1


# ---------------------------------------------------------------------------
# 3. 80% wall-clock wrap-up warning
# ---------------------------------------------------------------------------


def test_wall_clock_warning_helpers():
    assert wall_clock_warning_threshold(600) == pytest.approx(480.0)
    assert wall_clock_warning_threshold(300, 0.75) == pytest.approx(225.0)
    assert wall_clock_warning_threshold(0, 0.8) is None
    assert wall_clock_warning_threshold(None, 0.8) is None
    assert wall_clock_warning_threshold(600, 0.0) is None
    assert wall_clock_warning_threshold(600, 1.0) is None

    msg = wall_clock_warning(482.3, 600.0)
    assert "482s / 600s" in msg
    assert "118s remaining" in msg
    assert "exploratory reads" in msg
    assert "workers" in msg
    assert "wake" in msg
    assert "end your turn cleanly" in msg


@pytest.mark.asyncio
async def test_delegate_bridge_wall_clock_warning_fires_once_at_threshold_and_coexists():
    fake_run = _fake_bridge_run()
    now = [1000.0]

    bridge = DelegateToolBridge(
        fake_run,
        max_calls=10,
        timeout_seconds=600.0,
        wall_clock_warning_ratio=0.8,
        started_monotonic=1000.0,
        clock=lambda: now[0],
    )

    # Below 80% (479.9s / 600s): no warning.
    now[0] = 1479.9
    r1 = await bridge.call_tool({"name": "ping", "arguments": {"n": 1}})
    assert len(r1["content"]) == 1
    assert bridge.wall_clock_warning_sent is False
    assert bridge.warning_sent is False

    # At 80% (480.0s / 600s) on output tool: skipped, flag stays False.
    now[0] = 1480.0
    out_r = await bridge.call_tool({"name": "send_reply", "arguments": {"x": 1}})
    assert len(out_r["content"]) == 1
    assert bridge.wall_clock_warning_sent is False

    # Next non-output tool at 485s: wall-clock warning fires once; tool-call warning untouched.
    now[0] = 1485.0
    r2 = await bridge.call_tool({"name": "ping", "arguments": {"n": 2}})
    assert len(r2["content"]) == 2
    assert r2["content"][0]["text"] == "pong-2"
    assert "485s / 600s" in r2["content"][1]["text"]
    assert bridge.wall_clock_warning_sent is True
    assert bridge.warning_sent is False

    # Subsequent calls do NOT duplicate wall-clock warning.
    now[0] = 1520.0
    r3 = await bridge.call_tool({"name": "ping", "arguments": {"n": 3}})
    assert len(r3["content"]) == 1

    # Reaching 80% tool-call budget (call 8 of 10) STILL fires tool-call warning independently.
    for n in range(4, 7):
        res = await bridge.call_tool({"name": "ping", "arguments": {"n": n}})
        assert len(res["content"]) == 1
    # Call 8 (send_reply was call 2, pings 1,2,3,4,5,6 -> 7 calls so far; next is call 8 = 80%).
    r8 = await bridge.call_tool({"name": "ping", "arguments": {"n": 7}})
    assert len(r8["content"]) == 2
    assert "2 tool calls remaining" in r8["content"][1]["text"]
    assert bridge.warning_sent is True
    assert bridge.wall_clock_warning_sent is True


@pytest.mark.asyncio
async def test_delegate_bridge_both_warnings_can_fire_together_cleanly():
    fake_run = _fake_bridge_run()
    now = [100.0]
    bridge = DelegateToolBridge(
        fake_run,
        max_calls=5,
        timeout_seconds=100.0,
        wall_clock_warning_ratio=0.75,
        started_monotonic=100.0,
        clock=lambda: now[0],
    )
    for n in range(1, 4):
        res = await bridge.call_tool({"name": "ping", "arguments": {"n": n}})
        assert len(res["content"]) == 1

    # Call 4 of 5 (80% tool budget) AND 80s of 100s (>= 75% wall-clock) on the same call!
    now[0] = 180.0
    r4 = await bridge.call_tool({"name": "ping", "arguments": {"n": 4}})
    texts = [b["text"] for b in r4["content"]]
    assert texts[0] == "pong-4"
    assert any("1 tool calls remaining" in t for t in texts[1:])
    assert any("80s / 100s" in t for t in texts[1:])
    assert bridge.warning_sent is True
    assert bridge.wall_clock_warning_sent is True


def test_bot_yaml_wall_clock_warning_ratio_config_and_validation(tmp_path, settings):
    valid_yaml = FICSIT_YAML.replace(
        "timeout_seconds: 20\n",
        "timeout_seconds: 20\n      wall_clock_warning_ratio: 0.75\n",
    )
    valid = load_bot(tmp_path, valid_yaml, name="ratio_ok")
    assert valid.definition.delegate["wall_clock_warning_ratio"] == pytest.approx(0.75)

    bad_yaml = FICSIT_YAML.replace(
        "timeout_seconds: 20\n",
        "timeout_seconds: 20\n      wall_clock_warning_ratio: 1.5\n",
    )
    with pytest.raises(BotDefinitionError, match="wall_clock_warning_ratio"):
        load_bot(tmp_path, bad_yaml, name="ratio_bad")

    settings.DJANGO_ERGO = {
        **getattr(settings, "DJANGO_ERGO", {}),
        "AGY_DELEGATE_WALL_CLOCK_WARNING_RATIO": 0.7,
    }
    engine_from_setting = AgyDelegateEngine({"owner": OWNER})
    assert engine_from_setting.wall_clock_warning_ratio == pytest.approx(0.7)
    engine_disabled = AgyDelegateEngine(
        {"owner": OWNER, "wall_clock_warning_ratio": 0.0}
    )
    assert engine_disabled.wall_clock_warning_ratio == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 4. Hard-timeout structured summary capture & next-wakeup surfacing
# ---------------------------------------------------------------------------


def test_build_timeout_summary_is_bounded_and_secret_safe():
    steps = [
        {"tool": "ergo_chat_history_read", "outcome": "ran", "is_error": False},
        {"tool": "ergo_chat_history_read", "outcome": "ran", "is_error": False},
        {"tool": "orca_read", "outcome": "ran", "is_error": True},
        # Extra unexpected keys like arguments/secret must never be copied.
        {
            "tool": "bash",
            "outcome": "ran",
            "is_error": False,
            "arguments": {"cmd": "echo SUPER_SECRET_TOKEN_12345"},
            "result": "SUPER_SECRET_TOKEN_12345",
        },
    ]
    summary = build_timeout_summary(
        elapsed_seconds=600.4,
        timeout_seconds=600.0,
        total_calls=4,
        segment_calls=4,
        steps=steps,
        wall_clock_warning_sent=True,
        budget_warning_sent=False,
    )
    serialized = str(summary) + format_timeout_summary(summary)
    assert "SUPER_SECRET_TOKEN_12345" not in serialized
    assert summary["elapsed_seconds"] == 600.4
    assert summary["timeout_seconds"] == 600.0
    assert summary["tool_calls_total"] == 4
    assert summary["error_tool_calls"] == 1
    assert summary["tool_counts"]["ergo_chat_history_read"] == 2
    assert summary["wall_clock_warning_sent"] is True
    assert "hard wall-clock timeout" in summary["note"]


async def test_delegated_wall_clock_warning_resets_per_turn_and_hard_timeout_surfaces_on_wakeup(
    tmp_path, agy_env
):
    await sync(quota)()
    yaml_text = textwrap.dedent(f"""
        name: ficsit
        description: Blueprint manager
        engine: {{type: claude, config: {{model: claude-test}}}}
        tools: [tools/pantry.py]
        chats: {{main: {{skills: [pantry]}}}}
        delegate:
          agent: antigravity
          enabled: true
          owner: {OWNER}
          model: gemini-4-neon-high
          timeout_seconds: 1.2
          wall_clock_warning_ratio: 0.5
        permissions: {{users: [{OWNER}]}}
    """)
    bot = load_bot(tmp_path, yaml_text)
    session = await owner_chat(bot)

    # Turn 1: sleeps past 50% (0.6s), gets one-time wall-clock warning on tool call,
    # then sleeps past hard 1.2s timeout -> fails with structured timeout summary.
    agy_env.plan(
        {"call": "pantry_count", "arguments": {"item": "early"}},
        {"sleep": 0.7},
        {"call": "pantry_count", "arguments": {"item": "late"}},
        {"sleep": 1.5},
    )
    timed_out = await bot.ask(session, "Run slow exploratory turn")
    assert timed_out.call.status == StructuredCallStatus.FAILED
    assert timed_out.call.error_category == "timeout"
    assert timed_out.call.metadata["delegate_wall_clock_warning_sent"] is True

    # Confirm the 50% wall-clock warning fired on the second call, not the first.
    pantry_calls = [e for e in agy_env.log() if e.get("call") == "pantry_count"]
    assert len(pantry_calls) == 2
    assert len(pantry_calls[0]["result"]["content"]) == 1
    assert len(pantry_calls[1]["result"]["content"]) == 2
    assert "Wall-clock time warning:" in pantry_calls[1]["result"]["content"][1]["text"]

    # Structured timeout summary captured cleanly on call metadata.
    summary = timed_out.call.metadata["delegate_timeout_summary"]
    assert summary["reason"] == "wall_clock_timeout"
    assert summary["tool_calls_total"] == 2
    assert summary["tool_counts"] == {"pantry_count": 2}
    assert summary["wall_clock_warning_sent"] is True

    # Turn 2 (wakeup): surfaces timeout summary inside <thread-state> and resets warning flag.
    agy_env.clear_log()
    agy_env.plan(
        {"call": "pantry_count", "arguments": {"item": "quick"}},
        reply("Recovered on wakeup."),
    )
    wakeup = await bot.ask(session, "Continue after timeout")
    assert wakeup.call.status == StructuredCallStatus.COMPLETED
    assert wakeup.call.metadata["delegate_wall_clock_warning_sent"] is False
    wakeup_prompt = agy_env.log()[0]["prompt"]
    assert "<thread-state>" in wakeup_prompt
    assert "### Previous Turn Timeout" in wakeup_prompt
    assert "tool_calls=2" in wakeup_prompt
    assert "pantry_countx2" in wakeup_prompt

    # Turn 3: after Turn 2 succeeded, Previous Turn Timeout is gone.
    agy_env.clear_log()
    agy_env.plan(reply("All clear."))
    turn3 = await bot.ask(session, "Status check")
    assert turn3.call.status == StructuredCallStatus.COMPLETED
    turn3_prompt = agy_env.log()[0]["prompt"]
    assert "### Previous Turn Timeout" not in turn3_prompt
