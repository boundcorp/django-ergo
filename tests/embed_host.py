"""A fake host: principals are "tenant:owner" strings (or "ro:" read-only)."""

from django_ergo.embed.host import EmbedHost
from django_ergo.embed.host import EngineUnavailable
from django_ergo.embed.host import Scope

ENQUEUED = []
CALLS = []
BEHAVIOR = {"mode": "echo"}


def fake_engine(request, control):
    CALLS.append(request)
    mode = BEHAVIOR["mode"]
    if mode == "boom":
        raise RuntimeError("sk-secret-credential leaked in error text")
    if mode == "unavailable":
        raise EngineUnavailable
    if mode == "stop_aware":
        BEHAVIOR["during"]()
        return "partial" if control.should_stop() else "full"
    if mode == "finish_during_stop":
        BEHAVIOR["during"]()
        return "reply raced with stop"
    return f"echo[{len(request.history)}]: {request.message}"


class Host(EmbedHost):
    def authenticate(self, request):
        return request.headers.get("X-Principal") or None

    def scope(self, principal):
        if not principal or ":" not in principal:
            return None
        tenant, owner = principal.split(":", 1)
        return Scope(tenant=tenant, owner=owner.removeprefix("ro:"))

    def authorize(self, principal, action, conversation):
        if principal.split(":", 1)[1].startswith("ro:") and action in {
            "create",
            "submit",
            "stop",
        }:
            return False
        return super().authorize(principal, action, conversation)

    def engines(self):
        return {"fake": fake_engine}

    def enqueue(self, turn_id):
        ENQUEUED.append(turn_id)
