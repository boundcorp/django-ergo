from types import SimpleNamespace

from django.conf import settings

from ergonaut.apps.bots import tasks


def test_telegram_notice_sweep_runs_on_beat():
    """Notice recovery doesn't wait for Telegram traffic (webhook mode)."""
    entry = settings.CELERY_BEAT_SCHEDULE["sweep-telegram-notices"]
    assert entry["task"] == tasks.sweep_telegram_notices.name
    assert entry["schedule"] <= 5 * 60


def test_sweep_task_sweeps_every_telegram_bot(monkeypatch):
    from django_ergo.bots import webhooks

    swept = []

    class Plugin:
        def __init__(self, name, fail=False):
            self.name, self.fail = name, fail

        async def sweep_notices(self):
            swept.append(self.name)
            if self.fail:
                raise RuntimeError("database away")
            return 2

    def bot(plugin):
        return SimpleNamespace(plugin=lambda name: plugin if name == "telegram" else None)

    registry = {
        "storytime": bot(Plugin("storytime")),
        "broken": bot(Plugin("broken", fail=True)),
        "web-only": bot(None),
        "other": bot(Plugin("other")),
    }
    monkeypatch.setattr(webhooks, "get_registry", lambda: registry)
    # One bot's failure never stops the others.
    assert tasks.sweep_telegram_notices() == 4
    assert swept == ["storytime", "broken", "other"]
    monkeypatch.setattr(webhooks, "get_registry", lambda: None)
    assert tasks.sweep_telegram_notices() == 0
