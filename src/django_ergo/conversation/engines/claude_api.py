"""Claude API engine implementation using the Anthropic SDK."""

from __future__ import annotations

import base64
import os
from typing import TYPE_CHECKING
from typing import Any

from django_ergo.conversation.adapters import ClaudeToolAdapter
from django_ergo.conversation.attachments import attachments_by_sequence
from django_ergo.conversation.attachments import claude_block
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
from django_ergo.conversation.inference_policy import effective_anthropic_base_url
from django_ergo.conversation.messages import StoredMessagesMixin
from django_ergo.conversation.messages import add_message
from django_ergo.conversation.messages import model_rows
from django_ergo.conversation.messages import tool_use_block
from django_ergo.conversation.request_context import prepare_turn_context
from django_ergo.conversation.spend_guard import AnthropicMessagesAdapter
from django_ergo.conversation.telemetry import record_usage
from django_ergo.conversation.telemetry import trace_engine_call

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from collections.abc import Sequence

    from django_ergo.conversation.structured_types import MediaPart

_CLAUDE_THINKING_LEVEL_BUDGETS = {
    "minimal": 1024,
    "low": 2048,
    "medium": 8192,
    "high": 16384,
    "xhigh": 32768,
    "max": 32768,
}


class AuthenticationError(RuntimeError):
    """Missing or rejected Anthropic API key (named to match SDK / structured.py)."""

    def __init__(self, message: str, *, reason: str = ""):
        super().__init__(message)
        self.reason = reason


def host_anthropic_key_env() -> str:
    """The host-wide Anthropic selector (``DJANGO_ERGO['ANTHROPIC_API_KEY_ENV']``) or ""."""
    from django.conf import settings

    if not settings.configured:
        return ""
    from django_ergo.settings import api_settings

    return str(api_settings.ANTHROPIC_API_KEY_ENV or "").strip()


def anthropic_api_key(env_name: str = "") -> str:
    """Read Anthropic key from ``env_name`` or ``DJANGO_ERGO['ANTHROPIC_API_KEY_ENV']``.

    When either selector is non-empty, ONLY that env var is read — ambient
    ``ANTHROPIC_API_KEY`` is never consulted. When both are empty, falls back
    to legacy ``ANTHROPIC_API_KEY``.
    """
    source = (env_name or "").strip() or host_anthropic_key_env()
    if source:
        return os.environ.get(source, "").strip()
    return os.environ.get("ANTHROPIC_API_KEY", "").strip()


def attachment_block(row) -> dict:
    """A user-message attachment: images as references (sent by prepare_messages)."""
    return attachment_ref(row) if row.kind == "image" else claude_block(row)


def without_unsigned_thinking(messages: list[dict]) -> list[dict]:
    """Drop thinking the API wouldn't take back: stored thinking has no
    signature (e.g. thinking from the Claude Code engine)."""

    def keep(block: dict) -> bool:
        return block.get("type") != "thinking" or bool(block.get("signature"))

    return [
        {**m, "content": [b for b in m["content"] if keep(b)]}
        if isinstance(m.get("content"), list)
        else m
        for m in messages
    ]


def done_raw(response) -> dict:
    """The done event's data: the stop reason, and a refusal's category."""
    raw = {"stop_reason": response.stop_reason}
    details = getattr(response, "stop_details", None)
    category = (
        details.get("category")
        if isinstance(details, dict)
        else getattr(details, "category", None)
    )
    if category:
        raw["refusal_category"] = category
    return raw


def _tool_use(block) -> dict:
    """Build an event, retaining stream-only argument metadata when available."""
    use = {"id": block.id, "name": block.name, "input": block.input}
    count = getattr(block, "argument_chars", None)
    if count is not None:
        use["argument_chars"] = count
    if getattr(block, "invalid_arguments", False):
        use["invalid_arguments"] = True
    return use


def claude_message_dict(
    msg, *, include_attribution: bool = True, timezone=None
) -> dict:
    """Convert a SessionMessage row (with content_blocks) to an API message dict.

    With ``timezone``, user text carries the time it was sent.
    """
    content = []
    for block in msg.content_blocks.all():
        if block.block_type == "text":
            content.append({"type": "text", "text": block.text})
        elif block.block_type == "thinking":
            content.append({"type": "thinking", "thinking": block.thinking})
        elif block.block_type == "tool_use":
            content.append(
                {
                    "type": "tool_use",
                    "id": block.tool_use_id,
                    "name": block.tool_name,
                    "input": block.tool_input or {},
                }
            )
        elif block.block_type == "tool_result":
            content.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.tool_result_for,
                    "content": block.tool_result_content or "",
                    "is_error": block.is_error,
                }
            )
    if include_attribution and msg.role == "user":
        for block in content:
            if block["type"] == "text":
                block["text"] = attributed_text(
                    block["text"],
                    getattr(msg, "author", {}),
                    getattr(msg, "provenance", {}),
                    sent_at=getattr(msg, "created_at", None),
                    tz=timezone,
                )
                break
    return {"role": msg.role, "content": content}


def _text_only_claude_blocks(blocks):
    if not isinstance(blocks, list):
        return blocks
    out = []
    for block in blocks:
        if not isinstance(block, dict):
            out.append(block)
            continue
        kind = block.get("type")
        if kind == "tool_result" and isinstance(block.get("content"), list):
            out.append({**block, "content": _text_only_claude_blocks(block["content"])})
        elif kind in AnthropicMessagesAdapter.block_types:
            out.append(block)
        else:
            label = kind or "non-text"
            out.append(
                {
                    "type": "text",
                    "text": f"[{label} attachment omitted on text-only metered model]",
                }
            )
    return out


def _text_only_claude_messages(messages):
    if not isinstance(messages, list):
        return messages
    return [
        {**msg, "content": _text_only_claude_blocks(msg["content"])}
        if isinstance(msg, dict) and isinstance(msg.get("content"), list)
        else msg
        for msg in messages
    ]


class ClaudeAPIEngine(StoredMessagesMixin, Engine):
    """Engine implementation that uses the Anthropic Claude API directly."""

    engine_type = "claude"
    transport_type = "api"
    supports_request_limits = True
    spend_adapter = AnthropicMessagesAdapter()

    def __init__(self, config: dict):
        config = dict(config or {})
        self.config = config
        self.context_window = int(
            config.get("context_window")
            or (1_000_000 if str(config.get("model", "")).endswith("[1m]") else 200_000)
        )
        self.model = config.get("model", "claude-3-5-sonnet-20241022")
        self.api_key = config.get("api_key")
        self.api_key_env = str(config.get("api_key_env") or "").strip()
        self.base_url = effective_anthropic_base_url(
            config.get("base_url") or config.get("api_base") or config.get("endpoint")
        )
        from django_ergo.conversation.transport_identity import identity

        effective_env = self._effective_key_env()
        self._transport_identity = identity(
            "claude",
            "api",
            config,
            key_env=effective_env,
            account=config.get("_pool_account", ""),
            model=self.model,
        )
        self.max_tokens = config.get("max_tokens", 32000)
        self.thinking_level = config.get("thinking_level")
        self.thinking_budget = config.get("thinking_budget")
        self._client = None
        self._adapter = ClaudeToolAdapter()

    def _thinking_param(self) -> dict[str, Any] | None:
        """Build Anthropic's ``thinking`` parameter when explicitly configured."""
        budget = (
            self.thinking_budget
            if self.thinking_budget is not None
            else self.config.get("thinking_budget")
        )
        level = (
            self.thinking_level
            if self.thinking_level is not None
            else self.config.get("thinking_level")
        )
        if budget is not None:
            if budget == 0:
                return {"type": "disabled"}
            return {"type": "enabled", "budget_tokens": int(budget)}
        if level is not None:
            normalized = str(level).strip().lower()
            if normalized in {"none", "off", "disabled"}:
                return {"type": "disabled"}
            mapped = _CLAUDE_THINKING_LEVEL_BUDGETS.get(normalized)
            if mapped is not None:
                return {"type": "enabled", "budget_tokens": mapped}
        return None

    @staticmethod
    def configured(env_name: str = "") -> bool:
        """Whether an Anthropic key is configured for the active selector."""
        return bool(anthropic_api_key(env_name))

    def _effective_key_env(self) -> str:
        """Configured credential env var (per-engine or host-wide), or ""."""
        if self.api_key_env:
            return self.api_key_env
        if self.api_key:
            return ""
        return host_anthropic_key_env()

    def _resolve_api_key(self) -> str | None:
        """Resolve API key with strict no-fallback isolation when a selector is set."""
        env_name = self._effective_key_env()
        if env_name:
            key = os.environ.get(env_name, "").strip()
            if not key:
                msg = f"No Anthropic API key: set {env_name} in the environment"
                raise AuthenticationError(msg, reason="MISSING_KEY")
            return key
        return self.api_key or None

    def _get_client(self):
        """Lazily initialize the Anthropic async client.

        Refuses a private inference endpoint (explicit ``base_url`` or the SDK's
        ``ANTHROPIC_BASE_URL`` default) before the client is built. When an
        ``api_key_env`` selector (config or ``DJANGO_ERGO['ANTHROPIC_API_KEY_ENV']``)
        is active, fails closed if missing/empty and ALWAYS passes an explicit
        ``api_key`` so the SDK can never silently read ambient ``ANTHROPIC_API_KEY``.
        """
        if self._client is None:
            resolved_key = self._resolve_api_key()
            assert_public_endpoint(
                effective_anthropic_base_url(self.base_url),
                what="The Claude API engine",
            )
            import anthropic

            kwargs: dict[str, Any] = {"max_retries": 0}
            if resolved_key:
                kwargs["api_key"] = resolved_key
            if self.base_url:
                kwargs["base_url"] = self.base_url
            self._client = anthropic.AsyncAnthropic(**kwargs)
        return self._client

    async def _create_message(self, **kwargs):
        """``messages.create`` on the client, re-checking the endpoint the
        client actually sends to (covers a client swapped or mutated later).

        With ``request_limits`` (a budgeted turn) the request is refused if its
        input could pass them, its ``max_tokens`` is cut to the output left, and
        it is sent without retries and with the time left as its timeout.

        With a ``spend_guard`` (a metered pool route) each request reserves its
        worst-case cost first (``conversation.spend_guard``)."""
        guard = getattr(self, "spend_guard", None)
        if guard is not None:
            guard.check_transport(self._transport_identity)
            if "messages" in kwargs:
                kwargs["messages"] = _text_only_claude_messages(kwargs["messages"])
            if isinstance(kwargs.get("system"), list):
                kwargs["system"] = _text_only_claude_blocks(kwargs["system"])
            return await guard.call(
                kwargs, self.spend_adapter, lambda: self._send_message(**kwargs)
            )
        if self.transport_type == "api":
            from django_ergo.conversation.spend_guard import check_unguarded_dispatch

            await check_unguarded_dispatch()
        return await self._send_message(**kwargs)

    async def _send_message(self, **kwargs):
        client = self._get_client()
        if guard := getattr(self, "spend_guard", None):
            from django_ergo.conversation.transport_identity import with_endpoint

            guard.check_transport(
                with_endpoint(
                    self._transport_identity, getattr(client, "base_url", self.base_url)
                )
            )
        assert_public_endpoint(
            getattr(client, "base_url", None), what="The Claude API engine"
        )
        if self.request_limits is not None:
            limits = self.request_limits
            options = enforce_request_limits(limits, kwargs, "max_tokens")
            client = client.with_options(**options)
            return await with_deadline(limits, client.messages.create(**kwargs))
        if getattr(self, "spend_guard", None) is not None or (
            not automatic_request_retries.get() and self.transport_type == "api"
        ):
            # Under a spend guard one call is one HTTP attempt: a retry is a
            # new guarded call with its own reservation.
            client = client.with_options(max_retries=0)
        elif self.transport_type == "api" and callable(
            getattr(client, "with_options", None)
        ):
            # Disable hidden SDK retries on every API attempt so uncertain
            # post-dispatch transport failures (e.g. ReadTimeout) are never
            # silently resent; safe retries happen in the outer runner loop.
            client = client.with_options(max_retries=0)
        return await client.messages.create(**kwargs)

    def get_tool_adapter(self) -> ClaudeToolAdapter:
        return self._adapter

    def history_rows(self, session, after_sequence: int | None = None) -> list:
        """Return [(SessionMessage, message dict), ...] in sequence order."""
        rows = session.messages.prefetch_related("content_blocks")
        if after_sequence is not None:
            rows = rows.filter(sequence__gt=after_sequence)
        attachments = attachments_by_sequence(session)
        result = []
        for msg in model_rows(rows):
            message = claude_message_dict(msg, timezone=self.message_timezone)
            if msg.sequence in attachments:
                # Attachments go before the text, as Anthropic recommends.
                message["content"] = [
                    *(attachment_block(row) for row in attachments[msg.sequence]),
                    *message["content"],
                ]
            # The API refuses empty text blocks and empty messages (e.g. a
            # files-only message, or an empty reply stored by another engine).
            content = [
                b for b in message["content"] if b["type"] != "text" or b.get("text")
            ]
            if content:
                result.append((msg, {**message, "content": content}))
        return result

    def reconstruct_messages(self, session) -> list[dict]:
        """Build Claude API message history from DB state.

        When the session has been compacted, the latest summary replaces the
        messages it covers.
        """
        compaction = latest_compaction(session)
        after = compaction.upto_sequence if compaction else None
        rows = self.history_rows(session, after)
        messages = [message for _, message in rows]
        if compaction:
            messages.insert(
                0,
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": render_summary_message(compaction)}
                    ],
                },
            )
        messages = prepare_turn_context(
            self, session, apply_native_window(session, messages), rows, compaction
        )
        return prepare_messages(messages, "claude")

    async def start_session(self, session) -> str:
        """No-op: the API is stateless, no server-side session to start."""
        return ""

    async def resume_session(self, session) -> None:
        """No-op: the API is stateless, reconstruct from DB on each call."""
        return

    async def close_session(self, session) -> None:
        """No-op: the API is stateless, nothing to clean up."""
        return

    async def _call(
        self, session, additional_tools: list[dict] | None = None
    ) -> AsyncIterator[EngineResponse]:
        """Call the API with current session history and persist + yield response blocks."""
        with trace_engine_call(
            operation="send",
            engine_type=self.engine_type,
            model=self.model,
            session_id=str(session.id) if session else "",
            transport_type=self.transport_type,
            max_tokens=self.max_tokens,
        ) as span:
            from asgiref.sync import sync_to_async

            messages = await sync_to_async(
                self.reconstruct_messages, thread_sensitive=True
            )(session)
            tools = additional_tools or None

            kwargs: dict[str, Any] = {
                "model": self.model,
                "max_tokens": self.max_tokens,
                "messages": without_unsigned_thinking(messages),
            }
            system = session_system_prompt(session)
            if system:
                kwargs["system"] = system
            if tools:
                kwargs["tools"] = tools
            thinking = self._thinking_param()
            if thinking is not None:
                kwargs["thinking"] = thinking

            response = await self._create_message(**kwargs)
            self.last_response_receipt = getattr(response, "id", None) or None

            record_usage(
                span,
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                cache_creation=getattr(
                    response.usage, "cache_creation_input_tokens", None
                ),
                cache_read=getattr(response.usage, "cache_read_input_tokens", None),
            )

            blocks: list[dict] = []
            events: list[EngineResponse] = []
            for block in response.content:
                if block.type == "text":
                    blocks.append({"block_type": "text", "text": block.text})
                    events.append(
                        EngineResponse(
                            event_type="text", raw={"type": "text"}, text=block.text
                        )
                    )
                elif block.type == "tool_use":
                    blocks.append(tool_use_block(block.id, block.name, block.input))
                    events.append(
                        EngineResponse(
                            event_type="tool_use",
                            raw={"type": "tool_use"},
                            tool_use=_tool_use(block),
                        )
                    )
                elif block.type == "thinking":
                    blocks.append(
                        {"block_type": "thinking", "thinking": block.thinking}
                    )
                    events.append(
                        EngineResponse(
                            event_type="thinking",
                            raw={"type": "thinking"},
                            thinking=block.thinking,
                        )
                    )
            await add_message(
                session,
                "assistant",
                blocks,
                stop_reason=response.stop_reason,
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                model_name=self.model,
                cache_creation_input_tokens=getattr(
                    response.usage, "cache_creation_input_tokens", None
                ),
                cache_read_input_tokens=getattr(
                    response.usage, "cache_read_input_tokens", None
                ),
            )
            for event in events:
                yield event

            yield EngineResponse(event_type="done", raw=done_raw(response))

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
            transport_type=self.transport_type,
            max_tokens=self.max_tokens,
        ) as span:
            kwargs: dict[str, Any] = {
                "model": self.model,
                "max_tokens": self.max_tokens,
                "messages": without_unsigned_thinking(messages),
            }
            if system:
                kwargs["system"] = system
            if tools:
                kwargs["tools"] = tools
            thinking = self._thinking_param()
            if thinking is not None:
                kwargs["thinking"] = thinking
            response = await self._create_message(**kwargs)
            receipt = getattr(response, "id", None) or None
            self.last_response_receipt = receipt
            usage = response.usage
            record_usage(
                span,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_creation=getattr(usage, "cache_creation_input_tokens", None),
                cache_read=getattr(usage, "cache_read_input_tokens", None),
            )

        content: list[dict] = []
        events: list[EngineResponse] = []
        for block in response.content:
            if block.type == "text":
                content.append({"type": "text", "text": block.text})
                events.append(
                    EngineResponse(
                        event_type="text", raw={"type": "text"}, text=block.text
                    )
                )
            elif block.type == "tool_use":
                call = {"id": block.id, "name": block.name, "input": block.input}
                content.append({"type": "tool_use", **call})
                events.append(
                    EngineResponse(
                        event_type="tool_use",
                        raw={"type": "tool_use"},
                        tool_use=_tool_use(block),
                    )
                )
            elif block.type == "thinking":
                content.append({"type": "thinking", "thinking": block.thinking})
                events.append(
                    EngineResponse(
                        event_type="thinking",
                        raw={"type": "thinking"},
                        thinking=block.thinking,
                    )
                )
        events.append(EngineResponse(event_type="done", raw=done_raw(response)))
        return Completion(
            message={"role": "assistant", "content": content},
            events=events,
            model=self.model,
            input_tokens=usage.input_tokens or 0,
            output_tokens=usage.output_tokens or 0,
            cache_creation_input_tokens=(
                getattr(usage, "cache_creation_input_tokens", None) or 0
            ),
            cache_read_input_tokens=getattr(usage, "cache_read_input_tokens", None)
            or 0,
            receipt=receipt,
        )

    def user_message(
        self,
        text: str,
        attachments: list | None = None,
        *,
        media: Sequence[MediaPart] | None = None,
    ) -> dict:
        blocks = [attachment_block(a) for a in attachments or []]
        for part in media or []:
            block_type = "image" if part.mime_type.startswith("image/") else "document"
            if part.data is not None:
                source = {
                    "type": "base64",
                    "media_type": part.mime_type,
                    "data": base64.b64encode(part.data).decode("ascii"),
                }
            else:
                source = {"type": "url", "url": part.uri}
            blocks.append({"type": block_type, "source": source})
        if text or not blocks:
            blocks.append({"type": "text", "text": text})
        return {"role": "user", "content": blocks}

    def assistant_text_message(self, text: str) -> dict:
        return {"role": "assistant", "content": [{"type": "text", "text": text}]}

    def tool_exchange_messages(self, calls: list[SeededToolCall]) -> list[dict]:
        if not calls:
            return []
        return [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": c.tool_use_id,
                        "name": c.name,
                        "input": c.input,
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
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "content": memory_result(result),
                        "is_error": is_error,
                    }
                    for tool_use_id, result, is_error in results
                ],
            }
        ]

    async def generate(
        self,
        prompt: str,
        workflow=None,
        system: str | None = None,
        response_model: type | None = None,
    ) -> EngineResponse:
        """One-shot generation without a session — useful for typed/structured outputs."""
        with trace_engine_call(
            operation="generate",
            engine_type=self.engine_type,
            model=self.model,
            transport_type=self.transport_type,
            max_tokens=self.max_tokens,
        ) as span:
            kwargs: dict[str, Any] = {
                "model": self.model,
                "max_tokens": self.max_tokens,
                "messages": [{"role": "user", "content": prompt}],
            }
            sys_prompt = system or (workflow.instructions if workflow else None)
            if sys_prompt:
                kwargs["system"] = sys_prompt
            thinking = self._thinking_param()
            if thinking is not None:
                kwargs["thinking"] = thinking

            if response_model is not None:
                schema = response_model.model_json_schema()
                kwargs["tools"] = [
                    {
                        "name": "structured_output",
                        "description": f"Return a {response_model.__name__} object",
                        "input_schema": schema,
                    }
                ]
                kwargs["tool_choice"] = {"type": "tool", "name": "structured_output"}

            response = await self._create_message(**kwargs)

            record_usage(
                span,
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                cache_creation=getattr(
                    response.usage, "cache_creation_input_tokens", None
                ),
                cache_read=getattr(response.usage, "cache_read_input_tokens", None),
            )

            if response_model is not None:
                for block in response.content:
                    if block.type == "tool_use" and block.name == "structured_output":
                        parsed = response_model.model_validate(block.input)
                        return EngineResponse(
                            event_type="done",
                            raw={
                                "parsed": parsed,
                                "usage": {
                                    "input_tokens": response.usage.input_tokens,
                                    "output_tokens": response.usage.output_tokens,
                                },
                            },
                        )

            text = "".join(
                block.text for block in response.content if block.type == "text"
            )
            return EngineResponse(
                event_type="done",
                raw={
                    "usage": {
                        "input_tokens": response.usage.input_tokens,
                        "output_tokens": response.usage.output_tokens,
                    }
                },
                text=text,
            )
