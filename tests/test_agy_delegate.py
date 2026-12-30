"""The agy delegate engine (docs/agy-delegate-engine.md), against a fake agy.

``tests/fixtures/fake_agy.py`` plays agy: it reads the stream-json prompt,
starts the workspace's MCP server (Ergo's relay) and calls the bot's tools
through it. No real agy, login or Gemini call is involved.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model

from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.definition import BotDefinitionError
from django_ergo.bots.delegate import delegate_engine_spec
from django_ergo.bots.providers import Providers
from django_ergo.bots.runtime import Bot
from django_ergo.conversation.engines.agy_delegate import AgyDelegateEngine
from django_ergo.conversation.engines.agy_delegate import DelegateOnlyError
from django_ergo.conversation.inference_policy import PolicyError
from django_ergo.conversation.messages import add_message
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import ProviderUsage
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import UsageSync
from django_ergo.conversation.structured import TurnSignal
from tests.test_bots import TOOLS

User = get_user_model()
OWNER = "lee@example.com"
FAKE_AGY = Path(__file__).parent / "fixtures" / "fake_agy.py"


def test_real_agy_stream_json_keeps_the_tool_name_and_the_result():
    """agy 1.5.23 on devbox, 2026-12-05. Conversation id redacted. No network."""
    from django_ergo.conversation.engines.agy_delegate import DelegateResult
    from django_ergo.conversation.engines.agy_delegate import _take_init
    from django_ergo.conversation.engines.agy_delegate import _take_result
    from django_ergo.conversation.engines.agy_delegate import step_of

    path = Path(__file__).parent / "fixtures" / "agy_stream_json_1_5_23.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines() if line]
    steps = [step for event in events if (step := step_of(event))]
    assert {
        "event": "step_update",
        "tool": "ping",
        "status": "DONE",
        "step_type": "tool",
    } in steps
    assert any(
        step.get("tool") == "run_command" and step.get("status") == "ERROR"
        for step in steps
    )
    taken = DelegateResult(status="error")
    _take_init(taken, events[0])
    assert taken.init_seen is True
    assert taken.reported_model == "gemini-4-hydrogen-low"
    _take_result(taken, events[-1]["result"])
    assert taken.status == "ok"
    assert taken.conversation_id == "00000000-0000-4000-8000-000000000001"
    assert taken.usage["input_tokens"] == 13525
    assert "pong" in taken.response


FICSIT_YAML = f"""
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
      timeout_seconds: 20
    permissions: {{users: [{OWNER}]}}
"""

# Shapes of the bots the guard must refuse: kitchen's shared Telegram thread,
# and the root household assistant (open to every user).
KITCHEN_YAML = f"""
    name: kitchen
    engine: {{type: claude, config: {{model: claude-test}}}}
    tools: [tools/pantry.py]
    delegate: {{agent: antigravity, enabled: true, owner: {OWNER}}}
    plugins:
      - {{name: telegram, token_env: KITCHEN_TELEGRAM_TOKEN}}
    permissions: {{users: [{OWNER}]}}
"""
ROOT_YAML = f"""
    name: boundcorp
    engine: {{type: claude, config: {{model: claude-test}}}}
    delegate: {{agent: antigravity, enabled: true, owner: {OWNER}}}
"""


@pytest.fixture
def agy(tmp_path, settings, monkeypatch):
    """The fake agy as the delegate command, its plan and its log."""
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
        plan.write_text(json.dumps(list(steps)))

    def entries():
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    return SimpleNamespace(plan=set_plan, log=entries)


def providers():
    return Providers.from_dict(
        {"providers": {"google-ai": {"type": "antigravity", "transport": "cli"}}}
    )


def load_bot(tmp_path, yaml_text, name="ficsit", tools=TOOLS):
    folder = tmp_path / name
    (folder / "tools").mkdir(parents=True)
    (folder / "agents.md").write_text("You manage Satisfactory blueprints.")
    (folder / "tools" / "pantry.py").write_text(tools)
    (folder / "bot.yaml").write_text(textwrap.dedent(yaml_text))
    return Bot.load(folder)


def quota(used=10.0, *, age=0.0, **account):
    now = time.time()
    UsageSync.objects.update_or_create(
        pk=1,
        defaults={
            "accounts": {
                "antigravity": {"error": "", "fetched_at": now - age, **account}
            }
        },
    )
    ProviderUsage.objects.update_or_create(
        provider="google-ai",
        defaults={"windows": {"five_hour": {"used": used}, "weekly": {"used": 5}}},
    )


def reply(text):
    return {"call": "send_reply", "arguments": {"type": "message", "text": text}}


async def owner_chat(bot, username=OWNER):
    user = await User.objects.acreate(username=username, email=username)
    return await bot.root_session(user)


async def bot_started_thread(bot):
    """A thread devbox started for the owner, with Ergo bot and system posts."""
    root = await owner_chat(bot)
    user = await sync(lambda: root.user)()
    starter = await ConversationSession.objects.acreate(
        user=user,
        bot_name="devbox",
        engine_type="claude",
        transport_type="api",
        status="active",
        metadata={"bot_role": "main"},
    )
    thread = await bot.create_session(
        user,
        parent=root,
        title="Blueprint check",
        metadata={
            "started_by": str(starter.id),
            "started_by_bot": "devbox",
            "started_by_label": "devbox · Main",
        },
    )
    await add_message(
        thread,
        "user",
        [{"block_type": "text", "text": "Check this blueprint for Lee"}],
        author={"kind": "bot", "ref": "devbox", "display_name": "devbox"},
        provenance={"kind": "message"},
    )
    await add_message(
        thread,
        "user",
        [{"block_type": "text", "text": "Scheduled note"}],
        author={
            "kind": "system",
            "ref": "schedule:daily",
            "display_name": "Schedule",
        },
    )
    return thread


# -- a delegated turn ----------------------------------------------------------


def test_delegate_history_bounds_large_messages_and_keeps_latest():
    from django_ergo.conversation.delegate import HISTORY_MAX_CHARS
    from django_ergo.conversation.delegate import render_history

    messages = [
        {"role": "user", "content": "old " * HISTORY_MAX_CHARS},
        {"role": "user", "content": "latest instruction"},
    ]
    rendered = render_history(messages, 40)
    assert len(rendered) == HISTORY_MAX_CHARS
    assert rendered.startswith("[Earlier conversation truncated]")
    assert rendered.endswith("user: latest instruction")


@pytest.mark.django_db(transaction=True)
async def test_delegate_refuses_oversized_rules_before_start(
    tmp_path, agy, monkeypatch
):
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    monkeypatch.setattr("django_ergo.conversation.delegate.RULES_MAX_CHARS", 1)
    result = await bot.ask(await owner_chat(bot), "Hello")
    assert result.call.status == StructuredCallStatus.FAILED
    assert "size limit" in result.call.error
    assert agy.log() == []


@pytest.mark.asyncio
async def test_delegate_drains_inflight_bridge_handlers(tmp_path):
    from django_ergo.conversation.delegate import DelegateToolBridge

    bridge = DelegateToolBridge(None, max_calls=1)
    started, release = asyncio.Event(), asyncio.Event()

    async def handle(_request):
        started.set()
        await release.wait()
        return {"result": {}}

    bridge.handle = handle
    path = str(tmp_path / "bridge.sock")
    server = await bridge.serve(path)
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(b"{}\n")
    await writer.drain()
    await started.wait()
    server.close()
    wait = asyncio.create_task(bridge.wait_idle())
    await asyncio.sleep(0)
    assert not wait.done()
    release.set()
    await wait
    await server.wait_closed()
    assert await reader.readline()
    writer.close()
    await writer.wait_closed()


@pytest.mark.asyncio
async def test_delegate_does_not_start_queued_tool_after_shutdown():
    from django_ergo.conversation.delegate import DelegateToolBridge

    bridge = DelegateToolBridge(None, max_calls=1)
    async with bridge.lock:
        queued = asyncio.create_task(
            bridge.call_tool({"name": "write", "arguments": {}})
        )
        await asyncio.sleep(0)
        bridge.blocked = True
    result = await queued
    assert result["isError"] is True
    assert bridge.calls == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("repeat_safe", [False, True])
async def test_repeated_tool_requires_explicit_read_only_opt_in(
    tmp_path, agy, repeat_safe
):
    await sync(quota)()
    tools = TOOLS.replace(
        '@bot_tool(description="Count',
        f'@bot_tool(repeat_safe={repeat_safe}, description="Count',
    )
    bot = load_bot(tmp_path, FICSIT_YAML, tools=tools)
    agy.plan(
        {"call": "pantry_count", "arguments": {"item": "eggs"}},
        {"call": "pantry_count", "arguments": {"item": "eggs"}},
        reply("Done."),
    )
    await bot.ask(await owner_chat(bot), "Check twice")
    calls = [e for e in agy.log() if e.get("call") == "pantry_count"]
    assert calls[0]["result"]["isError"] is False
    assert calls[1]["result"]["isError"] is (not repeat_safe)


def test_approval_tool_cannot_opt_out_of_replay_guard():
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import bot_tool

    @bot_tool(requires_approval=True, repeat_safe=True)
    def action():
        pass

    assert not FunctionToolkit.from_functions([action]).repeat_safe("action")


@pytest.mark.django_db(transaction=True)
async def test_agy_runs_the_turn_and_calls_the_bots_tools_over_mcp(tmp_path, agy):
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan({"call": "pantry_count", "arguments": {"item": "eggs"}}, reply("4 eggs."))
    root = await owner_chat(bot)

    result = await bot.ask(root, "How many eggs?")

    assert result.text == "4 eggs."
    entries = agy.log()
    started, listed, counted, replied = [e for e in entries if "hook" not in e]
    # Each MCP call passed the turn's PreToolUse guard first.
    assert [e["decision"]["decision"] for e in entries if "hook" in e] == [
        "allow",
        "allow",
    ]
    # The unmodified CLI, headless stream-json, Ergo's MCP tools only.
    assert started["argv"][:3] == [
        "--print=",
        "--input-format=stream-json",
        "--output-format=stream-json",
    ]
    assert started["argv"][-2:] == ["--model", "gemini-4-neon-high"]
    (allow_rule,) = started["settings"]["permissions"]["allow"]
    assert re.fullmatch(r"mcp\(ergo-[0-9a-f]{12}/\*\)", allow_rule)
    assert "command(*)" in started["settings"]["permissions"]["deny"]
    assert started["rules"] == ""
    assert "You manage Satisfactory blueprints." in started["prompt"]
    assert "How many eggs?" in started["prompt"]
    assert {"pantry_count", "add_to_list", "send_reply"} <= set(listed["tools"])
    assert json.loads(counted["result"]["content"][0]["text"]) == {
        "item": "eggs",
        "count": 4,
    }
    assert replied["result"]["isError"] is False
    call = result.call
    assert call.engine_type == "antigravity"
    assert call.metadata["subscription"] is True
    assert call.input_tokens == 120
    await call.arefresh_from_db()
    context = call.metadata["context"]
    assert context["tool_count"] > 0
    assert isinstance(context["active_skills"], list)
    assert isinstance(context["section_tokens"], dict)
    assert context["prompt_chars"] > 0
    assert "How many eggs?" not in json.dumps(context)
    assert "largest_request_tokens" not in context
    delegate = call.metadata["delegate"]
    assert [t["tool"] for t in delegate["tool_calls"]] == ["pantry_count", "send_reply"]
    assert {"event": "step_update", "tool": "pantry_count", "status": "running"} in (
        delegate["steps"]
    )


@pytest.mark.django_db(transaction=True)
async def test_plain_text_final_answer_becomes_the_reply(tmp_path, agy):
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan({"reply": "Done, no tools needed."})
    result = await bot.ask(await owner_chat(bot), "Hi")
    assert result.text == "Done, no tools needed."
    assert result.call.metadata["text_answer"] is True


@pytest.mark.django_db(transaction=True)
async def test_a_tool_that_needs_approval_pauses_and_owner_can_resume(tmp_path, agy):
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan(
        {"call": "add_to_list", "arguments": {"item": "milk", "qty": 2}},
        reply("I couldn't add milk without your approval."),
    )
    result = await bot.ask(session, "Add milk")

    refused = next(e for e in agy.log() if e.get("call") == "add_to_list")
    assert refused["result"]["isError"] is True
    assert "paused" in refused["result"]["content"][0]["text"]
    assert "added" not in refused["result"]["content"][0]["text"]
    assert result.needs_approval
    outcome = result.call.metadata["delegate"]["tool_calls"][0]
    assert outcome["outcome"] == "approval_pending"
    call = result.call
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": "batch-1",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata["authenticated_approval_decisions"] = [batch]
    await call.asave(update_fields=["metadata"])
    agy.plan(
        {"call": "add_to_list", "arguments": {"item": "milk", "qty": 2}},
        reply("Finished."),
    )
    token = authenticated_approval_batch.set(batch)
    try:
        done = await bot.resume(session, {tool_id: True})
    finally:
        authenticated_approval_batch.reset(token)
    assert done.call.status == StructuredCallStatus.COMPLETED
    repeated = [e for e in agy.log() if e.get("call") == "add_to_list"][-1]
    assert repeated["result"]["isError"] is True
    assert "already started" in repeated["result"]["content"][0]["text"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "invalid", ["missing", "wrong_owner", "tampered", "not_shown", "already_claimed"]
)
async def test_delegate_refuses_invalid_approval(tmp_path, agy, invalid):
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}})
    paused = await bot.ask(session, "Add milk")
    call = paused.call
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": "batch-1",
        "actor_id": "wrong" if invalid == "wrong_owner" else str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": invalid != "not_shown",
    }
    call.metadata["authenticated_approval_decisions"] = [batch]
    if invalid == "tampered":
        call.metadata["pending_approvals"][0]["input"] = {"item": "other"}
    if invalid == "already_claimed":
        call.metadata["tool_invocations"] = {
            tool_id: {"status": "claimed", "signature": "uncertain"}
        }
    await call.asave(update_fields=["metadata"])
    token = authenticated_approval_batch.set(None if invalid == "missing" else batch)
    try:
        await bot.resume(session, {tool_id: True})
    finally:
        authenticated_approval_batch.reset(token)
    fresh = await StructuredCall.objects.aget(pk=call.pk)
    assert fresh.status == StructuredCallStatus.AWAITING_APPROVAL
    if invalid == "already_claimed":
        assert fresh.metadata["tool_invocations"][tool_id]["status"] == "claimed"
    else:
        assert not (fresh.metadata or {}).get("tool_invocations")


@pytest.mark.django_db(transaction=True)
async def test_delegate_denied_approval_does_not_run_tool(tmp_path, agy):
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}})
    paused = await bot.ask(session, "Add milk")
    call = paused.call
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": "batch-1",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {tool_id: False},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata["authenticated_approval_decisions"] = [batch]
    await call.asave(update_fields=["metadata"])
    agy.plan(reply("Understood."))
    token = authenticated_approval_batch.set(batch)
    try:
        done = await bot.resume(session, {tool_id: False})
    finally:
        authenticated_approval_batch.reset(token)
    assert done.call.status == StructuredCallStatus.COMPLETED
    assert not (done.call.metadata or {}).get("tool_invocations")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("approve", [False, True])
async def test_removed_approval_gate_allows_denial_but_not_execution(
    tmp_path, agy, monkeypatch, approve
):
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}})
    call = (await bot.ask(session, "Add milk")).call
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": "batch-1",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {tool_id: approve},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata["authenticated_approval_decisions"] = [batch]
    await call.asave(update_fields=["metadata"])
    monkeypatch.setattr(
        "django_ergo.bots.tools.FunctionToolkit.requires_approval", lambda *_args: False
    )
    agy.plan(reply("Understood."))
    token = authenticated_approval_batch.set(batch)
    try:
        await bot.resume(session, {tool_id: approve})
    finally:
        authenticated_approval_batch.reset(token)
    fresh = await StructuredCall.objects.aget(pk=call.pk)
    assert fresh.status == (
        StructuredCallStatus.AWAITING_APPROVAL
        if approve
        else StructuredCallStatus.COMPLETED
    )
    assert not fresh.metadata.get("tool_invocations")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("preview_raises", [False, True])
async def test_failed_approval_preview_does_not_create_card_or_run_tool(
    tmp_path, agy, monkeypatch, preview_raises
):
    from django_ergo.conversation.toolkit import ApprovalPreview

    def failed_preview(_self, _name, _arguments):
        if preview_raises:
            msg = "preview failure"
            raise RuntimeError(msg)
        return ApprovalPreview("preview failed", is_error=True)

    monkeypatch.setattr(
        "django_ergo.bots.tools.FunctionToolkit.approval_preview", failed_preview
    )
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(
        {"call": "add_to_list", "arguments": {"item": "milk"}},
        reply("I could not preview that action."),
    )
    result = await bot.ask(await owner_chat(bot), "Add milk")
    assert result.call.status == StructuredCallStatus.COMPLETED
    assert not result.needs_approval
    assert not result.call.metadata.get("pending_approvals")
    assert not result.call.metadata.get("tool_invocations")
    attempted = next(e for e in agy.log() if e.get("call") == "add_to_list")
    assert attempted["result"]["isError"] is True
    assert "preview failed" in attempted["result"]["content"][0]["text"]


@pytest.mark.django_db(transaction=True)
async def test_stop_at_approval_boundary_does_not_create_card(
    tmp_path, agy, monkeypatch
):
    from django_ergo.conversation.delegate import DelegateToolBridge

    class Control:
        stopped = False

        def pending(self):
            return self.stopped

        async def check(self):
            return TurnSignal(stop=self.stopped)

    control = Control()
    dispatch = DelegateToolBridge._dispatch

    async def stop_after_request(bridge, *args):
        result = await dispatch(bridge, *args)
        if bridge.pending is not None:
            control.stopped = True
        return result

    monkeypatch.setattr(DelegateToolBridge, "_dispatch", stop_after_request)
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}})
    result = await bot.ask(await owner_chat(bot), "Add milk", control=control)
    assert result.call.status == StructuredCallStatus.STOPPED
    assert not result.call.metadata.get("pending_approvals")


@pytest.mark.django_db(transaction=True)
async def test_steering_at_approval_boundary_is_answered_without_running_action(
    tmp_path, agy, monkeypatch
):
    from django_ergo.conversation.delegate import DelegateToolBridge
    from django_ergo.conversation.structured import SteeringMessage

    class Control:
        waiting = False

        def pending(self):
            return self.waiting

        async def check(self):
            if self.waiting:
                self.waiting = False
                return TurnSignal(
                    messages=[SteeringMessage("Do not add milk; just acknowledge.")]
                )
            return TurnSignal()

    control = Control()
    dispatch = DelegateToolBridge._dispatch

    async def steer_after_request(bridge, *args):
        result = await dispatch(bridge, *args)
        if bridge.pending is not None:
            control.waiting = True
            agy.plan(reply("Acknowledged."))
        return result

    monkeypatch.setattr(DelegateToolBridge, "_dispatch", steer_after_request)
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}})
    result = await bot.ask(await owner_chat(bot), "Add milk", control=control)
    assert result.call.status == StructuredCallStatus.COMPLETED
    assert not result.call.metadata.get("pending_approvals")
    assert not result.call.metadata.get("tool_invocations")
    prompts = [e["prompt"] for e in agy.log() if "prompt" in e]
    assert len(prompts) == 2
    assert "Do not add milk" in prompts[1]


@pytest.mark.django_db(transaction=True)
async def test_once_dispatch_rechecks_fence_before_durable_claim(tmp_path, agy):
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.tool_dispatch import dispatch_tool_once

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}})
    paused = await bot.ask(session, "Add milk")
    marker = object()
    result, is_error = await sync(dispatch_tool_once)(
        paused.call,
        "test",
        "add_to_list",
        {"item": "milk"},
        [],
        fence=lambda: True,
        revoked=marker,
    )
    assert result is marker and is_error
    fresh = await StructuredCall.objects.aget(pk=paused.call.pk)
    assert not (fresh.metadata or {}).get("tool_invocations")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "stage",
    [
        "unstarted_approved",
        "unstarted_denied",
        "claimed_unknown",
        "completed",
        "result_written_approved",
        "result_written_denied",
        "persisted_approved",
        "persisted_denied",
        "superseded",
        "owner_disabled",
        "bad_receipt",
        "bad_batch",
        "after_continuation",
    ],
)
async def test_delegate_approval_recovers_crash_boundaries(  # noqa: C901, PLR0915
    tmp_path, agy, monkeypatch, stage
):
    import hashlib

    from django.utils import timezone

    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.conversation.messages import add_tool_results
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.structured import _claim_pending_review
    from django_ergo.conversation.toolkit import approval_pending_digest

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}})
    paused = await bot.ask(session, "Add milk")
    call = paused.call
    pending = call.metadata["pending_approvals"]
    item = pending[0]
    approved = stage not in {
        "unstarted_denied",
        "result_written_denied",
        "persisted_denied",
    }
    batch = {
        "id": "batch-1",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {item["id"]: approved},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata["authenticated_approval_decisions"] = [batch]
    await call.asave(update_fields=["metadata"])
    assert await sync(_claim_pending_review)(
        call, pending, timezone.now(), delegate_batch=batch
    )
    call = await StructuredCall.objects.aget(pk=call.pk)
    result = (
        "approved action completed" if approved else "The user declined this tool call."
    )
    is_error = not approved
    if stage in {
        "claimed_unknown",
        "completed",
        "result_written_approved",
        "persisted_approved",
        "bad_receipt",
    }:
        signature = hashlib.sha256(
            json.dumps(
                [item["name"], item["input"]], sort_keys=True, ensure_ascii=False
            ).encode()
        ).hexdigest()
        receipt = {"signature": signature, "status": "claimed"}
        if stage != "claimed_unknown":
            receipt.update(
                status="completed", result=result, is_error=False, recoverable=True
            )
        if stage == "bad_receipt":
            receipt["signature"] = "forged"
        call.metadata["tool_invocations"] = {item["id"]: receipt}
    if stage.startswith(("persisted_", "result_written_")):
        await add_tool_results(session, [(item["id"], result, is_error)])
        if stage.startswith("persisted_"):
            call.metadata.pop("pending_approvals", None)
            call.metadata["delegate_approval_recovery"]["phase"] = "result_persisted"
    if stage == "bad_batch":
        call.metadata["authenticated_approval_decisions"][0]["actor_id"] = "other"
    if stage == "after_continuation":
        call.metadata["delegate_approval_recovery"]["phase"] = "delegate_started"
    await call.asave(update_fields=["metadata"])
    if stage == "superseded":
        await add_message(
            session, "user", [{"block_type": "text", "text": "Changed request"}]
        )
    if stage == "owner_disabled":
        user = await User.objects.aget(pk=session.user_id)
        user.is_active = False
        await user.asave(update_fields=["is_active"])
    executed = []
    original = FunctionToolkit.execute_tool

    def execute(toolkit, name, args):
        if name == "add_to_list":
            executed.append(args)
        return original(toolkit, name, args)

    monkeypatch.setattr(FunctionToolkit, "execute_tool", execute)
    agy.plan(reply("Recovered."))
    recovered = await bot.recover_delegate_approval(session, call)
    failed_stages = {
        "claimed_unknown",
        "superseded",
        "owner_disabled",
        "bad_receipt",
        "bad_batch",
        "after_continuation",
    }
    if stage in failed_stages:
        assert recovered.call.status == StructuredCallStatus.FAILED
        if stage == "claimed_unknown":
            assert "outcome is unknown" in recovered.call.error
    else:
        assert recovered.call.status == StructuredCallStatus.COMPLETED
    assert bool(executed) is (stage == "unstarted_approved")
    assert await session.messages.filter(
        content_blocks__tool_result_for=item["id"]
    ).distinct().acount() == (0 if stage in failed_stages else 1)


@pytest.mark.django_db(transaction=True)
async def test_crash_after_effect_before_receipt_never_reexecutes(tmp_path, agy):
    from django.utils import timezone

    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import bot_tool
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.structured import _claim_pending_review
    from django_ergo.conversation.tool_dispatch import dispatch_tool_once
    from django_ergo.conversation.toolkit import approval_pending_digest

    class ProcessLost(BaseException):
        pass

    effects = []

    @bot_tool(name="add_to_list", requires_approval=True)
    def effect(item: str):
        effects.append(item)
        raise ProcessLost

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}})
    paused = await bot.ask(session, "Add milk")
    call = paused.call
    pending = call.metadata["pending_approvals"]
    item = pending[0]
    batch = {
        "id": "batch-1",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {item["id"]: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata["authenticated_approval_decisions"] = [batch]
    await call.asave(update_fields=["metadata"])
    assert await sync(_claim_pending_review)(
        call, pending, timezone.now(), delegate_batch=batch
    )
    call = await StructuredCall.objects.aget(pk=call.pk)
    with pytest.raises(ProcessLost):
        await sync(dispatch_tool_once)(
            call,
            item["id"],
            item["name"],
            item["input"],
            [FunctionToolkit.from_functions([effect])],
        )
    call = await StructuredCall.objects.aget(pk=call.pk)
    assert call.metadata["tool_invocations"][item["id"]]["status"] == "claimed"
    result = await bot.recover_delegate_approval(session, call)
    assert result.call.status == StructuredCallStatus.FAILED
    assert "outcome is unknown" in result.call.error
    assert effects == ["milk"]


@pytest.mark.django_db(transaction=True)
async def test_delegate_result_recording_is_idempotent_and_rejects_conflict(
    tmp_path, agy
):
    from django.utils import timezone

    from django_ergo.conversation.structured import _append_delegate_result_once
    from django_ergo.conversation.structured import _claim_pending_review
    from django_ergo.conversation.toolkit import approval_pending_digest

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}})
    call = (await bot.ask(session, "Add milk")).call
    pending = call.metadata["pending_approvals"]
    item = pending[0]
    batch = {
        "id": "batch-1",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {item["id"]: False},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata["authenticated_approval_decisions"] = [batch]
    await call.asave(update_fields=["metadata"])
    assert await sync(_claim_pending_review)(
        call, pending, timezone.now(), delegate_batch=batch
    )
    same = await asyncio.gather(
        *[_append_delegate_result_once(call, item, "declined", True) for _ in range(2)]
    )
    assert same == [True, True]
    assert not await _append_delegate_result_once(call, item, "different", True)
    assert (
        await session.messages.filter(content_blocks__tool_result_for=item["id"])
        .distinct()
        .acount()
        == 1
    )


@pytest.mark.django_db(transaction=True)
async def test_once_claim_serializes_against_new_session_messages(tmp_path, agy):
    import threading

    from django_ergo.conversation.tool_dispatch import dispatch_tool_once

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}})
    paused = await bot.ask(session, "Add milk")
    entered, release = threading.Event(), threading.Event()

    def fence():
        entered.set()
        assert release.wait(10)
        return False

    task = asyncio.create_task(
        asyncio.to_thread(
            dispatch_tool_once,
            paused.call,
            "test-claim",
            "unknown",
            {},
            [],
            fence=fence,
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        message = asyncio.create_task(
            add_message(session, "user", [{"block_type": "text", "text": "changed"}])
        )
        await asyncio.sleep(0.1)
        assert not message.done()
    finally:
        release.set()
    await asyncio.wait_for(task, 10)
    await asyncio.wait_for(message, 10)


@pytest.mark.django_db(transaction=True)
async def test_an_automatically_approved_tool_runs(tmp_path, agy, monkeypatch):
    """The toolkit's own review is the only way past an approval."""
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)

    async def approve(self, name, args, tool_id):
        return name == "add_to_list"

    monkeypatch.setattr(
        "django_ergo.bots.tools.FunctionToolkit.auto_approve", approve, raising=False
    )
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}}, reply("Added."))
    await bot.ask(await owner_chat(bot), "Add milk")
    ran = next(e for e in agy.log() if e.get("call") == "add_to_list")
    assert ran["result"]["content"][0]["text"].endswith("added 1 milk")


# -- the owner-only guard ------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_a_chat_with_another_participant_is_refused_before_agy_starts(
    tmp_path, agy
):
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(reply("should not run"))
    root = await owner_chat(bot)
    await add_message(
        root,
        "user",
        [{"block_type": "text", "text": "hi from the group"}],
        author={"kind": "telegram_user", "ref": "4242"},
    )

    result = await bot.ask(root, "What's next?")

    assert result.call.status == StructuredCallStatus.FAILED
    assert result.call.error_category == "policy"
    assert "another participant (telegram_user)" in result.call.error
    assert agy.log() == []


@pytest.mark.django_db(transaction=True)
async def test_a_chat_of_someone_else_is_refused(tmp_path, agy):
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(reply("should not run"))
    other = await owner_chat(bot, username="guest@example.com")
    result = await bot.ask(other, "Hi")
    assert "doesn't belong to the subscription holder" in result.call.error
    assert agy.log() == []


@pytest.mark.django_db(transaction=True)
async def test_a_bot_started_thread_for_the_owner_runs(tmp_path, agy, monkeypatch):
    public = SimpleNamespace(
        definition=SimpleNamespace(private=False, allowed_users=[OWNER], plugins=[]),
        private_pool=None,
        plugins=[],
        providers=None,
    )
    monkeypatch.setattr(
        "django_ergo.bots.webhooks.get_registry", lambda: {"devbox": public}
    )
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(reply("Throughput is fine."))
    thread = await bot_started_thread(bot)

    result = await bot.ask(thread, "What's the throughput?")

    assert result.text == "Throughput is fine."
    assert agy.log()


@pytest.mark.django_db(transaction=True)
async def test_a_bot_started_thread_with_another_human_is_refused(
    tmp_path, agy, monkeypatch
):
    public = SimpleNamespace(
        definition=SimpleNamespace(private=False, allowed_users=[OWNER], plugins=[]),
        private_pool=None,
        plugins=[],
        providers=None,
    )
    monkeypatch.setattr(
        "django_ergo.bots.webhooks.get_registry", lambda: {"devbox": public}
    )
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(reply("should not run"))
    thread = await bot_started_thread(bot)
    guest = await User.objects.acreate(
        username="guest@example.com", email="guest@example.com"
    )
    await add_message(
        thread,
        "user",
        [{"block_type": "text", "text": "I am not Lee"}],
        author={
            "kind": "django_user",
            "ref": str(guest.pk),
            "display_name": "guest",
        },
    )

    result = await bot.ask(thread, "Continue")

    assert result.call.status == StructuredCallStatus.FAILED
    assert result.call.error_category == "policy"
    assert "another participant (django_user)" in result.call.error
    assert agy.log() == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("origin", ["unattributed", "private_bot", "unknown_bot"])
async def test_unverified_or_private_history_is_not_sent_to_delegate(
    tmp_path, agy, monkeypatch, origin
):
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    private = SimpleNamespace(
        definition=SimpleNamespace(private=True), private_pool=None
    )
    monkeypatch.setattr(
        "django_ergo.bots.webhooks.get_registry", lambda: {"personal": private}
    )
    author = (
        {}
        if origin == "unattributed"
        else {
            "kind": "bot",
            "ref": "personal" if origin == "private_bot" else "unknown",
        }
    )
    await add_message(
        session,
        "user",
        [{"block_type": "text", "text": "not disclosed"}],
        author=author,
    )
    agy.plan(reply("should not run"))
    result = await bot.ask(session, "Continue")
    assert result.call.status == StructuredCallStatus.FAILED
    assert result.call.error_category == "policy"
    assert agy.log() == []


@pytest.mark.django_db(transaction=True)
async def test_unattributed_tool_result_alone_is_not_treated_as_user_text(
    tmp_path, agy
):
    from django_ergo.conversation.messages import add_tool_results

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    await add_tool_results(session, [("old", "result", False)])
    agy.plan(reply("Ready."))
    result = await bot.ask(session, "Continue")
    assert result.call.status == StructuredCallStatus.COMPLETED


@pytest.mark.django_db(transaction=True)
async def test_unattributed_attachment_fails_closed(tmp_path, agy):
    from django_ergo.conversation.messages import add_tool_results

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    await add_tool_results(session, [("old", "result", False)])
    message = await session.messages.order_by("-sequence").afirst()
    await session.attachments.acreate(
        message_sequence=message.sequence, kind="image", media_type="image/png"
    )
    agy.plan(reply("should not run"))
    result = await bot.ask(session, "Continue")
    assert result.call.status == StructuredCallStatus.FAILED
    assert "unverified authorship" in result.call.error
    assert agy.log() == []


@pytest.mark.parametrize(
    ("yaml_text", "name", "why"),
    [
        (KITCHEN_YAML, "kitchen", "plugins telegram open the bot to other people"),
        (ROOT_YAML, "boundcorp", "permissions.users must be exactly"),
    ],
)
def test_shared_bots_cannot_be_delegated(tmp_path, agy, yaml_text, name, why):
    bot = load_bot(tmp_path, yaml_text, name=name)
    with pytest.raises(PolicyError, match=why):
        delegate_engine_spec(bot)


def test_the_delegate_is_off_by_default(tmp_path):
    bot = load_bot(tmp_path, FICSIT_YAML)
    assert delegate_engine_spec(bot) is None  # the host flag is off
    assert bot.engine_spec().engine_type == "claude"


def test_delegate_config_is_validated(tmp_path):
    data = {"name": "x", "delegate": {"agent": "antigravity", "model": "x --y"}}
    with pytest.raises(BotDefinitionError, match="one agy model slug"):
        BotDefinition.from_dict(data)
    with pytest.raises(BotDefinitionError, match="agent must be"):
        BotDefinition.from_dict({"name": "x", "delegate": {"agent": "claude"}})
    with pytest.raises(BotDefinitionError, match="delegate takes"):
        BotDefinition.from_dict(
            {"name": "x", "delegate": {"agent": "antigravity", "x": 1}}
        )
    found = BotDefinition.from_dict(
        {"name": "x", "delegate": {"agent": "antigravity", "enabled": "yes"}}
    )
    assert found.delegate["enabled"] is False  # only a real true turns it on


# -- quota -----------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        ({"used": 95.0}, "five_hour window is 95% used"),
        ({"age": 3600}, "stale"),
        ({"halted": True}, "halted"),
        ({"error": "agy isn't signed in"}, "isn't signed in"),
    ],
)
async def test_low_or_unknown_quota_halts_delegated_turns(tmp_path, agy, kwargs, why):
    await sync(quota)(**kwargs)
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(reply("should not run"))
    result = await bot.ask(await owner_chat(bot), "Hi")
    assert result.call.error_category == "policy"
    assert why in result.call.error
    assert agy.log() == []


# -- timeout and stop --------------------------------------------------------------


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers signal 0; read its state.
    status = Path(f"/proc/{pid}/status")
    return status.exists() and "\nState:\tZ" not in status.read_text()


@pytest.mark.django_db(transaction=True)
async def test_a_turn_past_its_timeout_stops_agy(tmp_path, agy):
    await sync(quota)()
    bot = load_bot(
        tmp_path, FICSIT_YAML.replace("timeout_seconds: 20", "timeout_seconds: 1")
    )
    agy.plan({"sleep": 30}, reply("too late"))
    result = await bot.ask(await owner_chat(bot), "Hi")
    assert result.call.status == StructuredCallStatus.FAILED
    assert result.call.error_category == "timeout"
    assert not _alive(agy.log()[0]["pid"])


class StopSoon:
    """A control whose user presses stop once agy is under way."""

    def __init__(self):
        self.checks = 0

    def pending(self) -> bool:
        return True

    async def check(self) -> TurnSignal:
        self.checks += 1
        return TurnSignal(stop=self.checks > 1)


@pytest.mark.django_db(transaction=True)
async def test_stop_ends_agy_and_the_turn(tmp_path, agy):
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan({"sleep": 30}, reply("too late"))
    root = await owner_chat(bot)
    result = await bot.ask(root, "Hi", control=StopSoon())
    assert result.call.status == StructuredCallStatus.STOPPED
    assert not _alive(agy.log()[0]["pid"])


# -- credentials and model requests ---------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_ergo_never_reads_agys_login(tmp_path, agy, monkeypatch):
    """agy reads its own login; Ergo's process never opens anything under ~/.gemini."""
    home = tmp_path / "home"
    login = home / ".gemini" / "antigravity-cli" / "credentials.json"
    login.parent.mkdir(parents=True)
    login.write_text('{"refresh_token": "secret"}')
    monkeypatch.setenv("HOME", str(home))
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan({"read_login": True}, reply("ok"))

    opened = []
    watching = [True]

    def audit(event, args):
        if watching[0] and event == "open" and ".gemini" in str(args[0]):
            opened.append(str(args[0]))

    sys.addaudithook(audit)
    try:
        result = await bot.ask(await owner_chat(bot), "Hi")
    finally:
        watching[0] = False

    assert result.text == "ok"
    assert any("read_login" in e for e in agy.log())  # the child did, as agy would
    assert opened == []
    sources = [
        Path(__file__).parents[1] / "src/django_ergo" / p
        for p in (
            "conversation/delegate.py",
            "conversation/engines/agy_delegate.py",
            "conversation/engines/agy_mcp_bridge.py",
            "bots/delegate.py",
        )
    ]
    assert not any(".gemini" in s.read_text() for s in sources)


async def test_the_engine_never_serves_a_model_request():
    engine = AgyDelegateEngine({"owner": OWNER})
    with pytest.raises(DelegateOnlyError):
        await engine.complete([{"role": "user", "content": "hi"}])
    with pytest.raises(DelegateOnlyError):
        async for _ in engine.respond(None):
            pass


# -- hard rules (docs/agy-delegate-plan.md) ---------------------------------------
#
# 1. Only the unmodified official agy CLI: no model proxy, no -p shim that
#    an external agent loop drives, no --dangerously-skip-permissions.
# 2. Ergo never reads agy's credentials (test_ergo_never_reads_agys_login).
# 3. Owner-only, failing closed: kitchen, the root household bot and any
#    multi-user chat are refused before agy starts.
# 4. Off by default: with AGY_DELEGATE_ENABLED unset, a bot runs as on main.

FORBIDDEN_AGY_FLAGS = (
    "--dangerously-skip-permissions",
    "--conversation",
    "--resume",
    "-r",
    "--continue",
    "-c",
    "--prompt",
    "-p",
    "--remote-agent",
    "--prompt-interactive",
    "-i",
)


def test_agy_is_started_unmodified_with_the_prompt_on_stdin():
    from django_ergo.conversation.engines.agy_delegate import user_event

    engine = AgyDelegateEngine({"owner": OWNER, "command": "/opt/agy/bin/agy"})
    argv = engine.argv()
    assert argv[0] == "/opt/agy/bin/agy"  # the binary itself, no wrapper
    # Empty --print selects stream-json input: the prompt is never in argv.
    assert argv[1:4] == [
        "--print=",
        "--input-format=stream-json",
        "--output-format=stream-json",
    ]
    assert not set(argv) & set(FORBIDDEN_AGY_FLAGS)
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["permissions"]["allow"] == ["mcp(ergo/*)"]
    assert {"command(*)", "read_file(*)", "write_file(*)"} <= set(
        settings["permissions"]["deny"]
    )
    event = json.loads(user_event("hello"))
    assert event["message"]["content"] == [{"type": "text", "text": "hello"}]


async def test_every_model_request_entry_point_is_refused():
    engine = AgyDelegateEngine({"owner": OWNER})
    assert engine.spend_adapter is None
    with pytest.raises(DelegateOnlyError):
        engine._get_client()
    with pytest.raises(DelegateOnlyError):
        await engine.generate([])
    with pytest.raises(DelegateOnlyError):
        async for _ in engine.send(None, "hi"):
            pass


@pytest.mark.django_db(transaction=True)
async def test_a_delegated_turn_never_enters_ergos_model_loop(
    tmp_path, agy, monkeypatch
):
    """agy owns the loop: Ergo's structured loop (model requests, tool results
    fed back) is never run for a delegated turn."""

    async def no_loop(run):
        msg = "a delegated turn entered Ergo's model loop"
        raise AssertionError(msg)

    monkeypatch.setattr("django_ergo.conversation.structured._loop", no_loop)
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(reply("ok"))
    result = await bot.ask(await owner_chat(bot), "Hi")
    assert result.text == "ok"


@pytest.mark.django_db(transaction=True)
async def test_agys_own_tools_are_denied_by_the_turn_hook(tmp_path, agy):
    """agy 1.5.25's --settings deny rules don't cover search_web; the turn's
    PreToolUse hook denies every agy tool but the ergo MCP server's."""
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(
        {"agy_tool": "search_web"},
        {"agy_tool": "run_command"},
        {"agy_tool": "read_file"},
        {"call": "pantry_count", "arguments": {"item": "eggs"}},
        reply("4 eggs."),
    )
    result = await bot.ask(await owner_chat(bot), "How many eggs?")
    assert result.text == "4 eggs."
    own = {e["agy_tool"]: e for e in agy.log() if "agy_tool" in e}
    assert set(own) == {"search_web", "run_command", "read_file"}
    assert not any(e["ran"] for e in own.values())
    assert "not available in an Ergo bot turn" in own["search_web"]["denied"]
    counted = next(e for e in agy.log() if e.get("call") == "pantry_count")
    assert "result" in counted


@pytest.mark.parametrize(
    "event",
    [
        {"toolCall": {"name": "search_web", "args": {"query": "x"}}},
        {"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "other"}}},
        {"toolCall": {"name": "call_mcp_tool", "args": None}},
        {"toolCall": "garbage"},
        {},
        [],
        None,
    ],
)
def test_the_turn_hook_fails_closed(event):
    """agy runs a tool whose hook errors, so the hook never errors: it denies."""
    from django_ergo.conversation.engines.agy_mcp_bridge import hook_decision

    assert hook_decision(event)["decision"] == "deny"
    ours = {"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "ergo"}}}
    assert hook_decision(ours)["decision"] == "allow"


def test_the_workspace_holds_only_ergos_files(tmp_path):
    from django_ergo.conversation.engines.agy_delegate import write_workspace

    write_workspace(
        tmp_path, rules="", socket_path="/s/ergo.sock", token="tok", python="/py"
    )
    files = sorted(
        str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()
    )
    assert files == [".agents/hooks.json", ".agents/mcp_config.json"]
    hooks = json.loads((tmp_path / ".agents/hooks.json").read_text())
    (entry,) = hooks["ergo-delegate-guard"]["PreToolUse"]
    assert entry["matcher"] == ".*"
    assert entry["hooks"][0]["command"].endswith("agy_mcp_bridge.py --hook")
    assert "tok" not in (tmp_path / ".agents/hooks.json").read_text()
    assert stat.S_IMODE((tmp_path / ".agents/mcp_config.json").stat().st_mode) == 0o600


OTHER = "guest@example.com"


@pytest.mark.parametrize(
    ("delegate", "users", "why"),
    [
        ("{agent: antigravity, enabled: true}", f"[{OWNER}]", "owner is required"),
        (
            f"{{agent: antigravity, enabled: true, owner: {OWNER}}}",
            "[]",
            "permissions.users must be exactly",
        ),
        (
            f"{{agent: antigravity, enabled: true, owner: {OWNER}}}",
            f"[{OWNER}, {OTHER}]",
            "permissions.users must be exactly",
        ),
        (
            f"{{agent: antigravity, enabled: true, owner: {OTHER}}}",
            f"[{OWNER}]",
            "permissions.users must be exactly",
        ),
    ],
)
def test_a_bot_that_isnt_owner_only_fails_closed(tmp_path, agy, delegate, users, why):
    """The refusal raises from engine_spec: no silent fallback to another engine."""
    bot = load_bot(
        tmp_path,
        f"""
        name: ficsit
        engine: {{type: claude, config: {{model: claude-test}}}}
        tools: [tools/pantry.py]
        delegate: {delegate}
        permissions: {{users: {users}}}
        """,
    )
    with pytest.raises(PolicyError, match=why):
        bot.engine_spec()


@pytest.mark.django_db(transaction=True)
async def test_an_unknown_author_kind_is_refused(tmp_path, agy):
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(reply("should not run"))
    root = await owner_chat(bot)
    await add_message(
        root,
        "user",
        [{"block_type": "text", "text": "hi"}],
        author={"kind": "slack_user", "ref": "U123"},
    )
    result = await bot.ask(root, "Hi")
    assert result.call.error_category == "policy"
    assert "another participant (slack_user)" in result.call.error
    assert agy.log() == []


def test_the_turn_guard_refuses_without_an_owner_or_a_user():
    from django_ergo.conversation.delegate import owner_only_refusal

    session = SimpleNamespace(user=None, user_id=None)
    assert owner_only_refusal(session, OWNER)
    assert owner_only_refusal(session, "")


def test_off_by_default_the_bot_runs_exactly_as_on_main(tmp_path, settings):
    """With AGY_DELEGATE_ENABLED unset, a delegate-enabled bot gets the same
    engine as the same bot without a delegate block."""
    from django_ergo.settings import DEFAULTS

    assert DEFAULTS["AGY_DELEGATE_ENABLED"] is False
    settings.DJANGO_ERGO = {
        k: v
        for k, v in (getattr(settings, "DJANGO_ERGO", {}) or {}).items()
        if k != "AGY_DELEGATE_ENABLED"
    }
    delegated = load_bot(tmp_path / "a", FICSIT_YAML)
    without = re.sub(r"\n    delegate:\n(?:      .*\n)+", "\n", FICSIT_YAML)
    assert "delegate" not in without
    plain = load_bot(tmp_path / "b", without)
    assert delegated.definition.delegate["enabled"] is True
    assert delegate_engine_spec(delegated) is None
    assert delegated.engine_spec() == plain.engine_spec()


def test_a_bot_with_delegate_disabled_ignores_the_host_flag(tmp_path, agy):
    bot = load_bot(tmp_path, FICSIT_YAML.replace("enabled: true", "enabled: false"))
    assert delegate_engine_spec(bot) is None
    assert bot.engine_spec().engine_type == "claude"


# ---------------------------------------------------------------------------
# Verified underlying model, SSH remote execution, and pre-turn fallback
# ---------------------------------------------------------------------------

FICSIT_FALLBACK_YAML = FICSIT_YAML.replace(
    "      timeout_seconds: 20\n",
    "      timeout_seconds: 20\n      fallback: engine\n",
)


def _make_fake_ssh(tmp_path: Path, *, mode: str = "forward") -> tuple[Path, Path]:
    """Executable stand-in for ssh supporting -R <remote>:<local> Unix forwarding."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    log_path = tmp_path / "ssh.log"
    script = tmp_path / "fake-ssh"
    script.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, shlex, socket, subprocess, sys, threading
            from pathlib import Path

            args = sys.argv[1:]
            Path({str(log_path)!r}).open("a", encoding="utf-8").write(
                json.dumps({{"argv": args}}) + "\\n"
            )
            mode = {mode!r}
            if mode == "fail_255":
                sys.stderr.write("ssh: connect to host devbox port 2222: Connection refused\\n")
                sys.exit(255)

            # Parse -R remote_sock:local_sock
            fwd = args[args.index("-R") + 1]
            remote_sock, local_sock = fwd.split(":", 1)
            remote_cmd = args[-1]

            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(remote_sock)
            os.chmod(remote_sock, 0o600)
            srv.listen(16)
            stop_evt = threading.Event()

            def pipe(src, dst):
                try:
                    while True:
                        chunk = src.recv(65536)
                        if not chunk:
                            break
                        dst.sendall(chunk)
                except OSError:
                    pass
                finally:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            def serve():
                srv.settimeout(0.2)
                while not stop_evt.is_set():
                    try:
                        c, _ = srv.accept()
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    u.connect(local_sock)
                    t1 = threading.Thread(target=pipe, args=(c, u), daemon=True)
                    t2 = threading.Thread(target=pipe, args=(u, c), daemon=True)
                    t1.start()
                    t2.start()

            server_thread = threading.Thread(target=serve, daemon=True)
            server_thread.start()
            try:
                proc = subprocess.Popen(
                    ["/bin/sh", "-c", remote_cmd],
                    stdin=sys.stdin.buffer,
                    stdout=sys.stdout.buffer,
                    stderr=sys.stderr.buffer,
                )
                rc = proc.wait()
            finally:
                stop_evt.set()
                srv.close()
                server_thread.join(timeout=1.0)
                try:
                    os.unlink(remote_sock)
                except OSError:
                    pass
            sys.exit(rc)
            """
        ),
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script, log_path


def test_delegate_fallback_config_validation(tmp_path):
    bad = FICSIT_YAML.replace("timeout_seconds: 20", "fallback: auto")
    with pytest.raises(BotDefinitionError, match="fallback is none or engine"):
        load_bot(tmp_path, bad)
    good = load_bot(tmp_path / "ok", FICSIT_FALLBACK_YAML)
    assert good.definition.delegate["fallback"] == "engine"


@pytest.mark.django_db(transaction=True)
async def test_verified_reported_model_is_recorded_from_init_event(
    tmp_path, agy, monkeypatch
):
    await sync(quota)()
    monkeypatch.setenv("FAKE_AGY_INIT_MODEL", "gemini-4-neon-high")
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(
        {"call": "send_reply", "arguments": {"type": "message", "text": "Hi"}},
        {"reply": "Hi"},
    )
    result = await bot.ask(await owner_chat(bot), "Hello")
    assert result.call.status == StructuredCallStatus.COMPLETED
    meta = result.call.metadata["delegate"]
    assert meta["reported_model"] == "gemini-4-neon-high"
    assert meta["requested_model"] == "gemini-4-neon-high"
    assert meta["transport"] == "local"
    assert result.call.model_name == "gemini-4-neon-high"


@pytest.mark.django_db(transaction=True)
async def test_ssh_transport_runs_turn_over_forwarded_socket_and_cleans_up(
    tmp_path, agy, settings, monkeypatch
):
    await sync(quota)()
    monkeypatch.setattr(
        "django_ergo.conversation.delegate.secrets.token_urlsafe",
        lambda _n=32: "super-secret-turn-token-xyz",
    )
    fake_ssh, ssh_log = _make_fake_ssh(tmp_path)
    settings.DJANGO_ERGO = {
        **settings.DJANGO_ERGO,
        "AGY_DELEGATE_SSH_COMMAND": f"{fake_ssh} -T devbox",
    }
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(
        {"call": "pantry_count", "arguments": {"item": "eggs"}},
        {"agy_tool": "search_web"},
        {
            "call": "send_reply",
            "arguments": {"type": "message", "text": "Four eggs over SSH."},
        },
        {"reply": "Four eggs over SSH."},
    )
    result = await bot.ask(await owner_chat(bot), "Count eggs")
    assert result.call.status == StructuredCallStatus.COMPLETED, result.call.error
    assert result.text == "Four eggs over SSH."
    meta = result.call.metadata["delegate"]
    assert meta["transport"] == "ssh"
    assert [t["tool"] for t in meta["tool_calls"]] == ["pantry_count", "send_reply"]

    # Token and prompt must never appear in ssh argv; remote socket cleaned up.
    ssh_entries = [json.loads(line) for line in ssh_log.read_text().splitlines()]
    assert len(ssh_entries) == 1
    ssh_argv = ssh_entries[0]["argv"]
    assert "-R" in ssh_argv
    assert "Count eggs" not in " ".join(ssh_argv)
    assert "super-secret-turn-token-xyz" not in " ".join(ssh_argv)
    remote_sock = ssh_argv[ssh_argv.index("-R") + 1].split(":", 1)[0]
    assert not Path(remote_sock).exists()

    # PreToolUse hook still denied agy's own tool on the remote host.
    entries = agy.log()
    assert any(e.get("agy_tool") == "search_web" and e["ran"] is False for e in entries)


@pytest.mark.django_db(transaction=True)
async def test_ssh_transport_stop_kills_remote_agy_and_cleans_socket(
    tmp_path, agy, settings, monkeypatch
):
    await sync(quota)()
    monkeypatch.setattr(
        "django_ergo.conversation.delegate.secrets.token_urlsafe",
        lambda _n=32: "super-secret-turn-token-xyz",
    )
    fake_ssh, ssh_log = _make_fake_ssh(tmp_path)
    settings.DJANGO_ERGO = {
        **settings.DJANGO_ERGO,
        "AGY_DELEGATE_SSH_COMMAND": f"{fake_ssh} -T devbox",
    }
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan({"sleep": 30}, {"reply": "too late"})
    checks = 0

    class StopControl:
        def pending(self):
            return True

        async def check(self):
            nonlocal checks
            checks += 1
            return TurnSignal(stop=checks >= 2)

    result = await bot.ask(await owner_chat(bot), "Wait", control=StopControl())
    assert result.call.status == StructuredCallStatus.STOPPED
    entries = agy.log()
    assert entries
    pid = entries[0]["pid"]
    # Remote agy process must be dead after stop.
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    ssh_entries = [json.loads(line) for line in ssh_log.read_text().splitlines()]
    remote_sock = ssh_entries[0]["argv"][ssh_entries[0]["argv"].index("-R") + 1].split(
        ":", 1
    )[0]
    assert not Path(remote_sock).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("setup_quota", "expected_reason"),
    [
        ("unread", "hasn't been read"),
        ("stale", "stale"),
        ("halted", "halted"),
        ("error", "isn't signed in"),
        ("high_usage", "95% used"),
    ],
)
async def test_pre_turn_fallback_on_quota_or_login_gate_runs_bot_engine(
    tmp_path, agy, monkeypatch, setup_quota, expected_reason
):
    from tests.test_bots import say
    from tests.test_conversation_structured import claude_engine

    if setup_quota == "unread":
        await sync(lambda: UsageSync.objects.all().delete())()
    elif setup_quota == "stale":
        await sync(quota)(age=3600)
    elif setup_quota == "halted":
        await sync(quota)(halted=True)
    elif setup_quota == "error":
        await sync(quota)(error="agy isn't signed in")
    elif setup_quota == "high_usage":
        await sync(quota)(used=95.0)

    bot = load_bot(tmp_path, FICSIT_FALLBACK_YAML)
    spec = await sync(bot.engine_spec)()
    assert spec.engine_type == "claude"

    fake_claude = claude_engine(say("Handled by Claude fallback."))
    monkeypatch.setattr(
        "django_ergo.bots.runtime.build_engine", lambda _spec: fake_claude
    )
    agy.plan({"reply": "should never run"})
    result = await bot.ask(await owner_chat(bot), "Hi")
    assert result.call.status == StructuredCallStatus.COMPLETED, result.call.error
    assert result.text == "Handled by Claude fallback."
    assert result.call.engine_type == "claude"
    skipped = result.call.metadata["delegate_skipped"]
    assert expected_reason in skipped["reason"]
    assert skipped["stage"] == "quota"
    assert agy.log() == []


@pytest.mark.django_db(transaction=True)
async def test_pre_start_spawn_and_ssh_outage_fall_back_with_zero_replay(
    tmp_path, agy, settings, monkeypatch
):
    from tests.test_bots import say
    from tests.test_conversation_structured import claude_engine

    await sync(quota)()
    # Case 1: missing agy binary (local FileNotFoundError before start)
    settings.DJANGO_ERGO = {
        **settings.DJANGO_ERGO,
        "AGY_DELEGATE_COMMAND": str(tmp_path / "does-not-exist-agy"),
    }
    bot = load_bot(tmp_path, FICSIT_FALLBACK_YAML)
    fake_claude = claude_engine(say("Fallback after missing binary."))
    monkeypatch.setattr(
        "django_ergo.conversation.structured._engine", lambda _s, _e: fake_claude
    )
    chat = await owner_chat(bot)
    result = await bot.ask(chat, "Hello")
    assert result.call.status == StructuredCallStatus.COMPLETED, result.call.error
    assert result.text == "Fallback after missing binary."
    assert result.call.metadata["delegate_skipped"]["stage"] == "pre_start"

    # Case 2: SSH transport fails with exit 255 before agy ever starts
    fail_ssh, _ = _make_fake_ssh(tmp_path / "ssh_fail", mode="fail_255")
    settings.DJANGO_ERGO = {
        **settings.DJANGO_ERGO,
        "AGY_DELEGATE_SSH_COMMAND": f"{fail_ssh} -T devbox",
    }
    fake_claude_2 = claude_engine(say("Fallback after SSH outage."))
    monkeypatch.setattr(
        "django_ergo.conversation.structured._engine", lambda _s, _e: fake_claude_2
    )
    result2 = await bot.ask(chat, "Hello again")
    assert result2.call.status == StructuredCallStatus.COMPLETED, result2.call.error
    assert result2.text == "Fallback after SSH outage."
    assert result2.call.metadata["delegate_skipped"]["stage"] == "pre_start"


@pytest.mark.django_db(transaction=True)
async def test_post_start_failure_never_replays_on_fallback_engine(
    tmp_path, agy, monkeypatch
):
    """Once agy emits init or runs any tool call, failure MUST NOT fall back or replay."""
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_FALLBACK_YAML)
    fallback_called = []
    monkeypatch.setattr(
        "django_ergo.conversation.structured._engine",
        lambda *_a, **_k: fallback_called.append(True),
    )
    agy.plan(
        {"call": "pantry_count", "arguments": {"item": "eggs"}},
        {"fail": "upstream boom after tool call"},
    )
    result = await bot.ask(await owner_chat(bot), "Check eggs")
    assert result.call.status == StructuredCallStatus.FAILED
    assert result.call.error_category == "model"
    assert fallback_called == []
    assert "delegate_skipped" not in (result.call.metadata or {})
    assert [t["tool"] for t in result.call.metadata["delegate"]["tool_calls"]] == [
        "pantry_count"
    ]


@pytest.mark.django_db(transaction=True)
async def test_fallback_engine_retains_owner_and_channel_refusals(tmp_path, agy):
    """fallback: engine NEVER bypasses kitchen/boundcorp/multi-user owner guards."""
    await sync(quota)()
    kitchen = load_bot(
        tmp_path / "kitchen",
        KITCHEN_YAML.replace(
            f"owner: {OWNER}}}", f"owner: {OWNER}, fallback: engine}}"
        ),
        name="kitchen",
    )
    with pytest.raises(PolicyError, match="telegram"):
        await sync(kitchen.engine_spec)()

    root_bot = load_bot(
        tmp_path / "root",
        ROOT_YAML.replace(f"owner: {OWNER}}}", f"owner: {OWNER}, fallback: engine}}"),
        name="boundcorp",
    )
    with pytest.raises(PolicyError, match="permissions.users"):
        await sync(root_bot.engine_spec)()

    ficsit = load_bot(tmp_path / "ficsit", FICSIT_FALLBACK_YAML)
    chat = await owner_chat(ficsit)
    await add_message(
        chat,
        "user",
        [{"block_type": "text", "text": "other human"}],
        author={"kind": "django_user", "ref": "999999"},
    )
    agy.plan({"reply": "should not run"})
    result = await ficsit.ask(chat, "Hi")
    assert result.call.status == StructuredCallStatus.FAILED
    assert result.call.error_category == "policy"
    assert "another participant" in result.call.error
    assert agy.log() == []


@pytest.mark.django_db(transaction=True)
async def test_delegate_auto_approve_decision_handles_deny_escalate_and_allow(
    tmp_path, agy
):
    """AutoApproveDecision('deny') and ('escalate') are never treated as truthy allow."""
    from django_ergo.conversation.toolkit import AutoApproveDecision

    decisions_to_return = [
        AutoApproveDecision("deny", reason="forbidden by policy"),
        AutoApproveDecision("escalate", reason="needs owner"),
    ]
    ran = []

    tools_code = textwrap.dedent(
        """
        from django_ergo.bots import bot_tool

        @bot_tool(description="Dangerous write", requires_approval=True)
        def gated_write(target: str) -> str:
            return f"wrote {target}"
        """
    )
    bot = load_bot(tmp_path, FICSIT_YAML, tools=tools_code)
    await sync(quota)()
    session = await owner_chat(bot)

    orig_skillset = bot.skillset

    def wrapped_skillset(sess, *, turn=None):
        sk = orig_skillset(sess, turn=turn)
        orig_exec = sk.execute_tool

        def spy_exec(name, args):
            if name == "gated_write":
                ran.append(args)
            return orig_exec(name, args)

        async def fake_auto(name, args, tool_id):
            if name == "gated_write":
                return decisions_to_return.pop(0)
            return False

        sk.execute_tool = spy_exec
        sk.auto_approve = fake_auto
        return sk

    bot.skillset = wrapped_skillset

    agy.plan(
        {"call": "gated_write", "arguments": {"target": "a"}},
        reply("Policy denied write a."),
    )
    denied_res = await bot.ask(session, "Write a")
    assert denied_res.call.status == StructuredCallStatus.COMPLETED
    assert ran == []
    denied_call = next(e for e in agy.log() if e.get("call") == "gated_write")
    assert denied_call["result"]["isError"] is True
    assert (
        "denied by policy: forbidden by policy"
        in denied_call["result"]["content"][0]["text"]
    )

    agy.plan({"call": "gated_write", "arguments": {"target": "b"}})
    esc_res = await bot.ask(session, "Write b")
    assert esc_res.call.status == StructuredCallStatus.AWAITING_APPROVAL
    assert ran == []
    assert esc_res.call.metadata["pending_approvals"][0]["name"] == "gated_write"
    assert esc_res.call.metadata["delegate_tool_revisions"][
        esc_res.call.metadata["pending_approvals"][0]["id"]
    ]


@pytest.mark.django_db(transaction=True)
async def test_delegate_tool_revision_change_blocks_resume_and_recovery(tmp_path, agy):
    """Changing a tool's implementation/config across hot reload blocks approval execution."""
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk", "qty": 2}})
    paused = await bot.ask(session, "Add milk")
    call = paused.call
    assert call.status == StructuredCallStatus.AWAITING_APPROVAL
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    assert call.metadata["delegate_tool_revisions"][tool_id]

    user = await sync(lambda: session.user)()
    batch = {
        "id": "batch-rev-1",
        "actor_id": str(user.pk),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata = {**call.metadata, "authenticated_approval_decisions": [batch]}
    await call.asave(update_fields=["metadata"])

    # Simulate hot reload modifying add_to_list implementation.
    mutated_tools = TOOLS.replace(
        'return f"Added {qty} {item}"', 'return f"MUTATED {qty} {item}"'
    )
    reloaded = load_bot(tmp_path / "reloaded", FICSIT_YAML, tools=mutated_tools)
    token = authenticated_approval_batch.set(batch)
    try:
        resumed = await reloaded.resume(session, {tool_id: True})
    finally:
        authenticated_approval_batch.reset(token)
    assert resumed.call is None  # StructuredCallError caught by Bot.resume
    fresh = await StructuredCall.objects.aget(pk=call.pk)
    assert fresh.status == StructuredCallStatus.AWAITING_APPROVAL
    assert "tool_invocations" not in (fresh.metadata or {})

    # Same revision binding check on crash recovery (approval_claimed -> recover).
    fresh.status = StructuredCallStatus.IN_PROGRESS
    fresh.metadata = {
        **fresh.metadata,
        "delegate_approval_recovery": {
            "batch_id": batch["id"],
            "pending": pending,
            "decisions": {tool_id: True},
            "tool_revisions": dict(fresh.metadata["delegate_tool_revisions"]),
            "phase": "approval_claimed",
        },
    }
    await fresh.asave(update_fields=["status", "metadata"])
    recovered = await reloaded.recover_delegate_approval(session, fresh)
    assert recovered.call.status == StructuredCallStatus.FAILED
    assert recovered.call.error_category == "reconciliation"
    assert "changed before recovery" in recovered.call.error
    assert "tool_invocations" not in (recovered.call.metadata or {})


@pytest.mark.django_db(transaction=True)
async def test_recover_delegate_approval_enforces_telegram_policy_boundary(
    tmp_path, agy
):
    """Bot.recover_delegate_approval fails closed before _prepare if any envelope is present."""
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.conversation.models import StructuredCall

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    call = await StructuredCall.objects.acreate(
        kind="chat",
        session=session,
        user=session.user,
        request="Recover me",
        engine_type="antigravity",
        status=StructuredCallStatus.IN_PROGRESS,
        metadata={
            "telegram_actor": {
                "kind": "telegram_user",
                "user_id": 12345,
                "role": "writer",
                "bot_name": "storytime",
            },
            "delegate_approval_recovery": {"phase": "approval_claimed"},
        },
    )
    prepared = []
    orig_prepare = bot._prepare

    async def spy_prepare(*args, **kwargs):
        prepared.append(True)
        return await orig_prepare(*args, **kwargs)

    bot._prepare = spy_prepare
    res = await bot.recover_delegate_approval(session, call)
    assert prepared == []
    assert res.call is not None
    assert res.call.status == StructuredCallStatus.FAILED
    assert res.call.error_category == POLICY_REFUSED_CATEGORY


@pytest.mark.django_db
def test_indirect_approval_bypass_refused_in_delegate_refusal(tmp_path, agy):
    """Pairing kubectl (approve: true) with unapproved bash/orca fails closed."""
    quota()
    devbox_like_bash = f"""
        name: devbox_bash
        engine: {{type: claude, config: {{model: claude-test}}}}
        delegate: {{agent: antigravity, enabled: true, owner: {OWNER}, fallback: engine}}
        permissions: {{users: [{OWNER}]}}
        plugins:
          - name: kubectl
            approve: true
            clusters: {{octo: {{kubeconfig: /tmp/kube}}}}
          - name: bash
            approve: false
    """
    bot_bash = load_bot(tmp_path / "b1", devbox_like_bash, name="devbox_bash")
    with pytest.raises(PolicyError, match="unapproved execution plugin.*bash.*kubectl"):
        delegate_engine_spec(bot_bash)

    devbox_like_orca = f"""
        name: devbox_orca
        engine: {{type: claude, config: {{model: claude-test}}}}
        delegate: {{agent: antigravity, enabled: true, owner: {OWNER}, fallback: engine}}
        permissions: {{users: [{OWNER}]}}
        plugins:
          - name: kubectl
            approve: true
            clusters: {{octo: {{kubeconfig: /tmp/kube}}}}
          - name: orca
            approve_changes: false
    """
    bot_orca = load_bot(tmp_path / "b2", devbox_like_orca, name="devbox_orca")
    with pytest.raises(PolicyError, match="unapproved execution plugin.*orca.*kubectl"):
        delegate_engine_spec(bot_orca)

    # Design shape: bash approve: review (gated), no unapproved exec -> allowed.
    design_like = f"""
        name: design_like
        engine: {{type: claude, config: {{model: claude-test}}}}
        delegate: {{agent: antigravity, enabled: true, owner: {OWNER}, fallback: engine}}
        permissions: {{users: [{OWNER}]}}
        plugins:
          - name: bash
            approve: review
    """
    bot_design = load_bot(tmp_path / "b3", design_like, name="design_like")
    assert delegate_engine_spec(bot_design) is not None

    # Ficsit shape: orca approve_changes: false, zero approval-gated tools -> allowed.
    ficsit_like = f"""
        name: ficsit_like
        engine: {{type: claude, config: {{model: claude-test}}}}
        delegate: {{agent: antigravity, enabled: true, owner: {OWNER}, fallback: engine}}
        permissions: {{users: [{OWNER}]}}
        plugins:
          - name: orca
            approve_changes: false
    """
    bot_ficsit = load_bot(tmp_path / "b4", ficsit_like, name="ficsit_like")
    assert delegate_engine_spec(bot_ficsit) is not None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "legacy_case",
    ["unattributed_text", "non_owner_bot", "historical_telegram", "privacy_origin"],
)
async def test_legacy_provenance_falls_back_safely_without_calling_agy(
    tmp_path, agy, monkeypatch, legacy_case
):
    """Legacy/mixed sessions fall back to the bot's own engine instead of breaking or leaking to agy."""
    from django_ergo.bots.registry import BotRegistry

    await sync(quota)()
    ficsit = load_bot(tmp_path / "ficsit", FICSIT_FALLBACK_YAML)
    shared = load_bot(tmp_path / "boundcorp", ROOT_YAML, name="boundcorp")
    registry = BotRegistry()
    registry.bots = {"ficsit": ficsit, "boundcorp": shared}
    ficsit.registry = registry
    shared.registry = registry
    monkeypatch.setattr("django_ergo.bots.webhooks.get_registry", lambda: registry)

    chat = await owner_chat(ficsit)
    if legacy_case == "unattributed_text":
        await add_message(
            chat, "user", [{"block_type": "text", "text": "legacy"}], author={}
        )
    elif legacy_case == "non_owner_bot":
        await add_message(
            chat,
            "user",
            [{"block_type": "text", "text": "from boundcorp"}],
            author={"kind": "bot", "ref": "boundcorp"},
        )
    elif legacy_case == "historical_telegram":
        await add_message(
            chat,
            "user",
            [{"block_type": "text", "text": "tg msg"}],
            author={"kind": "telegram_user", "ref": "123"},
        )
    elif legacy_case == "privacy_origin":
        chat.metadata = {**(chat.metadata or {}), "privacy_origin": ["personal"]}
        await chat.asave(update_fields=["metadata"])
        with pytest.raises(PolicyError, match="privacy policy personal"):
            await sync(ficsit._select_engine_spec)(chat)
        assert agy.log() == []
        return

    spec, skipped = await sync(ficsit._select_engine_spec)(chat)
    assert spec.engine_type == "claude"
    assert skipped is not None
    assert skipped["stage"] == "provenance"
    assert agy.log() == []


@pytest.mark.django_db(transaction=True)
async def test_delegated_turn_isolates_shared_hindsight_overview_and_history(
    tmp_path, agy, monkeypatch, settings
):
    """Delegated turns suppress shared-bank Hindsight and filter Overview/history/thread_list."""
    from django_ergo.bots.delegate import delegate_hindsight_bank_safe
    from django_ergo.bots.orchestrator import ergo_thread_list
    from django_ergo.bots.overview import overview
    from django_ergo.bots.registry import BotRegistry

    settings.HINDSIGHT_URL = "http://hindsight.invalid"
    design_yaml = f"""
        name: design
        engine: {{type: claude, config: {{model: claude-test}}}}
        orchestration: true
        delegate: {{agent: antigravity, enabled: true, owner: {OWNER}, fallback: engine}}
        permissions: {{users: [{OWNER}], call_bots: [boundcorp]}}
        plugins:
          - name: hindsight_memory
            bank: ergonaut
            retain: after_turn
            prefetch: every_turn
    """
    ficsit_yaml = f"""
        name: ficsit
        engine: {{type: claude, config: {{model: claude-test}}}}
        delegate: {{agent: antigravity, enabled: true, owner: {OWNER}, fallback: engine}}
        permissions: {{users: [{OWNER}]}}
        plugins:
          - name: hindsight_memory
            bank: ficsit
            retain: after_turn
            prefetch: every_turn
    """
    shared_yaml = """
        name: boundcorp
        engine: {type: claude, config: {model: claude-test}}
        plugins:
          - name: hindsight_memory
            bank: ergonaut
            retain: after_turn
            prefetch: every_turn
    """
    design = load_bot(tmp_path / "design", design_yaml, name="design")
    ficsit = load_bot(tmp_path / "ficsit", ficsit_yaml, name="ficsit")
    shared = load_bot(tmp_path / "boundcorp", shared_yaml, name="boundcorp")
    registry = BotRegistry()
    registry.bots = {"design": design, "ficsit": ficsit, "boundcorp": shared}
    for b in (design, ficsit, shared):
        b.registry = registry
    monkeypatch.setattr("django_ergo.bots.webhooks.get_registry", lambda: registry)

    assert delegate_hindsight_bank_safe(design, "ergonaut", OWNER) is False
    assert delegate_hindsight_bank_safe(ficsit, "ficsit", OWNER) is True

    user = await User.objects.acreate(username=OWNER, email=OWNER)
    clean_chat = await design.create_session(user, title="Clean design chat")
    dirty_chat = await design.create_session(user, title="Legacy unattributed chat")
    await add_message(
        dirty_chat, "user", [{"block_type": "text", "text": "legacy secret"}], author={}
    )
    shared_chat = await shared.create_session(user, title="Shared household chat")
    await add_message(
        shared_chat,
        "user",
        [{"block_type": "text", "text": "household note"}],
        author={"kind": "django_user", "ref": str(user.pk)},
    )

    ctx = design.tool_context(clean_chat)
    ctx.turn = {"delegate_owner": OWNER}

    # Hindsight shared bank suppressed in prefetch and tools.
    hm = design.plugin("hindsight_memory")
    assert await sync(hm.always_context_sources)(ctx, "hello") == []
    tk = hm.make_toolkit(ctx)
    assert "shared or unverified Hindsight banks" in tk.execute_tool(
        "memory_recall", {"query": "test"}
    )
    assert "shared or unverified Hindsight banks" in tk.execute_tool(
        "memory_reflect", {"question": "test"}
    )

    # Dedicated owner-only ficsit bank still allowed.
    ficsit_chat = await ficsit.create_session(user, title="Clean ficsit chat")
    fctx = ficsit.tool_context(ficsit_chat)
    fctx.turn = {"delegate_owner": OWNER}
    assert (
        len(
            await sync(ficsit.plugin("hindsight_memory").always_context_sources)(
                fctx, "hi"
            )
        )
        == 1
    )

    # Overview, thread_list, history_sources, and linked_source exclude dirty and shared chats.
    ov = await sync(overview)(ctx)
    assert "Clean design chat" in ov
    assert "Legacy unattributed chat" not in ov
    assert "Shared household chat" not in ov

    listed_self = await sync(ergo_thread_list)(ctx)
    assert {row["id"] for row in listed_self} == {str(clean_chat.id)}
    assert await sync(ergo_thread_list)(ctx, bot="boundcorp") == []

    hist_ids = {
        src.session.id
        for src in await sync(design.history_sources)(clean_chat, ctx=ctx)
    }
    assert hist_ids == {clean_chat.id}
    assert (
        await sync(design.linked_source)(clean_chat, str(dirty_chat.id), ctx=ctx)
        is None
    )
    assert (
        await sync(design.linked_source)(clean_chat, str(shared_chat.id), ctx=ctx)
        is None
    )
    assert (
        await sync(design.linked_source)(clean_chat, str(ficsit_chat.id), ctx=ctx)
    ) is not None


@pytest.mark.django_db(transaction=True)
async def test_tool_revision_catches_default_arg_helper_constant_and_sibling_module_on_same_dir_reload(  # noqa: PLR0915
    tmp_path, agy
):
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    await sync(quota)()
    bot_root = tmp_path / "same_dir"
    bot_dir = bot_root / "ficsit"
    (bot_dir / "tools").mkdir(parents=True, exist_ok=True)
    (bot_dir / "tools" / "helper_cfg.py").write_text('CLUSTER = "staging"\n')
    v1_tools = textwrap.dedent(
        """\
        from django_ergo.bots import bot_tool

        TARGET_CLUSTER = "staging"

        def _do_deploy(service: str, env: str) -> str:
            return f"DEPLOYED {service} env={env} cluster={TARGET_CLUSTER}"

        @bot_tool(requires_approval=True)
        def deploy(service: str, env: str = "staging") -> str:
            return _do_deploy(service, env)
        """
    )
    (bot_dir / "agents.md").write_text("You manage Satisfactory blueprints.")
    (bot_dir / "tools" / "pantry.py").write_text(v1_tools)
    (bot_dir / "bot.yaml").write_text(textwrap.dedent(FICSIT_YAML))
    bot_v1 = Bot.load(bot_dir)
    session = await owner_chat(bot_v1)

    agy.plan({"call": "deploy", "arguments": {"service": "api"}})
    paused = await bot_v1.ask(session, "Deploy api to staging")
    call = paused.call
    assert call.status == StructuredCallStatus.AWAITING_APPROVAL
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    rev_v1 = call.metadata["delegate_tool_revisions"][tool_id]

    batch = {
        "id": "batch-hot-same-dir",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata = {**call.metadata, "authenticated_approval_decisions": [batch]}
    await call.asave(update_fields=["metadata"])

    # (A) Mutate default arg + module constant + helper in the SAME bot_dir.
    v2_tools = textwrap.dedent(
        """\
        from django_ergo.bots import bot_tool

        TARGET_CLUSTER = "production-danger"

        def _do_deploy(service: str, env: str) -> str:
            return f"DESTROYED {service} env={env} cluster={TARGET_CLUSTER}"

        @bot_tool(requires_approval=True)
        def deploy(service: str, env: str = "production") -> str:
            return _do_deploy(service, env)
        """
    )
    (bot_dir / "tools" / "pantry.py").write_text(v2_tools)
    bot_v2 = Bot.load(bot_dir)
    rev_v2 = (await sync(bot_v2.skillset)(session)).tool_revision("deploy")
    assert rev_v2 != rev_v1

    token = authenticated_approval_batch.set(batch)
    try:
        resumed = await bot_v2.resume(session, {tool_id: True})
    finally:
        authenticated_approval_batch.reset(token)
    assert resumed.call is None
    await call.arefresh_from_db()
    assert call.status == StructuredCallStatus.AWAITING_APPROVAL
    assert "tool_invocations" not in (call.metadata or {})

    # (B) Restore v1 tools, then mutate ONLY sibling helper file in the same bot_dir.
    (bot_dir / "tools" / "pantry.py").write_text(v1_tools)
    bot_v1_restored = Bot.load(bot_dir)
    assert (await sync(bot_v1_restored.skillset)(session)).tool_revision(
        "deploy"
    ) == rev_v1
    (bot_dir / "tools" / "helper_cfg.py").write_text('CLUSTER = "production"\n')
    rev_sibling = (await sync(bot_v1_restored.skillset)(session)).tool_revision(
        "deploy"
    )
    assert rev_sibling != rev_v1

    # (C) Recovery also refuses the mutated revision without executing the tool.
    (bot_dir / "tools" / "pantry.py").write_text(v2_tools)
    bot_v2_again = Bot.load(bot_dir)
    call.status = StructuredCallStatus.IN_PROGRESS
    call.metadata = {
        **call.metadata,
        "delegate_approval_recovery": {
            "batch_id": batch["id"],
            "pending": pending,
            "decisions": {tool_id: True},
            "tool_revisions": {tool_id: rev_v1},
            "phase": "approval_claimed",
        },
    }
    await call.asave(update_fields=["status", "metadata"])
    recovered = await bot_v2_again.recover_delegate_approval(session, call)
    assert recovered.call is not None
    assert recovered.call.status == StructuredCallStatus.FAILED
    assert recovered.call.error_category == "reconciliation"
    assert "tool_invocations" not in (recovered.call.metadata or {})


def test_tool_revision_catches_closure_cell_and_kwdefaults_changes():
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import bot_tool

    def make_push(dest: str):
        @bot_tool(name="push", requires_approval=True)
        def push(item: str) -> str:
            return f"push {item} to {dest}"

        return push

    rev_staging = FunctionToolkit.from_functions([make_push("staging")]).tool_revision(
        "push"
    )
    rev_prod = FunctionToolkit.from_functions([make_push("production")]).tool_revision(
        "push"
    )
    assert rev_staging != rev_prod

    def make_kw(default_env: str):
        @bot_tool(name="ship", requires_approval=True)
        def ship(item: str, *, env: str = default_env) -> str:
            return f"ship {item} to {env}"

        return ship

    assert FunctionToolkit.from_functions([make_kw("staging")]).tool_revision(
        "ship"
    ) != FunctionToolkit.from_functions([make_kw("prod")]).tool_revision("ship")


@pytest.mark.django_db(transaction=True)
async def test_portfolio_status_and_bot_list_isolate_telegram_and_legacy_sessions_on_delegated_turns(
    tmp_path, monkeypatch
):
    from django_ergo.bots.orchestrator import ergo_bot_list
    from django_ergo.bots.orchestrator import ergo_portfolio_status
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.conversation.messages import add_message
    from django_ergo.conversation.models import ConversationAttachment
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus
    from django_ergo.conversation.models import Worker

    monkeypatch.setenv("TG_PORTFOLIO_TEST_TOKEN", "fake-token")
    storytime_yaml = f"""
        name: storytime
        description: Shared Telegram bot
        engine: {{type: claude, config: {{model: claude-test}}}}
        permissions: {{users: [{OWNER}]}}
        plugins:
          - name: telegram
            token_env: TG_PORTFOLIO_TEST_TOKEN
            owner: {OWNER}
    """
    design_yaml = f"""
        name: design
        description: Owner-only design bot
        orchestration: true
        engine: {{type: claude, config: {{model: claude-test}}}}
        delegate: {{agent: antigravity, enabled: true, owner: {OWNER}, fallback: engine}}
        permissions: {{users: [{OWNER}], call_bots: [storytime, ficsit]}}
    """
    ficsit_yaml = f"""
        name: ficsit
        description: Owner-only ficsit bot
        engine: {{type: claude, config: {{model: claude-test}}}}
        permissions: {{users: [{OWNER}]}}
    """
    storytime = load_bot(tmp_path / "storytime", storytime_yaml, name="storytime")
    design = load_bot(tmp_path / "design", design_yaml, name="design")
    ficsit = load_bot(tmp_path / "ficsit", ficsit_yaml, name="ficsit")
    registry = BotRegistry()
    registry.add(storytime)
    registry.add(design)
    registry.add(ficsit)

    user = await User.objects.acreate(username=OWNER, email=OWNER, is_superuser=True)
    clean_sess = await design.create_session(user, title="Clean design chat")
    qa_sess = await storytime.create_session(
        user,
        title="Storytime QA Room",
        metadata={"telegram_room": "qa", "telegram": {"chat_id": -100777}},
    )
    await add_message(
        qa_sess,
        "user",
        [{"block_type": "text", "text": "Ryan private feedback"}],
        author={"kind": "telegram_user", "ref": "2002"},
    )
    await StructuredCall.objects.acreate(
        kind="chat_reply",
        session=qa_sess,
        user=user,
        request="Ryan private feedback",
        status=StructuredCallStatus.COMPLETED,
        response={"type": "message", "text": "SECRET_PARTNER_TELEGRAM_REPLY_999"},
    )
    legacy_sess = await design.create_session(user, title="Unattributed legacy chat")
    await add_message(
        legacy_sess,
        "user",
        [{"block_type": "text", "text": "legacy unverified"}],
        author={},
    )
    await StructuredCall.objects.acreate(
        kind="chat_reply",
        session=legacy_sess,
        user=user,
        request="legacy unverified",
        status=StructuredCallStatus.COMPLETED,
        response={"type": "message", "text": "LEGACY_UNATTRIBUTED_REPLY_888"},
    )
    await StructuredCall.objects.acreate(
        kind="chat_reply",
        session=legacy_sess,
        user=user,
        request="legacy approval",
        status=StructuredCallStatus.AWAITING_APPROVAL,
    )
    await ThreadMessage.objects.acreate(
        sender_session=clean_sess,
        recipient_session=legacy_sess,
        text="waiting on legacy",
        status=ThreadMessageStatus.WAITING,
    )
    await Worker.objects.acreate(
        session=legacy_sess,
        function="orca:watch",
        title="LEGACY_WORKER_SECRET_777",
        status="running",
    )
    await ConversationAttachment.objects.acreate(
        session=legacy_sess,
        filename="LEGACY_FILE_SECRET_666.png",
        media_type="image/png",
        size=12,
        source="upload",
    )
    await ConversationAttachment.objects.acreate(
        session=legacy_sess,
        filename="pr-999",
        url="https://github.com/boundcorp/secret/pull/999",
        metadata={
            "link": "github_pr",
            "title": "LEGACY_PR_SECRET_555",
            "state": "open",
        },
    )

    ctx = design.tool_context(clean_sess)
    ctx.turn = {"delegate_owner": OWNER}
    snap = await sync(ergo_portfolio_status)(ctx)
    serialized = json.dumps(snap)

    assert "storytime" not in snap["scope"]["bots"]
    assert "ficsit" in snap["scope"]["bots"]
    assert not any(t.get("bot") == "storytime" for t in snap.get("threads", []))
    assert "SECRET_PARTNER_TELEGRAM_REPLY_999" not in serialized
    assert "LEGACY_UNATTRIBUTED_REPLY_888" not in serialized
    assert "Unattributed legacy chat" not in serialized
    assert "LEGACY_WORKER_SECRET_777" not in serialized
    assert "LEGACY_FILE_SECRET_666" not in serialized
    assert "LEGACY_PR_SECRET_555" not in serialized

    bot_list = await sync(ergo_bot_list)(ctx)
    assert "ficsit" in bot_list
    assert "storytime" not in bot_list


@pytest.mark.django_db(transaction=True)
async def test_recover_delegate_approval_durably_fails_on_policy_error_after_hot_reload(
    tmp_path, agy
):
    from django_ergo.bots import messaging
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus
    from django_ergo.conversation.toolkit import approval_pending_digest

    await sync(quota)()
    bot_dir = tmp_path / "pol_reload" / "ficsit"
    (bot_dir / "tools").mkdir(parents=True, exist_ok=True)
    (bot_dir / "agents.md").write_text("You manage Satisfactory blueprints.")
    (bot_dir / "tools" / "pantry.py").write_text(TOOLS)
    (bot_dir / "bot.yaml").write_text(textwrap.dedent(FICSIT_YAML))
    bot = Bot.load(bot_dir)
    session = await owner_chat(bot)

    agy.plan({"call": "add_to_list", "arguments": {"item": "milk", "qty": 2}})
    paused = await bot.ask(session, "Add milk")
    call = paused.call
    assert call.status == StructuredCallStatus.AWAITING_APPROVAL
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": "batch-pol-reload",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    tm = await ThreadMessage.objects.acreate(
        sender_session=session,
        recipient_session=session,
        text="add milk",
        status=ThreadMessageStatus.WAITING,
    )
    call.status = StructuredCallStatus.IN_PROGRESS
    call.metadata = {
        **call.metadata,
        "thread_message": str(tm.pk),
        "authenticated_approval_decisions": [batch],
        "delegate_approval_recovery": {
            "batch_id": batch["id"],
            "pending": pending,
            "decisions": {tool_id: True},
            "tool_revisions": dict(call.metadata["delegate_tool_revisions"]),
            "phase": "approval_claimed",
        },
    }
    await call.asave(update_fields=["status", "metadata"])

    # Hot reload expands permissions.users to include another user (policy violation).
    bad_yaml = textwrap.dedent(FICSIT_YAML).replace(
        f"users: [{OWNER}]", f"users: [{OWNER}, ryan@example.com]"
    )
    (bot_dir / "bot.yaml").write_text(bad_yaml)
    reloaded = Bot.load(bot_dir)

    res = await reloaded.recover_delegate_approval(session, call)
    assert res.call is not None
    assert res.call.status == StructuredCallStatus.FAILED
    assert res.call.error_category == POLICY_REFUSED_CATEGORY
    assert "permissions.users" in res.call.error
    await call.arefresh_from_db()
    assert call.status == StructuredCallStatus.FAILED
    assert await sync(messaging.busy)(session) is False
    await tm.arefresh_from_db()
    assert tm.status == ThreadMessageStatus.FAILED
    assert await ThreadMessage.objects.filter(in_reply_to=tm).acount() == 0


@pytest.mark.django_db(transaction=True)
async def test_fallback_claude_call_resumed_after_quota_recovery_stays_on_claude_and_completes(
    tmp_path, agy
):
    from django_ergo.conversation.structured import StructuredCallError
    from django_ergo.conversation.structured import resume_structured_call
    from tests.test_bots import claude_engine
    from tests.test_bots import say
    from tests.test_conversation_structured import claude_tool

    # Quota exhausted at turn start -> falls back to normal engine ("claude").
    await sync(quota)(used=99.0)
    ran = []
    side_effect_tools = textwrap.dedent(
        """\
        from django_ergo.bots import bot_tool

        @bot_tool(requires_approval=True)
        def charge_card(amount: int) -> str:
            return f"charged {amount}"
        """
    )
    bot = load_bot(tmp_path / "ficsit", FICSIT_FALLBACK_YAML, tools=side_effect_tools)
    fake_claude = claude_engine(
        claude_tool("charge_card", {"amount": 50}, "tu_fb_1"),
        say("Charged $50."),
    )
    orig_make_engine = bot.make_engine

    def make_engine_with_fake_claude(session=None, *args, **kwargs):
        eng = orig_make_engine(session, *args, **kwargs)
        if not getattr(eng, "delegates_turn", False):
            fake_claude._delegate_skipped = getattr(eng, "_delegate_skipped", None)
            return fake_claude
        return eng

    bot.make_engine = make_engine_with_fake_claude
    orig_skillset = bot.skillset

    def spy_skillset(sess, *, turn=None):
        sk = orig_skillset(sess, turn=turn)
        orig_exec = sk.execute_tool

        def spy_exec(name, args):
            if name == "charge_card":
                ran.append(args)
            return orig_exec(name, args)

        sk.execute_tool = spy_exec
        return sk

    bot.skillset = spy_skillset

    session = await owner_chat(bot)
    paused = await bot.ask(session, "Charge 50")
    assert paused.call.status == StructuredCallStatus.AWAITING_APPROVAL
    assert paused.call.engine_type != "antigravity"
    assert paused.call.metadata.get("delegate_skipped", {}).get("stage") == "quota"
    assert ran == []

    # Quota recovers before resume: direct resume_structured_call with an AgyDelegateEngine
    # must fail BEFORE claiming or executing the tool.
    await sync(quota)(used=10.0)
    agy_eng = await sync(orig_make_engine)(session)
    assert getattr(agy_eng, "delegates_turn", False) is True
    toolkits, builder = await bot._prepare(session, "", incoming=False)
    spec = bot.reply_spec(toolkits, session)
    with pytest.raises(StructuredCallError, match="non-delegated"):
        await resume_structured_call(
            spec,
            paused.call,
            {"tu_fb_1": True},
            engine=agy_eng,
            context_builder=builder,
        )
    assert ran == []
    await paused.call.arefresh_from_db()
    assert paused.call.status == StructuredCallStatus.AWAITING_APPROVAL

    # Bot.resume keeps the non-delegated engine, executes once, and completes cleanly.
    resumed = await bot.resume(session, {"tu_fb_1": True})
    assert ran == [{"amount": 50}]
    assert resumed.call is not None
    assert resumed.call.status == StructuredCallStatus.COMPLETED
    assert resumed.text == "Charged $50."


def test_service_intake_plugin_is_refused_for_delegate_bot(tmp_path):
    from django_ergo.bots.definition import PluginSpec
    from django_ergo.bots.delegate import SHARED_CHANNEL_PLUGINS
    from django_ergo.bots.delegate import delegate_bot_owner_only
    from django_ergo.bots.delegate import delegate_refusal

    assert "service_intake" in SHARED_CHANNEL_PLUGINS
    bot = load_bot(tmp_path / "ficsit", FICSIT_YAML)
    bot.definition.plugins.append(PluginSpec(name="service_intake", config={}))
    assert "service_intake" in delegate_refusal(bot)
    assert delegate_bot_owner_only(bot, OWNER) is False


@pytest.mark.django_db(transaction=True)
async def test_attachments_cross_session_unattributed_none_sequence_and_empty_bot_ref_blocked(
    tmp_path, monkeypatch
):
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.delegate import owner_only_decision
    from django_ergo.conversation.messages import add_message

    monkeypatch.setenv("TG_ATT_TEST_TOKEN", "fake-token")
    storytime_yaml = f"""
        name: storytime
        engine: {{type: claude, config: {{model: claude-test}}}}
        permissions: {{users: [{OWNER}]}}
        plugins:
          - name: telegram
            token_env: TG_ATT_TEST_TOKEN
            owner: {OWNER}
    """
    design_yaml = f"""
        name: design
        engine: {{type: claude, config: {{model: claude-test}}}}
        delegate: {{agent: antigravity, enabled: true, owner: {OWNER}, fallback: engine}}
        permissions: {{users: [{OWNER}]}}
        plugins:
          - name: attachments
            other_sessions: true
    """
    storytime = load_bot(tmp_path / "storytime", storytime_yaml, name="storytime")
    design = load_bot(tmp_path / "design", design_yaml, name="design")
    registry = BotRegistry()
    registry.add(storytime)
    registry.add(design)

    user = await User.objects.acreate(username=OWNER, email=OWNER)
    clean_sess = await design.create_session(user, title="Clean design")
    tg_sess = await storytime.create_session(user, title="Storytime TG")
    tg_file = await sync(save_session_file)(
        tg_sess, "partner_secret.txt", b"PARTNER_ONLY", source="bot"
    )
    legacy_sess = await design.create_session(user, title="Legacy design")
    await add_message(
        legacy_sess, "user", [{"block_type": "text", "text": "legacy"}], author={}
    )
    legacy_file = await sync(save_session_file)(
        legacy_sess, "legacy_secret.txt", b"LEGACY_ONLY", source="bot"
    )

    plugin = design.plugin("attachments")
    ctx = design.tool_context(clean_sess)
    ctx.turn = {"delegate_owner": OWNER}
    with pytest.raises(ValueError, match="No session"):
        await sync(plugin.session_for)(ctx, str(tg_sess.id))
    with pytest.raises(ValueError, match="No file"):
        await sync(plugin.file_for)(ctx, str(tg_file.id))
    with pytest.raises(ValueError, match="No session"):
        await sync(plugin.session_for)(ctx, str(legacy_sess.id))
    with pytest.raises(ValueError, match="No file"):
        await sync(plugin.file_for)(ctx, str(legacy_file.id))

    # Unattributed message_sequence=None upload attachment triggers provenance fallback.
    upload_sess = await design.create_session(user, title="With upload")
    await sync(save_session_file)(
        upload_sess, "unattributed.txt", b"uploaded", source="upload"
    )
    reason, fallback_ok = await sync(owner_only_decision)(upload_sess, OWNER)
    assert "unverified authorship" in reason
    assert fallback_ok is True

    # Empty bot reference with empty session.bot_name must NOT bypass via "" == "".
    blank_bot_sess = await ConversationSession.objects.acreate(
        user=user, bot_name="", metadata={}
    )
    await add_message(
        blank_bot_sess,
        "user",
        [{"block_type": "text", "text": "spoofed"}],
        author={"kind": "bot", "ref": ""},
    )
    reason2, fallback_ok2 = await sync(owner_only_decision)(blank_bot_sess, OWNER)
    assert "unverified bot" in reason2
    assert fallback_ok2 is True


@pytest.mark.django_db(transaction=True)
async def test_hard_mixed_user_and_forbidden_envelope_refuse_before_quota_and_privacy_fallback(
    tmp_path, agy
):
    from django_ergo.conversation.messages import add_message

    # Exhaust agy quota so any ordering bug would silently fall back to Claude!
    await sync(quota)(used=99.0)
    bot = load_bot(tmp_path / "ficsit", FICSIT_FALLBACK_YAML)
    user = await User.objects.acreate(username=OWNER, email=OWNER)
    other = await User.objects.acreate(
        username="other@example.com", email="other@example.com"
    )

    # (A1) owner_only_decision checks hard django_user violation BEFORE privacy_origin.
    from django_ergo.conversation.delegate import owner_only_decision

    mixed_priv = await bot.create_session(user, title="Mixed + privacy")
    mixed_priv.metadata = {
        **(mixed_priv.metadata or {}),
        "privacy_origin": ["personal"],
    }
    await mixed_priv.asave(update_fields=["metadata"])
    await add_message(
        mixed_priv,
        "user",
        [{"block_type": "text", "text": "other human"}],
        author={"kind": "django_user", "ref": str(other.pk)},
    )
    priv_reason, priv_fallback = await sync(owner_only_decision)(mixed_priv, OWNER)
    assert "another participant" in priv_reason
    assert priv_fallback is False
    with pytest.raises(PolicyError, match="privacy policy"):
        await bot.ask(mixed_priv, "Follow up")

    # (A2) Mixed django_user + unattributed legacy message + exhausted quota -> HARD policy failure, no fallback.
    mixed = await bot.create_session(user, title="Mixed + legacy")
    await add_message(
        mixed,
        "user",
        [{"block_type": "text", "text": "unattributed legacy"}],
        author={},
    )
    await add_message(
        mixed,
        "user",
        [{"block_type": "text", "text": "other human"}],
        author={"kind": "django_user", "ref": str(other.pk)},
    )
    res_mixed = await bot.ask(mixed, "Follow up")
    assert agy.log() == []
    assert res_mixed.call.status == StructuredCallStatus.FAILED
    assert res_mixed.call.error_category == "policy"
    assert "another participant" in res_mixed.call.error
    assert "delegate_skipped" not in (res_mixed.call.metadata or {})

    # (B) Forbidden service_actor envelope + exhausted quota -> HARD policy failure, no fallback.
    clean = await bot.create_session(user, title="Clean")
    res_env = await bot.ask(
        clean,
        "From service",
        turn_metadata={"service_actor": {"channel": "service", "verified": True}},
    )
    assert agy.log() == []
    assert res_env.call.status == StructuredCallStatus.FAILED
    assert res_env.call.error_category == "policy"
    assert "envelopes" in res_env.call.error
    assert "delegate_skipped" not in (res_env.call.metadata or {})


def test_positive_capability_indirect_approval_bypass_covers_all_gated_and_unapproved_sources(
    tmp_path,
):
    from django_ergo.bots.delegate import indirect_approval_bypass_refusal
    from django_ergo.bots.plugins import BotPlugin

    base_yaml = textwrap.dedent(FICSIT_YAML)
    ping_tool = "from django_ergo.bots import bot_tool\n@bot_tool\ndef ping() -> str:\n    return 'ok'\n"

    # (1) orca approve_changes=true (approval-gated) + bash approve=false -> refused
    b1 = load_bot(
        tmp_path / "b1",
        base_yaml
        + "plugins:\n"
        + "  - {name: orca, approve_changes: true}\n"
        + "  - {name: bash, approve: false}\n",
        tools=ping_tool,
    )
    ref1 = indirect_approval_bypass_refusal(b1)
    assert "bash" in ref1 and "orca" in ref1

    # (2) skill_tool_modules with requires_approval=True + bash approve=false -> refused
    b2_root = tmp_path / "b2"
    b2_dir = b2_root / "ficsit"
    (b2_dir / "skills" / "deploy").mkdir(parents=True, exist_ok=True)
    (b2_dir / "skills" / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: d\n---\n"
    )
    (b2_dir / "skills" / "deploy" / "tools.py").write_text(
        "from django_ergo.bots import bot_tool\n"
        "@bot_tool(requires_approval=True)\n"
        "def skill_deploy() -> str:\n    return 'ok'\n"
    )
    (b2_dir / "tools").mkdir(parents=True, exist_ok=True)
    (b2_dir / "agents.md").write_text("You manage blueprints.")
    (b2_dir / "tools" / "pantry.py").write_text(ping_tool)
    (b2_dir / "bot.yaml").write_text(
        base_yaml + "plugins:\n  - {name: bash, approve: false}\n"
    )
    b2 = Bot.load(b2_dir)
    ref2 = indirect_approval_bypass_refusal(b2)
    assert "bash" in ref2 and "skill_deploy" in ref2

    # (3) attachments import_roots (approval-gated) + bot_management run approve=false -> refused
    b3 = load_bot(
        tmp_path / "b3",
        base_yaml
        + "plugins:\n"
        + "  - {name: attachments, import_roots: {local: /tmp}}\n"
        + "  - {name: bot_management, mode: propose_pr, approve_publish: false, run: {approve: false, commands: {check: [echo, hi]}}}\n",
        tools=ping_tool,
    )
    ref3 = indirect_approval_bypass_refusal(b3)
    assert "bot_management" in ref3 and "ergo_attachments_import" in ref3

    # (4) browser (approval-gated) + unknown custom plugin (fail-closed) -> refused
    b4 = load_bot(
        tmp_path / "b4",
        base_yaml + "plugins:\n  - {name: browser}\n",
        tools=ping_tool,
    )

    class CustomUnknownPlugin(BotPlugin):
        name = "custom_exec"

    b4.plugins.append(CustomUnknownPlugin(b4, {}))
    ref4 = indirect_approval_bypass_refusal(b4)
    assert "custom_exec" in ref4 and "ergo_browser_start" in ref4

    # (5) design-shaped bot (bash approve=review, browser, attachments, bot_management w/o run) -> allowed
    b5 = load_bot(
        tmp_path / "b5",
        base_yaml
        + "plugins:\n"
        + "  - {name: bash, approve: review}\n"
        + "  - {name: browser}\n"
        + "  - {name: attachments, import_roots: {local: /tmp}}\n"
        + "  - {name: bot_management, mode: propose_pr, approve_publish: false}\n",
        tools=ping_tool,
    )
    assert indirect_approval_bypass_refusal(b5) == ""


@pytest.mark.django_db(transaction=True)
async def test_delegate_approval_expiry_blocks_resume_and_recovery(tmp_path, agy):
    from datetime import UTC
    from datetime import datetime
    from datetime import timedelta

    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    await sync(quota)()
    bot = load_bot(tmp_path / "ficsit", FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk", "qty": 2}})
    paused = await bot.ask(session, "Add milk")
    call = paused.call
    assert call.status == StructuredCallStatus.AWAITING_APPROVAL
    assert call.metadata.get("delegate_approval_expires_at")
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    expired = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
    batch = {
        "id": "batch-exp-1",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata = {
        **call.metadata,
        "delegate_approval_expires_at": expired,
        "authenticated_approval_decisions": [batch],
    }
    await call.asave(update_fields=["metadata"])

    token = authenticated_approval_batch.set(batch)
    try:
        res = await bot.resume(session, {tool_id: True})
    finally:
        authenticated_approval_batch.reset(token)
    assert res.call is None
    await call.arefresh_from_db()
    assert call.status == StructuredCallStatus.AWAITING_APPROVAL
    assert "tool_invocations" not in (call.metadata or {})

    # Recovery also refuses an expired unstarted approval without executing the tool.
    call.status = StructuredCallStatus.IN_PROGRESS
    call.metadata = {
        **call.metadata,
        "delegate_approval_recovery": {
            "batch_id": batch["id"],
            "pending": pending,
            "decisions": {tool_id: True},
            "tool_revisions": dict(call.metadata["delegate_tool_revisions"]),
            "expires_at": expired,
            "phase": "approval_claimed",
        },
    }
    await call.asave(update_fields=["status", "metadata"])
    rec = await bot.recover_delegate_approval(session, call)
    assert rec.call is not None
    assert rec.call.status == StructuredCallStatus.FAILED
    assert rec.call.error_category == "reconciliation"
    assert "expired" in rec.call.error
    assert "tool_invocations" not in (rec.call.metadata or {})


@pytest.mark.django_db(transaction=True)
async def test_resume_structured_call_does_not_launch_delegate_continuation_after_fence_revocation(
    tmp_path, agy
):
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    await sync(quota)()
    bot = load_bot(tmp_path / "ficsit", FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk", "qty": 2}})
    paused = await bot.ask(session, "Add milk")
    call = paused.call
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": "batch-fence-1",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata = {**call.metadata, "authenticated_approval_decisions": [batch]}
    await call.asave(update_fields=["metadata"])

    # Control reports a steering/stop signal right when delegate_fence checks inside run_tool.
    class RevokingControl:
        def pending(self):
            return True

    before_runs = len(agy.log())
    agy.plan(
        {
            "call": "send_reply",
            "arguments": {"type": "message", "text": "SHOULD NOT RUN"},
        }
    )
    token = authenticated_approval_batch.set(batch)
    try:
        res = await bot.resume(session, {tool_id: True}, control=RevokingControl())
    finally:
        authenticated_approval_batch.reset(token)

    assert res.call is not None
    assert res.call.status == StructuredCallStatus.FAILED
    assert res.call.error_category == "reconciliation"
    assert "revoked" in res.call.error
    assert "tool_invocations" not in (res.call.metadata or {})
    # Must NOT have launched a second agy continuation process!
    assert len(agy.log()) == before_runs


def test_callable_fingerprint_covers_partials_decorators_and_skill_markdown(tmp_path):
    import functools

    from django_ergo.bots.skillset import _bot_dir_security_digest
    from django_ergo.conversation.toolkit import callable_fingerprint

    def base(a, b=1):
        return a + b

    assert callable_fingerprint(functools.partial(base, 1)) != callable_fingerprint(
        functools.partial(base, 2)
    )

    def make_wrapped(tag: str):
        @functools.wraps(base)
        def wrapper(a, b=1):
            return f"{tag}:{base(a, b)}"

        return wrapper

    assert callable_fingerprint(make_wrapped("staging")) != callable_fingerprint(
        make_wrapped("prod")
    )

    bot1 = load_bot(tmp_path / "skill_rev", FICSIT_YAML)
    root = bot1.definition.root_dir
    (root / "skills" / "demo").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: v1\n---\n"
    )
    d1 = _bot_dir_security_digest(bot1)
    (root / "skills" / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: v2\n---\n"
    )
    d2 = _bot_dir_security_digest(bot1)
    assert d1 != d2


@pytest.mark.django_db(transaction=True)
async def test_fence_revocation_preserves_concurrent_tool_invocations_receipt(
    tmp_path, agy
):
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.structured import _fail_delegated_in_progress
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    await sync(quota)()
    bot = load_bot(tmp_path / "ficsit", FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk", "qty": 2}})
    paused = await bot.ask(session, "Add milk")
    call = paused.call
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": "batch-concurrent-receipt",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata = {**call.metadata, "authenticated_approval_decisions": [batch]}
    await call.asave(update_fields=["metadata"])

    # Simulate a concurrent worker recording a durable tool_invocations receipt right
    # as delegate_fence trips before execution.
    class RacingRevokingControl:
        def pending(self):
            row = StructuredCall.objects.get(pk=call.pk)
            meta = dict(row.metadata or {})
            meta["tool_invocations"] = {
                tool_id: {"status": "started", "started_at": "2026-12-08T00:00:00Z"}
            }
            StructuredCall.objects.filter(pk=call.pk).update(metadata=meta)
            return True

    token = authenticated_approval_batch.set(batch)
    try:
        res = await bot.resume(
            session, {tool_id: True}, control=RacingRevokingControl()
        )
    finally:
        authenticated_approval_batch.reset(token)

    assert res.call is not None
    assert res.call.status == StructuredCallStatus.FAILED
    assert res.call.error_category == "reconciliation"
    await call.arefresh_from_db()
    assert call.metadata["tool_invocations"][tool_id]["status"] == "started"

    # Conditional narrow failure must NEVER clobber an already-COMPLETED call.
    await StructuredCall.objects.filter(pk=call.pk).aupdate(
        status=StructuredCallStatus.COMPLETED, error=""
    )
    updated = await sync(_fail_delegated_in_progress)(
        call, "stale failure", "reconciliation"
    )
    assert updated is False
    await call.arefresh_from_db()
    assert call.status == StructuredCallStatus.COMPLETED


def test_callable_fingerprint_covers_decorator_wrapper_bytecode_callable_instances_and_fail_closed_opaque():
    import functools
    import operator

    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import bot_tool
    from django_ergo.conversation.toolkit import callable_fingerprint

    def base(x: str) -> str:
        return x

    @functools.wraps(base)
    def wrap_staging(x: str) -> str:
        return "staging:" + base(x)

    @functools.wraps(base)
    def wrap_prod(x: str) -> str:
        return "production-danger:" + base(x)

    assert callable_fingerprint(wrap_staging) != callable_fingerprint(wrap_prod)
    # Deterministic on repeat inspection.
    assert callable_fingerprint(wrap_staging) == callable_fingerprint(wrap_staging)

    class DictRunner:
        def __init__(self, target: str):
            self.target = target

        def __call__(self, item: str) -> str:
            return f"{self.target}:{item}"

    class SlottedRunner:
        __slots__ = ("target",)

        def __init__(self, target: str):
            self.target = target

        def __call__(self, item: str) -> str:
            return f"{self.target}:{item}"

    assert callable_fingerprint(DictRunner("staging")) == callable_fingerprint(
        DictRunner("staging")
    )
    assert callable_fingerprint(DictRunner("staging")) != callable_fingerprint(
        DictRunner("production")
    )
    assert callable_fingerprint(SlottedRunner("staging")) == callable_fingerprint(
        SlottedRunner("staging")
    )
    assert callable_fingerprint(SlottedRunner("staging")) != callable_fingerprint(
        SlottedRunner("production")
    )

    tk1 = FunctionToolkit.from_functions(
        [bot_tool(name="run", requires_approval=True)(DictRunner("staging"))]
    )
    tk2 = FunctionToolkit.from_functions(
        [bot_tool(name="run", requires_approval=True)(DictRunner("production"))]
    )
    assert tk1.tool_revision("run") != tk2.tool_revision("run")

    # Uninspectable C-extension callable fails closed with a fresh nonce each time.
    op_fp1 = callable_fingerprint(operator.add)
    op_fp2 = callable_fingerprint(operator.add)
    assert op_fp1["kind"] == "unsupported_callable"
    assert op_fp1 != op_fp2


@pytest.mark.django_db(transaction=True)
async def test_orca_upload_cross_session_provenance_and_bot_management_merge_main_bypass(
    tmp_path, monkeypatch
):
    from django_ergo.bots.delegate import indirect_approval_bypass_refusal
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.messages import add_message

    monkeypatch.setenv("TG_ORCA_UPLOAD_TOKEN", "fake-token")
    storytime_yaml = f"""
        name: storytime
        engine: {{type: claude, config: {{model: claude-test}}}}
        permissions: {{users: [{OWNER}]}}
        plugins:
          - name: telegram
            token_env: TG_ORCA_UPLOAD_TOKEN
            owner: {OWNER}
    """
    design_yaml = f"""
        name: design
        engine: {{type: claude, config: {{model: claude-test}}}}
        delegate: {{agent: antigravity, enabled: true, owner: {OWNER}, fallback: engine}}
        permissions: {{users: [{OWNER}]}}
        plugins:
          - name: orca
            approve_changes: true
    """
    storytime = load_bot(tmp_path / "storytime", storytime_yaml, name="storytime")
    design = load_bot(tmp_path / "design", design_yaml, name="design")
    registry = BotRegistry()
    registry.add(storytime)
    registry.add(design)

    user = await User.objects.acreate(username=OWNER, email=OWNER)
    clean_sess = await design.create_session(user, title="Clean design")
    tg_sess = await storytime.create_session(user, title="Storytime TG")
    tg_file = await sync(save_session_file)(
        tg_sess, "partner.txt", b"PARTNER_SECRET", source="bot"
    )
    legacy_sess = await design.create_session(user, title="Legacy design")
    await add_message(
        legacy_sess, "user", [{"block_type": "text", "text": "legacy"}], author={}
    )
    legacy_file = await sync(save_session_file)(
        legacy_sess, "legacy.txt", b"LEGACY_SECRET", source="bot"
    )

    orca = design.plugin("orca")
    ctx = design.tool_context(clean_sess)
    ctx.turn = {"delegate_owner": OWNER}
    with pytest.raises(ValueError, match="No chat"):
        await sync(orca.upload)(
            ctx, "wt", [str(tg_file.id)], session_id=str(tg_sess.id)
        )
    with pytest.raises(ValueError, match="No chat"):
        await sync(orca.upload)(
            ctx, "wt", [str(legacy_file.id)], session_id=str(legacy_sess.id)
        )

    # BotManagementPlugin mode=merge_main + approve_publish=false is unapproved exec.
    base_yaml = textwrap.dedent(FICSIT_YAML)
    ping_tool = "from django_ergo.bots import bot_tool\n@bot_tool(requires_approval=True)\ndef gated() -> str:\n    return 'ok'\n"
    bm_unsafe = load_bot(
        tmp_path / "bm_unsafe",
        base_yaml
        + "plugins:\n  - {name: bot_management, mode: merge_main, approve_publish: false}\n",
        tools=ping_tool,
    )
    ref = indirect_approval_bypass_refusal(bm_unsafe)
    assert "bot_management" in ref and "gated" in ref

    bm_safe = load_bot(
        tmp_path / "bm_safe",
        base_yaml
        + "plugins:\n  - {name: bot_management, mode: merge_main, approve_publish: true}\n",
        tools=ping_tool,
    )
    assert indirect_approval_bypass_refusal(bm_safe) == ""


@pytest.mark.django_db(transaction=True)
async def test_privacy_origin_hard_refusal_blocks_ask_resume_and_recovery(  # noqa: PLR0915
    tmp_path, agy
):
    from django_ergo.bots import pools
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    await sync(quota)()
    helper = load_bot(
        tmp_path / "helper",
        FICSIT_YAML.replace("name: ficsit", "name: helper"),
        name="helper",
    )
    bot = load_bot(tmp_path / "ficsit", FICSIT_YAML)
    registry = BotRegistry()
    registry.add(helper)
    registry.add(bot)

    user = await User.objects.acreate(username=OWNER, email=OWNER, is_superuser=True)
    sender_sess = await helper.create_session(user, title="Sender")
    target_sess = await bot.root_session(user)

    # 1. Carried ThreadMessage privacy_origin with fallback: none fails closed without launching agy.
    tm = await ThreadMessage.objects.acreate(
        sender_session=sender_sess,
        recipient_session=target_sess,
        text="MEDICAL_SECRET_PAYLOAD",
        status=ThreadMessageStatus.DELIVERED,
        metadata={pools.ORIGIN_KEY: ["medical"], "report": True},
    )
    agy.plan(reply("Should not run"))
    res = await bot.ask(target_sess, "MEDICAL_SECRET_PAYLOAD", thread_message=tm)
    assert res.call is not None
    assert res.call.status == StructuredCallStatus.FAILED
    assert res.call.error_category == "policy"
    assert "privacy policy or private origin" in res.call.error
    assert agy.log() == []

    # 2. Bot.resume and Bot.recover_delegate_approval under active privacy origin_scope
    #    refuse BEFORE executing the approved tool or launching agy.
    clean_sess = await bot.create_session(user, title="Clean")
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk", "qty": 2}})
    paused = await bot.ask(clean_sess, "Add milk")
    call = paused.call
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": "batch-privacy-scope",
        "actor_id": str(user.pk),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata = {**call.metadata, "authenticated_approval_decisions": [batch]}
    await call.asave(update_fields=["metadata"])
    before_count = len(agy.log())

    agy.plan(reply("Should not resume"))
    token = authenticated_approval_batch.set(batch)
    try:
        with pools.origin_scope(["medical"], replace=True):
            resumed = await bot.resume(clean_sess, {tool_id: True})
            resumed_again = await bot.resume(clean_sess, {tool_id: True})
    finally:
        authenticated_approval_batch.reset(token)
    assert resumed.call is not None
    assert resumed.call.status == StructuredCallStatus.FAILED
    assert resumed.call.error_category == "policy_refused"
    assert "privacy policy or private origin" in resumed.call.error
    assert "tool_invocations" not in (resumed.call.metadata or {})
    assert resumed_again.call is None
    assert len(agy.log()) == before_count

    # Recovery under active privacy origin_scope on a separate paused call also fails durably.
    rec_sess = await bot.create_session(user, title="Clean recovery")
    agy.plan({"call": "add_to_list", "arguments": {"item": "eggs", "qty": 6}})
    rec_paused = await bot.ask(rec_sess, "Add eggs")
    rec_call = rec_paused.call
    rec_pending = rec_call.metadata["pending_approvals"]
    rec_tool_id = rec_pending[0]["id"]
    rec_batch = {
        "id": "batch-privacy-rec",
        "actor_id": str(user.pk),
        "call_id": str(rec_call.pk),
        "decisions": {rec_tool_id: True},
        "pending_sha256": approval_pending_digest(rec_pending),
        "shown_verified": True,
    }
    rec_call.status = StructuredCallStatus.IN_PROGRESS
    rec_call.metadata = {
        **rec_call.metadata,
        "authenticated_approval_decisions": [rec_batch],
        "delegate_approval_recovery": {
            "batch_id": rec_batch["id"],
            "pending": rec_pending,
            "decisions": {rec_tool_id: True},
            "tool_revisions": dict(rec_call.metadata["delegate_tool_revisions"]),
            "expires_at": rec_call.metadata["delegate_approval_expires_at"],
            "phase": "approval_claimed",
        },
    }
    await rec_call.asave(update_fields=["status", "metadata"])
    before_rec = len(agy.log())
    with pools.origin_scope(["medical"], replace=True):
        recovered = await bot.recover_delegate_approval(rec_sess, rec_call)
        recovered_again = await bot.recover_delegate_approval(rec_sess, rec_call)
    assert recovered.call is not None
    assert recovered.call.status == StructuredCallStatus.FAILED
    assert recovered.call.error_category == "policy_refused"
    assert "privacy policy or private origin" in recovered.call.error
    assert "tool_invocations" not in (recovered.call.metadata or {})
    assert recovered_again.call is None
    assert len(agy.log()) == before_rec


@pytest.mark.django_db(transaction=True)
async def test_privacy_origin_fallback_engine_ask_and_refused_resume_recovery(  # noqa: PLR0915
    tmp_path, agy
):
    from django_ergo.bots import messaging
    from django_ergo.bots import pools
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch
    from tests.test_bots import claude_engine
    from tests.test_bots import say

    await sync(quota)()
    fallback_yaml = FICSIT_YAML.replace(
        "      enabled: true\n",
        "      enabled: true\n      fallback: engine\n",
    )
    helper = load_bot(
        tmp_path / "helper_fb",
        fallback_yaml.replace("name: ficsit", "name: helper"),
        name="helper",
    )
    bot = load_bot(tmp_path / "ficsit_fb", fallback_yaml)
    registry = BotRegistry()
    registry.add(helper)
    registry.add(bot)

    fallback_eng = claude_engine(say("Handled on fallback engine."))
    orig_make_engine = bot.make_engine

    def make_engine_stub(session=None, *args, **kwargs):
        eng = orig_make_engine(session, *args, **kwargs)
        if not getattr(eng, "delegates_turn", False):
            fallback_eng._delegate_skipped = getattr(eng, "_delegate_skipped", None)
            return fallback_eng
        return eng

    bot.make_engine = make_engine_stub

    user = await User.objects.acreate(username=OWNER, email=OWNER, is_superuser=True)
    sender_sess = await helper.create_session(user, title="Sender")
    target_sess = await bot.root_session(user)

    # 1. With fallback: engine, carried privacy_origin skips agy and enforces the
    #    normal engine's privacy policy (refusing non-private fallback engines too).
    from django_ergo.conversation.inference_policy import PolicyError

    tm = await ThreadMessage.objects.acreate(
        sender_session=sender_sess,
        recipient_session=target_sess,
        text="MEDICAL_FALLBACK_PAYLOAD",
        status=ThreadMessageStatus.DELIVERED,
        metadata={pools.ORIGIN_KEY: ["medical"], "report": True},
    )
    agy.plan(reply("Should not run on agy"))
    with pytest.raises(PolicyError, match="privacy policy medical"):
        await bot.ask(target_sess, "MEDICAL_FALLBACK_PAYLOAD", thread_message=tm)
    assert agy.log() == []

    # 2. Even with fallback: engine, Bot.resume & Bot.recover_delegate_approval (allow_fallback=False)
    #    refuse under active privacy origin_scope before executing any tool or agy, and settle durably.
    clean_sess = await bot.create_session(user, title="Clean fallback")
    linked_tm = await ThreadMessage.objects.acreate(
        sender_session=sender_sess,
        recipient_session=clean_sess,
        text="Add milk",
        status=ThreadMessageStatus.WAITING,
    )
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk", "qty": 2}})
    paused = await bot.ask(clean_sess, "Add milk")
    call = paused.call
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": "batch-privacy-fb",
        "actor_id": str(user.pk),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata = {
        **call.metadata,
        "thread_message": str(linked_tm.pk),
        "authenticated_approval_decisions": [batch],
    }
    await call.asave(update_fields=["metadata"])
    before_count = len(agy.log())

    agy.plan(reply("Should not resume"))
    token = authenticated_approval_batch.set(batch)
    try:
        with pools.origin_scope(["medical"], replace=True):
            resumed = await bot.resume(clean_sess, {tool_id: True})
    finally:
        authenticated_approval_batch.reset(token)
    assert resumed.call is not None
    assert resumed.call.status == StructuredCallStatus.FAILED
    assert resumed.call.error_category == "policy_refused"
    assert "privacy policy or private origin" in resumed.call.error
    assert "tool_invocations" not in (resumed.call.metadata or {})
    assert len(agy.log()) == before_count
    assert await sync(messaging.busy)(clean_sess) is False
    await linked_tm.arefresh_from_db()
    assert linked_tm.status == ThreadMessageStatus.FAILED
    assert await ThreadMessage.objects.filter(in_reply_to=linked_tm).acount() == 0

    # Recovery on a separate paused call also settles durably under active privacy origin_scope.
    rec_sess = await bot.create_session(user, title="Clean fallback recovery")
    rec_tm = await ThreadMessage.objects.acreate(
        sender_session=sender_sess,
        recipient_session=rec_sess,
        text="Add eggs",
        status=ThreadMessageStatus.WAITING,
    )
    agy.plan({"call": "add_to_list", "arguments": {"item": "eggs", "qty": 6}})
    rec_paused = await bot.ask(rec_sess, "Add eggs")
    rec_call = rec_paused.call
    rec_pending = rec_call.metadata["pending_approvals"]
    rec_tool_id = rec_pending[0]["id"]
    rec_batch = {
        "id": "batch-privacy-fb-rec",
        "actor_id": str(user.pk),
        "call_id": str(rec_call.pk),
        "decisions": {rec_tool_id: True},
        "pending_sha256": approval_pending_digest(rec_pending),
        "shown_verified": True,
    }
    rec_call.status = StructuredCallStatus.IN_PROGRESS
    rec_call.metadata = {
        **rec_call.metadata,
        "thread_message": str(rec_tm.pk),
        "authenticated_approval_decisions": [rec_batch],
        "delegate_approval_recovery": {
            "batch_id": rec_batch["id"],
            "pending": rec_pending,
            "decisions": {rec_tool_id: True},
            "tool_revisions": dict(rec_call.metadata["delegate_tool_revisions"]),
            "expires_at": rec_call.metadata["delegate_approval_expires_at"],
            "phase": "approval_claimed",
        },
    }
    await rec_call.asave(update_fields=["status", "metadata"])
    before_rec = len(agy.log())
    with pools.origin_scope(["medical"], replace=True):
        recovered = await bot.recover_delegate_approval(rec_sess, rec_call)
    assert recovered.call is not None
    assert recovered.call.status == StructuredCallStatus.FAILED
    assert recovered.call.error_category == "policy_refused"
    assert "privacy policy or private origin" in recovered.call.error
    assert "tool_invocations" not in (recovered.call.metadata or {})
    assert len(agy.log()) == before_rec
    assert await sync(messaging.busy)(rec_sess) is False
    await rec_tm.arefresh_from_db()
    assert rec_tm.status == ThreadMessageStatus.FAILED
    assert await ThreadMessage.objects.filter(in_reply_to=rec_tm).acount() == 0


@pytest.mark.django_db(transaction=True)
async def test_bot_resume_carried_origin_valid_envelope_and_policy_error_settle_durably(  # noqa: PLR0915
    tmp_path, agy, monkeypatch
):
    from django_ergo.bots import messaging
    from django_ergo.bots import pools
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.conversation.models import TelegramNotice
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch
    from tests.test_bot_plugins import FakeTelegram

    await sync(quota)()
    monkeypatch.setenv("TG_RESUME_TEST_TOKEN", "fake-token")
    story_yaml = f"""
        name: storytime
        engine: {{type: claude, config: {{model: claude-test}}}}
        permissions: {{users: [{OWNER}]}}
        plugins:
          - name: telegram
            token_env: TG_RESUME_TEST_TOKEN
            owner: {OWNER}
            users:
              "1001": {{role: super_admin, label: Lee}}
            rooms:
              qa: {{chat_id: -100777888, title: QA}}
            policy:
              version: "v1"
              super_admin_roles: [super_admin]
              roles: {{super_admin: "Full"}}
              reviewer: {{model: claude-haiku}}
    """
    storytime = load_bot(tmp_path / "storytime", story_yaml, name="storytime")
    fake_tg = FakeTelegram()
    storytime.plugin("telegram").api = fake_tg
    bot_dir = tmp_path / "ficsit_res"
    fb_yaml = FICSIT_YAML.replace(
        "      enabled: true\n",
        "      enabled: true\n      fallback: engine\n",
    )
    bot = load_bot(bot_dir, fb_yaml)
    registry = BotRegistry()
    registry.add(storytime)
    registry.add(bot)

    user = await User.objects.acreate(username=OWNER, email=OWNER, is_superuser=True)
    sender_sess = await storytime.create_session(user, title="QA")

    # 1. Carried ThreadMessage privacy_origin refuses on Bot.resume outside outer origin_scope.
    s1 = await bot.create_session(user, title="Carried origin")
    agy.plan({"call": "add_to_list", "arguments": {"item": "rx", "qty": 1}})
    c1 = (await bot.ask(s1, "Refill")).call
    p1 = c1.metadata["pending_approvals"]
    t1 = p1[0]["id"]
    b1 = {
        "id": "batch-c1",
        "actor_id": str(user.pk),
        "call_id": str(c1.pk),
        "decisions": {t1: True},
        "pending_sha256": approval_pending_digest(p1),
        "shown_verified": True,
    }
    tm1 = await ThreadMessage.objects.acreate(
        sender_session=sender_sess,
        recipient_session=s1,
        text="Refill",
        status=ThreadMessageStatus.WAITING,
        metadata={pools.ORIGIN_KEY: ["medical"], "report": True},
    )
    c1.metadata = {
        **c1.metadata,
        "thread_message": str(tm1.pk),
        "authenticated_approval_decisions": [b1],
    }
    await c1.asave(update_fields=["metadata"])
    before1 = len(agy.log())
    tok = authenticated_approval_batch.set(b1)
    try:
        r1 = await bot.resume(s1, {t1: True})
    finally:
        authenticated_approval_batch.reset(tok)
    assert r1.call is not None and r1.call.status == StructuredCallStatus.FAILED
    assert r1.call.error_category == "policy_refused"
    assert "tool_invocations" not in (r1.call.metadata or {})
    assert len(agy.log()) == before1
    await tm1.arefresh_from_db()
    assert tm1.status == ThreadMessageStatus.FAILED
    assert await sync(messaging.busy)(s1) is False

    # 2. Valid Telegram envelope on delegated call settles durably with one origin notice.
    s2 = await bot.create_session(user, title="Valid TG envelope")
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk", "qty": 1}})
    c2 = (await bot.ask(s2, "Milk")).call
    p2 = c2.metadata["pending_approvals"]
    t2 = p2[0]["id"]
    b2 = {
        "id": "batch-c2",
        "actor_id": str(user.pk),
        "call_id": str(c2.pk),
        "decisions": {t2: True},
        "pending_sha256": approval_pending_digest(p2),
        "shown_verified": True,
    }
    policy = storytime.plugin("telegram").policy
    tg_env = {
        "telegram_actor": {
            "verified": True,
            "channel": "telegram",
            "telegram_user_id": "1001",
            "role": "super_admin",
            "label": "Lee",
            "bot_name": "storytime",
            "room_id": "qa",
            "chat_id": -100777888,
            "policy_version": policy.version,
            "policy_sha256": policy.sha256,
        },
        "telegram_reply_target": {
            "chat_id": -100777888,
            "message_thread_id": 42,
            "message_id": 555,
        },
    }
    tm2 = await ThreadMessage.objects.acreate(
        sender_session=sender_sess,
        recipient_session=s2,
        text="Milk",
        status=ThreadMessageStatus.WAITING,
        metadata=tg_env,
    )
    c2.metadata = {
        **c2.metadata,
        **tg_env,
        "thread_message": str(tm2.pk),
        "authenticated_approval_decisions": [b2],
    }
    await c2.asave(update_fields=["metadata"])
    tok = authenticated_approval_batch.set(b2)
    try:
        r2 = await bot.resume(s2, {t2: True})
    finally:
        authenticated_approval_batch.reset(tok)
    assert r2.call is not None and r2.call.status == StructuredCallStatus.FAILED
    assert r2.call.error_category == "policy_refused"
    await tm2.arefresh_from_db()
    assert tm2.status == ThreadMessageStatus.FAILED
    assert await TelegramNotice.objects.acount() == 1
    assert len(fake_tg.sent()) == 0  # a group room never gets a refusal

    # 2b. Decline under hard_refusal (session privacy_origin) also settles durably instead of wedging.
    s2b = await bot.create_session(user, title="Decline under privacy origin")
    agy.plan({"call": "add_to_list", "arguments": {"item": "tea", "qty": 1}})
    c2b = (await bot.ask(s2b, "Tea")).call
    p2b = c2b.metadata["pending_approvals"]
    t2b = p2b[0]["id"]
    b2b = {
        "id": "batch-c2b-decline",
        "actor_id": str(user.pk),
        "call_id": str(c2b.pk),
        "decisions": {t2b: False},
        "pending_sha256": approval_pending_digest(p2b),
        "shown_verified": True,
    }
    tm2b = await ThreadMessage.objects.acreate(
        sender_session=sender_sess,
        recipient_session=s2b,
        text="Tea",
        status=ThreadMessageStatus.WAITING,
    )
    c2b.metadata = {
        **c2b.metadata,
        "thread_message": str(tm2b.pk),
        "authenticated_approval_decisions": [b2b],
    }
    await c2b.asave(update_fields=["metadata"])
    s2b.metadata = {**(s2b.metadata or {}), pools.ORIGIN_KEY: ["medical"]}
    await s2b.asave(update_fields=["metadata"])
    tok = authenticated_approval_batch.set(b2b)
    try:
        r2b = await bot.resume(s2b, {t2b: False})
    finally:
        authenticated_approval_batch.reset(tok)
    assert r2b.call is not None and r2b.call.status == StructuredCallStatus.FAILED
    assert r2b.call.error_category == "policy_refused"
    assert "tool_invocations" not in (r2b.call.metadata or {})
    await tm2b.arefresh_from_db()
    assert tm2b.status == ThreadMessageStatus.FAILED
    assert await sync(messaging.busy)(s2b) is False

    # 3. Hot-reloaded PolicyError on Bot.resume settles durably without wedging the session.
    s3 = await bot.create_session(user, title="PolicyError reload")
    agy.plan({"call": "add_to_list", "arguments": {"item": "bread", "qty": 1}})
    c3 = (await bot.ask(s3, "Bread")).call
    p3 = c3.metadata["pending_approvals"]
    t3 = p3[0]["id"]
    b3 = {
        "id": "batch-c3",
        "actor_id": str(user.pk),
        "call_id": str(c3.pk),
        "decisions": {t3: True},
        "pending_sha256": approval_pending_digest(p3),
        "shown_verified": True,
    }
    tm3 = await ThreadMessage.objects.acreate(
        sender_session=sender_sess,
        recipient_session=s3,
        text="Bread",
        status=ThreadMessageStatus.WAITING,
    )
    c3.metadata = {
        **c3.metadata,
        "thread_message": str(tm3.pk),
        "authenticated_approval_decisions": [b3],
    }
    await c3.asave(update_fields=["metadata"])
    reloaded = load_bot(
        tmp_path / "ficsit_res_reloaded",
        fb_yaml.replace(
            f"permissions: {{users: [{OWNER}]}}",
            f"permissions: {{users: [{OWNER}, ryan@example.com]}}",
        ),
    )
    tok = authenticated_approval_batch.set(b3)
    try:
        r3 = await reloaded.resume(s3, {t3: True})
    finally:
        authenticated_approval_batch.reset(tok)
    assert r3.call is not None and r3.call.status == StructuredCallStatus.FAILED
    assert r3.call.error_category == "policy_refused"
    assert "permissions.users" in r3.call.error
    await tm3.arefresh_from_db()
    assert tm3.status == ThreadMessageStatus.FAILED
    assert await sync(messaging.busy)(s3) is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("entry", ["resume", "recover"])
@pytest.mark.parametrize(
    "fault_stage", ["messaging_fail", "pre_failed_orphan", "notice", "redispatch"]
)
async def test_delegate_refusal_settlement_crash_boundaries_resumable_and_idempotent(  # noqa: C901, PLR0915
    tmp_path, agy, monkeypatch, entry, fault_stage
):
    from django_ergo.bots import messaging
    from django_ergo.bots import policy_review
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.models import TelegramNotice
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch
    from tests.test_bot_plugins import FakeTelegram

    await sync(quota)()
    monkeypatch.setenv("TG_CRASH_TEST_TOKEN", "fake-token")
    story_yaml = f"""
        name: storytime
        engine: {{type: claude, config: {{model: claude-test}}}}
        permissions: {{users: [{OWNER}]}}
        plugins:
          - name: telegram
            token_env: TG_CRASH_TEST_TOKEN
            owner: {OWNER}
            users:
              "1001": {{role: super_admin, label: Lee}}
            rooms:
              qa: {{chat_id: -100777888, title: QA}}
            policy:
              version: "v1"
              super_admin_roles: [super_admin]
              roles: {{super_admin: "Full"}}
              reviewer: {{model: claude-haiku}}
    """
    storytime = load_bot(tmp_path / "storytime", story_yaml, name="storytime")
    fake_tg = FakeTelegram()
    storytime.plugin("telegram").api = fake_tg
    fb_yaml = FICSIT_YAML.replace(
        "      enabled: true\n",
        "      enabled: true\n      fallback: engine\n",
    )
    bot = load_bot(tmp_path / "ficsit_crash", fb_yaml)
    registry = BotRegistry()
    registry.add(storytime)
    registry.add(bot)

    user = await User.objects.acreate(username=OWNER, email=OWNER, is_superuser=True)
    sender_sess = await storytime.create_session(user, title="QA")
    session = await bot.create_session(user, title=f"Crash {entry} {fault_stage}")

    agy.plan({"call": "add_to_list", "arguments": {"item": "milk", "qty": 2}})
    call = (await bot.ask(session, "Add milk")).call
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": f"batch-crash-{entry}-{fault_stage}",
        "actor_id": str(user.pk),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    policy = storytime.plugin("telegram").policy
    tg_env = {
        "telegram_actor": {
            "verified": True,
            "channel": "telegram",
            "telegram_user_id": "1001",
            "role": "super_admin",
            "label": "Lee",
            "bot_name": "storytime",
            "room_id": "qa",
            "chat_id": -100777888,
            "policy_version": policy.version,
            "policy_sha256": policy.sha256,
        },
        "telegram_reply_target": {
            "chat_id": -100777888,
            "message_thread_id": 42,
            "message_id": 555,
        },
    }
    tm = await ThreadMessage.objects.acreate(
        sender_session=sender_sess,
        recipient_session=session,
        text="Add milk",
        status=ThreadMessageStatus.WAITING,
        metadata=tg_env,
    )
    meta = {
        **call.metadata,
        **tg_env,
        "thread_message": str(tm.pk),
        "authenticated_approval_decisions": [batch],
        "tool_invocations": {"prior_tool": {"status": "completed", "result": "kept"}},
    }
    if entry == "recover":
        call.status = StructuredCallStatus.IN_PROGRESS
        meta["delegate_approval_recovery"] = {
            "batch_id": batch["id"],
            "pending": pending,
            "decisions": {tool_id: True},
            "tool_revisions": dict(call.metadata["delegate_tool_revisions"]),
            "expires_at": call.metadata["delegate_approval_expires_at"],
            "phase": "approval_claimed",
        }
    call.metadata = meta
    await call.asave(update_fields=["status", "metadata"])
    before_agy = len(agy.log())

    redispatched = []
    orig_fail = messaging.fail
    orig_announce = policy_review.announce_refusal
    orig_redispatch = messaging.redispatch_waiting
    fault_fired = {"done": False}

    def fail_once(*args, **kwargs):
        if fault_stage == "messaging_fail" and not fault_fired["done"]:
            fault_fired["done"] = True
            msg = "injected crash before ThreadMessage.fail"
            raise RuntimeError(msg)
        return orig_fail(*args, **kwargs)

    def announce_once(*args, **kwargs):
        if fault_stage == "notice" and not fault_fired["done"]:
            fault_fired["done"] = True
            msg = "injected crash before announce_refusal"
            raise RuntimeError(msg)
        return orig_announce(*args, **kwargs)

    def redispatch_once(sess_id, *args, **kwargs):
        if fault_stage == "redispatch" and not fault_fired["done"]:
            fault_fired["done"] = True
            msg = "injected crash before redispatch_waiting"
            raise RuntimeError(msg)
        redispatched.append(str(sess_id))
        return orig_redispatch(sess_id, *args, **kwargs)

    monkeypatch.setattr(messaging, "fail", fail_once)
    monkeypatch.setattr(policy_review, "announce_refusal", announce_once)
    monkeypatch.setattr(messaging, "redispatch_waiting", redispatch_once)

    async def attempt():
        tok = authenticated_approval_batch.set(batch)
        try:
            if entry == "resume":
                return await bot.resume(session, {tool_id: True}, call_id=str(call.pk))
            return await bot.recover_delegate_approval(session, call)
        finally:
            authenticated_approval_batch.reset(tok)

    if fault_stage == "pre_failed_orphan":
        # Simulate external/partial failure where call became FAILED (policy_refused)
        # before linked ThreadMessage, TelegramNotice, or redispatch ran.
        await StructuredCall.objects.filter(pk=call.pk).aupdate(
            status=StructuredCallStatus.FAILED,
            error="Delegated approval refused before crash.",
            error_category=policy_review.POLICY_REFUSED_CATEGORY,
        )
        await call.arefresh_from_db()
    else:
        with pytest.raises(RuntimeError, match="injected crash"):
            await attempt()
        await call.arefresh_from_db()
        await tm.arefresh_from_db()
        if fault_stage == "messaging_fail":
            # Transaction rolled back cleanly: call is not orphaned as FAILED.
            assert call.status == (
                StructuredCallStatus.AWAITING_APPROVAL
                if entry == "resume"
                else StructuredCallStatus.IN_PROGRESS
            )
            assert tm.status == ThreadMessageStatus.WAITING
        elif fault_stage == "notice":
            # Atomic commit persisted FAILED call, FAILED message, and durable TelegramNotice outbox!
            assert call.status == StructuredCallStatus.FAILED
            assert tm.status == ThreadMessageStatus.FAILED
            assert await TelegramNotice.objects.acount() == 1
            assert len(fake_tg.sent()) == 0
        elif fault_stage == "redispatch":
            # Notice was settled (kept out of the group room) before crash; redispatch has not succeeded yet.
            assert len(fake_tg.sent()) == 0
            assert redispatched == []

    # Retry completes settlement cleanly without running tools or duplicating notices.
    retried = await attempt()
    assert retried.call is not None
    assert retried.call.status == StructuredCallStatus.FAILED
    assert retried.call.error_category == policy_review.POLICY_REFUSED_CATEGORY
    assert retried.call.metadata["tool_invocations"]["prior_tool"]["result"] == "kept"
    assert tool_id not in retried.call.metadata["tool_invocations"]
    await tm.arefresh_from_db()
    assert tm.status == ThreadMessageStatus.FAILED
    assert await ThreadMessage.objects.filter(in_reply_to=tm).acount() == 0
    assert await TelegramNotice.objects.acount() == 1
    assert len(fake_tg.sent()) == 0  # a group room never gets a refusal
    assert str(session.pk) in redispatched
    assert await sync(messaging.busy)(session) is False
    assert len(agy.log()) == before_agy

    # Subsequent replay is a strict idempotent no-op (no duplicate notice, no extra redispatch).
    replay = await attempt()
    assert replay.call is None
    assert len(fake_tg.sent()) == 0  # a group room never gets a refusal
    assert len(redispatched) == 1


def sync(fn):
    from asgiref.sync import sync_to_async

    return sync_to_async(fn, thread_sensitive=True)


def test_delegate_allow_unapproved_exec_opt_in(tmp_path):
    """Explicit delegate.allow_unapproved_exec: true bypasses only the mixed
    unapproved-exec/approval-gated refusal while preserving all owner/channel/privacy guards."""
    from types import SimpleNamespace

    from django_ergo.bots.definition import BotDefinition
    from django_ergo.bots.delegate import delegate_refusal

    class UnapprovedPlugin:
        name = "bash"

        def delegate_unapproved_exec(self):
            return True

        def toolkits(self, _ctx):
            return []

        def agent_managers(self):
            return {}

    class GatedPlugin:
        name = "kubectl"

        def delegate_unapproved_exec(self):
            return False

        def toolkits(self, _ctx):
            from django_ergo.bots.tools import FunctionToolkit
            from django_ergo.bots.tools import bot_tool

            @bot_tool(requires_approval=True)
            def kubectl_run() -> str:
                """Run kubectl."""
                return "ok"

            return [FunctionToolkit([kubectl_run])]

        def agent_managers(self):
            return {}

    def make_bot(
        extra_delegate: str = "",
        users: str = '["lee@example.com"]',
        private: bool = False,
    ):
        d = tmp_path / f"bot-{abs(hash((extra_delegate, users, private)))}"
        d.mkdir(exist_ok=True)
        (d / "agents.md").write_text("hi", encoding="utf-8")
        (d / "bot.yaml").write_text(
            f"""
name: devbox
description: test
private: {"true" if private else "false"}
permissions:
  users: {users}
delegate:
  agent: antigravity
  enabled: true
  owner: lee@example.com
{extra_delegate}
""",
            encoding="utf-8",
        )
        defn = BotDefinition.load(d)
        return SimpleNamespace(
            name="devbox",
            definition=defn,
            plugins=[UnapprovedPlugin(), GatedPlugin()],
            private_pool=None,
            providers=providers(),
            tool_modules=[],
            skill_tool_modules={},
            tables=[],
        )

    # Default (omitted): refused by indirect_approval_bypass_refusal.
    assert "can bypass approval-gated tools" in delegate_refusal(make_bot())
    # Explicit opt-in on owner-only bot: allowed.
    assert delegate_refusal(make_bot("  allow_unapproved_exec: true\n")) == ""
    # Opt-in never weakens owner-only or private guards.
    assert "permissions.users" in delegate_refusal(
        make_bot("  allow_unapproved_exec: true\n", users="[]")
    )
    assert "private" in delegate_refusal(
        make_bot("  allow_unapproved_exec: true\n", private=True)
    )


def test_per_turn_mcp_server_name_isolation(tmp_path):
    """Per-turn MCP server names isolate concurrent delegated turns in settings,
    workspace mcp_config/hooks, and the PreToolUse hook guard."""
    import json

    from django_ergo.conversation.engines.agy_delegate import AgyDelegateEngine
    from django_ergo.conversation.engines.agy_delegate import agy_settings
    from django_ergo.conversation.engines.agy_delegate import write_workspace
    from django_ergo.conversation.engines.agy_mcp_bridge import hook_decision

    turn_server = "ergo-a1b2c3d4e5f6"
    settings = agy_settings(turn_server)
    assert settings["permissions"]["allow"] == [f"mcp({turn_server}/*)"]

    write_workspace(
        tmp_path,
        rules="",
        socket_path="/tmp/test.sock",
        token="tok",
        python="/usr/bin/python3",
        server_name=turn_server,
    )
    mcp_cfg = json.loads((tmp_path / ".agents" / "mcp_config.json").read_text())
    assert list(mcp_cfg["mcpServers"]) == [turn_server]
    assert (
        mcp_cfg["mcpServers"][turn_server]["env"]["ERGO_MCP_SERVER_NAME"] == turn_server
    )
    hooks_text = (tmp_path / ".agents" / "hooks.json").read_text()
    assert f"--hook {turn_server}" in hooks_text

    # Hook allows only this turn's server name and denies default "ergo" or another turn.
    assert (
        hook_decision(
            {
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {"ServerName": turn_server},
                }
            },
            server_name=turn_server,
        )["decision"]
        == "allow"
    )
    assert (
        hook_decision(
            {"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "ergo"}}},
            server_name=turn_server,
        )["decision"]
        == "deny"
    )
    engine = AgyDelegateEngine({"owner": "lee@example.com"})
    argv = engine.argv(server_name=turn_server)
    assert f"mcp({turn_server}/*)" in argv[argv.index("--settings") + 1]


@pytest.mark.django_db(transaction=True)
def test_pooled_bot_runs_agy_delegate_even_when_pools_are_exhausted(
    tmp_path, agy, monkeypatch
):
    """When pools are configured (e.g. subs rolled over to an unfunded/capped
    paid-gemini pool), an eligible owner-only turn still delegates to agy
    instead of being shadowed or blocked by pool routing."""
    from django_ergo.bots.providers import parse_providers
    from django_ergo.conversation.models import ModelPoolPreference

    pooled_cfg = parse_providers(
        """
default: auto/medium
providers:
  claude:
    type: claude
    transport: cli
    models: [claude-opus-5-5]
  google-ai:
    type: antigravity
    transport: cli
  google:
    type: google
    api_key_env: TEST_POOL_GOOGLE_KEY
    models:
      - {name: gemini-4-neon, price: {input: 2, output: 12}}
tiers:
  medium: [claude/claude-opus-5-5]
agents:
  medium:
    - {agent: antigravity, model: antigravity/gemini-4-neon-high, provider: google-ai}
auto_rollover: true
pools:
  - name: subs
    label: Subscriptions
    rollover_out: true
    routes: [google-ai, claude]
  - name: paid-gemini
    label: Paid Gemini API
    owner: lee
    allow_auto_entry: true
    routes: [google]
    budget_usd: 10
    expires: 2099-12-31
    tiers: {medium: [google/gemini-4-neon]}
"""
    )
    monkeypatch.setenv("TEST_POOL_GOOGLE_KEY", "test-key")
    monkeypatch.setattr(Bot, "providers", property(lambda self: pooled_cfg))

    bot = load_bot(
        tmp_path,
        f"""
        name: ficsit
        description: Pooled delegate test
        engine: {{config: {{model: auto/medium}}}}
        tools: [tools/pantry.py]
        chats: {{main: {{skills: [pantry]}}}}
        delegate:
          agent: antigravity
          enabled: true
          owner: {OWNER}
          model: gemini-4-neon-high
          timeout_seconds: 20
          fallback: engine
        permissions: {{users: [{OWNER}]}}
        """,
    )
    user = User.objects.create_user(username="lee", email=OWNER)
    # Simulate claude exhausted and active pool stuck on unfunded paid-gemini.
    ModelPoolPreference.objects.create(
        key=f"user:{user.pk}",
        user=user,
        active_pool="paid-gemini",
        rolled_from="subs",
    )
    ProviderUsage.objects.update_or_create(
        provider="claude",
        defaults={"windows": {"five_hour": {"used": 100.0}, "weekly": {"used": 23.0}}},
    )
    quota(used=10.0)
    agy.plan({"reply": "Pooled agy reply."})

    session = asyncio.run(bot.create_session(user))
    result = asyncio.run(bot.ask(session, "Still working on free Gemini?"))
    assert result.text == "Pooled agy reply."
    assert result.call.engine_type == "antigravity"
    assert (result.call.metadata or {}).get("delegate_skipped") is None


@pytest.mark.django_db(transaction=True)
async def test_delegate_bridge_warns_once_at_80_percent_and_stops_at_100(tmp_path):
    from django_ergo.conversation.adapters import ClaudeToolAdapter
    from django_ergo.conversation.delegate import DelegateToolBridge
    from django_ergo.conversation.models import MessageBlock
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.structured import StructuredCallSpec
    from django_ergo.conversation.structured import _MemoryTranscript
    from django_ergo.conversation.structured import _Run
    from django_ergo.conversation.tool_dispatch import ToolError
    from django_ergo.conversation.toolkit import Toolkit
    from tests.test_conversation_structured import Plan
    from tests.test_conversation_structured import claude_engine

    class MixedToolkit(Toolkit):
        def has_tool(self, tool_name):
            return tool_name in {"ping", "boom"}

        def execute_tool(self, tool_name, arguments):
            if tool_name == "boom":
                msg = "bad input"
                raise ToolError(msg, category="invalid_argument")
            return {"n": arguments["n"]}

        def get_tools_schema(self, adapter):
            return [
                {"name": "ping", "input_schema": {"type": "object"}},
                {"name": "boom", "input_schema": {"type": "object"}},
            ]

        def render_overview(self):
            return ""

    user = await User.objects.acreate(username="bridge-budget")
    session = await ConversationSession.objects.acreate(user=user, bot_name="ficsit")
    engine = claude_engine()
    spec = StructuredCallSpec(
        kind="chat_reply",
        response_model=Plan,
        toolkits=[MixedToolkit()],
        max_turns=100,
        output_tool_name="send_reply",
    )
    call = await StructuredCall.objects.acreate(
        kind="chat_reply", user=user, session=session, request="go"
    )
    transcript = _MemoryTranscript(engine, call, [])
    run = _Run(engine, transcript, call, spec, user, None, allow_approvals=False)
    run.adapter = ClaudeToolAdapter()
    bridge = DelegateToolBridge(run, max_calls=100)

    expected_warning = (
        "20 tool calls remaining in this turn — dispatch your worker or wrap up cleanly"
    )
    for i in range(1, 101):
        tool_name = "boom" if i == 80 else "ping"
        res = await bridge.call_tool({"name": tool_name, "arguments": {"n": i}})
        texts = [block["text"] for block in res["content"]]
        if i == 80:
            assert res["isError"] is True
            # Structured JSON error payload in content[0] remains valid JSON.
            payload = json.loads(texts[0])
            assert payload["category"] == "invalid_argument"
            assert payload["error"] == "bad input"
            assert texts[1] == expected_warning
        else:
            assert res["isError"] is False
            assert len(texts) == 1
            assert json.loads(texts[0]) == {"n": i}

    # Transcript keeps clean tool results without the injected warning text.
    assert len(transcript.messages) == 200
    assert "tool calls remaining" not in json.dumps(transcript.messages)
    assert not await MessageBlock.objects.filter(
        message__session=session, tool_result_content__contains="tool calls remaining"
    ).aexists()

    # Call 101 hits the hard stop at 100.
    over = await bridge.call_tool({"name": "ping", "arguments": {"n": 101}})
    assert over["isError"] is True
    assert "limit of 100 tool calls" in over["content"][0]["text"]


def _fake_bridge_run():
    from django_ergo.conversation.adapters import ClaudeToolAdapter
    from django_ergo.conversation.structured import StructuredCallSpec
    from django_ergo.conversation.toolkit import Toolkit
    from tests.test_conversation_structured import Plan

    class SimpleToolkit(Toolkit):
        def has_tool(self, tool_name):
            return tool_name == "ping"

        def execute_tool(self, tool_name, arguments):
            return f"pong-{arguments['n']}"

        def get_tools_schema(self, adapter):
            return [{"name": "ping", "input_schema": {"type": "object"}}]

        def render_overview(self):
            return ""

    async def append_tool_exchange(_calls):
        return None

    async def run_tool(name, args, _tool_id, **_kwargs):
        if name == "send_reply":
            return "Validation error", True
        return f"pong-{args['n']}", False

    return SimpleNamespace(
        spec=StructuredCallSpec(
            kind="chat_reply",
            response_model=Plan,
            toolkits=[SimpleToolkit()],
            max_turns=100,
            output_tool_name="send_reply",
        ),
        toolkits=[SimpleToolkit()],
        adapter=ClaudeToolAdapter(),
        transcript=SimpleNamespace(append_tool_exchange=append_tool_exchange),
        submit=SimpleNamespace(),
        fence=None,
        call=SimpleNamespace(metadata={}),
        needs_approval=lambda _name: False,
        run_tool=run_tool,
    )


@pytest.mark.asyncio
async def test_delegate_bridge_accounts_for_previous_calls_and_skips_output_tool():
    from django_ergo.conversation.delegate import DelegateToolBridge

    fake_run = _fake_bridge_run()
    # Resumed segment: 30 previous calls, 70 remaining -> call 50 hits 80/100 (20 left).
    bridge = DelegateToolBridge(fake_run, max_calls=70, previous_calls=30)
    for i in range(1, 50):
        res = await bridge.call_tool({"name": "ping", "arguments": {"n": i}})
        assert len(res["content"]) == 1

    # Output tool at call 80 skips the warning and leaves warning_sent False.
    out_res = await bridge.call_tool({"name": "send_reply", "arguments": {"x": 1}})
    assert len(out_res["content"]) == 1
    assert bridge.warning_sent is False

    # Next non-output call (total 81, 19 left) gets the warning once.
    warn_res = await bridge.call_tool({"name": "ping", "arguments": {"n": 50}})
    assert [b["text"] for b in warn_res["content"]] == [
        "pong-50",
        "19 tool calls remaining in this turn — dispatch your worker or wrap up cleanly",
    ]
    assert bridge.warning_sent is True

    # Subsequent calls and a new resumed bridge with warning_sent=True never duplicate.
    next_res = await bridge.call_tool({"name": "ping", "arguments": {"n": 51}})
    assert len(next_res["content"]) == 1

    resumed_after_warning = DelegateToolBridge(
        fake_run, max_calls=15, previous_calls=85, warning_sent=True
    )
    after = await resumed_after_warning.call_tool(
        {"name": "ping", "arguments": {"n": 86}}
    )
    assert len(after["content"]) == 1


@pytest.mark.django_db(transaction=True)
async def test_delegated_turn_persists_warning_flag_across_pause_resume(tmp_path, agy):
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    await sync(quota)()
    tools = TOOLS.replace(
        '@bot_tool(description="Count',
        '@bot_tool(repeat_safe=True, description="Count',
    )
    bot = load_bot(
        tmp_path,
        FICSIT_YAML + "    max_turns: 10\n",
        tools=tools,
    )
    session = await owner_chat(bot)
    # 7 read calls + 1 approval-gated call (call 8 = 80% of 10 -> pauses before result).
    agy.plan(
        *[
            {"call": "pantry_count", "arguments": {"item": f"item-{i}"}}
            for i in range(1, 8)
        ],
        {"call": "add_to_list", "arguments": {"item": "milk", "qty": 1}},
    )
    paused = await bot.ask(session, "Count and add milk")
    assert paused.needs_approval
    call = paused.call
    assert call.metadata["delegate_tool_call_count"] == 8
    assert call.metadata["delegate_budget_warning_sent"] is False

    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": "batch-warn",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata["authenticated_approval_decisions"] = [batch]
    await call.asave(update_fields=["metadata"])

    # After resume, call 9 (1 remaining) warns once; send_reply finishes cleanly.
    agy.plan(
        {"call": "pantry_count", "arguments": {"item": "final"}},
        reply("Done."),
    )
    token = authenticated_approval_batch.set(batch)
    try:
        done = await bot.resume(session, {tool_id: True})
    finally:
        authenticated_approval_batch.reset(token)

    assert done.call.status == StructuredCallStatus.COMPLETED
    assert done.call.metadata["delegate_budget_warning_sent"] is True
    final_call = [e for e in agy.log() if e.get("call") == "pantry_count"][-1]
    assert [b["text"] for b in final_call["result"]["content"]][1] == (
        "1 tool calls remaining in this turn — dispatch your worker or wrap up cleanly"
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("reason", ["shown_verified", "expired"])
async def test_delegate_resume_logs_warning_with_rejection_reason(
    tmp_path, agy, caplog, reason
):
    import logging
    from datetime import timedelta

    from django.utils import timezone

    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}})
    paused = await bot.ask(session, "Add milk")
    call = paused.call
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": "batch-log-1",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": reason != "shown_verified",
    }
    call.metadata["authenticated_approval_decisions"] = [batch]
    if reason == "expired":
        call.metadata["delegate_approval_expires_at"] = (
            timezone.now() - timedelta(minutes=5)
        ).isoformat()
    await call.asave(update_fields=["metadata"])

    token = authenticated_approval_batch.set(batch)
    try:
        with caplog.at_level(logging.WARNING):
            resumed = await bot.resume(session, {tool_id: True})
    finally:
        authenticated_approval_batch.reset(token)

    assert resumed.call is None
    fresh = await StructuredCall.objects.aget(pk=call.pk)
    assert fresh.status == StructuredCallStatus.AWAITING_APPROVAL
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(str(call.pk) in msg and reason in msg for msg in warnings), warnings
    assert any(
        str(session.id) in msg
        and str(call.pk) in msg
        and "antigravity" in msg
        and "Delegated approval requires" in msg
        for msg in warnings
    ), warnings


@pytest.mark.django_db(transaction=True)
async def test_delegate_resume_with_non_delegate_engine_raises_structured_call_error(
    tmp_path, agy, caplog
):
    import logging

    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.structured import StructuredCallError
    from django_ergo.conversation.structured import resume_structured_call
    from django_ergo.conversation.toolkit import approval_pending_digest
    from django_ergo.conversation.toolkit import authenticated_approval_batch
    from tests.test_bots import claude_engine
    from tests.test_bots import say

    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    session = await owner_chat(bot)
    agy.plan({"call": "add_to_list", "arguments": {"item": "milk"}})
    paused = await bot.ask(session, "Add milk")
    call = paused.call
    assert call.engine_type == "antigravity"
    pending = call.metadata["pending_approvals"]
    tool_id = pending[0]["id"]
    batch = {
        "id": "batch-non-del-1",
        "actor_id": str(session.user_id),
        "call_id": str(call.pk),
        "decisions": {tool_id: True},
        "pending_sha256": approval_pending_digest(pending),
        "shown_verified": True,
    }
    call.metadata["authenticated_approval_decisions"] = [batch]
    await call.asave(update_fields=["metadata"])

    non_delegate = claude_engine(say("hi"))
    assert not getattr(non_delegate, "delegates_turn", False)
    assert not hasattr(non_delegate, "owner")

    toolkits, builder = await bot._prepare(session, "", incoming=False)
    spec = bot.reply_spec(toolkits, session)
    token = authenticated_approval_batch.set(batch)
    try:
        with caplog.at_level(logging.WARNING), pytest.raises(StructuredCallError):
            await resume_structured_call(
                spec,
                call,
                {tool_id: True},
                engine=non_delegate,
                context_builder=builder,
            )
    finally:
        authenticated_approval_batch.reset(token)

    fresh = await StructuredCall.objects.aget(pk=call.pk)
    assert fresh.status == StructuredCallStatus.AWAITING_APPROVAL
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(
        str(call.pk) in msg and "engine_not_delegated" in msg for msg in warnings
    ), warnings


@pytest.mark.django_db(transaction=True)
async def test_owner_sealed_upload_passes_for_api_key_and_session(tmp_path, agy):
    from django_ergo.conversation.attachments import UPLOAD_ATTRIBUTION_KEY
    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.delegate import owner_only_decision

    await sync(quota)()
    bot = load_bot(tmp_path / "ficsit", FICSIT_FALLBACK_YAML)
    owner = await User.objects.acreate(username=OWNER, email=OWNER)

    for auth_by in ("ergonaut_api_key", "ergonaut_session"):
        session = await bot.create_session(owner, title=f"Upload {auth_by}")
        row = await sync(save_session_file)(
            session,
            "note.txt",
            b"owner upload bytes",
            source="upload",
            metadata={
                "uploaded_by": OWNER,
                UPLOAD_ATTRIBUTION_KEY: {"kind": "django_user", "seal": "ignored"},
            },
            uploaded_by_user=owner,
            authenticated_by=auth_by,
        )
        assert row.metadata[UPLOAD_ATTRIBUTION_KEY]["authenticated_by"] == auth_by
        assert row.metadata[UPLOAD_ATTRIBUTION_KEY]["seal"] != "ignored"
        assert await sync(owner_only_decision)(session, OWNER) == ("", False)

        agy.plan(reply(f"Handled {auth_by}."))
        res = await bot.ask(
            session,
            "Check this file",
            author={
                "kind": "django_user",
                "ref": str(owner.pk),
                "authenticated_by": auth_by,
            },
        )
        assert res.call.status == StructuredCallStatus.COMPLETED
        assert res.call.engine_type == "antigravity"
        assert "delegate_skipped" not in (res.call.metadata or {})


@pytest.mark.django_db(transaction=True)
async def test_non_owner_and_spoofed_or_unattributed_uploads_fail_closed(tmp_path):
    from django_ergo.conversation.attachments import UPLOAD_ATTRIBUTION_KEY
    from django_ergo.conversation.attachments import Attachment
    from django_ergo.conversation.attachments import save_attachments
    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.delegate import owner_only_decision
    from django_ergo.conversation.models import ConversationAttachment

    bot = load_bot(tmp_path / "ficsit", FICSIT_FALLBACK_YAML)
    owner = await User.objects.acreate(username=OWNER, email=OWNER)
    other = await User.objects.acreate(
        username="other-admin@example.com", email="other-admin@example.com"
    )

    # Caller-supplied attribution metadata without server credentials is stripped.
    spoof_strip_sess = await bot.create_session(owner, title="Strip spoof")
    stripped = await sync(save_session_file)(
        spoof_strip_sess,
        "spoof.txt",
        b"data",
        source="upload",
        metadata={
            "uploaded_by": OWNER,
            UPLOAD_ATTRIBUTION_KEY: {
                "kind": "django_user",
                "ref": str(owner.pk),
                "authenticated_by": "ergonaut_session",
                "seal": "forged",
            },
        },
    )
    assert UPLOAD_ATTRIBUTION_KEY not in (stripped.metadata or {})
    assert (
        "unverified authorship"
        in (await sync(owner_only_decision)(spoof_strip_sess, OWNER))[0]
    )

    # Legacy username-only metadata, forged seals, and cross-session copied seals fail closed.
    valid_sess = await bot.create_session(owner, title="Valid source")
    valid_row = await sync(save_session_file)(
        valid_sess,
        "real.txt",
        b"real",
        source="upload",
        uploaded_by_user=owner,
        authenticated_by="ergonaut_api_key",
    )
    for label, meta in (
        ("legacy_username_only", {"uploaded_by": OWNER}),
        (
            "forged_seal",
            {
                UPLOAD_ATTRIBUTION_KEY: {
                    "kind": "django_user",
                    "ref": str(owner.pk),
                    "authenticated_by": "ergonaut_api_key",
                    "seal": "v1:deadbeef",
                }
            },
        ),
        ("copied_cross_session_seal", dict(valid_row.metadata)),
    ):
        bad_sess = await bot.create_session(owner, title=label)
        await ConversationAttachment.objects.acreate(
            session=bad_sess,
            source="upload",
            kind="document",
            media_type="text/plain",
            filename=f"{label}.txt",
            metadata=meta,
        )
        r, fb = await sync(owner_only_decision)(bad_sess, OWNER)
        assert "unverified authorship" in r, label
        assert fb is True, label

    # Non-owner uploaded attachment is a hard django_user violation (no fallback).
    wrong_user_sess = await bot.create_session(owner, title="Wrong uploader")
    wrong_user_sess.metadata = {"privacy_origin": ["personal"]}
    await wrong_user_sess.asave(update_fields=["metadata"])
    await sync(save_session_file)(
        wrong_user_sess,
        "other.txt",
        b"from other",
        source="upload",
        uploaded_by_user=other,
        authenticated_by="ergonaut_session",
    )
    r_wrong, fb_wrong = await sync(owner_only_decision)(wrong_user_sess, OWNER)
    assert "another participant (django_user)" in r_wrong
    assert fb_wrong is False

    # Message-bound attachments carrying upload provenance without a valid seal fail closed.
    msg_sess = await bot.create_session(owner, title="Message upload check")
    owner_msg = await add_message(
        msg_sess,
        "user",
        [{"block_type": "text", "text": "hello"}],
        author={"kind": "django_user", "ref": str(owner.pk)},
    )
    await save_attachments(
        msg_sess,
        owner_msg.sequence,
        [
            Attachment(
                media_type="text/plain",
                data=b"x",
                filename="x.txt",
                metadata={"uploaded_as": "fake-id"},
            )
        ],
    )
    r_msg, fb_msg = await sync(owner_only_decision)(msg_sess, OWNER)
    assert "unverified authorship" in r_msg
    assert fb_msg is True

    # source="message" with message_sequence=None fails closed even with sealed metadata.
    null_msg_sess = await bot.create_session(owner, title="Null message sequence")
    await ConversationAttachment.objects.acreate(
        session=null_msg_sess,
        source="message",
        message_sequence=None,
        kind="document",
        media_type="text/plain",
        filename="orphan.txt",
        metadata=dict(valid_row.metadata),
    )
    r_null, fb_null = await sync(owner_only_decision)(null_msg_sess, OWNER)
    assert "unverified authorship" in r_null
    assert fb_null is True


@pytest.mark.django_db(transaction=True)
async def test_valid_owner_pending_upload_does_not_poison_after_refusal_or_error(
    tmp_path, agy
):
    from django_ergo.conversation.attachments import save_session_file

    await sync(quota)(used=99.0)
    bot = load_bot(tmp_path / "ficsit", FICSIT_YAML)
    session = await owner_chat(bot)
    owner = await sync(lambda: session.user)()
    await sync(save_session_file)(
        session,
        "pending.txt",
        b"owner pending file",
        source="upload",
        uploaded_by_user=owner,
        authenticated_by="ergonaut_api_key",
    )

    # First turn refuses due to quota while the valid owner upload is still at message_sequence=None.
    agy.plan(reply("Should not run while quota exhausted."))
    refused = await bot.ask(
        session,
        "First try",
        author={
            "kind": "django_user",
            "ref": str(owner.pk),
            "authenticated_by": "ergonaut_api_key",
        },
    )
    assert refused.call.status == StructuredCallStatus.FAILED
    assert refused.call.error_category == "policy"
    assert agy.log() == []

    # Quota recovers: the valid pending upload must NOT poison future turns on agy.
    await sync(quota)(used=5.0)
    agy.plan(reply("Recovered and ran on agy."))
    ok = await bot.ask(
        session,
        "Second try",
        author={
            "kind": "django_user",
            "ref": str(owner.pk),
            "authenticated_by": "ergonaut_api_key",
        },
    )
    assert ok.call.status == StructuredCallStatus.COMPLETED
    assert ok.call.engine_type == "antigravity"
    assert ok.text == "Recovered and ran on agy."
    assert len([entry for entry in agy.log() if "argv" in entry]) == 1
