"""The agy delegate engine (docs/agy-delegate-engine.md), against a fake agy.

``tests/fixtures/fake_agy.py`` plays agy: it reads the stream-json prompt,
starts the workspace's MCP server (Ergo's relay) and calls the bot's tools
through it. No real agy, login or Gemini call is involved.
"""

from __future__ import annotations

import json
import os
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


def load_bot(tmp_path, yaml_text, name="ficsit"):
    folder = tmp_path / name
    (folder / "tools").mkdir(parents=True)
    (folder / "agents.md").write_text("You manage Satisfactory blueprints.")
    (folder / "tools" / "pantry.py").write_text(TOOLS)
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


@pytest.mark.django_db(transaction=True)
async def test_agy_runs_the_turn_and_calls_the_bots_tools_over_mcp(tmp_path, agy):
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan({"call": "pantry_count", "arguments": {"item": "eggs"}}, reply("4 eggs."))
    root = await owner_chat(bot)

    result = await bot.ask(root, "How many eggs?")

    assert result.text == "4 eggs."
    started, listed, counted, replied = agy.log()
    # The unmodified CLI, headless stream-json, Ergo's MCP tools only.
    assert started["argv"][:3] == [
        "--print=",
        "--input-format=stream-json",
        "--output-format=stream-json",
    ]
    assert started["argv"][-2:] == ["--model", "gemini-4-neon-high"]
    assert started["settings"]["permissions"]["allow"] == ["mcp(ergo/*)"]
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
    assert call.input_tokens == 120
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
async def test_a_tool_that_needs_approval_is_refused_not_run(tmp_path, agy):
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(
        {"call": "add_to_list", "arguments": {"item": "milk", "qty": 2}},
        reply("I couldn't add milk without your approval."),
    )
    result = await bot.ask(await owner_chat(bot), "Add milk")

    refused = next(e for e in agy.log() if e.get("call") == "add_to_list")
    assert refused["result"]["isError"] is True
    assert "needs the user's approval" in refused["result"]["content"][0]["text"]
    assert "added" not in refused["result"]["content"][0]["text"]
    assert not result.needs_approval
    outcome = result.call.metadata["delegate"]["tool_calls"][0]
    assert outcome["outcome"] == "approval_refused"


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
async def test_a_bot_started_thread_for_the_owner_runs(tmp_path, agy):
    await sync(quota)()
    bot = load_bot(tmp_path, FICSIT_YAML)
    agy.plan(reply("Throughput is fine."))
    thread = await bot_started_thread(bot)

    result = await bot.ask(thread, "What's the throughput?")

    assert result.text == "Throughput is fine."
    assert agy.log()


@pytest.mark.django_db(transaction=True)
async def test_a_bot_started_thread_with_another_human_is_refused(tmp_path, agy):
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


def sync(fn):
    from asgiref.sync import sync_to_async

    return sync_to_async(fn, thread_sensitive=True)
