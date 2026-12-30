"""
Pytest configuration for OpenAI testing.
"""


def pytest_configure(config):
    """Configure pytest markers."""
    config.addinivalue_line("markers", "openai: mark test as OpenAI integration test")
    config.addinivalue_line(
        "markers", "openai_real: mark test as requiring real OpenAI API"
    )
    config.addinivalue_line(
        "markers", "openai_mocked: mark test as using mocked OpenAI API"
    )
    config.addinivalue_line("markers", "live: explicitly allow live provider HTTP")
    config.addinivalue_line("markers", "slow: mark test as slow")
    config.addinivalue_line("markers", "integration: mark test as integration test")


import pytest  # noqa: E402

DB_FIXTURES = {"db", "transactional_db", "django_db_reset_sequences"}


@pytest.fixture(autouse=True)
def _provider_switches_without_db(request, monkeypatch):
    """Runtime provider switches (bots.pools) live in the database. Tests that
    don't use it read none, as a fresh deployment has none."""
    if request.node.get_closest_marker("django_db") is None and not (
        DB_FIXTURES & set(request.fixturenames)
    ):
        monkeypatch.setattr("django_ergo.bots.pools.disabled_providers", set)
        # The stale-usage refusal's sync-error diagnostic reads the database.
        monkeypatch.setattr(
            "django_ergo.bots.routing.last_usage_sync_error", lambda provider: ""
        )
        monkeypatch.setattr(
            "django_ergo.bots.pools.paid_dispatch_problem", lambda **kwargs: ""
        )
        monkeypatch.setattr(
            "django_ergo.conversation.spend_guard.paid_dispatch_problem",
            lambda **kwargs: "",
        )


@pytest.fixture(autouse=True)
def _isolated_openai_aliases(monkeypatch):
    """Temporary selectors model one process per test."""
    from django_ergo import openai_env

    monkeypatch.setattr(openai_env, "_NAMES", set())


@pytest.fixture(autouse=True)
def _offline_provider_http(request, monkeypatch):
    """Inherited credentials never authorize a real HTTP transport in offline tests."""
    import os

    import httpx

    if (
        request.node.get_closest_marker("live")
        or os.environ.get("ERGO_TEST_LIVE") == "1"
    ):
        return

    def refuse(*args, **kwargs):
        message = "Real provider HTTP dispatch is forbidden in offline tests"
        raise AssertionError(message)

    async def arefuse(*args, **kwargs):
        refuse()

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", arefuse)


@pytest.fixture(autouse=True)
def _offline_decisions_client(request, monkeypatch):
    """Default Decisions clients are zero-cash; explicit mock transports still work."""
    import os

    from django_ergo.assistants import is_zero_cash_mode
    from django_ergo.assistants import zero_cash_mode
    from django_ergo.decisions import assistant as decisions_assistant
    from django_ergo.decisions.client import GeminiDecision2Client

    if (
        request.node.get_closest_marker("live")
        or os.environ.get("ERGO_TEST_LIVE") == "1"
    ):
        return
    decide = GeminiDecision2Client.decide
    adecide = GeminiDecision2Client.adecide

    def explicit_transport(client):
        return any(
            getattr(client, name, None) is not None
            for name in (
                "_transport",
                "_async_transport",
                "_http_client",
                "_async_http_client",
            )
        )

    def offline(self, *args, **kwargs):
        with zero_cash_mode(is_zero_cash_mode() or not explicit_transport(self)):
            return decide(self, *args, **kwargs)

    async def aoffline(self, *args, **kwargs):
        with zero_cash_mode(is_zero_cash_mode() or not explicit_transport(self)):
            return await adecide(self, *args, **kwargs)

    run_chunk = decisions_assistant._run_chunk

    async def offline_chunk(spec, input_data, *, user, client, metadata, sync_dispatch):  # noqa: PLR0913
        with zero_cash_mode(is_zero_cash_mode() or not explicit_transport(client)):
            return await run_chunk(
                spec,
                input_data,
                user=user,
                client=client,
                metadata=metadata,
                sync_dispatch=sync_dispatch,
            )

    monkeypatch.setattr(decisions_assistant, "_run_chunk", offline_chunk)
    monkeypatch.setattr(GeminiDecision2Client, "decide", offline)
    monkeypatch.setattr(GeminiDecision2Client, "adecide", aoffline)
