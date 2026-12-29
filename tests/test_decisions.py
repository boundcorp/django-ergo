"""Comprehensive offline ($0) tests for django_ergo.decisions."""

from __future__ import annotations

import base64
import json
from decimal import Decimal

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings

from django_ergo.assistants import DecisionAssistant
from django_ergo.assistants import SpendContext
from django_ergo.assistants import SpendDeniedError
from django_ergo.decisions import DECISIONS_API_URL
from django_ergo.decisions import DEFAULT_DECISIONS_MODEL
from django_ergo.decisions import MAX_AUDIO_BYTES
from django_ergo.decisions import MAX_CHOICE_OPTION_CHARS
from django_ergo.decisions import MAX_IMAGE_BYTES
from django_ergo.decisions import MAX_QUESTIONS_PER_REQUEST
from django_ergo.decisions import MAX_TOTAL_IMAGE_BYTES
from django_ergo.decisions import MAX_VIDEO_BYTES
from django_ergo.decisions import BinaryAnswer
from django_ergo.decisions import BinaryQuestion
from django_ergo.decisions import ChoiceAnswer
from django_ergo.decisions import ChoiceQuestion
from django_ergo.decisions import DecisionAudioInput
from django_ergo.decisions import DecisionCall
from django_ergo.decisions import DecisionErrorCode
from django_ergo.decisions import DecisionImageInput
from django_ergo.decisions import DecisionSpec
from django_ergo.decisions import DecisionTextInput
from django_ergo.decisions import DecisionVideoInput
from django_ergo.decisions import FakeDecisionClient
from django_ergo.decisions import GeminiDecision2Client
from django_ergo.decisions import NoulAnswer
from django_ergo.decisions import NoulQuestion
from django_ergo.decisions import ScoreAnswer
from django_ergo.decisions import ScoreQuestion
from django_ergo.decisions import StubDecisionClient
from django_ergo.decisions import arun_decision_call
from django_ergo.decisions import compute_rubric_hash
from django_ergo.decisions import resolve_decisions_api_key
from django_ergo.decisions import run_decision_call
from django_ergo.decisions import validate_decisions_endpoint
from django_ergo.decisions.types import serialize_decision_input
from django_ergo.pricing import price_for

User = get_user_model()


# ---------------------------------------------------------------------------
# Questions, Answers, Multimodal Inputs, Rubric Hashing, Pricing
# ---------------------------------------------------------------------------


def test_pricing_table_includes_gemini_decision_2():
    price = price_for("gemini-decision-2")
    assert price is not None
    assert price.input == pytest.approx(0.10)
    assert price.output == pytest.approx(0.0)


def test_question_primitives_wire_format_and_aliases():
    assert NoulQuestion is BinaryQuestion
    assert NoulAnswer is BinaryAnswer
    assert StubDecisionClient is FakeDecisionClient

    q_bin = BinaryQuestion("Is this helpful?")
    assert q_bin.to_wire() == {"type": "noul", "instructions": "Is this helpful?"}

    q_bin_crit = BinaryQuestion(
        "Is this actionable?",
        true_description="Concrete task",
        false_description="FYI only",
    )
    assert q_bin_crit.to_wire() == {
        "type": "noul",
        "instructions": "Is this actionable?",
        "criteria": {
            "true_description": "Concrete task",
            "false_description": "FYI only",
        },
    }

    q_score = ScoreQuestion("Rate clarity", ["Poor", "Fair", "Excellent"])
    assert q_score.to_wire() == {
        "type": "score",
        "instructions": "Rate clarity",
        "criteria": ["Poor", "Fair", "Excellent"],
    }

    q_choice = ChoiceQuestion(
        "Pick category",
        {"bug": "A software defect", "feature": "A new capability"},
    )
    assert q_choice.to_wire() == {
        "type": "choice",
        "instructions": "Pick category",
        "criteria": {"bug": "A software defect", "feature": "A new capability"},
    }


def test_question_validation_edge_cases():
    with pytest.raises(ValueError, match="non-empty"):
        BinaryQuestion("   ")

    with pytest.raises(ValueError, match="valid UTF-8"):
        BinaryQuestion("\ud800")

    with pytest.raises(ValueError, match="between 2 and 255"):
        ScoreQuestion("Rate", ["Only one"])

    with pytest.raises(ValueError, match="between 2 and 255"):
        ScoreQuestion("Rate", ["x"] * 256)

    with pytest.raises(TypeError, match="sequence of strings"):
        ScoreQuestion("Rate", "ab")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="between 2 and 255"):
        ChoiceQuestion("Pick", {"only_one": "desc"})

    with pytest.raises(ValueError, match="leading or trailing whitespace"):
        ChoiceQuestion("Pick", {" padded": "a", "ok": "b"})

    with pytest.raises(ValueError, match="control characters"):
        ChoiceQuestion("Pick", {"bad\nkey": "a", "ok": "b"})

    with pytest.raises(ValueError, match="exceeds"):
        ChoiceQuestion("Pick", {"a" * (MAX_CHOICE_OPTION_CHARS + 1): "a", "ok": "b"})

    # 128 4-byte emoji = 512 UTF-8 bytes (allowed); 129 exceeds char limit,
    # and we also test invalid question keys / empty / > 1000.
    with pytest.raises(ValueError, match="non-empty mapping"):
        compute_rubric_hash({})

    with pytest.raises(ValueError, match="Invalid question key"):
        compute_rubric_hash({"bad key!": BinaryQuestion("Check?")})

    too_many = {
        f"q_{i}": BinaryQuestion("Ok?") for i in range(MAX_QUESTIONS_PER_REQUEST + 1)
    }
    with pytest.raises(ValueError, match="exceeds the maximum"):
        compute_rubric_hash(too_many)


def test_answer_primitives_and_score_properties():
    b = BinaryAnswer(noul=0.87, confidence=0.87)
    assert b.type == "noul"
    assert b.probability == pytest.approx(0.87)
    assert b.to_dict() == {"type": "noul", "noul": 0.87, "confidence": 0.87}

    c = ChoiceAnswer(
        choice="bug",
        probabilities={"bug": 0.9, "feature": 0.1},
        confidence=0.9,
    )
    assert c.type == "choice"
    assert c.choice == "bug"
    assert c.to_dict()["probabilities"]["bug"] == pytest.approx(0.9)

    s = ScoreAnswer(
        score=2.5,
        probabilities={"0": 0.05, "1": 0.10, "2": 0.25, "3": 0.50, "4": 0.10},
        level_count=5,
        legend={"0": "L0", "1": "L1", "2": "L2", "3": "L3", "4": "L4"},
        confidence=0.72,
    )
    assert s.normalized_score == pytest.approx(2.5 / 4.0)
    assert s.top_level_index == 3
    assert s.one_based_score == pytest.approx(3.5)
    assert s.one_based_level == 4


def test_multimodal_inputs_serialization_and_validation():
    raw_png = b"\x89PNG\r\n\x1a\nfake"
    b64_png = base64.b64encode(raw_png).decode("ascii")

    text_block = DecisionTextInput("Caption text")
    assert text_block.to_wire_blocks() == [{"type": "text", "text": "Caption text"}]

    img_bytes = DecisionImageInput(
        raw_png, mime_type="IMAGE/PNG", resolution="high", label="Frame 1"
    )
    assert img_bytes.to_wire_blocks() == [
        {"type": "text", "text": "Frame 1"},
        {
            "type": "image",
            "data": b64_png,
            "mime_type": "image/png",
            "resolution": "high",
        },
    ]

    img_b64 = DecisionImageInput(b64_png, mime_type="image/webp", resolution="low")
    assert img_b64.byte_size == len(raw_png)

    video = DecisionVideoInput(
        b"\x00\x00\x00\x18ftyp", mime_type="video/mp4", label="Clip"
    )
    assert video.to_wire_blocks()[0] == {"type": "text", "text": "Clip"}
    assert video.to_wire_blocks()[1]["type"] == "video"

    audio = DecisionAudioInput(b"RIFF....WAVE", mime_type="audio/wav", label="Voice")
    assert audio.to_wire_blocks()[0] == {"type": "text", "text": "Voice"}
    assert audio.to_wire_blocks()[1]["type"] == "audio"

    serialized = serialize_decision_input([text_block, img_bytes, video, audio])
    assert [b["type"] for b in serialized] == [
        "text",
        "text",
        "image",
        "text",
        "video",
        "text",
        "audio",
    ]
    assert serialize_decision_input("Plain text") == [
        {"type": "text", "text": "Plain text"}
    ]

    # Validation failures
    with pytest.raises(ValueError, match="non-empty"):
        DecisionTextInput("  ")
    with pytest.raises(ValueError, match="valid base64"):
        DecisionImageInput("not-valid-base64!!!")
    with pytest.raises(ValueError, match="Unsupported"):
        DecisionImageInput(raw_png, mime_type="application/pdf")
    with pytest.raises(ValueError, match="resolution"):
        DecisionImageInput(raw_png, resolution="gigantic")
    with pytest.raises(ValueError, match="Unsupported"):
        DecisionVideoInput(b"abc", mime_type="video/avi")
    with pytest.raises(ValueError, match="Unsupported"):
        DecisionAudioInput(b"abc", mime_type="audio/aac")
    with pytest.raises(ValueError, match="maximum size"):
        DecisionImageInput(b"x" * (MAX_IMAGE_BYTES + 1))
    with pytest.raises(ValueError, match="maximum size"):
        DecisionVideoInput(b"x" * (MAX_VIDEO_BYTES + 1))
    with pytest.raises(ValueError, match="maximum size"):
        DecisionAudioInput(b"x" * (MAX_AUDIO_BYTES + 1))
    half_plus = b"x" * (MAX_TOTAL_IMAGE_BYTES // 2 + 1)
    pair = [DecisionImageInput(half_plus), DecisionImageInput(half_plus)]
    with pytest.raises(ValueError, match="Total image payload"):
        serialize_decision_input(pair)
    with pytest.raises(ValueError, match="non-empty"):
        serialize_decision_input([])


def test_compute_rubric_hash_determinism_and_sensitivity():
    q1 = {
        "b": BinaryQuestion("Question B"),
        "a": ChoiceQuestion("Question A", {"y": "Yes", "x": "No"}),
    }
    q2 = {
        "a": ChoiceQuestion("Question A", {"x": "No", "y": "Yes"}),
        "b": BinaryQuestion("Question B"),
    }
    h1 = compute_rubric_hash(q1)
    h2 = compute_rubric_hash(q2)
    assert len(h1) == 64
    assert h1 == h2

    # Sensitive to model and rubric wording
    assert compute_rubric_hash(q1, model="gemini-decision-2-custom") != h1
    q3 = {**q1, "b": BinaryQuestion("Question B (edited)")}
    assert compute_rubric_hash(q3) != h1


# ---------------------------------------------------------------------------
# Endpoint Validation, Credential Resolution, and Secret Redaction
# ---------------------------------------------------------------------------


def test_endpoint_validation_fail_closed():
    assert validate_decisions_endpoint(DECISIONS_API_URL) == DECISIONS_API_URL
    assert (
        validate_decisions_endpoint(
            "https://generativelanguage.googleapis.com:443/v1beta/decisions"
        )
        == "https://generativelanguage.googleapis.com:443/v1beta/decisions"
    )

    for bad_url in [
        "http://generativelanguage.googleapis.com/v1beta/decisions",
        "https://evil.example.com/v1beta/decisions",
        "https://generativelanguage.googleapis.com:8443/v1beta/decisions",
        "https://generativelanguage.googleapis.com/v1beta/other",
        "https://generativelanguage.googleapis.com/v1beta/decisions?key=secret",
        "https://generativelanguage.googleapis.com/v1beta/decisions#frag",
        "https://user:pass@generativelanguage.googleapis.com/v1beta/decisions",
        "https://generativelanguage.googleapis.com/v1beta/decisions\n",
    ]:
        with pytest.raises(ValueError, match="Decisions API endpoint"):
            validate_decisions_endpoint(bad_url)

    # Custom endpoint allowed when opted in, but private inference hosts stay blocked
    assert (
        validate_decisions_endpoint(
            "https://proxy.example.com/decisions", allow_custom_endpoint=True
        )
        == "https://proxy.example.com/decisions"
    )
    with pytest.raises(Exception, match="private inference endpoint"):
        validate_decisions_endpoint(
            "https://api.fireworks.ai/v1beta/decisions", allow_custom_endpoint=True
        )


def test_credential_resolution_precedence_and_repr_safety(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    with override_settings(DJANGO_ERGO={}):
        assert resolve_decisions_api_key() == ""
        monkeypatch.setenv("GOOGLE_API_KEY", "env-google")
        assert resolve_decisions_api_key() == "env-google"
        monkeypatch.setenv("GEMINI_API_KEY", "env-gemini")
        assert resolve_decisions_api_key() == "env-gemini"

    with override_settings(DJANGO_ERGO={"GOOGLE_API_KEY": "cfg-google"}):
        assert resolve_decisions_api_key() == "cfg-google"

    with override_settings(
        DJANGO_ERGO={
            "DECISIONS_API_KEY": "cfg-decisions",
            "GOOGLE_API_KEY": "cfg-google",
        }
    ):
        assert resolve_decisions_api_key() == "cfg-decisions"

    assert (
        resolve_decisions_api_key(credential_resolver=lambda: "from-resolver")
        == "from-resolver"
    )
    assert resolve_decisions_api_key(api_key="explicit-secret") == "explicit-secret"

    client = GeminiDecision2Client(api_key="super-secret-token-xyz")
    assert "super-secret-token-xyz" not in repr(client)


# ---------------------------------------------------------------------------
# GeminiDecision2Client over httpx.MockTransport (Sync + Async)
# ---------------------------------------------------------------------------


def _sample_questions():
    return {
        "safe": BinaryQuestion("Is this content safe?"),
        "tone": ChoiceQuestion(
            "Select tone", {"calm": "Calm tone", "urgent": "Urgent tone"}
        ),
        "quality": ScoreQuestion("Rate quality", ["Low", "Mid", "High"]),
    }


def _sample_wire_response(usage: dict | None = None) -> dict:
    return {
        "answers": {
            "safe": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "tone": {
                "type": "choice",
                "choice": "calm",
                "probabilities": {"calm": 0.88, "urgent": 0.12},
                "confidence": 0.88,
            },
            "quality": {
                "type": "score",
                "score": 1.75,
                "probabilities": {"0": 0.05, "1": 0.15, "2": 0.80},
                "legend": {"0": "Low", "1": "Mid", "2": "High"},
                "confidence": 0.81,
            },
        },
        "usage": usage
        if usage is not None
        else {
            "total_input_tokens": 1000,
            "input_tokens_by_modality": [
                {"modality": "TEXT", "tokens": 700},
                {"modality": "IMAGE", "token_count": 300},
            ],
            "total_output_tokens": 0,
        },
    }


def test_sync_client_success_usage_and_cost():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_sample_wire_response())

    transport = httpx.MockTransport(handler)
    client = GeminiDecision2Client(api_key="test-key-123", transport=transport)

    # Run twice to prove the non-closing transport proxy preserves reusability.
    for _ in range(2):
        result = client.decide("Hello world", _sample_questions())
        assert result.ok is True
        assert result.model == DEFAULT_DECISIONS_MODEL
        assert result.http_status == 200
        assert result.input_tokens == 1000
        assert result.input_tokens_by_modality == {"text": 700, "image": 300}
        assert result.output_tokens == 0
        assert result.estimated_cost_usd == Decimal("0.0001")
        assert isinstance(result["safe"], BinaryAnswer)
        assert result["safe"].probability == pytest.approx(0.95)
        assert isinstance(result["tone"], ChoiceAnswer)
        assert result["tone"].choice == "calm"
        assert isinstance(result["quality"], ScoreAnswer)
        assert result["quality"].normalized_score == pytest.approx(1.75 / 2.0)
        assert result["quality"].top_level_index == 2
        assert result["quality"].one_based_level == 3

    assert len(captured) == 2
    assert captured[0].headers["x-goog-api-key"] == "test-key-123"
    body = json.loads(captured[0].content.decode("utf-8"))
    assert body["model"] == DEFAULT_DECISIONS_MODEL
    assert body["input"] == [{"type": "text", "text": "Hello world"}]


async def test_async_client_success_and_usage_variants():
    usage_variants = [
        # Nested dict modality format + duplicate flat key (must not double-count!)
        {
            "input_tokens_by_modality": {"text": {"tokens": 400}, "image": 100},
            "text_input_tokens": 400,
            "audio_input_tokens": 50,
        },
        # Flat keys only
        {
            "text_input_tokens": 200,
            "video_input_tokens": 300,
        },
    ]
    idx = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal idx
        usage = usage_variants[idx]
        idx += 1
        return httpx.Response(200, json=_sample_wire_response(usage=usage))

    transport = httpx.MockTransport(handler)
    client = GeminiDecision2Client(api_key="async-key", async_transport=transport)

    r1 = await client.adecide("Story text", _sample_questions())
    assert r1.ok is True
    assert r1.input_tokens_by_modality == {"text": 400, "image": 100, "audio": 50}
    assert r1.input_tokens == 550

    r2 = await client.adecide("Story text", _sample_questions())
    assert r2.ok is True
    assert r2.input_tokens_by_modality == {"text": 200, "video": 300}
    assert r2.input_tokens == 500


@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (
            400,
            {"error": {"code": "safety", "message": "Blocked by safety filter"}},
            DecisionErrorCode.SAFETY_BLOCKED,
        ),
        (
            400,
            {"error": {"code": "invalid_argument", "message": "Bad schema"}},
            DecisionErrorCode.INVALID_REQUEST,
        ),
        (
            401,
            {"error": {"message": "Invalid key secret-xyz"}},
            DecisionErrorCode.AUTH_ERROR,
        ),
        (
            403,
            {"error": {"message": "Forbidden secret-xyz"}},
            DecisionErrorCode.AUTH_ERROR,
        ),
        (429, {"error": {"message": "Quota exceeded"}}, DecisionErrorCode.RATE_LIMITED),
        (
            503,
            {"error": {"message": "Backend unavailable"}},
            DecisionErrorCode.UPSTREAM_ERROR,
        ),
    ],
)
def test_client_http_error_classification_and_secret_redaction(
    status, body, expected_code
):
    secret = "secret-xyz"
    transport = httpx.MockTransport(lambda req: httpx.Response(status, json=body))
    client = GeminiDecision2Client(api_key=secret, transport=transport)

    result = client.decide("Input text", {"safe": BinaryQuestion("Safe?")})
    assert result.ok is False
    assert result.error_code == expected_code
    assert result.http_status == status
    assert secret not in result.error_message


def test_client_timeout_transport_malformed_and_missing_credentials(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with override_settings(DJANGO_ERGO={}):
        no_key_client = GeminiDecision2Client()
        res_missing = no_key_client.decide("Hello", {"safe": BinaryQuestion("Safe?")})
        assert res_missing.ok is False
        assert res_missing.error_code == DecisionErrorCode.MISSING_CREDENTIALS

    # Timeout
    def raise_timeout(req: httpx.Request) -> httpx.Response:
        msg = "timed out with my-secret"
        raise httpx.ReadTimeout(msg)

    res_timeout = GeminiDecision2Client(
        api_key="my-secret", transport=httpx.MockTransport(raise_timeout)
    ).decide("Hello", {"safe": BinaryQuestion("Safe?")})
    assert res_timeout.ok is False
    assert res_timeout.error_code == DecisionErrorCode.TIMEOUT
    assert "my-secret" not in res_timeout.error_message

    # Transport error
    def raise_connect(req: httpx.Request) -> httpx.Response:
        msg = "connection refused my-secret"
        raise httpx.ConnectError(msg)

    res_net = GeminiDecision2Client(
        api_key="my-secret", transport=httpx.MockTransport(raise_connect)
    ).decide("Hello", {"safe": BinaryQuestion("Safe?")})
    assert res_net.ok is False
    assert res_net.error_code == DecisionErrorCode.TRANSPORT_ERROR
    assert "my-secret" not in res_net.error_message

    # Malformed JSON
    res_bad_json = GeminiDecision2Client(
        api_key="k",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text="{not-json")
        ),
    ).decide("Hello", {"safe": BinaryQuestion("Safe?")})
    assert res_bad_json.error_code == DecisionErrorCode.MALFORMED_RESPONSE

    # Missing answer key (fail closed)
    res_missing_key = GeminiDecision2Client(
        api_key="k",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"answers": {}})
        ),
    ).decide("Hello", {"safe": BinaryQuestion("Safe?")})
    assert res_missing_key.error_code == DecisionErrorCode.MALFORMED_RESPONSE

    # Out-of-range / NaN / bool probability (fail closed)
    res_oob = GeminiDecision2Client(
        api_key="k",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200, json={"answers": {"safe": {"type": "noul", "noul": 1.5}}}
            )
        ),
    ).decide("Hello", {"safe": BinaryQuestion("Safe?")})
    assert res_oob.error_code == DecisionErrorCode.MALFORMED_RESPONSE

    # Invalid input returns fail-closed INVALID_INPUT
    res_bad_in = GeminiDecision2Client(api_key="k").decide(
        "   ", {"safe": BinaryQuestion("Safe?")}
    )
    assert res_bad_in.ok is False
    assert res_bad_in.error_code == DecisionErrorCode.INVALID_INPUT


# ---------------------------------------------------------------------------
# DecisionAssistant, DecisionSpec, DecisionCall DB Persistence, SpendHook
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_decision_assistant_sync_persistence_and_spend_hook():
    user = User.objects.create_user(username="decision-tester", password="pw")
    events: list[tuple[str, object]] = []

    class TrackingHook:
        def before_call(self, ctx: SpendContext):
            events.append(("before", ctx.kind, ctx.rubric_hash))
            return "res_token_1"

        def after_call(self, ctx: SpendContext, result):
            events.append(("after", ctx.reservation, result.ok, result.call_id))

        def on_error(self, ctx: SpendContext, error: BaseException):
            events.append(("error", type(error).__name__))

    class StorySafetyAssistant(DecisionAssistant):
        kind = "story_safety"
        questions = {"safe": BinaryQuestion("Is this story safe for kids?")}
        metadata = {"app": "storytime"}

    fake = FakeDecisionClient(
        answers={"safe": BinaryAnswer(noul=0.98, confidence=0.98)},
        input_tokens=250,
    )
    assistant = StorySafetyAssistant(spend_hook=TrackingHook())
    result = assistant.run(
        "A bunny found a carrot.",
        user=user,
        client=fake,
        metadata={"story_id": 42},
    )

    assert result.ok is True
    assert result.call_id is not None
    assert result.rubric_hash == assistant.rubric_hash
    assert len(fake.calls) == 1

    row = DecisionCall.objects.get(pk=result.call_id)
    assert row.kind == "story_safety"
    assert row.rubric_hash == assistant.rubric_hash
    assert row.model == DEFAULT_DECISIONS_MODEL
    assert row.user_id == user.pk
    assert row.ok is True
    assert row.input_tokens == 250
    assert row.input_tokens_by_modality == {"text": 250}
    assert row.output_tokens == 0
    assert row.estimated_cost_usd == Decimal("0.000025")
    assert row.answers_json["safe"]["noul"] == pytest.approx(0.98)
    assert row.metadata == {"app": "storytime", "story_id": 42}

    assert events == [
        ("before", "story_safety", assistant.rubric_hash),
        ("after", "res_token_1", True, result.call_id),
    ]

    # persist=False creates no DB row and leaves call_id=None
    count_before = DecisionCall.objects.count()
    unpersisted = assistant.run("Another story", client=fake, persist=False)
    assert unpersisted.ok is True
    assert unpersisted.call_id is None
    assert DecisionCall.objects.count() == count_before


@pytest.mark.django_db(transaction=True)
def test_decision_spend_denied_skips_network_and_records_audit_row():
    fake = FakeDecisionClient(answers={"safe": BinaryAnswer(noul=0.99)})

    class DenyingHook:
        def before_call(self, ctx: SpendContext):
            msg = "Weekly $40 cap reached"
            raise SpendDeniedError(msg)

        def after_call(self, ctx: SpendContext, result):
            msg = "after_call should not run when denied"
            raise AssertionError(msg)

        def on_error(self, ctx: SpendContext, error: BaseException):
            msg = "on_error should not run on SpendDeniedError"
            raise AssertionError(msg)

    spec = DecisionSpec(
        kind="story_gate",
        questions={"safe": BinaryQuestion("Safe?")},
        spend_hook=DenyingHook(),
    )
    result = run_decision_call(spec, "Story draft", client=fake)

    assert result.ok is False
    assert result.error_code == DecisionErrorCode.SPEND_DENIED
    assert "Weekly $40 cap reached" in result.error_message
    assert result.call_id is not None
    assert len(fake.calls) == 0

    row = DecisionCall.objects.get(pk=result.call_id)
    assert row.ok is False
    assert row.error_code == "spend_denied"
    assert "Weekly $40 cap reached" in row.error_message


@pytest.mark.django_db(transaction=True)
async def test_arun_decision_call_async_persistence_and_failure_audit():
    user = await User.objects.acreate_user(username="async-decider", password="pw")
    seen_hooks: list[str] = []

    class AsyncHook:
        async def before_call(self, ctx: SpendContext):
            seen_hooks.append("before")
            return "async-res"

        async def after_call(self, ctx: SpendContext, result):
            seen_hooks.append(f"after:{result.ok}:{ctx.reservation}")

        async def on_error(self, ctx: SpendContext, error: BaseException):
            seen_hooks.append("error")

    spec = DecisionSpec(
        kind="async_rubric",
        questions={"safe": BinaryQuestion("Safe?")},
        spend_hook=AsyncHook(),
    )
    failing_fake = FakeDecisionClient(
        error_code=DecisionErrorCode.RATE_LIMITED,
        error_message="429 too many requests",
        http_status=429,
    )
    result = await arun_decision_call(spec, "Text", user=user, client=failing_fake)

    assert result.ok is False
    assert result.error_code == DecisionErrorCode.RATE_LIMITED
    assert result.call_id is not None
    assert seen_hooks == ["before", "after:False:async-res"]

    row = await DecisionCall.objects.aget(pk=result.call_id)
    assert row.ok is False
    assert row.error_code == "rate_limited"
    assert row.http_status == 429
    assert row.user_id == user.pk


@pytest.mark.django_db(transaction=True)
def test_decision_call_registered_in_admin_read_only():
    from django.contrib import admin

    assert DecisionCall in admin.site._registry
    model_admin = admin.site._registry[DecisionCall]
    assert model_admin.has_add_permission(None) is False
    assert model_admin.has_change_permission(None) is False
