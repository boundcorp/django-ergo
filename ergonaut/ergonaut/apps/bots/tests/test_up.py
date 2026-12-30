import shutil
import sys

import pytest
from django.test import override_settings

from ergonaut import up


def test_without_redis_or_garage_it_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(up.shutil, "which", lambda name: None)
    sup = up.Supervisor(env={})
    assert up.start_redis(sup, tmp_path) is False
    up.start_garage(sup, tmp_path)
    assert "CELERY_BROKER_URL" not in sup.env
    assert "S3_ENDPOINT_URL" not in sup.env
    assert sup.env["MEDIA_ROOT"] == str(tmp_path / "media")


@pytest.mark.skipif(not shutil.which("redis-server"), reason="redis-server not installed")
def test_starts_redis_and_points_celery_at_it(tmp_path):
    sup = up.Supervisor(env={"ERGONAUT_REDIS_PORT": "6391"})
    try:
        assert up.start_redis(sup, tmp_path) is True
        assert sup.env["CELERY_BROKER_URL"] == "redis://127.0.0.1:6391/0"
        assert up._redis_ping(6391)
    finally:
        sup.stop()


def test_watch_stops_when_a_process_exits():
    sup = up.Supervisor()
    sup.start("sleeper", sys.executable, "-c", "import time; time.sleep(30)")
    sup.start("quitter", sys.executable, "-c", "raise SystemExit(3)")
    try:
        assert sup.watch() == 3
    finally:
        sup.stop()
    assert sup.procs["sleeper"].poll() is not None


def test_free_port_skips_a_busy_one():
    import socket

    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        taken = busy.getsockname()[1]
        assert up.free_port(taken) != taken


def test_other_commands_use_the_services_a_running_up_started(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", "postgres://mine")
    for name in ("CELERY_BROKER_URL", "REDIS_URL"):
        monkeypatch.setenv(name, "")  # so monkeypatch puts back what attach() sets
        monkeypatch.delenv(name)
    sup = up.Supervisor()
    sup.env["CELERY_BROKER_URL"] = "redis://127.0.0.1:6400/0"
    sup.env["REDIS_URL"] = "redis://127.0.0.1:6400/0"
    sup.env["DATABASE_URL"] = "postgres://up"
    up.write_state(sup, tmp_path)

    assert sorted(up.attach()) == ["CELERY_BROKER_URL", "REDIS_URL"]
    assert up.os.environ["CELERY_BROKER_URL"] == "redis://127.0.0.1:6400/0"
    assert up.os.environ["DATABASE_URL"] == "postgres://mine"  # what this process sets wins
    assert (tmp_path / up.STATE_FILE).stat().st_mode & 0o077 == 0

    up.clear_state(tmp_path)
    assert not (tmp_path / up.STATE_FILE).exists()


def test_a_stopped_up_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CELERY_BROKER_URL", "")
    monkeypatch.delenv("CELERY_BROKER_URL")
    (tmp_path / up.STATE_FILE).write_text('{"pid": 999999999, "env": {"CELERY_BROKER_URL": "redis://x"}}')

    assert up.attach() == []
    assert "CELERY_BROKER_URL" not in up.os.environ


def test_a_command_next_to_up_queues_tasks_instead_of_running_them(tmp_path, monkeypatch):
    """Importing ergonaut loads its settings, so attach() must already have run by then."""
    import json
    import os
    import subprocess

    sup = up.Supervisor()
    sup.env["CELERY_BROKER_URL"] = "redis://127.0.0.1:6400/0"
    up.write_state(sup, tmp_path)  # this test process stands in for the running up
    env = {k: v for k, v in os.environ.items() if k not in ("CELERY_BROKER_URL", "REDIS_URL")}
    env.update(DATA_DIR=str(tmp_path), DJANGO_SETTINGS_MODULE="ergonaut.settings")
    code = (
        "import json, ergonaut; from django.conf import settings; "
        "print(json.dumps([settings.CELERY_BROKER_URL, getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False)]))"
    )
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert json.loads(out.stdout.strip().splitlines()[-1]) == ["redis://127.0.0.1:6400/0", False]


def test_up_local_skips_redis_celery_beat_garage_and_binds_loopback(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://127.0.0.1:6379/0")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("ERGONAUT_LOCAL_AUTO_LOGIN", raising=False)

    calls: list[tuple[str, tuple]] = []

    def fake_pg(sup, data):
        calls.append(("pg", (data,)))
        sup.env["DATABASE_URL"] = "postgres://embedded"

    monkeypatch.setattr(up, "start_postgres", fake_pg)
    monkeypatch.setattr(up, "start_redis", lambda *a: pytest.fail("redis must not start in --local"))
    monkeypatch.setattr(up, "start_garage", lambda *a: pytest.fail("garage must not start in --local"))
    monkeypatch.setattr(up.subprocess, "run", lambda cmd, **kw: calls.append(("run", tuple(cmd))))

    started: dict[str, tuple[tuple[str, ...], dict[str, str]]] = {}

    def fake_start(self, name, *args, **kwargs):
        started[name] = (args, dict(self.env))
        return None

    monkeypatch.setattr(up.Supervisor, "start", fake_start)
    monkeypatch.setattr(up.Supervisor, "watch", lambda self: 0)
    monkeypatch.setattr(up.Supervisor, "stop", lambda self: None)

    assert up.up(["--local"]) == 0
    assert [c[0] for c in calls if c[0] == "pg"] == ["pg"]
    assert list(started.keys()) == ["web"]
    cmd, env = started["web"]
    assert "--host" in cmd and cmd[cmd.index("--host") + 1] == "127.0.0.1"
    assert "--port" in cmd and cmd[cmd.index("--port") + 1] == "8822"
    assert "--lifespan" in cmd and cmd[cmd.index("--lifespan") + 1] == "on"
    assert env["ERGONAUT_RUNTIME"] == "local"
    assert env["ERGONAUT_BIND_HOST"] == "127.0.0.1"
    assert "CELERY_BROKER_URL" not in env
    assert "REDIS_URL" not in env
    assert env["MEDIA_ROOT"] == str(tmp_path / "media")

    # Respects explicit DATABASE_URL and --host / --port overrides.
    monkeypatch.setenv("DATABASE_URL", "postgres://explicit-db")
    calls.clear()
    started.clear()
    assert up.up(["--local", "--host", "localhost", "--port", "9090"]) == 0
    assert not any(c[0] == "pg" for c in calls)
    cmd2, env2 = started["web"]
    assert cmd2[cmd2.index("--host") + 1] == "localhost"
    assert cmd2[cmd2.index("--port") + 1] == "9090"
    assert env2["DATABASE_URL"] == "postgres://explicit-db"


@pytest.mark.parametrize("auto_val", ["true", "1", "yes", "on"])
@pytest.mark.parametrize("bad_host", ["0.0.0.0", "::", "192.168.1.10", "0.0.0.0:8822", "myhost.local"])
def test_up_local_auto_login_refuses_non_loopback_hosts(tmp_path, monkeypatch, capsys, auto_val, bad_host):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ERGONAUT_LOCAL_AUTO_LOGIN", auto_val)
    monkeypatch.setattr(up, "start_postgres", lambda *a: pytest.fail("must fail before starting postgres"))
    monkeypatch.setattr(up.Supervisor, "start", lambda *a, **kw: pytest.fail("must fail before starting processes"))

    assert up.up(["--local", "--host", bad_host]) != 0
    assert "refusing to start" in capsys.readouterr().err


@pytest.mark.parametrize("good_host", ["127.0.0.1", "localhost", "::1"])
@override_settings(ALLOWED_HOSTS=["127.0.0.1", "localhost", "::1"])
def test_up_local_auto_login_allows_loopback_hosts(tmp_path, monkeypatch, good_host):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", "postgres://explicit-db")
    monkeypatch.setenv("ERGONAUT_LOCAL_AUTO_LOGIN", "true")
    monkeypatch.setattr(up.subprocess, "run", lambda cmd, **kw: None)
    started = []
    monkeypatch.setattr(up.Supervisor, "start", lambda self, name, *args, **kw: started.append((name, args)))
    monkeypatch.setattr(up.Supervisor, "watch", lambda self: 0)
    monkeypatch.setattr(up.Supervisor, "stop", lambda self: None)

    assert up.up(["--local", "--host", good_host]) == 0
    assert started and started[0][0] == "web"


@pytest.mark.parametrize("source", ["HOST", "UVICORN_HOST", "ERGONAUT_BIND_HOST"])
@override_settings(ALLOWED_HOSTS=["localhost"])
def test_up_auto_login_refuses_conflicting_bind_sources(monkeypatch, source):
    monkeypatch.setenv("ERGONAUT_LOCAL_AUTO_LOGIN", "true")
    monkeypatch.setenv(source, "0.0.0.0")
    monkeypatch.setattr(up.Supervisor, "start", lambda *a, **kw: pytest.fail("must reject before starting"))
    assert up.up(["--local", "--host", "localhost"]) == 1


def test_cli_web_refuses_auto_login_before_migrations(monkeypatch):
    from ergonaut import cli

    monkeypatch.setenv("ERGONAUT_LOCAL_AUTO_LOGIN", "true")
    monkeypatch.setattr(up, "attach", lambda: None)
    monkeypatch.setattr(cli, "manage", lambda *a: pytest.fail("must reject before migrations"))
    assert cli.main(["web"]) == 1


def test_up_local_defaults_bot_migrate_path_to_data_bots(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", "postgres://explicit-db")
    monkeypatch.delenv("ERGONAUT_BOTS", raising=False)
    monkeypatch.delenv("ERGONAUT_LOCAL_AUTO_LOGIN", raising=False)

    ran: list[list[str]] = []
    monkeypatch.setattr(up.subprocess, "run", lambda cmd, **kw: ran.append(list(cmd)))
    monkeypatch.setattr(up.Supervisor, "start", lambda self, name, *args, **kw: None)
    monkeypatch.setattr(up.Supervisor, "watch", lambda self: 0)
    monkeypatch.setattr(up.Supervisor, "stop", lambda self: None)

    assert up.up(["--local"]) == 0
    migrate_cmds = [cmd for cmd in ran if "ergo_bot_migrate" in cmd]
    assert migrate_cmds == [
        [sys.executable, "-m", "ergonaut.cli", "manage", "ergo_bot_migrate", str(tmp_path / "bots")]
    ]

    ran.clear()
    monkeypatch.setenv("ERGONAUT_BOTS", "/custom/bots")
    assert up.up(["--local"]) == 0
    migrate_cmds = [cmd for cmd in ran if "ergo_bot_migrate" in cmd]
    assert migrate_cmds == [[sys.executable, "-m", "ergonaut.cli", "manage", "ergo_bot_migrate", "/custom/bots"]]
