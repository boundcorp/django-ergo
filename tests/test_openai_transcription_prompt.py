"""Unit tests for optional prompt= sanitization and forwarding on openai_transcription."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import openai
import pytest

from django_ergo.conversation.attachments import MAX_TRANSCRIPTION_PROMPT_CHARS
from django_ergo.conversation.attachments import openai_transcription
from django_ergo.conversation.attachments import sanitize_transcription_prompt


def _mock_transcription_client():
    client = MagicMock()
    client.base_url = "https://api.openai.com/v1"
    client.audio.transcriptions.create = AsyncMock(
        return_value=SimpleNamespace(text="hello", usage=None)
    )
    return client


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        (123, None),
        ({"k": "v"}, None),
        ([], None),
        ("", None),
        ("   \t\n\r  ", None),
        ("\x00\x07\x1f\x7f", None),
        ("Bot:\tdevbox\nThread:\x00Fix\x1f bug\r\n", "Bot: devbox Thread: Fix bug"),
        ("Bot: kitchen\nThread: Dinner plan", "Bot: kitchen Thread: Dinner plan"),
    ],
)
def test_sanitize_transcription_prompt(raw, expected):
    assert sanitize_transcription_prompt(raw) == expected


def test_sanitize_transcription_prompt_bounds_length():
    long_prompt = "word " * 300
    cleaned = sanitize_transcription_prompt(long_prompt)
    assert cleaned is not None
    assert len(cleaned) <= MAX_TRANSCRIPTION_PROMPT_CHARS == 800


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("prompt", "expected_prompt"),
    [
        (None, None),
        ("", None),
        ("   \n\t\x00  ", None),
        ("Bot: kitchen\nThread: Dinner plan", "Bot: kitchen Thread: Dinner plan"),
    ],
)
async def test_openai_transcription_forwards_only_nonempty_sanitized_prompt(
    monkeypatch, prompt, expected_prompt
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    client = _mock_transcription_client()
    with patch.object(openai, "AsyncOpenAI", return_value=client):
        resp = await openai_transcription(
            b"RIFF",
            "audio/wav",
            "a.wav",
            model="gpt-transcribe",
            prompt=prompt,
        )
    assert resp.text == "hello"
    kwargs = client.audio.transcriptions.create.await_args.kwargs
    if expected_prompt is None:
        assert "prompt" not in kwargs
    else:
        assert kwargs["prompt"] == expected_prompt


@pytest.mark.django_db(transaction=True)
async def test_openai_transcription_sanitizes_and_bounds_prompt(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    client = _mock_transcription_client()
    noisy_prompt = "Bot:\x00 devbox\n\t" + ("x" * 1000)
    with patch.object(openai, "AsyncOpenAI", return_value=client):
        await openai_transcription(
            b"RIFF",
            "audio/wav",
            "a.wav",
            model="gpt-transcribe",
            prompt=noisy_prompt,
        )
    kwargs = client.audio.transcriptions.create.await_args.kwargs
    assert kwargs["model"] == "gpt-transcribe"
    assert kwargs["response_format"] == "json"
    assert kwargs["prompt"].startswith("Bot: devbox ")
    assert "\x00" not in kwargs["prompt"]
    assert "\n" not in kwargs["prompt"]
    assert len(kwargs["prompt"]) == MAX_TRANSCRIPTION_PROMPT_CHARS
