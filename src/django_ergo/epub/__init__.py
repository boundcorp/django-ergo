"""Optional zero-extraction EPUB 2/3 attachment reader.

Light detection symbols (:data:`EPUB_MEDIA_TYPE`, :func:`is_epub`) are
always cheap to import; the full ZIP/XML parser in
:mod:`django_ergo.epub.parser` is loaded lazily on symbol access.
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

_PARSER_SYMBOLS = frozenset(__all__) - {"EPUB_MEDIA_TYPE", "is_epub"}


def __getattr__(name: str):
    if name in _PARSER_SYMBOLS:
        from django_ergo.epub import parser

        return getattr(parser, name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    return sorted(__all__)
