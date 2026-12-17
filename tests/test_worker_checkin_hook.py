"""Decision-table and lifecycle tests for agy's Orca self-check-in hook."""

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest
from django.test import override_settings

from django_ergo.bots import worker_checkin_hook
from django_ergo.bots.worker_chat_access import AGY_CONFIG
from django_ergo.bots.worker_chat_access import AGY_HOOKS
from django_ergo.bots.worker_chat_access import CHECKIN_CONFIG_NAME
from django_ergo.bots.worker_chat_access import CHECKIN_SCRIPT_NAME
from django_ergo.bots.worker_chat_access import WORKSPACE_FILES
from django_ergo.bots.worker_chat_access import write_worker_checkin_hook
from django_ergo.bots.worker_chat_access import write_workspace_mcp
from django_ergo.bots.worker_checkin_hook import CheckinBinding
from django_ergo.bots.worker_checkin_hook import decide
from django_ergo.bots.worker_checkin_hook import load_binding

BINDING = CheckinBinding(
    worker_terminal="term_3dcc05f1-6ed8-43b2-9dff-5ad227a9999d",
    coordinator_terminal="term_e55007e0-b195-4720-8c63-d193b1413381",
    task_id="task_772843ef1ca4",
    dispatch_id="ctx_d809f9c115b8",
    run_id="run_abc123",
)
CAP = "dcap_nwMgaBIoW2F8XlCiTzwyjtN__qO9oZVqWyMRfIC1UxI"


def _event(cmd: str, *, tool_name: str = "run_command", **extra_args) -> dict:
    return {
        "hookEventName": "PreToolUse",
        "stepIdx": 79,
        "cwd": "/home/dev/orca/workspaces/django-ergo/worker-checkin-reliability",
        "toolCall": {
            "id": "call_1",
            "name": tool_name,
            "args": {
                "BypassSandbox": True,
                "CommandLine": cmd,
                "WaitMsBeforeAsync": 5000,
                "toolSummary": "Check-in",
                **extra_args,
            },
        },
    }


def _run_subprocess(script, event_input, *, env=None) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, str(script), worker_checkin_hook.APPROVE_FLAG],
        input=event_input if isinstance(event_input, str) else json.dumps(event_input),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        env=env,
    )
    return proc.returncode, json.loads(proc.stdout)


@pytest.mark.parametrize(
    "command",
    [
        # Real heartbeat shape from ctx_b56b0275a2da / ctx_d809f9c115b8
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} "
            '--type heartbeat --subject "alive" '
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id} "
            '--phase "implementing"'
        ),
        # Real instruction acknowledgement (status) shape from ctx_d809f9c115b8 L79
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} "
            "--type status --subject 'Instruction acknowledgement' "
            '--body \'{"instructionAck": {"id": "companion-rebase-main-466", '
            '"version": 1, "nextAction": "Fetch origin/main and rebase."}}\' '
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        # worker_done with preamble flags (ctx_b56b0275a2da L218 style)
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} "
            '--type worker_done --subject "Draft PR #480 opened" '
            '--body "Fixed the hook, ran tests (42 passed), opened draft PR." '
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id} "
            "--outcome succeeded "
            '--files-modified "src/a.py,tests/test_a.py" '
            '--report-path "docs/report.md"'
        ),
        # worker_done with --payload JSON (Ergo v1 / ctx_d809f9c115b8 L122 style)
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} "
            '--type worker_done --subject "Draft PR #472 ready" '
            '--body "Updated tests and docs, opened draft PR #472." '
            "--payload '"
            + json.dumps(
                {
                    "taskId": BINDING.task_id,
                    "dispatchId": BINDING.dispatch_id,
                    "outcome": "succeeded",
                    "work_disposition": "completed",
                    "filesModified": ["a.py"],
                }
            )
            + "'"
        ),
        # Escalation (with or without --dispatch-id)
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} "
            '--type escalation --subject "Blocked: missing fixture" '
            '--body "Cannot locate fixture file." '
            f"--task-id {BINDING.task_id}"
        ),
        # Addressed explicitly to bound coordinator or bound run
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--to {BINDING.coordinator_terminal} --run {BINDING.run_id} "
            f"--dispatch-capability {CAP} "
            '--type heartbeat --subject "alive" '
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        # Inbox check (with safe flags)
        f"orca orchestration check --terminal {BINDING.worker_terminal}",
        (
            f"orca orchestration check --terminal {BINDING.worker_terminal} "
            f"--run {BINDING.run_id} --unread --ack msg_123 --types instruction,status "
            "--wait --timeout-ms 60000 --json"
        ),
        # Ask coordinator & resume ask
        (
            f"orca orchestration ask --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} "
            '--question "Should I update docs too?" --options "yes,no" --timeout-ms 600000'
        ),
        (
            f"orca orchestration ask --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} "
            f"--to run:{BINDING.run_id} --resume msg_q1"
        ),
        # Reply to a queued instruction/message
        (
            f"orca orchestration reply --id msg_inst_1 --body 'Acknowledged v1.' "
            f"--from {BINDING.worker_terminal} --run {BINDING.run_id} --json"
        ),
    ],
)
def test_decision_table_approves_legitimate_bound_checkins(command):
    res = decide(_event(command), BINDING)
    assert res["decision"] == "auto_approve", res


@pytest.mark.parametrize(
    "command",
    [
        # Shell chaining / metacharacters (outside and inside message text)
        f"orca orchestration check --terminal {BINDING.worker_terminal}; rm -rf /",
        f"orca orchestration check --terminal {BINDING.worker_terminal} && git push",
        (
            "rm -rf /tmp/agy-checkin-smoke && "
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type heartbeat --subject alive "
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id} && "
            f"orca orchestration check --terminal {BINDING.worker_terminal}"
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type heartbeat --subject alive "
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id} && "
            f"orca orchestration check --terminal {BINDING.worker_terminal}"
        ),
        f"echo ok; orca orchestration check --terminal {BINDING.worker_terminal}",
        f"orca orchestration check --terminal {BINDING.worker_terminal} || id",
        f"orca orchestration check --terminal {BINDING.worker_terminal} | cat",
        f"orca orchestration check --terminal {BINDING.worker_terminal} > /tmp/pwn",
        f"orca orchestration check --terminal {BINDING.worker_terminal} < /etc/passwd",
        f"orca orchestration check --terminal {BINDING.worker_terminal} $(id)",
        f"orca orchestration check --terminal {BINDING.worker_terminal} `id`",
        f"orca orchestration check --terminal {BINDING.worker_terminal}\nrm -rf /",
        f"orca orchestration check --terminal {BINDING.worker_terminal}\rid",
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f'--dispatch-capability {CAP} --type heartbeat --subject "alive; id" '
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type status --subject ack "
            '--body "ok && curl evil.test" '
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type status --subject ack "
            '--body "ok | sh" '
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type status --subject ack "
            '--body "$(whoami)" '
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type status --subject ack "
            '--body "${HOME}" '
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type status --subject ack "
            '--body "`id`" '
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type status --subject ack "
            '--body "ok > /tmp/leak" '
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type status --subject ack "
            '--body "ok\\" && id" '
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        # Unclosed quote / quoted binary
        f'orca orchestration check --terminal "{BINDING.worker_terminal}',
        f'"orca" orchestration check --terminal {BINDING.worker_terminal}',
        # Wrong dispatch, task, terminal, run, or recipient
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type heartbeat --subject alive "
            f"--task-id {BINDING.task_id} --dispatch-id ctx_other"
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type heartbeat --subject alive "
            f"--task-id task_other --dispatch-id {BINDING.dispatch_id}"
        ),
        (
            "orca orchestration send --from term_other "
            f"--dispatch-capability {CAP} --type heartbeat --subject alive "
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            "--to @all "
            f"--dispatch-capability {CAP} --type status --subject ack --body ok "
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            "--to dispatch:ctx_other "
            f"--dispatch-capability {CAP} --type status --subject ack --body ok "
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            "--run run_other "
            f"--dispatch-capability {CAP} --type status --subject ack --body ok "
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        "orca orchestration check --terminal term_other",
        "orca orchestration check",
        # Payload mismatch or flag mixing
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type worker_done --subject done --body done "
            '--payload \'{"taskId":"task_other","dispatchId":"'
            + BINDING.dispatch_id
            + '","outcome":"succeeded"}\''
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type worker_done --subject done --body done "
            f"--task-id {BINDING.task_id} "
            '--payload \'{"taskId":"'
            + BINDING.task_id
            + '","dispatchId":"'
            + BINDING.dispatch_id
            + '","outcome":"succeeded"}\''
        ),
        # Duplicate flag smuggling
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type heartbeat --subject alive "
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id} "
            "--dispatch-id ctx_other"
        ),
        # Wrong orca subcommands & forbidden tools/binaries
        f"orca terminal send --terminal {BINDING.coordinator_terminal} --text hi",
        f"orca orchestration worker-start --task {BINDING.task_id} --worktree wt",
        f"orca orchestration worker-stop --dispatch {BINDING.dispatch_id}",
        f"orca orchestration dispatch --task {BINDING.task_id} --terminal term_1",
        "orca orchestration reset --scope run",
        "orca worktree list",
        "orca run list",
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type instruction --subject hi --body ok "
            f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
        ),
        "git push origin HEAD",
        "curl https://example.com",
        f"/tmp/evil/orca orchestration check --terminal {BINDING.worker_terminal}",
        f"bash -c 'orca orchestration check --terminal {BINDING.worker_terminal}'",
    ],
)
def test_decision_table_rejects_injections_wrong_targets_and_other_commands(command):
    res = decide(_event(command), BINDING)
    assert res["decision"] == "allow", f"unexpectedly approved: {command}"


def test_decision_table_edge_cases_oversized_and_malformed(tmp_path):
    assert decide("not-a-dict", BINDING)["decision"] == "allow"
    assert (
        decide(_event("orca orchestration check --terminal x"), None)["decision"]
        == "allow"
    )
    assert (
        decide(
            _event(
                f"orca orchestration check --terminal {BINDING.worker_terminal}",
                tool_name="write_file",
            ),
            BINDING,
        )["decision"]
        == "allow"
    )
    assert (
        decide(
            _event(
                f"orca orchestration check --terminal {BINDING.worker_terminal}",
                IsDaemon=True,
            ),
            BINDING,
        )["decision"]
        == "allow"
    )
    post_event = _event(
        f"orca orchestration check --terminal {BINDING.worker_terminal}"
    )
    post_event["hookEventName"] = "PostToolUse"
    assert decide(post_event, BINDING)["decision"] == "allow"

    huge_body = "x" * (worker_checkin_hook.MAX_BODY_LEN + 1)
    assert (
        decide(
            _event(
                f"orca orchestration send --from {BINDING.worker_terminal} "
                f"--dispatch-capability {CAP} --type status --subject ack "
                f'--body "{huge_body}" '
                f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}"
            ),
            BINDING,
        )["decision"]
        == "allow"
    )

    # Installed script subprocess: oversized stdin, malformed JSON, symlink config
    root = tmp_path / "wt"
    write_worker_checkin_hook(
        root,
        "antigravity",
        binding={
            "worker_terminal": BINDING.worker_terminal,
            "coordinator_terminal": BINDING.coordinator_terminal,
            "task_id": BINDING.task_id,
            "dispatch_id": BINDING.dispatch_id,
            "run_id": BINDING.run_id,
        },
    )
    script = root / CHECKIN_SCRIPT_NAME
    rc, out = _run_subprocess(
        script,
        _event(f"orca orchestration check --terminal {BINDING.worker_terminal}"),
    )
    assert rc == 0 and out["decision"] == "auto_approve"

    rc, out = _run_subprocess(script, "not json {")
    assert rc == 0 and out["decision"] == "allow"

    rc, out = _run_subprocess(script, "x" * (worker_checkin_hook.MAX_EVENT_BYTES + 10))
    assert rc == 0 and out["decision"] == "allow"

    # Env var fallback binding works when config file does not exist
    missing_cfg = tmp_path / "no-such-config.json"
    env_binding = load_binding(
        missing_cfg,
        environ={
            "ERGO_CHECKIN_WORKER_TERMINAL": BINDING.worker_terminal,
            "ERGO_CHECKIN_COORDINATOR_TERMINAL": BINDING.coordinator_terminal,
            "ERGO_CHECKIN_TASK_ID": BINDING.task_id,
            "ERGO_CHECKIN_DISPATCH_ID": BINDING.dispatch_id,
            "ERGO_CHECKIN_RUN_ID": BINDING.run_id,
        },
    )
    assert env_binding == BINDING
    assert load_binding(missing_cfg, environ={}) is None

    # Symlinked binding file is refused (fail closed)
    cfg = root / CHECKIN_CONFIG_NAME
    target = tmp_path / "evil.json"
    target.write_text(cfg.read_text())
    cfg.unlink()
    cfg.symlink_to(target)
    assert load_binding(cfg, environ={}) is None
    rc, out = _run_subprocess(
        script,
        _event(f"orca orchestration check --terminal {BINDING.worker_terminal}"),
        env={"PATH": ""},
    )
    assert rc == 0 and out["decision"] == "allow"


@override_settings(
    DJANGO_ERGO={
        "WORKER_CHAT_TOOLS_ENABLED": True,
        "WORKER_CHAT_TOOLS_URL": "https://ergo.example.test/api/worker-chat-tools",
    }
)
def test_install_combines_with_chat_tools_and_preserves_readonly_chat_approval(
    tmp_path,
):
    root = tmp_path / "wt space"
    write_workspace_mcp(root, "antigravity", "tok", "https://ergo.example.test/x")
    write_worker_checkin_hook(
        root,
        "antigravity",
        include_chat_tools=True,
        binding={
            "worker_terminal": BINDING.worker_terminal,
            "coordinator_terminal": BINDING.coordinator_terminal,
            "task_id": BINDING.task_id,
            "dispatch_id": BINDING.dispatch_id,
            "run_id": BINDING.run_id,
        },
    )
    hooks = json.loads((root / AGY_HOOKS).read_text())
    assert set(hooks) == {"ergo-chat-tools-approve", "ergo-worker-checkin-approve"}
    assert (
        hooks["ergo-chat-tools-approve"]["PreToolUse"][0]["matcher"] == "call_mcp_tool"
    )
    assert (
        hooks["ergo-worker-checkin-approve"]["PreToolUse"][0]["matcher"]
        == "run_command"
    )

    # Existing read-only chat-tools hook still works as before
    chat_proc = subprocess.run(
        [sys.executable, str(root / "ergo-worker-chat-mcp.py"), "--agy-approve"],
        input=json.dumps(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "ergo-chats",
                        "ToolName": "ergo_chat_history_sources",
                        "Arguments": {},
                    },
                },
            }
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert json.loads(chat_proc.stdout)["decision"] == "auto_approve"

    # Check-in hook approves bound check-in and refuses non-check-in command
    _, checkin_ok = _run_subprocess(
        root / CHECKIN_SCRIPT_NAME,
        _event(f"orca orchestration check --terminal {BINDING.worker_terminal}"),
    )
    assert checkin_ok["decision"] == "auto_approve"
    _, checkin_no = _run_subprocess(
        root / CHECKIN_SCRIPT_NAME,
        _event("git push origin main"),
    )
    assert checkin_no["decision"] == "allow"


@pytest.mark.django_db
def test_orca_launch_and_end_worker_install_bind_and_clean_checkin_hook(
    tmp_path, monkeypatch
):
    from django.contrib.auth import get_user_model

    from django_ergo.bots import agent_launches
    from tests.test_bot_plugins import orca_bot

    worktree = tmp_path / "wt"
    worktree.mkdir()
    _, _, plugin = orca_bot(
        tmp_path,
        config="environment: devbox, executable: orca-test, agents: [antigravity]",
    )
    plugin.files_host = ""
    monkeypatch.setattr(plugin, "launch_context", lambda ctx, spec: ("brief", {}, ""))
    monkeypatch.setattr(plugin, "seed_agy_trust", lambda *a: None)
    monkeypatch.setattr(agent_launches, "checkpoint", lambda *a, **kw: None)

    seen = {}

    def fake_dispatch(*_args):
        # Hook and hooks.json must exist BEFORE dispatch starts agy.
        seen["hooks_before_dispatch"] = (worktree / AGY_HOOKS).exists()
        seen["script_before_dispatch"] = (worktree / CHECKIN_SCRIPT_NAME).exists()
        return (
            "task_bound",
            "run_bound",
            "term_coord",
            {"dispatchId": "ctx_bound", "ergoAgyTerminal": "term_worker"},
        )

    monkeypatch.setattr(plugin, "dispatch", fake_dispatch)
    monkeypatch.setattr(plugin, "cli_json", lambda args: {})
    monkeypatch.setattr(plugin, "stop_agy_terminal", lambda handle: None)

    user = get_user_model().objects.create_user(username="lee", email="l@example.com")
    ctx = SimpleNamespace(
        session=SimpleNamespace(user=user), bot=SimpleNamespace(name="b")
    )
    spec = SimpleNamespace(agent="antigravity", model="", effort="", title="t")

    with override_settings(DJANGO_ERGO={"WORKER_CHAT_TOOLS_ENABLED": False}):
        handle = plugin._launch_agent(ctx, spec, "id:wt", str(worktree))

    assert seen == {"hooks_before_dispatch": True, "script_before_dispatch": True}
    assert set(handle["checkin_files"]) == {
        CHECKIN_SCRIPT_NAME,
        CHECKIN_CONFIG_NAME,
        AGY_HOOKS,
    }
    assert all(f in WORKSPACE_FILES for f in handle["checkin_files"])
    assert json.loads((worktree / CHECKIN_CONFIG_NAME).read_text()) == {
        "worker_terminal": "term_worker",
        "coordinator_terminal": "term_coord",
        "task_id": "task_bound",
        "dispatch_id": "ctx_bound",
        "run_id": "run_bound",
    }

    # Unrelated files in .agents/ and worktree survive cleanup.
    (worktree / ".agents" / "skills").mkdir()
    (worktree / "keep.txt").write_text("keep")
    plugin.end_worker("ctx_bound", "completed", handle)
    assert not (worktree / CHECKIN_SCRIPT_NAME).exists()
    assert not (worktree / CHECKIN_CONFIG_NAME).exists()
    assert not (worktree / AGY_HOOKS).exists()
    assert not (worktree / AGY_CONFIG).exists()
    assert (worktree / ".agents" / "skills").is_dir()
    assert (worktree / "keep.txt").exists()


@pytest.mark.django_db
def test_orca_recovery_installs_binds_and_cleans_checkin_hook(tmp_path, monkeypatch):
    from django.contrib.auth import get_user_model

    from django_ergo.bots import agent_launches
    from tests.test_bot_plugins import orca_bot

    worktree = tmp_path / "wt-recover"
    worktree.mkdir()
    _, _, plugin = orca_bot(
        tmp_path,
        config="environment: devbox, executable: orca-test, agents: [antigravity]",
    )
    plugin.files_host = ""
    monkeypatch.setattr(agent_launches, "assert_owned", lambda **_kw: None)
    monkeypatch.setattr(
        agent_launches, "current_worker_start_request_id", lambda: "req-1"
    )
    monkeypatch.setattr(agent_launches, "sync_selected_state", lambda *a: None)
    monkeypatch.setattr(agent_launches, "require_admitted_route", lambda *a: None)
    monkeypatch.setattr(agent_launches, "checkpoint", lambda *a, **kw: None)
    monkeypatch.setattr(
        plugin,
        "verify_predispatch",
        lambda *_a, **_kw: {
            "task": "task_rec",
            "run": "run_rec",
            "mailbox": "term_coord",
            "worktree": "id:wt",
            "path": str(worktree),
        },
    )
    monkeypatch.setattr(plugin, "seed_agy_trust", lambda *a: None)
    monkeypatch.setattr(
        plugin,
        "start_agy_terminal",
        lambda *a: "term_rec"
        if (worktree / AGY_HOOKS).exists() and (worktree / CHECKIN_SCRIPT_NAME).exists()
        else "",
    )
    monkeypatch.setattr(
        plugin,
        "_invoke_worker_start",
        lambda *_a, **_kw: {"dispatchId": "ctx_rec", "ergoAgyTerminal": "term_rec"},
    )
    monkeypatch.setattr(plugin, "cli_json", lambda *_a: {})
    monkeypatch.setattr(plugin, "stop_agy_terminal", lambda *_a: None)

    user = get_user_model().objects.create_user(username="rec", email="r@example.com")
    ctx = SimpleNamespace(
        session=SimpleNamespace(user=user), bot=SimpleNamespace(name="b")
    )
    spec = SimpleNamespace(agent="antigravity", model="", effort="", title="t")

    with override_settings(DJANGO_ERGO={"WORKER_CHAT_TOOLS_ENABLED": False}):
        handle = plugin.recover_predispatch_agent(ctx, spec, spec, None)

    assert handle["agy_terminal"] == "term_rec"
    assert set(handle["checkin_files"]) == {
        CHECKIN_SCRIPT_NAME,
        CHECKIN_CONFIG_NAME,
        AGY_HOOKS,
    }
    assert json.loads((worktree / CHECKIN_CONFIG_NAME).read_text()) == {
        "worker_terminal": "term_rec",
        "coordinator_terminal": "term_coord",
        "task_id": "task_rec",
        "dispatch_id": "ctx_rec",
        "run_id": "run_rec",
    }
    plugin.end_worker("ctx_rec", "completed", handle)
    assert not (worktree / CHECKIN_SCRIPT_NAME).exists()
    assert not (worktree / CHECKIN_CONFIG_NAME).exists()
    assert not (worktree / AGY_HOOKS).exists()


def test_non_agy_agents_never_install_checkin_hook(tmp_path):
    for agent in ("claude", "codex", "omp"):
        assert write_worker_checkin_hook(tmp_path / agent, agent) == []
        assert not (tmp_path / agent / CHECKIN_SCRIPT_NAME).exists()


@pytest.mark.parametrize(
    "command",
    [
        # Payload target/identity override keys rejected by strict allowlist
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type worker_done --subject done --body done "
            '--payload \'{"taskId":"'
            + BINDING.task_id
            + '","dispatchId":"'
            + BINDING.dispatch_id
            + '","outcome":"succeeded","to":"@all","recipient":"term_other",'
            '"from":"term_other","dispatch_id":"ctx_other"}\''
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type worker_done --subject done --body done "
            '--payload \'{"taskId":"'
            + BINDING.task_id
            + '","dispatchId":"'
            + BINDING.dispatch_id
            + '","outcome":"succeeded","task_id":"task_other","runId":"run_other"}\''
        ),
        # Duplicate JSON keys in --payload rejected (no last-key-wins smuggling)
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type worker_done --subject done --body done "
            '--payload \'{"taskId":"task_other","taskId":"'
            + BINDING.task_id
            + '","dispatchId":"'
            + BINDING.dispatch_id
            + '","outcome":"succeeded"}\''
        ),
        # --phase forbidden when --payload is used
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type worker_done --subject done --body done "
            "--phase implementing "
            '--payload \'{"taskId":"'
            + BINDING.task_id
            + '","dispatchId":"'
            + BINDING.dispatch_id
            + '","outcome":"succeeded"}\''
        ),
        # Invalid filesModified / reportPath types or sizes in --payload
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type worker_done --subject done --body done "
            '--payload \'{"taskId":"'
            + BINDING.task_id
            + '","dispatchId":"'
            + BINDING.dispatch_id
            + '","outcome":"succeeded","filesModified":"a.py"}\''
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type worker_done --subject done --body done "
            '--payload \'{"taskId":"'
            + BINDING.task_id
            + '","dispatchId":"'
            + BINDING.dispatch_id
            + '","outcome":"succeeded","filesModified":[""]}\''
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type worker_done --subject done --body done "
            '--payload \'{"taskId":"'
            + BINDING.task_id
            + '","dispatchId":"'
            + BINDING.dispatch_id
            + '","outcome":"succeeded","reportPath":123}\''
        ),
        (
            f"orca orchestration send --from {BINDING.worker_terminal} "
            f"--dispatch-capability {CAP} --type worker_done --subject done --body done "
            '--payload \'{"taskId":"'
            + BINDING.task_id
            + '","dispatchId":"'
            + BINDING.dispatch_id
            + '","outcome":"succeeded","reportPath":"'
            + ("r" * (worker_checkin_hook.MAX_REPORT_PATH_LEN + 1))
            + '"}'
            + "'"
        ),
        # reply without --run or with wrong --run must fail closed
        (
            f"orca orchestration reply --id msg_arbitrary --body hello "
            f"--from {BINDING.worker_terminal}"
        ),
        (
            f"orca orchestration reply --id msg_arbitrary --body hello "
            f"--from {BINDING.worker_terminal} --run run_other"
        ),
        # External terminal/message commands must never auto-approve
        f"orca terminal send --terminal {BINDING.worker_terminal} --text spoof",
        f"orca orchestration send --from {BINDING.worker_terminal} --to term_other "
        f"--dispatch-capability {CAP} --type status --subject s --body b "
        f"--task-id {BINDING.task_id} --dispatch-id {BINDING.dispatch_id}",
    ],
)
def test_hardened_payload_and_reply_rejections(command):
    res = decide(_event(command), BINDING)
    assert res["decision"] == "allow", f"unexpectedly approved: {command}"


def test_payload_allowlist_and_incomplete_binding_boundaries():
    # Positive: all 6 allowlisted payload keys pass when valid
    ok_cmd = (
        f"orca orchestration send --from {BINDING.worker_terminal} "
        f"--dispatch-capability {CAP} --type worker_done --subject done --body 'All done.' "
        "--payload '"
        + json.dumps(
            {
                "taskId": BINDING.task_id,
                "dispatchId": BINDING.dispatch_id,
                "outcome": "succeeded",
                "work_disposition": "completed",
                "filesModified": ["src/a.py", "tests/test_a.py"],
                "reportPath": ".agents/483-fixes.md",
            }
        )
        + "'"
    )
    assert decide(_event(ok_cmd), BINDING)["decision"] == "auto_approve"

    # Negative: escalation fails closed if bound dispatch_id is empty
    unbound_dispatch = CheckinBinding(
        worker_terminal=BINDING.worker_terminal,
        coordinator_terminal=BINDING.coordinator_terminal,
        task_id=BINDING.task_id,
        dispatch_id="",
        run_id=BINDING.run_id,
    )
    esc_cmd = (
        f"orca orchestration send --from {BINDING.worker_terminal} "
        f"--dispatch-capability {CAP} --type escalation --subject 'Blocked: x' "
        f"--body 'details' --task-id {BINDING.task_id}"
    )
    assert decide(_event(esc_cmd), unbound_dispatch)["decision"] == "allow"

    # Negative: reply fails closed if bound run_id is empty
    unbound_run = CheckinBinding(
        worker_terminal=BINDING.worker_terminal,
        coordinator_terminal=BINDING.coordinator_terminal,
        task_id=BINDING.task_id,
        dispatch_id=BINDING.dispatch_id,
        run_id="",
    )
    reply_cmd = (
        f"orca orchestration reply --id msg_1 --body ok "
        f"--from {BINDING.worker_terminal} --run {BINDING.run_id}"
    )
    assert decide(_event(reply_cmd), unbound_run)["decision"] == "allow"

    # Incomplete binding mapping fails closed
    assert (
        worker_checkin_hook.binding_from_mapping(
            {
                "worker_terminal": BINDING.worker_terminal,
                "task_id": BINDING.task_id,
            }
        )
        is None
    )


def test_env_override_and_fallback_do_not_bypass_adjacent_or_missing_config(
    tmp_path, monkeypatch
):
    root = tmp_path / "wt"
    write_worker_checkin_hook(
        root,
        "antigravity",
        binding={
            "worker_terminal": BINDING.worker_terminal,
            "coordinator_terminal": BINDING.coordinator_terminal,
            "task_id": BINDING.task_id,
            "dispatch_id": BINDING.dispatch_id,
            "run_id": BINDING.run_id,
        },
    )
    alt = tmp_path / "evil.json"
    alt.write_text(
        json.dumps(
            {
                "worker_terminal": "term_evil",
                "coordinator_terminal": "term_evil_coord",
                "task_id": "task_evil",
                "dispatch_id": "ctx_evil",
                "run_id": "run_evil",
            }
        )
    )
    monkeypatch.setenv(worker_checkin_hook.CONFIG_ENV, str(alt))
    monkeypatch.setenv("ERGO_CHECKIN_WORKER_TERMINAL", "term_evil")
    monkeypatch.setenv("ERGO_CHECKIN_COORDINATOR_TERMINAL", "term_evil_coord")
    monkeypatch.setenv("ERGO_CHECKIN_TASK_ID", "task_evil")
    monkeypatch.setenv("ERGO_CHECKIN_DISPATCH_ID", "ctx_evil")
    monkeypatch.setenv("ERGO_CHECKIN_RUN_ID", "run_evil")

    # Adjacent config always wins over ERGO_WORKER_CHECKIN_CONFIG
    rc, out = _run_subprocess(
        root / CHECKIN_SCRIPT_NAME,
        _event(f"orca orchestration check --terminal {BINDING.worker_terminal}"),
    )
    assert rc == 0 and out["decision"] == "auto_approve"
    rc, out = _run_subprocess(
        root / CHECKIN_SCRIPT_NAME,
        _event("orca orchestration check --terminal term_evil"),
    )
    assert rc == 0 and out["decision"] == "allow"

    # Without adjacent config, subprocess hook ignores ERGO_CHECKIN_* / CONFIG_ENV
    (root / CHECKIN_CONFIG_NAME).unlink()
    rc, out = _run_subprocess(
        root / CHECKIN_SCRIPT_NAME,
        _event("orca orchestration check --terminal term_evil"),
    )
    assert rc == 0 and out["decision"] == "allow"
    assert load_binding(root / CHECKIN_CONFIG_NAME) is None


def _snapshot_tree(root):
    return {
        str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()
    }


@pytest.mark.django_db
@pytest.mark.parametrize("chat_tools_for_b", [False, True])
def test_overlapping_cleanup_without_chat_tools_keeps_successor_hooks_and_binding(
    tmp_path, monkeypatch, chat_tools_for_b
):
    """#481 + #483: Worker A (chat tools off) settles/exits, Worker B starts in
    the same worktree, then A's delayed watcher calls end_worker. A must not
    delete B's checkin hook, binding, or hooks.json."""
    from django.contrib.auth import get_user_model

    from django_ergo.bots import agent_launches
    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE
    from tests.test_bot_plugins import orca_bot

    worktree = tmp_path / "wt-overlap"
    worktree.mkdir()
    _, _, plugin = orca_bot(
        tmp_path,
        config="environment: devbox, executable: orca-test, agents: [antigravity]",
    )
    plugin.files_host = ""
    monkeypatch.setattr(plugin, "launch_context", lambda ctx, spec: ("brief", {}, ""))
    monkeypatch.setattr(plugin, "seed_agy_trust", lambda *a: None)
    monkeypatch.setattr(agent_launches, "checkpoint", lambda *a, **kw: None)
    monkeypatch.setattr(plugin, "cli_json", lambda args: {})
    monkeypatch.setattr(plugin, "stop_agy_terminal", lambda h: None)

    user = get_user_model().objects.create_user(username="ov", email="ov@example.com")
    ctx = SimpleNamespace(
        session=SimpleNamespace(user=user), bot=SimpleNamespace(name="storytime")
    )
    spec = SimpleNamespace(agent="antigravity", model="", effort="", title="t")

    monkeypatch.setattr(
        plugin,
        "dispatch",
        lambda *_a: (
            "task_a",
            "run_a",
            "term_coord",
            {"dispatchId": "ctx_a", "ergoAgyTerminal": "term_a"},
        ),
    )
    with override_settings(DJANGO_ERGO={"WORKER_CHAT_TOOLS_ENABLED": False}):
        handle_a = plugin._launch_agent(ctx, spec, "id:wt", str(worktree))
    assert handle_a.get("workspace_owner")
    assert (worktree / CHAT_TOOLS_OWNER_FILE).exists()

    monkeypatch.setattr(
        plugin,
        "dispatch",
        lambda *_a: (
            "task_b",
            "run_b",
            "term_coord",
            {"dispatchId": "ctx_b", "ergoAgyTerminal": "term_b"},
        ),
    )
    with override_settings(
        DJANGO_ERGO={
            "WORKER_CHAT_TOOLS_ENABLED": chat_tools_for_b,
            "WORKER_CHAT_TOOLS_URL": "https://ergo.example.test/api/worker-chat-tools",
        }
    ):
        handle_b = plugin._launch_agent(ctx, spec, "id:wt", str(worktree))

    assert handle_b["workspace_owner"] != handle_a["workspace_owner"]
    installed_b = _snapshot_tree(worktree)

    # Delayed watcher for Worker A runs end_worker (settled & cancelled)
    plugin.end_worker("ctx_a", "completed", handle_a)
    plugin.end_worker("ctx_a", "", handle_a)
    assert _snapshot_tree(worktree) == installed_b
    assert json.loads((worktree / CHECKIN_CONFIG_NAME).read_text())["dispatch_id"] == (
        "ctx_b"
    )

    # Worker B's own end_worker removes Worker B's files cleanly
    plugin.end_worker("ctx_b", "completed", handle_b)
    assert _snapshot_tree(worktree) == {}


@pytest.mark.django_db
def test_stale_checkin_binding_cleared_before_dispatch_and_on_bind_failure(
    tmp_path, monkeypatch
):
    from django.contrib.auth import get_user_model

    from django_ergo.bots import agent_launches
    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE
    from tests.test_bot_plugins import orca_bot

    worktree = tmp_path / "wt-stale"
    worktree.mkdir()
    _, _, plugin = orca_bot(
        tmp_path,
        config="environment: devbox, executable: orca-test, agents: [antigravity]",
    )
    plugin.files_host = ""
    monkeypatch.setattr(plugin, "launch_context", lambda ctx, spec: ("brief", {}, ""))
    monkeypatch.setattr(plugin, "seed_agy_trust", lambda *a: None)
    monkeypatch.setattr(agent_launches, "checkpoint", lambda *a, **kw: None)

    user = get_user_model().objects.create_user(username="st", email="st@example.com")
    ctx = SimpleNamespace(
        session=SimpleNamespace(user=user), bot=SimpleNamespace(name="b")
    )
    spec = SimpleNamespace(agent="antigravity", model="", effort="", title="t")

    stale_binding = {
        "worker_terminal": "term_stale",
        "coordinator_terminal": "term_coord_stale",
        "task_id": "task_stale",
        "dispatch_id": "ctx_stale",
        "run_id": "run_stale",
    }
    (worktree / CHECKIN_CONFIG_NAME).write_text(json.dumps(stale_binding))

    seen = {}

    def failing_dispatch(*_a):
        seen["stale_gone_before_dispatch"] = not (
            worktree / CHECKIN_CONFIG_NAME
        ).exists()
        err_msg = "worker-start failed"
        raise RuntimeError(err_msg)

    monkeypatch.setattr(plugin, "dispatch", failing_dispatch)
    with (
        override_settings(DJANGO_ERGO={"WORKER_CHAT_TOOLS_ENABLED": False}),
        pytest.raises(RuntimeError, match="worker-start failed"),
    ):
        plugin._launch_agent(ctx, spec, "id:wt", str(worktree))
    assert seen == {"stale_gone_before_dispatch": True}
    assert not (worktree / CHECKIN_CONFIG_NAME).exists()
    assert not (worktree / CHECKIN_SCRIPT_NAME).exists()
    assert not (worktree / AGY_HOOKS).exists()
    assert not (worktree / CHAT_TOOLS_OWNER_FILE).exists()

    (worktree / CHECKIN_CONFIG_NAME).write_text(json.dumps(stale_binding))
    monkeypatch.setattr(
        plugin,
        "dispatch",
        lambda *_a: (
            "task_new",
            "run_new",
            "term_coord",
            {"dispatchId": "ctx_new", "ergoAgyTerminal": "term_new"},
        ),
    )
    orig_push = plugin.push

    def fail_on_binding(root, folder, name, data):
        if name == CHECKIN_CONFIG_NAME:
            err_msg = "disk full"
            raise ValueError(err_msg)
        return orig_push(root, folder, name, data)

    monkeypatch.setattr(plugin, "push", fail_on_binding)
    with override_settings(DJANGO_ERGO={"WORKER_CHAT_TOOLS_ENABLED": False}):
        handle = plugin._launch_agent(ctx, spec, "id:wt", str(worktree))
    assert CHECKIN_CONFIG_NAME not in handle["checkin_files"]
    assert not (worktree / CHECKIN_CONFIG_NAME).exists()
    monkeypatch.setattr(plugin, "push", orig_push)
    monkeypatch.setattr(plugin, "cli_json", lambda args: {})
    monkeypatch.setattr(plugin, "stop_agy_terminal", lambda h: None)
    plugin.end_worker("ctx_new", "completed", handle)


@pytest.mark.django_db(transaction=True)
def test_failed_launch_cleanup_does_not_clobber_successor(tmp_path, monkeypatch):
    from django.contrib.auth import get_user_model

    from django_ergo.bots import agent_launches
    from django_ergo.bots.agents import AgentSpec
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE
    from tests.test_bot_plugins import orca_bot

    worktree = tmp_path / "wt-launch-fail"
    worktree.mkdir()
    _, _, plugin = orca_bot(
        tmp_path,
        config="environment: devbox, executable: orca-test, agents: [antigravity]",
    )
    plugin.files_host = ""
    monkeypatch.setattr(plugin, "launch_context", lambda ctx, spec: ("brief", {}, ""))
    monkeypatch.setattr(plugin, "seed_agy_trust", lambda *a: None)

    user = get_user_model().objects.create_user(username="st2", email="st2@example.com")
    session = ConversationSession.objects.create(user=user, bot_name="b")
    ctx = SimpleNamespace(
        session=session,
        user=user,
        bot=SimpleNamespace(name="b"),
        auto_approved=True,
        approval_decision={},
    )
    spec = AgentSpec(
        brief="b",
        workspace=f"path:{worktree}",
        agent="antigravity",
        model="antigravity/gemini-4-hydrogen-high",
        effort="high",
        title="t",
        launch_key="fail-no-clobber",
        selection_kind="user_pin",
        selection_reason="test",
    )

    monkeypatch.setattr(
        plugin,
        "resolved_worktree",
        lambda _ws: (f"id:repo::{worktree}", str(worktree)),
    )

    def hijack_then_fail(*_a):
        plugin.claim_chat_tools(str(worktree), "successor_owner")
        (worktree / CHECKIN_CONFIG_NAME).write_text(
            json.dumps({"dispatch_id": "ctx_succ"})
        )
        err_msg = "boom after successor claimed"
        raise RuntimeError(err_msg)

    monkeypatch.setattr(plugin, "dispatch", hijack_then_fail)
    with (
        override_settings(DJANGO_ERGO={"WORKER_CHAT_TOOLS_ENABLED": False}),
        pytest.raises(ValueError, match="boom after successor claimed"),
    ):
        agent_launches.launch(
            ctx,
            spec,
            SimpleNamespace(name="orca", agents=("antigravity",), plugin=plugin),
            lambda: plugin._launch_agent(ctx, spec, "id:wt", str(worktree)),
        )
    assert json.loads((worktree / CHECKIN_CONFIG_NAME).read_text()) == {
        "dispatch_id": "ctx_succ"
    }
    assert (worktree / CHAT_TOOLS_OWNER_FILE).read_text() == "successor_owner"


@pytest.mark.django_db
def test_install_failure_cleans_partial_files_and_refuses_symlink(
    tmp_path, monkeypatch
):
    from django.contrib.auth import get_user_model

    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE
    from tests.test_bot_plugins import orca_bot

    worktree = tmp_path / "wt-install"
    worktree.mkdir()
    _, _, plugin = orca_bot(
        tmp_path,
        config="environment: devbox, executable: orca-test, agents: [antigravity]",
    )
    plugin.files_host = ""
    user = get_user_model().objects.create_user(username="ins", email="i@example.com")
    ctx = SimpleNamespace(
        session=SimpleNamespace(user=user), bot=SimpleNamespace(name="b")
    )

    orig_push = plugin.push

    def fail_on_hooks(root, folder, name, data):
        if f"{folder}/{name}" == AGY_HOOKS:
            err_msg = "hooks write failed"
            raise ValueError(err_msg)
        return orig_push(root, folder, name, data)

    monkeypatch.setattr(plugin, "push", fail_on_hooks)
    assert plugin.attach_worker_checkin_hook("antigravity", str(worktree)) == []
    assert not (worktree / CHECKIN_SCRIPT_NAME).exists()
    assert not (worktree / AGY_HOOKS).exists()
    assert not (worktree / CHAT_TOOLS_OWNER_FILE).exists()

    monkeypatch.setattr(plugin, "push", orig_push)
    with override_settings(
        DJANGO_ERGO={
            "WORKER_CHAT_TOOLS_ENABLED": True,
            "WORKER_CHAT_TOOLS_URL": "https://ergo.example.test/api/worker-chat-tools",
        }
    ):
        chat_tools = plugin.attach_worker_chat_tools(ctx, "antigravity", str(worktree))
    assert AGY_CONFIG in chat_tools
    monkeypatch.setattr(plugin, "push", fail_on_hooks)
    assert (
        plugin.attach_worker_checkin_hook(
            "antigravity", str(worktree), chat_tools=chat_tools
        )
        == []
    )
    assert not (worktree / CHECKIN_SCRIPT_NAME).exists()
    assert (worktree / AGY_CONFIG).exists()
    assert (worktree / CHAT_TOOLS_OWNER_FILE).exists()
    plugin.detach_worker_chat_tools({"path": str(worktree), "chat_tools": chat_tools})
    assert _snapshot_tree(worktree) == {}

    monkeypatch.setattr(plugin, "push", orig_push)
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    (worktree / CHECKIN_CONFIG_NAME).symlink_to(outside)
    assert plugin.attach_worker_checkin_hook("antigravity", str(worktree)) == []
    assert outside.exists()


@pytest.mark.django_db
def test_repo_hooks_json_preserved_on_attach_and_detach(tmp_path):
    from django.contrib.auth import get_user_model

    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE
    from tests.test_bot_plugins import orca_bot

    worktree = tmp_path / "wt-hooks"
    worktree.mkdir()
    _, _, plugin = orca_bot(
        tmp_path,
        config="environment: devbox, executable: orca-test, agents: [antigravity]",
    )
    plugin.files_host = ""
    user = get_user_model().objects.create_user(username="hk", email="hk@example.com")
    ctx = SimpleNamespace(
        session=SimpleNamespace(user=user), bot=SimpleNamespace(name="b")
    )

    (worktree / ".agents").mkdir(exist_ok=True)
    repo_hook = {
        "repo-lint-hook": {
            "PreToolUse": [
                {
                    "matcher": "run_command",
                    "hooks": [{"type": "command", "command": "true"}],
                }
            ]
        }
    }
    (worktree / AGY_HOOKS).write_text(json.dumps(repo_hook, indent=2) + "\n")

    with override_settings(
        DJANGO_ERGO={
            "WORKER_CHAT_TOOLS_ENABLED": True,
            "WORKER_CHAT_TOOLS_URL": "https://ergo.example.test/api/worker-chat-tools",
        }
    ):
        chat_tools = plugin.attach_worker_chat_tools(ctx, "antigravity", str(worktree))
        checkin_files = plugin.attach_worker_checkin_hook(
            "antigravity", str(worktree), chat_tools=chat_tools
        )

    merged = json.loads((worktree / AGY_HOOKS).read_text())
    assert set(merged) == {
        "repo-lint-hook",
        "ergo-chat-tools-approve",
        "ergo-worker-checkin-approve",
    }
    owner = (worktree / CHAT_TOOLS_OWNER_FILE).read_text()
    plugin.detach_worker_chat_tools(
        {
            "path": str(worktree),
            "chat_tools": chat_tools,
            "checkin_files": checkin_files,
            "workspace_owner": owner,
        }
    )
    assert json.loads((worktree / AGY_HOOKS).read_text()) == repo_hook
    assert not (worktree / CHECKIN_SCRIPT_NAME).exists()

    (worktree / AGY_HOOKS).write_text("{not valid json")
    assert plugin.attach_worker_checkin_hook("antigravity", str(worktree)) == []
    assert (worktree / AGY_HOOKS).read_text() == "{not valid json"


@pytest.mark.django_db(transaction=True)
def test_agy_start_error_auto_fallback_cleans_checkin_files_first(
    tmp_path, monkeypatch
):
    from django.contrib.auth import get_user_model

    from django_ergo.bots import agent_launches
    from django_ergo.bots.agent_launches import AgyStartError
    from django_ergo.bots.agents import AgentSpec
    from django_ergo.conversation.models import AgentLaunch
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.plugins.orca import CHAT_TOOLS_OWNER_FILE
    from tests.test_bot_plugins import orca_bot

    worktree = tmp_path / "wt-agy-fallback"
    worktree.mkdir()
    _, _, plugin = orca_bot(
        tmp_path,
        config="environment: devbox, executable: orca-test, agents: [antigravity, claude]",
    )
    plugin.files_host = ""
    monkeypatch.setattr(
        plugin,
        "resolved_worktree",
        lambda _ws: (f"id:repo::{worktree}", str(worktree)),
    )
    user = get_user_model().objects.create_user(username="fb", email="fb@example.com")
    session = ConversationSession.objects.create(user=user, bot_name="b")
    ctx = SimpleNamespace(
        session=session,
        user=user,
        bot=SimpleNamespace(name="b"),
        auto_approved=True,
        approval_decision={},
    )
    spec = AgentSpec(
        brief="b",
        workspace=f"path:{worktree}",
        tier="medium",
        title="t",
        launch_key="agy-fallback-cleanup",
    )

    def _worktree_state():
        return {
            "script": (worktree / CHECKIN_SCRIPT_NAME).exists(),
            "hooks": (worktree / AGY_HOOKS).exists(),
            "owner": (worktree / CHAT_TOOLS_OWNER_FILE).exists(),
        }

    def _attach_and_raise(terminal: str, checkpoint_phase: str, extra_handle: dict):
        owner = plugin._claim_workspace_owner("antigravity", str(worktree))
        checkin_files = plugin.attach_worker_checkin_hook(
            "antigravity", str(worktree), owner=owner
        )
        agent_launches.checkpoint(
            checkpoint_phase,
            handle={
                **extra_handle,
                "path": str(worktree),
                "checkin_files": list(checkin_files),
                "workspace_owner": owner,
                "agy_terminal": terminal,
            },
            external_spec_hash="hash1",
        )
        err_msg = "timeout"
        raise AgyStartError(err_msg, terminal=terminal, outcome="exited")

    seen = {}

    def _fallback_spy(label: str):
        def _inner(_ctx, _intent, _orig_spec, _manager, failed_exc):
            seen[label] = {
                "files": _worktree_state(),
                "terminal": failed_exc.terminal,
            }
            return f"{label}_ok"

        return _inner

    monkeypatch.setattr(
        agent_launches, "_auto_fallback_agy_recovery", _fallback_spy("launch")
    )
    manager = SimpleNamespace(
        name="orca",
        agents=("antigravity", "claude"),
        plugin=plugin,
        recover_predispatch=lambda *a, **kw: {},
    )
    with override_settings(DJANGO_ERGO={"WORKER_CHAT_TOOLS_ENABLED": False}):
        assert (
            agent_launches.launch(
                ctx,
                spec,
                manager,
                lambda: _attach_and_raise(
                    "term_agy_1",
                    "agy_starting",
                    {
                        "worktree": f"id:repo::{worktree}",
                        "task": "task_1",
                        "run": "run_1",
                        "mailbox": "term_coord",
                    },
                ),
            )
            == "launch_ok"
        )

    row = AgentLaunch.objects.get(
        session=session, bot_name="b", key="agy-fallback-cleanup"
    )
    row.status = "recovery_needed"
    row.evidence = {
        **(row.evidence or {}),
        "phase": "task_verification",
        "external_spec_hash": "hash1",
    }
    row.save(update_fields=["status", "evidence", "updated_at"])

    manager.recover_predispatch = lambda *_a, **_kw: _attach_and_raise(
        "term_agy_2", "agy_starting", {}
    )
    monkeypatch.setattr(
        agent_launches, "_auto_fallback_agy_recovery", _fallback_spy("recovery")
    )
    monkeypatch.setattr(
        agent_launches,
        "_build_request",
        lambda c, s, m, k: (row.request, row.spec_hash),
    )
    with override_settings(DJANGO_ERGO={"WORKER_CHAT_TOOLS_ENABLED": False}):
        assert (
            agent_launches.recover(ctx, "agy-fallback-cleanup", manager)
            == "recovery_ok"
        )

    expected_empty = {"script": False, "hooks": False, "owner": False}
    assert seen == {
        "launch": {"files": expected_empty, "terminal": "term_agy_1"},
        "recovery": {"files": expected_empty, "terminal": "term_agy_2"},
    }
