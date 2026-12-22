"""Unit and adversarial tests for the safe zero-extraction EPUB reader."""

from __future__ import annotations

import contextlib
import io
import mimetypes
import stat
import struct
import tempfile
import time
import tracemalloc
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

from django_ergo.conversation.epub import EpubError
from django_ergo.conversation.epub import EpubLimits
from django_ergo.conversation.epub import is_epub
from django_ergo.conversation.epub import parse_epub_bytes
from django_ergo.conversation.epub import read_bounded_bytes
from django_ergo.conversation.epub import render_epub_bytes
from django_ergo.conversation.text_window import read_window


class _MissingEpubError(AssertionError):
    pass


@contextlib.contextmanager
def _raises_epub_error():
    try:
        yield
    except EpubError:
        return
    raise _MissingEpubError


def _build_zip(
    entries: list[
        tuple[str, bytes | tuple[bytes, int, int] | tuple[bytes, int, int, bytes]]
    ],
) -> bytes:
    """Build a ZIP archive in memory.

    Each value may be raw ``bytes``, ``(raw_bytes, compress_type, external_attr)``,
    or ``(raw_bytes, compress_type, external_attr, extra)``.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, spec in entries:
            if isinstance(spec, tuple):
                data, compress_type, external_attr, *rest = spec
                info = zipfile.ZipInfo(name)
                info.compress_type = compress_type
                info.external_attr = external_attr
                if rest:
                    info.extra = rest[0]
                zf.writestr(info, data)
            else:
                compress = (
                    zipfile.ZIP_STORED if name == "mimetype" else zipfile.ZIP_DEFLATED
                )
                zf.writestr(name, spec, compress_type=compress)
    return buf.getvalue()


def _make_unicode_path_extra(
    raw_cd_name: bytes,
    unicode_name: bytes,
    *,
    version: int = 1,
    crc32_override: int | None = None,
) -> bytes:
    crc = zlib.crc32(raw_cd_name) if crc32_override is None else crc32_override
    payload = struct.pack("<BL", version, crc) + unicode_name
    return struct.pack("<HH", 0x7075, len(payload)) + payload


def _patch_zip_entry_bytes(
    raw_zip: bytes,
    placeholder: bytes,
    raw_name: bytes,
    *,
    patch_cd_name: bool = True,
    patch_lh_name: bool = True,
) -> bytes:
    assert len(placeholder) == len(raw_name)
    raw = bytearray(raw_zip)
    cd_idx = raw.rfind(placeholder)
    lh_idx = raw.find(placeholder)
    assert 0 <= lh_idx < cd_idx
    if patch_lh_name:
        raw[lh_idx : lh_idx + len(placeholder)] = raw_name
    if patch_cd_name:
        raw[cd_idx : cd_idx + len(placeholder)] = raw_name
    return bytes(raw)


def _patch_zip_header_fields(
    raw_zip: bytes,
    name_bytes: bytes,
    *,
    cd_flag_bits_or: int = 0,
    lh_flag_bits_or: int = 0,
    cd_extract_version: int | None = None,
) -> bytes:
    raw = bytearray(raw_zip)
    cd_idx = raw.rfind(name_bytes)
    lh_idx = raw.find(name_bytes)
    assert 0 <= lh_idx < cd_idx
    lh_start = raw.rfind(b"PK\x03\x04", 0, lh_idx)
    cd_start = raw.rfind(b"PK\x01\x02", 0, cd_idx)
    assert lh_start >= 0 and cd_start >= 0
    if lh_flag_bits_or:
        lh_flags = struct.unpack_from("<H", raw, lh_start + 6)[0] | lh_flag_bits_or
        struct.pack_into("<H", raw, lh_start + 6, lh_flags)
    if cd_flag_bits_or:
        cd_flags = struct.unpack_from("<H", raw, cd_start + 8)[0] | cd_flag_bits_or
        struct.pack_into("<H", raw, cd_start + 8, cd_flags)
    if cd_extract_version is not None:
        struct.pack_into("<H", raw, cd_start + 6, cd_extract_version)
    return bytes(raw)


def _container_xml(opf_path: str = "OEBPS/content.opf") -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        f'    <rootfile full-path="{opf_path}" media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    ).encode()


def _sample_epub3_entries() -> list[tuple[str, bytes]]:
    opf = b"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>Safe Parsing Guide</dc:title>
    <dc:creator>Ada Lovelace</dc:creator>
    <dc:creator>Grace Hopper</dc:creator>
    <dc:language>en</dc:language>
    <dc:identifier id="bookid">urn:uuid:1234-5678</dc:identifier>
    <dc:publisher>Boundcorp Press</dc:publisher>
    <dc:date>2026-12-21</dc:date>
    <dc:subject>Security</dc:subject>
    <dc:rights>CC-BY-4.0</dc:rights>
    <dc:description>A compact book with diagrams.</dc:description>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="cover-img" href="images/cover.png" media-type="image/png" properties="cover-image"/>
    <item id="fig1" href="images/arch.png" media-type="image/png"/>
    <item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="ch2" href="text/ch2.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine>
    <itemref idref="ch1"/>
    <itemref idref="ch2"/>
  </spine>
</package>
"""
    nav = b"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
  <head><title>Contents</title></head>
  <body>
    <nav epub:type="toc">
      <ol>
        <li>
          <a href="text/ch1.xhtml">Chapter One: Foundations</a>
          <ol>
            <li><a href="text/ch1.xhtml#sec-1">1.1 Basics</a></li>
          </ol>
        </li>
        <li><a href="text/ch2.xhtml">Chapter Two: Diagrams</a></li>
      </ol>
    </nav>
  </body>
</html>
"""
    ch1 = b"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
  <head>
    <title>Ignored Head Title</title>
    <style>body { color: red; }</style>
    <script>alert('xss')</script>
  </head>
  <body>
    <h1 id="sec-1">Foundations</h1>
    <p>Hello&nbsp;world &mdash; see <a href="https://example.com/ref">reference</a>.</p>
    <noscript>hidden fallback</noscript>
  </body>
</html>
"""
    ch2 = b"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
  <head><title>Diagrams</title></head>
  <body>
    <h1>Diagrams</h1>
    <p>Below is the pipeline:</p>
    <figure>
      <img src="../images/arch.png" alt="Pipeline boxes"/>
      <figcaption>Figure 1: Safe EPUB Pipeline</figcaption>
    </figure>
    <svg xmlns="http://www.w3.org/2000/svg" width="100" height="50">
      <title>Request Flow</title>
      <desc>User to Parser to Window</desc>
      <rect x="0" y="0" width="10" height="10"/>
    </svg>
  </body>
</html>
"""
    return [
        ("mimetype", b"application/epub+zip"),
        ("META-INF/container.xml", _container_xml()),
        ("OEBPS/content.opf", opf),
        ("OEBPS/nav.xhtml", nav),
        ("OEBPS/text/ch1.xhtml", ch1),
        ("OEBPS/text/ch2.xhtml", ch2),
        ("OEBPS/images/cover.png", b"\x89PNG\r\n\x1a\ncover"),
        ("OEBPS/images/arch.png", b"\x89PNG\r\n\x1a\narch"),
    ]


def _sample_epub2_entries() -> list[tuple[str, bytes]]:
    opf = b"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>EPUB Two Book</dc:title>
    <dc:creator>Charles Babbage</dc:creator>
    <dc:language>en-US</dc:language>
    <meta name="cover" content="cimg"/>
  </metadata>
  <manifest>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="cimg" href="cover.jpg" media-type="image/jpeg"/>
    <item id="p1" href="part1.xhtml" media-type="application/xhtml+xml"/>
    <item id="p2" href="part2.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine toc="ncx">
    <itemref idref="p1"/>
    <itemref idref="p2"/>
  </spine>
</package>
"""
    ncx = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" "http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="uid"/></head>
  <docTitle><text>EPUB Two Book</text></docTitle>
  <navMap>
    <navPoint id="np1" playOrder="1">
      <navLabel><text>Part I</text></navLabel>
      <content src="part1.xhtml"/>
      <navPoint id="np1a" playOrder="2">
        <navLabel><text>Subpart A</text></navLabel>
        <content src="part1.xhtml#sub"/>
      </navPoint>
    </navPoint>
    <navPoint id="np2" playOrder="3">
      <navLabel><text>Part II</text></navLabel>
      <content src="part2.xhtml"/>
    </navPoint>
  </navMap>
</ncx>
"""
    p1 = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">
<html xmlns="http://www.w3.org/1999/xhtml">
  <head><title>Part I</title></head>
  <body><p>First chapter &mdash; EPUB 2 content.</p></body>
</html>
"""
    p2 = b"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
  <head><title>Part II</title></head>
  <body><p>Second chapter text.</p></body>
</html>
"""
    return [
        ("mimetype", b"application/epub+zip"),
        ("META-INF/container.xml", _container_xml("content.opf")),
        ("content.opf", opf),
        ("toc.ncx", ncx),
        ("part1.xhtml", p1),
        ("part2.xhtml", p2),
        ("cover.jpg", b"\xff\xd8\xffcover"),
    ]


class EpubDetectionTests(unittest.TestCase):
    def test_is_epub_matches_media_type_and_extension(self):
        assert is_epub("application/epub+zip")
        assert is_epub("Application/EPUB+ZIP; charset=utf-8")
        assert is_epub("application/octet-stream", "book.EPUB")
        assert is_epub("application/zip", "book.epub")
        assert not is_epub("text/plain", "book.epub")
        assert not is_epub("application/pdf", "book.pdf")

    def test_attachment_from_path_epub_ignores_mimetypes_fallback(self):
        from django_ergo.conversation.attachments import Attachment

        with tempfile.TemporaryDirectory() as tmp:
            epub_path = Path(tmp) / "guide.epub"
            epub_path.write_bytes(_build_zip(_sample_epub3_entries()))
            with mock.patch.object(mimetypes, "guess_type", return_value=(None, None)):
                att = Attachment.from_path(epub_path)
            assert att.media_type == "application/epub+zip"
            assert att.kind == "document"


class EpubParsingTests(unittest.TestCase):
    def test_epub3_metadata_nav_toc_chapters_and_image_diagram_inventory(self):
        raw = _build_zip(_sample_epub3_entries())
        doc = parse_epub_bytes(raw)
        assert doc.metadata.title == "Safe Parsing Guide"
        assert doc.metadata.creators == ("Ada Lovelace", "Grace Hopper")
        assert doc.metadata.language == "en"
        assert doc.metadata.publisher == "Boundcorp Press"
        assert doc.metadata.epub_version == "3.0"
        assert doc.metadata.cover_path == "OEBPS/images/cover.png"
        assert doc.toc_source == "epub3_nav"
        assert [(e.title, e.href, e.fragment, e.depth) for e in doc.toc] == [
            ("Chapter One: Foundations", "OEBPS/text/ch1.xhtml", "", 1),
            ("1.1 Basics", "OEBPS/text/ch1.xhtml", "sec-1", 2),
            ("Chapter Two: Diagrams", "OEBPS/text/ch2.xhtml", "", 1),
        ]
        assert len(doc.chapters) == 2
        assert "Foundations" in doc.chapters[0].text
        assert "Hello\xa0world — see reference." in doc.chapters[0].text
        assert "alert('xss')" not in doc.chapters[0].text
        assert "color: red" not in doc.chapters[0].text
        assert "hidden fallback" not in doc.chapters[0].text

        assert len(doc.images) == 3
        fig = doc.images[0]
        assert fig.kind == "image"
        assert fig.source == "OEBPS/images/arch.png"
        assert fig.chapter_index == 2
        assert fig.caption == "Figure 1: Safe EPUB Pipeline"
        assert fig.alt == "Pipeline boxes"
        assert fig.in_archive is True

        svg = doc.images[1]
        assert svg.kind == "diagram"
        assert svg.source == "inline-svg"
        assert svg.caption == "Request Flow"
        assert svg.alt == "User to Parser to Window"

        cover = doc.images[2]
        assert cover.source == "OEBPS/images/cover.png"
        assert cover.chapter_index == 0

        rendered = render_epub_bytes(raw)
        assert "## Metadata" in rendered
        assert "## Table of Contents (EPUB 3 nav)" in rendered
        assert "## Images and Diagrams (3)" in rendered
        assert "[Image 1] OEBPS/images/arch.png | chapter 2" in rendered
        assert "[Diagram 2] inline-svg | chapter 2" in rendered
        assert (
            "### Chapter 1: Chapter One: Foundations (OEBPS/text/ch1.xhtml)" in rendered
        )

    def test_epub2_ncx_toc_and_standard_w3c_daisy_doctypes(self):
        raw = _build_zip(_sample_epub2_entries())
        doc = parse_epub_bytes(raw)
        assert doc.toc_source == "epub2_ncx"
        assert doc.metadata.title == "EPUB Two Book"
        assert doc.metadata.cover_path == "cover.jpg"
        assert [(e.title, e.href, e.fragment, e.depth) for e in doc.toc] == [
            ("Part I", "part1.xhtml", "", 1),
            ("Subpart A", "part1.xhtml", "sub", 2),
            ("Part II", "part2.xhtml", "", 1),
        ]
        assert "First chapter — EPUB 2 content." in doc.chapters[0].text
        rendered = render_epub_bytes(raw)
        assert "## Table of Contents (EPUB 2 NCX)" in rendered

    def test_font_obfuscation_in_encryption_xml_is_allowed(self):
        entries = dict(_sample_epub3_entries())
        entries["OEBPS/content.opf"] = entries["OEBPS/content.opf"].replace(
            b"</manifest>",
            (
                b'    <item id="font1" href="fonts/book.woff2" media-type="font/woff2"/>\n'
                b'    <item id="font2" href="fonts/custom" media-type="font/ttf"/>\n'
                b"  </manifest>"
            ),
        )
        entries["OEBPS/fonts/book.woff2"] = b"wOF2fontdata"
        entries["OEBPS/fonts/custom"] = b"ttffontdata"
        entries["META-INF/encryption.xml"] = (
            b'<?xml version="1.0"?>'
            b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
            b'<EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
            b'<CipherData><CipherReference URI="OEBPS/fonts/book.woff2"/></CipherData>'
            b"</EncryptedData>"
            b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
            b'<EncryptionMethod Algorithm="http://ns.adobe.com/pdf/enc#rc"/>'
            b'<CipherData><CipherReference URI="OEBPS/fonts/custom"/></CipherData>'
            b"</EncryptedData>"
            b"</encryption>"
        )
        doc = parse_epub_bytes(_build_zip(list(entries.items())))
        assert doc.metadata.title == "Safe Parsing Guide"

    def test_head_title_fallback_when_no_toc_or_heading(self):
        entries = dict(_sample_epub3_entries())
        entries["OEBPS/content.opf"] = (
            b'<?xml version="1.0"?>'
            b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            b'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Book</dc:title></metadata>'
            b'<manifest><item id="c1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            b'<spine><itemref idref="c1"/></spine></package>'
        )
        entries["OEBPS/text/ch1.xhtml"] = (
            b'<?xml version="1.0"?>'
            b'<html xmlns="http://www.w3.org/1999/xhtml">'
            b"<head><title>Head <script>alert(1)</script>Chapter Title</title></head>"
            b"<body><p>Plain paragraph without any heading.</p></body></html>"
        )
        doc = parse_epub_bytes(_build_zip(list(entries.items())))
        assert doc.chapters[0].title == "Head Chapter Title"
        assert "alert" not in doc.chapters[0].title

    def test_skip_html_tags_do_not_leak_into_headings_captions_svg_or_toc(self):
        entries = dict(_sample_epub3_entries())
        entries["OEBPS/nav.xhtml"] = (
            b'<?xml version="1.0"?>'
            b'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            b'<body><nav epub:type="toc"><ol>'
            b'<li><a href="text/ch1.xhtml">Ch 1 <script>toc_xss</script><style>toc_css</style></a></li>'
            b"<li><span>Part <template>toc_tpl</template>A</span></li>"
            b"</ol></nav></body></html>"
        )
        entries["OEBPS/text/ch1.xhtml"] = (
            b'<?xml version="1.0"?>'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            b"<h1>Heading <script>h_xss</script><noscript>h_nos</noscript>One</h1>"
            b"<figure>"
            b'<img src="../images/arch.png" alt="Diagram"/>'
            b'<figcaption>Cap <style>c_css</style><embed src="../images/arch.png"/>Text</figcaption>'
            b"</figure>"
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b"<title>SVG <script>svg_xss</script>Title</title>"
            b"<desc>SVG <iframe>svg_frm</iframe>Desc</desc>"
            b"<text>Node <object/>Label</text>"
            b"</svg>"
            b"</body></html>"
        )
        doc = parse_epub_bytes(_build_zip(list(entries.items())))
        assert doc.toc[0].title == "Ch 1"
        assert doc.toc[1].title == "Part A"
        assert "h_xss" not in doc.chapters[0].text
        assert "h_nos" not in doc.chapters[0].text
        assert doc.images[0].caption == "Cap Text"
        assert doc.images[1].caption == "SVG Title"
        assert doc.images[1].alt == "SVG Desc"
        rendered = render_epub_bytes(_build_zip(list(entries.items())))
        for secret in (
            "toc_xss",
            "toc_css",
            "toc_tpl",
            "h_xss",
            "h_nos",
            "c_css",
            "svg_xss",
            "svg_frm",
        ):
            assert secret not in rendered

    def test_pagination_lossless_over_rendered_epub(self):
        entries = _sample_epub3_entries()
        long_para = (
            "<p>" + ("Paragraph line with unicode — é 😀. " * 20) + "</p>\n"
        ) * 20
        for idx, (name, _) in enumerate(entries):
            if name == "OEBPS/text/ch1.xhtml":
                entries[idx] = (
                    name,
                    (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
                        + long_para
                        + "</body></html>"
                    ).encode(),
                )
        rendered = render_epub_bytes(_build_zip(entries)).encode("utf-8")
        pieces = []
        cursor = 0
        while cursor < len(rendered):
            page = read_window(
                rendered,
                "book.epub",
                start_byte=cursor,
                max_chars=1_200,
                sha256="abcdef1234567890",
                version=1,
            )
            header = page.split("\n", 1)[0]
            span = header.rsplit("bytes ", 1)[1].split(" of ")[0]
            a, b = (int(x) for x in span.split(":"))
            assert a == cursor and b > a
            pieces.append(rendered[a:b])
            cursor = b
        assert b"".join(pieces) == rendered


class EpubSecurityAndAdversarialTests(unittest.TestCase):
    def test_compressed_size_cap_enforced_while_streaming(self):
        stream = io.BytesIO(b"x" * 2_000)
        with _raises_epub_error():
            read_bounded_bytes(stream, 1_024)

    def test_zip_bomb_entry_and_ratio_caps(self):
        entries = _sample_epub3_entries()
        # Highly compressible 200 KB of zeros in chapter 1.
        bomb_xml = (
            b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body><p>'
            + (b"A" * 200_000)
            + b"</p></body></html>"
        )
        entries = [
            (n, bomb_xml if n == "OEBPS/text/ch1.xhtml" else d) for n, d in entries
        ]
        raw = _build_zip(entries)
        with _raises_epub_error():
            parse_epub_bytes(raw, limits=EpubLimits(max_decompression_ratio=20.0))
        with _raises_epub_error():
            parse_epub_bytes(
                raw, limits=EpubLimits(max_entry_uncompressed_bytes=50_000)
            )

    def test_zip_aggregate_uncompressed_cap(self):
        entries = _sample_epub3_entries()
        raw = _build_zip(entries)
        with _raises_epub_error():
            parse_epub_bytes(raw, limits=EpubLimits(max_total_uncompressed_bytes=500))

    def test_zip_max_entries_cap(self):
        raw = _build_zip(_sample_epub3_entries())
        with _raises_epub_error():
            parse_epub_bytes(raw, limits=EpubLimits(max_entries=3))

    def test_spoofed_zip_header_smaller_file_size_caught_during_stream(self):
        entries = _sample_epub3_entries()
        raw = bytearray(_build_zip(entries))
        # Forge central directory & local header uncompressed size of ch1 to 10 bytes.
        # Even simpler: tamper ch1's file_size in central directory to 10 bytes.
        idx = raw.rfind(b"OEBPS/text/ch1.xhtml")
        assert idx > 0
        # Central directory header: signature at idx - 46; uncompressed size is at offset 24.
        cd_start = raw.rfind(b"PK\x01\x02", 0, idx)
        assert cd_start >= 0
        struct.pack_into("<I", raw, cd_start + 24, 10)
        with _raises_epub_error():
            parse_epub_bytes(bytes(raw))

    def test_rejects_traversal_absolute_ambiguous_duplicates_and_symlinks(self):
        bad_names = [
            "../etc/passwd",
            "OEBPS/../../etc/passwd",
            "/etc/passwd",
            "C:\\evil.txt",
            "OEBPS\\text\\ch1.xhtml",
            "OEBPS//text/ch1.xhtml",
            "OEBPS/./text/ch1.xhtml",
            "OEBPS/\x01bad.xhtml",
        ]
        for bad in bad_names:
            entries = [*_sample_epub3_entries(), (bad, b"evil")]
            with self.subTest(bad=bad), _raises_epub_error():
                parse_epub_bytes(_build_zip(entries))

        # Real NUL byte in CD + local header (ZipFile.writestr truncates str at \x00)
        nul_raw_name = b"OEBPS/sneaky.txt\x00../../etc/passwd"
        nul_placeholder = "OEBPS/placeholder_00000000000.txt"
        nul_zip = _patch_zip_entry_bytes(
            _build_zip([*_sample_epub3_entries(), (nul_placeholder, b"evil")]),
            nul_placeholder.encode("ascii"),
            nul_raw_name,
        )
        caught_nul_msg = ""
        try:
            parse_epub_bytes(nul_zip)
        except EpubError as exc:
            caught_nul_msg = str(exc)
        else:
            raise _MissingEpubError
        assert "control characters" in caught_nul_msg

        # Symlink in external_attr
        symlink_attr = (stat.S_IFLNK | 0o777) << 16
        entries = [
            *_sample_epub3_entries(),
            ("OEBPS/link.txt", (b"/etc/passwd", zipfile.ZIP_DEFLATED, symlink_attr)),
        ]
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(entries))

        # Duplicate and case-colliding member names
        dup_entries = [*_sample_epub3_entries(), ("OEBPS/text/ch1.xhtml", b"dup")]
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(dup_entries))

        case_entries = [*_sample_epub3_entries(), ("OEBPS/text/CH1.XHTML", b"case")]
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(case_entries))

        # Non-empty directory entry
        dir_entries = [*_sample_epub3_entries(), ("OEBPS/dir/", b"hidden-payload")]
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(dir_entries))

    def test_rejects_unsafe_urls_and_percent_encoded_traversal(self):
        base = dict(_sample_epub3_entries())

        def with_override(name: str, content: bytes) -> bytes:
            items = dict(base)
            items[name] = content
            return _build_zip(list(items.items()))

        # Container traversal & external URL
        for bad_root in (
            "../../etc/passwd",
            "/etc/passwd",
            "file:///etc/passwd",
            "https://evil.example/content.opf",
            "%2e%2e/%2e%2e/etc/passwd",
        ):
            with self.subTest(container_root=bad_root), _raises_epub_error():
                parse_epub_bytes(
                    with_override("META-INF/container.xml", _container_xml(bad_root))
                )

        # Unsafe image URLs and javascript links in chapter XHTML
        for bad_img in (
            "https://evil.example/tracker.png",
            "http://169.254.169.254/latest",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "data:image/svg+xml,<svg/>",
            "../../../etc/passwd",
            "%2e%2e/%2e%2e/%2e%2e/etc/passwd",
        ):
            xhtml = (
                '<?xml version="1.0"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
                f'<img src="{bad_img}" alt="x"/></body></html>'
            ).encode()
            with self.subTest(img=bad_img), _raises_epub_error():
                parse_epub_bytes(with_override("OEBPS/text/ch1.xhtml", xhtml))

        js_link = (
            b'<?xml version="1.0"?>'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            b'<p><a href="javascript:alert(1)">click</a></p></body></html>'
        )
        with _raises_epub_error():
            parse_epub_bytes(with_override("OEBPS/text/ch1.xhtml", js_link))

    def test_rejects_xxe_dtd_billion_laughs_and_unknown_entities(self):
        base = dict(_sample_epub3_entries())
        xxe_container = (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE container [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>'
            b'<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            b'<rootfiles><rootfile full-path="&xxe;" media-type="application/oebps-package+xml"/></rootfiles>'
            b"</container>"
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "META-INF/container.xml": xxe_container}.items())
                )
            )

        external_dtd_ch1 = (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE html SYSTEM "http://evil.example/xxe.dtd">'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>hi</p></body></html>'
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "OEBPS/text/ch1.xhtml": external_dtd_ch1}.items())
                )
            )

        billion_laughs_ch1 = (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE html [ <!ENTITY a "lol"> <!ENTITY b "&a;&a;&a;&a;"> ]>'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>&b;</p></body></html>'
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "OEBPS/text/ch1.xhtml": billion_laughs_ch1}.items())
                )
            )

        unknown_entity_ch1 = (
            b'<?xml version="1.0"?>'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>&xxe;</p></body></html>'
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "OEBPS/text/ch1.xhtml": unknown_entity_ch1}.items())
                )
            )

    def test_rejects_deep_nesting_and_xml_node_text_caps(self):
        base = dict(_sample_epub3_entries())
        depth = 150
        deep_xhtml = (
            b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body>'
            + (b"<div>" * depth)
            + b"hi"
            + (b"</div>" * depth)
            + b"</body></html>"
        )
        raw = _build_zip(list({**base, "OEBPS/text/ch1.xhtml": deep_xhtml}.items()))
        with _raises_epub_error():
            parse_epub_bytes(raw)

        many_nodes_raw = _build_zip(_sample_epub3_entries())
        with _raises_epub_error():
            parse_epub_bytes(many_nodes_raw, limits=EpubLimits(max_xml_nodes=5))

        with _raises_epub_error():
            parse_epub_bytes(many_nodes_raw, limits=EpubLimits(max_xml_text_bytes=10))

    def test_rejects_malformed_truncated_encrypted_and_unsupported_compression(self):
        for bad_bytes in (b"", b"not a zip", _build_zip(_sample_epub3_entries())[:40]):
            with self.subTest(size=len(bad_bytes)), _raises_epub_error():
                parse_epub_bytes(bad_bytes)

        # Wrong mimetype
        entries = dict(_sample_epub3_entries())
        entries["mimetype"] = b"application/pdf"
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(list(entries.items())))

        # Malformed XML in chapter
        entries = dict(_sample_epub3_entries())
        entries["OEBPS/text/ch1.xhtml"] = (
            b"<html xmlns='http://www.w3.org/1999/xhtml'><body><p>unclosed"
        )
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(list(entries.items())))

        # DRM encryption.xml
        entries = dict(_sample_epub3_entries())
        entries["META-INF/encryption.xml"] = (
            b'<?xml version="1.0"?>'
            b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
            b'<EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>'
            b"</EncryptedData></encryption>"
        )
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(list(entries.items())))

        # ZIP encrypted flag_bits & 0x1
        raw = bytearray(_build_zip(_sample_epub3_entries()))
        idx = raw.rfind(b"OEBPS/text/ch1.xhtml")
        cd_start = raw.rfind(b"PK\x01\x02", 0, idx)
        struct.pack_into("<H", raw, cd_start + 8, 0x1)
        with _raises_epub_error():
            parse_epub_bytes(bytes(raw))

        # Unsupported compression method (e.g. method 99 in central directory)
        raw2 = bytearray(_build_zip(_sample_epub3_entries()))
        idx2 = raw2.rfind(b"OEBPS/text/ch1.xhtml")
        cd_start2 = raw2.rfind(b"PK\x01\x02", 0, idx2)
        struct.pack_into("<H", raw2, cd_start2 + 10, 99)
        with _raises_epub_error():
            parse_epub_bytes(bytes(raw2))

        # Corrupt deflate stream (flip byte inside compressed ch1 payload)
        entries_raw = _build_zip(_sample_epub3_entries())
        with zipfile.ZipFile(io.BytesIO(entries_raw), "r") as zf:
            ch1_info = zf.getinfo("OEBPS/text/ch1.xhtml")
            offset = ch1_info.header_offset + 30 + len("OEBPS/text/ch1.xhtml")
        corrupted = bytearray(entries_raw)
        corrupted[offset] ^= 0xFF
        with _raises_epub_error():
            parse_epub_bytes(bytes(corrupted))
        # Ensure zlib error wasn't leaked directly.
        assert issubclass(EpubError, ValueError) and not issubclass(
            EpubError, zlib.error
        )

    def test_spoofed_huge_compress_size_and_missing_container_or_spine(self):
        raw = bytearray(_build_zip(_sample_epub3_entries()))
        idx = raw.rfind(b"OEBPS/text/ch1.xhtml")
        cd_start = raw.rfind(b"PK\x01\x02", 0, idx)
        # Central directory header: compressed size is at offset 20.
        struct.pack_into("<I", raw, cd_start + 20, len(raw) + 500_000)
        with _raises_epub_error():
            parse_epub_bytes(bytes(raw))

        # Missing META-INF/container.xml
        no_container = [
            (n, d) for n, d in _sample_epub3_entries() if n != "META-INF/container.xml"
        ]
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(no_container))

        # Empty spine
        empty_spine_opf = (
            b'<?xml version="1.0"?>'
            b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            b"<metadata/><manifest><item id='n' href='nav.xhtml' "
            b"media-type='application/xhtml+xml' properties='nav'/></manifest>"
            b"<spine/></package>"
        )
        entries = dict(_sample_epub3_entries())
        entries["OEBPS/content.opf"] = empty_spine_opf
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(list(entries.items())))

    def test_rejects_unsafe_svg_image_and_object_urls_and_supports_svg_spine(self):
        base = dict(_sample_epub3_entries())
        bad_svg_xhtml = (
            b'<?xml version="1.0"?>'
            b'<html xmlns="http://www.w3.org/1999/xhtml" '
            b'xmlns:xlink="http://www.w3.org/1999/xlink"><body>'
            b'<svg><image xlink:href="file:///etc/passwd"/></svg>'
            b"</body></html>"
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "OEBPS/text/ch1.xhtml": bad_svg_xhtml}.items())
                )
            )

        bad_obj_xhtml = (
            b'<?xml version="1.0"?>'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            b'<object data="https://evil.example/payload"/>'
            b"</body></html>"
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "OEBPS/text/ch1.xhtml": bad_obj_xhtml}.items())
                )
            )

        # Direct SVG spine item with SVG 1.1 DOCTYPE and external <image>
        svg_opf = (
            b'<?xml version="1.0"?>'
            b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            b'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>SVG</dc:title></metadata>'
            b"<manifest>"
            b'<item id="s1" href="fig.svg" media-type="image/svg+xml"/>'
            b'<item id="s2" href="missing_ref.svg" media-type="image/svg+xml"/>'
            b'<item id="bg" href="images/bg.png" media-type="image/png"/>'
            b"</manifest>"
            b'<spine><itemref idref="s1"/><itemref idref="s2"/></spine></package>'
        )
        svg_doc = (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" '
            b'"http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">'
            b'<svg xmlns="http://www.w3.org/2000/svg" '
            b'xmlns:xlink="http://www.w3.org/1999/xlink">'
            b"<title>Board</title>"
            b"<desc>Circuit diagram</desc>"
            b'<image xlink:href="images/bg.png"/>'
            b"</svg>"
        )
        svg_missing = (
            b'<?xml version="1.0"?>'
            b'<svg xmlns="http://www.w3.org/2000/svg" '
            b'xmlns:xlink="http://www.w3.org/1999/xlink">'
            b"<title>Broken</title>"
            b'<image xlink:href="images/missing.png"/>'
            b"</svg>"
        )
        doc = parse_epub_bytes(
            _build_zip(
                [
                    ("mimetype", b"application/epub+zip"),
                    ("META-INF/container.xml", _container_xml("content.opf")),
                    ("content.opf", svg_opf),
                    ("fig.svg", svg_doc),
                    ("missing_ref.svg", svg_missing),
                    ("images/bg.png", b"\x89PNG\r\n\x1a\nbg"),
                ]
            )
        )
        assert len(doc.chapters) == 2
        assert doc.images[0].kind == "diagram"
        assert doc.images[0].source == "images/bg.png"
        assert doc.images[0].caption == "Board"
        assert doc.images[0].alt == "Circuit diagram"
        assert doc.images[0].in_archive is True
        assert doc.images[1].source == "images/missing.png"
        assert doc.images[1].in_archive is False

    def test_label_caps_and_incremental_max_rendered_bytes(self):
        entries = dict(_sample_epub3_entries())
        long_label = ("L" * 1_500).encode()
        entries["OEBPS/nav.xhtml"] = (
            b'<?xml version="1.0"?>'
            b'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            b'<body><nav epub:type="toc"><ol>'
            b'<li><a href="text/ch2.xhtml">' + long_label + b"</a></li>"
            b"</ol></nav></body></html>"
        )
        entries["OEBPS/text/ch1.xhtml"] = (
            b'<?xml version="1.0"?>'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            b"<h1>" + long_label + b"</h1>"
            b'<figure><img src="../images/arch.png" alt="' + long_label + b'"/>'
            b"<figcaption>" + long_label + b"</figcaption></figure>"
            b"</body></html>"
        )
        raw = _build_zip(list(entries.items()))
        doc = parse_epub_bytes(raw)
        assert len(doc.toc[0].title) == 512
        assert len(doc.chapters[0].title) == 512
        assert len(doc.images[0].chapter_title) == 512
        assert len(doc.images[0].caption) == 512
        assert len(doc.images[0].alt) == 512

        # Incremental budget inside _ChapterExtractor._emit() across chapters
        ch_entries = dict(_sample_epub3_entries())
        ch_entries["OEBPS/text/ch1.xhtml"] = (
            b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body><p>'
            + (b"A" * 600)
            + b"</p></body></html>"
        )
        ch_entries["OEBPS/text/ch2.xhtml"] = (
            b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body><p>'
            + (b"B" * 600)
            + b"</p></body></html>"
        )
        two_ch_raw = _build_zip(list(ch_entries.items()))
        with _raises_epub_error():
            parse_epub_bytes(two_ch_raw, limits=EpubLimits(max_rendered_bytes=1_000))

        # Render-stage rejection when chapters fit but formatted metadata/TOC push over budget
        with _raises_epub_error():
            render_epub_bytes(
                _build_zip(_sample_epub3_entries()),
                limits=EpubLimits(max_rendered_bytes=400),
            )

    def test_rejects_duplicate_spine_idref_and_duplicate_resolved_path(self):
        entries = dict(_sample_epub3_entries())
        dup_idref_opf = entries["OEBPS/content.opf"].replace(
            b'<itemref idref="ch2"/>',
            b'<itemref idref="ch1"/>',
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**entries, "OEBPS/content.opf": dup_idref_opf}.items())
                )
            )

        dup_path_opf = entries["OEBPS/content.opf"].replace(
            b'<item id="ch2" href="text/ch2.xhtml" media-type="application/xhtml+xml"/>',
            b'<item id="ch2" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>',
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(list({**entries, "OEBPS/content.opf": dup_path_opf}.items()))
            )

    def test_cumulative_xml_byte_cap_including_cache_hits(self):
        from django_ergo.conversation.epub import _ArchiveReader
        from django_ergo.conversation.epub import _parse_xml_member

        raw = _build_zip(_sample_epub3_entries())
        with _raises_epub_error():
            parse_epub_bytes(raw, limits=EpubLimits(max_total_xml_bytes=1_500))

        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            members = {info.filename: info for info in zf.infolist()}
            reader = _ArchiveReader(
                zf,
                members,
                len(raw),
                EpubLimits(max_total_xml_bytes=1_200),
            )
            _parse_xml_member(reader, "META-INF/container.xml")
            # Re-parsing the same cached member charges total_xml_bytes each time.
            with _raises_epub_error():
                for _ in range(10):
                    _parse_xml_member(reader, "META-INF/container.xml")

    def test_nested_figures_headings_and_metadata_linear_scaling(self):
        entries = dict(_sample_epub3_entries())
        nested_meta = b"<x>" * 80 + b"<y/>" + b"</x>" * 80
        entries["OEBPS/content.opf"] = entries["OEBPS/content.opf"].replace(
            b"</metadata>",
            nested_meta + b"</metadata>",
        )
        nested_headings = b"<h1>" * 100 + b"</h1>" * 100 + b"<h2>Actual Heading</h2>"
        nested_figures = (
            b"<figure>" * 80
            + b'<img src="../images/arch.png" alt="outer"/>'
            + b"<figure><figcaption>Nested Only</figcaption></figure>"
            + b"</figure>" * 80
        )
        entries["OEBPS/text/ch1.xhtml"] = (
            b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body>'
            + nested_headings
            + nested_figures
            + b"</body></html>"
        )
        entries["OEBPS/nav.xhtml"] = (
            b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body></body></html>'
        )
        t0 = time.monotonic()
        doc = parse_epub_bytes(_build_zip(list(entries.items())))
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
        assert doc.chapters[0].title == "Actual Heading"
        assert doc.images[0].caption == ""

    def test_drm_detection_case_insensitive_rights_and_strict_encrypted_data(self):
        base = dict(_sample_epub3_entries())
        base["OEBPS/fonts/book.woff2"] = b"wOF2data"

        # Case-variant Encryption.xml with AES
        enc_aes = (
            b'<?xml version="1.0"?>'
            b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
            b'<EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>'
            b'<CipherData><CipherReference URI="OEBPS/fonts/book.woff2"/></CipherData>'
            b"</EncryptedData></encryption>"
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(list({**base, "META-INF/Encryption.xml": enc_aes}.items()))
            )

        # META-INF/rights.xml (and case variant)
        for rights_name in ("META-INF/rights.xml", "meta-inf/RIGHTS.XML"):
            with self.subTest(rights=rights_name), _raises_epub_error():
                parse_epub_bytes(
                    _build_zip(list({**base, rights_name: b"<rights/>"}.items()))
                )

        # Methodless EncryptedData
        enc_no_method = (
            b'<?xml version="1.0"?>'
            b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
            b'<CipherData><CipherReference URI="OEBPS/fonts/book.woff2"/></CipherData>'
            b"</EncryptedData></encryption>"
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "META-INF/encryption.xml": enc_no_method}.items())
                )
            )

        # Missing CipherReference
        enc_no_ref = (
            b'<?xml version="1.0"?>'
            b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
            b'<EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
            b"</EncryptedData></encryption>"
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "META-INF/encryption.xml": enc_no_ref}.items())
                )
            )

        # Non-font asset targeted by allowed font obfuscation algorithm
        for target in ("OEBPS/images/arch.png", "OEBPS/text/ch1.xhtml"):
            enc_non_font = (
                b'<?xml version="1.0"?>'
                b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
                b'<EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
                b'<CipherData><CipherReference URI="'
                + target.encode()
                + b'"/></CipherData>'
                b"</EncryptedData></encryption>"
            )
            with self.subTest(target=target), _raises_epub_error():
                parse_epub_bytes(
                    _build_zip(
                        list({**base, "META-INF/encryption.xml": enc_non_font}.items())
                    )
                )

        # Spoofed .ttf extension with non-font media-type in manifest
        spoof_entries = dict(base)
        spoof_entries["OEBPS/content.opf"] = spoof_entries["OEBPS/content.opf"].replace(
            b"</manifest>",
            b'<item id="fakefont" href="text/fake.ttf" media-type="application/xhtml+xml"/></manifest>',
        )
        spoof_entries["OEBPS/text/fake.ttf"] = b"not-a-font"
        spoof_entries["META-INF/encryption.xml"] = (
            b'<?xml version="1.0"?>'
            b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
            b'<EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
            b'<CipherData><CipherReference URI="OEBPS/text/fake.ttf"/></CipherData>'
            b"</EncryptedData></encryption>"
        )
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(list(spoof_entries.items())))

    def test_zip_stored_mismatch_strong_encrypt_del_s_ifdir_and_fragment(self):
        # ZIP_STORED entry with file_size != compress_size
        raw_stored = bytearray(_build_zip(_sample_epub3_entries()))
        idx = raw_stored.rfind(b"mimetype")
        cd_start = raw_stored.rfind(b"PK\x01\x02", 0, idx)
        struct.pack_into("<I", raw_stored, cd_start + 24, 99)
        with _raises_epub_error():
            parse_epub_bytes(bytes(raw_stored))

        # Strong encryption bit 0x40
        raw_strong = bytearray(_build_zip(_sample_epub3_entries()))
        idx_s = raw_strong.rfind(b"OEBPS/text/ch1.xhtml")
        cd_s = raw_strong.rfind(b"PK\x01\x02", 0, idx_s)
        struct.pack_into("<H", raw_strong, cd_s + 8, 0x40)
        with _raises_epub_error():
            parse_epub_bytes(bytes(raw_strong))

        # 0x7f (DEL) control char in member name
        del_entries = [*_sample_epub3_entries(), ("OEBPS/\x7fbad.txt", b"x")]
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(del_entries))

        # Truncated untrusted name in EpubError message
        long_bad_name = "OEBPS/" + ("x" * 400) + "\\evil"
        long_entries = [*_sample_epub3_entries(), (long_bad_name, b"x")]
        caught_msg = ""
        try:
            parse_epub_bytes(_build_zip(long_entries))
        except EpubError as exc:
            caught_msg = str(exc)
        else:
            raise _MissingEpubError
        assert len(caught_msg) < 300
        assert "..." in caught_msg

        # S_IFDIR without trailing slash
        dir_mode = (stat.S_IFDIR | 0o755) << 16
        s_ifdir_entries = [
            *_sample_epub3_entries(),
            ("OEBPS/dir_no_slash", (b"", zipfile.ZIP_DEFLATED, dir_mode)),
        ]
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(s_ifdir_entries))

        # Fragment link with backslash or control char
        for bad_frag in ("#sec\\evil", "#sec\x01evil", "#sec\x7fevil"):
            base = dict(_sample_epub3_entries())
            base["OEBPS/text/ch1.xhtml"] = (
                '<?xml version="1.0"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
                f'<p><a href="{bad_frag}">bad</a></p></body></html>'
            ).encode()
            with self.subTest(frag=bad_frag), _raises_epub_error():
                parse_epub_bytes(_build_zip(list(base.items())))

    def test_eocd_precheck_and_zip64_sentinel(self):
        # EOCD entry-count pre-check rejects before opening ZipFile
        raw_eocd = bytearray(_build_zip(_sample_epub3_entries()))
        eocd_pos = raw_eocd.rfind(b"PK\x05\x06")
        assert eocd_pos >= 0
        struct.pack_into("<HH", raw_eocd, eocd_pos + 8, 2_500, 2_500)
        with mock.patch("zipfile.ZipFile") as mock_zf:
            with _raises_epub_error():
                parse_epub_bytes(bytes(raw_eocd))
            mock_zf.assert_not_called()

        # Archive with ZIP comment parses cleanly and 0xFFFF ZIP64 sentinel is allowed
        buf64 = io.BytesIO()
        with zipfile.ZipFile(buf64, "w", compression=zipfile.ZIP_DEFLATED) as zf64:
            zf64.comment = b"valid epub archive comment"
            for name, content in _sample_epub3_entries():
                info = zipfile.ZipInfo(name)
                info.compress_type = (
                    zipfile.ZIP_STORED if name == "mimetype" else zipfile.ZIP_DEFLATED
                )
                zf64.writestr(info, content)
        raw64 = bytearray(buf64.getvalue())
        assert parse_epub_bytes(bytes(raw64)).metadata.title == "Safe Parsing Guide"

        from django_ergo.conversation.epub import _precheck_eocd_entries

        pos64 = raw64.rfind(b"PK\x05\x06")
        struct.pack_into("<H", raw64, pos64 + 10, 0xFFFF)
        _precheck_eocd_entries(bytes(raw64), 2_000)

        # Spoofed EOCD total_entries=1 or 0xFFFF on a ZIP exceeding max_entries
        # is rejected directly by _precheck_eocd_entries without opening ZipFile.
        many_entries = [
            *_sample_epub3_entries(),
            *((f"OEBPS/extra/f{i}.txt", b"x") for i in range(25)),
        ]
        raw_many = bytearray(_build_zip(many_entries))
        many_eocd = raw_many.rfind(b"PK\x05\x06")
        assert many_eocd >= 0

        spoofed_one = bytearray(raw_many)
        struct.pack_into("<HH", spoofed_one, many_eocd + 8, 1, 1)
        with _raises_epub_error():
            _precheck_eocd_entries(bytes(spoofed_one), 10)
        with mock.patch("zipfile.ZipFile") as mock_zf:
            with _raises_epub_error():
                parse_epub_bytes(bytes(spoofed_one), limits=EpubLimits(max_entries=10))
            mock_zf.assert_not_called()

        spoofed_ffff = bytearray(raw_many)
        struct.pack_into("<HH", spoofed_ffff, many_eocd + 8, 0xFFFF, 0xFFFF)
        with _raises_epub_error():
            _precheck_eocd_entries(bytes(spoofed_ffff), 10)

        # Synthetic ZIP64 EOCD record + locator with total_entries > max_entries
        base_zip = bytearray(_build_zip(_sample_epub3_entries()))
        base_eocd = base_zip.rfind(b"PK\x05\x06")
        assert base_eocd >= 0
        _, _, _, _, base_cd_size, base_cd_offset, _ = struct.unpack_from(
            "<HHHHIIH", base_zip, base_eocd + 4
        )
        zip64_pos = base_eocd
        zip64_rec = struct.pack(
            "<4sQHHIIQQQQ",
            b"PK\x06\x06",
            44,
            45,
            45,
            0,
            0,
            2_500,
            2_500,
            base_cd_size,
            base_cd_offset,
        )
        zip64_loc = struct.pack("<4sIQI", b"PK\x06\x07", 0, zip64_pos, 1)
        eocd_ffff = struct.pack(
            "<4sHHHHIIH",
            b"PK\x05\x06",
            0,
            0,
            0xFFFF,
            0xFFFF,
            base_cd_size,
            base_cd_offset,
            0,
        )
        with _raises_epub_error():
            _precheck_eocd_entries(
                bytes(base_zip[:base_eocd]) + zip64_rec + zip64_loc + eocd_ffff, 2_000
            )

    def test_rejects_oversized_paths_deep_segments_and_manifest_item_cap(self):
        # ZIP member path exceeding max_path_bytes
        long_member = "OEBPS/" + ("x" * 1_100) + ".txt"
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip([*_sample_epub3_entries(), (long_member, b"x")])
            )

        # Resolved href exceeding max_path_bytes
        base = dict(_sample_epub3_entries())
        long_rel_img = (
            b'<?xml version="1.0"?>'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            b'<img src="' + (b"a" * 1_050) + b'.png" alt="x"/>'
            b"</body></html>"
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(list({**base, "OEBPS/text/ch1.xhtml": long_rel_img}.items()))
            )

        # Raw href exceeding 2 * max_path_bytes
        huge_href = (
            b'<?xml version="1.0"?>'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            b'<a href="' + (b"%61" * 700) + b'.xhtml">link</a>'
            b"</body></html>"
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(list({**base, "OEBPS/text/ch1.xhtml": huge_href}.items()))
            )

        # ZIP member path exceeding max_path_segments (64)
        deep_member = "/".join(["a"] * 65) + "/file.txt"
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip([*_sample_epub3_entries(), (deep_member, b"x")])
            )

        # Relative href exceeding max_path_segments (both raw ./ chain and resolved depth)
        dot_chain = "./" * 65 + "arch.png"
        dot_xhtml = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            f'<img src="{dot_chain}" alt="x"/></body></html>'
        ).encode()
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(list({**base, "OEBPS/text/ch1.xhtml": dot_xhtml}.items()))
            )

        deep_base_dir = "/".join(["d"] * 40)
        deep_opf_entries = dict(base)
        deep_opf_entries["META-INF/container.xml"] = _container_xml(
            f"{deep_base_dir}/content.opf"
        )
        deep_opf_entries[f"{deep_base_dir}/content.opf"] = base["OEBPS/content.opf"]
        deep_opf_entries[f"{deep_base_dir}/text/ch1.xhtml"] = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            '<img src="' + ("sub/" * 30) + 'arch.png" alt="x"/></body></html>'
        ).encode()
        deep_opf_entries[f"{deep_base_dir}/text/ch2.xhtml"] = base[
            "OEBPS/text/ch2.xhtml"
        ]
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(list(deep_opf_entries.items())))

        # Manifest item count exceeding max_manifest_items
        items_xml = "\n".join(
            f'<item id="m{i}" href="items/f{i}.xhtml" media-type="application/xhtml+xml"/>'
            for i in range(4_001)
        )
        big_manifest_opf = (
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            "<metadata/><manifest>"
            '<item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>'
            + items_xml
            + '</manifest><spine><itemref idref="ch1"/></spine></package>'
        ).encode()
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "OEBPS/content.opf": big_manifest_opf}.items())
                )
            )

    def test_validates_all_svg_image_elements_not_just_first(self):
        base = dict(_sample_epub3_entries())
        for bad_second in ("file:///etc/passwd", "https://evil.example/ssrf"):
            inline_svg_xhtml = (
                '<?xml version="1.0"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:xlink="http://www.w3.org/1999/xlink"><body>'
                "<svg>"
                '<image xlink:href="../images/arch.png"/>'
                f'<image xlink:href="{bad_second}"/>'
                "</svg></body></html>"
            ).encode()
            with self.subTest(inline=bad_second), _raises_epub_error():
                parse_epub_bytes(
                    _build_zip(
                        list({**base, "OEBPS/text/ch1.xhtml": inline_svg_xhtml}.items())
                    )
                )

            svg_opf = (
                b'<?xml version="1.0"?>'
                b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
                b'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>SVG</dc:title></metadata>'
                b"<manifest>"
                b'<item id="s1" href="fig.svg" media-type="image/svg+xml"/>'
                b'<item id="ok" href="images/arch.png" media-type="image/png"/>'
                b"</manifest>"
                b'<spine><itemref idref="s1"/></spine></package>'
            )
            svg_doc = (
                '<?xml version="1.0"?>'
                '<svg xmlns="http://www.w3.org/2000/svg" '
                'xmlns:xlink="http://www.w3.org/1999/xlink">'
                '<image xlink:href="images/arch.png"/>'
                f'<image xlink:href="{bad_second}"/>'
                "</svg>"
            ).encode()
            with self.subTest(spine=bad_second), _raises_epub_error():
                parse_epub_bytes(
                    _build_zip(
                        [
                            ("mimetype", b"application/epub+zip"),
                            ("META-INF/container.xml", _container_xml("content.opf")),
                            ("content.opf", svg_opf),
                            ("fig.svg", svg_doc),
                            ("images/arch.png", b"\x89PNG\r\n\x1a\narch"),
                        ]
                    )
                )

        # Standalone image/svg+xml spine item with non-<svg> root <object> (N-NEW-2)
        svg_opf = (
            b'<?xml version="1.0"?>'
            b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            b'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>SVG</dc:title></metadata>'
            b"<manifest>"
            b'<item id="s1" href="fig.svg" media-type="image/svg+xml"/>'
            b"</manifest>"
            b'<spine><itemref idref="s1"/></spine></package>'
        )
        for bad_root in (
            b'<?xml version="1.0"?><object xmlns="http://www.w3.org/1999/xhtml" data="https://evil.example/x"/>',
            b'<?xml version="1.0"?><template xmlns="http://www.w3.org/1999/xhtml"><image href="https://evil.example/x.png"/></template>',
        ):
            with self.subTest(bad_svg_root=bad_root), _raises_epub_error():
                parse_epub_bytes(
                    _build_zip(
                        [
                            ("mimetype", b"application/epub+zip"),
                            ("META-INF/container.xml", _container_xml("content.opf")),
                            ("content.opf", svg_opf),
                            ("fig.svg", bad_root),
                        ]
                    )
                )

    def test_font_obfuscation_bypasses_and_encrypted_key_rejected(self):
        base = dict(_sample_epub3_entries())

        # 1. Duplicate manifest href spoofing font/ttf after image/png
        dup_manifest_entries = dict(base)
        dup_manifest_entries["OEBPS/content.opf"] = dup_manifest_entries[
            "OEBPS/content.opf"
        ].replace(
            b"</manifest>",
            b'<item id="spoof" href="images/arch.png" media-type="font/ttf"/></manifest>',
        )
        dup_manifest_entries["META-INF/encryption.xml"] = (
            b'<?xml version="1.0"?>'
            b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
            b'<EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
            b'<CipherData><CipherReference URI="OEBPS/images/arch.png"/></CipherData>'
            b"</EncryptedData></encryption>"
        )
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(list(dup_manifest_entries.items())))

        # 2. Case-mismatched CipherReference URI vs mixed-case manifest href
        case_entries = dict(base)
        case_entries["OEBPS/content.opf"] = case_entries["OEBPS/content.opf"].replace(
            b"</manifest>",
            b'<item id="fake" href="Text/Fake.ttf" media-type="application/xhtml+xml"/></manifest>',
        )
        case_entries["OEBPS/Text/Fake.ttf"] = b"<html/>"
        case_entries["META-INF/encryption.xml"] = (
            b'<?xml version="1.0"?>'
            b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
            b'<EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
            b'<CipherData><CipherReference URI="oebps/text/fake.ttf"/></CipherData>'
            b"</EncryptedData></encryption>"
        )
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(list(case_entries.items())))

        # 3. <EncryptedKey> unconditionally rejected in META-INF/encryption.xml
        enc_key_entries = dict(base)
        enc_key_entries["OEBPS/content.opf"] = enc_key_entries[
            "OEBPS/content.opf"
        ].replace(
            b"</manifest>",
            b'<item id="f" href="fonts/book.woff2" media-type="font/woff2"/></manifest>',
        )
        enc_key_entries["OEBPS/fonts/book.woff2"] = b"wOF2"
        enc_key_entries["META-INF/encryption.xml"] = (
            b'<?xml version="1.0"?>'
            b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            b'<EncryptedKey xmlns="http://www.w3.org/2001/04/xmlenc#">'
            b'<EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
            b"</EncryptedKey>"
            b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
            b'<EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
            b'<CipherData><CipherReference URI="OEBPS/fonts/book.woff2"/></CipherData>'
            b"</EncryptedData></encryption>"
        )
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(list(enc_key_entries.items())))

        # 4. Protected spine/OPF/nav path even if spoofed with .ttf and font/ttf
        spine_spoof = dict(base)
        spine_spoof["OEBPS/content.opf"] = (
            b'<?xml version="1.0"?>'
            b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            b"<metadata/>"
            b"<manifest>"
            b'<item id="ch1" href="text/ch1.ttf" media-type="font/ttf"/>'
            b"</manifest>"
            b'<spine><itemref idref="ch1"/></spine></package>'
        )
        spine_spoof["OEBPS/text/ch1.ttf"] = b"fontdata"
        spine_spoof["META-INF/encryption.xml"] = (
            b'<?xml version="1.0"?>'
            b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
            b'<EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
            b'<CipherData><CipherReference URI="OEBPS/text/ch1.ttf"/></CipherData>'
            b"</EncryptedData></encryption>"
        )
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(list(spine_spoof.items())))

    def test_nested_figcaption_inside_figure_scales_linearly(self):
        entries = dict(_sample_epub3_entries())
        depth = 55
        opening = "".join(
            f"<figure><figcaption>cap{d} "
            + "".join(f"<span>i{d}_{j}</span>" for j in range(25))
            for d in range(depth)
        ).encode()
        closing = b"</figcaption></figure>" * depth
        entries["OEBPS/text/ch1.xhtml"] = (
            b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body>'
            + opening
            + closing
            + b"</body></html>"
        )
        t0 = time.monotonic()
        doc = parse_epub_bytes(_build_zip(list(entries.items())))
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
        assert "cap0" in doc.chapters[0].text

    def test_percent_encoded_control_or_backslash_in_fragment_and_err_repr(self):
        base = dict(_sample_epub3_entries())
        for bad_frag in ("#sec%001", "#sec%0a1", "#sec%5cevil"):
            base_copy = dict(base)
            base_copy["OEBPS/text/ch1.xhtml"] = (
                '<?xml version="1.0"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
                f'<p><a href="{bad_frag}">bad</a></p></body></html>'
            ).encode()
            with self.subTest(frag=bad_frag), _raises_epub_error():
                parse_epub_bytes(_build_zip(list(base_copy.items())))

        # Long untrusted entity name is truncated by _err_repr in error messages
        long_entity = "e" * 400
        bad_entity_xhtml = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            f"<p>&{long_entity};</p></body></html>"
        ).encode()
        caught_msg = ""
        try:
            parse_epub_bytes(
                _build_zip(
                    list({**base, "OEBPS/text/ch1.xhtml": bad_entity_xhtml}.items())
                )
            )
        except EpubError as exc:
            caught_msg = str(exc)
        else:
            raise _MissingEpubError
        assert len(caught_msg) < 350
        assert "..." in caught_msg

    def test_xml_namespace_uri_limits_and_interning(self):
        base = dict(_sample_epub3_entries())

        # Oversized default xmlns (> max_xml_ns_bytes = 512)
        long_ns = "https://example.com/" + ("n" * 520)
        oversized_default_ns = (
            '<?xml version="1.0"?>'
            f'<html xmlns="{long_ns}"><body><p>hi</p></body></html>'
        ).encode()
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "OEBPS/text/ch1.xhtml": oversized_default_ns}.items())
                )
            )

        # Oversized prefixed xmlns:a on elements and attributes
        oversized_elem_prefix_ns = (
            '<?xml version="1.0"?>'
            f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:a="{long_ns}">'
            "<body><a:p>hi</a:p></body></html>"
        ).encode()
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list(
                        {
                            **base,
                            "OEBPS/text/ch1.xhtml": oversized_elem_prefix_ns,
                        }.items()
                    )
                )
            )

        oversized_attr_prefix_ns = (
            '<?xml version="1.0"?>'
            f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:a="{long_ns}">'
            '<body><p a:k="v">hi</p></body></html>'
        ).encode()
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list(
                        {
                            **base,
                            "OEBPS/text/ch1.xhtml": oversized_attr_prefix_ns,
                        }.items()
                    )
                )
            )

        # Excessive distinct namespace URI count (> max_xml_ns_uris = 256)
        many_decls = " ".join(f'xmlns:n{i}="urn:n:{i}"' for i in range(260))
        too_many_ns_xhtml = (
            '<?xml version="1.0"?>'
            f'<html xmlns="http://www.w3.org/1999/xhtml" {many_decls}>'
            "<body><p>hi</p></body></html>"
        ).encode()
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "OEBPS/text/ch1.xhtml": too_many_ns_xhtml}.items())
                )
            )

        # Excessive total namespace declaration count (> max_xml_ns_decls)
        redundant_55 = "".join(
            '<svg xmlns="http://www.w3.org/2000/svg"/>' for _ in range(55)
        )
        too_many_decls_xhtml = (
            '<?xml version="1.0"?>'
            f'<html xmlns="http://www.w3.org/1999/xhtml"><body>{redundant_55}</body></html>'
        ).encode()
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "OEBPS/text/ch1.xhtml": too_many_decls_xhtml}.items())
                ),
                limits=EpubLimits(max_xml_ns_decls=50),
            )

        # Valid 512-byte namespace repeated across 5,000 elements uses bounded memory
        from django_ergo.conversation.epub import DEFAULT_EPUB_LIMITS
        from django_ergo.conversation.epub import _parse_xml_bytes

        valid_512_ns = "urn:" + ("x" * 508)
        assert len(valid_512_ns.encode("utf-8")) == 512
        repeated_elems = '<b a:k="1"/>' * 5_000
        bounded_svg = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            f'<body><svg xmlns="{valid_512_ns}" xmlns:a="{valid_512_ns}">'
            f"{repeated_elems}</svg></body></html>"
        ).encode()
        tracemalloc.start()
        try:
            root_node, node_count = _parse_xml_bytes(
                bounded_svg, "bounded.xhtml", DEFAULT_EPUB_LIMITS
            )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert node_count == 5_003
        assert peak < 5 * 1024 * 1024
        svg_node = root_node.children[0].children[0]
        assert svg_node.children[0].ns is svg_node.children[1].ns
        assert svg_node.children[0].local is svg_node.children[1].local

        stored_entries = {
            **base,
            "OEBPS/text/ch1.xhtml": (bounded_svg, zipfile.ZIP_STORED, 0),
        }
        doc = parse_epub_bytes(_build_zip(list(stored_entries.items())))
        assert len(doc.chapters) == 2

    def test_redundant_xmlns_allowed_and_unique_attrs_bounded(self):
        from django_ergo.conversation.epub import DEFAULT_EPUB_LIMITS
        from django_ergo.conversation.epub import _parse_xml_bytes

        base = dict(_sample_epub3_entries())

        # >256 redundant inline xmlns declarations for the same URI succeed (N-NEW-1)
        redundant_300 = "".join(
            f'<svg xmlns="http://www.w3.org/2000/svg"><title>Eq {i}</title></svg>'
            for i in range(300)
        )
        many_redundant_xhtml = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            f"<body><p>Math</p>{redundant_300}</body></html>"
        ).encode()
        redundant_doc = parse_epub_bytes(
            _build_zip(
                list({**base, "OEBPS/text/ch1.xhtml": many_redundant_xhtml}.items())
            )
        )
        assert len(redundant_doc.chapters) == 2

        # Unique prefixed attributes with 512-byte ns avoid memory amplification (M-NEW-4)
        valid_512_ns = "urn:" + ("x" * 508)
        unique_chunks = []
        attr_idx = 0
        for _ in range(750):
            attr_list = " ".join(f'a:k{attr_idx + j}=""' for j in range(200))
            attr_idx += 200
            unique_chunks.append(f"<b {attr_list}/>")
        unique_attr_xml = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            f'<body><svg xmlns="{valid_512_ns}" xmlns:a="{valid_512_ns}">'
            + "".join(unique_chunks)
            + "</svg></body></html>"
        ).encode()
        assert 1_500_000 <= len(unique_attr_xml) <= DEFAULT_EPUB_LIMITS.max_xml_bytes
        tracemalloc.start()
        try:
            unique_root, unique_nodes = _parse_xml_bytes(
                unique_attr_xml, "unique-attrs.xhtml", DEFAULT_EPUB_LIMITS
            )
            _, unique_peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert unique_nodes == 753
        # Flat dict[tuple[str, str], str] trades ~10 MiB for 150k 2-tuples on
        # single-node-heavy XML while cutting 100k-node peak by ~52% below;
        # still far below the >75 MiB un-interned 512B-NS amplification floor.
        assert unique_peak < 40 * 1024 * 1024
        first_b = unique_root.children[0].children[0].children[0]
        assert first_b.get_ns_attr(valid_512_ns, "k0") == ""
        assert first_b.attrs == {}

        # 100,000 elements x 2 distinct-NS attrs stays compact with flat ns_attrs + _EMPTY_ATTRS
        valid_512_ns_b = "urn:b:" + ("y" * 506)
        dense_xml = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            f'<body><svg xmlns:a="{valid_512_ns}" xmlns:b="{valid_512_ns_b}">'
            + ('<b a:k="1" b:m="2"/>' * 99_997)
            + "</svg></body></html>"
        ).encode()
        tracemalloc.start()
        try:
            dense_root, dense_nodes = _parse_xml_bytes(
                dense_xml, "dense-ns-attrs.xhtml", DEFAULT_EPUB_LIMITS
            )
            _, dense_peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert dense_nodes == 100_000
        assert dense_peak < 45 * 1024 * 1024
        dense_b = dense_root.children[0].children[0].children[0]
        assert dense_b.attrs == {}
        assert dense_b.get_ns_attr(valid_512_ns, "k") == "1"
        assert dense_b.get_ns_attr(valid_512_ns_b, "m") == "2"
        assert list(dense_b.iter_attrs_by_local("m")) == ["2"]

        # Namespaced attribute lookups (epub:type, xlink:href, arbitrary *:href) work
        custom_href_xhtml = (
            b'<?xml version="1.0"?>'
            b'<html xmlns="http://www.w3.org/1999/xhtml" '
            b'xmlns:custom="urn:custom">'
            b'<body><a href="ch2.xhtml" custom:href="javascript:alert(1)">x</a></body></html>'
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    list({**base, "OEBPS/text/ch1.xhtml": custom_href_xhtml}.items())
                )
            )

    def test_eocd_precheck_parser_differential_bypasses(self):
        from django_ergo.conversation.epub import _precheck_eocd_entries

        def _assert_precheck_rejects(archive_bytes: bytes) -> None:
            with zipfile.ZipFile(io.BytesIO(archive_bytes), "r") as zf:
                assert len(zf.infolist()) == 30
            with _raises_epub_error():
                _precheck_eocd_entries(archive_bytes, 10)
            with mock.patch("zipfile.ZipFile") as mock_zf:
                with _raises_epub_error():
                    parse_epub_bytes(archive_bytes, limits=EpubLimits(max_entries=10))
                mock_zf.assert_not_called()

        thirty_entries = [
            *_sample_epub3_entries(),
            *((f"OEBPS/extra/f{i}.txt", b"x") for i in range(22)),
        ]
        raw_30 = bytearray(_build_zip(thirty_entries))
        eocd_pos = raw_30.rfind(b"PK\x05\x06")
        _, _, _, _, real_size_cd, real_offset_cd, _ = struct.unpack_from(
            "<HHHHIIH", raw_30, eocd_pos + 4
        )

        # Bypass 2A: fake 1-entry PK\x01\x02 at offset_cd=0 while real CD is at endrec_pos - size_cd
        fake_cd_entry = (
            struct.pack(
                "<4sHHHHHHIIIHHHHHII",
                b"PK\x01\x02",
                20,
                20,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                1,
                0,
                0,
                0,
                0,
                0,
                0,
            )
            + b"a"
        )
        prefix_pad = fake_cd_entry.ljust(real_offset_cd, b"\x00")
        bypass_2a = bytearray(prefix_pad + raw_30)
        struct.pack_into(
            "<HHII", bypass_2a, len(prefix_pad) + eocd_pos + 8, 1, 1, real_size_cd, 0
        )
        _assert_precheck_rejects(bytes(bypass_2a))

        # Bypass 2B: ZIP64 Locator + ZIP64 EOCD without 0xFFFF / 0xFFFFFFFF 32-bit sentinels
        cd_bytes = bytes(raw_30[real_offset_cd : real_offset_cd + real_size_cd])
        z64_pos_2b = real_offset_cd + len(cd_bytes)
        z64_rec_2b = struct.pack(
            "<4sQHHIIQQQQ",
            b"PK\x06\x06",
            44,
            45,
            45,
            0,
            0,
            30,
            30,
            real_size_cd,
            real_offset_cd,
        )
        z64_loc_2b = struct.pack("<4sIQI", b"PK\x06\x07", 0, z64_pos_2b, 1)
        eocd_no_sentinel = struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, 0, 0, 0)
        bypass_2b = (
            bytes(raw_30[:real_offset_cd])
            + cd_bytes
            + z64_rec_2b
            + z64_loc_2b
            + eocd_no_sentinel
        )
        _assert_precheck_rejects(bypass_2b)

        # Bypass 2C: shifted ZIP64 archive with prepended bytes (zip64_pos != loc_pos - 56)
        z64_rec_spoof_count = struct.pack(
            "<4sQHHIIQQQQ",
            b"PK\x06\x06",
            44,
            45,
            45,
            0,
            0,
            1,
            1,
            real_size_cd,
            real_offset_cd,
        )
        eocd_ffff = struct.pack(
            "<4sHHHHIIH",
            b"PK\x05\x06",
            0,
            0,
            0xFFFF,
            0xFFFF,
            0xFFFFFFFF,
            0xFFFFFFFF,
            0,
        )
        unshifted_z64 = (
            bytes(raw_30[:real_offset_cd])
            + cd_bytes
            + z64_rec_spoof_count
            + z64_loc_2b
            + eocd_ffff
        )
        bypass_2c = (b"PREPENDED_GARBAGE_" * 10) + unshifted_z64
        _assert_precheck_rejects(bypass_2c)

        # Valid prepended ZIP64 archive within max_entries passes cleanly
        valid_8 = bytearray(_build_zip(_sample_epub3_entries()))
        v_eocd = valid_8.rfind(b"PK\x05\x06")
        _, _, _, _, v_cd_size, v_cd_offset, _ = struct.unpack_from(
            "<HHHHIIH", valid_8, v_eocd + 4
        )
        v_z64_rec = struct.pack(
            "<4sQHHIIQQQQ",
            b"PK\x06\x06",
            44,
            45,
            45,
            0,
            0,
            8,
            8,
            v_cd_size,
            v_cd_offset,
        )
        v_z64_loc = struct.pack("<4sIQI", b"PK\x06\x07", 0, v_eocd, 1)
        valid_prepended_z64 = (
            (b"PREPENDED" * 8)
            + bytes(valid_8[:v_eocd])
            + v_z64_rec
            + v_z64_loc
            + eocd_ffff
        )
        _precheck_eocd_entries(valid_prepended_z64, 2_000)
        assert (
            parse_epub_bytes(valid_prepended_z64).metadata.title == "Safe Parsing Guide"
        )

    def test_eocd_precheck_decoy_and_65558_window(self):
        from django_ergo.conversation.epub import _precheck_eocd_entries

        def _assert_precheck_rejects(archive_bytes: bytes) -> None:
            with zipfile.ZipFile(io.BytesIO(archive_bytes), "r") as zf:
                assert len(zf.infolist()) == 30
            with _raises_epub_error():
                _precheck_eocd_entries(archive_bytes, 10)
            with mock.patch("zipfile.ZipFile") as mock_zf:
                with _raises_epub_error():
                    parse_epub_bytes(archive_bytes, limits=EpubLimits(max_entries=10))
                mock_zf.assert_not_called()

        thirty_entries = [
            *_sample_epub3_entries(),
            *((f"OEBPS/extra/f{i}.txt", b"x") for i in range(22)),
        ]
        raw_30 = bytearray(_build_zip(thirty_entries))
        eocd_pos = raw_30.rfind(b"PK\x05\x06")

        # Bypass 2D (M-NEW-5): earlier decoy EOCD P1 matching EOF while real EOCD P2
        # has >max_entries entries and 1 trailing byte after P2
        decoy_prefix_len = 100
        real_plus_trailer_len = len(raw_30) + 1
        decoy_eocd = struct.pack(
            "<4sHHHHIIH",
            b"PK\x05\x06",
            0,
            0,
            1,
            1,
            0,
            0,
            real_plus_trailer_len,
        )
        bypass_2d = (b"\x00" * decoy_prefix_len) + decoy_eocd + bytes(raw_30) + b"\x00"
        _assert_precheck_rejects(bypass_2d)

        # Bypass 2E (M-NEW-5): EOCD at len(data) - 65_557 and len(data) - 65_558
        eocd_at_65557 = bytearray(raw_30)
        struct.pack_into("<H", eocd_at_65557, eocd_pos + 20, 65_535)
        eocd_at_65557.extend(b"c" * 65_535)
        bytes_65557 = bytes(eocd_at_65557)
        assert len(bytes_65557) - eocd_pos == 65_557
        _assert_precheck_rejects(bytes_65557)

        bytes_65558 = bytes_65557 + b"\x00"
        assert len(bytes_65558) - eocd_pos == 65_558
        if getattr(zipfile, "ZIP_MAX_COMMENT", 65_535) >= 65_536:
            _assert_precheck_rejects(bytes_65558)
        else:
            with _raises_epub_error():
                _precheck_eocd_entries(bytes_65558, 10)
            with mock.patch("zipfile.ZipFile") as mock_zf:
                with _raises_epub_error():
                    parse_epub_bytes(bytes_65558, limits=EpubLimits(max_entries=10))
                mock_zf.assert_not_called()

    def test_svg_dual_href_and_nested_skip_element_validation(self):
        base = dict(_sample_epub3_entries())
        cases = [
            '<image xlink:href="../images/arch.png" href="file:///etc/passwd"/>',
            '<image href="../images/arch.png" xlink:href="https://evil.example/x.png"/>',
            '<image xmlns:custom="urn:custom" custom:href="https://evil.example/x.png"/>',
            '<object data="https://evil.example/x"/>',
            '<template><image href="https://evil.example/x.png"/></template>',
            '<title><image href="https://evil.example/x.png"/></title>',
            '<desc><image href="https://evil.example/x.png"/></desc>',
            '<text><tspan><object data="https://evil.example/x"/></tspan></text>',
        ]
        for fragment in cases:
            inline_xhtml = (
                '<?xml version="1.0"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:xlink="http://www.w3.org/1999/xlink"><body>'
                f"<svg>{fragment}</svg>"
                "</body></html>"
            ).encode()
            with self.subTest(inline=fragment), _raises_epub_error():
                parse_epub_bytes(
                    _build_zip(
                        list({**base, "OEBPS/text/ch1.xhtml": inline_xhtml}.items())
                    )
                )

            svg_opf = (
                b'<?xml version="1.0"?>'
                b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
                b'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>SVG</dc:title></metadata>'
                b"<manifest>"
                b'<item id="s1" href="fig.svg" media-type="image/svg+xml"/>'
                b"</manifest>"
                b'<spine><itemref idref="s1"/></spine></package>'
            )
            spine_svg = (
                '<?xml version="1.0"?>'
                '<svg xmlns="http://www.w3.org/2000/svg" '
                'xmlns:xlink="http://www.w3.org/1999/xlink">'
                f"{fragment.replace('../images/arch.png', 'images/arch.png')}"
                "</svg>"
            ).encode()
            with self.subTest(spine=fragment), _raises_epub_error():
                parse_epub_bytes(
                    _build_zip(
                        [
                            ("mimetype", b"application/epub+zip"),
                            ("META-INF/container.xml", _container_xml("content.opf")),
                            ("content.opf", svg_opf),
                            ("fig.svg", spine_svg),
                            ("images/arch.png", b"\x89PNG\r\n\x1a\narch"),
                        ]
                    )
                )

        # Standalone image/svg+xml spine item with non-<svg> root <object> (N-NEW-2)
        svg_opf = (
            b'<?xml version="1.0"?>'
            b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            b'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>SVG</dc:title></metadata>'
            b"<manifest>"
            b'<item id="s1" href="fig.svg" media-type="image/svg+xml"/>'
            b"</manifest>"
            b'<spine><itemref idref="s1"/></spine></package>'
        )
        for bad_root in (
            b'<?xml version="1.0"?><object xmlns="http://www.w3.org/1999/xhtml" data="https://evil.example/x"/>',
            b'<?xml version="1.0"?><template xmlns="http://www.w3.org/1999/xhtml"><image href="https://evil.example/x.png"/></template>',
        ):
            with self.subTest(bad_svg_root=bad_root), _raises_epub_error():
                parse_epub_bytes(
                    _build_zip(
                        [
                            ("mimetype", b"application/epub+zip"),
                            ("META-INF/container.xml", _container_xml("content.opf")),
                            ("content.opf", svg_opf),
                            ("fig.svg", bad_root),
                        ]
                    )
                )

    def test_zip_unicode_path_extra_and_orig_filename_validation(self):
        # 1. 0x7075 zip-slip alias: raw CD/LH name ../../etc/passwd with valid-CRC32 0x7075 -> OEBPS/innocent.txt
        raw_evil = b"../../etc/passwd"
        placeholder_evil = "OEBPS/innoc.txt!"
        assert len(raw_evil) == len(placeholder_evil)
        extra_innocent = _make_unicode_path_extra(raw_evil, b"OEBPS/innocent.txt")
        zip_slip_alias = _patch_zip_entry_bytes(
            _build_zip(
                [
                    *_sample_epub3_entries(),
                    (
                        placeholder_evil,
                        (b"secret", zipfile.ZIP_DEFLATED, 0, extra_innocent),
                    ),
                ]
            ),
            placeholder_evil.encode("ascii"),
            raw_evil,
        )
        with _raises_epub_error():
            parse_epub_bytes(zip_slip_alias)

        # 2. 0x7075 embedded-NUL payload with valid CRC32
        raw_safe = b"OEBPS/safe_target.txt"
        extra_nul = _make_unicode_path_extra(
            raw_safe, b"OEBPS/innocent.txt\x00../../etc/passwd"
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    [
                        *_sample_epub3_entries(),
                        (
                            raw_safe.decode("ascii"),
                            (b"payload", zipfile.ZIP_DEFLATED, 0, extra_nul),
                        ),
                    ]
                )
            )

        # 3. 0x7075 cross-entry alias collisions (orig_filename <-> filename, case-insensitive)
        # Entry A: orig=OEBPS/extra/a.txt, 0x7075 -> OEBPS/extra/b.txt
        # Entry B: orig=OEBPS/extra/c.txt, 0x7075 -> OEBPS/extra/A.TXT
        extra_a_to_b = _make_unicode_path_extra(
            b"OEBPS/extra/a.txt", b"OEBPS/extra/b.txt"
        )
        extra_c_to_a = _make_unicode_path_extra(
            b"OEBPS/extra/c.txt", b"OEBPS/extra/A.TXT"
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    [
                        *_sample_epub3_entries(),
                        (
                            "OEBPS/extra/a.txt",
                            (b"one", zipfile.ZIP_DEFLATED, 0, extra_a_to_b),
                        ),
                        (
                            "OEBPS/extra/c.txt",
                            (b"two", zipfile.ZIP_DEFLATED, 0, extra_c_to_a),
                        ),
                    ]
                )
            )

        # Reverse direction: Entry A: OEBPS/extra/b.txt (0x7075 -> OEBPS/extra/a.txt),
        # Entry B: OEBPS/extra/B.TXT (no 0x7075)
        extra_b_to_a = _make_unicode_path_extra(
            b"OEBPS/extra/b.txt", b"OEBPS/extra/a.txt"
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    [
                        *_sample_epub3_entries(),
                        (
                            "OEBPS/extra/b.txt",
                            (b"one", zipfile.ZIP_DEFLATED, 0, extra_b_to_a),
                        ),
                        ("OEBPS/extra/B.TXT", b"two"),
                    ]
                )
            )

        # 4. Malformed TLV extra headers, short 0x7075, bad UTF-8, bad non-matching CRC32, dir mismatch
        bad_extras = [
            b"\x75\x70",  # truncated TLV header (< 4 bytes)
            struct.pack("<HH", 0x7075, 10)
            + b"\x01\x00\x00\x00\x00abc",  # truncated payload
            struct.pack("<HH", 0x7075, 3) + b"\x01\x00\x00",  # 0x7075 < 5 bytes
            _make_unicode_path_extra(b"OEBPS/e.txt", b"\xff\xfe"),  # invalid UTF-8
            _make_unicode_path_extra(
                b"OEBPS/e.txt", b"../../etc/passwd", crc32_override=0xDEADBEEF
            ),  # non-matching CRC32 smuggling
            _make_unicode_path_extra(
                b"OEBPS/e.txt", b"OEBPS/e_dir/"
            ),  # file vs directory mismatch
        ]
        for bad_extra in bad_extras:
            with self.subTest(bad_extra=bad_extra), _raises_epub_error():
                parse_epub_bytes(
                    _build_zip(
                        [
                            *_sample_epub3_entries(),
                            (
                                "OEBPS/e.txt",
                                (b"x", zipfile.ZIP_DEFLATED, 0, bad_extra),
                            ),
                        ]
                    )
                )

        # 5. Positive test: legitimate non-ASCII 0x7075 Unicode Path entry parses cleanly
        # CP437 raw CD name b"OEBPS/text/caf\x9b_1.xhtml" -> UTF-8 0x7075 "OEBPS/text/café_1.xhtml"
        entries = dict(_sample_epub3_entries())
        entries["OEBPS/content.opf"] = entries["OEBPS/content.opf"].replace(
            b'href="text/ch2.xhtml"',
            b'href="text/caf\xc3\xa9_1.xhtml"',
        )
        ch2_bytes = entries.pop("OEBPS/text/ch2.xhtml")
        placeholder_cp437 = "OEBPS/text/caf_11.xhtml"
        raw_cp437 = b"OEBPS/text/caf\x9b_1.xhtml"
        utf8_target = "OEBPS/text/café_1.xhtml".encode()
        assert len(placeholder_cp437) == len(raw_cp437)
        legit_extra = _make_unicode_path_extra(raw_cp437, utf8_target)
        raw_legit_zip = _patch_zip_entry_bytes(
            _build_zip(
                [
                    *list(entries.items()),
                    (
                        placeholder_cp437,
                        (ch2_bytes, zipfile.ZIP_DEFLATED, 0, legit_extra),
                    ),
                ]
            ),
            placeholder_cp437.encode("ascii"),
            raw_cp437,
        )
        doc = parse_epub_bytes(raw_legit_zip)
        assert len(doc.chapters) == 2
        assert doc.chapters[1].path == "OEBPS/text/café_1.xhtml"

    def test_malformed_zip_headers_raise_epub_error_not_stdlib_exceptions(self):
        # 1. extract_version = 64 (> 63) raises EpubError, not NotImplementedError
        base_zip = _build_zip(_sample_epub3_entries())
        placeholder = b"OEBPS/text/ch1.xhtml"
        high_ver_zip = _patch_zip_header_fields(
            base_zip,
            placeholder,
            cd_extract_version=64,
        )
        with _raises_epub_error():
            parse_epub_bytes(high_ver_zip)

        # 2. Flag bit 0x0800 (UTF-8) + invalid UTF-8 0xff in central-directory filename
        bad_utf8_name = b"OEBPS/text/ch\xff.xhtml"
        assert len(bad_utf8_name) == len(placeholder)
        bad_cd_utf8_zip = _patch_zip_entry_bytes(
            _patch_zip_header_fields(
                base_zip,
                placeholder,
                cd_flag_bits_or=0x0800,
            ),
            placeholder,
            bad_utf8_name,
            patch_cd_name=True,
            patch_lh_name=False,
        )
        with _raises_epub_error():
            parse_epub_bytes(bad_cd_utf8_zip)

        # 3. Flag bit 0x0800 (UTF-8) + invalid UTF-8 0xff in local-file-header filename only
        # (ZipFile.__init__ succeeds via valid CD; _ArchiveReader.read_member hits it in zf.open)
        bad_lh_utf8_zip = _patch_zip_entry_bytes(
            _patch_zip_header_fields(
                base_zip,
                placeholder,
                lh_flag_bits_or=0x0800,
            ),
            placeholder,
            bad_utf8_name,
            patch_cd_name=False,
            patch_lh_name=True,
        )
        with zipfile.ZipFile(io.BytesIO(bad_lh_utf8_zip), "r") as zf:
            assert len(zf.infolist()) == len(_sample_epub3_entries())
        with _raises_epub_error():
            parse_epub_bytes(bad_lh_utf8_zip)

    def test_zip_unicode_path_version_duplicate_bad_crc_and_py311_parity(self):
        # 1. Non-v1 0x7075 record (version=0 and version=2) raises EpubError
        for bad_version in (0, 2):
            extra_bad_ver = _make_unicode_path_extra(
                b"OEBPS/e.txt",
                b"OEBPS/e.txt",
                version=bad_version,
            )
            with self.subTest(version=bad_version), _raises_epub_error():
                parse_epub_bytes(
                    _build_zip(
                        [
                            *_sample_epub3_entries(),
                            (
                                "OEBPS/e.txt",
                                (b"x", zipfile.ZIP_DEFLATED, 0, extra_bad_ver),
                            ),
                        ]
                    )
                )

        # 2. Duplicate 0x7075 records on a single entry raise EpubError
        dup_extra = _make_unicode_path_extra(
            b"OEBPS/e.txt", b"OEBPS/e1.txt"
        ) + _make_unicode_path_extra(b"OEBPS/e.txt", b"OEBPS/e2.txt")
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    [
                        *_sample_epub3_entries(),
                        ("OEBPS/e.txt", (b"x", zipfile.ZIP_DEFLATED, 0, dup_extra)),
                    ]
                )
            )

        # 3. Cross-entry collision via bad-CRC 0x7075 alias on Python 3.12+
        bad_crc_extra = _make_unicode_path_extra(
            b"OEBPS/extra/a.txt",
            b"OEBPS/extra/b.txt",
            crc32_override=0xDEADBEEF,
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    [
                        *_sample_epub3_entries(),
                        (
                            "OEBPS/extra/a.txt",
                            (b"one", zipfile.ZIP_DEFLATED, 0, bad_crc_extra),
                        ),
                        ("OEBPS/extra/B.TXT", b"two"),
                    ]
                )
            )

        # File-vs-directory collision via bad-CRC 0x7075 alias
        dir_mode = (stat.S_IFDIR | 0o755) << 16
        bad_crc_dir_extra = _make_unicode_path_extra(
            b"OEBPS/extra_dir/",
            b"OEBPS/alias_dir/",
            crc32_override=0xDEADBEEF,
        )
        with _raises_epub_error():
            parse_epub_bytes(
                _build_zip(
                    [
                        *_sample_epub3_entries(),
                        (
                            "OEBPS/extra_dir/",
                            (b"", zipfile.ZIP_STORED, dir_mode, bad_crc_dir_extra),
                        ),
                        ("OEBPS/ALIAS_DIR", b"conflict"),
                    ]
                )
            )

        # 4. Simulated Python 3.11 parity (zipfile leaves info.filename == info.orig_filename)
        entries = dict(_sample_epub3_entries())
        entries["OEBPS/content.opf"] = entries["OEBPS/content.opf"].replace(
            b'href="text/ch2.xhtml"',
            b'href="text/caf\xc3\xa9_1.xhtml"',
        )
        ch2_bytes = entries.pop("OEBPS/text/ch2.xhtml")
        placeholder_cp437 = "OEBPS/text/caf_11.xhtml"
        raw_cp437 = b"OEBPS/text/caf\x9b_1.xhtml"
        utf8_target = "OEBPS/text/café_1.xhtml".encode()
        legit_extra = _make_unicode_path_extra(raw_cp437, utf8_target)
        raw_legit_zip = _patch_zip_entry_bytes(
            _build_zip(
                [
                    *list(entries.items()),
                    (
                        placeholder_cp437,
                        (ch2_bytes, zipfile.ZIP_DEFLATED, 0, legit_extra),
                    ),
                ]
            ),
            placeholder_cp437.encode("ascii"),
            raw_cp437,
        )
        with mock.patch.object(zipfile.ZipInfo, "_decodeExtra", return_value=None):
            doc = parse_epub_bytes(raw_legit_zip)
            assert len(doc.chapters) == 2
            assert doc.chapters[1].path == "OEBPS/text/café_1.xhtml"

            # Cross-entry collision must also fail when zipfile does not rewrite info.filename
            collision_extra = _make_unicode_path_extra(
                raw_cp437,
                b"OEBPS/extra/target.txt",
            )
            raw_collision_zip = _patch_zip_entry_bytes(
                _build_zip(
                    [
                        *_sample_epub3_entries(),
                        (
                            placeholder_cp437,
                            (b"one", zipfile.ZIP_DEFLATED, 0, collision_extra),
                        ),
                        ("OEBPS/extra/TARGET.TXT", b"two"),
                    ]
                ),
                placeholder_cp437.encode("ascii"),
                raw_cp437,
            )
            with _raises_epub_error():
                parse_epub_bytes(raw_collision_zip)

    def test_zip_header_offset_bounds_and_seek_errors_raise_epub_error(self):
        from django_ergo.conversation.epub import _ArchiveReader

        # 1. End-to-end crafted ZIP64 extra field with header_offset >= 2**63 on file & directory
        for entry_name, spec_extra in (
            ("OEBPS/extra.txt", (b"data", zipfile.ZIP_DEFLATED, 0)),
            ("OEBPS/bad_dir/", (b"", zipfile.ZIP_STORED, (stat.S_IFDIR | 0o755) << 16)),
        ):
            zip64_extra = struct.pack("<HHQ", 0x0001, 8, 1 << 63)
            raw = bytearray(
                _build_zip(
                    [
                        *_sample_epub3_entries(),
                        (entry_name, (*spec_extra, zip64_extra)),
                    ]
                )
            )
            cd_idx = raw.rfind(entry_name.encode("ascii"))
            cd_start = raw.rfind(b"PK\x01\x02", 0, cd_idx)
            assert cd_start >= 0
            struct.pack_into("<I", raw, cd_start + 42, 0xFFFF_FFFF)
            with self.subTest(entry_name=entry_name), _raises_epub_error():
                parse_epub_bytes(bytes(raw))

        # 2. End-to-end negative info.header_offset via crafted EOCD offset_cd (negative concat)
        base_zip = bytearray(_build_zip(_sample_epub3_entries()))
        eocd_idx = base_zip.rfind(b"PK\x05\x06")
        assert eocd_idx >= 0
        # Shift offset_cd well past len(base_zip) so ZipFile computes negative concat -> negative header_offset
        struct.pack_into("<I", base_zip, eocd_idx + 16, len(base_zip) + 10_000)
        with _raises_epub_error():
            parse_epub_bytes(bytes(base_zip))

        # 3. Directly on _ArchiveReader.read_member with negative and >= 2**63 header_offset
        clean_zip = _build_zip(_sample_epub3_entries())
        for bad_offset in (-1, 1 << 63):
            with (
                self.subTest(bad_offset=bad_offset),
                zipfile.ZipFile(io.BytesIO(clean_zip), "r") as zf,
            ):
                members = {info.filename: info for info in zf.infolist()}
                members["OEBPS/text/ch1.xhtml"].header_offset = bad_offset
                reader = _ArchiveReader(zf, members, len(clean_zip), EpubLimits())
                with _raises_epub_error():
                    reader.read_member("OEBPS/text/ch1.xhtml")

        # 4. ValueError / OverflowError from ZipFile.infolist() converts to EpubError
        for exc in (ValueError("bad seek"), OverflowError("offset too large")):
            with (
                self.subTest(exc=type(exc).__name__),
                mock.patch.object(zipfile.ZipFile, "infolist", side_effect=exc),
                _raises_epub_error(),
            ):
                parse_epub_bytes(clean_zip)

    def test_malformed_ipv6_urls_raise_epub_error_not_value_error(self):
        from django_ergo.conversation.epub import _is_allowed_doctype

        # 1. OPF manifest / internal href (_resolve_internal_href)
        for bad_href in ("http://[::1", "//[bad"):
            entries = dict(_sample_epub3_entries())
            entries["OEBPS/content.opf"] = entries["OEBPS/content.opf"].replace(
                b'href="text/ch1.xhtml"',
                f'href="{bad_href}"'.encode(),
            )
            with self.subTest(opf_href=bad_href), _raises_epub_error():
                parse_epub_bytes(_build_zip(list(entries.items())))

        # 2. XHTML chapter <a href=...> link (_validate_chapter_link)
        for bad_link in ("http://[::1", "//[bad"):
            entries = dict(_sample_epub3_entries())
            entries["OEBPS/text/ch1.xhtml"] = (
                b'<?xml version="1.0" encoding="UTF-8"?>\n'
                b'<html xmlns="http://www.w3.org/1999/xhtml">\n'
                b"  <head><title>Ch1</title></head>\n"
                + f'  <body><p><a href="{bad_link}">bad</a></p></body>\n'.encode()
                + b"</html>\n"
            )
            with self.subTest(chapter_link=bad_link), _raises_epub_error():
                parse_epub_bytes(_build_zip(list(entries.items())))

        # 3. XML DOCTYPE system identifier (_is_allowed_doctype)
        assert not _is_allowed_doctype(
            "html", "http://[::1", "-//W3C//DTD XHTML 1.1//EN"
        )
        entries = dict(_sample_epub3_entries())
        entries["OEBPS/text/ch1.xhtml"] = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://[::1">\n'
            b'<html xmlns="http://www.w3.org/1999/xhtml">\n'
            b"  <head><title>Ch1</title></head>\n"
            b"  <body><p>Hello</p></body>\n"
            b"</html>\n"
        )
        with _raises_epub_error():
            parse_epub_bytes(_build_zip(list(entries.items())))
