"""Tests for the standalone Prometheus integration."""

from types import SimpleNamespace

import pytest
from django.http import HttpResponse
from django.test import RequestFactory
from prometheus_client import CollectorRegistry
from prometheus_client import generate_latest

from django_ergo.prometheus.metrics import get_metrics
from django_ergo.prometheus.middleware import PrometheusMetricsMiddleware
from django_ergo.prometheus.middleware import request_phase
from django_ergo.prometheus.views import may_scrape


def test_registry_cache_and_names():
    registry = CollectorRegistry()
    metrics = get_metrics("test-prefix", registry)
    assert get_metrics("test-prefix", registry) is metrics
    metrics.http_requests_total.labels("all", "GET", "items/{pk}", "200", "2xx").inc()
    assert b"test_prefix_http_requests_total" in generate_latest(registry)


def test_registry_cache_keeps_distinct_registries(monkeypatch):
    from django_ergo.prometheus import metrics as metrics_module

    # Simulate object-ID reuse, independently of allocator timing.
    monkeypatch.setattr(metrics_module, "id", lambda obj: 1, raising=False)
    first = CollectorRegistry()
    second = CollectorRegistry()
    first_metrics = get_metrics("same", first)
    second_metrics = get_metrics("same", second)
    assert first_metrics is not second_metrics
    second_metrics.http_requests_total.labels("all", "GET", "items", "200", "2xx").inc()
    assert b"same_http_requests_total" in generate_latest(second)


@pytest.mark.parametrize(
    ("code", "status"),
    [(200, "2xx"), (302, "3xx"), (404, "4xx"), (500, "5xx"), (700, "other")],
)
def test_http_labels_and_phase(settings, code, status):
    settings.TELEMETRY_METRICS_ENABLED = True
    registry = CollectorRegistry()
    metrics = get_metrics("http_test", registry)

    class Middleware(PrometheusMetricsMiddleware):
        def get_metrics(self):
            return metrics

    request = RequestFactory().get("/private", HTTP_HOST="secret.example")
    request.resolver_match = SimpleNamespace(route="items/<int:pk>")

    def respond(request):
        with request_phase("history"):
            response = HttpResponse("ok")
            response.status_code = code
            return response

    response = Middleware(respond)(request)
    output = generate_latest(registry).decode()
    assert f'status_class="{status}"' in output
    assert 'route="items/{pk}"' in output
    assert "secret.example" not in output
    assert "history;dur=" in response["Server-Timing"]


def test_auth(settings):
    settings.DEBUG = False
    settings.TELEMETRY_METRICS_TOKEN = "secret"
    request = RequestFactory().get("/metrics")
    assert not may_scrape(request)
    request = RequestFactory().get("/metrics", HTTP_AUTHORIZATION="Bearer secret")
    assert may_scrape(request)
    settings.DEBUG = True
    assert may_scrape(RequestFactory().get("/metrics"))


def test_settings_and_extras(settings):
    import tomllib
    from pathlib import Path

    from django_ergo.prometheus.config import get_metric_prefix
    from django_ergo.prometheus.config import is_metrics_enabled

    settings.TELEMETRY_METRIC_PREFIX = "test-prefix"
    settings.TELEMETRY_METRICS_ENABLED = False
    assert get_metric_prefix() == "test_prefix"
    assert not is_metrics_enabled()
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    assert "prometheus-client>=0.20" in project["optional-dependencies"]["prometheus"]
    assert all("prometheus-client" not in item for item in project["dependencies"])
    assert all(
        "prometheus-client" not in item
        for item in project["optional-dependencies"]["core"]
    )


def test_celery_events_and_idempotence(monkeypatch):
    from celery.signals import before_task_publish
    from celery.signals import task_failure
    from celery.signals import task_postrun
    from celery.signals import task_prerun
    from celery.signals import task_retry
    from celery.signals import worker_process_shutdown
    from prometheus_client import REGISTRY

    from django_ergo.prometheus import celery

    celery.connect_celery(prefix="celery_test")
    celery.connect_celery(prefix="celery_test")
    task = type("Task", (), {"name": "bounded.task"})()
    labels = {"task_name": task.name}
    task_prerun.send(sender=task, task=task, task_id="private-id")
    task_postrun.send(sender=task, task=task, task_id="private-id", state="SUCCESS")
    task_failure.send(sender=task, task_id="private-id")
    task_retry.send(sender=task)
    before_task_publish.send(sender=task.name)
    for suffix in (
        "started_total",
        "succeeded_total",
        "failures_total",
        "retries_total",
        "published_total",
    ):
        assert (
            REGISTRY.get_sample_value(f"celery_test_celery_task_{suffix}", labels) == 1
        )
    assert (
        REGISTRY.get_sample_value(
            "celery_test_celery_task_latency_seconds_count", labels
        )
        == 1
    )
    archived = []
    monkeypatch.setattr(celery, "archive_process", archived.append)
    worker_process_shutdown.send(sender=None)
    assert archived
    assert "private-id" not in generate_latest(REGISTRY).decode()


def test_exporter_configuration(settings, monkeypatch, tmp_path):
    from django_ergo.prometheus import exporter

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path / "metrics"))
    exporter.prepare_multiprocess_dir()
    assert (tmp_path / "metrics").is_dir()
    assert exporter.build_registry() is not None
    settings.TELEMETRY_EXPORTER_PORT = 0
    assert not exporter.start_exporter("web")


def test_ergo_signal_metrics():
    from prometheus_client import REGISTRY

    from django_ergo import signals
    from django_ergo.prometheus.ergo import connect_ergo

    connect_ergo(prefix="ergo_test")
    connect_ergo(prefix="ergo_test")
    call = SimpleNamespace(
        kind="turn",
        engine_type="provider",
        model_name="model",
        status="failed",
        error_category="api",
    )
    signals.structured_call_started.send(sender=None, call=call, bot_name="bot")
    signals.structured_call_finished.send(
        sender=None,
        call=call,
        bot_name="bot",
        duration=1,
        tokens={"input": 3},
        cost_usd=0.1,
        requests=1,
    )
    signals.tool_call_finished.send(
        sender=None, tool="tool", is_error=False, duration=1
    )
    signals.memory_event.send(
        sender=None, bot_name="bot", event="retain", outcome="queued"
    )
    labels = {
        "bot": "bot",
        "kind": "turn",
        "engine": "provider",
        "model": "model",
        "status": "failed",
    }
    assert REGISTRY.get_sample_value("ergo_test_llm_calls_total", labels) == 1
    assert (
        REGISTRY.get_sample_value(
            "ergo_test_tool_calls_total", {"tool": "tool", "outcome": "ok"}
        )
        == 1
    )


def test_scrape_permissions_and_kill_switch(settings):
    from django_ergo.prometheus.views import metrics_view

    settings.DEBUG = False
    settings.TELEMETRY_METRICS_ENABLED = True
    settings.TELEMETRY_METRICS_TOKEN = "secret"
    factory = RequestFactory()
    request = factory.get("/metrics", HTTP_AUTHORIZATION="secret")
    assert metrics_view(request).status_code == 404
    request = factory.get("/metrics")
    request.user = SimpleNamespace(
        is_authenticated=True, is_staff=True, is_superuser=False
    )
    assert metrics_view(request).status_code == 404
    request.user.is_superuser = True
    assert metrics_view(request).status_code == 200
    settings.TELEMETRY_METRICS_ENABLED = False
    assert metrics_view(request).status_code == 404


def test_attention_and_decision_metrics_do_not_export_custom_kind():
    from django_ergo.prometheus import ergo

    registry = CollectorRegistry()
    bundle = get_metrics("events_test", registry)
    receiver = ergo._with_metrics(ergo.attention_saved, bundle)
    receiver(None, SimpleNamespace(kind="private-message", status="open"), created=True)
    decision = ergo._with_metrics(ergo.decision_finished, bundle)
    decision(None, kind="classify", outcome="ok", model="model", duration=1)
    output = generate_latest(registry).decode()
    assert 'kind="other"' in output
    assert "private-message" not in output
    assert (
        'events_test_decision_calls_total{kind="classify",model="model",outcome="ok"} 1.0'
        in output
    )


def test_archive_folds_counters_and_histograms_and_removes_live_gauge(
    monkeypatch, tmp_path
):
    from prometheus_client import Counter
    from prometheus_client import Gauge
    from prometheus_client import Histogram
    from prometheus_client import values

    from django_ergo.prometheus.exporter import _LockedMultiProcessCollector
    from django_ergo.prometheus.exporter import archive_process

    monkeypatch.setattr(values, "ValueClass", values.MultiProcessValue(lambda: 12345))
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    Counter("archive_probe_total", "probe", registry=None).inc(3)
    Histogram("archive_probe_seconds", "probe", registry=None).observe(0.5)
    Gauge(
        "archive_probe_live", "probe", registry=None, multiprocess_mode="livesum"
    ).inc()
    registry = CollectorRegistry()
    _LockedMultiProcessCollector(registry, path=str(tmp_path))
    before = generate_latest(registry).decode()
    assert "archive_probe_total 3.0" in before
    archive_process(12345, str(tmp_path))
    after = generate_latest(registry).decode()
    assert "archive_probe_total 3.0" in after
    assert "archive_probe_seconds_count 1.0" in after
    assert "archive_probe_live" not in after
    assert sorted(p.name for p in tmp_path.glob("*.db")) == [
        "counter_archive.db",
        "histogram_archive.db",
    ]


@pytest.mark.django_db
def test_receivers_make_no_queries_and_do_not_export_message_text(
    django_assert_num_queries,
):
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.prometheus import ergo

    registry = CollectorRegistry()
    bundle = get_metrics("zero_query", registry)
    started = ergo._with_metrics(ergo.call_started, bundle)
    finished = ergo._with_metrics(ergo.call_finished, bundle)
    attention = ergo._with_metrics(ergo.attention_saved, bundle)
    call = StructuredCall(
        kind="turn",
        engine_type="engine",
        model_name="model",
        status="failed",
        error_category="api",
    )
    item = SimpleNamespace(kind="private-message-text", status="open")
    with django_assert_num_queries(0):
        started(None, call=call, bot_name="bot")
        finished(
            None,
            call=call,
            bot_name="bot",
            duration=1,
            tokens={"input": 4},
            cost_usd=0.25,
            requests=1,
        )
        attention(None, instance=item, created=True)
    output = generate_latest(registry).decode()
    assert "private-message-text" not in output
    assert (
        'zero_query_llm_tokens_total{bot="bot",engine="engine",model="model",type="input"} 4.0'
        in output
    )
    assert (
        'zero_query_llm_cost_usd_total{bot="bot",engine="engine",model="model"} 0.25'
        in output
    )


def test_connect_ergo_registers_model_receivers():
    from django.db.models.signals import post_save
    from prometheus_client import REGISTRY

    from django_ergo.conversation.models import RecurringWakeOccurrence
    from django_ergo.conversation.models import ScheduleRun
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import Wake
    from django_ergo.conversation.models import Worker
    from django_ergo.prometheus.ergo import connect_ergo

    prefix = "model_receiver_test"
    connect_ergo(prefix=prefix)
    connect_ergo(prefix=prefix)
    cases = (
        (
            Worker(bot_name="bot", function="task", state={}),
            "workers_started_total",
            {"bot": "bot", "function": "task", "agent": "", "model": ""},
        ),
        (ThreadMessage(metadata={}), "thread_messages_total", {"source": "person"}),
        (Wake(bot_name="bot"), "wakes_scheduled_total", {"bot": "bot"}),
        (
            RecurringWakeOccurrence(),
            "recurring_wake_occurrences_total",
            {"bot": "unknown"},
        ),
        (
            ScheduleRun(bot_name="bot", schedule="daily"),
            "schedule_runs_total",
            {"bot": "bot", "schedule": "daily"},
        ),
    )
    for instance, metric, labels in cases:
        name = f"{prefix}_{metric}"
        before = REGISTRY.get_sample_value(name, labels) or 0
        post_save.send(sender=type(instance), instance=instance, created=True)
        assert REGISTRY.get_sample_value(name, labels) == before + 1
