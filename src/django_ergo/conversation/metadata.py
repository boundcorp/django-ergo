"""Concurrency-safe writes of conversation metadata."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

from django.db import transaction

from django_ergo.conversation.models import ConversationSession

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable

LEDGER_KEY = "eta_drift"


def _is_persisted_session(session) -> bool:
    return (
        session is not None and session.pk is not None and not session._state.adding  # noqa: SLF001
    )


def update_metadata(
    session,
    *,
    updates: dict[str, Any] | None = None,
    remove: Iterable[str] = (),
    mutate: Callable[[dict[str, Any]], Any] | None = None,
    update_fields: list[str] | None = None,
) -> bool:
    """Atomically merge key-scoped changes into ``session.metadata``.

    Acquires ``FOR NO KEY UPDATE`` on the session row so concurrent child-table
    FK inserts do not block, applies only the caller's target keys onto the
    locked metadata dict, saves the requested fields, and refreshes
    ``session.metadata``. Returns ``False`` without raising if ``session`` is
    unsaved, deleted, or ``mutate`` explicitly returns ``False``.
    """
    if not _is_persisted_session(session):
        return False
    with transaction.atomic():
        locked = (
            ConversationSession.objects.select_for_update(no_key=True)
            .filter(pk=session.pk)
            .first()
        )
        if locked is None:
            return False
        metadata = dict(locked.metadata or {})
        if updates:
            metadata.update(updates)
        for key in remove:
            metadata.pop(key, None)
        if mutate is not None and mutate(metadata) is False:
            return False
        fields = list(update_fields) if update_fields is not None else ["metadata"]
        if "metadata" not in fields:
            fields.append("metadata")
        session.metadata = metadata
        session.save(update_fields=fields)
    return True


def save_other_metadata(session, *, update_fields=None) -> bool:
    """Save a caller's metadata snapshot while preserving the locked drift ledger.

    Prefer :func:`update_metadata` for key-scoped atomic updates. Retained as a
    safe fallback that guards unsaved/deleted sessions and uses
    ``FOR NO KEY UPDATE``.
    """
    if not _is_persisted_session(session):
        return False
    with transaction.atomic():
        locked = (
            ConversationSession.objects.select_for_update(no_key=True)
            .filter(pk=session.pk)
            .first()
        )
        if locked is None:
            return False
        metadata = dict(session.metadata or {})
        metadata.pop(LEDGER_KEY, None)
        if LEDGER_KEY in (locked.metadata or {}):
            metadata[LEDGER_KEY] = locked.metadata[LEDGER_KEY]
        session.metadata = metadata
        session.save(update_fields=update_fields or ["metadata"])
    return True
