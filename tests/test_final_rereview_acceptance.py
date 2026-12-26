"""Mock-only acceptance for the final pool re-review."""

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model

from django_ergo.bots import pools
from django_ergo.conversation import spend_guard
from django_ergo.conversation.models import PaidDispatchState
from django_ergo.conversation.models import SpendGrant
from tests.pool_funding import fund
from tests.test_model_pools import POOLS
from tests.test_model_pools import environment  # noqa: F401
from tests.test_model_pools_authority import _process
from tests.test_model_pools_rereview import _guard

User = get_user_model()


@pytest.mark.django_db
def test_decisionless_authority_refuses(tmp_path):
    user = User.objects.create(username="lee")
    (tmp_path / "providers.yaml").write_text(POOLS)
    _, bot = _process(tmp_path)
    fund(bot.providers, user)
    guard = _guard(bot, user)
    assert isinstance(
        pools.SendAuthority(bot)(SpendGrant.objects.get(pk=guard.grant_id)), str
    )


@pytest.mark.django_db(transaction=True)
def test_pause_version_refuses_stale_and_missing():
    a = User.objects.create(username="a", is_superuser=True)
    b = User.objects.create(username="b", is_superuser=True)
    state = pools.set_paid_pause(by_id=a.pk, paused=True, version="")
    stale = state.updated_at.isoformat()
    state = pools.set_paid_pause(by_id=b.pk, paused=False, version=stale)
    pools.set_paid_pause(by_id=b.pk, paused=True, version=state.updated_at.isoformat())
    with pytest.raises(pools.VersionConflict):
        pools.set_paid_pause(by_id=a.pk, paused=False, version=stale)
    with pytest.raises(TypeError):
        pools.set_paid_pause(by_id=a.pk, paused=False)
    assert PaidDispatchState.objects.get(pk=1).paused


@pytest.mark.django_db(transaction=True)
def test_paused_transcription_refuses_before_client(monkeypatch):
    import openai

    from django_ergo.conversation.attachments import openai_transcription

    admin = User.objects.create(username="root", is_superuser=True)
    pools.set_paid_pause(by_id=admin.pk, paused=True, version="")
    calls = []
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: calls.append(kw))
    with pytest.raises(spend_guard.SpendDenied, match="paused"):
        async_to_sync(openai_transcription)(b"x", "audio/wav", "a.wav")
    assert not calls


@pytest.mark.django_db(transaction=True)
def test_direct_adapters_fenced_after_activation(monkeypatch):
    from django.utils import timezone

    from django_ergo.conversation import video
    from django_ergo.conversation.engines.fireworks_api import FireworksAPIEngine
    from django_ergo.plugins.web_search import WebSearchError
    from django_ergo.plugins.web_search import WebSearchPlugin

    PaidDispatchState.objects.create(pk=1, activated_at=timezone.now())
    calls = []
    monkeypatch.setattr(
        video.urllib.request, "urlopen", lambda *a, **k: calls.append(1)
    )
    with pytest.raises(spend_guard.SpendDenied, match="activated"):
        video.Gemini("fake")._request("GET", "https://example.invalid")
    with pytest.raises(WebSearchError, match="activated"):
        WebSearchPlugin.__new__(WebSearchPlugin)._search_anthropic("test", 1)
    with pytest.raises(spend_guard.SpendDenied, match="activated"):
        async_to_sync(FireworksAPIEngine._create_completion)(object(), {})
    assert not calls


@pytest.mark.django_db(transaction=True)
def test_legacy_unactivated_dispatch_remains_permitted():
    assert not spend_guard.paid_dispatch_problem(legacy=True)
    async_to_sync(spend_guard.check_unguarded_dispatch)()


@pytest.mark.django_db(transaction=True)
def test_subscription_cli_engines_are_not_blocked_by_paid_pool_activation(monkeypatch):
    """Activating metered pools must block unguarded paid API engines, never CLI subscriptions."""
    from django.utils import timezone

    from django_ergo.conversation.engines.claude_api import ClaudeAPIEngine
    from django_ergo.conversation.engines.claude_code import ClaudeCodeEngine
    from django_ergo.conversation.engines.codex_cli import CodexCLIEngine
    from django_ergo.conversation.engines.openai_api import OpenAIAPIEngine

    PaidDispatchState.objects.create(pk=1, activated_at=timezone.now())

    # Unguarded paid API engines still fail closed once pools are activated.
    with pytest.raises(spend_guard.SpendDenied, match="activated"):
        async_to_sync(ClaudeAPIEngine.__new__(ClaudeAPIEngine)._create_message)()
    with pytest.raises(spend_guard.SpendDenied, match="activated"):
        async_to_sync(OpenAIAPIEngine.__new__(OpenAIAPIEngine)._create_completion)({})

    # CLI subscription subclasses (transport_type="cli") bypass the paid-API latch.
    sent = []

    async def fake_send_claude(self, **kwargs):
        sent.append("claude_cli")
        return "ok-claude"

    async def fake_send_codex(self, kwargs):
        sent.append("codex_cli")
        return "ok-codex"

    monkeypatch.setattr(ClaudeCodeEngine, "_send_message", fake_send_claude)
    monkeypatch.setattr(CodexCLIEngine, "_send_completion", fake_send_codex)

    assert (
        async_to_sync(ClaudeCodeEngine.__new__(ClaudeCodeEngine)._create_message)()
        == "ok-claude"
    )
    assert (
        async_to_sync(CodexCLIEngine.__new__(CodexCLIEngine)._create_completion)({})
        == "ok-codex"
    )
    assert sent == ["claude_cli", "codex_cli"]


@pytest.mark.django_db(transaction=True)
def test_video_legacy_and_pause_boundaries(monkeypatch):
    from django_ergo.conversation import video

    calls = []
    monkeypatch.setattr(
        video.urllib.request, "urlopen", lambda *a, **kw: calls.append(1)
    )
    client = video.Gemini("fake")
    client._request("GET", "https://example.invalid")
    assert calls == [1]
    admin = User.objects.create(username="admin", is_superuser=True)
    pools.set_paid_pause(by_id=admin.pk, paused=True, version="")
    with pytest.raises(spend_guard.SpendDenied, match="paused"):
        client._request("GET", "https://example.invalid")
    assert calls == [1]


@pytest.mark.django_db
def test_coding_reservation_rechecks_captured_identity_and_privacy(
    tmp_path, monkeypatch
):
    from tests.test_model_pools import chat

    user = User.objects.create(username="lee")
    path = tmp_path / "providers.yaml"
    path.write_text(POOLS)
    _, bot = _process(tmp_path)
    fund(bot.providers, user)
    session = chat(bot, user, pool="paid")
    calls = []

    def intercept(**kwargs):
        path.write_text(
            POOLS.replace("TEST_POOL_OPENAI_KEY", "OTHER_KEY").replace(
                "TEST_POOL_ANTHROPIC_KEY", "OTHER_ANTHROPIC_KEY"
            )
            + "\nprivacy:\n  work:\n    bots: [devbox]\n    allow: []\n"
        )
        grant = SpendGrant.objects.get(pk=kwargs["grant_id"])
        calls.append(kwargs["current"](grant))
        raise spend_guard.SpendDenied(str(calls[-1]))

    monkeypatch.setattr(spend_guard, "reserve_launch", intercept)
    with pytest.raises(spend_guard.SpendDenied):
        pools.select_agent(
            bot, session, tier="medium", confinable=True, spend_bounded=True
        )
    assert len(calls) == 1 and isinstance(calls[0], str)


@pytest.mark.django_db(transaction=True)
def test_activated_pool_enforcement_allows_bounded_transcription_and_save_attachments(
    tmp_path, settings, monkeypatch
):
    """Bug 1: activating pool enforcement must NOT break voice transcription."""
    import httpx
    import openai
    from django.test import override_settings
    from django.utils import timezone

    from django_ergo.conversation.attachments import Attachment
    from django_ergo.conversation.attachments import openai_transcription
    from django_ergo.conversation.attachments import save_attachments
    from django_ergo.conversation.models import ConversationSession

    settings.MEDIA_ROOT = str(tmp_path)
    PaidDispatchState.objects.create(pk=1, activated_at=timezone.now(), paused=False)
    monkeypatch.setenv("OPENAI_API_KEY", "fake-voice-key")

    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"text": "buy oat milk"})

    real = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai,
        "AsyncOpenAI",
        lambda **kw: real(
            **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ),
    )

    resp = async_to_sync(openai_transcription)(
        b"OggS\x00\x02", "audio/ogg", "voice.ogg"
    )
    assert resp.text == "buy oat milk"
    assert len(seen) == 1

    user = User.objects.create(username="tg_voice")
    session = ConversationSession.objects.create(
        user=user, engine_type="claude", transport_type="api", status="active"
    )
    with override_settings(
        DJANGO_ERGO={
            "AUDIO_TRANSCRIBER": "django_ergo.conversation.attachments.openai_transcriber"
        }
    ):
        rows = async_to_sync(save_attachments)(
            session,
            0,
            [
                Attachment(
                    media_type="audio/ogg", data=b"OggS\x00\x02", filename="voice.ogg"
                )
            ],
        )
    assert len(rows) == 1
    assert rows[0].transcript == "buy oat milk"


@pytest.mark.django_db(transaction=True)
def test_transcription_enforces_size_cost_and_daily_bounds_before_client(
    monkeypatch,
):
    import openai
    from django.test import override_settings

    from django_ergo.conversation.attachments import openai_transcription
    from django_ergo.conversation.models import StructuredCall

    monkeypatch.setenv("OPENAI_API_KEY", "fake-voice-key")
    calls = []
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: calls.append(kw))

    with pytest.raises(spend_guard.SpendDenied, match="empty"):
        async_to_sync(openai_transcription)(b"", "audio/ogg", "empty.ogg")

    with (
        override_settings(DJANGO_ERGO={"VOICE_TRANSCRIPTION_MAX_BYTES": 8}),
        pytest.raises(spend_guard.SpendDenied, match="exceeds transcription limit"),
    ):
        async_to_sync(openai_transcription)(b"0123456789", "audio/ogg", "big.ogg")

    with (
        override_settings(DJANGO_ERGO={"VOICE_TRANSCRIPTION_MAX_COST_USD": "0.0001"}),
        pytest.raises(spend_guard.SpendDenied, match="Estimated transcription cost"),
    ):
        async_to_sync(openai_transcription)(b"x" * 5000, "audio/ogg", "costly.ogg")

    StructuredCall.objects.create(
        kind="voice_transcription",
        cost_usd="1.00",
        request="voice",
    )
    with (
        override_settings(DJANGO_ERGO={"VOICE_TRANSCRIPTION_DAILY_USD": "1.00"}),
        pytest.raises(spend_guard.SpendDenied, match="Daily transcription spend"),
    ):
        async_to_sync(openai_transcription)(b"x" * 100, "audio/ogg", "daily.ogg")
    assert not calls


@pytest.mark.django_db(transaction=True)
def test_transcription_custom_base_url_works_and_refuses_private_host(monkeypatch):
    import httpx
    import openai
    from django.test import override_settings

    from django_ergo.conversation.attachments import openai_transcription
    from django_ergo.conversation.inference_policy import PolicyError

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    seen = []

    def handler(request):
        seen.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(200, json={"text": "local whisper"})

    real = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai,
        "AsyncOpenAI",
        lambda **kw: real(
            **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ),
    )

    with override_settings(
        DJANGO_ERGO={"VOICE_TRANSCRIPTION_BASE_URL": "http://127.0.0.1:8080/v1"}
    ):
        resp = async_to_sync(openai_transcription)(b"RIFF", "audio/wav", "a.wav")
    assert resp.text == "local whisper"
    assert seen == [
        ("http://127.0.0.1:8080/v1/audio/transcriptions", "Bearer whisper-local")
    ]

    with (
        override_settings(
            DJANGO_ERGO={
                "VOICE_TRANSCRIPTION_BASE_URL": "https://api.fireworks.ai/inference/v1"
            }
        ),
        pytest.raises(PolicyError, match="fireworks.ai"),
    ):
        async_to_sync(openai_transcription)(b"RIFF", "audio/wav", "a.wav")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("explicit", "expected"), [(False, "whisper-local"), (True, "local-key")]
)
def test_custom_transcription_only_uses_explicit_key(monkeypatch, explicit, expected):
    import httpx
    import openai
    from django.test import override_settings

    from django_ergo.conversation.attachments import openai_transcription

    monkeypatch.setenv("OPENAI_API_KEY", "ambient-secret")
    monkeypatch.setenv("LOCAL_VOICE", "local-key")
    seen = []
    real = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai,
        "AsyncOpenAI",
        lambda **kw: real(
            **kw,
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: (
                        seen.append(req.headers["authorization"])
                        or httpx.Response(200, json={"text": "ok"})
                    )
                )
            ),
        ),
    )
    settings = {
        "VOICE_TRANSCRIPTION_BASE_URL": "http://127.0.0.1:8080/v1",
        "OPENAI_API_KEY_ENV": "UNSET_HOST_VOICE",
    }
    monkeypatch.delenv("UNSET_HOST_VOICE", raising=False)
    if explicit:
        settings["VOICE_OPENAI_API_KEY_ENV"] = "LOCAL_VOICE"
    with override_settings(DJANGO_ERGO=settings):
        async_to_sync(openai_transcription)(b"RIFF", "audio/wav", "a.wav")
    assert seen == [f"Bearer {expected}"]


@pytest.mark.django_db(transaction=True)
def test_transcription_reservation_settles_and_releases_budget():
    from decimal import Decimal
    from types import SimpleNamespace

    from django.test import override_settings

    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.models import StructuredCallStatus

    with override_settings(DJANGO_ERGO={"VOICE_TRANSCRIPTION_DAILY_USD": "0.001"}):
        call_id = async_to_sync(spend_guard.reserve_transcription)(
            data_len=3000, model="gpt-transcribe"
        )
        row = StructuredCall.objects.get(pk=call_id)
        assert row.status == StructuredCallStatus.IN_PROGRESS
        assert row.cost_usd > 0
        async_to_sync(spend_guard.settle_transcription)(call_id)
        row.refresh_from_db()
        assert row.status == StructuredCallStatus.FAILED
        assert row.cost_usd == 0
        call_id = async_to_sync(spend_guard.reserve_transcription)(
            data_len=3000, model="gpt-transcribe"
        )
        async_to_sync(spend_guard.settle_transcription)(
            call_id, SimpleNamespace(usage=SimpleNamespace(seconds=30))
        )
        row = StructuredCall.objects.get(pk=call_id)
        assert row.status == StructuredCallStatus.COMPLETED
        assert row.cost_usd == Decimal("0.00225")
        with pytest.raises(spend_guard.SpendDenied, match="Daily transcription"):
            async_to_sync(spend_guard.reserve_transcription)(
                data_len=1, model="gpt-transcribe"
            )
