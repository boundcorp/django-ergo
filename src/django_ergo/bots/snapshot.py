"""A read-only portfolio/status snapshot for orchestrators: ``ergo_portfolio_status``.

One call answers "what is going on across my bots, and what needs follow-through?"
without the per-thread reads (``thread_status``, history) or GitHub calls the
"Bots and threads" block makes. Everything comes from rows already stored, in a
fixed number of queries however many chats there are:

- ``threads``: the caller's main chats, named chats and open threads, across the
  bots it may message (the same scope as ``bots.overview``), with recorded state,
  a stored summary and the latest substantive reply (text and time);
- ``resolved``: threads resolved within the lookback window, for follow-through;
- ``workers``: owner chat, status and last activity of recent and running workers;
- ``pull_requests``: the stored PR inventory (the ``github_pr`` files that
  ``conversation.links`` records), with the check state and when it was stored;
- ``attachments``: recent file metadata, with links only for files the caller
  may read.

It is a **stored snapshot**. Nothing here calls GitHub, another bot or a model.
States that aren't stored are said so ("unknown", "not stored"); blockers are
only what is recorded (a pending approval, an open request, a question to the
user, a waiting reply), never inferred. Each source reports its own freshness,
and a source that fails is named in ``errors`` while the others still return.

Access follows the caller: only the caller's own user's chats, only bots the
caller bot may message (private bots are never in scope), and files of other
chats only when the attachments plugin allows other sessions. A private-export
copy is visible only in the chat it was exported to. Nothing outside that scope
is counted, named or correlated (a PR is shown with the chats that recorded it
within scope, a worker only under a chat in scope).
"""

from __future__ import annotations

import logging
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.db.models import OuterRef
from django.db.models import Q
from django.db.models import Subquery
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce
from django.db.models.functions import Greatest
from django.db.models.functions import Left
from django.utils import timezone

from django_ergo.bots import messaging
from django_ergo.bots.registry import may_use
from django_ergo.conversation import roles
from django_ergo.conversation.links import GITHUB_PR
from django_ergo.conversation.models import ConversationAttachment
from django_ergo.conversation.models import ConversationCompaction
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import ThreadMessageStatus
from django_ergo.conversation.models import Worker
from django_ergo.conversation.models import WorkerStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.tools import ToolContext

logger = logging.getLogger(__name__)

SOURCES = ("threads", "resolved", "workers", "pull_requests", "attachments")
DEFAULT_LOOKBACK_HOURS = 72
MAX_LOOKBACK_HOURS = 24 * 30
LIMITS = {  # source: (default, maximum)
    "threads": (15, 100),
    "resolved": (5, 30),
    "workers": (10, 50),
    "pull_requests": (10, 50),
    "attachments": (8, 40),
}
SUMMARY_CHARS = 300
EVIDENCE_CHARS = 500
COMPACT_SUMMARY_CHARS = 140
COMPACT_EVIDENCE_CHARS = 180
COMPACT_TITLE_CHARS = 100
COMPACT_PROGRESS_CHARS = 120
PR_CHATS = 3  # chats named per pull request
PR_SCAN = 200  # stored PR rows read to build the (deduplicated) inventory
OPEN = [
    ThreadMessageStatus.QUEUED,
    ThreadMessageStatus.DELIVERED,
    ThreadMessageStatus.WAITING,
]
ACTIVE_WORKERS = [WorkerStatus.QUEUED, WorkerStatus.RUNNING]
# Relative to the Ergonaut host that serves the app and API.
SESSION_LINK = "/s/{id}"
ATTACHMENT_LINK = "/api/attachments/{id}/download"
LABEL_FRESHNESS = (
    "stored snapshot: read from the database at generated_at; GitHub, other bots "
    "and workers were not contacted. Pull request check states are as last stored "
    "(checked_at); review state is not stored."
)


def _clip(text, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _iso(when) -> str | None:
    return when.isoformat(timespec="seconds") if when else None


def _limit(name: str, value) -> int:
    default, maximum = LIMITS[name]
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(value, maximum))


def scope_bots(ctx: ToolContext, bot: str = "") -> list[Bot]:
    """Bots in scope: this bot and the bots it may message and the user may use
    (as ``bots.overview``). ``bot`` narrows to one of them; a name that isn't in
    scope gets the same answer whether or not such a bot exists."""
    caller = ctx.bot
    bots = [
        caller,
        *(
            [
                b
                for b in caller.registry.callable_bots(caller)
                if may_use(b, ctx.session.user)
            ]
            if caller.registry
            else []
        ),
    ]
    if delegate_owner := str(
        ((getattr(ctx, "turn", None) or {}).get("delegate_owner")) or ""
    ):
        from django_ergo.bots.delegate import delegate_bot_owner_only

        bots = [b for b in bots if delegate_bot_owner_only(b, delegate_owner)]
    if bot:
        bots = [b for b in bots if b.name == bot]
        if not bots:
            msg = f"No bot {bot!r} you can see a status for."
            raise ValueError(msg)
    return bots


def chat_kind(session: ConversationSession) -> str:
    return {roles.MAIN: "main", roles.CHAT: "named_chat"}.get(
        roles.role(session), "thread"
    )


def session_ref(session: ConversationSession, *, include_link: bool = True) -> dict:
    ref = {
        "session_id": str(session.id),
        "bot": _clip(session.bot_name, 200),
        "kind": chat_kind(session),
        "title": _clip(messaging.label(session), 200),
    }
    if include_link:
        ref["link"] = SESSION_LINK.format(id=session.id)
    return ref


def _sessions(ctx: ToolContext, names: list[str]):
    from django_ergo.bots.registry import unreadable

    # Sessions under a privacy policy this work isn't under (bots.pools) are
    # out of scope: not counted, named or summarized.
    qs = ConversationSession.objects.filter(
        user_id=ctx.session.user_id, bot_name__in=names
    ).exclude(unreadable(ctx.bot))
    if delegate_owner := str(
        ((getattr(ctx, "turn", None) or {}).get("delegate_owner")) or ""
    ):
        from django_ergo.bots.delegate import session_owner_only_refusal

        registry = getattr(ctx.bot, "registry", None)
        allowed_ids = [
            s.pk
            for s in qs.select_related("user")
            if not session_owner_only_refusal(s, delegate_owner, registry=registry)
        ]
        return qs.filter(pk__in=allowed_ids)
    return qs


def _annotated(qs):
    """Latest reply, compaction summary and last activity of each session, as
    subqueries of the one sessions query (no per-session reads)."""
    replies = (
        StructuredCall.objects.filter(
            session=OuterRef("pk"),
            kind="chat_reply",
            status=StructuredCallStatus.COMPLETED,
        )
        .exclude(Q(response__text__isnull=True) | Q(response__text=""))
        .order_by("-updated_at", "-id")
    )
    calls = StructuredCall.objects.filter(session=OuterRef("pk")).order_by(
        "-updated_at"
    )
    summaries = ConversationCompaction.objects.filter(session=OuterRef("pk")).order_by(
        "-upto_sequence"
    )
    return qs.annotate(
        reply_text=Subquery(
            replies.annotate(t=Left(KeyTextTransform("text", "response"), 2000)).values(
                "t"
            )[:1]
        ),
        reply_type=Subquery(
            replies.annotate(t=KeyTextTransform("type", "response")).values("t")[:1]
        ),
        reply_at=Subquery(replies.values("updated_at")[:1]),
        compaction=Subquery(
            summaries.annotate(t=Left("summary", 1200)).values("t")[:1]
        ),
        compaction_at=Subquery(summaries.values("created_at")[:1]),
        activity=Greatest(
            Coalesce(Subquery(calls.values("updated_at")[:1]), "updated_at"),
            "updated_at",
        ),
    )


def _per_session(model_qs, key: str) -> dict:
    return {row[key]: row["n"] for row in model_qs.values(key).annotate(n=Count("id"))}


def _signals(ids: list) -> dict:
    """Recorded state of ``ids``: approvals, open requests in and out, running
    workers and who a chat waits on that is itself paused for approval."""
    calls = StructuredCall.objects.filter(session_id__in=ids)
    approval = set(
        calls.filter(messaging.awaiting_approval()).values_list("session_id", flat=True)
    )
    running = set(
        calls.filter(messaging.running_turn()).values_list("session_id", flat=True)
    )
    inbound = _per_session(
        ThreadMessage.objects.filter(
            recipient_session_id__in=ids, status__in=OPEN, in_reply_to__isnull=True
        ),
        "recipient_session_id",
    )
    outbound = _per_session(
        ThreadMessage.objects.filter(
            sender_session_id__in=ids, status__in=OPEN, in_reply_to__isnull=True
        ).filter(~Q(metadata__report=True) | Q(metadata__report__isnull=True)),
        "sender_session_id",
    )
    workers = _per_session(
        Worker.objects.filter(session_id__in=ids, status__in=ACTIVE_WORKERS).exclude(
            function="browser:session"
        ),
        "session_id",
    )
    return {
        "approval": approval,
        "running": running,
        "inbound": inbound,
        "outbound": outbound,
        "workers": workers,
    }


def _blocked_on(
    ids: list, names: list[str], user_id, *, allowed_session_ids: set | None = None
) -> dict:
    """session id -> labels of in-scope chats it waits on that are paused for the
    user's approval (a recorded fact; chats out of scope are never named)."""
    found: dict = {}
    waiting = (
        ThreadMessage.objects.filter(
            sender_session_id__in=ids,
            status=ThreadMessageStatus.WAITING,
            in_reply_to__isnull=True,
            recipient_session__user_id=user_id,
            recipient_session__bot_name__in=names,
            recipient_session__structured_calls__status=StructuredCallStatus.AWAITING_APPROVAL,
        )
        .filter(~Q(metadata__report=True) | Q(metadata__report__isnull=True))
        .select_related("recipient_session")
        .distinct()
    )
    if allowed_session_ids is not None:
        waiting = waiting.filter(recipient_session_id__in=allowed_session_ids)
    for message in waiting:
        found.setdefault(message.sender_session_id, set()).add(
            messaging.label(message.recipient_session)
        )
    return {k: sorted(v) for k, v in found.items()}


def _thread_row(
    session, current, signals: dict, blocked: dict, *, include_details: bool = False
) -> dict:
    sid = session.id
    meta = session.metadata or {}
    if sid in signals["approval"]:
        state = "waiting_for_approval"
    elif sid in signals["running"]:
        state = "working"
    elif signals["workers"].get(sid, 0):
        state = "waiting_on_worker"
    else:
        state = "idle"
    summary_limit = SUMMARY_CHARS if include_details else COMPACT_SUMMARY_CHARS
    evidence_limit = EVIDENCE_CHARS if include_details else COMPACT_EVIDENCE_CHARS
    summary = _clip(session.compaction, summary_limit) or None
    tags = [_clip(tag, 100) for tag in (getattr(session, "tags", None) or [])[:20]]
    row = {
        **session_ref(session),
        "state": state,
        "last_activity": _iso(session.activity),
        "recorded": {
            "open_requests_in": signals["inbound"].get(sid, 0),
            "open_requests_out": signals["outbound"].get(sid, 0),
            "workers_running": signals["workers"].get(sid, 0),
            "asks_user": session.reply_type == "question",
            "pending_approval": state == "waiting_for_approval",
            "waiting_on_approval_of": [
                _clip(label, 120)
                for label in blocked.get(sid, [])[: 20 if include_details else 10]
            ],
        },
        "summary": summary,
        "summary_at": _iso(session.compaction_at),
        "tags": tags,
        "latest_reply": (
            {
                "type": _clip(session.reply_type, 100) or "message",
                "text": _clip(session.reply_text, evidence_limit),
                "at": _iso(session.reply_at),
            }
            if session.reply_text
            else None
        ),
    }
    if meta.get("started_by_label"):
        row["started_by"] = _clip(meta["started_by_label"], 200)
    if sid == current.id:
        row["you_are_here"] = True
    return row


def _threads(  # noqa: PLR0913
    ctx, names, *, limit, offset, tags=None, include_details: bool = False, **_
) -> tuple[list, dict]:
    from django_ergo.bots.tags import filter_sessions

    scoped = filter_sessions(_sessions(ctx, names), tags)
    qs = scoped.filter(
        ~Q(status="completed") | Q(metadata__bot_role__in=list(roles.TOP))
    )
    total = qs.count()
    page = list(_annotated(qs).order_by("-activity", "id")[offset : offset + limit])
    ids = [s.id for s in page]
    signals = _signals(ids) if ids else None
    delegate_owner = str(
        ((getattr(ctx, "turn", None) or {}).get("delegate_owner")) or ""
    )
    allowed_ids = (
        set(scoped.values_list("pk", flat=True)) if delegate_owner and ids else None
    )
    blocked = (
        _blocked_on(ids, names, ctx.session.user_id, allowed_session_ids=allowed_ids)
        if ids
        else {}
    )
    rows = [
        _thread_row(s, ctx.session, signals, blocked, include_details=include_details)
        for s in page
    ]
    meta = {
        "total": total,
        "newest": max((r["last_activity"] for r in rows), default=None),
    }
    return rows, {**meta, "offset": offset, "more": offset + len(rows) < total}


def _resolved(  # noqa: PLR0913
    ctx, names, *, limit, cutoff, tags=None, include_details: bool = False, **_
) -> tuple[list, dict]:
    from django_ergo.bots.tags import filter_sessions

    qs = (
        filter_sessions(_sessions(ctx, names), tags)
        .filter(status="completed", updated_at__gte=cutoff)
        .exclude(metadata__bot_role__in=list(roles.TOP))
    )
    total = qs.count()
    summary_limit = SUMMARY_CHARS if include_details else COMPACT_SUMMARY_CHARS
    evidence_limit = EVIDENCE_CHARS if include_details else COMPACT_EVIDENCE_CHARS
    rows = []
    for session in _annotated(qs).order_by("-updated_at", "id")[:limit]:
        meta = session.metadata or {}
        tags_list = [
            _clip(tag, 100) for tag in (getattr(session, "tags", None) or [])[:20]
        ]
        row = {
            **session_ref(session),
            "resolved_at": _clip(meta.get("archived_at"), 100)
            or _iso(session.updated_at),
            "resolved_by": _clip(meta.get("resolved_by"), 200) or None,
            "resolved_summary": _clip(meta.get("resolved_summary"), summary_limit)
            or None,
            "tags": tags_list,
            "latest_reply": (
                {
                    "text": _clip(session.reply_text, evidence_limit),
                    "at": _iso(session.reply_at),
                }
                if session.reply_text
                else None
            ),
        }
        rows.append(row)
    return rows, {
        "total": total,
        "newest": max((r["resolved_at"] for r in rows), default=None),
        "more": total > len(rows),
    }


def _worker_activity(worker) -> datetime:
    at = ((worker.state or {}).get("activity") or {}).get("at")
    stamps = [worker.updated_at, worker.started_at, worker.completed_at]
    if isinstance(at, int | float):
        when = datetime.fromtimestamp(at, tz=UTC)
        stamps.append(when if settings.USE_TZ else when.replace(tzinfo=None))
    return max(s for s in stamps if s)


def _workers(
    ctx, names, *, limit, cutoff, include_details: bool = False, **_
) -> tuple[list, dict]:
    from django_ergo.bots.registry import unreadable

    qs = (
        Worker.objects.filter(
            session__user_id=ctx.session.user_id, session__bot_name__in=names
        )
        .exclude(unreadable(ctx.bot, "session__"))
        .filter(Q(status__in=ACTIVE_WORKERS) | Q(updated_at__gte=cutoff))
    )
    if (getattr(ctx, "turn", None) or {}).get("delegate_owner"):
        qs = qs.filter(session_id__in=_sessions(ctx, names).values("pk"))
    total = qs.count()
    from django.db.models import Case
    from django.db.models import IntegerField
    from django.db.models import Value
    from django.db.models import When

    page = list(
        qs.select_related("session")
        .annotate(
            priority=Case(
                When(status__in=ACTIVE_WORKERS, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("priority", "-updated_at", "id")[:limit]
    )
    title_limit = 120 if include_details else COMPACT_TITLE_CHARS
    progress_limit = 200 if include_details else COMPACT_PROGRESS_CHARS
    rows = [
        {
            "id": str(w.id),
            "owner": session_ref(w.session),
            "title": _clip(w.title, title_limit),
            "kind": _clip(w.function.partition(":")[0], 100),
            "status": w.status,
            "progress": _clip(w.progress, progress_limit) or None,
            "has_error": bool(w.error),
            "started_at": _iso(w.started_at),
            "completed_at": _iso(w.completed_at),
            "last_activity": _iso(_worker_activity(w)),
        }
        for w in page
    ]
    rows.sort(key=lambda r: r["last_activity"], reverse=True)
    rows.sort(key=lambda r: r["status"] not in ACTIVE_WORKERS)
    return rows, {
        "total": total,
        "newest": max((r["last_activity"] for r in rows), default=None),
        "more": total > len(rows),
    }


def _visible_files(ctx: ToolContext, names: list[str]):
    """File rows of in-scope chats the caller may see: another chat's files only
    when the attachments plugin allows other sessions, and a private-export copy
    only in the chat it was exported to (as ``AttachmentsPlugin.file_for``)."""
    plugin = ctx.bot.plugin("attachments")
    from django_ergo.bots.registry import unreadable

    qs = ConversationAttachment.objects.filter(
        session__user_id=ctx.session.user_id, session__bot_name__in=names
    ).exclude(unreadable(ctx.bot, "session__"))
    if (getattr(ctx, "turn", None) or {}).get("delegate_owner"):
        qs = qs.filter(session_id__in=_sessions(ctx, names).values("pk"))
    own = Q(session_id=ctx.session.id)
    others = (
        Q(private_export__isnull=True)
        if plugin is not None and getattr(plugin, "other_sessions", False)
        else Q(pk__in=[])
    )
    return qs.filter(own | others)


def _pull_requests(
    ctx, names, *, limit, cutoff, include_details: bool = False, **_
) -> tuple[list, dict]:
    rows = (
        _visible_files(ctx, names)
        .filter(metadata__link=GITHUB_PR)
        .filter(
            Q(metadata__state__isnull=True)
            | ~Q(metadata__state__in=["merged", "closed"])
            | Q(updated_at__gte=cutoff)
        )
        .select_related("session")
        .order_by("-updated_at", "id")[:PR_SCAN]
    )
    title_limit = 160 if include_details else COMPACT_TITLE_CHARS
    by_url: dict[str, dict] = {}
    for row in rows:
        meta = row.metadata or {}
        entry = by_url.get(row.url)
        if entry is None:
            state = _clip(meta.get("state"), 100)
            checks = _clip(meta.get("checks"), 200)
            checked_at = _clip(meta.get("checked_at"), 100)
            entry = by_url[row.url] = {
                "url": _clip(row.url, 2048),
                "repo": _clip(meta.get("repo"), 255),
                "number": meta.get("number"),
                "title": _clip(meta.get("title"), title_limit) or None,
                "state": state or "unknown",
                "checks": checks or ("unknown" if checked_at else "not stored"),
                "checks_stored_at": checked_at or "not stored",
                "review": "not stored",
                "mergeable": "not stored",
                "recorded_at": _iso(row.created_at),
                "updated_at": _iso(row.updated_at),
                "chats": [],
            }
        if len(entry["chats"]) < PR_CHATS:
            entry["chats"].append(session_ref(row.session))
    found = list(by_url.values())
    shown = found[:limit]
    stamps = [
        p["checks_stored_at"] for p in shown if p["checks_stored_at"] != "not stored"
    ]
    return shown, {
        "total": len(found),
        "more": len(found) > len(shown) or len(rows) >= PR_SCAN,
        "newest": max(stamps, default=None),
        "oldest": min(stamps, default=None),
        "never_refreshed": sum(
            1 for p in shown if p["checks_stored_at"] == "not stored"
        ),
    }


def _attachments(
    ctx, names, *, limit, cutoff, include_details: bool = False, **_
) -> tuple[list, dict]:
    qs = (
        _visible_files(ctx, names)
        .filter(Q(metadata__link__isnull=True) | ~Q(metadata__link=GITHUB_PR))
        .filter(archived_at__isnull=True, updated_at__gte=cutoff)
    )
    total = qs.count()
    rows = [
        {
            "id": str(a.id),
            "filename": _clip(a.filename, 255),
            "media_type": _clip(a.media_type, 255),
            "size": a.size,
            "source": _clip(a.source, 255),
            "updated_at": _iso(a.updated_at),
            "chat": session_ref(a.session),
            "link": ATTACHMENT_LINK.format(id=a.id) if a.file else None,
        }
        for a in qs.select_related("session").order_by("-updated_at", "id")[:limit]
    ]
    return rows, {
        "total": total,
        "newest": max((r["updated_at"] for r in rows), default=None),
        "more": total > len(rows),
    }


READERS: dict[str, Callable] = {
    "threads": _threads,
    "resolved": _resolved,
    "workers": _workers,
    "pull_requests": _pull_requests,
    "attachments": _attachments,
}


def portfolio_status(  # noqa: PLR0913
    ctx: ToolContext,
    *,
    bot: str = "",
    lookback_hours: int = DEFAULT_LOOKBACK_HOURS,
    limit: int = 0,
    offset: int = 0,
    resolved_limit: int = 0,
    sources: list[str] | None = None,
    tags: str | list[str] | None = None,
    include_details: bool = False,
) -> dict:
    """The stored snapshot (see the module docstring). ``bot`` narrows the scope,
    ``lookback_hours`` bounds resolved work, workers, files and closed PRs, and
    ``limit``/``offset`` page the active threads. ``include_details`` expands
    clipped summaries, replies, titles, and progress. A failing source is reported in
    ``errors`` and the rest still return."""
    from django_ergo.bots.tags import parse_tag_filters

    parse_tag_filters(tags)
    now = timezone.now()
    try:
        hours = max(1, min(int(lookback_hours), MAX_LOOKBACK_HOURS))
    except (TypeError, ValueError):
        hours = DEFAULT_LOOKBACK_HOURS
    bots = scope_bots(ctx, bot)
    names = [b.name for b in bots]
    wanted = [s for s in SOURCES if not sources or s in sources]
    cutoff = now - timedelta(hours=hours)
    common = {
        "cutoff": cutoff,
        "offset": max(int(offset or 0), 0),
        "tags": tags,
        "include_details": bool(include_details),
    }
    result: dict = {
        "snapshot": {
            "mode": "stored_snapshot",
            "generated_at": _iso(now),
            "live_refresh": "not performed",
            "note": LABEL_FRESHNESS,
            "lookback_hours": hours,
            "lookback_from": _iso(cutoff),
            "include_details": bool(include_details),
        },
        "scope": {"bots": names, "bot_filter": bot or None, "sources": wanted},
    }
    coverage, errors = {}, {}
    for source in SOURCES:
        if source not in wanted:
            continue
        asked = (
            (resolved_limit or limit)
            if source == "resolved"
            else (limit if limit else 0)
        )
        size = _limit(source, asked or LIMITS[source][0])
        try:
            with transaction.atomic():  # a failed source leaves the others usable
                rows, info = READERS[source](ctx, names, limit=size, **common)
        except Exception as exc:  # noqa: BLE001 - partial results beat none
            logger.warning("Portfolio status source %s failed", source, exc_info=True)
            result[source] = []
            errors[source] = f"{source} unavailable ({type(exc).__name__})"
            coverage[source] = {"status": "error", "returned": 0}
            continue
        result[source] = rows
        coverage[source] = {
            "status": "ok",
            "returned": len(rows),
            "limit": size,
            "truncated": bool(info.pop("more", False)),
            "freshness": {
                "read_at": _iso(now),
                **{k: v for k, v in info.items() if k in ("newest", "oldest")},
            },
            **{k: v for k, v in info.items() if k not in ("newest", "oldest", "more")},
        }
    threads = coverage.get("threads")
    if threads and threads.get("status") == "ok" and threads["truncated"]:
        threads["next_offset"] = common["offset"] + threads["returned"]
    result["coverage"] = coverage
    result["errors"] = errors
    result["partial"] = bool(errors)
    return result


def bound_portfolio_status(result: dict, max_bytes: int, offset: int) -> dict:
    """Trim source pages before serialization so coverage describes delivered rows."""
    from django_ergo.conversation.toolkit import _json_dumps

    def size():
        return len(_json_dumps(result).encode("utf-8"))

    if size() <= max_bytes:
        return result
    result["_truncation"] = {
        "truncated": True,
        "max_output_bytes": max_bytes,
        "note": "Use offset for more threads, compact details, or narrower limits and sources.",
    }
    coverage = result["coverage"]
    compacted = set()
    while size() > max_bytes:
        candidates = [source for source in coverage if result.get(source)]
        if not candidates:
            break
        multiple = [source for source in candidates if len(result[source]) > 1]
        if multiple:
            source = max(
                multiple,
                key=lambda name: len(_json_dumps(result[name]).encode("utf-8")),
            )
            result[source].pop()
        else:
            source = next(
                (name for name in candidates if name != "threads"), candidates[0]
            )
            if source not in compacted:
                row = result[source][0]
                identity = (
                    "id",
                    "session_id",
                    "bot",
                    "kind",
                    "title",
                    "label",
                    "link",
                    "state",
                    "last_activity",
                    "you_are_here",
                )
                result[source][0] = {
                    key: _clip(value, 200) if isinstance(value, str) else value
                    for key, value in row.items()
                    if key in identity
                }
                result[source][0]["detail_truncated"] = True
                compacted.add(source)
            else:
                result[source].pop()
        coverage[source]["returned"] = len(result[source])
        coverage[source]["truncated"] = True
        if source == "threads":
            if result[source]:
                coverage[source]["next_offset"] = max(int(offset or 0), 0) + len(
                    result[source]
                )
            else:
                coverage[source].pop("next_offset", None)
                result.setdefault("errors", {})["threads"] = (
                    f"Row at offset={offset} exceeds max_output_bytes={max_bytes}."
                )
                result["partial"] = True
    return result
