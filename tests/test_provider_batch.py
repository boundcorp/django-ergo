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
    assert "item failed" in result.by_id["item-3"].error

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
        assert "item failed" in res.by_id["c2"].error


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
        assert "item failed" in res.by_id["g2"].error

        # Also verify file-based Gemini response collection
        file_res = adapter.collect_results(
            "batches/gem_file", assistant, items={"gf1": "file-input"}
        )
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
    with pytest.raises(ProviderBatchError, match="API failed"):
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


@pytest.mark.parametrize("status", [500, 503, 599])
@pytest.mark.parametrize(
    "adapter_cls", [OpenAIBatchAdapter, AnthropicBatchAdapter, GeminiBatchAdapter]
)
def test_submission_server_errors_are_uncertain_but_upload_errors_are_definite(
    status, adapter_cls
):
    adapter = adapter_cls(
        transport=httpx.MockTransport(lambda _request: httpx.Response(status))
    )
    with pytest.raises(UncertainTransportError):
        adapter._sync_request("POST", adapter.base_url, is_submit=True)
    with pytest.raises(ProviderBatchError):
        adapter._sync_request("POST", adapter.base_url)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"id": ""}, "invalid json"])
async def test_invalid_submission_receipt_is_uncertain_sync_and_async(payload):
    def respond(_request):
        if isinstance(payload, str):
            return httpx.Response(200, text=payload)
        return httpx.Response(200, json=payload)

    adapter = AnthropicBatchAdapter(
        transport=httpx.MockTransport(respond),
        async_transport=httpx.MockTransport(respond),
    )
    with pytest.raises(UncertainTransportError):
        adapter._sync_request("POST", adapter.base_url, is_submit=True)
    with pytest.raises(UncertainTransportError):
        await adapter._async_request("POST", adapter.base_url, is_submit=True)


@pytest.mark.asyncio
async def test_provider_errors_do_not_echo_transport_or_response_secrets():
    import traceback

    secret = "offline-secret"

    def fail(_request):
        message = f"Authorization: Bearer {secret}"
        raise httpx.ReadTimeout(message)

    adapter = AnthropicBatchAdapter(transport=httpx.MockTransport(fail))
    with pytest.raises(UncertainTransportError) as caught:
        adapter._sync_request("POST", adapter.base_url, is_submit=True)
    assert secret not in "".join(traceback.format_exception(caught.value))
    adapter = AnthropicBatchAdapter(
        async_transport=httpx.MockTransport(
            lambda _request: httpx.Response(401, text=secret)
        )
    )
    with pytest.raises(ProviderBatchAuthError) as caught:
        await adapter._async_request("GET", adapter.base_url)
    assert secret not in "".join(traceback.format_exception(caught.value))


@pytest.fixture(autouse=True)
def _isolated_settlement_ledger(settings, tmp_path):
    settings.ERGO_PROVIDER_BATCH_SETTLEMENT_PATH = tmp_path / "settlements.sqlite3"


class _SpendEvents:
    def __init__(self):
        self.events = []

    def before_call(self, _ctx):
        self.events.append("reserve")
        return "reservation-1"

    def after_call(self, ctx, result):
        assert ctx.record.input_tokens == result.input_tokens
        self.events.append("settle")

    def on_error(self, _ctx, _error):
        self.events.append("release")

    def on_uncertain_error(self, _ctx, _error):
        self.events.append("hold")


_ADAPTERS = (OpenAIBatchAdapter, AnthropicBatchAdapter, GeminiBatchAdapter)


@pytest.mark.parametrize("adapter_cls", _ADAPTERS)
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "failure", [500, 501, 503, 599, {}, {"id": "", "name": ""}, "bad-json"]
)
@pytest.mark.asyncio
async def test_paid_submission_ambiguity_holds_reservation(
    adapter_cls, asynchronous, failure
):
    seen = []

    def respond(request):
        seen.append(request)
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": "file-input"})
        if isinstance(failure, int):
            return httpx.Response(failure, text="echoed-secret")
        if isinstance(failure, str):
            return httpx.Response(200, text=failure)
        return httpx.Response(200, json=failure)

    adapter = adapter_cls(
        api_key="credential-sentinel",
        transport=httpx.MockTransport(respond),
        async_transport=httpx.MockTransport(respond),
    )
    hook = _SpendEvents()
    assistant = Assistant(kind="ambiguous-submit", output=Classification)
    with pytest.raises(UncertainTransportError):  # noqa: PT012
        if asynchronous:
            await adapter.asubmit_batch(assistant, ["one"], spend_hook=hook)
        else:
            adapter.submit_batch(assistant, ["one"], spend_hook=hook)
    assert hook.events == ["reserve", "hold"]
    assert len(seen) == (2 if adapter_cls is OpenAIBatchAdapter else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("failure", [400, 500, "timeout"])
async def test_openai_upload_failure_releases_reservation(asynchronous, failure):
    def respond(request):
        assert request.url.path == "/v1/files"
        if failure == "timeout":
            msg = "credential-sentinel"
            raise httpx.ReadTimeout(msg)
        return httpx.Response(failure, text="credential-sentinel")

    adapter = OpenAIBatchAdapter(
        api_key="credential-sentinel",
        transport=httpx.MockTransport(respond),
        async_transport=httpx.MockTransport(respond),
    )
    hook = _SpendEvents()
    assistant = Assistant(kind="upload-failure", output=Classification)
    with pytest.raises(ProviderBatchError):  # noqa: PT012
        if asynchronous:
            await adapter.asubmit_batch(assistant, ["one"], spend_hook=hook)
        else:
            adapter.submit_batch(assistant, ["one"], spend_hook=hook)
    assert hook.events == ["reserve", "release"]


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_cls", _ADAPTERS)
async def test_uncertain_submission_without_optional_hook_never_releases(adapter_cls):
    class Hook:
        def __init__(self):
            self.events = []

        def before_call(self, _ctx):
            self.events.append("reserve")
            return "reservation"

        def on_error(self, _ctx, _error):
            self.events.append("release")

    def respond(request):
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": "input"})
        return httpx.Response(503)

    adapter = adapter_cls(
        api_key="sentinel",
        transport=httpx.MockTransport(respond),
        async_transport=httpx.MockTransport(respond),
    )
    assistant = Assistant(kind="hold-without-hook")
    for asynchronous in (False, True):
        hook = Hook()
        with pytest.raises(UncertainTransportError):  # noqa: PT012
            if asynchronous:
                await adapter.asubmit_batch(assistant, ["one"], spend_hook=hook)
            else:
                adapter.submit_batch(assistant, ["one"], spend_hook=hook)
        assert hook.events == ["reserve"]


def _output_row(adapter_cls, item_id):
    payload = {"category": item_id, "score": 7}
    if adapter_cls is OpenAIBatchAdapter:
        return {
            "custom_id": item_id,
            "response": {
                "status_code": 200,
                "body": {
                    "choices": [{"message": {"content": json.dumps(payload)}}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 3},
                },
            },
        }
    if adapter_cls is AnthropicBatchAdapter:
        return {
            "custom_id": item_id,
            "result": {
                "type": "succeeded",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "submit_output", "input": payload}
                    ],
                    "usage": {"input_tokens": 11, "output_tokens": 3},
                },
            },
        }
    return {
        "key": item_id,
        "response": {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"functionCall": {"name": "submit_output", "args": payload}}
                        ]
                    }
                }
            ],
            "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 3},
        },
    }


def _collection_fixture(adapter_cls, ids, state=BatchState.COMPLETED, completed=None):
    from django_ergo.assistants.provider_batch import BatchStatus
    from django_ergo.assistants.provider_batch import BatchSubmission

    rows = [_output_row(adapter_cls, item_id) for item_id in ids]
    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(200, text=_jsonl(*rows))

    adapter = adapter_cls(
        api_key="credential-sentinel",
        transport=httpx.MockTransport(respond),
        async_transport=httpx.MockTransport(respond),
    )
    submission = BatchSubmission(
        batch_id="batch-reconcile",
        provider=adapter.provider,
        model="gemini-2.5-flash",
        item_count=2,
        item_ids=("a", "b"),
        reservation="reservation-1",
    )
    status = BatchStatus(
        batch_id=submission.batch_id,
        provider=adapter.provider,
        status=state,
        total_count=2,
        completed_count=len(ids) if completed is None else completed,
        failed_count=max(0, 2 - len(ids)),
        output_file_id="output" if rows else "",
        results_url=f"{adapter.base_url}/v1/messages/batches/batch-reconcile/results"
        if rows
        else "",
        raw={"inlinedResponses": rows} if adapter_cls is GeminiBatchAdapter else {},
    )
    return adapter, submission, status, seen


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_cls", _ADAPTERS)
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("ids", [[], ["b"], ["b", "a"], ["a", "a"], ["foreign"]])
async def test_strict_output_reconciliation(adapter_cls, asynchronous, ids):
    adapter, submission, status, _seen = _collection_fixture(adapter_cls, ids)
    assistant = Assistant(kind="reconciliation", output=Classification)
    collect = adapter.acollect_results if asynchronous else adapter.collect_results

    async def execute():
        result = collect(
            submission.batch_id, assistant, submission=submission, status=status
        )
        return await result if asynchronous else result

    if ids in (["a", "a"], ["foreign"]):
        with pytest.raises(ProviderBatchError, match=r"duplicate|unknown"):
            await execute()
    else:
        result = await execute()
        assert [item.item_id for item in result.items] == ["a", "b"]
        assert result.total_count == 2
        assert result.failed_count == 2 - len(ids)
        assert result.input_tokens == 11 * len(ids)
        assert result.ok is (len(ids) == 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_cls", [*_ADAPTERS, FakeBatchClient])
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_collect_refuses_nonterminal_status(adapter_cls, asynchronous):
    from django_ergo.assistants.provider_batch import BatchStatus

    assistant = Assistant(kind="nonterminal", output=Classification)
    if adapter_cls is FakeBatchClient:
        adapter = FakeBatchClient()
        submission = adapter.submit_batch(assistant, ["a", "b"])
    else:
        adapter, submission, _status, _seen = _collection_fixture(adapter_cls, [])
    status = BatchStatus(
        batch_id=submission.batch_id,
        provider=adapter.provider,
        status=BatchState.IN_PROGRESS,
    )
    with pytest.raises(ProviderBatchError, match="terminal"):  # noqa: PT012
        if asynchronous:
            await adapter.acollect_results(
                submission.batch_id, assistant, submission=submission, status=status
            )
        else:
            adapter.collect_results(
                submission.batch_id, assistant, submission=submission, status=status
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_cls", [*_ADAPTERS, FakeBatchClient])
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "state", [BatchState.CANCELLED, BatchState.EXPIRED, BatchState.FAILED]
)
@pytest.mark.parametrize("partial", [False, True])
async def test_terminal_failure_reconciles_usage_and_reservation(
    adapter_cls, asynchronous, state, partial
):
    assistant = Assistant(kind="terminal-reconciliation", output=Classification)
    hook = _SpendEvents()
    if adapter_cls is FakeBatchClient:
        adapter = FakeBatchClient(
            terminal_state=state,
            responses={"a": {"category": "a", "score": 7}} if partial else {},
        )
        submission = adapter.submit_batch(
            assistant, {"a": "input-a", "b": "input-b"}, spend_hook=hook
        )
        status = adapter.poll_batch(submission.batch_id)
    else:
        adapter, submission, status, _seen = _collection_fixture(
            adapter_cls, ["a"] if partial else [], state
        )
        hook.events.append("reserve")
    for _ in range(2):
        if asynchronous:
            result = await adapter.acollect_results(
                submission.batch_id,
                assistant,
                submission=submission,
                status=status,
                spend_hook=hook,
            )
        else:
            result = adapter.collect_results(
                submission.batch_id,
                assistant,
                submission=submission,
                status=status,
                spend_hook=hook,
            )
        assert result.total_count == 2
        assert result.succeeded_count == int(partial)
        assert result.failed_count == 2 - int(partial)
        assert result.input_tokens > 0 if partial else result.input_tokens == 0
    assert hook.events == ["reserve", "settle" if partial else "release"]


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_terminal_poller_collects_partial_cancellation(asynchronous):
    assistant = Assistant(kind="poll-cancelled", output=Classification)
    hook = _SpendEvents()
    adapter = FakeBatchClient(
        terminal_state=BatchState.CANCELLED,
        responses={"0": {"category": "partial", "score": 5}},
    )
    submission = adapter.submit_batch(assistant, ["a", "b"], spend_hook=hook)
    kwargs = {"submission": submission, "spend_hook": hook}
    if asynchronous:
        result = await apoll_provider_batch_step(
            adapter, submission.batch_id, assistant, collect_kwargs=kwargs
        )
    else:
        result = poll_provider_batch_step(
            adapter, submission.batch_id, assistant, collect_kwargs=kwargs
        )
    assert result.succeeded_count == 1
    assert result.failed_count == 1
    assert hook.events == ["reserve", "settle"]


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_cls", [*_ADAPTERS, FakeBatchClient])
async def test_concurrent_collect_and_acollect_settle_once(adapter_cls):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    assistant = Assistant(kind="concurrent-settlement", output=Classification)
    hook = _SpendEvents()
    if adapter_cls is FakeBatchClient:
        adapter = FakeBatchClient(default_response={"category": "a", "score": 7})
        submission = adapter.submit_batch(assistant, ["a", "b"], spend_hook=hook)
        status = adapter.poll_batch(submission.batch_id)
    else:
        adapter, submission, status, _seen = _collection_fixture(
            adapter_cls, ["a", "b"]
        )
        hook.events.append("reserve")

    def collect():
        return adapter.collect_results(
            submission.batch_id,
            assistant,
            submission=submission,
            status=status,
            spend_hook=hook,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _i: collect(), range(16)))
    results.extend(
        await asyncio.gather(
            *(
                adapter.acollect_results(
                    submission.batch_id,
                    assistant,
                    submission=submission,
                    status=status,
                    spend_hook=hook,
                )
                for _ in range(16)
            )
        )
    )
    assert all(result.succeeded_count == 2 for result in results)
    assert hook.events == ["reserve", "settle"]


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_passive_cost_failure_preserves_result_without_resettlement(
    monkeypatch, caplog, asynchronous
):
    import django_ergo.assistants.provider_batch as module

    assistant = Assistant(kind="passive-failure", output=Classification)
    adapter, submission, status, _seen = _collection_fixture(
        OpenAIBatchAdapter, ["a", "b"]
    )
    hook = _SpendEvents()
    hook.events.append("reserve")

    attempts = []

    def fail(*_args, **_kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            msg = "credential-sentinel"
            raise RuntimeError(msg)

    monkeypatch.setattr(module, "record_provider_batch_cost", fail)
    for _ in range(2):
        if asynchronous:
            result = await adapter.acollect_results(
                submission.batch_id,
                assistant,
                submission=submission,
                status=status,
                spend_hook=hook,
                record_costs=True,
            )
        else:
            result = adapter.collect_results(
                submission.batch_id,
                assistant,
                submission=submission,
                status=status,
                spend_hook=hook,
                record_costs=True,
            )
        assert result.succeeded_count == 2
    assert hook.events == ["reserve", "settle"]
    assert len(attempts) == 2
    assert "credential-sentinel" not in caplog.text


@pytest.mark.parametrize("adapter_cls", _ADAPTERS)
@pytest.mark.parametrize(
    "url",
    [
        "https://attacker.example/results",
        "http://api.anthropic.com/results",
        "https://user:pass@api.anthropic.com/results",
    ],
)
@pytest.mark.asyncio
async def test_credentials_never_sent_to_untrusted_urls(adapter_cls, url):
    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(200, json={})

    adapter = adapter_cls(
        api_key="credential-sentinel",
        transport=httpx.MockTransport(respond),
        async_transport=httpx.MockTransport(respond),
    )
    headers = {
        "Authorization": "Bearer credential-sentinel",
        "x-api-key": "credential-sentinel",
        "x-goog-api-key": "credential-sentinel",
    }
    with pytest.raises(ProviderBatchError, match="untrusted"):
        adapter._sync_request("GET", url, headers=headers)
    with pytest.raises(ProviderBatchError, match="untrusted"):
        await adapter._async_request("GET", url, headers=headers)
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_cls", [AnthropicBatchAdapter, GeminiBatchAdapter])
@pytest.mark.parametrize(
    "url",
    [
        "https://attacker.example/results",
        "http://api.anthropic.com/results",
        "https://user:pass@api.anthropic.com/results",
    ],
)
async def test_provider_returned_download_urls_are_not_trusted(adapter_cls, url):
    from dataclasses import replace

    adapter, submission, status, seen = _collection_fixture(adapter_cls, [])
    status = replace(status, results_url=url, raw={"response": {"responsesFile": url}})
    assistant = Assistant(kind="untrusted-download")
    with pytest.raises(ProviderBatchError):
        adapter.collect_results(
            submission.batch_id, assistant, submission=submission, status=status
        )
    with pytest.raises(ProviderBatchError):
        await adapter.acollect_results(
            submission.batch_id, assistant, submission=submission, status=status
        )
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_cls", _ADAPTERS)
@pytest.mark.parametrize("failure", [400, 401, 403, 500, "transport"])
async def test_error_tracebacks_and_logs_redact_credentials(
    adapter_cls, failure, caplog
):
    import traceback

    def respond(_request):
        if failure == "transport":
            msg = "Authorization: Bearer credential-sentinel"
            raise httpx.ReadTimeout(msg)
        return httpx.Response(
            failure, json={"error": {"message": "x-api-key credential-sentinel"}}
        )

    adapter = adapter_cls(
        api_key="credential-sentinel",
        transport=httpx.MockTransport(respond),
        async_transport=httpx.MockTransport(respond),
    )
    for asynchronous in (False, True):
        with pytest.raises((ProviderBatchError, UncertainTransportError)) as caught:  # noqa: PT012
            if asynchronous:
                await adapter._async_request("POST", adapter.base_url, is_submit=True)
            else:
                adapter._sync_request("POST", adapter.base_url, is_submit=True)
        assert "credential-sentinel" not in str(caught.value)
        assert "credential-sentinel" not in "".join(
            traceback.format_exception(caught.value)
        )
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
    assert "credential-sentinel" not in caplog.text


def test_durable_settlement_claim_survives_new_store_and_adapter(tmp_path):
    from django_ergo.assistants.provider_batch import SQLiteSettlementStore

    assistant = Assistant(kind="durable-settle", output=Classification)
    hook = _SpendEvents()
    path = tmp_path / "durable.sqlite3"
    for _ in range(2):
        adapter, submission, status, _seen = _collection_fixture(
            OpenAIBatchAdapter, ["a", "b"]
        )
        adapter.settlement_store = SQLiteSettlementStore(path)
        result = adapter.collect_results(
            submission.batch_id,
            assistant,
            submission=submission,
            status=status,
            spend_hook=hook,
        )
        assert result.ok
    assert hook.events == ["settle"]


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("case", ["empty", "duplicate", "unknown", "shuffled"])
async def test_fake_output_reconciliation(asynchronous, case):
    from django_ergo.assistants import BatchItemResult

    def result(item_id):
        return BatchItemResult(
            item_id=item_id, index=99, ok=True, status="completed", input_tokens=7
        )

    responses = {"a": result("b"), "b": result("a")} if case == "shuffled" else {}
    if case == "duplicate":
        responses = {"a": result("a"), "b": result("a")}
    if case == "unknown":
        responses = {"a": result("foreign")}
    adapter = FakeBatchClient(responses=responses)
    assistant = Assistant(kind="fake-strict")
    submission = adapter.submit_batch(assistant, {"a": "a", "b": "b"})

    async def execute():
        if asynchronous:
            return await adapter.acollect_results(
                submission.batch_id, assistant, submission=submission
            )
        return adapter.collect_results(
            submission.batch_id, assistant, submission=submission
        )

    if case in {"duplicate", "unknown"}:
        with pytest.raises(ProviderBatchError, match=r"duplicate|unknown"):
            await execute()
    else:
        collected = await execute()
        assert [item.item_id for item in collected.items] == ["a", "b"]
        assert [item.index for item in collected.items] == [0, 1]
        assert collected.total_count == 2
        assert collected.failed_count == (2 if case == "empty" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_cls", _ADAPTERS)
async def test_missing_billed_output_holds_reservation(adapter_cls):
    adapter, submission, status, _seen = _collection_fixture(
        adapter_cls, [], BatchState.CANCELLED, completed=1
    )
    assistant = Assistant(kind="ambiguous-output")
    hook = _SpendEvents()
    hook.events.append("reserve")
    with pytest.raises(UncertainTransportError):
        adapter.collect_results(
            submission.batch_id,
            assistant,
            submission=submission,
            status=status,
            spend_hook=hook,
        )
    with pytest.raises(UncertainTransportError):
        await adapter.acollect_results(
            submission.batch_id,
            assistant,
            submission=submission,
            status=status,
            spend_hook=hook,
        )
    assert hook.events == ["reserve"]


@pytest.mark.asyncio
async def test_inherited_protocol_uncertainty_hook_does_not_release():
    from django_ergo.assistants.spend import SpendHook

    events = []

    class Hook(SpendHook):
        def before_call(self, _ctx):
            events.append("reserve")
            return "reservation"

        def on_error(self, _ctx, _error):
            events.append("release")

    adapter = AnthropicBatchAdapter(
        api_key="sentinel",
        transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
        async_transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
    )
    assistant = Assistant(kind="inherited-hook")
    with pytest.raises(UncertainTransportError):
        adapter.submit_batch(assistant, ["a"], spend_hook=Hook())
    with pytest.raises(UncertainTransportError):
        await adapter.asubmit_batch(assistant, ["a"], spend_hook=Hook())
    assert events == ["reserve", "reserve"]


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_cls", _ADAPTERS)
async def test_item_errors_and_validation_failures_never_echo_credentials(adapter_cls):
    adapter, submission, status, _seen = _collection_fixture(adapter_cls, ["a", "b"])
    rows = [_output_row(adapter_cls, "a"), _output_row(adapter_cls, "b")]
    if adapter_cls is OpenAIBatchAdapter:
        rows[0]["error"] = {"message": "credential-sentinel"}
        rows[1]["response"]["body"]["choices"][0]["message"]["content"] = (
            '{"category": "credential-sentinel"}'
        )
    elif adapter_cls is AnthropicBatchAdapter:
        rows[0]["result"] = {
            "type": "credential-sentinel",
            "error": {"message": "credential-sentinel"},
        }
        rows[1]["result"]["message"]["content"][0]["input"] = {
            "score": "credential-sentinel"
        }
    else:
        rows[0]["error"] = {"message": "credential-sentinel"}
        rows[1]["response"]["candidates"][0]["content"]["parts"][0]["functionCall"][
            "args"
        ] = {"score": "credential-sentinel"}
    from dataclasses import replace

    transport = httpx.MockTransport(lambda _r: httpx.Response(200, text=_jsonl(*rows)))
    adapter._transport = transport
    adapter._async_transport = transport
    if adapter_cls is GeminiBatchAdapter:
        status = replace(status, raw={"inlinedResponses": rows})
    assistant = Assistant(kind="error-redaction", output=Classification)
    for result in (
        adapter.collect_results(
            submission.batch_id, assistant, submission=submission, status=status
        ),
        await adapter.acollect_results(
            submission.batch_id, assistant, submission=submission, status=status
        ),
    ):
        assert result.failed_count == 2
        assert all(
            "credential-sentinel" not in item.error + item.error_type + item.status
            for item in result.items
        )


def test_atomic_settlement_identity_includes_account_and_reservation():
    from dataclasses import replace

    assistant = Assistant(kind="settlement-identity", output=Classification)
    hook = _SpendEvents()
    adapter, submission, status, _seen = _collection_fixture(
        OpenAIBatchAdapter, ["a", "b"]
    )
    for api_key, reservation in [
        ("key-a", "reservation-a"),
        ("key-b", "reservation-a"),
        ("key-a", "reservation-b"),
        ("key-a", "reservation-a"),
    ]:
        adapter.api_key = api_key
        adapter.collect_results(
            submission.batch_id,
            assistant,
            submission=replace(submission, reservation=reservation),
            status=status,
            spend_hook=hook,
        )
    assert hook.events == ["settle", "settle", "settle"]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"id": ""}, {"id": None}, "bad-json"])
async def test_invalid_upload_receipt_releases_without_job_submission(payload):
    seen = []

    def respond(request):
        seen.append(request)
        assert request.url.path == "/v1/files"
        return (
            httpx.Response(200, text=payload)
            if isinstance(payload, str)
            else httpx.Response(200, json=payload)
        )

    adapter = OpenAIBatchAdapter(
        api_key="sentinel",
        transport=httpx.MockTransport(respond),
        async_transport=httpx.MockTransport(respond),
    )
    assistant = Assistant(kind="invalid-upload")
    for asynchronous in (False, True):
        hook = _SpendEvents()
        with pytest.raises(ProviderBatchError, match="upload receipt"):  # noqa: PT012
            if asynchronous:
                await adapter.asubmit_batch(assistant, ["a"], spend_hook=hook)
            else:
                adapter.submit_batch(assistant, ["a"], spend_hook=hook)
        assert hook.events == ["reserve", "release"]
    assert len(seen) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_cls", _ADAPTERS)
@pytest.mark.parametrize("kind", ["downgrade", "userinfo"])
async def test_each_provider_rejects_downgrade_and_userinfo_on_its_own_origin(
    adapter_cls, kind
):
    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(200, json={})

    adapter = adapter_cls(
        api_key="credential-sentinel",
        transport=httpx.MockTransport(respond),
        async_transport=httpx.MockTransport(respond),
    )
    url = adapter.base_url.replace(
        "https://",
        "http://" if kind == "downgrade" else "https://user:credential-sentinel@",
    )
    headers = {"Authorization": "Bearer credential-sentinel"}
    with pytest.raises(ProviderBatchError, match="untrusted"):
        adapter._sync_request("GET", url, headers=headers)
    with pytest.raises(ProviderBatchError, match="untrusted"):
        await adapter._async_request("GET", url, headers=headers)
    assert not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_failed_settlement_remains_durably_uncertain_without_repeating_hook(
    asynchronous, tmp_path
):
    from django_ergo.assistants import SQLiteSettlementStore

    class Hook(_SpendEvents):
        def after_call(self, ctx, result):
            super().after_call(ctx, result)
            msg = "credential-sentinel"
            raise RuntimeError(msg)

    hook = Hook()
    assistant = Assistant(kind="settlement-failure", output=Classification)
    path = tmp_path / "failed-settlement.sqlite3"
    for _ in range(2):
        adapter, submission, status, _seen = _collection_fixture(
            OpenAIBatchAdapter, ["a", "b"]
        )
        adapter.settlement_store = SQLiteSettlementStore(path)
        with pytest.raises(UncertainTransportError, match="reconciliation"):  # noqa: PT012
            if asynchronous:
                await adapter.acollect_results(
                    submission.batch_id,
                    assistant,
                    submission=submission,
                    status=status,
                    spend_hook=hook,
                )
            else:
                adapter.collect_results(
                    submission.batch_id,
                    assistant,
                    submission=submission,
                    status=status,
                    spend_hook=hook,
                )
    assert hook.events == ["settle"]


# ---------------------------------------------------------------------------
# P1-2: SQLiteSettlementStore FD Leak & Concurrency Regression Tests
# ---------------------------------------------------------------------------


def _open_fds_for_prefix(prefix: str) -> list[str]:
    from pathlib import Path

    proc_fd = Path("/proc/self/fd")
    if not proc_fd.is_dir():
        return []
    matched: list[str] = []
    for entry in proc_fd.iterdir():
        try:
            target = str(entry.readlink())
        except OSError:
            continue
        if target.startswith(prefix):
            matched.append(target)
    return matched


def test_sqlite_settlement_store_no_fd_leaks_sequential_and_contended(tmp_path):
    import sqlite3
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from django_ergo.assistants.provider_batch import SQLiteSettlementStore

    db_path = tmp_path / "fd_leak_check.sqlite3"
    store = SQLiteSettlementStore(db_path)

    # 1. 60 sequential claim + mark operations must leak zero FDs without gc.collect().
    for i in range(60):
        key = f"seq-key-{i}"
        assert store.claim(key) is True
        store.mark(key, "settled")
        assert store.claim(key) is False

    assert _open_fds_for_prefix(str(db_path)) == []

    # Verify WAL mode is active on the store.
    conn = sqlite3.connect(str(db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()
    assert str(mode).lower() == "wal"

    # 2. 16 concurrent threads contending on one key (triggering spin-wait loop)
    # must leave zero open FDs once threads join (without gc.collect()).
    barrier = threading.Barrier(16)

    def worker(_idx: int) -> bool:
        barrier.wait()
        claimed = store.claim("contended-key")
        if claimed:
            time.sleep(0.06)
            store.mark("contended-key", "settled")
        return claimed

    with ThreadPoolExecutor(max_workers=16) as pool:
        outcomes = list(pool.map(worker, range(16)))

    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 15
    assert _open_fds_for_prefix(str(db_path)) == []


# ---------------------------------------------------------------------------
# P1-3: GeminiBatchAdapter Positional Fallback Misattribution Regression Tests
# ---------------------------------------------------------------------------


def _gemini_entry(
    payload: dict, *, key: str | None = None, meta_key: str | None = None
) -> dict:
    entry: dict = {
        "response": {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"functionCall": {"name": "submit_output", "args": payload}}
                        ]
                    }
                }
            ],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
        }
    }
    if key is not None:
        entry["key"] = key
    if meta_key is not None:
        entry["metadata"] = {"key": meta_key}
    return entry


def test_gemini_positional_fallback_rejects_truncated_mixed_and_file_keyless():
    from django_ergo.assistants.provider_batch import BatchStatus
    from django_ergo.assistants.provider_batch import BatchSubmission

    assistant = Assistant(kind="gem_pos", output=Classification)
    items = [BatchItem("alice", "in-a"), BatchItem("bob", "in-b")]
    submission = BatchSubmission(
        batch_id="batches/gem_pos_1",
        provider="google",
        model="gemini-2.5-flash",
        item_count=2,
        item_ids=("alice", "bob"),
    )

    # 1. Truncated 1-entry inline response with missing key -> MUST raise, never assign bob to alice
    for truncated_entry in (
        _gemini_entry({"category": "bob-out", "score": 9}),
        _gemini_entry({"category": "bob-out", "score": 9}, key=""),
        _gemini_entry({"category": "bob-out", "score": 9}, meta_key=""),
    ):
        adapter = GeminiBatchAdapter(api_key="gem-key")
        status = BatchStatus(
            batch_id=submission.batch_id,
            provider="google",
            status=BatchState.COMPLETED,
            total_count=2,
            completed_count=1,
            raw={"inlinedResponses": [truncated_entry]},
        )
        with pytest.raises(ProviderBatchError):
            adapter.collect_results(
                submission.batch_id,
                assistant,
                items=items,
                submission=submission,
                status=status,
            )

    # 2. Mixed-key inline response (one keyed, one keyless) -> MUST raise
    adapter = GeminiBatchAdapter(api_key="gem-key")
    mixed_status = BatchStatus(
        batch_id=submission.batch_id,
        provider="google",
        status=BatchState.COMPLETED,
        total_count=2,
        completed_count=2,
        raw={
            "inlinedResponses": [
                _gemini_entry({"category": "a", "score": 1}, key="alice"),
                _gemini_entry({"category": "b", "score": 2}),
            ]
        },
    )
    with pytest.raises(ProviderBatchError):
        adapter.collect_results(
            submission.batch_id,
            assistant,
            items=items,
            submission=submission,
            status=mixed_status,
        )

    # 3. Keyless / empty-key row in Gemini JSONL file output -> MUST raise even if count matches
    for file_rows in (
        [
            _gemini_entry({"category": "a", "score": 1}),
            _gemini_entry({"category": "b", "score": 2}),
        ],
        [
            _gemini_entry({"category": "a", "score": 1}, key="alice"),
            _gemini_entry({"category": "b", "score": 2}, key=""),
        ],
    ):
        file_adapter = GeminiBatchAdapter(
            api_key="gem-key",
            transport=httpx.MockTransport(
                lambda _req, rows=file_rows: httpx.Response(200, text=_jsonl(*rows))
            ),
        )
        file_status = BatchStatus(
            batch_id=submission.batch_id,
            provider="google",
            status=BatchState.COMPLETED,
            total_count=2,
            completed_count=2,
            raw={"response": {"responsesFile": "files/out_keyless"}},
        )
        with pytest.raises(ProviderBatchError):
            file_adapter.collect_results(
                submission.batch_id,
                assistant,
                items=items,
                submission=submission,
                status=file_status,
            )

    # 4. Complete unkeyed inline response with len(entries) == len(items) and COMPLETED -> maps cleanly
    complete_status = BatchStatus(
        batch_id=submission.batch_id,
        provider="google",
        status=BatchState.COMPLETED,
        total_count=2,
        completed_count=2,
        raw={
            "inlinedResponses": [
                _gemini_entry({"category": "alice-cat", "score": 1}),
                _gemini_entry({"category": "bob-cat", "score": 2}),
            ]
        },
    )
    res = adapter.collect_results(
        submission.batch_id,
        assistant,
        items=items,
        submission=submission,
        status=complete_status,
    )
    assert res.ok is True
    assert res.by_id["alice"].parsed == Classification(category="alice-cat", score=1)
    assert res.by_id["bob"].parsed == Classification(category="bob-cat", score=2)


# ---------------------------------------------------------------------------
# P2-1: FakeBatchClient.asubmit_batch Async SpendHook Parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fake_batch_client_asubmit_batch_async_spend_hook_parity():
    events: list[tuple] = []

    class AsyncSpendHook:
        def __init__(self, *, allow: bool = True):
            self.allow = allow

        async def before_call(self, ctx: SpendContext):
            events.append(("before", ctx.surface, ctx.model))
            if not self.allow:
                return SpendCheckResult(allowed=False, reason="async cap hit")
            return "async-res-1"

        async def after_call(self, ctx: SpendContext, _result):
            events.append(("after", ctx.reservation))

        async def on_error(self, ctx: SpendContext, err: BaseException):
            events.append(("error", ctx.reservation, type(err).__name__))

        async def on_uncertain_error(self, ctx: SpendContext, err: BaseException):
            events.append(("uncertain", ctx.reservation, type(err).__name__))

    assistant = Assistant(kind="fake_async_hook", output=Classification)

    # 1. Successful async submit + async collect
    fake = FakeBatchClient(responses={"0": {"category": "ok", "score": 5}})
    hook = AsyncSpendHook(allow=True)
    sub = await fake.asubmit_batch(assistant, ["item-1"], spend_hook=hook)
    assert sub.reservation == "async-res-1"
    res = await fake.acollect_results(
        sub.batch_id, assistant, submission=sub, spend_hook=hook
    )
    assert res.ok is True
    assert events == [
        ("before", "provider_batch", "gemini-3.5-flash-lite"),
        ("after", "async-res-1"),
    ]

    # 2. Denied async before_call raises SpendDeniedError
    events.clear()
    with pytest.raises(SpendDeniedError, match="async cap hit"):
        await fake.asubmit_batch(
            assistant, ["item-1"], spend_hook=AsyncSpendHook(allow=False)
        )

    # 3. Definite failure awaits on_error
    events.clear()
    err_fake = FakeBatchClient(fail_submit_error=RuntimeError("boom"))
    with pytest.raises(ProviderBatchError):
        await err_fake.asubmit_batch(
            assistant, ["item-1"], spend_hook=AsyncSpendHook(allow=True)
        )
    assert events[-1] == ("error", "async-res-1", "ProviderBatchError")

    # 4. Uncertain failure awaits on_uncertain_error
    events.clear()
    unc_fake = FakeBatchClient(fail_submit_error=UncertainTransportError("lost"))
    with pytest.raises(UncertainTransportError):
        await unc_fake.asubmit_batch(
            assistant, ["item-1"], spend_hook=AsyncSpendHook(allow=True)
        )
    assert events[-1] == ("uncertain", "async-res-1", "UncertainTransportError")


# ---------------------------------------------------------------------------
# P2-2: Unconfigured Django SQLiteSettlementStore & FakeBatchClient In-Memory Default
# ---------------------------------------------------------------------------


def test_sqlite_settlement_store_unconfigured_django_raises_provider_batch_error(
    tmp_path,
):
    import os
    import subprocess
    import sys
    from pathlib import Path

    script = """
import os
from django_ergo.assistants.provider_batch import ProviderBatchError, SQLiteSettlementStore

try:
    SQLiteSettlementStore()
except ProviderBatchError:
    pass
else:
    raise AssertionError("Expected ProviderBatchError when Django settings unconfigured")

os.environ["ERGO_PROVIDER_BATCH_SETTLEMENT_PATH"] = os.environ["TEST_SETTLEMENT_PATH"]
store = SQLiteSettlementStore()
assert store.path == os.environ["TEST_SETTLEMENT_PATH"]
assert store.claim("k1") is True
store.mark("k1", "settled")
assert store.claim("k1") is False
"""
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TEST_SETTLEMENT_PATH": str(tmp_path / "env_settlements.sqlite3"),
    }
    env.pop("DJANGO_SETTINGS_MODULE", None)
    env.pop("ERGO_PROVIDER_BATCH_SETTLEMENT_PATH", None)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.asyncio
async def test_fake_batch_client_defaults_to_in_memory_store_no_stray_sqlite(
    settings, tmp_path
):
    settings.ERGO_PROVIDER_BATCH_SETTLEMENT_PATH = None
    settings.BASE_DIR = tmp_path
    assistant = Assistant(kind="fake_in_mem", output=Classification)
    hook = _SpendEvents()
    fake = FakeBatchClient(default_response={"category": "ok", "score": 4})

    sub = await fake.asubmit_batch(assistant, ["a"], spend_hook=hook)
    res1 = fake.collect_results(
        sub.batch_id, assistant, submission=sub, spend_hook=hook
    )
    res2 = await fake.acollect_results(
        sub.batch_id, assistant, submission=sub, spend_hook=hook
    )
    assert res1.ok and res2.ok
    assert hook.events == ["reserve", "settle"]
    assert not (tmp_path / ".ergo-batch-settlements.sqlite3").exists()


# ---------------------------------------------------------------------------
# P2-3: Guarded resp.json() in poll_batch / apoll_batch Across All 3 Adapters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_cls", _ADAPTERS)
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "raw_body",
    ["not-json secret-doc-leak", "[]", '"secret-doc-leak"', "123", "null"],
)
async def test_poll_batch_malformed_or_non_dict_json_raises_redacted_error(
    adapter_cls, asynchronous, raw_body
):
    import traceback

    adapter = adapter_cls(
        api_key="credential-sentinel",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, text=raw_body)),
        async_transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, text=raw_body)
        ),
    )
    batch_id = "batches/gem_1" if adapter_cls is GeminiBatchAdapter else "batch_1"
    with pytest.raises(ProviderBatchError, match="invalid JSON") as caught:  # noqa: PT012
        if asynchronous:
            await adapter.apoll_batch(batch_id)
        else:
            adapter.poll_batch(batch_id)
    tb_text = "".join(traceback.format_exception(caught.value))
    assert "secret-doc-leak" not in str(caught.value)
    assert "secret-doc-leak" not in tb_text
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


# ---------------------------------------------------------------------------
# P2-4: Strict Identifier & Percent-Encoded Path Traversal Validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_cls", _ADAPTERS)
@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "../secret",
        "batch/../../secret",
        "batch%2e%2e",
        "batch?foo=bar",
        "batch#frag",
        "bad id",
    ],
)
async def test_invalid_batch_ids_rejected_before_http(adapter_cls, bad_id):
    seen = []
    adapter = adapter_cls(
        api_key="credential-sentinel",
        transport=httpx.MockTransport(
            lambda req: (seen.append(req), httpx.Response(200))[1]
        ),
        async_transport=httpx.MockTransport(
            lambda req: (seen.append(req), httpx.Response(200))[1]
        ),
    )
    with pytest.raises(ProviderBatchError):
        adapter.poll_batch(bad_id)
    with pytest.raises(ProviderBatchError):
        await adapter.apoll_batch(bad_id)
    assert seen == []


def test_gemini_batch_path_requires_batches_prefix_and_safe_id():
    from django_ergo.assistants.provider_batch import _gemini_batch_path

    assert _gemini_batch_path("batches/gem_1") == "batches/gem_1"
    assert _gemini_batch_path("gem_1") == "batches/gem_1"
    for bad in (
        "models/gemini-2.5-flash",
        "files/secret_1",
        "/batches/gem_1",
        "batches/a/b",
        "batches/../secret",
        "batches/",
        "batches/%2e%2e",
    ):
        with pytest.raises(ProviderBatchError):
            _gemini_batch_path(bad)


@pytest.mark.asyncio
@pytest.mark.parametrize("field_name", ["output_file_id", "error_file_id"])
@pytest.mark.parametrize(
    "bad_file_id",
    ["../secret", "file_1/../../other", "file%2f1", "file?x=1", "file#y"],
)
async def test_openai_invalid_file_ids_rejected_before_http(field_name, bad_file_id):
    from dataclasses import replace

    adapter, submission, status, seen = _collection_fixture(OpenAIBatchAdapter, ["a"])
    status = replace(
        status,
        output_file_id=bad_file_id if field_name == "output_file_id" else "",
        error_file_id=bad_file_id if field_name == "error_file_id" else "",
    )
    assistant = Assistant(kind="bad_file_id", output=Classification)
    with pytest.raises(ProviderBatchError):
        adapter.collect_results(
            submission.batch_id, assistant, submission=submission, status=status
        )
    with pytest.raises(ProviderBatchError):
        await adapter.acollect_results(
            submission.batch_id, assistant, submission=submission, status=status
        )
    assert seen == []


@pytest.mark.parametrize("adapter_cls", _ADAPTERS)
@pytest.mark.parametrize(
    "traversal_suffix",
    [
        "/v1/batches/%2e%2e/files",
        "/v1/batches/%2E%2E/files",
        "/v1/batches/foo%2f..%2fbar",
        "/v1/batches/foo%2fbar",
        "/v1/batches/foo%5cbar",
        "/v1/batches/%252e%252e/files",
    ],
)
def test_validate_request_url_rejects_percent_encoded_traversal(
    adapter_cls, traversal_suffix
):
    adapter = adapter_cls(api_key="credential-sentinel")
    with pytest.raises(ProviderBatchError, match="untrusted"):
        adapter._validate_request_url(f"{adapter.base_url}{traversal_suffix}")


# ---------------------------------------------------------------------------
# P2: Strict Nested Status JSON Validation & Redacted Errors (All 6 Paths)
# ---------------------------------------------------------------------------


def _poll_malformed_status_cases():
    secret = "secret-token-XYZ"
    return [
        # OpenAI: secret-bearing invalid count strings & invalid count values
        (
            OpenAIBatchAdapter,
            {
                "id": "batch_1",
                "status": "in_progress",
                "request_counts": {"total": secret, "completed": 0, "failed": 0},
            },
        ),
        (
            OpenAIBatchAdapter,
            {
                "id": "batch_1",
                "status": "in_progress",
                "request_counts": {"total": 2, "completed": secret, "failed": 0},
            },
        ),
        (
            OpenAIBatchAdapter,
            {
                "id": "batch_1",
                "status": "in_progress",
                "request_counts": {"total": 2, "completed": 0, "failed": secret},
            },
        ),
        (
            OpenAIBatchAdapter,
            {
                "id": "batch_1",
                "status": "in_progress",
                "request_counts": {"total": True, "completed": 0, "failed": 0},
            },
        ),
        (
            OpenAIBatchAdapter,
            {
                "id": "batch_1",
                "status": "in_progress",
                "request_counts": {"total": -1, "completed": 0, "failed": 0},
            },
        ),
        (
            OpenAIBatchAdapter,
            {
                "id": "batch_1",
                "status": "in_progress",
                "request_counts": {"total": 1.5, "completed": 0, "failed": 0},
            },
        ),
        (
            OpenAIBatchAdapter,
            {
                "id": "batch_1",
                "status": "in_progress",
                "request_counts": {"total": 10**18, "completed": 0, "failed": 0},
            },
        ),
        # OpenAI: wrong nested container types for request_counts
        (
            OpenAIBatchAdapter,
            {"id": "batch_1", "status": "in_progress", "request_counts": [secret]},
        ),
        (
            OpenAIBatchAdapter,
            {"id": "batch_1", "status": "in_progress", "request_counts": []},
        ),
        (
            OpenAIBatchAdapter,
            {"id": "batch_1", "status": "in_progress", "request_counts": secret},
        ),
        (
            OpenAIBatchAdapter,
            {"id": "batch_1", "status": "in_progress", "request_counts": 123},
        ),
        (OpenAIBatchAdapter, {"id": "batch_1", "status": {"bad": secret}}),
        # Anthropic: secret-bearing invalid count strings & invalid count values
        (
            AnthropicBatchAdapter,
            {
                "id": "msgbatch_1",
                "processing_status": "in_progress",
                "request_counts": {
                    "processing": secret,
                    "succeeded": 0,
                    "errored": 0,
                    "canceled": 0,
                    "expired": 0,
                },
            },
        ),
        (
            AnthropicBatchAdapter,
            {
                "id": "msgbatch_1",
                "processing_status": "ended",
                "request_counts": {
                    "processing": 0,
                    "succeeded": secret,
                    "errored": 0,
                    "canceled": 0,
                    "expired": 0,
                },
            },
        ),
        (
            AnthropicBatchAdapter,
            {
                "id": "msgbatch_1",
                "processing_status": "ended",
                "request_counts": {
                    "processing": 0,
                    "succeeded": 0,
                    "errored": False,
                    "canceled": 0,
                    "expired": 0,
                },
            },
        ),
        (
            AnthropicBatchAdapter,
            {
                "id": "msgbatch_1",
                "processing_status": "ended",
                "request_counts": {
                    "processing": 0,
                    "succeeded": 0,
                    "errored": -5,
                    "canceled": 0,
                    "expired": 0,
                },
            },
        ),
        # Anthropic: wrong nested container types for request_counts
        (
            AnthropicBatchAdapter,
            {
                "id": "msgbatch_1",
                "processing_status": "in_progress",
                "request_counts": [secret],
            },
        ),
        (
            AnthropicBatchAdapter,
            {
                "id": "msgbatch_1",
                "processing_status": "in_progress",
                "request_counts": [],
            },
        ),
        (
            AnthropicBatchAdapter,
            {
                "id": "msgbatch_1",
                "processing_status": "in_progress",
                "request_counts": secret,
            },
        ),
        (
            AnthropicBatchAdapter,
            {
                "id": "msgbatch_1",
                "processing_status": "in_progress",
                "request_counts": 42,
            },
        ),
        (
            AnthropicBatchAdapter,
            {"id": "msgbatch_1", "processing_status": [secret]},
        ),
        # Gemini: secret-bearing invalid count strings & invalid count values
        (
            GeminiBatchAdapter,
            {
                "name": "batches/gem_1",
                "metadata": {
                    "state": "BATCH_STATE_RUNNING",
                    "batchStats": {"requestCount": secret},
                },
            },
        ),
        (
            GeminiBatchAdapter,
            {
                "name": "batches/gem_1",
                "batchStats": {"requestCount": secret},
            },
        ),
        (
            GeminiBatchAdapter,
            {
                "name": "batches/gem_1",
                "metadata": {
                    "state": "BATCH_STATE_RUNNING",
                    "batchStats": {
                        "requestCount": "2",
                        "successfulRequestCount": secret,
                    },
                },
            },
        ),
        (
            GeminiBatchAdapter,
            {
                "name": "batches/gem_1",
                "metadata": {
                    "state": "BATCH_STATE_RUNNING",
                    "batchStats": {
                        "requestCount": "2",
                        "pendingRequestCount": secret,
                    },
                },
            },
        ),
        (
            GeminiBatchAdapter,
            {
                "name": "batches/gem_1",
                "metadata": {
                    "state": "BATCH_STATE_RUNNING",
                    "batchStats": {"requestCount": True},
                },
            },
        ),
        (
            GeminiBatchAdapter,
            {
                "name": "batches/gem_1",
                "metadata": {
                    "state": "BATCH_STATE_RUNNING",
                    "batchStats": {"requestCount": "-3"},
                },
            },
        ),
        (
            GeminiBatchAdapter,
            {
                "name": "batches/gem_1",
                "metadata": {
                    "state": "BATCH_STATE_RUNNING",
                    "batchStats": {"requestCount": "999999999999999999999"},
                },
            },
        ),
        # Gemini: wrong nested container types for metadata, batchStats, error, done
        (
            GeminiBatchAdapter,
            {"name": "batches/gem_1", "metadata": [secret]},
        ),
        (
            GeminiBatchAdapter,
            {"name": "batches/gem_1", "metadata": secret},
        ),
        (
            GeminiBatchAdapter,
            {"name": "batches/gem_1", "metadata": {"batchStats": [secret]}},
        ),
        (
            GeminiBatchAdapter,
            {"name": "batches/gem_1", "metadata": {"batchStats": []}},
        ),
        (
            GeminiBatchAdapter,
            {"name": "batches/gem_1", "metadata": {"batchStats": secret}},
        ),
        (
            GeminiBatchAdapter,
            {"name": "batches/gem_1", "metadata": {"batchStats": 123}},
        ),
        (
            GeminiBatchAdapter,
            {"name": "batches/gem_1", "batchStats": [secret]},
        ),
        (
            GeminiBatchAdapter,
            {"name": "batches/gem_1", "batchStats": []},
        ),
        (
            GeminiBatchAdapter,
            {"name": "batches/gem_1", "batchStats": secret},
        ),
        (
            GeminiBatchAdapter,
            {"name": "batches/gem_1", "batchStats": 123},
        ),
        (
            GeminiBatchAdapter,
            {"name": "batches/gem_1", "done": True, "error": secret},
        ),
        (
            GeminiBatchAdapter,
            {"name": "batches/gem_1", "done": secret},
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("adapter_cls", "payload"), _poll_malformed_status_cases())
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_poll_batch_nested_invalid_values_and_types_raise_redacted_error(
    adapter_cls, payload, asynchronous
):
    import traceback

    adapter = adapter_cls(
        api_key="credential-sentinel",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=payload)),
        async_transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json=payload)
        ),
    )
    batch_id = "batches/gem_1" if adapter_cls is GeminiBatchAdapter else "batch_1"
    with pytest.raises(ProviderBatchError) as caught:  # noqa: PT012
        if asynchronous:
            await adapter.apoll_batch(batch_id)
        else:
            adapter.poll_batch(batch_id)

    exc = caught.value
    tb_text = "".join(traceback.format_exception(exc))
    assert "secret-token-XYZ" not in str(exc)
    assert "secret-token-XYZ" not in repr(exc)
    assert "secret-token-XYZ" not in tb_text
    assert exc.__cause__ is None
    assert exc.__context__ is None


def test_gemini_poll_batch_preserves_valid_zero_and_string_counts():
    payload = {
        "name": "batches/gem_ok",
        "metadata": {
            "state": "BATCH_STATE_RUNNING",
            "batchStats": {
                "requestCount": "5",
                "successfulRequestCount": "2",
                "failedRequestCount": 0,
                "pendingRequestCount": "0",
            },
        },
    }
    adapter = GeminiBatchAdapter(
        api_key="credential-sentinel",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=payload)),
    )
    status = adapter.poll_batch("batches/gem_ok")
    assert status.total_count == 5
    assert status.completed_count == 2
    assert status.failed_count == 0
    assert status.pending_count == 0


@pytest.mark.parametrize(
    "field",
    [
        "promptTokenCount",
        "candidatesTokenCount",
        "cachedContentTokenCount",
        "thoughtsTokenCount",
        "totalTokenCount",
    ],
)
@pytest.mark.parametrize("value", [True, -50, "bad"])
def test_gemini_rejects_malformed_raw_usage(field, value):
    adapter, submission, status, _ = _collection_fixture(GeminiBatchAdapter, ["a", "b"])
    status.raw["inlinedResponses"][0]["response"]["usageMetadata"][field] = value
    assistant = Assistant(kind="reconciliation", output=Classification)
    with pytest.raises(ProviderBatchError, match="invalid count"):
        adapter.collect_results(
            submission.batch_id, assistant, submission=submission, status=status
        )
