"""Ergonaut's shared metric bundle."""

import os

from django_ergo.prometheus.metrics import get_metrics

METRIC_PREFIX = os.environ.get("TELEMETRY_NAMESPACE", "ergonaut").replace("-", "_")
_bundle = get_metrics(METRIC_PREFIX)
globals().update({name: value for name, value in vars(_bundle).items() if not name.startswith("_")})
