import hmac

from django.conf import settings
from django.http import HttpResponse
from django.http import HttpResponseNotFound
from prometheus_client import CONTENT_TYPE_LATEST
from prometheus_client import generate_latest

from .config import get_metrics_token
from .config import is_metrics_enabled
from .exporter import build_registry


def may_scrape(request) -> bool:
    """Open in DEBUG; otherwise a bearer token (TELEMETRY_METRICS_TOKEN) or an admin's session."""
    if settings.DEBUG:
        return True
    token = get_metrics_token()
    authorization = request.headers.get("Authorization", "")
    given = authorization[7:].strip() if authorization.startswith("Bearer ") else ""
    if token and given and hmac.compare_digest(given, token):
        return True
    user = getattr(request, "user", None)
    return bool(
        user is not None
        and user.is_authenticated
        and (user.is_staff or user.is_superuser)
    )


def metrics_view(request, *, extra_collectors=None):
    if not is_metrics_enabled() or not may_scrape(request):
        return HttpResponseNotFound("Telemetry disabled.")
    return HttpResponse(
        generate_latest(build_registry(extra_collectors=extra_collectors)),
        content_type=CONTENT_TYPE_LATEST,
    )
