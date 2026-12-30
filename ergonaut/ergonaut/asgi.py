import asyncio
import os

from django.core.asgi import get_asgi_application

from ergonaut.access_logging import install_access_log_filter

install_access_log_filter()
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ergonaut.settings")

_django_application = get_asgi_application()

from django.conf import settings  # noqa: E402

# The web app signs logins with SECRET_KEY: don't serve with the public default.
# (Settings only warn, so build steps like collectstatic still run without one.)
if settings.SECRET_KEY == "secret" and not settings.DEBUG and os.environ.get("ERGONAUT_ALLOW_DEFAULT_SECRET") != "1":
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured("SECRET_KEY is the insecure default; set SECRET_KEY (`ergonaut up` generates one)")

from ergonaut.apps.bots.local_runner import (  # noqa: E402
    get_local_runner,
    is_local_runtime,
    shutdown_local_runner,
    validate_local_auto_login,
)

try:
    validate_local_auto_login(require_bind_host=True)
except ValueError as exc:
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured(str(exc)) from exc

# Without a Celery broker, pull the bot repo in a thread instead of beat (off
# unless ERGONAUT_BOTS_PULL_SECONDS is set).
from ergonaut.apps.bots.reloading import start_pulling  # noqa: E402

if not is_local_runtime():
    start_pulling()

# Metrics on their own port (TELEMETRY_EXPORTER_PORT), for the in-cluster scrape.
from ergonaut.observability.exporter import start_exporter  # noqa: E402

start_exporter("web")

# The web role reports the revision it runs (migrations ran before uvicorn started).
from ergonaut.runtime_report import start as start_runtime_report  # noqa: E402

start_runtime_report(["web"], ready=True)


async def _on_startup() -> None:
    validate_local_auto_login(require_bind_host=True)
    if is_local_runtime():
        await asyncio.to_thread(get_local_runner().start)


async def _on_shutdown() -> None:
    await asyncio.to_thread(shutdown_local_runner)


async def application(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            msg_type = message["type"]
            if msg_type == "lifespan.startup":
                try:
                    await _on_startup()
                except Exception as exc:
                    await send({"type": "lifespan.startup.failed", "message": str(exc)})
                    return
                await send({"type": "lifespan.startup.complete"})
            elif msg_type == "lifespan.shutdown":
                try:
                    await _on_shutdown()
                except Exception as exc:
                    await send({"type": "lifespan.shutdown.failed", "message": str(exc)})
                    return
                await send({"type": "lifespan.shutdown.complete"})
                return
    else:
        await _django_application(scope, receive, send)
