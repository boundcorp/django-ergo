# Batching for cost

Optimize in three steps: pack fixed questions, run bounded independent completions,
then use provider asynchronous batches when latency permits. Batch throughput is
not a spend cap. Attach an admission `SpendHook`, bound the total item count, and
measure dollars per accepted result, quality, latency and reconciliation backlog.

## Level 1: pack decisions and reuse results

`DecisionAssistant` packs 900 questions per batch by default; the request limit is
1,000 questions. This counts questions, not records: ten questions per item means
at most 90 items in a default packed request. Media and payload limits still apply.
Keep rubrics in one shared source, version semantic changes and scope replay to
the tenant and privacy boundary. Do not bust the cache for every unrelated git SHA.

Use `rank_candidates` before generation; [tiered thinking](tiered-thinking.md) has
an executable shortlist. Pairwise ranking asks every pair, while score ranking
asks one rubric per candidate. Choose based on evaluation and question count.
Replay caching avoids repeating identical work; provider prompt caching only
reduces processing of shared prefixes and is not result replay.

## Level 2: bounded concurrent calls

`run_batch(assistant, items, **kwargs)` wraps `arun_batch`, whose controls include
`max_concurrency=5`, `shared_prefix=""`, `result_cache=None`, `cache_namespace=None`
and `warm_prefix=True`. A positive integer concurrency is required. Items may be
payload sequences, ID-to-payload mappings, or `BatchItem` objects; duplicate IDs
are rejected. Prefer stable application IDs for recovery and audit.

Stable instructions, shared prefix and tool schema precede variable item content.
Place policy and examples in `shared_prefix`, not repeatedly modified per-item
instructions. `warm_prefix=True` finishes item zero before opening the concurrent
window. Prompt-cache eligibility and actual savings still depend on the provider.

The result has ordered `items`, `by_id`, counts and token/cost telemetry. Per-item
failures are isolated from siblings. Inspect `uncertain_items` and `spend_denied_count`;
never automatically retry an uncertain paid result. Supply a durable `result_cache`
and stable `cache_namespace` for resume; the default namespace is fresh per run.
Identity includes inputs, instructions, schema, model, metadata and effective call
parameters. An item ID alone is not a safe cross-tenant cache key.

This standalone Django example replaces the engine completion with local events.
No SDK is created. It exercises a structured `Assistant` through `run_batch` and
then routes an uncertain fake decision through `TieredBatchFunnel`.

```python
from pydantic import BaseModel
from django_ergo.assistants import Assistant, TieredBatchFunnel, run_batch, zero_cash_mode
from django_ergo.decisions import BinaryAnswer, BinaryQuestion, DecisionAssistant, FakeDecisionClient

from django_ergo.conversation.engine import Completion, EngineResponse
from django_ergo.conversation.engines.claude_api import ClaudeAPIEngine

class OfflineEngine(ClaudeAPIEngine):
    """Test engine: replace completion entirely; never construct an SDK client."""

    def __init__(self, tool_name, payload):
        super().__init__(config={"model": "claude-sonnet-5-5", "max_tokens": 512})
        self.tool_name, self.payload = tool_name, payload
        self.calls = []

    async def complete(self, messages, *, system="", tools=None):
        self.calls.append((messages, system, tools))
        call = {"id": "offline_1", "name": self.tool_name, "input": self.payload}
        return Completion(
            message={"role": "assistant", "content": [{"type": "tool_use", **call}]},
            events=[EngineResponse(event_type="tool_use", tool_use=call)],
            model=self.model,
        )

class Classification(BaseModel):
    label: str

engine = OfflineEngine("submit_output", {"label": "reviewed"})
assistant = Assistant(kind="batch_classify", output=Classification, engine=engine, max_turns=2)
client = FakeDecisionClient(answers={"safe": BinaryAnswer(noul=0.5)})
judge = DecisionAssistant(
    kind="batch_gate", questions={"safe": BinaryQuestion("Meets the rubric?")},
    persist=False, client=client,
)
funnel = TieredBatchFunnel(
    tier1=judge, tier2=assistant, question_key="safe",
    confidence_threshold=0.95, pack_questions=False, max_concurrency=1,
)
with zero_cash_mode():
    batch = run_batch(
        assistant, {"a": "First item", "b": "Second item"},
        max_concurrency=1, shared_prefix="Classify using rubric v1.",
    )
    routed = funnel.run({"c": "Ambiguous item"})
assert batch.ok and batch.by_id["a"].parsed.label == "reviewed"
assert routed.escalated_count == 1 and routed.succeeded_count == 1
assert len(engine.calls) == 3 and len(client.calls) == 1
```

### Configure a funnel deliberately

`TieredBatchFunnel` requires `tier1` and either `tier2` or `escalation_assistants`.
Defaults are `confidence_threshold=0.85`, `pack_questions=True`, `batch_size=900`,
`max_concurrency=5` and `escalate_on_error=True`. `question_key` selects a gate
answer; otherwise all answers must pass the confidence threshold. Binary confidence
is the larger of yes/no probabilities: a confident rejection also stays at tier 1.
"Accepted at tier 1" means the decision was resolved there, not that the domain
action was approved. Implement calibrated acceptance/rejection in the application.

Use `decision_predicate(result, item)` or `escalation_predicate(result, item)` for
custom policy; supplying both raises `ValueError`. The latter may return a tier
name; `tier_selector(item, result)` selects among `escalation_assistants`, and
`escalation_prompt_builder(item, result)` can preserve evidence in the next prompt.
Separate `tier1_spend_hook` and `tier2_spend_hook` can divide budgets. Spend-denied
and uncertain-transport items are not escalated, preventing an implicit paid retry.
Measure escalation rate and total cost against an equivalent quality baseline.
An 80–95% savings target is a hypothesis, never a library guarantee.

### Yield between chunks

`run_batch_chunk` / `arun_batch_chunk` accept `offset=0`, `chunk_size=50`,
`countdown=None` and continuation `args` / `kwargs`. They return `BatchChunkResult`
with the current `batch_result`, `next_offset`, `has_more`, and `continuation`.
`run_batch_continuation` / `arun_batch_continuation` instead return that
`AsyncTaskContinuation` while items remain, or the final chunk's `BatchRunResult`.
The continuation puts the next offset in `kwargs["offset"]` by default; configure
`continuation_kwargs_key` if the task uses another name.

Persist each chunk's results before yielding, keep a stable item list and cache
namespace across invocations, and supply task arguments needed to reconstruct the
runner. The helper does not aggregate prior chunks for you. Return continuations
from an [async task](async-tasks.md); do not sleep in the worker or resubmit uncertain
items merely because a continuation starts a fresh process.

## Level 3: provider asynchronous batches

`ProviderBatchClient` defines `submit_batch`, `poll_batch` and `collect_results`.
`OpenAIBatchAdapter`, `AnthropicBatchAdapter` and `GeminiBatchAdapter` implement
provider APIs; `get_provider_batch_client(provider, **kwargs)` selects one.
`ProviderBatchRouter` routes by assistant model or explicit `provider`. Persist the
provider alongside the batch ID: the router's in-process ID map does not survive
a worker restart, so resumed polling must pass `provider=` explicitly.

This lane trades latency for provider batch pricing. The shipped adapter discount
factor is 0.5, but verify eligible models, actual pricing and provider delivery
terms separately before a live rollout. A long provider processing window is not
permission to occupy a Celery worker for hours.

Persist the returned `BatchSubmission` and expected items. Poll once using
`poll_provider_batch_step(client, batch_id, assistant, countdown=60.0, ...)` or
`apoll_provider_batch_step`. A nonterminal status returns
`AsyncTaskContinuation(countdown=...)`; terminal states return a collected
`BatchRunResult`, including failed/expired/cancelled outcomes. Pass resumed task
arguments via `args` / `kwargs`, provider routing via `poll_kwargs` and
`collect_kwargs`, and the saved submission via `collect_kwargs` when needed.

### Verify submit → yield → collect offline

`FakeBatchClient` defaults to `enforce_zero_cash=False` so successful local batch
work can run under zero cash. The second fake opts into the live submission refusal
contract with `enforce_zero_cash=True`. All objects in this example are local.
The temporary SQLite file exercises durable settlement claims without leaving a
repository artifact; production must use a persistent path.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from pydantic import BaseModel
from django_ergo.assistants import (
    Assistant, FakeBatchClient, SpendDeniedError, SQLiteSettlementStore,
    poll_provider_batch_step, zero_cash_mode,
)
from django_ergo.async_tasks import AsyncTaskContinuation

class Classification(BaseModel):
    label: str

assistant = Assistant(kind="provider_classify", output=Classification)
with TemporaryDirectory() as directory:
    store = SQLiteSettlementStore(Path(directory) / "settlements.sqlite3")
    client = FakeBatchClient(
        responses={"a": {"label": "safe"}}, polls_before_complete=1,
        settlement_store=store,
    )
    with zero_cash_mode():
        submission = client.submit_batch(assistant, {"a": "Example"})
        step = poll_provider_batch_step(client, submission.batch_id, assistant, countdown=30)
        assert isinstance(step, AsyncTaskContinuation) and step.countdown == 30
        result = poll_provider_batch_step(
            client, submission.batch_id, assistant,
            collect_kwargs={"submission": submission},
        )
        assert result.ok and result.by_id["a"].parsed.label == "safe"
        guarded_client = FakeBatchClient(enforce_zero_cash=True)
        try:
            guarded_client.submit_batch(assistant, ["Must refuse"])
        except SpendDeniedError as exc:
            assert exc.code == "zero_cash_mode"
        else:
            raise AssertionError("Expected paid-submission refusal")
        assert not guarded_client.submissions
assert len(client.poll_calls) == 2
```

### Settlement, uncertainty and account isolation

Use `SpendHook` for admission and settlement. `SQLiteSettlementStore(path=None)`
uses `ERGO_PROVIDER_BATCH_SETTLEMENT_PATH` from settings/environment, then a file
under Django `BASE_DIR`, and refuses if no durable location can be determined.
Claims are atomic and committed before invoking an external hook. A crash or hook
failure leaves a permanent hold for operator reconciliation, not an automatic
second settlement attempt. Never delete claims while jobs can be redelivered.
Workers on multiple hosts need a shared durable store implementing atomic
`claim(key) -> bool` and durable `mark(key, state)`; a host-local SQLite file does
not coordinate independent machines.

`record_provider_batch_cost(batch_result, *, batch_id, provider, ...)` optionally
records passive observations in `django_ergo.costs`; it does not authorize spend.
Keep stable operation identity and ownership attribution. Do not double-record via
multiple independent settlement paths. Preserve unknown cost as unknown rather
than inventing a zero-dollar total.

Live adapters refuse submission under `zero_cash_mode()` before HTTP. Outside
zero cash, choose account selectors explicitly: `OPENAI_API_KEY_ENV`,
`ANTHROPIC_API_KEY_ENV`, `GEMINI_API_KEY_ENV` in host configuration, or adapter
`api_key_env`. A selected missing variable raises `ProviderBatchAuthError` rather
than falling back to an ambient key. Explicit `api_key` takes precedence; avoid
mixing that override with account selectors. Never log keys or include them in
cache identity.

`UncertainTransportError` means submit or settlement may already have incurred
paid work. Preserve job IDs, receipts, reservations and held claims; reconcile with
the provider before any manual resubmission. Use [async assistants](async-assistants.md)
for the worker boundary, [client rules](client-best-practices.md) for admission,
and the [cost ledger](cost-ledger.md) for economic observations. Fakes verify
contracts; they do not prove live pricing, authentication or provider wiring.
