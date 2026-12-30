"""In-process single-process local runtime (`ERGONAUT_RUNTIME=local`).

Provides an isolated dual-pool task dispatcher (``turn_pool`` and
``bot_task_pool``), a thread-safe delayed timer heap, an in-process scheduler
for ``settings.CELERY_BEAT_SCHEDULE``, boot-time crash recovery, a sub-50ms
per-session SSE event notifier without Redis, and strict loopback validation
for ``ERGONAUT_LOCAL_AUTO_LOGIN``.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import itertools
import logging
import os
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

TURN_TASK_NAMES = frozenset(
    {
        "ergonaut.run_turn",
        "ergonaut.revalidate_pending",
        "ergonaut.deliver_thread_message",
        "ergonaut.recover_delegate_approval",
    }
)

_TRUTHY = frozenset({"1", "true", "t", "y", "yes", "on"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_LOOPBACK_REMOTE_ADDRS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})

_current_local_execution: ContextVar[LocalDispatcher | None] = ContextVar("ergonaut_local_execution", default=None)

_runner_lock = threading.Lock()
_runner: LocalRunner | None = None


def _in_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST")) or "pytest" in sys.modules


def _positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


def is_local_runtime() -> bool:
    """Return True when the in-process local runtime should handle background work."""
    runtime = os.environ.get("ERGONAUT_RUNTIME", "").strip().lower()
    if runtime == "local":
        return True
    if runtime:
        return False
    if _in_pytest():
        return False
    if os.environ.get("CELERY_BROKER_URL", "").strip():
        return False
    try:
        from django.conf import settings

        if settings.configured and getattr(settings, "CELERY_BROKER_URL", None):
            return False
    except Exception:  # noqa: BLE001 — settings may not be configured yet
        pass
    return True


def local_auto_login_enabled(env: dict[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get("ERGONAUT_LOCAL_AUTO_LOGIN", "").strip().lower() in _TRUTHY


def _strip_brackets(host: str) -> str:
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def is_loopback_host(host: str | None) -> bool:
    """Return True only for exact loopback bind hosts: 127.0.0.1, localhost, ::1."""
    if not host:
        return False
    normalized = _strip_brackets(host.strip().lower())
    return normalized in _LOOPBACK_HOSTS


def is_loopback_http_host(host_header: str | None) -> bool:
    """Validate an HTTP Host header (with optional :port) as strictly loopback."""
    if not host_header:
        return False
    raw = host_header.strip().lower()
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return False
        host_part = raw[1:end]
        rest = raw[end + 1 :]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return False
        return host_part in _LOOPBACK_HOSTS
    if raw.count(":") == 1:
        host_part, port_part = raw.split(":", 1)
        if not port_part.isdigit():
            return False
        return host_part in _LOOPBACK_HOSTS
    return raw in _LOOPBACK_HOSTS


def is_loopback_remote_addr(remote_addr: str | None) -> bool:
    if not remote_addr:
        return False
    return _strip_brackets(remote_addr.strip().lower()) in _LOOPBACK_REMOTE_ADDRS


def _argv_bind_host(argv: list[str] | None = None) -> str | None:
    args = list(sys.argv[1:] if argv is None else argv)
    for idx, token in enumerate(args):
        if token == "--host" and idx + 1 < len(args):
            return args[idx + 1]
        if token.startswith("--host="):
            return token.split("=", 1)[1]
    if "runserver" in args:
        pos = args.index("runserver")
        for token in args[pos + 1 :]:
            if token.startswith("-"):
                continue
            if ":" in token and not token.startswith("["):
                return token.rsplit(":", 1)[0]
            if token.startswith("["):
                return token.split("]", 1)[0] + "]"
            return token
    return None


def validate_local_auto_login(bind_host: str | None = None, env: dict[str, str] | None = None) -> None:
    """Fail fast if ERGONAUT_LOCAL_AUTO_LOGIN is enabled outside a loopback local host."""
    source = os.environ if env is None else env
    if not local_auto_login_enabled(source):
        return

    runtime = source.get("ERGONAUT_RUNTIME", "").strip().lower()
    app_env = source.get("APP_ENV", "").strip().lower()
    if app_env == "production":
        raise ValueError("ERGONAUT_LOCAL_AUTO_LOGIN cannot be enabled when APP_ENV=production")
    if runtime and runtime != "local":
        raise ValueError(f"ERGONAUT_LOCAL_AUTO_LOGIN requires local runtime, got ERGONAUT_RUNTIME={runtime!r}")
    if runtime != "local" and source.get("CELERY_BROKER_URL", "").strip():
        raise ValueError("ERGONAUT_LOCAL_AUTO_LOGIN cannot be enabled when CELERY_BROKER_URL is set")

    allowed_raw = source.get("ERGONAUT_ALLOWED_HOSTS", "").strip()
    if allowed_raw:
        hosts = [h.strip() for h in allowed_raw.split(",") if h.strip()]
        bad = [h for h in hosts if not is_loopback_host(h)]
        if bad:
            raise ValueError(f"ERGONAUT_LOCAL_AUTO_LOGIN requires loopback ERGONAUT_ALLOWED_HOSTS, rejected: {bad!r}")

    candidate = (
        bind_host
        or source.get("ERGONAUT_BIND_HOST")
        or source.get("UVICORN_HOST")
        or source.get("ERGONAUT_HOST")
        or _argv_bind_host()
    )
    if candidate is not None and not is_loopback_host(candidate):
        raise ValueError(
            f"ERGONAUT_LOCAL_AUTO_LOGIN refuses non-loopback bind host {candidate!r}; "
            "only 127.0.0.1, localhost, or ::1 is allowed"
        )


@dataclass(eq=False)
class _SessionSubscriber:
    loop: asyncio.AbstractEventLoop
    wake: asyncio.Event
    generation: int = 0


class SessionEventNotifier:
    """Thread-safe per-session event bus for sub-50ms SSE wakeups without Redis."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[str, set[_SessionSubscriber]] = {}
        self._closed = False

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def reopen(self) -> None:
        with self._lock:
            self._closed = False

    def subscribe(self, session_id: Any, loop: asyncio.AbstractEventLoop | None = None) -> _SessionSubscriber:
        target_loop = loop or asyncio.get_running_loop()
        sub = _SessionSubscriber(loop=target_loop, wake=asyncio.Event())
        key = str(session_id)
        with self._lock:
            if self._closed:
                sub.wake.set()
            self._subscribers.setdefault(key, set()).add(sub)
        return sub

    def unsubscribe(self, session_id: Any, subscriber: _SessionSubscriber) -> None:
        key = str(session_id)
        with self._lock:
            subs = self._subscribers.get(key)
            if subs is not None:
                subs.discard(subscriber)
                if not subs:
                    self._subscribers.pop(key, None)

    def notify(self, session_id: Any) -> int:
        if not session_id:
            return 0
        key = str(session_id)
        with self._lock:
            subs = list(self._subscribers.get(key, ()))
            for sub in subs:
                sub.generation += 1
        woken = 0
        for sub in subs:
            with contextlib.suppress(RuntimeError):
                sub.loop.call_soon_threadsafe(sub.wake.set)
                woken += 1
        return woken

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            all_subs = [sub for subs in self._subscribers.values() for sub in subs]
            for sub in all_subs:
                sub.generation += 1
        for sub in all_subs:
            with contextlib.suppress(RuntimeError):
                sub.loop.call_soon_threadsafe(sub.wake.set)

    def subscriber_count(self, session_id: Any | None = None) -> int:
        with self._lock:
            if session_id is not None:
                return len(self._subscribers.get(str(session_id), ()))
            return sum(len(subs) for subs in self._subscribers.values())


class LocalTaskResult:
    """Celery AsyncResult-compatible handle backed by an in-process completion event."""

    def __init__(self, task_id: str | None = None) -> None:
        self.id = task_id or uuid.uuid4().hex
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._result: Any = None
        self._exc: BaseException | None = None
        self._cancelled = False
        self._callbacks: list[Any] = []

    def ready(self) -> bool:
        return self._done.is_set()

    def cancelled(self) -> bool:
        return self._cancelled

    def set_result(self, value: Any) -> None:
        with self._lock:
            if self._done.is_set():
                return
            self._result = value
            self._done.set()
            callbacks = list(self._callbacks)
            self._callbacks.clear()
        for cb in callbacks:
            with contextlib.suppress(Exception):
                cb(self)

    def set_exception(self, exc: BaseException) -> None:
        with self._lock:
            if self._done.is_set():
                return
            self._exc = exc
            self._done.set()
            callbacks = list(self._callbacks)
            self._callbacks.clear()
        for cb in callbacks:
            with contextlib.suppress(Exception):
                cb(self)

    def cancel(self) -> None:
        with self._lock:
            if self._done.is_set():
                return
            self._cancelled = True
            self._done.set()
            callbacks = list(self._callbacks)
            self._callbacks.clear()
        for cb in callbacks:
            with contextlib.suppress(Exception):
                cb(self)

    def add_done_callback(self, callback) -> None:
        run_now = False
        with self._lock:
            if self._done.is_set():
                run_now = True
            else:
                self._callbacks.append(callback)
        if run_now:
            with contextlib.suppress(Exception):
                callback(self)

    def get(self, timeout: float | None = None, **_kwargs) -> Any:
        if not self._done.wait(timeout=timeout):
            raise TimeoutError(f"Local task {self.id} timed out after {timeout}s")
        if self._cancelled:
            raise RuntimeError(f"Local task {self.id} was cancelled")
        if self._exc is not None:
            raise self._exc
        return self._result


@dataclass(slots=True)
class _ScheduledWork:
    task: Any
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    pool_name: str
    result: LocalTaskResult
    retries: int = 0


def _task_name(task: Any) -> str:
    return getattr(task, "name", None) or getattr(task, "__name__", str(task))


def _resolve_delay(countdown: float | None = None, eta: Any = None) -> float:
    if countdown is not None:
        return max(0.0, float(countdown))
    if eta is not None:
        if isinstance(eta, str):
            eta = datetime.fromisoformat(eta)
        if isinstance(eta, datetime):
            now = datetime.now(eta.tzinfo or UTC)
            target = eta if eta.tzinfo is not None else eta.replace(tzinfo=UTC)
            return max(0.0, (target - now).total_seconds())
    return 0.0


def _in_real_atomic_block() -> bool:
    """True when inside a non-TestCase transaction.atomic() that will commit."""
    try:
        from django.db import connection

        if not connection.in_atomic_block:
            return False
        return not any(getattr(block, "_from_testcase", False) for block in connection.atomic_blocks)
    except Exception:  # noqa: BLE001
        return False


class LocalDispatcher:
    """Dual-pool task dispatcher with a delayed timer heap and DB connection hygiene."""

    def __init__(
        self,
        *,
        turn_workers: int | None = None,
        task_workers: int | None = None,
    ) -> None:
        self.turn_workers = (
            max(1, turn_workers) if turn_workers is not None else _positive_int_env("ERGONAUT_LOCAL_TURN_WORKERS", 8)
        )
        self.task_workers = (
            max(1, task_workers) if task_workers is not None else _positive_int_env("ERGONAUT_LOCAL_TASK_WORKERS", 4)
        )
        self._lifecycle_lock = threading.Lock()
        self._started = False
        self._stopping = False
        self.turn_pool: ThreadPoolExecutor | None = None
        self.bot_task_pool: ThreadPoolExecutor | None = None

        self._timer_cond = threading.Condition()
        self._timer_heap: list[tuple[float, int, _ScheduledWork]] = []
        self._timer_seq = itertools.count()
        self._timer_thread: threading.Thread | None = None
        self._inflight_futures: set[Future] = set()
        self._futures_lock = threading.Lock()

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._started and not self._stopping:
                return
            self._stopping = False
            self.turn_pool = ThreadPoolExecutor(
                max_workers=self.turn_workers,
                thread_name_prefix="ergonaut-turn",
            )
            self.bot_task_pool = ThreadPoolExecutor(
                max_workers=self.task_workers,
                thread_name_prefix="ergonaut-task",
            )
            self._timer_thread = threading.Thread(
                target=self._timer_loop,
                name="ergonaut-local-timer",
                daemon=True,
            )
            self._timer_thread.start()
            self._started = True

    def ensure_started(self) -> bool:
        with self._lifecycle_lock:
            if self._stopping:
                return False
            if self._started:
                return True
        self.start()
        return True

    def pool_for(self, task: Any, queue: str | None = None) -> str:
        name = _task_name(task)
        if name in TURN_TASK_NAMES:
            return "turn"
        target_queue = queue or getattr(task, "queue", None)
        if not target_queue:
            try:
                from django.conf import settings

                if settings.configured:
                    route = getattr(settings, "CELERY_TASK_ROUTES", {}).get(name) or {}
                    target_queue = route.get("queue")
            except Exception:  # noqa: BLE001
                pass
        turn_queue = os.environ.get("ERGONAUT_TURN_QUEUE", "").strip() or "celery"
        if target_queue == "turns" or (turn_queue != "celery" and target_queue == turn_queue):
            return "turn"
        return "task"

    def dispatch(
        self,
        task: Any,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
        *,
        countdown: float | None = None,
        eta: Any = None,
        queue: str | None = None,
        retries: int = 0,
        defer_on_commit: bool = True,
        task_id: str | None = None,
        result: LocalTaskResult | None = None,
    ) -> LocalTaskResult:
        kw = dict(kwargs or {})
        res = result or LocalTaskResult(task_id=task_id)
        pool_name = self.pool_for(task, queue=queue)
        delay = _resolve_delay(countdown=countdown, eta=eta)
        work = _ScheduledWork(
            task=task,
            args=tuple(args),
            kwargs=kw,
            pool_name=pool_name,
            result=res,
            retries=retries,
        )

        def submit_now() -> None:
            if not self.ensure_started():
                res.cancel()
                return
            if delay > 0:
                self._schedule_delayed(work, delay)
            else:
                self._submit_work(work)

        if defer_on_commit and _in_real_atomic_block():
            from django.db import transaction

            transaction.on_commit(submit_now)
        else:
            submit_now()
        return res

    def _schedule_delayed(self, work: _ScheduledWork, delay: float) -> None:
        run_at = time.monotonic() + delay
        with self._timer_cond:
            if self._stopping:
                work.result.cancel()
                return
            heapq.heappush(self._timer_heap, (run_at, next(self._timer_seq), work))
            self._timer_cond.notify()

    def _timer_loop(self) -> None:
        while True:
            work: _ScheduledWork | None = None
            with self._timer_cond:
                while not self._stopping and not self._timer_heap:
                    self._timer_cond.wait()
                if self._stopping:
                    break
                run_at, _, candidate = self._timer_heap[0]
                remaining = run_at - time.monotonic()
                if remaining > 0:
                    self._timer_cond.wait(timeout=remaining)
                    continue
                heapq.heappop(self._timer_heap)
                work = candidate
            if work is not None:
                self._submit_work(work)

    def _submit_work(self, work: _ScheduledWork) -> None:
        with self._lifecycle_lock:
            if self._stopping or not self._started:
                work.result.cancel()
                return
            executor = self.turn_pool if work.pool_name == "turn" else self.bot_task_pool
            if executor is None:
                work.result.cancel()
                return
            try:
                future = executor.submit(self._execute, work)
            except RuntimeError:
                work.result.cancel()
                return
            with self._futures_lock:
                self._inflight_futures.add(future)
            future.add_done_callback(self._discard_future)

    def _discard_future(self, future: Future) -> None:
        with self._futures_lock:
            self._inflight_futures.discard(future)

    def _execute(self, work: _ScheduledWork) -> None:
        from celery.exceptions import Retry
        from django.db import close_old_connections, connections

        task = work.task
        task_name = _task_name(task)
        pushed = False
        token = _current_local_execution.set(self)
        close_old_connections()
        try:
            if hasattr(task, "push_request"):
                task.push_request(
                    id=work.result.id,
                    retries=work.retries,
                    is_eager=False,
                    called_directly=False,
                    args=list(work.args),
                    kwargs=dict(work.kwargs),
                )
                pushed = True
            value = task(*work.args, **work.kwargs)
        except Retry as retry_exc:
            sig = getattr(retry_exc, "sig", None)
            if sig is not None:
                self.dispatch(
                    task,
                    args=tuple(getattr(sig, "args", work.args) or ()),
                    kwargs=dict(getattr(sig, "kwargs", work.kwargs) or {}),
                    countdown=sig.options.get("countdown"),
                    eta=sig.options.get("eta"),
                    retries=int(sig.options.get("retries", work.retries + 1)),
                    defer_on_commit=False,
                    task_id=work.result.id,
                    result=work.result,
                )
            else:
                logger.info("Local task %s requested retry without signature", task_name)
                work.result.set_exception(retry_exc)
        except Exception as exc:
            logger.exception("Local task %s failed", task_name)
            work.result.set_exception(exc)
        else:
            work.result.set_result(value)
        finally:
            if pushed:
                with contextlib.suppress(Exception):
                    task.pop_request()
            _current_local_execution.reset(token)
            with contextlib.suppress(Exception):
                connections.close_all()

    def pending_timer_count(self) -> int:
        with self._timer_cond:
            return len(self._timer_heap)

    def shutdown(self, *, wait: bool = True, timeout: float = 10.0) -> None:
        with self._lifecycle_lock:
            if not self._started and not self._stopping:
                return
            self._stopping = True
            turn_pool = self.turn_pool
            bot_task_pool = self.bot_task_pool
            timer_thread = self._timer_thread

        with self._timer_cond:
            while self._timer_heap:
                _, _, item = heapq.heappop(self._timer_heap)
                item.result.cancel()
            self._timer_cond.notify_all()

        if timer_thread is not None and timer_thread.is_alive():
            timer_thread.join(timeout=min(timeout, 5.0))

        for pool in (turn_pool, bot_task_pool):
            if pool is not None:
                pool.shutdown(wait=wait, cancel_futures=True)

        with self._lifecycle_lock:
            self.turn_pool = None
            self.bot_task_pool = None
            self._timer_thread = None
            self._started = False


class LocalScheduler:
    """In-process beat scheduler driving ``settings.CELERY_BEAT_SCHEDULE``."""

    def __init__(
        self,
        dispatcher: LocalDispatcher,
        *,
        tick_interval: float = 5.0,
    ) -> None:
        self.dispatcher = dispatcher
        self.tick_interval = max(0.01, float(tick_interval))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._last_run: dict[str, datetime] = {}
        self._tasks_imported = False

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            now = datetime.now(UTC)
            for name in self._schedule_entries():
                self._last_run.setdefault(name, now)
            self._thread = threading.Thread(
                target=self._run,
                name="ergonaut-local-scheduler",
                daemon=True,
            )
            self._thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            self._thread = None
            self._in_flight.clear()

    def _schedule_entries(self) -> dict[str, dict[str, Any]]:
        try:
            from django.conf import settings

            return dict(getattr(settings, "CELERY_BEAT_SCHEDULE", {}) or {})
        except Exception:  # noqa: BLE001
            return {}

    def resolve_task(self, task_name: str):
        from ergonaut.celery import app

        if not self._tasks_imported:
            with contextlib.suppress(Exception):
                app.loader.import_default_modules()
            self._tasks_imported = True
        task = app.tasks.get(task_name)
        if task is None:
            with contextlib.suppress(Exception):
                app.loader.import_default_modules()
                task = app.tasks.get(task_name)
        return task

    @staticmethod
    def _is_due(schedule: Any, last_run_at: datetime, now: datetime) -> bool:
        if isinstance(schedule, int | float):
            return (now - last_run_at).total_seconds() >= float(schedule)
        if isinstance(schedule, timedelta):
            return (now - last_run_at) >= schedule
        is_due_fn = getattr(schedule, "is_due", None)
        if callable(is_due_fn):
            due_state = is_due_fn(last_run_at)
            return bool(due_state[0])
        return False

    def tick(self, *, now: datetime | None = None) -> list[str]:
        current = now or datetime.now(UTC)
        entries = self._schedule_entries()
        dispatched: list[str] = []
        for name, spec in entries.items():
            if self._stop_event.is_set():
                break
            task_name = spec.get("task")
            schedule = spec.get("schedule")
            if not task_name or schedule is None:
                continue
            with self._lock:
                if name in self._in_flight:
                    continue
                last_run = self._last_run.setdefault(name, current)
                if not self._is_due(schedule, last_run, current):
                    continue
                task = self.resolve_task(task_name)
                if task is None:
                    logger.warning("LocalScheduler could not resolve task %s for job %s", task_name, name)
                    self._last_run[name] = current
                    continue
                self._in_flight.add(name)
                self._last_run[name] = current

            args = tuple(spec.get("args") or ())
            kwargs = dict(spec.get("kwargs") or {})
            result = self.dispatcher.dispatch(
                task,
                args=args,
                kwargs=kwargs,
                queue="bot_tasks",
                defer_on_commit=False,
            )
            result.add_done_callback(lambda _res, job=name: self._mark_finished(job))
            dispatched.append(name)
        return dispatched

    def _mark_finished(self, name: str) -> None:
        with self._lock:
            self._in_flight.discard(name)

    def _run(self) -> None:
        while not self._stop_event.wait(self.tick_interval):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 — scheduler must survive transient errors
                logger.exception("LocalScheduler tick failed")


class LocalRunner:
    """Top-level coordinator for single-process local runtime execution."""

    def __init__(
        self,
        *,
        turn_workers: int | None = None,
        task_workers: int | None = None,
        scheduler_interval: float = 5.0,
        enable_scheduler: bool = True,
        enable_boot_recovery: bool = True,
    ) -> None:
        self.notifier = SessionEventNotifier()
        self.dispatcher = LocalDispatcher(turn_workers=turn_workers, task_workers=task_workers)
        self.scheduler = LocalScheduler(self.dispatcher, tick_interval=scheduler_interval)
        self.enable_scheduler = enable_scheduler
        self.enable_boot_recovery = enable_boot_recovery
        self._lock = threading.Lock()
        self._started = False

    @property
    def started(self) -> bool:
        with self._lock:
            return self._started

    def start(self) -> LocalRunner:
        with self._lock:
            if self._started:
                return self
            self.notifier.reopen()
            self.dispatcher.start()
            if self.enable_boot_recovery:
                self.submit_boot_recovery()
            if self.enable_scheduler:
                self.scheduler.start()
            self._started = True
            logger.info(
                "Started LocalRunner (turn_workers=%d, task_workers=%d)",
                self.dispatcher.turn_workers,
                self.dispatcher.task_workers,
            )
            return self

    def submit_boot_recovery(self) -> LocalTaskResult:
        def _recover_on_boot() -> None:
            for task_name in ("ergonaut.recover_dead_turns", "ergonaut.resume_workers"):
                task = self.scheduler.resolve_task(task_name)
                if task is None:
                    continue
                try:
                    task()
                except Exception:  # noqa: BLE001 — never crash startup recovery
                    logger.exception("Boot recovery task %s failed", task_name)

        return self.dispatcher.dispatch(
            _recover_on_boot,
            queue="bot_tasks",
            defer_on_commit=False,
        )

    def shutdown(self, *, wait: bool = True, timeout: float = 10.0) -> None:
        with self._lock:
            self._started = False
        self.scheduler.stop(timeout=min(timeout, 5.0))
        self.notifier.close_all()
        self.dispatcher.shutdown(wait=wait, timeout=timeout)
        logger.info("Stopped LocalRunner")


def get_local_runner() -> LocalRunner:
    global _runner
    with _runner_lock:
        if _runner is None:
            _runner = LocalRunner()
        return _runner


def shutdown_local_runner(*, wait: bool = True, timeout: float = 10.0) -> None:
    global _runner
    with _runner_lock:
        runner = _runner
        _runner = None
    if runner is not None:
        runner.shutdown(wait=wait, timeout=timeout)


def notify_session(session_id: Any) -> int:
    with _runner_lock:
        runner = _runner
    if runner is None:
        return 0
    return runner.notifier.notify(session_id)


def dispatch_task(
    task: Any,
    *args: Any,
    countdown: float | None = None,
    eta: Any = None,
    queue: str | None = None,
    kwargs: dict[str, Any] | None = None,
    defer_on_commit: bool = True,
    **options: Any,
):
    """Dispatch a Celery task to LocalRunner when local mode is active, else Celery."""
    kw = dict(kwargs or {})
    if is_local_runtime():
        runner = get_local_runner()
        return runner.dispatcher.dispatch(
            task,
            args=args,
            kwargs=kw,
            countdown=countdown,
            eta=eta,
            queue=queue,
            defer_on_commit=defer_on_commit,
        )
    if countdown is None and eta is None and queue is None and not options:
        return task.delay(*args, **kw)
    apply_opts = dict(options)
    if countdown is not None:
        apply_opts["countdown"] = countdown
    if eta is not None:
        apply_opts["eta"] = eta
    if queue is not None:
        apply_opts["queue"] = queue
    return task.apply_async(args, kw, **apply_opts)
