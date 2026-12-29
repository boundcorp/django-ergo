"""Tests for A2: compact ergo_worker_list, compact ergo_portfolio_status, and @bot_tool max_output_bytes."""

from __future__ import annotations

import json
import uuid

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from pydantic import BaseModel

from django_ergo.bots import orchestrator
from django_ergo.bots import snapshot
from django_ergo.bots import workers
from django_ergo.bots.registry import BotRegistry
from django_ergo.bots.tools import DEFAULT_MAX_OUTPUT_BYTES
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.bots.tools import ToolContext
from django_ergo.bots.tools import ToolResult
from django_ergo.bots.tools import bot_tool
from django_ergo.conversation.images import ToolImage
from django_ergo.conversation.models import ConversationAttachment
from django_ergo.conversation.models import ConversationCompaction
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import Worker
from tests.test_bots import make_bot
from tests.test_bots import write_bot
from tests.test_conversation_structured import claude_engine

User = get_user_model()


# ---------------------------------------------------------------------------
# @bot_tool(max_output_bytes=...)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_cap", [0, -1, -100, True, False, "1024", 12.5])
def test_bot_tool_rejects_invalid_max_output_bytes(bad_cap):
    with pytest.raises(ValueError, match="max_output_bytes"):

        @bot_tool(max_output_bytes=bad_cap)
        def bad_tool() -> str:
            return "ok"


def test_bot_tool_default_cap_truncates_large_string_with_pointer():
    @bot_tool
    def big_text() -> str:
        return "a" * (DEFAULT_MAX_OUTPUT_BYTES + 2000)

    kit = FunctionToolkit.from_functions([big_text], ToolContext())
    out = kit.execute_tool("big_text", {})
    encoded = out.encode("utf-8")
    assert len(encoded) <= DEFAULT_MAX_OUTPUT_BYTES
    assert str(DEFAULT_MAX_OUTPUT_BYTES + 2000) in out
    assert f"max_output_bytes={DEFAULT_MAX_OUTPUT_BYTES}" in out
    assert "narrower" in out.lower()


def test_bot_tool_none_cap_opts_out_of_truncation():
    payload = "x" * (DEFAULT_MAX_OUTPUT_BYTES + 5000)

    @bot_tool(max_output_bytes=None)
    def unlimited() -> str:
        return payload

    kit = FunctionToolkit.from_functions([unlimited], ToolContext())
    assert kit.execute_tool("unlimited", {}) == payload


@pytest.mark.parametrize(
    ("char", "cap"),
    [
        ("é", 120),  # 2-byte UTF-8
        ("中", 121),  # 3-byte UTF-8
        ("🚀", 123),  # 4-byte UTF-8
        ("🚀", 40),  # tiny cap with 4-byte UTF-8
        ("a", 15),  # ultra-tiny cap
    ],
)
def test_bot_tool_utf8_multibyte_boundary_safety(char, cap):
    @bot_tool(max_output_bytes=cap)
    def utf8_tool() -> str:
        return char * 200

    kit = FunctionToolkit.from_functions([utf8_tool], ToolContext())
    out = kit.execute_tool("utf8_tool", {})
    encoded = out.encode("utf-8")
    assert len(encoded) <= cap
    assert encoded.decode("utf-8") == out
    assert "truncated" in out.lower()


@pytest.mark.parametrize("cap", [400, 220, 60])
def test_bot_tool_structured_list_dict_and_json_string_stay_valid_json(cap):
    class ItemModel(BaseModel):
        items: list[str]
        note: str

    @bot_tool(max_output_bytes=cap)
    def list_tool() -> list[dict]:
        return [{"id": i, "text": "payload " * 10} for i in range(25)]

    @bot_tool(max_output_bytes=cap)
    def dict_tool() -> dict:
        return {
            "summary": "s" * 200,
            "rows": [{"n": i, "val": "x" * 30} for i in range(20)],
            "count": 20,
        }

    @bot_tool(max_output_bytes=cap)
    def model_tool() -> ItemModel:
        return ItemModel(items=["alpha " * 20 for _ in range(15)], note="n" * 200)

    @bot_tool(max_output_bytes=cap)
    def json_str_tool() -> str:
        return json.dumps([{"i": i, "v": "z" * 40} for i in range(20)])

    kit = FunctionToolkit.from_functions(
        [list_tool, dict_tool, model_tool, json_str_tool], ToolContext()
    )
    for name in ("list_tool", "dict_tool", "model_tool", "json_str_tool"):
        raw = kit.execute_tool(name, {})
        parsed = json.loads(raw)
        assert isinstance(parsed, dict)
        if cap >= 200:
            assert len(raw.encode("utf-8")) <= cap
        else:
            # Tiny caps keep valid JSON with bounded overhead.
            assert len(raw.encode("utf-8")) <= 128
        meta = parsed.get("_truncation", parsed)
        assert meta["truncated"] is True
        assert meta["max_output_bytes"] == cap
        assert meta["original_bytes"] > cap


@pytest.mark.asyncio
async def test_bot_tool_async_and_tool_result_enforces_cap():
    @bot_tool(max_output_bytes=160)
    async def async_tool() -> ToolResult:
        return ToolResult(
            text="line " * 100,
            images=[ToolImage(data=b"png", name="pic.png")],
        )

    kit = FunctionToolkit.from_functions([async_tool], ToolContext())
    res = await kit.aexecute_tool("async_tool", {})
    assert isinstance(res, ToolResult)
    assert len(res.text.encode("utf-8")) <= 160
    assert "max_output_bytes=160" in res.text
    assert len(res.images) == 1


# ---------------------------------------------------------------------------
# ergo_worker_list compact defaults & controls
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_ergo_worker_list_compact_defaults_limits_and_single_worker(tmp_path):
    bot, _ = make_bot(tmp_path)
    user = User.objects.create_user(username="wcompact")
    session = async_to_sync(bot.main_session)(user)
    other_session = async_to_sync(bot.create_session)(user, title="Other")
    ctx = ToolContext(bot=bot, session=session, user=user)
    kit = workers.worker_toolkit(bot, ctx)

    created = []
    for i in range(25):
        status = "running" if i == 24 else "completed"
        w = Worker.objects.create(
            session=session,
            bot_name=bot.name,
            title=f"Worker {i} " + ("T" * 180),
            function="agent:orca",
            status=status,
            progress="step " * 60,
            state={
                "agent": "claude",
                "dispatch_receipt": {"planned": {"argv": ["huge"] * 50}},
            },
            result={
                "subject": f"Subject {i} " + ("S" * 180),
                "report": f"Report {i} " + ("R" * 4000),
                "work_disposition": "completed",
                "dispatch": {"blob": "D" * 4000},
            },
        )
        created.append(w)

    other_worker = Worker.objects.create(
        session=other_session,
        bot_name=bot.name,
        title="Other chat worker",
        function="task:x",
        status="completed",
        result={"summary": "secret from other chat"},
    )

    # Default call: compact rows, default limit=20, no full result or dispatch_receipt.
    default_raw = kit.execute_tool("ergo_worker_list", {})
    default_rows = json.loads(default_raw)
    assert len(default_rows) == 20
    assert len(default_raw.encode("utf-8")) < 20_000
    first = default_rows[0]
    assert {
        "id",
        "title",
        "function",
        "status",
        "agent",
        "progress",
        "subject",
        "summary",
        "has_result",
        "created_at",
        "completed_at",
    } <= set(first)
    assert first["agent"] == "claude"
    assert first["has_result"] is True
    assert first["work_disposition"] == "completed"
    assert "result" not in first
    assert "dispatch_receipt" not in first
    assert len(first["title"]) <= 120
    assert len(first["subject"]) <= 120
    assert len(first["summary"]) <= 180

    # active_only=True filters to running/queued workers.
    active_rows = json.loads(
        kit.execute_tool("ergo_worker_list", {"active_only": True})
    )
    assert [r["id"] for r in active_rows] == [str(created[-1].pk)]

    # limit clamping: <=0 -> 1, >50 -> 50.
    clamped_low = json.loads(kit.execute_tool("ergo_worker_list", {"limit": 0}))
    assert len(clamped_low) == 1
    clamped_high = json.loads(kit.execute_tool("ergo_worker_list", {"limit": 999}))
    assert len(clamped_high) == 25

    # include_results=True returns full describe() payloads.
    full_rows = json.loads(
        kit.execute_tool("ergo_worker_list", {"limit": 2, "include_results": True})
    )
    assert len(full_rows) == 2
    assert "result" in full_rows[0]
    assert "dispatch_receipt" in full_rows[0]
    assert full_rows[0]["result"]["report"].startswith("Report 24 ")

    # worker_id targets a single worker (even older than default 20) with full details.
    oldest = created[0]
    single = json.loads(
        kit.execute_tool("ergo_worker_list", {"worker_id": str(oldest.pk)})
    )
    assert len(single) == 1
    assert single[0]["id"] == str(oldest.pk)
    assert "result" in single[0]
    assert single[0]["result"]["report"].startswith("Report 0 ")

    # Another chat's worker_id or invalid UUID returns [] without leaking.
    assert (
        json.loads(
            kit.execute_tool("ergo_worker_list", {"worker_id": str(other_worker.pk)})
        )
        == []
    )
    assert (
        json.loads(
            kit.execute_tool("ergo_worker_list", {"worker_id": str(uuid.uuid4())})
        )
        == []
    )
    assert (
        json.loads(kit.execute_tool("ergo_worker_list", {"worker_id": "not-a-uuid"}))
        == []
    )


# ---------------------------------------------------------------------------
# ergo_portfolio_status compact defaults & detail/limit controls
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_ergo_portfolio_status_compact_defaults_and_controls(tmp_path):
    parent = write_bot(
        tmp_path,
        "name: hub\norchestration: true\nplugins: [{name: attachments}]\n",
        name="hub",
    )
    write_bot(parent, "name: dev\nplugins: [{name: attachments}]\n", name="dev")
    registry = BotRegistry.discover(parent, engine_factory=claude_engine)
    hub = registry.get("hub")
    dev = registry.get("dev")
    user = User.objects.create_user(username="snapcompact")
    root = async_to_sync(hub.root_session)(user)

    for i in range(20):
        sess = async_to_sync(dev.create_session)(user, title=f"Thread {i} " + "T" * 80)
        ConversationCompaction.objects.create(
            session=sess,
            mode="context_size",
            from_sequence=0,
            upto_sequence=2,
            summary="Summary " * 40,
        )
        StructuredCall.objects.create(
            session=sess,
            kind="chat_reply",
            status="completed",
            response={"type": "message", "text": "Reply " * 80},
        )
        Worker.objects.create(
            session=sess,
            bot_name="dev",
            title=f"Worker {i} " + "W" * 100,
            function="orca:agent",
            status="running",
            progress="Progress " * 30,
        )
        ConversationAttachment.objects.create(
            session=sess,
            source="bot",
            kind="document",
            media_type="text/uri-list",
            url=f"https://github.com/boundcorp/django-ergo/pull/{i}",
            filename=f"pr#{i}",
            metadata={
                "link": "github_pr",
                "repo": "boundcorp/django-ergo",
                "number": i,
                "state": "open",
                "title": "PR " + "P" * 140,
            },
        )

    ctx = ToolContext(bot=hub, session=root, user=user)
    kit = orchestrator.orchestrator_toolkit(ctx)

    # Compact default output.
    compact_raw = kit.execute_tool("ergo_portfolio_status", {})
    compact = json.loads(compact_raw)
    assert compact["snapshot"]["include_details"] is False
    assert len(compact["threads"]) == 15
    assert len(compact["workers"]) == 10
    assert len(compact["pull_requests"]) == 10
    assert len(compact["threads"][0]["summary"]) <= snapshot.COMPACT_SUMMARY_CHARS
    assert (
        len(compact["threads"][0]["latest_reply"]["text"])
        <= snapshot.COMPACT_EVIDENCE_CHARS
    )
    assert "link" not in compact["threads"][0]
    assert "link" not in compact["workers"][0]["owner"]

    # Explicit limit applies across sources; include_details expands fields.
    detailed_raw = kit.execute_tool(
        "ergo_portfolio_status",
        {"limit": 3, "include_details": True},
    )
    detailed = json.loads(detailed_raw)
    assert detailed["snapshot"]["include_details"] is True
    assert len(detailed["threads"]) == 3
    assert len(detailed["workers"]) == 3
    assert len(detailed["pull_requests"]) == 3
    assert len(detailed["threads"][0]["summary"]) > snapshot.COMPACT_SUMMARY_CHARS
    assert (
        len(detailed["threads"][0]["latest_reply"]["text"])
        > snapshot.COMPACT_EVIDENCE_CHARS
    )
    assert "link" in detailed["threads"][0]
    assert "link" in detailed["workers"][0]["owner"]
