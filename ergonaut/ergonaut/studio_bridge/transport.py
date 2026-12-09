"""Direct-TLS transport enforcement, ASGI bridge listener, and durable replay protection.

Security properties:
- Regular HTTP on ``ergonaut.ergonaut.svc.cluster.local:8000`` and public Ingress
  TLS-terminated-then-HTTP hops are NEVER accepted for the Studio render bridge,
  even when ``ERGONAUT_BEHIND_TLS_PROXY=1`` sets ``SECURE_PROXY_SSL_HEADER``.
- ``DirectTLSBridgeASGI`` runs on a dedicated internal TLS listener (e.g. port 8443)
  with real server certificates, exposes ONLY ``/api/studio-render-bridge/v1/*``,
  rejects proxy forwarding headers, validates ``Host`` against the explicit
  allowlist, and stamps an unforgeable process-private sentinel onto ``scope``.
- Every request carries ``X-Bridge-Timestamp`` (bounded UTC epoch skew) and
  ``X-Bridge-Nonce`` (uniquely recorded in Postgres ``StudioBridgeNonce``).
"""

from __future__ import annotations

import json
import re
import ssl
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone
from uvicorn.protocols.http.h11_impl import H11Protocol

from ergonaut.studio_bridge.config import PROTOCOL_VERSION, BridgeError, BridgeRuntimeConfig

BRIDGE_PATH_PREFIX = "/api/studio-render-bridge/v1/"
DIRECT_TLS_SCOPE_KEY = "ergonaut.studio_bridge.direct_tls"
_DIRECT_TLS_SENTINEL = object()
_SOCKET_TLS_SCOPE_KEY = "ergonaut.studio_bridge.socket_tls"
_SOCKET_TLS_SENTINEL = object()

NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
FORBIDDEN_PROXY_META_KEYS = (
    "HTTP_X_FORWARDED_PROTO",
    "HTTP_X_FORWARDED_FOR",
    "HTTP_X_FORWARDED_HOST",
    "HTTP_FORWARDED",
)
FORBIDDEN_PROXY_HEADERS = frozenset({b"x-forwarded-proto", b"x-forwarded-for", b"x-forwarded-host", b"forwarded"})
FORBIDDEN_QUERY_TOKEN_KEYS = frozenset({"token", "access_token", "bearer", "api_key", "key"})


def direct_tls_test_environ() -> dict[str, Any]:
    """Return the unforgeable process-private marker for in-process Django test clients.

    External HTTP clients cannot supply non-``HTTP_`` WSGI/ASGI sentinel objects.
    """
    return {DIRECT_TLS_SCOPE_KEY: _DIRECT_TLS_SENTINEL}


def _has_direct_tls_marker(request: Any) -> bool:
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict) and scope.get(DIRECT_TLS_SCOPE_KEY) is _DIRECT_TLS_SENTINEL:
        return True
    meta = getattr(request, "META", None)
    if isinstance(meta, dict) and meta.get(DIRECT_TLS_SCOPE_KEY) is _DIRECT_TLS_SENTINEL:
        return True
    return False


def assert_direct_tls_and_host(request: Any, config: BridgeRuntimeConfig) -> None:
    """Enforce direct TLS termination (never proxy-terminated HTTP), no query tokens, and Host allowlist."""
    # Reject tokens in query parameters immediately (must never appear in URLs/access logs).
    query_dict = getattr(request, "GET", None)
    if query_dict:
        lowered = {k.lower() for k in query_dict.keys()}
        if lowered & FORBIDDEN_QUERY_TOKEN_KEYS:
            raise BridgeError(400, "token_in_query_forbidden", "Bridge credentials must never be passed in URL query")

    meta = getattr(request, "META", {}) or {}
    for proxy_key in FORBIDDEN_PROXY_META_KEYS:
        if meta.get(proxy_key):
            raise BridgeError(
                403,
                "proxy_hop_forbidden",
                "Bridge endpoints require direct end-to-end TLS and refuse proxy-forwarded requests",
            )

    if not _has_direct_tls_marker(request):
        raise BridgeError(
            426,
            "direct_tls_required",
            "Bridge endpoints require the dedicated direct-TLS listener; plaintext or proxy-terminated HTTP is refused",
        )

    raw_host = str(meta.get("HTTP_HOST", "") or "").strip().lower()
    if not raw_host:
        raise BridgeError(400, "invalid_host", "Missing Host header")
    hostname_only = raw_host.split(":", 1)[0]
    if raw_host not in config.allowed_hosts and hostname_only not in config.allowed_hosts:
        raise BridgeError(400, "invalid_host", "Host header is not on the Studio render bridge allowlist")


def validate_replay_headers(
    request: Any,
    *,
    service_id: str,
    skew_seconds: int,
    now_epoch: float | None = None,
) -> tuple[int, str, datetime]:
    """Read-only validation of ``X-Bridge-Protocol``, ``X-Bridge-Timestamp``, and ``X-Bridge-Nonce``.

    Performs zero database writes so rejected requests never mutate ``StudioBridgeNonce``.
    """
    from ergonaut.apps.bots.models import StudioBridgeNonce

    headers = getattr(request, "headers", {}) or {}
    protocol = str(headers.get("X-Bridge-Protocol", "") or "").strip()
    if protocol != PROTOCOL_VERSION:
        raise BridgeError(400, "invalid_protocol", f"X-Bridge-Protocol must be {PROTOCOL_VERSION!r}")

    raw_ts = str(headers.get("X-Bridge-Timestamp", "") or "").strip()
    if not raw_ts or not re.fullmatch(r"\d{9,12}", raw_ts):
        raise BridgeError(401, "invalid_timestamp", "X-Bridge-Timestamp must be a Unix UTC epoch integer")
    ts = int(raw_ts)
    current = int(time.time() if now_epoch is None else now_epoch)
    if abs(current - ts) > skew_seconds:
        raise BridgeError(401, "timestamp_out_of_window", "Request timestamp is outside the allowed replay window")

    nonce = str(headers.get("X-Bridge-Nonce", "") or "").strip()
    if not NONCE_RE.fullmatch(nonce):
        raise BridgeError(400, "invalid_nonce", "X-Bridge-Nonce must be 16-64 URL-safe characters")

    now_dt = timezone.now() if now_epoch is None else datetime.fromtimestamp(current, tz=UTC)
    if StudioBridgeNonce.objects.filter(service_id=service_id, nonce=nonce).exists():
        raise BridgeError(409, "replay_detected", "X-Bridge-Nonce has already been used")

    return ts, nonce, now_dt


def record_replay_nonce(
    *,
    service_id: str,
    nonce: str,
    request_timestamp: int,
    skew_seconds: int,
    now_dt: datetime | None = None,
) -> None:
    """Durably record a validated nonce after all request validation has succeeded."""
    from ergonaut.apps.bots.models import StudioBridgeNonce

    effective_now = timezone.now() if now_dt is None else now_dt
    expires_at = effective_now + timedelta(seconds=skew_seconds * 2 + 60)

    try:
        with transaction.atomic():
            # Best-effort prune of expired nonces for this service before inserting.
            StudioBridgeNonce.objects.filter(service_id=service_id, expires_at__lt=effective_now).delete()
            StudioBridgeNonce.objects.create(
                service_id=service_id,
                nonce=nonce,
                request_timestamp=request_timestamp,
                expires_at=expires_at,
            )
    except IntegrityError as exc:
        raise BridgeError(409, "replay_detected", "X-Bridge-Nonce has already been used") from exc


def check_and_record_replay(
    request: Any,
    *,
    service_id: str,
    skew_seconds: int,
    now_epoch: float | None = None,
) -> tuple[int, str]:
    """Validate ``X-Bridge-Protocol``, ``X-Bridge-Timestamp``, and record unique ``X-Bridge-Nonce``."""
    ts, nonce, now_dt = validate_replay_headers(
        request,
        service_id=service_id,
        skew_seconds=skew_seconds,
        now_epoch=now_epoch,
    )
    record_replay_nonce(
        service_id=service_id,
        nonce=nonce,
        request_timestamp=ts,
        skew_seconds=skew_seconds,
        now_dt=now_dt,
    )
    return ts, nonce


class DirectTLSBridgeASGI:
    """Dedicated ASGI wrapper for the Studio render bridge TLS listener.

    Mounts ONLY ``/api/studio-render-bridge/v1/*`` (all other paths get 404),
    refuses non-HTTPS ASGI scopes and proxy forwarding headers, and injects
    ``_DIRECT_TLS_SENTINEL`` only after the listener protocol verifies the TLS socket.
    """

    def __init__(self, inner_app: Any):
        self._inner = inner_app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            if scope.get("type") == "lifespan":
                await self._inner(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        if not path.startswith(BRIDGE_PATH_PREFIX):
            await _send_json_error(
                send, 404, "not_found", "Only Studio render bridge endpoints are served on this port"
            )
            return

        if scope.get("scheme") != "https" or scope.get(_SOCKET_TLS_SCOPE_KEY) is not _SOCKET_TLS_SENTINEL:
            await _send_json_error(
                send, 426, "direct_tls_required", "Bridge TLS listener refuses non-HTTPS connections"
            )
            return

        raw_headers = scope.get("headers") or []
        for name, value in raw_headers:
            if name.lower() in FORBIDDEN_PROXY_HEADERS and value:
                await _send_json_error(
                    send,
                    403,
                    "proxy_hop_forbidden",
                    "Direct-TLS bridge listener refuses proxy-forwarded requests",
                )
                return

        marked_scope = dict(scope)
        marked_scope[DIRECT_TLS_SCOPE_KEY] = _DIRECT_TLS_SENTINEL
        await self._inner(marked_scope, receive, send)


async def _send_json_error(send: Any, status: int, code: str, message: str) -> None:
    body = json.dumps({"error": {"code": code, "message": message}}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class BridgeTLSProtocol(H11Protocol):
    """Stamp only requests received over this connection's actual TLS transport."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        inner = self.app

        async def socket_checked_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            if (
                self.config.is_ssl
                and not self.config.proxy_headers
                and self.transport is not None
                and isinstance(self.transport.get_extra_info("ssl_object"), ssl.SSLObject)
            ):
                scope = dict(scope)
                scope[_SOCKET_TLS_SCOPE_KEY] = _SOCKET_TLS_SENTINEL
            await inner(scope, receive, send)

        self.app = socket_checked_app


def build_bridge_tls_asgi_app() -> DirectTLSBridgeASGI:
    """Return the dedicated bridge-only ASGI app for Uvicorn TLS serving."""
    from ergonaut.asgi import application

    return DirectTLSBridgeASGI(application)


def build_uvicorn_tls_config(
    *,
    host: str,
    port: int,
    certfile: str,
    keyfile: str,
    ca_certs: str | None = None,
    require_client_cert: bool = False,
) -> Any:
    """Create a hardened Uvicorn Config for direct-TLS bridge serving (TLS >= 1.2)."""
    import uvicorn

    if not certfile or not keyfile:
        raise ValueError("Both certfile and keyfile are required for direct-TLS bridge serving")
    if require_client_cert and not ca_certs:
        raise ValueError("ca_certs is required when require_client_cert=True")

    ssl_cert_reqs = ssl.CERT_REQUIRED if require_client_cert else ssl.CERT_NONE
    return uvicorn.Config(
        app=build_bridge_tls_asgi_app(),
        http=BridgeTLSProtocol,
        host=host,
        port=port,
        ssl_certfile=certfile,
        ssl_keyfile=keyfile,
        ssl_ca_certs=ca_certs,
        ssl_cert_reqs=ssl_cert_reqs,
        ssl_version=ssl.PROTOCOL_TLS_SERVER,
        proxy_headers=False,
        server_header=False,
        access_log=True,
    )


def main() -> None:
    """Run the sole supported dedicated listener using the checked protocol."""
    import os

    import uvicorn

    if os.environ.get("STORYTIME_RENDER_BRIDGE_ENABLED", "").lower() not in {"true", "1"}:
        raise SystemExit("Bridge listener is disabled")
    require_client_cert = os.environ.get("STORYTIME_RENDER_BRIDGE_TLS_REQUIRE_CLIENT_CERT", "false").lower()
    if require_client_cert not in {"true", "1", "false", "0"}:
        raise SystemExit("Invalid client certificate requirement")
    config = build_uvicorn_tls_config(
        host=os.environ.get("STORYTIME_RENDER_BRIDGE_TLS_HOST", "0.0.0.0"),
        port=int(os.environ.get("STORYTIME_RENDER_BRIDGE_TLS_PORT", "8443")),
        certfile=os.environ.get("STORYTIME_RENDER_BRIDGE_TLS_CERTFILE", ""),
        keyfile=os.environ.get("STORYTIME_RENDER_BRIDGE_TLS_KEYFILE", ""),
        ca_certs=os.environ.get("STORYTIME_RENDER_BRIDGE_TLS_CA_CERTS") or None,
        require_client_cert=require_client_cert in {"true", "1"},
    )
    uvicorn.Server(config).run()
