"""Run in a subprocess by test_openai_selector_roles: one consumer role's OpenAI
paths with fake keys, MockTransport and no network. Prints one JSON line."""

import asyncio
import json
import os
import sys

import httpx
import openai
import pytest  # noqa: F401 -- selects isolated project settings before Django setup

_sync, _async = openai.OpenAI, openai.AsyncOpenAI


def forbidden(*args, **kwargs):
    raise AssertionError("OpenAI client constructed during Django setup")


openai.OpenAI = forbidden
openai.AsyncOpenAI = forbidden

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ergonaut.settings")
django.setup()

from django.conf import settings  # noqa: E402

seen: list[str] = []
requests: list[str] = []


def handler(request: httpx.Request) -> httpx.Response:
    seen.append(request.headers["authorization"].removeprefix("Bearer "))
    path = request.url.path
    requests.append(path)
    if path.endswith("/embeddings"):
        body = {
            "object": "list",
            "model": "m",
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
            "data": [{"object": "embedding", "index": 0, "embedding": [0.0] * 1536}],
        }
    elif path.endswith("/audio/transcriptions"):
        body = {"text": "hi"}
    else:
        body = {
            "id": "c",
            "object": "chat.completion",
            "created": 0,
            "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        }
    return httpx.Response(200, json=body)


constructed = []


def check_arguments(kwargs):
    selector = os.environ.get("ERGONAUT_OPENAI_API_KEY_ENV")
    if selector:
        expected = os.environ.get(selector)
        assert expected, "SDK constructed with missing selected key"
        assert kwargs.get("api_key") == expected
    constructed.append(True)


def sync_client(**kwargs):
    check_arguments(kwargs)
    return _sync(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def async_client(**kwargs):
    check_arguments(kwargs)
    return _async(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


openai.OpenAI = sync_client
openai.AsyncOpenAI = async_client

from django_ergo.conversation import spend_guard  # noqa: E402


async def _no_dispatch_check(*args, **kwargs):  # the spend ledger needs a database; not under test
    return None


spend_guard.check_unguarded_dispatch = _no_dispatch_check
spend_guard.check_transcription_dispatch = _no_dispatch_check
spend_guard.reserve_transcription = _no_dispatch_check
spend_guard.settle_transcription = _no_dispatch_check

from django_ergo.conversation.attachments import openai_transcription  # noqa: E402
from django_ergo.conversation.engines.openai_api import OpenAIAPIEngine  # noqa: E402
from django_ergo.embedding_providers import get_embedding_provider  # noqa: E402
from django_ergo.settings import api_settings  # noqa: E402

out: dict = {"selector": settings.DJANGO_ERGO["OPENAI_API_KEY_ENV"], "errors": {}}


def attempt(name, fn):
    try:
        fn()
    except ValueError as exc:
        out["errors"][name] = str(exc)


async def chat():
    engine = OpenAIAPIEngine(dict(api_settings.CONVERSATION_ENGINE_CONFIG))
    await engine.client.chat.completions.create(model="m", messages=[])


async def transcription():
    await openai_transcription(b"x", "audio/wav", "a.wav")


attempt("embedding", lambda: get_embedding_provider().generate_embedding("x"))
attempt("chat", lambda: asyncio.run(chat()))
attempt("transcription", lambda: asyncio.run(transcription()))
out["used"] = seen
out["requests"] = requests
out["constructed"] = len(constructed)
out["transcriber"] = bool(settings.DJANGO_ERGO["AUDIO_TRANSCRIBER"])
if "--preflight" in sys.argv:
    # The bridges, preflight and /api/voice all read voice_openai_key().
    os.environ.pop("VOICE_OPENAI_API_KEY_ENV", None)
    from django_ergo.openai_credentials import voice_openai_key

    attempt("voice", lambda: out.__setitem__("voice", voice_openai_key()))
print(json.dumps(out))
