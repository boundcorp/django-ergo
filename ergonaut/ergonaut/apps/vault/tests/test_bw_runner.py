"""Tests for secret-safe bw_runner, flock serialization, and cross-pod portability."""

from __future__ import annotations

import json
import logging
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ergonaut.apps.vault import bw_runner
from ergonaut.apps.vault.exceptions import VaultCommandError, VaultLockedError, VaultNotConfiguredError
from ergonaut.apps.vault.store import VaultStore
from ergonaut.apps.vault.tests.conftest import FakeRedis, write_fake_bw


@pytest.fixture
def env_creds(monkeypatch):
    monkeypatch.setenv("BW_CLIENTID", "synthetic-bw-client-id")
    monkeypatch.setenv("BW_CLIENTSECRET", "synthetic-bw-client-secret")
    monkeypatch.setenv("VAULTWARDEN_URL", "https://vault.example.test")


def test_unlock_creates_0700_appdata_pipes_stdin_and_isolates_env(tmp_path, env_creds, caplog):
    caplog.set_level(logging.DEBUG)
    redis = FakeRedis()
    store = VaultStore(redis_client=redis, secret_key="synthetic-secret-key")
    bw_bin, trace_path = write_fake_bw(tmp_path, session_token="synthetic-session-abc")
    appdata = tmp_path / "pod1-appdata"
    # Pre-create with overly broad permissions to verify tightening to 0700.
    appdata.mkdir(mode=0o755)
    appdata.chmod(0o755)

    master_pw = "synthetic-master-password-999"
    status = bw_runner.unlock_with_master_password(
        master_pw,
        ttl_seconds=3600,
        unlocked_by="lee@example.test",
        store=store,
        appdata_dir=appdata,
        bw_bin=str(bw_bin),
    )
    assert status["unlocked"] is True
    assert status["ttl_seconds"] == 3600
    assert stat.S_IMODE(appdata.stat().st_mode) == 0o700
    assert (appdata / ".bw.lock").exists()
    assert (appdata / "data.json").exists()
    assert (appdata / ".session_id").exists()
    assert stat.S_IMODE((appdata / "data.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((appdata / ".session_id").stat().st_mode) == 0o600
    assert not list(appdata.glob(".bw-unlock-*"))
    assert "__PROTECTED__userKey" in json.loads((appdata / "data.json").read_text(encoding="utf-8"))

    traces = [json.loads(line) for line in trace_path.read_text().splitlines()]
    # Expected sequence: config server -> login --apikey -> unlock (temp dir) -> sync (appdata)
    assert [t["args"][:2] for t in traces] == [
        ["config", "server"],
        ["login", "--apikey"],
        ["unlock", "--raw"],
        ["sync"],
    ]
    for entry in traces:
        assert entry["nointeraction"] is True
        assert master_pw not in json.dumps(entry["args"])
        if entry["args"] == ["login", "--apikey"]:
            assert entry["has_clientid"] is True and entry["has_clientsecret"] is True
        else:
            assert entry["has_clientid"] is False and entry["has_clientsecret"] is False
        if entry["args"] == ["sync"]:
            assert entry["appdata"] == str(appdata)
            assert entry["has_session"] is True and entry["session_matches"] is True
        else:
            assert Path(entry["appdata"]).parent == appdata
            assert entry["has_session"] is False

    # Master password was sent via stdin to unlock --raw --passwordfile /dev/stdin
    unlock_trace = traces[2]
    assert unlock_trace["args"] == ["unlock", "--raw", "--passwordfile", "/dev/stdin"]
    assert unlock_trace["stdin_len"] == len(master_pw) + 1

    assert master_pw not in caplog.text
    assert "synthetic-session-abc" not in caplog.text
    assert "synthetic-bw-client-secret" not in caplog.text


@pytest.mark.parametrize("bad_password", ["pw\nextra", "pw\rextra", "pw\r\n"])
def test_unlock_rejects_newline_master_passwords(tmp_path, env_creds, bad_password):
    redis = FakeRedis()
    store = VaultStore(redis_client=redis, secret_key="synthetic-secret-key")
    bw_bin, _ = write_fake_bw(tmp_path)
    with pytest.raises(ValueError, match="newline"):
        bw_runner.unlock_with_master_password(
            bad_password,
            store=store,
            appdata_dir=tmp_path / "appdata",
            bw_bin=str(bw_bin),
        )


def test_cross_pod_portability_two_fresh_appdata_dirs_share_redis(tmp_path, env_creds):
    """Pod 1 unlocks into Redis; Pod 2 with a fresh empty appdata dir hydrates data.json and operates."""
    redis = FakeRedis()
    store_pod1 = VaultStore(redis_client=redis, secret_key="shared-cluster-secret-key")
    store_pod2 = VaultStore(redis_client=redis, secret_key="shared-cluster-secret-key")
    bw_bin, trace_path = write_fake_bw(tmp_path, session_token="synthetic-cross-pod-session")

    appdata_a = tmp_path / "pod1-appdata"
    appdata_b = tmp_path / "pod2-appdata"

    # Pod 1 unlocks
    bw_runner.unlock_with_master_password(
        "synthetic-master-pw",
        ttl_seconds=7200,
        unlocked_by="lee@example.test",
        store=store_pod1,
        appdata_dir=appdata_a,
        bw_bin=str(bw_bin),
    )

    # Pod 2 starts with a completely fresh empty appdata directory
    assert not appdata_b.exists()
    items = bw_runner.list_items(
        search="Acme",
        store=store_pod2,
        appdata_dir=appdata_b,
        bw_bin=str(bw_bin),
    )
    assert len(items) == 1
    assert items[0]["name"] == "Acme Corp"
    assert items[0]["has_password"] is True
    assert items[0]["has_totp"] is True
    assert "password" not in items[0]["login"]
    assert "totp" not in items[0]["login"]
    assert "synthetic-item-password-secret" not in json.dumps(items)
    assert "synthetic-hidden-pin" not in json.dumps(items)

    # Pod 2 wrote data.json and .session_id with 0600 permissions
    assert stat.S_IMODE((appdata_b / "data.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((appdata_b / ".session_id").stat().st_mode) == 0o600

    # Verify Pod 2 hydrated data.json and synced directly without re-running login --apikey
    pod2_traces = [
        json.loads(line)
        for line in trace_path.read_text().splitlines()
        if json.loads(line)["appdata"] == str(appdata_b)
    ]
    assert [t["args"][:2] for t in pod2_traces] == [
        ["sync"],
        ["list", "items"],
    ]
    assert pod2_traces[-1]["has_session"] is True and pod2_traces[-1]["session_matches"] is True

    # Subsequent call on Pod 2 reuses cached .session_id without extra sync
    bw_runner.list_items(store=store_pod2, appdata_dir=appdata_b, bw_bin=str(bw_bin))
    pod2_traces_after = [
        json.loads(line)
        for line in trace_path.read_text().splitlines()
        if json.loads(line)["appdata"] == str(appdata_b)
    ]
    assert [t["args"][:2] for t in pod2_traces_after] == [
        ["sync"],
        ["list", "items"],
        ["list", "items"],
    ]

    # Locking wipes local data.json on appdata_a and rejects appdata_b
    bw_runner.lock(store=store_pod1, appdata_dir=appdata_a, bw_bin=str(bw_bin))
    assert not (appdata_a / "data.json").exists()
    assert not (appdata_a / ".session_id").exists()
    with pytest.raises(VaultLockedError):
        bw_runner.list_items(store=store_pod2, appdata_dir=appdata_b, bw_bin=str(bw_bin))
    assert not (appdata_b / "data.json").exists()
    assert not (appdata_b / ".session_id").exists()


def test_redis_bootstrap_payload_contains_zero_vault_items_or_ciphers(tmp_path, env_creds):
    redis = FakeRedis()
    store = VaultStore(redis_client=redis, secret_key="synthetic-secret-key")
    bw_bin, _ = write_fake_bw(
        tmp_path,
        session_token="synthetic-strip-session",
        inject_unlock_cached_keys=True,
    )
    appdata = tmp_path / "appdata"
    bw_runner.unlock_with_master_password(
        "synthetic-master-pw",
        store=store,
        appdata_dir=appdata,
        bw_bin=str(bw_bin),
    )

    bundle = store.get_session_bundle()
    assert bundle is not None
    bootstrap_raw = bundle["bootstrap_data_json"]
    assert bootstrap_raw is not None
    parsed = json.loads(bootstrap_raw)
    assert "__PROTECTED__userKey" in parsed
    for forbidden_key in ("ciphers", "folders", "collections", "sends"):
        assert forbidden_key not in parsed
        assert forbidden_key not in parsed.get("data", {})
    for secret in ("synthetic-item-password-secret", "synthetic-hidden-pin", "SecretCol", "SecretSend"):
        assert secret not in bootstrap_raw


@pytest.mark.parametrize(
    "key",
    [
        "ciphers",
        "CIPHERS",
        "ciphersLocal",
        "folders",
        "folder",
        "collections",
        "collection",
        "sends",
        "encryptedSend",
        "lastSync",
        "user_11111111-2222-3333-4444-555555555555_ciphers_ciphers",
        "user_11111111-2222-3333-4444-555555555555_ciphersLocal_localData",
        "user_11111111-2222-3333-4444-555555555555_folder_folders",
        "user_11111111-2222-3333-4444-555555555555_folders_custom",
        "user_11111111-2222-3333-4444-555555555555_collection_collections",
        "user_11111111-2222-3333-4444-555555555555_collections_custom",
        "user_11111111-2222-3333-4444-555555555555_encryptedSend_sends",
        "user_11111111-2222-3333-4444-555555555555_send_sends",
        "user_11111111-2222-3333-4444-555555555555_sends_sends",
        "user_11111111-2222-3333-4444-555555555555_sync_lastSync",
        "user_11111111-2222-3333-4444-555555555555_eventCollection_events",
        "user_11111111-2222-3333-4444-555555555555_vaultPinnedSharedFolders_pinned",
        "USER_11111111-2222-3333-4444-555555555555_CIPHERS_ciphers",
        "user_11111111-2222-3333-4444-555555555555_ciphers",
    ],
)
def test_is_cached_vault_data_key_matches_vault_content_keys(key):
    assert bw_runner._is_cached_vault_data_key(key) is True  # noqa: SLF001


@pytest.mark.parametrize(
    "key",
    [
        "global_account_accounts",
        "global_account_activeAccountId",
        "global_environment_environment",
        "user_11111111-2222-3333-4444-555555555555_token_accessToken",
        "user_11111111-2222-3333-4444-555555555555_token_refreshToken",
        "user_11111111-2222-3333-4444-555555555555_crypto_privateKey",
        "user_11111111-2222-3333-4444-555555555555_keyManagement_autoConfirmFingerprints",
        "user_11111111-2222-3333-4444-555555555555_masterPassword_kdfType",
        "user_11111111-2222-3333-4444-555555555555_masterPasswordUnlock_kdf",
        "user_11111111-2222-3333-4444-555555555555_userDecryptionOptions_decryptionOptions",
        "user_11111111-2222-3333-4444-555555555555_account_profile",
        "user_11111111-2222-3333-4444-555555555555_organizations_organizations",
        "user_11111111-2222-3333-4444-555555555555_policies_policies",
        "__PROTECTED__user_11111111-2222-3333-4444-555555555555_crypto_userKey",
        "__PROTECTED__userKey",
        "user_11111111-2222-3333-4444-555555555555_ciphersOther_foo",
    ],
)
def test_is_cached_vault_data_key_preserves_bootstrap_keys(key):
    assert bw_runner._is_cached_vault_data_key(key) is False  # noqa: SLF001


def test_redis_bootstrap_strips_cli_v2026_flat_keys_and_hydrates_fresh_pod(tmp_path, env_creds):
    guid = "11111111-2222-3333-4444-555555555555"
    redis = FakeRedis()
    store_pod1 = VaultStore(redis_client=redis, secret_key="shared-cluster-secret-key")
    store_pod2 = VaultStore(redis_client=redis, secret_key="shared-cluster-secret-key")
    bw_bin, trace_path = write_fake_bw(
        tmp_path,
        session_token="synthetic-v2026-session",
        inject_cli_v2026_user_id=guid,
    )

    appdata_pod1 = tmp_path / "pod1-appdata"
    appdata_pod2 = tmp_path / "pod2-appdata"

    bw_runner.unlock_with_master_password(
        "synthetic-master-pw",
        store=store_pod1,
        appdata_dir=appdata_pod1,
        bw_bin=str(bw_bin),
    )

    bundle = store_pod1.get_session_bundle()
    assert bundle is not None
    bootstrap_raw = bundle["bootstrap_data_json"]
    assert bootstrap_raw is not None
    parsed = json.loads(bootstrap_raw)

    # Zero flat CLI v2026.11.2 vault-content keys survive in Redis bootstrap_data_json
    stripped_keys = (
        f"user_{guid}_ciphers_ciphers",
        f"user_{guid}_ciphersLocal_localData",
        f"user_{guid}_folder_folders",
        f"user_{guid}_collection_collections",
        f"user_{guid}_encryptedSend_sends",
        f"user_{guid}_sync_lastSync",
        f"user_{guid}_eventCollection_events",
        f"user_{guid}_vaultPinnedSharedFolders_pinned",
    )
    for forbidden_key in stripped_keys:
        assert forbidden_key not in parsed

    for secret in ("synthetic-item-password-secret", "synthetic-hidden-pin", "Acme Corp", "SecretCol", "SecretSend"):
        assert secret not in bootstrap_raw

    # Auth, account, environment, token, org/policy, and protected key bootstrap keys survive
    preserved_keys = (
        "global_account_accounts",
        "global_account_activeAccountId",
        "global_environment_environment",
        f"user_{guid}_token_accessToken",
        f"user_{guid}_token_refreshToken",
        f"user_{guid}_crypto_privateKey",
        f"user_{guid}_keyManagement_autoConfirmFingerprints",
        f"user_{guid}_masterPassword_kdfType",
        f"user_{guid}_masterPasswordUnlock_kdf",
        f"user_{guid}_userDecryptionOptions_decryptionOptions",
        f"user_{guid}_account_profile",
        f"user_{guid}_organizations_organizations",
        f"user_{guid}_policies_policies",
        f"__PROTECTED__user_{guid}_crypto_userKey",
    )
    for expected_key in preserved_keys:
        assert expected_key in parsed

    # Fresh pod hydrates stripped bootstrap data.json from Redis and operates without re-login
    items = bw_runner.list_items(store=store_pod2, appdata_dir=appdata_pod2, bw_bin=str(bw_bin))
    assert len(items) == 1
    assert items[0]["name"] == "Acme Corp"
    assert items[0]["has_password"] is True
    assert "password" not in items[0]["login"]

    pod2_traces = [
        json.loads(line)
        for line in trace_path.read_text().splitlines()
        if json.loads(line)["appdata"] == str(appdata_pod2)
    ]
    assert [t["args"][:2] for t in pod2_traces] == [
        ["sync"],
        ["list", "items"],
    ]


def test_lock_clears_redis_and_blocks_run_bw(tmp_path, env_creds):
    redis = FakeRedis()
    store = VaultStore(redis_client=redis, secret_key="synthetic-secret-key")
    bw_bin, _ = write_fake_bw(tmp_path, session_token="synthetic-session-lock")
    appdata = tmp_path / "appdata"

    bw_runner.unlock_with_master_password(
        "synthetic-master-pw",
        store=store,
        appdata_dir=appdata,
        bw_bin=str(bw_bin),
    )
    assert store.get_session() == "synthetic-session-lock"
    assert (appdata / "data.json").exists()
    assert (appdata / ".session_id").exists()

    status = bw_runner.lock(store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert status["unlocked"] is False
    assert store.get_session() is None
    assert not (appdata / "data.json").exists()
    assert not (appdata / ".session_id").exists()

    with pytest.raises(VaultLockedError):
        bw_runner.list_items(store=store, appdata_dir=appdata, bw_bin=str(bw_bin))


def test_sanitized_errors_never_leak_sentinel_secrets(tmp_path, env_creds, caplog):
    caplog.set_level(logging.DEBUG)
    redis = FakeRedis()
    store = VaultStore(redis_client=redis, secret_key="synthetic-secret-key")
    sentinel_session = "SENTINEL_BW_SESSION_VALUE"
    sentinel_master = "SENTINEL_MASTER_PASSWORD"
    sentinel_stdout = "SENTINEL_RAW_SECRET_STDOUT"

    bw_bin, _ = write_fake_bw(
        tmp_path,
        session_token=sentinel_session,
        fail_command="get item",
        fail_stderr=f"error while using {sentinel_session} and synthetic-bw-client-secret",
        fail_stdout=sentinel_stdout,
    )
    appdata = tmp_path / "appdata"
    bw_runner.unlock_with_master_password(
        sentinel_master,
        store=store,
        appdata_dir=appdata,
        bw_bin=str(bw_bin),
    )

    with pytest.raises(VaultCommandError) as exc:
        bw_runner.get_item("item-1", store=store, appdata_dir=appdata, bw_bin=str(bw_bin))

    err_msg = str(exc.value)
    for secret in (
        sentinel_session,
        sentinel_master,
        sentinel_stdout,
        "synthetic-bw-client-secret",
        "synthetic-bw-client-id",
    ):
        assert secret not in err_msg
        assert secret not in caplog.text

    # Also test failed unlock scrubbing master password
    fail_bw, _ = write_fake_bw(
        tmp_path / "fail",
        fail_command="unlock",
        fail_stderr=f"bad password {sentinel_master}",
        fail_stdout=sentinel_stdout,
    )
    with pytest.raises(VaultCommandError) as exc2:
        bw_runner.unlock_with_master_password(
            sentinel_master,
            store=store,
            appdata_dir=tmp_path / "appdata2",
            bw_bin=str(fail_bw),
        )
    assert sentinel_master not in str(exc2.value)
    assert sentinel_stdout not in str(exc2.value)

    # Hidden custom field (type == 1) and card secret fields (number, code) are scrubbed from errors
    sentinel_hidden_val = "SENTINEL_HIDDEN_FIELD_SECRET"
    sentinel_card_num = "4111111111119999"
    sentinel_card_cvv = "876"
    create_fail_bw, _ = write_fake_bw(
        tmp_path / "create_fail",
        session_token="synthetic-create-fail-session",
        fail_command="create item",
        fail_stderr=f"bad field {sentinel_hidden_val} card {sentinel_card_num} cvv {sentinel_card_cvv}",
    )
    appdata3 = tmp_path / "appdata3"
    bw_runner.unlock_with_master_password(
        sentinel_master,
        store=store,
        appdata_dir=appdata3,
        bw_bin=str(create_fail_bw),
    )
    with pytest.raises(VaultCommandError) as exc3:
        bw_runner.create_item(
            {
                "name": "Card Item",
                "type": 3,
                "fields": [{"name": "pin", "value": sentinel_hidden_val, "type": 1}],
                "card": {"number": sentinel_card_num, "code": sentinel_card_cvv},
            },
            store=store,
            appdata_dir=appdata3,
            bw_bin=str(create_fail_bw),
        )
    for secret in (sentinel_hidden_val, sentinel_card_num, sentinel_card_cvv):
        assert secret not in str(exc3.value)
        assert secret not in caplog.text


def test_typed_helpers_folders_edit_create_delete_totp_and_sync(tmp_path, env_creds):
    redis = FakeRedis()
    store = VaultStore(redis_client=redis, secret_key="synthetic-secret-key")
    bw_bin, _ = write_fake_bw(tmp_path, session_token="synthetic-session-helpers", totp_code="654321")
    appdata = tmp_path / "appdata"

    bw_runner.unlock_with_master_password(
        "synthetic-master-pw",
        store=store,
        appdata_dir=appdata,
        bw_bin=str(bw_bin),
    )

    assert bw_runner.sync(store=store, appdata_dir=appdata, bw_bin=str(bw_bin)) == {"synced": True}
    vstatus = bw_runner.vault_status(store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert vstatus["unlocked"] is True
    assert vstatus["cli_status"] == "locked"

    folders = bw_runner.list_folders(store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert folders == [{"id": "folder-1", "name": "Work"}]

    created = bw_runner.create_folder("Personal", store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert created["name"] == "Personal"
    renamed = bw_runner.rename_folder(created["id"], "Private", store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert renamed["name"] == "Private"
    deleted = bw_runner.delete_folder(created["id"], store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert deleted == {"deleted": True, "folder_id": created["id"]}
    assert bw_runner.list_folders(store=store, appdata_dir=appdata, bw_bin=str(bw_bin)) == [
        {"id": "folder-1", "name": "Work"}
    ]

    redacted_list = bw_runner.list_items(store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert len(redacted_list) == 1
    assert "password" not in redacted_list[0]["login"]
    assert redacted_list[0]["has_password"] is True

    raw_list = bw_runner.list_items(redact=False, store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert len(raw_list) == 1
    assert raw_list[0]["login"]["password"] == "synthetic-item-password-secret"

    created_item = bw_runner.create_item(
        {
            "name": "New Service",
            "type": 1,
            "login": {"username": "bob@example.test", "password": "synthetic-new-item-password"},
        },
        store=store,
        appdata_dir=appdata,
        bw_bin=str(bw_bin),
    )
    assert created_item["name"] == "New Service"
    assert created_item["has_password"] is True
    assert "password" not in created_item["login"]
    assert "synthetic-new-item-password" not in json.dumps(created_item)

    redacted_item = bw_runner.get_item("item-1", store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert "password" not in redacted_item["login"]
    assert redacted_item["has_password"] is True

    raw_item = bw_runner.get_item("item-1", redact=False, store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert raw_item["login"]["password"] == "synthetic-item-password-secret"

    raw_item["login"]["password"] = "synthetic-rotated-password-2"
    updated = bw_runner.edit_item("item-1", raw_item, store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert "password" not in updated["login"]
    assert updated["has_password"] is True
    assert "synthetic-rotated-password-2" not in json.dumps(updated)

    assert bw_runner.get_totp("item-1", store=store, appdata_dir=appdata, bw_bin=str(bw_bin)) == "654321"


def test_flock_serializes_concurrent_invocations(tmp_path, env_creds):
    redis = FakeRedis()
    store = VaultStore(redis_client=redis, secret_key="synthetic-secret-key")
    bw_bin, _ = write_fake_bw(tmp_path, session_token="synthetic-session-flock")
    appdata = tmp_path / "appdata"
    bw_runner.unlock_with_master_password("synthetic-master-pw", store=store, appdata_dir=appdata, bw_bin=str(bw_bin))

    def worker(i: int) -> str:
        res = bw_runner.create_folder(f"Folder-{i}", store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
        return res["name"]

    with ThreadPoolExecutor(max_workers=6) as pool:
        names = list(pool.map(worker, range(6)))
    assert sorted(names) == [f"Folder-{i}" for i in range(6)]
    folders = bw_runner.list_folders(store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert len(folders) == 7  # initial 1 + 6 created without race-condition loss


def test_missing_api_creds_or_bw_binary_raises_not_configured(tmp_path, monkeypatch):
    redis = FakeRedis()
    store = VaultStore(redis_client=redis, secret_key="synthetic-secret-key")
    bw_bin, _ = write_fake_bw(tmp_path)
    monkeypatch.delenv("BW_CLIENTID", raising=False)
    monkeypatch.delenv("BW_CLIENTSECRET", raising=False)

    with pytest.raises(VaultNotConfiguredError):
        bw_runner.unlock_with_master_password(
            "synthetic-master-pw",
            store=store,
            appdata_dir=tmp_path / "appdata",
            bw_bin=str(bw_bin),
        )

    monkeypatch.setenv("BW_CLIENTID", "id")
    monkeypatch.setenv("BW_CLIENTSECRET", "sec")
    with pytest.raises(VaultNotConfiguredError):
        bw_runner.unlock_with_master_password(
            "synthetic-master-pw",
            store=store,
            appdata_dir=tmp_path / "appdata",
            bw_bin=str(tmp_path / "does-not-exist-bw"),
        )
