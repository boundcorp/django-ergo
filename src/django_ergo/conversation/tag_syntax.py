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
    "VALUE_MAX",
    "TagError",
    "TagHints",
    "TagKeyHint",
    "TagValueHint",
    "format_tag",
    "parse_tag",
    "slugify_tag_value",
    "validate_key",
    "validate_value",
]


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
