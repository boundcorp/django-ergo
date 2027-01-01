"""Session visibility, attention, thread state and serialization."""

from __future__ import annotations

from ergonaut.api import bots as _facade


def attach_attention(sessions: list[_facade.ConversationSession]) -> list[_facade.ConversationSession]:
    """Attach open, non-expired AttentionItems to each session in one batch query."""
    if not sessions:
        return sessions
    from django.apps import apps

    if not apps.is_installed("django_ergo.attention"):
        for session in sessions:
            session.open_attention_items = []
        return sessions
    from django_ergo.attention.models import AttentionItem
    from django_ergo.attention.types import STATUS_OPEN

    now = _facade.timezone.now()
    by_session: dict[str, list] = {}
    for item in (
        AttentionItem.objects.filter(
            subject_type="conversation_session",
            subject_id__in=[value for s in sessions for value in (str(s.id), s.id.hex)],
            status=STATUS_OPEN,
        )
        .filter(_facade.Q(expires_at__isnull=True) | _facade.Q(expires_at__gt=now))
        .order_by("-created_at")
    ):
        try:
            subject_id = str(_facade.uuid.UUID(item.subject_id))
        except ValueError:
            continue
        by_session.setdefault(subject_id, []).append(item)
    for session in sessions:
        session.open_attention_items = [] if session.status == "completed" else by_session.get(str(session.id), [])
    return sessions


def _blocking_attention_items(session: _facade.ConversationSession) -> list:
    if session.status == "completed":
        return []
    return [item for item in getattr(session, "open_attention_items", ()) if getattr(item, "stage", "") == "blocking"]


def _attention_waiting_for(item) -> str:
    kind = getattr(item, "kind", "")
    if kind == "approval":
        return "approval"
    if kind == "exception":
        return "failure"
    return "question"


def needs_attention(session: _facade.ConversationSession) -> bool:
    """The chat waits on the user: its latest turn waits for an approval, asks a question
    or failed, or a chat it asked for something waits for an approval (``blocked``)."""
    if session.status == "completed":
        return False
    return _facade.own_attention(session) or bool(getattr(session, "blocked", False))


def own_attention(session: _facade.ConversationSession) -> bool:
    if session.status == "completed":
        return False
    if _facade._blocking_attention_items(session):
        return True
    status = getattr(session, "latest_status", None)
    if status in _facade.RESUMABLE:
        return not getattr(session, "latest_dismissed", None)
    return status == "awaiting_approval" or (
        status == "completed" and getattr(session, "latest_type", None) == "question"
    )


def started_by(session: _facade.ConversationSession) -> dict:
    """The other bot's chat that started this thread, if one did (bots.orchestrator)."""
    meta = session.metadata or {}
    if not meta.get("started_by") or meta.get("started_by_bot") in (None, "", session.bot_name):
        return {}
    return {"started_by": str(meta.get("started_by_label") or ""), "started_by_id": str(meta["started_by"])}


def session_out(session: _facade.ConversationSession) -> dict:
    meta = session.metadata or {}
    open_items = [] if session.status == "completed" else list(getattr(session, "open_attention_items", ()))
    blocking_count = sum(1 for item in open_items if getattr(item, "stage", "") == "blocking")
    advisory_count = sum(1 for item in open_items if getattr(item, "stage", "") == "advisory")
    return {
        "id": str(session.id),
        "bot": session.bot_name,
        "title": _facade.roles.title(session),
        "role": meta.get("bot_role") or "",
        "parent_id": str(session.parent_id) if session.parent_id else None,
        **_facade.started_by(session),
        "status": session.status,
        "is_permanent": session.is_permanent,
        "reply_updates": session.reply_updates,
        "username": session.user.get_username() if session.user_id else "",
        "created_at": session.created_at,
        "updated_at": session.updated_at,
        "open_in": getattr(session, "open_in", 0) or 0,
        "open_out": getattr(session, "open_out", 0) or 0,
        "busy": bool(getattr(session, "busy", False)),
        "unread": bool(getattr(session, "unread", False)),
        "attention": _facade.needs_attention(session),
        "attention_items": [item.to_dict() for item in open_items],
        "attention_blocking_count": blocking_count,
        "attention_advisory_count": advisory_count,
        "engine_type": session.engine_type,
        "model": session.model,
        "effort": meta.get("effort") or "",
        "pool": meta.get("pool") or "",
        "pool_version": meta.get("pool_version") or 0,
        "pool_rolled_from": meta.get("pool_rolled_from") or "",
        "pool_route": meta.get("pool_route") or {},
        "pool_refusal": meta.get("pool_refusal"),
        "tags": list(getattr(session, "tags", None) or []),
        "message_tagging_enabled": bool(getattr(session, "message_tagging_enabled", True)),
        **_facade.resolution(session),
        **_facade.threads_by_status(session),
    }


def waiting_for(session: _facade.ConversationSession) -> str:
    """Why the chat waits on the user: an approval, a question, a failure, or an approval
    in a chat it waits on (``blocked``)."""
    if session.status == "completed":
        return ""
    blocking_items = _facade._blocking_attention_items(session)
    if blocking_items:
        return _facade._attention_waiting_for(blocking_items[0])
    if not _facade.own_attention(session):
        return "blocked" if getattr(session, "blocked", False) else ""
    status = getattr(session, "latest_status", None)
    if status == "awaiting_approval":
        return "approval"
    return "failure" if status in _facade.RESUMABLE else "question"


def bucket(session: _facade.ConversationSession) -> str:
    """The group a chat sits in on the threads lists: waiting (on the user), working, idle or resolved."""
    if session.status == "completed":
        return "resolved"
    if _facade.needs_attention(session):
        return "waiting"
    if getattr(session, "busy", False) or getattr(session, "open_in", 0) or getattr(session, "open_out", 0):
        return "working"
    return "idle"


def threads_by_status(session: _facade.ConversationSession) -> dict:
    """The fields the threads lists group and describe a chat by (from ``with_open_counts`` rows)."""
    meta = session.metadata or {}
    group = _facade.bucket(session)
    prs = getattr(session, "pr_links", [])
    if group == "idle" and any(pr["state"] == "open" for pr in prs):
        group = "review"  # quiet, with a pull request open: it waits on a reviewer
    line = str(getattr(session, "latest_line", "") or "")
    if group == "resolved":
        line = str(meta.get("resolved_summary") or "")
    latest = getattr(session, "latest_activity", None)
    return {
        "bucket": group,
        "waiting_for": _facade.waiting_for(session),
        "status_line": line[:300],
        "pinned": bool(meta.get("pinned")),
        "last_activity": max(latest, session.updated_at) if latest else session.updated_at,
        "workers_running": getattr(session, "workers_running", 0) or 0,
        "workers_total": getattr(session, "workers_total", 0) or 0,
        "prs": prs,
    }


def attach_prs(sessions: list[_facade.ConversationSession]) -> list[_facade.ConversationSession]:
    """Set ``pr_links`` on each session: the pull requests it reported, newest first."""
    by_session: dict = {}
    for row in _facade.ConversationAttachment.objects.filter(
        session_id__in=[s.id for s in sessions], metadata__link=_facade.GITHUB_PR
    ).order_by("-created_at"):
        by_session.setdefault(row.session_id, []).append(_facade.pull_request_out(row))
    for session in sessions:
        session.pr_links = by_session.get(session.id, [])[:5]
    return sessions


def resolution(session: _facade.ConversationSession) -> dict:
    """Who resolved a finished thread and its one-line summary, when a bot resolved it."""
    meta = session.metadata or {}
    if session.status != "completed":
        return {"resolved_by": "", "resolved_summary": ""}
    return {
        "resolved_by": str(meta.get("resolved_by") or ""),
        "resolved_summary": str(meta.get("resolved_summary") or ""),
    }


def with_open_counts(qs):
    """Annotate sessions with their open delegated requests, in and out, whether a
    turn is running now (``busy``), whether a reply came after the owner last looked
    or a never-opened chat received a report (``unread``), whether the latest turn
    waits on the user (``attention``: an approval, a question, or a failure), and
    whether a chat it asked for something is paused for an approval (``blocked``)."""
    from django.db.models import Exists, OuterRef, Q, Subquery

    finished = _facade.StructuredCall.objects.filter(session=OuterRef("pk"), kind="chat_reply").exclude(
        status="in_progress"
    )
    latest = _facade.StructuredCall.objects.filter(session=OuterRef("pk"), kind="chat_reply").order_by("-created_at")
    replied = _facade.StructuredCall.objects.filter(
        session=OuterRef("pk"), kind="chat_reply", status="completed"
    ).order_by("-created_at")
    moved = _facade.StructuredCall.objects.filter(session=OuterRef("pk")).order_by("-updated_at")

    running = _facade.StructuredCall.objects.filter(_facade.messaging.running_turn(), session=OuterRef("pk"))
    working = _facade.Worker.objects.filter(session=OuterRef("pk"), status__in=["queued", "running"]).exclude(
        function="browser:session"
    )
    paused = _facade.StructuredCall.objects.filter(session=OuterRef("recipient_session"), status="awaiting_approval")
    blocked = _facade.ThreadMessage.objects.filter(
        sender_session=OuterRef("pk"), in_reply_to__isnull=True, status="waiting"
    ).filter(Exists(paused))
    delivered_reports = _facade.ThreadMessage.objects.filter(
        recipient_session=OuterRef("pk"),
        metadata__report=True,
        status__in=["delivered", "waiting", "answered"],
    )
    # Independent indexed counts avoid multiplying incoming × outgoing rows.
    # The former two joins also repeated every status subquery for that product.
    incoming = (
        _facade.ThreadMessage.objects.filter(
            recipient_session=OuterRef("pk"),
            status__in=_facade.OPEN_REQUESTS,
            in_reply_to__isnull=True,
            sender_session__isnull=False,
        )
        .order_by()
        .values("recipient_session")
        .annotate(n=_facade.Count("pk"))
        .values("n")
    )
    outgoing = (
        _facade.ThreadMessage.objects.filter(
            sender_session=OuterRef("pk"), status__in=_facade.OPEN_REQUESTS, in_reply_to__isnull=True
        )
        .order_by()
        .values("sender_session")
        .annotate(n=_facade.Count("pk"))
        .values("n")
    )
    return qs.annotate(
        busy=Exists(running) | Exists(working),
        blocked=Exists(blocked),
        unread=Exists(finished.filter(updated_at__gt=OuterRef("read_at")))
        | Exists(delivered_reports.filter(updated_at__gt=OuterRef("read_at")))
        | (Q(read_at__isnull=True) & Exists(delivered_reports)),
        latest_status=Subquery(latest.values("status")[:1]),
        latest_type=Subquery(latest.values("response__type")[:1]),
        latest_dismissed=Subquery(latest.values("metadata__dismissed")[:1]),
        latest_line=Subquery(replied.values("response__status")[:1]),
        latest_activity=Subquery(moved.values("updated_at")[:1]),
        workers_running=Subquery(working.order_by().values("session").annotate(n=_facade.Count("pk")).values("n")[:1]),
        workers_total=Subquery(
            _facade.Worker.objects.filter(session=OuterRef("pk"))
            .order_by()
            .values("session")
            .annotate(n=_facade.Count("pk"))
            .values("n")[:1]
        ),
        open_in=_facade.Coalesce(Subquery(incoming), _facade.Value(0)),
        open_out=_facade.Coalesce(Subquery(outgoing), _facade.Value(0)),
    )


def requests_out(session: _facade.ConversationSession, limit: int = 20) -> list[dict]:
    """Recent delegated requests to and from a session, newest first."""
    from django_ergo.bots.messaging import label, snippet

    rows = (
        _facade.ThreadMessage.objects.filter(in_reply_to__isnull=True)
        .filter(_facade.Q(recipient_session=session) | _facade.Q(sender_session=session))
        .exclude(sender_session__isnull=True)
        .select_related("sender_session", "recipient_session")
        .order_by("-created_at")[:limit]
    )
    out = []
    for row in rows:
        incoming = row.recipient_session_id == session.id
        other = row.sender_session if incoming else row.recipient_session
        paused = None
        if row.status == "waiting" and not incoming and other:
            paused = other.structured_calls.filter(status="awaiting_approval").order_by("-created_at").first()
        out.append(
            {
                "id": str(row.id),
                "direction": "in" if incoming else "out",
                "other_session_id": str(other.id) if other else None,
                "other": label(other) if other else "",
                "text": snippet(row.text),
                "status": row.status,
                "reply": snippet(row.reply_text or row.error),
                # What the other chat waits for the user to approve before it can answer.
                "approvals": (paused.metadata or {}).get("pending_approvals", []) if paused else [],
                "approval_call_id": str(paused.pk) if paused else None,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
            }
        )
    return out


__all__ = [
    "attach_attention",
    "_blocking_attention_items",
    "_attention_waiting_for",
    "needs_attention",
    "own_attention",
    "started_by",
    "session_out",
    "waiting_for",
    "bucket",
    "threads_by_status",
    "attach_prs",
    "resolution",
    "with_open_counts",
    "requests_out",
]
