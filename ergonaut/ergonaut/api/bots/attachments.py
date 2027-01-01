"""Attachment serialization, sharing, listing and upload."""

from __future__ import annotations

from ergonaut.api import bots as _facade


def has_preview(row: _facade.ConversationAttachment) -> bool:
    """Images, and videos (a frame, with ffmpeg)."""
    return bool(row.file) and (
        _facade.view_kind(row.filename, row.media_type) == "image" or row.media_type.startswith("video/")
    )


def thumbnail_url(row: _facade.ConversationAttachment) -> str:
    if not _facade.has_preview(row):
        return ""
    # The file's hash in the URL lets the browser keep the preview until the file changes.
    return f"/api/attachments/{row.id}/thumbnail?v={(row.sha256 or str(row.updated_at.timestamp()))[:12]}"


def attachment_out(row: _facade.ConversationAttachment, shared_from: dict | None = None) -> dict:
    return {
        "id": str(row.id),
        "filename": row.filename,
        "media_type": row.media_type,
        "kind": row.kind,
        "size": row.size,
        "source": row.source,
        "message_sequence": row.message_sequence,
        "pinned": bool((row.metadata or {}).get("pinned")),
        "view": "" if row.url and not row.file else _facade.view_kind(row.filename, row.media_type),
        "link": _facade.pull_request_out(row) if (row.metadata or {}).get("link") == _facade.GITHUB_PR else None,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "archived_at": row.archived_at,
        "thumbnail": _facade.thumbnail_url(row),
        "shared_from": shared_from,
    }


def shared_attachments(user, session: _facade.ConversationSession) -> list[dict]:
    """Files other chats shared with this one (ergo_thread_send attachments, forwards, events).

    They stay in the sender's chat, so ``session.attachments`` doesn't have them; the
    messages that brought them do. Newest share first, each file once.
    """
    shares: dict[str, dict] = {}
    messages = _facade.ThreadMessage.objects.filter(recipient_session=session, metadata__has_key="attachments")
    for message in messages.order_by("-created_at"):
        provenance = (message.metadata or {}).get("message_provenance") or {}
        label = (provenance.get("origin") or {}).get("label") or ""
        for ref in (message.metadata or {}).get("attachments") or []:
            if isinstance(ref, dict) and ref.get("id") and str(ref["id"]) not in shares:
                shares[str(ref["id"])] = {
                    "session_id": str(ref.get("session") or message.sender_session_id or ""),
                    "label": label,
                    "message_id": str(message.id),
                    "shared_at": message.created_at,
                }
    if not shares:
        return []
    ids = [_facade.uuid.UUID(i) for i in shares if _facade._is_uuid(i)]
    rows = _facade.ConversationAttachment.objects.filter(
        id__in=ids, session__in=_facade.visible_sessions(user)
    ).exclude(session=session)
    found = {str(row.id): row for row in rows}
    return [_facade.attachment_out(found[i], share) for i, share in shares.items() if i in found]


def _is_uuid(value: str) -> bool:
    try:
        _facade.uuid.UUID(value)
    except ValueError:
        return False
    return True


def visible_attachment(user, attachment_id: str) -> _facade.ConversationAttachment:
    row = (
        _facade.ConversationAttachment.objects.select_related("session")
        .filter(id=_facade.uuid_or_404(attachment_id, "file"), session__in=_facade.visible_sessions(user))
        .first()
    )
    if row is None:
        raise _facade.HttpError(404, "No such file")
    return row


def list_attachments(request, session_id: str, tag: list[str] = _facade.Query(default=[])):  # noqa: B008
    session = _facade.visible_sessions(request.auth).filter(id=_facade.uuid_or_404(session_id)).first()
    if session is None:
        raise _facade.HttpError(404, "No such session")
    own = [_facade.attachment_out(r) for r in session.attachments.order_by("-updated_at")]
    files = own + _facade.shared_attachments(request.auth, session)
    if isinstance(tag, _facade.Param) or not tag:
        return files
    wanted = set(_facade._normalize_message_tag_query(tag, _facade._session_message_catalog(session, request.auth)))
    if not wanted:
        return files
    if not files or not session.messages.filter(tags__overlap=list(wanted)).exists():
        return []

    attachments, _, user_text = _facade._message_visibility_predicates()
    conv_users = session.messages.filter(role="user").filter(_facade.Exists(attachments) | _facade.Exists(user_text))
    shared = [file for file in files if file.get("shared_from")]
    share_file_ids = {str(file["id"]) for file in shared}
    share_msg_ids = {str(file["shared_from"]["message_id"]) for file in shared}
    delivered_by_file: dict[str, list[dict]] = {}
    delivered_by_message: dict[str, list[dict]] = {}
    if shared:
        delivery_filter = _facade.Q(provenance__thread_message_id__in=share_msg_ids)
        if share_file_ids:
            delivery_filter |= _facade.Q(provenance__has_key="attachments")
        for row in session.messages.filter(delivery_filter).values("sequence", "tags", "provenance"):
            provenance = row["provenance"] or {}
            message_id = str(provenance.get("thread_message_id") or "")
            if message_id in share_msg_ids:
                delivered_by_message.setdefault(message_id, []).append(row)
            for ref in provenance.get("attachments") or ():
                if isinstance(ref, dict) and str(ref.get("id")) in share_file_ids:
                    delivered_by_file.setdefault(str(ref["id"]), []).append(row)

    own_seqs = {
        file["message_sequence"]
        for file in files
        if not file.get("shared_from") and file["message_sequence"] is not None
    }
    own_messages = {
        row["sequence"]: row for row in session.messages.filter(sequence__in=own_seqs).values("sequence", "tags")
    }
    candidates = []
    for file in files:
        share = file.get("shared_from")
        if share:
            matched = delivered_by_file.get(str(file["id"]), []) + delivered_by_message.get(
                str(share["message_id"]), []
            )
            if not matched:
                row = (
                    conv_users.filter(created_at__gte=share["shared_at"])
                    .order_by("created_at", "sequence")
                    .values("sequence", "tags")
                    .first()
                )
                matched = [row] if row else []
        elif file["message_sequence"] is not None:
            row = own_messages.get(file["message_sequence"])
            matched = [row] if row else []
        elif file["source"] == "upload":
            row = (
                conv_users.filter(created_at__gte=file["created_at"])
                .order_by("created_at", "sequence")
                .values("sequence", "tags")
                .first()
            )
            matched = [row] if row else []
        else:
            row = (
                session.messages.filter(created_at__lte=file["created_at"])
                .order_by("-created_at", "-sequence")
                .values("sequence", "tags")
                .first()
            )
            matched = [row] if row else []
        candidates.append(matched)

    unresolved = {
        row["sequence"] for matched in candidates for row in matched if not wanted.intersection(row["tags"] or [])
    }
    preceding = (
        conv_users.filter(sequence__lte=_facade.OuterRef("sequence")).order_by("-sequence").values("sequence")[:1]
    )
    turn_users = dict(
        session.messages.filter(sequence__in=unresolved)
        .annotate(turn_user_seq=_facade.Subquery(preceding))
        .values_list("sequence", "turn_user_seq")
    )
    tagged_users = set(
        session.messages.filter(sequence__in=set(turn_users.values()) - {None}, tags__overlap=list(wanted)).values_list(
            "sequence", flat=True
        )
    )
    return [
        file
        for file, matched in zip(files, candidates, strict=True)
        if any(
            wanted.intersection(row["tags"] or []) or turn_users.get(row["sequence"]) in tagged_users for row in matched
        )
    ]


def upload_attachment(request, session_id: str, file: _facade.UploadedFile = _facade.File(...)):  # noqa: B008
    session = _facade.visible_sessions(request.auth).filter(id=_facade.uuid_or_404(session_id)).first()
    if session is None:
        raise _facade.HttpError(404, "No such session")
    limit = _facade.settings.ATTACHMENT_UPLOAD_MAX_BYTES
    if file.size and file.size > limit:
        raise _facade.HttpError(413, f"Files are limited to {limit // (1024 * 1024)} MB")
    row = _facade.save_session_file(
        session,
        file.name or "upload",
        file,
        media_type=file.content_type if file.content_type not in ("", "application/octet-stream") else "",
        source="upload",
        metadata={"uploaded_by": request.auth.get_username()},
        uploaded_by_user=request.auth,
        authenticated_by=_facade.request_auth_method(request),
    )
    return _facade.attachment_out(row)


__all__ = [
    "has_preview",
    "thumbnail_url",
    "attachment_out",
    "shared_attachments",
    "_is_uuid",
    "visible_attachment",
    "list_attachments",
    "upload_attachment",
]
