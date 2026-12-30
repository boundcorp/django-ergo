"""Lightweight EPUB media-type and filename detection (zero parser imports)."""

from __future__ import annotations

from pathlib import PurePosixPath

EPUB_MEDIA_TYPE = "application/epub+zip"
_EPUB_ZIP_ALIAS_TYPES = frozenset(
    {
        "",
        "application/octet-stream",
        "application/zip",
        "application/x-zip-compressed",
    }
)


def is_epub(media_type: str, filename: str = "") -> bool:
    """Whether ``media_type`` or ``filename`` identifies an EPUB attachment."""
    normalized = (media_type or "").split(";", 1)[0].strip().lower()
    if normalized == EPUB_MEDIA_TYPE:
        return True
    suffix = PurePosixPath(filename or "").suffix.lower()
    return suffix == ".epub" and normalized in _EPUB_ZIP_ALIAS_TYPES
