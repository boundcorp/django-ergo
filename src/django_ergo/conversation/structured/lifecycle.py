# ruff: noqa: F821, SLF001

"""Structured call lifecycle."""

from __future__ import annotations

from ._facade import facade as _facade


def _lifecycle_approvals(call, approvals, stage):
    """Record approval evidence without persisting tool arguments or decisions."""
    try:
        from django_ergo.conversation.lifecycle import record_event

        for item in approvals:
            tool_id = (
                item.tool_use_id
                if isinstance(item, _facade().PendingApproval)
                else item["id"]
            )
            question_id = (
                _facade().hashlib.sha256(f"{call.pk}:{tool_id}".encode()).hexdigest()
            )
            record_event(
                stage,
                key=f"{stage}:{question_id}",
                task_id=str((call.metadata or {}).get("thread_message") or call.pk),
                thread_id=str(call.session_id or ""),
                turn_id=str(call.pk),
                question_id=question_id,
                tool_id=question_id,
                category="approval",
            )
    except Exception:  # noqa: BLE001 - instrumentation must never affect the turn
        _facade().log.debug("Could not record approval lifecycle")


def _lifecycle_thread_turn(call, stage):
    """Record the input boundary, not semantic acceptance of the message."""
    try:
        from django_ergo.conversation.lifecycle import record_event
        from django_ergo.conversation.models import ThreadMessage
        from django_ergo.settings import api_settings

        message_id = (call.metadata or {}).get("thread_message")
        if not message_id or not api_settings.LIFECYCLE_EVENTS_ENABLED:
            return
        message = ThreadMessage.objects.filter(pk=message_id).first()
        if message is None:
            return
        record_event(
            stage,
            key=f"{stage}:{message.pk}:{call.pk}",
            task_id=str(message.pk),
            message_id=str(message.pk),
            thread_id=str(call.session_id or ""),
            related_thread_id=str(message.sender_session_id or ""),
            turn_id=str(call.pk),
            category="handoff",
        )
        metadata = message.metadata or {}
        if (
            stage == "resumed"
            and metadata.get("worker_finished")
            and metadata.get("worker")
        ):
            record_event(
                stage,
                key=f"{stage}:{message.pk}:{call.pk}:{metadata['worker']}",
                task_id=str(metadata["worker"]),
                worker_id=str(metadata["worker"]),
                message_id=str(message.pk),
                thread_id=str(call.session_id or ""),
                turn_id=str(call.pk),
                category="worker_result",
            )
    except Exception:  # noqa: BLE001 - instrumentation must never affect the turn
        _facade().log.debug("Could not record thread turn lifecycle")


def _call_bot_name(call: StructuredCall) -> str:
    """The session's bot, without a query (this runs on the event loop)."""
    if call.session_id is None:
        return (call.metadata or {}).get("bot_name") or ""
    if not _facade().StructuredCall.session.is_cached(call):
        return ""
    return call.session.bot_name or ""


@_facade().contextlib.contextmanager
def _observed(call: StructuredCall):
    """Tell observers (Ergonaut's metrics) what this run of the loop used."""
    bot_name = _facade()._call_bot_name(call)
    before = {
        key: getattr(call, field) or 0 for key, field in _facade()._TOKEN_FIELDS.items()
    }
    cost_before = call.cost_usd
    turns_before = call.turns_used
    start = _facade().time.monotonic()
    _facade().structured_call_started.send_robust(
        sender=_facade().StructuredCall, call=call, bot_name=bot_name
    )
    try:
        yield
    finally:
        cost = None
        if call.cost_usd is not None:
            cost = float(call.cost_usd - (cost_before or 0))
        _facade().structured_call_finished.send_robust(
            sender=_facade().StructuredCall,
            call=call,
            bot_name=bot_name,
            duration=_facade().time.monotonic() - start,
            tokens={
                key: max(0, (getattr(call, field) or 0) - before[key])
                for key, field in _facade()._TOKEN_FIELDS.items()
            },
            cost_usd=cost,
            requests=max(0, call.turns_used - turns_before),
        )


@_facade().contextlib.contextmanager
def _scoped_max_tokens(engine: Engine, max_tokens: int | None):
    """Temporarily apply spec.max_tokens to a caller-supplied engine and restore it."""
    if max_tokens is None or not hasattr(engine, "max_tokens"):
        yield
        return
    previous = engine.max_tokens
    engine.max_tokens = max_tokens
    try:
        yield
    finally:
        engine.max_tokens = previous


@_facade().contextlib.contextmanager
def _scoped_thinking(
    engine: Engine,
    thinking_level: str | None,
    thinking_budget: int | None,
):
    """Temporarily apply spec thinking settings to a caller-supplied engine and restore them.

    Uses explicit ``is not None`` checks so ``thinking_budget=0`` is preserved.
    """
    has_level = thinking_level is not None and hasattr(engine, "thinking_level")
    has_budget = thinking_budget is not None and hasattr(engine, "thinking_budget")
    if not has_level and not has_budget:
        yield
        return
    prev_level = engine.thinking_level if has_level else None
    prev_budget = engine.thinking_budget if has_budget else None
    if has_level:
        engine.thinking_level = thinking_level
    if has_budget:
        engine.thinking_budget = thinking_budget
    try:
        yield
    finally:
        if has_level:
            engine.thinking_level = prev_level
        if has_budget:
            engine.thinking_budget = prev_budget


def _blocking_attention_payload(name: str, result: Any, is_error: bool) -> dict | None:
    """Recognize the human gate consistently for every tool execution path."""
    if name != "ergo_ask_human" or is_error:
        return None
    if isinstance(result, str):
        try:
            result = _facade().json.loads(result)
        except (TypeError, ValueError):
            return None
    if (
        isinstance(result, dict)
        and result.get("stage") == "blocking"
        and result.get("id")
    ):
        return result
    return None
