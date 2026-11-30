"""Host-wide OpenAI selector (``DJANGO_ERGO['OPENAI_API_KEY_ENV']``), offline.

Both names are fakes. Nothing here reaches a network.
"""

import httpx
import pytest
from django.test import override_settings

from django_ergo.conversation.engines.openai_api import OpenAIAPIEngine
from django_ergo.embedding_providers import OpenAIEmbeddingProvider
from django_ergo.openai_credentials import selected_openai_key
from django_ergo.openai_credentials import voice_openai_key

SELECTOR = {"OPENAI_API_KEY_ENV": "TEST_HOST_ORG_KEY"}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TEST_HOST_ORG_KEY", raising=False)


def test_unset_selector_keeps_legacy_behaviour(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-fake")
    assert selected_openai_key() == "ambient-fake"
    assert OpenAIAPIEngine({}).api_key is None  # SDK default, as before
    assert OpenAIEmbeddingProvider({}).api_key == "ambient-fake"


@override_settings(DJANGO_ERGO=SELECTOR)
def test_selector_wins_over_ambient(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-fake")
    monkeypatch.setenv("TEST_HOST_ORG_KEY", "org-fake")
    assert selected_openai_key() == "org-fake"
    assert voice_openai_key() == "org-fake"
    assert OpenAIAPIEngine({}).api_key == "org-fake"
    assert OpenAIEmbeddingProvider({}).api_key == "org-fake"


@override_settings(DJANGO_ERGO=SELECTOR)
@pytest.mark.parametrize("value", [None, ""])
def test_selected_key_missing_or_empty_refuses_despite_ambient(monkeypatch, value):
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-fake")
    if value is not None:
        monkeypatch.setenv("TEST_HOST_ORG_KEY", value)
    for build in (
        selected_openai_key,
        voice_openai_key,
        lambda: OpenAIAPIEngine({}),
        lambda: OpenAIEmbeddingProvider({}),
    ):
        with pytest.raises(ValueError, match="TEST_HOST_ORG_KEY"):
            build()


@override_settings(DJANGO_ERGO=SELECTOR)
def test_consumer_selector_beats_host_selector(monkeypatch):
    monkeypatch.setenv("TEST_HOST_ORG_KEY", "org-fake")
    monkeypatch.setenv("TEST_OTHER_KEY", "other-fake")
    assert OpenAIAPIEngine({"api_key_env": "TEST_OTHER_KEY"}).api_key == "other-fake"
    assert OpenAIEmbeddingProvider({"api_key_env": "TEST_OTHER_KEY"}).api_key == (
        "other-fake"
    )


@override_settings(DJANGO_ERGO=SELECTOR)
def test_other_providers_do_not_take_the_openai_selector(monkeypatch):
    from django_ergo.conversation.engines.codex_cli import CodexCLIEngine
    from django_ergo.conversation.engines.fireworks_api import FireworksAPIEngine
    from django_ergo.conversation.engines.google_api import GoogleAPIEngine

    monkeypatch.setenv("TEST_HOST_ORG_KEY", "org-fake")
    for cls in (CodexCLIEngine, FireworksAPIEngine, GoogleAPIEngine):
        assert cls.selects_host_openai_key is False
    assert FireworksAPIEngine({"model": "accounts/x/models/y"}).api_key is None


@override_settings(DJANGO_ERGO=SELECTOR)
async def test_sdk_gets_explicit_selected_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-fake")
    monkeypatch.setenv("TEST_HOST_ORG_KEY", "org-fake")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"object": "list", "data": []})

    engine = OpenAIAPIEngine({})
    import openai

    real = openai.AsyncOpenAI

    def build(**kwargs):
        kwargs["http_client"] = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        return real(**kwargs)

    monkeypatch.setattr(openai, "AsyncOpenAI", build)
    await engine.client.models.list()
    assert seen == ["Bearer org-fake"]


@override_settings(DJANGO_ERGO=SELECTOR)
def test_host_selector_is_withheld_from_children(monkeypatch):
    from django_ergo.openai_env import openai_credential_names

    assert "TEST_HOST_ORG_KEY" in openai_credential_names()
