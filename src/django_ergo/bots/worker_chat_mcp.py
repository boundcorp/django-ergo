"""Stdio MCP server any coding worker starts for read-only Ergonaut chat history.

See docs/worker-tools.md. The token is ``ERGO_CHAT_TOOLS_TOKEN``. This process
never reads an agent's credential files. It refuses every call while
``WORKER_CHAT_TOOLS_ENABLED`` is off. Bots come from the process registry;
with none loaded, every chat is out of scope.
"""

from __future__ import annotations

import json
import os
import sys


def _tools() -> list[dict]:
    from django_ergo.conversation.history_search_toolkit import TOOLS

    listed = []
    for tool in TOOLS:
        properties = {}
        required = []
        for name, spec in (tool.get("parameters") or {}).items():
            properties[name] = {
                "type": spec.get("type", "string"),
                "description": spec.get("description", ""),
            }
            if spec.get("required"):
                required.append(name)
        listed.append(
            {
                "name": tool["name"],
                "description": tool["description"],
                "inputSchema": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            }
        )
    return listed


def handle(request: dict, *, token: str, definitions) -> dict:
    from django_ergo.bots.worker_chat_access import ChatToolsError
    from django_ergo.bots.worker_chat_access import call_tool

    method = request.get("method")
    if method == "initialize":
        return {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ergo-chats", "version": "1"},
        }
    if method == "tools/list":
        return {"tools": _tools()}
    if method == "ping":
        return {}
    if method != "tools/call":
        msg = f"Unknown method {method}"
        raise KeyError(msg)
    params = request.get("params") or {}
    try:
        text = call_tool(
            token,
            str(params.get("name") or ""),
            params.get("arguments") or {},
            definitions,
        )
    except ChatToolsError as exc:
        return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
    return {"content": [{"type": "text", "text": text}]}


def main() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ergonaut.settings")
    import django

    django.setup()
    from django_ergo.bots.webhooks import get_registry

    token = os.environ.get("ERGO_CHAT_TOOLS_TOKEN", "")
    registry = get_registry()
    if registry is None:
        definitions = {}
        sys.stderr.write("ergo-chats: no bot registry in this process\n")
    else:
        definitions = {name: bot.definition for name, bot in registry.bots.items()}
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if "id" not in request:
            continue
        try:
            result = handle(request, token=token, definitions=definitions)
            reply = {"jsonrpc": "2.0", "id": request["id"], "result": result}
        except KeyError as exc:
            reply = {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {"code": -32601, "message": str(exc)},
            }
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
