"""Standard-library remote client regression tests; never start actual servers."""

import importlib.util
import json
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import django_ergo.bots
import pytest


@pytest.fixture
def remote():
    path = Path(django_ergo.bots.__file__).parent / "skill_library" / "ergo-client" / "scripts" / "ergonaut_remote.py"
    spec = importlib.util.spec_from_file_location("remote_local_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_approval_id_display_and_submission(remote, capsys, tmp_path):
    approvals = [{"name": "bash", "input": {"command": "echo 'reviewed'"}}]
    call = {
        "id": "outer-id",
        "kind": "chat_reply",
        "approval_call_id": "paused-id",
        "status": "awaiting_approval",
        "pending_approvals": approvals,
    }
    remote.print_reply(call, "session")
    text = capsys.readouterr().out
    assert "Approval call ID: paused-id" in text
    command = text.split("Answer with: ")[1].strip()
    parsed = remote.parser().parse_args(shlex.split(command)[1:])
    assert parsed.shown_call_id == "paused-id"
    assert json.loads(parsed.shown_approvals) == approvals
    assert remote._extract_approval_from_show(json.dumps(call)) == ("paused-id", approvals)
    assert remote._extract_approval_from_show(json.dumps({"calls": [call]})) == ("paused-id", approvals)
    assert remote._extract_approval_from_show(text) == ("paused-id", approvals)
    client = Mock()
    client.post.return_value = {}
    remote.resolve_session = lambda client, session: session
    remote.snapshot = lambda *args: {}
    assert remote.cmd_approve(client, parsed) == 0
    client.post.assert_called_once_with(
        "/sessions/session/approvals", {"approve": True, "shown_call_id": "paused-id", "shown_approvals": approvals}
    )
    del call["approval_call_id"]
    assert remote._extract_approval_from_show(json.dumps(call))[0] == "outer-id"
    # Single-call payload with approval_call_id and no id key is also accepted.
    approval_only = {"approval_call_id": "paused-only-id", "pending_approvals": approvals}
    assert remote._extract_approval_from_show(json.dumps(approval_only)) == ("paused-only-id", approvals)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
def test_status_ensure_up(remote, tmp_path, monkeypatch, capsys, host):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    probe = Mock()
    probe.get.side_effect = [remote.ApiError(0, "offline"), remote.ApiError(0, "starting"), {"username": "local"}]
    monkeypatch.setattr(remote, "Client", Mock(return_value=probe))
    popen = Mock()
    popen.return_value.poll.return_value = None
    monkeypatch.setattr(remote.subprocess, "Popen", popen)
    monkeypatch.setattr(remote.time, "sleep", lambda seconds: None)
    fake_bin = tmp_path / "venv" / "bin"
    fake_bin.mkdir(parents=True)
    fake_python = fake_bin / "python"
    fake_python.write_text("")
    fake_ergonaut = fake_bin / "ergonaut"
    fake_ergonaut.write_text("#!/bin/sh\n")
    fake_ergonaut.chmod(0o755)
    monkeypatch.setattr(remote.sys, "executable", str(fake_python))
    args = SimpleNamespace(ensure_up=True, wait_timeout=1, json=True)
    assert remote.cmd_status(SimpleNamespace(url=f"http://{host}:8823", key="secret"), args) == 0
    assert json.loads(capsys.readouterr().out)["healthy"] is True
    command = popen.call_args.args[0]
    assert command == [str(fake_ergonaut), "up", "--local", "--host", host.strip("[]"), "--port", "8823"]
    assert popen.call_args.kwargs["start_new_session"] is True
    assert (tmp_path / "ergonaut-local.log").exists()


def test_status_ensure_up_falls_back_to_path_and_fails_fast_on_crash(remote, tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    probe = Mock()
    probe.get.side_effect = remote.ApiError(0, "offline")
    monkeypatch.setattr(remote, "Client", Mock(return_value=probe))
    popen = Mock()
    popen.return_value.poll.return_value = 2
    monkeypatch.setattr(remote.subprocess, "Popen", popen)
    monkeypatch.setattr(remote.time, "sleep", lambda seconds: pytest.fail("must fail fast when child exits"))
    # No sibling ergonaut binary next to sys.executable -> falls back to "ergonaut" on PATH.
    monkeypatch.setattr(remote.sys, "executable", str(tmp_path / "no-bin" / "python"))
    args = SimpleNamespace(ensure_up=True, wait_timeout=60, json=False)
    with pytest.raises(remote.ApiError, match="exited with status 2.*ergonaut-local.log"):
        remote.cmd_status(SimpleNamespace(url="http://127.0.0.1:8823", key="secret"), args)
    assert popen.call_args.args[0][0] == "ergonaut"


def test_status_remote_refused_and_auth_error_not_started(remote, monkeypatch):
    popen = Mock()
    monkeypatch.setattr(remote.subprocess, "Popen", popen)
    args = SimpleNamespace(ensure_up=True, wait_timeout=0, json=False)
    with pytest.raises(ValueError, match="loopback"):
        remote.cmd_status(SimpleNamespace(url="https://production.example", key="secret"), args)
    probe = Mock()
    probe.get.side_effect = remote.ApiError(401, "bad key")
    monkeypatch.setattr(remote, "Client", Mock(return_value=probe))
    with pytest.raises(remote.ApiError, match="401"):
        remote.cmd_status(SimpleNamespace(url="http://localhost:8822", key="secret"), args)
    popen.assert_not_called()


def test_status_healthy_and_timeout(remote, monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    probe = Mock()
    probe.get.return_value = {"username": "local"}
    monkeypatch.setattr(remote, "Client", Mock(return_value=probe))
    popen = Mock()
    popen.return_value.poll.return_value = None
    monkeypatch.setattr(remote.subprocess, "Popen", popen)
    args = SimpleNamespace(ensure_up=False, wait_timeout=0, json=False)
    assert remote.cmd_status(SimpleNamespace(url="http://localhost:8822", key="secret"), args) == 0
    assert "Healthy and authenticated" in capsys.readouterr().out
    probe.get.side_effect = remote.ApiError(0, "offline")
    args.ensure_up = True
    with pytest.raises(remote.ApiError, match="offline"):
        remote.cmd_status(SimpleNamespace(url="http://localhost:8822", key="secret"), args)


def test_report_git_detection_and_credentials(remote, tmp_path, capsys):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)  # noqa: S603,S607

    git("init", "-b", "feature")
    git("remote", "add", "origin", "https://user:token@github.com/org/repo.git?secret=hidden#frag")
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    client = Mock()
    client.post.return_value = {"session_id": "session", "bot": "devbox"}
    args = remote.parser().parse_args(
        ["report-work", "--summary", "Built retries", "--cwd", str(tmp_path), "--tags", "fix, retries"]
    )
    assert remote.cmd_report_work(client, args) == 0
    path, body = client.post.call_args.args
    assert path == "/bots/spoke/report-work"
    assert body["repo"] == "https://github.com/org/repo.git"
    assert body["branch"] == "feature"
    assert body["default_branch"] == "main"
    assert body["repo_root"] == str(tmp_path)
    assert body["tags"] == ["fix", "retries"]
    assert "token" not in capsys.readouterr().out
    args.repo, args.branch, args.default_branch = "ssh://git:secret@host/org/repo.git", "override", "trunk"
    args.session = "existing"
    remote.cmd_report_work(client, args)
    body = client.post.call_args.args[1]
    assert body["repo"] == "ssh://host/org/repo.git"
    assert body["branch"] == "override" and body["default_branch"] == "trunk"
    assert body["session_id"] == "existing"


def test_report_no_remote_uses_local_root(remote, tmp_path):
    client = Mock()
    client.post.return_value = {"session_id": "session", "bot": "dev"}
    args = remote.parser().parse_args(["report-work", "--summary", "Local work", "--cwd", str(tmp_path)])
    remote.cmd_report_work(client, args)
    assert client.post.call_args.args[1]["repo"] == str(tmp_path)


def test_sanitized_remote_preserves_windows_paths_and_rejects_arbitrary_schemes(remote):
    assert remote.sanitized_remote(r"C:\Users\dev\repo") == r"C:\Users\dev\repo"
    assert remote.sanitized_remote("C:/Users/dev/repo") == "C:/Users/dev/repo"
    assert remote.sanitized_remote("javascript:alert(1)") == "javascript:alert(1)"
    assert remote.sanitized_remote("git@github.com:org/repo.git") == "ssh://github.com/org/repo.git"
    assert remote.sanitized_remote("github.com:org/repo.git") == "ssh://github.com/org/repo.git"
