"""Secret-safe Bitwarden/Vaultwarden CLI (``bw``) runtime boundary.

All ``bw`` invocations are serialized per pod via ``fcntl.flock`` over a private
``0700`` ``BITWARDENCLI_APPDATA_DIR`` (never ``/home/dev``). ``BW_CLIENTID`` and
``BW_CLIENTSECRET`` are passed in the subprocess environment ONLY to ``bw login --apikey``.
``BW_SESSION`` is retrieved from the Fernet-encrypted Redis store and passed in the
subprocess environment ONLY. Master passwords are piped ONLY via ``stdin``.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

from ergonaut.apps.vault.exceptions import (
    VaultCommandError,
    VaultError,
    VaultLockedError,
    VaultNotConfiguredError,
)
from ergonaut.apps.vault.redaction import redact_item, redact_items, scrub_secrets
from ergonaut.apps.vault.store import (
    DEFAULT_SESSION_TTL,
    MAX_SESSION_TTL,
    MIN_SESSION_TTL,
    VaultStore,
    default_store,
    get_vaultwarden_url,
)

logger = logging.getLogger(__name__)

DEFAULT_APPDATA_DIR = "/tmp/bw-appdata"
DEFAULT_BW_BIN = "bw"
BW_TIMEOUT_SECONDS = 60
_LOCK_FILENAME = ".bw.lock"
_DATA_JSON_FILENAME = "data.json"
_SESSION_ID_FILENAME = ".session_id"
_VALID_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_STRIPPED_ENV_VARS = ("BW_CLIENTID", "BW_CLIENTSECRET", "BW_SESSION", "BW_PASSWORD")
_STRIPPED_BOOTSTRAP_KEYS = frozenset(
    {
        "ciphers",
        "cipherslocal",
        "folders",
        "folder",
        "collections",
        "collection",
        "sends",
        "encryptedsend",
        "lastsync",
    }
)
_STRIPPED_FLAT_USER_KEY_RE = re.compile(
    r"^user_[^_]+_(?:ciphers|cipherslocal|folder|folders|collection|collections|encryptedsend|send|sends|sync|eventcollection|vaultpinnedsharedfolders)(?:_|$)",
    re.IGNORECASE,
)


def _resolve_appdata_dir(appdata_dir: str | Path | None = None) -> Path:
    configured = appdata_dir or getattr(settings, "VAULT_BW_APPDATA_DIR", None) or DEFAULT_APPDATA_DIR
    path = Path(configured)
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _resolve_bw_bin(bw_bin: str | None = None) -> str:
    candidate = str(bw_bin or getattr(settings, "VAULT_BW_BIN", None) or DEFAULT_BW_BIN)
    if os.path.isabs(candidate) or os.sep in candidate:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
        raise VaultNotConfiguredError("Vaultwarden CLI binary ('bw') is not installed or executable.")
    found = shutil.which(candidate)
    if not found:
        raise VaultNotConfiguredError("Vaultwarden CLI binary ('bw') is not installed on PATH.")
    return found


@contextlib.contextmanager
def _flock_appdata(appdata_path: Path) -> Iterator[None]:
    lock_path = appdata_path / _LOCK_FILENAME
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(lock_path, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _validate_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not _VALID_ID_RE.match(value):
        raise ValueError(f"Invalid {label}.")
    return value


def _encode_bw_json(payload: dict[str, Any]) -> str:
    return base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


def _extract_dict_secrets(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        field_type = obj.get("type")
        field_val = obj.get("value")
        if field_type == 1 and not isinstance(field_type, bool) and isinstance(field_val, str) and field_val:
            found.append(field_val)
        for k, v in obj.items():
            if k in ("password", "totp", "privateKey") and isinstance(v, str) and v:
                found.append(v)
            elif k == "card" and isinstance(v, dict):
                for card_key in ("number", "code"):
                    card_val = v.get(card_key)
                    if isinstance(card_val, str) and card_val:
                        found.append(card_val)
                found.extend(_extract_dict_secrets(v))
            else:
                found.extend(_extract_dict_secrets(v))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_extract_dict_secrets(item))
    return found


def _is_cached_vault_data_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    if key.lower() in _STRIPPED_BOOTSTRAP_KEYS:
        return True
    return bool(_STRIPPED_FLAT_USER_KEY_RE.match(key))


def _strip_cached_vault_data(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_cached_vault_data(v) for k, v in obj.items() if not _is_cached_vault_data_key(k)}
    if isinstance(obj, list):
        return [_strip_cached_vault_data(item) for item in obj]
    return obj


def _sanitize_bootstrap_data_json(raw_json: str) -> str:
    parsed = _parse_json(raw_json, context="unlock data.json")
    if not isinstance(parsed, dict):
        raise VaultCommandError("Vaultwarden unlock produced malformed data.json.")
    return json.dumps(_strip_cached_vault_data(parsed))


def _atomic_write_0600(target: Path, content: str) -> None:
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            os.chmod(tmp_path, 0o600)
            fh.write(content)
            fh.flush()
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def _unlink_local_session_files(appdata_path: Path) -> None:
    for filename in (_DATA_JSON_FILENAME, _SESSION_ID_FILENAME):
        with contextlib.suppress(OSError):
            (appdata_path / filename).unlink()


def _read_local_session_id(appdata_path: Path) -> str | None:
    sid_path = appdata_path / _SESSION_ID_FILENAME
    try:
        return sid_path.read_text(encoding="utf-8") if sid_path.is_file() else None
    except OSError:
        return None


@sensitive_variables("session_key", "api_creds", "input_data", "env", "scrub_list")
def _exec_bw(
    args: Sequence[str],
    *,
    appdata_path: Path,
    bw_bin: str,
    input_data: str | None = None,
    session_key: str | None = None,
    api_creds: tuple[str, str] | None = None,
    secrets_to_scrub: Iterable[str | None] = (),
    timeout: int = BW_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for var in _STRIPPED_ENV_VARS:
        env.pop(var, None)
    env["BITWARDENCLI_APPDATA_DIR"] = str(appdata_path)
    env["BW_NOINTERACTION"] = "true"
    if api_creds is not None:
        env["BW_CLIENTID"], env["BW_CLIENTSECRET"] = api_creds
    if session_key is not None:
        env["BW_SESSION"] = session_key

    try:
        proc = subprocess.run(
            [bw_bin, *args],
            input=input_data,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise VaultNotConfiguredError("Vaultwarden CLI binary ('bw') is not installed.") from exc
    except subprocess.TimeoutExpired as exc:
        subcmd = args[0] if args else "bw"
        raise VaultCommandError(f"Vaultwarden command '{subcmd}' timed out.") from exc
    except OSError as exc:
        raise VaultCommandError(f"Failed to execute Vaultwarden CLI ({type(exc).__name__}).") from exc

    if proc.returncode != 0:
        scrub_list: list[str | None] = [
            session_key,
            input_data,
            os.environ.get("BW_CLIENTID"),
            os.environ.get("BW_CLIENTSECRET"),
            os.environ.get("BW_SESSION"),
            proc.stdout,
            *secrets_to_scrub,
        ]
        if api_creds is not None:
            scrub_list.extend(api_creds)
        raw_err = (proc.stderr or "").strip()
        lowered = raw_err.lower()
        if "vault is locked" in lowered or "not logged in" in lowered or "invalid session" in lowered:
            raise VaultLockedError("Vaultwarden session is locked or invalid.")
        subcmd = args[0] if args else "bw"
        scrubbed_err = scrub_secrets(raw_err, scrub_list)[:240]
        if scrubbed_err:
            raise VaultCommandError(f"Vaultwarden '{subcmd}' failed (exit {proc.returncode}): {scrubbed_err}")
        raise VaultCommandError(f"Vaultwarden '{subcmd}' failed (exit {proc.returncode}).")

    return proc


def _parse_json(raw: str, *, context: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise VaultCommandError(f"Vaultwarden returned invalid JSON for {context}.") from exc


@sensitive_variables("client_id", "client_secret", "session_key")
def _ensure_authenticated(
    *,
    appdata_path: Path,
    bw_bin: str,
    session_key: str | None = None,
    sync_after_login: bool = False,
) -> bool:
    """Ensure local ``appdata_path`` is configured for ``VAULTWARDEN_URL`` and logged in via API key.

    Returns True if a fresh API-key login (and optional sync) was performed.
    """
    status_proc = _exec_bw(["status"], appdata_path=appdata_path, bw_bin=bw_bin)
    status_data = _parse_json(status_proc.stdout, context="status")
    if not isinstance(status_data, dict):
        raise VaultCommandError("Vaultwarden returned malformed status output.")

    target_url = get_vaultwarden_url().rstrip("/")
    current_url = str(status_data.get("serverUrl") or "").rstrip("/")
    cli_status = str(status_data.get("status") or "")

    if cli_status != "unauthenticated" and current_url and current_url != target_url:
        _exec_bw(["logout"], appdata_path=appdata_path, bw_bin=bw_bin)
        cli_status = "unauthenticated"
        current_url = ""

    if cli_status != "unauthenticated":
        return False

    client_id = (os.environ.get("BW_CLIENTID") or "").strip()
    client_secret = (os.environ.get("BW_CLIENTSECRET") or "").strip()
    if not client_id or not client_secret:
        raise VaultNotConfiguredError("BW_CLIENTID and BW_CLIENTSECRET must be configured.")

    if current_url != target_url:
        _exec_bw(
            ["config", "server", get_vaultwarden_url()],
            appdata_path=appdata_path,
            bw_bin=bw_bin,
        )

    _exec_bw(
        ["login", "--apikey"],
        appdata_path=appdata_path,
        bw_bin=bw_bin,
        api_creds=(client_id, client_secret),
    )

    if sync_after_login and session_key:
        _exec_bw(["sync"], appdata_path=appdata_path, bw_bin=bw_bin, session_key=session_key)
    return True


@sensitive_variables("master_password", "session_key", "client_id", "client_secret", "bootstrap_data_json")
def unlock_with_master_password(
    master_password: str,
    *,
    ttl_seconds: int = DEFAULT_SESSION_TTL,
    unlocked_by: str = "",
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> dict[str, Any]:
    """Unlock Vaultwarden via ``stdin``, encrypt ``BW_SESSION`` + bootstrap appdata in Redis, and sync."""
    if not isinstance(master_password, str) or not master_password:
        raise ValueError("Master password must be a non-empty string.")
    if "\n" in master_password or "\r" in master_password:
        raise ValueError("Master password must not contain newline characters.")
    if (
        isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, int)
        or not (MIN_SESSION_TTL <= ttl_seconds <= MAX_SESSION_TTL)
    ):
        raise ValueError(f"Session TTL must be between {MIN_SESSION_TTL} and {MAX_SESSION_TTL} seconds.")

    vault_store = store or default_store()
    # Ensure Redis is available before hitting Vaultwarden.
    vault_store._client()  # noqa: SLF001

    client_id = (os.environ.get("BW_CLIENTID") or "").strip()
    client_secret = (os.environ.get("BW_CLIENTSECRET") or "").strip()
    if not client_id or not client_secret:
        raise VaultNotConfiguredError("BW_CLIENTID and BW_CLIENTSECRET must be configured.")

    appdata_path = _resolve_appdata_dir(appdata_dir)
    resolved_bw = _resolve_bw_bin(bw_bin)

    with _flock_appdata(appdata_path):
        temp_dir = Path(tempfile.mkdtemp(prefix=".bw-unlock-", dir=appdata_path))
        os.chmod(temp_dir, 0o700)
        try:
            _exec_bw(
                ["config", "server", get_vaultwarden_url()],
                appdata_path=temp_dir,
                bw_bin=resolved_bw,
            )
            _exec_bw(
                ["login", "--apikey"],
                appdata_path=temp_dir,
                bw_bin=resolved_bw,
                api_creds=(client_id, client_secret),
            )
            proc = _exec_bw(
                ["unlock", "--raw", "--passwordfile", "/dev/stdin"],
                appdata_path=temp_dir,
                bw_bin=resolved_bw,
                input_data=f"{master_password}\n",
                secrets_to_scrub=(master_password,),
            )
            session_key = proc.stdout.strip()
            if not session_key:
                raise VaultCommandError("Vaultwarden unlock did not return a session key.")
            data_file = temp_dir / _DATA_JSON_FILENAME
            if not data_file.is_file():
                raise VaultCommandError("Vaultwarden unlock did not write appdata state.")
            bootstrap_data_json = _sanitize_bootstrap_data_json(data_file.read_text(encoding="utf-8"))
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

        session_id = secrets.token_urlsafe(16)
        status = vault_store.set_session(
            session_key,
            ttl_seconds=ttl_seconds,
            unlocked_by=unlocked_by,
            session_id=session_id,
            bootstrap_data_json=bootstrap_data_json,
        )
        _atomic_write_0600(appdata_path / _DATA_JSON_FILENAME, bootstrap_data_json)
        _atomic_write_0600(appdata_path / _SESSION_ID_FILENAME, session_id)
        _exec_bw(
            ["sync"],
            appdata_path=appdata_path,
            bw_bin=resolved_bw,
            session_key=session_key,
            secrets_to_scrub=(master_password, session_key),
        )
        return status


def lock(
    *,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> dict[str, Any]:
    """Clear the Redis session immediately, best-effort lock the local CLI, and wipe local appdata."""
    vault_store = store or default_store()
    vault_store.clear_session()

    try:
        appdata_path = _resolve_appdata_dir(appdata_dir)
        with _flock_appdata(appdata_path):
            try:
                resolved_bw = _resolve_bw_bin(bw_bin)
                _exec_bw(["lock"], appdata_path=appdata_path, bw_bin=resolved_bw)
            finally:
                _unlink_local_session_files(appdata_path)
    except VaultError:
        pass

    return vault_store.session_status()


@sensitive_variables("session_key", "input_data", "bootstrap_data_json")
def run_bw(
    args: Sequence[str],
    *,
    input_data: str | None = None,
    require_session: bool = True,
    sync_first: bool = False,
    secrets_to_scrub: Iterable[str | None] = (),
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> str:
    """Execute a ``bw`` subcommand under per-pod flock with Redis ``BW_SESSION`` and appdata hydration."""
    vault_store = store or default_store()
    appdata_path = _resolve_appdata_dir(appdata_dir)

    session_key: str | None = None
    session_id: str | None = None
    bootstrap_data_json: str | None = None
    if require_session:
        bundle = vault_store.get_session_bundle()
        if bundle is None:
            with _flock_appdata(appdata_path):
                _unlink_local_session_files(appdata_path)
            raise VaultLockedError("Vaultwarden is locked. Unlock it via /vault/ first.")
        session_key = bundle["session_key"]
        session_id = bundle.get("session_id")
        bootstrap_data_json = bundle.get("bootstrap_data_json")

    resolved_bw = _resolve_bw_bin(bw_bin)

    with _flock_appdata(appdata_path):
        did_sync = False
        if require_session:
            if bootstrap_data_json is not None:
                data_path = appdata_path / _DATA_JSON_FILENAME
                local_sid = _read_local_session_id(appdata_path)
                if not data_path.is_file() or not session_id or local_sid != session_id:
                    _atomic_write_0600(data_path, bootstrap_data_json)
                    _atomic_write_0600(appdata_path / _SESSION_ID_FILENAME, session_id or "")
                    _exec_bw(
                        ["sync"],
                        appdata_path=appdata_path,
                        bw_bin=resolved_bw,
                        session_key=session_key,
                        secrets_to_scrub=secrets_to_scrub,
                    )
                    did_sync = True
            else:
                did_sync = _ensure_authenticated(
                    appdata_path=appdata_path,
                    bw_bin=resolved_bw,
                    session_key=session_key,
                    sync_after_login=True,
                )
        if sync_first and not did_sync:
            _exec_bw(
                ["sync"],
                appdata_path=appdata_path,
                bw_bin=resolved_bw,
                session_key=session_key,
                secrets_to_scrub=secrets_to_scrub,
            )
        proc = _exec_bw(
            list(args),
            appdata_path=appdata_path,
            bw_bin=resolved_bw,
            input_data=input_data,
            session_key=session_key,
            secrets_to_scrub=secrets_to_scrub,
        )
        return proc.stdout


def vault_status(
    *,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> dict[str, Any]:
    """Return combined non-secret session status and best-effort local CLI status."""
    vault_store = store or default_store()
    status = vault_store.session_status()
    cli_status = "unavailable"
    try:
        appdata_path = _resolve_appdata_dir(appdata_dir)
        resolved_bw = _resolve_bw_bin(bw_bin)
        with _flock_appdata(appdata_path):
            proc = _exec_bw(["status"], appdata_path=appdata_path, bw_bin=resolved_bw)
            parsed = _parse_json(proc.stdout, context="status")
            if isinstance(parsed, dict):
                cli_status = str(parsed.get("status") or "unknown")
    except VaultError:
        pass
    return {**status, "cli_status": cli_status}


def sync(
    *,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> dict[str, Any]:
    """Sync the local Vaultwarden cache against the server."""
    run_bw(["sync"], require_session=True, store=store, appdata_dir=appdata_dir, bw_bin=bw_bin)
    return {"synced": True}


def list_items(
    search: str | None = None,
    folder_id: str | None = None,
    sync: bool = False,
    *,
    redact: bool = True,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> list[dict[str, Any]]:
    """List vault items (redacted by default; ``redact=False`` for trusted in-process audit only)."""
    args = ["list", "items"]
    if search is not None and str(search).strip():
        args.extend(["--search", str(search)])
    if folder_id is not None:
        args.extend(["--folderid", _validate_id(folder_id, "folder_id")])
    raw = run_bw(args, require_session=True, sync_first=sync, store=store, appdata_dir=appdata_dir, bw_bin=bw_bin)
    parsed = _parse_json(raw, context="list items")
    if not isinstance(parsed, list):
        raise VaultCommandError("Vaultwarden returned non-list output for list items.")
    return redact_items(parsed) if redact else parsed


def get_item(
    item_id: str,
    sync: bool = False,
    *,
    redact: bool = True,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> dict[str, Any]:
    """Fetch a single vault item (redacted by default; ``redact=False`` for trusted internal mutations)."""
    validated_id = _validate_id(item_id, "item_id")
    raw = run_bw(
        ["get", "item", validated_id],
        require_session=True,
        sync_first=sync,
        store=store,
        appdata_dir=appdata_dir,
        bw_bin=bw_bin,
    )
    parsed = _parse_json(raw, context="get item")
    if not isinstance(parsed, dict):
        raise VaultCommandError("Vaultwarden returned non-object output for get item.")
    return redact_item(parsed) if redact else parsed


def list_folders(
    sync: bool = False,
    *,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> list[dict[str, Any]]:
    """List vault folders."""
    raw = run_bw(
        ["list", "folders"],
        require_session=True,
        sync_first=sync,
        store=store,
        appdata_dir=appdata_dir,
        bw_bin=bw_bin,
    )
    parsed = _parse_json(raw, context="list folders")
    if not isinstance(parsed, list):
        raise VaultCommandError("Vaultwarden returned non-list output for list folders.")
    return parsed


def create_folder(
    name: str,
    *,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> dict[str, Any]:
    """Create a vault folder via base64 JSON on stdin."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Folder name must be a non-empty string.")
    encoded = _encode_bw_json({"name": name.strip()})
    raw = run_bw(
        ["create", "folder"],
        input_data=encoded,
        require_session=True,
        store=store,
        appdata_dir=appdata_dir,
        bw_bin=bw_bin,
    )
    parsed = _parse_json(raw, context="create folder")
    if not isinstance(parsed, dict):
        raise VaultCommandError("Vaultwarden returned non-object output for create folder.")
    return parsed


def rename_folder(
    folder_id: str,
    name: str,
    *,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> dict[str, Any]:
    """Rename a vault folder via base64 JSON on stdin."""
    validated_id = _validate_id(folder_id, "folder_id")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Folder name must be a non-empty string.")
    encoded = _encode_bw_json({"name": name.strip()})
    raw = run_bw(
        ["edit", "folder", validated_id],
        input_data=encoded,
        require_session=True,
        store=store,
        appdata_dir=appdata_dir,
        bw_bin=bw_bin,
    )
    parsed = _parse_json(raw, context="rename folder")
    if not isinstance(parsed, dict):
        raise VaultCommandError("Vaultwarden returned non-object output for rename folder.")
    return parsed


def delete_folder(
    folder_id: str,
    *,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> dict[str, Any]:
    """Delete a vault folder by ID."""
    validated_id = _validate_id(folder_id, "folder_id")
    run_bw(
        ["delete", "folder", validated_id],
        require_session=True,
        store=store,
        appdata_dir=appdata_dir,
        bw_bin=bw_bin,
    )
    return {"deleted": True, "folder_id": validated_id}


@sensitive_variables("item_dict", "encoded")
def _mutate_item(
    args: Sequence[str],
    item_dict: dict[str, Any],
    *,
    context: str,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> dict[str, Any]:
    if not isinstance(item_dict, dict):
        raise ValueError("item_dict must be a dict.")
    encoded = _encode_bw_json(item_dict)
    raw = run_bw(
        args,
        input_data=encoded,
        require_session=True,
        secrets_to_scrub=_extract_dict_secrets(item_dict),
        store=store,
        appdata_dir=appdata_dir,
        bw_bin=bw_bin,
    )
    parsed = _parse_json(raw, context=context)
    if not isinstance(parsed, dict):
        raise VaultCommandError(f"Vaultwarden returned non-object output for {context}.")
    return redact_item(parsed)


@sensitive_variables("item_dict")
def create_item(
    item_dict: dict[str, Any],
    *,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> dict[str, Any]:
    """Create a vault item via base64 JSON on stdin and return its redacted representation."""
    return _mutate_item(
        ["create", "item"],
        item_dict,
        context="create item",
        store=store,
        appdata_dir=appdata_dir,
        bw_bin=bw_bin,
    )


@sensitive_variables("item_dict")
def edit_item(
    item_id: str,
    item_dict: dict[str, Any],
    *,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> dict[str, Any]:
    """Update a vault item via base64 JSON on stdin and return its redacted representation."""
    validated_id = _validate_id(item_id, "item_id")
    return _mutate_item(
        ["edit", "item", validated_id],
        item_dict,
        context="edit item",
        store=store,
        appdata_dir=appdata_dir,
        bw_bin=bw_bin,
    )


def get_totp(
    item_id: str,
    *,
    store: VaultStore | None = None,
    appdata_dir: str | Path | None = None,
    bw_bin: str | None = None,
) -> str:
    """Return the current TOTP code for ``item_id``."""
    validated_id = _validate_id(item_id, "item_id")
    raw = run_bw(
        ["get", "totp", validated_id],
        require_session=True,
        store=store,
        appdata_dir=appdata_dir,
        bw_bin=bw_bin,
    )
    code = raw.strip()
    if not code:
        raise VaultCommandError("Vaultwarden returned an empty TOTP code.")
    return code
