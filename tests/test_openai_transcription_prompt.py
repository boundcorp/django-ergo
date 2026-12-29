"""Unit tests for optional prompt= parameter on openai_transcription."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync

from django_ergo.conversation.attachments import openai_transcription


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("prompt", "expect_key"),
    [
        (None, False),
        ("", False),
        ("   \n\t  ", False),
        ("Bot: kitchen\nThread: Dinner plan", True),
    ],
)
def test_openai_transcription_forwards_only_nonempty_prompt(
    monkeypatch, prompt, expect_key
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-offline-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    create = AsyncMock(return_value=SimpleNamespace(text="hello", usage=None))
    fake_client = SimpleNamespace(
        base_url="https://api.openai.com/v1",
        audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)),
    )
    with patch("openai.AsyncOpenAI", return_value=fake_client):
        resp = async_to_sync(openai_transcription)(
            b"RIFF0000WAVE",
            "audio/wav",
            "test.wav",
            model="gpt-transcribe",
            prompt=prompt,
        )
    assert resp.text == "hello"
    kwargs = create.call_args.kwargs
    if expect_key:
        assert kwargs["prompt"] == prompt
    else:
        assert "prompt" not in kwargs
