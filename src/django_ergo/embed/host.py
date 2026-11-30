"""The host contract: who the caller is, what they may do, which engines exist.

Everything here is fail closed. No host configured, no scope for the caller,
an authorize hook that raises or returns anything but ``True``: all deny.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)

ACTIONS = ("create", "list", "submit", "status", "history", "stop")


class EmbedError(Exception):
    """Base class; ``code`` is safe to show to a client."""

    code = "error"
    status = 400

    def __init__(self, message: str = ""):
        super().__init__(message or self.code)


class EmbedConfigurationError(EmbedError):
    code = "not_configured"
    status = 503


class NotFound(EmbedError):
    """Missing *and* not permitted look the same, so ids reveal nothing."""

    code = "not_found"
    status = 404


class Conflict(EmbedError):
    code = "conflict"
    status = 409


class InvalidRequest(EmbedError):
    code = "invalid_request"
    status = 400


@dataclass(frozen=True)
class Scope:
    """The caller's tenant and owner identity, as the host defines them."""

    tenant: str
    owner: str


@dataclass(frozen=True)
class TurnRequest:
    conversation_id: str
    turn_id: str
    tenant: str
    owner: str
    engine_ref: str
    runtime_ref: str
    message: str
    history: tuple[tuple[str, str], ...]  # prior (role, text), oldest first


@dataclass
class TurnResult:
    text: str
    runtime_ref: str = ""


class EngineUnavailable(Exception):
    """Raise from an engine when the host cannot supply it (no credential...)."""


class EngineFailure(Exception):
    """Raise from an engine to fail the turn with a fixed, client-safe code.

    ``code`` must be a key of ``worker.FAILURES``; anything else is reported
    as ``engine_error``. The message is never stored or logged.
    """

    def __init__(self, code: str = "engine_error"):
        super().__init__(code)
        self.code = code


class TurnControl:
    """Handed to the engine; polling it keeps the lease and reports stops."""

    def __init__(self, check: Callable[[], bool]):
        self._check = check

    def should_stop(self) -> bool:
        return self._check()


# An engine is ``run(request, control) -> str | TurnResult``. It resolves its
# own credentials from host settings when called; nothing about it is stored.
EngineCallable = Callable[[TurnRequest, TurnControl], "str | TurnResult"]


class EmbedHost:
    """Subclass and point ``ERGO_EMBED_HOST`` at it (dotted path)."""

    def authenticate(self, request) -> Any | None:
        """HTTP views only: return a principal, or None for 401."""
        return None

    def scope(self, principal) -> Scope | None:
        """Tenant and owner of ``principal``; None denies everything."""
        return None

    def authorize(self, principal, action: str, conversation) -> bool:
        """Per-operation check. ``conversation`` is None for create/list.

        Called after the tenant filter. The default allows only the owner;
        override for ACLs (e.g. site membership).
        """
        scope = self.scope(principal)
        if scope is None:
            return False
        return conversation is None or (
            conversation.tenant == scope.tenant and conversation.owner == scope.owner
        )

    def engines(self) -> Mapping[str, EngineCallable]:
        """The engine allowlist: ref -> callable. Empty denies all."""
        return {}

    def enqueue(self, turn_id: str) -> None:
        """Hand the turn to a worker (after commit). Default: leave queued."""
        return


def get_host() -> EmbedHost:
    target = getattr(settings, "ERGO_EMBED_HOST", None)
    if not target:
        msg = "ERGO_EMBED_HOST is not configured"
        raise EmbedConfigurationError(msg)
    host = import_string(target) if isinstance(target, str) else target
    if isinstance(host, type):
        host = host()
    return host


def resolve_scope(host: EmbedHost, principal) -> Scope:
    try:
        scope = host.scope(principal)
    except Exception as exc:
        logger.error("embed host scope hook failed: %s", type(exc).__name__)
        scope = None
    if scope is None or not scope.tenant or not scope.owner:
        raise NotFound
    return scope


def check(host: EmbedHost, principal, action: str, conversation) -> None:
    try:
        allowed = host.authorize(principal, action, conversation)
    except Exception as exc:
        logger.error("embed host authorize hook failed: %s", type(exc).__name__)
        allowed = False
    if allowed is not True:
        raise NotFound
