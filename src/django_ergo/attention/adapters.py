from __future__ import annotations

import contextvars
import logging
import threading
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol
from typing import runtime_checkable

from django.apps import apps
from django.db.models.signals import post_save

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)


@runtime_checkable
class SubjectAdapter(Protocol):
    """Protocol adapting a host domain object into AttentionItem metadata."""

    subject_type: str

    def subject_id(self, subject: Any) -> str:
        """Return the canonical string ID for ``subject``."""

    def derive_scope(self, subject: Any) -> str:
        """Return the attention scope string for ``subject``."""

    def display_metadata(self, subject: Any) -> dict[str, Any]:
        """Return display/context metadata extracted from ``subject``."""


@runtime_checkable
class ResolutionValidator(Protocol):
    """Callable or object validating a proposed AttentionItem resolution."""

    def __call__(
        self,
        item: Any,
        *,
        resolved_by: str = "",
        resolution_payload: dict[str, Any] | None = None,
        principal: Any = None,
    ) -> None: ...


_LOCK = threading.RLock()
_SUBJECT_ADAPTERS: dict[str, SubjectAdapter] = {}
_RESOLUTION_AUTHORIZERS: dict[str, Callable[..., None]] = {}
_GLOBAL_VALIDATORS: dict[str, Callable[..., None]] = {}
_SUBJECT_VALIDATORS: dict[str, dict[str, Callable[..., None]]] = {}
_RESOLUTION_ACTION: contextvars.ContextVar[str] = contextvars.ContextVar(
    "ergo_attention_resolution_action", default=""
)


def current_resolution_action() -> str:
    """Return the active inbox action ('resolve' or 'dismiss') during validation."""
    return _RESOLUTION_ACTION.get()


def register_subject_adapter(subject_type: str, adapter: SubjectAdapter) -> None:
    """Register or replace a SubjectAdapter for ``subject_type``."""
    with _LOCK:
        _SUBJECT_ADAPTERS[subject_type] = adapter


def unregister_subject_adapter(subject_type: str) -> bool:
    """Remove a registered SubjectAdapter; returns True if present."""
    with _LOCK:
        return _SUBJECT_ADAPTERS.pop(subject_type, None) is not None


def get_subject_adapter(subject_type: str) -> SubjectAdapter | None:
    """Return the registered SubjectAdapter for ``subject_type``, if any."""
    with _LOCK:
        return _SUBJECT_ADAPTERS.get(subject_type)


def list_subject_adapters() -> dict[str, SubjectAdapter]:
    """Return a snapshot of registered subject adapters."""
    with _LOCK:
        return dict(_SUBJECT_ADAPTERS)


def clear_subject_adapters() -> None:
    """Clear all registered subject adapters."""
    with _LOCK:
        _SUBJECT_ADAPTERS.clear()


def register_resolution_authorizer(name: str, authorizer: Callable[..., None]) -> None:
    """Register a principal check that runs under lock before exposing item state."""
    with _LOCK:
        _RESOLUTION_AUTHORIZERS[name] = authorizer


def unregister_resolution_authorizer(name: str) -> bool:
    """Remove a principal check; return whether it was registered."""
    with _LOCK:
        return _RESOLUTION_AUTHORIZERS.pop(name, None) is not None


def authorize_resolution(
    item: Any, *, resolved_by: str = "", principal: Any = None
) -> None:
    """Authorize resolve/dismiss before state, expiry, hash or payload validation."""
    with _LOCK:
        authorizers = list(_RESOLUTION_AUTHORIZERS.values())
    for authorizer in authorizers:
        authorizer(item, resolved_by=resolved_by, principal=principal)


def register_resolution_validator(
    name: str,
    validator: Callable[..., None],
    *,
    subject_type: str | None = None,
) -> None:
    """Register a resolution validator globally or for a specific ``subject_type``."""
    with _LOCK:
        if subject_type is None:
            _GLOBAL_VALIDATORS[name] = validator
        else:
            _SUBJECT_VALIDATORS.setdefault(subject_type, {})[name] = validator


def unregister_resolution_validator(
    name: str,
    *,
    subject_type: str | None = None,
) -> bool:
    """Unregister a resolution validator; returns True if removed."""
    with _LOCK:
        if subject_type is None:
            return _GLOBAL_VALIDATORS.pop(name, None) is not None
        scoped = _SUBJECT_VALIDATORS.get(subject_type)
        if not scoped:
            return False
        removed = scoped.pop(name, None) is not None
        if not scoped:
            _SUBJECT_VALIDATORS.pop(subject_type, None)
        return removed


def list_resolution_validators(
    subject_type: str | None = None,
) -> dict[str, Callable[..., None]]:
    """Return registered global validators plus any matching ``subject_type``."""
    with _LOCK:
        combined = dict(_GLOBAL_VALIDATORS)
        if subject_type is not None:
            combined.update(_SUBJECT_VALIDATORS.get(subject_type, {}))
        return combined


def clear_resolution_validators() -> None:
    """Remove all registered resolution validators."""
    with _LOCK:
        _GLOBAL_VALIDATORS.clear()
        _SUBJECT_VALIDATORS.clear()


def validate_resolution(
    item: Any,
    *,
    resolved_by: str = "",
    resolution_payload: dict[str, Any] | None = None,
    principal: Any = None,
) -> None:
    """Execute global and subject-specific resolution validators for ``item``."""
    validators = list(list_resolution_validators(item.subject_type).values())
    for validator in validators:
        validator(
            item,
            resolved_by=resolved_by,
            resolution_payload=resolution_payload,
            principal=principal,
        )


def bind_auto_close_signal(  # noqa: PLR0913
    sender: type[Any],
    *,
    subject_type: str,
    should_close: Callable[..., bool],
    subject_id_getter: Callable[[Any], str] | None = None,
    reason: str | Callable[[Any], str] = "subject_closed",
    status: str = "dismissed",
    resolved_by: str = "system",
    dispatch_uid: str | None = None,
) -> str:
    """Connect a Django ``post_save`` receiver that closes open attention items.

    When ``should_close(instance, created=created)`` returns True, every open
    ``AttentionItem`` bound to ``(subject_type, subject_id)`` is closed cleanly.
    """
    uid = dispatch_uid or f"ergo-attention-autoclose:{subject_type}:{sender.__name__}"

    def _on_post_save(sender, instance, created=False, **kwargs):
        if not apps.is_installed("django_ergo.attention"):
            return
        if not should_close(instance, created=created):
            return
        from django_ergo.attention.service import AttentionInbox

        sid = (
            subject_id_getter(instance)
            if subject_id_getter is not None
            else str(instance.pk)
        )
        close_reason = reason(instance) if callable(reason) else reason
        AttentionInbox.close_for_subject(
            subject_type,
            sid,
            reason=close_reason,
            status=status,
            resolved_by=resolved_by,
        )

    post_save.connect(_on_post_save, sender=sender, weak=False, dispatch_uid=uid)
    return uid


def unbind_auto_close_signal(sender: type[Any], *, dispatch_uid: str) -> bool:
    """Disconnect a previously bound auto-close ``post_save`` signal."""
    return post_save.disconnect(sender=sender, dispatch_uid=dispatch_uid)
