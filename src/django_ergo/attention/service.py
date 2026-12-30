from __future__ import annotations

import hmac
import uuid
from contextlib import suppress
from typing import TYPE_CHECKING
from typing import Any

from django.db import IntegrityError
from django.db import transaction
from django.db.models import Count
from django.db.models import Q
from django.utils import timezone

from django_ergo.attention.adapters import _RESOLUTION_ACTION
from django_ergo.attention.adapters import authorize_resolution
from django_ergo.attention.adapters import get_subject_adapter
from django_ergo.attention.adapters import validate_resolution
from django_ergo.attention.sinks import dispatch_sinks
from django_ergo.attention.types import STAGE_ADVISORY
from django_ergo.attention.types import STAGE_BLOCKING
from django_ergo.attention.types import STATUS_DISMISSED
from django_ergo.attention.types import STATUS_EXPIRED
from django_ergo.attention.types import STATUS_OPEN
from django_ergo.attention.types import STATUS_RESOLVED
from django_ergo.attention.types import STATUS_SUPERSEDED
from django_ergo.attention.types import TERMINAL_STATUSES
from django_ergo.attention.types import URGENCY_NORMAL
from django_ergo.attention.types import AttentionKind
from django_ergo.attention.types import AttentionPayloadHashError
from django_ergo.attention.types import AttentionStateError

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from django_ergo.attention.models import AttentionItem


def _item_model():
    from django_ergo.attention.models import AttentionItem

    return AttentionItem


def _subject_ids(subject_id: Any) -> set[str]:
    variants = {str(subject_id)}
    try:
        subject_uuid = uuid.UUID(str(subject_id))
    except (ValueError, TypeError, AttributeError):
        pass
    else:
        variants.update((str(subject_uuid), subject_uuid.hex))
    return variants


def _dispatch_transition(
    event: str, item: Any, *, closing_subject: bool = False
) -> None:
    """Allow the subject adapter to consume pending work in this transaction."""
    if event in TERMINAL_STATUSES:
        adapter = get_subject_adapter(item.subject_type)
        closed = getattr(adapter, "attention_closed", None)
        if callable(closed):
            closed(item, closing_subject=closing_subject)
    dispatch_sinks(event, item)


class AttentionInbox:
    """Service layer for emitting, querying, resolving, and closing attention items."""

    @classmethod
    def emit_or_update(  # noqa: PLR0913
        cls,
        *,
        title: str,
        subject_type: str = "",
        subject_id: str = "",
        subject: Any = None,
        kind: str = AttentionKind.DECISION,
        stage: str = STAGE_BLOCKING,
        urgency: str = URGENCY_NORMAL,
        summary: str = "",
        scope: str = "",
        choices: list[dict[str, Any]] | None = None,
        context: dict[str, Any] | None = None,
        idempotency_key: str = "",
        payload_hash: str = "",
        expires_at: datetime | None = None,
    ) -> tuple[AttentionItem, bool]:
        """Create an open item or idempotently update an existing open duplicate."""
        item_cls = _item_model()
        resolved_type, resolved_id, resolved_scope, resolved_context = (
            cls._resolve_subject(
                subject_type=subject_type,
                subject_id=subject_id,
                subject=subject,
                scope=scope,
                context=context,
            )
        )
        if idempotency_key:
            # Canonicalize new idempotent UUID subjects so the database's
            # uniqueness constraint also fences concurrent mixed encodings.
            with suppress(ValueError, TypeError, AttributeError):
                resolved_id = str(uuid.UUID(resolved_id))
        normalized_choices = list(choices or [])
        now = timezone.now()

        with transaction.atomic():
            if idempotency_key:
                existing = (
                    item_cls.objects.select_for_update()
                    .filter(
                        subject_type=resolved_type,
                        subject_id__in=_subject_ids(resolved_id),
                        idempotency_key=idempotency_key,
                        status=STATUS_OPEN,
                    )
                    .first()
                )
                if existing is not None:
                    if existing.is_expired(now):
                        existing.transition_to(
                            STATUS_EXPIRED,
                            resolved_by="system",
                            resolution_payload={"reason": "expired"},
                            resolved_at=now,
                        )
                        existing.save(
                            update_fields=[
                                "status",
                                "resolved_by",
                                "resolved_at",
                                "resolution_payload",
                                "updated_at",
                            ]
                        )
                        _dispatch_transition("expired", existing)
                    else:
                        cls._apply_mutable_fields(
                            existing,
                            title=title,
                            kind=kind,
                            stage=stage,
                            urgency=urgency,
                            summary=summary,
                            scope=resolved_scope,
                            choices=normalized_choices,
                            context=resolved_context,
                            payload_hash=payload_hash,
                            expires_at=expires_at,
                        )
                        existing.save()
                        dispatch_sinks("updated", existing)
                        return existing, False

            try:
                with transaction.atomic():
                    created_item = item_cls.objects.create(
                        subject_type=resolved_type,
                        subject_id=resolved_id,
                        scope=resolved_scope,
                        idempotency_key=idempotency_key,
                        kind=kind,
                        stage=stage,
                        urgency=urgency,
                        title=title,
                        summary=summary,
                        choices=normalized_choices,
                        context=resolved_context,
                        payload_hash=payload_hash,
                        expires_at=expires_at,
                    )
            except IntegrityError:
                if not idempotency_key:
                    raise
                existing = item_cls.objects.select_for_update().get(
                    subject_type=resolved_type,
                    subject_id__in=_subject_ids(resolved_id),
                    idempotency_key=idempotency_key,
                    status=STATUS_OPEN,
                )
                cls._apply_mutable_fields(
                    existing,
                    title=title,
                    kind=kind,
                    stage=stage,
                    urgency=urgency,
                    summary=summary,
                    scope=resolved_scope,
                    choices=normalized_choices,
                    context=resolved_context,
                    payload_hash=payload_hash,
                    expires_at=expires_at,
                )
                existing.save()
                dispatch_sinks("updated", existing)
                return existing, False

            dispatch_sinks("opened", created_item)
            return created_item, True

    @classmethod
    def emit(cls, **kwargs) -> AttentionItem:
        """Create or idempotently update an open AttentionItem."""
        item, _ = cls.emit_or_update(**kwargs)
        return item

    @classmethod
    def open(cls, **kwargs) -> AttentionItem:
        """Alias for ``emit``."""
        return cls.emit(**kwargs)

    @staticmethod
    def _resolve_subject(
        *,
        subject_type: str,
        subject_id: str,
        subject: Any,
        scope: str,
        context: dict[str, Any] | None,
    ) -> tuple[str, str, str, dict[str, Any]]:
        merged_context = dict(context or {})
        resolved_type = subject_type
        resolved_id = str(subject_id) if subject_id else ""
        resolved_scope = scope

        adapter = (
            get_subject_adapter(resolved_type)
            if resolved_type
            else (
                get_subject_adapter(getattr(subject, "subject_type", ""))
                if subject is not None
                else None
            )
        )
        if subject is not None:
            if adapter is not None:
                if not resolved_type:
                    resolved_type = adapter.subject_type
                if not resolved_id:
                    resolved_id = adapter.subject_id(subject)
                if not resolved_scope:
                    resolved_scope = adapter.derive_scope(subject)
                display = adapter.display_metadata(subject)
                if display:
                    merged_context = {**display, **merged_context}
            elif not resolved_id and hasattr(subject, "pk"):
                resolved_id = str(subject.pk)
        if not resolved_type or not resolved_id:
            msg = "subject_type and subject_id (or a subject with an adapter) are required"
            raise ValueError(msg)
        return resolved_type, resolved_id, resolved_scope, merged_context

    @staticmethod
    def _apply_mutable_fields(  # noqa: PLR0913
        item: AttentionItem,
        *,
        title: str,
        kind: str,
        stage: str,
        urgency: str,
        summary: str,
        scope: str,
        choices: list[dict[str, Any]],
        context: dict[str, Any],
        payload_hash: str,
        expires_at: datetime | None,
    ) -> None:
        item.title = title
        item.kind = kind
        item.stage = stage
        item.urgency = urgency
        item.summary = summary
        item.scope = scope
        item.choices = choices
        item.context = context
        item.payload_hash = payload_hash
        item.expires_at = expires_at

    @classmethod
    def summary(  # noqa: PLR0913
        cls,
        *,
        scopes: str | Iterable[str] | None = None,
        scope_prefixes: Iterable[str] | None = None,
        subject_type: str | None = None,
        include_items: bool = True,
        limit: int = 50,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Return bounded indexed open-item counts and optional items."""
        item_cls = _item_model()
        now = now or timezone.now()
        qs = item_cls.objects.filter(status=STATUS_OPEN).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=now)
        )
        if subject_type:
            qs = qs.filter(subject_type=subject_type)

        scope_q = Q()
        has_scope_filter = False
        if scopes is not None:
            scope_list = [scopes] if isinstance(scopes, str) else list(scopes)
            if scope_list:
                scope_q |= Q(scope__in=scope_list)
                has_scope_filter = True
            else:
                qs = qs.none()
        if scope_prefixes is not None:
            for prefix in scope_prefixes:
                scope_q |= Q(scope__startswith=prefix)
                has_scope_filter = True
        if has_scope_filter:
            qs = qs.filter(scope_q)

        aggregates = qs.values("scope", "stage").annotate(total=Count("id"))
        blocking_count = 0
        advisory_count = 0
        by_scope: dict[str, dict[str, int]] = {}
        for row in aggregates:
            row_scope = row["scope"] or ""
            row_stage = row["stage"]
            total = int(row["total"])
            bucket = by_scope.setdefault(row_scope, {"blocking": 0, "advisory": 0})
            if row_stage == STAGE_BLOCKING:
                blocking_count += total
                bucket["blocking"] += total
            elif row_stage == STAGE_ADVISORY:
                advisory_count += total
                bucket["advisory"] += total

        items = list(qs.order_by("-created_at")[:limit]) if include_items else []
        return {
            "blocking_count": blocking_count,
            "advisory_count": advisory_count,
            "by_scope": by_scope,
            "items": items,
        }

    @classmethod
    def resolve(  # noqa: PLR0913
        cls,
        item_id: Any,
        *,
        resolved_by: str = "",
        resolution_payload: dict[str, Any] | None = None,
        expected_payload_hash: str | None = None,
        require_payload_hash: bool = False,
        principal: Any = None,
    ) -> AttentionItem:
        """Atomically validate and resolve an open AttentionItem."""
        item_cls = _item_model()
        now = timezone.now()
        payload = dict(resolution_payload or {})

        with transaction.atomic():
            item = item_cls.objects.select_for_update().get(pk=item_id)
            authorize_resolution(item, resolved_by=resolved_by, principal=principal)
            if item.status != STATUS_OPEN:
                msg = f"Attention item {item.pk} is already {item.status!r}"
                raise AttentionStateError(msg)
            if item.is_expired(now):
                msg = f"Attention item {item.pk} has expired"
                raise AttentionStateError(msg)
            if expected_payload_hash is not None:
                if not item.payload_hash or not hmac.compare_digest(
                    item.payload_hash, expected_payload_hash
                ):
                    msg = f"Payload hash mismatch for attention item {item.pk}"
                    raise AttentionPayloadHashError(msg)

            elif require_payload_hash and item.payload_hash:
                msg = f"Payload hash required for attention item {item.pk}"
                raise AttentionPayloadHashError(msg)

            token = _RESOLUTION_ACTION.set("resolve")
            try:
                validate_resolution(
                    item,
                    resolved_by=resolved_by,
                    resolution_payload=payload,
                    principal=principal,
                )
            finally:
                _RESOLUTION_ACTION.reset(token)
            item.transition_to(
                STATUS_RESOLVED,
                resolved_by=resolved_by,
                resolution_payload=payload,
                resolved_at=now,
            )
            item.save(
                update_fields=[
                    "status",
                    "resolved_by",
                    "resolved_at",
                    "resolution_payload",
                    "updated_at",
                ]
            )
            _dispatch_transition("resolved", item)
            return item

    @classmethod
    def dismiss(
        cls,
        item_id: Any,
        *,
        resolved_by: str = "",
        reason: str = "",
        resolution_payload: dict[str, Any] | None = None,
        principal: Any = None,
    ) -> AttentionItem:
        """Atomically dismiss an open AttentionItem."""
        item_cls = _item_model()
        now = timezone.now()
        payload = dict(resolution_payload or {})
        if reason:
            payload.setdefault("reason", reason)

        with transaction.atomic():
            item = item_cls.objects.select_for_update().get(pk=item_id)
            authorize_resolution(item, resolved_by=resolved_by, principal=principal)
            if item.status != STATUS_OPEN:
                msg = f"Attention item {item.pk} is already {item.status!r}"
                raise AttentionStateError(msg)
            if item.is_expired(now):
                msg = f"Attention item {item.pk} has expired"
                raise AttentionStateError(msg)
            token = _RESOLUTION_ACTION.set("dismiss")
            try:
                validate_resolution(
                    item,
                    resolved_by=resolved_by,
                    resolution_payload=payload,
                    principal=principal,
                )
            finally:
                _RESOLUTION_ACTION.reset(token)
            item.transition_to(
                STATUS_DISMISSED,
                resolved_by=resolved_by,
                resolution_payload=payload,
                resolved_at=now,
            )
            item.save(
                update_fields=[
                    "status",
                    "resolved_by",
                    "resolved_at",
                    "resolution_payload",
                    "updated_at",
                ]
            )
            _dispatch_transition("dismissed", item)
            return item

    @classmethod
    def supersede(
        cls,
        item_id: Any,
        *,
        resolved_by: str = "system",
        reason: str = "",
        resolution_payload: dict[str, Any] | None = None,
    ) -> AttentionItem:
        """Atomically mark an open AttentionItem as superseded."""
        item_cls = _item_model()
        now = timezone.now()
        payload = dict(resolution_payload or {})
        if reason:
            payload.setdefault("reason", reason)

        with transaction.atomic():
            item = item_cls.objects.select_for_update().get(pk=item_id)
            item.transition_to(
                STATUS_SUPERSEDED,
                resolved_by=resolved_by,
                resolution_payload=payload,
                resolved_at=now,
            )
            item.save(
                update_fields=[
                    "status",
                    "resolved_by",
                    "resolved_at",
                    "resolution_payload",
                    "updated_at",
                ]
            )
            _dispatch_transition("superseded", item)
            return item

    @classmethod
    def close_for_subject(
        cls,
        subject_type: str,
        subject_id: Any,
        *,
        reason: str = "",
        status: str = STATUS_DISMISSED,
        resolved_by: str = "system",
    ) -> int:
        """Close all open AttentionItems for ``(subject_type, subject_id)``."""
        if status not in TERMINAL_STATUSES:
            msg = f"Invalid terminal attention status: {status!r}"
            raise AttentionStateError(msg)
        item_cls = _item_model()
        now = timezone.now()
        payload = {"reason": reason} if reason else {}

        subject_ids = _subject_ids(subject_id)

        with transaction.atomic():
            items = list(
                item_cls.objects.select_for_update().filter(
                    subject_type=subject_type,
                    subject_id__in=subject_ids,
                    status=STATUS_OPEN,
                )
            )
            for item in items:
                item.transition_to(
                    status,
                    resolved_by=resolved_by,
                    resolution_payload=dict(payload),
                    resolved_at=now,
                )
                item.save(
                    update_fields=[
                        "status",
                        "resolved_by",
                        "resolved_at",
                        "resolution_payload",
                        "updated_at",
                    ]
                )
                _dispatch_transition(status, item, closing_subject=True)
            return len(items)

    @classmethod
    def expire_stale(cls, now: datetime | None = None) -> int:
        """Mark open AttentionItems with ``expires_at <= now`` as expired."""
        item_cls = _item_model()
        now = now or timezone.now()

        with transaction.atomic():
            items = list(
                item_cls.objects.select_for_update().filter(
                    status=STATUS_OPEN,
                    expires_at__lte=now,
                )
            )
            for item in items:
                item.transition_to(
                    STATUS_EXPIRED,
                    resolved_by="system",
                    resolution_payload={"reason": "expired"},
                    resolved_at=now,
                )
                item.save(
                    update_fields=[
                        "status",
                        "resolved_by",
                        "resolved_at",
                        "resolution_payload",
                        "updated_at",
                    ]
                )
                _dispatch_transition("expired", item)
            return len(items)


def persist_attention_suspension(call, *, update_fields=None) -> None:
    """Publish the suspended call atomically against an early human decision."""
    from django_ergo.attention.models import AttentionItem

    with transaction.atomic():
        pending = call.metadata["pending_attention"]
        item = AttentionItem.objects.select_for_update().get(pk=pending["item_id"])
        call.save(update_fields=update_fields)
        if item.status != "open":
            adapter = get_subject_adapter(item.subject_type)
            closed = getattr(adapter, "attention_closed", None)
            if callable(closed):
                closed(item)
                call.refresh_from_db()
