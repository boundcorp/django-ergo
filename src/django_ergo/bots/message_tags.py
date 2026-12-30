"""Bot-layer canonical message tagging, post-commit auto-tagging, and recall helpers."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from typing import Any

from django.db import connections
from django.db import transaction

from django_ergo.conversation.message_tags import MAX_TAGS_PER_MESSAGE
from django_ergo.conversation.message_tags import SOURCE_RANK
from django_ergo.conversation.message_tags import SOURCES
from django_ergo.conversation.message_tags import active_message_tag_entries
from django_ergo.conversation.message_tags import notify_session_tags
from django_ergo.conversation.message_tags import register_message_auto_tag_hook
from django_ergo.conversation.message_tags import set_message_tags
from django_ergo.conversation.message_tags import update_message_tags
from django_ergo.conversation.tag_syntax import MessageTagCatalog
from django_ergo.conversation.tag_syntax import TagError
from django_ergo.decisions.message_tagger import (
    DEFAULT_MESSAGE_TAG_CONFIDENCE_THRESHOLD,
)
from django_ergo.decisions.message_tagger import MAX_CONTEXT_TURNS
from django_ergo.decisions.message_tagger import classify_message_tags

if TYPE_CHECKING:
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import SessionMessage

logger = logging.getLogger(__name__)
_message_tag_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ergo-msg-tag")

AUTO_MESSAGE_TAG_ACTOR = "decisions:message_auto_tagger"

__all__ = [
    "AUTO_MESSAGE_TAG_ACTOR",
    "MAX_TAGS_PER_MESSAGE",
    "SOURCES",
    "SOURCE_RANK",
    "TagError",
    "active_message_tag_entries",
    "auto_tag_message",
    "is_conversational_message",
    "message_tag_catalog_for",
    "notify_session_tags",
    "schedule_auto_tag_message",
    "set_message_tags",
    "update_message_tags",
]


def message_tag_catalog_for(bot: Any) -> MessageTagCatalog:
    """Effective closed ``MessageTagCatalog`` for ``bot`` (or empty catalog)."""
    if bot is None:
        return MessageTagCatalog()
    catalog = getattr(getattr(bot, "definition", None), "message_tags", None)
    if isinstance(catalog, MessageTagCatalog) and catalog:
        return catalog
    registry = getattr(bot, "registry", None)
    reg_catalog = getattr(registry, "message_tags", None) if registry else None
    return (
        reg_catalog
        if isinstance(reg_catalog, MessageTagCatalog)
        else MessageTagCatalog()
    )


def resolve_bot_for_session(
    session: ConversationSession,
    *,
    bot: Any = None,
) -> Any:
    if bot is not None and getattr(bot, "name", "") == getattr(session, "bot_name", ""):
        return bot
    bot_name = str(getattr(session, "bot_name", "") or "")
    if not bot_name:
        return bot
    from django_ergo.bots import messaging
    from django_ergo.bots import webhooks

    found = messaging.KNOWN_BOTS.get(bot_name)
    if found is not None:
        return found
    registry = webhooks.get_registry()
    if registry is not None and bot_name in registry:
        return registry.get(bot_name)
    return bot


def _message_text(message: SessionMessage) -> str:
    prefetched = getattr(message, "_prefetched_objects_cache", None) or {}
    blocks = (
        list(prefetched["content_blocks"])
        if "content_blocks" in prefetched
        else list(message.content_blocks.order_by("sequence"))
    )
    chunks = [
        block.text.strip()
        for block in blocks
        if block.block_type == "text" and block.text and block.text.strip()
    ]
    return "\n".join(chunks)


def is_conversational_message(message: SessionMessage) -> bool:
    """True only for human turns and final assistant replies (never tool/plumbing)."""
    author = getattr(message, "author", None) or {}
    provenance = getattr(message, "provenance", None) or {}
    is_non_chat = (
        message.role not in ("user", "assistant")
        or author.get("kind") == "system"
        or provenance.get("kind") == "event"
        or provenance.get("delivery_mode") == "record"
    )
    if is_non_chat:
        return False
    blocks = list(message.content_blocks.order_by("sequence"))
    if not blocks or any(b.block_type in ("tool_use", "tool_result") for b in blocks):
        return False
    text = " ".join(
        b.text.strip()
        for b in blocks
        if b.block_type == "text" and b.text and b.text.strip()
    )
    return bool(text) and not (message.role == "user" and text.startswith("[Resume] "))


def recent_conversational_turns(
    session: ConversationSession,
    *,
    before_sequence: int | None = None,
    limit: int = MAX_CONTEXT_TURNS,
) -> list[tuple[str, str]]:
    """Last ``limit`` conversational (user/assistant) turns before ``before_sequence``."""
    qs = session.messages.prefetch_related("content_blocks").order_by("-sequence")
    if before_sequence is not None:
        qs = qs.filter(sequence__lt=before_sequence)
    turns: list[tuple[str, str]] = []
    # Scan a bounded window so long tool runs don't prevent finding 2-3 prior turns.
    for row in qs[: max(limit * 8, 24)]:
        if not is_conversational_message(row):
            continue
        text = _message_text(row)
        if text:
            turns.append((row.role, text))
            if len(turns) >= limit:
                break
    turns.reverse()
    return turns


def _resolve_auto_tag_context(
    message: SessionMessage,
    *,
    bot: Any,
    catalog: MessageTagCatalog | None,
) -> tuple[MessageTagCatalog, str] | None:
    session = message.session
    if not getattr(session, "message_tagging_enabled", True):
        return None
    resolved_bot = resolve_bot_for_session(session, bot=bot)
    effective_catalog = (
        catalog if catalog is not None else message_tag_catalog_for(resolved_bot)
    )
    if not effective_catalog or not is_conversational_message(message):
        return None
    text = _message_text(message)
    return (effective_catalog, text) if text else None


def auto_tag_message(  # noqa: PLR0913
    message: SessionMessage,
    *,
    bot: Any = None,
    catalog: MessageTagCatalog | None = None,
    client: Any = None,
    actor: str = AUTO_MESSAGE_TAG_ACTOR,
    reason: str = "auto-tagged via Decisions API",
    confidence_threshold: float = DEFAULT_MESSAGE_TAG_CONFIDENCE_THRESHOLD,
    persist: bool = True,
    replay_cache: Any = None,
    timeout_seconds: float | None = None,
) -> list[str]:
    """Classify and stamp ``message`` with closed-catalog tags (``source='decision'``)."""
    resolved = _resolve_auto_tag_context(message, bot=bot, catalog=catalog)
    if resolved is None:
        return []
    effective_catalog, text = resolved
    session = message.session
    recent = recent_conversational_turns(session, before_sequence=message.sequence)
    try:
        prediction = classify_message_tags(
            text,
            catalog=effective_catalog,
            role=message.role,
            recent_turns=recent,
            client=client,
            user=getattr(session, "user", None),
            confidence_threshold=confidence_threshold,
            max_tags=MAX_TAGS_PER_MESSAGE,
            persist=persist,
            replay_cache=replay_cache,
            timeout_seconds=timeout_seconds,
            metadata={
                "bot": getattr(session, "bot_name", ""),
                "session_id": str(getattr(session, "pk", "")),
                "message_id": str(getattr(message, "pk", "")),
                "sequence": message.sequence,
            },
        )
        if prediction.used_fallback or not prediction.tags:
            return []
        return set_message_tags(
            message,
            add=list(prediction.tags),
            source="decision",
            actor=actor,
            reason=reason,
            catalog=effective_catalog,
            confidences=prediction.confidences,
            ignore_unknown=True,
        )
    except Exception:  # noqa: BLE001 - auto-tagging must never break callers
        logger.warning(
            "auto_tag_message failed for message %s",
            getattr(message, "pk", ""),
            exc_info=True,
        )
        return []


def _run_message_tag_background(message_pk: Any, bot: Any = None) -> None:
    try:
        from django_ergo.conversation.models import SessionMessage

        message = (
            SessionMessage.objects.select_related("session", "session__user")
            .prefetch_related("content_blocks")
            .get(pk=message_pk)
        )
        auto_tag_message(message, bot=bot)
    except Exception:  # noqa: BLE001 - background auto-tagging never breaks turns
        logger.debug(
            "Background message auto-tagging failed for %s",
            message_pk,
            exc_info=True,
        )
    finally:
        connections.close_all()


def schedule_auto_tag_message(
    message: SessionMessage,
    *,
    bot: Any = None,
    sync: bool = False,
) -> bool:
    """Schedule post-commit async auto-tagging for one conversational message."""
    session = getattr(message, "session", None)
    if session is None or not getattr(session, "message_tagging_enabled", True):
        return False
    resolved_bot = resolve_bot_for_session(session, bot=bot)
    catalog = message_tag_catalog_for(resolved_bot)
    if not catalog or not is_conversational_message(message):
        return False

    from django_ergo.decisions.client import resolve_decisions_api_key

    if not resolve_decisions_api_key():
        return False

    def _enqueue() -> None:
        if sync:
            _run_message_tag_background(message.pk, resolved_bot)
            return
        try:
            _message_tag_pool.submit(
                _run_message_tag_background, message.pk, resolved_bot
            )
        except Exception:  # noqa: BLE001 - thread pool failure never breaks turns
            logger.debug(
                "Could not schedule message auto-tagger for %s",
                message.pk,
                exc_info=True,
            )

    transaction.on_commit(_enqueue)
    return True


def _hook_on_message(message: SessionMessage) -> None:
    schedule_auto_tag_message(message)


def install_auto_tag_hook() -> None:
    register_message_auto_tag_hook(_hook_on_message)
