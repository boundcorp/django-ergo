"""Read-only chat history for any Orca coding worker (docs/worker-tools.md).

Off unless ``DJANGO_ERGO["WORKER_CHAT_TOOLS_ENABLED"]`` is true. The token is
an Ergonaut signature for one worker of one starting bot, not an API key and
never an agent login. What it can read is exactly that bot's
``history_sources`` and ``linked_source`` for the chat's user: the same
functions the bot's own ``ergo_chat_history_*`` tools use. There is no
separate allow- or deny-list.
"""

from __future__ import annotations

import json
import logging
import shlex
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from django.core import signing
from django.utils import timezone

from django_ergo.bots import worker_checkin_hook
from django_ergo.conversation.engines import agy_workspace
from django_ergo.settings import api_settings

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.contrib.auth.models import AbstractBaseUser

    from django_ergo.bots.runtime import Bot

logger = logging.getLogger(__name__)

SALT = "worker-chat-tools-v1"
PURPOSE = "chat_history_read"
MAX_WORKER_ID = 200
SCRIPT_NAME = "ergo-worker-chat-mcp.py"
SERVER_NAME = "ergo-chats"
# The agent-agnostic spec every worker gets beside the proxy (token in env).
SPEC_NAME = "ergo-worker-mcp.json"
# Per-worker files each agent loads from the worktree (docs/worker-tools.md).
# Codex reads a trusted project's .codex/config.toml; agy reads
# <workspace>/.agents/mcp_config.json. Both were checked live on devbox.
CODEX_CONFIG = ".codex/config.toml"
AGY_CONFIG = agy_workspace.MCP_CONFIG
# agy asks before every MCP call and has no workspace allow-list; a workspace
# PreToolUse hook (https://antigravity.google/docs/hooks/) may answer
# "auto_approve". Ours does so only for this server's read-only tools.
AGY_HOOKS = agy_workspace.HOOKS
AGY_HOOK_NAME = "ergo-chat-tools-approve"
ERGO_AGY_HOOK_NAMES = frozenset({AGY_HOOK_NAME, worker_checkin_hook.HOOK_NAME})
APPROVE_FLAG = "--agy-approve"
# The tools the agy hook pre-approves: every one is a read (TOOL_NAMES in
# conversation/history_search_toolkit.py; a test keeps the two equal).
READ_ONLY_TOOLS = (
    "ergo_chat_history_sources",
    "ergo_chat_history_read",
    "ergo_chat_history_tail",
    "ergo_chat_history_around",
    "ergo_chat_history_open_link",
    "ergo_chat_history_by_date",
    "ergo_chat_history_search",
    "ergo_chat_history_tags",
    "ergo_chat_history_by_tag",
)
AGENTS = {"claude", "claude-code", "omp", "codex", "antigravity", "agy"}
# agy lists a workspace server's tools as "Lazy:" names under "# ergo-chats" in
# its prompt, not as tools of their own; the model reaches them only through
# agy's call_mcp_tool. agy also starts workspace MCP servers only when the first
# conversation starts, so the first prompt can be built before ergo-chats is up:
# then neither the list nor call_mcp_tool is there. On 2026-12-06 agy workers
# 635851a1 and fd93ed56 both reported the tools missing. The brief says how to
# call them, with the proxy's `call` mode (same token, same read-only tools) as
# a shell fallback.
AGY_BRIEF_NOTE = (
    "Ergo chat history (read-only): this worktree's `ergo-chats` MCP server "
    "has ergo_chat_history_sources, _search, _read, _around, _by_date, _tail, "
    "_open_link, _tags and _by_tag. agy loads them lazily: they appear under `# ergo-chats` / "
    "`Lazy:` in your MCP servers list, not as separate tools. If you have "
    'call_mcp_tool, call them with it, e.g. {"ServerName": "ergo-chats", '
    '"ToolName": "ergo_chat_history_sources", "Arguments": {"limit": 20}}. '
    "If call_mcp_tool or the list is missing (agy can start the server after "
    "your first prompt was built), run the same tools from the worktree root: "
    "`python3 ergo-worker-chat-mcp.py call ergo_chat_history_sources "
    "'{\"limit\": 20}'` (any tool name, arguments as one JSON object; it "
    "prints the result). Don't report the tools missing before trying both."
)
CHECKIN_SCRIPT_NAME = worker_checkin_hook.SCRIPT_NAME
CHECKIN_CONFIG_NAME = worker_checkin_hook.CONFIG_NAME
# Every path install_workspace_mcp or install_worker_checkin_hook can write:
# the only ones cleanup removes.
WORKSPACE_FILES = (
    SCRIPT_NAME,
    SPEC_NAME,
    CHECKIN_SCRIPT_NAME,
    CHECKIN_CONFIG_NAME,
    ".mcp.json",
    "mcp.json",
    CODEX_CONFIG,
    AGY_CONFIG,
    AGY_HOOKS,
)
# omp 18.12.6 disables a project mcp.json whose $schema is not this exact URL.
OMP_MCP_SCHEMA = (
    "https://raw.githubusercontent.com/can1357/oh-my-pi/main/"
    "packages/coding-agent/src/config/mcp-schema.json"
)
_OFF = "worker chat tools are off"
_REJECTED = "invalid or expired chat-tools token"
_BAD_WORKER = "worker_id is required"
_BAD_BOT = "bot is required"
_NO_BOT = "starting bot is not loaded"
_NO_URL = "worker chat tools URL is not set"

# Stdlib proxy the agent starts. The token stays in the process env, never in
# this file. It does not follow redirects and does not print the token. With
# --agy-approve it is instead agy's PreToolUse hook (reads one event on stdin).
PROXY_SOURCE = (
    r'''"""Stdio MCP proxy to Ergonaut's worker chat-history endpoint."""
import json
import os
import sys
import urllib.request

URL = os.environ.get("ERGO_CHAT_TOOLS_URL", "")
TOKEN = os.environ.get("ERGO_CHAT_TOOLS_TOKEN", "")
SERVER = "__SERVER__"
SPEC = "__SPEC__"
READ_ONLY = set(__READ_ONLY__)


def approve_hook():
    """agy PreToolUse hook: auto-approve only SERVER's read-only tools.

    Anything else gets "allow", which defers to agy's own policy (it asks)."""
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        event = {}
    call = event.get("toolCall") if isinstance(event, dict) else None
    call = call if isinstance(call, dict) else {}
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    ours = (
        call.get("name") == "call_mcp_tool"
        and args.get("ServerName") == SERVER
        and args.get("ToolName") in READ_ONLY
    )
    decision = "auto_approve" if ours else "allow"
    reason = "read-only Ergo chat history" if ours else "not an Ergo chat-history read"
    sys.stdout.write(json.dumps({"decision": decision, "reason": reason}) + "\n")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post(request, url, token):
    """One JSON-RPC request to Ergonaut; its response dict, or an error dict."""
    unavailable = {"code": -32000, "message": "chat tools unavailable"}
    outgoing = urllib.request.Request(
        url,
        data=json.dumps(request).encode(),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(
            outgoing, timeout=120
        ) as resp:
            payload = json.loads(resp.read().decode())
    except Exception:
        return {"error": unavailable}
    if not isinstance(payload, dict) or (
        "result" not in payload and "error" not in payload
    ):
        return {"error": unavailable}
    return payload


def _send(req_id, result=None, error=None):
    body = {"jsonrpc": "2.0", "id": req_id}
    if error is not None:
        body["error"] = error
    else:
        body["result"] = result
    sys.stdout.write(json.dumps(body) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if "id" not in request:
            continue
        if not URL or not TOKEN:
            _send(
                request["id"],
                error={"code": -32000, "message": "worker chat tools are off"},
            )
            continue
        payload = _post(request, URL, TOKEN)
        payload["jsonrpc"] = "2.0"
        payload["id"] = request["id"]
        sys.stdout.write(json.dumps(payload) + "\n")
        sys.stdout.flush()


def call(argv):
    """`python3 ergo-worker-chat-mcp.py call <tool> ['<json args>']`: one
    read-only tool call from a shell, for an agent whose MCP client didn't
    load the server. Prints the tool's text; exit 1 on an error. The token
    comes from the env, else from the spec file beside this script."""
    if not argv or argv[0] not in READ_ONLY:
        sys.stderr.write("usage: call <tool> ['<json args>']; tools: ")
        sys.stderr.write(", ".join(sorted(READ_ONLY)) + "\n")
        return 2
    try:
        arguments = json.loads(argv[1]) if len(argv) > 1 else {}
    except ValueError:
        arguments = None
    if not isinstance(arguments, dict):
        sys.stderr.write("arguments must be one JSON object\n")
        return 2
    url, token = URL, TOKEN
    if not url or not token:
        spec = os.path.join(os.path.dirname(os.path.abspath(__file__)), SPEC)
        try:
            with open(spec) as fh:
                env = json.load(fh)["mcpServers"][SERVER]["env"]
            url = env["ERGO_CHAT_TOOLS_URL"]
            token = env["ERGO_CHAT_TOOLS_TOKEN"]
        except (OSError, ValueError, KeyError, TypeError):
            sys.stderr.write("worker chat tools are off\n")
            return 1
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": argv[0], "arguments": arguments},
    }
    payload = _post(request, url, token)
    if "error" in payload:
        error = payload["error"]
        message = error.get("message") if isinstance(error, dict) else error
        sys.stderr.write(str(message) + "\n")
        return 1
    result = payload.get("result") or {}
    content = result.get("content") if isinstance(result, dict) else None
    texts = [
        str(item.get("text", ""))
        for item in content or []
        if isinstance(item, dict) and item.get("type") == "text"
    ]
    sys.stdout.write("\n".join(texts) + "\n")
    return 1 if isinstance(result, dict) and result.get("isError") else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["__FLAG__"]:
        approve_hook()
    elif sys.argv[1:2] == ["call"]:
        sys.exit(call(sys.argv[2:]))
    else:
        main()
'''.replace("__SERVER__", SERVER_NAME)
    .replace("__READ_ONLY__", repr(READ_ONLY_TOOLS))
    .replace("__FLAG__", APPROVE_FLAG)
    .replace("__SPEC__", SPEC_NAME)
)


class ChatToolsError(PermissionError):
    """The flag is off, the token is bad, or the chat is out of scope."""


def enabled() -> bool:
    return bool(getattr(api_settings, "WORKER_CHAT_TOOLS_ENABLED", False))


def ttl_seconds() -> int:
    return int(getattr(api_settings, "WORKER_CHAT_TOOLS_TTL_SECONDS", 2 * 60 * 60))


def tools_url() -> str:
    return str(getattr(api_settings, "WORKER_CHAT_TOOLS_URL", "") or "").rstrip("/")


def owner_labels(user: AbstractBaseUser) -> set[str]:
    labels = {user.get_username()}
    email = getattr(user, "email", "") or ""
    if email:
        labels.add(email)
    return {label for label in labels if label}


def mint_token(user: AbstractBaseUser, worker_id: str, bot_name: str) -> str:
    """A signed token for one worker of one starting bot. Refused while off.

    An empty bot name is refused. A household name is not: scope is the
    starting bot's own history functions, not a name list.
    """
    if not enabled():
        raise ChatToolsError(_OFF)
    worker = str(worker_id or "").strip()
    bot = str(bot_name or "").strip()
    if not worker or len(worker) > MAX_WORKER_ID:
        raise ChatToolsError(_BAD_WORKER)
    if not bot:
        raise ChatToolsError(_BAD_BOT)
    payload = {
        "purpose": PURPOSE,
        "uid": user.pk,
        "labels": sorted(owner_labels(user)),
        "worker": worker,
        "bot": bot,
    }
    return signing.dumps(payload, salt=SALT)


def read_token(token: str) -> dict:
    if not enabled():
        raise ChatToolsError(_OFF)
    try:
        payload = signing.loads(token, salt=SALT, max_age=ttl_seconds())
    except signing.BadSignature as exc:
        raise ChatToolsError(_REJECTED) from exc
    if not isinstance(payload, dict) or payload.get("purpose") != PURPOSE:
        raise ChatToolsError(_REJECTED)
    if not payload.get("uid") or not payload.get("worker") or not payload.get("bot"):
        raise ChatToolsError(_REJECTED)
    return payload


def starting_bot(registry, name: str) -> Bot | None:
    """The loaded starting bot, or None (fail closed: nothing is readable)."""
    name = str(name or "")
    getter = getattr(registry, "get", None)
    if not name or getter is None:
        return None
    try:
        bot = getter(name)
    except (KeyError, LookupError):
        return None
    if getattr(bot, "name", None) != name:
        return None
    if not hasattr(bot, "history_sources") or not hasattr(bot, "linked_source"):
        return None
    return bot


def _audit(worker: str, tool: str, *, ok: bool, source: str = "") -> None:
    logger.info(
        "worker_chat_tools worker=%s tool=%s ok=%s source=%s at=%s",
        worker,
        tool,
        ok,
        source[:80],
        timezone.now().isoformat(),
    )


def call_tool(token: str, tool_name: str, arguments: dict, registry) -> str:
    """Run one history tool inside the starting bot's own scope.

    Raises ChatToolsError. Write tools are not registered, and any other name
    is refused before the toolkit runs.
    """
    from django.contrib.auth import get_user_model

    from django_ergo.conversation.history_search_toolkit import TOOL_NAMES
    from django_ergo.conversation.history_search_toolkit import MessageHistoryToolkit

    payload = read_token(token)
    worker = str(payload.get("worker") or "")
    if tool_name not in TOOL_NAMES:
        _audit(worker, tool_name, ok=False)
        msg = f"unknown tool {tool_name}"
        raise ChatToolsError(msg)
    user = get_user_model().objects.filter(pk=payload["uid"]).first()
    if user is None or set(payload["labels"]) != owner_labels(user):
        _audit(worker, tool_name, ok=False)
        msg = "token owner is gone"
        raise ChatToolsError(msg)
    bot = starting_bot(registry, str(payload["bot"]))
    if bot is None:
        _audit(worker, tool_name, ok=False)
        raise ChatToolsError(_NO_BOT)
    anchor = SimpleNamespace(user_id=user.pk, bot_name=bot.name)
    toolkit = MessageHistoryToolkit(
        [],
        source_loader=lambda: bot.history_sources(anchor),
        link_loader=lambda session_id: bot.linked_source(anchor, session_id),
    )
    try:
        result = toolkit.execute_tool(tool_name, arguments or {})
    except Exception as exc:
        _audit(worker, tool_name, ok=False)
        raise ChatToolsError(str(exc)) from exc
    source = str(
        (arguments or {}).get("source_id") or (arguments or {}).get("link") or ""
    )
    _audit(worker, tool_name, ok=True, source=source)
    return result


def server_spec(script_path: str, token: str, url: str) -> dict:
    """Stdio server spec. The token stays in env, not in argv."""
    return {
        "command": "python3",
        "args": [script_path],
        "env": {
            "ERGO_CHAT_TOOLS_TOKEN": token,
            "ERGO_CHAT_TOOLS_URL": url,
        },
    }


def _toml_string(value: str) -> str:
    """A TOML basic string (JSON string escapes are valid TOML)."""
    return json.dumps(str(value))


def codex_config(spec: dict) -> str:
    """Codex ``[mcp_servers]`` table. The tools are read-only, so calls are
    pre-approved; otherwise ``codex exec`` refuses them under approval
    ``never`` and the TUI asks on every call."""
    lines = [
        "# Written by Ergo for one Orca worker; removed when the worker ends.",
        f"[mcp_servers.{SERVER_NAME}]",
        f"command = {_toml_string(spec['command'])}",
        "args = [" + ", ".join(_toml_string(a) for a in spec["args"]) + "]",
        'default_tools_approval_mode = "approve"',
        "",
        f"[mcp_servers.{SERVER_NAME}.env]",
    ]
    lines += [f"{key} = {_toml_string(value)}" for key, value in spec["env"].items()]
    return "\n".join(lines) + "\n"


def agy_hooks(script_path: str) -> str:
    """agy's workspace ``hooks.json``: one PreToolUse hook on lazy MCP calls
    (``call_mcp_tool``) that pre-approves only the read-only chat tools."""
    command = f"python3 {shlex.quote(script_path)} {APPROVE_FLAG}"
    return agy_workspace.pre_tool_use_hooks(
        AGY_HOOK_NAME, command, matcher="call_mcp_tool"
    )


def agy_worker_hooks(
    root: str, *, include_chat_tools: bool = False, include_checkin: bool = True
) -> str:
    """Build agy's workspace ``hooks.json`` combining chat-tools and check-in hooks."""
    entries: list[tuple[str, str, str, int]] = []
    if include_chat_tools:
        chat_script = str(Path(root) / SCRIPT_NAME)
        entries.append(
            (
                AGY_HOOK_NAME,
                f"python3 {shlex.quote(chat_script)} {APPROVE_FLAG}",
                "call_mcp_tool",
                10,
            )
        )
    if include_checkin:
        checkin_script = str(Path(root) / CHECKIN_SCRIPT_NAME)
        entries.append(
            (
                worker_checkin_hook.HOOK_NAME,
                f"python3 {shlex.quote(checkin_script)} {worker_checkin_hook.APPROVE_FLAG}",
                "run_command",
                10,
            )
        )
    return agy_workspace.pre_tool_use_hooks_bundle(entries)


def merge_agy_hooks(
    existing_text: str | None,
    *,
    root: str,
    include_chat_tools: bool,
    include_checkin: bool,
) -> str:
    """Merge Ergo's PreToolUse hooks into existing ``.agents/hooks.json`` text."""
    base: dict[str, object] = {}
    if existing_text and existing_text.strip():
        try:
            parsed = json.loads(existing_text)
        except ValueError as exc:
            msg = f"Existing {AGY_HOOKS} is not valid JSON"
            raise ValueError(msg) from exc
        if not isinstance(parsed, dict):
            msg = f"Existing {AGY_HOOKS} must be a JSON object"
            raise ValueError(msg)
        base = {k: v for k, v in parsed.items() if k not in ERGO_AGY_HOOK_NAMES}
    ergo = json.loads(
        agy_worker_hooks(
            root,
            include_chat_tools=include_chat_tools,
            include_checkin=include_checkin,
        )
    )
    base.update(ergo)
    return json.dumps(base, indent=2) + "\n"


def workspace_files(
    agent: str,
    token: str,
    url: str,
    script_path: str,
    *,
    existing_hooks: str | None = None,
) -> dict[str, str]:
    """Files this agent auto-loads, plus the proxy and an agent-agnostic spec.

    Every file is inside the worktree; nothing user-global. An unknown agent
    gets nothing. See docs/worker-tools.md.
    """
    if agent not in AGENTS:
        return {}
    spec = server_spec(script_path, token, url)
    claude = json.dumps({"mcpServers": {SERVER_NAME: spec}}, indent=2) + "\n"
    files = {
        SCRIPT_NAME: PROXY_SOURCE,
        SPEC_NAME: claude,
    }
    if agent in {"claude", "claude-code"}:
        files[".mcp.json"] = claude
    elif agent == "codex":
        files[CODEX_CONFIG] = codex_config(spec)
    elif agent in {"antigravity", "agy"}:
        files[AGY_CONFIG] = claude
        files[AGY_HOOKS] = (
            merge_agy_hooks(
                existing_hooks,
                root=str(Path(script_path).parent),
                include_chat_tools=True,
                include_checkin=False,
            )
            if existing_hooks is not None
            else agy_hooks(script_path)
        )
    else:
        files["mcp.json"] = (
            json.dumps(
                {
                    "$schema": OMP_MCP_SCHEMA,
                    "mcpServers": {
                        SERVER_NAME: {
                            "command": spec["command"],
                            "args": spec["args"],
                            "env": spec["env"],
                        }
                    },
                },
                indent=2,
            )
            + "\n"
        )
    return files


def brief_note(agent: str) -> str:
    """Text to add to a worker's brief once its chat tools are attached: how
    agy reaches lazy MCP tools. Other agents list the tools natively."""
    return AGY_BRIEF_NOTE if agent in {"antigravity", "agy"} else ""


def _write_relative_files(
    root: str,
    files: dict[str, str],
    write: Callable[[str, str, str, bytes], object],
) -> list[str]:
    written: list[str] = []
    for rel, text in files.items():
        folder, _, name = rel.rpartition("/")
        write(root, folder or ".", name, text.encode())
        written.append(rel)
    return written


def _local_write(base: str, folder: str, name: str, data: bytes) -> None:
    dest = Path(base) / folder / name if folder != "." else Path(base) / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)


def install_workspace_mcp(  # noqa: PLR0913
    root: str,
    agent: str,
    token: str,
    url: str,
    write: Callable[[str, str, str, bytes], object],
    *,
    existing_hooks: str | None = None,
) -> list[str]:
    """Write MCP files under ``root`` via ``write(root, folder, name, data)``.

    Refused while the flag is off or the URL is empty. Does not write
    user-global config.
    """
    if not enabled():
        raise ChatToolsError(_OFF)
    if not url:
        raise ChatToolsError(_NO_URL)
    script_path = str(Path(root) / SCRIPT_NAME)
    return _write_relative_files(
        root,
        workspace_files(agent, token, url, script_path, existing_hooks=existing_hooks),
        write,
    )


def install_worker_checkin_hook(  # noqa: PLR0913
    root: str,
    agent: str,
    write: Callable[[str, str, str, bytes], object],
    *,
    include_chat_tools: bool = False,
    binding: dict[str, str] | None = None,
    existing_hooks: str | None = None,
) -> list[str]:
    """Install agy's sibling Orca check-in PreToolUse hook under ``root``."""
    if agent not in {"antigravity", "agy"}:
        return []
    hook_source = Path(worker_checkin_hook.__file__).read_text(encoding="utf-8")
    files = {
        CHECKIN_SCRIPT_NAME: hook_source,
        AGY_HOOKS: merge_agy_hooks(
            existing_hooks,
            root=root,
            include_chat_tools=include_chat_tools,
            include_checkin=True,
        ),
    }
    if binding is not None:
        files[CHECKIN_CONFIG_NAME] = json.dumps(binding, indent=2) + "\n"
    return _write_relative_files(root, files, write)


def write_worker_checkin_binding(
    root: str,
    binding: dict[str, str],
    write: Callable[[str, str, str, bytes], object],
) -> str:
    """Write the per-worker check-in binding file under ``root``."""
    text = json.dumps(binding, indent=2) + "\n"
    _write_relative_files(root, {CHECKIN_CONFIG_NAME: text}, write)
    return CHECKIN_CONFIG_NAME


def _read_local_hooks(root: Path) -> str | None:
    hooks_path = root / AGY_HOOKS
    if hooks_path.is_symlink():
        msg = f"refusing to read symlinked {AGY_HOOKS}"
        raise ValueError(msg)
    if hooks_path.is_file():
        return hooks_path.read_text(encoding="utf-8")
    return None


def write_workspace_mcp(worktree: Path, agent: str, token: str, url: str) -> list[Path]:
    """Local install used by tests and a same-host launcher."""
    root = Path(worktree)
    existing_hooks = (
        _read_local_hooks(root) if agent in {"antigravity", "agy"} else None
    )
    return [
        root / rel
        for rel in install_workspace_mcp(
            str(root), agent, token, url, _local_write, existing_hooks=existing_hooks
        )
    ]


def write_worker_checkin_hook(
    worktree: Path,
    agent: str,
    *,
    include_chat_tools: bool = False,
    binding: dict[str, str] | None = None,
) -> list[Path]:
    """Local check-in hook install used by tests and same-host callers."""
    root = Path(worktree)
    existing_hooks = (
        _read_local_hooks(root) if agent in {"antigravity", "agy"} else None
    )
    if binding is None and agent in {"antigravity", "agy"}:
        cfg = root / CHECKIN_CONFIG_NAME
        if cfg.is_symlink():
            msg = f"refusing to remove symlinked {CHECKIN_CONFIG_NAME}"
            raise ValueError(msg)
        if cfg.is_file():
            cfg.unlink()
    return [
        root / rel
        for rel in install_worker_checkin_hook(
            str(root),
            agent,
            _local_write,
            include_chat_tools=include_chat_tools,
            binding=binding,
            existing_hooks=existing_hooks,
        )
    ]
