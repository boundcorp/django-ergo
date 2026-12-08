"""Which bots may run their turns on agy (docs/agy-delegate-engine.md).

A bot's ``delegate:`` config takes effect only when the host's
``DJANGO_ERGO["AGY_DELEGATE_ENABLED"]`` is on and the bot passes the
owner-only guard. agy runs on one person's Google AI subscription, and
Google's terms forbid sharing an entitlement across users. So:

- ``permissions.users`` must be exactly the delegate ``owner`` (an empty
  list means everyone, and is refused);
- no plugin may bring in a shared channel (Telegram groups and chats);
- the bot cannot be private or bound to a privacy policy / private pool;
- unapproved arbitrary host-execution plugins (``bash: approve: false``,
  ``local_shell: approve: false``, ``orca: approve_changes: false``) cannot
  be paired with approval-gated tools (such as ``kubectl``);
- each turn is checked again: the owner must be the only human
  participant (``conversation.delegate.owner_only_refusal``). Unattributed
  user content, Telegram/service envelopes, privacy-origin sessions, and
  private, unknown, or non-owner-only bot-origin content are refused (or
  cleanly fall back to the bot's existing engine before agy starts).

Household bots (kitchen's shared Telegram thread, the root household
assistant) fail the first two rules.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django_ergo.conversation.inference_policy import PolicyError
from django_ergo.conversation.runtime import EngineSpec

if TYPE_CHECKING:
    from django_ergo.bots.runtime import Bot
    from django_ergo.conversation.models import ConversationSession

# Plugins that let people other than the owner talk to a bot.
SHARED_CHANNEL_PLUGINS = {"telegram"}
# Turn/call metadata keys that carry external or untrusted actor envelopes.
DELEGATE_FORBIDDEN_ENVELOPE_KEYS = (
    "telegram_actor",
    "telegram_reply_target",
    "service_actor",
    "untrusted_envelope",
)


def delegate_bot_owner_only(bot: Bot | None, owner: str) -> bool:
    """Whether ``bot`` is strictly owner-only for ``owner`` with no shared or private scope."""
    if bot is None or not owner:
        return False
    from django_ergo.bots import pools

    definition = getattr(bot, "definition", None)
    if definition is None:
        return False
    if getattr(definition, "allowed_users", None) != [owner]:
        return False
    if getattr(definition, "private", False) or getattr(bot, "private_pool", None):
        return False
    if getattr(bot, "providers", None) is not None and pools.bot_policy_names(bot):
        return False
    names = {spec.name for spec in (getattr(definition, "plugins", ()) or ())}
    names |= {
        getattr(plugin, "name", "") for plugin in (getattr(bot, "plugins", ()) or ())
    }
    return not (names & SHARED_CHANNEL_PLUGINS)


def _plugin_specs_and_instances(bot: Bot) -> list[tuple[str, dict]]:
    seen: list[tuple[str, dict]] = [
        (spec.name, dict(spec.config or {})) for spec in bot.definition.plugins
    ]
    known = {name for name, _ in seen}
    seen.extend(
        (name, dict(getattr(plugin, "config", None) or {}))
        for plugin in bot.plugins
        if (name := getattr(plugin, "name", "")) and name not in known
    )
    return seen


def _classify_plugin_approval(name: str, cfg: dict) -> tuple[str, str]:
    """Return ``(unapproved_exec_name, approval_gated_name)`` for one plugin."""
    if name in ("bash", "local_shell"):
        return (name, "") if cfg.get("approve", True) is False else ("", name)
    if name == "orca":
        return ("orca", "") if cfg.get("approve_changes", True) is False else ("", "")
    if name == "kubectl":
        return ("", "kubectl") if cfg.get("approve", True) is not False else ("", "")
    if name == "bot_management" and (
        cfg.get("approve_publish", True) is not False or cfg.get("run")
    ):
        return ("", "bot_management")
    return ("", "")


def indirect_approval_bypass_refusal(bot: Bot) -> str:
    """Refuse pairing approval-gated tools with unapproved host/shell execution."""
    unapproved_exec: list[str] = []
    approval_gated: list[str] = []
    for name, cfg in _plugin_specs_and_instances(bot):
        unapproved, gated = _classify_plugin_approval(name, cfg)
        if unapproved:
            unapproved_exec.append(unapproved)
        if gated:
            approval_gated.append(gated)
    for module in getattr(bot, "tool_modules", ()) or ():
        approval_gated.extend(
            tool.name
            for tool in getattr(module, "tools", ()) or ()
            if getattr(tool, "requires_approval", False)
        )
    unapproved_exec = sorted(set(unapproved_exec))
    approval_gated = sorted(set(approval_gated))
    if unapproved_exec and approval_gated:
        return (
            f"unapproved execution plugin(s) ({', '.join(unapproved_exec)}) "
            f"can bypass approval-gated tools ({', '.join(approval_gated)})"
        )
    return ""


def _bank_in_privacy_policy(bot: Bot, bank: str) -> bool:
    providers = getattr(bot, "providers", None)
    privacy_policies = getattr(getattr(providers, "pools", None), "privacy", None)
    if not isinstance(privacy_policies, dict):
        return False
    return any(
        bank in (getattr(policy, "hindsight_banks", None) or ())
        for policy in privacy_policies.values()
    )


def delegate_hindsight_bank_safe(bot: Bot | None, bank: str, owner: str) -> bool:
    """Whether Hindsight ``bank`` is isolated strictly to owner-only bots for ``owner``."""
    registry = getattr(bot, "registry", None) if bot is not None else None
    if bot is None or not bank or not owner or registry is None:
        return False
    if _bank_in_privacy_policy(bot, bank):
        return False
    others = registry.values() if isinstance(registry, dict) else registry
    matched_any = False
    for other in others:
        uses_bank = any(
            name == "hindsight_memory" and str(cfg.get("bank", "ergonaut")) == bank
            for name, cfg in _plugin_specs_and_instances(other)
        )
        if not uses_bank:
            continue
        matched_any = True
        if not delegate_bot_owner_only(other, owner):
            return False
    return matched_any


def delegate_refusal(bot: Bot) -> str:
    """Why ``bot`` may not run on its owner's agy subscription; "" when it may."""
    from django_ergo.bots import pools

    config = bot.definition.delegate
    owner = config.get("owner") or ""
    if not owner:
        return "delegate: owner is required"
    if bot.definition.allowed_users != [owner]:
        return f"permissions.users must be exactly [{owner}] for a delegate bot"
    if bot.definition.private or bot.private_pool or pools.bot_policy_names(bot):
        return "private or privacy-policy bots cannot run on consumer agy"
    names = {spec.name for spec in bot.definition.plugins}
    names |= {getattr(plugin, "name", "") for plugin in bot.plugins}
    shared = sorted(names & SHARED_CHANNEL_PLUGINS)
    if shared:
        return f"plugins {', '.join(shared)} open the bot to other people"
    bypass = indirect_approval_bypass_refusal(bot)
    if bypass:
        return bypass
    return ""


def _author_delegate_refusal(
    bot: Bot | None, session: ConversationSession | None, owner: str, author: dict
) -> str:
    kind = author.get("kind")
    if kind == "system":
        return ""
    if kind == "django_user":
        same_user = session is not None and str(author.get("ref")) == str(
            session.user_id
        )
        return "" if same_user else "this turn was written by another user"
    if kind == "bot":
        name = str(author.get("ref") or "")
        registry = getattr(bot, "registry", None)
        if bot is not None and name == bot.name and delegate_bot_owner_only(bot, owner):
            return ""
        if not name or registry is None or name not in registry:
            return "this turn came from an unverified bot"
        return (
            ""
            if delegate_bot_owner_only(registry.get(name), owner)
            else "this turn came from a private or non-owner-only bot"
        )
    return f"this turn has another participant ({kind or 'unknown'})"


def turn_delegate_refusal(
    bot: Bot | None, session: ConversationSession | None, owner: str, turn: dict | None
) -> str:
    """Why this turn's metadata/envelope prevents running on consumer agy."""
    if not isinstance(turn, dict) or not turn:
        return ""
    for key in DELEGATE_FORBIDDEN_ENVELOPE_KEYS:
        if key in turn:
            return f"delegated turns do not accept {key} envelopes"
    author = turn.get("message_author")
    if isinstance(author, dict) and author:
        return _author_delegate_refusal(bot, session, owner, author)
    return ""


def session_delegate_decision(
    bot: Bot,
    session: ConversationSession,
    *,
    owner: str,
    turn: dict | None = None,
) -> tuple[str, bool]:
    """Return ``(refusal_reason, fallback_allowed)`` for ``session``/``turn``.

    Hard owner/channel/envelope violations return ``fallback_allowed=False`` so
    the turn fails closed with ``error_category="policy"`` rather than silently
    falling back. Legacy unattributed history, private/non-owner-only bot
    handoffs, privacy-origin chats, and historical Telegram messages on an
    owner's session return ``fallback_allowed=True`` so ``fallback: engine``
    preserves those sessions on their existing engine without sending their
    content to Google.
    """
    from django_ergo.bots import pools
    from django_ergo.conversation.delegate import owner_only_decision

    if refusal := turn_delegate_refusal(bot, session, owner, turn):
        fallback_safe = "bot" in refusal
        return refusal, fallback_safe
    if pools.privacy_for(bot, session).restricted or pools.session_origin(session):
        return "this chat has a privacy policy or private origin", True
    return owner_only_decision(session, owner, registry=bot.registry)


def session_delegate_refusal(
    bot: Bot,
    session: ConversationSession,
    *,
    owner: str,
    turn: dict | None = None,
) -> str:
    """Why ``session``/``turn`` cannot run on consumer agy."""
    reason, _ = session_delegate_decision(bot, session, owner=owner, turn=turn)
    return reason


def delegate_enabled(bot: Bot) -> bool:
    from django_ergo.settings import api_settings

    return bool(
        getattr(api_settings, "AGY_DELEGATE_ENABLED", False)
        and bot.definition.delegate.get("enabled")
    )


def select_delegate(
    bot: Bot,
    *,
    session: ConversationSession | None = None,
    turn: dict | None = None,
    fallback_spec: EngineSpec | None = None,
    allow_fallback: bool = True,
) -> tuple[EngineSpec | None, dict | None]:
    """The delegate engine for ``bot``'s chat turns, or ``(None, skip_info)``.

    Per-bot owner/channel/bypass policy errors always raise ``PolicyError``
    (never fall back silently). When ``delegate.fallback == "engine"`` and
    ``allow_fallback`` is True, sessions failing provenance checks or quota
    gates cleanly return ``(None, skip_info)`` so the caller runs the bot's
    existing engine instead without interrupting legacy sessions.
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
    owner = str(config.get("owner") or "")
    can_fallback = allow_fallback and config.get("fallback") == "engine"
    if session is not None and can_fallback:
        reason, fallback_safe = session_delegate_decision(
            bot, session, owner=owner, turn=turn
        )
        if reason and fallback_safe:
            return None, {"reason": reason, "stage": "provenance"}
    targets = targets_for(bot.providers, AGY_ACCOUNT)
    config["usage_targets"] = targets
    if can_fallback:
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
