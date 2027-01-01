# ruff: noqa: SLF001  # Private facade helpers are shared within this package.
"""Shared Orca constants, collaborators, parsing and screen helpers."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import shlex
import shutil
import subprocess
import time
import uuid
from contextlib import suppress
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import django_ergo.plugins.orca as _orca
from django_ergo.bots import wakes
from django_ergo.bots.agents import AgentCheck
from django_ergo.bots.agents import AgentManager
from django_ergo.bots.agents import AgentQuestion
from django_ergo.bots.agents import AgentSpec
from django_ergo.bots.plugins import BotPlugin
from django_ergo.bots.registry import closed_to
from django_ergo.bots.routing import agy_launch_flags
from django_ergo.bots.routing import agy_launch_receipt
from django_ergo.bots.tools import BotTool
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.bots.tools import bot_tool
from django_ergo.conversation.context import TextContextSource
from django_ergo.plugins import orca_instructions as instruction_protocol
from django_ergo.plugins import orca_screen
from django_ergo.plugins._common import clip
from django_ergo.plugins._common import is_secret
from django_ergo.plugins._common import record_agent_usage
from django_ergo.plugins._common import trim
from django_ergo.plugins.orca_wake_gate import orca_pre_wake_gate
from django_ergo.plugins.orca_wake_gate import orca_pre_wake_gate_applies
from django_ergo.plugins.orca_wake_gate import orca_pre_wake_gate_recheck
from django_ergo.protected_env import scrubbed_env

READ_ONLY = {
    ("status",),
    ("worktree", "ps"),
    ("worktree", "list"),
    ("worktree", "show"),
    ("worktree", "current"),
    ("terminal", "list"),
    ("terminal", "wait"),  # waits for a terminal's state; changes nothing
    ("terminal", "read"),
    ("terminal", "show"),
    ("repo", "list"),
    ("repo", "show"),
    ("repo", "search-refs"),
    ("orchestration", "run-list"),
    ("orchestration", "worker-list"),
    ("orchestration", "worker-read"),
    # Looking at the browser (no clicks, typing or navigation).
    ("tab", "list"),
    ("tab", "show"),
    ("tab", "current"),
    ("snapshot",),
    ("get",),
    ("is",),
    ("orchestration", "worker-show"),
    ("search",),
    ("skills", "get"),
}
NO_JSON = {("skills", "get")}
# Started only by orca_start_worker / ergo_agent_start, which watch the worker.
TRACKED_ONLY = {("orchestration", "worker-start")}
# omp's chat model roles (its MODEL_ROLES with section "chat"), and the ones
# that do the agent's own work, so they get its effort too.
OMP_MODEL_ROLES = (
    "default",
    "smol",
    "slow",
    "vision",
    "plan",
    "commit",
    "tiny",
    "memory",
    "task",
    "advisor",
    "widget",
)
OMP_EFFORT_ROLES = {"default", "slow", "plan", "task", "advisor"}
OMP_STATUS_MODEL = re.compile(
    r"(?i)\b(?:anthropic|openai-codex|openai|xai-oauth|fireworks|openrouter|kimi|moonshot)/[a-z0-9_.-]+"
)
QUARANTINED_STATUS = re.compile(r"(?i)\b(?:kimi\s+k\d|fireworks|moonshot|openrouter)\b")
# omp's TUI header names the active model by display name: "π / ◑ Grok 4.7 🙈 / 📁 …".
OMP_HEADER_MODEL = re.compile(r"π / ([^/]+?) / ")
OMP_MODEL_CHECK_LIMIT = 2
# How long an omp worker may run before its session log names provider/model.
OMP_MODEL_PROOF_SECONDS = 300
OMP_SESSION_CLOCK_SLACK = 10
# A coding agent's folder-trust dialog: Claude Code 2.x ("Quick safety check:
# is this a project you created or one you trust?" / "Yes, I trust this
# folder"), older Claude Code, and Codex.
TRUST_PROMPT = re.compile(
    r"project you created or one you trust|yes, i trust this folder"
    r"|do you trust the files in this folder"
    r"|do you trust the contents of this directory",
    re.I,
)
# A blocking dialog sits at the bottom of the screen.
TRUST_PROMPT_LINES = 15
# A bare shell prompt as the terminal's last line: the agent CLI has exited.
# devbox's zsh draws "(python) »   [home:default]"; bash "dev@devbox:~/w$ ".
SHELL_PROMPT = re.compile(
    r"^(?:\([\w.-]+\)\s+)?(?:[\w.-]+@[\w.-]+:\S*\s*)?[»$#%]\s*(?:\[[^\]]*\])?$"
)
# How long after launch a bare prompt may still be the shell starting the agent.
AGENT_START_GRACE_SECONDS = 20
# agy's input box once it is signed in and ready: "> Auto mode: edits & safe
# commands auto-approved (shift+tab to cycle)" (the mode name varies). While its
# login loads, agy first draws a bare ">" box, then can flash "You are currently
# not signed in. Select login method: > 1. Google OAuth"; Orca's tui-idle check
# passes on either, so a paste then lands in the wrong screen (start_agy_terminal).
AGY_READY_LINE = re.compile(r"^\s*>\s+\S.*\(shift\+tab to cycle\)", re.I)
AGY_NOT_READY = re.compile(
    r"not signed in|select login method|google oauth|trust the contents", re.I
)
AGY_READY_TIMEOUT_SECONDS = 90
AGY_READY_POLL_SECONDS = 1.0
AGY_READY_READS = 2  # consecutive ready screens before Orca may paste
AGY_COLD_START_MAX_ATTEMPTS = 2  # initial start + at most one clean retry
MAX_OUTPUT_CHARS = 40_000  # about 10k tokens; a 26-worktree list is ~28k compact
TARGET_FLAGS = ("--environment", "--pairing-code")
ARGS_SCHEMA = {
    "args": {
        "type": "array",
        "items": {"type": "string"},
        "description": (
            'CLI arguments after the executable, e.g. ["worktree", "list"] or '
            '["terminal", "read", "--terminal", "<handle>"]'
        ),
    },
    "fields": {
        "type": "array",
        "items": {"type": "string"},
        "description": (
            "Optional: keep only these keys in each item of the JSON lists, "
            'e.g. ["id", "path", "branch"] for a short worktree list'
        ),
    },
}


def keep_fields(value, fields: set[str]):
    """Drop every key not in ``fields`` from the dicts inside lists."""
    if isinstance(value, list):
        return [
            {k: v for k, v in item.items() if k in fields}
            if isinstance(item, dict)
            else _orca.keep_fields(item, fields)
            for item in value
        ]
    if isinstance(value, dict):
        return {k: _orca.keep_fields(v, fields) for k, v in value.items()}
    return value


def compact(stdout: str, fields: list[str] | None = None) -> str:
    """The CLI's JSON without indentation (and narrowed to ``fields``)."""
    try:
        data = _orca.json.loads(stdout)
    except ValueError:
        return stdout
    if isinstance(data, dict) and "result" in data:
        data = data["result"]
    if fields:
        data = _orca.keep_fields(data, set(fields))
    return _orca.json.dumps(data, separators=(",", ":"), ensure_ascii=False)


def command_of(args: list[str]) -> tuple[str, ...]:
    """The subcommand words, e.g. ("orchestration", "worker-list")."""
    words = []
    for arg in args:
        if arg.startswith("-"):
            break
        words.append(arg)
    return tuple(words[:2])


def _mail_args(args: list[str]) -> tuple[tuple[str, ...], dict[str, str]]:
    """Parse mail routing without mistaking a body value for a routing flag."""
    # Orca accepts --key=value and --key value, with the last value winning.
    words, flags = [], {}
    index = 0
    while index < len(args):
        token = args[index]
        index += 1
        if not token.startswith("--"):
            words.append(token)
            continue
        key, equals, value = token[2:].partition("=")
        if not equals and key not in {"json", "help"}:
            if index < len(args) and not args[index].startswith("--"):
                value = args[index]
                index += 1
        flags[key] = value
    return tuple(words[:2]), flags


def is_read_only(args: list[str]) -> bool:
    # Help only as `<subcommand words> --help`: anywhere else "--help" or "-h"
    # could be the value of a flag (`--text -h`), and the command would run.
    if args and args[-1] == "--help" and not any(a.startswith("-") for a in args[:-1]):
        return True
    command = _orca.command_of(args)
    return any(command[: len(known)] == known for known in _orca.READ_ONLY)


POLL_SECONDS = 120  # how often a watched Orca worker is checked (worker_poll_seconds)
SETTLED = ("completed", "failed", "cancelled", "abandoned")
# Which launch owns a worktree's chat-tools files (several launches write the
# same names): the marker file, and the launch's entry in ``chat_tools``.
CHAT_TOOLS_OWNER_FILE = ".ergo-worker-chat-owner"
CHAT_TOOLS_OWNER_PREFIX = "owner:"
# An agent terminal that has exited or vanished for this long, with no worker_done,
# fails the worker (Orca keeps such a dispatch "dispatched" indefinitely).
TERMINAL_GONE_GRACE_SECONDS = 300
# No new output this long: stalled on the card, and told to the chat once.
STALL_MINUTES = 8  # stall_minutes
EPOCH_MS_FROM = 1e11  # epoch times bigger than this are milliseconds
ACTIVITY_ENTRIES = 8  # entries kept on the worker for its card
ACTIVITY_CHARS = 300  # per entry on the card
LOG_CHARS = 4000  # per entry in the full log
# The full log's screen lines (a transcript stops at Orca's 50 messages).
USAGE_MINUTES = 10  # session-file scan interval (usage_minutes)
log = logging.getLogger("django_ergo.plugins.orca")
LOG_LINES = 400
ANSI = re.compile(
    r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()#][0-9A-Za-z]|[@-Z\\-_])"
)
# Tool inputs that say what a call did, best first (Bash's command, Read's path...).
INPUT_KEYS = (
    "command",
    "cmd",
    "file_path",
    "path",
    "pattern",
    "query",
    "url",
    "description",
    "prompt",
)


def _omp_terminal_model(lines: list) -> tuple[str, str]:
    """The model the omp terminal names that can fail a launch fast (a
    quarantined provider in the header, or, with no header on screen, a model id
    or quarantined name elsewhere), and the header's display name. Neither is
    proof of the selected provider."""
    header = mentioned = ""
    for line in lines:
        clean = _orca.ANSI.sub("", str(line))
        if found := _orca.OMP_HEADER_MODEL.search(clean):
            header = found.group(1)
        elif found := _orca.OMP_STATUS_MODEL.search(
            clean
        ) or _orca.QUARANTINED_STATUS.search(clean):
            mentioned = found.group().lower()
    if header:
        quarantined = _orca.QUARANTINED_STATUS.search(header)
        return (quarantined.group().lower() if quarantined else ""), header
    return mentioned, ""


def _stop_omp(plugin, ctx, handle, observed, selected, provenance):  # noqa: PLR0913
    _orca._set_launch_model(ctx, observed, provenance)
    plugin.end_worker(handle["dispatch"], "running", handle)
    msg = f"Omp launched {observed} instead of selected {selected}; worker stopped"
    raise RuntimeError(msg)


def _set_launch_model(ctx, model: str, provenance: str) -> None:
    receipt = dict(ctx.state.get("dispatch_receipt") or {})
    receipt["launch_model"] = model
    receipt["launch_model_provenance"] = provenance
    if provenance == "omp session log":
        receipt["actual_model"] = model
        receipt["actual_model_provenance"] = provenance
    ctx.state["dispatch_receipt"] = receipt


def agent_blocked(lines: list, *, checked_in: bool, launched_at: float | None) -> str:
    """Why the agent in this terminal can't be working, or "".

    - A trust dialog at the bottom of the screen while the agent has never
      checked in (an agent that has is past it, even if it quotes the text).
    - A bare shell prompt as the last line once the agent had time to start:
      the agent CLI exited and the shell came back."""
    clean = [_orca.ANSI.sub("", str(line)).rstrip() for line in lines]
    clean = [line for line in clean if line.strip()]
    if not checked_in and _orca.TRUST_PROMPT.search(
        "\n".join(clean[-_orca.TRUST_PROMPT_LINES :])
    ):
        return "a folder trust prompt blocked it"
    started = (
        not launched_at
        or _orca.time.time() - launched_at >= _orca.AGENT_START_GRACE_SECONDS
    )
    if clean and started and _orca.SHELL_PROMPT.match(clean[-1].strip()):
        return f"the agent exited to a shell prompt ({clean[-1].strip()[:80]})"
    return ""


def agy_screen(lines: list) -> list[str]:
    """A terminal read's non-blank lines without ANSI codes (bottom last)."""
    clean = [_orca.ANSI.sub("", str(line)).rstrip() for line in lines]
    return [line for line in clean if line.strip()]


def agy_ready(screen: list[str]) -> bool:
    """agy's signed-in input box is at the bottom (below it only its footer)
    and no sign-in or trust menu is drawn there. Only the bottom counts: an
    earlier sign-in flash can stay in the scrollback above the banner."""
    bottom = screen[-4:]
    return any(_orca.AGY_READY_LINE.match(line) for line in bottom) and not (
        _orca.AGY_NOT_READY.search("\n".join(bottom))
    )


def screen_note(screen: dict | None) -> str:
    """The progress suffix for the last screen check (``watch_screen``)."""
    state = (screen or {}).get("state")
    return f" · screen: {state.replace('_', ' ')}" if state else ""


def _tool_input(value) -> str:
    """A tool call's input in a line: its telling field, else compact JSON."""
    if isinstance(value, dict):
        for key in _orca.INPUT_KEYS:
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key]
    if value in (None, {}, []):
        return ""
    return _orca.json.dumps(
        value, separators=(",", ":"), ensure_ascii=False, default=str
    )


def _block_text(block) -> str:
    """A transcript block's text (text blocks, or a result's output)."""
    if not isinstance(block, dict):
        return str(block)
    for key in ("text", "output", "content"):
        value = block.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return "\n".join(_orca._block_text(v) for v in value)
    return ""


def _epoch(value) -> float | None:
    """Seconds since the epoch from Orca's times: epoch ms/s numbers or ISO text."""
    if isinstance(value, bool) or value in (None, ""):
        return None
    if isinstance(value, int | float):
        return value / 1000 if value > _orca.EPOCH_MS_FROM else float(value)
    try:
        when = _orca.datetime.fromisoformat(
            str(value).strip().replace(" ", "T").replace("Z", "+00:00")
        )
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=_orca.UTC)  # SQLite's datetime('now') is UTC
    return when.timestamp()


def output_entries(read: dict, chars: int = LOG_CHARS) -> tuple[str, list[dict]]:
    """``orchestration worker-read`` as (source, entries), oldest first. An entry is
    ``{"kind", "text", "at"}``: kind is the speaker (assistant, user, reasoning),
    ``tool`` for a call, ``result`` or ``error`` for its output, or ``terminal``
    for a screen line; ``at`` is epoch seconds when the source has a time."""
    transcript = read.get("transcript")
    if isinstance(transcript, dict):
        entries = []
        for message in transcript.get("messages") or []:
            role = str(message.get("role") or "assistant")
            at = _orca._epoch(message.get("timestamp"))
            for block in message.get("blocks") or []:
                kind = block.get("type") if isinstance(block, dict) else "text"
                if kind == "tool-call":
                    name = str(block.get("name") or "tool")
                    text = f"{name} {_orca._tool_input(block.get('input'))}".strip()
                    entries.append(
                        {
                            "kind": "tool",
                            "text": _orca.clip(text, chars, one_line=False),
                            "at": at,
                        }
                    )
                elif kind == "tool-result":
                    text = _orca._block_text(block)
                    entries.append(
                        {
                            "kind": "error" if block.get("isError") else "result",
                            "text": _orca.clip(text, chars, one_line=False),
                            "at": at,
                        }
                    )
                elif kind == "text":
                    text = _orca._block_text(block)
                    if text.strip():
                        entries.append(
                            {
                                "kind": role,
                                "text": _orca.clip(text, chars, one_line=False),
                                "at": at,
                            }
                        )
        return "transcript", entries
    terminal = read.get("terminal") or {}
    lines = [
        _orca.ANSI.sub("", str(line)).rstrip() for line in terminal.get("tail") or []
    ]
    entries = [
        {
            "kind": "terminal",
            "text": _orca.clip(line, chars, one_line=False),
            "at": None,
        }
        for line in lines
        if line.strip()
    ]
    return "terminal", entries


AGY_MODEL = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}")


def antigravity_model(model: str) -> str:
    """The agy model slug for ``antigravity/<slug>`` (or a bare slug): one plain
    token, so nothing but a model name reaches agy's ``--model``."""
    slug = model.removeprefix("antigravity/")
    if not _orca.AGY_MODEL.fullmatch(slug):
        msg = f"Not an agy model slug: {model!r} (expected e.g. antigravity/gemini-4-neon-high)"
        raise ValueError(msg)
    return slug


def _first_key(value, keys: tuple[str, ...]):
    """The first non-empty string under any of ``keys`` in a JSON value (receipts nest them)."""
    if isinstance(value, dict):
        for key in keys:
            if isinstance(value.get(key), str) and value[key]:
                return value[key]
        values = value.values()
    elif isinstance(value, list):
        values = value
    else:
        return None
    for item in values:
        if found := _orca._first_key(item, keys):
            return found
    return None


def _first_path(value):
    """The first "path" string in a JSON value (worktree show nests it)."""
    if isinstance(value, dict):
        if isinstance(value.get("path"), str):
            return value["path"]
        values = value.values()
    elif isinstance(value, list):
        values = value
    else:
        return None
    for item in values:
        if found := _orca._first_path(item):
            return found
    return None


# Orca error codes / tokens indicating the saved coordinator mailbox terminal
# or Run is exited/missing and cannot accept new tasks or dispatches.
_STALE_MAILBOX_ERRORS = frozenset(
    {
        "selector_not_found",
        "stable_pane_required",
        "terminal_not_found",
        "terminal_handle_stale",
    }
)

# Orca worker-start error codes that deterministically prove Orca rejected the
# request before creating a dispatch or pasting the task into the terminal.
_SAFE_PRE_DISPATCH_ORCA_ERRORS = frozenset(
    {
        "task_not_startable",
        "task_not_found",
        "invalid_argument",
        "selector_not_found",
        "stable_pane_required",
        "terminal_worktree_mismatch",
        "terminal_not_found",
        "terminal_handle_stale",
        "consumer_fenced",
        "orchestration_migration_required",
    }
)


class OrcaError(ValueError):
    """An Orca CLI command failed; ``code`` is Orca's error code, when it gave one."""

    def __init__(self, message: str, code: str = "", *, dispatch_id: str = ""):
        super().__init__(message)
        self.code = code
        self.dispatch_id = dispatch_id


def _is_stale_mailbox_error(exc: Exception) -> bool:
    """True when Orca rejected a command due to an exited/missing mailbox terminal."""
    if not isinstance(exc, _orca.OrcaError):
        return False
    if exc.code in _orca._STALE_MAILBOX_ERRORS:
        return True
    lowered = str(exc).lower()
    return any(token in lowered for token in _orca._STALE_MAILBOX_ERRORS)


def _can_safely_stop_agy(exc: Exception) -> bool:
    """True only when Orca deterministically proved no dispatch was created."""
    return (
        isinstance(exc, _orca.OrcaError)
        and exc.code in _orca._SAFE_PRE_DISPATCH_ORCA_ERRORS
        and not exc.dispatch_id
    )


__all__ = [
    "ACTIVITY_CHARS",
    "ACTIVITY_ENTRIES",
    "AGENT_START_GRACE_SECONDS",
    "AGY_COLD_START_MAX_ATTEMPTS",
    "AGY_MODEL",
    "AGY_NOT_READY",
    "AGY_READY_LINE",
    "AGY_READY_POLL_SECONDS",
    "AGY_READY_READS",
    "AGY_READY_TIMEOUT_SECONDS",
    "ANSI",
    "ARGS_SCHEMA",
    "CHAT_TOOLS_OWNER_FILE",
    "CHAT_TOOLS_OWNER_PREFIX",
    "EPOCH_MS_FROM",
    "INPUT_KEYS",
    "LOG_CHARS",
    "LOG_LINES",
    "MAX_OUTPUT_CHARS",
    "NO_JSON",
    "OMP_EFFORT_ROLES",
    "OMP_HEADER_MODEL",
    "OMP_MODEL_CHECK_LIMIT",
    "OMP_MODEL_PROOF_SECONDS",
    "OMP_MODEL_ROLES",
    "OMP_SESSION_CLOCK_SLACK",
    "OMP_STATUS_MODEL",
    "POLL_SECONDS",
    "QUARANTINED_STATUS",
    "READ_ONLY",
    "SETTLED",
    "SHELL_PROMPT",
    "STALL_MINUTES",
    "TARGET_FLAGS",
    "TERMINAL_GONE_GRACE_SECONDS",
    "TRACKED_ONLY",
    "TRUST_PROMPT",
    "TRUST_PROMPT_LINES",
    "TYPE_CHECKING",
    "USAGE_MINUTES",
    "UTC",
    "_SAFE_PRE_DISPATCH_ORCA_ERRORS",
    "_STALE_MAILBOX_ERRORS",
    "AgentCheck",
    "AgentManager",
    "AgentQuestion",
    "AgentSpec",
    "BotPlugin",
    "BotTool",
    "FunctionToolkit",
    "OrcaError",
    "Path",
    "TextContextSource",
    "_block_text",
    "_can_safely_stop_agy",
    "_epoch",
    "_first_key",
    "_first_path",
    "_is_stale_mailbox_error",
    "_mail_args",
    "_omp_terminal_model",
    "_set_launch_model",
    "_stop_omp",
    "_tool_input",
    "agent_blocked",
    "agy_launch_flags",
    "agy_launch_receipt",
    "agy_ready",
    "agy_screen",
    "antigravity_model",
    "base64",
    "bot_tool",
    "clip",
    "closed_to",
    "command_of",
    "compact",
    "datetime",
    "hashlib",
    "instruction_protocol",
    "is_read_only",
    "is_secret",
    "json",
    "keep_fields",
    "log",
    "logging",
    "orca_pre_wake_gate",
    "orca_pre_wake_gate_applies",
    "orca_pre_wake_gate_recheck",
    "orca_screen",
    "output_entries",
    "re",
    "record_agent_usage",
    "screen_note",
    "scrubbed_env",
    "shlex",
    "shutil",
    "subprocess",
    "suppress",
    "time",
    "timedelta",
    "trim",
    "uuid",
    "wakes",
]
