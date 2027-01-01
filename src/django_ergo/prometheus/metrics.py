"""Registry-scoped Prometheus metrics."""

import threading

from prometheus_client import REGISTRY
from prometheus_client import Counter
from prometheus_client import Gauge
from prometheus_client import Histogram

from .config import get_metric_prefix


class MetricSet:
    def __init__(self, prefix, registry):
        self.prefix = prefix
        self.http_requests_total = Counter(
            f"{prefix}_http_requests_total",
            "Total HTTP requests handled by Django.",
            registry=registry,
            labelnames=("host", "method", "route", "status_code", "status_class"),
        )

        self.http_request_duration_seconds = Histogram(
            f"{prefix}_http_request_duration_seconds",
            "HTTP latency until the response is returned, excluding streaming iteration.",
            registry=registry,
            labelnames=("host", "method", "route"),
            buckets=(
                0.01,
                0.025,
                0.05,
                0.1,
                0.25,
                0.5,
                1.0,
                2.5,
                5.0,
                10.0,
                float("inf"),
            ),
        )

        self.http_request_db_queries = Histogram(
            f"{prefix}_http_request_db_queries",
            "Database executions before the response is returned (not streaming iteration).",
            registry=registry,
            labelnames=("host", "method", "route"),
            buckets=(0, 1, 2, 5, 10, 20, 50, 100, 250, 500, float("inf")),
        )

        self.http_request_db_duration_seconds = Histogram(
            f"{prefix}_http_request_db_duration_seconds",
            "Database execution time before the response is returned.",
            registry=registry,
            labelnames=("host", "method", "route"),
            buckets=(
                0.001,
                0.005,
                0.01,
                0.025,
                0.05,
                0.1,
                0.25,
                0.5,
                1.0,
                5.0,
                float("inf"),
            ),
        )

        self.http_request_phase_duration_seconds = Histogram(
            f"{prefix}_http_request_phase_duration_seconds",
            "Named request phase time before the response is returned.",
            registry=registry,
            labelnames=("host", "method", "route", "phase"),
            buckets=(
                0.001,
                0.005,
                0.01,
                0.025,
                0.05,
                0.1,
                0.25,
                0.5,
                1.0,
                5.0,
                float("inf"),
            ),
        )

        self.http_response_size_bytes = Histogram(
            f"{prefix}_http_response_size_bytes",
            "Buffered response body size; streaming responses are not inspected.",
            registry=registry,
            labelnames=("host", "method", "route"),
            buckets=(
                0,
                512,
                1024,
                4096,
                16384,
                65536,
                262144,
                1048576,
                4194304,
                float("inf"),
            ),
        )

        self.celery_task_started_total = Counter(
            f"{prefix}_celery_task_started_total",
            "Total Celery tasks started.",
            registry=registry,
            labelnames=("task_name",),
        )

        self.celery_task_succeeded_total = Counter(
            f"{prefix}_celery_task_succeeded_total",
            "Total Celery tasks completed successfully.",
            registry=registry,
            labelnames=("task_name",),
        )

        self.celery_task_failures_total = Counter(
            f"{prefix}_celery_task_failures_total",
            "Total Celery tasks that raised an exception.",
            registry=registry,
            labelnames=("task_name",),
        )

        self.celery_task_latency_seconds = Histogram(
            f"{prefix}_celery_task_latency_seconds",
            "Celery task runtime in seconds.",
            registry=registry,
            labelnames=("task_name",),
            buckets=(
                0.01,
                0.05,
                0.1,
                0.25,
                0.5,
                1.0,
                2.5,
                5.0,
                10.0,
                30.0,
                60.0,
                float("inf"),
            ),
        )

        self.celery_task_retries_total = Counter(
            f"{prefix}_celery_task_retries_total",
            "Total Celery task retries requested.",
            registry=registry,
            labelnames=("task_name",),
        )

        self.celery_task_published_total = Counter(
            f"{prefix}_celery_task_published_total",
            "Celery tasks sent to the broker by this process (in beat: schedules fired).",
            registry=registry,
            labelnames=("task_name",),
        )

        # ---------------------------------------------------------------------------
        # Bots: turns (structured calls), model tokens and cost, tools
        #
        # Labels are bounded by configuration: bot names, engine types, model IDs the
        # bots are allowed to use, call kinds and tool names defined in code or bot
        # folders. Never chat, thread, user or worker IDs, and never message text.
        # ---------------------------------------------------------------------------

        self._LONG_BUCKETS = (
            0.5,
            1.0,
            2.5,
            5.0,
            10.0,
            20.0,
            30.0,
            60.0,
            120.0,
            300.0,
            600.0,
            1800.0,
            float("inf"),
        )

        self.llm_calls_total = Counter(
            f"{prefix}_llm_calls_total",
            "Structured call runs (bot turns and standalone calls) by how they ended.",
            registry=registry,
            labelnames=("bot", "kind", "engine", "model", "status"),
        )

        self.llm_call_errors_total = Counter(
            f"{prefix}_llm_call_errors_total",
            "Structured call runs that failed, by error category (api, crash, budget, refusal, ...).",
            registry=registry,
            labelnames=("bot", "engine", "model", "category"),
        )

        self.llm_call_duration_seconds = Histogram(
            f"{prefix}_llm_call_duration_seconds",
            "Wall time of one structured call run, model requests and tool calls included.",
            registry=registry,
            labelnames=("bot", "kind", "status"),
            buckets=self._LONG_BUCKETS,
        )

        self.llm_calls_in_progress = Gauge(
            f"{prefix}_llm_calls_in_progress",
            "Structured call runs executing right now.",
            registry=registry,
            labelnames=("bot", "kind"),
            multiprocess_mode="livesum",
        )

        self.llm_requests_total = Counter(
            f"{prefix}_llm_requests_total",
            "Model responses received inside structured calls.",
            registry=registry,
            labelnames=("bot", "engine", "model"),
        )

        self.llm_tokens_total = Counter(
            f"{prefix}_llm_tokens_total",
            "Model tokens by type: input (uncached), output, cache_write, cache_read, reasoning (part of output).",
            registry=registry,
            labelnames=("bot", "engine", "model", "type"),
        )

        self.llm_cost_usd_total = Counter(
            f"{prefix}_llm_cost_usd_total",
            "Estimated model cost in USD from list prices (unpriced models add nothing).",
            registry=registry,
            labelnames=("bot", "engine", "model"),
        )

        self.tool_calls_total = Counter(
            f"{prefix}_tool_calls_total",
            "Tool calls dispatched to toolkits, by outcome (ok or error).",
            registry=registry,
            labelnames=("tool", "outcome"),
        )

        self.tool_call_duration_seconds = Histogram(
            f"{prefix}_tool_call_duration_seconds",
            "Tool call runtime in seconds.",
            registry=registry,
            labelnames=("tool",),
            buckets=(
                0.01,
                0.05,
                0.1,
                0.25,
                0.5,
                1.0,
                2.5,
                5.0,
                10.0,
                30.0,
                60.0,
                300.0,
                float("inf"),
            ),
        )

        # ---------------------------------------------------------------------------
        # Workers (Orca / local-shell coding agents, @bot_task workers) and async work
        # ---------------------------------------------------------------------------

        self.workers_started_total = Counter(
            f"{prefix}_workers_started_total",
            "Workers created. function is agent:<manager>, task:<name> or <plugin>:<name>.",
            registry=registry,
            labelnames=("bot", "function", "agent", "model"),
        )

        self.workers_finished_total = Counter(
            f"{prefix}_workers_finished_total",
            "Workers that reached completed, failed or cancelled.",
            registry=registry,
            labelnames=("bot", "function", "agent", "model", "status"),
        )

        self.worker_duration_seconds = Histogram(
            f"{prefix}_worker_duration_seconds",
            "Worker lifetime from first start (or creation) to finish.",
            registry=registry,
            labelnames=("bot", "function", "status"),
            buckets=(
                10.0,
                30.0,
                60.0,
                300.0,
                600.0,
                1800.0,
                3600.0,
                7200.0,
                14400.0,
                43200.0,
                86400.0,
                float("inf"),
            ),
        )

        self.worker_polls_total = Counter(
            f"{prefix}_worker_polls_total",
            "Worker steps claimed (each poll of an agent's watcher, each task step).",
            registry=registry,
            labelnames=("bot", "function"),
        )

        self.thread_messages_total = Counter(
            f"{prefix}_thread_messages_total",
            "Async thread messages queued for a bot session, by source (person, bot, reply, wake, recurring_wake, worker, event).",
            registry=registry,
            labelnames=("source",),
        )

        self.wakes_scheduled_total = Counter(
            f"{prefix}_wakes_scheduled_total",
            "One-off self-wakes bots scheduled.",
            registry=registry,
            labelnames=("bot",),
        )

        self.wakes_fired_total = Counter(
            f"{prefix}_wakes_fired_total",
            "One-off self-wakes that fired (status fired or failed).",
            registry=registry,
            labelnames=("bot", "status"),
        )

        self.recurring_wake_occurrences_total = Counter(
            f"{prefix}_recurring_wake_occurrences_total",
            "Recurring wake occurrences created (each is one wake turn queued).",
            registry=registry,
            labelnames=("bot",),
        )

        self.schedule_runs_total = Counter(
            f"{prefix}_schedule_runs_total",
            "bot.yaml schedule runs claimed, by bot and schedule name.",
            registry=registry,
            labelnames=("bot", "schedule"),
        )

        self.schedule_runs_finished_total = Counter(
            f"{prefix}_schedule_runs_finished_total",
            "bot.yaml schedule runs that finished, by final status.",
            registry=registry,
            labelnames=("bot", "schedule", "status"),
        )

        self.memory_prefetch_total = Counter(
            f"{prefix}_memory_prefetch_total",
            "Hindsight memory prefetches by outcome (ok, empty, timeout, error, skipped) and skip reason.",
            registry=registry,
            labelnames=("bot", "outcome", "reason"),
        )

        self.memory_prefetch_duration_seconds = Histogram(
            f"{prefix}_memory_prefetch_duration_seconds",
            "Time the turn waited for Hindsight prefetch (not skipped ones).",
            registry=registry,
            labelnames=("bot",),
            buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 1.5, 2.0, 3.0, 5.0, float("inf")),
        )

        self.memory_prefetch_facts = Histogram(
            f"{prefix}_memory_prefetch_facts",
            "Recalled facts injected into a turn (0 when nothing cleared the score floor).",
            registry=registry,
            labelnames=("bot",),
            buckets=(0, 1, 2, 3, 4, 5, 8, float("inf")),
        )

        self.memory_retain_total = Counter(
            f"{prefix}_memory_retain_total",
            "Hindsight retains queued or skipped (machine turns, config-only turns, empty or failed turns).",
            registry=registry,
            labelnames=("bot", "outcome", "reason"),
        )

        self.memory_pr_sync_total = Counter(
            f"{prefix}_memory_pr_sync_total",
            "Pull request records synced to Hindsight memory: written, skipped (unchanged, rule, state) or failed (github, write).",
            registry=registry,
            labelnames=("bot", "outcome", "reason"),
        )

        self.decision_calls_total = Counter(
            f"{prefix}_decision_calls_total",
            "Decision calls.",
            ("kind", "outcome", "model"),
            registry=registry,
        )
        self.decision_duration_seconds = Histogram(
            f"{prefix}_decision_duration_seconds",
            "Decision duration.",
            ("kind", "outcome"),
            registry=registry,
        )
        self.attention_events_total = Counter(
            f"{prefix}_attention_events_total",
            "Attention events.",
            ("kind", "status", "event"),
            registry=registry,
        )


_cache = {}
_lock = threading.Lock()


def get_metrics(prefix=None, registry=None):
    prefix = (prefix or get_metric_prefix()).replace("-", "_")
    registry = REGISTRY if registry is None else registry
    # Retain the registry itself: a discarded registry's id may be reused.
    key = (prefix, registry)
    with _lock:
        if key not in _cache:
            _cache[key] = MetricSet(prefix, registry)
        return _cache[key]
