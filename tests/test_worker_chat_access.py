"""Scoped read-only chat history for coding workers. Flag off by default."""

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings

from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.definition import PluginSpec
from django_ergo.bots.definition import SelfHealth
from django_ergo.bots.worker_chat_access import HOUSEHOLD_BOTS
from django_ergo.bots.worker_chat_access import ChatToolsError
from django_ergo.bots.worker_chat_access import call_tool
from django_ergo.bots.worker_chat_access import exclusion_reason
from django_ergo.bots.worker_chat_access import mint_token
from django_ergo.bots.worker_chat_access import readable_sessions
from django_ergo.bots.worker_chat_access import write_workspace_mcp
from django_ergo.bots.worker_chat_mcp import handle
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import MessageBlock
from django_ergo.conversation.models import SessionMessage

User = get_user_model()
ON = {"WORKER_CHAT_TOOLS_ENABLED": True, "WORKER_CHAT_TOOLS_TTL_SECONDS": 60}


def _bot(name, *, private=False, scope="", plugins=()):
    return BotDefinition(
        name=name,
        private=private,
        self_health=SelfHealth(scope=scope),
        plugins=[PluginSpec(name=plugin) for plugin in plugins],
    )


def _session(user, bot_name, text="hello", author=None):
    session = ConversationSession.objects.create(
        user=user,
        bot_name=bot_name,
        engine_type="claude",
        transport_type="api",
        status="active",
    )
    message = SessionMessage.objects.create(
        session=session, role="user", sequence=0, author=author or {}
    )
    MessageBlock.objects.create(
        message=message, block_type="text", sequence=0, text=text
    )
    return session


def test_flag_off_refuses_mint(django_user_model):
    user = django_user_model.objects.create_user(
        username="lee", email="lee@example.com"
    )
    with pytest.raises(ChatToolsError, match="off"):
        mint_token(user, "worker-1", "ficsit")


def test_exclusion_matches_household_guard():
    assert exclusion_reason(_bot("kitchen")) == "household bot"
    assert exclusion_reason(_bot("boundcorp")) == "household bot"
    assert exclusion_reason(_bot("notes", private=True)) == "private bot"
    assert exclusion_reason(_bot("diary", scope="personal")) == "personal bot"
    assert exclusion_reason(_bot("cook", plugins=("telegram",))) == "shared channel"
    assert exclusion_reason(_bot("ficsit")) == ""
    assert frozenset({"kitchen", "boundcorp"}) == HOUSEHOLD_BOTS


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_readable_sessions_skip_other_humans_and_household():
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    other = User.objects.create_user(username="sam", email="sam@example.com")
    definitions = {"ficsit": _bot("ficsit"), "kitchen": _bot("kitchen")}
    own = _session(lee, "ficsit", "blueprint ok")
    _session(lee, "kitchen", "dinner")
    _session(other, "ficsit", "not lee")
    shared = _session(
        lee,
        "ficsit",
        "from sam",
        author={"kind": "django_user", "ref": str(other.pk)},
    )
    _session(lee, "ficsit", "from a bot", author={"kind": "bot", "ref": "devbox"})
    ids = {
        session.pk for session in readable_sessions(lee, definitions, starter="ficsit")
    }
    assert own.pk in ids
    assert shared.pk not in ids
    assert len(ids) == 2
    assert readable_sessions(lee, definitions, starter="kitchen") == []


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_call_reads_starter_chat_and_refuses_a_write_tool():
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    definitions = {"ficsit": _bot("ficsit")}
    session = _session(lee, "ficsit", "unique-blueprint-token")
    token = mint_token(lee, "w-7", "ficsit")
    listed = call_tool(token, "ergo_chat_history_sources", {}, definitions)
    assert f"session:{session.pk}" in listed
    body = call_tool(
        token,
        "ergo_chat_history_search",
        {"query": "unique-blueprint-token"},
        definitions,
    )
    assert "unique-blueprint-token" in body
    with pytest.raises(ChatToolsError, match="unknown tool"):
        call_tool(token, "ergo_worker_start", {}, definitions)


@pytest.mark.django_db
@override_settings(DJANGO_ERGO=ON)
def test_mcp_hides_household_text(tmp_path):
    lee = User.objects.create_user(username="lee", email="lee@example.com")
    _session(lee, "kitchen", "secret-stew")
    definitions = {"kitchen": _bot("kitchen"), "ficsit": _bot("ficsit")}
    token = mint_token(lee, "w-9", "ficsit")
    listed = handle({"method": "tools/list"}, token=token, definitions=definitions)
    names = {tool["name"] for tool in listed["tools"]}
    assert "ergo_chat_history_read" in names
    found = handle(
        {
            "method": "tools/call",
            "params": {
                "name": "ergo_chat_history_search",
                "arguments": {"query": "secret-stew"},
            },
        },
        token=token,
        definitions=definitions,
    )
    assert "secret-stew" not in found["content"][0]["text"]
    written = write_workspace_mcp(tmp_path, "antigravity", token)
    assert (tmp_path / ".agents" / "mcp_config.json") in written
    assert (
        "ERGO_CHAT_TOOLS_TOKEN"
        in (tmp_path / ".agents" / "mcp_config.json").read_text()
    )
    claude = write_workspace_mcp(tmp_path, "claude", token)
    assert (tmp_path / ".mcp.json") in claude
