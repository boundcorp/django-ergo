# ruff: noqa: F821, SLF001

"""Structured call transcripts."""

from __future__ import annotations

from ._facade import facade as _facade


class _MemoryTranscript:
    """A standalone call's messages, kept in memory and saved on the row."""

    def __init__(self, engine: Engine, call: StructuredCall, history: list[dict]):
        self.engine = engine
        self.call = call
        self.messages = list(history)
        self.last_attempt_usage: dict[str, Any] | None = None

    async def append_user(
        self, text: str, attachments=None, *, system=False, author=None, media=None
    ) -> None:
        if media:
            self.messages.append(
                self.engine.user_message(text, attachments, media=media)
            )
        else:
            self.messages.append(self.engine.user_message(text, attachments))

    async def append_tool_exchange(self, calls: list[SeededToolCall]) -> None:
        self.messages.extend(self.engine.tool_exchange_messages(calls))

    async def append_tool_results(self, results) -> None:
        self.messages.extend(self.engine.tool_result_messages(results))

    async def append_response_text(self, text: str) -> None:
        self.messages.append(self.engine.assistant_text_message(text))

    async def answer_as_tool_call(self, call_id: str, name: str, arguments: dict):
        self.messages.pop()
        self.messages.extend(
            self.engine.tool_exchange_messages(
                [
                    _facade().SeededToolCall(
                        call_id, name, arguments, _facade().OUTPUT_ACCEPTED
                    )
                ]
            )
        )

    async def respond(self, tool_schemas, note: str = "") -> list[EngineResponse]:
        self.last_attempt_usage = None
        system = "\n\n".join(p for p in (self.call.system_prompt, note) if p)
        # Older large tool results become stubs and image references become
        # image parts (only the latest few of each); self.messages keeps all.
        messages = _facade().trim_tool_results(
            self.messages,
            keep=getattr(self.engine, "tool_results_in_context", None),
            max_chars=_facade().budget_chars(self.engine),
        )
        messages = await _facade().sync_to_async(
            _facade().prepare_messages, thread_sensitive=True
        )(messages, getattr(self.engine, "engine_type", ""))
        completion = await self.engine.complete(
            messages, system=system, tools=tool_schemas
        )
        self.messages.append(completion.message)
        call = self.call
        call.input_tokens += completion.input_tokens
        call.output_tokens += completion.output_tokens
        call.cache_creation_input_tokens += completion.cache_creation_input_tokens
        call.cache_read_input_tokens += completion.cache_read_input_tokens
        call.reasoning_tokens += completion.reasoning_tokens
        call.model_name = completion.model or call.model_name
        receipt = (
            completion.receipt
            if completion.receipt is not None
            else getattr(self.engine, "last_response_receipt", None)
        )
        self.last_attempt_usage = {
            "provider": getattr(self.engine, "engine_type", "") or "",
            "model": (
                completion.model
                or getattr(self.engine, "model", "")
                or call.model_name
                or ""
            ),
            "receipt": receipt,
            "input_tokens": int(completion.input_tokens or 0),
            "output_tokens": int(completion.output_tokens or 0),
            "cached_tokens": int(completion.cache_read_input_tokens or 0),
            "thinking_tokens": int(completion.reasoning_tokens or 0),
        }
        _facade().add_request_cost(call, call.model_name, completion)
        await _facade()._save_usage(call)
        return completion.events

    async def finish(self) -> None:
        self.call.transcript = _facade()._storable(self.messages)


class _SessionTranscript:
    """An in-session call: messages go into the session's tables."""

    def __init__(
        self, engine: Engine, call: StructuredCall, extra_system: tuple[str, list[dict]]
    ):
        self.engine = engine
        self.call = call
        self.session = call.session
        self.extra_system, self.sections = extra_system
        self.last_attempt_usage: dict[str, Any] | None = None

    def _rows(self):
        return self.session.messages

    async def append_user(
        self, text: str, attachments=None, *, system=False, author=None, media=None
    ) -> None:
        # Ergo's own nudges are stored as authored by Ergo, not the chat's user.
        identity = (
            {"author": _facade().system_identity() if system else author}
            if system or author
            else {}
        )
        merged_attachments = list(attachments or [])
        if media:
            merged_attachments.extend(_facade()._media_to_attachments(media))
        await self.engine.append_user_message(
            self.session, text, merged_attachments or None, **identity
        )

    async def append_initial_user(
        self, text: str, attachments=None, media=None
    ) -> None:
        metadata = self.call.metadata or {}
        identity = {
            key: metadata[f"message_{key}"]
            for key in ("author", "provenance")
            if f"message_{key}" in metadata
        }
        merged_attachments = list(attachments or [])
        if media:
            merged_attachments.extend(_facade()._media_to_attachments(media))
        await self.engine.append_user_message(
            self.session, text, merged_attachments or None, **identity
        )

    async def append_tool_exchange(self, calls: list[SeededToolCall]) -> None:
        await self.engine.append_tool_exchange(self.session, calls)

    async def append_tool_results(self, results) -> None:
        await self.engine.append_tool_results(self.session, results)

    async def append_response_text(self, text: str) -> None:
        await self.engine.append_assistant_text(self.session, text)

    async def answer_as_tool_call(self, call_id: str, name: str, arguments: dict):
        await _facade().text_to_tool_use(self.session, call_id, name, arguments)
        await self.append_tool_results([(call_id, _facade().OUTPUT_ACCEPTED, False)])

    async def respond(self, tool_schemas, note: str = "") -> list[EngineResponse]:
        # The spec's instructions (and any note) apply to this turn only.
        self.last_attempt_usage = None
        self.engine.ephemeral_context = "\n\n".join(
            p for p in (self.extra_system, note) if p
        )
        self.engine.context_sections = self.sections
        self.engine.last_request_info = None
        self.engine.last_response_receipt = None
        before = await _facade().anext_sequence(self.session)
        try:
            return [
                event async for event in self.engine.respond(self.session, tool_schemas)
            ]
        finally:
            info = self.engine.last_request_info
            if info is not None:
                existing_ctx = (self.call.metadata or {}).get("context")
                if not isinstance(existing_ctx, dict) or "sections" not in existing_ctx:
                    merged_ctx = {
                        **(existing_ctx if isinstance(existing_ctx, dict) else {}),
                        **info,
                    }
                    self.call.metadata = {
                        **(self.call.metadata or {}),
                        "context": merged_ctx,
                    }
            self.engine.ephemeral_context = ""
            self.engine.context_sections = []
            # Count this request now, so a long turn's usage shows as it goes and a
            # turn that crashes or pauses for approval keeps what it used.
            await self._add_usage(since=before)

    async def finish(self) -> None:
        call = self.call
        following = await _facade().anext_sequence(self.session)
        call.last_sequence = following - 1 if following else None

    async def _add_usage(self, since: int) -> None:
        call = self.call
        context = (call.metadata or {}).get("context")
        req_input = 0
        req_output = 0
        req_cached = 0
        req_thinking = 0
        req_model = ""
        async for row in self._rows().filter(sequence__gte=since, role="assistant"):
            if context is not None:
                # The turn total adds up every request; the context panel
                # compares the largest single one with the window.
                prompt = sum(
                    getattr(row, name, None) or 0
                    for name in (
                        "input_tokens",
                        "cache_creation_input_tokens",
                        "cache_read_input_tokens",
                    )
                )
                context["requests"] = context.get("requests", 0) + 1
                context["largest_request_tokens"] = max(
                    context.get("largest_request_tokens", 0), prompt
                )
            row_in = row.input_tokens or 0
            row_out = row.output_tokens or 0
            row_cache_write = getattr(row, "cache_creation_input_tokens", None) or 0
            row_cache_read = getattr(row, "cache_read_input_tokens", None) or 0
            row_reasoning = getattr(row, "reasoning_tokens", None) or 0
            call.input_tokens += row_in
            call.output_tokens += row_out
            call.cache_creation_input_tokens += row_cache_write
            call.cache_read_input_tokens += row_cache_read
            call.reasoning_tokens += row_reasoning
            req_input += row_in
            req_output += row_out
            req_cached += row_cache_read
            req_thinking += row_reasoning
            if row.model_name:
                call.model_name = row.model_name
                req_model = row.model_name
            _facade().add_request_cost(call, row.model_name or call.model_name, row)
        self.last_attempt_usage = {
            "provider": getattr(self.engine, "engine_type", "") or "",
            "model": req_model
            or getattr(self.engine, "model", "")
            or call.model_name
            or "",
            "receipt": getattr(self.engine, "last_response_receipt", None),
            "input_tokens": req_input,
            "output_tokens": req_output,
            "cached_tokens": req_cached,
            "thinking_tokens": req_thinking,
        }
        await _facade()._save_usage(call)
