# Batching for cost

## Level 1: pack decisions

`DecisionAssistant` packs 900 questions per batch by default (the request limit is 1,000) and supports replay caching. Use a single versioned rubric and `rank_candidates` to narrow candidates before generation. Respect payload limits and account for cache scope; see [decisions](decisions.md).

## Level 2: concurrent structured calls

`run_batch` and `arun_batch` run isolated items with bounded `max_concurrency`; place stable shared prompt material before variable item content to improve provider prompt-cache opportunities. Cache hits depend on provider and model behavior. Chunk large jobs with `AsyncTaskContinuation` and the batch continuation helpers rather than keeping a worker occupied indefinitely. `TieredBatchFunnel` uses a decision gate and configurable thresholds to accept or reject clear cases and escalate ambiguous cases to assistants. An 80–95% saving is a possible workload-specific target, not a guaranteed result: measure spend, quality and escalation rate against a baseline.

## Level 3: provider asynchronous batch

`ProviderBatchClient` abstracts submit, poll and collect; `OpenAIBatchAdapter`, `AnthropicBatchAdapter`, and `GeminiBatchAdapter` implement provider APIs. Provider batch pricing can be approximately 50% off eligible standard usage; verify actual model, provider terms and SLA. Persist submission IDs and state, poll with `poll_provider_batch_step` and an `AsyncTaskContinuation(countdown=...)`, and collect only when terminal. A 24-hour provider SLA is not a reason to block a Celery worker. `SQLiteSettlementStore` supports durable settlement claims; track uncertain submissions and reconcile before any resubmission.

Configure account-specific `OPENAI_API_KEY_ENV`, `ANTHROPIC_API_KEY_ENV`, `GEMINI_API_KEY_ENV` or adapter `api_key_env`; a selected missing key fails closed. Live adapters refuse submission in `zero_cash_mode()` before HTTP. Use `SpendHook` for admission and settlement, and treat `UncertainTransportError` as potentially paid. The fake is offline and by default does not enforce zero-cash refusal; set `enforce_zero_cash=True` when testing that guard.

```python
from pydantic import BaseModel
from django_ergo.assistants import Assistant, FakeBatchClient, zero_cash_mode

class Classification(BaseModel):
    label: str

with zero_cash_mode():
    assistant = Assistant(kind="classify", output=Classification)
    client = FakeBatchClient(responses={"0": {"label": "safe"}})
    submission = client.submit_batch(assistant, ["example"])
    result = client.collect_results(submission.batch_id, assistant, submission=submission)
    assert result.by_id["0"].parsed.label == "safe"
```

See [async assistants](async-assistants.md) and [tiered thinking](tiered-thinking.md).
