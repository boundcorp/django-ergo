"""Configuration for the optional Prometheus integration."""

import os

from django.conf import settings


def _setting(name, default):
    value = getattr(settings, name, None)
    return value if value is not None else os.environ.get(name, default)


def get_metric_prefix():
    return (
        _setting("TELEMETRY_METRIC_PREFIX", "django_ergo") or "django_ergo"
    ).replace("-", "_")


def is_metrics_enabled():
    return getattr(settings, "TELEMETRY_METRICS_ENABLED", True)


def get_exporter_port():
    return int(_setting("TELEMETRY_EXPORTER_PORT", 0) or 0)


def get_metrics_token():
    return _setting("TELEMETRY_METRICS_TOKEN", "") or ""


def get_request_phases():
    return tuple(
        getattr(
            settings,
            "TELEMETRY_REQUEST_PHASES",
            ("session_lookup", "history", "serialization", "sidebar"),
        )
    )
