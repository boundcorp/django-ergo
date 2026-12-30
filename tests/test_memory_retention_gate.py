"""Tests for MemoryRetentionGateDecision and HindsightMemoryPlugin gating."""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings

from django_ergo import signals
from django_ergo.assistants.spend import SpendDeniedError
from django_ergo.decisions import RETENTION_DURABLE
from django_ergo.decisions import RETENTION_NOISE
from django_ergo.decisions import ChoiceAnswer
from django_ergo.decisions import DecisionErrorCode
from django_ergo.decisions import FakeDecisionClient
from django_ergo.decisions import MemoryRetentionGateDecision
from django_ergo.decisions import aclassify_turn_retention
from django_ergo.decisions import aclassify_turns_batch
from django_ergo.decisions import classify_turn_retention
from django_ergo.decisions import classify_turns_batch
from django_ergo.plugins import hindsight_memory as memory

User = get_user_model()


def _plugin(config=None):
    bot = SimpleNamespace(name="helper")
    instance = memory.HindsightMemoryPlugin(bot, config or {})
    instance.on_load()
    return instance


def _session():
    return SimpleNamespace(id="chat-1", user_id="alice", parent_id="root")


def _turn_result(text="Done.", metadata=None):
    call = SimpleNamespace(pk="t1", metadata=metadata or {}, error="")
    return SimpleNamespace(text=text, error="", needs_approval=False, call=call)


@pytest.fixture
def memory_events():
    seen = []

    def receiver(sender, **kwargs):
        seen.append(kwargs)

    signals.memory_event.connect(receiver, weak=False)
    yield seen
    signals.memory_event.disconnect(receiver)


def test_classify_turn_retention_durable_and_noise():
    durable_client = FakeDecisionClient(
        answers={
            "retention": ChoiceAnswer(
                choice=RETENTION_DURABLE,
                probabilities={RETENTION_DURABLE: 0.94, RETENTION_NOISE: 0.06},
                confidence=0.94,
            )
        }
    )
    res_durable = classify_turn_retention(
        "User: Always run ruff before pushing.",
        client=durable_client,
        persist=False,
    )
    assert res_durable.retain is True
    assert res_durable.choice == RETENTION_DURABLE
    assert res_durable.used_fallback is False
    assert res_durable.confidence == pytest.approx(0.94)

    noise_client = FakeDecisionClient(
        answers={
            "retention": ChoiceAnswer(
                choice=RETENTION_NOISE,
                probabilities={RETENTION_DURABLE: 0.08, RETENTION_NOISE: 0.92},
                confidence=0.92,
            )
        }
    )
    res_noise = classify_turn_retention(
        "User: Check CI status\nAssistant: CI is still running, checking again in 2m.",
        client=noise_client,
        persist=False,
    )
    assert res_noise.retain is False
    assert res_noise.choice == RETENTION_NOISE
    assert res_noise.used_fallback is False
    assert res_noise.confidence == pytest.approx(0.92)


def test_classify_turn_retention_replay_cache_avoids_second_call():
    cache: dict[str, dict] = {}
    client = FakeDecisionClient(
        answers={
            "retention": ChoiceAnswer(
                choice=RETENTION_NOISE,
                probabilities={RETENTION_DURABLE: 0.05, RETENTION_NOISE: 0.95},
                confidence=0.95,
            )
        }
    )
    first = classify_turn_retention(
        "User: Poll worker\nAssistant: Still running.",
        client=client,
        persist=False,
        replay_cache=cache,
    )
    second = classify_turn_retention(
        "User: Poll worker\nAssistant: Still running.",
        client=client,
        persist=False,
        replay_cache=cache,
    )
    assert first.retain is False
    assert second.retain is False
    assert first.replayed is False
    assert second.replayed is True
    assert len(client.calls) == 1


@pytest.mark.parametrize(
    ("error_code", "expected_reason"),
    [
        (DecisionErrorCode.TIMEOUT, "timeout"),
        (DecisionErrorCode.RATE_LIMITED, "rate_limited"),
        (DecisionErrorCode.UPSTREAM_ERROR, "upstream_error"),
        (DecisionErrorCode.SPEND_DENIED, "spend_denied"),
    ],
)
def test_classify_turn_retention_fail_safe_on_provider_errors(
    error_code, expected_reason
):
    client = FakeDecisionClient(error_code=error_code, error_message="boom")
    res = classify_turn_retention(
        "User: Status?",
        client=client,
        persist=False,
    )
    assert res.retain is True
    assert res.used_fallback is True
    assert res.fallback_reason == expected_reason


def test_classify_turn_retention_fail_safe_on_missing_key_low_conf_and_spend_hook(
    monkeypatch,
):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with override_settings(DJANGO_ERGO={}):
        missing = classify_turn_retention("User: hello", persist=False)
    assert missing.retain is True
    assert missing.used_fallback is True
    assert missing.fallback_reason == "missing_credentials"

    low_conf_client = FakeDecisionClient(
        answers={
            "retention": ChoiceAnswer(
                choice=RETENTION_NOISE,
                probabilities={RETENTION_DURABLE: 0.45, RETENTION_NOISE: 0.55},
                confidence=0.55,
            )
        }
    )
    low_conf = classify_turn_retention(
        "User: Maybe check CI?",
        client=low_conf_client,
        confidence_threshold=0.7,
        persist=False,
    )
    assert low_conf.retain is True
    assert low_conf.used_fallback is True
    assert low_conf.fallback_reason == "low_confidence"

    class DenyHook:
        def before_call(self, ctx):
            msg = "spend denied"
            raise SpendDeniedError(msg)

        def after_call(self, ctx, result):
            pass

        def on_error(self, ctx, error):
            pass

    assistant = MemoryRetentionGateDecision(persist=False, spend_hook=DenyHook())
    denied = classify_turn_retention(
        "User: Status?",
        assistant=assistant,
        client=FakeDecisionClient(),
    )
    assert denied.retain is True
    assert denied.used_fallback is True
    assert denied.fallback_reason == "spend_denied"


def test_classify_turns_batch_chunking_replay_and_async():
    cache: dict[str, dict] = {}

    def handler(input_data, questions, model):
        out = {}
        for key in questions:
            # Odd turns are noise, even turns are durable
            idx = int(key.split("_", 1)[1])
            choice = RETENTION_NOISE if idx % 2 else RETENTION_DURABLE
            out[key] = ChoiceAnswer(
                choice=choice,
                probabilities={
                    RETENTION_DURABLE: 0.9 if choice == RETENTION_DURABLE else 0.1,
                    RETENTION_NOISE: 0.9 if choice == RETENTION_NOISE else 0.1,
                },
                confidence=0.9,
            )
        return out

    client = FakeDecisionClient(handler=handler)
    turns = [
        "Use postgres for tests",
        "Checking CI run #12",
        "",
        "Checking worker status",
        "Deploy to staging on Friday",
    ]
    results = classify_turns_batch(
        turns,
        client=client,
        batch_size=2,
        persist=False,
        replay_cache=cache,
    )
    assert [r.retain for r in results] == [True, False, True, False, True]
    assert results[2].fallback_reason == "empty"
    assert len(client.calls) == 2

    replayed = classify_turns_batch(
        turns,
        client=client,
        batch_size=2,
        persist=False,
        replay_cache=cache,
    )
    assert [r.retain for r in replayed] == [True, False, True, False, True]
    assert replayed[0].replayed is True
    assert len(client.calls) == 2

    async_results = asyncio.run(
        aclassify_turns_batch(
            turns,
            client=client,
            batch_size=2,
            persist=False,
            replay_cache=cache,
        )
    )
    assert [r.retain for r in async_results] == [True, False, True, False, True]
    assert len(client.calls) == 2


@override_settings(
    HINDSIGHT_URL="http://hindsight.test:8888", HINDSIGHT_API_KEY="test-key"
)
def test_hindsight_plugin_after_turn_suppresses_noise_and_replays(
    monkeypatch, memory_events
):
    queued = []
    monkeypatch.setattr(
        memory._pool, "submit", lambda fn, *args: queued.append((fn, args))
    )
    client = FakeDecisionClient(
        answers={
            "retention": ChoiceAnswer(
                choice=RETENTION_NOISE,
                probabilities={RETENTION_DURABLE: 0.05, RETENTION_NOISE: 0.95},
                confidence=0.95,
            )
        }
    )
    p = _plugin(
        {
            "retention_gate_client": client,
            "retention_gate_persist": False,
        }
    )
    assert p.retention_gate is True

    asyncio.run(
        p.after_turn(
            _session(),
            "Check worker status",
            _turn_result("Worker is polling again."),
        )
    )
    assert queued == []
    assert (
        memory_events[-1]["event"],
        memory_events[-1]["outcome"],
        memory_events[-1]["reason"],
    ) == (
        "retain",
        "skipped",
        "ephemeral_ops_noise",
    )
    assert len(client.calls) == 1

    # Identical turn hits plugin replay cache without calling client again.
    asyncio.run(
        p.after_turn(
            _session(),
            "Check worker status",
            _turn_result("Worker is polling again."),
        )
    )
    assert queued == []
    assert len(client.calls) == 1


@override_settings(
    HINDSIGHT_URL="http://hindsight.test:8888", HINDSIGHT_API_KEY="test-key"
)
def test_hindsight_plugin_explicit_decision_and_opt_out_and_fallback(
    monkeypatch, memory_events
):
    queued = []
    monkeypatch.setattr(
        memory._pool, "submit", lambda fn, *args: queued.append((fn, args))
    )
    noise_client = FakeDecisionClient(
        answers={
            "retention": ChoiceAnswer(
                choice=RETENTION_NOISE,
                probabilities={RETENTION_DURABLE: 0.05, RETENTION_NOISE: 0.95},
                confidence=0.95,
            )
        }
    )

    # 1. Explicit retention directive in user message is never dropped.
    p_default = _plugin(
        {"retention_gate_client": noise_client, "retention_gate_persist": False}
    )
    asyncio.run(
        p_default.after_turn(
            _session(),
            "Please remember to keep CI polling quiet.",
            _turn_result("Understood, I will keep polling quiet."),
        )
    )
    assert len(queued) == 1
    assert len(noise_client.calls) == 0

    # 2. retention_gate=False opt-out skips the gate entirely.
    p_opt_out = _plugin(
        {
            "retention_gate": False,
            "retention_gate_client": noise_client,
            "retention_gate_persist": False,
        }
    )
    asyncio.run(
        p_opt_out.after_turn(
            _session(),
            "Check CI status",
            _turn_result("Still running."),
        )
    )
    assert len(queued) == 2
    assert len(noise_client.calls) == 0

    # 3. Provider error falls back safely to retaining.
    err_client = FakeDecisionClient(error_code=DecisionErrorCode.TIMEOUT)
    p_err = _plugin(
        {"retention_gate_client": err_client, "retention_gate_persist": False}
    )
    asyncio.run(
        p_err.after_turn(
            _session(),
            "Check CI status",
            _turn_result("Still running."),
        )
    )
    assert len(queued) == 3

    # 4. Unconfigured Decisions API key falls back safely to retaining.
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with override_settings(DJANGO_ERGO={}):
        p_unconfigured = _plugin({"retention_gate_persist": False})
        asyncio.run(
            p_unconfigured.after_turn(
                _session(),
                "Check CI status",
                _turn_result("Still running."),
            )
        )
    assert len(queued) == 4


@pytest.mark.django_db(transaction=True)
@override_settings(
    HINDSIGHT_URL="http://hindsight.test:8888", HINDSIGHT_API_KEY="test-key"
)
async def test_aclassify_turn_retention_with_db_persistence():
    user = await User.objects.acreate_user(username="retention-db-user")
    client = FakeDecisionClient(
        answers={
            "retention": ChoiceAnswer(
                choice=RETENTION_DURABLE,
                probabilities={RETENTION_DURABLE: 0.9, RETENTION_NOISE: 0.1},
                confidence=0.9,
            )
        }
    )
    res = await aclassify_turn_retention(
        "User: Use uv for local venvs.",
        client=client,
        user=user,
        persist=True,
    )
    assert res.retain is True
    assert res.decision_result is not None
    assert res.decision_result.call_id is not None


@override_settings(
    HINDSIGHT_URL="http://hindsight.test:8888", HINDSIGHT_API_KEY="test-key"
)
def test_hindsight_plugin_privacy_skips_before_retention_gate(
    monkeypatch, memory_events
):
    from django_ergo.bots import pools

    queued = []
    monkeypatch.setattr(
        memory._pool, "submit", lambda fn, *args: queued.append((fn, args))
    )
    client = FakeDecisionClient(
        answers={
            "retention": ChoiceAnswer(
                choice=RETENTION_NOISE,
                probabilities={RETENTION_DURABLE: 0.05, RETENTION_NOISE: 0.95},
                confidence=0.95,
            )
        }
    )
    p = _plugin({"retention_gate_client": client, "retention_gate_persist": False})
    with pools.origin_scope(["private_policy"]):
        asyncio.run(
            p.after_turn(
                _session(),
                "Secret operational note",
                _turn_result("Noted."),
            )
        )
    assert queued == []
    assert len(client.calls) == 0
    assert (
        memory_events[-1]["event"],
        memory_events[-1]["outcome"],
        memory_events[-1]["reason"],
    ) == ("retain", "skipped", "privacy")


def test_approved_private_bank_bypasses_decisions(monkeypatch, settings):
    from django_ergo.bots import pools
    from tests.test_model_pools import registry_of
    from tests.test_model_pools_acceptance import MEMORY_POLICY

    settings.HINDSIGHT_URL = "http://hindsight.test:8888"
    _, bots = registry_of(MEMORY_POLICY)
    client = FakeDecisionClient()
    plugin = memory.HindsightMemoryPlugin(
        bots["devbox"],
        {
            "bank": "personal-memory",
            "retention_gate_client": client,
            "retention_gate_persist": False,
        },
    )
    plugin.on_load()
    queued = []
    monkeypatch.setattr(memory._pool, "submit", lambda *args: queued.append(args))
    with pools.origin_scope(["personal"]):
        asyncio.run(plugin.after_turn(_session(), "Private turn", _turn_result()))
    assert not client.calls
    assert len(queued) == 1
    assert queued[0][1] == "personal-memory"


@pytest.mark.parametrize("bad_threshold", [float("nan"), float("inf"), float("-inf")])
def test_retention_gate_rejects_non_finite_thresholds(bad_threshold):
    client = FakeDecisionClient()
    with pytest.raises(ValueError, match="confidence_threshold"):
        classify_turn_retention(
            "User: Check CI", client=client, confidence_threshold=bad_threshold
        )
    with pytest.raises(ValueError, match="confidence_threshold"):
        asyncio.run(
            aclassify_turn_retention(
                "User: Check CI", client=client, confidence_threshold=bad_threshold
            )
        )
    with pytest.raises(ValueError, match="confidence_threshold"):
        classify_turns_batch(
            ["User: Check CI"], client=client, confidence_threshold=bad_threshold
        )
    with pytest.raises(ValueError, match="confidence_threshold"):
        asyncio.run(
            aclassify_turns_batch(
                ["User: Check CI"], client=client, confidence_threshold=bad_threshold
            )
        )


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_retention_gate_fails_safe_on_non_finite_answer_confidence(bad_value):
    client_conf = FakeDecisionClient(
        answers={
            "retention": ChoiceAnswer(
                choice=RETENTION_NOISE,
                probabilities={RETENTION_DURABLE: 0.1, RETENTION_NOISE: 0.9},
                confidence=bad_value,
            )
        }
    )
    res_conf = classify_turn_retention(
        "User: Poll worker",
        client=client_conf,
        confidence_threshold=0.0,
        persist=False,
    )
    assert res_conf.retain is True
    assert res_conf.used_fallback is True
    assert res_conf.fallback_reason == "invalid_confidence"
    assert res_conf.confidence == 0.0
    assert math.isfinite(res_conf.confidence)

    client_prob = FakeDecisionClient(
        answers={
            "retention": ChoiceAnswer(
                choice=RETENTION_NOISE,
                probabilities={RETENTION_DURABLE: 0.1, RETENTION_NOISE: bad_value},
                confidence=None,
            )
        }
    )
    res_prob = classify_turn_retention(
        "User: Poll worker",
        client=client_prob,
        confidence_threshold=0.0,
        persist=False,
    )
    assert res_prob.retain is True
    assert res_prob.used_fallback is True
    assert res_prob.fallback_reason == "invalid_confidence"
    assert res_prob.confidence == 0.0
    assert all(math.isfinite(v) for v in (res_prob.probabilities or {}).values())

    batch_res = classify_turns_batch(
        ["User: Poll worker"],
        client=FakeDecisionClient(
            handler=lambda input_data, questions, model: {
                key: ChoiceAnswer(
                    choice=RETENTION_NOISE,
                    probabilities={RETENTION_NOISE: bad_value},
                    confidence=bad_value,
                )
                for key in questions
            }
        ),
        confidence_threshold=0.0,
        persist=False,
    )
    assert len(batch_res) == 1
    assert batch_res[0].retain is True
    assert batch_res[0].used_fallback is True
    assert batch_res[0].confidence == 0.0
