from __future__ import annotations

import pytest

from django_ergo.bots import routing
from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.providers import Provider
from django_ergo.bots.providers import Providers
from django_ergo.bots.providers import ProvidersError
from django_ergo.bots.registry import BotRegistry
from django_ergo.bots.routing import AgentChoice
from django_ergo.bots.routing import pick_agent
from django_ergo.bots.routing import pick_model
from django_ergo.bots.runtime import Bot
from tests.test_bot_workers import workers  # noqa: F401 — fixture


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.setattr(Provider, "available", property(lambda self: True))
    return {
        "default": "auto/medium",
        "providers": {
            "anthropic": {
                "type": "claude",
                "transport": "cli",
                "models": [
                    "claude-haiku-5-5",
                    "claude-sonnet-5-5",
                    "claude-opus-5-5",
                    "claude-fable-5-1",
                    "claude-haiku-4-5",
                ],
            },
            "openai-codex": {
                "type": "openai",
                "transport": "cli",
                "models": [
                    "gpt-6-luna",
                    "gpt-6.1-sol",
                    "gpt-6-sol",
                    "gpt-6-astra",
                ],
            },
        },
    }


BUILTIN = ("small", "medium", "large", "xlarge")


@pytest.fixture(autouse=True)
def legacy_routing_without_login_state(request, monkeypatch):
    """Older pace tests model quota only; login admission has a dedicated test."""
    if request.node.name not in {
        "test_coding_router_excludes_broken_login_even_with_stale_pace",
        "test_coding_router_requires_account_sync",
    }:
        monkeypatch.setattr(
            routing,
            "_eligible_coding_logins",
            lambda _providers, candidates, _tier, _errors=None: candidates,
        )


@pytest.fixture(autouse=True)
def known_quota_for_capability_tests(request):
    if (
        request.node.get_closest_marker("django_db")
        and request.node.name
        != "test_coding_router_excludes_broken_login_even_with_stale_pace"
    ):
        import time

        from django_ergo.bots.routing import record_usage_windows

        now = time.time()
        for provider in ("anthropic", "openai-codex"):
            record_usage_windows(
                provider,
                {
                    "weekly": {
                        "used": 0,
                        "resets_at": now + 6 * 86400,
                        "observed_at": now,
                    }
                },
            )


def test_defaults_use_configured_subscription_catalog(catalog):
    providers = Providers.from_dict(catalog)
    small = ["anthropic/claude-haiku-5-5", "openai-codex/gpt-6-luna"]
    medium = ["anthropic/claude-sonnet-5-5", "openai-codex/gpt-6.1-sol"]
    large = ["anthropic/claude-opus-5-5", "openai-codex/gpt-6-sol"]
    assert providers.routing.tiers == {
        "small": [*small, "anthropic/claude-haiku-4-5"],
        "medium": [*medium, *small],
        "large": [*large, *medium],
        "xlarge": ["anthropic/claude-fable-5-1", "openai-codex/gpt-6-astra", *large],
    }
    for tier, refs in providers.routing.tiers.items():
        assert providers.knows(f"auto/{tier}")
        choices = providers.routing.agents[tier]
        assert [f"{c.provider}/{c.model}" for c in choices] == refs
        assert all(c.effort == "medium" for c in choices)
        assert all(
            c.agent == ("claude" if c.provider == "anthropic" else "codex")
            for c in choices
        )


@pytest.mark.django_db
def test_builtin_tiers_route_in_size_order(catalog):
    providers = Providers.from_dict(catalog)
    assert pick_model(providers, "small") == "anthropic/claude-haiku-5-5"
    assert pick_model(providers, "medium") == "anthropic/claude-sonnet-5-5"
    assert pick_model(providers, "large") == "anthropic/claude-opus-5-5"
    assert pick_model(providers, "xlarge") == "anthropic/claude-fable-5-1"
    assert pick_agent(providers, "xlarge") == AgentChoice(
        "claude", "claude-fable-5-1", "anthropic", "medium"
    )


@pytest.mark.django_db
def test_coding_router_excludes_broken_login_even_with_stale_pace(catalog, monkeypatch):
    import time

    from django_ergo.conversation.models import ProviderUsage
    from django_ergo.conversation.models import UsageSync

    login_errors = {"claude-cli": "re-login needed", "codex-cli": ""}
    monkeypatch.setattr(
        routing, "coding_login_error", lambda store: login_errors[store]
    )

    catalog["agents"] = {
        "low": [
            {"agent": "claude", "model": "claude-sonnet-5-5", "provider": "anthropic"},
            {"agent": "codex", "model": "gpt-6-luna", "provider": "openai-codex"},
        ]
    }
    providers = Providers.from_dict(catalog)
    providers.providers["fireworks"] = Provider(
        name="fireworks", type="fireworks", transport="cli"
    )
    providers.routing.agents["small"].insert(
        0, AgentChoice("omp", "fireworks/kimi-k3", "fireworks")
    )
    ProviderUsage.objects.create(
        provider="anthropic",
        windows={"weekly": {"used": 49, "observed_at": time.time() - 15 * 3600}},
    )
    UsageSync.objects.create(
        pk=1,
        accounts={
            "anthropic": {"error": "omp disabled this login; re-login needed"},
            "openai-codex": {"error": "", "fetched_at": time.time()},
        },
    )
    from django_ergo.bots.routing import record_usage_windows

    record_usage_windows(
        "openai-codex", {"weekly": {"used": 10, "resets_at": time.time() + 86400}}
    )
    assert pick_agent(providers, "low").provider == "openai-codex"
    ProviderUsage.objects.filter(provider="openai-codex").delete()
    ProviderUsage.objects.create(
        provider="openai-codex",
        windows={"weekly": {"used": 100, "observed_at": time.time()}},
    )
    with pytest.raises(
        ValueError, match="re-login needed.*openai-codex weekly exhausted"
    ):
        pick_agent(providers, "low")
    login_errors["codex-cli"] = "login expired"
    UsageSync.objects.filter(pk=1).update(
        accounts={
            "anthropic": {"error": "omp disabled this login; re-login needed"},
            "openai-codex": {"error": "login expired"},
        }
    )
    with pytest.raises(
        ValueError,
        match="No eligible coding model for tier small:.*re-login needed.*login expired",
    ):
        pick_agent(providers, "low")


@pytest.mark.django_db
def test_coding_router_requires_account_sync(catalog):
    with pytest.raises(
        ValueError, match="login health is stale, run orca_refresh_limits"
    ):
        pick_agent(Providers.from_dict(catalog), "low")


@pytest.mark.django_db
def test_old_low_and_high_names_alias_small_and_large(catalog):
    catalog["default"] = "auto/low"
    catalog["tiers"] = {"high": ["openai-codex/gpt-6-sol"]}
    providers = Providers.from_dict(catalog)
    assert "low" not in providers.routing.tiers
    assert providers.routing.tiers["large"] == ["openai-codex/gpt-6-sol"]
    assert providers.knows("auto/low") and providers.knows("auto/high")
    assert pick_model(providers, "low") == "anthropic/claude-haiku-5-5"
    assert pick_model(providers, "high") == "openai-codex/gpt-6-sol"
    assert pick_agent(providers, "high").model == "claude-opus-5-5"


def test_defaults_do_not_add_api_providers_or_unlisted_models(catalog):
    catalog.pop("default")
    catalog["providers"]["anthropic"]["transport"] = "api"
    catalog["providers"]["openai-codex"]["models"] = ["gpt-6.1-sol", "unknown"]
    providers = Providers.from_dict(catalog)
    assert providers.routing.tiers == {
        "small": [],
        "medium": ["openai-codex/gpt-6.1-sol"],
        "large": ["openai-codex/gpt-6.1-sol"],
        "xlarge": [],
    }
    assert not providers.knows("auto/small")
    assert providers.routing.agents["small"] == []
    assert providers.routing.agents["large"] == [
        AgentChoice("codex", "gpt-6.1-sol", "openai-codex", "medium")
    ]
    assert set(providers.providers) == {"anthropic", "openai-codex"}
    assert providers.find("openai-codex/gpt-6-astra") is None


def test_api_only_catalog_has_no_default_candidates(catalog):
    catalog.pop("default")
    for provider in catalog["providers"].values():
        provider["transport"] = "api"
    providers = Providers.from_dict(catalog)
    for tier in BUILTIN:
        assert providers.routing.tiers[tier] == []
        assert providers.routing.agents[tier] == []
        assert not providers.knows(f"auto/{tier}")


def test_same_model_uses_provider_declaration_order(catalog):
    catalog["providers"]["second-claude"] = catalog["providers"]["anthropic"]
    providers = Providers.from_dict(catalog)
    assert providers.routing.tiers["large"][:3] == [
        "anthropic/claude-opus-5-5",
        "second-claude/claude-opus-5-5",
        "openai-codex/gpt-6-sol",
    ]


@pytest.mark.parametrize("tier", BUILTIN)
def test_each_builtin_override_replaces_only_its_named_list(catalog, tier):
    original = Providers.from_dict(catalog)
    catalog["tiers"] = {tier: ["openai-codex/gpt-6-luna"]}
    catalog["agents"] = {
        tier: [
            {
                "agent": "codex",
                "model": "gpt-6.1-sol",
                "provider": "openai-codex",
                "effort": "low",
            }
        ]
    }
    providers = Providers.from_dict(catalog)
    assert providers.routing.tiers[tier] == ["openai-codex/gpt-6-luna"]
    assert providers.routing.agents[tier] == [
        AgentChoice("codex", "gpt-6.1-sol", "openai-codex", "low")
    ]
    for other in set(BUILTIN) - {tier}:
        assert providers.routing.tiers[other] == original.routing.tiers[other]
        assert providers.routing.agents[other] == original.routing.agents[other]


def test_tier_and_agent_overrides_are_independent_and_preserve_explicit_api(catalog):
    original = Providers.from_dict(catalog)
    catalog["providers"]["api"] = {"type": "openai", "models": ["gpt-6-sol"]}
    catalog["tiers"] = {"large": ["api/gpt-6-sol"]}
    catalog["agents"] = {"small": []}
    providers = Providers.from_dict(catalog)
    assert providers.routing.tiers["large"] == ["api/gpt-6-sol"]
    assert providers.routing.agents["large"] == original.routing.agents["large"]
    assert providers.routing.tiers["small"] == original.routing.tiers["small"]
    assert providers.routing.agents["small"] == []


@pytest.mark.parametrize("section", ["tiers", "agents"])
@pytest.mark.parametrize("name", [None, 42, "", "   ", "research/deep"])
def test_invalid_tier_names_are_rejected(catalog, section, name):
    catalog[section] = {name: []}
    with pytest.raises(ProvidersError, match="non-empty single path segment"):
        Providers.from_dict(catalog)


@pytest.mark.django_db
def test_custom_chat_and_agent_tiers_route_and_resolve(catalog):
    catalog["default"] = "auto/research.v2"
    catalog["tiers"] = {"research.v2": ["openai-codex/gpt-6-astra"]}
    catalog["agents"] = {
        "research.v2": [
            {
                "agent": "codex",
                "model": "gpt-6-astra",
                "effort": "high",
                "provider": "openai-codex",
            }
        ]
    }
    providers = Providers.from_dict(catalog)
    assert pick_model(providers, "research.v2") == "openai-codex/gpt-6-astra"
    assert pick_agent(providers, "research.v2") == AgentChoice(
        "codex", "gpt-6-astra", "openai-codex", "high"
    )
    bot = Bot(
        BotDefinition.from_dict(
            {"name": "custom", "engine": {"model": "auto/research.v2"}}
        )
    )
    registry = BotRegistry()
    registry.providers = providers
    registry.add(bot)
    assert bot.session_model_ref("auto/research.v2") == "auto/research.v2"
    assert bot.resolve_ref("auto/research.v2", None) == "openai-codex/gpt-6-astra"
    spec = bot.engine_spec()
    assert spec.transport_type == "cli"
    assert spec.config["model"] == "gpt-6-astra"


@pytest.mark.django_db(transaction=True)
def test_custom_tier_can_start_agent_through_toolkit(
    catalog,
    tmp_path,
    workers,  # noqa: F811 - imported pytest fixture
):
    from tests.test_bot_agents import setup
    from tests.test_bot_agents import start

    bot, _, manager, toolkit = setup(tmp_path)
    catalog["agents"] = {
        "deep-research": [
            {
                "agent": "codex",
                "model": "gpt-6-astra",
                "effort": "high",
                "provider": "openai-codex",
            }
        ]
    }
    registry = BotRegistry()
    registry.providers = Providers.from_dict(catalog)
    registry.add(bot)
    start(
        toolkit,
        {
            "brief": "Research the design",
            "workspace": "site",
            "tier": "deep-research",
        },
    )
    assert len(manager.started) == 1
    spec = manager.started[0]
    assert (spec.agent, spec.model, spec.effort, spec.tier) == (
        "codex",
        "gpt-6-astra",
        "high",
        "deep-research",
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("workers")
def test_dispatch_receipt_links_selection_without_claiming_billing(catalog, tmp_path):
    import time

    from django_ergo.conversation.models import Worker
    from django_ergo.conversation.usage_windows import record_usage_windows
    from tests.test_bot_agents import setup
    from tests.test_bot_agents import start

    bot, _, _, toolkit = setup(tmp_path)
    registry = BotRegistry()
    registry.providers = Providers.from_dict(catalog)
    registry.add(bot)
    now = time.time()
    record_usage_windows(
        "anthropic",
        {
            "weekly": {
                "used": 5,
                "resets_at": now + 3600,
                "period_seconds": 604800,
                "observed_at": now,
                "credential": "must-not-appear",
            }
        },
    )
    started = start(toolkit, {"brief": "Work", "workspace": "site", "tier": "medium"})
    receipt = Worker.objects.get(pk=started["id"]).state["dispatch_receipt"]
    assert receipt["requested"]["tier"] == "medium"
    assert receipt["selected"]["model"]
    assert receipt["selection"]["windows"][0]["fresh"] is True
    assert "must-not-appear" not in str(receipt)
    assert receipt["launch_model"] is None and receipt["billing_mode"] == "unknown"
    record_usage_windows(
        "anthropic",
        {"weekly": {"used": 5, "resets_at": now + 3600, "observed_at": now - 3600}},
        full_snapshot=True,
    )
    stale: dict = {}
    pick_agent(registry.providers, "medium", receipt=stale)
    guard = next(c for c in stale["candidates"] if c["provider"] == "anthropic")[
        "guard"
    ]
    # Freshness is hard and the refusal says why and how to refresh.
    assert guard.startswith("anthropic usage stale (oldest reading")
    assert "limit 900s" in guard
    assert "ergonaut.sync_provider_usage" in guard
    assert "never treated as spare capacity" in guard
    assert stale["windows"][0]["fresh"] is True
    pinned = start(
        toolkit,
        {
            "brief": "Pinned work",
            "selection_kind": "capability",
            "selection_reason": "Exercise the explicitly required CLI model",
            "workspace": "site",
            "agent": "codex",
            "model": "gpt-6-sol",
            "effort": "high",
        },
    )
    explicit = Worker.objects.get(pk=pinned["id"]).state["dispatch_receipt"]
    assert explicit["requested"]["model"] == "gpt-6-sol"
    assert explicit["selected"] == {
        "agent": "codex",
        "model": "gpt-6-sol",
        "effort": "high",
    }


@pytest.mark.django_db
def test_receipt_uses_only_applicable_windows_and_safe_labels(catalog, monkeypatch):
    import time

    from django_ergo.conversation.usage_windows import record_usage_windows
    from django_ergo.settings import api_settings

    now = time.time()
    record_usage_windows(
        "anthropic",
        {
            "weekly": {"used": 10, "resets_at": now + 3600, "observed_at": now},
            "weekly_fable": {
                "used": 100,
                "model": "fable",
                "resets_at": now + 3600,
                "observed_at": now,
            },
            "private-account-label": {
                "used": 5,
                "period_seconds": 604800,
                "resets_at": now + 3600,
                "observed_at": now - 3600,
            },
        },
    )
    receipt = {}
    picked = pick_agent(Providers.from_dict(catalog), "medium", receipt=receipt)
    assert picked.agent == "codex"  # stale applicable windows cannot be bypassed
    record_usage_windows(
        "anthropic",
        {
            "private-account-label": {
                "used": 5,
                "period_seconds": 604800,
                "resets_at": now + 3600,
                "observed_at": now,
            }
        },
    )
    receipt = {}
    picked = pick_agent(Providers.from_dict(catalog), "medium", receipt=receipt)
    assert picked.model == "claude-sonnet-5-5"
    assert len(receipt["windows"]) == 2
    assert {w["name"] for w in receipt["windows"]} == {"weekly", "other"}
    assert "private-account-label" not in str(receipt)
    assert next(w for w in receipt["windows"] if w["name"] == "other")["fresh"] is True

    # Custom routing still sees the numeric contract; its choice isn't
    # explained as a decision made by the built-in pace scorer.
    def custom(candidates, usage, rules, current):
        assert usage["anthropic"]["weekly_fable"] == 100
        return candidates[-1]

    monkeypatch.setattr(api_settings, "MODEL_ROUTER", custom)
    receipt = {}
    pick_agent(Providers.from_dict(catalog), "medium", receipt=receipt)
    assert receipt["reason"] == "custom router; reason unavailable"


def test_effort_defaults_to_medium_and_a_chat_can_change_it(catalog):
    from types import SimpleNamespace

    catalog["providers"]["api"] = {"type": "openai", "models": ["gpt-6-sol"]}
    providers = Providers.from_dict(catalog)
    assert {c.effort for tier in BUILTIN for c in providers.routing.agents[tier]} == {
        "medium"
    }
    bot = Bot(BotDefinition.from_dict({"name": "effort"}))
    registry = BotRegistry()
    registry.providers = providers
    registry.add(bot)

    def config(model, effort=""):
        chat = SimpleNamespace(model="", metadata={"effort": effort} if effort else {})
        return bot.engine_spec(chat, model=model).config

    assert config("anthropic/claude-opus-5-5")["effort"] == "medium"
    assert config("openai-codex/gpt-6-sol")["effort"] == "medium"
    assert config("anthropic/claude-opus-5-5", "xhigh")["effort"] == "xhigh"
    assert config("openai-codex/gpt-6-sol", "low")["effort"] == "low"
    assert "reasoning_effort" not in config("api/gpt-6-sol")
    assert config("api/gpt-6-sol", "high")["reasoning_effort"] == "high"
    assert config("anthropic/claude-opus-5-5", "bogus")["effort"] == "medium"
