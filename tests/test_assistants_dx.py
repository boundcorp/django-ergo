"""Comprehensive offline ($0) tests for PR 1A Storytime DX Addendum features."""

from __future__ import annotations

import base64
import contextvars
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from django.contrib.auth import get_user_model
from pydantic import BaseModel

from django_ergo.assistants import Assistant
from django_ergo.assistants import AttemptTelemetry
from django_ergo.assistants import FunctionToolkit
from django_ergo.assistants import MediaPart
from django_ergo.assistants import SpendContext
from django_ergo.assistants import SpendHook
from django_ergo.assistants import SpendRecord
from django_ergo.assistants import UncertainTransportError
from django_ergo.assistants import is_zero_cash_mode
from django_ergo.assistants import resolve_engine_spec
from django_ergo.assistants import tool
from django_ergo.assistants import zero_cash_mode
from django_ergo.conversation import structured
from django_ergo.conversation.engines import google_api
from django_ergo.conversation.engines import google_wire as wire
from django_ergo.conversation.engines.claude_api import ClaudeAPIEngine
from django_ergo.conversation.engines.google_api import GoogleAPIEngine
from django_ergo.conversation.engines.google_errors import QuotaExhaustedError
from django_ergo.conversation.engines.google_errors import RateLimitError
from django_ergo.conversation.structured import (
    AttemptTelemetry as StructuredAttemptTelemetry,
)
from django_ergo.conversation.structured import MediaPart as StructuredMediaPart
from django_ergo.conversation.structured import StructuredCallSpec
from django_ergo.conversation.structured import (
    UncertainTransportError as StructuredUncertainTransportError,
)

User = get_user_model()
KEY = "test-gemini-dx-key"


class Plan(BaseModel):
    title: str
    steps: list[str]


class Summary(BaseModel):
    headline: str
    score: int


def _claude_usage(inp=15, out=7, cache_create=0, cache_read=4):
    return SimpleNamespace(
        input_tokens=inp,
        output_tokens=out,
        cache_creation_input_tokens=cache_create,
        cache_read_input_tokens=cache_read,
    )


def _claude_tool(  # noqa: PLR0913
    name: str,
    tool_input: dict,
    tool_id: str = "toolu_1",
    *,
    msg_id: str = "msg_test_1",
    inp: int = 15,
    out: int = 7,
    cache_read: int = 4,
):
    return SimpleNamespace(
        id=msg_id,
        content=[
            SimpleNamespace(type="tool_use", id=tool_id, name=name, input=tool_input)
        ],
        stop_reason="tool_use",
        usage=_claude_usage(inp=inp, out=out, cache_read=cache_read),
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


def _fake_claude(*responses, **config_overrides) -> ClaudeAPIEngine:
    cfg = {"model": "claude-sonnet-5-5", "max_tokens": 512, **config_overrides}
    engine = ClaudeAPIEngine(config=cfg)
    engine._client = FakeClaudeClient(*responses)
    return engine


def _google_candidate(
    parts: list[dict],
    *,
    finish: str = "STOP",
    usage: dict | None = None,
    response_id: str = "resp_google_1",
) -> dict:
    return {
        "responseId": response_id,
        "candidates": [
            {"content": {"role": "model", "parts": parts}, "finishReason": finish}
        ],
        "usageMetadata": usage
        or {
            "promptTokenCount": 120,
            "cachedContentTokenCount": 20,
            "candidatesTokenCount": 30,
            "thoughtsTokenCount": 10,
            "totalTokenCount": 160,
        },
        "modelVersion": "gemini-2.5-flash",
    }


class GoogleRecorder:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, httpx.Response):
            return item
        return httpx.Response(200, json=item)

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(req.content) for req in self.requests]


@pytest.fixture
def mock_google(monkeypatch):
    def install(*responses) -> GoogleRecorder:
        rec = GoogleRecorder(*responses)
        monkeypatch.setattr(google_api, "_transport", lambda: httpx.MockTransport(rec))
        return rec

    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    return install


# ---------------------------------------------------------------------------
# Exports & Import Hygiene
# ---------------------------------------------------------------------------


def test_dx_types_exported_from_both_assistants_and_structured():
    assert AttemptTelemetry is StructuredAttemptTelemetry
    assert MediaPart is StructuredMediaPart
    assert UncertainTransportError is StructuredUncertainTransportError


def test_dx_exports_do_not_import_pgvector():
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

from django_ergo.assistants import (
    Assistant,
    AttemptTelemetry,
    MediaPart,
    SpendHook,
    UncertainTransportError,
)
assert hasattr(SpendHook, 'on_uncertain_error')
assert MediaPart(data=b'abc', mime_type='image/png').mime_type == 'image/png'
assert AttemptTelemetry(attempt_number=1, kind='initial').kind == 'initial'
assert issubclass(UncertainTransportError, RuntimeError)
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


# ---------------------------------------------------------------------------
# Requirement 1: run_sync() / revise_sync() safe in WSGI, Celery, and ASGI
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_run_sync_and_revise_sync_from_synchronous_context():
    user = User.objects.create_user(username="wsgi-user", password="pw")
    engine = _fake_claude(
        _claude_tool("submit_output", {"title": "WSGI", "steps": ["Step 1"]}),
        _claude_tool("submit_output", {"title": "WSGI v2", "steps": ["Step 2"]}),
    )
    assistant = Assistant(kind="wsgi_planner", output=Plan)

    first = assistant.run_sync("Initial", user=user, engine=engine)
    assert first.ok is True
    assert first.parsed == Plan(title="WSGI", steps=["Step 1"])

    revised = assistant.revise_sync(first.call, "Update", engine=engine)
    assert revised.ok is True
    assert revised.parsed == Plan(title="WSGI v2", steps=["Step 2"])
    assert revised.call.parent_id == first.call.pk


@pytest.mark.django_db(transaction=True)
async def test_run_sync_in_running_event_loop_propagates_contextvars_and_closes_db(
    monkeypatch,
):
    from django.db import connections

    custom_var: contextvars.ContextVar[str] = contextvars.ContextVar(
        "test_dx_trace_id", default=""
    )
    seen_in_tool: list[tuple[str, bool]] = []
    seen_in_hook: list[str] = []
    close_all_calls: list[bool] = []

    orig_close_all = connections.close_all

    def tracked_close_all():
        close_all_calls.append(True)
        return orig_close_all()

    monkeypatch.setattr(connections, "close_all", tracked_close_all)

    @tool(description="Read active context vars")
    def read_ctx() -> str:
        seen_in_tool.append((custom_var.get(), is_zero_cash_mode()))
        return custom_var.get()

    class CtxHook:
        def before_call(self, ctx: SpendContext):
            seen_in_hook.append(f"before:{custom_var.get()}")
            return "res_ctx"

        def after_call(self, ctx: SpendContext, result):
            seen_in_hook.append(f"after:{custom_var.get()}:{len(ctx.attempts)}")

        def on_error(self, ctx: SpendContext, error: BaseException):
            seen_in_hook.append(f"error:{type(error).__name__}")

    engine = _fake_claude(
        _claude_tool("read_ctx", {}, "t1"),
        _claude_tool("submit_output", {"title": "ASGI Safe", "steps": ["OK"]}, "t2"),
        _claude_tool("submit_output", {"title": "ASGI Revised", "steps": ["OK2"]}),
    )
    assistant = Assistant(
        kind="asgi_sync_planner",
        output=Plan,
        toolkits=[FunctionToolkit([read_ctx])],
        spend_hook=CtxHook(),
    )

    token = custom_var.set("req-trace-99")
    try:
        res = assistant.run_sync("Run inside running event loop", engine=engine)
        rev = assistant.revise_sync(res.call, "Revise inside loop", engine=engine)
    finally:
        custom_var.reset(token)

    assert res.ok is True
    assert res.parsed == Plan(title="ASGI Safe", steps=["OK"])
    assert rev.ok is True
    assert rev.parsed == Plan(title="ASGI Revised", steps=["OK2"])
    assert seen_in_tool == [("req-trace-99", False)]
    assert seen_in_hook == [
        "before:req-trace-99",
        "after:req-trace-99:2",
        "before:req-trace-99",
        "after:req-trace-99:1",
    ]
    # Dedicated worker thread cleaned up Django DB connections for each call.
    assert len(close_all_calls) >= 2


@pytest.mark.django_db(transaction=True)
async def test_run_sync_in_running_loop_propagates_zero_cash_mode():
    engine = _fake_claude(
        _claude_tool("submit_output", {"title": "Never", "steps": []})
    )
    assistant = Assistant(kind="zero_cash_asgi", output=Plan)

    with zero_cash_mode():
        result = assistant.run_sync("Must be blocked", engine=engine)

    assert result.ok is False
    assert "Zero-cash mode" in result.error
    assert len(engine._client.calls) == 0


@pytest.mark.django_db(transaction=True)
async def test_run_sync_in_running_loop_propagates_exceptions_and_closes_db(
    monkeypatch,
):
    from django.db import connections

    closed: list[bool] = []
    orig_close_all = connections.close_all

    def tracked_close_all():
        closed.append(True)
        return orig_close_all()

    monkeypatch.setattr(connections, "close_all", tracked_close_all)

    engine = _fake_claude(UncertainTransportError("read timed out after send"))
    assistant = Assistant(kind="asgi_error", output=Plan)

    with pytest.raises(UncertainTransportError, match="read timed out after send"):
        assistant.run_sync("Trigger uncertain error", engine=engine)

    assert len(closed) >= 1


# ---------------------------------------------------------------------------
# Requirement 2: UncertainTransportError + on_uncertain_error + ZERO auto-retry
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_uncertain_transport_error_zero_retry_and_hook_dispatch(monkeypatch):
    monkeypatch.setattr(structured, "RETRY_DELAYS", (0, 0, 0))
    events: list[tuple] = []

    class UncertainAwareHook:
        def before_call(self, ctx: SpendContext):
            events.append(("before", ctx.kind))
            return "res_uncertain_1"

        def after_call(self, ctx: SpendContext, result):
            events.append(("after", result.ok))

        def on_error(self, ctx: SpendContext, error: BaseException):
            events.append(("on_error", type(error).__name__))

        async def on_uncertain_error(self, ctx: SpendContext, error: BaseException):
            events.append(
                (
                    "on_uncertain_error",
                    type(error).__name__,
                    ctx.reservation,
                    len(ctx.attempts),
                    ctx.attempts[0].kind,
                    ctx.attempts[0].succeeded,
                )
            )

    engine = _fake_claude(
        UncertainTransportError("connection dropped mid-body", status_code=504),
        _claude_tool("submit_output", {"title": "Never reached", "steps": []}),
    )
    assistant = Assistant(
        kind="uncertain_test",
        output=Plan,
        max_validation_retries=2,
        spend_hook=UncertainAwareHook(),
    )

    with pytest.raises(UncertainTransportError) as exc_info:
        await assistant.arun("Charge uncertain", engine=engine)

    # ZERO automatic retry — exactly 1 engine call.
    assert len(engine._client.calls) == 1
    assert len(exc_info.value.attempts) == 1
    assert exc_info.value.attempts[0].kind == "initial"
    assert exc_info.value.attempts[0].succeeded is False
    assert exc_info.value.attempts[0].error_type == "UncertainTransportError"
    assert exc_info.value.attempts[0].status_code == 504
    assert events == [
        ("before", "uncertain_test"),
        (
            "on_uncertain_error",
            "UncertainTransportError",
            "res_uncertain_1",
            1,
            "initial",
            False,
        ),
    ]


@pytest.mark.django_db(transaction=True)
async def test_uncertain_error_falls_back_to_on_error(monkeypatch):
    monkeypatch.setattr(structured, "RETRY_DELAYS", (0, 0))
    fallback_events: list[tuple] = []

    class LegacyHookOnlyOnError:
        def before_call(self, ctx: SpendContext):
            return "res_legacy"

        def after_call(self, ctx: SpendContext, result):
            fallback_events.append(("after",))

        def on_error(self, ctx: SpendContext, error: BaseException):
            fallback_events.append(("on_error", type(error).__name__, ctx.reservation))

    engine = _fake_claude(UncertainTransportError("ambiguous timeout"))
    assistant = Assistant(
        kind="legacy_hook_fallback",
        output=Plan,
        spend_hook=LegacyHookOnlyOnError(),
    )

    with pytest.raises(UncertainTransportError):
        await assistant.arun("Go", engine=engine)

    assert len(engine._client.calls) == 1
    assert fallback_events == [
        ("on_error", "UncertainTransportError", "res_legacy"),
    ]

    # Hook implementing SpendHook protocol default on_uncertain_error also falls back.
    proto_events: list[tuple] = []

    class SubclassHook(SpendHook):
        def before_call(self, ctx: SpendContext):
            return "res_sub"

        def after_call(self, ctx: SpendContext, result):
            proto_events.append(("after",))

        def on_error(self, ctx: SpendContext, error: BaseException):
            proto_events.append(("on_error", type(error).__name__))

    with pytest.raises(UncertainTransportError):
        await Assistant(
            kind="subclass_hook",
            output=Plan,
            spend_hook=SubclassHook(),
        ).arun("Go", engine=_fake_claude(UncertainTransportError("dropped")))
    assert proto_events == [("on_error", "UncertainTransportError")]


@pytest.mark.django_db(transaction=True)
async def test_ordinary_errors_call_on_error_not_on_uncertain_error(monkeypatch):
    ordinary_events: list[tuple] = []

    class BothHooks:
        def before_call(self, ctx: SpendContext):
            return "res_ord"

        def after_call(self, ctx: SpendContext, result):
            ordinary_events.append(("after",))

        def on_error(self, ctx: SpendContext, error: BaseException):
            ordinary_events.append(("on_error", type(error).__name__))

        def on_uncertain_error(self, ctx: SpendContext, error: BaseException):
            ordinary_events.append(("on_uncertain_error", type(error).__name__))

    async def boom(*_args, **_kwargs):
        msg = "unexpected setup crash"
        raise RuntimeError(msg)

    monkeypatch.setattr(structured, "run_structured_call", boom)
    with pytest.raises(RuntimeError, match="unexpected setup crash"):
        await Assistant(
            kind="ordinary_error",
            output=Plan,
            spend_hook=BothHooks(),
        ).arun("Go", engine=_fake_claude())

    assert ordinary_events == [("on_error", "RuntimeError")]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "exc_to_raise",
    [
        httpx.ReadTimeout("read timed out after request dispatch"),
        httpx.RemoteProtocolError("server disconnected mid-response"),
    ],
)
async def test_google_read_timeout_and_remote_protocol_error_become_uncertain_with_zero_retry(
    mock_google, monkeypatch, exc_to_raise
):
    monkeypatch.setattr(structured, "RETRY_DELAYS", (0, 0, 0))
    rec = mock_google(
        exc_to_raise,
        _google_candidate(
            [
                {
                    "functionCall": {
                        "name": "submit_output",
                        "args": {"title": "Never", "steps": []},
                    }
                }
            ]
        ),
    )
    uncertain_calls: list[UncertainTransportError] = []

    class Hook:
        def before_call(self, ctx: SpendContext):
            return "res"

        def after_call(self, ctx: SpendContext, result):
            pytest.fail("after_call should not run on uncertain error")

        def on_error(self, ctx: SpendContext, error: BaseException):
            pytest.fail("on_uncertain_error should be preferred")

        def on_uncertain_error(self, ctx: SpendContext, error: BaseException):
            assert isinstance(error, UncertainTransportError)
            uncertain_calls.append(error)

    engine = GoogleAPIEngine({"model": "gemini-2.5-flash", "max_tokens": 512})
    assistant = Assistant(kind="google_uncertain", output=Plan, spend_hook=Hook())

    with pytest.raises(UncertainTransportError):
        await assistant.arun("Trigger transport uncertainty", engine=engine)

    assert len(rec.requests) == 1
    assert len(uncertain_calls) == 1
    assert uncertain_calls[0].provider == "google"
    assert uncertain_calls[0].model == "gemini-2.5-flash"


# ---------------------------------------------------------------------------
# Requirement 3: Per-attempt telemetry (transport retries vs schema repair)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_per_attempt_telemetry_distinguishes_429_503_transport_retries_and_schema_repair(
    mock_google, monkeypatch
):
    monkeypatch.setattr(structured, "RETRY_DELAYS", (0, 0, 0))

    rec = mock_google(
        # Attempt 1: 503 OverloadedError (initial fails -> triggers transport retry)
        httpx.Response(
            503,
            json={"error": {"code": 503, "status": "UNAVAILABLE", "message": "busy"}},
        ),
        # Attempt 2: 429 RateLimitError (transport retry fails -> triggers transport retry)
        httpx.Response(
            429,
            json={
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": "rate limit",
                }
            },
        ),
        # Attempt 3: succeeds at transport layer, but submits INVALID schema (missing steps)
        _google_candidate(
            [
                {
                    "functionCall": {
                        "name": "submit_output",
                        "args": {"title": "Broken"},
                    }
                }
            ],
            usage={
                "promptTokenCount": 130,
                "cachedContentTokenCount": 30,
                "candidatesTokenCount": 20,
                "thoughtsTokenCount": 15,
                "totalTokenCount": 165,
            },
            response_id="resp-attempt-3",
        ),
        # Attempt 4: schema-repair retry succeeds with valid Plan
        _google_candidate(
            [
                {
                    "functionCall": {
                        "name": "submit_output",
                        "args": {"title": "Fixed", "steps": ["Step A"]},
                    }
                }
            ],
            usage={
                "promptTokenCount": 190,
                "cachedContentTokenCount": 40,
                "candidatesTokenCount": 25,
                "thoughtsTokenCount": 10,
                "totalTokenCount": 225,
            },
            response_id="resp-attempt-4",
        ),
    )

    captured_ctx: list[SpendContext] = []

    class TelemetryHook:
        def before_call(self, ctx: SpendContext):
            return "res_tel_1"

        def after_call(self, ctx: SpendContext, result):
            captured_ctx.append(ctx)

        def on_error(self, ctx: SpendContext, error: BaseException):
            pytest.fail(f"Unexpected error: {error}")

    engine = GoogleAPIEngine({"model": "gemini-2.5-flash", "max_tokens": 512})
    assistant = Assistant(
        kind="telemetry_planner",
        output=Plan,
        max_validation_retries=2,
        spend_hook=TelemetryHook(),
    )

    result = await assistant.arun("Plan carefully", engine=engine)

    assert result.ok is True
    assert result.parsed == Plan(title="Fixed", steps=["Step A"])
    assert len(rec.requests) == 4
    assert len(captured_ctx) == 1

    ctx = captured_ctx[0]
    assert isinstance(ctx.record, SpendRecord)
    assert result.attempts == ctx.attempts == ctx.record.attempts
    assert len(result.attempts) == 4

    a1, a2, a3, a4 = result.attempts
    assert (
        a1.attempt_number,
        a1.kind,
        a1.succeeded,
        a1.error_type,
        a1.status_code,
    ) == (
        1,
        "initial",
        False,
        "OverloadedError",
        503,
    )
    assert (
        a2.attempt_number,
        a2.kind,
        a2.succeeded,
        a2.error_type,
        a2.status_code,
    ) == (
        2,
        "transport_retry",
        False,
        "RateLimitError",
        429,
    )
    assert (a3.attempt_number, a3.kind, a3.succeeded, a3.receipt) == (
        3,
        "transport_retry",
        True,
        "resp-attempt-3",
    )
    assert (
        a3.provider,
        a3.model,
        a3.input_tokens,
        a3.output_tokens,
        a3.cached_tokens,
        a3.thinking_tokens,
    ) == ("google", "gemini-2.5-flash", 100, 35, 30, 15)

    assert (a4.attempt_number, a4.kind, a4.succeeded, a4.receipt) == (
        4,
        "schema_repair",
        True,
        "resp-attempt-4",
    )
    assert (
        a4.provider,
        a4.model,
        a4.input_tokens,
        a4.output_tokens,
        a4.cached_tokens,
        a4.thinking_tokens,
    ) == ("google", "gemini-2.5-flash", 150, 35, 40, 10)

    # Aggregate token counts cover BOTH the failed-validation attempt and schema-repair attempt.
    assert ctx.record.input_tokens == 100 + 150
    assert ctx.record.output_tokens == 35 + 35
    assert ctx.record.cache_read_input_tokens == 30 + 40
    assert ctx.record.reasoning_tokens == 15 + 10
    assert result.call.input_tokens == 250
    assert result.call.output_tokens == 70


@pytest.mark.django_db(transaction=True)
async def test_max_validation_retries_2_feeds_validation_error_and_records_all_attempts():
    engine = _fake_claude(
        _claude_tool(
            "submit_output", {"title": "Bad 1"}, "t1", msg_id="msg_1", inp=10, out=5
        ),
        _claude_tool(
            "submit_output", {"title": "Bad 2"}, "t2", msg_id="msg_2", inp=20, out=6
        ),
        _claude_tool(
            "submit_output",
            {"title": "Good 3", "steps": ["Done"]},
            "t3",
            msg_id="msg_3",
            inp=30,
            out=7,
        ),
    )
    records: list[SpendRecord] = []

    class Hook:
        def before_call(self, ctx: SpendContext):
            return None

        def after_call(self, ctx: SpendContext, result):
            assert ctx.record is not None
            records.append(ctx.record)

        def on_error(self, ctx: SpendContext, error: BaseException):
            raise AssertionError(error)

    assistant = Assistant(
        kind="repair_2",
        output=Plan,
        max_validation_retries=2,
        spend_hook=Hook(),
    )
    result = await assistant.arun("Make plan", engine=engine)

    assert result.ok is True
    assert result.parsed == Plan(title="Good 3", steps=["Done"])
    assert [a.kind for a in result.attempts] == [
        "initial",
        "schema_repair",
        "schema_repair",
    ]
    assert [a.receipt for a in result.attempts] == ["msg_1", "msg_2", "msg_3"]
    assert [a.attempt_number for a in result.attempts] == [1, 2, 3]
    # ValidationError details were fed back to the model before both repair attempts.
    assert "failed validation" in json.dumps(engine._client.calls[1]["messages"][-1])
    assert "steps" in json.dumps(engine._client.calls[1]["messages"][-1])
    assert "failed validation" in json.dumps(engine._client.calls[2]["messages"][-1])
    # Tokens from all 3 attempts (including the 2 invalid attempts) are aggregated.
    assert records[0].input_tokens == 60
    assert records[0].output_tokens == 18


@pytest.mark.django_db(transaction=True)
async def test_quota_exhausted_429_is_not_retried_and_non_exhausted_429_is(monkeypatch):
    monkeypatch.setattr(structured, "RETRY_DELAYS", (0, 0))

    # QuotaExhaustedError (exhausted=True) must NOT be retried.
    engine_quota = _fake_claude(
        QuotaExhaustedError("daily quota exhausted", status=429)
    )
    res_quota = await Assistant(kind="quota_test", output=Plan).arun(
        "Go", engine=engine_quota
    )
    assert res_quota.ok is False
    assert len(engine_quota._client.calls) == 1
    assert len(res_quota.attempts) == 1
    assert res_quota.attempts[0].kind == "initial"
    assert res_quota.attempts[0].status_code == 429

    # Transient per-minute RateLimitError (exhausted=False) IS retried as transport_retry.
    engine_rate = _fake_claude(
        RateLimitError("slow down", status=429),
        _claude_tool("submit_output", {"title": "Recovered", "steps": ["ok"]}),
    )
    res_rate = await Assistant(kind="rate_test", output=Plan).arun(
        "Go", engine=engine_rate
    )
    assert res_rate.ok is True
    assert [a.kind for a in res_rate.attempts] == ["initial", "transport_retry"]
    assert res_rate.attempts[0].status_code == 429
    assert res_rate.attempts[1].succeeded is True


# ---------------------------------------------------------------------------
# Requirement 4: Dynamic per-call response_model override
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_dynamic_per_call_response_model_override_does_not_mutate_assistant():
    assistant = Assistant(kind="flexible", output=Plan)

    spec_override = assistant.build_spec(response_model=Summary)
    assert spec_override.response_model is Summary
    assert assistant.output is Plan

    engine = _fake_claude(
        _claude_tool("submit_output", {"headline": "Async", "score": 9}),
        _claude_tool("submit_output", {"headline": "Sync", "score": 8}),
        _claude_tool("submit_output", {"headline": "Revised Async", "score": 10}),
        _claude_tool("submit_output", {"headline": "Revised Sync", "score": 7}),
        _claude_tool("submit_output", {"title": "Default Plan", "steps": ["A"]}),
    )

    r_async = await assistant.arun("Summarize", engine=engine, response_model=Summary)
    assert r_async.ok is True
    assert r_async.parsed == Summary(headline="Async", score=9)
    assert assistant.output is Plan

    r_sync = assistant.run_sync("Summarize sync", engine=engine, response_model=Summary)
    assert r_sync.ok is True
    assert r_sync.parsed == Summary(headline="Sync", score=8)
    assert assistant.output is Plan

    rev_async = await assistant.arevise(
        r_async.call, "Refine", engine=engine, response_model=Summary
    )
    assert rev_async.ok is True
    assert rev_async.parsed == Summary(headline="Revised Async", score=10)
    assert assistant.output is Plan

    rev_sync = assistant.revise_sync(
        r_sync.call, "Refine sync", engine=engine, response_model=Summary
    )
    assert rev_sync.ok is True
    assert rev_sync.parsed == Summary(headline="Revised Sync", score=7)
    assert assistant.output is Plan

    # Subsequent call without override still uses assistant.output (Plan).
    r_default = await assistant.arun("Plan", engine=engine)
    assert r_default.ok is True
    assert r_default.parsed == Plan(title="Default Plan", steps=["A"])


def test_dynamic_response_model_rejects_conflict_with_output_parser():
    parser_assistant = Assistant(kind="json_only", output_parser=json.loads)
    with pytest.raises(ValueError, match="output_parser"):
        parser_assistant.build_spec(response_model=Summary)


# ---------------------------------------------------------------------------
# Requirement 5: Native multimodal input parts (MediaPart)
# ---------------------------------------------------------------------------


def test_media_part_validation():
    b_part = MediaPart(data=b"\x89PNG", mime_type="image/png")
    assert b_part.data == b"\x89PNG"
    assert b_part.uri is None

    u_part = MediaPart(uri="gs://my-bucket/doc.pdf", mime_type="application/pdf")
    assert u_part.uri == "gs://my-bucket/doc.pdf"
    assert u_part.data is None

    assert MediaPart.from_bytes(b"123", "audio/mpeg").mime_type == "audio/mpeg"
    assert MediaPart.from_uri("https://a.test/x.jpg", "image/jpeg").uri == (
        "https://a.test/x.jpg"
    )

    with pytest.raises(ValueError, match="mime_type"):
        MediaPart(data=b"abc", mime_type="")

    with pytest.raises(ValueError, match="mime_type"):
        MediaPart(data=b"abc", mime_type="   ")

    with pytest.raises(ValueError, match="either data or uri"):
        MediaPart(mime_type="image/png")

    with pytest.raises(ValueError, match="not both"):
        MediaPart(data=b"abc", uri="gs://bucket/a.png", mime_type="image/png")

    with pytest.raises(ValueError, match="non-empty bytes"):
        MediaPart(data=b"", mime_type="image/png")

    with pytest.raises(ValueError, match="non-empty string"):
        MediaPart(uri="   ", mime_type="image/png")


@pytest.mark.django_db(transaction=True)
async def test_multimodal_media_parts_plumb_natively_to_google_wire(mock_google):
    img_bytes = b"\x89PNG\r\n\x1a\nfake"
    pdf_uri = "gs://storytime-bucket/manuscript.pdf"
    img_uri = "https://cdn.example.com/cover.jpg"

    rec = mock_google(
        _google_candidate(
            [
                {
                    "functionCall": {
                        "name": "submit_output",
                        "args": {"title": "Checked", "steps": ["Read media"]},
                    }
                }
            ]
        ),
        _google_candidate(
            [
                {
                    "functionCall": {
                        "name": "submit_output",
                        "args": {"title": "List Parts", "steps": ["Read parts"]},
                    }
                }
            ]
        ),
    )
    engine = GoogleAPIEngine({"model": "gemini-2.5-flash", "max_tokens": 512})
    assistant = Assistant(kind="multimodal_google", output=Plan)

    # 1. Explicit media= kwarg
    res = await assistant.arun(
        "Review these assets",
        media=[
            MediaPart(data=img_bytes, mime_type="image/png"),
            MediaPart(uri=pdf_uri, mime_type="application/pdf"),
            MediaPart(uri=img_uri, mime_type="image/jpeg"),
        ],
        engine=engine,
    )
    assert res.ok is True
    parts = rec.bodies[0]["contents"][0]["parts"]
    assert parts[0] == {"text": "Review these assets"}
    assert parts[1] == {
        "inlineData": {
            "mimeType": "image/png",
            "data": base64.b64encode(img_bytes).decode("ascii"),
        }
    }
    assert parts[2] == {"fileData": {"mimeType": "application/pdf", "fileUri": pdf_uri}}
    assert parts[3] == {"fileData": {"mimeType": "image/jpeg", "fileUri": img_uri}}
    # URI MediaPart MUST NOT degrade to [image: ...] text!
    assert "[image:" not in json.dumps(parts)

    # Stored transcript strips raw bytes while keeping URI media_part intact.
    stored_user_blocks = res.call.transcript[0]["content"]
    assert stored_user_blocks[1] == {
        "type": "text",
        "text": "[media attachment (image/png), not stored]",
    }
    assert stored_user_blocks[2] == {
        "type": "media_part",
        "mime_type": "application/pdf",
        "uri": pdf_uri,
    }

    # 2. List-of-parts message ergonomics
    res2 = await assistant.arun(
        ["Inspect this cover:", MediaPart(uri=img_uri, mime_type="image/jpeg")],
        engine=engine,
    )
    assert res2.ok is True
    parts2 = rec.bodies[1]["contents"][0]["parts"]
    assert parts2 == [
        {"text": "Inspect this cover:"},
        {"fileData": {"mimeType": "image/jpeg", "fileUri": img_uri}},
    ]


@pytest.mark.django_db(transaction=True)
async def test_multimodal_media_parts_plumb_natively_to_claude_api():
    img_bytes = b"\x89PNGfake"
    pdf_bytes = b"%PDF-1.7fake"
    engine = _fake_claude(
        _claude_tool("submit_output", {"title": "Claude Media", "steps": ["Inspect"]})
    )
    assistant = Assistant(kind="multimodal_claude", output=Plan)

    result = await assistant.arun(
        "Check these files",
        media=[
            MediaPart(data=img_bytes, mime_type="image/png"),
            MediaPart(uri="https://example.com/photo.webp", mime_type="image/webp"),
            MediaPart(data=pdf_bytes, mime_type="application/pdf"),
            MediaPart(uri="https://example.com/spec.pdf", mime_type="application/pdf"),
        ],
        engine=engine,
    )
    assert result.ok is True

    user_blocks = engine._client.calls[0]["messages"][0]["content"]
    assert user_blocks == [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": base64.b64encode(img_bytes).decode("ascii"),
            },
        },
        {
            "type": "image",
            "source": {"type": "url", "url": "https://example.com/photo.webp"},
        },
        {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "application/pdf",
                "data": base64.b64encode(pdf_bytes).decode("ascii"),
            },
        },
        {
            "type": "document",
            "source": {"type": "url", "url": "https://example.com/spec.pdf"},
        },
        {"type": "text", "text": "Check these files"},
    ]


# ---------------------------------------------------------------------------
# Requirement 6: thinking_level / thinking_budget (explicit 0 allowed!)
# ---------------------------------------------------------------------------


def test_thinking_config_validation_and_explicit_zero_preservation():
    # Reject bool and negative integers
    for bad_budget in (-1, True, False, 1.5, "0"):
        with pytest.raises(ValueError, match="thinking_budget"):
            Assistant(kind="bad_budget", output=Plan, thinking_budget=bad_budget)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="thinking_budget"):
            StructuredCallSpec(kind="bad_budget", thinking_budget=bad_budget)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="thinking_level"):
        Assistant(kind="bad_level", output=Plan, thinking_level="   ")

    # Explicit 0 is preserved on Assistant, spec, resolve_engine_spec, and google_wire
    class ZeroThinker(Assistant):
        kind = "zero_thinker"
        output = Plan
        model = "google/gemini-2.5-flash"
        thinking_budget = 0

    z = ZeroThinker()
    assert z.thinking_budget == 0
    assert z.spec.thinking_budget == 0
    assert z.build_spec(thinking_budget=0).thinking_budget == 0

    es = resolve_engine_spec(model="google/gemini-2.5-flash", thinking_budget=0)
    assert es is not None
    assert es.config["thinking_budget"] == 0

    # Both gemini-2.5-flash and gemini-2.5-flash-lite preserve thinkingBudget == 0!
    assert wire.thinking_config("gemini-2.5-flash", budget=0) == {"thinkingBudget": 0}
    assert wire.thinking_config("gemini-2.5-flash-lite", budget=0) == {
        "thinkingBudget": 0
    }
    body = wire.build_request(
        [{"role": "user", "content": "hi"}],
        model="gemini-2.5-flash-lite",
        thinking_budget=0,
    )
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


@pytest.mark.django_db(transaction=True)
async def test_thinking_budget_zero_and_thinking_level_plumb_to_google_and_claude(
    mock_google,
):
    rec = mock_google(
        _google_candidate(
            [
                {
                    "functionCall": {
                        "name": "submit_output",
                        "args": {"title": "No Think", "steps": ["Fast"]},
                    }
                }
            ]
        ),
        _google_candidate(
            [
                {
                    "functionCall": {
                        "name": "submit_output",
                        "args": {"title": "High Think", "steps": ["Deep"]},
                    }
                }
            ]
        ),
    )

    # Explicit engine starts with thinking_budget=4096; per-call thinking_budget=0 overrides
    # and restores cleanly afterward.
    g_engine = GoogleAPIEngine(
        {"model": "gemini-2.5-flash-lite", "max_tokens": 512, "thinking_budget": 4096}
    )
    assistant = Assistant(kind="think_google", output=Plan)

    res0 = await assistant.arun("Fast answer", engine=g_engine, thinking_budget=0)
    assert res0.ok is True
    assert rec.bodies[0]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
    assert g_engine.thinking_budget == 4096

    # Gemini 3 with thinking_level="high"
    g3_engine = GoogleAPIEngine({"model": "gemini-3-flash-preview", "max_tokens": 512})
    res3 = assistant.run_sync("Deep answer", engine=g3_engine, thinking_level="high")
    assert res3.ok is True
    assert rec.bodies[1]["generationConfig"]["thinkingConfig"] == {
        "thinkingLevel": "high"
    }
    assert g3_engine.thinking_level is None

    # Claude engine: thinking_budget=0 -> disabled; thinking_budget=2048 -> enabled
    c_engine = _fake_claude(
        _claude_tool("submit_output", {"title": "Disabled", "steps": ["A"]}),
        _claude_tool("submit_output", {"title": "Enabled", "steps": ["B"]}),
        _claude_tool("submit_output", {"title": "Default", "steps": ["C"]}),
    )
    c_assistant = Assistant(kind="think_claude", output=Plan)

    c0 = await c_assistant.arun("No think", engine=c_engine, thinking_budget=0)
    assert c0.ok is True
    assert c_engine._client.calls[0]["thinking"] == {"type": "disabled"}
    assert c_engine.thinking_budget is None

    c1 = await c_assistant.arun("Think", engine=c_engine, thinking_budget=2048)
    assert c1.ok is True
    assert c_engine._client.calls[1]["thinking"] == {
        "type": "enabled",
        "budget_tokens": 2048,
    }

    c2 = await c_assistant.arun("Unset", engine=c_engine)
    assert c2.ok is True
    assert "thinking" not in c_engine._client.calls[2]
