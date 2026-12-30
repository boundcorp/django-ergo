"""Ergonaut middleware using the shared implementation."""

import sys
import time as time

from django.db import connections as connections
from django_ergo.prometheus.middleware import PrometheusMetricsMiddleware as _Middleware
from django_ergo.prometheus.middleware import _request_timing as _request_timing
from django_ergo.prometheus.middleware import request_phase as request_phase

from .metrics import http_request_db_duration_seconds as http_request_db_duration_seconds
from .metrics import http_request_db_queries as http_request_db_queries
from .metrics import http_request_duration_seconds as http_request_duration_seconds
from .metrics import http_request_phase_duration_seconds as http_request_phase_duration_seconds
from .metrics import http_requests_total as http_requests_total
from .metrics import http_response_size_bytes as http_response_size_bytes


class PrometheusMetricsMiddleware(_Middleware):
    def get_metrics(self):
        return sys.modules[__name__]
