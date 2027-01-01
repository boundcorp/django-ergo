"""Transcript, message tag inventory, wakes and call endpoints."""

from __future__ import annotations

from ergonaut.api import bots as _facade


def _session_message_catalog(session: _facade.ConversationSession, user) -> _facade.MessageTagCatalog:
    bots = _facade.registry()
    if session.bot_name not in bots:
        return _facade.MessageTagCatalog()
    found = bots.get(session.bot_name)
    if not _facade.may_use(found, user):
        raise _facade.HttpError(404, f"No bot {session.bot_name!r}")
    return found.definition.message_tags


def _normalize_message_tag_query(raw_tags: list[str], catalog: _facade.MessageTagCatalog) -> list[str]:
    terms: list[str] = []
    for raw in raw_tags:
        for part in str(raw).split(","):
            cleaned = part.strip()
            if cleaned:
                terms.append(cleaned)
    if not terms:
        return []
    try:
        if catalog:
            return catalog.normalize_many(terms)
        seen: set[str] = set()
        out: list[str] = []
        for term in terms:
            slug = _facade.validate_key(term)
            if slug not in seen:
                seen.add(slug)
                out.append(slug)
        return out
    except _facade.TagError as exc:
        raise _facade.HttpError(400, str(exc)) from None


def _serialize_history_message(m) -> dict:
    return {
        "line": m.line,
        "role": m.role,
        "blocks": m.blocks,
        "timestamp": m.timestamp,
        "author": m.author,
        "provenance": m.provenance,
        "tags": list(getattr(m, "tags", None) or []),
    }


def session_detail(
    request,
    session_id: str,
    before: int | None = None,
    limit: int = _facade.PAGE_MESSAGES,
    around: int | None = None,
    tag: list[str] = _facade.Query(default=[]),  # noqa: B008
):
    """The session with its newest ``limit`` messages, or the ``limit`` before line ``before``,
    or the ``limit`` around line ``around`` (a message link, /s/<id>#m-<line>)."""
    if isinstance(tag, _facade.Param):
        tag = []
    with _facade.request_phase("session_lookup"):
        session = _facade.visible_sessions(request.auth).filter(id=_facade.uuid_or_404(session_id)).first()
        if session is None:
            raise _facade.HttpError(404, "No such session")
    catalog = _facade._session_message_catalog(session, request.auth)
    wanted_tags = _facade._normalize_message_tag_query(tag, catalog) if tag else []
    with _facade.request_phase("history"):
        limit = max(1, min(limit, 500))
        if wanted_tags:
            rows = session.messages.filter(tags__overlap=wanted_tags)
            if before is not None:
                rows = rows.filter(sequence__lt=before)
            seqs = list(rows.order_by("-sequence").values_list("sequence", flat=True)[: limit + 1])
            has_more_filtered = len(seqs) > limit
            selected_seqs = set(seqs[:limit])
            first_line = min(selected_seqs) if selected_seqs else None
            messages = (
                [
                    _facade._serialize_history_message(m)
                    for m in _facade.SessionSource(
                        session, sequences=selected_seqs, include_attribution=False
                    ).messages()
                ]
                if selected_seqs
                else []
            )
        else:
            if around is not None and before is None:
                before = _facade.page_end_around(session, around, limit)
            first_line = _facade.page_start(session, before, limit)
            has_more_filtered = first_line is not None
            messages = [
                _facade._serialize_history_message(m)
                for m in _facade.SessionSource(
                    session, first_line=first_line, before_line=before, include_attribution=False
                ).messages()
            ]
    with _facade.request_phase("serialization"):
        if wanted_tags:
            calls = (
                [_facade.call_out(c) for c in _facade.calls_at_sequences(session, selected_seqs)]
                if selected_seqs
                else []
            )
        else:
            calls = [_facade.call_out(c) for c in _facade.calls_in(session, first_line, before)]
    with _facade.request_phase("session_lookup"):
        if session.user_id == request.auth.pk:
            _facade.ConversationSession.objects.filter(id=session.id).update(read_at=_facade.timezone.now())
        session = _facade.with_open_counts(_facade.visible_sessions(request.auth).filter(id=session.id)).first()
        if session is not None:
            _facade.attach_attention([session])
    with _facade.request_phase("sidebar"):
        return {
            "session": _facade.session_out(session),
            "debug_shortcut": _facade.debug_shortcut_available(request.auth, session),
            "messages": messages,
            "calls": calls,
            "compactions": [
                {
                    "id": str(c.pk),
                    "upto_sequence": c.upto_sequence,
                    "from_sequence": c.from_sequence,
                    "message_count": c.message_count,
                    "reason": c.reason,
                    "created_at": c.created_at,
                }
                for c in session.compactions.all()
            ],
            "requests": _facade.requests_out(session),
            "workers": _facade.workers_out(session),
            "todos": _facade.get_todos(session),
            "wakes": _facade.pending_wakes(session),
            "recurring_wakes": _facade.recurring_wakes.list_schedules(session, active_only=True),
            "inbox": [
                {"id": item.get("id", ""), "text": item.get("text", ""), "files": len(item.get("attachment_ids") or [])}
                for item in _facade.peek_inbox(session.id)
            ],
            "first_line": messages[0]["line"] if messages else first_line,
            "has_more": has_more_filtered,
            "message_count": session.messages.count(),
            "sent": _facade.sent_out(session),
            "retry_model": _facade.retry_model_for(session, request.auth),
            "prs": _facade.session_prs(session),
        }


def list_session_messages(
    request,
    session_id: str,
    before: int | None = None,
    limit: int = _facade.PAGE_MESSAGES,
    tag: list[str] = _facade.Query(default=[]),  # noqa: B008
):
    """List messages of ``session_id``, optionally filtered by ``?tag=<slug>``."""
    if isinstance(tag, _facade.Param):
        tag = []
    session = _facade.visible_sessions(request.auth).filter(id=_facade.uuid_or_404(session_id)).first()
    if session is None:
        raise _facade.HttpError(404, "No such session")
    catalog = _facade._session_message_catalog(session, request.auth)
    wanted_tags = _facade._normalize_message_tag_query(tag, catalog) if tag else []
    limit = max(1, min(limit, 500))
    if wanted_tags:
        rows = session.messages.filter(tags__overlap=wanted_tags)
        if before is not None:
            rows = rows.filter(sequence__lt=before)
        selected_seqs = set(rows.order_by("-sequence").values_list("sequence", flat=True)[:limit])
        if not selected_seqs:
            return []
        return [
            _facade._serialize_history_message(m)
            for m in _facade.SessionSource(session, sequences=selected_seqs, include_attribution=False).messages()
        ]
    first_line = _facade.page_start(session, before, limit)
    return [
        _facade._serialize_history_message(m)
        for m in _facade.SessionSource(
            session, first_line=first_line, before_line=before, include_attribution=False
        ).messages()
    ]


def _message_visibility_predicates():
    """SQL predicates for conversational text and attachments on a message."""
    whitespace = _facade._PYTHON_WHITESPACE
    ws = "[" + _facade.re.escape(whitespace) + "]"
    visible_text = _facade.MessageBlock.objects.filter(message_id=_facade.OuterRef("pk"), block_type="text").filter(
        text__regex=rf"[^{_facade.re.escape(whitespace)}]"
    )
    context = "|".join(_facade.re.escape(prefix) for prefix in _facade._CONTEXT_PREFIXES)
    user_text = visible_text.exclude(text__regex=rf"^{ws}*({context})")
    attachments = _facade.ConversationAttachment.objects.filter(
        session_id=_facade.OuterRef("session_id"), message_sequence=_facade.OuterRef("sequence")
    )
    return attachments, visible_text, user_text


def session_message_tag_inventory(request, session_id: str):
    """Catalog tags + active conversational message counts and last-used timestamps for ``session_id``."""
    session = _facade.visible_sessions(request.auth).filter(id=_facade.uuid_or_404(session_id)).first()
    if session is None:
        raise _facade.HttpError(404, "No such session")
    catalog = _facade._session_message_catalog(session, request.auth)
    counts: dict[str, int] = {}
    last_used: dict[str, _facade.datetime | None] = {}
    whitespace = _facade._PYTHON_WHITESPACE
    attachments, visible_text, user_text = _facade._message_visibility_predicates()
    tagged_condition = (
        "cardinality(tags) > 0" if _facade.connection.vendor == "postgresql" else "json_array_length(tags) > 0"
    )
    rows = (
        session.messages.extra(where=[tagged_condition])
        .annotate(
            has_attachment=_facade.Exists(attachments),
            has_text=_facade.Exists(visible_text),
            has_user_text=_facade.Exists(user_text),
        )
        .filter(
            _facade.Q(has_attachment=True)
            | _facade.Q(role="user", has_user_text=True)
            | (~_facade.Q(role="user") & _facade.Q(has_text=True))
        )
    )
    tagged_sql, params = rows.order_by().values("tags", "created_at").query.sql_with_params()
    if _facade.connection.vendor == "postgresql":
        expand = "CROSS JOIN LATERAL unnest(tagged.tags) AS tag(value)"
        trim = "btrim(tag.value, %s)"
    else:
        expand = "CROSS JOIN json_each(tagged.tags) AS tag"
        trim = "trim(tag.value, %s)"
    # The inner query is generated by Django; only the backend-specific array
    # expansion and trim expressions are added here.
    sql = f"SELECT slug, COUNT(*), MAX(created_at) FROM (SELECT {trim} AS slug, tagged.created_at FROM ({tagged_sql}) tagged {expand}) expanded WHERE slug <> '' GROUP BY slug"  # noqa: S608
    with _facade.connection.cursor() as cursor:
        cursor.execute(sql, [whitespace, *params])
        for slug, count, created_at in cursor.fetchall():
            counts[slug] = count
            if isinstance(created_at, str):
                created_at = _facade.parse_datetime(created_at)
            last_used[slug] = _facade.as_aware(created_at)
    out: list[dict] = []
    seen: set[str] = set()
    for item in catalog:
        seen.add(item.slug)
        out.append(
            {
                "slug": item.slug,
                "label": item.label,
                "description": item.description,
                "icon": item.icon,
                "aliases": list(item.aliases),
                "count": counts.get(item.slug, 0),
                "last_used": last_used.get(item.slug),
            }
        )
    for slug in sorted(counts):
        if slug not in seen:
            out.append(
                {
                    "slug": slug,
                    "label": slug,
                    "description": "",
                    "icon": "",
                    "aliases": [],
                    "count": counts[slug],
                    "last_used": last_used.get(slug),
                }
            )
    return out


def recurring_wake_session(request, session_id: str) -> _facade.ConversationSession:
    session = _facade.visible_sessions(request.auth).filter(id=_facade.uuid_or_404(session_id)).first()
    if session is None:
        raise _facade.HttpError(404, "No such session")
    _facade.get_bot(session.bot_name, request.auth)
    return session


def list_recurring_wakes(request, session_id: str):
    return _facade.recurring_wakes.list_schedules(_facade.recurring_wake_session(request, session_id), active_only=True)


def control_recurring_wake(request, session_id: str, schedule_id: str, data: _facade.RecurringWakeControlIn):
    session = _facade.recurring_wake_session(request, session_id)
    schedule_id = _facade.uuid_or_404(schedule_id, "recurring wake")
    try:
        result = _facade.recurring_wakes.control(session, schedule_id, data.action)
    except LookupError as exc:
        raise _facade.HttpError(404, str(exc)) from exc
    except ValueError as exc:
        raise _facade.HttpError(409, str(exc)) from exc
    _facade.notify(session.id)
    return result


def debug_shortcut(request, session_id: str):
    session = _facade.visible_sessions(request.auth).filter(id=_facade.uuid_or_404(session_id)).first()
    if session is None or not _facade.debug_shortcut_available(request.auth, session):
        raise _facade.HttpError(404, "No such session")
    return {"url": f"/s/{session.id}"}


def worker_log(request, session_id: str, worker_id: str):
    """A worker's recent output (an Orca agent's transcript or screen), read now when its
    plugin can, else what its last check kept."""
    from django_ergo.bots import workers

    session = _facade.visible_sessions(request.auth).filter(id=_facade.uuid_or_404(session_id)).first()
    worker = session and session.workers.filter(id=_facade.uuid_or_404(worker_id, "worker")).first()
    if worker is None:
        raise _facade.HttpError(404, "No such worker")
    return {
        "id": str(worker.pk),
        "title": worker.title,
        **workers.log(_facade.get_bot(worker.bot_name, request.auth), worker),
    }


def _authorized_call(request, call_id: str) -> _facade.StructuredCall:
    call = (
        _facade.StructuredCall.objects.select_related("session").filter(id=_facade.uuid_or_404(call_id, "call")).first()
    )
    allowed = call is not None and (
        request.auth.is_superuser
        or call.user_id == request.auth.pk
        or (call.session is not None and call.session.user_id == request.auth.pk)
    )
    if not allowed:
        raise _facade.HttpError(404, "No such call")
    return call


def call_detail(request, call_id: str):
    return _facade.call_out(_facade._authorized_call(request, call_id), detail=True)


def call_context(request, call_id: str):
    call = _facade._authorized_call(request, call_id)
    raw_context = call.metadata.get("context") if isinstance(call.metadata, dict) else None
    context = _facade._build_context_out(call, raw_context, include_text=True)
    if context is None:
        return None
    active = context.get("compaction")
    if isinstance(active, dict):
        compaction = None
        compaction_id = active.get("id")
        if compaction_id is not None and call.session is not None:
            try:
                parsed_id = str(_facade.uuid.UUID(str(compaction_id)))
            except ValueError:
                parsed_id = None
            if parsed_id is not None:
                compaction = call.session.compactions.filter(pk=parsed_id).first()
        context["compaction"] = {**active, "summary": compaction.summary if compaction else ""}
    return context


def compaction_detail(request, session_id: str, compaction_id: str):
    session = _facade.visible_sessions(request.auth).filter(pk=_facade.uuid_or_404(session_id)).first()
    compaction = session and session.compactions.filter(pk=_facade.uuid_or_404(compaction_id, "compaction")).first()
    if compaction is None:
        raise _facade.HttpError(404, "No such compaction")
    return {"summary": compaction.summary}


__all__ = [
    "_session_message_catalog",
    "_normalize_message_tag_query",
    "_serialize_history_message",
    "session_detail",
    "list_session_messages",
    "_message_visibility_predicates",
    "session_message_tag_inventory",
    "recurring_wake_session",
    "list_recurring_wakes",
    "control_recurring_wake",
    "debug_shortcut",
    "worker_log",
    "_authorized_call",
    "call_detail",
    "call_context",
    "compaction_detail",
]
