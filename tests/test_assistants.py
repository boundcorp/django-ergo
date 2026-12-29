"""Comprehensive offline ($0) tests for django_ergo.assistants."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from pydantic import BaseModel

from django_ergo.assistants import DEFAULT_MAX_VALIDATION_RETRIES
from django_ergo.assistants import MAX_VALIDATION_RETRIES
from django_ergo.assistants import Assistant
from django_ergo.assistants import DecisionAssistant
from django_ergo.assistants import SpendContext
from django_ergo.assistants import SpendDeniedError
from django_ergo.assistants import StructuredAssistant
from django_ergo.assistants import resolve_engine_spec
from django_ergo.conversation.engines.claude_api import ClaudeAPIEngine
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.structured import StructuredCallSpec
from django_ergo.conversation.structured import run_structured_call

User = get_user_model()


class Plan(BaseModel):
    title: str
    steps: list[str]


def _usage(inp=12, out=8):
    return SimpleNamespace(
        input_tokens=inp,
        output_tokens=out,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )


def _claude_text(text: str, stop: str = "end_turn"):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        stop_reason=stop,
        usage=_usage(),
    )


def _claude_tool(name: str, tool_input: dict, tool_id: str = "toolu_1"):
    return SimpleNamespace(
        content=[
            SimpleNamespace(type="tool_use", id=tool_id, name=name, input=tool_input)
        ],
        stop_reason="tool_use",
        usage=_usage(),
    )


class FakeClaudeClient:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.messages = self

    async def create(self, **kwargs):
        self.calls.append(json.loads(json.dumps(kwargs, default=str)))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _fake_engine(*responses, max_tokens: int = 512) -> ClaudeAPIEngine:
    engine = ClaudeAPIEngine(
        config={"model": "claude-sonnet-5-5", "max_tokens": max_tokens}
    )
    engine._client = FakeClaudeClient(*responses)
    return engine


# ---------------------------------------------------------------------------
# Cohesive Exports, Spec Construction, Tier/Model Resolution, Validation Bounds
# ---------------------------------------------------------------------------


def test_exports_and_declarative_subclassing():
    assert StructuredAssistant is Assistant
    assert DecisionAssistant is not None

    class Planner(Assistant):
        kind = "planner"
        instructions = "Plan concisely."
        output = Plan
        tier = "medium"
        max_tokens = 1500
        max_validation_retries = 3

    planner = Planner()
    spec = planner.spec
    assert isinstance(spec, StructuredCallSpec)
    assert spec.kind == "planner"
    assert spec.system_prompt == "Plan concisely."
    assert spec.response_model is Plan
    assert spec.max_tokens == 1500
    assert spec.max_validation_retries == 3

    derived = planner.build_spec(max_tokens=900, max_validation_retries=1)
    assert derived.max_tokens == 900
    assert derived.max_validation_retries == 1


def test_model_and_tier_resolution():
    spec_google = resolve_engine_spec(model="gemini-2.5-flash", max_tokens=2048)
    assert spec_google is not None
    assert spec_google.engine_type == "google"
    assert spec_google.config == {"model": "gemini-2.5-flash", "max_tokens": 2048}

    spec_claude = resolve_engine_spec(model="claude/claude-sonnet-5-5")
    assert spec_claude is not None
    assert spec_claude.engine_type == "claude"
    assert spec_claude.config["model"] == "claude-sonnet-5-5"

    spec_openai = resolve_engine_spec(model="gpt-6-luna")
    assert spec_openai is not None
    assert spec_openai.engine_type == "openai"

    spec_tier = resolve_engine_spec(tier="small")
    assert spec_tier is not None
    assert spec_tier.engine_type == "google"

    # Tier aliases ("low" -> "small", "high" -> "large")
    assert resolve_engine_spec(tier="low") == spec_tier
    assert resolve_engine_spec(tier="auto/high").engine_type == "claude"

    with override_settings(
        DJANGO_ERGO={"ASSISTANT_TIER_MODELS": {"small": "openai/gpt-6-luna"}}
    ):
        custom = resolve_engine_spec(tier="small")
        assert custom is not None
        assert custom.engine_type == "openai"
        assert custom.config["model"] == "gpt-6-luna"

    with pytest.raises(ValueError, match="Unknown assistant tier"):
        resolve_engine_spec(tier="mythical")


def test_validation_retry_and_max_tokens_bounds():
    a = Assistant(kind="test", output=Plan)
    assert a.max_validation_retries == DEFAULT_MAX_VALIDATION_RETRIES

    with pytest.raises(ValueError, match="max_validation_retries"):
        Assistant(kind="test", output=Plan, max_validation_retries=-1)

    with pytest.raises(ValueError, match="max_validation_retries"):
        Assistant(
            kind="test", output=Plan, max_validation_retries=MAX_VALIDATION_RETRIES + 1
        )

    with pytest.raises(ValueError, match="max_validation_retries"):
        Assistant(kind="test", output=Plan, max_validation_retries=True)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="max_tokens"):
        Assistant(kind="test", output=Plan, max_tokens=0)


# ---------------------------------------------------------------------------
# Sync .run(), Async .arun(), Running-Loop Guard, max_tokens Propagation
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_assistant_sync_run_and_max_tokens_propagation_on_explicit_engine():
    user = User.objects.create_user(username="sync-assistant-user", password="pw")
    engine = _fake_engine(
        _claude_tool("submit_output", {"title": "Ship", "steps": ["Build", "Test"]}),
        max_tokens=256,
    )
    assistant = Assistant(
        kind="sync_planner",
        instructions="Return a plan.",
        output=Plan,
        max_tokens=4096,
    )

    result = assistant.run("Plan release", user=user, engine=engine)
    assert result.ok is True
    assert result.parsed == Plan(title="Ship", steps=["Build", "Test"])
    # Engine received spec.max_tokens during the call and was cleanly restored after.
    assert engine._client.calls[0]["max_tokens"] == 4096
    assert engine.max_tokens == 256


@pytest.mark.django_db(transaction=True)
async def test_assistant_arun_and_running_loop_guard():
    engine = _fake_engine(
        _claude_tool("submit_output", {"title": "Async Plan", "steps": ["One"]})
    )
    assistant = Assistant(kind="async_planner", output=Plan)

    with pytest.raises(RuntimeError, match=r"await assistant\.arun"):
        assistant.run("Should fail inside loop", engine=engine)

    result = await assistant.arun("Plan async", engine=engine)
    assert result.ok is True
    assert result.parsed == Plan(title="Async Plan", steps=["One"])


# ---------------------------------------------------------------------------
# Bounded Validation Retry Cap (response_model & output_parser)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_bounded_validation_retries_stops_early_for_response_model():
    # Give the engine 5 invalid responses, max_turns=10, but max_validation_retries=1.
    # It should stop after 2 attempts (initial attempt + 1 retry), NOT 10 turns!
    bad = {"title": 123}  # missing required 'steps'
    engine = _fake_engine(
        _claude_tool("submit_output", bad, "t1"),
        _claude_tool("submit_output", bad, "t2"),
        _claude_tool("submit_output", bad, "t3"),
    )
    assistant = Assistant(
        kind="strict_planner",
        output=Plan,
        max_turns=10,
        max_validation_retries=1,
    )
    result = await assistant.arun("Make a plan", engine=engine)

    assert result.ok is False
    assert result.status == StructuredCallStatus.FAILED
    assert result.call.error_category == "validation"
    assert result.call.turns_used == 2
    assert len(engine._client.calls) == 2


@pytest.mark.django_db(transaction=True)
async def test_bounded_validation_retries_stops_early_for_output_parser():
    engine = _fake_engine(
        _claude_text("not json 1"),
        _claude_text("not json 2"),
    )
    assistant = Assistant(
        kind="strict_json",
        output_parser=json.loads,
        max_turns=8,
        max_validation_retries=0,
    )
    result = await assistant.arun("Return JSON", engine=engine)

    assert result.ok is False
    assert result.status == StructuredCallStatus.FAILED
    assert result.call.error_category == "validation"
    assert result.call.turns_used == 1
    assert len(engine._client.calls) == 1


# ---------------------------------------------------------------------------
# SpendHook Lifecycle on Assistant (Allow, Deny, Error)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_assistant_spend_hook_allow_and_deny():
    log_events: list[tuple] = []

    class RecordingHook:
        def __init__(self, *, allow: bool = True):
            self.allow = allow

        def before_call(self, ctx: SpendContext):
            log_events.append(("before", ctx.kind, ctx.surface, ctx.model))
            if not self.allow:
                msg = "Monthly budget exhausted"
                raise SpendDeniedError(msg)
            return "tok_abc"

        def after_call(self, ctx: SpendContext, result):
            log_events.append(("after", ctx.reservation, result.ok))

        def on_error(self, ctx: SpendContext, error: BaseException):
            log_events.append(("error", type(error).__name__))

    engine = _fake_engine(
        _claude_tool("submit_output", {"title": "OK", "steps": ["a"]})
    )
    assistant = Assistant(
        kind="metered_planner",
        output=Plan,
        spend_hook=RecordingHook(allow=True),
    )
    res = await assistant.arun("Go", engine=engine)
    assert res.ok is True
    assert log_events == [
        ("before", "metered_planner", "assistant", "claude-sonnet-5-5"),
        ("after", "tok_abc", True),
    ]

    # Denied call must NOT invoke engine and must persist a failed StructuredCall row.
    log_events.clear()
    engine_unused = _fake_engine(
        _claude_tool("submit_output", {"title": "Never", "steps": []})
    )
    denied_res = await assistant.arun(
        "Blocked",
        engine=engine_unused,
        spend_hook=RecordingHook(allow=False),
    )
    assert denied_res.ok is False
    assert denied_res.status == StructuredCallStatus.FAILED
    assert denied_res.call.error_category == "spend"
    assert "Monthly budget exhausted" in denied_res.error
    assert len(engine_unused._client.calls) == 0
    assert await StructuredCall.objects.filter(pk=denied_res.call.pk).aexists()


# ---------------------------------------------------------------------------
# Backward Compatibility of StructuredCallSpec / run_structured_call
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_legacy_structured_call_spec_remains_backward_compatible():
    engine = _fake_engine(
        _claude_tool("submit_output", {"title": "Legacy", "steps": ["Keep working"]})
    )
    spec = StructuredCallSpec(
        kind="legacy_caller",
        system_prompt="Be concise.",
        response_model=Plan,
        max_turns=3,
    )
    assert spec.max_validation_retries is None
    result = await run_structured_call(spec, "Do legacy thing", engine=engine)
    assert result.ok is True
    assert result.parsed == Plan(title="Legacy", steps=["Keep working"])
