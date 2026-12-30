"""Bot turns and thread messages as Celery tasks, and live "session changed" notices.

The web app queues a turn (a message, or an approval answer) and returns; a
worker runs it and the browser follows along over SSE. Without a broker Celery
runs tasks eagerly, so the turn runs inside the request, as before.

Turns for one session never overlap: each takes the session's turn lock (Redis
when ``REDIS_URL`` is set, else in-process). Messages go through the session's
inbox (``ergonaut:turn:<session>:inbox``): ``queue_message`` pushes one and
queues ``run_turn``. The turn holding the lock takes everything in the inbox
as its message, and at each step of the turn (after a tool call's results are
in) takes anything newer as a steering message the model sees on its next
step. Whatever arrives after a turn's last step starts the next turn, under
the same lock. A ``run_turn`` that finds the lock taken just ends, since the
holder will pick its message up; each holder checks the inbox again after
releasing the lock, so nothing is left behind. An approval answer that finds
the lock taken retries.

Stop sets ``ergonaut:turn:<session>:stop``; the running turn ends at its next
step with status ``stopped``. An interrupt sets it and then queues a message,
which runs as the next turn.

Turns (``run_turn``, ``revalidate_pending``, ``deliver_thread_message``) go to
``ERGONAUT_TURN_QUEUE`` (settings), so a user's message never waits behind
maintenance. At most one ``run_turn`` (without an approval) and one delivery per
session sit in the broker at a time (``_claim_dispatch``): the queued task serves
everything that arrives meanwhile, so retries and sweeps can't pile up duplicates
in front of other sessions' turns. Beat's ``redispatch_inboxes`` gives an inbox a
turn when its messages waited past ``INBOX_STRANDED_SECONDS`` with no turn
running and none queued (the task that should have taken them was lost).

``@bot_task`` work runs on its own ``bot_tasks`` queue. Every write to a session's
messages or calls publishes its id on ``ergonaut:sessions``, which wakes the SSE
streams watching it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
import time
import uuid

from asgiref.sync import async_to_sync
from django.apps import apps
from django_ergo.daemon import start_daemon

from ergonaut.task_adapter import shared_task

logger = logging.getLogger(__name__)

CHANNEL = "ergonaut:sessions"
# "<bot>:<Table>" when a bot table changed (see django_ergo.bots.tables.table_changed).
TABLES_CHANNEL = "ergonaut:tables"
# The longest a turn waits for the session's lock.
LOCK_SECONDS = 2 * 60 * 60
# A held Redis lock lives this long and is renewed every LOCK_RENEW_SECONDS while
# its turn runs, so a lock left by a killed worker or a restart clears within a minute.
LOCK_TTL_SECONDS = 60
LOCK_RENEW_SECONDS = 20
# How long a @bot_task wait() blocks when the tool gives no timeout.
DEFAULT_TASK_WAIT_SECONDS = 600
ATTENTION_CONTINUATION_MAX_ATTEMPTS = 3
# A stop nobody acted on (no turn reached a step) is forgotten after this long.
STOP_TTL_SECONDS = 10 * 60
# Messages left in an inbox nobody drained (no worker running) expire after this long.
INBOX_TTL_SECONDS = 24 * 60 * 60
# A turn task (a user's turn or a bot-to-bot delivery) is killed after this long, so a
# wedged turn can't hold a worker slot forever; its lock then expires, recover_dead_turns
# fails its call and the inbox sweep sends on what waited behind it.
TURN_TIME_LIMIT_SECONDS = int(os.environ.get("ERGONAUT_TURN_TIME_LIMIT_SECONDS") or 60 * 60)
# A run_turn or delivery waiting in the broker for a session marks it this long; a newer
# request for the same session is then served by the queued task. Expiry bounds how long
# a lost task can hide the session from the sweeps.
DISPATCH_PENDING_SECONDS = 10 * 60
# Messages waiting this long in an idle session's inbox, with no turn queued, get one.
INBOX_STRANDED_SECONDS = 60
# Illustration jobs must return control to Celery before a typical web proxy timeout.
ILLUSTRATION_SOFT_TIMEOUT_SECONDS = 170
ILLUSTRATION_HARD_TIMEOUT_SECONDS = 200


_clients: dict = {}


def _dispatch(
    task,
    *args,
    countdown: float | None = None,
    eta=None,
    queue: str | None = None,
    kwargs: dict | None = None,
    defer_on_commit: bool = True,
    **options,
):
    """Route a Celery task through LocalRunner in local mode, else Celery."""
    from ergonaut.apps.bots.local_runner import dispatch_task

    return dispatch_task(
        task,
        *args,
        countdown=countdown,
        eta=eta,
        queue=queue,
        kwargs=kwargs,
        defer_on_commit=defer_on_commit,
        **options,
    )


def redis_client():
    url = os.environ.get("REDIS_URL")
    if not url:
        return None
    if url not in _clients:
        import redis

        _clients[url] = redis.Redis.from_url(url)
    return _clients[url]


@contextlib.contextmanager
def session_lock(session_id: str, *, wait: bool = True):
    """Register admission and hold the session lock for the entire turn."""
    from django_ergo.bots.admission_drain import execution

    with execution(scope=str(session_id)) as admitted:
        if not admitted:
            yield False
            return
        with _session_lock(session_id, wait=wait) as acquired:
            yield acquired


@contextlib.contextmanager
def _session_lock(session_id: str, *, wait: bool = True):
    """Hold the session's turn lock; yields whether it was acquired.

    With Redis it's shared by every process; without it, an in-process lock
    (shared with django_ergo.bots.messaging) still keeps one process's turns apart.
    """
    client = redis_client()
    if client is None:
        from django_ergo.bots import messaging

        lock = messaging._session_locks.setdefault(str(session_id), threading.Lock())
        acquired = lock.acquire(timeout=LOCK_SECONDS) if wait else lock.acquire(blocking=False)
    else:
        # Not thread-local: the renewal thread extends the lock this thread holds.
        lock = client.lock(f"ergonaut:turn:{session_id}", timeout=LOCK_TTL_SECONDS, thread_local=False)
        acquired = lock.acquire(blocking=wait, blocking_timeout=LOCK_SECONDS if wait else None)
    stop = threading.Event()
    if acquired and client is not None:
        threading.Thread(target=_keep_lock, args=(lock, stop), daemon=True).start()
    try:
        yield acquired
    finally:
        stop.set()
        if acquired:
            with contextlib.suppress(Exception):
                lock.release()


def _keep_lock(lock, stop: threading.Event) -> None:
    """Renew a held Redis turn lock until ``stop`` is set."""
    while not stop.wait(LOCK_RENEW_SECONDS):
        try:
            lock.reacquire()
        except Exception:  # noqa: BLE001 — a lost lock just stops being renewed
            logger.warning("Could not renew a session turn lock", exc_info=True)
            return


# -- stop flag and inbox -------------------------------------------------------
#
# Without Redis these live in this process, like the in-process turn lock.

_local_stops: dict[str, float] = {}  # session id -> when the stop expires (monotonic)
_local_inboxes: dict[str, list[str]] = {}
_local_guard = threading.Lock()


def _stop_key(session_id) -> str:
    return f"ergonaut:turn:{session_id}:stop"


def _inbox_key(session_id) -> str:
    return f"ergonaut:turn:{session_id}:inbox"


def _pending_key(session_id, kind: str) -> str:
    return f"ergonaut:turn:{session_id}:pending:{kind}"


_local_pending: dict[str, float] = {}  # pending key -> when it expires (monotonic)


def _claim_dispatch(session_id, kind: str) -> bool:
    """Mark a ``kind`` task ("turn" or "delivery") as queued for the session. False when
    one already is: that task, once it starts, serves this request too."""
    key = _pending_key(session_id, kind)
    client = redis_client()
    if client is None:
        with _local_guard:
            if _local_pending.get(key, 0) > time.monotonic():
                return False
            _local_pending[key] = time.monotonic() + DISPATCH_PENDING_SECONDS
            return True
    return bool(client.set(key, "1", nx=True, ex=DISPATCH_PENDING_SECONDS))


def _release_dispatch(session_id, kind: str) -> None:
    """The queued task started (or was never sent): the next request queues its own."""
    key = _pending_key(session_id, kind)
    client = redis_client()
    if client is None:
        with _local_guard:
            _local_pending.pop(key, None)
        return
    with contextlib.suppress(Exception):
        client.delete(key)


def dispatch_pending(session_id, kind: str) -> bool:
    key = _pending_key(session_id, kind)
    client = redis_client()
    if client is None:
        with _local_guard:
            return _local_pending.get(key, 0) > time.monotonic()
    return bool(client.exists(key))


def turn_running(session_id) -> bool:
    """Whether a turn (or a thread message's delivery) holds the session's lock now."""
    client = redis_client()
    if client is None:
        from django_ergo.bots import messaging

        lock = messaging._session_locks.get(str(session_id))
        return lock is not None and lock.locked()
    return bool(client.exists(f"ergonaut:turn:{session_id}"))


def request_stop(session_id) -> bool:
    """Ask the running turn to stop at its next step, or end a turn paused for approval
    (its tool calls are declined). Returns whether there was a turn to stop."""
    if not turn_running(session_id):
        return stop_paused_turn(session_id)
    set_stop(session_id)
    return True


def stop_paused_turn(session_id) -> bool:
    """End a turn waiting for approval: decline its tool calls and stop before the model's
    next step, so its request gets an answer and the messages queued behind it go out."""
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import StructuredCall

    pending = (
        StructuredCall.objects.select_related("session")
        .filter(session_id=session_id, status="awaiting_approval")
        .order_by("-created_at")
        .first()
    )
    if pending is None:
        return False
    integrity_ok, _ = verify_call_service_envelope(None, pending)
    if not integrity_ok:
        return False
    if (pending.metadata or {}).get("pending_attention"):
        from django_ergo.bots.attention import close_session_attention

        close_session_attention(pending.session, reason="stopped")
        notify(session_id)
        return True
    _dispatch(run_turn, str(session_id), None, False, [], None, True)
    notify(session_id)
    return True


def set_stop(session_id) -> None:
    client = redis_client()
    if client is None:
        with _local_guard:
            _local_stops[str(session_id)] = time.monotonic() + STOP_TTL_SECONDS
    else:
        client.set(_stop_key(session_id), "1", ex=STOP_TTL_SECONDS)


def stop_requested(session_id) -> bool:
    client = redis_client()
    if client is None:
        with _local_guard:
            return _local_stops.get(str(session_id), 0) > time.monotonic()
    return bool(client.exists(_stop_key(session_id)))


def clear_stop(session_id) -> None:
    client = redis_client()
    if client is None:
        with _local_guard:
            _local_stops.pop(str(session_id), None)
    else:
        client.delete(_stop_key(session_id))


def push_message(
    session_id,
    text: str,
    attachment_ids: list[str] | None = None,
    *,
    authenticated_user_id=None,
    author_user_id=None,
    api_key_user_id=None,
    active_tag_scope: list[str] | None = None,
) -> str:
    """Queue a message for the session's turn. Returns its id (to unsend it)."""
    item_id = uuid.uuid4().hex
    item = json.dumps(
        {
            "id": item_id,
            "text": text,
            "attachment_ids": [str(a) for a in attachment_ids or []],
            "authenticated_user_id": authenticated_user_id,
            "author_user_id": author_user_id,
            "api_key_user_id": api_key_user_id,
            "active_tag_scope": list(active_tag_scope or []),
            "queued_at": time.time(),
        }
    )
    client = redis_client()
    if client is None:
        with _local_guard:
            _local_inboxes.setdefault(str(session_id), []).append(item)
        return item_id
    with client.pipeline() as pipe:
        pipe.rpush(_inbox_key(session_id), item)
        pipe.expire(_inbox_key(session_id), INBOX_TTL_SECONDS)
        pipe.execute()
    return item_id


def _inbox_raw(session_id) -> list:
    client = redis_client()
    if client is None:
        with _local_guard:
            return list(_local_inboxes.get(str(session_id), []))
    return client.lrange(_inbox_key(session_id), 0, -1)


def peek_inbox(session_id) -> list[dict]:
    """Messages waiting for the model, oldest first, without taking them."""
    return [json.loads(item) for item in _inbox_raw(session_id)]


def unsend(session_id, item_id: str) -> dict | None:
    """Take one waiting message back before the model sees it. Returns it, or None if a
    turn already took it (or there's no such message)."""
    for raw in _inbox_raw(session_id):
        item = json.loads(raw)
        if item.get("id") != item_id:
            continue
        client = redis_client()
        if client is None:
            with _local_guard:
                waiting = _local_inboxes.get(str(session_id), [])
                if raw not in waiting:
                    return None
                waiting.remove(raw)
        elif not client.lrem(_inbox_key(session_id), 1, raw):
            return None  # drained between our read and the removal
        notify(session_id)
        return item
    return None


# Atomically take one contiguous batch so different Tag Lenses never share a turn.
_DRAIN_SCOPE_BATCH = """
local rows = redis.call('LRANGE', KEYS[1], 0, -1)
local wanted = ARGV[1]
local batch = {}
for _, raw in ipairs(rows) do
    local item = cjson.decode(raw)
    local raw_scope = item.active_tag_scope
    local scope = {}
    if type(raw_scope) == 'table' then
        local seen = {}
        for _, tag in ipairs(raw_scope) do
            if type(tag) == 'string' and not seen[tag] then
                seen[tag] = true
                table.insert(scope, tag)
            end
        end
        table.sort(scope)
    end
    local signature = table.concat(scope, ',')
    if wanted == '__first__' then wanted = signature end
    if signature ~= wanted then break end
    table.insert(batch, raw)
end
if #batch > 0 then redis.call('LTRIM', KEYS[1], #batch, -1) end
return batch
"""


def drain_inbox(session_id, *, active_tag_scope: list[str] | tuple[str, ...] | None = None) -> list[dict]:
    """Take the oldest contiguous batch with one Tag Lens, optionally only the active one."""
    client = redis_client()
    wanted = None if active_tag_scope is None else sorted(set(active_tag_scope))
    if client is None:
        with _local_guard:
            waiting = _local_inboxes.get(str(session_id), [])
            raw = []
            for item in waiting:
                scope = sorted(set(json.loads(item).get("active_tag_scope") or []))
                if wanted is None:
                    wanted = scope
                if scope != wanted:
                    break
                raw.append(item)
            if len(raw) == len(waiting):
                _local_inboxes.pop(str(session_id), None)
            else:
                _local_inboxes[str(session_id)] = waiting[len(raw) :]
    else:
        signature = "__first__" if wanted is None else ",".join(wanted)
        raw = client.eval(_DRAIN_SCOPE_BATCH, 1, _inbox_key(session_id), signature)
    return [json.loads(item) for item in raw]


def inbox_waiting(session_id) -> bool:
    client = redis_client()
    if client is None:
        with _local_guard:
            return bool(_local_inboxes.get(str(session_id)))
    return bool(client.llen(_inbox_key(session_id)))


class InboxControl:
    """Turn control for a user's turn: stops on the stop flag, steers with the inbox.

    Uploads sent with steering messages are kept in ``uploads`` for the caller to
    remove once the turn has stored copies of them.
    """

    # Before a steering message in a turn another bot (or a finished worker) started, so the
    # model knows it's from the user, not from whoever sent the request.
    DELEGATED_NOTE = "[The user sent this while you were working on the request above. Follow it.]"

    def __init__(self, session, *, delegated: bool = False):
        self.session = session
        self.delegated = delegated
        self.uploads: list = []

    def finish(self) -> None:
        """Remove uploads the turn has stored copies of."""
        remove_persisted_uploads(self.session, self.uploads)
        self.uploads = []

    async def check(self):
        from asgiref.sync import sync_to_async

        return await sync_to_async(self._check, thread_sensitive=True)()

    def pending(self) -> bool:
        """A stop or message is waiting (nothing is taken): checked right before an
        automatically approved tool starts, so a later message keeps it from running."""
        session_id = str(self.session.id)
        return stop_requested(session_id) or inbox_waiting(session_id)

    def _check(self):
        from django_ergo.conversation.structured import SteeringMessage, TurnSignal

        session_id = str(self.session.id)
        if stop_requested(session_id):
            # Leave the inbox alone: an interrupt's message starts the next turn.
            return TurnSignal(stop=True)
        items = drain_inbox(session_id, active_tag_scope=getattr(self.session, "active_tag_scope", ()))
        if not items:
            # A different lens needs its own context builder and native history.
            return TurnSignal(stop=inbox_waiting(session_id))
        text, attachment_ids = combine(items)
        attachments, uploads = take_uploads(self.session, attachment_ids)
        self.uploads.extend(uploads)
        notify(session_id)
        if self.delegated:
            text = f"{self.DELEGATED_NOTE}\n\n{text}"
        return TurnSignal(
            messages=[SteeringMessage(text, attachments or None, author=authenticated_author(items, self.session))]
        )


def combine(items: list[dict]) -> tuple[str, list[str]]:
    """Messages queued together, as one message and its files."""
    texts = [item["text"] for item in items if item.get("text")]
    attachment_ids = [a for item in items for a in item.get("attachment_ids") or []]
    return "\n\n".join(texts) or "(see the attached files)", attachment_ids


def authenticated_author(items, session):
    """Attribute a batch to its authenticated Django user.

    Only an interactive session batch from the session's owner carries
    ``authenticated_by: "ergonaut_session"`` (for host review and ``owner_turn``).
    API-key owner batches carry ``authenticated_by: "ergonaut_api_key"`` (verified
    for policy review without elevating to ``owner_turn``); page-action and
    non-owner turns from one authenticated user carry ``django_user_identity``
    without ``authenticated_by``; mixed or unattributed batches return ``None``.
    """
    from django.contrib.auth import get_user_model
    from django_ergo.conversation.identity import django_user_identity

    interactive_ids = {item.get("authenticated_user_id") for item in items}
    author_ids = {
        item.get("author_user_id") or item.get("authenticated_user_id") or item.get("api_key_user_id") for item in items
    }
    if (
        len(interactive_ids) == 1
        and None not in interactive_ids
        and interactive_ids == {str(session.user_id)}
        and author_ids == interactive_ids
    ):
        return {**django_user_identity(session.user), "authenticated_by": "ergonaut_session"}
    if author_ids == {str(session.user_id)} and all(
        (item.get("authenticated_user_id") or item.get("api_key_user_id")) == str(session.user_id) for item in items
    ):
        return {**django_user_identity(session.user), "authenticated_by": "ergonaut_api_key"}
    if len(author_ids) != 1 or None in author_ids:
        return None
    author_id = next(iter(author_ids))
    if author_id == str(session.user_id):
        return django_user_identity(session.user)
    sender = get_user_model().objects.filter(pk=author_id, is_active=True).first()
    return django_user_identity(sender) if sender is not None else None


def remove_uploads(rows) -> None:
    for row in rows:
        row.file.delete(save=False)
        row.delete()


def remove_persisted_uploads(session, rows) -> None:
    """Remove upload rows only once their message-bound copies have been persisted."""
    if not rows:
        return
    persisted_ids = set(
        session.attachments.filter(
            source="message",
            metadata__uploaded_as__in=[str(row.id) for row in rows],
        ).values_list("metadata__uploaded_as", flat=True)
    )
    remove_uploads([row for row in rows if str(row.id) in persisted_ids])


def notify(session_id, *, using: str | None = None) -> None:
    """Tell SSE streams that a session changed. Never raises."""
    if not session_id:
        return
    client = redis_client()
    if client is not None:
        try:
            client.publish(CHANNEL, str(session_id))
        except Exception:  # noqa: BLE001 — live updates are best-effort
            logger.debug("Could not publish a session change", exc_info=True)
    try:
        from django.db import connections, transaction

        from ergonaut.apps.bots.local_runner import notify_session

        connection = connections[using or "default"]
        if connection.connection is None and not connection.in_atomic_block:
            notify_session(session_id)
        else:
            transaction.on_commit(lambda: notify_session(session_id), using=using)
    except Exception:  # noqa: BLE001 — live updates are best-effort
        logger.debug("Could not notify local SSE subscribers", exc_info=True)


def notify_table(bot_name: str, table: str) -> None:
    """Tell open pages that a bot table changed. Never raises."""
    client = redis_client()
    if client is None:
        return
    try:
        client.publish(TABLES_CHANNEL, f"{bot_name}:{table}")
    except Exception:  # noqa: BLE001 — live updates are best-effort
        logger.debug("Could not publish a table change", exc_info=True)


def take_uploads(session, attachment_ids: list[str]) -> tuple[list, list]:
    """Session files to send with a message, as Attachments; the uploads are removed
    once the message carries copies of them."""
    from django_ergo.conversation.attachments import Attachment

    rows = list(session.attachments.filter(id__in=attachment_ids, message_sequence__isnull=True, source="upload"))
    attachments = []
    for row in rows:
        with row.file.open("rb") as handle:
            data = handle.read()
        attachments.append(
            Attachment(
                media_type=row.media_type,
                data=data,
                filename=row.filename,
                transcript=row.transcript,
                kind=row.kind,
                metadata={**(row.metadata or {}), "uploaded_as": str(row.id)},
            )
        )
    return attachments, rows


@shared_task(
    name="ergonaut.run_turn",
    ignore_result=True,
    bind=True,
    max_retries=None,
    time_limit=TURN_TIME_LIMIT_SECONDS,
)
def run_turn(  # noqa: PLR0913
    self,
    session_id: str,
    message: str | None = None,
    approve: bool | dict[str, bool] | None = None,
    attachment_ids: list[str] | None = None,
    approval_ids: list[str] | None = None,
    stop: bool = False,
    authenticated_approval_id: str | None = None,
    dead_turn_retry: dict | None = None,
    attention_call_id: str | None = None,
) -> None:
    """Answer the session's inbox, or answer the approval the user saw (then the inbox).

    ``approve`` is one answer for every waiting tool call, or one per call by id.
    ``approval_ids`` are the tool calls the user was shown; if the turn now
    waits on anything else (a double click after it moved on), nothing runs.
    ``stop`` ends the turn after the answer instead of giving the model another step.
    A ``message`` passed in (a task queued before the inbox) joins the inbox.
    """
    from django_ergo.conversation.models import ConversationSession

    if dead_turn_retry is not None or attention_call_id is not None:
        eager = getattr(self.request, "is_eager", False)
        with session_lock(session_id, wait=eager) as locked:
            if not locked:
                raise self.retry(countdown=3)
            session = ConversationSession.objects.select_related("user").get(id=session_id)
            if session.status == "completed":
                return
            if attention_call_id is not None:
                answer_attention(session, attention_call_id)
            else:
                answer_dead_turn_retry(session, message, dead_turn_retry)
        queue_waiting(session_id)
        return
    if approve is None:
        _release_dispatch(session_id, "turn")  # anything sent from now on queues a new one
    if message is not None:
        push_message(session_id, message, attachment_ids)
    session = ConversationSession.objects.select_related("user").get(id=session_id)
    if approve is None:
        with session_lock(session_id, wait=False) as locked:
            if not locked:
                return  # the running turn takes the message
            answer_inbox(session)
    else:
        eager = getattr(self.request, "is_eager", False)
        with session_lock(session_id, wait=eager) as locked:
            if not locked:
                # Another turn of this session is running; try again shortly.
                raise self.retry(countdown=3)
            answer_approval(
                session, approve, approval_ids, stop=stop, authenticated_approval_id=authenticated_approval_id
            )
            answer_inbox(session)
    queue_waiting(session_id)


def continue_attention(call_id: str) -> bool:
    """Reserve after commit, keeping broker failures and lost tasks recoverable."""
    if not apps.is_installed("django_ergo.attention"):
        return False

    from django.db import transaction
    from django.utils import timezone
    from django.utils.dateparse import parse_datetime
    from django_ergo.conversation.models import StructuredCall

    with transaction.atomic():
        call = StructuredCall.objects.select_for_update().filter(pk=call_id, status="awaiting_approval").first()
        if call is None:
            return False
        journal = (call.metadata or {}).get("attention_continuation", {})
        if journal.get("state") not in {"pending", "enqueued"}:
            return False
        dispatched_at = parse_datetime(journal.get("dispatched_at") or "")
        if (
            journal.get("state") == "enqueued"
            and dispatched_at
            and (timezone.now() - dispatched_at < timezone.timedelta(minutes=2))
        ):
            return False
        stamp = timezone.now().isoformat()
        call.metadata = {
            **(call.metadata or {}),
            "attention_continuation": {**journal, "state": "enqueued", "dispatched_at": stamp},
        }
        call.save(update_fields=["metadata", "updated_at"])
    try:
        _dispatch(run_turn, str(call.session_id), kwargs={"attention_call_id": str(call.pk)}, defer_on_commit=False)
    except Exception:
        logger.exception("Attention continuation dispatch failed for %s", call.pk)
        with transaction.atomic():
            call = StructuredCall.objects.select_for_update().get(pk=call_id)
            if (call.metadata or {}).get("attention_continuation") == {
                **journal,
                "state": "enqueued",
                "dispatched_at": stamp,
            }:
                call.metadata = {**call.metadata, "attention_continuation": {**journal, "state": "pending"}}
                call.save(update_fields=["metadata", "updated_at"])
    return True


def answer_attention(session, call_id: str) -> None:
    if not apps.is_installed("django_ergo.attention"):
        return

    from django_ergo.conversation.models import StructuredCall

    call = StructuredCall.objects.filter(pk=call_id, session=session, status="awaiting_approval").first()
    if call is None or (call.metadata or {}).get("pending_attention"):
        return
    meta = dict(call.metadata or {})
    if meta.get("attention_continuation", {}).get("state") not in {"pending", "enqueued"}:
        return
    bot_loaded = False
    try:
        bot = loaded_bot(session)
        bot_loaded = True
        async_to_sync(bot.resume)(session, {}, call_id=call_id, control=InboxControl(session), raise_on_call_error=True)
        from django.db import transaction

        with transaction.atomic():
            call = StructuredCall.objects.select_for_update().get(pk=call_id, session=session)
            cont = dict((call.metadata or {}).get("attention_continuation") or {})
            if (
                call.status == "awaiting_approval"
                and not (call.metadata or {}).get("pending_attention")
                and cont.get("state") in {"pending", "enqueued"}
            ):
                attempts = int(cont.get("attempts") or 0) + 1
                failed = attempts >= ATTENTION_CONTINUATION_MAX_ATTEMPTS
                error = "Attention continuation returned without claiming the call"
                cont.update(state="failed" if failed else "pending", attempts=attempts, error=error)
                call.metadata = {**(call.metadata or {}), "attention_continuation": cont}
                fields = ["metadata", "updated_at"]
                if failed:
                    call.status = "failed"
                    call.error = error
                    fields.extend(["status", "error"])
                call.save(update_fields=fields)
    except Exception as exc:
        from django.db import transaction
        from django_ergo.conversation.structured import StructuredCallError

        error = f"{type(exc).__name__}: {exc}"[:1000]
        with transaction.atomic():
            call = StructuredCall.objects.select_for_update().get(pk=call_id, session=session)
            cont = dict((call.metadata or {}).get("attention_continuation") or {})
            if (
                call.status != "awaiting_approval"
                or cont.get("state") not in {"pending", "enqueued"}
                or (call.metadata or {}).get("pending_attention")
            ):
                if isinstance(exc, StructuredCallError):
                    return
                raise
            attempts = int(cont.get("attempts") or 0) + 1
            failed = (
                isinstance(exc, StructuredCallError)
                or (not bot_loaded and isinstance(exc, LookupError | ValueError))
                or attempts >= ATTENTION_CONTINUATION_MAX_ATTEMPTS
            )
            cont.update(state="failed" if failed else "pending", attempts=attempts, error=error)
            call.metadata = {**(call.metadata or {}), "attention_continuation": cont}
            fields = ["metadata", "updated_at"]
            if failed:
                call.status = "failed"
                call.error = error
                fields.extend(["status", "error"])
            call.save(update_fields=fields)
        logger.exception("Attention continuation %s %s", call_id, "failed" if failed else "will retry")
    finally:
        notify(session.pk)


def answer_dead_turn_retry(session, message: str | None, lineage: dict) -> None:
    """Broker redelivery and beat reconciliation converge under the turn lock."""
    from django.db import transaction
    from django_ergo.conversation.models import StructuredCall

    parent_id = lineage.get("dead_turn_retry_parent_call_id")
    origin_id = lineage.get("dead_turn_retry_origin_call_id")
    with transaction.atomic():
        parent = StructuredCall.objects.select_for_update().filter(pk=parent_id, session=session).first()
        if parent is None:
            return
        outbox = dict((parent.metadata or {}).get("dead_turn_retry_outbox") or {})
        expected = retry_lineage(outbox)
        if lineage != expected or outbox.get("state") not in {"pending", "dispatching", "enqueued", "running"}:
            return
        if StructuredCall.objects.filter(
            session=session,
            metadata__dead_turn_retry_origin_call_id=origin_id,
            metadata__dead_turn_retry_parent_call_id=str(parent.pk),
        ).exists():
            return
        outbox["state"] = "running"
        parent.metadata = {**(parent.metadata or {}), "dead_turn_retry_outbox": outbox}
        parent.save(update_fields=["metadata", "updated_at"])
    try:
        if not session.user or not session.user.is_active:
            raise PermissionError("Retry session owner is inactive")
        async_to_sync(loaded_bot(session).ask)(
            session, message or outbox["prompt"], control=InboxControl(session), turn_metadata=lineage
        )
    except Exception as exc:
        logger.exception("Dead-turn retry for session %s failed", session.pk)
        record_failure(session, message, exc, turn_metadata=lineage)
    finally:
        notify(session.pk)


@shared_task(name="ergonaut.revalidate_pending", ignore_result=True, bind=True, max_retries=None)
def revalidate_pending(self, session_id: str, call_id: str, digest: str) -> None:
    """Revalidate one explicitly identified current call under the session turn lock."""
    from django_ergo.conversation.models import ConversationSession

    eager = getattr(self.request, "is_eager", False)
    with session_lock(session_id, wait=eager) as locked:
        if not locked:
            raise self.retry(countdown=3)
        session = ConversationSession.objects.select_related("user").get(pk=session_id)
        if not session.user or not session.user.is_active:
            return
        bot = loaded_bot(session)
        control = InboxControl(session)
        try:
            async_to_sync(bot.resume)(
                session,
                {},
                control=control,
                revalidate_call_id=call_id,
                revalidate_digest=digest,
            )
        finally:
            notify(session_id)


@shared_task(
    name="ergonaut.generate_illustration",
    bind=True,
    max_retries=2,
    soft_time_limit=ILLUSTRATION_SOFT_TIMEOUT_SECONDS,
    time_limit=ILLUSTRATION_HARD_TIMEOUT_SECONDS,
)
def generate_illustration(self, job_id: str, run_token: str) -> None:
    """Generate a durable illustration outside the web request."""
    from django_ergo.bots.admission_drain import execution

    from ergonaut.api.illustrate import mark_illustration_retry, run_illustration_job

    with execution() as admitted:
        if not admitted:
            raise self.retry(countdown=5, max_retries=None)
        try:
            run_illustration_job(job_id, run_token)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            retry = mark_illustration_retry(job_id, run_token, error, final=self.request.retries >= self.max_retries)
            if retry:
                raise self.retry(exc=exc, countdown=5 * (self.request.retries + 1)) from exc


def loaded_bot(session):
    from django_ergo.bots import webhooks

    registry = webhooks.get_registry()
    if registry is None or session.bot_name not in registry:
        msg = f"The {session.bot_name} bot isn't loaded"
        raise LookupError(msg)
    return registry.get(session.bot_name)


def answer_approval(
    session,
    approve: bool | dict[str, bool],
    approval_ids: list[str] | None,
    *,
    stop: bool = False,
    authenticated_approval_id: str | None = None,
) -> None:
    session_id = str(session.id)
    if stop:
        set_stop(session_id)  # the resumed turn stops before the model's next step
    else:
        clear_stop(session_id)
    try:
        bot = loaded_bot(session)
        pending = async_to_sync(bot.pending_call)(session)
        if pending is not None:
            from django_ergo.bots.service_intake import verify_call_service_envelope

            integrity_ok, _ = verify_call_service_envelope(bot, pending)
            if not integrity_ok:
                logger.warning(
                    "Approval resume aborted for session %s call %s: envelope integrity verification failed",
                    session_id,
                    pending.pk,
                )
                return
        waiting = sorted(a["id"] for a in (pending.metadata or {}).get("pending_approvals", [])) if pending else []
        if pending is not None and (approval_ids is None or sorted(approval_ids) == waiting):
            from django_ergo.conversation.toolkit import approval_pending_digest, authenticated_approval_batch

            batch = None
            if authenticated_approval_id is not None:
                batch = next(
                    (
                        item
                        for item in (pending.metadata or {}).get("authenticated_approval_decisions", [])
                        if item.get("id") == authenticated_approval_id
                    ),
                    None,
                )
                decisions = approve if isinstance(approve, dict) else dict.fromkeys(waiting, approve)
                if (
                    batch is None
                    or batch.get("call_id") != str(pending.pk)
                    or batch.get("decisions") != decisions
                    or batch.get("pending_sha256")
                    != approval_pending_digest((pending.metadata or {}).get("pending_approvals", []))
                ):
                    logger.warning(
                        "Approval batch verification failed for session %s call %s authenticated_approval_id=%s (found=%s)",
                        session_id,
                        pending.pk,
                        authenticated_approval_id,
                        batch is not None,
                    )
                    return
            control = InboxControl(session)
            token = authenticated_approval_batch.set(batch)
            try:
                async_to_sync(bot.resume)(session, approve, control=control)
            finally:
                authenticated_approval_batch.reset(token)
                remove_persisted_uploads(session, control.uploads)
    except Exception as exc:
        logger.exception("Turn for session %s failed", session_id)
        record_failure(session, None, exc)
    finally:
        notify(session_id)


def attention_waiting(session_id) -> bool:
    if not apps.is_installed("django_ergo.attention"):
        return False

    from django.db.models import Q
    from django_ergo.conversation.models import StructuredCall

    return (
        StructuredCall.objects.filter(session_id=session_id, status="awaiting_approval")
        .filter(
            Q(metadata__has_key="pending_attention")
            | Q(metadata__attention_continuation__state__in=["pending", "enqueued"])
        )
        .exists()
    )


def answer_inbox(session) -> None:
    """Run turns, holding the lock, until the inbox is empty."""
    session_id = str(session.id)
    from django_ergo.bots.admission_drain import execution

    while True:
        # Each inbox batch starts another turn. A turn already running may
        # finish and take steering, but must not claim the next queued batch.
        with execution(scope=str(session_id)) as admitted:
            if not admitted:
                return
            if attention_waiting(session_id):
                return
            clear_stop(session_id)  # a stop meant for an earlier turn
            items = drain_inbox(session_id)
            if not items:
                return
            message, attachment_ids = combine(items)
            uploads = []
            control = InboxControl(session)
            try:
                bot = loaded_bot(session)
                attachments, uploads = take_uploads(session, attachment_ids)
                scope: list[str] = []
                for item in items:
                    for tag in item.get("active_tag_scope") or []:
                        if tag and tag not in scope:
                            scope.append(tag)
                async_to_sync(bot.ask)(
                    session,
                    message,
                    attachments=attachments or None,
                    author=authenticated_author(items, session),
                    control=control,
                    active_tag_scope=scope or None,
                )
            except Exception as exc:
                logger.exception("Turn for session %s failed", session_id)
                record_failure(session, message, exc)
            finally:
                remove_persisted_uploads(session, [*uploads, *control.uploads])
                notify(session_id)


async def run_channel_turn(session, run):
    """CHANNEL_TURN_RUNNER: a turn a chat channel (Telegram) starts holds the session's turn
    lock like the app's own turns, so they take turns; messages sent from the app while it
    runs steer it, and the ones that arrive as it ends get a turn of their own."""
    from asgiref.sync import sync_to_async

    session_id = str(session.id)
    control = InboxControl(session)
    lock = None

    def acquire():
        nonlocal lock
        candidate = session_lock(session_id, wait=False)
        if candidate.__enter__():
            lock = candidate
            return True
        candidate.__exit__(None, None, None)
        return False

    def finish():
        if lock is None:
            return
        try:
            remove_uploads(control.uploads)
        finally:
            try:
                lock.__exit__(None, None, None)
            finally:
                notify(session_id)
                queue_waiting(session_id)

    deadline = time.monotonic() + LOCK_SECONDS
    try:
        while not await sync_to_async(acquire, thread_sensitive=True)():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                msg = f"Session {session_id} is busy"
                raise RuntimeError(msg)
            await asyncio.sleep(min(0.1, remaining))
            if time.monotonic() >= deadline:
                msg = f"Session {session_id} is busy"
                raise RuntimeError(msg)
        await sync_to_async(clear_stop)(session_id)  # a stop meant for an earlier turn
        return await run(control)
    finally:
        # Both callbacks use the same serial executor: even if cancellation hides a
        # successful acquire's return, finish runs after it and releases its lock.
        # Shield cleanup so a second cancellation cannot discard that queued release.
        await asyncio.shield(sync_to_async(finish, thread_sensitive=True)())


def queue_waiting(session_id) -> None:
    """After releasing a session's lock: a message that arrived as the holder finished
    gets a turn of its own, and so does a bot-to-bot message that queued while the turn ran
    (the turn's own dispatch can reach a worker before the lock is released)."""
    from django_ergo.bots import messaging

    if inbox_waiting(session_id):
        queue_inbox_turn(session_id)
    messaging.redispatch_waiting(session_id)


def queue_inbox_turn(session_id) -> bool:
    """Queue a run_turn to answer the session's inbox, unless one is already queued (it
    takes everything in the inbox when it runs). Returns whether a task was sent."""
    if attention_waiting(session_id):
        return False
    if not _claim_dispatch(session_id, "turn"):
        return False
    try:
        _dispatch(run_turn, str(session_id))
    except Exception:
        _release_dispatch(session_id, "turn")
        raise
    return True


def record_failure(session, message: str | None, exc: Exception, *, turn_metadata: dict | None = None) -> None:
    """Make a failure before the turn's call existed visible, so the chat stops waiting."""
    from django.utils import timezone
    from django_ergo.conversation.models import StructuredCall

    recent = timezone.now() - timezone.timedelta(minutes=1)
    failures = session.structured_calls.filter(created_at__gte=recent, status="failed")
    if turn_metadata:
        failures = failures.filter(
            metadata__dead_turn_retry_parent_call_id=turn_metadata["dead_turn_retry_parent_call_id"]
        )
    if failures.exists():
        return  # the call itself recorded it
    StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user_id=session.user_id,
        request=message or "",
        status="failed",
        error=f"{type(exc).__name__}: {exc}"[:2000],
        metadata=turn_metadata or {},
    )


def queue_turn(
    session_id,
    *,
    approve: bool | dict[str, bool] | None = None,
    approval_ids: list[str] | None = None,
    authenticated_approval_id: str | None = None,
) -> bool:
    """Queue a turn. Returns True when a worker will run it, False when it already ran."""
    from django.conf import settings

    from ergonaut.apps.bots.local_runner import is_local_runtime

    eager = False if is_local_runtime() else getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False)
    if approve is None and not eager:
        queue_inbox_turn(session_id)  # one already queued takes this message too
        notify(session_id)
        return True
    result = _dispatch(run_turn, str(session_id), None, approve, [], approval_ids, False, authenticated_approval_id)
    notify(session_id)
    # Eager, a message for a turn running in another request waits for that turn.
    return (not eager and result is not None) or (eager and turn_running(session_id))


def queue_message(
    session_id,
    text: str,
    attachment_ids: list[str] | None = None,
    *,
    interrupt: bool = False,
    authenticated_user_id=None,
    author_user_id=None,
    api_key_user_id=None,
    active_tag_scope: list[str] | None = None,
) -> bool:
    """Send a message: it steers the running turn, or starts one. ``interrupt`` stops the
    running turn first, so the message starts the next one. Returns as queue_turn does."""
    if interrupt:
        request_stop(session_id)
    push_message(
        session_id,
        text,
        attachment_ids,
        authenticated_user_id=authenticated_user_id,
        author_user_id=author_user_id,
        api_key_user_id=api_key_user_id,
        active_tag_scope=active_tag_scope,
    )
    return queue_turn(session_id)


def deliver_locked(message_id: str):
    """Deliver a bot-to-bot message under its recipient's turn lock; returns the recipient's id.

    The recipient's oldest queued message goes out (see ``messaging.deliver``), so
    messages run in the order they were sent. While a turn holds the lock the message
    stays queued: that turn's end sends it on (``queue_waiting``)."""
    from django_ergo.bots import messaging
    from django_ergo.conversation.models import ThreadMessage

    recipient_id = ThreadMessage.objects.filter(id=message_id).values_list("recipient_session_id", flat=True).first()
    if recipient_id is None:
        return None
    with session_lock(str(recipient_id), wait=False) as locked:
        if locked:
            clear_stop(recipient_id)  # a stop meant for an earlier turn
            messaging.deliver(message_id, locked=True)
    if locked:
        queue_waiting(recipient_id)
    return recipient_id


@shared_task(name="ergonaut.deliver_thread_message", ignore_result=True, time_limit=TURN_TIME_LIMIT_SECONDS)
def deliver_thread_message(message_id: str) -> None:
    """Run the recipient's turn for a bot-to-bot message (see django_ergo.bots.messaging)."""
    from django_ergo.conversation.models import ThreadMessage

    recipient_id = ThreadMessage.objects.filter(id=message_id).values_list("recipient_session_id", flat=True).first()
    if recipient_id is not None:
        _release_dispatch(str(recipient_id), "delivery")  # later sends queue their own
    notify(deliver_locked(message_id))


def queue_thread_message(message_id: str) -> None:
    """THREAD_MESSAGE_RUNNER: a worker delivers it. Without a broker, a background thread does,
    since an eager task would run inside the sender's own turn.

    Delivery serves the recipient's oldest queued message, whichever id it was sent
    for, so one task queued per recipient is enough: a dispatch while one waits in the
    broker (a sweep, a turn's end, the next send) adds nothing."""
    from django.conf import settings
    from django_ergo.conversation.models import ThreadMessage

    from ergonaut.apps.bots.local_runner import is_local_runtime

    if not is_local_runtime() and getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
        start_daemon(deliver_locked, message_id)
        return
    recipient_id = ThreadMessage.objects.filter(id=message_id).values_list("recipient_session_id", flat=True).first()
    if recipient_id is None:
        return
    recipient_id = str(recipient_id)
    if not _claim_dispatch(recipient_id, "delivery"):
        return
    try:
        _dispatch(deliver_thread_message, message_id)
    except Exception:
        _release_dispatch(recipient_id, "delivery")
        raise


@shared_task(name="ergonaut.archive_idle_threads", ignore_result=True)
def archive_idle_threads() -> list[str]:
    """Archive threads idle past their bot's sessions.archive_after_days."""
    from django_ergo.bots import archival, webhooks

    registry = webhooks.get_registry()
    archived = archival.archive_idle_threads(list(registry) if registry is not None else [])
    for session_id in archived:
        notify(session_id)
    if archived:
        logger.info("Archived %d idle threads", len(archived))
    return archived


@shared_task(name="ergonaut.refresh_pull_requests", ignore_result=True)
def refresh_pull_requests(max_age_seconds: int = 120) -> int:
    """Read the live state of recorded pull requests that may still change (not merged or
    closed, last checked over ``max_age_seconds`` ago), so cards and chips stay current."""
    from datetime import datetime

    from django.utils import timezone
    from django_ergo.conversation.links import pull_requests_to_refresh, refresh_pull_request

    stale = timezone.now() - timezone.timedelta(seconds=max_age_seconds)
    refreshed = 0
    for row in pull_requests_to_refresh()[:50]:
        checked = (row.metadata or {}).get("checked_at")
        if checked and datetime.fromisoformat(checked) > stale:
            continue
        before = dict(row.metadata or {})
        if refresh_pull_request(row):
            refreshed += 1
            if {k: before.get(k) for k in ("title", "state", "checks")} != {
                k: row.metadata.get(k) for k in ("title", "state", "checks")
            }:
                notify(row.session_id)
    return refreshed


@shared_task(name="ergonaut.sync_provider_usage", ignore_result=True)
def sync_provider_usage() -> str:
    """Fetch every subscription's usage windows for the router and the Routing
    page (beat runs this every ``ERGONAUT_USAGE_SYNC_SECONDS``)."""
    from django_ergo.bots import usage_sync, webhooks

    registry = webhooks.get_registry()
    providers = registry.providers if registry is not None else None
    if providers is None:
        return "no bots loaded"
    state = usage_sync.sync_usage(providers)
    if state.error:
        logger.warning("Usage sync failed: %s", state.error)
    return state.error or "ok"


@shared_task(name="ergonaut.run_bot_task", queue="bot_tasks", bind=True, max_retries=None)
def run_bot_task(self, bot_name: str, task_name: str, args: list, kwargs: dict):
    """Run a bot's @bot_task on a worker (see django_ergo.bots.background)."""
    from django_ergo.bots import background
    from django_ergo.bots.admission_drain import execution

    with execution() as admitted:
        if not admitted:
            raise self.retry(countdown=5)
        return background.execute(bot_name, task_name, args, kwargs)


@shared_task(name="ergonaut.hindsight_retain", ignore_result=True, queue="bot_tasks")
def hindsight_retain(bank: str, item: dict) -> None:
    from django_ergo.plugins.hindsight_memory import retain_item

    retain_item(bank, item)


@shared_task(name="ergonaut.hindsight_sync_pull_requests", ignore_result=True, queue="bot_tasks")
def hindsight_sync_pull_requests() -> dict:
    """Write recently updated pull requests to Hindsight memory, one document each
    (beat runs this every 30 minutes; see docs/hindsight-memory.md)."""
    from django_ergo.bots import webhooks
    from django_ergo.plugins.hindsight_pr_events import sync_all

    registry = webhooks.get_registry()
    return sync_all(registry) if registry is not None else {}


def queue_hindsight_retain(bank: str, item: dict) -> None:
    _dispatch(hindsight_retain, bank, item)


class CeleryTaskHandle:
    """A @bot_task running on a Celery worker; wait() or await it."""

    def __init__(self, result):
        self.result = result
        self.id = result.id

    def done(self) -> bool:
        return self.result.ready()

    def wait(self, timeout: float | None = None):
        # Tools run inside turn tasks, so waiting on another task is allowed here;
        # bot tasks run on their own queue and worker, so a turn can't starve them.
        return self.result.get(timeout=timeout or DEFAULT_TASK_WAIT_SECONDS, disable_sync_subtasks=False)

    def __await__(self):
        import asyncio

        return asyncio.to_thread(self.wait).__await__()


def celery_bot_task(bot_name: str, task_name: str, args: list, kwargs: dict) -> CeleryTaskHandle:
    """BOT_TASK_RUNNER: run @bot_task functions on Celery workers."""
    return CeleryTaskHandle(_dispatch(run_bot_task, bot_name, task_name, args, kwargs, defer_on_commit=False))


@shared_task(name="ergonaut.pull_bot_repos", ignore_result=True)
def pull_bot_repos() -> dict[str, str]:
    """Fast-forward the bot checkouts so merged changes go live (beat runs this)."""
    from ergonaut.apps.bots.reloading import pull_all

    return pull_all()


@shared_task(name="ergonaut.auto_upgrade", ignore_result=True)
def auto_upgrade() -> str:
    """Upgrade to a newer GitHub release if there is one and nothing is running
    (beat runs this every ``ERGONAUT_AUTO_UPGRADE_SECONDS``; see ergonaut/upgrades).
    A busy instance is checked again next time instead of holding the worker: each
    check waits ``ERGONAUT_AUTO_UPGRADE_WAIT_SECONDS`` (default 60) for a 20-second
    gap with no turn running."""
    import os

    from ergonaut import upgrades

    wait = float(os.environ.get("ERGONAUT_AUTO_UPGRADE_WAIT_SECONDS") or 60)
    result = upgrades.run(wait_timeout=wait, quiet_for=20)
    logger.info("auto upgrade: %s", result)
    return result


@shared_task(name="ergonaut.redispatch_thread_messages", ignore_result=True)
def redispatch_thread_messages() -> int:
    """Send on thread messages that have waited over a minute (beat runs this)."""
    from django_ergo.bots import messaging

    return messaging.redispatch_waiting(older_than=60)


def stranded_inboxes(older_than: float = INBOX_STRANDED_SECONDS) -> list[str]:
    """Sessions whose inbox has waited ``older_than`` seconds with no turn running and no
    run_turn queued: the task that should have answered it was lost (a killed worker
    child, a restart) or never sent."""
    client = redis_client()
    now = time.time()
    if client is None:
        with _local_guard:
            candidates = [sid for sid, items in _local_inboxes.items() if items]
    else:
        candidates = []
        for key in client.scan_iter(match="ergonaut:turn:*:inbox", count=500):
            key = key.decode() if isinstance(key, bytes) else key
            candidates.append(key.split(":")[2])
    stranded = []
    for session_id in candidates:
        items = peek_inbox(session_id)
        if not items:
            continue
        times = [item["queued_at"] for item in items if isinstance(item.get("queued_at"), int | float)]
        if times:
            age = now - min(times)
        elif client is not None:
            # Pushed before items carried a time: the key's TTL dates the newest push.
            ttl = client.ttl(_inbox_key(session_id))
            age = INBOX_TTL_SECONDS - ttl if ttl and ttl > 0 else older_than
        else:
            age = older_than
        if age < older_than or turn_running(session_id) or dispatch_pending(session_id, "turn"):
            continue
        stranded.append(session_id)
    return stranded


@shared_task(name="ergonaut.redispatch_inboxes", ignore_result=True)
def redispatch_inboxes(older_than: float = INBOX_STRANDED_SECONDS) -> list[str]:
    """Give a turn to every stranded inbox (beat runs this), through the same
    queue_inbox_turn a new message uses: the turn takes the session's lock, so it can't
    overlap a running one, and an inbox with a turn already queued is left to it."""
    from django_ergo.conversation.models import ConversationSession

    sent = []
    for session_id in stranded_inboxes(older_than):
        if not ConversationSession.objects.filter(id=session_id).exists():
            continue  # a deleted chat: its inbox just expires
        if queue_inbox_turn(session_id):
            sent.append(session_id)
            notify(session_id)
    if sent:
        logger.warning("Redispatched %d stranded inboxes: %s", len(sent), ", ".join(sent))
    return sent


@shared_task(name="ergonaut.fire_wakes", ignore_result=True)
def fire_wakes() -> list[str]:
    """Send due one-shot and recurring self-wakes using the existing beat sweep.
    Each occurrence is claimed once; a failure is never retried automatically."""
    from django_ergo.bots import recurring_wakes, wakes, webhooks

    registry = webhooks.get_registry()
    fired = wakes.fire_due(registry=registry)
    fired.extend(recurring_wakes.fire_due(registry=registry))
    if fired:
        logger.info("Fired %d self-wakes", len(fired))
    return fired


@shared_task(name="ergonaut.check_live_watches", ignore_result=True)
def check_live_watches() -> list[str]:
    """Tell chats their revision is live (every role's processes report it), or
    that their watch expired. Each watch is settled once (beat runs this)."""
    from django_ergo.bots import live_watch, webhooks

    if not live_watch.enabled():
        return []
    settled = live_watch.check_due(registry=webhooks.get_registry())
    live_watch.prune()
    if settled:
        logger.info("Settled %d deploy watches", len(settled))
    return settled


@shared_task(name="ergonaut.run_schedules", ignore_result=True)
def run_schedules() -> list[str]:
    """Send the bots' scheduled messages that are due this minute (beat runs this)."""
    from django_ergo.bots import schedules, webhooks

    registry = webhooks.get_registry()
    ran = schedules.run_due(list(registry) if registry is not None else [])
    if ran:
        logger.info("Ran schedules: %s", ", ".join(ran))
    return ran


@shared_task(name="ergonaut.run_schedule", ignore_result=True, bind=True, max_retries=None)
def run_schedule(self, run_id: int) -> None:
    """Carry out one schedule run's actions, in order (see django_ergo.bots.schedules)."""
    from django_ergo.bots import schedules
    from django_ergo.bots.admission_drain import execution

    with execution() as admitted:
        if not admitted:
            raise self.retry(countdown=5)
        schedules.run_actions(run_id)


def queue_schedule_run(run_id: int) -> None:
    """SCHEDULE_RUNNER: each due run is its own task, so slow code doesn't hold up others."""
    _dispatch(run_schedule, run_id)


@shared_task(name="ergonaut.name_thread", ignore_result=True, bind=True, max_retries=None)
def name_thread(self, session_id: str, message: str) -> None:
    """Title a new thread from its first message (structured call new_thread_metadata)."""
    from django_ergo.bots import webhooks
    from django_ergo.bots.admission_drain import execution
    from django_ergo.conversation.models import ConversationSession

    with execution() as admitted:
        if not admitted:
            if not getattr(self.request, "is_eager", False):
                raise self.retry(countdown=5)
            return
        session = ConversationSession.objects.select_related("user").filter(id=session_id).first()
        registry = webhooks.get_registry()
        if session is None or registry is None or session.bot_name not in registry:
            return
        try:
            found = async_to_sync(registry.get(session.bot_name).thread_metadata)(
                message, user=session.user, session=session
            )
        except Exception:
            logger.exception("Naming thread %s failed", session_id)
            return
        if found.get("title"):
            import json

            from django.db.models.expressions import RawSQL
            from django.utils import timezone

            # Merge just the title in one UPDATE, so a turn writing the metadata at the
            # same moment keeps its own keys.
            changed = ConversationSession.objects.filter(id=session_id, user_title__isnull=True).update(
                metadata=RawSQL(
                    "COALESCE(metadata, '{}'::jsonb) || %s::jsonb", [json.dumps({"title": found["title"]})]
                ),
                updated_at=timezone.now(),
            )
            if changed:
                notify(session_id)


def queue_thread_naming(session_id: str, message: str) -> None:
    """Name it on a worker; without a broker, in a background thread (it's a model call)."""
    from django.conf import settings

    from ergonaut.apps.bots.local_runner import is_local_runtime

    if not is_local_runtime() and getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
        start_daemon(name_thread, session_id, message)
        return
    _dispatch(name_thread, session_id, message)


@shared_task(name="ergonaut.run_worker", ignore_result=True, queue="bot_tasks")
def run_worker(worker_id: str) -> None:
    """One step of a thread's worker (see django_ergo.bots.workers)."""
    from django_ergo.bots import workers

    workers.run(worker_id)


def queue_worker(worker_id: str, delay: float) -> None:
    """WORKER_RUNNER: each step is its own task, so a worker that polls for hours never
    holds a worker process, and survives restarts (see resume_workers)."""
    from django.conf import settings

    from ergonaut.apps.bots.local_runner import is_local_runtime

    if not is_local_runtime() and getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
        from django.db import close_old_connections
        from django_ergo.bots import workers

        def run():
            try:
                workers.run(worker_id)
            finally:
                close_old_connections()

        timer = threading.Timer(delay, run)
        timer.daemon = True
        timer.start()
        return
    _dispatch(run_worker, worker_id, countdown=max(0, delay))


@shared_task(name="ergonaut.resume_workers", ignore_result=True)
def resume_workers() -> int:
    """Restart workers whose next step is long overdue (a lost task, a restart). Beat runs this."""
    from django.db.models import Q
    from django.utils import timezone
    from django_ergo.bots import workers
    from django_ergo.conversation.models import Worker

    now = timezone.now()
    step_lease = timezone.timedelta(seconds=workers.STEP_LEASE_SECONDS)
    overdue = Worker.objects.filter(
        Q(step_started_at__isnull=True) | Q(step_started_at__lt=now - step_lease),
        Q(next_poll_at__lt=now - timezone.timedelta(minutes=3))
        | Q(next_poll_at__isnull=True, created_at__lt=now - timezone.timedelta(minutes=3)),
        status__in=["queued", "running"],
    ).exclude(function__startswith="spoke:")  # Externally driven workers have no local runner.
    count = 0
    for worker in overdue[:100]:
        workers.schedule(worker, 0)
        count += 1
    return count


@shared_task(name="ergonaut.sweep_telegram_notices", ignore_result=True)
def sweep_telegram_notices() -> int:
    """Post due Telegram runtime notices for every bot (beat runs this).

    Upload "may already be here" notices and refusal notices that could not be
    posted, or whose post died mid-way, are retried, recovered and pruned by
    each Telegram plugin's ``sweep_notices``, so a quiet webhook room is swept
    without waiting for traffic. Bounded per run, and safe beside the bots
    process's own sweeps: every claim is a conditional database update.
    """
    from django_ergo.bots import webhooks

    registry = webhooks.get_registry()
    posted = 0
    # Iterating a registry yields Bot objects, not names.
    for bot in list(registry) if registry is not None else []:
        name = getattr(bot, "name", bot)
        try:
            sweep = getattr(bot.plugin("telegram"), "sweep_notices", None)
            if not callable(sweep):
                continue
            posted += async_to_sync(sweep)()
        except Exception:
            logger.exception("Sweeping Telegram notices for %s failed", name)
    return posted


@shared_task(name="ergonaut.reconcile_runpod", ignore_result=True, queue="runpod_maintenance")
def reconcile_runpod() -> dict:
    """Maintain durable rentals even when the bot/Worker/chat has disappeared."""
    from django_ergo.bots.admission_drain import execution
    from django_ergo.plugins.runpod.native import reconcile_once

    with execution() as admitted:
        if not admitted:
            return {"deferred": "draining"}
        return reconcile_once()


# A call still in progress, untouched this long, whose session holds no turn lock,
# belongs to a turn that died (a killed worker or shell, a restart).
DEAD_TURN_MINUTES = 10
# When someone presses stop and no turn holds the lock, a call this old is dead: a
# live turn's lock outlives its holder by at most LOCK_TTL_SECONDS.
STOPPED_DEAD_SECONDS = 2 * LOCK_TTL_SECONDS
DEAD_TURN_ERROR = "The turn stopped without finishing (its worker or process exited)."
DEAD_DELEGATE_CONTINUATION_ERROR = "The delegated continuation may have started; reconcile its actions before retrying."


_RECOVERY_CURSORS: dict[str, tuple[str, str]] = {}


def _load_recovery_cursor(cursor_key: str) -> tuple[str, str] | None:
    client = redis_client()
    if client is not None and callable(getattr(client, "get", None)):
        try:
            raw = client.get(cursor_key)
        except Exception:  # noqa: BLE001 — best-effort cursor load
            pass
        else:
            if raw is None:
                _RECOVERY_CURSORS.pop(cursor_key, None)
                return None
            if isinstance(raw, bytes):
                raw = raw.decode()
            if isinstance(raw, str) and "|" in raw:
                ts_iso, pk = raw.split("|", 1)
                if ts_iso and pk:
                    return ts_iso, pk
            _RECOVERY_CURSORS.pop(cursor_key, None)
            return None
    return _RECOVERY_CURSORS.get(cursor_key)


def _save_recovery_cursor(cursor_key: str, cursor: tuple[str, str] | None) -> None:
    if cursor is None:
        _RECOVERY_CURSORS.pop(cursor_key, None)
    else:
        _RECOVERY_CURSORS[cursor_key] = cursor
    client = redis_client()
    if client is None:
        return
    try:
        if cursor is None:
            if callable(getattr(client, "delete", None)):
                client.delete(cursor_key)
        elif callable(getattr(client, "set", None)):
            client.set(cursor_key, f"{cursor[0]}|{cursor[1]}", ex=3600)
    except Exception:  # noqa: BLE001 — best-effort cursor save
        pass


def _scan_with_cursor(  # noqa: PLR0913
    qs,
    *,
    cursor_key: str,
    ts_field: str,
    handle_row,
    page_size: int = 100,
    max_scan: int = 500,
    max_actions: int = 100,
) -> int:
    """Fairly paginate ``qs`` ordered by ``(ts_field, pk)`` with bounded work
    and a durable cursor so >100 skipped or forged rows never starve later rows."""
    from datetime import datetime

    from django.core.exceptions import ValidationError
    from django.db.models import Q

    ordered = qs.order_by(ts_field, "pk")
    cursor = _load_recovery_cursor(cursor_key)
    actions = 0
    scanned = 0
    wrapped = False

    while scanned < max_scan and actions < max_actions:
        page_qs = ordered
        if cursor is not None:
            try:
                cursor_ts = datetime.fromisoformat(cursor[0])
                cursor_pk = cursor[1]
                page_qs = page_qs.filter(
                    Q(**{f"{ts_field}__gt": cursor_ts}) | Q(**{ts_field: cursor_ts, "pk__gt": cursor_pk})
                )
            except (ValueError, TypeError, ValidationError):
                cursor = None
                page_qs = ordered
        remaining_scan = max_scan - scanned
        fetch = min(page_size, remaining_scan)
        page = list(page_qs[:fetch])
        if not page:
            if cursor is not None and not wrapped:
                cursor = None
                wrapped = True
                continue
            cursor = None
            break
        hit_action_cap = False
        for row in page:
            scanned += 1
            ts_val = getattr(row, ts_field)
            cursor = (ts_val.isoformat(), str(row.pk))
            if handle_row(row):
                actions += 1
                if actions >= max_actions:
                    hit_action_cap = True
                    break
        if hit_action_cap:
            break
        if len(page) < fetch:
            cursor = None
            break
    _save_recovery_cursor(cursor_key, cursor)
    return actions


def retry_lineage(outbox: dict) -> dict:
    return {
        "dead_turn_retry_origin_call_id": outbox.get("origin_call_id"),
        "dead_turn_retry_parent_call_id": outbox.get("parent_call_id"),
        "dead_turn_retry_attempt": outbox.get("attempt"),
    }


def _escalate_retry_outbox(call, outbox: dict, reason: str) -> None:
    from django_ergo.attention.service import AttentionInbox

    AttentionInbox.emit(
        subject_type="conversation_session",
        subject_id=str(call.session_id),
        scope=f"bot:{call.session.bot_name}" if call.session.bot_name else "",
        kind="exception",
        stage="blocking",
        urgency="high",
        title="Dead turn retry needs human attention",
        summary=reason,
        context={"escalation_stage": "needs_human", "call_id": str(call.pk), **retry_lineage(outbox)},
        idempotency_key=f"dead_turn:{call.pk}",
    )
    outbox["state"] = "escalated"
    outbox["error"] = reason


def dispatch_dead_turn_retry(call_id: str, *, reconcile: bool = False) -> bool:
    """Reserve durably, publish without row locks, then settle the reservation.

    A crash around broker acknowledgement can repeat a delivery. Persisted
    lineage and the consumer's session lock allow at most one retry turn.
    """
    if not apps.is_installed("django_ergo.attention"):
        return False

    from django.db import transaction
    from django.utils import timezone
    from django.utils.dateparse import parse_datetime
    from django_ergo.conversation.models import StructuredCall

    publish = False
    with transaction.atomic():
        call = (
            StructuredCall.objects.select_for_update(of=("self",)).select_related("session").filter(pk=call_id).first()
        )
        if call is None:
            return False
        outbox = dict((call.metadata or {}).get("dead_turn_retry_outbox") or {})
        if outbox.get("state") not in {"pending", "dispatching", "enqueued", "running"}:
            return False
        child_exists = StructuredCall.objects.filter(
            session_id=call.session_id,
            metadata__dead_turn_retry_origin_call_id=outbox.get("origin_call_id"),
            metadata__dead_turn_retry_parent_call_id=str(call.pk),
        ).exists()
        if child_exists:
            outbox["state"] = "consumed"
        elif call.session.status == "completed":
            outbox["state"] = "cancelled"
        elif turn_running(call.session_id):
            return False
        else:
            dispatched_at = parse_datetime(outbox.get("dispatched_at") or "")
            if (
                outbox.get("state") in {"dispatching", "enqueued", "running"}
                and dispatched_at
                and (timezone.now() - dispatched_at < timezone.timedelta(minutes=2))
            ):
                return False
            dispatches = int(outbox.get("dispatch_attempts") or 0)
            if int(outbox.get("attempt") or 0) != 1 or dispatches >= 2:
                _escalate_retry_outbox(
                    call, outbox, "Dead-turn retry dispatch budget exhausted; reconcile before continuing."
                )
            else:
                outbox["state"] = "dispatching"
                outbox["dispatch_attempts"] = dispatches + 1
                outbox["dispatched_at"] = timezone.now().isoformat()
                publish = True
        call.metadata = {**(call.metadata or {}), "dead_turn_retry_outbox": outbox}
        call.save(update_fields=["metadata", "updated_at"])
    if not publish:
        return True

    error = ""
    try:
        _dispatch(
            run_turn,
            outbox["session_id"],
            outbox["prompt"],
            kwargs={"dead_turn_retry": retry_lineage(outbox)},
            defer_on_commit=False,
        )
    except Exception as exc:
        logger.exception("Dead-turn retry dispatch failed for %s", call.pk)
        error = f"{type(exc).__name__}: {exc}"[:1000]

    with transaction.atomic():
        call = StructuredCall.objects.select_for_update().get(pk=call_id)
        current = dict((call.metadata or {}).get("dead_turn_retry_outbox") or {})
        # An eager/fast consumer or another recovery may have advanced the row.
        if current.get("state") != "dispatching" or current.get("dispatched_at") != outbox["dispatched_at"]:
            return True
        if error:
            current["state"] = "pending"
            current["error"] = error
            if reconcile:
                _escalate_retry_outbox(call, current, error)
        else:
            current["state"] = "enqueued"
            current["dispatched_at"] = timezone.now().isoformat()
            current.pop("error", None)
        call.metadata = {**(call.metadata or {}), "dead_turn_retry_outbox": current}
        call.save(update_fields=["metadata", "updated_at"])
    return True


def reconcile_attention_continuations() -> None:
    if not apps.is_installed("django_ergo.attention"):
        return None

    from django.db import transaction
    from django_ergo.conversation.models import StructuredCall

    calls = StructuredCall.objects.filter(
        status="awaiting_approval",
        metadata__attention_continuation__state__in=["pending", "enqueued"],
    ).exclude(session__status="completed")

    seen = set()

    def resume(call):
        if call.pk in seen or turn_running(call.session_id):
            return False
        seen.add(call.pk)
        transaction.on_commit(lambda call_id=str(call.pk): continue_attention(call_id))
        return True

    _scan_with_cursor(
        calls,
        cursor_key="ergonaut:recover_dead_turns:attention_cursor",
        ts_field="updated_at",
        handle_row=resume,
    )


def reconcile_dead_turn_retries() -> int:
    if not apps.is_installed("django_ergo.attention"):
        return 0

    from django_ergo.conversation.models import StructuredCall

    calls = StructuredCall.objects.filter(
        status="failed", metadata__dead_turn_retry_outbox__state__in=["pending", "dispatching", "enqueued", "running"]
    )
    return _scan_with_cursor(
        calls,
        cursor_key="ergonaut:recover_dead_turns:retry_outbox_cursor",
        ts_field="updated_at",
        handle_row=lambda call: dispatch_dead_turn_retry(str(call.pk), reconcile=True),
    )


def fail_dead_calls(
    calls,
    *,
    cursor_key: str = "ergonaut:recover_dead_turns:dead_calls_cursor",
    allow_auto_retry: bool = True,
) -> int:
    """Fail the given in-progress calls whose session holds no turn lock; needs Redis.

    Verifies call/envelope integrity under ``select_for_update`` inside a
    transaction before any write or enqueue so forged or tampered service
    envelopes are never mutated, and fairly paginates past skipped/forged rows.
    When ``allow_auto_retry`` is True and ``django_ergo.attention`` is
    installed, evaluates the 4-stage escalation policy for non-delegated user
    turns (fail-closed Stage-1 auto-retry only when positively verified read-only)."""
    from django.apps import apps
    from django.db import transaction
    from django.utils import timezone
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import SessionMessage, StructuredCall

    from ergonaut.apps.bots.local_runner import is_local_runtime

    if redis_client() is None and not is_local_runtime():
        return 0

    def _handle_dead_call(call) -> bool:
        if turn_running(call.session_id):
            return False
        enqueue_recovery = False
        failed = False
        with transaction.atomic():
            locked = (
                StructuredCall.objects.select_for_update(of=("self",))
                .select_related("session")
                .filter(id=call.id, status="in_progress")
                .first()
            )
            if locked is None:
                return False
            integrity_ok, _service_row = verify_call_service_envelope(None, locked, lock_row=True)
            if not integrity_ok:
                return False
            journal = (locked.metadata or {}).get("delegate_approval_recovery") or {}
            if locked.engine_type == "antigravity" and journal.get("phase") in {"approval_claimed", "result_persisted"}:
                from django_ergo.bots.admission_drain import is_draining

                if is_draining():
                    return False
                enqueue_recovery = True
            else:
                error = DEAD_TURN_ERROR
                if locked.engine_type == "antigravity" and journal.get("phase") == "delegate_started":
                    error = DEAD_DELEGATE_CONTINUATION_ERROR
                locked.status = "failed"
                locked.error = error
                locked.updated_at = timezone.now()
                update_fields = ["status", "error", "updated_at"]
                meta = locked.metadata or {}
                if (
                    allow_auto_retry
                    and apps.is_installed("django_ergo.attention")
                    and not meta.get("thread_message")
                    and not meta.get("service_actor")
                    and not meta.get("recurring_wake")
                ):
                    from django_ergo.attention.escalation import EscalationStage

                    from ergonaut.apps.bots.attention import evaluate_dead_turn_escalation

                    escalation = evaluate_dead_turn_escalation(locked, error_text=error)
                    if escalation.decision.stage == EscalationStage.AUTO_RETRY:
                        locked.metadata = {
                            **meta,
                            "dismissed": True,
                            "dead_turn_auto_retried": True,
                            "dead_turn_retry_attempt": escalation.decision.next_attempt,
                        }
                        update_fields.append("metadata")
                        user_msg_persisted = (
                            locked.first_sequence is not None
                            and SessionMessage.objects.filter(
                                session_id=locked.session_id,
                                sequence=locked.first_sequence,
                                role="user",
                            ).exists()
                        )
                        prompt = (
                            "[Auto-retry] Your previous turn stopped unexpectedly before finishing "
                            "(no side-effecting tools ran). Continue and complete the request without "
                            "repeating completed steps."
                            if user_msg_persisted
                            else (locked.request or "[Auto-retry] Continue the previous turn.")
                        )
                        locked.metadata["dead_turn_retry_outbox"] = {
                            "state": "pending",
                            "session_id": str(locked.session_id),
                            "prompt": prompt,
                            "attempt": escalation.decision.next_attempt,
                            "origin_call_id": meta.get("dead_turn_retry_origin_call_id") or str(locked.pk),
                            "parent_call_id": str(locked.pk),
                            "created_at": timezone.now().isoformat(),
                            "dispatch_attempts": 0,
                        }
                        transaction.on_commit(lambda call_id=str(locked.pk): dispatch_dead_turn_retry(call_id))
                locked.save(update_fields=update_fields)
                failed = True
        if enqueue_recovery:
            _dispatch(recover_delegate_approval, str(call.session_id), str(call.pk))
            return True
        if failed:
            notify(call.session_id)
            queue_waiting(call.session_id)
            return True
        return False

    return _scan_with_cursor(
        calls.only("id", "session_id", "metadata", "engine_type", "updated_at"),
        cursor_key=cursor_key,
        ts_field="updated_at",
        handle_row=_handle_dead_call,
    )


@shared_task(
    name="ergonaut.recover_delegate_approval",
    ignore_result=True,
    bind=True,
    max_retries=None,
    time_limit=TURN_TIME_LIMIT_SECONDS,
)
def recover_delegate_approval(self, session_id: str, call_id: str) -> None:
    """Recover a durable approval under the same admission and turn lock as live turns."""
    from django_ergo.bots.admission_drain import execution
    from django_ergo.bots.policy_review import envelope_from_metadata, envelope_refusal
    from django_ergo.bots.runtime import (
        delegate_refusal_needs_settlement,
        refuse_delegate_recovery,
        service_refusal_needs_settlement,
        settle_failed_service_call,
    )
    from django_ergo.bots.service_intake import settle_call, verify_call_service_envelope
    from django_ergo.conversation.models import ConversationSession, StructuredCall

    with execution(scope=str(session_id)) as admitted:
        if not admitted:
            raise self.retry(countdown=3)
        with session_lock(session_id, wait=False) as locked:
            if not locked:
                raise self.retry(countdown=3)
            session = ConversationSession.objects.select_related("user").get(pk=session_id)
            call = StructuredCall.objects.filter(pk=call_id, session=session).first()
            if call is None:
                return
            bot = loaded_bot(session)
            integrity_ok, service_row = verify_call_service_envelope(bot, call)
            if not integrity_ok:
                return
            resume_turn = envelope_from_metadata(call.metadata)
            if call.status == "failed":
                if call.engine_type == "antigravity":
                    if delegate_refusal_needs_settlement(call, bot=bot):
                        refused = refuse_delegate_recovery(
                            bot,
                            call,
                            resume_turn,
                            call.error or "Delegated approval refused.",
                        )
                        if (
                            refused
                            and service_row is not None
                            and getattr(bot, "name", None) == service_row.bot_name
                            and str(call.session_id) == str(service_row.session_id)
                        ):
                            settle_call(bot, call)
                        notify(session_id)
                        queue_waiting(session_id)
                elif service_row is not None and service_refusal_needs_settlement(call, bot=bot):
                    if settle_failed_service_call(bot, call):
                        notify(session_id)
                        queue_waiting(session_id)
                return
            if call.status != "in_progress":
                return
            refusal = envelope_refusal(resume_turn, bot)
            if not refusal and resume_turn:
                refusal = "Delegated approval recovery does not accept Telegram or external-service envelopes."
            if refusal:
                refused = refuse_delegate_recovery(bot, call, resume_turn, refusal)
                if (
                    refused
                    and service_row is not None
                    and getattr(bot, "name", None) == service_row.bot_name
                    and str(call.session_id) == str(service_row.session_id)
                ):
                    settle_call(bot, call)
                notify(session_id)
                queue_waiting(session_id)
                return
            decisions = ((call.metadata or {}).get("delegate_approval_recovery") or {}).get("decisions") or {}
            if isinstance(decisions, dict) and any(value is True for value in decisions.values()):
                from ergonaut.api.bots import require_admin_for_risky_tools

                try:
                    require_admin_for_risky_tools(bot, session.user)
                except Exception:  # noqa: BLE001 — changed or unknown authority fails closed
                    refuse_delegate_recovery(
                        bot,
                        call,
                        resume_turn,
                        "Approval authority changed before recovery; the action was not retried.",
                    )
                    notify(session_id)
                    queue_waiting(session_id)
                    return
            control = InboxControl(session)
            try:
                async_to_sync(bot.recover_delegate_approval)(session, call, control=control)
            finally:
                remove_persisted_uploads(session, control.uploads)
                notify(session_id)
    queue_waiting(session_id)


def recover_dead_deliveries(session_id=None) -> int:
    """Settle deliveries orphaned by dead-turn recovery, including older orphans.

    Only the message's latest attempt may fail it. Take the recipient's turn lock
    and recheck after acquiring it, so a retry, approval resume or new turn cannot
    race recovery. Queued messages and messages with no recorded turn stay alone.
    """
    from django.db.models import CharField, OuterRef, Subquery
    from django.db.models.fields.json import KT
    from django.db.models.functions import Cast
    from django_ergo.bots import messaging
    from django_ergo.conversation.models import StructuredCall, ThreadMessage

    from ergonaut.apps.bots.local_runner import is_local_runtime

    if redis_client() is None and not is_local_runtime():
        return 0
    latest = (
        StructuredCall.objects.annotate(message_id=KT("metadata__thread_message"))
        .filter(
            session_id=OuterRef("recipient_session_id"),
            kind="chat_reply",
            message_id=Cast(OuterRef("pk"), output_field=CharField()),
        )
        .order_by("-created_at", "-id")
    )
    orphans = ThreadMessage.objects.filter(status__in=["delivered", "waiting"])
    if session_id is not None:
        orphans = orphans.filter(recipient_session_id=session_id)
    orphans = orphans.annotate(
        last_status=Subquery(latest.values("status")[:1]),
        last_error=Subquery(latest.values("error")[:1]),
    ).filter(last_status="failed", last_error__in=[DEAD_TURN_ERROR, DEAD_DELEGATE_CONTINUATION_ERROR])
    recovered = 0
    from django_ergo.bots import service_intake

    for message in orphans.select_related("recipient_session", "sender_session")[:100]:
        if isinstance(message.metadata, dict):
            if service_intake._envelope_integrity_error(message.metadata):  # noqa: SLF001
                continue
            if (
                "service_actor" in message.metadata
                and service_intake.verified_envelope_request(message.metadata) is None
            ):
                continue
        with session_lock(str(message.recipient_session_id), wait=False) as locked:
            if not locked or not orphans.filter(pk=message.pk).exists():
                continue
            messaging.fail(message, DEAD_TURN_ERROR)
            recovered += 1
            notify(message.recipient_session_id)
    return recovered


@shared_task(name="ergonaut.recover_dead_turns", ignore_result=True)
def recover_dead_turns() -> int:
    """Fail in-progress calls whose turn died, so their chats stop showing busy and
    queued messages go out. Beat runs this; it needs Redis, where every turn's lock
    lives (and expires a minute after its holder dies)."""
    from django.utils import timezone
    from django_ergo.bots.admission_drain import execution
    from django_ergo.conversation.models import StructuredCall

    from ergonaut.apps.bots.local_runner import is_local_runtime

    with execution() as admitted:
        if not admitted:
            return 0
        from django_ergo.bots.admission_drain import is_draining
        from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY

        old = timezone.now() - timezone.timedelta(minutes=DEAD_TURN_MINUTES)
        can_reconcile = (redis_client() is not None or is_local_runtime()) and not is_draining()
        if can_reconcile:
            reconcile_attention_continuations()
        recovered = reconcile_dead_turn_retries() if can_reconcile else 0
        recovered += fail_dead_calls(
            StructuredCall.objects.filter(status="in_progress", updated_at__lt=old, session__isnull=False)
        )
        if (redis_client() is not None or is_local_runtime()) and not is_draining():
            from django.db.models import CharField, Exists, OuterRef, Q
            from django.db.models.fields.json import KT
            from django.db.models.functions import Cast
            from django_ergo.bots import service_intake
            from django_ergo.bots.runtime import (
                delegate_refusal_needs_settlement,
                service_refusal_needs_settlement,
            )
            from django_ergo.bots.service_intake import verify_call_service_envelope
            from django_ergo.conversation.models import ExternalServiceRequest

            enqueued_calls: set[str] = set()
            # Never trust bare SQL existence of NoticeDeliveryReceipt or unsealed
            # delegate_refusal_settlement="settled" metadata to suppress beat
            # discovery: scan policy_refused delegated (#454/#457) and service
            # follow-up calls via fair cursor pagination and cryptographically
            # verify every receipt and binding in Python.
            unsettled_policy_refused_qs = StructuredCall.objects.filter(
                Q(engine_type="antigravity") | Q(metadata__has_key="service_actor"),
                status="failed",
                error_category=POLICY_REFUSED_CATEGORY,
                session__isnull=False,
            ).select_related("session")

            def _handle_delegated(call) -> bool:
                if str(call.pk) in enqueued_calls or turn_running(call.session_id):
                    return False
                bot = None
                try:
                    bot = loaded_bot(call.session)
                except Exception:  # noqa: BLE001
                    bot = None
                integrity_ok, srow = verify_call_service_envelope(bot, call)
                if not integrity_ok:
                    return False
                if call.engine_type == "antigravity":
                    settlement = (call.metadata or {}).get("delegate_refusal_settlement")
                    if isinstance(settlement, dict) and settlement.get("state") == "pending":
                        needs = True
                    else:
                        needs = delegate_refusal_needs_settlement(call, bot=bot)
                else:
                    needs = srow is not None and service_refusal_needs_settlement(call, bot=bot)
                if needs:
                    enqueued_calls.add(str(call.pk))
                    _dispatch(recover_delegate_approval, str(call.session_id), str(call.pk))
                    return True
                return False

            recovered += _scan_with_cursor(
                unsettled_policy_refused_qs,
                cursor_key="ergonaut:recover_dead_turns:delegated_cursor",
                ts_field="created_at",
                handle_row=_handle_delegated,
            )

            # Discover verified pre-failed policy_refused service orphans
            # (delegated, non-delegated, same-session, and cross-session) in SQL
            # so active awaiting_approval requests never starve discovery, and
            # fairly paginate past forged rows without ever mutating them.
            matching_failed_call = StructuredCall.objects.annotate(
                _service_req=KT("metadata__service_actor__handoff__service_request")
            ).filter(
                status="failed",
                error_category=POLICY_REFUSED_CATEGORY,
                _service_req=Cast(OuterRef("pk"), output_field=CharField()),
            )
            unsettled_service_qs = (
                ExternalServiceRequest.objects.filter(
                    Q(status__in=("admitted", "running", "awaiting_approval"))
                    | Q(
                        status="refused",
                        outbox_target__channel="telegram",
                        outbox_state="",
                    ),
                    session__isnull=False,
                )
                .filter(
                    Q(call__status="failed", call__error_category=POLICY_REFUSED_CATEGORY)
                    | Exists(matching_failed_call)
                )
                .select_related("session", "call")
            )

            def _handle_service_row(srow) -> bool:
                if srow.session_id is None:
                    return False
                if not service_intake._row_integrity_ok(srow):  # noqa: SLF001
                    return False
                scall = service_intake._find_call(srow)  # noqa: SLF001
                if scall is None or scall.status != "failed" or scall.error_category != POLICY_REFUSED_CATEGORY:
                    scall = None
                    for cand in (
                        StructuredCall.objects.filter(
                            status="failed",
                            error_category=POLICY_REFUSED_CATEGORY,
                            metadata__service_actor__handoff__service_request=str(srow.pk),
                            session__isnull=False,
                        )
                        .select_related("session")
                        .order_by("-created_at")[:5]
                    ):
                        ok, matched_row = verify_call_service_envelope(None, cand)
                        if ok and matched_row is not None and matched_row.pk == srow.pk:
                            scall = cand
                            break
                if (
                    scall is None
                    or scall.session_id is None
                    or str(scall.pk) in enqueued_calls
                    or turn_running(scall.session_id)
                    or scall.status != "failed"
                    or scall.error_category != POLICY_REFUSED_CATEGORY
                ):
                    return False
                integrity_ok, _ = verify_call_service_envelope(None, scall)
                if not integrity_ok:
                    return False
                enqueued_calls.add(str(scall.pk))
                _dispatch(recover_delegate_approval, str(scall.session_id), str(scall.pk))
                return True

            recovered += _scan_with_cursor(
                unsettled_service_qs,
                cursor_key="ergonaut:recover_dead_turns:service_cursor",
                ts_field="received_at",
                handle_row=_handle_service_row,
            )
        recover_dead_deliveries()
        return recovered


def recover_stopped_session(session_id) -> int:
    """Stop pressed with no turn running: fail the session's dead calls now, instead of
    leaving the chat on "Stopping" until recover_dead_turns gets to them."""
    from django.utils import timezone
    from django_ergo.conversation.models import StructuredCall

    old = timezone.now() - timezone.timedelta(seconds=STOPPED_DEAD_SECONDS)
    recovered = fail_dead_calls(
        StructuredCall.objects.filter(status="in_progress", updated_at__lt=old, session_id=session_id),
        cursor_key=f"ergonaut:recover_stopped:{session_id}",
        allow_auto_retry=False,
    )
    recover_dead_deliveries(session_id)
    return recovered


@shared_task(name="ergonaut.cleanup_analysis", ignore_result=True)
def cleanup_analysis():
    """Daily app receipt reconciliation; the command enforces the off switch."""
    from django.core.management import call_command

    call_command("cleanup_analysis")


# -- External service intake (PR #457) and the Studio render bridge --------------


def _run_service_request_now(request_pk: str) -> str:
    """Run one admitted service request's restricted turn, then refresh its bridge job."""
    from django_ergo.bots import service_intake, webhooks

    from ergonaut.studio_bridge import recovery

    registry = webhooks.get_registry()
    status = service_intake.run_service_request(request_pk, registry=registry)
    try:
        recovery.sync_for_service_request(request_pk, registry=registry)
    except Exception:
        logger.exception("Refreshing the bridge job for service request %s failed", request_pk)
    return status


@shared_task(name="ergonaut.run_service_request", ignore_result=True, bind=True, max_retries=None)
def run_service_request(self, request_pk: str) -> str:
    """SERVICE_REQUEST_RUNNER's task: one admitted request, one real restricted turn.

    The intake claims the row (admitted -> running) under a lock, so a duplicate
    delivery, a sweep re-dispatch or a retry never runs a request twice; a
    request that started a turn is never re-run (the sweep settles it).
    """
    from django_ergo.bots.admission_drain import execution

    with execution() as admitted:
        if not admitted:
            if getattr(self.request, "is_eager", False):
                return ""
            raise self.retry(countdown=5)
        return _run_service_request_now(request_pk)


def queue_service_request(request_pk: str) -> None:
    """SERVICE_REQUEST_RUNNER: a worker runs the turn. Without a broker, a background
    thread does, since admission dispatches from the receiver's request."""
    from django.conf import settings

    from ergonaut.apps.bots.local_runner import is_local_runtime

    if not is_local_runtime() and getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
        start_daemon(_run_service_request_now, str(request_pk))
        return
    _dispatch(run_service_request, str(request_pk))


@shared_task(name="ergonaut.sweep_service_requests", ignore_result=True)
def sweep_service_requests() -> int:
    """Recover service requests and Studio bridge jobs (beat runs this).

    Re-dispatches admitted requests whose task was lost, settles open ones whose
    turn ended without the hook (a dead worker, a refused resume), never re-runs
    one that started a turn, then refreshes open bridge jobs from the outbox and
    the queue. Bounded per run; respects admission drain.
    """
    from django_ergo.bots import service_intake, webhooks
    from django_ergo.bots.admission_drain import execution

    from ergonaut.studio_bridge import recovery

    with execution() as admitted:
        if not admitted:
            return 0
        registry = webhooks.get_registry()
        handled = 0
        for entry in list(registry) if registry is not None else []:
            bot = registry.get(entry) if isinstance(entry, str) else entry
            if bot is None or bot.plugin(service_intake.PLUGIN_NAME) is None:
                continue
            try:
                handled += service_intake.sweep_service_requests(bot.name)
            except Exception:
                logger.exception("Sweeping service requests for %s failed", bot.name)
        try:
            handled += recovery.sweep_bridge_jobs(registry=registry)
        except Exception:
            logger.exception("Sweeping Studio bridge jobs failed")
        return handled
