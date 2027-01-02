# ruff: noqa: F821, SLF001

"""Structured call revision."""

from __future__ import annotations

from ._facade import facade as _facade


async def revise_structured_call(  # noqa: PLR0913
    spec: StructuredCallSpec,
    call: StructuredCall,
    message: str | Sequence[str | MediaPart],
    *,
    engine: Engine | None = None,
    engine_spec: EngineSpec | None = None,
    workflow=None,
    attachments: list[Attachment] | None = None,
    media: Sequence[MediaPart] | None = None,
) -> StructuredCallResult:
    """Correct a call with a follow-up message ("make the title shorter").

    The result is a new call whose ``parent`` is ``call``. A standalone call
    replays its transcript; a call inside a session simply adds another
    structured turn to that session.
    """
    if call.session_id is not None:
        session = await _facade().ConversationSession.objects.aget(pk=call.session_id)
        return await _facade().run_structured_call(
            spec,
            message,
            session=session,
            engine=engine,
            engine_spec=engine_spec,
            parent=call,
            attachments=attachments,
            media=media,
        )
    active = engine or _facade()._engine(spec, engine_spec)
    if call.engine_type and call.engine_type != getattr(active, "engine_type", ""):
        msg = (
            f"Call {call.pk} ran on {call.engine_type}; its transcript can't be "
            f"replayed on {active.engine_type}"
        )
        raise _facade().StructuredCallError(msg)
    user = await _facade().sync_to_async(lambda: call.user, thread_sensitive=True)()
    return await _facade().run_structured_call(
        spec,
        message,
        user=user,
        engine=active,
        workflow=workflow,
        attachments=attachments,
        media=media,
        parent=call,
    )


def render_call(call: StructuredCall) -> str:
    """Short text form of a call, for logs and history readers."""
    body = (
        _facade().json.dumps(call.response) if call.response is not None else call.error
    )
    return f"[{call.kind} {call.status}] {call.request[:80]!r} -> {body}"
