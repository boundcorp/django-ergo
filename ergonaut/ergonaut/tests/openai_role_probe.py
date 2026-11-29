"""Run in a subprocess by test_openai_selector_roles: one consumer role's OpenAI
paths with fake keys, MockTransport and no network. Prints one JSON line."""

import asyncio
import json
import os
import sys

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ergonaut.settings")
django.setup()

import httpx  # noqa: E402
import openai  # noqa: E402
from django.conf import settings  # noqa: E402

seen: list[str] = []


def handler(request: httpx.Request) -> httpx.Response:
    seen.append(request.headers["authorization"].removeprefix("Bearer "))
    path = request.url.path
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


_sync, _async = openai.OpenAI, openai.AsyncOpenAI
openai.OpenAI = lambda **kw: _sync(**kw, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
openai.AsyncOpenAI = lambda **kw: _async(**kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

from django_ergo.conversation import spend_guard  # noqa: E402


async def _no_dispatch_check():  # the spend ledger needs a database; not under test
    return None


spend_guard.check_unguarded_dispatch = _no_dispatch_check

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


async def main():
    engine = OpenAIAPIEngine(dict(api_settings.CONVERSATION_ENGINE_CONFIG))
    await engine.client.chat.completions.create(model="m", messages=[])
    await openai_transcription(b"x", "audio/wav", "a.wav")


def run():
    get_embedding_provider().generate_embedding("x")
    asyncio.run(main())


attempt("all", run)
out["used"] = sorted(set(seen))
out["transcriber"] = bool(settings.DJANGO_ERGO["AUDIO_TRANSCRIBER"])
if "--preflight" in sys.argv:
    # The bridges, preflight and /api/voice all read voice_openai_key().
    os.environ.pop("VOICE_OPENAI_API_KEY_ENV", None)
    from django_ergo.openai_credentials import voice_openai_key

    attempt("voice", lambda: out.__setitem__("voice", voice_openai_key()))
print(json.dumps(out))
