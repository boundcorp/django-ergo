# ruff: noqa: F821, SLF001

"""Structured call resume."""

from __future__ import annotations

from ._facade import facade as _facade


@_facade().budgeted
async def resume_structured_call(  # noqa: C901, PLR0912, PLR0913, PLR0915
    spec: StructuredCallSpec,
    call: StructuredCall,
    decisions: dict[str, bool],
    *,
    engine: Engine | None = None,
    engine_spec: EngineSpec | None = None,
    workflow=None,
    context_builder: ContextBuilder | None = None,
    control: TurnControl | None = None,
    revalidate_digest: str = "",
) -> StructuredCallResult:
    """Continue a call that stopped for approval.

    ``decisions`` maps tool_use_id to True (approved) or False (denied).
    Approved tools run; the rest go back to the model as declined.
    ``control`` works as in ``run_structured_call``.
    """
    if call.status != _facade().StructuredCallStatus.AWAITING_APPROVAL:
        msg = f"Call {call.pk} is not waiting for approval"
        raise _facade().StructuredCallError(msg)
    if (call.metadata or {}).get("pending_attention"):
        msg = "Call is waiting for an attention decision"
        raise _facade().StructuredCallError(msg)
    pending = (call.metadata or {}).get("pending_approvals", [])
    if revalidate_digest and (
        decisions
        or _facade().authenticated_approval_batch.get() is not None
        or revalidate_digest != _facade().approval_pending_digest(pending)
        or control is None
        or not callable(getattr(control, "pending", None))
        or not await _facade().sync_to_async(
            _facade()._current_pending_review, thread_sensitive=True
        )(call.pk, pending)
    ):
        msg = "Pending call is not eligible for revalidation"
        raise _facade().StructuredCallError(msg)

    if call.session_id is not None:
        session = await _facade().ConversationSession.objects.aget(pk=call.session_id)
        call.session = session
        active = await _facade()._session_engine(spec, session, engine, engine_spec)
        transcript = _facade()._SessionTranscript(
            active, call, await _facade()._extra_system(spec, context_builder)
        )
        user, workflow = await _facade()._session_people(session)
    else:
        active = engine or _facade()._engine(spec, engine_spec)
        transcript = _facade()._MemoryTranscript(active, call, call.transcript)
        user = await _facade().sync_to_async(lambda: call.user, thread_sensitive=True)()

    active_model = (getattr(active, "model", "") or "")[:100]
    if active_model and active_model != call.model_name:
        call.model_name = active_model
        await call.asave(update_fields=["model_name"])

    run = _facade()._Run(
        active,
        transcript,
        call,
        spec,
        user,
        workflow,
        allow_approvals=True,
        control=control,
    )
    delegated = call.engine_type == "antigravity"
    if not delegated and getattr(active, "delegates_turn", False):
        msg = "Cannot resume a non-delegated call on a delegate engine"
        raise _facade().StructuredCallError(msg)
    if delegated:
        from django_ergo.conversation.delegate import DELEGATE_FORBIDDEN_ENVELOPE_KEYS
        from django_ergo.conversation.delegate import owner_only_refusal

        batch = _facade().authenticated_approval_batch.get()
        revisions = (call.metadata or {}).get("delegate_tool_revisions")
        approving_any = any(value is True for value in decisions.values())
        reasons: list[str] = []
        if revalidate_digest:
            reasons.append("revalidate_digest")
        if bool(getattr(active, "hard_refusal", "")):
            reasons.append("hard_refusal")
        if any(
            key in (call.metadata or {}) for key in DELEGATE_FORBIDDEN_ENVELOPE_KEYS
        ):
            reasons.append("forbidden_envelope_keys")
        if approving_any and _facade()._delegate_approval_expired(call.metadata):
            reasons.append("expired")
        if not getattr(active, "delegates_turn", False):
            reasons.append("engine_not_delegated")
        if call.session_id is None:
            reasons.append("missing_session")
        if not isinstance(pending, list) or len(pending) != 1:
            reasons.append("invalid_pending_count")
        if not isinstance(batch, dict):
            reasons.append("missing_batch")
        else:
            if batch.get("shown_verified") is not True:
                reasons.append("shown_verified")
            if call.session_id is not None and str(batch.get("actor_id")) != str(
                session.user_id
            ):
                reasons.append("actor_mismatch")
            if batch.get("decisions") != decisions:
                reasons.append("decisions_mismatch")
        if isinstance(pending, list):
            for item in pending:
                if not isinstance(item, dict):
                    reasons.append("invalid_pending_item")
                elif decisions.get(item.get("id")) is True:
                    if not run.needs_approval(item.get("name", "")):
                        reasons.append("approval_gate_removed")
                    if not _facade()._delegate_tool_revision_matches(
                        run.toolkits, item, revisions
                    ):
                        reasons.append("tool_revision_mismatch")
        if (
            call.session_id is not None
            and getattr(active, "delegates_turn", False)
            and await _facade().sync_to_async(
                owner_only_refusal, thread_sensitive=True
            )(
                session,
                active.owner,
                bot_owner_only=getattr(active, "bot_owner_only", None),
            )
        ):
            reasons.append("owner_only_refusal")
        if (
            isinstance(pending, list)
            and len(pending) == 1
            and not await _facade().sync_to_async(
                _facade()._current_pending_review, thread_sensitive=True
            )(call.pk, pending)
        ):
            reasons.append("not_current_pending_review")
        if reasons:
            _facade().log.warning(
                "Delegated approval resume rejected for call=%s session=%s reasons=%s",
                call.pk,
                call.session_id,
                ",".join(reasons),
            )
            msg = "Delegated approval requires the authenticated owner and the current displayed call"
            raise _facade().StructuredCallError(msg)
    if revalidate_digest:
        for item in pending:
            toolkit = _facade().find_toolkit(run.toolkits, item["name"])
            supports = getattr(toolkit, "supports_pending_revalidation", None)
            if (
                not run.needs_approval(item["name"])
                or not callable(supports)
                or supports(item["name"]) is not True
            ):
                msg = "Pending call cannot be automatically approved"
                raise _facade().StructuredCallError(msg)
            review_input = _facade().copy.deepcopy(item["input"])
            try:
                allowed = await toolkit.auto_approve(
                    item["name"], review_input, item["id"]
                )
            except Exception as exc:
                msg = "Pending call was not automatically approved"
                raise _facade().StructuredCallError(msg) from exc
            allowed_ok = allowed is True or (
                isinstance(allowed, _facade().AutoApproveDecision)
                and allowed.decision == "allow"
            )
            if (
                not allowed_ok
                or review_input != item["input"]
                or await _facade().sync_to_async(
                    control.pending, thread_sensitive=True
                )()
            ):
                msg = "Pending call was not automatically approved"
                raise _facade().StructuredCallError(msg)
    claimed_at = _facade().timezone.now()
    if revalidate_digest or delegated:
        claimed = await _facade().sync_to_async(
            _facade()._claim_pending_review, thread_sensitive=True
        )(call, pending, claimed_at, delegate_batch=batch if delegated else None)
    else:
        claimed = (
            await _facade()
            .StructuredCall.objects.filter(
                pk=call.pk, status=_facade().StructuredCallStatus.AWAITING_APPROVAL
            )
            .aupdate(
                status=_facade().StructuredCallStatus.IN_PROGRESS, updated_at=claimed_at
            )
        )
    if not claimed:
        msg = f"Call {call.pk} was already answered or superseded"
        raise _facade().StructuredCallError(msg)
    call.status = _facade().StructuredCallStatus.IN_PROGRESS
    if (call.metadata or {}).get("attention_continuation", {}).get("state") in {
        "pending",
        "enqueued",
    }:
        call.metadata = {
            **call.metadata,
            "attention_continuation": {"state": "consumed"},
        }
    call.updated_at = claimed_at
    batch = _facade().authenticated_approval_batch.get()
    if batch is not None:
        fresh = await _facade().StructuredCall.objects.aget(pk=call.pk)
        fresh_metadata = fresh.metadata or {}
        if (
            not isinstance(batch, dict)
            or _facade().approval_pending_digest(
                fresh_metadata.get("pending_approvals")
            )
            != _facade().approval_pending_digest(pending)
            or batch not in fresh_metadata.get("authenticated_approval_decisions", [])
            or batch.get("call_id") != str(call.pk)
            or batch.get("decisions") != decisions
            or batch.get("pending_sha256") != _facade().approval_pending_digest(pending)
            or not batch.get("id")
            or not batch.get("actor_id")
        ):
            await (
                _facade()
                .StructuredCall.objects.filter(
                    pk=call.pk, status=_facade().StructuredCallStatus.IN_PROGRESS
                )
                .aupdate(status=_facade().StructuredCallStatus.AWAITING_APPROVAL)
            )
            call.status = _facade().StructuredCallStatus.AWAITING_APPROVAL
            msg = "Authenticated approval no longer matches the pending call"
            raise _facade().StructuredCallError(msg)
        call.metadata = fresh_metadata
    await _facade().sync_to_async(
        _facade()._lifecycle_approvals, thread_sensitive=True
    )(call, pending, "answer_received")
    authenticated = (
        isinstance(batch, dict)
        and batch.get("shown_verified") is True
        and batch.get("call_id") == str(call.pk)
        and batch.get("decisions") == decisions
        and batch.get("pending_sha256") == _facade().approval_pending_digest(pending)
        and bool(batch.get("id"))
        and bool(batch.get("actor_id"))
    )
    results = []
    blocking_attention = None
    for index, item in enumerate(pending):
        if revalidate_digest:

            def fence(item=item):
                return control.pending() or not _facade()._current_pending_review(
                    call.pk, pending, claimed=True, tool_id=item["id"]
                )

            result, is_error = await run.run_tool(
                item["name"],
                item["input"],
                item["id"],
                fence=fence,
                automatically_approved=True,
                force_once=True,
            )
            if result is _facade()._REVOKED:
                result, is_error = _facade()._NOT_RUN, True
        elif decisions.get(item["id"]) and not item.get("preview_error"):
            token = _facade().approval_decision.set(
                {
                    "id": batch["id"],
                    "actor_id": batch["actor_id"],
                    "call_id": batch["call_id"],
                    "tool_use_id": item["id"],
                }
                if authenticated and batch["decisions"].get(item["id"]) is True
                else None
            )
            try:

                def delegate_fence(item=item):
                    revs = (call.metadata or {}).get("delegate_tool_revisions")
                    return (
                        (
                            callable(getattr(control, "pending", None))
                            and control.pending()
                        )
                        or _facade()._delegate_approval_expired(call.metadata)
                        or not _facade()._delegate_tool_revision_matches(
                            run.toolkits, item, revs
                        )
                        or not _facade()._current_pending_review(
                            call.pk, pending, claimed=True, tool_id=item["id"]
                        )
                    )

                result, is_error = await run.run_tool(
                    item["name"],
                    item["input"],
                    item["id"],
                    fence=delegate_fence if delegated else None,
                    force_once=delegated,
                )
                if result is _facade()._REVOKED:
                    if delegated:
                        await _facade().sync_to_async(
                            _facade()._fail_delegated_in_progress, thread_sensitive=True
                        )(
                            call,
                            "Delegated approval was revoked before execution; the tool was not run.",
                            "reconciliation",
                        )
                        return _facade().StructuredCallResult(call=call, parsed=None)
                    result, is_error = _facade()._NOT_RUN, True
            finally:
                _facade().approval_decision.reset(token)
        elif item.get("preview_error"):
            result, is_error = "The preview failed; the tool was not executed.", True
        else:
            result, is_error = "The user declined this tool call.", True
        results.append((item["id"], result, is_error))
        attention = (
            _facade()._blocking_attention_payload(item["name"], result, is_error)
            if not delegated
            else None
        )
        if attention is not None:
            blocking_attention = {
                **attention,
                "item_id": str(attention["id"]),
                "tool_use_id": item["id"],
                "tool_name": item["name"],
            }
            results.extend(
                (rest["id"], _facade()._NOT_RUN, True) for rest in pending[index + 1 :]
            )
            break

    deferred_closed = bool((call.metadata or {}).get("deferred_tool_result_closed"))
    if delegated:
        item = pending[0]
        _, result, is_error = results[0]
        if not await _facade()._append_delegate_result_once(
            call, item, result, is_error
        ):
            msg = "Delegated approval result was superseded"
            raise _facade().StructuredCallError(msg)
    elif deferred_closed:
        lines = []
        by_id = {item["id"]: item for item in pending}
        for tool_use_id, tool_result, is_err in results:
            tool_name = (by_id.get(tool_use_id) or {}).get("name", tool_use_id)
            if decisions.get(tool_use_id):
                prefix = (
                    f"[super_admin approved {tool_name}; execution error]"
                    if is_err
                    else f"[super_admin approved and executed {tool_name}]"
                )
            else:
                prefix = f"[super_admin declined {tool_name}]"
            lines.append(f"{prefix}\n{tool_result}")
        await transcript.append_user(
            "\n\n".join(lines) or "[super_admin decision recorded]",
            system=True,
        )
    else:
        await transcript.append_tool_results(results)
    # A standalone transcript is only in memory until the call row is saved;
    # session transcripts have already persisted their results above.
    fields = ["metadata"]
    if call.session_id is None:
        await transcript.finish()
        fields.append("transcript")
    if delegated:
        if not await _facade().sync_to_async(
            _facade()._persist_delegate_result_marker, thread_sensitive=True
        )(call):
            msg = "Delegated approval result was superseded"
            raise _facade().StructuredCallError(msg)
    if not delegated:
        call.metadata = {
            k: v
            for k, v in call.metadata.items()
            if k
            not in (
                "pending_approvals",
                "telegram_non_blocking_escalation",
                "deferred_tool_result_closed",
            )
        }
        if blocking_attention is not None:
            call.metadata["pending_attention"] = blocking_attention
            call.status = _facade().StructuredCallStatus.AWAITING_APPROVAL
            fields.append("status")
        if blocking_attention is not None and _facade().apps.is_installed(
            "django_ergo.attention"
        ):
            from django_ergo.attention.service import persist_attention_suspension

            await _facade().sync_to_async(
                persist_attention_suspension, thread_sensitive=True
            )(call, update_fields=fields)
        else:
            await call.asave(update_fields=fields)
    await _facade().sync_to_async(
        _facade()._lifecycle_approvals, thread_sensitive=True
    )(call, pending, "resumed")
    if blocking_attention is not None:
        return _facade().StructuredCallResult(call=call, parsed=None)
    await _facade().sync_to_async(
        _facade()._lifecycle_approvals, thread_sensitive=True
    )(call, pending, "blocker_resolved")
    if delegated:
        if not await _facade().sync_to_async(
            _facade()._mark_delegate_continuation, thread_sensitive=True
        )(call, fence=getattr(control, "pending", None)):
            msg = "Delegated approval continuation was already started"
            raise _facade().StructuredCallError(msg)
        return await _facade()._delegated(
            run,
            continuation=[
                {"name": item["name"], "result": result, "is_error": error}
                for item, (_, result, error) in zip(pending, results, strict=True)
            ],
        )
    resolution = (call.metadata or {}).get("attention_resolution")
    if resolution:
        await transcript.append_user(
            "[Human attention decision]\n"
            + _facade().json.dumps(resolution, sort_keys=True),
            system=True,
        )
    return await _facade()._loop(run)
