"""Tests for A3: declarative @bot_tool(aliases=...) and built-in tool symmetry."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model

from django_ergo.bots import orchestrator
from django_ergo.bots import todos
from django_ergo.bots import wakes
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.bots.tools import ToolContext
from django_ergo.bots.tools import bot_tool
from django_ergo.conversation.adapters import ClaudeToolAdapter
from django_ergo.conversation.adapters import OpenAIToolAdapter
from django_ergo.conversation.models import Wake
from django_ergo.conversation.tool_dispatch import ToolError
from django_ergo.conversation.tool_dispatch import dispatch_tool
from tests.test_bots import make_bot
from tests.test_bots import write_bot
from tests.test_conversation_structured import claude_engine

User = get_user_model()


# ---------------------------------------------------------------------------
# Framework: @bot_tool(aliases=...) decoration, schemas, and normalization
# ---------------------------------------------------------------------------


def test_bot_tool_aliases_decoration_validation():
    # Unknown canonical target in inferred signature
    with pytest.raises(ValueError, match="unknown canonical parameter"):

        @bot_tool(aliases={"x": "missing"})
        def t1(name: str) -> str:
            return name

    # Unknown canonical target in explicit schema
    with pytest.raises(ValueError, match="unknown canonical parameter"):

        @bot_tool(
            parameters={"name": {"type": "string"}},
            aliases={"x": "other"},
        )
        def t2(name: str, other: str = "") -> str:
            return name

    # Target in schema but missing from non-**kwargs signature
    with pytest.raises(ValueError, match="unknown canonical parameter"):

        @bot_tool(
            parameters={"name": {"type": "string"}, "ghost": {"type": "string"}},
            aliases={"x": "ghost"},
        )
        def t3(name: str) -> str:
            return name

    # Alias collides with canonical parameter
    with pytest.raises(ValueError, match="collides with canonical parameter"):

        @bot_tool(aliases={"other": "name"})
        def t4(name: str, other: str = "") -> str:
            return name

    # Alias maps to itself
    with pytest.raises(ValueError, match="cannot map to itself"):

        @bot_tool(aliases={"name": "name"})
        def t5(name: str) -> str:
            return name

    # Non-mapping or empty alias/target
    with pytest.raises(ValueError, match="mapping"):

        @bot_tool(aliases=["name"])  # type: ignore[arg-type]
        def t6(name: str) -> str:
            return name

    with pytest.raises(ValueError, match="non-empty string"):

        @bot_tool(aliases={"": "name"})
        def t7(name: str) -> str:
            return name


def test_bot_tool_aliases_keep_exported_json_schemas_clean():
    @bot_tool(aliases={"alias_name": "name", "alias_count": "count"})
    def sample(name: str, count: int = 1) -> str:
        return f"{name}:{count}"

    kit = FunctionToolkit.from_functions([sample], ToolContext())
    claude_schema = kit.get_tools_schema(ClaudeToolAdapter())[0]
    openai_schema = kit.get_tools_schema(OpenAIToolAdapter())[0]

    assert sorted(claude_schema["input_schema"]["properties"]) == ["count", "name"]
    assert sorted(openai_schema["function"]["parameters"]["properties"]) == [
        "count",
        "name",
    ]
    assert "alias_name" not in json.dumps(claude_schema)
    assert "alias_count" not in json.dumps(openai_schema)


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"name": "alpha", "count": 2}, "alpha:2"),
        ({"n": "alpha", "q": 2}, "alpha:2"),
        ({"label": "alpha", "count": 3}, "alpha:3"),
        ({"name": "alpha", "n": "alpha", "count": 1, "q": 1}, "alpha:1"),
        ({"n": "alpha", "label": "alpha"}, "alpha:1"),
    ],
)
def test_bot_tool_aliases_runtime_normalization_success(args, expected):
    @bot_tool(aliases={"n": "name", "label": "name", "q": "count"})
    def sample(name: str, count: int = 1) -> str:
        return f"{name}:{count}"

    kit = FunctionToolkit.from_functions([sample], ToolContext())
    assert kit.execute_tool("sample", args) == expected


@pytest.mark.parametrize(
    ("args", "expected_names"),
    [
        ({"name": "alpha", "n": "beta"}, ("name", "n")),
        ({"n": "alpha", "label": "beta"}, ("n", "label")),
        ({"count": 1, "q": True}, ("count", "q")),
    ],
)
def test_bot_tool_aliases_conflict_raises_actionable_tool_error(args, expected_names):
    @bot_tool(aliases={"n": "name", "label": "name", "q": "count"})
    def sample(name: str, count: int = 1) -> str:
        return f"{name}:{count}"

    kit = FunctionToolkit.from_functions([sample], ToolContext())
    with pytest.raises(ToolError) as exc_info:
        kit.execute_tool("sample", args)
    for param in expected_names:
        assert param in str(exc_info.value)

    body_raw, is_error = dispatch_tool("sample", args, [kit])
    assert is_error is True
    body = json.loads(body_raw)
    assert body["category"] == "invalid_arguments"
    for param in expected_names:
        assert param in body["error"]


@pytest.mark.asyncio
async def test_bot_tool_aliases_normalize_for_approval_preview_and_auto_approve():
    seen_auto: list[dict] = []

    def preview(ctx, path: str, old_text: str) -> str:
        return f"{path}:{old_text}"

    def auto(ctx, _tool_name: str, args: dict, _tool_id: str) -> bool:
        seen_auto.append(dict(args))
        return args.get("old_text") == "before"

    @bot_tool(
        takes_context=True,
        requires_approval=True,
        approval_preview=preview,
        auto_approve=auto,
        aliases={"old_string": "old_text"},
    )
    def edit_it(ctx, path: str, old_text: str) -> str:
        return f"{path}:{old_text}"

    kit = FunctionToolkit.from_functions([edit_it], ToolContext())
    pv = kit.approval_preview("edit_it", {"path": "a.txt", "old_string": "before"})
    assert pv is not None
    assert pv.text == "a.txt:before"
    approved = await kit.auto_approve(
        "edit_it", {"path": "a.txt", "old_string": "before"}, "call_1"
    )
    assert approved is True
    assert seen_auto == [{"path": "a.txt", "old_text": "before"}]


# ---------------------------------------------------------------------------
# Built-in tools (7 highest-error tools)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "later_args",
    [
        {"note": "check", "delay_minutes": 10},
        {"reason": "check", "minutes": 10},
        {"note": "check", "reason": "check", "delay_minutes": 10, "minutes": 10},
    ],
)
def test_ergo_wake_later_aliases(tmp_path, later_args):
    bot, _ = make_bot(tmp_path)
    user = User.objects.create_user(username=f"wake-{uuid.uuid4().hex[:6]}")
    session = async_to_sync(bot.main_session)(user)
    skill = next(d for d in bot.skill_defs if d.name == "wake")
    kit = skill.toolkits(ToolContext(bot=bot, session=session, user=user))[0]

    out = json.loads(kit.execute_tool("ergo_wake_later", later_args))
    assert out["in_minutes"] == 10
    assert Wake.objects.filter(id=out["wake_id"], note="check").exists()


@pytest.mark.django_db(transaction=True)
def test_ergo_wake_later_conflicting_aliases_fail(tmp_path):
    bot, _ = make_bot(tmp_path)
    user = User.objects.create_user(username="wakeconflict")
    session = async_to_sync(bot.main_session)(user)
    skill = next(d for d in bot.skill_defs if d.name == "wake")
    kit = skill.toolkits(ToolContext(bot=bot, session=session, user=user))[0]

    with pytest.raises(
        ToolError, match="delay_minutes.*minutes|minutes.*delay_minutes"
    ):
        kit.execute_tool(
            "ergo_wake_later",
            {"note": "x", "delay_minutes": 5, "minutes": 10},
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("id_key", [None, "wake_id", "id"])
def test_ergo_wake_cancel_with_and_without_id(tmp_path, id_key):
    bot, _ = make_bot(tmp_path)
    user = User.objects.create_user(username=f"wakecancel-{id_key or 'none'}")
    session = async_to_sync(bot.main_session)(user)
    skill = next(d for d in bot.skill_defs if d.name == "wake")
    kit = skill.toolkits(ToolContext(bot=bot, session=session, user=user))[0]

    wake = wakes.schedule(session, "wait", delay_minutes=5)
    args = {} if id_key is None else {id_key: str(wake.id)}
    res = json.loads(kit.execute_tool("ergo_wake_cancel", args))
    assert res["cancelled"] == 1
    wake.refresh_from_db()
    assert wake.status == "cancelled"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "bad_args",
    [
        {"wake_id": str(uuid.uuid4())},
        {"id": str(uuid.uuid4())},
        {"wake_id": "not-a-uuid"},
    ],
)
def test_ergo_wake_cancel_mismatch_never_cancels_different_wake(tmp_path, bad_args):
    bot, _ = make_bot(tmp_path)
    user = User.objects.create_user(username=f"wakemismatch-{uuid.uuid4().hex[:6]}")
    session = async_to_sync(bot.main_session)(user)
    skill = next(d for d in bot.skill_defs if d.name == "wake")
    kit = skill.toolkits(ToolContext(bot=bot, session=session, user=user))[0]

    wake = wakes.schedule(session, "keep me", delay_minutes=5)
    with pytest.raises(ValueError, match="does not match|nothing was cancelled"):
        kit.execute_tool("ergo_wake_cancel", bad_args)
    wake.refresh_from_db()
    assert wake.status == "pending"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("write_args", "update_args", "expected_render"),
    [
        (
            {"items": [{"text": "First step", "status": "done"}]},
            {"index": 1, "text": "Updated step", "status": "done"},
            "1 of 1 done:\n1. [x] Updated step",
        ),
        (
            {"todos": [{"content": "Step A", "status": "in_progress"}]},
            {"item": 1, "status": "done"},
            "1 of 1 done:\n1. [x] Step A",
        ),
    ],
)
def test_ergo_todo_write_and_update_aliases_and_done_status(
    tmp_path, write_args, update_args, expected_render
):
    bot, _ = make_bot(tmp_path)
    user = User.objects.create_user(username=f"todoalias-{uuid.uuid4().hex[:6]}")
    session = bot.sessions().create(user=user, bot_name=bot.name)
    skill = next(d for d in bot.skill_defs if d.name == "todos")
    kit = skill.toolkits(ToolContext(bot=bot, session=session, user=user))[0]

    kit.execute_tool("ergo_todo_write", write_args)
    out = kit.execute_tool("ergo_todo_update", update_args)
    assert out == expected_render
    saved = todos.get_todos(session)
    assert saved[0]["status"] == "completed"


@pytest.mark.django_db(transaction=True)
def test_ergo_todo_only_registers_applicable_aliases_and_rejects_item_conflicts(
    tmp_path,
):
    bot, _ = make_bot(tmp_path)
    user = User.objects.create_user(username="todoconflict")
    session = bot.sessions().create(user=user, bot_name=bot.name)
    skill = next(d for d in bot.skill_defs if d.name == "todos")
    kit = skill.toolkits(ToolContext(bot=bot, session=session, user=user))[0]

    assert kit.tools["ergo_todo_write"].aliases == {"items": "todos"}
    assert kit.tools["ergo_todo_update"].aliases == {"index": "item", "text": "content"}

    with pytest.raises(ToolError, match="unknown argument"):
        kit.execute_tool("ergo_todo_write", {"todos": [], "index": 1})
    with pytest.raises(ToolError, match="unknown argument"):
        kit.execute_tool("ergo_todo_update", {"item": 1, "items": []})
    with pytest.raises(ValueError, match="conflicting values for 'content' and 'text'"):
        kit.execute_tool(
            "ergo_todo_write",
            {"todos": [{"content": "A", "text": "B", "status": "done"}]},
        )


@pytest.mark.parametrize(
    ("args", "expected_call"),
    [
        ({"id": "att-1", "prompt": "What is this?"}, ("att-1", "What is this?")),
        (
            {"attachment_id": "att-1", "question": "What is this?"},
            ("att-1", "What is this?"),
        ),
        (
            {
                "attachment_id": "att-1",
                "id": "att-1",
                "question": "Q",
                "prompt": "Q",
            },
            ("att-1", "Q"),
        ),
    ],
)
def test_ergo_attachments_look_aliases(args, expected_call):
    from django_ergo.plugins.attachments import AttachmentsPlugin

    seen: list[tuple[str, str]] = []
    plugin = AttachmentsPlugin(None, {})
    plugin.on_load()
    plugin.look = lambda ctx, attachment_id, question, *_rest: (  # type: ignore[method-assign]
        seen.append((attachment_id, question)) or "looked"
    )
    kit = FunctionToolkit(plugin._tools(), ToolContext())
    assert kit.execute_tool("ergo_attachments_look", args) == "looked"
    assert seen == [expected_call]


def test_ergo_attachments_look_conflict_fails():
    from django_ergo.plugins.attachments import AttachmentsPlugin

    plugin = AttachmentsPlugin(None, {})
    plugin.on_load()
    kit = FunctionToolkit(plugin._tools(), ToolContext())
    with pytest.raises(ToolError, match="attachment_id.*id|id.*attachment_id"):
        kit.execute_tool(
            "ergo_attachments_look",
            {"attachment_id": "a", "id": "b"},
        )


@pytest.mark.parametrize(
    "args",
    [
        {"path": "f.yaml", "old_string": "old", "new_string": "new"},
        {"path": "f.yaml", "old_text": "old", "new_text": "new"},
        {
            "path": "f.yaml",
            "old_text": "old",
            "old_string": "old",
            "new_text": "new",
            "new_string": "new",
        },
    ],
)
def test_ergo_config_repo_edit_aliases(tmp_path, args):
    from django_ergo.plugins.bot_management import BotManagementPlugin

    seen: list[tuple[str, str, str]] = []
    plugin = BotManagementPlugin(None, {"mode": "merge_main"})
    plugin.on_load()
    plugin._repo = tmp_path
    plugin.edit = lambda path, old_text, new_text, _replace_all=False: (  # type: ignore[method-assign]
        seen.append((path, old_text, new_text)) or "edited"
    )
    kit = FunctionToolkit(plugin._tools(), ToolContext())
    assert kit.execute_tool("ergo_config_repo_edit", args) == "edited"
    assert seen == [("f.yaml", "old", "new")]


def test_ergo_config_repo_edit_conflict_fails(tmp_path):
    from django_ergo.plugins.bot_management import BotManagementPlugin

    plugin = BotManagementPlugin(None, {"mode": "merge_main"})
    plugin.on_load()
    plugin._repo = tmp_path
    kit = FunctionToolkit(plugin._tools(), ToolContext())
    with pytest.raises(ToolError, match="old_text.*old_string|old_string.*old_text"):
        kit.execute_tool(
            "ergo_config_repo_edit",
            {"path": "f.yaml", "old_text": "a", "old_string": "b", "new_text": "c"},
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "args",
    [
        {"message": "hello", "thread_id": "main"},
        {"message": "hello", "thread": "main"},
        {"message": "hello", "thread": "main", "thread_id": "main"},
    ],
)
def test_ergo_thread_send_aliases(tmp_path, monkeypatch, args):
    bot_dir = write_bot(tmp_path, "name: hub\norchestration: true\n", name="hub")
    from django_ergo.bots.registry import BotRegistry

    registry = BotRegistry.discover(bot_dir, engine_factory=claude_engine)
    hub = registry.get("hub")
    user = User.objects.create_user(username=f"tsend-{uuid.uuid4().hex[:6]}")
    session = async_to_sync(hub.root_session)(user)
    ctx = ToolContext(bot=hub, session=session, user=user)
    kit = orchestrator.orchestrator_toolkit(ctx)

    seen: list[str] = []
    monkeypatch.setattr(
        orchestrator,
        "_send",
        lambda _ctx, _target, _message, thread, *_args, **_kw: (
            seen.append(thread) or {"ok": True, "thread": thread}
        ),
    )
    out = json.loads(kit.execute_tool("ergo_thread_send", args))
    assert out == {"ok": True, "thread": "main"}
    assert seen == ["main"]


@pytest.mark.django_db(transaction=True)
def test_ergo_thread_send_conflict_fails(tmp_path):
    bot_dir = write_bot(tmp_path, "name: hub\norchestration: true\n", name="hub")
    from django_ergo.bots.registry import BotRegistry

    registry = BotRegistry.discover(bot_dir, engine_factory=claude_engine)
    hub = registry.get("hub")
    user = User.objects.create_user(username="tsendconflict")
    session = async_to_sync(hub.root_session)(user)
    ctx = ToolContext(bot=hub, session=session, user=user)
    kit = orchestrator.orchestrator_toolkit(ctx)

    with pytest.raises(ToolError, match="thread.*thread_id|thread_id.*thread"):
        kit.execute_tool(
            "ergo_thread_send",
            {"message": "hi", "thread": "main", "thread_id": "other"},
        )


@pytest.mark.parametrize(
    "args",
    [
        {"prompt": "Do the work", "worktree": "path:/repo"},
        {"spec": "Do the work", "worktree": "path:/repo"},
        {"spec": "Do the work", "prompt": "Do the work", "worktree": "path:/repo"},
    ],
)
def test_orca_start_worker_aliases(args):
    from django_ergo.plugins.orca import OrcaPlugin

    seen: list[tuple[str, str]] = []
    plugin = OrcaPlugin(None, {})
    plugin.on_load()
    plugin.start_worker = lambda ctx, spec, worktree, *_rest: (  # type: ignore[method-assign]
        seen.append((spec, worktree)) or {"worker_id": "w1", "spec": spec}
    )
    kit = FunctionToolkit(plugin._tools(), ToolContext(user=SimpleNamespace(pk=1)))
    out = json.loads(kit.execute_tool("orca_start_worker", args))
    assert out == {"worker_id": "w1", "spec": "Do the work"}
    assert seen == [("Do the work", "path:/repo")]


def test_orca_start_worker_conflict_fails():
    from django_ergo.plugins.orca import OrcaPlugin

    plugin = OrcaPlugin(None, {})
    plugin.on_load()
    kit = FunctionToolkit(plugin._tools(), ToolContext())
    with pytest.raises(ToolError, match="spec.*prompt|prompt.*spec"):
        kit.execute_tool(
            "orca_start_worker",
            {"spec": "A", "prompt": "B", "worktree": "path:/repo"},
        )
