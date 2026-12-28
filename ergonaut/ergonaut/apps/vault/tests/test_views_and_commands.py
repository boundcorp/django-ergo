"""Tests for /vault/ human-only HTTPS views and vault_unlock/vault_lock commands."""

from __future__ import annotations

import logging
import re
import types

import pytest
from django.core.management import CommandError, call_command
from django.test import Client
from django.urls import reverse

from ergonaut.apps.bots import tasks as bot_tasks
from ergonaut.apps.users.factories import SuperUserFactory, UserFactory
from ergonaut.apps.vault import views as vault_views
from ergonaut.apps.vault.store import VaultStore
from ergonaut.apps.vault.tests.conftest import FakeRedis, write_fake_bw

OWNER = "lee@example.test"


@pytest.fixture
def vault_env(monkeypatch, settings, tmp_path):
    fake_redis = FakeRedis()
    monkeypatch.setattr(bot_tasks, "redis_client", lambda: fake_redis)
    monkeypatch.setenv("BW_CLIENTID", "synthetic-client-id")
    monkeypatch.setenv("BW_CLIENTSECRET", "synthetic-client-secret")
    monkeypatch.setenv("VAULTWARDEN_URL", "https://vault.example.test")

    bw_bin, trace_path = write_fake_bw(tmp_path, session_token="synthetic-view-session-secret")
    appdata = tmp_path / "web-appdata"
    settings.VAULT_BW_APPDATA_DIR = str(appdata)
    settings.VAULT_BW_BIN = str(bw_bin)

    personal_bot = types.SimpleNamespace(
        name="personal",
        definition=types.SimpleNamespace(private=True, allowed_users=[OWNER]),
    )
    monkeypatch.setattr(vault_views, "get_personal_bot", lambda: personal_bot)
    return types.SimpleNamespace(
        redis=fake_redis,
        bot=personal_bot,
        bw_bin=bw_bin,
        trace_path=trace_path,
        appdata=appdata,
    )


@pytest.fixture
def owner_client(db, client):
    user = UserFactory(email=OWNER)
    client.force_login(user)
    return user, client


def test_unauthenticated_redirects_to_login_with_headers(db, client, vault_env):
    for method, url in (
        ("get", reverse("vault-index")),
        ("post", reverse("vault-unlock")),
        ("post", reverse("vault-lock")),
    ):
        response = getattr(client, method)(url)
        assert response.status_code == 302
        assert response["Location"].startswith("/login?next=")
        assert response["Cache-Control"] == "no-store"
        assert response["Referrer-Policy"] == "same-origin"
        assert response["X-Frame-Options"] == "DENY"


def test_unauthorized_user_gets_404_identical_to_missing_bot(db, client, vault_env, monkeypatch):
    outsider = UserFactory(email="other@example.test", is_staff=True)
    client.force_login(outsider)
    for url in (reverse("vault-index"),):
        assert client.get(url).status_code == 404
    for url in (reverse("vault-unlock"), reverse("vault-lock")):
        assert client.post(url, {"master_password": "x"}).status_code == 404

    # Missing personal bot returns identical 404 even for superuser
    client.force_login(SuperUserFactory())
    monkeypatch.setattr(vault_views, "get_personal_bot", lambda: None)
    assert client.get(reverse("vault-index")).status_code == 404


def test_superuser_and_authorized_user_get_200_with_ttl_options(db, client, owner_client, vault_env):
    _, auth_client = owner_client
    resp = auth_client.get(reverse("vault-index"))
    assert resp.status_code == 200
    assert resp["Cache-Control"] == "no-store"
    assert resp["Referrer-Policy"] == "same-origin"
    assert resp["X-Frame-Options"] == "DENY"
    body = resp.content.decode()
    assert '<meta name="referrer" content="same-origin">' in body
    for ttl in ("1800", "3600", "7200", "14400", "28800"):
        assert f'value="{ttl}"' in body
    assert re.search(r'<option value="7200"\s+selected>', body)

    su_client = Client()
    su_client.force_login(SuperUserFactory())
    assert su_client.get(reverse("vault-index")).status_code == 200


def test_get_rejected_on_unlock_and_lock(owner_client, vault_env):
    _, auth_client = owner_client
    for url in (reverse("vault-unlock"), reverse("vault-lock")):
        resp = auth_client.get(url)
        assert resp.status_code == 405
        assert resp["Cache-Control"] == "no-store"
        assert resp["Referrer-Policy"] == "same-origin"
        assert resp["X-Frame-Options"] == "DENY"


def test_csrf_and_same_origin_enforced(db, vault_env):
    strict = Client(enforce_csrf_checks=True)
    user = UserFactory(email=OWNER)
    strict.force_login(user)

    # Missing CSRF token -> 403
    assert strict.post(reverse("vault-unlock"), {"master_password": "synthetic-pw"}).status_code == 403
    assert strict.post(reverse("vault-lock")).status_code == 403

    # Fetch CSRF token from GET /vault/
    page = strict.get(reverse("vault-index"), secure=True)
    token = re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', page.content).group(1).decode()

    # Origin: null -> 403
    assert (
        strict.post(
            reverse("vault-unlock"),
            {"master_password": "synthetic-pw", "ttl_seconds": "7200", "csrfmiddlewaretoken": token},
            secure=True,
            headers={"Origin": "null"},
        ).status_code
        == 403
    )

    # Cross-origin -> 403
    assert (
        strict.post(
            reverse("vault-unlock"),
            {"master_password": "synthetic-pw", "ttl_seconds": "7200", "csrfmiddlewaretoken": token},
            secure=True,
            headers={"Origin": "https://evil.example.test"},
        ).status_code
        == 403
    )

    # Same-origin with CSRF -> 302 unlock succeeds
    ok = strict.post(
        reverse("vault-unlock"),
        {"master_password": "synthetic-pw", "ttl_seconds": "3600", "csrfmiddlewaretoken": token},
        secure=True,
        headers={"Origin": "https://testserver"},
    )
    assert ok.status_code == 302 and ok["Location"] == reverse("vault-index")
    assert VaultStore(redis_client=vault_env.redis).get_session() == "synthetic-view-session-secret"


def test_https_csrf_post_rejects_null_origin_and_allows_same_origin(db, vault_env):
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(UserFactory(email=OWNER))

    page = strict.get(reverse("vault-index"), secure=True)
    assert page.status_code == 200
    assert page["Referrer-Policy"] == "same-origin"
    assert b'<meta name="referrer" content="same-origin">' in page.content
    token = re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', page.content).group(1).decode()

    unlock_form = {"master_password": "synthetic-pw", "ttl_seconds": "3600", "csrfmiddlewaretoken": token}
    assert strict.post(reverse("vault-unlock"), unlock_form, secure=True, headers={"Origin": "null"}).status_code == 403
    assert VaultStore(redis_client=vault_env.redis).get_session() is None

    unlock_ok = strict.post(reverse("vault-unlock"), unlock_form, secure=True, headers={"Origin": "https://testserver"})
    assert unlock_ok.status_code == 302 and unlock_ok["Location"] == reverse("vault-index")
    assert VaultStore(redis_client=vault_env.redis).get_session() == "synthetic-view-session-secret"

    # Re-fetch page while unlocked to grab the lock form CSRF token
    unlocked_page = strict.get(reverse("vault-index"), secure=True)
    lock_token = re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', unlocked_page.content).group(1).decode()
    lock_form = {"csrfmiddlewaretoken": lock_token}

    assert strict.post(reverse("vault-lock"), lock_form, secure=True, headers={"Origin": "null"}).status_code == 403
    assert VaultStore(redis_client=vault_env.redis).get_session() == "synthetic-view-session-secret"

    lock_ok = strict.post(reverse("vault-lock"), lock_form, secure=True, headers={"Origin": "https://testserver"})
    assert lock_ok.status_code == 302 and lock_ok["Location"] == reverse("vault-index")
    assert VaultStore(redis_client=vault_env.redis).get_session() is None


def test_unlock_and_lock_flow_never_leaks_secrets(owner_client, vault_env, caplog):
    caplog.set_level(logging.DEBUG)
    _, auth_client = owner_client
    master_pw = "synthetic-web-master-pw-secret"

    resp = auth_client.post(
        reverse("vault-unlock"),
        {"master_password": master_pw, "ttl_seconds": "7200"},
    )
    assert resp.status_code == 302
    assert resp["Location"] == reverse("vault-index")
    assert resp["Cache-Control"] == "no-store"
    assert resp["Referrer-Policy"] == "same-origin"
    assert resp["X-Frame-Options"] == "DENY"

    page = auth_client.get(reverse("vault-index"))
    body = page.content.decode()
    assert "Unlocked" in body
    assert "Vaultwarden unlocked." in body
    for secret in (master_pw, "synthetic-view-session-secret", "synthetic-client-secret"):
        assert secret not in body
        assert secret not in caplog.text
        assert secret not in str(dict(auth_client.session.items()))

    lock_resp = auth_client.post(reverse("vault-lock"))
    assert lock_resp.status_code == 302
    assert VaultStore(redis_client=vault_env.redis).get_session() is None
    locked_page = auth_client.get(reverse("vault-index")).content.decode()
    assert "Vaultwarden locked." in locked_page


@pytest.mark.parametrize(
    "bad_password",
    [
        "synthetic-secret-part1\nsynthetic-secret-part2",
        "synthetic-secret-part1\rsynthetic-secret-part2",
    ],
)
def test_unlock_view_rejects_newline_password_without_500_or_leak(owner_client, vault_env, caplog, bad_password):
    caplog.set_level(logging.DEBUG)
    _, auth_client = owner_client

    resp = auth_client.post(
        reverse("vault-unlock"),
        {"master_password": bad_password, "ttl_seconds": "7200"},
    )
    assert resp.status_code == 302
    assert resp["Location"] == reverse("vault-index")
    assert resp["Cache-Control"] == "no-store"
    assert resp["Referrer-Policy"] == "same-origin"
    assert resp["X-Frame-Options"] == "DENY"
    assert VaultStore(redis_client=vault_env.redis).get_session() is None

    page = auth_client.get(reverse("vault-index"))
    assert page.status_code == 200
    body = page.content.decode()
    assert vault_views.REASONS["unlock_failed"] in body
    assert vault_views.REASONS["unlocked"] not in body
    assert "ValueError" in caplog.text

    for leaked in (bad_password, "synthetic-secret-part1", "synthetic-secret-part2"):
        assert leaked not in resp.content.decode()
        assert leaked not in body
        assert leaked not in caplog.text
        assert leaked not in str(dict(auth_client.session.items()))


def test_management_commands_vault_unlock_and_vault_lock(vault_env, monkeypatch, capsys):
    from ergonaut.apps.vault.management.commands import vault_unlock as cmd_mod

    # Ensure there is no --password flag on vault_unlock
    parser = cmd_mod.Command().create_parser("manage.py", "vault_unlock")
    option_strings = {opt for action in parser._actions for opt in action.option_strings}
    assert "--password" not in option_strings

    # Out-of-range TTL rejected before prompting
    with pytest.raises(CommandError, match="--ttl"):
        call_command("vault_unlock", "--ttl=60")
    with pytest.raises(CommandError, match="--ttl"):
        call_command("vault_unlock", "--ttl=99999")

    master_pw = "synthetic-cli-master-pw"
    prompts = []
    monkeypatch.setattr("getpass.getpass", lambda prompt="": prompts.append(prompt) or master_pw)

    call_command("vault_unlock", "--ttl=3600")
    out = capsys.readouterr().out
    assert prompts == ["Vaultwarden master password: "]
    assert "Vaultwarden unlocked until" in out
    assert master_pw not in out
    assert "synthetic-view-session-secret" not in out
    assert VaultStore(redis_client=vault_env.redis).get_session() == "synthetic-view-session-secret"

    call_command("vault_lock")
    lock_out = capsys.readouterr().out
    assert "Vaultwarden locked." in lock_out
    assert VaultStore(redis_client=vault_env.redis).get_session() is None
