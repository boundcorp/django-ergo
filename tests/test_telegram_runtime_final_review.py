"""Closure tests for the PR #453 runtime review of 7c86f10 (three P1s).

Each test is a held-out repro from that review, turned around: it fails if
its fix is reverted.

1. Upload operations live in durable ``TelegramMediaDelivery`` rows that are
   never evicted, so an uncertain, in-flight or confirmed upload can never be
   claimed (and uploaded) again, however many other uploads follow.
2. A delegated ``ThreadMessage`` or a paused turn whose Telegram actor no
   longer verifies never starts a turn: no model work, a durable failure, and
   one deterministic refusal notice in its origin room/topic.
3. The "may already be here" notice has its own durable state: a failed or
   never-attempted notice (a crash after recording the uncertainty) is posted
   later, at most once, and the file is never uploaded again.

Synthetic only: Telegram's API is faked, no network and no model calls.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.utils import timezone

from django_ergo.bots import messaging
from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
from django_ergo.bots.policy_review import STALE_ACTOR_REFUSAL
from django_ergo.bots.policy_review import envelope_refusal
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import TelegramMediaDelivery
from django_ergo.conversation.models import TelegramNotice
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import ThreadMessageStatus
from django_ergo.plugins.telegram import KEEP_MEDIA_RECORDS
from django_ergo.plugins.telegram import TelegramDeliveryUncertainError
from django_ergo.plugins.telegram import TelegramPlugin
from tests.test_telegram_policy_trust_boundary import GABE_ID
from tests.test_telegram_policy_trust_boundary import LEE_ID
from tests.test_telegram_policy_trust_boundary import QA_CHAT_ID
from tests.test_telegram_policy_trust_boundary import _bot
from tests.test_telegram_policy_trust_boundary import _env
from tests.test_telegram_revocation_and_upload_ledger import FakeTelegram

TARGET = {
    "chat_id": QA_CHAT_ID,
    "room_id": "qa",
    "message_thread_id": 44,
    "is_topic_message": True,
}


# Upload "may already be here" notices go to private chats only; a group room
# never gets one (``test_telegram_background_failures_internal``).
MEDIA_TARGET = {"chat_id": int(LEE_ID)}


def _session(name: str) -> ConversationSession:
    user = get_user_model().objects.create_user(username=name)
    return ConversationSession.objects.create(user=user, bot_name=name)


# -- P1-1: upload records are durable and never evicted ----------------------


@pytest.mark.django_db
@pytest.mark.parametrize("state", ["uncertain", "sending", "sent"])
def test_upload_claim_is_never_evicted_by_later_uploads(state):
    """Held-out repro: an uncertain claim followed by more distinct uploads
    than the old 200-entry ledger kept could be claimed (uploaded) again."""
    session = _session(f"eviction-{state}")
    plugin = TelegramPlugin(bot=None)
    original = "0" * 32
    assert plugin._claim_media(session, original, 1, "a.mp4")[0] == "claimed"
    if state != "sending":
        plugin._settle_media(session, original, {"state": state, "receipt": {}})
    for i in range(250):
        assert plugin._claim_media(session, f"{i + 1:032x}", 1, "b.mp4")[0] == (
            "claimed"
        )
    claim, entry = plugin._claim_media(session, original, 1, "a.mp4")
    assert claim == state
    assert entry["state"] == state
    assert TelegramMediaDelivery.objects.count() == 251


@pytest.mark.django_db
def test_upload_records_outlive_their_conversation():
    session = _session("deleted")
    plugin = TelegramPlugin(bot=None)
    plugin._claim_media(session, "1" * 32, 1, "a.mp4")
    plugin._settle_media(session, "1" * 32, {"state": "uncertain"})
    session.delete()
    assert plugin._claim_media(None, "1" * 32, 1, "a.mp4")[0] == "uncertain"


@pytest.mark.django_db
def test_media_sweep_forgets_only_old_confirmed_or_refused_records():
    plugin = TelegramPlugin(bot=SimpleNamespace(name="sweeper"))
    plugin._tell_media_uncertain = AsyncMock(return_value=True)
    long_ago = timezone.now() - KEEP_MEDIA_RECORDS - timedelta(days=1)
    for state in ("sent", "rejected", "uncertain", "sending"):
        TelegramMediaDelivery.objects.create(
            operation_key=f"old-{state}",
            bot_name="sweeper",
            chat_id=QA_CHAT_ID,
            state=state,
            claimed_at=long_ago,
            notice="sent" if state == "uncertain" else "",
        )
    TelegramMediaDelivery.objects.create(
        operation_key="recent-sent",
        bot_name="sweeper",
        chat_id=QA_CHAT_ID,
        state="sent",
        claimed_at=timezone.now(),
    )
    TelegramMediaDelivery.objects.update(updated_at=long_ago)
    TelegramMediaDelivery.objects.filter(operation_key="recent-sent").update(
        updated_at=timezone.now()
    )
    async_to_sync(plugin.sweep_media_deliveries)()
    kept = dict(TelegramMediaDelivery.objects.values_list("operation_key", "state"))
    # Uncertain and interrupted operations are never forgotten.
    assert kept == {
        "old-uncertain": "uncertain",
        "old-sending": "uncertain",  # interrupted, settled, never claimable
        "recent-sent": "sent",
    }


# -- P1-3: the uncertainty notice is durable, retried, and posted at most once --


def _notice_plugin(session, monkeypatch):
    plugin = TelegramPlugin(bot=None)
    plugin.api = SimpleNamespace(upload=AsyncMock(side_effect=TimeoutError("lost")))
    plugin._tell_media_uncertain = AsyncMock(return_value=False)
    monkeypatch.setattr(
        plugin,
        "_prepare_media",
        lambda **kw: (b"video", "x.mp4", "video/mp4", "hash", False),
    )
    return plugin


def _retry(plugin, session, tmp_path):
    with pytest.raises(TelegramDeliveryUncertainError) as exc:
        async_to_sync(plugin.deliver_media)(
            SimpleNamespace(session=session),
            file_path=tmp_path / "x.mp4",
            reply_target=MEDIA_TARGET,
        )
    return exc.value


@pytest.mark.django_db
def test_failed_uncertainty_notice_is_retried_until_posted_once(monkeypatch, tmp_path):
    """Held-out repro: a notice that failed after the upload timed out was
    never tried again, because the ledger already said ``uncertain``."""
    session = _session("notice")
    plugin = _notice_plugin(session, monkeypatch)
    first = _retry(plugin, session, tmp_path)
    assert (first.state, first.told) == ("uncertain", False)
    assert TelegramMediaDelivery.objects.get().notice == "due"

    # A notice that could not be posted waits out a bounded backoff
    # (notice_retry_at) before it is tried again; let it pass.
    held = _retry(plugin, session, tmp_path)
    assert held.told is False
    assert plugin._tell_media_uncertain.await_count == 1
    TelegramMediaDelivery.objects.update(notice_retry_at=None)

    second = _retry(plugin, session, tmp_path)  # still nowhere to post it
    assert second.told is False
    assert plugin._tell_media_uncertain.await_count == 2

    plugin._tell_media_uncertain.return_value = True
    TelegramMediaDelivery.objects.update(notice_retry_at=None)
    third = _retry(plugin, session, tmp_path)
    assert third.told is True
    assert TelegramMediaDelivery.objects.get().notice == "sent"

    fourth = _retry(plugin, session, tmp_path)
    assert fourth.told is False
    assert "already told" in str(fourth)
    assert plugin._tell_media_uncertain.await_count == 3  # delivered once
    assert plugin.api.upload.await_count == 1  # never uploaded again


@pytest.mark.django_db
def test_crash_after_recording_uncertainty_still_posts_notice_once(
    monkeypatch, tmp_path
):
    """The process dies after ``uncertain`` was recorded, before the notice:
    the periodic sweep (or a retry) posts it, once."""
    plugin = TelegramPlugin(bot=SimpleNamespace(name="crashy"))
    plugin._tell_media_uncertain = AsyncMock(return_value=True)
    plugin._claim_media(
        None, "2" * 32, MEDIA_TARGET["chat_id"], "x.mp4", target=MEDIA_TARGET
    )
    plugin._settle_media(None, "2" * 32, {"state": "uncertain", "reason": "lost"})
    # ... crash here: nothing was posted.
    assert TelegramMediaDelivery.objects.get().notice == "due"

    assert async_to_sync(plugin.sweep_media_deliveries)() == 1
    assert async_to_sync(plugin.sweep_media_deliveries)() == 0
    plugin._tell_media_uncertain.assert_awaited_once_with(MEDIA_TARGET, "x.mp4")
    assert TelegramMediaDelivery.objects.get().notice == "sent"


@pytest.mark.django_db
def test_notice_with_unknown_outcome_is_never_posted_again(monkeypatch, tmp_path):
    """A notice whose send timed out may have arrived: never posted again as
    is (only its one honest follow-up, after ``NOTICE_STALE``; see
    ``test_telegram_notice_recovery``)."""
    session = _session("notice-timeout")
    plugin = _notice_plugin(session, monkeypatch)
    plugin._tell_media_uncertain = AsyncMock(side_effect=TimeoutError("lost"))
    _retry(plugin, session, tmp_path)
    assert TelegramMediaDelivery.objects.get().notice == "unconfirmed"
    _retry(plugin, session, tmp_path)
    plugin.bot = SimpleNamespace(name=session.bot_name)
    async_to_sync(plugin.sweep_media_deliveries)()
    assert plugin._tell_media_uncertain.await_count == 1
    assert plugin.api.upload.await_count == 1


# -- P1-2: delegated turns and resumes revalidate the live actor -------------


def _delegated(bot, env, sender=None):
    recipient = ConversationSession.objects.create(
        user=get_user_model().objects.create_user(username="delegation"),
        bot_name=bot.name,
    )
    return ThreadMessage.objects.create(
        recipient_session=recipient,
        sender_session=sender,
        text="perform queued task",
        metadata=env,
        status=ThreadMessageStatus.DELIVERED,
    )


@pytest.mark.django_db
def test_revoked_delegated_message_never_enters_a_bot_turn(tmp_path):
    """Held-out repro: a delegated message queued for Gabe ran ``bot.ask``
    after his access changed (he was removed from the users)."""
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    sender = ConversationSession.objects.create(
        user=get_user_model().objects.create_user(username="sender"),
        bot_name=bot.name,
    )
    env = _env(bot, GABE_ID)
    message = _delegated(bot, env, sender=sender)
    del tg.user_entries[GABE_ID]  # a real revocation (a version bump alone is not one)
    assert envelope_refusal(env, bot)
    bot.ask = AsyncMock()

    messaging._run_turn(message, bot.registry)

    bot.ask.assert_not_awaited()  # no turn, no model work
    message.refresh_from_db()
    assert message.status == ThreadMessageStatus.FAILED
    assert message.error == STALE_ACTOR_REFUSAL
    # Kept out of the origin room (a background failure); no reply to the
    # sender (that would start the sender's own model turn).
    assert tg.api.messages == []
    (notice,) = TelegramNotice.objects.all()
    assert notice.notice == "suppressed" and STALE_ACTOR_REFUSAL in notice.text
    assert notice.notice_target["chat_id"] == QA_CHAT_ID
    assert not ThreadMessage.objects.filter(recipient_session=sender).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("who", ["gabe_live", "lee_live", "no_envelope"])
def test_live_or_unenveloped_delegated_message_still_runs(tmp_path, who):
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    env = {
        "gabe_live": lambda: _env(bot, GABE_ID),
        "lee_live": lambda: _env(bot, LEE_ID),
        "no_envelope": dict,
    }[who]()
    message = _delegated(bot, env)
    bot.ask = AsyncMock()
    messaging._run_turn(message, bot.registry)
    assert bot.ask.await_count == 1
    assert tg.api.messages == []


def _paused_call(bot, env):
    session = ConversationSession.objects.create(
        user=get_user_model().objects.create_user(username="paused"),
        bot_name=bot.name,
    )
    return StructuredCall.objects.create(
        session=session,
        user=session.user,
        kind="chat_reply",
        status=StructuredCallStatus.AWAITING_APPROVAL,
        request="do the sensitive thing",
        metadata={**env, "pending_approvals": [{"id": "t1"}]},
    )


@pytest.mark.django_db
def test_resume_refuses_a_revoked_actor_before_any_preparation(tmp_path):
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    call = _paused_call(bot, _env(bot, GABE_ID))
    sender = ConversationSession.objects.create(user=call.user, bot_name="otherbot")
    waiting = ThreadMessage.objects.create(
        recipient_session=call.session,
        sender_session=sender,
        text="delegated sensitive thing",
        metadata=_env(bot, GABE_ID),
        status=ThreadMessageStatus.WAITING,
    )
    StructuredCall.objects.filter(pk=call.pk).update(
        metadata={**call.metadata, "thread_message": str(waiting.id)}
    )
    del tg.user_entries[GABE_ID]  # a real revocation (a version bump alone is not one)
    bot._prepare = AsyncMock(side_effect=AssertionError("prepared a refused turn"))
    bot.make_engine = lambda *a, **k: pytest.fail("model engine for a refused turn")

    result = async_to_sync(bot.resume)(call.session, True, call_id=str(call.pk))

    call.refresh_from_db()
    assert call.status == StructuredCallStatus.FAILED
    assert call.error_category == POLICY_REFUSED_CATEGORY
    assert result.call.pk == call.pk
    assert tg.api.messages == []  # kept out of the room
    assert STALE_ACTOR_REFUSAL in TelegramNotice.objects.get().text
    waiting.refresh_from_db()
    assert waiting.status == ThreadMessageStatus.FAILED
    assert not ThreadMessage.objects.filter(recipient_session=sender).exists()
    # The callback path delivers the result: nothing more is posted.
    async_to_sync(tg.deliver)(QA_CHAT_ID, result, reply_target=TARGET)
    # A second approval click finds nothing to resume: no second notice.
    again = async_to_sync(bot.resume)(call.session, True, call_id=str(call.pk))
    assert again.call is None
    assert tg.api.messages == []
    assert TelegramNotice.objects.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("who", ["lee_live", "no_envelope"])
def test_resume_of_a_live_actor_proceeds(tmp_path, who):
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    env = _env(bot, LEE_ID) if who == "lee_live" else {}
    call = _paused_call(bot, env)
    bot._prepare = AsyncMock(side_effect=RuntimeError("reached preparation"))
    with pytest.raises(RuntimeError, match="reached preparation"):
        async_to_sync(bot.resume)(call.session, True, call_id=str(call.pk))
    call.refresh_from_db()
    assert call.status == StructuredCallStatus.AWAITING_APPROVAL
    assert tg.api.messages == []
