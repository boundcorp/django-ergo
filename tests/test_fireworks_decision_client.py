import json
from decimal import Decimal

import httpx
import pytest

from django_ergo.conversation.inference_policy import PolicyError
from django_ergo.conversation.inference_policy import PrivatePool
from django_ergo.decisions import BinaryQuestion
from django_ergo.decisions import ChoiceQuestion
from django_ergo.decisions import DecisionAudioInput
from django_ergo.decisions import DecisionErrorCode
from django_ergo.decisions import DecisionImageInput
from django_ergo.decisions import DecisionSpec
from django_ergo.decisions import FireworksDecisionClient
from django_ergo.decisions import ScoreQuestion
from django_ergo.decisions import run_decision_call
from django_ergo.decisions.fireworks_client import (
    DEFAULT_FIREWORKS_DECISIONS_MODEL as MODEL,
)

QUESTIONS = {
    "binary": BinaryQuestion("Is it true?"),
    "choice": ChoiceQuestion("Choose", {"a": "A", "b": "B"}),
    "score": ScoreQuestion("Score", ["low", "high"]),
}
ANSWER = {
    "binary": {"answer": True, "confidence": 0.9},
    "choice": {"answer": "a", "confidence": 0.8},
    "score": {"score": 0.5, "confidence": 0.7},
}
POOL = PrivatePool(
    name="personal",
    provider="fireworks",
    enabled=True,
    allowed_bots=frozenset({"personal"}),
    models={"model": MODEL},
    default="model",
)


def make_client(handler, **kwargs):
    transport = httpx.MockTransport(handler)
    return FireworksDecisionClient(
        private_pools={"personal": POOL},
        credential_resolver=lambda: "secret-key",
        transport=transport,
        async_transport=transport,
        **kwargs,
    )


def response(answer=ANSWER):
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": json.dumps(answer)}}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "prompt_tokens_details": {"cached_tokens": 40},
            },
        },
    )


@pytest.mark.django_db(transaction=True)
def test_sync_schema_media_and_usage():
    def handler(request):
        assert (
            str(request.url) == "https://api.fireworks.ai/inference/v1/chat/completions"
        )
        body = json.loads(request.content)
        schema = body["response_format"]["json_schema"]
        assert schema["strict"] is True
        assert schema["schema"]["required"] == list(QUESTIONS)
        assert schema["schema"]["properties"]["choice"]["properties"]["answer"][
            "enum"
        ] == ["a", "b"]
        assert (
            body["messages"][1]["content"][1]["image_url"]["url"]
            == "data:image/png;base64,eA=="
        )
        return response()

    client = make_client(handler)
    result = client.decide(
        [
            __import__(
                "django_ergo.decisions", fromlist=["DecisionTextInput"]
            ).DecisionTextInput("hello"),
            DecisionImageInput(b"x"),
        ],
        QUESTIONS,
    )
    assert result.ok
    assert result["binary"].noul == 1
    assert result["choice"].choice == "a"
    assert result["score"].score == 0.5
    assert result.cost_usd == Decimal("0.00004224")
    assert (
        client.decide([DecisionAudioInput(b"x")], QUESTIONS).error_code
        == DecisionErrorCode.INVALID_INPUT
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_async():
    result = await make_client(lambda _: response()).adecide("hello", QUESTIONS)
    assert result.ok and result["score"].score == 0.5


@pytest.mark.parametrize(
    "bad", ["{", "{}", '{"binary":{"answer":true,"confidence":NaN}}']
)
@pytest.mark.django_db(transaction=True)
def test_malformed(bad):
    result = make_client(
        lambda _: httpx.Response(200, json={"choices": [{"message": {"content": bad}}]})
    ).decide("hello", QUESTIONS)
    assert result.error_code == DecisionErrorCode.MALFORMED_RESPONSE


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, DecisionErrorCode.AUTH_ERROR),
        (403, DecisionErrorCode.AUTH_ERROR),
        (429, DecisionErrorCode.RATE_LIMITED),
        (500, DecisionErrorCode.UPSTREAM_ERROR),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_errors(status, code):
    client = make_client(
        lambda _: httpx.Response(status, json={"error": {"message": "secret-key"}})
    )
    result = client.decide("hello", QUESTIONS)
    assert result.error_code == code
    assert "secret-key" not in result.error_message + repr(client)


def test_policy_before_credentials():
    client = FireworksDecisionClient(
        private_pools={}, credential_resolver=lambda: pytest.fail("credential read")
    )
    with pytest.raises(PolicyError):
        client.decide("hello", QUESTIONS)


def test_private_default_refused():
    spec = DecisionSpec(kind="test", model=MODEL, questions=QUESTIONS, persist=False)
    with pytest.raises(PolicyError):
        run_decision_call(spec, "hello")


@pytest.mark.django_db(transaction=True)
def test_assistant_persistence_cache_and_guard(monkeypatch):
    from dataclasses import replace
    from datetime import timedelta

    from django.contrib.auth import get_user_model
    from django.utils import timezone

    from django_ergo.conversation import weekly_budgets as weekly
    from django_ergo.conversation.models import SpendEnvelope
    from django_ergo.conversation.models import SpendGrant
    from django_ergo.conversation.spend_guard import MeteredGuard
    from django_ergo.conversation.spend_guard import Terms
    from django_ergo.decisions import DecisionAssistant
    from django_ergo.decisions import DecisionCall
    from django_ergo.pricing import exact_price

    monkeypatch.setenv("FIREWORKS_API_KEY", "secret-key")
    calls = []
    transport = httpx.MockTransport(lambda req: (calls.append(req), response())[1])
    client = FireworksDecisionClient(
        private_pools={"personal": replace(POOL, daily_usd_cap=Decimal("1"))},
        transport=transport,
    )
    owner = get_user_model().objects.create_superuser(
        username="fireworks-test", password="none"
    )
    identity = client.get_transport_identity()
    weekly.assert_mapping(
        actor_id=owner.pk,
        owner_id=owner.pk,
        identity=identity,
        account_label="test",
        assertion="test account",
    )
    weekly.set_consent(
        actor_id=owner.pk,
        family_id="fireworks",
        version=0,
        weekly_usd=Decimal("1"),
        enabled=True,
        note="test",
    )
    envelope = SpendEnvelope.objects.create(
        key="fireworks-test",
        pool="personal",
        owner=owner,
        grantee=owner,
        source="config",
    )
    now = timezone.now()
    grant = SpendGrant.objects.create(
        envelope=envelope,
        pool="personal",
        owner=owner,
        grantee=owner,
        routes=[f"fireworks/{MODEL}"],
        budget_usd=Decimal("1"),
        max_output_tokens=1024,
        valid_from=now - timedelta(days=1),
        expires_at=now + timedelta(days=1),
    )
    guard = MeteredGuard(
        pool="personal",
        provider="fireworks",
        model=MODEL,
        grant_id=grant.pk,
        user_id=owner.pk,
        current=Terms.of,
        price=exact_price("fireworks", MODEL),
        transport_identity=identity,
    )
    assistant = DecisionAssistant(
        client=client, kind="test", model=MODEL, questions=QUESTIONS, spend_guard=guard
    )
    result = assistant.run("hello", user=owner)
    assert result.ok, result.error_message
    assert result.cost_usd == Decimal("0.00004224")
    from django_ergo.conversation.inference_ledger import spent_today

    assert spent_today("personal") == result.cost_usd
    assert DecisionCall.objects.get(pk=result.call_id).cost_usd == result.cost_usd
    cached = assistant.run("hello", user=owner)
    assert cached.replayed and len(calls) == 1
    grant.revoked_at = timezone.now()
    grant.save(update_fields=["revoked_at"])
    denied = assistant.run("different", user=owner)
    assert denied.error_code == DecisionErrorCode.SPEND_DENIED
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("choice", {"answer": "z", "confidence": 0.5}),
        ("score", {"score": 2, "confidence": 0.5}),
        ("binary", {"answer": True, "confidence": float("inf")}),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_invalid_answer(field, value):
    answer = {**ANSWER, field: value}
    result = make_client(lambda _: response(answer)).decide("hello", QUESTIONS)
    assert result.error_code == DecisionErrorCode.MALFORMED_RESPONSE


@pytest.mark.parametrize(
    ("pool", "bot", "model"),
    [
        (None, "personal", MODEL),
        (
            PrivatePool(
                name="personal",
                provider="fireworks",
                enabled=False,
                allowed_bots=frozenset({"personal"}),
                models={"m": MODEL},
            ),
            "personal",
            MODEL,
        ),
        (POOL, "stranger", MODEL),
        (POOL, "personal", "accounts/fireworks/models/unknown"),
    ],
)
def test_private_policy(pool, bot, model):
    client = FireworksDecisionClient(
        private_pools={"personal": pool},
        bot_name=bot,
        credential_resolver=lambda: pytest.fail("must not read key"),
    )
    with pytest.raises(PolicyError):
        client.decide("hello", QUESTIONS, model=model)


@pytest.mark.django_db(transaction=True)
def test_missing_credentials_and_transport_errors(monkeypatch):
    monkeypatch.delenv("FIREWORKS_API_KEY", raising=False)
    client = FireworksDecisionClient(
        private_pools={"personal": POOL},
        transport=httpx.MockTransport(lambda _: pytest.fail("must not send")),
    )
    assert (
        client.decide("hello", QUESTIONS).error_code
        == DecisionErrorCode.MISSING_CREDENTIALS
    )
    for exc, code in [
        (httpx.ReadTimeout("secret-key"), DecisionErrorCode.TIMEOUT),
        (httpx.ConnectError("secret-key"), DecisionErrorCode.TRANSPORT_ERROR),
    ]:

        def fail(_, error=exc):
            raise error

        result = make_client(fail).decide("hello", QUESTIONS)
        assert result.error_code == code and "secret-key" not in result.error_message


@pytest.mark.django_db(transaction=True)
def test_zero_cash_denies_and_audits():
    from django_ergo.assistants import zero_cash_mode
    from django_ergo.decisions import DecisionCall

    client = make_client(lambda _: pytest.fail("must not send"))
    spec = DecisionSpec(kind="test", model=MODEL, questions=QUESTIONS)
    with zero_cash_mode():
        result = run_decision_call(spec, "hello", client=client)
    assert result.error_code == DecisionErrorCode.SPEND_DENIED
    assert DecisionCall.objects.get(pk=result.call_id).error_code == "spend_denied"


def test_public_cost_estimator():
    from django_ergo.decisions import estimate_decision_cost

    assert estimate_decision_cost(
        MODEL, 100, cached_input_tokens=40, output_tokens=20
    ) == Decimal("0.00004224")


def test_assistant_uses_supplied_client_model():
    from django_ergo.decisions import DecisionAssistant

    client = make_client(lambda _: response())
    assistant = DecisionAssistant(
        client=client, kind="test", questions=QUESTIONS, persist=False
    )
    assert assistant.spec.model == MODEL


@pytest.mark.django_db(transaction=True)
def test_capped_direct_and_assistant_settle_and_share_cap():
    from dataclasses import replace

    from django_ergo.conversation.inference_ledger import spent_today
    from django_ergo.conversation.inference_policy import SpendCapError
    from django_ergo.conversation.models import InferenceRequest
    from django_ergo.decisions import DecisionAssistant

    capped = replace(POOL, daily_usd_cap=Decimal("0.01"))
    calls = []
    client = FireworksDecisionClient(
        private_pools={"personal": capped},
        credential_resolver=lambda: "secret-key",
        transport=httpx.MockTransport(lambda req: (calls.append(req), response())[1]),
    )
    assert client.decide("hello", QUESTIONS).ok
    row = InferenceRequest.objects.get()
    assert row.pool == "personal" and row.cached_tokens == 40
    assert row.cost_usd == Decimal("0.00004224")
    assistant = DecisionAssistant(
        client=client, kind="test", model=MODEL, questions=QUESTIONS, persist=True
    )
    result = assistant.run("another")
    assert result.ok, result.error_message
    assert InferenceRequest.objects.count() == 2
    assert spent_today("personal") == Decimal("0.00008448")
    client._private_pools = {
        "personal": replace(capped, daily_usd_cap=Decimal("0.00008448"))
    }
    with pytest.raises(SpendCapError):
        client.decide("more", QUESTIONS)
    denied = assistant.run("more")
    assert denied.error_code == DecisionErrorCode.SPEND_DENIED
    assert len(calls) == 2


@pytest.mark.django_db(transaction=True)
def test_capped_missing_key_and_transport_settlement():
    from dataclasses import replace

    from django_ergo.conversation.models import InferenceOutcome
    from django_ergo.conversation.models import InferenceRequest
    from django_ergo.decisions import DecisionAssistant

    capped = replace(POOL, daily_usd_cap=Decimal("1"))
    client = FireworksDecisionClient(
        private_pools={"personal": capped}, credential_resolver=lambda: ""
    )
    assistant = DecisionAssistant(
        client=client, kind="test", model=MODEL, questions=QUESTIONS
    )
    assert assistant.run("hello").error_code == DecisionErrorCode.MISSING_CREDENTIALS
    row = InferenceRequest.objects.get()
    assert row.outcome == InferenceOutcome.NOT_SENT and row.cost_usd == 0
    client._credential_resolver = lambda: "secret-key"

    def fail(_):
        msg = "timeout"
        raise httpx.ReadTimeout(msg)

    client._transport = httpx.MockTransport(fail)
    assert client.decide("hello", QUESTIONS).error_code == DecisionErrorCode.TIMEOUT
    row = InferenceRequest.objects.order_by("created_at").last()
    assert row.outcome == InferenceOutcome.ERROR and row.cost_status == "unknown"
    assert row.reserved_usd > 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_capped_async_direct():
    from dataclasses import replace

    from asgiref.sync import sync_to_async

    from django_ergo.conversation.models import InferenceRequest

    capped = replace(POOL, daily_usd_cap=Decimal("1"))
    client = FireworksDecisionClient(
        private_pools={"personal": capped},
        credential_resolver=lambda: "key",
        async_transport=httpx.MockTransport(lambda _: response()),
    )
    assert (await client.adecide("hello", QUESTIONS)).ok
    row = await sync_to_async(InferenceRequest.objects.get)()
    assert row.cost_usd == Decimal("0.00004224") and row.cached_tokens == 40


def test_private_pool_discovery(settings, tmp_path, monkeypatch):
    from django_ergo.bots.registry import _resolve_private_pools
    from django_ergo.decisions import fireworks_client

    monkeypatch.setattr(
        fireworks_client, "_private_pools_resolver", _resolve_private_pools
    )
    (tmp_path / "providers.yaml").write_text(
        f"""private_pools:
  personal:
    enabled: true
    provider: fireworks
    allowed_bots: [personal]
    default: flash
    daily_usd_cap: 5
    models:
      flash: {MODEL}
"""
    )
    settings.ERGO_BOTS_DIRS = [tmp_path]
    settings.DJANGO_ERGO = {}
    client = FireworksDecisionClient()
    assert client._authorize(MODEL).pool.daily_usd_cap == Decimal("5")


def test_fake_fireworks_assistant():
    from django_ergo.decisions import DecisionAssistant
    from django_ergo.decisions import FakeDecisionClient
    from django_ergo.decisions.types import BinaryAnswer

    fake = FakeDecisionClient(answers={"binary": BinaryAnswer(noul=1)})
    assistant = DecisionAssistant(
        client=fake,
        kind="test",
        model=MODEL,
        questions={"binary": QUESTIONS["binary"]},
        persist=False,
    )
    assert assistant.run("hello").ok
    assert len(fake.calls) == 1


def test_immutable_mapping_defaults():
    from django_ergo.assistants import Assistant
    from django_ergo.decisions import DecisionAssistant
    from django_ergo.decisions.message_tagger import MessageTagPrediction

    assert dict(MessageTagPrediction().confidences) == {}
    assert dict(DecisionAssistant.metadata) == {}
    assert dict(DecisionAssistant.questions) == {}
    assert dict(Assistant(kind="test").metadata) == {}


def test_resolver_fails_closed_and_authorizes(settings, monkeypatch):
    from django_ergo.decisions import fireworks_client

    settings.DJANGO_ERGO = {}
    monkeypatch.setattr(fireworks_client, "_private_pools_resolver", None)
    client = FireworksDecisionClient()
    with pytest.raises(PolicyError):
        client._authorize(MODEL)
    fireworks_client.set_private_pools_resolver(lambda: {"personal": POOL})
    assert client._authorize(MODEL).pool == POOL
    fireworks_client.set_private_pools_resolver(lambda: {"personal": object()})
    with pytest.raises(PolicyError):
        client._authorize(MODEL)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("asynchronous", [False, True])
def test_uncapped_direct_records_and_reconciles(settings, monkeypatch, asynchronous):
    from asgiref.sync import async_to_sync

    from django_ergo.conversation import inference_ledger
    from django_ergo.conversation.models import InferenceOutcome
    from django_ergo.conversation.models import InferenceRequest

    settings.DJANGO_ERGO = {"INFERENCE_COST_LEDGER_ENABLED": True}
    reconciled = []
    original = inference_ledger.reconcile_cost_ledger

    def reconcile(pk):
        reconciled.append(pk)
        return original(pk)

    monkeypatch.setattr(inference_ledger, "reconcile_cost_ledger", reconcile)
    client = make_client(lambda _: response())
    assert POOL.daily_usd_cap is None
    result = (async_to_sync(client.adecide) if asynchronous else client.decide)(
        "hello", QUESTIONS
    )
    assert result.ok
    row = InferenceRequest.objects.get()
    assert row.outcome == InferenceOutcome.OK
    assert row.cost_status == "priced"
    assert row.cost_usd == Decimal("0.00004224")
    assert (row.prompt_tokens, row.cached_tokens, row.output_tokens) == (100, 40, 20)
    assert row.finished_at is not None
    assert row.cost_ledger_state == "recorded"
    assert reconciled == [row.pk, row.pk]
    from django_ergo.costs.models import CostObservation

    estimate = CostObservation.objects.get(kind="estimate")
    assert estimate.amount == Decimal("0.00004224")
    assert estimate.operation.owner_id is None
