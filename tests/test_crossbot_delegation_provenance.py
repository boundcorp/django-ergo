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

import uuid
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model

from django_ergo.bots import messaging
from django_ergo.bots.policy_review import STALE_ACTOR_REFUSAL
from django_ergo.bots.policy_review import allowed_call_bots_for_actor
from django_ergo.bots.policy_review import allowed_skills_for_actor
from django_ergo.bots.policy_review import envelope_refusal
from django_ergo.bots.policy_review import has_verified_notice_receipt
from django_ergo.bots.policy_review import is_restricted_actor
from django_ergo.bots.policy_review import telegram_actor_check
from django_ergo.bots.policy_review import verified_actor
from django_ergo.bots.registry import BotRegistry
from django_ergo.bots.runtime import Bot
from django_ergo.bots.runtime import TurnResult
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.chat_reply import ChatReply
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import SessionMessage
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import TelegramNotice
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import ThreadMessageStatus
from tests.test_telegram_policy_trust_boundary import ADMIN_CHAT_ID
from tests.test_telegram_policy_trust_boundary import GABE_ID
from tests.test_telegram_policy_trust_boundary import LEE_ID
from tests.test_telegram_policy_trust_boundary import QA_CHAT_ID
from tests.test_telegram_policy_trust_boundary import RYAN_ID
from tests.test_telegram_policy_trust_boundary import _bot
from tests.test_telegram_policy_trust_boundary import _env
from tests.test_telegram_policy_trust_boundary import _msg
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
    user = get_user_model().objects.create_user(
        username=f"u-{who}-{recipient.name}-{uuid.uuid4().hex[:8]}"
    )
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
def test_same_bot_policy_rollover_is_accepted_for_an_unchanged_actor(world):
    """Storytime's own work stamped before a policy bump still runs (incident
    2026-12-09: same-bot handoffs and later tool calls refused after the
    checkout moved 2026-12-09.1 -> .3); the actor is evaluated under the
    current policy and the envelope keeps what it was stamped with."""
    _registry, storytime, _ads, _devbox, tg = world
    env = _env(storytime, LEE_ID, room="admin", chat_id=ADMIN_CHAT_ID)
    stamped = env["telegram_actor"]["policy_version"]
    _rollover(tg)
    assert envelope_refusal(env, storytime) == ""
    actor, why = telegram_actor_check(env["telegram_actor"], storytime)
    assert why == "" and actor is not None and actor.delegated is False
    assert actor.policy_version == CURRENT_POLICY != stamped
    assert actor.policy_sha256 == tg.policy.sha256
    assert env["telegram_actor"]["policy_version"] == stamped


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("_demote", "role changed (super_admin -> owner)"),
        ("_role_dropped", "role 'super_admin' is not in the current policy"),
        ("_room_removed", "room 'admin' is no longer configured"),
        ("_chat_moved", "chat is no longer authorized for room 'admin'"),
    ],
)
def test_same_bot_real_revocation_still_refuses(world, change, reason):
    _registry, storytime, _ads, _devbox, tg = world
    env = _env(storytime, LEE_ID, room="admin", chat_id=ADMIN_CHAT_ID)
    _rollover(tg)
    globals()[change](tg)
    assert envelope_refusal(env, storytime) == STALE_ACTOR_REFUSAL
    assert telegram_actor_check(env["telegram_actor"], storytime)[1] == reason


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
    # A refusal is a background failure: never posted to the group room.
    assert tg.api.messages == []
    if change not in ("room", "chat"):
        (notice,) = TelegramNotice.objects.all()
        assert notice.notice == "suppressed"
        assert notice.notice_target["chat_id"] == ADMIN_CHAT_ID
        assert STALE_ACTOR_REFUSAL in notice.text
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


def _receipted(key: str) -> bool:
    return has_verified_notice_receipt(
        bot_name="storytime",
        kind="delegated_reply",
        notice_key=key,
        event_key="",
        call_id="",
        service_request_id="",
    )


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
    # Still one after the sweep prunes the settled outbox row: its durable
    # receipt was written with the row, before it was posted.
    notice = TelegramNotice.objects.get(kind="delegated_reply")
    assert notice.bot_name == "storytime" and notice.notice == "sent"
    assert _receipted(notice.notice_key)
    notice.delete()
    assert messaging.route_delegated_reply(recipient, result) is False
    assert len(tg.api.messages) == 1
    # Only the final reply: nothing merged into Storytime's transcript and no
    # reply thread message (the forward was one-way).
    assert room.messages.count() == room_messages
    assert not ThreadMessage.objects.filter(recipient_session=room).exists()


@pytest.mark.django_db
def test_a_turn_without_a_reply_stays_out_of_the_group_room(world):
    """A failed one-way handoff is a background failure: the group room hears
    nothing (2026-12-09); the owner gets one note, however often it is
    swept. A private chat still gets the honest "(no reply: ...)" text
    (``test_telegram_background_failures_internal``)."""
    registry, storytime, ads, _devbox, tg = world
    owner = get_user_model().objects.create_user(username="lee")  # bot.yaml owner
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
    message.refresh_from_db()
    assert message.metadata[messaging.HANDOFF_FAILED_KEY] is True
    assert message.reply_text == "(no reply: the model timed out)"
    assert tg.api.messages == []
    notice = TelegramNotice.objects.get(notice_key=f"delegated_reply:{message.pk}")
    assert notice.notice == "suppressed"
    assert async_to_sync(tg.sweep_notices)() == 0
    assert tg.api.messages == []
    notes = SessionMessage.objects.filter(
        provenance__note_key=f"telegram:handoff-failed:{message.pk}"
    )
    assert notes.count() == 1
    assert notes.get().session.user == owner  # the issuer's owner, main chat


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
    writer the issuer's policy lets message Ads (``non_super_admin_call_bots``)
    stays the restricted actor they were (no new role rule refuses them); the
    verified actor reaches the recipient's tools and reviewer."""
    _registry, storytime, ads, _devbox, tg = world
    tg.policy = replace(tg.policy, non_super_admin_call_bots=("ads",))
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


# -- review of ad1dcd76: the reply goes only to the actor's own origin -------


def _tamper(message, **target):
    message.metadata = {
        **message.metadata,
        "telegram_reply_target": {
            **message.metadata["telegram_reply_target"],
            **target,
        },
    }
    message.save(update_fields=["metadata"])


@pytest.mark.django_db
@pytest.mark.parametrize(
    "target",
    [
        {"chat_id": QA_CHAT_ID, "room_id": "qa"},  # another configured room
        {"chat_id": int(GABE_ID), "room_id": None},  # another user's DM
        {"is_topic_message": True, "message_thread_id": 999},  # another topic
        {"bot_name": "devbox"},  # another bot's target
        {"chat_id": str(ADMIN_CHAT_ID)},  # not an integer chat
    ],
)
def test_a_reply_target_other_than_the_actors_origin_is_never_posted(world, target):
    registry, storytime, ads, _devbox, tg = world
    message, _env_, _room = _send(storytime, ads)
    _tamper(message, **target)
    assert _run(message, registry, ads).await_count == 1

    result = _answer(ads, message, text="CONFIDENTIAL ADMIN REPORT")

    assert tg.api.messages == []
    assert messaging.route_delegated_reply(ads, result) is False
    assert not TelegramNotice.objects.filter(kind="delegated_reply").exists()


def _topic_env(storytime, topic: int):
    tg = storytime.plugin("telegram")
    msg = _msg(ADMIN_CHAT_ID, LEE_ID) | {
        "is_topic_message": True,
        "message_thread_id": topic,
    }
    room = tg.rooms["admin"]
    return {
        "telegram_actor": tg.actor_envelope_for(msg, room=room),
        "telegram_reply_target": tg.reply_target_for_message(msg, room=room),
    }


@pytest.mark.django_db
def test_a_topic_actor_gets_its_reply_in_its_own_topic_only(world):
    registry, storytime, ads, _devbox, tg = world
    message, _env_, _room = _send(storytime, ads)
    env = _topic_env(storytime, 42)
    message.metadata = {**message.metadata, **env}
    message.save(update_fields=["metadata"])
    assert _run(message, registry, ads).await_count == 1

    _answer(ads, message)

    [posted] = tg.api.messages
    assert posted["chat_id"] == ADMIN_CHAT_ID
    assert posted["message_thread_id"] == 42

    # The same actor with its target moved to topic 999 posts nothing.
    other, _env2, _room2 = _send(storytime, ads)
    other.metadata = {**other.metadata, **env}
    other.save(update_fields=["metadata"])
    _tamper(other, message_thread_id=999)
    assert _run(other, registry, ads).await_count == 1
    _answer(ads, other)
    assert len(tg.api.messages) == 1


def _dm_env(storytime, who: str):
    tg = storytime.plugin("telegram")
    msg = {
        "message_id": 11,
        "chat": {"id": int(who), "type": "private", "first_name": "x"},
        "from": {"id": int(who), "is_bot": False, "first_name": "x"},
        "text": "hi",
    }
    return {
        "telegram_actor": tg.actor_envelope_for(msg),
        "telegram_reply_target": tg.reply_target_for_message(msg),
    }


@pytest.mark.django_db
def test_a_dm_actor_gets_its_reply_in_its_own_dm_only(world):
    registry, storytime, ads, _devbox, tg = world
    message, _env_, _room = _send(storytime, ads)
    env = _dm_env(storytime, LEE_ID)
    assert env["telegram_actor"]["room_id"] is None
    message.metadata = {**message.metadata, **env}
    message.save(update_fields=["metadata"])
    assert _run(message, registry, ads).await_count == 1

    _answer(ads, message)

    [posted] = tg.api.messages
    assert posted["chat_id"] == int(LEE_ID)

    # Lee's DM actor with the target moved to Gabe's DM posts nothing.
    other, _env2, _room2 = _send(storytime, ads)
    other.metadata = {**other.metadata, **env}
    other.save(update_fields=["metadata"])
    _tamper(other, chat_id=int(GABE_ID))
    assert _run(other, registry, ads).await_count == 1
    _answer(ads, other)
    assert len(tg.api.messages) == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("chat_id", "reason"),
    [
        (ADMIN_CHAT_ID, "a room's chat without its room"),
        (-100777, "a group chat outside a configured room"),
        (None, "no origin chat"),
        (int(GABE_ID), "private chat is not the actor's own"),
    ],
)
def test_an_actor_without_a_room_cannot_skip_the_room_check(world, chat_id, reason):
    """Stripping ``room_id`` must not bypass the room/chat check: on an issuer
    with rooms (and no ``target_thread``, as Storytime) a group chat always
    has a room, and a private chat is only ever the actor's own."""
    _registry, storytime, ads, _devbox, tg = world
    env = _env(storytime, LEE_ID, room="admin", chat_id=ADMIN_CHAT_ID)
    roomless = {**env["telegram_actor"], "room_id": None, "chat_id": chat_id}
    for bot in (ads, storytime):  # cross-bot and same-bot alike
        assert telegram_actor_check(roomless, bot) == (None, reason)
    tg.rooms = {"qa": tg.rooms["qa"]}  # the admin room removed: still refused
    assert telegram_actor_check(roomless, ads)[0] is None
    assert envelope_refusal({"telegram_actor": roomless}, ads) == STALE_ACTOR_REFUSAL


# -- review of ad1dcd76: the issuer's non_super_admin_call_bots still applies --


@pytest.mark.django_db
@pytest.mark.parametrize("who", [RYAN_ID, GABE_ID])
def test_non_super_admin_call_bots_is_enforced_on_the_recipient(world, who, caplog):
    """The issuer's existing ``policy.non_super_admin_call_bots`` (enforced at
    send by ``allowed_call_bots_for_actor``) is re-checked at delivery, as
    the policy pin did before: narrowing it refuses queued work."""
    registry, storytime, ads, devbox, tg = world
    tg.policy = replace(tg.policy, non_super_admin_call_bots=("ads",))
    to_ads, env, _room = _send(storytime, ads, who=who)
    to_devbox, env_devbox, _room2 = _send(storytime, devbox, who=who)
    lee_to_devbox, lee_env, _room3 = _send(storytime, devbox, who=LEE_ID)

    # Allowed for Ads, never for Devbox; Lee (super_admin) is not limited.
    assert envelope_refusal(env, ads) == ""
    assert envelope_refusal(env_devbox, devbox) == STALE_ACTOR_REFUSAL
    assert envelope_refusal(lee_env, devbox) == ""
    role = "owner" if who == RYAN_ID else "writer"
    assert telegram_actor_check(env_devbox["telegram_actor"], devbox) == (
        None,
        f"storytime policy does not allow role {role!r} to message devbox",
    )

    # Revoked (as live storytime has it: []) with a rollover: queued work refuses.
    tg.policy = replace(tg.policy, non_super_admin_call_bots=())
    _rollover(tg)
    ask = _run(to_ads, registry, ads)
    ask.assert_not_awaited()
    assert to_ads.status == ThreadMessageStatus.FAILED
    assert to_ads.error == STALE_ACTOR_REFUSAL
    assert f"policy does not allow role {role!r} to message ads" in caplog.text
    assert _run(to_devbox, registry, devbox).await_count == 0
    assert _run(lee_to_devbox, registry, devbox).await_count == 1


# -- review of ad1dcd76: only the issuer's own one-way forward is posted -----


@pytest.mark.django_db
def test_a_sub_delegation_by_the_recipient_is_not_posted_to_the_room(world):
    """Storytime -> Ads -> Devbox: Devbox's answer to Ads's sub-task (which
    inherits Storytime's envelope) goes to Ads, never into Storytime's room;
    only Ads's own final reply is posted."""
    registry, storytime, ads, devbox, tg = world
    ads.definition.call_bots = ["devbox"]
    first, env, _room = _send(storytime, ads)
    assert _run(first, registry, ads).await_count == 1
    devbox_main = ConversationSession.objects.create(
        user=first.recipient_session.user, bot_name="devbox"
    )
    sub = ThreadMessage.objects.create(
        sender_session=first.recipient_session,  # Ads, not Storytime
        recipient_session=devbox_main,
        text="Sub-task from Ads",
        metadata={**env, "report": True},
        status=ThreadMessageStatus.DELIVERED,
    )
    assert _run(sub, registry, devbox).await_count == 1

    _answer(devbox, sub, text="Devbox internal notes")
    assert tg.api.messages == []

    _answer(ads, first, text="Final Ads answer")
    [posted] = tg.api.messages
    assert posted["text"].startswith("ads (asked via @storytime)")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "extra",
    [
        {"reply_mode": "notification", "notification": True},
        {"reply_mode": "record"},
        {"worker_finished": True},
        {"message_provenance": {"kind": "event"}},
    ],
)
def test_silent_and_internal_messages_are_not_posted(world, extra):
    registry, storytime, ads, _devbox, tg = world
    message, _env_, _room = _send(storytime, ads)
    message.metadata = {**message.metadata, **extra}
    message.save(update_fields=["metadata"])
    message.status = ThreadMessageStatus.ANSWERED
    message.save(update_fields=["status"])
    result = _answer(ads, message, text="Acknowledged")
    assert messaging.route_delegated_reply(ads, result) is False
    assert tg.api.messages == []


@pytest.mark.django_db
def test_a_reply_for_another_session_is_not_posted(world):
    registry, storytime, ads, _devbox, tg = world
    message, _env_, _room = _send(storytime, ads)
    assert _run(message, registry, ads).await_count == 1
    _answer(ads, message)
    TelegramNotice.objects.all().delete()
    tg.api.messages.clear()
    other = ConversationSession.objects.create(
        user=message.recipient_session.user, bot_name="ads"
    )
    call = StructuredCall.objects.create(
        session=other,
        user=other.user,
        kind="chat_reply",
        status=StructuredCallStatus.COMPLETED,
        request="x",
        metadata={"thread_message": str(message.pk)},
    )
    result = TurnResult(session=other, call=call, reply=ChatReply(text="x"))
    assert messaging.route_delegated_reply(ads, result) is False
    assert tg.api.messages == []


# -- review of ad1dcd76: hardening ---------------------------------------------


@pytest.mark.django_db
def test_the_receipt_is_written_with_the_notice_and_a_pruned_row_never_reposts(
    world, monkeypatch
):
    registry, storytime, ads, _devbox, tg = world
    message, _env_, _room = _send(storytime, ads)
    assert _run(message, registry, ads).await_count == 1

    # The receipt exists before the post is attempted.
    seen: list[bool] = []
    post = tg.post_runtime_notice

    async def checked_post(key, target, text):
        from asgiref.sync import sync_to_async

        seen.append(await sync_to_async(_receipted)(key))
        return await post(key, target, text)

    monkeypatch.setattr(tg, "post_runtime_notice", checked_post)
    result = _answer(ads, message)
    assert seen == [True]
    assert len(tg.api.messages) == 1

    # The sweep pruned the settled row: nothing is recreated or re-posted.
    TelegramNotice.objects.filter(kind="delegated_reply").delete()
    assert messaging.route_delegated_reply(ads, result) is False
    assert not TelegramNotice.objects.filter(kind="delegated_reply").exists()
    assert len(tg.api.messages) == 1


@pytest.mark.django_db
def test_the_posted_reply_is_redacted_bounded_and_never_empty(world):
    from django_ergo.bots.messaging import DELEGATED_REPLY_LIMIT

    registry, storytime, ads, _devbox, tg = world
    secret = "sk-ant-api03-" + "A" * 40
    message, _env_, _room = _send(storytime, ads)
    assert _run(message, registry, ads).await_count == 1
    _answer(ads, message, text=f"Auth header: Bearer {secret}\n" + "X" * 10000)
    [posted] = tg.api.messages
    assert secret not in posted["text"]
    assert "[REDACTED]" in posted["text"]
    assert len(posted["text"]) <= DELEGATED_REPLY_LIMIT
    assert posted["text"].endswith("the full answer is in the thread]")

    tg.api.messages.clear()
    empty, _env2, _room2 = _send(storytime, ads)
    assert _run(empty, registry, ads).await_count == 1
    _answer(ads, empty, text="")
    [posted] = tg.api.messages
    assert posted["text"] == "ads (asked via @storytime):\n\n(no reply)"


@pytest.mark.django_db
def test_a_reload_during_the_turn_is_seen_by_its_checks(tmp_path):
    """A registry reloaded mid-turn (``successor``) is what the cross-bot
    checks read: a demotion there refuses, and the reply is not posted."""
    reg_v1 = BotRegistry()
    st_v1 = _bot(tmp_path / "v1", registry=reg_v1, call_bots=("ads",))
    ads_v1 = _recipient(tmp_path / "v1", reg_v1, "ads")
    tg_v1 = st_v1.plugin("telegram")
    tg_v1.api = FakeTelegram()
    reg_v2 = BotRegistry()
    st_v2 = _bot(tmp_path / "v2", registry=reg_v2, call_bots=("ads",))
    _recipient(tmp_path / "v2", reg_v2, "ads")
    tg_v2 = st_v2.plugin("telegram")
    tg_v2.api = FakeTelegram()

    message, env, _room = _send(st_v1, ads_v1)
    assert _run(message, reg_v1, ads_v1).await_count == 1
    _demote(tg_v2)
    reg_v1.successor = reg_v2

    assert telegram_actor_check(env["telegram_actor"], ads_v1) == (
        None,
        "role changed (super_admin -> owner)",
    )
    _answer(ads_v1, message)
    assert tg_v1.api.messages == []
    assert tg_v2.api.messages == []
