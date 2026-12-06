"""The agy delegate engine: Google's agy CLI runs a whole bot turn.

This is not a model backend. Ergo never sends agy a model request, a tool
result or another agent's loop to continue. Per turn it starts the
unmodified ``agy`` binary once, in headless stream-json mode, with:

- the bot's instructions as a workspace rule (or in the prompt),
- the conversation so far and the new message as one prompt,
- an MCP server (``agy_mcp_bridge``) through which agy calls the bot's own
  tools, which Ergo runs with its usual permission checks.

agy then runs its own agent loop to the end and Ergo takes its final reply.
See docs/agy-delegate-engine.md for why this shape, and not the
``claude_code``/``codex_cli`` shim shape, is the one Google's terms allow.

Ergo never reads, copies or passes agy's login: the child gets the host's
environment as is, and agy reads its own credentials. The turn's files live
in a fresh private directory that holds only what Ergo wrote.

The engine stores messages like ``ClaudeAPIEngine`` (sessions are
engine-neutral) and refuses every model-request entry point.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shlex
import signal
import sys
import tempfile
import time
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import TYPE_CHECKING

from django_ergo.conversation.engines import agy_workspace
from django_ergo.conversation.engines.claude_api import ClaudeAPIEngine

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable

log = logging.getLogger(__name__)

BRIDGE_SCRIPT = Path(__file__).with_name("agy_mcp_bridge.py")
MCP_SERVER_NAME = "ergo"
# agy's own tools are off: the turn may only use the bot's tools over MCP.
# Names from agy's permission rules as Orca uses them (stablyai/orca,
# source-control-read-only-policy.ts AG_DENIES). Checked live with agy 1.5.25
# on devbox (2026-12-05): a shell command, a file read and a file write were
# denied. They don't cover ``search_web``, so the turn's PreToolUse hook
# (``agy_mcp_bridge --hook``) denies every tool but this server's.
AGY_DENY = [
    "read_file(*)",
    "write_file(*)",
    "command(*)",
    "read_url(*)",
    "execute_url(*)",
]
RULES_FILE = Path(".agents") / "rules" / "ergo-bot.md"
MCP_CONFIG_FILE = Path(agy_workspace.MCP_CONFIG)
HOOKS_FILE = Path(agy_workspace.HOOKS)
HOOK_NAME = "ergo-delegate-guard"
KILL_GRACE_SECONDS = 5.0
POLL_SECONDS = 0.5
MAX_STEPS_KEPT = 200


class DelegateOnlyError(RuntimeError):
    """A model request was asked of the delegate engine, which never makes one."""


@dataclass
class DelegateResult:
    """How agy's turn ended. ``status``: ok, error, timeout or stopped."""

    status: str
    response: str = ""
    error: str = ""
    usage: dict = field(default_factory=dict)
    steps: list[dict] = field(default_factory=list)
    conversation_id: str = ""
    duration: float = 0.0
    num_turns: int = 0
    agy_status: str = ""


def agy_settings() -> dict:
    """The ``--settings`` for a delegated turn: Ergo's MCP tools allowed, agy's own denied."""
    return {
        "toolPermission": "request-review",
        "allowNonWorkspaceAccess": False,
        "permissions": {"allow": [f"mcp({MCP_SERVER_NAME}/*)"], "deny": AGY_DENY},
    }


def write_workspace(
    root: Path, *, rules: str, socket_path: str, token: str, python: str
) -> None:
    """The turn's workspace: the bot's rules, the MCP config and the tool
    guard hook, nothing else."""
    if rules:
        (root / RULES_FILE).parent.mkdir(parents=True, exist_ok=True)
        (root / RULES_FILE).write_text(rules, encoding="utf-8")
    config = {
        "mcpServers": {
            MCP_SERVER_NAME: {
                "command": python,
                "args": ["-I", str(BRIDGE_SCRIPT), socket_path],
                "env": {"ERGO_BRIDGE_TOKEN": token},
            }
        }
    }
    (root / MCP_CONFIG_FILE).parent.mkdir(parents=True, exist_ok=True)
    path = root / MCP_CONFIG_FILE
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    path.chmod(0o600)
    hook = shlex.join([python, "-I", str(BRIDGE_SCRIPT), "--hook"])
    (root / HOOKS_FILE).write_text(
        agy_workspace.pre_tool_use_hooks(HOOK_NAME, hook, matcher=".*"),
        encoding="utf-8",
    )


def user_event(prompt: str) -> bytes:
    """agy's stream-json input: one user message (the shape Orca sends)."""
    event = {
        "event": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": prompt}]},
    }
    return (json.dumps(event) + "\n").encode()


def step_of(event: dict) -> dict | None:
    """A short record of an interim agy event, for progress and the call's metadata.

    Only the event's kind, a tool name and a status are kept: agy's own text is
    not fed into any Ergo model loop. agy 1.5.23 nests the tool under
    ``step_update`` (``tool_info.parameters.ToolName`` is the bot's tool when
    agy wraps it in ``call_mcp_tool``). The flat keys are what the test double
    emits.
    """
    kind = str(event.get("event") or event.get("type") or "")
    if not kind or kind == "result":
        return None
    nested = event.get("step_update")
    nested = nested if isinstance(nested, dict) else {}
    info = nested.get("tool_info")
    info = info if isinstance(info, dict) else {}
    params = info.get("parameters")
    params = params if isinstance(params, dict) else {}
    tool = params.get("ToolName") or nested.get("tool_name") or event.get("tool")
    if not isinstance(tool, str) or not tool:
        tool = event.get("tool_name") or event.get("name") or ""
    status = nested.get("state") or event.get("status") or ""
    step_type = nested.get("step_type") or event.get("step_type") or ""
    step = {"event": kind}
    if isinstance(tool, str) and tool:
        step["tool"] = tool[:120]
    if isinstance(status, str) and status:
        step["status"] = status[:120]
    if isinstance(step_type, str) and step_type:
        step["step_type"] = step_type[:120]
    return step


class AgyDelegateEngine(ClaudeAPIEngine):
    """agy runs the whole turn; see the module docstring.

    Config: ``owner`` (the subscription holder, required), ``model`` (an agy
    slug), ``timeout_seconds``, ``instructions_via`` (``prompt`` by default;
    headless agy does not load workspace rules; or ``rules``),
    ``history_messages``, ``command`` (default
    ``DJANGO_ERGO["AGY_DELEGATE_COMMAND"]``), ``usage_targets`` (the
    ``ProviderUsage`` rows of the ``antigravity`` account).
    """

    engine_type = "antigravity"
    transport_type = "delegate"
    delegates_turn = True
    spend_adapter = None

    def __init__(self, config: dict):
        super().__init__({**config, "model": config.get("model") or "agy"})
        self.agy_model = str(config.get("model") or "")
        self.owner = str(config.get("owner") or "")
        self.timeout = float(config.get("timeout_seconds") or 600)
        self.instructions_via = str(config.get("instructions_via") or "prompt")
        self.history_messages = int(config.get("history_messages") or 40)
        self.command = str(config.get("command") or "")
        self.usage_targets = list(config.get("usage_targets") or [])

    # -- never a model proxy ------------------------------------------------

    def _refuse(self, *_args, **_kwargs):
        msg = (
            "The agy delegate engine runs whole turns only; it never serves a "
            "model request (docs/agy-delegate-engine.md)"
        )
        raise DelegateOnlyError(msg)

    _get_client = _refuse
    complete = _refuse
    generate = _refuse

    async def respond(self, session, additional_tools=None):
        self._refuse()
        yield  # pragma: no cover

    async def send(self, session, message, additional_tools=None):
        self._refuse()
        yield  # pragma: no cover

    # -- the turn ------------------------------------------------------------

    def argv(self) -> list[str]:
        from django_ergo.settings import api_settings

        command = self.command or str(
            getattr(api_settings, "AGY_DELEGATE_COMMAND", "") or "agy"
        )
        args = [
            command,
            # Empty --print selects stream input (agy >= 1.1.15, as Orca runs it).
            "--print=",
            "--input-format=stream-json",
            "--output-format=stream-json",
            "--settings",
            json.dumps(agy_settings()),
        ]
        if self.agy_model:
            args += ["--model", self.agy_model]
        return args

    async def run_turn(  # noqa: PLR0913
        self,
        *,
        prompt: str,
        rules: str,
        socket_path: str,
        token: str,
        workdir: str,
        should_stop: Callable[[], Awaitable[bool]] | None = None,
        on_step: Callable[[dict], Awaitable[None]] | None = None,
    ) -> DelegateResult:
        """Run agy once on ``prompt`` to the end of its own loop."""
        root = Path(workdir)
        write_workspace(
            root,
            rules=rules if self.instructions_via == "rules" else "",
            socket_path=socket_path,
            token=token,
            python=sys.executable,
        )
        if self.instructions_via == "prompt" and rules:
            prompt = f"{rules}\n\n---\n\n{prompt}"
        env = {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *self.argv(),
            cwd=str(root),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=16 * 1024 * 1024,
        )
        result = DelegateResult(status="error")
        # Drained alongside stdout, so a chatty agy never blocks on a full pipe.
        stderr_task = asyncio.ensure_future(proc.stderr.read())
        try:
            proc.stdin.write(user_event(prompt))
            await proc.stdin.drain()
            proc.stdin.close()
            ended = await self._watch(proc, result, started, should_stop, on_step)
        except BaseException:
            await _kill(proc)
            stderr_task.cancel()
            raise
        result.duration = time.monotonic() - started
        if ended != "exited":
            await _kill(proc)
            stderr_task.cancel()
            result.status = ended
            result.error = (
                f"agy did not finish within {self.timeout:.0f} seconds"
                if ended == "timeout"
                else "Stopped by the user"
            )
            return result
        try:
            left = max(self.timeout - (time.monotonic() - started), 1.0)
            code = await asyncio.wait_for(proc.wait(), left)
        except TimeoutError:
            await _kill(proc)
            code = proc.returncode
        stderr = (await stderr_task).decode(errors="replace")
        if result.status == "ok" and code != 0:
            result.status = "error"
            result.error = f"agy exited with status {code}"
        elif result.status != "ok" and not result.error:
            result.error = _short(stderr) or f"agy gave no result (status {code})"
        return result

    async def _watch(  # noqa: C901
        self, proc, result: DelegateResult, started: float, should_stop, on_step
    ) -> str:
        """Read agy's events until it exits; 'exited', 'timeout' or 'stopped'."""

        async def read() -> None:
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("event") == "result":
                    _take_result(result, event.get("result") or {})
                    continue
                step = step_of(event)
                if step is None:
                    continue
                if len(result.steps) < MAX_STEPS_KEPT:
                    result.steps.append(step)
                if on_step is not None:
                    with contextlib.suppress(Exception):
                        await on_step(step)

        reader = asyncio.ensure_future(read())
        try:
            while True:
                done, _ = await asyncio.wait({reader}, timeout=POLL_SECONDS)
                if done:
                    reader.result()
                    return "exited"
                if time.monotonic() - started > self.timeout:
                    return "timeout"
                if should_stop is not None and await should_stop():
                    return "stopped"
        finally:
            if not reader.done():
                reader.cancel()
                with contextlib.suppress(BaseException):
                    await reader

    def new_workdir(self) -> tempfile.TemporaryDirectory:
        return tempfile.TemporaryDirectory(prefix="ergo-agy-")


def _take_result(result: DelegateResult, data: dict) -> None:
    status = str(data.get("status") or "")
    result.response = str(data.get("response") or "")
    result.conversation_id = str(
        data.get("conversation_id") or data.get("conversationId") or ""
    )
    usage = data.get("usage")
    result.usage = usage if isinstance(usage, dict) else {}
    result.agy_status = status
    with contextlib.suppress(TypeError, ValueError):
        result.num_turns = int(data.get("num_turns") or 0)
    if status == "SUCCESS":
        result.status = "ok"
    else:
        result.status = "error"
        result.error = _short(str(data.get("error") or f"agy reported {status}"))


def _short(text: str, limit: int = 500) -> str:
    text = text.strip()
    return text[-limit:] if len(text) > limit else text


async def _kill(proc) -> None:
    """Stop agy and anything it started (its MCP bridge): TERM, then KILL."""
    if proc.returncode is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)
        try:
            await asyncio.wait_for(proc.wait(), KILL_GRACE_SECONDS)
        except TimeoutError:
            continue
        return
