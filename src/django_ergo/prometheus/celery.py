import logging
import os
import time
from contextvars import ContextVar
from functools import wraps

from celery.signals import beat_init
from celery.signals import before_task_publish
from celery.signals import task_failure
from celery.signals import task_postrun
from celery.signals import task_prerun
from celery.signals import task_retry
from celery.signals import worker_init
from celery.signals import worker_process_shutdown

from .exporter import archive_process
from .exporter import start_exporter
from .metrics import get_metrics

_metric_context = ContextVar("celery_metrics", default=None)


class _MetricsProxy:
    def __getattr__(self, name):
        return getattr(_metric_context.get() or get_metrics(), name)


metrics = _MetricsProxy()

_TASK_START_TIMES = {}


def _task_name(task):
    return getattr(task, "name", None) or "unknown"


def record_task_start(task_id=None, task=None, **kwargs):
    task_name = _task_name(task)
    _TASK_START_TIMES[task_id] = time.perf_counter()
    metrics.celery_task_started_total.labels(task_name=task_name).inc()


def record_task_completion(task_id=None, task=None, state=None, **kwargs):
    task_name = _task_name(task)
    started_at = _TASK_START_TIMES.pop(task_id, None)
    if started_at is not None:
        metrics.celery_task_latency_seconds.labels(task_name=task_name).observe(
            time.perf_counter() - started_at
        )
    if state == "SUCCESS":
        metrics.celery_task_succeeded_total.labels(task_name=task_name).inc()


def record_task_failure(task_id=None, sender=None, **kwargs):
    task_name = _task_name(sender)
    metrics.celery_task_failures_total.labels(task_name=task_name).inc()


def record_task_retry(sender=None, **kwargs):
    metrics.celery_task_retries_total.labels(task_name=_task_name(sender)).inc()


def record_task_published(sender=None, **kwargs):
    # sender is the task name here, not the task.
    metrics.celery_task_published_total.labels(task_name=str(sender or "unknown")).inc()


def serve_worker_metrics(**kwargs):
    # The worker's parent process: prefork children write to the shared directory.
    start_exporter("celery")


def serve_beat_metrics(**kwargs):
    start_exporter("beat")


def archive_child_metrics(**kwargs):
    try:
        archive_process(os.getpid())
    except Exception:  # noqa: BLE001 — never block a child's exit on metrics
        logging.getLogger(__name__).debug("Metrics archive failed", exc_info=True)


def connect_celery(*, prefix=None, exporter=None):
    bundle = get_metrics(prefix)
    for signal, receiver in (
        (task_prerun, record_task_start),
        (task_postrun, record_task_completion),
        (task_failure, record_task_failure),
        (task_retry, record_task_retry),
        (before_task_publish, record_task_published),
        (worker_init, serve_worker_metrics),
        (beat_init, serve_beat_metrics),
        (worker_process_shutdown, archive_child_metrics),
    ):

        def make_receiver(fn):
            @wraps(fn)
            def wrapped(*args, **kwargs):
                token = _metric_context.set(bundle)
                try:
                    if exporter is not None and fn is serve_worker_metrics:
                        return exporter("celery")
                    if exporter is not None and fn is serve_beat_metrics:
                        return exporter("beat")
                    return fn(*args, **kwargs)
                finally:
                    _metric_context.reset(token)

            return wrapped

        signal.connect(
            make_receiver(receiver),
            weak=False,
            dispatch_uid=f"prometheus-{bundle.prefix}-{receiver.__name__}",
        )
