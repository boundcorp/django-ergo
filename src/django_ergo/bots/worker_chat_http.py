"""HTTP front for the worker chat-history MCP.

Agents on devbox cannot open Ergonaut's database. They start a stdio proxy
that posts JSON-RPC here. The bearer token is the per-worker signature, not
an API key. The view is CSRF-exempt because the caller is that proxy, not a
browser.
"""

from __future__ import annotations

import json

from django.http import HttpResponse
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt


def _error(req_id, code: int, message: str, status: int = 200) -> JsonResponse:
    return JsonResponse(
        {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
        status=status,
    )


@csrf_exempt
def view(request):
    from django_ergo.bots.webhooks import get_registry
    from django_ergo.bots.worker_chat_access import enabled
    from django_ergo.bots.worker_chat_mcp import handle

    if request.method != "POST":
        return HttpResponse(status=405)
    if not enabled():
        return _error(None, -32000, "worker chat tools are off", status=403)
    header = request.headers.get("Authorization", "")
    token = header[7:] if header.startswith("Bearer ") else ""
    try:
        incoming = json.loads(request.body or b"{}")
    except ValueError:
        return _error(None, -32700, "invalid json", status=400)
    if not isinstance(incoming, dict):
        return _error(None, -32700, "invalid json", status=400)
    try:
        result = handle(incoming, token=token, registry=get_registry())
    except KeyError as exc:
        return _error(incoming.get("id"), -32601, str(exc))
    return JsonResponse({"jsonrpc": "2.0", "id": incoming.get("id"), "result": result})
