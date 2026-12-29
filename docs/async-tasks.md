# Async Tasks (`django_ergo.async_tasks`)

`django_ergo.async_tasks` provides a Celery-only abstract Django model mixin, a single generic Celery dispatcher, a stale-task reaper, and a reusable Django Admin mixin for tracking long-running background jobs directly on your Django models.

It ships **zero concrete models** and **zero migrations** inside `django_ergo`, and importing core types (`make_async_task_mixin`, `AsyncTaskStatus`, `AsyncTaskContinuation`, `reap_stale_tasks`, `make_async_task_admin_mixin`) does not require Celery to be installed.

---

## Installation & Celery Setup

Install the optional `async-tasks` extra (which adds `celery>=5.3`):

```bash
pip install "django-ergo[async-tasks]"
```

Register the generic Celery tasks in your Celery app configuration by adding `"django_ergo.async_tasks.tasks"` to `CELERY_IMPORTS` (or passing `"django_ergo.async_tasks"` to `app.autodiscover_tasks(...)`):

```python
# settings.py
CELERY_IMPORTS = (
    "django_ergo.async_tasks.tasks",
)

# Optional: schedule periodic stale-task reaping with Celery Beat
from celery.schedules import crontab

CELERY_BEAT_SCHEDULE = {
    "reap-stale-async-tasks": {
        "task": "django_ergo.async_tasks.reap_stale_async_tasks",
        "schedule": 60.0,  # every minute
        "kwargs": {"stale_after_seconds": 300.0},
    },
}
```

### Strictly Celery-Only

Django-Q is deprecated and intentionally unsupported. `django_ergo.async_tasks` relies exclusively on Celery (plus Celery's native `CELERY_TASK_ALWAYS_EAGER=True` mode and an injectable `dispatcher` callable for offline unit tests).

---

## Quickstart

Add one or more `make_async_task_mixin(task_name)` bases to any Django model and implement `async_<task_name>_run_async_impl`:

```python
from django.db import models

from django_ergo.async_tasks import AsyncTaskStatus
from django_ergo.async_tasks import make_async_task_mixin


class VideoJob(
    make_async_task_mixin("render"),
    make_async_task_mixin("transcribe"),
    models.Model,
):
    title = models.CharField(max_length=200)
    output_url = models.URLField(blank=True)

    def async_render_run_async_impl(self, quality: str = "1080p") -> str:
        frames = range(10)
        for idx, _ in enumerate(frames, start=1):
            # Cooperative cancellation check (works under --pool solo too)
            if self.async_render_is_cancelled():
                return "aborted"
            self.async_render_on_progress(
                idx * 10,
                text=f"Rendering frame {idx}/10 ({quality})",
            )
        self.output_url = f"https://cdn.example.com/{self.pk}/{quality}.mp4"
        self.save(update_fields=["output_url"])
        return self.output_url

    def async_render_on_complete(self) -> None:
        # Called only when the task atomically transitions IN_PROGRESS -> COMPLETED
        pass

    def async_transcribe_run_async_impl(self) -> None:
        self.async_transcribe_on_progress(100, text="Done")
```

Start, monitor, cancel, and reset from views, services, or management commands:

```python
job = VideoJob.objects.create(title="Launch trailer")

# Atomically marks PENDING with a pre-assigned UUID task_id and schedules
# dispatch via transaction.on_commit (safe against rollback & uncommitted reads).
task_id = job.async_render_start(quality="4k", apply_options={"queue": "video"})

# Inspect progress & ETA
job.refresh_from_db()
print(job.async_render_status)          # AsyncTaskStatus.IN_PROGRESS
print(job.async_render_progress_pct)    # 40
print(job.async_render_progress_text)   # "Rendering frame 4/10 (4k)"
print(job.async_render_get_eta_remaining())  # float seconds or None

# Cancel atomically in DB + best-effort Celery revoke
cancelled = job.async_render_cancel(reason="User aborted")

# Reset back to PENDING (clears task_id, timestamps, error, traceback, progress)
job.async_render_reset()
```

---

## Audit Summary: Prior Art & Gaps Resolved

`django_ergo.async_tasks` unifies three prior BoundCorp implementations and resolves every production gap found across them:

| Source | Adopted Innovations | Gaps Resolved in `django_ergo.async_tasks` |
| --- | --- | --- |
| **Lee's canonical gist** (`c861fdfa53c119d7e1aa2d2f181435a1`) | Ergonomic `AsyncTaskStatus` + `make_async_task_mixin(task_name)` prefixed fields (`status`, `started_at`, `completed_at`, `task_id`, `error`, `traceback`, `progress_pct`) and lifecycle methods (`get_task_path`, `start`, `cancel`, `reset`, `run`, `run_async_impl`, `on_progress`, `on_complete`, `get_eta_remaining`, `get_eta_datetime`). | Removed Django-Q completely (Celery-only); replaced `datetime.now(tz=timezone.utc)` with `django.utils.timezone.now()`; enqueues inside `transaction.on_commit()` so workers never race uncommitted rows; added atomic `select_for_update()` duplicate-start guard; guarded `get_eta_remaining()` against `started_at is None`, `progress_pct <= 0` / `>= 100`, and negative clock skew; added `*args`/`**kwargs`/`apply_options` forwarding, `\x00` NUL-byte stripping for PostgreSQL, stale-task reaper, and Django Admin mixin. |
| **`boundcorp/storytime`** (`storytime/utils/async_task_mixin.py` + `async_task_registry.py`) | `progress_text` (`TextField(null=True, blank=True)`), `on_progress(progress_pct, text=None)`, and `AsyncTaskContinuation(dispatch)` for multi-step handoffs without prematurely marking `COMPLETED`. | Eliminated per-model Celery task registry boilerplate with one generic `@shared_task` (`django_ergo.async_tasks.run_model_async_task`); added `transaction.on_commit()` and atomic duplicate-start guard; removed hardcoded app-specific `celery.app`; `cancel()` never clobbers already-`COMPLETED` tasks or conflates `CANCELLED` with `FAILED`. |
| **`boundcorp/cabal`** (`cabal/utils/async_task_mixin.py` + `reaper.py` + `038-cancel-in-progress-run-fix.md`) | Single generic `@shared_task` runner; `CANCELLED` and `TIMED_OUT` statuses + `TERMINAL_STATUSES`; atomic conditional DB transitions (`UPDATE ... WHERE status=...` / `select_for_update`); `heartbeat_at` + stale-task reaper (`reap_stale_tasks`, `reap_all_stale_tasks`); `classify_exception(exc)`, `on_cancelled(reason)`, `on_reaped(reason)` hooks; `\x00` NUL-byte stripping. | Carried forward Cabal's `--pool solo` production lesson: Celery `--pool solo` workers do not deliver `SIGUSR1` to a child process, so `cancel()` atomically transitions both `PENDING` and `IN_PROGRESS` rows to `CANCELLED` in PostgreSQL, issues `current_app.control.revoke(...)`, prevents late completion from clobbering `CANCELLED`, and provides a fresh DB `async_<name>_is_cancelled()` check so loops exit promptly under any pool. |

---

## API Reference

### `AsyncTaskStatus` & `TERMINAL_STATUSES`

- `AsyncTaskStatus.PENDING = "pending"`
- `AsyncTaskStatus.IN_PROGRESS = "in_progress"`
- `AsyncTaskStatus.COMPLETED = "completed"`
- `AsyncTaskStatus.FAILED = "failed"`
- `AsyncTaskStatus.CANCELLED = "cancelled"`
- `AsyncTaskStatus.TIMED_OUT = "timed_out"`
- `TERMINAL_STATUSES = frozenset({COMPLETED, FAILED, CANCELLED, TIMED_OUT})`

### Exceptions

- `AsyncTaskError`: base exception for all `django_ergo.async_tasks` errors.
- `AsyncTaskAlreadyRunningError(AsyncTaskError)`: raised by `start()` when a row is already `IN_PROGRESS` or already queued (`PENDING` with a non-empty `task_id`) unless `force=True`.
- `AsyncTaskInvalidStateError(AsyncTaskError)`: raised when starting an unsaved instance (`pk is None`), or when restarting a terminal task with `allow_restart=False` and `force=False`.

### `AsyncTaskContinuation(dispatch)`

Return `AsyncTaskContinuation(dispatch=callable)` from `async_<name>_run_async_impl` to hand off to a follow-up task or pipeline step without marking the row `COMPLETED`. If the task was cancelled concurrently before handoff, `dispatch()` is skipped cleanly.

### `make_async_task_mixin(task_name, *, heartbeat_interval=0.0, allow_restart=True)`

`task_name` must match `^[a-z][a-z0-9_]*$`, must not contain `__`, and must not end with `_`.

#### Generated Fields (`prefix = f"async_{task_name}"`)

| Field | Type |
| --- | --- |
| `{prefix}_status` | `CharField(max_length=32, choices=AsyncTaskStatus.choices, default=AsyncTaskStatus.PENDING, db_index=True)` |
| `{prefix}_started_at` | `DateTimeField(null=True, blank=True)` |
| `{prefix}_completed_at` | `DateTimeField(null=True, blank=True)` |
| `{prefix}_heartbeat_at` | `DateTimeField(null=True, blank=True)` |
| `{prefix}_task_id` | `CharField(max_length=255, null=True, blank=True)` |
| `{prefix}_error` | `TextField(null=True, blank=True)` |
| `{prefix}_traceback` | `TextField(null=True, blank=True)` |
| `{prefix}_progress_pct` | `IntegerField(default=0)` |
| `{prefix}_progress_text` | `TextField(null=True, blank=True)` |

#### Generated Methods (`prefix = f"async_{task_name}"`)

- **`@classmethod {prefix}_get_task_path() -> str`**: returns `f"{app_label}.{model_name}:{task_name}"`.
- **`{prefix}_start(*args, apply_options=None, force=False, use_on_commit=True, dispatcher=None, **kwargs) -> str`**:
  - Locks the row with `select_for_update()` inside `transaction.atomic()`.
  - Enforces duplicate-start and `allow_restart` guards (bypassed when `force=True`).
  - Pre-assigns a UUID `task_id` (or uses `apply_options["task_id"]`), resets all task fields to `PENDING`, and registers Celery dispatch via `transaction.on_commit()` (or immediately when `use_on_commit=False`).
  - Returns `task_id`.
- **`@classmethod {prefix}_run(cls, pk, *args, **kwargs)`**:
  - Atomically claims `WHERE pk=pk AND status=PENDING` -> `IN_PROGRESS`, setting `started_at`, `heartbeat_at`, and `task_id` (from Celery `self.request.id` context when unset). Returns `None` without running `run_async_impl` if claim matches 0 rows.
  - Starts an optional daemon heartbeat thread when `heartbeat_interval > 0` (always stopped and thread-local DB connections closed in `finally`).
  - Runs `run_async_impl(*args, **kwargs)`, handling `AsyncTaskContinuation`, atomic `COMPLETED` finalization (`WHERE status=IN_PROGRESS`), and exception recording with `classify_exception(exc)` and `\x00` NUL-byte stripping.
- **`{prefix}_run_async_impl(self, *args, **kwargs)`**: override on your concrete model.
- **`{prefix}_cancel(self, reason="Cancelled", *, terminate=True, signal="SIGTERM", revoker=None) -> bool`**:
  - Atomically transitions `PENDING` or `IN_PROGRESS` rows to `CANCELLED` without clobbering terminal states.
  - Calls `current_app.control.revoke(task_id, terminate=terminate, signal=signal)` (or custom `revoker`), swallowing broker errors so DB cancellation never rolls back.
  - Invokes `{prefix}_on_cancelled(reason)` and returns `True` when this call performed the transition.
- **`{prefix}_is_cancelled(self) -> bool`**: executes a fresh DB check (`status == CANCELLED`) for cooperative cancellation inside loops and `--pool solo` workers.
- **`{prefix}_reset(self) -> None`**: resets all 9 fields back to initial `PENDING` state (`task_id=None`, `progress_pct=0`, etc.).
- **`{prefix}_on_progress(self, progress_pct: int, text: str | None = None) -> int`**: clamps percentage to `0..100`, bumps `heartbeat_at = timezone.now()`, optionally updates `progress_text`, persists via `update_fields`, and returns the clamped percentage.
- **Lifecycle Hooks**: `{prefix}_on_complete()`, `{prefix}_on_cancelled(reason)`, `{prefix}_on_reaped(reason)`, `{prefix}_classify_exception(exc) -> str`.
- **ETA Helpers**: `{prefix}_get_eta_remaining() -> float | None`, `{prefix}_get_eta_datetime() -> datetime | None`.

### Generic Celery Tasks (`django_ergo.async_tasks.tasks`)

- `run_model_async_task` (`name="django_ergo.async_tasks.run_model_async_task"`): resolves `apps.get_model(app_label, model_name)`, validates `async_<task_name>_run`, binds `self.request.id` via a `ContextVar` (never colliding with user `**kwargs`), and invokes `runner(pk, *args, **kwargs)`.
- `reap_stale_async_tasks` (`name="django_ergo.async_tasks.reap_stale_async_tasks"`): invokes `reap_all_stale_tasks(stale_after=timedelta(seconds=stale_after_seconds), status=status)`.

### Stale-Task Reaper (`django_ergo.async_tasks.reaper`)

- `reap_stale_tasks(model_cls, task_name, *, stale_after=timedelta(minutes=5), now=None, status=AsyncTaskStatus.TIMED_OUT) -> list`
- `reap_all_stale_tasks(*, stale_after=timedelta(minutes=5), now=None, status=AsyncTaskStatus.TIMED_OUT) -> dict[str, list]`

Concrete models inheriting from `make_async_task_mixin(...)` are auto-registered via Django's `class_prepared` signal (abstract, proxy, and historical `__fake__` migration models are ignored). A row is reaped when `status == IN_PROGRESS` and either `heartbeat_at < now - stale_after` or (`heartbeat_at is None` and `started_at < now - stale_after`).

### Django Admin Mixin (`django_ergo.async_tasks.admin`)

```python
from django.contrib import admin

from django_ergo.async_tasks import make_async_task_admin_mixin


@admin.register(VideoJob)
class VideoJobAdmin(
    make_async_task_admin_mixin("render"),
    make_async_task_admin_mixin("transcribe"),
    admin.ModelAdmin,
):
    list_display = (
        "title",
        "async_render_status_badge",
        "async_render_progress_display",
        "async_transcribe_status_badge",
    )

    def get_readonly_fields(self, request, obj=None):
        return (
            *super().get_readonly_fields(request, obj),
            *self.get_async_render_readonly_fields(),
            *self.get_async_transcribe_readonly_fields(),
        )

    def get_fieldsets(self, request, obj=None):
        return (
            (None, {"fields": ("title", "output_url")}),
            self.get_async_render_fieldset(),
            self.get_async_transcribe_fieldset(),
        )
```

Each mixin automatically registers three safe admin actions (`async_<name>_action_start`, `async_<name>_action_cancel`, `async_<name>_action_reset`) via `get_actions()`, so multiple admin mixins compose cleanly on one `ModelAdmin`.

---

## Deterministic Multi-Mixin Migrations

`make_async_task_mixin("render")` generates an abstract `models.Model` subclass with a deterministic class name (`AsyncRenderTaskMixin`), deterministic field names (`async_render_*`), and deterministic `TextChoices` definitions. Combining multiple mixins on a single model (`make_async_task_mixin("render")` and `make_async_task_mixin("transcribe")`) produces distinct columns with zero collisions and zero spurious migrations on repeat `makemigrations` runs.

---

## Combining with `Assistant` / `DecisionAssistant`

Because Celery workers execute synchronously, call an assistant's synchronous `.run()` method directly inside `async_<name>_run_async_impl` and report progress / check cancellation around stages:

```python
from django.db import models

from django_ergo.async_tasks import AsyncTaskStatus
from django_ergo.async_tasks import make_async_task_mixin


class SupportTriageJob(make_async_task_mixin("triage"), models.Model):
    ticket_body = models.TextField()
    decision_label = models.CharField(max_length=64, blank=True)
    rationale = models.TextField(blank=True)

    def async_triage_classify_exception(self, exc: Exception) -> str:
        if isinstance(exc, TimeoutError):
            return AsyncTaskStatus.TIMED_OUT
        return AsyncTaskStatus.FAILED

    def async_triage_run_async_impl(self) -> str:
        self.async_triage_on_progress(15, text="Building triage assistant")
        if self.async_triage_is_cancelled():
            return "cancelled"

        # Synchronous Assistant / DecisionAssistant .run() inside the Celery worker
        assistant = build_triage_decision_assistant()
        self.async_triage_on_progress(40, text="Running model decision")
        outcome = assistant.run(self.ticket_body)

        self.decision_label = outcome.decision
        self.rationale = outcome.rationale
        self.save(update_fields=["decision_label", "rationale"])
        self.async_triage_on_progress(95, text="Decision persisted")
        return outcome.decision
```

If you are calling an async Ergo helper such as `run_structured_call` from `django_ergo.conversation.structured`, wrap it with `asgiref.sync.async_to_sync(run_structured_call)(spec, prompt)` inside `run_async_impl`.

---

## Testing Patterns

### 1. Real Celery Eager Mode (`CELERY_TASK_ALWAYS_EAGER=True`)

```python
from celery import current_app
from django.test import TransactionTestCase


class VideoJobEagerTests(TransactionTestCase):
    def test_render_happy_path(self):
        prev_eager = current_app.conf.task_always_eager
        prev_prop = current_app.conf.task_eager_propagates
        current_app.conf.task_always_eager = True
        current_app.conf.task_eager_propagates = True
        try:
            job = VideoJob.objects.create(title="Demo")
            job.async_render_start(quality="720p")
            job.refresh_from_db()
            assert job.async_render_status == AsyncTaskStatus.COMPLETED
            assert job.async_render_progress_pct == 100
        finally:
            current_app.conf.task_always_eager = prev_eager
            current_app.conf.task_eager_propagates = prev_prop
```

Inside a standard Django `TestCase` (which wraps each test in an outer transaction), either wrap `start()` with `with self.captureOnCommitCallbacks(execute=True):` or pass `use_on_commit=False`.

### 2. Offline Unit Tests with Injectable `dispatcher` & `revoker`

Pass `dispatcher=` to `start()` and `revoker=` to `cancel()` to test queuing, options forwarding, rollback safety, and cancellation without a Celery broker:

```python
dispatched = []
task_id = job.async_render_start(
    "arg1",
    quality="4k",
    apply_options={"queue": "gpu", "countdown": 10},
    use_on_commit=False,
    dispatcher=lambda **call: dispatched.append(call),
)
assert dispatched[0]["task_id"] == task_id
assert dispatched[0]["args"] == ("arg1",)
assert dispatched[0]["kwargs"] == {"quality": "4k"}
assert dispatched[0]["apply_options"] == {"queue": "gpu", "countdown": 10}

revoked = []
assert job.async_render_cancel(
    reason="No longer needed",
    revoker=lambda tid, **opts: revoked.append((tid, opts)),
)
assert revoked == [(task_id, {"terminate": True, "signal": "SIGTERM"})]
```
