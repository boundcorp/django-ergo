import time

import pytest

from django_ergo.bots import routing
from django_ergo.bots.providers import Provider
from django_ergo.bots.providers import Providers


def weekly(now, used, elapsed=0.58):
    return {
        "used": used,
        "observed_at": now,
        "period_seconds": 604800,
        "resets_at": now + (1 - elapsed) * 604800,
    }


def test_gemini_pace_and_other_group():
    now = time.time()
    usage = routing._Usage()
    usage["google-ai"] = {
        "weekly": 95,
        "five_hour": 2,
        "weekly_3p": 0,
        "five_hour_3p": 0,
    }
    usage.windows["google-ai"] = {
        "weekly": weekly(now, 95),
        "five_hour": {"used": 2, "observed_at": now, "resets_at": now + 9000},
        "weekly_3p": weekly(now, 0),
        "five_hour_3p": {"used": 0},
    }
    scoped = routing.gemini_usage_only(usage, {"google-ai"})
    assert set(scoped["google-ai"]) == {"weekly", "five_hour"}
    assert not routing.gemini_weekly_block("google-ai", scoped, now)
    scoped.windows["google-ai"]["weekly"] = weekly(now, 20)
    assert not routing.gemini_weekly_block("google-ai", scoped, now)


def test_pause_boundaries():
    end = 1797112954
    provider = Provider(name="google-ai", type="antigravity", worker_pause_until=end)
    assert provider.workers_paused(end - 1)
    assert not provider.workers_paused(end)
    assert not provider.workers_paused(end + 1)


def test_missing_stale_and_unrelated_unchanged():
    now = time.time()
    usage = routing._Usage()
    usage["other"] = {"weekly": 10}
    usage.windows["other"] = {"weekly": weekly(now, 10)}
    scoped = routing.gemini_usage_only(usage, {"google-ai"})
    assert scoped["other"] == usage["other"]
    assert scoped.windows["other"] == usage.windows["other"]
    assert "missing" in routing.gemini_weekly_block("google-ai", scoped, now)
    scoped.windows["google-ai"]["weekly"] = weekly(
        now - routing.USAGE_STALE_SECONDS - 1, 10
    )
    assert "stale" in routing.gemini_weekly_block("google-ai", scoped, now)


@pytest.mark.django_db
def test_config_and_automatic_selection(monkeypatch):
    now = time.time()
    providers = Providers.from_dict(
        {
            "providers": {
                "google-ai": {
                    "type": "antigravity",
                    "transport": "cli",
                    "worker_pause_until": "2026-12-12T22:02:34Z",
                },
                "claude": {"type": "claude", "transport": "cli"},
            },
            "agents": {
                "medium": [
                    {
                        "agent": "antigravity",
                        "provider": "google-ai",
                        "model": "antigravity/gemini-4-neon-high",
                    },
                    {
                        "agent": "claude",
                        "provider": "claude",
                        "model": "claude-sonnet-5-5",
                    },
                ]
            },
        }
    )
    google = providers.providers["google-ai"]
    assert google.worker_pause_until == 1797112954
    google.worker_pause_until = now + 60
    monkeypatch.setattr("django_ergo.bots.providers.agy_installed", lambda: True)
    monkeypatch.setattr(routing, "switched_off", lambda: set())
    monkeypatch.setattr(routing, "_eligible_coding_logins", lambda _p, c, _t, _e: c)
    monkeypatch.setattr(routing, "active_rules", lambda r: r.rules)
    usage = routing._Usage()
    usage["claude"] = {"weekly": 40}
    usage.windows["claude"] = {"weekly": weekly(now, 40)}
    usage["google-ai"] = {"weekly": 20, "five_hour": 1}
    usage.windows["google-ai"] = {
        "weekly": weekly(now, 20),
        "five_hour": {"used": 1, "observed_at": now, "resets_at": now + 9000},
    }
    monkeypatch.setattr(routing, "current_usage", lambda: usage)
    assert routing.pick_agent(providers, "medium").agent == "claude"
    google.worker_pause_until = now - 1
    providers.routing.rules.prefer = ["google-ai"]
    assert routing.pick_agent(providers, "medium").agent == "antigravity"
    usage.windows["google-ai"]["weekly"] = weekly(now, 95)
    usage["google-ai"]["weekly"] = 95
    providers.routing.rules.prefer = []
    assert routing.pick_agent(providers, "medium").agent == "claude"


def test_all_ahead_google_competes_on_weekly_pace(monkeypatch):
    now = time.time()
    usage = routing._Usage()
    usage["google-ai"] = {"weekly": 40, "five_hour": 1}
    usage["claude"] = {"weekly": 60}
    usage.windows["google-ai"] = {
        "weekly": weekly(now, 40, elapsed=0.3),
        "five_hour": {"used": 1, "observed_at": now, "resets_at": now + 9000},
    }
    usage.windows["claude"] = {"weekly": weekly(now, 60, elapsed=0.3)}
    assert not routing.gemini_weekly_block("google-ai", usage, now)
    monkeypatch.setattr(routing.time, "time", lambda: now)
    assert (
        routing.choose(["google-ai", "claude"], str, usage, routing.RoutingRules())
        == "google-ai"
    )


def test_explicit_worker_pause_without_model_and_pinned(monkeypatch):
    from types import SimpleNamespace

    import pytest

    from django_ergo.bots import agents
    from django_ergo.bots import model_choice
    from django_ergo.bots import pools
    from django_ergo.bots import routing

    provider = Provider(
        name="google-ai", type="antigravity", worker_pause_until=time.time() + 60
    )
    providers = SimpleNamespace(
        providers={"google-ai": provider}, routing=routing.Routing()
    )
    ctx = SimpleNamespace(bot=SimpleNamespace(providers=providers), session=object())
    manager = agents.AgentManager()
    manager.agents = ("antigravity",)
    monkeypatch.setattr(model_choice, "check", lambda _bot, model, _kind: model)
    monkeypatch.setattr(routing, "current_usage", routing._Usage)
    monkeypatch.setattr(routing, "active_rules", lambda r: r.rules)
    monkeypatch.setattr(
        pools,
        "select_agent",
        lambda *a, **k: pools.Decision(
            consumer="coding",
            pool="legacy",
            route="google-ai/gemini-4-neon-high",
            billing="subscription",
            legacy=True,
            choice=routing.AgentChoice(
                agent="antigravity",
                provider="google-ai",
                model=k.get("model") or "antigravity/gemini-4-neon-high",
            ),
        ),
    )
    for model in ("", "antigravity/gemini-4-neon-high"):
        spec = agents.AgentSpec(
            brief="test", workspace="test", agent="antigravity", model=model
        )
        with pytest.raises(ValueError, match="paused"):
            agents.resolve_launch_route(ctx, spec, manager)


def _orca_agy_route(monkeypatch, provider):
    from types import SimpleNamespace

    from django_ergo.bots import agents
    from django_ergo.bots import model_choice
    from django_ergo.bots import pools
    from django_ergo.bots import routing

    providers = SimpleNamespace(
        providers={"google-ai": provider}, routing=routing.Routing()
    )
    ctx = SimpleNamespace(bot=SimpleNamespace(providers=providers), session=object())
    manager = agents.AgentManager()
    manager.name = "orca"
    manager.agents = ("antigravity",)
    monkeypatch.setattr(model_choice, "check", lambda _bot, model, _kind: model)
    monkeypatch.setattr(routing, "current_usage", routing._Usage)
    monkeypatch.setattr(routing, "active_rules", lambda r: r.rules)
    monkeypatch.setattr(
        pools,
        "select_agent",
        lambda *a, **k: pools.Decision(
            consumer="coding",
            pool="legacy",
            route="google-ai/gemini-4-neon-high",
            billing="subscription",
            legacy=True,
            choice=routing.AgentChoice(
                agent="antigravity",
                provider="google-ai",
                model=k.get("model") or "antigravity/gemini-4-neon-high",
            ),
        ),
    )
    monkeypatch.setattr(routing, "coding_login_error", lambda _store: "")
    return ctx, manager


def test_pause_still_refuses_an_exact_agy_model_and_effort(monkeypatch):
    import pytest

    from django_ergo.bots import agents

    provider = Provider(
        name="google-ai", type="antigravity", worker_pause_until=time.time() + 60
    )
    ctx, manager = _orca_agy_route(monkeypatch, provider)
    for model, effort in (
        ("antigravity/gemini-4-neon-xhigh", "xhigh"),
        ("antigravity/gemini-4-hydrogen-low", "low"),
    ):
        spec = agents.AgentSpec(
            brief="test",
            workspace="test",
            agent="antigravity",
            model=model,
            effort=effort,
        )
        with pytest.raises(ValueError, match="paused"):
            agents.resolve_launch_route(ctx, spec, manager)


def test_agy_route_receipt_keeps_requested_selected_launched_and_actual_apart(
    monkeypatch,
):
    import pytest

    from django_ergo.bots import agents

    provider = Provider(name="google-ai", type="antigravity")
    ctx, manager = _orca_agy_route(monkeypatch, provider)
    spec = agents.AgentSpec(
        brief="test",
        workspace="test",
        agent="antigravity",
        model="antigravity/gemini-4-neon-xhigh",
        effort="xhigh",
    )
    _, _, state, _ = agents.resolve_launch_route(ctx, spec, manager)
    receipt = state["dispatch_receipt"]
    assert receipt["requested"]["model"] == "antigravity/gemini-4-neon-xhigh"
    assert receipt["selected"] == {
        "agent": "antigravity",
        "model": "antigravity/gemini-4-neon-xhigh",
        "effort": "xhigh",
    }
    from django_ergo.plugins.agy_child_path import agy_child_argv

    # #475: the canonical child argv is the one recorded and executed.
    assert receipt["planned"]["argv"] == agy_child_argv(
        ["--model", "gemini-4-neon-xhigh", "--effort", "xhigh"]
    )
    assert "launched" not in receipt
    assert "launch_model" not in receipt
    assert receipt["actual_model"] == "unobserved"

    default = agents.AgentSpec(brief="test", workspace="test", agent="antigravity")
    _, _, state, _ = agents.resolve_launch_route(ctx, default, manager)
    assert state["dispatch_receipt"]["planned"]["argv"] == agy_child_argv(
        ["--model", "gemini-4-neon-high"]
    )
    assert "launched" not in state["dispatch_receipt"]

    unknown = agents.AgentSpec(
        brief="test",
        workspace="test",
        agent="antigravity",
        model="antigravity/gemini-4-neon-max",
    )
    with pytest.raises(ValueError, match="not a supported Gemini worker model"):
        agents.resolve_launch_route(ctx, unknown, manager)
