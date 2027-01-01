"""Session metadata, thread tags and message tags."""

from __future__ import annotations

from ergonaut.api import bots as _facade


async def close_session(request, session_id: str):
    """Resolve a non-permanent chat after pending work has finished."""
    session = await _facade.get_session(request, session_id)
    try:
        await _facade.sync_to_async(_facade.archival.archive)(
            session, "archived by the user", resolved_by="user", check_pending=True
        )
    except ValueError as exc:
        raise _facade.HttpError(409, str(exc)) from exc
    return await _facade.sync_to_async(_facade.session_out)(session)


async def rename_session(request, session_id: str, data: _facade.RenameSessionIn):
    """Set the shared user title without overwriting concurrent metadata changes."""
    session = await _facade.get_session(request, session_id)
    await _facade.ConversationSession.objects.filter(pk=session.pk).aupdate(user_title=data.title)
    await _facade.sync_to_async(_facade.notify)(str(session.pk))
    return {"title": data.title}


async def set_session_permanent(request, session_id: str, data: _facade.PermanentSessionIn):
    # API keys are also used by bot tools and carry only a user's identity.
    # Require an interactive session to remove a protection.
    if not data.is_permanent and request.headers.get("Authorization", "").lower().startswith("bearer "):
        raise _facade.HttpError(403, "Remove permanence in the chat UI")
    session = await _facade.aget_object_or_404(
        _facade.ConversationSession.objects.select_related("user"), id=_facade.uuid_or_404(session_id)
    )
    if not request.auth.is_active or (session.user_id != request.auth.pk and not request.auth.is_superuser):
        raise _facade.HttpError(403, "You cannot manage this chat")
    _facade.get_bot(session.bot_name, request.auth)
    await _facade.ConversationSession.objects.filter(pk=session.pk).aupdate(
        is_permanent=data.is_permanent, permanence_initialized=True
    )
    session = (
        await _facade.with_open_counts(_facade.ConversationSession.objects.filter(pk=session.pk))
        .select_related("user")
        .aget()
    )
    return await _facade.sync_to_async(_facade.session_out)(session)


async def set_reply_updates(request, session_id: str, data: _facade.ReplyUpdatesIn):
    """Let the bot revise its replies in place in this chat, or turn it off.

    Its own column, so stale metadata writers cannot undo the choice. Only the
    chat's owner (or a superuser) changes it, as for permanence."""
    session = await _facade.get_session(request, session_id)
    if not request.auth.is_active or (session.user_id != request.auth.pk and not request.auth.is_superuser):
        raise _facade.HttpError(403, "You cannot manage this chat")
    await _facade.ConversationSession.objects.filter(pk=session.pk).aupdate(reply_updates=data.enabled)
    await _facade.sync_to_async(_facade.notify)(str(session.pk))
    session = (
        await _facade.with_open_counts(_facade.ConversationSession.objects.filter(pk=session.pk))
        .select_related("user")
        .aget()
    )
    return await _facade.sync_to_async(_facade.session_out)(session)


async def pin_session(request, session_id: str, data: _facade.PinSessionIn):
    """Pin a chat to the top of the threads lists, or unpin it. Not activity, so
    ``updated_at`` is left alone."""
    session = await _facade.get_session(request, session_id)
    metadata = dict(session.metadata or {})
    if data.pinned:
        metadata["pinned"] = True
    else:
        metadata.pop("pinned", None)
    await _facade.ConversationSession.objects.filter(pk=session.pk).aupdate(metadata=metadata)
    session = (
        await _facade.with_open_counts(_facade.ConversationSession.objects.filter(pk=session.pk))
        .select_related("user")
        .aget()
    )
    return await _facade.sync_to_async(_facade.session_out)(session)


def _session_tag_hints(session: _facade.ConversationSession, user) -> _facade.TagHints:
    bots = _facade.registry()
    if session.bot_name not in bots:
        return _facade.TagHints()
    found = bots.get(session.bot_name)
    if not _facade.may_use(found, user):
        raise _facade.HttpError(404, f"No bot {session.bot_name!r}")
    return _facade.tag_hints_for(found)


async def set_session_tags(request, session_id: str, data: _facade.SetTagsIn):
    """Replace this session's active tags as the user (``source='user'``)."""
    session = await _facade.get_session(request, session_id)
    hints = _facade._session_tag_hints(session, request.auth)
    try:
        tags = await _facade.sync_to_async(_facade.set_tags)(
            session,
            add=data.tags,
            replace=True,
            source="user",
            actor=request.auth.get_username(),
            hints=hints,
        )
    except _facade.TagError as exc:
        raise _facade.HttpError(400, str(exc)) from None
    entries = await _facade.sync_to_async(_facade.active_tag_entries)(session)
    return {"id": str(session.id), "tags": tags, "entries": entries}


async def patch_session_tags(request, session_id: str, data: _facade.PatchTagsIn):
    """Add and/or remove tags on this session as the user (``source='user'``)."""
    session = await _facade.get_session(request, session_id)
    hints = _facade._session_tag_hints(session, request.auth)
    try:
        tags = await _facade.sync_to_async(_facade.set_tags)(
            session,
            add=data.add,
            remove=data.remove,
            source="user",
            actor=request.auth.get_username(),
            reason=data.reason,
            hints=hints,
        )
    except _facade.TagError as exc:
        raise _facade.HttpError(400, str(exc)) from None
    entries = await _facade.sync_to_async(_facade.active_tag_entries)(session)
    return {"id": str(session.id), "tags": tags, "entries": entries}


async def set_message_tagging(request, session_id: str, data: _facade.MessageTaggingIn):
    """Toggle Tier-1 message auto-tagging on this chat (works for every thread including main)."""
    session = await _facade.get_session(request, session_id)
    if not request.auth.is_active or (session.user_id != request.auth.pk and not request.auth.is_superuser):
        raise _facade.HttpError(403, "You cannot manage this chat")
    await _facade.ConversationSession.objects.filter(pk=session.pk).aupdate(message_tagging_enabled=data.enabled)
    await _facade.sync_to_async(_facade.notify)(str(session.pk))
    session = (
        await _facade.with_open_counts(_facade.ConversationSession.objects.filter(pk=session.pk))
        .select_related("user")
        .aget()
    )
    return await _facade.sync_to_async(_facade.session_out)(session)


async def set_one_message_tags(request, session_id: str, line: int, data: _facade.SetMessageTagsIn):
    """Replace active tags on message ``line`` as the user (``source='user'``)."""
    session = await _facade.get_session(request, session_id)
    message = await _facade.aget_object_or_404(_facade.SessionMessage, session=session, sequence=line)
    catalog = _facade._session_message_catalog(session, request.auth)
    try:
        tags = await _facade.sync_to_async(_facade.set_message_tags)(
            message,
            add=data.tags,
            replace=True,
            source="user",
            actor=request.auth.get_username(),
            catalog=catalog,
        )
    except _facade.TagError as exc:
        raise _facade.HttpError(400, str(exc)) from None
    entries = await _facade.sync_to_async(_facade.active_message_tag_entries)(message)
    return {"session_id": str(session.id), "line": message.sequence, "tags": tags, "entries": entries}


async def patch_one_message_tags(request, session_id: str, line: int, data: _facade.PatchMessageTagsIn):
    """Add and/or remove catalog tags on message ``line`` as the user (``source='user'``)."""
    session = await _facade.get_session(request, session_id)
    message = await _facade.aget_object_or_404(_facade.SessionMessage, session=session, sequence=line)
    catalog = _facade._session_message_catalog(session, request.auth)
    try:
        tags = await _facade.sync_to_async(_facade.set_message_tags)(
            message,
            add=data.add,
            remove=data.remove,
            source="user",
            actor=request.auth.get_username(),
            reason=data.reason,
            catalog=catalog,
        )
    except _facade.TagError as exc:
        raise _facade.HttpError(400, str(exc)) from None
    entries = await _facade.sync_to_async(_facade.active_message_tag_entries)(message)
    return {"session_id": str(session.id), "line": message.sequence, "tags": tags, "entries": entries}


async def remove_one_message_tag(request, session_id: str, line: int, tag: str):
    """Remove one tag from message ``line`` as the user (``source='user'``)."""
    session = await _facade.get_session(request, session_id)
    message = await _facade.aget_object_or_404(_facade.SessionMessage, session=session, sequence=line)
    catalog = _facade._session_message_catalog(session, request.auth)
    try:
        tags = await _facade.sync_to_async(_facade.set_message_tags)(
            message,
            remove=[tag],
            source="user",
            actor=request.auth.get_username(),
            catalog=catalog,
        )
    except _facade.TagError as exc:
        raise _facade.HttpError(400, str(exc)) from None
    entries = await _facade.sync_to_async(_facade.active_message_tag_entries)(message)
    return {"session_id": str(session.id), "line": message.sequence, "tags": tags, "entries": entries}


__all__ = [
    "close_session",
    "rename_session",
    "set_session_permanent",
    "set_reply_updates",
    "pin_session",
    "_session_tag_hints",
    "set_session_tags",
    "patch_session_tags",
    "set_message_tagging",
    "set_one_message_tags",
    "patch_one_message_tags",
    "remove_one_message_tag",
]
