"""Which bots may run their turns on agy (docs/agy-delegate-engine.md).

A bot's ``delegate:`` config takes effect only when the host's
``DJANGO_ERGO["AGY_DELEGATE_ENABLED"]`` is on and the bot passes the
owner-only guard. agy runs on one person's Google AI subscription, and
Google's terms forbid sharing an entitlement across users. So:

- ``permissions.users`` must be exactly the delegate ``owner`` (an empty
  list means everyone, and is refused);
- no plugin may bring in a shared channel (Telegram groups and chats);
- each turn is checked again: the owner must be the only human
  participant (``conversation.delegate.owner_only_refusal``). Unattributed
  user content and private or unknown bot-origin content are refused.

Household bots (kitchen's shared Telegram thread, the root household
assistant) fail the first two rules.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django_ergo.conversation.inference_policy import PolicyError
from django_ergo.conversation.runtime import EngineSpec

if TYPE_CHECKING:
    from django_ergo.bots.runtime import Bot

# Plugins that let people other than the owner talk to a bot.
SHARED_CHANNEL_PLUGINS = {"telegram"}


def delegate_refusal(bot: Bot) -> str:
    """Why ``bot`` may not run on its owner's agy subscription; "" when it may."""
    config = bot.definition.delegate
    owner = config.get("owner") or ""
    if not owner:
        return "delegate: owner is required"
    if bot.definition.allowed_users != [owner]:
        return f"permissions.users must be exactly [{owner}] for a delegate bot"
    names = {spec.name for spec in bot.definition.plugins}
    names |= {getattr(plugin, "name", "") for plugin in bot.plugins}
    shared = sorted(names & SHARED_CHANNEL_PLUGINS)
    if shared:
        return f"plugins {', '.join(shared)} open the bot to other people"
    return ""


def delegate_enabled(bot: Bot) -> bool:
    from django_ergo.settings import api_settings

    return bool(
        getattr(api_settings, "AGY_DELEGATE_ENABLED", False)
        and bot.definition.delegate.get("enabled")
    )


def select_delegate(
    bot: Bot, *, fallback_spec: EngineSpec | None = None
) -> tuple[EngineSpec | None, dict | None]:
    """The delegate engine for ``bot``'s chat turns, or ``(None, skip_info)``.

    Per-bot owner/channel policy errors always raise ``PolicyError`` (never fall
    back silently). When ``delegate.fallback == "engine"`` and the antigravity
    quota/login gate is closed before agy starts, returns ``(None, skip_info)``
    so the caller runs the bot's own engine instead.
    """
    if not delegate_enabled(bot):
        return None, None
    refusal = delegate_refusal(bot)
    if refusal:
        msg = f"Bot {bot.name!r} can't run on agy: {refusal}"
        raise PolicyError(msg)
    from django_ergo.bots.usage_sync import AGY_ACCOUNT
    from django_ergo.bots.usage_sync import targets_for
    from django_ergo.conversation.delegate import quota_refusal

    config = dict(bot.definition.delegate)
    targets = targets_for(bot.providers, AGY_ACCOUNT)
    config["usage_targets"] = targets
    if config.get("fallback") == "engine":
        reason = quota_refusal(targets)
        if reason:
            return None, {"reason": reason, "stage": "quota"}
        if fallback_spec is not None:
            config["fallback_spec"] = {
                "engine_type": fallback_spec.engine_type,
                "transport_type": fallback_spec.transport_type,
                "config": dict(fallback_spec.config),
            }
    return (
        EngineSpec(engine_type="antigravity", transport_type="delegate", config=config),
        None,
    )


def delegate_engine_spec(bot: Bot) -> EngineSpec | None:
    """The delegate engine for ``bot``'s chat turns, or None when it's off."""
    spec, _ = select_delegate(bot)
    return spec
