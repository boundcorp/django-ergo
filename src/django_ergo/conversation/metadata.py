"""Concurrency-safe writes of conversation metadata."""

from django.db import transaction

from django_ergo.conversation.models import ConversationSession

LEDGER_KEY = "eta_drift"


def save_other_metadata(session, *, update_fields=None):
    """Save a caller's metadata snapshot while preserving the locked drift ledger.

    Callers that make independent metadata changes must use this helper rather
    than writing their stale whole-field snapshot over the session row.
    """
    with transaction.atomic():
        locked = ConversationSession.objects.select_for_update().get(pk=session.pk)
        metadata = dict(session.metadata or {})
        metadata.pop(LEDGER_KEY, None)
        if LEDGER_KEY in (locked.metadata or {}):
            metadata[LEDGER_KEY] = locked.metadata[LEDGER_KEY]
        session.metadata = metadata
        session.save(update_fields=update_fields or ["metadata"])
