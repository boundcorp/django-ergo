"""Open key-value thread tagging, validation, transactional updates, and filtering.

Tags live on ``ThreadTag`` rows (source of truth + removal history) and are
mirrored as sorted ``"key:value"`` / bare ``"key"`` strings into the GIN-indexed
``ConversationSession.tags`` array. Only ``set_tags`` (aliased ``update_tags``)
mutates either, inside one transaction without touching ``updated_at``.

Tags are open key-value by default. Optional ``tags:`` blocks in ``bot.yaml``
(and ``ergonaut.yaml``) provide autocomplete hints (keys, values, descriptions,
``exclusive`` single-value keys) and only enforce closed choices when
``strict: true`` is explicitly configured.
"""

from __future__ import annotations

import logging
import operator
import re
import unicodedata
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from dataclasses import field
from functools import reduce
from typing import TYPE_CHECKING
from typing import Any

from django.db import close_old_connections
from django.db import transaction
from django.db.models import BooleanField
from django.db.models import Exists
from django.db.models import OuterRef
from django.db.models import Q
from django.db.models import Subquery
from django.db.models.expressions import RawSQL
from django.utils import timezone

if TYPE_CHECKING:
    from collections.abc import Collection
    from collections.abc import Iterable
    from collections.abc import Sequence

    from django.db.models import QuerySet

    from django_ergo.conversation.models import ConversationSession

logger = logging.getLogger(__name__)
_auto_tag_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ergo-auto-tag")

KEY_PATTERN = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,63}\Z")
KEY_MAX = 64
VALUE_MAX = 128
MAX_TAGS_PER_THREAD = 32
MAX_BACKFILL_DETAILS = 500

SOURCES = ("derived", "agent", "user")
SOURCE_RANK = {"derived": 1, "agent": 2, "user": 3}

HINTS_KEYS = {"strict", "keys"}
KEY_HINT_KEYS = {"description", "exclusive", "open", "values"}


class TagError(ValueError):
    """Raised when a tag, tag hint config, write rule, or filter is invalid."""


@dataclass(frozen=True)
class TagValueHint:
    value: str
    description: str = ""


@dataclass(frozen=True)
class TagKeyHint:
    key: str
    description: str = ""
    exclusive: bool = False
    open: bool | None = None
    values: tuple[TagValueHint, ...] = ()

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "description": self.description,
            "exclusive": self.exclusive,
            "open": self.open,
            "values": [
                {"value": item.value, "description": item.description}
                for item in self.values
            ],
        }


@dataclass(frozen=True)
class TagHints:
    """Optional autocomplete (and opt-in strict) metadata from config."""

    strict: bool = False
    keys: tuple[TagKeyHint, ...] = ()

    def key(self, name: str) -> TagKeyHint | None:
        return next((item for item in self.keys if item.key == name), None)

    def to_dict(self) -> dict:
        return {
            "strict": self.strict,
            "keys": [item.to_dict() for item in self.keys],
        }


@dataclass(frozen=True)
class TagAtom:
    key: str
    value: str
    wildcard: bool
    negated: bool


@dataclass(frozen=True)
class TagFilterClause:
    atoms: tuple[TagAtom, ...]


def validate_key(key: str) -> str:
    """Validate a tag key against ``\\A[a-z0-9][a-z0-9._-]{0,63}\\Z``."""
    if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
        msg = f"Invalid tag key {key!r}: must match ^[a-z0-9][a-z0-9._-]{{0,63}}$"
        raise TagError(msg)
    return key


def validate_value(value: str) -> str:
    """Validate and normalize a tag value string."""
    if not isinstance(value, str):
        msg = f"Invalid tag value {value!r}: must be a string"
        raise TagError(msg)
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) > VALUE_MAX:
        msg = f"Tag value {cleaned!r} exceeds maximum length of {VALUE_MAX} characters"
        raise TagError(msg)
    for char in cleaned:
        if (
            char.isspace()
            or char in (",", "*")
            or unicodedata.category(char).startswith("C")
        ):
            msg = (
                f"Invalid tag value {value!r}: whitespace, commas, '*', and "
                "control characters are not allowed"
            )
            raise TagError(msg)
    return cleaned


def parse_tag(raw: str) -> tuple[str, str]:
    """Parse ``'key:value'`` or bare ``'key'`` into validated ``(key, value)``."""
    if not isinstance(raw, str):
        msg = f"Tag {raw!r} must be a string"
        raise TagError(msg)
    text = raw.strip()
    if not text:
        msg = "Tag cannot be empty"
        raise TagError(msg)
    if ":" in text:
        key_part, _, value_part = text.partition(":")
        key = validate_key(key_part)
        value = validate_value(value_part)
        if not value:
            msg = f"Tag {raw!r} has an empty value after ':'; omit ':' for a bare tag"
            raise TagError(msg)
        return key, value
    return validate_key(text), ""


def format_tag(key: str, value: str = "") -> str:
    """Format a validated ``(key, value)`` pair for storage and display."""
    return f"{key}:{value}" if value else key


def slugify_tag_value(raw: str) -> str:
    """Normalize an arbitrary string (e.g. repo name) into a clean tag value."""
    if not isinstance(raw, str):
        return ""
    lowered = raw.strip().lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", lowered).strip(".-_")
    if len(slug) > VALUE_MAX:
        slug = slug[:VALUE_MAX].rstrip(".-_")
    if not slug:
        return ""
    return validate_value(slug)


def parse_tag_hints(raw) -> TagHints:
    """Parse an optional ``tags:`` mapping from ``bot.yaml`` or ``ergonaut.yaml``."""
    if raw is None:
        return TagHints()
    if not isinstance(raw, dict):
        msg = "tags must be a mapping"
        raise TagError(msg)
    unknown = set(raw) - HINTS_KEYS
    if unknown:
        msg = f"Unknown tags keys: {', '.join(sorted(map(str, unknown)))}"
        raise TagError(msg)
    strict = raw.get("strict", False)
    if not isinstance(strict, bool):
        msg = "tags.strict must be true or false"
        raise TagError(msg)
    keys = _parse_key_hints(raw.get("keys"))
    return TagHints(strict=strict, keys=keys)


def _parse_key_hints(raw) -> tuple[TagKeyHint, ...]:
    if raw is None:
        return ()
    if isinstance(raw, list):
        items = [(item, {}) for item in raw]
    elif isinstance(raw, dict):
        items = list(raw.items())
    else:
        msg = "tags.keys must be a mapping or list of key names"
        raise TagError(msg)
    seen: set[str] = set()
    out: list[TagKeyHint] = []
    for raw_key, body in items:
        key = validate_key(str(raw_key))
        if key in seen:
            msg = f"tags.keys repeats {key!r}"
            raise TagError(msg)
        seen.add(key)
        out.append(_parse_one_key_hint(key, body))
    return tuple(out)


def _parse_one_key_hint(key: str, body) -> TagKeyHint:
    if body is None:
        return TagKeyHint(key=key)
    if isinstance(body, list):
        return TagKeyHint(key=key, values=_parse_value_hints(body, f"tags.keys.{key}"))
    if not isinstance(body, dict):
        msg = f"tags.keys.{key} must be a mapping or list"
        raise TagError(msg)
    unknown = set(body) - KEY_HINT_KEYS
    if unknown:
        msg = f"Unknown tags.keys.{key} keys: {', '.join(sorted(map(str, unknown)))}"
        raise TagError(msg)
    exclusive = body.get("exclusive", False)
    if not isinstance(exclusive, bool):
        msg = f"tags.keys.{key}.exclusive must be true or false"
        raise TagError(msg)
    open_flag = body.get("open")
    if open_flag is not None and not isinstance(open_flag, bool):
        msg = f"tags.keys.{key}.open must be true or false"
        raise TagError(msg)
    description = str(body.get("description") or "")
    values_raw = body.get("values")
    values = (
        _parse_value_hints(values_raw, f"tags.keys.{key}.values")
        if values_raw is not None
        else ()
    )
    return TagKeyHint(
        key=key,
        description=description,
        exclusive=exclusive,
        open=open_flag,
        values=values,
    )


def _parse_value_hints(raw, where: str) -> tuple[TagValueHint, ...]:
    if isinstance(raw, list):
        pairs = [(item, "") for item in raw]
    elif isinstance(raw, dict):
        pairs = list(raw.items())
    else:
        msg = f"{where} must be a list or mapping"
        raise TagError(msg)
    seen: set[str] = set()
    out: list[TagValueHint] = []
    for raw_value, desc in pairs:
        if raw_value is None or not isinstance(raw_value, str | int | float):
            msg = f"{where} value {raw_value!r} must be a string"
            raise TagError(msg)
        value = validate_value(str(raw_value))
        if not value:
            msg = f"{where} cannot contain an empty value"
            raise TagError(msg)
        if value in seen:
            msg = f"{where} repeats {value!r}"
            raise TagError(msg)
        seen.add(value)
        out.append(TagValueHint(value=value, description=str(desc or "")))
    return tuple(out)


def merge_tag_hints(base: TagHints, overlay: TagHints) -> TagHints:
    """Merge deployment-level hints with bot-level hints (bot wins per key)."""
    by_key = {item.key: item for item in base.keys}
    ordered: list[str] = [item.key for item in base.keys]
    for item in overlay.keys:
        if item.key not in by_key:
            ordered.append(item.key)
        by_key[item.key] = item
    return TagHints(
        strict=overlay.strict if overlay.strict else base.strict,
        keys=tuple(by_key[name] for name in ordered),
    )


def tag_hints_for(bot) -> TagHints:
    """Effective tag hints for a bot (registry hints merged with bot.yaml)."""
    registry = getattr(bot, "registry", None)
    base = getattr(registry, "tag_hints", None) if registry is not None else None
    if not isinstance(base, TagHints):
        base = TagHints()
    overlay = getattr(getattr(bot, "definition", None), "tags", None)
    if not isinstance(overlay, TagHints):
        return base
    return merge_tag_hints(base, overlay)


def _validate_against_hints(key: str, value: str, hints: TagHints | None) -> None:
    if hints is None or not hints.strict:
        return
    key_hint = hints.key(key)
    if key_hint is None:
        msg = f"Tag key {key!r} is not configured in strict tag mode"
        raise TagError(msg)
    if key_hint.open is True:
        return
    if key_hint.values:
        allowed = {item.value for item in key_hint.values}
        if value not in allowed:
            msg = f"Tag value {value!r} is not allowed for {key!r} in strict mode"
            raise TagError(msg)
    elif value:
        msg = f"Tag {key!r} only allows bare tags in strict mode"
        raise TagError(msg)


def _dedupe_pairs(raw_tags: Sequence[str]) -> list[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str]] = []
    for item in raw_tags:
        pair = parse_tag(item)
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def _apply_tag_changes_locked(  # noqa: PLR0913 - shares locked transaction body
    locked: ConversationSession,
    *,
    add_pairs: list[tuple[str, str]],
    remove_pairs: list[tuple[str, str]],
    replace: bool,
    source: str,
    actor: str,
    reason: str,
    excl: set[str],
) -> list[str]:
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import ThreadTag

    now = timezone.now()
    add_set = set(add_pairs)
    live = {
        (row.key, row.value): row
        for row in ThreadTag.objects.filter(session=locked, removed_at__isnull=True)
    }
    to_remove: list[tuple[str, str]] = []
    if replace:
        to_remove.extend(pair for pair in live if pair not in add_set)
    for pair in remove_pairs:
        if pair in live and pair not in to_remove:
            to_remove.append(pair)

    for pair in to_remove:
        row = live[pair]
        if SOURCE_RANK[row.source] > SOURCE_RANK[source]:
            msg = (
                f"Tag {format_tag(*pair)!r} was set by {row.source}; "
                f"{source} cannot remove it"
            )
            raise TagError(msg)
        row.removed_at = now
        row.removed_by = actor
        row.save(update_fields=["removed_at", "removed_by"])
        del live[pair]

    for key, value in add_pairs:
        existing = live.get((key, value))
        if existing is not None:
            _maybe_upgrade_row(existing, source, actor, reason)
            continue
        if key in excl:
            _remove_exclusive_key(live, key, source, actor, now)
        live[(key, value)] = ThreadTag.objects.create(
            session=locked,
            key=key,
            value=value,
            source=source,
            actor=actor,
            reason=reason,
        )

    if len(live) > MAX_TAGS_PER_THREAD:
        msg = f"Thread cannot have more than {MAX_TAGS_PER_THREAD} active tags"
        raise TagError(msg)

    tags = sorted(format_tag(k, v) for k, v in live)
    ConversationSession.objects.filter(pk=locked.pk).update(tags=tags)
    return tags


def set_tags(  # noqa: PLR0913 - canonical transactional writer for all tag mutations
    session: ConversationSession,
    *,
    add: Sequence[str] = (),
    remove: Sequence[str] = (),
    replace: bool = False,
    source: str,
    actor: str = "",
    reason: str = "",
    hints: TagHints | None = None,
    exclusive_keys: Collection[str] = (),
) -> list[str]:
    """Atomically update ``ThreadTag`` rows and ``ConversationSession.tags``.

    Precedence is ``user > agent > derived``. A lower-precedence source cannot
    remove or overwrite an active higher-precedence tag. Does not modify
    ``ConversationSession.updated_at``.
    """
    if source not in SOURCES:
        msg = f"Unknown tag source {source!r}"
        raise TagError(msg)

    add_pairs = _dedupe_pairs(add)
    remove_pairs = _dedupe_pairs(remove)
    for key, value in add_pairs:
        _validate_against_hints(key, value, hints)

    excl = set(exclusive_keys)
    if hints is not None:
        excl.update(item.key for item in hints.keys if item.exclusive)

    from django_ergo.bots.todos import notify_session
    from django_ergo.conversation.models import ConversationSession

    actor_clean = str(actor or "")[:120]
    reason_clean = str(reason or "")[:300]

    with transaction.atomic():
        locked = ConversationSession.objects.select_for_update().get(pk=session.pk)
        tags = _apply_tag_changes_locked(
            locked,
            add_pairs=add_pairs,
            remove_pairs=remove_pairs,
            replace=replace,
            source=source,
            actor=actor_clean,
            reason=reason_clean,
            excl=excl,
        )

    session.tags = tags
    notify_session(session)
    return tags


update_tags = set_tags


def _maybe_upgrade_row(row, source: str, actor: str, reason: str) -> None:
    if SOURCE_RANK[source] < SOURCE_RANK[row.source]:
        return
    if SOURCE_RANK[source] > SOURCE_RANK[row.source]:
        row.source = source
        row.actor = actor
        row.reason = reason
        row.save(update_fields=["source", "actor", "reason"])
        return
    update_fields: list[str] = []
    if actor and actor != row.actor:
        row.actor = actor
        update_fields.append("actor")
    if reason and reason != row.reason:
        row.reason = reason
        update_fields.append("reason")
    if update_fields:
        row.save(update_fields=update_fields)


def _remove_exclusive_key(live, key: str, source: str, actor: str, now) -> None:
    for pair in [p for p in live if p[0] == key]:
        row = live[pair]
        if SOURCE_RANK[row.source] > SOURCE_RANK[source]:
            msg = (
                f"Tag {format_tag(*pair)!r} was set by {row.source}; "
                f"{source} cannot replace it"
            )
            raise TagError(msg)
        row.removed_at = now
        row.removed_by = actor
        row.save(update_fields=["removed_at", "removed_by"])
        del live[pair]


def derive_project_tag(
    session: ConversationSession,
    project_name: str,
    *,
    actor: str = "orca",
    reason: str = "derived from worker project",
    hints: TagHints | None = None,
) -> list[str]:
    """Stamp ``project:<slug>`` with ``source='derived'`` unless user/agent set one.

    If ``user`` or ``agent`` already holds any active ``project`` tag on this
    session, leaves all ``project`` tags untouched. Otherwise replaces any
    stale ``derived`` ``project`` tag with ``project:<slug>``.
    """
    slug = slugify_tag_value(project_name)
    if not slug:
        return list(getattr(session, "tags", None) or [])

    _validate_against_hints("project", slug, hints)

    from django_ergo.bots.todos import notify_session
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import ThreadTag

    excl = {"project"}
    if hints is not None:
        excl.update(item.key for item in hints.keys if item.exclusive)

    changed = False
    with transaction.atomic():
        locked = ConversationSession.objects.select_for_update().get(pk=session.pk)
        active_project = list(
            ThreadTag.objects.filter(
                session=locked, key="project", removed_at__isnull=True
            )
        )
        if any(row.source in ("user", "agent") for row in active_project) or (
            len(active_project) == 1 and active_project[0].value == slug
        ):
            tags = list(locked.tags or [])
        else:
            tags = _apply_tag_changes_locked(
                locked,
                add_pairs=[("project", slug)],
                remove_pairs=[],
                replace=False,
                source="derived",
                actor=str(actor or "")[:120],
                reason=str(reason or "")[:300],
                excl=excl,
            )
            changed = True

    session.tags = tags
    if changed:
        notify_session(session)
    return tags


def active_tag_entries(session: ConversationSession) -> list[dict]:
    """Structured active tag entries for API responses."""
    from django_ergo.conversation.models import ThreadTag

    rows = ThreadTag.objects.filter(session=session, removed_at__isnull=True).order_by(
        "key", "value"
    )
    return [
        {
            "key": row.key,
            "value": row.value,
            "tag": format_tag(row.key, row.value),
            "source": row.source,
            "actor": row.actor,
            "reason": row.reason,
            "created_at": row.created_at,
        }
        for row in rows
    ]


def parse_tag_atom(raw: str) -> TagAtom:
    """Parse one filter atom (``key:value``, ``key``, ``key:*``, or ``-...``)."""
    if not isinstance(raw, str):
        msg = f"Tag filter {raw!r} must be a string"
        raise TagError(msg)
    text = raw.strip()
    if not text:
        msg = "Tag filter atom cannot be empty"
        raise TagError(msg)
    negated = False
    if text.startswith("-"):
        negated = True
        text = text[1:]
    if not text:
        msg = f"Malformed tag filter {raw!r}"
        raise TagError(msg)
    if ":" in text:
        key_part, _, val_part = text.partition(":")
        key = validate_key(key_part)
        if val_part == "*":
            return TagAtom(key=key, value="", wildcard=True, negated=negated)
        if not val_part:
            msg = f"Malformed tag filter {raw!r}: empty value after ':'"
            raise TagError(msg)
        value = validate_value(val_part)
        return TagAtom(key=key, value=value, wildcard=False, negated=negated)
    key = validate_key(text)
    return TagAtom(key=key, value="", wildcard=False, negated=negated)


def parse_tag_filter(term: str) -> TagFilterClause:
    """Parse one filter term; comma-separated atoms are ORed."""
    if not isinstance(term, str):
        msg = f"Tag filter {term!r} must be a string"
        raise TagError(msg)
    stripped = term.strip()
    if not stripped:
        msg = "Tag filter cannot be empty"
        raise TagError(msg)
    parts = stripped.split(",")
    if any(not part.strip() for part in parts):
        msg = f"Malformed tag filter {term!r}: empty clause around ','"
        raise TagError(msg)
    atoms = tuple(parse_tag_atom(part) for part in parts)
    return TagFilterClause(atoms=atoms)


def parse_tag_filters(tags: str | Sequence[str] | None) -> list[TagFilterClause]:
    """Normalize a string or sequence of filter terms into parsed clauses."""
    if tags is None or tags in ("", []):
        return []
    terms = [tags] if isinstance(tags, str) else list(tags)
    return [parse_tag_filter(term) for term in terms]


def _atom_q(atom: TagAtom) -> Q:
    if atom.wildcard:
        base = Q(
            RawSQL(
                "EXISTS (SELECT 1 FROM unnest(tags) AS _tag "
                "WHERE split_part(_tag, ':', 1) = %s)",
                [atom.key],
                output_field=BooleanField(),
            )
        )
    else:
        base = Q(tags__contains=[format_tag(atom.key, atom.value)])
    return ~base if atom.negated else base


def _clause_q(clause: TagFilterClause) -> Q:
    positive_exact = [
        format_tag(atom.key, atom.value)
        for atom in clause.atoms
        if not atom.negated and not atom.wildcard
    ]
    parts: list[Q] = []
    if len(positive_exact) == 1:
        parts.append(Q(tags__contains=positive_exact))
    elif len(positive_exact) > 1:
        parts.append(Q(tags__overlap=positive_exact))
    parts.extend(
        _atom_q(atom) for atom in clause.atoms if atom.negated or atom.wildcard
    )
    return reduce(operator.or_, parts)


def filter_sessions(qs: QuerySet, tags: str | Sequence[str] | None = None) -> QuerySet:
    """Filter a ``ConversationSession`` queryset using the tag filter grammar.

    Repeated terms are ANDed. Within one term, commas OR individually evaluated
    atoms together (each atom applies its own ``-`` negation before ORing).
    """
    clauses = parse_tag_filters(tags)
    for clause in clauses:
        qs = qs.filter(_clause_q(clause))
    return qs


# -- Decisions-backed thread auto-tagging --------------------------------------


@dataclass(frozen=True)
class AutoTagBackfillResult:
    """Summary returned by :func:`backfill_auto_tags`."""

    scanned: int = 0
    eligible: int = 0
    tagged_sessions: int = 0
    tags_added: int = 0
    skipped_already_tagged: int = 0
    skipped_empty: int = 0
    skipped_private: int = 0
    failed_or_fallback: int = 0
    dry_run: bool = False
    applied: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "eligible": self.eligible,
            "tagged_sessions": self.tagged_sessions,
            "tags_added": self.tags_added,
            "skipped_already_tagged": self.skipped_already_tagged,
            "skipped_empty": self.skipped_empty,
            "skipped_private": self.skipped_private,
            "failed_or_fallback": self.failed_or_fallback,
            "dry_run": self.dry_run,
            "applied": dict(self.applied),
        }


AUTO_TAG_ACTOR = "decisions:thread_auto_tagger"


def is_workerless_auto_tag_eligible(session: ConversationSession) -> bool:
    from django_ergo.conversation.models import ThreadTag

    return (
        not session.workers.exists()
        and not ThreadTag.objects.filter(
            session=session, removed_at__isnull=True, source="derived"
        )
        .exclude(actor=AUTO_TAG_ACTOR)
        .exists()
    )


def _is_privacy_restricted(session: ConversationSession, bot: Any = None) -> bool:
    from django_ergo.bots import pools

    if pools.session_origin(session) or pools.current_origin():
        return True
    if bot is not None and getattr(bot, "providers", None) is not None:
        return bool(pools.privacy_for(bot, session).names)
    return False


def _active_tag_keys(session: ConversationSession) -> set[str]:
    prefetched = getattr(session, "_active_thread_tags", None)
    if prefetched is not None:
        return {row.key for row in prefetched}
    from django_ergo.conversation.models import ThreadTag

    return set(
        ThreadTag.objects.filter(session=session, removed_at__isnull=True).values_list(
            "key", flat=True
        )
    )


def _session_messages_for_tagging(
    session: ConversationSession, max_messages: int
) -> list[Any]:
    cache = getattr(session, "_prefetched_objects_cache", None) or {}
    if "messages" in cache:
        msgs = sorted(cache["messages"], key=lambda m: m.sequence)
        return msgs[:max_messages]
    return list(
        session.messages.prefetch_related("content_blocks").order_by("sequence")[
            :max_messages
        ]
    )


def build_session_tag_text(
    session: ConversationSession,
    *,
    initial_message: str = "",
    assistant_reply: str = "",
    max_messages: int = 6,
    max_chars: int = 4000,
) -> str:
    """Render concise session metadata + opening transcript for auto-tagging."""
    parts: list[str] = []
    if getattr(session, "bot_name", ""):
        parts.append(f"Bot: {session.bot_name}")
    meta = getattr(session, "metadata", None) or {}
    title = (getattr(session, "user_title", None) or meta.get("title") or "").strip()
    if title:
        parts.append(f"Title: {title}")

    transcript_lines: list[str] = []
    for msg in _session_messages_for_tagging(session, max_messages):
        text_chunks = [
            block.text.strip()
            for block in msg.content_blocks.all()
            if block.block_type == "text" and block.text and block.text.strip()
        ]
        if text_chunks:
            transcript_lines.append(f"{msg.role}: {' '.join(text_chunks)}")
    if not transcript_lines:
        if initial_message.strip():
            transcript_lines.append(f"user: {initial_message.strip()}")
        if assistant_reply.strip():
            transcript_lines.append(f"assistant: {assistant_reply.strip()}")
    if not title and not transcript_lines:
        return ""
    parts.extend(transcript_lines)
    combined = "\n".join(parts).strip()
    return combined[:max_chars]


def _lookup_bot_in_registry(hints_by_bot: Any, bot_name: str | None) -> Any:
    """Look up ``bot_name`` in a mapping or ``BotRegistry`` without ``KeyError``."""
    if hints_by_bot is None or not bot_name:
        return None
    if isinstance(hints_by_bot, Mapping):
        return hints_by_bot.get(bot_name)
    bots = getattr(hints_by_bot, "bots", None)
    if isinstance(bots, Mapping):
        return bots.get(bot_name)
    getter = getattr(hints_by_bot, "get", None)
    if callable(getter):
        try:
            return getter(bot_name)
        except KeyError:
            return None
    return None


def _resolve_session_hints(
    session: ConversationSession,
    *,
    bot: Any = None,
    hints: TagHints | None = None,
    hints_by_bot: Mapping[str, TagHints] | Any = None,
) -> TagHints:
    if hints is not None:
        return hints
    bot_name = str(getattr(session, "bot_name", "") or "")
    if bot is not None and getattr(bot, "name", "") == bot_name:
        return tag_hints_for(bot)
    if hints_by_bot is not None and bot_name:
        found = _lookup_bot_in_registry(hints_by_bot, bot_name)
        if isinstance(found, TagHints):
            return found
        if found is not None:
            return tag_hints_for(found)
        if not isinstance(hints_by_bot, Mapping):
            reg_hints = getattr(hints_by_bot, "tag_hints", None)
            if isinstance(reg_hints, TagHints):
                return reg_hints
    return tag_hints_for(bot) if bot is not None else TagHints()


def _apply_predicted_tags(  # noqa: PLR0913
    session: ConversationSession,
    predicted_tags: Sequence[str],
    *,
    missing_keys: Collection[str],
    hints: TagHints,
    actor: str,
    reason: str,
) -> list[str]:
    from django_ergo.bots.todos import notify_session
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import ThreadTag

    if not predicted_tags:
        return []
    try:
        with transaction.atomic():
            locked = ConversationSession.objects.select_for_update().get(pk=session.pk)
            if not is_workerless_auto_tag_eligible(locked):
                return []
            live = list(
                ThreadTag.objects.filter(session=locked, removed_at__isnull=True)
            )
            remaining = set(missing_keys) - {row.key for row in live}
            pairs = []
            for tag in predicted_tags:
                key, value = parse_tag(tag)
                if key in remaining:
                    _validate_against_hints(key, value, hints)
                    pairs.append((key, value))
                    remaining.remove(key)
            if not pairs:
                return []
            if len(live) + len(pairs) > MAX_TAGS_PER_THREAD:
                return []
            ThreadTag.objects.bulk_create(
                [
                    ThreadTag(
                        session=locked,
                        key=key,
                        value=value,
                        source="derived",
                        actor=str(actor or "")[:120],
                        reason=str(reason or "")[:300],
                    )
                    for key, value in pairs
                ]
            )
            tags = sorted(
                [format_tag(row.key, row.value) for row in live]
                + [format_tag(key, value) for key, value in pairs]
            )
            ConversationSession.objects.filter(pk=locked.pk).update(tags=tags)
            session.tags = tags
            transaction.on_commit(lambda: notify_session(session))
            return [format_tag(key, value) for key, value in pairs]
    except TagError:
        logger.debug(
            "Skipped invalid auto-tags for session %s", session.pk, exc_info=True
        )
        return []


def auto_tag_session(  # noqa: PLR0911, PLR0913
    session: ConversationSession,
    *,
    bot: Any = None,
    hints: TagHints | None = None,
    known_projects: Sequence[str] = (),
    client: Any = None,
    actor: str = "decisions:thread_auto_tagger",
    reason: str = "auto-tagged via Decisions API",
    initial_message: str = "",
    assistant_reply: str = "",
    confidence_threshold: float | None = None,
    persist: bool = True,
    replay_cache: Any = None,
    allow_private: bool = False,
    timeout_seconds: float | None = None,
) -> list[str]:
    """Auto-assign missing ``kind``, ``priority``, and ``project`` tags on ``session``.

    Never overwrites existing human, agent, or worker-derived tags, and fails
    safe (returning ``[]``) when Decisions API is unconfigured or unavailable.
    """
    from django_ergo.decisions.client import resolve_decisions_api_key
    from django_ergo.decisions.thread_tagger import AUTO_TAG_KEYS
    from django_ergo.decisions.thread_tagger import DEFAULT_TAG_CONFIDENCE_THRESHOLD
    from django_ergo.decisions.thread_tagger import build_thread_tag_questions
    from django_ergo.decisions.thread_tagger import classify_thread_tags

    if not is_workerless_auto_tag_eligible(session):
        return []
    if not allow_private and _is_privacy_restricted(session, bot):
        return []
    if client is None and not resolve_decisions_api_key():
        return []
    try:
        effective_hints = _resolve_session_hints(session, bot=bot, hints=hints)
        missing_keys = [k for k in AUTO_TAG_KEYS if k not in _active_tag_keys(session)]
        questions = (
            build_thread_tag_questions(
                effective_hints,
                include_keys=missing_keys,
                known_projects=known_projects,
            )
            if missing_keys
            else {}
        )
        text = (
            build_session_tag_text(
                session,
                initial_message=initial_message,
                assistant_reply=assistant_reply,
            )
            if questions
            else ""
        )
        if not text:
            return []
        prediction = classify_thread_tags(
            text,
            hints=effective_hints,
            include_keys=list(questions.keys()),
            known_projects=known_projects,
            client=client,
            user=getattr(session, "user", None),
            confidence_threshold=(
                DEFAULT_TAG_CONFIDENCE_THRESHOLD
                if confidence_threshold is None
                else confidence_threshold
            ),
            persist=persist,
            replay_cache=replay_cache,
            timeout_seconds=timeout_seconds,
            metadata={
                "bot": getattr(session, "bot_name", ""),
                "session_id": str(getattr(session, "pk", "")),
            },
        )
        if prediction.used_fallback or not prediction.tags:
            return []
        return _apply_predicted_tags(
            session,
            prediction.tags,
            missing_keys=missing_keys,
            hints=effective_hints,
            actor=actor,
            reason=reason,
        )
    except Exception:  # noqa: BLE001 - auto-tagging must never break callers
        logger.warning(
            "auto_tag_session failed for session %s",
            getattr(session, "pk", ""),
            exc_info=True,
        )
        return []


def backfill_auto_tags(  # noqa: C901, PLR0912, PLR0913, PLR0915
    sessions: Iterable[ConversationSession] | QuerySet | None = None,
    *,
    bot: Any = None,
    bot_name: str = "",
    hints_by_bot: Mapping[str, TagHints] | Any = None,
    known_projects: Sequence[str] = (),
    client: Any = None,
    dry_run: bool = False,
    limit: int | None = None,
    batch_size: int = 900,
    actor: str = "decisions:thread_auto_tagger",
    reason: str = "batch auto-tagged via Decisions API",
    confidence_threshold: float | None = None,
    persist: bool = True,
    replay_cache: Any = None,
    allow_private: bool = False,
    timeout_seconds: float | None = None,
    fail_closed_on_missing_bot: bool = False,
) -> AutoTagBackfillResult:
    """Batch-classify and apply missing auto-tags across multiple sessions."""
    from itertools import islice

    from django_ergo.conversation import roles
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import ThreadTag
    from django_ergo.conversation.models import Worker
    from django_ergo.decisions.client import resolve_decisions_api_key
    from django_ergo.decisions.thread_tagger import AUTO_TAG_KEYS
    from django_ergo.decisions.thread_tagger import DEFAULT_TAG_CONFIDENCE_THRESHOLD
    from django_ergo.decisions.thread_tagger import ThreadTagCandidate
    from django_ergo.decisions.thread_tagger import build_thread_tag_questions
    from django_ergo.decisions.thread_tagger import classify_threads_batch

    chunk_size = min(max(batch_size // len(AUTO_TAG_KEYS), 50), 200)
    skipped_already_tagged = 0
    if sessions is None or hasattr(sessions, "select_related"):
        qs = (
            sessions
            if sessions is not None
            else ConversationSession.objects.filter(
                Q(metadata__bot_role__isnull=True)
                | ~Q(metadata__bot_role__in=list(roles.TOP))
            )
        )
        if bot_name:
            qs = qs.filter(bot_name=bot_name)
        if limit is not None:
            selected = qs.order_by("-created_at", "-pk").values("pk")[
                : max(0, int(limit))
            ]
            qs = ConversationSession.objects.filter(pk__in=Subquery(selected))
        workers = Worker.objects.filter(session_id=OuterRef("pk"))
        worker_tags = ThreadTag.objects.filter(
            session_id=OuterRef("pk"), removed_at__isnull=True, source="derived"
        ).exclude(actor=AUTO_TAG_ACTOR)
        eligible_qs = qs.annotate(
            _has_worker=Exists(workers), _has_worker_tag=Exists(worker_tags)
        )
        skipped_already_tagged = eligible_qs.filter(
            Q(_has_worker=True) | Q(_has_worker_tag=True)
        ).count()
        qs = eligible_qs.filter(_has_worker=False, _has_worker_tag=False).order_by(
            "-created_at", "-pk"
        )

        def chunks():
            last = None
            while True:
                page = (
                    qs.filter(
                        Q(created_at__lt=last.created_at)
                        | Q(created_at=last.created_at, pk__lt=last.pk)
                    )
                    if last is not None
                    else qs
                )
                rows = list(page.select_related("user")[:chunk_size])
                if not rows:
                    break
                yield rows
                last = rows[-1]
    else:

        def chunks():
            rows = (s for s in sessions if not bot_name or s.bot_name == bot_name)
            if limit is not None:
                rows = islice(rows, max(0, limit))
            while page := list(islice(rows, chunk_size)):
                yield page

    scanned = skipped_already_tagged
    eligible = tagged_sessions = tags_added = skipped_empty = skipped_private = 0
    failed_or_fallback = 0
    applied: dict[str, list[str]] = {}
    for session_list in chunks():
        scanned += len(session_list)
        pending: list[
            tuple[ConversationSession, TagHints, list[str], ThreadTagCandidate]
        ] = []
        for session in session_list:
            if not is_workerless_auto_tag_eligible(session):
                skipped_already_tagged += 1
                continue
            resolved_bot = (
                bot
                if bot is not None and getattr(bot, "name", None) == session.bot_name
                else None
            )
            if resolved_bot is None and hints_by_bot is not None:
                resolved_bot = _lookup_bot_in_registry(hints_by_bot, session.bot_name)
                if isinstance(resolved_bot, TagHints):
                    resolved_bot = None
            if not allow_private and (
                (
                    fail_closed_on_missing_bot
                    and session.bot_name
                    and resolved_bot is None
                )
                or _is_privacy_restricted(session, resolved_bot)
            ):
                skipped_private += 1
                continue
            if client is None and not resolve_decisions_api_key():
                failed_or_fallback += 1
                continue
            missing_keys = [
                k for k in AUTO_TAG_KEYS if k not in _active_tag_keys(session)
            ]
            if not missing_keys:
                skipped_already_tagged += 1
                continue
            effective_hints = _resolve_session_hints(
                session, bot=bot, hints_by_bot=hints_by_bot
            )
            questions = build_thread_tag_questions(
                effective_hints,
                include_keys=missing_keys,
                known_projects=known_projects,
            )
            text = build_session_tag_text(session) if questions else ""
            if not text:
                skipped_empty += 1
                continue
            candidate = ThreadTagCandidate(
                session_id=str(session.pk),
                text=text,
                hints=effective_hints,
                include_keys=tuple(questions.keys()),
                known_projects=tuple(known_projects),
                user=getattr(session, "user", None),
            )
            pending.append((session, effective_hints, missing_keys, candidate))
        eligible += len(pending)
        if not pending:
            continue
        predictions = classify_threads_batch(
            [item[3] for item in pending],
            client=client,
            confidence_threshold=(
                DEFAULT_TAG_CONFIDENCE_THRESHOLD
                if confidence_threshold is None
                else confidence_threshold
            ),
            batch_size=batch_size,
            persist=persist,
            replay_cache=replay_cache,
            timeout_seconds=timeout_seconds,
            metadata={"source": "backfill_auto_tags"},
        )
        for (session, effective_hints, missing_keys, _cand), prediction in zip(
            pending, predictions, strict=True
        ):
            if prediction.used_fallback or not prediction.tags:
                failed_or_fallback += 1
                continue
            added = (
                list(prediction.tags)
                if dry_run
                else _apply_predicted_tags(
                    session,
                    prediction.tags,
                    missing_keys=missing_keys,
                    hints=effective_hints,
                    actor=actor,
                    reason=reason,
                )
            )
            if added:
                tagged_sessions += 1
                tags_added += len(added)
                if len(applied) < MAX_BACKFILL_DETAILS:
                    applied[str(session.pk)] = added
            else:
                skipped_already_tagged += 1
    return AutoTagBackfillResult(
        scanned=scanned,
        eligible=eligible,
        tagged_sessions=tagged_sessions,
        tags_added=tags_added,
        skipped_already_tagged=skipped_already_tagged,
        skipped_empty=skipped_empty,
        skipped_private=skipped_private,
        failed_or_fallback=failed_or_fallback,
        dry_run=dry_run,
        applied=applied,
    )


def _run_auto_tag_background(
    session_pk: Any,
    bot: Any,
    initial_message: str,
    assistant_reply: str,
) -> None:
    try:
        from django_ergo.conversation.models import ConversationSession

        session = ConversationSession.objects.select_related("user").get(pk=session_pk)
        auto_tag_session(
            session,
            bot=bot,
            initial_message=initial_message,
            assistant_reply=assistant_reply,
        )
    except Exception:  # noqa: BLE001 - background auto-tagging never breaks turns
        logger.debug("Background auto-tagging failed for %s", session_pk, exc_info=True)
    finally:
        close_old_connections()


def schedule_auto_tag_session(
    bot: Any,
    session: ConversationSession,
    result: Any,
) -> bool:
    """Schedule non-blocking auto-tagging after a successful thread turn."""
    from django_ergo.conversation import roles
    from django_ergo.decisions.client import resolve_decisions_api_key

    turn_ok = (
        result is not None
        and not getattr(result, "error", "")
        and not getattr(result, "needs_approval", False)
        and getattr(result, "call", None) is not None
        and bool(str(getattr(result, "text", "") or "").strip())
    )
    if (
        not turn_ok
        or roles.is_top(session)
        or not is_workerless_auto_tag_eligible(session)
        or _is_privacy_restricted(session, bot)
        or not resolve_decisions_api_key()
    ):
        return False

    existing_prefixes = {
        tag.split(":", 1)[0]
        for tag in (getattr(session, "tags", None) or ())
        if isinstance(tag, str)
    }
    if {"kind", "priority"} <= existing_prefixes:
        hints = tag_hints_for(bot) if bot is not None else TagHints()
        proj_hint = hints.key("project")
        if proj_hint is None or not proj_hint.values or "project" in existing_prefixes:
            return False

    initial_message = str(getattr(result.call, "request", "") or "")
    assistant_reply = str(getattr(result, "text", "") or "")
    try:
        _auto_tag_pool.submit(
            _run_auto_tag_background,
            session.pk,
            bot,
            initial_message,
            assistant_reply,
        )
    except Exception:  # noqa: BLE001 - thread pool failure never breaks a turn
        logger.debug("Could not schedule auto-tagger for %s", session.pk, exc_info=True)
        return False
    return True
