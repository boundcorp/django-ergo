"""The web app's API: bots, sessions, transcripts and turns.

Everything is scoped to the signed-in user (a superuser sees everyone's
sessions). A turn runs inside the request and returns the bot's ChatReply.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import unicodedata
import uuid
from datetime import datetime
from typing import Any, Literal

from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Case, CharField, Count, Exists, OuterRef, Q, Subquery, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce, Greatest, Lower, NullIf, StrIndex, Substr
from django.http import FileResponse, HttpResponse
from django.shortcuts import aget_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_ergo.bots import archival, messaging, recurring_wakes, webhooks
from django_ergo.bots.message_tags import (
    active_message_tag_entries,
    set_message_tags,
)
from django_ergo.bots.pages import text_page, view_kind
from django_ergo.bots.registry import may_use
from django_ergo.bots.runtime import Bot
from django_ergo.bots.tags import (
    TagError,
    TagHints,
    active_tag_entries,
    filter_sessions,
    set_tags,
    slugify_tag_value,
    tag_hints_for,
)
from django_ergo.bots.todos import get_todos
from django_ergo.bots.wakes import pending_wakes
from django_ergo.conversation import roles
from django_ergo.conversation.attachments import save_session_file
from django_ergo.conversation.history import _CONTEXT_PREFIXES, SessionSource, as_aware
from django_ergo.conversation.inference_policy import FIREWORKS_KEY_ENV, PolicyError
from django_ergo.conversation.links import GITHUB_PR, pull_request_out, pull_request_urls
from django_ergo.conversation.models import (
    ConversationAttachment,
    ConversationSession,
    MessageBlock,
    SessionMessage,
    StructuredCall,
    ThreadMessage,
    Worker,
)
from django_ergo.conversation.tag_syntax import MessageTagCatalog, validate_key
from django_ergo.protected_env import scrubbed_env
from ninja import File, Query, Router, Schema, UploadedFile
from ninja.errors import HttpError
from ninja.params.models import Param
from pydantic import field_validator

from ergonaut.api.auth import user_auth
from ergonaut.api.page_assets import asset_urls, user_for_token
from ergonaut.apps.bots.tasks import (
    notify,
    peek_inbox,
    queue_message,
    queue_turn,
    recover_stopped_session,
    request_stop,
    revalidate_pending,
    unsend,
)
from ergonaut.observability.middleware import request_phase

logger = logging.getLogger(__name__)

_PYTHON_WHITESPACE = "".join(chr(i) for i in range(0x110000) if chr(i).isspace())

router = Router(tags=["bots"], auth=user_auth)


# -- schemas -----------------------------------------------------------------


class ChatOut(Schema):
    name: str  # "main" or a named chat from bot.yaml
    description: str
    session_id: str | None  # None until the user first opens it


class MessageTagDefOut(Schema):
    slug: str
    label: str
    description: str
    icon: str = ""
    aliases: list[str] = []


class MessageTagOut(Schema):
    key: str
    value: str = ""
    tag: str
    source: str
    confidence: float | None = None
    actor: str = ""
    reason: str = ""
    created_at: datetime


class MessageTagsOut(Schema):
    session_id: str
    line: int
    tags: list[str]
    entries: list[MessageTagOut]


class BotMessageTagsOut(Schema):
    message_tags: list[MessageTagDefOut] = []
    message_tagging_enabled: bool = True


class SessionMessageTagInventoryOut(Schema):
    slug: str
    label: str
    description: str = ""
    icon: str = ""
    aliases: list[str] = []
    count: int = 0
    last_used: datetime | None = None


class BotOut(Schema):
    name: str
    description: str
    icon: str = ""  # bot.yaml icon: an emoji; "" = the app's default
    color: str = ""  # bot.yaml color: a palette name or hex; "" = the app's default
    orchestration: bool
    knowledge: bool
    parent: str
    root_session_id: str | None  # the main chat's session (name kept for clients)
    chats: list[ChatOut] = []
    message_tags: list[MessageTagDefOut] = []
    message_tagging_enabled: bool = True


class ToolOut(Schema):
    name: str
    description: str
    requires_approval: bool


class SkillOut(Schema):
    name: str
    description: str
    body: str
    source: str = ""
    tools: list[ToolOut] = []
    always_in: list[str] = []  # chats (and "threads") that load it from the start


class TagValueHintOut(Schema):
    value: str
    description: str = ""


class TagKeyHintOut(Schema):
    key: str
    description: str = ""
    exclusive: bool = False
    open: bool | None = None
    values: list[TagValueHintOut] = []


class TagHintsOut(Schema):
    strict: bool = False
    keys: list[TagKeyHintOut] = []


class ThreadTagOut(Schema):
    key: str
    value: str = ""
    tag: str
    source: str
    actor: str = ""
    reason: str = ""
    created_at: datetime


class SessionTagsOut(Schema):
    id: str
    tags: list[str]
    entries: list[ThreadTagOut]


class BotDetailOut(BotOut):
    engine: str
    model: str
    timezone: str
    folder: str
    instructions: str
    plugins: list[str]
    tools: list[ToolOut]
    skills: list[SkillOut]
    manages_repo: bool = False  # has bot_management: show the Changes section
    schedules: list[dict] = []
    jobs: list[dict] = []
    tables: list[dict] = []
    pages: list[dict] = []
    tags: TagHintsOut = TagHintsOut()
    message_tags: list[MessageTagDefOut] = []
    message_tagging_enabled: bool = True


class SessionOut(Schema):
    id: str
    bot: str
    title: str
    role: str
    parent_id: str | None
    started_by: str = ""  # another bot's chat that started this thread, e.g. "boundcorp · Main"
    started_by_id: str | None = None
    status: str
    username: str
    created_at: datetime
    updated_at: datetime
    open_in: int = 0  # delegated requests this session is still answering
    open_out: int = 0  # requests it sent that are still unanswered
    busy: bool = False  # a turn is running in it right now
    unread: bool = False  # a reply came after its owner last opened it
    attention: bool = False  # the latest turn waits on the user (approval, question, failure)
    attention_items: list[dict] = []
    attention_blocking_count: int = 0
    attention_advisory_count: int = 0
    engine_type: str = ""  # openai, claude or google: the engine its latest turn ran on
    model: str = ""  # the provider/model picked for this chat ("" = the bot's default)
    effort: str = ""  # reasoning effort picked for this chat ("" = the default, medium)
    # Set when a bot resolved the thread (ergo_thread_resolve): who, and a one-line summary.
    resolved_by: str = ""
    resolved_summary: str = ""
    # Threads by status (Sidebar, Threads page): which group it sits in, why it waits,
    # the bot's one-line status from its latest reply, and what it has going.
    bucket: str = ""  # waiting, working, review (idle with an open PR), idle or resolved
    waiting_for: str = ""  # approval, question, failure or blocked (a chat it waits on needs an approval)
    status_line: str = ""
    pinned: bool = False
    is_permanent: bool = False
    reply_updates: bool = True  # owners can turn off in-place replies per chat
    last_activity: datetime | None = None  # when its latest turn moved
    workers_running: int = 0
    workers_total: int = 0
    prs: list[dict] = []
    tags: list[str] = []
    message_tagging_enabled: bool = True
    # Model pools (django_ergo.bots.pools): this chat's own pool ("" = the user's
    # default or preferred order), its last routed pool/route, and the refusal
    # it is stopped on (pool exhausted, budget, ...), with the next choices.
    pool: str = ""
    pool_version: int = 0  # the override's version, sent back when switching
    pool_rolled_from: str = ""  # set when a rollover moved this chat's pool
    pool_route: dict = {}
    pool_refusal: dict | None = None


class SessionSearchOut(Schema):
    id: str
    title: str
    bot: str
    resolved: bool
    last_activity: datetime
    snippet: str
    line: int | None


class RequestOut(Schema):
    id: str
    direction: str  # "in": sent to this session; "out": sent by it
    other_session_id: str | None
    other: str
    text: str
    status: str
    reply: str
    approvals: list[dict] = []  # "out", waiting: the tool calls the other chat waits for the user to approve
    approval_call_id: str | None = None
    created_at: datetime
    updated_at: datetime


class MessageOut(Schema):
    line: int
    role: str
    blocks: list[dict]
    timestamp: datetime | None
    author: dict
    provenance: dict
    tags: list[str] = []


class CallOut(Schema):
    id: str
    kind: str
    status: str
    request: str
    response: Any
    error: str
    first_sequence: int | None
    last_sequence: int | None
    model_name: str
    input_tokens: int
    output_tokens: int
    turns_used: int
    pending_approvals: list[dict]
    tools: list[str]
    created_at: datetime
    # A failure in plain words, and what to do about it ("" when the call didn't fail).
    error_summary: str = ""
    error_hint: str = ""
    dismissed: bool = False  # the user dismissed this failure
    context: dict | None = None


class CallDetailOut(CallOut):
    system_prompt: str
    transcript: list
    metadata: dict


class SessionDetailOut(Schema):
    session: SessionOut
    debug_shortcut: bool
    messages: list[MessageOut]
    calls: list[CallOut]
    compactions: list[dict] = []
    requests: list[RequestOut] = []
    workers: list[dict] = []
    # The chat's todo list (django_ergo.bots.todos): [{content, status}].
    todos: list[dict] = []
    # Self-wakes the bot scheduled here (django_ergo.bots.wakes): [{id, due_at, note, chain, status}].
    wakes: list[dict] = []
    recurring_wakes: list[dict] = []
    # Messages sent while a turn runs that the model hasn't taken yet (they can be unsent).
    inbox: list[dict] = []
    # Paging: the first line returned, and whether older messages exist (ask with before=first_line).
    first_line: int | None = None
    has_more: bool = False
    message_count: int = 0  # in the whole session, not just this page
    # Requests this chat sent to other chats, newest first, for thread cards (sent_out).
    sent: list[dict] = []
    # Pull requests reported in this chat (django_ergo.conversation.links).
    prs: list[dict] = []
    # For an Auto chat whose last turn a provider refused at its limit: another
    # model in its tier to retry on (Resume with ?model=). Never used on its own.
    retry_model: str = ""


PAGE_MESSAGES = 50


def page_start(session: ConversationSession, before: int | None, limit: int) -> int | None:
    """The first sequence of the ``limit`` messages before ``before`` (None: from the start)."""
    rows = session.messages.all()
    if before is not None:
        rows = rows.filter(sequence__lt=before)
    found = list(rows.order_by("-sequence").values_list("sequence", flat=True)[limit - 1 : limit + 1])
    # Only a start when there is something older than it.
    return found[0] if len(found) > 1 else None


def page_end_around(session: ConversationSession, line: int, limit: int) -> int | None:
    """The ``before`` for a page of ``limit`` messages with ``line`` in its middle (None: the newest page)."""
    half = limit // 2
    later = list(
        session.messages.filter(sequence__gt=line).order_by("sequence").values_list("sequence", flat=True)[: half + 1]
    )
    return later[half] if len(later) > half else None


def calls_in(session: ConversationSession, first_line: int | None, before: int | None):
    """The session's calls that touch lines [first_line, before); calls with no lines go with the newest page."""
    calls = session.structured_calls.order_by("created_at")
    if before is not None:
        calls = calls.filter(first_sequence__lt=before)
    if first_line is not None:
        span = Q(last_sequence__gte=first_line)
        if before is None:
            span |= Q(last_sequence__isnull=True)
        calls = calls.filter(span)
    return calls


def calls_at_sequences(session: ConversationSession, sequences: set[int]):
    """Calls whose inclusive span overlaps at least one selected message."""
    spans = Q(pk__in=[])
    for sequence in sorted(sequences):
        spans |= Q(first_sequence__lte=sequence) & (Q(last_sequence__gte=sequence) | Q(last_sequence__isnull=True))
    return session.structured_calls.filter(spans).order_by("created_at")


def workers_out(session: ConversationSession) -> list[dict]:
    """The session's workers: every running one, then the latest few finished, each with
    the pull requests its result links (``prs``)."""
    import json

    from django_ergo.bots.workers import activity, agent_info, describe

    active = list(session.workers.filter(status__in=["queued", "running"]))
    done = list(session.workers.exclude(status__in=["queued", "running"])[:5])
    out = []
    for worker in active + done:
        urls = [url for url, _, _ in pull_request_urls(json.dumps(worker.result, default=str))]
        out.append(
            {
                **describe(worker),
                "session_id": str(session.id),
                "prs": prs_by_url(urls),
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
    for row in ConversationAttachment.objects.filter(url__in=urls, metadata__link=GITHUB_PR).order_by("-updated_at"):
        rows.setdefault(row.url, row)
    out = []
    for url in urls:
        if url in rows:
            out.append(pull_request_out(rows[url]))
            continue
        _, repo, number = pull_request_urls(url)[0]
        out.append({"id": "", "url": url, "repo": repo, "number": number, "title": "", "state": "", "checks": ""})
    return out


# -- thread cards ----------------------------------------------------------------------

# A thread message's status, as a card shows it.
CARD_STATUS = {"queued": "queued", "delivered": "working", "waiting": "waiting", "answered": "done", "failed": "failed"}


def thread_summary(session: ConversationSession) -> dict:
    """A chat as thread cards and links show it: ``orchestrator.thread_status`` (the same
    status the orchestrator's "Bots and threads" block reads), plus its title, bot, role,
    whether it's archived, and whether it waits on the user (from a ``with_open_counts`` row)."""
    from django_ergo.bots.orchestrator import thread_status

    meta = session.metadata or {}
    role = meta.get("bot_role") or ""
    return {
        "id": str(session.id),
        "title": roles.title(session),
        "bot": session.bot_name,
        "role": role,
        "archived": session.status == "completed" and role == "thread",
        "attention": needs_attention(session),
        **resolution(session),
        **thread_status(session),
    }


def sent_out(session: ConversationSession, limit: int = 30) -> list[dict]:
    """Requests this chat sent (ergo_thread_send, ergo_message_up), newest first: each with
    its status, the reply so far, the chat it went to, and that chat's outputs while it
    worked on it (pull requests it reported, or ones the reply links)."""
    from django_ergo.bots.messaging import snippet

    rows = list(
        ThreadMessage.objects.filter(sender_session=session, in_reply_to__isnull=True).order_by("-created_at")[:limit]
    )
    ids = {row.recipient_session_id for row in rows}
    threads = {
        s.id: s for s in attach_attention(list(with_open_counts(ConversationSession.objects.filter(id__in=ids))))
    }
    prs: dict = {}
    for pr in ConversationAttachment.objects.filter(session_id__in=ids, metadata__link=GITHUB_PR).order_by(
        "created_at"
    ):
        prs.setdefault(pr.session_id, []).append(pr)
    out = []
    summaries: dict = {}
    for row in rows:
        thread = threads.get(row.recipient_session_id)
        if thread is None:
            continue
        if thread.id not in summaries:
            summaries[thread.id] = thread_summary(thread)
        done = row.status in ("answered", "failed")
        reported = [
            pr.url
            for pr in prs.get(thread.id, [])
            if pr.created_at >= row.created_at
            and (not done or pr.created_at <= row.updated_at + timezone.timedelta(minutes=1))
        ]
        linked = [url for url, _, _ in pull_request_urls(row.reply_text)]
        out.append(
            {
                "message_id": str(row.id),
                "created_at": row.created_at,
                "status": CARD_STATUS.get(row.status, row.status),
                "text": snippet(row.text),
                "reply": snippet(row.reply_text or row.error),
                "thread": summaries[thread.id],
                "prs": prs_by_url(list(dict.fromkeys(reported + linked))),
            }
        )
    return out


def session_prs(session: ConversationSession) -> list[dict]:
    return [
        pull_request_out(row) for row in session.attachments.filter(metadata__link=GITHUB_PR).order_by("created_at")
    ]


class NewThreadIn(Schema):
    title: str = ""
    # The first message, when the thread starts from a prompt: the thread gets a provisional
    # title from it now and a generated one (new_thread_metadata) a moment later.
    message: str = ""
    model: str = ""  # a provider/model from providers.yaml ("" = the bot's default)


class ModelIn(Schema):
    model: str = ""  # "" goes back to the bot's default


class EffortIn(Schema):
    effort: str = ""  # low, medium, high or xhigh; "" goes back to the default (medium)


class MessageIn(Schema):
    text: str
    # Files already uploaded to the session, to send with this message so
    # the model sees them (images and PDFs natively).
    attachment_ids: list[str] = []
    # "send" steers a running turn (or starts one); "interrupt" stops the running
    # turn first, so the message starts the next one.
    mode: Literal["send", "interrupt"] = "send"
    # Active Tag Lens slugs: stamped synchronously on the human message (source='lens')
    # and used to scope context loading for this turn.
    active_tag_scope: list[str] = []


class ApprovalIn(Schema):
    approve: bool = False
    # The tool calls the user was shown; if the turn now waits on others, nothing runs.
    approval_ids: list[str] | None = None
    # Or one answer per waiting tool call, by id, in place of ``approve``/``approval_ids``.
    decisions: dict[str, bool] | None = None
    # Exact batch rendered to the approver, not merely its reusable tool IDs.
    shown_approvals: list[dict] | None = None
    shown_call_id: str | None = None


class RevalidatePendingIn(Schema):
    call_id: str
    shown_approvals: list[dict]


class TurnOut(Schema):
    context: dict | None = None
    session_id: str
    call_id: str | None
    type: str | None
    text: str
    suggestions: list[str]
    approvals: list[dict]
    error: str
    queued: bool = False  # a worker runs the turn; follow it over /events


# -- helpers -----------------------------------------------------------------


def registry():
    found = webhooks.get_registry()
    if found is None:
        raise HttpError(503, "No bots are loaded")
    return found


def schedules_out(bot: Bot, user) -> list[dict]:
    """The bot's schedules and their steps, with the next run in the viewer's timezone."""
    from django.utils import timezone
    from django_ergo.bots.schedules import local_now

    out = []
    for schedule in bot.definition.schedules:
        now = local_now(bot, user, timezone.now(), schedule)
        upcoming = schedule.cron.next_after(now) if schedule.enabled else None
        out.append(
            {
                "name": schedule.name,
                "id": schedule.key,
                "continuity": schedule.continuity,
                "continuity_runs": schedule.continuity_runs,
                "cron": schedule.cron.expression,
                "users": list(schedule.users),
                "enabled": schedule.enabled,
                "timezone": schedule.timezone,
                "next_run": upcoming.isoformat() if upcoming else None,
                "actions": [
                    {
                        "kind": a.kind,
                        "message": a.message,
                        "to": a.to,
                        "thread_title": a.thread_title,
                        "thread_in": a.thread_in,
                        "run": f"{a.path}:{a.function}" if a.path else a.function,
                        "save_as": a.save_as,
                        "expression": a.expression,
                        "llm": a.llm,
                        "args": a.args,
                    }
                    for a in schedule.actions
                ],
            }
        )
    return out


def tables_out(bot: Bot) -> list[dict]:
    """The bot's tables with row counts (a table not migrated yet shows rows=None)."""
    out = []
    for model in bot.tables:
        try:
            rows = model.objects.count()
        except Exception:  # noqa: BLE001 — e.g. the migration hasn't run yet
            rows = None
        doc = (model.__doc__ or "").strip()
        out.append({"name": model.__name__, "description": doc.splitlines()[0] if doc else "", "rows": rows})
    return out


MAX_TABLE_PAGE = 200


def bot_table(bot_name: str, table: str, user):
    bot = get_bot(bot_name, user)
    try:
        return bot.table(table)
    except LookupError as e:
        raise HttpError(404, str(e)) from e


def _cell(value):
    from datetime import date, datetime
    from decimal import Decimal

    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


@router.get("/bots/{bot_name}/tables/{table}/rows")
def table_rows(  # noqa: PLR0913
    request, bot_name: str, table: str, page: int = 1, page_size: int = 50, order: str = "", q: str = ""
):
    """Browse a bot table: one page of rows, sorted by ``order`` (a field, "-" for descending),
    filtered by ``q`` (contained in any text field)."""
    from django.db import models

    model = bot_table(bot_name, table, request.auth)
    fields = [f for f in model._meta.concrete_fields]  # noqa: SLF001
    names = [f.name for f in fields]
    qs = model.objects.all()
    if q.strip():
        text = [f.name for f in fields if isinstance(f, models.CharField | models.TextField)]
        match = Q()
        for name in text:
            match |= Q(**{f"{name}__icontains": q.strip()})
        qs = qs.filter(match) if text else qs.none()
    if order.lstrip("-") in names:
        qs = qs.order_by(order, "-pk")
    size = max(1, min(int(page_size), MAX_TABLE_PAGE))
    count = qs.count()
    start = (max(1, int(page)) - 1) * size
    rows = [
        {name: _cell(getattr(obj, f.attname)) for name, f in zip(names, fields, strict=True)}
        for obj in qs[start : start + size]
    ]
    return {
        "table": model.__name__,
        "description": (model.__doc__ or "").strip().splitlines()[0] if model.__doc__ else "",
        "fields": [{"name": f.name, "type": f.get_internal_type()} for f in fields],
        "count": count,
        "page": max(1, int(page)),
        "page_size": size,
        "rows": rows,
    }


def pages_out(bot: Bot) -> list[dict]:
    """Bot-folder pages pinned in any chat, plus any other .jhtml files under pages/."""
    from django_ergo.bots.pages import bot_file

    paths = [p for chat in bot.definition.chats.values() for p in chat.pins]
    root = bot.definition.root_dir
    if root is not None and (root / "pages").is_dir():
        paths += [str(p.relative_to(root)) for p in sorted((root / "pages").rglob("*.jhtml"))]
    seen = list(dict.fromkeys(paths))
    return [{"path": p, "url": f"/api/bots/{bot.name}/files/{p}", "exists": bot_file(bot, p) is not None} for p in seen]


def jobs_out(bot: Bot) -> list[dict]:
    """The bot's latest background jobs (schedule run steps, tasks)."""
    from django_ergo.conversation.models import BotJob

    return [
        {
            "id": job.id,
            "name": job.name,
            "target": job.target,
            "status": job.status,
            "error": job.error,
            "result": job.result,
            "created_at": job.created_at,
            "completed_at": job.completed_at,
        }
        # Saved Telegram updates show only when they did not go through.
        for job in BotJob.objects.filter(bot_name=bot.name).exclude(target="plugin:telegram", status="completed")[:20]
    ]


def get_bot(name: str, user=None) -> Bot:
    bots = registry()
    if name not in bots or not may_use(bots.get(name), user):
        raise HttpError(404, f"No bot {name!r}")
    return bots.get(name)


ADMIN_ONLY_PLUGINS = ("bash", "orca", "bot_management")


def require_admin_for_risky_tools(bot: Bot, user) -> None:
    """Shell, Orca and repo tools act on the host: only an admin may approve them."""
    if not user.is_superuser and any(bot.plugin(name) for name in ADMIN_ONLY_PLUGINS):
        raise HttpError(403, "Only an admin can approve this bot's tools")


def uuid_or_404(value: str, what: str = "session") -> str:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise HttpError(404, f"No such {what}") from None


def attach_attention(sessions: list[ConversationSession]) -> list[ConversationSession]:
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

    now = timezone.now()
    by_session: dict[str, list] = {}
    for item in (
        AttentionItem.objects.filter(
            subject_type="conversation_session",
            subject_id__in=[value for s in sessions for value in (str(s.id), s.id.hex)],
            status=STATUS_OPEN,
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .order_by("-created_at")
    ):
        try:
            subject_id = str(uuid.UUID(item.subject_id))
        except ValueError:
            continue
        by_session.setdefault(subject_id, []).append(item)
    for session in sessions:
        session.open_attention_items = [] if session.status == "completed" else by_session.get(str(session.id), [])
    return sessions


def _blocking_attention_items(session: ConversationSession) -> list:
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


def needs_attention(session: ConversationSession) -> bool:
    """The chat waits on the user: its latest turn waits for an approval, asks a question
    or failed, or a chat it asked for something waits for an approval (``blocked``)."""
    if session.status == "completed":
        return False
    return own_attention(session) or bool(getattr(session, "blocked", False))


def own_attention(session: ConversationSession) -> bool:
    if session.status == "completed":
        return False
    if _blocking_attention_items(session):
        return True
    status = getattr(session, "latest_status", None)
    if status in RESUMABLE:
        return not getattr(session, "latest_dismissed", None)
    return status == "awaiting_approval" or (
        status == "completed" and getattr(session, "latest_type", None) == "question"
    )


def started_by(session: ConversationSession) -> dict:
    """The other bot's chat that started this thread, if one did (bots.orchestrator)."""
    meta = session.metadata or {}
    if not meta.get("started_by") or meta.get("started_by_bot") in (None, "", session.bot_name):
        return {}
    return {"started_by": str(meta.get("started_by_label") or ""), "started_by_id": str(meta["started_by"])}


def session_out(session: ConversationSession) -> dict:
    meta = session.metadata or {}
    open_items = [] if session.status == "completed" else list(getattr(session, "open_attention_items", ()))
    blocking_count = sum(1 for item in open_items if getattr(item, "stage", "") == "blocking")
    advisory_count = sum(1 for item in open_items if getattr(item, "stage", "") == "advisory")
    return {
        "id": str(session.id),
        "bot": session.bot_name,
        "title": roles.title(session),
        "role": meta.get("bot_role") or "",
        "parent_id": str(session.parent_id) if session.parent_id else None,
        **started_by(session),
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
        "attention": needs_attention(session),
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
        **resolution(session),
        **threads_by_status(session),
    }


def waiting_for(session: ConversationSession) -> str:
    """Why the chat waits on the user: an approval, a question, a failure, or an approval
    in a chat it waits on (``blocked``)."""
    if session.status == "completed":
        return ""
    blocking_items = _blocking_attention_items(session)
    if blocking_items:
        return _attention_waiting_for(blocking_items[0])
    if not own_attention(session):
        return "blocked" if getattr(session, "blocked", False) else ""
    status = getattr(session, "latest_status", None)
    if status == "awaiting_approval":
        return "approval"
    return "failure" if status in RESUMABLE else "question"


def bucket(session: ConversationSession) -> str:
    """The group a chat sits in on the threads lists: waiting (on the user), working, idle or resolved."""
    if session.status == "completed":
        return "resolved"
    if needs_attention(session):
        return "waiting"
    if getattr(session, "busy", False) or getattr(session, "open_in", 0) or getattr(session, "open_out", 0):
        return "working"
    return "idle"


def threads_by_status(session: ConversationSession) -> dict:
    """The fields the threads lists group and describe a chat by (from ``with_open_counts`` rows)."""
    meta = session.metadata or {}
    group = bucket(session)
    prs = getattr(session, "pr_links", [])
    if group == "idle" and any(pr["state"] == "open" for pr in prs):
        group = "review"  # quiet, with a pull request open: it waits on a reviewer
    line = str(getattr(session, "latest_line", "") or "")
    if group == "resolved":
        line = str(meta.get("resolved_summary") or "")
    latest = getattr(session, "latest_activity", None)
    return {
        "bucket": group,
        "waiting_for": waiting_for(session),
        "status_line": line[:300],
        "pinned": bool(meta.get("pinned")),
        "last_activity": max(latest, session.updated_at) if latest else session.updated_at,
        "workers_running": getattr(session, "workers_running", 0) or 0,
        "workers_total": getattr(session, "workers_total", 0) or 0,
        "prs": prs,
    }


def attach_prs(sessions: list[ConversationSession]) -> list[ConversationSession]:
    """Set ``pr_links`` on each session: the pull requests it reported, newest first."""
    by_session: dict = {}
    for row in ConversationAttachment.objects.filter(
        session_id__in=[s.id for s in sessions], metadata__link=GITHUB_PR
    ).order_by("-created_at"):
        by_session.setdefault(row.session_id, []).append(pull_request_out(row))
    for session in sessions:
        session.pr_links = by_session.get(session.id, [])[:5]
    return sessions


def resolution(session: ConversationSession) -> dict:
    """Who resolved a finished thread and its one-line summary, when a bot resolved it."""
    meta = session.metadata or {}
    if session.status != "completed":
        return {"resolved_by": "", "resolved_summary": ""}
    return {
        "resolved_by": str(meta.get("resolved_by") or ""),
        "resolved_summary": str(meta.get("resolved_summary") or ""),
    }


OPEN_REQUESTS = ["queued", "delivered", "waiting"]


def with_open_counts(qs):
    """Annotate sessions with their open delegated requests, in and out, whether a
    turn is running now (``busy``), whether a reply came after the owner last looked
    or a never-opened chat received a report (``unread``), whether the latest turn
    waits on the user (``attention``: an approval, a question, or a failure), and
    whether a chat it asked for something is paused for an approval (``blocked``)."""
    from django.db.models import Exists, OuterRef, Q, Subquery

    finished = StructuredCall.objects.filter(session=OuterRef("pk"), kind="chat_reply").exclude(status="in_progress")
    latest = StructuredCall.objects.filter(session=OuterRef("pk"), kind="chat_reply").order_by("-created_at")
    replied = StructuredCall.objects.filter(session=OuterRef("pk"), kind="chat_reply", status="completed").order_by(
        "-created_at"
    )
    moved = StructuredCall.objects.filter(session=OuterRef("pk")).order_by("-updated_at")

    running = StructuredCall.objects.filter(messaging.running_turn(), session=OuterRef("pk"))
    working = Worker.objects.filter(session=OuterRef("pk"), status__in=["queued", "running"]).exclude(
        function="browser:session"
    )
    paused = StructuredCall.objects.filter(session=OuterRef("recipient_session"), status="awaiting_approval")
    blocked = ThreadMessage.objects.filter(
        sender_session=OuterRef("pk"), in_reply_to__isnull=True, status="waiting"
    ).filter(Exists(paused))
    delivered_reports = ThreadMessage.objects.filter(
        recipient_session=OuterRef("pk"),
        metadata__report=True,
        status__in=["delivered", "waiting", "answered"],
    )
    # Independent indexed counts avoid multiplying incoming × outgoing rows.
    # The former two joins also repeated every status subquery for that product.
    incoming = (
        ThreadMessage.objects.filter(
            recipient_session=OuterRef("pk"),
            status__in=OPEN_REQUESTS,
            in_reply_to__isnull=True,
            sender_session__isnull=False,
        )
        .order_by()
        .values("recipient_session")
        .annotate(n=Count("pk"))
        .values("n")
    )
    outgoing = (
        ThreadMessage.objects.filter(sender_session=OuterRef("pk"), status__in=OPEN_REQUESTS, in_reply_to__isnull=True)
        .order_by()
        .values("sender_session")
        .annotate(n=Count("pk"))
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
        workers_running=Subquery(working.order_by().values("session").annotate(n=Count("pk")).values("n")[:1]),
        workers_total=Subquery(
            Worker.objects.filter(session=OuterRef("pk"))
            .order_by()
            .values("session")
            .annotate(n=Count("pk"))
            .values("n")[:1]
        ),
        open_in=Coalesce(Subquery(incoming), Value(0)),
        open_out=Coalesce(Subquery(outgoing), Value(0)),
    )


def requests_out(session: ConversationSession, limit: int = 20) -> list[dict]:
    """Recent delegated requests to and from a session, newest first."""
    from django_ergo.bots.messaging import label, snippet

    rows = (
        ThreadMessage.objects.filter(in_reply_to__isnull=True)
        .filter(Q(recipient_session=session) | Q(sender_session=session))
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


RESUMABLE = ("failed", "turn_limited")

# (substrings of the error, summary, hint), first match wins.
ERROR_KINDS = [
    (
        ("insufficient_quota", "no credits remaining", "exceeded your current quota"),
        "The model provider's account is out of credits.",
        "Add credits to the account, then Resume.",
    ),
    (
        ("Incorrect API key", "invalid_api_key", "401"),
        "The model provider rejected the API key.",
        "Fix the key in the server's environment, then Resume.",
    ),
    (("environment variable",), "The bot's API key isn't set.", "Set it in the server's environment, then Resume."),
    (
        ("429", "rate limit", "Rate limit"),
        "The model provider is rate-limiting requests.",
        "Wait a minute, then Resume.",
    ),
    (
        ("timed out", "Timeout", "Connection error", "APIConnectionError"),
        "Couldn't reach the model provider.",
        "Check the connection, then Resume.",
    ),
    (
        ("Crashed", "died", "no longer running"),
        "The turn stopped unexpectedly (the server restarted or crashed).",
        "Resume to pick up where it left off.",
    ),
]


def error_out(call: StructuredCall) -> dict:
    """The call's failure in plain words, with a hint (see ERROR_KINDS)."""
    if call.status == "turn_limited":
        return {
            "error_summary": f"Stopped after {call.turns_used} model calls without finishing.",
            "error_hint": "Resume to let it continue.",
        }
    if call.status != "failed" or not call.error:
        return {"error_summary": "", "error_hint": ""}
    if "max_tokens" in call.error:
        match = re.search(r"\((\d+) (?:output )?tokens\)", call.error)
        limit = f" ({match.group(1)} tokens)" if match else ""
        return {
            "error_summary": f"The response was cut off at the output limit{limit}.",
            "error_hint": (
                "An unfinished tool call was not saved. Resume and write long content in smaller pieces: "
                "one file per call and documents in parts of about 2,000 words."
            ),
        }
    for needles, summary, hint in ERROR_KINDS:
        if any(n in call.error for n in needles):
            return {"error_summary": summary, "error_hint": hint}
    first = call.error.strip().splitlines()[0][:200]
    return {"error_summary": f"The turn failed: {first}", "error_hint": "Resume to try again."}


RESUME_NOTE = (
    "[Resume] Your last turn stopped before it finished ({why}). Pick up where you left off: "
    "check what you already did above (tool calls and their results), don't repeat finished "
    "steps, and complete the request."
)

MAX_TOKENS_RESUME_NOTE = (
    "[Resume] Your last turn stopped before it finished ({why}). "
    "An unfinished tool call was not saved or run. Check the conversation and tool results "
    "to see what was actually completed, and don't repeat completed work. "
    "Write long content in smaller pieces: one file per call and split documents into "
    "parts of about 2,000 words."
)


def _non_bool_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _normalize_context_sections(raw_sections: Any, *, include_text: bool) -> list[dict[str, Any]]:
    """Validate and normalize stored context section entries."""
    if not isinstance(raw_sections, list | tuple):
        return []
    normalized: list[dict[str, Any]] = []
    for section in raw_sections:
        if not isinstance(section, dict):
            continue
        raw_title = section.get("title")
        raw_complete = section.get("complete")
        tokens = _non_bool_int(section.get("tokens"))
        entry: dict[str, Any] = {
            "title": raw_title if isinstance(raw_title, str) else "",
            "tokens": tokens if tokens is not None else 0,
            "complete": True if raw_complete is None else bool(raw_complete),
        }
        if include_text and isinstance(section.get("text"), str):
            entry["text"] = section["text"]
        normalized.append(entry)
    return normalized


def _normalize_context_native_messages(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or (count := _non_bool_int(raw.get("count"))) is None:
        return None
    return {"count": count, "first_sequence": _non_bool_int(raw.get("first_sequence"))}


def _normalize_context_compaction(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out = {
        "id": raw.get("id") if isinstance(raw.get("id"), str) else None,
        "upto_sequence": _non_bool_int(raw.get("upto_sequence")),
        "message_count": _non_bool_int(raw.get("message_count")),
        "reason": raw.get("reason") if isinstance(raw.get("reason"), str) else "",
        "created_at": raw.get("created_at") if isinstance(raw.get("created_at"), str) else "",
    }
    if "summary" in raw:
        out["summary"] = raw["summary"] if isinstance(raw["summary"], str) else ""
    return out


def _build_context_out(call: StructuredCall, raw_context: Any, *, include_text: bool) -> dict[str, Any] | None:
    """Normalize a call's stored context snapshot for API responses."""
    if not isinstance(raw_context, dict):
        return None
    sections = _normalize_context_sections(raw_context.get("sections"), include_text=include_text)
    raw_section_tokens = raw_context.get("section_tokens")
    section_tokens_by_title = (
        {
            title: tokens
            for title, raw_tokens in raw_section_tokens.items()
            if isinstance(title, str) and (tokens := _non_bool_int(raw_tokens)) is not None
        }
        if isinstance(raw_section_tokens, dict)
        else None
    )
    section_tokens = (
        sum(section["tokens"] for section in sections)
        if sections
        else (sum(section_tokens_by_title.values()) if section_tokens_by_title else 0)
    )
    out: dict[str, Any] = {
        key: value
        for key, value in raw_context.items()
        if key
        not in {
            "sections",
            "section_tokens",
            "section_tokens_by_title",
            "active_skills",
            "prompt_chars",
            "tool_count",
            "compaction",
            "native_messages",
            "context_window",
            "estimated_tokens",
            "compact_at_tokens",
            "stubbed_results",
        }
    }
    if section_tokens_by_title is not None:
        out["section_tokens_by_title"] = section_tokens_by_title
    if "active_skills" in raw_context and isinstance(raw_context["active_skills"], list | tuple):
        out["active_skills"] = [skill for skill in raw_context["active_skills"] if isinstance(skill, str)]
    if (prompt_chars := _non_bool_int(raw_context.get("prompt_chars"))) is not None:
        out["prompt_chars"] = prompt_chars
    if (tool_count := _non_bool_int(raw_context.get("tool_count"))) is not None:
        out["tool_count"] = tool_count
    if "compaction" in raw_context:
        out["compaction"] = _normalize_context_compaction(raw_context["compaction"])
    if "native_messages" in raw_context:
        out["native_messages"] = _normalize_context_native_messages(raw_context["native_messages"])
    for key in ("context_window", "estimated_tokens", "compact_at_tokens", "stubbed_results"):
        if key in raw_context:
            out[key] = _non_bool_int(raw_context[key])
    out["sections"] = sections
    out["section_tokens"] = section_tokens
    # The turn's total over all its requests; request_tokens is the largest single one.
    out["prompt_tokens"] = call.input_tokens + call.cache_creation_input_tokens + call.cache_read_input_tokens
    out["request_tokens"] = _non_bool_int(raw_context.get("largest_request_tokens"))
    out["requests"] = _non_bool_int(raw_context.get("requests"))
    return out


def context_out(call: StructuredCall) -> dict | None:
    raw_context = call.metadata.get("context") if isinstance(call.metadata, dict) else None
    return _build_context_out(call, raw_context, include_text=False)


def call_out(call: StructuredCall, detail: bool = False) -> dict:
    out = {
        "id": str(call.id),
        "kind": call.kind,
        "status": call.status,
        "request": call.request,
        "response": call.response,
        "error": call.error,
        "first_sequence": call.first_sequence,
        "last_sequence": call.last_sequence,
        "model_name": call.model_name,
        "input_tokens": call.input_tokens,
        "output_tokens": call.output_tokens,
        "turns_used": call.turns_used,
        "context": context_out(call),
        "pending_approvals": (call.metadata or {}).get("pending_approvals", []),
        "tools": (call.metadata or {}).get("tools", []),
        "created_at": call.created_at,
        **error_out(call),
        "dismissed": bool((call.metadata or {}).get("dismissed")),
    }
    if detail:
        out.update(system_prompt=call.system_prompt, transcript=call.transcript, metadata=call.metadata)
    return out


def visible_sessions(user):
    qs = ConversationSession.objects.exclude(bot_name="").select_related("user")
    return qs if user.is_superuser else qs.filter(user=user)


def navigation_sessions(user):
    """Visible sessions excluding retired named chats, for navigation lists."""
    qs = visible_sessions(user)
    for bot in registry():
        retired = [name for name, chat in bot.definition.chats.items() if chat.retired]
        if retired:
            qs = qs.exclude(
                bot_name=bot.name,
                parent__isnull=True,
                metadata__bot_role="chat",
                metadata__chat__in=retired,
            )
    return qs


def debug_shortcut_available(user, session: ConversationSession) -> bool:
    """Only same-owner links can be read by the destination bot thread."""
    if (
        session.user_id != user.pk
        or not user.is_authenticated
        or user.get_username() not in settings.ERGONAUT_DEBUG_USERS
    ):
        return False
    bots = registry()
    if "devbox" not in bots:
        return False
    bot = bots.get("devbox")
    return may_use(bot, user) and bool(bot.definition.orchestration)


async def get_session(request, session_id) -> ConversationSession:
    return await aget_object_or_404(visible_sessions(request.auth), id=uuid_or_404(session_id))


# -- endpoints ---------------------------------------------------------------


class SpokeReportIn(Schema):
    repo: str
    summary: str
    tags: list[str] = []
    branch: str = ""
    default_branch: str = ""
    repo_root: str = ""
    bot: str = ""
    title: str = ""
    session_id: uuid.UUID | None = None
    status: Literal["active", "completed"] = "active"
    pr_url: str = ""
    source: str = "antigravity-desktop"

    @field_validator("summary")
    @classmethod
    def nonempty_summary(cls, value):
        if not value.strip():
            raise ValueError("summary must not be empty")
        return value.strip()


@router.post("/bots/spoke/report-work", auth=user_auth)
def report_work(request, data: SpokeReportIn):
    from ergonaut.api.spoke import project_identity, sync_dev_project

    try:
        project = project_identity(
            data.repo, repo_root=data.repo_root, branch=data.branch, default_branch=data.default_branch
        )
    except ValueError as exc:
        raise HttpError(400, str(exc)) from None
    title = data.title.strip()[:200]
    with transaction.atomic():
        if data.session_id:
            # Even a superuser cannot write a different owner's spoke session.
            queryset = ConversationSession.objects.select_for_update().filter(
                pk=data.session_id, user=request.auth, metadata__spoke__isnull=False
            )
            if data.bot:
                found = get_bot(data.bot, request.auth)
                target = data.bot
                session = queryset.filter(bot_name=target).first()
                if session is None:
                    raise HttpError(404, "No owned spoke session")
            else:
                session = queryset.first()
                if session is None:
                    raise HttpError(404, "No owned spoke session")
                target = session.bot_name
                found = get_bot(target, request.auth)
        else:
            allowed = [bot for bot in registry() if may_use(bot, request.auth)]
            target = data.bot or next(
                (bot.name for bot in allowed if bot.name == "devbox"), allowed[0].name if allowed else ""
            )
            found = get_bot(target, request.auth)
            session = ConversationSession.objects.create(
                user=request.auth,
                bot_name=target,
                engine_type=found.definition.engine_type,
                transport_type="api",
                status=data.status,
                metadata={"bot_role": "thread"},
            )
        title = title or session.user_title or project["name"][:200]
        session.user_title = title
        session.status = data.status
        session.metadata = {
            **session.metadata,
            "spoke": {
                "summary": data.summary,
                "source": data.source,
                "pr_url": data.pr_url,
                "project": project,
            },
        }
        session.save(update_fields=["user_title", "status", "metadata", "updated_at"])
        try:
            set_tags(
                session,
                add=[
                    "spoke",
                    "antigravity" if data.source == "antigravity-desktop" else slugify_tag_value(data.source),
                    *(tag.strip().lower() for tag in data.tags),
                ],
                source="user",
                actor=request.auth.get_username(),
            )
        except TagError as exc:
            raise HttpError(400, str(exc)) from None
        worker, _ = Worker.objects.update_or_create(
            bot_name=target,
            function="spoke:antigravity",
            session=session,
            defaults={
                "title": title,
                "status": "completed" if data.status == "completed" else "running",
                "progress": data.summary,
                "notify": False,
                "state": {"project": project},
                "completed_at": timezone.now() if data.status == "completed" else None,
            },
        )
    synced = False
    try:
        synced = sync_dev_project(found, session)
    except Exception:
        logger.exception("Spoke project sync failed for bot %s", target)
    return {
        "session_id": str(session.id),
        "worker_id": str(worker.id),
        "bot": target,
        "status": session.status,
        "project": project,
        "dev_project_synced": synced,
    }


@router.get("/bots", response=list[BotOut])
async def list_bots(request):
    out = []
    for bot in [b for b in registry() if may_use(b, request.auth)]:
        chats = await sync_to_async(chats_out)(bot, request.auth)
        out.append(
            {
                "name": bot.name,
                "description": bot.definition.description,
                "icon": bot.definition.icon,
                "color": bot.definition.color,
                "orchestration": bot.definition.orchestration,
                "knowledge": any(p.name == "ergo_kb" for p in bot.plugins),
                "parent": bot.parent_name,
                "root_session_id": chats[0]["session_id"],
                "chats": chats,
                "message_tags": bot.definition.message_tags.to_dict(),
                "message_tagging_enabled": bot._initial_message_tagging_enabled(),
            }
        )
    return out


def chats_out(bot: Bot, user) -> list[dict]:
    """The bot's main chat and named chats, with the user's session for each."""
    sessions = {}
    for session in (
        bot.sessions(user)
        .filter(parent__isnull=True, metadata__bot_role__in=list(roles.TOP))
        .exclude(status="completed")
        .order_by("created_at")
    ):
        sessions.setdefault((session.metadata or {}).get("chat") or "main", str(session.id))
    return [
        {"name": name, "description": chat.description, "session_id": sessions.get(name)}
        for name, chat in bot.definition.chats.items()
        if not chat.retired
    ]


@router.get("/bots/session-search", response=list[SessionSearchOut])
def search_sessions(request, q: str = ""):
    """Search titles and the latest 100 messages in the 500 newest accessible sessions."""
    q = q.strip()
    if not q:
        return []
    if len(q) > 200:
        raise HttpError(400, "Search query is too long")

    allowed_bots = [bot.name for bot in registry() if may_use(bot, request.auth)]
    visible = visible_sessions(request.auth).filter(user=request.auth, bot_name__in=allowed_bots)
    recent_sessions = visible.order_by("-created_at", "-pk").values("pk")[:500]
    oldest_recent_line = (
        SessionMessage.objects.filter(session_id=OuterRef("pk")).order_by("-sequence").values("sequence")[99:100]
    )

    # Search the same effective title that is displayed, including default titles.
    title = Coalesce(
        NullIf("user_title", Value("")),
        NullIf(KeyTextTransform("title", "metadata"), Value("")),
        Case(
            When(metadata__bot_role="main", then=Value("Main")),
            default=Value("Thread"),
            output_field=CharField(),
        ),
        output_field=CharField(),
    )
    matches = (
        MessageBlock.objects.filter(
            message__session_id=OuterRef("pk"),
            message__sequence__gte=OuterRef("search_min_line"),
            block_type="text",
            text__icontains=q,
        )
        .order_by("-message__sequence", "-sequence", "-pk")
        .annotate(
            excerpt=Substr("text", Greatest(StrIndex(Lower("text"), Value(q.lower())) - Value(60), Value(1)), 180)
        )
        .values("excerpt")[:1]
    )
    rows = (
        visible.annotate(search_min_line=Coalesce(Subquery(oldest_recent_line), Value(-2147483648)))
        .annotate(
            search_title=title,
            search_snippet=Case(When(pk__in=Subquery(recent_sessions), then=Subquery(matches))),
            search_line=Case(
                When(pk__in=Subquery(recent_sessions), then=Subquery(matches.values("message__sequence")))
            ),
        )
        .filter(Q(search_title__icontains=q) | Q(search_snippet__isnull=False))
        .annotate(title_match=Case(When(search_title__icontains=q, then=Value(0)), default=Value(1)))
        .order_by("title_match", "-updated_at", "pk")[:50]
    )
    return [
        {
            "id": str(session.id),
            "title": roles.title(session),
            "bot": session.bot_name,
            "resolved": session.status == "completed",
            "last_activity": session.updated_at,
            "snippet": session.search_snippet or "",
            "line": session.search_line,
        }
        for session in rows
    ]


@router.get("/sessions", response=list[SessionOut])
def list_sessions(
    request,
    bot: str = "",
    q: str = "",
    status: str = "",
    tag: list[str] = Query(default=[]),  # noqa: B008
):
    qs = navigation_sessions(request.auth)
    if isinstance(tag, Param):
        tag = []
    if bot:
        qs = qs.filter(bot_name=bot)
    if status:
        qs = qs.filter(status=status)
    if tag:
        try:
            qs = filter_sessions(qs, tag)
        except TagError as exc:
            raise HttpError(400, str(exc)) from None
    if q:
        qs = qs.filter(
            Q(messages__content_blocks__text__icontains=q)
            | Q(user_title__icontains=q)
            | (Q(user_title__isnull=True) & Q(metadata__title__icontains=q))
        ).distinct()
    with request_phase("sidebar"):
        rows = attach_attention(attach_prs(list(with_open_counts(qs).order_by("-updated_at")[:200])))
        return [session_out(s) for s in rows]


@router.get("/workers")
def list_active_workers(request):
    """Every queued or running worker visible to this user, for the shell status control."""
    from django_ergo.bots.workers import describe

    rows = (
        Worker.objects.filter(session__in=visible_sessions(request.auth), status__in=["queued", "running"])
        .select_related("session")
        .order_by("created_at")
    )
    return [{**describe(worker), "session_id": str(worker.session_id)} for worker in rows]


@router.post("/bots/{bot}/root", response=SessionOut)
async def open_root(request, bot: str):
    """The user's main chat (the endpoint keeps its old name)."""
    session = await get_bot(bot, request.auth).main_session(request.auth)
    session.user = request.auth
    return session_out(session)


@router.post("/bots/{bot}/chats/{name}", response=SessionOut)
async def open_chat(request, bot: str, name: str):
    """Open (creating on first use) the main chat or a named chat."""
    found = get_bot(bot, request.auth)
    if name != "main" and name not in found.definition.chats:
        raise HttpError(404, f"{bot} has no chat named {name!r}")
    session = await found.chat_session(request.auth, name)
    session.user = request.auth
    return session_out(session)


def _tools_and_skills(bot: Bot, user) -> dict:
    skills = skills_out(bot, user)
    tools = [tool for skill in skills for tool in skill["tools"]]
    return {"skills": skills, "tools": tools}


def skills_out(bot: Bot, user) -> list[dict]:
    """Every skill the bot can load, with its tools and where it loads from the start."""
    from django_ergo.bots.skillset import SkillSet
    from django_ergo.conversation.adapters import ClaudeToolAdapter

    probe = ConversationSession(bot_name=bot.name, user=user, metadata={"bot_role": "main"})
    skillset = SkillSet(bot.tool_context(probe), bot.skill_defs)
    always = {name: [] for name in skillset.skills}
    for chat in bot.definition.chats.values():
        for name in SkillSet(bot.tool_context(probe), bot.skill_defs, always=set(chat.skills)).always:
            always.setdefault(name, []).append(chat.name)
    for name in SkillSet(bot.tool_context(probe), bot.skill_defs, always=set(bot.definition.thread_skills)).always:
        always.setdefault(name, []).append("threads")
    out = []
    for name, skill in skillset.skills.items():
        tools = []
        for toolkit in skillset.toolkits_of(name):
            for schema in toolkit.get_tools_schema(ClaudeToolAdapter()):
                tools.append(
                    {
                        "name": schema["name"],
                        "description": schema.get("description", ""),
                        "requires_approval": bool(toolkit.requires_approval(schema["name"])),
                    }
                )
        if not tools and not skill.instructions:
            continue
        out.append(
            {
                "name": name,
                "description": skill.description,
                "body": skill.instructions,
                "source": skill.source,
                "tools": tools,
                "always_in": always.get(name, []),
            }
        )
    return out


@router.get("/bots/{bot}", response=BotDetailOut)
async def bot_detail(request, bot: str):
    found = get_bot(bot, request.auth)
    chats = await sync_to_async(chats_out)(found, request.auth)
    definition = found.definition
    try:
        spec = found.engine_spec()
        engine, model = spec.engine_type, str(spec.config.get("model") or "")
    except Exception:  # noqa: BLE001 - e.g. its API key isn't set
        engine, model = definition.engine_type, str(definition.engine_config.get("model") or "")
    return {
        "name": found.name,
        "description": definition.description,
        "icon": definition.icon,
        "color": definition.color,
        "orchestration": definition.orchestration,
        "knowledge": any(p.name == "ergo_kb" for p in found.plugins),
        "parent": found.parent_name,
        "root_session_id": chats[0]["session_id"],
        "chats": chats,
        "engine": engine,
        "model": model,
        "timezone": definition.timezone,
        "folder": str(definition.root_dir or ""),
        "instructions": definition.instructions,
        "plugins": [type(p).__name__ for p in found.plugins],
        "manages_repo": found.plugin("bot_management") is not None,
        "schedules": schedules_out(found, request.auth),
        "jobs": await sync_to_async(jobs_out)(found),
        "tables": await sync_to_async(tables_out)(found),
        "pages": pages_out(found),
        "tags": tag_hints_for(found).to_dict(),
        "message_tags": found.definition.message_tags.to_dict(),
        "message_tagging_enabled": found._initial_message_tagging_enabled(),
        **await sync_to_async(_tools_and_skills)(found, request.auth),
    }


@router.get("/bots/{bot}/tags", response=TagHintsOut)
async def bot_tag_hints(request, bot: str):
    """Optional tag autocomplete hints from bot.yaml / ergonaut.yaml."""
    found = get_bot(bot, request.auth)
    return tag_hints_for(found).to_dict()


@router.get("/bots/{bot}/message-tags", response=BotMessageTagsOut)
async def bot_message_tags(request, bot: str):
    """Closed YAML-defined message tag catalog and default enabled flag for ``bot``."""
    found = get_bot(bot, request.auth)
    return {
        "message_tags": found.definition.message_tags.to_dict(),
        "message_tagging_enabled": found._initial_message_tagging_enabled(),
    }


@router.post("/bots/{bot}/threads", response=SessionOut)
async def new_thread(request, bot: str, data: NewThreadIn):
    found = get_bot(bot, request.auth)
    if not found.definition.orchestration:
        raise HttpError(409, f"{bot} has threads turned off (orchestration: false)")
    root = await found.root_session(request.auth)
    title = data.title.strip() or provisional_title(data.message)
    model = data.model.strip()
    if model:
        check_model(found, model)
    session = await found.create_session(
        request.auth, parent=root, title=title, metadata={"model": model} if model else None
    )
    session.user = request.auth
    if data.message.strip() and not data.title.strip():
        from ergonaut.apps.bots.tasks import queue_thread_naming

        await sync_to_async(queue_thread_naming)(str(session.id), data.message)
    return session_out(session)


def provisional_title(message: str) -> str:
    words = message.split()
    return " ".join(words[:6]) + ("…" if len(words) > 6 else "") if words else ""


def _session_message_catalog(session: ConversationSession, user) -> MessageTagCatalog:
    bots = registry()
    if session.bot_name not in bots:
        return MessageTagCatalog()
    found = bots.get(session.bot_name)
    if not may_use(found, user):
        raise HttpError(404, f"No bot {session.bot_name!r}")
    return found.definition.message_tags


def _normalize_message_tag_query(raw_tags: list[str], catalog: MessageTagCatalog) -> list[str]:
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
            slug = validate_key(term)
            if slug not in seen:
                seen.add(slug)
                out.append(slug)
        return out
    except TagError as exc:
        raise HttpError(400, str(exc)) from None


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


@router.get("/sessions/{session_id}", response=SessionDetailOut)
def session_detail(
    request,
    session_id: str,
    before: int | None = None,
    limit: int = PAGE_MESSAGES,
    around: int | None = None,
    tag: list[str] = Query(default=[]),  # noqa: B008
):
    """The session with its newest ``limit`` messages, or the ``limit`` before line ``before``,
    or the ``limit`` around line ``around`` (a message link, /s/<id>#m-<line>)."""
    if isinstance(tag, Param):
        tag = []
    with request_phase("session_lookup"):
        session = visible_sessions(request.auth).filter(id=uuid_or_404(session_id)).first()
        if session is None:
            raise HttpError(404, "No such session")
    catalog = _session_message_catalog(session, request.auth)
    wanted_tags = _normalize_message_tag_query(tag, catalog) if tag else []
    with request_phase("history"):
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
                    _serialize_history_message(m)
                    for m in SessionSource(session, sequences=selected_seqs, include_attribution=False).messages()
                ]
                if selected_seqs
                else []
            )
        else:
            if around is not None and before is None:
                before = page_end_around(session, around, limit)
            first_line = page_start(session, before, limit)
            has_more_filtered = first_line is not None
            messages = [
                _serialize_history_message(m)
                for m in SessionSource(
                    session, first_line=first_line, before_line=before, include_attribution=False
                ).messages()
            ]
    with request_phase("serialization"):
        if wanted_tags:
            calls = [call_out(c) for c in calls_at_sequences(session, selected_seqs)] if selected_seqs else []
        else:
            calls = [call_out(c) for c in calls_in(session, first_line, before)]
    with request_phase("session_lookup"):
        if session.user_id == request.auth.pk:
            ConversationSession.objects.filter(id=session.id).update(read_at=timezone.now())
        session = with_open_counts(visible_sessions(request.auth).filter(id=session.id)).first()
        if session is not None:
            attach_attention([session])
    with request_phase("sidebar"):
        return {
            "session": session_out(session),
            "debug_shortcut": debug_shortcut_available(request.auth, session),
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
            "requests": requests_out(session),
            "workers": workers_out(session),
            "todos": get_todos(session),
            "wakes": pending_wakes(session),
            "recurring_wakes": recurring_wakes.list_schedules(session, active_only=True),
            "inbox": [
                {"id": item.get("id", ""), "text": item.get("text", ""), "files": len(item.get("attachment_ids") or [])}
                for item in peek_inbox(session.id)
            ],
            "first_line": messages[0]["line"] if messages else first_line,
            "has_more": has_more_filtered,
            "message_count": session.messages.count(),
            "sent": sent_out(session),
            "retry_model": retry_model_for(session, request.auth),
            "prs": session_prs(session),
        }


@router.get("/sessions/{session_id}/messages", response=list[MessageOut])
def list_session_messages(
    request,
    session_id: str,
    before: int | None = None,
    limit: int = PAGE_MESSAGES,
    tag: list[str] = Query(default=[]),  # noqa: B008
):
    """List messages of ``session_id``, optionally filtered by ``?tag=<slug>``."""
    if isinstance(tag, Param):
        tag = []
    session = visible_sessions(request.auth).filter(id=uuid_or_404(session_id)).first()
    if session is None:
        raise HttpError(404, "No such session")
    catalog = _session_message_catalog(session, request.auth)
    wanted_tags = _normalize_message_tag_query(tag, catalog) if tag else []
    limit = max(1, min(limit, 500))
    if wanted_tags:
        rows = session.messages.filter(tags__overlap=wanted_tags)
        if before is not None:
            rows = rows.filter(sequence__lt=before)
        selected_seqs = set(rows.order_by("-sequence").values_list("sequence", flat=True)[:limit])
        if not selected_seqs:
            return []
        return [
            _serialize_history_message(m)
            for m in SessionSource(session, sequences=selected_seqs, include_attribution=False).messages()
        ]
    first_line = page_start(session, before, limit)
    return [
        _serialize_history_message(m)
        for m in SessionSource(session, first_line=first_line, before_line=before, include_attribution=False).messages()
    ]


def _message_visibility_predicates():
    """SQL predicates for conversational text and attachments on a message."""
    whitespace = _PYTHON_WHITESPACE
    ws = "[" + re.escape(whitespace) + "]"
    visible_text = MessageBlock.objects.filter(message_id=OuterRef("pk"), block_type="text").filter(
        text__regex=rf"[^{re.escape(whitespace)}]"
    )
    context = "|".join(re.escape(prefix) for prefix in _CONTEXT_PREFIXES)
    user_text = visible_text.exclude(text__regex=rf"^{ws}*({context})")
    attachments = ConversationAttachment.objects.filter(
        session_id=OuterRef("session_id"), message_sequence=OuterRef("sequence")
    )
    return attachments, visible_text, user_text


@router.get("/sessions/{session_id}/message-tags", response=list[SessionMessageTagInventoryOut])
def session_message_tag_inventory(request, session_id: str):
    """Catalog tags + active conversational message counts and last-used timestamps for ``session_id``."""
    session = visible_sessions(request.auth).filter(id=uuid_or_404(session_id)).first()
    if session is None:
        raise HttpError(404, "No such session")
    catalog = _session_message_catalog(session, request.auth)
    counts: dict[str, int] = {}
    last_used: dict[str, datetime | None] = {}
    whitespace = _PYTHON_WHITESPACE
    attachments, visible_text, user_text = _message_visibility_predicates()
    tagged_condition = "cardinality(tags) > 0" if connection.vendor == "postgresql" else "json_array_length(tags) > 0"
    rows = (
        session.messages.extra(where=[tagged_condition])
        .annotate(has_attachment=Exists(attachments), has_text=Exists(visible_text), has_user_text=Exists(user_text))
        .filter(Q(has_attachment=True) | Q(role="user", has_user_text=True) | (~Q(role="user") & Q(has_text=True)))
    )
    tagged_sql, params = rows.order_by().values("tags", "created_at").query.sql_with_params()
    if connection.vendor == "postgresql":
        expand = "CROSS JOIN LATERAL unnest(tagged.tags) AS tag(value)"
        trim = "btrim(tag.value, %s)"
    else:
        expand = "CROSS JOIN json_each(tagged.tags) AS tag"
        trim = "trim(tag.value, %s)"
    # The inner query is generated by Django; only the backend-specific array
    # expansion and trim expressions are added here.
    sql = f"SELECT slug, COUNT(*), MAX(created_at) FROM (SELECT {trim} AS slug, tagged.created_at FROM ({tagged_sql}) tagged {expand}) expanded WHERE slug <> '' GROUP BY slug"  # noqa: S608
    with connection.cursor() as cursor:
        cursor.execute(sql, [whitespace, *params])
        for slug, count, created_at in cursor.fetchall():
            counts[slug] = count
            if isinstance(created_at, str):
                created_at = parse_datetime(created_at)
            last_used[slug] = as_aware(created_at)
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


class RecurringWakeControlIn(Schema):
    action: Literal["pause", "resume", "cancel"]


def recurring_wake_session(request, session_id: str) -> ConversationSession:
    session = visible_sessions(request.auth).filter(id=uuid_or_404(session_id)).first()
    if session is None:
        raise HttpError(404, "No such session")
    get_bot(session.bot_name, request.auth)
    return session


@router.get("/sessions/{session_id}/recurring-wakes")
def list_recurring_wakes(request, session_id: str):
    return recurring_wakes.list_schedules(recurring_wake_session(request, session_id), active_only=True)


@router.post("/sessions/{session_id}/recurring-wakes/{schedule_id}")
def control_recurring_wake(request, session_id: str, schedule_id: str, data: RecurringWakeControlIn):
    session = recurring_wake_session(request, session_id)
    schedule_id = uuid_or_404(schedule_id, "recurring wake")
    try:
        result = recurring_wakes.control(session, schedule_id, data.action)
    except LookupError as exc:
        raise HttpError(404, str(exc)) from exc
    except ValueError as exc:
        raise HttpError(409, str(exc)) from exc
    notify(session.id)
    return result


@router.get("/sessions/{session_id}/debug-shortcut")
def debug_shortcut(request, session_id: str):
    session = visible_sessions(request.auth).filter(id=uuid_or_404(session_id)).first()
    if session is None or not debug_shortcut_available(request.auth, session):
        raise HttpError(404, "No such session")
    return {"url": f"/s/{session.id}"}


@router.get("/sessions/{session_id}/workers/{worker_id}/log")
def worker_log(request, session_id: str, worker_id: str):
    """A worker's recent output (an Orca agent's transcript or screen), read now when its
    plugin can, else what its last check kept."""
    from django_ergo.bots import workers

    session = visible_sessions(request.auth).filter(id=uuid_or_404(session_id)).first()
    worker = session and session.workers.filter(id=uuid_or_404(worker_id, "worker")).first()
    if worker is None:
        raise HttpError(404, "No such worker")
    return {"id": str(worker.pk), "title": worker.title, **workers.log(get_bot(worker.bot_name, request.auth), worker)}


def _authorized_call(request, call_id: str) -> StructuredCall:
    call = StructuredCall.objects.select_related("session").filter(id=uuid_or_404(call_id, "call")).first()
    allowed = call is not None and (
        request.auth.is_superuser
        or call.user_id == request.auth.pk
        or (call.session is not None and call.session.user_id == request.auth.pk)
    )
    if not allowed:
        raise HttpError(404, "No such call")
    return call


@router.get("/calls/{call_id}", response=CallDetailOut)
def call_detail(request, call_id: str):
    return call_out(_authorized_call(request, call_id), detail=True)


@router.get("/calls/{call_id}/context")
def call_context(request, call_id: str):
    call = _authorized_call(request, call_id)
    raw_context = call.metadata.get("context") if isinstance(call.metadata, dict) else None
    context = _build_context_out(call, raw_context, include_text=True)
    if context is None:
        return None
    active = context.get("compaction")
    if isinstance(active, dict):
        compaction = None
        compaction_id = active.get("id")
        if compaction_id is not None and call.session is not None:
            try:
                parsed_id = str(uuid.UUID(str(compaction_id)))
            except ValueError:
                parsed_id = None
            if parsed_id is not None:
                compaction = call.session.compactions.filter(pk=parsed_id).first()
        context["compaction"] = {**active, "summary": compaction.summary if compaction else ""}
    return context


@router.get("/sessions/{session_id}/compactions/{compaction_id}")
def compaction_detail(request, session_id: str, compaction_id: str):
    session = visible_sessions(request.auth).filter(pk=uuid_or_404(session_id)).first()
    compaction = session and session.compactions.filter(pk=uuid_or_404(compaction_id, "compaction")).first()
    if compaction is None:
        raise HttpError(404, "No such compaction")
    return {"summary": compaction.summary}


def latest_turn(session: ConversationSession, *, queued: bool) -> dict:
    """The session's newest chat reply as a TurnOut (empty while it's queued)."""
    call = None if queued else session.structured_calls.filter(kind="chat_reply").order_by("-created_at").first()
    response = (call.response if call else None) or {}
    return {
        "session_id": str(session.id),
        "call_id": str(call.id) if call else None,
        "context": context_out(call) if call else None,
        "type": response.get("type") if isinstance(response, dict) else None,
        "text": response.get("text", "") if isinstance(response, dict) else "",
        "suggestions": response.get("suggestions", []) if isinstance(response, dict) else [],
        "approvals": (call.metadata or {}).get("pending_approvals", []) if call else [],
        "error": call.error if call else "",
        "queued": queued,
    }


def queue_and_report(session: ConversationSession, **turn) -> dict:
    queued = queue_turn(session.id, **turn)
    return latest_turn(session, queued=queued)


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


@router.post("/sessions/{session_id}/messages", response=TurnOut)
async def send_message(request, session_id: str, data: MessageIn):
    session = await get_session(request, session_id)
    if not data.text.strip() and not data.attachment_ids:
        raise HttpError(400, "Say something")
    found_bot = get_bot(session.bot_name, request.auth)
    active_tag_scope: list[str] = []
    if data.active_tag_scope:
        try:
            active_tag_scope = found_bot.definition.message_tags.normalize_many(data.active_tag_scope)
        except TagError as exc:
            raise HttpError(400, str(exc)) from None
    if data.attachment_ids:
        try:
            [uuid.UUID(str(a)) for a in data.attachment_ids]
        except ValueError:
            raise HttpError(400, "Attach files uploaded to this session") from None
        found = await session.attachments.filter(id__in=data.attachment_ids, message_sequence__isnull=True).acount()
        if found != len(set(data.attachment_ids)):
            raise HttpError(400, "Attach files uploaded to this session")
    if session.status == "completed":
        await sync_to_async(archival.reopen)(session)  # a message brings an archived thread back

    # API keys can be held by automation; only an interactive authenticated
    # Django session supplies an initiating human principal for host review,
    # while Bearer API-key requests record api_key_user_id (for policy_review
    # without elevating to owner_turn) and all authenticated requests record author_user_id.
    def auth_principals() -> tuple[str | None, str | None, str | None]:
        auth_user = getattr(request, "auth", None)
        author_id = (
            str(auth_user.pk) if auth_user is not None and getattr(auth_user, "is_authenticated", False) else None
        )
        auth_method = request_auth_method(request)
        if auth_method == "ergonaut_api_key":
            return None, author_id, author_id
        if auth_method == "ergonaut_session":
            return author_id, author_id, None
        return None, author_id, None

    principal, author_user_id, api_key_user_id = await sync_to_async(auth_principals, thread_sensitive=True)()
    queued = await sync_to_async(queue_message)(
        session.id,
        data.text or "(see the attached files)",
        data.attachment_ids,
        authenticated_user_id=principal,
        author_user_id=author_user_id,
        api_key_user_id=api_key_user_id,
        interrupt=data.mode == "interrupt",
        active_tag_scope=active_tag_scope or None,
    )
    return await sync_to_async(latest_turn)(session, queued=queued)


@router.post("/sessions/{session_id}/stop", response=TurnOut)
async def stop_turn(request, session_id: str):
    """Stop the running turn at its next step; a no-op when nothing runs.

    ``queued`` says a turn was running: follow it over /events until it stops.
    """
    session = await get_session(request, session_id)
    get_bot(session.bot_name, request.auth)
    running = await sync_to_async(request_stop)(session.id)
    if not running:
        # Nothing holds the lock: a call still in progress belongs to a turn that died.
        await sync_to_async(recover_stopped_session)(session.id)
    return await sync_to_async(latest_turn)(session, queued=running)


@router.delete("/sessions/{session_id}/inbox/{item_id}")
async def unsend_message(request, session_id: str, item_id: str):
    """Take back a message the running turn hasn't given the model yet."""
    session = await get_session(request, session_id)
    item = await sync_to_async(unsend)(session.id, item_id)
    if item is None:
        raise HttpError(409, "Too late: the model already has that message")
    return {"text": item.get("text", ""), "attachment_ids": item.get("attachment_ids") or []}


def retry_model_for(session: ConversationSession, user) -> str:
    """The model to offer a retry on when the chat's last turn was refused at a limit."""
    last = session.structured_calls.filter(kind="chat_reply").order_by("-created_at").first()
    if last is None or last.status != "failed" or (last.metadata or {}).get("dismissed"):
        return ""
    try:
        return get_bot(session.bot_name, user).retry_model(session, last.error)
    except HttpError:
        return ""


@router.post("/sessions/{session_id}/resume", response=TurnOut)
async def resume_session(request, session_id: str, model: str = ""):
    """Continue a chat whose last turn failed or hit its step limit, as a new turn.
    With ``model`` (an Auto chat's other tier candidate), the chat moves to it
    first: the user's choice after a provider refused the turn at its limit."""
    session = await get_session(request, session_id)

    def _verify_and_mark_resumed() -> tuple[str, str, str]:
        from django_ergo.bots import webhooks
        from django_ergo.bots.service_intake import verify_call_service_envelope

        with transaction.atomic():
            last = (
                StructuredCall.objects.select_for_update(of=("self",))
                .select_related("session")
                .filter(session_id=session.pk, kind="chat_reply")
                .order_by("-created_at")
                .first()
            )
            if last is None or last.status not in RESUMABLE:
                raise HttpError(409, "The last turn didn't fail; there's nothing to resume")
            bot = None
            if model:
                bot = get_bot(session.bot_name, request.auth)
            else:
                reg = webhooks.get_registry()
                if reg is not None and session.bot_name in reg:
                    bot = reg.get(session.bot_name)
            integrity_ok, _service_row = verify_call_service_envelope(bot, last, lock_row=True)
            if not integrity_ok:
                raise HttpError(409, "Call provenance failed integrity verification")
            why = error_out(last)["error_summary"].rstrip(".") or "it failed"
            if model:
                try:
                    bot.reroute(session, model, f"retried by hand after: {why}")
                except ValueError as e:
                    raise HttpError(400, str(e)) from e
            last.metadata = {**(last.metadata or {}), "dismissed": True, "resumed": True}
            last.save(update_fields=["metadata", "updated_at"])
            return last.status, last.error or "", why

    last_status, last_error, why = await sync_to_async(_verify_and_mark_resumed, thread_sensitive=True)()
    note = MAX_TOKENS_RESUME_NOTE if last_status == "failed" and "max_tokens" in last_error else RESUME_NOTE
    event = await sync_to_async(messaging.send_event)(
        session,
        note.format(why=why),
        source="ergo",
        source_label="Ergo",
    )
    await event.arefresh_from_db()
    return await sync_to_async(latest_turn)(session, queued=event.status in ("queued", "delivered", "waiting"))


@router.post("/calls/{call_id}/dismiss", response=CallOut)
async def dismiss_call(request, call_id: str):
    """Hide a failed call's error banner (and its yellow dot) without resuming."""
    target_id = uuid_or_404(call_id, "call")

    def _verify_and_dismiss():
        from django_ergo.bots import webhooks
        from django_ergo.bots.service_intake import verify_call_service_envelope

        session_ids = visible_sessions(request.auth).values("id")
        with transaction.atomic():
            call = (
                StructuredCall.objects.select_for_update(of=("self",))
                .select_related("session")
                .filter(id=target_id, session_id__in=session_ids)
                .first()
            )
            if call is None:
                raise HttpError(404, "No such call")
            bot = None
            reg = webhooks.get_registry()
            if reg is not None and call.session is not None and call.session.bot_name in reg:
                bot = reg.get(call.session.bot_name)
            integrity_ok, _service_row = verify_call_service_envelope(bot, call, lock_row=True)
            if not integrity_ok:
                raise HttpError(409, "Call provenance failed integrity verification")
            call.metadata = {**(call.metadata or {}), "dismissed": True}
            call.save(update_fields=["metadata", "updated_at"])
            return call_out(call)

    return await sync_to_async(_verify_and_dismiss, thread_sensitive=True)()


def record_authenticated_approval(call_id, user, approve, approval_ids, expected_pending, request_payload, *, bot=None):
    """Persist the authenticated answer before handing it to a worker."""
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.structured import _delegate_approval_expired
    from django_ergo.conversation.toolkit import approval_pending_digest

    with transaction.atomic():
        call = StructuredCall.objects.select_for_update(of=("self",)).select_related("session").get(pk=call_id)
        integrity_ok, _service_row = verify_call_service_envelope(bot, call, lock_row=True)
        if not integrity_ok:
            raise HttpError(409, "Call provenance failed integrity verification")
        delegated = call.engine_type == "antigravity"
        if delegated and (
            call.session is None
            or call.session.user_id is None
            or str(user.pk) != str(call.session.user_id)
            or not user.is_active
        ):
            raise HttpError(403, "Only the active session owner can answer a delegated approval")
        pending = (call.metadata or {}).get("pending_approvals", [])
        waiting = sorted(item["id"] for item in pending)
        latest = (
            StructuredCall.objects.filter(session_id=call.session_id)
            .filter(messaging.awaiting_approval())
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
            raise HttpError(409, "That approval was already answered")
        shown = request_payload.get("shown_approvals")
        shown_call_id = request_payload.get("shown_call_id")
        if delegated and (shown is None or shown_call_id is None):
            raise HttpError(
                400,
                "Delegated approval requires shown_call_id and shown_approvals for the current pending call",
            )
        if shown is not None and approval_pending_digest(shown) != approval_pending_digest(pending):
            raise HttpError(409, "The displayed approval no longer matches the pending call")
        if shown_call_id is not None and shown_call_id != str(call.pk):
            raise HttpError(409, "The displayed call is no longer current")
        decisions = approve if isinstance(approve, dict) else dict.fromkeys(waiting, approve)
        if sorted(decisions) != waiting:
            raise HttpError(409, "That approval was already answered")
        if delegated and any(decisions.values()) and _delegate_approval_expired(call.metadata):
            raise HttpError(409, "That delegated approval has expired; deny it or send a new message to retry")
        entry = {
            "id": str(uuid.uuid4()),
            "actor_id": str(user.pk),
            "call_id": str(call.pk),
            "decisions": decisions,
            "request": request_payload,
            "pending_sha256": approval_pending_digest(pending),
            "shown_verified": shown is not None and shown_call_id == str(call.pk),
            "decided_at": timezone.now().isoformat(),
        }
        metadata = dict(call.metadata or {})
        metadata["authenticated_approval_decisions"] = [
            *metadata.get("authenticated_approval_decisions", []),
            entry,
        ]
        call.metadata = metadata
        call.save(update_fields=["metadata"])
    return entry, waiting


@router.post("/sessions/{session_id}/approvals", response=TurnOut)
async def answer_approval(request, session_id: str, data: ApprovalIn):
    from django_ergo.bots.service_intake import verify_call_service_envelope

    session = await get_session(request, session_id)
    bot = get_bot(session.bot_name, request.auth)
    pending = await bot.pending_call(session)
    if pending is None:
        raise HttpError(409, "Nothing is waiting for approval")
    integrity_ok, _service_row = await sync_to_async(verify_call_service_envelope, thread_sensitive=True)(bot, pending)
    if not integrity_ok:
        raise HttpError(409, "Call provenance failed integrity verification")
    approve, approval_ids = data.approve, data.approval_ids
    if data.decisions is not None:
        approve, approval_ids = data.decisions, list(data.decisions)
    if any(approve.values()) if isinstance(approve, dict) else approve:
        require_admin_for_risky_tools(bot, request.auth)
    waiting = sorted(a["id"] for a in (pending.metadata or {}).get("pending_approvals", []))
    if approval_ids is not None and sorted(approval_ids) != waiting:
        raise HttpError(409, "That approval was already answered")
    from django_ergo.conversation.toolkit import approval_pending_digest

    entry, waiting = await sync_to_async(record_authenticated_approval, thread_sensitive=True)(
        pending.pk,
        request.auth,
        approve,
        approval_ids,
        approval_pending_digest((pending.metadata or {}).get("pending_approvals", [])),
        data.model_dump(exclude_unset=True),
        bot=bot,
    )
    return await sync_to_async(queue_and_report)(
        session, approve=approve, approval_ids=waiting, authenticated_approval_id=entry["id"]
    )


@router.post("/sessions/{session_id}/approvals/revalidate", response=TurnOut)
async def revalidate_approval(request, session_id: str, data: RevalidatePendingIn):
    """Ask the current automatic policy to revalidate this exact pending batch."""
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.toolkit import approval_pending_digest

    session = await get_session(request, session_id)
    if str(session.user_id) != str(request.auth.pk) or not request.auth.is_active:
        raise HttpError(403, "Only the active session owner can revalidate a pending call")
    bot = get_bot(session.bot_name, request.auth)
    require_admin_for_risky_tools(bot, request.auth)
    pending = await bot.pending_call(session)
    if (
        pending is None
        or str(pending.pk) != data.call_id
        or approval_pending_digest((pending.metadata or {}).get("pending_approvals", []))
        != approval_pending_digest(data.shown_approvals)
    ):
        raise HttpError(409, "The displayed pending call is no longer current")
    integrity_ok, _service_row = await sync_to_async(verify_call_service_envelope, thread_sensitive=True)(bot, pending)
    if not integrity_ok:
        raise HttpError(409, "Call provenance failed integrity verification")
    digest = approval_pending_digest(data.shown_approvals)
    await sync_to_async(revalidate_pending.delay)(str(session.pk), data.call_id, digest)
    return await sync_to_async(latest_turn)(session, queued=True)


def models_out(bot: Bot, user=None, session=None) -> dict:
    """The models a chat with ``bot`` can use, from the same eligibility the
    runtime enforces (``django_ergo.bots.pools``): a privacy-restricted bot
    sees only its private models; with pools configured, the active pool's
    models and tiers; otherwise every providers.yaml model."""
    from django_ergo.bots import pools

    privacy = pools.privacy_for(bot, session)
    private = private_models_out(bot)
    if bot.private_pool or privacy.restricted:
        default = bot.model_ref()
        return {
            "default": default,
            "default_engine_type": "fireworks" if bot.private_pool else "",
            "models": private,
            "private_models": private,
            "privacy": {"restricted": True, "label": privacy.label(), "policies": list(privacy.names)},
        }
    if not bot.providers.pools.legacy:
        return pool_models_out(bot, user, private, session)
    return legacy_models_out(bot, private)


def pool_models_out(bot: Bot, user, private: list[dict], session=None) -> dict:
    from django_ergo.bots import pools

    view = pools.listing(bot, session, user_id=getattr(user, "pk", None))
    active = next((p for p in view["pools"] if p["name"] == view["active"]), None)
    models = []
    if active is not None:
        for m in active["models"]:
            provider = bot.providers.providers[m["id"].partition("/")[0]]
            models.append(
                {
                    "id": m["id"],
                    "name": m["id"].partition("/")[2],
                    "label": m["label"].removesuffix("[1m]"),
                    "provider": provider.name,
                    "engine_type": provider.type,
                    "billing": m["billing"],
                    # Selectable now: the same full eligibility the server
                    # selects with (pool, grant, price, adapter, capacity).
                    "available": m["available"],
                    "configured": m.get("configured", True),
                    "status": m.get("status", ""),
                    "why": m["why"],
                }
            )
        tier_available = active.get("tier_available") or {}
        models += [
            {
                "id": f"auto/{tier}",
                "name": f"auto/{tier}",
                "label": tier,
                "provider": "auto",
                "engine_type": "auto",
                "available": bool(tier_available.get(tier, True)),
                "configured": True,
                "status": "selectable" if tier_available.get(tier, True) else "not_selectable",
                "why": "" if tier_available.get(tier, True) else "no model of this tier is selectable now",
            }
            for tier in active["tiers"]
        ]
    return {
        "default": bot.model_ref(),
        "default_engine_type": "",
        "models": models,
        "private_models": private,
        "pool": {"active": view["active"], "label": active["label"] if active else "", "mode": view["mode"]},
        "privacy": {"restricted": False, "label": "", "policies": []},
    }


def legacy_models_out(bot: Bot, private: list[dict]) -> dict:
    try:
        spec = bot.engine_spec()
        # No model in bot.yaml: the engine's own default.
        default = bot.model_ref() or str(spec.config.get("model") or getattr(bot.make_engine(), "model", ""))
        default_type = spec.engine_type
    except Exception:  # noqa: BLE001 - e.g. its API key isn't set
        default = bot.model_ref() or str(bot.definition.engine_config.get("model") or "")
        default_type = bot.definition.engine_type
    return {
        "default": default,
        "default_engine_type": default_type,
        "models": [
            {
                "id": m.id,
                "name": m.name,
                "label": (m.label or m.name).removesuffix("[1m]"),
                "provider": m.provider,
                "engine_type": bot.providers.providers[m.provider].type,
                "available": bot.providers.providers[m.provider].available,
            }
            for m in bot.providers.models()
        ]
        + [
            {
                "id": f"auto/{tier}",
                "name": f"auto/{tier}",
                "label": tier,
                "provider": "auto",
                "engine_type": "auto",
                "available": True,
            }
            for tier, refs in bot.providers.routing.tiers.items()
            if refs
        ],
        # Only for a bot its private pools list in allowed_bots; kept apart
        # from "models" so the ordinary picker never lists them.
        "private_models": private,
        "privacy": {"restricted": False, "label": "", "policies": []},
    }


def private_models_out(bot: Bot) -> list[dict]:
    """The private pool members ``bot`` may select (``personal/<alias>``)."""
    return [
        {
            "id": f"{pool.name}/{alias}",
            "name": f"{pool.name}/{alias}",
            "label": f"{alias} ({pool.name}, API-billed)",
            "provider": pool.name,
            "engine_type": pool.provider,
            "billing": "api",
            "default": alias == pool.default,
            "available": pool.enabled and bool(os.environ.get(FIREWORKS_KEY_ENV)),
        }
        for pool in [bot.private_pool]
        if pool is not None
        for alias in pool.models
    ]


def check_model(bot: Bot, model: str) -> None:
    if bot.private_pool:
        from django_ergo.bots.model_choice import MODEL, check

        try:
            check(bot, model, MODEL)
        except PolicyError as exc:
            raise HttpError(403, str(exc)) from exc
        except ValueError as exc:
            raise HttpError(400, str(exc)) from exc
    if bot.providers.is_private(model):
        try:
            bot.private_target(model)
        except PolicyError as exc:
            raise HttpError(403, str(exc)) from exc
        if not os.environ.get(FIREWORKS_KEY_ENV):
            raise HttpError(409, f"The private pool has no API key set ({FIREWORKS_KEY_ENV})")
        return
    if model.startswith("auto/") and bot.providers.knows(model):
        return
    found = bot.providers.find(model)
    if found is None:
        raise HttpError(400, f"{model!r} isn't a model in providers.yaml")
    provider, _ = found
    if not provider.available:
        raise HttpError(409, f"{provider.name} has no API key set ({provider.api_key_env})")


@router.get("/bots/{bot}/models")
def bot_models(request, bot: str, session: str = ""):
    """``session``: list what that chat may use (its own pool and privacy)."""
    found = get_bot(bot, request.auth)
    chat = None
    if session:
        chat = visible_sessions(request.auth).filter(id=uuid_or_404(session), bot_name=found.name).first()
        if chat is None:
            raise HttpError(404, "No such chat")
    return models_out(found, request.auth, chat)


class RoutingIn(Schema):
    text: str


def routing_out(request) -> dict:
    from django_ergo.bots.routing import routing_report

    return {**routing_report(registry().providers), "editable": request.auth.is_superuser}


def compile_routing_text(retry: bool = False) -> None:
    """Compile the routing text in the background on a loaded bot's default engine."""
    from django_ergo.bots.routing import ensure_compiled

    bots = registry()
    bot = next(iter(bots), None)
    if bot is None:
        return
    ensure_compiled(
        bots.providers,
        lambda: bot.make_engine(model=bot.resolve_ref("auto/small", None)),
        retry=retry,
    )


@router.get("/routing")
def routing(request):
    """The Routing page: subscriptions against their limits, what each tier
    picks now, the routing text and recent switches (shared by every bot)."""
    return routing_out(request)


@router.post("/routing/refresh")
def refresh_routing(request):
    """Fetch every subscription's limits now (the Refresh button) and return the
    Routing page. A fetch that is already running isn't started twice; a failed
    one is reported in ``capacity.sync``, not as an error here."""
    from django_ergo.bots.usage_sync import sync_usage

    sync_usage(registry().providers)
    return routing_out(request)


@router.put("/routing")
def save_routing(request, data: RoutingIn):
    """Save this deployment's routing priorities in plain words (replacing
    routing.md) and compile them."""
    from django_ergo.conversation.models import RoutingText

    if not request.auth.is_superuser:
        raise HttpError(403, "Only an admin can change routing")
    text = data.text.strip()
    if len(text) > 4000:
        raise HttpError(400, "Keep the routing text under 4000 characters")
    saved = RoutingText.objects.first() or RoutingText()
    saved.text, saved.updated_by = text, request.auth
    saved.save()
    RoutingText.objects.exclude(pk=saved.pk).delete()
    compile_routing_text(retry=True)
    return routing_out(request)


@router.delete("/routing")
def reset_routing(request):
    """Go back to the bot repo's routing.md."""
    from django_ergo.conversation.models import RoutingText

    if not request.auth.is_superuser:
        raise HttpError(403, "Only an admin can change routing")
    RoutingText.objects.all().delete()
    compile_routing_text(retry=True)
    return routing_out(request)


@router.post("/sessions/{session_id}/model", response=SessionOut)
async def set_session_model(request, session_id: str, data: ModelIn):
    """Pick the model this chat's next turns use, on any engine (messages are
    stored engine-neutral). A running turn finishes on the model it started with."""
    session = await get_session(request, session_id)
    found = get_bot(session.bot_name, request.auth)
    model = data.model.strip()
    if model:
        check_model(found, model)
    from django_ergo.bots.pools import PoolRefusal

    try:
        await sync_to_async(found.pick_model)(session, model)
    except PoolRefusal as exc:
        raise HttpError(409, str(exc)) from exc
    except PolicyError as exc:
        raise HttpError(403, str(exc)) from exc
    return await sync_to_async(session_out)(session)


@router.post("/sessions/{session_id}/effort", response=SessionOut)
async def set_session_effort(request, session_id: str, data: EffortIn):
    """Pick the reasoning effort this chat's next turns use, on whichever model
    it is on. Engines without an effort setting ignore it."""
    session = await get_session(request, session_id)
    found = get_bot(session.bot_name, request.auth)
    try:
        await sync_to_async(found.pick_effort)(session, data.effort.strip())
    except ValueError as exc:
        raise HttpError(400, str(exc)) from exc
    return await sync_to_async(session_out)(session)


@router.post("/sessions/{session_id}/close", response=SessionOut)
async def close_session(request, session_id: str):
    """Resolve a non-permanent chat after pending work has finished."""
    session = await get_session(request, session_id)
    try:
        await sync_to_async(archival.archive)(session, "archived by the user", resolved_by="user", check_pending=True)
    except ValueError as exc:
        raise HttpError(409, str(exc)) from exc
    return await sync_to_async(session_out)(session)


class RenameSessionIn(Schema):
    title: str

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        value = "".join(c for c in value if unicodedata.category(c) not in {"Cc", "Zl", "Zp"}).strip()
        if not value or len(value) > 200:
            raise ValueError("Title must contain 1 to 200 characters")
        return value


@router.post("/sessions/{session_id}/title")
async def rename_session(request, session_id: str, data: RenameSessionIn):
    """Set the shared user title without overwriting concurrent metadata changes."""
    session = await get_session(request, session_id)
    await ConversationSession.objects.filter(pk=session.pk).aupdate(user_title=data.title)
    await sync_to_async(notify)(str(session.pk))
    return {"title": data.title}


class PermanentSessionIn(Schema):
    is_permanent: bool


@router.post("/sessions/{session_id}/permanent", response=SessionOut)
async def set_session_permanent(request, session_id: str, data: PermanentSessionIn):
    # API keys are also used by bot tools and carry only a user's identity.
    # Require an interactive session to remove a protection.
    if not data.is_permanent and request.headers.get("Authorization", "").lower().startswith("bearer "):
        raise HttpError(403, "Remove permanence in the chat UI")
    session = await aget_object_or_404(ConversationSession.objects.select_related("user"), id=uuid_or_404(session_id))
    if not request.auth.is_active or (session.user_id != request.auth.pk and not request.auth.is_superuser):
        raise HttpError(403, "You cannot manage this chat")
    get_bot(session.bot_name, request.auth)
    await ConversationSession.objects.filter(pk=session.pk).aupdate(
        is_permanent=data.is_permanent, permanence_initialized=True
    )
    session = await with_open_counts(ConversationSession.objects.filter(pk=session.pk)).select_related("user").aget()
    return await sync_to_async(session_out)(session)


class ReplyUpdatesIn(Schema):
    enabled: bool


@router.post("/sessions/{session_id}/reply-updates", response=SessionOut)
async def set_reply_updates(request, session_id: str, data: ReplyUpdatesIn):
    """Let the bot revise its replies in place in this chat, or turn it off.

    Its own column, so stale metadata writers cannot undo the choice. Only the
    chat's owner (or a superuser) changes it, as for permanence."""
    session = await get_session(request, session_id)
    if not request.auth.is_active or (session.user_id != request.auth.pk and not request.auth.is_superuser):
        raise HttpError(403, "You cannot manage this chat")
    await ConversationSession.objects.filter(pk=session.pk).aupdate(reply_updates=data.enabled)
    await sync_to_async(notify)(str(session.pk))
    session = await with_open_counts(ConversationSession.objects.filter(pk=session.pk)).select_related("user").aget()
    return await sync_to_async(session_out)(session)


class PinSessionIn(Schema):
    pinned: bool = True


@router.post("/sessions/{session_id}/pin", response=SessionOut)
async def pin_session(request, session_id: str, data: PinSessionIn):
    """Pin a chat to the top of the threads lists, or unpin it. Not activity, so
    ``updated_at`` is left alone."""
    session = await get_session(request, session_id)
    metadata = dict(session.metadata or {})
    if data.pinned:
        metadata["pinned"] = True
    else:
        metadata.pop("pinned", None)
    await ConversationSession.objects.filter(pk=session.pk).aupdate(metadata=metadata)
    session = await with_open_counts(ConversationSession.objects.filter(pk=session.pk)).select_related("user").aget()
    return await sync_to_async(session_out)(session)


class SetTagsIn(Schema):
    tags: list[str]


class PatchTagsIn(Schema):
    add: list[str] = []
    remove: list[str] = []
    reason: str = ""


def _session_tag_hints(session: ConversationSession, user) -> TagHints:
    bots = registry()
    if session.bot_name not in bots:
        return TagHints()
    found = bots.get(session.bot_name)
    if not may_use(found, user):
        raise HttpError(404, f"No bot {session.bot_name!r}")
    return tag_hints_for(found)


@router.post("/sessions/{session_id}/tags", response=SessionTagsOut)
async def set_session_tags(request, session_id: str, data: SetTagsIn):
    """Replace this session's active tags as the user (``source='user'``)."""
    session = await get_session(request, session_id)
    hints = _session_tag_hints(session, request.auth)
    try:
        tags = await sync_to_async(set_tags)(
            session,
            add=data.tags,
            replace=True,
            source="user",
            actor=request.auth.get_username(),
            hints=hints,
        )
    except TagError as exc:
        raise HttpError(400, str(exc)) from None
    entries = await sync_to_async(active_tag_entries)(session)
    return {"id": str(session.id), "tags": tags, "entries": entries}


@router.patch("/sessions/{session_id}/tags", response=SessionTagsOut)
async def patch_session_tags(request, session_id: str, data: PatchTagsIn):
    """Add and/or remove tags on this session as the user (``source='user'``)."""
    session = await get_session(request, session_id)
    hints = _session_tag_hints(session, request.auth)
    try:
        tags = await sync_to_async(set_tags)(
            session,
            add=data.add,
            remove=data.remove,
            source="user",
            actor=request.auth.get_username(),
            reason=data.reason,
            hints=hints,
        )
    except TagError as exc:
        raise HttpError(400, str(exc)) from None
    entries = await sync_to_async(active_tag_entries)(session)
    return {"id": str(session.id), "tags": tags, "entries": entries}


class MessageTaggingIn(Schema):
    enabled: bool


@router.post("/sessions/{session_id}/message-tagging", response=SessionOut)
async def set_message_tagging(request, session_id: str, data: MessageTaggingIn):
    """Toggle Tier-1 message auto-tagging on this chat (works for every thread including main)."""
    session = await get_session(request, session_id)
    if not request.auth.is_active or (session.user_id != request.auth.pk and not request.auth.is_superuser):
        raise HttpError(403, "You cannot manage this chat")
    await ConversationSession.objects.filter(pk=session.pk).aupdate(message_tagging_enabled=data.enabled)
    await sync_to_async(notify)(str(session.pk))
    session = await with_open_counts(ConversationSession.objects.filter(pk=session.pk)).select_related("user").aget()
    return await sync_to_async(session_out)(session)


class SetMessageTagsIn(Schema):
    tags: list[str]


class PatchMessageTagsIn(Schema):
    add: list[str] = []
    remove: list[str] = []
    reason: str = ""


@router.post("/sessions/{session_id}/messages/{line}/tags", response=MessageTagsOut)
async def set_one_message_tags(request, session_id: str, line: int, data: SetMessageTagsIn):
    """Replace active tags on message ``line`` as the user (``source='user'``)."""
    session = await get_session(request, session_id)
    message = await aget_object_or_404(SessionMessage, session=session, sequence=line)
    catalog = _session_message_catalog(session, request.auth)
    try:
        tags = await sync_to_async(set_message_tags)(
            message,
            add=data.tags,
            replace=True,
            source="user",
            actor=request.auth.get_username(),
            catalog=catalog,
        )
    except TagError as exc:
        raise HttpError(400, str(exc)) from None
    entries = await sync_to_async(active_message_tag_entries)(message)
    return {"session_id": str(session.id), "line": message.sequence, "tags": tags, "entries": entries}


@router.patch("/sessions/{session_id}/messages/{line}/tags", response=MessageTagsOut)
async def patch_one_message_tags(request, session_id: str, line: int, data: PatchMessageTagsIn):
    """Add and/or remove catalog tags on message ``line`` as the user (``source='user'``)."""
    session = await get_session(request, session_id)
    message = await aget_object_or_404(SessionMessage, session=session, sequence=line)
    catalog = _session_message_catalog(session, request.auth)
    try:
        tags = await sync_to_async(set_message_tags)(
            message,
            add=data.add,
            remove=data.remove,
            source="user",
            actor=request.auth.get_username(),
            reason=data.reason,
            catalog=catalog,
        )
    except TagError as exc:
        raise HttpError(400, str(exc)) from None
    entries = await sync_to_async(active_message_tag_entries)(message)
    return {"session_id": str(session.id), "line": message.sequence, "tags": tags, "entries": entries}


@router.delete("/sessions/{session_id}/messages/{line}/tags/{tag}", response=MessageTagsOut)
async def remove_one_message_tag(request, session_id: str, line: int, tag: str):
    """Remove one tag from message ``line`` as the user (``source='user'``)."""
    session = await get_session(request, session_id)
    message = await aget_object_or_404(SessionMessage, session=session, sequence=line)
    catalog = _session_message_catalog(session, request.auth)
    try:
        tags = await sync_to_async(set_message_tags)(
            message,
            remove=[tag],
            source="user",
            actor=request.auth.get_username(),
            catalog=catalog,
        )
    except TagError as exc:
        raise HttpError(400, str(exc)) from None
    entries = await sync_to_async(active_message_tag_entries)(message)
    return {"session_id": str(session.id), "line": message.sequence, "tags": tags, "entries": entries}


# -- knowledge bases ---------------------------------------------------------


class KBArticleOut(Schema):
    path: str
    title: str
    root: bool = False


class KBOut(Schema):
    id: str
    name: str
    kind: str
    location: str
    articles: list[KBArticleOut]


class KBArticleDetailOut(Schema):
    path: str
    title: str
    body: str


def bot_kbs(bot: Bot) -> list[dict]:
    """The knowledge bases attached to ``bot`` through its ergo_kb plugins."""
    found = []
    for index, plugin in enumerate(p for p in bot.plugins if p.name == "ergo_kb"):
        folder = getattr(plugin, "folder", None)
        if folder is not None:
            root = folder.root_article()
            articles = [
                {"path": a.path, "title": a.title, "root": root is not None and a.path == root.path}
                for a in folder.articles()
            ]
            articles.sort(key=lambda a: (not a["root"], a["path"]))
            found.append(
                {
                    "id": f"folder-{index}",
                    "name": folder.root.name,
                    "kind": "folder",
                    "location": str(folder.root),
                    "articles": articles,
                    "_source": folder,
                }
            )
        for kb in plugin.knowledgebases():
            found.append(
                {
                    "id": str(kb.id),
                    "name": kb.name,
                    "kind": "database",
                    "location": kb.description,
                    "articles": [
                        {"path": str(a.id), "title": a.title}
                        for a in kb.articles.order_by("hierarchy_code", "title")[:2000]
                    ],
                    "_source": kb,
                }
            )
    return found


@router.get("/bots/{bot}/kbs", response=list[KBOut])
def list_kbs(request, bot: str):
    return bot_kbs(get_bot(bot, request.auth))


@router.get("/bots/{bot}/kbs/{kb_id}/article", response=KBArticleDetailOut)
def read_kb_article(request, bot: str, kb_id: str, path: str):
    kb = next((k for k in bot_kbs(get_bot(bot, request.auth)) if k["id"] == kb_id), None)
    if kb is None:
        raise HttpError(404, "No such knowledge base")
    source = kb["_source"]
    if kb["kind"] == "folder":
        try:
            article = source.read(path)
        except (ValueError, FileNotFoundError, OSError) as e:
            raise HttpError(404, str(e)) from e
        return {"path": article.path, "title": article.title, "body": article.body}
    article = source.articles.filter(id=int(path)).first() if str(path).isdigit() else None
    if article is None:
        raise HttpError(404, "No such article")
    return {"path": str(article.id), "title": article.title, "body": article.content or ""}


# -- attachments ---------------------------------------------------------------


class AttachmentOut(Schema):
    id: str
    filename: str
    media_type: str
    kind: str
    size: int | None
    source: str
    message_sequence: int | None
    pinned: bool = False
    view: str = ""  # how the viewer shows it (django_ergo.bots.pages.view_kind); "" = download
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None = None  # archived by the bot (ergo_attachments_archive)
    link: dict | None = None  # a pull request (django_ergo.conversation.links.pull_request_out)
    thumbnail: str = ""  # a small preview's URL, for images
    # Shared with this chat by a message from another chat (it stays in that chat):
    # {"session_id", "label", "message_id", "shared_at"}.
    shared_from: dict | None = None


THUMBNAIL_SIDE = 320  # px on the long side: sharp at the sidebar's 2x sizes
VIDEO_DEMUXERS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,ogg,flv"


def has_preview(row: ConversationAttachment) -> bool:
    """Images, and videos (a frame, with ffmpeg)."""
    return bool(row.file) and (
        view_kind(row.filename, row.media_type) == "image" or row.media_type.startswith("video/")
    )


def thumbnail_url(row: ConversationAttachment) -> str:
    if not has_preview(row):
        return ""
    # The file's hash in the URL lets the browser keep the preview until the file changes.
    return f"/api/attachments/{row.id}/thumbnail?v={(row.sha256 or str(row.updated_at.timestamp()))[:12]}"


def attachment_out(row: ConversationAttachment, shared_from: dict | None = None) -> dict:
    return {
        "id": str(row.id),
        "filename": row.filename,
        "media_type": row.media_type,
        "kind": row.kind,
        "size": row.size,
        "source": row.source,
        "message_sequence": row.message_sequence,
        "pinned": bool((row.metadata or {}).get("pinned")),
        "view": "" if row.url and not row.file else view_kind(row.filename, row.media_type),
        "link": pull_request_out(row) if (row.metadata or {}).get("link") == GITHUB_PR else None,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "archived_at": row.archived_at,
        "thumbnail": thumbnail_url(row),
        "shared_from": shared_from,
    }


def shared_attachments(user, session: ConversationSession) -> list[dict]:
    """Files other chats shared with this one (ergo_thread_send attachments, forwards, events).

    They stay in the sender's chat, so ``session.attachments`` doesn't have them; the
    messages that brought them do. Newest share first, each file once.
    """
    shares: dict[str, dict] = {}
    messages = ThreadMessage.objects.filter(recipient_session=session, metadata__has_key="attachments")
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
    ids = [uuid.UUID(i) for i in shares if _is_uuid(i)]
    rows = ConversationAttachment.objects.filter(id__in=ids, session__in=visible_sessions(user)).exclude(
        session=session
    )
    found = {str(row.id): row for row in rows}
    return [attachment_out(found[i], share) for i, share in shares.items() if i in found]


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def visible_attachment(user, attachment_id: str) -> ConversationAttachment:
    row = (
        ConversationAttachment.objects.select_related("session")
        .filter(id=uuid_or_404(attachment_id, "file"), session__in=visible_sessions(user))
        .first()
    )
    if row is None:
        raise HttpError(404, "No such file")
    return row


@router.get("/sessions/{session_id}/attachments", response=list[AttachmentOut])
def list_attachments(request, session_id: str, tag: list[str] = Query(default=[])):  # noqa: B008
    session = visible_sessions(request.auth).filter(id=uuid_or_404(session_id)).first()
    if session is None:
        raise HttpError(404, "No such session")
    own = [attachment_out(r) for r in session.attachments.order_by("-updated_at")]
    files = own + shared_attachments(request.auth, session)
    if isinstance(tag, Param) or not tag:
        return files
    wanted = set(_normalize_message_tag_query(tag, _session_message_catalog(session, request.auth)))
    if not wanted:
        return files
    if not files or not session.messages.filter(tags__overlap=list(wanted)).exists():
        return []

    attachments, _, user_text = _message_visibility_predicates()
    conv_users = session.messages.filter(role="user").filter(Exists(attachments) | Exists(user_text))
    shared = [file for file in files if file.get("shared_from")]
    share_file_ids = {str(file["id"]) for file in shared}
    share_msg_ids = {str(file["shared_from"]["message_id"]) for file in shared}
    delivered_by_file: dict[str, list[dict]] = {}
    delivered_by_message: dict[str, list[dict]] = {}
    if shared:
        delivery_filter = Q(provenance__thread_message_id__in=share_msg_ids)
        if share_file_ids:
            delivery_filter |= Q(provenance__has_key="attachments")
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
    preceding = conv_users.filter(sequence__lte=OuterRef("sequence")).order_by("-sequence").values("sequence")[:1]
    turn_users = dict(
        session.messages.filter(sequence__in=unresolved)
        .annotate(turn_user_seq=Subquery(preceding))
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


@router.post("/sessions/{session_id}/attachments", response=AttachmentOut)
def upload_attachment(request, session_id: str, file: UploadedFile = File(...)):  # noqa: B008
    session = visible_sessions(request.auth).filter(id=uuid_or_404(session_id)).first()
    if session is None:
        raise HttpError(404, "No such session")
    limit = settings.ATTACHMENT_UPLOAD_MAX_BYTES
    if file.size and file.size > limit:
        raise HttpError(413, f"Files are limited to {limit // (1024 * 1024)} MB")
    row = save_session_file(
        session,
        file.name or "upload",
        file,
        media_type=file.content_type if file.content_type not in ("", "application/octet-stream") else "",
        source="upload",
        metadata={"uploaded_by": request.auth.get_username()},
        uploaded_by_user=request.auth,
        authenticated_by=request_auth_method(request),
    )
    return attachment_out(row)


# Bot-written pages run scripts, so they get their own opaque origin: no cookies, no app API.
# allow-modals: blocks.button(confirm=...) asks with window.confirm, which the sandbox
# otherwise answers "no" without showing anything.
SANDBOXED = "sandbox allow-scripts allow-modals allow-popups allow-popups-to-escape-sandbox allow-downloads"


def page_response(html: str, *, sandboxed: bool) -> HttpResponse:
    response = HttpResponse(html, content_type="text/html; charset=utf-8")
    response["Cache-Control"] = "no-store"
    response["X-Frame-Options"] = "SAMEORIGIN"  # shown in the chat's page viewer
    if sandboxed:
        response["Content-Security-Policy"] = SANDBOXED
    return response


def render_or_error(bot: Bot, source: str, user, title: str, **page) -> str:
    from django_ergo.bots.pages import PageError, error_page, render_page

    try:
        return render_page(bot, source, user=user, title=title, **page)
    except PageError as exc:
        return error_page(str(exc), title)


class PageActionIn(Schema):
    args: Any = None  # the action's arguments (an object)
    page: str = ""  # the page it was called from: a bot-folder path, or a chat file's id
    session_id: str | None = None  # the chat the page was opened from
    approval: str = ""  # the token from an earlier needs_approval answer for these arguments


def record_page_action(bot_name: str, name: str, data: PageActionIn, user, session, started: float, **outcome) -> None:
    from ergonaut.apps.bots.models import PageActionCall

    PageActionCall.objects.create(
        bot=bot_name,
        action=name,
        user=user,
        session=session,
        page=data.page[:500],
        args=data.args if isinstance(data.args, dict) else {},
        duration_ms=int((time.monotonic() - started) * 1000),
        **outcome,
    )


def page_title(page: str) -> str:
    """A readable page label for a message handed to a bot."""
    from pathlib import PurePosixPath

    name = PurePosixPath(page).stem if page.endswith(".jhtml") else ""
    return name.replace("_", " ").replace("-", " ").title() or "this"


def ask_page_action(bot: Bot, args: Any, user, page: str) -> dict:
    """Send a page request through the same queue as a user chat message."""
    from django_ergo.bots.page_actions import PageActionError

    if not isinstance(args, dict):
        raise PageActionError(400, "args must be an object")
    text = args.get("text")
    chat = args.get("chat", "main")
    if not isinstance(text, str) or not text.strip():
        raise PageActionError(400, "ergo.ask: text must be a non-empty string")
    if not isinstance(chat, str):
        raise PageActionError(400, "ergo.ask: chat must be string")
    unknown = set(args) - {"text", "chat"}
    if unknown:
        raise PageActionError(400, f"ergo.ask: unknown argument(s) {', '.join(sorted(unknown))}")
    text = f"From the {page_title(page)} page: {text.strip()}"
    if chat == "new":
        parent = async_to_sync(bot.main_session)(user)
        target = async_to_sync(bot.create_session)(user, parent=parent, title=provisional_title(args["text"]))
        chat_label = target.metadata.get("title") or "new thread"
    elif chat == "main":
        target = async_to_sync(bot.main_session)(user)
        chat_label = "main"
    else:
        if chat not in bot.definition.chats:
            raise PageActionError(400, f"{bot.name} has no chat named {chat!r}")
        target = async_to_sync(bot.chat_session)(user, chat)
        chat_label = chat
    author_user_id = str(user.pk) if user is not None and getattr(user, "pk", None) is not None else None
    queue_message(target.id, text, [], author_user_id=author_user_id)
    return {
        "session_id": str(target.id),
        "chat": chat_label,
        "message": f"Sent to {chat_label}",
    }


def run_page_action(bot: Bot, name: str, data: PageActionIn, user, session) -> dict:
    """Run one page action call (in a worker thread: it may take a while) and record it."""
    from django.db import connections
    from django_ergo.bots.page_actions import PageActionError, call_page_action

    started = time.monotonic()
    try:
        try:
            if name == "ergo.ask":
                result = ask_page_action(bot, data.args, user, data.page[:500])
                record_page_action(bot.name, name, data, user, session, started, result=result)
                return {"result": result}
            outcome = call_page_action(
                bot,
                name,
                data.args,
                user=user,
                session=session,
                page=data.page[:500] or None,
                approval=data.approval,
            )
        except PageActionError as exc:
            if exc.ran:
                record_page_action(bot.name, name, data, user, session, started, error=exc.message)
            raise HttpError(exc.status, exc.message) from exc
        if outcome.needs_approval:
            return {"needs_approval": True, "preview": outcome.preview, "approval": outcome.approval}
        record_page_action(
            bot.name, name, data, user, session, started, result=outcome.result, approved=outcome.approved
        )
        return {"result": outcome.result}
    finally:
        connections.close_all()  # this worker thread's own connection


@router.post("/bots/{bot}/actions/{name}")
async def page_action_call(request, bot: str, name: str, data: PageActionIn):
    """Run one of the bot's page actions (``@page_action``) as the signed-in user, for a page
    shown in the web app. Answers ``{"result": {...}}``, or ``{"needs_approval": true, "preview",
    "approval"}`` for an action that wants the viewer's confirmation first: repeat the call with
    that ``approval`` token. Runs in the request, for at most ``page_actions.TIMEOUT_SECONDS``."""
    from django_ergo.bots import page_actions

    found = get_bot(bot, request.auth)
    session = None
    if data.session_id:
        session = await visible_sessions(request.auth).filter(id=uuid_or_404(data.session_id), bot_name=bot).afirst()
        if session is None:
            raise HttpError(404, "No such session")
    work = sync_to_async(run_page_action, thread_sensitive=False)(found, name, data, request.auth, session)
    try:
        return await asyncio.wait_for(work, page_actions.TIMEOUT_SECONDS)
    except TimeoutError:
        # The thread can't be stopped: it records the call when it finishes.
        raise HttpError(
            504, f"{name} took longer than {page_actions.TIMEOUT_SECONDS} s; start a task with ctx.tasks instead"
        ) from None


@router.get("/authors/{kind}/{ref}/avatar")
def author_avatar(request, kind: str, ref: str):
    """An external message author's picture (a Telegram user's profile photo)."""
    from django_ergo.conversation.models import AuthorProfile

    row = AuthorProfile.objects.filter(kind=kind, ref=ref).values("avatar", "avatar_type").first()
    if not row or not row["avatar"]:
        raise HttpError(404, "No picture")
    response = HttpResponse(bytes(row["avatar"]), content_type=row["avatar_type"] or "image/jpeg")
    response["Cache-Control"] = "private, max-age=3600"
    return response


RANGE_CHUNK = 4 * 1024 * 1024  # most bytes an open-ended range ("bytes=N-") gets per response


def ranged_response(request, row) -> HttpResponse | None:
    """A 206 for a media file's Range request, so players can seek (Safari won't play without it).

    None when the request has no single byte range we understand: the whole file is sent."""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("Range", "").strip())
    if not match or not (match[1] or match[2]):
        return None
    size = row.file.size
    if match[1]:
        start = int(match[1])
        end = min(int(match[2]) if match[2] else start + RANGE_CHUNK - 1, size - 1)
    else:  # the last N bytes
        start, end = max(size - int(match[2]), 0), size - 1
    if start > end:
        response = HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{size}"
        return response
    with row.file.open("rb") as handle:
        handle.seek(start)
        data = handle.read(end - start + 1)
    response = HttpResponse(data, status=206, content_type=row.media_type)
    response["Content-Range"] = f"bytes {start}-{end}/{size}"
    response["Accept-Ranges"] = "bytes"
    response["X-Frame-Options"] = "SAMEORIGIN"
    return response


@router.get("/attachments/{attachment_id}/download")
def download_attachment(request, attachment_id: str, inline: bool = False):
    row = visible_attachment(request.auth, attachment_id)
    if not row.file:
        raise HttpError(404, "This file has no stored copy")
    if not row.file.storage.exists(row.file.name):
        # The row outlived its file: MEDIA_ROOT isn't on persistent storage, say.
        logger.warning("Attachment %s: stored file %s is missing", row.id, row.file.name)
        raise HttpError(404, "This file's stored copy is missing")
    if inline and row.filename.endswith(".jhtml"):
        # A live page: rendered now, over the bot's tables.
        from django_ergo.conversation.attachments import read_text

        bot = get_bot(row.session.bot_name, request.auth)
        title = (row.metadata or {}).get("title") or row.filename
        return page_response(render_or_error(bot, read_text(row), request.auth, title), sandboxed=True)
    kind = view_kind(row.filename, row.media_type) if inline else ""
    if kind == "html":
        with row.file.open("rb") as handle:
            return page_response(handle.read().decode("utf-8", "replace"), sandboxed=True)
    if kind in ("markdown", "csv", "json", "text"):
        from django_ergo.conversation.attachments import read_text

        return page_response(text_page(row.filename, read_text(row, limit=500_000), kind), sandboxed=True)
    if kind == "media" and (ranged := ranged_response(request, row)):
        return ranged
    if kind in ("image", "pdf", "media"):
        # Shown in the chat's viewer. SVG can carry scripts, so it gets the sandbox too.
        response = FileResponse(row.file.open("rb"), filename=row.filename, content_type=row.media_type)
        if kind == "media":
            response["Accept-Ranges"] = "bytes"
        response["X-Frame-Options"] = "SAMEORIGIN"
        if row.media_type == "image/svg+xml":
            response["Content-Security-Policy"] = SANDBOXED
        return response
    return FileResponse(row.file.open("rb"), as_attachment=True, filename=row.filename, content_type=row.media_type)


@router.get("/attachments/{attachment_id}/thumbnail")
def attachment_thumbnail(request, attachment_id: str):
    """A small preview of an image (downscaled with Pillow) or a video (a frame, with ffmpeg)."""
    from django_ergo.conversation.images import prepare_image

    row = visible_attachment(request.auth, attachment_id)
    if not has_preview(row):
        raise HttpError(404, "No preview for this file")
    if not row.file.storage.exists(row.file.name):
        raise HttpError(404, "This file's stored copy is missing")
    if row.media_type.startswith("video/"):
        prepared = video_frame(row)
    else:
        with row.file.open("rb") as handle:
            data = handle.read()
        if row.media_type == "image/svg+xml":
            # Pillow can't read SVG; an <img> never runs its scripts, and the sandbox covers a direct open.
            prepared = (data, row.media_type)
        else:
            prepared = prepare_image(data, row.media_type, THUMBNAIL_SIDE)
    if prepared is None:
        raise HttpError(404, "No preview for this file")
    response = HttpResponse(prepared[0], content_type=prepared[1])
    response["Cache-Control"] = "private, max-age=604800"
    response["Content-Security-Policy"] = SANDBOXED
    return response


def video_frame(row: ConversationAttachment) -> tuple[bytes, str] | None:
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
    guard = ["-format_whitelist", VIDEO_DEMUXERS, "-protocol_whitelist", protocols]
    scale = f"scale='min({THUMBNAIL_SIDE},iw)':-2"
    for seek in ("1", "0"):
        try:
            result = subprocess.run(
                ["ffmpeg", "-v", "error", *guard, "-ss", seek, "-i", source, "-frames:v", "1", "-vf", scale]
                + ["-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                capture_output=True,
                timeout=20,
                check=False,
                env=scrubbed_env(),
            )
        except (OSError, subprocess.TimeoutExpired):
            logger.warning("Attachment %s: no video frame", row.id, exc_info=True)
            return None
        if result.returncode == 0 and result.stdout:
            return result.stdout, "image/jpeg"
    return None


class PinIn(Schema):
    pinned: bool = True
    title: str | None = None  # the pin's label ("" clears it: the file name)
    icon: str | None = None  # an emoji ("" clears it: an icon for the file type)


@router.post("/attachments/{attachment_id}/pin", response=AttachmentOut)
def pin_attachment(request, attachment_id: str, payload: PinIn):
    row = visible_attachment(request.auth, attachment_id)
    labels = {k: v.strip() for k, v in (("title", payload.title), ("icon", payload.icon)) if v is not None}
    row.metadata = {**(row.metadata or {}), **labels, "pinned": payload.pinned}
    row.save(update_fields=["metadata", "updated_at"])
    return attachment_out(row)


@router.delete("/attachments/{attachment_id}")
def delete_attachment(request, attachment_id: str):
    row = visible_attachment(request.auth, attachment_id)
    if row.message_sequence is not None:
        raise HttpError(409, "Files sent with a message stay with the message")
    if row.file:
        row.file.delete(save=False)
    row.delete()
    return {"ok": True}


# -- pins and bot files --------------------------------------------------------------


@router.get("/sessions/{session_id}/pins")
def session_pins(request, session_id: str):
    from django_ergo.bots.pages import session_pins as pins_of

    session = visible_sessions(request.auth).filter(id=uuid_or_404(session_id)).first()
    if session is None:
        raise HttpError(404, "No such session")
    bot = get_bot(session.bot_name, request.auth)
    pins = pins_of(bot, session)
    for pin in pins:
        if pin["kind"] == "bot_file":
            pin["url"] = f"/api/bots/{bot.name}/files/{pin['path']}"
        else:
            pin["url"] = f"/api/attachments/{pin['id']}/download?inline=true"
    return pins


@router.get("/bot-errors")
def bot_errors(request):
    """Bot folders that didn't load, for admins (the others keep running)."""
    if not request.auth.is_superuser:
        return []
    from pathlib import Path

    return [
        {"folder": folder, "name": Path(folder).name, "error": error}
        for folder, error in sorted(getattr(registry(), "failed", {}).items())
    ]


@router.get("/pins")
def all_pins(request):
    """What's pinned in each of your chats, by session id (for the sidebar)."""
    from django_ergo.bots.pages import pin_label
    from django_ergo.bots.runtime import Bot as BotClass

    bots = registry()
    out: dict[str, list] = {}
    visible = navigation_sessions(request.auth).filter(user=request.auth)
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
    pinned = ConversationAttachment.objects.filter(metadata__pinned=True, session__in=visible).order_by("created_at")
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


@router.get("/bots/{bot_name}/files/{path:path}")
def bot_file(request, bot_name: str, path: str):
    """A page or asset from the bot folder. A page runs sandboxed, like a chat's pages (reviewed in
    the bot repo, but still no cookies and no app API); its relative asset references are
    rewritten to ``bot_asset`` URLs, since a sandboxed page can't send its login."""
    import posixpath

    from django_ergo.bots.pages import bot_file as find

    bot = get_bot(bot_name, request.auth)
    found = find(bot, path)
    if found is None:
        raise HttpError(404, "No such file")
    if found.suffix == ".jhtml":
        html = render_or_error(
            bot,
            found.read_text(),
            request.auth,
            found.stem,
            page_path=posixpath.normpath(path),
            asset_url=asset_urls(request.auth, bot_name),
        )
        return page_response(html, sandboxed=True)
    return folder_file_response(found)


@router.get("/bots/{bot_name}/assets/{token}/{path:path}", auth=None)
def bot_asset(request, bot_name: str, token: str, path: str):
    """An asset of a sandboxed bot-folder page (see ``page_assets``): the token in the URL stands
    in for the login the sandboxed page can't send. Never a page, which renders with data."""
    from django_ergo.bots.pages import bot_file as find

    user = user_for_token(token, bot_name)
    if user is None:
        raise HttpError(401, "This link has expired; reload the page")
    bot = get_bot(bot_name, user)
    found = find(bot, path)
    if found is None or found.suffix == ".jhtml":
        raise HttpError(404, "No such file")
    response = folder_file_response(found)
    # The page's origin is opaque, so its module scripts and fonts are cross-origin requests.
    response["Access-Control-Allow-Origin"] = "*"
    return response


def folder_file_response(found) -> FileResponse:
    """A bot-folder file. A document type (HTML, SVG) is sandboxed wherever it's served, so it
    never runs with the viewer's login."""
    from django_ergo.bots.pages import SERVED_SUFFIXES

    suffix = found.suffix.lower()
    response = FileResponse(found.open("rb"), content_type=SERVED_SUFFIXES[suffix])
    response["Cache-Control"] = "no-cache"
    response["X-Frame-Options"] = "SAMEORIGIN"
    if suffix in (".html", ".htm", ".svg"):
        response["Content-Security-Policy"] = SANDBOXED
    return response


# -- the bot folder, for admins ---------------------------------------------------------

TREE_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", ".mypy_cache", ".pytest_cache", ".ruff_cache"}
MAX_TREE_FILES = 3000
MAX_SOURCE_BYTES = 500_000


def bot_root(bot_name: str, user):
    if not user.is_superuser:
        raise HttpError(403, "Only an admin can browse a bot's files")
    root = get_bot(bot_name, user).definition.root_dir
    if root is None:
        raise HttpError(404, "This bot has no folder")
    return root.resolve()


def hidden(relative) -> bool:
    """Secrets never show: .env files and anything named like a secret file."""
    name = relative.name.lower()
    return name.startswith(".env") or name.endswith((".pem", ".key")) or "secret" in name


def shown(relative) -> bool:
    return not hidden(relative) and not any(part in TREE_SKIP_DIRS for part in relative.parts[:-1])


def proposal_view(bot_name: str, user, version: str):
    """The bot_management plugin holding ``version`` of this bot's folder, and the folder's
    path inside the repository ("" when the bot is the repository root)."""
    from pathlib import Path

    root = bot_root(bot_name, user)
    _, plugin = change_manager(bot_name, user)
    try:
        prefix = root.relative_to(plugin.repo)
    except ValueError:
        raise HttpError(404, "This bot's folder isn't in its manager's repository") from None
    if version != "draft" and not version.startswith("pr-"):
        raise HttpError(400, "version is live, draft or pr-<number>")
    return plugin, Path(prefix) if str(prefix) != "." else Path()


def in_folder(prefix, repo_path: str):
    """``repo_path`` relative to the bot folder, or None if it's outside."""
    from pathlib import Path

    path = Path(repo_path)
    if prefix == Path():
        return path
    return path.relative_to(prefix) if path.is_relative_to(prefix) else None


@router.get("/bots/{bot_name}/tree")
def bot_tree(request, bot_name: str, version: str = "live"):
    """Every file in the bot folder (sub-bots included), live or in a proposal, with what changed."""
    import os
    from pathlib import Path

    root = bot_root(bot_name, request.auth)
    if version != "live":
        plugin, prefix = proposal_view(bot_name, request.auth, version)
        try:
            paths, changed = plugin.version_files(version)
        except ValueError as e:
            raise HttpError(400, str(e)) from e
        files = []
        for repo_path in sorted(set(paths) | set(changed)):
            relative = in_folder(prefix, repo_path)
            if relative is None or not shown(relative):
                continue
            files.append({"path": str(relative), "size": 0, "status": changed.get(repo_path, "")})
        return {"files": files[:MAX_TREE_FILES], "truncated": len(files) > MAX_TREE_FILES}
    files = []
    for directory, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in TREE_SKIP_DIRS)
        for name in sorted(names):
            path = Path(directory) / name
            relative = path.relative_to(root)
            if hidden(relative) or path.is_symlink():
                continue
            files.append({"path": str(relative), "size": path.stat().st_size, "status": ""})
            if len(files) >= MAX_TREE_FILES:
                return {"files": files, "truncated": True}
    return {"files": files, "truncated": False}


def as_text(data: bytes | None) -> str | None:
    if data is None or len(data) > MAX_SOURCE_BYTES or b"\0" in data[:8000]:
        return None
    return data.decode("utf-8", "replace")


@router.get("/bots/{bot_name}/source/{path:path}")
def bot_source(request, bot_name: str, path: str, version: str = "live"):
    """One file of the bot folder: its text, or (for images and other binaries) where to see it.
    For a proposal, also the diff against the live file."""
    import difflib

    from django_ergo.bots.pages import bot_file
    from django_ergo.conversation.attachments import guess_media_type

    root = bot_root(bot_name, request.auth)
    target = (root / path).resolve()
    relative = target.relative_to(root) if target.is_relative_to(root) else None
    if relative is None or not shown(relative):
        raise HttpError(404, "No such file")
    media_type = guess_media_type(target.name)
    if version != "live":
        plugin, prefix = proposal_view(bot_name, request.auth, version)
        repo_path = str(prefix / relative)
        try:
            new = plugin.version_read(version, repo_path)
        except ValueError as e:
            raise HttpError(400, str(e)) from e
        old = plugin.live_read(repo_path)
        if new is None and old is None:
            raise HttpError(404, "No such file")
        new_text, old_text = as_text(new), as_text(old)
        diff = ""
        if new != old and (new is None or new_text is not None) and (old is None or old_text is not None):
            diff = "".join(
                difflib.unified_diff(
                    (old_text or "").splitlines(keepends=True),
                    (new_text or "").splitlines(keepends=True),
                    f"live/{relative}" if old is not None else "/dev/null",
                    f"{version}/{relative}" if new is not None else "/dev/null",
                )
            )
        return {
            "path": str(relative),
            "size": len(new or b""),
            "media_type": media_type,
            "text": new_text,
            "url": "",
            "deleted": new is None,
            "diff": diff,
        }
    if not target.is_file() or target.is_symlink():
        raise HttpError(404, "No such file")
    text = as_text(target.read_bytes()) if target.stat().st_size <= MAX_SOURCE_BYTES else None
    url = f"/api/bots/{bot_name}/files/{relative}" if bot_file(registry().get(bot_name), str(relative)) else ""
    return {
        "path": str(relative),
        "size": target.stat().st_size,
        "media_type": media_type,
        "text": text,
        "url": url,
        "deleted": False,
        "diff": "",
    }


@router.get("/bots/{bot_name}/proposals")
def bot_proposals(request, bot_name: str):
    """Proposed versions of this bot's folder: the unpublished draft and open pull requests
    that touch it."""
    from pathlib import Path

    bot_root(bot_name, request.auth)
    try:
        manager, plugin = change_manager(bot_name, request.auth)
    except HttpError:
        return {"managed_by": "", "proposals": []}
    _, prefix = proposal_view(bot_name, request.auth, "draft")
    out = []
    try:
        _, changed = plugin.version_files("draft")
        mine = {str(r): s for p, s in changed.items() if (r := in_folder(prefix, p)) is not None}
        if mine:
            out.append({"version": "draft", "title": "Unpublished changes", "number": None, "url": "", "changed": mine})
        if plugin.mode == "propose_pr":
            for pr in plugin.pull_requests():
                files = [f.get("path", "") for f in pr.get("files") or []]
                touched = [str(r) for p in files if (r := in_folder(prefix, p)) is not None]
                if touched or prefix == Path():
                    out.append(
                        {
                            "version": f"pr-{pr['number']}",
                            "title": pr.get("title", ""),
                            "number": pr["number"],
                            "url": pr.get("url", ""),
                            "changed": dict.fromkeys(touched, "M"),
                        }
                    )
    except (ValueError, OSError) as e:
        return {"managed_by": manager.name, "proposals": out, "error": str(e)}
    return {"managed_by": manager.name, "proposals": out}


# -- changes: proposals to the bot repo ------------------------------------------


class PullRequestOut(Schema):
    number: int
    title: str
    url: str
    branch: str
    author: str
    created_at: str
    body: str
    additions: int = 0
    deletions: int = 0
    changed_files: int = 0


class ChangesOut(Schema):
    managed_by: str
    repo: str
    mode: str
    draft_diff: str
    pull_requests: list[PullRequestOut]
    error: str = ""


def change_manager(bot: str, user=None):
    """The bot_management plugin that maintains ``bot``'s repo (its own, or a parent's)."""
    found = get_bot(bot, user)
    seen = set()
    current = found
    while current is not None and current.name not in seen:
        seen.add(current.name)
        plugin = current.plugin("bot_management")
        if plugin is not None:
            return current, plugin
        current = registry().get(current.parent_name) if current.parent_name in registry() else None
    raise HttpError(404, f"No bot manages {bot}'s repository (bot_management plugin)")


def require_admin(request):
    if not request.auth.is_superuser:
        raise HttpError(403, "Only an admin can merge or close changes")


@router.get("/bots/{bot}/changes", response=ChangesOut)
def bot_changes(request, bot: str):
    manager, plugin = change_manager(bot, request.auth)
    out = {
        "managed_by": manager.name,
        "repo": str(plugin.repo),
        "mode": plugin.mode,
        "draft_diff": "",
        "pull_requests": [],
    }
    try:
        out["draft_diff"] = plugin.draft_diff()
        if plugin.mode == "propose_pr":
            out["pull_requests"] = [
                {
                    "number": pr["number"],
                    "title": pr.get("title", ""),
                    "url": pr.get("url", ""),
                    "branch": pr.get("headRefName", ""),
                    "author": (pr.get("author") or {}).get("login", ""),
                    "created_at": pr.get("createdAt", ""),
                    "body": pr.get("body", ""),
                    "additions": pr.get("additions") or 0,
                    "deletions": pr.get("deletions") or 0,
                    "changed_files": pr.get("changedFiles") or 0,
                }
                for pr in plugin.pull_requests()
            ]
    except (ValueError, OSError) as e:
        out["error"] = str(e)
    return out


@router.get("/bots/{bot}/changes/{number}/diff")
def bot_change_diff(request, bot: str, number: int):
    _, plugin = change_manager(bot, request.auth)
    try:
        return {"diff": plugin.pull_request_diff(number)}
    except ValueError as e:
        raise HttpError(400, str(e)) from e


@router.post("/bots/{bot}/changes/{number}/merge")
def merge_bot_change(request, bot: str, number: int):
    require_admin(request)
    _, plugin = change_manager(bot, request.auth)
    try:
        return {"result": plugin.merge_pull_request(number)}
    except ValueError as e:
        raise HttpError(400, str(e)) from e


@router.post("/bots/{bot}/changes/{number}/close")
def close_bot_change(request, bot: str, number: int):
    require_admin(request)
    _, plugin = change_manager(bot, request.auth)
    try:
        return {"result": plugin.close_pull_request(number)}
    except ValueError as e:
        raise HttpError(400, str(e)) from e


@router.post("/bots/{bot}/changes/draft/discard")
def discard_bot_draft(request, bot: str):
    require_admin(request)
    _, plugin = change_manager(bot, request.auth)
    return {"result": plugin.discard()}
