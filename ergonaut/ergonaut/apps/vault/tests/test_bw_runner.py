"""Tests for secret-safe bw_runner, flock serialization, and cross-pod portability."""

from __future__ import annotations

import json
import logging
import stat
from concurrent.futures import ThreadPoolExecutor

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

    traces = [json.loads(line) for line in trace_path.read_text().splitlines()]
    # Expected sequence: status -> config server -> login --apikey -> unlock --raw -> sync
    assert [t["args"][:2] for t in traces] == [
        ["status"],
        ["config", "server"],
        ["login", "--apikey"],
        ["unlock", "--raw"],
        ["sync"],
    ]
    for entry in traces:
        assert entry["appdata"] == str(appdata)
        assert master_pw not in json.dumps(entry["args"])
        if entry["args"] == ["login", "--apikey"]:
            assert entry["has_clientid"] is True and entry["has_clientsecret"] is True
        else:
            assert entry["has_clientid"] is False and entry["has_clientsecret"] is False
        if entry["args"] == ["sync"]:
            assert entry["has_session"] is True and entry["session_matches"] is True
        else:
            assert entry["has_session"] is False

    # Master password was sent via stdin to unlock --raw
    unlock_trace = traces[3]
    assert unlock_trace["stdin_len"] == len(master_pw)

    assert master_pw not in caplog.text
    assert "synthetic-session-abc" not in caplog.text
    assert "synthetic-bw-client-secret" not in caplog.text


def test_cross_pod_portability_two_fresh_appdata_dirs_share_redis(tmp_path, env_creds):
    """Pod 1 unlocks into Redis; Pod 2 with a fresh empty appdata dir seamlessly operates."""
    redis = FakeRedis()
    store_pod1 = VaultStore(redis_client=redis, secret_key="shared-cluster-secret-key")
    store_pod2 = VaultStore(redis_client=redis, secret_key="shared-cluster-secret-key")
    bw_bin, trace_path = write_fake_bw(tmp_path, session_token="synthetic-cross-pod-session")

    appdata_pod1 = tmp_path / "pod1-appdata"
    appdata_pod2 = tmp_path / "pod2-appdata"

    # Pod 1 unlocks
    bw_runner.unlock_with_master_password(
        "synthetic-master-pw",
        ttl_seconds=7200,
        unlocked_by="lee@example.test",
        store=store_pod1,
        appdata_dir=appdata_pod1,
        bw_bin=str(bw_bin),
    )

    # Pod 2 starts with a completely fresh appdata directory (unauthenticated locally)
    assert not appdata_pod2.exists()
    items = bw_runner.list_items(
        search="Acme",
        store=store_pod2,
        appdata_dir=appdata_pod2,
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

    # Verify Pod 2 initialized its own appdata dir, configured server, logged in via apikey, synced, and listed items
    pod2_traces = [
        json.loads(line)
        for line in trace_path.read_text().splitlines()
        if json.loads(line)["appdata"] == str(appdata_pod2)
    ]
    assert [t["args"][:2] for t in pod2_traces] == [
        ["status"],
        ["config", "server"],
        ["login", "--apikey"],
        ["sync"],
        ["list", "items"],
    ]
    assert pod2_traces[-1]["has_session"] is True and pod2_traces[-1]["session_matches"] is True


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

    status = bw_runner.lock(store=store, appdata_dir=appdata, bw_bin=str(bw_bin))
    assert status["unlocked"] is False
    assert store.get_session() is None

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


def test_typed_helpers_folders_edit_totp_and_sync(tmp_path, env_creds):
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
