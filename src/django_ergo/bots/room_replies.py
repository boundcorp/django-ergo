"""One bot reply per authenticated Telegram group-room request.

Incident 2026-12-10 02:12Z (Storytime QA room, call 2cdc0e6a): one tagged
request got four bot messages. The turn answered it (message 72), then the
two threads it forwarded to each posted their own final answer
(``delegated_reply``), and the new B1 thread posted again when the B2 thread
answered its sub-request (``after_turn``'s origin-bound reply path).

The rule, for group rooms and topics only (a negative chat id):

- The request is the verified actor's Telegram message: the issuing bot,
  chat and message id from ``telegram_actor`` (``RoomRequest``). Its one
  reply is a durable ``NoticeDeliveryReceipt`` (kind ``room_reply``), taken
  once (``claim_room_reply``) by whichever post goes first.
- The origin turn (the call that answers that Telegram message itself) owns
  the reply: its first text post, or its final reply. A second text post of
  that turn is refused, and its final reply after a text post is superseded
  (kept in the session).
- Work the turn handed to another chat or thread of the same bot (a one-way
  forward, a new_work thread, and what they delegate on) answers in its
  thread. It posts to the room only when the origin turn has finished
  without replying there (``handoff_may_reply``), and then only once.
- Unchanged: a cross-bot handoff's answer (the user asked for that bot's
  answer, which the issuing bot cannot relay otherwise; one post per
  handoff), files and media a thread sends on purpose (requested assets),
  worker and scheduled results, approval prompts, DMs and private chats.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from django.db import IntegrityError
from django.db import transaction

logger = logging.getLogger(__name__)

ROOM_REPLY_KIND = "room_reply"
# StructuredCall.metadata: the Telegram plugin's per-call send ledger
# (``plugins.telegram.DELIVERIES_KEY``).
CALL_DELIVERIES_KEY = "telegram_deliveries"
ROOM_REPLY_REFUSAL = (
    "This room request already has its reply; put everything in one message. "
    "Files and media can still be sent."
)


@dataclass(frozen=True)
class RoomRequest:
    """An authenticated Telegram message in a group room, by its issuing bot."""

    bot_name: str
    chat_id: int
    message_id: int
    room_id: str | None = None

    @property
    def key(self) -> str:
        return f"{ROOM_REPLY_KIND}:{self.chat_id}:{self.message_id}"

    def receipt(self) -> dict:
        return {
            "bot_name": self.bot_name,
            "kind": ROOM_REPLY_KIND,
            "notice_key": self.key,
            "event_key": "",
            "call_id": "",
            "service_request_id": "",
        }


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
    bot_name = str(actor.get("bot_name") or "")
    if chat_id is None or chat_id >= 0 or message_id is None or not bot_name:
        return None
    return RoomRequest(
        bot_name=bot_name,
        chat_id=chat_id,
        message_id=message_id,
        room_id=actor.get("room_id") or None,
    )


def origin_room_request(call, session=None) -> RoomRequest | None:
    """The room request ``call`` answers itself, if it is that request's origin
    turn: started by the Telegram message, not by a thread message, a
    schedule, a worker event or a service request."""
    from django_ergo.bots.policy_review import envelope_from_metadata

    if call is None or getattr(call, "pk", None) is None:
        return None
    meta = call.metadata or {}
    if meta.get("thread_message") or "service_actor" in meta:
        return None
    if session is not None and call.session_id != session.pk:
        return None
    request = room_request(envelope_from_metadata(meta))
    if request is None:
        return None
    if request.room_id:
        room = (session.metadata or {}) if session is not None else None
        if room is not None and room.get("telegram_room") != request.room_id:
            return None
    return request


def targets_request(request: RoomRequest, target) -> bool:
    """Whether a post to ``target`` (a reply target dict or chat id) lands in
    the request's own room."""
    chat_id = target.get("chat_id") if isinstance(target, dict) else target
    return str(chat_id) == str(request.chat_id)


def has_room_reply(request: RoomRequest) -> bool:
    from django_ergo.bots.policy_review import has_verified_notice_receipt

    return has_verified_notice_receipt(**request.receipt())


def claim_room_reply(request: RoomRequest) -> bool:
    """Durably take the request's one room reply; False when it is taken.

    The receipt's bindings (and so its seal) are the same for every claimer,
    so the table's unique constraint decides between concurrent claims.
    """
    from django_ergo.bots.policy_review import seal_notice_receipt
    from django_ergo.conversation.models import NoticeDeliveryReceipt

    if has_room_reply(request):
        return False
    fields = request.receipt()
    try:
        with transaction.atomic():
            _row, created = NoticeDeliveryReceipt.objects.get_or_create(
                **fields, seal=seal_notice_receipt(**fields)
            )
    except IntegrityError:
        return False
    return created


def _origin_calls(request: RoomRequest):
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import StructuredCall

    calls = StructuredCall.objects.filter(
        session__bot_name=request.bot_name,
        metadata__telegram_actor__chat_id=request.chat_id,
        metadata__telegram_actor__message_id=request.message_id,
    ).exclude(metadata__has_key="thread_message")
    if request.room_id:
        rooms = ConversationSession.objects.filter(
            bot_name=request.bot_name, metadata__telegram_room=request.room_id
        ).values("pk")
        calls = calls.filter(session__in=rooms)
    return calls.select_related("session")


def _call_posted(call) -> bool:
    """Whether ``call`` posted to Telegram by its own ledgers (turns from before
    the receipt existed): its final reply, or a tool's text or media."""
    state = ((call.metadata or {}).get(CALL_DELIVERIES_KEY) or {}).get("reply") or {}
    if state.get("state") in ("sending", "sent", "uncertain"):
        return True
    sent = (call.session.metadata or {}).get("telegram_sent") or []
    return any(str(item.get("call_id") or "") == str(call.pk) for item in sent)


def handoff_may_reply(env: dict | None, *, what: str = "") -> bool:
    """For a post to a group room made by work a request handed off (never by
    its origin turn): whether it may be the request's one reply, claimed now.

    Not while the origin turn still runs (it answers the request itself) or
    once it, or an earlier handoff, has posted. Without an authenticated
    group-room request the rule does not apply (True).
    """
    from django_ergo.conversation.models import StructuredCallStatus

    request = room_request(env)
    if request is None:
        return True
    why = ""
    if has_room_reply(request):
        why = "the request already has its room reply"
    else:
        for call in _origin_calls(request):
            if call.status in (
                StructuredCallStatus.IN_PROGRESS,
                StructuredCallStatus.AWAITING_APPROVAL,
            ):
                why = "its origin turn is still answering it"
                break
            if _call_posted(call):
                why = "its origin turn already replied there"
                break
    if not why and claim_room_reply(request):
        return True
    logger.info(
        "Kept %s in its thread, not posted to Telegram chat %s: %s (request %s)",
        what or "a handoff's answer",
        request.chat_id,
        why or "the request already has its room reply",
        request.key,
    )
    return False
