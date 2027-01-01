"""Message dispatch, stopping, resuming and approvals."""

from __future__ import annotations

from ergonaut.api import bots as _facade


def latest_turn(session: _facade.ConversationSession, *, queued: bool) -> dict:
    """The session's newest chat reply as a TurnOut (empty while it's queued)."""
    call = None if queued else session.structured_calls.filter(kind="chat_reply").order_by("-created_at").first()
    response = (call.response if call else None) or {}
    return {
        "session_id": str(session.id),
        "call_id": str(call.id) if call else None,
        "context": _facade.context_out(call) if call else None,
        "type": response.get("type") if isinstance(response, dict) else None,
        "text": response.get("text", "") if isinstance(response, dict) else "",
        "suggestions": response.get("suggestions", []) if isinstance(response, dict) else [],
        "approvals": (call.metadata or {}).get("pending_approvals", []) if call else [],
        "error": call.error if call else "",
        "queued": queued,
    }


def queue_and_report(session: _facade.ConversationSession, **turn) -> dict:
    queued = _facade.queue_turn(session.id, **turn)
    return _facade.latest_turn(session, queued=queued)


def request_auth_method(request) -> str:
    """Return the server-verified auth channel ('ergonaut_api_key', 'ergonaut_session', or '')."""
    if getattr(request, "_ergonaut_auth_method", None) == "api_key":
        return "ergonaut_api_key"
    auth_user = getattr(request, "auth", None)
    user = getattr(request, "user", None)
    if (
        user is not None
        and getattr(user, "is_authenticated", False)
        and auth_user is not None
        and getattr(user, "pk", None) == getattr(auth_user, "pk", None)
    ):
        return "ergonaut_session"
    return ""


async def send_message(request, session_id: str, data: _facade.MessageIn):
    session = await _facade.get_session(request, session_id)
    if not data.text.strip() and not data.attachment_ids:
        raise _facade.HttpError(400, "Say something")
    found_bot = _facade.get_bot(session.bot_name, request.auth)
    active_tag_scope: list[str] = []
    if data.active_tag_scope:
        try:
            active_tag_scope = found_bot.definition.message_tags.normalize_many(data.active_tag_scope)
        except _facade.TagError as exc:
            raise _facade.HttpError(400, str(exc)) from None
    if data.attachment_ids:
        try:
            [_facade.uuid.UUID(str(a)) for a in data.attachment_ids]
        except ValueError:
            raise _facade.HttpError(400, "Attach files uploaded to this session") from None
        found = await session.attachments.filter(id__in=data.attachment_ids, message_sequence__isnull=True).acount()
        if found != len(set(data.attachment_ids)):
            raise _facade.HttpError(400, "Attach files uploaded to this session")
    if session.status == "completed":
        await _facade.sync_to_async(_facade.archival.reopen)(session)  # a message brings an archived thread back

    # API keys can be held by automation; only an interactive authenticated
    # Django session supplies an initiating human principal for host review,
    # while Bearer API-key requests record api_key_user_id (for policy_review
    # without elevating to owner_turn) and all authenticated requests record author_user_id.
    def auth_principals() -> tuple[str | None, str | None, str | None]:
        auth_user = getattr(request, "auth", None)
        author_id = (
            str(auth_user.pk) if auth_user is not None and getattr(auth_user, "is_authenticated", False) else None
        )
        auth_method = _facade.request_auth_method(request)
        if auth_method == "ergonaut_api_key":
            return None, author_id, author_id
        if auth_method == "ergonaut_session":
            return author_id, author_id, None
        return None, author_id, None

    principal, author_user_id, api_key_user_id = await _facade.sync_to_async(auth_principals, thread_sensitive=True)()
    queued = await _facade.sync_to_async(_facade.queue_message)(
        session.id,
        data.text or "(see the attached files)",
        data.attachment_ids,
        authenticated_user_id=principal,
        author_user_id=author_user_id,
        api_key_user_id=api_key_user_id,
        interrupt=data.mode == "interrupt",
        active_tag_scope=active_tag_scope or None,
    )
    return await _facade.sync_to_async(_facade.latest_turn)(session, queued=queued)


async def stop_turn(request, session_id: str):
    """Stop the running turn at its next step; a no-op when nothing runs.

    ``queued`` says a turn was running: follow it over /events until it stops.
    """
    session = await _facade.get_session(request, session_id)
    _facade.get_bot(session.bot_name, request.auth)
    running = await _facade.sync_to_async(_facade.request_stop)(session.id)
    if not running:
        # Nothing holds the lock: a call still in progress belongs to a turn that died.
        await _facade.sync_to_async(_facade.recover_stopped_session)(session.id)
    return await _facade.sync_to_async(_facade.latest_turn)(session, queued=running)


async def unsend_message(request, session_id: str, item_id: str):
    """Take back a message the running turn hasn't given the model yet."""
    session = await _facade.get_session(request, session_id)
    item = await _facade.sync_to_async(_facade.unsend)(session.id, item_id)
    if item is None:
        raise _facade.HttpError(409, "Too late: the model already has that message")
    return {"text": item.get("text", ""), "attachment_ids": item.get("attachment_ids") or []}


def retry_model_for(session: _facade.ConversationSession, user) -> str:
    """The model to offer a retry on when the chat's last turn was refused at a limit."""
    last = session.structured_calls.filter(kind="chat_reply").order_by("-created_at").first()
    if last is None or last.status != "failed" or (last.metadata or {}).get("dismissed"):
        return ""
    try:
        return _facade.get_bot(session.bot_name, user).retry_model(session, last.error)
    except _facade.HttpError:
        return ""


async def resume_session(request, session_id: str, model: str = ""):
    """Continue a chat whose last turn failed or hit its step limit, as a new turn.
    With ``model`` (an Auto chat's other tier candidate), the chat moves to it
    first: the user's choice after a provider refused the turn at its limit."""
    session = await _facade.get_session(request, session_id)

    def _verify_and_mark_resumed() -> tuple[str, str, str]:
        from django_ergo.bots import webhooks
        from django_ergo.bots.service_intake import verify_call_service_envelope

        with _facade.transaction.atomic():
            last = (
                _facade.StructuredCall.objects.select_for_update(of=("self",))
                .select_related("session")
                .filter(session_id=session.pk, kind="chat_reply")
                .order_by("-created_at")
                .first()
            )
            if last is None or last.status not in _facade.RESUMABLE:
                raise _facade.HttpError(409, "The last turn didn't fail; there's nothing to resume")
            bot = None
            if model:
                bot = _facade.get_bot(session.bot_name, request.auth)
            else:
                reg = webhooks.get_registry()
                if reg is not None and session.bot_name in reg:
                    bot = reg.get(session.bot_name)
            integrity_ok, _service_row = verify_call_service_envelope(bot, last, lock_row=True)
            if not integrity_ok:
                raise _facade.HttpError(409, "Call provenance failed integrity verification")
            why = _facade.error_out(last)["error_summary"].rstrip(".") or "it failed"
            if model:
                try:
                    bot.reroute(session, model, f"retried by hand after: {why}")
                except ValueError as e:
                    raise _facade.HttpError(400, str(e)) from e
            last.metadata = {**(last.metadata or {}), "dismissed": True, "resumed": True}
            last.save(update_fields=["metadata", "updated_at"])
            return last.status, last.error or "", why

    last_status, last_error, why = await _facade.sync_to_async(_verify_and_mark_resumed, thread_sensitive=True)()
    note = (
        _facade.MAX_TOKENS_RESUME_NOTE
        if last_status == "failed" and "max_tokens" in last_error
        else _facade.RESUME_NOTE
    )
    event = await _facade.sync_to_async(_facade.messaging.send_event)(
        session,
        note.format(why=why),
        source="ergo",
        source_label="Ergo",
    )
    await event.arefresh_from_db()
    return await _facade.sync_to_async(_facade.latest_turn)(
        session, queued=event.status in ("queued", "delivered", "waiting")
    )


async def dismiss_call(request, call_id: str):
    """Hide a failed call's error banner (and its yellow dot) without resuming."""
    target_id = _facade.uuid_or_404(call_id, "call")

    def _verify_and_dismiss():
        from django_ergo.bots import webhooks
        from django_ergo.bots.service_intake import verify_call_service_envelope

        session_ids = _facade.visible_sessions(request.auth).values("id")
        with _facade.transaction.atomic():
            call = (
                _facade.StructuredCall.objects.select_for_update(of=("self",))
                .select_related("session")
                .filter(id=target_id, session_id__in=session_ids)
                .first()
            )
            if call is None:
                raise _facade.HttpError(404, "No such call")
            bot = None
            reg = webhooks.get_registry()
            if reg is not None and call.session is not None and call.session.bot_name in reg:
                bot = reg.get(call.session.bot_name)
            integrity_ok, _service_row = verify_call_service_envelope(bot, call, lock_row=True)
            if not integrity_ok:
                raise _facade.HttpError(409, "Call provenance failed integrity verification")
            call.metadata = {**(call.metadata or {}), "dismissed": True}
            call.save(update_fields=["metadata", "updated_at"])
            return _facade.call_out(call)

    return await _facade.sync_to_async(_verify_and_dismiss, thread_sensitive=True)()


def record_authenticated_approval(call_id, user, approve, approval_ids, expected_pending, request_payload, *, bot=None):
    """Persist the authenticated answer before handing it to a worker."""
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.structured import _delegate_approval_expired
    from django_ergo.conversation.toolkit import approval_pending_digest

    with _facade.transaction.atomic():
        call = _facade.StructuredCall.objects.select_for_update(of=("self",)).select_related("session").get(pk=call_id)
        integrity_ok, _service_row = verify_call_service_envelope(bot, call, lock_row=True)
        if not integrity_ok:
            raise _facade.HttpError(409, "Call provenance failed integrity verification")
        delegated = call.engine_type == "antigravity"
        if delegated and (
            call.session is None
            or call.session.user_id is None
            or str(user.pk) != str(call.session.user_id)
            or not user.is_active
        ):
            raise _facade.HttpError(403, "Only the active session owner can answer a delegated approval")
        pending = (call.metadata or {}).get("pending_approvals", [])
        waiting = sorted(item["id"] for item in pending)
        latest = (
            _facade.StructuredCall.objects.filter(session_id=call.session_id)
            .filter(_facade.messaging.awaiting_approval())
            .order_by("-created_at")
            .values_list("pk", flat=True)
            .first()
        )
        if (
            latest != call.pk
            or approval_pending_digest(pending) != expected_pending
            or not waiting
            or (approval_ids is not None and sorted(approval_ids) != waiting)
        ):
            raise _facade.HttpError(409, "That approval was already answered")
        shown = request_payload.get("shown_approvals")
        shown_call_id = request_payload.get("shown_call_id")
        if delegated and (shown is None or shown_call_id is None):
            raise _facade.HttpError(
                400,
                "Delegated approval requires shown_call_id and shown_approvals for the current pending call",
            )
        if shown is not None and approval_pending_digest(shown) != approval_pending_digest(pending):
            raise _facade.HttpError(409, "The displayed approval no longer matches the pending call")
        if shown_call_id is not None and shown_call_id != str(call.pk):
            raise _facade.HttpError(409, "The displayed call is no longer current")
        decisions = approve if isinstance(approve, dict) else dict.fromkeys(waiting, approve)
        if sorted(decisions) != waiting:
            raise _facade.HttpError(409, "That approval was already answered")
        if delegated and any(decisions.values()) and _delegate_approval_expired(call.metadata):
            raise _facade.HttpError(409, "That delegated approval has expired; deny it or send a new message to retry")
        entry = {
            "id": str(_facade.uuid.uuid4()),
            "actor_id": str(user.pk),
            "call_id": str(call.pk),
            "decisions": decisions,
            "request": request_payload,
            "pending_sha256": approval_pending_digest(pending),
            "shown_verified": shown is not None and shown_call_id == str(call.pk),
            "decided_at": _facade.timezone.now().isoformat(),
        }
        metadata = dict(call.metadata or {})
        metadata["authenticated_approval_decisions"] = [
            *metadata.get("authenticated_approval_decisions", []),
            entry,
        ]
        call.metadata = metadata
        call.save(update_fields=["metadata"])
    return entry, waiting


async def answer_approval(request, session_id: str, data: _facade.ApprovalIn):
    from django_ergo.bots.service_intake import verify_call_service_envelope

    session = await _facade.get_session(request, session_id)
    bot = _facade.get_bot(session.bot_name, request.auth)
    pending = await bot.pending_call(session)
    if pending is None:
        raise _facade.HttpError(409, "Nothing is waiting for approval")
    integrity_ok, _service_row = await _facade.sync_to_async(verify_call_service_envelope, thread_sensitive=True)(
        bot, pending
    )
    if not integrity_ok:
        raise _facade.HttpError(409, "Call provenance failed integrity verification")
    approve, approval_ids = data.approve, data.approval_ids
    if data.decisions is not None:
        approve, approval_ids = data.decisions, list(data.decisions)
    if any(approve.values()) if isinstance(approve, dict) else approve:
        _facade.require_admin_for_risky_tools(bot, request.auth)
    waiting = sorted(a["id"] for a in (pending.metadata or {}).get("pending_approvals", []))
    if approval_ids is not None and sorted(approval_ids) != waiting:
        raise _facade.HttpError(409, "That approval was already answered")
    from django_ergo.conversation.toolkit import approval_pending_digest

    entry, waiting = await _facade.sync_to_async(_facade.record_authenticated_approval, thread_sensitive=True)(
        pending.pk,
        request.auth,
        approve,
        approval_ids,
        approval_pending_digest((pending.metadata or {}).get("pending_approvals", [])),
        data.model_dump(exclude_unset=True),
        bot=bot,
    )
    return await _facade.sync_to_async(_facade.queue_and_report)(
        session, approve=approve, approval_ids=waiting, authenticated_approval_id=entry["id"]
    )


async def revalidate_approval(request, session_id: str, data: _facade.RevalidatePendingIn):
    """Ask the current automatic policy to revalidate this exact pending batch."""
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.toolkit import approval_pending_digest

    session = await _facade.get_session(request, session_id)
    if str(session.user_id) != str(request.auth.pk) or not request.auth.is_active:
        raise _facade.HttpError(403, "Only the active session owner can revalidate a pending call")
    bot = _facade.get_bot(session.bot_name, request.auth)
    _facade.require_admin_for_risky_tools(bot, request.auth)
    pending = await bot.pending_call(session)
    if (
        pending is None
        or str(pending.pk) != data.call_id
        or approval_pending_digest((pending.metadata or {}).get("pending_approvals", []))
        != approval_pending_digest(data.shown_approvals)
    ):
        raise _facade.HttpError(409, "The displayed pending call is no longer current")
    integrity_ok, _service_row = await _facade.sync_to_async(verify_call_service_envelope, thread_sensitive=True)(
        bot, pending
    )
    if not integrity_ok:
        raise _facade.HttpError(409, "Call provenance failed integrity verification")
    digest = approval_pending_digest(data.shown_approvals)
    await _facade.sync_to_async(_facade.revalidate_pending.delay)(str(session.pk), data.call_id, digest)
    return await _facade.sync_to_async(_facade.latest_turn)(session, queued=True)


__all__ = [
    "latest_turn",
    "queue_and_report",
    "request_auth_method",
    "send_message",
    "stop_turn",
    "unsend_message",
    "retry_model_for",
    "resume_session",
    "dismiss_call",
    "record_authenticated_approval",
    "answer_approval",
    "revalidate_approval",
]
