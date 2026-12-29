"""OpenAI API Engine implementation."""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING
from typing import Any

from django_ergo.conversation.adapters import OpenAIToolAdapter
from django_ergo.conversation.attachments import OPENAI_AUDIO_FORMATS
from django_ergo.conversation.attachments import attachments_by_sequence
from django_ergo.conversation.attachments import openai_part
from django_ergo.conversation.budget import enforce_request_limits
from django_ergo.conversation.budget import with_deadline
from django_ergo.conversation.compaction import apply_native_window
from django_ergo.conversation.compaction import latest_compaction
from django_ergo.conversation.compaction import render_summary_message
from django_ergo.conversation.engine import Completion
from django_ergo.conversation.engine import Engine
from django_ergo.conversation.engine import EngineResponse
from django_ergo.conversation.engine import SeededToolCall
from django_ergo.conversation.engine import automatic_request_retries
from django_ergo.conversation.engine import session_system_prompt
from django_ergo.conversation.identity import attributed_text
from django_ergo.conversation.images import attachment_ref
from django_ergo.conversation.images import memory_result
from django_ergo.conversation.images import prepare_messages
from django_ergo.conversation.inference_policy import assert_public_endpoint
from django_ergo.conversation.inference_policy import effective_openai_base_url
from django_ergo.conversation.messages import StoredMessagesMixin
from django_ergo.conversation.messages import add_message
from django_ergo.conversation.messages import model_rows
from django_ergo.conversation.messages import tool_use_block
from django_ergo.conversation.request_context import prepare_turn_context
from django_ergo.conversation.spend_guard import OpenAIChatAdapter
from django_ergo.conversation.telemetry import record_usage
from django_ergo.conversation.telemetry import trace_engine_call
from django_ergo.openai_options import DEFAULT_OPENAI_MODEL
from django_ergo.openai_options import chat_options

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from collections.abc import Sequence

    from django_ergo.conversation.structured_types import MediaPart


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _detail(details, name: str) -> int:
    if isinstance(details, dict):
        return _count(details.get(name))
    return _count(getattr(details, name, None))


def usage_parts(usage) -> dict:
    """OpenAI usage split the way it's billed (and the way Claude reports it):
    ``input_tokens`` is the uncached rest of the prompt, ``cache_read_input_tokens``
    and ``cache_creation_input_tokens`` are cached input and cache writes (both inside
    OpenAI's ``prompt_tokens``), and ``reasoning_tokens`` is the part of
    ``output_tokens`` spent reasoning. All None without usage."""
    if usage is None:
        return dict.fromkeys(
            (
                "input_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
                "output_tokens",
                "reasoning_tokens",
            )
        )
    prompt = _count(getattr(usage, "prompt_tokens", None)) or _count(
        getattr(usage, "input_tokens", None)
    )
    output = _count(getattr(usage, "completion_tokens", None)) or _count(
        getattr(usage, "output_tokens", None)
    )
    details = getattr(usage, "prompt_tokens_details", None) or getattr(
        usage, "input_tokens_details", None
    )
    out_details = getattr(usage, "completion_tokens_details", None) or getattr(
        usage, "output_tokens_details", None
    )
    cached = _detail(details, "cached_tokens") if details else 0
    written = _detail(details, "cache_write_tokens") if details else 0
    return {
        "input_tokens": max(0, prompt - cached - written),
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": written,
        "output_tokens": output,
        "reasoning_tokens": _detail(out_details, "reasoning_tokens")
        if out_details
        else 0,
    }


def usage_tokens(usage) -> tuple[int | None, int | None, int | None]:
    """(uncached input, cached input, output) tokens from an OpenAI usage block (see usage_parts)."""
    parts = usage_parts(usage)
    return (
        parts["input_tokens"],
        parts["cache_read_input_tokens"],
        parts["output_tokens"],
    )


def tool_arguments(tc) -> dict | None:
    """A tool call's arguments as a dict, or None when they aren't a JSON object.

    Models write the arguments as a JSON string, and a reply cut off by the
    output token limit (or a model that writes bad JSON) leaves an
    unparseable one. Raising here would fail the whole turn, so the caller
    reports the call as invalid instead and the model can retry it.
    """
    try:
        parsed = json.loads(tc.function.arguments or "{}")
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _tool_use(tc) -> dict:
    """An ``EngineResponse.tool_use`` for an OpenAI tool call.

    Unparseable arguments become ``{}`` with ``invalid_arguments`` set, which
    the structured call answers with an error instead of running the tool.
    """
    args = tool_arguments(tc)
    use = {
        "id": tc.id,
        "name": tc.function.name,
        "input": args or {},
        "argument_chars": len(tc.function.arguments or ""),
    }
    if args is None:
        use["invalid_arguments"] = True
    return use


def _stored_tool_call(tc) -> dict:
    """``tc`` as an assistant message's tool call, with arguments the API accepts back."""
    raw = tc.model_dump()
    if tool_arguments(tc) is None:
        raw["function"]["arguments"] = "{}"
    return raw


def attachment_part(row, *, audio_input: bool = False) -> dict:
    """A user-message attachment: images as references (sent by prepare_messages)."""
    if row.kind == "image":
        return attachment_ref(row)
    return openai_part(row, audio_input=audio_input)


def openai_message_dicts(  # noqa: PLR0913
    msg,
    attachments=(),
    *,
    audio_input: bool = False,
    timezone=None,
    signatures: bool = False,
    attachment_renderer=None,
) -> list:
    """Render a SessionMessage row (plus its attachments) as OpenAI message dicts.

    Tool results become ``tool`` messages (images as list content, which
    prepare_messages moves into a user message), ahead of any user text. An
    assistant's tool calls become ``tool_calls``; thinking is left out, as
    OpenAI can't take another model's reasoning back. With ``timezone``, user
    text carries the time it was sent. With ``signatures``, a tool call stored
    with a Gemini ``thought_signature`` carries it as ``thought_signature``
    (only the Google engine asks; OpenAI would reject the extra key).
    """
    blocks = list(msg.content_blocks.all())
    texts = [b.text or "" for b in blocks if b.block_type == "text"]
    if msg.role == "assistant":
        calls = [
            {
                "id": b.tool_use_id,
                "type": "function",
                "function": {
                    "name": b.tool_name,
                    "arguments": json.dumps(b.tool_input or {}),
                },
            }
            for b in blocks
            if b.block_type == "tool_use"
        ]
        if signatures:
            for call, b in zip(
                calls, (b for b in blocks if b.block_type == "tool_use"), strict=True
            ):
                signature = ((b.provider_metadata or {}).get("google") or {}).get(
                    "thought_signature"
                )
                if signature:
                    call["thought_signature"] = signature
        text = "\n\n".join(t for t in texts if t)
        if not (text or calls):
            return []
        entry: dict = {"role": "assistant", "content": text or None}
        if calls:
            entry["tool_calls"] = calls
        return [entry]
    out = [
        {
            "role": "tool",
            "tool_call_id": b.tool_result_for,
            "content": b.tool_result_content or "",
            **({"is_error": True} if b.is_error else {}),
        }
        for b in blocks
        if b.block_type == "tool_result"
    ]
    if texts or attachments:
        text = "\n\n".join(texts)
        text = attributed_text(
            text,
            getattr(msg, "author", {}),
            getattr(msg, "provenance", {}),
            sent_at=getattr(msg, "created_at", None),
            tz=timezone,
        )
        content = text
        if attachments:
            render = attachment_renderer or (
                lambda row: attachment_part(row, audio_input=audio_input)
            )
            content = [
                *([{"type": "text", "text": text}] if text else []),
                *(render(row) for row in attachments),
            ]
        out.append({"role": "user", "content": content})
    return out


def _text_only_messages(messages):
    """Replace non-text content parts (e.g. historical image_url, file, or
    input_audio attachments) with a short text note so text-only metered
    models can serve chats with media history without unpriced tokens."""
    if not isinstance(messages, list):
        return messages
    out = []
    for msg in messages:
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            out.append(msg)
            continue
        parts = []
        for part in msg["content"]:
            kind = part.get("type") if isinstance(part, dict) else None
            if kind in ("text", "refusal"):
                parts.append(part)
            else:
                label = kind or "non-text"
                parts.append(
                    {
                        "type": "text",
                        "text": f"[{label} attachment omitted on text-only metered model]",
                    }
                )
        out.append({**msg, "content": parts})
    return out


class OpenAIAPIEngine(StoredMessagesMixin, Engine):
    """Engine implementation using the OpenAI API SDK."""

    engine_type = "openai"
    supports_request_limits = True
    spend_adapter = OpenAIChatAdapter()

    # False for subclasses that talk to another provider (Fireworks, Gemini,
    # Codex): the host OpenAI selector is for OpenAI accounts only.
    selects_host_openai_key = True

    def __init__(self, config: dict):
        self.config = config
        self.context_window = int(
            config.get("context_window")
            or (1_000_000 if str(config.get("model", "")).endswith("[1m]") else 200_000)
        )
        self.model = config.get("model", DEFAULT_OPENAI_MODEL)
        self.api_key = config.get("api_key")
        if config.get("api_key_env"):
            from django_ergo.openai_credentials import selected_openai_key

            self.api_key = selected_openai_key(config["api_key_env"])
        elif not self.api_key and self.selects_host_openai_key:
            from django_ergo.openai_credentials import host_openai_key_env

            if host_openai_key_env():
                # A host selector is configured: never let the SDK fall back
                # to the ambient OPENAI_API_KEY.
                from django_ergo.openai_credentials import selected_openai_key

                self.api_key = selected_openai_key()
        self.base_url = effective_openai_base_url(
            config.get("base_url") or config.get("api_base") or config.get("endpoint")
        )
        from django_ergo.conversation.transport_identity import identity

        self._transport_identity = identity(
            "openai",
            "api",
            config,
            account=config.get("_pool_account", ""),
            model=self.model,
        )
        self.temperature = config.get("temperature", 0.7)
        self.max_tokens = config.get("max_tokens", 32000)
        # Reasoning models only; GPT-6 tool calls always use "none".
        self.reasoning_effort = config.get("reasoning_effort")
        # Send audio attachments natively (needs an audio-capable model);
        # otherwise their transcript is sent as text.
        self.audio_input = config.get("audio_input", False)
        self._client = None
        self._adapter = OpenAIToolAdapter()

    @property
    def client(self):
        """Lazy-initialise the OpenAI client."""
        return self._get_client()

    def _options(self, *, tools: bool) -> dict:
        return chat_options(
            self.model,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            reasoning_effort=self.reasoning_effort,
            tools=tools,
        )

    def _get_client(self):
        """Return the OpenAI client, initialising it lazily. Refuses private
        inference endpoints (``inference_policy``): a custom ``base_url`` or
        OPENAI_BASE_URL can't turn this into a private engine."""
        if self._client is None:
            import openai

            assert_public_endpoint(
                effective_openai_base_url(self.base_url),
                what="The OpenAI API engine",
            )
            kwargs: dict[str, Any] = {"max_retries": 0}
            if self.api_key:
                kwargs["api_key"] = self.api_key
            if self.base_url:
                kwargs["base_url"] = self.base_url
            self._client = openai.AsyncOpenAI(**kwargs)
        return self._client

    async def _create_completion(self, kwargs: dict):
        """Every model request goes through here (session turns, tool
        continuations, ``complete`` and ``generate``).

        With ``request_limits`` (a budgeted turn) the request is refused if its
        input could pass them, its output tokens (reasoning included) are cut
        to what is left, and it is sent without retries and with the time left
        as its timeout.

        With a ``spend_guard`` (a metered pool route, ``conversation.spend_guard``)
        each request reserves its worst-case cost first and is refused when
        the pool's budget can't cover it."""
        guard = getattr(self, "spend_guard", None)
        if guard is not None:
            guard.check_transport(self._transport_identity)
            if "messages" in kwargs:
                kwargs = {**kwargs, "messages": _text_only_messages(kwargs["messages"])}
            return await guard.call(
                kwargs, self.spend_adapter, lambda: self._send_completion(kwargs)
            )
        if getattr(self, "transport_type", "api") == "api":
            from django_ergo.conversation.spend_guard import check_unguarded_dispatch

            await check_unguarded_dispatch()
        return await self._send_completion(kwargs)

    async def _send_completion(self, kwargs: dict):
        client = self._get_client()
        if guard := getattr(self, "spend_guard", None):
            from django_ergo.conversation.transport_identity import with_endpoint

            guard.check_transport(
                with_endpoint(
                    self._transport_identity, getattr(client, "base_url", self.base_url)
                )
            )
        assert_public_endpoint(
            getattr(client, "base_url", ""), what="The OpenAI API engine"
        )
        if self.request_limits is not None:
            limits = self.request_limits
            options = enforce_request_limits(limits, kwargs, "max_completion_tokens")
            client = client.with_options(**options)
            return await with_deadline(limits, client.chat.completions.create(**kwargs))
        if getattr(self, "spend_guard", None) is not None or (
            not automatic_request_retries.get()
            and getattr(self, "transport_type", "api") == "api"
        ):
            # Under a spend guard one call is one HTTP attempt: a retry is a
            # new guarded call with its own reservation.
            client = client.with_options(max_retries=0)
        elif getattr(self, "transport_type", "api") == "api" and callable(
            getattr(client, "with_options", None)
        ):
            # Disable hidden SDK retries on every API attempt so uncertain
            # post-dispatch transport failures (e.g. ReadTimeout) are never
            # silently resent; safe retries happen in the outer runner loop.
            client = client.with_options(max_retries=0)
        return await client.chat.completions.create(**kwargs)

    def get_tool_adapter(self) -> OpenAIToolAdapter:
        return self._adapter

    def history_rows(self, session, after_sequence: int | None = None) -> list:
        """Return [(SessionMessage, message dict), ...] in sequence order.

        A row of several tool results gives one entry per result.
        """
        rows = session.messages.prefetch_related("content_blocks")
        if after_sequence is not None:
            rows = rows.filter(sequence__gt=after_sequence)
        attachments = attachments_by_sequence(session)
        return [
            (msg, message)
            for msg in model_rows(rows)
            for message in openai_message_dicts(
                msg,
                attachments.get(msg.sequence, ()),
                audio_input=self.audio_input,
                timezone=self.message_timezone,
                signatures=getattr(self, "replay_signatures", False),
            )
        ]

    def reconstruct_messages(self, session) -> list[dict]:
        """Build the OpenAI message list: the system prompt, then the history.

        When the session has been compacted, the latest summary replaces the
        messages it covers.
        """
        compaction = latest_compaction(session)
        after = compaction.upto_sequence if compaction else None
        rows = self.history_rows(session, after)
        messages = [message for _, message in rows]
        if compaction:
            messages.insert(
                0, {"role": "user", "content": render_summary_message(compaction)}
            )
        if system := session_system_prompt(session):
            messages.insert(0, {"role": "system", "content": system})
        messages = prepare_turn_context(
            self, session, apply_native_window(session, messages), rows, compaction
        )
        return prepare_messages(messages, "openai")

    async def start_session(self, session) -> str:
        """No-op: the system prompt is sent from the session on every call."""
        return str(session.id)

    async def resume_session(self, session) -> None:
        """No-op — OpenAI API is stateless; history is reconstructed from DB."""

    async def close_session(self, session) -> None:
        """No-op — OpenAI API is stateless."""

    async def _call(
        self, session, additional_tools: list[dict] | None = None
    ) -> AsyncIterator[EngineResponse]:
        """Rebuild history, call the API, persist the assistant reply, and yield responses."""
        with trace_engine_call(
            operation="send",
            engine_type=self.engine_type,
            model=self.model,
            session_id=str(session.id) if session else "",
            transport_type="api",
            max_tokens=self.max_tokens,
        ) as span:
            from asgiref.sync import sync_to_async

            messages = await sync_to_async(
                self.reconstruct_messages, thread_sensitive=True
            )(session)
            tools = additional_tools or None

            kwargs: dict = {
                "model": self.model,
                "messages": messages,
                **self._options(tools=bool(tools)),
            }
            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = "auto"

            response = await self._create_completion(kwargs)
            self.last_response_receipt = getattr(response, "id", None) or None
            choice = response.choices[0]
            msg = choice.message

            record_usage(
                span,
                input_tokens=response.usage.prompt_tokens if response.usage else None,
                output_tokens=response.usage.completion_tokens
                if response.usage
                else None,
            )

            blocks = (
                [{"block_type": "text", "text": msg.content}] if msg.content else []
            )
            blocks += [
                tool_use_block(tc.id, tc.function.name, tool_arguments(tc) or {})
                for tc in msg.tool_calls or []
            ]
            await add_message(
                session,
                "assistant",
                blocks,
                stop_reason="tool_use" if msg.tool_calls else choice.finish_reason,
                model_name=self.model,
                **usage_parts(response.usage),
            )

            if msg.content:
                yield EngineResponse(event_type="text", raw={}, text=msg.content)

            if msg.tool_calls:
                for tc in msg.tool_calls:
                    yield EngineResponse(
                        event_type="tool_use",
                        raw=tc.model_dump(),
                        tool_use=_tool_use(tc),
                    )

            yield EngineResponse(
                event_type="done", raw={"finish_reason": choice.finish_reason}
            )

    # -- Sessionless calls ------------------------------------------------

    async def complete(
        self,
        messages: list[dict],
        *,
        system: str = "",
        tools: list[dict] | None = None,
    ) -> Completion:
        with trace_engine_call(
            operation="complete",
            engine_type=self.engine_type,
            model=self.model,
            transport_type="api",
            max_tokens=self.max_tokens,
        ) as span:
            prefix = [{"role": "system", "content": system}] if system else []
            kwargs: dict = {
                "model": self.model,
                "messages": [*prefix, *messages],
                **self._options(tools=bool(tools)),
            }
            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = "auto"
            response = await self._create_completion(kwargs)
            receipt = getattr(response, "id", None) or None
            self.last_response_receipt = receipt
            usage = response.usage
            record_usage(
                span,
                input_tokens=usage.prompt_tokens if usage else None,
                output_tokens=usage.completion_tokens if usage else None,
            )

        choice = response.choices[0]
        msg = choice.message
        message: dict = {"role": "assistant", "content": msg.content}
        events: list[EngineResponse] = []
        if msg.content:
            events.append(EngineResponse(event_type="text", raw={}, text=msg.content))
        if msg.tool_calls:
            message["tool_calls"] = [_stored_tool_call(tc) for tc in msg.tool_calls]
            events.extend(
                EngineResponse(
                    event_type="tool_use",
                    raw=tc.model_dump(),
                    tool_use=_tool_use(tc),
                )
                for tc in msg.tool_calls
            )
        events.append(
            EngineResponse(
                event_type="done", raw={"finish_reason": choice.finish_reason}
            )
        )
        return Completion(
            message=message,
            events=events,
            model=self.model,
            receipt=receipt,
            **{k: v or 0 for k, v in usage_parts(usage).items()},
        )

    def _media_part(self, part: MediaPart) -> dict | None:
        mime = part.mime_type.lower()
        if mime.startswith("image/"):
            if part.data is not None:
                b64 = base64.b64encode(part.data).decode("ascii")
                url = f"data:{part.mime_type};base64,{b64}"
            else:
                url = part.uri or ""
            return {"type": "image_url", "image_url": {"url": url}}
        if mime.startswith("audio/"):
            if not self.audio_input:
                msg = (
                    "OpenAIAPIEngine requires audio_input=True to send audio "
                    f"MediaPart ({part.mime_type})"
                )
                raise ValueError(msg)
            if part.data is None:
                msg = (
                    "OpenAIAPIEngine requires raw bytes (not a URI) for audio "
                    f"MediaPart ({part.mime_type})"
                )
                raise ValueError(msg)
            audio_format = OPENAI_AUDIO_FORMATS.get(mime)
            if not audio_format:
                supported = ", ".join(sorted(OPENAI_AUDIO_FORMATS))
                msg = (
                    f"Unsupported OpenAI audio MIME type {part.mime_type!r} "
                    f"(supported: {supported})"
                )
                raise ValueError(msg)
            b64 = base64.b64encode(part.data).decode("ascii")
            return {
                "type": "input_audio",
                "input_audio": {"data": b64, "format": audio_format},
            }
        if part.data is not None:
            b64 = base64.b64encode(part.data).decode("ascii")
            return {
                "type": "file",
                "file": {
                    "filename": part.filename or "document",
                    "file_data": f"data:{part.mime_type};base64,{b64}",
                },
            }
        if part.uri is not None:
            return {
                "type": "text",
                "text": f"[Document ({part.mime_type}): {part.uri}]",
            }
        return None

    def user_message(
        self,
        text: str,
        attachments: list | None = None,
        *,
        media: Sequence[MediaPart] | None = None,
    ) -> dict:
        if not attachments and not media:
            return {"role": "user", "content": text}
        content: list[dict] = []
        if text:
            content.append({"type": "text", "text": text})
        content.extend(
            attachment_part(attachment, audio_input=self.audio_input)
            for attachment in attachments or []
        )
        for part in media or []:
            encoded = self._media_part(part)
            if encoded is not None:
                content.append(encoded)
        return {"role": "user", "content": content}

    def tool_exchange_messages(self, calls: list[SeededToolCall]) -> list[dict]:
        import json

        if not calls:
            return []
        return [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": c.tool_use_id,
                        "type": "function",
                        "function": {"name": c.name, "arguments": json.dumps(c.input)},
                    }
                    for c in calls
                ],
            },
            *self.tool_result_messages(
                [(c.tool_use_id, c.result, c.is_error) for c in calls]
            ),
        ]

    def tool_result_messages(self, results: list[tuple[str, Any, bool]]) -> list[dict]:
        return [
            {
                "role": "tool",
                "tool_call_id": tool_use_id,
                "content": memory_result(result),
                **({"is_error": True} if is_error else {}),
            }
            for tool_use_id, result, is_error in results
        ]

    async def generate(
        self,
        prompt: str,
        workflow=None,
        system: str | None = None,
        response_model: type | None = None,
    ) -> EngineResponse:
        """One-shot generation without a session — useful for typed/structured outputs."""
        import json

        with trace_engine_call(
            operation="generate",
            engine_type=self.engine_type,
            model=self.model,
            transport_type="api",
            max_tokens=self.max_tokens,
        ) as span:
            messages = []
            sys_prompt = system or (workflow.instructions if workflow else None)
            if sys_prompt:
                messages.append({"role": "system", "content": sys_prompt})
            messages.append({"role": "user", "content": prompt})

            kwargs = {"model": self.model, "messages": messages}

            if response_model is not None:
                schema = response_model.model_json_schema()
                kwargs["tools"] = [
                    {
                        "type": "function",
                        "function": {
                            "name": "structured_output",
                            "description": f"Return a {response_model.__name__} object",
                            "parameters": schema,
                        },
                    }
                ]
                kwargs["tool_choice"] = {
                    "type": "function",
                    "function": {"name": "structured_output"},
                }
            kwargs.update(self._options(tools="tools" in kwargs))

            response = await self._create_completion(kwargs)
            self.last_response_receipt = getattr(response, "id", None) or None
            choice = response.choices[0]
            msg = choice.message

            record_usage(
                span,
                input_tokens=response.usage.prompt_tokens if response.usage else None,
                output_tokens=response.usage.completion_tokens
                if response.usage
                else None,
            )

            if response_model is not None and msg.tool_calls:
                tc = msg.tool_calls[0]
                raw_args = json.loads(tc.function.arguments)
                parsed = response_model.model_validate(raw_args)
                return EngineResponse(
                    event_type="done",
                    raw={
                        "parsed": parsed,
                        "usage": {
                            "prompt_tokens": response.usage.prompt_tokens,
                            "completion_tokens": response.usage.completion_tokens,
                        },
                    },
                )

            return EngineResponse(
                event_type="done",
                raw={
                    "usage": {
                        "prompt_tokens": response.usage.prompt_tokens,
                        "completion_tokens": response.usage.completion_tokens,
                    }
                },
                text=msg.content,
            )
