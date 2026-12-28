"""Tests for Fernet-encrypted Redis session and staged-password store."""

from __future__ import annotations

import json

import pytest

from ergonaut.apps.vault.exceptions import VaultNotConfiguredError, VaultStoreError
from ergonaut.apps.vault.store import (
    DEFAULT_SESSION_TTL,
    DEFAULT_VAULTWARDEN_URL,
    MAX_SESSION_TTL,
    MIN_SESSION_TTL,
    SESSION_HKDF_INFO,
    SESSION_REDIS_KEY,
    STAGED_HKDF_INFO,
    STAGED_REDIS_PREFIX,
    VaultStore,
    derive_fernet_key,
)
from ergonaut.apps.vault.tests.conftest import FakeRedis


def test_hkdf_derives_distinct_keys_for_session_and_staged():
    secret = "synthetic-django-secret-key-at-least-32-chars"
    k1 = derive_fernet_key(secret, info=SESSION_HKDF_INFO)
    k2 = derive_fernet_key(secret, info=STAGED_HKDF_INFO)
    assert k1 != k2
    assert derive_fernet_key(secret, info=SESSION_HKDF_INFO) == k1


def test_session_encrypt_decrypt_status_and_lock(monkeypatch):
    monkeypatch.setenv("BW_CLIENTID", "synthetic-client-id")
    monkeypatch.setenv("BW_CLIENTSECRET", "synthetic-client-secret")
    monkeypatch.delenv("VAULTWARDEN_URL", raising=False)
    redis = FakeRedis()
    store = VaultStore(redis_client=redis, secret_key="synthetic-secret-key-for-tests-123456")

    empty_status = store.session_status()
    assert empty_status == {
        "unlocked": False,
        "ttl_seconds": None,
        "expires_at": None,
        "unlocked_at": None,
        "unlocked_by": "",
        "api_key_configured": True,
        "server_url": DEFAULT_VAULTWARDEN_URL,
    }
    assert store.get_session() is None

    session_key = "synthetic-bw-session-secret-value"
    status = store.set_session(session_key, ttl_seconds=DEFAULT_SESSION_TTL, unlocked_by="lee@example.test")
    assert status["unlocked"] is True
    assert status["ttl_seconds"] == DEFAULT_SESSION_TTL
    assert status["unlocked_by"] == "lee@example.test"
    assert status["api_key_configured"] is True
    assert status["server_url"] == DEFAULT_VAULTWARDEN_URL
    assert "session_key" not in status
    assert session_key not in json.dumps(status)

    raw_redis = redis.data[SESSION_REDIS_KEY]
    assert session_key.encode() not in raw_redis
    assert b"lee@example.test" not in raw_redis

    assert store.get_session() == session_key
    bundle = store.get_session_bundle()
    assert bundle is not None
    assert bundle["session_key"] == session_key
    assert isinstance(bundle["session_id"], str) and bundle["session_id"]
    assert bundle["bootstrap_data_json"] is None
    assert "session_key" not in store.session_status()
    assert "bootstrap_data_json" not in store.session_status()

    bootstrap_json = json.dumps({"__PROTECTED__userKey": "protected-val", "serverUrl": "https://vault.example.test"})
    status2 = store.set_session(
        session_key,
        ttl_seconds=DEFAULT_SESSION_TTL,
        unlocked_by="lee@example.test",
        session_id="sid-123",
        bootstrap_data_json=bootstrap_json,
    )
    assert "session_key" not in status2
    assert "bootstrap_data_json" not in status2
    assert "protected-val" not in json.dumps(status2)
    assert "protected-val" not in json.dumps(store.session_status())
    assert "bootstrap_data_json" not in store.session_status()
    assert store.get_session_bundle() == {
        "session_key": session_key,
        "session_id": "sid-123",
        "bootstrap_data_json": bootstrap_json,
    }

    assert store.clear_session() is True
    assert store.clear_session() is False
    assert store.get_session() is None
    assert store.get_session_bundle() is None
    assert store.session_status()["unlocked"] is False


@pytest.mark.parametrize("bad_ttl", [0, -10, 299, 28801, "7200", True, None, 1.5])
def test_session_ttl_validation_rejects_out_of_range(bad_ttl):
    store = VaultStore(redis_client=FakeRedis(), secret_key="synthetic-secret-key")
    with pytest.raises(ValueError):
        store.set_session("synthetic-session", ttl_seconds=bad_ttl)


def test_session_ttl_bounds_and_expiry():
    redis = FakeRedis()
    store = VaultStore(redis_client=redis, secret_key="synthetic-secret-key")
    assert store.set_session("tok-min", ttl_seconds=MIN_SESSION_TTL)["ttl_seconds"] == MIN_SESSION_TTL
    assert store.set_session("tok-max", ttl_seconds=MAX_SESSION_TTL)["ttl_seconds"] == MAX_SESSION_TTL

    redis.advance(MAX_SESSION_TTL + 1)
    assert store.get_session() is None
    assert store.session_status()["unlocked"] is False


def test_wrong_key_and_tampering_fail_closed():
    redis = FakeRedis()
    store_a = VaultStore(redis_client=redis, secret_key="secret-key-pod-a")
    store_b = VaultStore(redis_client=redis, secret_key="secret-key-pod-b")

    store_a.set_session("synthetic-session-value", ttl_seconds=600)
    with pytest.raises(VaultStoreError):
        store_b.get_session()
    with pytest.raises(VaultStoreError):
        store_b.session_status()

    raw = bytearray(redis.data[SESSION_REDIS_KEY])
    raw[-5] ^= 0xFF
    redis.data[SESSION_REDIS_KEY] = bytes(raw)
    with pytest.raises(VaultStoreError):
        store_a.get_session()


def test_staged_password_lifecycle_and_metadata_only_listing():
    redis = FakeRedis()
    store = VaultStore(redis_client=redis, secret_key="synthetic-secret-key")
    candidate = "Synthetic-Rotated-Passphrase-!99"

    staged = store.stage_password(
        "item-42",
        candidate,
        ttl_seconds=600,
        metadata={"reason": "routine-rotation", "password": "ignored-nested-password"},
    )
    assert set(staged.keys()) == {"stage_id", "item_id", "expires_at", "ttl_seconds", "length"}
    assert staged["item_id"] == "item-42"
    assert staged["ttl_seconds"] == 600
    assert staged["length"] == len(candidate)
    assert candidate not in json.dumps(staged)

    raw_blob = redis.data[f"{STAGED_REDIS_PREFIX}{staged['stage_id']}"]
    assert candidate.encode() not in raw_blob

    listing = store.list_staged_metadata()
    assert len(listing) == 1
    assert listing[0]["stage_id"] == staged["stage_id"]
    assert listing[0]["item_id"] == "item-42"
    assert listing[0]["length"] == len(candidate)
    assert "password" not in listing[0]
    assert "password" not in listing[0]["metadata"]
    assert candidate not in json.dumps(listing)

    # Staged key uses its own HKDF info and cannot be read as a session key.
    redis.data[SESSION_REDIS_KEY] = raw_blob
    with pytest.raises(VaultStoreError):
        store.get_session()
    redis.delete(SESSION_REDIS_KEY)

    record = store.get_staged_password(staged["stage_id"])
    assert record is not None
    assert record["item_id"] == "item-42"
    assert record["password"] == candidate

    # Wrong key / tampering fails closed
    wrong_store = VaultStore(redis_client=redis, secret_key="different-secret")
    with pytest.raises(VaultStoreError):
        wrong_store.get_staged_password(staged["stage_id"])

    assert store.discard_staged_password(staged["stage_id"]) is True
    assert store.discard_staged_password(staged["stage_id"]) is False
    assert store.get_staged_password(staged["stage_id"]) is None
    assert store.list_staged_metadata() == []


def test_staged_password_expiry_and_validation():
    redis = FakeRedis()
    store = VaultStore(redis_client=redis, secret_key="synthetic-secret-key")
    staged = store.stage_password("item-9", "synthetic-candidate", ttl_seconds=10)
    redis.advance(11)
    assert store.get_staged_password(staged["stage_id"]) is None
    assert store.list_staged_metadata() == []

    with pytest.raises(ValueError):
        store.stage_password("", "pw")
    with pytest.raises(ValueError):
        store.stage_password("item-9", "")
    with pytest.raises(ValueError):
        store.stage_password("item-9", "pw", ttl_seconds=0)


def test_missing_redis_raises_not_configured(monkeypatch, settings):
    monkeypatch.delenv("REDIS_URL", raising=False)
    settings.CELERY_BROKER_URL = None
    settings.VAULT_REDIS_URL = ""
    store = VaultStore(secret_key="synthetic-secret-key")
    with pytest.raises(VaultNotConfiguredError):
        store.session_status()
