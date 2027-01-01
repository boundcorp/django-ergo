"""Attachment downloads, previews, pins and bot file serving."""

from __future__ import annotations

from ergonaut.api import bots as _facade


def ranged_response(request, row) -> _facade.HttpResponse | None:
    """A 206 for a media file's Range request, so players can seek (Safari won't play without it).

    None when the request has no single byte range we understand: the whole file is sent."""
    match = _facade.re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("Range", "").strip())
    if not match or not (match[1] or match[2]):
        return None
    size = row.file.size
    if match[1]:
        start = int(match[1])
        end = min(int(match[2]) if match[2] else start + _facade.RANGE_CHUNK - 1, size - 1)
    else:  # the last N bytes
        start, end = max(size - int(match[2]), 0), size - 1
    if start > end:
        response = _facade.HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{size}"
        return response
    with row.file.open("rb") as handle:
        handle.seek(start)
        data = handle.read(end - start + 1)
    response = _facade.HttpResponse(data, status=206, content_type=row.media_type)
    response["Content-Range"] = f"bytes {start}-{end}/{size}"
    response["Accept-Ranges"] = "bytes"
    response["X-Frame-Options"] = "SAMEORIGIN"
    return response


def download_attachment(request, attachment_id: str, inline: bool = False):
    row = _facade.visible_attachment(request.auth, attachment_id)
    if not row.file:
        raise _facade.HttpError(404, "This file has no stored copy")
    if not row.file.storage.exists(row.file.name):
        # The row outlived its file: MEDIA_ROOT isn't on persistent storage, say.
        _facade.logger.warning("Attachment %s: stored file %s is missing", row.id, row.file.name)
        raise _facade.HttpError(404, "This file's stored copy is missing")
    if inline and row.filename.endswith(".jhtml"):
        # A live page: rendered now, over the bot's tables.
        from django_ergo.conversation.attachments import read_text

        bot = _facade.get_bot(row.session.bot_name, request.auth)
        title = (row.metadata or {}).get("title") or row.filename
        return _facade.page_response(_facade.render_or_error(bot, read_text(row), request.auth, title), sandboxed=True)
    kind = _facade.view_kind(row.filename, row.media_type) if inline else ""
    if kind == "html":
        with row.file.open("rb") as handle:
            return _facade.page_response(handle.read().decode("utf-8", "replace"), sandboxed=True)
    if kind in ("markdown", "csv", "json", "text"):
        from django_ergo.conversation.attachments import read_text

        return _facade.page_response(
            _facade.text_page(row.filename, read_text(row, limit=500_000), kind), sandboxed=True
        )
    if kind == "media" and (ranged := _facade.ranged_response(request, row)):
        return ranged
    if kind in ("image", "pdf", "media"):
        # Shown in the chat's viewer. SVG can carry scripts, so it gets the sandbox too.
        response = _facade.FileResponse(row.file.open("rb"), filename=row.filename, content_type=row.media_type)
        if kind == "media":
            response["Accept-Ranges"] = "bytes"
        response["X-Frame-Options"] = "SAMEORIGIN"
        if row.media_type == "image/svg+xml":
            response["Content-Security-Policy"] = _facade.SANDBOXED
        return response
    return _facade.FileResponse(
        row.file.open("rb"), as_attachment=True, filename=row.filename, content_type=row.media_type
    )


def attachment_thumbnail(request, attachment_id: str):
    """A small preview of an image (downscaled with Pillow) or a video (a frame, with ffmpeg)."""
    from django_ergo.conversation.images import prepare_image

    row = _facade.visible_attachment(request.auth, attachment_id)
    if not _facade.has_preview(row):
        raise _facade.HttpError(404, "No preview for this file")
    if not row.file.storage.exists(row.file.name):
        raise _facade.HttpError(404, "This file's stored copy is missing")
    if row.media_type.startswith("video/"):
        prepared = _facade.video_frame(row)
    else:
        with row.file.open("rb") as handle:
            data = handle.read()
        if row.media_type == "image/svg+xml":
            # Pillow can't read SVG; an <img> never runs its scripts, and the sandbox covers a direct open.
            prepared = (data, row.media_type)
        else:
            prepared = prepare_image(data, row.media_type, _facade.THUMBNAIL_SIDE)
    if prepared is None:
        raise _facade.HttpError(404, "No preview for this file")
    response = _facade.HttpResponse(prepared[0], content_type=prepared[1])
    response["Cache-Control"] = "private, max-age=604800"
    response["Content-Security-Policy"] = _facade.SANDBOXED
    return response


def video_frame(row: _facade.ConversationAttachment) -> tuple[bytes, str] | None:
    """A JPEG of a video's frame about a second in (its first frame for a shorter one), or None
    without ffmpeg or for a file it can't read. Local files are read in place, others by URL."""
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        return None
    try:
        source, protocols = row.file.path, "file"
    except NotImplementedError:  # remote storage (S3): ffmpeg reads the signed URL
        source, protocols = row.file.url, "https,tls,tcp"
    # Only plain video containers over those protocols: a playlist (HLS, concat) in disguise
    # could otherwise make ffmpeg read other files on the server into the frame.
    guard = ["-format_whitelist", _facade.VIDEO_DEMUXERS, "-protocol_whitelist", protocols]
    scale = f"scale='min({_facade.THUMBNAIL_SIDE},iw)':-2"
    for seek in ("1", "0"):
        try:
            result = subprocess.run(
                ["ffmpeg", "-v", "error", *guard, "-ss", seek, "-i", source, "-frames:v", "1", "-vf", scale]
                + ["-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                capture_output=True,
                timeout=20,
                check=False,
                env=_facade.scrubbed_env(),
            )
        except (OSError, subprocess.TimeoutExpired):
            _facade.logger.warning("Attachment %s: no video frame", row.id, exc_info=True)
            return None
        if result.returncode == 0 and result.stdout:
            return result.stdout, "image/jpeg"
    return None


def pin_attachment(request, attachment_id: str, payload: _facade.PinIn):
    row = _facade.visible_attachment(request.auth, attachment_id)
    labels = {k: v.strip() for k, v in (("title", payload.title), ("icon", payload.icon)) if v is not None}
    row.metadata = {**(row.metadata or {}), **labels, "pinned": payload.pinned}
    row.save(update_fields=["metadata", "updated_at"])
    return _facade.attachment_out(row)


def delete_attachment(request, attachment_id: str):
    row = _facade.visible_attachment(request.auth, attachment_id)
    if row.message_sequence is not None:
        raise _facade.HttpError(409, "Files sent with a message stay with the message")
    if row.file:
        row.file.delete(save=False)
    row.delete()
    return {"ok": True}


def session_pins(request, session_id: str):
    from django_ergo.bots.pages import session_pins as pins_of

    session = _facade.visible_sessions(request.auth).filter(id=_facade.uuid_or_404(session_id)).first()
    if session is None:
        raise _facade.HttpError(404, "No such session")
    bot = _facade.get_bot(session.bot_name, request.auth)
    pins = pins_of(bot, session)
    for pin in pins:
        if pin["kind"] == "bot_file":
            pin["url"] = f"/api/bots/{bot.name}/files/{pin['path']}"
        else:
            pin["url"] = f"/api/attachments/{pin['id']}/download?inline=true"
    return pins


def bot_errors(request):
    """Bot folders that didn't load, for admins (the others keep running)."""
    if not request.auth.is_superuser:
        return []
    from pathlib import Path

    return [
        {"folder": folder, "name": Path(folder).name, "error": error}
        for folder, error in sorted(getattr(_facade.registry(), "failed", {}).items())
    ]


def all_pins(request):
    """What's pinned in each of your chats, by session id (for the sidebar)."""
    from django_ergo.bots.pages import pin_label
    from django_ergo.bots.runtime import Bot as BotClass

    bots = _facade.registry()
    out: dict[str, list] = {}
    visible = _facade.navigation_sessions(request.auth).filter(user=request.auth)
    sessions = visible.order_by("-updated_at")[:200]
    for session in sessions:
        bot = bots.get(session.bot_name) if session.bot_name in bots else None
        chat = BotClass.chat_name(session)
        if bot is None or chat is None:
            continue
        definition = bot.definition.chat(chat)
        for relative in definition.pins:
            out.setdefault(str(session.id), []).append(
                {
                    **pin_label(definition, relative),
                    "filename": relative.rsplit("/", 1)[-1],
                    "url": f"/api/bots/{bot.name}/files/{relative}",
                }
            )
    pinned = _facade.ConversationAttachment.objects.filter(metadata__pinned=True, session__in=visible).order_by(
        "created_at"
    )
    for row in pinned:
        out.setdefault(str(row.session_id), []).append(
            {
                "name": (row.metadata or {}).get("title") or row.filename,
                "icon": (row.metadata or {}).get("icon") or "",
                "filename": row.filename,
                "url": f"/api/attachments/{row.id}/download?inline=true",
            }
        )
    return out


def bot_file(request, bot_name: str, path: str):
    """A page or asset from the bot folder. A page runs sandboxed, like a chat's pages (reviewed in
    the bot repo, but still no cookies and no app API); its relative asset references are
    rewritten to ``bot_asset`` URLs, since a sandboxed page can't send its login."""
    import posixpath

    from django_ergo.bots.pages import bot_file as find

    bot = _facade.get_bot(bot_name, request.auth)
    found = find(bot, path)
    if found is None:
        raise _facade.HttpError(404, "No such file")
    if found.suffix == ".jhtml":
        html = _facade.render_or_error(
            bot,
            found.read_text(),
            request.auth,
            found.stem,
            page_path=posixpath.normpath(path),
            asset_url=_facade.asset_urls(request.auth, bot_name),
        )
        return _facade.page_response(html, sandboxed=True)
    return _facade.folder_file_response(found)


def bot_asset(request, bot_name: str, token: str, path: str):
    """An asset of a sandboxed bot-folder page (see ``page_assets``): the token in the URL stands
    in for the login the sandboxed page can't send. Never a page, which renders with data."""
    from django_ergo.bots.pages import bot_file as find

    user = _facade.user_for_token(token, bot_name)
    if user is None:
        raise _facade.HttpError(401, "This link has expired; reload the page")
    bot = _facade.get_bot(bot_name, user)
    found = find(bot, path)
    if found is None or found.suffix == ".jhtml":
        raise _facade.HttpError(404, "No such file")
    response = _facade.folder_file_response(found)
    # The page's origin is opaque, so its module scripts and fonts are cross-origin requests.
    response["Access-Control-Allow-Origin"] = "*"
    return response


def folder_file_response(found) -> _facade.FileResponse:
    """A bot-folder file. A document type (HTML, SVG) is sandboxed wherever it's served, so it
    never runs with the viewer's login."""
    from django_ergo.bots.pages import SERVED_SUFFIXES

    suffix = found.suffix.lower()
    response = _facade.FileResponse(found.open("rb"), content_type=SERVED_SUFFIXES[suffix])
    response["Cache-Control"] = "no-cache"
    response["X-Frame-Options"] = "SAMEORIGIN"
    if suffix in (".html", ".htm", ".svg"):
        response["Content-Security-Policy"] = _facade.SANDBOXED
    return response


__all__ = [
    "ranged_response",
    "download_attachment",
    "attachment_thumbnail",
    "video_frame",
    "pin_attachment",
    "delete_attachment",
    "session_pins",
    "bot_errors",
    "all_pins",
    "bot_file",
    "bot_asset",
    "folder_file_response",
]
