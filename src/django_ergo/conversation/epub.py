"""Backward-compatible re-export shim for :mod:`django_ergo.epub`.

The EPUB parser implementation lives in :mod:`django_ergo.epub.parser` so
embeddable core modules do not pay its import cost unless an EPUB archive is
actually read. Existing ``django_ergo.conversation.epub`` imports remain
supported via lazy re-export.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django_ergo.epub.detect import EPUB_MEDIA_TYPE
from django_ergo.epub.detect import is_epub

if TYPE_CHECKING:
    from django_ergo.epub.parser import DEFAULT_EPUB_LIMITS
    from django_ergo.epub.parser import EpubChapter
    from django_ergo.epub.parser import EpubDocument
    from django_ergo.epub.parser import EpubError
    from django_ergo.epub.parser import EpubImage
    from django_ergo.epub.parser import EpubLimits
    from django_ergo.epub.parser import EpubMetadata
    from django_ergo.epub.parser import EpubTocEntry
    from django_ergo.epub.parser import format_epub_document
    from django_ergo.epub.parser import parse_epub_bytes
    from django_ergo.epub.parser import read_bounded_bytes
    from django_ergo.epub.parser import read_epub_from_file
    from django_ergo.epub.parser import render_epub_bytes

__all__ = [
    "DEFAULT_EPUB_LIMITS",
    "EPUB_MEDIA_TYPE",
    "EpubChapter",
    "EpubDocument",
    "EpubError",
    "EpubImage",
    "EpubLimits",
    "EpubMetadata",
    "EpubTocEntry",
    "format_epub_document",
    "is_epub",
    "parse_epub_bytes",
    "read_bounded_bytes",
    "read_epub_from_file",
    "render_epub_bytes",
]


def __getattr__(name: str):
    if name == "EPUB_MEDIA_TYPE":
        return EPUB_MEDIA_TYPE
    if name == "is_epub":
        return is_epub
    from django_ergo.epub import parser

    try:
        return getattr(parser, name)
    except AttributeError as exc:
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg) from exc


def __dir__() -> list[str]:
    from django_ergo.epub import parser

    return sorted(set(__all__) | set(dir(parser)))
