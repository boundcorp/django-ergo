# ruff: noqa: F821, SLF001

"""Structured call context."""

from __future__ import annotations

from ._facade import facade as _facade


def _append_nonempty_str(value: Any, parts: list[str]) -> None:
    if isinstance(value, str) and value:
        parts.append(value)


def _collect_tool_call_names(call: dict[str, Any], parts: list[str]) -> None:
    _facade()._append_nonempty_str(call.get("tool_name"), parts)
    _facade()._append_nonempty_str(call.get("name"), parts)
    fn = call.get("function")
    if isinstance(fn, dict):
        _facade()._append_nonempty_str(fn.get("tool_name"), parts)
        _facade()._append_nonempty_str(fn.get("name"), parts)


def _collect_nested_text_fields(
    block: dict[str, Any], keys: tuple[str, ...], parts: list[str]
) -> None:
    for key in keys:
        nested = block.get(key)
        if isinstance(nested, str | list | tuple):
            _facade()._collect_text_values(nested, parts)


def _collect_dict_text_values(block: dict[str, Any], parts: list[str]) -> None:
    raw_type = block.get("type")
    block_type = raw_type if isinstance(raw_type, str) or raw_type is None else ""
    if block_type in _facade()._NON_TEXT_BLOCK_TYPES:
        return
    if block_type in _facade()._TOOL_CALL_BLOCK_TYPES or isinstance(
        block.get("function"), dict
    ):
        _facade()._collect_tool_call_names(block, parts)
        return
    if block_type == "tool_result" or block.get("role") == "tool":
        _facade()._append_nonempty_str(block.get("tool_name"), parts)
        _facade()._append_nonempty_str(block.get("name"), parts)
        _facade()._append_nonempty_str(block.get("text"), parts)
        _facade()._collect_nested_text_fields(block, ("content",), parts)
        return
    if block_type not in _facade()._TEXT_BLOCK_TYPES:
        return

    _facade()._append_nonempty_str(block.get("text"), parts)
    _facade()._append_nonempty_str(block.get("tool_name"), parts)
    _facade()._collect_nested_text_fields(block, ("content", "parts"), parts)
    tool_calls = block.get("tool_calls")
    if isinstance(tool_calls, list | tuple):
        for tool_call in tool_calls:
            if isinstance(tool_call, dict):
                _facade()._collect_tool_call_names(tool_call, parts)


def _collect_text_values(value: Any, parts: list[str]) -> None:
    """Extract only conversational text and tool names for skill-pruning checks."""
    if isinstance(value, str):
        _facade()._append_nonempty_str(value, parts)
    elif isinstance(value, list | tuple):
        for item in value:
            _facade()._collect_text_values(item, parts)
    elif isinstance(value, dict):
        _facade()._collect_dict_text_values(value, parts)


def _prune_compacted_skills(toolkits, session, engine, upto_sequence, message):
    """Keep skills named in the retained tail or the incoming turn."""
    skills = [
        kit for kit in toolkits if callable(getattr(kit, "prune_compacted", None))
    ]
    if not skills:
        return
    try:
        rows = engine.history_rows(session, upto_sequence)
        parts: list[str] = []
        _facade()._collect_text_values([message, *[item for _, item in rows]], parts)
        retained = "\n".join(parts)
        for skillset in skills:
            skillset.prune_compacted(retained)
    except Exception:  # noqa: BLE001
        _facade().log.exception(
            "Could not prune skills after compaction for session %s", session.pk
        )


async def _extra_system(
    spec: StructuredCallSpec, context_builder
) -> tuple[str, list[dict]]:
    parts = []
    sections = []
    if context_builder is not None:
        built = await _facade().sync_to_async(
            context_builder.build, thread_sensitive=True
        )()
        parts.append(built.text)
        sections = [
            {
                "title": section.title,
                "tokens": section.tokens,
                "complete": section.complete,
                "text": section.body[:20_000],
                **({"details": section.details} if section.details else {}),
            }
            for section in built.sections
        ]
    parts.append(spec.system_prompt)
    return "\n\n".join(p for p in parts if p), sections


async def _session_people(session: ConversationSession):
    def load():
        return session.user, session.workflow

    return await _facade().sync_to_async(load, thread_sensitive=True)()


def _should_skip_delegated_compaction(
    session: ConversationSession, active: Engine, metadata: dict | None
) -> bool:
    from django_ergo.conversation.delegate import DELEGATE_FORBIDDEN_ENVELOPE_KEYS
    from django_ergo.conversation.delegate import owner_only_decision

    if getattr(active, "hard_refusal", ""):
        return True
    if any(key in (metadata or {}) for key in DELEGATE_FORBIDDEN_ENVELOPE_KEYS):
        return True
    reason, _ = owner_only_decision(
        session,
        str(getattr(active, "owner", "") or ""),
        bot_owner_only=getattr(active, "bot_owner_only", None),
    )
    return bool(reason)


async def _resolve_session_pre_seeds(
    session: ConversationSession,
    spec: StructuredCallSpec,
    pre_seeds: list[PreSeedCall],
) -> tuple[list[PreSeedCall], bool, bool]:
    from django_ergo.conversation.compaction import latest_compaction

    current = await _facade().sync_to_async(latest_compaction)(session)
    seeded = session.structured_calls.filter(kind=spec.kind, metadata__seeded=True)
    if current:
        seeded = seeded.filter(first_sequence__gt=current.upto_sequence)
    session_seeds = [s for s in pre_seeds if not getattr(s, "per_turn", False)]
    turn_seeds = [s for s in pre_seeds if getattr(s, "per_turn", False)]
    run_session_seeds = bool(session_seeds) and (
        spec.pre_seed_each_turn or not await seeded.aexists()
    )
    resolved = [*(session_seeds if run_session_seeds else ()), *turn_seeds]
    return resolved, bool(resolved), run_session_seeds
