"""Connect Celery metrics under Ergonaut's namespace."""

import os

from django_ergo.prometheus.celery import connect_celery

from .exporter import start_exporter

connect_celery(prefix=os.environ.get("TELEMETRY_NAMESPACE", "ergonaut"), exporter=start_exporter)
