#!/usr/bin/env python3
"""ergonaut-remote: a command-line client for an Ergonaut server's API.

Standard library only, so it runs anywhere Python 3.10+ does (Claude Code,
Codex, a bot's shell), with no Ergonaut install. Where Ergonaut is installed,
``ergonaut remote ...`` runs the same commands. Servers and keys live in
~/.config/ergonaut/remote.json (ERGONAUT_REMOTE_CONFIG to move it);
ERGONAUT_URL and ERGONAUT_API_KEY override the saved server.

    ergonaut-remote login https://ergo.example.com --name prod     # asks for an API key
    ergonaut-remote bots                                           # bots you can use
    ergonaut-remote new devbox "Fix the flaky upload test" --wait  # start a thread, wait for the reply
    ergonaut-remote threads --bucket waiting                       # threads waiting on you
    ergonaut-remote show <session>                                 # transcript, workers, approvals
    ergonaut-remote show https://ergo.example.com/s/<id>#m-12      # a linked message, with the ones around it
    ergonaut-remote send <session> "Yes, go ahead" --wait
    ergonaut-remote approve <session> --shown-call-id '<id>' --shown-approvals '<batch JSON>'

Make a key in the web app (API keys, at the bottom of the sidebar) or with
``ergonaut manage api_key create <user> --name <where>``. Run ``ergonaut-remote -h`` or
``ergonaut-remote <command> -h`` for everything else; ``--json`` prints raw API output.
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import json
import mimetypes
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

CONFIG = Path(
    os.environ.get(
        "ERGONAUT_REMOTE_CONFIG", Path.home() / ".config" / "ergonaut" / "remote.json"
    )
)
TERMINAL = {
    "completed",
    "failed",
    "awaiting_approval",
    "cancelled",
    "error",
    "max_turns",
}


# Where output goes: a stream set by a caller that wants it as text (the bot tools), else the terminal.
OUTPUT: contextvars.ContextVar = contextvars.ContextVar("ergo_output", default=None)


def echo(*parts, **kwargs) -> None:
    stream = OUTPUT.get()
    if stream is not None:
        kwargs["file"] = stream
    print(*parts, **kwargs)


def end_progress() -> None:
    """End the line of progress dots wait_for_turn printed on a terminal."""
    if OUTPUT.get() is None:
        print(file=sys.stderr)


class ApiError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


# -- configuration -------------------------------------------------------------


def load_config() -> dict:
    try:
        return json.loads(CONFIG.read_text())
    except FileNotFoundError:
        return {"default": "", "servers": {}}


def save_config(config: dict) -> None:
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(config, indent=2) + "\n")
    CONFIG.chmod(0o600)


def server(name: str = "", link: str = "") -> tuple[str, str]:
    """The (url, key) to use: ERGONAUT_URL/ERGONAUT_API_KEY, else the named server, else the
    saved server a link (https://host/s/...) points at, else the default one."""
    if (
        os.environ.get("ERGONAUT_URL")
        and os.environ.get("ERGONAUT_API_KEY")
        and not name
    ):
        return os.environ["ERGONAUT_URL"].rstrip("/"), os.environ["ERGONAUT_API_KEY"]
    config = load_config()
    host = urllib.parse.urlsplit(link).netloc if "://" in link else ""
    if host and not name and not os.environ.get("ERGONAUT_SERVER"):
        for found in config.get("servers", {}).values():
            if urllib.parse.urlsplit(found["url"]).netloc == host:
                return found["url"].rstrip("/"), found["key"]
    name = name or os.environ.get("ERGONAUT_SERVER") or config.get("default", "")
    found = config.get("servers", {}).get(name)
    if not found:
        known = ", ".join(config.get("servers", {})) or "none"
        sys.exit(
            f"No Ergonaut server {name!r} (saved: {known}). Run: ergonaut-remote login URL --name NAME"
        )
    return found["url"].rstrip("/"), found["key"]


# -- HTTP ------------------------------------------------------------------------


class Client:
    def __init__(self, url: str, key: str, timeout: float = 120):
        self.url, self.key, self.timeout = url.rstrip("/"), key, timeout

    def call(self, method: str, path: str, body=None, **query):
        query = {k: v for k, v in query.items() if v not in (None, "")}
        url = f"{self.url}/api{path}" + (
            f"?{urllib.parse.urlencode(query)}" if query else ""
        )
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.key}")
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            with contextlib.suppress(ValueError, AttributeError):
                detail = json.loads(detail).get("detail", detail)
            raise ApiError(e.code, str(detail)[:500]) from None
        except urllib.error.URLError as e:
            raise ApiError(0, f"can't reach {self.url}: {e.reason}") from None
        return json.loads(raw) if raw else None

    def get(self, path, **query):
        return self.call("GET", path, **query)

    def post(self, path, body=None):
        return self.call("POST", path, body if body is not None else {})

    def upload(self, session_id: str, path: str) -> dict:
        """Upload a local file as multipart without putting its bytes in chat."""
        file = Path(path)
        if not file.is_file():
            raise ValueError(f"Not a file: {file}")
        if file.stat().st_size > 200 * 1024 * 1024:
            raise ValueError("File exceeds the 200 MiB client limit")
        data = file.read_bytes()
        if len(data) > 200 * 1024 * 1024:
            raise ValueError("File exceeds the 200 MiB client limit")
        name = file.name
        if any(c in name for c in '\r\n"'):
            raise ValueError("Filename contains unsafe multipart characters")
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if mime == "image/png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Invalid PNG")
        if mime == "image/svg+xml":
            import xml.etree.ElementTree as ET

            try:
                text = data.decode("utf-8")
                if "<!doctype" in text.lower() or "<!entity" in text.lower():
                    raise ValueError("SVG document types and entities are not allowed")
                root = ET.fromstring(text)  # noqa: S314 — DTDs and entities rejected above
                if root.tag not in ("svg", "{http://www.w3.org/2000/svg}svg"):
                    raise ValueError("Invalid SVG root")
            except (UnicodeDecodeError, ET.ParseError) as exc:
                raise ValueError("Invalid SVG") from exc
        boundary = uuid.uuid4().hex
        body = (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode()
            + data
            + f"\r\n--{boundary}--\r\n".encode()
        )
        request = urllib.request.Request(
            f"{self.url}/api/sessions/{session_id}/attachments",
            data=body,
            method="POST",
        )
        request.add_header("Authorization", f"Bearer {self.key}")
        request.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise ApiError(exc.code, "Attachment upload failed") from None
        except urllib.error.URLError as exc:
            raise ApiError(0, f"can't reach {self.url}: {exc.reason}") from None


# -- the conversation helpers the commands share ------------------------------------


def chat_calls(detail: dict) -> list[dict]:
    return [c for c in detail.get("calls", []) if c.get("kind") == "chat_reply"]


def snapshot(client: Client, session_id: str) -> dict:
    """{call id: status} of the session's chat replies, to tell a new turn from old ones."""
    detail = client.get(f"/sessions/{session_id}", limit=5)
    return {c["id"]: c["status"] for c in chat_calls(detail)}


def wait_for_turn(
    client: Client, session_id: str, before: dict, timeout: float, quiet: bool = False
) -> dict | None:
    """Poll until a turn started after ``before`` (or one running or waiting then) has finished
    and nothing is left in the inbox. Returns that chat reply call, or None on timeout."""
    deadline = time.monotonic() + timeout
    delay = 2.0
    while True:
        detail = client.get(f"/sessions/{session_id}", limit=5)
        calls = chat_calls(detail)
        # New calls, plus ones that were running (or waiting on an approval) and moved since.
        ours = [
            c
            for c in calls
            if before.get(c["id"]) in (None, "in_progress")
            or before[c["id"]] != c["status"]
        ]
        running = any(c["status"] == "in_progress" for c in calls)
        finished = [c for c in ours if c["status"] != "in_progress"]
        if finished and not running and not detail.get("inbox"):
            return max(finished, key=lambda c: c["created_at"])
        if time.monotonic() > deadline:
            return None
        if not quiet and OUTPUT.get() is None:
            echo(".", end="", file=sys.stderr, flush=True)
        time.sleep(delay)
        delay = min(delay * 1.5, 10)


def print_reply(call: dict, session_id: str) -> None:
    response = call.get("response") or {}
    if isinstance(response, dict) and response.get("text"):
        echo(response["text"])
    if call.get("status") == "awaiting_approval":
        echo("\nWaiting for approval:")
        for item in call.get("pending_approvals") or []:
            echo(
                f"  - {item.get('name')} {json.dumps(item.get('input', item.get('arguments', {})))[:300]}"
            )
            preview = item.get("preview") or item.get("approval_preview")
            if isinstance(preview, str) and preview.strip():
                echo(f"    preview: {preview.strip()[:300]}")
        echo("Approval call ID: " + (call.get("approval_call_id") or call["id"]))
        echo(
            "Approval batch: "
            + json.dumps(call["pending_approvals"], ensure_ascii=True)
        )
        echo(
            "Answer with: "
            + shlex.join(
                [
                    "ergonaut-remote",
                    "approve",
                    session_id,
                    "--shown-call-id",
                    call.get("approval_call_id") or call["id"],
                    "--shown-approvals",
                    json.dumps(call["pending_approvals"], ensure_ascii=True),
                ]
            )
        )
    elif call.get("status") != "completed":
        echo(
            f"\n[{call.get('status')}] {call.get('error_summary') or call.get('error') or ''}".rstrip()
        )
        if call.get("error_hint"):
            echo(call["error_hint"])
    if isinstance(response, dict) and response.get("suggestions"):
        echo("\nSuggested replies: " + " | ".join(response["suggestions"]))


def send_and_maybe_wait(client: Client, session_id: str, text: str, args) -> int:
    before = snapshot(client, session_id) if args.wait else {}
    attachment_ids = [
        client.upload(session_id, path)["id"] for path in getattr(args, "attach", [])
    ]
    turn = client.post(
        f"/sessions/{session_id}/messages",
        {
            "text": text,
            "mode": "interrupt" if args.interrupt else "send",
            "attachment_ids": attachment_ids,
        },
    )
    if not args.wait:
        if args.json:
            echo(json.dumps(turn, indent=2))
        else:
            echo(
                f"Sent to {session_id}."
                + (" A worker runs the turn." if turn.get("queued") else "")
            )
        return 0
    if not turn.get("queued") and turn.get("call_id"):
        before.pop(turn["call_id"], None)  # ran inline (no broker): it's already done
    call = wait_for_turn(client, session_id, before, args.timeout, quiet=args.json)
    if not args.json:
        end_progress()
    if call is None:
        echo(
            f"Still working after {args.timeout:.0f}s. Check later: ergonaut-remote show {session_id}",
            file=sys.stderr,
        )
        return 3
    if args.json:
        echo(json.dumps(call, indent=2))
    else:
        print_reply(call, session_id)
    return 0


LINK = re.compile(
    r"/s/([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})[^#\s]*(?:#m-(\d+))?"
)


def parse_link(ref: str) -> tuple[str, int | None] | None:
    """(session id, line or None) from a chat link the web app copies: https://host/s/<id>#m-<line>."""
    match = LINK.search(ref)
    if match is None:
        return None
    return match.group(1).lower(), int(match.group(2)) if match.group(2) else None


def resolve_session(client: Client, ref: str) -> str:
    """A session id from an id, an id prefix (6+ characters), a chat link
    (https://host/s/<id>#m-<line>), or ``BOT`` / ``BOT:CHAT`` for that bot's main or named chat."""
    if link := parse_link(ref):
        return link[0]
    if len(ref) == 36 and ref.count("-") == 4:
        return ref
    if (
        ":" not in ref
        and len(ref) >= 6
        and all(ch in "0123456789abcdef-" for ch in ref)
    ):
        matches = [s["id"] for s in client.get("/sessions") if s["id"].startswith(ref)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            sys.exit(f"{ref!r} matches {len(matches)} sessions; give more of the id")
    bot, _, chat = ref.partition(":")
    return client.post(f"/bots/{bot}/chats/{chat or 'main'}")["id"]


# -- commands --------------------------------------------------------------------


def cmd_login(args) -> int:
    key = args.key or os.environ.get("ERGONAUT_API_KEY") or ""
    if not key:
        import getpass

        key = getpass.getpass("API key (ergo_...): ").strip()
    url = args.url.rstrip("/")
    me = Client(url, key).get("/auth/me")
    config = load_config()
    name = args.name or urllib.parse.urlparse(url).hostname or "default"
    config.setdefault("servers", {})[name] = {"url": url, "key": key}
    if not config.get("default") or args.default:
        config["default"] = name
    save_config(config)
    echo(
        f"Saved {name} ({url}) as {me['email'] or me['username']}."
        + (" Default." if config["default"] == name else "")
    )
    return 0


def cmd_servers(args) -> int:
    config = load_config()
    for name, found in config.get("servers", {}).items():
        echo(f"{'*' if name == config.get('default') else ' '} {name}  {found['url']}")
    if os.environ.get("ERGONAUT_URL"):
        echo(f"  (ERGONAUT_URL={os.environ['ERGONAUT_URL']} overrides the default)")
    return 0


def cmd_whoami(client, args) -> int:
    me = client.get("/auth/me")
    version = client.get("/version")
    out = {"server": client.url, "user": me, "version": version}
    if args.json:
        echo(json.dumps(out, indent=2))
    else:
        echo(f"{me['email'] or me['username']} on {client.url}")
        echo(f"version: {json.dumps(version)}")
    return 0


def cmd_bots(client, args) -> int:
    bots = client.get("/bots")
    if args.json:
        echo(json.dumps(bots, indent=2))
        return 0
    for bot in bots:
        parent = f" (under {bot['parent']})" if bot.get("parent") else ""
        chats = ", ".join(c["name"] for c in bot.get("chats", []))
        threads = "threads" if bot.get("orchestration") else "no threads"
        echo(
            f"{bot['name']}{parent}: {bot['description']}  [{threads}; chats: {chats}]"
        )
    return 0


def cmd_bot(client, args) -> int:
    bot = client.get(f"/bots/{args.name}")
    if args.json:
        echo(json.dumps(bot, indent=2))
        return 0
    echo(f"{bot['name']}: {bot['description']}")
    echo(f"engine: {bot['engine']} {bot['model']}   folder: {bot['folder']}")
    echo(f"chats: {', '.join(c['name'] for c in bot['chats'])}")
    echo(f"plugins: {', '.join(bot['plugins']) or 'none'}")
    echo("skills:")
    for skill in bot["skills"]:
        tools = ", ".join(t["name"] for t in skill["tools"])
        always = (
            f" (always in {', '.join(skill['always_in'])})"
            if skill.get("always_in")
            else ""
        )
        echo(
            f"  {skill['name']}{always}: {skill['description'][:120]}"
            + (f"\n    tools: {tools}" if tools else "")
        )
    for schedule in bot.get("schedules", []):
        echo(
            f"schedule {schedule['name']}: {schedule['cron']} next {schedule.get('next_run')}"
        )
    for table in bot.get("tables", []):
        echo(f"table {table.get('name')}: {table.get('rows', '?')} rows")
    return 0


def cmd_threads(client, args) -> int:
    rows = client.get("/sessions", bot=args.bot, q=args.q, status=args.status)
    if args.bucket:
        rows = [s for s in rows if s.get("bucket") == args.bucket]
    rows = rows[: args.limit]
    if args.json:
        echo(json.dumps(rows, indent=2))
        return 0
    for s in rows:
        flags = " ".join(
            f
            for f in [
                s.get("bucket") or "",
                f"waiting:{s['waiting_for']}" if s.get("waiting_for") else "",
                f"workers:{s['workers_running']}/{s['workers_total']}"
                if s.get("workers_total")
                else "",
                " ".join(
                    f"PR#{p.get('number')}:{p.get('state')}" for p in s.get("prs", [])
                ),
            ]
            if f
        )
        echo(
            f"{s['id']}  {s['bot']:<12} {s['title'][:50]:<50} [{flags}] {s['updated_at'][:16]}"
        )
        if s.get("status_line"):
            echo(f"{'':38}{s['status_line'][:110]}")
    return 0


def block_text(block: dict, full: bool) -> str:
    kind = block.get("type")
    clip = (lambda s: s) if full else (lambda s: s if len(s) <= 400 else s[:400] + "…")
    if kind == "text":
        return clip(block.get("text", ""))
    if kind == "tool_use":
        return f"→ {block.get('name')}({clip(json.dumps(block.get('input'), default=str))})"
    if kind == "tool_result":
        content = block.get("content")
        content = (
            content if isinstance(content, str) else json.dumps(content, default=str)
        )
        return f"← {block.get('name') or 'result'}{' ERROR' if block.get('is_error') else ''}: {clip(content)}"
    if kind == "attachment":
        return f"[file: {block.get('label')}]"
    if kind == "thinking" and full:
        return f"(thinking) {block.get('text', '')}"
    return ""


def cmd_show(client, args) -> int:
    session_id = resolve_session(client, args.session)
    line = (
        args.line
        if args.line is not None
        else (parse_link(args.session) or ("", None))[1]
    )
    detail = client.get(f"/sessions/{session_id}", limit=args.limit, around=line)
    if args.json:
        echo(json.dumps(detail, indent=2))
        return 0
    s = detail["session"]
    echo(
        f"# {s['title']}  ({s['bot']}, {s['role']}, {s.get('bucket') or s['status']})  {s['id']}"
    )
    if s.get("status_line"):
        echo(s["status_line"])
    if detail.get("has_more"):
        echo(
            f"(older messages: ergonaut-remote show {s['id']} --limit {args.limit * 2})"
            if line is None
            else f"(older messages: ergonaut-remote show {s['id']} --line {detail['first_line']})"
        )
    for message in detail["messages"]:
        lines = [t for t in (block_text(b, args.full) for b in message["blocks"]) if t]
        if lines:
            mark = "  <- linked message" if message["line"] == line else ""
            echo(f"\n[{message['line']}] {message['role']}:{mark}")
            echo("\n".join(lines))
    for w in detail.get("workers", []):
        echo(
            f"\nworker {w['id']} {w['title']}: {w['status']} {w.get('progress') or ''}".rstrip()
        )
    for r in detail.get("requests", []):
        echo(f"request {r['direction']} {r['other']}: {r['status']} {r['text'][:80]}")
        if r.get("approval_call_id") and r.get("approvals"):
            target = r.get("other_session_id") or r["other"]
            echo(f"  child session: {target}")
            for item in r["approvals"]:
                echo(
                    f"  - {item.get('name')} {json.dumps(item.get('input', item.get('arguments', {})))[:300]}"
                )
            echo("  Approval call ID: " + r["approval_call_id"])
            echo("  Approval batch: " + json.dumps(r["approvals"], ensure_ascii=True))
            echo(
                "  Answer with: "
                + shlex.join(
                    [
                        "ergonaut-remote",
                        "approve",
                        target,
                        "--shown-call-id",
                        r["approval_call_id"],
                        "--shown-approvals",
                        json.dumps(r["approvals"], ensure_ascii=True),
                    ]
                )
            )
    for pr in detail.get("prs", []):
        echo(f"PR {pr.get('url')} {pr.get('state')} {pr.get('checks') or ''}".rstrip())
    calls = chat_calls(detail)
    if calls and calls[-1]["status"] == "awaiting_approval":
        echo()
        print_reply(calls[-1], s["id"])
    elif (
        calls
        and calls[-1]["status"] not in ("completed", "in_progress")
        and not calls[-1].get("dismissed")
    ):
        echo(
            f"\nLast turn {calls[-1]['status']}: {calls[-1].get('error_summary')}  (ergonaut-remote resume {s['id']})"
        )
    if detail.get("inbox"):
        echo(f"\n{len(detail['inbox'])} message(s) queued for the running turn")
    return 0


def cmd_new(client, args) -> int:
    body = {"title": args.title, "message": args.message, "model": args.model}
    session = client.post(f"/bots/{args.bot}/threads", body)
    echo(f"Thread {session['id']} ({session['title']})", file=sys.stderr)
    return send_and_maybe_wait(client, session["id"], args.message, args)


def cmd_send(client, args) -> int:
    return send_and_maybe_wait(
        client, resolve_session(client, args.session), args.message, args
    )


def cmd_wait(client, args) -> int:
    session_id = resolve_session(client, args.session)
    detail = client.get(f"/sessions/{session_id}", limit=5)
    calls = chat_calls(detail)
    # Wait for whatever runs now; if nothing does, report the latest reply.
    before = {c["id"]: c["status"] for c in calls}
    if not any(c["status"] == "in_progress" for c in calls) and calls:
        before.pop(calls[-1]["id"])
    call = wait_for_turn(client, session_id, before, args.timeout, quiet=args.json)
    if call is None:
        echo(f"Still working after {args.timeout:.0f}s.", file=sys.stderr)
        return 3
    echo(json.dumps(call, indent=2) if args.json else "", end="")
    if not args.json:
        end_progress()
        print_reply(call, session_id)
    return 0


def _read_text_source(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    return Path(path).read_text(encoding="utf-8")


def _select_from_candidates(
    entries: list[tuple[str, list[dict]]],
    *,
    expected_call_id: str,
    empty_error: str,
) -> tuple[str, list[dict]]:
    by_id: dict[str, list[dict]] = {}
    digests: dict[str, str] = {}
    for cid, batch in entries:
        if not cid:
            continue
        canonical = json.dumps(batch, sort_keys=True, separators=(",", ":"))
        if cid in by_id and digests[cid] != canonical:
            raise ValueError(
                f"Conflicting approval batches found for call ID {cid!r} in --from-show snapshot"
            )
        by_id[cid] = batch
        digests[cid] = canonical
    if not by_id:
        raise ValueError(empty_error)
    if expected_call_id:
        if expected_call_id in by_id:
            return expected_call_id, by_id[expected_call_id]
        raise ValueError(
            f"Call ID {expected_call_id!r} was not found in the --from-show snapshot"
        )
    if len(by_id) > 1:
        ids = ", ".join(sorted(by_id))
        raise ValueError(
            f"Multiple pending approval call IDs found in --from-show snapshot ({ids}); "
            "pass --call-id <id> to select one explicitly"
        )
    cid = next(iter(by_id))
    return cid, by_id[cid]


def _extract_approval_from_show(
    text: str, expected_call_id: str = ""
) -> tuple[str, list[dict]]:
    """Parse reviewed (call_id, pending_approvals) from a locally saved ``show`` output.

    Never queries the server: uses only the snapshot the operator captured when
    inspecting the pending call, preserving the server's TOCTOU digest check.
    Fails closed when multiple distinct call IDs are present unless ``expected_call_id``
    selects one explicitly, or when the same call ID has conflicting batches.
    """
    stripped = text.strip()
    if not stripped:
        raise ValueError(
            "Empty --from-show input; capture `ergonaut-remote show <session>` first"
        )
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        candidates: list[tuple[str, list[dict]]] = []
        if "calls" in payload:
            candidates.extend(
                (
                    str(call.get("approval_call_id") or call.get("id") or ""),
                    call["pending_approvals"],
                )
                for call in chat_calls(payload)
                if call.get("status") == "awaiting_approval"
                and isinstance(call.get("pending_approvals"), list)
            )
            candidates.extend(
                (str(req["approval_call_id"]), req["approvals"])
                for req in payload.get("requests") or []
                if req.get("approval_call_id")
                and isinstance(req.get("approvals"), list)
            )
        elif (payload.get("approval_call_id") or payload.get("id")) and isinstance(
            payload.get("pending_approvals"), list
        ):
            candidates.append(
                (
                    str(payload.get("approval_call_id") or payload.get("id")),
                    payload["pending_approvals"],
                )
            )
        return _select_from_candidates(
            candidates,
            expected_call_id=expected_call_id,
            empty_error="No awaiting_approval call found in --from-show JSON",
        )

    pairs: list[tuple[str, list[dict]]] = []
    current_id = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("Approval call ID:"):
            current_id = line.removeprefix("Approval call ID:").strip()
        elif line.startswith("Approval batch:") and current_id:
            raw_batch = line.removeprefix("Approval batch:").strip()
            batch = json.loads(raw_batch)
            if isinstance(batch, list):
                pairs.append((current_id, batch))
            current_id = ""
    return _select_from_candidates(
        pairs,
        expected_call_id=expected_call_id,
        empty_error="No 'Approval call ID:' and 'Approval batch:' lines found in --from-show input",
    )


def _resolve_reviewed_approval(args) -> tuple[str, list[dict]]:
    """Return validated (shown_call_id, shown_approvals) from explicit CLI inputs only."""
    from_show = getattr(args, "from_show", "") or ""
    shown_call_id = (getattr(args, "shown_call_id", "") or "").strip()
    shown_approvals_raw = getattr(args, "shown_approvals", "") or ""
    shown_approvals_file = getattr(args, "shown_approvals_file", "") or ""

    if from_show:
        if shown_approvals_raw or shown_approvals_file:
            raise ValueError(
                "Pass either --from-show or --shown-approvals/--shown-approvals-file, not both"
            )
        call_id, approvals = _extract_approval_from_show(
            _read_text_source(from_show), expected_call_id=shown_call_id
        )
    else:
        if shown_approvals_raw and shown_approvals_file:
            raise ValueError(
                "Pass either --shown-approvals or --shown-approvals-file, not both"
            )
        if shown_approvals_file:
            shown_approvals_raw = _read_text_source(shown_approvals_file)
        if not shown_call_id or not shown_approvals_raw.strip():
            raise ValueError(
                "Review the pending batch with `ergonaut-remote show <session>` and supply "
                "--shown-call-id (or --call-id) and --shown-approvals "
                "(or --shown-approvals-file / --from-show)"
            )
        try:
            approvals = json.loads(shown_approvals_raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"--shown-approvals must be valid JSON: {exc.msg}"
            ) from None
        call_id = shown_call_id

    if not call_id or not isinstance(approvals, list) or not approvals:
        raise ValueError(
            "Reviewed approval evidence must include a non-empty call ID and non-empty approval batch list"
        )
    if not all(isinstance(item, dict) for item in approvals):
        raise ValueError("--shown-approvals must be a JSON list of approval objects")
    return call_id, approvals


def cmd_approve(client, args) -> int:
    call_id, approvals = _resolve_reviewed_approval(args)
    session_id = resolve_session(client, args.session)
    before = snapshot(client, session_id)
    body = {
        "approve": not args.deny,
        "shown_call_id": call_id,
        "shown_approvals": approvals,
    }
    turn = client.post(f"/sessions/{session_id}/approvals", body)
    if not args.wait and args.json:
        echo(json.dumps(turn, indent=2))
        return 0
    if not args.json:
        echo(
            ("Denied." if args.deny else "Approved.")
            + (" The turn continues." if turn.get("queued") else "")
        )
    if args.wait:
        call = wait_for_turn(client, session_id, before, args.timeout, quiet=args.json)
        if not args.json:
            end_progress()
        if call is None:
            echo(f"Still working after {args.timeout:.0f}s.", file=sys.stderr)
            return 3
        if args.json:
            echo(json.dumps(call, indent=2))
        else:
            print_reply(call, session_id)
    return 0


def cmd_close(client, args) -> int:
    has_evidence_flags = any(
        getattr(args, attr, "")
        for attr in (
            "shown_call_id",
            "shown_approvals",
            "shown_approvals_file",
            "from_show",
        )
    )
    if not args.deny_pending and has_evidence_flags:
        raise ValueError(
            "Pass --deny-pending when supplying approval evidence to `close`"
        )
    if args.deny_pending:
        call_id, approvals = _resolve_reviewed_approval(args)
        session_id = resolve_session(client, args.session)
        before = snapshot(client, session_id)
        client.post(
            f"/sessions/{session_id}/approvals",
            {
                "approve": False,
                "shown_call_id": call_id,
                "shown_approvals": approvals,
            },
        )
        call = wait_for_turn(client, session_id, before, args.timeout, quiet=args.json)
        if not args.json:
            end_progress()
        if call is None:
            echo(
                f"Denied pending approval, but the turn is still settling after {args.timeout:.0f}s; not closed yet.",
                file=sys.stderr,
            )
            return 3
        if call.get("status") == "awaiting_approval":
            raise ValueError(
                "The turn requested another approval after denial; inspect with `ergonaut-remote show` before closing."
            )
    else:
        session_id = resolve_session(client, args.session)
    out = client.post(f"/sessions/{session_id}/close")
    echo(json.dumps(out, indent=2) if args.json else "Archived.")
    return 0


def simple_post(path_template: str, done: str):
    def run(client, args) -> int:
        session_id = resolve_session(client, args.session)
        out = client.post(path_template.format(session_id))
        echo(json.dumps(out, indent=2) if args.json else done)
        return 0

    return run


def cmd_model(client, args) -> int:
    if args.session:
        session_id = resolve_session(client, args.session)
        client.post(f"/sessions/{session_id}/model", {"model": args.set or ""})
        echo(f"{session_id} now uses {args.set or 'the bot default'}")
        return 0
    models = client.get(f"/bots/{args.bot}/models")
    if args.json:
        echo(json.dumps(models, indent=2))
        return 0
    echo(f"default: {models['default']}")
    for m in models["models"]:
        echo(f"  {m['id']}  {m['label']}{'' if m['available'] else '  (no key)'}")
    return 0


def cmd_worker_log(client, args) -> int:
    session_id = resolve_session(client, args.session)
    log = client.get(f"/sessions/{session_id}/workers/{args.worker}/log")
    if args.json:
        echo(json.dumps(log, indent=2))
        return 0
    echo(
        f"# {log.get('title')} ({log.get('source') or 'log'}, {'live' if log.get('live') else 'as of its last check'})"
    )
    for entry in log.get("entries") or []:
        echo(f"[{entry.get('kind', '')}] {entry.get('text', '')}")
    if log.get("error"):
        echo(f"(couldn't read it live: {log['error']})")
    return 0


def cmd_costs(client, args) -> int:
    echo(
        json.dumps(
            client.get("/costs", days=args.days, bot=args.bot, limit=args.limit),
            indent=2,
        )
    )
    return 0


def cmd_inbox(client, args) -> int:
    data = client.get(
        "/attention/inbox",
        scope=args.scope,
        subject_type=args.subject_type,
        stage=args.stage,
        urgency=args.urgency,
        limit=args.limit,
    )
    if args.json:
        echo(json.dumps(data, indent=2))
        return 0
    echo(
        f"Attention inbox: {data.get('blocking_count', 0)} blocking, "
        f"{data.get('advisory_count', 0)} advisory"
    )
    for item in data.get("items") or []:
        scope_part = f" [{item['scope']}]" if item.get("scope") else ""
        echo(
            f"  {item['id']}  {item['stage']}/{item['urgency']} {item['kind']}{scope_part}: {item['title']}"
        )
        if item.get("summary"):
            echo(f"    {item['summary'][:200]}")
        if item.get("choices"):
            opts = ", ".join(f"{c.get('id')}:{c.get('label')}" for c in item["choices"])
            echo(f"    choices: {opts}")
    return 0


def cmd_attention_resolve(client, args) -> int:
    body: dict = {}
    if args.choice:
        body["choice_id"] = args.choice
    if args.payload_hash:
        body["payload_hash"] = args.payload_hash
    if args.payload:
        body["resolution_payload"] = json.loads(args.payload)
    out = client.post(f"/attention/{args.item_id}/resolve", body)
    echo(json.dumps(out, indent=2) if args.json else f"Resolved {out['id']}.")
    return 0


def cmd_attention_dismiss(client, args) -> int:
    out = client.post(
        f"/attention/{args.item_id}/dismiss",
        {"reason": args.reason},
    )
    echo(json.dumps(out, indent=2) if args.json else f"Dismissed {out['id']}.")
    return 0


def cmd_status(client, args) -> int:
    parsed = urllib.parse.urlsplit(client.url)
    if args.ensure_up and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(
            "--ensure-up only supports loopback servers (127.0.0.1, localhost, ::1)"
        )
    # Bound each health probe so an unreachable server cannot consume the wait budget.
    probe = Client(client.url, client.key, timeout=min(2, max(0.1, args.wait_timeout)))
    try:
        identity = probe.get("/auth/me")
    except ApiError as exc:
        if not args.ensure_up or exc.status != 0:
            raise
        if parsed.scheme != "http" or parsed.path not in {"", "/"}:
            raise ValueError(
                "Local auto-start requires an http URL without a path"
            ) from None
        sibling = Path(sys.executable).parent / "ergonaut"
        ergonaut_bin = (
            str(sibling)
            if sibling.is_file() and os.access(sibling, os.X_OK)
            else "ergonaut"
        )
        data = Path(os.environ.get("DATA_DIR", "~/.ergonaut")).expanduser()
        data.mkdir(mode=0o700, parents=True, exist_ok=True)
        log = data / "ergonaut-local.log"
        fd = os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "ab") as stream:
            proc = subprocess.Popen(  # noqa: S603 - fixed executable and validated loopback arguments
                [
                    ergonaut_bin,
                    "up",
                    "--local",
                    "--host",
                    parsed.hostname,
                    "--port",
                    str(parsed.port or 80),
                ],
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        deadline = time.monotonic() + args.wait_timeout
        while True:
            try:
                identity = probe.get("/auth/me")
                break
            except ApiError as retry:
                if retry.status != 0:
                    raise
                exit_code = proc.poll()
                if exit_code is not None:
                    raise ApiError(
                        0,
                        f"local ergonaut exited with status {exit_code} before becoming ready; see {log}",
                    ) from None
                if time.monotonic() >= deadline:
                    raise
                time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    result = {
        "url": client.url,
        "healthy": True,
        "authenticated": True,
        "user": identity,
    }
    echo(
        json.dumps(result, indent=2)
        if args.json
        else f"Healthy and authenticated: {client.url}"
    )
    return 0


def sanitized_remote(value: str) -> str:
    """Remove credentials before the git remote is sent or printed."""
    if "://" not in value:
        if re.match(r"^[A-Za-z]:[\\/]", value):
            return value
        match = re.fullmatch(
            r"(?:[^/@:\s]+@([^/:\s]+)|([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)):(.+)", value
        )
        if match:
            host_part = match[1] or match[2]
            value = f"ssh://{host_part}/{match[3].lstrip('/')}"
        else:
            return value
    parsed = urllib.parse.urlsplit(value)
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    return urllib.parse.urlunsplit(
        (
            parsed.scheme,
            host + (f":{parsed.port}" if parsed.port else ""),
            parsed.path,
            "",
            "",
        )
    )


def cmd_report_work(client, args) -> int:
    def git(*arguments):
        completed = subprocess.run(  # noqa: S603 - fixed git read operations; no shell
            ["git", "-C", args.cwd, *arguments],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        return completed.stdout.strip() if completed.returncode == 0 else ""

    root = git("rev-parse", "--show-toplevel") or str(Path(args.cwd).resolve())
    repo = args.repo or git("remote", "get-url", "origin") or root
    body = {
        "repo": sanitized_remote(repo),
        "repo_root": root,
        "branch": args.branch
        if args.branch is not None
        else git("branch", "--show-current"),
        "default_branch": args.default_branch
        if args.default_branch is not None
        else git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").removeprefix(
            "origin/"
        ),
        "summary": args.summary,
        "tags": [tag.strip() for tag in args.tags.split(",") if tag.strip()],
        "bot": args.bot,
        "title": args.title,
        "status": args.status,
        "source": args.source,
        "pr_url": args.pr_url,
    }
    if args.session:
        body["session_id"] = args.session
    result = client.post("/bots/spoke/report-work", body)
    echo(
        json.dumps(result, indent=2)
        if args.json
        else f"Reported {body['status']}: {result['session_id']} ({result['bot']})"
    )
    return 0


def cmd_api(client, args) -> int:
    body = json.loads(args.body) if args.body else None
    path = args.path if args.path.startswith("/") else f"/{args.path}"
    echo(json.dumps(client.call(args.method.upper(), path, body), indent=2))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ergonaut-remote",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--server", default="", help="a saved server by name (default: the default one)"
    )
    p.add_argument("--json", action="store_true", help="print the API's JSON")
    sub = p.add_subparsers(dest="command", required=True)

    def add(name, func, help_text, needs_client=True):
        cmd = sub.add_parser(name, help=help_text)
        cmd.set_defaults(func=func, needs_client=needs_client)
        return cmd

    def waits(cmd, default_wait=False):
        cmd.add_argument(
            "--wait",
            action="store_true",
            default=default_wait,
            help="wait for the reply and print it",
        )
        cmd.add_argument(
            "--timeout", type=float, default=900, help="seconds to wait (default 900)"
        )

    c = add(
        "status",
        cmd_status,
        "check health and authentication; optionally start a loopback server",
    )
    c.add_argument("--ensure-up", action="store_true")
    c.add_argument("--wait-timeout", type=float, default=60)
    c = add(
        "report-work",
        cmd_report_work,
        "report desktop work to an Ergonaut project spoke",
    )
    c.add_argument("--summary", required=True)
    for flag in ("repo", "tags", "bot", "title", "session", "pr-url"):
        c.add_argument("--" + flag, default="")
    c.add_argument("--branch", default=None)
    c.add_argument("--default-branch", default=None)
    c.add_argument("--cwd", default=".")
    c.add_argument("--status", choices=["active", "completed"], default="active")
    c.add_argument("--source", default="antigravity-desktop")
    c = add("login", cmd_login, "save a server and its API key", needs_client=False)
    c.add_argument("url")
    c.add_argument("--name", default="")
    c.add_argument(
        "--key", default="", help="the key (else ERGONAUT_API_KEY, else asked)"
    )
    c.add_argument("--default", action="store_true", help="make it the default server")
    add("servers", cmd_servers, "saved servers", needs_client=False)
    add("whoami", cmd_whoami, "who the key acts as, and the server's version")
    add("bots", cmd_bots, "bots you can use")
    c = add("bot", cmd_bot, "a bot's chats, skills, tools, schedules and tables")
    c.add_argument("name")
    c = add("threads", cmd_threads, "chats and threads, newest first")
    c.add_argument("--bot", default="")
    c.add_argument("--q", default="", help="search message text and titles")
    c.add_argument("--status", default="", help="active or completed")
    c.add_argument(
        "--bucket", default="", help="waiting, working, review, idle or resolved"
    )
    c.add_argument("--limit", type=int, default=30)
    c = add(
        "show",
        cmd_show,
        "a chat's transcript, workers, requests, PRs and pending approvals",
    )
    c.add_argument(
        "session",
        help="session id (or prefix), a chat link (https://host/s/<id>#m-<line>), or BOT / BOT:CHAT",
    )
    c.add_argument("--limit", type=int, default=30, help="messages (default 30)")
    c.add_argument(
        "--line",
        type=int,
        default=None,
        help="show the messages around this line (a link's #m-<line> does the same)",
    )
    c.add_argument(
        "--full", action="store_true", help="don't clip long blocks; include thinking"
    )
    c = add("new", cmd_new, "start a thread with a bot and send the first message")
    c.add_argument("bot")
    c.add_argument("message")
    c.add_argument("--title", default="")
    c.add_argument("--model", default="", help="provider/model from providers.yaml")
    c.add_argument("--interrupt", action="store_true", help=argparse.SUPPRESS)
    waits(c)
    c = add("send", cmd_send, "send a message to a chat (steers a running turn)")
    c.add_argument("session", help="session id (or prefix), or BOT / BOT:CHAT")
    c.add_argument("message")
    c.add_argument(
        "--attach",
        action="append",
        default=[],
        metavar="FILE",
        help="upload a local file and attach it to this message (repeatable)",
    )
    c.add_argument(
        "--interrupt", action="store_true", help="stop the running turn first"
    )
    waits(c)
    c = add("wait", cmd_wait, "wait for the running turn to finish and print the reply")
    c.add_argument("session")
    c.add_argument("--timeout", type=float, default=900)

    def add_approval_evidence_flags(cmd):
        cmd.add_argument(
            "--shown-call-id",
            "--call-id",
            dest="shown_call_id",
            default="",
            help="exact Approval call ID displayed by `show`",
        )
        cmd.add_argument(
            "--shown-approvals",
            default="",
            help="exact Approval batch JSON displayed by `show`",
        )
        cmd.add_argument(
            "--shown-approvals-file",
            default="",
            metavar="FILE",
            help="file (or '-' for stdin) containing the exact Approval batch JSON",
        )
        cmd.add_argument(
            "--from-show",
            default="",
            metavar="FILE",
            help="saved `ergonaut-remote show` output file (text or --json, or '-' for stdin); never re-fetches from the server",
        )

    c = add(
        "approve",
        cmd_approve,
        "approve (or --deny) the tool calls a turn is waiting on",
    )
    c.add_argument("session")
    c.add_argument("--deny", action="store_true")
    add_approval_evidence_flags(c)
    waits(c)
    for name, path, done, text in [
        ("stop", "/sessions/{}/stop", "Stopping.", "stop the running turn"),
        (
            "resume",
            "/sessions/{}/resume",
            "Resumed.",
            "retry a chat whose last turn failed",
        ),
    ]:
        c = add(name, simple_post(path, done), text)
        c.add_argument("session")
    c = add("close", cmd_close, "archive (resolve) a thread")
    c.add_argument("session")
    c.add_argument(
        "--deny-pending",
        action="store_true",
        help="deny a reviewed pending approval first (requires --shown-call-id/--shown-approvals or --from-show), then archive",
    )
    add_approval_evidence_flags(c)
    c.add_argument(
        "--timeout",
        type=float,
        default=120,
        help="seconds to wait for a denied approval turn to settle before closing (default 120)",
    )
    c = add("models", cmd_model, "models a bot's chats can use, or set a chat's model")
    c.add_argument("bot", nargs="?", default="")
    c.add_argument("--session", default="", help="set this chat's model")
    c.add_argument("--set", default="", help="provider/model ('' = the bot's default)")
    c = add("worker-log", cmd_worker_log, "a worker's recent output")
    c.add_argument("session")
    c.add_argument("worker")
    c = add("costs", cmd_costs, "usage and spend")
    c.add_argument("--days", type=int, default=7)
    c.add_argument("--bot", default="")
    c.add_argument(
        "--limit",
        type=int,
        default=None,
        help="max rows for usage.threads and agents.rows (server default 200)",
    )
    c = add("inbox", cmd_inbox, "open attention items across scopes")
    c.add_argument("--scope", default="")
    c.add_argument("--subject-type", default="")
    c.add_argument("--stage", default="", help="blocking or advisory")
    c.add_argument("--urgency", default="", help="low, normal, high or critical")
    c.add_argument("--limit", type=int, default=50)
    c = add("attention-resolve", cmd_attention_resolve, "resolve an attention item")
    c.add_argument("item_id")
    c.add_argument("--choice", default="", help="choice id from the item's choices")
    c.add_argument("--payload-hash", default="", help="expected payload SHA-256")
    c.add_argument("--payload", default="", help="JSON resolution_payload object")
    c = add("attention-dismiss", cmd_attention_dismiss, "dismiss an attention item")
    c.add_argument("item_id")
    c.add_argument("--reason", default="")
    c = add(
        "api",
        cmd_api,
        "call any API endpoint, e.g. ergonaut-remote api GET /bots/devbox/tree",
    )
    c.add_argument("method")
    c.add_argument("path")
    c.add_argument("body", nargs="?", default="", help="JSON body")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # --json and --server work anywhere on the line, not only before the command.
    flags = []
    for flag in ("--json",):
        while flag in argv:
            argv.remove(flag)
            flags.append(flag)
    if "--server" in argv[1:]:
        at = argv.index("--server")
        flags += argv[at : at + 2]
        del argv[at : at + 2]
    args = parser().parse_args(flags + argv)
    try:
        if not args.needs_client:
            return args.func(args)
        url, key = server(args.server, link=getattr(args, "session", "") or "")
        return args.func(Client(url, key), args)
    except (ApiError, ValueError, OSError) as e:
        echo(f"ergo: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
