"""DB-backed launch failure tests; all Orca effects and scheduling are fakes."""

import json

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model

from django_ergo.bots.tools import ToolContext
from django_ergo.bots.workers import WorkerStarter
from django_ergo.conversation.models import AgentLaunch
from django_ergo.conversation.models import Worker
from django_ergo.conversation.models import WorkerStatus
from django_ergo.plugins.agy_child_path import agy_child_argv
from django_ergo.plugins.agy_child_path import agy_child_command
from django_ergo.plugins.orca import OrcaError
from tests.test_bot_plugins import orca_bot
from tests.test_bot_workers import workers  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def launch_env(tmp_path, monkeypatch, workers):  # noqa: F811
    bot, _, plugin = orca_bot(tmp_path)
    import time

    from django_ergo.bots.providers import Providers
    from django_ergo.bots.routing import record_usage_windows

    configured = Providers.from_dict(
        {
            "providers": {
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
            },
            "agents": {
                "medium": [
                    {"agent": "codex", "model": "gpt-5.3-codex", "provider": "chatgpt"},
                    {
                        "agent": "claude",
                        "model": "claude-sonnet-5-5",
                        "provider": "claude",
                    },
                ]
            },
        }
    )
    monkeypatch.setattr(type(bot), "providers", property(lambda _self: configured))
    for name in ("chatgpt", "claude"):
        record_usage_windows(
            name, {"weekly": {"used": 10, "resets_at": time.time() + 86400}}
        )
    user = get_user_model().objects.create(username="launch-owner")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    monkeypatch.setattr("django_ergo.bots.routing.coding_login_error", lambda _: "")
    monkeypatch.setattr(
        plugin, "resolved_worktree", lambda _: ("id:worktree::/work", "/work")
    )
    monkeypatch.setattr(plugin, "mailbox", lambda *_: ("mailbox", "run"))
    calls = []
    stored = {}

    def cli(args):
        calls.append(args)
        # The journal is visible before even task-create, with full owner/scope.
        intent = AgentLaunch.objects.latest("created_at")
        assert intent.request["owner"] == str(user.pk)
        assert intent.spec_hash
        if args[:2] == ["orchestration", "task-create"]:
            stored["spec"] = args[args.index("--spec") + 1]
            return {"taskId": "task"}
        if args[:2] == ["orchestration", "task-list"]:
            return {"tasks": [{"id": "task", "spec": stored["spec"]}]}
        if args[:2] == ["orchestration", "worker-start"]:
            assert intent.handle["task"] == "task"
            return {"dispatchId": f"dispatch-{len(calls)}"}
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    return ctx, plugin, calls, stored


def start(env, key="request-1", brief="Fix one thing", **kwargs):
    ctx, plugin, _, _ = env
    return plugin.start_worker(ctx, brief, "path:/work", launch_key=key, **kwargs)


def test_registration_failure_retains_original_and_recovers_once(
    launch_env, monkeypatch
):
    original = WorkerStarter.start

    def broken(*args, **kwargs):
        msg = "registration unavailable"
        raise RuntimeError(msg)

    monkeypatch.setattr(WorkerStarter, "start", broken)
    with pytest.raises(ValueError, match="registration unavailable"):
        start(launch_env)
    intent = AgentLaunch.objects.get()
    assert intent.status == "recovery_needed"
    assert intent.handle["dispatch"]
    assert intent.handle["task"] == "task"
    assert intent.worker_id is None
    calls_before = list(launch_env[2])
    monkeypatch.setattr(WorkerStarter, "start", original)
    first = start(launch_env)
    second = start(launch_env)
    assert first["id"] == second["id"]
    assert Worker.objects.count() == 1
    assert launch_env[2] == calls_before
    assert Worker.objects.get().args["handle"]["dispatch"] == intent.handle["dispatch"]


def test_uncertain_response_blocks_same_key_without_relaunch(launch_env, monkeypatch):
    ctx, plugin, calls, _ = launch_env
    original = plugin.cli_json

    def uncertain(args):
        if args[:2] == ["orchestration", "worker-start"]:
            calls.append(args)
            msg = "closed connection after potential launch"
            raise OrcaError(msg)
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", uncertain)
    with pytest.raises(ValueError, match="requires recovery"):
        start(launch_env)
    intent = AgentLaunch.objects.get()
    assert intent.status == "recovery_needed"
    assert intent.handle["task"] == "task"
    assert "dispatch" not in intent.handle
    before = list(calls)
    with pytest.raises(ValueError, match="Do not issue a replacement start"):
        start(launch_env)
    assert calls == before
    assert Worker.objects.count() == 0
    # A process death before it can mark recovery_needed stays fenced too.
    intent.status = "launching"
    intent.save()
    with pytest.raises(ValueError, match="requires recovery"):
        start(launch_env)
    assert calls == before


def test_distinct_keys_cannot_duplicate_an_active_workspace_writer(launch_env):
    start(launch_env, "one")
    before = len(launch_env[2])
    with pytest.raises(ValueError, match="Workspace already has an active"):
        start(launch_env, "two")
    assert not any(
        c[:2] in (["orchestration", "task-create"], ["orchestration", "worker-start"])
        for c in launch_env[2][before:]
    )
    assert AgentLaunch.objects.count() == 1
    assert Worker.objects.count() == 1


@pytest.mark.parametrize("change", [{"brief": "Changed scope"}, {"model": "other"}])
def test_changed_spec_same_key_rejected_before_effect(launch_env, change):
    start(launch_env)
    before = list(launch_env[2])
    with pytest.raises(ValueError, match="different spec or authorization scope"):
        start(launch_env, **change)
    assert launch_env[2] == before


def test_scope_change_cannot_recover_under_broader_configuration(launch_env):
    start(launch_env)
    launch_env[1].scoped_repositories = {"new-scope": "repo"}
    with pytest.raises(ValueError, match="authorization scope"):
        start(launch_env)


def test_full_sentinel_and_oversize_before_external_effect(launch_env):
    brief = "long requirement\n" * 2000 + "ACCEPTANCE_SENTINEL"
    start(launch_env, brief=brief)
    assert launch_env[3]["spec"].startswith(brief + "\n\n")
    assert AgentLaunch.objects.get().request["spec"]["brief"] == brief
    Worker.objects.update(status=WorkerStatus.COMPLETED)
    before = list(launch_env[2])
    with pytest.raises(ValueError, match="65536-byte"):
        start(launch_env, "oversize", brief="é" * 40000)
    assert launch_env[2] == before


@pytest.mark.parametrize("fallback", [True, False])
def test_task_list_versions_fail_closed_on_missing_page(
    launch_env, monkeypatch, fallback
):
    _, plugin, calls, _ = launch_env
    original = plugin.cli_json

    def paged(args):
        if args[:2] == ["orchestration", "task-list"]:
            calls.append(args)
            if fallback and "--full" in args:
                msg = "Unknown flag --full"
                raise OrcaError(msg)
            return {"tasks": [], "nextCursor": "another-page"}
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", paged)
    with pytest.raises(ValueError, match="could not be verified"):
        start(launch_env)
    assert not any(args[:2] == ["orchestration", "worker-start"] for args in calls)
    listings = [args for args in calls if args[:2] == ["orchestration", "task-list"]]
    assert len(listings) == (2 if fallback else 1)


def test_old_task_list_full_rows_succeed(launch_env, monkeypatch):
    _, plugin, _, _ = launch_env
    original = plugin.cli_json

    def old(args):
        if args[:2] == ["orchestration", "task-list"] and "--full" in args:
            msg = "Unknown flag --full"
            raise OrcaError(msg)
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", old)
    assert start(launch_env)["orca"]["dispatch"]


def test_known_identity_in_failed_cli_response_is_recoverable(launch_env, monkeypatch):
    import subprocess

    _, plugin, _, _ = launch_env
    original = plugin.cli_json

    def failed_start(args):
        if args[:2] == ["orchestration", "worker-start"]:
            # Exercise real CLI envelope decoding, including structured identity.
            return type(plugin).cli_json(plugin, args)
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", failed_start)
    body = {
        "ok": False,
        "result": {
            "dispatchId": "original-dispatch",
            "nativeUsageIdentity": {"sessionId": "native-original"},
        },
        "error": {"code": "registration_failed", "message": "lost registration"},
    }
    monkeypatch.setattr(
        "django_ergo.plugins.orca.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            [], 1, stdout=json.dumps(body), stderr=""
        ),
    )
    with pytest.raises(ValueError, match="requires recovery"):
        start(launch_env)
    intent = AgentLaunch.objects.get()
    assert intent.handle["dispatch"] == "original-dispatch"
    assert intent.handle["nativeUsageIdentity"] == {"sessionId": "native-original"}
    recovered = start(launch_env)
    assert recovered["orca"]["dispatch"] == "original-dispatch"
    assert Worker.objects.count() == 1


def test_postcommit_registration_error_keeps_linked_watcher(launch_env, monkeypatch):
    from django_ergo.bots import workers as worker_module

    def fail_notify(worker):
        msg = "notification failed after commit"
        raise RuntimeError(msg)

    monkeypatch.setattr(worker_module, "_notify", fail_notify)
    with pytest.raises(ValueError, match="notification failed"):
        start(launch_env)
    intent = AgentLaunch.objects.get()
    assert intent.worker_id
    before = list(launch_env[2])
    assert start(launch_env)["id"] == str(intent.worker_id)
    assert Worker.objects.count() == 1
    assert launch_env[2] == before


def test_retry_during_inflight_launch_does_not_start_again(launch_env, monkeypatch):
    _, plugin, _, _ = launch_env
    original = plugin.cli_json
    retried = []

    def inflight(args):
        if args[:2] == ["orchestration", "worker-start"]:
            with pytest.raises(ValueError, match="requires recovery"):
                start(launch_env)
            retried.append(True)
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", inflight)
    start(launch_env)
    assert retried == [True]
    assert AgentLaunch.objects.count() == 1
    assert Worker.objects.count() == 1


def test_missing_dispatch_receipt_stays_blocked(launch_env, monkeypatch):
    _, plugin, calls, _ = launch_env
    original = plugin.cli_json

    def missing(args):
        if args[:2] == ["orchestration", "worker-start"]:
            calls.append(args)
            return {}
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", missing)
    with pytest.raises(ValueError, match="no dispatch id"):
        start(launch_env)
    before = list(calls)
    with pytest.raises(ValueError, match="Do not issue a replacement start"):
        start(launch_env)
    assert calls == before


def test_recovery_revalidates_original_authenticated_authority(launch_env, monkeypatch):
    from django_ergo.conversation.models import SessionMessage

    ctx, _, calls, _ = launch_env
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
    original = WorkerStarter.start

    def broken(*args, **kwargs):
        msg = "registration failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(WorkerStarter, "start", broken)
    with pytest.raises(ValueError, match="registration failed"):
        start(launch_env, authority_message_id=str(message.pk))
    intent = AgentLaunch.objects.get()
    assert intent.request["authority"]["message_id"] == str(message.pk)
    assert intent.handle["authority"] == intent.request["authority"]
    before = list(calls)
    monkeypatch.setattr(WorkerStarter, "start", original)
    message.provenance = {"forwarded": True}
    message.save()
    with pytest.raises(ValueError, match="authenticated user message"):
        start(launch_env, authority_message_id=str(message.pk))
    assert not Worker.objects.exists()
    assert calls == before
    message.provenance = {}
    message.save()
    assert (
        start(launch_env, authority_message_id=str(message.pk))["orca"]["dispatch"]
        == intent.handle["dispatch"]
    )
    assert calls == before


def test_other_user_context_cannot_recover_launch(launch_env):
    start(launch_env)
    launch_env[0].user = get_user_model().objects.create(username="different-owner")
    before = list(launch_env[2])
    with pytest.raises(ValueError, match="owner context"):
        start(launch_env)
    assert launch_env[2] == before


def test_authority_overhead_is_sized_before_scoped_worktree_effect(launch_env):
    from django_ergo.bots.agents import AgentSpec
    from django_ergo.conversation.models import SessionMessage
    from django_ergo.plugins.orca_instructions import CHECKPOINT_GUIDANCE

    ctx, plugin, calls, _ = launch_env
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
    plugin.scoped_repositories = {"demo": "repo"}
    # Fits with checkpoint guidance alone; authority context exceeds the bound.
    brief = "x" * (65536 - len(CHECKPOINT_GUIDANCE.encode()) - 2 - 10)
    with pytest.raises(ValueError, match="65536-byte"):
        plugin.start_agent(
            ctx, AgentSpec(brief, "demo", authority_message_id=str(message.pk))
        )
    assert calls == []


def test_journal_protects_individual_watcher_but_allows_chat_deletion(launch_env):
    from django.db.models.deletion import RestrictedError

    start(launch_env)
    worker = Worker.objects.get()
    with pytest.raises(RestrictedError):
        worker.delete()
    assert Worker.objects.count() == 1
    launch_env[0].session.delete()
    assert not Worker.objects.exists()
    assert not AgentLaunch.objects.exists()


# -- Reconciled pre-dispatch recovery, fencing & subscription fallback -------


class _FakeOrcaPredispatch:
    def __init__(self):
        self.calls = []
        self.state = {
            "tasks": {},
            "dispatch": None,
            "workers": [],
            "agy_fail": True,
            "worker_start_error": None,
            "worker_start_result": None,
            "worker_start_hook": None,
            "worktree_show_override": None,
            "worktree_show_error": None,
            "dispatch_show_override": None,
            "task_list_override": None,
            "worker_list_override": None,
            "start_count": 0,
        }

    def start_agy(self, worktree, title, model="", effort=""):
        self.calls.append(["_agy_start", worktree, title])
        self.state["agy_flags"] = (model, effort)
        if self.state["agy_fail"]:
            msg = "agy never showed its input box after 90s; no task was sent"
            raise ValueError(msg)
        from django_ergo.bots.agent_launches import record_agy_terminal

        record_agy_terminal("term_agy_ready", model, effort)
        return "term_agy_ready"

    def stop_agy(self, handle):
        self.calls.append(["_agy_stop", handle])

    def _worktree_show(self):
        if self.state["worktree_show_error"] is not None:
            raise self.state["worktree_show_error"]
        override = self.state["worktree_show_override"]
        if override is not None:
            return override
        return {"worktree": {"id": "repo::/work", "path": "/work"}}

    def _worker_start(self, args):
        self.state["start_count"] += 1
        if self.state["worker_start_hook"] is not None:
            self.state["worker_start_hook"](args)
        if self.state["worker_start_error"] is not None:
            raise self.state["worker_start_error"]
        task_id = args[args.index("--task") + 1]
        task = self.state["tasks"][task_id]
        if task["status"] != "ready":
            msg = f"Task {task_id} is {task['status']}; only a ready Task can start."
            raise OrcaError(msg, "task_not_startable")
        dispatch_id = f"ctx_{self.state['start_count']}"
        task["status"] = "dispatched"
        self.state["dispatch"] = {"id": dispatch_id, "task_id": task_id}
        self.state["workers"].append({"dispatchId": dispatch_id, "taskId": task_id})
        if self.state["worker_start_result"] is not None:
            return self.state["worker_start_result"]
        return {"dispatchId": dispatch_id, "taskId": task_id}

    def cli(self, args):
        self.calls.append(list(args))
        cmd = tuple(args[:2])
        if cmd == ("worktree", "show"):
            return self._worktree_show()
        if cmd == ("orchestration", "task-create"):
            task_id = f"task_{len(self.state['tasks']) + 1}"
            self.state["tasks"][task_id] = {
                "id": task_id,
                "run_id": args[args.index("--run") + 1],
                "status": "ready",
                "result": None,
                "completed_at": None,
                "spec": args[args.index("--spec") + 1],
            }
            return {"taskId": task_id}
        if cmd == ("orchestration", "task-list"):
            override = self.state["task_list_override"]
            return (
                override
                if override is not None
                else {"tasks": list(self.state["tasks"].values())}
            )
        if cmd == ("orchestration", "dispatch-show"):
            override = self.state["dispatch_show_override"]
            return (
                override
                if override is not None
                else {"dispatch": self.state["dispatch"]}
            )
        if cmd == ("orchestration", "worker-list"):
            override = self.state["worker_list_override"]
            return (
                override
                if override is not None
                else {"workers": list(self.state["workers"])}
            )
        if cmd == ("orchestration", "worker-start"):
            return self._worker_start(args)
        raise AssertionError(args)


@pytest.fixture
def predispatch_env(tmp_path, monkeypatch, workers):  # noqa: F811
    """Fake Orca runtime modeling task state, dispatch-show, worker-list & agy."""
    bot, _, plugin = orca_bot(tmp_path)
    import time

    from django_ergo.bots.providers import Providers
    from django_ergo.bots.routing import record_usage_windows
    from django_ergo.conversation.models import UsageSync

    configured = Providers.from_dict(
        {
            "providers": {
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
            },
            "agents": {
                "medium": [
                    {"agent": "codex", "model": "gpt-5.3-codex", "provider": "chatgpt"},
                    {
                        "agent": "claude",
                        "model": "claude-sonnet-5-5",
                        "provider": "claude",
                    },
                    {
                        "agent": "antigravity",
                        "model": "antigravity/gemini-4-neon-xhigh",
                        "provider": "google-ai",
                    },
                ]
            },
        }
    )
    monkeypatch.setattr(type(bot), "providers", property(lambda _self: configured))
    monkeypatch.setattr("django_ergo.bots.providers.agy_installed", lambda: True)
    now = time.time()
    for name in ("chatgpt", "claude", "google-ai"):
        record_usage_windows(
            name,
            {
                "weekly": {"used": 10, "resets_at": now + 86400},
                "five_hour": {"used": 1, "resets_at": now + 9000},
            },
        )
    UsageSync.objects.create(pk=1, accounts={"antigravity": {"fetched_at": now}})
    plugin.manager.agents = ("codex", "claude", "omp", "antigravity")
    user = get_user_model().objects.create(username="recovery-owner")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    monkeypatch.setattr("django_ergo.bots.routing.coding_login_error", lambda _: "")
    monkeypatch.setattr(plugin, "seed_agy_trust", lambda *_: None)
    monkeypatch.setattr(plugin, "seed_claude_trust", lambda *_: None)
    monkeypatch.setattr(plugin, "mailbox", lambda *_: ("term_mail", "run_1"))
    fake = _FakeOrcaPredispatch()
    monkeypatch.setattr(plugin, "start_agy_terminal", fake.start_agy)
    monkeypatch.setattr(plugin, "stop_agy_terminal", fake.stop_agy)
    monkeypatch.setattr(plugin, "cli_json", fake.cli)
    return ctx, plugin, fake.calls, fake.state


def _fail_agy_predispatch(env, key="predispatch-1", brief="Fix studio integration"):
    ctx, plugin, _, _ = env
    with pytest.raises(ValueError, match="no task was sent"):
        plugin.start_worker(
            ctx,
            brief,
            "path:/work",
            agent="antigravity",
            title="Studio integration",
            launch_key=key,
        )
    return AgentLaunch.objects.get(key=key)


def test_predispatch_ready_no_dispatch_recovers_once_without_new_task(predispatch_env):
    ctx, plugin, calls, state = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env)
    assert intent.status == "recovery_needed"
    assert intent.evidence["phase"] == "agy_starting"
    assert intent.handle["task"] == "task_1"
    assert "dispatch" not in intent.handle
    assert state["start_count"] == 0

    # Simulate legacy production-shaped row (phase=task_verification, no new
    # attempt_id/request_id fields in evidence, matching Studio e0f41650).
    intent.evidence = {
        "phase": "task_verification",
        "worktree": intent.evidence["worktree"],
        "external_spec_hash": intent.evidence["external_spec_hash"],
        "approval_reference": {},
        "automatically_approved": False,
    }
    intent.save(update_fields=["evidence", "updated_at"])

    state["agy_fail"] = False
    recovered = plugin.start_worker(
        ctx,
        "Fix studio integration",
        "path:/work",
        agent="antigravity",
        title="Studio integration",
        launch_key="predispatch-1",
    )
    assert recovered["orca"]["task"] == "task_1"
    assert recovered["orca"]["dispatch"] == "ctx_1"
    assert Worker.objects.count() == 1
    assert sum(c[:2] == ["orchestration", "task-create"] for c in calls) == 1
    ws_calls = [c for c in calls if c[:2] == ["orchestration", "worker-start"]]
    assert len(ws_calls) == 1
    assert "--retry-request" in ws_calls[0]
    req_id = ws_calls[0][ws_calls[0].index("--retry-request") + 1]
    intent.refresh_from_db()
    assert intent.status == "watching"
    assert intent.worker_id is not None
    assert intent.evidence["worker_start_request_id"] == req_id

    # Replaying after recovery is idempotent: zero new Orca calls.
    before = list(calls)
    again = plugin.recover_launch(ctx, "predispatch-1")
    assert again["id"] == recovered["id"]
    assert calls == before


def test_inflight_or_crashed_launching_status_fails_closed_even_when_task_ready(
    predispatch_env,
):
    """Phase snapshot alone is insufficient: status=launching must fail closed."""
    ctx, plugin, calls, state = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env)
    intent.status = "launching"
    intent.evidence = {**intent.evidence, "phase": "task_verification"}
    intent.save(update_fields=["status", "evidence", "updated_at"])

    state["agy_fail"] = False
    before = list(calls)
    with pytest.raises(ValueError, match="Do not issue a replacement start"):
        plugin.start_worker(
            ctx,
            "Fix studio integration",
            "path:/work",
            agent="antigravity",
            title="Studio integration",
            launch_key="predispatch-1",
        )
    with pytest.raises(ValueError, match="Do not issue a replacement start"):
        plugin.recover_launch(ctx, "predispatch-1")
    assert calls == before
    assert Worker.objects.count() == 0

    # Same for an abandoned/crashed recovery attempt (status=recovering).
    intent.status = "recovering"
    intent.save(update_fields=["status", "updated_at"])
    with pytest.raises(ValueError, match="Do not issue a replacement start"):
        plugin.recover_launch(ctx, "predispatch-1")
    assert calls == before


def test_stale_caller_fenced_at_worker_start_effect_boundary(predispatch_env):
    """A paused attempt whose ownership changed is fenced before worker-start."""
    from django_ergo.bots import agent_launches

    ctx, plugin, calls, state = predispatch_env
    state["agy_fail"] = False

    orig_agy = plugin.start_agy_terminal

    def hijack_during_agy(worktree, title, model="", effort=""):
        handle = orig_agy(worktree, title)
        intent = AgentLaunch.objects.get(key="fenced-1")
        intent.evidence = {**intent.evidence, "active_attempt_id": "other-owner"}
        intent.save(update_fields=["evidence", "updated_at"])
        return handle

    plugin.start_agy_terminal = hijack_during_agy
    with pytest.raises(ValueError, match="caller fenced"):
        plugin.start_worker(
            ctx,
            "Fenced launch",
            "path:/work",
            agent="antigravity",
            launch_key="fenced-1",
        )
    # worker-start was never reached; agy_terminal was stopped (no leak);
    # active ownership was not clobbered.
    assert state["start_count"] == 0
    assert not any(c[:2] == ["orchestration", "worker-start"] for c in calls)
    assert ["_agy_stop", "term_agy_ready"] in calls
    intent = AgentLaunch.objects.get(key="fenced-1")
    assert intent.evidence["active_attempt_id"] == "other-owner"
    assert intent.status == "launching"
    # Direct checkpoint with stale attempt raises LaunchFencedError.
    token = agent_launches._current.set(
        agent_launches._ActiveLaunch(intent.pk, "wrong-attempt", "req-x")
    )
    try:
        with pytest.raises(agent_launches.LaunchFencedError):
            agent_launches.checkpoint("worker_start")
    finally:
        agent_launches._current.reset(token)


def test_concurrent_recovery_single_winner_postgresql(predispatch_env):
    """Real PostgreSQL row-lock concurrency with forced overlap during status=recovering."""
    import threading

    from django.db import connection
    from django.db import connections

    assert connection.vendor == "postgresql"
    ctx, plugin, calls, state = predispatch_env
    _fail_agy_predispatch(predispatch_env, key="concurrent-1")
    state["agy_fail"] = False
    entered_ws, release_ws = threading.Event(), threading.Event()
    state["worker_start_hook"] = lambda _args: (
        entered_ws.set(),
        release_ws.wait(timeout=10),
    )
    outcomes, lock, peer_barrier = [], threading.Lock(), threading.Barrier(3)

    def run_call(fn):
        try:
            res = fn()
            with lock:
                outcomes.append(("ok", res["orca"]["dispatch"]))
        except ValueError as exc:
            with lock:
                outcomes.append(("err", str(exc)))
        finally:
            connections.close_all()

    def peer(use_start_worker):
        assert entered_ws.wait(timeout=10)
        peer_barrier.wait()
        run_call(
            (
                lambda: plugin.start_worker(
                    ctx,
                    "Fix studio integration",
                    "path:/work",
                    agent="antigravity",
                    title="Studio integration",
                    launch_key="concurrent-1",
                )
            )
            if use_start_worker
            else (
                lambda: plugin.recover_launch(
                    ctx,
                    "concurrent-1",
                    agent="codex",
                    reason="concurrent subscription fallback",
                )
            )
        )

    winner = threading.Thread(
        target=run_call,
        args=(
            lambda: plugin.recover_launch(
                ctx,
                "concurrent-1",
                agent="codex",
                reason="concurrent subscription fallback",
            ),
        ),
    )
    peers = [threading.Thread(target=peer, args=(idx == 2,)) for idx in range(3)]
    winner.start()
    for t in peers:
        t.start()
    for t in peers:
        t.join()
    release_ws.set()
    winner.join()

    # Forced overlap during status=recovering: strictly 1 winner and 3 blocked peers.
    assert state["start_count"] == 1
    assert Worker.objects.count() == 1
    assert sum(c[:2] == ["orchestration", "task-create"] for c in calls) == 1
    assert sum(c[:2] == ["orchestration", "worker-start"] for c in calls) == 1
    wins = [d for kind, d in outcomes if kind == "ok"]
    errs = [msg for kind, msg in outcomes if kind == "err"]
    assert wins == ["ctx_1"]
    assert len(errs) == 3
    assert all("requires recovery" in msg for msg in errs)


@pytest.mark.parametrize(
    ("mutate", "expected_error"),
    [
        (
            lambda ctx, plugin, state: state["tasks"]["task_1"].update(
                spec="tampered spec"
            ),
            "spec hash mismatch",
        ),
        (
            lambda ctx, plugin, state: state["tasks"]["task_1"].update(
                run_id="run_other"
            ),
            "belongs to Run",
        ),
        (
            lambda ctx, plugin, state: state.update(
                worktree_show_override={
                    "worktree": {
                        "id": "repo::/different-worktree",
                        "path": "/different-worktree",
                    }
                }
            ),
            "Worktree mismatch",
        ),
        (
            lambda ctx, plugin, state: state.update(
                task_list_override={"tasks": [], "nextCursor": "page-2"}
            ),
            "truncated before locating",
        ),
        (
            lambda ctx, plugin, state: state.update(
                worker_list_override={"workers": [], "truncated": True}
            ),
            "worker-list returned an incomplete response",
        ),
        (
            lambda ctx, plugin, state: state.update(dispatch_show_override={}),
            "dispatch-show returned an incomplete response",
        ),
    ],
)
def test_predispatch_mismatched_or_incomplete_observations_fail_closed(
    predispatch_env, mutate, expected_error
):
    ctx, plugin, _, state = predispatch_env
    _fail_agy_predispatch(predispatch_env)
    state["agy_fail"] = False
    mutate(ctx, plugin, state)
    with pytest.raises(ValueError, match=expected_error):
        plugin.recover_launch(ctx, "predispatch-1")
    assert state["start_count"] == 0
    assert Worker.objects.count() == 0


def test_predispatch_tampered_journal_request_fails_closed(predispatch_env):
    ctx, plugin, calls, state = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env)
    req = dict(intent.request)
    req["spec"] = {**req["spec"], "brief": "Tampered brief"}
    intent.request = req
    intent.save(update_fields=["request"])
    before = list(calls)
    with pytest.raises(ValueError, match="different spec or authorization scope"):
        plugin.recover_launch(ctx, "predispatch-1")
    assert calls == before
    assert state["start_count"] == 0


@pytest.mark.parametrize(
    ("setup_dispatched", "expected_error"),
    [
        (
            lambda state: state.update(
                dispatch={"id": "ctx_existing", "task_id": "task_1"}
            ),
            "already has Orca dispatch ctx_existing",
        ),
        (
            lambda state: state["tasks"]["task_1"].update(status="dispatched"),
            "not 'ready'",
        ),
        (
            lambda state: state["tasks"]["task_1"].update(result="already done"),
            "already has execution results",
        ),
        (
            lambda state: state["workers"].append(
                {"dispatchId": "ctx_seen", "taskId": "task_1"}
            ),
            "already appears in Orca worker-list",
        ),
    ],
)
def test_predispatch_already_dispatched_fails_closed_and_stays_blocked(
    predispatch_env, setup_dispatched, expected_error
):
    ctx, plugin, _, state = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env)
    state["agy_fail"] = False
    setup_dispatched(state)
    with pytest.raises(ValueError, match=expected_error):
        plugin.recover_launch(ctx, "predispatch-1")
    assert state["start_count"] == 0
    assert Worker.objects.count() == 0
    intent.refresh_from_db()
    assert intent.evidence["phase"] == "recovery_blocked"
    # Even if state later cleared, recovery_blocked stays permanently fenced.
    with pytest.raises(ValueError, match="phase=recovery_blocked"):
        plugin.recover_launch(ctx, "predispatch-1")


def test_failure_during_recovery_pre_vs_post_worker_start_no_effect_replay(
    predispatch_env,
):
    ctx, plugin, calls, state = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env, key="fail-during-rec")

    # Failure #1 during recovery: agy times out again BEFORE worker_start.
    with pytest.raises(ValueError, match="no task was sent"):
        plugin.recover_launch(ctx, "fail-during-rec")
    assert state["start_count"] == 0
    intent.refresh_from_db()
    assert intent.status == "recovery_needed"
    assert intent.evidence["phase"] == "agy_starting"
    assert "active_attempt_id" not in intent.evidence

    # Failure #2 during recovery: crosses worker_start then fails with unknown
    # outcome (no dispatchId returned). Must NEVER replay worker-start again!
    state["agy_fail"] = False
    state["worker_start_error"] = OrcaError(
        "connection dropped after worker-start", "operation_unknown"
    )
    with pytest.raises(ValueError, match="connection dropped"):
        plugin.recover_launch(ctx, "fail-during-rec")
    assert state["start_count"] == 1
    intent.refresh_from_db()
    assert intent.status == "recovery_needed"
    assert intent.evidence["phase"] == "worker_start"

    # Subsequent recovery MUST fail closed with zero additional worker-start!
    state["worker_start_error"] = None
    before = list(calls)
    with pytest.raises(ValueError, match="Do not issue a replacement start"):
        plugin.recover_launch(ctx, "fail-during-rec")
    assert calls == before
    assert state["start_count"] == 1
    assert Worker.objects.count() == 0


def test_operation_unknown_dispatch_data_is_recorded_and_fails_closed(
    predispatch_env, monkeypatch
):
    import subprocess

    ctx, plugin, _, state = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env, key="op-unknown")
    state["agy_fail"] = False
    orig_cli = plugin.cli_json

    def cli_with_real_ws(args):
        if args[:2] == ["orchestration", "worker-start"]:
            return type(plugin).cli_json(plugin, args)
        return orig_cli(args)

    monkeypatch.setattr(plugin, "cli_json", cli_with_real_ws)
    body = {
        "ok": False,
        "error": {
            "code": "operation_unknown",
            "message": "Worker start was accepted as Dispatch ctx_uncertain before restart",
            "data": {"dispatchId": "ctx_uncertain", "requestId": "req-1"},
        },
    }
    monkeypatch.setattr(
        "django_ergo.plugins.orca.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(
            [], 1, stdout=json.dumps(body), stderr=""
        ),
    )
    with pytest.raises(ValueError, match="operation_unknown|accepted as Dispatch"):
        plugin.recover_launch(ctx, "op-unknown")
    intent.refresh_from_db()
    assert intent.evidence["phase"] == "worker_error"
    assert intent.evidence["worker_error_code"] == "operation_unknown"
    assert intent.evidence["operation_unknown_dispatch"] == "ctx_uncertain"
    assert "dispatch" not in intent.handle
    # Must stay blocked and never replay.
    with pytest.raises(ValueError, match="Do not issue a replacement start"):
        plugin.recover_launch(ctx, "op-unknown")


def test_subscription_fallback_refuses_paid_and_unauthenticated_paths(
    predispatch_env, monkeypatch
):
    from django_ergo.bots import pools
    from django_ergo.bots.providers import Provider
    from django_ergo.bots.providers import Providers

    ctx, plugin, calls, _ = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env, key="sub-fallback-guard")
    before = list(calls)

    # Refuses provider change without an explicit reason.
    with pytest.raises(ValueError, match="explicit reason"):
        plugin.recover_launch(ctx, "sub-fallback-guard", agent="codex")
    assert calls == before

    # Refuses metered/paid provider fallback with zero journal/Orca effects.
    metered_providers = Providers(
        providers={
            "openai": Provider(name="openai", type="openai", billing="metered"),
            "codex": Provider(name="codex", type="codex", billing="subscription"),
        }
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            plugin.manager, "routing_providers", lambda _ctx, _spec: metered_providers
        )
        with pytest.raises(ValueError, match="metered"):
            plugin.recover_launch(
                ctx,
                "sub-fallback-guard",
                agent="codex",
                model="openai/gpt-5",
                reason="try paid api",
            )
        # omp never runs an OpenAI model at all (native-CLI rule).
        with pytest.raises(ValueError, match="native CLI"):
            plugin.recover_launch(
                ctx,
                "sub-fallback-guard",
                agent="omp",
                model="openai/gpt-5",
                reason="try paid api",
            )
    assert calls == before
    intent.refresh_from_db()
    assert "provider_fallbacks" not in intent.evidence

    # Also refuses if pools.select_agent returns a metered decision.
    metered_decision = pools.Decision(
        consumer=pools.CODING,
        pool="paid",
        route="openai/gpt-5",
        billing=pools.METERED,
        choice=None,
    )
    with monkeypatch.context() as mp:
        mp.setattr(pools, "select_agent", lambda *a, **kw: metered_decision)
        with pytest.raises(ValueError, match="metered"):
            plugin.recover_launch(
                ctx,
                "sub-fallback-guard",
                agent="codex",
                reason="paid pool should be refused",
            )
    assert calls == before

    # Refuses fallback if subscription login health fails.
    with monkeypatch.context() as mp:
        mp.setattr(
            "django_ergo.bots.routing.coding_login_error",
            lambda store: "codex logged out" if store == "codex-cli" else "",
        )
        with pytest.raises(ValueError, match="codex logged out"):
            plugin.recover_launch(
                ctx,
                "sub-fallback-guard",
                agent="codex",
                reason="agy readiness timeout",
            )
    assert calls == before


def test_subscription_fallback_preserves_original_intent_and_journals_change(
    predispatch_env,
):
    ctx, plugin, calls, _ = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env, key="sub-fallback")
    orig_request = json.loads(json.dumps(intent.request))
    orig_hash = intent.spec_hash

    recovered = plugin.recover_launch(
        ctx,
        "sub-fallback",
        agent="codex",
        reason="agy readiness timeout; fallback to working subscription codex",
    )
    assert recovered["recovered"] is True
    assert recovered["orca"]["task"] == "task_1"
    assert recovered["orca"]["dispatch"] == "ctx_1"
    assert recovered["provider_fallback"]["billing_mode"] == "subscription"
    assert recovered["provider_fallback"]["from"]["agent"] == "antigravity"
    assert recovered["provider_fallback"]["to"]["agent"] == "codex"
    ws = [c for c in calls if c[:2] == ["orchestration", "worker-start"]]
    assert len(ws) == 1
    assert ws[0][ws[0].index("--agent") + 1] == "codex"
    assert ws[0][ws[0].index("--task") + 1] == "task_1"
    assert sum(c[:2] == ["orchestration", "task-create"] for c in calls) == 1

    # Original immutable intent request and spec_hash remain untouched; fallback
    # is explicitly journaled in evidence and dispatch_receipt.
    intent.refresh_from_db()
    assert intent.request == orig_request
    assert intent.spec_hash == orig_hash
    assert len(intent.evidence["provider_fallbacks"]) == 1
    fb = intent.evidence["provider_fallbacks"][0]
    assert fb["from"]["agent"] == "antigravity"
    assert fb["to"]["agent"] == "codex"
    assert fb["billing_mode"] == "subscription"
    assert "agy readiness timeout" in fb["reason"]
    assert fb["authorized_by"] == str(ctx.user.pk)
    worker = Worker.objects.get()
    assert (
        worker.state["dispatch_receipt"]["provider_fallback"]["to"]["agent"] == "codex"
    )
    assert worker.state["dispatch_receipt"]["billing_mode"] == "subscription"


def test_registration_failure_during_recovery_attaches_watcher_without_replay(
    predispatch_env, monkeypatch
):
    ctx, plugin, calls, state = predispatch_env
    _fail_agy_predispatch(predispatch_env, key="rec-reg-fail")
    original_start = WorkerStarter.start

    def broken(*args, **kwargs):
        msg = "watcher db error during recovery"
        raise RuntimeError(msg)

    monkeypatch.setattr(WorkerStarter, "start", broken)
    with pytest.raises(ValueError, match="watcher db error during recovery"):
        plugin.recover_launch(
            ctx, "rec-reg-fail", agent="codex", reason="subscription fallback"
        )
    intent = AgentLaunch.objects.get(key="rec-reg-fail")
    assert intent.status == "recovery_needed"
    assert intent.handle["dispatch"] == "ctx_1"
    assert intent.worker_id is None
    assert state["start_count"] == 1
    before = list(calls)

    # Restoring WorkerStarter attaches the watcher with zero additional Orca calls.
    monkeypatch.setattr(WorkerStarter, "start", original_start)
    recovered = plugin.recover_launch(ctx, "rec-reg-fail")
    assert recovered["orca"]["dispatch"] == "ctx_1"
    assert calls == before
    assert Worker.objects.count() == 1
    intent.refresh_from_db()
    assert intent.status == "watching"
    assert intent.worker_id is not None


def test_ledger_before_effect_checkpoint_failure_prevents_worker_start(
    predispatch_env, monkeypatch
):
    """If the worker_start ledger checkpoint fails, worker-start must never run."""
    from django_ergo.bots import agent_launches

    ctx, plugin, calls, state = predispatch_env
    _fail_agy_predispatch(predispatch_env, key="ledger-before-effect")
    state["agy_fail"] = False
    orig_checkpoint = agent_launches.checkpoint

    def fail_worker_start_checkpoint(phase, *, handle=None, **evidence):
        if phase == "worker_start":
            msg = "db write failed before worker-start"
            raise RuntimeError(msg)
        return orig_checkpoint(phase, handle=handle, **evidence)

    monkeypatch.setattr(agent_launches, "checkpoint", fail_worker_start_checkpoint)
    with pytest.raises(ValueError, match="db write failed before worker-start"):
        plugin.recover_launch(
            ctx,
            "ledger-before-effect",
            agent="codex",
            reason="subscription fallback",
        )
    assert state["start_count"] == 0
    assert not any(c[:2] == ["orchestration", "worker-start"] for c in calls)
    # Original immutable intent is still intact and recoverable once DB recovers.
    intent = AgentLaunch.objects.get(key="ledger-before-effect")
    assert intent.status == "recovery_needed"
    assert intent.evidence["phase"] in agent_launches.RECOVERABLE_PREDISPATCH_PHASES
    monkeypatch.setattr(agent_launches, "checkpoint", orig_checkpoint)
    recovered = plugin.recover_launch(
        ctx,
        "ledger-before-effect",
        agent="codex",
        reason="subscription fallback after db recovery",
    )
    assert recovered["orca"]["task"] == "task_1"
    assert recovered["orca"]["dispatch"] == "ctx_1"
    assert state["start_count"] == 1


def test_crash_after_orca_worker_start_before_receipt_ledger_never_replays(
    predispatch_env, monkeypatch
):
    """If Orca commits dispatch but Ergo crashes before recording receipt, fail closed."""
    from django_ergo.bots import agent_launches

    ctx, plugin, calls, state = predispatch_env
    _fail_agy_predispatch(predispatch_env, key="crash-post-ws")
    state["agy_fail"] = False
    orig_checkpoint = agent_launches.checkpoint

    class _SimulatedCrash(BaseException):
        pass

    def crash_on_worker_response(phase, *, handle=None, **evidence):
        if phase == "worker_response":
            msg = "simulated process crash before worker_response ledger commit"
            raise _SimulatedCrash(msg)
        return orig_checkpoint(phase, handle=handle, **evidence)

    monkeypatch.setattr(agent_launches, "checkpoint", crash_on_worker_response)
    with pytest.raises(_SimulatedCrash, match="simulated process crash"):
        plugin.recover_launch(
            ctx, "crash-post-ws", agent="codex", reason="subscription fallback"
        )
    assert state["start_count"] == 1
    assert state["tasks"]["task_1"]["status"] == "dispatched"
    intent = AgentLaunch.objects.get(key="crash-post-ws")
    # Process died mid-recovery: status stayed recovering and phase=worker_start.
    assert intent.status == "recovering"
    assert intent.evidence["phase"] == "worker_start"
    assert "dispatch" not in intent.handle

    monkeypatch.setattr(agent_launches, "checkpoint", orig_checkpoint)
    before = list(calls)
    with pytest.raises(ValueError, match="Do not issue a replacement start"):
        plugin.recover_launch(ctx, "crash-post-ws")
    # Even if status were manually set to recovery_needed, phase=worker_start
    # still blocks pre-dispatch recovery with zero Orca replay.
    intent.status = "recovery_needed"
    intent.save(update_fields=["status", "updated_at"])
    with pytest.raises(ValueError, match="Do not issue a replacement start"):
        plugin.recover_launch(ctx, "crash-post-ws")
    assert calls == before
    assert state["start_count"] == 1


def test_concurrent_external_dispatch_between_verify_and_worker_start_fails_closed(
    predispatch_env,
):
    """If an external/stale actor dispatches the task right after verify_predispatch,
    Orca's atomic ready->dispatched fence rejects worker-start and recovery stays blocked."""
    ctx, plugin, calls, state = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env, key="orca-race")
    state["agy_fail"] = False
    orig_verify = plugin.verify_predispatch

    def verify_then_external_race(*args, **kwargs):
        verified = orig_verify(*args, **kwargs)
        # External caller wins Orca's SQLite ready->dispatched transition right
        # before our worker-start reaches Orca.
        state["tasks"]["task_1"]["status"] = "dispatched"
        state["dispatch"] = {"id": "ctx_external_winner", "task_id": "task_1"}
        return verified

    plugin.verify_predispatch = verify_then_external_race
    with pytest.raises(ValueError, match="only a ready Task can start"):
        plugin.recover_launch(
            ctx, "orca-race", agent="codex", reason="subscription fallback"
        )
    assert state["start_count"] == 1
    assert Worker.objects.count() == 0
    intent.refresh_from_db()
    assert intent.status == "recovery_needed"
    assert intent.evidence["phase"] == "worker_start"
    # No replay after losing the atomic Orca boundary.
    before = list(calls)
    with pytest.raises(ValueError, match="Do not issue a replacement start"):
        plugin.recover_launch(ctx, "orca-race")
    assert calls == before
    assert state["start_count"] == 1


def test_worker_response_to_register_race_completes_watcher_without_fencing_launcher(
    predispatch_env, monkeypatch
):
    """Blocker 1: concurrent retry between worker_response and register produces 1
    complete Worker (chat_tools + agy launch_receipt) and never crashes the launcher."""
    import threading

    from django.db import connections

    from django_ergo.bots import agent_launches

    ctx, plugin, _, state = predispatch_env
    _fail_agy_predispatch(predispatch_env, key="resp-reg-race")
    state["agy_fail"] = False
    monkeypatch.setattr(
        plugin,
        "attach_worker_chat_tools",
        lambda *_a: ["ergo-worker-chat-mcp.py", ".agents/mcp_config.json"],
    )

    entered_post_resp = threading.Event()
    peer_done = threading.Event()
    orig_register = agent_launches.register

    def pause_before_register(*args, **kwargs):
        entered_post_resp.set()
        assert peer_done.wait(timeout=10)
        return orig_register(*args, **kwargs)

    monkeypatch.setattr(agent_launches, "register", pause_before_register)
    peer_result = {}

    def peer():
        assert entered_post_resp.wait(timeout=10)
        try:
            peer_result["ok"] = plugin.recover_launch(ctx, "resp-reg-race")
        except Exception as exc:  # noqa: BLE001
            peer_result["err"] = exc
        finally:
            peer_done.set()
            connections.close_all()

    t = threading.Thread(target=peer)
    t.start()
    launcher_res = plugin.recover_launch(ctx, "resp-reg-race")
    t.join()

    assert "err" not in peer_result
    assert peer_result["ok"]["id"] == launcher_res["id"]
    assert Worker.objects.count() == 1
    worker = Worker.objects.get()
    assert worker.args["handle"]["chat_tools"] == [
        "ergo-worker-chat-mcp.py",
        ".agents/mcp_config.json",
    ]
    assert worker.state["dispatch_receipt"]["launch_model"] == "gemini-4-neon-xhigh"
    assert state["start_count"] == 1


@pytest.mark.parametrize(
    ("exc", "expect_stop"),
    [
        (OrcaError("timeout", "operation_unknown"), False),
        (OrcaError("unknown", "outcome_unknown"), False),
        (OrcaError("ambiguous failure", ""), False),
        (
            OrcaError("accepted", "task_not_startable", dispatch_id="ctx_accepted"),
            False,
        ),
        (OrcaError("not startable", "task_not_startable"), True),
    ],
)
def test_agy_worker_start_cleanup_only_on_deterministic_predispatch_rejection(
    predispatch_env, exc, expect_stop
):
    """Blocker 2: never kill live agy on ambiguous/accepted worker-start failure."""
    ctx, plugin, calls, state = predispatch_env
    key = f"agy-cleanup-{exc.code}-{bool(exc.dispatch_id)}"
    _fail_agy_predispatch(predispatch_env, key=key)
    state["agy_fail"] = False
    state["worker_start_error"] = exc
    calls.clear()
    with pytest.raises(ValueError, match="requires recovery"):
        plugin.recover_launch(ctx, key)
    stopped = ["_agy_stop", "term_agy_ready"] in calls
    assert stopped is expect_stop


def test_agy_worker_start_timeout_never_stops_terminal(predispatch_env):
    """Blocker 2: subprocess.TimeoutExpired on worker-start must not kill agy."""
    import subprocess

    ctx, plugin, calls, state = predispatch_env
    _fail_agy_predispatch(predispatch_env, key="agy-timeout")
    state["agy_fail"] = False
    state["worker_start_error"] = subprocess.TimeoutExpired(
        ["orca", "orchestration", "worker-start"], 120
    )
    calls.clear()
    with pytest.raises(ValueError, match="requires recovery"):
        plugin.recover_launch(ctx, "agy-timeout")
    assert ["_agy_stop", "term_agy_ready"] not in calls


def test_transient_worktree_show_error_fails_closed_without_bricking_launch(
    predispatch_env,
):
    """Blocker 3: transient worktree show errors must not brick row to recovery_blocked."""
    import subprocess

    ctx, plugin, _, state = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env, key="transient-wt")
    state["agy_fail"] = False
    state["worktree_show_error"] = subprocess.TimeoutExpired(
        ["orca", "worktree", "show"], 120
    )
    with pytest.raises(ValueError, match="timed out|requires recovery"):
        plugin.recover_launch(ctx, "transient-wt")
    intent.refresh_from_db()
    assert intent.status == "recovery_needed"
    assert intent.evidence["phase"] != "recovery_blocked"

    # Once transient error clears, recovery succeeds on exact task_1.
    state["worktree_show_error"] = None
    recovered = plugin.recover_launch(ctx, "transient-wt")
    assert recovered["orca"]["task"] == "task_1"
    assert recovered["orca"]["dispatch"] == "ctx_1"


def test_id_workspace_selector_verifies_worktree_live_and_rejects_mismatch(
    predispatch_env,
):
    """Blocker 3: id: workspace selectors must still call live worktree show."""
    ctx, plugin, calls, state = predispatch_env
    with pytest.raises(ValueError, match="no task was sent"):
        plugin.start_worker(
            ctx,
            "Fix with id selector",
            "id:repo::/work",
            agent="antigravity",
            title="ID selector",
            launch_key="id-wt-key",
        )
    state["agy_fail"] = False
    state["worktree_show_override"] = {
        "worktree": {"id": "repo::/other", "path": "/other"}
    }
    calls.clear()
    with pytest.raises(ValueError, match="Worktree mismatch"):
        plugin.recover_launch(ctx, "id-wt-key")
    assert any(c[:2] == ["worktree", "show"] for c in calls)
    assert state["start_count"] == 0


def test_fallback_tier_narrows_agent_and_effort_only_preserves_agent_model(
    predispatch_env, monkeypatch
):
    """Blocker 4: tier preserves agent filter; effort-only preserves agent+model."""
    from django_ergo.bots import pools
    from django_ergo.bots.routing import AgentChoice

    ctx, plugin, calls, state = predispatch_env
    _fail_agy_predispatch(predispatch_env, key="tier-narrow")
    seen_select = []

    def fake_select(*args, **kwargs):
        seen_select.append(
            {
                "tier": kwargs.get("tier"),
                "agent": kwargs.get("agent"),
                "model": kwargs.get("model"),
                "record": kwargs.get("record"),
            }
        )
        assert kwargs.get("agent") == "codex"
        return pools.Decision(
            consumer=pools.CODING,
            pool="subscription",
            route="chatgpt/gpt-5.3-codex",
            billing=pools.SUBSCRIPTION,
            choice=AgentChoice(
                agent="codex",
                provider="chatgpt",
                model="gpt-5.3-codex",
                effort="high",
            ),
        )

    monkeypatch.setattr(pools, "select_agent", fake_select)
    # tier + model together is rejected rather than silently dropping model.
    with pytest.raises(ValueError, match="either tier or model"):
        plugin.recover_launch(
            ctx,
            "tier-narrow",
            agent="codex",
            model="gpt-5.3-codex",
            tier="high",
            reason="conflicting args",
        )
    res = plugin.recover_launch(
        ctx,
        "tier-narrow",
        agent="codex",
        tier="high",
        reason="narrow tier to codex subscription",
    )
    assert res["orca"]["task"] == "task_1"
    # Pre-claim dry-run used record=False; post-verify recorded with record=True.
    assert [s["record"] for s in seen_select] == [False, True]
    assert all(s["agent"] == "codex" and s["tier"] == "high" for s in seen_select)

    # Effort-only fallback preserves original agent & model.
    from django_ergo.bots.agent_launches import ProviderFallback
    from django_ergo.bots.agent_launches import _build_fallback_candidate
    from django_ergo.bots.agents import AgentSpec

    orig = AgentSpec(
        brief="x", workspace="path:/work", agent="codex", model="gpt-5.3-codex"
    )
    cand = _build_fallback_candidate(
        orig, ProviderFallback(effort="high", reason="raise effort")
    )
    assert cand.agent == "codex"
    assert cand.model == "gpt-5.3-codex"
    assert cand.effort == "high"
    assert any(c[:2] == ["orchestration", "worker-start"] for c in calls)


def test_blocked_fallback_writes_zero_route_decisions_and_preserves_watch_state(
    predispatch_env, monkeypatch
):
    """Blocker 4: blocked recovery writes zero RouteDecisions and keeps watch_state intact."""
    from django_ergo.bots import pools
    from django_ergo.conversation.models import RouteDecision

    ctx, plugin, _, state = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env, key="no-premature-writes")
    orig_watch_state = json.loads(json.dumps(intent.watch_state))
    initial_decisions = RouteDecision.objects.count()

    # Already dispatched in Orca -> verify_predispatch rejects.
    state["dispatch"] = {"id": "ctx_already", "task_id": "task_1"}
    record_flags = []
    orig_select = pools.select_agent

    def spy_select(*args, **kwargs):
        record_flags.append(kwargs.get("record"))
        return orig_select(*args, **kwargs)

    monkeypatch.setattr(pools, "select_agent", spy_select)
    with pytest.raises(ValueError, match="already has Orca dispatch"):
        plugin.recover_launch(
            ctx,
            "no-premature-writes",
            agent="codex",
            reason="subscription fallback",
        )
    assert RouteDecision.objects.count() == initial_decisions
    assert record_flags == [False]
    intent.refresh_from_db()
    assert intent.watch_state == orig_watch_state


def test_legacy_aliased_metered_provider_refused_for_subscription_fallback(
    predispatch_env, monkeypatch
):
    """Blocker 4: aliased metered providers (e.g. openai_api) are refused in legacy mode."""
    from django_ergo.bots.providers import Provider
    from django_ergo.bots.providers import Providers

    ctx, plugin, calls, _ = predispatch_env
    _fail_agy_predispatch(predispatch_env, key="aliased-metered")
    before = list(calls)
    aliased = Providers(
        providers={
            "openai_api": Provider(name="openai_api", type="openai", billing="metered"),
            "anthropic_api": Provider(
                name="anthropic_api", type="claude", billing="metered"
            ),
        }
    )
    with monkeypatch.context() as mp:
        mp.setattr(plugin.manager, "routing_providers", lambda _ctx, _spec: aliased)
        for agent, model in (
            ("codex", "openai/gpt-5"),
            ("claude", "anthropic/claude-sonnet-5-5"),
        ):
            with pytest.raises(ValueError, match="metered"):
                plugin.recover_launch(
                    ctx,
                    "aliased-metered",
                    agent=agent,
                    model=model,
                    reason=f"aliased metered {model}",
                )
            # Through omp, the native-CLI rule refuses first.
            with pytest.raises(ValueError, match="native CLI"):
                plugin.recover_launch(
                    ctx,
                    "aliased-metered",
                    agent="omp",
                    model=model,
                    reason=f"aliased metered {model}",
                )
    assert calls == before


def test_prep_environment_fenced_before_host_or_worktree_mutations(
    predispatch_env, monkeypatch
):
    """Blocker 5: losing ownership after verify_predispatch blocks trust/MCP/omp writes."""
    ctx, plugin, calls, state = predispatch_env
    _fail_agy_predispatch(predispatch_env, key="fence-prep")
    orig_verify = plugin.verify_predispatch
    mutated = []

    def hijack_after_verify(*args, **kwargs):
        verified = orig_verify(*args, **kwargs)
        intent = AgentLaunch.objects.get(key="fence-prep")
        intent.evidence = {**intent.evidence, "active_attempt_id": "new-owner"}
        intent.save(update_fields=["evidence", "updated_at"])
        return verified

    monkeypatch.setattr(plugin, "verify_predispatch", hijack_after_verify)
    monkeypatch.setattr(plugin, "seed_claude_trust", lambda *a: mutated.append("trust"))
    monkeypatch.setattr(
        plugin, "attach_worker_chat_tools", lambda *a: mutated.append("mcp") or []
    )
    with pytest.raises(ValueError, match="caller fenced"):
        plugin.recover_launch(
            ctx, "fence-prep", agent="claude", reason="subscription fallback"
        )
    assert mutated == []
    assert state["start_count"] == 0
    assert not any(c[:2] == ["orchestration", "worker-start"] for c in calls)


def test_agy_terminal_creation_failure_records_only_plan(predispatch_env, monkeypatch):
    ctx, plugin, calls, state = predispatch_env
    monkeypatch.setattr(
        plugin, "start_agy_terminal", type(plugin).start_agy_terminal.__get__(plugin)
    )
    original_cli = plugin.cli_json

    def cli(args):
        if args[:2] == ["terminal", "create"]:
            calls.append(args)
            msg = "terminal creation failed"
            raise OrcaError(msg)
        return original_cli(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    with pytest.raises(ValueError, match="terminal creation failed"):
        plugin.start_worker(
            ctx,
            "test",
            "path:/work",
            agent="antigravity",
            model="gemini-4-neon-xhigh",
            effort="xhigh",
            launch_key="agy-create-fail",
        )
    receipt = AgentLaunch.objects.get(key="agy-create-fail").watch_state[
        "dispatch_receipt"
    ]
    assert receipt["planned"]["argv"] == agy_child_argv(
        ["--model", "gemini-4-neon-xhigh", "--effort", "xhigh"]
    )
    assert "launched" not in receipt
    assert receipt["actual_model"] == "unobserved"
    assert state["start_count"] == 0


def test_agy_confirmed_command_survives_watcher_retry(predispatch_env, monkeypatch):
    from django_ergo.bots import agent_launches
    from tests.test_antigravity import AGY_READY

    ctx, plugin, calls, state = predispatch_env
    monkeypatch.setattr(
        plugin, "start_agy_terminal", type(plugin).start_agy_terminal.__get__(plugin)
    )
    monkeypatch.setattr("django_ergo.plugins.orca.time.sleep", lambda _: None)
    original_cli = plugin.cli_json

    def cli(args):
        if args[:2] == ["terminal", "create"]:
            calls.append(args)
            assert args[args.index("--command") + 1] == agy_child_command(
                ["--model", "gemini-4-neon-xhigh", "--effort", "xhigh"]
            )
            return {"terminal": {"handle": "term_agy"}}
        if args[:2] == ["terminal", "read"]:
            calls.append(args)
            return {"terminal": {"tail": AGY_READY}}
        return original_cli(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    original_register = agent_launches.register

    def broken(*args, **kwargs):
        msg = "watcher failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(agent_launches, "register", broken)
    kwargs = {
        "agent": "antigravity",
        "model": "gemini-4-neon-xhigh",
        "effort": "xhigh",
        "launch_key": "agy-watch-retry",
    }
    with pytest.raises(ValueError, match="watcher failed"):
        plugin.start_worker(ctx, "test", "path:/work", **kwargs)
    intent = AgentLaunch.objects.get(key="agy-watch-retry")
    receipt = intent.watch_state["dispatch_receipt"]
    assert receipt["planned"] == receipt["launched"]
    assert receipt["launched"]["argv"] == agy_child_argv(
        ["--model", "gemini-4-neon-xhigh", "--effort", "xhigh"]
    )
    assert "terminal creation returned a handle" in receipt["launch_evidence"]
    assert receipt["actual_model"] == "unobserved"
    before = list(calls)
    monkeypatch.setattr(agent_launches, "register", original_register)
    plugin.start_worker(ctx, "test", "path:/work", **kwargs)
    assert calls == before
    assert state["start_count"] == 1
    assert Worker.objects.get().state["dispatch_receipt"] == receipt


# -- Stale dispatch fence tests (fakes only) ----------------------------------


def test_fence_released_after_dispatch_settles_or_worker_finishes(
    launch_env, monkeypatch
):
    """Both completed watchers and settled Orca dispatches (before watcher catch-up)
    release the worktree fence only after dispatch settlement + exited/gone terminal."""
    ctx, plugin, calls, _ = launch_env
    first = start(launch_env, "settled-1")
    Worker.objects.filter(pk=first["id"]).update(status=WorkerStatus.RUNNING)
    intent = AgentLaunch.objects.get(key="settled-1")
    original = plugin.cli_json

    def cli_settled(args):
        if args[:2] == ["orchestration", "worker-show"]:
            calls.append(args)
            return {
                "dispatch": {
                    "id": intent.handle["dispatch"],
                    "task_id": intent.handle["task"],
                    "run_id": intent.handle["run"],
                    "status": "completed",
                    "assignee_handle": "term_done",
                },
                "worker": {
                    "state": "succeeded",
                    "worktreeId": intent.handle["worktree"],
                    "agent_terminal_handle": "term_done",
                },
                "observation": {"status": "exited"},
            }
        if args[:2] == ["terminal", "show"]:
            calls.append(args)
            msg = "terminal_handle_stale"
            raise ValueError(msg)
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", cli_settled)
    second = start(launch_env, "settled-2")
    assert second["id"] != first["id"]
    intent.refresh_from_db()
    assert intent.evidence["external_release"]["verified"] is True
    assert intent.evidence["external_release"]["dispatch_status"] == "completed"
    assert AgentLaunch.objects.count() == 2

    # Completed Ergo watcher also releases directly without needing worker-show.
    Worker.objects.filter(pk=second["id"]).update(status=WorkerStatus.COMPLETED)
    before = len(calls)
    monkeypatch.setattr(plugin, "cli_json", original)
    third = start(launch_env, "settled-3")
    assert third["id"] != second["id"]
    assert not any(c[:2] == ["orchestration", "worker-show"] for c in calls[before:])


def test_fence_never_blocks_different_worktrees_in_same_repo_multi_worktree(
    launch_env, monkeypatch
):
    """#477 regression: multiple worktrees in the same repo never block each other."""
    ctx, plugin, _, _ = launch_env
    repo = "11111111-2222-3333-4444-555555555555"
    wt_a = f"id:{repo}::/repos/django-ergo/wt-a"
    wt_b = f"id:{repo}::/repos/django-ergo/wt-b"
    wt_c = f"id:{repo}::/repos/django-ergo/wt-c"

    monkeypatch.setattr(
        plugin, "resolved_worktree", lambda _: (wt_a, "/repos/django-ergo/wt-a")
    )
    w_a = plugin.start_worker(
        ctx, "Task A", "path:/repos/django-ergo/wt-a", launch_key="wt-a"
    )
    Worker.objects.filter(pk=w_a["id"]).update(status=WorkerStatus.RUNNING)

    monkeypatch.setattr(
        plugin, "resolved_worktree", lambda _: (wt_b, "/repos/django-ergo/wt-b")
    )
    w_b = plugin.start_worker(
        ctx, "Task B", "path:/repos/django-ergo/wt-b", launch_key="wt-b"
    )
    Worker.objects.filter(pk=w_b["id"]).update(status=WorkerStatus.FAILED)

    monkeypatch.setattr(
        plugin, "resolved_worktree", lambda _: (wt_c, "/repos/django-ergo/wt-c")
    )
    w_c = plugin.start_worker(
        ctx, "Task C", "path:/repos/django-ergo/wt-c", launch_key="wt-c"
    )
    assert len({w_a["id"], w_b["id"], w_c["id"]}) == 3

    # A second writer in wt-a (even via normalized .. path) is still blocked.
    monkeypatch.setattr(
        plugin,
        "resolved_worktree",
        lambda _: (
            f"id:{repo}::/repos/django-ergo/wt-b/../wt-a/",
            "/repos/django-ergo/wt-a",
        ),
    )
    with pytest.raises(ValueError, match="Workspace already has an active"):
        plugin.start_worker(
            ctx, "Concurrent A", "path:/repos/django-ergo/wt-a", launch_key="wt-a-2"
        )


def test_same_key_recovery_remains_idempotent(predispatch_env):
    """Same-key recovery is idempotent across watch_needed, watching, and predispatch."""
    ctx, plugin, calls, state = predispatch_env
    _fail_agy_predispatch(predispatch_env, key="idem-1")
    state["agy_fail"] = False

    first = plugin.recover_launch(ctx, "idem-1")
    before = list(calls)
    second = plugin.recover_launch(ctx, "idem-1")
    third = plugin.start_worker(
        ctx,
        "Fix studio integration",
        "path:/work",
        agent="antigravity",
        title="Studio integration",
        launch_key="idem-1",
    )
    assert first["id"] == second["id"] == third["id"]
    assert (
        first["orca"]["dispatch"]
        == second["orca"]["dispatch"]
        == third["orca"]["dispatch"]
    )
    assert calls == before
    assert Worker.objects.count() == 1
    assert state["start_count"] == 1


@pytest.mark.parametrize(
    "case",
    [
        (WorkerStatus.RUNNING, "running", True, False),
        (WorkerStatus.RUNNING, "completed", True, False),
        (WorkerStatus.RUNNING, "completed", False, True),
        (WorkerStatus.QUEUED, "dispatched", True, False),
        (WorkerStatus.FAILED, "failed", True, False),
        (WorkerStatus.CANCELLED, "completed", True, False),
    ],
)
def test_stale_fence_never_permits_second_concurrent_editor_in_same_worktree(
    launch_env, monkeypatch, case
):
    """Unless Orca proves exact dispatch settlement AND stopped terminal(s),
    a second concurrent editor in the same worktree is always refused."""
    worker_status, dispatch_status, terminal_live, mismatch_dispatch = case
    _, plugin, calls, _ = launch_env
    first = start(launch_env, "active-1")
    Worker.objects.filter(pk=first["id"]).update(status=worker_status)
    intent = AgentLaunch.objects.get(key="active-1")
    original = plugin.cli_json

    def cli_live(args):
        if args[:2] == ["orchestration", "worker-show"]:
            calls.append(args)
            return {
                "dispatch": {
                    "id": "ctx_wrong"
                    if mismatch_dispatch
                    else intent.handle["dispatch"],
                    "status": dispatch_status,
                    "assignee_handle": "term_1",
                }
            }
        if args[:2] == ["terminal", "show"]:
            calls.append(args)
            if terminal_live:
                return {"terminal": {"connected": True, "paneRuntimeId": 42}}
            msg = "terminal_handle_stale"
            raise ValueError(msg)
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", cli_live)
    before = len(calls)
    with pytest.raises(ValueError, match="Workspace already has an active"):
        start(launch_env, "concurrent-2")
    assert not any(
        c[:2] in (["orchestration", "task-create"], ["orchestration", "worker-start"])
        for c in calls[before:]
    )
    intent.refresh_from_db()
    assert "external_release" not in intent.evidence
    assert Worker.objects.count() == 1


def test_legitimate_guard_refusal_journal_preserved_without_blocking_later_start(
    launch_env,
):
    """A pre-effect admission refusal (e.g. missing selection_kind) stays preserved
    in AgentLaunch without acting as a stale fence on the worktree."""
    with pytest.raises(ValueError, match="selection_kind"):
        start(launch_env, "refused-codex", agent="codex", model="gpt-5.3-codex")
    refused = AgentLaunch.objects.get(key="refused-codex")
    assert refused.status == "recovery_needed"
    assert not (refused.evidence or {}).get("phase")
    assert not (refused.handle or {}).get("task")
    # Later valid launch succeeds while keeping the refusal journal intact.
    started = start(launch_env, "valid-next")
    assert started["id"]
    assert AgentLaunch.objects.filter(
        key="refused-codex", status="recovery_needed"
    ).exists()


# -- Pre-task (no-effect) settlement tests (fakes only) -----------------------


def _make_launch_prepared_row(
    env,
    monkeypatch,
    *,
    key="prep-stuck-1",
    worktree_path="/work",
    attach_chat_tools=False,
):
    ctx, plugin, calls, _ = env
    monkeypatch.setattr(plugin, "files_host", "")
    place = plugin.environment or "local"
    meta = dict(ctx.session.metadata or {})
    meta["orca"] = {place: {"mailbox": "mailbox", "run": "run"}}
    ctx.session.metadata = meta
    ctx.session.save(update_fields=["metadata"])
    monkeypatch.setattr(
        plugin,
        "resolved_worktree",
        lambda _: (f"id:worktree::{worktree_path}", worktree_path),
    )
    phase_error = "dispatch refused" if attach_chat_tools else "trust seed failed"
    if attach_chat_tools:
        monkeypatch.setattr(plugin, "seed_claude_trust", lambda *_: None)
        monkeypatch.setattr(
            plugin,
            "attach_worker_chat_tools",
            lambda _ctx, _agent, _path: [
                "ergo-worker-chat-mcp.py",
                "ergo-worker-mcp.json",
                ".mcp.json",
                "owner:owner-1",
            ],
        )
        monkeypatch.setattr(
            plugin,
            "dispatch",
            lambda *a, **kw: (_ for _ in ()).throw(ValueError(phase_error)),
        )
    else:
        monkeypatch.setattr(
            plugin,
            "seed_claude_trust",
            lambda *_: (_ for _ in ()).throw(ValueError(phase_error)),
        )
        monkeypatch.setattr(
            plugin,
            "seed_agy_trust",
            lambda *_: (_ for _ in ()).throw(ValueError(phase_error)),
        )

    with pytest.raises(ValueError, match=phase_error):
        plugin.start_worker(
            ctx,
            "Fix RLS pilot",
            f"path:{worktree_path}",
            agent="claude",
            title="RLS pilot",
            launch_key=key,
        )
    intent = AgentLaunch.objects.get(key=key)
    assert intent.status == "recovery_needed"
    assert intent.evidence["phase"] == "launch_prepared"
    return intent


def test_settle_no_effect_happy_path_releases_fence_and_keeps_row(
    launch_env, monkeypatch, tmp_path
):
    """Happy path for a launch_prepared failure: settles, releases fence, retains row."""
    from django_ergo.bots import agent_launches

    wt = tmp_path / "wt"
    wt.mkdir()
    ctx, plugin, calls, _ = launch_env
    intent = _make_launch_prepared_row(
        launch_env, monkeypatch, key="prep-happy", worktree_path=str(wt)
    )
    # The stuck launch_prepared row blocks a new start until settled.
    with pytest.raises(ValueError, match="Workspace already has an active"):
        plugin.start_worker(
            ctx, "Next task", f"path:{wt}", launch_key="blocked-while-prep"
        )

    # An unrelated task in the same Orca Run does not block settlement.
    def cli_unrelated(args):
        if args[:2] == ["orchestration", "task-list"]:
            calls.append(args)
            return {
                "tasks": [
                    {
                        "id": "task_other",
                        "run_id": "run",
                        "title": "Earlier unrelated task",
                        "spec": "Do something unrelated earlier",
                    }
                ]
            }
        if args[:2] == ["orchestration", "worker-list"]:
            calls.append(args)
            return {"workers": []}
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli_unrelated)
    result = agent_launches.settle_no_effect(
        intent.pk,
        plugin,
        launch_key=intent.key,
        session_id=intent.session_id,
        reason="Verified no Orca task and clean worktree",
        settled_by="coordinator",
    )
    assert result["status"] == "settled_no_effect"
    assert result["already_settled"] is False
    assert result["orca_check"]["verified"] is True
    assert result["orca_check"]["tasks_checked"] == 1
    assert result["orca_check"]["workers_checked"] == 0
    assert result["local_residue"]["found"] == []
    assert result["local_residue"]["removed"] == []

    intent.refresh_from_db()
    assert intent.status == "settled_no_effect"
    assert intent.evidence["settled_by"] == "coordinator"
    assert intent.evidence["reason"] == "Verified no Orca task and clean worktree"
    assert intent.evidence["settled_at"]
    assert intent.evidence["orca_check"]["verified"] is True
    assert intent.evidence["local_residue"]["removed"] == []

    # Fence is now released for a fresh launch_key in the same worktree.
    assert agent_launches._holds_fence(intent) is False
    stored_spec = {}

    def cli_launch(args):
        calls.append(args)
        if args[:2] == ["orchestration", "task-create"]:
            stored_spec["spec"] = args[args.index("--spec") + 1]
            return {"taskId": "task-new"}
        if args[:2] == ["orchestration", "task-list"]:
            return {"tasks": [{"id": "task-new", "spec": stored_spec["spec"]}]}
        if args[:2] == ["orchestration", "worker-start"]:
            return {"dispatchId": "dispatch-new"}
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli_launch)
    started = plugin.start_worker(
        ctx, "Next task", f"path:{wt}", launch_key="after-settlement"
    )
    assert started["id"]
    assert AgentLaunch.objects.filter(pk=intent.pk, status="settled_no_effect").exists()


@pytest.mark.parametrize(
    "phase", ["", "worktree_create", "worktree_created", "launch_prepared"]
)
def test_settle_no_effect_accepts_all_pre_task_phases_and_full_fallback(
    launch_env, monkeypatch, tmp_path, phase
):
    """Every phase at or before launch_prepared is eligible; --full falls back cleanly."""
    from django_ergo.bots import agent_launches

    wt = tmp_path / f"wt-{phase or 'empty'}"
    wt.mkdir()
    ctx, plugin, calls, _ = launch_env
    intent = _make_launch_prepared_row(
        launch_env,
        monkeypatch,
        key=f"prep-phase-{phase or 'empty'}",
        worktree_path=str(wt),
    )
    intent.evidence = {**intent.evidence, "phase": phase}
    intent.save(update_fields=["evidence", "updated_at"])

    def cli_legacy(args):
        calls.append(args)
        if args[:2] == ["orchestration", "task-list"] and "--full" in args:
            msg = "Unknown flag --full"
            raise OrcaError(msg)
        if args[:2] == ["orchestration", "task-list"]:
            return {"tasks": []}
        if args[:2] == ["orchestration", "worker-list"]:
            return {"workers": []}
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli_legacy)
    result = agent_launches.settle_no_effect(
        intent.pk,
        plugin,
        launch_key=intent.key,
        session_id=intent.session_id,
        reason=f"Settle {phase!r}",
        settled_by="operator",
    )
    assert result["status"] == "settled_no_effect"
    assert any(
        c[:2] == ["orchestration", "task-list"] and "--full" not in c for c in calls
    )


def test_settle_no_effect_leaves_files_when_marker_missing_on_owned_handle(
    launch_env, monkeypatch, tmp_path
):
    """Under #481, an owned handle whose on-disk marker is gone leaves files untouched."""
    from django_ergo.bots import agent_launches

    wt = tmp_path / "wt-missing-marker"
    wt.mkdir()
    (wt / ".mcp.json").write_text("{}")
    _, plugin, _, _ = launch_env
    intent = _make_launch_prepared_row(
        launch_env,
        monkeypatch,
        key="prep-missing-marker",
        worktree_path=str(wt),
        attach_chat_tools=True,
    )
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"workers": []}
        if args[:2] == ["orchestration", "worker-list"]
        else {"tasks": []},
    )
    result = agent_launches.settle_no_effect(
        intent.pk,
        plugin,
        launch_key=intent.key,
        session_id=intent.session_id,
        reason="Marker missing",
        settled_by="operator",
    )
    assert result["status"] == "settled_no_effect"
    assert result["local_residue"]["found"] == [".mcp.json"]
    assert result["local_residue"]["removed"] == []
    assert (wt / ".mcp.json").exists()


def test_settle_agent_launch_command_rejects_unknown_or_invalid_id(launch_env):
    from django.core.management import call_command
    from django.core.management.base import CommandError

    ctx, _, _, _ = launch_env
    with pytest.raises(CommandError, match="Invalid"):
        call_command(
            "settle_agent_launch",
            "not-a-uuid",
            key="k",
            session=str(ctx.session.pk),
            reason="bad",
        )
    with pytest.raises(CommandError, match="No AgentLaunch"):
        call_command(
            "settle_agent_launch",
            "00000000-0000-0000-0000-000000000000",
            key="k",
            session=str(ctx.session.pk),
            reason="missing",
        )


def test_settle_no_effect_refuses_concurrent_mutation_between_locks(
    launch_env, monkeypatch, tmp_path
):
    """If the row mutates while Orca is queried, the second select_for_update lock fences."""
    from django_ergo.bots import agent_launches

    wt = tmp_path / "wt-race"
    wt.mkdir()
    _, plugin, _, _ = launch_env
    intent = _make_launch_prepared_row(
        launch_env, monkeypatch, key="prep-race", worktree_path=str(wt)
    )

    def cli_mutate_during_check(args):
        AgentLaunch.objects.filter(pk=intent.pk).update(
            handle={**intent.handle, "task": "task_raced"}
        )
        if args[:2] == ["orchestration", "worker-list"]:
            return {"workers": []}
        return {"tasks": []}

    monkeypatch.setattr(plugin, "cli_json", cli_mutate_during_check)
    with pytest.raises(ValueError, match="already records task"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=intent.session_id,
            reason="Race check",
            settled_by="operator",
        )
    intent.refresh_from_db()
    assert intent.status == "recovery_needed"
    assert intent.handle["task"] == "task_raced"


def test_settle_no_effect_management_command_and_owned_residue_cleanup(
    launch_env, monkeypatch, tmp_path
):
    """Management command settles via registry and cleans only owned WORKSPACE_FILES."""
    from django.core.management import call_command
    from django.core.management.base import CommandError

    from django_ergo.bots import webhooks
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.bots.worker_chat_access import WORKSPACE_FILES
    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE

    wt = tmp_path / "wt-owned"
    wt.mkdir()
    ctx, plugin, calls, _ = launch_env
    # Write owned chat-tool files + an unrelated repo file + an unowned WORKSPACE_FILE.
    (wt / CHAT_TOOLS_OWNER_FILE).write_text("owner-1")
    (wt / "ergo-worker-chat-mcp.py").write_text("# proxy")
    (wt / "ergo-worker-mcp.json").write_text("{}")
    (wt / ".mcp.json").write_text("{}")
    (wt / "mcp.json").write_text('{"other": true}')
    (wt / "README.md").write_text("keep me")

    with monkeypatch.context() as m:
        # Simulate detach failing/not completing at crash time so owned residue remains for settlement.
        m.setattr(plugin, "detach_worker_chat_tools", lambda *a, **kw: None)
        intent = _make_launch_prepared_row(
            launch_env,
            monkeypatch,
            key="prep-owned",
            worktree_path=str(wt),
            attach_chat_tools=True,
        )

    def cli_empty(args):
        if args[:2] == ["orchestration", "task-list"]:
            calls.append(args)
            return {"tasks": []}
        if args[:2] == ["orchestration", "worker-list"]:
            calls.append(args)
            return {"workers": []}
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli_empty)
    registry = BotRegistry()
    registry.add(ctx.bot)
    prev = webhooks.get_registry()
    webhooks.set_registry(registry)
    try:
        with pytest.raises(CommandError):
            call_command(
                "settle_agent_launch",
                str(intent.pk),
                key=intent.key,
                session=str(intent.session_id),
                reason="   ",
            )
        call_command(
            "settle_agent_launch",
            str(intent.pk),
            key=intent.key,
            session=str(intent.session_id),
            reason="Verified no task via CLI",
            by="lee",
        )
    finally:
        webhooks.set_registry(prev)

    intent.refresh_from_db()
    assert intent.status == "settled_no_effect"
    assert intent.evidence["settled_by"] == "lee"
    residue = intent.evidence["local_residue"]
    assert set(residue["found"]) == {
        "ergo-worker-chat-mcp.py",
        "ergo-worker-mcp.json",
        ".mcp.json",
        "mcp.json",
    }
    assert set(residue["removed"]) == {
        "ergo-worker-chat-mcp.py",
        "ergo-worker-mcp.json",
        ".mcp.json",
    }
    assert residue["marker_removed"] is True
    assert not (wt / CHAT_TOOLS_OWNER_FILE).exists()
    assert not (wt / "ergo-worker-chat-mcp.py").exists()
    assert (wt / "mcp.json").exists()
    assert (wt / "README.md").exists()
    assert set(residue["found"]) <= set(WORKSPACE_FILES)


@pytest.mark.parametrize(
    ("mutate", "expected_match"),
    [
        (
            lambda intent, _w: setattr(intent, "status", "launching"),
            "status is 'launching'",
        ),
        (
            lambda intent, _w: setattr(intent, "status", "recovering"),
            "status is 'recovering'",
        ),
        (
            lambda intent, _w: setattr(intent, "status", "watch_needed"),
            "status is 'watch_needed'",
        ),
        (lambda intent, w: setattr(intent, "worker", w), "watcher worker"),
        (
            lambda intent, _w: intent.handle.update(task="task_1"),
            "handle already records task",
        ),
        (
            lambda intent, _w: intent.handle.update(run="run_1"),
            "handle already records run",
        ),
        (
            lambda intent, _w: intent.handle.update(mailbox="term_1"),
            "handle already records mailbox",
        ),
        (
            lambda intent, _w: intent.handle.update(dispatch="ctx_1"),
            "handle already records dispatch",
        ),
        (lambda intent, _w: intent.evidence.update(phase="mailbox"), "phase 'mailbox'"),
        (
            lambda intent, _w: intent.evidence.update(phase="task_create"),
            "phase 'task_create'",
        ),
        (
            lambda intent, _w: intent.evidence.update(phase="task_verification"),
            "phase 'task_verification'",
        ),
        (
            lambda intent, _w: intent.evidence.update(phase="agy_starting"),
            "phase 'agy_starting'",
        ),
        (
            lambda intent, _w: intent.evidence.update(phase="worker_start"),
            "phase 'worker_start'",
        ),
        (
            lambda intent, _w: intent.evidence.update(phase="recovery_blocked"),
            "phase 'recovery_blocked'",
        ),
        (
            lambda intent, _w: intent.evidence.update(active_attempt_id="att-live"),
            "active_attempt_id",
        ),
        (
            lambda intent, _w: intent.evidence.update(terminated_attempts=[]),
            "terminated_attempts count",
        ),
        (
            lambda intent, _w: intent.evidence.update(attempt_seq=2),
            "terminated_attempts count",
        ),
        (lambda intent, _w: intent.evidence.pop("attempt_seq", None), "attempt_seq"),
        (
            lambda intent, _w: intent.evidence["terminated_attempts"][0].pop(
                "attempt_id", None
            ),
            "missing attempt_id",
        ),
        (
            lambda intent, _w: intent.evidence["terminated_attempts"][0].pop(
                "terminated_at", None
            ),
            "missing terminated_at",
        ),
    ],
)
def test_settle_no_effect_each_precondition_failure_refuses_without_mutation(
    launch_env, monkeypatch, mutate, expected_match
):
    """Every precondition failure on its own refuses and leaves the row untouched."""
    from django_ergo.bots import agent_launches

    ctx, plugin, calls, _ = launch_env
    intent = _make_launch_prepared_row(launch_env, monkeypatch, key="prep-precond")
    dummy_worker = Worker.objects.create(
        session=ctx.session, bot_name=ctx.bot.name, function="agent:orca", title="w"
    )
    mutate(intent, dummy_worker)
    intent.save()
    saved_status = intent.status
    saved_evidence = dict(intent.evidence)
    saved_handle = dict(intent.handle)

    before = list(calls)
    with pytest.raises(ValueError, match=expected_match):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=intent.session_id,
            reason="Should refuse",
            settled_by="operator",
        )
    assert calls == before
    intent.refresh_from_db()
    assert intent.status == saved_status
    assert intent.evidence == saved_evidence
    assert intent.handle == saved_handle


def test_settle_no_effect_refuses_when_orca_reports_matching_task(
    launch_env, monkeypatch, tmp_path
):
    from django_ergo.bots import agent_launches

    wt = tmp_path / "wt-task"
    wt.mkdir()
    _, plugin, _, _ = launch_env
    intent = _make_launch_prepared_row(
        launch_env,
        monkeypatch,
        key="prep-orca-task",
        worktree_path=str(wt),
    )
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"workers": []}
        if args[:2] == ["orchestration", "worker-list"]
        else {
            "tasks": [
                {
                    "id": "task_99",
                    "run_id": "run",
                    "title": "RLS pilot",
                    "spec": "Fix RLS pilot\n\ncheckpoint",
                }
            ]
        },
    )
    with pytest.raises(ValueError, match="matches this launch"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=intent.session_id,
            reason="Check task",
            settled_by="operator",
        )
    intent.refresh_from_db()
    assert intent.status == "recovery_needed"


def test_settle_no_effect_refuses_when_orca_unqueryable_or_uncertain(
    launch_env, monkeypatch, tmp_path
):
    from django_ergo.bots import agent_launches

    wt = tmp_path / "wt-unqueryable"
    wt.mkdir()
    ctx, plugin, _, _ = launch_env
    intent = _make_launch_prepared_row(
        launch_env, monkeypatch, key="prep-orca-err", worktree_path=str(wt)
    )

    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda _args: (_ for _ in ()).throw(OrcaError("orca unreachable")),
    )
    with pytest.raises(ValueError, match="task-list query failed"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=intent.session_id,
            reason="Orca down",
            settled_by="operator",
        )
    intent.refresh_from_db()
    assert intent.status == "recovery_needed"

    # Paginated/truncated response is uncertain and must also refuse.
    monkeypatch.setattr(
        plugin, "cli_json", lambda _args: {"tasks": [], "nextCursor": "more"}
    )
    with pytest.raises(ValueError, match="truncated or paginated"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=intent.session_id,
            reason="Truncated",
            settled_by="operator",
        )
    intent.refresh_from_db()
    assert intent.status == "recovery_needed"

    # Missing Run in session metadata also cannot be queried and must refuse.
    ctx.session.metadata = {}
    ctx.session.save(update_fields=["metadata"])
    with pytest.raises(ValueError, match="Orca run is not recorded"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=intent.session_id,
            reason="No run",
            settled_by="operator",
        )
    intent.refresh_from_db()
    assert intent.status == "recovery_needed"


def test_settle_no_effect_refuses_foreign_owner_marker_without_deleting_files(
    launch_env, monkeypatch, tmp_path
):
    from django_ergo.bots import agent_launches
    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE

    wt = tmp_path / "wt-foreign"
    wt.mkdir()
    (wt / CHAT_TOOLS_OWNER_FILE).write_text("someone-elses-owner-id")
    (wt / ".mcp.json").write_text("{}")

    _, plugin, _, _ = launch_env
    intent = _make_launch_prepared_row(
        launch_env,
        monkeypatch,
        key="prep-foreign",
        worktree_path=str(wt),
        attach_chat_tools=True,
    )
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"workers": []}
        if args[:2] == ["orchestration", "worker-list"]
        else {"tasks": []},
    )

    with pytest.raises(ValueError, match="another launch"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=intent.session_id,
            reason="Foreign owner",
            settled_by="operator",
        )
    intent.refresh_from_db()
    assert intent.status == "recovery_needed"
    assert (wt / CHAT_TOOLS_OWNER_FILE).read_text() == "someone-elses-owner-id"
    assert (wt / ".mcp.json").exists()


def test_settle_no_effect_idempotent_and_blocks_same_key_retry_and_recovery(
    launch_env, monkeypatch, tmp_path
):
    from django_ergo.bots import agent_launches

    wt = tmp_path / "wt-idem"
    wt.mkdir()
    ctx, plugin, calls, _ = launch_env
    intent = _make_launch_prepared_row(
        launch_env, monkeypatch, key="prep-idem", worktree_path=str(wt)
    )
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"workers": []}
        if args[:2] == ["orchestration", "worker-list"]
        else {"tasks": []},
    )

    first = agent_launches.settle_no_effect(
        intent.pk,
        plugin,
        launch_key=intent.key,
        session_id=intent.session_id,
        reason="First settle",
        settled_by="lee",
    )
    assert first["already_settled"] is False

    # Re-settling is idempotent, does not touch Orca again, and preserves original evidence.
    before = list(calls)
    second = agent_launches.settle_no_effect(
        intent.pk,
        plugin,
        launch_key=intent.key,
        session_id=intent.session_id,
        reason="Second settle",
        settled_by="other",
    )
    assert calls == before
    assert second["already_settled"] is True
    assert second["status"] == "settled_no_effect"
    assert second["reason"] == "First settle"
    assert second["settled_by"] == "lee"

    # Same-key retry refuses and never creates a new start or worker.
    with pytest.raises(ValueError, match="settled_no_effect"):
        plugin.start_worker(
            ctx,
            "Fix RLS pilot",
            f"path:{wt}",
            agent="claude",
            title="RLS pilot",
            launch_key="prep-idem",
        )
    with pytest.raises(ValueError, match="settled_no_effect"):
        plugin.recover_launch(ctx, "prep-idem")
    assert calls == before
    assert Worker.objects.count() == 0
    assert AgentLaunch.objects.filter(pk=intent.pk, status="settled_no_effect").exists()


@pytest.mark.parametrize("phase", ["task_verification", "agy_starting"])
def test_settle_no_effect_refuses_predispatch_rows_with_task(
    predispatch_env, monkeypatch, phase
):
    """Rows at task_verification or agy_starting with a recorded task are never eligible."""
    from django_ergo.bots import agent_launches

    ctx, plugin, calls, _ = predispatch_env
    intent = _fail_agy_predispatch(predispatch_env, key=f"predisp-{phase}")
    if phase == "task_verification":
        intent.evidence = {**intent.evidence, "phase": "task_verification"}
        intent.save(update_fields=["evidence", "updated_at"])

    before = list(calls)
    with pytest.raises(ValueError, match="task|phase"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=intent.session_id,
            reason="Must refuse",
            settled_by="operator",
        )
    assert calls == before
    intent.refresh_from_db()
    assert intent.status == "recovery_needed"


# -- Review P1/P2 settlement regression tests ---------------------------------


def test_settle_no_effect_refuses_unowned_residue_without_marker_and_never_erases(
    launch_env, monkeypatch, tmp_path
):
    """Missing owner marker must remove nothing and refuse when unowned residue exists."""
    from django_ergo.bots import agent_launches

    for case, chat_tools in [("pre-481-handle", [".mcp.json"]), ("empty-handle", [])]:
        wt = tmp_path / f"wt-unowned-{case}"
        wt.mkdir()
        (wt / ".mcp.json").write_text('{"keep": true}')
        _, plugin, _, _ = launch_env
        intent = _make_launch_prepared_row(
            launch_env,
            monkeypatch,
            key=f"prep-unowned-{case}",
            worktree_path=str(wt),
        )
        if chat_tools:
            intent.handle = {**intent.handle, "chat_tools": chat_tools}
            intent.save(update_fields=["handle", "updated_at"])
        monkeypatch.setattr(
            plugin,
            "cli_json",
            lambda args: {"workers": []}
            if args[:2] == ["orchestration", "worker-list"]
            else {"tasks": []},
        )
        with pytest.raises(
            ValueError, match="unowned residue without an ownership marker"
        ):
            agent_launches.settle_no_effect(
                intent.pk,
                plugin,
                launch_key=intent.key,
                session_id=intent.session_id,
                reason="Check unowned residue",
                settled_by="operator",
            )
        assert (wt / ".mcp.json").read_text() == '{"keep": true}'
        intent.refresh_from_db()
        assert intent.status == "recovery_needed"


def test_settle_no_effect_supports_483_workspace_owner_and_prunes_only_owned_hooks(
    launch_env, monkeypatch, tmp_path
):
    """Supports #483 workspace_owner + checkin_files and preserves user hooks in .agents/hooks.json."""
    from django_ergo.bots import agent_launches
    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE

    # Case 1: user hook alongside Ergo hook -> prune only owned entries, preserve user hook.
    wt = tmp_path / "wt-483-preserve"
    wt.mkdir()
    (wt / ".agents").mkdir()
    (wt / CHAT_TOOLS_OWNER_FILE).write_text("owner-483")
    (wt / "ergo-worker-checkin-hook.py").write_text("# checkin hook")
    (wt / "ergo-worker-checkin.json").write_text('{"task_id": "t1"}')
    (wt / ".agents" / "hooks.json").write_text(
        json.dumps(
            {
                "ergo-worker-checkin-approve": {"PreToolUse": []},
                "ergo-chat-tools-approve": {"PreToolUse": []},
                "user-custom-hook": {"PreToolUse": [{"matcher": "custom"}]},
            }
        )
    )
    _, plugin, _, _ = launch_env
    intent = _make_launch_prepared_row(
        launch_env, monkeypatch, key="prep-483-preserve", worktree_path=str(wt)
    )
    intent.handle = {
        **intent.handle,
        "workspace_owner": "owner-483",
        "checkin_files": [
            "ergo-worker-checkin-hook.py",
            ".agents/hooks.json",
            "ergo-worker-checkin.json",
        ],
    }
    intent.save(update_fields=["handle", "updated_at"])
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"workers": []}
        if args[:2] == ["orchestration", "worker-list"]
        else {"tasks": []},
    )
    result = agent_launches.settle_no_effect(
        intent.pk,
        plugin,
        launch_key=intent.key,
        session_id=intent.session_id,
        reason="483 prune owned hooks",
        settled_by="operator",
    )
    assert result["status"] == "settled_no_effect"
    residue = result["local_residue"]
    assert residue["owner_marker"] == "matched"
    assert residue["marker_removed"] is True
    assert set(residue["removed"]) == {
        "ergo-worker-checkin-hook.py",
        "ergo-worker-checkin.json",
    }
    assert residue["pruned"] == [".agents/hooks.json"]
    assert not (wt / CHAT_TOOLS_OWNER_FILE).exists()
    assert not (wt / "ergo-worker-checkin-hook.py").exists()
    assert not (wt / "ergo-worker-checkin.json").exists()
    remaining_hooks = json.loads((wt / ".agents" / "hooks.json").read_text())
    assert remaining_hooks == {
        "user-custom-hook": {"PreToolUse": [{"matcher": "custom"}]}
    }

    # Case 2: only Ergo hooks present -> unlink .agents/hooks.json and rmdir .agents.
    wt2 = tmp_path / "wt-483-unlink"
    wt2.mkdir()
    (wt2 / ".agents").mkdir()
    (wt2 / CHAT_TOOLS_OWNER_FILE).write_text("owner-483-2")
    (wt2 / "ergo-worker-checkin-hook.py").write_text("# checkin hook")
    (wt2 / ".agents" / "hooks.json").write_text(
        json.dumps({"ergo-worker-checkin-approve": {"PreToolUse": []}})
    )
    intent2 = _make_launch_prepared_row(
        launch_env, monkeypatch, key="prep-483-unlink", worktree_path=str(wt2)
    )
    intent2.handle = {
        **intent2.handle,
        "workspace_owner": "owner-483-2",
        "checkin_files": ["ergo-worker-checkin-hook.py", ".agents/hooks.json"],
    }
    intent2.save(update_fields=["handle", "updated_at"])
    result2 = agent_launches.settle_no_effect(
        intent2.pk,
        plugin,
        launch_key=intent2.key,
        session_id=intent2.session_id,
        reason="483 unlink empty hooks",
        settled_by="operator",
    )
    assert set(result2["local_residue"]["removed"]) == {
        "ergo-worker-checkin-hook.py",
        ".agents/hooks.json",
    }
    assert result2["local_residue"]["pruned"] == []
    assert not (wt2 / ".agents").exists()


def test_settle_no_effect_marker_symlink_and_flock_fail_closed(
    launch_env, monkeypatch, tmp_path
):
    """Symlinked/non-regular ownership marker and held directory flock fail closed."""
    import fcntl
    import os

    from django_ergo.bots import agent_launches
    from django_ergo.plugins import orca_residue
    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE

    _, plugin, _, _ = launch_env
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"workers": []}
        if args[:2] == ["orchestration", "worker-list"]
        else {"tasks": []},
    )

    wt_sym = tmp_path / "wt-sym"
    wt_sym.mkdir()
    target = tmp_path / "secret-owner"
    target.write_text("owner-1")
    (wt_sym / CHAT_TOOLS_OWNER_FILE).symlink_to(target)
    intent_sym = _make_launch_prepared_row(
        launch_env,
        monkeypatch,
        key="prep-sym",
        worktree_path=str(wt_sym),
        attach_chat_tools=True,
    )
    with pytest.raises(ValueError, match="symlink"):
        agent_launches.settle_no_effect(
            intent_sym.pk,
            plugin,
            launch_key=intent_sym.key,
            session_id=intent_sym.session_id,
            reason="Symlink marker",
        )

    wt_dir = tmp_path / "wt-dir-marker"
    wt_dir.mkdir()
    (wt_dir / CHAT_TOOLS_OWNER_FILE).mkdir()
    intent_dir = _make_launch_prepared_row(
        launch_env,
        monkeypatch,
        key="prep-dir-marker",
        worktree_path=str(wt_dir),
        attach_chat_tools=True,
    )
    with pytest.raises(ValueError, match="not a regular file"):
        agent_launches.settle_no_effect(
            intent_dir.pk,
            plugin,
            launch_key=intent_dir.key,
            session_id=intent_dir.session_id,
            reason="Dir marker",
        )

    wt_lock = tmp_path / "wt-lock"
    wt_lock.mkdir()
    fd = os.open(str(wt_lock), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = orca_residue.process_residue(
            {
                "root": str(wt_lock),
                "workspace_files": [".mcp.json"],
                "handle_files": [],
                "owner_file": CHAT_TOOLS_OWNER_FILE,
                "expected_owner": "",
                "lock_timeout": 0.1,
            }
        )
        assert "timed out locking" in res["refused"]
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_settle_no_effect_malformed_hooks_and_conflicting_owner_fail_closed(
    launch_env, monkeypatch, tmp_path
):
    """Malformed .agents/hooks.json and conflicting owner fields fail closed without deleting files."""
    from django_ergo.bots import agent_launches
    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE

    _, plugin, _, _ = launch_env
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"workers": []}
        if args[:2] == ["orchestration", "worker-list"]
        else {"tasks": []},
    )

    wt_bad_hooks = tmp_path / "wt-bad-hooks"
    wt_bad_hooks.mkdir()
    (wt_bad_hooks / ".agents").mkdir()
    (wt_bad_hooks / CHAT_TOOLS_OWNER_FILE).write_text("owner-bad-hooks")
    (wt_bad_hooks / "ergo-worker-checkin-hook.py").write_text("# keep on error")
    (wt_bad_hooks / ".agents" / "hooks.json").write_text("{not-json")
    intent_hooks = _make_launch_prepared_row(
        launch_env,
        monkeypatch,
        key="prep-bad-hooks",
        worktree_path=str(wt_bad_hooks),
    )
    intent_hooks.handle = {
        **intent_hooks.handle,
        "workspace_owner": "owner-bad-hooks",
        "checkin_files": ["ergo-worker-checkin-hook.py", ".agents/hooks.json"],
    }
    intent_hooks.save(update_fields=["handle", "updated_at"])
    with pytest.raises(ValueError, match="could not be parsed safely"):
        agent_launches.settle_no_effect(
            intent_hooks.pk,
            plugin,
            launch_key=intent_hooks.key,
            session_id=intent_hooks.session_id,
            reason="Malformed hooks",
        )
    (wt_bad_hooks / ".agents" / "hooks.json").write_text("[]")
    with pytest.raises(ValueError, match="not a JSON object"):
        agent_launches.settle_no_effect(
            intent_hooks.pk,
            plugin,
            launch_key=intent_hooks.key,
            session_id=intent_hooks.session_id,
            reason="Non-dict hooks",
        )
    assert (wt_bad_hooks / CHAT_TOOLS_OWNER_FILE).exists()
    assert (wt_bad_hooks / "ergo-worker-checkin-hook.py").exists()

    with pytest.raises(ValueError, match="conflicts"):
        plugin.cleanup_no_effect_residue(
            {
                "path": str(wt_bad_hooks),
                "chat_tools": ["ergo-worker-chat-mcp.py", "owner:owner-a"],
                "workspace_owner": "owner-b",
            }
        )


def test_settle_no_effect_requires_key_and_session_and_rejects_mismatches(
    launch_env, monkeypatch, tmp_path
):
    """Explicit launch_key and session_id are required in API/CLI and block wrong values before Orca/idempotent return."""
    from uuid import uuid4

    from django.core.management import call_command
    from django.core.management.base import CommandError

    from django_ergo.bots import agent_launches
    from django_ergo.conversation.models import ConversationSession

    wt = tmp_path / "wt-id-check"
    wt.mkdir()
    ctx, plugin, calls, _ = launch_env
    intent = _make_launch_prepared_row(
        launch_env, monkeypatch, key="prep-id-exact", worktree_path=str(wt)
    )
    other_session = ConversationSession.objects.create(
        user=ctx.session.user, bot_name=ctx.bot.name
    )

    # Missing required kwargs in Python API fails at call time.
    with pytest.raises(TypeError):
        agent_launches.settle_no_effect(intent.pk, plugin, reason="missing key/session")

    before = list(calls)
    # Wrong key and wrong session refuse before any Orca call.
    with pytest.raises(ValueError, match="launch_key mismatch"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key="wrong-key",
            session_id=intent.session_id,
            reason="Wrong key",
        )
    with pytest.raises(ValueError, match="session mismatch"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=other_session.pk,
            reason="Wrong session",
        )
    with pytest.raises(ValueError, match="Invalid session ID"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id="not-a-uuid",
            reason="Bad session",
        )
    with pytest.raises(ValueError, match="non-empty launch_key"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key="   ",
            session_id=intent.session_id,
            reason="Empty key",
        )
    # CLI enforces --key and --session and refuses mismatches.
    with pytest.raises(CommandError, match="key mismatch"):
        call_command(
            "settle_agent_launch",
            str(intent.pk),
            key="wrong-key",
            session=str(intent.session_id),
            reason="Wrong CLI key",
        )
    with pytest.raises(CommandError, match="session mismatch"):
        call_command(
            "settle_agent_launch",
            str(intent.pk),
            key=intent.key,
            session=str(other_session.pk),
            reason="Wrong CLI session",
        )
    with pytest.raises(CommandError, match="non-empty --key"):
        call_command(
            "settle_agent_launch",
            str(intent.pk),
            key="  ",
            session=str(intent.session_id),
            reason="Blank CLI key",
        )
    with pytest.raises(CommandError, match="Invalid session UUID"):
        call_command(
            "settle_agent_launch",
            str(intent.pk),
            key=intent.key,
            session="bad-uuid",
            reason="Bad CLI session",
        )
    assert calls == before

    # Settle cleanly, then verify wrong key/session/scope still refuse even on settled rows!
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"workers": []}
        if args[:2] == ["orchestration", "worker-list"]
        else {"tasks": []},
    )
    agent_launches.settle_no_effect(
        intent.pk,
        plugin,
        launch_key=intent.key,
        session_id=intent.session_id,
        reason="Settle once",
    )
    with pytest.raises(ValueError, match="launch_key mismatch"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key="wrong-key",
            session_id=intent.session_id,
            reason="Retry wrong key",
        )
    with pytest.raises(ValueError, match="session mismatch"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=uuid4(),
            reason="Retry wrong session",
        )
    plugin.environment = "other-env"
    with pytest.raises(ValueError, match="scope does not match"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=intent.session_id,
            reason="Retry wrong scope",
        )


@pytest.mark.parametrize(
    ("corrupt", "expected_match"),
    [
        (
            lambda intent: intent.handle.update(launch_key="other-key"),
            "handle launch_key",
        ),
        (
            lambda intent: intent.handle.pop("launch_key", None),
            "handle launch_key",
        ),
        (
            lambda intent: intent.request.update(
                session="00000000-0000-0000-0000-000000000001"
            ),
            "request session",
        ),
        (
            lambda intent: intent.request["spec"].update(launch_key="other-key"),
            "request spec launch_key",
        ),
        (
            lambda intent: intent.request.update(owner="999999"),
            "request owner",
        ),
        (
            lambda intent: setattr(intent, "spec_hash", "0" * 64),
            "spec_hash",
        ),
        (
            lambda intent: intent.evidence.update(worktree="id:other::/other"),
            "evidence worktree",
        ),
    ],
)
def test_settle_no_effect_refuses_corrupted_internal_identities(
    launch_env, monkeypatch, corrupt, expected_match
):
    """Corrupted handle/request/spec_hash/evidence identities refuse before any Orca call."""
    from django_ergo.bots import agent_launches

    _, plugin, calls, _ = launch_env
    intent = _make_launch_prepared_row(launch_env, monkeypatch, key="prep-corrupt")
    corrupt(intent)
    intent.save()
    before = list(calls)
    with pytest.raises(ValueError, match=expected_match):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=intent.session_id,
            reason="Should refuse corrupted identity",
        )
    assert calls == before
    intent.refresh_from_db()
    assert intent.status == "recovery_needed"


def test_settle_no_effect_refuses_missing_or_empty_scope(launch_env, monkeypatch):
    """Empty or missing request['scope'] must refuse before any Orca call."""
    from hashlib import sha256

    from django_ergo.bots import agent_launches

    _, plugin, calls, _ = launch_env
    for idx, scope_val in enumerate([{}, None, {"agents": ["claude"]}]):
        intent = _make_launch_prepared_row(
            launch_env, monkeypatch, key=f"prep-empty-scope-{idx}"
        )
        req = dict(intent.request)
        if scope_val is None:
            req.pop("scope", None)
        else:
            req["scope"] = scope_val
        intent.request = req
        intent.spec_hash = sha256(json.dumps(req, sort_keys=True).encode()).hexdigest()
        intent.save(update_fields=["request", "spec_hash", "updated_at"])
        before = list(calls)
        with pytest.raises(ValueError, match="scope is missing or empty"):
            agent_launches.settle_no_effect(
                intent.pk,
                plugin,
                launch_key=intent.key,
                session_id=intent.session_id,
                reason="Empty scope",
            )
        assert calls == before


def test_settle_no_effect_checks_worker_list_retry_request_and_uncertain_responses(
    launch_env, monkeypatch, tmp_path
):
    """verify_no_task_for_launch queries worker-list, matches retry-request/worktree, and fails closed."""
    from django_ergo.bots import agent_launches

    wt = tmp_path / "wt-workers"
    wt.mkdir()
    ctx, plugin, calls, _ = launch_env
    intent = _make_launch_prepared_row(
        launch_env, monkeypatch, key="prep-workers", worktree_path=str(wt)
    )
    req_id = intent.evidence["worker_start_request_id"]
    assert req_id

    # 1. Matching retry-request in worker-list refuses.
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"workers": [{"dispatchId": "d1", "retryRequest": req_id}]}
        if args[:2] == ["orchestration", "worker-list"]
        else {"tasks": []},
    )
    with pytest.raises(ValueError, match="retry-request"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=intent.session_id,
            reason="Retry request match",
        )

    # 2. Unclaimed worker matching same worktree in worker-list refuses.
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {
            "workers": [
                {
                    "dispatchId": "d-orphan",
                    "taskId": "task-orphan",
                    "worktreeId": f"id:worktree::{wt}",
                }
            ]
        }
        if args[:2] == ["orchestration", "worker-list"]
        else {"tasks": []},
    )
    with pytest.raises(ValueError, match="matches this launch"):
        agent_launches.settle_no_effect(
            intent.pk,
            plugin,
            launch_key=intent.key,
            session_id=intent.session_id,
            reason="Worktree worker match",
        )

    # 3. Truncated / incomplete / failed worker-list fails closed.
    for bad_resp, match in [
        ({"workers": [], "truncated": True}, "truncated or paginated"),
        ({"unexpected": []}, "incomplete response"),
        ({"workers": ["not-a-dict"]}, "malformed worker entry"),
        ({"workers": [], "runId": "other-run"}, "expected 'run'"),
    ]:
        monkeypatch.setattr(
            plugin,
            "cli_json",
            lambda args, r=bad_resp: r
            if args[:2] == ["orchestration", "worker-list"]
            else {"tasks": []},
        )
        with pytest.raises((ValueError, TypeError), match=match):
            agent_launches.settle_no_effect(
                intent.pk,
                plugin,
                launch_key=intent.key,
                session_id=intent.session_id,
                reason="Uncertain worker-list",
            )

    # 4. Sibling claimed worker in the same run/worktree does NOT block settlement.
    AgentLaunch.objects.create(
        session=ctx.session,
        bot_name=ctx.bot.name,
        key="earlier-sibling",
        spec_hash="sibling",
        status="watching",
        handle={"task": "task-sibling", "dispatch": "d-sibling"},
    )
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {
            "workers": [
                {
                    "dispatchId": "d-sibling",
                    "taskId": "task-sibling",
                    "worktreeId": f"id:worktree::{wt}",
                    "retryRequest": "ergo-ws-different",
                }
            ]
        }
        if args[:2] == ["orchestration", "worker-list"]
        else {"tasks": []},
    )
    res = agent_launches.settle_no_effect(
        intent.pk,
        plugin,
        launch_key=intent.key,
        session_id=intent.session_id,
        reason="Sibling worker allowed",
    )
    assert res["status"] == "settled_no_effect"
    assert res["orca_check"]["workers_checked"] == 1
    assert req_id in res["orca_check"]["checked_request_ids"]


def test_settle_no_effect_after_483_detach_preserves_user_hooks(
    predispatch_env, monkeypatch, tmp_path
):
    """#483 detach on dispatch failure + #484 settlement both preserve user hooks."""
    from django_ergo.bots import agent_launches
    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE

    wt = tmp_path / "wt-483-real-detach"
    wt.mkdir()
    (wt / ".agents").mkdir()
    user_hook = {"user-custom": {"PreToolUse": [{"matcher": "custom"}]}}
    (wt / ".agents" / "hooks.json").write_text(json.dumps(user_hook))

    ctx, plugin, calls, _ = predispatch_env
    monkeypatch.setattr(plugin, "files_host", "")
    place = plugin.environment or "local"
    meta = dict(ctx.session.metadata or {})
    meta["orca"] = {place: {"mailbox": "mailbox", "run": "run"}}
    ctx.session.metadata = meta
    ctx.session.save(update_fields=["metadata"])
    monkeypatch.setattr(
        plugin,
        "resolved_worktree",
        lambda _: (f"id:worktree::{wt}", str(wt)),
    )
    monkeypatch.setattr(plugin, "seed_agy_trust", lambda *_: None)
    monkeypatch.setattr(plugin, "attach_worker_chat_tools", lambda *_: [])
    monkeypatch.setattr(
        plugin,
        "dispatch",
        lambda *a, **kw: (_ for _ in ()).throw(ValueError("dispatch failed early")),
    )

    with pytest.raises(ValueError, match="dispatch failed early"):
        plugin.start_worker(
            ctx,
            "Checkin hook failure",
            f"path:{wt}",
            agent="antigravity",
            title="Hook test",
            launch_key="prep-483-real-detach",
        )

    intent = AgentLaunch.objects.get(key="prep-483-real-detach")
    assert intent.status == "recovery_needed"
    assert intent.evidence["phase"] == "launch_prepared"
    assert intent.handle.get("workspace_owner")
    assert "ergo-worker-checkin-hook.py" in (intent.handle.get("checkin_files") or [])
    # #483 detach already removed the marker and check-in script, preserving the user hook.
    assert not (wt / CHAT_TOOLS_OWNER_FILE).exists()
    assert not (wt / "ergo-worker-checkin-hook.py").exists()
    assert json.loads((wt / ".agents" / "hooks.json").read_text()) == user_hook

    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"workers": []}
        if args[:2] == ["orchestration", "worker-list"]
        else {"tasks": []},
    )
    result = agent_launches.settle_no_effect(
        intent.pk,
        plugin,
        launch_key=intent.key,
        session_id=intent.session_id,
        reason="483 detach already cleaned Ergo hooks",
        settled_by="operator",
    )
    assert result["status"] == "settled_no_effect"
    assert result["local_residue"]["owner_marker"] is None
    assert result["local_residue"]["removed"] == []
    assert result["local_residue"]["pruned"] == []
    assert json.loads((wt / ".agents" / "hooks.json").read_text()) == user_hook


def test_settle_no_effect_482_fallback_and_fence_integration(
    predispatch_env, monkeypatch, tmp_path
):
    """#482 fallback refuses settled_no_effect before routing; agy_starting fallback row stays unsettled."""
    from django_ergo.bots import agent_launches
    from django_ergo.bots import pools
    from django_ergo.conversation.models import RouteDecision

    ctx, plugin, calls, _ = predispatch_env
    place = plugin.environment or "local"
    meta = dict(ctx.session.metadata or {})
    meta["orca"] = {place: {"mailbox": "mailbox", "run": "run"}}
    ctx.session.metadata = meta
    ctx.session.save(update_fields=["metadata"])

    # 1. An agy_starting row with #482 provider_fallbacks evidence is refused without mutation.
    agy_intent = _fail_agy_predispatch(predispatch_env, key="agy-482-fallback")
    agy_intent.evidence = {
        **agy_intent.evidence,
        "provider_fallbacks": [
            {"kind": "agy_starting_auto_fallback", "attempt_seq": 2}
        ],
    }
    agy_intent.save(update_fields=["evidence", "updated_at"])
    before_calls = list(calls)
    with pytest.raises(ValueError, match="task|phase"):
        agent_launches.settle_no_effect(
            agy_intent.pk,
            plugin,
            launch_key=agy_intent.key,
            session_id=agy_intent.session_id,
            reason="Must refuse agy_starting fallback row",
        )
    assert calls == before_calls
    agy_intent.refresh_from_db()
    assert agy_intent.status == "recovery_needed"
    assert len(agy_intent.evidence["provider_fallbacks"]) == 1

    # 2. A settled_no_effect row refuses #482 ProviderFallback before dry-run routing.
    wt = tmp_path / "wt-482-settled"
    wt.mkdir()
    prep = _make_launch_prepared_row(
        predispatch_env, monkeypatch, key="prep-482-settled", worktree_path=str(wt)
    )
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"workers": []}
        if args[:2] == ["orchestration", "worker-list"]
        else {"tasks": []},
    )
    agent_launches.settle_no_effect(
        prep.pk,
        plugin,
        launch_key=prep.key,
        session_id=prep.session_id,
        reason="Settle before fallback attempt",
    )
    decisions_before = RouteDecision.objects.count()
    select_calls = []
    monkeypatch.setattr(pools, "select_agent", lambda *a, **kw: select_calls.append(kw))
    with pytest.raises(ValueError, match="settled_no_effect"):
        plugin.recover_launch(
            ctx,
            "prep-482-settled",
            agent="codex",
            reason="Attempt fallback on settled row",
        )
    assert select_calls == []
    assert RouteDecision.objects.count() == decisions_before
    prep.refresh_from_db()
    assert agent_launches._holds_fence(prep) is False
