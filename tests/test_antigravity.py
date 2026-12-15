"""Google Antigravity (the official agy CLI) as a worker-only coding subscription.

See docs/antigravity.md. Everything here is synthetic: no agy binary, login,
model call or network is used. The usage envelope's shape is the one Orca
verified against agy 1.2.11 (``agy -p /usage --output-format json``).
"""

from __future__ import annotations

import json
import re
import time
from datetime import UTC
from datetime import datetime

import pytest
import yaml

from django_ergo.bots import routing
from django_ergo.bots import usage_sync
from django_ergo.bots.model_catalog import ALLOWED_FOR_CODING
from django_ergo.bots.providers import Providers
from django_ergo.bots.providers import ProvidersError
from django_ergo.bots.routing import CODING_AGENTS
from django_ergo.bots.routing import CODING_PROVIDERS
from django_ergo.bots.routing import coding_login_store
from django_ergo.bots.routing import pick_agent
from django_ergo.bots.routing import record_usage_windows
from django_ergo.bots.usage_sync import parse_agy_report
from django_ergo.bots.usage_sync import sync_usage
from django_ergo.conversation.models import ProviderUsage
from django_ergo.conversation.models import UsageSync
from django_ergo.plugins import agent_usage_scan
from django_ergo.plugins.agy_child_path import agy_child_argv
from django_ergo.plugins.agy_child_path import agy_child_command
from django_ergo.plugins.orca import antigravity_model
from tests.coding_subscriptions import admitted_launch

from .test_bot_routing import PROVIDERS

NOW = datetime(2026, 12, 2, 18, 0, tzinfo=UTC).timestamp()
FIVE_HOUR_RESET = "2026-12-02T21:30:00Z"
WEEK_RESET = "2026-12-07T00:00:00Z"
NEON = {
    "agent": "antigravity",
    "model": "antigravity/gemini-4-neon-high",
    "provider": "google-ai",
}


def bucket(id_, window, remaining, reset, **extra):
    return {
        "id": id_,
        "name": {"5h": "Five Hour Limit", "weekly": "Weekly Limit"}.get(window, window),
        "window": window,
        "remaining_fraction": remaining,
        "reset_time": reset,
        **extra,
    }


def usage_data(gemini_5h=0.75, gemini_week=0.4, third_party=0.9):
    return {
        "description": "Models & Quota",
        "groups": [
            {
                "name": "Gemini",
                "buckets": [
                    bucket("gemini-5h", "5h", gemini_5h, FIVE_HOUR_RESET),
                    bucket("gemini-weekly", "weekly", gemini_week, WEEK_RESET),
                ],
            },
            {
                "name": "Claude and GPT",
                "buckets": [
                    bucket("3p-5h", "5h", third_party, FIVE_HOUR_RESET),
                    bucket("3p-weekly", "weekly", 1.0, WEEK_RESET, disabled=True),
                ],
            },
        ],
    }


def envelope(data=None, **extra):
    """``agy -p /usage --output-format json``: a quota reply, no conversation."""
    return json.dumps(
        {
            "status": "SUCCESS",
            "command": {"name": "usage", "data": data or usage_data()},
            "num_turns": 0,
            "conversation_id": "",
            **extra,
        }
    )


def provider_data(**agy):
    data = yaml.safe_load(PROVIDERS)
    data["providers"]["google-ai"] = {"type": "antigravity", "transport": "cli", **agy}
    data["agents"]["low"] = [
        {"agent": "codex", "model": "gpt-6-luna", "provider": "chatgpt"},
        NEON,
    ]
    return data


@pytest.fixture
def agy_installed(monkeypatch):
    monkeypatch.setattr("django_ergo.bots.providers.agy_installed", lambda: True)


@pytest.fixture
def agy_settings(settings):
    settings.DJANGO_ERGO = {
        **getattr(settings, "DJANGO_ERGO", {}),
        "AGY_USAGE_COMMAND": "agy usage --json",
        "AGY_USAGE_MIN_SECONDS": 600,
    }
    return settings


# -- providers.yaml -----------------------------------------------------------


def test_antigravity_is_a_worker_only_subscription_never_a_chat_model():
    found = Providers.from_dict(provider_data())
    agy = found.providers["google-ai"]
    assert (agy.worker_only, agy.account, agy.transport) == (
        True,
        "antigravity",
        "cli",
    )
    assert not agy.metered
    assert all(m.provider != "google-ai" for m in found.models())
    assert found.find("antigravity/gemini-4-neon-high") is None
    assert not found.knows("google-ai/gemini-4-neon-high")
    with pytest.raises(ProvidersError):
        found.engine("google-ai/gemini-4-neon-high")


@pytest.mark.parametrize(
    "spec",
    [
        {"account": "xai-oauth"},
        {"models": ["gemini-4-neon"]},  # no chat models on the subscription
        {"api_key_env": "GEMINI_API_KEY"},  # the API is a separate, metered provider
        {"config": {"command": "agy"}},
        {"transport": "api"},
    ],
)
def test_antigravity_provider_refuses_chat_or_credential_settings(spec):
    with pytest.raises(ProvidersError):
        Providers.from_dict(provider_data(**spec))


@pytest.mark.parametrize(
    "change",
    [
        {"agent": "omp"},
        {"agent": "codex"},
        {"model": "gemini-4-neon-high"},
        {"model": "xai-oauth/gemini-4-neon-high"},
        {"model": "antigravity/gemini/neon"},
        {"model": "antigravity/"},
    ],
)
def test_antigravity_agents_need_the_agy_agent_and_an_account_model(change):
    data = provider_data()
    data["agents"]["low"][1] = {**NEON, **change}
    with pytest.raises(ProvidersError):
        Providers.from_dict(data)


def test_antigravity_cannot_be_the_default_or_a_chat_tier():
    data = provider_data()
    data["default"] = "antigravity/gemini-4-neon-high"
    with pytest.raises(ProvidersError):
        Providers.from_dict(data)
    data = provider_data()
    data["tiers"] = {"small": ["google-ai/gemini-4-neon-high"]}
    with pytest.raises(ProvidersError):
        Providers.from_dict(data)


def test_availability_is_only_the_installed_binary(monkeypatch, tmp_path):
    from django_ergo.bots import providers as module

    agy = Providers.from_dict(provider_data()).providers["google-ai"]
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setenv("HOME", str(tmp_path))
    assert not module.agy_installed()
    assert not agy.available
    local = tmp_path / ".local" / "bin"
    local.mkdir(parents=True)
    (local / "agy").write_text("#!/bin/sh\n")
    assert agy.available  # the installer's default ~/.local/bin/agy
    assert (
        not Providers.from_dict(provider_data(enabled=False))
        .providers["google-ai"]
        .available
    )


def test_allowlists_name_the_agy_agent_and_its_subscription():
    assert "antigravity" in CODING_AGENTS
    assert "antigravity" in CODING_PROVIDERS
    assert "antigravity" not in ALLOWED_FOR_CODING  # no omp catalog to cover
    assert coding_login_store("antigravity", "antigravity") == "agy-cli"
    assert coding_login_store("omp", "xai-oauth") == "omp/xai-oauth"


def test_google_subscription_never_pairs_with_omp_or_another_agent():
    from django_ergo.bots.routing import google_agent_refusal

    refused = "agy CLI"
    for agent, model in (
        ("omp", "antigravity/gemini-4-neon-high"),
        ("omp", "google/gemini-3-flash"),
        ("omp", "gemini-4-neon-high"),
        ("omp", "google-antigravity/gemini-4-neon"),
        ("claude", "gemini-4-neon-high"),
        ("codex", "google/gemini-3-flash"),
        ("", "antigravity/gemini-4-neon-high"),
    ):
        assert refused in google_agent_refusal(agent, model), (agent, model)
    assert google_agent_refusal("omp", "xai-oauth/grok-4.7") == ""
    assert google_agent_refusal("claude", "claude-opus-5-5") == ""
    assert google_agent_refusal("antigravity", "antigravity/gemini-4-neon-high") == ""
    assert google_agent_refusal("antigravity", "gemini-4-neon-high") == ""
    assert google_agent_refusal("antigravity", "") == ""
    assert "agy model slug" in google_agent_refusal("antigravity", "xai-oauth/grok-4.7")
    found = Providers.from_dict(provider_data())
    assert refused in google_agent_refusal(
        "omp", "xai-oauth/grok-4.7", found.providers["google-ai"]
    )
    assert (
        google_agent_refusal(
            "antigravity", "gemini-4-neon-high", found.providers["google-ai"]
        )
        == ""
    )
    assert "antigravity provider" in google_agent_refusal(
        "antigravity", "gemini-4-neon-high", found.providers["claude"]
    )


def test_explicit_antigravity_model_is_not_matched_as_omp():
    from django_ergo.bots.pool_config import Pool
    from django_ergo.bots.pools import _match_explicit

    data = provider_data()
    data["providers"]["xai-oauth"] = {
        "type": "omp",
        "transport": "cli",
        "account": "xai-oauth",
    }
    found = Providers.from_dict(data)
    pool = Pool(name="subs", routes=("google-ai/*", "xai-oauth/*"))
    matched = _match_explicit(found, pool, "", "", "antigravity/gemini-4-neon-high")
    assert [(c.agent, c.model, c.provider) for c in matched] == [
        ("antigravity", "antigravity/gemini-4-neon-high", "google-ai")
    ]
    assert (
        _match_explicit(found, pool, "", "omp", "antigravity/gemini-4-neon-high") == []
    )
    grok = _match_explicit(found, pool, "", "omp", "xai-oauth/grok-4.7")
    assert [(c.agent, c.model) for c in grok] == [("omp", "xai-oauth/grok-4.7")]


def test_yaml_and_pools_refuse_a_non_agy_agent_with_a_google_model():
    data = provider_data()
    data["agents"]["low"] = [
        {"agent": "claude", "model": "gemini-4-neon-high", "provider": "claude"}
    ]
    with pytest.raises(ProvidersError, match="never through claude"):
        Providers.from_dict(data)
    data = provider_data()
    data["pools"] = [
        {
            "name": "subs",
            "routes": ["google-ai/*"],
            "agents": {
                "low": [
                    {
                        "agent": "omp",
                        "model": "antigravity/gemini-4-neon-high",
                        "provider": "google-ai",
                    }
                ]
            },
        }
    ]
    with pytest.raises(ProvidersError, match="never through omp"):
        Providers.from_dict(data)


# -- routing -------------------------------------------------------------------


def fresh_logins(monkeypatch, errors=None):
    errors = errors or {}
    monkeypatch.setattr(routing, "coding_login_error", lambda s: errors.get(s, ""))


def paced(used, hours_left=100, period="7d"):
    return {
        "used": used,
        "resets_at": time.time() + hours_left * 3600,
        "period": period,
        "observed_at": time.time(),
    }


@pytest.mark.django_db
def test_agy_is_ineligible_until_its_usage_report_proves_the_login(
    monkeypatch, agy_installed
):
    found = Providers.from_dict(provider_data())
    fresh_logins(monkeypatch)
    record_usage_windows("chatgpt", {"weekly": paced(70)})
    record_usage_windows(
        "google-ai",
        {"weekly": paced(5), "five_hour": paced(1, hours_left=4, period="5h")},
    )
    # No agy usage report yet: Neon has more headroom but is not admitted.
    assert pick_agent(found, "low").provider == "chatgpt"
    UsageSync.objects.create(
        pk=1, accounts={"antigravity": {"error": "", "fetched_at": time.time()}}
    )
    choice = pick_agent(found, "low")
    assert (choice.agent, choice.model, choice.provider) == (
        "antigravity",
        "antigravity/gemini-4-neon-high",
        "google-ai",
    )
    UsageSync.objects.filter(pk=1).update(
        accounts={
            "antigravity": {
                "error": "agy isn't signed in: authentication required",
                "fetched_at": time.time(),
            }
        }
    )
    assert pick_agent(found, "low").provider == "chatgpt"


@pytest.mark.django_db
def test_a_broken_agy_login_check_blocks_it(monkeypatch, agy_installed):
    found = Providers.from_dict(provider_data())
    fresh_logins(monkeypatch, {"agy-cli": "Antigravity CLI login is missing"})
    UsageSync.objects.create(
        pk=1, accounts={"antigravity": {"error": "", "fetched_at": time.time()}}
    )
    record_usage_windows("chatgpt", {"weekly": paced(90)})
    assert pick_agent(found, "low").provider == "chatgpt"
    record_usage_windows("chatgpt", {"weekly": paced(100)})
    with pytest.raises(ValueError, match="agy-cli"):
        pick_agent(found, "low")


@pytest.mark.django_db
def test_pick_agent_refuses_an_injected_omp_antigravity_pairing(
    monkeypatch, agy_installed
):
    found = Providers.from_dict(provider_data())
    found.routing.agents[routing.tier_of("low")] = [
        routing.AgentChoice("omp", "antigravity/gemini-4-neon-high", "google-ai")
    ]
    fresh_logins(monkeypatch)
    UsageSync.objects.create(
        pk=1, accounts={"antigravity": {"error": "", "fetched_at": time.time()}}
    )
    with pytest.raises(ValueError, match="No subscription provider"):
        pick_agent(found, "low")


@pytest.mark.django_db
def test_disabled_or_uninstalled_agy_is_never_picked(monkeypatch):
    fresh_logins(monkeypatch)
    monkeypatch.setattr("django_ergo.bots.providers.agy_installed", lambda: False)
    UsageSync.objects.create(
        pk=1, accounts={"antigravity": {"error": "", "fetched_at": time.time()}}
    )
    record_usage_windows("chatgpt", {"weekly": paced(97)})
    found = Providers.from_dict(provider_data())
    assert pick_agent(found, "low").provider == "chatgpt"
    monkeypatch.setattr("django_ergo.bots.providers.agy_installed", lambda: True)
    found = Providers.from_dict(provider_data(enabled=False))
    assert pick_agent(found, "low").provider == "chatgpt"
    # Managers that can't run agy keep their own candidates.
    found = Providers.from_dict(provider_data())
    assert pick_agent(found, "low", ("codex",)).provider == "chatgpt"


# -- routing.prefer ---------------------------------------------------------------


def preferring(**rules):
    """Claude, Codex and agy in ``low``; Claude has the best pace score."""
    data = provider_data()
    data["agents"]["low"] = [
        {"agent": "claude", "model": "claude-sonnet-5-5", "provider": "claude"},
        {"agent": "codex", "model": "gpt-6-luna", "provider": "chatgpt"},
        NEON,
    ]
    data["routing"] = {
        **data.get("routing", {}),
        "limits": [
            {"provider": "google-ai", "window": "five_hour", "max_used": 85},
            {"provider": "google-ai", "window": "weekly", "max_used": 95},
        ],
        **rules,
    }
    return Providers.from_dict(data)


def agy_ready(monkeypatch, **windows):
    fresh_logins(monkeypatch)
    UsageSync.objects.update_or_create(
        pk=1,
        defaults={
            "accounts": {"antigravity": {"error": "", "fetched_at": time.time()}}
        },
    )
    # Claude: spare weekly quota close to reset, the pick without a preference.
    record_usage_windows("claude", {"weekly": paced(10, hours_left=6)})
    record_usage_windows("chatgpt", {"weekly": paced(40)})
    record_usage_windows(
        "google-ai",
        windows
        or {"weekly": paced(30), "five_hour": paced(10, hours_left=4, period="5h")},
    )


@pytest.mark.django_db
def test_prefer_picks_eligible_agy_over_a_better_pace(monkeypatch, agy_installed):
    agy_ready(monkeypatch)
    assert pick_agent(preferring(), "low").provider == "claude"  # today
    found = preferring(prefer=["google-ai"])
    receipt = {}
    choice = pick_agent(found, "low", receipt=receipt)
    assert (choice.agent, choice.provider) == ("antigravity", "google-ai")
    reason = routing.pick_reason(
        "google-ai", routing.current_usage(), found.routing.rules, choice.model
    )
    assert "preferred (routing.prefer)" in reason


@pytest.mark.parametrize(
    "windows",
    [
        # exhausted
        {"weekly": paced(100)},
        # five-hour window at its configured limit (85%)
        {"weekly": paced(60), "five_hour": paced(86, hours_left=0.5, period="5h")},
        # weekly window at its configured limit (95%)
        {"weekly": paced(96, hours_left=2)},
        # five-hour window more than ten points ahead of pace
        {"weekly": paced(30), "five_hour": paced(60, hours_left=4, period="5h")},
        # a stale reading
        {"weekly": {**paced(30), "observed_at": time.time() - 20 * 60}},
    ],
    ids=["exhausted", "five-hour-limit", "weekly-limit", "short-pace", "stale"],
)
@pytest.mark.django_db
def test_ineligible_agy_falls_back_to_the_normal_choice(
    monkeypatch, agy_installed, windows
):
    agy_ready(monkeypatch, **windows)
    found = preferring(prefer=["google-ai"])
    assert pick_agent(found, "low").provider == "claude"
    # With Claude near its own limit, the normal choice is Codex.
    record_usage_windows("claude", {"weekly": paced(99)})
    assert pick_agent(found, "low").provider == "chatgpt"


@pytest.mark.django_db
def test_a_failed_or_stale_agy_login_ignores_the_preference(monkeypatch, agy_installed):
    agy_ready(monkeypatch)
    found = preferring(prefer=["google-ai"])
    fresh_logins(monkeypatch, {"agy-cli": "Antigravity CLI login is missing"})
    assert pick_agent(found, "low").provider == "claude"
    fresh_logins(monkeypatch)
    UsageSync.objects.filter(pk=1).update(
        accounts={"antigravity": {"error": "", "fetched_at": time.time() - 4 * 3600}}
    )
    assert pick_agent(found, "low").provider == "claude"


@pytest.mark.django_db
def test_explicit_agent_or_model_wins_over_the_preference(monkeypatch, agy_installed):
    from django.contrib.auth.models import User

    from django_ergo.bots import pools
    from django_ergo.bots.definition import BotDefinition
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.bots.runtime import Bot
    from django_ergo.conversation.models import ConversationSession

    agy_ready(monkeypatch)
    found = preferring(prefer=["google-ai"])
    # A manager that can't run agy keeps its own candidates.
    assert pick_agent(found, "low", ("claude", "codex")).provider == "claude"
    registry = BotRegistry()
    registry.providers = found
    bot = Bot(BotDefinition.from_dict({"name": "devbox", "engine": {}}))
    registry.add(bot)
    session = ConversationSession.objects.create(
        user=User.objects.create(username="lee"),
        bot_name="devbox",
        engine_type="claude",
        transport_type="cli",
    )
    # A tier alone follows the preference ...
    assert pools.select_agent(bot, session, tier="low").choice.agent == "antigravity"
    # ... an explicit agent narrows the tier to it ...
    decision = pools.select_agent(bot, session, tier="low", agent="codex")
    assert decision.choice.agent == "codex"
    # ... and an explicit model keeps its exact model over the preference,
    # admitted through the same subscription hard gates.
    pinned = pools.select_agent(bot, session, model="claude-sonnet-5-5", agent="claude")
    assert (pinned.choice.agent, pinned.choice.model) == ("claude", "claude-sonnet-5-5")


@pytest.mark.django_db
def test_compiled_routing_text_keeps_the_yaml_preference(monkeypatch, agy_installed):
    from django_ergo.conversation.models import RoutingPolicy
    from django_ergo.conversation.models import RoutingText

    agy_ready(monkeypatch)
    found = preferring(prefer=["google-ai"])
    RoutingText.objects.create(text="Keep Claude under 90% weekly.")
    RoutingPolicy.objects.create(
        source_sha=routing.text_sha("Keep Claude under 90% weekly."),
        source="Keep Claude under 90% weekly.",
        rules={"limits": [], "soft_preferences": {}, "prefer": ["claude"]},
    )
    assert routing.active_rules(found.routing).prefer == ["google-ai"]
    assert pick_agent(found, "low").provider == "google-ai"
    assert routing.active_rules(preferring().routing).prefer == []


# -- usage ---------------------------------------------------------------------


def test_envelope_maps_gemini_quota_to_the_router_windows():
    account = parse_agy_report(envelope(), NOW)
    assert account.error == ""
    assert set(account.windows) == {"five_hour", "weekly", "five_hour_3p"}
    assert account.windows["five_hour"]["used"] == 25
    assert account.windows["weekly"]["used"] == 60
    assert account.windows["weekly"]["period"] == "7d"
    assert (
        account.windows["weekly"]["resets_at"]
        == datetime(2026, 12, 7, tzinfo=UTC).timestamp()
    )
    assert account.windows["five_hour_3p"]["used"] == 10
    assert account.windows["weekly"]["observed_at"] == NOW
    # A disabled bucket is unmetered: left out, never shown as 0% used.
    assert "weekly_3p" not in account.windows


def test_bare_usage_json_and_log_noise_are_accepted():
    text = "Checking for updates...\n" + json.dumps(usage_data(gemini_week=0.9))
    assert parse_agy_report(text, NOW).windows["weekly"]["used"] == 10
    wrapped = json.dumps({"data": usage_data(gemini_week=0.5)})
    assert parse_agy_report(wrapped, NOW).windows["weekly"]["used"] == 50


@pytest.mark.parametrize(
    ("text", "error"),
    [
        (json.dumps({"status": "ERROR", "error": "authentication required"}), "auth"),
        ("", "no usage report"),
        ("not json", "no usage report"),
        (envelope(usage_data() | {"groups": []}), "no limits"),
        (
            json.dumps({"status": "SUCCESS", "command": {"name": "model", "data": {}}}),
            "no usage report",
        ),
    ],
)
def test_unusable_reports_are_errors_never_zero(text, error):
    account = parse_agy_report(text, NOW)
    assert error in account.error
    assert account.windows == {}


@pytest.mark.parametrize("extra", [{"num_turns": 1}, {"conversation_id": "c0ffee"}])
def test_a_billed_model_turn_halts_polling(extra):
    assert parse_agy_report(envelope(**extra), NOW).error.startswith("halted:")


@pytest.mark.django_db
def test_sync_stores_agy_windows_and_throttles_calls(agy_settings, agy_installed):
    found = Providers.from_dict(provider_data())
    calls = []

    def fetch_agy():
        calls.append(1)
        return envelope()

    state = sync_usage(
        found, fetch=lambda: {"reports": []}, now=NOW, fetch_agy=fetch_agy
    )
    assert calls == [1]
    entry = state.accounts["antigravity"]
    assert (entry["error"], entry["fetched_at"], entry["targets"]) == (
        "",
        NOW,
        ["google-ai"],
    )
    assert (
        ProviderUsage.objects.get(provider="google-ai").windows["weekly"]["used"] == 60
    )
    # A sync five minutes later (the beat runs every five) doesn't run agy again,
    # and the omp side doesn't wipe the agy account.
    state = sync_usage(
        found, fetch=lambda: {"reports": []}, now=NOW + 300, fetch_agy=fetch_agy
    )
    assert calls == [1]
    assert state.accounts["antigravity"]["fetched_at"] == NOW
    # The second five-minute tick runs agy even when it lands a hair early:
    # `now` is each sync's start, and beat's ticks jitter by milliseconds.
    sync_usage(
        found, fetch=lambda: {"reports": []}, now=NOW + 599.99, fetch_agy=fetch_agy
    )
    assert calls == [1, 1]


@pytest.mark.django_db
def test_agy_usage_stays_fresh_for_routing_prefer_across_beat_ticks(
    agy_settings, agy_installed
):
    """On 2026-12-06 agy refreshed only every 900 s (a strict 600 s throttle
    against 300 s ticks), equal to USAGE_STALE_SECONDS; a beat restart then
    left google-ai stale at 04:55:23 and routing.prefer chose Claude."""
    from django_ergo.bots import routing

    found = Providers.from_dict(provider_data())
    # Beat's ticks, the ones agy should run on landing 5 ms early.
    ticks = [NOW + 300 * i - 0.005 * (i > 0 and i % 2 == 0) for i in range(7)]
    observed = []
    for tick in ticks:
        sync_usage(found, fetch=lambda: {"reports": []}, now=tick, fetch_agy=envelope)
        window = ProviderUsage.objects.get(provider="google-ai").windows["weekly"]
        observed.append(window["observed_at"])
    # agy runs on every second tick: a reading is never older than 600 s at a
    # tick, which leaves a full tick (and a beat restart) of margin before 900 s.
    assert [round(t - o) for t, o in zip(ticks, observed, strict=True)] == [
        0,
        300,
        0,
        300,
        0,
        300,
        0,
    ]
    assert max(t - o for t, o in zip(ticks, observed, strict=True)) + 300 < (
        routing.USAGE_STALE_SECONDS
    )


@pytest.mark.django_db
def test_an_omp_failure_does_not_stop_agy(agy_settings, agy_installed):
    def broken():
        msg = "omp isn't installed"
        raise usage_sync.UsageSyncError(msg)

    found = Providers.from_dict(provider_data())
    state = sync_usage(found, fetch=broken, now=NOW, fetch_agy=envelope)
    assert state.error == "omp isn't installed"
    assert state.accounts["antigravity"]["error"] == ""


@pytest.mark.django_db
def test_a_model_turn_halts_agy_until_the_command_changes(agy_settings, agy_installed):
    found = Providers.from_dict(provider_data())
    calls = []

    def billed():
        calls.append(1)
        return envelope(num_turns=1, conversation_id="c1")

    state = sync_usage(found, fetch=lambda: {"reports": []}, now=NOW, fetch_agy=billed)
    assert state.accounts["antigravity"]["halted"] is True
    assert not ProviderUsage.objects.filter(provider="google-ai").exists()
    sync_usage(found, fetch=lambda: {"reports": []}, now=NOW + 7200, fetch_agy=billed)
    assert calls == [1]
    agy_settings.DJANGO_ERGO = {
        **agy_settings.DJANGO_ERGO,
        "AGY_USAGE_COMMAND": "agy usage --json --fixed",
    }
    state = sync_usage(
        found, fetch=lambda: {"reports": []}, now=NOW + 7300, fetch_agy=envelope
    )
    assert "halted" not in state.accounts["antigravity"]
    assert state.accounts["antigravity"]["error"] == ""


@pytest.mark.django_db
def test_signed_out_agy_says_so_and_keeps_old_windows(agy_settings, agy_installed):
    found = Providers.from_dict(provider_data())
    sync_usage(found, fetch=lambda: {"reports": []}, now=NOW, fetch_agy=envelope)
    signed_out = json.dumps({"status": "ERROR", "error": "authentication required"})
    state = sync_usage(
        found,
        fetch=lambda: {"reports": []},
        now=NOW + 900,
        fetch_agy=lambda: signed_out,
    )
    entry = state.accounts["antigravity"]
    assert entry["error"].startswith("agy isn't signed in")
    assert entry["fetched_at"] == NOW  # the last good report ages, it isn't replaced
    assert (
        ProviderUsage.objects.get(provider="google-ai").windows["weekly"]["used"] == 60
    )


@pytest.mark.django_db
def test_agy_never_runs_without_a_command_or_a_provider(settings, agy_installed):
    settings.DJANGO_ERGO = {
        **getattr(settings, "DJANGO_ERGO", {}),
        "AGY_USAGE_COMMAND": "",
    }
    ran = []

    def fetch_agy_report(command, timeout):
        ran.append(command)
        return envelope()

    import django_ergo.bots.usage_sync as module

    original = module.fetch_agy_report
    module.fetch_agy_report = fetch_agy_report
    try:
        state = sync_usage(
            Providers.from_dict(provider_data()), fetch=lambda: {"reports": []}, now=NOW
        )
        assert "antigravity" not in state.accounts
        settings.DJANGO_ERGO = {
            **settings.DJANGO_ERGO,
            "AGY_USAGE_COMMAND": "agy usage --json",
        }
        no_agy = yaml.safe_load(PROVIDERS)
        state = sync_usage(
            Providers.from_dict(no_agy), fetch=lambda: {"reports": []}, now=NOW + 1000
        )
        assert "antigravity" not in state.accounts
        assert ran == []
    finally:
        module.fetch_agy_report = original


def test_fetch_runs_the_operators_command_with_updates_off(monkeypatch):
    import subprocess

    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(argv=argv, env=kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, stdout=envelope(), stderr="")

    monkeypatch.setattr(usage_sync.subprocess, "run", fake_run)
    out = usage_sync.fetch_agy_report("agy usage --json", 5)
    assert seen["argv"] == ["agy", "usage", "--json"]
    assert seen["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert parse_agy_report(out, NOW).windows

    def missing(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(usage_sync.subprocess, "run", missing)
    with pytest.raises(usage_sync.UsageSyncError, match="isn't installed"):
        usage_sync.fetch_agy_report("agy usage --json", 5)


@pytest.mark.django_db
def test_capacity_page_shows_the_antigravity_card(agy_settings, agy_installed):
    found = Providers.from_dict(provider_data())
    sync_usage(found, fetch=lambda: {"reports": []}, now=NOW, fetch_agy=envelope)
    page = usage_sync.capacity_report(found, NOW)
    card = next(a for a in page["accounts"] if a["id"] == "antigravity")
    assert card["name"] == "Google · Antigravity"
    assert card["providers"] == ["google-ai"]
    assert {w["key"] for w in card["windows"]} == {
        "five_hour",
        "weekly",
        "five_hour_3p",
    }


# -- Orca launch ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "slug"),
    [
        ("antigravity/gemini-4-neon-high", "gemini-4-neon-high"),
        ("gemini-4-hydrogen-medium", "gemini-4-hydrogen-medium"),
        ("antigravity/gemini-3.8-flash-high", "gemini-3.8-flash-high"),
    ],
)
def test_model_slugs_pass_through_to_agy(given, slug):
    assert antigravity_model(given) == slug


@pytest.mark.parametrize(
    "bad",
    [
        "antigravity/--dangerously-skip-permissions",
        "antigravity/gemini 4",
        "anthropic/claude-opus-5-5",
        "antigravity/Gemini-4",
        "",
    ],
)
def test_anything_but_a_plain_slug_is_refused(bad):
    with pytest.raises(ValueError, match="agy model slug"):
        antigravity_model(bad)


@pytest.mark.django_db
def test_worker_start_takes_no_model_flags_for_antigravity(tmp_path):
    from tests.test_bot_plugins import orca_bot

    _, _, plugin = orca_bot(tmp_path)
    # Ergo hands Orca its own agy terminal (--terminal), which worker-start
    # can't combine with --model/--effort: agy's flags go on agy's command.
    args = plugin.launch_model_args(
        "id:wt", "antigravity", "antigravity/gemini-4-hydrogen-high", "high"
    )
    assert args == []
    assert plugin.launch_model_args("id:wt", "antigravity", "", "high") == []
    with pytest.raises(ValueError, match="agy model slug"):
        plugin.launch_model_args(
            "id:wt", "antigravity", "antigravity/--dangerously-skip-permissions", ""
        )
    with pytest.raises(ValueError, match="not a supported Gemini worker model"):
        plugin.launch_model_args(
            "id:wt", "antigravity", "antigravity/gemini-3.8-flash-high", ""
        )
    assert plugin.launch_model_args("id:wt", "codex", "gpt-6-luna", "high") == [
        "--model",
        "gpt-6-luna",
        "--effort",
        "high",
    ]


@pytest.mark.parametrize(
    ("model", "effort", "flags"),
    [
        (
            "antigravity/gemini-4-neon-xhigh",
            "xhigh",
            ["--model", "gemini-4-neon-xhigh", "--effort", "xhigh"],
        ),
        ("gemini-4-carbon-low", "", ["--model", "gemini-4-carbon-low"]),
        (
            "antigravity/gemini-4-hydrogen-medium",
            "max",
            [
                "--model",
                "gemini-4-hydrogen-medium",
                "--effort",
                "max",
            ],
        ),
        ("", "low", ["--effort", "low"]),
        ("", "", []),
    ],
)
def test_agy_launch_flags_are_exactly_the_requested_model_and_effort(
    model, effort, flags
):
    from django_ergo.bots.routing import agy_launch_flags

    assert agy_launch_flags(model, effort) == flags


@pytest.mark.parametrize(
    ("model", "effort", "error"),
    [
        ("antigravity/gemini-4-neon-max", "", "not a supported Gemini worker model"),
        ("antigravity/gemini-4-carbon-xhigh", "", "not a supported Gemini worker"),
        ("antigravity/claude-opus-5-5-high", "", "not a supported Gemini worker"),
        ("antigravity/gemini-pro-orchestrator", "", "not a supported Gemini"),
        ("antigravity/Gemini 4", "", "agy model slug"),
        ("antigravity/gemini-4-neon-high", "ultra", "agy effort 'ultra'"),
        ("", "--dangerously-skip-permissions", "agy effort"),
    ],
)
def test_unsupported_agy_model_or_effort_fails_without_a_fallback(model, effort, error):
    from django_ergo.bots.routing import agy_launch_flags
    from django_ergo.bots.routing import agy_launch_receipt
    from django_ergo.bots.routing import agy_launch_refusal

    assert error in agy_launch_refusal(model, effort)
    with pytest.raises(ValueError, match=re.escape(error)):
        agy_launch_flags(model, effort)
    with pytest.raises(ValueError, match=re.escape(error)):
        agy_launch_receipt(model, effort)


def test_agy_worker_models_are_the_gemini_ids_agy_lists():
    from django_ergo.bots.routing import AGY_WORKER_MODELS

    # `agy models` on agy 1.5.27, 2026-12-10 (Gemini 4 rows only).
    assert {
        "gemini-4-neon-low",
        "gemini-4-neon-medium",
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-carbon-low",
        "gemini-4-carbon-medium",
        "gemini-4-carbon-high",
        "gemini-4-hydrogen-low",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-xhigh",
    } == AGY_WORKER_MODELS


def test_agy_receipt_keeps_launched_and_actual_apart():
    from django_ergo.bots.routing import agy_launch_receipt

    receipt = agy_launch_receipt("antigravity/gemini-4-neon-xhigh", "xhigh")
    assert receipt["launch_model"] == "gemini-4-neon-xhigh"
    assert receipt["launched"] == {
        "argv": agy_child_argv(["--model", "gemini-4-neon-xhigh", "--effort", "xhigh"]),
        "model": "gemini-4-neon-xhigh",
        "effort": "xhigh",
    }
    # The requested flag is never evidence of what agy actually ran.
    assert receipt["actual_model"] == "unobserved"
    assert "gemini" not in receipt["actual_model_provenance"]

    default = agy_launch_receipt("", "")
    assert default["launch_model"] == "agy default"
    assert default["launched"] == {
        "argv": agy_child_argv([]),
        "model": "agy default",
        "effort": "agy default",
    }
    assert default["actual_model"] == "unobserved"


@pytest.mark.django_db
def test_orca_refuses_to_pin_a_google_model_onto_omp(tmp_path):
    from tests.test_bot_plugins import orca_bot

    _, _, plugin = orca_bot(tmp_path)
    for agent, model in (
        ("omp", "antigravity/gemini-4-neon-high"),
        ("omp", "google/gemini-3-flash"),
        ("omp", "gemini-4-neon-high"),
        ("claude", "gemini-4-neon-high"),
        ("codex", "google-vertex/gemini-4-neon"),
    ):
        with pytest.raises(ValueError, match="agy CLI"):
            plugin.launch_model_args("id:wt", agent, model, "high")
    assert (
        plugin.launch_model_args(
            "id:wt", "antigravity", "antigravity/gemini-4-neon-high", "high"
        )
        == []
    )


@pytest.mark.django_db
def test_antigravity_launch_records_its_agy_flags_and_skips_the_omp_guard(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from tests.test_bot_plugins import orca_bot

    _, _, plugin = orca_bot(
        tmp_path,
        config="environment: devbox, executable: orca-test, "
        "agents: [codex, antigravity]",
    )
    dispatched = []
    monkeypatch.setattr(plugin, "launch_context", lambda ctx, spec: ("brief", {}, ""))
    monkeypatch.setattr(plugin, "attach_worker_chat_tools", lambda *a: [])
    trusted = []
    monkeypatch.setattr(
        plugin,
        "seed_agy_trust",
        lambda worktree, path: trusted.append((worktree, path)),
    )

    def dispatch(ctx, *args):
        # agy must trust the folder before Orca starts it and pastes the task.
        assert trusted == [("id:wt", "/wt")]
        dispatched.append(args)
        return "task_1", "run_1", "term_1", {"dispatchId": "ctx_1"}

    monkeypatch.setattr(plugin, "dispatch", dispatch)
    spec = SimpleNamespace(
        agent="antigravity",
        model="antigravity/gemini-4-hydrogen-high",
        effort="high",
        title="t",
    )
    handle = plugin._launch_agent(None, spec, "id:wt", "/wt")
    assert handle["selected_model"] == ""
    receipt = handle["launch_receipt"]
    assert receipt["launch_model"] == "gemini-4-hydrogen-high"
    assert receipt["launched"]["argv"] == agy_child_argv(
        ["--model", "gemini-4-hydrogen-high", "--effort", "high"]
    )
    assert receipt["actual_model"] == "unobserved"
    assert dispatched[0][2] == "antigravity"
    assert dispatched[0][4:] == ("antigravity/gemini-4-hydrogen-high", "high")

    # An agy handle never goes through omp's session-log model proof, even
    # one recorded with a selected_model by the previous release.
    def no_omp_proof(*_args):
        msg = "omp model proof ran for an agy worker"
        raise AssertionError(msg)

    monkeypatch.setattr(plugin, "verify_omp_model", no_omp_proof)
    shows = []

    def cli_json(args):
        if args[:2] == ["orchestration", "worker-show"] and not shows:
            shows.append(args)
            return {}
        msg = "stop after the guard"
        raise RuntimeError(msg)

    monkeypatch.setattr(plugin, "cli_json", cli_json)
    old = {**handle, "selected_model": "gemini-4-hydrogen-high"}
    with pytest.raises(RuntimeError, match="stop after the guard"):
        plugin.check(None, old)
    assert shows


@pytest.mark.django_db
def test_orca_manager_offers_antigravity_only_when_configured(tmp_path):
    from tests.test_bot_plugins import orca_bot

    _, _, plugin = orca_bot(tmp_path)
    assert "antigravity" not in plugin.manager.agents
    _, _, plugin = orca_bot(
        tmp_path / "agy",
        config="environment: devbox, executable: orca-test, "
        "agents: [codex, claude, antigravity]",
    )
    assert plugin.manager.agents == ("codex", "claude", "antigravity")


def test_usage_scan_accepts_agy_workers_without_reading_its_files(tmp_path):
    secret = tmp_path / ".gemini" / "antigravity-cli"
    secret.mkdir(parents=True)
    (secret / "credentials.json").write_text('{"refresh_token": "x"}')
    since = datetime(2026, 12, 1, tzinfo=UTC)
    result = agent_usage_scan.scan(
        "antigravity", str(tmp_path / "wt"), since, since, home=tmp_path
    )
    assert result == {"models": {}}


@pytest.mark.django_db
def test_errors_drop_links_and_only_real_auth_failures_mean_signed_out(
    agy_settings, agy_installed
):
    found = Providers.from_dict(provider_data())

    def signed_out():
        return json.dumps(
            {
                "status": "ERROR",
                "error": "authentication required: open https://accounts.google.com/o/oauth2/auth?state=abc",
            }
        )

    state = sync_usage(
        found, fetch=lambda: {"reports": []}, now=NOW, fetch_agy=signed_out
    )
    error = state.accounts["antigravity"]["error"]
    assert error.startswith("agy isn't signed in") and "https://" not in error

    def ssh_failed():
        msg = "agy usage exited 255: dev@devbox: Permission denied (publickey). login failed"
        raise usage_sync.UsageSyncError(msg)

    state = sync_usage(
        found, fetch=lambda: {"reports": []}, now=NOW + 700, fetch_agy=ssh_failed
    )
    assert not state.accounts["antigravity"]["error"].startswith("agy isn't signed in")


@pytest.mark.django_db
def test_orca_tier_without_agent_prefers_agy_after_short_window_reset(
    tmp_path, monkeypatch, agy_installed
):
    from types import SimpleNamespace

    from django.contrib.auth.models import User

    from django_ergo.bots import agents
    from django_ergo.bots import pools
    from django_ergo.bots import workers
    from django_ergo.bots.definition import BotDefinition
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.models import ConversationSession
    from tests.test_bot_plugins import orca_bot

    # At the incident, the old 5h reading had expired; weekly was still fresh.
    agy_ready(
        monkeypatch,
        weekly=paced(0.2),
        five_hour={
            **paced(0.8, hours_left=1, period="5h"),
            "resets_at": time.time() - 1,
        },
    )
    registry = BotRegistry()
    registry.providers = preferring(prefer=["google-ai"])
    bot = Bot(BotDefinition.from_dict({"name": "devbox", "engine": {}}))
    registry.add(bot)
    user = User.objects.create(username="orca-tier")
    session = ConversationSession.objects.create(
        user=user, bot_name="devbox", engine_type="claude", transport_type="cli"
    )
    ctx = ToolContext(bot=bot, session=session, user=user)
    _, _, plugin = orca_bot(tmp_path)
    tool = next(t for t in plugin._tools() if t.name == "orca_start_worker")
    choices = []

    def start(ctx, spec, manager):
        decision = pools.select_agent(
            ctx.bot,
            ctx.session,
            tier=spec.tier,
            agent=spec.agent,
            manager_agents=("claude", "codex", "antigravity"),
        )
        choices.append(decision.choice.agent)
        return SimpleNamespace(
            args={"handle": dict.fromkeys(("run", "task", "dispatch", "worktree"), "")}
        )

    monkeypatch.setattr(agents, "start", start)
    monkeypatch.setattr(workers, "describe", lambda worker: {})
    tool.function(ctx, "Work", "path:/work", tier="low")
    tool.function(ctx, "Work", "path:/work", tier="low", agent="codex")
    record_usage_windows("google-ai", {"weekly": paced(100)})
    tool.function(ctx, "Work", "path:/work", tier="low")
    assert choices == ["claude", "codex", "claude"]


# -- agy gets the task only once its input box is ready -----------------------

AGY_BANNER = [
    "      ▄▀▀▄        Antigravity CLI 1.5.25",
    "     ▀▀▀▀▀▀       someone@example.com",
    "─" * 40,
]
AGY_BARE_BOX = [*AGY_BANNER, ">", "─" * 40, "? for shortcuts"]
AGY_SIGNED_OUT = [
    *AGY_BANNER,
    "You are currently not signed in.",
    "Select login method:",
    "> 1. Google OAuth",
]
AGY_READY = [
    *AGY_BANNER,
    " ┃ Auto is now the default agent mode",
    "─" * 40,
    "\x1b[2m> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\x1b[0m",
    "─" * 40,
    "? for shortcuts                                  auto · Gemini 4 Neon · high",
]


@pytest.mark.parametrize(
    ("screen", "ready"),
    [
        (AGY_BARE_BOX, False),  # drawn before its login has loaded
        (AGY_SIGNED_OUT, False),  # the transient sign-in menu (worker 6402dd4f)
        (AGY_READY, True),
        # An earlier sign-in flash left in the scrollback doesn't count.
        ([*AGY_SIGNED_OUT, *AGY_READY], True),
        ([*AGY_READY, "Select login method:", "> 1. Google OAuth"], False),
        ([], False),
    ],
)
def test_agy_ready_needs_the_signed_in_input_box(screen, ready):
    from django_ergo.plugins.orca import agy_ready
    from django_ergo.plugins.orca import agy_screen

    assert agy_ready(agy_screen(screen)) is ready


def _agy_dispatch_env(tmp_path, monkeypatch, screens):
    from tests.test_bot_plugins import orca_bot

    _, _, plugin = orca_bot(
        tmp_path,
        config="environment: devbox, executable: orca-test, agents: [antigravity]",
    )
    monkeypatch.setattr(plugin, "mailbox", lambda *_: ("mailbox", "run"))
    monkeypatch.setattr("django_ergo.plugins.orca.time.sleep", lambda _s: None)
    calls, stored = [], {}
    screens = list(screens)

    def cli(args):
        calls.append(args)
        if args[:2] == ["orchestration", "task-create"]:
            stored["spec"] = args[args.index("--spec") + 1]
            return {"taskId": "task"}
        if args[:2] == ["orchestration", "task-list"]:
            return {"tasks": [{"id": "task", "spec": stored["spec"]}]}
        if args[:2] == ["terminal", "create"]:
            return {"terminal": {"handle": "term_agy"}}
        if args[:2] == ["terminal", "read"]:
            return {"terminal": {"tail": screens.pop(0) if screens else AGY_SIGNED_OUT}}
        if args[:2] == ["terminal", "send"]:
            return {}
        if args[:2] == ["orchestration", "worker-start"]:
            return {"dispatchId": "ctx_1"}
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    return plugin, calls


@pytest.mark.django_db
def test_antigravity_worker_start_waits_for_agys_input_box(tmp_path, monkeypatch):
    plugin, calls = _agy_dispatch_env(
        tmp_path,
        monkeypatch,
        [AGY_BARE_BOX, AGY_SIGNED_OUT, AGY_READY, AGY_SIGNED_OUT, AGY_READY, AGY_READY],
    )
    with admitted_launch("cto", "antigravity") as intent:
        *_, receipt = plugin.dispatch(None, "do it", "id:wt", "antigravity", "t")
    intent.refresh_from_db()
    # The journal records the canonical agy child argv that runs, not the
    # worker-start that only hands Orca the ready terminal (#475).
    assert intent.evidence["requested_argv"] == agy_child_argv([])
    assert intent.evidence["accepted_argv"] == agy_child_argv([])
    assert intent.evidence["orca_worker_start_argv"] == calls[-1]
    create = next(c for c in calls if c[:2] == ["terminal", "create"])
    assert create[create.index("--command") + 1] == agy_child_command([])
    assert create[create.index("--worktree") + 1] == "id:wt"
    reads = [c for c in calls if c[:2] == ["terminal", "read"]]
    assert len(reads) == 6  # two ready screens in a row, never just one
    start = calls[-1]
    assert start[:2] == ["orchestration", "worker-start"]
    assert calls.index(reads[-1]) < len(calls) - 1
    # Orca reuses the ready terminal: it pastes into agy's box, no second agy.
    assert start[start.index("--terminal") + 1] == "term_agy"
    assert "--agent" not in start
    assert "--model" not in start
    assert receipt["ergoAgyTerminal"] == "term_agy"
    assert not [c for c in calls if c[:2] == ["terminal", "send"]]


@pytest.mark.django_db
def test_requested_model_and_effort_go_on_agys_own_command(tmp_path, monkeypatch):
    plugin, calls = _agy_dispatch_env(tmp_path, monkeypatch, [AGY_READY, AGY_READY])
    with admitted_launch(
        "cto", "antigravity", "antigravity/gemini-4-neon-xhigh", "xhigh"
    ):
        plugin.dispatch(
            None,
            "do it",
            "id:wt",
            "antigravity",
            "t",
            "antigravity/gemini-4-neon-xhigh",
            "xhigh",
        )
    create = next(c for c in calls if c[:2] == ["terminal", "create"])
    command = create[create.index("--command") + 1]
    assert command == agy_child_command(
        ["--model", "gemini-4-neon-xhigh", "--effort", "xhigh"]
    )
    start = calls[-1]
    assert start[:2] == ["orchestration", "worker-start"]
    assert "--model" not in start and "--effort" not in start


@pytest.mark.django_db
def test_an_unsupported_agy_model_fails_before_anything_starts(tmp_path, monkeypatch):
    plugin, calls = _agy_dispatch_env(tmp_path, monkeypatch, [AGY_READY, AGY_READY])
    with pytest.raises(ValueError, match="not a supported Gemini worker model"):
        plugin.dispatch(
            None, "do it", "id:wt", "antigravity", "t", "gemini-4-neon-max", ""
        )
    assert calls == []
    with pytest.raises(ValueError, match="not a supported Gemini worker model"):
        plugin.start_agy_terminal("id:wt", "t", "gemini-9-ultra", "")
    assert calls == []


@pytest.mark.django_db
def test_agy_that_never_gets_ready_gets_no_task(tmp_path, monkeypatch):
    from django_ergo.plugins import orca as orca_module

    clock = iter(range(0, 10_000, 30))
    monkeypatch.setattr(orca_module.time, "monotonic", lambda: next(clock))
    plugin, calls = _agy_dispatch_env(tmp_path, monkeypatch, [])
    with (
        admitted_launch("cto", "antigravity"),
        pytest.raises(ValueError, match="isn't signed in.*no task was sent"),
    ):
        plugin.dispatch(None, "do it", "id:wt", "antigravity", "t")
    assert not [c for c in calls if c[:2] == ["orchestration", "worker-start"]]
    sends = [c for c in calls if c[:2] == ["terminal", "send"]]
    assert len(sends) == 2
    assert all("--interrupt" in c and "term_agy" in c for c in sends)


@pytest.mark.django_db
def test_a_failed_worker_start_stops_the_agy_it_started(tmp_path, monkeypatch):
    from django_ergo.plugins.orca import OrcaError

    plugin, calls = _agy_dispatch_env(tmp_path, monkeypatch, [AGY_READY, AGY_READY])
    fake = plugin.cli_json

    def cli(args):
        if args[:2] == ["orchestration", "worker-start"]:
            calls.append(args)
            msg = "orca worker-start failed"
            raise OrcaError(msg, "task_not_startable")
        return fake(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    with admitted_launch("cto", "antigravity"), pytest.raises(OrcaError):
        plugin.dispatch(None, "do it", "id:wt", "antigravity", "t")
    assert len([c for c in calls if c[:2] == ["terminal", "send"]]) == 2


@pytest.mark.django_db
def test_ending_an_agy_worker_quits_the_terminal_ergo_started(tmp_path, monkeypatch):
    plugin, calls = _agy_dispatch_env(tmp_path, monkeypatch, [])
    fake = plugin.cli_json

    def cli(args):
        if args[:1] == ["orchestration"]:
            calls.append(args)
            return {}
        return fake(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    plugin.end_worker("ctx_1", "completed", {"agy_terminal": "term_agy"})
    assert calls[0][:2] == ["orchestration", "worker-release"]
    sends = [c for c in calls if c[:2] == ["terminal", "send"]]
    assert len(sends) == 2
    plugin.end_worker("ctx_2", "completed", {})
    assert len([c for c in calls if c[:2] == ["terminal", "send"]]) == 2


@pytest.mark.django_db
def test_agy_brief_says_lazy_chat_tools_go_through_call_mcp_tool(tmp_path, monkeypatch):
    """Workers 635851a1 and fd93ed56 (2026-12-06) reported the tools missing:
    the brief says to use call_mcp_tool, or the proxy's shell `call` mode when
    agy built its prompt before starting the server. Files precede agy."""
    from types import SimpleNamespace

    from django_ergo.bots.worker_chat_access import AGY_BRIEF_NOTE
    from django_ergo.bots.worker_chat_access import AGY_CONFIG
    from django_ergo.bots.worker_chat_access import READ_ONLY_TOOLS
    from django_ergo.bots.worker_chat_access import SERVER_NAME
    from tests.test_bot_plugins import orca_bot

    _, _, plugin = orca_bot(
        tmp_path,
        config="environment: devbox, executable: orca-test, "
        "agents: [codex, antigravity]",
    )
    events = []
    monkeypatch.setattr(plugin, "launch_context", lambda ctx, spec: ("brief", {}, ""))
    monkeypatch.setattr(plugin, "seed_agy_trust", lambda *a: None)
    monkeypatch.setattr(
        plugin,
        "attach_worker_chat_tools",
        lambda ctx, agent, path: events.append(("attach", agent)) or [AGY_CONFIG],
    )

    def dispatch(ctx, brief, *args):
        events.append(("dispatch", brief))
        return "task_1", "run_1", "term_1", {"dispatchId": "ctx_1"}

    monkeypatch.setattr(plugin, "dispatch", dispatch)
    spec = SimpleNamespace(agent="antigravity", model="", effort="", title="t")
    handle = plugin._launch_agent(None, spec, "id:wt", "/wt")
    assert handle["chat_tools"] == [AGY_CONFIG]
    assert events[0] == ("attach", "antigravity")
    brief = events[1][1]
    assert brief.startswith("brief\n\n")
    assert AGY_BRIEF_NOTE in brief
    assert "call_mcp_tool" in brief
    assert f'"ServerName": "{SERVER_NAME}"' in brief
    assert '"ToolName": "ergo_chat_history_sources"' in brief
    assert "python3 ergo-worker-chat-mcp.py call ergo_chat_history_sources" in brief
    for tool in READ_ONLY_TOOLS:
        assert tool.removeprefix("ergo_chat_history") in brief

    # Without attached tools agy gets no note; other agents never do.
    events.clear()
    monkeypatch.setattr(plugin, "attach_worker_chat_tools", lambda *a: [])
    plugin._launch_agent(None, spec, "id:wt", "/wt")
    assert events == [("dispatch", "brief")]
    monkeypatch.setattr(plugin, "attach_worker_chat_tools", lambda *a: [".x"])
    codex = SimpleNamespace(agent="codex", model="", effort="", title="t")
    plugin._launch_agent(None, codex, "id:wt", "/wt")
    assert events[-1] == ("dispatch", "brief")
