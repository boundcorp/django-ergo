"""Storytime restricted job routing: AGY Gemini workers + omp Grok workers.

Chat stays on official chat engines. Worker-only subscriptions never become
chat, omp never carries Gemini, and unknown Grok launch ids fail closed
without substitution.
"""

from __future__ import annotations

import shutil
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model

from django_ergo.bots import routing
from django_ergo.bots.agents import AgentSpec
from django_ergo.bots.agents import resolve_launch_route
from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.providers import Provider
from django_ergo.bots.providers import Providers
from django_ergo.bots.providers import ProvidersError
from django_ergo.bots.registry import BotRegistry
from django_ergo.bots.routing import record_usage_windows
from django_ergo.bots.runtime import Bot
from django_ergo.bots.tools import ToolContext
from tests.test_bot_plugins import orca_bot

GOOGLE_PAUSE_ENDED = 1797112954  # 2026-12-12T22:02:34Z


def _storytime_catalog(monkeypatch):
    original_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda command: "/test/bin/omp"
        if command == "omp"
        else original_which(command),
    )
    monkeypatch.setattr("django_ergo.bots.providers.agy_installed", lambda: True)
    monkeypatch.setattr(routing, "switched_off", lambda: set())
    monkeypatch.setattr(
        routing, "_eligible_coding_logins", lambda _p, c, _t, _e=None: c
    )
    return Providers.from_dict(
        {
            "default": "gemini-api/gemini-2.5-flash",
            "providers": {
                "google-ai": {
                    "type": "antigravity",
                    "transport": "cli",
                    "account": "antigravity",
                    "worker_pause_until": "2026-12-12T22:02:34Z",
                },
                "xai-oauth": {
                    "type": "omp",
                    "transport": "cli",
                    "account": "xai-oauth",
                },
                "claude": {"type": "claude", "transport": "cli"},
                "chatgpt": {"type": "openai", "transport": "cli"},
                "gemini-api": {
                    "type": "google",
                    "transport": "api",
                    "api_key_env": "TEST_GEMINI_KEY",
                    "models": ["gemini-2.5-flash"],
                },
            },
            "tiers": {"small": ["gemini-api/gemini-2.5-flash"]},
            "agents": {
                "small": [
                    {
                        "agent": "claude",
                        "provider": "claude",
                        "model": "claude-sonnet-5-5",
                    },
                    {
                        "agent": "codex",
                        "provider": "chatgpt",
                        "model": "gpt-6-luna",
                    },
                    {
                        "agent": "antigravity",
                        "provider": "google-ai",
                        "model": "antigravity/gemini-4-hydrogen-low",
                    },
                    {
                        "agent": "omp",
                        "provider": "xai-oauth",
                        "model": "xai-oauth/grok-4.7",
                    },
                ]
            },
        }
    )


def _window(now, used, elapsed_frac, period_seconds):
    remaining = period_seconds * (1 - elapsed_frac)
    return {
        "used": used,
        "observed_at": now,
        "resets_at": now + remaining,
        "period_seconds": period_seconds,
    }


def test_supported_launch_ids_are_agy_gemini_and_subscription_grok():
    assert "gemini-4-hydrogen-low" in routing.AGY_WORKER_MODELS
    assert "gemini-4-neon-xhigh" in routing.AGY_WORKER_MODELS
    assert frozenset({"grok-4.6", "grok-4.7"}) == routing.GROK_WORKER_MODELS
    assert routing.grok_launch_refusal("xai-oauth/grok-4.6") == ""
    assert routing.grok_launch_refusal("xai-oauth/grok-4.7") == ""
    assert "not a supported Grok worker model" in routing.grok_launch_refusal(
        "xai-oauth/grok-4"
    )
    assert "xai-oauth/<model>" in routing.grok_launch_refusal("grok-4.7")
    assert "xai-oauth/<model>" in routing.grok_launch_refusal("xai-oauth/")
    assert "xai-oauth/<model>" in routing.grok_launch_refusal(
        "xai-oauth/grok-4.7/extra"
    )
    assert routing.agy_launch_refusal("antigravity/gemini-4-hydrogen-low") == ""
    assert "not a supported Gemini worker model" in routing.agy_launch_refusal(
        "antigravity/gemini-4-neon-max"
    )


def test_explicit_grok_choice_is_not_swapped_for_another_catalog_id():
    assert routing.grok_model_slug("xai-oauth/grok-4.6") == "grok-4.6"
    assert routing.grok_model_slug("xai-oauth/grok-4.7") == "grok-4.7"
    assert routing.grok_launch_refusal("xai-oauth/grok-4.6") == ""
    assert routing.grok_launch_refusal("xai-oauth/grok-4.7") == ""
    # Fail closed: never rewrite 4.6 into 4.7 or vice versa.
    assert routing.grok_model_slug("xai-oauth/grok-4.6") != "grok-4.7"
    assert routing.grok_model_slug("xai-oauth/grok-4.7") != "grok-4.6"


def test_omp_never_carries_gemini_and_agy_never_carries_grok():
    google = Provider(name="google-ai", type="antigravity")
    assert routing.google_agent_refusal("omp", "xai-oauth/grok-4.7") == ""
    assert routing.google_agent_refusal(
        "omp", "antigravity/gemini-4-hydrogen-low", google
    )
    assert "agy model slug" in routing.google_agent_refusal(
        "antigravity", "xai-oauth/grok-4.7"
    )


@pytest.mark.django_db
def test_worker_yaml_never_launches_unsupported_grok_and_rejects_omp_gemini():
    base = {
        "providers": {
            "xai-oauth": {
                "type": "omp",
                "transport": "cli",
                "account": "xai-oauth",
            }
        }
    }
    for bad_model in ("xai-oauth/grok-4", "xai-oauth/grok-5"):
        # The config loads (one bad id must not take the bot's routing down),
        # but the id never launches.
        providers = Providers.from_dict(
            {
                **base,
                "agents": {
                    "small": [
                        {"agent": "omp", "provider": "xai-oauth", "model": bad_model}
                    ]
                },
            }
        )
        [receipt] = routing.candidate_receipts(
            providers.routing.agents["small"],
            providers,
            routing.current_usage(),
            providers.routing.rules,
        )
        assert "not a supported Grok worker model" in receipt["guard"]
        with pytest.raises(ValueError, match="small"):
            routing.pick_agent(providers, "small", ("omp",))
    with pytest.raises(ProvidersError, match="needs agent: antigravity"):
        Providers.from_dict(
            {
                "providers": {
                    "google-ai": {
                        "type": "antigravity",
                        "transport": "cli",
                        "account": "antigravity",
                    }
                },
                "agents": {
                    "small": [
                        {
                            "agent": "omp",
                            "provider": "google-ai",
                            "model": "antigravity/gemini-4-hydrogen-low",
                        }
                    ]
                },
            }
        )


def test_storytime_chat_cannot_use_worker_only_subscriptions(monkeypatch):
    monkeypatch.setenv("TEST_GEMINI_KEY", "not-a-secret")
    found = _storytime_catalog(monkeypatch)
    assert found.providers["xai-oauth"].worker_only
    assert found.providers["google-ai"].worker_only
    assert found.find("xai-oauth/grok-4.7") is None
    assert found.find("antigravity/gemini-4-hydrogen-low") is None
    with pytest.raises(ProvidersError):
        found.engine("xai-oauth/grok-4.7")
    bot = Bot(BotDefinition.from_dict({"name": "storytime"}))
    registry = BotRegistry()
    registry.providers = found
    registry.add(bot)
    chat = SimpleNamespace(engine_type="google", model="xai-oauth/grok-4.7")
    spec = bot.engine_spec(chat)
    assert spec.engine_type != "omp"
    assert spec.config["model"] != "grok-4.7"


@pytest.mark.django_db
def test_claude_exhausted_codex_ahead_google_reset_picks_grok(monkeypatch):
    providers = _storytime_catalog(monkeypatch)
    now = GOOGLE_PAUSE_ENDED + 3600
    monkeypatch.setattr(routing.time, "time", lambda: now)
    assert not providers.providers["google-ai"].workers_paused(now)
    week = routing.WEEK_SECONDS
    record_usage_windows(
        "claude",
        {
            "weekly": _window(now, 100, 0.079, week),
            "five_hour": _window(now, 100, 0.5, 18000),
        },
    )
    record_usage_windows(
        "chatgpt",
        {
            "weekly": _window(now, 90, 0.079, week),
            "five_hour": _window(now, 90, 0.079, 18000),
        },
    )
    record_usage_windows(
        "google-ai",
        {
            "weekly": _window(now, 4, 0.079, week),
            "five_hour": _window(now, 4, 0.2, 18000),
        },
    )
    record_usage_windows(
        "xai-oauth",
        {"weekly_credits": {**_window(now, 0, 0.079, week), "model": ""}},
    )
    choice = routing.pick_agent(
        providers, "small", ("omp", "antigravity", "claude", "codex")
    )
    assert (choice.agent, choice.model) == ("omp", "xai-oauth/grok-4.7")
    with pytest.raises(ValueError, match="exhausted"):
        routing.pick_agent(providers, "small", ("claude",))
    with pytest.raises(ValueError, match="ahead of pace"):
        routing.pick_agent(providers, "small", ("codex",))
    gemini = routing.pick_agent(providers, "small", ("antigravity",))
    assert gemini.agent == "antigravity"
    assert gemini.model == "antigravity/gemini-4-hydrogen-low"


@pytest.mark.django_db
def test_explicit_agy_and_grok_keep_requested_ids(monkeypatch):
    providers = _storytime_catalog(monkeypatch)
    now = GOOGLE_PAUSE_ENDED + 3600
    monkeypatch.setattr(routing.time, "time", lambda: now)
    record_usage_windows(
        "google-ai",
        {
            "weekly": _window(now, 4, 0.079, routing.WEEK_SECONDS),
            "five_hour": _window(now, 4, 0.2, 18000),
        },
    )
    record_usage_windows(
        "xai-oauth",
        {
            "weekly_credits": {
                **_window(now, 0, 0.079, routing.WEEK_SECONDS),
                "model": "",
            }
        },
    )
    grok = routing.pick_agent(providers, "small", ("omp",))
    assert grok.model == "xai-oauth/grok-4.7"
    agy = routing.pick_agent(providers, "small", ("antigravity",))
    assert agy.model == "antigravity/gemini-4-hydrogen-low"


def test_google_pause_is_expired_after_dec12():
    provider = Provider(
        name="google-ai",
        type="antigravity",
        worker_pause_until=GOOGLE_PAUSE_ENDED,
    )
    assert provider.workers_paused(GOOGLE_PAUSE_ENDED - 1)
    assert not provider.workers_paused(GOOGLE_PAUSE_ENDED)
    assert not provider.workers_paused(GOOGLE_PAUSE_ENDED + 1)


@pytest.mark.django_db
def test_explicit_unknown_grok_selector_refused_before_omp_starts(
    monkeypatch, tmp_path
):
    import time

    monkeypatch.setenv("TEST_GEMINI_KEY", "not-a-secret")
    bot, _, plugin = orca_bot(tmp_path)
    providers = _storytime_catalog(monkeypatch)
    monkeypatch.setattr(type(bot), "providers", property(lambda _self: providers))
    now = time.time()
    monkeypatch.setattr(routing.time, "time", lambda: now)
    record_usage_windows(
        "xai-oauth",
        {
            "weekly_credits": {
                **_window(now, 0, 0.079, routing.WEEK_SECONDS),
                "model": "",
            }
        },
    )
    user = get_user_model().objects.create(username="grok-allowlist-owner")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    called = []
    monkeypatch.setattr(plugin, "cli_json", lambda args: called.append(args))
    with pytest.raises(ValueError, match="supported Grok worker model"):
        resolve_launch_route(
            ctx,
            AgentSpec(
                brief="Fix one thing",
                workspace="path:/work",
                agent="omp",
                model="xai-oauth/grok-4",
            ),
            plugin.manager,
        )
    for bad_model, expected in (
        ("xai-oauth/", "omp Grok workers take xai-oauth/<model>"),
        ("grok-4.7", "explicit allowed provider/model"),
    ):
        with pytest.raises(ValueError, match=expected):
            resolve_launch_route(
                ctx,
                AgentSpec(
                    brief="Fix one thing",
                    workspace="path:/work",
                    agent="omp",
                    model=bad_model,
                ),
                plugin.manager,
            )
    assert called == []
