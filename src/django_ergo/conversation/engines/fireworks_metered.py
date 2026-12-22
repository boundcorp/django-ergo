"""Metered Fireworks API engine for opt-in spend-guarded pools (``type: fireworks_metered``).

Speaks Fireworks' OpenAI-compatible Chat Completions endpoint
(``https://api.fireworks.ai/inference/v1``) under :class:`MeteredGuard`
(``conversation.spend_guard``) and :class:`OpenAIChatAdapter`, keeping the same
secret hygiene and endpoint pinning as :mod:`fireworks_api` without locking a
bot into ``private_pools``:

- the endpoint is always ``https://api.fireworks.ai/inference/v1`` (no override);
- the API key is read from ``FIREWORKS_API_KEY`` at send time inside the guarded
  HTTP transport, never stored on the engine or in config dicts, and redacted on
  the request object in ``finally``;
- every send strictly requires a :class:`MeteredGuard` (no unguarded calls);
- short model slugs configured in ``providers.yaml`` (e.g.
  ``deepseek-v4p1-flash-1017``) are sent on the wire as
  ``accounts/fireworks/models/<slug>`` so pool routes stay single-slash
  (``<provider>/<slug>``) and never collide with private-pool markers.
"""

from __future__ import annotations

import json
import os
import weakref
from contextvars import ContextVar
from dataclasses import dataclass

import httpx

from django_ergo.conversation.budget import enforce_request_limits
from django_ergo.conversation.budget import with_deadline
from django_ergo.conversation.engines.openai_api import OpenAIAPIEngine
from django_ergo.conversation.inference_policy import FIREWORKS_BASE_URL
from django_ergo.conversation.inference_policy import FIREWORKS_HOST
from django_ergo.conversation.inference_policy import FIREWORKS_KEY_ENV
from django_ergo.conversation.inference_policy import PRIVATE_RESERVED_CONFIG
from django_ergo.conversation.inference_policy import PolicyError
from django_ergo.conversation.spend_guard import OpenAIChatAdapter
from django_ergo.conversation.spend_guard import SpendDenied

CHAT_PATH = "/inference/v1/chat/completions"
WIRE_MODEL_PREFIX = "accounts/fireworks/models/"
_KEY_PLACEHOLDER = "set-per-request-by-the-metered-transport"
_DROP_HEADERS = ("openai-organization", "openai-project")
REQUEST_TIMEOUT = httpx.Timeout(600.0, connect=15.0)
_RESERVED_CONFIG = PRIVATE_RESERVED_CONFIG - {"api_key_env"}


def wire_model_id(model: str) -> str:
    """Expand a short Fireworks model slug to its serverless wire model ID."""
    if "/" in model:
        return model
    return f"{WIRE_MODEL_PREFIX}{model}"


def _text_only_messages(messages):
    """Replace non-text content parts (e.g. historical image_url attachments)
    with a short text note so text-only metered Fireworks models can serve
    chats with image history without sending unpriced image tokens."""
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


@dataclass
class _Attempt:
    engine: FireworksMeteredEngine
    wire_model: str
    http_requests: int = 0


_active: ContextVar[_Attempt | None] = ContextVar(
    "ergo_fireworks_metered_attempt", default=None
)


def _inner_transport() -> httpx.AsyncBaseTransport:
    """The real network transport (tests replace it with httpx.MockTransport)."""
    return httpx.AsyncHTTPTransport()


class _MeteredTransport(httpx.AsyncBaseTransport):
    """Sends a request only inside a spend-guarded attempt, only to the fixed
    Fireworks chat completions URL, only for the authorized wire model, once."""

    def __init__(self, engine: FireworksMeteredEngine):
        self._engine = weakref.ref(engine)
        self._inner = _inner_transport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        attempt = _active.get()
        if attempt is None or attempt.engine is not self._engine():
            msg = (
                "Fireworks requests are only sent by the metered engine's guarded send"
            )
            raise PolicyError(msg)
        url = request.url
        if (
            url.scheme != "https"
            or url.host != FIREWORKS_HOST
            or url.port not in (None, 443)
            or url.path != CHAT_PATH
        ):
            msg = "The metered Fireworks engine only sends to the fixed Fireworks chat endpoint"
            raise PolicyError(msg)
        try:
            body = json.loads(request.content or b"{}")
        except ValueError as exc:
            msg = "The metered Fireworks engine only sends JSON chat requests"
            raise PolicyError(msg) from exc
        if not isinstance(body, dict) or body.get("model") != attempt.wire_model:
            msg = "The request's model isn't the one the spend guard authorized"
            raise PolicyError(msg)
        if attempt.http_requests:
            msg = "One HTTP request per guarded attempt (no hidden retries)"
            raise PolicyError(msg)
        key = os.environ.get(FIREWORKS_KEY_ENV, "")
        if not key:
            msg = f"{FIREWORKS_KEY_ENV} isn't set; Fireworks metered pool can't send"
            raise SpendDenied(msg)
        for name in _DROP_HEADERS:
            request.headers.pop(name, None)
        request.headers["Authorization"] = f"Bearer {key}"
        del key
        attempt.http_requests += 1
        try:
            return await self._inner.handle_async_request(request)
        finally:
            request.headers["Authorization"] = "Bearer [redacted]"

    async def aclose(self) -> None:
        await self._inner.aclose()


class FireworksMeteredEngine(OpenAIAPIEngine):
    """Spend-guarded Fireworks Chat Completions engine (see module docstring)."""

    engine_type = "fireworks_metered"
    selects_host_openai_key = False
    transport_type = "api"
    supports_request_limits = True
    spend_adapter = OpenAIChatAdapter()

    def __init__(self, config: dict):
        config = dict(config or {})
        if bad := sorted(_RESERVED_CONFIG & set(config)):
            msg = (
                f"The metered Fireworks engine's {', '.join(bad)} can't be configured: "
                "the endpoint and credentials are fixed"
            )
            raise PolicyError(msg)
        key_env = str(config.get("api_key_env") or FIREWORKS_KEY_ENV)
        if key_env != FIREWORKS_KEY_ENV:
            msg = f"The metered Fireworks engine only reads {FIREWORKS_KEY_ENV}"
            raise PolicyError(msg)
        model = config.get("model")
        if (
            not isinstance(model, str)
            or not model.strip()
            or any(c.isspace() for c in model)
        ):
            msg = "The metered Fireworks engine needs a non-empty model name"
            raise PolicyError(msg)
        # Strip api_key_env before calling OpenAIAPIEngine.__init__ so the
        # OpenAI key resolver never reads or stores FIREWORKS_API_KEY.
        base_config = {k: v for k, v in config.items() if k != "api_key_env"}
        super().__init__(base_config)
        self.api_key = None
        self.api_key_env = FIREWORKS_KEY_ENV
        self.base_url = FIREWORKS_BASE_URL
        self._wire_model = wire_model_id(self.model)
        from django_ergo.conversation.transport_identity import identity

        self._transport_identity = identity(
            "fireworks_metered",
            "api",
            {},
            key_env=FIREWORKS_KEY_ENV,
            account=config.get("_pool_account", ""),
            model=self.model,
        )

    def __repr__(self) -> str:
        return f"<FireworksMeteredEngine {self.model}>"

    def _get_client(self):
        if self._client is None:
            import openai

            self._client = openai.AsyncOpenAI(
                api_key=_KEY_PLACEHOLDER,
                base_url=FIREWORKS_BASE_URL,
                max_retries=0,
                timeout=REQUEST_TIMEOUT,
                http_client=httpx.AsyncClient(
                    transport=_MeteredTransport(self),
                    follow_redirects=False,
                    timeout=REQUEST_TIMEOUT,
                ),
            )
        return self._client

    async def _create_completion(self, kwargs: dict):
        """Strictly require a spend guard; reserve, send once, and price usage."""
        guard = getattr(self, "spend_guard", None)
        if guard is None:
            msg = "Fireworks metered engine requires a spend guard; refusing to send"
            raise SpendDenied(msg)
        if kwargs.get("stream"):
            msg = "The metered Fireworks engine doesn't stream"
            raise PolicyError(msg)
        if "messages" in kwargs:
            kwargs = {**kwargs, "messages": _text_only_messages(kwargs["messages"])}
        guard.check_transport(self._transport_identity)
        return await guard.call(
            kwargs, self.spend_adapter, lambda: self._send_completion(kwargs)
        )

    async def _send_completion(self, kwargs: dict):
        guard = getattr(self, "spend_guard", None)
        if guard is None:
            msg = "Fireworks metered engine requires a spend guard; refusing to send"
            raise SpendDenied(msg)
        if not os.environ.get(FIREWORKS_KEY_ENV):
            msg = f"{FIREWORKS_KEY_ENV} isn't set; Fireworks metered pool can't send"
            raise SpendDenied(msg)
        client = self._get_client()
        from django_ergo.conversation.transport_identity import with_endpoint

        guard.check_transport(
            with_endpoint(
                self._transport_identity, getattr(client, "base_url", self.base_url)
            )
        )
        wire_kwargs = {**kwargs, "model": self._wire_model}
        if self.request_limits is not None:
            limits = self.request_limits
            options = enforce_request_limits(
                limits, wire_kwargs, "max_completion_tokens"
            )
            client = client.with_options(**options, max_retries=0)
        attempt = _Attempt(engine=self, wire_model=self._wire_model)
        token = _active.set(attempt)
        try:
            coro = client.chat.completions.create(**wire_kwargs)
            if self.request_limits is not None:
                return await with_deadline(self.request_limits, coro)
            return await coro
        except BaseException as exc:
            policy = _policy_cause(exc)
            if policy is not None and policy is not exc:
                raise policy from None
            raise
        finally:
            _active.reset(token)


def _policy_cause(exc: BaseException | None) -> PolicyError | None:
    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, PolicyError):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return None
