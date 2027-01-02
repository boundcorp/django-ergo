# ruff: noqa: F821, SLF001

"""Structured call recovery."""

from __future__ import annotations

from ._facade import facade as _facade


def _delegated_recovery_evidence(call_id):  # noqa: C901, PLR0911, PLR0912
    """Validate one abandoned approval without trusting its model or caller."""
    import hashlib
    import json

    from django_ergo.conversation.delegate import DELEGATE_FORBIDDEN_ENVELOPE_KEYS

    row = _facade().StructuredCall.objects.select_related("session").get(pk=call_id)
    meta = row.metadata or {}
    if any(key in meta for key in DELEGATE_FORBIDDEN_ENVELOPE_KEYS):
        return None
    journal = meta.get("delegate_approval_recovery") or {}
    pending = journal.get("pending")
    decisions = journal.get("decisions")
    if (
        row.status != _facade().StructuredCallStatus.IN_PROGRESS
        or row.engine_type != "antigravity"
        or row.session_id is None
        or row.session.user_id is None
        or not row.session.user.is_active
        or row.first_sequence is None
        or row.last_sequence is None
        or journal.get("phase") not in {"approval_claimed", "result_persisted"}
        or not isinstance(pending, list)
        or len(pending) != 1
        or not isinstance(pending[0], dict)
        or not isinstance(decisions, dict)
    ):
        return None
    item = pending[0]
    tool_id = item.get("id")
    name = item.get("name")
    args = item.get("input")
    if (
        not isinstance(tool_id, str)
        or not tool_id
        or not isinstance(name, str)
        or not isinstance(args, dict)
        or item.get("preview_error")
        or set(decisions) != {tool_id}
        or type(decisions[tool_id]) is not bool
    ):
        return None
    batch = next(
        (
            b
            for b in meta.get("authenticated_approval_decisions", [])
            if isinstance(b, dict) and b.get("id") == journal.get("batch_id")
        ),
        None,
    )
    if (
        not batch
        or batch.get("shown_verified") is not True
        or batch.get("call_id") != str(row.pk)
        or str(batch.get("actor_id")) != str(row.session.user_id)
        or batch.get("decisions") != decisions
        or batch.get("pending_sha256") != _facade().approval_pending_digest(pending)
        or row.session.structured_calls.exclude(pk=row.pk)
        .filter(created_at__gte=row.created_at)
        .exists()
    ):
        return None
    blocks = _facade().MessageBlock.objects.filter(message__session_id=row.session_id)
    uses = list(
        blocks.filter(block_type="tool_use", tool_use_id=tool_id).values_list(
            "message__sequence", "tool_name", "tool_input"
        )
    )
    if (
        len(uses) != 1
        or not row.first_sequence <= uses[0][0] <= row.last_sequence
        or uses[0][1] != name
        or _facade().approval_pending_digest(uses[0][2])
        != _facade().approval_pending_digest(args)
    ):
        return None
    later = list(
        blocks.filter(message__sequence__gt=row.last_sequence).values_list(
            "block_type", "tool_result_for", "tool_result_content", "is_error"
        )
    )
    if len(later) > 1 or any(b[0] != "tool_result" or b[1] != tool_id for b in later):
        return None
    receipt = (meta.get("tool_invocations") or {}).get(tool_id)
    if receipt is not None:
        signature = hashlib.sha256(
            json.dumps([name, args], sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        if (
            not isinstance(receipt, dict)
            or receipt.get("signature") != signature
            or decisions[tool_id] is not True
        ):
            return None
        if receipt.get("status") == "claimed":
            return {"state": "unknown"}
        if (
            receipt.get("status") != "completed"
            or receipt.get("recoverable") is not True
        ):
            return {"state": "unknown"}
        result, is_error = receipt.get("result"), receipt.get("is_error")
        if type(is_error) is not bool:
            return None
    elif decisions[tool_id]:
        revisions = journal.get("tool_revisions")
        if not isinstance(revisions, dict):
            revisions = meta.get("delegate_tool_revisions")
        if (
            later
            or journal["phase"] != "approval_claimed"
            or not isinstance(revisions, dict)
            or not isinstance(revisions.get(tool_id), str)
            or not revisions.get(tool_id)
        ):
            return None
        return {
            "state": "unstarted",
            "pending": pending,
            "batch": batch,
            "tool_revisions": dict(revisions),
        }
    else:
        result, is_error = "The user declined this tool call.", True
    if later and (later[0][2] != str(result) or later[0][3] is not is_error):
        return None
    if journal["phase"] == "result_persisted" and not later:
        return None
    return {
        "state": "result",
        "pending": pending,
        "batch": batch,
        "result": result,
        "is_error": is_error,
        "recorded": bool(later),
    }


def _fail_delegated_in_progress(call, error: str, category: str) -> bool:
    """Conditionally fail an IN_PROGRESS delegated call without overwriting metadata.

    Using a narrow, locked UPDATE preserves any concurrently written durable
    receipts (such as ``metadata["tool_invocations"]``) and avoids clobbering
    an already-terminal call status.
    """
    now = _facade().timezone.now()
    with _facade().transaction.atomic():
        updated = (
            _facade()
            .StructuredCall.objects.filter(
                pk=call.pk, status=_facade().StructuredCallStatus.IN_PROGRESS
            )
            .update(
                status=_facade().StructuredCallStatus.FAILED,
                error=error[: _facade().MAX_ERROR_CHARS],
                error_category=category,
                updated_at=now,
            )
        )
    call.refresh_from_db()
    return bool(updated)


@_facade().budgeted
async def recover_delegated_approval(  # noqa: C901, PLR0912, PLR0913, PLR0915
    spec: StructuredCallSpec,
    call: StructuredCall,
    *,
    engine: Engine,
    workflow=None,
    context_builder: ContextBuilder | None = None,
    control: TurnControl | None = None,
) -> StructuredCallResult:
    """Resume a dead approval without re-executing a started tool or delegate."""
    from django_ergo.conversation.delegate import owner_only_refusal

    evidence = await _facade().sync_to_async(
        _facade()._delegated_recovery_evidence, thread_sensitive=True
    )(call.pk)
    call = (
        await _facade()
        .StructuredCall.objects.select_related("session")
        .aget(pk=call.pk)
    )
    if call.status != _facade().StructuredCallStatus.IN_PROGRESS:
        msg = "Delegated approval is no longer in progress"
        raise _facade().StructuredCallError(msg)
    session = call.session
    reason = ""
    category = "reconciliation"
    if not evidence or session is None or not getattr(engine, "delegates_turn", False):
        reason = "Delegated approval recovery could not validate the original decision and transcript."
    elif getattr(engine, "hard_refusal", ""):
        reason = f"Refused to run this turn on agy: {engine.hard_refusal}."
        category = "policy"
    elif evidence["state"] == "unknown":
        reason = "The approved tool may have started; its outcome is unknown. Reconcile the external action before retrying."
    elif await _facade().sync_to_async(owner_only_refusal, thread_sensitive=True)(
        session,
        engine.owner,
        bot_owner_only=getattr(engine, "bot_owner_only", None),
    ):
        reason = "Delegated approval recovery no longer has owner-only scope."
    elif (
        callable(getattr(control, "pending", None))
        and await _facade().sync_to_async(control.pending, thread_sensitive=True)()
    ):
        reason = "The request changed before delegated approval recovery."
    if reason:
        await _facade().sync_to_async(
            _facade()._fail_delegated_in_progress, thread_sensitive=True
        )(call, reason, category)
        return _facade().StructuredCallResult(call=call, parsed=None)

    transcript = _facade()._SessionTranscript(
        engine, call, await _facade()._extra_system(spec, context_builder)
    )
    user, workflow = await _facade()._session_people(session)
    run = _facade()._Run(
        engine,
        transcript,
        call,
        spec,
        user,
        workflow,
        allow_approvals=True,
        control=control,
    )
    item = evidence["pending"][0]
    batch = evidence["batch"]
    if evidence["state"] == "unstarted":
        if _facade()._delegate_approval_expired(call.metadata):
            await _facade().sync_to_async(
                _facade()._fail_delegated_in_progress, thread_sensitive=True
            )(
                call,
                "The delegated approval expired before recovery; the tool was not run.",
                "reconciliation",
            )
            return _facade().StructuredCallResult(call=call, parsed=None)
        if not run.needs_approval(item["name"]):
            await _facade().sync_to_async(
                _facade()._fail_delegated_in_progress, thread_sensitive=True
            )(
                call,
                "The approved tool is no longer approval-gated; it was not run.",
                "reconciliation",
            )
            return _facade().StructuredCallResult(call=call, parsed=None)
        if not _facade()._delegate_tool_revision_matches(
            run.toolkits, item, evidence.get("tool_revisions")
        ):
            await _facade().sync_to_async(
                _facade()._fail_delegated_in_progress, thread_sensitive=True
            )(
                call,
                "The approved tool's implementation or configuration changed before recovery; it was not run.",
                "reconciliation",
            )
            return _facade().StructuredCallResult(call=call, parsed=None)

        def fence():
            return (
                (callable(getattr(control, "pending", None)) and control.pending())
                or _facade()._delegate_approval_expired(call.metadata)
                or not _facade()._delegate_tool_revision_matches(
                    run.toolkits, item, evidence.get("tool_revisions")
                )
                or not _facade()._current_pending_review(
                    call.pk, evidence["pending"], claimed=True, tool_id=item["id"]
                )
            )

        token = _facade().approval_decision.set(
            {
                "id": batch["id"],
                "actor_id": batch["actor_id"],
                "call_id": batch["call_id"],
                "tool_use_id": item["id"],
            }
        )
        batch_token = _facade().authenticated_approval_batch.set(batch)
        try:
            result, is_error = await run.run_tool(
                item["name"], item["input"], item["id"], fence=fence, force_once=True
            )
        finally:
            _facade().authenticated_approval_batch.reset(batch_token)
            _facade().approval_decision.reset(token)
        if result is _facade()._REVOKED:
            await _facade().sync_to_async(
                _facade()._fail_delegated_in_progress, thread_sensitive=True
            )(
                call,
                "The request changed before the approved tool started.",
                "reconciliation",
            )
            return _facade().StructuredCallResult(call=call, parsed=None)
        recorded = False
    else:
        result, is_error, recorded = (
            evidence["result"],
            evidence["is_error"],
            evidence["recorded"],
        )
    if not recorded:
        if not await _facade()._append_delegate_result_once(
            call, item, result, is_error
        ):
            msg = "Delegated approval result was superseded"
            raise _facade().StructuredCallError(msg)
    if not await _facade().sync_to_async(
        _facade()._persist_delegate_result_marker, thread_sensitive=True
    )(call):
        msg = "Delegated approval result was superseded"
        raise _facade().StructuredCallError(msg)
    if not await _facade().sync_to_async(
        _facade()._mark_delegate_continuation, thread_sensitive=True
    )(call, fence=getattr(control, "pending", None)):
        msg = "Delegated approval recovery was already continued"
        raise _facade().StructuredCallError(msg)
    return await _facade()._delegated(
        run,
        continuation=[{"name": item["name"], "result": result, "is_error": is_error}],
    )
