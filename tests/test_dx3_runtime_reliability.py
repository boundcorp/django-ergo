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
                    "worktreeId": "id:worktree::/work",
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


def test_rearmed_expired_live_watch_delivers_live_and_second_expiry_notifications(
    live,  # noqa: F811
    tmp_path,
):
    """P1-1 regression: re-arming an EXPIRED LiveWatch must distinguish settlement
    cycles/statuses so subsequent EXPIRED and LIVE notifications are never dropped."""
    live.DJANGO_ERGO = {**live.DJANGO_ERGO, "LIVE_WATCH_EVENT_SETTLE": True}
    _, session = lw_chat(tmp_path, username="rearm-cycle-owner")
    lw_roll(OLD)

    w, created = live_watch.watch(session, NEW, hours=1)
    assert created
    first_deadline = w.expires_at + live_watch.timedelta(minutes=5)
    assert live_watch.check_due(now=first_deadline) == [str(w.id)]
    assert len(lw_events(session)) == 1
    assert lw_events(session)[0].metadata["live_watch_status"] == "expired"

    # Re-arm and expire a second time: second EXPIRED event must still deliver.
    w2, rearmed = live_watch.watch(session, NEW, hours=1, now=first_deadline)
    assert rearmed and w2.id == w.id
    second_deadline = w2.expires_at + live_watch.timedelta(minutes=5)
    assert live_watch.check_due(now=second_deadline) == [str(w.id)]
    msgs_after_second_expiry = lw_events(session)
    assert len(msgs_after_second_expiry) == 2
    assert msgs_after_second_expiry[1].metadata["live_watch_status"] == "expired"

    # Re-arm a third time and transition to LIVE via report + withdraw.
    w3, rearmed2 = live_watch.watch(session, NEW, hours=2, now=second_deadline)
    assert rearmed2 and w3.id == w.id
    lw_roll(NEW)
    for role in ROLES:
        live_watch.withdraw(f"{role}-new")

    w3.refresh_from_db()
    assert w3.status == "live"
    msgs = lw_events(session)
    assert len(msgs) == 3
    assert msgs[-1].metadata["live_watch_status"] == "live"
    assert "is live" in msgs[-1].text


@pytest.mark.parametrize("dispatch_status", ["abandoned", "cancelled"])
def test_abandoned_and_cancelled_dispatch_without_worker_done_fail_and_preserve_fence(
    launch_env,  # noqa: F811
    monkeypatch,
    dispatch_status,
):
    """P1-2 regression: Orca dispatch status abandoned/cancelled without a worker_done
    report must fail the Ergo Worker (never COMPLETED) and preserve the workspace fence
    when terminalResource or descendants remain."""
    _, plugin, _, _ = launch_env
    started = start(launch_env, f"settled-no-report-{dispatch_status}")
    worker = Worker.objects.get(pk=started["id"])
    intent = AgentLaunch.objects.get(key=f"settled-no-report-{dispatch_status}")
    dispatch_id = intent.handle["dispatch"]
    wctx = _FakeWorkerCtx(worker)
    release_calls = []

    def cli(args):
        if args[:2] == ["orchestration", "worker-release"]:
            release_calls.append(args)
            return {}
        if args[:2] == ["orchestration", "worker-stop"]:
            return {}
        if args[:2] == ["orchestration", "worker-show"]:
            return {
                "dispatch": {
                    "id": dispatch_id,
                    "task_id": intent.handle["task"],
                    "run_id": intent.handle["run"],
                    "status": dispatch_status,
                    "assignee_handle": "term_1",
                },
                "worker": {
                    "state": dispatch_status,
                    "worktreeId": intent.handle["worktree"],
                    "agent_terminal_handle": "term_1",
                },
                "observation": {"status": "exited"},
                "terminalResource": {
                    "id": "wtr_retained_p1",
                    "kind": "external_terminal",
                    "releaseState": "not_requested",
                },
            }
        if args[:2] == ["orchestration", "inbox"]:
            return {"messages": []}
        if args[:2] == ["terminal", "show"]:
            return {"terminal": {"connected": False, "paneRuntimeId": -1}}
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    monkeypatch.setattr(plugin, "scan_usage", lambda *a, **kw: None)
    checked = plugin.check(wctx, intent.handle)
    assert checked.status == "failed"
    assert dispatch_status in checked.error
    if dispatch_status == "abandoned":
        # P3-1: _settled_check skips worker-release when worker.state == abandoned.
        assert release_calls == []

    # Simulate _finish failing the worker -> replacement start must stay fenced!
    Worker.objects.filter(pk=worker.pk).update(status=WorkerStatus.FAILED)
    with pytest.raises(LaunchFencedError, match="wtr_retained_p1"):
        start(launch_env, f"replace-{dispatch_status}")

    # Defense-in-depth: even if a Worker row was COMPLETED with abandoned status,
    # _holds_fence still enforces verify_external_release.
    Worker.objects.filter(pk=worker.pk).update(
        status=WorkerStatus.COMPLETED,
        result={"status": "abandoned", "report": ""},
    )
    with pytest.raises(LaunchFencedError, match="wtr_retained_p1"):
        start(launch_env, f"replace-completed-{dispatch_status}")


def test_worker_show_full_always_used_even_when_basic_observation_present(
    launch_env,  # noqa: F811
    monkeypatch,
):
    """P2-1 regression: check() and inspect_dispatch_outcome() must always use
    worker-show --full so projection.liveness and terminalResource are never missed."""
    _, plugin, calls, _ = launch_env
    started = start(launch_env, "always-full-show")
    worker = Worker.objects.get(pk=started["id"])
    intent = AgentLaunch.objects.get(key="always-full-show")
    dispatch_id = intent.handle["dispatch"]
    wctx = _FakeWorkerCtx(worker)

    def cli(args):
        calls.append(args)
        if args[:2] == ["orchestration", "worker-show"]:
            if "--full" not in args:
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
                        "worktreeId": intent.handle["worktree"],
                        "agent_terminal_handle": "term_1",
                    },
                    "observation": {"status": "exited"},
                }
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
                    "worktreeId": intent.handle["worktree"],
                    "agent_terminal_handle": "term_1",
                },
                "observation": {"status": "exited"},
                "projection": {"liveness": {"verdict": "live"}},
                "terminalResource": {
                    "id": "wtr_live",
                    "releaseState": "not_requested",
                },
            }
        if args[:2] == ["orchestration", "inbox"]:
            return {"messages": []}
        if args[:2] == ["orchestration", "worker-read"]:
            return {"terminal": {"tail": []}}
        if args[:2] == ["terminal", "read"]:
            return {"terminal": {"tail": ["working"]}}
        if args[:2] == ["terminal", "show"]:
            return {"terminal": {"connected": False, "paneRuntimeId": -1}}
        if args[:2] == ["orchestration", "worker-abandon"]:
            msg = "worker-abandon must not run when --full reports live projection"
            raise AssertionError(msg)
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    monkeypatch.setattr(plugin, "scan_usage", lambda *a, **kw: None)
    checked = plugin.check(wctx, intent.handle)
    assert checked.status == "running"
    assert _reconcile_calls(calls) == []
    assert any(
        c[:2] == ["orchestration", "worker-show"] and "--full" in c for c in calls
    )

    # Direct reconcile_exited_stop_unknown with a non-full shown dict also fetches --full.
    non_full = {
        "dispatch": {
            "id": dispatch_id,
            "task_id": intent.handle["task"],
            "run_id": intent.handle["run"],
            "status": "dispatched",
        },
        "worker": {
            "state": "stop_unknown",
            "worktreeId": intent.handle["worktree"],
            "agent_terminal_handle": "term_1",
        },
        "observation": {"status": "exited"},
    }
    rec = plugin.reconcile_exited_stop_unknown(
        dispatch_id, handle=intent.handle, shown=non_full
    )
    assert rec["reconciled"] is False
    assert rec["outcome"]["is_live"] is True
    assert _reconcile_calls(calls) == []


def _partial_worker_show_payload(
    dispatch_id: str, handle: dict, missing_field: str, *, settled: bool
) -> dict:
    dispatch_obj = {
        "id": dispatch_id,
        "task_id": handle["task"],
        "run_id": handle["run"],
        "status": "failed" if settled else "dispatched",
        "assignee_handle": "term_1",
    }
    worker_obj = {
        "state": "failed" if settled else "stop_unknown",
        "worktreeId": handle["worktree"],
        "agent_terminal_handle": "term_1",
    }
    payload: dict = {
        "dispatch": dispatch_obj,
        "worker": worker_obj,
        "observation": {"status": "exited"},
    }
    if missing_field == "task_id":
        dispatch_obj.pop("task_id")
    elif missing_field == "run_id":
        dispatch_obj.pop("run_id")
    elif missing_field == "worktreeId":
        worker_obj.pop("worktreeId")
    elif missing_field == "terminal_handle":
        worker_obj.pop("agent_terminal_handle")
        dispatch_obj.pop("assignee_handle")
    elif missing_field == "observation":
        payload.pop("observation")
    elif missing_field == "observation_unknown":
        payload["observation"] = {"status": "unknown"}
    return payload


@pytest.mark.parametrize(
    "missing_field",
    [
        "task_id",
        "run_id",
        "worktreeId",
        "terminal_handle",
        "observation",
        "observation_unknown",
    ],
)
def test_partial_worker_show_identity_and_observation_fail_closed(
    launch_env,  # noqa: F811
    monkeypatch,
    missing_field,
):
    """P2-2 regression: missing/partial identity or observation fields must fail
    closed for both reconcile_exited_stop_unknown and verify_external_release."""
    _, plugin, calls, _ = launch_env
    started = start(launch_env, f"partial-{missing_field}")
    Worker.objects.filter(pk=started["id"]).update(status=WorkerStatus.FAILED)
    intent = AgentLaunch.objects.get(key=f"partial-{missing_field}")
    dispatch_id = intent.handle["dispatch"]
    state = {"settled": False}

    def cli(args):
        calls.append(args)
        if args[:2] == ["orchestration", "worker-show"]:
            return _partial_worker_show_payload(
                dispatch_id, intent.handle, missing_field, settled=state["settled"]
            )
        if args[:2] == ["terminal", "show"]:
            if missing_field in ("observation", "observation_unknown"):
                msg = "terminal_handle_stale"
                raise ValueError(msg)
            return {"terminal": {"connected": False, "paneRuntimeId": -1}}
        if args[:2] == ["orchestration", "worker-abandon"]:
            msg = "worker-abandon must not run on partial worker-show"
            raise AssertionError(msg)
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    rec = plugin.reconcile_exited_stop_unknown(dispatch_id, handle=intent.handle)
    assert rec["reconciled"] is False
    assert _reconcile_calls(calls) == []

    state["settled"] = True
    assert verify_external_release(intent, plugin) is False
    with pytest.raises(LaunchFencedError, match="Workspace already has an active"):
        start(launch_env, f"replace-partial-{missing_field}")


def test_truthful_launch_receipt_on_watch_needed_and_concurrent_launch(
    launch_env,  # noqa: F811
):
    """P2-3 regression: start_worker and recover_launch derive fresh_launch and
    idempotent_receipt from the locked transaction outcome, including watch_needed
    recovery and concurrent same-key launch races."""
    ctx, plugin, calls, _ = launch_env
    first = start(launch_env, "watch-needed-receipt")
    intent = AgentLaunch.objects.get(key="watch-needed-receipt")
    intent.status = "watch_needed"
    intent.worker = None
    intent.save(update_fields=["status", "worker"])
    Worker.objects.filter(pk=first["id"]).delete()

    before = list(calls)
    res = plugin.start_worker(
        ctx,
        "Fix one thing",
        "path:/work",
        launch_key="watch-needed-receipt",
    )
    assert calls == before
    assert res["fresh_launch"] is False
    assert res["idempotent_receipt"] is True
    assert res["recovered"] is True

    # recover_launch on watch_needed also reports fresh_launch=False, recovered=True.
    intent2 = AgentLaunch.objects.get(key="watch-needed-receipt")
    w_id = intent2.worker_id
    intent2.status = "watch_needed"
    intent2.worker = None
    intent2.save(update_fields=["status", "worker"])
    Worker.objects.filter(pk=w_id).delete()
    rec = plugin.recover_launch(ctx, "watch-needed-receipt")
    assert calls == before
    assert rec["recovered"] is True
    assert rec["fresh_launch"] is False
    assert rec["idempotent_receipt"] is True


def test_concurrent_same_key_start_worker_never_reports_two_fresh_launches(
    launch_env,  # noqa: F811
    monkeypatch,
):
    """P2-3 regression: under concurrent same-key start_worker calls, at most one
    caller may report fresh_launch=True."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from django.db import close_old_connections

    ctx, plugin, _, _ = launch_env
    entered = threading.Event()
    release = threading.Event()
    original_dispatch = plugin.dispatch

    def slow_dispatch(*args, **kwargs):
        entered.set()
        release.wait(timeout=5)
        return original_dispatch(*args, **kwargs)

    monkeypatch.setattr(plugin, "dispatch", slow_dispatch)

    def call_start():
        try:
            return plugin.start_worker(
                ctx,
                "Concurrent start",
                "path:/work",
                launch_key="concurrent-same-key",
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(call_start)
        assert entered.wait(timeout=5)
        # Second caller arrives while first is mid-launch; release first after second
        # begins so we test racing admission/receipt.
        f2 = pool.submit(call_start)
        release.set()
        outcomes = []
        for f in (f1, f2):
            try:
                outcomes.append(("ok", f.result()))
            except Exception as exc:  # noqa: BLE001 — racing caller may fence
                outcomes.append(("err", exc))

    ok_results = [val for kind, val in outcomes if kind == "ok"]
    assert len(ok_results) >= 1
    assert sum(1 for r in ok_results if r["fresh_launch"]) == 1
    # A sequential replay immediately after reports idempotent_receipt=True, fresh_launch=False.
    replay = plugin.start_worker(
        ctx,
        "Concurrent start",
        "path:/work",
        launch_key="concurrent-same-key",
    )
    assert replay["fresh_launch"] is False
    assert replay["idempotent_receipt"] is True


def test_live_watch_heartbeat_change_filter_and_durable_delivery_registry_safety(
    live,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """P2-4 regression: steady-state report() heartbeats skip settle_ready_watches;
    without THREAD_MESSAGE_RUNNER or loaded bot registry, report()/withdraw()/notify()
    never strand or fail a watch notification; notify() refreshes on concurrent settle."""
    live.DJANGO_ERGO = {**live.DJANGO_ERGO, "LIVE_WATCH_EVENT_SETTLE": True}
    bot, session = lw_chat(tmp_path, username="hb-owner")
    live_watch.watch(session, NEW, note="change-filter")

    settle_calls = []
    real_settle_ready = live_watch.settle_ready_watches

    def tracked_settle_ready(*args, **kwargs):
        settle_calls.append((args, kwargs))
        return real_settle_ready(*args, **kwargs)

    monkeypatch.setattr(live_watch, "settle_ready_watches", tracked_settle_ready)

    # First report (new row) triggers check; steady-state repeat heartbeat does not.
    live_watch.report("web-1", ["web"], NEW, ready=True)
    assert len(settle_calls) == 1
    live_watch.report("web-1", ["web"], NEW, ready=True)
    assert len(settle_calls) == 1  # unchanged keepalive skipped!

    # Readiness transition (False -> True) triggers check.
    live_watch.report("beat-1", ["beat"], NEW, ready=False)
    assert len(settle_calls) == 1
    live_watch.report("beat-1", ["beat"], NEW, ready=True)
    assert len(settle_calls) == 2

    # Without THREAD_MESSAGE_RUNNER and with bot absent from registry/KNOWN_BOTS,
    # event-driven settlement must NOT strand or fail the watch.
    monkeypatch.setattr(live_watch, "settle_ready_watches", real_settle_ready)
    live.DJANGO_ERGO = {
        **live.DJANGO_ERGO,
        "THREAD_MESSAGE_RUNNER": None,
        "LIVE_WATCH_EVENT_SETTLE": True,
    }
    messaging.KNOWN_BOTS.pop(bot.name, None)
    lw_roll(NEW, roles=["celery", "bots", "bot-tasks"])
    w = LiveWatch.objects.get(session=session, revision=NEW)
    assert w.status == "pending"
    assert lw_events(session) == []

    # Once a bot registry is configured via webhooks, event settlement succeeds.
    from django_ergo.bots import webhooks

    class _FakeReg:
        def __contains__(self, name):
            return name == bot.name

        def get(self, name):
            return bot

    webhooks.set_registry(_FakeReg())
    try:
        # Mark one role stale so the fresh report triggers change-filtered settlement.
        from django_ergo.conversation.models import RuntimeReport

        RuntimeReport.objects.filter(role="web").update(
            seen_at=timezone.now() - live_watch.timedelta(minutes=10)
        )
        # Prevent daemon thread from calling real engine in test: use record_message.
        live.DJANGO_ERGO = {
            **live.DJANGO_ERGO,
            "THREAD_MESSAGE_RUNNER": "tests.test_bots.record_message",
        }
        live_watch.report("web-1", ["web"], NEW, ready=True)
        w.refresh_from_db()
        assert w.status == "live"
        assert len(lw_events(session)) == 1
    finally:
        webhooks.set_registry(None)

    # live_toolkit.notify refreshes from DB if settle() returned None (concurrent win).
    other_session = bot.sessions().create(
        user=session.user, bot_name=bot.name, metadata={"bot_role": "main"}
    )
    monkeypatch.setattr(live_watch, "settle", lambda *a, **kw: None)
    kit = live_watch.live_toolkit(
        ToolContext(bot=bot, session=other_session, user=session.user)
    )
    out = json.loads(kit.execute_tool("ergo_notify_when_live", {"revision": NEW}))
    assert out["watch"]["status"] == "pending"


def test_p3_blocker_persistence_and_stale_block_clearing(
    launch_env,  # noqa: F811
    monkeypatch,
):
    """P3-2 regression: _release_settled_fences persists stop_unknown unreconciled
    reason and verify_external_release clears stale block when worker is live."""
    _ctx, plugin, _, _ = launch_env
    first = start(launch_env, "p3-fence-1")
    Worker.objects.filter(pk=first["id"]).update(status=WorkerStatus.CANCELLED)
    intent = AgentLaunch.objects.get(key="p3-fence-1")
    dispatch_id = intent.handle["dispatch"]

    def cli_gone(args):
        if args[:2] == ["orchestration", "worker-show"]:
            return {
                "dispatch": {
                    "id": dispatch_id,
                    "task_id": intent.handle["task"],
                    "run_id": intent.handle["run"],
                    "status": "dispatched",
                    "assignee_handle": "term_gone",
                },
                "worker": {
                    "state": "stop_unknown",
                    "stage": "stop_outcome_unknown",
                    "last_error": "tab_not_found",
                    "worktreeId": intent.handle["worktree"],
                    "agent_terminal_handle": "term_gone",
                },
                "observation": {"status": "exited"},
            }
        if args[:2] == ["terminal", "show"]:
            msg = "terminal_handle_stale"
            raise ValueError(msg)
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli_gone)
    with pytest.raises(LaunchFencedError) as exc_info:
        start(launch_env, "p3-fence-2")
    assert "missing terminal alone" in str(exc_info.value)
    intent.refresh_from_db()
    assert (
        intent.evidence["external_release_blocked"]["kind"]
        == "stop_unknown_unreconciled"
    )

    def cli_live(args):
        if args[:2] == ["orchestration", "worker-show"]:
            return {
                "dispatch": {
                    "id": dispatch_id,
                    "task_id": intent.handle["task"],
                    "run_id": intent.handle["run"],
                    "status": "dispatched",
                    "assignee_handle": "term_live",
                },
                "worker": {
                    "state": "running",
                    "worktreeId": intent.handle["worktree"],
                    "agent_terminal_handle": "term_live",
                },
                "observation": {"status": "running"},
                "projection": {"liveness": {"verdict": "live"}},
            }
        if args[:2] == ["terminal", "show"]:
            return {"terminal": {"connected": True, "paneRuntimeId": 5}}
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli_live)
    assert verify_external_release(intent, plugin) is False
    intent.refresh_from_db()
    assert "external_release_blocked" not in intent.evidence


def test_p3_end_worker_already_settled_abandoned_message(
    launch_env,  # noqa: F811
    monkeypatch,
):
    """P3-1 regression: end_worker with empty status on already-abandoned dispatch
    reports already settled instead of stop_unknown not abandoned."""
    _ctx, plugin, _, _ = launch_env
    start(launch_env, "p3-end-1")
    intent = AgentLaunch.objects.get(key="p3-end-1")
    dispatch_id = intent.handle["dispatch"]

    def cli_abandoned(args):
        if args[:2] == ["orchestration", "worker-stop"]:
            msg = f"Dispatch {dispatch_id} is abandoned."
            raise OrcaError(msg, "dispatch_inactive")
        if args[:2] == ["orchestration", "worker-show"]:
            return {
                "dispatch": {
                    "id": dispatch_id,
                    "task_id": intent.handle["task"],
                    "run_id": intent.handle["run"],
                    "status": "failed",
                    "assignee_handle": "term_1",
                },
                "worker": {
                    "state": "abandoned",
                    "worktreeId": intent.handle["worktree"],
                    "agent_terminal_handle": "term_1",
                },
                "observation": {"status": "exited"},
            }
        if args[:2] == ["terminal", "show"]:
            return {"terminal": {"connected": False, "paneRuntimeId": -1}}
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli_abandoned)
    note = plugin.end_worker(dispatch_id, "", intent.handle)
    assert "already settled" in note
    assert "not abandoned" not in note
