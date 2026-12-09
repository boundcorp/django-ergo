"""Cross-bot Telegram delegation keeps its provenance across a policy rollover.

Incident 2026-12-09 18:36Z (ThreadMessage 5d3874fe): Lee (super_admin) asked
Storytime in its admin room to have Ads check coin-pack purchases. Storytime's
``ergo_thread_send`` to Ads stamped the actor with policy 2026-12-09.1, the
policy the Ergonaut ``bots`` process loaded at 18:23. At 18:33 the ergo-bots
checkout fast-forwarded to 2026-12-09.3 and Celery, which delivers thread
messages from a reloading registry, compared the stamp with the new policy
and refused ("Telegram access ... changed") before Ads ran. Nothing about Lee
had changed.

A cross-bot delegation is now re-validated against the issuer's CURRENT
users, roles, rooms and ``call_bots`` instead of the policy pin, and the
recipient's final answer to a one-way forward goes back once to the original
Telegram room. Everything else about the recipient is unchanged. Synthetic
only: Telegram's API is faked, no network and no model calls.
"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from django.contrib.auth import get_user_model

from django_ergo.bots import messaging
from django_ergo.bots.policy_review import STALE_ACTOR_REFUSAL
from django_ergo.bots.policy_review import allowed_call_bots_for_actor
from django_ergo.bots.policy_review import allowed_skills_for_actor
from django_ergo.bots.policy_review import envelope_refusal
from django_ergo.bots.policy_review import is_restricted_actor
from django_ergo.bots.policy_review import record_notice_receipt
from django_ergo.bots.policy_review import telegram_actor_check
from django_ergo.bots.policy_review import verified_actor
from django_ergo.bots.registry import BotRegistry
from django_ergo.bots.runtime import Bot
from django_ergo.bots.runtime import TurnResult
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.chat_reply import ChatReply
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import TelegramNotice
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import ThreadMessageStatus
from tests.test_telegram_policy_trust_boundary import ADMIN_CHAT_ID
from tests.test_telegram_policy_trust_boundary import GABE_ID
from tests.test_telegram_policy_trust_boundary import LEE_ID
from tests.test_telegram_policy_trust_boundary import RYAN_ID
from tests.test_telegram_policy_trust_boundary import _bot
from tests.test_telegram_policy_trust_boundary import _env
from tests.test_telegram_revocation_and_upload_ledger import FakeTelegram

SENT_POLICY = "2026-12-09.1"
CURRENT_POLICY = "2026-12-09.3"

RECIPIENT_TOOLS = '''
from django_ergo.bots.tools import bot_tool

@bot_tool
def sync_status() -> str:
    """Read-only source freshness."""
    return "fresh"

@bot_tool(requires_approval=True)
def record_media_spend(job: str) -> str:
    """Record a generation job's spend."""
    return job
'''


def _recipient(tmp_path, registry, name: str) -> Bot:
    """A recipient with no Telegram plugin (as ads and devbox are)."""
    folder = tmp_path / name
    (folder / "tools").mkdir(parents=True)
    (folder / "tools" / "ops.py").write_text(RECIPIENT_TOOLS, encoding="utf-8")
    (folder / "bot.yaml").write_text(
        f"name: {name}\ndescription: {name} test bot\ntools: [tools/ops.py]\n",
        encoding="utf-8",
    )
    (folder / "agents.md").write_text(f"{name}.\n", encoding="utf-8")
    return registry.add(Bot.load(folder))


@pytest.fixture
def world(tmp_path):
    """Storytime (call_bots: devbox, ads, as in ergo-bots) and its two recipients,
    in one registry as Celery's reloading registry holds them."""
    registry = BotRegistry()
    storytime = _bot(
        tmp_path,
        registry=registry,
        policy_version=SENT_POLICY,
        call_bots=("devbox", "ads"),
    )
    ads = _recipient(tmp_path, registry, "ads")
    devbox = _recipient(tmp_path, registry, "devbox")
    tg = storytime.plugin("telegram")
    tg.api = FakeTelegram()
    return registry, storytime, ads, devbox, tg


def _send(storytime, recipient, who=LEE_ID, *, report=True):
    """Storytime's ergo_thread_send forward, stored as 5d3874fe was."""
    user = get_user_model().objects.create_user(username=f"u-{who}-{recipient.name}")
    room = ConversationSession.objects.create(
        user=user, bot_name=storytime.name, metadata={"telegram_room": "admin"}
    )
    main = ConversationSession.objects.create(user=user, bot_name=recipient.name)
    env = _env(storytime, who, room="admin", chat_id=ADMIN_CHAT_ID)
    message = ThreadMessage.objects.create(
        sender_session=room,
        recipient_session=main,
        text="Read-only: verify coin-pack purchases in Play and Firebase.",
        metadata={
            **env,
            "report": report,
            "forwarded": True,
            "note": "Read-only purchase verification request.",
            "message_author": {
                "ref": who,
                "kind": "telegram_user",
                "display_name": "Leeward Bound",
            },
            "message_provenance": {"kind": "forwarded", "note": "Read-only."},
        },
        status=ThreadMessageStatus.DELIVERED,
    )
    return message, env, room


def _rollover(tg):
    """The checkout moved on: the issuer's policy text changed, Lee did not."""
    tg.policy = replace(
        tg.policy,
        version=CURRENT_POLICY,
        roles={**tg.policy.roles, "writer": "Reviewed QA writes."},
        sha256="",
    )


def _run(message, registry, recipient):
    recipient.ask = AsyncMock()
    messaging._run_turn(message, registry)
    message.refresh_from_db()
    return recipient.ask


def _ctx(bot, session, env):
    return ToolContext(bot=bot, session=session, user=session.user, turn=dict(env))


# -- a policy rollover between stamp and delivery is accepted ----------------


@pytest.mark.django_db
def test_policy_rollover_between_send_and_run_is_accepted(world):
    registry, storytime, ads, _devbox, tg = world
    message, env, _room = _send(storytime, ads)
    assert env["telegram_actor"]["policy_version"] == SENT_POLICY
    _rollover(tg)

    ask = _run(message, registry, ads)

    assert ask.await_count == 1  # Ads ran the turn
    assert message.status == ThreadMessageStatus.DELIVERED
    assert tg.api.messages == []  # no refusal notice
    actor = verified_actor(_ctx(ads, message.recipient_session, env))
    assert actor.delegated is True and actor.is_super_admin is True
    assert actor.policy_version == CURRENT_POLICY  # evaluated under current policy
    # Provenance is kept as stamped, never rewritten.
    stored = ThreadMessage.objects.get(pk=message.pk).metadata["telegram_actor"]
    assert stored["policy_version"] == SENT_POLICY
    assert stored["bot_name"] == "storytime" and stored["room_id"] == "admin"


@pytest.mark.django_db
def test_same_bot_work_still_requires_the_current_policy(world):
    """Only the cross-bot check changed: Storytime's own stale work refuses."""
    _registry, storytime, _ads, _devbox, tg = world
    env = _env(storytime, LEE_ID, room="admin", chat_id=ADMIN_CHAT_ID)
    _rollover(tg)
    assert envelope_refusal(env, storytime) == STALE_ACTOR_REFUSAL
    assert "policy changed" in telegram_actor_check(env["telegram_actor"], storytime)[1]


# -- each real revocation still refuses, with its reason ---------------------


def _demote(tg):
    tg.user_entries[LEE_ID] = replace(tg.user_entries[LEE_ID], role="owner")


def _role_dropped(tg):
    tg.policy = replace(
        tg.policy,
        roles={k: v for k, v in tg.policy.roles.items() if k != "super_admin"},
        sha256="",
    )


def _room_removed(tg):
    tg.rooms = {k: v for k, v in tg.rooms.items() if k != "admin"}


def _chat_moved(tg):
    tg.rooms = {**tg.rooms, "admin": replace(tg.rooms["admin"], chat_id=-1009)}
    tg._room_active_chat.pop("admin", None)  # the old chat is gone


def _call_bots_removed(storytime):
    storytime.definition.call_bots = ["devbox"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("removed", "user no longer configured"),
        ("demoted", "role changed (super_admin -> owner)"),
        ("role_dropped", "role 'super_admin' is not in the current policy"),
        ("call_bots", "storytime may no longer message ads"),
        ("room", "room 'admin' is no longer configured"),
        ("chat", "chat is no longer authorized for room 'admin'"),
    ],
)
def test_a_revocation_refuses_even_with_a_rollover(world, change, reason, caplog):
    registry, storytime, ads, _devbox, tg = world
    message, _env_, room = _send(storytime, ads)
    _rollover(tg)
    {
        "removed": lambda: tg.user_entries.pop(LEE_ID),
        "demoted": lambda: _demote(tg),
        "role_dropped": lambda: _role_dropped(tg),
        "call_bots": lambda: _call_bots_removed(storytime),
        "room": lambda: _room_removed(tg),
        "chat": lambda: _chat_moved(tg),
    }[change]()

    ask = _run(message, registry, ads)

    ask.assert_not_awaited()
    assert message.status == ThreadMessageStatus.FAILED
    assert message.error == STALE_ACTOR_REFUSAL
    assert reason in caplog.text  # the precise reason is logged
    if change in ("room", "chat"):
        assert tg.api.messages == []  # a de-authorized room is never posted to
    else:
        [notice] = tg.api.messages
        assert notice["chat_id"] == ADMIN_CHAT_ID
        assert STALE_ACTOR_REFUSAL in notice["text"]
    # The sender gets #463's honest note, never a reply turn.
    note = room.messages.filter(role="user").last()
    assert note is not None
    assert "did not run" in note.content_blocks.first().text
    assert not ThreadMessage.objects.filter(recipient_session=room).exists()


@pytest.mark.django_db
def test_an_unknown_telegram_sender_is_refused(world):
    registry, storytime, ads, _devbox, tg = world
    message, env, _room = _send(storytime, ads)
    forged = dict(env["telegram_actor"], telegram_user_id="555000111")
    message.metadata = {**message.metadata, "telegram_actor": forged}
    message.save(update_fields=["metadata"])
    _rollover(tg)

    ask = _run(message, registry, ads)

    ask.assert_not_awaited()
    assert message.status == ThreadMessageStatus.FAILED
    assert message.error == STALE_ACTOR_REFUSAL
    assert telegram_actor_check(forged, ads) == (None, "user no longer configured")


# -- the final reply goes back once to the origin room -----------------------


def _answer(recipient, message, text="Play shows 3 coin-pack orders."):
    """The recipient's turn for the delivered message, through finish_turn."""
    session = message.recipient_session
    call = StructuredCall.objects.create(
        session=session,
        user=session.user,
        kind="chat_reply",
        status=StructuredCallStatus.COMPLETED,
        request=message.text,
        metadata={
            "thread_message": str(message.pk),
            "telegram_actor": message.metadata["telegram_actor"],
            "telegram_reply_target": message.metadata["telegram_reply_target"],
        },
    )
    result = TurnResult(session=session, call=call, reply=ChatReply(text=text))
    messaging.finish_turn(recipient, session, result)
    return result


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["ads", "devbox"])
def test_accepted_handoff_posts_one_final_reply_to_the_origin_room(world, name):
    registry, storytime, ads, devbox, tg = world
    recipient = {"ads": ads, "devbox": devbox}[name]
    message, _env_, room = _send(storytime, recipient)
    _rollover(tg)
    assert _run(message, registry, recipient).await_count == 1
    room_messages = room.messages.count()

    result = _answer(recipient, message)

    message.refresh_from_db()
    assert message.status == ThreadMessageStatus.ANSWERED
    [posted] = tg.api.messages
    assert posted["chat_id"] == ADMIN_CHAT_ID  # the original room
    assert posted["text"].startswith(f"{name} (asked via @storytime)")
    assert "Play shows 3 coin-pack orders." in posted["text"]
    # Exactly one: a retry (or a second finish) never double-posts.
    assert messaging.route_delegated_reply(recipient, result) is False
    messaging.finish_turn(recipient, message.recipient_session, result)
    assert len(tg.api.messages) == 1
    assert TelegramNotice.objects.filter(kind="delegated_reply").count() == 1
    # Still one after the sweep prunes the settled outbox row (it keeps a
    # durable receipt first).
    notice = TelegramNotice.objects.get(kind="delegated_reply")
    assert notice.bot_name == "storytime" and notice.notice == "sent"
    assert record_notice_receipt(
        bot_name="storytime",
        kind="delegated_reply",
        notice_key=notice.notice_key,
        event_key="",
        call_id="",
        service_request_id="",
    )
    notice.delete()
    assert messaging.route_delegated_reply(recipient, result) is False
    assert len(tg.api.messages) == 1
    # Only the final reply: nothing merged into Storytime's transcript and no
    # reply thread message (the forward was one-way).
    assert room.messages.count() == room_messages
    assert not ThreadMessage.objects.filter(recipient_session=room).exists()


@pytest.mark.django_db
def test_a_turn_without_a_reply_tells_the_room_honestly(world):
    registry, storytime, ads, _devbox, tg = world
    message, _env_, _room = _send(storytime, ads)
    assert _run(message, registry, ads).await_count == 1
    session = message.recipient_session
    call = StructuredCall.objects.create(
        session=session,
        user=session.user,
        kind="chat_reply",
        status=StructuredCallStatus.FAILED,
        error="the model timed out",
        request=message.text,
        metadata={"thread_message": str(message.pk), **_env_},
    )
    messaging.finish_turn(ads, session, TurnResult(session=session, call=call))
    [posted] = tg.api.messages
    assert posted["chat_id"] == ADMIN_CHAT_ID
    assert "(no reply: the model timed out)" in posted["text"]


@pytest.mark.django_db
def test_reply_is_not_routed_when_the_actor_lost_access_meanwhile(world):
    registry, storytime, ads, _devbox, tg = world
    message, _env_, _room = _send(storytime, ads)
    assert _run(message, registry, ads).await_count == 1
    _demote(tg)
    _answer(ads, message)
    assert tg.api.messages == []


@pytest.mark.django_db
def test_two_way_requests_keep_their_reply_to_the_sender(world):
    registry, storytime, ads, _devbox, tg = world
    message, _env_, _room = _send(storytime, ads, report=False)
    assert _run(message, registry, ads).await_count == 1
    _answer(ads, message)
    # The reply goes back to Storytime (which posts it itself), not from here.
    assert tg.api.messages == []
    assert ThreadMessage.objects.filter(in_reply_to=message).exists()


# -- the recipient's behaviour is otherwise unchanged ------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("who", [LEE_ID, RYAN_ID, GABE_ID])
def test_recipient_capability_and_actor_boundary_are_unchanged(world, who):
    """Compatibility: Lee keeps full capability on a bot he owns; an owner or a
    writer stays the restricted actor they were (no new role rule refuses
    them); the verified actor reaches the recipient's tools and reviewer."""
    _registry, storytime, ads, _devbox, _tg = world
    message, env, _room = _send(storytime, ads, who=who)
    ctx = _ctx(ads, message.recipient_session, env)
    actor = verified_actor(ctx)
    assert actor is not None and actor.actor_id == who
    assert actor.bot_name == "storytime" and actor.room_id == "admin"
    restricted = who != LEE_ID
    assert is_restricted_actor(ctx) is restricted
    assert envelope_refusal(env, ads) == ""
    if restricted:
        # Unchanged defaults for a restricted actor on a bot with no policy.
        assert allowed_skills_for_actor(ctx) == {"attachments", "telegram"}
        assert allowed_call_bots_for_actor(ctx) == set()
    else:
        assert allowed_skills_for_actor(ctx) is None
        assert allowed_call_bots_for_actor(ctx) is None
        skills = ads.skillset(message.recipient_session, turn=env)
        assert skills.has_tool("sync_status")
        assert skills.has_tool("record_media_spend")
        assert skills.requires_approval("record_media_spend")  # its own gate


# -- a refused message is never replayed --------------------------------------


@pytest.mark.django_db
def test_a_refused_message_stays_refused_and_is_not_replayed(world):
    """As for the four historical refusals (ba68f53c, b80e8ab0, 8e7d3ce4,
    5d3874fe): once FAILED, no delivery path runs them again, even after
    the fix makes the same actor verify."""
    registry, storytime, ads, _devbox, tg = world
    message, env, room = _send(storytime, ads)
    _demote(tg)
    assert _run(message, registry, ads).await_count == 0
    assert message.status == ThreadMessageStatus.FAILED
    notices = len(tg.api.messages)

    # Access restored: the actor verifies again, yet nothing re-runs.
    tg.user_entries[LEE_ID] = replace(tg.user_entries[LEE_ID], role="super_admin")
    assert envelope_refusal(env, ads) == ""
    ads.ask = AsyncMock()
    messaging.deliver(str(message.pk), registry, locked=True)
    messaging.redispatch_waiting(message.recipient_session, registry=registry)
    messaging.redispatch_waiting(registry=registry)
    ads.ask.assert_not_awaited()
    message.refresh_from_db()
    assert message.status == ThreadMessageStatus.FAILED
    assert message.error == STALE_ACTOR_REFUSAL
    assert ThreadMessage.objects.count() == 1  # no copy was re-sent
    assert len(tg.api.messages) == notices  # the room was told only once
    assert not ThreadMessage.objects.filter(recipient_session=room).exists()
