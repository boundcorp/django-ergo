"""Fernet-encrypted Redis store for ephemeral Vaultwarden sessions and staged passwords."""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings

from ergonaut.apps.vault.exceptions import VaultNotConfiguredError, VaultStoreError

DEFAULT_VAULTWARDEN_URL = "https://vault.octo.boundcorp.net"

DEFAULT_SESSION_TTL = 7200  # 2h
MIN_SESSION_TTL = 300  # 5m
MAX_SESSION_TTL = 28800  # 8h

DEFAULT_STAGED_TTL = 1800  # 30m
MIN_STAGED_TTL = 1
MAX_STAGED_TTL = 86400  # 24h

SESSION_REDIS_KEY = "ergonaut:vault:bw_session"
STAGED_REDIS_PREFIX = "ergonaut:vault:staged:"

HKDF_SALT = b"ergonaut-vault-fernet-v1"
SESSION_HKDF_INFO = b"ergonaut.apps.vault.session.v1"
STAGED_HKDF_INFO = b"ergonaut.apps.vault.staged_password.v1"

_STAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_cached_redis_clients: dict[str, Any] = {}


def get_vaultwarden_url() -> str:
    """Return configured Vaultwarden server URL, defaulting to BoundCorp's instance."""
    return (os.environ.get("VAULTWARDEN_URL") or "").strip() or DEFAULT_VAULTWARDEN_URL


def api_key_configured() -> bool:
    """Whether BW_CLIENTID and BW_CLIENTSECRET are both present in the environment."""
    return bool((os.environ.get("BW_CLIENTID") or "").strip() and (os.environ.get("BW_CLIENTSECRET") or "").strip())


def get_redis_client():
    """Resolve Ergonaut's configured Redis client, or None if Redis is not configured."""
    from ergonaut.apps.bots.tasks import redis_client

    client = redis_client()
    if client is not None:
        return client

    url = (getattr(settings, "VAULT_REDIS_URL", "") or getattr(settings, "CELERY_BROKER_URL", "") or "").strip()
    if not url.startswith(("redis://", "rediss://", "unix://")):
        return None
    if url not in _cached_redis_clients:
        import redis

        _cached_redis_clients[url] = redis.Redis.from_url(url)
    return _cached_redis_clients[url]


def derive_fernet_key(secret_key: str, *, info: bytes) -> bytes:
    """Derive a dedicated URL-safe base64 Fernet key from ``secret_key`` via HKDF(SHA256)."""
    if not isinstance(secret_key, str) or not secret_key:
        raise VaultNotConfiguredError("Django SECRET_KEY must be configured.")
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=HKDF_SALT,
        info=info,
    )
    return base64.urlsafe_b64encode(hkdf.derive(secret_key.encode("utf-8")))


def _validate_ttl(ttl_seconds: int, *, minimum: int, maximum: int, label: str) -> int:
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
        raise ValueError(f"{label} TTL must be an integer number of seconds.")
    if ttl_seconds < minimum or ttl_seconds > maximum:
        raise ValueError(f"{label} TTL must be between {minimum} and {maximum} seconds.")
    return ttl_seconds


def _as_bytes(raw: bytes | str) -> bytes:
    return raw if isinstance(raw, bytes) else raw.encode("utf-8")


def _parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


class VaultStore:
    """Fernet-encrypted Redis backing store for Vaultwarden session keys and staged passwords."""

    def __init__(self, *, redis_client: Any = None, secret_key: str | None = None) -> None:
        self._injected_redis = redis_client
        self._injected_secret_key = secret_key

    def _client(self) -> Any:
        client = self._injected_redis if self._injected_redis is not None else get_redis_client()
        if client is None:
            raise VaultNotConfiguredError("Redis is not configured for Vaultwarden session storage.")
        return client

    def _secret_key(self) -> str:
        if self._injected_secret_key is not None:
            return self._injected_secret_key
        return getattr(settings, "SECRET_KEY", "")

    def _session_fernet(self) -> Fernet:
        return Fernet(derive_fernet_key(self._secret_key(), info=SESSION_HKDF_INFO))

    def _staged_fernet(self) -> Fernet:
        return Fernet(derive_fernet_key(self._secret_key(), info=STAGED_HKDF_INFO))

    def _remaining_ttl(self, client: Any, key: str, expires_at: datetime, now: datetime) -> int | None:
        ttl_fn = getattr(client, "ttl", None)
        if callable(ttl_fn):
            try:
                raw_ttl = ttl_fn(key)
            except Exception:  # noqa: BLE001 - fall back to timestamp math
                raw_ttl = None
            if isinstance(raw_ttl, int):
                if raw_ttl == -2:
                    return None
                if raw_ttl > 0:
                    return raw_ttl
        remaining = int((expires_at - now).total_seconds())
        return remaining if remaining > 0 else None

    # -- Ephemeral BW_SESSION store -----------------------------------------

    def set_session(
        self,
        session_key: str,
        *,
        ttl_seconds: int = DEFAULT_SESSION_TTL,
        unlocked_by: str = "",
        session_id: str | None = None,
        bootstrap_data_json: str | None = None,
    ) -> dict[str, Any]:
        """Encrypt and store ``session_key`` (with optional bootstrap appdata) in Redis; return non-secret status."""
        if not isinstance(session_key, str) or not session_key.strip():
            raise ValueError("session_key must be a non-empty string.")
        if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
            raise ValueError("session_id must be a non-empty string when provided.")
        if bootstrap_data_json is not None and not isinstance(bootstrap_data_json, str):
            raise ValueError("bootstrap_data_json must be a string or None.")
        ttl = _validate_ttl(ttl_seconds, minimum=MIN_SESSION_TTL, maximum=MAX_SESSION_TTL, label="Session")

        resolved_session_id = session_id.strip() if session_id is not None else secrets.token_urlsafe(16)
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=ttl)
        payload = {
            "session_key": session_key.strip(),
            "session_id": resolved_session_id,
            "bootstrap_data_json": bootstrap_data_json,
            "unlocked_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
            "ttl_seconds": ttl,
            "unlocked_by": str(unlocked_by or ""),
        }
        token = self._session_fernet().encrypt(json.dumps(payload).encode("utf-8"))
        client = self._client()
        client.set(SESSION_REDIS_KEY, token, ex=ttl)
        return {
            "unlocked": True,
            "ttl_seconds": ttl,
            "expires_at": expires_at.isoformat(),
            "unlocked_at": payload["unlocked_at"],
            "unlocked_by": payload["unlocked_by"],
            "api_key_configured": api_key_configured(),
            "server_url": get_vaultwarden_url(),
        }

    def _read_session_payload(self) -> tuple[dict[str, Any] | None, int | None]:
        client = self._client()
        raw = client.get(SESSION_REDIS_KEY)
        if raw is None:
            return None, None
        try:
            decrypted = self._session_fernet().decrypt(_as_bytes(raw))
            payload = json.loads(decrypted.decode("utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("session_key"), str):
                raise ValueError("Malformed session payload.")
            expires_at = _parse_iso(payload["expires_at"])
        except (InvalidToken, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            raise VaultStoreError("Stored Vaultwarden session could not be decrypted.") from exc

        now = datetime.now(UTC)
        if expires_at <= now:
            client.delete(SESSION_REDIS_KEY)
            return None, None
        remaining = self._remaining_ttl(client, SESSION_REDIS_KEY, expires_at, now)
        if remaining is None:
            client.delete(SESSION_REDIS_KEY)
            return None, None
        return payload, remaining

    def get_session(self) -> str | None:
        """Return decrypted ``BW_SESSION`` if unlocked and unexpired, else ``None``."""
        payload, _ = self._read_session_payload()
        return payload["session_key"] if payload is not None else None

    def get_session_bundle(self) -> dict[str, Any] | None:
        """Return decrypted ``session_key``, ``session_id``, and ``bootstrap_data_json`` if unlocked."""
        payload, _ = self._read_session_payload()
        if payload is None:
            return None
        return {
            "session_key": payload["session_key"],
            "session_id": payload.get("session_id"),
            "bootstrap_data_json": payload.get("bootstrap_data_json"),
        }

    def clear_session(self) -> bool:
        """Delete the ephemeral ``BW_SESSION`` from Redis."""
        return bool(self._client().delete(SESSION_REDIS_KEY))

    def session_status(self) -> dict[str, Any]:
        """Return non-secret session metadata (never includes ``session_key``)."""
        base = {
            "unlocked": False,
            "ttl_seconds": None,
            "expires_at": None,
            "unlocked_at": None,
            "unlocked_by": "",
            "api_key_configured": api_key_configured(),
            "server_url": get_vaultwarden_url(),
        }
        payload, remaining = self._read_session_payload()
        if payload is None:
            return base
        return {
            **base,
            "unlocked": True,
            "ttl_seconds": remaining,
            "expires_at": payload["expires_at"],
            "unlocked_at": payload["unlocked_at"],
            "unlocked_by": str(payload.get("unlocked_by") or ""),
        }

    # -- Staged password store (for 2-phase rotation in PR 5) ---------------

    def stage_password(
        self,
        item_id: str,
        password: str,
        *,
        ttl_seconds: int = DEFAULT_STAGED_TTL,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Encrypt and stage a candidate password in Redis; return metadata only."""
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError("item_id must be a non-empty string.")
        if not isinstance(password, str) or not password:
            raise ValueError("password must be a non-empty string.")
        ttl = _validate_ttl(ttl_seconds, minimum=MIN_STAGED_TTL, maximum=MAX_STAGED_TTL, label="Staged password")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("metadata must be a dict or None.")

        safe_metadata = {k: v for k, v in (metadata or {}).items() if k != "password"}
        stage_id = secrets.token_urlsafe(24)
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=ttl)
        payload = {
            "stage_id": stage_id,
            "item_id": item_id.strip(),
            "password": password,
            "created_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
            "metadata": safe_metadata,
        }
        token = self._staged_fernet().encrypt(json.dumps(payload).encode("utf-8"))
        self._client().set(f"{STAGED_REDIS_PREFIX}{stage_id}", token, ex=ttl)
        return {
            "stage_id": stage_id,
            "item_id": payload["item_id"],
            "expires_at": payload["expires_at"],
            "ttl_seconds": ttl,
            "length": len(password),
        }

    def _decrypt_staged(self, raw: bytes | str) -> dict[str, Any]:
        try:
            decrypted = self._staged_fernet().decrypt(_as_bytes(raw))
            payload = json.loads(decrypted.decode("utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("password"), str):
                raise ValueError("Malformed staged password payload.")
            _parse_iso(payload["expires_at"])
            return payload
        except (InvalidToken, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            raise VaultStoreError("Stored staged password could not be decrypted.") from exc

    def get_staged_password(self, stage_id: str) -> dict[str, Any] | None:
        """Internal use only: decrypt and return a staged password record, or None if missing/expired."""
        if not isinstance(stage_id, str) or not _STAGE_ID_RE.match(stage_id):
            return None
        client = self._client()
        key = f"{STAGED_REDIS_PREFIX}{stage_id}"
        raw = client.get(key)
        if raw is None:
            return None
        payload = self._decrypt_staged(raw)
        now = datetime.now(UTC)
        expires_at = _parse_iso(payload["expires_at"])
        if expires_at <= now or self._remaining_ttl(client, key, expires_at, now) is None:
            client.delete(key)
            return None
        return {
            "stage_id": payload["stage_id"],
            "item_id": payload["item_id"],
            "password": payload["password"],
            "created_at": payload["created_at"],
            "expires_at": payload["expires_at"],
            "metadata": dict(payload.get("metadata") or {}),
        }

    def discard_staged_password(self, stage_id: str) -> bool:
        """Delete a staged password entry from Redis."""
        if not isinstance(stage_id, str) or not _STAGE_ID_RE.match(stage_id):
            return False
        return bool(self._client().delete(f"{STAGED_REDIS_PREFIX}{stage_id}"))

    def list_staged_metadata(self) -> list[dict[str, Any]]:
        """Return metadata-only summaries for all active staged passwords (never plaintext passwords)."""
        client = self._client()
        pattern = f"{STAGED_REDIS_PREFIX}*"
        scan_iter = getattr(client, "scan_iter", None)
        if callable(scan_iter):
            keys = list(scan_iter(match=pattern))
        else:
            keys = list(client.keys(pattern))

        now = datetime.now(UTC)
        items: list[dict[str, Any]] = []
        for raw_key in keys:
            key = raw_key.decode("utf-8") if isinstance(raw_key, bytes) else str(raw_key)
            raw = client.get(key)
            if raw is None:
                continue
            payload = self._decrypt_staged(raw)
            expires_at = _parse_iso(payload["expires_at"])
            remaining = self._remaining_ttl(client, key, expires_at, now)
            if expires_at <= now or remaining is None:
                client.delete(key)
                continue
            items.append(
                {
                    "stage_id": payload["stage_id"],
                    "item_id": payload["item_id"],
                    "created_at": payload["created_at"],
                    "expires_at": payload["expires_at"],
                    "ttl_seconds": remaining,
                    "length": len(payload["password"]),
                    "metadata": dict(payload.get("metadata") or {}),
                }
            )
        items.sort(key=lambda entry: entry["created_at"])
        return items


def default_store() -> VaultStore:
    """Return a ``VaultStore`` bound to Ergonaut's configured Redis and SECRET_KEY."""
    return VaultStore()
