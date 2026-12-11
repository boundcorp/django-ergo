"""The long-running ``bots`` process follows bot.yaml's users/policy/rooms.

Incident 2026-12-09 (Storytime): the Ergonaut ``bots`` process loaded policy
2026-12-09.1 at startup; the ergo-bots checkout moved to 2026-12-09.3 while
it ran. Web and Celery reload bots on a file change (``ReloadingRegistry``),
the ``bots`` process did not, so the same verified writer was judged under
two policies and Storytime's drift guard refused every partner tool until a
restart. ``TelegramPlugin.refresh_protected_config`` re-reads the protected
settings when bot.yaml changes; a real revocation in the new file still
refuses, and a bot.yaml that does not load keeps the last good settings.
"""

from __future__ import annotations

import os

import pytest

from django_ergo.bots.policy_review import STALE_ACTOR_REFUSAL
from django_ergo.bots.policy_review import current_envelope
from django_ergo.bots.policy_review import envelope_refusal
from django_ergo.bots.policy_review import telegram_actor_check
from django_ergo.bots.policy_review import verified_actor
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.models import ConversationSession
from tests.test_telegram_policy_trust_boundary import GABE_ID
from tests.test_telegram_policy_trust_boundary import _bot
from tests.test_telegram_policy_trust_boundary import _env
from tests.test_telegram_policy_trust_boundary import lee  # noqa: F401

OLD = "2026-12-07.2"
NEW = "2026-12-09.3"


def _rewrite(bot, old: str, new: str) -> None:
    """Edit bot.yaml in place, as a checkout fast-forward does."""
    path = bot.definition.root_dir / "bot.yaml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))
    stat = path.stat()
    # A distinct mtime even on coarse filesystems.
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))


@pytest.mark.django_db
def test_policy_bump_on_disk_is_picked_up_and_an_unchanged_writer_proceeds(
    tmp_path,
    lee,  # noqa: F811
):
    bot = _bot(tmp_path, policy_version=OLD)
    tg = bot.plugin("telegram")
    env = _env(bot, GABE_ID)
    assert env["telegram_actor"]["policy_version"] == OLD
    _rewrite(bot, f'version: "{OLD}"', f'version: "{NEW}"')

    assert tg.refresh_protected_config(force=True) is True
    assert tg.policy.version == NEW
    # The envelope stamped under the old policy still verifies, under the new one.
    assert envelope_refusal(env, bot) == ""
    qa = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"telegram_room": "qa"}
    )
    actor = verified_actor(ToolContext(bot=bot, session=qa, user=lee, turn=env))
    assert actor is not None and actor.role == "writer"
    assert actor.policy_version == NEW and actor.policy_sha256 == tg.policy.sha256
    # Unchanged file: nothing reloads (only ``force`` re-reads an unchanged stamp).
    tg._protected_checked = float("-inf")
    assert tg.refresh_protected_config() is False


@pytest.mark.django_db
def test_removal_on_disk_reaches_the_running_plugin_and_refuses(tmp_path):
    bot = _bot(tmp_path, policy_version=OLD)
    tg = bot.plugin("telegram")
    env = _env(bot, GABE_ID)
    assert envelope_refusal(env, bot) == ""
    _rewrite(bot, f"      {GABE_ID}:\n        role: writer\n        label: Gabe\n", "")

    assert tg.refresh_protected_config(force=True) is True
    assert tg.user_entry_for(GABE_ID) is None
    assert envelope_refusal(env, bot) == STALE_ACTOR_REFUSAL
    assert telegram_actor_check(env["telegram_actor"], bot)[1] == (
        "user no longer configured"
    )


@pytest.mark.django_db
def test_verification_itself_refreshes_without_a_restart(tmp_path):
    bot = _bot(tmp_path, policy_version=OLD)
    tg = bot.plugin("telegram")
    env = _env(bot, GABE_ID)
    _rewrite(
        bot,
        f"      {GABE_ID}:\n        role: writer\n",
        f"      {GABE_ID}:\n        role: owner\n",
    )
    tg._protected_checked = float("-inf")  # the throttle window has passed
    assert telegram_actor_check(env["telegram_actor"], bot)[1] == (
        "role changed (writer -> owner)"
    )


@pytest.mark.django_db
def test_a_broken_bot_yaml_keeps_the_last_good_settings(tmp_path, caplog):
    bot = _bot(tmp_path, policy_version=OLD)
    tg = bot.plugin("telegram")
    before = tg.policy
    # A role the policy does not define: the telegram settings do not load.
    _rewrite(
        bot,
        f"      {GABE_ID}:\n        role: writer\n",
        f"      {GABE_ID}:\n        role: ghost\n",
    )

    assert tg.refresh_protected_config(force=True) is False
    assert tg.policy is before
    assert tg.user_entry_for(GABE_ID).role == "writer"
    assert "did not load" in caplog.text


# -- generic history: a restricted actor is told where to look instead --------


@pytest.mark.django_db
def test_generic_history_tells_a_restricted_actor_where_other_chats_are(
    tmp_path,
    lee,  # noqa: F811
):
    """QA 2026-12-09 16:01: Gabe's turn called ergo_chat_history_search on
    Production, which only reads the current room for him; it went to a
    super_admin prompt instead of to the bot's own scoped thread lookup."""
    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    tg.config["history_redirect"] = "Use storytime_history_search instead."
    qa = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"telegram_room": "qa"}
    )
    prod = ConversationSession.objects.create(user=lee, bot_name=bot.name)
    history = next(d for d in bot._skill_defs() if d.name == "history")

    gabe = ToolContext(bot=bot, session=qa, user=lee, turn=_env(bot, GABE_ID))
    [toolkit] = history.toolkits(gabe)
    with pytest.raises(ValueError, match="Use storytime_history_search instead") as err:
        toolkit.execute_tool(
            "ergo_chat_history_search", {"query": "B1", "source_id": str(prod.pk)}
        )
    assert "read only this chat" in str(err.value)
    assert "storytime_history_search" in toolkit.render_overview()

    # Lee (super_admin) is not restricted: no note, and Production is readable.
    lee_ctx = ToolContext(bot=bot, session=qa, user=lee, turn=_env(bot, "107609281"))
    [toolkit] = history.toolkits(lee_ctx)
    assert toolkit.scope_note == ""


# -- same-bot partner handoff: opt-in through non_super_admin_call_bots -------


@pytest.mark.django_db
def test_partner_handoff_to_another_thread_of_the_same_bot_is_opt_in(
    tmp_path,
    lee,  # noqa: F811
):
    """A writer's free-edit handoff from a room to Production (another thread
    of the same bot, same owner) is refused by default and allowed when the
    bot's policy lists its own name in ``non_super_admin_call_bots``; a
    restricted actor never creates threads."""
    from dataclasses import replace

    from django_ergo.bots import orchestrator
    from django_ergo.conversation.models import ThreadMessage

    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    qa = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"telegram_room": "qa"}
    )
    production = ConversationSession.objects.create(user=lee, bot_name=bot.name)
    gabe = ToolContext(bot=bot, session=qa, user=lee, turn=_env(bot, GABE_ID))

    with pytest.raises(ValueError, match="cannot message other chats"):
        orchestrator.ergo_thread_send(
            gabe,
            message="Trim 0.5 s off shot 12 (free recut)",
            thread=str(production.pk),
        )

    tg.policy = replace(tg.policy, non_super_admin_call_bots=(bot.name,))
    token = current_envelope.set(dict(gabe.turn))  # the live request turn's envelope
    try:
        sent = orchestrator.ergo_thread_send(
            gabe,
            message="Trim 0.5 s off shot 12 (free recut)",
            thread=str(production.pk),
        )
    finally:
        current_envelope.reset(token)
    message = ThreadMessage.objects.get(pk=sent["message_id"])
    assert message.recipient_session_id == production.pk
    # The verified originating request travels with it automatically.
    assert message.metadata["telegram_actor"]["telegram_user_id"] == GABE_ID
    assert message.metadata["telegram_actor"]["room_id"] == "qa"
    with pytest.raises(ValueError, match="not create threads"):
        orchestrator.ergo_thread_send(gabe, message="x", thread="new", title="t")


# -- independent review of #466: atomic reload, history_redirect, rooms --------


@pytest.mark.django_db
def test_a_reload_publishes_every_setting_in_one_step(tmp_path):
    """P1-2: the reload used to set eleven attributes one by one while the
    event loop and worker threads read them. The new settings are built
    completely, then published as ONE snapshot: a reader of
    ``protected_snapshot()`` never sees a policy from one bot.yaml with the
    config (or users, rooms) of another, across concurrent forced reloads."""
    import threading

    bot = _bot(tmp_path, policy_version="2026-12-09.1")
    tg = bot.plugin("telegram")
    torn: list[tuple] = []
    errors: list[BaseException] = []
    stop = threading.Event()

    def reload_repeatedly():
        try:
            for v in range(1, 31):
                _rewrite(
                    bot, f'version: "2026-12-09.{v}"', f'version: "2026-12-09.{v + 1}"'
                )
                assert tg.refresh_protected_config(force=True) is True
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            stop.set()

    def read_repeatedly():
        while not stop.is_set():
            snap = tg.protected_snapshot()
            pair = (snap["policy"].version, snap["config"]["policy"]["version"])
            if pair[0] != pair[1] or set(snap["rooms"]) != {"admin", "qa"}:
                torn.append(pair)

    threads = [threading.Thread(target=read_repeatedly) for _ in range(2)]
    threads.append(threading.Thread(target=reload_repeatedly))
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    assert not torn, torn[:5]
    assert tg.policy.version == "2026-12-09.31"
    assert tg.config["policy"]["version"] == "2026-12-09.31"
    # The snapshot is read-only: nobody can half-edit the published settings.
    with pytest.raises(TypeError):
        tg.protected_snapshot()["policy"] = None


@pytest.mark.django_db
def test_a_failed_reload_keeps_last_good_retries_and_redacts(tmp_path, caplog):
    """P1-2: a bot.yaml that does not load keeps the last good settings (fail
    closed), is logged ONCE per file version without a traceback and with
    likely secrets redacted, and the stamp is not advanced, so an unforced
    check retries it and picks the next good file up."""
    import logging

    bot = _bot(tmp_path, policy_version=OLD)
    tg = bot.plugin("telegram")
    before = tg.protected_snapshot()
    secret = "sk-ant-api03-" + "Q" * 40
    _rewrite(
        bot,
        f"      {GABE_ID}:\n        role: writer\n",
        f"      {GABE_ID}:\n        role: {secret}\n",
    )
    with caplog.at_level(logging.ERROR, logger="django_ergo.plugins.telegram"):
        tg._protected_checked = float("-inf")
        assert tg.refresh_protected_config() is False
        tg._protected_checked = float("-inf")
        assert tg.refresh_protected_config() is False  # retried, logged once
    assert tg.protected_snapshot() is before
    failures = [r for r in caplog.records if "did not load" in r.getMessage()]
    assert len(failures) == 1
    assert failures[0].exc_info is None
    assert secret not in caplog.text

    _rewrite(bot, f"role: {secret}", "role: owner")
    _rewrite(bot, f'version: "{OLD}"', f'version: "{NEW}"')
    tg._protected_checked = float("-inf")
    assert tg.refresh_protected_config() is True
    assert tg.policy.version == NEW
    assert tg.user_entry_for(GABE_ID).role == "owner"


@pytest.mark.django_db
def test_a_reload_picks_up_history_redirect(tmp_path, lee):  # noqa: F811
    """P2-1: ``telegram.history_redirect`` is a protected setting too."""
    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    qa = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"telegram_room": "qa"}
    )
    gabe = ToolContext(bot=bot, session=qa, user=lee, turn=_env(bot, GABE_ID))
    assert "storytime_history_search" not in bot.history_scope_note(gabe)
    _rewrite(
        bot,
        "    mode: polling\n",
        '    mode: polling\n    history_redirect: "Use storytime_history_search."\n',
    )
    assert tg.refresh_protected_config(force=True) is True
    assert "storytime_history_search" in bot.history_scope_note(gabe)


@pytest.mark.django_db
def test_a_reload_keeps_a_rooms_learned_supergroup_alias(tmp_path):
    """A group that became a supergroup while the process ran stays mapped to
    its room across a reload that does not change the room's chats."""
    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    supergroup = "-1009999999999"
    room = tg.rooms["qa"]
    tg._chat_to_room[supergroup] = room
    tg._room_active_chat["qa"] = int(supergroup)
    _rewrite(bot, "messages: tags", "messages: mentions")
    assert tg.refresh_protected_config(force=True) is True
    assert tg.rooms["qa"] is not room
    assert tg._chat_to_room[supergroup] is tg.rooms["qa"]
    assert tg.room_active_chat_id(tg.rooms["qa"]) == int(supergroup)


@pytest.mark.django_db
def test_qa_to_admin_room_send_is_refused_work_threads_and_own_room_are_not(
    tmp_path,
    lee,  # noqa: F811
):
    """P2-3: with the bot's own name in ``non_super_admin_call_bots`` a QA
    partner may hand work to Production, but never message ANOTHER Telegram
    room's session (QA -> admin put QA text in admin's room-local context).
    A restricted turn running in Production for that partner may still reach
    the partner's own origin room."""
    from dataclasses import replace

    from django_ergo.bots import orchestrator
    from django_ergo.conversation.models import ThreadMessage

    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    tg.policy = replace(tg.policy, non_super_admin_call_bots=(bot.name,))
    qa = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"telegram_room": "qa"}
    )
    admin = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"telegram_room": "admin"}
    )
    production = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"chat": "production"}
    )
    env = _env(bot, GABE_ID)
    gabe = ToolContext(bot=bot, session=qa, user=lee, turn=env)
    token = current_envelope.set(dict(env))
    try:
        for thread in (str(admin.pk),):
            with pytest.raises(ValueError, match="not to another Telegram room"):
                orchestrator.ergo_thread_send(gabe, message="QA note", thread=thread)
        assert not ThreadMessage.objects.filter(recipient_session=admin).exists()
        sent = orchestrator.ergo_thread_send(
            gabe, message="Trim shot 12", thread=str(production.pk)
        )
        assert ThreadMessage.objects.get(
            pk=sent["message_id"]
        ).recipient_session_id == (production.pk)
        # Production's restricted turn for Gabe: his own room yes, admin no.
        in_prod = ToolContext(bot=bot, session=production, user=lee, turn=env)
        orchestrator.ergo_thread_send(in_prod, message="Done", thread=str(qa.pk))
        with pytest.raises(ValueError, match="not to another Telegram room"):
            orchestrator.ergo_thread_send(in_prod, message="Done", thread=str(admin.pk))
    finally:
        current_envelope.reset(token)

    # Lee (super_admin) is not restricted: the room guard does not apply.
    lee_ctx = ToolContext(bot=bot, session=qa, user=lee, turn=_env(bot, "107609281"))
    orchestrator.ergo_thread_send(lee_ctx, message="FYI", thread=str(admin.pk))


@pytest.mark.django_db
def test_same_bot_forward_final_reply_stays_in_its_thread_for_a_group_room(
    tmp_path,
    lee,  # noqa: F811
    monkeypatch,
):
    """#466 P2-2 posted a one-way same-bot handoff's answer (``ergo_thread_
    forward``, or an upward report from the QA room to Production) back to
    the room. Since #472 the request's origin turn owns the group room's one
    text reply: the handoff's answer stays in its thread, recorded once as
    ``kept_in_thread`` (not a failure, no owner note), and never posts. A
    handoff into a room session or from outside the actor's room records
    nothing."""
    from types import SimpleNamespace

    from asgiref.sync import async_to_sync

    from django_ergo.bots import messaging
    from django_ergo.conversation.models import TelegramNotice
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import ThreadMessageStatus

    bot = _bot(tmp_path)
    tg = bot.plugin("telegram")
    posted: list[tuple] = []

    async def fake_post(key, target, text):
        posted.append((key, target, text))
        return True

    monkeypatch.setattr(tg, "post_runtime_notice", fake_post)
    qa = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"telegram_room": "qa"}
    )
    admin = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"telegram_room": "admin"}
    )
    production = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"chat": "production"}
    )
    env = _env(bot, GABE_ID)

    def answered(sender, recipient):
        message = ThreadMessage.objects.create(
            sender_session=sender,
            recipient_session=recipient,
            text="fix the B1 crest",
            status=ThreadMessageStatus.ANSWERED,
            reply_text="Done: B1 crest fixed.",
            metadata={"forwarded": True, "report": True, **env},
        )
        result = SimpleNamespace(
            call=SimpleNamespace(metadata={"thread_message": str(message.pk)}),
            session=recipient,
            needs_approval=False,
        )
        return message, messaging.route_delegated_reply(bot, result)

    message, routed = answered(qa, production)
    assert routed is False
    assert posted == []
    row = TelegramNotice.objects.get(notice_key=f"delegated_reply:{message.pk}")
    assert row.notice == "kept_in_thread"
    assert row.notice_target["chat_id"] == env["telegram_actor"]["chat_id"]
    # Replayed, and swept: still nothing posts.
    result = SimpleNamespace(
        call=SimpleNamespace(metadata={"thread_message": str(message.pk)}),
        session=production,
        needs_approval=False,
    )
    assert messaging.route_delegated_reply(bot, result) is False
    monkeypatch.undo()
    tg.api = SimpleNamespace(token="12345:TEST", call=None)  # never called
    assert async_to_sync(tg.sweep_notices)() == 0
    row.refresh_from_db()
    assert row.notice == "kept_in_thread"

    # Into a room session (answers there itself), or from a room that is not
    # the actor's origin: nothing is recorded.
    count = TelegramNotice.objects.count()
    assert answered(qa, admin)[1] is False
    assert answered(admin, production)[1] is False
    assert TelegramNotice.objects.count() == count


# -- one decision, one snapshot: a reload mid-decision is not mixed in ---------


def _reload_mid_decision(bot, tg, old: str, new: str):
    """Wrap ``tg.user_entry_for`` so its FIRST call publishes a reloaded
    bot.yaml (``old`` -> ``new``) before returning: the rest of the decision
    then runs while a newer snapshot is live."""
    real = tg.user_entry_for
    fired: list[bool] = []

    def hooked(sender_id):
        entry = real(sender_id)
        if not fired:
            fired.append(True)
            _rewrite(bot, old, new)
            assert tg.refresh_protected_config(force=True) is True
        return entry

    tg.user_entry_for = hooked
    return fired


@pytest.mark.django_db
def test_actor_check_uses_only_the_snapshot_it_started_with(tmp_path):
    """A reload published in the middle of ``telegram_actor_check`` (after the
    user was read, before the policy and room) must not be mixed into that
    decision: every read comes from the first snapshot. Without the pin the
    actor came back carrying the NEW policy hash for a user read from the OLD
    users (two bot.yaml versions in one decision)."""
    bot = _bot(tmp_path, policy_version=OLD)
    tg = bot.plugin("telegram")
    env = _env(bot, GABE_ID)
    before = tg.protected_snapshot()
    fired = _reload_mid_decision(bot, tg, f'version: "{OLD}"', f'version: "{NEW}"')
    tg._protected_checked = float("inf")  # no refresh at the start of the check

    actor, why = telegram_actor_check(env["telegram_actor"], bot)
    assert fired and why == ""
    assert actor.policy_version == OLD
    assert actor.policy_sha256 == before["policy"].sha256
    # The reload is live for the next decision.
    assert tg.policy.version == NEW
    del tg.user_entry_for
    assert telegram_actor_check(env["telegram_actor"], bot)[0].policy_version == NEW


@pytest.mark.django_db
def test_intake_authorization_uses_only_the_snapshot_it_started_with(tmp_path):
    """``TelegramPlugin.allowed`` reads the policy, the user and
    ``respond_to.roles``: a reload dropping ``writer`` from respond_to between
    those reads does not decide this message (it was admitted under the first
    snapshot, whole) and does decide the next one."""
    from tests.test_telegram_policy_trust_boundary import QA_CHAT_ID

    bot = _bot(tmp_path, policy_version=OLD)
    tg = bot.plugin("telegram")
    _rewrite(
        bot,
        "    replies: tool\n",
        "    replies: tool\n    respond_to:\n      roles: [super_admin, owner, writer]\n",
    )
    assert tg.refresh_protected_config(force=True) is True
    assert tg.allowed_roles == ("super_admin", "owner", "writer")
    sender = {"id": int(GABE_ID), "is_bot": False}
    fired = _reload_mid_decision(
        bot,
        tg,
        "      roles: [super_admin, owner, writer]\n",
        "      roles: [super_admin, owner]\n",
    )
    assert tg.allowed(sender, {"id": QA_CHAT_ID}) is True
    assert fired
    assert tg.allowed_roles == ("super_admin", "owner")
    assert tg.allowed(sender, {"id": QA_CHAT_ID}) is False
