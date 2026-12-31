"""Tests for normalized message history, the history toolkit, and the Codex importer."""

from __future__ import annotations

import json
from datetime import UTC
from datetime import datetime

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model

from django_ergo.conversation.history import ClaudeCodeSource
from django_ergo.conversation.history import CodexSource
from django_ergo.conversation.history import Granularity
from django_ergo.conversation.history import SessionSource
from django_ergo.conversation.history import render_messages
from django_ergo.conversation.history import sources_from_paths
from django_ergo.conversation.history_search_toolkit import MessageHistoryToolkit
from django_ergo.conversation.history_search_toolkit import parse_link
from django_ergo.conversation.importers import ImportService
from django_ergo.conversation.models import ConversationAttachment
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import MessageBlock
from django_ergo.conversation.models import SessionMessage

User = get_user_model()

CLAUDE_LINES = [
    {"type": "summary", "summary": "ignored"},
    {
        "type": "user",
        "sessionId": "abc",
        "timestamp": "2026-09-01T10:00:00Z",
        "message": {"role": "user", "content": "How many eggs are left?"},
    },
    {
        "type": "assistant",
        "sessionId": "abc",
        "timestamp": "2026-09-01T10:00:05Z",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "Check the pantry tool."},
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "pantry_lookup",
                    "input": {"item": "eggs"},
                },
            ],
        },
    },
    {
        "type": "user",
        "sessionId": "abc",
        "timestamp": "2026-09-01T10:00:06Z",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "eggs: 4"}
            ],
        },
    },
    {
        "type": "assistant",
        "sessionId": "abc",
        "timestamp": "2026-09-01T10:00:08Z",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "You have 4 eggs."}],
        },
    },
    {
        "type": "user",
        "isMeta": True,
        "sessionId": "abc",
        "message": {"role": "user", "content": "meta noise"},
    },
    {
        "type": "user",
        "sessionId": "abc",
        "timestamp": "2026-09-02T09:00:00Z",
        "message": {"role": "user", "content": "<command-name>/clear</command-name>"},
    },
]

CODEX_LINES = [
    {
        "timestamp": "2026-09-03T08:00:00Z",
        "type": "session_meta",
        "payload": {"id": "codex-123", "cwd": "/repo", "cli_version": "0.40"},
    },
    {
        "timestamp": "2026-09-03T08:00:01Z",
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": "<environment_context>cwd</environment_context>",
                }
            ],
        },
    },
    {
        "timestamp": "2026-09-03T08:00:02Z",
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Fix the failing test"}],
        },
    },
    {
        "timestamp": "2026-09-03T08:00:03Z",
        "type": "response_item",
        "payload": {
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "Run pytest first."}],
        },
    },
    {
        "timestamp": "2026-09-03T08:00:04Z",
        "type": "response_item",
        "payload": {
            "type": "function_call",
            "name": "shell",
            "arguments": json.dumps({"command": ["pytest", "-x"]}),
            "call_id": "c1",
        },
    },
    {"timestamp": "2026-09-03T08:00:05Z", "type": "event_msg", "payload": {}},
    {
        "timestamp": "2026-09-03T08:00:06Z",
        "type": "response_item",
        "payload": {
            "type": "function_call_output",
            "call_id": "c1",
            "output": json.dumps({"output": "1 failed"}),
        },
    },
    {
        "timestamp": "2026-09-03T08:00:09Z",
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Fixed test_eggs."}],
        },
    },
]


def write_jsonl(path, records):
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


@pytest.fixture
def claude_file(tmp_path):
    return write_jsonl(tmp_path / "abc.jsonl", CLAUDE_LINES)


@pytest.fixture
def codex_file(tmp_path):
    folder = tmp_path / "sessions" / "2026" / "09" / "03"
    folder.mkdir(parents=True)
    return write_jsonl(folder / "rollout-2026-09-03-codex-123.jsonl", CODEX_LINES)


# ---------------------------------------------------------------------------
# Sources and granularity
# ---------------------------------------------------------------------------


def test_claude_code_source_lines_and_granularity(claude_file):
    source = ClaudeCodeSource(claude_file)
    messages = source.messages()

    assert source.source_id == "claude:abc"
    assert [m.line for m in messages] == [1, 2, 3, 4, 6]
    assert messages[0].timestamp == datetime(2026, 9, 1, 10, 0, tzinfo=UTC)

    conversation = render_messages(messages, Granularity.CONVERSATION)
    assert conversation.splitlines() == [
        "[claude:abc L1 2026-09-01T10:00:00+00:00 USER] How many eggs are left?",
        "[claude:abc L4 2026-09-01T10:00:08+00:00 ASSISTANT] You have 4 eggs.",
    ]

    reasoning = render_messages(messages, Granularity.REASONING)
    assert "<thinking>Check the pantry tool.</thinking>" in reasoning
    assert '[tool_call pantry_lookup(item="eggs")]' in reasoning
    assert "[tool_result pantry_lookup: 1 lines] eggs: 4" in reasoning
    assert "/clear" not in reasoning

    full = render_messages(messages, Granularity.FULL)
    assert '[tool_call pantry_lookup id=t1] {"item": "eggs"}' in full
    assert "[tool_result pantry_lookup] eggs: 4" in full
    assert "[context] <command-name>/clear</command-name>" in full


def test_codex_source(codex_file):
    source = CodexSource(codex_file)
    messages = source.messages()

    assert source.source_id == "codex:2026-09-03-codex-123"
    conversation = render_messages(messages, Granularity.CONVERSATION)
    assert "Fix the failing test" in conversation
    assert "Fixed test_eggs." in conversation
    assert "environment_context" not in conversation
    reasoning = render_messages(messages, Granularity.REASONING)
    assert "<thinking>Run pytest first.</thinking>" in reasoning
    assert "[tool_call shell(" in reasoning
    assert "[tool_result shell: 1 lines]" in reasoning


def test_sources_from_paths_detects_formats(tmp_path, claude_file, codex_file):
    (tmp_path / "notes.jsonl").write_text('{"hello": 1}\n')
    sources = sources_from_paths([tmp_path])
    kinds = sorted((s.kind, s.source_id) for s in sources)
    assert kinds == [
        ("claude_code", "claude:abc"),
        ("codex", "codex:2026-09-03-codex-123"),
    ]


@pytest.mark.django_db
def test_session_source_reads_db_rows_and_attachments(tmp_path, settings):
    settings.MEDIA_ROOT = str(tmp_path)
    user = User.objects.create_user(username="hist", password="x")
    session = ConversationSession.objects.create(
        user=user, engine_type="claude", transport_type="api", status="active"
    )
    first = SessionMessage.objects.create(session=session, role="user", sequence=0)
    MessageBlock.objects.create(
        message=first, block_type="text", sequence=0, text="what is this"
    )
    ConversationAttachment.objects.create(
        session=session,
        message_sequence=0,
        kind="image",
        media_type="image/png",
        filename="fridge.png",
    )
    reply = SessionMessage.objects.create(session=session, role="assistant", sequence=1)
    MessageBlock.objects.create(
        message=reply, block_type="text", sequence=0, text="a fridge"
    )

    source = SessionSource(session)
    text = render_messages(source.messages(), Granularity.CONVERSATION)

    assert f"[session:{session.pk} L0 " in text
    assert "[image attachment: fridge.png (image/png)]\nwhat is this" in text
    assert text.endswith("ASSISTANT] a fridge")


# ---------------------------------------------------------------------------
# Toolkit
# ---------------------------------------------------------------------------


@pytest.fixture
def toolkit(claude_file, codex_file):
    return MessageHistoryToolkit(
        [ClaudeCodeSource(claude_file), CodexSource(codex_file)]
    )


def test_toolkit_lists_sources(toolkit):
    listing = toolkit.execute_tool("ergo_chat_history_sources", {})
    assert "claude:abc (claude_code)" in listing
    assert (
        "5 messages, 2026-09-01T10:00:00+00:00 to 2026-09-02T09:00:00+00:00" in listing
    )
    assert "history_* tools" in toolkit.render_overview()


def test_toolkit_requires_source_when_ambiguous(toolkit):
    with pytest.raises(ValueError, match="source_id is required"):
        toolkit.execute_tool("ergo_chat_history_tail", {})
    with pytest.raises(ValueError, match="Unknown source"):
        toolkit.execute_tool("ergo_chat_history_tail", {"source_id": "nope"})


def test_multisource_paging_cursor_keeps_selected_source(toolkit):
    page = toolkit.execute_tool(
        "ergo_chat_history_read",
        {"source_id": "claude:abc", "limit": 1, "granularity": "reasoning"},
    )
    cursor = dict(part.split("=", 1) for part in page.splitlines()[-1].split()[2:])
    next_page = toolkit.execute_tool(
        "ergo_chat_history_read", {**cursor, "limit": 1, "granularity": "reasoning"}
    )
    assert "[claude:abc L2 " in next_page
    tail = toolkit.execute_tool(
        "ergo_chat_history_tail", {"source_id": "claude:abc", "limit": 1}
    )
    cursor = dict(part.split("=", 1) for part in tail.splitlines()[-1].split()[2:])
    previous = toolkit.execute_tool("ergo_chat_history_read", {**cursor, "limit": 1})
    assert "[claude:abc L1 " in previous


def test_read_pages_forward_and_backward(claude_file):
    toolkit = MessageHistoryToolkit([ClaudeCodeSource(claude_file)])

    page = toolkit.execute_tool(
        "ergo_chat_history_read", {"limit": 2, "granularity": "reasoning"}
    )
    assert page.splitlines()[0].startswith("[L1 ")
    assert page.splitlines()[-1] == "More: ergo_chat_history_read start_line=3"

    page2 = toolkit.execute_tool(
        "ergo_chat_history_read", {"start_line": 3, "granularity": "reasoning"}
    )
    assert "[L3 " in page2
    assert "More:" not in page2

    back = toolkit.execute_tool("ergo_chat_history_read", {"end_line": 4, "limit": 1})
    assert back.splitlines() == [
        "[L1 2026-09-01T10:00:00+00:00 USER] How many eggs are left?"
    ]


def test_tail_and_around(claude_file):
    toolkit = MessageHistoryToolkit([ClaudeCodeSource(claude_file)])

    tail = toolkit.execute_tool("ergo_chat_history_tail", {"limit": 1})
    assert tail.splitlines() == [
        "[L4 2026-09-01T10:00:08+00:00 ASSISTANT] You have 4 eggs.",
        "Earlier: ergo_chat_history_read end_line=4",
    ]

    around = toolkit.execute_tool(
        "ergo_chat_history_around",
        {"line": 3, "before": 1, "after": 0, "granularity": "full"},
    )
    lines = around.splitlines()
    assert lines[0].startswith("[L2 ")
    assert lines[-1].startswith("[L3 ")


def test_by_date_across_sources(toolkit):
    result = toolkit.execute_tool(
        "ergo_chat_history_by_date",
        {"since": "2026-09-01", "until": "2026-09-03", "limit": 2},
    )
    lines = result.splitlines()
    assert lines[0].startswith("[claude:abc L1 ")
    assert lines[1].startswith("[claude:abc L4 ")
    assert lines[2] == "More: ergo_chat_history_by_date since=2026-09-03T08:00:02+00:00"

    later = toolkit.execute_tool(
        "ergo_chat_history_by_date", {"since": "2026-09-03T08:00:02Z"}
    )
    assert "Fix the failing test" in later
    assert "4 eggs" not in later


def test_search_finds_tool_content_and_filters(toolkit):
    hits = toolkit.execute_tool("ergo_chat_history_search", {"query": "EGGS 4"})
    assert "[claude:abc L4 " in hits
    assert "[claude:abc L3 " in hits  # matched inside a tool result
    assert "ergo_chat_history_around" in hits

    scoped = toolkit.execute_tool(
        "ergo_chat_history_search",
        {"query": "failing", "source_id": "codex:2026-09-03-codex-123"},
    )
    assert "Fix the failing test" in scoped
    assert (
        toolkit.execute_tool(
            "ergo_chat_history_search", {"query": "pantry", "since": "2026-09-03"}
        )
        == "(no matches)"
    )


def test_invalid_inputs(toolkit):
    with pytest.raises(ValueError, match="granularity"):
        toolkit.execute_tool(
            "ergo_chat_history_tail",
            {"source_id": "claude:abc", "granularity": "verbose"},
        )
    with pytest.raises(ValueError, match="Invalid date"):
        toolkit.execute_tool("ergo_chat_history_by_date", {"since": "yesterday"})
    with pytest.raises(ValueError, match="Unknown tool"):
        toolkit.execute_tool("history_nope", {})


def test_tool_schemas():
    from django_ergo.conversation.adapters import ClaudeToolAdapter

    schemas = MessageHistoryToolkit([]).get_tools_schema(ClaudeToolAdapter())
    names = [s["name"] for s in schemas]
    assert names == [
        "ergo_chat_history_sources",
        "ergo_chat_history_read",
        "ergo_chat_history_tail",
        "ergo_chat_history_around",
        "ergo_chat_history_open_link",
        "ergo_chat_history_by_date",
        "ergo_chat_history_search",
        "ergo_chat_history_tags",
        "ergo_chat_history_by_tag",
    ]
    around = schemas[3]["input_schema"]
    assert around["required"] == ["line"]


@pytest.mark.django_db
def test_live_session_source_refreshes():
    user = User.objects.create_user(username="live", password="x")
    session = ConversationSession.objects.create(
        user=user, engine_type="claude", transport_type="api", status="active"
    )
    toolkit = MessageHistoryToolkit([SessionSource(session)])
    assert toolkit.execute_tool("ergo_chat_history_tail", {}) == "(no messages)"

    message = SessionMessage.objects.create(session=session, role="user", sequence=0)
    MessageBlock.objects.create(
        message=message, block_type="text", sequence=0, text="new message"
    )
    assert "new message" in toolkit.execute_tool("ergo_chat_history_tail", {})


def test_parse_link():
    sid = "0b6c3a1e-5f7d-4c2b-9a8e-1d2f3a4b5c6d"
    assert parse_link(f"https://ergo.example.com/s/{sid}#m-12") == (sid, 12)
    assert parse_link(f"see https://ergo.example.com/s/{sid.upper()}") == (sid, None)
    assert parse_link(f"session:{sid}") == (sid, None)
    assert parse_link(sid) == (sid, None)
    with pytest.raises(ValueError, match="Not a chat link"):
        parse_link("https://ergo.example.com/threads")


def _say(session, sequence, role, text):
    message = SessionMessage.objects.create(
        session=session, role=role, sequence=sequence
    )
    MessageBlock.objects.create(
        message=message, block_type="text", sequence=0, text=text
    )


@pytest.mark.django_db
def test_open_link_shows_the_linked_message_and_resolves_other_chats():
    user = User.objects.create_user(username="linker", password="x")
    here = ConversationSession.objects.create(
        user=user, engine_type="claude", transport_type="api", status="active"
    )
    there = ConversationSession.objects.create(
        user=user,
        engine_type="claude",
        transport_type="api",
        status="active",
        metadata={"title": "Shopping"},
    )
    for line in range(10):
        _say(there, line, "user" if line % 2 == 0 else "assistant", f"message {line}")
    asked = []

    def loader(session_id):
        asked.append(session_id)
        return SessionSource(there) if session_id == str(there.pk) else None

    toolkit = MessageHistoryToolkit([SessionSource(here)], link_loader=loader)
    text = toolkit.execute_tool(
        "ergo_chat_history_open_link",
        {"link": f"https://ergo.example.com/s/{there.pk}#m-4", "after": 1},
    )
    assert text.startswith(f"Shopping (session:{there.pk}), linked message L4:")
    assert "[L2 " in text and "[L5 " in text
    assert "message 1" not in text and "message 6" not in text
    # Once loaded, the chat is a source: the other tools can page it.
    assert f"session:{there.pk}" in toolkit.execute_tool(
        "ergo_chat_history_sources", {}
    )
    toolkit.execute_tool("ergo_chat_history_open_link", {"link": str(there.pk)})
    assert asked == [str(there.pk)]

    latest = toolkit.execute_tool(
        "ergo_chat_history_open_link", {"link": str(there.pk)}
    )
    assert "latest messages" in latest and "message 9" in latest
    with pytest.raises(ValueError, match="no message at line 40"):
        toolkit.execute_tool(
            "ergo_chat_history_open_link", {"link": f"/s/{there.pk}#m-40"}
        )
    stranger = "0b6c3a1e-5f7d-4c2b-9a8e-1d2f3a4b5c6d"
    with pytest.raises(ValueError, match="isn't one you can read"):
        toolkit.execute_tool("ergo_chat_history_open_link", {"link": f"/s/{stranger}"})


@pytest.mark.django_db
@pytest.mark.parametrize("tool", ["read", "search"])
@pytest.mark.parametrize("form", ["session", "uuid", "link"])
def test_history_source_resolves_linked_chat(tool, form):
    user = User.objects.create_user(username="history-link", password="x")
    session = ConversationSession.objects.create(
        user=user, engine_type="claude", transport_type="api", status="active"
    )
    _say(session, 0, "user", "distinctive history message")
    session_id = str(session.pk)
    source_id = {
        "session": f"session:{session_id}",
        "uuid": session_id,
        "link": f"https://ergo.example.com/s/{session_id}#m-1",
    }[form]
    asked = []

    def loader(linked_id):
        asked.append(linked_id)
        return SessionSource(session) if linked_id == session_id else None

    toolkit = MessageHistoryToolkit([], link_loader=loader)
    arguments = {"source_id": source_id}
    if tool == "search":
        arguments["query"] = "distinctive"
    assert "distinctive history message" in toolkit.execute_tool(
        f"ergo_chat_history_{tool}", arguments
    )
    assert "distinctive history message" in toolkit.execute_tool(
        f"ergo_chat_history_{tool}", arguments
    )
    assert asked == [session_id]


@pytest.mark.parametrize("tool", ["read", "search"])
@pytest.mark.parametrize("form", ["session", "uuid", "link"])
def test_history_source_refuses_unreadable_chat(tool, form):
    session_id = "0b6c3a1e-5f7d-4c2b-9a8e-1d2f3a4b5c6d"
    source_id = {
        "session": f"session:{session_id}",
        "uuid": session_id,
        "link": f"/s/{session_id}#m-1",
    }[form]
    asked = []
    toolkit = MessageHistoryToolkit([], link_loader=lambda sid: asked.append(sid))
    arguments = {"source_id": source_id, "query": "anything"}
    with pytest.raises(ValueError, match="isn't one you can read"):
        toolkit.execute_tool(f"ergo_chat_history_{tool}", arguments)
    assert asked == [session_id]


# ---------------------------------------------------------------------------
# Importers
# ---------------------------------------------------------------------------


def _records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.django_db(transaction=True)
def test_codex_import_round_trips_through_session_source(codex_file):
    user = User.objects.create_user(username="codex-import", password="x")
    session = async_to_sync(ImportService().import_auto)(_records(codex_file), user)

    assert session.metadata["imported_from"] == "codex_cli"
    assert session.metadata["cwd"] == "/repo"
    assert session.session_id == "codex-123"
    imported = SessionSource(session).messages()
    original = CodexSource(codex_file).messages()
    assert [m.line for m in imported] == [m.line for m in original]
    assert [m.timestamp for m in imported] == [m.timestamp for m in original]
    assert render_messages(
        imported, Granularity.REASONING, include_source=False
    ) == render_messages(original, Granularity.REASONING, include_source=False)


@pytest.mark.django_db(transaction=True)
def test_claude_import_keeps_original_timestamps(claude_file):
    user = User.objects.create_user(username="claude-import", password="x")
    session = async_to_sync(ImportService().import_auto)(_records(claude_file), user)

    first = SessionSource(session).messages()[0]
    assert first.line == 1
    assert first.timestamp == datetime(2026, 9, 1, 10, 0, tzinfo=UTC)


def test_search_and_by_date_say_source_id_is_optional_for_all_sources():
    from django_ergo.conversation.history_search_toolkit import TOOLS

    params = {tool["name"]: tool["parameters"] for tool in TOOLS}
    for name in ("ergo_chat_history_search", "ergo_chat_history_by_date"):
        source = params[name]["source_id"]
        assert source["required"] is False
        assert "every conversation" in source["description"]
        assert "only one source" not in source["description"]
    assert (
        "only one source"
        in params["ergo_chat_history_read"]["source_id"]["description"]
    )


@pytest.mark.django_db
def test_session_source_sequences_bound_queries(django_assert_num_queries):
    user = User.objects.create_user(username="bounded-history")
    session = ConversationSession.objects.create(
        user=user, engine_type="claude", transport_type="api", status="active"
    )
    for sequence in range(3):
        message = SessionMessage.objects.create(
            session=session, role="user", sequence=sequence
        )
        if sequence == 1:
            selected_id = message.pk
        MessageBlock.objects.create(
            message=message, block_type="text", sequence=0, text=str(sequence)
        )
        ConversationAttachment.objects.create(
            session=session,
            message_sequence=sequence,
            kind="image",
            media_type="image/png",
            filename=f"{sequence}.png",
        )
    with django_assert_num_queries(0):
        assert SessionSource(session, sequences=[]).messages() == []
    with django_assert_num_queries(3) as queries:
        messages = SessionSource(
            session, sequences=[1], include_attribution=False
        ).messages()
    assert [m.line for m in messages] == [1]
    assert "1.png" in render_messages(messages, Granularity.CONVERSATION)
    sql = [query["sql"] for query in queries.captured_queries]
    assert " IN (1)" in sql[0]
    assert " IN (1)" in sql[1]
    assert str(selected_id).replace("-", "") in sql[2].replace("-", "")
