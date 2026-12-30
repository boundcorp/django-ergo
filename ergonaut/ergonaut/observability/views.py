"""Secure Ergonaut metrics endpoint."""

from django_ergo.prometheus.views import may_scrape as may_scrape
from django_ergo.prometheus.views import metrics_view as _metrics_view

from .exporter import _state_collector_instance


def metrics_view(request):
    return _metrics_view(request, extra_collectors=[_state_collector_instance()])
