"""The former Orca module remains a patchable package facade."""

from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

import pytest

from django_ergo.plugins import orca

LEGACY_SYMBOLS = [
    "ACTIVITY_CHARS",
    "ACTIVITY_ENTRIES",
    "AGENT_START_GRACE_SECONDS",
    "AGY_COLD_START_MAX_ATTEMPTS",
    "AGY_MODEL",
    "AGY_NOT_READY",
    "AGY_READY_LINE",
    "AGY_READY_POLL_SECONDS",
    "AGY_READY_READS",
    "AGY_READY_TIMEOUT_SECONDS",
    "ANSI",
    "ARGS_SCHEMA",
    "AgentCheck",
    "AgentManager",
    "AgentQuestion",
    "AgentSpec",
    "BotPlugin",
    "BotTool",
    "CHAT_TOOLS_OWNER_FILE",
    "CHAT_TOOLS_OWNER_PREFIX",
    "EPOCH_MS_FROM",
    "FunctionToolkit",
    "INPUT_KEYS",
    "LOG_CHARS",
    "LOG_LINES",
    "MAX_OUTPUT_CHARS",
    "NO_JSON",
    "OMP_EFFORT_ROLES",
    "OMP_HEADER_MODEL",
    "OMP_MODEL_CHECK_LIMIT",
    "OMP_MODEL_PROOF_SECONDS",
    "OMP_MODEL_ROLES",
    "OMP_SESSION_CLOCK_SLACK",
    "OMP_STATUS_MODEL",
    "OrcaAgents",
    "OrcaError",
    "OrcaPlugin",
    "POLL_SECONDS",
    "Path",
    "QUARANTINED_STATUS",
    "READ_ONLY",
    "SETTLED",
    "SHELL_PROMPT",
    "STALL_MINUTES",
    "TARGET_FLAGS",
    "TERMINAL_GONE_GRACE_SECONDS",
    "TRACKED_ONLY",
    "TRUST_PROMPT",
    "TRUST_PROMPT_LINES",
    "TYPE_CHECKING",
    "TextContextSource",
    "USAGE_MINUTES",
    "UTC",
    "_SAFE_PRE_DISPATCH_ORCA_ERRORS",
    "_STALE_MAILBOX_ERRORS",
    "_block_text",
    "_can_safely_stop_agy",
    "_epoch",
    "_first_key",
    "_first_path",
    "_is_stale_mailbox_error",
    "_mail_args",
    "_omp_terminal_model",
    "_set_launch_model",
    "_stop_omp",
    "_tool_input",
    "agent_blocked",
    "agy_launch_flags",
    "agy_launch_receipt",
    "agy_ready",
    "agy_screen",
    "annotations",
    "antigravity_model",
    "base64",
    "bot_tool",
    "clip",
    "closed_to",
    "command_of",
    "compact",
    "datetime",
    "hashlib",
    "instruction_protocol",
    "is_read_only",
    "is_secret",
    "json",
    "keep_fields",
    "log",
    "logging",
    "orca_pre_wake_gate",
    "orca_pre_wake_gate_applies",
    "orca_pre_wake_gate_recheck",
    "orca_screen",
    "output_entries",
    "re",
    "record_agent_usage",
    "register_wake_liveness_gate",
    "screen_note",
    "scrubbed_env",
    "shlex",
    "shutil",
    "subprocess",
    "suppress",
    "time",
    "timedelta",
    "trim",
    "uuid",
    "wakes",
]


def test_legacy_module_symbols_remain_importable():
    assert set(LEGACY_SYMBOLS) <= vars(orca).keys()


@pytest.fixture
def plugin():
    instance = object.__new__(orca.OrcaPlugin)
    instance.environment = ""
    instance.executable = "orca"
    instance.timeout = 120
    instance.files_host = ""
    return instance


def test_cli_uses_rebound_facade_collaborators(plugin, monkeypatch):
    process = SimpleNamespace(returncode=0, stdout="raw result", stderr="")
    runner = Mock(return_value=process)
    monkeypatch.setattr(orca, "subprocess", SimpleNamespace(run=runner))
    monkeypatch.setattr(orca, "scrubbed_env", lambda: {"SAFE": "value"})
    with patch(
        "django_ergo.plugins.orca.compact", return_value="patched result"
    ) as compact:
        assert plugin.run(["status"]) == "patched result"
    compact.assert_called_once_with("raw result", None)
    assert runner.call_args.kwargs["env"] == {"SAFE": "value"}


def test_helper_calls_resolve_through_facade(monkeypatch):
    with patch("django_ergo.plugins.orca.command_of", return_value=("status",)):
        assert orca.is_read_only(["otherwise-mutating"])
    monkeypatch.setattr(
        orca, "keep_fields", lambda value, fields: "patched nested result"
    )
    assert orca.compact('{"items": [1]}', ["id"]) == '"patched nested result"'


def test_dispatch_raises_rebound_facade_error(plugin, monkeypatch):
    class PatchedError(ValueError):
        def __init__(self, message, code, **kwargs):
            super().__init__(message)
            self.code = code

    monkeypatch.setattr(orca, "OrcaError", PatchedError)
    monkeypatch.setattr(
        orca.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1,
            stdout='{"ok": false, "error": {"message": "broken", "code": "sample"}}',
            stderr="",
        ),
    )
    with pytest.raises(PatchedError, match="broken") as exc:
        plugin.cli_json(["status"])
    assert exc.value.code == "sample"


@pytest.mark.parametrize(
    ("method", "args", "script_name"),
    [
        ("run_scanner", ([],), "agent_usage_scan.py"),
        ("scope_metadata", (), "orca_scope.py"),
        (
            "omp_session_models",
            ({"path": "/worktree", "launched_at": 100},),
            "orca_omp_session.py",
        ),
        ("seed_folder_trust", ("id:worktree", "/worktree", "claude"), "orca_trust.py"),
    ],
)
def test_helper_scripts_still_resolve_beside_package(
    plugin, monkeypatch, method, args, script_name
):
    runner = Mock(return_value=SimpleNamespace(returncode=0, stdout="{}", stderr=""))
    monkeypatch.setattr(orca.subprocess, "run", runner)
    monkeypatch.setattr(
        plugin,
        "cli_json",
        lambda args: {"repoId": "repo", "path": "/worktree"}
        if args[0] == "worktree"
        else {"repos": [{"id": "repo"}]},
    )
    getattr(plugin, method)(*args)
    expected = orca.Path(orca.__file__).parent.parent / script_name
    assert runner.call_args.kwargs["input"] == expected.read_text(encoding="utf-8")
