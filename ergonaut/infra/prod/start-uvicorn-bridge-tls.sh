#!/usr/bin/env bash
# This launcher delegates socket configuration and TLS verification to the bridge protocol.
set -euo pipefail
exec /app/.venv/bin/python -m ergonaut.studio_bridge.launcher
