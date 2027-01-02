# ruff: noqa: F821, SLF001

"""Structured call delegation."""

from __future__ import annotations

from ._facade import facade as _facade


async def _delegated_or_fallback(  # noqa: PLR0913
    run: _Run,
    *,
    session,
    initial_seed=None,
    compaction_engine_factory=None,
    allow_public_compaction_factory: bool = False,
    context_builder: ContextBuilder | None = None,
) -> StructuredCallResult:
    from django_ergo.conversation.delegate import DelegatePreStartFallback

    try:
        return await _facade()._delegated(run, initial_seed=initial_seed)
    except DelegatePreStartFallback as fb:
        fb_spec = _facade().EngineSpec(**fb.fallback_spec)
        fb_engine = _facade()._engine(run.spec, fb_spec)
        compacted = None
        if session is not None:
            fb_engine = await _facade()._session_engine(run.spec, session, fb_engine)
            if run.spec.budget is None:
                compacted = await _facade().maybe_compact(
                    session,
                    fb_engine,
                    engine_factory=compaction_engine_factory,
                    allow_public_factory=allow_public_compaction_factory,
                )
                if compacted is not None:
                    await _facade().sync_to_async(
                        _facade()._prune_compacted_skills, thread_sensitive=True
                    )(
                        run.spec.toolkits,
                        session,
                        fb_engine,
                        compacted.upto_sequence,
                        run.call.request or "",
                    )
        call = run.call
        call.engine_type = getattr(fb_engine, "engine_type", "") or call.engine_type
        call.model_name = (getattr(fb_engine, "model", "") or "")[:100]
        call.metadata = {
            **(call.metadata or {}),
            "subscription": (
                getattr(fb_engine, "transport_type", "") == "cli"
                or getattr(fb_engine, "engine_type", "") == "antigravity"
            ),
            "delegate_skipped": {
                "reason": fb.reason,
                "stage": fb.stage,
                "fallback_engine": f"{fb_spec.engine_type}/{fb_spec.transport_type}",
            },
        }
        await call.asave(update_fields=["engine_type", "model_name", "metadata"])
        run.transcript.engine = fb_engine
        if compacted is not None:
            (
                run.transcript.extra_system,
                run.transcript.sections,
            ) = await _facade()._extra_system(run.spec, context_builder)
            await _facade()._record_tools(call, run.spec)
        if initial_seed is not None:
            await initial_seed()
        fb_run = _facade()._Run(
            fb_engine,
            run.transcript,
            call,
            run.spec,
            run.user,
            run.workflow,
            run.allow_approvals,
            run.control,
        )
        return await _facade()._loop(fb_run)


async def _delegated(
    run: _Run, *, continuation=None, initial_seed=None
) -> StructuredCallResult:
    """An external agent runs the whole turn (conversation.delegate)."""
    from django_ergo.conversation.delegate import DelegatePreStartFallback
    from django_ergo.conversation.delegate import run_delegated

    call = run.call
    token = _facade().current_call.set(call)
    try:
        with _facade()._observed(call):
            return await run_delegated(
                run, continuation=continuation, initial_seed=initial_seed
            )
    except DelegatePreStartFallback:
        raise
    except BaseException as e:
        if call.status == _facade().StructuredCallStatus.IN_PROGRESS:
            _facade()._fail(
                call, f"Crashed: {e!r}"[: _facade().MAX_ERROR_CHARS], "crash"
            )
            with _facade().contextlib.suppress(Exception):
                await call.asave()
        raise
    finally:
        _facade().current_call.reset(token)
