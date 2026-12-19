"""DX3 runtime reliability regressions (all Orca/process effects are fakes)."""

from __future__ import annotations

import json

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.utils import timezone

from django_ergo.bots import live_watch
from django_ergo.bots import messaging
from django_ergo.bots import orchestrator
from django_ergo.bots import workers as bot_workers
from django_ergo.bots.agent_launches import LaunchFencedError
from django_ergo.bots.agent_launches import verify_external_release
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.models import AgentLaunch
from django_ergo.conversation.models import LiveWatch
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import Worker
from django_ergo.conversation.models import WorkerStatus
from django_ergo.plugins.orca import OrcaError
from tests.test_agent_launches import launch_env  # noqa: F401
from tests.test_agent_launches import start
from tests.test_bot_workers import workers  # noqa: F401
from tests.test_bots import SENT
from tests.test_bots import make_bot
from tests.test_live_watch import NEW
from tests.test_live_watch import OLD
from tests.test_live_watch import ROLES
from tests.test_live_watch import chat as lw_chat
from tests.test_live_watch import events as lw_events
from tests.test_live_watch import live  # noqa: F401
from tests.test_live_watch import roll as lw_roll

pytestmark = pytest.mark.django_db(transaction=True)
User = get_user_model()


class _FakeWorkerCtx:
    def __init__(self, worker, state=None):
        self.worker = worker
        self.state = dict(state if state is not None else (worker.state or {}))
        self.stopping = False
        self.progress_notes = []

    def progress(self, text):
        self.progress_notes.append(text)

    def activity(self, *args, **kwargs):
        self.state["activity"] = {"args": args, "kwargs": kwargs}


def _reconcile_calls(calls):
    return [c for c in calls if c[:2] == ["orchestration", "worker-abandon"]]


def test_stop_unknown_conclusively_exited_reconciles_via_worker_abandon(
    launch_env,  # noqa: F811
    monkeypatch,
):
    """Incident ctx_3322cc057f0c: worker-stop refuses stop_unknown, release refuses
    stop_unknown and abandoned, and conclusively exited assignment reconciles via
    supported worker-abandon scoped to exact dispatch identity."""
    _ctx, plugin, calls, _ = launch_env
    started = start(launch_env, "apple-review-1")
    dispatch_id = started["orca"]["dispatch"]
    intent = AgentLaunch.objects.get(key="apple-review-1")
    original = plugin.cli_json

    def cli(args):
        calls.append(args)
        if args[:2] == ["orchestration", "worker-stop"]:
            msg = f"Dispatch {dispatch_id} cannot stop from stop_unknown."
            raise OrcaError(msg, "dispatch_inactive")
        if args[:2] == ["orchestration", "worker-release"]:
            msg = f"Dispatch {dispatch_id} is abandoned; only a succeeded or failed worker can release."
            raise OrcaError(msg, "dispatch_inactive")
        if args[:2] == ["orchestration", "worker-show"]:
            return {
                "dispatch": {
                    "id": dispatch_id,
                    "task_id": intent.handle["task"],
                    "run_id": intent.handle["run"],
                    "status": "dispatched",
                    "assignee_handle": "term_208c3afa",
                },
                "worker": {
                    "state": "stop_unknown",
                    "stage": "stop_outcome_unknown",
                    "last_error": "tab_not_found",
                    "worktreeId": "id:worktree::/work",
                    "agent_terminal_handle": "term_208c3afa",
                },
                "observation": {"status": "exited"},
                "terminalResource": {
                    "id": "wtr_5c7c39589cbb",
                    "kind": "external_terminal",
                    "releaseState": "not_requested",
                },
            }
        if args[:2] == ["terminal", "show"]:
            return {"terminal": {"connected": False, "paneRuntimeId": -1}}
        if args[:2] == ["orchestration", "worker-abandon"]:
            assert args[args.index("--dispatch") + 1] == dispatch_id
            assert "--retry-request" in args
            return {
                "dispatchId": dispatch_id,
                "state": "abandoned",
                "alreadySettled": False,
                "processAction": "none",
            }
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    note = plugin.end_worker(dispatch_id, "dispatched", intent.handle)
    assert "worker-abandon" in note
    assert len(_reconcile_calls(calls)) == 1
    assert not any(c[:2] == ["orchestration", "worker-release"] for c in calls)

    # Calling end_worker when status is already abandoned never calls worker-release.
    before = len(calls)
    abandoned_note = plugin.end_worker(dispatch_id, "abandoned", intent.handle)
    assert "abandoned" in abandoned_note.lower()
    assert not any(c[:2] == ["orchestration", "worker-release"] for c in calls[before:])


def test_check_reconciles_conclusively_exited_stop_unknown_dispatch(
    launch_env,  # noqa: F811
    monkeypatch,
):
    """OrcaPlugin.check reconciles a stuck stop_unknown dispatch when observation and
    terminal both confirm exit."""
    _, plugin, calls, _ = launch_env
    started = start(launch_env, "check-stop-unknown")
    worker = Worker.objects.get(pk=started["id"])
    dispatch_id = started["orca"]["dispatch"]
    intent = AgentLaunch.objects.get(key="check-stop-unknown")
    wctx = _FakeWorkerCtx(worker)

    def cli(args):
        calls.append(args)
        if args[:2] == ["orchestration", "worker-show"]:
            return {
                "dispatch": {
                    "id": dispatch_id,
                    "task_id": intent.handle["task"],
                    "run_id": intent.handle["run"],
                    "status": "dispatched",
                },
                "worker": {
                    "state": "stop_unknown",
                    "stage": "stop_outcome_unknown",
                    "last_error": "tab_not_found",
                    "agent_terminal_handle": "term_exited",
                },
                "observation": {"status": "exited"},
            }
        if args[:2] == ["orchestration", "inbox"]:
            return {"messages": []}
        if args[:2] == ["orchestration", "worker-read"]:
            return {"terminal": {"tail": []}}
        if args[:2] == ["terminal", "show"]:
            return {"terminal": {"connected": False, "paneRuntimeId": -1}}
        if args[:2] == ["orchestration", "worker-abandon"]:
            return {"dispatchId": dispatch_id, "state": "abandoned"}
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    monkeypatch.setattr(plugin, "scan_usage", lambda *a, **kw: None)
    checked = plugin.check(wctx, intent.handle)
    assert checked.status == "failed"
    assert "worker-abandon" in checked.error
    assert len(_reconcile_calls(calls)) == 1


def _non_conclusive_shown(case, dispatch_id, intent):
    obs = (
        "live"
        if case == "live_worker"
        else ("unknown" if case == "missing_terminal_uncertain_obs" else "exited")
    )
    return {
        "dispatch": {
            "id": "ctx_other" if case == "identity_mismatch_dispatch" else dispatch_id,
            "task_id": "task_wrong"
            if case == "identity_mismatch_task"
            else intent.handle["task"],
            "run_id": intent.handle["run"],
            "status": "dispatched",
        },
        "worker": {
            "state": "stop_unknown",
            "stage": "stop_outcome_unknown",
            "last_error": "tab_not_found",
            "agent_terminal_handle": "term_1",
        },
        "observation": {"status": obs},
        "projection": {
            "liveness": {"verdict": "live" if case == "live_worker" else "unknown"}
        },
    }


def _non_conclusive_terminal(case):
    if case == "live_worker":
        return {"terminal": {"connected": True, "paneRuntimeId": 99}}
    if case in ("missing_terminal_alone", "missing_terminal_uncertain_obs"):
        msg = "terminal_handle_stale"
        raise ValueError(msg)
    return {"terminal": {"connected": False, "paneRuntimeId": -1}}


def _non_conclusive_cli(case, dispatch_id, intent, calls, original):
    def cli(args):
        calls.append(args)
        cmd = tuple(args[:2])
        if cmd == ("orchestration", "worker-stop"):
            msg = f"Dispatch {dispatch_id} cannot stop from stop_unknown."
            raise OrcaError(msg, "dispatch_inactive")
        if cmd == ("orchestration", "worker-show"):
            return _non_conclusive_shown(case, dispatch_id, intent)
        if cmd == ("terminal", "show"):
            return _non_conclusive_terminal(case)
        if cmd == ("orchestration", "inbox"):
            return {"messages": []}
        if cmd in (("orchestration", "worker-read"), ("terminal", "read")):
            return {"terminal": {"tail": []}}
        if cmd == ("orchestration", "worker-abandon"):
            msg = "worker-abandon must never run for non-conclusive case"
            raise AssertionError(msg)
        return original(args)

    return cli


@pytest.mark.parametrize(
    "case",
    [
        "live_worker",
        "missing_terminal_alone",
        "missing_terminal_uncertain_obs",
        "identity_mismatch_task",
        "identity_mismatch_dispatch",
    ],
)
def test_never_blindly_abandon_and_preserve_fence_on_live_uncertain_missing_or_mismatch(
    launch_env,  # noqa: F811
    monkeypatch,
    case,
):
    """Live, uncertain, missing-terminal (gone/tab_not_found), and identity-mismatched
    assignments must NEVER be abandoned and must preserve workspace fences."""
    _ctx, plugin, calls, _ = launch_env
    started = start(launch_env, f"case-{case}")
    Worker.objects.filter(pk=started["id"]).update(status=WorkerStatus.CANCELLED)
    intent = AgentLaunch.objects.get(key=f"case-{case}")
    dispatch_id = intent.handle["dispatch"]

    monkeypatch.setattr(
        plugin,
        "cli_json",
        _non_conclusive_cli(case, dispatch_id, intent, calls, plugin.cli_json),
    )
    monkeypatch.setattr(plugin, "scan_usage", lambda *a, **kw: None)

    note = plugin.end_worker(dispatch_id, "dispatched", intent.handle)
    assert "not abandoned" in note
    assert _reconcile_calls(calls) == []

    # Check also surfaces actionable ambiguity (instead of abandoning) when missing/uncertain.
    if case in ("missing_terminal_alone", "missing_terminal_uncertain_obs"):
        worker = Worker.objects.get(pk=started["id"])
        wctx = _FakeWorkerCtx(worker)
        checked = plugin.check(wctx, intent.handle)
        assert checked.status == "running"
        assert any(q.id == f"stop-unknown:{dispatch_id}" for q in checked.questions)
        assert _reconcile_calls(calls) == []

    # Replacement start in same workspace remains fenced.
    with pytest.raises(LaunchFencedError, match="Workspace already has an active"):
        start(launch_env, f"replace-{case}")
    assert _reconcile_calls(calls) == []


def test_abandoned_with_retained_resource_and_sighuped_descendants_preserves_fence(
    launch_env,  # noqa: F811
    monkeypatch,
):
    """Incident 2 (ctx_1fc057e20801 / 7b23f614) & Incident 1 (ctx_3322cc057f0c):
    worker-abandon settles the dispatch (failed/abandoned), but retained external
    terminal resource and/or preview 'zsh: warning: 1 jobs SIGHUPed' is NOT
    automatic safe-to-retry proof; fence stays and ambiguity is surfaced."""
    _ctx, plugin, calls, _ = launch_env
    first = start(launch_env, "ci-repro-1")
    Worker.objects.filter(pk=first["id"]).update(status=WorkerStatus.CANCELLED)
    intent = AgentLaunch.objects.get(key="ci-repro-1")
    dispatch_id = intent.handle["dispatch"]
    original = plugin.cli_json

    def cli(args):
        calls.append(args)
        if args[:2] == ["orchestration", "worker-show"]:
            return {
                "dispatch": {
                    "id": dispatch_id,
                    "task_id": intent.handle["task"],
                    "run_id": intent.handle["run"],
                    "status": "failed",
                    "assignee_handle": "term_retained",
                },
                "worker": {
                    "state": "abandoned",
                    "worktreeId": "id:worktree::/work",
                    "agent_terminal_handle": "term_retained",
                },
                "observation": {"status": "exited"},
                "terminalResource": {
                    "id": "wtr_5c7c39589cbb",
                    "kind": "external_terminal",
                    "releaseState": "not_requested",
                },
            }
        if args[:2] == ["terminal", "show"]:
            return {
                "terminal": {
                    "connected": False,
                    "paneRuntimeId": -1,
                    "preview": "zsh: warning: 1 jobs SIGHUPed",
                }
            }
        return original(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    assert verify_external_release(intent, plugin) is False
    intent.refresh_from_db()
    assert "external_release" not in intent.evidence
    blocked = intent.evidence["external_release_blocked"]
    assert blocked["kind"] == "retained_or_ambiguous_effects"
    assert "wtr_5c7c39589cbb" in blocked["reason"]
    assert "SIGHUPed" in blocked["reason"]

    with pytest.raises(LaunchFencedError) as exc_info:
        start(launch_env, "ci-repro-replacement")
    assert "wtr_5c7c39589cbb" in str(exc_info.value)
    assert "SIGHUPed" in str(exc_info.value)
    assert Worker.objects.count() == 1


def test_recover_launch_settled_worker_never_claims_fresh_or_recovered(
    launch_env,  # noqa: F811
):
    """Incident ctx_3322cc057f0c (key 335c065a): recover_launch on an already-cancelled
    worker returns an explicit idempotent receipt (recovered=False, fresh_launch=False,
    already_settled=True), never claims fresh execution, and refuses fallback."""
    ctx, plugin, calls, _ = launch_env
    started = start(launch_env, "335c065a-a182-4495-a1b9-c5222bdc066e")
    assert started["fresh_launch"] is True
    assert started["idempotent_receipt"] is False
    Worker.objects.filter(pk=started["id"]).update(status=WorkerStatus.CANCELLED)

    before = list(calls)
    rec = plugin.recover_launch(ctx, "335c065a-a182-4495-a1b9-c5222bdc066e")
    assert rec["id"] == started["id"]
    assert rec["recovered"] is False
    assert rec["fresh_launch"] is False
    assert rec["idempotent_receipt"] is True
    assert rec["already_settled"] is True
    assert rec["existing_worker_status"] == WorkerStatus.CANCELLED
    assert "no fresh launch" in rec["note"].lower()
    assert calls == before

    # Same-key start_worker also marks idempotent settled receipt truthfully.
    replay = start(launch_env, "335c065a-a182-4495-a1b9-c5222bdc066e")
    assert replay["idempotent_receipt"] is True
    assert replay["fresh_launch"] is False
    assert replay["already_settled"] is True

    # Provider fallback on an already-registered worker must refuse.
    with pytest.raises(ValueError, match="already exists"):
        plugin.recover_launch(
            ctx,
            "335c065a-a182-4495-a1b9-c5222bdc066e",
            agent="claude",
            reason="try replacement",
        )


def test_stale_dispatch_worker_done_never_completes_replacement_on_same_task(
    launch_env,  # noqa: F811
    monkeypatch,
):
    """Late worker_done carrying an older dispatchId for the same taskId must not
    complete the current dispatch."""
    _, plugin, _, _ = launch_env
    start(launch_env, "stale-msg-filter")
    handle = AgentLaunch.objects.get(key="stale-msg-filter").handle
    current_dispatch = handle["dispatch"]
    task_id = handle["task"]
    run_id = handle["run"]

    stale_msg = {
        "id": "msg_old",
        "run_id": run_id,
        "type": "worker_done",
        "subject": "Old done",
        "body": "Old report",
        "sequence": 1,
        "payload": json.dumps({"taskId": task_id, "dispatchId": "ctx_previous"}),
    }
    current_status = {
        "id": "msg_cur",
        "run_id": run_id,
        "type": "status",
        "subject": "Alive",
        "body": "Working",
        "sequence": 2,
        "payload": json.dumps({"taskId": task_id, "dispatchId": current_dispatch}),
    }
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: (
            {"messages": [stale_msg, current_status]}
            if args[:2] == ["orchestration", "inbox"]
            else {}
        ),
    )
    filtered = plugin.run_messages(run_id, current_dispatch, task_id)
    assert [m["id"] for m in filtered] == ["msg_cur"]


def test_duplicate_completion_notices_prevented_across_retries_and_crashes(
    tmp_path, settings
):
    """Repeated _finish or _report_worker_result calls across retries/crashes must
    emit at most one completion ThreadMessage and one owner handoff ThreadMessage."""
    from django.conf import settings as django_settings

    SENT.clear()
    settings.DJANGO_ERGO = {
        **getattr(django_settings, "DJANGO_ERGO", {}),
        "THREAD_MESSAGE_RUNNER": "tests.test_bots.record_message",
    }
    bot, _ = make_bot(tmp_path)
    user = User.objects.create(username="dedup-owner")
    root = async_to_sync(bot.root_session)(user)
    ctx = ToolContext(bot=bot, session=root, user=user)
    sent = orchestrator.ergo_thread_send(
        ctx, thread="new", message="Run task", return_mode="record"
    )
    child = bot.sessions().get(id=sent["thread_id"])
    worker = Worker.objects.create(
        session=child,
        bot_name=bot.name,
        title="Build slice",
        function="task:noop",
        notify=True,
    )

    # Simulate crash/retry calling _finish twice for the same worker.
    bot_workers._finish(worker, "completed", {"ok": True}, "")
    bot_workers._finish(worker, "completed", {"ok": True}, "")
    finished_events = ThreadMessage.objects.filter(
        recipient_session=child,
        sender_session__isnull=True,
        metadata__worker=str(worker.pk),
        metadata__worker_finished=True,
    )
    assert finished_events.count() == 1

    # Simulate crash/retry calling _report_worker_result twice for the same worker.
    event_msg = finished_events.get()
    messaging._report_worker_result(child, event_msg, "Done once")
    messaging._report_worker_result(child, event_msg, "Done twice")
    owner_handoffs = ThreadMessage.objects.filter(
        sender_session=child,
        recipient_session=root,
        request_key=f"worker-result:{worker.pk}",
    )
    assert owner_handoffs.count() == 1


def test_event_driven_live_watch_shortens_handoff_respecting_exact_revision_and_dedup(
    live,  # noqa: F811
    tmp_path,
):
    """When LIVE_WATCH_EVENT_SETTLE is enabled, RuntimeReport ready/withdraw
    settles matching exact-revision watches immediately without beat polling,
    respects exact revision approval (never settles wrong revision or partial
    rollout), and deduplicates notifications."""
    live.DJANGO_ERGO = {**live.DJANGO_ERGO, "LIVE_WATCH_EVENT_SETTLE": True}
    bot, session = lw_chat(tmp_path, username="deploy-owner")
    lw_roll(OLD, pod="old")
    w, created = live_watch.watch(session, NEW, note="notify exact rev")
    assert created

    # Partial rollout: only web/celery report NEW; old pods still up -> NOT live.
    lw_roll(NEW, roles=["web", "celery"])
    assert lw_events(session) == []
    w.refresh_from_db()
    assert w.status == "pending"

    # Remaining roles report NEW ready, but old pods haven't withdrawn yet -> NOT live.
    lw_roll(NEW, roles=["bots", "bot-tasks", "beat"])
    assert lw_events(session) == []

    # Withdrawing the last old pod triggers immediate event-driven settlement!
    for role in ROLES:
        live_watch.withdraw(f"{role}-old")
    w.refresh_from_db()
    assert w.status == "live"
    assert len(lw_events(session)) == 1

    # Duplicate report / check_due / _send produces zero extra events.
    lw_roll(NEW, roles=["web"])
    assert live_watch.check_due() == []
    assert len(lw_events(session)) == 1

    # Wrong revision never settles exact watch for another SHA.
    other_sha = "d" * 40
    w2, _ = live_watch.watch(session, other_sha, note="wait for d")
    lw_roll(NEW, roles=ROLES)
    w2.refresh_from_db()
    assert w2.status == "pending"

    # Already-settled LIVE watch still rejects re-arming with the existing guard.
    kit = live_watch.live_toolkit(
        ToolContext(bot=bot, session=session, user=session.user)
    )
    with pytest.raises(ValueError, match="already told"):
        kit.execute_tool("ergo_notify_when_live", {"revision": NEW})

    # Watching a fresh exact revision already running settles on arm.
    w3_session = bot.sessions().create(
        user=session.user, bot_name=bot.name, metadata={"bot_role": "main"}
    )
    kit3 = live_watch.live_toolkit(
        ToolContext(bot=bot, session=w3_session, user=session.user)
    )
    res3 = json.loads(
        kit3.execute_tool(
            "ergo_notify_when_live", {"revision": NEW, "note": "already rolled"}
        )
    )
    assert res3["live_now"] is True
    assert res3["watch"]["status"] == "live"
    assert len(lw_events(w3_session)) == 1

    # Calling _send directly again cannot duplicate the LiveWatch ThreadMessage.
    w3 = LiveWatch.objects.get(id=res3["watch"]["id"])
    live_watch._send(w3, live_watch.verdict(NEW, now=timezone.now()), None)
    assert len(lw_events(w3_session)) == 1
