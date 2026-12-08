"""PR #453 Telegram role-policy adapter seam and verified actor resolution.

This module intentionally does NOT copy or mint PR #453 trust state. It queries
the live ``telegram`` plugin's PR #453 runtime interface (``user_entry_for`` and
``policy``) on every request and fails closed with ``503 role_policy_unsupported``
when the host does not yet run PR #453's Telegram role-policy runtime.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from django.contrib.auth import get_user_model
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.models import ConversationSession

from ergonaut.studio_bridge.config import (
    AccountBinding,
    BridgeError,
    BridgeRuntimeConfig,
    ProjectBinding,
    VerifiedCredential,
)


@dataclass(frozen=True)
class VerifiedBridgeActor:
    """Live-verified runtime actor and owning owner-session context."""

    credential: VerifiedCredential
    account_binding: AccountBinding
    project_binding: ProjectBinding | None
    resolved_role: str
    policy_version: str
    policy_sha256: str
    owning_user: Any
    owning_session: ConversationSession
    bot: Any


def recheck_current_telegram_role(
    bot: Any,
    *,
    telegram_user_id: int,
    allowed_roles: frozenset[str],
    expected_username: str,
) -> tuple[str, str, str]:
    """Recheck the mapped Telegram user's live role through PR #453's TelegramPlugin seam.

    Returns ``(resolved_role, policy_version, policy_sha256)`` or raises ``BridgeError``.
    Fails closed with ``503 role_policy_unsupported`` if PR #453's runtime interface
    is not installed or no role policy is active on the bot's Telegram plugin.
    """
    plugin = bot.plugin("telegram") if bot is not None and callable(getattr(bot, "plugin", None)) else None
    if plugin is None:
        raise BridgeError(
            503,
            "role_policy_unsupported",
            "Target bot does not have a configured Telegram plugin for live role recheck",
        )

    user_entry_for = getattr(plugin, "user_entry_for", None)
    policy = getattr(plugin, "policy", None)
    if not callable(user_entry_for) or policy is None:
        raise BridgeError(
            503,
            "role_policy_unsupported",
            "PR #453 Telegram role-policy runtime is required and not available on this host",
        )

    # When PR #453's policy_review runtime module is installed, confirm it agrees with the live plugin policy.
    try:
        from django_ergo.bots import policy_review as pr453_policy_review
    except ImportError:
        pr453_policy_review = None
    if pr453_policy_review is not None:
        policy_for_bot = getattr(pr453_policy_review, "policy_for_bot", None)
        if not callable(policy_for_bot):
            raise BridgeError(
                503,
                "role_policy_unsupported",
                "PR #453 policy_review.policy_for_bot hook is missing; refusing fail-closed",
            )
        runtime_policy = policy_for_bot(bot)
        if runtime_policy is None or getattr(runtime_policy, "sha256", "") != getattr(policy, "sha256", ""):
            raise BridgeError(
                503,
                "role_policy_unsupported",
                "Live PR #453 runtime policy hook does not match Telegram plugin policy; refusing fail-closed",
            )

    policy_roles = getattr(policy, "roles", None)
    policy_version = str(getattr(policy, "version", "") or "").strip()
    policy_sha256 = str(getattr(policy, "sha256", "") or "").strip()
    if not isinstance(policy_roles, dict) or not policy_roles or not policy_version or len(policy_sha256) != 64:
        raise BridgeError(
            503,
            "role_policy_unsupported",
            "Telegram plugin policy metadata is incomplete; refusing fail-closed",
        )

    entry = user_entry_for(telegram_user_id)
    if entry is None:
        raise BridgeError(403, "actor_role_denied", "Mapped Telegram actor is not present in live Telegram policy")

    entry_tid = str(getattr(entry, "telegram_id", "") or "").strip()
    if entry_tid != str(telegram_user_id):
        raise BridgeError(403, "actor_role_denied", "Mapped Telegram actor identity mismatch")

    role = str(getattr(entry, "role", "") or "").strip()
    if not role or role not in policy_roles:
        raise BridgeError(403, "actor_role_denied", "Mapped Telegram actor does not hold a valid policy role")
    if role not in allowed_roles:
        raise BridgeError(403, "actor_role_denied", "Mapped Telegram actor role is not permitted for bridge access")

    entry_username = str(getattr(entry, "username", "") or "").strip()
    if expected_username and entry_username and entry_username != expected_username:
        raise BridgeError(
            403,
            "actor_role_denied",
            "Mapped Telegram actor username does not match protected server binding",
        )

    return role, policy_version, policy_sha256


def assert_registry_bot_fresh(registry: Any, bot: Any) -> None:
    """Fail closed if ReloadingRegistry kept a stale bot after a failed config reload."""
    failed = getattr(registry, "failed", None)
    if not isinstance(failed, dict) or not failed:
        return
    definition = getattr(bot, "definition", None)
    root_dir = getattr(definition, "root_dir", None)
    if root_dir is None:
        return
    resolved_bot_root = Path(root_dir).resolve()
    for failed_key in failed:
        if failed_key == "providers.yaml":
            continue
        try:
            if Path(failed_key).resolve() == resolved_bot_root:
                raise BridgeError(
                    503,
                    "role_policy_stale",
                    "Target bot configuration failed to reload; refusing stale role policy fail-closed",
                )
        except OSError:
            continue


def resolve_verified_actor(
    *,
    config: BridgeRuntimeConfig,
    credential: VerifiedCredential,
    bot: Any,
    studio_account_id: str,
    operation: str,
    studio_project_id: str | None = None,
) -> VerifiedBridgeActor:
    """Resolve and live-verify credential-to-account binding, project binding, role, and owner session."""
    if operation not in config.policy.allowed_operations:
        raise BridgeError(403, "operation_not_allowed", f"Bridge operation {operation!r} is not enabled")

    allowed_accounts = config.policy.credential_bindings.get(credential.verified_digest)
    if not allowed_accounts or studio_account_id not in allowed_accounts:
        raise BridgeError(
            403,
            "credential_account_scope_denied",
            "Authenticated service credential is not bound to this Studio account in protected server policy",
        )

    account_binding = config.policy.account_bindings.get(studio_account_id)
    if account_binding is None:
        raise BridgeError(403, "account_not_bound", "Studio account is not bound in protected bridge policy")

    project_binding: ProjectBinding | None = None
    if studio_project_id is not None:
        project_binding = account_binding.approved_projects.get(studio_project_id)
        if project_binding is None:
            raise BridgeError(403, "project_not_approved", "Studio project is not approved for this bound account")

    resolved_role, policy_version, policy_sha256 = recheck_current_telegram_role(
        bot,
        telegram_user_id=account_binding.telegram_user_id,
        allowed_roles=account_binding.allowed_roles,
        expected_username=account_binding.ergonaut_username,
    )

    User = get_user_model()
    owning_user = User.objects.filter(username=account_binding.ergonaut_username, is_active=True).first()
    if owning_user is None:
        raise BridgeError(403, "owning_user_unavailable", "Bound Ergonaut owner account is missing or inactive")
    if getattr(owning_user, "telegram_id", None) != account_binding.telegram_user_id:
        raise BridgeError(
            403,
            "owning_user_mismatch",
            "Bound Ergonaut owner account telegram_id does not match protected server binding",
        )

    owning_session = (
        ConversationSession.objects.select_related("user")
        .filter(
            id=account_binding.owning_session_id,
            bot_name=config.policy.bot_name,
            user_id=owning_user.pk,
        )
        .first()
    )
    if owning_session is None:
        raise BridgeError(
            403,
            "owning_session_unavailable",
            "Previously authenticated owner session is missing or does not match bound bot/owner",
        )

    return VerifiedBridgeActor(
        credential=credential,
        account_binding=account_binding,
        project_binding=project_binding,
        resolved_role=resolved_role,
        policy_version=policy_version,
        policy_sha256=policy_sha256,
        owning_user=owning_user,
        owning_session=owning_session,
        bot=bot,
    )


def build_service_actor_envelope(
    actor: VerifiedBridgeActor,
    *,
    project_id: str,
    script_revision: int,
    script_sha256: str,
    batch_size: int,
    dedup_key: str,
    origin_request_id: str,
) -> dict[str, Any]:
    """Build a canonical PR #453 §2.3 ``service_actor`` provenance envelope.

    Strictly separates service issuer from verified human actor so downstream
    runtime abstractions never confuse a service request with an interactive
    ``owner_turn``.
    """
    return {
        "schema_version": 1,
        "verified": True,
        "issuer": {
            "kind": "service",
            "service_id": actor.credential.service_id,
            "authenticated_by": "direct_tls_sha256_bearer",
            "credential_slot": actor.credential.slot,
            "credential_fingerprint": actor.credential.fingerprint,
        },
        "human_actor": {
            "kind": "telegram_user",
            "actor_id": str(actor.account_binding.telegram_user_id),
            "studio_account_id": actor.account_binding.studio_account_id,
            "ergonaut_username": actor.account_binding.ergonaut_username,
            "role": actor.resolved_role,
            "policy_version": actor.policy_version,
            "policy_sha256": actor.policy_sha256,
            "verified": True,
        },
        "handoff": {
            "project_id": project_id,
            "script_version": str(script_revision),
            "script_sha256": script_sha256,
            "batch_size": batch_size,
            "dedup_key": dedup_key,
            "canonical_response_origin": {
                "channel": "studio",
                "request_id": origin_request_id,
            },
        },
    }


def build_legitimate_tool_context(
    actor: VerifiedBridgeActor,
    *,
    service_actor_envelope: dict[str, Any],
) -> ToolContext:
    """Construct a real ``ToolContext`` bound to the previously authenticated owner session.

    Never fakes ``_ThreadContext`` or sets ``message_author`` so ``ctx.owner_turn``
    remains ``False``.
    """
    return ToolContext(
        bot=actor.bot,
        session=actor.owning_session,
        user=actor.owning_user,
        turn={
            "service_actor": service_actor_envelope,
            "message_provenance": {
                "kind": "studio_render_bridge",
                "service_id": actor.credential.service_id,
            },
        },
    )
