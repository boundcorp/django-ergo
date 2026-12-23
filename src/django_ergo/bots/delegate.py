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

import contextlib
from typing import TYPE_CHECKING

from django_ergo.conversation.inference_policy import PolicyError
from django_ergo.conversation.runtime import EngineSpec

if TYPE_CHECKING:
    from django_ergo.bots.runtime import Bot
    from django_ergo.conversation.models import ConversationSession

# Plugins that let people or external services other than the owner talk to a bot.
SHARED_CHANNEL_PLUGINS = frozenset({"telegram", "service_intake"})


def make_bot_owner_only_checker(registry=None):
    """Return a ``(bot_name, owner) -> bool`` predicate backed by ``registry``."""

    def _check(bot_name: str, owner: str) -> bool:
        reg = registry
        if reg is None:
            from django_ergo.bots.webhooks import get_registry

            reg = get_registry()
        if not bot_name or reg is None or bot_name not in reg:
            return False
        return delegate_bot_owner_only(reg.get(bot_name), owner)

    return _check


def session_owner_only_refusal(
    session: ConversationSession, owner: str, *, registry=None
) -> str:
    """Bot-layer wrapper around ``conversation.delegate.owner_only_refusal``."""
    from django_ergo.conversation.delegate import owner_only_refusal

    return owner_only_refusal(
        session, owner, bot_owner_only=make_bot_owner_only_checker(registry)
    )


def delegate_session_readable(ctx, session: ConversationSession) -> bool:
    """Whether a delegated turn may read content or attachments from ``session``."""
    if getattr(ctx, "session", None) is not None and session.id == ctx.session.id:
        return True
    delegate_owner = str(
        ((getattr(ctx, "turn", None) or {}).get("delegate_owner")) or ""
    )
    if not delegate_owner:
        return True
    bot = getattr(ctx, "bot", None)
    registry = getattr(bot, "registry", None)
    target_bot = (
        bot
        if bot is not None and session.bot_name == bot.name
        else (
            registry.get(session.bot_name)
            if registry is not None and session.bot_name in registry
            else None
        )
    )
    if not delegate_bot_owner_only(target_bot, delegate_owner):
        return False
    return not session_owner_only_refusal(session, delegate_owner, registry=registry)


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


def _plugin_approval_gated_tools(bot: Bot, plugin) -> list[str]:
    """Positively inspect ``plugin`` for any tool or agent manager requiring approval."""
    from types import SimpleNamespace

    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.adapters import OpenAIToolAdapter

    gated: list[str] = []
    probe_session = SimpleNamespace(
        id=None,
        pk=None,
        user=None,
        user_id=None,
        bot_name=getattr(bot, "name", ""),
        metadata={"bot_role": "main"},
        parent_id=None,
        is_permanent=False,
    )
    probe_ctx = ToolContext(bot=bot, session=probe_session)
    plugin_name = getattr(plugin, "name", "") or type(plugin).__name__
    try:
        toolkits = plugin.toolkits(probe_ctx) or []
    except Exception:  # noqa: BLE001 — uninspectable plugin fails closed as gated
        gated.append(f"{plugin_name}:uninspectable")
        toolkits = []
    for tk in toolkits:
        if isinstance(tk, FunctionToolkit):
            gated.extend(
                tool.name for tool in tk.tools.values() if tool.requires_approval
            )
            continue
        try:
            schemas = tk.get_tools_schema(OpenAIToolAdapter()) or []
        except Exception:  # noqa: BLE001 — uninspectable toolkit fails closed
            gated.append(f"{plugin_name}:toolkit")
            continue
        for entry in schemas:
            fn = entry.get("function") if isinstance(entry, dict) else None
            name = fn.get("name") if isinstance(fn, dict) else entry.get("name")
            if name and tk.requires_approval(name):
                gated.append(name)
    try:
        managers = plugin.agent_managers() or {}
    except Exception:  # noqa: BLE001
        managers = {}
    for manager_name, manager in managers.items():
        if getattr(manager, "requires_approval", True):
            gated.append(f"agent:{manager_name}")
    return gated


def indirect_approval_bypass_refusal(bot: Bot) -> str:
    """Refuse pairing ANY approval-gated tool with ANY unapproved execution capability.

    Uses positive capability inspection across loaded plugins, tool modules,
    skill tool modules, tables, and agent managers; unknown/unloaded plugins
    fail closed rather than relying on a hardcoded plugin-name blocklist.
    """
    unapproved_exec: list[str] = []
    approval_gated: list[str] = []
    loaded_names: set[str] = set()

    for plugin in getattr(bot, "plugins", ()) or ():
        pname = getattr(plugin, "name", "") or type(plugin).__name__
        loaded_names.add(pname)
        checker = getattr(plugin, "delegate_unapproved_exec", None)
        try:
            is_unapproved = True if not callable(checker) else bool(checker())
        except Exception:  # noqa: BLE001 — fail closed on capability inspection error
            is_unapproved = True
        if is_unapproved:
            unapproved_exec.append(pname)
        approval_gated.extend(_plugin_approval_gated_tools(bot, plugin))

    # Any PluginSpec present in bot.definition.plugins but not instantiated in
    # bot.plugins cannot be positively verified -> fail closed as unapproved exec.
    unapproved_exec.extend(
        spec.name
        for spec in getattr(getattr(bot, "definition", None), "plugins", ()) or ()
        if spec.name not in loaded_names
    )

    for module in (
        *(getattr(bot, "tool_modules", ()) or ()),
        *(getattr(bot, "skill_tool_modules", {}) or {}).values(),
    ):
        approval_gated.extend(
            tool.name
            for tool in getattr(module, "tools", ()) or ()
            if getattr(tool, "requires_approval", False)
        )

    if getattr(bot, "tables", None):
        approval_gated.append("ergo_table_delete")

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
    if not config.get("allow_unapproved_exec"):
        bypass = indirect_approval_bypass_refusal(bot)
        if bypass:
            return bypass
    return ""


def _author_delegate_decision(
    bot: Bot | None, session: ConversationSession | None, owner: str, author: dict
) -> tuple[str, bool]:
    """Return ``(refusal_reason, fallback_allowed)`` for ``message_author``."""
    kind = author.get("kind")
    if kind == "system":
        return "", False
    if kind == "django_user":
        same_user = session is not None and str(author.get("ref")) == str(
            session.user_id
        )
        return (
            ("", False)
            if same_user
            else ("this turn was written by another user", False)
        )
    if kind == "bot":
        name = str(author.get("ref") or "")
        registry = getattr(bot, "registry", None)
        if bot is not None and name == bot.name and delegate_bot_owner_only(bot, owner):
            return "", False
        if not name or registry is None or name not in registry:
            return "this turn came from an unverified bot", True
        return (
            ("", False)
            if delegate_bot_owner_only(registry.get(name), owner)
            else ("this turn came from a private or non-owner-only bot", True)
        )
    return f"this turn has another participant ({kind or 'unknown'})", False


def _author_delegate_refusal(
    bot: Bot | None, session: ConversationSession | None, owner: str, author: dict
) -> str:
    reason, _ = _author_delegate_decision(bot, session, owner, author)
    return reason


def turn_delegate_decision(
    bot: Bot | None, session: ConversationSession | None, owner: str, turn: dict | None
) -> tuple[str, bool]:
    """Return ``(refusal_reason, fallback_allowed)`` for a turn's metadata/envelope."""
    if not isinstance(turn, dict) or not turn:
        return "", False
    for key in ("untrusted_envelope", "service_actor"):
        if key in turn:
            return f"delegated turns do not accept {key} envelopes", False
    for key in ("telegram_actor", "telegram_reply_target"):
        if key in turn:
            return (
                f"delegated turns do not accept {key} envelopes",
                _telegram_turn_allows_fallback(bot, session, owner, turn),
            )
    author = turn.get("message_author")
    if isinstance(author, dict) and author:
        return _author_delegate_decision(bot, session, owner, author)
    return "", False


def turn_delegate_refusal(
    bot: Bot | None, session: ConversationSession | None, owner: str, turn: dict | None
) -> str:
    """Why this turn's metadata/envelope prevents running on consumer agy."""
    reason, _ = turn_delegate_decision(bot, session, owner, turn)
    return reason


def _telegram_actor_matches_owner(
    bot: Bot | None,
    session: ConversationSession | None,
    actor,
    owner: str,
    *,
    plugin=None,
) -> bool:
    """Whether a verified super_admin Telegram actor belongs to ``owner``."""
    from django.contrib.auth import get_user_model

    from django_ergo.bots.policy_review import _issuing_telegram_plugin
    from django_ergo.conversation.delegate import owner_matches

    owner = str(owner or "").strip()
    plugin = (
        plugin if plugin is not None else _issuing_telegram_plugin(bot, actor.bot_name)
    )
    user_entry_for = getattr(plugin, "user_entry_for", None)
    entry = user_entry_for(actor.actor_id) if callable(user_entry_for) else None
    entry_username = str(getattr(entry, "username", "") or "").strip()
    if not owner or plugin is None or not entry_username:
        return False
    users = get_user_model().objects.filter(is_active=True)
    entry_user = (
        users.filter(username=entry_username).first()
        or users.filter(email=entry_username).first()
    )
    if not owner_matches(entry_user, owner):
        return False
    if session is not None:
        session_user = getattr(session, "user", None)
        if not owner_matches(session_user, owner) or entry_user.pk != session_user.pk:
            return False
    plugin_owner = str(
        (getattr(plugin, "config", None) or {}).get("owner") or ""
    ).strip()
    return not (plugin_owner and not owner_matches(entry_user, plugin_owner))


def _telegram_turn_allows_fallback(  # noqa: PLR0911
    bot: Bot | None,
    session: ConversationSession | None,
    owner: str,
    turn: dict,
) -> bool:
    raw_actor = turn.get("telegram_actor")
    if not isinstance(raw_actor, dict):
        return False
    has_target = "telegram_reply_target" in turn
    if has_target and not isinstance(turn.get("telegram_reply_target"), dict):
        return False
    from django_ergo.bots.policy_review import _issuing_telegram_plugin
    from django_ergo.bots.policy_review import one_protected_snapshot
    from django_ergo.bots.policy_review import telegram_actor_check
    from django_ergo.bots.policy_review import telegram_reply_target_matches_actor

    issuer = str(raw_actor.get("bot_name") or "")
    plugin = _issuing_telegram_plugin(bot, issuer) if issuer else None
    with contextlib.ExitStack() as pins:
        if plugin is not None and callable(getattr(plugin, "one_snapshot", None)):
            pins.enter_context(plugin.one_snapshot())
        pins.enter_context(one_protected_snapshot(bot))
        actor, _why = telegram_actor_check(raw_actor, bot)
        if actor is None or not actor.is_super_admin:
            return False
        if not _telegram_actor_matches_owner(bot, session, actor, owner, plugin=plugin):
            return False
    if has_target and not telegram_reply_target_matches_actor(
        turn["telegram_reply_target"], actor
    ):
        return False
    author = turn.get("message_author")
    if isinstance(author, dict) and author:
        if author.get("kind") == "telegram_user":
            return str(author.get("ref") or "") == actor.actor_id
        author_refusal, author_fallback = _author_delegate_decision(
            bot, session, owner, author
        )
        return not author_refusal or author_fallback
    return True


def session_delegate_decision(
    bot: Bot,
    session: ConversationSession,
    *,
    owner: str,
    turn: dict | None = None,
) -> tuple[str, bool]:
    """Return ``(refusal_reason, fallback_allowed)`` for ``session``/``turn``.

    Hard owner/channel/envelope violations are ALWAYS checked first and return
    ``fallback_allowed=False`` so the turn fails closed with
    ``error_category="policy"`` rather than silently falling back via
    ``privacy_origin``, legacy history, or quota checks. Legacy unattributed
    history, private/non-owner-only bot handoffs, verified owner-``super_admin``
    cross-bot Telegram handoffs, privacy-origin chats, and historical Telegram
    messages on an owner's session return ``fallback_allowed=True`` so
    ``fallback: engine`` preserves those sessions on their existing engine
    without sending their content to Google.
    """
    from django_ergo.bots import pools
    from django_ergo.conversation.delegate import owner_only_decision

    turn_fallback_reason = ""
    refusal, turn_fallback_safe = turn_delegate_decision(bot, session, owner, turn)
    if refusal:
        if not turn_fallback_safe:
            return refusal, False
        turn_fallback_reason = refusal
    reason, fallback_safe = owner_only_decision(
        session,
        owner,
        bot_owner_only=make_bot_owner_only_checker(bot.registry),
    )
    if reason and not fallback_safe:
        return reason, False
    if turn_fallback_reason:
        return turn_fallback_reason, True
    if pools.privacy_for(bot, session).restricted or pools.session_origin(session):
        return "this chat has a privacy policy or private origin", True
    return reason, fallback_safe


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


def select_delegate(  # noqa: C901, PLR0911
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
    if session is not None:
        reason, fallback_safe = session_delegate_decision(
            bot, session, owner=owner, turn=turn
        )
        if reason:
            if can_fallback and fallback_safe:
                return None, {"reason": reason, "stage": "provenance"}
            # Hard refusal (or fallback disabled): never fall through to quota
            # fallback; always carry the exact refusal so resume/recovery and
            # run_delegated fail closed before running tools or launching agy.
            config["hard_refusal"] = reason
            config["usage_targets"] = targets_for(bot.providers, AGY_ACCOUNT)
            return (
                EngineSpec(
                    engine_type="antigravity",
                    transport_type="delegate",
                    config=config,
                ),
                None,
            )
    elif (turn_decision := turn_delegate_decision(bot, None, owner, turn))[0]:
        turn_refusal, turn_fallback_safe = turn_decision
        if can_fallback and turn_fallback_safe:
            return None, {"reason": turn_refusal, "stage": "provenance"}
        config["hard_refusal"] = turn_refusal
        config["usage_targets"] = targets_for(bot.providers, AGY_ACCOUNT)
        return (
            EngineSpec(
                engine_type="antigravity", transport_type="delegate", config=config
            ),
            None,
        )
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
