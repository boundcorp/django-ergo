"""Bash plugin: run shell commands on the host Ergonaut runs on.

    plugins:
      - name: bash
        cwd: ~                     # working directory (default: the user's home)
        approve: true              # true: every command waits for the user's approval
                                   # review: a reviewer may let routine reads through
                                   # false: commands run without approval
        reviewer:                  # only with approve: review (all keys optional)
          model: auto/small        # providers.yaml model or auto/<tier>
          ssh_hosts: [rigel]       # ssh aliases whose remote reads may be reviewed
          timeout: 45              # seconds; a slower review waits for the user
        timeout: 60                # default seconds per command
        max_timeout: 300           # upper bound for per-call timeout_seconds (ceiling 300)
        root_only: true            # only the root session gets the tool

``ergo_bash_run`` runs one command with ``bash -lc`` as the user Ergonaut
runs as, with that user's environment and permissions. That is a lot of
power: keep ``approve: true`` unless the bot is trusted with the machine.
Output is stdout and stderr together, with the exit code, trimmed to the
first and last part when it is long.

``approve: review`` keeps human approval for everything except commands the
reviewer (``plugins.bash_review``) finds read-only, clearly asked for by the
user in the current turn, and low-risk; any doubt or failure waits for the
user as with ``approve: true``.

Protected variables (``FIREWORKS_*`` and ``DJANGO_ERGO["PROTECTED_ENV_PREFIXES"]``)
are removed from the command's environment. That is defense-in-depth, not a
sandbox: a login shell still reads the user's startup files, and the command
runs as the same OS user as Ergonaut.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from django_ergo.bots.plugins import BotPlugin
from django_ergo.bots.tools import BotTool
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.bots.tools import bot_tool
from django_ergo.conversation.context import TextContextSource
from django_ergo.protected_env import scrubbed_env

if TYPE_CHECKING:
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.context import ContextSource
    from django_ergo.conversation.toolkit import Toolkit

from django_ergo.plugins._common import trim
from django_ergo.plugins.bash_review import ReviewerConfig
from django_ergo.plugins.bash_review import review

DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 300


def _decode_output(value: str | bytes | None) -> str:
    """Safely decode subprocess output (str, bytes, or None) to str."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value)


def _parse_config_timeout(
    raw, *, key: str, default: int, maximum: int | None = None
) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        msg = f"bash: {key} must be a positive integer"
        raise ValueError(msg)
    if maximum is not None and raw > maximum:
        msg = f"bash: {key} must be between 1 and {maximum}"
        raise ValueError(msg)
    return raw


class _ReviewedBashToolkit(FunctionToolkit):
    """The bash tool with ``approve: review``: each call is reviewed on its own."""

    def __init__(self, plugin: BashPlugin, ctx: ToolContext):
        super().__init__(plugin._tools(), ctx)  # noqa: SLF001 — toolkit belongs to this plugin
        self.plugin = plugin

    async def auto_approve(self, tool_name: str, arguments: dict, tool_id: str) -> bool:
        from django_ergo.bots.policy_review import is_restricted_actor

        if is_restricted_actor(self.context):
            return False
        return tool_name == "ergo_bash_run" and await review(
            self.context, self.plugin, tool_id, arguments
        )


class BashPlugin(BotPlugin):
    name = "bash"
    description = "Run shell commands on the host (each one approved)"

    def delegate_unapproved_exec(self) -> bool:
        return not getattr(self, "approve", True)

    def on_load(self) -> None:
        self.cwd = Path(str(self.config.get("cwd") or "~")).expanduser()
        approve = self.config.get("approve", True)
        if approve not in (True, False, "review"):
            msg = f"bash: approve must be true, false or review, not {approve!r}"
            raise ValueError(msg)
        # review still requires approval: the reviewer may only waive it per call.
        self.approve = approve is not False
        self.reviewer = (
            ReviewerConfig.parse(self.config.get("reviewer"))
            if approve == "review"
            else None
        )
        if self.reviewer is None and self.config.get("reviewer") is not None:
            msg = "bash: reviewer needs approve: review"
            raise ValueError(msg)
        self.timeout = _parse_config_timeout(
            self.config.get("timeout", DEFAULT_TIMEOUT),
            key="timeout",
            default=DEFAULT_TIMEOUT,
        )
        self.max_timeout = _parse_config_timeout(
            self.config.get("max_timeout", MAX_TIMEOUT),
            key="max_timeout",
            default=MAX_TIMEOUT,
            maximum=MAX_TIMEOUT,
        )
        self.root_only = bool(self.config.get("root_only", True))

    def _resolve_timeout(self, timeout_seconds: int | None) -> int:
        from django_ergo.bots.tools import ToolError

        ceiling = getattr(self, "max_timeout", MAX_TIMEOUT)
        if timeout_seconds is None:
            return min(self.timeout, ceiling)
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
            msg = f"timeout_seconds must be an integer between 1 and {ceiling}."
            raise ToolError(msg, category="invalid_argument")
        if timeout_seconds < 1 or timeout_seconds > ceiling:
            msg = (
                f"timeout_seconds must be between 1 and {ceiling} "
                f"(got {timeout_seconds})."
            )
            raise ToolError(msg, category="invalid_argument")
        return timeout_seconds

    def run(
        self, command: str, cwd: str = "", timeout_seconds: int | None = None
    ) -> str:
        from django_ergo.bots.tools import ToolError

        if not isinstance(command, str):
            msg = "command must be a string."
            raise ToolError(msg, category="invalid_argument")
        if not command.strip():
            return "Give a command to run."
        if cwd is None:
            cwd = ""
        if not isinstance(cwd, str):
            msg = "cwd must be a string."
            raise ToolError(msg, category="invalid_argument")
        effective_timeout = self._resolve_timeout(timeout_seconds)
        folder = Path(cwd).expanduser() if cwd else self.cwd
        if not folder.is_dir():
            return f"No such directory: {folder}"
        try:
            proc = subprocess.run(  # noqa: S603 — running commands is this tool's job
                ["bash", "-lc", command],  # noqa: S607
                cwd=folder,
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                stdin=subprocess.DEVNULL,
                env=scrubbed_env(),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            partial = (_decode_output(exc.stdout) + _decode_output(exc.stderr)).strip()
            ceiling = getattr(self, "max_timeout", MAX_TIMEOUT)
            if effective_timeout < ceiling:
                hint = (
                    f"Pass timeout_seconds (up to {ceiling}) for legitimately slow "
                    "commands, or narrow/background the command so it finishes faster."
                )
            else:
                hint = (
                    f"Already at max timeout_seconds ({ceiling}s); "
                    "narrow the command or run it in a background worker."
                )
            header = f"Timed out after {effective_timeout}s. {hint}"
            return trim(f"{header}\n{partial}".strip())
        output = (
            _decode_output(proc.stdout) + _decode_output(proc.stderr)
        ).strip() or "(no output)"
        return trim(f"Exit {proc.returncode}\n{output}")

    def toolkits(self, ctx: ToolContext) -> list[Toolkit]:
        from django_ergo.bots.policy_review import is_restricted_actor

        if is_restricted_actor(ctx) or not self._applies(ctx):
            return []
        if self.reviewer is not None:
            return [_ReviewedBashToolkit(self, ctx)]
        return [FunctionToolkit(self._tools(), ctx)]

    def context_sources(self, ctx: ToolContext, message: str) -> list[ContextSource]:
        from django_ergo.bots.policy_review import is_restricted_actor

        if is_restricted_actor(ctx) or not self._applies(ctx):
            return []
        if self.reviewer is not None:
            approval = (
                "A reviewer lets routine read-only commands the user clearly asked for "
                "run at once; every other command waits for the user's approval, so "
                "say what it does and why."
            )
        elif self.approve:
            approval = "Each command waits for the user's approval, so say what it does and why."
        else:
            approval = "Commands run without approval."
        return [
            TextContextSource(
                "Shell",
                f"ergo_bash_run runs bash commands on this host as {os.environ.get('USER', 'the server user')}, "
                f"starting in {self.cwd}. {approval} Prefer read-only commands, "
                "keep output short (pipe to head, use --quiet flags), and never print secrets.",
            )
        ]

    def _tools(self) -> list[BotTool]:
        from django_ergo.bots.policy_review import is_restricted_actor
        from django_ergo.bots.tools import ToolError

        plugin = self

        max_timeout = getattr(self, "max_timeout", MAX_TIMEOUT)
        default_timeout = min(self.timeout, max_timeout)

        @bot_tool(
            name="ergo_bash_run",
            takes_context=True,
            description=(
                "Run a bash command on the host and return its exit code and output. "
                f"Optionally give a working directory or timeout_seconds (1 to "
                f"{max_timeout}, default {default_timeout})."
            ),
            parameters={
                "command": {"type": "string", "description": "The bash command"},
                "cwd": {
                    "type": "string",
                    "description": "Working directory (default: the configured one)",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": (
                        f"Timeout in seconds (1 to {max_timeout}, "
                        f"default {default_timeout})"
                    ),
                },
            },
            required=["command"],
            requires_approval=self.approve,
        )
        def run(
            ctx: ToolContext,
            command: str,
            cwd: str = "",
            timeout_seconds: int | None = None,
        ) -> str:
            if is_restricted_actor(ctx):
                msg = "Restricted actor turns cannot run host bash commands."
                raise ToolError(msg)
            return plugin.run(command, cwd, timeout_seconds=timeout_seconds)

        return [run.__bot_tool__]
