"""Ergonaut signal bindings."""

from django.conf import settings
from django_ergo.prometheus import ergo as _ergo
from django_ergo.prometheus.metrics import get_metrics

_bundle = get_metrics(getattr(settings, "TELEMETRY_NAMESPACE", "ergonaut"))
for _name in (
    "call_started",
    "call_finished",
    "tool_finished",
    "memory_event",
    "worker_saved",
    "thread_message_saved",
    "wake_saved",
    "recurring_occurrence_saved",
    "schedule_run_saved",
):
    globals()[_name] = _ergo._with_metrics(getattr(_ergo, _name), _bundle)


def connect():
    _ergo.connect_ergo(prefix=getattr(settings, "TELEMETRY_NAMESPACE", "ergonaut"))
