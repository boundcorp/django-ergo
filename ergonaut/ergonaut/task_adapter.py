"""Task protocol for the local dispatcher; distributed installs use Celery unchanged."""

import contextvars
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

try:
    from celery import shared_task
    from celery.exceptions import Retry
except ModuleNotFoundError as exc:
    if (
        exc.name != "celery"
        or os.environ.get("CELERY_BROKER_URL", "").strip()
        or os.environ.get("APP_ENV", "").strip().lower() == "production"
        or os.environ.get("ERGONAUT_RUNTIME", "").strip().lower() not in {"", "local"}
    ):
        raise

    local_tasks = {}

    class Retry(Exception):
        def __init__(self, *, exc=None, sig=None):
            super().__init__(str(exc or "retry"))
            self.sig = sig

    class LocalTask:
        def __init__(self, function, **options):
            self.run = function
            self.name = options.get("name", function.__name__)
            self.bind = options.get("bind", False)
            self.queue = options.get("queue")
            self.max_retries = options.get("max_retries", 3)
            self.default_retry_delay = 180
            self._requests = contextvars.ContextVar(self.name, default=())

        @property
        def request(self):
            stack = self._requests.get()
            return stack[-1] if stack else SimpleNamespace(retries=0, is_eager=False, id=None, args=(), kwargs={})

        def push_request(self, **kwargs):
            self._requests.set((*self._requests.get(), SimpleNamespace(**kwargs)))

        def pop_request(self):
            self._requests.set(self._requests.get()[:-1])

        def __call__(self, *args, **kwargs):
            return self.run(self, *args, **kwargs) if self.bind else self.run(*args, **kwargs)

        def retry(
            self, args=None, kwargs=None, exc=None, countdown=None, eta=None, max_retries=None, throw=True, **options
        ):
            request = self.request
            retries = request.retries + 1
            limit = self.max_retries if max_retries is None else max_retries
            if limit is not None and retries > limit:
                raise exc or RuntimeError(f"Retry limit exceeded for {self.name}")
            sig = SimpleNamespace(
                args=request.args if args is None else args,
                kwargs=request.kwargs if kwargs is None else kwargs,
                options={
                    "countdown": self.default_retry_delay if countdown is None and eta is None else countdown,
                    "eta": eta,
                    "retries": retries,
                },
            )
            retry = Retry(exc=exc, sig=sig)
            if throw:
                raise retry
            from ergonaut.apps.bots.local_runner import _current_local_execution

            dispatcher = _current_local_execution.get()
            if dispatcher is not None:
                dispatcher.dispatch(
                    self,
                    args=tuple(sig.args),
                    kwargs=sig.kwargs,
                    countdown=sig.options["countdown"],
                    eta=eta,
                    retries=retries,
                    defer_on_commit=False,
                    task_id=request.id,
                )
            return retry

        def delay(self, *args, **kwargs):
            return self.apply_async(args, kwargs)

        def apply_async(self, args=(), kwargs=None, **options):
            from ergonaut.apps.bots.local_runner import get_local_runner

            supported = {key: options[key] for key in ("countdown", "eta", "queue") if key in options}
            return get_local_runner().dispatcher.dispatch(self, args=tuple(args), kwargs=kwargs or {}, **supported)

    def shared_task(function=None, **options):
        def decorate(func):
            task = LocalTask(func, **options)
            local_tasks[task.name] = task
            return task

        return decorate(function) if function is not None else decorate


class local_crontab:
    """The minute/daily UTC schedules used by Ergonaut's built-in local jobs."""

    def __init__(self, *, hour="*", minute="*"):
        self.hour = hour if hour == "*" else int(hour)
        self.minute = minute if minute == "*" else int(minute)
        if self.hour != "*" and not 0 <= self.hour <= 23:
            raise ValueError("hour must be 0..23 or '*'")
        if self.minute != "*" and not 0 <= self.minute <= 59:
            raise ValueError("minute must be 0..59 or '*'")

    def is_due(self, last_run_at):
        now = datetime.now(UTC)
        target = now.replace(second=0, microsecond=0)
        while (self.hour != "*" and target.hour != self.hour) or (self.minute != "*" and target.minute != self.minute):
            target -= timedelta(minutes=1)
        return last_run_at < target, 60 - now.second


__all__ = ["Retry", "local_crontab", "shared_task"]
