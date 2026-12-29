from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django_ergo.conversation.models import ConversationSession, StructuredCall
from django_ergo.pricing import call_cost_parts

from ergonaut.api import voice


@pytest.fixture
def transcription(test_user, settings, monkeypatch):
    user, client = test_user
    session = ConversationSession.objects.create(user=user, bot_name="test", engine_type="openai")
    settings.VOICE_TRANSCRIPTION_ENABLED = True
    settings.VOICE_TRANSCRIPTION_MODEL = "gpt-4o-mini-transcribe"
    settings.VOICE_TRANSCRIPTION_PER_MINUTE = 100
    settings.VOICE_TRANSCRIPTION_PER_DAY = 100
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(voice, "_duration", lambda *_: 60.0)
    provider = AsyncMock(return_value=SimpleNamespace(text="private words", usage=None))
    monkeypatch.setattr(voice, "openai_transcription", provider)

    def send():
        audio = SimpleUploadedFile("a.wav", b"RIFF0000WAVEdata", content_type="audio/wav")
        return client.post(f"/api/sessions/{session.id}/voice", {"audio": audio})

    return user, session, client, provider, send


@pytest.mark.parametrize("include_text_tokens", [True, False])
def test_token_usage_is_attributed_and_in_cost_report(transcription, include_text_tokens):
    user, session, client, provider, send = transcription
    details = {"audio_tokens": 1000}
    if include_text_tokens:
        details["text_tokens"] = 100
    provider.return_value.usage = SimpleNamespace(
        input_tokens=1100,
        output_tokens=200,
        input_token_details=SimpleNamespace(**details),
    )
    assert send().status_code == 200
    row = StructuredCall.objects.get(kind="voice_transcription")
    assert row.user == user and row.session == session
    assert row.input_tokens == 1100 and row.output_tokens == 200
    assert row.cost_usd == Decimal("0.004125")
    assert row.metadata["transcription"] == {
        "cost_source": "tokens",
        "estimated": False,
        "unpriced": False,
        "audio_tokens": 1000,
        "text_tokens": 100,
    }
    assert "private words" not in str(row.metadata) + row.request + str(row.response)
    result = client.get("/api/costs").json()
    assert result["total"]["cost"] == pytest.approx(0.004125)
    assert any(r["name"] == "voice_transcription" and r["calls"] == 1 for r in result["by_kind"])


def test_paid_transcription_in_cli_session(transcription):
    _, session, client, _, send = transcription
    session.transport_type = "cli"
    session.save(update_fields=["transport_type"])
    assert send().status_code == 200
    row = StructuredCall.objects.get(kind="voice_transcription")
    assert sum(call_cost_parts(row).values()) == pytest.approx(0.003)
    total = client.get("/api/costs").json()["total"]
    assert total["cost"] == pytest.approx(0.003)
    assert total["subscription_calls"] == 0


@pytest.mark.parametrize(
    "model,usage,expected,estimated",
    [
        ("gpt-transcribe", None, "0.0045", True),
        ("gpt-transcribe", SimpleNamespace(seconds=30.0), "0.00225", False),
        ("gpt-4o-mini-transcribe", None, "0.003", True),
        ("whisper-1", None, "0.006", True),
        ("whisper-1", SimpleNamespace(seconds=30.0), "0.003", False),
    ],
)
def test_duration_costs(transcription, settings, model, usage, expected, estimated):
    _, _, _, provider, send = transcription
    settings.VOICE_TRANSCRIPTION_MODEL = model
    provider.return_value.usage = usage
    assert send().status_code == 200
    row = StructuredCall.objects.get(kind="voice_transcription")
    assert row.cost_usd == Decimal(expected)
    assert row.metadata["transcription"] == {
        "cost_source": "duration",
        "estimated": estimated,
        "unpriced": False,
        "seconds": 60.0 if usage is None else 30.0,
    }


def test_unknown_model_and_failure(transcription, settings, caplog):
    _, session, client, provider, send = transcription
    settings.VOICE_TRANSCRIPTION_MODEL = "unknown-model"
    session.transport_type = "cli"
    session.save(update_fields=["transport_type"])
    assert send().status_code == 200
    row = StructuredCall.objects.get(kind="voice_transcription")
    assert row.cost_usd is None and row.metadata["transcription"]["unpriced"]
    assert call_cost_parts(row) is None
    assert "private words" not in caplog.text
    assert client.get("/api/costs").json()["total"]["unpriced_calls"] == 1
    provider.side_effect = RuntimeError("private words")
    assert send().status_code == 502
    assert StructuredCall.objects.filter(kind="voice_transcription").count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("model", ["whisper-large-v3", "whisper-1"])
def test_local_stt_end_to_end_zero_cost_and_preserves_cloud_daily_cap(test_user, monkeypatch, caplog, model):
    import httpx
    import openai
    from asgiref.sync import async_to_sync
    from django.test import override_settings
    from django_ergo.conversation import spend_guard
    from django_ergo.conversation.attachments import openai_transcription
    from django_ergo.conversation.models import StructuredCallStatus

    user, client = test_user
    session = ConversationSession.objects.create(user=user, bot_name="test", engine_type="openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-cloud-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    seen_urls = []
    real_async_openai = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai,
        "AsyncOpenAI",
        lambda **kw: real_async_openai(
            **kw,
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: (
                        seen_urls.append(str(req.url))
                        or httpx.Response(
                            200,
                            json={"text": "ok", "usage": {"seconds": 90.0}},
                        )
                    )
                )
            ),
        ),
    )

    large_audio = b"R" * 600_000
    with override_settings(
        DJANGO_ERGO={
            "VOICE_TRANSCRIPTION_BASE_URL": "http://whisper.internal:8000/v1",
            "VOICE_TRANSCRIPTION_MAX_BYTES": 1_000_000,
            "VOICE_TRANSCRIPTION_MAX_COST_USD": "0.01",
            "VOICE_TRANSCRIPTION_DAILY_USD": "0.01",
        }
    ):
        with pytest.raises(spend_guard.SpendDenied, match="empty"):
            async_to_sync(openai_transcription)(b"", "audio/wav", "empty.wav", model=model)
        with pytest.raises(spend_guard.SpendDenied, match="exceeds transcription limit"):
            async_to_sync(openai_transcription)(b"x" * 1_000_001, "audio/wav", "big.wav", model=model)

        response = async_to_sync(openai_transcription)(large_audio, "audio/wav", "long.wav", model=model)
        voice._record_transcription(user, session, model, response, 90.0)

    assert seen_urls == ["http://whisper.internal:8000/v1/audio/transcriptions"]
    assert f"No transcription price configured for model {model}" not in caplog.text
    assert StructuredCall.objects.filter(kind="voice_transcription").count() == 1
    row = StructuredCall.objects.get(kind="voice_transcription")
    assert row.status == StructuredCallStatus.COMPLETED
    assert row.cost_usd == Decimal(0)
    assert row.metadata["transcription"] == {
        "cost_source": "local",
        "estimated": False,
        "unpriced": False,
        "local": True,
        "seconds": 90.0,
    }
    assert row.metadata["cost_parts"] == {
        "input": 0.0,
        "cache_write": 0.0,
        "cache_read": 0.0,
        "output": 0.0,
    }
    assert call_cost_parts(row) == {
        "input": 0.0,
        "cache_write": 0.0,
        "cache_read": 0.0,
        "output": 0.0,
    }
    costs = client.get("/api/costs").json()
    assert costs["total"]["unpriced_calls"] == 0
    assert costs["total"]["cost"] == 0.0
    assert spend_guard._daily_transcription_spent_usd() == Decimal(0)

    # Cloud STT still enforces per-request cost & daily cap untouched by local usage.
    with override_settings(
        DJANGO_ERGO={
            "VOICE_TRANSCRIPTION_BASE_URL": "",
            "VOICE_TRANSCRIPTION_MAX_BYTES": 1_000_000,
            "VOICE_TRANSCRIPTION_MAX_COST_USD": "0.01",
            "VOICE_TRANSCRIPTION_DAILY_USD": "0.01",
        }
    ):
        with pytest.raises(spend_guard.SpendDenied, match="Estimated transcription cost"):
            async_to_sync(openai_transcription)(large_audio, "audio/wav", "cloud-big.wav", model="whisper-1")

        cloud_resp = async_to_sync(openai_transcription)(
            b"R" * 30_000, "audio/wav", "cloud-small.wav", model="whisper-1"
        )
        voice._record_transcription(user, session, "whisper-1", cloud_resp, 90.0)
        assert spend_guard._daily_transcription_spent_usd() == Decimal("0.009")

        with pytest.raises(spend_guard.SpendDenied, match="Daily transcription spend"):
            async_to_sync(openai_transcription)(b"R" * 30_000, "audio/wav", "cloud-over-daily.wav", model="whisper-1")
