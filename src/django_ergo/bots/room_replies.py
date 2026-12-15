"""One bot reply per authenticated Telegram group-room request.

Incident 2026-12-10 02:12Z (Storytime QA room, call 2cdc0e6a): one tagged
request got four bot messages. The turn answered it (message 72), then the
two threads it forwarded to each posted their own final answer
(``delegated_reply``), and the new B1 thread posted again when the B2 thread
answered its sub-request (``after_turn``'s origin-bound reply path).

The rule, for group rooms and topics only (a negative chat id):

- The request is the verified actor's Telegram message: the issuing bot, the
  chat the message is in and its message id from ``telegram_actor``
  (``RoomRequest``; a legacy room alias keeps its source chat and message).
- The origin turn (the call that answers that Telegram message itself) owns
  the request's one text reply: its first text post, or else its final
  reply. The reply is a slot, claimed, then sent, then settled
  (``claim_room_reply`` / ``settle_room_reply``), a series of append-only
  ``NoticeDeliveryReceipt`` rows (kind ``room_reply``): ``attempt:N`` claims
  it, ``sent:N`` records the post, ``released:N`` gives it back after a send
  that provably did not post (Telegram's own refusal, a 429, or a request
  that never left; ``plugins.telegram._room_send_outcome``), so the turn's
  next text or final reply may post. Any other failure (a gateway 5xx or
  408, a timeout or reset after sending) leaves ``attempt:N`` standing: the
  outcome is uncertain and nothing resends it. A final reply refused for
  now (a 429) or never sent is queued (``ROOM_RETRY_PREFIX``) and the notice
  sweep posts it later under the same slot, without re-running the model.
  A second text of the turn is refused (and the text tool is no longer
  offered to it); its final reply after a text post or a delivered file
  (``close_room_reply``) is superseded (kept in the session). An empty final
  reply posts nothing.
- Work the request handed off never posts text to the room: a same-bot
  forward or new_work thread, what it delegates on, a thread reply returning
  into the room session, forwarded threads' worker updates and results, a
  delegate's own text message. Its answer stays in its thread or session,
  recorded as ``kept_in_thread`` (``handed_off``). Files and media it was
  asked for are still delivered (once per request and asset, as
  attachments, whoever sends them), and its own approval prompt follows the
  approval rules.
- An approval decision asked in the room is its own request: the completion
  after the decision gets one reply, keyed to the decision
  (``RoomRequest.decision``), for a returned turn too.
- Unchanged: a cross-bot handoff's answer (the user asked for that bot's
  answer, which the issuing bot cannot relay otherwise; one post per
  handoff, never repeated), DMs and private chats.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import replace

from django.db import IntegrityError
from django.db import transaction

logger = logging.getLogger(__name__)

ROOM_REPLY_KIND = "room_reply"
# StructuredCall.metadata: the Telegram plugin's per-call send ledger
# (``plugins.telegram.DELIVERIES_KEY``).
CALL_DELIVERIES_KEY = "telegram_deliveries"
# Handed-off work's room text, settled without posting: a TelegramNotice
# state and a per-call delivery ledger state. Not a failure, no owner note.
KEPT_IN_THREAD = "kept_in_thread"
# Runtime notices that carried handed-off work's answer to a room: a one-way
# forward's ``delegated_reply`` (cross-bot ones still post), and
# ``room_handoff`` rows queued by an earlier build of this rule.
HANDOFF_NOTICE_PREFIXES = ("delegated_reply:", "room_handoff:")
ROOM_REPLY_REFUSAL = (
    "This room request already has its reply; put everything in one message. "
    "Files and media can still be sent."
)
HANDOFF_REFUSAL = (
    "This room request is answered by the turn it started, not by handed-off "
    "work. Answer in this thread; files and media can still be sent."
)
# One Telegram message (its limit is 4096 characters).
ROOM_TEXT_LIMIT = 4096
ROOM_TEXT_CUT = "\n\n(full reply in the thread)"

# A final room reply Telegram refused for now (429, or never sent): its text,
# queued as a ``TelegramNotice`` that the notice sweep posts under the same
# slot (claim, send, settle), so it posts at most once and the model and its
# tools never run again. Its target keeps the request (``request_fields``).
ROOM_RETRY_PREFIX = "room_retry:"
ROOM_RETRY_KIND = "room_reply_retry"

_CLAIM = "attempt:"
_SENT = "sent:"
_RELEASED = "released:"


def is_group_target(target) -> bool:
    """Whether ``target`` (a reply target dict or a chat id) is a group room or
    topic (a negative Telegram chat id), where partners may be present.

    Background failures (refusals, undelivered approvals, failed or
    interrupted turns, unhandled messages) are never posted to one; they are
    logged and noted in the owner's main chat (``TelegramPlugin.keep_internal``).
    """
    chat_id = target.get("chat_id") if isinstance(target, dict) else target
    if isinstance(chat_id, bool):
        return False
    try:
        return int(chat_id) < 0
    except (TypeError, ValueError):
        return False


def bound_room_text(text: str, limit: int = ROOM_TEXT_LIMIT) -> str:
    """One room reply is one Telegram message: cut to the limit with a note."""
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: limit - len(ROOM_TEXT_CUT)].rstrip() + ROOM_TEXT_CUT


@dataclass(frozen=True)
class RoomRequest:
    """An authenticated Telegram message in a group room, by its issuing bot.

    ``message_id`` is None for an actor recorded before the request kept its
    identity (an old legacy-alias envelope): it is still a room request, so
    handed-off work stays out of the room, but it has no slot of its own.
    """

    bot_name: str
    chat_id: int  # the room's chat, where replies go
    message_id: int | None  # in ``source_chat_id``
    room_id: str | None = None
    source_chat_id: int | None = None  # the chat the message is in (an alias)
    decision: str = ""  # an approval decision's own reply

    @property
    def has_slot(self) -> bool:
        return self.message_id is not None or bool(self.decision)

    @property
    def key(self) -> str:
        chat = self.source_chat_id if self.source_chat_id is not None else self.chat_id
        message = self.message_id if self.message_id is not None else "-"
        key = f"{ROOM_REPLY_KIND}:{chat}:{message}"
        if self.decision:
            digest = hashlib.sha256(self.decision.encode()).hexdigest()[:16]
            key += f":d{digest}"
        return key

    def receipt(self, event_key: str = "") -> dict:
        return {
            "bot_name": self.bot_name,
            "kind": ROOM_REPLY_KIND,
            "notice_key": self.key,
            "event_key": event_key,
            "call_id": "",
            "service_request_id": "",
        }


def room_retry_key(request: RoomRequest) -> str:
    """The queued retry's ``TelegramNotice.notice_key`` (64 characters max)."""
    digest = hashlib.sha256(f"{request.bot_name}|{request.key}".encode()).hexdigest()
    return ROOM_RETRY_PREFIX + digest[:40]


def request_fields(request: RoomRequest) -> dict:
    """A request as JSON, to store on a queued retry."""
    return asdict(request)


def request_from_fields(fields) -> RoomRequest | None:
    """The request a queued retry stored, if it is well formed."""
    if not isinstance(fields, dict):
        return None
    try:
        request = RoomRequest(**fields)
    except TypeError:
        return None
    if (
        not request.bot_name
        or _int(request.chat_id) is None
        or not request.has_slot
        or not (request.message_id is None or _int(request.message_id) is not None)
    ):
        return None
    return request


def _int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def room_request(env: dict | None) -> RoomRequest | None:
    """The group-room request an actor/reply envelope came from, if any."""
    actor = (env or {}).get("telegram_actor") if isinstance(env, dict) else None
    if (
        not isinstance(actor, dict)
        or actor.get("verified") is not True
        or actor.get("channel") != "telegram"
    ):
        return None
    chat_id = _int(actor.get("chat_id"))
    message_id = _int(actor.get("message_id"))
    source_chat_id = _int(actor.get("source_chat_id"))
    if message_id is None:
        # A legacy room alias: the message is in its source chat.
        message_id = _int(actor.get("source_message_id"))
    bot_name = str(actor.get("bot_name") or "")
    if chat_id is None or chat_id >= 0 or not bot_name:
        return None
    return RoomRequest(
        bot_name=bot_name,
        chat_id=chat_id,
        message_id=message_id,
        room_id=actor.get("room_id") or None,
        source_chat_id=(
            source_chat_id
            if source_chat_id is not None and source_chat_id != chat_id
            else None
        ),
    )


def _decision(meta: dict) -> str:
    """The latest recorded approval decision of a call, if any."""
    decisions = meta.get("authenticated_approval_decisions") or []
    if decisions and isinstance(decisions[-1], dict):
        return str(decisions[-1].get("id") or "")
    return ""


def call_room_request(call, session=None) -> tuple[RoomRequest | None, bool]:
    """``(request, is_origin)``: the room request ``call`` works for, and
    whether it owns that request's reply: its origin turn (started by the
    Telegram message, not by a thread message), or a turn completing an
    authenticated approval decision (a returned turn's too: the completion
    answers the person who decided). Anything else is handed-off work.
    Service, scheduled and unverified work has no request."""
    from django_ergo.bots.policy_review import UNTRUSTED_ENVELOPE_KEY
    from django_ergo.bots.policy_review import envelope_from_metadata

    if call is None or getattr(call, "pk", None) is None:
        return None, False
    meta = call.metadata or {}
    if "service_actor" in meta or UNTRUSTED_ENVELOPE_KEY in meta:
        return None, False
    request = room_request(envelope_from_metadata(meta))
    if request is None:
        return None, False
    origin = not meta.get("thread_message") and (
        session is None
        or (
            call.session_id == session.pk
            and (
                not request.room_id
                or (session.metadata or {}).get("telegram_room") == request.room_id
            )
        )
    )
    # Read before the handed-off early return: a returned turn's decision.
    if decision := _decision(_fresh_metadata(call)):
        return replace(request, decision=decision), True
    if origin:
        # An origin turn without the request's identity (an old envelope)
        # posts as it did before the slot.
        return (request, True) if request.has_slot else (None, False)
    return request, False


def _fresh_metadata(call) -> dict:
    """The call's stored metadata (a resumed turn's copy can predate its
    decision), else its own."""
    from django_ergo.conversation.models import StructuredCall

    stored = (
        StructuredCall.objects.filter(pk=call.pk)
        .values_list("metadata", flat=True)
        .first()
    )
    return stored if isinstance(stored, dict) else (call.metadata or {})


def origin_room_request(call, session=None) -> RoomRequest | None:
    """The room request ``call`` answers itself, if it owns its reply."""
    request, is_origin = call_room_request(call, session)
    return request if is_origin else None


def targets_request(request: RoomRequest, target) -> bool:
    """Whether a post to ``target`` (a reply target dict or chat id) lands in
    the request's own room."""
    chat_id = target.get("chat_id") if isinstance(target, dict) else target
    return str(chat_id) == str(request.chat_id)


def handed_off(request: RoomRequest, what: str) -> None:
    """Record handed-off work's room text as kept in its thread (logged; not
    a failure and no owner note)."""
    logger.info(
        "Kept %s in its thread (%s), not posted to Telegram chat %s: the "
        "request's origin turn answers it (request %s)",
        what,
        KEPT_IN_THREAD,
        request.chat_id,
        request.key,
    )


# -- the slot: claim -> send -> settle ----------------------------------------


def _events(request: RoomRequest) -> set[str]:
    """The slot's verified receipt events (``attempt:N``, ``sent:N``, ...)."""
    from django_ergo.bots.policy_review import verify_notice_receipt_row
    from django_ergo.conversation.models import NoticeDeliveryReceipt

    fields = request.receipt()
    rows = NoticeDeliveryReceipt.objects.filter(
        notice_key=fields["notice_key"],
        bot_name=fields["bot_name"],
        kind=ROOM_REPLY_KIND,
        service_request_id="",
    )
    return {
        row.event_key
        for row in rows
        if verify_notice_receipt_row(row, **request.receipt(row.event_key))
    }


def slot_state(request: RoomRequest) -> tuple[str, int]:
    """``(state, attempt)``: ``free``, ``held`` (claimed, not settled: being
    sent, or its outcome is uncertain) or ``sent``."""
    events = _events(request)
    if "" in events:
        return "sent", 0  # a receipt from before the slot had attempts
    attempts = [
        int(event.removeprefix(_CLAIM))
        for event in events
        if event.startswith(_CLAIM) and event.removeprefix(_CLAIM).isdigit()
    ]
    if not attempts:
        return "free", 0
    last = max(attempts)
    if f"{_RELEASED}{last}" in events:
        return "free", last
    if f"{_SENT}{last}" in events:
        return "sent", last
    return "held", last


def claim_room_reply(request: RoomRequest) -> int | None:
    """Durably claim the request's one reply before sending it; the attempt
    number, or None when it is taken.

    Every claimer of the same attempt writes the same bindings (and so the
    same seal), so the table's unique constraint decides between them.
    """
    from django_ergo.bots.policy_review import seal_notice_receipt
    from django_ergo.conversation.models import NoticeDeliveryReceipt

    state, last = slot_state(request)
    if state != "free":
        return None
    attempt = last + 1
    fields = request.receipt(f"{_CLAIM}{attempt}")
    try:
        with transaction.atomic():
            _row, created = NoticeDeliveryReceipt.objects.get_or_create(
                **fields, seal=seal_notice_receipt(**fields)
            )
    except IntegrityError:
        return None
    return attempt if created else None


def settle_room_reply(request: RoomRequest, attempt: int | None, outcome: str) -> None:
    """Settle a claimed attempt: ``sent``; ``released`` (Telegram refused the
    send: nothing was posted, the turn's next text may post); or
    ``uncertain`` (no answer: the attempt stands, nothing resends it)."""
    from django_ergo.bots.policy_review import record_notice_receipt

    if not attempt:
        return
    if outcome == "uncertain":
        logger.warning(
            "Room reply %s (attempt %s) may or may not have posted; not resent",
            request.key,
            attempt,
        )
        return
    prefix = _SENT if outcome == "sent" else _RELEASED
    if prefix == _RELEASED and slot_state(request) != ("held", attempt):
        return
    record_notice_receipt(**request.receipt(f"{prefix}{attempt}"))


def close_room_reply(request: RoomRequest) -> bool:
    """Close a free room reply slot after a tool media delivery so no trailing
    commentary text follows it. No-op when the slot is already held or sent."""
    attempt = claim_room_reply(request)
    if attempt is None:
        return False
    settle_room_reply(request, attempt, "sent")
    return True


# -- handed-off work's notices ------------------------------------------------


def handoff_notice_kept(key: str, target) -> bool:
    """Whether runtime notice ``key`` carries a same-bot handoff's answer to
    a group room, which stays in its thread (queued rows from before this
    rule included), whatever its actor envelope holds (an old alias actor
    without a message id too). A cross-bot answer is not kept: it is the one
    the room asked for, and posts once.

    Decided from the row itself: a ``delegated_reply`` records its issuer and
    the bot that answered (``notice_target["handoff"]``). A row from before
    that is cross-bot only when its thread message still proves it (it
    exists, and went between sessions of two different bots); otherwise it
    is kept (fails closed): a deleted session or thread message never lets a
    same-bot answer reach the room."""
    from django.core.exceptions import ValidationError

    from django_ergo.conversation.models import ThreadMessage

    if not (
        isinstance(key, str)
        and key.startswith(HANDOFF_NOTICE_PREFIXES)
        and is_group_target(target)
    ):
        return False
    if not key.startswith("delegated_reply:"):
        return True
    handoff = target.get("handoff") if isinstance(target, dict) else None
    if isinstance(handoff, dict):
        issuer, answered_by = handoff.get("issuer"), handoff.get("answered_by")
        if isinstance(issuer, str) and isinstance(answered_by, str) and issuer:
            return issuer == answered_by or not answered_by
        return True
    try:
        found = (
            ThreadMessage.objects.filter(pk=key.split(":", 1)[1])
            .values("sender_session__bot_name", "recipient_session__bot_name")
            .first()
        )
    except (ValueError, ValidationError):
        return True
    cross_bot = (
        found is not None
        and bool(found["sender_session__bot_name"])
        and bool(found["recipient_session__bot_name"])
        and found["sender_session__bot_name"] != found["recipient_session__bot_name"]
    )
    return not cross_bot
