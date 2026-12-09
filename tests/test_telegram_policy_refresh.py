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
