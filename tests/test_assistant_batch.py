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
    summary = await funnel.arun(items)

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
    summary2 = funnel.run(items)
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
