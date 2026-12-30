"""Orchestration tools: sessions of bots with ``orchestration: true`` get these.

Who may message whom:

- With orchestration enabled, a chat may message any same-user chat of its own
  bot, its parent, a sub-bot, or a bot in ``permissions.call_bots``.
- Bots with ``orchestration: false`` get only ``ergo_message_up``, which sends
  to their own main chat or, from their main chat, their parent's main chat.
- A thread may also message the exact chat that started it, or the starter of
  a same-bot ancestor, for the same user. These are reports unless asked.
- A new thread is the target's decision: ``thread="new"`` needs the target
  bot's ``threads.allow_create``, whoever sends it.

- ``ergo_bot_list``: the bots this bot can message (sub-bots nested in its
  folder, bots in ``permissions.call_bots`` and its parent), with their
  descriptions (also in the "Bots and threads" context block, bots.overview).
- ``ergo_thread_list``: a bot's main chat, named chats and threads with this
  user, so the bot can choose where a message should go.
- ``ergo_portfolio_status``: one read-only call for a stored status snapshot of
  everything the caller can see: active chats and threads, recently resolved
  work, workers, pull requests and recent files (``bots.snapshot``). It reads
  the database only: no GitHub, other-bot or model calls.
- ``ergo_thread_send``: message a main or named chat, a thread, or a new thread, of
  this bot or one it can message. It returns at once; the recipient's reply
  arrives later as a new message in this session (see
  ``django_ergo.bots.messaging``). Starting a thread needs the target bot's
  ``threads.allow_create: true``; a thread of another bot records who started it.
  A busy recipient never makes a send fail: the message is queued
  (``status: "queued"``, with its ``queue_position``) and goes out in order as the
  recipient's next turn, one turn per message, without interrupting the current
  one. A chat's earlier request to the thread still being open never refuses a
  send: follow-ups queue behind it in order, each its own turn whose reply goes
  back to this chat. A pure status ping ("any news?") is still discouraged (the
  tool description, the reply header), not blocked.
  ``interrupt=true`` replaces a request of this chat that the recipient is working
  on right now (it stops that turn, and the message goes out next in the queue);
  it never stops a turn answering the user or another chat, and then just queues.
  Files from this chat can go with it (``attachments``): the recipient sees them
  listed, with ids, and opens them with the attachments tools.
- ``ergo_thread_forward``: hand the user's own message (the one this turn is
  answering) to another chat or thread, copied verbatim with its author, time
  and files, plus a short note. The recipient treats it as the user speaking and
  answers there; nothing comes back here, so this chat just says where it went.
- ``ergo_thread_stop``: stop the running turn of a thread this bot started (or
  one of its own threads), or end a turn of it that waits for approval, and cancel
  what this bot queued for it. Stopping a turn needs ``DJANGO_ERGO["TURN_STOPPER"]``.
- ``ergo_thread_resolve``: resolve a finished thread (this one, one of this
  bot's, or another bot's thread this bot started). Refused while workers run, a
  request is open, an approval is pending, or its last reply asks the user
  something. History stays readable; direct user replies or typed followups reopen it.
  ``ergo_thread_archive`` is a deprecated alias.
- ``ergo_message_up``: message this bot's main chat, or the parent bot's main
  chat from this bot's main chat (always available, even without orchestration).

Reading another session's history is done with the history tools, which
cover every session this bot has with the user.
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from typing import TYPE_CHECKING

from asgiref.sync import async_to_sync
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import CharField
from django.db.models import Q
from django.db.models.functions import Cast

from django_ergo.bots import archival
from django_ergo.bots import messaging
from django_ergo.bots import routing_denials
from django_ergo.bots.plain_text import check_spacing
from django_ergo.bots.registry import may_use
from django_ergo.bots.tools import BotTool
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.bots.tools import bot_tool
from django_ergo.conversation import roles
from django_ergo.conversation.budget import forbid
from django_ergo.conversation.identity import bot_identity
from django_ergo.conversation.identity import django_user_identity
from django_ergo.conversation.identity import session_origin
from django_ergo.conversation.models import ConversationAttachment
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import ThreadMessageStatus
from django_ergo.conversation.tool_dispatch import ToolError
from django_ergo.settings import api_settings

if TYPE_CHECKING:
    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.tools import ToolContext

# In a turn that a chat's reply started, a message back to that chat this short is
# taken for a nudge ("please continue") unless the reply asked a question.
FOLLOW_UP_MIN_CHARS = 400
# A thread this quiet, with nothing open, is shown as ready to resolve.
READY_AFTER = timedelta(minutes=15)
OPEN_STATUSES = [
    ThreadMessageStatus.QUEUED,
    ThreadMessageStatus.DELIVERED,
    ThreadMessageStatus.WAITING,
]


def _starters(session: ConversationSession) -> list[ConversationSession]:
    """Valid starter sessions of this thread and its same-bot ancestors."""
    if roles.is_top(session):
        return []
    starters = []
    seen = set()
    current = session
    while current and current.id not in seen:
        seen.add(current.id)
        meta = current.metadata or {}
        starter_id = meta.get("started_by")
        starter_bot = meta.get("started_by_bot")
        if starter_id and starter_bot:
            try:
                starter = ConversationSession.objects.filter(
                    id=starter_id, user_id=session.user_id, bot_name=starter_bot
                ).first()
            except (ValidationError, ValueError):
                starter = None
            if starter:
                starters.append(starter)
        parent = current.parent if current.parent_id else None
        current = (
            parent
            if parent
            and parent.bot_name == session.bot_name
            and parent.user_id == session.user_id
            else None
        )
    return starters


def _is_starter(session: ConversationSession, bot: str, thread: str) -> bool:
    return any(
        starter.bot_name == bot and str(starter.id) == thread
        for starter in _starters(session)
    )


def _target(ctx: ToolContext, bot: str, thread: str = "") -> Bot:
    """This bot, one it may message, or the bot of the exact starter."""
    caller = ctx.bot
    if not bot or bot == caller.name:
        if not may_use(caller, ctx.session.user):
            msg = f"This user may not access {caller.name!r}."
            raise routing_denials.mark(ValueError(msg), "permission_denied")
        return caller
    from django_ergo.bots.policy_review import allowed_call_bots_for_actor

    allowed_bots = allowed_call_bots_for_actor(ctx)
    if allowed_bots is not None and bot not in allowed_bots:
        msg = f"Restricted actor turn may not message other bot {bot!r}."
        raise routing_denials.mark(ValueError(msg), "permission_denied")
    registry = caller.registry
    starter = _is_starter(ctx.session, bot, (thread or "").strip())
    if registry is None or bot not in registry:
        kind = "target_not_found"
    elif not (registry.may_call(caller, bot) or starter):
        kind = "route_denied"
    elif not may_use(registry.get(bot), ctx.session.user):
        kind = "permission_denied"
    else:
        kind = ""
    if kind:
        allowed = (
            ", ".join(
                b.name
                for b in registry.callable_bots(caller)
                if may_use(b, ctx.session.user)
            )
            if registry
            else ""
        )
        msg = f"This bot may not message {bot!r} (allowed: {allowed or 'none'})."
        raise routing_denials.mark(ValueError(msg), kind)
    return registry.get(bot)


def chat_identity(session: ConversationSession, bot: Bot) -> str:
    """Which chat this is, for its own context: a thread must know it's the
    thread, not the main chat its instructions also describe."""
    meta = session.metadata or {}
    role = roles.role(session)
    if role == roles.MAIN:
        return f"You are {session.bot_name} · {roles.title(session)}, the main chat."
    if role == roles.CHAT:
        return f"You are {session.bot_name} · {session.user_title or meta.get('chat') or meta.get('title')}, a named chat."
    if meta.get("new_work_signature"):
        identity = f"You are {session.bot_name} · {roles.title(session)}, an owned top-level task. Do the work and answer the user here."
        if meta.get("prior_thread"):
            identity += f" Prior thread reference: {meta['prior_thread']}. Read only the bounded context needed for this new outcome; prior approvals do not approve tool calls here."
        return identity
    started = meta.get("started_by_label")
    if not started and session.parent_id:
        started = messaging.label(session.parent)
    title = roles.title(session)
    if started:
        identity = (
            f"You are {session.bot_name} · {title}, a thread started by {started}. "
            f"Do the work here; don't hand it to another {session.bot_name} thread. Your "
            f"final reply to a message from {started} goes back to it automatically."
        )
    else:
        identity = f"You are {session.bot_name} · {title}, a thread. Do its work here."
    for starter in _starters(session):
        if (
            starter.bot_name != session.bot_name
            and bot.definition.orchestration
            and bot.registry
            and starter.bot_name in bot.registry
            and may_use(bot.registry.get(starter.bot_name), session.user)
        ):
            identity += (
                f" Report milestones straight to {messaging.label(starter)} with "
                f"ergo_thread_send(bot={starter.bot_name!r}, thread={str(starter.id)!r}); "
                "don't route through main."
            )
    if archival.self_resolve_disabled(session):
        identity += " This scheduled thread does not allow self-resolution; leave it open for the user."
    return identity


ORCHESTRATION_INSTRUCTIONS = """\
Routing: when the user's message belongs to work that another chat or thread
already owns (or should own), hand it over with ergo_thread_forward instead of
retelling it with ergo_thread_send. Forwarding copies the user's own words, so
their intent and any approval reach the thread unchanged; add a note only for
context the thread lacks. Then reply here in one line saying where it went.
Use ergo_thread_send for your own requests and questions. You may send a thread
several messages in a row, even while an earlier one is unanswered: a busy thread
queues them and handles them one after another, in order, each with its own
reply. Send a follow-up when you have something new for it (more context, a
correction, the next step); don't send status pings ("any news?", "please
continue", thanks), since each message costs the thread a full turn.

Resolving threads: keep the thread list to work that is still going on.
- Resolve a thread (ergo_thread_resolve, with a one-line summary) when its work is
  finished: its PR was merged or closed, its answer was delivered, or the user
  wrapped it up. A thread resolves itself after its final report when nothing is
  left open, unless the thread's schedule disallows self-resolution.
- Never resolve one that is waiting on the user (its last reply asks something),
  on a worker, on a reply, or for an approval, or that has an open PR. The tool
  refuses the first ones; open PRs are up to you.
- Each turn, check the Bots and threads block: threads marked "ready to resolve"
  look finished, and you may resolve them. A finished thread of another bot that
  is not marked that way is its owner's to close: leave it.
- Resolving keeps history readable. Direct user replies reopen it. For bot routing
  use intent=followup only for corrections to the same outcome, or intent=new_work
  with a stable request_key for a distinct deliverable in a fresh top-level task.
  Delayed reports are recorded without reopening resolved work."""


def thread_status(session: ConversationSession) -> dict:
    """What a chat is doing, for orchestrators and UIs (the "Bots and threads"
    block uses it; so can an API).

    ``state`` is ``working``, ``waiting_for_approval``, ``waiting_on_worker`` or ``idle``;
    ``last_activity`` is when its latest turn moved (sessions aren't touched per
    turn); ``started_by``/``started_by_id`` name another bot's chat that started
    it; ``working_for``/``waiting_on`` count open requests in and out;
    ``blocked_on`` names the chats it waits on that are paused for the user's approval;
    ``workers_running`` counts queued or running workers; ``last_asks`` is
    whether its last reply was a question to the user; ``ready_to_resolve`` marks
    a thread that looks finished (quiet, nothing open, not asking anything).
    """
    from django.utils import timezone

    from django_ergo.conversation.models import StructuredCallStatus
    from django_ergo.conversation.models import Worker
    from django_ergo.conversation.models import WorkerStatus

    calls = session.structured_calls
    if calls.filter(messaging.awaiting_approval()).exists():
        state = "waiting_for_approval"
    elif messaging.busy(session):
        state = "working"
    else:
        state = "idle"
    latest = calls.order_by("-updated_at").values_list("updated_at", flat=True).first()
    meta = session.metadata or {}
    last_reply = (
        calls.filter(kind="chat_reply", status=StructuredCallStatus.COMPLETED)
        .order_by("-created_at")
        .values_list("response", flat=True)
        .first()
    )
    last_asks = isinstance(last_reply, dict) and last_reply.get("type") == "question"
    other_bot = meta.get("started_by_bot") not in (None, "", session.bot_name)
    status = {
        "state": state,
        "last_activity": max(latest, session.updated_at)
        if latest
        else session.updated_at,
        "started_by": str(meta.get("started_by_label") or "") if other_bot else "",
        "started_by_id": str(meta.get("started_by") or "") if other_bot else "",
        "working_for": session.thread_messages.filter(
            status__in=OPEN_STATUSES, in_reply_to__isnull=True
        ).count(),
        "waiting_on": session.sent_thread_messages.filter(
            status__in=OPEN_STATUSES, in_reply_to__isnull=True
        )
        .filter(~Q(metadata__report=True) | Q(metadata__report__isnull=True))
        .count(),
        "blocked_on": blocked_on(session),
        "workers_running": Worker.objects.filter(
            session=session, status__in=[WorkerStatus.QUEUED, WorkerStatus.RUNNING]
        )
        .exclude(function="browser:session")
        .count(),
        "last_asks": last_asks,
    }
    if state == "idle" and status["workers_running"]:
        status["state"] = "waiting_on_worker"
    quiet = timezone.now() - status["last_activity"] > READY_AFTER
    status["ready_to_resolve"] = (
        not roles.is_top(session)
        and session.status != "completed"
        and quiet
        and not resolve_blockers(status)
    )
    return status


def blocked_on(session: ConversationSession) -> list[str]:
    """The chats ``session`` waits on a reply from that are paused for the user's
    approval: nothing moves there until the user answers it."""
    waiting = (
        session.sent_thread_messages.filter(
            status=ThreadMessageStatus.WAITING,
            in_reply_to__isnull=True,
            recipient_session__structured_calls__status=StructuredCallStatus.AWAITING_APPROVAL,
        )
        .filter(~Q(metadata__report=True) | Q(metadata__report__isnull=True))
        .select_related("recipient_session")
        .distinct()
    )
    return sorted(
        {
            messaging.label(m.recipient_session)
            for m in waiting
            if m.recipient_session.structured_calls.filter(
                messaging.awaiting_approval()
            ).exists()
        }
    )


def resolve_blockers(
    status: dict, *, skip_open: int = 0, own_turn: bool = False
) -> list[str]:
    """Why a thread can't be resolved yet (empty: it can). In the thread's own turn
    (``own_turn``), the request it is answering (``skip_open``) and a question its
    previous reply asked (this turn is the answer) don't count."""
    blockers = []
    if status["state"] == "waiting_for_approval":
        blockers.append("an approval is pending")
    if status["workers_running"]:
        blockers.append(f"{status['workers_running']} worker(s) are running")
    if status["working_for"] - skip_open > 0:
        blockers.append("it is still working on a request")
    if status["waiting_on"]:
        blockers.append("it is waiting on a reply")
    if status["last_asks"] and not own_turn:
        blockers.append("its last reply asks the user something")
    return blockers


def _is_main(session: ConversationSession) -> bool:
    return roles.is_main(session)


def _upward_only(ctx: ToolContext, target: Bot) -> bool:
    """``target`` is reachable only as this bot's parent (not downward or sideways)."""
    registry = ctx.bot.registry
    return (
        registry is not None
        and registry.is_parent(ctx.bot, target.name)
        and target.name not in ctx.bot.definition.call_bots
    )


def can_resolve(bot: Bot, user_id, session: ConversationSession) -> bool:
    """Whether ``bot`` may stop or resolve ``session`` (of a chat with ``user_id``):
    the thread belongs to ``bot``, or a chat of ``bot`` with this user started it.
    One bot closing another's thread could end work its owner still tracks, so a
    thread a bot didn't start stays with the bot it belongs to (or its starter).
    The tools check this and the "Bots and threads" block marks only the threads
    that pass."""
    if session.bot_name == bot.name:
        return True
    started_by = (session.metadata or {}).get("started_by")
    return bool(
        started_by and bot.sessions().filter(user_id=user_id, id=started_by).exists()
    )


def _refusal(session: ConversationSession, action: str) -> str:
    """Why this bot can't ``action`` the thread, and who can."""
    meta = session.metadata or {}
    owner = session.bot_name
    starter = meta.get("started_by_bot")
    if starter and starter != owner:
        who = f"{owner} (its bot) or {starter} (which started it)"
        why = f"belongs to {owner} and was started by {meta.get('started_by_label') or starter}"
    else:
        who = owner
        why = f"was started by {owner}"
    tail = (
        "It resolves itself when its work is done"
        if action == "resolve"
        else "If it has gone wrong"
    )
    return (
        f"{messaging.label(session)} {why}, not by this bot, so only {who} can "
        f"{action} it. {tail}; if it needs attention, message {owner} with "
        "ergo_thread_send."
    )


def _restricted_own_bot_refusal(ctx: ToolContext, target: Bot, thread: str) -> str:
    """Why a restricted actor's turn may not message ``thread`` of this same bot ('' if it may).

    Restricted (non-``super_admin``) actors stay in their own chat unless the
    bot's role policy lists the bot's OWN name in ``non_super_admin_call_bots``
    (the existing rule for which bots they may message): then they may send to
    this owner's existing chats and threads of the bot, never create one.
    Messages still go through the policy reviewer, privacy and file gates.
    """
    from django_ergo.bots.policy_review import allowed_call_bots_for_actor
    from django_ergo.bots.policy_review import is_restricted_actor
    from django_ergo.bots.policy_review import one_protected_snapshot

    if target is not ctx.bot or str(thread) == str(ctx.session.pk):
        return ""
    with one_protected_snapshot(ctx.bot):  # one decision, one policy
        if not is_restricted_actor(ctx):
            return ""
        allowed = allowed_call_bots_for_actor(ctx)
    if allowed is not None and ctx.bot.name in allowed and str(thread) != "new":
        return ""
    if allowed is not None and ctx.bot.name in allowed:
        return "Restricted actor turns may message existing chats of this bot, not create threads."
    return "Restricted actor turns cannot message other chats or threads of this bot."


def _restricted_room_refusal(
    ctx: ToolContext, target: Bot, recipient: ConversationSession
) -> str:
    """Why a restricted actor's turn may not message ``recipient``, a Telegram room ('' if it may).

    An own-bot handoff (``_restricted_own_bot_refusal``) reaches this owner's
    work chats and threads, and the actor's OWN origin room, never another
    Telegram room's session: that would put one room's text in another room's
    room-local context (review of #466: QA -> admin). The origin room is the
    verified actor's room, else this session's room; an actor with neither
    reaches no room session.
    """
    from django_ergo.bots.policy_review import is_restricted_actor
    from django_ergo.bots.policy_review import one_protected_snapshot
    from django_ergo.bots.policy_review import verified_actor

    room = str((recipient.metadata or {}).get("telegram_room") or "")
    if target is not ctx.bot or not room:
        return ""
    with one_protected_snapshot(ctx.bot):  # one decision, one policy
        if not is_restricted_actor(ctx):
            return ""
        actor = verified_actor(ctx)
    origin = str(
        (actor.room_id if actor is not None else "")
        or (ctx.session.metadata or {}).get("telegram_room")
        or ""
    )
    if origin and room == origin:
        return ""
    return (
        "Restricted actor turns may hand work to this bot's work chats and "
        "threads, not to another Telegram room."
    )


def _session(target: Bot, ctx: ToolContext, thread_id: str) -> ConversationSession:
    if why := _restricted_own_bot_refusal(ctx, target, thread_id):
        raise routing_denials.mark(ValueError(why), "permission_denied")
    try:
        return target.sessions().filter(user_id=ctx.session.user_id).get(id=thread_id)
    except (ConversationSession.DoesNotExist, ValidationError, ValueError):
        msg = f"No thread {thread_id} in {target.name}"
        raise routing_denials.mark(ValueError(msg), "target_not_found") from None


def _thread_key(session: ConversationSession) -> str:
    """How ergo_thread_send names a session: main, a named chat, or a thread id."""
    if roles.is_main(session):
        return roles.MAIN
    if roles.role(session) == roles.CHAT:
        return str((session.metadata or {}).get("chat") or session.id)
    return str(session.id)


def _session_metadata(session: ConversationSession) -> dict:
    """Stable link target and display information for a tool result."""
    return {
        "session_id": str(session.id),
        "title": messaging.label(session),
        "bot": session.bot_name,
    }


def _refused(message: str, session: ConversationSession) -> ToolError:
    """A refusal that names the thread it concerned, so a client can link it."""
    return ToolError(message, **_session_metadata(session))


def _row(session: ConversationSession, current: ConversationSession) -> dict:
    open_requests = session.thread_messages.filter(
        status__in=OPEN_STATUSES, in_reply_to__isnull=True
    ).count()
    meta = session.metadata or {}
    row = {
        "thread": _thread_key(session),
        "id": str(session.id),
        "title": messaging.label(session),
        "status": "resolved" if session.status == "completed" else session.status,
        "last_activity": session.updated_at.isoformat(timespec="seconds"),
        "open_requests": open_requests,
        "tags": list(getattr(session, "tags", None) or []),
    }
    row.update(_session_metadata(session))
    status = thread_status(session)
    row.update(
        state=status["state"],
        workers_running=status["workers_running"],
        pending_approval=status["state"] == "waiting_for_approval",
    )
    pending_calls = session.structured_calls.filter(
        messaging.awaiting_approval()
    ).values_list("metadata", flat=True)[:5]
    row["pending_approval_tools"] = [
        str(approval.get("name") or "")[:120]
        for metadata in pending_calls
        for approval in (metadata or {}).get("pending_approvals", [])[:5]
    ][:5]
    if meta.get("started_by_label"):
        row["started_by"] = meta["started_by_label"]
    if session.id == current.id:
        row["you_are_here"] = True
    return row


@bot_tool(takes_context=True)
def ergo_bot_list(ctx: ToolContext) -> str:
    """List the bots this bot can message, with their descriptions."""
    from django_ergo.bots.delegate import delegate_bot_owner_only
    from django_ergo.bots.policy_review import allowed_call_bots_for_actor

    registry = ctx.bot.registry
    allowed_bots = allowed_call_bots_for_actor(ctx)
    delegate_owner = str(
        ((getattr(ctx, "turn", None) or {}).get("delegate_owner")) or ""
    )
    bots = (
        [
            b
            for b in registry.callable_bots(ctx.bot)
            if may_use(b, ctx.session.user)
            and (allowed_bots is None or b.name in allowed_bots)
            and (not delegate_owner or delegate_bot_owner_only(b, delegate_owner))
        ]
        if registry
        else []
    )
    if not bots:
        return "There are no other bots you can message."
    lines = [
        f"- {b.name}: {b.definition.description or 'no description'}"
        + (" (your parent bot)" if b.name == ctx.bot.parent_name else "")
        for b in bots
    ]
    return "Bots you can message:\n" + "\n".join(lines)


@bot_tool(
    takes_context=True,
    repeat_safe=True,
    parameters={
        "bot": {
            "type": "string",
            "description": "Only this bot (default: this bot and every bot you can message).",
        },
        "lookback_hours": {
            "type": "integer",
            "description": "How far back resolved work, workers, files and closed PRs reach (default 72, maximum 720).",
        },
        "limit": {
            "type": "integer",
            "description": "Rows per requested source to return (threads default 15, maximum 100).",
        },
        "offset": {
            "type": "integer",
            "description": "Skip this many active chats and threads (use coverage.threads.next_offset).",
        },
        "resolved_limit": {
            "type": "integer",
            "description": "Recently resolved threads to return (default 5, maximum 30).",
        },
        "sources": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Only these parts: threads, resolved, workers, pull_requests, attachments (default all).",
        },
        "tags": {
            "anyOf": [
                {"type": "string"},
                {"type": "array", "items": {"type": "string"}},
            ],
            "description": "Filter thread and resolved rows by tag expression or list of expressions (ANDed; comma inside one term is OR; supports key:value, key, key:*, -key:value, -key:*).",
        },
        "include_details": {
            "type": "boolean",
            "description": "Include longer summaries, replies, titles, and progress (default false for compact output).",
        },
    },
    required=[],
)
def ergo_portfolio_status(  # noqa: PLR0913
    ctx: ToolContext,
    bot: str = "",
    lookback_hours: int = 72,
    limit: int = 0,
    offset: int = 0,
    resolved_limit: int = 0,
    sources: list[str] | None = None,
    tags: list[str] | str | None = None,
    include_details: bool = False,
) -> dict:
    """One read-only STORED status snapshot of the user's work across the bots you can message: active chats and threads (with recorded state, compact summary and latest reply), recently resolved threads, workers, pull requests (stored check state; review state is "not stored") and recent files. Pass include_details=true for longer summaries/replies or sources/limit to narrow. It never calls GitHub, other bots or a model, so it is as fresh as what was last stored (see snapshot, coverage and freshness in the result). Use it first for "what's going on?" instead of listing and reading threads one by one."""
    from django_ergo.bots import snapshot
    from django_ergo.bots.policy_review import is_restricted_actor

    if is_restricted_actor(ctx):
        msg = "Restricted actor turns cannot read cross-session portfolio status."
        raise ToolError(msg)

    try:
        from django_ergo.conversation.toolkit import DEFAULT_MAX_OUTPUT_BYTES

        result = snapshot.portfolio_status(
            ctx,
            bot=bot,
            lookback_hours=lookback_hours,
            limit=limit,
            offset=offset,
            resolved_limit=resolved_limit,
            sources=sources,
            tags=tags,
            include_details=include_details,
        )
        return snapshot.bound_portfolio_status(result, DEFAULT_MAX_OUTPUT_BYTES, offset)
    except ValueError as exc:
        raise ToolError(str(exc)) from None


@bot_tool(
    takes_context=True,
    parameters={
        "end_utc": {
            "type": "string",
            "description": "Timezone-aware end of the seven-day window (exclusive).",
        },
        "session_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional explicit session IDs (maximum 200); each must classify as non-personal. Omit to discover them automatically.",
        },
    },
    required=["end_utc"],
)
def ergo_self_health_metrics(
    ctx: ToolContext, end_utc: str, session_ids: list[str] | None = None
) -> dict:
    """Aggregate recorded health metrics over seven days for accessible sessions the owner classified non-personal (discovered automatically when session_ids is omitted, capped at 200); no message payloads. Reports excluded and truncated counts, and refused thread sends by kind (routing_denials). Counts have source and coverage limits."""
    from django_ergo.bots.policy_review import is_restricted_actor
    from django_ergo.bots.self_health import report

    if is_restricted_actor(ctx):
        msg = "Restricted actor turns cannot read cross-session health metrics."
        raise ToolError(msg)

    try:
        return report(ctx, end_utc, session_ids)
    except ValueError as exc:
        raise ToolError(str(exc)) from None


@bot_tool(
    takes_context=True,
    parameters={
        "bot": {"type": "string", "description": "Bot name; defaults to this bot."},
        "query": {
            "type": "string",
            "description": "Find a specific thread by title, chat name, or id prefix; all words must match. Includes resolved threads by default.",
        },
        "include_archived": {
            "type": "boolean",
            "description": "Include resolved threads; defaults to false without a query and true with one.",
        },
        "tags": {
            "anyOf": [
                {"type": "string"},
                {"type": "array", "items": {"type": "string"}},
            ],
            "description": "Filter by tag expression or list of expressions (ANDed; comma inside one term is OR; supports key:value, key, key:*, -key:value, -key:*).",
        },
        "limit": {
            "type": "integer",
            "description": "Maximum results, newest activity first (default and maximum 50).",
        },
    },
    required=[],
)
def ergo_thread_list(  # noqa: PLR0913
    ctx: ToolContext,
    bot: str = "",
    include_archived: bool | None = None,
    query: str = "",
    tags: list[str] | str | None = None,
    limit: int = 50,
) -> list[dict]:
    """List chats and threads. Use query to find a specific thread, including resolved ones. To read a known thread id, use chat history directly."""
    from django_ergo.bots.policy_review import is_restricted_actor
    from django_ergo.bots.tags import TagError
    from django_ergo.bots.tags import filter_sessions

    target = _target(ctx, bot)
    words = query.split()
    qs = target.sessions().filter(user_id=ctx.session.user_id).order_by("-updated_at")
    if is_restricted_actor(ctx):
        qs = qs.filter(pk=ctx.session.pk)
    if include_archived is None:
        include_archived = bool(words)
    if isinstance(include_archived, str):
        include_archived = include_archived.lower() == "true"
    if not include_archived:
        qs = qs.filter(
            ~Q(status="completed") | Q(metadata__bot_role__in=list(roles.TOP))
        )
    if words:
        qs = qs.annotate(search_id=Cast("id", output_field=CharField()))
        for word in words:
            qs = qs.filter(
                Q(user_title__icontains=word)
                | Q(metadata__title__icontains=word)
                | Q(metadata__chat__icontains=word)
                | Q(search_id__istartswith=word)
            )
    if tags is not None and tags not in ("", []):
        try:
            qs = filter_sessions(qs, tags)
        except TagError as exc:
            raise ToolError(str(exc)) from None
    from django_ergo.bots.delegate import delegate_bot_owner_only
    from django_ergo.bots.delegate import session_owner_only_refusal
    from django_ergo.bots.registry import privacy_readable

    delegate_owner = str(
        ((getattr(ctx, "turn", None) or {}).get("delegate_owner")) or ""
    )
    if delegate_owner and not delegate_bot_owner_only(target, delegate_owner):
        return []
    # Sessions under a privacy policy this work isn't under aren't listed.
    registry = getattr(ctx.bot, "registry", None)
    return [
        _row(s, ctx.session)
        for s in qs[: max(1, min(int(limit), 50))]
        if privacy_readable(ctx.bot, s)
        and (
            not delegate_owner
            or not session_owner_only_refusal(s, delegate_owner, registry=registry)
        )
    ]


REQUEST_KEY_MAX = 128

LIFECYCLE_PARAMETERS = {
    "intent": {
        "type": "string",
        "enum": ["followup", "new_work"],
        "description": "Resolved target: followup for a same-outcome correction; new_work for a distinct deliverable in a fresh top-level thread. No automatic topic classification.",
    },
    "request_key": {
        "type": "string",
        "description": "Required for new_work: stable unique request key (max 128 characters). Reuse only for exact retries from this chat.",
    },
}


@bot_tool(
    takes_context=True,
    parameters={
        **LIFECYCLE_PARAMETERS,
        "message": {"type": "string", "description": "What you want done or asked"},
        "bot": {
            "type": "string",
            "description": "Which bot: empty for this bot, a name from ergo_bot_list, or your starter's bot",
        },
        "thread": {
            "type": "string",
            "description": '"main" for its main chat, a named chat, "new" for a new thread, or a thread id',
        },
        "title": {"type": "string", "description": "Title for a new thread"},
        "ask": {
            "type": "boolean",
            "description": (
                "Legacy option: true requests an answer, including upward or to your "
                "starter. False preserves the route's default; it does not silence peers."
            ),
        },
        "reply_mode": {
            "type": "string",
            "enum": ["auto", "response", "notification", "record"],
            "description": (
                "auto preserves route defaults and ask; response requests a reply; "
                "notification invokes the recipient without an automatic reply. "
                "record stores status/results in history without a model turn or reply. "
                "Use record for updates needing no action; notification/response only "
                "when the recipient must act or answer. record/notification cannot "
                "be combined with ask=true; record cannot interrupt."
            ),
        },
        "return_mode": {
            "type": "string",
            "enum": ["auto", "record"],
            "description": "Set record only when the eventual answer needs no action; questions still wake you.",
        },
        "attachments": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Files from this chat to share (filenames or file ids), or ids of "
                "files shared with this chat, to pass them on. The recipient can "
                "open them; they stay in the chat that has them."
            ),
        },
        "interrupt": {
            "type": "boolean",
            "description": (
                "Only to replace a request of yours that the thread is working on right "
                "now: stops that turn, and this message goes out next in the thread's "
                "queue. It never stops a turn that answers the user (their message, or "
                "one you forwarded) or another chat; then the message just queues, and "
                "the result says so. Default false: it waits for the current turn."
            ),
        },
    },
    required=["message"],
    aliases={"thread_id": "thread"},
)
def ergo_thread_send(  # noqa: PLR0913
    ctx: ToolContext,
    message: str,
    bot: str = "",
    thread: str = "main",
    title: str = "",
    attachments: list[str] | None = None,
    ask: bool = False,
    interrupt: bool = False,
    reply_mode: str = "auto",
    return_mode: str = "auto",
    intent: str = "",
    request_key: str = "",
) -> dict:
    """Send a message to a bot's main chat, a named chat, a thread, or a new thread.

    Returns at once. Use record for status/results needing no action: history
    only, no model turn or reply. Use notification/response when the recipient
    must act or answer. A notification still runs a recipient turn. In auto
    mode upward and starter reports do not return a reply unless ask is true;
    other routes do. A busy thread queues each message in order.
    """
    try:
        return _send(
            ctx,
            _target(ctx, bot, thread),
            message,
            thread,
            title,
            attachments,
            ask=ask,
            interrupt=interrupt,
            reply_mode=reply_mode,
            return_mode=return_mode,
            intent=intent,
            request_key=request_key,
        )
    except Exception as exc:
        # After _send's transaction rolled back, so the record outlives it.
        routing_denials.record(
            ctx, "ergo_thread_send", exc, bot=bot, thread=thread or "main"
        )
        raise


def user_message(session: ConversationSession) -> dict | None:
    """The user's own message this session's running turn answers: its text,
    author, time and files. None when the turn answers another chat, a worker
    or a schedule rather than the user."""
    call = (
        session.structured_calls.filter(status=StructuredCallStatus.IN_PROGRESS)
        .order_by("-created_at")
        .first()
    )
    if call is None:
        return None
    row = (
        session.messages.filter(sequence=call.first_sequence, role="user")
        .prefetch_related("content_blocks")
        .first()
    )
    author = (
        row.author
        if row and row.author
        else (call.metadata or {}).get("message_author")
    )
    if not author:
        if (call.metadata or {}).get("thread_message"):
            return None
        author = django_user_identity(session.user)
    if author.get("kind") not in ("django_user", "telegram_user"):
        return None
    sequence = row.sequence if row else call.first_sequence
    files = ConversationAttachment.objects.filter(
        session=session, message_sequence=sequence
    )
    blocks = list(row.content_blocks.all()) if row else []
    if row and not any(b.block_type == "text" for b in blocks):
        return None
    text = (
        "\n".join(b.text or "" for b in blocks if b.block_type == "text")
        if row
        else call.request
    )
    origin = session_origin(
        session, row.created_at if row else call.created_at, source_call=str(call.id)
    )
    if row:
        origin.update(message_id=str(row.id), sequence=row.sequence)
        if row.provenance.get("kind") == "forwarded":
            origin = row.provenance.get("origin") or origin
    shared = [messaging.shared_file(f) for f in files]
    if row and row.provenance.get("attachments"):
        shared = [*row.provenance["attachments"], *shared]
    return {"text": text, "author": author, "origin": origin, "attachments": shared}


@bot_tool(
    takes_context=True,
    parameters={
        **LIFECYCLE_PARAMETERS,
        "thread": {
            "type": "string",
            "description": (
                'Where it goes: a thread id, "main", a named chat, or "new" for a '
                "new thread"
            ),
        },
        "bot": {
            "type": "string",
            "description": "Which bot: empty for this bot, or a name from the Bots and threads block",
        },
        "note": {
            "type": "string",
            "description": (
                "Optional: one or two lines of context the thread lacks. The user's "
                "words go as they are; don't retell them here."
            ),
        },
        "title": {"type": "string", "description": "Title for a new thread"},
    },
    required=["thread"],
)
def ergo_thread_forward(  # noqa: PLR0913
    ctx: ToolContext,
    thread: str,
    bot: str = "",
    note: str = "",
    title: str = "",
    intent: str = "",
    request_key: str = "",
) -> dict:
    """Hand the user's message (the one you're answering) to the chat or thread
    that owns that work, word for word with its author, time and files.

    The recipient treats it as the user speaking and answers there; nothing comes
    back here. Then tell the user in one line where it went.
    """
    try:
        return _forward(
            ctx,
            thread=thread,
            bot=bot,
            note=note,
            title=title,
            intent=intent,
            request_key=request_key,
        )
    except Exception as exc:
        # After _forward's transaction rolled back, so the record outlives it.
        routing_denials.record(ctx, "ergo_thread_forward", exc, bot=bot, thread=thread)
        raise


@transaction.atomic
def _forward(  # noqa: PLR0913
    ctx: ToolContext,
    thread: str,
    bot: str = "",
    note: str = "",
    title: str = "",
    intent: str = "",
    request_key: str = "",
) -> dict:
    original = user_message(ctx.session)
    if original is None:
        msg = (
            "This turn isn't answering a message from the user, so there's nothing "
            "to forward; use ergo_thread_send for your own request."
        )
        raise ValueError(msg)
    check_spacing(note, "note")
    target = _target(ctx, bot, thread)
    messaging.require_export(ctx.session, target.name, ctx.bot.registry)
    thread = (thread or "").strip()
    if not thread:
        msg = 'Name the thread: an id, "main", a named chat, or "new".'
        raise ValueError(msg)
    # Validate files before a forward can create its destination session.
    for item in original["attachments"]:
        messaging.find_shareable_file(ctx.session, item["id"])
    files = original.pop("attachments")
    metadata = {
        "forwarded": True,
        "message_author": original["author"],
        "message_provenance": {
            "kind": "forwarded",
            "forwarded_by": {
                **bot_identity(ctx.session),
                "session_id": str(ctx.session.id),
                "label": messaging.label(ctx.session),
            },
            "origin": original["origin"],
            **({"note": note.strip()} if note.strip() else {}),
            **({"attachments": files} if files else {}),
        },
        # The recipient answers the user where it is: no reply comes back here.
        "report": True,
        **({"note": note.strip()} if note.strip() else {}),
        **({"attachments": files} if files else {}),
    }
    recipient, replay = _route_work(
        ctx,
        target,
        thread,
        title or messaging.snippet(original["text"])[:60],
        intent,
        request_key,
        {"operation": "forward", "original": original, "metadata": metadata},
    )
    if replay:
        return _replayed(replay, forwarded=True)
    if intent == "new_work":
        metadata["new_work_signature"] = recipient.metadata["new_work_signature"]
    sent = messaging.send(
        ctx.session,
        recipient,
        original["text"],
        registry=ctx.bot.registry,
        metadata=metadata,
        intent="followup" if intent == "followup" else "",
        request_key=request_key,
    )
    where = messaging.label(recipient)
    return {
        "forwarded_to": where,
        "thread_id": str(recipient.id),
        "message_id": str(sent.id),
        **_session_metadata(recipient),
        **(delivery := _delivery(recipient, sent)),
        "note": _forward_note(where, delivery),
        **({"shared_files": [f["filename"] for f in files]} if files else {}),
    }


def _recipient(
    ctx: ToolContext, target: Bot, thread: str, title: str, *, top_level: bool = False
) -> ConversationSession:
    """The chat ``thread`` names on ``target``: main, a named chat, "new" or an id."""
    forbid("send a thread message")  # before it can create a thread to send to
    if why := _restricted_own_bot_refusal(ctx, target, thread):
        raise routing_denials.mark(ValueError(why), "permission_denied")
    user = ctx.session.user
    if thread in roles.MAIN_NAMES or thread in target.definition.chats:
        recipient = async_to_sync(target.chat_session)(user, thread)
    elif thread == "new":
        if not target.definition.allow_create_sessions:
            if target is ctx.bot:
                msg = (
                    "This bot may not start threads of its own (threads.allow_create)."
                )
            else:
                msg = (
                    f"{target.name} doesn't take new threads (threads.allow_create); "
                    "message its main chat instead."
                )
            raise routing_denials.mark(ValueError(msg), "route_denied")
        recipient = async_to_sync(target.create_session)(
            user,
            parent=ctx.session if target is ctx.bot and not top_level else None,
            title=title,
            metadata={
                **(
                    {
                        "privacy_origin": messaging.origin_names(
                            ctx.session, ctx.bot.registry
                        )
                    }
                    if top_level
                    else {}
                ),
                "started_by": str(ctx.session.id),
                "started_by_bot": ctx.bot.name,
                "started_by_label": messaging.label(ctx.session),
            },
        )
    else:
        recipient = _session(target, ctx, thread)
    if why := _restricted_room_refusal(ctx, target, recipient):
        raise routing_denials.mark(
            ValueError(why), "permission_denied", target_session=recipient
        )
    if recipient.id == ctx.session.id:
        msg = "That is this chat; send it somewhere else."
        raise routing_denials.mark(
            _refused(msg, recipient), "self_target", target_session=recipient
        )
    return recipient


def _replayed(message, *, forwarded=False):
    recipient = message.recipient_session
    return {
        "forwarded_to" if forwarded else "sent_to": messaging.label(recipient),
        "thread_id": str(recipient.pk),
        "message_id": str(message.pk),
        "replayed": True,
        **_session_metadata(recipient),
        **_delivery(recipient, message),
        "note": "Exact new_work request replay; the existing owned thread is used.",
    }


def _route_work(ctx, target, thread, title, intent, request_key, content):  # noqa: PLR0913
    """Called in the tool transaction: creation and uniquely keyed enqueue commit together."""
    if intent not in ("", "followup", "new_work"):
        msg = "intent must be followup or new_work"
        raise ValueError(msg)
    if intent != "new_work":
        if request_key:
            msg = "request_key is supported only with intent=new_work"
            raise ValueError(msg)
        return _recipient(ctx, target, thread, title), None
    if not request_key or len(request_key) > REQUEST_KEY_MAX or not request_key.strip():
        msg = (
            "new_work requires a stable nonempty request_key of at most 128 characters"
        )
        raise ValueError(msg)
    forbid("send a thread message")
    _target(ctx, target.name, "new")  # Starter-only access does not permit new tasks.
    probe = ConversationSession(user=ctx.session.user, bot_name=target.name)
    metadata = content.get("metadata") or {
        "attachments": content.get("attachments") or []
    }
    text = content["original"]["text"] if "original" in content else content["text"]
    messaging.prepare_send(ctx.session, probe, text, metadata, ctx.bot.registry)
    # Serialize retries even before the new destination exists. The database
    # unique constraint is a second line of defense for all keyed sends.
    ConversationSession.objects.select_for_update(no_key=True).get(pk=ctx.session.pk)
    signature = hashlib.sha256(
        json.dumps(
            {"bot": target.name, "thread": thread, "title": title, "content": content},
            sort_keys=True,
            default=str,
        ).encode()
    ).hexdigest()
    existing = (
        ThreadMessage.objects.select_related("recipient_session")
        .filter(
            sender_session=ctx.session,
            request_key=request_key,
        )
        .first()
    )
    if existing:
        if existing.metadata.get("new_work_signature") != signature:
            msg = "request_key already used for a different request"
            raise ValueError(msg)
        return existing.recipient_session, existing
    # Validate the selected route. Never turn a denied target into a permitted
    # fallback. Existing permission, file, privacy and depth gates still run in
    # messaging.send inside this transaction, rolling creation back on denial.
    prior = (
        None
        if thread == "new"
        else _session(target, ctx, thread)
        if thread == str(ctx.session.pk)
        else _recipient(ctx, target, thread, title)
    )
    recipient = _recipient(ctx, target, "new", title, top_level=True)
    recipient.metadata = {
        **recipient.metadata,
        "new_work_signature": signature,
        "started_by": str(recipient.pk),
        "started_by_bot": target.name,
        "started_by_label": messaging.label(recipient),
        "prior_thread": str(prior.pk) if prior else "",
        "requested_from": str(ctx.session.pk),
    }
    recipient.save(update_fields=["metadata", "updated_at"])
    return recipient, None


@transaction.atomic
def _send(  # noqa: C901, PLR0912, PLR0913, PLR0915
    ctx: ToolContext,
    target: Bot,
    message: str,
    thread: str = "main",
    title: str = "",
    attachments: list[str] | None = None,
    *,
    ask: bool = False,
    interrupt: bool = False,
    reply_mode: str = "auto",
    return_mode: str = "auto",
    intent: str = "",
    request_key: str = "",
) -> dict:
    # Before anything the send does first, such as stopping the recipient's turn.
    forbid("send a thread message")
    if reply_mode not in ("auto", "response", "notification", "record"):
        msg = "reply_mode must be auto, response, notification, or record"
        raise ValueError(msg)
    if reply_mode in ("notification", "record") and ask:
        msg = f"reply_mode={reply_mode} cannot be combined with ask=true"
        raise ValueError(msg)
    if reply_mode == "record" and interrupt:
        msg = "reply_mode=record cannot be combined with interrupt=true"
        raise ValueError(msg)
    if return_mode not in ("auto", "record"):
        msg = "return_mode must be auto or record"
        raise ValueError(msg)
    if return_mode == "record" and (ask or reply_mode != "auto"):
        msg = "return_mode=record requires reply_mode=auto and ask=false"
        raise ValueError(msg)
    messaging.require_export(ctx.session, target.name, ctx.bot.registry)
    check_spacing(message, "message")
    thread = (thread or "main").strip()
    starter = _is_starter(ctx.session, target.name, thread)
    shared = [
        messaging.shared_file(messaging.find_shareable_file(ctx.session, ref))
        for ref in attachments or []
    ]
    if intent == "new_work" and (
        ask or interrupt or reply_mode != "auto" or return_mode != "auto"
    ):
        msg = "new_work requires default delivery options; its owner answers there"
        raise ValueError(msg)
    if intent == "new_work" and user_message(ctx.session) is not None:
        # A model's paraphrase cannot replace the authenticated scope/approval
        # words or omit files. Use exactly the forward path and its retry key.
        return _forward(
            ctx,
            thread=thread,
            bot=target.name,
            title=title,
            intent=intent,
            request_key=request_key,
        )
    recipient, replay = _route_work(
        ctx,
        target,
        thread,
        title or messaging.snippet(message)[:60],
        intent,
        request_key,
        {"operation": "send", "text": message, "attachments": shared},
    )
    if replay:
        return _replayed(replay)
    # Upward (a chat to its bot's or its parent bot's main) is a report
    # unless it asks: no reply goes back, so a status update doesn't cost a turn
    # here for the recipient's acknowledgement.
    upward = _is_main(recipient) and (
        (target is ctx.bot and not _is_main(ctx.session)) or _upward_only(ctx, target)
    )
    report = reply_mode in ("notification", "record") or (
        reply_mode == "auto" and (upward or starter) and not ask
    )
    metadata = {"attachments": shared} if shared else {}
    metadata["reply_mode"] = reply_mode
    metadata["ask"] = ask
    metadata["return_mode"] = return_mode
    if intent == "new_work":
        report = True
        metadata["new_work_signature"] = recipient.metadata["new_work_signature"]
    if report:
        metadata["report"] = True
    if reply_mode == "notification":
        metadata["notification"] = True
    if intent == "followup":
        metadata["lifecycle_intent"] = intent
    metadata, _, _ = messaging.prepare_send(
        ctx.session, recipient, message, metadata, ctx.bot.registry
    )
    recipient = messaging.lock_delivery_sessions(ctx.session, recipient, None, metadata)
    _refuse_nudge_after_reply(ctx, recipient, message)
    interrupting, not_interrupted = (
        _interruptible(ctx, recipient) if interrupt else (None, "")
    )
    messaging.completion_delivery(recipient, ctx.session, None, metadata)
    interrupted = False
    if interrupting and metadata.get("reply_mode") != "record":
        # Before storing the message: a stop that landed after it could hit the turn
        # that answers it, and the message is queued whenever that turn ends.
        interrupted = bool(api_settings.TURN_STOPPER(str(recipient.id)))
    sent = messaging.send(
        ctx.session,
        recipient,
        message,
        registry=ctx.bot.registry,
        metadata=metadata or None,
        intent="followup" if intent == "followup" else "",
        request_key=request_key,
    )
    delivery = _delivery(recipient, sent)
    note = (
        "Sent as a report: the recipient runs a turn; no automatic turn reply comes back."
        if report
        else (
            "The reply will be recorded in this chat unless it is a question."
            if return_mode == "record"
            else "The reply will arrive as a new message in this chat."
        )
    )
    if sent.metadata.get("reply_mode") == "record":
        reply_mode = "record"
        note = "Recorded in recipient history; no model turn or reply. The chat is unread for its user."
    if interrupt:
        note += " " + _interrupt_outcome(interrupting, interrupted, not_interrupted)
    if delivery["status"] == "queued":
        note += (
            f" Queued (position {delivery['queue_position']}): it goes out in order, "
            "as a turn of its own, after what the thread is doing and has waiting."
        )
    note += _unconfirmed_note(delivery)
    return {
        "sent_to": messaging.label(recipient),
        "thread_id": str(recipient.id),
        "message_id": str(sent.id),
        **_session_metadata(recipient),
        **delivery,
        **({"interrupted": interrupted} if interrupt else {}),
        "reply_mode": "record"
        if reply_mode == "record"
        else "notification"
        if report
        else "response",
        "note": note,
        **({"shared_files": [f["filename"] for f in shared]} if shared else {}),
    }


def _interrupt_outcome(
    interrupting: ThreadMessage | None, interrupted: bool, not_interrupted: str
) -> str:
    if interrupted:
        return "Its running turn was stopped; this goes out in its place."
    if interrupting:
        return "Its running turn had already ended; nothing was stopped."
    return f"Not interrupted: {not_interrupted}."


def _delivery(recipient: ConversationSession, sent: ThreadMessage) -> dict:
    """Where a message just sent stands, honestly: ``sent`` (confirmed) only once
    the recipient has taken it. Until then it is ``dispatched`` (to an idle
    recipient) or ``queued`` (behind its turn or earlier messages, with its place
    in line), and the recipient still re-checks the request before it starts and
    may refuse it. A message that already failed is ``failed``, with why."""
    row = (
        ThreadMessage.objects.filter(id=sent.id).values("status", "error").first() or {}
    )
    status = row.get("status")
    if status == ThreadMessageStatus.FAILED:
        return {
            "status": "failed",
            "error": row.get("error") or "the recipient did not take it",
        }
    if status == ThreadMessageStatus.QUEUED:
        ahead = ThreadMessage.objects.filter(
            recipient_session=recipient,
            status=ThreadMessageStatus.QUEUED,
            created_at__lt=sent.created_at,
        ).count()
        if ahead or messaging.busy(recipient):
            return {"status": "queued", "queue_position": ahead + 1, "confirmed": False}
        return {"status": "dispatched", "confirmed": False}
    return {"status": "sent", "confirmed": True}


def _unconfirmed_note(delivery: dict) -> str:
    """What the model may tell the user about a message the recipient has not
    taken yet, or that failed (incident 2026-12-09: "sent to dev" for a handoff
    the recipient refused)."""
    if delivery["status"] == "failed":
        return (
            f" It did NOT go out: {delivery['error']} Tell the user honestly that "
            "it was not passed on."
        )
    if delivery.get("confirmed") is False:
        return (
            " Not confirmed yet: the recipient re-checks the request when it starts "
            "and may refuse it. Say it was passed on (queued), not that it is being "
            "worked on, until it answers; a refusal is reported back."
        )
    return ""


def _forward_note(where: str, delivery: dict) -> str:
    if delivery["status"] == "failed":
        return f"Not forwarded to {where}." + _unconfirmed_note(delivery)
    note = (
        f"Forwarded verbatim; {where} answers the user there and nothing comes "
        "back here."
    )
    if delivery.get("confirmed") is False:
        return (
            note
            + f" Tell the user in one line: passed to {where}."
            + _unconfirmed_note(delivery)
        )
    return note + f" Tell the user in one line: sent to {where}."


def _interruptible(
    ctx: ToolContext, recipient: ConversationSession
) -> tuple[ThreadMessage | None, str]:
    """The request of this chat whose running turn an ``interrupt`` may stop, or why
    none can be.

    Only a turn this chat started by messaging the thread qualifies. A turn that
    answers the user (their message, a forward of it, a schedule or a worker) or
    another chat is never stopped from here: the new message queues behind it.
    """
    if not messaging.busy(recipient):
        return None, "nothing is running there"
    running = messaging.current_thread_message(recipient)
    if running is not None and "forwarded" in (running.metadata or {}):
        return None, (
            "its running turn answers a message of the user's that you forwarded, "
            "and a bot never cancels the user's request"
        )
    if running is None or running.sender_session_id != ctx.session.id:
        return None, (
            "its running turn isn't answering a request of yours (only your own "
            "request can be interrupted, never the user's)"
        )
    if api_settings.TURN_STOPPER is None:
        return None, "this app can't stop a running turn"
    return running, ""


def _refuse_nudge_after_reply(
    ctx: ToolContext, recipient: ConversationSession, message: str
) -> None:
    """Refuse a short message back to the chat whose reply this turn is handling.

    "Please continue with the work already started" right after a reply starts a
    full turn there for nothing. Answering a question it asked is fine, and so is
    a complete new request (``FOLLOW_UP_MIN_CHARS`` or more).
    """
    handling = messaging.current_thread_message(ctx.session)
    if (
        handling is None
        or handling.in_reply_to_id is None
        or handling.sender_session_id != recipient.id
        or handling.text.startswith("[They ask]")
        or len(message.strip()) >= FOLLOW_UP_MIN_CHARS
    ):
        return
    msg = (
        f"{messaging.label(recipient)} just replied and this turn is handling that reply. "
        "Don't send it a nudge, thanks, or 'continue' message: tell the user what came "
        "back. If the user asked for a next step there, send one complete request with "
        "everything it needs, or wait for the user's next message."
    )
    raise _refused(msg, recipient)


def _managed_thread(
    ctx: ToolContext, bot: str, thread_id: str, action: str
) -> ConversationSession:
    """A thread this bot may stop or resolve (``can_resolve``)."""
    from django_ergo.bots.policy_review import is_restricted_actor

    if is_restricted_actor(ctx):
        msg = f"Restricted actor turns cannot {action} other threads."
        raise ToolError(msg)
    target = _target(ctx, bot)
    thread = _session(target, ctx, thread_id)
    if roles.is_top(thread):
        msg = "Main and named chats can't be stopped or resolved from another chat."
        raise _refused(msg, thread)
    if not can_resolve(ctx.bot, ctx.session.user_id, thread):
        raise _refused(_refusal(thread, action), thread)
    return thread


@bot_tool(takes_context=True)
def ergo_thread_stop(ctx: ToolContext, thread_id: str, bot: str = "") -> dict:
    """Stop the running turn of a thread this bot started (default bot: this one),
    or end its turn that waits for approval (declining those tool calls), and cancel
    the messages this bot queued for it. Use it for work that is no longer wanted or
    has gone wrong."""
    thread = _managed_thread(ctx, bot, thread_id, "stop")
    own = ctx.bot.sessions().filter(user_id=ctx.session.user_id)
    cancelled = ThreadMessage.objects.filter(
        recipient_session=thread,
        sender_session__in=own,
        status=ThreadMessageStatus.QUEUED,
    ).update(status=ThreadMessageStatus.FAILED, error="cancelled by the sender")
    stopper = api_settings.TURN_STOPPER
    stopped = None if stopper is None else bool(stopper(str(thread.id)))
    result = {
        "thread": messaging.label(thread),
        "cancelled_messages": cancelled,
        **_session_metadata(thread),
    }
    if stopped is None:
        result["note"] = (
            "This app can't stop a running turn; it will finish on its own."
        )
    else:
        result["stopped_running_turn"] = stopped
    return result


@transaction.atomic
def resolve(  # noqa: C901 - permission, pending-work and completion checks share the lock
    ctx: ToolContext, thread_id: str = "", bot: str = "", summary: str = ""
) -> dict:
    """Resolve a finished thread (see ``ergo_thread_resolve``)."""
    from django_ergo.bots.policy_review import is_restricted_actor

    current = ctx.session
    if is_restricted_actor(ctx):
        msg = "Restricted actor turns cannot resolve threads."
        raise _refused(msg, current)
    if not thread_id or thread_id == str(current.id):
        current.refresh_from_db(fields=["is_permanent", "metadata"])
        if archival.self_resolve_disabled(current):
            name = current.metadata["schedule"]
            msg = (
                f"This thread was opened by schedule {name!r}, which does not "
                "allow self-resolve; leave it open for the user."
            )
            raise _refused(msg, current)
        if current.is_permanent:
            msg = "This chat is permanent; remove permanence before resolving it."
            raise _refused(msg, current)
        thread, own_turn = current, True
    else:
        thread, own_turn = _managed_thread(ctx, bot, thread_id, "resolve"), False
    thread = ConversationSession.objects.select_for_update(no_key=True).get(
        pk=thread.pk
    )
    try:
        thread.require_closable()
    except ValueError as exc:
        raise _refused(str(exc), thread) from exc
    status = thread_status(thread)
    if not own_turn and status["state"] == "working":
        msg = f"{messaging.label(thread)} is working; stop it with ergo_thread_stop first."
        raise _refused(msg, thread)
    handling = messaging.current_thread_message(thread) if own_turn else None
    open_here = int(bool(handling and handling.in_reply_to_id is None))
    if blockers := resolve_blockers(status, skip_open=open_here, own_turn=own_turn):
        msg = f"{messaging.label(thread)} isn't finished: " + "; ".join(blockers) + "."
        raise _refused(msg, thread)
    pending = thread.thread_messages.filter(status__in=OPEN_STATUSES)
    if handling:
        pending = pending.exclude(pk=handling.pk)
    if pending.exists():
        msg = "This thread has pending messages; handle them before resolving."
        raise _refused(msg, thread)
    try:
        archival.archive(
            thread,
            reason=f"resolved by {messaging.label(current)}",
            resolved_by=messaging.label(current),
            summary=summary,
        )
    except ValueError as exc:
        raise _refused(str(exc), thread) from exc
    if thread.pk == current.pk:
        current.status, current.metadata = thread.status, thread.metadata
        current.updated_at = thread.updated_at
    return {
        **_session_metadata(thread),
        "status": "resolved",
        "note": f"Resolved {messaging.label(thread)}. Its history stays readable; direct user replies or explicit followup intent reopen it.",
    }


@bot_tool(
    takes_context=True,
    parameters={
        "thread_id": {
            "type": "string",
            "description": "The thread to resolve; empty for this thread",
        },
        "bot": {
            "type": "string",
            "description": "Its bot, for a thread of another bot this bot started",
        },
        "summary": {
            "type": "string",
            "description": "One line: how it ended (e.g. 'PR #88 merged')",
        },
    },
)
def ergo_thread_resolve(
    ctx: ToolContext, thread_id: str = "", bot: str = "", summary: str = ""
) -> dict:
    """Resolve a finished thread: this one (empty thread_id), one of this bot's, or
    another bot's thread this bot started (the Bots and threads block marks the
    ones you may resolve as "ready to resolve"; any other bot's thread is its
    owner's to close). Resolve when the work is finished (PR merged or closed, the
    answer delivered, the user wrapped it up); never while it waits on the user, a
    worker or a reply, or has an open PR. Its history stays readable, and a new
    user reply or explicit same-outcome followup reopens it."""
    return resolve(ctx, thread_id, bot, summary)


@bot_tool(takes_context=True)
def ergo_thread_archive(ctx: ToolContext, thread_id: str = "", bot: str = "") -> dict:
    """Deprecated: use ergo_thread_resolve (the same thing)."""
    return resolve(ctx, thread_id, bot)


@bot_tool(
    takes_context=True,
    parameters={
        "thread_id": {
            "type": "string",
            "description": "Thread id to tag; empty for this thread.",
        },
        "bot": {
            "type": "string",
            "description": "Target bot name when tagging another bot's thread.",
        },
        "add": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Tags to add (e.g. ['project:storytime', 'kind:fix', 'urgent']).",
        },
        "remove": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Tags to remove (cannot remove user-set tags).",
        },
        "reason": {
            "type": "string",
            "description": "Short reason for the tag change.",
        },
    },
    required=[],
)
def ergo_thread_tag(  # noqa: PLR0913 - bot tool parameters map directly to arguments
    ctx: ToolContext,
    thread_id: str = "",
    bot: str = "",
    add: list[str] | None = None,
    remove: list[str] | None = None,
    reason: str = "",
) -> dict:
    """Add or remove open key-value tags on this thread or a thread in scope.

    Agent tags cannot overwrite or remove tags set by a user.
    """
    from django_ergo.bots.delegate import delegate_bot_owner_only
    from django_ergo.bots.delegate import session_owner_only_refusal
    from django_ergo.bots.policy_review import is_restricted_actor
    from django_ergo.bots.registry import privacy_readable
    from django_ergo.bots.tags import TagError
    from django_ergo.bots.tags import set_tags
    from django_ergo.bots.tags import tag_hints_for

    add_list = list(add or [])
    remove_list = list(remove or [])
    if not add_list and not remove_list:
        msg = "Specify at least one tag in add or remove."
        raise ToolError(msg)

    if is_restricted_actor(ctx) and (
        (thread_id and thread_id != str(ctx.session.id))
        or (bot and bot != ctx.bot.name)
    ):
        msg = "Restricted actor turns can only tag the current thread."
        raise ToolError(msg)

    if not thread_id or (
        thread_id == str(ctx.session.id) and (not bot or bot == ctx.bot.name)
    ):
        if bot and bot != ctx.bot.name:
            msg = "Specify thread_id when tagging another bot's thread."
            raise ToolError(msg)
        target_bot = ctx.bot
        thread = ctx.session
    else:
        try:
            target_bot = _target(ctx, bot)
            delegate_owner = str(
                ((getattr(ctx, "turn", None) or {}).get("delegate_owner")) or ""
            )
            if delegate_owner and not delegate_bot_owner_only(
                target_bot, delegate_owner
            ):
                msg = f"No thread {thread_id} in {target_bot.name}"
                raise ToolError(msg)
            thread = _session(target_bot, ctx, thread_id)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        registry = getattr(ctx.bot, "registry", None)
        if not privacy_readable(ctx.bot, thread) or (
            delegate_owner
            and session_owner_only_refusal(thread, delegate_owner, registry=registry)
        ):
            msg = f"No thread {thread_id} in {target_bot.name}"
            raise ToolError(msg)

    try:
        tags = set_tags(
            thread,
            add=add_list,
            remove=remove_list,
            source="agent",
            actor=ctx.bot.name,
            reason=reason,
            hints=tag_hints_for(target_bot),
        )
    except TagError as exc:
        raise _refused(str(exc), thread) from None

    return {
        **_session_metadata(thread),
        "thread": _thread_key(thread),
        "tags": tags,
    }


@bot_tool(
    takes_context=True,
    parameters={
        "message": {"type": "string", "description": "What you want to report or ask"},
        "to": {
            "type": "string",
            "enum": ["main", "parent"],
            "description": (
                '"main" for this bot\'s main chat, "parent" for the parent bot\'s main '
                "chat (from this bot's main chat only)"
            ),
        },
        "attachments": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Files from this chat to share (filenames or file ids), or ids of "
                "files shared with this chat"
            ),
        },
        "ask": {
            "type": "boolean",
            "description": (
                "true when you need an answer back. Otherwise it's a one-way report and "
                "no reply comes back."
            ),
        },
    },
    required=["message", "to"],
)
def ergo_message_up(
    ctx: ToolContext,
    message: str,
    to: str,
    attachments: list[str] | None = None,
    ask: bool = False,
) -> dict:
    """Message upward: this bot's main chat, or the parent bot's main chat.

    Returns at once. A report gets no reply; with ``ask`` the reply arrives later
    as a new message in this chat.
    """
    try:
        return _message_up(ctx, message, to, attachments, ask=ask)
    except Exception as exc:
        target = ctx.bot.parent_name if to == "parent" else ctx.bot.name
        routing_denials.record(
            ctx, "ergo_message_up", exc, bot=target or "", thread="main"
        )
        raise


def _message_up(
    ctx: ToolContext,
    message: str,
    to: str,
    attachments: list[str] | None,
    *,
    ask: bool,
) -> dict:
    if to == "parent":
        registry = ctx.bot.registry
        if registry is None or not registry.is_parent(ctx.bot, ctx.bot.parent_name):
            msg = "This bot has no parent bot."
            raise ValueError(msg)
        if not _is_main(ctx.session):
            msg = "Only the main chat may use ergo_message_up to reach the parent bot."
            raise ValueError(msg)
        target = _target(ctx, ctx.bot.parent_name)
    elif to == "main":
        target = _target(ctx, "")
    else:
        msg = 'to must be "main" or "parent"'
        raise ValueError(msg)
    return _send(ctx, target, message, "main", attachments=attachments, ask=ask)


def upward_targets(ctx: ToolContext) -> list[str]:
    """Where ``ergo_message_up`` can send from this chat."""
    from django_ergo.bots.policy_review import allowed_call_bots_for_actor
    from django_ergo.bots.policy_review import is_restricted_actor

    restricted = is_restricted_actor(ctx)
    allowed_bots = allowed_call_bots_for_actor(ctx)
    targets = [] if (_is_main(ctx.session) or restricted) else ["main"]
    registry = ctx.bot.registry
    if (
        _is_main(ctx.session)
        and registry
        and registry.is_parent(ctx.bot, ctx.bot.parent_name)
        and may_use(registry.get(ctx.bot.parent_name), ctx.session.user)
        and (allowed_bots is None or ctx.bot.parent_name in allowed_bots)
    ):
        targets.append("parent")
    return targets


def upward_toolkit(ctx: ToolContext) -> FunctionToolkit:
    """For bots without orchestration: just the upward messages."""
    tools = [ergo_message_up.__bot_tool__] if upward_targets(ctx) else []
    if not roles.is_top(ctx.session):
        tools.append(ergo_thread_resolve.__bot_tool__)  # a thread may resolve itself
    return FunctionToolkit(tools, ctx)


def orchestrator_toolkit(ctx: ToolContext) -> FunctionToolkit:
    functions = [
        ergo_bot_list,
        ergo_thread_list,
        ergo_portfolio_status,
        ergo_self_health_metrics,
        ergo_thread_send,
        ergo_thread_forward,
        ergo_thread_stop,
        ergo_thread_resolve,
        ergo_thread_archive,
        ergo_thread_tag,
    ]
    tools: list[BotTool] = [fn.__bot_tool__ for fn in functions]
    # The bots it can reach, and their chats, are in the "Bots and threads"
    # context block (bots.overview), so nothing is pre-seeded.
    return FunctionToolkit(tools, ctx)
