"""Adversarial, contract, and real-TLS tests for the Studio-to-Ergonaut render bridge."""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import io
import ipaddress
import json
import logging
import secrets
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from django.db import connections
from django.test import Client
from django_ergo.bots import webhooks
from django_ergo.conversation.models import ConversationSession
from PIL import Image

from ergonaut.access_logging import OAuthCallbackQueryFilter
from ergonaut.apps.bots.models import (
    StudioBridgeArtifact,
    StudioBridgeAuditEvent,
    StudioBridgeJob,
)
from ergonaut.apps.users.factories import UserFactory
from ergonaut.apps.users.models import ApiKey
from ergonaut.studio_bridge.client import BridgeClientError, StudioRenderBridgeClient
from ergonaut.studio_bridge.config import PROTOCOL_VERSION, BridgeError, compute_token_sha256
from ergonaut.studio_bridge.queue_adapter import (
    FixtureRenderQueueAdapter,
    StorytimeBotQueueAdapter,
    override_queue_adapter,
)
from ergonaut.studio_bridge.transport import build_uvicorn_tls_config, direct_tls_test_environ

LEE_TELEGRAM_ID = 107609281
TEST_TOKEN_PRIMARY = "test_bridge_primary_token_0123456789abcdef0123456789abcdef"
TEST_TOKEN_NEXT = "test_bridge_next_token_fedcba9876543210fedcba9876543210"
TEST_SCRIPT_SHA = hashlib.sha256(b"approved-script-v3").hexdigest()
TEST_BIBLE_SHA = hashlib.sha256(b"approved-bible-v1").hexdigest()
TEST_SEASON_SHA = hashlib.sha256(b"approved-season-v1").hexdigest()
TEST_BRIDGE_HOST = "ergonaut-bridge.ergonaut.svc.cluster.local:8443"


# -- PR #453 seam test doubles (never mint/copy PR #453 internals) -----------


@dataclass(frozen=True)
class _FakePR453Policy:
    version: str
    sha256: str
    roles: dict[str, str]

    def is_super_admin(self, role: str) -> bool:
        return role == "super_admin"


@dataclass(frozen=True)
class _FakePR453UserEntry:
    telegram_id: str
    username: str = ""
    role: str = ""
    label: str = ""


class _FakePR453TelegramPlugin:
    """Minimal test double matching PR #453's TelegramPlugin public interface."""

    def __init__(self, entries: dict[str, _FakePR453UserEntry], *, policy: _FakePR453Policy | None = None):
        self.user_entries = dict(entries)
        self.policy = policy or _FakePR453Policy(
            version="2026-12-07.1",
            sha256=hashlib.sha256(b"test-policy-v1").hexdigest(),
            roles={"super_admin": "full", "owner": "scoped", "writer": "restricted"},
        )

    def user_entry_for(self, sender_id):
        if sender_id is None or isinstance(sender_id, bool):
            return None
        return self.user_entries.get(str(sender_id))

    def is_super_admin_role(self, role: str) -> bool:
        return self.policy.is_super_admin(role)


class _LegacyOriginMainTelegramPlugin:
    """Represents origin/main TelegramPlugin before PR #453 (no policy / user_entry_for)."""

    def __init__(self, users: dict[str, str]):
        self.users = dict(users)


class _FakeBot:
    def __init__(self, name: str, plugins: dict[str, object], tool_modules=(), root_dir: Path | None = None):
        self.name = name
        self._plugins = dict(plugins)
        self.tool_modules = list(tool_modules)
        self.definition = SimpleNamespace(root_dir=root_dir)

    def plugin(self, name: str):
        return self._plugins.get(name)


class _FakeRegistry:
    def __init__(self, bots: dict[str, _FakeBot], failed: dict[str, str] | None = None):
        self._bots = dict(bots)
        self.failed = dict(failed or {})

    def __contains__(self, name: str) -> bool:
        return name in self._bots

    def get(self, name: str):
        return self._bots[name]


# -- Ephemeral test-only self-signed CA + server certs (NEVER live creds) ----


@pytest.fixture(autouse=True)
def _remove_ephemeral_test_keys(request):
    tmp_path = request.getfixturevalue("tmp_path") if "tmp_path" in request.fixturenames else None
    yield
    if tmp_path is not None:
        for path in tmp_path.glob("*_srv.key"):
            path.unlink(missing_ok=True)


def _generate_ephemeral_test_pki(tmp_path: Path, *, ca_name: str = "Test Bridge CA", dns_names=("localhost",)):
    now = datetime.datetime.now(datetime.UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ca_name)])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    ca_path = tmp_path / f"{ca_name.lower().replace(' ', '_')}_ca.pem"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, dns_names[0])])
    san = x509.SubjectAlternativeName(
        [*(x509.DNSName(n) for n in dns_names), x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]
    )
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_subject)
        .issuer_name(ca_subject)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(san, critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    cert_path = tmp_path / f"{ca_name.lower().replace(' ', '_')}_srv.pem"
    key_path = tmp_path / f"{ca_name.lower().replace(' ', '_')}_srv.key"
    cert_path.write_bytes(srv_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        srv_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    return ca_path, cert_path, key_path


# -- Test harness fixture ----------------------------------------------------


def _make_policy(
    *,
    owning_session_id: str,
    lee_username: str,
    auto_authorize_free: bool = False,
    auto_drain_enabled: bool = False,
    approved_script_sha256s: list[str] | None = None,
    extra_accounts: dict | None = None,
    credential_bindings: dict[str, list[str]] | None = None,
) -> dict:
    bindings = {
        "studio_user:lee": {
            "telegram_user_id": LEE_TELEGRAM_ID,
            "ergonaut_username": lee_username,
            "allowed_roles": ["super_admin"],
            "owning_session_id": owning_session_id,
            "approved_projects": {
                "title-e": {
                    "storytime_project": "title-e",
                    "allowed_episodes": ["ep01", "ep02"],
                    "free_route_only": True,
                    "auto_authorize_free": auto_authorize_free,
                    "auto_drain_enabled": auto_drain_enabled,
                    "approved_script_sha256s": [TEST_SCRIPT_SHA]
                    if approved_script_sha256s is None
                    else approved_script_sha256s,
                    "require_script_approval_ref": True,
                    "max_intents_per_request": 500,
                    "max_in_flight": 2,
                    "max_attempts": 2,
                }
            },
        }
    }
    if extra_accounts:
        bindings.update(extra_accounts)
    if credential_bindings is None:
        all_accounts = sorted(bindings)
        credential_bindings = {
            compute_token_sha256(TEST_TOKEN_PRIMARY): all_accounts,
            compute_token_sha256(TEST_TOKEN_NEXT): all_accounts,
        }
    return {
        "schema_version": 1,
        "service_id": "storytime-studio",
        "bot_name": "storytime",
        "allowed_operations": ["submit", "status", "artifact_read"],
        "credential_bindings": credential_bindings,
        "account_bindings": bindings,
    }


def _bridge_headers(
    *,
    token: str = TEST_TOKEN_PRIMARY,
    account_id: str = "studio_user:lee",
    idempotency_key: str | None = None,
    nonce: str | None = None,
    timestamp: int | None = None,
    host: str = TEST_BRIDGE_HOST,
    direct_tls: bool = True,
    extra: dict | None = None,
) -> dict:
    hdrs: dict = {
        "HTTP_AUTHORIZATION": f"Bearer {token}",
        "HTTP_X_BRIDGE_PROTOCOL": PROTOCOL_VERSION,
        "HTTP_X_BRIDGE_TIMESTAMP": str(int(time.time()) if timestamp is None else timestamp),
        "HTTP_X_BRIDGE_NONCE": nonce if nonce is not None else secrets.token_urlsafe(24),
        "HTTP_X_STUDIO_ACCOUNT_ID": account_id,
        "HTTP_HOST": host,
    }
    if idempotency_key is not None:
        hdrs["HTTP_IDEMPOTENCY_KEY"] = idempotency_key
    if direct_tls:
        hdrs.update(direct_tls_test_environ())
    if extra:
        hdrs.update(extra)
    return hdrs


def _sample_submit_body(**overrides) -> dict:
    body = {
        "studio_project_id": "title-e",
        "episode": "ep01",
        "handoff_id": "handoff-001",
        "script_revision": 3,
        "script_content_sha256": TEST_SCRIPT_SHA,
        "bible_content_sha256": TEST_BIBLE_SHA,
        "season_content_sha256": TEST_SEASON_SHA,
        "script_approval_ref": "studio-approval:101",
        "origin_request_id": "origin-req-1",
        "authorize_free": False,
        "enable_auto_drain": False,
        "max_in_flight": 2,
        "max_attempts": 1,
        "intents": [
            {
                "intent_id": "title-e-ep01-s001",
                "shot": "S001",
                "revision": 3,
                "attempt": 1,
                "prompt": "Warm amber studio portrait of a lantern keeper on a cliff.",
                "aspect_ratio": "16:9",
                "megapixels": "1",
                "expand_prompt": False,
                "seed": 4242,
            }
        ],
    }
    body.update(overrides)
    return body


@pytest.fixture
def bridge_env(db, settings, tmp_path, monkeypatch):
    """Configure an isolated bridge receiver environment with a PR #453 seam and fixture queue."""
    lee = UserFactory(username="leeward@boundcorp.net", email="leeward@boundcorp.net", telegram_id=LEE_TELEGRAM_ID)
    session = ConversationSession.objects.create(
        bot_name="storytime",
        user=lee,
    )
    tg_plugin = _FakePR453TelegramPlugin(
        {
            str(LEE_TELEGRAM_ID): _FakePR453UserEntry(
                telegram_id=str(LEE_TELEGRAM_ID),
                username=lee.username,
                role="super_admin",
                label="Lee",
            )
        }
    )
    bot = _FakeBot("storytime", {"telegram": tg_plugin})
    prev_registry = webhooks.get_registry()
    webhooks.set_registry(_FakeRegistry({"storytime": bot}))

    policy = _make_policy(owning_session_id=str(session.id), lee_username=lee.username)
    settings.STORYTIME_RENDER_BRIDGE_ENABLED = True
    settings.STORYTIME_RENDER_BRIDGE_SERVICE_ID = "storytime-studio"
    settings.STORYTIME_RENDER_BRIDGE_TOKEN_SHA256 = compute_token_sha256(TEST_TOKEN_PRIMARY)
    settings.STORYTIME_RENDER_BRIDGE_TOKEN_SHA256_NEXT = ""
    settings.STORYTIME_RENDER_BRIDGE_REVOKED_SHA256 = []
    settings.STORYTIME_RENDER_BRIDGE_TRANSPORT_MODE = "direct_tls"
    settings.STORYTIME_RENDER_BRIDGE_ALLOWED_HOSTS = [TEST_BRIDGE_HOST, "127.0.0.1", "localhost"]
    settings.STORYTIME_RENDER_BRIDGE_TIMESTAMP_SKEW_SECONDS = 60
    settings.STORYTIME_RENDER_BRIDGE_POLICY_FILE = ""
    settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(policy)
    settings.STORYTIME_RENDER_BRIDGE_ALLOW_FIXTURE_ADAPTER = True

    adapter = FixtureRenderQueueAdapter(tmp_path / "fixture-artifacts")
    try:
        with override_queue_adapter(adapter):
            yield SimpleNamespace(
                lee=lee,
                session=session,
                tg_plugin=tg_plugin,
                bot=bot,
                adapter=adapter,
                settings=settings,
                policy=policy,
                tmp_path=tmp_path,
            )
    finally:
        webhooks.set_registry(prev_registry)


# -- 1. Fail-closed config, auth, rotation, revocation, domain separation ----


@pytest.mark.django_db
def test_disabled_by_default_and_malformed_config_fail_closed(bridge_env):
    client = Client()
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_ENABLED = False
    resp = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-disabled"),
    )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "bridge_disabled"

    # Raw plaintext token placed in SHA256 verifier setting must fail closed.
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_ENABLED = True
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_TOKEN_SHA256 = TEST_TOKEN_PRIMARY
    resp = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-bad-hash"),
    )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "bridge_misconfigured"

    # Wildcard allowed host must fail closed.
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_TOKEN_SHA256 = compute_token_sha256(TEST_TOKEN_PRIMARY)
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_ALLOWED_HOSTS = ["*"]
    resp = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-wildcard"),
    )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "bridge_misconfigured"

    # Policy attempting free_route_only=False or forbidden operation fails closed.
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_ALLOWED_HOSTS = [TEST_BRIDGE_HOST]
    bad_policy = json.loads(bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON)
    bad_policy["allowed_operations"].append("approve_paid")
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(bad_policy)
    resp = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-bad-op"),
    )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "bridge_misconfigured"


@pytest.mark.django_db
def test_rotation_overlap_revocation_and_credential_domain_isolation(bridge_env):
    client = Client(enforce_csrf_checks=True)

    # Wrong bearer rejected.
    bad = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(token="wrong_token_value_12345678901234567890", idempotency_key="idem-wrong"),
    )
    assert bad.status_code == 401
    assert TEST_TOKEN_PRIMARY not in bad.content.decode()

    # Overlap rotation: primary + next both accepted.
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_TOKEN_SHA256_NEXT = compute_token_sha256(TEST_TOKEN_NEXT)
    r_primary = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(token=TEST_TOKEN_PRIMARY, idempotency_key="idem-rot-1"),
    )
    assert r_primary.status_code == 201
    job1 = StudioBridgeJob.objects.get(id=r_primary.json()["job_id"])
    assert job1.credential_slot == "primary"
    assert TEST_TOKEN_PRIMARY not in job1.credential_fingerprint

    r_next = client.get(
        f"/api/studio-render-bridge/v1/jobs/{job1.id}",
        **_bridge_headers(token=TEST_TOKEN_NEXT),
    )
    assert r_next.status_code == 200
    assert StudioBridgeAuditEvent.objects.filter(credential_slot="next", operation="status", outcome="allowed").exists()

    # Immediate revocation of primary blocks primary while next continues working.
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_REVOKED_SHA256 = [compute_token_sha256(TEST_TOKEN_PRIMARY)]
    r_revoked = client.get(
        f"/api/studio-render-bridge/v1/jobs/{job1.id}",
        **_bridge_headers(token=TEST_TOKEN_PRIMARY),
    )
    assert r_revoked.status_code == 401
    assert r_revoked.json()["error"]["code"] == "credential_revoked"
    assert (
        client.get(f"/api/studio-render-bridge/v1/jobs/{job1.id}", **_bridge_headers(token=TEST_TOKEN_NEXT)).status_code
        == 200
    )

    # Strict domain isolation: bridge token rejected on all standard Ergonaut APIs.
    for path in ("/api/auth/me", "/api/sessions", "/api/bots"):
        res = client.get(path, HTTP_AUTHORIZATION=f"Bearer {TEST_TOKEN_NEXT}")
        assert res.status_code == 401

    # Standard Ergonaut ApiKey rejected on bridge endpoints.
    _, api_key = ApiKey.issue(bridge_env.lee, "regular-key")
    res = client.get(
        f"/api/studio-render-bridge/v1/jobs/{job1.id}",
        **_bridge_headers(token=api_key),
    )
    assert res.status_code == 401

    # Verify raw tokens never appear in any audit row.
    for event in StudioBridgeAuditEvent.objects.all():
        blob = f"{event.service_id}|{event.credential_fingerprint}|{event.reason_code}|{event.detail}"
        assert TEST_TOKEN_PRIMARY not in blob
        assert TEST_TOKEN_NEXT not in blob


# -- 2. Transport hardening & proxy spoofing refusal -------------------------


@pytest.mark.django_db
def test_plaintext_http_and_proxy_spoofing_and_host_checks_fail_closed(bridge_env):
    client = Client()

    # Plaintext HTTP without direct-TLS sentinel fails closed even with spoofed X-Forwarded-Proto: https.
    bridge_env.settings.SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    resp = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(
            idempotency_key="idem-plain-http",
            direct_tls=False,
            extra={"HTTP_X_FORWARDED_PROTO": "https"},
        ),
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "proxy_hop_forbidden"

    # Plaintext HTTP without proxy header fails with 426 direct_tls_required.
    resp = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-no-tls", direct_tls=False),
    )
    assert resp.status_code == 426
    assert resp.json()["error"]["code"] == "direct_tls_required"

    # Spoofed HTTP header attempting to forge internal marker fails closed.
    resp = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(
            idempotency_key="idem-forge-hdr",
            direct_tls=False,
            extra={"HTTP_ERGONAUT_STUDIO_BRIDGE_DIRECT_TLS": "true"},
        ),
    )
    assert resp.status_code == 426

    # Disallowed Host rejected.
    resp = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-bad-host", host="evil.example.com"),
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_host"

    # Token passed in URL query parameter is refused and stripped by access log filter.
    resp = client.post(
        "/api/studio-render-bridge/v1/submit?token=should-never-be-in-query",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-query-tok"),
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "token_in_query_forbidden"

    log_filter = OAuthCallbackQueryFilter()
    rec = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:9999", "GET", "/api/studio-render-bridge/v1/jobs/123?token=secret123", "1.1", 400),
        exc_info=None,
    )
    assert log_filter.filter(rec) is True
    assert "secret123" not in str(rec.args)
    assert rec.args[2] == "/api/studio-render-bridge/v1/jobs/123"


# -- 3. Actor spoofing, PR #453 seam & live role recheck ---------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "spoof_field,spoof_value",
    [
        ("studio_account_id", "studio_user:lee"),
        ("telegram_user_id", 107609281),
        ("role", "super_admin"),
        ("is_super_admin", True),
        ("service_actor", {"verified": True}),
        ("owner_id", "ae074ced8b45"),
        ("session_id", str(uuid.uuid4())),
        ("provider", "gemini"),
        ("model", "gemini-3.1-flash-image"),
        ("paid", True),
        ("approve", True),
        ("url", "http://169.254.169.254/latest/meta-data/"),
        ("path", "/etc/passwd"),
    ],
)
def test_actor_and_provider_and_url_spoofing_fields_rejected(bridge_env, spoof_field, spoof_value):
    client = Client()
    body = _sample_submit_body()
    body[spoof_field] = spoof_value
    resp = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body),
        content_type="application/json",
        **_bridge_headers(idempotency_key=f"idem-spoof-{spoof_field}"),
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_payload"


@pytest.mark.django_db
def test_intent_references_and_spoofed_provider_rejected(bridge_env):
    client = Client()
    body = _sample_submit_body()
    body["intents"][0]["references"] = ["/etc/passwd"]
    resp = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-ref-spoof"),
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_payload"


@pytest.mark.django_db
def test_pr453_unsupported_fails_closed_and_live_role_recheck_enforced(bridge_env):
    client = Client()

    # Swap to legacy origin/main TelegramPlugin (no user_entry_for / policy) -> MUST fail closed 503.
    legacy_bot = _FakeBot("storytime", {"telegram": _LegacyOriginMainTelegramPlugin({str(LEE_TELEGRAM_ID): "lee"})})
    webhooks.set_registry(_FakeRegistry({"storytime": legacy_bot}))
    resp = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-no-453"),
    )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "role_policy_unsupported"

    # Restore PR #453 seam, submit succeeds, then demote Lee's role -> next status & artifact read fail closed!
    webhooks.set_registry(_FakeRegistry({"storytime": bridge_env.bot}))
    r_sub = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-live-recheck"),
    )
    assert r_sub.status_code == 201
    job_id = r_sub.json()["job_id"]

    # Complete artifact while role is valid so artifact exists.
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="title-e-ep01-s001"
    )
    r_stat = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())
    assert r_stat.status_code == 200
    artifact_id = r_stat.json()["artifacts"][0]["artifact_id"]

    # Dynamically demote Lee's live role from super_admin -> writer.
    bridge_env.tg_plugin.user_entries[str(LEE_TELEGRAM_ID)] = _FakePR453UserEntry(
        telegram_id=str(LEE_TELEGRAM_ID),
        username=bridge_env.lee.username,
        role="writer",
        label="Lee",
    )
    r_denied_status = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())
    assert r_denied_status.status_code == 403
    assert r_denied_status.json()["error"]["code"] == "actor_role_denied"

    r_denied_art = client.get(
        f"/api/studio-render-bridge/v1/jobs/{job_id}/artifacts/{artifact_id}",
        **_bridge_headers(),
    )
    assert r_denied_art.status_code == 403
    assert r_denied_art.json()["error"]["code"] == "actor_role_denied"

    # Stale bot config reload failure in ReloadingRegistry fails closed 503 role_policy_stale.
    bot_root = bridge_env.tmp_path / "storytime-bot"
    bot_root.mkdir(exist_ok=True)
    stale_bot = _FakeBot("storytime", {"telegram": bridge_env.tg_plugin}, root_dir=bot_root)
    webhooks.set_registry(_FakeRegistry({"storytime": stale_bot}, failed={str(bot_root): "YAML parse error"}))
    r_stale = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())
    assert r_stale.status_code == 503
    assert r_stale.json()["error"]["code"] == "role_policy_stale"


@pytest.mark.django_db
def test_credential_to_account_scope_prevents_account_impersonation(bridge_env):
    """A credential pinned to studio_user:lee cannot assert studio_user:second even if second is in policy."""
    policy = _make_policy(
        owning_session_id=str(bridge_env.session.id),
        lee_username=bridge_env.lee.username,
        extra_accounts={
            "studio_user:second": {
                "telegram_user_id": LEE_TELEGRAM_ID,
                "ergonaut_username": bridge_env.lee.username,
                "allowed_roles": ["super_admin"],
                "owning_session_id": str(bridge_env.session.id),
                "approved_projects": {
                    "title-e": {
                        "storytime_project": "title-e",
                        "allowed_episodes": ["ep01"],
                        "free_route_only": True,
                        "auto_authorize_free": False,
                        "auto_drain_enabled": False,
                        "approved_script_sha256s": [],
                        "require_script_approval_ref": True,
                        "max_intents_per_request": 500,
                        "max_in_flight": 2,
                        "max_attempts": 1,
                    }
                },
            }
        },
        credential_bindings={
            compute_token_sha256(TEST_TOKEN_PRIMARY): ["studio_user:lee"],
            compute_token_sha256(TEST_TOKEN_NEXT): ["studio_user:second"],
        },
    )
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(policy)
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_TOKEN_SHA256_NEXT = compute_token_sha256(TEST_TOKEN_NEXT)

    client = Client()
    r_cross = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(
            token=TEST_TOKEN_PRIMARY,
            account_id="studio_user:second",
            idempotency_key="idem-cred-cross-acct",
        ),
    )
    assert r_cross.status_code == 403
    assert r_cross.json()["error"]["code"] == "credential_account_scope_denied"


# -- 4. Project / episode / script / account isolation -----------------------


@pytest.mark.django_db
def test_team_project_episode_script_and_cross_account_escapes_denied(bridge_env):
    client = Client()

    # Unbound Studio account denied.
    assert (
        client.post(
            "/api/studio-render-bridge/v1/submit",
            data=json.dumps(_sample_submit_body()),
            content_type="application/json",
            **_bridge_headers(account_id="studio_user:intruder", idempotency_key="idem-unbound"),
        ).status_code
        == 403
    )

    # Unapproved project denied.
    assert (
        client.post(
            "/api/studio-render-bridge/v1/submit",
            data=json.dumps(_sample_submit_body(studio_project_id="secret-other-project")),
            content_type="application/json",
            **_bridge_headers(idempotency_key="idem-bad-proj"),
        ).status_code
        == 403
    )

    # Unapproved episode denied.
    assert (
        client.post(
            "/api/studio-render-bridge/v1/submit",
            data=json.dumps(_sample_submit_body(episode="ep99")),
            content_type="application/json",
            **_bridge_headers(idempotency_key="idem-bad-ep"),
        ).status_code
        == 403
    )

    # Approved script hash allowlist enforced when populated.
    policy = _make_policy(
        owning_session_id=str(bridge_env.session.id),
        lee_username=bridge_env.lee.username,
        approved_script_sha256s=[TEST_SCRIPT_SHA],
        extra_accounts={
            "studio_user:second": {
                "telegram_user_id": LEE_TELEGRAM_ID,
                "ergonaut_username": bridge_env.lee.username,
                "allowed_roles": ["super_admin"],
                "owning_session_id": str(bridge_env.session.id),
                "approved_projects": {
                    "other-project": {
                        "storytime_project": "other-project",
                        "allowed_episodes": ["ep01"],
                        "free_route_only": True,
                        "auto_authorize_free": False,
                        "auto_drain_enabled": False,
                        "approved_script_sha256s": [],
                        "require_script_approval_ref": True,
                        "max_intents_per_request": 500,
                        "max_in_flight": 2,
                        "max_attempts": 1,
                    }
                },
            }
        },
    )
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(policy)
    r_wrong_hash = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body(script_content_sha256="0" * 64)),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-wrong-sha"),
    )
    assert r_wrong_hash.status_code == 403
    assert r_wrong_hash.json()["error"]["code"] == "script_not_approved"

    # Submit legitimate job for lee/title-e and complete its fixture artifact.
    r_ok = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-isolation-1"),
    )
    assert r_ok.status_code == 201
    job_id = r_ok.json()["job_id"]
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="title-e-ep01-s001"
    )
    art_id = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers()).json()["artifacts"][0][
        "artifact_id"
    ]

    # Second account cannot read lee's job status, idempotency lookup, or artifact.
    assert (
        client.get(
            f"/api/studio-render-bridge/v1/jobs/{job_id}",
            **_bridge_headers(account_id="studio_user:second"),
        ).status_code
        == 404
    )
    assert (
        client.get(
            "/api/studio-render-bridge/v1/jobs/by-idempotency/idem-isolation-1",
            **_bridge_headers(account_id="studio_user:second"),
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/studio-render-bridge/v1/jobs/{job_id}/artifacts/{art_id}",
            **_bridge_headers(account_id="studio_user:second"),
        ).status_code
        == 404
    )


# -- 5. Replay, idempotency, concurrency & unknown-POST reconciliation -------


@pytest.mark.django_db
def test_replay_idempotency_and_unknown_post_reconciliation(bridge_env):
    client = Client()

    # Expired timestamp rejected.
    assert (
        client.post(
            "/api/studio-render-bridge/v1/submit",
            data=json.dumps(_sample_submit_body()),
            content_type="application/json",
            **_bridge_headers(timestamp=int(time.time()) - 300, idempotency_key="idem-old-ts"),
        ).status_code
        == 401
    )

    # Reused nonce rejected with 409 replay_detected.
    fixed_nonce = "unique_nonce_0123456789abcdef"
    r1 = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(nonce=fixed_nonce, idempotency_key="idem-replay-test"),
    )
    assert r1.status_code == 201
    job_id = r1.json()["job_id"]

    r_nonce_reuse = client.get(
        f"/api/studio-render-bridge/v1/jobs/{job_id}",
        **_bridge_headers(nonce=fixed_nonce),
    )
    assert r_nonce_reuse.status_code == 409
    assert r_nonce_reuse.json()["error"]["code"] == "replay_detected"

    # Idempotent replay (fresh nonce, same Idempotency-Key + identical payload) returns 200 without re-enqueue.
    r_replay = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-replay-test"),
    )
    assert r_replay.status_code == 200
    assert r_replay["X-Idempotent-Replay"] == "true"
    assert r_replay.json()["job_id"] == job_id
    assert bridge_env.adapter.enqueue_calls == 1

    # Same Idempotency-Key with modified prompt -> 409 idempotency_conflict.
    mutated = _sample_submit_body()
    mutated["intents"][0]["prompt"] = "Tampered prompt"
    r_conflict = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(mutated),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-replay-test"),
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["error"]["code"] == "idempotency_conflict"

    # Unknown POST reconciliation via GET /jobs/by-idempotency/{key} (no resubmit!).
    bridge_env.adapter.mark_intent_state(
        project="title-e",
        episode="ep01",
        intent_id="title-e-ep01-s001",
        state="ambiguous",
        provider_ref="gj_uncertain_99",
    )
    r_lookup = client.get(
        "/api/studio-render-bridge/v1/jobs/by-idempotency/idem-replay-test?studio_project_id=title-e",
        **_bridge_headers(),
    )
    assert r_lookup.status_code == 200
    data = r_lookup.json()
    assert data["job_id"] == job_id
    assert data["status"] == "uncertain"
    assert data["reconciliation_required"] is True
    assert data["intents"][0]["reconciliation_required"] is True
    assert data["intents"][0]["provider_ref"] == "gj_uncertain_99"
    assert data["artifacts"] == []
    assert bridge_env.adapter.enqueue_calls == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_submit_deduplicates_without_double_enqueue(bridge_env):
    """Concurrent submissions with the same Idempotency-Key resolve to one durable job."""

    def do_submit():
        try:
            return Client().post(
                "/api/studio-render-bridge/v1/submit",
                data=json.dumps(_sample_submit_body()),
                content_type="application/json",
                **_bridge_headers(idempotency_key="idem-concurrent-race"),
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_submit)
        f2 = pool.submit(do_submit)
        r1, r2 = f1.result(), f2.result()

    assert {r1.status_code, r2.status_code} <= {200, 201}
    assert r1.json()["job_id"] == r2.json()["job_id"]
    assert StudioBridgeJob.objects.filter(idempotency_key="idem-concurrent-race").count() == 1


@pytest.mark.django_db
def test_finite_bounds_operator_pause_and_partial_unverified_artifact_rejected(bridge_env):
    client = Client()

    # 0 intents, >500 intents, duplicate intent_id, max_in_flight > 2, max_attempts > 4 all rejected.
    assert (
        client.post(
            "/api/studio-render-bridge/v1/submit",
            data=json.dumps(_sample_submit_body(intents=[])),
            content_type="application/json",
            **_bridge_headers(idempotency_key="idem-zero"),
        ).status_code
        == 400
    )
    too_many = [{"intent_id": f"shot-{i:04d}", "prompt": f"Prompt {i}", "aspect_ratio": "16:9"} for i in range(501)]
    assert (
        client.post(
            "/api/studio-render-bridge/v1/submit",
            data=json.dumps(_sample_submit_body(intents=too_many)),
            content_type="application/json",
            **_bridge_headers(idempotency_key="idem-501"),
        ).status_code
        == 400
    )
    dup_intents = [
        {"intent_id": "dup-01", "prompt": "A", "aspect_ratio": "16:9"},
        {"intent_id": "dup-01", "prompt": "B", "aspect_ratio": "16:9"},
    ]
    assert (
        client.post(
            "/api/studio-render-bridge/v1/submit",
            data=json.dumps(_sample_submit_body(intents=dup_intents)),
            content_type="application/json",
            **_bridge_headers(idempotency_key="idem-dup"),
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/studio-render-bridge/v1/submit",
            data=json.dumps(_sample_submit_body(max_in_flight=3)),
            content_type="application/json",
            **_bridge_headers(idempotency_key="idem-mif3"),
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/studio-render-bridge/v1/submit",
            data=json.dumps(_sample_submit_body(max_attempts=5)),
            content_type="application/json",
            **_bridge_headers(idempotency_key="idem-ma5"),
        ).status_code
        == 400
    )

    # Operator pause surfaces as status="paused" with pause_reason preserved.
    r_sub = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-pause-check"),
    )
    assert r_sub.status_code == 201
    job_id = r_sub.json()["job_id"]
    bridge_env.adapter.pause_scope(project="title-e", episode="ep01", reason="operator hold")
    r_paused = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())
    assert r_paused.status_code == 200
    assert r_paused.json()["status"] == "paused"
    assert r_paused.json()["pause_reason"] == "operator hold"

    # Done intent missing sha256 stays unverified (reconciliation_required=True, zero artifacts).
    bridge_env.adapter.mark_intent_state(
        project="title-e",
        episode="ep01",
        intent_id="title-e-ep01-s001",
        state="done",
        output="fixtures/title-e/ep01/unverified.png",
        sha256="",
    )
    r_unver = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())
    assert r_unver.status_code == 200
    assert r_unver.json()["reconciliation_required"] is True
    assert r_unver.json()["artifacts"] == []


# -- 6. Auth enqueued != approved & legitimate StorytimeBotQueueAdapter ------


def test_production_adapter_refuses_dispatch_before_calling_any_tool():
    called = []
    tool = SimpleNamespace(name="ryan_image_queue_enqueue", function=lambda *a, **k: called.append(True))
    ctx = SimpleNamespace(bot=SimpleNamespace(tool_modules=[SimpleNamespace(tools=[tool])]))
    with pytest.raises(BridgeError, match="integrated runtime policy gate") as exc:
        StorytimeBotQueueAdapter().enqueue(ctx, items_json="[]", job="job")
    assert exc.value.code == "service_actor_policy_unsupported"
    assert not called


# -- 7. Artifact integrity, traversal, symlink escape & fixture separation ---


@pytest.mark.django_db
def test_artifact_tampering_symlink_escape_and_fixture_separation(bridge_env):
    client = Client()

    # Fixture adapter refused when STORYTIME_RENDER_BRIDGE_ALLOW_FIXTURE_ADAPTER=False.
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_ALLOW_FIXTURE_ADAPTER = False
    r_forbid = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-fix-forbid"),
    )
    assert r_forbid.status_code == 403
    assert r_forbid.json()["error"]["code"] == "fixture_adapter_forbidden"

    # Re-enable fixture adapter for fixture-backed flow.
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_ALLOW_FIXTURE_ADAPTER = True
    r_sub = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-art-sec"),
    )
    assert r_sub.status_code == 201
    job_id = r_sub.json()["job_id"]
    assert r_sub.json()["is_fixture"] is True

    # Traversal output path is NEVER accepted as a verified artifact.
    bridge_env.adapter.mark_intent_state(
        project="title-e",
        episode="ep01",
        intent_id="title-e-ep01-s001",
        state="done",
        output="../etc/passwd.png",
        sha256="a" * 64,
    )
    r_trav = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())
    assert r_trav.status_code == 200
    assert r_trav.json()["artifacts"] == []
    assert r_trav.json()["reconciliation_required"] is True

    # Symlink escaping root is refused.
    outside = bridge_env.tmp_path / "outside.png"
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=(255, 0, 0)).save(buf, format="PNG")
    outside.write_bytes(buf.getvalue())
    symlink_path = bridge_env.adapter.root / "escape.png"
    symlink_path.symlink_to(outside)
    bridge_env.adapter.mark_intent_state(
        project="title-e",
        episode="ep01",
        intent_id="title-e-ep01-s001",
        state="done",
        output="escape.png",
        sha256=hashlib.sha256(buf.getvalue()).hexdigest(),
    )
    r_sym = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())
    assert r_sym.json()["artifacts"] == []
    assert r_sym.json()["reconciliation_required"] is True

    # Now complete legitimately with synthetic fixture PNG.
    relpath, sha = bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="title-e-ep01-s001"
    )
    r_ok = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())
    assert r_ok.status_code == 200
    art = r_ok.json()["artifacts"][0]
    assert art["artifact_kind"] == "synthetic_fixture"
    assert art["is_fixture"] is True
    assert art["sha256"] == sha

    r_dl = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}/artifacts/{art['artifact_id']}", **_bridge_headers())
    assert r_dl.status_code == 200
    assert r_dl["X-Artifact-Kind"] == "synthetic_fixture"
    assert r_dl["X-Bridge-Synthetic-Fixture"] == "true"

    # Tamper bytes on disk after verification -> subsequent artifact read MUST fail closed 409!
    (bridge_env.adapter.root / relpath).write_bytes(b"\x89PNG\r\n\x1a\ncorrupted-bytes")
    r_tamper = client.get(
        f"/api/studio-render-bridge/v1/jobs/{job_id}/artifacts/{art['artifact_id']}",
        **_bridge_headers(),
    )
    assert r_tamper.status_code == 409
    assert r_tamper.json()["error"]["code"] == "artifact_verification_failed"

    # Metadata tampering in DB (marking synthetic fixture as verified_render) fails closed 409!
    StudioBridgeArtifact.objects.filter(id=art["artifact_id"]).update(artifact_kind="verified_render")
    r_mismatch = client.get(
        f"/api/studio-render-bridge/v1/jobs/{job_id}/artifacts/{art['artifact_id']}",
        **_bridge_headers(),
    )
    assert r_mismatch.status_code == 409


# -- 8. REAL local TLS end-to-end test with ephemeral test certificates ------


@pytest.mark.django_db(transaction=True)
def test_real_tls_end_to_end_with_ephemeral_test_certs(bridge_env):
    """Run a real Uvicorn direct-TLS server with ephemeral test CA/certs and exercise StudioRenderBridgeClient."""
    ca_path, cert_path, key_path = _generate_ephemeral_test_pki(bridge_env.tmp_path, ca_name="Trusted Test CA")
    wrong_ca_path, _, _ = _generate_ephemeral_test_pki(bridge_env.tmp_path, ca_name="Untrusted Other CA")

    # Find an ephemeral free local port.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    bridge_env.settings.STORYTIME_RENDER_BRIDGE_ALLOWED_HOSTS = [f"127.0.0.1:{port}", "127.0.0.1"]
    cfg = build_uvicorn_tls_config(
        host="127.0.0.1",
        port=port,
        certfile=str(cert_path),
        keyfile=str(key_path),
    )
    server = uvicorn.Server(cfg)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    def _run_server():
        try:
            server.run()
        finally:
            connections.close_all()

    thread = threading.Thread(target=_run_server, daemon=True)
    thread.start()

    # Wait for TLS server startup.
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "Direct-TLS bridge Uvicorn server failed to start"

    try:
        base_url = f"https://127.0.0.1:{port}"

        # Client refuses http:// and missing CA bundle fail-closed.
        with pytest.raises(BridgeClientError) as exc_http:
            StudioRenderBridgeClient(
                base_url=f"http://127.0.0.1:{port}",
                bearer_token=TEST_TOKEN_PRIMARY,
                ca_bundle_path=ca_path,
            )
        assert exc_http.value.code == "insecure_transport_forbidden"

        with pytest.raises(BridgeClientError) as exc_ca:
            StudioRenderBridgeClient(
                base_url=base_url,
                bearer_token=TEST_TOKEN_PRIMARY,
                ca_bundle_path=bridge_env.tmp_path / "missing-ca.pem",
            )
        assert exc_ca.value.code == "ca_bundle_required"

        # Untrusted CA fails TLS verification cleanly without leaking bearer token.
        bad_client = StudioRenderBridgeClient(
            base_url=base_url,
            bearer_token=TEST_TOKEN_PRIMARY,
            ca_bundle_path=wrong_ca_path,
        )
        assert TEST_TOKEN_PRIMARY not in repr(bad_client)
        with pytest.raises(BridgeClientError) as exc_tls:
            bad_client.submit(
                studio_account_id="studio_user:lee",
                idempotency_key="idem-tls-wrong-ca",
                payload=_sample_submit_body(),
            )
        assert exc_tls.value.code == "tls_verification_failed"
        assert TEST_TOKEN_PRIMARY not in str(exc_tls.value)

        # Non-bridge paths on the dedicated TLS port return 404 (isolated surface).
        r_other = requests.get(f"{base_url}/api/healthz", verify=str(ca_path), timeout=5)
        assert r_other.status_code == 404

        # Trusted test CA completes full fixture-backed submit -> status -> artifact-read over real TLS!
        client = StudioRenderBridgeClient(
            base_url=base_url,
            bearer_token=TEST_TOKEN_PRIMARY,
            ca_bundle_path=ca_path,
        )
        submitted = client.submit(
            studio_account_id="studio_user:lee",
            idempotency_key="idem-tls-e2e-1",
            payload=_sample_submit_body(),
        )
        assert submitted["status"] == "enqueued"
        assert submitted["is_fixture"] is True
        job_id = submitted["job_id"]

        _, expected_sha = bridge_env.adapter.complete_intent_with_synthetic_png(
            project="title-e", episode="ep01", intent_id="title-e-ep01-s001"
        )
        status_data = client.get_job(
            studio_account_id="studio_user:lee",
            job_id=job_id,
            studio_project_id="title-e",
        )
        assert status_data["status"] == "completed"
        artifact_id = status_data["artifacts"][0]["artifact_id"]

        by_idem = client.get_job_by_idempotency(
            studio_account_id="studio_user:lee",
            idempotency_key="idem-tls-e2e-1",
            studio_project_id="title-e",
        )
        assert by_idem["job_id"] == job_id

        downloaded = client.read_artifact(
            studio_account_id="studio_user:lee",
            job_id=job_id,
            artifact_id=artifact_id,
            expected_sha256=expected_sha,
            studio_project_id="title-e",
        )
        assert downloaded.sha256 == expected_sha
        assert downloaded.content_type == "image/png"
        assert downloaded.artifact_kind == "synthetic_fixture"
        assert downloaded.is_fixture is True
        assert downloaded.content.startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        server.should_exit = True
        thread.join(timeout=5)


# -- 9. Dry-run operator validator tests -------------------------------------


def test_client_forbids_redirects_and_redacts_token(tmp_path, monkeypatch):
    ca_path, _, _ = _generate_ephemeral_test_pki(tmp_path, ca_name="Redirect Test CA")
    client = StudioRenderBridgeClient(
        base_url="https://127.0.0.1:8443",
        bearer_token=TEST_TOKEN_PRIMARY,
        ca_bundle_path=ca_path,
    )

    def _fake_request(*args, **kwargs):
        assert kwargs.get("allow_redirects") is False
        assert kwargs.get("verify") == str(ca_path)
        resp = requests.Response()
        resp.status_code = 302
        resp.headers["Location"] = "http://evil.example.com/steal"
        return resp

    monkeypatch.setattr(requests, "request", _fake_request)
    with pytest.raises(BridgeClientError) as exc:
        client.get_job(studio_account_id="studio_user:lee", job_id=str(uuid.uuid4()))
    assert exc.value.code == "redirect_forbidden"
    assert TEST_TOKEN_PRIMARY not in str(exc.value)


def test_dryrun_operator_validator_rejects_raw_token_on_receiver():
    ergonaut_root = Path(__file__).resolve().parents[3]
    sys.path.insert(0, str(ergonaut_root / "scripts"))
    import studio_render_bridge_dryrun as dryrun

    result = dryrun.run_self_test()
    assert result["dry_run"] is True
    assert result["live_credentials_touched"] is False
    assert result["policy"]["ok"] is True

    with pytest.raises(ValueError, match="NEVER contain raw token keys"):
        dryrun.validate_receiver_secret_structure(
            {
                "kind": "Secret",
                "metadata": {"namespace": "ergonaut", "name": "storytime-studio-render-bridge"},
                "stringData": {"token": "raw-token-forbidden-here"},
            }
        )


def test_artifact_open_rejects_symlink_swapped_after_validation(tmp_path, monkeypatch):
    from ergonaut.studio_bridge import artifacts

    root = tmp_path / "root"
    root.mkdir()
    image = root / "image.png"
    image.write_bytes(b"placeholder")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"outside")
    original_resolve = artifacts.resolve_contained_path

    def swap_after_validation(root, relpath):
        result = original_resolve(root, relpath)
        image.unlink()
        image.symlink_to(outside)
        return result

    monkeypatch.setattr(artifacts, "resolve_contained_path", swap_after_validation)
    with pytest.raises(BridgeError, match="could not be read"):
        artifacts.read_and_verify_artifact_file(root, "image.png", expected_sha256="0" * 64, content_type="image/png")


def test_canonical_studio_sha256_intent_id_validation():
    from ergonaut.api.studio_render_bridge import BridgeIntentIn
    from ergonaut.studio_bridge.service import normalize_intents

    intent_id = hashlib.sha256(b"studio canonical intent").hexdigest()
    item = BridgeIntentIn.model_validate({"intent_id": intent_id, "prompt": "coastal lighthouse"})
    assert normalize_intents([item.model_dump()], max_intents=1, max_attempts=1)[0].intent_id == intent_id
    with pytest.raises(BridgeError):
        normalize_intents([{**item.model_dump(), "intent_id": "x" * 63 + "/"}], max_intents=1, max_attempts=1)


@pytest.mark.django_db
def test_empty_script_allowlist_denies_and_oversized_body_is_bounded(bridge_env):
    policy = json.loads(bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON)
    policy["account_bindings"]["studio_user:lee"]["approved_projects"]["title-e"]["approved_script_sha256s"] = []
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(policy)
    client = Client()
    denied = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="empty-list"),
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "script_not_approved"
    oversized = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=b" " * (4 * 1024 * 1024 + 1),
        content_type="application/json",
        **_bridge_headers(idempotency_key="oversized"),
    )
    assert oversized.status_code == 413
    assert oversized.json()["error"]["code"] == "payload_too_large"


def test_queue_id_mapping_is_domain_separated_and_bounded():
    from ergonaut.studio_bridge.queue_ids import queue_intent_id

    intent_id = "a" * 64
    expected = (
        "stb_"
        + hashlib.sha256(b"studio-render-bridge/queue-intent-id/v1\0" + intent_id.encode("utf-8")).hexdigest()[:52]
    )
    assert queue_intent_id(intent_id) == expected
    assert len(expected) == 56
    assert queue_intent_id("b" * 64) != expected


def test_queue_binding_rejects_collision_and_preserves_wire_id(bridge_env, monkeypatch):
    from ergonaut.studio_bridge import service
    from ergonaut.studio_bridge.queue_ids import queue_intent_id

    client = Client()
    body = _sample_submit_body()
    original_id = "a" * 64
    body["intents"][0]["intent_id"] = original_id
    first = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body),
        content_type="application/json",
        **_bridge_headers(idempotency_key="binding-first"),
    )
    assert first.status_code == 201
    assert first.json()["intents"][0]["intent_id"] == original_id
    assert ("title-e", "ep01", queue_intent_id(original_id)) in bridge_env.adapter.rows
    monkeypatch.setattr(service, "queue_intent_id", lambda _: queue_intent_id(original_id))
    body["intents"][0]["intent_id"] = "b" * 64
    collision = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body),
        content_type="application/json",
        **_bridge_headers(idempotency_key="binding-collision"),
    )
    assert collision.status_code == 409
    assert collision.json()["error"]["code"] == "intent_conflict"
    assert bridge_env.adapter.enqueue_calls == 1


def test_tls_launcher_subprocess_rejects_plaintext_and_forwarding(tmp_path):
    ca_path, cert_path, key_path = _generate_ephemeral_test_pki(tmp_path, ca_name="Subprocess Test CA")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "DJANGO_SETTINGS_MODULE": "ergonaut.settings.test_settings",
        "TEST_USE_ENV": "1",
        "DATABASE_URL": "postgresql://test@127.0.0.1:1/test",
        "STORYTIME_RENDER_BRIDGE_ENABLED": "true",
        "STORYTIME_RENDER_BRIDGE_TLS_HOST": "127.0.0.1",
        "STORYTIME_RENDER_BRIDGE_TLS_PORT": str(port),
        "STORYTIME_RENDER_BRIDGE_TLS_CERTFILE": str(cert_path),
        "STORYTIME_RENDER_BRIDGE_TLS_KEYFILE": str(key_path),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "ergonaut.studio_bridge.launcher"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        url = f"https://127.0.0.1:{port}/api/studio-render-bridge/v1/jobs/missing"
        deadline = time.monotonic() + 20
        while True:
            try:
                response = requests.get(url, headers={"X-Forwarded-Proto": "https"}, verify=str(ca_path), timeout=2)
                break
            except (requests.exceptions.ConnectionError, requests.exceptions.ReadTimeout):
                assert proc.poll() is None, "TLS launcher exited before serving"
                assert time.monotonic() < deadline, "TLS launcher startup timed out"
                time.sleep(0.1)
        # Forwarded headers are checked only after socket TLS admission.
        assert response.status_code == 403
        with pytest.raises(requests.exceptions.RequestException):
            requests.get(url.replace("https://", "http://"), headers={"X-Forwarded-Proto": "https"}, timeout=2)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_bridge_wrapper_rejects_spoofed_https_scope():
    from ergonaut.studio_bridge.transport import DirectTLSBridgeASGI

    async def inner(scope, receive, send):
        raise AssertionError("unverified socket reached the application")

    messages = []

    async def send(message):
        messages.append(message)

    async def receive():
        return {"type": "http.request", "body": b""}

    asyncio.run(
        DirectTLSBridgeASGI(inner)(
            {"type": "http", "path": "/api/studio-render-bridge/v1/jobs/x", "scheme": "https", "headers": []},
            receive,
            send,
        )
    )
    assert messages[0]["status"] == 426
    with pytest.raises(TypeError):
        DirectTLSBridgeASGI(inner, tls_verified=True)


def test_job_reads_recheck_script_approval(bridge_env):
    client = Client()
    submitted = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="script-demotion"),
    )
    assert submitted.status_code == 201
    policy = json.loads(bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON)
    project = policy["account_bindings"]["studio_user:lee"]["approved_projects"]["title-e"]
    project["approved_script_sha256s"] = []
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(policy)
    response = client.get(
        f"/api/studio-render-bridge/v1/jobs/{submitted.json()['job_id']}",
        **_bridge_headers(),
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "script_not_approved"


def test_queue_binding_is_global_across_projects(bridge_env):
    from ergonaut.apps.bots.models import StudioBridgeQueueBinding
    from ergonaut.studio_bridge.queue_ids import queue_intent_id

    original_id = "a" * 64
    StudioBridgeQueueBinding.objects.create(
        storytime_project="other-project",
        episode="other-episode",
        queue_intent_id=queue_intent_id(original_id),
        original_intent_id=original_id,
        fingerprint="0" * 64,
    )
    body = _sample_submit_body()
    body["intents"][0]["intent_id"] = original_id
    response = Client().post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body),
        content_type="application/json",
        **_bridge_headers(idempotency_key="binding-cross-project"),
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "intent_conflict"
    assert bridge_env.adapter.enqueue_calls == 0


@pytest.mark.django_db(transaction=True)
def test_queue_binding_survives_queue_failure(bridge_env, monkeypatch):
    from ergonaut.apps.bots.models import StudioBridgeQueueBinding
    from ergonaut.studio_bridge.queue_ids import queue_intent_id

    def fail_enqueue(*args, **kwargs):
        raise BridgeError(503, "queue_unavailable", "Synthetic queue failure")

    monkeypatch.setattr(bridge_env.adapter, "enqueue", fail_enqueue)
    body = _sample_submit_body()
    body["intents"][0]["intent_id"] = "a" * 64
    response = Client().post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body),
        content_type="application/json",
        **_bridge_headers(idempotency_key="binding-failure"),
    )
    assert response.status_code == 503
    assert StudioBridgeQueueBinding.objects.filter(queue_intent_id=queue_intent_id("a" * 64)).exists()


@pytest.mark.django_db(transaction=True)
def test_unknown_post_does_not_resubmit_after_queue_write(bridge_env, monkeypatch):
    original_enqueue = bridge_env.adapter.enqueue

    def enqueue_then_lose_response(*args, **kwargs):
        original_enqueue(*args, **kwargs)
        raise BridgeError(503, "queue_unavailable", "Synthetic lost queue response")

    monkeypatch.setattr(bridge_env.adapter, "enqueue", enqueue_then_lose_response)
    client = Client()
    body = _sample_submit_body()
    response = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body),
        content_type="application/json",
        **_bridge_headers(idempotency_key="lost-post"),
    )
    assert response.status_code == 503
    lookup = client.get("/api/studio-render-bridge/v1/jobs/by-idempotency/lost-post", **_bridge_headers())
    assert lookup.status_code == 200
    assert lookup.json()["status"] == "uncertain"
    assert lookup.json()["reconciliation_required"] is True
    replay = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body),
        content_type="application/json",
        **_bridge_headers(idempotency_key="lost-post"),
    )
    assert replay.status_code == 200
    assert replay.json()["status"] == "uncertain"
    assert bridge_env.adapter.enqueue_calls == 1
    assert len(bridge_env.adapter.rows) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("lost_operation", ["authorize_free", "set_auto"])
def test_unknown_authorization_or_auto_outcome_stays_uncertain(bridge_env, monkeypatch, lost_operation):
    policy = json.loads(bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON)
    project = policy["account_bindings"]["studio_user:lee"]["approved_projects"]["title-e"]
    project["auto_authorize_free"] = True
    project["auto_drain_enabled"] = True
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(policy)
    original = getattr(bridge_env.adapter, lost_operation)

    def lose_response(*args, **kwargs):
        original(*args, **kwargs)
        raise BridgeError(503, "queue_unavailable", "Synthetic lost response")

    monkeypatch.setattr(bridge_env.adapter, lost_operation, lose_response)
    client = Client()
    body = _sample_submit_body(authorize_free=True, enable_auto_drain=True)
    response = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body),
        content_type="application/json",
        **_bridge_headers(idempotency_key="lost-" + lost_operation),
    )
    assert response.status_code == 503
    lookup = client.get(
        "/api/studio-render-bridge/v1/jobs/by-idempotency/lost-" + lost_operation,
        **_bridge_headers(),
    )
    assert lookup.status_code == 200
    assert lookup.json()["status"] == "uncertain"
    assert lookup.json()["reconciliation_required"] is True
    replay = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body),
        content_type="application/json",
        **_bridge_headers(idempotency_key="lost-" + lost_operation),
    )
    assert replay.status_code == 200
    assert replay.json()["status"] == "uncertain"
    assert bridge_env.adapter.enqueue_calls == 1
    assert bridge_env.adapter.authorize_calls == 1
    assert bridge_env.adapter.auto_calls == (1 if lost_operation == "set_auto" else 0)
