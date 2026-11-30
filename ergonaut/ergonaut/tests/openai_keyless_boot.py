"""Actual disposable DB migration and bot-table migration; SDK tripwire before setup."""

import os
import tempfile
from pathlib import Path

import openai


def forbidden(*args, **kwargs):
    raise AssertionError("OpenAI client constructed during keyless boot")


openai.OpenAI = forbidden
openai.AsyncOpenAI = forbidden
for name in ("OPENAI_API_KEY", "BOUNDCORP_ORG_OPENAI_KEY", "ERGONAUT_OPENAI_API_KEY_ENV", "VOICE_OPENAI_API_KEY_ENV"):
    assert name not in os.environ, name
os.environ["DJANGO_SETTINGS_MODULE"] = "ergonaut.settings"
import django

django.setup()
from django.core.management import call_command
from django.db import connection

call_command("check")
call_command("migrate", interactive=False, verbosity=0)
with tempfile.TemporaryDirectory(prefix="pr424-bot-") as path:
    folder = Path(path)
    (folder / "bot.yaml").write_text("name: review_keyless\ntables: [tables.py]\n")
    (folder / "tables.py").write_text(
        "from django.db import models\nfrom django_ergo.bots import BotTable\nclass Proof(BotTable):\n    title = models.CharField(max_length=50)\n"
    )
    call_command("ergo_bot_makemigrations", str(folder), name="proof", verbosity=0)
    assert list((folder / "migrations").glob("0*.py"))
    call_command("ergo_bot_migrate", str(folder), verbosity=0)
    assert "ergo_bot_review_keyless_proof" in connection.introspection.table_names()
from celery.beat import Scheduler

from ergonaut.celery import app

scheduler = Scheduler(app, lazy=True)
scheduler.setup_schedule()
assert "reconcile-runpod" in scheduler.schedule
from ergonaut.apps.bots.tasks import reconcile_runpod

assert reconcile_runpod.run() == {}
print(
    "PASS: setup/check/actual migrate/actual synthetic bot migrations/beat schedule/empty maintenance; SDK never constructed"
)
