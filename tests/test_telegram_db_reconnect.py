"""Replay and escalation retry recover after the database drops the connection."""

from __future__ import annotations

import pytest
from asgiref.sync import async_to_sync
from django.db import DatabaseError
from django.db import connection
from django.db import connections

from django_ergo.conversation.models import BotJob
from django_ergo.plugins.telegram import JOB_TARGET
from tests.test_bot_plugins import telegram_bot
from tests.test_bot_plugins import update


def terminate_backend():
    """Kill this thread's server session from another one (AdminShutdown)."""
    connection.ensure_connection()
    pid = connection.connection.info.backend_pid
    other = connection.copy()
    try:
        with other.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s, 5000)", [pid])
    finally:
        other.close()


def refuse_connections(monkeypatch):
    def refused(*args, **kwargs):
        reason = "connection refused"
        raise connection.Database.OperationalError(reason)

    monkeypatch.setattr(type(connections["default"]), "get_new_connection", refused)


@pytest.fixture
def plugin(tmp_path):
    return telegram_bot(tmp_path)[2]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("work", ["replay", "retry_undelivered_escalations"])
def test_recovers_after_the_server_drops_the_connection(plugin, work):
    run = async_to_sync(getattr(plugin, work))
    run()
    terminate_backend()
    assert run() == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("work", ["replay", "retry_undelivered_escalations"])
def test_recovers_once_the_database_accepts_connections_again(
    plugin, monkeypatch, work
):
    run = async_to_sync(getattr(plugin, work))
    run()
    terminate_backend()
    with monkeypatch.context() as outage:
        refuse_connections(outage)
        for _ in range(2):
            with pytest.raises(DatabaseError):
                run()
    assert run() == 0


@pytest.mark.django_db(transaction=True)
def test_replay_still_queues_saved_updates_after_a_dropped_connection(
    plugin, monkeypatch
):
    queued = []
    monkeypatch.setattr(plugin, "_enqueue", lambda job: queued.append(job.name))
    BotJob.objects.create(
        bot_name=plugin.bot.name,
        name="telegram update 1",
        target=JOB_TARGET,
        args={"update": update(1, text="hi")},
    )
    terminate_backend()
    assert async_to_sync(plugin.replay)(startup=True) == 1
    assert queued == ["telegram update 1"]
