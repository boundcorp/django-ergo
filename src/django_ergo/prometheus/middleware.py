import re
import time
from contextlib import ExitStack
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field

from django.db import connections
from django.utils.connection import ConnectionDoesNotExist

from .config import get_request_phases
from .config import is_metrics_enabled
from .metrics import get_metrics

_MIN_STATUS = 100
_MAX_STATUS = 599
REQUEST_PHASES = ("session_lookup", "history", "serialization", "sidebar")
_METHODS = frozenset(
    ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT")
)
_ROUTE_PARAMETER = re.compile(r"<(?:[^:<>]+:)?([^<>]+)>")


@dataclass(slots=True)
class _RequestTiming:
    queries: int = 0
    database_seconds: float = 0.0
    phases: dict[str, float] = field(default_factory=dict)
    active: bool = True

    def execute(self, execute, sql, params, many, context):
        start = time.perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            self.queries += 1
            self.database_seconds += time.perf_counter() - start


_request_timing: ContextVar[_RequestTiming | None] = ContextVar(
    "ergonaut_request_timing", default=None
)


@contextmanager
def request_phase(name: str):
    """Accumulate an allowlisted phase in the current request, or do nothing.

    Durations are inclusive when scopes nest; repeated scopes are summed. Unknown
    names are ignored rather than allowing caller-provided data into telemetry.
    """
    timing = _request_timing.get()
    if timing is None or not timing.active or name not in get_request_phases():
        yield
        return
    start = time.perf_counter()
    try:
        yield
    finally:
        if timing.active:
            timing.phases[name] = (
                timing.phases.get(name, 0.0) + time.perf_counter() - start
            )


class PrometheusMetricsMiddleware:
    # Keep the DB wrappers on the same thread as synchronous views and Django's
    # thread-sensitive async ORM bridge. Django adapts this middleware for ASGI;
    # wrapping only the event-loop thread would silently miss async ORM queries.
    sync_capable = True
    async_capable = False

    metric_prefix = None

    def get_metrics(self):
        return get_metrics(self.metric_prefix)

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not is_metrics_enabled():
            return self.get_response(request)

        timing = _RequestTiming()
        token = _request_timing.set(timing)
        start = time.perf_counter()
        try:
            with ExitStack() as stack:
                # This initializes wrappers, not database connections, and covers
                # aliases first connected inside the view as well as open ones.
                for alias in connections:
                    try:
                        connection = connections[alias]
                    except ConnectionDoesNotExist:
                        continue
                    stack.enter_context(connection.execute_wrapper(timing.execute))
                response = self.get_response(request)
            elapsed = time.perf_counter() - start
        finally:
            timing.active = False
            _request_timing.reset(token)

        # Resolver templates, never request.path/kwargs, keep identifiers out of
        # labels. Ninja's Django converters become stable {parameter} segments.
        route = getattr(getattr(request, "resolver_match", None), "route", None)
        route = _ROUTE_PARAMETER.sub(r"{\1}", route) if route else "unmatched"
        method = request.method.upper()
        labels = {
            "host": "all",
            "method": method if method in _METHODS else "OTHER",
            "route": route,
        }
        status_code = response.status_code
        status = (
            str(status_code) if _MIN_STATUS <= status_code <= _MAX_STATUS else "OTHER"
        )

        metrics = self.get_metrics()
        status_class = (
            f"{status_code // 100}xx"
            if _MIN_STATUS <= status_code <= _MAX_STATUS
            else "other"
        )
        # Never trust the request Host header.
        metrics.http_requests_total.labels(
            **labels, status_code=status, status_class=status_class
        ).inc()
        metrics.http_request_duration_seconds.labels(**labels).observe(elapsed)
        metrics.http_request_db_queries.labels(**labels).observe(timing.queries)
        metrics.http_request_db_duration_seconds.labels(**labels).observe(
            timing.database_seconds
        )
        if not response.streaming:
            metrics.http_response_size_bytes.labels(**labels).observe(
                len(response.content)
            )

        server_timing = [
            f"total;dur={elapsed * 1000:.3f}",
            f"db;dur={timing.database_seconds * 1000:.3f}",
            f'db_queries;desc="{timing.queries}"',
        ]
        for name in get_request_phases():
            if name in timing.phases:
                seconds = timing.phases[name]
                metrics.http_request_phase_duration_seconds.labels(
                    **labels, phase=name
                ).observe(seconds)
                server_timing.append(f"{name};dur={seconds * 1000:.3f}")
        existing = response.get("Server-Timing")
        response["Server-Timing"] = ", ".join(
            ([existing] if existing else []) + server_timing
        )
        return response
