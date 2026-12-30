# Async assistants

`make_async_assistant_mixin` connects an `Assistant` or `DecisionAssistant` to model-backed [async tasks](async-tasks.md). It requires exactly one of `assistant=` and `decision=`; the source can be an instance, no-argument class, or factory taking the model. For task `review`, implement `async_review_build_prompt` for an assistant or `async_review_build_inputs` for a decision, and `async_review_apply_result(result)` for either.

Commit the job before dispatch. The runner checks `connection.in_atomic_block` before building and again before I/O, checks `async_review_is_cancelled()` before and after the call, and applies the result to a freshly locked row in its own post-I/O transaction. Cancellation is cooperative; it does not undo a call already sent. Use the generic task dispatcher injection to test dispatch without a broker.

The default `AsyncTaskPreset.NON_IDEMPOTENT_PAID` sets `acks_late=False`, `reject_on_worker_lost=False`, and `max_retries=0`. The generic `make_async_task_mixin` also offers `IDEMPOTENT` for genuinely replay-safe or $0 operations; **the assistant-specific factory rejects that preset's late acknowledgement/redelivery settings**, even for a replay-cached call. Design such a workflow separately if it needs idempotent redelivery.

`UncertainTransportError` means paid completion may have occurred: reconcile, never auto-retry. `SpendDeniedError` means admission was denied. Supply `spend_hook` and `metadata`, or per-model `async_review_spend_hook` / `async_review_metadata` hooks. The mixin adds `project_ref` and `job_ref`. `zero_cash_mode()` blocks paid calls in its active execution context; establish it inside the worker/test context rather than assuming a context variable crosses a broker. An optional `attention_policy` routes failures through `escalate`; configure it so paid uncertainty cannot trigger automatic replay. See [attention](attention.md).

## Declare the lifecycle explicitly

| Hook for task `review` | Responsibility |
| --- | --- |
| `async_review_build_prompt(*args, **kwargs)` | Build Assistant input outside a transaction; avoid hidden writes. |
| `async_review_build_inputs(*args, **kwargs)` | Build DecisionAssistant input instead of a prompt. |
| `async_review_apply_result(result)` | Save validated domain state on the fresh, locked instance. |
| `async_review_is_cancelled()` | Generated cooperative cancellation/lease check; preserve it if extending behavior. |
| `async_review_spend_hook()` | Override the factory's `spend_hook` for this row. |
| `async_review_metadata()` | Merge row metadata over factory metadata. |

The factory signature is `make_async_assistant_mixin(task_name, assistant=None, *,
decision=None, preset=AsyncTaskPreset.NON_IDEMPOTENT_PAID, spend_hook=None,
metadata=None, attention_policy=None, **task_options)`. Supplying neither or both
runners raises `ValueError`. A runner factory must return an `Assistant` or
`DecisionAssistant`; otherwise execution raises `TypeError`. Missing build/apply
hooks raise `NotImplementedError`.

Factory `metadata` may be a mapping or callable receiving the model. The row hook
wins on overlapping keys; the generated `job_ref` always identifies the model and
primary key. `project_ref` is read from the row unless overridden by supplied
metadata. Avoid secrets and unnecessary personal data in either field.

## Offline model-backed example

This executable example needs configured Django and a transactional test database.
The temporary table and registry cleanup belong to the test harness; an application
would declare a normal model and create its schema through its own migrations.
The dispatcher records a notification without a broker; `run_direct` then executes
the registered task lifecycle against a real `FakeDecisionClient` under zero cash.

```python
from django.apps import apps
from django.db import connection, models, transaction
from django_ergo.assistants import make_async_assistant_mixin, zero_cash_mode
from django_ergo.async_tasks import AsyncTaskPreset, unregister_async_task
from django_ergo.decisions import (
    BinaryAnswer, BinaryQuestion, DecisionAssistant, FakeDecisionClient,
)

client = FakeDecisionClient(answers={"safe": BinaryAnswer(noul=0.98)})
judge = DecisionAssistant(
    kind="docs_review", questions={"safe": BinaryQuestion("Meets the review rubric?")},
    persist=False, client=client,
)
ReviewMixin = make_async_assistant_mixin(
    "review", decision=judge, preset=AsyncTaskPreset.NON_IDEMPOTENT_PAID,
    metadata={"rubric_version": "review/v1"},
)

class DocsReviewJob(ReviewMixin):
    accepted = models.BooleanField(default=False)

    class Meta:
        app_label = "django_ergo"

    def async_review_build_inputs(self, text):
        assert not connection.in_atomic_block
        return text

    def async_review_apply_result(self, result):
        assert connection.in_atomic_block
        self.accepted = result.answers["safe"].noul >= 0.95
        self.save(update_fields=["accepted"])

notifications = []
with connection.schema_editor() as editor:
    editor.create_model(DocsReviewJob)
try:
    with transaction.atomic():
        job = DocsReviewJob.objects.create()
        job.async_review_start("Reviewed evidence", dispatcher=lambda **kw: notifications.append(kw))
        assert not notifications
    assert len(notifications) == 1  # dispatched only after commit
    with zero_cash_mode():
        DocsReviewJob.async_review_run_direct(job.pk, "Reviewed evidence")
    job.refresh_from_db()
    assert job.accepted and len(client.calls) == 1
finally:
    unregister_async_task(DocsReviewJob, "review")
    with connection.schema_editor() as editor:
        editor.delete_model(DocsReviewJob)
    apps.all_models[DocsReviewJob._meta.app_label].pop(DocsReviewJob._meta.model_name, None)
    apps.clear_cache()
```

## Failure and concurrency policy

The runner checks both the instance database and default connection for open atomic
blocks before building and before I/O, raising `RuntimeError` if either is open.
Keep application callbacks from opening a transaction around the runner. After I/O,
the apply hook receives a newly fetched instance under `select_for_update()` in a
transaction on the instance database. Re-read mutable domain prerequisites there;
never apply from an old pre-I/O snapshot.

Cancellation before the call prevents dispatch; cancellation after dispatch can
suppress apply but cannot refund or unsend provider work. Keep irreversible effects
out of build/apply hooks unless they have their own durable authorization and
idempotency mechanism. A database rollback cannot undo an external side effect.

A failed result becomes an exception: spend-denied results become `SpendDeniedError`,
timeout/transport errors (including HTTP 502/504) become `UncertainTransportError`,
and other unsuccessful results become `RuntimeError`. Attention escalation runs on
failure when configured; escalation failure is logged without replacing the original
exception. Reconcile uncertain work using provider receipts and local job records.
Do not use a task retry or generic attention auto-retry to resubmit it.

`NON_IDEMPOTENT_PAID` is the required safety behavior: early acknowledgement,
no worker-loss redelivery and no automatic retries. The default preset supplies it;
`preset=None` is also accepted only if the resulting settings remain safe. The
factory rejects any `acks_late`, `reject_on_worker_lost`, positive `max_retries`, or
nonempty `retry_on`. Replay caching does not make the first paid request atomic
with the cache write, so it cannot justify relaxing these checks.

Test success, atomic guards, cancellation before/after I/O, spend denial and uncertain
transport separately. Enter `zero_cash_mode()` inside the worker execution, not
just where you enqueue; context variables do not travel through Celery messages.
Offline fakes test orchestration, not live provider wiring. See [tiered thinking](tiered-thinking.md)
for an actual fake-engine Assistant call and [batching](batching-for-cost.md) for
bounded continuations.
