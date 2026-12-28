"""Sanitized exception hierarchy for the Vaultwarden runtime."""

from __future__ import annotations


class VaultError(Exception):
    """Base error for Vaultwarden runtime failures (messages are safe to surface)."""


class VaultLockedError(VaultError):
    """Vaultwarden has no active unlock session or the session was rejected."""


class VaultNotConfiguredError(VaultError):
    """Required Vaultwarden configuration (API key, Redis, or bw binary) is missing."""


class VaultCommandError(VaultError):
    """A Vaultwarden CLI invocation failed or returned malformed output."""


class VaultStoreError(VaultError):
    """Encrypted Vaultwarden Redis state could not be read or verified."""
