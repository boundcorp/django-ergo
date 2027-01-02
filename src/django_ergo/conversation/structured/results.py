# ruff: noqa: F821, SLF001

"""Structured call results."""

from __future__ import annotations

from ._facade import facade as _facade


async def _save_usage(call: StructuredCall) -> None:
    """Save a call's running usage and cost (it's saved in full when it ends)."""
    if call.pk is not None:
        await call.asave(update_fields=_facade().USAGE_FIELDS)


def _storable(messages: list[dict]) -> list[dict]:
    """Messages for the transcript field, with attachment bytes left out."""
    stored = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            message = {  # noqa: PLW2901
                **message,
                "content": [_facade()._strip_bytes(b) for b in content],
            }
        stored.append(message)
    return stored


def _strip_bytes(block: dict) -> dict:  # noqa: PLR0911
    kind = block.get("type")
    if _facade().is_ref(block):
        return _facade().storable_ref(block)
    if isinstance(block.get("content"), list):  # a tool_result's text and images
        return {
            **block,
            "content": [_facade()._strip_bytes(b) for b in block["content"]],
        }
    if kind == "media_part" and block.get("data"):
        mime = block.get("mime_type") or "application/octet-stream"
        return {"type": "text", "text": f"[media attachment ({mime}), not stored]"}
    if kind in {"image", "document"} and block.get("source", {}).get("type") == (
        "base64"
    ):
        return {"type": "text", "text": f"[{kind} attachment, not stored]"}
    if kind == "image_url" and block["image_url"]["url"].startswith("data:"):
        return {"type": "text", "text": "[image attachment, not stored]"}
    if kind in {"file", "input_audio"}:
        return {"type": "text", "text": f"[{kind} attachment, not stored]"}
    return block


def _fail(call: StructuredCall, error: str, category: str = "other") -> None:
    call.status = _facade().StructuredCallStatus.FAILED
    call.error = error
    call.error_category = category


def _stop(call: StructuredCall) -> None:
    call.status = _facade().StructuredCallStatus.STOPPED
    call.error = _facade().STOPPED_NOTICE


def _budget_stop(
    call: StructuredCall, meter: BudgetMeter, stop: BudgetExceeded
) -> None:
    """End a budgeted call at a limit: failed, with what was reached and used (not model-written)."""
    meter.stopped = stop.limit
    _facade()._fail(call, meter.explain(call, stop), _facade().BUDGET_ERROR_CATEGORY)


def soft_budget_threshold(total_budget: int) -> int | None:
    """Return the 80% call/step threshold when the budget is large enough."""
    if total_budget < _facade().MIN_SOFT_BUDGET_TURNS:
        return None
    threshold = (total_budget * 4) // _facade().MIN_SOFT_BUDGET_TURNS
    return threshold if threshold < total_budget else None


def soft_budget_warning(remaining: int) -> str:
    """Concise wrap-up notice shown once when 80% of a turn budget is used."""
    return (
        f"{remaining} tool calls remaining in this turn — "
        "dispatch your worker or wrap up cleanly"
    )


def _wrap_up_note(spec: StructuredCallSpec, max_turns: int) -> str:
    return (
        f"This is your last step for this turn ({max_turns} steps used). "
        f"No other tools are available now. Call {spec.output_tool_name} with what "
        'you finished, what is left, and that the user can say "continue" to '
        "carry on."
    )


def _response_text(parsed: Any, response: Any) -> str:
    """How a response reads as the turn's final assistant message."""
    as_message = getattr(parsed, "as_message", None)
    if callable(as_message):
        return as_message()
    return _facade().json.dumps(response, indent=2)
