"""Comprehensive offline ($0) tests for django_ergo.decisions."""

from __future__ import annotations

import base64
import json
from decimal import Decimal

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings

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
from django_ergo.decisions import DecisionAssistant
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
    # Rubrics may exceed the per-HTTP limit now; wire requests remain bounded.
    assert len(compute_rubric_hash(too_many)) == 64
    from django_ergo.decisions.types import validate_and_serialize_questions

    with pytest.raises(ValueError, match="exceeds the maximum"):
        validate_and_serialize_questions(too_many)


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
        assert resolve_decisions_api_key() == "env-gemini"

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


# PR 1B integrations: all HTTP responses below use MockTransport, never live APIs.

from datetime import timedelta  # noqa: E402

from django.db import connection  # noqa: E402
from django.db import transaction  # noqa: E402
from django.utils import timezone  # noqa: E402

from django_ergo.assistants import SpendCheckResult  # noqa: E402
from django_ergo.assistants import UncertainTransportError  # noqa: E402
from django_ergo.assistants import zero_cash_mode  # noqa: E402
from django_ergo.conversation.models import InferenceRequest  # noqa: E402
from django_ergo.conversation.models import StructuredCall  # noqa: E402
from django_ergo.conversation.weekly_budgets import ROLLING_7D  # noqa: E402
from django_ergo.conversation.weekly_budgets import totals  # noqa: E402
from django_ergo.costs.models import CostObservation  # noqa: E402
from django_ergo.costs.models import CostOperation  # noqa: E402
from django_ergo.decisions import AUDIO_TOKEN_UPPER_BOUND  # noqa: E402
from django_ergo.decisions import IMAGE_TOKEN_UPPER_BOUND  # noqa: E402
from django_ergo.decisions import VIDEO_TOKEN_UPPER_BOUND  # noqa: E402
from django_ergo.decisions import Candidate  # noqa: E402
from django_ergo.decisions import DecisionResult  # noqa: E402
from django_ergo.decisions import DecisionURIInput  # noqa: E402
from django_ergo.decisions import arank_candidates  # noqa: E402
from django_ergo.decisions import compute_request_fingerprint  # noqa: E402
from django_ergo.decisions import estimate_worst_case_cost_usd  # noqa: E402
from django_ergo.decisions import estimate_worst_case_input_tokens  # noqa: E402
from django_ergo.decisions import rank_candidates  # noqa: E402
from django_ergo.pricing import exact_price  # noqa: E402


def _live_spec(**kwargs):
    return DecisionSpec(
        kind="offline_http", questions={"safe": BinaryQuestion("Safe?")}, **kwargs
    )


def _wire(usage=True):
    payload = {"answers": {"safe": {"type": "noul", "noul": 0.9}}}
    if usage:
        payload["usage"] = {"input_tokens": 200, "output_tokens": 0}
    return payload


def _mock_live(handler=None, *, async_mode=False):
    handler = handler or (lambda request: httpx.Response(200, json=_wire()))
    transport = httpx.MockTransport(handler)
    return GeminiDecision2Client(
        api_key="offline-test-key",
        **{"async_transport" if async_mode else "transport": transport},
    )


@pytest.mark.parametrize("value", [None, "", "  "])
def test_decisions_strict_selected_key_never_falls_back(monkeypatch, value):
    monkeypatch.setenv("GEMINI_API_KEY", "ambient")
    monkeypatch.setenv("GOOGLE_API_KEY", "ambient-google")
    monkeypatch.setenv("DECISIONS_API_KEY", "ambient-decisions")
    if value is None:
        monkeypatch.delenv("PR1B_SELECTED_KEY", raising=False)
    else:
        monkeypatch.setenv("PR1B_SELECTED_KEY", value)
    with override_settings(
        DJANGO_ERGO={
            "GEMINI_API_KEY_ENV": "PR1B_SELECTED_KEY",
            "DECISIONS_API_KEY": "settings-secret",
        }
    ):
        assert (
            resolve_decisions_api_key(credential_resolver=lambda: "resolver-secret")
            == ""
        )
        assert resolve_decisions_api_key(api_key="explicit") == "explicit"
        result = GeminiDecision2Client().decide("text", _live_spec().questions)
        assert result.error_code == DecisionErrorCode.MISSING_CREDENTIALS
        assert "GEMINI_API_KEY_ENV" in result.error_message
        monkeypatch.setenv("PR1B_SELECTED_KEY", " selected ")
        assert resolve_decisions_api_key() == "selected"


def test_exact_decisions_price_matches_every_lookup():
    price = exact_price("google", DEFAULT_DECISIONS_MODEL)
    assert price.input == Decimal("0.10")
    assert price.output == Decimal(0)
    assert price_for(DEFAULT_DECISIONS_MODEL).input == float(price.input)
    assert price.worst_case(1_000_000, 99_999, cache_write=False) == Decimal("0.10")


@pytest.mark.parametrize(
    ("block", "floor"),
    [
        (DecisionImageInput(b"image"), IMAGE_TOKEN_UPPER_BOUND),
        (DecisionVideoInput(b"video"), VIDEO_TOKEN_UPPER_BOUND),
        (DecisionAudioInput(b"audio"), AUDIO_TOKEN_UPPER_BOUND),
        (
            DecisionURIInput("gs://bucket/video", "video/mp4", modality="video"),
            VIDEO_TOKEN_UPPER_BOUND,
        ),
    ],
)
def test_media_reservation_bounds(block, floor):
    questions = _live_spec().questions
    tokens = estimate_worst_case_input_tokens([block], questions)
    assert tokens >= floor
    assert estimate_worst_case_cost_usd([block], questions) == Decimal(
        tokens
    ) / Decimal(10_000_000)


def test_text_bounds_include_utf8_question_wire_and_large_binary():
    questions = {"safe": BinaryQuestion('😀\\"' * 3000)}
    text = "😀" * 10000
    tokens = estimate_worst_case_input_tokens(text, questions)
    assert tokens > len(text.encode()) + len(questions["safe"].instructions.encode())
    image = DecisionImageInput(b"x" * 10000)
    assert estimate_worst_case_input_tokens([image], questions) > image.byte_size * 8


def test_fingerprints_normalize_raw_base64_and_question_order():
    questions = {"a": BinaryQuestion("A?"), "b": BinaryQuestion("B?")}
    raw = [DecisionImageInput(b"binary", mime_type="image/png")]
    encoded = [DecisionImageInput(base64.b64encode(b"binary").decode())]
    fp = compute_request_fingerprint(raw, questions)
    assert fp == compute_request_fingerprint(
        encoded, dict(reversed(list(questions.items())))
    )
    assert fp != compute_request_fingerprint(
        [DecisionImageInput(b"changed")], questions
    )
    assert fp != compute_request_fingerprint(
        [DecisionImageInput(b"binary", resolution="high")], questions
    )
    assert fp != compute_request_fingerprint(raw, questions, model="different")
    assert compute_request_fingerprint(
        "text", questions
    ) == compute_request_fingerprint([DecisionTextInput("text")], questions)


@pytest.mark.parametrize(
    "changed",
    [
        DecisionURIInput("gs://bucket/other", "image/png"),
        DecisionURIInput("gs://bucket/original", "image/jpeg"),
        DecisionURIInput("gs://bucket/original", "image/png", resolution="high"),
    ],
)
def test_uri_fingerprint_includes_uri_mime_resolution(changed):
    questions = _live_spec().questions
    original = DecisionURIInput("gs://bucket/original", "image/png")
    assert compute_request_fingerprint(
        [original], questions
    ) != compute_request_fingerprint([changed], questions)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("system", [True, False])
def test_committed_reservation_before_http_and_dual_ledger(system):
    user = None if system else User.objects.create_user(username="ledger-decisions")
    seen = []

    def handler(request):
        assert connection.in_atomic_block is False
        assert connection.get_autocommit() is True
        hold = InferenceRequest.objects.get(model=DEFAULT_DECISIONS_MODEL)
        assert hold.cost_status == "pending"
        assert hold.reserved_usd > 0
        assert DecisionCall.objects.get().cost_status == "pending"
        assert set(CostObservation.objects.values_list("kind", flat=True)) == {
            "reservation"
        }
        seen.append(hold.reserved_usd)
        return httpx.Response(200, json=_wire())

    result = run_decision_call(
        _live_spec(),
        "a story",
        user=user,
        client=_mock_live(handler),
        metadata={"project_ref": "storytime", "job_ref": "scene-9"},
    )
    assert result.ok
    row = DecisionCall.objects.get(pk=result.call_id)
    assert row.cost_usd == result.cost_usd == Decimal("0.000020")
    assert row.reserved_usd == seen[0]
    assert row.request_fingerprint == result.request_fingerprint
    assert row.cached_response["answers"]["safe"]["noul"] == pytest.approx(0.9)
    operation = CostOperation.objects.get()
    assert operation.owner == user
    assert operation.project_ref == "storytime"
    assert operation.job_ref == "scene-9"
    assert set(CostObservation.objects.values_list("kind", flat=True)) == {
        "reservation",
        "release",
        "estimate",
    }
    spent, held = totals(InferenceRequest.objects.all(), period=ROLLING_7D)
    assert spent == result.cost_usd
    assert held == 0


@pytest.mark.django_db(transaction=True)
def test_live_call_refuses_caller_atomic_without_dispatch():
    sent = []
    with transaction.atomic():
        result = run_decision_call(
            _live_spec(),
            "story",
            client=_mock_live(lambda request: sent.append(request)),
        )
        assert result.error_code == DecisionErrorCode.SPEND_DENIED
        assert "transaction.atomic" in result.error_message
    assert not sent
    assert not InferenceRequest.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "mode", ["missing_usage", "timeout", "connection_reset", "raised_uncertain"]
)
def test_unknown_usage_uncertain_transport_full_hold_and_no_retries(mode):
    sent = []
    events = []

    class Hook:
        def before_call(self, ctx):
            assert ctx.estimated_cost_usd > 0
            return SpendCheckResult(reservation="held")

        def after_call(self, ctx, result):
            assert ctx.record.cost_usd is None
            events.append("after")

        def on_error(self, ctx, error):
            pytest.fail("Uncertain execution must use on_uncertain_error")

        def on_uncertain_error(self, ctx, error):
            assert isinstance(error, UncertainTransportError)
            assert ctx.reservation == "held"
            events.append("uncertain")

    def handler(request):
        sent.append(request)
        if mode == "timeout":
            message = "synthetic timeout"
            raise httpx.ReadTimeout(message)
        if mode == "connection_reset":
            message = "synthetic reset"
            raise httpx.ReadError(message)
        if mode == "raised_uncertain":
            message = "synthetic uncertain"
            raise UncertainTransportError(message)
        return httpx.Response(200, json=_wire(usage=False))

    spec = _live_spec(spend_hook=Hook())
    if mode == "raised_uncertain":
        with pytest.raises(UncertainTransportError):
            run_decision_call(spec, "story", client=_mock_live(handler))
    else:
        result = run_decision_call(spec, "story", client=_mock_live(handler))
        assert result.cost_usd is None
        assert result.reserved_usd > 0
    assert len(sent) == 1
    assert events == (["after"] if mode == "missing_usage" else ["uncertain"])
    request = InferenceRequest.objects.get()
    assert request.cost_status == "unknown"
    assert request.cost_usd is None
    assert request.reserved_usd == estimate_worst_case_cost_usd("story", spec.questions)
    assert totals(InferenceRequest.objects.all(), period=ROLLING_7D) == (
        Decimal(0),
        request.reserved_usd,
    )
    row = DecisionCall.objects.get()
    assert row.cost_status == "unknown"
    assert row.reserved_usd == request.reserved_usd
    assert set(CostObservation.objects.values_list("kind", flat=True)) == {
        "reservation",
        "unknown",
    }


@pytest.mark.django_db(transaction=True)
def test_async_live_reservation_and_settlement():
    import asyncio

    async def handler(request):
        from asgiref.sync import sync_to_async

        def verify():
            assert not connection.in_atomic_block
            assert InferenceRequest.objects.get().cost_status == "pending"

        await sync_to_async(verify)()
        return httpx.Response(200, json=_wire())

    result = asyncio.run(
        arun_decision_call(
            _live_spec(), "async story", client=_mock_live(handler, async_mode=True)
        )
    )
    assert result.ok
    assert result.cost_usd == Decimal("0.000020")
    assert DecisionCall.objects.get().cost_status == "priced"


@pytest.mark.django_db(transaction=True)
def test_zero_cash_live_refusal_fake_allowed_and_cached_replay():
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=_wire())

    spec = _live_spec()
    client = _mock_live(handler)
    first = run_decision_call(spec, "cached story", client=client)
    assert first.ok
    before_rows = DecisionCall.objects.count()
    before_ledger = CostObservation.objects.count()
    with zero_cash_mode():
        replay = run_decision_call(spec, "cached story", client=client)
        assert replay.ok and replay.replayed and replay.cached
        assert replay.answers == first.answers
        assert replay.cost_usd == replay.estimated_cost_usd == Decimal(0)
        assert replay.input_tokens == 0
        assert CostObservation.objects.count() == before_ledger
        assert DecisionCall.objects.count() == before_rows
        denied = run_decision_call(spec, "new story", client=client)
        assert denied.error_code == DecisionErrorCode.SPEND_DENIED
        fake = run_decision_call(
            spec,
            "fake story",
            client=FakeDecisionClient(answers={"safe": BinaryAnswer(0.7)}),
        )
        assert fake.ok and fake.cost_usd == 0
    assert len(sent) == 1
    assert InferenceRequest.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_cache_partition_by_owner_project_and_explicit_disable():
    client = _mock_live()
    spec = _live_spec()
    first = run_decision_call(
        spec, "same", client=client, metadata={"project_ref": "p1"}
    )
    assert not first.replayed
    assert run_decision_call(
        spec, "same", client=client, metadata={"project_ref": "p1"}
    ).replayed
    assert not run_decision_call(
        spec, "same", client=client, metadata={"project_ref": "p2"}
    ).replayed
    user = User.objects.create_user(username="cache-owner")
    assert not run_decision_call(
        spec, "same", user=user, client=client, metadata={"project_ref": "p1"}
    ).replayed
    assert not run_decision_call(
        spec, "same", client=client, metadata={"project_ref": "p1"}, use_cache=False
    ).replayed
    assert InferenceRequest.objects.count() == 4


def test_pluggable_cache_avoids_dispatch_and_hooks():
    cache = {}
    events = []

    class Hook:
        def before_call(self, ctx):
            events.append("before")

        def after_call(self, ctx, result):
            events.append("after")

    fake = FakeDecisionClient(answers={"safe": BinaryAnswer(0.8)})
    spec = _live_spec(persist=False, replay_cache=cache, spend_hook=Hook())
    first = run_decision_call(spec, "input", client=fake)
    second = run_decision_call(spec, "input", client=fake)
    assert first.ok and second.replayed and second.cost_usd == 0
    assert events == ["before", "after"]
    assert len(fake.calls) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("history", ["recent_priced", "old_unknown", "standalone"])
def test_shared_gemini_rolling_budget_denies_decisions(history):
    if history == "standalone":
        StructuredCall.objects.create(
            kind="generative", model_name="gemini-2.5-flash", cost_usd=Decimal("40")
        )
    else:
        row = InferenceRequest.objects.create(
            provider="google",
            model="gemini-2.5-flash",
            pool="shared",
            outcome="ok" if history == "recent_priced" else "error",
            cost_status="priced" if history == "recent_priced" else "unknown",
            cost_usd=Decimal("40") if history == "recent_priced" else None,
            reserved_usd=Decimal("40"),
        )
        if history == "old_unknown":
            InferenceRequest.objects.filter(pk=row.pk).update(
                created_at=timezone.now() - timedelta(days=30)
            )
    sent = []
    result = run_decision_call(
        _live_spec(), "story", client=_mock_live(lambda request: sent.append(request))
    )
    assert result.error_code == DecisionErrorCode.SPEND_DENIED
    assert "rolling 7-day $40" in result.error_message
    assert not sent


@pytest.mark.django_db(transaction=True)
def test_priced_spend_rolls_out_after_seven_days():
    old = InferenceRequest.objects.create(
        provider="google",
        model="gemini-2.5-flash",
        pool="shared",
        outcome="ok",
        cost_status="priced",
        cost_usd=Decimal("40"),
    )
    InferenceRequest.objects.filter(pk=old.pk).update(
        created_at=timezone.now() - timedelta(days=7, seconds=1)
    )
    result = run_decision_call(_live_spec(), "story", client=_mock_live())
    assert result.ok


@pytest.mark.parametrize("size", [0, -1, 1001, True, 1.5, "900"])
def test_invalid_batch_sizes(size):
    with pytest.raises(ValueError, match="max_questions_per_batch"):
        _live_spec(max_questions_per_batch=size)


@pytest.mark.parametrize("size", [1, 900, 1000])
def test_valid_batch_sizes(size):
    assert _live_spec(max_questions_per_batch=size).max_questions_per_batch == size


def test_two_thousand_questions_three_chunks_and_deterministic_reassembly():
    questions = {f"q{i}": BinaryQuestion(f"Question {i}?") for i in range(2000)}
    fake = FakeDecisionClient(
        handler=lambda data, qs, model: {
            k: BinaryAnswer(int(k[1:]) / 2000) for k in qs
        },
        input_tokens=100,
        input_tokens_by_modality={"text": 75, "image": 25},
    )
    assistant = DecisionAssistant(
        kind="shot_plan", questions=questions, persist=False, client=fake
    )
    result = assistant.run("shots")
    assert result.ok
    assert [len(call["questions"]) for call in fake.calls] == [900, 900, 200]
    assert list(result.answers) == list(questions)
    assert result["q1999"].noul == pytest.approx(1999 / 2000)
    assert result.input_tokens == 300
    assert result.modality_tokens == {"text": 225, "image": 75}
    assert result.cost_usd == 0
    assert len(result.chunk_results) == 3


@pytest.mark.django_db(transaction=True)
def test_paid_chunked_costs_cache_and_per_chunk_reservations():
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(list(body["questions"]))
        assert not connection.in_atomic_block
        return httpx.Response(
            200,
            json={
                "answers": {
                    key: {"type": "noul", "noul": 0.9} for key in body["questions"]
                },
                "usage": {"input_tokens": 100},
            },
        )

    qs = {f"q{i}": BinaryQuestion(f"Q{i}?") for i in range(2000)}
    spec = DecisionSpec(kind="bulk", questions=qs)
    client = _mock_live(handler)
    result = run_decision_call(spec, "shots", client=client)
    assert [len(x) for x in seen] == [900, 900, 200]
    assert result.cost_usd == Decimal("0.000030")
    assert result.input_tokens == 300
    assert (
        DecisionCall.objects.count()
        == CostOperation.objects.count()
        == InferenceRequest.objects.count()
        == 3
    )
    with zero_cash_mode():
        replay = run_decision_call(spec, "shots", client=client)
    assert replay.ok and replay.replayed and replay.cost_usd == 0
    assert len(seen) == 3


def test_chunk_failure_reports_index_and_stops():
    fake = FakeDecisionClient(
        results=[
            DecisionResult(
                ok=True,
                model=DEFAULT_DECISIONS_MODEL,
                rubric_hash="a",
                answers={"q0": BinaryAnswer(0.9)},
            ),
            DecisionResult(
                ok=False,
                model=DEFAULT_DECISIONS_MODEL,
                rubric_hash="b",
                error_code=DecisionErrorCode.RATE_LIMITED,
                error_message="limited",
            ),
        ]
    )
    spec = DecisionSpec(
        kind="bulk",
        questions={f"q{i}": BinaryQuestion("Q?") for i in range(3)},
        max_questions_per_batch=1,
        persist=False,
    )
    result = run_decision_call(spec, "input", client=fake)
    assert not result.ok
    assert "Chunk 2 failed: limited" in result.error_message
    assert list(result.answers) == ["q0"]
    assert len(fake.calls) == 2


def _candidates():
    return [
        Candidate("c", [DecisionTextInput("third"), DecisionAudioInput(b"audio")]),
        Candidate("a", [DecisionTextInput("first"), DecisionImageInput(b"image")]),
        Candidate("b", [DecisionTextInput("second"), DecisionVideoInput(b"video")]),
    ]


def test_multimodal_pairwise_threshold_and_deterministic_ties():
    fake = FakeDecisionClient(
        handler=lambda data, qs, model: {
            key: BinaryAnswer(0.95, confidence=0.4) for key in qs
        }
    )
    result = rank_candidates(
        _candidates(),
        "Best scene",
        client=fake,
        persist=False,
        confidence_threshold=0.8,
    )
    assert result.ok
    assert [r.id for r in result.ranked] == ["a", "b", "c"]
    assert [r.ties for r in result.ranked] == [2, 2, 2]
    assert [r.wins for r in result.ranked] == [0, 0, 0]
    assert {
        block["type"] for block in serialize_decision_input(fake.calls[0]["input_data"])
    } == {"text", "image", "video", "audio"}


def test_pairwise_win_margin_aggregation_through_assistant_and_chunking():
    fake = FakeDecisionClient(
        handler=lambda data, qs, model: {
            key: BinaryAnswer(0.9, confidence=0.9) for key in qs
        }
    )
    assistant = DecisionAssistant(
        kind="rank",
        questions={"unused": BinaryQuestion("unused")},
        persist=False,
        client=fake,
        max_questions_per_batch=1,
    )
    result = assistant.rank_candidates_sync(_candidates(), "Best")
    assert [r.id for r in result.ranked] == ["c", "a", "b"]
    assert [r.wins for r in result.ranked] == [2, 1, 0]
    assert len(fake.calls) == 3


@pytest.mark.parametrize("method", ["score", "multi_candidate"])
def test_multicandidate_scoring_multimodal_and_stable_order(method):
    fake = FakeDecisionClient(
        handler=lambda data, qs, model: {
            key: ScoreAnswer(
                score=3.0,
                probabilities={"0": 0.1, "1": 0.1, "2": 0.8},
                level_count=5,
                confidence=0.9,
            )
            for key in qs
        }
    )
    result = rank_candidates(
        _candidates(), "Quality", method=method, client=fake, persist=False
    )
    assert result.ok
    assert [r.id for r in result.ranked] == ["a", "b", "c"]
    assert result.ranked[0].score == pytest.approx(0.75)


def test_multicandidate_choice_distribution_ranking():
    fake = FakeDecisionClient(
        answers={
            "choice": ChoiceAnswer(
                "c2", {"c0": 0.1, "c1": 0.2, "c2": 0.7}, confidence=0.9
            )
        }
    )
    result = rank_candidates(
        _candidates(), "Best", method="choice", client=fake, persist=False
    )
    assert [r.id for r in result.ranked] == ["b", "a", "c"]


async def test_async_ranking_and_two_thousand_question_chunking():
    fake = FakeDecisionClient(
        handler=lambda data, qs, model: {k: BinaryAnswer(0.9) for k in qs}
    )
    ranked = await arank_candidates(_candidates(), "Best", client=fake, persist=False)
    assert ranked.ok
    fake.calls.clear()
    result = await arun_decision_call(
        DecisionSpec(
            kind="async_bulk",
            questions={f"q{i}": BinaryQuestion("Q?") for i in range(2000)},
            persist=False,
        ),
        "text",
        client=fake,
    )
    assert result.ok
    assert [len(c["questions"]) for c in fake.calls] == [900, 900, 200]


@pytest.mark.parametrize("threshold", [-0.1, 1.1, True, float("nan")])
def test_ranking_threshold_validation(threshold):
    with pytest.raises(ValueError, match="confidence_threshold"):
        rank_candidates(
            _candidates(),
            "Best",
            confidence_threshold=threshold,
            persist=False,
            client=FakeDecisionClient(),
        )


async def test_run_sync_in_running_loop_propagates_context_and_closes_connections(
    monkeypatch,
):
    from contextvars import ContextVar

    from django.db import connections

    from django_ergo.assistants import is_zero_cash_mode

    value = ContextVar("decision_test", default="absent")
    closed = []
    monkeypatch.setattr(connections, "close_all", lambda: closed.append(True))

    def handler(data, questions, model):
        assert value.get() == "preserved"
        assert is_zero_cash_mode()
        return {key: BinaryAnswer(0.9) for key in questions}

    assistant = DecisionAssistant(
        kind="sync",
        questions=_live_spec().questions,
        persist=False,
        client=FakeDecisionClient(handler=handler),
    )
    token = value.set("preserved")
    try:
        with zero_cash_mode():
            result = assistant.run_sync("input")
        assert result.ok and result.cost_usd == 0
        assert closed
    finally:
        value.reset(token)


def test_decisions_exports_import_without_pgvector():
    import subprocess
    import sys

    script = """
import importlib.abc
import sys
class BlockPgvector(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'pgvector' or fullname.startswith('pgvector.'):
            raise AssertionError('Unexpected pgvector import: ' + fullname)
sys.meta_path.insert(0, BlockPgvector())
from django.conf import settings
settings.configure(INSTALLED_APPS=['django.contrib.auth', 'django.contrib.contenttypes'], DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}, SECRET_KEY='offline')
import django
django.setup()
from django_ergo.decisions import DecisionAssistant, DecisionSpec, Candidate, DecisionURIInput, rank_candidates_sync
assert DecisionAssistant and DecisionSpec and Candidate and DecisionURIInput and rank_candidates_sync
"""
    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("provider", ["google", "studio-gemini"])
def test_metered_guard_real_grant_reserves_and_honors_revocation(provider):
    from django_ergo.conversation.models import SpendEnvelope
    from django_ergo.conversation.models import SpendGrant
    from django_ergo.conversation.spend_guard import MeteredGuard
    from django_ergo.conversation.spend_guard import Terms

    owner = User.objects.create_user(username="decision-grantee")
    envelope = SpendEnvelope.objects.create(
        key="config:decisions:test",
        pool="decision_pool",
        owner=owner,
        grantee=owner,
        source="config",
    )
    now = timezone.now()
    grant = SpendGrant.objects.create(
        envelope=envelope,
        pool="decision_pool",
        owner=owner,
        grantee=owner,
        routes=[f"{provider}/{DEFAULT_DECISIONS_MODEL}"],
        budget_usd=Decimal("40"),
        budget_period="cumulative",
        max_output_tokens=1,
        valid_from=now - timedelta(days=1),
        expires_at=now + timedelta(days=1),
    )
    guard = MeteredGuard(
        pool="decision_pool",
        provider=provider,
        model=DEFAULT_DECISIONS_MODEL,
        grant_id=grant.pk,
        user_id=owner.pk,
        current=Terms.of,
        price=exact_price("google", DEFAULT_DECISIONS_MODEL),
    )
    result = run_decision_call(
        _live_spec(spend_guard=guard), "first", user=owner, client=_mock_live()
    )
    assert result.ok
    row = InferenceRequest.objects.get()
    assert row.pool == f"grant:{grant.pk}"
    assert row.cost_status == "priced"
    assert guard.attempts == 1
    grant.revoked_at = timezone.now()
    grant.save(update_fields=["revoked_at"])
    denied = run_decision_call(
        _live_spec(spend_guard=guard), "second", user=owner, client=_mock_live()
    )
    assert denied.error_code == DecisionErrorCode.SPEND_DENIED
    assert "revoked" in denied.error_message
    assert InferenceRequest.objects.count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("reason", ["denied", "model", "transport"])
def test_guard_refusals_do_not_dispatch(reason):
    from django_ergo.conversation.spend_guard import MeteredGuard

    guard = MeteredGuard(
        pool="test",
        provider="google",
        model="other" if reason == "model" else DEFAULT_DECISIONS_MODEL,
        deny_reason="pool paused" if reason == "denied" else "",
        transport_identity="mismatch" if reason == "transport" else "",
    )
    sent = []
    result = run_decision_call(
        _live_spec(spend_guard=guard),
        "input",
        client=_mock_live(lambda request: sent.append(request)),
    )
    assert result.error_code == DecisionErrorCode.SPEND_DENIED
    assert not sent
    assert not InferenceRequest.objects.exists()
    assert not CostOperation.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_fake_cache_cannot_replay_as_a_live_response():
    spec = _live_spec()
    fake = run_decision_call(
        spec,
        "identical",
        client=FakeDecisionClient(answers={"safe": BinaryAnswer(0.1)}),
    )
    live = run_decision_call(spec, "identical", client=_mock_live())
    assert fake.ok and live.ok and not live.replayed
    assert live["safe"].noul == pytest.approx(0.9)
    assert live.cost_usd > 0


@pytest.mark.parametrize("mode", ["zero_cash", "atomic", "async_zero_cash"])
@pytest.mark.django_db(transaction=True)
def test_low_level_client_refuses_unsafe_dispatch(mode):
    import asyncio

    sent = []
    client = _mock_live(
        lambda request: sent.append(request), async_mode=mode == "async_zero_cash"
    )
    if mode == "atomic":
        with transaction.atomic():
            result = client.decide("text", _live_spec().questions)
    elif mode == "async_zero_cash":
        with zero_cash_mode():
            result = asyncio.run(client.adecide("text", _live_spec().questions))
    else:
        with zero_cash_mode():
            result = client.decide("text", _live_spec().questions)
    assert result.error_code == DecisionErrorCode.SPEND_DENIED
    assert not sent


def test_spend_check_result_refuses_before_client_without_db():
    class Hook:
        def before_call(self, ctx):
            return SpendCheckResult(allowed=False, reason="shared cap")

    fake = FakeDecisionClient()
    result = run_decision_call(
        _live_spec(persist=False, spend_hook=Hook()), "text", client=fake
    )
    assert result.error_code == DecisionErrorCode.SPEND_DENIED
    assert not fake.calls


def test_fake_failure_calls_on_error_hook_and_propagates():
    events = []

    class Hook:
        def before_call(self, ctx):
            return "r"

        def on_error(self, ctx, error):
            assert ctx.reservation == "r"
            events.append(type(error).__name__)

    def handler(data, questions, model):
        message = "fake programming error"
        raise ValueError(message)

    with pytest.raises(ValueError, match="fake programming error"):
        run_decision_call(
            _live_spec(persist=False, spend_hook=Hook()),
            "text",
            client=FakeDecisionClient(handler=handler),
        )
    assert events == ["ValueError"]


@pytest.mark.parametrize(
    "invalid",
    [
        [],
        [Candidate("one", "one")],
        [Candidate("same", "one"), Candidate("same", "two")],
    ],
)
def test_ranking_rejects_missing_or_duplicate_candidates(invalid):
    with pytest.raises(ValueError, match="Candidate|Ranking|unique"):
        rank_candidates(invalid, "Best", client=FakeDecisionClient(), persist=False)


@pytest.mark.parametrize("method", ["score", "choice"])
def test_multi_candidate_confidence_threshold_filters_scores(method):
    def handler(data, qs, model):
        if method == "score":
            return {
                key: ScoreAnswer(4, {"0": 0.1, "4": 0.9}, level_count=5, confidence=0.1)
                for key in qs
            }
        return {
            "choice": ChoiceAnswer(
                "c0", {"c0": 0.9, "c1": 0.05, "c2": 0.05}, confidence=0.1
            )
        }

    result = rank_candidates(
        _candidates(),
        "Best",
        method=method,
        confidence_threshold=0.8,
        client=FakeDecisionClient(handler=handler),
        persist=False,
    )
    assert [r.id for r in result.ranked] == ["a", "b", "c"]
    assert all(r.score == 0 for r in result.ranked)


async def test_assistant_async_ranking_inherits_cache():
    fake = FakeDecisionClient(
        handler=lambda data, qs, model: {k: BinaryAnswer(0.8) for k in qs}
    )
    assistant = DecisionAssistant(
        kind="rank",
        questions=_live_spec().questions,
        persist=False,
        replay_cache={},
        client=fake,
    )
    first = await assistant.arank_candidates(_candidates(), "Best")
    second = await assistant.arank_candidates(_candidates(), "Best")
    assert first.ok and second.decision.replayed
    assert second.cost_usd == 0
    assert len(fake.calls) == 1


async def test_run_sync_propagates_worker_exception_and_cleanup(monkeypatch):
    from django.db import connections

    closed = []
    monkeypatch.setattr(connections, "close_all", lambda: closed.append(True))

    def handler(data, qs, model):
        message = "sync worker failure"
        raise ValueError(message)

    assistant = DecisionAssistant(
        kind="error",
        questions=_live_spec().questions,
        client=FakeDecisionClient(handler=handler),
        persist=False,
    )
    with pytest.raises(ValueError, match="sync worker failure"):
        assistant.run_sync("input")
    assert closed


def test_exact_reservation_tariff_cannot_be_lowered_by_telemetry_override():
    with override_settings(
        DJANGO_ERGO={
            "MODEL_PRICES": {DEFAULT_DECISIONS_MODEL: {"input": 0.001, "output": 0}}
        }
    ):
        from django_ergo.decisions import estimate_decision_cost

        assert estimate_decision_cost(DEFAULT_DECISIONS_MODEL, 1_000_000) == Decimal(
            "0.10"
        )
        amount = estimate_worst_case_cost_usd("story", _live_spec().questions)
        assert amount == Decimal(
            estimate_worst_case_input_tokens("story", _live_spec().questions)
        ) / Decimal(10_000_000)


def test_first_chunk_failure_identifies_chunk_and_full_request():
    fake = FakeDecisionClient(error_code=DecisionErrorCode.RATE_LIMITED)
    spec = DecisionSpec(
        kind="bulk",
        questions={"a": BinaryQuestion("A?"), "b": BinaryQuestion("B?")},
        max_questions_per_batch=1,
        persist=False,
    )
    result = run_decision_call(spec, "input", client=fake)
    assert result.error_message.startswith("Chunk 1 failed:")
    assert result.rubric_hash == spec.rubric_hash
    assert result.request_fingerprint == compute_request_fingerprint(
        "input", spec.questions
    )
    assert len(result.chunk_results) == 1
    assert len(fake.calls) == 1


@pytest.mark.django_db(transaction=True)
def test_unknown_usage_success_replay_preserves_original_hold():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=_wire(usage=False))

    spec = _live_spec()
    client = _mock_live(handler)
    first = run_decision_call(spec, "unknown usage story", client=client)
    assert first.ok and first.cost_usd is None
    hold = InferenceRequest.objects.get().reserved_usd
    with zero_cash_mode():
        replay = run_decision_call(spec, "unknown usage story", client=client)
    assert replay.ok and replay.replayed and replay.cost_usd == 0
    assert len(seen) == 1
    assert totals(InferenceRequest.objects.all(), period=ROLLING_7D) == (
        Decimal(0),
        hold,
    )
    assert set(CostObservation.objects.values_list("kind", flat=True)) == {
        "reservation",
        "unknown",
    }
