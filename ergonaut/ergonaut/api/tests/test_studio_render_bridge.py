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
import selectors
import socket
import subprocess
import sys
import tempfile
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
from ergonaut.api.tests import studio_bridge_support as support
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


def _key_ids() -> list[str]:
    return [
        f"storytime-studio:{compute_token_sha256(TEST_TOKEN_PRIMARY)[:12]}",
        f"storytime-studio:{compute_token_sha256(TEST_TOKEN_NEXT)[:12]}",
    ]


def _load_real_bot(tmp_path: Path, lee, client, **yaml_kw):
    bot_name = yaml_kw.get("bot_name", "storytime")
    folder = tmp_path / "bots" / uuid.uuid4().hex / bot_name
    folder.mkdir(parents=True)
    yaml_kw.setdefault("key_ids", _key_ids())
    support.write_bot(
        folder,
        support.bot_yaml(lee_id=LEE_TELEGRAM_ID, lee_username=lee.username, studio_project_id="title-e", **yaml_kw),
    )
    bot = support.load_bot(folder, client)
    bot.plugin("telegram").api = support.FakeTelegramApi()
    return bot


@pytest.fixture
def bridge_env(db, settings, tmp_path, monkeypatch):
    """Isolated receiver with a real bot: PR #453 telegram policy, PR #457 intake, fixture queue.

    Only the provider (plan-following fake client), the reviewer model and the
    Telegram API are fakes. Service turns are run by ``env.drain()``, the same
    function the Celery task runs.
    """
    from django_ergo.bots import policy_review, service_intake
    from django_ergo.bots.registry import BotRegistry

    from ergonaut.studio_bridge import intake as bridge_intake

    lee = UserFactory(username="leeward@boundcorp.net", email="leeward@boundcorp.net", telegram_id=LEE_TELEGRAM_ID)
    session = ConversationSession.objects.create(
        bot_name="storytime",
        user=lee,
    )
    client = support.PlanFollowingClient()
    bot = _load_real_bot(tmp_path, lee, client)
    registry = BotRegistry()
    registry.add(bot)
    prev_registry = webhooks.get_registry()
    webhooks.set_registry(registry)

    reviewer = support.FakeReviewerEngine()
    monkeypatch.setattr(policy_review, "reviewer_engine", lambda *_a: (reviewer, "claude/test-small"))
    # Provider fake: the fake engine's route counts as a free subscription route.
    monkeypatch.setattr(service_intake, "service_spend_problem", lambda *_a: "")
    dispatched: list[str] = []
    settings.DJANGO_ERGO = {**getattr(settings, "DJANGO_ERGO", {}), "SERVICE_REQUEST_RUNNER": dispatched.append}
    bridge_intake._reset_for_tests()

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

    def drain() -> list[str]:
        """Run every admitted service request (what the Celery runner does)."""
        from django_ergo.conversation.models import ExternalServiceRequest

        from ergonaut.apps.bots.tasks import _run_service_request_now

        ran = []
        for pk in (
            ExternalServiceRequest.objects.filter(status="admitted")
            .order_by("received_at")
            .values_list("pk", flat=True)
        ):
            ran.append(_run_service_request_now(str(pk)))
        return ran

    def reload_bot(**yaml_kw):
        """The same bot after a bot.yaml change (role, issuer, credential, policy)."""
        new = _load_real_bot(tmp_path, lee, client, **yaml_kw)
        fresh = BotRegistry()
        fresh.add(new)
        webhooks.set_registry(fresh)
        env.registry = fresh
        env.bot = new
        return new

    from ergonaut.studio_bridge import service as bridge_service

    real_admit_job = bridge_service.admit_job

    def admit_and_maybe_run(job, **kw):
        # Like eager Celery: the admitted turn runs right away unless a test opts out.
        out = real_admit_job(job, **kw)
        if env.auto_drain:
            drain()
        return out

    monkeypatch.setattr(bridge_service, "admit_job", admit_and_maybe_run)

    adapter = FixtureRenderQueueAdapter(tmp_path / "fixture-artifacts")
    tools_module = bot.tool_modules[0].module if bot.tool_modules else None
    media_module = bot.tool_modules[1].module if len(bot.tool_modules) > 1 else None
    env = SimpleNamespace()
    try:
        with override_queue_adapter(adapter):
            env.__dict__.update(
                auto_drain=True,
                lee=lee,
                session=session,
                bot=bot,
                registry=registry,
                client=client,
                reviewer=reviewer,
                dispatched=dispatched,
                drain=drain,
                reload_bot=reload_bot,
                seen=getattr(tools_module, "SEEN", None),
                media_seen=getattr(media_module, "SEEN", None),
                adapter=adapter,
                settings=settings,
                policy=policy,
                tmp_path=tmp_path,
            )
            yield env
    finally:
        webhooks.set_registry(prev_registry)
        bridge_intake._reset_for_tests()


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
        ("session_id", "19aba4de-3360-467e-9e4f-b439e12783e7"),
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
    webhooks.set_registry(bridge_env.registry)
    r_sub = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(_sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(idempotency_key="idem-live-recheck"),
    )
    assert r_sub.status_code == 201
    job_id = r_sub.json()["job_id"]

    # Complete artifact while role is valid so artifact exists.
    bridge_env.drain()
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="title-e-ep01-s001"
    )
    r_stat = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())
    assert r_stat.status_code == 200
    artifact_id = r_stat.json()["artifacts"][0]["artifact_id"]

    # Dynamically demote Lee's live role from super_admin -> writer.
    bridge_env.reload_bot(lee_role="writer")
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
    stale_bot = bridge_env.reload_bot()
    bot_root = Path(stale_bot.definition.root_dir)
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
    bridge_env.drain()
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
    bridge_env.drain()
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
    bridge_env.drain()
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
    bridge_env.drain()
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
    bridge_env.drain()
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


@pytest.fixture
def _stop_asgi_runtime_report():
    """Loading ergonaut.asgi starts the process-wide web runtime reporter; stop it after."""
    from ergonaut import runtime_report

    yield
    runtime_report.stop()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("_stop_asgi_runtime_report")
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
        assert _intake_rows().count() == 0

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
        [tls_intake_row] = _intake_rows()
        assert tls_intake_row.transport == "direct_tls"
        assert tls_intake_row.request_id == f"studio-render-bridge:{job_id}"
        assert tls_intake_row.status == "completed"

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
    # Admission succeeds; the queue failure happens inside the service turn.
    assert response.status_code == 201
    assert StudioBridgeQueueBinding.objects.filter(queue_intent_id=queue_intent_id("a" * 64)).exists()
    # The turn ended without any bound intent reaching the queue: uncertain, never "enqueued".
    assert response.json()["status"] == "uncertain"
    assert response.json()["reconciliation_required"] is True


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
    assert response.status_code == 201
    # The tool's response was lost but the status comes from the queue rows themselves.
    lookup = client.get("/api/studio-render-bridge/v1/jobs/by-idempotency/lost-post", **_bridge_headers())
    assert lookup.status_code == 200
    assert lookup.json()["status"] == "enqueued"
    assert lookup.json()["intents"][0]["state"] == "queued"
    replay = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body),
        content_type="application/json",
        **_bridge_headers(idempotency_key="lost-post"),
    )
    assert replay.status_code == 200
    assert replay.json()["status"] == "enqueued"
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
    assert response.status_code == 201
    lookup = client.get(
        "/api/studio-render-bridge/v1/jobs/by-idempotency/lost-" + lost_operation,
        **_bridge_headers(),
    )
    assert lookup.status_code == 200
    # Free authorization and auto-drain are read back from the queue, not the lost response.
    assert lookup.json()["authorized_free"] is True
    assert lookup.json()["auto_drain_enabled"] is True
    assert lookup.json()["status"] == "authorized_free"
    replay = client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body),
        content_type="application/json",
        **_bridge_headers(idempotency_key="lost-" + lost_operation),
    )
    assert replay.status_code == 200
    assert replay.json()["status"] == "authorized_free"
    assert bridge_env.adapter.enqueue_calls == 1
    assert bridge_env.adapter.authorize_calls == 1
    assert bridge_env.adapter.auto_calls == 1


# -- PR #457 intake integration: real service turn, reviewer, audit, queue -----


def _submit(client: Client, body: dict | None = None, **hdr_kw):
    return client.post(
        "/api/studio-render-bridge/v1/submit",
        data=json.dumps(body or _sample_submit_body()),
        content_type="application/json",
        **_bridge_headers(**hdr_kw),
    )


def _capture_sql_writes(fn):
    """Run ``fn()`` under a Django DB execute_wrapper and return (result, write_sqls)."""
    from django.db import connection

    writes: list[str] = []

    def _wrapper(execute, sql, params, many, context):
        head = (sql or "").lstrip().split(None, 1)[0].upper() if sql else ""
        if head in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(_wrapper):
        result = fn()
    return result, writes


@pytest.mark.django_db
def test_intake_admission_runs_real_reviewed_service_turn_into_queue(bridge_env, django_capture_on_commit_callbacks):
    from django_ergo.conversation.models import ExternalServiceRequest, StructuredCall

    bridge_env.auto_drain = False
    client = Client()
    with django_capture_on_commit_callbacks(execute=True):
        resp = _submit(client, idempotency_key="intake-e2e-1")
    assert resp.status_code == 201, resp.content
    job = resp.json()
    assert job["status"] == "admitted"
    assert bridge_env.adapter.enqueue_calls == 0  # the receiver never writes the queue

    row = ExternalServiceRequest.objects.get(request_id=f"studio-render-bridge:{job['job_id']}")
    assert row.issuer_id == "storytime-studio"
    assert row.transport == "direct_tls"
    assert row.project_id == "title-e"
    assert int(row.human_platform_id) == LEE_TELEGRAM_ID
    assert bridge_env.dispatched == [str(row.pk)]

    assert bridge_env.drain() == ["completed"]
    assert bridge_env.adapter.enqueue_calls == 1
    [seen] = bridge_env.seen
    assert seen["tool"] == "ryan_image_queue_enqueue"
    assert seen["kind"] == "service" and seen["basis"] == "service"
    assert seen["is_super_admin"] is False and seen["restricted"] is True
    assert seen["owner_turn"] is False and seen["telegram_actor"] is None
    assert seen["session_id"] == str(row.session_id) != str(bridge_env.session.id)

    call = StructuredCall.objects.filter(session_id=row.session_id).order_by("-created_at").first()
    reviews = call.metadata.get("policy_reviews") or []
    assert [r.get("tool") or r.get("tool_name") for r in reviews][:1] == ["ryan_image_queue_enqueue"]
    assert bridge_env.reviewer.calls

    status = client.get(f"/api/studio-render-bridge/v1/jobs/{job['job_id']}", **_bridge_headers())
    assert status.status_code == 200, status.content
    data = status.json()
    assert data["status"] == "enqueued"
    assert data["intents"][0]["state"] == "queued"


def _intake_rows():
    from django_ergo.conversation.models import ExternalServiceRequest

    return ExternalServiceRequest.objects.filter(issuer_id="storytime-studio")


@pytest.mark.django_db
def test_crash_before_admission_replay_admits_exact_bytes_once(bridge_env, monkeypatch):
    """Job committed, process died before admission: the same-key replay admits once."""
    from ergonaut.studio_bridge import intake as bridge_intake

    real_admit = bridge_intake.admit

    def crash(*_a, **_kw):
        raise RuntimeError("worker killed before admission")

    monkeypatch.setattr(bridge_intake, "admit", crash)
    client = Client()
    with pytest.raises(RuntimeError):
        _submit(client, idempotency_key="crash-before-admit")
    job = StudioBridgeJob.objects.get(idempotency_key="crash-before-admit")
    assert job.intake_status == "" and job.last_error_code == "admission_pending"
    assert not _intake_rows().exists()
    lookup = client.get("/api/studio-render-bridge/v1/jobs/by-idempotency/crash-before-admit", **_bridge_headers())
    assert lookup.json()["status"] == "uncertain"

    monkeypatch.setattr(bridge_intake, "admit", real_admit)
    replay = _submit(client, idempotency_key="crash-before-admit")
    assert replay.status_code == 200 and replay["X-Idempotent-Replay"] == "true"
    assert replay.json()["status"] == "enqueued"
    [row] = _intake_rows()
    assert row.body_sha256 and row.request_id == f"studio-render-bridge:{job.id}"
    assert bridge_env.adapter.enqueue_calls == 1

    # A further replay starts nothing new.
    again = _submit(client, idempotency_key="crash-before-admit")
    assert again.status_code == 200
    assert _intake_rows().count() == 1 and bridge_env.adapter.enqueue_calls == 1


@pytest.mark.django_db
def test_lost_admission_response_replay_is_intake_duplicate(bridge_env, monkeypatch):
    """Intake admitted and ran the turn but the receiver lost the answer: no second turn."""
    from ergonaut.studio_bridge import intake as bridge_intake

    real_admit = bridge_intake.admit

    def admit_then_lose(*a, **kw):
        real_admit(*a, **kw)
        bridge_env.drain()
        raise ConnectionError("response lost")

    monkeypatch.setattr(bridge_intake, "admit", admit_then_lose)
    client = Client()
    with pytest.raises(ConnectionError):
        _submit(client, idempotency_key="lost-admission")
    assert _intake_rows().count() == 1
    assert bridge_env.adapter.enqueue_calls == 1

    monkeypatch.setattr(bridge_intake, "admit", real_admit)
    replay = _submit(client, idempotency_key="lost-admission")
    assert replay.status_code == 200
    assert replay.json()["status"] == "enqueued"
    assert _intake_rows().count() == 1
    assert bridge_env.adapter.enqueue_calls == 1
    job = StudioBridgeJob.objects.get(idempotency_key="lost-admission")
    assert job.intake_status == "completed"


@pytest.mark.django_db
def test_crash_after_admit_recovers_via_beat_and_replay_without_duplicate_turns_or_notices(bridge_env, monkeypatch):
    """Crash after admission (before recording intake_status on StudioBridgeJob) recovers
    cleanly via both beat sweep and replay, with exactly 1 turn and 1 bound-room notice."""
    from django_ergo.conversation.models import NoticeDeliveryReceipt

    from ergonaut.apps.bots import tasks
    from ergonaut.studio_bridge import intake as bridge_intake

    bot = bridge_env.reload_bot(outbox_room=True)
    bridge_env.auto_drain = False
    real_admit = bridge_intake.admit

    def admit_then_crash(*a, **kw):
        res = real_admit(*a, **kw)
        assert res.status == 201
        raise RuntimeError("receiver crashed after admit_service_request committed")

    monkeypatch.setattr(bridge_intake, "admit", admit_then_crash)
    client = Client()
    with pytest.raises(RuntimeError):
        _submit(client, idempotency_key="crash-after-admit-beat")

    job = StudioBridgeJob.objects.get(idempotency_key="crash-after-admit-beat")
    assert job.status == StudioBridgeJob.Status.UNCERTAIN
    assert job.intake_status == ""
    assert job.last_error_code == "admission_pending"
    assert _intake_rows().count() == 1

    # Turn runs asynchronously on the worker and posts its bound-room outbox notice once.
    monkeypatch.setattr(bridge_intake, "admit", real_admit)
    assert bridge_env.drain() == ["completed"]
    assert bridge_env.adapter.enqueue_calls == 1
    sent_after_turn = bot.plugin("telegram").api.sent()
    assert len(sent_after_turn) == 1
    assert sent_after_turn[0]["chat_id"] == -100222

    # Simulate job still stuck UNCERTAIN/admission_pending before beat sweep runs.
    StudioBridgeJob.objects.filter(pk=job.pk).update(
        status=StudioBridgeJob.Status.UNCERTAIN,
        intake_status="",
        last_error_code="admission_pending",
    )
    tasks.sweep_service_requests()
    job.refresh_from_db()
    assert job.status == StudioBridgeJob.Status.ENQUEUED
    assert job.intake_status == "completed"
    assert job.last_error_code == ""
    assert len(bot.plugin("telegram").api.sent()) == 1

    # Same-key replay returns 200 duplicate without starting a second turn or notice.
    replay = _submit(client, idempotency_key="crash-after-admit-beat")
    assert replay.status_code == 200 and replay["X-Idempotent-Replay"] == "true"
    assert replay.json()["status"] == "enqueued"
    assert _intake_rows().count() == 1
    assert bridge_env.adapter.enqueue_calls == 1
    assert len(bot.plugin("telegram").api.sent()) == 1
    assert NoticeDeliveryReceipt.objects.filter(bot_name="storytime", kind="service_primary").count() == 1


@pytest.mark.django_db
def test_stored_intake_body_tamper_is_refused_with_zero_writes(bridge_env):
    bridge_env.auto_drain = False
    client = Client()
    _submit(client, idempotency_key="tamper")
    job = StudioBridgeJob.objects.get(idempotency_key="tamper")
    StudioBridgeJob.objects.filter(pk=job.pk).update(
        intake_status="", intake_body=job.intake_body.replace("ep01", "ep02")
    )

    replay, writes = _capture_sql_writes(lambda: _submit(client, idempotency_key="tamper"))
    assert replay.status_code == 409
    assert replay.json()["error"]["code"] == "intake_body_mismatch"
    # Replay check inserts only the replay nonce row; StudioBridgeJob and ExternalServiceRequest must not be mutated.
    assert not any("studiobridgejob" in w.lower() or "externalservicerequest" in w.lower() for w in writes)
    assert _intake_rows().count() == 1
    assert bridge_env.bot.plugin("telegram").api.sent() == []


@pytest.mark.django_db
def test_forged_job_rows_and_tampered_intake_rows_fail_closed_zero_writes_zero_sends(bridge_env):
    """Forged StudioBridgeJob rows and tampered ExternalServiceRequest rows must fail closed
    with ZERO DB writes to job/intake tables and ZERO Telegram/queue side effects across
    API reads, artifact reads, replays, runner, and beat recovery."""
    from django_ergo.conversation.models import ExternalServiceRequest

    from ergonaut.apps.bots import tasks
    from ergonaut.studio_bridge import recovery
    from ergonaut.studio_bridge import service as bridge_service

    client = Client()
    resp = _submit(client, idempotency_key="valid-base-job")
    assert resp.status_code == 201
    job_id = resp.json()["job_id"]
    bridge_env.drain()
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="title-e-ep01-s001"
    )
    r_stat = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())
    assert r_stat.status_code == 200
    artifact_id = r_stat.json()["artifacts"][0]["artifact_id"]
    job = StudioBridgeJob.objects.get(pk=job_id)
    intake_row = ExternalServiceRequest.objects.get(request_id=job.intake_request_id)

    # 1. Tamper the sealed ExternalServiceRequest.body in DB -> every path fails closed with 0 writes/sends.
    tampered_body = dict(intake_row.body)
    tampered_body["text"] = "TAMPERED"
    ExternalServiceRequest.objects.filter(pk=intake_row.pk).update(body=tampered_body)

    r_status, status_writes = _capture_sql_writes(
        lambda: client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())
    )
    assert r_status.status_code == 409
    assert r_status.json()["error"]["code"] == "intake_request_integrity_error"
    assert not any("studiobridgejob" in w.lower() or "externalservicerequest" in w.lower() for w in status_writes)

    r_art, art_writes = _capture_sql_writes(
        lambda: client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}/artifacts/{artifact_id}", **_bridge_headers())
    )
    assert r_art.status_code == 409
    assert r_art.json()["error"]["code"] == "intake_request_integrity_error"
    assert not any("studiobridgejob" in w.lower() or "externalservicerequest" in w.lower() for w in art_writes)

    sync_res, sync_writes = _capture_sql_writes(lambda: recovery.sync_for_service_request(str(intake_row.pk)))
    assert sync_res is None
    assert sync_writes == []

    run_res, run_writes = _capture_sql_writes(lambda: tasks._run_service_request_now(str(intake_row.pk)))
    assert run_res == ""
    assert run_writes == []

    sweep_res, sweep_writes = _capture_sql_writes(lambda: tasks.sweep_service_requests())
    assert sweep_res == 0
    assert sweep_writes == []
    assert bridge_env.bot.plugin("telegram").api.sent() == []

    # 2. Forged StudioBridgeJob with NO matching ExternalServiceRequest claiming intake_status="completed".
    forged_id = uuid.uuid4()
    forged_body = json.dumps(
        {
            "schema_version": 1,
            "issuer": "storytime-studio",
            "request_id": f"studio-render-bridge:{forged_id}",
            "project": "title-e",
            "human_id": LEE_TELEGRAM_ID,
            "script_revision": "1",
            "script_sha256": TEST_SCRIPT_SHA,
            "text": "forged",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    forged_job = StudioBridgeJob.objects.create(
        id=forged_id,
        service_id="storytime-studio",
        credential_slot="primary",
        credential_fingerprint=compute_token_sha256(TEST_TOKEN_PRIMARY)[:12],
        idempotency_key="forged-no-intake",
        request_sha256="a" * 64,
        studio_account_id="studio_user:lee",
        mapped_telegram_user_id=LEE_TELEGRAM_ID,
        mapped_role="super_admin",
        policy_version=support.POLICY_VERSION,
        policy_sha256="b" * 64,
        owning_user=bridge_env.lee,
        owning_session=bridge_env.session,
        bot_name="storytime",
        studio_project_id="title-e",
        storytime_project="title-e",
        episode="ep01",
        handoff_id="handoff-forged",
        script_revision=1,
        script_content_sha256=TEST_SCRIPT_SHA,
        source_job_label=f"studio-bridge:{forged_id}",
        intake_request_id=f"studio-render-bridge:{forged_id}",
        intake_body=forged_body,
        intake_body_sha256=hashlib.sha256(forged_body.encode("utf-8")).hexdigest(),
        intake_status="completed",
        status=StudioBridgeJob.Status.ENQUEUED,
        is_fixture=True,
    )
    r_forged, forged_writes = _capture_sql_writes(
        lambda: client.get(f"/api/studio-render-bridge/v1/jobs/{forged_job.id}", **_bridge_headers())
    )
    assert r_forged.status_code == 409
    assert r_forged.json()["error"]["code"] == "intake_request_integrity_error"
    assert not any("studiobridgejob" in w.lower() or "externalservicerequest" in w.lower() for w in forged_writes)

    forged_sync, forged_sync_writes = _capture_sql_writes(lambda: recovery.sync_job(forged_job))
    assert forged_sync is None
    assert forged_sync_writes == []

    # 3. Forged job pointing intake_request_id at ANOTHER job's request id -> 409 intake_body_mismatch, 0 writes.
    StudioBridgeJob.objects.filter(pk=forged_job.pk).update(intake_request_id=job.intake_request_id)
    forged_job.refresh_from_db()
    with pytest.raises(BridgeError) as exc:
        bridge_service.sync_job_from_queue(job=forged_job, bot=bridge_env.bot, adapter=bridge_env.adapter)
    assert exc.value.code == "intake_body_mismatch"
    assert bridge_env.bot.plugin("telegram").api.sent() == []


@pytest.mark.django_db
def test_issuer_revoked_before_turn_refuses_and_writes_nothing(bridge_env):
    bridge_env.auto_drain = False
    client = Client()
    resp = _submit(client, idempotency_key="revoke-issuer")
    assert resp.status_code == 201
    bridge_env.reload_bot(with_issuer=False)
    assert bridge_env.drain() == ["refused"]
    assert bridge_env.adapter.enqueue_calls == 0
    job = StudioBridgeJob.objects.get(idempotency_key="revoke-issuer")
    from ergonaut.studio_bridge import recovery

    assert recovery.sync_job(job).status == "refused"
    # Studio's own status read is refused too: the intake re-checks the issuer credential.
    status = client.get(f"/api/studio-render-bridge/v1/jobs/{job.id}", **_bridge_headers())
    assert status.status_code == 404
    assert status.json()["error"]["code"] == "intake_unknown_issuer"


@pytest.mark.django_db
def test_human_role_change_before_turn_refuses(bridge_env):
    bridge_env.auto_drain = False
    client = Client()
    assert _submit(client, idempotency_key="revoke-role").status_code == 201
    bridge_env.reload_bot(lee_role="writer")
    assert bridge_env.drain() == ["refused"]
    assert bridge_env.adapter.enqueue_calls == 0
    status = client.get("/api/studio-render-bridge/v1/jobs/by-idempotency/revoke-role", **_bridge_headers())
    assert status.status_code == 403
    assert status.json()["error"]["code"] == "actor_role_denied"


@pytest.mark.django_db
def test_credential_rotation_revokes_old_key_reference_for_status_submit_and_artifacts(bridge_env):
    client = Client()
    resp = _submit(client, idempotency_key="rotate")
    assert resp.status_code == 201
    job_id = resp.json()["job_id"]
    bridge_env.drain()
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="title-e-ep01-s001"
    )
    r_stat = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())
    assert r_stat.status_code == 200
    artifact_id = r_stat.json()["artifacts"][0]["artifact_id"]

    # bot.yaml drops the primary verifier's key id; only the next slot stays.
    bridge_env.reload_bot(key_ids=[f"storytime-studio:{compute_token_sha256(TEST_TOKEN_NEXT)[:12]}"])

    # Status read, artifact read, and new submit with the revoked key reference all fail closed.
    status = client.get("/api/studio-render-bridge/v1/jobs/by-idempotency/rotate", **_bridge_headers())
    assert status.status_code == 403
    assert status.json()["error"]["code"] == "intake_issuer_credential_mismatch"

    art = client.get(f"/api/studio-render-bridge/v1/jobs/{job_id}/artifacts/{artifact_id}", **_bridge_headers())
    assert art.status_code == 403
    assert art.json()["error"]["code"] == "intake_issuer_credential_mismatch"

    refused = _submit(client, idempotency_key="rotate-2")
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "intake_issuer_credential_mismatch"


@pytest.mark.django_db
def test_reviewer_escalation_parks_turn_and_beat_refuses_if_revoked_while_parked(bridge_env):
    from datetime import timedelta

    from django.utils import timezone
    from django_ergo.conversation.models import StructuredCall

    from ergonaut.apps.bots import tasks

    bot = bridge_env.reload_bot(outbox_room=True)
    bridge_env.reviewer.decision = "escalate"
    client = Client()
    resp = _submit(client, idempotency_key="escalate")
    assert resp.status_code == 201
    assert resp.json()["status"] == "awaiting_approval"
    assert bridge_env.adapter.enqueue_calls == 0
    # The approval goes to the super_admin route, never to Studio.
    assert resp.json()["intents"][0]["state"] == "unknown"

    # Now demote Lee while the call sits parked -> beat sweep fails the parked call and refuses the job.
    [row] = _intake_rows()
    type(row).objects.filter(pk=row.pk).update(updated_at=timezone.now() - timedelta(minutes=10))
    bot = bridge_env.reload_bot(lee_role="writer", outbox_room=True)
    tasks.sweep_service_requests()
    row.refresh_from_db()
    assert row.status == "refused"
    call = StructuredCall.objects.get(pk=row.call_id)
    assert call.status == "failed"
    assert call.error_category == "policy_refused"
    job = StudioBridgeJob.objects.get(idempotency_key="escalate")
    assert job.status == StudioBridgeJob.Status.REFUSED
    assert len(bot.plugin("telegram").api.sent()) == 1


@pytest.mark.django_db
def test_only_bound_return_room_receives_result(bridge_env):
    bot = bridge_env.reload_bot(outbox_room=True)
    client = Client()
    assert _submit(client, idempotency_key="room").status_code == 201
    sent = bot.plugin("telegram").api.sent()
    assert sent and {m["chat_id"] for m in sent} == {-100222}


@pytest.mark.django_db
def test_no_return_room_posts_nothing_to_telegram(bridge_env):
    client = Client()
    assert _submit(client, idempotency_key="no-room").status_code == 201
    assert bridge_env.bot.plugin("telegram").api.sent() == []


@pytest.mark.django_db
def test_celery_retry_on_admission_drain_and_single_claim_execution(bridge_env, monkeypatch):
    """Non-eager Celery task retries when admission drain is active without claiming the request;
    once drain clears, the request executes once and duplicate deliveries are no-ops."""
    from contextlib import contextmanager

    from celery.exceptions import Retry
    from django_ergo.bots import admission_drain

    from ergonaut.apps.bots import tasks

    bridge_env.auto_drain = False
    client = Client()
    _submit(client, idempotency_key="celery-retry-1")
    [row] = _intake_rows()

    @contextmanager
    def _draining(*_a, **_kw):
        yield False

    monkeypatch.setattr(admission_drain, "execution", _draining)

    # Beat sweep also respects admission drain and dispatches nothing.
    bridge_env.dispatched.clear()
    assert tasks.sweep_service_requests() == 0
    assert bridge_env.dispatched == []

    # Non-eager Celery delivery retries with countdown=5 and leaves row admitted.
    retry_calls: list[dict] = []

    def _capture_retry(*_a, **kw):
        retry_calls.append(kw)
        raise Retry(when=kw.get("countdown"))

    monkeypatch.setattr(tasks.run_service_request, "retry", _capture_retry)
    tasks.run_service_request.push_request(id="celery-retry-task-1", is_eager=False, retries=0)
    try:
        with pytest.raises(Retry) as exc:
            tasks.run_service_request.run(str(row.pk))
        assert exc.value.when == 5
        assert retry_calls == [{"countdown": 5}]
    finally:
        tasks.run_service_request.pop_request()

    row.refresh_from_db()
    assert row.status == "admitted"
    assert bridge_env.adapter.enqueue_calls == 0

    # Once drain ends, the retry claims and runs the turn exactly once.
    @contextmanager
    def _open(*_a, **_kw):
        yield True

    monkeypatch.setattr(admission_drain, "execution", _open)
    assert tasks.run_service_request.apply(args=(str(row.pk),)).get() == "completed"
    assert tasks.run_service_request.apply(args=(str(row.pk),)).get() == ""
    assert bridge_env.adapter.enqueue_calls == 1


@pytest.mark.django_db
def test_runner_claims_once_and_sweep_never_reruns_started_turn(bridge_env):
    from datetime import timedelta

    from django.utils import timezone
    from django_ergo.bots import service_intake

    from ergonaut.apps.bots import tasks
    from ergonaut.studio_bridge import recovery

    bridge_env.auto_drain = False
    client = Client()
    _submit(client, idempotency_key="runner-1")
    [row] = _intake_rows()

    # A lost task: the beat sweep re-dispatches an admitted request nobody ran.
    type(row).objects.filter(pk=row.pk).update(updated_at=timezone.now() - timedelta(minutes=10))
    bridge_env.dispatched.clear()
    tasks.sweep_service_requests()
    assert bridge_env.dispatched == [str(row.pk)]

    # The Celery task runs it once; a duplicate delivery claims nothing.
    assert tasks.run_service_request.apply(args=(str(row.pk),)).get() == "completed"
    assert tasks.run_service_request.apply(args=(str(row.pk),)).get() == ""
    assert bridge_env.adapter.enqueue_calls == 1
    job = StudioBridgeJob.objects.get(idempotency_key="runner-1")
    assert job.status == "enqueued" and job.intake_status == "completed"

    # A worker killed mid-turn: running with no call is never re-run by the sweep.
    _submit(client, idempotency_key="runner-2")
    job2 = StudioBridgeJob.objects.get(idempotency_key="runner-2")
    row2 = _intake_rows().get(request_id__endswith=str(job2.id))
    type(row2).objects.filter(pk=row2.pk).update(status="running", updated_at=timezone.now() - timedelta(minutes=10))
    bridge_env.dispatched.clear()
    tasks.sweep_service_requests()
    assert bridge_env.dispatched == []
    assert service_intake.run_service_request(str(row2.pk)) == ""
    assert bridge_env.adapter.enqueue_calls == 1
    # Nothing changed since sweep_service_requests already synced job2: no-op sweep writes nothing.
    noop_synced, noop_writes = _capture_sql_writes(lambda: recovery.sweep_bridge_jobs())
    assert noop_synced == 0
    assert noop_writes == []
    # Completing job's artifact causes sweep_bridge_jobs to transition it (within SWEEP_MAX_AGE).
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="title-e-ep01-s001"
    )
    assert recovery.sweep_bridge_jobs() == 1
    job.refresh_from_db()
    assert job.status == StudioBridgeJob.Status.COMPLETED

    # Unknown/open outcomes older than SWEEP_MAX_AGE are bounded and excluded from endless sweeps.
    StudioBridgeJob.objects.filter(pk=job2.pk).update(
        status=StudioBridgeJob.Status.UNCERTAIN,
        created_at=timezone.now() - recovery.SWEEP_MAX_AGE - timedelta(days=1),
    )
    assert recovery.sweep_bridge_jobs() == 0


@pytest.mark.django_db
def test_outbox_recovery_updates_studio_status_without_a_studio_read(bridge_env):
    from ergonaut.apps.bots import tasks

    bridge_env.auto_drain = False
    _submit(Client(), idempotency_key="recovery")
    job = StudioBridgeJob.objects.get(idempotency_key="recovery")
    assert job.status == "admitted"
    [row] = _intake_rows()
    tasks._run_service_request_now(str(row.pk))
    job.refresh_from_db()
    assert job.status == "enqueued" and job.intake_status == "completed"
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="title-e-ep01-s001"
    )
    tasks.sweep_service_requests()
    job.refresh_from_db()
    assert job.status == "completed"
    assert job.artifacts.count() == 1


@pytest.mark.django_db
def test_cross_bot_scope_isolation_enforced(bridge_env):
    """Jobs and sealed ExternalServiceRequest rows are strictly bot-scoped: another bot
    cannot read, replay, sync, or tamper across bot boundaries."""
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.conversation.models import ExternalServiceRequest

    from ergonaut.studio_bridge import recovery
    from ergonaut.studio_bridge import service as bridge_service

    other_session = ConversationSession.objects.create(bot_name="otherbot", user=bridge_env.lee)
    other_bot = _load_real_bot(bridge_env.tmp_path, bridge_env.lee, bridge_env.client, bot_name="otherbot")
    reg = BotRegistry()
    reg.add(bridge_env.bot)
    reg.add(other_bot)
    webhooks.set_registry(reg)
    bridge_env.registry = reg

    client = Client()
    resp = _submit(client, idempotency_key="cross-bot-1")
    assert resp.status_code == 201
    job = StudioBridgeJob.objects.get(pk=resp.json()["job_id"])
    intake_row = ExternalServiceRequest.objects.get(request_id=job.intake_request_id)

    # 1. Passing other_bot to sync_job_from_queue for storytime's job fails closed with 0 writes.
    with pytest.raises(BridgeError) as exc:
        _capture_sql_writes(
            lambda: bridge_service.sync_job_from_queue(job=job, bot=other_bot, adapter=bridge_env.adapter)
        )
    assert exc.value.code == "bot_scope_mismatch"

    # 2. Moving the bridge policy to otherbot cannot read storytime's job or replay its idempotency key.
    other_policy = _make_policy(owning_session_id=str(other_session.id), lee_username=bridge_env.lee.username)
    other_policy["bot_name"] = "otherbot"
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(other_policy)

    r_status = client.get(f"/api/studio-render-bridge/v1/jobs/{job.id}", **_bridge_headers())
    assert r_status.status_code == 404
    r_idem = client.get("/api/studio-render-bridge/v1/jobs/by-idempotency/cross-bot-1", **_bridge_headers())
    assert r_idem.status_code == 404
    r_replay = _submit(client, idempotency_key="cross-bot-1")
    assert r_replay.status_code == 409
    assert r_replay.json()["error"]["code"] == "idempotency_conflict"

    # 3. Restore policy to storytime, then move intake_row's ConversationSession to otherbot -> fails closed 0 writes!
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(bridge_env.policy)
    ConversationSession.objects.filter(pk=intake_row.session_id).update(bot_name="otherbot")
    r_tampered, writes = _capture_sql_writes(
        lambda: client.get(f"/api/studio-render-bridge/v1/jobs/{job.id}", **_bridge_headers())
    )
    assert r_tampered.status_code == 409
    assert r_tampered.json()["error"]["code"] == "intake_request_integrity_error"
    assert not any("studiobridgejob" in w.lower() or "externalservicerequest" in w.lower() for w in writes)
    sync_res, sync_writes = _capture_sql_writes(lambda: recovery.sync_job(job, registry=reg))
    assert sync_res is None
    assert sync_writes == []


def test_runner_and_beat_are_wired_and_production_dispatch_closed_by_default():
    from django.conf import settings

    assert settings.DJANGO_ERGO["SERVICE_REQUEST_RUNNER"] == "ergonaut.apps.bots.tasks.queue_service_request"
    assert settings.CELERY_BEAT_SCHEDULE["sweep-service-requests"]["task"] == "ergonaut.sweep_service_requests"
    assert settings.STORYTIME_RENDER_BRIDGE_ALLOW_FIXTURE_ADAPTER is False
    # Production queue adapter write methods remain fail-closed (no direct tool dispatch).
    prod_adapter = StorytimeBotQueueAdapter()
    with pytest.raises(BridgeError) as exc:
        prod_adapter.enqueue(SimpleNamespace(), items_json="[]", job="j")
    assert exc.value.status_code == 503
    assert exc.value.code == "service_actor_policy_unsupported"


def test_queue_service_request_uses_celery_when_a_broker_is_configured(settings, monkeypatch):
    from ergonaut.apps.bots import tasks

    settings.CELERY_TASK_ALWAYS_EAGER = False
    sent = []
    monkeypatch.setattr(tasks.run_service_request, "delay", sent.append)
    tasks.queue_service_request("abc")
    assert sent == ["abc"]


def test_production_adapter_reads_queue_tables_without_tools(tmp_path):
    """The production read is a table projection: no tool, ToolContext or actor."""
    adapter = StorytimeBotQueueAdapter()
    with pytest.raises(BridgeError) as exc:
        adapter.read_status(SimpleNamespace(), project="p", episode="e", intent_ids=[], job="j")
    assert exc.value.code == "queue_unavailable"

    def table(name):
        raise LookupError(name)

    with pytest.raises(BridgeError) as exc:
        adapter.read_status(SimpleNamespace(table=table), project="p", episode="e", intent_ids=[], job="j")
    assert exc.value.code == "queue_unavailable"


# -- Corrective regression tests (P1-1, P1-2, P2-1): SQL writes & sends -------


@pytest.mark.django_db(transaction=True)
def test_rejected_submit_writes_nothing_across_all_rejection_paths(bridge_env, monkeypatch):
    """Every rejected /submit (and sibling GET) path must execute ZERO SQL writes
    and ZERO outbound sends, leaving zero rows in StudioBridgeQueueBinding,
    StudioBridgeJob, StudioBridgeIntent, StudioBridgeNonce, StudioBridgeAuditEvent,
    and ExternalServiceRequest."""
    from django_ergo.conversation.models import ExternalServiceRequest

    from ergonaut.apps.bots.models import (
        StudioBridgeIntent,
        StudioBridgeNonce,
        StudioBridgeQueueBinding,
    )

    bridge_env.auto_drain = False
    client = Client()

    def _assert_zero_domain_rows():
        assert StudioBridgeQueueBinding.objects.count() == 0
        assert StudioBridgeJob.objects.count() == 0
        assert StudioBridgeIntent.objects.count() == 0
        assert StudioBridgeNonce.objects.count() == 0
        assert StudioBridgeAuditEvent.objects.count() == 0
        assert ExternalServiceRequest.objects.count() == 0
        assert bridge_env.dispatched == []
        assert bridge_env.adapter.enqueue_calls == 0
        assert bridge_env.bot.plugin("telegram").api.sent() == []

    # 1. bot.yaml key_id mismatch (rotated/revoked key) -> 403, ZERO writes, no key squatting.
    bridge_env.reload_bot(key_ids=[f"storytime-studio:{compute_token_sha256(TEST_TOKEN_NEXT)[:12]}"])
    resp, writes = _capture_sql_writes(lambda: _submit(client, idempotency_key="rej-key-mismatch"))
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "intake_issuer_credential_mismatch"
    assert writes == []
    _assert_zero_domain_rows()

    # 2. Cross-service fingerprint (valid fingerprint bound only to another service_id) -> 403, ZERO writes.
    bridge_env.reload_bot(
        issuer="other-service",
        key_ids=[f"other-service:{compute_token_sha256(TEST_TOKEN_PRIMARY)[:12]}"],
    )
    resp, writes = _capture_sql_writes(lambda: _submit(client, idempotency_key="rej-cross-svc-fp"))
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "intake_unknown_issuer"
    assert writes == []
    _assert_zero_domain_rows()

    # 3. Restore bot.yaml, test 413 intake_request_too_large -> 413, ZERO writes (no queue bindings!).
    bridge_env.reload_bot()
    big_intents = [
        {
            "intent_id": f"oversize-shot-{i:03d}",
            "shot": f"S{i:03d}",
            "revision": 3,
            "attempt": 1,
            "prompt": "X" * 400,
            "aspect_ratio": "16:9",
            "megapixels": "1",
            "expand_prompt": False,
            "seed": i,
        }
        for i in range(60)
    ]
    resp, writes = _capture_sql_writes(
        lambda: _submit(client, body=_sample_submit_body(intents=big_intents), idempotency_key="rej-413-intake")
    )
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "intake_request_too_large"
    assert writes == []
    _assert_zero_domain_rows()

    # 4. 413 payload_too_large (>4 MiB body) -> 413, ZERO writes.
    resp, writes = _capture_sql_writes(
        lambda: client.post(
            "/api/studio-render-bridge/v1/submit",
            data=b"{" + b" " * (4 * 1024 * 1024 + 8) + b"}",
            content_type="application/json",
            **_bridge_headers(idempotency_key="rej-413-body"),
        )
    )
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "payload_too_large"
    assert writes == []
    _assert_zero_domain_rows()

    # 5. Auth failures (missing bearer, wrong bearer, revoked bearer) -> 401, ZERO writes.
    no_auth_hdrs = _bridge_headers(idempotency_key="rej-no-auth")
    no_auth_hdrs.pop("HTTP_AUTHORIZATION")
    resp, writes = _capture_sql_writes(
        lambda: client.post(
            "/api/studio-render-bridge/v1/submit",
            data=json.dumps(_sample_submit_body()),
            content_type="application/json",
            **no_auth_hdrs,
        )
    )
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "unauthorized"
    assert writes == []

    resp, writes = _capture_sql_writes(
        lambda: _submit(client, idempotency_key="rej-bad-token", token="wrong_token_0123456789abcdef012345")
    )
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "unauthorized"
    assert writes == []

    bridge_env.settings.STORYTIME_RENDER_BRIDGE_REVOKED_SHA256 = [compute_token_sha256(TEST_TOKEN_PRIMARY)]
    resp, writes = _capture_sql_writes(lambda: _submit(client, idempotency_key="rej-revoked-token"))
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "credential_revoked"
    assert writes == []
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_REVOKED_SHA256 = []
    _assert_zero_domain_rows()

    # 6. Replay header failures (protocol, bad timestamp, expired timestamp, bad nonce) -> ZERO writes.
    for hdr_overrides, expected_status in (
        ({"HTTP_X_BRIDGE_PROTOCOL": "wrong-v0"}, 400),
        ({"HTTP_X_BRIDGE_TIMESTAMP": "not-an-int"}, 401),
        ({"HTTP_X_BRIDGE_TIMESTAMP": str(int(time.time()) - 3600)}, 401),
        ({"HTTP_X_BRIDGE_NONCE": "short"}, 400),
    ):
        hdrs = _bridge_headers(idempotency_key="rej-replay-hdr")
        hdrs.update(hdr_overrides)
        resp, writes = _capture_sql_writes(
            lambda h=hdrs: client.post(
                "/api/studio-render-bridge/v1/submit",
                data=json.dumps(_sample_submit_body()),
                content_type="application/json",
                **h,
            )
        )
        assert resp.status_code == expected_status
        assert writes == []
    _assert_zero_domain_rows()

    # 7. Malformed requests (bad JSON, non-object JSON, invalid schema, bad idempotency key) -> 400, ZERO writes.
    for raw_data, idem in (
        (b"{not json", "rej-bad-json"),
        (b"[1, 2, 3]", "rej-array-json"),
        (json.dumps(_sample_submit_body(role="super_admin")).encode("utf-8"), "rej-spoof-field"),
        (json.dumps(_sample_submit_body()).encode("utf-8"), "bad key with spaces"),
    ):
        resp, writes = _capture_sql_writes(
            lambda d=raw_data, k=idem: client.post(
                "/api/studio-render-bridge/v1/submit",
                data=d,
                content_type="application/json",
                **_bridge_headers(idempotency_key=k),
            )
        )
        assert resp.status_code == 400
        assert writes == []
    _assert_zero_domain_rows()

    # 8. Scope & binding denials (project, episode, script, authorize_free) -> 403, ZERO writes.
    for bad_body, expected_code in (
        (_sample_submit_body(studio_project_id="unapproved-proj"), "project_not_approved"),
        (_sample_submit_body(episode="ep99"), "episode_not_approved"),
        (_sample_submit_body(script_content_sha256="f" * 64), "script_not_approved"),
        (_sample_submit_body(authorize_free=True), "free_authorization_not_permitted"),
    ):
        resp, writes = _capture_sql_writes(
            lambda b=bad_body: _submit(client, body=b, idempotency_key=f"rej-{expected_code}")
        )
        assert resp.status_code == 403 and resp.json()["error"]["code"] == expected_code
        assert writes == []
    _assert_zero_domain_rows()

    # 9. Closed dispatch paths (disabled, with_issuer=False, submit operation disabled) -> ZERO writes.
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_ENABLED = False
    resp, writes = _capture_sql_writes(lambda: _submit(client, idempotency_key="rej-disabled"))
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "bridge_disabled"
    assert writes == []
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_ENABLED = True

    bridge_env.reload_bot(with_issuer=False)
    resp, writes = _capture_sql_writes(lambda: _submit(client, idempotency_key="rej-no-issuer"))
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "intake_unknown_issuer"
    assert writes == []
    bridge_env.reload_bot()

    closed_ops_policy = json.loads(bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON)
    closed_ops_policy["allowed_operations"] = ["status"]
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(closed_ops_policy)
    resp, writes = _capture_sql_writes(lambda: _submit(client, idempotency_key="rej-op-closed"))
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "operation_not_allowed"
    assert writes == []
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(bridge_env.policy)
    _assert_zero_domain_rows()

    # 10. Corrected submission with previously-rejected idempotency key now SUCCEEDS 201!
    fixed_nonce = "reusable_nonce_check_0123456789abcdef"
    ok_resp = _submit(client, idempotency_key="rej-key-mismatch", nonce=fixed_nonce)
    assert ok_resp.status_code == 201
    job_id = ok_resp.json()["job_id"]
    job = StudioBridgeJob.objects.get(pk=job_id)

    # 11. Post-seed rejection paths: reused nonce, idempotency_conflict, intent_conflict,
    #     tampered job body, and sibling GET rejections -> ALL execute ZERO SQL writes!
    resp, writes = _capture_sql_writes(lambda: _submit(client, idempotency_key="rej-reused-nonce", nonce=fixed_nonce))
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "replay_detected"
    assert writes == []

    resp, writes = _capture_sql_writes(
        lambda: _submit(
            client,
            body=_sample_submit_body(handoff_id="different-handoff"),
            idempotency_key="rej-key-mismatch",
        )
    )
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "idempotency_conflict"
    assert writes == []

    conflict_intent = dict(_sample_submit_body()["intents"][0], prompt="Different prompt same intent_id")
    resp, writes = _capture_sql_writes(
        lambda: _submit(
            client,
            body=_sample_submit_body(intents=[conflict_intent]),
            idempotency_key="rej-intent-conflict",
        )
    )
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "intent_conflict"
    assert writes == []

    # Sibling GET rejections -> ZERO writes.
    resp, writes = _capture_sql_writes(
        lambda: client.get(f"/api/studio-render-bridge/v1/jobs/{uuid.uuid4()}", **_bridge_headers())
    )
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "job_not_found"
    assert writes == []

    resp, writes = _capture_sql_writes(
        lambda: client.get(f"/api/studio-render-bridge/v1/jobs/{job.id}", **_bridge_headers(nonce=fixed_nonce))
    )
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "replay_detected"
    assert writes == []

    bridge_env.reload_bot(key_ids=[f"storytime-studio:{compute_token_sha256(TEST_TOKEN_NEXT)[:12]}"])
    resp, writes = _capture_sql_writes(
        lambda: client.get(f"/api/studio-render-bridge/v1/jobs/{job.id}", **_bridge_headers())
    )
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "intake_issuer_credential_mismatch"
    assert writes == []


@pytest.mark.django_db(transaction=True)
def test_capability_for_binds_verified_fingerprint_to_credential_digest(bridge_env):
    """capability_for must verify fingerprint == verified_digest[:12] in constant time,
    repr(VerifiedCredential) must never leak verified_digest, and admit_job must not
    mutate StudioBridgeJob on 4xx rejections."""
    from ergonaut.studio_bridge import intake as bridge_intake
    from ergonaut.studio_bridge import service as bridge_service
    from ergonaut.studio_bridge.config import VerifiedCredential

    primary_digest = compute_token_sha256(TEST_TOKEN_PRIMARY)
    valid_cred = VerifiedCredential(
        service_id="storytime-studio",
        slot="primary",
        fingerprint=primary_digest[:12],
        verified_digest=primary_digest,
    )
    assert primary_digest not in repr(valid_cred)

    # Tampered fingerprint that does not match verified_digest[:12] -> 401 unauthorized.
    tampered_fp = VerifiedCredential(
        service_id="storytime-studio",
        slot="primary",
        fingerprint="deadbeef1234",
        verified_digest=primary_digest,
    )
    with pytest.raises(BridgeError) as exc:
        bridge_intake.capability_for(tampered_fp)
    assert exc.value.status_code == 401
    assert exc.value.code == "unauthorized"

    # Malformed verified_digest -> 401 unauthorized.
    bad_digest = VerifiedCredential(
        service_id="storytime-studio",
        slot="primary",
        fingerprint="not-a-sha256"[:12],
        verified_digest="not-a-sha256",
    )
    with pytest.raises(BridgeError) as exc_bad:
        bridge_intake.capability_for(bad_digest)
    assert exc_bad.value.status_code == 401
    assert exc_bad.value.code == "unauthorized"

    # Cross-service credential presenting storytime-studio's fingerprint -> preflight rejects 403 with 0 writes.
    cross_svc = VerifiedCredential(
        service_id="other-service",
        slot="primary",
        fingerprint=primary_digest[:12],
        verified_digest=primary_digest,
    )
    with pytest.raises(BridgeError) as exc_cross:
        _, writes = _capture_sql_writes(
            lambda: bridge_intake.preflight_admission(
                cross_svc,
                bot=bridge_env.bot,
                issuer_id="storytime-studio",
                project_id="title-e",
                human_id=LEE_TELEGRAM_ID,
            )
        )
    assert exc_cross.value.status_code == 403
    assert exc_cross.value.code == "intake_issuer_credential_mismatch"

    # Direct admit_job on a 4xx rejection (revoked bot.yaml key) must execute ZERO SQL writes.
    bridge_env.auto_drain = False
    resp = _submit(Client(), idempotency_key="admit-4xx-no-write")
    assert resp.status_code == 201
    job = StudioBridgeJob.objects.get(idempotency_key="admit-4xx-no-write")
    StudioBridgeJob.objects.filter(pk=job.pk).update(intake_status="", last_error_code="admission_pending")
    job.refresh_from_db()
    updated_before = job.updated_at

    bridge_env.reload_bot(key_ids=[f"storytime-studio:{compute_token_sha256(TEST_TOKEN_NEXT)[:12]}"])

    def _call_admit():
        with pytest.raises(BridgeError) as exc_admit:
            bridge_service.admit_job(job, credential=valid_cred, bot=bridge_env.bot)
        return exc_admit.value

    err, writes = _capture_sql_writes(_call_admit)
    assert err.status_code == 403
    assert err.code == "intake_issuer_credential_mismatch"
    assert writes == []
    job.refresh_from_db()
    assert job.last_error_code == "admission_pending"
    assert job.updated_at == updated_before


@pytest.mark.django_db(transaction=True)
def test_submit_requires_application_json_content_type_with_zero_writes(bridge_env):
    """POST /submit must enforce Content-Type: application/json (optional charset=utf-8)
    and reject all other media types or charsets with 415 and ZERO SQL writes / sends."""
    from django_ergo.conversation.models import ExternalServiceRequest

    from ergonaut.apps.bots.models import (
        StudioBridgeIntent,
        StudioBridgeNonce,
        StudioBridgeQueueBinding,
    )

    bridge_env.auto_drain = False
    client = Client()
    raw_payload = json.dumps(_sample_submit_body()).encode("utf-8")

    rejected_content_types = [
        "",
        "text/plain",
        "text/plain; charset=utf-8",
        "application/x-www-form-urlencoded",
        "multipart/form-data; boundary=abc",
        "application/octet-stream",
        "application/ld+json",
        "application/json; charset=latin-1",
        "application/json; charset=utf-16",
        "application/json; charset=utf-8; charset=latin-1",
        "application/json; invalidparam",
        "application/json; version=1",
    ]
    for idx, ct in enumerate(rejected_content_types):
        resp, writes = _capture_sql_writes(
            lambda c=ct, i=idx: client.post(
                "/api/studio-render-bridge/v1/submit",
                data=raw_payload,
                content_type=c,
                **_bridge_headers(idempotency_key=f"ct-rej-{i}"),
            )
        )
        assert resp.status_code == 415, f"Expected 415 for Content-Type={ct!r}, got {resp.status_code}"
        assert resp.json()["error"]["code"] == "unsupported_media_type"
        assert writes == [], f"Expected 0 SQL writes for Content-Type={ct!r}, got {writes}"

    assert StudioBridgeQueueBinding.objects.count() == 0
    assert StudioBridgeJob.objects.count() == 0
    assert StudioBridgeIntent.objects.count() == 0
    assert StudioBridgeNonce.objects.count() == 0
    assert StudioBridgeAuditEvent.objects.count() == 0
    assert ExternalServiceRequest.objects.count() == 0
    assert bridge_env.dispatched == []

    # Valid application/json variants (case-insensitive, optional utf-8 charset) succeed.
    for idx, valid_ct in enumerate(
        (
            "application/json",
            "APPLICATION/JSON",
            "application/json; charset=utf-8",
            'application/json; charset="UTF-8"',
        )
    ):
        body = _sample_submit_body(
            intents=[{**_sample_submit_body()["intents"][0], "intent_id": f"ct-ok-intent-{idx}"}]
        )
        resp = client.post(
            "/api/studio-render-bridge/v1/submit",
            data=json.dumps(body).encode("utf-8"),
            content_type=valid_ct,
            **_bridge_headers(idempotency_key=f"ct-ok-{idx}"),
        )
        assert resp.status_code == 201, f"Expected 201 for Content-Type={valid_ct!r}, got {resp.status_code}"


@pytest.mark.django_db(transaction=True)
def test_submit_atomic_commit_and_idempotency_crash_recovery(bridge_env, monkeypatch):
    """Queue binding, job, intents, and nonce commit atomically in ONE durable
    transaction: a crash or concurrent idempotency conflict rolls back cleanly
    with zero orphan bindings, while post-commit crashes recover idempotently."""
    from django.db import close_old_connections
    from django_ergo.conversation.models import ExternalServiceRequest

    from ergonaut.apps.bots.models import StudioBridgeQueueBinding
    from ergonaut.studio_bridge import intake as bridge_intake

    bridge_env.auto_drain = False
    client = Client()

    # 1. Crash during StudioBridgeJob.objects.create rolls back StudioBridgeQueueBinding cleanly.
    real_job_create = StudioBridgeJob.objects.create
    fail_once = {"armed": True}

    def _crash_on_job_create(*args, **kwargs):
        if fail_once["armed"]:
            fail_once["armed"] = False
            raise RuntimeError("simulated crash during unified commit")
        return real_job_create(*args, **kwargs)

    monkeypatch.setattr(StudioBridgeJob.objects, "create", _crash_on_job_create)
    with pytest.raises(RuntimeError, match="unified commit"):
        _submit(client, idempotency_key="atomic-crash-1")
    assert StudioBridgeQueueBinding.objects.count() == 0
    assert StudioBridgeJob.objects.count() == 0
    assert ExternalServiceRequest.objects.count() == 0

    # Retry succeeds and admits exactly once!
    r1 = _submit(client, idempotency_key="atomic-crash-1")
    assert r1.status_code == 201
    assert StudioBridgeQueueBinding.objects.count() == 1
    assert ExternalServiceRequest.objects.count() == 1
    assert len(bridge_env.dispatched) == 1

    # 2. Concurrent IntegrityError race with DIFFERENT payload rolls back StudioBridgeQueueBinding!
    diff_body = _sample_submit_body(
        handoff_id="raced-different-handoff",
        intents=[{**_sample_submit_body()["intents"][0], "intent_id": "raced-conflict-intent"}],
    )
    real_filter = StudioBridgeJob.objects.filter
    skip_first_lookup = {"armed": True}

    def _simulate_race_filter(*args, **kwargs):
        if skip_first_lookup["armed"] and kwargs.get("idempotency_key") == "atomic-crash-1":
            skip_first_lookup["armed"] = False
            return real_filter(pk=uuid.uuid4())
        return real_filter(*args, **kwargs)

    monkeypatch.setattr(StudioBridgeJob.objects, "filter", _simulate_race_filter)
    r_conflict = _submit(client, body=diff_body, idempotency_key="atomic-crash-1")
    assert r_conflict.status_code == 409
    assert r_conflict.json()["error"]["code"] == "idempotency_conflict"
    assert not StudioBridgeQueueBinding.objects.filter(original_intent_id="raced-conflict-intent").exists()
    monkeypatch.undo()

    # 3. Crash after job commit (before admit) & after admit (before _record_admission) admit once.
    p2 = _sample_submit_body(intents=[{**_sample_submit_body()["intents"][0], "intent_id": "atomic-step2"}])
    real_admit = bridge_intake.admit
    crash_admit = {"armed": True}

    def _crash_before_admit(*args, **kwargs):
        if crash_admit["armed"]:
            crash_admit["armed"] = False
            raise RuntimeError("crash before admit")
        return real_admit(*args, **kwargs)

    monkeypatch.setattr(bridge_intake, "admit", _crash_before_admit)
    with pytest.raises(RuntimeError, match="crash before admit"):
        _submit(client, body=p2, idempotency_key="atomic-crash-2")
    monkeypatch.setattr(bridge_intake, "admit", real_admit)
    r2 = _submit(client, body=p2, idempotency_key="atomic-crash-2")
    assert r2.status_code == 200 and r2["X-Idempotent-Replay"] == "true"
    assert len(bridge_env.dispatched) == 2

    # 4. 6 concurrent threads racing on same Idempotency-Key admit ONCE.
    p_conc = _sample_submit_body(intents=[{**_sample_submit_body()["intents"][0], "intent_id": "atomic-conc"}])
    barrier = threading.Barrier(6)

    def _worker(_idx):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            r = _submit(Client(), body=p_conc, idempotency_key="atomic-concurrent")
            return r.status_code, r.json().get("job_id")
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_worker, range(6)))

    assert all(s in (200, 201) for s, _ in results)
    assert len({jid for _, jid in results}) == 1
    assert len(bridge_env.dispatched) == 3


@pytest.mark.django_db
def test_sweep_bridge_jobs_loaded_bot_scope_fair_cursor_and_redis_reset(bridge_env, monkeypatch):
    """recovery.sweep_bridge_jobs must:
    1) scope strictly to loaded bots and never mutate rows of unloaded bots;
    2) paginate fairly with a durable cursor past stuck/unadmitted/tampered rows;
    3) not count unadmitted no-ops as synced; and
    4) clear any stale process-local cursor when another worker resets Redis."""
    from datetime import timedelta

    from django.utils import timezone

    from ergonaut.apps.bots import tasks
    from ergonaut.studio_bridge import intake as bridge_intake
    from ergonaut.studio_bridge import recovery

    class _FakeRedis:
        def __init__(self):
            self.store: dict[str, str] = {}

        def get(self, key: str):
            return self.store.get(key)

        def set(self, key: str, value: str, ex: int | None = None):
            self.store[key] = value

        def delete(self, key: str):
            self.store.pop(key, None)

    fake_redis = _FakeRedis()
    monkeypatch.setattr(tasks, "redis_client", lambda: fake_redis)
    tasks._RECOVERY_CURSORS.pop(recovery.SWEEP_CURSOR_KEY, None)

    other_session = ConversationSession.objects.create(bot_name="unloaded_bot", user=bridge_env.lee)
    old_base = timezone.now() - timedelta(hours=6)

    def _seed_job(*, bot_name: str, session, idx: int, tamper_body: bool = False) -> StudioBridgeJob:
        jid = uuid.uuid4()
        body = bridge_intake.build_body(
            issuer="storytime-studio",
            job_id=jid,
            intake_project="title-e",
            human_id=LEE_TELEGRAM_ID,
            script_revision=3,
            script_sha256=TEST_SCRIPT_SHA,
            text=f"seeded job {bot_name} {idx}",
        )
        raw_body = body.decode("utf-8")
        j = StudioBridgeJob.objects.create(
            id=jid,
            service_id="storytime-studio",
            credential_slot="primary",
            credential_fingerprint=compute_token_sha256(TEST_TOKEN_PRIMARY)[:12],
            idempotency_key=f"seed-{bot_name}-{idx}",
            request_sha256="a" * 64,
            studio_account_id="studio_user:lee",
            mapped_telegram_user_id=LEE_TELEGRAM_ID,
            mapped_role="super_admin",
            policy_version=support.POLICY_VERSION,
            policy_sha256="b" * 64,
            owning_user=bridge_env.lee,
            owning_session=session,
            bot_name=bot_name,
            studio_project_id="title-e",
            storytime_project="title-e",
            episode="ep01",
            handoff_id=f"h-{bot_name}-{idx}",
            script_revision=3,
            script_content_sha256=TEST_SCRIPT_SHA,
            source_job_label=f"studio-bridge:{jid}",
            intake_request_id=f"studio-render-bridge:{jid}",
            intake_body=(raw_body.replace("seeded", "TAMPERED") if tamper_body else raw_body),
            intake_body_sha256=bridge_intake.body_sha256(body),
            status=StudioBridgeJob.Status.UNCERTAIN,
            last_error_code="admission_pending",
            is_fixture=True,
        )
        StudioBridgeJob.objects.filter(pk=j.pk).update(
            created_at=old_base + timedelta(seconds=idx),
            updated_at=old_base + timedelta(seconds=idx),
        )
        j.refresh_from_db()
        return j

    # 1. Seed 8 older open rows belonging to an UNLOADED bot (must never enter scan window or be mutated).
    unloaded_jobs = [_seed_job(bot_name="unloaded_bot", session=other_session, idx=i) for i in range(8)]
    unloaded_timestamps = {j.pk: j.updated_at for j in unloaded_jobs}

    # 2. Seed 7 older STUCK rows belonging to the LOADED bot (mix of unadmitted + tampered rows).
    for i in range(7):
        _seed_job(bot_name="storytime", session=bridge_env.session, idx=10 + i, tamper_body=(i % 2 == 1))

    # 3. Submit 1 healthy newer storytime job and complete its render artifact.
    r_ok = _submit(Client(), idempotency_key="fair-healthy-1")
    assert r_ok.status_code == 201
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="title-e-ep01-s001"
    )
    healthy = StudioBridgeJob.objects.get(idempotency_key="fair-healthy-1")
    assert healthy.status == StudioBridgeJob.Status.ENQUEUED

    # Tick 1 (limit=3): scans stuck storytime rows 0..2 -> 0 synced, ZERO SQL writes, cursor saved in Redis!
    synced_1, writes_1 = _capture_sql_writes(lambda: recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=3))
    assert synced_1 == 0
    assert writes_1 == []
    assert recovery.SWEEP_CURSOR_KEY in fake_redis.store

    # Tick 2 (limit=3): scans stuck storytime rows 3..5 -> 0 synced, ZERO SQL writes, cursor advances!
    cursor_after_1 = fake_redis.store[recovery.SWEEP_CURSOR_KEY]
    synced_2, writes_2 = _capture_sql_writes(lambda: recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=3))
    assert synced_2 == 0
    assert writes_2 == []
    assert fake_redis.store[recovery.SWEEP_CURSOR_KEY] != cursor_after_1

    # Tick 3 (limit=3): scans 7th stuck row + healthy job -> syncs healthy job to COMPLETED, resets cursor!
    synced_3 = recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=3)
    assert synced_3 == 1
    healthy.refresh_from_db()
    assert healthy.status == StudioBridgeJob.Status.COMPLETED
    assert healthy.artifacts.count() == 1
    assert recovery.SWEEP_CURSOR_KEY not in fake_redis.store

    # Verify ZERO mutations to any unloaded_bot row!
    for j in unloaded_jobs:
        j.refresh_from_db()
        assert j.updated_at == unloaded_timestamps[j.pk]
        assert j.status == StudioBridgeJob.Status.UNCERTAIN

    # 4. No stale process-local fallback after another worker resets Redis!
    #    Place healthy2 OLDER than the 7 stuck rows, put Worker A's stale local cursor
    #    at stuck row 2 (past healthy2), then have Worker B delete the Redis cursor key.
    #    With limit=3, Worker A reaches healthy2 on Tick 1 ONLY if it honors Redis=None
    #    and clears its stale local cursor instead of falling back to it!
    from django_ergo.conversation.models import ExternalServiceRequest

    ExternalServiceRequest.objects.first().session.messages.all().delete()
    body_2 = _sample_submit_body(intents=[{**_sample_submit_body()["intents"][0], "intent_id": "fair-healthy-2-shot"}])
    r_ok2 = _submit(Client(), body=body_2, idempotency_key="fair-healthy-2")
    assert r_ok2.status_code == 201
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="fair-healthy-2-shot"
    )
    healthy2 = StudioBridgeJob.objects.get(idempotency_key="fair-healthy-2")
    StudioBridgeJob.objects.filter(pk=healthy2.pk).update(
        created_at=old_base - timedelta(minutes=5),
        updated_at=old_base - timedelta(minutes=5),
    )
    healthy2.refresh_from_db()
    assert healthy2.status == StudioBridgeJob.Status.ENQUEUED

    # Put a stale mid-list cursor (at stuck row 2, strictly after healthy2) into Worker A's
    # local cache AND Redis, then have Worker B delete the Redis key!
    stale_mid_cursor = ((old_base + timedelta(seconds=12)).isoformat(), str(uuid.uuid4()))
    tasks._save_recovery_cursor(recovery.SWEEP_CURSOR_KEY, stale_mid_cursor)
    assert tasks._RECOVERY_CURSORS[recovery.SWEEP_CURSOR_KEY] == stale_mid_cursor
    fake_redis.delete(recovery.SWEEP_CURSOR_KEY)

    # Tick 1 with limit=3: if Worker A wrongly fell back to stale_mid_cursor it would scan
    # stuck rows 3..5 and return 0; honoring Redis=None finds healthy2 immediately!
    synced_after_reset = recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=3)
    assert synced_after_reset == 1
    healthy2.refresh_from_db()
    assert healthy2.status == StudioBridgeJob.Status.COMPLETED
    assert healthy2.artifacts.count() == 1


@pytest.mark.django_db
def test_sweep_bridge_jobs_immutable_cursor_zero_churn_and_bounded_reachability(bridge_env, monkeypatch):
    """P1-1 revert-sensitive regression test:
    - Paginates on immutable (created_at, pk) so >= limit open ENQUEUED jobs never chase their tail.
    - Unchanged open jobs perform ZERO SQL writes (no updated_at churn).
    - With >1 page of stuck rows, always-failing rows, other-bot rows, and Redis reset,
      every eligible row is reached within a strict bounded number of sweeps."""
    import math
    from datetime import timedelta

    from django.utils import timezone
    from django_ergo.conversation.models import ExternalServiceRequest

    from ergonaut.apps.bots import tasks
    from ergonaut.studio_bridge import intake as bridge_intake
    from ergonaut.studio_bridge import recovery

    class _FakeRedisWithLock:
        def __init__(self):
            self.store: dict[str, str] = {}

        def get(self, key: str):
            return self.store.get(key)

        def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
            if nx and key in self.store:
                return None
            self.store[key] = value
            return True

        def delete(self, key: str):
            self.store.pop(key, None)

    fake_redis = _FakeRedisWithLock()
    monkeypatch.setattr(tasks, "redis_client", lambda: fake_redis)
    tasks._RECOVERY_CURSORS.pop(recovery.SWEEP_CURSOR_KEY, None)

    client = Client()
    old_base = timezone.now() - timedelta(hours=4)
    other_session = ConversationSession.objects.create(bot_name="other_unloaded_bot", user=bridge_env.lee)

    def _seed_stuck(*, bot_name: str, session, idx: int, ts) -> StudioBridgeJob:
        jid = uuid.uuid4()
        body = bridge_intake.build_body(
            issuer="storytime-studio",
            job_id=jid,
            intake_project="title-e",
            human_id=LEE_TELEGRAM_ID,
            script_revision=3,
            script_sha256=TEST_SCRIPT_SHA,
            text=f"p1-1 stuck {bot_name} {idx}",
        )
        j = StudioBridgeJob.objects.create(
            id=jid,
            service_id="storytime-studio",
            credential_slot="primary",
            credential_fingerprint=compute_token_sha256(TEST_TOKEN_PRIMARY)[:12],
            idempotency_key=f"p1-1-stuck-{bot_name}-{idx}",
            request_sha256="a" * 64,
            studio_account_id="studio_user:lee",
            mapped_telegram_user_id=LEE_TELEGRAM_ID,
            mapped_role="super_admin",
            policy_version=support.POLICY_VERSION,
            policy_sha256="b" * 64,
            owning_user=bridge_env.lee,
            owning_session=session,
            bot_name=bot_name,
            studio_project_id="title-e",
            storytime_project="title-e",
            episode="ep01",
            handoff_id=f"h-p1-1-{idx}",
            script_revision=3,
            script_content_sha256=TEST_SCRIPT_SHA,
            source_job_label=f"studio-bridge:{jid}",
            intake_request_id=f"studio-render-bridge:{jid}",
            intake_body=body.decode("utf-8"),
            intake_body_sha256=bridge_intake.body_sha256(body),
            status=StudioBridgeJob.Status.UNCERTAIN,
            last_error_code="admission_pending",
            is_fixture=True,
        )
        StudioBridgeJob.objects.filter(pk=j.pk).update(created_at=ts, updated_at=ts)
        j.refresh_from_db()
        return j

    def _submit_enqueued(key: str, intent_id: str, ts) -> StudioBridgeJob:
        if ExternalServiceRequest.objects.exists():
            ExternalServiceRequest.objects.first().session.messages.all().delete()
        body = _sample_submit_body(intents=[{**_sample_submit_body()["intents"][0], "intent_id": intent_id}])
        r = _submit(client, body=body, idempotency_key=key)
        assert r.status_code == 201
        j = StudioBridgeJob.objects.get(idempotency_key=key)
        assert j.status == StudioBridgeJob.Status.ENQUEUED
        StudioBridgeJob.objects.filter(pk=j.pk).update(created_at=ts, updated_at=ts)
        j.refresh_from_db()
        return j

    # 1. Other-bot rows (5 rows) must never enter scan window or be mutated.
    other_rows = [
        _seed_stuck(bot_name="other_unloaded_bot", session=other_session, idx=i, ts=old_base + timedelta(seconds=i))
        for i in range(5)
    ]
    other_ts = {j.pk: j.updated_at for j in other_rows}

    # 2. Eligible older victim (transient 503 on tick 1), 4 stuck rows (> page limit=3),
    #    2 always-failing rows, 4 healthy open ENQUEUED rows (> page limit=3), and 1 trailing eligible row.
    victim = _submit_enqueued("p1-1-victim", "p1-1-victim-shot", old_base + timedelta(seconds=10))
    for i in range(4):
        _seed_stuck(
            bot_name="storytime", session=bridge_env.session, idx=20 + i, ts=old_base + timedelta(seconds=20 + i)
        )
    always_fail = [
        _submit_enqueued(f"p1-1-fail-{i}", f"p1-1-fail-shot-{i}", old_base + timedelta(seconds=30 + i))
        for i in range(2)
    ]
    open_unchanged = [
        _submit_enqueued(f"p1-1-open-{i}", f"p1-1-open-shot-{i}", old_base + timedelta(seconds=40 + i))
        for i in range(4)
    ]
    open_unchanged_ts = {j.pk: j.updated_at for j in open_unchanged}
    trailing = _submit_enqueued("p1-1-trailing", "p1-1-trailing-shot", old_base + timedelta(seconds=60))

    always_fail_labels = {j.source_job_label for j in always_fail}
    real_read_status = bridge_env.adapter.read_status
    transient = {"armed": True}

    def _adapter_read(bot, *, project, episode, intent_ids, job):
        if job in always_fail_labels:
            raise BridgeError(503, "queue_unavailable", "permanent per-row failure")
        if transient["armed"] and job == victim.source_job_label:
            transient["armed"] = False
            raise BridgeError(503, "queue_unavailable", "one-time transient failure")
        return real_read_status(bot, project=project, episode=episode, intent_ids=intent_ids, job=job)

    monkeypatch.setattr(bridge_env.adapter, "read_status", _adapter_read)

    # Tick 1 (limit=3): victim fails transiently, cursor advances past victim.
    synced_t1, writes_t1 = _capture_sql_writes(
        lambda: recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=3)
    )
    assert synced_t1 == 0
    assert writes_t1 == []

    # Now victim and trailing both finish on disk; open_unchanged stay open ENQUEUED.
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="p1-1-victim-shot"
    )
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="p1-1-trailing-shot"
    )

    # Total loaded open rows = 1 (victim) + 4 (stuck) + 2 (always_fail) + 4 (open_unchanged) + 1 (trailing) = 12.
    # Bounded sweeps needed to wrap and reach EVERY eligible row at limit=3: ceil(12 / 3) + 1 = 5 sweeps!
    max_sweeps = math.ceil(12 / 3) + 1
    total_synced = 0
    for _ in range(max_sweeps):
        synced_tick = recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=3)
        total_synced += synced_tick
    assert total_synced == 2

    victim.refresh_from_db()
    trailing.refresh_from_db()
    assert victim.status == StudioBridgeJob.Status.COMPLETED
    assert victim.artifacts.count() == 1
    assert trailing.status == StudioBridgeJob.Status.COMPLETED
    assert trailing.artifacts.count() == 1

    # Unchanged open rows experienced ZERO updated_at churn across all sweeps, and a full extra
    # cycle over remaining open rows executes ZERO SQL writes!
    for j in open_unchanged:
        j.refresh_from_db()
        assert j.updated_at == open_unchanged_ts[j.pk]
    for _ in range(math.ceil(10 / 3) + 1):
        s_noop, w_noop = _capture_sql_writes(lambda: recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=3))
        assert s_noop == 0
        assert w_noop == []

    # Other-bot rows completely untouched.
    for u in other_rows:
        u.refresh_from_db()
        assert u.updated_at == other_ts[u.pk]
        assert u.status == StudioBridgeJob.Status.UNCERTAIN

    # Redis eviction/reset reaches a newly completed older row cleanly on the very next bounded cycle.
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="p1-1-open-shot-0"
    )
    fake_redis.store.clear()
    reached = 0
    for _ in range(math.ceil(10 / 3)):
        reached += recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=3)
    assert reached == 1
    open_unchanged[0].refresh_from_db()
    assert open_unchanged[0].status == StudioBridgeJob.Status.COMPLETED


@pytest.mark.django_db(transaction=True)
def test_sweep_bridge_jobs_concurrent_workers_no_duplicate_processing_on_postgres(bridge_env, monkeypatch):
    """P1-2 revert-sensitive regression test on real PostgreSQL:
    1) Concurrent beat workers calling sweep_bridge_jobs (both WITH Redis and WITHOUT Redis)
       never process one job twice (sum(results)==1, status_reads delta==1).
    2) Concurrent direct sync_job(..., open_only=True, changed_only=True) calls on the same job
       serialize under select_for_update() BEFORE adapter.read_status, re-check open status
       under the lock, read queue once, and never overwrite StudioBridgeArtifact.verified_at."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from django.db import close_old_connections
    from django_ergo.conversation.models import ExternalServiceRequest

    from ergonaut.apps.bots import tasks
    from ergonaut.studio_bridge import recovery

    class _ThreadSafeRedis:
        def __init__(self):
            self.store: dict[str, str] = {}
            self._lock = threading.Lock()

        def get(self, key: str):
            with self._lock:
                return self.store.get(key)

        def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
            with self._lock:
                if nx and key in self.store:
                    return None
                self.store[key] = value
                return True

        def delete(self, key: str):
            with self._lock:
                self.store.pop(key, None)

    def _create_ready_job(key: str, intent_id: str) -> StudioBridgeJob:
        if ExternalServiceRequest.objects.exists():
            ExternalServiceRequest.objects.first().session.messages.all().delete()
        body = _sample_submit_body(intents=[{**_sample_submit_body()["intents"][0], "intent_id": intent_id}])
        r = _submit(Client(), body=body, idempotency_key=key)
        assert r.status_code == 201
        bridge_env.adapter.complete_intent_with_synthetic_png(project="title-e", episode="ep01", intent_id=intent_id)
        j = StudioBridgeJob.objects.get(idempotency_key=key)
        assert j.status == StudioBridgeJob.Status.ENQUEUED
        return j

    # Case 1: Concurrent beat workers with Redis enabled.
    fake_redis = _ThreadSafeRedis()
    monkeypatch.setattr(tasks, "redis_client", lambda: fake_redis)
    tasks._RECOVERY_CURSORS.clear()

    job1 = _create_ready_job("p1-2-conc-redis", "p1-2-shot-1")
    reads_before = bridge_env.adapter.status_reads
    barrier1 = threading.Barrier(2)

    def _worker_sweep(_i: int) -> int:
        close_old_connections()
        try:
            barrier1.wait(timeout=10)
            return recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=10)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        res1 = list(pool.map(_worker_sweep, range(2)))
    assert sum(res1) == 1
    assert bridge_env.adapter.status_reads - reads_before == 1
    job1.refresh_from_db()
    assert job1.status == StudioBridgeJob.Status.COMPLETED
    assert job1.artifacts.count() == 1

    # Case 2: Concurrent beat workers WITHOUT Redis (PostgreSQL advisory lock + skip_locked).
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    tasks._RECOVERY_CURSORS.clear()

    job2 = _create_ready_job("p1-2-conc-pg-only", "p1-2-shot-2")
    reads_before_2 = bridge_env.adapter.status_reads
    barrier2 = threading.Barrier(2)

    def _worker_sweep_pg(_i: int) -> int:
        close_old_connections()
        try:
            barrier2.wait(timeout=10)
            return recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=10)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        res2 = list(pool.map(_worker_sweep_pg, range(2)))
    assert sum(res2) == 1
    assert bridge_env.adapter.status_reads - reads_before_2 == 1
    job2.refresh_from_db()
    assert job2.status == StudioBridgeJob.Status.COMPLETED
    assert job2.artifacts.count() == 1

    # Case 3: Direct concurrent sync_job(..., open_only=True, changed_only=True) bypassing sweep lock
    # proves select_for_update + open-status re-check BEFORE adapter.read_status!
    job3 = _create_ready_job("p1-2-conc-row-lock", "p1-2-shot-3")
    reads_before_3 = bridge_env.adapter.status_reads
    barrier3 = threading.Barrier(2)

    def _worker_direct_sync(_i: int) -> bool:
        close_old_connections()
        try:
            fresh_ref = StudioBridgeJob.objects.get(pk=job3.pk)
            barrier3.wait(timeout=10)
            return (
                recovery.sync_job(fresh_ref, registry=bridge_env.registry, open_only=True, changed_only=True)
                is not None
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        res3 = list(pool.map(_worker_direct_sync, range(2)))
    assert sum(1 for ok in res3 if ok) == 1
    assert bridge_env.adapter.status_reads - reads_before_3 == 1
    job3.refresh_from_db()
    assert job3.status == StudioBridgeJob.Status.COMPLETED
    art3 = job3.artifacts.get()
    verified_at_before = art3.verified_at

    # Re-calling sync_job on already-completed job performs ZERO SQL writes and preserves verified_at.
    _, writes_resync = _capture_sql_writes(lambda: recovery.sync_job(job3, registry=bridge_env.registry))
    assert writes_resync == []
    art3.refresh_from_db()
    assert art3.verified_at == verified_at_before


@pytest.mark.django_db(transaction=True)
def test_partial_production_dispatch_queue_unavailable_and_prewrite_failures_write_nothing(bridge_env, monkeypatch):
    """P1-3 revert-sensitive regression test:
    Partially configured production dispatch (503 queue_unavailable) and all sibling
    pre-write failure modes must execute ZERO SQL writes (no StudioBridgeNonce, no job/intent/
    binding/intake rows, no audit rows) and dispatch ZERO turns or Telegram messages."""
    from django_ergo.conversation.models import ExternalServiceRequest

    from ergonaut.apps.bots.models import (
        StudioBridgeIntent,
        StudioBridgeNonce,
        StudioBridgeQueueBinding,
    )
    from ergonaut.studio_bridge import intake as bridge_intake
    from ergonaut.studio_bridge.config import BridgeError, VerifiedCredential

    bridge_env.auto_drain = False
    client = Client()
    tg_api = bridge_env.bot.plugin("telegram").api

    # Seed one completed job (with artifact) and one unadmitted uncertain job using the fixture adapter.
    r_seed = _submit(client, idempotency_key="p1-3-seed-done")
    assert r_seed.status_code == 201
    seeded_job_id = r_seed.json()["job_id"]
    assert bridge_env.drain() == ["completed"]
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="title-e-ep01-s001"
    )
    r_sync = client.get(f"/api/studio-render-bridge/v1/jobs/{seeded_job_id}", **_bridge_headers())
    assert r_sync.status_code == 200
    artifact_id = r_sync.json()["artifacts"][0]["artifact_id"]

    # Seed an unadmitted uncertain job to verify GET on it also writes nothing on 503 queue_unavailable.
    unadmitted_id = uuid.uuid4()
    unadmitted_body = bridge_intake.build_body(
        issuer="storytime-studio",
        job_id=unadmitted_id,
        intake_project="title-e",
        human_id=LEE_TELEGRAM_ID,
        script_revision=3,
        script_sha256=TEST_SCRIPT_SHA,
        text="unadmitted p1-3 job",
    )
    StudioBridgeJob.objects.create(
        id=unadmitted_id,
        service_id="storytime-studio",
        credential_slot="primary",
        credential_fingerprint=compute_token_sha256(TEST_TOKEN_PRIMARY)[:12],
        idempotency_key="p1-3-unadmitted",
        request_sha256="c" * 64,
        studio_account_id="studio_user:lee",
        mapped_telegram_user_id=LEE_TELEGRAM_ID,
        mapped_role="super_admin",
        policy_version=support.POLICY_VERSION,
        policy_sha256="d" * 64,
        owning_user=bridge_env.lee,
        owning_session=bridge_env.session,
        bot_name="storytime",
        studio_project_id="title-e",
        storytime_project="title-e",
        episode="ep01",
        handoff_id="h-unadmitted",
        script_revision=3,
        script_content_sha256=TEST_SCRIPT_SHA,
        source_job_label=f"studio-bridge:{unadmitted_id}",
        intake_request_id=f"studio-render-bridge:{unadmitted_id}",
        intake_body=unadmitted_body.decode("utf-8"),
        intake_body_sha256=bridge_intake.body_sha256(unadmitted_body),
        status=StudioBridgeJob.Status.UNCERTAIN,
        last_error_code="admission_pending",
        is_fixture=False,
    )

    def _snapshot():
        return {
            "bindings": StudioBridgeQueueBinding.objects.count(),
            "jobs": StudioBridgeJob.objects.count(),
            "intents": StudioBridgeIntent.objects.count(),
            "nonces": StudioBridgeNonce.objects.count(),
            "audits": StudioBridgeAuditEvent.objects.count(),
            "intake": ExternalServiceRequest.objects.count(),
            "dispatched": len(bridge_env.dispatched),
            "tg": len(tg_api.calls),
        }

    def _assert_zero_writes(fn, *, expected_status: int, expected_code: str, label: str):
        before = _snapshot()
        resp, writes = _capture_sql_writes(fn)
        assert resp.status_code == expected_status, f"[{label}] got {resp.status_code}: {resp.content}"
        assert resp.json()["error"]["code"] == expected_code, f"[{label}] got {resp.json()}"
        assert writes == [], f"[{label}] leaked SQL writes: {writes}"
        assert _snapshot() == before, f"[{label}] mutated durable state or sends"

    # 1. Production StorytimeBotQueueAdapter with missing queue tables -> 503 queue_unavailable, 0 writes on ALL paths.
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_ALLOW_FIXTURE_ADAPTER = False
    with override_queue_adapter(StorytimeBotQueueAdapter()):
        _assert_zero_writes(
            lambda: client.get(f"/api/studio-render-bridge/v1/jobs/{seeded_job_id}", **_bridge_headers()),
            expected_status=503,
            expected_code="queue_unavailable",
            label="prod_missing_tables_get_job",
        )
        _assert_zero_writes(
            lambda: client.get(
                "/api/studio-render-bridge/v1/jobs/by-idempotency/p1-3-seed-done",
                **_bridge_headers(),
            ),
            expected_status=503,
            expected_code="queue_unavailable",
            label="prod_missing_tables_get_by_idempotency",
        )
        _assert_zero_writes(
            lambda: client.get(
                f"/api/studio-render-bridge/v1/jobs/{seeded_job_id}/artifacts/{artifact_id}",
                **_bridge_headers(),
            ),
            expected_status=503,
            expected_code="queue_unavailable",
            label="prod_missing_tables_get_artifact",
        )
        _assert_zero_writes(
            lambda: client.get(f"/api/studio-render-bridge/v1/jobs/{unadmitted_id}", **_bridge_headers()),
            expected_status=503,
            expected_code="queue_unavailable",
            label="prod_missing_tables_get_unadmitted",
        )
        _assert_zero_writes(
            lambda: _submit(
                client,
                body=_sample_submit_body(
                    intents=[{**_sample_submit_body()["intents"][0], "intent_id": "p1-3-prod-503-shot"}]
                ),
                idempotency_key="p1-3-prod-503-submit",
            ),
            expected_status=503,
            expected_code="queue_unavailable",
            label="prod_missing_tables_post_submit",
        )

        # 2. Bot WITH queue tables registered, WITHOUT required ryan_image_queue_enqueue tool -> 503, 0 writes!
        dummy_table = SimpleNamespace(
            objects=SimpleNamespace(filter=lambda **_kw: SimpleNamespace(order_by=lambda *a: [], first=lambda: None))
        )
        monkeypatch.setattr(bridge_env.bot, "table", lambda _name: dummy_table, raising=False)
        monkeypatch.setattr(bridge_env.bot, "tool_modules", (), raising=False)
        _assert_zero_writes(
            lambda: _submit(
                client,
                body=_sample_submit_body(
                    intents=[{**_sample_submit_body()["intents"][0], "intent_id": "p1-3-no-tools-shot"}]
                ),
                idempotency_key="p1-3-no-tools-submit",
            ),
            expected_status=503,
            expected_code="queue_unavailable",
            label="prod_missing_queue_tool_post_submit",
        )
    monkeypatch.undo()
    bridge_env.settings.STORYTIME_RENDER_BRIDGE_ALLOW_FIXTURE_ADAPTER = True

    # 3. Dynamic read_status 503 and artifact_root 503 on GET commit ZERO StudioBridgeNonce rows!
    monkeypatch.setattr(
        bridge_env.adapter,
        "read_status",
        lambda *_a, **_kw: (_ for _ in ()).throw(BridgeError(503, "queue_unavailable", "queue temporarily down")),
    )
    _assert_zero_writes(
        lambda: client.get(f"/api/studio-render-bridge/v1/jobs/{seeded_job_id}", **_bridge_headers()),
        expected_status=503,
        expected_code="queue_unavailable",
        label="dynamic_read_status_503_get",
    )
    monkeypatch.undo()

    monkeypatch.setattr(
        bridge_env.adapter,
        "artifact_root",
        lambda *_a, **_kw: (_ for _ in ()).throw(BridgeError(503, "artifact_root_unavailable", "root missing")),
    )
    _assert_zero_writes(
        lambda: client.get(f"/api/studio-render-bridge/v1/jobs/{seeded_job_id}", **_bridge_headers()),
        expected_status=503,
        expected_code="artifact_root_unavailable",
        label="dynamic_artifact_root_503_get",
    )
    monkeypatch.undo()

    # 4. Non-ASCII fingerprint on VerifiedCredential fails closed with BridgeError(401) rather than TypeError.
    primary_digest = compute_token_sha256(TEST_TOKEN_PRIMARY)
    with pytest.raises(BridgeError) as exc_non_ascii:
        bridge_intake.verified_key_id(
            VerifiedCredential(
                service_id="storytime-studio",
                slot="primary",
                fingerprint="🔥" * 6,
                verified_digest=primary_digest,
            )
        )
    assert exc_non_ascii.value.status_code == 401
    assert exc_non_ascii.value.code == "unauthorized"


def _pg_url_from_connection() -> str:
    from django.db import connection

    db_cfg = connection.settings_dict
    pg_host = db_cfg["HOST"]
    pg_port = db_cfg.get("PORT") or ""
    pg_user = db_cfg["USER"]
    pg_pass = db_cfg.get("PASSWORD") or ""
    pg_name = db_cfg["NAME"]
    if pg_host.startswith("/"):
        return f"postgresql://{pg_user}:{pg_pass}@/{pg_name}?host={pg_host}"
    return f"postgresql://{pg_user}:{pg_pass}@{pg_host}:{pg_port or 5432}/{pg_name}"


def _pg_advisory_lock_pids(lock_key: int) -> list[int]:
    from django.db import connection

    with connection.cursor() as cur:
        cur.execute(
            "SELECT pid FROM pg_locks "
            "WHERE locktype = 'advisory' AND granted = true "
            "AND ((classid::bigint << 32) | (objid::bigint & 4294967295)) = %s",
            [lock_key],
        )
        return [row[0] for row in cur.fetchall()]


def _open_real_redis_for_test():
    """Return a real disposable Redis client (from env or ephemeral local redis-server), or None."""
    import os
    import shutil
    import socket
    import subprocess
    import tempfile
    import time

    import redis as redis_lib

    url = os.environ.get("ERGO_TEST_REDIS_URL") or os.environ.get("ERGO_REVIEW_REDIS_URL")
    if url:
        client = redis_lib.Redis.from_url(url, socket_connect_timeout=3, socket_timeout=3)
        assert client.ping() is True
        return client, url, None

    binary = shutil.which("redis-server")
    if not binary:
        return None, None, None

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    tmpdir = tempfile.mkdtemp(prefix="ergonaut-redis-test-")
    proc = subprocess.Popen(
        [binary, "--bind", "127.0.0.1", "--port", str(port), "--save", "", "--appendonly", "no", "--dir", tmpdir],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"redis://127.0.0.1:{port}/0"
    client = redis_lib.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
    for _ in range(40):
        try:
            if client.ping():
                return client, url, (proc, tmpdir)
        except Exception:
            time.sleep(0.05)
    proc.terminate()
    proc.wait(timeout=5)
    shutil.rmtree(tmpdir, ignore_errors=True)
    raise AssertionError("Failed to start disposable local redis-server for test")


@pytest.mark.django_db(transaction=True)
def test_sweep_lock_redis_nx_none_contention_owner_release_and_unreachable_fallback(bridge_env, monkeypatch):
    """P1-1 regression test (always runs without needing an external Redis daemon):
    1) redis-py returns None (not False) when SET NX contends: _sweep_lock() MUST yield False
       and MUST NOT fall through to PostgreSQL pg_try_advisory_lock or touch the holder's key.
    2) Atomic SET passes nx=True and ex=SWEEP_LOCK_TTL_SECONDS in a single call.
    3) Release uses owner-token compare-and-delete (Lua eval or get+delete) and never deletes
       another owner's token.
    4) Unreachable Redis (dead TCP port with real redis.Redis) falls back to PG advisory lock
       with zero duplicate processing and no permanent blockage."""
    import socket
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import redis as redis_lib
    from django.db import close_old_connections, connection

    from ergonaut.apps.bots import tasks
    from ergonaut.studio_bridge import recovery

    class _RedisPyFaithfulFake:
        """Exact redis-py semantics: SET NX returns True on acquire and None (never False) on contention."""

        def __init__(self):
            self.store: dict[str, bytes] = {}
            self.set_calls: list[dict] = []
            self.eval_calls: list[tuple] = []
            self._lock = threading.Lock()

        def get(self, key: str):
            with self._lock:
                return self.store.get(key)

        def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
            with self._lock:
                self.set_calls.append({"key": key, "value": value, "ex": ex, "nx": nx})
                if nx and key in self.store:
                    return None  # Real redis-py returns None on NX contention!
                self.store[key] = value.encode("utf-8") if isinstance(value, str) else value
                return True

        def eval(self, script: str, numkeys: int, *keys_and_args):
            with self._lock:
                self.eval_calls.append((script, numkeys, keys_and_args))
                key, token = keys_and_args[0], keys_and_args[1]
                expected = token.encode("utf-8") if isinstance(token, str) else token
                if self.store.get(key) == expected:
                    del self.store[key]
                    return 1
                return 0

        def delete(self, key: str):
            with self._lock:
                return 1 if self.store.pop(key, None) is not None else 0

    fake_r = _RedisPyFaithfulFake()
    monkeypatch.setattr(tasks, "redis_client", lambda: fake_r)

    # 1. Simulate Worker A holding the Redis lock; confirm SET NX returns None.
    assert fake_r.set(recovery.SWEEP_LOCK_KEY, "worker-a-owner-token", ex=55, nx=True) is True
    assert fake_r.set(recovery.SWEEP_LOCK_KEY, "probe", ex=55, nx=True) is None

    # Spy on connection.copy() / pg_try_advisory_lock to prove Worker B short-circuits before PG!
    pg_copy_calls = 0
    pg_queries: list[str] = []
    db_wrapper_cls = type(connections["default"])
    orig_copy = db_wrapper_cls.copy

    def _spy_copy(self, *a, **kw):
        nonlocal pg_copy_calls
        pg_copy_calls += 1
        return orig_copy(self, *a, **kw)

    def _sql_spy(execute, sql, params, many, context):
        if "pg_try_advisory_lock" in (sql or ""):
            pg_queries.append(sql)
        return execute(sql, params, many, context)

    with monkeypatch.context() as mp:
        mp.setattr(db_wrapper_cls, "copy", _spy_copy)
        with connection.execute_wrapper(_sql_spy), recovery._sweep_lock() as worker_b_acquired:
            assert worker_b_acquired is False
    assert pg_copy_calls == 0
    assert pg_queries == []
    assert fake_r.get(recovery.SWEEP_LOCK_KEY) == b"worker-a-owner-token"

    # 2. Atomic SET NX EX + owner-only Lua release (must not clobber a different owner's token).
    fake_r.delete(recovery.SWEEP_LOCK_KEY)
    fake_r.set_calls.clear()
    fake_r.eval_calls.clear()
    with recovery._sweep_lock() as acquired:
        assert acquired is True
        assert fake_r.set_calls[-1]["nx"] is True
        assert fake_r.set_calls[-1]["ex"] == recovery.SWEEP_LOCK_TTL_SECONDS
        fake_r.store[recovery.SWEEP_LOCK_KEY] = b"different-owner-token"
    assert len(fake_r.eval_calls) == 1
    assert fake_r.get(recovery.SWEEP_LOCK_KEY) == b"different-owner-token"
    fake_r.delete(recovery.SWEEP_LOCK_KEY)

    # 3. Normal acquire + release deletes own token cleanly via Lua.
    with recovery._sweep_lock() as acquired:
        assert acquired is True
        assert fake_r.get(recovery.SWEEP_LOCK_KEY) is not None
    assert fake_r.get(recovery.SWEEP_LOCK_KEY) is None

    # 4. Unreachable real redis.Redis (dead local TCP port) falls back to PG advisory lock,
    #    prevents double processing across concurrent threads, and never blocks later sweeps.
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()
    dead_redis = redis_lib.Redis(host="127.0.0.1", port=dead_port, socket_connect_timeout=0.2, socket_timeout=0.2)
    monkeypatch.setattr(tasks, "redis_client", lambda: dead_redis)
    tasks._RECOVERY_CURSORS.clear()

    body = _sample_submit_body(intents=[{**_sample_submit_body()["intents"][0], "intent_id": "p1-1-dead-redis-shot"}])
    r = _submit(Client(), body=body, idempotency_key="p1-1-dead-redis-job")
    assert r.status_code == 201
    bridge_env.adapter.complete_intent_with_synthetic_png(
        project="title-e", episode="ep01", intent_id="p1-1-dead-redis-shot"
    )
    reads_before = bridge_env.adapter.status_reads
    barrier = threading.Barrier(4)

    def _sweep_worker(_i: int) -> int:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=10)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_sweep_worker, range(4)))
    assert sum(results) == 1
    assert bridge_env.adapter.status_reads - reads_before == 1
    assert _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) == []


@pytest.mark.django_db(transaction=True)
def test_sweep_lock_real_redis_contention_expiry_flush_and_multiprocess(bridge_env, monkeypatch):
    """P1-1 real Redis 7 integration test:
    Verifies against a real disposable Redis server:
    1) SET NX returns None on contention and _sweep_lock() yields False without hitting PostgreSQL.
    2) Atomic TTL on SET NX EX + owner-only Lua release.
    3) Two+ real threads and two+ real OS processes contending on the same real Redis + PG.
    4) Redis TTL expiry mid-sweep and FLUSHDB mid-sweep never cause double processing or blockage.
    5) Unreachable Redis falls back cleanly and recovers once Redis returns."""
    import os
    import shutil
    import socket
    import subprocess
    import sys
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    import redis as redis_lib
    from django.db import close_old_connections, connection

    from ergonaut.apps.bots import tasks
    from ergonaut.studio_bridge import recovery

    real_r, redis_url, spawned = _open_real_redis_for_test()
    if real_r is None:
        pytest.skip("No disposable real Redis server available (set ERGO_TEST_REDIS_URL or install redis-server)")

    try:
        real_r.flushdb()
        monkeypatch.setattr(tasks, "redis_client", lambda: real_r)
        tasks._RECOVERY_CURSORS.clear()

        # 1. Real redis-py returns None on SET NX contention -> _sweep_lock() MUST yield False
        #    and MUST NOT hit PostgreSQL or clobber the active holder's key!
        assert real_r.set(recovery.SWEEP_LOCK_KEY, "worker-a-real-token", ex=55, nx=True) is True
        assert real_r.set(recovery.SWEEP_LOCK_KEY, "probe", ex=55, nx=True) is None

        pg_queries: list[str] = []

        def _sql_spy(execute, sql, params, many, context):
            if "pg_try_advisory_lock" in (sql or ""):
                pg_queries.append(sql)
            return execute(sql, params, many, context)

        db_wrapper_cls = type(connections["default"])
        orig_copy = db_wrapper_cls.copy
        copy_calls = 0

        def _spy_copy(self, *a, **kw):
            nonlocal copy_calls
            copy_calls += 1
            return orig_copy(self, *a, **kw)

        with monkeypatch.context() as mp:
            mp.setattr(db_wrapper_cls, "copy", _spy_copy)
            with connection.execute_wrapper(_sql_spy), recovery._sweep_lock() as worker_b_acquired:
                assert worker_b_acquired is False
        assert pg_queries == []
        assert copy_calls == 0
        assert real_r.get(recovery.SWEEP_LOCK_KEY) == b"worker-a-real-token"
        real_r.delete(recovery.SWEEP_LOCK_KEY)

        # 2. Atomic TTL + owner-only Lua release on real Redis.
        with recovery._sweep_lock() as acquired:
            assert acquired is True
            assert real_r.get(recovery.SWEEP_LOCK_KEY) is not None
            ttl_now = real_r.ttl(recovery.SWEEP_LOCK_KEY)
            assert 1 <= ttl_now <= recovery.SWEEP_LOCK_TTL_SECONDS
            real_r.set(recovery.SWEEP_LOCK_KEY, "other-owner-live-token", ex=60)
        assert real_r.get(recovery.SWEEP_LOCK_KEY) == b"other-owner-live-token"
        real_r.delete(recovery.SWEEP_LOCK_KEY)

        # Normal release removes own key cleanly.
        with recovery._sweep_lock() as acquired:
            assert acquired is True
            assert real_r.get(recovery.SWEEP_LOCK_KEY) is not None
        assert real_r.get(recovery.SWEEP_LOCK_KEY) is None

        # 3. Real multi-thread contention on sweep_bridge_jobs with real Redis + real PG.
        body = _sample_submit_body(intents=[{**_sample_submit_body()["intents"][0], "intent_id": "real-redis-thr-1"}])
        r = _submit(Client(), body=body, idempotency_key="real-redis-thr-job")
        assert r.status_code == 201
        bridge_env.adapter.complete_intent_with_synthetic_png(
            project="title-e", episode="ep01", intent_id="real-redis-thr-1"
        )
        reads_before = bridge_env.adapter.status_reads
        barrier = threading.Barrier(4)

        def _thr_sweep(_i: int) -> int:
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=10)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=4) as pool:
            res_thr = list(pool.map(_thr_sweep, range(4)))
        assert sum(res_thr) == 1
        assert bridge_env.adapter.status_reads - reads_before == 1
        assert real_r.get(recovery.SWEEP_LOCK_KEY) is None

        # 4. TTL expiry mid-sweep: contender acquires Redis lock, fails PG advisory lock -> yields False,
        #    cleans up its own Redis token, zero duplicate processing.
        monkeypatch.setattr(recovery, "SWEEP_LOCK_TTL_SECONDS", 1)
        entered = threading.Event()
        release_holder = threading.Event()
        contender_out: dict[str, bool] = {}

        def _holder():
            close_old_connections()
            try:
                with recovery._sweep_lock() as acq:
                    assert acq is True
                    entered.set()
                    release_holder.wait(timeout=10)
            finally:
                close_old_connections()

        t_hold = threading.Thread(target=_holder)
        t_hold.start()
        assert entered.wait(timeout=5)
        time.sleep(1.3)
        assert real_r.get(recovery.SWEEP_LOCK_KEY) is None

        def _contender():
            close_old_connections()
            try:
                with recovery._sweep_lock() as acq:
                    contender_out["acquired"] = acq
            finally:
                close_old_connections()

        t_cont = threading.Thread(target=_contender)
        t_cont.start()
        t_cont.join(timeout=10)
        assert contender_out["acquired"] is False
        assert real_r.get(recovery.SWEEP_LOCK_KEY) is None
        release_holder.set()
        t_hold.join(timeout=10)
        monkeypatch.setattr(recovery, "SWEEP_LOCK_TTL_SECONDS", 55)

        # 5. Redis FLUSHDB mid-sweep: PG advisory lock still serializes contender; no permanent blockage after.
        entered2 = threading.Event()
        release2 = threading.Event()
        contender2_out: dict[str, bool] = {}

        def _holder_flush():
            close_old_connections()
            try:
                with recovery._sweep_lock() as acq:
                    assert acq is True
                    entered2.set()
                    release2.wait(timeout=10)
            finally:
                close_old_connections()

        t_h2 = threading.Thread(target=_holder_flush)
        t_h2.start()
        assert entered2.wait(timeout=5)
        real_r.flushdb()
        assert real_r.get(recovery.SWEEP_LOCK_KEY) is None

        def _contender_flush():
            close_old_connections()
            try:
                with recovery._sweep_lock() as acq:
                    contender2_out["acquired"] = acq
            finally:
                close_old_connections()

        t_c2 = threading.Thread(target=_contender_flush)
        t_c2.start()
        t_c2.join(timeout=10)
        assert contender2_out["acquired"] is False
        release2.set()
        t_h2.join(timeout=10)

        with recovery._sweep_lock() as after_flush:
            assert after_flush is True

        # 6. Redis unreachable -> PG fallback -> recovers cleanly when Redis returns.
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()
        dead_r = redis_lib.Redis(host="127.0.0.1", port=dead_port, socket_connect_timeout=0.2, socket_timeout=0.2)
        monkeypatch.setattr(tasks, "redis_client", lambda: dead_r)
        with recovery._sweep_lock() as dead_acq:
            assert dead_acq is True
        monkeypatch.setattr(tasks, "redis_client", lambda: real_r)
        with recovery._sweep_lock() as recovered_acq:
            assert recovered_acq is True
        assert real_r.get(recovery.SWEEP_LOCK_KEY) is None

        # 7. Real multi-process contention against the SAME real Redis 7 & SAME real PostgreSQL.
        mp_script = """
import json, os, sys, time
import django
os.environ["DJANGO_SETTINGS_MODULE"] = "ergonaut.settings.test_settings"
django.setup()
from ergonaut.studio_bridge import recovery

start_at = float(sys.argv[1])
hold_s = float(sys.argv[2])
now = time.time()
if start_at > now:
    time.sleep(start_at - now)

with recovery._sweep_lock() as acquired:
    if acquired:
        time.sleep(hold_s)
    print(json.dumps({"pid": os.getpid(), "acquired": bool(acquired)}))
"""
        real_r.flushdb()
        start_at = time.time() + 1.0
        proc_env = {
            **os.environ,
            "DATABASE_URL": _pg_url_from_connection(),
            "REDIS_URL": redis_url,
            "ERGO_TEST_ISOLATED": "0",
        }
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", mp_script, str(start_at), "0.8"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=proc_env,
            )
            for _ in range(3)
        ]
        outputs = []
        for proc in procs:
            out, err = proc.communicate(timeout=20)
            assert proc.returncode == 0, f"Child failed (rc={proc.returncode}): {err}"
            outputs.append(json.loads(out.strip().splitlines()[-1]))
        assert sum(1 for item in outputs if item["acquired"]) == 1, f"Expected 1 winner, got {outputs}"
        assert real_r.get(recovery.SWEEP_LOCK_KEY) is None
        assert _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) == []
    finally:
        real_r.flushdb()
        if spawned is not None:
            proc, tmpdir = spawned
            proc.terminate()
            proc.wait(timeout=5)
            shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.mark.django_db(transaction=True)
def test_sweep_lock_pg_advisory_lock_release_on_exceptions_aborted_tx_pooling_crash_and_multiprocess(
    bridge_env, monkeypatch
):
    """P1-2 regression test on real PostgreSQL:
    Proves the dedicated non-pooled PG advisory lock connection is NEVER placed on the shared/pooled
    django.db.connection and is ALWAYS released across:
    1) aborted transactions (DatabaseError inside transaction.atomic());
    2) arbitrary Python exceptions inside the sweep body;
    3) pg_advisory_unlock failure (holder.close() still releases the session lock);
    4) pooled connections (OPTIONS['pool'] configured on django.db.connection);
    5) crashed sweep (SIGKILL of a real OS process holding _sweep_lock());
    6) real multi-thread and multi-process contention on real PostgreSQL without Redis."""
    import os
    import subprocess
    import sys
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from django.db import DatabaseError, close_old_connections, connection, transaction
    from django_ergo.conversation.models import ExternalServiceRequest

    from ergonaut.apps.bots import tasks
    from ergonaut.studio_bridge import recovery

    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    tasks._RECOVERY_CURSORS.clear()

    def _create_ready_job(key: str, intent_id: str) -> StudioBridgeJob:
        if ExternalServiceRequest.objects.exists():
            ExternalServiceRequest.objects.first().session.messages.all().delete()
        body = _sample_submit_body(intents=[{**_sample_submit_body()["intents"][0], "intent_id": intent_id}])
        r = _submit(Client(), body=body, idempotency_key=key)
        assert r.status_code == 201
        bridge_env.adapter.complete_intent_with_synthetic_png(project="title-e", episode="ep01", intent_id=intent_id)
        return StudioBridgeJob.objects.get(idempotency_key=key)

    # 1. Verify lock is held on a DEDICATED PG backend (NOT django.db.connection's backend PID!).
    with connection.cursor() as cur:
        cur.execute("SELECT pg_backend_pid()")
        shared_pid = cur.fetchone()[0]
    with recovery._sweep_lock() as acq:
        assert acq is True
        lock_pids = _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY)
        assert len(lock_pids) == 1
        assert lock_pids[0] != shared_pid
    assert _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) == []

    # 2. Aborted transaction inside transaction.atomic() MUST NOT leak the advisory lock or wedge other workers.
    job_aborted = _create_ready_job("p1-2-aborted-tx", "p1-2-aborted-shot")
    with pytest.raises(DatabaseError), transaction.atomic(), recovery._sweep_lock() as acq:
        assert acq is True
        with connection.cursor() as cur:
            cur.execute("SELECT 1 / 0")
    assert _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) == []

    other_res: list[int] = []

    def _other_worker():
        close_old_connections()
        try:
            other_res.append(recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=10))
        finally:
            close_old_connections()

    t_other = threading.Thread(target=_other_worker)
    t_other.start()
    t_other.join(timeout=10)
    assert other_res == [1]
    job_aborted.refresh_from_db()
    assert job_aborted.status == StudioBridgeJob.Status.COMPLETED

    # 3. Arbitrary Python exception inside sweep body releases lock cleanly.
    with pytest.raises(RuntimeError, match="sweep boom"), recovery._sweep_lock() as acq:
        assert acq is True
        raise RuntimeError("sweep boom")
    assert _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) == []

    # 4. Even if pg_advisory_unlock raises an exception, closing pg_holder releases the lock!
    db_wrapper_cls = type(connections["default"])
    orig_copy = db_wrapper_cls.copy
    holders_seen = []

    def _copy_with_failing_unlock(self, *a, **kw):
        holder = orig_copy(self, *a, **kw)
        holders_seen.append(holder)
        orig_cursor = holder.cursor

        def _failing_unlock_cursor(*ca, **ckw):
            cm = orig_cursor(*ca, **ckw)

            class _ProxyCursor:
                def __enter__(self):
                    self._cur = cm.__enter__()
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return cm.__exit__(exc_type, exc, tb)

                def execute(self, sql, params=None):
                    if "pg_advisory_unlock" in sql:
                        raise DatabaseError("simulated unlock failure")
                    return self._cur.execute(sql, params)

                def fetchone(self):
                    return self._cur.fetchone()

            return _ProxyCursor()

        holder.cursor = _failing_unlock_cursor
        return holder

    with monkeypatch.context() as mp:
        mp.setattr(db_wrapper_cls, "copy", _copy_with_failing_unlock)
        with recovery._sweep_lock() as acq:
            assert acq is True
    assert len(holders_seen) == 1
    assert holders_seen[0].connection is None  # Dedicated holder connection was closed in finally!

    # Wait briefly for PostgreSQL backend termination after close() if needed; lock MUST clear!
    deadline = time.monotonic() + 5.0
    while _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) == []

    # 5. Pooled connection settings & CONN_MAX_AGE (and live psycopg_pool.ConnectionPool when available):
    #    pg_holder strips OPTIONS["pool"] & CONN_MAX_AGE, never joins the pool, and leaves zero
    #    advisory locks on any pooled backend.
    import importlib.util

    orig_options = dict(connection.settings_dict.get("OPTIONS", {}))
    orig_conn_max_age = connection.settings_dict.get("CONN_MAX_AGE")
    config_holders = []

    def _spy_config_copy(self, *a, **kw):
        holder = orig_copy(self, *a, **kw)
        config_holders.append(holder)
        return holder

    # 5a. Persistent CONN_MAX_AGE > 0 is reset to 0 on pg_holder.
    try:
        connection.settings_dict["CONN_MAX_AGE"] = 60
        with monkeypatch.context() as mp:
            mp.setattr(db_wrapper_cls, "copy", _spy_config_copy)
            with recovery._sweep_lock() as acq:
                assert acq is True
                assert len(config_holders) == 1
                assert config_holders[0].settings_dict["CONN_MAX_AGE"] == 0
                assert config_holders[0].pool is None
        assert config_holders[0].connection is None
    finally:
        connection.settings_dict["CONN_MAX_AGE"] = orig_conn_max_age
    assert _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) == []

    # 5b. OPTIONS["pool"] is stripped on pg_holder (even when CONN_MAX_AGE == 0).
    config_holders.clear()
    try:
        connection.settings_dict["OPTIONS"] = {**orig_options, "pool": {"min_size": 1, "max_size": 2}}
        connection.settings_dict["CONN_MAX_AGE"] = 0
        with monkeypatch.context() as mp:
            mp.setattr(db_wrapper_cls, "copy", _spy_config_copy)
            with recovery._sweep_lock() as acq:
                assert acq is True
                assert len(config_holders) == 1
                assert "pool" not in config_holders[0].settings_dict.get("OPTIONS", {})
                assert config_holders[0].settings_dict["CONN_MAX_AGE"] == 0
                assert config_holders[0].pool is None
        assert config_holders[0].connection is None
    finally:
        connection.settings_dict["OPTIONS"] = orig_options
        connection.settings_dict["CONN_MAX_AGE"] = orig_conn_max_age
    assert _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) == []

    # 5c. Live psycopg_pool.ConnectionPool on recovery.connection when psycopg_pool is installed.
    if importlib.util.find_spec("psycopg_pool") is not None:
        pooled_conn = orig_copy(connections["default"])
        pooled_conn.settings_dict["OPTIONS"] = {
            **dict(pooled_conn.settings_dict.get("OPTIONS", {})),
            "pool": {"min_size": 1, "max_size": 2},
        }
        pooled_conn.settings_dict["CONN_MAX_AGE"] = 0
        pooled_holders = []

        def _spy_pooled_copy(self, *a, **kw):
            holder = orig_copy(self, *a, **kw)
            pooled_holders.append(holder)
            return holder

        try:
            with pooled_conn.cursor() as cur:
                cur.execute("SELECT pg_backend_pid()")
                pooled_backend_pid = cur.fetchone()[0]
            assert pooled_conn.pool is not None

            with monkeypatch.context() as mp:
                mp.setattr(db_wrapper_cls, "copy", _spy_pooled_copy)
                mp.setattr(recovery, "connection", pooled_conn)
                with recovery._sweep_lock() as acq:
                    assert acq is True
                    assert len(pooled_holders) == 1
                    assert "pool" not in pooled_holders[0].settings_dict.get("OPTIONS", {})
                    assert pooled_holders[0].settings_dict["CONN_MAX_AGE"] == 0
                    assert pooled_holders[0].pool is None
                    lock_pids_pooled = _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY)
                    assert len(lock_pids_pooled) == 1
                    assert lock_pids_pooled[0] != pooled_backend_pid
            assert pooled_holders[0].connection is None
            assert _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) == []
        finally:
            pooled_conn.close()
            pooled_conn.close_pool()

    # 6. Crashed sweep (SIGKILL of a real OS subprocess holding _sweep_lock()):
    #    PostgreSQL releases the advisory lock when the crashed child's socket closes -> recovery continues!
    crash_script = """
import os, sys, time
import django
os.environ["DJANGO_SETTINGS_MODULE"] = "ergonaut.settings.test_settings"
django.setup()
from ergonaut.studio_bridge import recovery

with recovery._sweep_lock() as acquired:
    assert acquired is True
    print("LOCK_HELD", flush=True)
    time.sleep(60)
"""
    proc_env = {
        **os.environ,
        "DATABASE_URL": _pg_url_from_connection(),
        "ERGO_TEST_ISOLATED": "0",
    }
    proc_env.pop("REDIS_URL", None)
    crash_proc = subprocess.Popen(
        [sys.executable, "-c", crash_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=proc_env,
    )
    try:
        ready_line = crash_proc.stdout.readline().strip()
        assert ready_line == "LOCK_HELD", f"Unexpected child output: {ready_line!r}, err={crash_proc.stderr.read()}"
        # While child holds lock, parent MUST NOT acquire!
        with recovery._sweep_lock() as contended:
            assert contended is False
        # Hard crash (SIGKILL) — finally block in child CANNOT run!
        crash_proc.kill()
        crash_proc.wait(timeout=10)
    finally:
        if crash_proc.poll() is None:
            crash_proc.kill()
            crash_proc.wait(timeout=5)

    deadline = time.monotonic() + 5.0
    while _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) == []

    job_after_crash = _create_ready_job("p1-2-after-crash", "p1-2-after-crash-shot")
    assert recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=10) == 1
    job_after_crash.refresh_from_db()
    assert job_after_crash.status == StudioBridgeJob.Status.COMPLETED

    # 7. Real multi-thread AND multi-process contention on real PostgreSQL (without Redis).
    job_mt = _create_ready_job("p1-2-mt-pg", "p1-2-mt-pg-shot")
    reads_mt = bridge_env.adapter.status_reads
    barrier_mt = threading.Barrier(4)

    def _mt_worker(_i: int) -> int:
        close_old_connections()
        try:
            barrier_mt.wait(timeout=10)
            return recovery.sweep_bridge_jobs(registry=bridge_env.registry, limit=10)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=4) as pool:
        mt_results = list(pool.map(_mt_worker, range(4)))
    assert sum(mt_results) == 1
    assert bridge_env.adapter.status_reads - reads_mt == 1
    job_mt.refresh_from_db()
    assert job_mt.status == StudioBridgeJob.Status.COMPLETED

    mp_pg_script = """
import json, os, sys, time
import django
os.environ["DJANGO_SETTINGS_MODULE"] = "ergonaut.settings.test_settings"
django.setup()
from ergonaut.studio_bridge import recovery

hold_s = float(sys.argv[1])
print("READY", flush=True)
sys.stdin.readline()

with recovery._sweep_lock() as acquired:
    if acquired:
        time.sleep(hold_s)
    print(json.dumps({"pid": os.getpid(), "acquired": bool(acquired)}))
"""
    mp_procs = []
    stderr_files = []
    outputs = {}
    try:
        with selectors.DefaultSelector() as selector:
            for _ in range(4):
                stderr_file = tempfile.TemporaryFile()
                stderr_files.append(stderr_file)
                proc = subprocess.Popen(
                    [sys.executable, "-c", mp_pg_script, "0.8"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=stderr_file,
                    env=proc_env,
                )
                mp_procs.append(proc)
                outputs[proc] = b""
                selector.register(proc.stdout, selectors.EVENT_READ, proc)

            def diagnostics():
                details = []
                for proc, err_file in zip(mp_procs, stderr_files):
                    err_file.flush()
                    err_file.seek(0)
                    details.append(
                        f"pid={proc.pid}, rc={proc.poll()}, stdout={outputs[proc]!r}, stderr={err_file.read()!r}"
                    )
                return "\n".join(details)

            deadline = time.monotonic() + 20
            while selector.get_map():
                remaining = deadline - time.monotonic()
                assert remaining > 0, f"PG children timed out at READY barrier:\n{diagnostics()}"
                events = selector.select(remaining)
                assert events, f"PG children timed out at READY barrier:\n{diagnostics()}"
                for key, _ in events:
                    proc = key.data
                    chunk = os.read(key.fd, 4096)
                    assert chunk, f"PG child exited before READY:\n{diagnostics()}"
                    outputs[proc] += chunk
                    if b"\n" in outputs[proc]:
                        assert outputs[proc].split(b"\n", 1)[0].strip() == b"READY", (
                            f"PG child failed before barrier:\n{diagnostics()}"
                        )
                        selector.unregister(key.fileobj)

        for proc in mp_procs:
            proc.stdin.write(b"GO\n")
            proc.stdin.flush()
        mp_outs = []
        for proc in mp_procs:
            try:
                out, _ = proc.communicate(timeout=20)
            except subprocess.TimeoutExpired as exc:
                outputs[proc] += exc.output or b""
                pytest.fail(f"PG child timed out after GO:\n{diagnostics()}")
            outputs[proc] += out
            assert proc.returncode == 0, f"PG child failed:\n{diagnostics()}"
            try:
                mp_outs.append(json.loads(outputs[proc].strip().splitlines()[-1]))
            except (ValueError, IndexError) as exc:
                pytest.fail(f"Invalid PG child output: {exc}\n{diagnostics()}")
        assert sum(1 for item in mp_outs if item["acquired"]) == 1, (
            f"Expected 1 PG winner, got {mp_outs}\n{diagnostics()}"
        )
    finally:
        for proc in mp_procs:
            if proc.poll() is None:
                proc.terminate()
        for proc in mp_procs:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    pipe.close()
        for stderr_file in stderr_files:
            stderr_file.close()
    assert _pg_advisory_lock_pids(recovery.SWEEP_ADVISORY_LOCK_KEY) == []


def test_preflight_accepts_skill_tool_modules():
    """StorytimeBotQueueAdapter.preflight and _resolve_tool find queue tools in skill_tool_modules too."""
    from ergonaut.studio_bridge.config import BridgeError

    adapter = StorytimeBotQueueAdapter()

    def _dummy_fn(*_a, **_kw):
        return {}

    skill_bot = SimpleNamespace(
        table=lambda _n: SimpleNamespace(),
        tool_modules=(),
        skill_tool_modules={
            "image_queue": SimpleNamespace(
                tools=[
                    SimpleNamespace(name="ryan_image_queue_enqueue", function=_dummy_fn),
                    SimpleNamespace(name="ryan_image_queue_authorize_free", function=_dummy_fn),
                ]
            )
        },
    )
    adapter.preflight(skill_bot, required_tools=("ryan_image_queue_enqueue", "ryan_image_queue_authorize_free"))
    assert adapter._resolve_tool(SimpleNamespace(bot=skill_bot), "ryan_image_queue_enqueue") is _dummy_fn
    with pytest.raises(BridgeError) as exc_missing:
        adapter.preflight(skill_bot, required_tools=("ryan_image_queue_auto",))
    assert exc_missing.value.status_code == 503
    assert exc_missing.value.code == "queue_unavailable"
    with pytest.raises(BridgeError) as exc_disallowed:
        adapter.preflight(skill_bot, required_tools=("paid_tool",))
    assert exc_disallowed.value.status_code == 403
    assert exc_disallowed.value.code == "tool_not_allowed"


def test_project_kind_policy_defaults_and_hard_limits():
    from ergonaut.studio_bridge.config import _parse_project_binding

    raw = {"storytime_project": "title-e", "allowed_episodes": ["ep01"], "free_route_only": True}
    default = _parse_project_binding("title-e", raw)
    assert default.allowed_kinds == {"image"}
    assert default.max_intents_by_kind == {"image": 500, "video": 4, "speech": 8}
    assert default.max_video_seconds == 5
    assert default.max_speech_chars == 2000

    opted_in = _parse_project_binding(
        "title-e",
        {
            **raw,
            "allowed_kinds": ["image", "video", "speech"],
            "max_intents_by_kind": {"video": 2},
            "max_speech_chars": 500,
        },
    )
    assert opted_in.allowed_kinds == {"image", "video", "speech"}
    assert opted_in.max_intents_by_kind["video"] == 2
    assert opted_in.max_speech_chars == 500

    for invalid in (
        {"allowed_kinds": ["image", "unknown"]},
        {"allowed_kinds": ["image", "image"]},
        {"max_intents_by_kind": {"video": 5}},
        {"max_intents_by_kind": {"speech": True}},
        {"max_video_seconds": 6},
        {"max_speech_chars": 2001},
    ):
        with pytest.raises(BridgeError):
            _parse_project_binding("title-e", {**raw, **invalid})
