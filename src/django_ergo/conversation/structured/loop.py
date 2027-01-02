# ruff: noqa: F821, SLF001

"""Structured call loop."""

from __future__ import annotations

from ._facade import facade as _facade


async def _loop(run: _Run) -> StructuredCallResult:
    """Run the call to its end; a crash marks it FAILED instead of leaving it in progress."""
    with (
        _facade()._observed(run.call),
        _facade()._scoped_max_tokens(run.engine, run.spec.max_tokens),
        _facade()._scoped_thinking(
            run.engine, run.spec.thinking_level, run.spec.thinking_budget
        ),
    ):
        return await _facade()._loop_inner(run)


async def _loop_inner(run: _Run) -> StructuredCallResult:
    token = _facade().current_call.set(run.call)
    retry_token = _facade().automatic_request_retries.set(
        _facade().automatic_request_retries.get()
        and (run.call.metadata or {}).get("model_retry_policy") != "never"
    )
    try:
        return await _facade()._run_loop(run)
    except BaseException as e:
        call = run.call
        if call.status == _facade().StructuredCallStatus.IN_PROGRESS:
            _facade()._fail(
                call, f"Crashed: {e!r}"[: _facade().MAX_ERROR_CHARS], "crash"
            )
            try:
                await call.asave()
            except Exception:  # noqa: BLE001
                _facade().log.exception(
                    "Could not record the crash of call %s", call.pk
                )
        raise
    finally:
        _facade().current_call.reset(token)
        _facade().automatic_request_retries.reset(retry_token)
