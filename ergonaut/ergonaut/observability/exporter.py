"""Ergonaut exporter with its database state collector."""

from django.conf import settings
from django_ergo.prometheus import exporter as _exporter
from django_ergo.prometheus.exporter import _LockedMultiProcessCollector as _LockedMultiProcessCollector
from django_ergo.prometheus.exporter import archive_process as archive_process
from django_ergo.prometheus.exporter import multiprocess_dir as multiprocess_dir
from django_ergo.prometheus.exporter import prepare_multiprocess_dir as prepare_multiprocess_dir

_state_collector = None


def _state_collector_instance():
    global _state_collector  # noqa: PLW0603
    if _state_collector is None:
        from .collector import ErgoStateCollector

        _state_collector = ErgoStateCollector()
    return _state_collector


def _wants_state(role):
    configured = settings.TELEMETRY_STATE_COLLECTOR
    if configured in ("1", "true", "yes", "on"):
        return True
    if configured in ("0", "false", "no", "off"):
        return False
    return role == "web"


def build_registry(*, state=False):
    return _exporter.build_registry(extra_collectors=[_state_collector_instance()] if state else None)


def start_exporter(role):
    return _exporter.start_exporter(
        role, extra_collectors=[_state_collector_instance()] if _wants_state(role) else None
    )


def __getattr__(name):
    return getattr(_exporter, name)
