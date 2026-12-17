"""Tests for AGY launch-failure automatic subscription fallback, dispatch-health demotion, and launch_audit."""

from __future__ import annotations

import json
import time
from io import StringIO

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.management import call_command

from django_ergo.bots import agent_launches
from django_ergo.bots import pools
from django_ergo.bots import routing
from django_ergo.bots.launch_audit import audit
from django_ergo.bots.launch_audit import project_launch
from django_ergo.bots.providers import Providers
from django_ergo.bots.routing import AGY_DISPATCH_DEMOTION_SECONDS
from django_ergo.bots.routing import AGY_DISPATCH_FAILURE_THRESHOLD
from django_ergo.bots.routing import AGY_DISPATCH_FAILURE_WINDOW_SECONDS
from django_ergo.bots.routing import agy_dispatch_health
from django_ergo.bots.routing import record_usage_windows
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.models import AgentLaunch
from django_ergo.conversation.models import ProviderUsage
from django_ergo.conversation.models import UsageSync
from django_ergo.conversation.models import Worker
from tests.test_bot_plugins import orca_bot
from tests.test_bot_workers import workers  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


class _FakeOrcaRuntime:
    def __init__(self):
        self.calls = []
        self.stored_tasks = {}
        self.agy_fail = True
        self.agy_error = (
            "agy never showed its input box after 90s; no task was sent "
            "(screen: Antigravity CLI 1.5.32)"
        )
        self.dispatch_count = 0
        self.dispatch_show_override = None
        self.before_worker_start = None

    def start_agy(self, worktree, title, model="", effort=""):
        self.calls.append(["_agy_start", worktree, model, effort])
        if self.agy_fail:
            raise ValueError(self.agy_error)
        return "term_agy_ready"

    def stop_agy(self, handle):
        self.calls.append(["_agy_stop", handle])

    def cli(self, args):
        self.calls.append(args)
        cmd = tuple(args[:2])
        result = None
        if cmd == ("worktree", "show"):
            result = {"worktree": {"id": "repo::/work", "path": "/work"}}
        elif cmd == ("orchestration", "task-create"):
            task_id = f"task_{len(self.stored_tasks) + 1}"
            self.stored_tasks[task_id] = {
                "id": task_id,
                "run_id": "run_1",
                "status": "ready",
                "spec": args[args.index("--spec") + 1],
                "result": None,
                "completed_at": None,
            }
            result = {"taskId": task_id}
        elif cmd == ("orchestration", "task-list"):
            result = {"tasks": list(self.stored_tasks.values())}
        elif cmd == ("orchestration", "dispatch-show"):
            result = (
                self.dispatch_show_override
                if self.dispatch_show_override is not None
                else {"dispatch": None}
            )
        elif cmd == ("orchestration", "worker-list"):
            result = {"workers": []}
        elif cmd == ("orchestration", "worker-start"):
            if self.before_worker_start is not None:
                self.before_worker_start(args)
            self.dispatch_count += 1
            result = {"dispatchId": f"ctx_{self.dispatch_count}"}
        if result is None:
            raise AssertionError(args)
        return result


def _setup_env(  # noqa: PLR0913
    tmp_path,
    monkeypatch,
    *,
    now: float | None = None,
    usage_by_provider: dict | None = None,
    extra_providers: dict | None = None,
    medium_candidates: list[dict] | None = None,
    pools_cfg: dict | None = None,
):
    bot, _, plugin = orca_bot(tmp_path)
    clock = time.time() if now is None else now
    monkeypatch.setattr(routing.time, "time", lambda: clock)
    monkeypatch.setattr("django_ergo.bots.providers.agy_installed", lambda: True)
    monkeypatch.setattr("django_ergo.bots.routing.coding_login_error", lambda _: "")
    providers_dict = {
        "chatgpt": {
            "type": "openai",
            "transport": "cli",
            "models": ["gpt-5.3-codex"],
        },
        "claude": {
            "type": "claude",
            "transport": "cli",
            "models": ["claude-sonnet-5-5"],
        },
        "google-ai": {"type": "antigravity", "transport": "cli"},
        **(extra_providers or {}),
    }
    agents_medium = (
        medium_candidates
        if medium_candidates is not None
        else [
            {"agent": "codex", "model": "gpt-5.3-codex", "provider": "chatgpt"},
            {"agent": "claude", "model": "claude-sonnet-5-5", "provider": "claude"},
            {
                "agent": "antigravity",
                "model": "antigravity/gemini-4-hydrogen-high",
                "provider": "google-ai",
            },
        ]
    )
    raw = {
        "providers": providers_dict,
        "agents": {"medium": agents_medium},
    }
    if pools_cfg is not None:
        raw["pools"] = pools_cfg
    configured = Providers.from_dict(raw)
    monkeypatch.setattr(type(bot), "providers", property(lambda _self: configured))

    # Default pace: google-ai is least used (wins initial auto-tier selection),
    # claude is next best, chatgpt is ahead/more used.
    default_usage = {
        "google-ai": {
            "weekly": {
                "used": 10,
                "observed_at": clock,
                "resets_at": clock + 86400,
                "period_seconds": routing.WEEK_SECONDS,
            },
            "five_hour": {
                "used": 0,
                "observed_at": clock,
                "resets_at": clock + 9000,
                "period_seconds": 18000,
            },
        },
        "claude": {
            "weekly": {
                "used": 30,
                "observed_at": clock,
                "resets_at": clock + 86400,
                "period_seconds": routing.WEEK_SECONDS,
            },
            "five_hour": {
                "used": 10,
                "observed_at": clock,
                "resets_at": clock + 9000,
                "period_seconds": 18000,
            },
        },
        "chatgpt": {
            "weekly": {
                "used": 70,
                "observed_at": clock,
                "resets_at": clock + 86400,
                "period_seconds": routing.WEEK_SECONDS,
            },
            "five_hour": {
                "used": 10,
                "observed_at": clock,
                "resets_at": clock + 9000,
                "period_seconds": 18000,
            },
        },
    }
    for name, windows in (usage_by_provider or default_usage).items():
        record_usage_windows(name, windows)
    UsageSync.objects.update_or_create(
        pk=1, defaults={"accounts": {"antigravity": {"fetched_at": clock}}}
    )
    plugin.manager.agents = ("codex", "claude", "omp", "antigravity")
    user = get_user_model().objects.create(
        username=f"fallback-owner-{UserCounter.next()}"
    )
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    monkeypatch.setattr(
        plugin, "resolved_worktree", lambda _: ("id:repo::/work", "/work")
    )
    monkeypatch.setattr(plugin, "seed_agy_trust", lambda *_: None)
    monkeypatch.setattr(plugin, "seed_claude_trust", lambda *_: None)
    monkeypatch.setattr(plugin, "mailbox", lambda *_: ("term_mail", "run_1"))
    fake = _FakeOrcaRuntime()
    monkeypatch.setattr(plugin, "start_agy_terminal", fake.start_agy)
    monkeypatch.setattr(plugin, "stop_agy_terminal", fake.stop_agy)
    monkeypatch.setattr(plugin, "cli_json", fake.cli)
    return ctx, plugin, fake, clock


class UserCounter:
    _n = 0

    @classmethod
    def next(cls) -> int:
        cls._n += 1
        return cls._n


def test_auto_tier_agy_readiness_failure_falls_back_in_same_journal(
    tmp_path,
    monkeypatch,
    workers,  # noqa: F811
):
    ctx, plugin, fake, _ = _setup_env(tmp_path, monkeypatch)
    result = plugin.start_worker(
        ctx,
        "Fix routing bug",
        "path:/work",
        tier="medium",
        launch_key="auto-fallback-1",
    )
    assert result["orca"]["task"] == "task_1"
    assert result["orca"]["dispatch"] == "ctx_1"
    assert AgentLaunch.objects.count() == 1
    assert Worker.objects.count() == 1
    assert sum(c[:2] == ["orchestration", "task-create"] for c in fake.calls) == 1
    ws_calls = [c for c in fake.calls if c[:2] == ["orchestration", "worker-start"]]
    assert len(ws_calls) == 1
    assert ws_calls[0][ws_calls[0].index("--agent") + 1] == "claude"

    intent = AgentLaunch.objects.get(key="auto-fallback-1")
    assert intent.status == "watching"
    assert intent.evidence["attempt_seq"] == 2
    assert len(intent.evidence["terminated_attempts"]) == 1
    assert intent.evidence["terminated_attempts"][0]["phase"] == "agy_starting"
    assert "agy_terminal" not in intent.handle

    worker = Worker.objects.get(pk=intent.worker_id)
    receipt = worker.state["dispatch_receipt"]
    assert receipt["billing_mode"] == "subscription"
    assert receipt["selected"]["agent"] == "claude"
    assert receipt["selected"]["model"] == "claude-sonnet-5-5"

    fb = receipt["provider_fallback"]
    assert fb["kind"] == "agy_starting_auto_fallback"
    assert fb["billing_mode"] == "subscription"
    assert fb["excluded_route"]["agent"] == "antigravity"
    assert fb["excluded_route"]["provider"] == "google-ai"
    assert "agy_starting" in fb["reason"]
    assert fb["original_failure"]["phase"] == "agy_starting"
    assert "agy never showed its input box" in fb["original_failure"]["message"]
    assert fb["fallback_selection"]["agent"] == "claude"
    assert fb["fallback_selection"]["provider"] == "claude"
    assert receipt["selection"]["excluded_routes"] == [
        {"agent": "antigravity", "reason": "agy_starting readiness failure"}
    ]
    agy_cand = next(
        c for c in receipt["selection"]["candidates"] if c["agent"] == "antigravity"
    )
    assert "excluded" in agy_cand["guard"]


def test_explicit_agy_pin_does_not_fall_back(
    tmp_path,
    monkeypatch,
    workers,  # noqa: F811
):
    ctx, plugin, fake, _ = _setup_env(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="agy never showed its input box"):
        plugin.start_worker(
            ctx,
            "Explicit agy pin",
            "path:/work",
            agent="antigravity",
            model="antigravity/gemini-4-hydrogen-high",
            launch_key="explicit-agy-1",
        )
    assert fake.dispatch_count == 0
    assert Worker.objects.count() == 0
    intent = AgentLaunch.objects.get(key="explicit-agy-1")
    assert intent.status == "recovery_needed"
    assert intent.evidence["phase"] == "agy_starting"
    assert not intent.evidence.get("provider_fallbacks")


def test_no_eligible_subscription_candidate_refuses_and_never_uses_paid(
    tmp_path,
    monkeypatch,
    workers,  # noqa: F811
):
    monkeypatch.setenv("TEST_OPENAI_API_KEY", "not-a-secret")
    now = time.time()
    # Claude exhausted, chatgpt ahead of pace, openai_api metered (never allowed),
    # fireworks not a coding subscription.
    ctx, plugin, fake, _ = _setup_env(
        tmp_path,
        monkeypatch,
        now=now,
        extra_providers={
            "openai_api": {
                "type": "openai",
                "transport": "api",
                "billing": "metered",
                "api_key_env": "TEST_OPENAI_API_KEY",
                "models": ["gpt-6-luna"],
            },
        },
        medium_candidates=[
            {
                "agent": "antigravity",
                "model": "antigravity/gemini-4-hydrogen-high",
                "provider": "google-ai",
            },
            {"agent": "claude", "model": "claude-sonnet-5-5", "provider": "claude"},
            {"agent": "codex", "model": "gpt-5.3-codex", "provider": "chatgpt"},
        ],
        usage_by_provider={
            "google-ai": {
                "weekly": {
                    "used": 10,
                    "observed_at": now,
                    "resets_at": now + 86400,
                    "period_seconds": routing.WEEK_SECONDS,
                },
                "five_hour": {
                    "used": 0,
                    "observed_at": now,
                    "resets_at": now + 9000,
                    "period_seconds": 18000,
                },
            },
            "claude": {
                "weekly": {
                    "used": 100,
                    "observed_at": now,
                    "resets_at": now + 86400,
                    "period_seconds": routing.WEEK_SECONDS,
                },
            },
            "chatgpt": {
                "weekly": {
                    "used": 100,
                    "observed_at": now,
                    "resets_at": now + 86400,
                    "period_seconds": routing.WEEK_SECONDS,
                },
            },
        },
    )
    with pytest.raises(ValueError, match="automatic subscription fallback refused"):
        plugin.start_worker(
            ctx,
            "No fallback left",
            "path:/work",
            tier="medium",
            launch_key="no-sub-fallback",
        )
    assert fake.dispatch_count == 0
    assert Worker.objects.count() == 0
    intent = AgentLaunch.objects.get(key="no-sub-fallback")
    assert intent.status == "recovery_needed"
    assert intent.evidence.get("auto_fallback_refusal")
    assert not intent.evidence.get("provider_fallbacks")


def _advance_windows(clock: float) -> None:
    for name in ("google-ai", "claude", "chatgpt"):
        row = ProviderUsage.objects.get(provider=name)
        for window_name, w in row.windows.items():
            w["observed_at"] = clock
            w["resets_at"] = clock + (9000 if window_name == "five_hour" else 86400)
        row.save()
    UsageSync.objects.filter(pk=1).update(
        accounts={"antigravity": {"fetched_at": clock}}
    )


def test_agy_dispatch_health_demotion_window_applies_and_expires(
    tmp_path,
    monkeypatch,
    workers,  # noqa: F811
):
    base_now = 1_800_000_000.0
    clock = [base_now]
    ctx, plugin, fake, _ = _setup_env(tmp_path, monkeypatch, now=base_now)
    for mod in (routing, agent_launches, pools):
        monkeypatch.setattr(mod.time, "time", lambda: clock[0])
    assert AGY_DISPATCH_FAILURE_THRESHOLD == 2
    assert AGY_DISPATCH_FAILURE_WINDOW_SECONDS == 1800
    assert AGY_DISPATCH_DEMOTION_SECONDS == 1800

    # 1 agy_starting failure: NOT yet demoted.
    fake.agy_fail = True
    res1 = plugin.start_worker(
        ctx, "First failure", "path:/work", tier="medium", launch_key="health-1"
    )
    assert Worker.objects.get(pk=res1["id"]).state["agent"] == "claude"
    h1 = agy_dispatch_health(now=base_now + 60)
    assert not h1["demoted"]
    assert h1["failure_count"] == 1

    # Complete first worker so workspace fence releases, then trigger 2nd failure 10m later.
    Worker.objects.filter(pk=res1["id"]).update(status="completed")
    clock[0] = base_now + 600
    _advance_windows(clock[0])

    res2 = plugin.start_worker(
        ctx, "Second failure", "path:/work", tier="medium", launch_key="health-2"
    )
    assert Worker.objects.get(pk=res2["id"]).state["agent"] == "claude"
    Worker.objects.filter(pk=res2["id"]).update(status="completed")

    # Within 30m after t2: antigravity IS demoted, even though google-ai has best pace!
    clock[0] = base_now + 600 + 900
    _advance_windows(clock[0])
    fake.agy_fail = False
    calls_before = len(fake.calls)
    res3 = plugin.start_worker(
        ctx, "Demoted run", "path:/work", tier="medium", launch_key="health-3"
    )
    # Chose claude directly WITHOUT even touching start_agy_terminal!
    w3 = Worker.objects.get(pk=res3["id"])
    assert w3.state["agent"] == "claude"
    assert not any(c[0] == "_agy_start" for c in fake.calls[calls_before:])
    sel3 = w3.state["dispatch_receipt"]["selection"]
    assert sel3["dispatch_health"]["antigravity"]["demoted"] is True
    assert sel3["dispatch_health"]["antigravity"]["applied"] is True
    assert "demoted" in sel3["explanation"]
    assert "demoted" in sel3["reason"]
    Worker.objects.filter(pk=res3["id"]).update(status="completed")

    # After 30m past t2: demotion EXPIRES and antigravity wins by pace again!
    clock[0] = base_now + 600 + AGY_DISPATCH_DEMOTION_SECONDS
    _advance_windows(clock[0])
    assert not agy_dispatch_health(now=clock[0])["demoted"]
    res4 = plugin.start_worker(
        ctx, "Recovered health run", "path:/work", tier="medium", launch_key="health-4"
    )
    assert Worker.objects.get(pk=res4["id"]).state["agent"] == "antigravity"


def test_health_never_admits_ineligible_candidates(
    tmp_path,
    monkeypatch,
    workers,  # noqa: F811
):
    now = 1_800_000_000.0
    ctx, plugin, fake, _ = _setup_env(tmp_path, monkeypatch, now=now)
    # Record 2 agy_starting failures so demotion is active, and expire google-ai usage.
    AgentLaunch.objects.create(
        session=ctx.session,
        bot_name=ctx.bot.name,
        key="seed-fail",
        request={},
        spec_hash="a" * 64,
        status="recovery_needed",
        evidence={
            "phase": "agy_starting",
            "terminated_attempts": [
                {"phase": "agy_starting", "terminated_at": now - 120},
                {"phase": "agy_starting", "terminated_at": now - 60},
            ],
        },
    )
    # Mark claude & chatgpt exhausted and google-ai stale: health must NOT admit any of them.
    for name in ("claude", "chatgpt", "google-ai"):
        row = ProviderUsage.objects.get(provider=name)
        for w in row.windows.values():
            w["used"] = 100
        row.save()
    with pytest.raises(ValueError, match="No safe subscription"):
        routing.pick_agent(ctx.bot.providers, "medium", plugin.manager.agents)


def test_fence_and_dedup_hold_with_no_second_dispatch(
    tmp_path,
    monkeypatch,
    workers,  # noqa: F811
):
    ctx, plugin, fake, _ = _setup_env(tmp_path, monkeypatch)
    # Force dispatch-show to report an existing dispatch during pre-dispatch verify.
    fake.dispatch_show_override = {"dispatch": {"id": "ctx_existing"}}
    with pytest.raises(ValueError, match="already has Orca dispatch"):
        plugin.start_worker(
            ctx,
            "Blocked fallback",
            "path:/work",
            tier="medium",
            launch_key="fenced-fallback",
        )
    assert fake.dispatch_count == 0
    assert Worker.objects.count() == 0

    # Clear override and do a clean fallback launch on a second worktree; verify
    # same-key replay deduplicates and distinct key on same workspace is fenced.
    fake.dispatch_show_override = None
    monkeypatch.setattr(
        plugin, "resolved_worktree", lambda _: ("id:repo::/work2", "/work2")
    )
    monkeypatch.setattr(
        fake,
        "cli",
        fake.cli,
    )
    orig_cli = fake.cli
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"worktree": {"id": "repo::/work2", "path": "/work2"}}
        if args[:2] == ["worktree", "show"]
        else orig_cli(args),
    )
    first = plugin.start_worker(
        ctx,
        "Clean fallback",
        "path:/work2",
        tier="medium",
        launch_key="dedup-fallback",
    )
    before = list(fake.calls)
    replay = plugin.start_worker(
        ctx,
        "Clean fallback",
        "path:/work2",
        tier="medium",
        launch_key="dedup-fallback",
    )
    assert replay["id"] == first["id"]
    assert fake.calls == before
    assert fake.dispatch_count == 1
    assert Worker.objects.count() == 1
    with pytest.raises(ValueError, match="Workspace already has an active"):
        plugin.start_worker(
            ctx,
            "Competing start",
            "path:/work2",
            tier="medium",
            launch_key="competing-key",
        )
    assert fake.dispatch_count == 1


def test_launch_audit_counts_fallback_once_and_separates_refusals(
    tmp_path,
    monkeypatch,
    workers,  # noqa: F811
):
    now = 1_800_000_000.0
    ctx, plugin, fake, _ = _setup_env(tmp_path, monkeypatch, now=now)
    res = plugin.start_worker(
        ctx,
        "PRIVATE_AUDIT_BRIEF",
        "path:/work",
        tier="medium",
        launch_key="audit-fb-1",
    )
    row = AgentLaunch.objects.get(key="audit-fb-1")
    projected = project_launch(row)
    assert projected["attempt_seq"] == 2
    assert len(projected["terminated_attempts"]) == 1
    assert projected["terminated_attempts"][0]["phase"] == "agy_starting"
    assert projected["provider_fallback"]["kind"] == "agy_starting_auto_fallback"
    assert len(projected["provider_fallbacks"]) == 1
    assert "PRIVATE_AUDIT_BRIEF" not in json.dumps(projected)

    # Deduplicated audit counts 1 admitted launch, 1 fallback, 1 terminated attempt, 0 refusals.
    summary = audit([projected, projected])
    assert summary["observed"] == 1
    assert summary["refused"] == 0
    assert summary["terminated_attempts"] == 1
    assert summary["fallbacks"] == 1
    assert summary["fallback_launches"] == 1
    assert summary["violations"] == 0

    # Complete first worker, then exhaust remaining subscriptions so fallback refuses.
    Worker.objects.filter(pk=res["id"]).update(status="completed")
    for name in ("claude", "chatgpt"):
        usage_row = ProviderUsage.objects.get(provider=name)
        for w in usage_row.windows.values():
            w["used"] = 100
        usage_row.save()
    with pytest.raises(ValueError, match="automatic subscription fallback refused"):
        plugin.start_worker(
            ctx,
            "PRIVATE_REFUSED_BRIEF",
            "path:/work",
            tier="medium",
            launch_key="audit-refused-1",
        )

    out = StringIO()
    call_command(
        "audit_agent_launches",
        since="2020-01-01T00:00:00Z",
        session=str(row.session_id),
        bot=row.bot_name,
        stdout=out,
    )
    exported = json.loads(out.getvalue())
    assert "PRIVATE_AUDIT_BRIEF" not in out.getvalue()
    assert "PRIVATE_REFUSED_BRIEF" not in out.getvalue()
    assert exported["observed"] == 1
    assert exported["refused"] == 1
    assert exported["terminated_attempts"] == 2
    assert exported["fallbacks"] == 1
    assert exported["fallback_launches"] == 1


def test_pool_mode_auto_tier_agy_fallback_and_health_demotion(
    tmp_path,
    monkeypatch,
    workers,  # noqa: F811
):
    base_now = 1_800_000_000.0
    monkeypatch.setattr(
        "django_ergo.conversation.engines.claude_code.claude_installed",
        lambda *_args: True,
    )
    monkeypatch.setattr(
        "django_ergo.conversation.engines.codex_cli.codex_installed",
        lambda *_args: True,
    )
    ctx, plugin, fake, _ = _setup_env(
        tmp_path,
        monkeypatch,
        now=base_now,
        pools_cfg=[
            {
                "name": "sub",
                "label": "Subscription",
                "routes": ["claude", "chatgpt", "google-ai"],
            }
        ],
    )
    for mod in (routing, agent_launches, pools):
        monkeypatch.setattr(mod.time, "time", lambda: base_now)
    res1 = plugin.start_worker(
        ctx, "Pool fallback 1", "path:/work", tier="medium", launch_key="pool-fb-1"
    )
    assert Worker.objects.get(pk=res1["id"]).state["agent"] == "claude"
    Worker.objects.filter(pk=res1["id"]).update(status="completed")

    res2 = plugin.start_worker(
        ctx, "Pool fallback 2", "path:/work", tier="medium", launch_key="pool-fb-2"
    )
    assert Worker.objects.get(pk=res2["id"]).state["agent"] == "claude"
    Worker.objects.filter(pk=res2["id"]).update(status="completed")

    # Now 2 agy_starting failures exist -> pool mode demotes antigravity directly.
    fake.agy_fail = False
    calls_before = len(fake.calls)
    res3 = plugin.start_worker(
        ctx, "Pool demoted", "path:/work", tier="medium", launch_key="pool-demoted-3"
    )
    w3 = Worker.objects.get(pk=res3["id"])
    assert w3.state["agent"] == "claude"
    assert not any(c[0] == "_agy_start" for c in fake.calls[calls_before:])
    sel3 = w3.state["dispatch_receipt"]["selection"]
    assert sel3["dispatch_health"]["antigravity"]["demoted"] is True
    assert sel3["dispatch_health"]["antigravity"]["applied"] is True
    assert "demoted" in sel3["reason"]


def test_same_journal_double_failure_demotes_while_spaced_failures_do_not(
    tmp_path,
    monkeypatch,
    workers,  # noqa: F811
):
    base_now = 1_800_000_000.0
    ctx, _, _, _ = _setup_env(tmp_path, monkeypatch, now=base_now)

    # 2 failures > 30m apart: NOT demoted.
    j_spaced = AgentLaunch.objects.create(
        session=ctx.session,
        bot_name=ctx.bot.name,
        key="spaced-fail",
        request={},
        spec_hash="b" * 64,
        status="recovery_needed",
        evidence={
            "phase": "agy_starting",
            "terminated_attempts": [
                {
                    "phase": "agy_starting",
                    "terminated_at": base_now
                    - AGY_DISPATCH_FAILURE_WINDOW_SECONDS
                    - 120,
                },
                {"phase": "agy_starting", "terminated_at": base_now - 60},
            ],
        },
    )
    assert not agy_dispatch_health(now=base_now)["demoted"]

    # 2 failures inside 1 journal within 30m (e.g. 277eebd3 failing twice): demoted!
    j_spaced.evidence["terminated_attempts"] = [
        {"phase": "agy_starting", "terminated_at": base_now - 600},
        {"phase": "agy_starting", "terminated_at": base_now - 60},
    ]
    j_spaced.save(update_fields=["evidence", "updated_at"])
    health = agy_dispatch_health(now=base_now)
    assert health["demoted"] is True
    assert health["recent_failure_count"] == 2
    assert not agy_dispatch_health(now=base_now - 60 + AGY_DISPATCH_DEMOTION_SECONDS)[
        "demoted"
    ]


def test_pool_mode_refuses_metered_fallback_when_no_subscription_left(
    tmp_path,
    monkeypatch,
    workers,  # noqa: F811
):
    monkeypatch.setenv("TEST_OPENAI_API_KEY", "not-a-secret")
    now = 1_800_000_000.0
    monkeypatch.setattr(
        "django_ergo.conversation.engines.codex_cli.codex_installed",
        lambda *_args: True,
    )
    ctx, plugin, fake, _ = _setup_env(
        tmp_path,
        monkeypatch,
        now=now,
        extra_providers={
            "openai_api": {
                "type": "openai",
                "transport": "api",
                "billing": "metered",
                "api_key_env": "TEST_OPENAI_API_KEY",
                "models": [
                    {"name": "gpt-6-luna", "price": {"input": 1, "output": 2}},
                ],
            }
        },
        medium_candidates=[
            {
                "agent": "antigravity",
                "model": "antigravity/gemini-4-hydrogen-high",
                "provider": "google-ai",
            },
        ],
        pools_cfg=[
            {
                "name": "sub",
                "label": "Subscription",
                "routes": ["google-ai"],
                "rollover_out": True,
            },
            {
                "name": "paid",
                "label": "Paid",
                "routes": ["openai_api"],
                "allow_auto_entry": True,
                "owner": "fallback-owner",
                "per_launch_usd": 5,
                "budget_usd": 20,
                "expires": "2030-01-01",
                "tiers": {"medium": ["openai_api/gpt-6-luna"]},
            },
        ],
    )
    for mod in (routing, agent_launches, pools):
        monkeypatch.setattr(mod.time, "time", lambda: now)
    with pytest.raises(ValueError, match="automatic subscription fallback refused"):
        plugin.start_worker(
            ctx,
            "Never pay on agy failure",
            "path:/work",
            tier="medium",
            launch_key="pool-never-paid",
        )
    assert fake.dispatch_count == 0
    assert Worker.objects.count() == 0
