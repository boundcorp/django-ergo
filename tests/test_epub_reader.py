"""Unit and adversarial tests for the safe zero-extraction EPUB reader."""

from __future__ import annotations

import contextlib
import io
import stat
import struct
import unittest
import zipfile
import zlib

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


def _build_zip(entries: list[tuple[str, bytes | tuple[bytes, int, int]]]) -> bytes:
    """Build a ZIP archive in memory.

    Each value may be raw ``bytes`` or ``(raw_bytes, compress_type, external_attr)``.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, spec in entries:
            if isinstance(spec, tuple):
                data, compress_type, external_attr = spec
                info = zipfile.ZipInfo(name)
                info.compress_type = compress_type
                info.external_attr = external_attr
                zf.writestr(info, data)
            else:
                compress = (
                    zipfile.ZIP_STORED if name == "mimetype" else zipfile.ZIP_DEFLATED
                )
                zf.writestr(name, spec, compress_type=compress)
    return buf.getvalue()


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
        entries = _sample_epub3_entries()
        entries.append(
            (
                "META-INF/encryption.xml",
                (
                    b'<?xml version="1.0"?>'
                    b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    b'<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#">'
                    b'<EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
                    b"</EncryptedData></encryption>"
                ),
            )
        )
        doc = parse_epub_bytes(_build_zip(entries))
        assert doc.metadata.title == "Safe Parsing Guide"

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
            "OEBPS/\x00bad.xhtml",
        ]
        for bad in bad_names:
            entries = [*_sample_epub3_entries(), (bad, b"evil")]
            with self.subTest(bad=bad), _raises_epub_error():
                parse_epub_bytes(_build_zip(entries))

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

        # Direct SVG spine item
        svg_opf = (
            b'<?xml version="1.0"?>'
            b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            b'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>SVG</dc:title></metadata>'
            b'<manifest><item id="s1" href="fig.svg" media-type="image/svg+xml"/></manifest>'
            b'<spine><itemref idref="s1"/></spine></package>'
        )
        svg_doc = (
            b'<?xml version="1.0"?>'
            b'<svg xmlns="http://www.w3.org/2000/svg"><title>Board</title>'
            b"<desc>Circuit diagram</desc></svg>"
        )
        doc = parse_epub_bytes(
            _build_zip(
                [
                    ("mimetype", b"application/epub+zip"),
                    ("META-INF/container.xml", _container_xml("content.opf")),
                    ("content.opf", svg_opf),
                    ("fig.svg", svg_doc),
                ]
            )
        )
        assert len(doc.chapters) == 1
        assert doc.images[0].kind == "diagram"
        assert doc.images[0].caption == "Board"
        assert doc.images[0].alt == "Circuit diagram"
