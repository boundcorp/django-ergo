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
import math
import os
import secrets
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
# Exit codes that indicate the remote SSH transport or remote agy binary failed
# before agy ever initialized (126: not executable, 127: not found, 255: SSH).
PRE_START_EXIT_CODES = frozenset({126, 127, 255})

# Stdlib supervisor executed on the SSH target host when AGY_DELEGATE_SSH_COMMAND
# is configured. Receives one JSON bootstrap line on stdin (keeping the turn
# token and prompt out of argv), writes the private temp workspace, starts the
# unmodified agy binary, and kills agy's process group immediately if Ergo
# closes stdin (stop, timeout, or disconnect).
_REMOTE_RUNNER = r"""
import json, os, select, shlex, shutil, signal, subprocess, sys, tempfile, threading
from pathlib import Path

raw = sys.stdin.buffer.readline()
if not raw:
    sys.exit(255)
bootstrap = json.loads(raw.decode("utf-8"))
td = Path(tempfile.mkdtemp(prefix="ergo-agy-"))
remote_sock = bootstrap["remote_sock"]
proc = None
done = threading.Event()

def kill_proc():
    if proc is None or proc.poll() is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            continue

try:
    bridge = td / "agy_mcp_bridge.py"
    bridge.write_text(bootstrap["bridge_source"], encoding="utf-8")
    rules = bootstrap.get("rules") or ""
    if rules:
        rp = td / ".agents" / "rules" / "ergo-bot.md"
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(rules, encoding="utf-8")
    mcp_path = td / ".agents" / "mcp_config.json"
    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    server_name = bootstrap["server_name"]
    mcp_cfg = {
        "mcpServers": {
            server_name: {
                "command": sys.executable,
                "args": ["-I", str(bridge), remote_sock],
                "env": {
                    "ERGO_BRIDGE_TOKEN": bootstrap["token"],
                    "ERGO_MCP_SERVER_NAME": server_name,
                },
            }
        }
    }
    mcp_path.write_text(json.dumps(mcp_cfg, indent=2), encoding="utf-8")
    mcp_path.chmod(0o600)
    hook_cmd = shlex.join([sys.executable, "-I", str(bridge), "--hook", server_name])
    hooks_cfg = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": ".*",
                    "hooks": [
                        {
                            "name": bootstrap["hook_name"],
                            "type": "command",
                            "command": hook_cmd,
                            "timeout": 10,
                        }
                    ],
                }
            ]
        }
    }
    (td / ".agents" / "hooks.json").write_text(json.dumps(hooks_cfg, indent=2), encoding="utf-8")

    argv = list(bootstrap["argv"])
    argv[0] = os.path.expanduser(argv[0])
    env = {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(td),
            env=env,
            stdin=subprocess.PIPE,
            stdout=sys.stdout.buffer,
            stderr=sys.stderr.buffer,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        sys.stderr.write(f"ergo-remote-spawn: {exc}\n")
        sys.exit(127)
    except PermissionError as exc:
        sys.stderr.write(f"ergo-remote-spawn: {exc}\n")
        sys.exit(126)

    proc.stdin.write(bootstrap["user_event"].encode("utf-8"))
    proc.stdin.flush()
    proc.stdin.close()

    stdin_fd = sys.stdin.fileno()

    def watch_cancel():
        while not done.is_set():
            try:
                ready, _, _ = select.select([stdin_fd], [], [], 0.2)
            except (OSError, ValueError):
                kill_proc()
                return
            if ready:
                try:
                    os.read(stdin_fd, 1)
                except OSError:
                    pass
                kill_proc()
                return

    watcher = threading.Thread(target=watch_cancel, daemon=True)
    watcher.start()
    rc = proc.wait()
    done.set()
    watcher.join(timeout=1.0)
    sys.exit(rc)
finally:
    done.set()
    kill_proc()
    shutil.rmtree(td, ignore_errors=True)
    try:
        os.unlink(remote_sock)
    except OSError:
        pass
""".strip()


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
    reported_model: str = ""
    init_seen: bool = False
    pre_start: bool = False
    largest_request_tokens: int | None = None


def agy_settings(server_name: str = MCP_SERVER_NAME) -> dict:
    """The ``--settings`` for a delegated turn: Ergo's MCP tools allowed, agy's own denied."""
    return {
        "toolPermission": "request-review",
        "allowNonWorkspaceAccess": False,
        "permissions": {"allow": [f"mcp({server_name}/*)"], "deny": AGY_DENY},
    }


def write_workspace(  # noqa: PLR0913
    root: Path,
    *,
    rules: str,
    socket_path: str,
    token: str,
    python: str,
    server_name: str = MCP_SERVER_NAME,
) -> None:
    """The turn's workspace: the bot's rules, the MCP config and the tool
    guard hook, nothing else."""
    if rules:
        (root / RULES_FILE).parent.mkdir(parents=True, exist_ok=True)
        (root / RULES_FILE).write_text(rules, encoding="utf-8")
    config = {
        "mcpServers": {
            server_name: {
                "command": python,
                "args": ["-I", str(BRIDGE_SCRIPT), socket_path],
                "env": {
                    "ERGO_BRIDGE_TOKEN": token,
                    "ERGO_MCP_SERVER_NAME": server_name,
                },
            }
        }
    }
    (root / MCP_CONFIG_FILE).parent.mkdir(parents=True, exist_ok=True)
    path = root / MCP_CONFIG_FILE
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    path.chmod(0o600)
    hook_args = [python, "-I", str(BRIDGE_SCRIPT), "--hook"]
    if server_name != MCP_SERVER_NAME:
        hook_args.append(server_name)
    hook = shlex.join(hook_args)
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
        from django_ergo.settings import api_settings

        super().__init__({**config, "model": config.get("model") or "agy"})
        self.agy_model = str(config.get("model") or "")
        self.owner = str(config.get("owner") or "")
        self.timeout = float(config.get("timeout_seconds") or 600)
        raw_ratio = config.get("wall_clock_warning_ratio")
        if raw_ratio is None:
            raw_ratio = getattr(
                api_settings, "AGY_DELEGATE_WALL_CLOCK_WARNING_RATIO", 0.8
            )
        if raw_ratio is None or raw_ratio == "":
            ratio = 0.0
        else:
            if isinstance(raw_ratio, bool):
                msg = "wall_clock_warning_ratio must be a finite number in [0, 1)"
                raise ValueError(msg)
            ratio = float(raw_ratio)
            if not math.isfinite(ratio) or not (0.0 <= ratio < 1.0):
                msg = "wall_clock_warning_ratio must be in [0, 1)"
                raise ValueError(msg)
        self.wall_clock_warning_ratio = ratio
        self.instructions_via = str(config.get("instructions_via") or "prompt")
        self.history_messages = int(config.get("history_messages") or 40)
        self.command = str(config.get("command") or "")
        self.ssh_command = str(config.get("ssh_command") or "")
        self.fallback = str(config.get("fallback") or "none")
        self.fallback_spec = dict(config.get("fallback_spec") or {})
        self.usage_targets = list(config.get("usage_targets") or [])
        self.hard_refusal = str(config.get("hard_refusal") or "")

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

    def argv(self, *, server_name: str = MCP_SERVER_NAME) -> list[str]:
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
            json.dumps(agy_settings(server_name)),
        ]
        if self.agy_model:
            args += ["--model", self.agy_model]
        return args

    def resolved_ssh_command(self) -> str:
        from django_ergo.settings import api_settings

        return (
            self.ssh_command
            or str(getattr(api_settings, "AGY_DELEGATE_SSH_COMMAND", "") or "")
        ).strip()

    def ssh_argv(self, *, remote_sock: str, local_sock: str) -> list[str]:
        parts = shlex.split(self.resolved_ssh_command())
        if not parts:
            msg = "AGY_DELEGATE_SSH_COMMAND is empty"
            raise ValueError(msg)
        remote_cmd = shlex.join(["python3", "-I", "-c", _REMOTE_RUNNER])
        return [
            parts[0],
            "-o",
            "ExitOnForwardFailure=yes",
            "-R",
            f"{remote_sock}:{local_sock}",
            *parts[1:],
            remote_cmd,
        ]

    async def run_turn(  # noqa: C901, PLR0912, PLR0913, PLR0915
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
        ssh_cmd = self.resolved_ssh_command()
        use_ssh = bool(ssh_cmd)
        if self.instructions_via == "prompt" and rules:
            prompt = f"{rules}\n\n---\n\n{prompt}"
        started = time.monotonic()
        # Scope the MCP server name per turn so concurrent delegated turns do not
        # share a single MCP schema cache key.
        server_name = f"{MCP_SERVER_NAME}-{secrets.token_hex(6)}"
        if use_ssh:
            remote_sock = f"/tmp/ergo-agy-{secrets.token_hex(12)}.sock"  # noqa: S108
            exec_argv = self.ssh_argv(remote_sock=remote_sock, local_sock=socket_path)
            spawn_cwd = workdir
            env = dict(os.environ)
            stdin_payload = (
                json.dumps(
                    {
                        "argv": self.argv(server_name=server_name),
                        "remote_sock": remote_sock,
                        "token": token,
                        "rules": rules if self.instructions_via == "rules" else "",
                        "user_event": user_event(prompt).decode("utf-8"),
                        "bridge_source": BRIDGE_SCRIPT.read_text(encoding="utf-8"),
                        "server_name": server_name,
                        "hook_name": HOOK_NAME,
                    }
                )
                + "\n"
            ).encode("utf-8")
        else:
            root = Path(workdir)
            write_workspace(
                root,
                rules=rules if self.instructions_via == "rules" else "",
                socket_path=socket_path,
                token=token,
                python=sys.executable,
                server_name=server_name,
            )
            exec_argv = self.argv(server_name=server_name)
            spawn_cwd = str(root)
            env = {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
            stdin_payload = user_event(prompt)

        try:
            proc = await asyncio.create_subprocess_exec(
                *exec_argv,
                cwd=spawn_cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=16 * 1024 * 1024,
            )
        except OSError as exc:
            return DelegateResult(
                status="error",
                error=f"could not start agy: {exc}",
                duration=time.monotonic() - started,
                pre_start=True,
            )

        result = DelegateResult(status="error")
        # Drained alongside stdout, so a chatty agy never blocks on a full pipe.
        stderr_task = asyncio.ensure_future(proc.stderr.read())
        try:
            try:
                proc.stdin.write(stdin_payload)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            if not use_ssh:
                proc.stdin.close()
            ended = await self._watch(proc, result, started, should_stop, on_step)
        except BaseException:
            if use_ssh:
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            await _kill(proc)
            stderr_task.cancel()
            raise
        result.duration = time.monotonic() - started
        if ended != "exited":
            if use_ssh:
                # Closing SSH stdin signals the remote supervisor to kill agy's
                # process group and remove its temp dir and forwarded socket.
                with contextlib.suppress(Exception):
                    proc.stdin.close()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), KILL_GRACE_SECONDS)
            await _kill(proc)
            stderr_task.cancel()
            result.status = ended
            result.error = (
                f"agy did not finish within {self.timeout:.0f} seconds"
                if ended == "timeout"
                else "Stopped by the user"
            )
            return result
        if use_ssh:
            with contextlib.suppress(Exception):
                proc.stdin.close()
        try:
            left = max(self.timeout - (time.monotonic() - started), 1.0)
            code = await asyncio.wait_for(proc.wait(), left)
        except TimeoutError:
            await _kill(proc)
            stderr_task.cancel()
            result.duration = time.monotonic() - started
            result.status = "timeout"
            result.error = f"agy did not finish within {self.timeout:.0f} seconds"
            return result
        stderr = (await stderr_task).decode(errors="replace")
        if result.status == "ok" and code != 0:
            result.status = "error"
            result.error = f"agy exited with status {code}"
        elif result.status != "ok" and not result.error:
            result.error = _short(stderr) or f"agy gave no result (status {code})"
        if (
            result.status != "ok"
            and not result.init_seen
            and code in PRE_START_EXIT_CODES
        ):
            result.pre_start = True
        return result

    async def _watch(
        self, proc, result: DelegateResult, started: float, should_stop, on_step
    ) -> str:
        """Read agy's events until it exits; 'exited', 'timeout' or 'stopped'."""
        reader = asyncio.ensure_future(_read_events(proc.stdout, result, on_step))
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


async def _read_events(stdout, result: DelegateResult, on_step) -> None:
    async for raw in stdout:
        line = raw.decode(errors="replace").strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            await _handle_watch_event(result, event, on_step)


async def _handle_watch_event(result: DelegateResult, event: dict, on_step) -> None:
    if event.get("event") == "init":
        _take_init(result, event)
    if event.get("event") == "result":
        _take_result(result, event.get("result") or {})
        return
    if (step_tokens := _step_prompt_tokens(event)) is not None:
        result.largest_request_tokens = max(
            result.largest_request_tokens or 0, step_tokens
        )
    step = step_of(event)
    if step is None:
        return
    if len(result.steps) < MAX_STEPS_KEPT:
        result.steps.append(step)
    if on_step is not None:
        with contextlib.suppress(Exception):
            await on_step(step)


def _step_prompt_tokens(event: dict) -> int | None:
    """Prompt tokens for a single step_update event when agy reports per-step usage."""
    nested = event.get("step_update")
    if not isinstance(nested, dict):
        return None
    usage = nested.get("usage")
    if not isinstance(usage, dict):
        return None
    keys = (
        "input_tokens",
        "cache_creation_input_tokens",
        "cache_read_tokens"
        if "cache_read_tokens" in usage
        else "cache_read_input_tokens",
    )
    total = 0
    seen = False
    for key in keys:
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            total += value
            seen = True
    return total if seen else None


def _take_init(result: DelegateResult, event: dict) -> None:
    result.init_seen = True
    conv_id = event.get("conversation_id") or event.get("conversationId")
    if conv_id and not result.conversation_id:
        result.conversation_id = str(conv_id)
    init = event.get("init")
    if isinstance(init, dict) and init.get("model"):
        result.reported_model = str(init["model"])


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
