"""Transcript pagination, workers and thread cards."""

from __future__ import annotations

from ergonaut.api import bots as _facade


def page_start(session: _facade.ConversationSession, before: int | None, limit: int) -> int | None:
    """The first sequence of the ``limit`` messages before ``before`` (None: from the start)."""
    rows = session.messages.all()
    if before is not None:
        rows = rows.filter(sequence__lt=before)
    found = list(rows.order_by("-sequence").values_list("sequence", flat=True)[limit - 1 : limit + 1])
    # Only a start when there is something older than it.
    return found[0] if len(found) > 1 else None


def page_end_around(session: _facade.ConversationSession, line: int, limit: int) -> int | None:
    """The ``before`` for a page of ``limit`` messages with ``line`` in its middle (None: the newest page)."""
    half = limit // 2
    later = list(
        session.messages.filter(sequence__gt=line).order_by("sequence").values_list("sequence", flat=True)[: half + 1]
    )
    return later[half] if len(later) > half else None


def calls_in(session: _facade.ConversationSession, first_line: int | None, before: int | None):
    """The session's calls that touch lines [first_line, before); calls with no lines go with the newest page."""
    calls = session.structured_calls.order_by("created_at")
    if before is not None:
        calls = calls.filter(first_sequence__lt=before)
    if first_line is not None:
        span = _facade.Q(last_sequence__gte=first_line)
        if before is None:
            span |= _facade.Q(last_sequence__isnull=True)
        calls = calls.filter(span)
    return calls


def calls_at_sequences(session: _facade.ConversationSession, sequences: set[int]):
    """Calls whose inclusive span overlaps at least one selected message."""
    spans = _facade.Q(pk__in=[])
    for sequence in sorted(sequences):
        spans |= _facade.Q(first_sequence__lte=sequence) & (
            _facade.Q(last_sequence__gte=sequence) | _facade.Q(last_sequence__isnull=True)
        )
    return session.structured_calls.filter(spans).order_by("created_at")


def workers_out(session: _facade.ConversationSession) -> list[dict]:
    """The session's workers: every running one, then the latest few finished, each with
    the pull requests its result links (``prs``)."""
    import json

    from django_ergo.bots.workers import activity, agent_info, describe

    active = list(session.workers.filter(status__in=["queued", "running"]))
    done = list(session.workers.exclude(status__in=["queued", "running"])[:5])
    out = []
    for worker in active + done:
        urls = [url for url, _, _ in _facade.pull_request_urls(json.dumps(worker.result, default=str))]
        out.append(
            {
                **describe(worker),
                "session_id": str(session.id),
                "prs": _facade.prs_by_url(urls),
                "activity": activity(worker),
                "agent": agent_info(worker),
            }
        )
    return out


def prs_by_url(urls: list[str]) -> list[dict]:
    """Recorded pull requests for these URLs, in order (unrecorded ones with no state yet)."""
    if not urls:
        return []
    rows = {}
    for row in _facade.ConversationAttachment.objects.filter(url__in=urls, metadata__link=_facade.GITHUB_PR).order_by(
        "-updated_at"
    ):
        rows.setdefault(row.url, row)
    out = []
    for url in urls:
        if url in rows:
            out.append(_facade.pull_request_out(rows[url]))
            continue
        _, repo, number = _facade.pull_request_urls(url)[0]
        out.append({"id": "", "url": url, "repo": repo, "number": number, "title": "", "state": "", "checks": ""})
    return out


def thread_summary(session: _facade.ConversationSession) -> dict:
    """A chat as thread cards and links show it: ``orchestrator.thread_status`` (the same
    status the orchestrator's "Bots and threads" block reads), plus its title, bot, role,
    whether it's archived, and whether it waits on the user (from a ``with_open_counts`` row)."""
    from django_ergo.bots.orchestrator import thread_status

    meta = session.metadata or {}
    role = meta.get("bot_role") or ""
    return {
        "id": str(session.id),
        "title": _facade.roles.title(session),
        "bot": session.bot_name,
        "role": role,
        "archived": session.status == "completed" and role == "thread",
        "attention": _facade.needs_attention(session),
        **_facade.resolution(session),
        **thread_status(session),
    }


def sent_out(session: _facade.ConversationSession, limit: int = 30) -> list[dict]:
    """Requests this chat sent (ergo_thread_send, ergo_message_up), newest first: each with
    its status, the reply so far, the chat it went to, and that chat's outputs while it
    worked on it (pull requests it reported, or ones the reply links)."""
    from django_ergo.bots.messaging import snippet

    rows = list(
        _facade.ThreadMessage.objects.filter(sender_session=session, in_reply_to__isnull=True).order_by("-created_at")[
            :limit
        ]
    )
    ids = {row.recipient_session_id for row in rows}
    threads = {
        s.id: s
        for s in _facade.attach_attention(
            list(_facade.with_open_counts(_facade.ConversationSession.objects.filter(id__in=ids)))
        )
    }
    prs: dict = {}
    for pr in _facade.ConversationAttachment.objects.filter(
        session_id__in=ids, metadata__link=_facade.GITHUB_PR
    ).order_by("created_at"):
        prs.setdefault(pr.session_id, []).append(pr)
    out = []
    summaries: dict = {}
    for row in rows:
        thread = threads.get(row.recipient_session_id)
        if thread is None:
            continue
        if thread.id not in summaries:
            summaries[thread.id] = _facade.thread_summary(thread)
        done = row.status in ("answered", "failed")
        reported = [
            pr.url
            for pr in prs.get(thread.id, [])
            if pr.created_at >= row.created_at
            and (not done or pr.created_at <= row.updated_at + _facade.timezone.timedelta(minutes=1))
        ]
        linked = [url for url, _, _ in _facade.pull_request_urls(row.reply_text)]
        out.append(
            {
                "message_id": str(row.id),
                "created_at": row.created_at,
                "status": _facade.CARD_STATUS.get(row.status, row.status),
                "text": snippet(row.text),
                "reply": snippet(row.reply_text or row.error),
                "thread": summaries[thread.id],
                "prs": _facade.prs_by_url(list(dict.fromkeys(reported + linked))),
            }
        )
    return out


def session_prs(session: _facade.ConversationSession) -> list[dict]:
    return [
        _facade.pull_request_out(row)
        for row in session.attachments.filter(metadata__link=_facade.GITHUB_PR).order_by("created_at")
    ]


__all__ = [
    "page_start",
    "page_end_around",
    "calls_in",
    "calls_at_sequences",
    "workers_out",
    "prs_by_url",
    "thread_summary",
    "sent_out",
    "session_prs",
]
