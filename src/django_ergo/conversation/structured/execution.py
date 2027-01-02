# ruff: noqa: F821, SLF001

"""Structured call execution."""

from __future__ import annotations

from ._facade import facade as _facade


async def _run_loop(run: _Run) -> StructuredCallResult:  # noqa: C901, PLR0912, PLR0915
    call, spec, transcript, meter = run.call, run.spec, run.transcript, run.meter
    max_turns = (
        spec.max_turns if meter is None else min(spec.max_turns, meter.budget.max_turns)
    )
    threshold = _facade().soft_budget_threshold(max_turns)
    soft_warned = bool((call.metadata or {}).get("soft_budget_warning_sent", False))
    parsed = None
    approvals: list[PendingApproval] = []
    finished = False
    text_validation_failures = 0
    next_attempt_kind: AttemptKind = "initial"
    while call.turns_used < max_turns:
        if await run.steer():
            _facade()._stop(call)
            finished = True
            break
        if meter is not None and (halted := meter.before_request(call, run.engine)):
            _facade()._budget_stop(call, meter, halted)
            finished = True
            break
        call.turns_used += 1
        turn_kind: AttemptKind = next_attempt_kind
        next_attempt_kind = "initial"
        schemas, note = run.tool_schemas, ""
        if spec.wrap_up and run.submit is not None and call.turns_used == max_turns:
            schemas = (
                _facade().collect_toolkit_schemas([run.submit], run.adapter) or None
            )
            note = _facade()._wrap_up_note(spec, max_turns)
        elif (
            not soft_warned
            and threshold is not None
            and threshold <= call.turns_used < max_turns
        ):
            note = _facade().soft_budget_warning(max_turns - call.turns_used)
            soft_warned = True
            call.metadata = {
                **(call.metadata or {}),
                "soft_budget_warning_sent": True,
            }
        try:
            if meter is None:

                def _record_retry_attempt(
                    *,
                    kind: AttemptKind,
                    succeeded: bool,
                    err: BaseException | None,
                ) -> None:
                    run.record_attempt(
                        kind=kind,
                        succeeded=succeeded,
                        error=err,
                        usage=getattr(transcript, "last_attempt_usage", None)
                        if succeeded
                        else None,
                    )

                events = await _facade()._with_retry(
                    lambda schemas=schemas, note=note: transcript.respond(
                        schemas, note
                    ),
                    initial_kind=turn_kind,
                    retry_rate_limits=spec.retry_rate_limits,
                    on_attempt=_record_retry_attempt,
                )
            else:  # no retry: a retried request is a second, unbudgeted request
                try:
                    events = await meter.respond(
                        transcript, run.engine, call, schemas, note
                    )
                except BaseException as meter_exc:
                    if not isinstance(meter_exc, _facade().BudgetExceeded):
                        run.record_attempt(
                            kind=turn_kind, succeeded=False, error=meter_exc
                        )
                    raise
                else:
                    run.record_attempt(
                        kind=turn_kind,
                        succeeded=True,
                        usage=getattr(transcript, "last_attempt_usage", None),
                    )
        except _facade().BudgetExceeded as e:
            _facade()._budget_stop(call, meter, e)
            finished = True
            break
        except Exception as e:
            if _facade().is_uncertain_transport_error(e):
                if isinstance(e, _facade().UncertainTransportError):
                    uncertain = e
                    uncertain.attempts = tuple(run.attempts)
                else:
                    uncertain = _facade().UncertainTransportError(
                        f"API call failed with uncertain transport outcome: {e}",
                        provider=str(getattr(run.engine, "engine_type", "") or ""),
                        model=str(
                            getattr(run.engine, "model", "") or call.model_name or ""
                        ),
                        status_code=_facade().extract_status_code(e),
                        cause=e,
                        attempts=tuple(run.attempts),
                    )
                _facade()._fail(
                    call, f"API call failed: {uncertain}", "uncertain_transport"
                )
                await transcript.finish()
                call.error = call.error[: _facade().MAX_ERROR_CHARS]
                await call.asave()
                if uncertain is e:
                    raise
                raise uncertain from e
            _facade()._fail(call, f"API call failed: {e}", _facade()._error_category(e))
            finished = True
            break

        if call.turns_used == 1:
            await _facade().sync_to_async(
                _facade()._lifecycle_thread_turn, thread_sensitive=True
            )(call, "resumed")

        stop = next(
            (
                e.raw.get("stop_reason") or e.raw.get("finish_reason")
                for e in events
                if e.event_type == "done"
            ),
            None,
        )
        if stop in _facade()._REFUSAL_STOPS:
            # Nothing in the response is usable (a refusal can come mid-stream,
            # after partial output), and nudging only repeats the refusal or
            # makes the model give up on its task. Fail so the chat can offer
            # the turn on another model.
            category = next(
                (
                    e.raw.get("refusal_category")
                    for e in events
                    if e.event_type == "done"
                ),
                None,
            )
            detail = f": {category}" if category else ""
            _facade()._fail(
                call,
                f"{_facade().REFUSAL_ERROR}{detail}). Try another model.",
                "refusal",
            )
            finished = True
            break

        tool_events = [e for e in events if e.event_type == "tool_use"]
        if meter is not None and (over := meter.after_request(call)):
            # A tool call the model made must be answered in the history even though it won't run.
            if tool_events:
                await transcript.append_tool_results(
                    [
                        (e.tool_use["id"], _facade()._BUDGET_NOT_RUN, True)
                        for e in tool_events
                    ]
                )
            _facade()._budget_stop(call, meter, over)
            finished = True
            break
        if tool_events:
            prev_validation_failures = (
                run.submit.validation_failures if run.submit is not None else 0
            )
            results = []
            interrupted = False
            for index, event in enumerate(tool_events):
                name, args = run.adapter.parse_tool_call(event.tool_use)
                tool_id = event.tool_use["id"]
                if stop in _facade()._MAX_TOKENS_STOPS:
                    # The reply was cut off, so this call's arguments may be
                    # incomplete (often {}): never run or ask approval for it.
                    chars = event.tool_use.get("argument_chars")
                    detail = (
                        f" Received {chars} argument characters before truncation."
                        if chars is not None
                        else ""
                    )
                    results.append(
                        (tool_id, _facade()._TRUNCATED_TOOL_CALL + detail, True)
                    )
                    continue
                if event.tool_use.get("invalid_arguments"):
                    # The engine couldn't parse the arguments: don't guess.
                    results.append((tool_id, _facade()._INVALID_TOOL_ARGUMENTS, True))
                    continue
                needs_approval = run.needs_approval(name)
                executed = False
                if needs_approval and run.allow_approvals:
                    verdict = await run.autoapprove(name, args, tool_id)
                    if verdict.decision == "allow":
                        result, is_error = await run.run_tool(
                            name,
                            args,
                            tool_id,
                            fence=run.fence,
                            automatically_approved=True,
                        )
                        if result is not _facade()._REVOKED:
                            executed = True
                        else:
                            # A message or stop arrived between review and execution.
                            run.review_signal = await run.control.check()
                    elif verdict.decision == "deny":
                        detail = f": {verdict.reason}" if verdict.reason else ""
                        results.append(
                            (tool_id, f"{name} denied by policy{detail}", True)
                        )
                        continue
                if run.review_signal is not None:
                    signal, run.review_signal = run.review_signal, None
                    # Every tool call gets its result before the messages that
                    # changed the request go into the history.
                    results.extend(
                        (a.tool_use_id, _facade()._NOT_RUN, True) for a in approvals
                    )
                    approvals.clear()
                    results.extend(
                        (pending.tool_use["id"], _facade()._NOT_RUN, True)
                        for pending in tool_events[index:]
                    )
                    await transcript.append_tool_results(results)
                    for message in signal.messages:
                        await transcript.append_user(
                            message.text, message.attachments, author=message.author
                        )
                    if signal.stop:
                        _facade()._stop(call)
                        finished = True
                    interrupted = True
                    break
                if needs_approval and not executed:
                    if run.allow_approvals:
                        preview = await run.approval_preview(name, args)
                        approvals.append(
                            _facade().PendingApproval(
                                tool_use_id=tool_id,
                                tool_name=name,
                                arguments=args,
                                preview=preview.text if preview else "",
                                preview_error=preview.is_error if preview else False,
                            )
                        )
                        continue
                    result, is_error = (
                        f"{name} requires approval, which this call cannot request",
                        True,
                    )
                elif not executed:
                    result, is_error = await run.run_tool(name, args, tool_id)
                results.append((tool_id, result, is_error))
                attention = _facade()._blocking_attention_payload(
                    name, result, is_error
                )
                if attention is not None:
                    call.metadata = {
                        **(call.metadata or {}),
                        "pending_attention": {
                            **attention,
                            "item_id": str(attention["id"]),
                            "tool_use_id": tool_id,
                            "tool_name": name,
                        },
                    }
                    # Close every announced call without executing tools after
                    # the human gate (including earlier deferred approvals).
                    results.extend(
                        (a.tool_use_id, _facade()._NOT_RUN, True) for a in approvals
                    )
                    approvals.clear()
                    results.extend(
                        (pending.tool_use["id"], _facade()._NOT_RUN, True)
                        for pending in tool_events[index + 1 :]
                    )
                    call.status = _facade().StructuredCallStatus.AWAITING_APPROVAL
                    finished = True
                    break
            if interrupted:
                if finished:
                    break
                continue
            if results:
                await transcript.append_tool_results(results)
            if (call.metadata or {}).get("pending_attention"):
                break
            if approvals:
                call.status = _facade().StructuredCallStatus.AWAITING_APPROVAL
                call.metadata = {
                    **call.metadata,
                    "pending_approvals": [
                        {
                            "id": a.tool_use_id,
                            "name": a.tool_name,
                            "input": a.arguments,
                            **({"preview": a.preview} if a.preview else {}),
                            **({"preview_error": True} if a.preview_error else {}),
                        }
                        for a in approvals
                    ],
                }
                finished = True
                break
            if run.submit is not None and run.submit.accepted is not None:
                parsed = await _facade()._accept(run)
                finished = True
                break
            if (
                run.submit is not None
                and spec.max_validation_retries is not None
                and run.submit.validation_failures > spec.max_validation_retries
            ):
                _facade()._fail(
                    call,
                    (
                        f"Output failed validation {run.submit.validation_failures} "
                        f"time(s) (limit: {spec.max_validation_retries} retries)"
                    ),
                    "validation",
                )
                finished = True
                break
            if (
                run.submit is not None
                and run.submit.validation_failures > prev_validation_failures
            ):
                next_attempt_kind = "schema_repair"
            continue

        if stop in _facade()._MAX_TOKENS_STOPS:
            if meter is not None:
                left = max(
                    meter.budget.max_output_tokens - (call.output_tokens or 0), 0
                )
                cut = f"the response was cut off at its output limit ({left} output tokens were left)"
                _facade()._budget_stop(
                    call, meter, _facade().BudgetExceeded(cut, limit="output_tokens")
                )
                finished = True
                break
            budget = getattr(transcript.engine, "max_tokens", None)
            limit = f" ({budget} tokens)" if budget is not None else ""
            _facade()._fail(
                call,
                "The model's response was cut off at the max_tokens output "
                f"limit{limit}. The unfinished tool call was not saved. Write "
                "long content in smaller pieces: one file per call, and split "
                "documents into parts of about 2,000 words.",
                "model",
            )
            finished = True
            break

        if run.submit is not None:
            accepted, text_validation_error = await _facade()._take_text_answer(
                run, events
            )
            if accepted:
                parsed = await _facade()._accept(run)
                finished = True
                break
            if (
                text_validation_error is not None
                and spec.max_validation_retries is not None
                and run.submit.validation_failures > spec.max_validation_retries
            ):
                _facade()._fail(
                    call,
                    (
                        f"Output failed validation {run.submit.validation_failures} "
                        f"time(s) (limit: {spec.max_validation_retries} retries): "
                        f"{text_validation_error}"
                    ),
                    "validation",
                )
                finished = True
                break
            nudge = _facade()._submit_nudge(spec.output_tool_name, events)
            if text_validation_error is not None:
                nudge = f"{nudge}\n\n{text_validation_error}"
            await transcript.append_user(nudge, system=True)
            next_attempt_kind = "schema_repair"
            continue

        text = "".join(e.text for e in events if e.event_type == "text" and e.text)
        try:
            parsed = spec.parse_text(text)
        except Exception as e:  # noqa: BLE001 — fed back to the model
            text_validation_failures += 1
            if (
                spec.max_validation_retries is not None
                and text_validation_failures > spec.max_validation_retries
            ):
                _facade()._fail(
                    call,
                    (
                        f"Output failed validation {text_validation_failures} "
                        f"time(s) (limit: {spec.max_validation_retries} retries): {e}"
                    ),
                    "validation",
                )
                finished = True
                break
            await transcript.append_user(
                f"Your response failed validation: {e}. "
                "Please correct your output and try again.",
                system=True,
            )
            next_attempt_kind = "schema_repair"
            continue
        call.response = parsed
        call.status = _facade().StructuredCallStatus.COMPLETED
        finished = True
        break

    if not finished:
        if meter is not None:
            reached = f"reached the limit of {max_turns} model turns"
            _facade()._budget_stop(
                call, meter, _facade().BudgetExceeded(reached, limit="max_turns")
            )
        else:
            call.status = _facade().StructuredCallStatus.TURN_LIMITED
            call.error = f"No valid output after {spec.max_turns} turns"

    if meter is not None:
        call.metadata = {**(call.metadata or {}), "budget": meter.summary(call)}
    await transcript.finish()
    call.error = call.error[: _facade().MAX_ERROR_CHARS]
    if (call.metadata or {}).get("pending_attention") and _facade().apps.is_installed(
        "django_ergo.attention"
    ):
        # Serialize persistence against item closure when attention is installed.
        from django_ergo.attention.service import persist_attention_suspension

        await _facade().sync_to_async(
            persist_attention_suspension, thread_sensitive=True
        )(call)
    else:
        await call.asave()
    if approvals:
        await _facade().sync_to_async(
            _facade()._lifecycle_approvals, thread_sensitive=True
        )(call, approvals, "blocker_created")
    return _facade().StructuredCallResult(
        call=call,
        parsed=parsed,
        approvals=approvals,
        attempts=tuple(run.attempts),
    )
