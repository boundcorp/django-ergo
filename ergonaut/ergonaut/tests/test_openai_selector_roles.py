"""Ergonaut roles with only BOUNDCORP_ORG_OPENAI_KEY set (old name absent),
and keyless boot of the roles that must never build an OpenAI client."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ERGONAUT = HERE.parents[1]
SRC = ERGONAUT.parent / "src"
ORG, OLD = "BOUNDCORP_ORG_OPENAI_KEY", "OPENAI_API_KEY"
CONSUMER_ROLES = ["web", "celery", "bots", "bot-tasks", "voice-bridge"]


def probe(env_extra, role):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", "/"),
        "PYTHONPATH": f"{ERGONAUT}:{SRC}",
        "DJANGO_SETTINGS_MODULE": "ergonaut.settings",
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
    assert out["used"] == ["org-fake"]  # chat, embeddings and transcription
    assert out["transcriber"] is True
    assert out["voice"] == "org-fake"


@pytest.mark.parametrize("role", CONSUMER_ROLES)
@pytest.mark.parametrize("value", [None, ""])
def test_role_refuses_without_falling_back_to_the_old_name(role, value):
    env = {"ERGONAUT_OPENAI_API_KEY_ENV": ORG, OLD: "ambient-fake"}
    if value is not None:
        env[ORG] = value
    out = probe(env, role)
    assert ORG in out["errors"]["all"]
    assert out["used"] == []  # ambient-fake was never sent anywhere
    assert ORG in out["errors"]["voice"]


def test_unset_selector_is_unchanged():
    out = probe({OLD: "ambient-fake"}, "web")
    assert out["selector"] == ""
    assert out["used"] == ["ambient-fake"]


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
