"""Offline tests for packaging, strict API-key env isolation, rolling_7d, and zero_cash_mode."""

from __future__ import annotations

import datetime as dt
import json
import tomllib
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from packaging.requirements import Requirement

from django_ergo.bots import pools
from django_ergo.bots.providers import parse_providers
from django_ergo.conversation import spend_guard
from django_ergo.conversation import weekly_budgets as weekly
from django_ergo.conversation.engines import claude_api
from django_ergo.conversation.engines import google_wire
from django_ergo.conversation.engines.claude_api import (
    AuthenticationError as ClaudeAuthError,
)
from django_ergo.conversation.engines.claude_api import ClaudeAPIEngine
from django_ergo.conversation.engines.google_api import GoogleAPIEngine
from django_ergo.conversation.engines.google_errors import (
    AuthenticationError as GoogleAuthError,
)
from django_ergo.conversation.models import InferenceOutcome
from django_ergo.conversation.models import InferenceRequest
from django_ergo.conversation.models import ProviderBudgetFamily
from django_ergo.conversation.spend_guard import MeteredGuard
from django_ergo.conversation.spend_guard import SpendDenied
from django_ergo.conversation.spend_guard import check_unguarded_dispatch
from django_ergo.conversation.spend_guard import is_zero_cash_mode
from django_ergo.conversation.spend_guard import paid_dispatch_problem
from django_ergo.conversation.spend_guard import zero_cash_mode
from django_ergo.pricing import ExactPrice
from django_ergo.settings import api_settings
from tests.pool_authority import authority
from tests.test_model_pools import POOLS

User = get_user_model()
START = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
END = dt.datetime(2099, 1, 1, tzinfo=dt.UTC)


# ---------------------------------------------------------------------------
# Packaging & Settings
# ---------------------------------------------------------------------------


def test_pyproject_core_pydantic_and_optional_extras():
    config = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    )
    core_deps = {Requirement(d).name for d in config["project"]["dependencies"]}
    assert "pydantic" in core_deps

    extras = config["project"]["optional-dependencies"]
    assert {Requirement(d).name for d in extras["google"]} == {"httpx"}
    assert {Requirement(d).name for d in extras["claude"]} == {"anthropic"}
    assert {Requirement(d).name for d in extras["celery"]} == {"celery"}


def test_settings_defaults_include_gemini_and_anthropic_key_env():
    assert api_settings.OPENAI_API_KEY_ENV == ""
    assert api_settings.GEMINI_API_KEY_ENV == ""
    assert api_settings.ANTHROPIC_API_KEY_ENV == ""


# ---------------------------------------------------------------------------
# Strict API-Key Env Isolation: Google / Gemini
# ---------------------------------------------------------------------------


def test_google_config_api_key_env_never_falls_back_to_ambient(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "ambient-gemini-secret")
    monkeypatch.setenv("GOOGLE_API_KEY", "ambient-google-secret")
    monkeypatch.delenv("CUSTOM_GEMINI_KEY", raising=False)

    engine = GoogleAPIEngine(
        {"model": "gemini-2.5-flash", "api_key_env": "CUSTOM_GEMINI_KEY"}
    )
    assert json.loads(engine._transport_identity)[2] == "CUSTOM_GEMINI_KEY"
    assert google_wire.api_key("CUSTOM_GEMINI_KEY") == ""
    assert GoogleAPIEngine.configured("CUSTOM_GEMINI_KEY") is False

    with pytest.raises(GoogleAuthError, match="CUSTOM_GEMINI_KEY"):
        engine._key()

    monkeypatch.setenv("CUSTOM_GEMINI_KEY", "isolated-gemini-key")
    assert engine._key() == "isolated-gemini-key"
    assert GoogleAPIEngine.configured("CUSTOM_GEMINI_KEY") is True


def test_google_host_gemini_api_key_env_never_falls_back_to_ambient(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "ambient-gemini-secret")
    monkeypatch.setenv("GOOGLE_API_KEY", "ambient-google-secret")
    monkeypatch.delenv("HOST_GEMINI_KEY", raising=False)

    with override_settings(DJANGO_ERGO={"GEMINI_API_KEY_ENV": "HOST_GEMINI_KEY"}):
        engine = GoogleAPIEngine({"model": "gemini-2.5-flash"})
        assert json.loads(engine._transport_identity)[2] == "HOST_GEMINI_KEY"
        assert google_wire.api_key() == ""
        assert GoogleAPIEngine.configured() is False

        with pytest.raises(GoogleAuthError, match="HOST_GEMINI_KEY"):
            engine._key()

        monkeypatch.setenv("HOST_GEMINI_KEY", "host-isolated-gemini")
        assert engine._key() == "host-isolated-gemini"
        assert GoogleAPIEngine.configured() is True

        # Per-engine config api_key_env takes precedence over host selector.
        monkeypatch.delenv("ENGINE_GEMINI_KEY", raising=False)
        engine2 = GoogleAPIEngine(
            {"model": "gemini-2.5-flash", "api_key_env": "ENGINE_GEMINI_KEY"}
        )
        with pytest.raises(GoogleAuthError, match="ENGINE_GEMINI_KEY"):
            engine2._key()


def test_google_legacy_fallback_when_selectors_empty(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "legacy-google")
    with override_settings(DJANGO_ERGO={"GEMINI_API_KEY_ENV": ""}):
        engine = GoogleAPIEngine({"model": "gemini-2.5-flash"})
        assert engine._key() == "legacy-google"
        monkeypatch.setenv("GEMINI_API_KEY", "legacy-gemini")
        assert engine._key() == "legacy-gemini"


# ---------------------------------------------------------------------------
# Strict API-Key Env Isolation: Claude / Anthropic
# ---------------------------------------------------------------------------


def test_claude_config_api_key_env_fail_closed_and_explicit_sdk_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-anthropic-secret")
    monkeypatch.delenv("CUSTOM_ANTHROPIC_KEY", raising=False)

    created_kwargs: list[dict] = []

    class FakeAsyncAnthropic:
        def __init__(self, **kwargs):
            created_kwargs.append(kwargs)
            self.base_url = kwargs.get("base_url") or "https://api.anthropic.com"

    import anthropic

    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeAsyncAnthropic)

    engine = ClaudeAPIEngine(
        {"model": "claude-sonnet-5-5", "api_key_env": "CUSTOM_ANTHROPIC_KEY"}
    )
    assert json.loads(engine._transport_identity)[2] == "CUSTOM_ANTHROPIC_KEY"
    assert ClaudeAPIEngine.configured("CUSTOM_ANTHROPIC_KEY") is False

    # Missing configured env var MUST fail closed before AsyncAnthropic is created.
    with pytest.raises(ClaudeAuthError, match="CUSTOM_ANTHROPIC_KEY"):
        engine._get_client()
    assert created_kwargs == []

    # Empty whitespace-only value also fails closed.
    monkeypatch.setenv("CUSTOM_ANTHROPIC_KEY", "   ")
    with pytest.raises(ClaudeAuthError, match="CUSTOM_ANTHROPIC_KEY"):
        engine._get_client()
    assert created_kwargs == []

    # When set, explicit api_key is ALWAYS passed to AsyncAnthropic.
    monkeypatch.setenv("CUSTOM_ANTHROPIC_KEY", "isolated-claude-key")
    client = engine._get_client()
    assert isinstance(client, FakeAsyncAnthropic)
    assert len(created_kwargs) == 1
    assert created_kwargs[0]["api_key"] == "isolated-claude-key"


def test_claude_host_anthropic_api_key_env_never_falls_back(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-anthropic-secret")
    monkeypatch.delenv("HOST_ANTHROPIC_KEY", raising=False)

    created_kwargs: list[dict] = []

    class FakeAsyncAnthropic:
        def __init__(self, **kwargs):
            created_kwargs.append(kwargs)
            self.base_url = "https://api.anthropic.com"

    import anthropic

    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeAsyncAnthropic)

    with override_settings(DJANGO_ERGO={"ANTHROPIC_API_KEY_ENV": "HOST_ANTHROPIC_KEY"}):
        engine = ClaudeAPIEngine({"model": "claude-sonnet-5-5"})
        assert json.loads(engine._transport_identity)[2] == "HOST_ANTHROPIC_KEY"
        assert claude_api.anthropic_api_key() == ""
        assert ClaudeAPIEngine.configured() is False

        with pytest.raises(ClaudeAuthError, match="HOST_ANTHROPIC_KEY"):
            engine._get_client()
        assert created_kwargs == []

        monkeypatch.setenv("HOST_ANTHROPIC_KEY", "host-isolated-claude")
        engine._get_client()
        assert len(created_kwargs) == 1
        assert created_kwargs[0]["api_key"] == "host-isolated-claude"


def test_claude_legacy_behavior_when_selectors_empty(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-anthropic")
    created_kwargs: list[dict] = []

    class FakeAsyncAnthropic:
        def __init__(self, **kwargs):
            created_kwargs.append(kwargs)

    import anthropic

    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeAsyncAnthropic)

    with override_settings(DJANGO_ERGO={"ANTHROPIC_API_KEY_ENV": ""}):
        engine = ClaudeAPIEngine({"model": "claude-sonnet-5-5"})
        assert json.loads(engine._transport_identity)[2] == "ANTHROPIC_API_KEY"
        assert ClaudeAPIEngine.configured() is True
        engine._get_client()
        assert len(created_kwargs) == 1
        assert "api_key" not in created_kwargs[0]


# ---------------------------------------------------------------------------
# Rolling 7-Day Budget Window (rolling_7d)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_rolling_7d_totals_window_and_unknown_exposure_retention(monkeypatch, settings):
    settings.USE_TZ = True
    now = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)

    def make_row(*, age_timedelta: dt.timedelta, cost_status: str, cost_usd, reserved):
        row = InferenceRequest.objects.create(
            pool="grant:rolling-test",
            provider="openai",
            model="gpt-6.1-sol",
            billing_mode="metered",
            outcome=InferenceOutcome.OK
            if cost_status == "priced"
            else InferenceOutcome.ERROR,
            cost_status=cost_status,
            cost_usd=Decimal(cost_usd) if cost_usd is not None else None,
            reserved_usd=Decimal(reserved),
        )
        InferenceRequest.objects.filter(pk=row.pk).update(
            created_at=now - age_timedelta
        )
        return row

    # Priced 8 days ago -> outside [now - 7d, now]
    make_row(
        age_timedelta=dt.timedelta(days=8),
        cost_status="priced",
        cost_usd="40",
        reserved="40",
    )
    # Priced exactly 7 days ago -> inside boundary
    make_row(
        age_timedelta=dt.timedelta(days=7),
        cost_status="priced",
        cost_usd="15",
        reserved="15",
    )
    # Priced 2 days ago -> inside window
    make_row(
        age_timedelta=dt.timedelta(days=2),
        cost_status="priced",
        cost_usd="25",
        reserved="25",
    )
    # Unknown exposure from 14 days ago -> MUST STILL CONSUME AVAILABILITY!
    make_row(
        age_timedelta=dt.timedelta(days=14),
        cost_status="unknown",
        cost_usd=None,
        reserved="10",
    )
    # Pending hold from 9 days ago -> MUST STILL CONSUME AVAILABILITY!
    make_row(
        age_timedelta=dt.timedelta(days=9),
        cost_status="pending",
        cost_usd=None,
        reserved="5",
    )

    qs = InferenceRequest.objects.filter(pool="grant:rolling-test")
    spent, held = weekly.totals(qs, period=weekly.ROLLING_7D, now=now)
    assert spent == Decimal("40")  # 15 + 25 (8-day-old 40 excluded)
    assert held == Decimal("15")  # 10 + 5 (all unresolved holds kept)

    # 1 second later, the 7-day-old priced row rolls out, unknown holds stay.
    spent_next, held_next = weekly.totals(
        qs, period=weekly.ROLLING_7D, now=now + dt.timedelta(seconds=1)
    )
    assert spent_next == Decimal("25")
    assert held_next == Decimal("15")

    with pytest.raises(ValueError, match="rolling_7d"):
        weekly.totals(qs, period="monthly", now=now)


@pytest.mark.django_db(transaction=True)
def test_rolling_7d_end_to_end_reserve_and_sliding_expiry(monkeypatch, settings):
    settings.USE_TZ = True
    clock = [dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=dt.UTC)]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    monkeypatch.setenv("TEST_POOL_OPENAI_KEY", "sk-synthetic-rolling")
    monkeypatch.setenv("TEST_POOL_ANTHROPIC_KEY", "sk-synthetic-ant")

    owner = User.objects.create(username="lee")
    admin = User.objects.create(username="rolling-admin", is_superuser=True)
    providers = parse_providers(POOLS.replace("budget_usd: 10", "budget_usd: 100"))
    config = providers.pools.get("paid")
    for ref in pools.pool_refs(providers, config, metered=True):
        head, _, model = ref.partition("/")
        weekly.assert_mapping(
            actor_id=admin.pk,
            owner_id=owner.pk,
            identity=pools.transport_identity(providers.providers[head], model),
            account_label=head,
            assertion="Synthetic rolling_7d account mapping",
        )
    for family in ProviderBudgetFamily.objects.all():
        weekly.set_consent(
            actor_id=owner.pk,
            family_id=family.pk,
            version=0,
            weekly_usd="100",
            enabled=True,
            valid_from=START,
            expires_at=END,
            note="Synthetic rolling_7d consent",
        )

    accounts = pools.funding_accounts(providers, config)
    weekly.validate_pool_period(weekly.ROLLING_7D, 0, accounts)
    pools.approve_funding(
        providers,
        "paid",
        by_id=owner.pk,
        budget_usd="50",
        expires_at=END,
        valid_from=START,
        accounts=accounts,
        budget_period=weekly.ROLLING_7D,
        version=0,
        note="Synthetic rolling_7d pool approval",
    )
    grant = pools.snapshot(providers, owner.pk).get("paid").grant
    assert grant.budget_period == weekly.ROLLING_7D

    ref = "openai/gpt-6.1-sol"
    pk1 = spend_guard.reserve(
        grant_id=grant.pk,
        provider="openai",
        model="gpt-6.1-sol",
        amount=Decimal("35"),
        user_id=owner.pk,
        fields={},
        current=authority(providers, ref),
    )
    spend_guard._finish(pk1, cost_status="priced", cost_usd=Decimal("35"), outcome="ok")
    InferenceRequest.objects.filter(pk=pk1).update(created_at=clock[0])

    # Unknown hold of $10
    pk_unknown = spend_guard.reserve(
        grant_id=grant.pk,
        provider="openai",
        model="gpt-6.1-sol",
        amount=Decimal("10"),
        user_id=owner.pk,
        fields={},
        current=authority(providers, ref),
    )
    InferenceRequest.objects.filter(pk=pk_unknown).update(created_at=clock[0])

    # 35 spent + 10 held = 45; reserving 6 exceeds $50 rolling_7d budget
    with pytest.raises(SpendDenied, match="budget"):
        spend_guard.reserve(
            grant_id=grant.pk,
            provider="openai",
            model="gpt-6.1-sol",
            amount=Decimal("6"),
            user_id=owner.pk,
            fields={},
            current=authority(providers, ref),
        )

    # Advance 7 days + 1 second: pk1 rolls out, pk_unknown (still unpriced) stays held!
    clock[0] += dt.timedelta(days=7, seconds=1)
    spent, held = spend_guard.spent_and_reserved(grant.pk, now=clock[0])
    assert spent == Decimal("0")
    assert held == Decimal("10")

    fam_spent, fam_held = spend_guard.family_spent_and_reserved(
        grant.envelope_id, period=weekly.ROLLING_7D, now=clock[0]
    )
    assert (fam_spent, fam_held) == (Decimal("0"), Decimal("10"))

    # Can reserve up to $40 ($50 - $10 unknown hold), not $41.
    with pytest.raises(SpendDenied, match="budget"):
        spend_guard.reserve(
            grant_id=grant.pk,
            provider="openai",
            model="gpt-6.1-sol",
            amount=Decimal("41"),
            user_id=owner.pk,
            fields={},
            current=authority(providers, ref),
        )
    pk2 = spend_guard.reserve(
        grant_id=grant.pk,
        provider="openai",
        model="gpt-6.1-sol",
        amount=Decimal("40"),
        user_id=owner.pk,
        fields={},
        current=authority(providers, ref),
    )
    assert pk2 is not None

    # Paid coding launches remain refused under rolling_7d recurring funding.
    with pytest.raises(SpendDenied, match="paid coding launches"):
        spend_guard.reserve(
            grant_id=grant.pk,
            provider="openai",
            model="gpt-6.1-sol",
            amount=Decimal("1"),
            user_id=owner.pk,
            fields={},
            current=authority(providers, ref),
            launch=True,
        )


# ---------------------------------------------------------------------------
# zero_cash_mode ContextVar Hard Refusal
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_zero_cash_mode_hard_refuses_all_paid_dispatch_paths():
    assert is_zero_cash_mode() is False
    assert await sync_to_async(paid_dispatch_problem)() == ""

    sent = []

    async def should_never_send():
        sent.append(True)
        return SimpleNamespace(id="resp_1", usage=None)

    guard = MeteredGuard(
        pool="paid",
        provider="openai",
        model="gpt-6.1-sol",
        grant_id="fake-grant",
        price=ExactPrice(
            provider="openai",
            model="gpt-6.1-sol",
            input=Decimal("1"),
            cached=Decimal("0.5"),
            output=Decimal("2"),
        ),
    )

    with zero_cash_mode():
        assert is_zero_cash_mode() is True
        assert "Zero-cash mode" in paid_dispatch_problem()
        assert "Zero-cash mode" in paid_dispatch_problem(legacy=True)

        with pytest.raises(SpendDenied, match="Zero-cash mode"):
            await check_unguarded_dispatch()

        with pytest.raises(SpendDenied, match="Zero-cash mode"):
            spend_guard.reserve(
                grant_id="fake-grant",
                provider="openai",
                model="gpt-6.1-sol",
                amount=Decimal("0.01"),
                user_id=1,
                fields={},
            )

        with pytest.raises(SpendDenied, match="Zero-cash mode"):
            await guard.call(
                {
                    "model": "gpt-6.1-sol",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                "max_completion_tokens",
                should_never_send,
            )

        # Nested disable temporarily restores dispatch within inner block only.
        with zero_cash_mode(False):
            assert is_zero_cash_mode() is False
            assert await sync_to_async(paid_dispatch_problem)() == ""
        assert is_zero_cash_mode() is True

    assert is_zero_cash_mode() is False
    assert sent == []
