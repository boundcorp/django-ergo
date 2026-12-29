"""Comprehensive tests for django_ergo.async_tasks."""

from __future__ import annotations

import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from unittest.mock import patch

import psycopg
import pytest
from celery import current_app
from django.apps import apps
from django.apps.registry import Apps
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.db import connection
from django.db import connections
from django.db import models
from django.db import transaction
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.questioner import MigrationQuestioner
from django.db.migrations.state import ModelState
from django.db.migrations.state import ProjectState
from django.test import RequestFactory
from django.utils import timezone

from django_ergo.async_tasks import ACTIVE_STATUSES
from django_ergo.async_tasks import EXECUTION_PRESETS
from django_ergo.async_tasks import STARTABLE_STATUSES
from django_ergo.async_tasks import TERMINAL_STATUSES
from django_ergo.async_tasks import AlreadyRunningError
from django_ergo.async_tasks import AsyncTaskAdminMixin
from django_ergo.async_tasks import AsyncTaskAlreadyRunningError
from django_ergo.async_tasks import AsyncTaskContinuation
from django_ergo.async_tasks import AsyncTaskError
from django_ergo.async_tasks import AsyncTaskInvalidStateError
from django_ergo.async_tasks import AsyncTaskPreset
from django_ergo.async_tasks import AsyncTaskSpec
from django_ergo.async_tasks import AsyncTaskStatus
from django_ergo.async_tasks import advisory_lock_id
from django_ergo.async_tasks import get_registered_async_tasks
from django_ergo.async_tasks import make_async_task_admin_mixin
from django_ergo.async_tasks import make_async_task_mixin
from django_ergo.async_tasks import mixin as mixin_module
from django_ergo.async_tasks import reap_all_stale_tasks
from django_ergo.async_tasks import reap_stale_async_tasks
from django_ergo.async_tasks import reap_stale_tasks
from django_ergo.async_tasks import recover_stale
from django_ergo.async_tasks import run_model_async_task
from django_ergo.async_tasks import run_model_async_task_acks_late
from django_ergo.async_tasks import run_model_async_task_idempotent
from django_ergo.async_tasks import tasks as tasks_module
from django_ergo.async_tasks import unregister_async_task


def _register_test_models(model_classes: list[type[models.Model]]) -> None:
    with connection.schema_editor() as editor:
        for model_cls in model_classes:
            editor.create_model(model_cls)


def _cleanup_test_models(
    model_classes: list[type[models.Model]],
    task_names: list[tuple[type[models.Model], str]],
) -> None:
    for model_cls, task_name in task_names:
        unregister_async_task(model_cls, task_name)
    with connection.schema_editor() as editor:
        for model_cls in reversed(model_classes):
            if model_cls._meta.db_table in connection.introspection.table_names():
                editor.delete_model(model_cls)
    for model_cls in model_classes:
        apps.all_models[model_cls._meta.app_label].pop(model_cls._meta.model_name, None)
    apps.clear_cache()


@pytest.fixture
def celery_eager():
    prev_eager = current_app.conf.task_always_eager
    prev_prop = current_app.conf.task_eager_propagates
    prev_broker = current_app.conf.broker_url
    current_app.conf.task_always_eager = True
    current_app.conf.task_eager_propagates = True
    current_app.conf.broker_url = "memory://"
    try:
        yield current_app
    finally:
        current_app.conf.task_always_eager = prev_eager
        current_app.conf.task_eager_propagates = prev_prop
        current_app.conf.broker_url = prev_broker


def _default_work_impl(
    instance: Any,
    events: dict[str, list[Any]],
    behavior: dict[str, Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    events["runs"].append((instance.pk, args, kwargs))
    callback = behavior.get("on_impl")
    if callable(callback):
        return callback(instance, *args, **kwargs)
    instance.async_work_on_progress(50, text="halfway")
    instance.output = f"done:{args}:{sorted(kwargs.items())}"
    instance.save(update_fields=["output"])
    return "ok"


def _run_named_hook(
    instance: Any,
    name: str,
    state: tuple[dict[str, list[Any]], dict[str, Any]],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    events, behavior = state
    events[f"{name}_runs"].append((instance.pk, args, kwargs))
    callback = behavior.get(f"on_{name}")
    return callback(instance, *args, **kwargs) if callable(callback) else f"{name}-ok"


def _classify_work_exception(_self: Any, exc: Exception) -> str:
    return (
        AsyncTaskStatus.TIMED_OUT
        if isinstance(exc, TimeoutError)
        else AsyncTaskStatus.FAILED
    )


def _strict_impl(_self: Any) -> str:
    return "strict-done"


def _heartbeat_impl(_self: Any) -> str:
    time.sleep(0.16)
    return "beat-done"


def _build_job_model(
    events: dict[str, list[Any]],
    behavior: dict[str, Any],
) -> type[models.Model]:
    state = (events, behavior)

    class AsyncTestJob(
        make_async_task_mixin("work"),
        make_async_task_mixin("strict", allow_restart=False),
        make_async_task_mixin("heartbeat", heartbeat_interval=0.04),
        make_async_task_mixin(
            "retryable",
            acks_late=True,
            max_retries=2,
            soft_time_limit=120,
            time_limit=180,
            retry_on=(ConnectionError,),
        ),
        make_async_task_mixin(
            "locked",
            advisory_lock_key=lambda obj: f"locked-job:{obj.lock_group}",
        ),
        models.Model,
    ):
        title = models.CharField(max_length=200, default="job")
        output = models.TextField(blank=True, default="")
        lock_group = models.CharField(max_length=64, default="default")

        class Meta:
            app_label = "django_ergo"

        def __str__(self) -> str:
            return self.title

        async_work_classify_exception = _classify_work_exception
        async_strict_run_async_impl = _strict_impl
        async_heartbeat_run_async_impl = _heartbeat_impl

        def async_work_run_async_impl(self, *args: Any, **kwargs: Any) -> Any:
            return _default_work_impl(self, events, behavior, args, kwargs)

        def async_work_on_complete(self) -> None:
            events["completed"].append(self.pk)

        def async_work_on_cancelled(self, reason: str) -> None:
            events["cancelled"].append((self.pk, reason))

        def async_work_on_reaped(self, reason: str) -> None:
            events["reaped"].append((self.pk, reason))

        def async_retryable_run_async_impl(self, *args: Any, **kwargs: Any) -> Any:
            return _run_named_hook(self, "retryable", state, args, kwargs)

        def async_locked_run_async_impl(self, *args: Any, **kwargs: Any) -> Any:
            return _run_named_hook(self, "locked", state, args, kwargs)

    return AsyncTestJob


@pytest.fixture
def job_models():
    """Create temporary test-only models backed by real Postgres tables."""
    events: dict[str, list[Any]] = {
        "runs": [],
        "completed": [],
        "cancelled": [],
        "reaped": [],
        "retryable_runs": [],
        "locked_runs": [],
    }
    behavior: dict[str, Any] = {
        "on_impl": None,
        "on_retryable": None,
        "on_locked": None,
    }
    job_cls = _build_job_model(events, behavior)
    models_list = [job_cls]
    _register_test_models(models_list)
    try:
        yield job_cls, events, behavior
    finally:
        _cleanup_test_models(
            models_list,
            [
                (job_cls, "work"),
                (job_cls, "strict"),
                (job_cls, "heartbeat"),
                (job_cls, "retryable"),
                (job_cls, "locked"),
            ],
        )


def test_task_name_option_validation_and_status_constants():
    assert AsyncTaskStatus.QUEUED == "queued"
    assert (
        frozenset({AsyncTaskStatus.QUEUED, AsyncTaskStatus.IN_PROGRESS})
        == ACTIVE_STATUSES
    )
    expected_terminal = frozenset(
        {
            AsyncTaskStatus.COMPLETED,
            AsyncTaskStatus.FAILED,
            AsyncTaskStatus.CANCELLED,
            AsyncTaskStatus.TIMED_OUT,
        }
    )
    assert expected_terminal == TERMINAL_STATUSES
    assert (
        frozenset({AsyncTaskStatus.PENDING, *expected_terminal}) == STARTABLE_STATUSES
    )

    for bad in ("", "123", "Upper", "_priv", "__dunder__", "a__b", "foo_", "foo-bar"):
        with pytest.raises(ValueError, match="Invalid async task_name"):
            make_async_task_mixin(bad)

    with pytest.raises(ValueError, match="heartbeat_interval"):
        make_async_task_mixin("valid", heartbeat_interval=-1.0)
    with pytest.raises(ValueError, match="max_retries"):
        make_async_task_mixin("valid", max_retries=-1)
    with pytest.raises(ValueError, match="soft_time_limit"):
        make_async_task_mixin("valid", soft_time_limit=0)
    with pytest.raises(ValueError, match="time_limit"):
        make_async_task_mixin("valid", time_limit=-5)
    with pytest.raises(ValueError, match="cannot exceed"):
        make_async_task_mixin("valid", soft_time_limit=300, time_limit=100)
    with pytest.raises(TypeError, match="exception classes"):
        make_async_task_mixin("valid", retry_on=("not-an-exc",))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="advisory_lock_key"):
        make_async_task_mixin("valid", advisory_lock_key="")

    # Deterministic 64-bit signed advisory lock hash
    lock_a = advisory_lock_id("sync:org-42")
    lock_b = advisory_lock_id("sync:org-42")
    lock_c = advisory_lock_id("sync:org-43")
    assert lock_a == lock_b
    assert lock_a != lock_c
    assert -(2**63) <= lock_a <= 2**63 - 1


@pytest.mark.django_db(transaction=True)
def test_eager_celery_happy_path_worker_hostname_and_args_forwarding(
    job_models, celery_eager
):
    job_cls, events, _ = job_models
    job = job_cls.objects.create(title="happy")

    assert job.async_work_get_task_path() == "django_ergo.asynctestjob:work"
    assert job_cls.async_work_get_task_path() == "django_ergo.asynctestjob:work"
    spec = job_cls.async_work_get_spec()
    assert isinstance(spec, AsyncTaskSpec)
    assert spec.task_name == "work"

    # Pass user kwargs including task_id to verify no collision with Celery request.id
    task_id = job.async_work_start(
        "pos1",
        "pos2",
        quality="4k",
        task_id="user-domain-id",
    )

    assert job.async_work_status == AsyncTaskStatus.COMPLETED
    assert job.async_work_task_id == task_id
    assert job.async_work_started_at is not None
    assert job.async_work_completed_at is not None
    assert job.async_work_heartbeat_at is not None
    assert job.async_work_worker_hostname == socket.gethostname()
    assert job.async_work_progress_pct == 100
    assert job.async_work_progress_text == "halfway"
    assert job.async_work_error is None
    assert job.async_work_traceback is None

    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.COMPLETED
    assert job.async_work_worker_hostname == socket.gethostname()
    assert job.output == (
        "done:('pos1', 'pos2'):[('quality', '4k'), ('task_id', 'user-domain-id')]"
    )
    assert events["runs"] == [
        (job.pk, ("pos1", "pos2"), {"quality": "4k", "task_id": "user-domain-id"})
    ]
    assert events["completed"] == [job.pk]


@pytest.mark.django_db(transaction=True)
def test_apply_options_and_custom_task_id_forwarding(job_models):
    job_cls, _, _ = job_models
    job = job_cls.objects.create(title="opts")
    captured: list[dict[str, Any]] = []

    task_id = job.async_work_start(
        "x",
        flag=True,
        apply_options={"queue": "video", "countdown": 15, "task_id": "custom-tid-1"},
        dispatcher=lambda **call: captured.append(call),
    )

    assert task_id == "custom-tid-1"
    assert job.async_work_status == AsyncTaskStatus.QUEUED
    assert len(captured) == 1
    assert captured[0] == {
        "app_label": "django_ergo",
        "model_name": "asynctestjob",
        "pk": job.pk,
        "task_name": "work",
        "args": ("x",),
        "kwargs": {"flag": True},
        "task_id": "custom-tid-1",
        "apply_options": {"queue": "video", "countdown": 15},
    }


@pytest.mark.django_db(transaction=True)
def test_transaction_on_commit_safety_commit_and_rollback(job_models):
    job_cls, _, _ = job_models
    job = job_cls.objects.create(title="txn")
    captured: list[dict[str, Any]] = []

    # Rollback must NOT dispatch and must roll back DB QUEUED status & task_id
    def _start_and_rollback() -> None:
        with transaction.atomic():
            job.async_work_start(dispatcher=lambda **call: captured.append(call))
            assert captured == []
            msg = "abort-txn"
            raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="abort-txn"):
        _start_and_rollback()

    assert captured == []
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.PENDING
    assert job.async_work_task_id is None

    # Commit dispatches only after outer atomic exits; pre-generated UUID task_id
    # is persisted inside the DB transaction BEFORE on_commit(apply_async) runs.
    with transaction.atomic():
        task_id = job.async_work_start(dispatcher=lambda **call: captured.append(call))
        assert captured == []
        parsed_uuid = uuid.UUID(task_id)
        assert str(parsed_uuid) == task_id
        in_tx_row = job_cls.objects.get(pk=job.pk)
        assert in_tx_row.async_work_status == AsyncTaskStatus.QUEUED
        assert in_tx_row.async_work_task_id == task_id

    assert len(captured) == 1
    assert captured[0]["task_id"] == task_id


@pytest.mark.django_db(transaction=True)
def test_broker_failure_in_on_commit_and_direct_dispatch_marks_failed(
    job_models, caplog
):
    job_cls, _, _ = job_models

    # 1. Broker failure inside transaction.on_commit (outer transaction committed)
    job_on_commit = job_cls.objects.create(title="broker-fail-on-commit")
    post_commit_ran: list[str] = []

    def _broken_broker(**_: Any) -> None:
        msg = "Redis connection refused\x00"
        raise ConnectionError(msg)

    with (
        caplog.at_level(logging.ERROR, logger="django_ergo.async_tasks.mixin"),
        transaction.atomic(),
    ):
        task_id = job_on_commit.async_work_start(
            use_on_commit=True,
            dispatcher=_broken_broker,
        )
        transaction.on_commit(lambda: post_commit_ran.append("after"))
        assert job_on_commit.async_work_status == AsyncTaskStatus.QUEUED

    assert post_commit_ran == ["after"]
    assert job_on_commit.async_work_status == AsyncTaskStatus.FAILED
    job_on_commit.refresh_from_db()
    assert job_on_commit.async_work_status == AsyncTaskStatus.FAILED
    assert job_on_commit.async_work_task_id == task_id
    assert job_on_commit.async_work_error == "Redis connection refused"
    assert "ConnectionError" in (job_on_commit.async_work_traceback or "")
    assert job_on_commit.async_work_completed_at is not None
    assert any("Failed to dispatch async task" in rec.message for rec in caplog.records)

    # 2. Broker failure when use_on_commit=False
    caplog.clear()
    job_direct = job_cls.objects.create(title="broker-fail-direct")
    with caplog.at_level(logging.ERROR, logger="django_ergo.async_tasks.mixin"):
        job_direct.async_work_start(
            use_on_commit=False,
            dispatcher=_broken_broker,
        )

    assert job_direct.async_work_status == AsyncTaskStatus.FAILED
    job_direct.refresh_from_db()
    assert job_direct.async_work_status == AsyncTaskStatus.FAILED
    assert job_direct.async_work_error == "Redis connection refused"
    assert "ConnectionError" in (job_direct.async_work_traceback or "")
    assert job_direct.async_work_completed_at is not None
    assert any("Failed to dispatch async task" in rec.message for rec in caplog.records)

    # 3. Broker failure from real Celery apply_async path
    caplog.clear()
    job_celery = job_cls.objects.create(title="broker-fail-celery")
    with (
        caplog.at_level(logging.ERROR, logger="django_ergo.async_tasks.mixin"),
        patch.object(
            tasks_module.run_model_async_task,
            "apply_async",
            side_effect=OSError("AMQP broker unreachable"),
        ),
    ):
        job_celery.async_work_start()

    job_celery.refresh_from_db()
    assert job_celery.async_work_status == AsyncTaskStatus.FAILED
    assert job_celery.async_work_error == "AMQP broker unreachable"
    assert job_celery.async_work_completed_at is not None
    assert "OSError" in (job_celery.async_work_traceback or "")


@pytest.mark.django_db(transaction=True)
def test_atomic_single_flight_cas_guard_and_allow_restart(job_models, celery_eager):
    job_cls, _, _ = job_models
    unsaved = job_cls(title="unsaved")
    with pytest.raises(AsyncTaskInvalidStateError):
        unsaved.async_work_start(dispatcher=lambda **_: None)

    job = job_cls.objects.create(title="dup")

    # Start transitions PENDING -> QUEUED; duplicate start raises without double-enqueuing
    enqueued: list[str] = []
    first_id = job.async_work_start(
        dispatcher=lambda **call: enqueued.append(call["task_id"])
    )
    assert job.async_work_status == AsyncTaskStatus.QUEUED
    assert enqueued == [first_id]

    with pytest.raises(AlreadyRunningError):
        job.async_work_start(dispatcher=lambda **call: enqueued.append(call["task_id"]))
    assert AlreadyRunningError is AsyncTaskAlreadyRunningError
    assert enqueued == [first_id]

    # IN_PROGRESS also blocks duplicate start without resetting fields
    job_cls.objects.filter(pk=job.pk).update(
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_progress_pct=55,
    )
    with pytest.raises(AsyncTaskAlreadyRunningError):
        job.async_work_start(dispatcher=lambda **call: enqueued.append(call["task_id"]))
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.IN_PROGRESS
    assert job.async_work_progress_pct == 55
    assert enqueued == [first_id]

    # force=True overrides active guard and assigns a fresh task_id in QUEUED state
    second_id = job.async_work_start(force=True, dispatcher=lambda **_: None)
    assert second_id != first_id
    assert job.async_work_status == AsyncTaskStatus.QUEUED
    assert job.async_work_task_id == second_id

    # reset() clears all fields back to PENDING; stale worker message cannot claim PENDING
    job.async_work_reset()
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.PENDING
    assert job.async_work_task_id is None
    assert job.async_work_worker_hostname == ""
    assert job.async_work_progress_pct == 0
    assert job_cls.async_work_mark_in_progress(job.pk, continuation=False) is False

    # allow_restart=True (work): can start again after terminal states
    for terminal_status in TERMINAL_STATUSES:
        job_cls.objects.filter(pk=job.pk).update(async_work_status=terminal_status)
        job.async_work_start(dispatcher=lambda **_: None)
        assert job.async_work_status == AsyncTaskStatus.QUEUED

    # allow_restart=False (strict): blocks restart after COMPLETED unless force/reset
    job.async_strict_start()
    assert job.async_strict_status == AsyncTaskStatus.COMPLETED
    with pytest.raises(AsyncTaskInvalidStateError):
        job.async_strict_start()
    job.async_strict_start(force=True)
    assert job.async_strict_status == AsyncTaskStatus.COMPLETED
    job.async_strict_reset()
    job.async_strict_start()
    assert job.async_strict_status == AsyncTaskStatus.COMPLETED


@pytest.mark.django_db(transaction=True)
def test_atomic_cas_guard_concurrent_postgres_double_start(job_models):
    job_cls, _, _ = job_models
    race_job = job_cls.objects.create(title="race")
    barrier = threading.Barrier(4)
    race_enqueued: list[str] = []
    race_lock = threading.Lock()

    def _try_start(_: int) -> str:
        try:
            barrier.wait(timeout=5)
            obj = job_cls.objects.get(pk=race_job.pk)
            tid = obj.async_work_start(
                dispatcher=lambda **call: _append_safe(
                    race_lock, race_enqueued, call["task_id"]
                )
            )
            return f"started:{tid}"
        except AsyncTaskAlreadyRunningError:
            return "rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(_try_start, range(4)))

    assert sum(1 for o in outcomes if o.startswith("started:")) == 1
    assert outcomes.count("rejected") == 3
    assert len(race_enqueued) == 1


def _append_safe(lock: threading.Lock, items: list[str], value: str) -> None:
    with lock:
        items.append(value)


@pytest.mark.django_db(transaction=True)
def test_continuation_safe_mark_in_progress_and_multi_batch_eager(
    job_models, celery_eager
):
    job_cls, events, behavior = job_models

    # 1. Direct _mark_in_progress(continuation=True) preserves started_at & progress_pct
    job = job_cls.objects.create(title="direct-cont")
    job.async_work_start(dispatcher=lambda **_: None)
    assert job_cls.async_work_mark_in_progress(
        job.pk,
        continuation=False,
        task_id="batch-tid-1",
        worker_hostname="pod-alpha",
    )
    job.refresh_from_db()
    original_started_at = job.async_work_started_at
    assert original_started_at is not None
    assert job.async_work_worker_hostname == "pod-alpha"

    job.async_work_on_progress(42, text="batch 1 complete")
    time.sleep(0.02)
    assert job_cls.async_work_mark_in_progress(
        job.pk,
        continuation=True,
        task_id="batch-tid-2",
        worker_hostname="pod-beta",
    )
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.IN_PROGRESS
    assert job.async_work_started_at == original_started_at
    assert job.async_work_progress_pct == 42
    assert job.async_work_progress_text == "batch 1 complete"
    assert job.async_work_worker_hostname == "pod-beta"
    assert job.async_work_task_id == "batch-tid-2"
    assert job.async_work_heartbeat_at is not None
    assert job.async_work_heartbeat_at >= original_started_at

    # 2. Multi-batch AsyncTaskContinuation(args=..., kwargs=..., countdown=...) in Celery eager mode
    batch_job = job_cls.objects.create(title="multi-batch")
    observed_batches: list[tuple[int, Any, int]] = []

    def _batched_impl(instance: Any, batch_idx: int = 0, step: str = "init") -> Any:
        observed_batches.append(
            (
                batch_idx,
                instance.async_work_started_at,
                instance.async_work_progress_pct,
            )
        )
        if batch_idx == 0:
            instance.async_work_on_progress(33, text="batch 0 done")
            time.sleep(0.02)
            return AsyncTaskContinuation(
                args=(1,),
                kwargs={"step": "middle"},
                countdown=0,
            )
        if batch_idx == 1:
            instance.async_work_on_progress(66, text="batch 1 done")
            time.sleep(0.02)
            return AsyncTaskContinuation(
                args=(2,),
                kwargs={"step": "final"},
                countdown=0,
            )
        instance.output = f"finished:{step}"
        instance.save(update_fields=["output"])
        return "all-batches-done"

    behavior["on_impl"] = _batched_impl
    batch_job.async_work_start(0)
    batch_job.refresh_from_db()

    assert batch_job.async_work_status == AsyncTaskStatus.COMPLETED
    assert batch_job.output == "finished:final"
    assert events["completed"] == [batch_job.pk]
    b0_started = observed_batches[0][1]
    assert b0_started is not None
    assert observed_batches == [
        (0, b0_started, 0),
        (1, b0_started, 33),
        (2, b0_started, 66),
    ]
    assert batch_job.async_work_started_at == b0_started
    assert batch_job.async_work_progress_pct == 100


@pytest.mark.django_db(transaction=True)
def test_continuation_dispatch_failure_custom_handoff_and_cancel_skip(
    job_models, celery_eager, caplog
):
    job_cls, _, behavior = job_models

    # 1. Self-continuation dispatch failure marks FAILED with error/traceback
    fail_cont_job = job_cls.objects.create(title="cont-dispatch-fail")

    def _broken_cont_dispatcher(**_: Any) -> None:
        msg = "Continuation broker down"
        raise ConnectionError(msg)

    def _cont_fail_impl(instance: Any) -> AsyncTaskContinuation:
        instance.async_work_on_progress(50, text="ready for batch 2")
        return AsyncTaskContinuation(
            args=(2,),
            kwargs={"phase": "two"},
            countdown=5,
            dispatcher=_broken_cont_dispatcher,
        )

    behavior["on_impl"] = _cont_fail_impl
    with caplog.at_level(logging.ERROR, logger="django_ergo.async_tasks.mixin"):
        fail_cont_job.async_work_start()

    fail_cont_job.refresh_from_db()
    assert fail_cont_job.async_work_status == AsyncTaskStatus.FAILED
    assert fail_cont_job.async_work_error == "Continuation broker down"
    assert "ConnectionError" in (fail_cont_job.async_work_traceback or "")
    assert fail_cont_job.async_work_completed_at is not None

    # 2. Custom AsyncTaskContinuation(dispatch=...) works & marks FAILED on dispatch error
    custom_job = job_cls.objects.create(title="custom-cont")
    followups: list[int] = []
    behavior["on_impl"] = lambda inst: (
        inst.async_work_on_progress(40, text="handed off"),
        AsyncTaskContinuation(dispatch=lambda: followups.append(inst.pk)),
    )[1]
    custom_job.async_work_start()
    assert followups == [custom_job.pk]
    custom_job.refresh_from_db()
    assert custom_job.async_work_status == AsyncTaskStatus.IN_PROGRESS
    assert custom_job.async_work_progress_pct == 40

    # Direct continue() helper enqueues continuation with countdown
    captured_cont: list[dict[str, Any]] = []
    cont_tid = custom_job.async_work_continue(
        "next-arg",
        countdown=12,
        dispatcher=lambda **call: captured_cont.append(call),
    )
    assert captured_cont[0]["task_id"] == cont_tid
    assert captured_cont[0]["continuation"] is True
    assert captured_cont[0]["apply_options"] == {"countdown": 12}

    custom_fail = job_cls.objects.create(title="custom-cont-fail")
    behavior["on_impl"] = lambda _inst: AsyncTaskContinuation(
        dispatch=lambda: (_ for _ in ()).throw(ConnectionError("custom dispatch fail"))
    )
    custom_fail.async_work_start()
    custom_fail.refresh_from_db()
    assert custom_fail.async_work_status == AsyncTaskStatus.FAILED
    assert custom_fail.async_work_error == "custom dispatch fail"

    # 3. Cancelled before returning continuation skips dispatch
    cancelled_cont = job_cls.objects.create(title="continue-cancelled")
    skipped: list[int] = []

    def _cancelled_continue(instance: Any) -> AsyncTaskContinuation:
        instance.async_work_cancel(revoker=lambda *_, **__: None)
        return AsyncTaskContinuation(dispatch=lambda: skipped.append(instance.pk))

    behavior["on_impl"] = _cancelled_continue
    cancelled_cont.async_work_start()
    assert skipped == []
    cancelled_cont.refresh_from_db()
    assert cancelled_cont.async_work_status == AsyncTaskStatus.CANCELLED


@pytest.mark.django_db(transaction=True)
def test_per_mixin_celery_options_acks_late_and_time_limits(job_models):
    job_cls, _, _ = job_models
    spec = job_cls.async_retryable_get_spec()
    assert spec.acks_late is True
    assert spec.max_retries == 2
    assert spec.soft_time_limit == 120
    assert spec.time_limit == 180
    assert spec.retry_on == (ConnectionError,)
    assert run_model_async_task.acks_late is False
    assert run_model_async_task_acks_late.acks_late is True

    job_opts = job_cls.objects.create(title="celery-opts")
    with patch.object(
        tasks_module.run_model_async_task_acks_late,
        "apply_async",
        return_value=MagicMock(),
    ) as mock_apply:
        tid = job_opts.async_retryable_start("a", key="v")
    mock_apply.assert_called_once()
    call_kwargs = mock_apply.call_args.kwargs
    assert call_kwargs["task_id"] == tid
    assert call_kwargs["soft_time_limit"] == 120
    assert call_kwargs["time_limit"] == 180


@pytest.mark.django_db(transaction=True)
def test_per_mixin_retry_on_recovers_and_preserves_state(job_models, celery_eager):
    job_cls, _, behavior = job_models

    job_recover = job_cls.objects.create(title="retry-recovers")
    attempts: list[tuple[Any, int]] = []

    def _flaky_then_ok(instance: Any) -> str:
        attempts.append(
            (instance.async_retryable_started_at, instance.async_retryable_progress_pct)
        )
        if len(attempts) == 1:
            instance.async_retryable_on_progress(35, text="attempt 1")
            msg = "transient network hiccup"
            raise ConnectionError(msg)
        if len(attempts) == 2:
            instance.async_retryable_on_progress(70, text="attempt 2")
            msg = "second hiccup"
            raise ConnectionError(msg)
        return "recovered"

    behavior["on_retryable"] = _flaky_then_ok
    job_recover.async_retryable_start()
    job_recover.refresh_from_db()

    assert job_recover.async_retryable_status == AsyncTaskStatus.COMPLETED
    assert job_recover.async_retryable_progress_pct == 100
    first_started = attempts[0][0]
    assert first_started is not None
    assert attempts == [(first_started, 0), (first_started, 35), (first_started, 70)]
    assert job_recover.async_retryable_started_at == first_started


@pytest.mark.django_db(transaction=True)
def test_per_mixin_retry_exhausted_and_non_matching_exception(job_models, celery_eager):
    job_cls, _, behavior = job_models

    job_exhausted = job_cls.objects.create(title="retry-exhausted")
    exhausted_count = 0

    def _always_conn_err(instance: Any) -> None:
        nonlocal exhausted_count
        exhausted_count += 1
        msg = "still down"
        raise ConnectionError(msg)

    behavior["on_retryable"] = _always_conn_err
    with pytest.raises(ConnectionError, match="still down"):
        job_exhausted.async_retryable_start()

    job_exhausted.refresh_from_db()
    assert exhausted_count == 3  # 1 initial + 2 retries
    assert job_exhausted.async_retryable_status == AsyncTaskStatus.FAILED
    assert job_exhausted.async_retryable_error == "still down"
    assert job_exhausted.async_retryable_completed_at is not None

    job_non_retry = job_cls.objects.create(title="non-retryable-exc")
    non_retry_count = 0

    def _value_error(instance: Any) -> None:
        nonlocal non_retry_count
        non_retry_count += 1
        msg = "bad input"
        raise ValueError(msg)

    behavior["on_retryable"] = _value_error
    with pytest.raises(ValueError, match="bad input"):
        job_non_retry.async_retryable_start()

    job_non_retry.refresh_from_db()
    assert non_retry_count == 1
    assert job_non_retry.async_retryable_status == AsyncTaskStatus.FAILED
    assert job_non_retry.async_retryable_error == "bad input"


@pytest.mark.django_db(transaction=True)
def test_postgres_advisory_lock_contention_and_release_plus_non_pg_fallback(
    job_models, celery_eager
):
    job_cls, events, behavior = job_models
    job = job_cls.objects.create(title="pg-lock", lock_group="org-99")
    lock_id = advisory_lock_id("locked-job:org-99")

    # Open a second PostgreSQL session to hold the advisory lock externally
    db_params = connection.get_connection_params()
    conn2 = psycopg.connect(**db_params)
    conn2.autocommit = True
    try:
        with conn2.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", [lock_id])
            assert cur.fetchone()[0] is True

        # While lock is held by another session, task skips safely without corrupting state
        job.async_locked_start()
        job.refresh_from_db()
        assert events["locked_runs"] == []
        assert job.async_locked_status == AsyncTaskStatus.QUEUED

        # Release external lock -> task now acquires, executes, and releases in finally
        with conn2.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", [lock_id])
            assert cur.fetchone()[0] is True

        run_model_async_task("django_ergo", "asynctestjob", job.pk, "locked")
        job.refresh_from_db()
        assert job.async_locked_status == AsyncTaskStatus.COMPLETED
        assert len(events["locked_runs"]) == 1

        # Verify lock was released in finally (conn2 can immediately re-acquire)
        with conn2.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", [lock_id])
            assert cur.fetchone()[0] is True
            cur.execute("SELECT pg_advisory_unlock(%s)", [lock_id])

        # Verify lock is also released in finally when run_async_impl raises
        def _boom(instance: Any) -> None:
            msg = "boom inside lock"
            raise RuntimeError(msg)

        behavior["on_locked"] = _boom
        with pytest.raises(RuntimeError, match="boom inside lock"):
            job.async_locked_start()
        job.refresh_from_db()
        assert job.async_locked_status == AsyncTaskStatus.FAILED

        with conn2.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", [lock_id])
            assert cur.fetchone()[0] is True
            cur.execute("SELECT pg_advisory_unlock(%s)", [lock_id])
    finally:
        conn2.close()

    # Non-PostgreSQL fallback uses thread-safe in-process lock set
    with patch.object(connection, "vendor", "sqlite"):
        fallback_id = advisory_lock_id("sqlite-fallback-test")
        assert mixin_module._acquire_advisory_lock(fallback_id) is True
        assert mixin_module._acquire_advisory_lock(fallback_id) is False
        mixin_module._release_advisory_lock(fallback_id)
        assert mixin_module._acquire_advisory_lock(fallback_id) is True
        mixin_module._release_advisory_lock(fallback_id)


@pytest.mark.django_db(transaction=True)
def test_cancel_queued_and_in_progress_with_celery_revoke(job_models, celery_eager):
    job_cls, events, behavior = job_models

    # 1. Cancel QUEUED calls current_app.control.revoke and prevents worker claim
    job = job_cls.objects.create(title="cancel-queued")
    task_id = job.async_work_start(dispatcher=lambda **_: None)
    assert job.async_work_status == AsyncTaskStatus.QUEUED

    with patch.object(current_app.control, "revoke") as mock_revoke:
        cancelled = job.async_work_cancel(
            reason="Cancelled before worker\x00",
            terminate=True,
            signal="SIGTERM",
        )

    assert cancelled is True
    assert job.async_work_status == AsyncTaskStatus.CANCELLED
    assert job.async_work_error == "Cancelled before worker"
    assert job.async_work_completed_at is not None
    mock_revoke.assert_called_once_with(task_id, terminate=True, signal="SIGTERM")
    assert events["cancelled"] == [(job.pk, "Cancelled before worker")]

    # Late worker delivery must see 0 claimed rows and NOT execute impl
    result = run_model_async_task("django_ergo", "asynctestjob", job.pk, "work")
    assert result is None
    assert events["runs"] == []
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.CANCELLED

    # 2. Cancel IN_PROGRESS cooperatively without clobbering on late return
    job2 = job_cls.objects.create(title="cancel-in-progress")
    revoked: list[str] = []
    observed_cancel_flag: list[bool] = []

    def _impl(instance: Any) -> str:
        assert instance.async_work_is_cancelled() is False
        assert instance.async_work_is_cancel_requested() is False
        ok = instance.async_work_cancel(
            reason="Stop now",
            revoker=lambda tid, **_: revoked.append(tid),
        )
        assert ok is True
        assert instance.async_work_is_cancel_requested() is True
        observed_cancel_flag.append(instance.async_work_is_cancelled())
        return "late-return"

    behavior["on_impl"] = _impl
    tid2 = job2.async_work_start()

    assert observed_cancel_flag == [True]
    assert revoked == [tid2]
    assert events["completed"] == []
    job2.refresh_from_db()
    assert job2.async_work_status == AsyncTaskStatus.CANCELLED
    assert job2.async_work_error == "Stop now"

    # Cancelling an already terminal task is a safe no-op returning False
    assert job2.async_work_cancel(revoker=lambda tid, **_: revoked.append(tid)) is False
    assert len(revoked) == 1


@pytest.mark.django_db(transaction=True)
def test_cancel_completed_is_noop_and_revoker_error_is_swallowed(
    job_models, celery_eager
):
    job_cls, events, _ = job_models
    job = job_cls.objects.create(title="completed-noop")
    job.async_work_start()
    assert job.async_work_status == AsyncTaskStatus.COMPLETED

    revoker = MagicMock()
    assert job.async_work_cancel(revoker=revoker) is False
    revoker.assert_not_called()
    assert events["cancelled"] == []
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.COMPLETED

    # Revoker broker error must NOT fail DB cancellation
    job2 = job_cls.objects.create(title="revoker-err")
    job2.async_work_start(dispatcher=lambda **_: None)

    def _boom(tid: str, **_: Any) -> None:
        msg = "broker unreachable"
        raise ConnectionError(msg)

    assert job2.async_work_cancel(reason="Cancel anyway", revoker=_boom) is True
    job2.refresh_from_db()
    assert job2.async_work_status == AsyncTaskStatus.CANCELLED


@pytest.mark.django_db(transaction=True)
def test_failure_nul_stripping_and_classify_exception(job_models, celery_eager):
    job_cls, _, behavior = job_models
    job = job_cls.objects.create(title="fail-nul")

    def _raise_nul(instance: Any) -> None:
        msg = "bad\x00byte\x00error"
        raise ValueError(msg)

    behavior["on_impl"] = _raise_nul
    with pytest.raises(ValueError, match="bad"):
        job.async_work_start()

    assert job.async_work_status == AsyncTaskStatus.FAILED
    assert job.async_work_error == "badbyteerror"
    assert "\x00" not in (job.async_work_error or "")
    assert "\x00" not in (job.async_work_traceback or "")
    assert "ValueError" in (job.async_work_traceback or "")
    assert job.async_work_completed_at is not None

    # Custom classify_exception maps TimeoutError -> TIMED_OUT
    job2 = job_cls.objects.create(title="timeout-exc")

    def _raise_timeout(instance: Any) -> None:
        msg = "upstream timed out"
        raise TimeoutError(msg)

    behavior["on_impl"] = _raise_timeout
    with pytest.raises(TimeoutError):
        job2.async_work_start()

    job2.refresh_from_db()
    assert job2.async_work_status == AsyncTaskStatus.TIMED_OUT
    assert job2.async_work_error == "upstream timed out"


@pytest.mark.django_db(transaction=True)
def test_progress_clamping_heartbeat_thread_and_eta_edges(job_models, celery_eager):
    job_cls, _, _ = job_models
    job = job_cls.objects.create(title="progress")

    # Clamping & progress_text + heartbeat_at + worker_hostname
    assert job.async_work_on_progress(-25, text="init\x00") == 0
    assert job.async_work_progress_pct == 0
    assert job.async_work_progress_text == "init"
    assert job.async_work_heartbeat_at is not None
    assert job.async_work_worker_hostname == socket.gethostname()

    assert job.async_work_on_progress(250) == 100
    assert job.async_work_progress_pct == 100
    assert job.async_work_progress_text == "init"

    # ETA edge cases
    job.async_work_status = AsyncTaskStatus.PENDING
    assert job.async_work_get_eta_remaining() is None
    assert job.async_work_get_eta_datetime() is None

    job.async_work_status = AsyncTaskStatus.QUEUED
    assert job.async_work_get_eta_remaining() is None

    job.async_work_status = AsyncTaskStatus.IN_PROGRESS
    job.async_work_started_at = None
    job.async_work_progress_pct = 50
    assert job.async_work_get_eta_remaining() is None

    job.async_work_started_at = timezone.now() - timedelta(seconds=10)
    job.async_work_progress_pct = 0
    assert job.async_work_get_eta_remaining() is None

    job.async_work_progress_pct = 100
    assert job.async_work_get_eta_remaining() == 0.0
    assert job.async_work_get_eta_datetime() is not None

    job.async_work_started_at = timezone.now() + timedelta(seconds=30)
    job.async_work_progress_pct = 50
    assert job.async_work_get_eta_remaining() == 0.0

    job.async_work_started_at = timezone.now() - timedelta(seconds=10)
    job.async_work_progress_pct = 25
    remaining = job.async_work_get_eta_remaining()
    assert remaining is not None
    assert 28.0 <= remaining <= 35.0
    eta_dt = job.async_work_get_eta_datetime()
    assert eta_dt is not None
    assert eta_dt > timezone.now()

    # Background heartbeat thread bumps heartbeat_at and preserves worker_hostname
    hb_job = job_cls.objects.create(title="hb-thread")
    hb_job.async_heartbeat_start()
    hb_job.refresh_from_db()
    assert hb_job.async_heartbeat_status == AsyncTaskStatus.COMPLETED
    assert hb_job.async_heartbeat_started_at is not None
    assert hb_job.async_heartbeat_heartbeat_at is not None
    assert hb_job.async_heartbeat_heartbeat_at >= hb_job.async_heartbeat_started_at
    assert hb_job.async_heartbeat_worker_hostname == socket.gethostname()


@pytest.mark.django_db(transaction=True)
def test_lease_aware_reaper_worker_hostname_and_queued_stale_recovery(
    job_models, celery_eager
):
    job_cls, events, _ = job_models
    now = timezone.now()
    stale_time = now - timedelta(minutes=10)
    fresh_time = now - timedelta(minutes=1)

    # Pod A expired + Pod A healthy; Pod B expired + Pod B healthy (rolling deploy!)
    pod_a_expired = job_cls.objects.create(
        title="pod-a-expired",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=stale_time,
        async_work_heartbeat_at=stale_time,
        async_work_worker_hostname="pod-a",
    )
    pod_a_fresh = job_cls.objects.create(
        title="pod-a-fresh",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=stale_time,
        async_work_heartbeat_at=fresh_time,
        async_work_worker_hostname="pod-a",
    )
    pod_b_expired = job_cls.objects.create(
        title="pod-b-expired",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=stale_time,
        async_work_heartbeat_at=stale_time,
        async_work_worker_hostname="pod-b",
    )
    pod_b_fresh = job_cls.objects.create(
        title="pod-b-fresh",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=stale_time,
        async_work_heartbeat_at=fresh_time,
        async_work_worker_hostname="pod-b",
    )
    stale_null_hb = job_cls.objects.create(
        title="stale-null-hb",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=stale_time,
        async_work_heartbeat_at=None,
        async_work_worker_hostname="pod-c",
    )
    stuck_queued = job_cls.objects.create(
        title="stuck-queued",
        async_work_status=AsyncTaskStatus.QUEUED,
        async_work_heartbeat_at=now - timedelta(minutes=20),
    )
    fresh_queued = job_cls.objects.create(
        title="fresh-queued",
        async_work_status=AsyncTaskStatus.QUEUED,
        async_work_heartbeat_at=fresh_time,
    )
    completed = job_cls.objects.create(
        title="done",
        async_work_status=AsyncTaskStatus.COMPLETED,
        async_work_started_at=stale_time,
        async_work_heartbeat_at=stale_time,
    )

    assert (job_cls, "work") in get_registered_async_tasks()

    # 1. Restarting pod-a reaps ONLY its own expired row (never touches pod-a fresh or pod-b!)
    reaped_pod_a = reap_stale_tasks(
        job_cls,
        "work",
        stale_after=timedelta(minutes=5),
        now=now,
        worker_hostname="pod-a",
    )
    assert reaped_pod_a == [pod_a_expired.pk]

    for untouched in (pod_a_fresh, pod_b_expired, pod_b_fresh, stale_null_hb):
        untouched.refresh_from_db()
        assert untouched.async_work_status == AsyncTaskStatus.IN_PROGRESS

    # 2. Global lease-aware reap with queued_stale_after recovers expired IN_PROGRESS + stuck QUEUED
    #    while NEVER nuking healthy IN_PROGRESS rows on pod-a / pod-b or fresh QUEUED rows!
    reaped_global = reap_stale_tasks(
        job_cls,
        "work",
        stale_after=timedelta(minutes=5),
        now=now,
        queued_stale_after=timedelta(minutes=15),
    )
    assert set(reaped_global) == {pod_b_expired.pk, stale_null_hb.pk, stuck_queued.pk}

    for row in (pod_a_expired, pod_b_expired, stale_null_hb):
        row.refresh_from_db()
        assert row.async_work_status == AsyncTaskStatus.TIMED_OUT
        assert row.async_work_completed_at == now
        assert "stale heartbeat" in (row.async_work_error or "")

    stuck_queued.refresh_from_db()
    assert stuck_queued.async_work_status == AsyncTaskStatus.TIMED_OUT
    assert "queued" in (stuck_queued.async_work_error or "")

    for healthy in (pod_a_fresh, pod_b_fresh):
        healthy.refresh_from_db()
        assert healthy.async_work_status == AsyncTaskStatus.IN_PROGRESS

    fresh_queued.refresh_from_db()
    assert fresh_queued.async_work_status == AsyncTaskStatus.QUEUED
    completed.refresh_from_db()
    assert completed.async_work_status == AsyncTaskStatus.COMPLETED

    assert {pk for pk, _ in events["reaped"]} == {
        pod_a_expired.pk,
        pod_b_expired.pk,
        stale_null_hb.pk,
        stuck_queued.pk,
    }

    # 3. reap_all_stale_tasks and periodic Celery task forward worker_hostname & queued_stale_after
    stale_all = job_cls.objects.create(
        title="stale-all",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=stale_time,
        async_work_heartbeat_at=stale_time,
        async_work_worker_hostname="pod-z",
    )
    all_res = reap_all_stale_tasks(
        stale_after=timedelta(minutes=5),
        now=now,
        worker_hostname="pod-z",
    )
    assert all_res["django_ergo.asynctestjob:work"] == [stale_all.pk]

    stuck_celery_q = job_cls.objects.create(
        title="stuck-celery-queued",
        async_work_status=AsyncTaskStatus.QUEUED,
        async_work_heartbeat_at=timezone.now() - timedelta(minutes=20),
    )
    celery_res = reap_stale_async_tasks.apply(
        kwargs={"stale_after_seconds": 300.0, "queued_stale_after_seconds": 600.0}
    )
    assert celery_res.get()["django_ergo.asynctestjob:work"] == [stuck_celery_q.pk]


@pytest.mark.django_db(transaction=True)
def test_run_model_async_task_validates_target_model():
    user_model = get_user_model()
    meta = user_model._meta
    with pytest.raises(AsyncTaskError, match="does not define callable"):
        run_model_async_task(meta.app_label, meta.model_name, 1, "work")


def _make_admin_and_request(job_cls: type[models.Model]) -> tuple[Any, Any]:
    work_admin_mixin = make_async_task_admin_mixin("work")
    strict_admin_mixin = make_async_task_admin_mixin("strict")
    assert issubclass(work_admin_mixin, AsyncTaskAdminMixin)

    class DualJobAdmin(work_admin_mixin, strict_admin_mixin, admin.ModelAdmin):
        pass

    model_admin = DualJobAdmin(job_cls, admin.AdminSite())
    request = RequestFactory().get("/admin/")
    request.user = MagicMock(is_active=True, is_superuser=True)
    request.session = {}
    request._messages = FallbackStorage(request)
    return model_admin, request


@pytest.mark.django_db(transaction=True)
def test_admin_mixin_queued_badge_worker_heartbeat_and_readonly(job_models):
    job_cls, _, _ = job_models
    model_admin, request = _make_admin_and_request(job_cls)

    readonly = model_admin.get_async_work_readonly_fields()
    assert len(readonly) == 10
    assert "async_work_worker_hostname" in readonly
    assert "async_work_heartbeat_at" in readonly

    auto_readonly = model_admin.get_readonly_fields(request)
    for f in (*readonly, *model_admin.get_async_strict_readonly_fields()):
        assert f in auto_readonly

    title, opts = model_admin.get_async_work_fieldset()
    assert title == "Work Async Task"
    assert opts["fields"] == readonly
    assert opts["classes"] == ("collapse",)

    now = timezone.now()
    queued_job = job_cls.objects.create(
        title="admin-queued",
        async_work_status=AsyncTaskStatus.QUEUED,
        async_work_heartbeat_at=now,
    )
    queued_badge = model_admin.async_work_status_badge(queued_job)
    assert "Queued" in queued_badge
    assert "#0891b2" in queued_badge
    assert model_admin.async_work_worker_hostname_display(queued_job) == "—"
    assert model_admin.async_work_heartbeat_display(queued_job) != "—"

    healthy_job = job_cls.objects.create(
        title="admin-healthy",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=now - timedelta(seconds=75),
        async_work_heartbeat_at=now,
        async_work_worker_hostname="celery@worker-1",
        async_work_task_id="11111111-2222-3333-4444-555555555555",
        async_work_progress_pct=50,
        async_work_progress_text="encoding",
    )
    assert "#2563eb" in model_admin.async_work_status_badge(healthy_job)
    assert (
        model_admin.async_work_worker_hostname_display(healthy_job) == "celery@worker-1"
    )
    assert (
        model_admin.async_work_task_id_display(healthy_job)
        == "11111111-2222-3333-4444-555555555555"
    )
    assert model_admin.async_work_duration_display(healthy_job).startswith("1m ")
    assert model_admin.async_work_error_preview(healthy_job) == "—"

    failed_job = job_cls.objects.create(
        title="admin-failed",
        async_work_status=AsyncTaskStatus.FAILED,
        async_work_error="X" * 200,
    )
    preview = model_admin.async_work_error_preview(failed_job)
    assert len(preview) == 120
    assert preview.endswith("…")

    tb_only_job = job_cls.objects.create(
        title="admin-tb-only",
        async_work_status=AsyncTaskStatus.FAILED,
        async_work_error=None,
        async_work_traceback="Traceback...\nRuntimeError: boom",
    )
    assert model_admin.async_work_error_preview(tb_only_job) == "RuntimeError: boom"

    progress = model_admin.async_work_progress_display(healthy_job)
    assert "50%" in progress
    assert "encoding" in progress
    assert "ETA ~" in progress


@pytest.mark.django_db(transaction=True)
def test_admin_mixin_safe_actions_start_cancel_reset_and_reap(job_models, celery_eager):
    job_cls, _, _ = job_models
    model_admin, request = _make_admin_and_request(job_cls)

    actions = model_admin.get_actions(request)
    for expected in (
        "async_work_action_start",
        "async_work_action_cancel",
        "async_work_action_retry_failed",
        "async_work_action_reset",
        "async_work_action_reap",
        "async_strict_action_start",
        "async_strict_action_cancel",
        "async_strict_action_retry_failed",
        "async_strict_action_reset",
        "async_strict_action_reap",
    ):
        assert expected in actions

    now = timezone.now()
    healthy_job = job_cls.objects.create(
        title="admin-healthy",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=now - timedelta(seconds=10),
        async_work_heartbeat_at=now,
        async_work_worker_hostname="celery@worker-1",
    )
    stale_job = job_cls.objects.create(
        title="admin-stale",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=now - timedelta(minutes=20),
        async_work_heartbeat_at=now - timedelta(minutes=20),
        async_work_worker_hostname="celery@dead-pod",
    )

    # Safe reap action: reaps stale IN_PROGRESS row, NEVER nukes healthy IN_PROGRESS row
    model_admin.async_work_action_reap(
        request, job_cls.objects.filter(pk__in=[healthy_job.pk, stale_job.pk])
    )
    stale_job.refresh_from_db()
    healthy_job.refresh_from_db()
    assert stale_job.async_work_status == AsyncTaskStatus.TIMED_OUT
    assert healthy_job.async_work_status == AsyncTaskStatus.IN_PROGRESS

    # Bulk Retry-Failed: retries FAILED/TIMED_OUT only, skips IN_PROGRESS and PENDING
    failed_job = job_cls.objects.create(
        title="failed-job",
        async_work_status=AsyncTaskStatus.FAILED,
        async_work_error="boom",
    )
    pending_job = job_cls.objects.create(title="pending-job")
    retry_qs = job_cls.objects.filter(
        pk__in=[failed_job.pk, stale_job.pk, healthy_job.pk, pending_job.pk]
    )
    model_admin.async_work_action_retry_failed(request, retry_qs)
    for row in (failed_job, stale_job, healthy_job, pending_job):
        row.refresh_from_db()
    assert failed_job.async_work_status == AsyncTaskStatus.COMPLETED
    assert stale_job.async_work_status == AsyncTaskStatus.COMPLETED
    assert healthy_job.async_work_status == AsyncTaskStatus.IN_PROGRESS
    assert pending_job.async_work_status == AsyncTaskStatus.PENDING

    # Start, Cancel, and Reset actions across mixed queryset
    qs = job_cls.objects.filter(pk__in=[healthy_job.pk, pending_job.pk])
    model_admin.async_work_action_start(request, qs)
    pending_job.refresh_from_db()
    healthy_job.refresh_from_db()
    assert pending_job.async_work_status == AsyncTaskStatus.COMPLETED
    assert healthy_job.async_work_status == AsyncTaskStatus.IN_PROGRESS

    model_admin.async_work_action_cancel(request, qs)
    healthy_job.refresh_from_db()
    pending_job.refresh_from_db()
    assert healthy_job.async_work_status == AsyncTaskStatus.CANCELLED
    assert pending_job.async_work_status == AsyncTaskStatus.COMPLETED

    model_admin.async_work_action_reset(request, qs)
    healthy_job.refresh_from_db()
    pending_job.refresh_from_db()
    assert healthy_job.async_work_status == AsyncTaskStatus.PENDING
    assert pending_job.async_work_status == AsyncTaskStatus.PENDING


@pytest.mark.django_db(transaction=True)
def test_execution_contract_presets_idempotent_and_non_idempotent_paid():
    assert AsyncTaskPreset.IDEMPOTENT in EXECUTION_PRESETS
    assert AsyncTaskPreset.NON_IDEMPOTENT_PAID in EXECUTION_PRESETS
    assert run_model_async_task_idempotent.acks_late is True
    assert run_model_async_task_idempotent.reject_on_worker_lost is True
    assert run_model_async_task.acks_late is False
    assert run_model_async_task.reject_on_worker_lost is False

    with pytest.raises(ValueError, match="Invalid async task preset"):
        make_async_task_mixin("bad_preset", preset="unknown")
    with pytest.raises(ValueError, match="forbids acks_late=True"):
        make_async_task_mixin(
            "paid", preset=AsyncTaskPreset.NON_IDEMPOTENT_PAID, acks_late=True
        )
    with pytest.raises(ValueError, match="forbids reject_on_worker_lost=True"):
        make_async_task_mixin(
            "paid",
            preset=AsyncTaskPreset.NON_IDEMPOTENT_PAID,
            reject_on_worker_lost=True,
        )
    with pytest.raises(ValueError, match="forbids max_retries > 0"):
        make_async_task_mixin(
            "paid", preset=AsyncTaskPreset.NON_IDEMPOTENT_PAID, max_retries=1
        )

    class PresetJob(
        make_async_task_mixin("sync", preset=AsyncTaskPreset.IDEMPOTENT),
        make_async_task_mixin("llm_batch", preset=AsyncTaskPreset.NON_IDEMPOTENT_PAID),
        models.Model,
    ):
        title = models.CharField(max_length=64, default="p")

        class Meta:
            app_label = "django_ergo"

        def __str__(self) -> str:
            return self.title

        def async_sync_run_async_impl(self) -> str:
            return "synced"

        def async_llm_batch_run_async_impl(self) -> str:
            return "billed-once"

    _register_test_models([PresetJob])
    try:
        sync_spec = PresetJob.async_sync_get_spec()
        assert sync_spec.preset == AsyncTaskPreset.IDEMPOTENT
        assert sync_spec.acks_late is True
        assert sync_spec.reject_on_worker_lost is True

        paid_spec = PresetJob.async_llm_batch_get_spec()
        assert paid_spec.preset == AsyncTaskPreset.NON_IDEMPOTENT_PAID
        assert paid_spec.acks_late is False
        assert paid_spec.reject_on_worker_lost is False
        assert paid_spec.max_retries == 0

        obj = PresetJob.objects.create(title="preset-dispatch")
        with patch.object(
            tasks_module.run_model_async_task_idempotent,
            "apply_async",
            return_value=MagicMock(),
        ) as mock_idem:
            obj.async_sync_start()
        mock_idem.assert_called_once()

        with patch.object(
            tasks_module.run_model_async_task,
            "apply_async",
            return_value=MagicMock(),
        ) as mock_paid:
            obj.async_llm_batch_start()
        mock_paid.assert_called_once()
    finally:
        _cleanup_test_models(
            [PresetJob],
            [(PresetJob, "sync"), (PresetJob, "llm_batch")],
        )


@pytest.mark.django_db(transaction=True)
def test_debounced_on_progress_and_terminal_flush(job_models, celery_eager):
    job_cls, _, behavior = job_models
    job = job_cls.objects.create(title="debounce-direct")

    # 1. Rapid small increments (<5% and <1.0s) are debounced in DB, while >=5% and 100% flush
    job.async_work_on_progress(10, text="step 10")  # first call flushes
    job.refresh_from_db()
    assert job.async_work_progress_pct == 10
    assert job.async_work_progress_text == "step 10"

    # Small delta (+2%) within 1.0s -> debounced (in-memory updated, DB stays at 10)
    job.async_work_on_progress(12, text="step 12")
    assert job.async_work_progress_pct == 12
    assert job_cls.objects.get(pk=job.pk).async_work_progress_pct == 10

    # Delta reaches >= 5% (10 -> 15) -> flushes immediately
    job.async_work_on_progress(15, text="step 15")
    assert job_cls.objects.get(pk=job.pk).async_work_progress_pct == 15
    assert job_cls.objects.get(pk=job.pk).async_work_progress_text == "step 15"

    # Time interval elapsed (>= min_interval_seconds) -> flushes even for +1%
    job.async_work_on_progress(16, text="step 16", min_interval_seconds=0.0)
    assert job_cls.objects.get(pk=job.pk).async_work_progress_pct == 16

    # 100% triggers terminal flush even for small delta (98 -> 100)
    job.async_work_on_progress(98, text="almost", force=True)
    job.async_work_on_progress(100, text="finished")
    row = job_cls.objects.get(pk=job.pk)
    assert row.async_work_progress_pct == 100
    assert row.async_work_progress_text == "finished"

    # 2. Terminal flush on task failure & continuation persists debounced progress
    fail_job = job_cls.objects.create(title="debounce-fail")

    def _debounced_then_fail(instance: Any) -> None:
        instance.async_work_on_progress(20, text="flushed 20")
        instance.async_work_on_progress(22, text="debounced 22")
        msg = "failed at 22"
        raise RuntimeError(msg)

    behavior["on_impl"] = _debounced_then_fail
    with pytest.raises(RuntimeError, match="failed at 22"):
        fail_job.async_work_start()
    fail_job.refresh_from_db()
    assert fail_job.async_work_status == AsyncTaskStatus.FAILED
    assert fail_job.async_work_progress_pct == 22
    assert fail_job.async_work_progress_text == "debounced 22"


@pytest.mark.django_db(transaction=True)
def test_recover_stale_function_and_model_classmethod(job_models):
    job_cls, _, _ = job_models
    now = timezone.now()
    old = now - timedelta(minutes=15)

    j1 = job_cls.objects.create(
        title="recover-fn",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=old,
        async_work_heartbeat_at=old,
    )
    j2 = job_cls.objects.create(
        title="recover-cls",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=old,
        async_work_heartbeat_at=old,
    )

    assert recover_stale(job_cls, "work", now=now, pks=[j1.pk]) == [j1.pk]
    assert job_cls.async_work_recover_stale(now=now, pks=[j2.pk]) == [j2.pk]
    j1.refresh_from_db()
    j2.refresh_from_db()
    assert j1.async_work_status == AsyncTaskStatus.TIMED_OUT
    assert j2.async_work_status == AsyncTaskStatus.TIMED_OUT


def test_storytime_projects_column_compatibility_zero_churn():
    isolated_apps = Apps()

    class PipelineRun(make_async_task_mixin("pipeline"), models.Model):
        class Meta:
            app_label = "storytime_compat_test"
            apps = isolated_apps

        def __str__(self) -> str:
            return f"PipelineRun({self.pk})"

    class DirectorBriefTask(make_async_task_mixin("brief"), models.Model):
        class Meta:
            app_label = "storytime_compat_test"
            apps = isolated_apps

        def __str__(self) -> str:
            return f"DirectorBriefTask({self.pk})"

    class DirectorCDTask(make_async_task_mixin("cd"), models.Model):
        class Meta:
            app_label = "storytime_compat_test"
            apps = isolated_apps

        def __str__(self) -> str:
            return f"DirectorCDTask({self.pk})"

    class DesignEntityRenderTask(make_async_task_mixin("render"), models.Model):
        class Meta:
            app_label = "storytime_compat_test"
            apps = isolated_apps

        def __str__(self) -> str:
            return f"DesignEntityRenderTask({self.pk})"

    try:
        for model_cls, task_name in (
            (PipelineRun, "pipeline"),
            (DirectorBriefTask, "brief"),
            (DirectorCDTask, "cd"),
            (DesignEntityRenderTask, "render"),
        ):
            cols = {f.column for f in model_cls._meta.concrete_fields}
            prefix = f"async_{task_name}"
            for suffix in (
                "status",
                "started_at",
                "completed_at",
                "task_id",
                "error",
                "traceback",
                "progress_pct",
                "progress_text",
                "heartbeat_at",
                "worker_hostname",
            ):
                assert f"{prefix}_{suffix}" in cols
    finally:
        for model_cls, task_name in (
            (PipelineRun, "pipeline"),
            (DirectorBriefTask, "brief"),
            (DirectorCDTask, "cd"),
            (DesignEntityRenderTask, "render"),
        ):
            unregister_async_task(model_cls, task_name)


def test_deterministic_multi_mixin_migrations_no_spurious_changes():
    def _build_state() -> ProjectState:
        isolated_apps = Apps()

        class VideoPipeline(
            make_async_task_mixin("render", acks_late=True, max_retries=2),
            make_async_task_mixin("transcribe"),
            models.Model,
        ):
            title = models.CharField(max_length=120)

            class Meta:
                app_label = "async_task_mig_test"
                apps = isolated_apps

            def __str__(self) -> str:
                return self.title

        state = ProjectState()
        state.add_model(ModelState.from_model(VideoPipeline))
        unregister_async_task(VideoPipeline, "render")
        unregister_async_task(VideoPipeline, "transcribe")
        return state

    state_first = _build_state()
    state_first_for_repeat = _build_state()
    state_second = _build_state()

    # Verify all 20 prefixed fields exist uniquely on the model (10 per mixin)
    model_state = state_first.models["async_task_mig_test", "videopipeline"]
    field_names = set(model_state.fields.keys())
    for prefix in ("async_render", "async_transcribe"):
        for suffix in (
            "status",
            "started_at",
            "completed_at",
            "heartbeat_at",
            "worker_hostname",
            "task_id",
            "error",
            "traceback",
            "progress_pct",
            "progress_text",
        ):
            assert f"{prefix}_{suffix}" in field_names

    # First autodetection produces initial CreateModel migration
    questioner = MigrationQuestioner(defaults={"ask_initial": True})
    initial_changes = MigrationAutodetector(
        ProjectState(),
        state_first,
        questioner=questioner,
    ).changes(graph=MigrationGraph())
    assert "async_task_mig_test" in initial_changes
    assert len(initial_changes["async_task_mig_test"]) == 1
    created_ops = initial_changes["async_task_mig_test"][0].operations
    assert len(created_ops) == 1
    assert created_ops[0].name == "VideoPipeline"

    # Repeat autodetection against freshly created mixins produces ZERO changes
    repeat_changes = MigrationAutodetector(
        state_first_for_repeat,
        state_second,
        questioner=questioner,
    ).changes(graph=MigrationGraph())
    assert repeat_changes == {}


def test_optional_dependency_safety_without_celery():
    script = """
import importlib.abc
import sys

class BlockCelery(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'celery' or fullname.startswith('celery.'):
            raise ModuleNotFoundError('Blocked optional dependency: ' + fullname)

sys.meta_path.insert(0, BlockCelery())

from django.conf import settings
settings.configure(
    INSTALLED_APPS=['django.contrib.contenttypes', 'django.contrib.auth', 'django_ergo.knowledge'],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    SECRET_KEY='test-only',
)
import django
django.setup()

import django_ergo
import django_ergo.knowledge
import django_ergo.async_tasks as async_tasks
from django_ergo.async_tasks import (
    ACTIVE_STATUSES,
    EXECUTION_PRESETS,
    STARTABLE_STATUSES,
    TERMINAL_STATUSES,
    AlreadyRunningError,
    AsyncTaskAdminMixin,
    AsyncTaskAlreadyRunningError,
    AsyncTaskContinuation,
    AsyncTaskError,
    AsyncTaskInvalidStateError,
    AsyncTaskPreset,
    AsyncTaskSpec,
    AsyncTaskStatus,
    advisory_lock_id,
    make_async_task_admin_mixin,
    make_async_task_mixin,
    reap_all_stale_tasks,
    reap_stale_tasks,
    recover_stale,
)
from django_ergo.async_tasks.tasks import revoke_celery_task

mixin = make_async_task_mixin(
    'render',
    preset=AsyncTaskPreset.IDEMPOTENT,
    max_retries=2,
    soft_time_limit=60,
    time_limit=120,
    retry_on=(ConnectionError,),
    advisory_lock_key='render-lock',
)
paid_mixin = make_async_task_mixin(
    'paid_batch',
    preset=AsyncTaskPreset.NON_IDEMPOTENT_PAID,
)
admin_mixin = make_async_task_admin_mixin('render')
assert AlreadyRunningError is AsyncTaskAlreadyRunningError
assert AsyncTaskStatus.PENDING == 'pending'
assert AsyncTaskStatus.QUEUED == 'queued'
assert AsyncTaskStatus.QUEUED in ACTIVE_STATUSES
assert AsyncTaskStatus.TIMED_OUT in TERMINAL_STATUSES
assert AsyncTaskStatus.PENDING in STARTABLE_STATUSES
assert hasattr(mixin, 'async_render_start')
assert hasattr(mixin, 'async_render_continue')
assert hasattr(mixin, 'async_render_mark_in_progress')
assert hasattr(mixin, 'async_render_is_cancel_requested')
assert hasattr(mixin, 'async_render_recover_stale')
assert hasattr(paid_mixin, 'async_paid_batch_start')
assert issubclass(admin_mixin, AsyncTaskAdminMixin)
assert hasattr(admin_mixin, 'async_render_status_badge')
assert hasattr(admin_mixin, 'async_render_duration_display')
assert hasattr(admin_mixin, 'async_render_task_id_display')
assert hasattr(admin_mixin, 'async_render_error_preview')
assert hasattr(admin_mixin, 'async_render_action_retry_failed')
assert hasattr(admin_mixin, 'async_render_action_reap')
assert callable(recover_stale)
assert isinstance(advisory_lock_id('k'), int)
revoke_celery_task('fake-task-id')  # safe no-op when celery is absent
assert 'celery' not in sys.modules
"""
    environment = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=environment,
        cwd=tempfile.gettempdir(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
