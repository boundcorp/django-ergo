"""Integration tests for EPUB attachments in ``AttachmentsPlugin`` and message blocks."""

from __future__ import annotations

import hashlib
import mimetypes

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model

from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.attachments import Attachment
from django_ergo.conversation.attachments import claude_block
from django_ergo.conversation.attachments import guess_media_type
from django_ergo.conversation.attachments import model_readable
from django_ergo.conversation.attachments import openai_part
from django_ergo.conversation.attachments import read_text
from django_ergo.conversation.attachments import save_session_file
from django_ergo.conversation.epub import EpubError
from django_ergo.conversation.models import ConversationAttachment
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import PrivateExport
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.tool_dispatch import ToolError
from tests.test_attachment_ranges import follow
from tests.test_bot_plugins import files_bot
from tests.test_epub_reader import _build_zip
from tests.test_epub_reader import _sample_epub2_entries
from tests.test_epub_reader import _sample_epub3_entries

User = get_user_model()


@pytest.fixture
def epub_world(tmp_path, settings):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, _, plugin = files_bot(tmp_path, config="max_bytes: 500")
    lee = User.objects.create(username="lee-epub")
    other = User.objects.create(username="other-epub")
    mine = ConversationSession.objects.create(user=lee, bot_name="filer")
    older = ConversationSession.objects.create(user=lee, bot_name="filer")
    theirs = ConversationSession.objects.create(user=other, bot_name="filer")
    return {
        "plugin": plugin,
        "ctx": ToolContext(bot=bot, session=mine, user=lee),
        "mine": mine,
        "older": older,
        "theirs": theirs,
        "lee": lee,
        "tmp_path": tmp_path,
    }


def _large_epub_bytes() -> bytes:
    entries = _sample_epub3_entries()
    big_body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><body><h1>Chapter One</h1>'
        + "".join(
            f"<p>Section {i}: unicode dash — café 😀 " + ("word " * 80) + "</p>\n"
            for i in range(180)
        )
        + "</body></html>"
    ).encode("utf-8")
    return _build_zip(
        [(n, big_body if n == "OEBPS/text/ch1.xhtml" else d) for n, d in entries]
    )


@pytest.mark.django_db
def test_epub_media_type_and_existing_model_placeholder_contract(
    epub_world, monkeypatch
):
    raw = _build_zip(_sample_epub3_entries())
    epub_path = epub_world["tmp_path"] / "guide.epub"
    epub_path.write_bytes(raw)

    monkeypatch.setattr(mimetypes, "guess_type", lambda *_args, **_kwargs: (None, None))
    attachment = Attachment.from_path(epub_path)
    assert attachment.media_type == "application/epub+zip"
    assert attachment.kind == "document"
    assert guess_media_type("BOOK.EPUB") == "application/epub+zip"

    row = save_session_file(epub_world["mine"], "guide.epub", raw)
    assert row.media_type == "application/epub+zip"
    assert not model_readable(row)

    # Native model blocks keep using the text stand-in pointing tools at the id.
    block = claude_block(row)
    assert block["type"] == "text"
    assert f"guide.epub (application/epub+zip), file id {row.id}" in block["text"]
    assert openai_part(row) == block

    # read_text helper extracts structured EPUB content cleanly.
    extracted = read_text(row)
    assert "Safe Parsing Guide" in extracted
    assert "Foundations" in extracted


@pytest.mark.django_db
def test_attachments_read_supports_epub2_and_epub3_without_look_hint(epub_world):
    plugin, ctx = epub_world["plugin"], epub_world["ctx"]
    row3 = save_session_file(
        epub_world["mine"], "guide.epub", _build_zip(_sample_epub3_entries())
    )
    out3 = plugin.read(ctx, str(row3.id))
    assert out3.startswith("# guide.epub (application/epub+zip)\n\n")
    assert "use ergo_attachments_look" not in out3
    assert "## Metadata" in out3 and "Title: Safe Parsing Guide" in out3
    assert "## Table of Contents (EPUB 3 nav)" in out3
    assert "1.1 Basics (OEBPS/text/ch1.xhtml#sec-1)" in out3
    assert "## Images and Diagrams (3)" in out3
    assert "Figure 1: Safe EPUB Pipeline" in out3
    assert "## Spine Content" in out3

    save_session_file(
        epub_world["mine"],
        "legacy.epub",
        _build_zip(_sample_epub2_entries()),
        media_type="application/octet-stream",
    )
    out2 = plugin.read(ctx, "legacy.epub")
    assert "## Table of Contents (EPUB 2 NCX)" in out2
    assert "Part I (part1.xhtml)" in out2
    assert "First chapter — EPUB 2 content." in out2

    # ergo_attachments_look on an EPUB delegates cleanly to read.
    assert plugin.look(ctx, str(row3.id)) == out3


@pytest.mark.django_db
def test_epub_pagination_version_and_range_contracts(epub_world):
    plugin, ctx = epub_world["plugin"], epub_world["ctx"]
    raw = _large_epub_bytes()
    row = save_session_file(epub_world["mine"], "long.epub", raw)

    first = plugin.read(ctx, str(row.id))
    assert f"sha256 {row.sha256[:12]}" in first
    assert "version 1" in first
    assert "start_byte=" in first

    # Follow pagination cursors end-to-end without gaps or overlaps.
    import re

    total = int(re.search(r"bytes \d+:\d+ of (\d+)", first)[1])
    spans = follow(plugin, ctx, str(row.id), total)
    assert spans[0][0] == 0 and spans[-1][1] == total

    # Line range read works identically to text attachments.
    ranged = plugin.read(ctx, str(row.id), start_line=1, end_line=5)
    assert "lines 1-5 of " in ranged
    assert "1: ## Metadata" in ranged

    # Stale precondition raises ToolError(category="stale_version").
    with pytest.raises(ToolError) as caught:
        plugin.read(ctx, str(row.id), start_byte=0, expected_sha256="0" * 12)
    assert caught.value.category == "stale_version"
    with pytest.raises(ToolError, match="changed since"):
        plugin.read(ctx, str(row.id), expected_version=99)


@pytest.mark.django_db
def test_epub_authorization_and_private_exports_enforced(epub_world):
    plugin, ctx = epub_world["plugin"], epub_world["ctx"]
    raw = _build_zip(_sample_epub3_entries())
    secret = save_session_file(epub_world["theirs"], "secret.epub", raw)
    with pytest.raises(ValueError, match="No file"):
        plugin.read(ctx, str(secret.id))
    with pytest.raises(ValueError, match="No session"):
        plugin.read(ctx, "secret.epub", str(epub_world["theirs"].id))

    older_book = save_session_file(epub_world["older"], "old.epub", raw)
    assert "Safe Parsing Guide" in plugin.read(ctx, str(older_book.id))

    plugin.other_sessions = False
    with pytest.raises(ValueError, match="own session"):
        plugin.read(ctx, str(older_book.id))
    plugin.other_sessions = True

    receipt = PrivateExport.objects.create(
        source=epub_world["theirs"],
        destination=epub_world["older"],
        call=StructuredCall.objects.create(kind="fixture", user=epub_world["lee"]),
        authorization_id="a",
        actor_id="1",
        tool_use_id="t-epub",
        manifest_sha256="0" * 64,
    )
    snap = save_session_file(epub_world["older"], "snap.epub", raw)
    snap.private_export = receipt
    snap.save(update_fields=["private_export"])
    with pytest.raises(ValueError, match="No file"):
        plugin.read(ctx, str(snap.id))


@pytest.mark.django_db
def test_epub_rejects_malicious_upload_and_import_and_preserves_text_reads(
    epub_world, tmp_path, monkeypatch
):
    from django_ergo.plugins.attachments import _artifact_media_type

    plugin, ctx = epub_world["plugin"], epub_world["ctx"]
    bad = save_session_file(
        epub_world["mine"],
        "corrupt.epub",
        b"not-a-zip",
        media_type="application/epub+zip",
    )
    with pytest.raises(EpubError):
        plugin.read(ctx, str(bad.id))

    # Text files continue to work unchanged.
    txt = save_session_file(epub_world["mine"], "note.txt", b"hello\nworld\n")
    assert plugin.read(ctx, str(txt.id)).endswith("hello\nworld\n")

    # Non-text non-EPUB binary files preserve existing range rejection & look hint.
    blob = save_session_file(
        epub_world["mine"],
        "data.bin",
        b"\x00\x01\x02",
        media_type="application/octet-stream",
    )
    out = plugin.read(ctx, str(blob.id))
    assert "use ergo_attachments_look" in out
    with pytest.raises(ValueError, match="not a text file"):
        plugin.read(ctx, str(blob.id), start_line=1)

    # Host artifact import validates EPUBs before storing.
    root = tmp_path / "artifacts"
    root.mkdir()
    good_epub = root / "book.epub"
    good_epub.write_bytes(_build_zip(_sample_epub3_entries()))
    bad_epub = root / "evil.epub"
    bad_epub.write_bytes(b"broken")
    _, _, importer = files_bot(
        tmp_path / "imp",
        config=f"max_bytes: 500000, import_roots: {{local: '{root}'}}",
    )
    imp_ctx = ToolContext(
        bot=importer.bot, session=epub_world["mine"], user=epub_world["lee"]
    )
    with pytest.raises(EpubError):
        importer.import_file(imp_ctx, "local", str(bad_epub))

    # Render-stage limit violations are rejected on import via render_epub_bytes.
    def _fail_render(_data):
        msg = "Rendered EPUB output exceeds limit"
        raise EpubError(msg)

    monkeypatch.setattr(
        "django_ergo.plugins.attachments.render_epub_bytes", _fail_render
    )
    with pytest.raises(EpubError, match="Rendered EPUB"):
        _artifact_media_type("book.epub", good_epub.read_bytes())
    with pytest.raises(EpubError, match="Rendered EPUB"):
        importer.import_file(imp_ctx, "local", str(good_epub))
    monkeypatch.undo()

    imported = importer.import_file(imp_ctx, "local", str(good_epub))
    assert imported["media_type"] == "application/epub+zip"
    assert (
        ConversationAttachment.objects.get(id=imported["id"]).sha256
        == hashlib.sha256(good_epub.read_bytes()).hexdigest()
    )


@pytest.mark.django_db(transaction=True)
async def test_epub_message_attachment_saves_and_reads_in_conversation(
    epub_world, settings
):
    settings.MEDIA_ROOT = str(epub_world["tmp_path"] / "media")
    raw = _build_zip(_sample_epub3_entries())
    row = await sync_to_async(save_session_file)(epub_world["mine"], "story.epub", raw)
    assert row.media_type == "application/epub+zip"
    assert row.kind == "document"
    text = await sync_to_async(read_text)(row)
    assert "Safe Parsing Guide" in text
