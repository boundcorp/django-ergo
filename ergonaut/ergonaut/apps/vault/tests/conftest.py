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
) -> tuple[Path, Path]:
    """Create an executable fake ``bw`` script and return ``(script_path, trace_path)``."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    script_path = tmp_path / "fake-bw"
    trace_path = tmp_path / "bw-trace.jsonl"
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

    code = textwrap.dedent(
        f"""\
        #!/usr/bin/env python3
        import base64
        import json
        import os
        import sys
        import time
        from pathlib import Path

        TRACE_PATH = Path({str(trace_path)!r})
        SESSION_TOKEN = {session_token!r}
        SEED_ITEMS = {seed_items!r}
        SEED_FOLDERS = {seed_folders!r}
        TOTP_CODE = {totp_code!r}
        FAIL_COMMAND = {fail_command!r}
        FAIL_STDERR = {fail_stderr!r}
        FAIL_STDOUT = {fail_stdout!r}

        appdata = Path(os.environ["BITWARDENCLI_APPDATA_DIR"])
        state_file = appdata / "data.json"
        if state_file.exists():
            state = json.loads(state_file.read_text())
        else:
            state = {{
                "status": "unauthenticated",
                "serverUrl": "",
                "items": SEED_ITEMS,
                "folders": SEED_FOLDERS,
                "synced": False,
            }}

        stdin_data = sys.stdin.read() if not sys.stdin.isatty() else ""
        args = sys.argv[1:]
        subcmd = " ".join(args[:2]) if len(args) >= 2 and args[0] in ("list", "get", "create", "edit", "config") else (args[0] if args else "")

        trace_entry = {{
            "args": args,
            "appdata": str(appdata),
            "has_clientid": "BW_CLIENTID" in os.environ,
            "has_clientsecret": "BW_CLIENTSECRET" in os.environ,
            "has_session": "BW_SESSION" in os.environ,
            "session_matches": os.environ.get("BW_SESSION") == SESSION_TOKEN,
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
            state_file.write_text(json.dumps(state))

        if args == ["status"]:
            print(json.dumps({{
                "serverUrl": state["serverUrl"],
                "lastSync": "2026-01-01T00:00:00Z" if state["synced"] else None,
                "status": state["status"],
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
            save()
            print("You are logged in!")
            sys.exit(0)

        if args == ["logout"]:
            state["status"] = "unauthenticated"
            save()
            sys.exit(0)

        if args == ["lock"]:
            state["status"] = "locked"
            save()
            sys.exit(0)

        if args == ["unlock", "--raw"]:
            if not stdin_data.strip():
                sys.stderr.write("Invalid master password.")
                sys.exit(1)
            state["status"] = "locked"
            save()
            sys.stdout.write(SESSION_TOKEN)
            sys.exit(0)

        # Commands below require valid session and authenticated state
        if state["status"] == "unauthenticated":
            sys.stderr.write("You are not logged in.")
            sys.exit(1)
        if os.environ.get("BW_SESSION") != SESSION_TOKEN:
            sys.stderr.write("Vault is locked.")
            sys.exit(1)

        if args == ["sync"]:
            state["synced"] = True
            save()
            print("Syncing complete.")
            sys.exit(0)

        if args[:2] == ["list", "items"]:
            items = list(state["items"])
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
            for it in state["items"]:
                if it.get("id") == item_id:
                    print(json.dumps(it))
                    sys.exit(0)
            sys.stderr.write("Not found.")
            sys.exit(1)

        if args[:2] == ["get", "totp"] and len(args) == 3:
            print(TOTP_CODE)
            sys.exit(0)

        if args[:2] == ["list", "folders"]:
            print(json.dumps(state["folders"]))
            sys.exit(0)

        if args[:2] == ["create", "folder"]:
            payload = json.loads(base64.b64decode(stdin_data.strip()).decode("utf-8"))
            folder = {{"id": f"folder-{{len(state['folders']) + 1}}", "name": payload["name"]}}
            state["folders"].append(folder)
            save()
            print(json.dumps(folder))
            sys.exit(0)

        if args[:2] == ["edit", "folder"] and len(args) == 3:
            fid = args[2]
            payload = json.loads(base64.b64decode(stdin_data.strip()).decode("utf-8"))
            for f in state["folders"]:
                if f["id"] == fid:
                    f["name"] = payload["name"]
                    save()
                    print(json.dumps(f))
                    sys.exit(0)
            sys.stderr.write("Folder not found.")
            sys.exit(1)

        if args[:2] == ["edit", "item"] and len(args) == 3:
            iid = args[2]
            payload = json.loads(base64.b64decode(stdin_data.strip()).decode("utf-8"))
            for idx, it in enumerate(state["items"]):
                if it["id"] == iid:
                    state["items"][idx] = payload
                    save()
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
