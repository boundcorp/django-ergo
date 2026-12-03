#!/usr/bin/env python3
"""A stand-in for Google's agy in headless stream-json mode, for tests.

It does what the real CLI is expected to do with a delegated turn: read one
stream-json user event, start the MCP servers in the workspace's
``.agents/mcp_config.json``, run its own "loop" (a scripted plan) calling
their tools, print stream-json events and a final ``result``.

Env: ``FAKE_AGY_PLAN`` (JSON file: a list of steps), ``FAKE_AGY_LOG`` (JSON
lines it appends to). Steps: ``{"call": name, "arguments": {...}}``,
``{"sleep": seconds}``, ``{"reply": text}``, ``{"fail": message}``,
``{"read_login": true}`` (reads $HOME/.gemini, as the real agy reads its own login).
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def log(entry):
    with Path(os.environ["FAKE_AGY_LOG"]).open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def emit(event):
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


class Mcp:
    def __init__(self, spec):
        env = {**os.environ, **(spec.get("env") or {})}
        self.proc = subprocess.Popen(
            [spec["command"], *spec.get("args", [])],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
            text=True,
        )
        self.next_id = 0

    def request(self, method, params=None):
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())["result"]


def main():
    args = sys.argv[1:]
    settings = json.loads(args[args.index("--settings") + 1])
    event = json.loads(sys.stdin.readline())
    prompt = event["message"]["content"][0]["text"]
    rules_path = Path(".agents/rules/ergo-bot.md")
    log(
        {
            "argv": args,
            "pid": os.getpid(),
            "settings": settings,
            "prompt": prompt,
            "rules": rules_path.read_text() if rules_path.exists() else "",
        }
    )
    config = json.loads(Path(".agents/mcp_config.json").read_text())
    server = Mcp(config["mcpServers"]["ergo"])
    server.request("initialize", {"protocolVersion": "2024-11-05"})
    tools = [t["name"] for t in server.request("tools/list", {})["tools"]]
    log({"tools": tools})
    emit({"event": "init", "conversation_id": "conv-1"})
    plan = json.loads(Path(os.environ["FAKE_AGY_PLAN"]).read_text())
    reply = ""
    for step in plan:
        if "call" in step:
            emit({"event": "step_update", "tool": step["call"], "status": "running"})
            result = server.request(
                "tools/call",
                {"name": step["call"], "arguments": step.get("arguments", {})},
            )
            log({"call": step["call"], "result": result})
        elif "sleep" in step:
            time.sleep(step["sleep"])
        elif "reply" in step:
            reply = step["reply"]
        elif "read_login" in step:
            login = (
                Path(os.environ["HOME"]) / ".gemini/antigravity-cli/credentials.json"
            )
            log({"read_login": login.read_text()})
        elif "fail" in step:
            emit(
                {
                    "event": "result",
                    "result": {
                        "status": "ERROR",
                        "response": "",
                        "error": step["fail"],
                    },
                }
            )
            return 1
    emit(
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": reply,
                "conversation_id": "conv-1",
                "usage": {"input_tokens": 120, "output_tokens": 30},
            },
        }
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
