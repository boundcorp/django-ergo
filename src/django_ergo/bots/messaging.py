"""Thread-to-thread messages between bot sessions.

A bot session sends a message to a root chat or thread (its own bot's or
another bot's) with ``send``. The recipient answers it in a turn of its own;
when that turn finishes, its reply goes back to the sender's session as a new
message, which starts a turn there. Sending returns at once, like Codex's
thread-to-thread delegation.

- A message with no sender session came from a person or an automated event:
  its structured author identifies which; nothing is routed back.
- A reply is never answered back, so two bots can't ping-pong; a report or
  notification (``metadata["report"]``, see ``bots.orchestrator``) gets no reply; ``depth``
  caps chains of delegation (A asks B, which asks C...) at ``MAX_DEPTH``.
- A recipient that is mid-turn or waiting for approval keeps the message
  queued until it is free. A busy recipient never makes a send fail: the queue
  goes out in the order it was sent, one turn per message, so a later message
  never overtakes an earlier one. Queued messages stay ``queued`` (and
  cancellable) until their turn starts, and are dispatched again whenever the
  recipient's turn ends, however it ends.
- A turn that stops for approval leaves the message ``waiting``; the reply
  goes back once the user decides and the turn finishes.

``reply_mode="record"`` stores an attributed history message immediately,
without delivery or a model turn; it never returns a reply.

Delivery runs through ``DJANGO_ERGO["THREAD_MESSAGE_RUNNER"]`` (Ergonaut
queues a Celery task), or a background thread by default.
"""

from __future__ import annotations

import logging
import threading
import weakref
from contextvars import ContextVar
from datetime import timedelta
from typing import TYPE_CHECKING

from asgiref.sync import async_to_sync
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from django_ergo.bots import archival
from django_ergo.bots import routing_denials
from django_ergo.bots import wakes
from django_ergo.bots.admission_drain import execution
from django_ergo.bots.room_replies import KEPT_IN_THREAD
from django_ergo.bots.room_replies import is_group_target
from django_ergo.conversation.budget import ERROR_CATEGORY as BUDGET_ERROR_CATEGORY
from django_ergo.conversation.budget import NOT_RUN_PREFIX
from django_ergo.conversation.budget import forbid
from django_ergo.conversation.budget import from_metadata as budget_of
from django_ergo.conversation.engine import automatic_request_retries
from django_ergo.conversation.identity import attributed_text
from django_ergo.conversation.identity import bot_identity
from django_ergo.conversation.identity import session_label
from django_ergo.conversation.identity import session_origin
from django_ergo.conversation.identity import system_identity
from django_ergo.conversation.identity import thread_message_identity
from django_ergo.conversation.inference_policy import PolicyError
from django_ergo.conversation.lifecycle import record_event
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import ThreadMessageStatus
from django_ergo.daemon import start_daemon
from django_ergo.settings import api_settings

# Set only by the approved snapshot exporter, for one exact delivery.
private_export_delivery = ContextVar("private_export_delivery", default=None)

if TYPE_CHECKING:
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.runtime import TurnResult

logger = logging.getLogger(__name__)

MAX_DEPTH = 6
# Bots loaded in this process, by name: the last place deliver() looks.
KNOWN_BOTS: weakref.WeakValueDictionary[str, Bot] = weakref.WeakValueDictionary()
# A turn still marked in progress after this long is treated as dead.
STALE_TURN_SECONDS = 30 * 60
_session_locks: dict[str, threading.Lock] = {}
SNIPPET = 120


def label(session: ConversationSession) -> str:
    return session_label(session)


def snippet(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= SNIPPET else text[: SNIPPET - 1] + "…"


def turn_text(message: ThreadMessage) -> str:
    """Model context with structured attribution; stored bodies stay untouched."""
    author, provenance = thread_message_identity(message)
    text = attributed_text(message.text, author, provenance)
    return text if provenance else text + files_note(message)


def shared_file(row) -> dict:
    """A file shared with a thread message, as stored in its metadata."""
    return {
        "id": str(row.id),
        "filename": row.filename,
        "media_type": row.media_type,
        "size": row.size,
        "session": str(row.session_id),
    }


def private_source(session, registry=None) -> bool:
    if session is None:
        return False
    if registry is not None and registry.is_private(session.bot_name):
        return True
    bot = KNOWN_BOTS.get(session.bot_name)
    return bool(bot and bot.definition.private)


def require_export(sender, recipient_bot, registry=None) -> None:
    if sender.bot_name != recipient_bot and private_source(sender, registry):
        msg = "Private outward messages require ergo_private_export with user approval."
        raise routing_denials.mark(ValueError(msg), "privacy_denied")


def _bot_named(name: str, registry=None):
    if registry is not None and name in registry:
        return registry.get(name)
    return KNOWN_BOTS.get(name)


def origin_names(sender, registry=None) -> list[str]:
    """Privacy policies (``bots.pools``) a message from ``sender`` carries: the
    sender bot's own, its chat's recorded origin and the turn it runs in."""
    from django_ergo.bots import pools

    names = list(pools.current_origin())
    if sender is not None:
        names += pools.session_origin(sender)
        bot = _bot_named(sender.bot_name, registry)
        if bot is not None:
            names += pools.bot_policy_names(bot)
    return list(dict.fromkeys(names))


def _check_privacy(sender, recipient, metadata, registry, *, approved: bool) -> None:
    """A privacy-restricted origin's work stays with bots its policy approves;
    the message carries the origin so the recipient's turn is restricted too.
    A user-approved private export is the one way out (it carries no origin)."""
    from django_ergo.bots import pools

    names = origin_names(sender, registry)
    if not names or approved:
        return
    bot = _bot_named(recipient.bot_name, registry)
    if bot is None:
        msg = f"Privacy policy {', '.join(names)}: {recipient.bot_name!r} isn't loaded"
        raise routing_denials.mark(
            PolicyError(msg), "privacy_denied", target_session=recipient
        )
    privacy = pools.privacy_for(bot, None, names)
    try:
        pools.check_delegation(pools.lineage(bot), privacy, what=f"bot {bot.name!r}")
    except PolicyError as exc:
        routing_denials.mark(exc, "privacy_denied", target_session=recipient)
        raise
    own = set(pools.bot_policy_names(bot))
    carried = [n for n in names if n not in own]
    if carried:
        metadata[pools.ORIGIN_KEY] = carried


def _check_delivery(sender, recipient, text, metadata, registry) -> bool:
    """One policy for send, forward, replies, and attachment provenance.
    Returns whether this is a user-approved private export."""
    from django_ergo.conversation.models import ConversationAttachment

    files = (metadata or {}).get("attachments") or []
    permit = private_export_delivery.get()
    approved = permit == (
        str(sender.pk) if sender else "",
        str(recipient.pk),
        text,
        tuple(str(f.get("id")) for f in files),
    )
    if sender is not None and not approved:
        require_export(sender, recipient.bot_name, registry)
    for item in files:
        row = (
            ConversationAttachment.objects.select_related("session")
            .filter(pk=item.get("id"))
            .first()
        )
        if row is None or row.session.user_id != recipient.user_id:
            msg = "Invalid shared file"
            raise ValueError(msg)
        if row.private_export_id:
            if not approved or row.session_id != recipient.pk:
                msg = "Private export snapshots cannot be forwarded."
                raise ValueError(msg)
        elif row.session.bot_name != recipient.bot_name and private_source(
            row.session, registry
        ):
            msg = "Private source files cannot be shared; export a snapshot."
            raise ValueError(msg)
    return approved


def shared_with(session: ConversationSession, file_id: str) -> bool:
    """Whether a thread message to ``session`` shared the file ``file_id``."""
    shares = ThreadMessage.objects.filter(
        recipient_session=session, metadata__has_key="attachments"
    ).values_list("metadata", flat=True)
    return any(
        isinstance(item, dict) and str(item.get("id")) == file_id
        for metadata in shares
        for item in ((metadata or {}).get("attachments") or [])
    )


def not_shared_error(ref: str) -> ValueError:
    return ValueError(
        f"No file {ref!r} in this chat, and none with that id was shared with it. "
        "Ask the chat that has it to share it here (ergo_thread_send with "
        "attachments=[its id]); a file id quoted in a message's text isn't a share."
    )


def find_shareable_file(session: ConversationSession, ref: str):
    """A file this chat may share on: its own (by id or filename), or one
    shared with it by id (the file stays in its origin chat)."""
    import uuid

    from django_ergo.conversation.attachments import find_session_file
    from django_ergo.conversation.models import ConversationAttachment

    try:
        row = find_session_file(session, ref)
    except ValueError as not_found:
        try:
            file_id = str(uuid.UUID(str(ref).strip()))
        except ValueError:
            raise not_found from None
    else:
        if row.private_export_id:
            msg = "Private export snapshots cannot be forwarded."
            raise ValueError(msg)
        return row
    row = ConversationAttachment.objects.filter(
        id=file_id, session__user_id=session.user_id
    ).first()
    if (
        row is None
        or row.private_export_id
        or (row.session.bot_name != session.bot_name and private_source(row.session))
        or not shared_with(session, file_id)
    ):
        raise not_shared_error(ref)
    return row


def files_note(message: ThreadMessage) -> str:
    """The files shared with a message, for the recipient to open."""
    files = (message.metadata or {}).get("attachments") or []
    if not files:
        return ""
    lines = []
    for f in files:
        # A link the bot saved (text/uri-list) has no stored size.
        size = f", {f['size']:,} bytes" if f.get("size") is not None else ""
        lines.append(f"- {f['filename']} ({f['media_type']}{size}), id {f['id']}")
    return (
        f"\n\n[Files shared with this message (they stay in thread {files[0]['session']}). "
        "Look at images and PDFs with ergo_attachments_look and read text with "
        "ergo_attachments_read, by id:]\n" + "\n".join(lines)
    )


def _record_handoff(
    stage: str, message: ThreadMessage, *, turn_id="", occurred_at=None
):
    """Record identifiers only; message text and metadata are never event data."""
    metadata = message.metadata if isinstance(message.metadata, dict) else {}
    record_event(
        stage,
        key=f"{stage}:{message.pk}",
        occurred_at=occurred_at,
        task_id=str(message.pk),
        message_id=str(message.pk),
        thread_id=str(message.recipient_session_id),
        related_thread_id=str(message.sender_session_id or ""),
        related_task_id=str(message.in_reply_to_id or ""),
        turn_id=str(turn_id or ""),
        worker_id=str(metadata.get("worker") or "")
        if metadata.get("worker_finished")
        else "",
        category="handoff",
    )


def _record_dispatched(message_id: str) -> None:
    if not api_settings.LIFECYCLE_EVENTS_ENABLED:
        return
    # A dispatch can race the claim; its acceptance is evidence regardless of
    # which status the row has reached by the time it is read here.
    try:
        with transaction.atomic():
            message = ThreadMessage.objects.filter(pk=message_id).first()
            if message is not None:
                _record_handoff("dispatched", message)
    except Exception:  # noqa: BLE001 - instrumentation is best-effort
        logger.debug("Could not record thread message dispatch")


# -- sending -----------------------------------------------------------------


def _is_unrestricted_room_send(
    sender: ConversationSession,
    recipient: ConversationSession | None,
    in_reply_to: ThreadMessage | None,
    *,
    sender_bot=None,
    registry: BotRegistry | None = None,
) -> bool:
    """Whether a ``telegram_room`` sender without an envelope is unrestricted.

    True only for a verified authenticated owner turn on ``sender`` (an active
    ``IN_PROGRESS`` ``StructuredCall`` carrying ``OWNER_AUTHENTICATED_BY`` — an
    authenticated owner web-session or API-key turn — for the active superuser
    session owner, with no ``in_reply_to``) or an ``in_reply_to`` reply
    directed back to the exact verified internal non-room, non-private bot
    ``orig_sender`` whose message and full ancestry carry no external/untrusted
    or forwarded provenance.
    """
    from django_ergo.bots.policy_review import ENVELOPE_KEYS
    from django_ergo.bots.policy_review import OWNER_AUTHENTICATED_BY
    from django_ergo.bots.policy_review import current_envelope
    from django_ergo.bots.policy_review import is_verified_internal_bot_message_row
    from django_ergo.conversation.structured import current_call

    env = current_envelope.get()
    if isinstance(env, dict) and any(k in env for k in ENVELOPE_KEYS):
        return False
    if (
        recipient is None
        or getattr(recipient, "pk", None) is None
        or getattr(sender, "user_id", None) is None
        or recipient.user_id != sender.user_id
    ):
        return False
    call = current_call.get()
    if (
        in_reply_to is None
        and call is not None
        and getattr(call, "pk", None) is not None
        and call.session_id == getattr(sender, "pk", None)
        and call.status == StructuredCallStatus.IN_PROGRESS
    ):
        call_meta = call.metadata if isinstance(call.metadata, dict) else None
        author = call_meta.get("message_author") if call_meta is not None else None
        user = getattr(sender, "user", None)
        if (
            call_meta is not None
            and "thread_message" not in call_meta
            and "message_provenance" not in call_meta
            and not any(k in call_meta for k in ENVELOPE_KEYS)
            and isinstance(author, dict)
            and author.get("kind") == "django_user"
            and author.get("ref") == str(sender.user_id)
            and author.get("authenticated_by") in OWNER_AUTHENTICATED_BY
            and user is not None
            and getattr(user, "is_active", False)
            and getattr(user, "is_superuser", False)
        ):
            return True
    if in_reply_to is not None and in_reply_to.recipient_session_id == sender.pk:
        orig_sender = getattr(in_reply_to, "sender_session", None)
        if orig_sender is None or recipient.pk != orig_sender.pk:
            return False
        ok, _kind = is_verified_internal_bot_message_row(
            in_reply_to,
            sender,
            bot=sender_bot,
            registry=registry,
            allow_terminal_status=True,
        )
        return ok
    return False


def _attach_turn_envelope(  # noqa: PLR0913
    sender: ConversationSession | None,
    recipient: ConversationSession,
    metadata: dict,
    cause: ThreadMessage | None,
    in_reply_to: ThreadMessage | None,
    registry: BotRegistry | None,
    trusted_envelope: object,
) -> None:
    """Strip caller-supplied envelopes and attach runtime-verified provenance."""
    from django_ergo.bots import webhooks
    from django_ergo.bots.policy_review import ENVELOPE_KEYS
    from django_ergo.bots.policy_review import TrustedEnvelope
    from django_ergo.bots.policy_review import active_turn_envelope
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.policy_review import policy_for_bot
    from django_ergo.bots.policy_review import untrusted_envelope

    for env_key in ENVELOPE_KEYS:
        metadata.pop(env_key, None)
    trusted_env: dict = {}
    if trusted_envelope is not None:
        if not isinstance(trusted_envelope, TrustedEnvelope):
            msg = "_trusted_envelope must be a verified TrustedEnvelope instance"
            raise TypeError(msg)
        trusted_env = trusted_envelope.verified_dict(recipient)
    cause_env = envelope_from_metadata(cause.metadata if cause else None)
    active_env = active_turn_envelope(sender) if sender is not None else {}
    combined_env = {**trusted_env, **cause_env, **active_env}
    if (
        not combined_env
        and sender is not None
        and (sender.metadata or {}).get("telegram_room")
    ):
        resolved_registry = registry or webhooks.get_registry()
        sender_bot = _bot_named(sender.bot_name, resolved_registry)
        if sender_bot is None:
            combined_env = untrusted_envelope(
                "unloaded_room_sender", session_id=str(sender.pk)
            )
        elif policy_for_bot(sender_bot) is not None and not _is_unrestricted_room_send(
            sender,
            recipient,
            in_reply_to,
            sender_bot=sender_bot,
            registry=resolved_registry,
        ):
            combined_env = untrusted_envelope(
                "restricted_room_sender", session_id=str(sender.pk)
            )
    metadata.update(combined_env)


def send(  # noqa: C901, PLR0913 - provenance and inherited execution restrictions
    sender: ConversationSession | None,
    recipient: ConversationSession,
    text: str,
    *,
    in_reply_to: ThreadMessage | None = None,
    registry: BotRegistry | None = None,
    metadata: dict | None = None,
    depth: int = 0,
    intent: str = "",
    request_key: str = "",
    _trusted_envelope: object = None,
) -> ThreadMessage:
    """Queue a message, or store it without a turn for ``reply_mode=record``.

    ``depth``: the hops a message with no sender continues (a self-wake keeps
    the depth of the message its turn was answering)."""
    forbid("send a thread message")
    if intent not in ("", "followup", "new_work"):
        msg = "intent must be followup or new_work"
        raise ValueError(msg)
    if intent == "new_work":
        msg = "Use ergo_thread_send/forward with intent=new_work and request_key"
        raise ValueError(msg)
    metadata, handling, depth = prepare_send(
        sender,
        recipient,
        text,
        metadata,
        registry,
        in_reply_to=in_reply_to,
        depth=depth,
    )
    if intent:
        metadata["lifecycle_intent"] = intent
    metadata = dict(metadata or {})
    if metadata.get("reply_mode") == "record":
        metadata["report"] = True
    cause = in_reply_to or handling
    if cause:
        origin = (cause.metadata or {}).get("recurring_origin") or (
            cause.metadata or {}
        ).get("recurring_wake")
        if origin:
            # Restrictions follow requests and replies; this is not a recurring
            # occurrence and must not acquire quiet output or scheduler hooks.
            metadata["recurring_origin"] = origin
    _attach_turn_envelope(
        sender,
        recipient,
        metadata,
        cause,
        in_reply_to,
        registry,
        _trusted_envelope,
    )
    if (
        cause
        and (cause.metadata or {}).get("voice_execution_mode") == "normal_thread"
        and (sender is None or sender.user_id == recipient.user_id)
    ):
        for key in (
            "voice_session_id",
            "voice_event_id",
            "voice_execution_mode",
            "tool_execution_policy",
            "model_retry_policy",
        ):
            metadata.setdefault(key, cause.metadata[key])
        metadata["parent_thread_message"] = str(cause.pk)
    if sender is not None and not (
        metadata.get("message_provenance") or metadata.get("forwarded")
    ):
        kind = (
            "reply"
            if in_reply_to
            else "report"
            if metadata.get("report")
            else "message"
        )
        provenance = {
            "kind": kind,
            "origin": session_origin(sender, timezone.now()),
        }
        if in_reply_to:
            provenance["reply_to"] = str(in_reply_to.id)
        for key in ("note", "attachments"):
            if metadata.get(key):
                provenance[key] = metadata[key]
        metadata.setdefault("message_author", bot_identity(sender))
        metadata["message_provenance"] = provenance
    return _store_message(
        sender, recipient, text, in_reply_to, depth, metadata, registry, request_key
    )


def prepare_send(  # noqa: PLR0913
    sender, recipient, text, metadata, registry, *, in_reply_to=None, depth=0
):
    """The same gates before destination creation and before durable enqueue."""
    forbid("send a thread message")
    approved = _check_delivery(sender, recipient, text, metadata, registry)
    metadata = dict(metadata or {})
    _check_privacy(sender, recipient, metadata, registry, approved=approved)
    handling = (
        current_thread_message(sender)
        if sender is not None and in_reply_to is None
        else None
    )
    if in_reply_to is not None:
        depth = in_reply_to.depth
    elif sender is not None:
        # One more hop than the message this turn is answering (a request or a
        # reply), so a chain of sends that reacts to replies is capped too.
        depth = handling.depth + 1 if handling else 1
    if depth > MAX_DEPTH:
        msg = f"Too many hops of delegation ({depth}); answer with what you have."
        raise routing_denials.mark(
            ValueError(msg),
            "delegation_hop_limit",
            target_session=recipient,
            hop_count=depth,
        )
    return metadata, handling, depth


def completion_delivery(recipient, sender, in_reply_to, metadata):
    """Decide under the recipient row lock, shared with explicit resolution.

    Actionable events on active threads are never suppressed. On resolved threads,
    untyped bot reports/events become attributed records; requests need intent.
    """
    if sender is None:
        # Queued pre-provenance worker/schedule/PR events are system messages
        # too. Use the same identity adapter as history and model delivery.
        author, provenance = thread_message_identity(ThreadMessage(metadata=metadata))
        if provenance:
            metadata.setdefault("message_author", author)
            metadata.setdefault("message_provenance", provenance)
    if not archival.explicitly_resolved(recipient):
        return
    if metadata.get("reply_mode") == "record":
        return
    if metadata.get("lifecycle_intent") == "followup":
        archival.reopen(recipient)
        return
    event = (metadata.get("message_provenance") or {}).get("kind") == "event"
    if event and metadata.get("reply_mode") != "record" and metadata.get("worker"):
        from django.utils.dateparse import parse_datetime

        from django_ergo.conversation.models import Worker
        from django_ergo.conversation.models import WorkerStatus

        worker = Worker.objects.filter(pk=metadata["worker"], session=recipient).first()
        resolved_at = (recipient.metadata or {}).get("resolved_at") or (
            recipient.metadata or {}
        ).get("archived_at")
        cutoff = parse_datetime(resolved_at) if resolved_at else None
        if worker and (
            worker.status in (WorkerStatus.QUEUED, WorkerStatus.RUNNING)
            or (cutoff and worker.completed_at and worker.completed_at > cutoff)
        ):
            # A verified live worker or a result completed after resolution is
            # actionable (including legacy incorrectly closed running work).
            archival.reopen(recipient)
            return
    if (
        metadata.get("reply_mode") == "record"
        or in_reply_to
        or (not metadata.get("forwarded") and (metadata.get("report") or event))
    ):
        metadata["reply_mode"] = "record"
        metadata["report"] = True
        return
    if sender is None:
        # Authenticated direct user delivery (system events have provenance).
        archival.reopen(recipient)
        return
    msg = (
        "This thread is explicitly resolved. Use intent=followup only for a "
        "same-outcome correction, or intent=new_work with a stable request_key "
        "to create an owned top-level thread."
    )
    raise ValueError(msg)


def _record_message(message, recipient):
    from django_ergo.conversation.messages import add_message

    author, provenance = thread_message_identity(message)
    async_to_sync(add_message)(
        recipient,
        "user",
        [{"block_type": "text", "text": message.text}],
        author=author,
        provenance={
            **provenance,
            "delivery_mode": "record",
            "thread_message_id": str(message.pk),
        },
    )
    message.status = ThreadMessageStatus.ANSWERED
    message.save(update_fields=["status", "metadata", "updated_at"])
    _record_handoff("delivered", message)


def lock_delivery_sessions(sender, recipient, in_reply_to, metadata):
    """Lock both ends of a request in PK order, before either end is locked.

    Resolution inspects outgoing requests under the sender lock. Reports and
    replies don't await an answer, so need only the recipient lock, and remain
    legal after their sender resolves (including its final report).
    """
    request = sender is not None and not (
        in_reply_to or metadata.get("report") or metadata.get("reply_mode") == "record"
    )
    ids = {recipient.pk}
    if request:
        ids.add(sender.pk)
    locked = {
        row.pk: row
        for row in ConversationSession.objects.filter(pk__in=ids)
        .order_by("pk")
        .select_for_update(no_key=True)
    }
    if request and archival.explicitly_resolved(locked[sender.pk]):
        msg = (
            "This sender is explicitly resolved; reopen it before requesting more work."
        )
        raise ValueError(msg)
    return locked[recipient.pk]


@transaction.atomic
def _store_message(  # noqa: PLR0913
    sender, recipient, text, in_reply_to, depth, metadata, registry, request_key=""
):
    recipient = lock_delivery_sessions(sender, recipient, in_reply_to, metadata)
    completion_delivery(recipient, sender, in_reply_to, metadata)
    message = ThreadMessage.objects.create(
        request_key=request_key or None,
        sender_session=sender,
        recipient_session=recipient,
        in_reply_to=in_reply_to,
        text=text,
        depth=depth,
        metadata=metadata or {},
    )
    if metadata.get("reply_mode") == "record":
        # Persist immediately, including during a running turn; never enter the
        # delivery queue or acquire a model/turn lock.
        _record_message(message, recipient)
        ConversationSession.objects.filter(pk=recipient.pk).update(
            updated_at=message.created_at
        )
    else:
        _record_handoff("queued", message, occurred_at=message.created_at)
        transaction.on_commit(lambda: dispatch(str(message.id), registry))
    return message


def send_event(  # noqa: PLR0913
    recipient: ConversationSession,
    text: str,
    *,
    source: str,
    source_label: str,
    registry: BotRegistry | None = None,
    metadata: dict | None = None,
    depth: int = 0,
    _trusted_envelope: object = None,
) -> ThreadMessage:
    """Queue an automated notification and wake its recipient like any message."""
    metadata = {
        **(metadata or {}),
        "message_author": system_identity(source, source_label),
        "message_provenance": {
            "kind": "event",
            **(
                {"attachments": metadata["attachments"]}
                if metadata and metadata.get("attachments")
                else {}
            ),
        },
    }
    return send(
        None,
        recipient,
        text,
        registry=registry,
        metadata=metadata,
        depth=depth,
        _trusted_envelope=_trusted_envelope,
    )


def current_thread_message(session: ConversationSession) -> ThreadMessage | None:
    """The thread message the session's running turn is answering, if any."""
    call = (
        session.structured_calls.filter(status=StructuredCallStatus.IN_PROGRESS)
        .order_by("-created_at")
        .first()
    )
    message_id = (call.metadata or {}).get("thread_message") if call else None
    return ThreadMessage.objects.filter(id=message_id).first() if message_id else None


def dispatch(message_id: str, registry: BotRegistry | None = None) -> None:
    runner = api_settings.THREAD_MESSAGE_RUNNER
    if runner is not None:
        try:
            runner(message_id)
            _record_dispatched(message_id)
        except Exception:
            from django_ergo.bots import recurring_wakes

            recurring = ThreadMessage.objects.filter(
                id=message_id,
                status=ThreadMessageStatus.QUEUED,
                metadata__has_key="recurring_wake",
            ).first()
            if recurring is not None:
                error = f"{NOT_RUN_PREFIX} the recurring check could not be dispatched."
                if ThreadMessage.objects.filter(
                    id=message_id, status=ThreadMessageStatus.QUEUED
                ).update(status=ThreadMessageStatus.FAILED, error=error):
                    recurring_wakes.delivery_failed(recurring, error)
                logger.exception("Dispatching recurring check %s failed", message_id)
                return
            # A publish can fail after the message transaction committed. A
            # conditional transition prevents a worker which already claimed
            # the message from being mistaken for work that did not start.
            failed = ThreadMessage.objects.filter(
                id=message_id,
                status=ThreadMessageStatus.QUEUED,
                metadata__has_key="voice_session_id",
            ).update(
                status=ThreadMessageStatus.FAILED,
                error=f"{NOT_RUN_PREFIX} the background request could not be dispatched.",
                updated_at=timezone.now(),
            )
            if not failed:
                raise
            logger.exception("Dispatching voice thread message %s failed", message_id)
        return
    start_daemon(
        deliver, message_id, registry, name=f"ergo-thread-message-{message_id}"
    )
    _record_dispatched(message_id)


# -- delivering ----------------------------------------------------------------


def running_turn() -> Q:
    """StructuredCall filter for a running turn: in progress and touched within
    STALE_TURN_SECONDS (an older one is a crashed turn). The one liveness rule:
    use it wherever "is a turn running" is asked."""
    stale = timezone.now() - timedelta(seconds=STALE_TURN_SECONDS)
    return Q(status=StructuredCallStatus.IN_PROGRESS, updated_at__gte=stale)


def awaiting_approval() -> Q:
    """StructuredCall filter for a turn still waiting for approval: one a later
    call of its kind (the user wrote again) hasn't replaced. A replaced one
    shows no approval card and can't be answered, so it must not hold the chat."""
    from django.db.models import Exists
    from django.db.models import OuterRef

    from django_ergo.conversation.models import StructuredCall

    later = StructuredCall.objects.filter(
        session_id=OuterRef("session_id"),
        kind=OuterRef("kind"),
        created_at__gt=OuterRef("created_at"),
    )
    non_blocking_clear = Q(metadata__telegram_non_blocking_escalation__isnull=True) | Q(
        metadata__telegram_non_blocking_escalation=False
    )
    return (
        Q(status=StructuredCallStatus.AWAITING_APPROVAL)
        & non_blocking_clear
        & ~Exists(later)
    )


def busy(session: ConversationSession) -> bool:
    """A turn is running (and not stale), or one is waiting for approval."""
    return session.structured_calls.filter(
        awaiting_approval() | running_turn()
    ).exists()


def deliver(
    message_id: str, registry: BotRegistry | None = None, *, locked: bool = False
) -> None:
    """Run the recipient's turn for its oldest queued message (in a worker or thread).

    Messages go out one turn each, oldest first. ``message_id`` only names the
    recipient to serve: two dispatches that race (a forward and the follow-up sent
    right after it) still run in the order the messages were sent, and a message
    that already went out (a duplicate dispatch) is a no-op.

    A recipient that is mid-turn or waiting for approval is left alone, with its
    messages still queued (so ``ergo_thread_stop`` can cancel them and none is
    half-claimed). The queue goes out when that turn ends (``finish_turn``), after
    each delivery, or on the next sweep (``redispatch_waiting``).

    ``locked``: the caller already holds the recipient's turn lock (Ergonaut takes
    its Redis lock around delivery), so the in-process lock is skipped.
    """
    from django_ergo.bots import webhooks

    recipient_id = (
        ThreadMessage.objects.filter(id=message_id, status=ThreadMessageStatus.QUEUED)
        .values_list("recipient_session_id", flat=True)
        .first()
    )
    if recipient_id is None:
        return
    lock = (
        None
        if locked
        else _session_locks.setdefault(str(recipient_id), threading.Lock())
    )
    if lock is not None and not lock.acquire(blocking=False):
        return  # mid-turn here: whoever holds the lock sends on the queue after it
    try:
        with execution(scope=str(recipient_id)) as admitted:
            if not admitted:
                return
            message = _claim_next(recipient_id)
            if message is None:
                return
            registry = registry or webhooks.get_registry()
            _run_turn(message, registry)
    finally:
        if lock is not None:
            lock.release()
    redispatch_waiting(
        recipient_id, registry=registry
    )  # anything that queued meanwhile


@transaction.atomic
def _claim_next(recipient_id) -> ThreadMessage | None:  # noqa: PLR0911
    """Take the recipient's oldest queued message for delivery, unless it is busy.

    The claim is a conditional UPDATE, so a message is never delivered twice.
    """
    recipient = (
        ConversationSession.objects.select_for_update(no_key=True)
        .filter(id=recipient_id)
        .first()
    )
    if recipient is None or busy(recipient):
        return None
    head = (
        ThreadMessage.objects.filter(
            recipient_session_id=recipient_id, status=ThreadMessageStatus.QUEUED
        )
        .order_by("created_at", "id")
        .values_list("id", flat=True)
        .first()
    )
    if head is None:
        return None
    message = ThreadMessage.objects.select_related(
        "recipient_session__user", "sender_session", "in_reply_to"
    ).get(id=head)
    recurring = bool((message.metadata or {}).get("recurring_wake"))
    if recurring:
        from django_ergo.bots.recurring_wakes import validate_delivery

        if not validate_delivery(message, claim=True):
            return None
        message.refresh_from_db()
    try:
        completion_delivery(
            recipient, message.sender_session, message.in_reply_to, message.metadata
        )
    except ValueError as exc:
        message.status, message.error = ThreadMessageStatus.FAILED, str(exc)
        message.save(update_fields=["status", "error", "updated_at"])
        transaction.on_commit(lambda: redispatch_waiting(recipient))
        return None
    if message.metadata.get("reply_mode") == "record":
        _record_message(message, recipient)
        transaction.on_commit(lambda: redispatch_waiting(recipient))
        return None
    archival.reopen(recipient)
    message.recipient_session = recipient
    if not recurring and not ThreadMessage.objects.filter(
        id=head, status=ThreadMessageStatus.QUEUED
    ).update(status=ThreadMessageStatus.DELIVERED):
        return None
    _record_handoff("delivered", message)
    return message


def _run_turn(message: ThreadMessage, registry: BotRegistry | None) -> None:
    """The recipient's turn for a claimed message; a failure fails the message."""
    recipient = message.recipient_session
    if (message.metadata or {}).get("recurring_wake"):
        from django_ergo.bots.recurring_wakes import validate_delivery

        if not validate_delivery(message):
            return
    if registry is not None and recipient.bot_name in registry:
        bot = registry.get(recipient.bot_name)
    else:
        bot = KNOWN_BOTS.get(recipient.bot_name)
    if bot is None:
        fail(message, f"Bot {recipient.bot_name!r} is not loaded")
        return
    if _refused_provenance(message, bot):
        return
    try:
        budget = budget_of(message.metadata)
    except ValueError as exc:
        # Never fall back to an unbudgeted turn for a budget that can't be read.
        fail(message, f"{NOT_RUN_PREFIX} its request budget is invalid ({exc}).")
        return
    if (
        budget is not None
        and budget.expires_at is not None
        and timezone.now().timestamp() > budget.expires_at
    ):
        fail(
            message,
            f"{NOT_RUN_PREFIX} it waited too long to start under its request budget.",
        )
        return
    factory = api_settings.TURN_CONTROL
    control = factory(recipient, delegated=True) if factory else None
    retry_token = automatic_request_retries.set(
        automatic_request_retries.get()
        and (message.metadata or {}).get("model_retry_policy") != "never"
    )
    try:
        async_to_sync(bot.ask)(
            recipient,
            turn_text(message),
            thread_message=message,
            control=control,
            **({"budget": budget} if budget is not None else {}),
        )
    except Exception as exc:
        logger.exception("Delivering thread message %s failed", message.id)
        _handle_turn_exception(bot, message, exc)
    finally:
        automatic_request_retries.reset(retry_token)
        if callable(getattr(control, "finish", None)):
            control.finish()


def _handle_turn_exception(bot: Bot, message: ThreadMessage, exc: Exception) -> None:
    from django_ergo.bots.policy_review import UNTRUSTED_ENVELOPE_KEY
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.policy_review import redact

    if isinstance(exc, PolicyError):
        _fail_refused_thread_message(bot, message, redact(str(exc)), pre_start=True)
        return
    envelope = envelope_from_metadata(message.metadata)
    if envelope:
        meta = message.metadata or {}
        notify_sender = (
            UNTRUSTED_ENVELOPE_KEY not in envelope
            and not meta.get("report")
            and not meta.get("notification")
        )
        fail(message, str(exc), notify_sender=notify_sender)
    else:
        fail(message, str(exc))


def _fail_refused_thread_message(
    bot: Bot, message: ThreadMessage, refusal: str, *, pre_start: bool = True
) -> None:
    """Fail a refused delegated ``ThreadMessage`` and notify its origin/sender cleanly."""
    from django_ergo.bots.policy_review import announce_refusal
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.policy_review import redact

    envelope = envelope_from_metadata(message.metadata)
    is_report = bool((message.metadata or {}).get("report"))
    is_notification = bool((message.metadata or {}).get("notification"))
    # Never echo an envelope back via a sender reply turn; notify_sender is
    # reserved for ordinary non-enveloped two-way requests.
    notify_sender = not envelope and not is_report and not is_notification
    fail(message, refusal, notify_sender=notify_sender)
    if envelope:
        announce_refusal(
            bot,
            envelope,
            f"Delegated request: {redact(refusal)}",
            key=f"thread_message:{message.pk}",
        )
    if not notify_sender:
        note_refusal_for_sender(message, refusal, pre_start=pre_start)


def _refused_provenance(message: ThreadMessage, bot: Bot) -> bool:
    """A delegated message whose actor no longer verifies never starts a turn.

    The same live check as every worker step and background task
    (``policy_review.envelope_refusal``): a Telegram actor removed, demoted or
    moved, a policy change, a failed integrity check or a service actor. The
    message fails durably and its origin room/topic is told, with no model
    call (not even the sender's: no reply is sent back to it). Messages with
    no envelope (Lee in Ergonaut, other bots, schedules) are unaffected.
    """
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.policy_review import envelope_refusal

    envelope = envelope_from_metadata(message.metadata)
    refusal = envelope_refusal(envelope, bot)
    if not refusal:
        return False
    _fail_refused_thread_message(bot, message, refusal)
    return True


SENDER_REFUSAL_PENDING = "sender_refusal_note_pending"
SENDER_REFUSAL_MID_TURN = "sender_refusal_mid_turn"


def _sender_refusal_text(
    message: ThreadMessage, refusal: str, *, pre_start: bool = True
) -> str:
    if not pre_start:
        return (
            f"(Ergo: your message to {label(message.recipient_session)} stopped due to policy: "
            f"{refusal} The refusal was recorded for the "
            "requester (a group room is not posted to). Do not say "
            "it completed.)"
        )
    return (
        f"(Ergo: your message to {label(message.recipient_session)} did not run: "
        f"{refusal} Nothing was started; the refusal was recorded for the "
        "requester (a group room is not posted to). Do not say "
        "it was sent or is being worked on.)"
    )


def _write_sender_note(session: ConversationSession, text: str) -> None:
    """A non-waking note in ``session``: authored by Ergo with no provenance (so
    turn authorization skips it like Ergo's own nudges), never a ThreadMessage,
    never a dispatch or a turn, so it cannot loop."""
    from django_ergo.conversation.messages import add_message

    async_to_sync(add_message)(
        session,
        "user",
        [{"block_type": "text", "text": text}],
        author=system_identity(),
    )


def note_refusal_for_sender(
    message: ThreadMessage, refusal: str, *, pre_start: bool = True
) -> None:
    """Tell the sending chat that its message was refused before it ran.

    A refused message fails without a reply (no sender turn, no loop), so without
    this the sender only ever saw the send's ``dispatched``/``queued`` result. The
    note is written now when the sender is idle; while the sender has a turn
    running or waiting for approval it is left pending on the message and written
    when that turn ends (``finish_turn``), never into a running turn.
    """
    sender_id = message.sender_session_id
    if (
        not sender_id
        or sender_id == message.recipient_session_id
        or message.in_reply_to_id is not None
    ):
        return
    sender = ConversationSession.objects.filter(pk=sender_id).first()
    if sender is None:
        return
    if busy(sender):
        metadata = dict(message.metadata or {})
        metadata[SENDER_REFUSAL_PENDING] = True
        if not pre_start:
            metadata[SENDER_REFUSAL_MID_TURN] = True
        else:
            metadata.pop(SENDER_REFUSAL_MID_TURN, None)
        ThreadMessage.objects.filter(pk=message.pk).update(metadata=metadata)
        message.metadata = metadata
        return
    try:
        _write_sender_note(
            sender, _sender_refusal_text(message, refusal, pre_start=pre_start)
        )
    except Exception:
        logger.exception("Could not note refused message %s for its sender", message.pk)


def flush_sender_refusal_notes(session: ConversationSession) -> int:
    """Write the refusal notes left pending while ``session`` had a turn running
    (each once: the flag is cleared under a row lock before the note is written).
    Returns how many were written."""
    with transaction.atomic():
        pending = list(
            ThreadMessage.objects.select_for_update()
            .select_related("recipient_session")
            .filter(
                sender_session=session,
                status=ThreadMessageStatus.FAILED,
                **{f"metadata__{SENDER_REFUSAL_PENDING}": True},
            )
            .order_by("created_at", "id")
        )
        mid_turn_flags: list[bool] = []
        for message in pending:
            metadata = dict(message.metadata or {})
            metadata.pop(SENDER_REFUSAL_PENDING, None)
            mid_turn_flags.append(bool(metadata.pop(SENDER_REFUSAL_MID_TURN, False)))
            message.metadata = metadata
            message.save(update_fields=["metadata"])
    written = 0
    for message, mid_turn in zip(pending, mid_turn_flags, strict=True):
        try:
            _write_sender_note(
                session,
                _sender_refusal_text(message, message.error, pre_start=not mid_turn),
            )
            written += 1
        except Exception:
            logger.exception(
                "Could not note refused message %s for its sender", message.pk
            )
    return written


def refuse_resume(bot: Bot, call, envelope: dict, refusal: str) -> bool:
    """Fail a paused ``call`` whose actor no longer verifies (``Bot.resume``).

    Run before anything is prepared or any model is called: verifies call/row/bot
    integrity under ``select_for_update`` inside a transaction before any write,
    fails the call durably (only if it is still awaiting approval, so a refusal
    happens once), fails its delegated message without a sender reply, tells the
    origin room/topic, and moves the session's queue on. Returns whether this
    call failed it (``call`` is refreshed); False if it failed integrity or was
    already decided elsewhere.
    """
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.bots.policy_review import announce_refusal
    from django_ergo.bots.service_intake import _envelope_integrity_error
    from django_ergo.bots.service_intake import verify_call_service_envelope
    from django_ergo.conversation.models import StructuredCall

    if _envelope_integrity_error(envelope):
        return False
    with transaction.atomic():
        locked = (
            StructuredCall.objects.select_for_update(of=("self",))
            .select_related("session")
            .filter(pk=call.pk)
            .first()
        )
        if locked is None or locked.status != StructuredCallStatus.AWAITING_APPROVAL:
            return False
        integrity_ok, _service_row = verify_call_service_envelope(
            bot, locked, lock_row=True
        )
        if not integrity_ok:
            return False
        locked.status = StructuredCallStatus.FAILED
        locked.error = refusal
        locked.error_category = POLICY_REFUSED_CATEGORY
        locked.updated_at = timezone.now()
        locked.save(update_fields=["status", "error", "error_category", "updated_at"])
        message_id = (locked.metadata or {}).get("thread_message")
        message = (
            ThreadMessage.objects.select_for_update().filter(id=message_id).first()
            if message_id
            else None
        )
        refused_message = None
        if message is not None and message.status not in (
            ThreadMessageStatus.ANSWERED,
            ThreadMessageStatus.FAILED,
        ):
            fail(message, refusal, notify_sender=False)
            refused_message = message
    call.refresh_from_db()
    announce_refusal(
        bot, envelope, f"Approval not resumed: {refusal}", key=f"resume:{call.pk}"
    )
    if refused_message is not None:
        note_refusal_for_sender(refused_message, refusal)
    redispatch_waiting(call.session_id, registry=getattr(bot, "registry", None))
    return True


def redispatch_waiting(
    session: ConversationSession | str | None = None,
    *,
    older_than: float = 0,
    registry: BotRegistry | None = None,
) -> int:
    """Dispatch queued messages again: one session's next one (after its turn;
    nothing while it is busy, since its turn's end does this), or, as a periodic
    sweep, the oldest message queued longer than ``older_than`` seconds for each
    recipient that isn't busy. Returns how many were dispatched.

    One per recipient is enough (delivery serves the oldest and dispatches the next),
    and a busy recipient's turn end sends its queue on: dispatching every waiting
    message each sweep only fills the broker with deliveries that find nothing to do,
    in front of other sessions' turns."""
    queued = ThreadMessage.objects.filter(status=ThreadMessageStatus.QUEUED)
    limit = 50
    if session is not None:
        if not isinstance(session, ConversationSession):
            session = ConversationSession.objects.filter(id=session).first()
        if session is None or busy(session):
            return 0
        queued = queued.filter(recipient_session=session)
        limit = 1  # delivery always serves the oldest, and each delivery dispatches the next
    if older_than:
        queued = queued.filter(
            updated_at__lt=timezone.now() - timedelta(seconds=older_than)
        )
    ids = _oldest_per_idle_recipient(queued, limit, check_busy=session is None)
    for message_id in ids:
        transaction.on_commit(
            lambda message_id=message_id: dispatch(message_id, registry)
        )
    return len(ids)


def _oldest_per_idle_recipient(queued, limit: int, *, check_busy: bool) -> list[str]:
    """Ids of the oldest queued message of each recipient (skipping busy ones)."""
    ids: list[str] = []
    seen = set()
    for message_id, recipient_id in queued.order_by("created_at", "id").values_list(
        "id", "recipient_session_id"
    ):
        if recipient_id in seen:
            continue
        seen.add(recipient_id)
        if check_busy:
            recipient = ConversationSession.objects.filter(id=recipient_id).first()
            if recipient is None or busy(recipient):
                continue
        ids.append(str(message_id))
        if len(ids) >= limit:
            break
    return ids


def fail(message: ThreadMessage, error: str, *, notify_sender: bool = True) -> None:
    message.status = ThreadMessageStatus.FAILED
    message.error = error
    message.save(update_fields=["status", "error", "updated_at"])
    wakes.delivery_failed(message, error)
    from django_ergo.bots.recurring_wakes import delivery_failed

    delivery_failed(message, error)
    if (
        notify_sender
        and message.sender_session_id
        and message.in_reply_to_id is None
        and not (message.metadata or {}).get("notification")
    ):
        reply(message, f"(Could not deliver your message: {error})", question=True)


def reply(
    message: ThreadMessage,
    text: str,
    registry: BotRegistry | None = None,
    *,
    question: bool = False,
) -> None:
    """Send the answer to ``message`` back to its sender."""
    send(
        message.recipient_session,
        message.sender_session,
        text,
        in_reply_to=message,
        registry=registry,
        metadata=return_policy(
            message.sender_session, question=question, request=message
        ),
    )


def finish_turn(bot: Bot, session: ConversationSession, result: TurnResult) -> None:
    """After a turn: route its reply if it answered a thread message, then send
    on any messages that waited for the session to be free."""
    try:
        _route_reply(bot, session, result)
        try:
            route_delegated_reply(bot, result)
        except Exception:
            logger.exception("Could not route a delegated reply to its origin room")
    finally:
        if result.reply is not None:
            from django_ergo.conversation.links import record_outputs

            record_outputs(session, result.reply.as_message())
        if not result.needs_approval:
            try:
                flush_sender_refusal_notes(session)
            except Exception:
                logger.exception("Could not write pending refusal notes")
            redispatch_waiting(session, registry=bot.registry)
            try:
                from django_ergo.bots.tags import schedule_auto_tag_session

                schedule_auto_tag_session(bot, session, result)
            except Exception:  # noqa: BLE001 - auto-tagging must never break finish_turn
                logger.debug("Could not schedule thread auto-tagging", exc_info=True)


def _handle_unanswered_reply(
    bot: Bot, message: ThreadMessage, call, result: TurnResult
) -> bool:
    """Handle failed/empty turn outcomes in ``_route_reply``; True if already settled."""
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY

    scoped_failure = (call.metadata or {}).get(
        "voice_execution_mode"
    ) == "normal_thread" and call.status != "completed"
    if result.reply is None and call.error_category in (
        "policy",
        POLICY_REFUSED_CATEGORY,
    ):
        _fail_refused_thread_message(
            bot,
            message,
            call.error or "Refused by policy.",
            pre_start=call.first_sequence is None,
        )
        from django_ergo.bots.recurring_wakes import delivery_finished

        delivery_finished(message)
        return True
    if result.reply is None and (
        call.error_category == BUDGET_ERROR_CATEGORY or scoped_failure
    ):
        # A scoped failure is not an answered result, including a normal voice task.
        fail(message, call.error)
        return True
    return False


def _route_reply(bot: Bot, session: ConversationSession, result: TurnResult) -> None:
    call = result.call
    message_id = (call.metadata or {}).get("thread_message") if call else None
    if not message_id:
        return
    message = (
        ThreadMessage.objects.select_related("sender_session")
        .filter(id=message_id)
        .first()
    )
    if message is None or message.status in (
        ThreadMessageStatus.ANSWERED,
        ThreadMessageStatus.FAILED,
    ):
        return
    if result.needs_approval:
        message.status = ThreadMessageStatus.WAITING
        message.save(update_fields=["status", "updated_at"])
        from django_ergo.bots.recurring_wakes import delivery_finished

        delivery_finished(message)
        return
    if _handle_unanswered_reply(bot, message, call, result):
        return
    if result.reply is not None:
        text = result.reply.as_message()
        if result.reply.is_question:
            text = f"[They ask] {text}"
    else:
        text = f"(no reply: {result.error or 'the turn did not answer'})"
        # The originating outcome, durably: a group room never hears of it
        # (``origin_failure``), whichever turn later reports it.
        message.metadata = {**(message.metadata or {}), HANDOFF_FAILED_KEY: True}
        wakes.delivery_failed(message, result.error)
        from django_ergo.bots.recurring_wakes import delivery_failed

        delivery_failed(message, result.error)
    message.status = ThreadMessageStatus.ANSWERED
    message.reply_text = text
    message.save(update_fields=["status", "reply_text", "metadata", "updated_at"])
    from django_ergo.bots.recurring_wakes import delivery_finished

    delivery_finished(message)
    if result.reply is not None:
        _record_handoff("result_persisted", message, turn_id=call.pk)
    report = (message.metadata or {}).get("report")  # a one-way report: no reply back
    if message.sender_session_id and message.in_reply_to_id is None and not report:
        reply(
            message,
            text,
            registry=bot.registry,
            question=result.reply is None or result.reply.is_question,
        )
    elif result.reply is not None:
        _report_worker_result(
            session,
            message,
            text,
            registry=bot.registry,
            question=result.reply.is_question,
        )


HANDOFF_FAILED_KEY = "handoff_failed"  # ThreadMessage.metadata: its turn failed
NO_REPLY_PREFIX = "(no reply: "  # a failed handoff's reply text (older rows)


def origin_failure(message_id) -> tuple[str, str]:
    """Whether the work behind thread message ``message_id`` failed, by its
    originating outcome, not by how the turn reporting it went.

    ``(reason, incident_key)``, or ``("", "")``. A message carrying a worker
    (its finished event, an update or a forwarded report) failed when that
    worker's own status is ``failed`` or ``cancelled``. A handoff failed when
    its turn ended without a reply (``HANDOFF_FAILED_KEY``, or the
    "(no reply: ...)" text older rows have) or the message itself is
    ``FAILED`` (an exhausted budget, via ``fail``); a reply to a handoff
    counts as the handoff it answers.
    """
    if not message_id:
        return "", ""
    try:
        found = (
            ThreadMessage.objects.filter(pk=message_id)
            .values("metadata", "reply_text", "in_reply_to_id", "status")
            .first()
        )
    except (ValueError, ValidationError):
        return "", ""
    if found is None:
        return "", ""
    meta = found["metadata"] or {}
    if failed := _failed_worker(meta, message_id):
        return failed
    for pk, data in (
        (message_id, found),
        (
            found["in_reply_to_id"],
            ThreadMessage.objects.filter(pk=found["in_reply_to_id"])
            .values("metadata", "reply_text", "status")
            .first()
            if found["in_reply_to_id"]
            else None,
        ),
    ):
        if data is None:
            continue
        if (
            (data["metadata"] or {}).get(HANDOFF_FAILED_KEY)
            or str(data["reply_text"] or "").startswith(NO_REPLY_PREFIX)
            or data["status"] == ThreadMessageStatus.FAILED
        ):
            return "delegated handoff failed", f"handoff-failed:{pk}"
    return "", ""


def _failed_worker(meta: dict, message_id) -> tuple[str, str] | None:
    """``origin_failure`` for a message carrying a worker: by the worker's own
    status (else the status stamped when it finished)."""
    from django_ergo.conversation.models import Worker
    from django_ergo.conversation.models import WorkerStatus

    worker_id = meta.get("worker")
    status = None
    if worker_id:
        try:
            status = (
                Worker.objects.filter(pk=worker_id)
                .values_list("status", flat=True)
                .first()
            )
        except (ValueError, ValidationError):
            status = None
    if status is None and meta.get("worker_finished"):
        status = meta.get("worker_status")
    if status in (WorkerStatus.FAILED, WorkerStatus.CANCELLED):
        return (
            f"background worker {status}",
            f"worker-failed:{worker_id or message_id}",
        )
    return None


DELEGATED_REPLY_KIND = "delegated_reply"
# One bounded Telegram message (its limit is 4096), header included.
DELEGATED_REPLY_LIMIT = 3500


def route_delegated_reply(bot: Bot, result: TurnResult) -> bool:
    """Post a one-way handoff's final answer to its original Telegram room.

    A one-way forward (``report``) from a Telegram room's bot to another bot
    has no reply back to the sender, and the recipient usually has no
    Telegram plugin of its own, so its answer reached nobody. The same holds
    for a handoff from a room to one of the same bot's non-room chats or
    threads (``_same_bot_room_handoff``): in a group room that answer stays
    in its thread (``kept_in_thread``: the request's origin turn owns the
    room's one reply, ``bots.room_replies``). Otherwise this posts it,
    durably and once (a ``TelegramNotice`` keyed by the thread message, with
    its ``NoticeDeliveryReceipt`` written in the same transaction), through
    the ISSUING bot's plugin, and only to the room, chat and topic the
    verified actor spoke in. Only the forward the issuer sent itself counts:
    a sub-delegation the recipient made (which inherits the envelope), a
    silent notification or record, an event and a worker result never post.
    The text is redacted and bounded; a turn that ended without a reply
    posts its honest "(no reply: ...)" text. Nothing is added to the
    sender's transcript. Returns whether this call posted it.
    """
    from django_ergo.bots.policy_review import _issuing_telegram_plugin
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.policy_review import redact

    call = result.call
    message_id = (call.metadata or {}).get("thread_message") if call else None
    if not message_id or result.needs_approval:
        return False
    message = (
        ThreadMessage.objects.select_related("sender_session")
        .filter(id=message_id)
        .first()
    )
    if message is None or not _delegated_reply_due(message, result):
        return False
    env = envelope_from_metadata(message.metadata)
    target = _delegated_reply_target(env, bot, message)
    if target is None:
        return False
    issuer = message.sender_session.bot_name
    plugin = _issuing_telegram_plugin(bot, issuer)
    if not callable(getattr(plugin, "record_notice", None)) or not callable(
        getattr(plugin, "post_runtime_notice", None)
    ):
        return False
    header = (
        label(result.session)
        if issuer == bot.name
        else f"{bot.name} (asked via @{issuer})"
    )
    text = f"{header}:\n\n"
    text += redact(message.reply_text or "").strip() or "(no reply)"
    if len(text) > DELEGATED_REPLY_LIMIT:
        marker = "\n\n[… cut; the full answer is in the thread]"
        text = text[: DELEGATED_REPLY_LIMIT - len(marker)].rstrip() + marker
    # A same-bot handoff to a group room answers in its thread: the request's
    # origin turn owns the room's one reply (``bots.room_replies``). Its
    # answer is recorded ``kept_in_thread``, not posted. A failed one is a
    # background failure (``origin_failure``: kept internal, owner noted).
    # A cross-bot answer is the one asked for, and posts once.
    kept = (
        issuer == bot.name
        and is_group_target(target)
        and not origin_failure(message.pk)[0]
    )
    posting = _record_delegated_reply(
        plugin, issuer, message, target, text, kept=kept, answered_by=bot.name
    )
    if posting is None:
        return False
    return bool(async_to_sync(plugin.post_runtime_notice)(*posting))


def _delegated_reply_due(message: ThreadMessage, result: TurnResult) -> bool:
    """Whether ``message`` is an answered one-way forward from its issuer."""
    meta = message.metadata or {}
    return bool(
        message.status == ThreadMessageStatus.ANSWERED
        and message.in_reply_to_id is None
        and message.recipient_session_id == result.session.pk
        and message.sender_session is not None
        and meta.get("report")
        and not meta.get("notification")
        and not meta.get("worker_finished")
        and meta.get("reply_mode") not in ("notification", "record")
        and (meta.get("message_provenance") or {}).get("kind") != "event"
    )


def _same_bot_room_handoff(message: ThreadMessage, actor) -> bool:
    """Whether ``message`` is a one-way handoff from the actor's own Telegram
    room to a chat or thread of the same bot that is not a room.

    The answer to such a handoff (``ergo_thread_forward``, or an upward
    report to main) reached nobody: the recipient is not a room, so its turn
    posts nothing to Telegram, and a report sends no reply back (review of
    #466, P2-2). A handoff into a room session answers in that room itself.
    """
    sender_room = (message.sender_session.metadata or {}).get("telegram_room")
    if not actor.room_id or sender_room != actor.room_id:
        return False
    recipient_room = (
        ConversationSession.objects.filter(pk=message.recipient_session_id)
        .values_list("metadata__telegram_room", flat=True)
        .first()
    )
    return not recipient_room


def _delegated_reply_target(env: dict, bot: Bot, message: ThreadMessage) -> dict | None:
    """The envelope's reply target if it is exactly the verified actor's origin.

    The actor must still verify (``telegram_actor_check``), its issuer must
    be the bot that sent ``message`` (``bot`` itself only for a handoff from
    the actor's own room to a non-room chat, ``_same_bot_room_handoff``), and
    the target must name the actor's own chat, room and topic: never another
    room, DM or topic.
    """
    from django_ergo.bots.policy_review import telegram_actor_check
    from django_ergo.bots.policy_review import telegram_reply_target_matches_actor

    target = env.get("telegram_reply_target")
    if set(env) != {"telegram_actor", "telegram_reply_target"} or not isinstance(
        target, dict
    ):
        return None
    actor, why = telegram_actor_check(env.get("telegram_actor"), bot)
    if actor is None:
        logger.warning("Not posting thread message %s's reply: %s", message.pk, why)
        return None
    issuer = message.sender_session.bot_name
    if (
        actor.bot_name != issuer
        or (issuer == bot.name and not _same_bot_room_handoff(message, actor))
        or not telegram_reply_target_matches_actor(target, actor)
    ):
        return None
    return target


def _record_delegated_reply(  # noqa: PLR0913
    plugin,
    issuer: str,
    message: ThreadMessage,
    target: dict,
    text: str,
    *,
    kept: bool = False,
    answered_by: str = "",
) -> tuple[str, dict, str] | None:
    """Record the notice and its receipt atomically; what to post now, if any.

    As ``policy_review.announce_refusal``: a notice already pruned (its
    receipt remains) is never recreated, and a live one is posted only while
    still due (the sweep owns retries). ``kept``: a same-bot handoff's answer
    for a group room, recorded ``kept_in_thread`` and never posted.
    ``answered_by``: the bot whose session answered; with the issuer it is
    stored on the row (``notice_target["handoff"]``), so the sweep tells a
    same-bot answer from a cross-bot one without the live sessions
    (``room_replies.handoff_notice_kept``).
    """
    from django.utils import timezone

    from django_ergo.bots.policy_review import has_verified_notice_receipt
    from django_ergo.bots.policy_review import record_notice_receipt
    from django_ergo.conversation.models import TelegramNotice

    key = f"{DELEGATED_REPLY_KIND}:{message.pk}"
    receipt = {
        "bot_name": issuer,
        "kind": DELEGATED_REPLY_KIND,
        "notice_key": key,
        "event_key": "",
        "call_id": "",
        "service_request_id": "",
    }
    with transaction.atomic():
        live = TelegramNotice.objects.select_for_update().filter(notice_key=key).first()
        if live is None:
            if has_verified_notice_receipt(**receipt):
                return None  # posted long ago; its outbox row was pruned
            plugin.record_notice(key, target, text, kind=DELEGATED_REPLY_KIND)
            record_notice_receipt(**receipt)
            live = TelegramNotice.objects.get(notice_key=key)
            if answered_by:
                live.notice_target = {
                    **(live.notice_target or {}),
                    "handoff": {"issuer": issuer, "answered_by": answered_by},
                }
                live.save(update_fields=["notice_target", "updated_at"])
            if kept:
                live.notice = KEPT_IN_THREAD
                live.notice_at = timezone.now()
                live.save(update_fields=["notice", "notice_at", "updated_at"])
                logger.info(
                    "Kept %s in its thread (%s), not posted to its group room",
                    key,
                    KEPT_IN_THREAD,
                )
                return None
            return key, dict(live.notice_target or {}), live.text
        record_notice_receipt(**receipt)
        if live.notice in ("due", "followup_due") and not kept:
            return key, dict(live.notice_target or {}), live.text
    return None


def _report_worker_result(
    session: ConversationSession,
    message: ThreadMessage,
    text: str,
    *,
    registry: BotRegistry | None = None,
    question: bool = False,
) -> None:
    """A thread that another chat started passes on what it made of a worker's
    result. Its answer to that chat's request was often "I've started a worker",
    so without this the finished work never reaches the chat that asked."""
    if not (message.metadata or {}).get("worker_finished"):
        return
    starter_id = (session.metadata or {}).get("started_by")
    if not starter_id or str(starter_id) == str(session.id):
        return
    starter = ConversationSession.objects.filter(id=starter_id).first()
    if starter is None:
        return
    worker_id = message.metadata.get("worker")
    dedup_key = (
        f"worker-result:{worker_id}" if worker_id else f"worker-result-msg:{message.pk}"
    )[:128]
    if ThreadMessage.objects.filter(
        sender_session=session, request_key=dedup_key
    ).exists():
        return
    if ThreadMessage.objects.filter(
        sender_session=session,
        recipient_session=starter,
        created_at__gte=message.created_at,
    ).exists():
        return  # the turn already told it
    from django_ergo.bots.policy_review import envelope_from_metadata

    title = (message.metadata or {}).get("worker_title") or "a worker"
    try:
        send(
            session,
            starter,
            f"[Result of {title}]\n\n{text}",
            registry=registry,
            request_key=dedup_key,
            metadata={
                **envelope_from_metadata(message.metadata),
                **return_policy(
                    starter,
                    question=question,
                    request=ThreadMessage.objects.filter(
                        pk=message.metadata.get("originating_message"),
                        sender_session=starter,
                        recipient_session=session,
                    ).first(),
                ),
                "report": True,
                "worker": worker_id,
                **(
                    {"recurring_origin": message.metadata["recurring_origin"]}
                    if message.metadata.get("recurring_origin")
                    else {}
                ),
            },
        )
    except (IntegrityError, ValueError):
        logger.warning("Couldn't report a worker result to %s", starter_id)


def return_policy(starter, *, question=False, request=None) -> dict:
    """Record only when the originating request explicitly opted in."""
    if (
        api_settings.THREAD_REPORTS_RECORD
        and not question
        and request is not None
        and (request.metadata or {}).get("return_mode") == "record"
    ):
        return {"reply_mode": "record", "report": True}
    return {}


def recorded_reports(session) -> str:
    """Reports since the previous turn, also for per-turn native windows.

    Read ThreadMessage rows so compaction cannot hide reports before the
    recipient has had a real turn to consume them.
    """
    latest = (
        session.structured_calls.filter(kind="chat_reply")
        .order_by("-created_at")
        .first()
    )
    reports = session.thread_messages.filter(metadata__reply_mode="record")
    if latest:
        reports = reports.filter(created_at__gt=latest.created_at)
    if (session.compaction_config or {}).get("native_history") != "turn":
        from django_ergo.conversation.compaction import latest_compaction

        compacted = latest_compaction(session)
        if compacted is None:
            return ""
        ids = session.messages.filter(
            sequence__lte=compacted.upto_sequence,
            provenance__delivery_mode="record",
        ).values_list("provenance__thread_message_id", flat=True)
        reports = reports.filter(id__in=list(ids))
    return "\n\n".join(turn_text(row) for row in reports.order_by("created_at", "id"))
