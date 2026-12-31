"""Optional Prometheus instrumentation for Django Ergo."""

from .metrics import MetricSet
from .metrics import get_metrics

__all__ = ["MetricSet", "get_metrics"]
