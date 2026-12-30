"""Ergonaut integration with ``django_ergo.attention``.

Registers the ConversationSession subject adapter, automatic closure on session
completion/archival, and Ergonaut's principal/choice resolution validator.
"""

from __future__ import annotations

import uuid
from typing import Any

from django.apps import apps

SUBJECT_TYPE_SESSION = "conversation_session"

# Pure, read-only built-in tool names that have zero external side effects and
# do not mutate session/bot state. Anything outside this set must be positively
# verified via the loaded bot's toolkit (repeat_safe=True and not requires_approval).
VERIFIED_PURE_READ_ONLY_TOOLS = frozenset(
    {
        "ergo_skills_list",
        "ergo_self_overview",
        "ergo_self_files",
        "ergo_self_read",
        "ergo_chat_history_sources",
        "ergo_chat_history_search",
        "ergo_chat_history_read",
        "ergo_chat_history_around",
        "ergo_chat_history_by_date",
        "ergo_chat_history_tail",
        "ergo_chat_history_open_link",
    }
)


class ConversationSessionSubjectAdapter:
    """SubjectAdapter binding ConversationSession instances to AttentionItem."""

    subject_type = SUBJECT_TYPE_SESSION

    def subject_id(self, subject: Any) -> str:
        return str(subject.pk)

    def derive_scope(self, subject: Any) -> str:
        bot_name = getattr(subject, "bot_name", "") or ""
        return f"bot:{bot_name}" if bot_name else ""

    def display_metadata(self, subject: Any) -> dict[str, Any]:
        meta = getattr(subject, "metadata", None) or {}
        return {
            "bot_name": getattr(subject, "bot_name", "") or "",
            "user_id": str(getattr(subject, "user_id", "") or ""),
            "role": meta.get("bot_role") or "",
        }

    def attention_closed(self, item: Any, *, closing_subject: bool = False) -> None:
        """Consume exactly the call suspended on this item, inside its transaction."""
        from django.db import transaction
        from django_ergo.conversation.models import ConversationSession, StructuredCall

        from ergonaut.apps.bots.tasks import continue_attention

        if item.stage != "blocking":
            return
        session = ConversationSession.objects.filter(pk=item.subject_id).first()
        if session is None:
            return
        calls = StructuredCall.objects.select_for_update().filter(
            session=session, status="awaiting_approval", metadata__pending_attention__item_id=str(item.pk)
        )
        for call in calls:
            meta = dict(call.metadata or {})
            pending = meta.pop("pending_attention", None)
            if not pending or pending.get("item_id") != str(item.pk):
                continue
            resolution = {
                "item_id": str(item.pk),
                "tool_use_id": pending.get("tool_use_id"),
                "title": pending.get("title", ""),
                "status": item.status,
                "choice_id": (item.resolution_payload or {}).get("choice_id"),
                "resolution_payload": item.resolution_payload or {},
                "resolved_by": item.resolved_by,
            }
            meta["attention_resolution"] = resolution
            closing = (
                closing_subject
                or session.status == "completed"
                or (item.resolution_payload or {}).get("reason")
                in {"session_closed", "session_completed", "session_archived", "archived"}
            )
            if closing or item.status not in {"resolved", "dismissed"}:
                call.status = "completed"
                meta["attention_continuation"] = {"state": "cancelled"}
            else:
                meta["attention_continuation"] = {"state": "pending"}
                transaction.on_commit(lambda call_id=str(call.pk): continue_attention(call_id))
            call.metadata = meta
            call.save(update_fields=["metadata", "status", "updated_at"])


def ergonaut_resolution_authorizer(
    item: Any,
    *,
    resolved_by: str = "",  # noqa: ARG001
    principal: Any = None,
) -> None:
    """Check ownership before the inbox reveals state, expiry or payload hashes."""
    from django_ergo.conversation.models import ConversationSession

    if (
        principal is None
        or not getattr(principal, "is_authenticated", False)
        or not getattr(principal, "is_active", False)
    ):
        msg = "An active authenticated user is required to resolve attention items"
        raise PermissionError(msg)

    if not getattr(principal, "is_superuser", False):
        authorized = False
        if item.subject_type == SUBJECT_TYPE_SESSION:
            try:
                session_id = uuid.UUID(str(item.subject_id))
            except (ValueError, TypeError, AttributeError):
                pass
            else:
                authorized = ConversationSession.objects.filter(pk=session_id, user_id=principal.pk).exists()
        else:
            from django_ergo.attention.adapters import get_subject_adapter

            adapter = get_subject_adapter(item.subject_type)
            can_act = getattr(adapter, "can_act", None)
            authorized = callable(can_act) and can_act(item, principal) is True
        if not authorized:
            msg = "You do not have permission to act on this attention item"
            raise PermissionError(msg)


def ergonaut_resolution_validator(
    item: Any,
    *,
    resolved_by: str = "",
    resolution_payload: dict[str, Any] | None = None,
    principal: Any = None,
) -> None:
    """Keep direct validator calls authorized as well as validating choices."""
    ergonaut_resolution_authorizer(item, resolved_by=resolved_by, principal=principal)
    ergonaut_choice_validator(item, resolution_payload=resolution_payload)


def ergonaut_choice_validator(
    item: Any,
    *,
    resolved_by: str = "",  # noqa: ARG001
    resolution_payload: dict[str, Any] | None = None,
    principal: Any = None,  # noqa: ARG001
) -> None:
    """Validate the answer after authorization and conflict checks have passed."""
    from django_ergo.attention.adapters import current_resolution_action
    from django_ergo.attention.types import AttentionValidationError

    if current_resolution_action() == "resolve" and item.choices:
        valid_ids = [
            str(choice.get("id"))
            for choice in item.choices
            if isinstance(choice, dict) and choice.get("id") is not None
        ]
        if valid_ids:
            chosen = (resolution_payload or {}).get("choice_id")
            if chosen is None or str(chosen) not in set(valid_ids):
                msg = f"choice_id must be one of: {', '.join(valid_ids)}"
                raise AttentionValidationError(msg)


def cancel_closed_session_attention(sender, instance, **kwargs) -> None:
    """Cancel a resolved decision still awaiting broker continuation on closure."""
    from django.db import transaction
    from django.db.models import Q
    from django_ergo.conversation.models import StructuredCall

    if instance.status != "completed":
        return
    with transaction.atomic():
        calls = (
            StructuredCall.objects.select_for_update()
            .filter(session=instance, status="awaiting_approval")
            .filter(
                Q(metadata__has_key="pending_attention")
                | Q(metadata__attention_continuation__state__in=["pending", "enqueued"])
            )
        )
        for call in calls:
            meta = dict(call.metadata or {})
            meta.pop("pending_attention", None)
            meta["attention_continuation"] = {"state": "cancelled"}
            call.metadata = meta
            call.status = "completed"
            call.save(update_fields=["metadata", "status", "updated_at"])


def register_attention_integration() -> None:
    """Wire Ergonaut's adapters, validators, and auto-close signals when opted in."""
    if not apps.is_installed("django_ergo.attention"):
        return

    from django.db.models.signals import post_save
    from django_ergo.attention.adapters import (
        bind_auto_close_signal,
        register_resolution_authorizer,
        register_resolution_validator,
        register_subject_adapter,
    )
    from django_ergo.conversation.models import ConversationSession, SessionStatus

    post_save.connect(
        cancel_closed_session_attention,
        sender=ConversationSession,
        weak=False,
        dispatch_uid="ergonaut-session-attention-cancel-continuation",
    )
    register_subject_adapter(SUBJECT_TYPE_SESSION, ConversationSessionSubjectAdapter())
    register_resolution_authorizer("ergonaut-principal", ergonaut_resolution_authorizer)
    register_resolution_validator("ergonaut-principal-and-choices", ergonaut_choice_validator)
    bind_auto_close_signal(
        ConversationSession,
        subject_type=SUBJECT_TYPE_SESSION,
        should_close=lambda session, created=False, **_: (  # noqa: ARG005
            session.status == SessionStatus.COMPLETED
        ),
        reason="session_completed",
        status="dismissed",
        resolved_by="system",
        dispatch_uid="ergonaut-session-attention-autoclose",
    )


def _extract_transcript_tool_names(transcript: Any) -> list[str] | None:
    """Return tool names found in ``call.transcript``, or None if unparseable."""
    if not transcript:
        return []
    if not isinstance(transcript, list):
        return None
    names: list[str] = []
    for entry in transcript:
        if not isinstance(entry, dict):
            return None
        tool_calls = entry.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    return None
                fn = tc.get("function")
                name = fn.get("name") if isinstance(fn, dict) else tc.get("name")
                if not name:
                    return None
                names.append(str(name))
        content = entry.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = block.get("name")
                    if not name:
                        return None
                    names.append(str(name))
    return names


def _tool_is_verified_read_only(skillset: Any, tool_name: str) -> bool:
    return bool(
        tool_name
        and not skillset.requires_approval(tool_name)
        and (
            skillset.repeat_safe(tool_name)
            or (
                tool_name in VERIFIED_PURE_READ_ONLY_TOOLS
                and (tool_name == "ergo_skills_list" or skillset.owner_of(tool_name) is not None)
            )
        )
    )


def turn_is_verified_read_only(call: Any, *, bot_loader=None) -> tuple[bool, str]:
    """Fail-closed check: True ONLY when zero mutating/approved/unknown tools ran.

    Requires a concrete non-delegated chat_reply turn with a known ``first_sequence``,
    no approval/delegated/service/wake envelopes, and every executed/in-flight tool
    positively verified read-only/pure.
    """
    from django_ergo.conversation.models import MessageBlock

    if getattr(call, "engine_type", "") == "antigravity":
        return False, "delegated_engine"
    if getattr(call, "kind", "") != "chat_reply":
        return False, "non_chat_reply"
    if getattr(call, "session_id", None) is None:
        return False, "no_session"

    meta = getattr(call, "metadata", None) or {}
    for key in (
        "thread_message",
        "service_actor",
        "recurring_wake",
        "telegram_actor",
        "authenticated_approval_decisions",
        "pending_approvals",
        "delegate_approval_recovery",
    ):
        if meta.get(key):
            return False, f"non_retryable_turn:{key}"

    if meta.get("dead_turn_auto_retried"):
        return False, "already_retried"

    first_seq = getattr(call, "first_sequence", None)
    if first_seq is None:
        return False, "unknown_sequence_span"

    tool_names = [
        str(name or "")
        for name in MessageBlock.objects.filter(
            message__session_id=call.session_id,
            message__sequence__gte=first_seq,
            block_type="tool_use",
        ).values_list("tool_name", flat=True)
    ]
    transcript_tools = _extract_transcript_tool_names(getattr(call, "transcript", None))
    if transcript_tools is None:
        return False, "unparseable_transcript"
    tool_names.extend(transcript_tools)

    if bot_loader is None:
        from ergonaut.apps.bots.tasks import loaded_bot

        bot_loader = loaded_bot

    try:
        from django_ergo.conversation.adapters import ClaudeToolAdapter

        bot = bot_loader(call.session)
        skillset = bot.skillset(call.session)
        for tname in tool_names:
            if not _tool_is_verified_read_only(skillset, tname):
                return False, f"unverified_or_mutating_tool:{tname}"
        for schema in skillset.get_tools_schema(ClaudeToolAdapter()):
            tname = schema.get("name", "")
            if not _tool_is_verified_read_only(skillset, tname):
                return False, f"active_skillset_has_non_read_only_tool:{tname}"
    except Exception:  # noqa: BLE001 — verification must fail closed
        return False, "bot_unavailable_for_tool_verification"

    return True, "verified_read_only_turn"


def evaluate_dead_turn_escalation(
    call: Any,
    *,
    error_text: str,
    bot_loader=None,
):
    """Run the 4-stage escalation policy for a dead turn and emit blocking items."""
    from django.db import transaction
    from django_ergo.attention.escalation import (
        DictScarTracker,
        EscalationContext,
        EscalationLadderPolicy,
        EscalationStage,
        escalate,
    )
    from django_ergo.conversation.models import ConversationSession, StructuredCall

    meta = getattr(call, "metadata", None) or {}
    # Retry counts belong to the original turn, never to the session's
    # latest call (which may be an unrelated, interleaved request).
    attempt = int(meta.get("dead_turn_retry_attempt") or 0)
    origin_id = meta.get("dead_turn_retry_origin_call_id") or str(call.pk)
    if origin_id != str(call.pk):
        origin = StructuredCall.objects.filter(pk=origin_id, session_id=call.session_id).first()
        if origin is None:
            attempt = max(attempt, 1)  # malformed/missing lineage fails closed
        else:
            attempt = max(
                attempt, int(((origin.metadata or {}).get("dead_turn_retry_outbox") or {}).get("attempt") or 1)
            )

    is_read_only, safety_reason = turn_is_verified_read_only(call, bot_loader=bot_loader)
    session = call.session
    with transaction.atomic():
        locked_session = ConversationSession.objects.select_for_update().get(pk=session.pk)
        session_meta = dict(locked_session.metadata or {})
        scars = dict(session_meta.get("attention_dead_turn_scars") or {})
        scar_store = dict(scars.get(origin_id) or {})
        scope = f"bot:{session.bot_name}" if getattr(session, "bot_name", "") else ""

        policy = EscalationLadderPolicy(
            max_auto_attempts=1,
            scar_threshold=2,
            exhausted_stage=EscalationStage.NEEDS_HUMAN,
            scar_promoted_stage=EscalationStage.NEEDS_HUMAN,
            scar_tracker=DictScarTracker(scar_store),
            retry_predicate=lambda ctx: bool(ctx.metadata.get("verified_read_only")),
        )
        context = EscalationContext(
            subject_type=SUBJECT_TYPE_SESSION,
            subject_id=str(call.session_id),
            scope=scope,
            attempt=attempt,
            error=error_text,
            failure_signature=f"dead_turn:{safety_reason}",
            kind="exception",
            urgency="high",
            title=f"Dead turn stopped ({session.bot_name or 'bot'})",
            summary=(f"{error_text} Safety check: {safety_reason}."),
            idempotency_key=f"dead_turn:{call.pk}",
            metadata={
                "call_id": str(call.pk),
                "verified_read_only": is_read_only,
                "safety_reason": safety_reason,
                "bot_name": getattr(session, "bot_name", "") or "",
                "user_id": str(getattr(session, "user_id", "") or ""),
            },
        )
        result = escalate(policy, context)
        scars[origin_id] = scar_store
        session_meta["attention_dead_turn_scars"] = scars
        locked_session.metadata = session_meta
        locked_session.save(update_fields=["metadata"])
        session.metadata = session_meta
    return result
