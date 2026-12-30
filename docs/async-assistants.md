# Async assistants

`make_async_assistant_mixin` connects an `Assistant` or `DecisionAssistant` to model-backed [async tasks](async-tasks.md). It requires exactly one of `assistant=` and `decision=`; the source can be an instance, no-argument class, or factory taking the model. For task `review`, implement `async_review_build_prompt` for an assistant or `async_review_build_inputs` for a decision, and `async_review_apply_result(result)` for either.

Commit the job before dispatch. The runner checks `connection.in_atomic_block` before building and again before I/O, checks `async_review_is_cancelled()` before and after the call, and applies the result to a freshly locked row in its own post-I/O transaction. Cancellation is cooperative; it does not undo a call already sent. Use the generic task dispatcher injection to test dispatch without a broker.

The default `AsyncTaskPreset.NON_IDEMPOTENT_PAID` sets `acks_late=False`, `reject_on_worker_lost=False`, and `max_retries=0`. The generic `make_async_task_mixin` also offers `IDEMPOTENT` for genuinely replay-safe or $0 operations; **the assistant-specific factory rejects that preset's late acknowledgement/redelivery settings**, even for a replay-cached call. Design such a workflow separately if it needs idempotent redelivery.

`UncertainTransportError` means paid completion may have occurred: reconcile, never auto-retry. `SpendDeniedError` means admission was denied. Supply `spend_hook` and `metadata`, or per-model `async_review_spend_hook` / `async_review_metadata` hooks. The mixin adds `project_ref` and `job_ref`. `zero_cash_mode()` blocks paid calls in its active execution context; establish it inside the worker/test context rather than assuming a context variable crosses a broker. An optional `attention_policy` routes failures through `escalate`; configure it so paid uncertainty cannot trigger automatic replay. See [attention](attention.md).

```python
from django_ergo.assistants import Assistant, make_async_assistant_mixin
from django_ergo.async_tasks import AsyncTaskPreset

ReviewMixin = make_async_assistant_mixin(
    "review", assistant=Assistant, preset=AsyncTaskPreset.NON_IDEMPOTENT_PAID
)
```
