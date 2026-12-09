"""``SERVICE_TURN_TOOLS``: single planned tools offered to a service turn without loading their skill."""

import pytest
from django.contrib.auth import get_user_model

from django_ergo.bots import policy_review
from django_ergo.conversation.adapters import ClaudeToolAdapter
from django_ergo.conversation.adapters import OpenAIToolAdapter
from django_ergo.conversation.models import ConversationSession
from tests.test_bots import make_bot

SERVICE_TURN = {"service_actor": {"opaque": "envelope"}}


def _offer(ctx):
    return ["pantry_count"]


def _broken(ctx):
    raise LookupError


def _names(toolkit, adapter=None):
    return {
        t.get("name") or t["function"]["name"]
        for t in toolkit.get_tools_schema(adapter or ClaudeToolAdapter())
    }


@pytest.fixture
def thread(tmp_path, db, settings, monkeypatch):
    settings.DJANGO_ERGO = {"SERVICE_TURN_TOOLS": _offer}
    monkeypatch.setattr(
        policy_review, "allowed_skills_for_actor", lambda ctx: {"pantry"}
    )
    bot, _ = make_bot(tmp_path)
    user = get_user_model().objects.create(username="cook")
    return bot, ConversationSession.objects.create(bot_name="kitchen", user=user)


@pytest.mark.parametrize("adapter", [ClaudeToolAdapter, OpenAIToolAdapter])
def test_offers_only_the_named_tool_and_loads_nothing(thread, adapter):
    bot, session = thread
    toolkit = bot.skillset(session, turn=SERVICE_TURN)
    names = _names(toolkit, adapter())
    assert "pantry_count" in names
    assert "add_to_list" not in names
    toolkit.execute_tool("pantry_count", {"item": "eggs"})
    assert not toolkit.is_loaded("pantry")
    assert "add_to_list" not in _names(toolkit, adapter())


def test_other_turns_get_nothing_extra(thread):
    bot, session = thread
    assert "pantry_count" not in _names(bot.skillset(session))


def test_a_skill_the_actor_may_not_use_is_not_offered(thread, monkeypatch):
    bot, session = thread
    monkeypatch.setattr(policy_review, "allowed_skills_for_actor", lambda ctx: set())
    assert "pantry_count" not in _names(bot.skillset(session, turn=SERVICE_TURN))


@pytest.mark.parametrize("provider", [None, _broken])
def test_no_or_failing_provider_offers_nothing(thread, settings, provider):
    bot, session = thread
    settings.DJANGO_ERGO = {"SERVICE_TURN_TOOLS": provider}
    assert "pantry_count" not in _names(bot.skillset(session, turn=SERVICE_TURN))
