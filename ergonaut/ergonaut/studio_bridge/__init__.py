"""Authenticated Studio-to-Ergonaut render bridge receiver and client protocol.

Fail-closed by default:
- Disabled unless ``STORYTIME_RENDER_BRIDGE_ENABLED=true`` and valid digest-only
  verifiers + protected server-side policy + direct-TLS transport are configured.
- Receiver stores ONLY SHA-256 verifiers (never the raw bearer token).
- Never accepts actor identity, Telegram ID, role, session, provider, model, or
  project authority from caller requests.
- Rechecks the mapped Telegram actor's live role through the PR #453 runtime seam
  on every request and fails closed when PR #453 policy runtime is absent.
"""

from ergonaut.studio_bridge.config import BridgeError

__all__ = ["BridgeError"]
