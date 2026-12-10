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
- Its one text reply is a slot: every text post to the room on the request's
  behalf, whatever produces it, claims the slot first, then sends, then
  settles it (``claim_room_reply`` / ``settle_room_reply``). The slot is a
  series of append-only ``NoticeDeliveryReceipt`` rows (kind ``room_reply``):
  ``attempt:N`` claims it, ``sent:N`` records the post, ``released:N`` gives
  it back after a send that definitively failed (Telegram refused it, the
  handoff failed, the notice was suppressed), so the next viable reply can
  post. A send with no answer (a timeout) leaves ``attempt:N`` standing: the
  outcome is uncertain, nothing resends it and nothing else posts.
- The origin turn (the call that answers that Telegram message itself) owns
  the reply: its first text post, or its final reply. A second text post of
  that turn is refused, and its final reply after a text post is superseded
  (kept in the session).
- Work the request handed off (a same-bot forward or new_work thread, what
  they delegate on, their worker results, a thread reply returning into the
  room session) answers in its thread. It posts to the room only as the
  request's one reply, once the origin turn has finished without replying
  there (``handoff_decision``). An answer that arrives while the origin turn
  is still running is deferred (a ``TelegramNotice`` in state ``deferred``)
  and the earliest one posts if the origin finishes without room text
  (``resolve_deferred``).
- An approval decision is its own request: the completion after a decision
  gets one reply, keyed to the decision (``RoomRequest.decision``).
- Unchanged: a cross-bot handoff's answer (the user asked for that bot's
  answer, which the issuing bot cannot relay otherwise; one post per
  handoff, never repeated), requested files and media, approval prompts,
  DMs and private chats.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from dataclasses import replace

from django.db import IntegrityError
from django.db import transaction

logger = logging.getLogger(__name__)

ROOM_REPLY_KIND = "room_reply"
# StructuredCall.metadata: the Telegram plugin's per-call send ledger
# (``plugins.telegram.DELIVERIES_KEY``).
CALL_DELIVERIES_KEY = "telegram_deliveries"
# TelegramNotice.notice for a handoff's answer waiting on its origin turn.
DEFERRED_NOTICE = "deferred"
# ``plugins.telegram.SUPPRESSED_NOTICE``: settled, never posted (kept in its thread).
SUPPRESSED_NOTICE = "suppressed"
# TelegramNotice.notice_target keys of a slot-gated notice.
REQUEST_TARGET_KEY = "room_request"
ATTEMPT_TARGET_KEY = "room_reply_attempt"
ROOM_REPLY_REFUSAL = (
    "This room request already has its reply; put everything in one message. "
    "Files and media can still be sent."
)
HANDOFF_REFUSAL = (
    "This room request is answered by the turn it started, or already has its "
    "reply. Answer in this thread; files and media can still be sent."
)
# One Telegram message (its limit is 4096 characters).
ROOM_TEXT_LIMIT = 4096
ROOM_TEXT_CUT = "\n\n(full reply in the thread)"

_CLAIM = "attempt:"
_SENT = "sent:"
_RELEASED = "released:"


def bound_room_text(text: str, limit: int = ROOM_TEXT_LIMIT) -> str:
    """One room reply is one Telegram message: cut to the limit with a note."""
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: limit - len(ROOM_TEXT_CUT)].rstrip() + ROOM_TEXT_CUT


@dataclass(frozen=True)
class RoomRequest:
    """An authenticated Telegram message in a group room, by its issuing bot."""

    bot_name: str
    chat_id: int  # the room's chat, where replies go
    message_id: int  # in ``source_chat_id``
    room_id: str | None = None
    source_chat_id: int | None = None  # the chat the message is in (an alias)
    decision: str = ""  # an approval decision's own reply

    @property
    def key(self) -> str:
        chat = self.source_chat_id if self.source_chat_id is not None else self.chat_id
        key = f"{ROOM_REPLY_KIND}:{chat}:{self.message_id}"
        if self.decision:
            digest = hashlib.sha256(self.decision.encode()).hexdigest()[:16]
            key += f":d{digest}"
        return key

    @property
    def original(self) -> RoomRequest:
        return replace(self, decision="")

    def receipt(self, event_key: str = "") -> dict:
        return {
            "bot_name": self.bot_name,
            "kind": ROOM_REPLY_KIND,
            "notice_key": self.key,
            "event_key": event_key,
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
    source_chat_id = _int(actor.get("source_chat_id"))
    if message_id is None:
        # A legacy room alias: the message is in its source chat.
        message_id = _int(actor.get("source_message_id"))
    bot_name = str(actor.get("bot_name") or "")
    if chat_id is None or chat_id >= 0 or message_id is None or not bot_name:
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


def call_room_request(  # noqa: PLR0911
    call, session=None
) -> tuple[RoomRequest | None, bool]:
    """``(request, is_origin)``: the room request ``call`` works for, and
    whether it is that request's origin turn (started by the Telegram message,
    not by a thread message). Service, scheduled and unverified work has none.
    A call resumed after an approval decision answers that decision."""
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
    if meta.get("thread_message"):
        return request, False
    if session is not None and call.session_id != session.pk:
        return request, False
    if request.room_id and session is not None:
        if (session.metadata or {}).get("telegram_room") != request.room_id:
            return request, False
    if decision := _decision(_fresh_metadata(call)):
        request = replace(request, decision=decision)
    return request, True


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
    """The room request ``call`` answers itself, if it is its origin turn."""
    request, is_origin = call_room_request(call, session)
    return request if is_origin else None


def targets_request(request: RoomRequest, target) -> bool:
    """Whether a post to ``target`` (a reply target dict or chat id) lands in
    the request's own room."""
    chat_id = target.get("chat_id") if isinstance(target, dict) else target
    return str(chat_id) == str(request.chat_id)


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


def has_room_reply(request: RoomRequest) -> bool:
    """Whether the request's reply is taken (posted, being posted, or uncertain)."""
    return slot_state(request)[0] != "free"


def claim_room_reply(request: RoomRequest) -> int | None:
    """Durably claim the request's one reply before sending it; the attempt
    number, or None when it is taken. Joins the caller's transaction (claim
    and outbox row together).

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
    """Settle a claimed attempt: ``sent``; ``released`` (the send definitively
    failed: nothing was posted, the next viable reply may post); or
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


def holds_room_reply(request: RoomRequest, attempt) -> bool:
    """Whether ``attempt`` is the slot's open claim (its holder may send)."""
    return bool(attempt) and slot_state(request) == ("held", attempt)


# -- handed-off work ----------------------------------------------------------


def _origin_calls(request: RoomRequest):
    from django.db.models import Q

    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import StructuredCall

    actor = "metadata__telegram_actor__"
    if request.source_chat_id is not None:
        match = Q(
            **{
                f"{actor}source_chat_id": request.source_chat_id,
                f"{actor}source_message_id": request.message_id,
            }
        )
    else:
        match = Q(
            **{
                f"{actor}chat_id": request.chat_id,
                f"{actor}message_id": request.message_id,
            }
        )
    calls = (
        StructuredCall.objects.filter(match, session__bot_name=request.bot_name)
        .exclude(metadata__has_key="thread_message")
        .exclude(metadata__has_key="service_actor")
    )
    if request.room_id:
        rooms = ConversationSession.objects.filter(
            bot_name=request.bot_name, metadata__telegram_room=request.room_id
        ).values("pk")
        calls = calls.filter(session__in=rooms)
    return calls.select_related("session")


def _call_posted(call, request: RoomRequest) -> bool:
    """Whether ``call`` posted room text by its own ledgers (turns from before
    the slot existed): its final reply, or a tool's text to this room."""
    state = ((call.metadata or {}).get(CALL_DELIVERIES_KEY) or {}).get("reply") or {}
    if state.get("state") in ("sending", "sent", "uncertain"):
        return True
    sent = (call.session.metadata or {}).get("telegram_sent") or []
    return any(
        str(item.get("call_id") or "") == str(call.pk)
        and item.get("kind") == "text"
        and str(item.get("chat_id")) == str(request.chat_id)
        for item in sent
        if isinstance(item, dict)
    )


def handoff_decision(request: RoomRequest) -> tuple[str, str]:
    """For a room post by work the request handed off (never its origin turn):
    ``("claim", "")`` when it may be the request's one reply, ``("defer",
    why)`` while the origin turn still runs (it answers the request itself),
    ``("kept", why)`` once the request has its reply."""
    from django_ergo.conversation.models import StructuredCallStatus

    if has_room_reply(request):
        return "kept", "the request already has its room reply"
    running = False
    for call in _origin_calls(request.original):
        if _call_posted(call, request):
            return "kept", "its origin turn already replied there"
        if call.status in (
            StructuredCallStatus.IN_PROGRESS,
            StructuredCallStatus.AWAITING_APPROVAL,
        ):
            running = True
    if running:
        return "defer", "its origin turn is still answering it"
    return "claim", ""


def claim_handoff_reply(request: RoomRequest, *, what: str = "") -> int | None:
    """Claim the request's reply for handed-off work posting now (no outbox):
    the attempt, or None (logged) when it must stay in its thread."""
    decision, why = handoff_decision(request)
    attempt = claim_room_reply(request) if decision == "claim" else None
    if attempt is None:
        logger.info(
            "Kept %s in its thread, not posted to Telegram chat %s: %s (request %s)",
            what or "a handoff's answer",
            request.chat_id,
            why or "the request already has its room reply",
            request.key,
        )
    return attempt


def gated_target(request: RoomRequest, target: dict, attempt: int | None) -> dict:
    """A notice target carrying its request (and claimed attempt)."""
    out = {**target, REQUEST_TARGET_KEY: request.key}
    if attempt:
        out[ATTEMPT_TARGET_KEY] = attempt
    return out


def record_handoff_reply(  # noqa: PLR0913
    plugin,
    request: RoomRequest,
    key: str,
    target: dict,
    text: str,
    *,
    kind: str,
) -> tuple[str, dict, str] | None:
    """Record handed-off work's answer for the room, claim and outbox row in
    one transaction; what to post now, if anything.

    The request's one reply: recorded ``due`` holding the claimed attempt.
    The origin turn still running: recorded ``deferred`` (``resolve_deferred``
    posts the earliest when it finishes without room text). Otherwise kept in
    its thread (nothing recorded). A notice recorded earlier (a replay) is
    posted only while it is due and holds the slot.
    """
    from django_ergo.conversation.models import TelegramNotice

    with transaction.atomic():
        live = TelegramNotice.objects.select_for_update().filter(notice_key=key).first()
        if live is not None:
            row_target = dict(live.notice_target or {})
            if live.notice == "due" and holds_room_reply(
                request, row_target.get(ATTEMPT_TARGET_KEY)
            ):
                return key, row_target, live.text
            return None
        decision, why = handoff_decision(request)
        attempt = claim_room_reply(request) if decision == "claim" else None
        if decision == "kept" or (decision == "claim" and attempt is None):
            logger.info(
                "Kept %s in its thread, not posted to Telegram chat %s: %s "
                "(request %s)",
                key,
                request.chat_id,
                why or "the request already has its room reply",
                request.key,
            )
            return None
        plugin.record_notice(
            key, gated_target(request, target, attempt), text, kind=kind
        )
        row = TelegramNotice.objects.get(notice_key=key)
        if decision == "defer":
            row.notice = DEFERRED_NOTICE
            row.save(update_fields=["notice", "updated_at"])
            logger.info("Deferred %s: %s (request %s)", key, why, request.key)
            return None
        return key, dict(row.notice_target or {}), row.text


def resolve_deferred(bot_name: str, request_key: str = "") -> list[tuple]:
    """Settle deferred handoff answers whose origin turn has finished: the
    earliest of a request's becomes its one reply (``due``, holding the
    claim) when the origin left the room without text, the rest stay in their
    threads (``suppressed``). ``request_key`` limits it to one request.
    Returns ``(key, target, text)`` to post now."""
    from django.utils import timezone

    from django_ergo.bots.messaging import origin_failure
    from django_ergo.conversation.models import TelegramNotice

    rows = TelegramNotice.objects.filter(bot_name=bot_name, notice=DEFERRED_NOTICE)
    if request_key:
        rows = rows.filter(**{f"notice_target__{REQUEST_TARGET_KEY}": request_key})
    keys = list(
        rows.values_list(f"notice_target__{REQUEST_TARGET_KEY}", flat=True).distinct()
    )
    out = []
    for key in keys:
        with transaction.atomic():
            waiting = list(
                TelegramNotice.objects.select_for_update()
                .filter(
                    bot_name=bot_name,
                    notice=DEFERRED_NOTICE,
                    **{f"notice_target__{REQUEST_TARGET_KEY}": key},
                )
                .order_by("created_at", "pk")
            )
            request = _request_for_notice(waiting[0].notice_key) if waiting else None
            if request is None:
                continue
            decision, _why = handoff_decision(request)
            if decision == "defer":
                continue
            first = None
            for row in waiting:
                if first is None and not origin_failure(_notice_ref(row.notice_key))[0]:
                    first = row
            attempt = claim_room_reply(request) if decision == "claim" else None
            now = timezone.now()
            for row in waiting:
                if row is first and attempt:
                    row.notice = "due"
                    row.notice_target = gated_target(
                        request, dict(row.notice_target or {}), attempt
                    )
                    row.save(update_fields=["notice", "notice_target", "updated_at"])
                    out.append((row.notice_key, dict(row.notice_target), row.text))
                else:
                    row.notice = SUPPRESSED_NOTICE
                    row.notice_at = now
                    row.save(update_fields=["notice", "notice_at", "updated_at"])
                    logger.info(
                        "Kept deferred %s in its thread (request %s)",
                        row.notice_key,
                        request.key,
                    )
    return out


def _notice_ref(key: str) -> str:
    return key.split(":", 1)[1] if ":" in key else ""


def _request_for_notice(key: str) -> RoomRequest | None:
    """The room request a handed-off work notice is gated by, if any: a
    same-bot ``delegated_reply:<thread message>`` or a ``room_handoff:<call>``."""
    from django.core.exceptions import ValidationError

    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.models import ThreadMessage

    ref = _notice_ref(key)
    try:
        if key.startswith("delegated_reply:"):
            found = (
                ThreadMessage.objects.filter(pk=ref)
                .values(
                    "metadata",
                    "sender_session__bot_name",
                    "recipient_session__bot_name",
                )
                .first()
            )
            if found is None or (
                found["sender_session__bot_name"]
                != found["recipient_session__bot_name"]
            ):
                return None  # a cross-bot answer: the one asked for
            return room_request(envelope_from_metadata(found["metadata"]))
        if key.startswith(f"{HANDOFF_NOTICE_KIND}:"):
            meta = (
                StructuredCall.objects.filter(pk=ref)
                .values_list("metadata", flat=True)
                .first()
            )
            return call_room_request_meta(meta)
    except (ValueError, ValidationError):
        return None
    return None


def call_room_request_meta(meta) -> RoomRequest | None:
    from django_ergo.bots.policy_review import envelope_from_metadata

    if not isinstance(meta, dict):
        return None
    return room_request(envelope_from_metadata(meta))


HANDOFF_NOTICE_KIND = "room_handoff"  # a handed-off turn's answer, by call


def request_for_notice(key: str) -> RoomRequest | None:
    """``_request_for_notice`` for callers outside this module."""
    return _request_for_notice(key)


def gated_notice_ready(key: str, target: dict) -> tuple[RoomRequest | None, int | None]:
    """Before a slot-gated notice posts (the sweep included): ``(request,
    attempt)`` it may post under, claiming the slot now for a row recorded
    without one; ``(request, None)`` when it must stay in its thread;
    ``(None, None)`` for a notice the slot does not gate."""
    from django_ergo.conversation.models import TelegramNotice

    if not isinstance(target, dict):
        return None, None
    request = _request_for_notice(key)
    if request is None:
        return None, None
    attempt = target.get(ATTEMPT_TARGET_KEY)
    if attempt:
        return request, attempt if holds_room_reply(request, attempt) else None
    with transaction.atomic():
        row = TelegramNotice.objects.select_for_update().filter(notice_key=key).first()
        if row is None:
            return request, None
        decision, _why = handoff_decision(request)
        attempt = claim_room_reply(request) if decision == "claim" else None
        if attempt:
            row.notice_target = gated_target(
                request, dict(row.notice_target or {}), attempt
            )
            row.save(update_fields=["notice_target", "updated_at"])
            target.update(row.notice_target)
    return request, attempt
