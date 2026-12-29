"""Tests for A2: compact ergo_worker_list, compact ergo_portfolio_status, and @bot_tool max_output_bytes."""

from __future__ import annotations

import json
import uuid

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from pydantic import BaseModel
from pydantic import RootModel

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
        assert len(raw.encode("utf-8")) <= cap
        parsed = json.loads(raw)
        if name in ("list_tool", "json_str_tool"):
            assert isinstance(parsed, list)
            tail = parsed[-1]
            meta = tail.get("_truncation", tail)
        else:
            assert isinstance(parsed, dict)
            meta = parsed.get("_truncation", parsed)
        assert meta["truncated"] is True
        if cap >= 100:
            assert meta["max_output_bytes"] == cap
            assert meta["original_bytes"] > cap


@pytest.mark.parametrize("cap", [1, 2, 4, 10, 18, 32, 64, 128, 512])
def test_bot_tool_strict_byte_cap_tiny_json_values(cap):
    @bot_tool(max_output_bytes=cap)
    def dict_tool() -> dict:
        return {"id": "item-1", "report": "x" * 2000}

    @bot_tool(max_output_bytes=cap)
    def list_tool() -> list[dict]:
        return [{"id": i, "text": "y" * 200} for i in range(10)]

    @bot_tool(max_output_bytes=cap)
    def json_str_tool() -> str:
        return json.dumps("z" * 2000)

    @bot_tool(max_output_bytes=cap)
    def int_tool() -> int:
        return 10**600

    kit = FunctionToolkit.from_functions(
        [dict_tool, list_tool, json_str_tool, int_tool], ToolContext()
    )
    for name in ("dict_tool", "list_tool", "json_str_tool", "int_tool"):
        raw = kit.execute_tool(name, {})
        assert len(raw.encode("utf-8")) <= cap
        parsed = json.loads(raw)
        if name == "list_tool" and cap >= 2:
            assert isinstance(parsed, list)


def test_bot_tool_preserves_valid_json_for_primitives():
    @bot_tool
    def huge_int_tool() -> int:
        return 10**50_000

    @bot_tool
    def root_int_tool() -> RootModel[int]:
        return RootModel[int](10**50_000)

    @bot_tool(max_output_bytes=2)
    def tiny_bool_tool() -> bool:
        return True

    @bot_tool(max_output_bytes=2)
    def tiny_null_tool() -> None:
        return None

    kit = FunctionToolkit.from_functions(
        [huge_int_tool, root_int_tool, tiny_bool_tool, tiny_null_tool],
        ToolContext(),
    )
    for name in ("huge_int_tool", "root_int_tool"):
        raw = kit.execute_tool(name, {})
        assert len(raw.encode("utf-8")) <= DEFAULT_MAX_OUTPUT_BYTES
        parsed = json.loads(raw)
        assert isinstance(parsed, dict)
        assert parsed["truncated"] is True
        assert parsed["original_bytes"] > DEFAULT_MAX_OUTPUT_BYTES

    assert json.loads(kit.execute_tool("tiny_bool_tool", {})) == {}
    assert json.loads(kit.execute_tool("tiny_null_tool", {})) == {}


def test_bot_tool_preserves_valid_json_for_strings_and_prose():
    class _BigCustomObj:
        def __str__(self) -> str:
            return "c" * 50_000

    @bot_tool
    def custom_obj_tool() -> object:
        return _BigCustomObj()

    @bot_tool
    def root_str_tool() -> RootModel[str]:
        return RootModel[str]("r" * 50_000)

    @bot_tool
    def json_encoded_str_tool() -> str:
        return json.dumps("j" * 50_000)

    @bot_tool
    def plain_prose_tool() -> str:
        return "plain prose " * 5000

    kit = FunctionToolkit.from_functions(
        [custom_obj_tool, root_str_tool, json_encoded_str_tool, plain_prose_tool],
        ToolContext(),
    )
    for name in ("custom_obj_tool", "root_str_tool", "json_encoded_str_tool"):
        raw = kit.execute_tool(name, {})
        assert len(raw.encode("utf-8")) <= DEFAULT_MAX_OUTPUT_BYTES
        parsed = json.loads(raw)
        assert isinstance(parsed, str)
        assert "Output truncated:" in parsed

    prose = kit.execute_tool("plain_prose_tool", {})
    assert len(prose.encode("utf-8")) <= DEFAULT_MAX_OUTPUT_BYTES
    assert prose.startswith("plain prose ")
    with pytest.raises(json.JSONDecodeError):
        json.loads(prose)


def test_bot_tool_list_shape_single_item_and_nested_dict_shrinking():
    nested_worker = {
        "id": "worker-1",
        "title": "Build report",
        "status": "completed",
        "result": {
            "work_disposition": "completed",
            "report": "R" * 50_000,
        },
    }
    snapshot_input = json.dumps(nested_worker)

    @bot_tool(max_output_bytes=2000)
    def single_item_list_tool() -> list[dict]:
        return [nested_worker]

    @bot_tool(max_output_bytes=2000)
    def multi_item_oversized_first_tool() -> list[dict]:
        return [nested_worker, {"id": "worker-2", "status": "completed"}]

    @bot_tool(max_output_bytes=2000)
    def nested_dict_tool() -> dict:
        return nested_worker

    kit = FunctionToolkit.from_functions(
        [single_item_list_tool, multi_item_oversized_first_tool, nested_dict_tool],
        ToolContext(),
    )

    single_raw = kit.execute_tool("single_item_list_tool", {})
    assert len(single_raw.encode("utf-8")) <= 2000
    single_parsed = json.loads(single_raw)
    assert isinstance(single_parsed, list)
    assert len(single_parsed) == 1
    assert single_parsed[0]["id"] == "worker-1"
    assert single_parsed[0]["title"] == "Build report"
    assert single_parsed[0]["status"] == "completed"
    assert single_parsed[0]["result"]["work_disposition"] == "completed"
    assert single_parsed[0]["result"]["report"].endswith("…")
    assert single_parsed[0]["_truncation"]["truncated"] is True

    multi_raw = kit.execute_tool("multi_item_oversized_first_tool", {})
    assert len(multi_raw.encode("utf-8")) <= 2000
    multi_parsed = json.loads(multi_raw)
    assert isinstance(multi_parsed, list)
    assert len(multi_parsed) == 2
    assert multi_parsed[0]["id"] == "worker-1"
    assert multi_parsed[0]["result"]["report"].endswith("…")
    assert multi_parsed[1]["_truncation"]["returned_items"] == 1
    assert multi_parsed[1]["_truncation"]["total_items"] == 2

    dict_raw = kit.execute_tool("nested_dict_tool", {})
    assert len(dict_raw.encode("utf-8")) <= 2000
    dict_parsed = json.loads(dict_raw)
    assert isinstance(dict_parsed, dict)
    assert dict_parsed["id"] == "worker-1"
    assert dict_parsed["result"]["work_disposition"] == "completed"
    assert dict_parsed["result"]["report"].endswith("…")
    assert json.dumps(nested_worker) == snapshot_input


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


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("as_dict", [True, False])
def test_ergo_worker_list_paginates_oversized_worker_result_losslessly(
    tmp_path, as_dict
):
    bot, _ = make_bot(tmp_path)
    user = User.objects.create_user(username=f"wpaging-{'dict' if as_dict else 'str'}")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    kit = workers.worker_toolkit(bot, ctx)

    expected_payload: dict | str = (
        {
            "work_disposition": "completed",
            "subject": "Long report",
            "report": "".join(f"[{i:04d}] " + ("R" * 60) for i in range(1100)),
        }
        if as_dict
        else "".join(f"line-{i:04d}-" + ("S" * 60) for i in range(1100))
    )
    expected_serialized = (
        json.dumps(expected_payload, ensure_ascii=False, default=str)
        if as_dict
        else expected_payload
    )
    assert len(expected_serialized.encode("utf-8")) > 70_000

    worker = Worker.objects.create(
        session=session,
        bot_name=bot.name,
        title="Oversized worker",
        function="agent:orca",
        status="completed",
        state={"agent": "claude", "dispatch_receipt": {"launch_model": "sonnet"}},
        result=expected_payload,
    )
    worker.refresh_from_db()
    expected_serialized = (
        json.dumps(worker.result, ensure_ascii=False, default=str)
        if as_dict
        else worker.result
    )

    chunks: list[str] = []
    offset = 0
    seen_offsets: list[int] = []
    for _ in range(10):
        raw = kit.execute_tool(
            "ergo_worker_list",
            {"worker_id": str(worker.pk), "result_offset": offset},
        )
        assert len(raw.encode("utf-8")) <= DEFAULT_MAX_OUTPUT_BYTES
        rows = json.loads(raw)
        assert isinstance(rows, list)
        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == str(worker.pk)
        assert row["title"] == "Oversized worker"
        assert row["status"] == "completed"
        assert row["dispatch_receipt"] == {"launch_model": "sonnet"}
        assert row["result_truncated"] is True
        assert row["result_offset"] == offset
        assert row["result_total_chars"] == len(expected_serialized)
        seen_offsets.append(offset)
        chunks.append(row["result"])
        next_offset = row["next_result_offset"]
        if next_offset is None:
            break
        assert next_offset > offset
        offset = next_offset
    else:
        pytest.fail("Worker result pagination did not terminate")

    assert len(seen_offsets) >= 3
    reconstructed = "".join(chunks)
    assert reconstructed == expected_serialized
    if as_dict:
        assert json.loads(reconstructed) == expected_payload


@pytest.mark.django_db(transaction=True)
def test_self_capping_and_paginated_tools_preserve_continuation_footers(
    tmp_path, settings
):
    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.plugins.attachments import AttachmentsPlugin
    from django_ergo.plugins.bot_management import BotManagementPlugin
    from django_ergo.plugins.kubectl import KubectlPlugin
    from django_ergo.plugins.orca import OrcaPlugin

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, _ = make_bot(tmp_path)
    user = User.objects.create_user(username="attfooter")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)

    plugin = AttachmentsPlugin(bot, {})
    plugin.on_load()
    att_kit = FunctionToolkit(plugin._tools(), ctx)
    assert att_kit.tools["ergo_attachments_read"].max_output_bytes is None

    row = save_session_file(session, "big.txt", b"A" * 60_000)
    out = att_kit.execute_tool("ergo_attachments_read", {"attachment_id": str(row.id)})
    assert len(out.encode("utf-8")) > DEFAULT_MAX_OUTPUT_BYTES
    assert "bytes 0:49997 of 60000" in out
    assert f"start_byte=49997 expected_sha256={row.sha256[:12]}]" in out

    bm = BotManagementPlugin(bot, {"mode": "merge_main"})
    bm.on_load()
    bm_kit = FunctionToolkit(bm._tools(), ctx)
    assert bm_kit.tools["ergo_config_repo_read"].max_output_bytes is None
    big_repo = tmp_path / "repo"
    big_repo.mkdir()
    (big_repo / "big.txt").write_text(
        "\n".join(f"line-{i:04d} " + ("B" * 40) for i in range(1200))
    )
    bm._repo = big_repo
    repo_out = bm_kit.execute_tool("ergo_config_repo_read", {"path": "big.txt"})
    assert len(repo_out.encode("utf-8")) > DEFAULT_MAX_OUTPUT_BYTES
    assert "read on with start_line=" in repo_out

    from django_ergo.bots.folder_kb import FolderKB

    fkb = FolderKB(tmp_path / "kb")
    fkb_kit = fkb.toolkit(ctx)
    assert fkb_kit.tools["ergo_kb_read"].max_output_bytes is None

    k8s = KubectlPlugin(
        bot, {"clusters": {"prod": {"kubeconfig": str(tmp_path / "kubeconfig")}}}
    )
    k8s.on_load()
    k8s_kit = FunctionToolkit(k8s._tools(), ctx)
    assert k8s_kit.tools["kubectl_read"].max_output_bytes is None
    assert k8s_kit.tools["kubectl_run"].max_output_bytes is None

    orca = OrcaPlugin(bot, {})
    orca.on_load()
    orca_kit = FunctionToolkit(orca._tools(), ctx)
    assert orca_kit.tools["orca_read"].max_output_bytes is None
    assert orca_kit.tools["orca_run"].max_output_bytes is None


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
    assert "link" in compact["threads"][0]
    assert "summary_at" in compact["threads"][0]
    assert "tags" in compact["threads"][0]
    assert "link" in compact["workers"][0]["owner"]
    assert "link" in compact["pull_requests"][0]["chats"][0]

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

    # Empty summary / empty tags still preserve summary_at and tags keys.
    no_summary_sess = async_to_sync(dev.create_session)(user, title="Bare thread")
    resolved_bare = async_to_sync(dev.create_session)(user, title="Bare resolved")
    resolved_bare.status = "completed"
    resolved_bare.save(update_fields=["status"])
    bare_compact = json.loads(kit.execute_tool("ergo_portfolio_status", {}))
    bare_thread = next(
        t for t in bare_compact["threads"] if t["session_id"] == str(no_summary_sess.id)
    )
    assert bare_thread["summary"] is None
    assert bare_thread["summary_at"] is None
    assert bare_thread["tags"] == []
    assert "link" in bare_thread
    assert bare_compact["resolved"]
    assert bare_compact["resolved"][0]["tags"] == []
    assert "link" in bare_compact["resolved"][0]


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_nonfinite_values_are_strict_json(value):
    from django_ergo.conversation.toolkit import _json_dumps

    def reject(constant):
        raise AssertionError(constant)

    assert json.loads(_json_dumps({"value": value}), parse_constant=reject) == {
        "value": None
    }


@pytest.mark.parametrize("value", ["Infinity", "NaN"])
def test_nonstandard_json_constants_are_plain_text(value):
    from django_ergo.conversation.toolkit import _enforce_max_output_bytes

    assert _enforce_max_output_bytes(f" {value} ", 3) == "[tr"


@pytest.mark.parametrize("cap", [1, 2, 3, 10, 50, 200])
@pytest.mark.parametrize("items", [["x" * 500], ["x" * 500, "y" * 500]])
def test_list_caps_are_strict_json(cap, items):
    from django_ergo.conversation.toolkit import _format_tool_output

    result = _format_tool_output(items, max_output_bytes=cap)
    assert len(result.encode()) <= cap
    value = json.loads(result, parse_constant=lambda value: pytest.fail(value))
    if cap >= 2:
        assert isinstance(value, list)


def test_portfolio_truncation_updates_coverage():
    from django_ergo.conversation.toolkit import _json_dumps

    result = {
        "threads": [{"text": "x" * 5000} for _ in range(20)],
        "workers": [{"text": "y" * 5000} for _ in range(4)],
        "coverage": {
            "threads": {"status": "ok", "returned": 20, "truncated": False},
            "workers": {"status": "ok", "returned": 4, "truncated": False},
        },
    }
    result = snapshot.bound_portfolio_status(result, DEFAULT_MAX_OUTPUT_BYTES, 7)
    assert len(_json_dumps(result).encode()) <= DEFAULT_MAX_OUTPUT_BYTES
    for source in ("threads", "workers"):
        assert result["coverage"][source]["returned"] == len(result[source])
    assert result["coverage"]["threads"]["next_offset"] == 7 + len(result["threads"])


def test_portfolio_tool_oversized_page_keeps_coverage(monkeypatch):
    from django_ergo.bots import policy_review

    monkeypatch.setattr(policy_review, "is_restricted_actor", lambda ctx: False)
    monkeypatch.setattr(
        snapshot,
        "portfolio_status",
        lambda *args, **kwargs: {
            "threads": [{"id": i, "body": "x" * 5000} for i in range(30)],
            "coverage": {
                "threads": {"status": "ok", "returned": 30, "truncated": False}
            },
        },
    )
    kit = FunctionToolkit.from_functions(
        [orchestrator.ergo_portfolio_status], ToolContext()
    )
    output = kit.execute_tool(
        "ergo_portfolio_status", {"offset": 4, "include_details": True}
    )
    assert len(output.encode()) <= DEFAULT_MAX_OUTPUT_BYTES
    result = json.loads(output, parse_constant=lambda value: pytest.fail(value))
    assert result["coverage"]["threads"]["returned"] == len(result["threads"])
    assert result["coverage"]["threads"]["next_offset"] == 4 + len(result["threads"])


def test_wide_nested_dictionary_shrinks_without_losing_top_level_keys():
    import json

    from django_ergo.conversation.toolkit import _enforce_max_output_bytes

    value = {"rows": {f"key{i}": "x" for i in range(2500)}, "next_offset": 8}
    result = _enforce_max_output_bytes(json.dumps(value), 4096)
    parsed = json.loads(result, parse_constant=lambda value: pytest.fail(value))
    assert len(result.encode()) <= 4096
    assert 0 < len(parsed["rows"]) < 2500
    assert parsed["next_offset"] == 8
