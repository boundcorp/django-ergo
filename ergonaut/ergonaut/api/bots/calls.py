"""Call errors, context serialization and session access."""

from __future__ import annotations

from ergonaut.api import bots as _facade


def error_out(call: _facade.StructuredCall) -> dict:
    """The call's failure in plain words, with a hint (see ERROR_KINDS)."""
    if call.status == "turn_limited":
        return {
            "error_summary": f"Stopped after {call.turns_used} model calls without finishing.",
            "error_hint": "Resume to let it continue.",
        }
    if call.status != "failed" or not call.error:
        return {"error_summary": "", "error_hint": ""}
    if "max_tokens" in call.error:
        match = _facade.re.search(r"\((\d+) (?:output )?tokens\)", call.error)
        limit = f" ({match.group(1)} tokens)" if match else ""
        return {
            "error_summary": f"The response was cut off at the output limit{limit}.",
            "error_hint": (
                "An unfinished tool call was not saved. Resume and write long content in smaller pieces: "
                "one file per call and documents in parts of about 2,000 words."
            ),
        }
    for needles, summary, hint in _facade.ERROR_KINDS:
        if any(n in call.error for n in needles):
            return {"error_summary": summary, "error_hint": hint}
    first = call.error.strip().splitlines()[0][:200]
    return {"error_summary": f"The turn failed: {first}", "error_hint": "Resume to try again."}


def _non_bool_int(value: _facade.Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _normalize_context_sections(raw_sections: _facade.Any, *, include_text: bool) -> list[dict[str, _facade.Any]]:
    """Validate and normalize stored context section entries."""
    if not isinstance(raw_sections, list | tuple):
        return []
    normalized: list[dict[str, _facade.Any]] = []
    for section in raw_sections:
        if not isinstance(section, dict):
            continue
        raw_title = section.get("title")
        raw_complete = section.get("complete")
        tokens = _facade._non_bool_int(section.get("tokens"))
        entry: dict[str, _facade.Any] = {
            "title": raw_title if isinstance(raw_title, str) else "",
            "tokens": tokens if tokens is not None else 0,
            "complete": True if raw_complete is None else bool(raw_complete),
        }
        if include_text and isinstance(section.get("text"), str):
            entry["text"] = section["text"]
        normalized.append(entry)
    return normalized


def _normalize_context_native_messages(raw: _facade.Any) -> dict[str, _facade.Any] | None:
    if not isinstance(raw, dict) or (count := _facade._non_bool_int(raw.get("count"))) is None:
        return None
    return {"count": count, "first_sequence": _facade._non_bool_int(raw.get("first_sequence"))}


def _normalize_context_compaction(raw: _facade.Any) -> dict[str, _facade.Any] | None:
    if not isinstance(raw, dict):
        return None
    out = {
        "id": raw.get("id") if isinstance(raw.get("id"), str) else None,
        "upto_sequence": _facade._non_bool_int(raw.get("upto_sequence")),
        "message_count": _facade._non_bool_int(raw.get("message_count")),
        "reason": raw.get("reason") if isinstance(raw.get("reason"), str) else "",
        "created_at": raw.get("created_at") if isinstance(raw.get("created_at"), str) else "",
    }
    if "summary" in raw:
        out["summary"] = raw["summary"] if isinstance(raw["summary"], str) else ""
    return out


def _build_context_out(
    call: _facade.StructuredCall, raw_context: _facade.Any, *, include_text: bool
) -> dict[str, _facade.Any] | None:
    """Normalize a call's stored context snapshot for API responses."""
    if not isinstance(raw_context, dict):
        return None
    sections = _facade._normalize_context_sections(raw_context.get("sections"), include_text=include_text)
    raw_section_tokens = raw_context.get("section_tokens")
    section_tokens_by_title = (
        {
            title: tokens
            for title, raw_tokens in raw_section_tokens.items()
            if isinstance(title, str) and (tokens := _facade._non_bool_int(raw_tokens)) is not None
        }
        if isinstance(raw_section_tokens, dict)
        else None
    )
    section_tokens = (
        sum(section["tokens"] for section in sections)
        if sections
        else (sum(section_tokens_by_title.values()) if section_tokens_by_title else 0)
    )
    out: dict[str, _facade.Any] = {
        key: value
        for key, value in raw_context.items()
        if key
        not in {
            "sections",
            "section_tokens",
            "section_tokens_by_title",
            "active_skills",
            "prompt_chars",
            "tool_count",
            "compaction",
            "native_messages",
            "context_window",
            "estimated_tokens",
            "compact_at_tokens",
            "stubbed_results",
        }
    }
    if section_tokens_by_title is not None:
        out["section_tokens_by_title"] = section_tokens_by_title
    if "active_skills" in raw_context and isinstance(raw_context["active_skills"], list | tuple):
        out["active_skills"] = [skill for skill in raw_context["active_skills"] if isinstance(skill, str)]
    if (prompt_chars := _facade._non_bool_int(raw_context.get("prompt_chars"))) is not None:
        out["prompt_chars"] = prompt_chars
    if (tool_count := _facade._non_bool_int(raw_context.get("tool_count"))) is not None:
        out["tool_count"] = tool_count
    if "compaction" in raw_context:
        out["compaction"] = _facade._normalize_context_compaction(raw_context["compaction"])
    if "native_messages" in raw_context:
        out["native_messages"] = _facade._normalize_context_native_messages(raw_context["native_messages"])
    for key in ("context_window", "estimated_tokens", "compact_at_tokens", "stubbed_results"):
        if key in raw_context:
            out[key] = _facade._non_bool_int(raw_context[key])
    out["sections"] = sections
    out["section_tokens"] = section_tokens
    # The turn's total over all its requests; request_tokens is the largest single one.
    out["prompt_tokens"] = call.input_tokens + call.cache_creation_input_tokens + call.cache_read_input_tokens
    out["request_tokens"] = _facade._non_bool_int(raw_context.get("largest_request_tokens"))
    out["requests"] = _facade._non_bool_int(raw_context.get("requests"))
    return out


def context_out(call: _facade.StructuredCall) -> dict | None:
    raw_context = call.metadata.get("context") if isinstance(call.metadata, dict) else None
    return _facade._build_context_out(call, raw_context, include_text=False)


def call_out(call: _facade.StructuredCall, detail: bool = False) -> dict:
    out = {
        "id": str(call.id),
        "kind": call.kind,
        "status": call.status,
        "request": call.request,
        "response": call.response,
        "error": call.error,
        "first_sequence": call.first_sequence,
        "last_sequence": call.last_sequence,
        "model_name": call.model_name,
        "input_tokens": call.input_tokens,
        "output_tokens": call.output_tokens,
        "turns_used": call.turns_used,
        "context": _facade.context_out(call),
        "pending_approvals": (call.metadata or {}).get("pending_approvals", []),
        "tools": (call.metadata or {}).get("tools", []),
        "created_at": call.created_at,
        **_facade.error_out(call),
        "dismissed": bool((call.metadata or {}).get("dismissed")),
    }
    if detail:
        out.update(system_prompt=call.system_prompt, transcript=call.transcript, metadata=call.metadata)
    return out


def visible_sessions(user):
    qs = _facade.ConversationSession.objects.exclude(bot_name="").select_related("user")
    return qs if user.is_superuser else qs.filter(user=user)


def navigation_sessions(user):
    """Visible sessions excluding retired named chats, for navigation lists."""
    qs = _facade.visible_sessions(user)
    for bot in _facade.registry():
        retired = [name for name, chat in bot.definition.chats.items() if chat.retired]
        if retired:
            qs = qs.exclude(
                bot_name=bot.name,
                parent__isnull=True,
                metadata__bot_role="chat",
                metadata__chat__in=retired,
            )
    return qs


def debug_shortcut_available(user, session: _facade.ConversationSession) -> bool:
    """Only same-owner links can be read by the destination bot thread."""
    if (
        session.user_id != user.pk
        or not user.is_authenticated
        or user.get_username() not in _facade.settings.ERGONAUT_DEBUG_USERS
    ):
        return False
    bots = _facade.registry()
    if "devbox" not in bots:
        return False
    bot = bots.get("devbox")
    return _facade.may_use(bot, user) and bool(bot.definition.orchestration)


async def get_session(request, session_id) -> _facade.ConversationSession:
    return await _facade.aget_object_or_404(_facade.visible_sessions(request.auth), id=_facade.uuid_or_404(session_id))


__all__ = [
    "error_out",
    "_non_bool_int",
    "_normalize_context_sections",
    "_normalize_context_native_messages",
    "_normalize_context_compaction",
    "_build_context_out",
    "context_out",
    "call_out",
    "visible_sessions",
    "navigation_sessions",
    "debug_shortcut_available",
    "get_session",
]
