"""Offline ($0) tests for prefix-cache-friendly run_batch/arun_batch, chunking, and TieredBatchFunnel."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from django.contrib.auth import get_user_model
from pydantic import BaseModel

from django_ergo.assistants import Assistant
from django_ergo.assistants import BatchChunkContinuation
from django_ergo.assistants import BatchItem
from django_ergo.assistants import BatchItemResult
from django_ergo.assistants import BatchRunResult
from django_ergo.assistants import SpendCheckResult
from django_ergo.assistants import SpendContext
from django_ergo.assistants import SpendDeniedError
from django_ergo.assistants import TieredBatchFunnel
from django_ergo.assistants import arun_batch
from django_ergo.assistants import arun_batch_chunk
from django_ergo.assistants import run_batch
from django_ergo.assistants import run_batch_chunk
from django_ergo.assistants import zero_cash_mode
from django_ergo.async_tasks import AsyncTaskContinuation
from django_ergo.conversation.engines.claude_api import ClaudeAPIEngine
from django_ergo.decisions import BinaryAnswer
from django_ergo.decisions import BinaryQuestion
from django_ergo.decisions import ChoiceAnswer
from django_ergo.decisions import ChoiceQuestion
from django_ergo.decisions import DecisionAssistant
from django_ergo.decisions import DecisionErrorCode
from django_ergo.decisions import FakeDecisionClient
from django_ergo.decisions import ScoreAnswer
from django_ergo.decisions import ScoreQuestion
from tests.test_async_tasks import celery_eager as _celery_eager
from tests.test_async_tasks import job_models as _job_models

celery_eager = _celery_eager
job_models = _job_models

User = get_user_model()


class Verdict(BaseModel):
    label: str
    reason: str


def _claude_tool(  # noqa: PLR0913
    name: str,
    tool_input: dict,
    *,
    inp: int = 100,
    out: int = 20,
    cache_create: int = 0,
    cache_read: int = 80,
):
    return SimpleNamespace(
        id="msg_batch_1",
        content=[
            SimpleNamespace(type="tool_use", id="toolu_1", name=name, input=tool_input)
        ],
        stop_reason="tool_use",
        usage=SimpleNamespace(
            input_tokens=inp,
            output_tokens=out,
            cache_creation_input_tokens=cache_create,
            cache_read_input_tokens=cache_read,
        ),
    )


class ScriptedClaudeClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []
        self.active = 0
        self.max_active = 0
        self.messages = self

    def with_options(self, **_kwargs):
        return self

    async def create(self, **kwargs):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            self.calls.append(json.loads(json.dumps(kwargs, default=str)))
            res = self.handler(kwargs)
            if asyncio.iscoroutine(res):
                res = await res
            if isinstance(res, BaseException):
                raise res
            return res
        finally:
            self.active -= 1


def _fake_claude(handler, *, model: str = "claude-sonnet-5-5") -> ClaudeAPIEngine:
    engine = ClaudeAPIEngine(config={"model": model, "max_tokens": 256})
    engine._client = ScriptedClaudeClient(handler)
    return engine


# ---------------------------------------------------------------------------
# Boundary & Lazy Export Checks
# ---------------------------------------------------------------------------


def test_batch_exports_do_not_eagerly_import_pgvector_or_async_tasks():
    script = """
import importlib.abc
import sys

FORBIDDEN = ("pgvector", "django_ergo.async_tasks")

class BlockImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == f or fullname.startswith(f + ".") for f in FORBIDDEN):
            raise AssertionError("Forbidden eager import: " + fullname)

sys.meta_path.insert(0, BlockImports())
from django.conf import settings
settings.configure(
    INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes"],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    SECRET_KEY="test-only",
)
import django
django.setup()

import django_ergo.assistants as assistants_pkg
from django_ergo.assistants import (
    BatchItem,
    TieredBatchFunnel,
    arun_batch,
    run_batch,
    FakeBatchClient,
    OpenAIBatchAdapter,
    AnthropicBatchAdapter,
    GeminiBatchAdapter,
)
assert BatchItem(item_id="a", input="hi").item_id == "a"
assert callable(run_batch) and callable(arun_batch)
assert TieredBatchFunnel is not None
assert FakeBatchClient and OpenAIBatchAdapter and AnthropicBatchAdapter and GeminiBatchAdapter
assert hasattr(assistants_pkg, "poll_provider_batch_step")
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


def test_batch_input_normalization_and_validation():
    with pytest.raises(TypeError, match="not a raw string"):
        run_batch(Assistant(kind="k", output=Verdict), "oops")

    with pytest.raises(ValueError, match="Duplicate batch item_id"):
        run_batch(
            Assistant(kind="k", output=Verdict),
            [BatchItem("dup", "a"), BatchItem("dup", "b")],
        )

    with pytest.raises(ValueError, match="max_concurrency"):
        run_batch(Assistant(kind="k", output=Verdict), ["a"], max_concurrency=0)

    with pytest.raises(ValueError, match="max_concurrency"):
        run_batch(Assistant(kind="k", output=Verdict), ["a"], max_concurrency=True)  # type: ignore[arg-type]

    empty = run_batch(Assistant(kind="k", output=Verdict), [])
    assert empty.ok is True
    assert empty.total_count == 0


# ---------------------------------------------------------------------------
# Prefix-Cache Stability & Bounded Concurrency (Sync + Async)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_arun_batch_prefix_stability_and_bounded_concurrency():
    async def handler(kwargs):
        await asyncio.sleep(0.02)
        user_text = kwargs["messages"][-1]["content"][0]["text"]
        return _claude_tool(
            "submit_output",
            {"label": f"ok:{user_text}", "reason": "matched"},
            inp=50,
            out=10,
            cache_read=200,
        )

    engine = _fake_claude(handler)
    assistant = Assistant(
        kind="classifier",
        instructions="Classify every input consistently.",
        output=Verdict,
    )
    items = [BatchItem(f"doc-{i}", f"payload-{i}") for i in range(6)]
    result = await assistant.arun_batch(
        items,
        max_concurrency=2,
        shared_prefix="SHARED RUBRIC v1",
        engine=engine,
    )

    assert isinstance(result, BatchRunResult)
    assert result.ok is True
    assert result.total_count == 6
    assert result.succeeded_count == 6
    assert result.failed_count == 0
    assert engine._client.max_active <= 2
    assert result.input_tokens == 300
    assert result.output_tokens == 60
    assert result.cache_read_input_tokens == 1200
    assert result.cost_usd is not None and result.cost_usd > 0

    # Every call has the exact same system prompt + tools schema prefix first.
    systems = {call["system"] for call in engine._client.calls}
    tools_dumps = {
        json.dumps(call["tools"], sort_keys=True) for call in engine._client.calls
    }
    assert systems == {"Classify every input consistently.\n\nSHARED RUBRIC v1"}
    assert len(tools_dumps) == 1
    assert result.get("doc-3").parsed == Verdict(label="ok:payload-3", reason="matched")


@pytest.mark.django_db(transaction=True)
def test_run_batch_sync_and_decision_assistant_convenience_methods():
    user = User.objects.create_user(username="batch-sync-user", password="pw")

    def handler(kwargs):
        user_text = kwargs["messages"][-1]["content"][0]["text"]
        return _claude_tool("submit_output", {"label": user_text, "reason": "sync"})

    engine = _fake_claude(handler)
    assistant = Assistant(kind="sync_batch", instructions="Sys", output=Verdict)

    sync_res = assistant.run_batch(
        {"a": "alpha", "b": "beta"},
        max_concurrency=1,
        user=user,
        engine=engine,
    )
    assert sync_res.ok is True
    assert sync_res.by_id["a"].parsed == Verdict(label="alpha", reason="sync")
    assert sync_res.by_id["b"].parsed == Verdict(label="beta", reason="sync")

    # DecisionAssistant.run_batch & arun_batch
    client = FakeDecisionClient(
        handler=lambda inp, _q, _m: {
            "safe": BinaryAnswer(0.95 if "clean" in str(inp) else 0.1)
        }
    )
    decision_assistant = DecisionAssistant(
        kind="safety_batch",
        questions={"safe": BinaryQuestion("Is this safe?")},
        persist=False,
        client=client,
    )
    d_res = decision_assistant.run_batch(
        ["clean text", "risky text"], max_concurrency=2
    )
    assert d_res.ok is True
    assert d_res.total_count == 2
    assert d_res.get("0").parsed["safe"].noul == pytest.approx(0.95)
    assert d_res.get("1").parsed["safe"].noul == pytest.approx(0.1)


# ---------------------------------------------------------------------------
# Per-Item Error Isolation, SpendDeniedError, UncertainTransportError, Resume
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_per_item_isolation_no_retry_uncertain_and_idempotent_resume():
    calls_per_item: dict[str, int] = {}
    hook_events: list[tuple] = []

    class TrackingHook:
        def before_call(self, ctx: SpendContext):
            item_id = ctx.metadata.get("batch_item_id")
            if item_id == "deny-me":
                return SpendCheckResult(allowed=False, reason="Cap reached for item")
            return f"res-{item_id}"

        def after_call(self, ctx: SpendContext, result):
            hook_events.append(("after", ctx.metadata.get("batch_item_id"), result.ok))

        def on_error(self, ctx: SpendContext, error: BaseException):
            hook_events.append(
                ("error", ctx.metadata.get("batch_item_id"), type(error).__name__)
            )

        def on_uncertain_error(self, ctx: SpendContext, error: BaseException):
            hook_events.append(
                ("uncertain", ctx.metadata.get("batch_item_id"), type(error).__name__)
            )

    fail_once = {"retry-me": True}

    def handler(kwargs):
        user_text = kwargs["messages"][-1]["content"][0]["text"]
        calls_per_item[user_text] = calls_per_item.get(user_text, 0) + 1
        if user_text == "uncertain-payload":
            msg = "socket dropped after send"
            raise httpx.ReadTimeout(msg)
        if user_text == "boom-payload" and fail_once["retry-me"]:
            fail_once["retry-me"] = False
            msg = "transient bug"
            raise RuntimeError(msg)
        return _claude_tool("submit_output", {"label": user_text, "reason": "ok"})

    engine = _fake_claude(handler)
    assistant = Assistant(
        kind="isolated_batch",
        instructions="Isolate failures.",
        output=Verdict,
        spend_hook=TrackingHook(),
    )
    items = [
        BatchItem("ok-1", "good-payload"),
        BatchItem("deny-me", "denied-payload"),
        BatchItem("uncertain-1", "uncertain-payload"),
        BatchItem("flaky-1", "boom-payload"),
    ]
    checkpoint_cache: dict[str, BatchItemResult] = {}
    seen_callbacks: list[str] = []

    first = await arun_batch(
        assistant,
        items,
        max_concurrency=2,
        engine=engine,
        result_cache=checkpoint_cache,
        cache_namespace="isolation-resume",
        on_item_result=lambda r: seen_callbacks.append(r.item_id),
    )

    assert first.ok is False
    assert first.total_count == 4
    assert first.succeeded_count == 1
    assert first.failed_count == 3
    assert first.spend_denied_count == 1
    assert first.uncertain_count == 1
    assert set(seen_callbacks) == {"ok-1", "deny-me", "uncertain-1", "flaky-1"}

    assert first.by_id["ok-1"].ok is True
    assert first.by_id["deny-me"].spend_denied is True
    assert first.by_id["deny-me"].status == "spend_denied"
    assert first.by_id["uncertain-1"].uncertain_transport is True
    assert first.by_id["uncertain-1"].status == "uncertain_transport"
    assert first.by_id["flaky-1"].ok is False
    assert first.by_id["flaky-1"].error_type == "other"
    assert "transient bug" in first.by_id["flaky-1"].error

    # Uncertain item was NEVER retried, denied item never hit the model.
    assert calls_per_item == {
        "good-payload": 1,
        "uncertain-payload": 1,
        "boom-payload": 1,
    }
    assert ("uncertain", "uncertain-1", "UncertainTransportError") in hook_events

    # Resume using checkpoint_cache:
    # - ok-1 is skipped from cache (zero new model calls / zero double-bill)
    # - uncertain-1 is ALSO skipped (NEVER re-dispatched / double-billed!)
    # - flaky-1 retries and succeeds
    # - deny-me retries (now allowed if hook allows, still denied here)
    resumed = await arun_batch(
        assistant,
        items,
        max_concurrency=2,
        engine=engine,
        result_cache=checkpoint_cache,
        cache_namespace="isolation-resume",
    )
    assert resumed.by_id["ok-1"].skipped_from_cache is True
    assert resumed.by_id["ok-1"].cost_usd == Decimal(0)
    assert resumed.by_id["uncertain-1"].skipped_from_cache is True
    assert resumed.by_id["uncertain-1"].uncertain_transport is True
    assert resumed.by_id["flaky-1"].ok is True
    assert resumed.by_id["flaky-1"].parsed == Verdict(label="boom-payload", reason="ok")
    assert calls_per_item["good-payload"] == 1
    assert calls_per_item["uncertain-payload"] == 1
    assert calls_per_item["boom-payload"] == 2


@pytest.mark.django_db(transaction=True)
async def test_batch_zero_cash_mode_blocks_paid_dispatch():
    engine = _fake_claude(
        lambda _kw: _claude_tool("submit_output", {"label": "never", "reason": "no"})
    )
    assistant = Assistant(kind="zc_batch", output=Verdict)

    with zero_cash_mode():
        res = await assistant.arun_batch(["item-1", "item-2"], engine=engine)

    assert res.ok is False
    assert res.failed_count == 2
    assert len(engine._client.calls) == 0
    assert all("Zero-cash mode" in item.error for item in res.items)


# ---------------------------------------------------------------------------
# Celery AsyncTaskContinuation Chunking Helper
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_arun_batch_chunk_and_continuation_helper():
    engine = _fake_claude(
        lambda kw: _claude_tool(
            "submit_output",
            {"label": kw["messages"][-1]["content"][0]["text"], "reason": "chunk"},
        )
    )
    assistant = Assistant(kind="chunk_batch", output=Verdict)
    items = [BatchItem(f"id-{i}", f"text-{i}") for i in range(5)]

    c1 = await arun_batch_chunk(
        assistant,
        items,
        offset=0,
        chunk_size=2,
        countdown=30,
        args=("arg1",),
        kwargs={"job": "abc"},
        engine=engine,
    )
    assert c1.has_more is True
    assert c1.next_offset == 2
    assert c1.batch_result.succeeded_count == 2
    assert isinstance(c1.continuation, AsyncTaskContinuation)
    assert c1.continuation.countdown == 30
    assert c1.continuation.args == ("arg1",)
    assert c1.continuation.kwargs == {"job": "abc", "offset": 2}
    assert isinstance(c1.as_task_result(), AsyncTaskContinuation)

    c2 = run_batch_chunk(
        assistant,
        items,
        offset=c1.continuation.kwargs["offset"],
        chunk_size=2,
        engine=engine,
    )
    assert c2.has_more is True
    assert c2.next_offset == 4

    final = BatchChunkContinuation(
        assistant,
        items,
        offset=c2.continuation.kwargs["offset"],
        chunk_size=2,
        engine=engine,
    )
    assert isinstance(final, BatchRunResult)
    assert final.ok is True
    assert final.succeeded_count == 1
    assert final.items[0].item_id == "id-4"


# ---------------------------------------------------------------------------
# TieredBatchFunnel (900-Question Packing + Replay Cache + Tier-2/3 Escalation)
# ---------------------------------------------------------------------------


def _funnel_t1_handler(input_data, questions, _model):
    answers = {}
    raw_text = "\n".join(getattr(b, "text", str(b)) for b in input_data)
    sections = raw_text.split("[Item ")
    for q_key in questions:
        prefix = q_key.split("__", 1)[0]
        section = next((s for s in sections if s.startswith(f"{prefix}]")), "")
        if "clear-spam" in section:
            answers[q_key] = ChoiceAnswer(
                choice="spam",
                probabilities={"spam": 0.96, "ham": 0.04},
                confidence=0.96,
            )
        elif "clear-ham" in section:
            answers[q_key] = ChoiceAnswer(
                choice="ham",
                probabilities={"spam": 0.03, "ham": 0.97},
                confidence=0.97,
            )
        elif "critical-edge" in section:
            answers[q_key] = ChoiceAnswer(
                choice="ham",
                probabilities={"spam": 0.48, "ham": 0.52},
                confidence=0.52,
            )
        else:
            answers[q_key] = ChoiceAnswer(
                choice="spam",
                probabilities={"spam": 0.60, "ham": 0.40},
                confidence=0.60,
            )
    return answers


@pytest.mark.django_db(transaction=True)
async def test_tiered_batch_funnel_packing_auto_accept_and_escalation():
    t1_client = FakeDecisionClient(handler=_funnel_t1_handler)
    replay_cache: dict = {}
    tier1 = DecisionAssistant(
        kind="funnel_t1",
        questions={
            "kind": ChoiceQuestion(
                "Spam or ham?",
                {"spam": "Unsolicited spam", "ham": "Legitimate message"},
            )
        },
        persist=False,
        replay_cache=replay_cache,
        client=t1_client,
    )

    t2_calls: list[str] = []
    t3_calls: list[str] = []
    tier2_engine = _fake_claude(
        lambda kw: (
            t2_calls.append(kw["messages"][-1]["content"][0]["text"]),
            _claude_tool(
                "submit_output", {"label": "tier2_resolved", "reason": "ambiguous"}
            ),
        )[1]
    )
    tier3_engine = _fake_claude(
        lambda kw: (
            t3_calls.append(kw["messages"][-1]["content"][0]["text"]),
            _claude_tool(
                "submit_output", {"label": "tier3_resolved", "reason": "critical"}
            ),
        )[1]
    )
    tier2 = Assistant(
        kind="funnel_t2",
        instructions="Review ambiguous.",
        output=Verdict,
        engine=tier2_engine,
    )
    tier3 = Assistant(
        kind="funnel_t3",
        instructions="Deep review.",
        output=Verdict,
        engine=tier3_engine,
    )

    funnel = TieredBatchFunnel(
        tier1=tier1,
        tier2=tier2,
        escalation_assistants={"tier2": tier2, "tier3": tier3},
        confidence_threshold=0.85,
        tier_selector=lambda item, _res: "tier3"
        if "critical" in item.item_id
        else "tier2",
        batch_size=3,  # force 2 packed Tier-1 calls across 5 items (3 + 2)
        shared_prefix="FUNNEL POLICY v1",
    )

    items = [
        BatchItem("a1", "clear-spam message"),
        BatchItem("a2", "clear-ham message"),
        BatchItem("e1", "ambiguous borderline message"),
        BatchItem("a3", "clear-ham another"),
        BatchItem("critical-1", "critical-edge message"),
    ]
    summary = await funnel.arun(items, cache_namespace="packing-replay")

    assert summary.ok is True
    assert summary.total_count == 5
    assert summary.accepted_count == 3
    assert summary.escalated_count == 2
    assert summary.tier1_calls == 2  # packed 3 + 2 across 5 items!
    assert summary.tier2_calls == 2  # only e1 -> tier2 and critical-1 -> tier3
    assert summary.tier1_packed_calls_saved == 3  # 5 items in 2 calls
    assert summary.tier2_calls_avoided == 3
    assert summary.calls_saved == 6
    assert summary.acceptance_rate == pytest.approx(0.6)
    assert summary.escalation_rate == pytest.approx(0.4)
    assert len(t1_client.calls) == 2

    assert summary.get("a1").tier == "tier1"
    assert summary.get("a1").accepted_at_tier1 is True
    assert summary.get("a1").output["kind"].choice == "spam"
    assert summary.get("e1").tier == "tier2"
    assert summary.get("e1").escalated is True
    assert summary.get("e1").output == Verdict(
        label="tier2_resolved", reason="ambiguous"
    )
    assert summary.get("critical-1").tier == "tier3"
    assert summary.get("critical-1").output == Verdict(
        label="tier3_resolved", reason="critical"
    )
    assert len(t2_calls) == 1 and len(t3_calls) == 1

    # Running the exact same items again hits Tier-1 replay cache (0 new Tier-1 client calls!).
    assert len(replay_cache) == 2
    summary2 = funnel.run(items, cache_namespace="packing-replay")
    assert summary2.accepted_count == 3
    assert len(t1_client.calls) == 2  # unchanged due to replay_cache!


@pytest.mark.django_db(transaction=True)
async def test_tiered_batch_funnel_zero_cash_and_spend_denied_isolation():
    # Binary + Score answers and custom escalation_predicate + SpendDenied isolation
    t1_client = FakeDecisionClient(
        handler=lambda inp, q, _m: {
            k: BinaryAnswer(0.95 if "easy" in str(inp) else 0.55) for k in q
        }
    )
    tier1 = DecisionAssistant(
        kind="zc_t1",
        questions={"ok": BinaryQuestion("Good?")},
        persist=False,
        client=t1_client,
    )
    t2_engine = _fake_claude(
        lambda _kw: _claude_tool("submit_output", {"label": "never", "reason": "no"})
    )
    tier2 = Assistant(kind="zc_t2", output=Verdict)

    funnel = TieredBatchFunnel(
        tier1=tier1,
        tier2=tier2,
        confidence_threshold=0.80,
        pack_questions=False,
    )
    with zero_cash_mode():
        summary = await funnel.arun(["easy case", "hard case"], tier2_engine=t2_engine)

    # Free Tier-1 accepted "easy case", escalated "hard case", and zero_cash_mode refused Tier-2!
    assert summary.accepted_count == 1
    assert summary.escalated_count == 1
    assert summary.get("0").ok is True
    assert summary.get("1").ok is False
    assert "Zero-cash mode" in summary.get("1").error
    assert len(t2_engine._client.calls) == 0

    # When Tier-1 itself hits SpendDeniedError, it MUST NOT escalate to Tier-2!
    class DenyAllHook:
        def before_call(self, _ctx):
            msg = "Tier-1 budget exhausted"
            raise SpendDeniedError(msg)

        def after_call(self, _ctx, _res):
            pass

        def on_error(self, _ctx, _err):
            pass

    denied_funnel = TieredBatchFunnel(
        tier1=tier1,
        tier2=tier2,
        tier1_spend_hook=DenyAllHook(),
        pack_questions=True,
    )
    denied_summary = await denied_funnel.arun(
        ["item a", "item b"], tier2_engine=t2_engine
    )
    assert denied_summary.accepted_count == 0
    assert denied_summary.escalated_count == 0
    assert denied_summary.failed_count == 2
    assert all(item.spend_denied for item in denied_summary.items)
    assert len(t2_engine._client.calls) == 0

    # ScoreQuestion confidence & escalation_predicate coverage
    score_client = FakeDecisionClient(
        answers={
            "quality": ScoreAnswer(
                score=2.0,
                probabilities={"0": 0.05, "1": 0.15, "2": 0.80},
                level_count=3,
            )
        }
    )
    score_t1 = DecisionAssistant(
        kind="score_t1",
        questions={"quality": ScoreQuestion("Rate", ["Low", "Med", "High"])},
        persist=False,
        client=score_client,
    )
    score_funnel = TieredBatchFunnel(
        tier1=score_t1,
        tier2=tier2,
        pack_questions=False,
        escalation_predicate=lambda res, _item: res.get("quality").score < 2.0,
    )
    score_res = await score_funnel.arun(["high quality"])
    assert score_res.ok is True
    assert score_res.accepted_count == 1
    assert score_res.get("0").tier == "tier1"
    assert score_res.get("0").output["quality"].score == pytest.approx(2.0)

    # Confirm explicit DecisionErrorCode.SPEND_DENIED result also never escalates.
    err_client = FakeDecisionClient(error_code=DecisionErrorCode.SPEND_DENIED)
    err_t1 = DecisionAssistant(
        kind="err_t1",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        client=err_client,
    )
    err_res = await TieredBatchFunnel(
        tier1=err_t1, tier2=tier2, pack_questions=False
    ).arun(["x"], tier2_engine=t2_engine)
    assert err_res.escalated_count == 0
    assert err_res.get("0").spend_denied is True


class _OfflineBatchRunner:
    def __init__(self):
        self.instructions = "initial policy"
        self.model = "offline-model-a"
        self.calls = []

    async def arun(self, value, **_kwargs):
        self.calls.append(value)
        return SimpleNamespace(
            ok=True,
            parsed=value,
            call=SimpleNamespace(
                input_tokens=7, output_tokens=2, cost_usd=Decimal("0.01")
            ),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_key", [False, True])
async def test_batch_cache_request_identity_prevents_cross_tenant_and_request_leaks(
    custom_key,
):
    runner = _OfflineBatchRunner()
    cache = {}
    options = {
        "result_cache": cache,
        "cache_key_fn": (lambda _item: "colliding-key") if custom_key else None,
    }
    first = await arun_batch(
        runner, ["tenant-A-secret"], cache_namespace="tenant-A", **options
    )
    second = await arun_batch(
        runner, ["tenant-B-secret"], cache_namespace="tenant-B", **options
    )
    assert first.items[0].parsed == "tenant-A-secret"
    assert second.items[0].parsed == "tenant-B-secret"
    assert len(runner.calls) == 2
    replay = await arun_batch(
        runner, ["tenant-B-secret"], cache_namespace="tenant-B", **options
    )
    assert replay.skipped_count == 1
    assert len(runner.calls) == 2
    # Every request-affecting field invalidates an otherwise identical item/custom key.
    await arun_batch(runner, ["changed input"], cache_namespace="tenant-B", **options)
    runner.instructions = "changed policy"
    await arun_batch(runner, ["changed input"], cache_namespace="tenant-B", **options)
    runner.model = "offline-model-b"
    await arun_batch(runner, ["changed input"], cache_namespace="tenant-B", **options)
    await arun_batch(
        runner,
        ["changed input"],
        cache_namespace="tenant-B",
        temperature=0.25,
        **options,
    )
    await arun_batch(
        runner,
        ["changed input"],
        cache_namespace="tenant-B",
        instructions="override",
        **options,
    )
    await arun_batch(
        runner,
        ["changed input"],
        cache_namespace="tenant-B",
        response_format={"type": "json_object"},
        **options,
    )
    assert len(runner.calls) == 8
    # Corrupted/misfiled cache envelopes fail identity validation.
    for key in list(cache):
        cache[key] = {"identity": "wrong", "item_id": "0", "result": first.items[0]}
    checked = await arun_batch(
        runner, ["tenant-B-secret"], cache_namespace="tenant-B", **options
    )
    assert not checked.skipped_count
    assert checked.items[0].parsed == "tenant-B-secret"


@pytest.mark.asyncio
async def test_cache_default_scope_isolates_runner_instances_and_item_ids():
    cache = {}
    first = _OfflineBatchRunner()
    second = _OfflineBatchRunner()
    options = {"result_cache": cache, "cache_key_fn": lambda _item: "same"}
    await arun_batch(first, ["secret"], **options)
    result = await arun_batch(second, ["different"], **options)
    assert result.items[0].parsed == "different"
    await arun_batch(
        first,
        [BatchItem("a", "one"), BatchItem("b", "two")],
        cache_namespace="explicit-resume",
        **options,
    )
    replay = await arun_batch(
        first,
        [BatchItem("a", "one"), BatchItem("b", "two")],
        cache_namespace="explicit-resume",
        **options,
    )
    assert [item.parsed for item in replay.items] == ["one", "two"]
    assert replay.skipped_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("packed", [False, True])
async def test_funnel_shared_cache_isolates_tenants_and_tiers(packed):
    calls = []

    def handler(inp, questions, _model):
        calls.append(str(inp))
        return {key: BinaryAnswer(0.55) for key in questions}

    client = FakeDecisionClient(handler=handler)
    # Share both item caches and the underlying decision replay cache.
    cache = {}
    replay = {}
    tier1 = DecisionAssistant(
        kind="isolated-t1",
        questions={"safe": BinaryQuestion("Safe?")},
        persist=False,
        replay_cache=replay,
        client=client,
    )
    tier2 = _OfflineBatchRunner()
    funnel = TieredBatchFunnel(tier1=tier1, tier2=tier2, pack_questions=packed)
    kwargs = {
        "tier1_cache": cache,
        "tier2_cache": cache,
        "cache_key_fn": lambda _item: "collision",
    }
    first = await funnel.arun(["tenant-A"], cache_namespace="A", **kwargs)
    second = await funnel.arun(["tenant-B"], cache_namespace="B", **kwargs)
    assert first.items[0].output == "tenant-A"
    assert second.items[0].output == "tenant-B"
    assert len(calls) == 2
    assert tier2.calls == ["tenant-A", "tenant-B"]
    replayed = await funnel.arun(["tenant-B"], cache_namespace="B", **kwargs)
    assert replayed.items[0].skipped_from_cache
    assert len(calls) == 2
    assert tier2.calls == ["tenant-A", "tenant-B"]
    # Same input, distinct tenant still makes an isolated Tier-1 decision call.
    await funnel.arun(["tenant-B"], cache_namespace="C", **kwargs)
    assert len(calls) == 3


@pytest.mark.parametrize("asynchronous", [False, True])
def test_warm_prefix_finishes_first_item_before_parallel_dispatch(asynchronous):
    events = []

    class Runner:
        async def arun(self, value, **_kwargs):
            events.append(("start", value))
            if value != 0:
                assert ("finish", 0) in events
            await asyncio.sleep(0.01)
            events.append(("finish", value))
            return SimpleNamespace(ok=True, parsed=value)

    if asynchronous:
        result = asyncio.run(
            arun_batch(Runner(), list(range(5)), warm_prefix=True, max_concurrency=4)
        )
    else:
        result = run_batch(
            Runner(), list(range(5)), warm_prefix=True, max_concurrency=4
        )
    assert result.ok
    assert events[:2] == [("start", 0), ("finish", 0)]
    assert set(events[2:6]) == {("start", value) for value in range(1, 5)}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("cancel_after_first", [False, True])
def test_serialized_continuations_redelivery_cancellation_and_full_aggregation(
    job_models, celery_eager, cancel_after_first
):
    from django_ergo.assistants.batch import summarize_batch_results
    from django_ergo.async_tasks import AsyncTaskStatus

    job_cls, events, behavior = job_models
    runner = _OfflineBatchRunner()
    checkpoint = {}
    offsets = []
    payload = [f"item-{idx}" for idx in range(5)]

    def execute(instance, payload, offset=0, state=None):
        offsets.append(offset)
        state = json.loads(json.dumps(state or {}))
        options = {
            "offset": offset,
            "chunk_size": 2,
            "result_cache": checkpoint,
            "cache_namespace": f"job-{instance.pk}",
            "kwargs": {"payload": payload},
        }
        chunk = run_batch_chunk(runner, payload, **options)
        # Redeliver the identical JSON task payload before advancing its continuation.
        duplicate = run_batch_chunk(runner, json.loads(json.dumps(payload)), **options)
        assert duplicate.batch_result.skipped_count == len(chunk.batch_result.items)
        assert duplicate.batch_result.input_tokens == 0
        for result in (*chunk.batch_result.items, *duplicate.batch_result.items):
            state.setdefault(
                result.item_id,
                {
                    "item_id": result.item_id,
                    "index": int(result.item_id),
                    "ok": result.ok,
                    "status": result.status,
                    "parsed": result.parsed,
                    "input_tokens": result.input_tokens,
                    "output_tokens": result.output_tokens,
                    "cost_usd": str(result.cost_usd),
                },
            )
        instance.output = json.dumps(state)
        instance.save(update_fields=["output"])
        if chunk.has_more:
            continuation = chunk.continuation
            wire = json.loads(
                json.dumps(
                    {
                        "args": continuation.args,
                        "kwargs": {**continuation.kwargs, "state": state},
                        "countdown": continuation.countdown,
                        "apply_options": continuation.apply_options,
                    }
                )
            )
            restored = AsyncTaskContinuation(
                args=tuple(wire["args"]),
                kwargs=wire["kwargs"],
                countdown=wire["countdown"],
                apply_options=wire["apply_options"],
            )
            if cancel_after_first:
                instance.async_work_cancel(revoker=lambda *_args, **_kwargs: None)
            return restored
        return chunk.batch_result

    behavior["on_impl"] = execute
    job = job_cls.objects.create(title="serialized-assistant-batch")
    job.async_work_start(payload=json.loads(json.dumps(payload)))
    job.refresh_from_db()
    saved = json.loads(job.output)
    aggregated = summarize_batch_results(
        [
            BatchItemResult(**{**row, "cost_usd": Decimal(row["cost_usd"])})
            for row in saved.values()
        ]
    )
    count = 2 if cancel_after_first else 5
    assert len(runner.calls) == count
    assert aggregated.total_count == count
    assert aggregated.input_tokens == count * 7
    assert aggregated.output_tokens == count * 2
    assert aggregated.cost_usd == count * Decimal("0.01")
    assert offsets == ([0] if cancel_after_first else [0, 2, 4])
    assert job.async_work_status == (
        AsyncTaskStatus.CANCELLED if cancel_after_first else AsyncTaskStatus.COMPLETED
    )
    assert events["completed"] == ([] if cancel_after_first else [job.pk])


@pytest.mark.asyncio
async def test_cache_identity_tracks_schema_metadata_and_mutable_engine_parameters():
    runner = _OfflineBatchRunner()
    cache = {}
    options = {"result_cache": cache, "cache_namespace": "explicit-scope"}
    engine = SimpleNamespace(model="model-a", config={"temperature": 0.1})
    await arun_batch(runner, ["same input"], engine=engine, **options)
    engine.model = "model-b"
    await arun_batch(runner, ["same input"], engine=engine, **options)
    engine.config["temperature"] = 0.2
    await arun_batch(runner, ["same input"], engine=engine, **options)
    runner.output = Verdict
    await arun_batch(runner, ["same input"], engine=engine, **options)
    await arun_batch(
        runner, ["same input"], engine=engine, metadata={"tenant": "A"}, **options
    )
    await arun_batch(
        runner, ["same input"], engine=engine, metadata={"tenant": "B"}, **options
    )
    assert len(runner.calls) == 6


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("packed", [False, True])
async def test_funnel_persisted_decision_replay_is_tenant_scoped(packed):
    client = FakeDecisionClient(
        handler=lambda _inp, questions, _model: {
            key: BinaryAnswer(0.99) for key in questions
        }
    )
    tier1 = DecisionAssistant(
        kind="persisted-scope",
        questions={"safe": BinaryQuestion("Safe?")},
        persist=True,
        client=client,
    )
    funnel = TieredBatchFunnel(
        tier1=tier1, tier2=_OfflineBatchRunner(), pack_questions=packed
    )
    await funnel.arun(["identical input"], cache_namespace="tenant-A")
    await funnel.arun(["identical input"], cache_namespace="tenant-B")
    assert len(client.calls) == 2
    replay = await funnel.arun(["identical input"], cache_namespace="tenant-A")
    assert replay.ok
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_funnel_rejects_misfiled_decision_replay_payload():
    class MisfiledCache:
        def __init__(self):
            self.payload = None

        def get(self, _key):
            return self.payload

        def __setitem__(self, _key, value):
            self.payload = value

    client = FakeDecisionClient(
        handler=lambda _inp, questions, _model: {
            key: BinaryAnswer(0.99) for key in questions
        }
    )
    tier1 = DecisionAssistant(
        kind="misfiled-replay",
        questions={"safe": BinaryQuestion("Safe?")},
        persist=False,
        replay_cache=MisfiledCache(),
        client=client,
    )
    funnel = TieredBatchFunnel(tier1=tier1, tier2=_OfflineBatchRunner())
    await funnel.arun(["secret-A"], cache_namespace="tenant-A")
    await funnel.arun(["secret-B"], cache_namespace="tenant-B")
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_default_run_scope_prevents_cross_run_reuse_even_for_one_runner():
    runner = _OfflineBatchRunner()
    cache = {}
    await arun_batch(runner, ["same input"], result_cache=cache)
    result = await arun_batch(runner, ["same input"], result_cache=cache)
    assert not result.skipped_count
    assert len(runner.calls) == 2


@pytest.mark.asyncio
async def test_canonical_fingerprint_distinguishes_input_types_and_ignores_mapping_order():
    runner = _OfflineBatchRunner()
    options = {"result_cache": {}, "cache_namespace": "typed"}
    await arun_batch(runner, [{1: "value"}], **options)
    await arun_batch(runner, [{"1": "value"}], **options)
    await arun_batch(runner, [{"a": 1, "b": 2}], **options)
    replay = await arun_batch(runner, [{"b": 2, "a": 1}], **options)
    assert len(runner.calls) == 3
    assert replay.skipped_count == 1


@pytest.mark.asyncio
async def test_bytes_media_and_decision_inputs_never_collide_on_buffer_reuse():
    from django_ergo.assistants import MediaPart
    from django_ergo.assistants.batch import _request_digest
    from django_ergo.decisions.types import DecisionImageInput

    # Exercise freed & reallocated equal-length byte buffers (pymalloc reuse hazard).
    runner = _OfflineBatchRunner()
    cache = {}
    options = {"result_cache": cache, "cache_namespace": "bytes-no-collision"}

    for idx in range(12):
        raw_bytes = f"img-payload-{idx:04d}".encode()
        part = MediaPart(mime_type="image/png", data=raw_bytes)
        res = await arun_batch(runner, [BatchItem("same-id", part)], **options)
        assert res.skipped_count == 0
        assert res.items[0].parsed.data == raw_bytes
        del raw_bytes, part

    assert len(runner.calls) == 12

    # DecisionImageInput with distinct same-length payloads must produce distinct digests.
    d1 = _request_digest(DecisionImageInput(data=b"AAAA1111", mime_type="image/png"))
    d2 = _request_digest(DecisionImageInput(data=b"BBBB2222", mime_type="image/png"))
    d1_again = _request_digest(
        DecisionImageInput(data=bytes(bytearray(b"AAAA1111")), mime_type="image/png")
    )
    assert d1 != d2
    assert d1 == d1_again

    # bytes vs str with same characters never collide.
    assert _request_digest(b"abc") != _request_digest("abc")
    assert _request_digest(b"abc") == _request_digest(bytearray(b"abc"))
    assert _request_digest(b"abc") == _request_digest(memoryview(b"abc"))


@pytest.mark.django_db(transaction=True)
async def test_cross_run_resume_with_fresh_models_rich_types_and_uncertain_items():
    import datetime
    import enum
    import uuid

    from asgiref.sync import sync_to_async

    from django_ergo.assistants import MediaPart
    from django_ergo.assistants.batch import _request_digest
    from django_ergo.conversation.structured_types import UncertainTransportError

    class Priority(enum.Enum):
        LOW = 1
        HIGH = 2

    class Mode(enum.StrEnum):
        FAST = "fast"
        DEEP = "deep"

    class OtherMode(enum.StrEnum):
        FAST = "fast"

    user1 = await sync_to_async(User.objects.create_user)(
        username="resume-u1", password="pw"
    )
    user2 = await sync_to_async(User.objects.create_user)(
        username="resume-u2", password="pw"
    )

    # Distinct values produce distinct digests.
    assert _request_digest(User(pk=user1.pk)) == _request_digest(
        await User.objects.aget(pk=user1.pk)
    )
    assert _request_digest(User(pk=user1.pk)) != _request_digest(User(pk=user2.pk))
    assert _request_digest(uuid.UUID(int=1)) != _request_digest(uuid.UUID(int=2))
    assert _request_digest({1, 2}) == _request_digest({2, 1})
    assert _request_digest({1, 2}) != _request_digest(frozenset({1, 2}))
    assert _request_digest({1, 2}) != _request_digest({1, 3})
    dt_utc = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.UTC)
    dt_plus2 = datetime.datetime(
        2026, 1, 1, 14, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=2))
    )
    dt_naive = datetime.datetime(2026, 1, 1, 12, 0)  # noqa: DTZ001
    assert _request_digest(dt_utc) != _request_digest(dt_plus2)
    assert _request_digest(dt_utc) != _request_digest(dt_naive)
    assert _request_digest(datetime.date(2026, 1, 1)) != _request_digest(
        datetime.date(2026, 1, 2)
    )
    assert _request_digest(Path("/tmp/a")) != _request_digest(Path("/tmp/b"))
    assert _request_digest(Priority.LOW) != _request_digest(Priority.HIGH)
    assert _request_digest(Mode.FAST) != _request_digest(OtherMode.FAST)
    assert _request_digest(Mode.FAST) != _request_digest("fast")

    calls: list[str] = []

    class FreshHook:
        def before_call(self, _ctx):
            return None

        def after_call(self, _ctx, _res):
            return None

        def on_error(self, _ctx, _err):
            return None

    class ResumeRunner:
        instructions = "resume policy"
        model = "offline-model"

        async def arun(self, value, **_kwargs):
            label = value["label"]
            calls.append(label)
            if label == "uncertain":
                msg = "dropped after dispatch"
                raise UncertainTransportError(msg)
            return SimpleNamespace(
                ok=True,
                parsed=label,
                call=SimpleNamespace(
                    input_tokens=5, output_tokens=2, cost_usd=Decimal("0.01")
                ),
            )

    def build_items():
        return [
            BatchItem(
                "ok-item",
                {
                    "label": "ok",
                    "media": MediaPart(
                        mime_type="image/png",
                        data=bytes(bytearray(b"\x89PNG-resume-ok")),
                    ),
                    "id": uuid.UUID("11111111-1111-1111-1111-111111111111"),
                    "at": datetime.datetime(2026, 5, 1, 8, 30, tzinfo=datetime.UTC),
                    "tags": {"alpha", "beta"},
                    "path": Path("/var/data/doc.pdf"),
                    "priority": Priority.HIGH,
                    "mode": Mode.DEEP,
                },
            ),
            BatchItem(
                "uncertain-item",
                {
                    "label": "uncertain",
                    "media": MediaPart(
                        mime_type="image/png",
                        data=bytes(bytearray(b"\x89PNG-resume-uncertain")),
                    ),
                    "id": uuid.UUID("22222222-2222-2222-2222-222222222222"),
                },
            ),
        ]

    shared_cache: dict = {}
    first = await arun_batch(
        ResumeRunner(),
        build_items(),
        result_cache=shared_cache,
        cache_namespace="cross-process-resume",
        user=await User.objects.aget(pk=user1.pk),
        spend_hook=FreshHook(),
        engine=SimpleNamespace(model="m1", config={"temperature": 0.0}),
    )
    assert first.by_id["ok-item"].ok is True
    assert first.by_id["uncertain-item"].uncertain_transport is True
    assert calls == ["ok", "uncertain"]

    # Second run with freshly constructed runner, items, bytes, User, hook, and engine:
    # BOTH ok-item AND uncertain-item hit cache -> zero re-execution / zero double-billing!
    resumed = await arun_batch(
        ResumeRunner(),
        build_items(),
        result_cache=shared_cache,
        cache_namespace="cross-process-resume",
        user=await User.objects.aget(pk=user1.pk),
        spend_hook=FreshHook(),
        engine=SimpleNamespace(model="m1", config={"temperature": 0.0}),
    )
    assert resumed.skipped_count == 2
    assert resumed.by_id["ok-item"].skipped_from_cache is True
    assert resumed.by_id["uncertain-item"].skipped_from_cache is True
    assert resumed.by_id["uncertain-item"].uncertain_transport is True
    assert calls == ["ok", "uncertain"]


@pytest.mark.django_db(transaction=True)
async def test_opaque_and_unsaved_objects_skip_cache_without_crashing_or_colliding():
    from django_ergo.assistants.batch import _request_digest
    from django_ergo.assistants.batch import _UncacheableRequestError

    class OpaquePayload:
        def __init__(self, tag: str):
            self.tag = tag

    with pytest.raises(_UncacheableRequestError):
        _request_digest(OpaquePayload("x"))
    with pytest.raises(_UncacheableRequestError):
        _request_digest(User(username="unsaved-no-pk"))

    runner = _OfflineBatchRunner()
    cache: dict = {}
    items = [
        BatchItem("opaque", OpaquePayload("first")),
        BatchItem("cacheable", "stable-text"),
    ]
    r1 = await arun_batch(
        runner, items, result_cache=cache, cache_namespace="opaque-test"
    )
    r2 = await arun_batch(
        runner,
        [
            BatchItem("opaque", OpaquePayload("second")),
            BatchItem("cacheable", "stable-text"),
        ],
        result_cache=cache,
        cache_namespace="opaque-test",
    )
    assert r1.ok and r2.ok
    assert r2.by_id["cacheable"].skipped_from_cache is True
    assert r2.by_id["opaque"].skipped_from_cache is False
    assert r2.by_id["opaque"].parsed.tag == "second"
    assert len(runner.calls) == 3

    # DecisionAssistant replay cache also skips opaque metadata cleanly without crashing.
    replay: dict = {}
    client = FakeDecisionClient(answers={"ok": BinaryAnswer(0.9)})
    da = DecisionAssistant(
        kind="opaque_meta_decision",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        replay_cache=replay,
        client=client,
    )
    res_a = await da.arun("hello", metadata={"opaque": OpaquePayload("a")})
    res_b = await da.arun("hello", metadata={"opaque": OpaquePayload("b")})
    assert res_a.ok and res_b.ok
    assert len(client.calls) == 2


def test_run_batch_chunk_and_continuation_dispatch_decision_sync():
    from django_ergo.assistants.batch import run_batch_continuation

    class SyncOnlyDecisionClient(FakeDecisionClient):
        def __init__(self):
            super().__init__(answers={"ok": BinaryAnswer(0.92)})
            self.sync_calls = 0

        def decide(self, *args, **kwargs):
            self.sync_calls += 1
            return super().decide(*args, **kwargs)

        async def adecide(self, *args, **kwargs):
            msg = "Sync chunk/continuation helpers must dispatch via decide(), not adecide()"
            raise AssertionError(msg)

    client = SyncOnlyDecisionClient()
    da = DecisionAssistant(
        kind="sync_chunk_decision",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        client=client,
    )
    items = ["first", "second", "third"]

    chunk = run_batch_chunk(da, items, offset=0, chunk_size=2)
    assert chunk.has_more is True
    assert chunk.batch_result.ok is True
    assert chunk.batch_result.succeeded_count == 2
    assert client.sync_calls == 2

    cont = run_batch_continuation(da, items, offset=2, chunk_size=2)
    assert isinstance(cont, BatchRunResult)
    assert cont.ok is True
    assert cont.succeeded_count == 1
    assert client.sync_calls == 3


# ---------------------------------------------------------------------------
# P1: Outer Batch Cache Isolation Between Offline & Live Decision Clients
# ---------------------------------------------------------------------------


def _live_gemini_decision_client(  # noqa: PLR0913
    noul: float,
    calls: list[httpx.Request],
    *,
    api_key: str = "offline-sentinel",
    model: str = "gemini-2.5-flash",
    account_ref: str = "",
    timeout_seconds: float = 30.0,
    endpoint: str | None = None,
    allow_custom_endpoint: bool = False,
    transport_cls: type[httpx.MockTransport] = httpx.MockTransport,
):
    from django_ergo.decisions import GeminiDecision2Client

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = json.loads(request.content.decode("utf-8"))
        answers = {q_key: {"type": "noul", "noul": noul} for q_key in body["questions"]}
        return httpx.Response(
            200,
            json={"answers": answers, "usage": {"total_input_tokens": 42}},
        )

    kwargs = {
        "api_key": api_key,
        "model": model,
        "account_ref": account_ref,
        "timeout_seconds": timeout_seconds,
        "transport": transport_cls(handler),
        "async_transport": transport_cls(handler),
    }
    if endpoint is not None:
        kwargs["endpoint"] = endpoint
        kwargs["allow_custom_endpoint"] = allow_custom_endpoint
    return GeminiDecision2Client(**kwargs)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("asynchronous", [True, False])
async def test_outer_batch_cache_never_replays_fake_decisions_into_live_client(
    asynchronous,
):
    shared_cache: dict = {}
    http_calls: list[httpx.Request] = []

    fake_da = DecisionAssistant(
        kind="review",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        client=FakeDecisionClient(answers={"ok": BinaryAnswer(0.9)}),
    )
    live_da = DecisionAssistant(
        kind="review",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        client=_live_gemini_decision_client(0.12, http_calls),
    )

    if asynchronous:
        first = await arun_batch(
            fake_da,
            ["hello"],
            result_cache=shared_cache,
            cache_namespace="same-tenant-job",
        )
        second = await arun_batch(
            live_da,
            ["hello"],
            result_cache=shared_cache,
            cache_namespace="same-tenant-job",
        )
        reverse_fake = await arun_batch(
            DecisionAssistant(
                kind="review",
                questions={"ok": BinaryQuestion("Ok?")},
                persist=False,
                client=FakeDecisionClient(answers={"ok": BinaryAnswer(0.33)}),
            ),
            ["hello"],
            result_cache=shared_cache,
            cache_namespace="same-tenant-job",
        )
    else:
        first = run_batch(
            fake_da,
            ["hello"],
            result_cache=shared_cache,
            cache_namespace="same-tenant-job",
        )
        second = run_batch(
            live_da,
            ["hello"],
            result_cache=shared_cache,
            cache_namespace="same-tenant-job",
        )
        reverse_fake = run_batch(
            DecisionAssistant(
                kind="review",
                questions={"ok": BinaryQuestion("Ok?")},
                persist=False,
                client=FakeDecisionClient(answers={"ok": BinaryAnswer(0.33)}),
            ),
            ["hello"],
            result_cache=shared_cache,
            cache_namespace="same-tenant-job",
        )

    assert first.ok is True
    assert first.items[0].parsed["ok"].noul == pytest.approx(0.9)
    assert second.ok is True
    assert second.skipped_count == 0
    assert len(http_calls) == 1
    assert second.items[0].parsed["ok"].noul == pytest.approx(0.12)
    # Distinct FakeDecisionClient answers also never collide with live or earlier fake entries.
    assert reverse_fake.ok is True
    assert reverse_fake.skipped_count == 0
    assert reverse_fake.items[0].parsed["ok"].noul == pytest.approx(0.33)


@pytest.mark.django_db(transaction=True)
async def test_outer_batch_cache_fails_closed_for_custom_sentinel_and_opaque_clients():
    from django_ergo.decisions.types import DecisionResult

    class SentinelOfflineClient:
        # Exposes .model like a real client, yet lacks a verified deterministic identity.
        model = "gemini-2.5-flash"

        def __init__(self, noul: float):
            self.noul = noul
            self.calls = 0

        def decide(self, _input_data, questions, *, model=None, timeout_seconds=None):
            del timeout_seconds
            self.calls += 1
            return DecisionResult(
                ok=True,
                model=model or self.model,
                rubric_hash="",
                answers={k: BinaryAnswer(self.noul) for k in questions},
            )

        async def adecide(
            self, input_data, questions, *, model=None, timeout_seconds=None
        ):
            return self.decide(
                input_data,
                questions,
                model=model,
                timeout_seconds=timeout_seconds,
            )

    shared_cache: dict = {}
    sentinel_a = SentinelOfflineClient(0.88)
    sentinel_b = SentinelOfflineClient(0.22)
    http_calls: list[httpx.Request] = []

    da_sentinel_a = DecisionAssistant(
        kind="review",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        client=sentinel_a,
    )
    da_sentinel_b = DecisionAssistant(
        kind="review",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        client=sentinel_b,
    )
    da_live = DecisionAssistant(
        kind="review",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        client=_live_gemini_decision_client(0.14, http_calls),
    )

    res_a = await arun_batch(
        da_sentinel_a,
        ["hello"],
        result_cache=shared_cache,
        cache_namespace="same-tenant-job",
    )
    assert res_a.ok is True
    assert res_a.skipped_count == 0
    assert res_a.items[0].parsed["ok"].noul == pytest.approx(0.88)
    assert shared_cache == {}  # Opaque client skipped outer caching cleanly.

    # Second opaque client with different behavior does not collide or crash.
    res_b = await arun_batch(
        da_sentinel_b,
        ["hello"],
        result_cache=shared_cache,
        cache_namespace="same-tenant-job",
    )
    assert res_b.ok is True
    assert res_b.skipped_count == 0
    assert res_b.items[0].parsed["ok"].noul == pytest.approx(0.22)
    assert sentinel_a.calls == 1
    assert sentinel_b.calls == 1

    # Live Gemini client executes HTTP and returns live answer, never sentinel answer.
    res_live = await arun_batch(
        da_live,
        ["hello"],
        result_cache=shared_cache,
        cache_namespace="same-tenant-job",
    )
    assert res_live.ok is True
    assert res_live.skipped_count == 0
    assert len(http_calls) == 1
    assert res_live.items[0].parsed["ok"].noul == pytest.approx(0.14)

    # Running opaque client after live client also does not replay live cache entry.
    res_a_again = await arun_batch(
        da_sentinel_a,
        ["hello"],
        result_cache=shared_cache,
        cache_namespace="same-tenant-job",
    )
    assert res_a_again.ok is True
    assert res_a_again.skipped_count == 0
    assert res_a_again.items[0].parsed["ok"].noul == pytest.approx(0.88)
    assert sentinel_a.calls == 2


def _patch_default_decision_http(monkeypatch, calls, values):
    def post(_client, url, *, json, **_kwargs):
        calls.append(url)
        value = values[len(calls) - 1]
        answers = {key: {"type": "noul", "noul": value} for key in json["questions"]}
        return httpx.Response(
            200,
            json={"answers": answers, "usage": {"total_input_tokens": 42}},
            request=httpx.Request("POST", url),
        )

    async def apost(*args, **kwargs):
        return post(*args, **kwargs)

    monkeypatch.setattr(httpx.Client, "post", post)
    monkeypatch.setattr(httpx.AsyncClient, "post", apost)


def _default_live_client(**kwargs):
    from django_ergo.decisions import GeminiDecision2Client

    kwargs.setdefault("api_key", "offline-sentinel")
    kwargs.setdefault("account_ref", "acct-default")
    return GeminiDecision2Client(**kwargs)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("asynchronous", [True, False])
async def test_outer_batch_cache_hits_for_fresh_equivalent_live_clients_and_isolates_configs(
    asynchronous,
    monkeypatch,
):
    from django_ergo.assistants.batch import _decision_client_identity

    shared_cache: dict = {}
    http_calls: list[httpx.Request] = []
    secret_key = "super-secret-live-key-XYZ"

    _patch_default_decision_http(
        monkeypatch, http_calls, [0.25, 0.31, 0.32, 0.33, 0.34]
    )
    client_1 = _default_live_client(api_key=secret_key, model="gemini-2.5-flash")
    client_2 = _default_live_client(api_key=secret_key, model="gemini-2.5-flash")

    # Secret must never appear in canonical client identity or cache keys.
    identity_blob = json.dumps(
        _decision_client_identity(
            client_1,
            DecisionAssistant(
                kind="review",
                questions={"ok": BinaryQuestion("Ok?")},
                persist=False,
            ).spec,
        ),
        default=str,
    )
    assert secret_key not in identity_blob

    da_1 = DecisionAssistant(
        kind="review",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        client=client_1,
    )
    da_2 = DecisionAssistant(
        kind="review",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        client=client_2,
    )

    runner_fn = arun_batch if asynchronous else run_batch

    async def invoke(da, **extra):
        if asynchronous:
            return await runner_fn(
                da,
                ["hello"],
                result_cache=shared_cache,
                cache_namespace="live-cache-job",
                **extra,
            )
        return runner_fn(
            da,
            ["hello"],
            result_cache=shared_cache,
            cache_namespace="live-cache-job",
            **extra,
        )

    first = await invoke(da_1)
    assert first.ok is True
    assert first.skipped_count == 0
    assert len(http_calls) == 1
    assert first.items[0].parsed["ok"].noul == pytest.approx(0.25)

    # Fresh equivalent live client hits outer cache (0 additional HTTP calls).
    second = await invoke(da_2)
    assert second.ok is True
    assert second.skipped_count == 1
    assert len(http_calls) == 1
    assert second.items[0].parsed["ok"].noul == pytest.approx(0.25)
    assert all(secret_key not in str(k) for k in shared_cache)

    # Different live client configs/models MUST NOT collide with cached result.
    distinct_clients = [
        _default_live_client(api_key=secret_key, model="gemini-2.5-pro"),
        _default_live_client(api_key=secret_key, account_ref="acct-other"),
        _default_live_client(api_key=secret_key, timeout_seconds=12.0),
        _default_live_client(
            api_key=secret_key,
            endpoint="https://custom.decisions.example/v1/decisions",
            allow_custom_endpoint=True,
        ),
    ]
    for expected_calls, expected_noul, client in zip(
        range(2, 2 + len(distinct_clients)),
        (0.31, 0.32, 0.33, 0.34),
        distinct_clients,
        strict=True,
    ):
        da_distinct = DecisionAssistant(
            kind="review",
            questions={"ok": BinaryQuestion("Ok?")},
            persist=False,
            client=client,
        )
        res = await invoke(da_distinct)
        assert res.ok is True
        assert res.skipped_count == 0
        assert len(http_calls) == expected_calls
        assert res.items[0].parsed["ok"].noul == pytest.approx(expected_noul)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("packed", [True, False])
@pytest.mark.parametrize("asynchronous", [True, False])
async def test_tiered_funnel_resolves_default_tier1_client_before_outer_cache(
    packed, asynchronous, monkeypatch
):
    shared_tier1_cache: dict = {}
    http_calls: list[httpx.Request] = []
    tier2 = _OfflineBatchRunner()
    _patch_default_decision_http(monkeypatch, http_calls, [0.08, 0.04])

    # Static FakeDecisionClient writes an offline entry to shared_tier1_cache.
    fake_answer_key = "i0__ok" if packed else "ok"
    fake_tier1 = DecisionAssistant(
        kind="funnel_review",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        client=FakeDecisionClient(answers={fake_answer_key: BinaryAnswer(0.95)}),
    )
    live_tier1 = DecisionAssistant(
        kind="funnel_review",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        client=_default_live_client(),
    )
    live_tier1_equivalent = DecisionAssistant(
        kind="funnel_review",
        questions={"ok": BinaryQuestion("Ok?")},
        persist=False,
        client=_default_live_client(),
    )

    fake_funnel = TieredBatchFunnel(
        tier1=fake_tier1, tier2=tier2, pack_questions=packed
    )
    live_funnel = TieredBatchFunnel(
        tier1=live_tier1, tier2=tier2, pack_questions=packed
    )
    live_funnel_equiv = TieredBatchFunnel(
        tier1=live_tier1_equivalent, tier2=tier2, pack_questions=packed
    )

    async def run_funnel(funnel, **extra):
        if asynchronous:
            return await funnel.arun(
                ["hello"],
                tier1_cache=shared_tier1_cache,
                cache_namespace="funnel-same-tenant",
                **extra,
            )
        return funnel.run(
            ["hello"],
            tier1_cache=shared_tier1_cache,
            cache_namespace="funnel-same-tenant",
            **extra,
        )

    # 1. Fake funnel omits tier1_client (uses fake_tier1.decision_client) and populates cache.
    res_fake = await run_funnel(fake_funnel)
    assert res_fake.ok is True
    assert res_fake.accepted_count == 1
    assert res_fake.items[0].output["ok"].noul == pytest.approx(0.95)
    assert len(shared_tier1_cache) == 1

    # 2. Live funnel omits tier1_client (uses live_tier1.decision_client) and MUST NOT replay fake!
    res_live = await run_funnel(live_funnel)
    assert res_live.ok is True
    assert res_live.accepted_count == 1
    assert res_live.tier1_batch.skipped_count == 0
    assert len(http_calls) == 1
    assert res_live.items[0].output["ok"].noul == pytest.approx(0.08)

    # 3. Fresh equivalent live funnel (tier1_client omitted) hits outer cache with 0 new HTTP calls.
    res_live_cached = await run_funnel(live_funnel_equiv)
    assert res_live_cached.ok is True
    assert res_live_cached.tier1_batch.skipped_count == 1
    assert len(http_calls) == 1
    assert res_live_cached.items[0].output["ok"].noul == pytest.approx(0.08)

    # 4. Explicit tier1_client override transitioning from fake to live on same funnel also isolates.
    override_live_client = _default_live_client(account_ref="override-live")
    res_override = await run_funnel(fake_funnel, tier1_client=override_live_client)
    assert res_override.ok is True
    assert res_override.tier1_batch.skipped_count == 0
    assert len(http_calls) == 2
    assert res_override.items[0].output["ok"].noul == pytest.approx(0.04)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "path", ["sync", "async", "funnel", "funnel_packed", "afunnel", "afunnel_packed"]
)
async def test_opaque_gemini_transports_never_replay(path):
    cache = {}
    calls_a, calls_b = [], []
    assistants = [
        DecisionAssistant(
            kind="opaque",
            questions={"ok": BinaryQuestion("Ok?")},
            persist=False,
            client=_live_gemini_decision_client(value, calls),
        )
        for value, calls in [(0.9, calls_a), (0.1, calls_b)]
    ]
    results = []
    for assistant in assistants:
        if path == "sync":
            result = run_batch(
                assistant, ["hello"], result_cache=cache, cache_namespace="same"
            )
        elif path == "async":
            result = await arun_batch(
                assistant, ["hello"], result_cache=cache, cache_namespace="same"
            )
        else:
            funnel = TieredBatchFunnel(
                tier1=assistant,
                tier2=_OfflineBatchRunner(),
                pack_questions=path.endswith("packed")
                and not path.endswith("unpacked"),
            )
            if path.startswith("a"):
                result = await funnel.arun(
                    ["hello"], tier1_cache=cache, cache_namespace="same"
                )
            else:
                result = funnel.run(
                    ["hello"], tier1_cache=cache, cache_namespace="same"
                )
            result = result.tier1_batch
        results.append(result)
    assert [r.skipped_count for r in results] == [0, 0]
    assert [
        r.items[0].parsed[next(iter(r.items[0].parsed))].noul for r in results
    ] == pytest.approx([0.9, 0.1])
    assert len(calls_a) == len(calls_b) == 1
    assert cache == {}


def test_opaque_gemini_identity_fails_closed(settings):
    from django_ergo.assistants.batch import _decision_client_identity
    from django_ergo.assistants.batch import _UncacheableRequestError
    from django_ergo.decisions import GeminiDecision2Client

    spec = SimpleNamespace(
        model="gemini-2.5-flash", timeout_seconds=30, credential_resolver=None
    )
    settings.DJANGO_ERGO = {"GEMINI_API_KEY_ENV": "GEMINI_API_KEY"}
    clients = [
        GeminiDecision2Client(http_client=httpx.Client()),
        GeminiDecision2Client(async_http_client=httpx.AsyncClient()),
        GeminiDecision2Client(
            async_transport=httpx.MockTransport(lambda request: httpx.Response(200))
        ),
        GeminiDecision2Client(api_key="one"),
        GeminiDecision2Client(api_key="two"),
        GeminiDecision2Client(credential_resolver=lambda: "one", account_ref="account"),
        GeminiDecision2Client(credential_resolver=lambda: "two"),
    ]
    for client in clients:
        with pytest.raises(_UncacheableRequestError):
            _decision_client_identity(client, spec)
    for resolver in (lambda: "one", lambda: "two"):
        spec.credential_resolver = resolver
        with pytest.raises(_UncacheableRequestError):
            _decision_client_identity(None, spec)
    spec.credential_resolver = None
    settings.DJANGO_ERGO = {"DECISIONS_API_KEY": "secret"}
    with pytest.raises(_UncacheableRequestError):
        _decision_client_identity(None, spec)
    settings.DJANGO_ERGO = {"GEMINI_API_KEY_ENV": "GEMINI_API_KEY"}
    assert _decision_client_identity(None, spec) == _decision_client_identity(
        None, spec
    )
