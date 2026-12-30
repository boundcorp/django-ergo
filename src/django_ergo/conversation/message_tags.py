"""Core transactional writer and precedence rules for message-level tags.

Tags live on ``MessageTag`` audit rows and are mirrored as sorted slug strings
into the GIN-indexed ``SessionMessage.tags`` array inside one locked atomic
transaction.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from django_ergo.conversation.tag_syntax import MessageTagCatalog
from django_ergo.conversation.tag_syntax import TagError

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Mapping
    from collections.abc import Sequence
    from typing import Any

    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import SessionMessage

logger = logging.getLogger(__name__)

MAX_TAGS_PER_MESSAGE = 8

SOURCES = ("decision", "agent", "lens", "user")
SOURCE_RANK = {"decision": 1, "agent": 2, "lens": 3, "user": 4}

_auto_tag_hooks: list[Callable[[SessionMessage], None]] = []


def register_message_auto_tag_hook(
    hook: Callable[[SessionMessage], None],
) -> None:
    """Register a bot-layer post-commit auto-tagger hook (idempotent)."""
    if hook not in _auto_tag_hooks:
        _auto_tag_hooks.append(hook)


def notify_message_created(message: SessionMessage) -> None:
    """Invoke registered post-commit message auto-tagger hooks safely."""
    for hook in _auto_tag_hooks:
        try:
            hook(message)
        except Exception:  # noqa: BLE001 - auto-tagging must never break callers
            logger.debug("Message auto-tag hook failed", exc_info=True)


def notify_session_tags(session: ConversationSession) -> None:
    """Tell live views that a session's message tags changed."""
    from django_ergo.settings import api_settings

    notifier = api_settings.SESSION_NOTIFIER
    if notifier is None:
        return
    try:
        notifier(str(session.pk))
    except Exception:  # noqa: BLE001 - live updates are best-effort
        logger.debug("Could not notify live views of %s", session.pk, exc_info=True)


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


def _normalize_slugs(
    raw_tags: Sequence[str],
    catalog: MessageTagCatalog | None,
    *,
    ignore_unknown: bool,
) -> list[str]:
    if not raw_tags:
        return []
    if catalog is None or not catalog:
        if ignore_unknown:
            return []
        msg = "Bot has no message_tags catalog configured"
        raise TagError(msg)
    seen: set[str] = set()
    out: list[str] = []
    for raw in raw_tags:
        try:
            slug = catalog.normalize(raw)
        except TagError:
            if ignore_unknown:
                continue
            raise
        if slug not in seen:
            seen.add(slug)
            out.append(slug)
    return out


def _maybe_upgrade_row(
    row,
    source: str,
    actor: str,
    reason: str,
    confidence: float | None,
) -> None:
    if SOURCE_RANK[source] < SOURCE_RANK[row.source]:
        return
    if SOURCE_RANK[source] > SOURCE_RANK[row.source]:
        row.source = source
        row.actor = actor
        row.reason = reason
        update_fields = ["source", "actor", "reason"]
        if confidence is not None:
            row.confidence = confidence
            update_fields.append("confidence")
        row.save(update_fields=update_fields)
        return
    update_fields: list[str] = []
    if actor and actor != row.actor:
        row.actor = actor
        update_fields.append("actor")
    if reason and reason != row.reason:
        row.reason = reason
        update_fields.append("reason")
    if confidence is not None and confidence != row.confidence:
        row.confidence = confidence
        update_fields.append("confidence")
    if update_fields:
        row.save(update_fields=update_fields)


def _removed_keys(locked: SessionMessage, source: str) -> set[str]:
    """Honor higher-precedence removals independently of actor usernames."""
    from django_ergo.conversation.models import MessageTag

    rows = MessageTag.objects.filter(
        message=locked, removed_at__isnull=False
    ).values_list("key", "removed_by")
    return {
        key
        for key, removed_by in rows
        if SOURCE_RANK.get(removed_by.partition(":")[0], 0) > SOURCE_RANK[source]
    }


def _remove_tags_locked(
    live: dict[str, Any],
    to_remove: list[str],
    *,
    source: str,
    actor: str,
) -> None:
    now = timezone.now()
    removed_by_value = f"{source}:{actor}"[:120]
    for slug in to_remove:
        row = live[slug]
        if SOURCE_RANK[row.source] > SOURCE_RANK[source]:
            msg = (
                f"Message tag {slug!r} was set by {row.source}; "
                f"{source} cannot remove it"
            )
            raise TagError(msg)
        row.removed_at = now
        row.removed_by = removed_by_value
        row.save(update_fields=["removed_at", "removed_by"])
        del live[slug]


def _apply_message_tag_changes_locked(  # noqa: PLR0913
    locked: SessionMessage,
    *,
    add_slugs: list[str],
    remove_slugs: list[str],
    replace: bool,
    source: str,
    actor: str,
    reason: str,
    confidences: Mapping[str, float] | None,
) -> list[str]:
    from django_ergo.conversation.models import MessageTag
    from django_ergo.conversation.models import SessionMessage

    add_set = set(add_slugs)
    live = {
        row.key: row
        for row in MessageTag.objects.filter(message=locked, removed_at__isnull=True)
    }

    to_remove = [slug for slug in live if replace and slug not in add_set]
    to_remove.extend(
        slug for slug in remove_slugs if slug in live and slug not in to_remove
    )
    if to_remove:
        _remove_tags_locked(live, to_remove, source=source, actor=actor)

    # A removal of a not-yet-tagged topic still records the user's intent,
    # including when an asynchronous prediction is currently in flight.
    if source == "user":
        for slug in remove_slugs:
            if slug not in live and slug not in to_remove:
                MessageTag.objects.create(
                    message=locked,
                    session_id=locked.session_id,
                    key=slug,
                    source=source,
                    removed_at=timezone.now(),
                    removed_by=f"{source}:{actor}"[:120],
                )

    blocked_keys = _removed_keys(locked, source)
    for slug in add_slugs:
        conf = confidences.get(slug) if confidences is not None else None
        existing = live.get(slug)
        if existing is not None:
            _maybe_upgrade_row(existing, source, actor, reason, conf)
            continue
        if slug in blocked_keys:
            continue
        if source == "decision" and len(live) >= MAX_TAGS_PER_MESSAGE:
            break
        live[slug] = MessageTag.objects.create(
            message=locked,
            session_id=locked.session_id,
            key=slug,
            value="",
            source=source,
            confidence=conf,
            actor=actor,
            reason=reason,
        )

    if len(live) > MAX_TAGS_PER_MESSAGE:
        msg = f"Message cannot have more than {MAX_TAGS_PER_MESSAGE} active tags"
        raise TagError(msg)

    tags = sorted(live)
    SessionMessage.objects.filter(pk=locked.pk).update(tags=tags)
    return tags


def set_message_tags(  # noqa: PLR0913 - canonical transactional writer for message tags
    message: SessionMessage,
    *,
    add: Sequence[str] = (),
    remove: Sequence[str] = (),
    replace: bool = False,
    source: str,
    actor: str = "",
    reason: str = "",
    catalog: MessageTagCatalog | None = None,
    confidences: Mapping[str, float] | None = None,
    ignore_unknown: bool = False,
) -> list[str]:
    """Atomically update ``MessageTag`` rows and ``SessionMessage.tags``.

    Precedence is ``user > lens > agent > decision``. Lower-precedence sources
    never remove or overwrite higher-precedence tags, and user tombstones are
    never re-added by async ``decision`` tagging.
    """
    if source not in SOURCES:
        msg = f"Unknown message tag source {source!r}"
        raise TagError(msg)

    add_slugs = _normalize_slugs(add, catalog, ignore_unknown=ignore_unknown)
    remove_slugs = _normalize_slugs(remove, catalog, ignore_unknown=ignore_unknown)
    if replace and source == "user" and catalog:
        remove_slugs = [slug for slug in catalog.slugs() if slug not in add_slugs]

    from django_ergo.conversation.models import SessionMessage

    actor_clean = str(actor or "")[:120]
    reason_clean = str(reason or "")[:300]

    with transaction.atomic():
        locked = SessionMessage.objects.select_for_update().get(pk=message.pk)
        if not is_conversational_message(locked):
            msg = "Only conversational messages can carry message tags"
            raise TagError(msg)
        tags = _apply_message_tag_changes_locked(
            locked,
            add_slugs=add_slugs,
            remove_slugs=remove_slugs,
            replace=replace,
            source=source,
            actor=actor_clean,
            reason=reason_clean,
            confidences=confidences,
        )
        session = locked.session

    message.tags = tags
    transaction.on_commit(lambda: notify_session_tags(session))
    return tags


update_message_tags = set_message_tags


def active_message_tag_entries(message: SessionMessage) -> list[dict]:
    """Structured active ``MessageTag`` entries for API responses."""
    from django_ergo.conversation.models import MessageTag

    rows = MessageTag.objects.filter(message=message, removed_at__isnull=True).order_by(
        "key", "value"
    )
    return [
        {
            "key": row.key,
            "value": row.value,
            "tag": row.key,
            "source": row.source,
            "confidence": row.confidence,
            "actor": row.actor,
            "reason": row.reason,
            "created_at": row.created_at,
        }
        for row in rows
    ]
