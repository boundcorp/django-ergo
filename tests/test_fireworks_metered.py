"""Tests for the spend-guarded metered Fireworks API engine (type: fireworks_metered)."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

import httpx
import pytest
from django.contrib.auth import get_user_model

from django_ergo.bots import pools
from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.providers import Providers
from django_ergo.bots.providers import ProvidersError
from django_ergo.bots.providers import load_providers
from django_ergo.bots.providers import parse_providers
from django_ergo.bots.registry import BotRegistry
from django_ergo.bots.runtime import Bot
from django_ergo.conversation import weekly_budgets
from django_ergo.conversation.engines import fireworks_metered
from django_ergo.conversation.engines.fireworks_metered import FireworksMeteredEngine
from django_ergo.conversation.engines.fireworks_metered import wire_model_id
from django_ergo.conversation.inference_policy import PolicyError
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import InferenceRequest
from django_ergo.conversation.spend_guard import SpendDenied

pytestmark = [pytest.mark.django_db(transaction=True)]

KEY = "fw-metered-sentinel-987654"
MODEL_SLUG = "deepseek-v4p1-flash-1017"
WIRE_MODEL = f"accounts/fireworks/models/{MODEL_SLUG}"
ENDPOINT = "https://api.fireworks.ai/inference/v1/chat/completions"

PROVIDERS_YAML = f"""
default: auto/medium
providers:
  claude:
    type: claude
    transport: cli
    models: [claude-opus-5-5]
  fw:
    type: fireworks_metered
    key_env: FIREWORKS_API_KEY
    config: {{max_tokens: 4096}}
    models:
      - name: {MODEL_SLUG}
        label: DeepSeek v4.1 Flash (Fireworks)
        price:
          input: 0.30
          cached: 0.006
          output: 1.20
tiers:
  medium: [claude/claude-opus-5-5]
pools:
  - name: subscriptions
    label: Subscriptions
    routes: [claude]
    rollover_out: false
  - name: paid-fireworks
    label: Paid Fireworks API
    owner: owner@example.com
    routes: [fw]
    budget_usd: 50
    expires: 2027-12-31
    max_output_tokens: 4096
    rollover_out: false
    allow_auto_entry: false
    tiers:
      cheap: [fw/{MODEL_SLUG}]
      low: [fw/{MODEL_SLUG}]
      medium: [fw/{MODEL_SLUG}]
      xlarge: [fw/{MODEL_SLUG}]
private_pools:
  personal:
    enabled: true
    provider: fireworks
    allowed_bots: [personal]
    default: flash
    daily_usd_cap: 5
    models:
      flash: accounts/fireworks/models/deepseek-v4p1-flash-1017
"""


class FakeFireworks:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.seen_auth: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.seen_auth.append(request.headers.get("Authorization", ""))
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-fw-metered-1",
                "object": "chat.completions",
                "created": 1700000000,
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "pong from ds41"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 500,
                    "total_tokens": 1500,
                    "prompt_tokens_details": {"cached_tokens": 200},
                },
            },
        )


@pytest.fixture
def mock_fw(monkeypatch):
    fake = FakeFireworks()
    monkeypatch.setattr(
        fireworks_metered, "_inner_transport", lambda: httpx.MockTransport(fake.handler)
    )
    monkeypatch.setenv("FIREWORKS_API_KEY", KEY)
    return fake


def test_wire_model_id_expansion():
    assert wire_model_id(MODEL_SLUG) == WIRE_MODEL
    assert wire_model_id(WIRE_MODEL) == WIRE_MODEL


def test_fireworks_metered_config_validation():
    providers = parse_providers(PROVIDERS_YAML)
    fw = providers.providers["fw"]
    assert fw.type == "fireworks_metered"
    assert fw.api_key_env == "FIREWORKS_API_KEY"
    assert fw.metered is True
    assert providers.private_pools["personal"].allowed_bots == frozenset({"personal"})

    # Rejects subscription billing, endpoint overrides, default/tiers placement.
    bad_cases = [
        (
            {
                "providers": {
                    "fw": {
                        "type": "fireworks_metered",
                        "billing": "subscription",
                        "models": [MODEL_SLUG],
                    }
                }
            },
            "billing: metered",
        ),
        (
            {
                "providers": {
                    "fw": {
                        "type": "fireworks_metered",
                        "config": {"base_url": "https://evil.example.com"},
                        "models": [MODEL_SLUG],
                    }
                }
            },
            "can't be configured",
        ),
        (
            {
                "providers": {
                    "fw": {
                        "type": "fireworks_metered",
                        "models": [MODEL_SLUG],
                    }
                },
                "default": f"fw/{MODEL_SLUG}",
            },
            "metered pool",
        ),
        (
            {
                "providers": {
                    "fw": {
                        "type": "fireworks_metered",
                        "models": [MODEL_SLUG],
                    }
                },
                "tiers": {"medium": [f"fw/{MODEL_SLUG}"]},
            },
            "metered pool",
        ),
    ]
    for data, match in bad_cases:
        with pytest.raises(ProvidersError, match=match):
            Providers.from_dict(data)


@pytest.mark.asyncio
async def test_engine_refuses_without_spend_guard_and_blocks_overrides(mock_fw):
    with pytest.raises(PolicyError, match="can't be configured"):
        FireworksMeteredEngine({"model": MODEL_SLUG, "base_url": "https://x.test"})
    with pytest.raises(PolicyError, match="can't be configured"):
        FireworksMeteredEngine({"model": MODEL_SLUG, "api_key": "inline"})
    with pytest.raises(PolicyError, match="FIREWORKS_API_KEY"):
        FireworksMeteredEngine({"model": MODEL_SLUG, "api_key_env": "OTHER_KEY"})

    engine = FireworksMeteredEngine({"model": MODEL_SLUG})
    assert engine.api_key is None
    assert KEY not in repr(engine)
    with pytest.raises(SpendDenied, match="spend guard"):
        await engine.generate("hello")
    assert mock_fw.requests == []


@pytest.mark.asyncio
async def test_metered_fireworks_pool_send_prices_and_redacts(mock_fw, tmp_path):
    user_model = get_user_model()
    owner = await user_model.objects.acreate(
        username="owner@example.com",
        email="owner@example.com",
        is_staff=True,
        is_superuser=True,
    )
    providers_file = tmp_path / "providers.yaml"
    providers_file.write_text(PROVIDERS_YAML)
    providers = load_providers([tmp_path])
    registry = BotRegistry()
    registry.providers = providers
    bot = Bot(BotDefinition.from_dict({"name": "storytime"}))
    registry.add(bot)

    # Map & fund paid-fireworks with a $10/wk weekly cap.
    ident = pools.transport_identity(providers.providers["fw"], MODEL_SLUG)
    await sync_fund(providers, owner, ident)

    session = await ConversationSession.objects.acreate(
        user=owner,
        engine_type="claude",
        transport_type="api",
        metadata={"bot": "storytime", pools.SESSION_POOL_KEY: "paid-fireworks"},
    )
    # Only this chat uses paid-fireworks; bot is not in a private pool.
    assert bot.private_pool is None

    engine = await _build_for_session(bot, session)
    assert isinstance(engine, FireworksMeteredEngine)
    assert engine.spend_guard is not None
    assert engine.spend_guard.pool == "paid-fireworks"
    assert engine.api_key is None

    completion = await engine.generate("ping")
    assert completion.text == "pong from ds41"
    assert len(mock_fw.requests) == 1
    req = mock_fw.requests[0]
    assert str(req.url) == ENDPOINT
    assert json.loads(req.content)["model"] == WIRE_MODEL
    assert mock_fw.seen_auth == [f"Bearer {KEY}"]
    assert req.headers["Authorization"] == "Bearer [redacted]"

    row = await InferenceRequest.objects.afirst()
    assert row is not None
    assert row.provider == "fw"
    assert row.model == MODEL_SLUG
    assert row.provider_family_id == "fireworks"
    assert row.billing_mode == "metered"
    # 800 uncached @ $0.30/M + 200 cached @ $0.006/M + 500 output @ $1.20/M
    # = 0.00024 + 0.0000012 + 0.0006 = $0.0008412
    assert row.cost_usd == Decimal("0.0008412")

    # Historical image_url attachments are replaced with text notes so
    # multi-media rooms (e.g. Telegram) work cleanly under the text-only spend guard.
    resp = await engine.complete(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "check this"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,AAAA"},
                    },
                ],
            }
        ]
    )
    assert (
        "".join(e.text or "" for e in resp.events if e.event_type == "text")
        == "pong from ds41"
    )
    sent_messages = json.loads(mock_fw.requests[-1].content)["messages"]
    assert all(part["type"] == "text" for part in sent_messages[0]["content"])
    assert "image_url attachment omitted" in sent_messages[0]["content"][1]["text"]


async def sync_fund(providers, owner, ident):
    from asgiref.sync import sync_to_async

    def _do():
        now = dt.datetime.now(dt.UTC)
        end = now + dt.timedelta(days=30)
        assert weekly_budgets.family_of(ident) == "fireworks"
        weekly_budgets.assert_mapping(
            actor_id=owner.pk,
            owner_id=owner.pk,
            identity=ident,
            account_label="fw",
            assertion="Fireworks serverless billing account",
        )
        weekly_budgets.set_consent(
            actor_id=owner.pk,
            family_id="fireworks",
            version=0,
            weekly_usd=Decimal("10"),
            enabled=True,
            valid_from=now - dt.timedelta(minutes=1),
            expires_at=end,
            note="Explicit recurring consent for Fireworks",
        )
        config = providers.pools.get("paid-fireworks")
        pools.approve_funding(
            providers,
            "paid-fireworks",
            by_id=owner.pk,
            budget_usd=Decimal("10"),
            expires_at=end,
            valid_from=now - dt.timedelta(minutes=1),
            accounts=pools.funding_accounts(providers, config),
            budget_period=weekly_budgets.WEEKLY,
            version=0,
            note="test fireworks funding",
        )

    await sync_to_async(_do, thread_sensitive=True)()


async def _build_for_session(bot, session):
    from asgiref.sync import sync_to_async

    def _do():
        routed = bot.route(session)
        return bot.make_engine(session, routed)

    return await sync_to_async(_do, thread_sensitive=True)()
