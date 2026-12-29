"""Comprehensive tests for django_ergo.async_tasks."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from celery import current_app
from django.apps import apps
from django.apps.registry import Apps
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.db import connection
from django.db import models
from django.db import transaction
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.questioner import MigrationQuestioner
from django.db.migrations.state import ModelState
from django.db.migrations.state import ProjectState
from django.test import RequestFactory
from django.utils import timezone

from django_ergo.async_tasks import TERMINAL_STATUSES
from django_ergo.async_tasks import AsyncTaskAlreadyRunningError
from django_ergo.async_tasks import AsyncTaskContinuation
from django_ergo.async_tasks import AsyncTaskError
from django_ergo.async_tasks import AsyncTaskInvalidStateError
from django_ergo.async_tasks import AsyncTaskStatus
from django_ergo.async_tasks import get_registered_async_tasks
from django_ergo.async_tasks import make_async_task_admin_mixin
from django_ergo.async_tasks import make_async_task_mixin
from django_ergo.async_tasks import reap_all_stale_tasks
from django_ergo.async_tasks import reap_stale_async_tasks
from django_ergo.async_tasks import reap_stale_tasks
from django_ergo.async_tasks import run_model_async_task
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


def _build_job_model(
    events: dict[str, list[Any]],
    behavior: dict[str, Any],
) -> type[models.Model]:
    class AsyncTestJob(
        make_async_task_mixin("work"),
        make_async_task_mixin("strict", allow_restart=False),
        make_async_task_mixin("heartbeat", heartbeat_interval=0.04),
        models.Model,
    ):
        title = models.CharField(max_length=200, default="job")
        output = models.TextField(blank=True, default="")

        class Meta:
            app_label = "django_ergo"

        def __str__(self) -> str:
            return self.title

        def async_work_classify_exception(self, exc: Exception) -> str:
            return (
                AsyncTaskStatus.TIMED_OUT
                if isinstance(exc, TimeoutError)
                else AsyncTaskStatus.FAILED
            )

        def async_work_run_async_impl(self, *args: Any, **kwargs: Any) -> Any:
            return _default_work_impl(self, events, behavior, args, kwargs)

        def async_work_on_complete(self) -> None:
            events["completed"].append(self.pk)

        def async_work_on_cancelled(self, reason: str) -> None:
            events["cancelled"].append((self.pk, reason))

        def async_work_on_reaped(self, reason: str) -> None:
            events["reaped"].append((self.pk, reason))

        def async_strict_run_async_impl(self) -> str:
            return "strict-done"

        def async_heartbeat_run_async_impl(self) -> str:
            time.sleep(0.16)
            return "beat-done"

    return AsyncTestJob


@pytest.fixture
def job_models():
    """Create temporary test-only models backed by real Postgres tables."""
    events: dict[str, list[Any]] = {
        "runs": [],
        "completed": [],
        "cancelled": [],
        "reaped": [],
    }
    behavior: dict[str, Any] = {"mode": "ok", "on_impl": None}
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
            ],
        )


def test_task_name_validation_and_status_constants():
    expected_terminal = frozenset(
        {
            AsyncTaskStatus.COMPLETED,
            AsyncTaskStatus.FAILED,
            AsyncTaskStatus.CANCELLED,
            AsyncTaskStatus.TIMED_OUT,
        }
    )
    assert expected_terminal == TERMINAL_STATUSES
    for bad in ("", "123", "Upper", "_priv", "__dunder__", "a__b", "foo_", "foo-bar"):
        with pytest.raises(ValueError, match="Invalid async task_name"):
            make_async_task_mixin(bad)

    with pytest.raises(ValueError, match="heartbeat_interval"):
        make_async_task_mixin("valid", heartbeat_interval=-1.0)


@pytest.mark.django_db(transaction=True)
def test_eager_celery_happy_path_and_args_forwarding(job_models, celery_eager):
    job_cls, events, _ = job_models
    job = job_cls.objects.create(title="happy")

    assert job.async_work_get_task_path() == "django_ergo.asynctestjob:work"
    assert job_cls.async_work_get_task_path() == "django_ergo.asynctestjob:work"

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
    assert job.async_work_progress_pct == 100
    assert job.async_work_progress_text == "halfway"
    assert job.async_work_error is None
    assert job.async_work_traceback is None

    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.COMPLETED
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

    # Rollback must NOT dispatch and must roll back DB task_id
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

    # Commit dispatches only after outer atomic exits
    with transaction.atomic():
        task_id = job.async_work_start(dispatcher=lambda **call: captured.append(call))
        assert captured == []

    assert len(captured) == 1
    assert captured[0]["task_id"] == task_id


@pytest.mark.django_db(transaction=True)
def test_duplicate_start_guard_force_reset_and_allow_restart(job_models, celery_eager):
    job_cls, _, _ = job_models
    unsaved = job_cls(title="unsaved")
    with pytest.raises(AsyncTaskInvalidStateError):
        unsaved.async_work_start(dispatcher=lambda **_: None)

    job = job_cls.objects.create(title="dup")

    # Queued (PENDING + task_id) blocks duplicate start
    first_id = job.async_work_start(dispatcher=lambda **_: None)
    with pytest.raises(AsyncTaskAlreadyRunningError):
        job.async_work_start(dispatcher=lambda **_: None)

    # IN_PROGRESS also blocks duplicate start
    job_cls.objects.filter(pk=job.pk).update(
        async_work_status=AsyncTaskStatus.IN_PROGRESS
    )
    with pytest.raises(AsyncTaskAlreadyRunningError):
        job.async_work_start(dispatcher=lambda **_: None)

    # force=True overrides active guard and assigns a fresh task_id
    second_id = job.async_work_start(force=True, dispatcher=lambda **_: None)
    assert second_id != first_id
    assert job.async_work_status == AsyncTaskStatus.PENDING
    assert job.async_work_task_id == second_id

    # reset() clears all fields so normal start() succeeds
    job.async_work_reset()
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.PENDING
    assert job.async_work_task_id is None
    assert job.async_work_progress_pct == 0

    # allow_restart=True (work): can start again after COMPLETED
    job.async_work_start()
    assert job.async_work_status == AsyncTaskStatus.COMPLETED
    job.async_work_start()
    assert job.async_work_status == AsyncTaskStatus.COMPLETED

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
def test_cancel_pending_prevents_worker_execution(job_models):
    job_cls, events, _ = job_models
    job = job_cls.objects.create(title="cancel-pending")
    revoked: list[tuple[str, bool, str]] = []

    task_id = job.async_work_start(dispatcher=lambda **_: None)
    cancelled = job.async_work_cancel(
        reason="Cancelled before worker\x00",
        terminate=True,
        signal="SIGTERM",
        revoker=lambda tid, *, terminate, signal: revoked.append(
            (tid, terminate, signal)
        ),
    )

    assert cancelled is True
    assert job.async_work_status == AsyncTaskStatus.CANCELLED
    assert job.async_work_error == "Cancelled before worker"
    assert job.async_work_completed_at is not None
    assert revoked == [(task_id, True, "SIGTERM")]
    assert events["cancelled"] == [(job.pk, "Cancelled before worker")]

    # Late worker delivery must see 0 claimed rows and NOT execute impl
    result = run_model_async_task("django_ergo", "asynctestjob", job.pk, "work")
    assert result is None
    assert events["runs"] == []
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.CANCELLED


@pytest.mark.django_db(transaction=True)
def test_cancel_in_progress_cooperative_and_no_clobber(job_models, celery_eager):
    job_cls, events, behavior = job_models
    job = job_cls.objects.create(title="cancel-in-progress")
    revoked: list[str] = []
    observed_cancel_flag: list[bool] = []

    def _impl(instance: Any) -> str:
        assert instance.async_work_is_cancelled() is False
        # Simulate external user cancel while worker is mid-flight (e.g. --pool solo)
        ok = instance.async_work_cancel(
            reason="Stop now",
            revoker=lambda tid, **_: revoked.append(tid),
        )
        assert ok is True
        observed_cancel_flag.append(instance.async_work_is_cancelled())
        return "late-return"

    behavior["on_impl"] = _impl
    task_id = job.async_work_start()

    assert observed_cancel_flag == [True]
    assert revoked == [task_id]
    assert events["completed"] == []
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.CANCELLED
    assert job.async_work_error == "Stop now"

    # Cancelling an already terminal task is a safe no-op returning False
    assert job.async_work_cancel(revoker=lambda tid, **_: revoked.append(tid)) is False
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
def test_continuation_dispatches_without_marking_completed(job_models, celery_eager):
    job_cls, events, behavior = job_models
    job = job_cls.objects.create(title="continue")
    followups: list[int] = []

    def _continue_impl(instance: Any) -> AsyncTaskContinuation:
        instance.async_work_on_progress(40, text="handed off")
        return AsyncTaskContinuation(dispatch=lambda: followups.append(instance.pk))

    behavior["on_impl"] = _continue_impl
    job.async_work_start()

    assert followups == [job.pk]
    assert events["completed"] == []
    job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.IN_PROGRESS
    assert job.async_work_completed_at is None
    assert job.async_work_progress_pct == 40
    assert job.async_work_progress_text == "handed off"

    # Cancelled before returning continuation skips dispatch
    job2 = job_cls.objects.create(title="continue-cancelled")
    skipped: list[int] = []

    def _cancelled_continue(instance: Any) -> AsyncTaskContinuation:
        instance.async_work_cancel(revoker=lambda *_, **__: None)
        return AsyncTaskContinuation(dispatch=lambda: skipped.append(instance.pk))

    behavior["on_impl"] = _cancelled_continue
    job2.async_work_start()
    assert skipped == []
    job2.refresh_from_db()
    assert job2.async_work_status == AsyncTaskStatus.CANCELLED


@pytest.mark.django_db(transaction=True)
def test_progress_clamping_heartbeat_thread_and_eta_edges(job_models, celery_eager):
    job_cls, _, _ = job_models
    job = job_cls.objects.create(title="progress")

    # Clamping & progress_text + heartbeat_at
    assert job.async_work_on_progress(-25, text="init\x00") == 0
    assert job.async_work_progress_pct == 0
    assert job.async_work_progress_text == "init"
    first_hb = job.async_work_heartbeat_at
    assert first_hb is not None

    assert job.async_work_on_progress(250) == 100
    assert job.async_work_progress_pct == 100
    assert job.async_work_progress_text == "init"  # unchanged when text=None

    # ETA edge cases
    # 1. Non-IN_PROGRESS -> None
    job.async_work_status = AsyncTaskStatus.PENDING
    assert job.async_work_get_eta_remaining() is None
    assert job.async_work_get_eta_datetime() is None

    # 2. IN_PROGRESS with started_at=None -> None
    job.async_work_status = AsyncTaskStatus.IN_PROGRESS
    job.async_work_started_at = None
    job.async_work_progress_pct = 50
    assert job.async_work_get_eta_remaining() is None

    # 3. IN_PROGRESS with progress_pct <= 0 -> None
    job.async_work_started_at = timezone.now() - timedelta(seconds=10)
    job.async_work_progress_pct = 0
    assert job.async_work_get_eta_remaining() is None

    # 4. IN_PROGRESS with progress_pct >= 100 -> 0.0
    job.async_work_progress_pct = 100
    assert job.async_work_get_eta_remaining() == 0.0
    assert job.async_work_get_eta_datetime() is not None

    # 5. Negative clock skew (started_at in the future) -> 0.0 (never negative)
    job.async_work_started_at = timezone.now() + timedelta(seconds=30)
    job.async_work_progress_pct = 50
    assert job.async_work_get_eta_remaining() == 0.0

    # 6. Normal progress=25 after 10s -> ~30s remaining
    job.async_work_started_at = timezone.now() - timedelta(seconds=10)
    job.async_work_progress_pct = 25
    remaining = job.async_work_get_eta_remaining()
    assert remaining is not None
    assert 28.0 <= remaining <= 35.0
    eta_dt = job.async_work_get_eta_datetime()
    assert eta_dt is not None
    assert eta_dt > timezone.now()

    # Background heartbeat thread bumps heartbeat_at while running
    hb_job = job_cls.objects.create(title="hb-thread")
    hb_job.async_heartbeat_start()
    hb_job.refresh_from_db()
    assert hb_job.async_heartbeat_status == AsyncTaskStatus.COMPLETED
    assert hb_job.async_heartbeat_started_at is not None
    assert hb_job.async_heartbeat_heartbeat_at is not None
    assert hb_job.async_heartbeat_heartbeat_at >= hb_job.async_heartbeat_started_at


@pytest.mark.django_db(transaction=True)
def test_reaper_stale_heartbeat_null_heartbeat_and_reap_all(job_models, celery_eager):
    job_cls, events, _ = job_models
    now = timezone.now()
    stale_time = now - timedelta(minutes=10)
    fresh_time = now - timedelta(minutes=1)

    stale_hb = job_cls.objects.create(
        title="stale-hb",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=stale_time,
        async_work_heartbeat_at=stale_time,
    )
    stale_legacy = job_cls.objects.create(
        title="stale-legacy",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=stale_time,
        async_work_heartbeat_at=None,
    )
    fresh = job_cls.objects.create(
        title="fresh",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=stale_time,
        async_work_heartbeat_at=fresh_time,
    )
    completed = job_cls.objects.create(
        title="done",
        async_work_status=AsyncTaskStatus.COMPLETED,
        async_work_started_at=stale_time,
        async_work_heartbeat_at=stale_time,
    )

    registered = get_registered_async_tasks()
    assert (job_cls, "work") in registered

    reaped = reap_stale_tasks(
        job_cls,
        "work",
        stale_after=timedelta(minutes=5),
        now=now,
    )
    assert set(reaped) == {stale_hb.pk, stale_legacy.pk}

    for row in (stale_hb, stale_legacy):
        row.refresh_from_db()
        assert row.async_work_status == AsyncTaskStatus.TIMED_OUT
        assert row.async_work_completed_at == now
        assert "stale heartbeat" in (row.async_work_error or "")

    fresh.refresh_from_db()
    assert fresh.async_work_status == AsyncTaskStatus.IN_PROGRESS
    completed.refresh_from_db()
    assert completed.async_work_status == AsyncTaskStatus.COMPLETED

    assert {pk for pk, _ in events["reaped"]} == {stale_hb.pk, stale_legacy.pk}

    # Test reap_all_stale_tasks and periodic Celery task reap_stale_async_tasks
    stale_again = job_cls.objects.create(
        title="stale-all",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=stale_time,
        async_work_heartbeat_at=stale_time,
    )
    all_res = reap_all_stale_tasks(stale_after=timedelta(minutes=5), now=now)
    assert all_res["django_ergo.asynctestjob:work"] == [stale_again.pk]

    stale_celery = job_cls.objects.create(
        title="stale-celery-task",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=timezone.now() - timedelta(minutes=10),
        async_work_heartbeat_at=timezone.now() - timedelta(minutes=10),
    )
    celery_res = reap_stale_async_tasks.apply(kwargs={"stale_after_seconds": 300.0})
    assert celery_res.get()["django_ergo.asynctestjob:work"] == [stale_celery.pk]


@pytest.mark.django_db(transaction=True)
def test_run_model_async_task_validates_target_model():
    user_model = get_user_model()
    meta = user_model._meta
    with pytest.raises(AsyncTaskError, match="does not define callable"):
        run_model_async_task(meta.app_label, meta.model_name, 1, "work")


@pytest.mark.django_db(transaction=True)
def test_admin_mixin_display_helpers_and_actions(job_models, celery_eager):
    job_cls, _, _ = job_models

    class DualJobAdmin(
        make_async_task_admin_mixin("work"),
        make_async_task_admin_mixin("strict"),
        admin.ModelAdmin,
    ):
        pass

    site = admin.AdminSite()
    model_admin = DualJobAdmin(job_cls, site)

    # Readonly fields & fieldset helpers
    readonly = model_admin.get_async_work_readonly_fields()
    assert len(readonly) == 9
    assert "async_work_status" in readonly
    assert "async_work_progress_text" in readonly

    title, opts = model_admin.get_async_work_fieldset()
    assert title == "Work Async Task"
    assert opts["fields"] == readonly
    assert opts["classes"] == ("collapse",)

    # Display columns: status badge & progress + ETA
    job = job_cls.objects.create(
        title="admin-job",
        async_work_status=AsyncTaskStatus.IN_PROGRESS,
        async_work_started_at=timezone.now() - timedelta(seconds=10),
        async_work_progress_pct=50,
        async_work_progress_text="encoding",
    )
    badge = model_admin.async_work_status_badge(job)
    assert "In Progress" in badge
    assert "#2563eb" in badge

    progress = model_admin.async_work_progress_display(job)
    assert "50%" in progress
    assert "encoding" in progress
    assert "ETA ~" in progress

    # Multiple admin mixins compose actions cleanly via get_actions()
    rf = RequestFactory()
    request = rf.get("/admin/")
    request.user = MagicMock(is_active=True, is_superuser=True)
    request.session = {}
    storage = FallbackStorage(request)
    request._messages = storage

    actions = model_admin.get_actions(request)
    for expected in (
        "async_work_action_start",
        "async_work_action_cancel",
        "async_work_action_reset",
        "async_strict_action_start",
        "async_strict_action_cancel",
        "async_strict_action_reset",
    ):
        assert expected in actions

    # Execute Start action across mixed queryset (one pending + one already IN_PROGRESS)
    pending_job = job_cls.objects.create(title="pending-job")
    qs = job_cls.objects.filter(pk__in=[job.pk, pending_job.pk])
    model_admin.async_work_action_start(request, qs)

    pending_job.refresh_from_db()
    job.refresh_from_db()
    assert pending_job.async_work_status == AsyncTaskStatus.COMPLETED
    assert job.async_work_status == AsyncTaskStatus.IN_PROGRESS

    # Execute Cancel action (cancels IN_PROGRESS, skips COMPLETED)
    model_admin.async_work_action_cancel(request, qs)
    job.refresh_from_db()
    pending_job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.CANCELLED
    assert pending_job.async_work_status == AsyncTaskStatus.COMPLETED

    # Execute Reset action (resets both back to PENDING)
    model_admin.async_work_action_reset(request, qs)
    job.refresh_from_db()
    pending_job.refresh_from_db()
    assert job.async_work_status == AsyncTaskStatus.PENDING
    assert pending_job.async_work_status == AsyncTaskStatus.PENDING


def test_deterministic_multi_mixin_migrations_no_spurious_changes():
    def _build_state() -> ProjectState:
        isolated_apps = Apps()

        class VideoPipeline(
            make_async_task_mixin("render"),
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

    # Verify all 18 prefixed fields exist uniquely on the model
    model_state = state_first.models["async_task_mig_test", "videopipeline"]
    field_names = set(model_state.fields.keys())
    for prefix in ("async_render", "async_transcribe"):
        for suffix in (
            "status",
            "started_at",
            "completed_at",
            "heartbeat_at",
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
    AsyncTaskAlreadyRunningError,
    AsyncTaskContinuation,
    AsyncTaskError,
    AsyncTaskInvalidStateError,
    AsyncTaskStatus,
    TERMINAL_STATUSES,
    make_async_task_admin_mixin,
    make_async_task_mixin,
    reap_all_stale_tasks,
    reap_stale_tasks,
)

mixin = make_async_task_mixin('render')
admin_mixin = make_async_task_admin_mixin('render')
assert AsyncTaskStatus.PENDING == 'pending'
assert AsyncTaskStatus.TIMED_OUT in TERMINAL_STATUSES
assert hasattr(mixin, 'async_render_start')
assert hasattr(admin_mixin, 'async_render_status_badge')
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
