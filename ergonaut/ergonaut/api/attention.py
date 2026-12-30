"""Lightweight attention inbox API endpoints for Ergonaut."""

from __future__ import annotations

import uuid
from typing import Any

from django.db.models import Count, Q
from django.utils import timezone
from django_ergo.attention.models import AttentionItem
from django_ergo.attention.service import AttentionInbox
from django_ergo.attention.types import (
    STAGE_ADVISORY,
    STAGE_BLOCKING,
    STATUS_OPEN,
    AttentionPayloadHashError,
    AttentionStateError,
    AttentionValidationError,
)
from django_ergo.conversation.models import ConversationSession
from ninja import Query, Router, Schema
from ninja.errors import HttpError
from ninja.params.models import Param

from ergonaut.api.auth import user_auth
from ergonaut.apps.bots.attention import SUBJECT_TYPE_SESSION
from ergonaut.apps.bots.tasks import notify

router = Router(tags=["attention"], auth=user_auth)


class AttentionResolveIn(Schema):
    choice_id: str = ""
    resolution_payload: dict[str, Any] = {}
    payload_hash: str = ""


class AttentionDismissIn(Schema):
    reason: str = ""


def _uuid_or_404(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise HttpError(404, "No such attention item") from None


def _visible_attention_qs(user):
    now = timezone.now()
    qs = AttentionItem.objects.filter(status=STATUS_OPEN).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
    if getattr(user, "is_superuser", False):
        return qs
    from django_ergo.attention.adapters import list_subject_adapters

    owned_pks = ConversationSession.objects.filter(user=user).values_list("id", flat=True)
    session_ids = {value for pk in owned_pks for value in (str(pk), pk.hex)}
    adapters = {
        key: adapter
        for key, adapter in list_subject_adapters().items()
        if key != SUBJECT_TYPE_SESSION and callable(getattr(adapter, "can_act", None))
    }
    allowed_ids = []
    for item in qs.filter(subject_type__in=adapters):
        try:
            if adapters[item.subject_type].can_act(item, user) is True:
                allowed_ids.append(item.pk)
        except Exception:  # noqa: BLE001 — authorization fails closed
            continue
    return qs.filter(Q(subject_type=SUBJECT_TYPE_SESSION, subject_id__in=session_ids) | Q(pk__in=allowed_ids))


@router.get("/attention/inbox")
def get_attention_inbox(  # noqa: PLR0913
    request,
    scope: str = "",
    scopes: list[str] = Query(default=[]),  # noqa: B008
    subject_type: str = "",
    stage: str = "",
    urgency: str = "",
    limit: int = 50,
):
    """Return open attention counts and serialized items visible to the user."""
    if isinstance(scopes, Param):
        scopes = []
    limit = max(1, min(int(limit or 50), 200))
    scope_list = [s for s in [*scopes, *([scope] if scope else [])] if s]

    if getattr(request.auth, "is_superuser", False) and not stage and not urgency:
        summary = AttentionInbox.summary(
            scopes=scope_list or None,
            subject_type=subject_type or None,
            include_items=True,
            limit=limit,
        )
        return {
            "blocking_count": summary["blocking_count"],
            "advisory_count": summary["advisory_count"],
            "by_scope": summary["by_scope"],
            "items": [item.to_dict() for item in summary["items"]],
        }

    qs = _visible_attention_qs(request.auth)
    if scope_list:
        qs = qs.filter(scope__in=scope_list)
    if subject_type:
        qs = qs.filter(subject_type=subject_type)
    if stage:
        qs = qs.filter(stage=stage)
    if urgency:
        qs = qs.filter(urgency=urgency)

    aggregates = qs.values("scope", "stage").annotate(total=Count("id"))
    blocking_count = 0
    advisory_count = 0
    by_scope: dict[str, dict[str, int]] = {}
    for row in aggregates:
        row_scope = row["scope"] or ""
        total = int(row["total"])
        bucket = by_scope.setdefault(row_scope, {"blocking": 0, "advisory": 0})
        if row["stage"] == STAGE_BLOCKING:
            blocking_count += total
            bucket["blocking"] += total
        elif row["stage"] == STAGE_ADVISORY:
            advisory_count += total
            bucket["advisory"] += total

    items = [item.to_dict() for item in qs.order_by("-created_at")[:limit]]
    return {
        "blocking_count": blocking_count,
        "advisory_count": advisory_count,
        "by_scope": by_scope,
        "items": items,
    }


@router.post("/attention/{item_id}/resolve")
def resolve_attention_item(request, item_id: str, data: AttentionResolveIn):
    """Resolve an open attention item as the authenticated principal."""
    target_id = _uuid_or_404(item_id)
    payload = dict(data.resolution_payload or {})
    if data.choice_id:
        payload["choice_id"] = data.choice_id

    existing_hash = AttentionItem.objects.filter(pk=target_id).values_list("payload_hash", flat=True).first()
    if existing_hash is None:
        raise HttpError(404, "No such attention item")
    expected_hash = data.payload_hash if (data.payload_hash or existing_hash) else None

    try:
        item = AttentionInbox.resolve(
            target_id,
            resolved_by=request.auth.get_username(),
            resolution_payload=payload,
            expected_payload_hash=expected_hash,
            principal=request.auth,
        )
    except AttentionItem.DoesNotExist:
        raise HttpError(404, "No such attention item") from None
    except PermissionError as exc:
        raise HttpError(403, str(exc)) from exc
    except (AttentionPayloadHashError, AttentionStateError) as exc:
        raise HttpError(409, str(exc)) from exc
    except AttentionValidationError as exc:
        raise HttpError(400, str(exc)) from exc

    if item.subject_type == SUBJECT_TYPE_SESSION:
        notify(item.subject_id)
    return item.to_dict()


@router.post("/attention/{item_id}/dismiss")
def dismiss_attention_item(request, item_id: str, data: AttentionDismissIn):
    """Dismiss an open attention item as the authenticated principal."""
    target_id = _uuid_or_404(item_id)
    try:
        item = AttentionInbox.dismiss(
            target_id,
            resolved_by=request.auth.get_username(),
            reason=data.reason,
            principal=request.auth,
        )
    except AttentionItem.DoesNotExist:
        raise HttpError(404, "No such attention item") from None
    except PermissionError as exc:
        raise HttpError(403, str(exc)) from exc
    except AttentionStateError as exc:
        raise HttpError(409, str(exc)) from exc
    except AttentionValidationError as exc:
        raise HttpError(400, str(exc)) from exc

    if item.subject_type == SUBJECT_TYPE_SESSION:
        notify(item.subject_id)
    return item.to_dict()
