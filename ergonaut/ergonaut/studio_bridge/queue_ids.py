"""Stable internal identifiers for the Storytime queue's 56-character limit."""

import hashlib


def queue_intent_id(intent_id: str) -> str:
    """Map a wire ID to a domain-separated 56-character queue identifier."""
    digest = hashlib.sha256(b"studio-render-bridge/queue-intent-id/v1\0" + intent_id.encode("utf-8"))
    return "stb_" + digest.hexdigest()[:52]
