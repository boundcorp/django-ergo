"""The offline transport guard rejects provider traffic with ambient keys."""

import httpx
import pytest


@pytest.mark.parametrize(
    "url", ["https://example.com", "http://localhost.example.com", "http://192.0.2.1"]
)
def test_offline_http_rejects_non_loopback(url, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-test-key")
    with (
        httpx.Client(trust_env=False) as client,
        pytest.raises(AssertionError, match="Real provider HTTP dispatch"),
    ):
        client.get(url)


@pytest.mark.asyncio
async def test_offline_async_http_rejects_non_loopback(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-test-key")
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(AssertionError, match="Real provider HTTP dispatch"):
            await client.get("https://example.com")
