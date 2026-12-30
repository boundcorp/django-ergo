"""Live session updates for the web app, as server-sent events.

    GET /api/sessions/<id>/events?after=<line>

It takes the web app's session or an API key (``Authorization: Bearer ergo_...``).

Each event is JSON: ``{"messages": [...], "calls": [...]}`` with the
messages from line ``after`` on and every structured call that changed
(among those that reach line ``after``, so a long session's old calls aren't
re-read).
The last message the client has is sent again, since its blocks may still
have been arriving, so clients replace messages by line.
The stream reads the database, so a turn shows its tool calls as they
happen whichever process runs it (the web app, a Celery worker, Telegram, a
scheduled job). With ``REDIS_URL`` set it wakes as soon as a session-changed
notice arrives (see ``ergonaut.apps.bots.tasks``) and otherwise checks every
few seconds; without Redis it checks twice a second. The stream ends after a
few minutes; EventSource reconnects.
"""

import asyncio
import json
import os

from asgiref.sync import sync_to_async
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q
from django.http import HttpResponse, StreamingHttpResponse
from django_ergo.bots.recurring_wakes import list_schedules
from django_ergo.bots.todos import get_todos
from django_ergo.bots.wakes import pending_wakes
from django_ergo.conversation import roles
from django_ergo.conversation.history import SessionSource
from django_ergo.conversation.models import ConversationSession, MessageBlock

from ergonaut.api.auth import ApiKeyAuth
from ergonaut.api.bots import call_out, requests_out, sent_out, session_prs, visible_sessions, workers_out

POLL_SECONDS = 0.5
PUBSUB_POLL_SECONDS = 3.0
STREAM_SECONDS = 240
KEEPALIVE_SECONDS = 15


def _snapshot(session_id, after: int, seen: dict):
    session = ConversationSession.objects.get(id=session_id)
    count = (
        session.messages.count(),
        MessageBlock.objects.filter(message__session=session).count(),
    )
    tag_map = dict(session.messages.values_list("sequence", "tags"))
    prev_tag_map = seen.get("tag_map")
    changed_tag_lines = [
        seq for seq, tags in tag_map.items() if prev_tag_map is not None and prev_tag_map.get(seq) != tags
    ]
    seen["tag_map"] = tag_map
    messages = []
    if count != seen.get("count") or changed_tag_lines:
        seen["count"] = count
        first_line = max(after, 0)
        if changed_tag_lines:
            first_line = min(first_line, min(changed_tag_lines)) if after >= 0 else min(changed_tag_lines)
        messages = [
            {
                "line": m.line,
                "role": m.role,
                "blocks": m.blocks,
                "timestamp": m.timestamp,
                "author": m.author,
                "provenance": m.provenance,
                "tags": m.tags,
            }
            for m in SessionSource(session, first_line=first_line, include_attribution=False).messages()
        ]
    requests = requests_out(session)
    key = [
        (
            r["id"],
            r["status"],
            r.get("approval_call_id"),
            tuple(a.get("id") for a in r.get("approvals", [])),
        )
        for r in requests
    ]
    if seen.get("requests") == key:
        requests = None
    else:
        seen["requests"] = key
    calls = []
    # Calls the client's page can show: any that reach its newest line, or have no lines yet.
    recent = session.structured_calls.order_by("created_at")
    if after > 0:
        recent = recent.filter(
            Q(last_sequence__isnull=True)
            | Q(last_sequence__gte=after)
            | Q(status__in=("in_progress", "awaiting_approval"))
        )
    for call in recent:
        key = (call.status, call.updated_at.isoformat(), call.output_tokens)
        if seen.setdefault("calls", {}).get(str(call.id)) != key:
            seen["calls"][str(call.id)] = key
            calls.append(call_out(call))
    workers = workers_out(session)
    key = [
        (w["id"], w["status"], w["progress"], [p["state"] for p in w["prs"]], json.dumps(w["activity"], default=str))
        for w in workers
    ]
    if seen.get("workers") == key:
        workers = None
    else:
        seen["workers"] = key
    # Generated and user-edited titles can change while the stream is open.
    title = roles.title(session)
    if seen.get("title") == title:
        title = None
    else:
        seen["title"] = title
    # Thread cards, pull requests and the todo list: sent when anything in them changed.
    extra = {}
    if seen.get("message_tagging_enabled") != session.message_tagging_enabled:
        seen["message_tagging_enabled"] = session.message_tagging_enabled
        extra["message_tagging_enabled"] = session.message_tagging_enabled
    for name, value in (
        ("sent", sent_out(session)),
        ("prs", session_prs(session)),
        ("todos", get_todos(session)),
        ("wakes", pending_wakes(session)),
        ("recurring_wakes", list_schedules(session, active_only=True)),
    ):
        key = json.dumps(value, cls=DjangoJSONEncoder)
        if seen.get(name) != key:
            seen[name] = key
            extra[name] = value
    return messages, calls, requests, title, workers, extra


def _event(payload, last: int | None = None) -> str:
    """An SSE event. ``last`` (the newest line sent) becomes its id, which the
    browser sends back as Last-Event-ID when it reconnects."""
    event_id = f"id: {last}\n" if last is not None else ""
    return f"{event_id}data: {json.dumps(payload, cls=DjangoJSONEncoder)}\n\n"


async def session_events(request, session_id):
    user = await sync_to_async(ApiKeyAuth())(request) or await request.auser()
    if not user.is_authenticated:
        return HttpResponse(status=401)
    allowed = await visible_sessions(user).filter(id=session_id).aexists()
    if not allowed:
        return HttpResponse(status=404)
    # A reconnect resumes after the last line the browser got (Last-Event-ID),
    # not from the ?after= of the page load.
    after = -1
    for value in (request.GET.get("after"), request.headers.get("Last-Event-ID")):
        try:
            after = max(after, int(value))
        except (TypeError, ValueError):
            pass

    async def changes(local_sub_state: dict | None = None):
        """Wait for this session to change: a local notifier, Redis notice, or poll interval."""
        if local_sub_state is not None:
            notifier = local_sub_state["notifier"]
            sub = local_sub_state["sub"]
            loop = asyncio.get_running_loop()
            while True:
                if notifier.closed:
                    return
                started = loop.time()
                seen_gen = local_sub_state["seen_gen"]
                if sub.generation == seen_gen:
                    sub.wake.clear()
                    if sub.generation == seen_gen and not notifier.closed:
                        try:
                            await asyncio.wait_for(sub.wake.wait(), timeout=PUBSUB_POLL_SECONDS)
                        except TimeoutError:
                            pass
                yield loop.time() - started
                if notifier.closed:
                    return

        url = os.environ.get("REDIS_URL")
        if not url:
            while True:
                await asyncio.sleep(POLL_SECONDS)
                yield POLL_SECONDS
        import redis.asyncio as aioredis

        from ergonaut.apps.bots.tasks import CHANNEL

        client = aioredis.Redis.from_url(url)
        pubsub = client.pubsub()
        await pubsub.subscribe(CHANNEL)
        target = str(session_id).encode()
        loop = asyncio.get_running_loop()
        try:
            while True:
                started = loop.time()
                deadline = started + PUBSUB_POLL_SECONDS
                while loop.time() < deadline:
                    notice = await pubsub.get_message(ignore_subscribe_messages=True, timeout=deadline - loop.time())
                    if notice and notice.get("data") == target:
                        break
                yield loop.time() - started
        finally:
            await pubsub.aclose()
            await client.aclose()

    async def stream():
        from ergonaut.apps.bots.local_runner import get_local_runner, is_local_runtime

        seen: dict = {}
        last = after
        quiet = 0.0
        loop = asyncio.get_running_loop()
        end = loop.time() + STREAM_SECONDS
        local_sub_state = None
        if is_local_runtime():
            notifier = get_local_runner().notifier
            local_sub_state = {"notifier": notifier, "sub": notifier.subscribe(session_id, loop), "seen_gen": 0}
        waits = changes(local_sub_state)
        try:
            while loop.time() < end:
                if local_sub_state is not None:
                    if local_sub_state["notifier"].closed:
                        break
                    local_sub_state["seen_gen"] = local_sub_state["sub"].generation
                messages, calls, requests, title, workers, extra = await sync_to_async(_snapshot)(
                    session_id, last, seen
                )
                # The first event carries every call and request too: something may
                # have changed between the client's load (or the last stream) and now,
                # and the client merges by id.
                if messages or calls or requests is not None or title or workers is not None or extra:
                    if messages:
                        last = max(m["line"] for m in messages)
                    event = {"messages": messages, "calls": calls}
                    if requests is not None:
                        event["requests"] = requests
                    if title:
                        event["title"] = title
                    if workers is not None:
                        event["workers"] = workers
                    event.update(extra)
                    yield _event(event, last)
                    quiet = 0.0
                elif quiet >= KEEPALIVE_SECONDS:
                    yield ": keepalive\n\n"
                    quiet = 0.0
                try:
                    quiet += await anext(waits)
                except StopAsyncIteration:
                    break
        finally:
            await waits.aclose()
            if local_sub_state is not None:
                local_sub_state["notifier"].unsubscribe(session_id, local_sub_state["sub"])

    response = StreamingHttpResponse(stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response
