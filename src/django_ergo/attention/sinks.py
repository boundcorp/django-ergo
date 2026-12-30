from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol
from typing import runtime_checkable

from django.db import transaction

from django_ergo.attention.types import URGENCY_ORDER

if TYPE_CHECKING:
    from collections.abc import Collection

logger = logging.getLogger(__name__)


@runtime_checkable
class AttentionSink(Protocol):
    """Protocol for pluggable attention item notification sinks."""

    def notify(self, event: str, item: Any) -> None:
        """Handle a lifecycle ``event`` for ``item``."""


@dataclass(frozen=True)
class SinkFilter:
    """Declarative filter controlling which events a sink receives."""

    min_urgency: str | None = None
    urgencies: Collection[str] | None = None
    kinds: Collection[str] | None = None
    scopes: Collection[str] | None = None
    scope_prefixes: Collection[str] | None = None
    stages: Collection[str] | None = None
    events: Collection[str] | None = None

    def matches(self, event: str, item: Any) -> bool:
        """Return whether ``(event, item)`` satisfies every configured filter."""
        if (
            (self.events is not None and event not in self.events)
            or (self.stages is not None and item.stage not in self.stages)
            or (self.kinds is not None and item.kind not in self.kinds)
            or (self.urgencies is not None and item.urgency not in self.urgencies)
        ):
            return False
        if self.min_urgency is not None:
            min_rank = URGENCY_ORDER.get(self.min_urgency, 0)
            item_rank = URGENCY_ORDER.get(item.urgency, 0)
            if item_rank < min_rank:
                return False
        if self.scopes is not None or self.scope_prefixes is not None:
            return self._matches_scope(getattr(item, "scope", "") or "")
        return True

    def _matches_scope(self, item_scope: str) -> bool:
        for prefix in self.scope_prefixes or ():
            if item_scope.startswith(prefix):
                return True
        for pattern in self.scopes or ():
            if pattern.endswith("*"):
                if item_scope.startswith(pattern[:-1]):
                    return True
            elif pattern.endswith(":"):
                if item_scope.startswith(pattern):
                    return True
            elif item_scope == pattern:
                return True
        return False


_LOCK = threading.RLock()
_SINKS: dict[str, tuple[AttentionSink, SinkFilter | None]] = {}


def register_sink(
    name: str,
    sink: AttentionSink,
    *,
    sink_filter: SinkFilter | None = None,
) -> None:
    """Register or replace a named notification sink."""
    with _LOCK:
        _SINKS[name] = (sink, sink_filter)


def unregister_sink(name: str) -> bool:
    """Unregister a named sink; returns True if it existed."""
    with _LOCK:
        return _SINKS.pop(name, None) is not None


def list_sinks() -> dict[str, tuple[AttentionSink, SinkFilter | None]]:
    """Return a snapshot of registered sinks."""
    with _LOCK:
        return dict(_SINKS)


def clear_sinks() -> None:
    """Remove all registered sinks (primarily for tests)."""
    with _LOCK:
        _SINKS.clear()


def dispatch_sinks(event: str, item: Any) -> None:
    """Schedule sink notifications after the current DB transaction commits.

    Each sink runs in isolation so an error in one sink is logged and never
    aborts the DB operation or skips subsequent sinks.
    """

    def _deliver() -> None:
        with _LOCK:
            entries = list(_SINKS.items())
        for name, (sink, sink_filter) in entries:
            try:
                if sink_filter is not None and not sink_filter.matches(event, item):
                    continue
                sink.notify(event, item)
            except Exception:
                logger.exception(
                    "Attention sink %r failed handling %s for %s",
                    name,
                    event,
                    getattr(item, "id", None),
                )

    transaction.on_commit(_deliver)
