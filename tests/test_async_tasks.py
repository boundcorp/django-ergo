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
from celery.exceptions import Retry as CeleryRetry
from django.apps import apps
from django.apps.registry import Apps
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import PermissionDenied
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
from django_ergo.async_tasks import AsyncTaskLeaseActiveError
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
    job.async_work_start(
        apply_options={"task_id": "batch-tid-1"},
        dispatcher=lambda **_: None,
    )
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
    job.async_work_continue(
        apply_options={"task_id": "batch-tid-2"},
        dispatcher=lambda **_: None,
    )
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
    assert len(readonly) == 12
    assert "async_work_worker_hostname" in readonly
    assert "async_work_heartbeat_at" in readonly
    assert "async_work_run_id" in readonly
    assert "async_work_claim_token" in readonly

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
                "run_id",
                "claim_token",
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

    # Verify all 24 prefixed fields exist uniquely on the model (12 per mixin)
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
            "run_id",
            "claim_token",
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


@pytest.mark.django_db(transaction=True)
def test_p1_1_stale_initial_delivery_rejected_after_cancel_reap_and_force_restart(
    job_models,
):
    job_cls, events, _ = job_models

    # 1. Cancel + restart: stale delivery for Run A must claim 0 rows & run 0 times
    job_cancel = job_cls.objects.create(title="stale-after-cancel")
    tid_a = job_cancel.async_work_start("run-a-arg", dispatcher=lambda **_: None)
    assert job_cancel.async_work_cancel(revoker=lambda *_, **__: None) is True
    tid_b = job_cancel.async_work_start("run-b-arg", dispatcher=lambda **_: None)
    assert tid_a != tid_b

    stale_res = run_model_async_task.apply(
        args=["django_ergo", "asynctestjob", job_cancel.pk, "work", "run-a-arg"],
        task_id=tid_a,
    )
    assert stale_res.get() is None
    assert events["runs"] == []
    job_cancel.refresh_from_db()
    assert job_cancel.async_work_status == AsyncTaskStatus.QUEUED
    assert job_cancel.async_work_task_id == tid_b
    assert job_cls.async_work_mark_in_progress(job_cancel.pk, task_id=tid_a) is False

    # Delivery matching Run B succeeds
    live_res = run_model_async_task.apply(
        args=["django_ergo", "asynctestjob", job_cancel.pk, "work", "run-b-arg"],
        task_id=tid_b,
    )
    assert live_res.get() == "ok"
    assert events["runs"] == [(job_cancel.pk, ("run-b-arg",), {})]

    # 2. Timeout / reap + restart: stale delivery for Run A claims 0 rows
    events["runs"].clear()
    job_reap = job_cls.objects.create(title="stale-after-reap")
    reap_tid_a = job_reap.async_work_start("old-arg", dispatcher=lambda **_: None)
    job_cls.objects.filter(pk=job_reap.pk).update(
        async_work_heartbeat_at=timezone.now() - timedelta(minutes=30)
    )
    assert reap_stale_tasks(
        job_cls,
        "work",
        queued_stale_after=timedelta(minutes=5),
        pks=[job_reap.pk],
    ) == [job_reap.pk]
    reap_tid_b = job_reap.async_work_start("new-arg", dispatcher=lambda **_: None)

    assert (
        run_model_async_task.apply(
            args=["django_ergo", "asynctestjob", job_reap.pk, "work", "old-arg"],
            task_id=reap_tid_a,
        ).get()
        is None
    )
    assert events["runs"] == []
    job_reap.refresh_from_db()
    assert job_reap.async_work_status == AsyncTaskStatus.QUEUED
    assert job_reap.async_work_task_id == reap_tid_b

    # 3. force=True restart: stale delivery for Run A claims 0 rows
    job_force = job_cls.objects.create(title="stale-after-force")
    force_tid_a = job_force.async_work_start("forced-old", dispatcher=lambda **_: None)
    force_tid_b = job_force.async_work_start(
        "forced-new",
        force=True,
        dispatcher=lambda **_: None,
    )
    assert (
        run_model_async_task.apply(
            args=["django_ergo", "asynctestjob", job_force.pk, "work", "forced-old"],
            task_id=force_tid_a,
        ).get()
        is None
    )
    assert events["runs"] == []
    job_force.refresh_from_db()
    assert job_force.async_work_status == AsyncTaskStatus.QUEUED
    assert job_force.async_work_task_id == force_tid_b

    # 4. Explicit direct path runs cleanly without Celery delivery context
    direct_job = job_cls.objects.create(title="explicit-direct")
    direct_job.async_work_start("direct-arg", dispatcher=lambda **_: None)
    assert job_cls.async_work_run_direct(direct_job.pk, "direct-arg") == "ok"
    direct_job.refresh_from_db()
    assert direct_job.async_work_status == AsyncTaskStatus.COMPLETED


@pytest.mark.django_db(transaction=True)
def test_p1_2_continuation_single_flight_concurrency_and_stale_delivery_rejection(
    job_models,
):
    job_cls, events, behavior = job_models

    # 1. Real concurrent duplicate delivery of same continuation task_id -> only ONE executes
    job = job_cls.objects.create(title="cont-concurrent")
    tid_1 = job.async_work_start(dispatcher=lambda **_: None)
    assert job_cls.async_work_mark_in_progress(job.pk, task_id=tid_1) is True
    job.refresh_from_db()
    orig_started_at = job.async_work_started_at
    job.async_work_on_progress(45, text="batch-1-done", force=True)

    cont_tid_2 = job.async_work_continue(
        "batch-2",
        dispatcher=lambda **_: None,
    )
    # Concurrent second continue() from stale owner must fail without overwriting task_id
    with pytest.raises(AsyncTaskInvalidStateError):
        job.async_work_continue("batch-2-dup", dispatcher=lambda **_: None)
    job.refresh_from_db()
    assert job.async_work_task_id == cont_tid_2

    # Stale retry / continuation from batch 1 arriving while batch 2 is pending is rejected
    stale_ctx = tasks_module.CeleryExecutionContext(
        task_id=tid_1,
        retries=1,
        continuation=True,
        called_directly=False,
    )
    assert (
        tasks_module._execute_model_async_task(
            "django_ergo",
            "asynctestjob",
            job.pk,
            "work",
            "stale-batch-1",
            execution_context=stale_ctx,
        )
        is None
    )
    assert events["runs"] == []

    # 4 threads concurrently deliver the exact same continuation task_id
    barrier = threading.Barrier(4)
    impl_lock = threading.Lock()
    impl_calls: list[tuple[Any, int]] = []

    def _batch2_impl(instance: Any, label: str = "") -> str:
        with impl_lock:
            impl_calls.append(
                (instance.async_work_started_at, instance.async_work_progress_pct)
            )
        time.sleep(0.05)
        return f"ran:{label}"

    behavior["on_impl"] = _batch2_impl

    def _deliver_duplicate(_: int) -> Any:
        try:
            barrier.wait(timeout=5)
            ctx = tasks_module.CeleryExecutionContext(
                task_id=cont_tid_2,
                hostname="cont-worker",
                continuation=True,
                has_continuation_header=True,
                called_directly=False,
            )
            return tasks_module._execute_model_async_task(
                "django_ergo",
                "asynctestjob",
                job.pk,
                "work",
                "batch-2",
                execution_context=ctx,
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(_deliver_duplicate, range(4)))

    assert outcomes.count("ran:batch-2") == 1
    assert outcomes.count(None) == 3
    assert impl_calls == [(orig_started_at, 45)]
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.COMPLETED
    assert job.async_work_started_at == orig_started_at
    assert events["completed"] == [job.pk]


def _spawn_worker_thread(
    pk: Any,
    task_id: str,
    hostname: str,
    *args: Any,
    errors: list[Exception] | None = None,
) -> threading.Thread:
    def _target() -> None:
        try:
            tasks_module._execute_model_async_task(
                "django_ergo",
                "asynctestjob",
                pk,
                "work",
                *args,
                execution_context=tasks_module.CeleryExecutionContext(
                    task_id=task_id,
                    hostname=hostname,
                    called_directly=False,
                ),
            )
        except Exception as exc:
            if errors is not None:
                errors.append(exc)
            else:
                raise
        finally:
            connections.close_all()

    thread = threading.Thread(target=_target)
    thread.start()
    return thread


@pytest.mark.django_db(transaction=True)
def test_p1_3_stale_worker_cannot_overwrite_newer_run_after_reap(job_models):
    job_cls, events, behavior = job_models
    job = job_cls.objects.create(title="fenced-reap")
    a_entered, a_resume = threading.Event(), threading.Event()
    b_entered, b_release = threading.Event(), threading.Event()
    a_obs: dict[str, Any] = {}

    def _impl(instance: Any, worker_tag: str = "") -> Any:
        if worker_tag == "A":
            instance.async_work_on_progress(10, text="A-start", force=True)
            a_entered.set()
            a_resume.wait(timeout=10)
            a_obs["cancel_requested"] = instance.async_work_is_cancel_requested()
            instance.async_work_on_progress(95, text="A-stale", force=True)
            instance.async_work_flush_progress()
            try:
                instance.async_work_continue("A-cont", dispatcher=lambda **_: None)
                a_obs["continue_succeeded"] = True
            except AsyncTaskInvalidStateError:
                a_obs["continue_succeeded"] = False
            return "A-late-complete"
        instance.async_work_on_progress(30, text="B-working", force=True)
        b_entered.set()
        b_release.wait(timeout=10)
        return "B-clean-complete"

    behavior["on_impl"] = _impl
    tid_a = job.async_work_start("A", dispatcher=lambda **_: None)
    thread_a = _spawn_worker_thread(job.pk, tid_a, "pod-worker-a", "A")
    assert a_entered.wait(timeout=5)

    job_cls.objects.filter(pk=job.pk).update(
        async_work_heartbeat_at=timezone.now() - timedelta(minutes=20)
    )
    assert reap_stale_tasks(job_cls, "work", pks=[job.pk]) == [job.pk]

    tid_b = job.async_work_start("B", dispatcher=lambda **_: None)
    thread_b = _spawn_worker_thread(job.pk, tid_b, "pod-worker-b", "B")
    assert b_entered.wait(timeout=5)

    job.refresh_from_db()
    b_snapshot = (
        job.async_work_heartbeat_at,
        job.async_work_run_id,
        job.async_work_claim_token,
    )

    a_resume.set()
    thread_a.join(timeout=5)
    assert not thread_a.is_alive()
    assert a_obs == {"cancel_requested": True, "continue_succeeded": False}
    assert events["completed"] == []

    job.refresh_from_db()
    assert (
        job.async_work_status,
        job.async_work_task_id,
        job.async_work_progress_pct,
        job.async_work_progress_text,
        job.async_work_worker_hostname,
    ) == (AsyncTaskStatus.IN_PROGRESS, tid_b, 30, "B-working", "pod-worker-b")
    assert (
        job.async_work_heartbeat_at,
        job.async_work_run_id,
        job.async_work_claim_token,
    ) == b_snapshot

    b_release.set()
    thread_b.join(timeout=5)
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.COMPLETED
    assert events["completed"] == [job.pk]


@pytest.mark.django_db(transaction=True)
def test_p1_3_stale_worker_failure_cannot_overwrite_after_cancel(job_models):
    job_cls, _, behavior = job_models
    job2 = job_cls.objects.create(title="fenced-cancel-fail")
    a2_entered, a2_resume = threading.Event(), threading.Event()
    b2_entered, b2_release = threading.Event(), threading.Event()
    a2_errors: list[Exception] = []

    def _impl_fail(instance: Any, worker_tag: str = "") -> Any:
        if worker_tag == "A-fail":
            a2_entered.set()
            a2_resume.wait(timeout=10)
            msg = "A-stale-boom"
            raise RuntimeError(msg)
        instance.async_work_on_progress(40, text="B2-alive", force=True)
        b2_entered.set()
        b2_release.wait(timeout=10)
        return "B2-ok"

    behavior["on_impl"] = _impl_fail
    tid_a2 = job2.async_work_start("A-fail", dispatcher=lambda **_: None)
    thread_a2 = _spawn_worker_thread(
        job2.pk,
        tid_a2,
        "pod-a2",
        "A-fail",
        errors=a2_errors,
    )
    assert a2_entered.wait(timeout=5)

    assert job2.async_work_cancel(revoker=lambda *_, **__: None) is True
    tid_b2 = job2.async_work_start("B2", dispatcher=lambda **_: None)
    thread_b2 = _spawn_worker_thread(job2.pk, tid_b2, "pod-b2", "B2")
    assert b2_entered.wait(timeout=5)

    a2_resume.set()
    thread_a2.join(timeout=5)
    assert len(a2_errors) == 1

    job2.refresh_from_db()
    assert (
        job2.async_work_status,
        job2.async_work_error,
        job2.async_work_progress_pct,
        job2.async_work_worker_hostname,
    ) == (AsyncTaskStatus.IN_PROGRESS, None, 40, "pod-b2")

    b2_release.set()
    thread_b2.join(timeout=5)
    job2.refresh_from_db()
    assert job2.async_work_status == AsyncTaskStatus.COMPLETED


@pytest.mark.django_db(transaction=True)
def test_p1_3_stale_worker_returning_continuation_cannot_overwrite_newer_run(
    job_models,
):
    job_cls, _, behavior = job_models
    job = job_cls.objects.create(title="fenced-cancel-cont")
    a_entered, a_resume = threading.Event(), threading.Event()
    b_entered, b_release = threading.Event(), threading.Event()
    stale_cont_dispatches: list[Any] = []

    def _impl_cont(instance: Any, worker_tag: str = "") -> Any:
        if worker_tag == "A-cont":
            a_entered.set()
            a_resume.wait(timeout=10)
            return AsyncTaskContinuation(
                args=("stale-next",),
                dispatcher=lambda **call: stale_cont_dispatches.append(call),
            )
        instance.async_work_on_progress(45, text="B3-alive", force=True)
        b_entered.set()
        b_release.wait(timeout=10)
        return "B3-ok"

    behavior["on_impl"] = _impl_cont
    tid_a = job.async_work_start("A-cont", dispatcher=lambda **_: None)
    thread_a = _spawn_worker_thread(job.pk, tid_a, "pod-a3", "A-cont")
    assert a_entered.wait(timeout=5)

    assert job.async_work_cancel(revoker=lambda *_, **__: None) is True
    tid_b = job.async_work_start("B3", dispatcher=lambda **_: None)
    thread_b = _spawn_worker_thread(job.pk, tid_b, "pod-b3", "B3")
    assert b_entered.wait(timeout=5)

    a_resume.set()
    thread_a.join(timeout=5)
    assert stale_cont_dispatches == []
    job.refresh_from_db()
    assert (
        job.async_work_status,
        job.async_work_task_id,
        job.async_work_worker_hostname,
    ) == (AsyncTaskStatus.IN_PROGRESS, tid_b, "pod-b3")

    b_release.set()
    thread_b.join(timeout=5)
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.COMPLETED


@pytest.mark.django_db(transaction=True)
def test_p1_3_stale_heartbeat_thread_exits_and_deleted_row_stops_cancel_check(
    job_models,
):
    job_cls, _, _ = job_models
    hb_job = job_cls.objects.create(title="fenced-hb")
    hb_tid_a = hb_job.async_work_start(dispatcher=lambda **_: None)
    assert (
        job_cls.async_work_mark_in_progress(
            hb_job.pk,
            task_id=hb_tid_a,
            worker_hostname="pod-old-hb",
        )
        is True
    )
    hb_job.refresh_from_db()
    stale_lease = mixin_module.ExecutionLease(
        run_id=hb_job.async_work_run_id,
        claim_token=hb_job.async_work_claim_token,
        task_id=hb_tid_a,
    )
    fast_work_spec = AsyncTaskSpec(
        task_name="work",
        prefix="async_work",
        heartbeat_interval=0.02,
    )
    stop_ev, hb_thread = mixin_module._start_heartbeat_thread(
        job_cls,
        hb_job.pk,
        fast_work_spec,
        "pod-old-hb",
        stale_lease,
    )
    try:
        assert hb_job.async_work_cancel(revoker=lambda *_, **__: None) is True
        hb_tid_b = hb_job.async_work_start(dispatcher=lambda **_: None)
        assert (
            job_cls.async_work_mark_in_progress(
                hb_job.pk,
                task_id=hb_tid_b,
                worker_hostname="pod-new-hb",
            )
            is True
        )
        hb_job.refresh_from_db()
        b_hb_ts = hb_job.async_work_heartbeat_at
        hb_thread.join(timeout=1.0)
        assert not hb_thread.is_alive()
        hb_job.refresh_from_db()
        assert hb_job.async_work_worker_hostname == "pod-new-hb"
        assert hb_job.async_work_heartbeat_at == b_hb_ts
    finally:
        stop_ev.set()
        hb_thread.join(timeout=1.0)

    del_job = job_cls.objects.create(title="deleted-stop")
    job_cls.objects.filter(pk=del_job.pk).delete()
    assert del_job.async_work_is_cancel_requested() is True


@pytest.mark.django_db(transaction=True)
def test_p1_4_admin_change_permissions_and_inherited_action_filtering(
    job_models, celery_eager
):
    job_cls, _, _ = job_models
    user_model = get_user_model()
    ct = ContentType.objects.get_for_model(job_cls)
    view_perm, _ = Permission.objects.get_or_create(
        content_type=ct,
        codename=f"view_{job_cls._meta.model_name}",
        defaults={"name": "Can view async test job"},
    )
    change_perm, _ = Permission.objects.get_or_create(
        content_type=ct,
        codename=f"change_{job_cls._meta.model_name}",
        defaults={"name": "Can change async test job"},
    )

    view_only_user = user_model.objects.create_user(
        username="viewer_staff",
        password="pw",
        is_staff=True,
    )
    view_only_user.user_permissions.add(view_perm)

    editor_user = user_model.objects.create_user(
        username="editor_staff",
        password="pw",
        is_staff=True,
    )
    editor_user.user_permissions.add(view_perm, change_perm)

    class PolicyBaseAdmin(admin.ModelAdmin):
        def get_actions(
            self, request: Any, *args: Any, **kwargs: Any
        ) -> dict[str, Any]:
            actions = super().get_actions(request, *args, **kwargs)
            actions.pop("async_work_action_reset", None)
            return actions

    class PolicyJobAdmin(make_async_task_admin_mixin("work"), PolicyBaseAdmin):
        pass

    class ObjectScopedAdmin(make_async_task_admin_mixin("work"), admin.ModelAdmin):
        def has_change_permission(self, request: Any, obj: Any = None) -> bool:
            if not super().has_change_permission(request, obj):
                return False
            return not (obj is not None and obj.title == "protected")

    site = admin.AdminSite()
    policy_admin = PolicyJobAdmin(job_cls, site)
    scoped_admin = ObjectScopedAdmin(job_cls, site)
    rf = RequestFactory()

    def _attach_messages(req: Any, user: Any) -> Any:
        req.user = user
        req.session = {}
        req._messages = FallbackStorage(req)
        return req

    # 1. View-only staff user cannot see ANY of the 5 mutation actions
    view_get = _attach_messages(rf.get("/admin/"), view_only_user)
    view_actions = policy_admin.get_actions(view_get)
    for action_name in (
        "async_work_action_start",
        "async_work_action_cancel",
        "async_work_action_retry_failed",
        "async_work_action_reset",
        "async_work_action_reap",
    ):
        assert action_name not in view_actions

    # 2. View-only staff user cannot POST any of the 5 mutation actions or call directly
    pending = job_cls.objects.create(title="perm-pending")
    running = job_cls.objects.create(
        title="perm-running",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=timezone.now() - timedelta(minutes=20),
        async_work_heartbeat_at=timezone.now() - timedelta(minutes=20),
    )
    failed = job_cls.objects.create(
        title="perm-failed",
        async_work_status=AsyncTaskStatus.FAILED,
    )
    all_qs = job_cls.objects.filter(pk__in=[pending.pk, running.pk, failed.pk])
    for action_name in (
        "async_work_action_start",
        "async_work_action_cancel",
        "async_work_action_retry_failed",
        "async_work_action_reset",
        "async_work_action_reap",
    ):
        post_req = _attach_messages(
            rf.post(
                "/admin/",
                data={
                    "action": action_name,
                    "index": "0",
                    "_selected_action": [
                        str(pending.pk),
                        str(running.pk),
                        str(failed.pk),
                    ],
                },
            ),
            view_only_user,
        )
        policy_admin.response_action(post_req, all_qs)
        with pytest.raises(PermissionDenied):
            getattr(policy_admin, action_name)(post_req, all_qs)

    pending.refresh_from_db()
    running.refresh_from_db()
    failed.refresh_from_db()
    assert pending.async_work_status == AsyncTaskStatus.PENDING
    assert running.async_work_status == AsyncTaskStatus.IN_PROGRESS
    assert failed.async_work_status == AsyncTaskStatus.FAILED

    # 3. Editor user sees 4 actions, while inherited PolicyBaseAdmin removal of reset is respected!
    editor_get = _attach_messages(rf.get("/admin/"), editor_user)
    editor_actions = policy_admin.get_actions(editor_get)
    assert "async_work_action_reset" not in editor_actions
    for allowed_name in (
        "async_work_action_start",
        "async_work_action_cancel",
        "async_work_action_retry_failed",
        "async_work_action_reap",
    ):
        assert allowed_name in editor_actions

    # 4. Object-level has_change_permission(request, obj) protects restricted rows
    editable = job_cls.objects.create(title="editable")
    protected = job_cls.objects.create(title="protected")
    editor_post = _attach_messages(rf.post("/admin/"), editor_user)
    scoped_admin.async_work_action_start(
        editor_post,
        job_cls.objects.filter(pk__in=[editable.pk, protected.pk]),
    )
    editable.refresh_from_db()
    protected.refresh_from_db()
    assert editable.async_work_status == AsyncTaskStatus.COMPLETED
    assert protected.async_work_status == AsyncTaskStatus.PENDING


class _DeferredRetryError(Exception):
    pass


def _make_idempotent_job_model(runs: list[tuple[int, int]]) -> type[models.Model]:
    class IdempotentJob(
        make_async_task_mixin(
            "sync",
            preset=AsyncTaskPreset.IDEMPOTENT,
            lease_timeout=10.0,
        ),
        models.Model,
    ):
        title = models.CharField(max_length=64, default="idem")

        class Meta:
            app_label = "django_ergo"

        def __str__(self) -> str:
            return self.title

        def async_sync_run_async_impl(self) -> str:
            runs.append((self.pk, self.async_sync_progress_pct))
            return "resumed-ok"

    return IdempotentJob


@pytest.mark.django_db(transaction=True)
def test_p2_1_idempotent_worker_loss_redelivery_defer_and_reclaim():
    runs: list[tuple[int, int]] = []
    idem_cls = _make_idempotent_job_model(runs)
    _register_test_models([idem_cls])
    try:
        job = idem_cls.objects.create(title="worker-lost")
        tid = job.async_sync_start(dispatcher=lambda **_: None)
        assert (
            idem_cls.async_sync_mark_in_progress(
                job.pk, task_id=tid, worker_hostname="pod-dead-1"
            )
            is True
        )
        job.refresh_from_db()
        original_claim, original_started = (
            job.async_sync_claim_token,
            job.async_sync_started_at,
        )
        job.async_sync_on_progress(55, text="checkpoint-55", force=True)

        retry_calls: list[dict[str, Any]] = []

        def _fake_retry(**retry_kwargs: Any) -> Exception:
            retry_calls.append(retry_kwargs)
            return _DeferredRetryError("deferred")

        def _deliver(task_id: str, hostname: str) -> Any:
            return tasks_module._execute_model_async_task(
                "django_ergo",
                "idempotentjob",
                job.pk,
                "sync",
                execution_context=tasks_module.CeleryExecutionContext(
                    task_id=task_id,
                    hostname=hostname,
                    retries=0,
                    is_eager=False,
                    called_directly=False,
                    continuation=False,
                    retry_fn=_fake_retry,
                ),
            )

        # 1. Fresh lease redelivery defers via retry_fn without running or acking
        with pytest.raises(_DeferredRetryError):
            _deliver(tid, "pod-live-2")
        assert runs == []
        assert len(retry_calls) == 1
        assert isinstance(retry_calls[0]["exc"], AsyncTaskLeaseActiveError)
        assert retry_calls[0]["countdown"] > 0
        job.refresh_from_db()
        assert (job.async_sync_status, job.async_sync_claim_token) == (
            AsyncTaskStatus.IN_PROGRESS,
            original_claim,
        )

        # 2. Expired lease redelivery atomically reclaims with fresh owner token & resumes
        idem_cls.objects.filter(pk=job.pk).update(
            async_sync_heartbeat_at=timezone.now() - timedelta(seconds=30),
        )
        assert _deliver(tid, "pod-recovery-3") == "resumed-ok"
        assert runs == [(job.pk, 55)]
        job.refresh_from_db()
        assert (
            job.async_sync_status,
            job.async_sync_started_at,
            job.async_sync_worker_hostname,
        ) == (AsyncTaskStatus.COMPLETED, original_started, "pod-recovery-3")

        # 3. Stale redelivery for old task_id after restart is discarded cleanly
        new_tid = job.async_sync_start(dispatcher=lambda **_: None)
        assert _deliver(tid, "pod-stale-4") is None
        assert len(runs) == 1

        # 4. Concurrent expired-lease redeliveries: at most ONE reclaims and executes
        assert idem_cls.async_sync_mark_in_progress(job.pk, task_id=new_tid) is True
        idem_cls.objects.filter(pk=job.pk).update(
            async_sync_heartbeat_at=timezone.now() - timedelta(seconds=30),
        )
        barrier = threading.Barrier(3)

        def _race_reclaim(idx: int) -> str:
            try:
                barrier.wait(timeout=5)
                out = _deliver(new_tid, f"pod-race-{idx}")
                return "ran" if out == "resumed-ok" else "skipped"
            except _DeferredRetryError:
                return "deferred"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=3) as pool:
            race_outcomes = list(pool.map(_race_reclaim, range(3)))

        assert race_outcomes.count("ran") == 1
        assert len(runs) == 2
    finally:
        _cleanup_test_models([idem_cls], [(idem_cls, "sync")])


@pytest.mark.django_db(transaction=True)
def test_p2_2_broker_failure_does_not_escape_on_commit_when_row_vanished_or_changed(
    job_models, celery_eager, caplog
):
    job_cls, _, behavior = job_models

    def _broken_broker(**_: Any) -> None:
        msg = "broker connection lost"
        raise ConnectionError(msg)

    # 1. Row deleted before commit
    del_job = job_cls.objects.create(title="vanish-before-commit")
    sentinel_deleted: list[str] = []
    with (
        caplog.at_level(logging.WARNING, logger="django_ergo.async_tasks.mixin"),
        transaction.atomic(),
    ):
        del_job.async_work_start(dispatcher=_broken_broker)
        transaction.on_commit(lambda: sentinel_deleted.append("after-delete"))
        del_job.delete()
    assert sentinel_deleted == ["after-delete"]

    # 2. Row task_id changed / superseded before commit
    sup_job = job_cls.objects.create(title="superseded-before-commit")
    sentinel_superseded: list[str] = []
    with transaction.atomic():
        sup_job.async_work_start(dispatcher=_broken_broker)
        transaction.on_commit(lambda: sentinel_superseded.append("after-supersede"))
        job_cls.objects.filter(pk=sup_job.pk).update(async_work_task_id="newer-task-id")
    assert sentinel_superseded == ["after-supersede"]
    sup_job.refresh_from_db()
    assert sup_job.async_work_status == AsyncTaskStatus.QUEUED
    assert sup_job.async_work_task_id == "newer-task-id"

    # 3. Row cancelled before commit
    can_job = job_cls.objects.create(title="cancelled-before-commit")
    sentinel_cancelled: list[str] = []
    with transaction.atomic():
        can_job.async_work_start(dispatcher=_broken_broker)
        transaction.on_commit(lambda: sentinel_cancelled.append("after-cancel"))
        can_job.async_work_cancel(reason="user-cancel", revoker=lambda *_, **__: None)
    assert sentinel_cancelled == ["after-cancel"]
    can_job.refresh_from_db()
    assert can_job.async_work_status == AsyncTaskStatus.CANCELLED

    # 4. Genuine eager implementation exception STILL propagates
    eager_fail = job_cls.objects.create(title="eager-impl-boom")
    behavior["on_impl"] = lambda _inst: (_ for _ in ()).throw(
        ValueError("genuine impl error")
    )
    with pytest.raises(ValueError, match="genuine impl error"):
        eager_fail.async_work_start()
    eager_fail.refresh_from_db()
    assert eager_fail.async_work_status == AsyncTaskStatus.FAILED


@pytest.mark.django_db(transaction=True)
def test_p2_3_cancel_revokes_only_after_enclosing_transaction_commits(job_models):
    job_cls, events, _ = job_models

    # 1. Outer transaction rollback -> NO revoke, NO on_cancelled, DB stays QUEUED
    job_rb = job_cls.objects.create(title="cancel-rollback")
    tid_rb = job_rb.async_work_start(dispatcher=lambda **_: None)
    revoked_rb: list[str] = []

    def _cancel_and_rollback() -> None:
        with transaction.atomic():
            ok = job_rb.async_work_cancel(
                reason="rolled-back",
                revoker=lambda tid, **_: revoked_rb.append(tid),
            )
            assert ok is True
            assert revoked_rb == []
            assert events["cancelled"] == []
            msg = "rollback-cancel"
            raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="rollback-cancel"):
        _cancel_and_rollback()

    assert revoked_rb == []
    assert events["cancelled"] == []
    job_rb.refresh_from_db()
    assert job_rb.async_work_status == AsyncTaskStatus.QUEUED
    assert job_rb.async_work_task_id == tid_rb

    # 2. Outer transaction commit -> NO revoke before commit, revokes exact task_id after commit
    job_ok = job_cls.objects.create(title="cancel-commit")
    tid_ok = job_ok.async_work_start(dispatcher=lambda **_: None)
    revoked_ok: list[str] = []

    with transaction.atomic():
        ok = job_ok.async_work_cancel(
            reason="committed-cancel",
            revoker=lambda tid, **_: revoked_ok.append(tid),
        )
        assert ok is True
        assert revoked_ok == []
        assert events["cancelled"] == []

    assert revoked_ok == [tid_ok]
    assert events["cancelled"] == [(job_ok.pk, "committed-cancel")]
    job_ok.refresh_from_db()
    assert job_ok.async_work_status == AsyncTaskStatus.CANCELLED


@pytest.mark.django_db(transaction=True)
def test_p3_1_progress_is_monotonic_within_run_and_resets_on_new_run(job_models):
    job_cls, _, _ = job_models
    job = job_cls.objects.create(title="monotonic-progress")

    # 1. Out-of-order percentages on same instance: 80 -> 20 stays at 80
    assert job.async_work_on_progress(80, text="at 80", force=True) == 80
    assert job.async_work_on_progress(20, text="stale 20", force=True) == 80
    assert job.async_work_progress_pct == 80
    assert job.async_work_progress_text == "at 80"
    job.refresh_from_db()
    assert job.async_work_progress_pct == 80
    assert job.async_work_progress_text == "at 80"

    # 2. Separate instance holding older state cannot overwrite DB backwards
    stale_instance = job_cls.objects.get(pk=job.pk)
    stale_instance.async_work_progress_pct = 0
    stale_instance.async_work_on_progress(25, text="stale 25", force=True)
    job.refresh_from_db()
    assert job.async_work_progress_pct == 80
    assert job.async_work_progress_text == "at 80"

    # 3. Concurrent progress callbacks stay monotonic and settle at the highest value
    conc_job = job_cls.objects.create(title="monotonic-concurrent")
    percentages = [80, 15, 60, 25, 90, 40, 10, 75]
    barrier = threading.Barrier(len(percentages))

    def _report(pct: int) -> int:
        try:
            barrier.wait(timeout=5)
            return conc_job.async_work_on_progress(pct, text=f"pct-{pct}", force=True)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(percentages)) as pool:
        list(pool.map(_report, percentages))

    conc_job.refresh_from_db()
    assert conc_job.async_work_progress_pct == 90

    # 4. New run resets the monotonic floor cleanly back to 0
    conc_job.async_work_start(dispatcher=lambda **_: None)
    assert conc_job.async_work_progress_pct == 0
    assert conc_job.async_work_on_progress(10, text="fresh-10", force=True) == 10
    conc_job.refresh_from_db()
    assert conc_job.async_work_progress_pct == 10
    assert conc_job.async_work_progress_text == "fresh-10"


@pytest.mark.django_db(transaction=True)
def test_round2_p1_self_cancel_preserves_immutable_execution_fence(job_models):
    job_cls, events, behavior = job_models
    job = job_cls.objects.create(title="fence-after-self-cancel")
    a_cancelled, a_resume = threading.Event(), threading.Event()
    b_started, b_release = threading.Event(), threading.Event()
    a_obs: dict[str, Any] = {}

    def _impl(instance: Any, worker_tag: str = "") -> str:
        if worker_tag == "A":
            instance.async_work_on_progress(15, text="A-initial", force=True)
            assert (
                instance.async_work_cancel(
                    reason="self-cancel",
                    terminate=False,
                    revoker=lambda *_, **__: None,
                )
                is True
            )
            a_cancelled.set()
            a_resume.wait(timeout=10)
            a_obs["cancel_requested"] = instance.async_work_is_cancel_requested()
            instance.async_work_on_progress(95, text="old worker", force=True)
            instance.async_work_on_progress(97, text="old worker debounced")
            a_obs["flush_wrote"] = instance.async_work_flush_progress()
            return "A-retired"
        instance.async_work_on_progress(35, text="run B active", force=True)
        b_started.set()
        b_release.wait(timeout=10)
        return "B-done"

    behavior["on_impl"] = _impl
    tid_a = job.async_work_start("A", dispatcher=lambda **_: None)
    thread_a = _spawn_worker_thread(job.pk, tid_a, "pod-old-a", "A")
    assert a_cancelled.wait(timeout=5)

    # Start run B via a separate instance after worker A self-cancelled
    other_instance = job_cls.objects.get(pk=job.pk)
    assert other_instance.async_work_status == AsyncTaskStatus.CANCELLED
    tid_b = other_instance.async_work_start("B", dispatcher=lambda **_: None)
    thread_b = _spawn_worker_thread(job.pk, tid_b, "pod-new-b", "B")
    assert b_started.wait(timeout=5)

    other_instance.refresh_from_db()
    b_snapshot = (
        other_instance.async_work_status,
        other_instance.async_work_task_id,
        other_instance.async_work_run_id,
        other_instance.async_work_claim_token,
        other_instance.async_work_progress_pct,
        other_instance.async_work_progress_text,
        other_instance.async_work_heartbeat_at,
        other_instance.async_work_worker_hostname,
    )

    a_resume.set()
    thread_a.join(timeout=5)
    assert not thread_a.is_alive()
    assert a_obs == {"cancel_requested": True, "flush_wrote": False}
    assert events["completed"] == []

    other_instance.refresh_from_db()
    assert (
        other_instance.async_work_status,
        other_instance.async_work_task_id,
        other_instance.async_work_run_id,
        other_instance.async_work_claim_token,
        other_instance.async_work_progress_pct,
        other_instance.async_work_progress_text,
        other_instance.async_work_heartbeat_at,
        other_instance.async_work_worker_hostname,
    ) == b_snapshot

    b_release.set()
    thread_b.join(timeout=5)
    other_instance.refresh_from_db()
    assert other_instance.async_work_status == AsyncTaskStatus.COMPLETED
    assert events["completed"] == [job.pk]


@pytest.mark.django_db(transaction=True)
def test_round2_p1_continuation_preserves_immutable_execution_fence(job_models):
    job_cls, _, behavior = job_models

    job = job_cls.objects.create(title="fence-after-continue")
    a_continued, a_resume = threading.Event(), threading.Event()
    b_started, b_release = threading.Event(), threading.Event()
    cont_tid_holder: list[str] = []
    a_obs: dict[str, Any] = {}

    def _impl_cont(instance: Any, worker_tag: str = "") -> str:
        if worker_tag == "A":
            instance.async_work_on_progress(20, text="A-batch-1", force=True)
            next_tid = instance.async_work_continue("B", dispatcher=lambda **_: None)
            cont_tid_holder.append(next_tid)
            a_continued.set()
            a_resume.wait(timeout=10)
            a_obs["cancel_requested"] = instance.async_work_is_cancel_requested()
            instance.async_work_on_progress(95, text="old worker cont", force=True)
            a_obs["flush_wrote"] = instance.async_work_flush_progress()
            return "A-retired"
        instance.async_work_on_progress(40, text="B-batch-2", force=True)
        b_started.set()
        b_release.wait(timeout=10)
        return "B-batch-2-done"

    behavior["on_impl"] = _impl_cont
    tid_a = job.async_work_start("A", dispatcher=lambda **_: None)
    thread_a = _spawn_worker_thread(job.pk, tid_a, "pod-cont-a", "A")
    assert a_continued.wait(timeout=5)
    cont_tid = cont_tid_holder[0]

    def _run_successor() -> None:
        try:
            tasks_module._execute_model_async_task(
                "django_ergo",
                "asynctestjob",
                job.pk,
                "work",
                "B",
                execution_context=tasks_module.CeleryExecutionContext(
                    task_id=cont_tid,
                    hostname="pod-cont-b",
                    continuation=True,
                    has_continuation_header=True,
                    called_directly=False,
                ),
            )
        finally:
            connections.close_all()

    thread_b = threading.Thread(target=_run_successor)
    thread_b.start()
    assert b_started.wait(timeout=5)

    job.refresh_from_db()
    b_snapshot = (
        job.async_work_progress_pct,
        job.async_work_progress_text,
        job.async_work_heartbeat_at,
        job.async_work_worker_hostname,
        job.async_work_claim_token,
    )

    a_resume.set()
    thread_a.join(timeout=5)
    assert a_obs == {"cancel_requested": True, "flush_wrote": False}

    job.refresh_from_db()
    assert (
        job.async_work_progress_pct,
        job.async_work_progress_text,
        job.async_work_heartbeat_at,
        job.async_work_worker_hostname,
        job.async_work_claim_token,
    ) == b_snapshot

    b_release.set()
    thread_b.join(timeout=5)
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.COMPLETED


@pytest.mark.django_db(transaction=True)
def test_round2_p1_custom_handoff_preserves_fence_while_authorizing_dispatch(
    job_models,
):
    job_cls, _, behavior = job_models
    job2 = job_cls.objects.create(title="fence-after-custom-handoff")
    captured_worker_a: list[Any] = []
    handoff_next_tids: list[str] = []

    def _impl_handoff(instance: Any, worker_tag: str = "") -> Any:
        if worker_tag == "A":
            captured_worker_a.append(instance)
            instance.async_work_on_progress(25, text="A-handoff", force=True)
            return AsyncTaskContinuation(
                dispatch=lambda: handoff_next_tids.append(
                    instance.async_work_continue("B", dispatcher=lambda **_: None)
                )
            )
        instance.async_work_on_progress(50, text="B-from-handoff", force=True)
        return "B-handoff-ok"

    behavior["on_impl"] = _impl_handoff
    tid_h1 = job2.async_work_start("A", dispatcher=lambda **_: None)
    tasks_module._execute_model_async_task(
        "django_ergo",
        "asynctestjob",
        job2.pk,
        "work",
        "A",
        execution_context=tasks_module.CeleryExecutionContext(
            task_id=tid_h1,
            hostname="pod-handoff-a",
            called_directly=False,
        ),
    )
    assert len(handoff_next_tids) == 1
    assert len(captured_worker_a) == 1
    old_worker_a = captured_worker_a[0]

    assert (
        job_cls.async_work_mark_in_progress(
            job2.pk,
            continuation=True,
            task_id=handoff_next_tids[0],
            worker_hostname="pod-handoff-b",
        )
        is True
    )
    job2.refresh_from_db()
    job2.async_work_on_progress(50, text="B-from-handoff", force=True)
    job2.refresh_from_db()
    b2_snapshot = (
        job2.async_work_progress_pct,
        job2.async_work_progress_text,
        job2.async_work_heartbeat_at,
        job2.async_work_worker_hostname,
    )

    assert old_worker_a.async_work_is_cancel_requested() is True
    old_worker_a.async_work_on_progress(95, text="old handoff worker", force=True)
    job2.refresh_from_db()
    assert (
        job2.async_work_progress_pct,
        job2.async_work_progress_text,
        job2.async_work_heartbeat_at,
        job2.async_work_worker_hostname,
    ) == b2_snapshot


@pytest.mark.django_db(transaction=True)
def test_round2_p2_pending_retry_handoff_recovers_after_worker_loss():
    runs: list[tuple[int, int]] = []
    idem_cls = _make_idempotent_job_model(runs)
    _register_test_models([idem_cls])
    try:
        spec = idem_cls.async_sync_get_spec()
        job = idem_cls.objects.create(title="retry-handoff-loss")
        tid = job.async_sync_start(dispatcher=lambda **_: None)
        assert (
            idem_cls.async_sync_mark_in_progress(
                job.pk,
                task_id=tid,
                worker_hostname="pod-retry-dead",
            )
            is True
        )
        job.refresh_from_db()
        job.async_sync_on_progress(40, text="before-retry", force=True)
        job.refresh_from_db()
        lease = mixin_module.ExecutionLease(
            run_id=job.async_sync_run_id,
            claim_token=job.async_sync_claim_token,
            task_id=tid,
        )
        assert (
            mixin_module._prepare_retry_handoff(
                idem_cls,
                job,
                spec,
                "pod-retry-dead",
                lease,
            )
            is True
        )
        job.refresh_from_db()
        assert job.async_sync_claim_token == "retry_pending:1"

        retry_calls: list[dict[str, Any]] = []

        def _fake_retry(**retry_kwargs: Any) -> Exception:
            retry_calls.append(retry_kwargs)
            return _DeferredRetryError("deferred")

        def _deliver(
            *,
            retries: int = 0,
            lease_deferrals: int = 0,
            hostname: str = "pod-redeliver",
        ) -> Any:
            return tasks_module._execute_model_async_task(
                "django_ergo",
                "idempotentjob",
                job.pk,
                "sync",
                execution_context=tasks_module.CeleryExecutionContext(
                    task_id=tid,
                    hostname=hostname,
                    retries=retries,
                    lease_deferrals=lease_deferrals,
                    app_retries=0,
                    is_eager=False,
                    called_directly=False,
                    continuation=False,
                    retry_fn=_fake_retry,
                ),
            )

        # 1. Active-lease redelivery of original task_id (retries=0) defers instead of dropping
        with pytest.raises(_DeferredRetryError):
            _deliver(retries=0, lease_deferrals=0, hostname="pod-redeliver-1")
        assert runs == []
        assert len(retry_calls) == 1
        assert isinstance(retry_calls[0]["exc"], AsyncTaskLeaseActiveError)
        assert retry_calls[0]["headers"]["django_ergo_lease_deferrals"] == 1
        assert retry_calls[0]["headers"]["django_ergo_app_retries"] == 0

        # Subsequent deferred delivery still defers while lease remains active
        with pytest.raises(_DeferredRetryError):
            _deliver(retries=1, lease_deferrals=1, hostname="pod-redeliver-2")
        assert runs == []
        assert len(retry_calls) == 2

        # 2. Once heartbeat ages past lease_timeout, redelivery (retries=0) reclaims via CAS & runs
        idem_cls.objects.filter(pk=job.pk).update(
            async_sync_heartbeat_at=timezone.now() - timedelta(seconds=30),
        )
        assert (
            _deliver(retries=0, lease_deferrals=0, hostname="pod-reclaim")
            == "resumed-ok"
        )
        assert runs == [(job.pk, 40)]
        job.refresh_from_db()
        assert job.async_sync_status == AsyncTaskStatus.COMPLETED
        assert job.async_sync_worker_hostname == "pod-reclaim"

        # 3. Distinctness check: fresh continuation batch (CLAIM_TOKEN_PENDING) is NOT reclaimed
        cont_job = idem_cls.objects.create(title="fresh-continuation-distinct")
        tid_c1 = cont_job.async_sync_start(dispatcher=lambda **_: None)
        assert idem_cls.async_sync_mark_in_progress(cont_job.pk, task_id=tid_c1) is True
        cont_job.refresh_from_db()
        tid_c2 = cont_job.async_sync_continue(dispatcher=lambda **_: None)
        idem_cls.objects.filter(pk=cont_job.pk).update(
            async_sync_heartbeat_at=timezone.now() - timedelta(seconds=30),
        )
        assert (
            tasks_module._execute_model_async_task(
                "django_ergo",
                "idempotentjob",
                cont_job.pk,
                "sync",
                execution_context=tasks_module.CeleryExecutionContext(
                    task_id=tid_c2,
                    hostname="pod-wrong-mode",
                    retries=0,
                    is_eager=False,
                    called_directly=False,
                    continuation=False,
                    retry_fn=_fake_retry,
                ),
            )
            is None
        )
        cont_job.refresh_from_db()
        assert cont_job.async_sync_claim_token == "pending"
    finally:
        _cleanup_test_models([idem_cls], [(idem_cls, "sync")])


def _invoke_bound_idempotent_delivery(  # noqa: PLR0913 - explicit Celery delivery harness
    model_name: str,
    pk: Any,
    task_id: str,
    *,
    retries: int,
    headers: dict[str, Any],
    scheduled_calls: list[dict[str, Any]],
    hostname: str = "pod-redelivery",
) -> Any:
    run_model_async_task_idempotent.push_request(
        id=task_id,
        hostname=hostname,
        retries=retries,
        is_eager=False,
        called_directly=False,
        headers=headers,
        args=("django_ergo", model_name, pk, "sync"),
        kwargs={},
    )
    try:
        with patch.object(
            run_model_async_task_idempotent,
            "apply_async",
            side_effect=lambda *a, **kw: scheduled_calls.append(kw),
        ):
            return run_model_async_task_idempotent.run(
                "django_ergo",
                model_name,
                pk,
                "sync",
            )
    finally:
        run_model_async_task_idempotent.pop_request()


def _make_retryable_idempotent_job_model(
    attempt_events: list[int],
    fail_before_success: dict[str, int],
    *,
    on_attempt: Any = None,
) -> type[models.Model]:
    class RetryableIdempotentJob(
        make_async_task_mixin(
            "sync",
            preset=AsyncTaskPreset.IDEMPOTENT,
            max_retries=2,
            retry_on=(ConnectionError,),
            lease_timeout=10.0,
        ),
        models.Model,
    ):
        title = models.CharField(max_length=64, default="idem-retry")

        class Meta:
            app_label = "django_ergo"

        def __str__(self) -> str:
            return self.title

        def async_sync_run_async_impl(self) -> str:
            attempt_num = len(attempt_events) + 1
            attempt_events.append(attempt_num)
            if callable(on_attempt):
                on_attempt(self, attempt_num)
            if fail_before_success["remaining"] > 0:
                fail_before_success["remaining"] -= 1
                msg = "transient upstream error"
                raise ConnectionError(msg)
            return "recovered-after-deferrals"

    return RetryableIdempotentJob


@pytest.mark.django_db(transaction=True)
def test_round2_p2_real_celery_bound_task_deferrals_exceed_default_max_retries():
    assert run_model_async_task_idempotent.max_retries is None

    attempt_events: list[int] = []
    fail_before_success = {"remaining": 2}
    model_cls = _make_retryable_idempotent_job_model(
        attempt_events,
        fail_before_success,
    )
    _register_test_models([model_cls])
    try:
        job = model_cls.objects.create(title="real-bound-deferrals")
        tid = job.async_sync_start(dispatcher=lambda **_: None)
        assert (
            model_cls.async_sync_mark_in_progress(
                job.pk,
                task_id=tid,
                worker_hostname="pod-live-owner",
            )
            is True
        )

        current_retries = 0
        current_headers: dict[str, Any] = {}
        scheduled_calls: list[dict[str, Any]] = []

        # 5 actual bound-task deferrals (retries=0..4, crossing Celery's default 3)
        for expected_deferral in range(1, 6):
            with pytest.raises(CeleryRetry):
                _invoke_bound_idempotent_delivery(
                    "retryableidempotentjob",
                    job.pk,
                    tid,
                    retries=current_retries,
                    headers=current_headers,
                    scheduled_calls=scheduled_calls,
                )
            assert len(scheduled_calls) == expected_deferral
            last_call = scheduled_calls[-1]
            assert last_call["retries"] == expected_deferral
            assert (
                last_call["headers"]["django_ergo_lease_deferrals"] == expected_deferral
            )
            assert last_call["headers"]["django_ergo_app_retries"] == 0
            current_retries = last_call["retries"]
            current_headers = dict(last_call["headers"])

        assert attempt_events == []

        # After lease expiry, full spec.max_retries=2 application retries still succeed
        model_cls.objects.filter(pk=job.pk).update(
            async_sync_heartbeat_at=timezone.now() - timedelta(seconds=30),
        )
        for expected_app_retry in (1, 2):
            with pytest.raises(CeleryRetry):
                _invoke_bound_idempotent_delivery(
                    "retryableidempotentjob",
                    job.pk,
                    tid,
                    retries=current_retries,
                    headers=current_headers,
                    scheduled_calls=scheduled_calls,
                )
            last_call = scheduled_calls[-1]
            assert last_call["retries"] == 5 + expected_app_retry
            assert last_call["headers"]["django_ergo_lease_deferrals"] == 5
            assert last_call["headers"]["django_ergo_app_retries"] == expected_app_retry
            current_retries = last_call["retries"]
            current_headers = dict(last_call["headers"])

        result = _invoke_bound_idempotent_delivery(
            "retryableidempotentjob",
            job.pk,
            tid,
            retries=current_retries,
            headers=current_headers,
            scheduled_calls=scheduled_calls,
        )
        assert result == "recovered-after-deferrals"
        assert attempt_events == [1, 2, 3]
        job.refresh_from_db()
        assert job.async_sync_status == AsyncTaskStatus.COMPLETED
    finally:
        _cleanup_test_models([model_cls], [(model_cls, "sync")])


@pytest.mark.django_db(transaction=True)
def test_round2_p2_app_retry_exhaustion_after_prior_lease_deferrals():
    attempt_events: list[int] = []
    fail_before_success = {"remaining": 10}
    model_cls = _make_retryable_idempotent_job_model(
        attempt_events,
        fail_before_success,
    )
    _register_test_models([model_cls])
    try:
        job = model_cls.objects.create(title="exhaust-after-defer")
        tid = job.async_sync_start(dispatcher=lambda **_: None)
        assert model_cls.async_sync_mark_in_progress(job.pk, task_id=tid) is True
        model_cls.objects.filter(pk=job.pk).update(
            async_sync_heartbeat_at=timezone.now() - timedelta(seconds=30),
        )

        scheduled_calls: list[dict[str, Any]] = []
        current_retries = 4
        current_headers: dict[str, Any] = {
            "django_ergo_lease_deferrals": 4,
            "django_ergo_app_retries": 0,
        }
        for expected_app_retry in (1, 2):
            with pytest.raises(CeleryRetry):
                _invoke_bound_idempotent_delivery(
                    "retryableidempotentjob",
                    job.pk,
                    tid,
                    retries=current_retries,
                    headers=current_headers,
                    scheduled_calls=scheduled_calls,
                    hostname="pod-ex",
                )
            last_call = scheduled_calls[-1]
            assert last_call["headers"]["django_ergo_app_retries"] == expected_app_retry
            current_retries = last_call["retries"]
            current_headers = dict(last_call["headers"])

        with pytest.raises(ConnectionError, match="transient upstream error"):
            _invoke_bound_idempotent_delivery(
                "retryableidempotentjob",
                job.pk,
                tid,
                retries=current_retries,
                headers=current_headers,
                scheduled_calls=scheduled_calls,
                hostname="pod-ex",
            )

        assert attempt_events == [1, 2, 3]
        job.refresh_from_db()
        assert job.async_sync_status == AsyncTaskStatus.FAILED
        assert job.async_sync_error == "transient upstream error"
    finally:
        _cleanup_test_models([model_cls], [(model_cls, "sync")])


class _WorkerLostCrash(BaseException):
    """Simulates abrupt worker loss (SIGKILL/OOM) bypassing Exception handlers."""


@pytest.mark.django_db(transaction=True)
def test_round3_p1_stale_execution_cannot_cancel_revoke_or_reset_successor(
    job_models,
):
    job_cls, events, behavior = job_models
    job = job_cls.objects.create(title="stale-cancel-reset-after-continue")
    captured_old: list[Any] = []
    cont_tid_holder: list[str] = []

    def _impl(instance: Any, worker_tag: str = "") -> str:
        if worker_tag == "A":
            captured_old.append(instance)
            next_tid = instance.async_work_continue("B", dispatcher=lambda **_: None)
            cont_tid_holder.append(next_tid)
            return "A-handed-off"
        return "B-finished"

    behavior["on_impl"] = _impl
    tid_a = job.async_work_start("A", dispatcher=lambda **_: None)
    tasks_module._execute_model_async_task(
        "django_ergo",
        "asynctestjob",
        job.pk,
        "work",
        "A",
        execution_context=tasks_module.CeleryExecutionContext(
            task_id=tid_a,
            hostname="pod-a",
            called_directly=False,
        ),
    )
    assert len(captured_old) == 1
    assert len(cont_tid_holder) == 1
    old = captured_old[0]
    cont_tid = cont_tid_holder[0]

    # Successor claims IN_PROGRESS with its own task_id and owner token
    assert (
        job_cls.async_work_mark_in_progress(
            job.pk,
            continuation=True,
            task_id=cont_tid,
            worker_hostname="pod-b",
        )
        is True
    )
    job.refresh_from_db()
    successor_snapshot = (
        job.async_work_status,
        job.async_work_task_id,
        job.async_work_run_id,
        job.async_work_claim_token,
        job.async_work_worker_hostname,
    )
    assert successor_snapshot[0] == AsyncTaskStatus.IN_PROGRESS
    assert successor_snapshot[1] == cont_tid

    # Stale worker sees cancel_requested == True, but cancel & reset MUST be fenced
    assert old.async_work_is_cancel_requested() is True
    revoked: list[tuple[str, bool, str]] = []
    assert (
        old.async_work_cancel(
            reason="stale-worker-cancel",
            terminate=False,
            revoker=lambda tid, **kw: revoked.append(
                (tid, kw["terminate"], kw["signal"])
            ),
        )
        is False
    )
    assert revoked == []
    assert events["cancelled"] == []

    job.refresh_from_db()
    assert (
        job.async_work_status,
        job.async_work_task_id,
        job.async_work_run_id,
        job.async_work_claim_token,
        job.async_work_worker_hostname,
    ) == successor_snapshot

    assert old.async_work_reset() is False
    job.refresh_from_db()
    assert (
        job.async_work_status,
        job.async_work_task_id,
        job.async_work_run_id,
        job.async_work_claim_token,
        job.async_work_worker_hostname,
    ) == successor_snapshot

    # Even after successor finishes and reaches terminal COMPLETED, stale old.reset() refuses
    job_cls.objects.filter(pk=job.pk).update(
        async_work_status=AsyncTaskStatus.COMPLETED,
        async_work_claim_token="",
        async_work_completed_at=timezone.now(),
    )
    assert old.async_work_reset() is False
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.COMPLETED
    assert job.async_work_task_id == cont_tid

    # Fresh external instance (no active lease) can still reset cleanly
    fresh = job_cls.objects.get(pk=job.pk)
    assert fresh.async_work_reset() is True
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.PENDING
    assert job.async_work_task_id is None
    assert job.async_work_claim_token == ""


@pytest.mark.django_db(transaction=True)
def test_round3_p1_active_self_cancel_and_external_control_preserve_semantics(
    job_models,
):
    job_cls, events, behavior = job_models
    job = job_cls.objects.create(title="self-cancel-and-external")
    captured_a: list[Any] = []
    revoked: list[str] = []

    def _self_cancel_impl(instance: Any, tag: str = "") -> str:
        if tag == "A":
            captured_a.append(instance)
            assert (
                instance.async_work_cancel(
                    reason="self-stop",
                    terminate=False,
                    revoker=lambda tid, **_: revoked.append(tid),
                )
                is True
            )
            return "A-self-cancelled"
        return "B-ok"

    behavior["on_impl"] = _self_cancel_impl
    tid_a = job.async_work_start("A", dispatcher=lambda **_: None)
    tasks_module._execute_model_async_task(
        "django_ergo",
        "asynctestjob",
        job.pk,
        "work",
        "A",
        execution_context=tasks_module.CeleryExecutionContext(
            task_id=tid_a,
            hostname="pod-a",
            called_directly=False,
        ),
    )
    assert revoked == [tid_a]
    assert events["cancelled"] == [(job.pk, "self-stop")]
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.CANCELLED

    # Start successor run B; stale worker A cannot cancel or reset run B
    external = job_cls.objects.get(pk=job.pk)
    tid_b = external.async_work_start("B", dispatcher=lambda **_: None)
    assert (
        job_cls.async_work_mark_in_progress(
            job.pk,
            task_id=tid_b,
            worker_hostname="pod-b",
        )
        is True
    )
    old_a = captured_a[0]
    assert (
        old_a.async_work_cancel(
            reason="stale-a",
            terminate=False,
            revoker=lambda tid, **_: revoked.append(tid),
        )
        is False
    )
    assert old_a.async_work_reset() is False
    assert revoked == [tid_a]
    job.refresh_from_db()
    assert (job.async_work_status, job.async_work_task_id) == (
        AsyncTaskStatus.IN_PROGRESS,
        tid_b,
    )

    # Fresh external instance cancels run B and revokes tid_b, then resets cleanly
    fresh_ops = job_cls.objects.get(pk=job.pk)
    assert (
        fresh_ops.async_work_cancel(
            reason="ops-stop",
            terminate=False,
            revoker=lambda tid, **_: revoked.append(tid),
        )
        is True
    )
    assert revoked == [tid_a, tid_b]
    job.refresh_from_db()
    assert (job.async_work_status, job.async_work_error) == (
        AsyncTaskStatus.CANCELLED,
        "ops-stop",
    )

    assert fresh_ops.async_work_reset() is True
    job.refresh_from_db()
    assert (job.async_work_status, job.async_work_task_id) == (
        AsyncTaskStatus.PENDING,
        None,
    )


@pytest.mark.django_db(transaction=True)
def test_round3_p1_stale_custom_handoff_cannot_cancel_or_reset_successor(
    job_models,
):
    job_cls, _, behavior = job_models
    handoff_job = job_cls.objects.create(title="stale-after-custom-handoff")
    captured_h: list[Any] = []
    handoff_tids: list[str] = []

    def _handoff_impl(instance: Any) -> Any:
        captured_h.append(instance)
        return AsyncTaskContinuation(
            dispatch=lambda: handoff_tids.append(
                instance.async_work_continue(dispatcher=lambda **_: None)
            )
        )

    behavior["on_impl"] = _handoff_impl
    tid_h1 = handoff_job.async_work_start(dispatcher=lambda **_: None)
    tasks_module._execute_model_async_task(
        "django_ergo",
        "asynctestjob",
        handoff_job.pk,
        "work",
        execution_context=tasks_module.CeleryExecutionContext(
            task_id=tid_h1,
            hostname="pod-h1",
            called_directly=False,
        ),
    )
    tid_h2 = handoff_tids[0]
    assert (
        job_cls.async_work_mark_in_progress(
            handoff_job.pk,
            continuation=True,
            task_id=tid_h2,
            worker_hostname="pod-h2",
        )
        is True
    )
    handoff_revoked: list[str] = []
    old_h = captured_h[0]
    assert old_h.async_work_is_cancel_requested() is True
    assert (
        old_h.async_work_cancel(
            terminate=False,
            revoker=lambda tid, **_: handoff_revoked.append(tid),
        )
        is False
    )
    assert old_h.async_work_reset() is False
    assert handoff_revoked == []
    handoff_job.refresh_from_db()
    assert (handoff_job.async_work_status, handoff_job.async_work_task_id) == (
        AsyncTaskStatus.IN_PROGRESS,
        tid_h2,
    )


def _deliver_retryable_sync_original(
    pk: Any,
    task_id: str,
    hostname: str,
    retry_fn: Any,
) -> Any:
    return tasks_module._execute_model_async_task(
        "django_ergo",
        "retryableidempotentjob",
        pk,
        "sync",
        execution_context=tasks_module.CeleryExecutionContext(
            task_id=task_id,
            hostname=hostname,
            retries=0,
            lease_deferrals=0,
            app_retries=0,
            is_eager=False,
            called_directly=False,
            continuation=False,
            retry_fn=retry_fn,
        ),
    )


@pytest.mark.django_db(transaction=True)
def test_round3_p2_retry_budget_capped_across_repeated_pre_publication_crashes():
    attempt_events: list[int] = []
    fail_before_success = {"remaining": 10}
    model_cls = _make_retryable_idempotent_job_model(
        attempt_events,
        fail_before_success,
    )
    _register_test_models([model_cls])
    try:
        job = model_cls.objects.create(title="pre-publish-crash-budget")
        tid = job.async_sync_start(dispatcher=lambda **_: None)
        retry_calls: list[dict[str, Any]] = []

        def _crash_before_publish(**retry_kwargs: Any) -> Any:
            retry_calls.append(retry_kwargs)
            msg = "worker died before broker publish"
            raise _WorkerLostCrash(msg)

        # Attempt 1 (initial): persists retry_pending:1 then crashes before publish
        with pytest.raises(_WorkerLostCrash):
            _deliver_retryable_sync_original(
                job.pk, tid, "pod-crash-1", _crash_before_publish
            )
        job.refresh_from_db()
        assert (job.async_sync_status, job.async_sync_claim_token) == (
            AsyncTaskStatus.IN_PROGRESS,
            "retry_pending:1",
        )
        assert retry_calls[-1]["headers"]["django_ergo_app_retries"] == 1

        # Attempt 2 (expired-lease reclaim with stale app_retries=0): advances to retry_pending:2
        model_cls.objects.filter(pk=job.pk).update(
            async_sync_heartbeat_at=timezone.now() - timedelta(seconds=30),
        )
        with pytest.raises(_WorkerLostCrash):
            _deliver_retryable_sync_original(
                job.pk, tid, "pod-crash-2", _crash_before_publish
            )
        job.refresh_from_db()
        assert (job.async_sync_status, job.async_sync_claim_token) == (
            AsyncTaskStatus.IN_PROGRESS,
            "retry_pending:2",
        )
        assert retry_calls[-1]["headers"]["django_ergo_app_retries"] == 2

        # Attempt 3 (expired-lease reclaim with stale app_retries=0): exhausts budget -> FAILED
        model_cls.objects.filter(pk=job.pk).update(
            async_sync_heartbeat_at=timezone.now() - timedelta(seconds=30),
        )
        with pytest.raises(ConnectionError, match="transient upstream error"):
            _deliver_retryable_sync_original(
                job.pk, tid, "pod-crash-3", _crash_before_publish
            )
        job.refresh_from_db()
        assert (
            job.async_sync_status,
            job.async_sync_claim_token,
            job.async_sync_error,
        ) == (AsyncTaskStatus.FAILED, "", "transient upstream error")
        assert attempt_events == [1, 2, 3]
        assert len(retry_calls) == 2

        # Subsequent redelivery of original message does NOT run a 4th attempt
        assert (
            _deliver_retryable_sync_original(
                job.pk, tid, "pod-crash-4", _crash_before_publish
            )
            is None
        )
        assert attempt_events == [1, 2, 3]
    finally:
        _cleanup_test_models([model_cls], [(model_cls, "sync")])


@pytest.mark.django_db(transaction=True)
def test_round3_p2_mid_run_crash_after_reclaim_preserves_durable_retry_generation():
    attempt_events: list[int] = []
    fail_before_success = {"remaining": 10}
    observed_tokens: list[str] = []

    def _on_attempt(instance: Any, attempt_num: int) -> None:
        observed_tokens.append(instance.async_sync_claim_token)
        if attempt_num == 2:
            # Crash mid-execution after reclaiming retry_pending:1, before _prepare_retry_handoff
            msg = "mid-run crash during recovered attempt"
            raise _WorkerLostCrash(msg)

    model_cls = _make_retryable_idempotent_job_model(
        attempt_events,
        fail_before_success,
        on_attempt=_on_attempt,
    )
    _register_test_models([model_cls])
    try:
        job = model_cls.objects.create(title="mid-run-crash-preserves-gen")
        tid = job.async_sync_start(dispatcher=lambda **_: None)

        def _crash_before_publish(**_: Any) -> Any:
            msg = "pre-publish crash"
            raise _WorkerLostCrash(msg)

        # 1. Attempt 1 fails -> writes retry_pending:1 -> crashes before publish
        with pytest.raises(_WorkerLostCrash, match="pre-publish crash"):
            _deliver_retryable_sync_original(
                job.pk, tid, "pod-1", _crash_before_publish
            )
        job.refresh_from_db()
        assert job.async_sync_claim_token == "retry_pending:1"

        # 2. Lease expires -> Attempt 2 reclaims retry_pending:1 (owner:1:...) and crashes mid-run
        model_cls.objects.filter(pk=job.pk).update(
            async_sync_heartbeat_at=timezone.now() - timedelta(seconds=30),
        )
        with pytest.raises(_WorkerLostCrash, match="mid-run crash"):
            _deliver_retryable_sync_original(
                job.pk, tid, "pod-2", _crash_before_publish
            )
        job.refresh_from_db()
        assert job.async_sync_status == AsyncTaskStatus.IN_PROGRESS
        assert job.async_sync_claim_token.startswith("owner:1:")
        mid_crash_token = job.async_sync_claim_token

        # 3. Lease expires -> Attempt 3 reclaims owner:1:... preserving generation >= 1
        #    When ConnectionError is raised, it advances directly to retry_pending:2 (NOT 1!)
        model_cls.objects.filter(pk=job.pk).update(
            async_sync_heartbeat_at=timezone.now() - timedelta(seconds=30),
        )
        scheduled_calls: list[dict[str, Any]] = []
        with pytest.raises(CeleryRetry):
            _invoke_bound_idempotent_delivery(
                "retryableidempotentjob",
                job.pk,
                tid,
                retries=0,
                headers={},
                scheduled_calls=scheduled_calls,
                hostname="pod-3",
            )
        job.refresh_from_db()
        assert job.async_sync_claim_token == "retry_pending:2"
        assert observed_tokens[2].startswith("owner:1:")
        assert observed_tokens[2] != mid_crash_token
        published = scheduled_calls[-1]
        assert published["headers"]["django_ergo_app_retries"] == 2

        # 4. Published retry #2 claims retry_pending:2 -> exhausts budget -> FAILED
        with pytest.raises(ConnectionError, match="transient upstream error"):
            _invoke_bound_idempotent_delivery(
                "retryableidempotentjob",
                job.pk,
                tid,
                retries=published["retries"],
                headers=dict(published["headers"]),
                scheduled_calls=scheduled_calls,
                hostname="pod-4",
            )
        job.refresh_from_db()
        assert (job.async_sync_status, job.async_sync_claim_token) == (
            AsyncTaskStatus.FAILED,
            "",
        )
        assert observed_tokens[3].startswith("owner:2:")
        assert len(scheduled_calls) == 1
    finally:
        _cleanup_test_models([model_cls], [(model_cls, "sync")])


def _work_field_snapshot(job_cls: type[Any], pk: Any) -> dict[str, Any]:
    spec = job_cls.async_work_get_spec()
    row = job_cls.objects.get(pk=pk)
    return {field: getattr(row, field) for field in spec.all_fields}


def _assert_stale_start_fenced(
    stale_instance: Any,
    job_cls: type[Any],
    pk: Any,
) -> None:
    expected = _work_field_snapshot(job_cls, pk)
    dispatched: list[dict[str, Any]] = []

    def _record_dispatch(**call: Any) -> None:
        dispatched.append(call)

    for do_refresh in (False, True):
        if do_refresh:
            stale_instance.refresh_from_db()
        for force in (True, False):
            for use_on_commit in (True, False):
                with pytest.raises(AsyncTaskInvalidStateError):
                    stale_instance.async_work_start(
                        "stale-attempt",
                        force=force,
                        use_on_commit=use_on_commit,
                        dispatcher=_record_dispatch,
                    )
                assert dispatched == []
                assert _work_field_snapshot(job_cls, pk) == expected


@pytest.mark.django_db(transaction=True)
def test_round4_p1_stale_worker_cannot_start_after_continuation_handoff(
    job_models,
):
    job_cls, events, behavior = job_models
    job = job_cls.objects.create(title="stale-start-after-continuation")
    captured_old: list[Any] = []
    cont_tid_holder: list[str] = []
    b_entered = threading.Event()
    b_release = threading.Event()

    def _impl(instance: Any, tag: str = "") -> str:
        if tag == "A":
            captured_old.append(instance)
            next_tid = instance.async_work_continue("B", dispatcher=lambda **_: None)
            cont_tid_holder.append(next_tid)
            return "A-handed-off"
        instance.async_work_on_progress(60, text="B-running", force=True)
        b_entered.set()
        b_release.wait(timeout=10)
        return "B-done"

    behavior["on_impl"] = _impl
    tid_a = job.async_work_start("A", dispatcher=lambda **_: None)
    tasks_module._execute_model_async_task(
        "django_ergo",
        "asynctestjob",
        job.pk,
        "work",
        "A",
        execution_context=tasks_module.CeleryExecutionContext(
            task_id=tid_a,
            hostname="pod-a",
            called_directly=False,
        ),
    )
    old = captured_old[0]
    cont_tid = cont_tid_holder[0]

    # 1. Successor awaiting continuation delivery (claim_token == "pending"):
    #    stale worker start(force=True/False) with or without refresh_from_db() is fenced
    job.refresh_from_db()
    assert (
        job.async_work_status,
        job.async_work_task_id,
        job.async_work_claim_token,
    ) == (AsyncTaskStatus.IN_PROGRESS, cont_tid, "pending")
    _assert_stale_start_fenced(old, job_cls, job.pk)

    # 2. Successor claims continuation and runs IN_PROGRESS:
    #    stale worker start(force=True/False) with or without refresh_from_db() is fenced
    def _run_successor() -> Any:
        try:
            return tasks_module._execute_model_async_task(
                "django_ergo",
                "asynctestjob",
                job.pk,
                "work",
                "B",
                execution_context=tasks_module.CeleryExecutionContext(
                    task_id=cont_tid,
                    hostname="pod-b",
                    continuation=True,
                    has_continuation_header=True,
                    called_directly=False,
                ),
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_run_successor)
        try:
            assert b_entered.wait(timeout=5)
            job.refresh_from_db()
            assert job.async_work_status == AsyncTaskStatus.IN_PROGRESS
            assert job.async_work_task_id == cont_tid
            assert job.async_work_claim_token.startswith("owner:")
            assert job.async_work_worker_hostname == "pod-b"

            _assert_stale_start_fenced(old, job_cls, job.pk)
        finally:
            b_release.set()
        assert future.result(timeout=5) == "B-done"

    job.refresh_from_db()
    assert (job.async_work_status, job.async_work_task_id) == (
        AsyncTaskStatus.COMPLETED,
        cont_tid,
    )
    assert events["completed"] == [job.pk]


@pytest.mark.django_db(transaction=True)
def test_round4_p1_stale_worker_cannot_start_after_terminal_or_reset_and_operator_can(
    job_models,
):
    job_cls, _, behavior = job_models
    job = job_cls.objects.create(title="stale-start-terminal-and-ops")
    captured_old: list[Any] = []
    handoff_tids: list[str] = []

    def _handoff_impl(instance: Any) -> Any:
        captured_old.append(instance)
        return AsyncTaskContinuation(
            dispatch=lambda: handoff_tids.append(
                instance.async_work_continue(dispatcher=lambda **_: None)
            )
        )

    behavior["on_impl"] = _handoff_impl
    tid_a = job.async_work_start(dispatcher=lambda **_: None)
    tasks_module._execute_model_async_task(
        "django_ergo",
        "asynctestjob",
        job.pk,
        "work",
        execution_context=tasks_module.CeleryExecutionContext(
            task_id=tid_a,
            hostname="pod-a",
            called_directly=False,
        ),
    )
    old = captured_old[0]
    cont_tid = handoff_tids[0]

    # Fenced while custom-handoff successor is awaiting delivery
    _assert_stale_start_fenced(old, job_cls, job.pk)

    # Fenced across COMPLETED, FAILED, CANCELLED, TIMED_OUT, and reset PENDING
    for target_status in (
        AsyncTaskStatus.COMPLETED,
        AsyncTaskStatus.FAILED,
        AsyncTaskStatus.CANCELLED,
        AsyncTaskStatus.TIMED_OUT,
    ):
        job_cls.objects.filter(pk=job.pk).update(
            async_work_status=target_status,
            async_work_claim_token="",
            async_work_completed_at=timezone.now(),
        )
        _assert_stale_start_fenced(old, job_cls, job.pk)

    fresh_reset = job_cls.objects.get(pk=job.pk)
    assert fresh_reset.async_work_reset() is True
    _assert_stale_start_fenced(old, job_cls, job.pk)

    # Fresh operator instance (no execution lease) starts normally and force-starts over IN_PROGRESS
    ops_dispatched: list[str] = []
    fresh_ops = job_cls.objects.get(pk=job.pk)
    ops_tid_1 = fresh_ops.async_work_start(
        "ops-normal",
        dispatcher=lambda **call: ops_dispatched.append(call["task_id"]),
    )
    assert ops_dispatched == [ops_tid_1]
    assert (
        job_cls.async_work_mark_in_progress(
            job.pk,
            task_id=ops_tid_1,
            worker_hostname="pod-ops-1",
        )
        is True
    )
    fresh_ops_force = job_cls.objects.get(pk=job.pk)
    ops_tid_2 = fresh_ops_force.async_work_start(
        "ops-force",
        force=True,
        dispatcher=lambda **call: ops_dispatched.append(call["task_id"]),
    )
    assert ops_tid_2 not in (tid_a, cont_tid, ops_tid_1)
    assert ops_dispatched == [ops_tid_1, ops_tid_2]
    job.refresh_from_db()
    assert (
        job.async_work_status,
        job.async_work_task_id,
        job.async_work_claim_token,
    ) == (AsyncTaskStatus.QUEUED, ops_tid_2, "")


def _assert_post_self_requeue_in_impl_fenced(
    instance: Any,
    dispatched: list[dict[str, Any]],
    revoked: list[str],
) -> dict[str, Any]:
    obs = {
        "cancel_req_after": instance.async_work_is_cancel_requested(),
        "cancel_after": instance.async_work_cancel(
            reason="stale-cancel",
            terminate=False,
            revoker=lambda tid, **_: revoked.append(tid),
        ),
        "reset_after": instance.async_work_reset(),
    }
    with pytest.raises(AsyncTaskInvalidStateError):
        instance.async_work_start(
            "double-force",
            force=True,
            dispatcher=lambda **call: dispatched.append(call),
        )
    with pytest.raises(AsyncTaskInvalidStateError):
        instance.async_work_start(
            "stale-start",
            force=False,
            dispatcher=lambda **call: dispatched.append(call),
        )
    with pytest.raises(AsyncTaskInvalidStateError):
        instance.async_work_continue(
            "stale-cont",
            dispatcher=lambda **call: dispatched.append(call),
        )
    instance.async_work_on_progress(88, text="stale-progress", force=True)
    return obs


@pytest.mark.django_db(transaction=True)
def test_round4_p1_active_worker_self_force_start_and_subsequent_fencing(
    job_models,
):
    job_cls, events, behavior = job_models
    job = job_cls.objects.create(title="active-self-force-start")
    captured_a: list[Any] = []
    dispatched: list[dict[str, Any]] = []
    strict_dispatched: list[str] = []
    revoked: list[str] = []
    obs: dict[str, Any] = {}

    def _impl(instance: Any, tag: str = "") -> str:
        if tag != "A":
            return "B-replacement-complete"
        captured_a.append(instance)
        obs["run_id_a"] = instance.async_work_run_id

        # Different task mixin on the same model instance is NOT blocked by work's lease
        obs["strict_tid"] = instance.async_strict_start(
            dispatcher=lambda **call: strict_dispatched.append(call["task_id"]),
        )

        # Active worker calling start(force=False) raises AlreadyRunningError with no dispatch
        with pytest.raises(AsyncTaskAlreadyRunningError):
            instance.async_work_start(
                "no-force",
                force=False,
                dispatcher=lambda **call: dispatched.append(call),
            )
        assert dispatched == []

        # Active worker holding live lease force-requeues itself cleanly
        obs["replacement_tid"] = instance.async_work_start(
            "B",
            force=True,
            dispatcher=lambda **call: dispatched.append(call),
        )
        obs.update(
            _assert_post_self_requeue_in_impl_fenced(instance, dispatched, revoked)
        )
        return "A-returned-after-self-requeue"

    behavior["on_impl"] = _impl
    tid_a = job.async_work_start("A", dispatcher=lambda **_: None)
    tasks_module._execute_model_async_task(
        "django_ergo",
        "asynctestjob",
        job.pk,
        "work",
        "A",
        execution_context=tasks_module.CeleryExecutionContext(
            task_id=tid_a,
            hostname="pod-a",
            called_directly=False,
        ),
    )

    replacement_tid = obs["replacement_tid"]
    assert replacement_tid != tid_a
    assert strict_dispatched == [obs["strict_tid"]]
    assert [call["task_id"] for call in dispatched] == [replacement_tid]
    assert (obs["cancel_req_after"], obs["cancel_after"], obs["reset_after"]) == (
        True,
        False,
        False,
    )
    assert (revoked, events["completed"], events["cancelled"]) == ([], [], [])

    # Replacement row remained cleanly QUEUED (A's return did not finalize COMPLETED)
    job.refresh_from_db()
    assert (
        job.async_work_status,
        job.async_work_task_id,
        job.async_work_claim_token,
        job.async_work_progress_pct,
    ) == (AsyncTaskStatus.QUEUED, replacement_tid, "", 0)
    assert job.async_work_run_id != obs["run_id_a"]

    # Retained stale worker instance A remains fenced (before and after refresh_from_db)
    old_a = captured_a[0]
    _assert_stale_start_fenced(old_a, job_cls, job.pk)
    assert (
        old_a.async_work_cancel(
            reason="post-return-stale",
            terminate=False,
            revoker=lambda tid, **_: revoked.append(tid),
        )
        is False
    )
    assert old_a.async_work_reset() is False
    assert revoked == []

    # Replacement run claims and completes cleanly
    result = tasks_module._execute_model_async_task(
        "django_ergo",
        "asynctestjob",
        job.pk,
        "work",
        "B",
        execution_context=tasks_module.CeleryExecutionContext(
            task_id=replacement_tid,
            hostname="pod-b",
            called_directly=False,
        ),
    )
    assert result == "B-replacement-complete"
    job.refresh_from_db()
    assert (job.async_work_status, job.async_work_task_id) == (
        AsyncTaskStatus.COMPLETED,
        replacement_tid,
    )
    assert events["completed"] == [job.pk]

    # Even after replacement completes, stale worker A remains completely fenced
    _assert_stale_start_fenced(old_a, job_cls, job.pk)
    assert old_a.async_work_reset() is False
