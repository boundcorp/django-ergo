#!/usr/bin/env bash
# Dedicated direct-TLS listener for the Studio-to-Ergonaut render bridge.
# Fail-closed: refuses to start unless STORYTIME_RENDER_BRIDGE_ENABLED=true and
# scoped TLS cert/key files are mounted. Never serves plaintext HTTP or trusts
# proxy forwarding headers.
set -euo pipefail

if [[ "${STORYTIME_RENDER_BRIDGE_ENABLED:-false}" != "true" && "${STORYTIME_RENDER_BRIDGE_ENABLED:-false}" != "1" ]]; then
  echo "Refusing to start Studio render bridge TLS listener: STORYTIME_RENDER_BRIDGE_ENABLED is not true" >&2
  exit 1
fi

CERTFILE="${STORYTIME_RENDER_BRIDGE_TLS_CERTFILE:-}"
KEYFILE="${STORYTIME_RENDER_BRIDGE_TLS_KEYFILE:-}"
PORT="${STORYTIME_RENDER_BRIDGE_TLS_PORT:-8443}"
HOST="${STORYTIME_RENDER_BRIDGE_TLS_HOST:-0.0.0.0}"

if [[ -z "${CERTFILE}" || -z "${KEYFILE}" || ! -r "${CERTFILE}" || ! -r "${KEYFILE}" ]]; then
  echo "Refusing to start Studio render bridge TLS listener: readable TLS cert/key files required" >&2
  exit 1
fi

EXTRA_ARGS=()
if [[ -n "${STORYTIME_RENDER_BRIDGE_TLS_CA_CERTS:-}" ]]; then
  if [[ ! -r "${STORYTIME_RENDER_BRIDGE_TLS_CA_CERTS}" ]]; then
    echo "Refusing to start: STORYTIME_RENDER_BRIDGE_TLS_CA_CERTS is unreadable" >&2
    exit 1
  fi
  EXTRA_ARGS+=(--ssl-ca-certs "${STORYTIME_RENDER_BRIDGE_TLS_CA_CERTS}")
  if [[ "${STORYTIME_RENDER_BRIDGE_TLS_REQUIRE_CLIENT_CERT:-false}" == "true" ]]; then
    EXTRA_ARGS+=(--ssl-cert-reqs 2)
  fi
fi

exec /app/.venv/bin/uvicorn \
  ergonaut.studio_bridge.transport:build_bridge_tls_asgi_app \
  --factory \
  --host "${HOST}" \
  --port "${PORT}" \
  --ssl-certfile "${CERTFILE}" \
  --ssl-keyfile "${KEYFILE}" \
  --no-proxy-headers \
  --no-server-header \
  "${EXTRA_ARGS[@]}"
