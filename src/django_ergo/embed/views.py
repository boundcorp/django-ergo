"""Plain Django JSON views over the service. No framework dependency.

POST views are not csrf_exempt: cookie-authenticated hosts keep CSRF
protection, and token-authenticated hosts wrap them with ``csrf_exempt``.
"""

from __future__ import annotations

import json
import logging

from django.http import JsonResponse
from django.views.decorators.http import require_GET
from django.views.decorators.http import require_POST

from django_ergo.embed import service
from django_ergo.embed.host import EmbedError
from django_ergo.embed.host import get_host

logger = logging.getLogger(__name__)
MAX_BODY = 64 * 1024


def _endpoint(fn):
    def wrapper(request, *args, **kwargs):
        try:
            principal = get_host().authenticate(request)
            if principal is None:
                return JsonResponse({"error": "unauthorized"}, status=401)
            return JsonResponse(fn(request, principal, *args, **kwargs))
        except EmbedError as exc:
            return JsonResponse({"error": exc.code}, status=exc.status)
        except Exception as exc:
            logger.error("embed view failed: %s", type(exc).__name__)
            return JsonResponse({"error": "server_error"}, status=500)

    wrapper.__name__ = fn.__name__
    return wrapper


def _body(request) -> dict:
    from django_ergo.embed.host import InvalidRequest

    if len(request.body) > MAX_BODY:
        raise InvalidRequest("body too large")
    try:
        data = json.loads(request.body or b"{}")
    except ValueError as exc:
        raise InvalidRequest("invalid json") from exc
    if not isinstance(data, dict):
        raise InvalidRequest("expected an object")
    return data


@require_POST
@_endpoint
def create(request, principal):
    data = _body(request)
    return service.create_conversation(principal, engine_ref=data.get("engine_ref"))


@require_POST
@_endpoint
def submit(request, principal, conversation_id):
    data = _body(request)
    key = request.headers.get("Idempotency-Key") or data.get("idempotency_key") or ""
    return service.submit_turn(
        principal, conversation_id, data.get("message"), idempotency_key=key
    )


@require_GET
@_endpoint
def status(request, principal, conversation_id, turn_id):
    return service.turn_status(principal, conversation_id, turn_id)


@require_GET
@_endpoint
def turns(request, principal, conversation_id):
    return service.list_turns(
        principal,
        conversation_id,
        after_seq=request.GET.get("cursor"),
        limit=request.GET.get("limit", 20),
    )


@require_GET
@_endpoint
def history(request, principal, conversation_id):
    return service.history(
        principal,
        conversation_id,
        after=request.GET.get("cursor"),
        limit=request.GET.get("limit", 50),
    )


@require_POST
@_endpoint
def stop(request, principal, conversation_id, turn_id):
    return service.request_stop(principal, conversation_id, turn_id)
