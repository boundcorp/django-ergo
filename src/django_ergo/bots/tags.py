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

import operator
import re
import unicodedata
from dataclasses import dataclass
from functools import reduce
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import BooleanField
from django.db.models import Q
from django.db.models.expressions import RawSQL
from django.utils import timezone

if TYPE_CHECKING:
    from collections.abc import Collection
    from collections.abc import Sequence

    from django.db.models import QuerySet

    from django_ergo.conversation.models import ConversationSession

KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
KEY_MAX = 64
VALUE_MAX = 128
MAX_TAGS_PER_THREAD = 32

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
    negated: bool


def validate_key(key: str) -> str:
    """Validate a tag key against ``^[a-z0-9][a-z0-9._-]{0,63}$``."""
    if not isinstance(key, str) or not KEY_PATTERN.match(key):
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
    """Parse one filter term; comma-separated atoms are ORed (or NORed if all negated)."""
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
    polarities = {atom.negated for atom in atoms}
    if len(polarities) > 1:
        msg = (
            f"Cannot mix positive and negated tags in {term!r}; "
            "pass separate tag filter terms instead"
        )
        raise TagError(msg)
    return TagFilterClause(atoms=atoms, negated=atoms[0].negated)


def parse_tag_filters(tags: str | Sequence[str] | None) -> list[TagFilterClause]:
    """Normalize a string or sequence of filter terms into parsed clauses."""
    if tags is None or tags in ("", []):
        return []
    terms = [tags] if isinstance(tags, str) else list(tags)
    return [parse_tag_filter(term) for term in terms]


def _clause_q(clause: TagFilterClause) -> Q:
    exact = [
        format_tag(atom.key, atom.value) for atom in clause.atoms if not atom.wildcard
    ]
    wildcards = [atom.key for atom in clause.atoms if atom.wildcard]
    parts: list[Q] = []
    if len(exact) == 1:
        parts.append(Q(tags__contains=exact))
    elif len(exact) > 1:
        parts.append(Q(tags__overlap=exact))
    parts.extend(
        Q(
            RawSQL(
                "EXISTS (SELECT 1 FROM unnest(tags) AS _tag "
                "WHERE split_part(_tag, ':', 1) = %s)",
                [key],
                output_field=BooleanField(),
            )
        )
        for key in wildcards
    )
    return reduce(operator.or_, parts)


def filter_sessions(qs: QuerySet, tags: str | Sequence[str] | None = None) -> QuerySet:
    """Filter a ``ConversationSession`` queryset using the tag filter grammar.

    Repeated terms are ANDed. Within one term, commas OR atoms together (or for
    all-negated terms like ``-kind:ops,-kind:test``, exclude sessions matching
    any of the negated atoms).
    """
    clauses = parse_tag_filters(tags)
    for clause in clauses:
        predicate = _clause_q(clause)
        qs = qs.exclude(predicate) if clause.negated else qs.filter(predicate)
    return qs
