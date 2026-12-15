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
from tests.test_agent_launches import launch_env  # noqa: F401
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
    elif change == "capability":
        spec = replace(spec, tier="large")
    elif change == "brief":
        spec = replace(spec, brief="Unrelated task")
    elif change == "settled":
        Worker.objects.filter(pk=first["id"]).update(status="done")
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
    before = list(calls)
    with pytest.raises(ValueError, match="Workspace already has an active"):
        plugin.start_worker(ctx, "Another task", "id:worktree", launch_key="two")
    assert calls == before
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
    before = list(calls)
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
    assert calls == before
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
