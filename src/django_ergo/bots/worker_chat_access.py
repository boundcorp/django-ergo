"""Read-only chat history for any Orca coding worker (docs/worker-tools.md).

Off unless ``DJANGO_ERGO["WORKER_CHAT_TOOLS_ENABLED"]`` is true. The token is
an Ergonaut signature for one worker of one bot, not an API key and never an
agent login. It can read only that bot's permitted chats for the chat's user,
minus the household exclusions (kitchen, the root boundcorp bot, a private or
personal bot, a Telegram bot, and any chat with another human in it).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from django.core import signing
from django.utils import timezone

from django_ergo.settings import api_settings

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser

    from django_ergo.bots.definition import BotDefinition

logger = logging.getLogger(__name__)

SALT = "worker-chat-tools-v1"
PURPOSE = "chat_history_read"
MAX_WORKER_ID = 200
HOUSEHOLD_BOTS = frozenset({"kitchen", "boundcorp"})
SHARED_PLUGINS = frozenset({"telegram"})
_BENIGN_AUTHORS = frozenset({"", "bot", "system"})
_OFF = "worker chat tools are off"
_REJECTED = "invalid or expired chat-tools token"
_BAD_WORKER = "worker_id is required"
_BAD_BOT = "bot is required"


class ChatToolsError(PermissionError):
    """The flag is off, the token is bad, or the chat is out of scope."""


def enabled() -> bool:
    return bool(getattr(api_settings, "WORKER_CHAT_TOOLS_ENABLED", False))


def ttl_seconds() -> int:
    return int(getattr(api_settings, "WORKER_CHAT_TOOLS_TTL_SECONDS", 2 * 60 * 60))


def owner_labels(user: AbstractBaseUser) -> set[str]:
    labels = {user.get_username()}
    email = getattr(user, "email", "") or ""
    if email:
        labels.add(email)
    return {label for label in labels if label}


def mint_token(user: AbstractBaseUser, worker_id: str, bot_name: str) -> str:
    """A signed token for one worker of one bot. Refused while the flag is off."""
    if not enabled():
        raise ChatToolsError(_OFF)
    worker = str(worker_id or "").strip()
    bot = str(bot_name or "").strip()
    if not worker or len(worker) > MAX_WORKER_ID:
        raise ChatToolsError(_BAD_WORKER)
    if not bot or bot in HOUSEHOLD_BOTS:
        raise ChatToolsError(_BAD_BOT)
    payload = {
        "purpose": PURPOSE,
        "uid": user.pk,
        "labels": sorted(owner_labels(user)),
        "worker": worker,
        "bot": bot,
    }
    return signing.dumps(payload, salt=SALT)


def read_token(token: str) -> dict:
    if not enabled():
        raise ChatToolsError(_OFF)
    try:
        payload = signing.loads(token, salt=SALT, max_age=ttl_seconds())
    except signing.BadSignature as exc:
        raise ChatToolsError(_REJECTED) from exc
    if not isinstance(payload, dict) or payload.get("purpose") != PURPOSE:
        raise ChatToolsError(_REJECTED)
    if not payload.get("uid") or not payload.get("worker") or not payload.get("bot"):
        raise ChatToolsError(_REJECTED)
    return payload


def exclusion_reason(definition: BotDefinition) -> str:
    """Why this bot's chats stay closed to a worker; empty when they may be listed."""
    if definition.name in HOUSEHOLD_BOTS:
        return "household bot"
    if definition.private:
        return "private bot"
    if definition.self_health.scope == "personal":
        return "personal bot"
    plugins = {spec.name for spec in definition.plugins}
    if plugins & SHARED_PLUGINS:
        return "shared channel"
    return ""


def other_human(session, owner_id) -> bool:
    """True when a user message is from someone other than the chat's user."""
    from django_ergo.conversation.models import SessionMessage

    authors = SessionMessage.objects.filter(session=session, role="user").values_list(
        "author", flat=True
    )
    owner = str(owner_id)
    for author in authors:
        if not author:
            continue
        kind = str(author.get("kind") or "")
        if kind in _BENIGN_AUTHORS:
            continue
        if kind == "django_user" and str(author.get("ref") or "") == owner:
            continue
        return True
    return False


def readable_sessions(
    user: AbstractBaseUser,
    definitions: dict[str, BotDefinition],
    *,
    starter: str,
):
    """Sessions the starting bot may read for this user, after exclusions."""
    from django_ergo.conversation.models import ConversationSession

    if starter not in definitions or exclusion_reason(definitions[starter]):
        return []
    allowed = {
        name
        for name, definition in definitions.items()
        if not exclusion_reason(definition)
    }
    sessions = ConversationSession.objects.filter(
        user_id=user.pk, bot_name__in=allowed
    ).order_by("created_at")
    # Unknown bots are not in ``allowed``.
    return [session for session in sessions if not other_human(session, user.pk)]


def _audit(worker: str, tool: str, *, ok: bool, source: str = "") -> None:
    logger.info(
        "worker_chat_tools worker=%s tool=%s ok=%s source=%s at=%s",
        worker,
        tool,
        ok,
        source[:80],
        timezone.now().isoformat(),
    )


def call_tool(token: str, tool_name: str, arguments: dict, definitions: dict) -> str:
    """Run one history tool inside the token's scope. Raises ChatToolsError."""
    from django.contrib.auth import get_user_model

    from django_ergo.conversation.history import SessionSource
    from django_ergo.conversation.history_search_toolkit import TOOL_NAMES
    from django_ergo.conversation.history_search_toolkit import MessageHistoryToolkit

    payload = read_token(token)
    if tool_name not in TOOL_NAMES:
        _audit(payload["worker"], tool_name, ok=False)
        msg = f"unknown tool {tool_name}"
        raise ChatToolsError(msg)
    user = get_user_model().objects.filter(pk=payload["uid"]).first()
    if user is None or set(payload["labels"]) != owner_labels(user):
        _audit(str(payload.get("worker")), tool_name, ok=False)
        msg = "token owner is gone"
        raise ChatToolsError(msg)
    sources = [
        SessionSource(session)
        for session in readable_sessions(user, definitions, starter=str(payload["bot"]))
    ]

    def link_loader(session_id: str):
        return next(
            (source for source in sources if str(source.session.pk) == str(session_id)),
            None,
        )

    toolkit = MessageHistoryToolkit(sources, link_loader=link_loader)
    try:
        result = toolkit.execute_tool(tool_name, arguments or {})
    except Exception as exc:
        _audit(payload["worker"], tool_name, ok=False)
        raise ChatToolsError(str(exc)) from exc
    source = str((arguments or {}).get("source_id") or "")
    _audit(payload["worker"], tool_name, ok=True, source=source)
    return result


def mcp_server_spec(token: str) -> dict:
    """The stdio server every agent's MCP config should start. Token stays in env."""
    return {
        "command": "python3",
        "args": ["-m", "django_ergo.bots.worker_chat_mcp"],
        "env": {
            "ERGO_CHAT_TOOLS_TOKEN": token,
            "DJANGO_SETTINGS_MODULE": "ergonaut.settings",
        },
    }


def write_workspace_mcp(worktree: Path, agent: str, token: str) -> list[Path]:
    """Write the MCP config files this agent auto-loads, if we know one.

    Refused while the flag is off. Does not write user-global config
    (``~/.codex``, ``~/.claude.json``, ``~/.gemini/config``): a per-worker
    token must not land there. Returns the files written.
    """
    if not enabled():
        raise ChatToolsError(_OFF)
    root = Path(worktree)
    spec = mcp_server_spec(token)
    written: list[Path] = []
    record = root / "ergo-worker-mcp.json"
    record.write_text(
        json.dumps({"mcpServers": {"ergo-chats": spec}}, indent=2) + "\n",
        encoding="utf-8",
    )
    written.append(record)
    if agent in {"claude", "claude-code"}:
        path = root / ".mcp.json"
        path.write_text(
            json.dumps({"mcpServers": {"ergo-chats": spec}}, indent=2) + "\n",
            encoding="utf-8",
        )
        written.append(path)
    elif agent == "antigravity":
        path = root / ".agents" / "mcp_config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"mcpServers": {"ergo-chats": spec}}, indent=2) + "\n",
            encoding="utf-8",
        )
        written.append(path)
    return written
