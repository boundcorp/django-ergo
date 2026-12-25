"""Unit tests for Orca coordinator_handle self-healing, non-sticky pre-dispatch
worker_error fence hygiene, agy 90s cold-start single retry, and ergo_bash_run 60s default.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model

from django_ergo.bots import agent_launches
from django_ergo.bots.agent_launches import AgyStartError
from django_ergo.bots.agent_launches import LaunchFencedError
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.models import AgentLaunch
from django_ergo.conversation.models import Worker
from django_ergo.plugins import bash as bash_mod
from django_ergo.plugins import orca as orca_mod
from tests.coding_subscriptions import CODEX_ONLY
from tests.coding_subscriptions import subscribe
from tests.test_antigravity import AGY_BARE_BOX
from tests.test_antigravity import AGY_READY
from tests.test_antigravity import AGY_SIGNED_OUT
from tests.test_antigravity import admitted_launch
from tests.test_bot_plugins import bash_bot
from tests.test_bot_plugins import orca_bot
from tests.test_bot_workers import workers  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


def _orca_session(tmp_path, monkeypatch, *, saved_mailbox=None, username="orca-dx"):
    subscribe(monkeypatch, CODEX_ONLY)
    bot, _, plugin = orca_bot(tmp_path)
    user = get_user_model().objects.create(username=username)
    session = async_to_sync(bot.main_session)(user)
    if saved_mailbox is not None:
        place = plugin.environment or "local"
        session.metadata = {**session.metadata, "orca": {place: saved_mailbox}}
        session.save(update_fields=["metadata"])
    ctx = ToolContext(bot=bot, session=session, user=user)
    return bot, plugin, session, ctx


# -- 1. Coordinator mailbox self-healing ---------------------------------------


@pytest.mark.parametrize(
    "terminal_show_response",
    [
        {"ok": True, "result": {"terminal": {"connected": False, "paneRuntimeId": -1}}},
        {
            "ok": False,
            "error": {
                "code": "selector_not_found",
                "message": "selector_not_found: coordinator_handle term_dead",
            },
        },
        {
            "ok": False,
            "error": {
                "code": "terminal_handle_stale",
                "message": "terminal handle stale",
            },
        },
    ],
)
def test_exited_or_missing_coordinator_handle_self_heals_before_task_create(
    tmp_path,
    workers,  # noqa: F811
    monkeypatch,
    terminal_show_response,
):
    """An exited/missing saved mailbox is detected via terminal show and cleanly
    recreated + rebound to a fresh Run before any task/worker is created."""
    _, plugin, session, ctx = _orca_session(
        tmp_path,
        monkeypatch,
        saved_mailbox={"mailbox": "term_dead", "run": "run_old"},
        username="heal-probe",
    )
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        cmd = tuple(argv[1:3])
        if cmd == ("terminal", "show"):
            rc = 0 if terminal_show_response.get("ok") else 1
            return subprocess.CompletedProcess(
                argv, rc, stdout=json.dumps(terminal_show_response), stderr=""
            )
        if cmd == ("worktree", "show"):
            result = {
                "worktree": {"id": "repo::/home/dev/p/app", "path": "/home/dev/p/app"}
            }
        elif cmd == ("terminal", "create"):
            result = {"terminal": {"handle": "term_fresh"}}
        elif cmd == ("orchestration", "run-create"):
            result = {"run": {"id": "run_fresh"}}
        elif cmd == ("orchestration", "task-create"):
            assert argv[argv.index("--from") + 1] == "term_fresh"
            assert argv[argv.index("--run") + 1] == "run_fresh"
            result = {"task": {"id": "task_fresh"}}
        elif cmd == ("orchestration", "task-list"):
            create = next(
                c for c in reversed(calls) if c[1:3] == ["orchestration", "task-create"]
            )
            result = {
                "tasks": [
                    {"id": "task_fresh", "spec": create[create.index("--spec") + 1]}
                ]
            }
        elif cmd == ("orchestration", "worker-start"):
            assert argv[argv.index("--from") + 1] == "term_fresh"
            assert argv[argv.index("--run") + 1] == "run_fresh"
            result = {"dispatchId": "ctx_fresh", "taskId": "task_fresh"}
        else:
            raise AssertionError(argv)
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"ok": True, "result": result}), stderr=""
        )

    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", fake_run)
    started = plugin.start_worker(
        ctx, "Implement fix", "path:/home/dev/p/app", launch_key="self-heal-1"
    )
    assert started["orca"]["run"] == "run_fresh"
    assert started["orca"]["dispatch"] == "ctx_fresh"
    session.refresh_from_db()
    assert session.metadata["orca"]["devbox"] == {
        "mailbox": "term_fresh",
        "run": "run_fresh",
    }
    assert Worker.objects.count() == 1
    assert len([c for c in calls if c[1:3] == ["orchestration", "task-create"]]) == 1
    assert len([c for c in calls if c[1:3] == ["orchestration", "worker-start"]]) == 1


def test_task_create_selector_not_found_self_heals_once_before_task_exists(
    tmp_path,
    workers,  # noqa: F811
    monkeypatch,
):
    """If the coordinator mailbox dies between terminal show and task-create,
    dispatch recreates the mailbox + Run once and retries task-create cleanly."""
    _, plugin, session, ctx = _orca_session(
        tmp_path,
        monkeypatch,
        saved_mailbox={"mailbox": "term_raced", "run": "run_old"},
        username="heal-race",
    )
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        cmd = tuple(argv[1:3])
        if cmd == ("terminal", "show"):
            body = {
                "ok": True,
                "result": {"terminal": {"connected": True, "paneRuntimeId": 9}},
            }
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(body), stderr=""
            )
        if cmd == ("worktree", "show"):
            result = {
                "worktree": {"id": "repo::/home/dev/p/race", "path": "/home/dev/p/race"}
            }
        elif cmd == ("orchestration", "task-create"):
            if argv[argv.index("--from") + 1] == "term_raced":
                body = {
                    "ok": False,
                    "error": {
                        "code": "selector_not_found",
                        "message": "selector_not_found: term_raced",
                    },
                }
                return subprocess.CompletedProcess(
                    argv, 1, stdout=json.dumps(body), stderr=""
                )
            assert argv[argv.index("--from") + 1] == "term_healed"
            assert argv[argv.index("--run") + 1] == "run_healed"
            result = {"task": {"id": "task_healed"}}
        elif cmd == ("terminal", "create"):
            result = {"terminal": {"handle": "term_healed"}}
        elif cmd == ("orchestration", "run-create"):
            result = {"run": {"id": "run_healed"}}
        elif cmd == ("orchestration", "task-list"):
            create = next(
                c for c in reversed(calls) if c[1:3] == ["orchestration", "task-create"]
            )
            result = {
                "tasks": [
                    {"id": "task_healed", "spec": create[create.index("--spec") + 1]}
                ]
            }
        elif cmd == ("orchestration", "worker-start"):
            result = {"dispatchId": "ctx_healed", "taskId": "task_healed"}
        else:
            raise AssertionError(argv)
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"ok": True, "result": result}), stderr=""
        )

    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", fake_run)
    started = plugin.start_worker(
        ctx, "Fix race", "path:/home/dev/p/race", launch_key="race-heal-1"
    )
    assert started["orca"]["run"] == "run_healed"
    assert started["orca"]["dispatch"] == "ctx_healed"
    assert len([c for c in calls if c[1:3] == ["orchestration", "task-create"]]) == 2
    assert len([c for c in calls if c[1:3] == ["orchestration", "worker-start"]]) == 1
    session.refresh_from_db()
    assert session.metadata["orca"]["devbox"] == {
        "mailbox": "term_healed",
        "run": "run_healed",
    }


def _multi_wt_fake_run(calls: list[list[str]], mailbox_live: dict[str, bool]):
    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        cmd = tuple(argv[1:3])
        if cmd == ("worktree", "show"):
            path = argv[argv.index("--worktree") + 1].removeprefix("path:")
            result = {"worktree": {"id": f"repo::{path}", "path": path}}
        elif cmd == ("terminal", "show"):
            handle = argv[argv.index("--terminal") + 1]
            live = mailbox_live.get(handle, True)
            result = {
                "terminal": {"connected": live, "paneRuntimeId": 5 if live else -1}
            }
        elif cmd == ("terminal", "create"):
            result = {"terminal": {"handle": "term_2"}}
        elif cmd == ("orchestration", "run-create"):
            result = {"run": {"id": "run_2"}}
        elif cmd == ("orchestration", "task-create"):
            result = {"task": {"id": f"task_{argv[argv.index('--run') + 1]}"}}
        elif cmd == ("orchestration", "task-list"):
            create = next(
                c for c in reversed(calls) if c[1:3] == ["orchestration", "task-create"]
            )
            run_id = create[create.index("--run") + 1]
            result = {
                "tasks": [
                    {"id": f"task_{run_id}", "spec": create[create.index("--spec") + 1]}
                ]
            }
        elif cmd == ("orchestration", "worker-start"):
            run_id = argv[argv.index("--run") + 1]
            result = {"dispatchId": f"ctx_{run_id}", "taskId": f"task_{run_id}"}
        else:
            raise AssertionError(argv)
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"ok": True, "result": result}), stderr=""
        )

    return fake_run


def test_self_heal_preserves_existing_running_worker_and_still_blocks_duplicate_start(
    tmp_path,
    workers,  # noqa: F811
    monkeypatch,
):
    """Rolling a fresh Run/mailbox on an exited coordinator handle must neither
    orphan/mutate an existing running worker nor bypass the worktree fence."""
    _, plugin, session, ctx = _orca_session(
        tmp_path,
        monkeypatch,
        saved_mailbox={"mailbox": "term_1", "run": "run_1"},
        username="heal-preserve",
    )
    mailbox_live = {"term_1": True}
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "django_ergo.plugins.orca.subprocess.run",
        _multi_wt_fake_run(calls, mailbox_live),
    )
    first = plugin.start_worker(
        ctx, "Task 1", "path:/home/dev/p/wt1", launch_key="wt1-active"
    )
    worker1 = Worker.objects.get(pk=first["id"])
    assert worker1.args["handle"]["run"] == "run_1"
    assert worker1.args["handle"]["mailbox"] == "term_1"

    # Now term_1 exits.
    mailbox_live["term_1"] = False

    # 1. A competing start in the SAME worktree MUST still be fenced BEFORE mailbox().
    before_calls = len(calls)
    with pytest.raises(LaunchFencedError, match="Workspace already has an active"):
        plugin.start_worker(
            ctx, "Duplicate on wt1", "path:/home/dev/p/wt1", launch_key="wt1-dup"
        )
    assert not any(
        c[1:3] in (["terminal", "create"], ["orchestration", "worker-start"])
        for c in calls[before_calls:]
    )

    # 2. A start in a DIFFERENT worktree self-heals to term_2/run_2 without
    # modifying worker1's handle or duplicating worker1.
    second = plugin.start_worker(
        ctx, "Task 2", "path:/home/dev/p/wt2", launch_key="wt2-healed"
    )
    assert second["orca"]["run"] == "run_2"
    worker1.refresh_from_db()
    assert worker1.args["handle"]["run"] == "run_1"
    assert worker1.args["handle"]["mailbox"] == "term_1"
    assert worker1.args["handle"]["dispatch"] == "ctx_run_1"
    assert Worker.objects.count() == 2
    session.refresh_from_db()
    assert session.metadata["orca"]["devbox"] == {"mailbox": "term_2", "run": "run_2"}


# -- 2. Non-sticky pre-task / deterministic worker_error fence cleanup ---------


def test_deterministic_selector_not_found_worker_error_does_not_leave_sticky_lock(
    tmp_path,
    workers,  # noqa: F811
    monkeypatch,
):
    """When worker-start fails deterministically with selector_not_found (zero
    dispatch created), the stale mailbox is forgotten and the worktree lock is
    NOT sticky, so a retry with a fresh launch_key self-heals and succeeds."""
    _, plugin, session, ctx = _orca_session(
        tmp_path,
        monkeypatch,
        saved_mailbox={"mailbox": "term_dead", "run": "run_old"},
        username="nonsticky-err",
    )
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        cmd = tuple(argv[1:3])
        if cmd == ("worktree", "show"):
            result = {
                "worktree": {
                    "id": "repo::/home/dev/p/retry",
                    "path": "/home/dev/p/retry",
                }
            }
        elif cmd == ("terminal", "show"):
            # Simulate race: terminal looked live during mailbox() then vanished
            # right before worker-start.
            result = {"terminal": {"connected": True, "paneRuntimeId": 5}}
        elif cmd == ("terminal", "create"):
            result = {"terminal": {"handle": "term_new"}}
        elif cmd == ("orchestration", "run-create"):
            result = {"run": {"id": "run_new"}}
        elif cmd == ("orchestration", "task-create"):
            run_id = argv[argv.index("--run") + 1]
            result = {"task": {"id": f"task_{run_id}"}}
        elif cmd == ("orchestration", "task-list"):
            create = next(
                c for c in reversed(calls) if c[1:3] == ["orchestration", "task-create"]
            )
            run_id = create[create.index("--run") + 1]
            result = {
                "tasks": [
                    {"id": f"task_{run_id}", "spec": create[create.index("--spec") + 1]}
                ]
            }
        elif cmd == ("orchestration", "worker-start"):
            if argv[argv.index("--from") + 1] == "term_dead":
                body = {
                    "ok": False,
                    "error": {
                        "code": "selector_not_found",
                        "message": "selector_not_found: term_dead",
                    },
                }
                return subprocess.CompletedProcess(
                    argv, 1, stdout=json.dumps(body), stderr=""
                )
            result = {"dispatchId": "ctx_new", "taskId": "task_run_new"}
        else:
            raise AssertionError(argv)
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"ok": True, "result": result}), stderr=""
        )

    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", fake_run)
    with pytest.raises(ValueError, match="selector_not_found"):
        plugin.start_worker(
            ctx, "Try once", "path:/home/dev/p/retry", launch_key="err-key-1"
        )
    failed = AgentLaunch.objects.get(key="err-key-1")
    assert failed.status == "recovery_needed"
    assert failed.evidence["phase"] == "worker_error"
    assert failed.evidence["worker_error_code"] == "selector_not_found"
    assert not failed.handle.get("dispatch")
    assert agent_launches._holds_fence(failed) is False

    # Stale mailbox was dropped so next start rolls a fresh mailbox + Run.
    session.refresh_from_db()
    assert "devbox" not in (session.metadata.get("orca") or {})

    # Same-key replay still fails closed (audit row never replays worker-start).
    with pytest.raises(ValueError, match="Do not issue a replacement start"):
        plugin.start_worker(
            ctx, "Try once", "path:/home/dev/p/retry", launch_key="err-key-1"
        )

    # Fresh launch_key in the SAME worktree is NOT blocked by a sticky lock!
    recovered = plugin.start_worker(
        ctx, "Try once", "path:/home/dev/p/retry", launch_key="err-key-2"
    )
    assert recovered["orca"]["run"] == "run_new"
    assert recovered["orca"]["dispatch"] == "ctx_new"
    assert Worker.objects.count() == 1


@pytest.mark.parametrize(
    ("phase", "evidence_extra", "handle_extra", "expected_fenced"),
    [
        # Ambiguous / uncertain worker_error MUST remain fenced (fail closed).
        ("worker_error", {}, {}, True),
        ("worker_error", {"worker_error_code": "operation_unknown"}, {}, True),
        ("worker_error", {"worker_error_code": "outcome_unknown"}, {}, True),
        (
            "worker_error",
            {
                "worker_error_code": "selector_not_found",
                "operation_unknown_dispatch": "ctx_maybe",
            },
            {},
            True,
        ),
        (
            "worker_error",
            {"worker_error_code": "selector_not_found"},
            {"dispatch": "ctx_1"},
            True,
        ),
        # Unstopped agy terminal MUST remain fenced even on safe error code.
        (
            "worker_error",
            {"worker_error_code": "selector_not_found"},
            {"agy_terminal": "term_still_live"},
            True,
        ),
        # Deterministic pre-dispatch worker_error with no dispatch & no live agy
        # releases the worktree fence.
        ("worker_error", {"worker_error_code": "selector_not_found"}, {}, False),
        ("worker_error", {"worker_error_code": "stable_pane_required"}, {}, False),
        ("worker_error", {"worker_error_code": "task_not_found"}, {}, False),
        # Deterministic pre-task task_create rejection with no task releases fence,
        # while task_create without deterministic error code stays fenced.
        ("task_create", {"pre_task_error_code": "selector_not_found"}, {}, False),
        (
            "task_create",
            {"pre_task_error_code": "selector_not_found"},
            {"task": "task_1"},
            True,
        ),
        ("task_create", {}, {}, True),
    ],
)
def test_holds_fence_strict_fail_closed_matrix(  # noqa: PLR0913
    tmp_path,
    monkeypatch,
    phase,
    evidence_extra,
    handle_extra,
    expected_fenced,
):
    _, _, session, _ = _orca_session(
        tmp_path, monkeypatch, username=f"fence-{phase}-{expected_fenced}"
    )
    row = AgentLaunch.objects.create(
        session=session,
        bot_name="bot",
        key=f"k-{phase}-{len(evidence_extra)}-{len(handle_extra)}",
        spec_hash="a" * 64,
        status="recovery_needed",
        request={"spec": {"workspace": "path:/work"}},
        handle={"launch_key": "k", **handle_extra},
        evidence={"phase": phase, **evidence_extra},
    )
    assert agent_launches._holds_fence(row) is expected_fenced


# -- 3. Auto-retry transient agy 90s PTY cold-start once -----------------------


def _agy_plugin_env(tmp_path, monkeypatch, terminal_handler):
    _, _, plugin = orca_bot(
        tmp_path,
        config="environment: devbox, executable: orca-test, agents: [antigravity]",
    )
    monkeypatch.setattr(plugin, "mailbox", lambda *_: ("mailbox", "run"))
    monkeypatch.setattr(orca_mod.time, "sleep", lambda _s: None)
    clock = iter(range(0, 100_000, 30))
    monkeypatch.setattr(orca_mod.time, "monotonic", lambda: next(clock))
    calls: list[list[str]] = []
    stored: dict[str, str] = {}

    def cli(args):
        calls.append(list(args))
        if args[:2] == ["orchestration", "task-create"]:
            stored["spec"] = args[args.index("--spec") + 1]
            return {"taskId": "task_agy"}
        if args[:2] == ["orchestration", "task-list"]:
            return {"tasks": [{"id": "task_agy", "spec": stored["spec"]}]}
        if args[:2] == ["orchestration", "worker-start"]:
            return {"dispatchId": "ctx_agy_ok"}
        if args[0] == "terminal":
            return terminal_handler(args)
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "cli_json", cli)
    return plugin, calls


def test_agy_90s_cold_start_retries_once_cleanly_and_succeeds(tmp_path, monkeypatch):
    """When agy PTY #1 hits the 90s cold-start timeout without showing its input
    box and is confirmed stopped, start_agy_terminal retries once on a fresh PTY."""
    created_seq = 0
    reads_by_handle = {
        "term_agy_1": [AGY_BARE_BOX] * 10,
        "term_agy_2": [AGY_READY, AGY_READY],
    }

    def terminal_handler(args):
        nonlocal created_seq
        if args[1] == "create":
            created_seq += 1
            return {"terminal": {"handle": f"term_agy_{created_seq}"}}
        if args[1] == "read":
            handle = args[args.index("--terminal") + 1]
            screens = reads_by_handle[handle]
            return {"terminal": {"tail": screens.pop(0) if screens else AGY_BARE_BOX}}
        if args[1] == "send":
            return {}
        if args[1] == "show":
            return {"terminal": {"connected": False, "paneRuntimeId": -1}}
        raise AssertionError(args)

    plugin, calls = _agy_plugin_env(tmp_path, monkeypatch, terminal_handler)
    with admitted_launch("cto", "antigravity") as intent:
        *_, receipt = plugin.dispatch(None, "do it", "id:wt", "antigravity", "t")

    assert created_seq == 2
    assert receipt["ergoAgyTerminal"] == "term_agy_2"
    # PTY #1 was cleanly interrupted before PTY #2 was created.
    sends = [c for c in calls if c[:2] == ["terminal", "send"]]
    assert len(sends) == 2
    assert all(c[c.index("--terminal") + 1] == "term_agy_1" for c in sends)
    # worker-start was called exactly once, with PTY #2.
    starts = [c for c in calls if c[:2] == ["orchestration", "worker-start"]]
    assert len(starts) == 1
    assert starts[0][starts[0].index("--terminal") + 1] == "term_agy_2"
    # Journal records PTY #1 as abandoned (exited) and binds PTY #2.
    intent.refresh_from_db()
    assert intent.evidence["abandoned_agy_terminals"][0]["terminal"] == "term_agy_1"
    assert intent.evidence["abandoned_agy_terminals"][0]["outcome"] == "exited"
    assert intent.handle["agy_terminal"] == "term_agy_2"


def test_agy_90s_cold_start_retry_is_bounded_to_one_and_never_loops(
    tmp_path, monkeypatch
):
    """If both initial PTY and the single retry time out, fails cleanly with
    AgyStartError after exactly 2 terminal creates and zero worker-start."""
    created_seq = 0

    def terminal_handler(args):
        nonlocal created_seq
        if args[1] == "create":
            created_seq += 1
            return {"terminal": {"handle": f"term_agy_{created_seq}"}}
        if args[1] == "read":
            return {"terminal": {"tail": AGY_BARE_BOX}}
        if args[1] == "send":
            return {}
        if args[1] == "show":
            return {"terminal": {"connected": False, "paneRuntimeId": -1}}
        raise AssertionError(args)

    plugin, calls = _agy_plugin_env(tmp_path, monkeypatch, terminal_handler)
    with (
        admitted_launch("cto", "antigravity"),
        pytest.raises(
            AgyStartError, match="agy never showed its input box"
        ) as exc_info,
    ):
        plugin.dispatch(None, "do it", "id:wt", "antigravity", "t")

    assert created_seq == 2
    assert exc_info.value.terminal == "term_agy_2"
    assert exc_info.value.outcome == "exited"
    assert not [c for c in calls if c[:2] == ["orchestration", "worker-start"]]


@pytest.mark.parametrize(
    ("tail", "show_state"),
    [
        # Signed-out / dialog screen is NOT a transient cold-start -> no retry.
        (AGY_SIGNED_OUT, {"connected": False, "paneRuntimeId": -1}),
        # Dead PTY not confirmed stopped ("live") -> MUST NOT open a second PTY.
        (AGY_BARE_BOX, {"connected": True, "paneRuntimeId": 42}),
    ],
)
def test_agy_does_not_retry_signed_out_or_unconfirmed_stopped_pty(
    tmp_path, monkeypatch, tail, show_state
):
    created_seq = 0

    def terminal_handler(args):
        nonlocal created_seq
        if args[1] == "create":
            created_seq += 1
            return {"terminal": {"handle": f"term_agy_{created_seq}"}}
        if args[1] == "read":
            return {"terminal": {"tail": tail}}
        if args[1] == "send":
            return {}
        if args[1] == "show":
            return {"terminal": show_state}
        raise AssertionError(args)

    plugin, calls = _agy_plugin_env(tmp_path, monkeypatch, terminal_handler)
    with admitted_launch("cto", "antigravity"), pytest.raises(AgyStartError):
        plugin.dispatch(None, "do it", "id:wt", "antigravity", "t")

    assert created_seq == 1
    assert not [c for c in calls if c[:2] == ["orchestration", "worker-start"]]


# -- 4. Safer ergo_bash_run 60s default + override + guidance ------------------


def test_ergo_bash_run_60s_default_override_and_timeout_guidance(tmp_path, monkeypatch):
    """Default timeout is 60s; explicit timeout_seconds up to 300 still works;
    timeout output includes clear actionable guidance."""
    assert bash_mod.DEFAULT_TIMEOUT == 60
    assert bash_mod.MAX_TIMEOUT == 300

    _, _, plugin = bash_bot(tmp_path, config=f"cwd: {tmp_path}, approve: false")
    assert plugin.timeout == 60
    assert plugin.max_timeout == 300

    tool = plugin._tools()[0]
    assert "default 60" in tool.description
    assert "1 to 300" in tool.description
    assert "default 60" in tool.parameters["timeout_seconds"]["description"]

    seen: list[int] = []

    def fake_run(*_args, **kwargs):
        seen.append(kwargs["timeout"])
        if kwargs["timeout"] in (60, 300):
            raise subprocess.TimeoutExpired(
                cmd=["bash", "-lc", "pytest"],
                timeout=kwargs["timeout"],
                output=b"collecting tests...",
                stderr=b"",
            )
        return subprocess.CompletedProcess(
            args=["bash", "-lc", "ok"], returncode=0, stdout="passed\n", stderr=""
        )

    monkeypatch.setattr(bash_mod.subprocess, "run", fake_run)

    # Default 60s timeout includes guidance to pass timeout_seconds up to 300.
    default_out = plugin.run("pytest")
    assert default_out.startswith("Timed out after 60s. ")
    assert "timeout_seconds (up to 300)" in default_out
    assert "collecting tests..." in default_out

    # Explicit override above 60s (e.g. 180s) is preserved.
    assert plugin.run("pytest -k slow", timeout_seconds=180) == "Exit 0\npassed"

    # At max timeout (300s), guidance reflects ceiling instead of suggesting higher.
    max_out = plugin.run("pytest", timeout_seconds=300)
    assert max_out.startswith("Timed out after 300s. ")
    assert "Already at max timeout_seconds (300s)" in max_out
    assert "collecting tests..." in max_out

    assert seen == [60, 180, 300]

    # Explicit plugin config timeout override still works too.
    _, _, custom_plugin = bash_bot(
        tmp_path / "custom", config=f"cwd: {tmp_path}, timeout: 90, max_timeout: 240"
    )
    assert custom_plugin.timeout == 90
    assert custom_plugin.max_timeout == 240
