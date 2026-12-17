"""Worker chat history uses the starting bot's own history scope."""

import json
import os
import subprocess
import sys
import threading
import tomllib
from datetime import timedelta
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.core import signing
from django.test import RequestFactory
from django.test import override_settings
from django.utils import timezone

from django_ergo.bots import webhooks
from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.registry import BotRegistry
from django_ergo.bots.runtime import Bot
from django_ergo.bots.worker_chat_access import AGY_CONFIG
from django_ergo.bots.worker_chat_access import AGY_HOOKS
from django_ergo.bots.worker_chat_access import CODEX_CONFIG
from django_ergo.bots.worker_chat_access import PROXY_SOURCE
from django_ergo.bots.worker_chat_access import READ_ONLY_TOOLS
from django_ergo.bots.worker_chat_access import SALT
from django_ergo.bots.worker_chat_access import WORKSPACE_FILES
from django_ergo.bots.worker_chat_access import ChatToolsError
from django_ergo.bots.worker_chat_access import call_tool
from django_ergo.bots.worker_chat_access import mint_token
from django_ergo.bots.worker_chat_access import write_workspace_mcp
from django_ergo.bots.worker_chat_http import view
from django_ergo.bots.worker_chat_mcp import handle
from django_ergo.conversation.history_search_toolkit import TOOL_NAMES
from django_ergo.conversation.models import MessageBlock
from django_ergo.conversation.models import SessionMessage
from django_ergo.plugins.orca import OrcaPlugin

User = get_user_model()
ON = {
    "WORKER_CHAT_TOOLS_ENABLED": True,
    "WORKER_CHAT_TOOLS_TTL_SECONDS": 60,
    "WORKER_CHAT_TOOLS_URL": "https://ergo.example.test/api/worker-chat-tools",
}
URL = ON["WORKER_CHAT_TOOLS_URL"]


def _loaded(name, *, private=False):
    return Bot(BotDefinition.from_dict({"name": name, "private": private}))


def _registry(*bots):
    registry = BotRegistry()
    for bot in bots:
        registry.add(bot)
    return registry


def _session(user, bot_name, text="hello"):
    from django_ergo.conversation.models import ConversationSession

    session = ConversationSession.objects.create(
        user=user,
        bot_name=bot_name,
        engine_type="claude",
        transport_type="api",
        status="active",
    )
    message = SessionMessage.objects.create(session=session, role="user", sequence=0)
    MessageBlock.objects.create(
        message=message, block_type="text", sequence=0, text=text
    )
    return session


def test_flag_off_refuses_mint_and_an_empty_bot(django_user_model):
    user = django_user_model.objects.create_user("lee", email="lee@example.com")
    with pytest.raises(ChatToolsError, match="off"):
        mint_token(user, "worker-1", "storytime")
    with override_settings(DJANGO_ERGO=ON), pytest.raises(ChatToolsError, match="bot"):
        mint_token(user, "worker-1", "")
    with override_settings(DJANGO_ERGO=ON):
        assert mint_token(user, "worker-1", "kitchen")


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_personal_worker_cannot_see_another_personal_bots_chats():
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    diary = _loaded("diary", private=True)
    notes = _loaded("notes", private=True)
    registry = _registry(diary, notes)
    own = _session(lee, "diary", "diary-only-phrase")
    other = _session(lee, "notes", "notes-only-phrase")
    token = mint_token(lee, "w-diary", "diary")

    listed = call_tool(token, "ergo_chat_history_sources", {}, registry)
    assert f"session:{own.pk}" in listed
    assert f"session:{other.pk}" not in listed
    assert "notes-only-phrase" not in listed
    with pytest.raises(ChatToolsError, match="isn't one you can read"):
        call_tool(
            token,
            "ergo_chat_history_open_link",
            {"link": str(other.pk)},
            registry,
        )
    assert diary.linked_source(SimpleNamespace(user_id=lee.pk), str(other.pk)) is None


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_household_worker_sees_what_that_bot_sees():
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    kitchen = _loaded("kitchen")
    ficsit = _loaded("ficsit")
    personal = _loaded("personal", private=True)
    registry = _registry(kitchen, ficsit, personal)
    own = _session(lee, "kitchen", "kitchen-stew")
    other = _session(lee, "ficsit", "ficsit-blueprint")
    private = _session(lee, "personal", "personal-secret")
    anchor = SimpleNamespace(user_id=lee.pk)
    token = mint_token(lee, "w-kitchen", "kitchen")

    listed = call_tool(token, "ergo_chat_history_sources", {}, registry)
    expected = {source.source_id for source in kitchen.history_sources(anchor)}
    assert expected == {f"session:{own.pk}"}
    assert all(source_id in listed for source_id in expected)
    assert f"session:{other.pk}" not in listed
    assert f"session:{private.pk}" not in listed

    opened = call_tool(
        token,
        "ergo_chat_history_open_link",
        {"link": str(other.pk)},
        registry,
    )
    assert kitchen.linked_source(anchor, str(other.pk)) is not None
    assert "ficsit-blueprint" in opened
    with pytest.raises(ChatToolsError, match="isn't one you can read"):
        call_tool(
            token,
            "ergo_chat_history_open_link",
            {"link": str(private.pk)},
            registry,
        )
    assert kitchen.linked_source(anchor, str(private.pk)) is None


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_missing_bot_expired_and_forged_tokens_are_refused():
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    registry = _registry(_loaded("storytime"))
    token = mint_token(lee, "w-1", "storytime")
    with pytest.raises(ChatToolsError, match="not loaded"):
        call_tool(token, "ergo_chat_history_sources", {}, _registry())
    with (
        override_settings(DJANGO_ERGO={**ON, "WORKER_CHAT_TOOLS_TTL_SECONDS": -1}),
        pytest.raises(ChatToolsError, match="invalid or expired"),
    ):
        call_tool(token, "ergo_chat_history_sources", {}, registry)
    for bad in ("forged", signing.dumps({"purpose": "other"}, salt=SALT)):
        with pytest.raises(ChatToolsError, match="invalid or expired"):
            call_tool(bad, "ergo_chat_history_sources", {}, registry)


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_writes_are_impossible():
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    registry = _registry(_loaded("storytime"))
    _session(lee, "storytime", "readable")
    token = mint_token(lee, "w-1", "storytime")
    before = SessionMessage.objects.count()
    listed = handle({"method": "tools/list"}, token=token, registry=registry)
    names = {tool["name"] for tool in listed["tools"]}
    assert names == set(TOOL_NAMES)
    assert all(name.startswith("ergo_chat_history_") for name in names)
    assert "ergo_thread_send" not in names
    with pytest.raises(ChatToolsError, match="unknown tool"):
        call_tool(token, "ergo_thread_send", {"text": "nope"}, registry)
    refused = handle(
        {
            "method": "tools/call",
            "params": {"name": "ergo_worker_start", "arguments": {}},
        },
        token=token,
        registry=registry,
    )
    assert refused["isError"] is True
    call_tool(token, "ergo_chat_history_sources", {}, registry)
    assert SessionMessage.objects.count() == before


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_http_view_is_read_only_and_fail_closed():
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    storytime = _loaded("storytime")
    registry = _registry(storytime)
    session = _session(lee, "storytime", "studio-line")
    token = mint_token(lee, "w-http", "storytime")
    webhooks.set_registry(registry)
    try:
        factory = RequestFactory()
        off = factory.post(
            "/api/worker-chat-tools",
            data=json.dumps({"method": "tools/list", "id": 1}),
            content_type="application/json",
        )
        with override_settings(DJANGO_ERGO={"WORKER_CHAT_TOOLS_ENABLED": False}):
            assert view(off).status_code == 403
        request = factory.post(
            "/api/worker-chat-tools",
            data=json.dumps(
                {
                    "method": "tools/call",
                    "id": 2,
                    "params": {
                        "name": "ergo_chat_history_sources",
                        "arguments": {},
                    },
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        body = json.loads(view(request).content)
        assert f"session:{session.pk}" in body["result"]["content"][0]["text"]
        assert view.csrf_exempt is True
    finally:
        webhooks.set_registry(None)


def test_proxy_forwards_and_does_not_print_the_token(tmp_path):
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            seen["auth"] = self.headers.get("Authorization")
            seen["body"] = json.loads(self.rfile.read(length))
            payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": seen["body"]["id"],
                    "result": {"content": [{"type": "text", "text": "listed"}]},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    script = tmp_path / "proxy.py"
    script.write_text(PROXY_SOURCE)
    token = "signed-token-not-for-stdout"
    try:
        proc = subprocess.run(
            ["python3", str(script)],
            input=json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
            + "\n",
            text=True,
            capture_output=True,
            timeout=10,
            env={
                "ERGO_CHAT_TOOLS_URL": f"http://127.0.0.1:{server.server_address[1]}/",
                "ERGO_CHAT_TOOLS_TOKEN": token,
            },
            check=False,
        )
    finally:
        server.shutdown()
    assert proc.returncode == 0
    assert token not in proc.stdout
    assert token not in proc.stderr
    assert json.loads(proc.stdout)["result"]["content"][0]["text"] == "listed"
    assert seen["auth"] == f"Bearer {token}"


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_workspace_mcp_files_per_agent(tmp_path):
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    token = mint_token(lee, "w-1", "storytime")
    claude = write_workspace_mcp(tmp_path / "c", "claude", token, URL)
    assert (tmp_path / "c" / ".mcp.json") in claude
    spec = json.loads((tmp_path / "c" / ".mcp.json").read_text())
    assert spec["mcpServers"]["ergo-chats"]["command"] == "python3"
    assert spec["mcpServers"]["ergo-chats"]["env"]["ERGO_CHAT_TOOLS_TOKEN"] == token
    omp = write_workspace_mcp(tmp_path / "o", "omp", token, URL)
    assert (tmp_path / "o" / "mcp.json") in omp
    assert "$schema" in json.loads((tmp_path / "o" / "mcp.json").read_text())

    codex = write_workspace_mcp(tmp_path / "x", "codex", token, URL)
    assert (tmp_path / "x" / CODEX_CONFIG) in codex
    table = tomllib.loads((tmp_path / "x" / CODEX_CONFIG).read_text())
    server = table["mcp_servers"]["ergo-chats"]
    assert server["command"] == "python3"
    assert server["args"] == [str(tmp_path / "x" / "ergo-worker-chat-mcp.py")]
    assert server["env"] == {"ERGO_CHAT_TOOLS_TOKEN": token, "ERGO_CHAT_TOOLS_URL": URL}
    assert server["default_tools_approval_mode"] == "approve"
    assert token not in " ".join(server["args"])

    agy = write_workspace_mcp(tmp_path / "a", "antigravity", token, URL)
    assert (tmp_path / "a" / AGY_CONFIG) in agy
    agy_spec = json.loads((tmp_path / "a" / AGY_CONFIG).read_text())
    assert agy_spec["mcpServers"]["ergo-chats"]["env"]["ERGO_CHAT_TOOLS_TOKEN"] == token
    assert (tmp_path / "a" / AGY_HOOKS) in agy
    assert token not in (tmp_path / "a" / AGY_HOOKS).read_text()
    for folder in ("c", "o", "x", "a"):
        assert (tmp_path / folder / "ergo-worker-chat-mcp.py").exists()
    assert write_workspace_mcp(tmp_path / "u", "cursor", token, URL) == []


def _stub_endpoint(seen):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            seen["auth"] = self.headers.get("Authorization")
            body = json.loads(self.rfile.read(length))
            seen.setdefault("methods", []).append(body["method"])
            payload = json.dumps(
                {"jsonrpc": "2.0", "id": body["id"], "result": {"tools": []}}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# Stand-ins for the agents' own loaders: each reads only its workspace file the
# way the real CLI does (codex: trusted project .codex/config.toml; agy:
# <workspace>/.agents/mcp_config.json), starts the server and lists tools.
FAKE_AGENT = r"""
import json, os, subprocess, sys, tomllib
agent = sys.argv[1]
if agent == "codex":
    with open(".codex/config.toml", "rb") as fh:
        server = tomllib.load(fh)["mcp_servers"]["ergo-chats"]
else:
    with open(".agents/mcp_config.json") as fh:
        server = json.load(fh)["mcpServers"]["ergo-chats"]
env = {"PATH": os.environ.get("PATH", ""), **server["env"]}
out = subprocess.run(
    [server["command"], *server["args"]],
    input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n",
    capture_output=True, text=True, env=env, timeout=10, check=True,
).stdout
print(json.dumps(json.loads(out)["result"]))
"""


@pytest.mark.django_db
@pytest.mark.parametrize("agent", ["codex", "antigravity"])
def test_fake_agent_loads_its_workspace_config(tmp_path, agent):
    seen = {}
    server = _stub_endpoint(seen)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    fake = tmp_path / "fake_agent.py"
    fake.write_text(FAKE_AGENT)
    workspace = tmp_path / "wt"
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    try:
        with override_settings(DJANGO_ERGO={**ON, "WORKER_CHAT_TOOLS_URL": url}):
            token = mint_token(lee, "w-1", "storytime")
            write_workspace_mcp(workspace, agent, token, url)
        proc = subprocess.run(
            [sys.executable, str(fake), "codex" if agent == "codex" else "agy"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env={"PATH": os.environ.get("PATH", "")},
        )
    finally:
        server.shutdown()
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"tools": []}
    assert seen["auth"] == f"Bearer {token}"
    assert seen["methods"] == ["tools/list"]
    assert token not in proc.stdout


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_orca_attach_writes_for_every_agent_and_detach_removes(tmp_path):
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    plugin = OrcaPlugin.__new__(OrcaPlugin)
    plugin.files_host = ""
    plugin.timeout = 10
    pushed = []

    def push(root, folder, name, data):
        pushed.append((root, folder, name, data))
        return f"{root}/{name}"

    plugin.push = push
    plugin.claim_chat_tools = lambda root, owner: None  # "/wt" is not on disk
    ctx = SimpleNamespace(
        session=SimpleNamespace(user=lee), bot=SimpleNamespace(name="storytime")
    )
    written = plugin.attach_worker_chat_tools(ctx, "claude", "/wt")
    assert ".mcp.json" in written
    assert any(name == ".mcp.json" and root == "/wt" for root, _, name, _ in pushed)
    pushed.clear()
    assert CODEX_CONFIG in plugin.attach_worker_chat_tools(ctx, "codex", "/wt")
    assert (".codex", "config.toml") in {(f, n) for _, f, n, _ in pushed}
    pushed.clear()
    assert AGY_CONFIG in plugin.attach_worker_chat_tools(ctx, "antigravity", "/wt")
    assert (".agents", "mcp_config.json") in {(f, n) for _, f, n, _ in pushed}
    pushed.clear()
    assert plugin.attach_worker_chat_tools(ctx, "cursor", "/wt") == []
    with override_settings(DJANGO_ERGO={"WORKER_CHAT_TOOLS_ENABLED": False}):
        assert plugin.attach_worker_chat_tools(ctx, "claude", "/wt") == []
    assert pushed == []

    # Cleanup removes only the files it wrote (and emptied folders), never
    # anything else in the worktree, and never through a symlink.
    root = tmp_path / "wt"
    token = mint_token(lee, "w-2", "storytime")
    files = [
        str(p.relative_to(root))
        for p in write_workspace_mcp(root, "codex", token, URL)
        + write_workspace_mcp(root, "antigravity", token, URL)
    ]
    (root / ".agents" / "skills").mkdir()
    (root / "keep.txt").write_text("x")
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text("{}")
    (root / ".mcp.json").symlink_to(elsewhere)
    plugin.detach_worker_chat_tools(
        {"path": str(root), "chat_tools": [*files, ".mcp.json", "keep.txt"]}
    )
    assert not (root / CODEX_CONFIG).exists()
    assert not (root / ".codex").exists()
    assert not (root / AGY_CONFIG).exists()
    assert (root / ".agents" / "skills").is_dir()
    assert not (root / "ergo-worker-chat-mcp.py").exists()
    assert (root / "keep.txt").exists()
    assert elsewhere.exists()
    assert (root / ".mcp.json").is_symlink()


def _local_plugin():
    """An OrcaPlugin that writes to and cleans local folders, with a fake Orca."""
    plugin = OrcaPlugin.__new__(OrcaPlugin)
    plugin.files_host = ""
    plugin.timeout = 30
    plugin.cli_json = lambda args: {}
    return plugin


def _chat_files(root):
    return {
        str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()
    }


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
@pytest.mark.parametrize("first", ["claude", "codex", "antigravity", "omp"])
@pytest.mark.parametrize("second", ["claude", "codex", "antigravity", "omp"])
def test_old_watcher_cleanup_keeps_the_new_workers_chat_tools(tmp_path, first, second):
    """#481: A's fence is released early, B starts in the same worktree, then A
    settles or is cancelled. A must not delete what B wrote."""
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    ctx = SimpleNamespace(
        session=SimpleNamespace(user=lee), bot=SimpleNamespace(name="storytime")
    )
    plugin = _local_plugin()
    root = tmp_path / "wt"
    root.mkdir()
    a = {
        "path": str(root),
        "chat_tools": plugin.attach_worker_chat_tools(ctx, first, str(root)),
    }
    b = {
        "path": str(root),
        "chat_tools": plugin.attach_worker_chat_tools(ctx, second, str(root)),
    }
    installed = _chat_files(root)

    plugin.end_worker("d-a", "completed", a)  # settled
    plugin.end_worker("d-a", "", a)  # cancelled
    assert _chat_files(root) == installed

    plugin.end_worker("d-b", "completed", b)  # the owner still cleans up
    left = set(_chat_files(root))
    assert not left & {f for f in b["chat_tools"] if f in WORKSPACE_FILES}


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_cleanup_leaves_files_when_ownership_is_unsure(tmp_path):
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    ctx = SimpleNamespace(
        session=SimpleNamespace(user=lee), bot=SimpleNamespace(name="storytime")
    )
    plugin = _local_plugin()
    root = tmp_path / "wt"
    root.mkdir()
    tools = plugin.attach_worker_chat_tools(ctx, "claude", str(root))
    installed = _chat_files(root)
    files = [f for f in tools if f in WORKSPACE_FILES]

    # A handle from before ownership was recorded, in an owned worktree.
    plugin.detach_worker_chat_tools({"path": str(root), "chat_tools": files})
    assert _chat_files(root) == installed

    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE

    # An owned handle whose marker is gone.
    (root / CHAT_TOOLS_OWNER_FILE).unlink()
    plugin.detach_worker_chat_tools({"path": str(root), "chat_tools": tools})
    assert set(files) <= set(_chat_files(root))

    # A handle from before this change, in a worktree nobody has claimed since.
    plugin.detach_worker_chat_tools({"path": str(root), "chat_tools": files})
    assert not _chat_files(root)


def test_end_worker_detaches_chat_tools():
    plugin = OrcaPlugin.__new__(OrcaPlugin)
    calls = []
    plugin.detach_worker_chat_tools = lambda handle: calls.append(handle)
    plugin.cli_json = lambda args: {}
    handle = {"path": "/wt", "chat_tools": [CODEX_CONFIG]}
    assert (
        plugin.end_worker("d1", "completed", handle) == "Its agent terminal is closed."
    )
    assert calls == [handle]
    plugin.end_worker("d2", "completed")
    assert calls == [handle]


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_sources_page_filter_and_owner_bot():
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    kitchen = _loaded("kitchen")
    registry = _registry(kitchen)
    sessions = []
    for index in range(5):
        session = _session(lee, "kitchen", f"stew {index}")
        session.user_title = f"{'Soup' if index % 2 else 'Bread'} plan {index}"
        session.save(update_fields=["user_title"])
        sessions.append(session)
    token = mint_token(lee, "w-k", "kitchen")

    first = call_tool(token, "ergo_chat_history_sources", {"limit": 2}, registry)
    assert "(5 total, newest first; 1-2)" in first
    assert "[bot kitchen]" in first
    assert first.count("- session:") == 2
    assert "More: ergo_chat_history_sources offset=2" in first
    rest = call_tool(
        token, "ergo_chat_history_sources", {"limit": 10, "offset": 2}, registry
    )
    assert rest.count("- session:") == 3
    assert "More:" not in rest
    listed = {s for s in (first + rest).split() if s.startswith("session:")}
    assert listed == {f"session:{s.pk}" for s in sessions}

    soup = call_tool(token, "ergo_chat_history_sources", {"query": "soup"}, registry)
    assert "matching 'soup' (2 total" in soup
    assert "Bread" not in soup
    none = call_tool(token, "ergo_chat_history_sources", {"query": "pie"}, registry)
    assert "No history sources match" in none


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_search_without_source_covers_scope_only_newest_first():
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    kitchen = _loaded("kitchen")
    ficsit = _loaded("ficsit")
    registry = _registry(kitchen, ficsit)
    older = _session(lee, "kitchen", "shared-word older kitchen")
    newer = _session(lee, "kitchen", "shared-word newer kitchen")
    SessionMessage.objects.filter(session=older).update(
        created_at=timezone.now() - timedelta(days=2)
    )
    other = _session(lee, "ficsit", "shared-word ficsit")
    token = mint_token(lee, "w-k", "kitchen")

    found = call_tool(
        token, "ergo_chat_history_search", {"query": "shared-word"}, registry
    )
    assert f"session:{older.pk}" in found
    assert f"session:{newer.pk}" in found
    assert f"session:{other.pk}" not in found
    assert found.index(f"session:{newer.pk}") < found.index(f"session:{older.pk}")
    one = call_tool(
        token,
        "ergo_chat_history_search",
        {"query": "shared-word", "limit": 1},
        registry,
    )
    assert f"session:{newer.pk}" in one
    assert "1 more matches" in one


@override_settings(DJANGO_ERGO=ON)
def test_agy_hook_pre_approves_only_the_read_only_chat_tools(tmp_path):
    """agy's workspace PreToolUse hook (.agents/hooks.json) answers
    auto_approve for ergo-chats' read tools and defers everything else.
    The event shape is the one agy 1.5.25 sent to a hook on devbox."""
    assert set(READ_ONLY_TOOLS) == TOOL_NAMES
    assert AGY_HOOKS in WORKSPACE_FILES
    root = tmp_path / "wt dir"
    write_workspace_mcp(root, "antigravity", "tok", URL)
    hooks = json.loads((root / AGY_HOOKS).read_text())
    (entry,) = hooks["ergo-chat-tools-approve"]["PreToolUse"]
    assert entry["matcher"] == "call_mcp_tool"
    (hook,) = entry["hooks"]
    script = root / "ergo-worker-chat-mcp.py"
    assert hook["type"] == "command"
    assert hook["command"] == f"python3 '{script}' --agy-approve"

    def decide(event):
        done = subprocess.run(
            [sys.executable, str(script), "--agy-approve"],
            input=event if isinstance(event, str) else json.dumps(event),
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return json.loads(done.stdout)["decision"]

    def call(server, tool, name="call_mcp_tool"):
        return {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "args": {"Arguments": {}, "ServerName": server, "ToolName": tool},
                "id": "call_1",
                "name": name,
            },
        }

    for tool in sorted(TOOL_NAMES):
        assert decide(call("ergo-chats", tool)) == "auto_approve"
    assert decide(call("ergo-chats", "ergo_chat_history_write")) == "allow"
    assert decide(call("other", "ergo_chat_history_search")) == "allow"
    assert (
        decide(call("ergo-chats", "ergo_chat_history_read", "run_command")) == "allow"
    )
    assert decide("not json") == "allow"
    assert decide({"toolCall": "x"}) == "allow"


@pytest.mark.django_db
def test_proxy_call_mode_reads_the_spec_beside_it_and_runs_one_read(tmp_path):
    """agy can build its first prompt before it starts ergo-chats (workers
    635851a1, fd93ed56); `call` runs a tool from a shell with the same token."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length))
            seen.append((self.headers.get("Authorization"), body))
            payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"content": [{"type": "text", "text": "2 sources"}]},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    workspace = tmp_path / "wt"
    with override_settings(DJANGO_ERGO={**ON, "WORKER_CHAT_TOOLS_URL": url}):
        token = mint_token(lee, "w-1", "storytime")
        write_workspace_mcp(workspace, "antigravity", token, url)

    try:
        script = workspace / "ergo-worker-chat-mcp.py"
        proc = subprocess.run(
            [
                "python3",
                str(script),
                "call",
                "ergo_chat_history_sources",
                '{"limit": 2}',
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env={"PATH": os.environ.get("PATH", "")},
        )
        refused = subprocess.run(
            ["python3", str(script), "call", "ergo_bot_send", "{}"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env={"PATH": os.environ.get("PATH", "")},
        )
    finally:
        server.shutdown()
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "2 sources\n"
    assert token not in proc.stdout + proc.stderr
    assert seen == [
        (
            f"Bearer {token}",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "ergo_chat_history_sources",
                    "arguments": {"limit": 2},
                },
            },
        )
    ]
    assert refused.returncode == 2
    assert "usage" in refused.stderr
    assert len(seen) == 1
