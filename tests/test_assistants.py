"""Comprehensive offline ($0) tests for django_ergo.assistants."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from pydantic import BaseModel

from django_ergo.assistants import DEFAULT_MAX_VALIDATION_RETRIES
from django_ergo.assistants import MAX_VALIDATION_RETRIES
from django_ergo.assistants import Assistant
from django_ergo.assistants import FunctionToolkit
from django_ergo.assistants import SpendCheckResult
from django_ergo.assistants import SpendContext
from django_ergo.assistants import SpendDeniedError
from django_ergo.assistants import SpendRecord
from django_ergo.assistants import StructuredAssistant
from django_ergo.assistants import is_zero_cash_mode
from django_ergo.assistants import resolve_engine_spec
from django_ergo.assistants import tool
from django_ergo.assistants import zero_cash_mode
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

    def with_options(self, **_kwargs):
        return self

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
# Exports, Spec Construction, Tier/Model Resolution, Validation Bounds
# ---------------------------------------------------------------------------


def test_exports_and_declarative_subclassing():
    assert StructuredAssistant is Assistant
    assert is_zero_cash_mode() is False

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
# Sync .run()/.revise(), Async .arun()/.arevise(), Loop Guard, max_tokens
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_assistant_sync_run_revise_and_max_tokens_propagation_on_explicit_engine():
    user = User.objects.create_user(username="sync-assistant-user", password="pw")
    engine = _fake_engine(
        _claude_tool("submit_output", {"title": "Ship", "steps": ["Build", "Test"]}),
        _claude_tool("submit_output", {"title": "Ship v2", "steps": ["Build"]}),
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

    revised = assistant.revise(result.call, "Drop Test step", engine=engine)
    assert revised.ok is True
    assert revised.parsed == Plan(title="Ship v2", steps=["Build"])
    assert revised.call.parent_id == result.call.pk
    assert engine._client.calls[1]["max_tokens"] == 4096
    assert engine.max_tokens == 256


@pytest.mark.django_db(transaction=True)
async def test_assistant_arun_arevise_and_running_loop_sync_safety():
    engine = _fake_engine(
        _claude_tool("submit_output", {"title": "Sync In Loop", "steps": ["Zero"]}),
        _claude_tool("submit_output", {"title": "Async Plan", "steps": ["One"]}),
        _claude_tool("submit_output", {"title": "Sync Revise", "steps": ["One-B"]}),
        _claude_tool("submit_output", {"title": "Async Plan 2", "steps": ["Two"]}),
    )
    assistant = Assistant(kind="async_planner", output=Plan)

    # Sync .run() / .run_sync() safely bridge when called inside a running loop.
    sync_in_loop = assistant.run("Works inside running loop", engine=engine)
    assert sync_in_loop.ok is True
    assert sync_in_loop.parsed == Plan(title="Sync In Loop", steps=["Zero"])

    result = await assistant.arun("Plan async", engine=engine)
    assert result.ok is True
    assert result.parsed == Plan(title="Async Plan", steps=["One"])

    # Sync .revise() / .revise_sync() also bridge cleanly inside a running loop.
    sync_revised = assistant.revise(result.call, "Revise in loop", engine=engine)
    assert sync_revised.ok is True
    assert sync_revised.parsed == Plan(title="Sync Revise", steps=["One-B"])

    revised = await assistant.arevise(result.call, "Update step", engine=engine)
    assert revised.ok is True
    assert revised.parsed == Plan(title="Async Plan 2", steps=["Two"])


# ---------------------------------------------------------------------------
# Bot-Free Toolkits inside Assistant
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_assistant_with_bot_free_function_toolkit_sync_and_async_tools():
    seen: list[str] = []

    @tool(description="Look up a release tag")
    def lookup_tag(service: str) -> str:
        seen.append(f"sync:{service}")
        return f"{service}-v2.1"

    @tool(description="Fetch rollout checklist asynchronously")
    async def fetch_checks(tag: str) -> list[str]:
        seen.append(f"async:{tag}")
        return [f"verify-{tag}"]

    kit = FunctionToolkit([lookup_tag, fetch_checks])
    engine = _fake_engine(
        _claude_tool("lookup_tag", {"service": "api"}, "t1"),
        _claude_tool("fetch_checks", {"tag": "api-v2.1"}, "t2"),
        _claude_tool(
            "submit_output",
            {"title": "Rollout api-v2.1", "steps": ["verify-api-v2.1"]},
            "t3",
        ),
    )
    assistant = Assistant(
        kind="tooled_planner",
        instructions="Use tools then submit output.",
        output=Plan,
        toolkits=[kit],
    )
    result = await assistant.arun("Plan rollout for api", engine=engine)
    assert result.ok is True
    assert result.parsed == Plan(title="Rollout api-v2.1", steps=["verify-api-v2.1"])
    assert seen == ["sync:api", "async:api-v2.1"]


# ---------------------------------------------------------------------------
# Bounded Validation Retry Cap (response_model & output_parser)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_bounded_validation_retries_stops_early_for_response_model():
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
# SpendHook Lifecycle (SpendCheckResult, SpendRecord, Allow, Deny, Error)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_assistant_spend_hook_allow_deny_and_spend_record():
    log_events: list[tuple] = []
    captured_records: list[SpendRecord] = []

    class RecordingHook:
        def __init__(self, *, allow: bool = True, use_check_result: bool = False):
            self.allow = allow
            self.use_check_result = use_check_result

        def before_call(self, ctx: SpendContext):
            log_events.append(("before", ctx.kind, ctx.surface, ctx.model))
            if self.use_check_result:
                if not self.allow:
                    return SpendCheckResult(
                        allowed=False, reason="Weekly cap hit via SpendCheckResult"
                    )
                return SpendCheckResult(allowed=True, reservation="res_check_1")
            if not self.allow:
                msg = "Monthly budget exhausted"
                raise SpendDeniedError(msg)
            return "tok_abc"

        def after_call(self, ctx: SpendContext, result):
            assert isinstance(ctx.record, SpendRecord)
            captured_records.append(ctx.record)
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
    assert captured_records[0].kind == "metered_planner"
    assert captured_records[0].ok is True
    assert captured_records[0].input_tokens == 12
    assert captured_records[0].output_tokens == 8

    # SpendCheckResult(allowed=True)
    log_events.clear()
    engine_ok2 = _fake_engine(
        _claude_tool("submit_output", {"title": "OK2", "steps": ["b"]})
    )
    res2 = await assistant.arun(
        "Go 2",
        engine=engine_ok2,
        spend_hook=RecordingHook(allow=True, use_check_result=True),
    )
    assert res2.ok is True
    assert log_events[-1] == ("after", "res_check_1", True)

    # SpendCheckResult(allowed=False) refuses before engine call.
    log_events.clear()
    engine_unused = _fake_engine(
        _claude_tool("submit_output", {"title": "Never", "steps": []})
    )
    denied_check = await assistant.arun(
        "Blocked by result",
        engine=engine_unused,
        spend_hook=RecordingHook(allow=False, use_check_result=True),
    )
    assert denied_check.ok is False
    assert denied_check.call.error_category == "spend"
    assert "Weekly cap hit via SpendCheckResult" in denied_check.error
    assert len(engine_unused._client.calls) == 0

    # Raising SpendDeniedError refuses before engine call and persists FAILED row.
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


@pytest.mark.django_db(transaction=True)
async def test_assistant_refuses_dispatch_under_zero_cash_mode():
    engine = _fake_engine(
        _claude_tool("submit_output", {"title": "Never", "steps": []})
    )
    assistant = Assistant(kind="zero_cash_planner", output=Plan)
    with zero_cash_mode():
        assert is_zero_cash_mode() is True
        result = await assistant.arun("Should not call model", engine=engine)
    assert is_zero_cash_mode() is False
    assert result.ok is False
    assert result.status == StructuredCallStatus.FAILED
    assert "Zero-cash mode" in result.error
    assert len(engine._client.calls) == 0


# ---------------------------------------------------------------------------
# Backward Compatibility & pgvector Import Hygiene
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


def test_core_assistants_toolkit_spend_guard_and_costs_do_not_import_pgvector():
    script = """
import importlib.abc
import sys

class BlockPgvector(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'pgvector' or fullname.startswith('pgvector.'):
            raise AssertionError('Unexpected pgvector import: ' + fullname)

sys.meta_path.insert(0, BlockPgvector())
from django.conf import settings
settings.configure(
    INSTALLED_APPS=['django.contrib.auth', 'django.contrib.contenttypes'],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    SECRET_KEY='test-only',
)
import django
django.setup()

import django_ergo.assistants
import django_ergo.conversation.toolkit
import django_ergo.conversation.spend_guard
import django_ergo.costs
import django_ergo.costs.types

assert django_ergo.assistants.Assistant is django_ergo.assistants.StructuredAssistant
assert not django_ergo.assistants.is_zero_cash_mode()
"""
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        cwd=tempfile.gettempdir(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_spend_record_fields_default_cleanly():
    ctx = SpendContext(kind="k", surface="assistant", model="gemini-2.5-flash")
    fake_res = SimpleNamespace(
        ok=True,
        call=SimpleNamespace(
            pk="abc",
            status="completed",
            model_name="gemini-2.5-flash",
            input_tokens=10,
            output_tokens=5,
            cache_creation_input_tokens=2,
            cache_read_input_tokens=3,
            reasoning_tokens=1,
            cost_usd=Decimal("0.001"),
        ),
    )
    rec = SpendRecord.from_structured_result(ctx, fake_res)
    assert rec.cost_usd == Decimal("0.001")
    assert rec.cache_creation_input_tokens == 2
    assert rec.cache_read_input_tokens == 3
    assert rec.reasoning_tokens == 1
