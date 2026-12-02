"""Ergonaut roles with only BOUNDCORP_ORG_OPENAI_KEY set (old name absent),
and keyless boot of the roles that must never build an OpenAI client."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ERGONAUT = HERE.parents[1]
SRC = ERGONAUT.parent / "src"
ORG, OLD = "BOUNDCORP_ORG_OPENAI_KEY", "OPENAI_API_KEY"
CONSUMER_ROLES = ["web", "celery", "bots", "bot-tasks", "voice-bridge"]


def probe(env_extra, role, *, prepare_home=None):
    with tempfile.TemporaryDirectory(prefix="ergo-role-") as home:
        if prepare_home is not None:
            prepare_home(Path(home))
        env = {
            "PATH": os.environ["PATH"],
            "HOME": home,
            "PYTHONPATH": f"{ERGONAUT}:{SRC}",
            "DJANGO_SETTINGS_MODULE": "ergonaut.settings",
            "ERGO_TEST_ISOLATED": "1",
            "ERGONAUT_ROLE": role,
            **env_extra,
        }
        done = subprocess.run(  # noqa: S603
            [sys.executable, str(HERE / "openai_role_probe.py"), "--preflight"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert done.returncode == 0, done.stderr[-2000:]
        return json.loads(done.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("role", CONSUMER_ROLES)
def test_role_uses_only_the_org_key(role):
    out = probe({"ERGONAUT_OPENAI_API_KEY_ENV": ORG, ORG: "org-fake"}, role)
    assert out["errors"] == {}
    assert out["constructed"] == 3
    assert out["used"] == ["org-fake"] * 3
    assert out["requests"] == ["/v1/embeddings", "/v1/chat/completions", "/v1/audio/transcriptions"]
    assert out["transcriber"] is True
    assert out["voice"] == "org-fake"


@pytest.mark.parametrize("role", CONSUMER_ROLES)
@pytest.mark.parametrize("value", [None, ""])
def test_role_refuses_without_falling_back_to_the_old_name(role, value):
    env = {"ERGONAUT_OPENAI_API_KEY_ENV": ORG, OLD: "ambient-fake"}
    if value is not None:
        env[ORG] = value
    out = probe(env, role)
    assert all(ORG in out["errors"][name] for name in ("embedding", "chat", "transcription"))
    assert out["used"] == []  # ambient-fake was never sent anywhere
    assert out["constructed"] == 0
    assert ORG in out["errors"]["voice"]


def test_unset_selector_is_unchanged():
    out = probe({OLD: "ambient-fake"}, "web")
    assert out["selector"] == ""
    assert out["used"] == ["ambient-fake"] * 3


@pytest.fixture
def no_openai_client(monkeypatch):
    import openai

    def boom(*args, **kwargs):
        pytest.fail("an OpenAI client was initialized")

    monkeypatch.setattr(openai, "OpenAI", boom)
    monkeypatch.setattr(openai, "AsyncOpenAI", boom)
    monkeypatch.delenv(OLD, raising=False)
    monkeypatch.delenv(ORG, raising=False)


@pytest.mark.django_db
def test_migrate_boots_keyless(no_openai_client):
    from django.core.management import call_command

    call_command("check")
    call_command("migrate", plan=True, verbosity=0)
    call_command("makemigrations", check=True, dry_run=True, verbosity=0)


def test_beat_schedule_loads_keyless(no_openai_client):
    from celery.beat import Scheduler

    from ergonaut.celery import app

    scheduler = Scheduler(app, lazy=True)
    scheduler.setup_schedule()
    names = set(scheduler.schedule)
    assert "reconcile-runpod" in names
    assert "check-live-watches" in names


@pytest.mark.django_db
def test_runpod_maintenance_entry_runs_keyless(no_openai_client):
    from ergonaut.apps.bots.tasks import reconcile_runpod
    from ergonaut.celery import app

    assert reconcile_runpod.queue == "runpod_maintenance"
    assert reconcile_runpod.name in app.tasks
    assert reconcile_runpod.run() == {}


def test_keyless_commands_boot_before_client_construction():
    # A clean environment and HOME prevent up.attach() or inherited keys from
    # influencing setup. The script installs SDK tripwires before django.setup().
    with tempfile.TemporaryDirectory(prefix="ergo-keyless-") as home:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": home,
            "PYTHONPATH": f"{ERGONAUT}:{SRC}",
            "ERGO_TEST_ISOLATED": "1",
            "TEST_OPENAI": "false",
        }
        done = subprocess.run(  # noqa: S603
            [sys.executable, str(HERE / "openai_keyless_boot.py")],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        assert "PASS:" in done.stdout


def test_role_probe_does_not_restore_key_from_host_up_state():
    """A keyless role never takes a key from ``~/.ergonaut/up.json``.

    All state is synthetic: the probe's HOME is a temp dir holding a fake up.json.
    """

    def write_up_state(home):
        state = home / ".ergonaut"
        state.mkdir()
        (state / "up.json").write_text(json.dumps({"pid": os.getpid(), "env": {ORG: "fake-restored-from-up-state"}}))

    out = probe(
        {"ERGONAUT_OPENAI_API_KEY_ENV": ORG, OLD: "fake-old"},
        "web",
        prepare_home=write_up_state,
    )
    assert out["used"] == [], "keyless probe restored a credential from up.json"
    assert ORG in out["errors"]["embedding"]
