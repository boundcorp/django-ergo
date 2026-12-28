"""Shared test helpers (FakeRedis, fake bw CLI) for vault tests."""

from __future__ import annotations

import textwrap
import time
from pathlib import Path


class FakeRedis:
    """In-memory Redis double supporting get, set(ex), delete, ttl, scan_iter, keys."""

    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.expiries: dict[str, float] = {}
        self._now: float | None = None

    def now(self) -> float:
        return self._now if self._now is not None else time.time()

    def advance(self, seconds: float) -> None:
        self._now = self.now() + seconds
        self._purge_expired()

    def _purge_expired(self) -> None:
        cur = self.now()
        expired = [k for k, exp in self.expiries.items() if exp <= cur]
        for k in expired:
            self.data.pop(k, None)
            self.expiries.pop(k, None)

    def set(self, key: str, value: bytes | str, ex: int | None = None, nx: bool = False):
        self._purge_expired()
        if nx and key in self.data:
            return None
        self.data[key] = value if isinstance(value, bytes) else value.encode("utf-8")
        if ex is not None:
            self.expiries[key] = self.now() + int(ex)
        else:
            self.expiries.pop(key, None)
        return True

    def get(self, key: str) -> bytes | None:
        self._purge_expired()
        return self.data.get(key)

    def delete(self, *keys: str) -> int:
        self._purge_expired()
        count = 0
        for key in keys:
            if key in self.data:
                count += 1
            self.data.pop(key, None)
            self.expiries.pop(key, None)
        return count

    def ttl(self, key: str) -> int:
        self._purge_expired()
        if key not in self.data:
            return -2
        if key not in self.expiries:
            return -1
        return max(1, int(self.expiries[key] - self.now()))

    def scan_iter(self, match: str = "*"):
        self._purge_expired()
        prefix = match[:-1] if match.endswith("*") else match
        for key in list(self.data):
            if key.startswith(prefix) if match.endswith("*") else key == match:
                yield key.encode("utf-8")

    def keys(self, pattern: str = "*"):
        return list(self.scan_iter(match=pattern))


def write_fake_bw(
    tmp_path: Path,
    *,
    session_token: str = "synthetic-bw-session-token-xyz",
    items: list[dict] | None = None,
    folders: list[dict] | None = None,
    totp_code: str = "482910",
    fail_command: str | None = None,
    fail_stderr: str = "",
    fail_stdout: str = "",
    inject_unlock_cached_keys: bool = False,
    inject_cli_v2026_user_id: str | None = None,
) -> tuple[Path, Path]:
    """Create an executable fake ``bw`` script and return ``(script_path, trace_path)``."""
    import json as _json

    tmp_path.mkdir(parents=True, exist_ok=True)
    script_path = tmp_path / "fake-bw"
    trace_path = tmp_path / "bw-trace.jsonl"
    server_state_path = tmp_path / "bw-server-state.json"
    seed_items = (
        items
        if items is not None
        else [
            {
                "id": "item-1",
                "name": "Acme Corp",
                "folderId": "folder-1",
                "type": 1,
                "favorite": False,
                "reprompt": 0,
                "revisionDate": "2026-01-01T00:00:00.000Z",
                "creationDate": "2025-12-01T00:00:00.000Z",
                "login": {
                    "username": "alice@example.test",
                    "password": "synthetic-item-password-secret",
                    "totp": "otpauth://totp/Acme?secret=JBSWY3DPEHPK3PXP",
                    "uris": [{"uri": "https://acme.example.test"}],
                },
                "fields": [
                    {"name": "env", "value": "prod", "type": 0},
                    {"name": "pin", "value": "synthetic-hidden-pin", "type": 1},
                ],
                "passwordHistory": [{"password": "synthetic-old-password", "lastUsedDate": "2025-01-01T00:00:00Z"}],
            }
        ]
    )
    seed_folders = folders if folders is not None else [{"id": "folder-1", "name": "Work"}]
    server_state_path.write_text(
        _json.dumps({"items": seed_items, "folders": seed_folders}),
        encoding="utf-8",
    )

    code = textwrap.dedent(
        f"""\
        #!/usr/bin/env python3
        import base64
        import hashlib
        import json
        import os
        import sys
        from pathlib import Path

        TRACE_PATH = Path({str(trace_path)!r})
        SERVER_STATE_PATH = Path({str(server_state_path)!r})
        SESSION_TOKEN = {session_token!r}
        TOTP_CODE = {totp_code!r}
        FAIL_COMMAND = {fail_command!r}
        FAIL_STDERR = {fail_stderr!r}
        FAIL_STDOUT = {fail_stdout!r}
        INJECT_UNLOCK_CACHED_KEYS = {inject_unlock_cached_keys!r}
        INJECT_CLI_V2026_USER_ID = {inject_cli_v2026_user_id!r}

        def protected_tag(token: str) -> str:
            return "protected:" + hashlib.sha256(token.encode("utf-8")).hexdigest()

        appdata = Path(os.environ["BITWARDENCLI_APPDATA_DIR"])
        state_file = appdata / "data.json"
        if state_file.exists():
            state = json.loads(state_file.read_text(encoding="utf-8"))
        else:
            state = {{
                "status": "unauthenticated",
                "serverUrl": "",
                "synced": False,
            }}

        stdin_data = sys.stdin.read() if not sys.stdin.isatty() else ""
        args = sys.argv[1:]
        subcmd = (
            " ".join(args[:2])
            if len(args) >= 2 and args[0] in ("list", "get", "create", "edit", "delete", "config")
            else (args[0] if args else "")
        )

        trace_entry = {{
            "args": args,
            "appdata": str(appdata),
            "has_clientid": "BW_CLIENTID" in os.environ,
            "has_clientsecret": "BW_CLIENTSECRET" in os.environ,
            "has_session": "BW_SESSION" in os.environ,
            "session_matches": os.environ.get("BW_SESSION") == SESSION_TOKEN,
            "nointeraction": os.environ.get("BW_NOINTERACTION") == "true",
            "stdin_len": len(stdin_data),
        }}
        with TRACE_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(trace_entry) + "\\n")

        if FAIL_COMMAND and (subcmd == FAIL_COMMAND or (args and args[0] == FAIL_COMMAND)):
            if FAIL_STDOUT:
                sys.stdout.write(FAIL_STDOUT)
            if FAIL_STDERR:
                sys.stderr.write(FAIL_STDERR)
            sys.exit(1)

        def save():
            state_file.write_text(json.dumps(state), encoding="utf-8")

        def load_server():
            return json.loads(SERVER_STATE_PATH.read_text(encoding="utf-8"))

        def save_server(server):
            SERVER_STATE_PATH.write_text(json.dumps(server), encoding="utf-8")

        if args == ["status"]:
            print(json.dumps({{
                "serverUrl": state.get("serverUrl", ""),
                "lastSync": "2026-01-01T00:00:00Z" if state.get("synced") else None,
                "status": state.get("status", "unauthenticated"),
            }}))
            sys.exit(0)

        if args[:2] == ["config", "server"] and len(args) == 3:
            state["serverUrl"] = args[2]
            save()
            print(f"Saved setting `config` to {{args[2]}}.")
            sys.exit(0)

        if args == ["login", "--apikey"]:
            if not os.environ.get("BW_CLIENTID") or not os.environ.get("BW_CLIENTSECRET"):
                sys.stderr.write("Missing API key env vars")
                sys.exit(1)
            state["status"] = "locked"
            if INJECT_CLI_V2026_USER_ID:
                guid = INJECT_CLI_V2026_USER_ID
                server = load_server()
                state["global_account_accounts"] = {{guid: {{"email": "lee@example.test", "name": "Lee"}}}}
                state["global_account_activeAccountId"] = guid
                state["global_environment_environment"] = {{"urls": {{"base": state.get("serverUrl", "")}}}}
                state[f"user_{{guid}}_token_accessToken"] = "synthetic-access-token"
                state[f"user_{{guid}}_token_refreshToken"] = "synthetic-refresh-token"
                state[f"user_{{guid}}_crypto_privateKey"] = "synthetic-encrypted-private-key"
                state[f"user_{{guid}}_keyManagement_autoConfirmFingerprints"] = False
                state[f"user_{{guid}}_masterPassword_kdfType"] = 0
                state[f"user_{{guid}}_masterPasswordUnlock_kdf"] = {{"kdfType": 0, "iterations": 600000}}
                state[f"user_{{guid}}_userDecryptionOptions_decryptionOptions"] = {{"hasMasterPassword": True}}
                state[f"user_{{guid}}_account_profile"] = {{"userId": guid, "email": "lee@example.test"}}
                state[f"user_{{guid}}_organizations_organizations"] = {{"org-1": {{"id": "org-1", "name": "BoundCorp"}}}}
                state[f"user_{{guid}}_policies_policies"] = {{}}
                state[f"user_{{guid}}_ciphers_ciphers"] = {{it["id"]: it for it in server["items"]}}
                state[f"user_{{guid}}_ciphersLocal_localData"] = {{
                    it["id"]: {{"lastLaunched": "2026-01-01T00:00:00Z"}} for it in server["items"]
                }}
                state[f"user_{{guid}}_folder_folders"] = {{f["id"]: f for f in server["folders"]}}
                state[f"user_{{guid}}_collection_collections"] = {{"col-1": {{"id": "col-1", "name": "SecretCol"}}}}
                state[f"user_{{guid}}_encryptedSend_sends"] = {{"send-1": {{"id": "send-1", "name": "SecretSend"}}}}
                state[f"user_{{guid}}_sync_lastSync"] = "2026-01-01T00:00:00.000Z"
                state[f"user_{{guid}}_eventCollection_events"] = [{{"type": 100, "cipherId": "item-1"}}]
                state[f"user_{{guid}}_vaultPinnedSharedFolders_pinned"] = ["col-1"]
            save()
            print("You are logged in!")
            sys.exit(0)

        if args == ["logout"]:
            state["status"] = "unauthenticated"
            state.pop("__PROTECTED__userKey", None)
            if INJECT_CLI_V2026_USER_ID:
                state.pop(f"__PROTECTED__user_{{INJECT_CLI_V2026_USER_ID}}_crypto_userKey", None)
            save()
            sys.exit(0)

        if args == ["lock"]:
            state["status"] = "locked"
            state.pop("__PROTECTED__userKey", None)
            if INJECT_CLI_V2026_USER_ID:
                state.pop(f"__PROTECTED__user_{{INJECT_CLI_V2026_USER_ID}}_crypto_userKey", None)
            save()
            sys.exit(0)

        if args and args[0] == "unlock":
            if os.environ.get("BW_NOINTERACTION") != "true":
                sys.stderr.write("BW_NOINTERACTION=true is required.")
                sys.exit(1)
            if args != ["unlock", "--raw", "--passwordfile", "/dev/stdin"]:
                sys.stderr.write("Interactive unlock prompt blocked under BW_NOINTERACTION=true.")
                sys.exit(1)
            if state.get("status") == "unauthenticated":
                sys.stderr.write("You are not logged in.")
                sys.exit(1)
            pw_line = stdin_data.splitlines()[0] if stdin_data else ""
            if not pw_line or not stdin_data.endswith("\\n"):
                sys.stderr.write("Invalid master password.")
                sys.exit(1)
            state["status"] = "locked"
            if INJECT_CLI_V2026_USER_ID:
                state[f"__PROTECTED__user_{{INJECT_CLI_V2026_USER_ID}}_crypto_userKey"] = protected_tag(SESSION_TOKEN)
            else:
                state["__PROTECTED__userKey"] = protected_tag(SESSION_TOKEN)
            if INJECT_UNLOCK_CACHED_KEYS:
                server = load_server()
                state["ciphers"] = server["items"]
                state["folders"] = server["folders"]
                state["collections"] = [{{"id": "col-1", "name": "SecretCol"}}]
                state["sends"] = [{{"id": "send-1", "name": "SecretSend"}}]
                state["data"] = {{
                    "ciphers": server["items"],
                    "folders": server["folders"],
                    "collections": [{{"id": "col-1", "name": "SecretCol"}}],
                    "sends": [{{"id": "send-1", "name": "SecretSend"}}],
                }}
            save()
            sys.stdout.write(SESSION_TOKEN)
            sys.exit(0)

        # Commands below require authenticated state, matching BW_SESSION, and __PROTECTED__userKey in data.json
        if state.get("status") == "unauthenticated":
            sys.stderr.write("You are not logged in.")
            sys.exit(1)
        env_session = os.environ.get("BW_SESSION", "")
        if INJECT_CLI_V2026_USER_ID:
            guid = INJECT_CLI_V2026_USER_ID
            protected_key = state.get(f"__PROTECTED__user_{{guid}}_crypto_userKey")
            has_bootstrap = (
                state.get("global_account_activeAccountId") == guid
                and guid in state.get("global_account_accounts", {{}})
                and f"user_{{guid}}_token_accessToken" in state
            )
            if env_session != SESSION_TOKEN or protected_key != protected_tag(env_session) or not has_bootstrap:
                sys.stderr.write("Vault is locked.")
                sys.exit(1)
        elif env_session != SESSION_TOKEN or state.get("__PROTECTED__userKey") != protected_tag(env_session):
            sys.stderr.write("Vault is locked.")
            sys.exit(1)

        if args == ["sync"]:
            server = load_server()
            state["synced"] = True
            if INJECT_CLI_V2026_USER_ID:
                guid = INJECT_CLI_V2026_USER_ID
                state[f"user_{{guid}}_ciphers_ciphers"] = {{it["id"]: it for it in server["items"]}}
                state[f"user_{{guid}}_folder_folders"] = {{f["id"]: f for f in server["folders"]}}
                state[f"user_{{guid}}_sync_lastSync"] = "2026-01-01T00:00:00.000Z"
            else:
                state["ciphers"] = server["items"]
                state["folders"] = server["folders"]
            save()
            print("Syncing complete.")
            sys.exit(0)

        server = load_server()

        if args[:2] == ["list", "items"]:
            items = list(server["items"])
            if "--folderid" in args:
                fid = args[args.index("--folderid") + 1]
                items = [it for it in items if it.get("folderId") == fid]
            if "--search" in args:
                term = args[args.index("--search") + 1].lower()
                items = [it for it in items if term in it.get("name", "").lower()]
            print(json.dumps(items))
            sys.exit(0)

        if args[:2] == ["get", "item"] and len(args) == 3:
            item_id = args[2]
            for it in server["items"]:
                if it.get("id") == item_id:
                    print(json.dumps(it))
                    sys.exit(0)
            sys.stderr.write("Not found.")
            sys.exit(1)

        if args[:2] == ["get", "totp"] and len(args) == 3:
            print(TOTP_CODE)
            sys.exit(0)

        if args[:2] == ["list", "folders"]:
            print(json.dumps(server["folders"]))
            sys.exit(0)

        if args[:2] == ["create", "folder"]:
            payload = json.loads(base64.b64decode(stdin_data.strip()).decode("utf-8"))
            folder = {{"id": f"folder-{{len(server['folders']) + 1}}", "name": payload["name"]}}
            server["folders"].append(folder)
            save_server(server)
            print(json.dumps(folder))
            sys.exit(0)

        if args[:2] == ["edit", "folder"] and len(args) == 3:
            fid = args[2]
            payload = json.loads(base64.b64decode(stdin_data.strip()).decode("utf-8"))
            for f in server["folders"]:
                if f["id"] == fid:
                    f["name"] = payload["name"]
                    save_server(server)
                    print(json.dumps(f))
                    sys.exit(0)
            sys.stderr.write("Folder not found.")
            sys.exit(1)

        if args[:2] == ["delete", "folder"] and len(args) == 3:
            fid = args[2]
            for idx, f in enumerate(server["folders"]):
                if f["id"] == fid:
                    server["folders"].pop(idx)
                    save_server(server)
                    sys.exit(0)
            sys.stderr.write("Folder not found.")
            sys.exit(1)

        if args[:2] == ["create", "item"]:
            payload = json.loads(base64.b64decode(stdin_data.strip()).decode("utf-8"))
            item = dict(payload)
            item.setdefault("id", f"item-{{len(server['items']) + 1}}")
            server["items"].append(item)
            save_server(server)
            print(json.dumps(item))
            sys.exit(0)

        if args[:2] == ["edit", "item"] and len(args) == 3:
            iid = args[2]
            payload = json.loads(base64.b64decode(stdin_data.strip()).decode("utf-8"))
            for idx, it in enumerate(server["items"]):
                if it["id"] == iid:
                    server["items"][idx] = payload
                    save_server(server)
                    print(json.dumps(payload))
                    sys.exit(0)
            sys.stderr.write("Item not found.")
            sys.exit(1)

        sys.stderr.write(f"Unsupported args: {{args}}")
        sys.exit(1)
        """
    )
    script_path.write_text(code, encoding="utf-8")
    script_path.chmod(0o755)
    return script_path, trace_path
