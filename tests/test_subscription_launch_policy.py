# ruff: noqa: F811
"""Offline launch-policy regressions; every external interface is a fake."""

import json
import time
from dataclasses import replace
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command

from django_ergo.bots import agents
from django_ergo.bots import routing
from django_ergo.bots.launch_audit import audit
from django_ergo.conversation.models import AgentLaunch
from django_ergo.conversation.models import Worker
from django_ergo.conversation.models import WorkerStatus
from tests.test_agent_launches import launch_env  # noqa: F401
from tests.test_agent_launches import predispatch_env  # noqa: F401
from tests.test_agent_launches import start
from tests.test_bot_workers import workers  # noqa: F401


@pytest.mark.django_db(transaction=True)
def test_ordinary_start_defaults_medium_and_journals_comparison(launch_env):
    start(launch_env)
    row = AgentLaunch.objects.get()
    receipt = row.watch_state["dispatch_receipt"]
    assert receipt["requested"]["model"] == ""
    assert receipt["required_tier"] == "medium"
    assert receipt["guard_outcome"] == "admitted"
    assert {c["provider"] for c in receipt["selection"]["candidates"]} == {
        "claude",
        "chatgpt",
    }
    assert row.evidence["requested_argv"] == row.evidence["accepted_argv"]
    assert receipt["actual_model"] is None
    assert receipt["billing_mode_provenance"] == "not independently verified"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("pin", [{"agent": "codex"}, {"model": "gpt-5.3-codex"}])
def test_forced_gpt_without_exception_reason_refuses_before_orca(launch_env, pin):
    with pytest.raises(ValueError, match="Explicit GPT selection"):
        start(launch_env, **pin)
    assert not launch_env[2]
    assert not Worker.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_pin_keeps_user_choice_and_records_unpinned_comparison(launch_env):
    ctx = launch_env[0]
    from django_ergo.conversation.models import SessionMessage

    message = SessionMessage.objects.create(
        session=ctx.session,
        role="user",
        sequence=1,
        author={
            "kind": "django_user",
            "ref": str(ctx.session.user_id),
            "authenticated_by": "ergonaut_session",
        },
    )
    start(
        launch_env,
        model="gpt-5.3-codex",
        selection_kind="user_pin",
        selection_reason="Owner requests this exact model",
        authority_message_id=str(message.pk),
    )
    receipt = AgentLaunch.objects.get().watch_state["dispatch_receipt"]
    assert receipt["selected"]["model"] == "gpt-5.3-codex"
    assert len(receipt["selection"]["comparison"]) == 2
    assert receipt["pin"]["authority"]["verification"] == "authenticated_session_author"
    assert receipt["pin"]["semantics_verified"] is False


@pytest.mark.django_db(transaction=True)
def test_unauthenticated_user_pin_is_not_fabricated(launch_env):
    with pytest.raises(ValueError, match="authenticated authority"):
        start(
            launch_env,
            agent="codex",
            selection_kind="user_pin",
            selection_reason="user asked",
        )
    assert not launch_env[2]


@pytest.mark.django_db(transaction=True)
def test_explicit_capability_does_not_override_required_tier(launch_env):
    with pytest.raises(ValueError, match="no admitted subscription route"):
        start(
            launch_env,
            tier="nonexistent-capability",
            model="gpt-5.3-codex",
            selection_kind="capability",
            selection_reason="Requires this model",
        )
    assert not launch_env[2]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", ["start_agent", "dispatch"])
def test_direct_internal_and_startup_paths_require_journaled_admission(
    launch_env, path
):
    ctx, plugin, calls, _ = launch_env
    with pytest.raises(ValueError, match="journaled subscription route"):  # noqa: PT012
        if path == "start_agent":
            plugin.start_agent(ctx, agents.AgentSpec("task", "path:/work"))
        else:
            plugin.dispatch(
                ctx, "task", "id:worktree", "codex", "title", "gpt-5.3-codex"
            )
    assert not calls


def test_custom_router_cannot_resurrect_exhausted_or_over_cap_candidate():
    usage = {
        "exhausted": {"weekly": 100},
        "capped": {"weekly": 96},
        "safe": {"weekly": 5},
    }
    rules = routing.RoutingRules(
        limits=[routing.Limit(provider="*", window="weekly", max_used=95)]
    )
    seen = []

    def custom(candidates, *_):
        seen.extend(candidates)
        return candidates[0]

    with (
        patch.object(routing, "pace_block", wraps=routing.pace_block),
        patch("django_ergo.settings.api_settings.MODEL_ROUTER", custom),
    ):
        assert routing.choose(list(usage), str, usage, rules) == "safe"
    assert seen == ["safe"]


def test_all_over_weekly_soft_caps_selects_best_safe_without_deadlock():
    now = time.time()
    usage = routing._Usage()
    for provider, used in (("a", 96), ("b", 97)):
        usage[provider] = {"weekly": used}
        usage.windows[provider] = {
            "weekly": {"used": used, "observed_at": now, "resets_at": now + 86400}
        }
    assert routing.choose(["b", "a"], str, usage, routing.RoutingRules()) == "a"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "mutation", ["stale", "exhausted", "disabled", "auth", "short", "missing", "future"]
)
def test_explicit_pin_still_passes_all_hard_gates(launch_env, monkeypatch, mutation):
    ctx, _, calls, _ = launch_env
    from django_ergo.conversation.models import ProviderUsage

    if mutation == "disabled":
        ctx.bot.providers.providers["chatgpt"].enabled = False
    elif mutation == "auth":
        monkeypatch.setattr(
            routing,
            "coding_login_error",
            lambda store: "login expired" if store == "codex-cli" else "",
        )
    else:
        row = ProviderUsage.objects.get(provider="chatgpt")
        if mutation == "missing":
            row.delete()
        else:
            if mutation == "stale":
                row.windows["weekly"]["observed_at"] = time.time() - 86400
            elif mutation == "future":
                row.windows["weekly"]["observed_at"] = time.time() + 86400
            elif mutation == "exhausted":
                row.windows["weekly"]["used"] = 100
            else:
                row.windows["five_hour"] = {
                    "used": 90,
                    "observed_at": time.time(),
                    "resets_at": time.time() + 17000,
                }
            row.save()
    with pytest.raises(ValueError, match="."):
        start(
            launch_env,
            model="gpt-5.3-codex",
            selection_kind="capability",
            selection_reason="Exact model required",
        )
    assert not calls


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "change",
    [None, "stale", "task", "scope", "worktree", "capability", "brief", "settled"],
)
def test_live_same_task_reuse_fences_identity_scope_capability_and_liveness(
    launch_env, monkeypatch, change
):
    ctx, plugin, calls, _ = launch_env
    first = start(launch_env)
    row = AgentLaunch.objects.get()
    before = len(calls)
    shown = {
        "dispatch": {
            "id": row.handle["dispatch"],
            "task_id": row.handle["task"],
            "run_id": row.handle["run"],
            "status": "running",
            "last_heartbeat_at": time.time(),
        },
        "observation": {"status": "alive"},
        "worker": {"worktree_id": row.handle["worktree"]},
    }
    spec = agents.AgentSpec("Fix one thing", "path:/work", reuse_worker_id=first["id"])
    if change == "stale":
        shown["dispatch"]["last_heartbeat_at"] -= 1000
    elif change == "task":
        shown["dispatch"]["task_id"] = "other"
    elif change == "scope":
        plugin.environment = "other"
    elif change == "worktree":
        spec = replace(spec, workspace="path:/other")
        monkeypatch.setattr(
            plugin, "resolved_worktree", lambda _: ("id:worktree::/other", "/other")
        )
    elif change == "capability":
        spec = replace(spec, tier="large")
    elif change == "brief":
        spec = replace(spec, brief="Unrelated task")
    elif change == "settled":
        Worker.objects.filter(pk=first["id"]).update(status=WorkerStatus.COMPLETED)
    monkeypatch.setattr(plugin, "cli_json", lambda args: shown)
    if change:
        with pytest.raises(ValueError, match="."):
            agents.start(ctx, spec, plugin.manager.name)
    else:
        assert str(agents.start(ctx, spec, plugin.manager.name).pk) == first["id"]
        row.refresh_from_db()
        assert row.evidence["reuse"]["outcome"] == "same_task_live"
    assert len(calls) == before
    assert AgentLaunch.objects.count() == Worker.objects.count() == 1


def test_offline_audit_deduplicates_and_preserves_unknown_actual_model_and_billing():
    record = {
        "launch_id": "one",
        "requested": {"agent": "codex"},
        "billing_mode": "subscription",
        "guard_outcome": "admitted",
    }
    result = audit([record, record])
    assert result["observed"] == 1 and result["remaining"] == 19
    assert "actual_model" in result["launches"][0]["unknown"]
    assert "billing_verification" in result["launches"][0]["unknown"]
    assert result["violations"] == 1


@pytest.mark.django_db(transaction=True)
def test_audit_export_is_readonly_scoped_and_excludes_briefs(launch_env):
    start(launch_env, brief="PRIVATE_TASK_BRIEF")
    row = AgentLaunch.objects.get()
    output = StringIO()
    call_command(
        "audit_agent_launches",
        since="2020-01-01T00:00:00Z",
        session=str(row.session_id),
        bot=row.bot_name,
        jsonl=True,
        stdout=output,
    )
    exported = output.getvalue()
    assert "PRIVATE_TASK_BRIEF" not in exported
    record = json.loads(exported)
    assert record["task"] == row.handle["task"]
    assert record["billing_verified"] is False
    assert audit([record])["observed"] == 1


@pytest.mark.django_db(transaction=True)
def test_reuse_supports_current_camelcase_full_orca_projection(launch_env, monkeypatch):
    ctx, plugin, _, _ = launch_env
    first = start(launch_env)
    row = AgentLaunch.objects.get()
    shown = {
        "dispatch": {
            "id": row.handle["dispatch"],
            "taskId": row.handle["task"],
            "runId": row.handle["run"],
            "status": "dispatched",
        },
        "worker": {"worktreeId": row.handle["worktree"]},
        "projection": {
            "liveness": {"verdict": "live", "observedAt": time.time() * 1000}
        },
    }
    reads = []

    def read(args):
        reads.append(args)
        return shown

    monkeypatch.setattr(plugin, "cli_json", read)
    worker = agents.start(
        ctx,
        agents.AgentSpec("Fix one thing", "path:/work", reuse_worker_id=first["id"]),
        "orca",
    )
    assert str(worker.pk) == first["id"]
    assert reads[0][-1] == "--full"


@pytest.mark.django_db(transaction=True)
def test_new_key_and_workspace_alias_cannot_duplicate_writer(launch_env):
    start(launch_env, "one")
    ctx, plugin, calls, _ = launch_env
    before = len(calls)
    with pytest.raises(ValueError, match="Workspace already has an active"):
        plugin.start_worker(ctx, "Another task", "id:worktree", launch_key="two")
    assert not any(
        c[:2] in (["orchestration", "task-create"], ["orchestration", "worker-start"])
        for c in calls[before:]
    )
    assert Worker.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_other_chat_cannot_reuse_or_replace_an_active_workspace(launch_env):
    from asgiref.sync import async_to_sync
    from django.contrib.auth import get_user_model

    from django_ergo.bots.tools import ToolContext

    original = start(launch_env)
    ctx, plugin, calls, _ = launch_env
    user = get_user_model().objects.create(username="other-owner")
    session = async_to_sync(ctx.bot.main_session)(user)
    other = ToolContext(bot=ctx.bot, session=session, user=user)
    before = len(calls)
    with pytest.raises(ValueError, match="same-chat task identity"):
        agents.start(
            other,
            agents.AgentSpec(
                "Fix one thing", "path:/work", reuse_worker_id=original["id"]
            ),
            "orca",
        )
    with pytest.raises(ValueError, match="Workspace already has an active"):
        plugin.start_worker(other, "Other task", "path:/work", launch_key="other-chat")
    assert not any(
        c[:2] in (["orchestration", "task-create"], ["orchestration", "worker-start"])
        for c in calls[before:]
    )
    assert Worker.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_all_exhausted_never_uses_paid_fallback_and_records_refusal(launch_env):
    from django_ergo.bots.providers import Providers
    from django_ergo.conversation.models import ProviderUsage

    ctx, _, calls, _ = launch_env
    ctx.bot.providers.providers["paid"] = Providers.from_dict(
        {
            "providers": {
                "paid": {
                    "type": "openai",
                    "billing": "metered",
                    "models": ["gpt-5.3-codex"],
                }
            }
        }
    ).providers["paid"]
    ctx.bot.providers.routing.agents["medium"].append(
        routing.AgentChoice("codex", "gpt-5.3-codex", "paid")
    )
    for row in ProviderUsage.objects.all():
        row.windows["weekly"]["used"] = 100
        row.save()
    with pytest.raises(ValueError, match="exhausted"):
        start(launch_env)
    assert not calls
    row = AgentLaunch.objects.get()
    assert "exhausted" in row.evidence["admission_refusal"]
    for candidate in row.evidence["routing_failure"]["candidates"]:
        expected = (
            "subscription CLI" if candidate["provider"] == "paid" else "exhausted"
        )
        assert expected in candidate["guard"]


def test_runtime_model_receipt_requires_supported_observation():
    from types import SimpleNamespace

    from django_ergo.plugins.orca import _set_launch_model

    ctx = SimpleNamespace(state={})
    _set_launch_model(ctx, "requested-model", "CLI flag")
    assert "actual_model" not in ctx.state["dispatch_receipt"]
    _set_launch_model(ctx, "observed-model", "omp session log")
    assert ctx.state["dispatch_receipt"]["actual_model"] == "observed-model"
    assert ctx.state["dispatch_receipt"]["actual_model_provenance"] == "omp session log"


@pytest.mark.django_db(transaction=True)
def test_failed_watcher_does_not_prove_external_writer_stopped(launch_env):
    start(launch_env, "one")
    Worker.objects.update(status="failed")
    with pytest.raises(ValueError, match="Workspace already has an active"):
        start(launch_env, "two")
    assert AgentLaunch.objects.count() == 1


# -- #477 review corrections --------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_completed_writer_releases_its_workspace(launch_env):
    start(launch_env, "one")
    Worker.objects.update(status=WorkerStatus.COMPLETED)
    start(launch_env, "two")
    assert AgentLaunch.objects.count() == Worker.objects.count() == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("status", [WorkerStatus.FAILED, WorkerStatus.CANCELLED])
def test_failed_or_cancelled_writer_releases_only_after_verified_external_stop(
    launch_env, monkeypatch, status
):
    _, plugin, _, _ = launch_env
    start(launch_env, "one")
    Worker.objects.update(status=status)
    first = AgentLaunch.objects.get()
    original = plugin.cli_json
    orca = {"dispatch": "running", "terminal": "live"}

    def cli(args):
        if args[:2] == ["orchestration", "worker-show"]:
            return {
                "dispatch": {
                    "id": first.handle["dispatch"],
                    "task_id": first.handle["task"],
                    "run_id": first.handle["run"],
                    "status": orca["dispatch"],
                    "assignee_handle": "term-1",
                },
                "worker": {
                    "state": orca["dispatch"],
                    "worktreeId": first.handle["worktree"],
                    "agent_terminal_handle": "term-1",
                },
                "observation": {
                    "status": "alive" if orca["terminal"] == "live" else "exited"
                },
            }
        if args[:2] == ["terminal", "show"]:
            if orca["terminal"] == "gone":
                msg = "terminal_handle_stale"
                raise ValueError(msg)
            return {"terminal": {"connected": True, "paneRuntimeId": 7}}
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    # Orca still runs the dispatch, then it settled but its agent still runs.
    for dispatch, terminal in (("running", "live"), ("failed", "live")):
        orca.update(dispatch=dispatch, terminal=terminal)
        with pytest.raises(ValueError, match="Workspace already has an active"):
            start(launch_env, "two")
        first.refresh_from_db()
        assert "external_release" not in first.evidence
    orca.update(dispatch="failed", terminal="gone")
    start(launch_env, "two")
    first.refresh_from_db()
    release = first.evidence["external_release"]
    assert release["verified"] is True
    assert release["dispatch_status"] == "failed"
    assert release["terminals"] == ["gone"]
    assert Worker.objects.exclude(status=status).count() == 1


@pytest.mark.django_db(transaction=True)
def test_equivalent_worktree_spellings_share_one_fence(launch_env, monkeypatch):
    from django_ergo.bots.agent_launches import canonical_workspace

    ctx, plugin, calls, _ = launch_env
    assert canonical_workspace("id:worktree::/work") == "id:worktree::/work"
    assert canonical_workspace("path:/work") is None
    start(launch_env, "one")
    assert (
        AgentLaunch.objects.get().evidence["workspace_identity"] == "id:worktree::/work"
    )
    # The real resolver keeps an id: selector (with its ::path) without Orca.
    monkeypatch.setattr(
        plugin, "resolved_worktree", type(plugin).resolved_worktree.__get__(plugin)
    )
    before = len(calls)
    with pytest.raises(ValueError, match="Workspace already has an active"):
        plugin.start_worker(
            ctx, "Fix one thing", "id:worktree::/work", launch_key="two"
        )
    assert not any(
        c[:2]
        in (
            ["worktree", "show"],
            ["orchestration", "task-create"],
            ["orchestration", "worker-start"],
        )
        for c in calls[before:]
    )


@pytest.mark.django_db(transaction=True)
def test_continuation_with_a_fresh_launch_key_is_not_lineage(launch_env):
    with pytest.raises(ValueError, match="not prior lineage"):
        start(
            launch_env,
            "fresh-key",
            agent="codex",
            selection_kind="continuation",
            selection_reason="continuing",
        )
    assert not launch_env[2]
    assert not Worker.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_continuation_of_a_previous_chat_worker_is_lineage(launch_env):
    first = start(launch_env, "one")
    Worker.objects.update(status=WorkerStatus.COMPLETED)
    start(
        launch_env,
        "two",
        agent="codex",
        selection_kind="continuation",
        selection_reason="same PR follow-up on the codex worker's branch",
        supersedes_worker_id=first["id"],
    )
    receipt = AgentLaunch.objects.get(key="two").watch_state["dispatch_receipt"]
    assert receipt["pin"]["kind"] == "continuation"
    assert receipt["selected"]["agent"] == "codex"


@pytest.mark.django_db(transaction=True)
def test_only_a_claimed_existing_journal_is_prior_lineage(launch_env):
    from django_ergo.bots import agent_launches as al

    start(launch_env, "one")
    row = AgentLaunch.objects.get()
    token = al._current.set(al._ActiveLaunch(row.pk, "attempt", "request"))
    try:
        assert al.preexisting_lineage("one") is None
    finally:
        al._current.reset(token)
    token = al._current.set(
        al._ActiveLaunch(row.pk, "attempt", "request", preexisting=True)
    )
    try:
        assert al.preexisting_lineage("one").pk == row.pk
        assert al.preexisting_lineage("other") is None
    finally:
        al._current.reset(token)
    token = al._continuing.set(row.pk)
    try:
        assert al.preexisting_lineage("one").pk == row.pk
    finally:
        al._continuing.reset(token)


def test_pre_policy_gpt_pin_recovers_as_continuation_of_its_own_journal():
    from types import SimpleNamespace

    from django_ergo.bots.agent_launches import _legacy_pin_compat

    intent = SimpleNamespace(key="old-key")
    for pin in ({"agent": "codex"}, {"model": "gpt-5.3-codex"}):
        recovered = _legacy_pin_compat(agents.AgentSpec("b", "w", **pin), intent)
        assert recovered.selection_kind == "continuation"
        assert "old-key" in recovered.selection_reason
    claude = agents.AgentSpec("b", "w", agent="claude")
    assert _legacy_pin_compat(claude, intent) is claude
    stated = agents.AgentSpec(
        "b", "w", agent="codex", selection_kind="capability", selection_reason="r"
    )
    assert _legacy_pin_compat(stated, intent) is stated


def test_openai_models_without_gpt_prefix_are_explicit_gpt():
    assert agents.explicit_gpt("omp", "openai-codex/o9")
    assert agents.explicit_gpt("codex", "")
    assert not agents.explicit_gpt("claude", "claude-sonnet-5-5")


def _orca_shows_worktree(monkeypatch, plugin):
    """Claude launches seed folder trust through Orca's read-only worktree show."""
    original = plugin.cli_json

    def cli(args):
        if args[:2] == ["worktree", "show"]:
            return {"id": "worktree", "path": "/work"}
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    monkeypatch.setattr(plugin, "seed_claude_trust", lambda *_: None)


def _claude_medium(monkeypatch, bot, effort="medium"):
    from django_ergo.bots.providers import Providers

    configured = Providers.from_dict(
        {
            "providers": {
                "claude": {
                    "type": "claude",
                    "transport": "cli",
                    "models": ["claude-sonnet-5-5"],
                },
            },
            "agents": {
                "medium": [
                    {
                        "agent": "claude",
                        "model": "claude-sonnet-5-5",
                        "provider": "claude",
                        "effort": effort,
                    }
                ]
            },
        }
    )
    monkeypatch.setattr(type(bot), "providers", property(lambda _self: configured))


@pytest.mark.django_db(transaction=True)
def test_effort_may_rise_above_but_never_below_the_capability(launch_env, monkeypatch):
    _claude_medium(monkeypatch, launch_env[0].bot)
    _orca_shows_worktree(monkeypatch, launch_env[1])
    with pytest.raises(ValueError, match="never downgraded"):
        start(launch_env, "low", effort="low")
    assert not launch_env[2]
    start(launch_env, "high", effort="high")
    receipt = AgentLaunch.objects.get(key="high").watch_state["dispatch_receipt"]
    assert receipt["selected"]["effort"] == "high"
    assert receipt["selection"]["effort_choice"]["capability_effort"] == "medium"


@pytest.mark.django_db(transaction=True)
def test_bot_without_agents_tier_derives_gated_subscription_candidates(
    launch_env, monkeypatch
):
    from django_ergo.bots.providers import Providers

    configured = Providers.from_dict(
        {
            "providers": {
                "chatgpt": {
                    "type": "openai",
                    "transport": "cli",
                    "models": ["gpt-house-1"],
                },
                "claude": {
                    "type": "claude",
                    "transport": "cli",
                    "models": ["claude-house-1"],
                },
            }
        }
    )
    monkeypatch.setattr(
        type(launch_env[0].bot), "providers", property(lambda _self: configured)
    )
    _orca_shows_worktree(monkeypatch, launch_env[1])
    # Models outside the default catalog: providers.yaml derives no agents tier.
    assert not configured.routing.agents.get("medium")
    start(launch_env)
    receipt = AgentLaunch.objects.get().watch_state["dispatch_receipt"]
    assert receipt["required_tier"] == "medium"
    assert receipt["selection"]["tier_source"].startswith("derived")
    assert {c["provider"] for c in receipt["selection"]["candidates"]} == {
        "chatgpt",
        "claude",
    }
    assert all(c["guard"] == "eligible" for c in receipt["selection"]["candidates"])


@pytest.mark.django_db(transaction=True)
def test_bot_without_any_subscription_never_launches_a_native_default(
    launch_env, monkeypatch
):
    from django_ergo.bots.providers import Providers

    monkeypatch.setattr(
        type(launch_env[0].bot), "providers", property(lambda _self: Providers())
    )
    with pytest.raises(ValueError, match="never launched without subscription"):
        start(launch_env)
    assert not launch_env[2]
    assert not Worker.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_stale_refusal_names_the_sync_error_and_supported_refresh():
    from django_ergo.conversation.models import UsageSync

    UsageSync.objects.create(
        pk=1,
        error="",
        accounts={"anthropic": {"error": "login expired", "targets": ["claude"]}},
    )
    message = routing.stale_usage_refusal("claude", routing.current_usage())
    assert message.startswith("claude usage missing")
    assert "login expired" in message
    assert "ergonaut.sync_provider_usage" in message


# -- #477 final review corrections ---------------------------------------------


def test_reuse_compares_canonical_worktree_identity():
    from django_ergo.bots.agent_launches import same_worktree

    assert same_worktree("worktree::/work", "id:worktree::/work")
    assert not same_worktree("id:worktree::/work", "id:worktree")
    assert not same_worktree("other", "id:worktree")
    # Missing evidence never matches, even against a missing handle.
    assert not same_worktree(None, None)
    assert not same_worktree("", "id:worktree")


@pytest.mark.django_db(transaction=True)
def test_external_release_requires_orca_to_name_the_exact_dispatch(
    launch_env, monkeypatch
):
    _, plugin, _, _ = launch_env
    start(launch_env, "one")
    Worker.objects.update(status=WorkerStatus.FAILED)
    first = AgentLaunch.objects.get()
    original = plugin.cli_json
    shown = {
        "dispatch": {
            "task_id": first.handle["task"],
            "run_id": first.handle["run"],
            "status": "failed",
            "assignee_handle": "term-1",
        },
        "worker": {
            "state": "failed",
            "worktreeId": first.handle["worktree"],
            "agent_terminal_handle": "term-1",
        },
        "observation": {"status": "exited"},
    }

    def cli(args):
        if args[:2] == ["orchestration", "worker-show"]:
            return shown
        if args[:2] == ["terminal", "show"]:
            msg = "terminal_handle_stale"
            raise ValueError(msg)
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    # Settled and gone, but Orca's answer names no dispatch (or another one).
    for dispatch in (None, "ctx_other"):
        if dispatch is None:
            shown["dispatch"].pop("id", None)
        else:
            shown["dispatch"]["id"] = dispatch
        with pytest.raises(ValueError, match="Workspace already has an active"):
            start(launch_env, "two")
        first.refresh_from_db()
        assert "external_release" not in first.evidence
    shown["dispatch"]["id"] = first.handle["dispatch"]
    start(launch_env, "two")
    first.refresh_from_db()
    assert first.evidence["external_release"]["dispatch"] == first.handle["dispatch"]


@pytest.mark.django_db(transaction=True)
def test_pre_policy_gpt_pin_recovers_end_to_end_with_unchanged_request(
    predispatch_env,
):
    """A journal written before selection reasons existed (a bare codex pin)
    recovers through ``recover()`` as a continuation of itself; its stored
    request and spec hash stay exactly as journaled."""
    from django_ergo.bots.agent_launches import _build_request
    from tests.test_agent_launches import _fail_agy_predispatch

    ctx, plugin, _, state = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env, key="pre-policy-gpt")
    # Rewrite the journal as the pre-policy code stored a GPT pin.
    spec = {
        **intent.request["spec"],
        "agent": "codex",
        "model": "gpt-5.3-codex",
        "tier": "",
    }
    for optional in ("selection_kind", "selection_reason", "reuse_worker_id"):
        spec.pop(optional, None)
    request, digest = _build_request(
        ctx,
        agents.AgentSpec(
            **{k: v for k, v in spec.items() if k != "launch_key"},
        ),
        plugin.manager,
        "pre-policy-gpt",
    )
    assert "selection_kind" not in request["spec"]
    intent.request, intent.spec_hash = request, digest
    intent.save(update_fields=["request", "spec_hash", "updated_at"])
    stored = json.dumps(intent.request, sort_keys=True), intent.spec_hash

    state["agy_fail"] = False
    recovered = plugin.recover_launch(ctx, "pre-policy-gpt")
    assert recovered["orca"]["task"] == intent.handle["task"]
    intent.refresh_from_db()
    assert (json.dumps(intent.request, sort_keys=True), intent.spec_hash) == stored
    worker = Worker.objects.get(pk=intent.worker_id)
    receipt = worker.state["dispatch_receipt"]
    assert receipt["selected"]["agent"] == "codex"
    assert receipt["selected"]["model"] == "gpt-5.3-codex"
    assert receipt["pin"]["kind"] == "continuation"


def test_audit_counts_actual_launches_and_refusals_separately():
    from django_ergo.bots.launch_audit import NATIVE_CLI

    assert NATIVE_CLI == routing.NATIVE_CLI  # the offline mirror stays in step
    admitted = {
        "launch_id": "ok",
        "guard_outcome": "admitted",
        "requested": {"tier": "medium"},
        "selected": {"agent": "claude", "model": "claude-sonnet-5-5"},
    }
    refusal = {
        "launch_id": "no",
        "guard_outcome": "refused",
        "guard_reason": "claude usage stale",
        "requested": {"agent": "omp", "model": "anthropic/claude-sonnet-5-5"},
    }
    omp_on_openai = {
        "launch_id": "bad",
        "guard_outcome": "admitted",
        "requested": {"agent": "omp", "model": "openai-codex/gpt-5.3-codex"},
        "selected": {"agent": "omp", "model": "openai-codex/gpt-5.3-codex"},
    }
    unknown = {"launch_id": "?"}
    result = audit([refusal, admitted, unknown, omp_on_openai], limit=2)
    assert (result["observed"], result["remaining"]) == (2, 0)
    assert (result["refused"], result["unclassified"]) == (1, 1)
    assert "guard_outcome" not in result["refusals"][0]["unknown"]
    assert result["refusals"][0]["violations"] == ["native_cli_violation"]
    assert result["refused_violations"] == 1
    assert "guard_outcome" in result["unclassified_records"][0]["unknown"]
    assert [r["launch_id"] for r in result["launches"]] == ["ok", "bad"]
    assert result["launches"][1]["violations"] == [
        "explicit_gpt_reason_missing",
        "native_cli_violation",
    ]
    assert result["violations"] == 1


@pytest.mark.django_db(transaction=True)
def test_export_keeps_refusals_out_of_the_twenty_with_bounded_request_fields(
    launch_env,
):
    for row in __import__(
        "django_ergo.conversation.models", fromlist=["ProviderUsage"]
    ).ProviderUsage.objects.all():
        row.windows["weekly"]["used"] = 100
        row.save()
    with pytest.raises(ValueError, match="exhausted"):
        start(launch_env, "refused", brief="PRIVATE_REFUSED_BRIEF")
    refused = AgentLaunch.objects.get()
    output = StringIO()
    call_command(
        "audit_agent_launches",
        since="2020-01-01T00:00:00Z",
        session=str(refused.session_id),
        bot=refused.bot_name,
        stdout=output,
    )
    exported = output.getvalue()
    assert "PRIVATE_REFUSED_BRIEF" not in exported
    result = json.loads(exported)
    assert (result["observed"], result["refused"], result["remaining"]) == (0, 1, 20)
    record = result["refusals"][0]
    # The request as stored (a defaulted tier is resolved later, in routing).
    assert record["requested"] == {"tier": "", "agent": "", "model": "", "effort": ""}
    assert "guard_outcome" not in record["unknown"]


@pytest.mark.django_db
def test_omp_is_refused_on_claude_and_openai_subscriptions_on_every_route():
    """Native-CLI rule: explicit (legacy and pool) and tier routes never run a
    Claude or OpenAI subscription through omp; xai-oauth stays omp's."""
    from django_ergo.bots import pools
    from django_ergo.bots.pool_config import Pool
    from django_ergo.bots.providers import Providers

    cfg = Providers.from_dict(
        {
            "providers": {
                "claude": {
                    "type": "claude",
                    "transport": "cli",
                    "models": ["claude-sonnet-5-5"],
                },
                "anthropic": {
                    "type": "claude",
                    "transport": "cli",
                    "models": ["claude-sonnet-5-5"],
                },
                "chatgpt": {
                    "type": "openai",
                    "transport": "cli",
                    "models": ["gpt-5.3-codex"],
                },
                "xai-oauth": {
                    "type": "omp",
                    "transport": "cli",
                    "account": "xai-oauth",
                },
            },
            "agents": {
                "medium": [
                    {
                        "agent": "omp",
                        "provider": "claude",
                        "model": "anthropic/claude-sonnet-5-5",
                    },
                    {
                        "agent": "omp",
                        "provider": "chatgpt",
                        "model": "openai-codex/gpt-5.3-codex",
                    },
                ]
            },
        }
    )
    legacy = pools.legacy_pool(cfg.providers)
    pool = Pool(name="subs", routes=("claude/*", "anthropic/*", "chatgpt/*"))
    for the_pool in (legacy, pool):
        for model in (
            "anthropic/claude-sonnet-5-5",
            "openai-codex/gpt-5.3-codex",
            "claude/claude-sonnet-5-5",
            "chatgpt/gpt-5.3-codex",
        ):
            assert pools._match_explicit(cfg, the_pool, "", "omp", model) == []
        # A bare model name with omp can only be a worker-only route.
        assert {
            c.provider
            for c in pools._match_explicit(
                cfg, the_pool, "", "omp", "claude-sonnet-5-5"
            )
        } <= {"xai-oauth"}
    # The native CLI still matches (whatever the provider alias is called).
    assert {
        (c.agent, c.provider)
        for c in pools._match_explicit(
            cfg, legacy, "", "", "anthropic/claude-sonnet-5-5"
        )
    } == {("claude", "claude"), ("claude", "anthropic")}
    for model in ("anthropic/x", "openai/gpt-6", "openai-codex/gpt-5.3-codex"):
        assert "native CLI" in routing.native_cli_violation("omp", model)
    assert routing.native_cli_violation("omp", "xai-oauth/grok-4.7") == ""
    assert routing.native_cli_violation(
        "omp", "x", cfg.providers["chatgpt"]
    ).startswith("openai-codex")
    assert (
        routing.native_cli_violation(
            "omp", "xai-oauth/grok-4.7", cfg.providers["xai-oauth"]
        )
        == ""
    )
    # A tier listing omp on Claude/OpenAI has no candidate at all.
    with pytest.raises(ValueError, match="No subscription provider"):
        routing.pick_agent(cfg, "medium")
    # Derived (implicit) candidates are only ever the native CLIs.
    assert {c.agent for c in routing.implicit_agent_candidates(cfg)} == {
        "claude",
        "codex",
    }


@pytest.mark.django_db
def test_gemini_freshness_refusal_is_actionable():
    from django_ergo.bots.providers import Providers
    from django_ergo.conversation.models import UsageSync

    UsageSync.objects.create(
        pk=1,
        accounts={
            "antigravity": {"error": "agy quota read failed", "targets": ["google-ai"]}
        },
    )
    found = Providers.from_dict(
        {"providers": {"google-ai": {"type": "antigravity", "transport": "cli"}}}
    )
    choice = routing.AgentChoice(
        "antigravity", "antigravity/gemini-4-neon-high", "google-ai"
    )
    message = routing.coding_usage_block(choice, found, routing.current_usage())
    assert message.startswith("google-ai Gemini weekly usage missing")
    assert "agy quota read failed" in message
    assert "ergonaut.sync_provider_usage" in message


def test_unavailable_database_never_hides_the_stale_refusal(monkeypatch):
    """The sync-error lookup is diagnostic only: a database error drops the
    note, never the hard freshness refusal."""
    from django.db import DatabaseError

    class Broken:
        def filter(self, **_):
            msg = "relation does not exist"
            raise DatabaseError(msg)

    from django_ergo.conversation.models import UsageSync

    # conftest stubs the diagnostic for tests without a database; run it.
    monkeypatch.undo()
    monkeypatch.setattr(UsageSync, "objects", Broken())
    assert routing.last_usage_sync_error("claude") == ""
    message = routing.stale_usage_refusal("claude", {})
    assert message.startswith("claude usage missing")
    assert "refresh subscription usage" in message


# Real Orca ids are repo::absolute-path, NOT opaque per-worktree ids.
REPO = "0ea08456-22be-4112-831d-3cac16446bfd"
ROOT = "/home/dev/orca/workspaces/storytime"


@pytest.mark.parametrize("status", ["cancelled", "uncertain"])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.django_db(transaction=True)
def test_real_repo_paths_do_not_cross_fence(launch_env, monkeypatch, status, legacy):
    ctx, plugin, calls, _ = launch_env
    first = f"id:{REPO}::{ROOT}/old"
    second = f"id:{REPO}::{ROOT}/review-280-a66d773"
    monkeypatch.setattr(plugin, "resolved_worktree", lambda _: (first, f"{ROOT}/old"))
    start(launch_env, "old")
    row = AgentLaunch.objects.get()
    if legacy:
        row.evidence = {**row.evidence, "workspace_identity": f"id:{REPO}"}
    if status == "cancelled":
        row.worker.status = WorkerStatus.CANCELLED
        row.worker.save(update_fields=["status"])
    else:
        row.worker = None
        row.status = "recovery_needed"
    row.save()
    monkeypatch.setattr(
        plugin, "resolved_worktree", lambda _: (second, f"{ROOT}/review-280-a66d773")
    )
    start(launch_env, "different")
    assert AgentLaunch.objects.count() == 2
    before = len(calls)
    # Both original and normalized aliases still exclude a second launch.
    monkeypatch.setattr(
        plugin, "resolved_worktree", lambda _: (first + "/../old/", f"{ROOT}/old")
    )
    with pytest.raises(ValueError, match="Workspace already has an active"):
        start(launch_env, "same")
    # Failed/cancelled inspection may perform read-only worker-show but no start.
    assert not any(c[:2] == ["orchestration", "worker-start"] for c in calls[before:])


def test_real_composite_identity_and_legacy_comparison():
    from django_ergo.bots.agent_launches import canonical_workspace
    from django_ergo.bots.agent_launches import same_worktree

    first = f"{REPO}::{ROOT}/one"
    assert canonical_workspace(f"id:{first}/../one/") == f"id:{first}"
    assert same_worktree(first, f"id:{first}")
    assert not same_worktree(first, f"id:{REPO}::{ROOT}/two")
    assert not same_worktree(REPO, f"id:{first}")
    assert same_worktree("legacy-opaque", "id:legacy-opaque")
    assert canonical_workspace(f"id:{REPO}::relative") is None


@pytest.mark.django_db(transaction=True)
def test_opaque_legacy_target_matches_its_own_row_despite_path_alias(launch_env):
    from django_ergo.bots.agent_launches import _fence_candidates

    start(launch_env, "legacy")
    row = AgentLaunch.objects.get()
    row.handle = {**row.handle, "worktree": "id:W"}
    row.request["spec"]["workspace"] = "path:/work"
    row.evidence = {**row.evidence, "workspace_identity": "id:W"}
    row.save()
    scope = row.request["scope"]
    assert [r.pk for r in _fence_candidates(scope, "path:/work", "id:W")] == [row.pk]
    # A lossy repo-only legacy id never blocks a different composite worktree.
    other = f"id:W::{ROOT}/elsewhere"
    row.handle = {**row.handle, "worktree": "id:W"}
    row.request["spec"]["workspace"] = f"path:{ROOT}/old"
    row.save()
    assert list(_fence_candidates(scope, f"path:{ROOT}/elsewhere", other)) == []


def test_empty_suffix_legacy_identity_is_opaque_not_a_composite():
    from django_ergo.bots.agent_launches import canonical_workspace
    from django_ergo.bots.agent_launches import same_worktree

    opaque = "id:00000000-0000-0000-0000-000000000000"
    assert canonical_workspace(opaque + "::") == opaque
    assert same_worktree(opaque + "::", opaque)
    assert not same_worktree(opaque + "::", opaque + "::/different")


@pytest.mark.django_db(transaction=True)
def test_empty_suffix_handle_still_uses_recorded_path_alias(launch_env):
    from django_ergo.bots.agent_launches import _fence_candidates
    from django_ergo.bots.agent_launches import same_worktree

    start(launch_env, "empty-suffix")
    row = AgentLaunch.objects.get()
    row.handle = {**row.handle, "worktree": "id:R::"}
    row.request["spec"]["workspace"] = "path:/one"
    row.evidence = {**row.evidence, "workspace_identity": "id:R"}
    row.save()
    scope = row.request["scope"]
    assert [r.pk for r in _fence_candidates(scope, "id:R::/one", "id:R::/one")] == [
        row.pk
    ]
    assert list(_fence_candidates(scope, "id:R::/two", "id:R::/two")) == []
    assert not same_worktree("id:R::", "id:R::/one")
    assert same_worktree("id:R::", "id:R")
