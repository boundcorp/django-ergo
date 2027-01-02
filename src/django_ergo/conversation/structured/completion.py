# ruff: noqa: F821, SLF001

"""Structured call completion."""

from __future__ import annotations

from ._facade import facade as _facade


async def _accept(run: _Run) -> BaseModel:
    """Complete the call with the output tool's accepted answer."""
    call, parsed = run.call, run.submit.accepted
    call.response = parsed.model_dump(mode="json")
    call.status = _facade().StructuredCallStatus.COMPLETED
    # Close the turn with the response as plain assistant text, so chat turns
    # and history readers see the answer.
    response_text = _facade()._response_text(parsed, call.response)
    if response_text:
        await run.transcript.append_response_text(response_text)
        if isinstance(run.transcript, _facade()._SessionTranscript):
            from django_ergo.conversation.message_tags import notify_message_created

            reply_msg = (
                await run.transcript.session.messages.filter(role="assistant")
                .prefetch_related("content_blocks")
                .order_by("-sequence")
                .afirst()
            )
            if reply_msg is not None:
                await _facade().sync_to_async(
                    notify_message_created, thread_sensitive=True
                )(reply_msg)
    return parsed


async def _take_text_answer(run: _Run, events) -> tuple[bool, str | None]:
    """Take a plain-text answer as the output tool's call, if the spec allows it.

    Models sometimes answer in plain text even when every turn in their
    history ends with the output tool. Nudging them costs a second model call
    for the same answer; storing the text as the tool call keeps the history
    showing only answers given through the tool.

    Returns ``(accepted, validation_error)``.
    """
    spec = run.spec
    text = "".join(e.text for e in events if e.event_type == "text" and e.text)
    if spec.text_output is None or not text.strip():
        return False, None
    try:
        arguments = spec.text_output(text.strip())
    except ValueError as exc:
        run.submit.validation_failures += 1
        return False, str(exc)
    try:
        run.submit.execute_tool(spec.output_tool_name, arguments)
    except ValueError as exc:
        return False, str(exc)
    call_id = f"ergo_text_{_facade().uuid.uuid4().hex[:16]}"
    await run.transcript.answer_as_tool_call(call_id, spec.output_tool_name, arguments)
    run.call.metadata = {**(run.call.metadata or {}), "text_answer": True}
    return True, None


def _engine(spec: StructuredCallSpec, engine_spec: EngineSpec | None) -> Engine:
    base = engine_spec or _facade().get_default_engine_spec()
    config = dict(base.config)
    if spec.max_tokens is not None:
        config["max_tokens"] = spec.max_tokens
    if spec.thinking_level is not None:
        config["thinking_level"] = spec.thinking_level
    if spec.thinking_budget is not None:
        config["thinking_budget"] = spec.thinking_budget
    return _facade().build_engine(
        _facade().EngineSpec(base.engine_type, base.transport_type, config)
    )


async def _session_engine(
    spec: StructuredCallSpec,
    session: ConversationSession,
    engine: Engine | None,
    engine_spec: EngineSpec | None = None,
) -> Engine:
    if engine is None and engine_spec is not None:
        engine = _facade()._engine(spec, engine_spec)
    elif engine is None:
        from django_ergo.conversation.manager import SessionManager

        engine = await SessionManager().get_engine(session)
        if spec.max_tokens is not None:
            engine.max_tokens = spec.max_tokens
        if spec.thinking_level is not None and hasattr(engine, "thinking_level"):
            engine.thinking_level = spec.thinking_level
        if spec.thinking_budget is not None and hasattr(engine, "thinking_budget"):
            engine.thinking_budget = spec.thinking_budget
    # Any engine can take a session's next turn (messages are engine-neutral);
    # note the one this turn runs on.
    engine_type = getattr(engine, "engine_type", "") or session.engine_type
    transport = getattr(engine, "transport_type", "") or session.transport_type
    if (engine_type, transport) != (session.engine_type, session.transport_type):
        session.engine_type, session.transport_type = engine_type, transport
        await session.asave(update_fields=["engine_type", "transport_type"])
    return engine
