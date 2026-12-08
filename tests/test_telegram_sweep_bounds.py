"""Closure tests for the PR #453 runtime re-review of 835a6be (P1, P2).

Each test is a held-out repro from that review, turned around: it fails if
its fix is reverted.

1. P1: the retention sweep selects old terminal rows and then deletes them.
   A ``rejected`` upload reclaimed (now ``sending``) between those two
   statements must survive, so no second upload of the operation can start.
2. P2: notice recovery changes at most ``NOTICE_SWEEP_BATCH`` rows per call,
   oldest first, and keeps its state predicate on the update.

From the re-review of f1cd1d7 (P2): that batch is one fair selection across
first-phase and follow-up claims, stalest ``notice_at`` first, so a sustained
first-phase backlog cannot starve an older stale follow-up claim.

Synthetic only: no network, no Telegram, no model calls.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

# Production imports bots.tables, whose post_delete receiver (connected for
# every model) turns QuerySet.delete() into SELECT then DELETE by ID.
import django_ergo.bots.tables  # noqa: F401
from django_ergo.conversation.models import TelegramMediaDelivery
from django_ergo.conversation.models import TelegramNotice
from django_ergo.plugins.telegram import KEEP_MEDIA_RECORDS
from django_ergo.plugins.telegram import NOTICE_SWEEP_BATCH
from django_ergo.plugins.telegram import TelegramPlugin
from django_ergo.plugins.telegram import _delete_batch
from django_ergo.plugins.telegram import _recover_notices


def _old_terminal(name: str):
    return TelegramMediaDelivery.objects.filter(
        bot_name=name,
        state__in=["sent", "rejected"],
        updated_at__lt=timezone.now() - KEEP_MEDIA_RECORDS,
    )


def _old_rejected(plugin, key: str) -> None:
    plugin._claim_media(None, key, 123, "x", target={"chat_id": 123})
    plugin._settle_media(None, key, {"state": "rejected"})
    TelegramMediaDelivery.objects.filter(operation_key=key).update(
        updated_at=timezone.now() - KEEP_MEDIA_RECORDS - timedelta(days=1)
    )


@pytest.mark.django_db(transaction=True)
def test_retention_sweep_never_deletes_a_reclaimed_upload():
    plugin = TelegramPlugin(bot=SimpleNamespace(name="race"))
    key = "f" * 32
    _old_rejected(plugin, key)
    table = TelegramMediaDelivery._meta.db_table
    reclaimed = []

    def reclaim_before_delete(execute, sql, params, many, context):
        # The reviewer's interleaving, at the database: the row was selected
        # as an old rejected record, then reclaimed for a retry just before
        # the DELETE statement runs (whichever path Django takes to it).
        if sql.startswith("DELETE") and table in sql and not reclaimed:
            reclaimed.append(plugin._claim_media(None, key, 123, "x")[0])
        return execute(sql, params, many, context)

    with connection.execute_wrapper(reclaim_before_delete):
        assert _delete_batch(_old_terminal("race")) == 0
    assert reclaimed == ["claimed"]
    row = TelegramMediaDelivery.objects.get(operation_key=key)
    assert row.state == "sending"
    # The live claim still holds: no second upload may start.
    assert plugin._claim_media(None, key, 123, "x")[0] == "sending"


@pytest.mark.django_db(transaction=True)
def test_retention_delete_is_one_statement_carrying_the_predicate():
    plugin = TelegramPlugin(bot=SimpleNamespace(name="race-sql"))
    keep, drop = "1" * 32, "2" * 32
    _old_rejected(plugin, keep)
    _old_rejected(plugin, drop)
    with CaptureQueriesContext(connection) as ctx:
        assert _delete_batch(_old_terminal("race-sql")) == 2
    deletes = [q["sql"] for q in ctx.captured_queries if q["sql"].startswith("DELETE")]
    # A collector-style SELECT-then-DELETE-by-ID would reopen the race.
    assert len(deletes) == 1
    assert '"state"' in deletes[0] and '"updated_at"' in deletes[0]


@pytest.mark.django_db(transaction=True)
def test_retention_sweep_still_deletes_old_terminal_rows_in_bounded_batches():
    plugin = TelegramPlugin(bot=SimpleNamespace(name="prune"))
    for i in range(3):
        _old_rejected(plugin, f"{i}" * 32)
    plugin._claim_media(None, "9" * 32, 123, "x")  # live claim, never pruned
    assert _delete_batch(_old_terminal("prune"), limit=2) == 2
    assert _delete_batch(_old_terminal("prune"), limit=2) == 1
    assert list(
        TelegramMediaDelivery.objects.filter(bot_name="prune").values_list(
            "state", flat=True
        )
    ) == ["sending"]


def _stale_notices(name: str, notice: str, count: int) -> None:
    TelegramNotice.objects.bulk_create(
        TelegramNotice(
            notice_key=f"{name}-{notice}-{i}",
            bot_name=name,
            text="x",
            notice=notice,
            notice_at=timezone.now() - timedelta(days=1),
        )
        for i in range(count)
    )


@pytest.mark.django_db(transaction=True)
def test_notice_recovery_changes_at_most_one_batch_per_call():
    _stale_notices("batch", "sending", NOTICE_SWEEP_BATCH + 1)
    _stale_notices("batch", "followup_sending", 2)
    assert _recover_notices(TelegramNotice, "batch") == NOTICE_SWEEP_BATCH
    # Oldest first: the newest stale claim waits for the next sweep.
    rows = TelegramNotice.objects.filter(bot_name="batch").order_by("pk")
    states = list(rows.values_list("notice", flat=True))
    assert states.count("followup_due") == NOTICE_SWEEP_BATCH
    assert states[NOTICE_SWEEP_BATCH] == "sending"
    assert states.count("followup_sending") == 2
    # The backlog is worked off over later calls.
    assert _recover_notices(TelegramNotice, "batch") == 3
    assert _recover_notices(TelegramNotice, "batch") == 0
    assert set(rows.values_list("notice", flat=True)) == {
        "followup_due",
        "followup_unsure",
    }


@pytest.mark.django_db(transaction=True)
def test_media_notice_recovery_is_bounded_too():
    plugin = TelegramPlugin(bot=SimpleNamespace(name="media-batch"))
    for i in range(NOTICE_SWEEP_BATCH + 2):
        plugin._claim_media(None, f"{i:032d}", 123, "x", target={"chat_id": 123})
    TelegramMediaDelivery.objects.filter(bot_name="media-batch").update(
        state="uncertain",
        notice="unconfirmed",
        notice_at=timezone.now() - timedelta(days=1),
    )
    assert _recover_notices(TelegramMediaDelivery, "media-batch") == NOTICE_SWEEP_BATCH
    assert _recover_notices(TelegramMediaDelivery, "media-batch") == 2


@pytest.mark.django_db(transaction=True)
def test_followup_recovery_is_not_starved_by_a_first_phase_backlog():
    # Held-out repro from the f1cd1d7 re-review: an older stale follow-up
    # claim, then a full batch of newer stale first-phase claims before every
    # sweep. Recovery used to take the first phase's 50 rows first, so the
    # follow-up stayed ``followup_sending`` forever.
    old = timezone.now() - timedelta(days=2)
    stuck = TelegramNotice.objects.create(
        notice_key="stuck",
        bot_name="fairness",
        text="x",
        notice="followup_sending",
        notice_at=old,
    )
    for sweep in range(3):
        TelegramNotice.objects.bulk_create(
            TelegramNotice(
                notice_key=f"{sweep}-{i}",
                bot_name="fairness",
                text="x",
                notice="sending",
                notice_at=old + timedelta(days=1),
            )
            for i in range(NOTICE_SWEEP_BATCH)
        )
        assert _recover_notices(TelegramNotice, "fairness") == NOTICE_SWEEP_BATCH
        stuck.refresh_from_db()
        assert stuck.notice == "followup_unsure"


@pytest.mark.django_db(transaction=True)
def test_notice_recovery_takes_the_stalest_rows_first(monkeypatch):
    # Ordered by stale time across both kinds, not by primary key per kind.
    from django_ergo.plugins import telegram

    monkeypatch.setattr(telegram, "NOTICE_SWEEP_BATCH", 2)
    now = timezone.now()
    for key, notice, age in (
        ("newest", "sending", 1),
        ("middle", "unconfirmed", 2),
        ("oldest", "followup_sending", 3),
    ):
        TelegramNotice.objects.create(
            notice_key=key,
            bot_name="order",
            text="x",
            notice=notice,
            notice_at=now - timedelta(days=age),
        )
    assert _recover_notices(TelegramNotice, "order") == 2
    states = dict(
        TelegramNotice.objects.filter(bot_name="order").values_list(
            "notice_key", "notice"
        )
    )
    assert states == {
        "oldest": "followup_unsure",
        "middle": "followup_due",
        "newest": "sending",
    }
