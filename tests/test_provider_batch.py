"""Offline ($0) tests for 50%-off ProviderBatchClient adapters, FakeBatchClient, safety invariants, costs, and Celery polling."""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from pydantic import BaseModel

from django_ergo.assistants import AnthropicBatchAdapter
from django_ergo.assistants import Assistant
from django_ergo.assistants import BatchItem
from django_ergo.assistants import BatchState
from django_ergo.assistants import FakeBatchClient
from django_ergo.assistants import GeminiBatchAdapter
from django_ergo.assistants import OpenAIBatchAdapter
from django_ergo.assistants import ProviderBatchAuthError
from django_ergo.assistants import ProviderBatchClient
from django_ergo.assistants import ProviderBatchError
from django_ergo.assistants import ProviderBatchRouter
from django_ergo.assistants import SpendCheckResult
from django_ergo.assistants import SpendContext
from django_ergo.assistants import SpendDeniedError
from django_ergo.assistants import SpendRecord
from django_ergo.assistants import UncertainTransportError
from django_ergo.assistants import apoll_provider_batch_step
from django_ergo.assistants import get_provider_batch_client
from django_ergo.assistants import poll_provider_batch_step
from django_ergo.assistants import record_provider_batch_cost
from django_ergo.assistants import zero_cash_mode
from django_ergo.async_tasks import AsyncTaskContinuation
from django_ergo.costs.ledger import summarize_costs
from django_ergo.costs.models import CostObservation

User = get_user_model()


class Classification(BaseModel):
    category: str
    score: int


def _jsonl(*rows: dict) -> str:
    return "\n".join(json.dumps(r) for r in rows) + "\n"


# ---------------------------------------------------------------------------
# OpenAIBatchAdapter (/v1/files + /v1/batches)
# ---------------------------------------------------------------------------


def test_openai_batch_adapter_full_lifecycle_and_per_item_isolation(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
    monkeypatch.delenv("OPENAI_API_KEY_ENV", raising=False)

    requests_seen: list[httpx.Request] = []
    poll_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        path = request.url.path
        assert request.headers["authorization"] == "Bearer sk-openai-test"

        if request.method == "POST" and path == "/v1/files":
            assert b"custom_id" in request.content
            return httpx.Response(200, json={"id": "file_in_123"})

        if request.method == "POST" and path == "/v1/batches":
            body = json.loads(request.content)
            assert body["input_file_id"] == "file_in_123"
            assert body["endpoint"] == "/v1/chat/completions"
            assert body["completion_window"] == "24h"
            return httpx.Response(
                200,
                json={
                    "id": "batch_oai_1",
                    "status": "validating",
                    "request_counts": {"total": 3, "completed": 0, "failed": 0},
                },
            )

        if request.method == "GET" and path == "/v1/batches/batch_oai_1":
            poll_count["n"] += 1
            payload = (
                {
                    "id": "batch_oai_1",
                    "status": "in_progress",
                    "request_counts": {"total": 3, "completed": 1, "failed": 0},
                }
                if poll_count["n"] == 1
                else {
                    "id": "batch_oai_1",
                    "status": "completed",
                    "output_file_id": "file_out_1",
                    "error_file_id": "file_err_1",
                    "request_counts": {"total": 3, "completed": 2, "failed": 1},
                }
            )
            return httpx.Response(200, json=payload)

        if request.method == "GET" and path == "/v1/files/file_out_1/content":
            content = _jsonl(
                {
                    "custom_id": "item-1",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "choices": [
                                {
                                    "message": {
                                        "tool_calls": [
                                            {
                                                "function": {
                                                    "name": "submit_output",
                                                    "arguments": json.dumps(
                                                        {"category": "bug", "score": 9}
                                                    ),
                                                }
                                            }
                                        ]
                                    }
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 1000,
                                "completion_tokens": 100,
                                "prompt_tokens_details": {"cached_tokens": 200},
                            },
                        },
                    },
                    "error": None,
                },
                {
                    "custom_id": "item-2",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "choices": [
                                {
                                    "message": {
                                        "content": json.dumps(
                                            {"category": "bad", "score": "not-an-int"}
                                        )
                                    }
                                }
                            ],
                            "usage": {"prompt_tokens": 500, "completion_tokens": 50},
                        },
                    },
                    "error": None,
                },
            )
            return httpx.Response(200, text=content)

        if request.method == "GET" and path == "/v1/files/file_err_1/content":
            err_content = _jsonl(
                {
                    "custom_id": "item-3",
                    "response": None,
                    "error": {"code": "rate_limit", "message": "Item failed"},
                }
            )
            return httpx.Response(200, text=err_content)

        return httpx.Response(404, json={"error": {"message": f"Unexpected {path}"}})

    adapter = OpenAIBatchAdapter(transport=httpx.MockTransport(handler))
    assistant = Assistant(
        kind="triage",
        instructions="Classify tickets.",
        output=Classification,
        model="openai/gpt-6-luna",
    )
    items = [
        BatchItem("item-1", "crash on login"),
        BatchItem("item-2", "weird format"),
        BatchItem("item-3", "failed item"),
    ]

    sub = adapter.submit_batch(assistant, items, metadata={"job": "j1"})
    assert sub.batch_id == "batch_oai_1"
    assert sub.provider == "openai"
    assert sub.input_file_id == "file_in_123"
    assert sub.item_count == 3

    s1 = adapter.poll_batch(sub.batch_id)
    assert s1.status == BatchState.IN_PROGRESS
    assert s1.is_terminal is False

    s2 = adapter.poll_batch(sub.batch_id)
    assert s2.status == BatchState.COMPLETED
    assert s2.is_completed is True

    result = adapter.collect_results(sub.batch_id, assistant, items=items, status=s2)
    assert result.total_count == 3
    assert result.succeeded_count == 1
    assert result.failed_count == 2
    assert result.by_id["item-1"].ok is True
    assert result.by_id["item-1"].parsed == Classification(category="bug", score=9)
    assert result.by_id["item-1"].input_tokens == 800
    assert result.by_id["item-1"].cache_read_input_tokens == 200
    assert result.by_id["item-1"].output_tokens == 100
    assert result.by_id["item-2"].status == "validation_error"
    assert result.by_id["item-3"].status == "failed"
    assert "Item failed" in result.by_id["item-3"].error

    # Verify 50%-off pricing on gpt-6-luna ($0.10/1M in, $0.01/1M cached, $0.50/1M out):
    # item-1 standard = 800*0.10/1e6 + 200*0.01/1e6 + 100*0.50/1e6 = 0.000132 -> 50% off = 0.000066
    assert result.by_id["item-1"].cost_usd == Decimal("0.00006600")


# ---------------------------------------------------------------------------
# AnthropicBatchAdapter (/v1/messages/batches)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_anthropic_batch_adapter_lifecycle_and_injected_client(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert request.headers["x-api-key"] == "sk-ant-test"
        assert request.headers["anthropic-version"] == "2023-06-01"

        if request.method == "POST" and path == "/v1/messages/batches":
            body = json.loads(request.content)
            assert len(body["requests"]) == 2
            sys_block = body["requests"][0]["params"]["system"][0]
            assert sys_block["cache_control"] == {"type": "ephemeral"}
            return httpx.Response(
                200,
                json={"id": "msgbatch_1", "processing_status": "in_progress"},
            )

        if request.method == "GET" and path == "/v1/messages/batches/msgbatch_1":
            return httpx.Response(
                200,
                json={
                    "id": "msgbatch_1",
                    "processing_status": "ended",
                    "request_counts": {
                        "processing": 0,
                        "succeeded": 1,
                        "errored": 1,
                        "canceled": 0,
                        "expired": 0,
                    },
                    "results_url": "https://api.anthropic.com/v1/messages/batches/msgbatch_1/results",
                },
            )

        if (
            request.method == "GET"
            and path == "/v1/messages/batches/msgbatch_1/results"
        ):
            rows = _jsonl(
                {
                    "custom_id": "c1",
                    "result": {
                        "type": "succeeded",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_use",
                                    "name": "submit_output",
                                    "input": {"category": "feature", "score": 8},
                                }
                            ],
                            "usage": {
                                "input_tokens": 100,
                                "output_tokens": 40,
                                "cache_creation_input_tokens": 50,
                                "cache_read_input_tokens": 200,
                            },
                        },
                    },
                },
                {
                    "custom_id": "c2",
                    "result": {
                        "type": "errored",
                        "error": {"type": "invalid_request", "message": "Too large"},
                    },
                },
            )
            return httpx.Response(200, text=rows)

        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as async_client:
        adapter = AnthropicBatchAdapter(async_http_client=async_client)
        assistant = Assistant(
            kind="claude_batch",
            instructions="Classify carefully.",
            output=Classification,
            model="claude/claude-sonnet-5-5",
            max_tokens=1024,
        )
        items = [BatchItem("c1", "add dark mode"), BatchItem("c2", "huge input")]
        sub = await adapter.asubmit_batch(assistant, items)
        assert sub.batch_id == "msgbatch_1"
        assert sub.provider == "claude"

        status = await adapter.apoll_batch(sub.batch_id)
        assert status.status == BatchState.COMPLETED
        assert status.completed_count == 1
        assert status.failed_count == 1

        res = await adapter.acollect_results(
            sub.batch_id, assistant, items=items, status=status
        )
        assert res.total_count == 2
        assert res.succeeded_count == 1
        assert res.failed_count == 1
        assert res.by_id["c1"].parsed == Classification(category="feature", score=8)
        assert res.by_id["c1"].cache_creation_input_tokens == 50
        assert res.by_id["c1"].cache_read_input_tokens == 200
        assert res.by_id["c2"].ok is False
        assert "Too large" in res.by_id["c2"].error


# ---------------------------------------------------------------------------
# GeminiBatchAdapter (google_wire conventions + inline & file responses)
# ---------------------------------------------------------------------------


def test_gemini_batch_adapter_inline_and_file_responses(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test-key")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert request.headers["x-goog-api-key"] == "gem-test-key"

        if (
            request.method == "POST"
            and path == "/v1beta/models/gemini-2.5-flash:batchGenerateContent"
        ):
            body = json.loads(request.content)
            reqs = body["batch"]["input_config"]["requests"]["requests"]
            assert len(reqs) == 2
            assert reqs[0]["metadata"] == {"key": "g1"}
            assert reqs[0]["request"]["toolConfig"]["functionCallingConfig"][
                "allowedFunctionNames"
            ] == ["submit_output"]
            return httpx.Response(
                200,
                json={
                    "name": "batches/gem_1",
                    "metadata": {"state": "BATCH_STATE_PENDING"},
                },
            )

        if request.method == "GET" and path == "/v1beta/batches/gem_1":
            return httpx.Response(
                200,
                json={
                    "name": "batches/gem_1",
                    "done": True,
                    "metadata": {
                        "state": "BATCH_STATE_SUCCEEDED",
                        "batchStats": {
                            "requestCount": "2",
                            "successfulRequestCount": "1",
                            "failedRequestCount": "1",
                        },
                    },
                    "response": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": "g1"},
                                    "response": {
                                        "candidates": [
                                            {
                                                "content": {
                                                    "role": "model",
                                                    "parts": [
                                                        {
                                                            "functionCall": {
                                                                "name": "submit_output",
                                                                "args": {
                                                                    "category": "infra",
                                                                    "score": 7,
                                                                },
                                                            }
                                                        }
                                                    ],
                                                },
                                                "finishReason": "STOP",
                                            }
                                        ],
                                        "usageMetadata": {
                                            "promptTokenCount": 300,
                                            "cachedContentTokenCount": 100,
                                            "candidatesTokenCount": 25,
                                            "thoughtsTokenCount": 5,
                                        },
                                    },
                                },
                                {
                                    "metadata": {"key": "g2"},
                                    "error": {"code": 400, "message": "Invalid item"},
                                },
                            ]
                        }
                    },
                },
            )

        if request.method == "GET" and path == "/v1beta/batches/gem_file":
            return httpx.Response(
                200,
                json={
                    "name": "batches/gem_file",
                    "done": True,
                    "metadata": {"state": "BATCH_STATE_SUCCEEDED"},
                    "response": {"responsesFile": "files/gem_out_1"},
                },
            )

        if (
            request.method == "GET"
            and path == "/download/v1beta/files/gem_out_1:download"
        ):
            body = _jsonl(
                {
                    "key": "gf1",
                    "response": {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "name": "submit_output",
                                                "args": {
                                                    "category": "docs",
                                                    "score": 5,
                                                },
                                            }
                                        }
                                    ],
                                },
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 100,
                            "candidatesTokenCount": 10,
                        },
                    },
                }
            )
            return httpx.Response(200, text=body)

        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as sync_client:
        adapter = GeminiBatchAdapter(http_client=sync_client)
        assistant = Assistant(
            kind="gem_batch",
            instructions="Classify.",
            output=Classification,
            model="google/gemini-2.5-flash",
        )
        items = [BatchItem("g1", "k8s pod crash"), BatchItem("g2", "bad")]
        sub = adapter.submit_batch(assistant, items)
        assert sub.batch_id == "batches/gem_1"
        assert sub.provider == "google"

        status = adapter.poll_batch(sub.batch_id)
        assert status.status == BatchState.COMPLETED

        res = adapter.collect_results(
            sub.batch_id, assistant, items=items, status=status
        )
        assert res.succeeded_count == 1
        assert res.failed_count == 1
        assert res.by_id["g1"].parsed == Classification(category="infra", score=7)
        assert res.by_id["g1"].input_tokens == 200
        assert res.by_id["g1"].cache_read_input_tokens == 100
        assert res.by_id["g1"].output_tokens == 30
        assert res.by_id["g1"].reasoning_tokens == 5
        assert "Invalid item" in res.by_id["g2"].error

        # Also verify file-based Gemini response collection
        file_res = adapter.collect_results("batches/gem_file", assistant)
        assert file_res.ok is True
        assert file_res.by_id["gf1"].parsed == Classification(category="docs", score=5)


# ---------------------------------------------------------------------------
# FakeBatchClient, Factory/Router, & Celery AsyncTaskContinuation Polling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fake_batch_client_factory_router_and_celery_polling():
    fake = FakeBatchClient(
        responses={
            "x1": {"category": "billing", "score": 10},
            "x2": {"category": "bad"},  # missing score -> validation_error
        },
        polls_before_complete=2,
    )
    assert isinstance(fake, ProviderBatchClient)
    assistant = Assistant(kind="router_test", output=Classification, model="gpt-6-luna")

    # Factory resolves provider from name and Assistant
    assert isinstance(get_provider_batch_client("openai"), OpenAIBatchAdapter)
    assert isinstance(get_provider_batch_client("anthropic"), AnthropicBatchAdapter)
    assert isinstance(get_provider_batch_client("gemini"), GeminiBatchAdapter)
    assert isinstance(get_provider_batch_client("fake"), FakeBatchClient)
    assert isinstance(get_provider_batch_client(assistant), OpenAIBatchAdapter)

    router = ProviderBatchRouter(adapters={"openai": fake})
    sub = router.submit_batch(
        assistant, [BatchItem("x1", "invoice"), BatchItem("x2", "oops")]
    )

    # Poll #1: PENDING -> AsyncTaskContinuation(countdown=60)
    step1 = poll_provider_batch_step(
        router,
        sub.batch_id,
        assistant,
        countdown=60,
        kwargs={"batch_id": sub.batch_id},
    )
    assert isinstance(step1, AsyncTaskContinuation)
    assert step1.countdown == 60
    assert step1.kwargs == {"batch_id": sub.batch_id}

    # Poll #2 (async): IN_PROGRESS -> AsyncTaskContinuation(countdown=45)
    step2 = await apoll_provider_batch_step(
        fake,
        sub.batch_id,
        assistant,
        countdown=45,
        kwargs={"batch_id": sub.batch_id},
    )
    assert isinstance(step2, AsyncTaskContinuation)
    assert step2.countdown == 45

    # Poll #3: COMPLETED -> collects BatchRunResult
    final = poll_provider_batch_step(
        router,
        sub.batch_id,
        assistant,
        collect_kwargs={"items": [BatchItem("x1", "invoice"), BatchItem("x2", "oops")]},
    )
    assert final.total_count == 2
    assert final.succeeded_count == 1
    assert final.failed_count == 1
    assert final.by_id["x1"].parsed == Classification(category="billing", score=10)
    assert final.by_id["x2"].status == "validation_error"

    # Terminal batch failure returns failed BatchRunResult
    failed_fake = FakeBatchClient(terminal_state=BatchState.EXPIRED)
    sub_exp = failed_fake.submit_batch(assistant, ["one"])
    exp_res = poll_provider_batch_step(
        failed_fake, sub_exp.batch_id, assistant, collect_kwargs={"items": ["one"]}
    )
    assert exp_res.ok is False
    assert exp_res.items[0].status == "expired"


# ---------------------------------------------------------------------------
# Strict Safety & Isolation Invariants
# ---------------------------------------------------------------------------


def test_fail_closed_api_key_env_isolation_no_http_calls(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-anthropic")
    monkeypatch.setenv("GEMINI_API_KEY", "ambient-gemini")
    monkeypatch.setenv("GOOGLE_API_KEY", "ambient-google")
    monkeypatch.delenv("ISOLATED_OAI_KEY", raising=False)
    monkeypatch.delenv("ISOLATED_ANT_KEY", raising=False)
    monkeypatch.delenv("ISOLATED_GEM_KEY", raising=False)

    http_calls = []

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        http_calls.append(request)
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(fail_if_called)
    assistant = Assistant(kind="iso", output=Classification)

    # Per-adapter api_key_env fails closed before HTTP
    oai = OpenAIBatchAdapter(api_key_env="ISOLATED_OAI_KEY", transport=transport)
    ant = AnthropicBatchAdapter(api_key_env="ISOLATED_ANT_KEY", transport=transport)
    gem = GeminiBatchAdapter(api_key_env="ISOLATED_GEM_KEY", transport=transport)

    with pytest.raises(ProviderBatchAuthError, match="ISOLATED_OAI_KEY"):
        oai.submit_batch(assistant, ["a"])
    with pytest.raises(ProviderBatchAuthError, match="ISOLATED_ANT_KEY"):
        ant.submit_batch(assistant, ["a"])
    with pytest.raises(ProviderBatchAuthError, match="ISOLATED_GEM_KEY"):
        gem.submit_batch(assistant, ["a"])
    assert http_calls == []

    # Host-wide *_API_KEY_ENV settings also fail closed before HTTP
    with override_settings(
        DJANGO_ERGO={
            "OPENAI_API_KEY_ENV": "HOST_OAI",
            "ANTHROPIC_API_KEY_ENV": "HOST_ANT",
            "GEMINI_API_KEY_ENV": "HOST_GEM",
        }
    ):
        for adapter, expected in (
            (OpenAIBatchAdapter(transport=transport), "HOST_OAI"),
            (AnthropicBatchAdapter(transport=transport), "HOST_ANT"),
            (GeminiBatchAdapter(transport=transport), "HOST_GEM"),
        ):
            with pytest.raises(ProviderBatchAuthError, match=expected):
                adapter.poll_batch("b1")
    assert http_calls == []


def test_zero_cash_mode_refuses_before_http_on_all_adapters(monkeypatch):
    # Deliberately unset all API keys to verify zero_cash_mode triggers first with 0 HTTP calls.
    for var in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    http_calls = []
    transport = httpx.MockTransport(
        lambda req: (http_calls.append(req), httpx.Response(200))[1]
    )
    assistant = Assistant(kind="zc_provider", output=Classification)

    adapters = (
        OpenAIBatchAdapter(transport=transport),
        AnthropicBatchAdapter(transport=transport),
        GeminiBatchAdapter(transport=transport),
    )
    with zero_cash_mode():
        for adapter in adapters:
            with pytest.raises(SpendDeniedError, match="Zero-cash mode"):
                adapter.submit_batch(assistant, ["item"])
    assert http_calls == []


def test_spend_hook_and_uncertain_transport_protection_no_retries(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    events: list[tuple] = []

    class RecordingHook:
        def __init__(self, *, allow: bool = True):
            self.allow = allow

        def before_call(self, ctx: SpendContext):
            events.append(("before", ctx.surface, ctx.model))
            if not self.allow:
                return SpendCheckResult(allowed=False, reason="Batch budget exceeded")
            return "batch_res_1"

        def after_call(self, ctx: SpendContext, _result):
            assert isinstance(ctx.record, SpendRecord)
            events.append(("after", ctx.reservation, ctx.record.cost_usd))

        def on_error(self, ctx: SpendContext, error: BaseException):
            events.append(("error", ctx.reservation, type(error).__name__))

        def on_uncertain_error(self, ctx: SpendContext, error: BaseException):
            events.append(("uncertain", ctx.reservation, type(error).__name__))

    http_calls = []

    def timeout_transport(request: httpx.Request) -> httpx.Response:
        http_calls.append(request)
        msg = "timeout after submit dispatch"
        raise httpx.ReadTimeout(msg)

    adapter = AnthropicBatchAdapter(transport=httpx.MockTransport(timeout_transport))
    assistant = Assistant(
        kind="hook_test",
        output=Classification,
        model="claude/claude-sonnet-5-5",
    )

    # 1. SpendHook denial stops before HTTP
    with pytest.raises(SpendDeniedError, match="Batch budget exceeded"):
        adapter.submit_batch(assistant, ["a"], spend_hook=RecordingHook(allow=False))
    assert http_calls == []

    # 2. Transport timeout on submit raises UncertainTransportError, calls on_uncertain_error, ZERO retries
    with pytest.raises(UncertainTransportError):
        adapter.submit_batch(assistant, ["a"], spend_hook=RecordingHook(allow=True))
    assert len(http_calls) == 1
    assert ("uncertain", "batch_res_1", "UncertainTransportError") in events

    # 3. Definite 400 error calls on_error and raises ProviderBatchError
    events.clear()
    bad_adapter = AnthropicBatchAdapter(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(400, json={"error": {"message": "bad payload"}})
        )
    )
    with pytest.raises(ProviderBatchError, match="bad payload"):
        bad_adapter.submit_batch(assistant, ["a"], spend_hook=RecordingHook(allow=True))
    assert ("error", "batch_res_1", "ProviderBatchError") in events

    # 4. Successful FakeBatchClient collect_results reconciles SpendHook.after_call
    events.clear()
    fake = FakeBatchClient(responses={"0": {"category": "ok", "score": 5}})
    hook = RecordingHook(allow=True)
    sub = fake.submit_batch(assistant, ["a"], spend_hook=hook)
    res = fake.collect_results(sub.batch_id, assistant, submission=sub, spend_hook=hook)
    assert res.ok is True
    assert any(ev[0] == "after" and ev[1] == "batch_res_1" for ev in events)


# ---------------------------------------------------------------------------
# Passive django_ergo.costs Observation
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_passive_django_ergo_costs_observation_for_completed_batch():
    user = User.objects.create_user(username="batch-cost-user", password="pw")
    assistant = Assistant(
        kind="cost_batch",
        output=Classification,
        model="openai/gpt-6-luna",
    )
    fake = FakeBatchClient(
        responses={
            "i1": {"category": "support", "score": 3},
            "i2": {"category": "sales", "score": 8},
        },
        per_item_tokens=(1000, 100, 0, 200),
    )
    sub = fake.submit_batch(
        assistant, [BatchItem("i1", "help"), BatchItem("i2", "buy")]
    )
    res = fake.collect_results(
        sub.batch_id,
        assistant,
        submission=sub,
        record_costs=True,
        cost_actor=user,
        reserved_usd=Decimal("0.01"),
    )
    assert res.ok is True

    buckets = {b["kind"]: b for b in summarize_costs(user)}
    assert buckets["reservation"]["known_amount"] == Decimal("0.01")
    assert buckets["estimate"]["known_amount"] == res.cost_usd

    obs = CostObservation.objects.get(kind="estimate")
    assert obs.tokens_uncached_input == 2000
    assert obs.tokens_output == 200
    assert obs.tokens_cache_read == 400

    # Replaying record_provider_batch_cost (including Gemini slash batch ID) is idempotent.
    first = record_provider_batch_cost(
        res,
        batch_id="batches/gem_123",
        provider="google",
        model="gemini-2.5-flash",
        actor=user,
    )
    second = record_provider_batch_cost(
        res,
        batch_id="batches/gem_123",
        provider="google",
        model="gemini-2.5-flash",
        actor=user,
    )
    assert any(created for _, created in first)
    assert not any(created for _, created in second)
