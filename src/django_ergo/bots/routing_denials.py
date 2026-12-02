"""Typed, durable records of refused cross-thread sends and forwards.

A refusal deep in the send path (``bots.orchestrator``, ``bots.messaging``)
tags the exception it raises with :func:`mark`; the tool entry points
(``ergo_thread_send``, ``ergo_thread_forward``, ``ergo_message_up``) call
:func:`record` once the tool's own transaction has rolled back, so the record
survives the refusal. Tagging never changes the exception's type, message or
the refusal; recording never raises.

Only identifiers, bot names, the thread argument and the hop count are stored:
never the message, note, title or refusal text.
"""

from __future__ import annotations

import logging

from django.db import transaction

from django_ergo.conversation.models import RoutingDenialKind

logger = logging.getLogger(__name__)

ATTRIBUTE = "_ergo_routing_denial"
MIGRATION = "0068_routing_denial"
THREAD_MAX = 128


def mark(exc: BaseException, kind: str, **fields) -> BaseException:
    """Tag ``exc`` as a routing denial of ``kind`` and return it.

    The first tag wins: an outer handler re-raising a tagged refusal keeps its
    original kind. ``fields``: ``target_session`` (a session or id) and
    ``hop_count``."""
    if getattr(exc, ATTRIBUTE, None) is None:
        setattr(exc, ATTRIBUTE, {"kind": RoutingDenialKind(kind).value, **fields})
    return exc


def _saved_session_id(value):
    """An existing session's id, or None (an unsaved probe or a destination the
    refused transaction rolled back)."""
    from django_ergo.conversation.models import ConversationSession

    pk = getattr(value, "pk", value)
    if not pk:
        return None
    return pk if ConversationSession.objects.filter(pk=pk).exists() else None


def record(ctx, tool_name: str, exc: BaseException, *, bot: str, thread: str) -> None:
    """Store one RoutingDenial for a tagged refusal; untagged errors are ignored.

    Call it outside the tool's transaction. Errors are logged by type only (an
    exception can carry private input) and swallowed."""
    info = getattr(exc, ATTRIBUTE, None)
    if not info:
        return
    try:
        from django_ergo.conversation.models import RoutingDenial

        hops = info.get("hop_count")
        with transaction.atomic():
            RoutingDenial.objects.create(
                kind=info["kind"],
                tool_name=tool_name[:64],
                source_session=ctx.session,
                source_bot=ctx.bot.name[:100],
                target_bot=str(bot or ctx.bot.name)[:100],
                target_thread=str(thread or "").strip()[:THREAD_MAX],
                target_session_id=_saved_session_id(info.get("target_session")),
                hop_count=hops if isinstance(hops, int) and hops >= 0 else None,
            )
    except Exception as error:  # noqa: BLE001 - recording never fails the tool
        logger.warning("Could not record a routing denial (%s)", type(error).__name__)
