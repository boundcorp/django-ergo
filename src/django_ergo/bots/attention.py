"""Opt-in ``attention`` bot skill and ``ergo_ask_human`` tool.

Available automatically to bots when ``"django_ergo.attention"`` is included
in ``INSTALLED_APPS``; returns no skill and no runtime overhead when omitted.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from typing import Any

from django.apps import apps

if TYPE_CHECKING:
    from django_ergo.bots.skillset import SkillDef
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.models import ConversationSession

logger = logging.getLogger(__name__)

SUBJECT_TYPE_SESSION = "conversation_session"

ASK_HUMAN_DESCRIPTION = """\
Emit a structured attention item bound to this conversation session so a human
can review, decide, or approve. Use stage="blocking" when work cannot proceed
without human input, or stage="advisory" for non-blocking digest items."""


def is_attention_installed() -> bool:
    """Return True when ``django_ergo.attention`` is enabled in ``INSTALLED_APPS``."""
    return apps.is_installed("django_ergo.attention")


def session_scope(session: ConversationSession | None) -> str:
    """Derive the standard attention scope for a ConversationSession."""
    bot_name = getattr(session, "bot_name", "") if session is not None else ""
    return f"bot:{bot_name}" if bot_name else ""


def close_session_attention(
    session: ConversationSession | None,
    *,
    reason: str = "session_closed",
    status: str = "dismissed",
    resolved_by: str = "system",
) -> int:
    """Close all open AttentionItems bound to ``session`` when attention is installed."""
    if session is None or getattr(session, "pk", None) is None:
        return 0
    if not is_attention_installed():
        return 0
    from django_ergo.attention.service import AttentionInbox

    return AttentionInbox.close_for_subject(
        SUBJECT_TYPE_SESSION,
        str(session.pk),
        reason=reason,
        status=status,
        resolved_by=resolved_by,
    )


def _normalize_choices(choices: list[Any] | None) -> list[dict[str, Any]]:
    if not choices:
        return []
    if not isinstance(choices, list):
        msg = "choices must be a list of choice objects"
        raise ValueError(msg)  # noqa: TRY004
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(choices, start=1):
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                msg = f"Choice {index} must not be empty"
                raise ValueError(msg)
            normalized.append({"id": text, "label": text})
            continue
        if not isinstance(raw, dict):
            msg = f"Choice {index} must be an object with id and label"
            raise ValueError(msg)  # noqa: TRY004
        choice_id = str(raw.get("id") or "").strip()
        label = str(raw.get("label") or choice_id).strip()
        if not choice_id:
            msg = f"Choice {index} requires a non-empty 'id'"
            raise ValueError(msg)
        entry = {"id": choice_id, "label": label}
        if raw.get("style"):
            entry["style"] = str(raw["style"])
        if raw.get("description"):
            entry["description"] = str(raw["description"])
        normalized.append(entry)
    return normalized


def _parse_expires_at(expires_at: str):
    if not expires_at:
        return None
    from django.conf import settings
    from django.utils import timezone
    from django.utils.dateparse import parse_datetime

    parsed = parse_datetime(expires_at)
    if parsed is None:
        msg = f"Invalid ISO-8601 expires_at timestamp: {expires_at!r}"
        raise ValueError(msg)
    if settings.USE_TZ and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    elif not settings.USE_TZ and timezone.is_aware(parsed):
        parsed = timezone.make_naive(parsed)
    return parsed


def attention_toolkit(ctx: ToolContext) -> FunctionToolkit:
    """Build the opt-in ``attention`` toolkit for a turn's ``ToolContext``."""
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import bot_tool

    @bot_tool(
        name="ergo_ask_human",
        description=ASK_HUMAN_DESCRIPTION,
        parameters={
            "title": {"type": "string", "description": "Short title for the human"},
            "summary": {
                "type": "string",
                "description": "Concise context and what decision is needed",
            },
            "kind": {
                "type": "string",
                "description": "decision, approval, review, exception, or a custom kind",
            },
            "stage": {
                "type": "string",
                "enum": ["blocking", "advisory"],
                "description": "blocking halts for input; advisory logs a digest item",
            },
            "urgency": {
                "type": "string",
                "enum": ["low", "normal", "high", "critical"],
            },
            "choices": {
                "type": "array",
                "description": "Typed options/buttons ({id, label, style?, description?})",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "label": {"type": "string"},
                        "style": {"type": "string"},
                        "description": {"type": "string"},
                    },
                    "required": ["id", "label"],
                },
            },
            "context": {
                "type": "object",
                "description": "Optional structured metadata for UI/workflow context",
            },
            "payload_hash": {
                "type": "string",
                "description": "Optional SHA-256 payload digest for approval integrity",
            },
            "expires_at": {
                "type": "string",
                "description": "Optional ISO-8601 expiration timestamp",
            },
            "idempotency_key": {
                "type": "string",
                "description": "Optional key to deduplicate/update open retries",
            },
        },
        required=["title"],
    )
    def ask_human(  # noqa: PLR0913
        title: str,
        summary: str = "",
        kind: str = "decision",
        stage: str = "blocking",
        urgency: str = "normal",
        choices: list[dict[str, Any]] | None = None,
        context: dict[str, Any] | None = None,
        payload_hash: str = "",
        expires_at: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        if not is_attention_installed():
            msg = "django_ergo.attention is not installed in INSTALLED_APPS"
            raise RuntimeError(msg)
        session = getattr(ctx, "session", None)
        if session is None or getattr(session, "pk", None) is None:
            msg = "ergo_ask_human requires an active persisted ConversationSession"
            raise ValueError(msg)

        from django_ergo.attention.models import AttentionStage
        from django_ergo.attention.models import AttentionUrgency
        from django_ergo.attention.service import AttentionInbox
        from django_ergo.settings import api_settings

        clean_title = " ".join(str(title or "").split())[:255]
        if not clean_title:
            msg = "title must not be empty"
            raise ValueError(msg)
        if stage not in (AttentionStage.BLOCKING, AttentionStage.ADVISORY):
            msg = f"stage must be 'blocking' or 'advisory', got {stage!r}"
            raise ValueError(msg)
        if urgency not in set(AttentionUrgency.values):
            msg = f"urgency must be one of {', '.join(AttentionUrgency.values)}"
            raise ValueError(msg)

        item = AttentionInbox.emit(
            subject_type=SUBJECT_TYPE_SESSION,
            subject_id=str(session.pk),
            scope=session_scope(session),
            title=clean_title,
            summary=str(summary or ""),
            kind=str(kind or "decision").strip() or "decision",
            stage=stage,
            urgency=urgency,
            choices=_normalize_choices(choices),
            context=dict(context or {}),
            payload_hash=str(payload_hash or ""),
            expires_at=_parse_expires_at(expires_at),
            idempotency_key=str(idempotency_key or ""),
        )
        notifier = api_settings.SESSION_NOTIFIER
        if notifier is not None:
            try:
                notifier(str(session.pk))
            except Exception:  # noqa: BLE001
                logger.debug("Could not notify session %s", session.pk, exc_info=True)
        return item.to_dict()

    return FunctionToolkit([ask_human.__bot_tool__], ctx)


def attention_skills() -> list[SkillDef]:
    """Return the built-in ``attention`` skill when ``django_ergo.attention`` is installed."""
    if not is_attention_installed():
        return []
    from django_ergo.bots.skillset import SkillDef

    return [
        SkillDef(
            "attention",
            "Ask a human for a structured decision, approval, or review via the attention inbox",
            toolkits=lambda ctx: [attention_toolkit(ctx)],
            always=True,
            source="built-in",
        )
    ]


def persist_attention_suspension(call, *, update_fields=None) -> None:
    """Publish the suspended call atomically against an early human decision."""
    from django.db import transaction

    if not is_attention_installed():
        call.save(update_fields=update_fields)
        return
    from django_ergo.attention.adapters import get_subject_adapter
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
