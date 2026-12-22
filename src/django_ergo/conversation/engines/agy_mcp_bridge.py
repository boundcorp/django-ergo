"""The MCP server agy starts for a delegated turn: it relays to Ergo, which runs the tools.

agy (unmodified, with its own agent loop) starts this script from the turn's
MCP config, over stdio. Each ``tools/list`` and ``tools/call`` is sent to the
Ergo process that started agy, over the turn's Unix socket with the turn's
token. Ergo runs the bot's own tool, with its approval checks, and the
answer comes back here unchanged (see ``conversation.delegate``).

Unlike ``claude_code_mcp`` (a list-only stub for the Claude Code shim), this
server's calls really run: agy owns the loop and Ergo is its tool provider.

With ``--hook`` it is instead the turn's agy PreToolUse hook (one event on
stdin, one decision on stdout): agy may call only this server's tools
(``call_mcp_tool`` on ``ergo``) and every other agy tool is denied. This backs
up the ``--settings`` deny rules, which on agy 1.5.25 don't cover every agy
tool (``search_web`` ran under them).

Standard library only: it runs as a plain script, outside Django.
Usage: ``python agy_mcp_bridge.py <socket path>``; the token is in
``ERGO_BRIDGE_TOKEN``. ``python agy_mcp_bridge.py --hook`` for the hook.
"""

import json
import os
import socket
import sys

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "ergo"  # engines.agy_delegate.MCP_SERVER_NAME
HOOK_FLAG = "--hook"
# A tool call may wait on a long tool; Ergo's own turn timeout bounds it.
RELAY_TIMEOUT_SECONDS = 3600


def relay(path: str, token: str, method: str, params: dict) -> dict:
    """One request to Ergo; its ``result`` (or a tool error when Ergo is gone)."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(RELAY_TIMEOUT_SECONDS)
            conn.connect(path)
            request = {"token": token, "method": method, "params": params}
            conn.sendall(json.dumps(request).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
        reply = json.loads(data or b"{}")
    except (OSError, ValueError) as exc:
        reply = {"error": f"Ergo is unavailable ({type(exc).__name__})"}
    if "result" in reply:
        return reply["result"]
    if method == "tools/list":
        return {"tools": []}
    text = str(reply.get("error") or "Ergo gave no answer")
    return {"isError": True, "content": [{"type": "text", "text": text}]}


def hook_decision(event, server_name: str = SERVER_NAME) -> dict:
    """The PreToolUse answer: defer to agy's policy (which ``--settings`` allows)
    for this server's tools, deny anything else. agy runs a tool whose hook
    fails, so any bad input is a deny, never an error."""
    expected = server_name or SERVER_NAME
    name = ""
    try:
        call = event.get("toolCall") or {}
        name = str(call.get("name") or "")
        args = call.get("args") or {}
        if name == "call_mcp_tool" and args.get("ServerName") == expected:
            return {"decision": "allow", "reason": "an Ergo bot tool"}
    except Exception:  # noqa: BLE001, S110 — denied below
        pass
    what = name[:80] or "That tool"
    return {
        "decision": "deny",
        "reason": f"{what} is not available in an Ergo bot turn; "
        f"use the {expected} MCP server's tools.",
    }


def hook(server_name: str = SERVER_NAME) -> None:
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except Exception:  # noqa: BLE001
        event = {}
    sys.stdout.write(json.dumps(hook_decision(event, server_name=server_name)) + "\n")
    sys.stdout.flush()


def main() -> None:
    path = sys.argv[1]
    token = os.environ.get("ERGO_BRIDGE_TOKEN", "")
    server_name = os.environ.get("ERGO_MCP_SERVER_NAME") or SERVER_NAME
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            continue
        method = request.get("method")
        if "id" not in request:
            continue  # notifications need no answer
        if method == "initialize":
            result = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": server_name, "version": "1"},
            }
        elif method in ("tools/list", "tools/call"):
            result = relay(path, token, method, request.get("params") or {})
        elif method == "ping":
            result = {}
        else:
            reply = {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {"code": -32601, "message": f"Unknown method {method}"},
            }
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
            continue
        reply = {"jsonrpc": "2.0", "id": request["id"], "result": result}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    _args = sys.argv[1:]
    if _args and _args[0] == HOOK_FLAG:
        hook(_args[1] if len(_args) > 1 and _args[1] else SERVER_NAME)
    else:
        main()
