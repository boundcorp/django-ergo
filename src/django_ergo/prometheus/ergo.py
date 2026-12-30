"""Prometheus metrics for bot turns, tools, workers and async work.

Receivers of django_ergo's signals and of ``post_save`` on its models. They only
touch in-memory metrics: no queries (related rows are read only when already
loaded), no message text, and they never raise into the code that saved.
"""

import logging
from contextvars import ContextVar
from functools import wraps

from django.apps import apps
from django.db.models.signals import post_save

from django_ergo import signals

from .metrics import get_metrics

_metric_context = ContextVar("prometheus_metrics", default=None)


class _MetricsProxy:
    def __getattr__(self, name):
        return getattr(_metric_context.get() or get_metrics(), name)


metrics = _MetricsProxy()

logger = logging.getLogger(__name__)

TOKEN_TYPES = ("input", "output", "cache_write", "cache_read", "reasoning")
WORKER_TERMINAL = frozenset(("completed", "failed", "cancelled"))
_UNKNOWN = "unknown"


def _safe(receiver):
    def wrapped(*args, **kwargs):
        try:
            for name in ("instance", "call"):
                obj = kwargs.get(name)
                deferred = getattr(obj, "get_deferred_fields", None)
                if deferred is not None and deferred():
                    return
            receiver(*args, **kwargs)
        except Exception:  # noqa: BLE001 — metrics must never break the caller
            logger.debug("Metrics receiver %s failed", receiver.__name__, exc_info=True)

    wrapped.__name__ = receiver.__name__
    return wrapped


def _label(value) -> str:
    return str(value or "")[:100] or _UNKNOWN


def _cached(instance, field: str):
    """A related row only if it's already loaded (receivers must not query)."""
    descriptor = getattr(type(instance), field)
    return getattr(instance, field) if descriptor.is_cached(instance) else None


@_safe
def call_started(sender, call, bot_name, **kwargs):
    metrics.llm_calls_in_progress.labels(
        bot=_label(bot_name), kind=_label(call.kind)
    ).inc()


@_safe
def call_finished(  # noqa: PLR0913
    sender, call, bot_name, duration, tokens, cost_usd, requests, **kwargs
):
    bot, kind = _label(bot_name), _label(call.kind)
    engine, model, status = (
        _label(call.engine_type),
        _label(call.model_name),
        _label(call.status),
    )
    metrics.llm_calls_in_progress.labels(bot=bot, kind=kind).dec()
    metrics.llm_calls_total.labels(
        bot=bot, kind=kind, engine=engine, model=model, status=status
    ).inc()
    metrics.llm_call_duration_seconds.labels(bot=bot, kind=kind, status=status).observe(
        duration
    )
    if call.status == "failed":
        category = _label(call.error_category or "other")
        metrics.llm_call_errors_total.labels(
            bot=bot, engine=engine, model=model, category=category
        ).inc()
    if requests:
        metrics.llm_requests_total.labels(bot=bot, engine=engine, model=model).inc(
            requests
        )
    for token_type in TOKEN_TYPES:
        if count := tokens.get(token_type):
            metrics.llm_tokens_total.labels(
                bot=bot, engine=engine, model=model, type=token_type
            ).inc(count)
    if cost_usd and cost_usd > 0:
        metrics.llm_cost_usd_total.labels(bot=bot, engine=engine, model=model).inc(
            cost_usd
        )


@_safe
def tool_finished(sender, tool, is_error, duration, **kwargs):
    tool = _label(tool)
    metrics.tool_calls_total.labels(
        tool=tool, outcome="error" if is_error else "ok"
    ).inc()
    metrics.tool_call_duration_seconds.labels(tool=tool).observe(duration)


@_safe
def memory_event(  # noqa: PLR0913
    sender, bot_name, event, outcome, reason="", duration=0.0, count=0, **kwargs
):
    bot = _label(bot_name)
    if event == "prefetch":
        metrics.memory_prefetch_total.labels(
            bot=bot, outcome=_label(outcome), reason=str(reason)[:40]
        ).inc()
        if outcome != "skipped":
            metrics.memory_prefetch_duration_seconds.labels(bot=bot).observe(duration)
            metrics.memory_prefetch_facts.labels(bot=bot).observe(count)
    elif event == "retain":
        metrics.memory_retain_total.labels(
            bot=bot, outcome=_label(outcome), reason=str(reason)[:40]
        ).inc()
    elif event == "pr_sync":
        metrics.memory_pr_sync_total.labels(
            bot=bot, outcome=_label(outcome), reason=str(reason)[:40]
        ).inc(max(count, 1))


def _worker_labels(worker) -> dict:
    state = worker.state if isinstance(worker.state, dict) else {}
    return {
        "bot": _label(worker.bot_name),
        "function": _label(worker.function),
        "agent": str(state.get("agent") or "")[:40],
        "model": str(state.get("model") or "")[:100],
    }


@_safe
def worker_saved(sender, instance, created, update_fields=None, **kwargs):
    labels = _worker_labels(instance)
    if created:
        metrics.workers_started_total.labels(**labels).inc()
        return
    fields = set(update_fields or ())
    if "polls" in fields:
        metrics.worker_polls_total.labels(
            bot=labels["bot"], function=labels["function"]
        ).inc()
    if "completed_at" in fields and instance.status in WORKER_TERMINAL:
        metrics.workers_finished_total.labels(**labels, status=instance.status).inc()
        began = instance.started_at or instance.created_at
        if began and instance.completed_at:
            metrics.worker_duration_seconds.labels(
                bot=labels["bot"], function=labels["function"], status=instance.status
            ).observe(max(0.0, (instance.completed_at - began).total_seconds()))


def _message_source(message) -> str:
    metadata = message.metadata if isinstance(message.metadata, dict) else {}
    for key in ("wake", "recurring_wake", "worker"):
        if metadata.get(key):
            return key
    if message.in_reply_to_id:
        return "reply"
    if message.sender_session_id:
        return "bot"
    if metadata.get("source") or metadata.get("event"):
        return "event"
    return "person"


@_safe
def thread_message_saved(sender, instance, created, **kwargs):
    if created:
        metrics.thread_messages_total.labels(source=_message_source(instance)).inc()


@_safe
def wake_saved(sender, instance, created, update_fields=None, **kwargs):
    bot = _label(instance.bot_name)
    if created:
        metrics.wakes_scheduled_total.labels(bot=bot).inc()
        return
    # wakes.fire() saves exactly these fields once, after claiming the wake.
    if {"status", "thread_message"} <= set(update_fields or ()):
        metrics.wakes_fired_total.labels(bot=bot, status=_label(instance.status)).inc()


@_safe
def recurring_occurrence_saved(sender, instance, created, **kwargs):
    if created:
        schedule = _cached(instance, "schedule")
        metrics.recurring_wake_occurrences_total.labels(
            bot=_label(getattr(schedule, "bot_name", ""))
        ).inc()


@_safe
def schedule_run_saved(sender, instance, created, update_fields=None, **kwargs):
    bot, schedule = _label(instance.bot_name), _label(instance.schedule)
    if created:
        metrics.schedule_runs_total.labels(bot=bot, schedule=schedule).inc()
    elif "completed_at" in set(update_fields or ()):
        metrics.schedule_runs_finished_total.labels(
            bot=bot, schedule=schedule, status=_label(instance.status)
        ).inc()


@_safe
def attention_saved(sender, instance, created, **kwargs):
    metrics.attention_events_total.labels(
        kind=instance.kind
        if instance.kind in ("approval", "decision", "review", "exception")
        else "other",
        status=_label(instance.status),
        event="created" if created else "updated",
    ).inc()


@_safe
def decision_finished(sender, kind, outcome, model, duration, **kwargs):
    metrics.decision_calls_total.labels(
        kind=_label(kind), outcome=_label(outcome), model=_label(model)
    ).inc()
    metrics.decision_duration_seconds.labels(
        kind=_label(kind), outcome=_label(outcome)
    ).observe(duration)


def _with_metrics(receiver, bundle):
    @wraps(receiver)
    def wrapper(*args, **kwargs):
        token = _metric_context.set(bundle)
        try:
            return receiver(*args, **kwargs)
        finally:
            _metric_context.reset(token)

    return wrapper


def connect_ergo(*, prefix=None):
    bundle = get_metrics(prefix)
    bindings = [
        (signals.structured_call_started, call_started),
        (signals.structured_call_finished, call_finished),
        (signals.tool_call_finished, tool_finished),
        (signals.memory_event, memory_event),
    ]
    if hasattr(signals, "decision_finished"):
        bindings.append((signals.decision_finished, decision_finished))
    for signal, receiver in bindings:
        signal.connect(
            _with_metrics(receiver, bundle),
            weak=False,
            dispatch_uid=f"prometheus-{bundle.prefix}-{receiver.__name__}",
        )
    if apps.is_installed("django_ergo.conversation"):
        from django_ergo.conversation import models

        for name, receiver in (
            ("Worker", worker_saved),
            ("ThreadMessage", thread_message_saved),
            ("Wake", wake_saved),
            ("RecurringWakeOccurrence", recurring_occurrence_saved),
            ("ScheduleRun", schedule_run_saved),
        ):
            post_save.connect(
                _with_metrics(receiver, bundle),
                sender=getattr(models, name),
                weak=False,
                dispatch_uid=f"prometheus-{bundle.prefix}-{name}",
            )
    if apps.is_installed("django_ergo.attention"):
        from django_ergo.attention.models import AttentionItem

        post_save.connect(
            _with_metrics(attention_saved, bundle),
            sender=AttentionItem,
            weak=False,
            dispatch_uid=f"prometheus-{bundle.prefix}-attention",
        )
