"""Worker chat history uses the starting bot's own history scope."""

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.core import signing
from django.test import RequestFactory
from django.test import override_settings

from django_ergo.bots import webhooks
from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.registry import BotRegistry
from django_ergo.bots.runtime import Bot
from django_ergo.bots.worker_chat_access import PROXY_SOURCE
from django_ergo.bots.worker_chat_access import SALT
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
def test_workspace_mcp_is_written_only_for_verified_agents(tmp_path):
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    token = mint_token(lee, "w-1", "storytime")
    claude = write_workspace_mcp(tmp_path, "claude", token, URL)
    assert (tmp_path / ".mcp.json") in claude
    spec = json.loads((tmp_path / ".mcp.json").read_text())
    assert spec["mcpServers"]["ergo-chats"]["command"] == "python3"
    assert spec["mcpServers"]["ergo-chats"]["env"]["ERGO_CHAT_TOOLS_TOKEN"] == token
    assert (tmp_path / "mcp.json").exists() is False
    omp = write_workspace_mcp(tmp_path, "omp", token, URL)
    assert (tmp_path / "mcp.json") in omp
    assert "$schema" in json.loads((tmp_path / "mcp.json").read_text())
    codex = write_workspace_mcp(tmp_path, "codex", token, URL)
    agy = write_workspace_mcp(tmp_path, "antigravity", token, URL)
    assert codex == []
    assert agy == []
    assert not (tmp_path / ".codex").exists()
    assert not (tmp_path / ".agents").exists()


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_orca_attach_writes_before_start_and_skips_unwired_agents():
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    plugin = OrcaPlugin.__new__(OrcaPlugin)
    pushed = []

    def push(root, folder, name, data):
        pushed.append((root, folder, name, data))
        return f"{root}/{name}"

    plugin.push = push
    ctx = SimpleNamespace(
        session=SimpleNamespace(user=lee), bot=SimpleNamespace(name="storytime")
    )
    written = plugin.attach_worker_chat_tools(ctx, "claude", "/wt")
    assert ".mcp.json" in written
    assert any(name == ".mcp.json" and root == "/wt" for root, _, name, _ in pushed)
    pushed.clear()
    assert plugin.attach_worker_chat_tools(ctx, "codex", "/wt") == []
    assert plugin.attach_worker_chat_tools(ctx, "antigravity", "/wt") == []
    assert pushed == []
    with override_settings(DJANGO_ERGO={"WORKER_CHAT_TOOLS_ENABLED": False}):
        assert plugin.attach_worker_chat_tools(ctx, "claude", "/wt") == []
    assert pushed == []
