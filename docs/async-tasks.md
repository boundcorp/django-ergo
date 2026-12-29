# Async Tasks (`django_ergo.async_tasks`)

`django_ergo.async_tasks` provides a Celery-only abstract Django model mixin, generic Celery task dispatchers (supporting `acks_late=False` and `acks_late=True`), a lease-aware stale-task reaper, and a reusable Django Admin mixin for tracking long-running background jobs directly on your Django models.

It ships **zero concrete models** and **zero migrations** inside `django_ergo`, and importing core types (`make_async_task_mixin`, `AsyncTaskSpec`, `AsyncTaskStatus`, `AsyncTaskContinuation`, `reap_stale_tasks`, `AsyncTaskAdminMixin`, `make_async_task_admin_mixin`) does not require Celery to be installed.

---

## Installation & Celery Setup

Install the optional `celery` extra (or `async-tasks` alias), which adds `celery>=5.3`:

```bash
pip install "django-ergo[celery]"
```

Register the generic Celery tasks in your Celery app configuration by adding `"django_ergo.async_tasks.tasks"` to `CELERY_IMPORTS` (or passing `"django_ergo.async_tasks"` to `app.autodiscover_tasks(...)`):

```python
# settings.py
CELERY_IMPORTS = (
    "django_ergo.async_tasks.tasks",
)

# Optional: schedule periodic lease-aware stale-task reaping with Celery Beat
CELERY_BEAT_SCHEDULE = {
    "reap-stale-async-tasks": {
        "task": "django_ergo.async_tasks.reap_stale_async_tasks",
        "schedule": 60.0,  # every minute
        "kwargs": {
            "stale_after_seconds": 300.0,
            "queued_stale_after_seconds": 900.0,
        },
    },
}
```

### Strictly Celery-Only

Django-Q is deprecated and intentionally unsupported. `django_ergo.async_tasks` relies exclusively on Celery (plus Celery's native `CELERY_TASK_ALWAYS_EAGER=True` mode and an injectable `dispatcher` callable for offline unit tests).

---

## Quickstart

Add one or more `make_async_task_mixin(task_name, ...)` bases to any Django model and implement `async_<task_name>_run_async_impl`:

```python
from django.db import models

from django_ergo.async_tasks import AsyncTaskContinuation
from django_ergo.async_tasks import AsyncTaskStatus
from django_ergo.async_tasks import make_async_task_mixin


class VideoJob(
    make_async_task_mixin(
        "render",
        acks_late=True,
        max_retries=2,
        retry_on=(ConnectionError, TimeoutError),
        soft_time_limit=600,
        time_limit=660,
        advisory_lock_key=lambda obj: f"video-render:{obj.pk}",
    ),
    make_async_task_mixin("transcribe"),
    models.Model,
):
    title = models.CharField(max_length=200)
    output_url = models.URLField(blank=True)

    def async_render_run_async_impl(
        self,
        quality: str = "1080p",
        batch: int = 0,
    ) -> str | AsyncTaskContinuation:
        # Cooperative cancellation check (works under --pool solo too)
        if self.async_render_is_cancelled():
            return "aborted"

        if batch < 2:
            self.async_render_on_progress(
                (batch + 1) * 40,
                text=f"Rendered batch {batch + 1}/3 ({quality})",
            )
            # Re-enqueues next batch via transaction.on_commit while keeping
            # status=IN_PROGRESS, preserving started_at and progress_pct.
            return AsyncTaskContinuation(
                kwargs={"quality": quality, "batch": batch + 1},
                countdown=2,
            )

        self.output_url = f"https://cdn.example.com/{self.pk}/{quality}.mp4"
        self.save(update_fields=["output_url"])
        return self.output_url

    def async_render_on_complete(self) -> None:
        # Called once when the final batch atomically transitions IN_PROGRESS -> COMPLETED
        pass

    def async_transcribe_run_async_impl(self) -> None:
        self.async_transcribe_on_progress(100, text="Done")
```

Start, monitor, cancel, and reset from views, services, or management commands:

```python
job = VideoJob.objects.create(title="Launch trailer")

# Atomically CAS-transitions idle/terminal -> QUEUED with a pre-assigned UUID task_id
# and schedules dispatch via transaction.on_commit (with broker-failure recovery).
task_id = job.async_render_start(quality="4k", apply_options={"queue": "video"})

# Inspect progress, worker ownership, & ETA
job.refresh_from_db()
print(job.async_render_status)            # AsyncTaskStatus.IN_PROGRESS
print(job.async_render_worker_hostname)   # "celery@worker-pod-1"
print(job.async_render_progress_pct)      # 40
print(job.async_render_progress_text)     # "Rendered batch 1/3 (4k)"
print(job.async_render_get_eta_remaining())  # float seconds or None

# Cancel atomically in DB (PENDING/QUEUED/IN_PROGRESS -> CANCELLED) + Celery revoke
cancelled = job.async_render_cancel(reason="User aborted")

# Reset back to PENDING (clears task_id, timestamps, worker_hostname, error, progress)
job.async_render_reset()
```

---

## Audit Summary: Prior Art, Storytime Live Bugs Fixed & Cabal Lessons

`django_ergo.async_tasks` unifies three prior BoundCorp implementations and resolves all 5 live production bugs identified in `boundcorp/storytime` alongside Cabal's production hardening lessons:

| Source | Adopted Innovations | Gaps & Production Bugs Resolved in `django_ergo.async_tasks` |
| --- | --- | --- |
| **Lee's canonical gist** (`c861fdfa53c119d7e1aa2d2f181435a1`) | Ergonomic `AsyncTaskStatus` + `make_async_task_mixin(task_name)` prefixed fields (`status`, `started_at`, `completed_at`, `task_id`, `error`, `traceback`, `progress_pct`) and lifecycle methods (`get_task_path`, `start`, `cancel`, `reset`, `run`, `run_async_impl`, `on_progress`, `on_complete`, `get_eta_remaining`, `get_eta_datetime`). | Removed Django-Q completely (strictly Celery-only); replaced `datetime.now(tz=timezone.utc)` with `django.utils.timezone.now()`; added `transaction.on_commit()` dispatch; added atomic CAS duplicate-start guard; guarded `get_eta_remaining()` against `started_at is None`, `progress_pct <= 0` / `>= 100`, and negative clock skew; added `*args`/`**kwargs`/`apply_options` forwarding, `\x00` NUL-byte stripping for PostgreSQL, lease-aware reaper, and Django Admin mixin. |
| **`boundcorp/storytime`** (`storytime/utils/async_task_mixin.py` + `async_task_registry.py`) | `progress_text` (`TextField(null=True, blank=True)`), `on_progress(progress_pct, text=None)`, and `AsyncTaskContinuation` for multi-batch handoffs without prematurely marking `COMPLETED`. | Fixed **all 5 live Storytime bugs**: (1) `transaction.on_commit` + broker-failure `try/except` recovery so dispatch failures log via `logger.exception` and atomically mark rows `FAILED` instead of sticking in `PENDING`/`QUEUED`; (2) dedicated `QUEUED` status + single-statement atomic CAS guard (`UPDATE ... WHERE pk=... AND status IN (...)`) rejecting double-clicks/races + continuation-safe `_mark_in_progress` preserving `started_at` and `progress_pct` across batches/retries; (3) per-mixin Celery options (`acks_late`, `max_retries`, `retry_on`, `soft_time_limit`, `time_limit`) + PostgreSQL session advisory lock (`pg_try_advisory_lock`/`pg_advisory_unlock`) + `celery.control.revoke` on `cancel()`; (4) per-row `worker_hostname` + `heartbeat_at` lease-expiry reaper that never nukes healthy runs on other pods during rolling deploys; (5) reusable `AsyncTaskAdminMixin` with `QUEUED` badge, worker/heartbeat columns, automatic readonly protection, and safe cancel/reset/reap actions. |
| **`boundcorp/cabal`** (`cabal/utils/async_task_mixin.py` + `reaper.py` + `038-cancel-in-progress-run-fix.md`) | Single generic `@shared_task` runner; `CANCELLED` and `TIMED_OUT` statuses + `TERMINAL_STATUSES`; atomic conditional DB transitions (`UPDATE ... WHERE status=...`); `heartbeat_at` + stale-task reaper; `classify_exception(exc)`, `on_cancelled(reason)`, `on_reaped(reason)` hooks; `\x00` NUL-byte stripping. | Carried forward Cabal's `--pool solo` production lesson: Celery `--pool solo` workers do not deliver `SIGUSR1` to a child process, so `cancel()` atomically transitions `PENDING`, `QUEUED`, and `IN_PROGRESS` rows to `CANCELLED` in PostgreSQL, issues `current_app.control.revoke(...)`, prevents late completion from clobbering `CANCELLED`, and provides a fresh DB `async_<name>_is_cancelled()` check so loops exit promptly under any pool. |

### The 5 Storytime Live Bugs Fixed

1. **Unprotected broker dispatch leaving rows stuck in `PENDING`/`QUEUED`**: Both `transaction.on_commit` and `use_on_commit=False` dispatch paths (and continuation dispatch) wrap broker calls in `try/except Exception`, log via `logger.exception(...)`, and atomically mark the row `FAILED` (`error`, `traceback`, `completed_at=timezone.now()`) without breaking post-commit hooks.
2. **Conflated `PENDING`/`QUEUED`, race-prone start guard, and continuation state clobbering**: `QUEUED` is a distinct state; `start()` uses a single atomic conditional `UPDATE ... WHERE pk=... AND status IN (...)` CAS guard; `_mark_in_progress(..., continuation=True)` and `AsyncTaskContinuation` preserve `started_at` and `progress_pct` across batches and retries while refreshing `heartbeat_at`, `worker_hostname`, and `task_id`.
3. **Hardcoded Celery task options and missing distributed lock / revoke**: `make_async_task_mixin(...)` stores `acks_late`, `max_retries`, `soft_time_limit`, `time_limit`, `retry_on`, and `advisory_lock_key` on `AsyncTaskSpec`, routes `acks_late=True` to a dedicated `acks_late=True` shared task, forwards time limits via `apply_async`, retries matching exceptions while keeping `IN_PROGRESS`, guards critical sections with `pg_try_advisory_lock`/`pg_advisory_unlock` (with safe in-process fallback on non-PostgreSQL), and revokes via `celery.control.revoke` on `cancel()`.
4. **Rolling-deploy false reaping without worker ownership or heartbeat leases**: Every row records `{prefix}_worker_hostname` and `{prefix}_heartbeat_at` on claim, continuation, progress, and heartbeat ticks. `reap_stale_tasks` only reaps lease-expired rows (`heartbeat_at < now - stale_after`), supports `worker_hostname` filtering for per-pod orphan cleanup, and optionally recovers rows stuck in `QUEUED` via `queued_stale_after`.
5. **Ad-hoc admin views without `QUEUED`/worker/heartbeat visibility or safe actions**: `make_async_task_admin_mixin` (subclassing `AsyncTaskAdminMixin`) provides `QUEUED` badge styling, `worker_hostname` and `heartbeat_at` columns, automatic `get_readonly_fields()` protection, and safe `start`/`cancel`/`reset`/`reap` actions.

### Execution Contract Presets (`idempotent` vs `non_idempotent_paid`)

`make_async_task_mixin` provides two first-class execution contract presets (`AsyncTaskPreset` / `EXECUTION_PRESETS`):

| Preset | Celery Semantics | Use Case |
| --- | --- | --- |
| `preset="idempotent"` | `acks_late=True`, `reject_on_worker_lost=True` (routed to `run_model_async_task_idempotent`) | Safe, idempotent tasks that should be re-queued if a worker pod dies mid-flight. |
| `preset="non_idempotent_paid"` | Enforces `acks_late=False`, `reject_on_worker_lost=False`, `max_retries=0` (forbids overriding with `acks_late=True`, `reject_on_worker_lost=True`, or `max_retries > 0`) | Paid LLM / external API batch tasks where broker re-delivery or automatic retries could double-bill. |

### Storytime `projects` Zero-Migration Column Compatibility

Default field naming is `async_<name>_*`, which matches Storytime's existing `projects` task tables (`PipelineRun`, `DirectorBriefTask`, `DirectorCDTask`, `DesignEntityRenderTask`) with **zero column renames or destructive SQL churn** across all 8 base columns:

| Base Column (zero rename/alter churn) | Field Definition |
| --- | --- |
| `async_<name>_status` | `CharField(max_length=32, choices=AsyncTaskStatus.choices, default="pending", db_index=True)` |
| `async_<name>_started_at` | `DateTimeField(null=True, blank=True)` |
| `async_<name>_completed_at` | `DateTimeField(null=True, blank=True)` |
| `async_<name>_task_id` | `CharField(max_length=255, null=True, blank=True)` |
| `async_<name>_error` | `TextField(null=True, blank=True)` |
| `async_<name>_traceback` | `TextField(null=True, blank=True)` |
| `async_<name>_progress_pct` | `IntegerField(default=0)` |
| `async_<name>_progress_text` | `TextField(null=True, blank=True)` |

Only four additive, backwards-compatible columns are added on adoption (nullable or empty-string default, safe for online zero-downtime `ADD COLUMN` in PostgreSQL):
- `async_<name>_heartbeat_at` (`DateTimeField(null=True, blank=True)`)
- `async_<name>_worker_hostname` (`CharField(max_length=255, blank=True, default="")`)
- `async_<name>_run_id` (`CharField(max_length=64, blank=True, default="")`) — unique logical run generation assigned per `start()`, preserved across continuations/retries
- `async_<name>_claim_token` (`CharField(max_length=64, blank=True, default="")`) — atomic delivery/execution ownership token (`""` idle/queued, `"owner:<uuid>"` active worker lease, `"pending"` awaiting expected continuation/retry delivery, `"handoff"` custom continuation handoff)

---

## API Reference

### `AsyncTaskStatus` & Status Sets

- `AsyncTaskStatus.PENDING = "pending"`
- `AsyncTaskStatus.QUEUED = "queued"`
- `AsyncTaskStatus.IN_PROGRESS = "in_progress"`
- `AsyncTaskStatus.COMPLETED = "completed"`
- `AsyncTaskStatus.FAILED = "failed"`
- `AsyncTaskStatus.CANCELLED = "cancelled"`
- `AsyncTaskStatus.TIMED_OUT = "timed_out"`
- `ACTIVE_STATUSES = frozenset({QUEUED, IN_PROGRESS})`
- `TERMINAL_STATUSES = frozenset({COMPLETED, FAILED, CANCELLED, TIMED_OUT})`
- `STARTABLE_STATUSES = frozenset({PENDING, COMPLETED, FAILED, CANCELLED, TIMED_OUT})`

### Exceptions

- `AsyncTaskError`: base exception for all `django_ergo.async_tasks` errors.
- `AlreadyRunningError` (alias of `AsyncTaskAlreadyRunningError(AsyncTaskError)`): raised by `start()` when a row is already `QUEUED` or `IN_PROGRESS` unless `force=True`.
- `AsyncTaskInvalidStateError(AsyncTaskError)`: raised when starting an unsaved instance (`pk is None`), continuing a non-`IN_PROGRESS` or non-owned row, or restarting a terminal task with `allow_restart=False` and `force=False`.
- `AsyncTaskLeaseActiveError(AsyncTaskError)`: raised (or passed to Celery `retry(...)`) when an `idempotent` (`reject_on_worker_lost=True`) redelivery arrives while another live worker's lease is still fresh.

### `AsyncTaskContinuation`

```python
AsyncTaskContinuation(
    dispatch=None,         # optional custom handoff callable
    args=(),               # positional args for next batch
    kwargs=None,           # keyword args for next batch
    countdown=None,        # optional Celery countdown seconds
    apply_options=None,    # optional extra apply_async options
    dispatcher=None,       # optional injectable dispatcher for offline tests
)
```

- **Self-continuation mode** (`dispatch=None`): re-enqueues the same model task via `transaction.on_commit(...)` with continuation headers while keeping `status == IN_PROGRESS`. The next batch preserves `started_at` and `progress_pct` while refreshing `heartbeat_at`, `worker_hostname`, and `task_id`. If continuation dispatch fails, the row is atomically marked `FAILED` with `error`, `traceback`, and `completed_at`.
- **Custom handoff mode** (`dispatch=callable`): invokes `dispatch()` via `transaction.on_commit(...)` without marking `COMPLETED`. If the task was cancelled concurrently, dispatch is skipped cleanly; if `dispatch()` fails, the row is atomically marked `FAILED`.

### `make_async_task_mixin(task_name, ...)` & `AsyncTaskSpec`

```python
make_async_task_mixin(
    task_name: str,
    *,
    heartbeat_interval: float = 0.0,
    allow_restart: bool = True,
    preset: str | None = None,
    acks_late: bool | None = None,
    reject_on_worker_lost: bool | None = None,
    max_retries: int | None = None,
    soft_time_limit: int | None = None,
    time_limit: int | None = None,
    retry_on: tuple[type[BaseException], ...] = (),
    advisory_lock_key: str | Callable[[models.Model], str] | None = None,
    progress_min_interval_seconds: float = 1.0,
    progress_min_pct_delta: int = 5,
    lease_timeout: float | timedelta = 300.0,
)
```

`task_name` must match `^[a-z][a-z0-9_]*$`, must not contain `__`, and must not end with `_`. Options are stored on an immutable `AsyncTaskSpec` accessible via `Model.async_<task_name>_get_spec()`.

#### Generated Fields (`prefix = f"async_{task_name}"`)

| Field | Type |
| --- | --- |
| `{prefix}_status` | `CharField(max_length=32, choices=AsyncTaskStatus.choices, default=AsyncTaskStatus.PENDING, db_index=True)` |
| `{prefix}_started_at` | `DateTimeField(null=True, blank=True)` |
| `{prefix}_completed_at` | `DateTimeField(null=True, blank=True)` |
| `{prefix}_heartbeat_at` | `DateTimeField(null=True, blank=True)` |
| `{prefix}_worker_hostname` | `CharField(max_length=255, blank=True, default="")` |
| `{prefix}_task_id` | `CharField(max_length=255, null=True, blank=True)` |
| `{prefix}_error` | `TextField(null=True, blank=True)` |
| `{prefix}_traceback` | `TextField(null=True, blank=True)` |
| `{prefix}_progress_pct` | `IntegerField(default=0)` |
| `{prefix}_progress_text` | `TextField(null=True, blank=True)` |
| `{prefix}_run_id` | `CharField(max_length=64, blank=True, default="")` |
| `{prefix}_claim_token` | `CharField(max_length=64, blank=True, default="")` |

#### Generated Methods (`prefix = f"async_{task_name}"`)

- **`@classmethod {prefix}_get_task_path() -> str`**: returns `f"{app_label}.{model_name}:{task_name}"`.
- **`@classmethod {prefix}_get_spec() -> AsyncTaskSpec`**: returns the immutable `AsyncTaskSpec`.
- **`{prefix}_start(*args, apply_options=None, force=False, use_on_commit=True, dispatcher=None, **kwargs) -> str`**:
  - Executes a single atomic CAS `UPDATE ... WHERE pk=... AND status IN (...)` -> `QUEUED` (bypassing status checks only when `force=True`).
  - Pre-assigns a UUID `task_id` (or uses `apply_options["task_id"]`) and fresh `run_id`, clears `claim_token`/`worker_hostname`/`error`/`traceback`/`progress`, records queue timestamp in `heartbeat_at`, and schedules Celery dispatch via `transaction.on_commit()` (or immediately when `use_on_commit=False`).
  - Catches any broker/dispatch exception, logs via `logger.exception(...)`, and atomically marks the row `FAILED` if still in `PENDING`/`QUEUED` for that `task_id`/`run_id`. If the row was deleted, cancelled, or superseded before commit, logs cleanly and returns without aborting subsequent `on_commit` callbacks (genuine eager implementation exceptions still propagate).
- **`{prefix}_continue(*args, countdown=None, apply_options=None, use_on_commit=True, dispatcher=None, **kwargs) -> str`**:
  - Atomically fences on the active `(run_id, claim_token)` owner (or `"handoff"` state after a custom continuation), transitions `claim_token -> "pending"` with the next `task_id`, and enqueues a continuation batch via `transaction.on_commit()` while preserving `IN_PROGRESS` state, `started_at`, and `progress_pct`. Concurrent or non-owner `continue()` calls fail with `AsyncTaskInvalidStateError`.
- **`@classmethod {prefix}_mark_in_progress(cls, pk, *, continuation=False, task_id=None, worker_hostname=None, allow_direct=False) -> bool`**:
  - First claim (`continuation=False`): transitions `QUEUED -> IN_PROGRESS`, requiring the delivery `task_id` to match the persisted expected `task_id` and `claim_token == ""`, and minting a fresh `"owner:<uuid>"` token.
  - Continuation claim (`continuation=True`): atomically consumes `claim_token == "pending"` for the matching `task_id` into a fresh `"owner:<uuid>"` token ONCE (guaranteeing single-flight execution across duplicate or stale continuation deliveries), preserving `started_at`, `run_id`, and `progress_pct`.
- **`@classmethod {prefix}_run(cls, pk, *args, **kwargs)`** and **`@classmethod {prefix}_run_direct(cls, pk, *args, **kwargs)`**:
  - `_run` requires a matching Celery delivery `task_id` for broker/eager deliveries; `_run_direct` provides an explicit path for direct invocations without a Celery delivery context.
  - For `idempotent` (`reject_on_worker_lost=True`) worker-loss redeliveries matching the persisted `task_id` while `IN_PROGRESS`: atomically reclaims with a fresh `claim_token` if the prior lease exceeded `lease_timeout`, or defers via Celery `retry(...)` with backoff if the prior lease is still fresh (never executing concurrently or silently acknowledging).
  - Captures immutable `(run_id, claim_token)` at claim time and fences every DB write (heartbeats, progress updates, retries, continuations, completion, and failure) so stale/reaped/cancelled workers can never overwrite a newer run or fire hooks for it.
- **`{prefix}_run_async_impl(self, *args, **kwargs)`**: override on your concrete model.
- **`{prefix}_cancel(self, reason="Cancelled", *, terminate=True, signal="SIGTERM", revoker=None) -> bool`**:
  - Atomically transitions `PENDING`, `QUEUED`, or `IN_PROGRESS` rows to `CANCELLED` (clearing `claim_token`) without clobbering terminal states.
  - Schedules `current_app.control.revoke(task_id, terminate=terminate, signal=signal)` (or custom `revoker`) and `on_cancelled(reason)` via `transaction.on_commit(...)` so an enclosing transaction rollback never revokes an active task, while swallowing broker revoke errors inside the post-commit callback.
- **`{prefix}_is_cancel_requested(self) -> bool`** (and alias `{prefix}_is_cancelled(self) -> bool`): executes a fresh DB check that treats explicit `CANCELLED` status, deleted rows, or loss of active `(run_id, claim_token)` ownership as a stop request for cooperative cancellation inside loops and `--pool solo` workers.
- **`{prefix}_reset(self) -> None`**: resets all 12 fields back to initial `PENDING` state (`task_id=None`, `worker_hostname=""`, `run_id=""`, `claim_token=""`, `progress_pct=0`, etc.).
- **`@classmethod {prefix}_recover_stale(cls, *, stale_after=timedelta(minutes=5), now=None, status=TIMED_OUT, worker_hostname=None, queued_stale_after=None, pks=None) -> list`**: convenience classmethod delegating to `recover_stale` / `reap_stale_tasks`.
- **`{prefix}_on_progress(self, progress_pct: int, text: str | None = None, *, force: bool = False, min_interval_seconds: float | None = None, min_pct_delta: int | None = None) -> int`**: clamps percentage to `0..100`, enforces monotonic non-decreasing progress within a run via per-instance locking + DB `Greatest(...)` fenced by `(run_id, claim_token)` (resetting the floor only on a new run/reset), and debounces DB writes using `min_interval_seconds=1.0` or `min_pct_delta=5` (always flushing on first update, `force=True`, `100%`, and automatically flushing any pending progress on task continuation, completion, retry, or failure). Also provides `{prefix}_flush_progress() -> bool`.
- **Lifecycle Hooks**: `{prefix}_on_complete()`, `{prefix}_on_cancelled(reason)`, `{prefix}_on_reaped(reason)`, `{prefix}_classify_exception(exc) -> str`.
- **ETA Helpers**: `{prefix}_get_eta_remaining() -> float | None`, `{prefix}_get_eta_datetime() -> datetime | None`.

### Generic Celery Tasks (`django_ergo.async_tasks.tasks`)

- `run_model_async_task` (`name="django_ergo.async_tasks.run_model_async_task"`, `acks_late=False, reject_on_worker_lost=False`)
- `run_model_async_task_acks_late` (`name="django_ergo.async_tasks.run_model_async_task_acks_late"`, `acks_late=True, reject_on_worker_lost=False`)
- `run_model_async_task_idempotent` (`name="django_ergo.async_tasks.run_model_async_task_idempotent"`, `acks_late=True, reject_on_worker_lost=True`)
- `reap_stale_async_tasks` (`name="django_ergo.async_tasks.reap_stale_async_tasks"`): accepts `stale_after_seconds=300.0`, `status=AsyncTaskStatus.TIMED_OUT`, `worker_hostname=None`, `queued_stale_after_seconds=None`.

### Lease-Aware Stale-Task Reaper (`django_ergo.async_tasks.reaper`)

- `recover_stale` / `reap_stale_tasks(model_cls, task_name, *, stale_after=timedelta(minutes=5), now=None, status=AsyncTaskStatus.TIMED_OUT, worker_hostname=None, queued_stale_after=None, pks=None) -> list`
- `recover_all_stale` / `reap_all_stale_tasks(*, stale_after=timedelta(minutes=5), now=None, status=AsyncTaskStatus.TIMED_OUT, worker_hostname=None, queued_stale_after=None) -> dict[str, list]`

Concrete models inheriting from `make_async_task_mixin(...)` are auto-registered via Django's `class_prepared` signal (abstract, proxy, and historical `__fake__` migration models are ignored).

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
        "async_render_duration_display",
        "async_render_task_id_display",
        "async_render_error_preview",
        "async_render_worker_hostname_display",
        "async_render_heartbeat_display",
        "async_transcribe_status_badge",
    )

    def get_fieldsets(self, request, obj=None):
        return (
            (None, {"fields": ("title", "output_url")}),
            self.get_async_render_fieldset(),
            self.get_async_transcribe_fieldset(),
        )
```

Each mixin subclasses `AsyncTaskAdminMixin`, automatically adds all 12 task fields to `get_readonly_fields()`, and registers five change-permissioned (`permissions=["change"]`) admin actions (`start`, `cancel`, `retry_failed`, `reset`, and lease-aware `reap`) via `_get_base_actions()`, so Django's `has_change_permission(request)` filtering, object-level `has_change_permission(request, obj)` checks, inherited `get_actions()` suppression policies, and multi-mixin composition all work natively.

---

## Deterministic Multi-Mixin Migrations

`make_async_task_mixin("render")` generates an abstract `models.Model` subclass with a deterministic class name (`AsyncRenderTaskMixin`), deterministic field names (`async_render_*`), and deterministic `TextChoices` definitions. Combining multiple mixins on a single model (`make_async_task_mixin("render")` and `make_async_task_mixin("transcribe")`) produces 24 distinct columns with zero collisions and zero spurious migrations on repeat `makemigrations` runs.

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
            assert job.async_render_worker_hostname != ""
        finally:
            current_app.conf.task_always_eager = prev_eager
            current_app.conf.task_eager_propagates = prev_prop
```

Inside a standard Django `TestCase` (which wraps each test in an outer transaction), either wrap `start()` with `with self.captureOnCommitCallbacks(execute=True):` or pass `use_on_commit=False`.

### 2. Offline Unit Tests with Injectable `dispatcher` & `revoker`

Pass `dispatcher=` to `start()` and `revoker=` to `cancel()` to test queuing, options forwarding, broker-failure recovery, rollback safety, and cancellation without a Celery broker:

```python
dispatched = []
task_id = job.async_render_start(
    "arg1",
    quality="4k",
    apply_options={"queue": "gpu", "countdown": 10},
    use_on_commit=False,
    dispatcher=lambda **call: dispatched.append(call),
)
assert job.async_render_status == AsyncTaskStatus.QUEUED
assert dispatched[0]["task_id"] == task_id
assert dispatched[0]["args"] == ("arg1",)
assert dispatched[0]["kwargs"] == {"quality": "4k"}
assert dispatched[0]["apply_options"] == {
    "soft_time_limit": 600,
    "time_limit": 660,
    "queue": "gpu",
    "countdown": 10,
}

revoked = []
assert job.async_render_cancel(
    reason="No longer needed",
    revoker=lambda tid, **opts: revoked.append((tid, opts)),
)
assert revoked == [(task_id, {"terminate": True, "signal": "SIGTERM"})]
```
