"""Tests for the single-process local runtime (ERGONAUT_RUNTIME=local)."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from asgiref.sync import sync_to_async
from celery.schedules import crontab
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, connections, transaction
from django.test import RequestFactory, override_settings
from django.utils import timezone
from django_ergo.conversation.models import ConversationSession, StructuredCall

from ergonaut.api.auth import LocalAutoLoginMiddleware
from ergonaut.apps.bots import local_runner, tasks
from ergonaut.celery import app as celery_app


@pytest.fixture
def isolated_runner():
    runner = local_runner.LocalRunner(
        turn_workers=2,
        task_workers=2,
        scheduler_interval=0.05,
        enable_scheduler=False,
        enable_boot_recovery=False,
    )
    runner.start()
    try:
        yield runner
    finally:
        runner.shutdown(timeout=5.0)


def test_runtime_detection_and_celery_parity(monkeypatch):
    # Inside pytest with no ERGONAUT_RUNTIME, local runtime is off by default.
    monkeypatch.delenv("ERGONAUT_RUNTIME", raising=False)
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    assert local_runner.is_local_runtime() is False

    # Explicit ERGONAUT_RUNTIME=local activates local mode even if broker env is set.
    monkeypatch.setenv("ERGONAUT_RUNTIME", "local")
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://127.0.0.1:6379/0")
    assert local_runner.is_local_runtime() is True

    # Explicit ERGONAUT_RUNTIME=celery stays in Celery mode.
    monkeypatch.setenv("ERGONAUT_RUNTIME", "celery")
    assert local_runner.is_local_runtime() is False

    # Outside pytest with CELERY_BROKER_URL unset, auto-selects local mode.
    monkeypatch.delenv("ERGONAUT_RUNTIME", raising=False)
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(local_runner, "_in_pytest", lambda: False)
    assert local_runner.is_local_runtime() is True

    # Outside pytest with CELERY_BROKER_URL set, uses Celery mode.
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://127.0.0.1:6379/0")
    assert local_runner.is_local_runtime() is False


def test_dispatch_task_routes_to_celery_when_non_local(monkeypatch):
    monkeypatch.delenv("ERGONAUT_RUNTIME", raising=False)
    delayed = []
    applied = []
    fake_task = SimpleNamespace(
        name="ergonaut.fake_task",
        delay=lambda *a, **kw: delayed.append((a, kw)) or "delay-res",
        apply_async=lambda a, kw, **opts: applied.append((a, kw, opts)) or "apply-res",
    )

    assert local_runner.dispatch_task(fake_task, "x", kwargs={"y": 1}) == "delay-res"
    assert delayed == [(("x",), {"y": 1})]
    assert local_runner.dispatch_task(fake_task, "x", countdown=5, queue="bot_tasks") == "apply-res"
    assert applied == [(("x",), {}, {"countdown": 5, "queue": "bot_tasks"})]


def test_pool_isolation_and_deadlock_resistance(isolated_runner):
    turn_started = threading.Event()
    release_turns = threading.Event()
    task_done = threading.Event()
    nested_done = threading.Event()

    def blocking_turn():
        turn_started.set()
        release_turns.wait(timeout=5.0)

    def quick_bot_task():
        task_done.set()
        return "bot-ok"

    # Saturate every worker in turn_pool.
    turn_results = [
        isolated_runner.dispatcher.dispatch(blocking_turn, queue="turns", defer_on_commit=False)
        for _ in range(isolated_runner.dispatcher.turn_workers)
    ]
    assert turn_started.wait(timeout=2.0)

    try:
        # bot_task_pool must still execute immediately even with turn_pool saturated.
        task_res = isolated_runner.dispatcher.dispatch(quick_bot_task, queue="bot_tasks", defer_on_commit=False)
        assert task_res.get(timeout=2.0) == "bot-ok"
        assert task_done.is_set()
    finally:
        release_turns.set()

    for res in turn_results:
        res.get(timeout=2.0)

    # Reverse direction: saturate bot_task_pool, confirm turn_pool runs freely.
    bot_started = threading.Event()
    release_bots = threading.Event()

    def blocking_bot_task():
        bot_started.set()
        release_bots.wait(timeout=5.0)

    bot_results = [
        isolated_runner.dispatcher.dispatch(blocking_bot_task, queue="bot_tasks", defer_on_commit=False)
        for _ in range(isolated_runner.dispatcher.task_workers)
    ]
    assert bot_started.wait(timeout=2.0)
    try:
        turn_res = isolated_runner.dispatcher.dispatch(lambda: "turn-ok", queue="turns", defer_on_commit=False)
        assert turn_res.get(timeout=2.0) == "turn-ok"
    finally:
        release_bots.set()
    for res in bot_results:
        res.get(timeout=2.0)

    # Cross-pool dispatch: a task in turn_pool waiting on bot_task_pool + delayed heap completes without deadlock.
    def turn_calling_bot_task():
        child = isolated_runner.dispatcher.dispatch(
            lambda: "from-bot-pool",
            queue="bot_tasks",
            countdown=0.02,
            defer_on_commit=False,
        )
        val = child.get(timeout=2.0)
        nested_done.set()
        return val

    res = isolated_runner.dispatcher.dispatch(turn_calling_bot_task, queue="turns", defer_on_commit=False)
    assert res.get(timeout=3.0) == "from-bot-pool"
    assert nested_done.is_set()


def test_unhandled_exception_does_not_kill_executor_threads(isolated_runner):
    def boom():
        raise RuntimeError("boom")

    failing = isolated_runner.dispatcher.dispatch(boom, queue="bot_tasks", defer_on_commit=False)
    with pytest.raises(RuntimeError, match="boom"):
        failing.get(timeout=2.0)

    follow_up = isolated_runner.dispatcher.dispatch(lambda: "alive", queue="bot_tasks", defer_on_commit=False)
    assert follow_up.get(timeout=2.0) == "alive"


@pytest.mark.django_db(transaction=True)
def test_db_connection_hygiene_closes_connections_after_success_and_error(isolated_runner):
    observed: list[tuple[bool, bool]] = []

    def query_ok():
        connection.ensure_connection()
        observed.append(("before_ok", connection.connection is not None))
        return 1

    def query_fail():
        connection.ensure_connection()
        observed.append(("before_fail", connection.connection is not None))
        raise ValueError("fail after query")

    # Force single-worker task pool so we inspect the exact same thread on the next task.
    single = local_runner.LocalDispatcher(turn_workers=1, task_workers=1)
    single.start()
    try:

        def check_closed_and_open():
            was_closed = all(conn.connection is None for conn in connections.all())
            connection.ensure_connection()
            observed.append(("closed_on_entry", was_closed))
            return "ok"

        single.dispatch(query_ok, queue="bot_tasks", defer_on_commit=False).get(timeout=2.0)
        with pytest.raises(ValueError, match="fail after query"):
            single.dispatch(query_fail, queue="bot_tasks", defer_on_commit=False).get(timeout=2.0)
        assert single.dispatch(check_closed_and_open, queue="bot_tasks", defer_on_commit=False).get(timeout=2.0) == "ok"
    finally:
        single.shutdown(timeout=5.0)

    assert ("before_ok", True) in observed
    assert ("before_fail", True) in observed
    assert ("closed_on_entry", True) in observed


def test_delayed_dispatch_ordering_and_shutdown_cancellation():
    dispatcher = local_runner.LocalDispatcher(turn_workers=1, task_workers=1)
    dispatcher.start()
    order: list[str] = []

    def record(tag: str) -> str:
        order.append(tag)
        return tag

    r_late = dispatcher.dispatch(record, ("second",), countdown=0.08, queue="bot_tasks", defer_on_commit=False)
    r_early = dispatcher.dispatch(record, ("first",), countdown=0.02, queue="bot_tasks", defer_on_commit=False)
    eta_target = datetime.now(UTC) + timedelta(milliseconds=120)
    r_eta = dispatcher.dispatch(record, ("third",), eta=eta_target, queue="bot_tasks", defer_on_commit=False)

    assert r_early.get(timeout=2.0) == "first"
    assert r_late.get(timeout=2.0) == "second"
    assert r_eta.get(timeout=2.0) == "third"
    assert order == ["first", "second", "third"]

    # Pending long-delay items must cancel cleanly and promptly on shutdown without hanging.
    pending = dispatcher.dispatch(record, ("never",), countdown=60.0, queue="bot_tasks", defer_on_commit=False)
    assert dispatcher.pending_timer_count() == 1
    t0 = time.monotonic()
    dispatcher.shutdown(timeout=2.0)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
    assert pending.cancelled() is True
    assert dispatcher.pending_timer_count() == 0


def test_celery_task_retry_requeues_in_local_dispatcher(isolated_runner):
    attempts: list[int] = []

    @celery_app.task(bind=True, max_retries=3)
    def retrying_task(self):
        attempts.append(self.request.retries)
        assert self.request.is_eager is False
        if self.request.retries < 2:
            raise self.retry(countdown=0.02)
        return f"done-{self.request.retries}"

    res = isolated_runner.dispatcher.dispatch(retrying_task, queue="bot_tasks", defer_on_commit=False)
    assert res.get(timeout=3.0) == "done-2"
    assert attempts == [0, 1, 2]


def test_scheduler_drives_interval_crontab_and_non_overlapping_guard(monkeypatch):
    dispatcher = local_runner.LocalDispatcher(turn_workers=1, task_workers=2)
    dispatcher.start()
    scheduler = local_runner.LocalScheduler(dispatcher, tick_interval=0.02)

    interval_runs = threading.Event()
    interval_count = 0
    cron_runs = threading.Event()
    slow_started = threading.Event()
    slow_release = threading.Event()
    slow_calls = 0

    def fast_job():
        nonlocal interval_count
        interval_count += 1
        interval_runs.set()

    def cron_job():
        cron_runs.set()

    def slow_job():
        nonlocal slow_calls
        slow_calls += 1
        slow_started.set()
        slow_release.wait(timeout=3.0)

    schedule_map = {
        "fast-interval": {"task": "test.fast_interval", "schedule": 0.03},
        "cron-job": {"task": "test.cron_job", "schedule": crontab(minute="*")},
        "slow-job": {"task": "test.slow_job", "schedule": 0.02},
    }
    task_map = {
        "test.fast_interval": fast_job,
        "test.cron_job": cron_job,
        "test.slow_job": slow_job,
    }
    monkeypatch.setattr(scheduler, "_schedule_entries", lambda: schedule_map)
    monkeypatch.setattr(scheduler, "resolve_task", lambda name: task_map.get(name))

    try:
        scheduler.start()
        # Force cron job's last_run back 2 minutes so crontab(minute="*") is due immediately.
        with scheduler._lock:
            scheduler._last_run["cron-job"] = datetime.now(UTC) - timedelta(minutes=2)

        assert interval_runs.wait(timeout=2.0)
        assert cron_runs.wait(timeout=2.0)
        assert slow_started.wait(timeout=2.0)

        # Wait through several scheduler ticks while slow_job is still running; it must not overlap.
        time.sleep(0.12)
        assert slow_calls == 1
        slow_release.set()
    finally:
        slow_release.set()
        scheduler.stop(timeout=2.0)
        dispatcher.shutdown(timeout=2.0)


def test_all_celery_beat_schedule_tasks_resolve_without_broker():
    dispatcher = local_runner.LocalDispatcher(turn_workers=1, task_workers=1)
    scheduler = local_runner.LocalScheduler(dispatcher)
    required_jobs = {
        "fire_wakes",
        "redispatch_thread_messages",
        "redispatch_inboxes",
        "resume_workers",
        "recover_dead_turns",
        "run_schedules",
        "refresh_pull_requests",
        "sweep_service_requests",
        "check_live_watches",
        "archive_idle_threads",
        "sync_provider_usage",
    }
    resolved_short_names: set[str] = set()
    for name, spec in settings.CELERY_BEAT_SCHEDULE.items():
        task_name = spec["task"]
        task = scheduler.resolve_task(task_name)
        assert task is not None, f"Beat job {name} -> {task_name} did not resolve"
        assert callable(task)
        resolved_short_names.add(task_name.split(".", 1)[-1])
    assert required_jobs.issubset(resolved_short_names)


@pytest.mark.django_db(transaction=True)
def test_boot_recovery_invokes_recover_dead_turns_and_resume_workers(monkeypatch):
    cook = get_user_model().objects.create_user("local_cook", "lc@example.com", "pw")
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen", engine_type="claude")
    dead_call = StructuredCall.objects.create(kind="chat_reply", session=session, user_id=cook.id, request="hi")
    old_ts = timezone.now() - timedelta(minutes=30)
    StructuredCall.objects.filter(pk=dead_call.pk).update(updated_at=old_ts)

    monkeypatch.setenv("ERGONAUT_RUNTIME", "local")
    monkeypatch.setattr(tasks, "redis_client", lambda: None)

    resume_called = threading.Event()
    real_resume = tasks.resume_workers

    def wrapped_resume():
        res = real_resume()
        resume_called.set()
        return res

    runner = local_runner.LocalRunner(
        turn_workers=1,
        task_workers=1,
        enable_scheduler=False,
        enable_boot_recovery=False,
    )
    monkeypatch.setattr(
        runner.scheduler,
        "resolve_task",
        lambda name: tasks.recover_dead_turns if name == "ergonaut.recover_dead_turns" else wrapped_resume,
    )
    runner.start()
    try:
        future = runner.submit_boot_recovery()
        future.get(timeout=3.0)
        assert resume_called.is_set()
    finally:
        runner.shutdown(timeout=3.0)

    dead_call.refresh_from_db()
    assert dead_call.status == "failed"
    assert "stopped without finishing" in dead_call.error


@pytest.mark.asyncio
async def test_session_event_notifier_cross_thread_sub_50ms_and_fanout():
    notifier = local_runner.SessionEventNotifier()
    loop = asyncio.get_running_loop()
    sub1 = notifier.subscribe("sess-1", loop)
    sub2 = notifier.subscribe("sess-1", loop)
    other = notifier.subscribe("sess-2", loop)

    assert notifier.subscriber_count("sess-1") == 2
    assert notifier.subscriber_count("sess-2") == 1

    sent_at: list[float] = []

    def fire_from_worker():
        sent_at.append(time.perf_counter())
        notifier.notify("sess-1")

    t = threading.Thread(target=fire_from_worker)
    t.start()
    await asyncio.wait_for(asyncio.gather(sub1.wake.wait(), sub2.wake.wait()), timeout=1.0)
    elapsed_ms = (time.perf_counter() - sent_at[0]) * 1000.0
    t.join(timeout=1.0)

    assert elapsed_ms < 50.0
    assert not other.wake.is_set()

    # Shutdown wakes remaining subscribers and unsubscribe cleans up.
    notifier.close_all()
    await asyncio.wait_for(other.wake.wait(), timeout=1.0)
    notifier.unsubscribe("sess-1", sub1)
    notifier.unsubscribe("sess-1", sub2)
    notifier.unsubscribe("sess-2", other)
    assert notifier.subscriber_count() == 0


@pytest.mark.django_db(transaction=True)
def test_local_dispatcher_respects_transaction_on_commit(isolated_runner):
    seen_before_commit: list[bool] = []
    cook = get_user_model().objects.create_user("tx_cook", "tx@example.com", "pw")
    done = threading.Event()
    created_id: list[str] = []

    def check_session_visible(sid: str):
        seen_before_commit.append(ConversationSession.objects.filter(pk=sid).exists())
        done.set()

    with transaction.atomic():
        session = ConversationSession.objects.create(user=cook, bot_name="kitchen", engine_type="claude")
        created_id.append(str(session.id))
        isolated_runner.dispatcher.dispatch(check_session_visible, (str(session.id),), queue="bot_tasks")
        # Not committed yet: must not run before atomic exits.
        time.sleep(0.05)
        assert not done.is_set()

    assert done.wait(timeout=2.0)
    assert seen_before_commit == [True]


@pytest.mark.asyncio
async def test_asgi_lifespan_starts_and_stops_local_runner(monkeypatch):
    from ergonaut import asgi

    local_runner.shutdown_local_runner(timeout=1.0)
    monkeypatch.setenv("ERGONAUT_RUNTIME", "local")
    monkeypatch.delenv("ERGONAUT_LOCAL_AUTO_LOGIN", raising=False)

    inbox = asyncio.Queue()
    outbox = asyncio.Queue()
    await inbox.put({"type": "lifespan.startup"})

    task = asyncio.create_task(asgi.application({"type": "lifespan"}, inbox.get, outbox.put))
    started_msg = await asyncio.wait_for(outbox.get(), timeout=3.0)
    assert started_msg == {"type": "lifespan.startup.complete"}
    assert local_runner._runner is not None
    assert local_runner._runner.started is True

    await inbox.put({"type": "lifespan.shutdown"})
    stopped_msg = await asyncio.wait_for(outbox.get(), timeout=3.0)
    assert stopped_msg == {"type": "lifespan.shutdown.complete"}
    await task
    assert local_runner._runner is not None
    assert not local_runner._runner.started

    # Celery mode: lifespan must NOT start LocalRunner.
    monkeypatch.setenv("ERGONAUT_RUNTIME", "celery")
    inbox2 = asyncio.Queue()
    outbox2 = asyncio.Queue()
    await inbox2.put({"type": "lifespan.startup"})
    await inbox2.put({"type": "lifespan.shutdown"})
    await asgi.application({"type": "lifespan"}, inbox2.get, outbox2.put)
    assert await outbox2.get() == {"type": "lifespan.startup.complete"}
    assert local_runner._runner is not None
    assert not local_runner._runner.started
    assert await outbox2.get() == {"type": "lifespan.shutdown.complete"}


@pytest.mark.django_db
@override_settings(ALLOWED_HOSTS=["127.0.0.1", "localhost", "::1"])
def test_local_auto_login_security_gate_and_middleware(monkeypatch):
    for bad_host in ("0.0.0.0", "::", "192.168.1.10", "0.0.0.0:8822", "myhost.local"):
        assert local_runner.is_loopback_host(bad_host) is False
        with pytest.raises(ValueError, match="non-loopback"):
            local_runner.validate_local_auto_login(
                bind_host=bad_host,
                env={"ERGONAUT_LOCAL_AUTO_LOGIN": "true", "ERGONAUT_RUNTIME": "local"},
            )

    for good_host in ("127.0.0.1", "localhost", "::1", "[::1]"):
        assert local_runner.is_loopback_host(good_host) is True
        local_runner.validate_local_auto_login(
            bind_host=good_host,
            env={"ERGONAUT_LOCAL_AUTO_LOGIN": "yes", "ERGONAUT_RUNTIME": "local"},
        )

    # Bypassing `ergonaut up` with --host 0.0.0.0 in sys.argv is also rejected.
    monkeypatch.setattr(sys, "argv", ["uvicorn", "ergonaut.asgi:application", "--host", "0.0.0.0"])
    with pytest.raises(ValueError, match="non-loopback"):
        local_runner.validate_local_auto_login(
            env={"ERGONAUT_LOCAL_AUTO_LOGIN": "1", "ERGONAUT_RUNTIME": "local"},
        )

    # Middleware authenticates strictly loopback local requests only.
    monkeypatch.setattr(sys, "argv", ["pytest"])
    monkeypatch.setenv("ERGONAUT_RUNTIME", "local")
    monkeypatch.setenv("ERGONAUT_LOCAL_AUTO_LOGIN", "on")
    get_user_model().objects.create_superuser("admin_local", "al@example.com", "pw")

    rf = RequestFactory()
    from django.contrib.auth.models import AnonymousUser
    from django.contrib.sessions.backends.db import SessionStore

    mw = LocalAutoLoginMiddleware(lambda req: req.user)

    # Non-loopback REMOTE_ADDR or Host must NOT auto-login.
    req_bad_ip = rf.get("/api/auth/me", HTTP_HOST="127.0.0.1:8822", REMOTE_ADDR="192.168.1.50")
    req_bad_ip.user = AnonymousUser()
    req_bad_ip.session = SessionStore()
    assert not mw(req_bad_ip).is_authenticated

    req_bad_host = rf.get("/api/auth/me", HTTP_HOST="myhost.local:8822", REMOTE_ADDR="127.0.0.1")
    req_bad_host.user = AnonymousUser()
    req_bad_host.session = SessionStore()
    assert not mw(req_bad_host).is_authenticated

    # Loopback REMOTE_ADDR and Host authenticates.
    req_ok = rf.get("/api/auth/me", HTTP_HOST="127.0.0.1:8822", REMOTE_ADDR="127.0.0.1")
    req_ok.user = AnonymousUser()
    req_ok.session = SessionStore()
    authed = mw(req_ok)
    assert authed.is_authenticated
    assert authed.username == "admin_local"

    # Settings validation raises ImproperlyConfigured when non-loopback is set.
    with pytest.raises(ImproperlyConfigured):
        try:
            local_runner.validate_local_auto_login(
                bind_host="0.0.0.0",
                env={"ERGONAUT_LOCAL_AUTO_LOGIN": "true", "ERGONAUT_RUNTIME": "local"},
            )
        except ValueError as exc:
            raise ImproperlyConfigured(str(exc)) from exc


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_stream_wakes_immediately_in_local_mode_without_redis(async_client, monkeypatch):
    from ergonaut.api import stream

    local_runner.shutdown_local_runner(timeout=1.0)
    monkeypatch.setenv("ERGONAUT_RUNTIME", "local")
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(stream, "PUBSUB_POLL_SECONDS", 5.0)
    monkeypatch.setattr(stream, "STREAM_SECONDS", 6.0)

    local_runner.get_local_runner().start()
    try:
        await sync_to_async(get_user_model().objects.create_user)("sse_local", "sl@example.com", "pw")
        resp_login = await async_client.post(
            "/api/auth/login", {"username": "sse_local", "password": "pw"}, content_type="application/json"
        )
        assert resp_login.status_code == 200
        user = await get_user_model().objects.aget(username="sse_local")
        session = await ConversationSession.objects.acreate(user=user, bot_name="kitchen", engine_type="claude")

        response = await async_client.get(f"/api/sessions/{session.id}/events")
        assert response.status_code == 200

        async def read_until_message():
            events = []
            async for chunk in response.streaming_content:
                text = chunk.decode() if isinstance(chunk, bytes) else chunk
                _, found, data = text.partition("data: ")
                if found:
                    parsed = json.loads(data)
                    events.append(parsed)
                    if any(
                        b.get("text") == "Instant local wake"
                        for m in parsed.get("messages", [])
                        for b in m.get("blocks", [])
                    ):
                        return events
            return events

        import json

        async def write_from_thread():
            await asyncio.sleep(0.05)

            def db_write():
                msg = session.messages.create(role="user", sequence=0)
                msg.content_blocks.create(block_type="text", text="Instant local wake", sequence=0)

            await asyncio.to_thread(db_write)

        t0 = time.monotonic()
        writer = asyncio.create_task(write_from_thread())
        events = await asyncio.wait_for(read_until_message(), timeout=1.5)
        elapsed = time.monotonic() - t0
        await writer
        assert elapsed < 1.0  # Much faster than PUBSUB_POLL_SECONDS=5.0s
        assert any(
            b.get("text") == "Instant local wake"
            for e in events
            for m in e.get("messages", [])
            for b in m.get("blocks", [])
        )
    finally:
        local_runner.shutdown_local_runner(timeout=2.0)


def test_service_turns_cannot_starve_child_tasks(monkeypatch):
    dispatcher = local_runner.LocalDispatcher(turn_workers=4, task_workers=4)
    barrier = threading.Barrier(4)
    child_barrier = threading.Barrier(4)

    def service(_request_pk):
        barrier.wait(timeout=2)

        def child():
            child_barrier.wait(timeout=2)
            return threading.current_thread().name

        return dispatcher.dispatch(child, defer_on_commit=False).get(timeout=3)

    monkeypatch.setattr(tasks, "_run_service_request_now", service)
    try:
        results = [
            dispatcher.dispatch(tasks.run_service_request, args=(str(i),), defer_on_commit=False) for i in range(8)
        ]
        assert all(result.get(timeout=5).startswith("ergonaut-task") for result in results)
        for task in (tasks.run_worker, tasks.run_schedule, tasks.name_thread):
            assert dispatcher.pool_for(task) == "turn"
    finally:
        dispatcher.shutdown(timeout=1)


def test_shutdown_rejects_nested_dispatch_without_replacement(monkeypatch):
    runner = local_runner.LocalRunner(enable_boot_recovery=False, enable_scheduler=False)
    monkeypatch.setattr(local_runner, "_runner", runner)
    monkeypatch.setenv("ERGONAUT_RUNTIME", "local")
    runner.start()
    started = threading.Event()
    release = threading.Event()
    children = []

    def turn():
        started.set()
        release.wait(timeout=2)
        children.append(tasks._dispatch(lambda: pytest.fail("child escaped shutdown"), defer_on_commit=False))

    result = runner.dispatcher.dispatch(turn, defer_on_commit=False)
    assert started.wait(timeout=1)
    stopping = threading.Thread(target=local_runner.shutdown_local_runner, kwargs={"timeout": 1})
    stopping.start()
    try:
        deadline = time.monotonic() + 1
        while not runner.dispatcher._stopping and time.monotonic() < deadline:
            time.sleep(0.001)
        assert runner.dispatcher._stopping
        release.set()
        result.get(timeout=1)
        stopping.join(timeout=2)
        assert not stopping.is_alive()
        assert local_runner.get_local_runner() is runner
        assert children[0].cancelled()
        assert runner.dispatcher.dispatch(lambda: None, defer_on_commit=False).cancelled()
    finally:
        release.set()
        stopping.join(timeout=2)
        runner.shutdown(timeout=1)


def test_shutdown_deadline_cancels_queued_results_and_releases_scheduler(monkeypatch):
    dispatcher = local_runner.LocalDispatcher(turn_workers=1, task_workers=1)
    scheduler = local_runner.LocalScheduler(dispatcher)
    started = threading.Event()
    release = threading.Event()
    completed = []

    def blocking():
        started.set()
        release.wait(timeout=5)

    active = dispatcher.dispatch(blocking, defer_on_commit=False)
    assert started.wait(timeout=1)
    queued = [dispatcher.dispatch(lambda: None, defer_on_commit=False) for _ in range(3)]
    for result in queued:
        result.add_done_callback(lambda res: completed.append(res.id))
    monkeypatch.setattr(scheduler, "_schedule_entries", lambda: {"job": {"task": "queued", "schedule": 1}})
    monkeypatch.setattr(scheduler, "resolve_task", lambda _: lambda: None)
    scheduler._last_run["job"] = datetime.now(UTC) - timedelta(seconds=2)
    assert scheduler.tick() == ["job"]
    assert "job" in scheduler._in_flight
    try:
        start = time.monotonic()
        dispatcher.shutdown(timeout=0.05)
        elapsed = time.monotonic() - start
        assert 0.04 <= elapsed < 0.5
        assert not active.ready()
        for result in queued:
            assert result.ready()
            with pytest.raises(RuntimeError, match="cancelled"):
                result.get(timeout=0.01)
        assert len(completed) == len(queued)
        assert scheduler._in_flight == set()
    finally:
        release.set()
        active.get(timeout=1)


@pytest.mark.parametrize(
    "argv",
    [["--host", "0.0.0.0"], ["-b", "0.0.0.0:8000"], ["--bind=0.0.0.0:8000"], ["--host", "localhost", "--host=0.0.0.0"]],
)
@override_settings(ALLOWED_HOSTS=["localhost"])
def test_auto_login_rejects_every_bind_source(argv):
    with pytest.raises(ValueError, match="non-loopback"):
        local_runner.validate_local_auto_login(
            bind_host="127.0.0.1",
            argv=argv,
            env={"ERGONAUT_LOCAL_AUTO_LOGIN": "true", "ERGONAUT_BIND_HOST": "127.0.0.1"},
        )


@override_settings(ALLOWED_HOSTS=["localhost"])
def test_auto_login_rejects_conflicting_host_env_and_unestablished_bind():
    with pytest.raises(ValueError, match="non-loopback"):
        local_runner.validate_local_auto_login(
            argv=[],
            env={
                "ERGONAUT_LOCAL_AUTO_LOGIN": "true",
                "ERGONAUT_BIND_HOST": "127.0.0.1",
                "HOST": "0.0.0.0",
            },
        )
    with pytest.raises(ValueError, match="established"):
        local_runner.validate_local_auto_login(
            argv=[], env={"ERGONAUT_LOCAL_AUTO_LOGIN": "true"}, require_bind_host=True
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"ALLOWED_HOSTS": ["127.0.0.1", "localhost", "*"]},
        {"ALLOWED_HOSTS": ["external.example"]},
        {"ALLOWED_HOSTS": []},
        {"ALLOWED_HOSTS": [".localhost"]},
        {"USE_X_FORWARDED_HOST": True},
        {"USE_X_FORWARDED_PORT": True},
        {"SECURE_PROXY_SSL_HEADER": ("HTTP_X_FORWARDED_PROTO", "https")},
    ],
)
def test_auto_login_rejects_unsafe_effective_settings(overrides):
    with override_settings(**{"ALLOWED_HOSTS": ["localhost"], **overrides}), pytest.raises(ValueError):
        local_runner.validate_local_auto_login(
            bind_host="localhost", argv=[], env={"ERGONAUT_LOCAL_AUTO_LOGIN": "true"}
        )


@override_settings(ALLOWED_HOSTS=["localhost"])
def test_auto_login_rejects_tls_proxy_env():
    with pytest.raises(ValueError, match="proxy"):
        local_runner.validate_local_auto_login(
            argv=[], env={"ERGONAUT_LOCAL_AUTO_LOGIN": "true", "ERGONAUT_BEHIND_TLS_PROXY": "1"}
        )


@pytest.mark.parametrize(
    "header", ["X-Forwarded-For", "Forwarded", "X-Real-IP", "X-Forwarded-Host", "X-Forwarded-Proto"]
)
@override_settings(ALLOWED_HOSTS=["localhost"])
def test_auto_login_middleware_refuses_forwarding_headers(monkeypatch, header):
    from django.contrib.auth.models import AnonymousUser

    monkeypatch.setenv("ERGONAUT_LOCAL_AUTO_LOGIN", "true")
    monkeypatch.setenv("ERGONAUT_RUNTIME", "local")
    request = RequestFactory().get(
        "/", HTTP_HOST="localhost", REMOTE_ADDR="127.0.0.1", **{"HTTP_" + header.upper().replace("-", "_"): "external"}
    )
    request.user = AnonymousUser()
    assert not LocalAutoLoginMiddleware(lambda req: req.user)(request).is_authenticated


@pytest.mark.asyncio
@override_settings(ALLOWED_HOSTS=["localhost"])
async def test_asgi_startup_requires_established_bind(monkeypatch):
    from ergonaut import asgi

    monkeypatch.setenv("ERGONAUT_LOCAL_AUTO_LOGIN", "true")
    monkeypatch.setenv("ERGONAUT_RUNTIME", "local")
    for key in ("ERGONAUT_BIND_HOST", "ERGONAUT_HOST", "UVICORN_HOST", "HOST"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(sys, "argv", ["uvicorn"])
    with pytest.raises(ValueError, match="established"):
        await asgi._on_startup()


def test_asgi_local_runtime_skips_legacy_puller(monkeypatch):
    import importlib

    from ergonaut import asgi
    from ergonaut.apps.bots import reloading

    calls = []
    monkeypatch.setenv("ERGONAUT_RUNTIME", "local")
    monkeypatch.setenv("ERGONAUT_BOTS_PULL_SECONDS", "1")
    monkeypatch.setattr(reloading, "start_pulling", lambda: calls.append(True))
    importlib.reload(asgi)
    assert calls == []
    monkeypatch.setenv("ERGONAUT_RUNTIME", "celery")
    importlib.reload(asgi)
    assert calls == [True]


@pytest.mark.django_db(transaction=True)
def test_local_save_notification_waits_for_commit(monkeypatch):
    monkeypatch.setenv("ERGONAUT_RUNTIME", "local")
    runner = local_runner.LocalRunner(enable_boot_recovery=False, enable_scheduler=False)
    monkeypatch.setattr(local_runner, "_runner", runner)

    async def scenario():
        user = await get_user_model().objects.acreate(username="commit_notification")
        session = await ConversationSession.objects.acreate(user=user, bot_name="kitchen", engine_type="claude")
        subscriber = runner.notifier.subscribe(session.pk)
        saved = threading.Event()
        commit = threading.Event()

        def save():
            try:
                with transaction.atomic():
                    row = ConversationSession.objects.get(pk=session.pk)
                    row.user_title = "committed change"
                    row.save(update_fields=["user_title"])
                    saved.set()
                    assert commit.wait(timeout=2)
            finally:
                connections.close_all()

        thread = threading.Thread(target=save)
        thread.start()
        try:
            assert await asyncio.to_thread(saved.wait, 1)
            await asyncio.sleep(0.02)
            assert not subscriber.wake.is_set()
            start = time.monotonic()
            commit.set()
            await asyncio.wait_for(subscriber.wake.wait(), timeout=0.05)
            assert time.monotonic() - start < 0.05
            row = await ConversationSession.objects.aget(pk=session.pk)
            assert row.user_title == "committed change"
        finally:
            commit.set()
            await asyncio.to_thread(thread.join, 2)
            runner.notifier.unsubscribe(session.pk, subscriber)
            await sync_to_async(connections.close_all)()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "overrides",
    [
        {"ALLOWED_HOSTS": ["*"]},
        {"ALLOWED_HOSTS": ["localhost", "evil.example"]},
        {"USE_X_FORWARDED_HOST": True},
        {"SECURE_PROXY_SSL_HEADER": ("HTTP_X_FORWARDED_PROTO", "https")},
    ],
)
def test_auto_login_middleware_refuses_unsafe_effective_settings(monkeypatch, overrides):
    from django.contrib.auth.models import AnonymousUser

    monkeypatch.setenv("ERGONAUT_LOCAL_AUTO_LOGIN", "true")
    monkeypatch.setenv("ERGONAUT_RUNTIME", "local")
    request = RequestFactory().get("/", HTTP_HOST="localhost", REMOTE_ADDR="127.0.0.1")
    request.user = AnonymousUser()
    with override_settings(**{"ALLOWED_HOSTS": ["localhost"], **overrides}):
        assert not LocalAutoLoginMiddleware(lambda req: req.user)(request).is_authenticated


def test_executor_failure_resolves_result(isolated_runner, monkeypatch):
    def fail_before_execution(_work):
        raise SystemExit("executor failed before running task")

    monkeypatch.setattr(isolated_runner.dispatcher, "_execute", fail_before_execution)
    result = isolated_runner.dispatcher.dispatch(lambda: None, defer_on_commit=False)
    with pytest.raises(SystemExit, match="executor failed"):
        result.get(timeout=1)
    assert result.ready()
