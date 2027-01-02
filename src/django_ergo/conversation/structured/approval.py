# ruff: noqa: SLF001

"""Structured call approval."""

from __future__ import annotations

from ._facade import facade as _facade


def _current_pending_review(call_id, pending, *, claimed=False, tool_id=None):  # noqa: PLR0911
    """Verify the current unexecuted batch against its durable transcript."""
    from django_ergo.conversation.tool_dispatch import current_tool_invocation

    row = _facade().StructuredCall.objects.select_related("session").get(pk=call_id)
    expected = (
        _facade().StructuredCallStatus.IN_PROGRESS
        if claimed
        else _facade().StructuredCallStatus.AWAITING_APPROVAL
    )
    metadata = row.metadata or {}
    if (
        row.status != expected
        or row.session_id is None
        or row.first_sequence is None
        or row.last_sequence is None
        or not isinstance(pending, list)
        or not pending
        or _facade().approval_pending_digest(metadata.get("pending_approvals"))
        != _facade().approval_pending_digest(pending)
    ):
        return False
    if any(
        not isinstance(item, dict)
        or not isinstance(item.get("id"), str)
        or not item["id"]
        or not isinstance(item.get("name"), str)
        or not isinstance(item.get("input"), dict)
        or item.get("preview_error")
        for item in pending
    ):
        return False
    ids = [item["id"] for item in pending]
    if len(ids) != len(set(ids)) or (tool_id is not None and tool_id not in ids):
        return False
    receipts = metadata.get("tool_invocations", {})
    if not isinstance(receipts, dict) or any(
        key in receipts
        and not (
            receipts[key].get("status") == "claimed"
            and current_tool_invocation.get()
            == (str(row.pk), key, receipts[key].get("signature"))
        )
        for key in ([tool_id] if tool_id else ids)
    ):
        return False
    if (
        row.session.structured_calls.exclude(pk=row.pk)
        .filter(created_at__gte=row.created_at)
        .exists()
        or row.session.messages.filter(sequence__gt=row.last_sequence).exists()
    ):
        return False
    blocks = _facade().MessageBlock.objects.filter(message__session_id=row.session_id)
    for item in pending:
        uses = list(
            blocks.filter(block_type="tool_use", tool_use_id=item["id"]).values_list(
                "message__sequence", "tool_name", "tool_input"
            )
        )
        if (
            len(uses) != 1
            or not row.first_sequence <= uses[0][0] <= row.last_sequence
            or uses[0][1] != item["name"]
            or _facade().approval_pending_digest(uses[0][2])
            != _facade().approval_pending_digest(item["input"])
            or blocks.filter(
                block_type="tool_result", tool_result_for=item["id"]
            ).exists()
        ):
            return False
    return True


def _delegate_tool_revision_matches(toolkits, item: dict, revisions) -> bool:
    """Verify the live tool implementation/config matches the approved digest."""
    import hmac

    from django_ergo.conversation.toolkit import tool_revision_for

    if not isinstance(revisions, dict):
        return False
    expected = revisions.get(item.get("id"))
    if not isinstance(expected, str) or not expected:
        return False
    current = tool_revision_for(toolkits, str(item.get("name") or ""))
    return bool(current) and hmac.compare_digest(current, expected)


def _delegate_approval_expired(metadata: dict | None, *, now=None) -> bool:
    """Whether a delegated approval card is missing or past its expiry timestamp."""
    from datetime import UTC
    from datetime import datetime

    meta = metadata or {}
    raw = meta.get("delegate_approval_expires_at") or (
        (meta.get("delegate_approval_recovery") or {}).get("expires_at")
    )
    if not raw or not isinstance(raw, str):
        return True
    try:
        expires = datetime.fromisoformat(raw)
    except ValueError:
        return True
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    current = _facade().timezone.now() if now is None else now
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return expires <= current


def _claim_pending_review(call, pending, claimed_at, *, delegate_batch=None):
    with _facade().transaction.atomic():
        row = _facade().StructuredCall.objects.select_for_update().get(pk=call.pk)
        if not _facade()._current_pending_review(call.pk, pending):
            return False
        metadata = dict(row.metadata or {})
        if delegate_batch is not None:
            from django_ergo.conversation.delegate import (
                DELEGATE_FORBIDDEN_ENVELOPE_KEYS,
            )

            revisions = metadata.get("delegate_tool_revisions")
            approving_any = any(
                value is True
                for value in (delegate_batch.get("decisions") or {}).values()
            )
            if (
                any(key in metadata for key in DELEGATE_FORBIDDEN_ENVELOPE_KEYS)
                or (
                    approving_any
                    and _facade()._delegate_approval_expired(metadata, now=claimed_at)
                )
                or delegate_batch
                not in metadata.get("authenticated_approval_decisions", [])
                or delegate_batch.get("call_id") != str(call.pk)
                or delegate_batch.get("pending_sha256")
                != _facade().approval_pending_digest(pending)
                or delegate_batch.get("shown_verified") is not True
                or not delegate_batch.get("id")
                or not row.session.user_id
                or not row.session.user.is_active
                or str(delegate_batch.get("actor_id")) != str(row.session.user_id)
                or (
                    approving_any
                    and (
                        not isinstance(revisions, dict)
                        or any(
                            delegate_batch["decisions"].get(item.get("id")) is True
                            and not (
                                isinstance(revisions.get(item.get("id")), str)
                                and revisions.get(item.get("id"))
                            )
                            for item in pending
                        )
                    )
                )
            ):
                return False
            metadata["delegate_approval_recovery"] = {
                "batch_id": delegate_batch["id"],
                "pending": _facade().copy.deepcopy(pending),
                "decisions": _facade().copy.deepcopy(delegate_batch["decisions"]),
                "tool_revisions": _facade().copy.deepcopy(revisions)
                if isinstance(revisions, dict)
                else {},
                "expires_at": metadata.get("delegate_approval_expires_at", ""),
                "phase": "approval_claimed",
            }
        return bool(
            _facade()
            .StructuredCall.objects.filter(
                pk=call.pk, status=_facade().StructuredCallStatus.AWAITING_APPROVAL
            )
            .update(
                status=_facade().StructuredCallStatus.IN_PROGRESS,
                updated_at=claimed_at,
                metadata=metadata,
            )
        )


def _mark_delegate_continuation(call, *, fence=None):
    """Reserve the fresh delegate segment once before it can have effects."""
    with _facade().transaction.atomic():
        _facade().ConversationSession.objects.select_for_update(no_key=True).get(
            pk=call.session_id
        )
        row = _facade().StructuredCall.objects.select_for_update().get(pk=call.pk)
        metadata = dict(row.metadata or {})
        journal = dict(metadata.get("delegate_approval_recovery") or {})
        if (
            row.status != _facade().StructuredCallStatus.IN_PROGRESS
            or journal.get("phase") != "result_persisted"
        ):
            return False
        if fence is not None:
            try:
                if fence():
                    return False
            except Exception:  # noqa: BLE001 — uncertain control fails closed
                return False
        pending = journal.get("pending") or []
        if len(pending) != 1:
            return False
        later = list(
            _facade()
            .MessageBlock.objects.filter(
                message__session_id=row.session_id,
                message__sequence__gt=row.last_sequence,
            )
            .values_list("block_type", "tool_result_for")
        )
        if later != [("tool_result", pending[0].get("id"))]:
            return False
        journal["phase"] = "delegate_started"
        metadata["delegate_approval_recovery"] = journal
        row.metadata = metadata
        row.save(update_fields=["metadata"])
        call.metadata = metadata
        return True


def _persist_delegate_result_marker(call):
    """Merge the result phase into the durable row without losing tool receipts."""
    expected = ((call.metadata or {}).get("delegate_approval_recovery") or {}).get(
        "batch_id"
    )
    with _facade().transaction.atomic():
        row = _facade().StructuredCall.objects.select_for_update().get(pk=call.pk)
        metadata = dict(row.metadata or {})
        journal = dict(metadata.get("delegate_approval_recovery") or {})
        if (
            row.status != _facade().StructuredCallStatus.IN_PROGRESS
            or not expected
            or journal.get("batch_id") != expected
            or journal.get("phase") not in {"approval_claimed", "result_persisted"}
        ):
            return False
        metadata.pop("pending_approvals", None)
        journal["phase"] = "result_persisted"
        metadata["delegate_approval_recovery"] = journal
        row.metadata = metadata
        row.save(update_fields=["metadata"])
        call.metadata = metadata
        return True


async def _append_delegate_result_once(call, item, result, is_error):
    """Store one result under the session lock, or accept an identical prior one."""
    from django_ergo.conversation.messages import next_sequence
    from django_ergo.conversation.messages import tool_result_content
    from django_ergo.conversation.models import SessionMessage

    content = await tool_result_content(call.session, result)

    def store():
        with _facade().transaction.atomic():
            session = (
                _facade()
                .ConversationSession.objects.select_for_update(no_key=True)
                .get(pk=call.session_id)
            )
            row = _facade().StructuredCall.objects.select_for_update().get(pk=call.pk)
            journal = (row.metadata or {}).get("delegate_approval_recovery") or {}
            if (
                row.status != _facade().StructuredCallStatus.IN_PROGRESS
                or journal.get("phase") not in {"approval_claimed", "result_persisted"}
                or journal.get("pending") != [item]
            ):
                return False
            existing = list(
                _facade()
                .MessageBlock.objects.filter(
                    message__session_id=session.pk,
                    block_type="tool_result",
                    tool_result_for=item["id"],
                )
                .values_list("tool_result_content", "is_error")
            )
            if existing:
                return existing == [(content, is_error)]
            message = SessionMessage.objects.create(
                session=session, role="user", sequence=next_sequence(session)
            )
            _facade().MessageBlock.objects.create(
                message=message,
                sequence=0,
                block_type="tool_result",
                tool_result_for=item["id"],
                tool_result_content=content,
                is_error=is_error,
            )
            return True

    return await _facade().sync_to_async(store, thread_sensitive=True)()
