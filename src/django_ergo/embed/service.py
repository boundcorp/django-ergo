"""Submit, status, history and stop: the host-authorized service boundary.

Every function takes the host's ``principal`` first and resolves it through the
host hooks before it touches a row. Conversations are looked up inside the
caller's tenant, then authorized; a wrong tenant, a wrong owner and a missing
id all raise ``NotFound``.
"""

from __future__ import annotations

import logging
import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from django_ergo.embed.host import Conflict
from django_ergo.embed.host import InvalidRequest
from django_ergo.embed.host import NotFound
from django_ergo.embed.host import check
from django_ergo.embed.host import get_host
from django_ergo.embed.host import resolve_scope
from django_ergo.embed.models import ACTIVE_STATUSES
from django_ergo.embed.models import EmbedConversation
from django_ergo.embed.models import EmbedMessage
from django_ergo.embed.models import EmbedTurn
from django_ergo.embed.models import MessageRole
from django_ergo.embed.models import TurnStatus

logger = logging.getLogger(__name__)

REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
KEY = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
MAX_PAGE = 100


def _limit(name: str, default: int) -> int:
    return int(getattr(settings, "ERGO_EMBED", {}).get(name, default))


def _clamp(limit) -> int:
    try:
        limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise InvalidRequest("limit must be an integer") from exc
    return max(1, min(limit, MAX_PAGE))


def _cursor(value) -> int:
    try:
        value = int(value or 0)
    except (TypeError, ValueError) as exc:
        raise InvalidRequest("cursor must be an integer") from exc
    if value < 0:
        raise InvalidRequest("cursor must not be negative")
    return value


def _get_conversation(host, principal, conversation_id, action, *, lock=False):
    scope = resolve_scope(host, principal)
    qs = EmbedConversation.objects.filter(tenant=scope.tenant)
    if lock:
        qs = qs.select_for_update()
    try:
        conversation = qs.get(pk=conversation_id)
    except (
        EmbedConversation.DoesNotExist,
        ValidationError,
        ValueError,
        TypeError,
    ) as exc:
        raise NotFound from exc
    check(host, principal, action, conversation)
    return conversation


def turn_view(turn: EmbedTurn) -> dict:
    return {
        "id": str(turn.id),
        "conversation_id": str(turn.conversation_id),
        "seq": turn.seq,
        "status": turn.status,
        "error": (
            {"code": turn.error_code, "message": turn.error_message}
            if turn.error_code
            else None
        ),
        "created_at": turn.created_at.isoformat(),
        "finished_at": turn.finished_at.isoformat() if turn.finished_at else None,
    }


def create_conversation(principal, *, engine_ref: str, runtime_ref: str = "") -> dict:
    """``runtime_ref`` is accepted for compatibility but must be empty.

    The runtime pointer is set only by the worker from the engine's own result;
    a caller-chosen value could attach another user's runtime session.
    """
    host = get_host()
    scope = resolve_scope(host, principal)
    check(host, principal, "create", None)
    if runtime_ref:
        raise InvalidRequest("runtime_ref cannot be chosen by the caller")
    # Only a ref into the host allowlist is stored; there is no kwargs field.
    if not isinstance(engine_ref, str) or not REF.match(engine_ref):
        raise InvalidRequest("invalid engine_ref")
    if engine_ref not in host.engines():
        raise InvalidRequest("unknown engine_ref")
    conversation = EmbedConversation.objects.create(
        tenant=scope.tenant,
        owner=scope.owner,
        engine_ref=engine_ref,
        runtime_ref="",
    )
    return {"id": str(conversation.id), "engine_ref": engine_ref}


def submit_turn(
    principal, conversation_id, message: str, *, idempotency_key: str = ""
) -> dict:
    """Queue a turn and enqueue it after commit. Never runs the engine."""
    host = get_host()
    if not isinstance(message, str) or not message.strip():
        raise InvalidRequest("message is required")
    if len(message) > _limit("MAX_MESSAGE_CHARS", 8000):
        raise InvalidRequest("message too long")
    if idempotency_key is None:
        idempotency_key = ""
    if not isinstance(idempotency_key, str) or (
        idempotency_key and not KEY.match(idempotency_key)
    ):
        raise InvalidRequest("invalid idempotency key")
    with transaction.atomic():
        conversation = _get_conversation(
            host, principal, conversation_id, "submit", lock=True
        )
        if idempotency_key:
            existing = conversation.turns.filter(
                idempotency_key=idempotency_key
            ).first()
            if existing:
                return _replay(existing, message)
        if conversation.engine_ref not in host.engines():
            raise Conflict("engine no longer available")
        seq = (conversation.turns.aggregate(m=Max("seq"))["m"] or 0) + 1
        try:
            with transaction.atomic():
                turn = EmbedTurn.objects.create(
                    conversation=conversation,
                    seq=seq,
                    idempotency_key=idempotency_key,
                )
        except IntegrityError as exc:
            # A racing submit won the single active slot (or the key).
            if idempotency_key:
                existing = conversation.turns.filter(
                    idempotency_key=idempotency_key
                ).first()
                if existing:
                    return _replay(existing, message)
            raise Conflict("a turn is already in progress") from exc
        EmbedMessage.objects.create(
            conversation=conversation,
            turn=turn,
            role=MessageRole.USER,
            text=message,
        )
        turn_id = str(turn.id)
        transaction.on_commit(lambda: enqueue_turn(host, turn_id))
    return turn_view(turn)


def _replay(turn: EmbedTurn, message: str) -> dict:
    sent = turn.messages.filter(role=MessageRole.USER).values_list("text", flat=True)
    if message not in list(sent):
        raise Conflict("idempotency key reused with a different message")
    return turn_view(turn)


def enqueue_turn(host, turn_id: str) -> None:
    """Best effort: a failed hand-off leaves the turn queued for the sweep."""
    try:
        host.enqueue(turn_id)
    except Exception as exc:
        logger.error(
            "embed enqueue failed (%s); turn stays queued for dispatch_queued",
            type(exc).__name__,
        )


def turn_status(principal, conversation_id, turn_id) -> dict:
    host = get_host()
    conversation = _get_conversation(host, principal, conversation_id, "status")
    try:
        turn = conversation.turns.get(pk=turn_id)
    except (EmbedTurn.DoesNotExist, ValidationError, ValueError, TypeError) as exc:
        raise NotFound from exc
    return turn_view(turn)


def list_turns(principal, conversation_id, *, after_seq=0, limit=20) -> dict:
    host = get_host()
    conversation = _get_conversation(host, principal, conversation_id, "status")
    limit = _clamp(limit)
    rows = list(
        conversation.turns.filter(seq__gt=_cursor(after_seq)).order_by("seq")[
            : limit + 1
        ]
    )
    page = rows[:limit]
    return {
        "turns": [turn_view(t) for t in page],
        "next_cursor": page[-1].seq if len(rows) > limit else None,
    }


def history(principal, conversation_id, *, after=0, limit=50) -> dict:
    """Messages after cursor ``after`` (a message id), oldest first."""
    host = get_host()
    conversation = _get_conversation(host, principal, conversation_id, "history")
    limit = _clamp(limit)
    rows = list(
        conversation.messages.filter(id__gt=_cursor(after)).order_by("id")[: limit + 1]
    )
    page = rows[:limit]
    return {
        "messages": [
            {
                "id": m.id,
                "turn_id": str(m.turn_id),
                "role": m.role,
                "text": m.text,
                "partial": m.partial,
                "created_at": m.created_at.isoformat(),
            }
            for m in page
        ],
        "next_cursor": page[-1].id if page else _cursor(after),
        "has_more": len(rows) > limit,
    }


def request_stop(principal, conversation_id, turn_id) -> dict:
    """Idempotent. A queued turn stops at once; a running one is asked to."""
    host = get_host()
    with transaction.atomic():
        conversation = _get_conversation(host, principal, conversation_id, "stop")
        try:
            turn = conversation.turns.get(pk=turn_id)
        except (EmbedTurn.DoesNotExist, ValidationError, ValueError, TypeError) as exc:
            raise NotFound from exc
        now = timezone.now()
        turns = EmbedTurn.objects.filter(pk=turn.pk)
        stopped = turns.filter(status=TurnStatus.QUEUED).update(
            status=TurnStatus.STOPPED, finished_at=now
        )
        if not stopped:
            turns.filter(status=TurnStatus.RUNNING).update(
                status=TurnStatus.STOP_REQUESTED
            )
        turn.refresh_from_db()
    return turn_view(turn)


__all__ = [
    "ACTIVE_STATUSES",
    "create_conversation",
    "history",
    "list_turns",
    "request_stop",
    "submit_turn",
    "turn_status",
]
