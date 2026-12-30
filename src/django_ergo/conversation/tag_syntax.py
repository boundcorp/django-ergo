"""Pure stdlib-only thread tag syntax, validation, and tag-hint types."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

KEY_PATTERN = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,63}\Z")
KEY_MAX = 64
VALUE_MAX = 128

__all__ = [
    "KEY_MAX",
    "KEY_PATTERN",
    "MESSAGE_TAG_ENTRY_KEYS",
    "VALUE_MAX",
    "MessageTagCatalog",
    "MessageTagDef",
    "TagError",
    "TagHints",
    "TagKeyHint",
    "TagValueHint",
    "format_tag",
    "parse_message_tags",
    "parse_tag",
    "slugify_tag_value",
    "validate_key",
    "validate_value",
]

MESSAGE_TAG_ENTRY_KEYS = frozenset({"slug", "label", "description", "icon", "aliases"})
MAX_MESSAGE_TAG_ICON_CHARS = 32


class TagError(ValueError):
    """Raised when a tag, tag hint config, write rule, or filter is invalid."""


@dataclass(frozen=True)
class MessageTagDef:
    """One YAML-configured message tag in a bot's closed message-tag catalog."""

    slug: str
    label: str
    description: str
    icon: str = ""
    aliases: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "slug": self.slug,
            "label": self.label,
            "description": self.description,
            "icon": self.icon,
            "aliases": list(self.aliases),
        }


@dataclass(frozen=True)
class MessageTagCatalog:
    """Closed catalog of allowed bare message-tag slugs and synonym aliases."""

    tags: tuple[MessageTagDef, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.tags)

    def __len__(self) -> int:
        return len(self.tags)

    def __iter__(self):
        return iter(self.tags)

    def slugs(self) -> tuple[str, ...]:
        return tuple(item.slug for item in self.tags)

    def get(self, slug_or_alias: str) -> MessageTagDef | None:
        if not isinstance(slug_or_alias, str):
            return None
        token = slug_or_alias.strip()
        for item in self.tags:
            if item.slug == token or token in item.aliases:
                return item
        return None

    def normalize(self, raw: str) -> str:
        """Validate a bare tag slug/alias and return its canonical catalog slug."""
        if not isinstance(raw, str):
            msg = f"Message tag {raw!r} must be a string"
            raise TagError(msg)
        token = validate_key(raw.strip())
        found = self.get(token)
        if found is None:
            msg = f"Message tag {token!r} is not in the bot's message_tags catalog"
            raise TagError(msg)
        return found.slug

    def normalize_many(self, raw_tags: object) -> list[str]:
        """Normalize and deduplicate a list/string of message tags preserving order."""
        if raw_tags is None:
            return []
        items = [raw_tags] if isinstance(raw_tags, str) else list(raw_tags)  # type: ignore[arg-type]
        seen: set[str] = set()
        out: list[str] = []
        for item in items:
            slug = self.normalize(item)
            if slug not in seen:
                seen.add(slug)
                out.append(slug)
        return out

    def to_dict(self) -> list[dict]:
        return [item.to_dict() for item in self.tags]


def _parse_required_str(entry: dict, where: str, key: str) -> str:
    raw_val = entry.get(key)
    if not isinstance(raw_val, str) or not raw_val.strip():
        msg = f"{where}.{key} is required and must be a non-empty string"
        raise TagError(msg)
    return raw_val.strip()


def _parse_message_tag_icon(raw_icon: object, where: str) -> str:
    if raw_icon is None:
        return ""
    if not isinstance(raw_icon, str):
        msg = f"{where}.icon must be a string"
        raise TagError(msg)
    icon = raw_icon.strip()
    if len(icon) > MAX_MESSAGE_TAG_ICON_CHARS:
        msg = f"{where}.icon exceeds {MAX_MESSAGE_TAG_ICON_CHARS} characters"
        raise TagError(msg)
    return icon


def _parse_message_tag_aliases(
    raw_aliases: object,
    where: str,
    slug: str,
    alias_owners: dict[str, str],
) -> tuple[str, ...]:
    if raw_aliases is None:
        return ()
    if not isinstance(raw_aliases, list):
        msg = f"{where}.aliases must be a list of bare slugs"
        raise TagError(msg)
    aliases: list[str] = []
    for a_idx, raw_alias in enumerate(raw_aliases):
        if not isinstance(raw_alias, str) or not raw_alias:
            msg = f"{where}.aliases[{a_idx}] must be a bare slug string"
            raise TagError(msg)
        alias = validate_key(raw_alias)
        if alias in alias_owners:
            owner = alias_owners[alias]
            msg = f"{where}.aliases repeats {alias!r} (already used by {owner!r})"
            raise TagError(msg)
        alias_owners[alias] = slug
        aliases.append(alias)
    return tuple(aliases)


def _parse_message_tag_entry(
    index: int,
    entry: object,
    seen_slugs: set[str],
    alias_owners: dict[str, str],
) -> MessageTagDef:
    where = f"message_tags[{index}]"
    if not isinstance(entry, dict):
        msg = f"{where} must be a mapping"
        raise TagError(msg)
    unknown = set(entry) - MESSAGE_TAG_ENTRY_KEYS
    if unknown:
        msg = f"Unknown {where} keys: {', '.join(sorted(map(str, unknown)))}"
        raise TagError(msg)
    raw_slug = entry.get("slug")
    if not isinstance(raw_slug, str) or not raw_slug:
        msg = f"{where}.slug is required and must be a bare slug string"
        raise TagError(msg)
    slug = validate_key(raw_slug)
    if slug in seen_slugs:
        msg = f"{where}.slug duplicates {slug!r}"
        raise TagError(msg)
    seen_slugs.add(slug)
    return MessageTagDef(
        slug=slug,
        label=_parse_required_str(entry, where, "label"),
        description=_parse_required_str(entry, where, "description"),
        icon=_parse_message_tag_icon(entry.get("icon", ""), where),
        aliases=_parse_message_tag_aliases(
            entry.get("aliases"), where, slug, alias_owners
        ),
    )


def parse_message_tags(raw) -> MessageTagCatalog:
    """Parse and validate a ``message_tags:`` YAML list into a closed catalog."""
    if raw is None:
        return MessageTagCatalog()
    if not isinstance(raw, list):
        msg = "message_tags must be a list of tag definitions"
        raise TagError(msg)

    parsed: list[MessageTagDef] = []
    seen_slugs: set[str] = set()
    alias_owners: dict[str, str] = {}
    for index, entry in enumerate(raw):
        parsed.append(_parse_message_tag_entry(index, entry, seen_slugs, alias_owners))

    for alias, owner in alias_owners.items():
        if alias in seen_slugs:
            msg = f"message_tags alias {alias!r} on {owner!r} collides with a tag slug"
            raise TagError(msg)

    return MessageTagCatalog(tags=tuple(parsed))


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
