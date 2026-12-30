"""A per-pod metrics port for every role, separate from the public web port.

Each long-running process (uvicorn, the Celery worker and beat parents, ``ergonaut
bots``) calls :func:`start_exporter`. When ``TELEMETRY_EXPORTER_PORT`` is set it
serves ``/metrics`` on that port from a daemon thread; Prometheus scrapes the
pods directly (a PodMonitor), and neither the Service nor the Ingress routes to
it. The first process in a container to bind the port serves it; others (a
``manage.py`` shell exec'd into the pod) skip quietly.

With ``PROMETHEUS_MULTIPROC_DIR`` set, every process writes its metrics there and
the exporter sums them, so Celery's prefork children are included. A child that
exits (``--max-tasks-per-child``) has its counters and histograms folded into
``*_archive.db`` so the directory doesn't grow without bound.
"""

import contextlib
import fcntl
import logging
import os
import threading
from pathlib import Path

from prometheus_client import REGISTRY
from prometheus_client import CollectorRegistry
from prometheus_client import start_http_server
from prometheus_client.mmap_dict import MmapedDict
from prometheus_client.multiprocess import MultiProcessCollector
from prometheus_client.multiprocess import mark_process_dead

from .config import get_exporter_port
from .config import is_metrics_enabled

logger = logging.getLogger(__name__)

_LOCK_FILE = ".compaction.lock"
_ARCHIVED_TYPES = ("counter", "histogram")
_started = threading.Lock()
_server = None
_state_collector = None


def multiprocess_dir() -> str:
    return os.environ.get("PROMETHEUS_MULTIPROC_DIR", "")


@contextlib.contextmanager
def _dir_lock(path: str, mode: int):
    with (Path(path) / _LOCK_FILE).open("a") as handle:
        fcntl.flock(handle, mode)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class _LockedMultiProcessCollector(MultiProcessCollector):
    """Reads under a shared lock, so a scrape never sees a child half-archived."""

    def collect(self):
        with _dir_lock(self._path, fcntl.LOCK_SH):
            return list(super().collect())


def build_registry(*, extra_collectors=None) -> CollectorRegistry:
    collectors = tuple(extra_collectors or ())
    if path := multiprocess_dir():
        registry = CollectorRegistry()
        _LockedMultiProcessCollector(registry, path=path)
    elif not collectors:
        return REGISTRY
    else:
        registry = CollectorRegistry()
        registry.register(_RegistryProxy(REGISTRY))
    for collector in collectors:
        registry.register(collector)
    return registry


class _RegistryProxy:
    def __init__(self, registry):
        self.registry = registry

    def collect(self):
        return self.registry.collect()

    def describe(self):
        return []


def start_exporter(role: str, *, extra_collectors=None) -> bool:
    """Serve this container's metrics on TELEMETRY_EXPORTER_PORT. True if this process serves them."""
    global _server  # noqa: PLW0603
    port = get_exporter_port()
    if not port or not is_metrics_enabled():
        return False
    with _started:
        if _server is not None:
            return True
        try:
            _server = start_http_server(
                port, registry=build_registry(extra_collectors=extra_collectors)
            )
        except OSError as exc:
            logger.info(
                "Metrics port %s not served by this %s process: %s", port, role, exc
            )
            return False
    logger.info("Serving %s metrics on port %s", role, port)
    return True


def archive_process(pid: int, path: str | None = None) -> None:
    """Fold a dead process's counters and histograms into the archive, drop its live gauges."""
    path = path or multiprocess_dir()
    if not path:
        return
    with _dir_lock(path, fcntl.LOCK_EX):
        mark_process_dead(pid, path)
        for kind in _ARCHIVED_TYPES:
            source = Path(path) / f"{kind}_{pid}.db"
            if not source.exists():
                continue
            archive = Path(path) / f"{kind}_archive.db"
            totals: dict[str, float] = {}
            for file in (archive, source):
                if file.exists():
                    for (
                        key,
                        value,
                        _timestamp,
                        _pos,
                    ) in MmapedDict.read_all_values_from_file(file):
                        totals[key] = totals.get(key, 0.0) + value
            staging = f"{archive}.tmp"  # not *.db, so collectors never read it
            with contextlib.suppress(FileNotFoundError):
                Path(staging).unlink()
            merged = MmapedDict(staging)
            try:
                for key, value in totals.items():
                    merged.write_value(key, value, 0.0)
            finally:
                merged.close()
            Path(staging).replace(archive)
            source.unlink()


def prepare_multiprocess_dir() -> None:
    """Create the directory (Prometheus' client needs it before the first metric write)."""
    if path := multiprocess_dir():
        Path(path).mkdir(parents=True, exist_ok=True)
