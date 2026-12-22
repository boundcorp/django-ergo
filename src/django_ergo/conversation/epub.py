"""Safe, zero-extraction EPUB 2/3 reader for conversation attachments.

Parses ``.epub`` / ``application/epub+zip`` archives purely in memory without
writing files to disk, fetching external resources, or executing HTML/scripts.

Security bounds enforced by :class:`EpubLimits`:
- Bounded compressed stream read before opening the ZIP central directory.
- Caps on archive entry count, per-entry uncompressed size, aggregate
  uncompressed size, and decompression ratio (enforced on actual streamed
  decompressed bytes as well as central-directory metadata, guarding against
  spoofed ZIP headers).
- Strict rejection of encrypted ZIP entries, DRM-encrypted package resources,
  unsupported ZIP compression methods (only STORED and DEFLATED are allowed),
  truncated/corrupt entries, symlinks, special files, duplicate or case-colliding
  member names, backslashes, absolute paths, and path traversal.
- Hardened Expat XML/OPF/NCX/XHTML parsing with external entities and internal
  DTD subsets forbidden, plus bounds on XML byte length, nesting depth, element
  count, attribute count/size, and text volume.
"""

from __future__ import annotations

import hashlib
import html.entities
import io
import posixpath
import re
import stat
import struct
import urllib.parse
import xml.parsers.expat
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

EPUB_MEDIA_TYPE = "application/epub+zip"
_EPUB_ZIP_ALIAS_TYPES = frozenset(
    {
        "",
        "application/octet-stream",
        "application/zip",
        "application/x-zip-compressed",
    }
)
_ALLOWED_COMPRESS_TYPES = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
_CHUNK_BYTES = 65_536
_XML_INTERN_LIMIT = 4_096
_NS_SEP = "\n"

_OPF_NS = "http://www.idpf.org/2007/opf"
_DC_NS = "http://purl.org/dc/elements/1.1/"
_OPS_NS = "http://www.idpf.org/2007/ops"
_XLINK_NS = "http://www.w3.org/1999/xlink"

_ALLOWED_FONT_OBFUSCATION_ALGORITHMS = frozenset(
    {
        "http://www.idpf.org/2008/embedding",
        "http://ns.adobe.com/pdf/enc#rc",
    }
)
_ALLOWED_PUBLIC_DOCTYPES = (
    "-//W3C//DTD XHTML",
    "-//W3C//DTD HTML",
    "-//W3C//DTD SVG",
    "-//NISO//DTD ncx",
)
_ALLOWED_DOCTYPE_HOSTS = frozenset(
    {"www.w3.org", "w3.org", "www.daisy.org", "daisy.org"}
)
_FONT_MEDIA_TYPES = frozenset(
    {
        "application/font-woff",
        "application/font-woff2",
        "application/font-sfnt",
        "application/vnd.ms-fontobject",
        "application/vnd.ms-opentype",
        "application/x-font-ttf",
        "application/x-font-truetype",
        "application/x-font-opentype",
        "application/x-font-woff",
    }
)
_FONT_EXTENSIONS = frozenset({".ttf", ".otf", ".woff", ".woff2", ".eot"})
_MAX_ERR_VALUE_CHARS = 200
_ZIP_CD_SIG = b"PK\x01\x02"
_ZIP_CD_MIN_BYTES = 46
_ZIP_EOCD_SIG = b"PK\x05\x06"
_ZIP_EOCD_MIN_BYTES = 22
_ZIP_EOCD_MAX_SEARCH = (1 << 16) + _ZIP_EOCD_MIN_BYTES
_ZIP64_LOCATOR_SIG = b"PK\x06\x07"
_ZIP64_LOCATOR_BYTES = 20
_ZIP64_EOCD_SIG = b"PK\x06\x06"
_ZIP64_EOCD_MIN_BYTES = 56
_ZIP_STRONG_ENCRYPT_MASK = 0x41
_ZIP_EXTRA_UNICODE_PATH_ID = 0x7075
_ZIP_TLV_HEADER_BYTES = 4
_ZIP_UNICODE_PATH_MIN_BYTES = 5
_ZIP_OPEN_EXCEPTIONS = (
    zipfile.BadZipFile,
    OSError,
    EOFError,
    struct.error,
    NotImplementedError,
    UnicodeDecodeError,
    ValueError,
    OverflowError,
)

_SKIP_HTML_TAGS = frozenset(
    {"script", "style", "noscript", "template", "iframe", "object", "embed", "head"}
)
_FIGCAPTION_SKIP_TAGS = _SKIP_HTML_TAGS | {"figure"}
_BLOCK_HTML_TAGS = frozenset(
    {
        "p",
        "div",
        "br",
        "hr",
        "li",
        "tr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "section",
        "article",
        "aside",
        "header",
        "footer",
        "pre",
        "blockquote",
        "table",
        "ul",
        "ol",
        "dl",
        "dt",
        "dd",
        "figure",
        "figcaption",
    }
)
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_PARAGRAPH_COUNT_TAGS = frozenset(
    {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre", "figure"}
)
_SAFE_PROSE_SCHEMES = frozenset({"http", "https", "mailto"})
_HTML_TEXT_TYPES = frozenset({"application/xhtml+xml", "text/html"})
_DC_FIELDS = frozenset(
    {
        "title",
        "creator",
        "language",
        "identifier",
        "publisher",
        "date",
        "description",
        "subject",
        "rights",
    }
)


class EpubError(ValueError):
    """Deterministic error raised for malformed, unsupported, or unsafe EPUBs."""


@dataclass(frozen=True)
class EpubLimits:
    """Hard resource and security caps enforced while reading an EPUB."""

    max_compressed_bytes: int = 25 * 1024 * 1024
    max_entries: int = 2_000
    max_entry_uncompressed_bytes: int = 5 * 1024 * 1024
    max_total_uncompressed_bytes: int = 50 * 1024 * 1024
    max_decompression_ratio: float = 100.0
    ratio_exempt_bytes: int = 4_096
    max_xml_bytes: int = 2 * 1024 * 1024
    max_total_xml_bytes: int = 50 * 1024 * 1024
    max_xml_depth: int = 128
    max_xml_nodes: int = 100_000
    max_total_xml_nodes: int = 1_000_000
    max_xml_attrs_per_node: int = 256
    max_xml_attr_bytes: int = 65_536
    max_xml_ns_bytes: int = 512
    max_xml_ns_uris: int = 256
    max_xml_ns_decls: int = 10_000
    max_xml_text_bytes: int = 2 * 1024 * 1024
    max_path_bytes: int = 1_024
    max_path_segments: int = 64
    max_manifest_items: int = 4_000
    max_spine_items: int = 1_000
    max_toc_entries: int = 5_000
    max_images: int = 5_000
    max_rendered_bytes: int = 10 * 1024 * 1024
    max_label_chars: int = 512


DEFAULT_EPUB_LIMITS = EpubLimits()


@dataclass(frozen=True)
class EpubMetadata:
    title: str = ""
    creators: tuple[str, ...] = ()
    language: str = ""
    identifier: str = ""
    publisher: str = ""
    date: str = ""
    description: str = ""
    subjects: tuple[str, ...] = ()
    rights: str = ""
    epub_version: str = ""
    cover_path: str = ""


@dataclass(frozen=True)
class EpubTocEntry:
    title: str
    href: str
    fragment: str = ""
    depth: int = 1


@dataclass(frozen=True)
class EpubImage:
    index: int
    kind: str  # "image" or "diagram"
    source: str  # archive path or "inline-svg"
    chapter_index: int  # 0 for cover-only outside spine
    chapter_title: str
    chapter_path: str
    paragraph: int
    char_offset: int
    alt: str = ""
    caption: str = ""
    in_archive: bool = True


@dataclass(frozen=True)
class EpubChapter:
    index: int
    title: str
    path: str
    text: str


@dataclass(frozen=True)
class EpubDocument:
    metadata: EpubMetadata
    toc: tuple[EpubTocEntry, ...]
    toc_source: str
    images: tuple[EpubImage, ...]
    chapters: tuple[EpubChapter, ...]


@dataclass(frozen=True)
class _ManifestItem:
    item_id: str
    path: str
    media_type: str
    properties: frozenset[str]


_EMPTY_ATTRS: Mapping[str, str] = MappingProxyType({})


class _XmlNode:
    __slots__ = ("attrs", "children", "local", "ns", "ns_attrs")

    def __init__(
        self,
        ns: str,
        local: str,
        attrs: Mapping[str, str],
        ns_attrs: dict[tuple[str, str], str] | None = None,
    ):
        self.ns = ns
        self.local = local
        self.attrs = attrs
        self.ns_attrs = ns_attrs
        self.children: list[_XmlNode | str] = []

    def get_ns_attr(self, ns: str, local: str) -> str | None:
        if self.ns_attrs is None:
            return None
        return self.ns_attrs.get((ns, local))

    def iter_attrs_by_local(self, local: str):
        if self.attrs:
            if local in self.attrs:
                yield self.attrs[local]
            prefix_suffix = f":{local}"
            for key, val in self.attrs.items():
                if key.endswith(prefix_suffix):
                    yield val
        if self.ns_attrs is not None:
            for (_attr_ns, attr_local), val in self.ns_attrs.items():
                if attr_local == local:
                    yield val


def is_epub(media_type: str, filename: str = "") -> bool:
    """Whether ``media_type`` or ``filename`` identifies an EPUB attachment."""
    normalized = (media_type or "").split(";", 1)[0].strip().lower()
    if normalized == EPUB_MEDIA_TYPE:
        return True
    suffix = PurePosixPath(filename or "").suffix.lower()
    return suffix == ".epub" and normalized in _EPUB_ZIP_ALIAS_TYPES


def read_bounded_bytes(file_obj, max_bytes: int) -> tuple[bytes, str]:
    """Read at most ``max_bytes`` from a binary file-like object and hash it."""
    buf = io.BytesIO()
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = file_obj.read(min(_CHUNK_BYTES, max_bytes - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            msg = f"EPUB exceeds the {max_bytes:,}-byte compressed size limit"
            raise EpubError(msg)
        buf.write(chunk)
        digest.update(chunk)
    return buf.getvalue(), digest.hexdigest()


def _err_repr(value: str) -> str:
    """Truncate untrusted archive strings echoed into EpubError messages."""
    if len(value) > _MAX_ERR_VALUE_CHARS:
        return repr(value[:_MAX_ERR_VALUE_CHARS] + "...")
    return repr(value)


def _cap_label(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars]


class _ByteBudget:
    """Incremental UTF-8 byte budget enforced before retaining rendered text."""

    def __init__(self, limit: int, label: str):
        self.limit = limit
        self.label = label
        self.used = 0

    def consume(self, text: str) -> None:
        self.used += len(text.encode("utf-8"))
        if self.used > self.limit:
            msg = f"{self.label} exceeds {self.limit:,}-byte limit"
            raise EpubError(msg)


class _ExtractState:
    """Shared mutable image-count and text-byte budget across spine chapters."""

    def __init__(self, max_rendered_bytes: int):
        self.image_count = 0
        self.text_budget = _ByteBudget(max_rendered_bytes, "EPUB extracted text")


class _LineAccumulator:
    """Incremental line builder bounded by ``max_rendered_bytes``."""

    def __init__(self, limit: int):
        self.budget = _ByteBudget(limit, "Rendered EPUB output")
        self.lines: list[str] = []

    def append(self, line: str) -> None:
        if self.lines:
            self.budget.consume("\n")
        self.budget.consume(line)
        self.lines.append(line)

    def render(self) -> str:
        return "\n".join(self.lines)


# -- archive security ---------------------------------------------------------


def _unpack_zip64_eocd_at(
    data: bytes,
    z64_pos: int,
    loc_pos: int,
) -> tuple[int, int, int, int] | None:
    """Return ``(zip64_pos, total_entries, size_cd, offset_cd)`` at ``z64_pos``."""
    if z64_pos < 0 or z64_pos + _ZIP64_EOCD_MIN_BYTES > loc_pos:
        return None
    if data[z64_pos : z64_pos + 4] != _ZIP64_EOCD_SIG:
        return None
    _, _, _, _, _, _, total_entries, size_cd, offset_cd = struct.unpack_from(
        "<QHHIIQQQQ", data, z64_pos + 4
    )
    return z64_pos, total_entries, size_cd, offset_cd


def _parse_zip64_eocd_candidates(
    data: bytes,
    eocd_pos: int,
) -> list[tuple[int, int, int, int]]:
    """Return valid ZIP64 EOCD records matching stdlib ``_EndRecData64`` and locator."""
    loc_pos = eocd_pos - _ZIP64_LOCATOR_BYTES
    if loc_pos < 0 or data[loc_pos : loc_pos + 4] != _ZIP64_LOCATOR_SIG:
        return []
    _, loc_zip64_pos, _ = struct.unpack_from("<IQI", data, loc_pos + 4)

    candidates: list[tuple[int, int, int, int]] = []
    # Match zipfile._EndRecData64 unconditionally: it reads PK\x06\x06 directly at
    # loc_pos - 56 regardless of 32-bit sentinel values or locator zip64_pos.
    stdlib_pos = loc_pos - _ZIP64_EOCD_MIN_BYTES
    if stdlib_rec := _unpack_zip64_eocd_at(data, stdlib_pos, loc_pos):
        candidates.append(stdlib_rec)
    # Also inspect the locator's zip64_pos if distinct (e.g., extensible ZIP64 EOCD).
    if loc_zip64_pos != stdlib_pos and (
        loc_rec := _unpack_zip64_eocd_at(data, loc_zip64_pos, loc_pos)
    ):
        candidates.append(loc_rec)
    return candidates


def _find_cd_bounds(
    data: bytes,
    endrec_pos: int,
    size_cd: int,
    offset_cd: int,
) -> list[tuple[int, int]]:
    """Return distinct valid ``PK\\x01\\x02`` CD ranges, prioritizing ``endrec_pos - size_cd``."""
    if size_cd <= 0:
        return []
    bounds: list[tuple[int, int]] = []
    inferred_start = endrec_pos - size_cd
    if inferred_start >= 0 and data[inferred_start : inferred_start + 4] == _ZIP_CD_SIG:
        bounds.append((inferred_start, endrec_pos))
    if (
        offset_cd >= 0
        and offset_cd + size_cd <= endrec_pos
        and data[offset_cd : offset_cd + 4] == _ZIP_CD_SIG
    ):
        pair = (offset_cd, offset_cd + size_cd)
        if pair not in bounds:
            bounds.append(pair)
    return bounds


def _resolve_eocd_candidates(
    data: bytes,
    eocd_pos: int,
    total_entries: int,
    size_cd: int,
    offset_cd: int,
) -> list[tuple[bool, int, int, int, int]]:
    """Return ``(is_zip64, endrec_pos, total_entries, size_cd, offset_cd)`` candidates."""
    candidates: list[tuple[bool, int, int, int, int]] = [
        (True, zip64_pos, z64_entries, z64_size_cd, z64_offset_cd)
        for zip64_pos, z64_entries, z64_size_cd, z64_offset_cd in (
            _parse_zip64_eocd_candidates(data, eocd_pos)
        )
    ]
    candidates.append((False, eocd_pos, total_entries, size_cd, offset_cd))
    return candidates


def _walk_cd_entries(
    data: bytes,
    cd_cursor: int,
    cd_end: int,
    max_entries: int,
) -> None:
    count = 0
    while cd_cursor + _ZIP_CD_MIN_BYTES <= cd_end:
        if data[cd_cursor : cd_cursor + 4] != _ZIP_CD_SIG:
            return
        count += 1
        if count > max_entries:
            msg = f"EPUB central directory exceeds {max_entries} entries"
            raise EpubError(msg)
        name_len, extra_len, comment_len = struct.unpack_from(
            "<HHH", data, cd_cursor + 28
        )
        next_cursor = cd_cursor + _ZIP_CD_MIN_BYTES + name_len + extra_len + comment_len
        if next_cursor > cd_end:
            return
        cd_cursor = next_cursor


def _check_eocd_record(data: bytes, pos: int, max_entries: int) -> None:
    _, _, _, total_entries, size_cd, offset_cd, _ = struct.unpack_from(
        "<HHHHIIH", data, pos + 4
    )
    seen_bounds: set[tuple[int, int]] = set()
    for (
        is_zip64,
        endrec_pos,
        cand_entries,
        cand_size_cd,
        cand_offset_cd,
    ) in _resolve_eocd_candidates(data, pos, total_entries, size_cd, offset_cd):
        if (is_zip64 or cand_entries != 0xFFFF) and cand_entries > max_entries:  # noqa: PLR2004
            msg = f"EPUB has {cand_entries} entries, exceeding limit of {max_entries}"
            raise EpubError(msg)
        for bounds in _find_cd_bounds(data, endrec_pos, cand_size_cd, cand_offset_cd):
            if bounds not in seen_bounds:
                seen_bounds.add(bounds)
                _walk_cd_entries(data, bounds[0], bounds[1], max_entries)


def _precheck_eocd_entries(data: bytes, max_entries: int) -> None:
    """Reject archives claiming or containing > ``max_entries`` before building infolist."""
    if (
        len(data) >= _ZIP_EOCD_MIN_BYTES
        and data[-_ZIP_EOCD_MIN_BYTES:-18] == _ZIP_EOCD_SIG
        and data[-2:] == b"\x00\x00"
    ):
        _check_eocd_record(data, len(data) - _ZIP_EOCD_MIN_BYTES, max_entries)
        return
    search_start = max(0, len(data) - _ZIP_EOCD_MAX_SEARCH)
    pos = data.rfind(_ZIP_EOCD_SIG, search_start)
    if pos != -1 and pos + _ZIP_EOCD_MIN_BYTES <= len(data):
        _check_eocd_record(data, pos, max_entries)


def _has_control_char(text: str) -> bool:
    return "\x00" in text or any(ord(ch) < 32 or ord(ch) == 127 for ch in text)  # noqa: PLR2004


def _validate_member_name(
    raw_name: str,
    limits: EpubLimits = DEFAULT_EPUB_LIMITS,
) -> tuple[str, bool]:
    if not raw_name:
        msg = "EPUB archive contains an empty entry name"
        raise EpubError(msg)
    if len(raw_name.encode("utf-8")) > limits.max_path_bytes:
        msg = (
            f"EPUB entry path exceeds {limits.max_path_bytes}-byte limit: "
            f"{_err_repr(raw_name)}"
        )
        raise EpubError(msg)
    if _has_control_char(raw_name):
        msg = f"EPUB entry contains control characters: {_err_repr(raw_name)}"
        raise EpubError(msg)
    if "\\" in raw_name:
        msg = f"EPUB entry uses backslash separator: {_err_repr(raw_name)}"
        raise EpubError(msg)
    if raw_name.startswith("/") or (len(raw_name) >= 2 and raw_name[1] == ":"):  # noqa: PLR2004
        msg = f"EPUB entry uses an absolute path: {_err_repr(raw_name)}"
        raise EpubError(msg)
    is_dir = raw_name.endswith("/")
    trimmed = raw_name[:-1] if is_dir else raw_name
    if not trimmed:
        msg = f"EPUB entry has invalid path: {_err_repr(raw_name)}"
        raise EpubError(msg)
    parts = trimmed.split("/")
    if len(parts) > limits.max_path_segments:
        msg = (
            f"EPUB entry path exceeds {limits.max_path_segments} segments: "
            f"{_err_repr(raw_name)}"
        )
        raise EpubError(msg)
    if any(part in ("", ".", "..") for part in parts):
        msg = f"EPUB entry has traversal or ambiguous path: {_err_repr(raw_name)}"
        raise EpubError(msg)
    return trimmed, is_dir


def _check_entry_flags_and_type(info: zipfile.ZipInfo) -> int:
    mode = (info.external_attr >> 16) & 0xFFFF
    file_type = stat.S_IFMT(mode)
    if mode and stat.S_ISLNK(mode):
        msg = (
            f"Symbolic link in EPUB archive is not allowed: {_err_repr(info.filename)}"
        )
        raise EpubError(msg)
    if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
        msg = (
            f"Unsupported special file type in EPUB archive: {_err_repr(info.filename)}"
        )
        raise EpubError(msg)
    if info.flag_bits & _ZIP_STRONG_ENCRYPT_MASK:
        msg = (
            f"Encrypted EPUB archive member is not allowed: {_err_repr(info.filename)}"
        )
        raise EpubError(msg)
    if info.compress_type not in _ALLOWED_COMPRESS_TYPES:
        msg = (
            f"Unsupported ZIP compression method ({info.compress_type}) "
            f"for {_err_repr(info.filename)}"
        )
        raise EpubError(msg)
    return file_type


def _check_entry_sizes(
    info: zipfile.ZipInfo,
    compressed_size: int,
    limits: EpubLimits,
) -> None:
    if info.file_size < 0 or info.compress_size < 0:
        msg = (
            f"Invalid negative size metadata in EPUB entry: {_err_repr(info.filename)}"
        )
        raise EpubError(msg)
    if (
        info.compress_type == zipfile.ZIP_STORED
        and info.file_size != info.compress_size
    ):
        msg = (
            f"EPUB stored entry {_err_repr(info.filename)} has mismatched sizes "
            f"({info.file_size} vs {info.compress_size})"
        )
        raise EpubError(msg)
    if info.compress_size > compressed_size:
        msg = f"EPUB entry compressed size exceeds archive size: {_err_repr(info.filename)}"
        raise EpubError(msg)
    if info.file_size > limits.max_entry_uncompressed_bytes:
        msg = (
            f"EPUB entry {_err_repr(info.filename)} uncompressed size "
            f"({info.file_size:,} bytes) exceeds limit "
            f"({limits.max_entry_uncompressed_bytes:,})"
        )
        raise EpubError(msg)
    if info.file_size > limits.ratio_exempt_bytes and (
        info.compress_size <= 0
        or (info.file_size / info.compress_size) > limits.max_decompression_ratio
    ):
        msg = f"EPUB entry {_err_repr(info.filename)} exceeds decompression ratio limit"
        raise EpubError(msg)


def _parse_unicode_path_record(
    info: zipfile.ZipInfo,
    payload: bytes,
    limits: EpubLimits,
    *,
    is_dir: bool,
) -> tuple[str, str, bool]:
    if len(payload) < _ZIP_UNICODE_PATH_MIN_BYTES:
        msg = (
            "Malformed Info-ZIP Unicode Path extra field in EPUB entry: "
            f"{_err_repr(info.filename)}"
        )
        raise EpubError(msg)
    version, extra_crc32 = struct.unpack_from("<BL", payload, 0)
    if version != 1:
        msg = (
            f"Unsupported Info-ZIP Unicode Path version ({version}) in EPUB entry: "
            f"{_err_repr(info.filename)}"
        )
        raise EpubError(msg)
    raw_name_bytes = payload[_ZIP_UNICODE_PATH_MIN_BYTES:]
    try:
        unicode_name = raw_name_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        msg = (
            "Invalid UTF-8 in Info-ZIP Unicode Path extra field for "
            f"EPUB entry {_err_repr(info.filename)}: {exc}"
        )
        raise EpubError(msg) from exc
    extra_canonical, extra_is_dir = _validate_member_name(unicode_name, limits)
    if extra_is_dir != is_dir:
        msg = (
            "Mismatched directory status in Info-ZIP Unicode Path extra field "
            f"for EPUB entry {_err_repr(info.filename)}"
        )
        raise EpubError(msg)
    crc_matches = False
    if (info.flag_bits & 0x800) == 0:
        try:
            raw_cd_name_bytes = info.orig_filename.encode("cp437")
        except UnicodeEncodeError:
            crc_matches = False
        else:
            crc_matches = extra_crc32 == zlib.crc32(raw_cd_name_bytes)
    return unicode_name, extra_canonical, crc_matches


def _validate_unicode_path_extra(
    info: zipfile.ZipInfo,
    limits: EpubLimits,
    *,
    is_dir: bool,
) -> tuple[str, str, bool] | None:
    extra = info.extra
    if not extra:
        return None
    offset = 0
    total = len(extra)
    unicode_alias: tuple[str, str, bool] | None = None
    while offset < total:
        if offset + _ZIP_TLV_HEADER_BYTES > total:
            msg = (
                "Malformed truncated ZIP extra header in EPUB entry: "
                f"{_err_repr(info.filename)}"
            )
            raise EpubError(msg)
        header_id, data_size = struct.unpack_from("<HH", extra, offset)
        payload_start = offset + _ZIP_TLV_HEADER_BYTES
        payload_end = payload_start + data_size
        if payload_end > total:
            msg = (
                "Truncated ZIP extra field payload in EPUB entry: "
                f"{_err_repr(info.filename)}"
            )
            raise EpubError(msg)
        if header_id == _ZIP_EXTRA_UNICODE_PATH_ID:
            if unicode_alias is not None:
                msg = (
                    "Duplicate Info-ZIP Unicode Path extra field in EPUB entry: "
                    f"{_err_repr(info.filename)}"
                )
                raise EpubError(msg)
            unicode_alias = _parse_unicode_path_record(
                info,
                extra[payload_start:payload_end],
                limits,
                is_dir=is_dir,
            )
        offset = payload_end
    return unicode_alias


class _ZipNameTracker:
    def __init__(self) -> None:
        self.seen_raw: set[str] = set()
        self.seen_lower: set[str] = set()
        self.dir_paths: set[str] = set()

    def validate(
        self,
        info: zipfile.ZipInfo,
        limits: EpubLimits,
    ) -> tuple[str, bool, set[str]]:
        canonical, is_dir = _validate_member_name(info.filename, limits)
        orig_canonical, orig_is_dir = _validate_member_name(info.orig_filename, limits)
        if orig_is_dir != is_dir:
            msg = (
                "Mismatched directory status between ZIP filename and raw name in "
                f"EPUB entry: {_err_repr(info.filename)}"
            )
            raise EpubError(msg)

        raw_aliases: set[str] = {info.filename, info.orig_filename}
        canonical_aliases: set[str] = {canonical, orig_canonical}

        unicode_alias = _validate_unicode_path_extra(info, limits, is_dir=is_dir)
        if unicode_alias is not None:
            extra_raw, extra_canonical, crc_matches = unicode_alias
            raw_aliases.add(extra_raw)
            canonical_aliases.add(extra_canonical)
            # Python 3.11 zipfile does not apply 0x7075 to info.filename; mirror 3.12+.
            if (info.flag_bits & 0x800) == 0 and crc_matches:
                canonical = extra_canonical

        if any(alias in self.seen_raw for alias in raw_aliases):
            msg = f"Duplicate EPUB archive member: {_err_repr(info.filename)}"
            raise EpubError(msg)

        lowered_aliases = {alias.lower() for alias in canonical_aliases}
        if any(lowered in self.seen_lower for lowered in lowered_aliases):
            msg = f"Ambiguous or duplicate EPUB archive member: {_err_repr(info.filename)}"
            raise EpubError(msg)

        self.seen_raw.update(raw_aliases)
        self.seen_lower.update(lowered_aliases)
        return canonical, is_dir, canonical_aliases


def _validate_zip_entries(
    infos: list[zipfile.ZipInfo],
    compressed_size: int,
    limits: EpubLimits,
) -> dict[str, zipfile.ZipInfo]:
    if len(infos) > limits.max_entries:
        msg = f"EPUB has {len(infos)} entries, exceeding limit of {limits.max_entries}"
        raise EpubError(msg)

    tracker = _ZipNameTracker()
    members: dict[str, zipfile.ZipInfo] = {}
    declared_total = 0

    for info in infos:
        file_type = _check_entry_flags_and_type(info)
        if info.header_offset < 0 or info.header_offset >= compressed_size:
            msg = (
                f"Invalid header offset ({info.header_offset}) in EPUB entry: "
                f"{_err_repr(info.filename)}"
            )
            raise EpubError(msg)
        canonical, is_dir, canonical_aliases = tracker.validate(info, limits)

        if is_dir:
            if file_type == stat.S_IFREG or info.file_size > 0:
                msg = f"Invalid directory entry in EPUB archive: {_err_repr(info.filename)}"
                raise EpubError(msg)
            if any(alias in members for alias in canonical_aliases):
                msg = (
                    f"Ambiguous duplicate EPUB archive path: {_err_repr(info.filename)}"
                )
                raise EpubError(msg)
            tracker.dir_paths.update(canonical_aliases)
            continue

        if file_type == stat.S_IFDIR:
            msg = (
                "Invalid directory entry without trailing slash in EPUB archive: "
                f"{_err_repr(info.filename)}"
            )
            raise EpubError(msg)
        if any(alias in tracker.dir_paths for alias in canonical_aliases):
            msg = f"Ambiguous or duplicate EPUB archive member: {_err_repr(info.filename)}"
            raise EpubError(msg)

        _check_entry_sizes(info, compressed_size, limits)
        declared_total += info.file_size
        if declared_total > limits.max_total_uncompressed_bytes:
            msg = (
                f"EPUB total declared uncompressed size ({declared_total:,} bytes) "
                f"exceeds limit ({limits.max_total_uncompressed_bytes:,})"
            )
            raise EpubError(msg)

        members[canonical] = info

    return members


class _ArchiveReader:
    """Streams individual members from an open ZipFile under aggregate caps."""

    def __init__(
        self,
        zf: zipfile.ZipFile,
        members: dict[str, zipfile.ZipInfo],
        compressed_size: int,
        limits: EpubLimits,
    ):
        self.zf = zf
        self.members = members
        self.compressed_size = compressed_size
        self.limits = limits
        self.total_streamed = 0
        self.total_xml_nodes = 0
        self.total_xml_bytes = 0
        self._cache: dict[str, bytes] = {}

    def find_member_ci(self, target: str) -> str | None:
        lowered = target.lower()
        for name in self.members:
            if name.lower() == lowered:
                return name
        return None

    def _check_stream_bounds(
        self,
        path: str,
        info: zipfile.ZipInfo,
        entry_read: int,
        entry_cap: int,
    ) -> None:
        if entry_read > entry_cap:
            msg = f"EPUB entry {_err_repr(path)} exceeds uncompressed size limit"
            raise EpubError(msg)
        if entry_read > info.file_size:
            msg = (
                f"EPUB entry {_err_repr(path)} exceeded its declared uncompressed size"
            )
            raise EpubError(msg)
        if self.total_streamed > self.limits.max_total_uncompressed_bytes:
            msg = "EPUB aggregate decompressed bytes exceed limit"
            raise EpubError(msg)
        effective_compressed = min(info.compress_size, self.compressed_size)
        if entry_read > self.limits.ratio_exempt_bytes and (
            effective_compressed <= 0
            or (entry_read / effective_compressed) > self.limits.max_decompression_ratio
        ):
            msg = (
                f"EPUB entry {_err_repr(path)} exceeds streamed decompression "
                "ratio limit"
            )
            raise EpubError(msg)
        if (
            self.total_streamed > self.limits.ratio_exempt_bytes
            and (self.total_streamed / max(self.compressed_size, 1))
            > self.limits.max_decompression_ratio
        ):
            msg = "EPUB aggregate streamed decompression ratio exceeds limit"
            raise EpubError(msg)

    def _stream_member(
        self,
        path: str,
        info: zipfile.ZipInfo,
        entry_cap: int,
    ) -> bytes:
        buf = io.BytesIO()
        entry_read = 0
        with self.zf.open(info, "r") as stream:
            while True:
                chunk = stream.read(_CHUNK_BYTES)
                if not chunk:
                    break
                entry_read += len(chunk)
                self.total_streamed += len(chunk)
                self._check_stream_bounds(path, info, entry_read, entry_cap)
                buf.write(chunk)
        if entry_read != info.file_size:
            msg = (
                f"Truncated EPUB entry {_err_repr(path)} "
                f"({entry_read} of {info.file_size} bytes)"
            )
            raise EpubError(msg)
        return buf.getvalue()

    def read_member(self, path: str, *, max_bytes: int | None = None) -> bytes:
        if path in self._cache:
            data = self._cache[path]
            if max_bytes is not None and len(data) > max_bytes:
                msg = f"EPUB entry {_err_repr(path)} exceeds {max_bytes:,}-byte limit"
                raise EpubError(msg)
            return data

        info = self.members.get(path)
        if info is None:
            msg = f"Missing EPUB archive member: {_err_repr(path)}"
            raise EpubError(msg)

        entry_cap = min(
            self.limits.max_entry_uncompressed_bytes,
            max_bytes
            if max_bytes is not None
            else self.limits.max_entry_uncompressed_bytes,
        )
        try:
            data = self._stream_member(path, info, entry_cap)
        except EpubError:
            raise
        except (
            *_ZIP_OPEN_EXCEPTIONS,
            zlib.error,
            RuntimeError,
        ) as exc:
            msg = f"Corrupt or unsupported EPUB entry {_err_repr(path)}: {exc}"
            raise EpubError(msg) from exc

        self._cache[path] = data
        return data


# -- path & URL safety --------------------------------------------------------


def _contains_control_or_backslash(text: str) -> bool:
    return "\\" in text or _has_control_char(text)


def _split_dir_segments(base_dir: str) -> tuple[str, ...]:
    if not base_dir:
        return ()
    return tuple(seg for seg in base_dir.split("/") if seg)


def _check_segment_limit(
    segments: tuple[str, ...] | list[str],
    max_segments: int,
    label: str,
    raw_href: str,
) -> None:
    if len(segments) > max_segments:
        msg = f"EPUB {label} exceeds {max_segments} segments: {_err_repr(raw_href)}"
        raise EpubError(msg)


def _resolve_segments(
    base_segments: tuple[str, ...],
    decoded_path: str,
    raw_href: str,
    context: str,
    limits: EpubLimits = DEFAULT_EPUB_LIMITS,
) -> str:
    _check_segment_limit(
        base_segments, limits.max_path_segments, f"{context} base path", raw_href
    )
    raw_segments = decoded_path.split("/")
    _check_segment_limit(
        raw_segments, limits.max_path_segments, f"{context} path", raw_href
    )
    if any(seg == "" for seg in raw_segments):
        msg = f"Ambiguous EPUB {context} path: {_err_repr(raw_href)}"
        raise EpubError(msg)

    stack = list(base_segments)
    for seg in raw_segments:
        if seg == ".":
            continue
        if seg == "..":
            if not stack:
                msg = f"Path traversal escapes EPUB archive in {context}: {_err_repr(raw_href)}"
                raise EpubError(msg)
            stack.pop()
        else:
            stack.append(seg)
            _check_segment_limit(
                stack, limits.max_path_segments, f"{context} resolved path", raw_href
            )

    if not stack:
        msg = f"EPUB {context} resolves to archive root: {_err_repr(raw_href)}"
        raise EpubError(msg)
    resolved = "/".join(stack)
    if len(resolved.encode("utf-8")) > limits.max_path_bytes:
        msg = (
            f"EPUB {context} resolved path exceeds {limits.max_path_bytes}-byte limit: "
            f"{_err_repr(raw_href)}"
        )
        raise EpubError(msg)
    return resolved


def _safe_urlsplit(url: str) -> urllib.parse.SplitResult | None:
    try:
        return urllib.parse.urlsplit(url)
    except ValueError:
        return None


def _resolve_internal_href(  # noqa: PLR0913
    base_segments: tuple[str, ...],
    raw_href: str,
    *,
    current_path: str = "",
    allow_fragment: bool = True,
    context: str = "reference",
    limits: EpubLimits = DEFAULT_EPUB_LIMITS,
) -> tuple[str, str]:
    cleaned = (raw_href or "").strip()
    if not cleaned or _contains_control_or_backslash(cleaned):
        msg = f"Empty or unsafe EPUB {context} path: {_err_repr(raw_href)}"
        raise EpubError(msg)
    if len(cleaned.encode("utf-8")) > limits.max_path_bytes * 2:
        msg = (
            f"EPUB {context} path exceeds {limits.max_path_bytes * 2}-byte limit: "
            f"{_err_repr(raw_href)}"
        )
        raise EpubError(msg)

    path_part, has_frag, fragment = cleaned.partition("#")
    if has_frag and not allow_fragment:
        msg = f"Unexpected URL fragment in EPUB {context}: {_err_repr(raw_href)}"
        raise EpubError(msg)

    parsed = _safe_urlsplit(path_part)
    if (
        parsed is None
        or parsed.scheme
        or parsed.netloc
        or parsed.query
        or path_part.startswith(("/", "//"))
    ):
        msg = f"Unsafe or external URL in EPUB {context}: {_err_repr(raw_href)}"
        raise EpubError(msg)

    decoded_frag = urllib.parse.unquote(fragment) if has_frag else ""
    if _contains_control_or_backslash(decoded_frag):
        msg = f"Unsafe characters in EPUB {context} fragment: {_err_repr(raw_href)}"
        raise EpubError(msg)

    if path_part == "" and has_frag and current_path:
        return current_path, decoded_frag

    decoded_path = urllib.parse.unquote(path_part)
    if (
        not decoded_path
        or _contains_control_or_backslash(decoded_path)
        or decoded_path.startswith("/")
        or (len(decoded_path) >= 2 and decoded_path[1] == ":")  # noqa: PLR2004
    ):
        msg = f"Unsafe EPUB {context} path: {_err_repr(raw_href)}"
        raise EpubError(msg)

    return (
        _resolve_segments(base_segments, decoded_path, raw_href, context, limits),
        decoded_frag,
    )


def _validate_chapter_link(
    base_segments: tuple[str, ...],
    raw_href: str,
    current_path: str,
    limits: EpubLimits = DEFAULT_EPUB_LIMITS,
) -> None:
    cleaned = (raw_href or "").strip()
    if not cleaned:
        return
    if _contains_control_or_backslash(cleaned):
        msg = f"Unsafe characters in chapter link: {_err_repr(raw_href)}"
        raise EpubError(msg)
    if cleaned.startswith("#"):
        if _contains_control_or_backslash(urllib.parse.unquote(cleaned)):
            msg = f"Unsafe characters in chapter link: {_err_repr(raw_href)}"
            raise EpubError(msg)
        return
    parsed = _safe_urlsplit(cleaned)
    if parsed is None:
        msg = f"Malformed URL in EPUB chapter link: {_err_repr(raw_href)}"
        raise EpubError(msg)
    if parsed.scheme:
        if parsed.scheme.lower() in _SAFE_PROSE_SCHEMES:
            return
        msg = f"Unsafe URL scheme in EPUB chapter link: {_err_repr(raw_href)}"
        raise EpubError(msg)
    if cleaned.startswith("//"):
        msg = (
            f"Unsafe protocol-relative URL in EPUB chapter link: {_err_repr(raw_href)}"
        )
        raise EpubError(msg)
    _resolve_internal_href(
        base_segments,
        cleaned,
        current_path=current_path,
        context="chapter link",
        limits=limits,
    )


# -- XXE-safe bounded XML parser ----------------------------------------------


def _is_allowed_doctype(
    name: str,
    sysid: str | None,
    pubid: str | None,
) -> bool:
    if name.lower() not in {"html", "ncx", "svg"}:
        return False
    if pubid and not any(
        pubid.startswith(prefix) for prefix in _ALLOWED_PUBLIC_DOCTYPES
    ):
        return False
    if not sysid:
        return True
    parsed = _safe_urlsplit(sysid)
    if parsed is None or parsed.scheme not in {"http", "https"}:
        return False
    try:
        return parsed.hostname in _ALLOWED_DOCTYPE_HOSTS
    except ValueError:
        return False


def _split_qname(qname: str) -> tuple[str, str]:
    if _NS_SEP in qname:
        ns, _, local = qname.partition(_NS_SEP)
        return ns, local
    return "", qname


class _XmlTreeBuilder:
    """Bounded, XXE-safe Expat tree builder."""

    def __init__(
        self,
        label: str,
        limits: EpubLimits,
        *,
        allow_doctype: bool,
        allow_html_entities: bool,
        max_nodes: int,
    ):
        self.label = label
        self.limits = limits
        self.allow_doctype = allow_doctype
        self.allow_html_entities = allow_html_entities
        self.max_nodes = max_nodes
        self.stack: list[_XmlNode] = []
        self.roots: list[_XmlNode] = []
        self.node_count = 0
        self.text_chars = 0
        self.ns_decl_count = 0
        self._ns_intern: dict[str, str] = {}
        self._intern: dict[str, str] = {}
        self._ns_key_intern: dict[tuple[str, str], tuple[str, str]] = {}

    def _intern_ns(self, value: str) -> str:
        return self._ns_intern.setdefault(value, value)

    def _intern_str(self, value: str) -> str:
        if value in self._intern:
            return self._intern[value]
        if len(self._intern) < _XML_INTERN_LIMIT:
            self._intern[value] = value
        return value

    def _intern_ns_attr_key(self, ns: str, local: str) -> tuple[str, str]:
        key = (self._intern_ns(ns), local)
        cached = self._ns_key_intern.get(key)
        if cached is not None:
            return cached
        if len(self._ns_key_intern) < _XML_INTERN_LIMIT:
            self._ns_key_intern[key] = key
        return key

    def on_start_namespace(self, prefix: str | None, uri: str | None) -> None:
        self.ns_decl_count += 1
        if self.ns_decl_count > self.limits.max_xml_ns_decls:
            msg = (
                f"EPUB XML namespace declaration count exceeds "
                f"{self.limits.max_xml_ns_decls} in {_err_repr(self.label)}"
            )
            raise EpubError(msg)
        if (
            prefix is not None
            and len(prefix.encode("utf-8")) > self.limits.max_xml_ns_bytes
        ):
            msg = (
                f"EPUB XML namespace prefix exceeds {self.limits.max_xml_ns_bytes}-byte "
                f"limit in {_err_repr(self.label)}"
            )
            raise EpubError(msg)
        if uri is not None and len(uri.encode("utf-8")) > self.limits.max_xml_ns_bytes:
            msg = (
                f"EPUB XML namespace URI exceeds {self.limits.max_xml_ns_bytes}-byte "
                f"limit in {_err_repr(self.label)}"
            )
            raise EpubError(msg)
        if uri:
            if (
                uri not in self._ns_intern
                and len(self._ns_intern) >= self.limits.max_xml_ns_uris
            ):
                msg = (
                    f"EPUB XML distinct namespace URI count exceeds "
                    f"{self.limits.max_xml_ns_uris} in {_err_repr(self.label)}"
                )
                raise EpubError(msg)
            self._intern_ns(uri)

    def forbid_dtd(self, *_args) -> None:
        msg = f"XML DTD/entity declarations are not allowed in {_err_repr(self.label)}"
        raise EpubError(msg)

    def on_doctype(self, name, sysid, pubid, has_internal_subset) -> None:
        if not self.allow_doctype:
            msg = f"XML DOCTYPE is not allowed in {_err_repr(self.label)}"
            raise EpubError(msg)
        if has_internal_subset:
            msg = f"XML internal DTD subset is not allowed in {_err_repr(self.label)}"
            raise EpubError(msg)
        if not _is_allowed_doctype(name, sysid, pubid):
            msg = (
                f"Disallowed XML DOCTYPE in {_err_repr(self.label)}: {_err_repr(name)}"
            )
            raise EpubError(msg)

    def on_external_entity(self, *_args) -> None:
        msg = f"External XML entity reference is not allowed in {_err_repr(self.label)}"
        raise EpubError(msg)

    def on_skipped_entity(self, entity_name: str, is_parameter_entity: int) -> None:
        if is_parameter_entity or not self.allow_html_entities:
            msg = (
                f"Unsupported XML entity {_err_repr('&' + entity_name + ';')} "
                f"in {_err_repr(self.label)}"
            )
            raise EpubError(msg)
        resolved = html.entities.html5.get(f"{entity_name};")
        if resolved is None:
            cp = html.entities.name2codepoint.get(entity_name)
            resolved = chr(cp) if cp is not None else None
        if resolved is None:
            msg = (
                f"Unknown XML entity {_err_repr('&' + entity_name + ';')} "
                f"in {_err_repr(self.label)}"
            )
            raise EpubError(msg)
        self.on_char_data(resolved)

    def _parse_node_attrs(
        self,
        raw_attrs: dict[str, str],
    ) -> tuple[Mapping[str, str], dict[tuple[str, str], str] | None]:
        if not raw_attrs:
            return _EMPTY_ATTRS, None
        attrs: dict[str, str] | None = None
        ns_attrs: dict[tuple[str, str], str] | None = None
        for attr_qname, attr_val in raw_attrs.items():
            if len(attr_qname) > self.limits.max_xml_attr_bytes:
                msg = (
                    f"EPUB XML attribute name exceeds limit in {_err_repr(self.label)}"
                )
                raise EpubError(msg)
            if len(attr_val) > self.limits.max_xml_attr_bytes:
                msg = (
                    f"EPUB XML attribute value exceeds limit in {_err_repr(self.label)}"
                )
                raise EpubError(msg)
            attr_ns, attr_local = _split_qname(attr_qname)
            interned_local = self._intern_str(attr_local)
            if attr_ns:
                if ns_attrs is None:
                    ns_attrs = {}
                ns_attrs[self._intern_ns_attr_key(attr_ns, interned_local)] = attr_val
            else:
                if attrs is None:
                    attrs = {}
                attrs[interned_local] = attr_val
        return (_EMPTY_ATTRS if attrs is None else attrs), ns_attrs

    def on_start_element(self, qname: str, raw_attrs: dict[str, str]) -> None:
        self.node_count += 1
        if self.node_count > self.max_nodes:
            msg = f"EPUB XML element count exceeds limit in {_err_repr(self.label)}"
            raise EpubError(msg)
        if len(self.stack) + 1 > self.limits.max_xml_depth:
            msg = (
                f"EPUB XML nesting depth exceeds {self.limits.max_xml_depth} "
                f"in {_err_repr(self.label)}"
            )
            raise EpubError(msg)
        if len(qname) > self.limits.max_xml_attr_bytes:
            msg = f"EPUB XML element name exceeds limit in {_err_repr(self.label)}"
            raise EpubError(msg)
        if len(raw_attrs) > self.limits.max_xml_attrs_per_node:
            msg = f"EPUB XML attribute count exceeds limit in {_err_repr(self.label)}"
            raise EpubError(msg)
        attrs, ns_attrs = self._parse_node_attrs(raw_attrs)
        ns, local = _split_qname(qname)
        node = _XmlNode(self._intern_ns(ns), self._intern_str(local), attrs, ns_attrs)
        if self.stack:
            self.stack[-1].children.append(node)
        else:
            self.roots.append(node)
        self.stack.append(node)

    def on_end_element(self, _qname: str) -> None:
        if self.stack:
            self.stack.pop()

    def on_char_data(self, chunk: str) -> None:
        self.text_chars += len(chunk)
        if self.text_chars > self.limits.max_xml_text_bytes:
            msg = f"EPUB XML text volume exceeds limit in {_err_repr(self.label)}"
            raise EpubError(msg)
        if self.stack and chunk:
            self.stack[-1].children.append(chunk)


def _feed_expat_parser(parser, data: bytes, label: str) -> None:
    try:
        offset = 0
        while offset < len(data):
            parser.Parse(data[offset : offset + _CHUNK_BYTES], False)  # noqa: FBT003
            if len(parser.intern) > _XML_INTERN_LIMIT:
                parser.intern.clear()
            offset += _CHUNK_BYTES
        parser.Parse(b"", True)  # noqa: FBT003
    except EpubError:
        raise
    except xml.parsers.expat.ExpatError as exc:
        msg = f"Malformed XML in {_err_repr(label)}: {exc}"
        raise EpubError(msg) from exc


def _parse_xml_bytes(  # noqa: PLR0913
    data: bytes,
    label: str,
    limits: EpubLimits,
    *,
    allow_doctype: bool = False,
    allow_html_entities: bool = False,
    node_budget_remaining: int | None = None,
) -> tuple[_XmlNode, int]:
    """Parse XML safely with Expat: no external entities, no DTD subsets, bounded work."""
    if len(data) > limits.max_xml_bytes:
        msg = f"EPUB XML {_err_repr(label)} exceeds {limits.max_xml_bytes:,}-byte limit"
        raise EpubError(msg)
    if not data.strip():
        msg = f"EPUB XML {_err_repr(label)} is empty"
        raise EpubError(msg)

    max_nodes = limits.max_xml_nodes
    if node_budget_remaining is not None:
        max_nodes = min(max_nodes, node_budget_remaining)

    builder = _XmlTreeBuilder(
        label,
        limits,
        allow_doctype=allow_doctype,
        allow_html_entities=allow_html_entities,
        max_nodes=max_nodes,
    )
    parser = xml.parsers.expat.ParserCreate(namespace_separator=_NS_SEP)
    parser.SetParamEntityParsing(xml.parsers.expat.XML_PARAM_ENTITY_PARSING_NEVER)
    if allow_html_entities:
        # Expat invokes SkippedEntityHandler for undeclared named HTML entities
        # in element text (e.g. <p>&mdash;</p>), but silently drops undeclared
        # entities inside attribute values (e.g. alt="&mdash;") without calling
        # SkippedEntityHandler. We intentionally avoid regex pre-rewriting or
        # internal DTD subsets so CDATA/comments and XXE guards stay intact.
        parser.UseForeignDTD(True)  # noqa: FBT003 — Expat C API takes positional bool
    if hasattr(parser, "SetBillionLaughsAttackProtectionMaximumAmplification"):
        parser.SetBillionLaughsAttackProtectionMaximumAmplification(2.0)

    parser.StartDoctypeDeclHandler = builder.on_doctype
    parser.EntityDeclHandler = builder.forbid_dtd
    parser.UnparsedEntityDeclHandler = builder.forbid_dtd
    parser.NotationDeclHandler = builder.forbid_dtd
    parser.ElementDeclHandler = builder.forbid_dtd
    parser.AttlistDeclHandler = builder.forbid_dtd
    parser.ExternalEntityRefHandler = builder.on_external_entity
    parser.SkippedEntityHandler = builder.on_skipped_entity
    parser.StartNamespaceDeclHandler = builder.on_start_namespace
    parser.StartElementHandler = builder.on_start_element
    parser.EndElementHandler = builder.on_end_element
    parser.CharacterDataHandler = builder.on_char_data

    _feed_expat_parser(parser, data, label)

    if len(builder.roots) != 1:
        msg = f"Malformed XML root in {_err_repr(label)}"
        raise EpubError(msg)
    return builder.roots[0], builder.node_count


def _iter_elements(root: _XmlNode):
    """Iterative pre-order traversal of XML elements (never hits recursion limit)."""
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(
            child for child in reversed(node.children) if isinstance(child, _XmlNode)
        )


def _node_text(
    root: _XmlNode,
    *,
    skip_tags: frozenset[str] = frozenset(),
) -> str:
    """Iterative text extraction from an XML subtree."""
    parts: list[str] = []
    stack: list[_XmlNode | str] = [root]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            parts.append(item)
        elif item is root or item.local not in skip_tags:
            stack.extend(reversed(item.children))
    return " ".join("".join(parts).split())


def _html_node_text(root: _XmlNode) -> str:
    """Extract normalized text while omitting ``_SKIP_HTML_TAGS`` descendants."""
    return _node_text(root, skip_tags=_SKIP_HTML_TAGS)


def _child_elements(node: _XmlNode, local: str | None = None) -> list[_XmlNode]:
    out = [c for c in node.children if isinstance(c, _XmlNode)]
    if local is None:
        return out
    return [c for c in out if c.local == local]


# -- EPUB package & TOC parsing -----------------------------------------------


def _parse_xml_member(
    reader: _ArchiveReader,
    path: str,
    *,
    allow_doctype: bool = False,
    allow_html_entities: bool = False,
) -> _XmlNode:
    data = reader.read_member(path, max_bytes=reader.limits.max_xml_bytes)
    reader.total_xml_bytes += len(data)
    if reader.total_xml_bytes > reader.limits.max_total_xml_bytes:
        msg = (
            "EPUB aggregate XML size exceeds "
            f"{reader.limits.max_total_xml_bytes:,}-byte limit"
        )
        raise EpubError(msg)
    remaining = max(0, reader.limits.max_total_xml_nodes - reader.total_xml_nodes)
    root, nodes = _parse_xml_bytes(
        data,
        path,
        reader.limits,
        allow_doctype=allow_doctype,
        allow_html_entities=allow_html_entities,
        node_budget_remaining=remaining,
    )
    reader.total_xml_nodes += nodes
    return root


def _validate_mimetype(reader: _ArchiveReader) -> None:
    if "mimetype" not in reader.members:
        return
    raw = reader.read_member("mimetype", max_bytes=256)
    try:
        value = raw.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        msg = "Invalid EPUB mimetype entry"
        raise EpubError(msg) from exc
    if value != EPUB_MEDIA_TYPE:
        msg = f"Invalid EPUB mimetype {_err_repr(value)} (expected {EPUB_MEDIA_TYPE!r})"
        raise EpubError(msg)


def _validate_encryption_method(elem: _XmlNode) -> None:
    alg = (elem.attrs.get("Algorithm") or "").strip()
    if alg not in _ALLOWED_FONT_OBFUSCATION_ALGORITHMS:
        msg = (
            "Encrypted or DRM-protected EPUB content is not supported "
            f"({_err_repr(alg) if alg else 'unknown'})"
        )
        raise EpubError(msg)


def _validate_encrypted_data(elem: _XmlNode, limits: EpubLimits) -> list[str]:
    methods = _child_elements(elem, "EncryptionMethod")
    if not methods:
        msg = "EncryptedData missing EncryptionMethod in META-INF/encryption.xml"
        raise EpubError(msg)
    for method in methods:
        _validate_encryption_method(method)
    refs = [
        ref
        for cipher_data in _child_elements(elem, "CipherData")
        for ref in _child_elements(cipher_data, "CipherReference")
    ]
    if not refs:
        msg = "EncryptedData missing CipherReference in META-INF/encryption.xml"
        raise EpubError(msg)
    paths: list[str] = []
    for ref in refs:
        uri = (ref.attrs.get("URI") or "").strip()
        if not uri:
            msg = "EncryptedData CipherReference missing URI in META-INF/encryption.xml"
            raise EpubError(msg)
        resolved, _ = _resolve_internal_href(
            (),
            uri,
            allow_fragment=False,
            context="encryption CipherReference",
            limits=limits,
        )
        paths.append(resolved)
    return paths


def _check_encryption(reader: _ArchiveReader) -> list[str]:
    if reader.find_member_ci("meta-inf/rights.xml") is not None:
        msg = "DRM-protected EPUB content (META-INF/rights.xml) is not supported"
        raise EpubError(msg)
    enc_path = reader.find_member_ci("meta-inf/encryption.xml")
    if enc_path is None:
        return []
    root = _parse_xml_member(reader, enc_path)
    obfuscated_paths: list[str] = []
    for elem in _iter_elements(root):
        if elem.local == "EncryptedKey":
            msg = "EncryptedKey in META-INF/encryption.xml is not supported"
            raise EpubError(msg)
        if elem.local == "EncryptionMethod":
            _validate_encryption_method(elem)
        elif elem.local == "EncryptedData":
            obfuscated_paths.extend(_validate_encrypted_data(elem, reader.limits))
    return obfuscated_paths


def _item_allows_font(item: _ManifestItem, suffix: str) -> bool:
    if item.media_type:
        if item.media_type.startswith("font/") or item.media_type in _FONT_MEDIA_TYPES:
            return True
        if item.media_type not in {"application/octet-stream", "binary/octet-stream"}:
            return False
    return suffix in _FONT_EXTENSIONS


def _is_font_resource(
    path: str,
    manifest_by_lower_path: dict[str, list[_ManifestItem]],
    protected_lower_paths: set[str],
) -> bool:
    lowered = path.lower()
    if lowered in protected_lower_paths:
        return False
    items = manifest_by_lower_path.get(lowered)
    suffix = PurePosixPath(path).suffix.lower()
    if items:
        return all(_item_allows_font(item, suffix) for item in items)
    return suffix in _FONT_EXTENSIONS


def _verify_font_obfuscation_targets(
    obfuscated_paths: list[str],
    manifest: dict[str, _ManifestItem],
    *,
    protected_paths: set[str] | frozenset[str] = frozenset(),
) -> None:
    if not obfuscated_paths:
        return
    protected_lower_paths = {p.lower() for p in protected_paths if p}
    manifest_by_lower_path: dict[str, list[_ManifestItem]] = {}
    for item in manifest.values():
        manifest_by_lower_path.setdefault(item.path.lower(), []).append(item)
    for path in obfuscated_paths:
        if not _is_font_resource(path, manifest_by_lower_path, protected_lower_paths):
            msg = (
                "Encrypted or obfuscated non-font EPUB resource is not supported: "
                f"{_err_repr(path)}"
            )
            raise EpubError(msg)


def _find_opf_path(reader: _ArchiveReader) -> str:
    root = _parse_xml_member(reader, "META-INF/container.xml")
    if root.local != "container":
        msg = "Invalid META-INF/container.xml root element"
        raise EpubError(msg)
    fallback = ""
    for elem in _iter_elements(root):
        if elem.local == "rootfile":
            full_path = elem.attrs.get("full-path") or ""
            media_type = (elem.attrs.get("media-type") or "").strip().lower()
            resolved, _ = _resolve_internal_href(
                (),
                full_path,
                allow_fragment=False,
                context="container rootfile",
                limits=reader.limits,
            )
            if media_type in ("", "application/oebps-package+xml"):
                return resolved
            fallback = fallback or resolved
    if fallback:
        return fallback
    msg = "META-INF/container.xml does not declare a rootfile"
    raise EpubError(msg)


def _extract_opf_metadata(
    meta_node: _XmlNode, epub_version: str
) -> tuple[EpubMetadata, str]:
    values: dict[str, str] = {}
    creators: list[str] = []
    subjects: list[str] = []
    cover_id = ""
    stack = list(reversed(_child_elements(meta_node)))
    while stack:
        meta = stack.pop()
        if meta.ns == _DC_NS or meta.local in _DC_FIELDS:
            if meta.local in _DC_FIELDS and (text := _node_text(meta)):
                if meta.local == "creator":
                    creators.append(text)
                elif meta.local == "subject":
                    subjects.append(text)
                elif meta.local not in values:
                    values[meta.local] = text
            continue
        if meta.local == "meta" and meta.attrs.get("name") == "cover":
            cover_id = (meta.attrs.get("content") or "").strip()
            continue
        stack.extend(c for c in reversed(meta.children) if isinstance(c, _XmlNode))

    return (
        EpubMetadata(
            title=values.get("title", ""),
            creators=tuple(creators),
            language=values.get("language", ""),
            identifier=values.get("identifier", ""),
            publisher=values.get("publisher", ""),
            date=values.get("date", ""),
            description=values.get("description", ""),
            subjects=tuple(subjects),
            rights=values.get("rights", ""),
            epub_version=epub_version,
        ),
        cover_id,
    )


def _extract_opf_manifest(
    manifest_node: _XmlNode,
    opf_dir_segments: tuple[str, ...],
    opf_path: str,
    limits: EpubLimits,
) -> dict[str, _ManifestItem]:
    manifest: dict[str, _ManifestItem] = {}
    for item in _child_elements(manifest_node, "item"):
        if len(manifest) >= limits.max_manifest_items:
            msg = (
                f"EPUB manifest exceeds {limits.max_manifest_items} items in "
                f"{_err_repr(opf_path)}"
            )
            raise EpubError(msg)
        item_id = (item.attrs.get("id") or "").strip()
        href = item.attrs.get("href") or ""
        media_type = (item.attrs.get("media-type") or "").strip().lower()
        props = frozenset(
            p.lower() for p in (item.attrs.get("properties") or "").split() if p
        )
        if not item_id or not href:
            msg = f"Manifest item missing id or href in {_err_repr(opf_path)}"
            raise EpubError(msg)
        if item_id in manifest:
            msg = f"Duplicate manifest item id {_err_repr(item_id)} in {_err_repr(opf_path)}"
            raise EpubError(msg)
        resolved, _ = _resolve_internal_href(
            opf_dir_segments,
            href,
            allow_fragment=False,
            context="manifest item",
            limits=limits,
        )
        manifest[item_id] = _ManifestItem(
            item_id=item_id,
            path=resolved,
            media_type=media_type,
            properties=props,
        )
    return manifest


def _extract_opf_spine(
    spine_node: _XmlNode,
    opf_path: str,
    max_spine_items: int,
) -> tuple[list[str], str]:
    toc_id = (spine_node.attrs.get("toc") or "").strip()
    spine_ids: list[str] = []
    seen_idrefs: set[str] = set()
    for itemref in _child_elements(spine_node, "itemref"):
        if len(spine_ids) >= max_spine_items:
            msg = f"EPUB spine exceeds {max_spine_items} items"
            raise EpubError(msg)
        if idref := (itemref.attrs.get("idref") or "").strip():
            if idref in seen_idrefs:
                msg = f"Duplicate spine itemref {_err_repr(idref)} in {_err_repr(opf_path)}"
                raise EpubError(msg)
            seen_idrefs.add(idref)
            spine_ids.append(idref)
    if not spine_ids:
        msg = f"EPUB package {_err_repr(opf_path)} has an empty spine"
        raise EpubError(msg)
    return spine_ids, toc_id


def _resolve_special_items(
    manifest: dict[str, _ManifestItem],
    cover_id: str,
    toc_id: str,
) -> tuple[str, str, str]:
    cover_path = ""
    nav_path = ""
    ncx_path = ""
    for item in manifest.values():
        if "cover-image" in item.properties and not cover_path:
            cover_path = item.path
        if "nav" in item.properties and not nav_path:
            nav_path = item.path
        if item.media_type == "application/x-dtbncx+xml" and not ncx_path:
            ncx_path = item.path

    if not cover_path and cover_id and cover_id in manifest:
        cover_path = manifest[cover_id].path
    if toc_id and toc_id in manifest:
        ncx_path = manifest[toc_id].path
    return cover_path, nav_path, ncx_path


def _parse_opf(
    reader: _ArchiveReader,
    opf_path: str,
) -> tuple[EpubMetadata, dict[str, _ManifestItem], list[_ManifestItem], str, str]:
    root = _parse_xml_member(reader, opf_path)
    if root.local != "package":
        msg = f"Invalid OPF package root in {_err_repr(opf_path)}"
        raise EpubError(msg)
    opf_dir_segments = _split_dir_segments(posixpath.dirname(opf_path))
    epub_version = (root.attrs.get("version") or "").strip()

    metadata = EpubMetadata(epub_version=epub_version)
    cover_id = ""
    manifest: dict[str, _ManifestItem] = {}
    spine_ids: list[str] = []
    toc_id = ""

    for child in _child_elements(root):
        if child.local == "metadata":
            metadata, cover_id = _extract_opf_metadata(child, epub_version)
        elif child.local == "manifest":
            manifest = _extract_opf_manifest(
                child, opf_dir_segments, opf_path, reader.limits
            )
        elif child.local == "spine":
            spine_ids, toc_id = _extract_opf_spine(
                child, opf_path, reader.limits.max_spine_items
            )

    if not spine_ids:
        msg = f"EPUB package {_err_repr(opf_path)} has an empty spine"
        raise EpubError(msg)

    spine_items: list[_ManifestItem] = []
    seen_spine_paths: set[str] = set()
    for idref in spine_ids:
        item = manifest.get(idref)
        if item is None:
            msg = f"EPUB spine references unknown manifest item {_err_repr(idref)}"
            raise EpubError(msg)
        if item.path in seen_spine_paths:
            msg = f"Duplicate spine resource path {_err_repr(item.path)} in {_err_repr(opf_path)}"
            raise EpubError(msg)
        seen_spine_paths.add(item.path)
        spine_items.append(item)

    cover_path, nav_path, ncx_path = _resolve_special_items(manifest, cover_id, toc_id)
    metadata = EpubMetadata(
        title=metadata.title,
        creators=metadata.creators,
        language=metadata.language,
        identifier=metadata.identifier,
        publisher=metadata.publisher,
        date=metadata.date,
        description=metadata.description,
        subjects=metadata.subjects,
        rights=metadata.rights,
        epub_version=metadata.epub_version,
        cover_path=cover_path,
    )
    return metadata, manifest, spine_items, nav_path, ncx_path


def _extract_ncx_point(
    node: _XmlNode,
    ncx_dir_segments: tuple[str, ...],
    depth: int,
    limits: EpubLimits,
) -> EpubTocEntry | None:
    label = ""
    for child in _child_elements(node, "navLabel"):
        for text_el in _child_elements(child, "text"):
            if label := _node_text(text_el):
                break
        if label:
            break
    href = ""
    frag = ""
    content_el = next(iter(_child_elements(node, "content")), None)
    if content_el is not None:
        raw_src = content_el.attrs.get("src") or ""
        if raw_src.strip():
            href, frag = _resolve_internal_href(
                ncx_dir_segments, raw_src, context="NCX TOC", limits=limits
            )
    if not label and not href:
        return None
    title = _cap_label(label or href, limits.max_label_chars)
    return EpubTocEntry(title=title, href=href, fragment=frag, depth=depth)


def _parse_ncx_toc(reader: _ArchiveReader, ncx_path: str) -> list[EpubTocEntry]:
    root = _parse_xml_member(reader, ncx_path, allow_doctype=True)
    ncx_dir_segments = _split_dir_segments(posixpath.dirname(ncx_path))
    nav_map = next(iter(_child_elements(root, "navMap")), None)
    if nav_map is None:
        return []

    entries: list[EpubTocEntry] = []
    stack: list[tuple[_XmlNode, int]] = [
        (np, 1) for np in reversed(_child_elements(nav_map, "navPoint"))
    ]
    while stack:
        node, depth = stack.pop()
        if entry := _extract_ncx_point(node, ncx_dir_segments, depth, reader.limits):
            if len(entries) >= reader.limits.max_toc_entries:
                msg = f"EPUB TOC exceeds {reader.limits.max_toc_entries} entries"
                raise EpubError(msg)
            entries.append(entry)
        stack.extend(
            (child_np, depth + 1)
            for child_np in reversed(_child_elements(node, "navPoint"))
        )
    return entries


def _is_toc_nav(nav_el: _XmlNode) -> bool:
    epub_type = (
        nav_el.get_ns_attr(_OPS_NS, "type") or nav_el.attrs.get("type") or ""
    ).lower()
    if "toc" in epub_type.split():
        return True
    return (nav_el.attrs.get("role") or "").lower() == "doc-toc"


def _extract_nav_item(
    li: _XmlNode,
    nav_dir_segments: tuple[str, ...],
    nav_path: str,
    depth: int,
    limits: EpubLimits,
) -> tuple[EpubTocEntry | None, list[_XmlNode]]:
    link_el = None
    label_el = None
    child_ols: list[_XmlNode] = []
    for child in _child_elements(li):
        if child.local == "a" and link_el is None:
            link_el = child
        elif child.local == "span" and label_el is None:
            label_el = child
        elif child.local == "ol":
            child_ols.append(child)

    href = ""
    frag = ""
    label = ""
    if link_el is not None:
        label = _html_node_text(link_el)
        if raw_href := (link_el.attrs.get("href") or "").strip():
            href, frag = _resolve_internal_href(
                nav_dir_segments,
                raw_href,
                current_path=nav_path,
                context="EPUB3 nav TOC",
                limits=limits,
            )
    elif label_el is not None:
        label = _html_node_text(label_el)

    entry = (
        EpubTocEntry(
            title=_cap_label(label or href, limits.max_label_chars),
            href=href,
            fragment=frag,
            depth=depth,
        )
        if (label or href)
        else None
    )
    return entry, child_ols


def _parse_nav_toc(reader: _ArchiveReader, nav_path: str) -> list[EpubTocEntry]:
    root = _parse_xml_member(
        reader, nav_path, allow_doctype=True, allow_html_entities=True
    )
    nav_dir_segments = _split_dir_segments(posixpath.dirname(nav_path))
    navs = [el for el in _iter_elements(root) if el.local == "nav"]
    if not navs:
        return []
    toc_nav = next((n for n in navs if _is_toc_nav(n)), navs[0])
    top_ol = next((el for el in _iter_elements(toc_nav) if el.local == "ol"), None)
    if top_ol is None:
        return []

    entries: list[EpubTocEntry] = []
    stack: list[tuple[_XmlNode, int]] = [
        (li, 1) for li in reversed(_child_elements(top_ol, "li"))
    ]
    while stack:
        li, depth = stack.pop()
        entry, child_ols = _extract_nav_item(
            li, nav_dir_segments, nav_path, depth, reader.limits
        )
        if entry is not None:
            if len(entries) >= reader.limits.max_toc_entries:
                msg = f"EPUB TOC exceeds {reader.limits.max_toc_entries} entries"
                raise EpubError(msg)
            entries.append(entry)

        for ol in reversed(child_ols):
            stack.extend(
                (sub_li, depth + 1) for sub_li in reversed(_child_elements(ol, "li"))
            )
    return entries


# -- chapter & image/diagram extraction ---------------------------------------


def _validate_embedded_node_urls(
    node: _XmlNode,
    base_segments: tuple[str, ...],
    current_path: str,
    limits: EpubLimits,
) -> None:
    if node.local == "a":
        seen: set[str] = set()
        for raw_val in node.iter_attrs_by_local("href"):
            if (raw := raw_val.strip()) and raw not in seen:
                seen.add(raw)
                _validate_chapter_link(base_segments, raw, current_path, limits)
    if node.local == "object" and (obj_data := (node.attrs.get("data") or "").strip()):
        _resolve_internal_href(
            base_segments,
            obj_data,
            current_path=current_path,
            context="object data",
            limits=limits,
        )
    if node.local == "img" and (src := (node.attrs.get("src") or "").strip()):
        _resolve_internal_href(
            base_segments,
            src,
            current_path=current_path,
            context="image src",
            limits=limits,
        )


def _svg_image_href(
    el: _XmlNode,
    chapter_dir_segments: tuple[str, ...],
    chapter_path: str,
    limits: EpubLimits,
) -> str:
    candidates: list[str] = []
    seen_raw: set[str] = set()

    def _add_candidate(raw: str | None) -> None:
        val = (raw or "").strip()
        if val and val not in seen_raw:
            seen_raw.add(val)
            candidates.append(val)

    _add_candidate(el.get_ns_attr(_XLINK_NS, "href"))
    _add_candidate(el.attrs.get("href"))
    _add_candidate(el.attrs.get("xlink:href"))
    for raw_val in el.iter_attrs_by_local("href"):
        _add_candidate(raw_val)

    first_resolved = ""
    for raw in candidates:
        resolved, _ = _resolve_internal_href(
            chapter_dir_segments,
            raw,
            current_path=chapter_path,
            context="SVG image",
            limits=limits,
        )
        if not first_resolved:
            first_resolved = resolved
    return first_resolved


def _validate_svg_subtree_urls(
    root: _XmlNode,
    chapter_dir_segments: tuple[str, ...],
    chapter_path: str,
    limits: EpubLimits,
) -> None:
    stack: list[_XmlNode] = [
        c for c in reversed(root.children) if isinstance(c, _XmlNode)
    ]
    while stack:
        el = stack.pop()
        _validate_embedded_node_urls(el, chapter_dir_segments, chapter_path, limits)
        if el.local == "image":
            _svg_image_href(el, chapter_dir_segments, chapter_path, limits)
        stack.extend(c for c in reversed(el.children) if isinstance(c, _XmlNode))


def _svg_details(
    svg_node: _XmlNode,
    chapter_dir_segments: tuple[str, ...],
    chapter_path: str,
    limits: EpubLimits,
) -> tuple[str, str, str]:
    """Extract (source, caption/title, alt/desc) from an inline ``<svg>``."""
    title_parts: list[str] = []
    desc_parts: list[str] = []
    text_parts: list[str] = []
    image_source = ""
    stack: list[_XmlNode] = [svg_node]
    while stack:
        el = stack.pop()
        _validate_embedded_node_urls(el, chapter_dir_segments, chapter_path, limits)
        if el.local in _SKIP_HTML_TAGS:
            _validate_svg_subtree_urls(el, chapter_dir_segments, chapter_path, limits)
            continue
        if el.local in {"title", "desc", "text", "tspan"}:
            if text := _html_node_text(el):
                target = (
                    title_parts
                    if el.local == "title"
                    else desc_parts
                    if el.local == "desc"
                    else text_parts
                )
                target.append(text)
            _validate_svg_subtree_urls(el, chapter_dir_segments, chapter_path, limits)
            continue
        if el.local == "image":
            href = _svg_image_href(el, chapter_dir_segments, chapter_path, limits)
            if href and not image_source:
                image_source = href
        stack.extend(c for c in reversed(el.children) if isinstance(c, _XmlNode))
    aria = (svg_node.attrs.get("aria-label") or "").strip()
    title = " ".join(title_parts).strip() or aria
    desc = " ".join(desc_parts).strip()
    if not desc and text_parts:
        desc = " / ".join(dict.fromkeys(text_parts))[:200]
    return image_source or "inline-svg", title, desc


def _figcaption_text(figure_node: _XmlNode) -> str:
    for el in _child_elements(figure_node, "figcaption"):
        if text := _node_text(el, skip_tags=_FIGCAPTION_SKIP_TAGS):
            return text
    return ""


def _image_marker(image: EpubImage) -> str:
    details = []
    if image.caption:
        details.append(f"caption: {image.caption}")
    if image.alt and image.alt != image.caption:
        details.append(f"alt: {image.alt}")
    suffix = f" ({'; '.join(details)})" if details else ""
    label = "Diagram" if image.kind == "diagram" else "Image"
    return f"[{label} {image.index}: {image.source}{suffix}]"


class _ChapterExtractor:
    """Iterative XHTML chapter text and image/diagram extractor."""

    def __init__(
        self,
        reader: _ArchiveReader,
        item: _ManifestItem,
        chapter_index: int,
        toc_title: str,
        state: _ExtractState,
    ):
        self.reader = reader
        self.item = item
        self.chapter_dir_segments = _split_dir_segments(posixpath.dirname(item.path))
        self.chapter_index = chapter_index
        self.toc_title = _cap_label(toc_title, reader.limits.max_label_chars)
        self.state = state
        self.doc_title = ""
        self.first_heading = ""
        self.raw_parts: list[str] = []
        self.images: list[EpubImage] = []
        self.char_count = 0
        self.paragraph = 0
        self.caption_stack: list[str] = [""]
        self._heading_depth = 0

    def _emit(self, piece: str) -> None:
        self.state.text_budget.consume(piece)
        self.raw_parts.append(piece)
        self.char_count += len(piece)

    def _next_image_index(self) -> int:
        if self.state.image_count >= self.reader.limits.max_images:
            msg = f"EPUB image count exceeds {self.reader.limits.max_images}"
            raise EpubError(msg)
        self.state.image_count += 1
        return self.state.image_count

    def _current_title(self) -> str:
        raw = (
            self.toc_title
            or self.first_heading
            or self.doc_title
            or PurePosixPath(self.item.path).name
        )
        return _cap_label(raw, self.reader.limits.max_label_chars)

    def _record_img(self, node: _XmlNode) -> None:
        max_chars = self.reader.limits.max_label_chars
        raw_src = (node.attrs.get("src") or "").strip()
        resolved_src = ""
        in_archive = False
        if raw_src:
            resolved_src, _ = _resolve_internal_href(
                self.chapter_dir_segments,
                raw_src,
                current_path=self.item.path,
                context="image src",
                limits=self.reader.limits,
            )
            in_archive = resolved_src in self.reader.members
        alt = _cap_label(" ".join((node.attrs.get("alt") or "").split()), max_chars)
        title_attr = _cap_label(
            " ".join((node.attrs.get("title") or "").split()), max_chars
        )
        img = EpubImage(
            index=self._next_image_index(),
            kind="image",
            source=resolved_src or "(no src)",
            chapter_index=self.chapter_index,
            chapter_title=self._current_title(),
            chapter_path=self.item.path,
            paragraph=max(1, self.paragraph),
            char_offset=self.char_count,
            alt=alt,
            caption=self.caption_stack[-1] or title_attr,
            in_archive=in_archive,
        )
        self.images.append(img)
        self._emit(" " + _image_marker(img) + " ")

    def _record_svg(self, node: _XmlNode) -> None:
        max_chars = self.reader.limits.max_label_chars
        svg_src, svg_title, svg_desc = _svg_details(
            node, self.chapter_dir_segments, self.item.path, self.reader.limits
        )
        img = EpubImage(
            index=self._next_image_index(),
            kind="diagram",
            source=svg_src,
            chapter_index=self.chapter_index,
            chapter_title=self._current_title(),
            chapter_path=self.item.path,
            paragraph=max(1, self.paragraph),
            char_offset=self.char_count,
            alt=_cap_label(svg_desc, max_chars),
            caption=self.caption_stack[-1] or _cap_label(svg_title, max_chars),
            in_archive=(svg_src == "inline-svg") or (svg_src in self.reader.members),
        )
        self.images.append(img)
        self._emit(" " + _image_marker(img) + " ")

    def _validate_node_urls(self, node: _XmlNode) -> None:
        _validate_embedded_node_urls(
            node, self.chapter_dir_segments, self.item.path, self.reader.limits
        )

    def _extract_head_title(self, head_node: _XmlNode) -> None:
        if self.doc_title:
            return
        max_chars = self.reader.limits.max_label_chars
        for title_el in _child_elements(head_node, "title"):
            if title_text := _html_node_text(title_el):
                self.doc_title = _cap_label(title_text, max_chars)
                return

    def _enter_node(self, node: _XmlNode) -> bool:
        """Process an entering element; returns False to skip its subtree."""
        max_chars = self.reader.limits.max_label_chars
        if node.local == "head":
            self._extract_head_title(node)
            return False
        self._validate_node_urls(node)
        if node.local in _SKIP_HTML_TAGS:
            return False
        if node.local == "img":
            self._record_img(node)
            return False
        if node.local == "svg":
            self._record_svg(node)
            return False
        if node.local in _HEADING_TAGS:
            if self._heading_depth == 0 and not self.first_heading:
                self.first_heading = _cap_label(_html_node_text(node), max_chars)
            self._heading_depth += 1
        if node.local in _PARAGRAPH_COUNT_TAGS:
            self.paragraph += 1
        if node.local in _BLOCK_HTML_TAGS:
            self._emit("\n")
        if node.local == "figure":
            self.caption_stack.append(_cap_label(_figcaption_text(node), max_chars))
        return True

    def _exit_node(self, node: _XmlNode) -> None:
        if node.local in _HEADING_TAGS and self._heading_depth > 0:
            self._heading_depth -= 1
        if node.local == "figure" and len(self.caption_stack) > 1:
            self.caption_stack.pop()
        if node.local in _BLOCK_HTML_TAGS:
            self._emit("\n")

    def _finalize_chapter(self, start_used: int) -> tuple[EpubChapter, list[EpubImage]]:
        lines = [
            re.sub(r"[ \t]+", " ", line).strip()
            for line in "".join(self.raw_parts).split("\n")
        ]
        self.raw_parts.clear()
        cleaned_text = "\n".join(line for line in lines if line)
        self.state.text_budget.used = start_used
        self.state.text_budget.consume(cleaned_text)

        chapter_title = self._current_title()
        if self.images and not self.toc_title:
            self.images = [
                EpubImage(
                    index=img.index,
                    kind=img.kind,
                    source=img.source,
                    chapter_index=img.chapter_index,
                    chapter_title=chapter_title,
                    chapter_path=img.chapter_path,
                    paragraph=img.paragraph,
                    char_offset=img.char_offset,
                    alt=img.alt,
                    caption=img.caption,
                    in_archive=img.in_archive,
                )
                for img in self.images
            ]
        return (
            EpubChapter(
                index=self.chapter_index,
                title=chapter_title,
                path=self.item.path,
                text=cleaned_text,
            ),
            self.images,
        )

    def extract(self, root: _XmlNode) -> tuple[EpubChapter, list[EpubImage]]:
        start_used = self.state.text_budget.used
        stack: list[tuple[str, _XmlNode | str]] = [("enter", root)]
        while stack:
            event, payload = stack.pop()
            if event == "text":
                self._emit(payload)  # type: ignore[arg-type]
                continue
            node = payload  # type: ignore[assignment]
            if event == "exit":
                self._exit_node(node)
                continue
            if not self._enter_node(node):
                continue
            stack.append(("exit", node))
            for child in reversed(node.children):
                kind = "enter" if isinstance(child, _XmlNode) else "text"
                stack.append((kind, child))
        return self._finalize_chapter(start_used)


def _extract_chapter(
    reader: _ArchiveReader,
    item: _ManifestItem,
    chapter_index: int,
    toc_title: str,
    state: _ExtractState,
) -> tuple[EpubChapter, list[EpubImage]]:
    max_chars = reader.limits.max_label_chars
    if item.media_type == "image/svg+xml":
        svg_root = _parse_xml_member(reader, item.path, allow_doctype=True)
        src, title, desc = _svg_details(
            svg_root,
            _split_dir_segments(posixpath.dirname(item.path)),
            item.path,
            reader.limits,
        )
        if state.image_count >= reader.limits.max_images:
            msg = f"EPUB image count exceeds {reader.limits.max_images}"
            raise EpubError(msg)
        state.image_count += 1
        source = item.path if src == "inline-svg" else src
        chapter_title = _cap_label(
            toc_title or title or PurePosixPath(item.path).name,
            max_chars,
        )
        img = EpubImage(
            index=state.image_count,
            kind="diagram",
            source=source,
            chapter_index=chapter_index,
            chapter_title=chapter_title,
            chapter_path=item.path,
            paragraph=1,
            char_offset=0,
            alt=_cap_label(desc, max_chars),
            caption=_cap_label(title, max_chars),
            in_archive=source in reader.members,
        )
        marker = _image_marker(img)
        state.text_budget.consume(marker)
        return EpubChapter(
            index=chapter_index,
            title=chapter_title,
            path=item.path,
            text=marker,
        ), [img]

    if item.media_type not in _HTML_TEXT_TYPES:
        chapter_title = _cap_label(
            toc_title or PurePosixPath(item.path).name,
            max_chars,
        )
        text = (
            f"[Non-text spine resource: {item.path} ({item.media_type or 'unknown'})]"
        )
        state.text_budget.consume(text)
        return EpubChapter(
            index=chapter_index,
            title=chapter_title,
            path=item.path,
            text=text,
        ), []

    root = _parse_xml_member(
        reader, item.path, allow_doctype=True, allow_html_entities=True
    )
    return _ChapterExtractor(reader, item, chapter_index, toc_title, state).extract(
        root
    )


# -- public parser & canonical text renderer ----------------------------------


def _toc_title_map(toc: list[EpubTocEntry]) -> dict[str, str]:
    titles: dict[str, str] = {}
    for entry in toc:
        if not entry.href:
            continue
        if not entry.fragment or entry.href not in titles:
            titles.setdefault(entry.href, entry.title)
            if not entry.fragment:
                titles[entry.href] = entry.title
    return titles


def parse_epub_bytes(
    data: bytes,
    *,
    limits: EpubLimits = DEFAULT_EPUB_LIMITS,
) -> EpubDocument:
    """Validate and parse EPUB archive bytes into structured metadata, TOC, images, and chapters."""
    if not data:
        msg = "EPUB archive is empty"
        raise EpubError(msg)
    if len(data) > limits.max_compressed_bytes:
        msg = f"EPUB exceeds {limits.max_compressed_bytes:,}-byte compressed size limit"
        raise EpubError(msg)
    _precheck_eocd_entries(data, limits.max_entries)

    try:
        zf = zipfile.ZipFile(io.BytesIO(data), "r")
    except _ZIP_OPEN_EXCEPTIONS as exc:
        msg = f"Invalid or truncated EPUB ZIP archive: {exc}"
        raise EpubError(msg) from exc

    with zf:
        try:
            infos = zf.infolist()
        except _ZIP_OPEN_EXCEPTIONS as exc:
            msg = f"Invalid or truncated EPUB ZIP archive: {exc}"
            raise EpubError(msg) from exc
        members = _validate_zip_entries(infos, len(data), limits)
        reader = _ArchiveReader(zf, members, len(data), limits)
        _validate_mimetype(reader)
        obfuscated_paths = _check_encryption(reader)
        opf_path = _find_opf_path(reader)
        metadata, manifest, spine_items, nav_path, ncx_path = _parse_opf(
            reader, opf_path
        )
        protected_paths = {
            opf_path,
            *(item.path for item in spine_items),
            *(p for p in (nav_path, ncx_path) if p),
        }
        _verify_font_obfuscation_targets(
            obfuscated_paths, manifest, protected_paths=protected_paths
        )

        toc: list[EpubTocEntry] = []
        toc_source = "none"
        if nav_path:
            toc = _parse_nav_toc(reader, nav_path)
            toc_source = "epub3_nav"
        if not toc and ncx_path:
            toc = _parse_ncx_toc(reader, ncx_path)
            toc_source = "epub2_ncx"

        toc_titles = _toc_title_map(toc)
        chapters: list[EpubChapter] = []
        images: list[EpubImage] = []
        state = _ExtractState(limits.max_rendered_bytes)

        for idx, item in enumerate(spine_items, start=1):
            chapter, chapter_images = _extract_chapter(
                reader,
                item,
                idx,
                toc_titles.get(item.path, ""),
                state,
            )
            chapters.append(chapter)
            images.extend(chapter_images)

        if metadata.cover_path and not any(
            img.source == metadata.cover_path for img in images
        ):
            if state.image_count >= limits.max_images:
                msg = f"EPUB image count exceeds {limits.max_images}"
                raise EpubError(msg)
            state.image_count += 1
            images.append(
                EpubImage(
                    index=state.image_count,
                    kind="image",
                    source=metadata.cover_path,
                    chapter_index=0,
                    chapter_title="Cover",
                    chapter_path="",
                    paragraph=0,
                    char_offset=0,
                    alt="Cover image",
                    caption="Cover",
                    in_archive=metadata.cover_path in members,
                )
            )

    return EpubDocument(
        metadata=metadata,
        toc=tuple(toc),
        toc_source=toc_source,
        images=tuple(images),
        chapters=tuple(chapters),
    )


def _format_metadata(meta: EpubMetadata, acc: _LineAccumulator) -> None:
    acc.append("## Metadata")
    fields = (
        ("Title", meta.title),
        ("Authors", ", ".join(meta.creators)),
        ("Language", meta.language),
        ("Identifier", meta.identifier),
        ("Publisher", meta.publisher),
        ("Date", meta.date),
        ("Subjects", ", ".join(meta.subjects)),
        ("Rights", meta.rights),
        ("Description", meta.description),
        ("EPUB Version", meta.epub_version),
        ("Cover Image", meta.cover_path),
    )
    wrote = False
    for label, value in fields:
        if value:
            acc.append(f"{label}: {value}")
            wrote = True
    if not wrote:
        acc.append("(no metadata)")


def _format_toc(doc: EpubDocument, acc: _LineAccumulator) -> None:
    toc_label = {
        "epub3_nav": "EPUB 3 nav",
        "epub2_ncx": "EPUB 2 NCX",
    }.get(doc.toc_source, "none")
    acc.append(f"## Table of Contents ({toc_label})")
    if not doc.toc:
        acc.append("(no table of contents)")
        return
    for entry in doc.toc:
        indent = "  " * max(0, entry.depth - 1)
        target = f"{entry.href}#{entry.fragment}" if entry.fragment else entry.href
        loc = f" ({target})" if target else ""
        acc.append(f"{indent}- {entry.title}{loc}")


def _format_images(doc: EpubDocument, acc: _LineAccumulator) -> None:
    acc.append(f"## Images and Diagrams ({len(doc.images)})")
    if not doc.images:
        acc.append("(no images or diagrams)")
        return
    for img in doc.images:
        kind_label = "Diagram" if img.kind == "diagram" else "Image"
        pos = (
            "cover"
            if img.chapter_index == 0
            else (
                f"chapter {img.chapter_index} ({img.chapter_title}), "
                f"paragraph {img.paragraph}, offset {img.char_offset}"
            )
        )
        parts = [f"[{kind_label} {img.index}] {img.source}", pos]
        if img.caption:
            parts.append(f"caption: {img.caption}")
        if img.alt:
            parts.append(f"alt: {img.alt}")
        if not img.in_archive:
            parts.append("missing from archive")
        acc.append("- " + " | ".join(parts))


def format_epub_document(
    doc: EpubDocument,
    *,
    limits: EpubLimits = DEFAULT_EPUB_LIMITS,
) -> str:
    """Format a parsed :class:`EpubDocument` into canonical readable text."""
    acc = _LineAccumulator(limits.max_rendered_bytes)
    _format_metadata(doc.metadata, acc)
    acc.append("")
    _format_toc(doc, acc)
    acc.append("")
    _format_images(doc, acc)
    acc.append("")
    acc.append("## Spine Content")
    for ch in doc.chapters:
        acc.append("")
        acc.append(f"### Chapter {ch.index}: {ch.title} ({ch.path})")
        acc.append(ch.text or "(empty chapter)")
    return acc.render()


def render_epub_bytes(
    data: bytes,
    *,
    limits: EpubLimits = DEFAULT_EPUB_LIMITS,
) -> str:
    """Validate, parse, and format an EPUB archive into canonical UTF-8 text."""
    return format_epub_document(parse_epub_bytes(data, limits=limits), limits=limits)


def read_epub_from_file(
    file_obj,
    *,
    limits: EpubLimits = DEFAULT_EPUB_LIMITS,
) -> tuple[str, str]:
    """Read an EPUB from a binary file object under ``limits``.

    Returns ``(rendered_text, sha256_hex)``.
    """
    raw, sha256_hex = read_bounded_bytes(file_obj, limits.max_compressed_bytes)
    return render_epub_bytes(raw, limits=limits), sha256_hex
