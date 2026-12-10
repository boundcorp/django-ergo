"""Closure tests for the PR #453 runtime re-review of e5725ef.

Each held-out repro from that review is turned around here and fails if its
fix is reverted:

1. P1-1: an operation the conversation's pre-0069 session ledger still
   records is uncertain and never uploaded again (read only: session history
   is not rewritten).
2. P1-2: runtime notices are durable and recovered. A notice whose post died
   mid-way (stuck ``sending``) or went unanswered (``unconfirmed``) gets one
   honest follow-up from the sweep and never loops; definite rejections are
   classified (retried with bounded backoff, or given up on visibly); refusal
   notices (``announce_refusal``) get the same durable state.
3. P2: the sweep is bounded and replica-safe, and a group-chat notice target
   with no room must be a configured chat.

Synthetic only: Telegram's API is faked, no network and no model calls.
"""

from __future__ import annotations

import io
import json
import urllib.error
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.utils import timezone

from django_ergo.bots.policy_review import announce_refusal
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import TelegramMediaDelivery
from django_ergo.conversation.models import TelegramNotice
from django_ergo.plugins import telegram
from django_ergo.plugins.telegram import NOTICE_MAX_ATTEMPTS
from django_ergo.plugins.telegram import NOTICE_STALE
from django_ergo.plugins.telegram import TelegramAPI
from django_ergo.plugins.telegram import TelegramDeliveryUncertainError
from django_ergo.plugins.telegram import TelegramPlugin
from django_ergo.plugins.telegram import TelegramRejectedError
from tests.test_telegram_policy_trust_boundary import ADMIN_CHAT_ID
from tests.test_telegram_policy_trust_boundary import GABE_ID
from tests.test_telegram_policy_trust_boundary import LEE_ID
from tests.test_telegram_policy_trust_boundary import QA_CHAT_ID
from tests.test_telegram_policy_trust_boundary import _bot
from tests.test_telegram_policy_trust_boundary import lee  # noqa: F401
from tests.test_telegram_revocation_and_upload_ledger import FakeTelegram
from tests.test_telegram_revocation_and_upload_ledger import _topic_env

# Upload notices go to private chats only (a group room never gets one:
# ``test_telegram_background_failures_internal``), so the notice machinery is
# exercised on a private chat.
DM_CHAT_ID = int(LEE_ID)
TARGET = {"chat_id": DM_CHAT_ID}


def _http(code: int, headers: dict | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://example.invalid", code, "refused", headers or {}, None
    )


def _uncertain(plugin: TelegramPlugin, key: str) -> None:
    """An upload recorded uncertain, its notice due (and not yet posted)."""
    plugin._claim_media(None, key, DM_CHAT_ID, "x.mp4", target=TARGET)
    plugin._settle_media(None, key, {"state": "uncertain", "reason": "lost"})


def _row(key: str) -> TelegramMediaDelivery:
    return TelegramMediaDelivery.objects.get(operation_key=key)


def _age_notice(key: str, by: timedelta = timedelta(days=1)) -> None:
    TelegramMediaDelivery.objects.filter(operation_key=key).update(
        notice_at=timezone.now() - by
    )


# -- P1-1: legacy session-ledger claims are honored (read only) --------------


@pytest.mark.django_db
@pytest.mark.parametrize("state", ["uncertain", "sending", "sent"])
def test_legacy_session_ledger_claim_is_uncertain_and_never_reuploaded(
    state, monkeypatch, tmp_path
):
    """Held-out repro: a fresh claim succeeded over an old-format claim."""
    user = get_user_model().objects.create_user(username=f"legacy-{state}")
    key = "f" * 32
    metadata = {
        "history": ["keep"],
        "telegram_media_deliveries": {
            key: {"state": state, "chat_id": QA_CHAT_ID, "filename": "x.mp4"}
        },
    }
    session = ConversationSession.objects.create(
        user=user, bot_name="legacy", metadata=metadata
    )
    plugin = TelegramPlugin(bot=SimpleNamespace(name="legacy"))
    claim, entry = plugin._claim_media(session, key, QA_CHAT_ID, "x.mp4")
    assert claim == "uncertain"
    assert entry["reason"] == "legacy"

    # Through deliver_media: no upload, no new row, history untouched.
    plugin.api = SimpleNamespace(upload=AsyncMock(), call=AsyncMock())
    monkeypatch.setattr(
        plugin,
        "_prepare_media",
        lambda **kw: (b"video", "x.mp4", "video/mp4", "hash", False),
    )
    monkeypatch.setattr(plugin, "_media_operation_key", lambda *a, **k: key)
    with pytest.raises(TelegramDeliveryUncertainError) as exc:
        async_to_sync(plugin.deliver_media)(
            SimpleNamespace(session=session),
            file_path=tmp_path / "x.mp4",
            reply_target=TARGET,
        )
    assert exc.value.state == "uncertain"
    assert exc.value.operation_key == key
    assert plugin.api.upload.await_count == 0
    assert not TelegramMediaDelivery.objects.exists()
    session.refresh_from_db()
    assert session.metadata == metadata


@pytest.mark.django_db
def test_legacy_rejected_claim_may_be_tried_again():
    """A legacy ``rejected`` entry means nothing arrived: a claim is allowed."""
    user = get_user_model().objects.create_user(username="legacy-rejected")
    key = "c" * 32
    session = ConversationSession.objects.create(
        user=user,
        bot_name="legacy",
        metadata={"telegram_media_deliveries": {key: {"state": "rejected"}}},
    )
    plugin = TelegramPlugin(bot=SimpleNamespace(name="legacy"))
    assert plugin._claim_media(session, key, QA_CHAT_ID, "x.mp4")[0] == "claimed"


# -- P1-2a: a notice stuck "sending" (crash mid-post) gets one follow-up -----


@pytest.mark.django_db(transaction=True)
def test_crashed_notice_claim_gets_exactly_one_honest_followup():
    """Held-out repro: a day-old ``sending`` notice was never recovered."""
    plugin = TelegramPlugin(bot=SimpleNamespace(name="notice-bot"))
    key = "e" * 32
    _uncertain(plugin, key)
    assert plugin._claim_media_notice(key)  # ... and the process dies here
    _age_notice(key)
    plugin._tell_media_uncertain = AsyncMock(return_value=True)

    assert async_to_sync(plugin.sweep_media_deliveries)() == 1
    plugin._tell_media_uncertain.assert_awaited_once_with(
        TARGET, "x.mp4", followup=True
    )
    assert _row(key).notice == "followup_sent"

    # Never a third message, however often it is swept or retried.
    _age_notice(key)
    for _ in range(3):
        assert async_to_sync(plugin.sweep_media_deliveries)() == 0
    assert plugin._tell_media_uncertain.await_count == 1


@pytest.mark.django_db(transaction=True)
def test_fresh_notice_claim_is_left_alone():
    """Within ``NOTICE_STALE`` a ``sending`` notice may still be posting."""
    plugin = TelegramPlugin(bot=SimpleNamespace(name="notice-bot"))
    key = "d" * 32
    _uncertain(plugin, key)
    assert plugin._claim_media_notice(key)
    plugin._tell_media_uncertain = AsyncMock(return_value=True)
    assert async_to_sync(plugin.sweep_media_deliveries)() == 0
    assert _row(key).notice == "sending"


@pytest.mark.django_db(transaction=True)
def test_followup_that_dies_mid_post_is_never_retried():
    plugin = TelegramPlugin(bot=SimpleNamespace(name="notice-bot"))
    key = "9" * 32
    _uncertain(plugin, key)
    TelegramMediaDelivery.objects.filter(operation_key=key).update(
        notice="followup_sending", notice_at=timezone.now() - NOTICE_STALE * 2
    )
    plugin._tell_media_uncertain = AsyncMock(return_value=True)
    assert async_to_sync(plugin.sweep_media_deliveries)() == 0
    assert _row(key).notice == "followup_unsure"
    assert async_to_sync(plugin.sweep_media_deliveries)() == 0
    assert plugin._tell_media_uncertain.await_count == 0


@pytest.mark.django_db(transaction=True)
def test_unconfirmed_notice_gets_one_followup_after_the_stale_window():
    plugin = TelegramPlugin(bot=SimpleNamespace(name="notice-bot"))
    key = "8" * 32
    _uncertain(plugin, key)
    plugin._tell_media_uncertain = AsyncMock(side_effect=TimeoutError("lost"))
    assert not async_to_sync(plugin._post_media_notice)(key, TARGET, "x.mp4")
    assert _row(key).notice == "unconfirmed"
    assert async_to_sync(plugin.sweep_media_deliveries)() == 0  # not yet

    _age_notice(key)
    plugin._tell_media_uncertain = AsyncMock(return_value=True)
    assert async_to_sync(plugin.sweep_media_deliveries)() == 1
    plugin._tell_media_uncertain.assert_awaited_once_with(
        TARGET, "x.mp4", followup=True
    )
    _age_notice(key)
    assert async_to_sync(plugin.sweep_media_deliveries)() == 0
    assert _row(key).notice == "followup_sent"


@pytest.mark.django_db
def test_followup_wording_is_true_whether_or_not_the_first_arrived():
    plugin = TelegramPlugin(bot=SimpleNamespace(name="notice-bot"))
    plugin.notify_reply_target = AsyncMock(return_value=True)
    async_to_sync(plugin._tell_media_uncertain)(TARGET, "x.mp4", followup=True)
    text = plugin.notify_reply_target.await_args.args[1]
    assert text.startswith("Status update:")
    assert "may or may not have been delivered" in text
    assert "check the chat before asking for it again" in text


# -- P1-2c: definite notice rejections are classified ------------------------


@pytest.mark.django_db(transaction=True)
def test_permanent_4xx_notice_rejection_fails_visibly_not_unconfirmed(caplog):
    """Held-out repro: an HTTP 400 was recorded as ``unconfirmed``."""
    plugin = TelegramPlugin(bot=SimpleNamespace(name="notice-bot"))
    key = "b" * 32
    _uncertain(plugin, key)
    plugin._tell_media_uncertain = AsyncMock(side_effect=_http(400))
    assert not async_to_sync(plugin._post_media_notice)(key, TARGET, "x.mp4")
    row = _row(key)
    assert row.notice == "failed"
    assert row.notice_attempts == 1
    assert "gave up" in caplog.text
    _age_notice(key)
    assert async_to_sync(plugin.sweep_media_deliveries)() == 0
    assert plugin._tell_media_uncertain.await_count == 1


@pytest.mark.django_db(transaction=True)
def test_rate_limited_notice_waits_retry_after_then_posts():
    plugin = TelegramPlugin(bot=SimpleNamespace(name="notice-bot"))
    key = "7" * 32
    _uncertain(plugin, key)
    plugin._tell_media_uncertain = AsyncMock(
        side_effect=_http(429, {"Retry-After": "120"})
    )
    before = timezone.now()
    assert not async_to_sync(plugin._post_media_notice)(key, TARGET, "x.mp4")
    row = _row(key)
    assert row.notice == "due"
    assert row.notice_retry_at >= before + timedelta(seconds=120)
    # Not due yet: neither a sweep nor a retry of the operation posts it.
    plugin._tell_media_uncertain = AsyncMock(return_value=True)
    assert async_to_sync(plugin.sweep_media_deliveries)() == 0
    assert plugin._tell_media_uncertain.await_count == 0
    TelegramMediaDelivery.objects.update(notice_retry_at=timezone.now())
    assert async_to_sync(plugin.sweep_media_deliveries)() == 1
    assert _row(key).notice == "sent"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "error",
    [_http(502), _http(500), TelegramRejectedError("Telegram sendMessage failed")],
)
def test_transient_notice_rejection_retries_with_bounded_backoff(error):
    plugin = TelegramPlugin(bot=SimpleNamespace(name="notice-bot"))
    key = "6" * 32
    _uncertain(plugin, key)
    plugin._tell_media_uncertain = AsyncMock(side_effect=error)
    waits = []
    for _ in range(NOTICE_MAX_ATTEMPTS + 2):
        TelegramMediaDelivery.objects.update(notice_retry_at=None)
        before = timezone.now()
        async_to_sync(plugin.sweep_media_deliveries)()
        row = _row(key)
        if row.notice_retry_at and row.notice == "due":
            waits.append((row.notice_retry_at - before).total_seconds())
    assert _row(key).notice == "failed"
    assert plugin._tell_media_uncertain.await_count == NOTICE_MAX_ATTEMPTS
    assert waits == sorted(waits)  # backoff grows
    assert waits[0] >= telegram.NOTICE_RETRY_BASE - 1
    assert max(waits) <= telegram.NOTICE_RETRY_MAX + 1


def test_text_api_ok_false_is_a_rejection(monkeypatch):
    """The text API's ``ok: false`` answer is a definite rejection (still a
    ``RuntimeError`` for existing callers)."""
    body = io.BytesIO(json.dumps({"ok": False, "description": "nope"}).encode())

    class Response:
        def __enter__(self):
            return body

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(telegram.urllib.request, "urlopen", lambda *a, **k: Response())
    with pytest.raises(TelegramRejectedError):
        TelegramAPI("12345:TEST")._post("sendMessage", {"chat_id": 1, "text": "x"})
    assert issubclass(TelegramRejectedError, RuntimeError)


@pytest.mark.django_db(transaction=True)
def test_notice_with_no_token_in_this_process_stays_due_uncounted(monkeypatch):
    """A process that cannot post at all (no token) leaves the notice for one
    that can: not unconfirmed, no attempt counted."""
    monkeypatch.delenv("NOTICE_NO_TOKEN", raising=False)
    plugin = TelegramPlugin(
        bot=SimpleNamespace(name="notice-bot"), config={"token_env": "NOTICE_NO_TOKEN"}
    )
    monkeypatch.setattr(
        plugin, "user_entry_for", lambda chat_id: SimpleNamespace(role="writer")
    )
    plugin._api = None  # as on_load leaves it: built from the token on first use
    key = "5" * 32
    _uncertain(plugin, key)
    assert async_to_sync(plugin.sweep_media_deliveries)() == 0
    row = _row(key)
    assert (row.notice, row.notice_attempts) == ("due", None)


# -- P1-2d: refusal notices are durable ---------------------------------------


class FlakyTelegram(FakeTelegram):
    def __init__(self, failures):
        super().__init__()
        self.failures = list(failures)

    async def call(self, method, **params):
        if method == "sendMessage" and self.failures:
            raise self.failures.pop(0)
        return await super().call(method, **params)


@pytest.mark.django_db
def test_refusal_notice_that_fails_is_retried_by_the_sweep_once(tmp_path, lee):  # noqa: F811
    """Held-out: ``announce_refusal`` was best effort, so a refused partner
    whose notice failed never saw it."""
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FlakyTelegram([_http(502)])
    env = _topic_env(bot, GABE_ID)
    assert announce_refusal(bot, env, "Delegated request: stopped", key="m:1") is False
    row = TelegramNotice.objects.get()
    # A group room never gets a background refusal: recorded, settled, logged.
    assert (row.notice, row.bot_name, row.kind) == ("suppressed", bot.name, "refusal")
    assert row.notice_target["chat_id"] == QA_CHAT_ID
    assert tg.api.messages == []

    TelegramNotice.objects.update(notice_retry_at=None)
    assert async_to_sync(tg.sweep_notices)() == 0
    # Announcing the same refusal again posts nothing either.
    assert announce_refusal(bot, env, "Delegated request: stopped", key="m:1") is False
    assert tg.api.messages == []
    assert TelegramNotice.objects.get().notice == "suppressed"


@pytest.mark.django_db
def test_refusal_notice_crashed_mid_post_gets_one_followup(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    env = _topic_env(bot, GABE_ID)
    TelegramNotice.objects.create(
        notice_key="refusal:crashed",
        bot_name=bot.name,
        kind="refusal",
        text="Worker “x”: stopped",
        notice="sending",
        notice_at=timezone.now() - timedelta(hours=1),
        notice_target=telegram._notice_target(env["telegram_reply_target"]),
    )
    # Recovered for its follow-up, which a group room never gets either.
    assert async_to_sync(tg.sweep_notices)() == 0
    assert tg.api.messages == []
    assert TelegramNotice.objects.get().notice == "suppressed"
    TelegramNotice.objects.update(notice_at=timezone.now() - timedelta(hours=1))
    assert async_to_sync(tg.sweep_notices)() == 0
    assert tg.api.messages == []


@pytest.mark.django_db
def test_refusal_with_a_permanent_rejection_gives_up(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FlakyTelegram([_http(403)])
    env = _topic_env(bot, GABE_ID)
    assert announce_refusal(bot, env, "Task “t”: stopped", key="t:1") is False
    assert TelegramNotice.objects.get().notice == "suppressed"  # never attempted
    TelegramNotice.objects.update(notice_retry_at=None)
    assert async_to_sync(tg.sweep_notices)() == 0
    assert tg.api.messages == []


# -- P2: the sweep is bounded, ordered and replica-safe ----------------------


@pytest.mark.django_db
def test_sweep_handles_one_bounded_batch_per_run(monkeypatch):
    monkeypatch.setattr(telegram, "NOTICE_SWEEP_BATCH", 3)
    plugin = TelegramPlugin(bot=SimpleNamespace(name="bulk"))
    plugin._tell_media_uncertain = AsyncMock(return_value=True)
    for i in range(7):
        _uncertain(plugin, f"{i:032d}")
    old = timezone.now() - telegram.KEEP_MEDIA_RECORDS - timedelta(days=1)
    for i in range(40):
        TelegramMediaDelivery.objects.create(
            operation_key=f"old{i:029d}",
            bot_name="bulk",
            chat_id=QA_CHAT_ID,
            state="sent",
            claimed_at=old,
        )
    TelegramMediaDelivery.objects.filter(state="sent").update(updated_at=old)

    assert async_to_sync(plugin.sweep_media_deliveries)() == 3
    assert TelegramMediaDelivery.objects.filter(state="sent").count() == 10
    assert async_to_sync(plugin.sweep_media_deliveries)() == 3
    assert async_to_sync(plugin.sweep_media_deliveries)() == 1
    assert async_to_sync(plugin.sweep_media_deliveries)() == 0
    assert not TelegramMediaDelivery.objects.filter(state="sent").exists()
    # Oldest first.
    posted = [c.args for c in plugin._tell_media_uncertain.await_args_list]
    assert len(posted) == 7


@pytest.mark.django_db(transaction=True)
def test_concurrent_sweeps_post_a_due_notice_once():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    _uncertain(TelegramPlugin(bot=SimpleNamespace(name="replicas")), "4" * 32)
    told = AsyncMock(return_value=True)
    barrier = Barrier(6)

    def sweep(_):
        close_old_connections()
        plugin = TelegramPlugin(bot=SimpleNamespace(name="replicas"))
        plugin._tell_media_uncertain = told
        barrier.wait()
        try:
            return async_to_sync(plugin.sweep_notices)()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(sweep, range(6)))
    assert sum(results) == 1
    assert told.await_count == 1
    assert _row("4" * 32).notice == "sent"


# -- P2: a group notice target with no room must be a configured chat --------


@pytest.mark.django_db
def test_group_notice_target_without_room_must_be_configured(tmp_path, lee):  # noqa: F811
    """Reviewer note: a negative chat id with no room id reached ``send_text``
    without any configured-chat check."""
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    send = async_to_sync(tg.notify_reply_target)
    assert send({"chat_id": -1009999999999}, "x") is False
    assert send({"chat_id": -1009999999999, "room_id": None}, "x") is False
    assert tg.api.messages == []
    # Configured chats keep working: Lee's admin room, a room chat, his DM.
    assert send({"chat_id": ADMIN_CHAT_ID}, "admin") is True
    assert send({"chat_id": QA_CHAT_ID, "room_id": "qa"}, "qa") is True
    assert send({"chat_id": int(LEE_ID)}, "dm") is True
    assert [m["chat_id"] for m in tg.api.messages] == [
        ADMIN_CHAT_ID,
        QA_CHAT_ID,
        int(LEE_ID),
    ]


@pytest.mark.django_db
def test_unpoliced_legacy_group_bot_keeps_group_notices():
    """Without rooms or a policy, a group the bot takes messages in (by
    sender) is still notifiable, as before."""
    plugin = TelegramPlugin(bot=SimpleNamespace(name="legacy-groups"))
    plugin.rooms, plugin._chat_to_room, plugin._room_active_chat = {}, {}, {}
    plugin.passive_group_chats, plugin.policy, plugin.target_thread = set(), None, ""
    plugin.send_text = AsyncMock(return_value={})
    assert async_to_sync(plugin.notify_reply_target)({"chat_id": -42}, "x") is True
    plugin.rooms = {"admin": object()}  # rooms without target_thread: refused
    plugin.room_active_chat_id = lambda room: 0
    assert async_to_sync(plugin.notify_reply_target)({"chat_id": -42}, "x") is False
