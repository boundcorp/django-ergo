from django.conf import settings

from ergonaut.apps.bots import tasks


def test_telegram_notice_sweep_runs_on_beat():
    """Notice recovery doesn't wait for Telegram traffic (webhook mode)."""
    entry = settings.CELERY_BEAT_SCHEDULE["sweep-telegram-notices"]
    assert entry["task"] == tasks.sweep_telegram_notices.name
    assert entry["schedule"] <= 5 * 60


def test_sweep_task_sweeps_every_telegram_bot(monkeypatch):
    """The sweep walks the registry the app really uses (a ReloadingRegistry
    over a BotRegistry), whose iteration yields Bot objects, not names."""
    from django_ergo.bots import webhooks
    from django_ergo.bots.registry import BotRegistry

    from ergonaut.apps.bots.reloading import ReloadingRegistry

    swept = []

    class Plugin:
        def __init__(self, name, fail=False):
            self.name, self.fail = name, fail

        async def sweep_notices(self):
            swept.append(self.name)
            if self.fail:
                raise RuntimeError("database away")
            return 2

    class StandInBot:
        # Hashable like a real Bot, so the old name lookup fails the way it did in
        # production (KeyError: No bot named <Bot object>).
        def __init__(self, name, plugin=None, plugin_error=None):
            self.name, self._plugin, self._error = name, plugin, plugin_error

        def plugin(self, wanted):
            if self._error:
                raise self._error
            return self._plugin if wanted == "telegram" else None

    loaded = BotRegistry()
    for each in (
        StandInBot("storytime", Plugin("storytime")),
        StandInBot("broken", Plugin("broken", fail=True)),
        StandInBot("web-only"),
        StandInBot("half-loaded", plugin_error=RuntimeError("plugin failed to load")),
        StandInBot("other", Plugin("other")),
    ):
        loaded.bots[each.name] = each
    registry = ReloadingRegistry(loader=lambda: loaded, paths=list)
    monkeypatch.setattr(webhooks, "get_registry", lambda: registry)
    # One bot's failure never stops the others; bots without Telegram are skipped.
    assert tasks.sweep_telegram_notices() == 4
    assert swept == ["storytime", "broken", "other"]
    monkeypatch.setattr(webhooks, "get_registry", lambda: None)
    assert tasks.sweep_telegram_notices() == 0
