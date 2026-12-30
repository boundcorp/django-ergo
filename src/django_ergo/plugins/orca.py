"""Orca plugin: manage Orca worktrees, terminals and workers with the Orca CLI.

    plugins:
      - name: orca
        environment: devbox        # pin every call to this Orca environment
        executable: orca-ide       # default: orca-ide if installed, else orca
        approve_changes: true      # orca_run waits for the user's approval
        root_only: true            # only the root session gets these tools
        timeout: 120               # seconds per command
        files_host: devbox         # ssh host holding the worktrees (default: the environment;
                                   # "" reads them on this host)
        max_attach_bytes: 20000000   # largest worktree file orca_attach brings into a chat
        max_upload_bytes: 200000000  # largest chat file orca_upload copies to a worktree
        agents: [codex, claude, omp]  # the agents ergo_agent_start may start here; add
                                      # antigravity for Google's agy CLI (docs/antigravity.md)
        worker_poll_seconds: 120   # how often an agent's watcher checks it
        usage_minutes: 10          # minimum minutes between agent-session usage scans
        stall_minutes: 8           # no new output this long: the card shows stalled and the
                                   # chat hears it once (see orca_screen)

The bot runs the CLI on the host Ergonaut runs on, as that user. Tools:

- ``orca_read``: read-only commands, no approval: ``status``, ``worktree
  ps|list|show|current``, ``terminal list|read|show``, ``repo
  list|show|search-refs``, ``orchestration run-list|worker-list|worker-read|
  worker-show``, ``search``, ``skills get`` (the CLI's own guides) and
  ``<subcommand> --help``.
- ``orca_screenshot``: capture the browser tab (in a worktree, or by page
  id) and attach the image to the chat. No approval: it only looks.
- ``orca_attach``: copy a file from an Orca worktree into the chat, as an
  attachment (screenshots, reports, logs a worker wrote). The path must stay
  inside the worktree (symlinks resolved), and secret-looking files (``.env*``,
  ``*.pem``, ``*.key``, anything named like a secret) are refused. Worktree
  files are read over ``ssh <files_host>``.
- ``orca_upload``: copy chat files (this chat's, or files another chat shared,
  by ``session_id``) into a folder of an Orca worktree, so a worker can use
  them (design mockups, specs). Same approval as ``orca_run``; the folder must
  stay inside the worktree, and secret-looking names are refused.
- An agent manager named ``orca`` (see bots.agents): ``ergo_agent_start``
  starts a supervised coding agent on a task as an Orca worker (approval),
  watched by a thread Worker (``agent:orca``) that polls the dispatch, passes
  the agent's questions to the chat (``ergo_agent_reply`` answers them with
  ``orchestration reply``) and brings its ``worker_done`` report back as a
  message. ``orca_start_worker`` does the same with Orca's parameter names. Each chat gets its own Orca Run
  and mailbox terminal, made on first use. Each check also reads the agent's
  latest output (``worker-read``: its transcript, or its terminal) into the
  worker's activity, which Ergonaut's worker cards show with the time since it
  last did something; ``worker_log`` reads the whole recent log on demand.
- The watcher also reads the coding agent's own session files from
  ``files_host`` (or this host) every ``usage_minutes`` and when it settles.
  It records Claude Code, Codex, and omp token counts per worker for Costs;
  scanning is best effort and never changes the worker outcome.
- When a worker settles, its agent terminal is closed (``worker-release``, or
  ``worker-stop`` if Orca hasn't settled the dispatch yet); cancelling a
  worker runs ``worker-stop``. Otherwise every finished worker leaves an idle
  agent CLI running on the Orca host.
- ``orca_run``: every other command (creating worktrees, stopping workers,
  sending to terminals...). Each call needs approval unless
  ``approve_changes: false``. It refuses ``orchestration worker-start``: a
  worker started that way has no watcher, so the chat never sees its progress
  or report. Workers start only through ``orca_start_worker`` /
  ``ergo_agent_start``, which replace a stale mailbox (``selector_not_found``,
  or ``stable_pane_required`` after Orca restarts) and retry once.

Arguments are passed as a list, never through a shell. ``--json`` is added
where the CLI accepts it, and with ``environment`` set the bot can't point a
call anywhere else.
"""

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

if TYPE_CHECKING:
    from typing import BinaryIO

    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.context import ContextSource
    from django_ergo.conversation.toolkit import Toolkit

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
            else keep_fields(item, fields)
            for item in value
        ]
    if isinstance(value, dict):
        return {k: keep_fields(v, fields) for k, v in value.items()}
    return value


def compact(stdout: str, fields: list[str] | None = None) -> str:
    """The CLI's JSON without indentation (and narrowed to ``fields``)."""
    try:
        data = json.loads(stdout)
    except ValueError:
        return stdout
    if isinstance(data, dict) and "result" in data:
        data = data["result"]
    if fields:
        data = keep_fields(data, set(fields))
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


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
    command = command_of(args)
    return any(command[: len(known)] == known for known in READ_ONLY)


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
log = logging.getLogger(__name__)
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
        clean = ANSI.sub("", str(line))
        if found := OMP_HEADER_MODEL.search(clean):
            header = found.group(1)
        elif found := OMP_STATUS_MODEL.search(clean) or QUARANTINED_STATUS.search(
            clean
        ):
            mentioned = found.group().lower()
    if header:
        quarantined = QUARANTINED_STATUS.search(header)
        return (quarantined.group().lower() if quarantined else ""), header
    return mentioned, ""


def _stop_omp(plugin, ctx, handle, observed, selected, provenance):  # noqa: PLR0913
    _set_launch_model(ctx, observed, provenance)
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
    clean = [ANSI.sub("", str(line)).rstrip() for line in lines]
    clean = [line for line in clean if line.strip()]
    if not checked_in and TRUST_PROMPT.search("\n".join(clean[-TRUST_PROMPT_LINES:])):
        return "a folder trust prompt blocked it"
    started = not launched_at or time.time() - launched_at >= AGENT_START_GRACE_SECONDS
    if clean and started and SHELL_PROMPT.match(clean[-1].strip()):
        return f"the agent exited to a shell prompt ({clean[-1].strip()[:80]})"
    return ""


def agy_screen(lines: list) -> list[str]:
    """A terminal read's non-blank lines without ANSI codes (bottom last)."""
    clean = [ANSI.sub("", str(line)).rstrip() for line in lines]
    return [line for line in clean if line.strip()]


def agy_ready(screen: list[str]) -> bool:
    """agy's signed-in input box is at the bottom (below it only its footer)
    and no sign-in or trust menu is drawn there. Only the bottom counts: an
    earlier sign-in flash can stay in the scrollback above the banner."""
    bottom = screen[-4:]
    return any(AGY_READY_LINE.match(line) for line in bottom) and not (
        AGY_NOT_READY.search("\n".join(bottom))
    )


def screen_note(screen: dict | None) -> str:
    """The progress suffix for the last screen check (``watch_screen``)."""
    state = (screen or {}).get("state")
    return f" · screen: {state.replace('_', ' ')}" if state else ""


def _tool_input(value) -> str:
    """A tool call's input in a line: its telling field, else compact JSON."""
    if isinstance(value, dict):
        for key in INPUT_KEYS:
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key]
    if value in (None, {}, []):
        return ""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


def _block_text(block) -> str:
    """A transcript block's text (text blocks, or a result's output)."""
    if not isinstance(block, dict):
        return str(block)
    for key in ("text", "output", "content"):
        value = block.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return "\n".join(_block_text(v) for v in value)
    return ""


def _epoch(value) -> float | None:
    """Seconds since the epoch from Orca's times: epoch ms/s numbers or ISO text."""
    if isinstance(value, bool) or value in (None, ""):
        return None
    if isinstance(value, int | float):
        return value / 1000 if value > EPOCH_MS_FROM else float(value)
    try:
        when = datetime.fromisoformat(
            str(value).strip().replace(" ", "T").replace("Z", "+00:00")
        )
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)  # SQLite's datetime('now') is UTC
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
            at = _epoch(message.get("timestamp"))
            for block in message.get("blocks") or []:
                kind = block.get("type") if isinstance(block, dict) else "text"
                if kind == "tool-call":
                    name = str(block.get("name") or "tool")
                    text = f"{name} {_tool_input(block.get('input'))}".strip()
                    entries.append(
                        {
                            "kind": "tool",
                            "text": clip(text, chars, one_line=False),
                            "at": at,
                        }
                    )
                elif kind == "tool-result":
                    text = _block_text(block)
                    entries.append(
                        {
                            "kind": "error" if block.get("isError") else "result",
                            "text": clip(text, chars, one_line=False),
                            "at": at,
                        }
                    )
                elif kind == "text":
                    text = _block_text(block)
                    if text.strip():
                        entries.append(
                            {
                                "kind": role,
                                "text": clip(text, chars, one_line=False),
                                "at": at,
                            }
                        )
        return "transcript", entries
    terminal = read.get("terminal") or {}
    lines = [ANSI.sub("", str(line)).rstrip() for line in terminal.get("tail") or []]
    entries = [
        {"kind": "terminal", "text": clip(line, chars, one_line=False), "at": None}
        for line in lines
        if line.strip()
    ]
    return "terminal", entries


AGY_MODEL = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}")


def antigravity_model(model: str) -> str:
    """The agy model slug for ``antigravity/<slug>`` (or a bare slug): one plain
    token, so nothing but a model name reaches agy's ``--model``."""
    slug = model.removeprefix("antigravity/")
    if not AGY_MODEL.fullmatch(slug):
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
        if found := _first_key(item, keys):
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
        if found := _first_path(item):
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
    if not isinstance(exc, OrcaError):
        return False
    if exc.code in _STALE_MAILBOX_ERRORS:
        return True
    lowered = str(exc).lower()
    return any(token in lowered for token in _STALE_MAILBOX_ERRORS)


def _can_safely_stop_agy(exc: Exception) -> bool:
    """True only when Orca deterministically proved no dispatch was created."""
    return (
        isinstance(exc, OrcaError)
        and exc.code in _SAFE_PRE_DISPATCH_ORCA_ERRORS
        and not exc.dispatch_id
    )


class OrcaPlugin(BotPlugin):
    name = "orca"
    description = "Manage Orca worktrees, terminals and workers"

    def delegate_unapproved_exec(self) -> bool:
        return not getattr(self, "approve_changes", True)

    def on_load(self) -> None:
        register_wake_liveness_gate()
        self.environment = str(self.config.get("environment") or "")
        self.executable = str(
            self.config.get("executable")
            or ("orca-ide" if shutil.which("orca-ide") else "orca")
        )
        self.approve_changes = bool(self.config.get("approve_changes", True))
        self.root_only = bool(self.config.get("root_only", True))
        self.timeout = int(self.config.get("timeout", 120))
        self.files_host = str(self.config.get("files_host", self.environment) or "")
        self.usage_minutes = float(self.config.get("usage_minutes", USAGE_MINUTES))
        self.max_attach_bytes = int(self.config.get("max_attach_bytes", 20_000_000))
        self.max_upload_bytes = int(self.config.get("max_upload_bytes", 200_000_000))
        self.poll_seconds = float(self.config.get("worker_poll_seconds", POLL_SECONDS))
        self.stall_minutes = float(self.config.get("stall_minutes", STALL_MINUTES))
        self.scoped_repositories = self.config.get("scoped_repositories")
        if "scoped_repositories" in self.config:
            if (
                not isinstance(self.scoped_repositories, dict)
                or not self.scoped_repositories
            ):
                msg = (
                    "scoped_repositories must be a nonempty alias-to-repository mapping"
                )
                raise ValueError(msg)
            if not all(
                isinstance(alias, str)
                and re.fullmatch(r"[a-zA-Z0-9_-]+", alias)
                and isinstance(repo, str)
                and repo.startswith(("id:", "name:", "path:"))
                for alias, repo in self.scoped_repositories.items()
            ):
                msg = "Scoped repositories require simple aliases and pinned Orca repo selectors"
                raise ValueError(msg)
            if any(p.name in {"bash", "local_shell"} for p in self.bot.plugins):
                msg = "Scoped Orca cannot be combined with bash or local_shell"
                raise ValueError(msg)
        self.manager = OrcaAgents(self)
        self.liveness_client = getattr(self, "liveness_client", None)
        register_wake_liveness_gate()

    def argv(self, args: list[str]) -> list[str]:
        args = [str(a) for a in args]
        if not args:
            msg = "Give the Orca command to run, e.g. ['status']"
            raise ValueError(msg)
        if self.environment:
            if any(a.split("=")[0] in TARGET_FLAGS for a in args):
                msg = f"This bot only manages the {self.environment!r} environment."
                raise ValueError(msg)
            args += ["--environment", self.environment]
        if "--json" not in args and command_of(args) not in NO_JSON:
            args.append("--json")
        return [self.executable, *args]

    def run(self, args: list[str], fields: list[str] | None = None) -> str:
        try:
            proc = subprocess.run(  # noqa: S603 — argv list, no shell
                self.argv(args),
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
                env=scrubbed_env(),
            )
        except FileNotFoundError:
            return f"The Orca CLI ({self.executable}) is not installed on this host."
        except subprocess.TimeoutExpired:
            return f"Timed out after {self.timeout}s."
        if proc.returncode:
            output = f"Exit {proc.returncode}:\n{(proc.stdout + proc.stderr).strip()}"
            return trim(output, MAX_OUTPUT_CHARS)
        return (
            trim(compact(proc.stdout.strip(), fields), MAX_OUTPUT_CHARS)
            or "(no output)"
        )

    def _tracked_mail(self, args: list[str]) -> bool:
        """Fence mail already owned by a durable worker, including settled ones.

        Unknown message ids keep the CLI's normal sender authorization; this is
        not an inventory of every remote message or permission to impersonate it.
        """
        from django_ergo.conversation.models import Worker

        command, flags = _mail_args(args)
        if command not in {("orchestration", "reply"), ("orchestration", "send")}:
            return False
        # Validate a pinned environment before consulting that environment's ids.
        self.argv(args)
        question_id = flags.get("id", "")
        target = flags.get("to", "")
        if not question_id and not target:
            return False
        workers = Worker.objects.filter(
            bot_name=self.bot.name, function__in=["agent:orca", "orca:watch"]
        ).only("args", "state", "function")
        for worker in workers:
            saved = worker.args or {}
            handle = saved.get("handle") or self.manager.worker_handle(worker) or {}
            if command == ("orchestration", "send"):
                if (
                    handle.get("dispatch")
                    and target == f"dispatch:{handle['dispatch']}"
                ):
                    return True
                continue
            ids = set((worker.state or {}).get("seen") or [])
            ids.update(saved.get("_agent_replies") or {})
            for row in saved.get(instruction_protocol.KEY) or []:
                receipt = row.get("receipt") or {}
                message = receipt.get("message") or {}
                ids.add(message.get("id"))
                ids.add(row.get("message_id"))
                ids.add((row.get("acknowledgement_claim") or {}).get("message_id"))
                ids.add((row.get("acknowledgement") or {}).get("message_id"))
            if question_id in ids:
                return True
        return False

    def change(self, args: list[str], fields: list[str] | None = None) -> str:
        """``orca_run``: any command, except starting workers by hand."""
        command = command_of(args)
        if not is_read_only(args) and self._tracked_mail(args):
            return (
                "Use ergo_orca_instruct for versioned follow-up instructions, or "
                "ergo_agent_reply for a question. Raw dispatch mail bypasses durable "
                "tracking; transport consumption does not prove model acceptance."
            )
        if command in TRACKED_ONLY and not is_read_only(args):
            return (
                "Start workers with orca_start_worker (or ergo_agent_start), not "
                "orca_run: only those make a worker this chat tracks, with its "
                "progress, questions, usage and final report. If orca_start_worker "
                "fails, tell the user its error instead of starting one by hand."
            )
        return self.run(args, fields)

    def read(self, args: list[str], fields: list[str] | None = None) -> str:
        if not is_read_only(args):
            return (
                f"{' '.join(command_of(args)) or args!r} can change Orca state; "
                "use orca_run, which asks the user first."
            )
        return self.run(args, fields)

    # -- attaching worktree files -------------------------------------------

    def worktree_path(self, worktree: str) -> str:
        proc = subprocess.run(  # noqa: S603 — argv list, no shell
            self.argv(["worktree", "show", "--worktree", worktree]),
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
            env=scrubbed_env(),
        )
        found = (
            _first_path(json.loads(proc.stdout))
            if proc.returncode == 0 and proc.stdout.strip()
            else None
        )
        if not found:
            msg = f"No worktree {worktree!r}: {(proc.stderr or proc.stdout).strip()[:300]}"
            raise ValueError(msg)
        return found

    def fetch(self, root: str, path: str) -> tuple[str, bytes]:
        """A file inside the worktree at ``root``: its resolved path and bytes."""
        from django_ergo.plugins._common import fetch_file

        return fetch_file(
            root,
            path,
            host=self.files_host,
            limit=self.max_attach_bytes,
            timeout=self.timeout,
        )

    def screenshot(
        self,
        ctx: ToolContext,
        worktree: str = "",
        page: str = "",
        image_format: str = "png",
    ) -> dict:
        """Capture a browser tab and attach the image to the chat."""
        import base64
        from datetime import UTC
        from datetime import datetime

        from django_ergo.conversation.attachments import save_session_file

        if ctx.session is None:
            msg = "Screenshots go into a chat"
            raise ValueError(msg)
        image_format = "jpeg" if image_format in ("jpg", "jpeg") else "png"
        args = ["screenshot", "--format", image_format]
        if worktree:
            args += ["--worktree", worktree]
        if page:
            args += ["--page", page]
        proc = subprocess.run(  # noqa: S603 — argv list, no shell
            self.argv(args),
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
            env=scrubbed_env(),
        )
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            payload = {}
        data = (payload.get("result") or {}).get("data") if payload.get("ok") else None
        if not data:
            error = (payload.get("error") or {}).get("message") or (
                proc.stderr or proc.stdout
            ).strip()[:500]
            msg = f"Screenshot failed: {error}"
            raise ValueError(msg)
        stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
        row = save_session_file(
            ctx.session,
            f"screenshot-{stamp}.{'jpg' if image_format == 'jpeg' else 'png'}",
            base64.b64decode(data),
            source="bot",
            metadata={
                "from_orca": {"screenshot": {"worktree": worktree, "page": page}}
            },
        )
        return {"id": str(row.id), "filename": row.filename, "size": row.size}

    def attach(
        self, ctx: ToolContext, worktree: str, path: str, filename: str = ""
    ) -> dict:
        import posixpath

        from django_ergo.conversation.attachments import save_session_file

        if ctx.session is None:
            msg = "Attachments need a chat"
            raise ValueError(msg)
        resolved, data = self.fetch(self.worktree_path(worktree), path)
        row = save_session_file(
            ctx.session,
            filename or posixpath.basename(resolved),
            data,
            source="bot",
            metadata={"from_orca": {"worktree": worktree, "path": resolved}},
        )
        return {
            "id": str(row.id),
            "filename": row.filename,
            "media_type": row.media_type,
            "size": row.size,
        }

    def push(self, root: str, folder: str, name: str, data: bytes | BinaryIO) -> str:
        """Write ``data`` (bytes, or a binary file streamed in chunks) as
        ``folder/name`` inside the worktree at ``root``; returns its path."""
        import posixpath
        import shlex

        if "/" in name or name in ("", ".", "..") or is_secret(name):
            msg = f"{name!r} can't be written to a worktree"
            raise ValueError(msg)
        target = posixpath.normpath(
            folder if folder.startswith("/") else posixpath.join(root, folder or ".")
        )
        if target != root.rstrip("/") and not target.startswith(root.rstrip("/") + "/"):
            msg = f"{folder} is outside the worktree"
            raise ValueError(msg)
        script = (
            f"set -e; r=$(realpath -e -- {shlex.quote(root)}); "
            f"mkdir -p -- {shlex.quote(target)}; d=$(realpath -e -- {shlex.quote(target)}); "
            'case "$d" in "$r"|"$r"/*) ;; *) echo "outside the worktree" >&2; exit 3;; esac; '
            f'f="$d"/{shlex.quote(name)}; '
            'test -L "$f" && { echo "refusing to write through a symlink" >&2; exit 5; }; '
            'cat > "$f"; printf "%s" "$f"'
        )
        argv = (
            ["ssh", "-o", "BatchMode=yes", self.files_host, script]
            if self.files_host
            else ["sh", "-c", script]
        )
        if isinstance(data, bytes):
            proc = subprocess.run(  # noqa: S603 — fixed script; paths are shell-quoted
                argv,
                input=data,
                capture_output=True,
                timeout=self.timeout,
                check=False,
                env=scrubbed_env(),
            )
            returncode, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        else:
            returncode, stdout, stderr = self.stream_to(argv, data)
        if returncode:
            err_text = self._decode_output(stderr)
            msg = f"Couldn't write {name}: {err_text.strip()[:300]}"
            raise ValueError(msg)
        return self._decode_output(stdout).strip()

    def stream_to(self, argv: list[str], handle: BinaryIO) -> tuple[int, bytes, bytes]:
        """Run ``argv`` with ``handle`` copied to its stdin in chunks, so a large
        file never sits in memory. The timeout covers the command after the copy."""
        import tempfile

        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(  # noqa: S603 — fixed script; paths are shell-quoted
                argv, stdin=subprocess.PIPE, stdout=out, stderr=err, env=scrubbed_env()
            )
            try:
                with proc.stdin:
                    shutil.copyfileobj(handle, proc.stdin, 1024 * 1024)
            except BrokenPipeError:
                pass  # the command exited early; its status and stderr say why
            try:
                proc.wait(timeout=self.timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
            out.seek(0)
            err.seek(0)
            return proc.returncode, out.read(), err.read()

    def upload(
        self,
        ctx: ToolContext,
        worktree: str,
        files: list[str],
        folder: str = "design",
        session_id: str = "",
    ) -> list[dict]:
        """Copy chat files into ``folder`` of a worktree."""
        from django_ergo.conversation.attachments import check_snapshot_access
        from django_ergo.conversation.attachments import find_session_file
        from django_ergo.conversation.models import ConversationSession

        if ctx.session is None:
            msg = "Uploading needs a chat"
            raise ValueError(msg)
        source = ctx.session
        if session_id and session_id != str(ctx.session.id):
            from django_ergo.bots.delegate import delegate_session_readable
            from django_ergo.bots.policy_review import is_restricted_actor

            if is_restricted_actor(ctx):
                msg = "This turn can only upload files from its current room session."
                raise ValueError(msg)
            source = ConversationSession.objects.filter(
                id=session_id, user_id=ctx.session.user_id
            ).first()
            if (
                source is None
                or closed_to(ctx.bot, source)
                or not delegate_session_readable(ctx, source)
            ):
                msg = f"No chat {session_id} of yours"
                raise ValueError(msg)
        rows = [find_session_file(source, ref) for ref in files]
        for row in rows:
            check_snapshot_access(row, ctx.session, transfer=True)
        root = self.worktree_path(worktree)
        written = []
        for row in rows:
            if row.size > self.max_upload_bytes:
                msg = f"{row.filename} is larger than {self.max_upload_bytes} bytes"
                raise ValueError(msg)
            with row.file.open("rb") as handle:
                path = self.push(root, folder, row.filename, handle)
            written.append({"file": row.filename, "path": path, "size": row.size})
        return written

    # -- supervised Orca workers as thread Workers ---------------------------

    def cli_json(self, args: list[str], *, timeout: float | None = None) -> dict:
        """Run a CLI command and return its JSON result; raise with Orca's error."""
        proc = subprocess.run(  # noqa: S603 — argv list, no shell
            self.argv(args),
            capture_output=True,
            text=True,
            timeout=self.timeout if timeout is None else timeout,
            check=False,
            env=scrubbed_env(),
        )
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            payload = {}
        if proc.returncode or payload.get("ok") is False:
            details = payload.get("error") or {}
            recorded_dispatch = ""
            if args[:2] == ["orchestration", "worker-start"]:
                from django_ergo.bots.agent_launches import checkpoint

                result = payload.get("result") or {}
                dispatch_id = _first_key(result, ("dispatchId", "dispatch_id"))
                known = {"dispatch": dispatch_id} if dispatch_id else {}
                if "nativeUsageIdentity" in result:
                    known["nativeUsageIdentity"] = result["nativeUsageIdentity"]
                err_extra = {}
                if details.get("code"):
                    err_extra["worker_error_code"] = str(details["code"])
                err_data = details.get("data") or {}
                unknown_dispatch = (
                    _first_key(err_data, ("dispatchId", "dispatch_id"))
                    if isinstance(err_data, dict)
                    else ""
                )
                if unknown_dispatch:
                    err_extra["operation_unknown_dispatch"] = unknown_dispatch
                recorded_dispatch = dispatch_id or unknown_dispatch or ""
                checkpoint("worker_error", handle=known, **err_extra)
            elif args[:2] == ["orchestration", "task-create"] and details.get("code"):
                from django_ergo.bots.agent_launches import checkpoint

                checkpoint("task_create", pre_task_error_code=str(details["code"]))
            error = details.get("message") or (proc.stderr or proc.stdout).strip()[:600]
            msg = f"orca {' '.join(command_of(args))} failed: {error}"
            raise OrcaError(
                msg,
                str(details.get("code") or ""),
                dispatch_id=recorded_dispatch,
            )
        return payload.get("result", payload)

    def _mailbox_terminal_state(self, handle: str) -> str:
        """Probe a saved coordinator mailbox terminal: 'live' | 'stale' | 'unknown'."""
        try:
            terminal = self.cli_json(["terminal", "show", "--terminal", handle])
        except OrcaError as exc:
            is_stale = _is_stale_mailbox_error(exc) or "not_found" in str(exc).lower()
            return "stale" if is_stale else "unknown"
        except (OSError, subprocess.SubprocessError):
            return "unknown"
        info = terminal.get("terminal", terminal) if isinstance(terminal, dict) else {}
        if not isinstance(info, dict):
            return "unknown"
        exited = (
            (info.get("connected") is False and info.get("paneRuntimeId") == -1)
            or info.get("closed") is True
            or str(info.get("status") or "").lower() in {"exited", "closed", "gone"}
        )
        return "stale" if exited else "live"

    def _create_mailbox(self, ctx: ToolContext, worktree: str) -> tuple[str, str]:
        """Create a fresh coordinator mailbox terminal and Orca Run for this chat."""
        from django_ergo.conversation.models import ConversationSession

        session = ctx.session
        meta = dict(session.metadata or {})
        place = self.environment or "local"
        title = (session.user_title or meta.get("title") or f"{ctx.bot.name} chat")[:60]
        terminal = self.cli_json(
            [
                "terminal",
                "create",
                "--worktree",
                worktree,
                "--title",
                f"Ergo {ctx.bot.name} mailbox: {title}",
            ]
        )
        handle = _first_key(terminal, ("handle", "terminalHandle"))
        if not handle:
            msg = f"Orca made no mailbox terminal: {json.dumps(terminal)[:300]}"
            raise ValueError(msg)
        run = self.cli_json(
            [
                "orchestration",
                "run-create",
                "--objective",
                f"{ctx.bot.name}: {title}",
                "--from",
                handle,
            ]
        )
        run_id = _first_key(run, ("runId", "run_id", "id"))
        orca = dict(meta.get("orca") or {})
        orca[place] = {"mailbox": handle, "run": run_id}
        meta["orca"] = orca
        ConversationSession.objects.filter(pk=session.pk).update(metadata=meta)
        session.metadata = meta
        return handle, run_id

    def _forget_matching_mailbox(
        self, ctx: ToolContext | None, mailbox: str, run_id: str
    ) -> bool:
        """Drop the chat's saved mailbox only if it still matches the stale pair."""
        from django_ergo.conversation.models import ConversationSession

        session = getattr(ctx, "session", None)
        if session is None:
            return False
        place = self.environment or "local"
        fresh_meta = (
            ConversationSession.objects.filter(pk=session.pk)
            .values_list("metadata", flat=True)
            .first()
        )
        meta = dict(
            fresh_meta if isinstance(fresh_meta, dict) else (session.metadata or {})
        )
        orca = dict(meta.get("orca") or {})
        saved = orca.get(place)
        if not isinstance(saved, dict) or (
            saved.get("mailbox") != mailbox or saved.get("run") != run_id
        ):
            return False
        orca.pop(place, None)
        meta["orca"] = orca
        ConversationSession.objects.filter(pk=session.pk).update(metadata=meta)
        session.metadata = meta
        return True

    def mailbox(
        self, ctx: ToolContext, worktree: str, *, force_new: bool = False
    ) -> tuple[str, str]:
        """This chat's Orca mailbox terminal and Run, created on first use and kept in
        the session's metadata. Workers report to the Run; Orca needs a terminal to
        bind the Run to (a remote run-create otherwise binds whatever is active).
        If the saved mailbox terminal has exited or vanished, creates a fresh
        mailbox terminal and Run (existing workers keep their own Run/mailbox handles)."""
        session = ctx.session
        meta = dict(session.metadata or {})
        place = self.environment or "local"
        saved = (meta.get("orca") or {}).get(place) or {}
        if not force_new and saved.get("mailbox") and saved.get("run"):
            state = self._mailbox_terminal_state(saved["mailbox"])
            if state != "stale":
                return saved["mailbox"], saved["run"]
            log.warning(
                "Saved Orca mailbox %s for run %s is exited/missing; "
                "creating a fresh mailbox terminal and Run",
                saved["mailbox"],
                saved["run"],
            )
        return self._create_mailbox(ctx, worktree)

    epoch = staticmethod(_epoch)

    def worker_show_full(self, dispatch: str, *, timeout: float | None = None) -> dict:
        """``worker-show`` with the full projection; older Orca prints it by
        default and doesn't know ``--full``."""
        args = ["orchestration", "worker-show", "--dispatch", dispatch]
        started = time.monotonic() if timeout is not None else None
        try:
            return self.cli_json(
                [*args, "--full"],
                **({"timeout": timeout} if timeout is not None else {}),
            )
        except OrcaError as exc:
            if "Unknown flag --full" not in str(exc):
                raise
            if timeout is not None:
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    msg = "Orca worker-show timeout exceeded"
                    raise TimeoutError(msg) from exc
                return self.cli_json(args, timeout=remaining)
            return self.cli_json(args)

    def resolved_worktree(self, selector: str) -> tuple[str, str | None]:
        """Resolve the stable Orca selector and, when encoded, its host path."""
        if selector.startswith("id:"):
            _, separator, path = selector.partition("::")
            return selector, path if separator and path.startswith("/") else None
        try:
            shown = self.cli_json(["worktree", "show", "--worktree", selector])
        except (OSError, subprocess.TimeoutExpired, ValueError):
            log.warning(
                "Couldn't resolve worktree path for usage capture", exc_info=True
            )
            return selector, None
        worktree_id = _first_key(shown, ("id",))
        if not worktree_id:
            msg = f"No worktree {selector!r}"
            raise ValueError(msg)
        return f"id:{worktree_id}", _first_path(shown)

    def pin_omp_model(self, worktree: str, model: str, effort: str = "") -> None:
        """Make omp in this worktree use ``model`` (at ``effort``) for every chat
        model role: a project ``.omp/config.yml`` overrides the host's roles. A
        role left out would keep the host's model (subtasks on another
        subscription than the one the router picked). The folder ignores
        itself, so the setting never shows up in git."""
        root = self.worktree_path(worktree)
        selector = f"{model}:{effort}" if effort else model
        config = (
            "retry:\n  modelFallback: false\n"
            "prewalk:\n  enabled: false\n"
            "advisor:\n  enabled: false\n"
            "modelRoles:\n"
        ) + "".join(
            f"  {role}: {json.dumps(selector if role in OMP_EFFORT_ROLES else model)}\n"
            for role in OMP_MODEL_ROLES
        )
        self.push(root, ".omp", "config.yml", config.encode())
        self.push(root, ".omp", ".gitignore", b"*\n")

    def launch_model_args(
        self, worktree: str, agent: str, model: str, effort: str
    ) -> list[str]:
        """worker-start's model flags for ``agent`` (omp's go in its worktree)."""
        from django_ergo.bots.routing import google_agent_refusal

        if refusal := google_agent_refusal(agent, model):
            raise ValueError(refusal)
        if agent == "omp" and model:
            # Orca can't pass a model to omp at launch; omp reads it from the worktree.
            self.pin_omp_model(worktree, model, effort)
            return []
        if agent == "omp" and effort:
            msg = "omp takes effort only together with a model"
            raise ValueError(msg)
        if agent == "antigravity":
            # Ergo starts agy itself (start_agy_terminal) and hands Orca that
            # terminal; worker-start takes no --model/--effort with --terminal,
            # so agy's own flags go on agy's launch command instead.
            agy_launch_flags(model, effort)
            return []
        return [
            *(["--model", model] if model else []),
            *(["--effort", effort] if effort else []),
        ]

    def _create_task_with_mailbox_heal(
        self, ctx: ToolContext, worktree: str, full_spec: str, title: str
    ) -> tuple[str, str, str]:
        """Resolve mailbox/Run and create the Orca task, recreating a stale mailbox once."""
        from django_ergo.bots.agent_launches import checkpoint

        place = self.environment or "local"
        session = getattr(ctx, "session", None)
        prior_saved = (
            ((session.metadata or {}).get("orca") or {}).get(place) or {}
            if session is not None
            else {}
        )
        mailbox, run_id = self.mailbox(ctx, worktree)
        reused_saved = (
            session is not None
            and bool(prior_saved.get("mailbox"))
            and mailbox == prior_saved.get("mailbox")
            and run_id == prior_saved.get("run")
        )
        checkpoint(
            "task_create",
            handle={"mailbox": mailbox, "run": run_id},
            pre_task_error_code="",
        )
        try:
            task = self.cli_json(
                [
                    "orchestration",
                    "task-create",
                    "--spec",
                    full_spec,
                    "--task-title",
                    title,
                    "--run",
                    run_id,
                    "--from",
                    mailbox,
                ]
            )
        except OrcaError as exc:
            if not (reused_saved and _is_stale_mailbox_error(exc)):
                raise
            log.warning(
                "Orca task-create rejected stale mailbox %s (run %s): %s; "
                "recreating mailbox terminal and Run once",
                mailbox,
                run_id,
                exc,
            )
            mailbox, run_id = self._create_mailbox(ctx, worktree)
            checkpoint(
                "task_create",
                handle={"mailbox": mailbox, "run": run_id},
                pre_task_error_code="",
            )
            task = self.cli_json(
                [
                    "orchestration",
                    "task-create",
                    "--spec",
                    full_spec,
                    "--task-title",
                    title,
                    "--run",
                    run_id,
                    "--from",
                    mailbox,
                ]
            )
        task_id = _first_key(task, ("taskId", "task_id", "id"))
        return task_id, run_id, mailbox

    def dispatch(  # noqa: PLR0913
        self,
        ctx: ToolContext,
        spec: str,
        worktree: str,
        agent: str,
        title: str,
        model: str = "",
        effort: str = "",
    ) -> tuple[str, str, str, dict]:
        """Create the task and worker: task id, run id, owning mailbox, receipt."""
        from django_ergo.bots.agent_launches import checkpoint
        from django_ergo.bots.agent_launches import require_admitted_selection

        if agent == "antigravity":
            # An unknown agy model or effort fails before any Orca task exists.
            agy_launch_flags(model, effort)
        require_admitted_selection(agent, model, effort)

        full_spec = spec + "\n\n" + instruction_protocol.CHECKPOINT_GUIDANCE
        # Bound the argv below the per-argument limit on Linux as well as Orca's
        # prompt budget. Count UTF-8 bytes, including our checkpoint guidance.
        if len(full_spec.encode("utf-8")) > 64 * 1024:
            msg = "Orca task spec exceeds the 65536-byte launch limit"
            raise ValueError(msg)
        checkpoint(
            "mailbox",
            worktree=worktree,
            external_spec_hash=hashlib.sha256(full_spec.encode("utf-8")).hexdigest(),
        )
        task_id, run_id, mailbox = self._create_task_with_mailbox_heal(
            ctx, worktree, full_spec, title
        )
        checkpoint("task_verification", handle={"task": task_id})
        listing = ["orchestration", "task-list", "--run", run_id, "--from", mailbox]
        try:
            tasks = self.cli_json([*listing, "--full"])
        except OrcaError as exc:
            # Older Orca returns full rows by default and does not know --full.
            if "Unknown flag --full" not in str(exc):
                raise
            tasks = self.cli_json(listing)
        stored = next(
            (row for row in tasks.get("tasks", []) if row.get("id") == task_id), None
        )
        if not task_id or not stored or stored.get("spec") != full_spec:
            msg = "Orca task spec could not be verified in full; no worker launched"
            raise ValueError(msg)
        launch = self.launch_model_args(worktree, agent, model, effort)
        agy_terminal = ""
        if agent == "antigravity":
            # Orca would paste the preamble as soon as its tui-idle check passes,
            # which agy's transient sign-in screen satisfies. Start agy here, wait
            # for its ready input box, then hand Orca that terminal.
            checkpoint("agy_starting")
            agy_terminal = self.start_agy_terminal(worktree, title, model, effort)
        from django_ergo.bots.agent_launches import current_worker_start_request_id

        request_id = current_worker_start_request_id()
        args = [
            "orchestration",
            "worker-start",
            "--task",
            task_id,
            "--worktree",
            worktree,
            *(["--terminal", agy_terminal] if agy_terminal else ["--agent", agent]),
            "--run",
            run_id,
            "--from",
            mailbox,
            *(["--retry-request", request_id] if request_id else []),
            *launch,
        ]
        ws_handle = {"agy_terminal": agy_terminal} if agy_terminal else None
        launch_argv = None
        if agent == "antigravity":
            from django_ergo.plugins.agy_child_path import agy_child_argv

            # #475's canonical child argv is what runs agy; worker-start only
            # hands Orca the ready terminal and carries no model or effort.
            launch_argv = agy_child_argv(agy_launch_flags(model, effort))
        try:
            receipt = self._invoke_worker_start(
                args,
                agy_terminal=agy_terminal,
                ws_handle=ws_handle,
                request_id=request_id,
                launch_argv=launch_argv,
            )
        except OrcaError as exc:
            if exc.code in _STALE_MAILBOX_ERRORS and not exc.dispatch_id:
                self._forget_matching_mailbox(ctx, mailbox, run_id)
            raise
        return task_id, run_id, mailbox, receipt

    def _invoke_worker_start(
        self,
        args: list[str],
        *,
        agy_terminal: str,
        ws_handle: dict | None,
        request_id: str,
        launch_argv: list[str] | None = None,
    ) -> dict:
        """``launch_argv``: the agent's own command when worker-start doesn't
        carry it (agy's canonical child argv); else worker-start's argv is it."""
        from django_ergo.bots.agent_launches import checkpoint

        requested = launch_argv if launch_argv is not None else args
        try:
            checkpoint(
                "worker_start",
                handle=ws_handle or None,
                requested_argv=requested,
                orca_worker_start_argv=args,
                **({"worker_start_request_id": request_id} if request_id else {}),
            )
        except Exception:
            if agy_terminal:
                self.stop_agy_terminal(agy_terminal)
            raise
        try:
            receipt = self.cli_json(args)
        except Exception as exc:
            if agy_terminal and _can_safely_stop_agy(exc):
                from django_ergo.bots.agent_launches import record_agy_terminal_stopped

                self.stop_agy_terminal(agy_terminal)
                outcome = self.confirm_agy_terminal_stopped(agy_terminal)
                with suppress(Exception):
                    record_agy_terminal_stopped(agy_terminal, outcome)
            raise
        if agy_terminal:
            receipt = {**receipt, "ergoAgyTerminal": agy_terminal}
        dispatch_id = _first_key(receipt, ("dispatchId", "dispatch_id"))
        known = {"dispatch": dispatch_id} if dispatch_id else {}
        if "nativeUsageIdentity" in receipt:
            known["nativeUsageIdentity"] = receipt["nativeUsageIdentity"]
        checkpoint(
            "worker_response",
            handle=known,
            accepted_argv=requested if dispatch_id else None,
            argv_provenance=(
                "agy canonical child argv (agy_child_argv); worker-start returned "
                "dispatch identity; model acceptance unverified"
                if launch_argv is not None
                else "worker-start returned dispatch identity; model acceptance unverified"
            ),
        )
        return receipt

    def seed_claude_trust(self, worktree: str, path: str) -> None:
        """Trust only a registered Orca repo's worktree, before interactive Claude starts."""
        self.seed_folder_trust(worktree, path, "Claude")

    def seed_agy_trust(self, worktree: str, path: str) -> None:
        """Add a registered Orca repo's worktree to agy's ``trustedWorkspaces``.

        Without it agy opens at "Do you trust this folder?", Orca's ready check
        still passes, and the task paste goes to that dialog: agy kept only the
        tail of the preamble (no dispatch capability) and the paste's Enter
        answered the dialog. agy itself writes this list when trust is accepted."""
        self.seed_folder_trust(worktree, path, "agy")

    def _start_agy_terminal_once(
        self, worktree: str, title: str, model: str, effort: str, flags: list[str]
    ) -> tuple[str | None, dict]:
        """Run one agy PTY cold-start attempt; returns (handle, {}) on ready or
        (None, failure_info) after stopping and checking the dead terminal."""
        from django_ergo.bots.agent_launches import record_agy_terminal
        from django_ergo.plugins.agy_child_path import agy_child_command

        created = self.cli_json(
            [
                "terminal",
                "create",
                "--worktree",
                worktree,
                "--title",
                f"agy: {title}"[:80],
                "--command",
                agy_child_command(flags),
            ]
        )
        handle = _first_key(created, ("handle", "terminalHandle")) or _first_key(
            created.get("terminal") or {}, ("handle", "terminalHandle")
        )
        if not handle:
            msg = f"Orca made no agy terminal: {json.dumps(created)[:300]}"
            raise ValueError(msg)
        try:
            record_agy_terminal(handle, model, effort)
        except Exception:
            self.stop_agy_terminal(handle)
            raise
        deadline = time.monotonic() + AGY_READY_TIMEOUT_SECONDS
        ready, last, seen = 0, [], False
        while True:
            try:
                read = self.cli_json(
                    ["terminal", "read", "--terminal", handle, "--limit", "40"]
                )
                last = agy_screen((read.get("terminal") or {}).get("tail") or [])
                seen = True
            except Exception as exc:  # noqa: BLE001 — retried until the deadline
                log.info("agy terminal %s not readable yet: %s", handle, exc)
                last = []
            ready = ready + 1 if agy_ready(last) else 0
            if ready >= AGY_READY_READS:
                return handle, {}
            if time.monotonic() >= deadline:
                break
            time.sleep(AGY_READY_POLL_SECONDS)
        self.stop_agy_terminal(handle)
        shown = " / ".join(line.strip() for line in last[-3:])[:200]
        signed_out = bool(AGY_NOT_READY.search("\n".join(last[-6:])))
        reason = (
            "agy isn't signed in or is at a dialog"
            if signed_out
            else "agy never showed its input box"
        )
        msg = f"{reason} after {AGY_READY_TIMEOUT_SECONDS}s; no task was sent (screen: {shown})"
        outcome = self.confirm_agy_terminal_stopped(handle)
        if outcome not in {"exited", "gone"}:
            msg += f"; its terminal {handle} is not confirmed stopped ({outcome})"
        return None, {
            "handle": handle,
            "msg": msg,
            "outcome": outcome,
            "seen": seen,
            "signed_out": signed_out,
        }

    def start_agy_terminal(
        self, worktree: str, title: str, model: str = "", effort: str = ""
    ) -> str:
        """Start agy in a new terminal of ``worktree``; its handle once agy is ready.

        ``model`` and ``effort`` become agy's own ``--model``/``--effort`` flags
        (checked against ``bots.routing.AGY_WORKER_MODELS``/``AGY_EFFORTS`` first,
        so an unknown id fails here, before agy runs); without them agy runs its
        own default.

        Ready means agy's signed-in input box ("> Auto mode: ... (shift+tab to
        cycle)") is the bottom of the screen on ``AGY_READY_READS`` reads in a
        row, with no sign-in or trust screen under it. On 2026-12-06 Orca's own
        ``--agent antigravity`` start pasted the preamble while agy still showed
        "You are currently not signed in. Select login method: > 1. Google
        OAuth"; the paste's Enter hit that menu and the task never arrived.
        On a transient cold-start timeout where agy never showed its input box,
        no task was sent, and the dead PTY is confirmed stopped, retries once
        cleanly before raising."""
        from django_ergo.bots.agent_launches import AgyStartError
        from django_ergo.bots.agent_launches import record_agy_terminal_stopped

        flags = agy_launch_flags(model, effort)
        failure: dict = {}
        for attempt in range(AGY_COLD_START_MAX_ATTEMPTS):
            handle, failure = self._start_agy_terminal_once(
                worktree, title, model, effort, flags
            )
            if handle is not None:
                return handle
            can_retry = (
                attempt + 1 < AGY_COLD_START_MAX_ATTEMPTS
                and failure["seen"]
                and not failure["signed_out"]
                and failure["outcome"] in {"exited", "gone"}
            )
            if not can_retry:
                break
            record_agy_terminal_stopped(failure["handle"], failure["outcome"])
            log.warning(
                "agy cold-start timed out on %s (confirmed %s, no task sent); "
                "retrying once with a fresh PTY",
                failure["handle"],
                failure["outcome"],
            )
        if not failure["seen"]:
            # Orca never showed the screen: not evidence about agy's readiness.
            raise ValueError(failure["msg"])
        raise AgyStartError(
            failure["msg"], terminal=failure["handle"], outcome=failure["outcome"]
        )

    def confirm_agy_terminal_stopped(self, handle: str) -> str:
        """What Orca shows of an agy terminal after ``stop_agy_terminal``:
        "exited" or "gone" mean agy stopped; "live" and "unknown" do not."""
        state = "unknown"
        for _ in range(3):
            try:
                state, _preview = self.agent_terminal(
                    {"worker": {"agent_terminal_handle": handle}}
                )
                if state == "live":
                    read = self.cli_json(
                        ["terminal", "read", "--terminal", handle, "--limit", "40"]
                    )
                    screen = agy_screen((read.get("terminal") or {}).get("tail") or [])
                    if screen and SHELL_PROMPT.match(screen[-1].strip()):
                        state = "exited"  # the shell is left; agy is not
            except Exception as exc:  # noqa: BLE001 — unproven stays unproven
                log.info("agy terminal %s: state not read: %s", handle, exc)
                state = "unknown"
            if state in {"exited", "gone"}:
                break
            time.sleep(AGY_READY_POLL_SECONDS)
        return state

    def stop_agy_terminal(self, handle: str) -> None:
        """Quit agy in a terminal Ergo started: two interrupts end agy and its
        shell. Orca's worker-release keeps a terminal it didn't create, and
        ``terminal close`` can't close a background handle. Best effort."""
        for _ in range(2):
            try:
                self.cli_json(
                    [
                        "terminal",
                        "send",
                        "--terminal",
                        handle,
                        "--interrupt",
                        "--text",
                        "\x03",
                    ]
                )
            except Exception as exc:  # noqa: BLE001 — already gone is fine
                log.info("agy terminal %s: interrupt not sent: %s", handle, exc)
                return
            time.sleep(0.5)

    def seed_folder_trust(self, worktree: str, path: str, agent: str) -> None:
        """Seed ``agent``'s folder trust (Claude or agy) for a known Orca worktree."""
        shown = self.cli_json(["worktree", "show", "--worktree", worktree])
        info = shown.get("worktree") or shown
        repos = self.cli_json(["repo", "list"])
        known = {repo.get("id") for repo in repos.get("repos", [])}
        if (
            not info.get("repoId")
            or info["repoId"] not in known
            or info.get("path") != path
        ):
            msg = f"{agent} folder trust requires a known Orca worktree"
            raise ValueError(msg)
        script = Path(__file__).with_name("orca_trust.py").read_text(encoding="utf-8")
        mode = ["--agy"] if agent == "agy" else []
        argv = (
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                self.files_host,
                shlex.join(["python3", "-", *mode, path]),
            ]
            if self.files_host
            else ["python3", "-", *mode, path]
        )
        proc = subprocess.run(  # noqa: S603 — fixed script; path passed as data
            argv,
            input=script,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
            env=scrubbed_env(),
        )
        if proc.returncode:
            msg = f"Could not seed {agent} folder trust for known Orca worktree"
            raise ValueError(msg)

    def forget_mailbox(self, ctx: ToolContext) -> bool:
        """Drop the chat's saved mailbox and Run; returns whether there was one."""
        from django_ergo.conversation.models import ConversationSession

        meta = dict(ctx.session.metadata or {})
        orca = dict(meta.get("orca") or {})
        if orca.pop(self.environment or "local", None) is None:
            return False
        meta["orca"] = orca
        ConversationSession.objects.filter(pk=ctx.session.pk).update(metadata=meta)
        ctx.session.metadata = meta
        return True

    def start_worker(  # noqa: PLR0913
        self,
        ctx: ToolContext,
        spec: str,
        worktree: str,
        agent: str = "",
        title: str = "",
        model: str = "",
        effort: str = "",
        tier: str = "",
        authority_message_id: str = "",
        supersedes_worker_id: str = "",
        launch_key: str = "",
        selection_kind: str = "",
        selection_reason: str = "",
        reuse_worker_id: str = "",
    ) -> dict:
        """``orca_start_worker``: ``bots.agents.start`` on this plugin's manager."""
        from django_ergo.bots import agent_launches
        from django_ergo.bots import agents
        from django_ergo.bots.workers import describe

        with agent_launches.capture_launch_outcome() as outcome:
            worker = agents.start(
                ctx,
                AgentSpec(
                    spec,
                    worktree,
                    agent,
                    model,
                    effort,
                    title,
                    tier,
                    authority_message_id,
                    supersedes_worker_id,
                    launch_key,
                    selection_kind=selection_kind,
                    selection_reason=selection_reason,
                    reuse_worker_id=reuse_worker_id,
                ),
                self.manager.name,
            )
        handle = worker.args["handle"]
        idempotent_receipt = bool(outcome.get("idempotent_receipt", False))
        fresh_launch = bool(outcome.get("fresh_launch", False))
        out = {
            **describe(worker),
            "launch_key": handle.get("launch_key", ""),
            "idempotent_receipt": idempotent_receipt,
            "fresh_launch": fresh_launch,
            "orca": {
                key: handle[key] for key in ("run", "task", "dispatch", "worktree")
            },
        }
        if idempotent_receipt and not worker.active:
            out["already_settled"] = True
            out["existing_worker_status"] = worker.status
            out["note"] = (
                f"Idempotent receipt only: existing worker {worker.pk} is already "
                f"{worker.status}; no fresh launch or execution occurred."
            )
        elif idempotent_receipt and outcome.get("recovered"):
            out["recovered"] = True
            out["note"] = (
                f"Idempotent receipt: attached watcher {worker.pk} to existing "
                f"Orca dispatch {handle.get('dispatch', '')}; no fresh launch occurred."
            )
        return out

    def recover_launch(  # noqa: PLR0913
        self,
        ctx: ToolContext,
        launch_key: str,
        agent: str = "",
        model: str = "",
        effort: str = "",
        tier: str = "",
        reason: str = "",
    ) -> dict:
        """``orca_recover_launch``: recover a stalled pre-dispatch or watch-needed launch."""
        from django_ergo.bots import agent_launches
        from django_ergo.bots import agents
        from django_ergo.bots.agent_launches import ProviderFallback
        from django_ergo.bots.workers import describe

        fallback = (
            ProviderFallback(
                agent=agent,
                model=model,
                effort=effort,
                tier=tier,
                reason=reason,
                authorized_by=str(getattr(ctx.user, "pk", "") or ""),
            )
            if (agent or model or effort or tier)
            else None
        )
        with agent_launches.capture_launch_outcome() as outcome:
            worker = agents.recover_launch(
                ctx, launch_key, self.manager.name, fallback=fallback
            )
        handle = worker.args["handle"]
        recovered = bool(outcome.get("recovered", False))
        fresh_launch = bool(outcome.get("fresh_launch", False))
        idempotent_receipt = bool(outcome.get("idempotent_receipt", False))
        out = {
            **describe(worker),
            "launch_key": handle.get("launch_key", ""),
            "recovered": recovered,
            "fresh_launch": fresh_launch,
            "idempotent_receipt": idempotent_receipt,
            "orca": {
                key: handle[key] for key in ("run", "task", "dispatch", "worktree")
            },
        }
        if not recovered and not worker.active:
            out["already_settled"] = True
            out["existing_worker_status"] = worker.status
            out["note"] = (
                f"Idempotent receipt only: existing worker {worker.pk} is already "
                f"{worker.status}; no fresh launch or execution occurred. Verify "
                f"Orca dispatch {handle.get('dispatch', '')} and start a new "
                "launch_key if replacement work is needed."
            )
        elif not recovered:
            out["already_watching"] = True
            out["note"] = (
                f"Idempotent receipt: existing worker {worker.pk} is already "
                f"{worker.status}; no new launch occurred."
            )
        elif not fresh_launch:
            out["note"] = (
                f"Attached watcher {worker.pk} to existing Orca dispatch "
                f"{handle.get('dispatch', '')}; no fresh launch occurred."
            )
        receipt = (worker.state or {}).get("dispatch_receipt") or {}
        if receipt.get("provider_fallback"):
            out["provider_fallback"] = receipt["provider_fallback"]
        return out

    def _task_list_full(self, run_id: str, mailbox: str = "") -> dict:
        listing = ["orchestration", "task-list", "--run", run_id]
        if mailbox:
            listing.extend(["--from", mailbox])
        try:
            return self.cli_json([*listing, "--full"])
        except OrcaError as exc:
            if "Unknown flag --full" not in str(exc):
                raise
            return self.cli_json(listing)

    def verify_settlement_scope(self, intent) -> dict:
        """Verify ``intent.request['scope']`` is present and matches this plugin."""
        request = intent.request
        if not isinstance(request, dict):
            msg = "AgentLaunch request is malformed; settlement refused"
            raise TypeError(msg)
        scope = request.get("scope")
        if (
            not isinstance(scope, dict)
            or not scope
            or "environment" not in scope
            or "files_host" not in scope
        ):
            msg = "AgentLaunch scope is missing or empty; settlement refused"
            raise ValueError(msg)
        if (
            str(scope.get("environment") or "") != self.environment
            or str(scope.get("files_host") or "") != self.files_host
        ):
            msg = "Orca plugin scope does not match AgentLaunch scope"
            raise ValueError(msg)
        return scope

    @staticmethod
    def _validate_run_listing(
        response: object, *, command_name: str, list_key: str, run_id: str
    ) -> list[dict]:
        if not isinstance(response, dict) or not isinstance(
            response.get(list_key), list
        ):
            msg = (
                f"Orca {command_name} returned an incomplete response; "
                "settlement refused"
            )
            raise TypeError(msg)
        if response.get("truncated") or response.get("nextCursor"):
            msg = (
                f"Orca {command_name} response was truncated or paginated; "
                "settlement refused"
            )
            raise ValueError(msg)
        top_run = response.get("run_id") or response.get("runId")
        if top_run and top_run != run_id:
            msg = f"Orca {command_name} returned run {top_run!r}, expected {run_id!r}"
            raise ValueError(msg)
        return response[list_key]

    @staticmethod
    def _extract_retry_request_ids(*mappings: object) -> set[str]:
        keys = (
            "retryRequest",
            "retry_request",
            "retryRequestId",
            "retry_request_id",
            "requestId",
            "request_id",
            "workerStartRequestId",
            "worker_start_request_id",
        )
        found: set[str] = set()
        for mapping in mappings:
            if not isinstance(mapping, dict):
                continue
            for key in keys:
                val = mapping.get(key)
                if isinstance(val, str) and val:
                    found.add(val)
        return found

    @staticmethod
    def _spec_matches_criteria(spec_text: str, criteria: dict) -> bool:
        spec_hash = hashlib.sha256(spec_text.encode("utf-8")).hexdigest()
        req_brief = criteria["brief"]
        external_spec_hash = criteria["external_spec_hash"]
        return bool(
            (external_spec_hash and spec_hash == external_spec_hash)
            or (
                req_brief
                and (spec_text == req_brief or spec_text.startswith(req_brief))
            )
        )

    @classmethod
    def _ensure_no_matching_task(
        cls,
        row: dict,
        *,
        run_id: str,
        default_run: str | None,
        criteria: dict,
        claimed_tasks: set[str],
    ) -> None:
        from django_ergo.bots.agent_launches import same_worktree

        row_id = _first_key(row, ("id", "taskId", "task_id"))
        if not row_id:
            msg = "Orca task-list contained a task without an id"
            raise ValueError(msg)
        row_run = row.get("run_id") or row.get("runId") or default_run
        if row_run and row_run != run_id:
            msg = (
                f"Orca task-list returned task {row_id!r} for run {row_run!r}, "
                f"expected {run_id!r}"
            )
            raise ValueError(msg)
        row_spec = row.get("spec")
        if row.get("spec_truncated") or not isinstance(row_spec, str) or not row_spec:
            msg = (
                "Orca task-list returned incomplete or truncated spec for "
                f"task {row_id}"
            )
            raise ValueError(msg)
        row_request_ids = cls._extract_retry_request_ids(row)
        matched_req = row_request_ids & criteria["request_ids"]
        if matched_req:
            req_id = next(iter(sorted(matched_req)))
            msg = (
                f"Orca task {row_id!r} in run {run_id!r} matches launch "
                f"retry-request {req_id!r}"
            )
            raise ValueError(msg)
        spec_matches = cls._spec_matches_criteria(row_spec, criteria)
        title_matches = bool(
            criteria["title"]
            and row.get("title") == criteria["title"]
            and row_id not in claimed_tasks
        )
        row_wt = row.get("worktree") or row.get("worktreeId") or row.get("worktree_id")
        wt_matches = bool(
            row_wt
            and criteria["worktree"]
            and same_worktree(row_wt, criteria["worktree"])
            and row_id not in claimed_tasks
        )
        if spec_matches or title_matches or wt_matches:
            has_dispatch = bool(
                row.get("dispatch") or row.get("dispatchId") or row.get("dispatch_id")
            )
            suffix = " (has dispatch)" if has_dispatch else ""
            msg = f"Orca task {row_id!r} in run {run_id!r} matches this launch{suffix}"
            raise ValueError(msg)

    @classmethod
    def _ensure_no_matching_worker(
        cls,
        row: dict,
        *,
        run_id: str,
        default_run: str | None,
        criteria: dict,
        claimed: tuple[set[str], set[str]],
    ) -> None:
        from django_ergo.bots.agent_launches import same_worktree

        claimed_tasks, claimed_dispatches = claimed

        for nested_key in ("dispatch", "worker", "task"):
            nested_val = row.get(nested_key)
            if nested_val is not None and not isinstance(nested_val, dict):
                msg = (
                    f"Orca worker-list contained a malformed {nested_key} entry; "
                    "settlement refused"
                )
                raise TypeError(msg)
        dispatch_obj = row.get("dispatch") or {}
        worker_obj = row.get("worker") or {}
        task_obj = row.get("task") or {}

        row_run = (
            row.get("run_id")
            or row.get("runId")
            or dispatch_obj.get("run_id")
            or dispatch_obj.get("runId")
            or worker_obj.get("run_id")
            or worker_obj.get("runId")
            or task_obj.get("run_id")
            or task_obj.get("runId")
            or default_run
        )
        if row_run and row_run != run_id:
            msg = (
                f"Orca worker-list returned worker for run {row_run!r}, "
                f"expected {run_id!r}"
            )
            raise ValueError(msg)

        row_request_ids = cls._extract_retry_request_ids(
            row, dispatch_obj, worker_obj, task_obj
        )
        matched_req = row_request_ids & criteria["request_ids"]
        if matched_req:
            req_id = next(iter(sorted(matched_req)))
            msg = (
                f"Orca worker-list in run {run_id!r} matches launch "
                f"retry-request {req_id!r}"
            )
            raise ValueError(msg)

        row_dispatch = _first_key(row, ("dispatchId", "dispatch_id")) or _first_key(
            dispatch_obj, ("id", "dispatchId", "dispatch_id")
        )
        row_task = (
            _first_key(row, ("taskId", "task_id"))
            or _first_key(dispatch_obj, ("taskId", "task_id"))
            or _first_key(task_obj, ("id", "taskId", "task_id"))
        )
        is_claimed = bool(
            (row_dispatch and row_dispatch in claimed_dispatches)
            or (row_task and row_task in claimed_tasks)
        )
        if is_claimed:
            return

        row_spec = row.get("spec") or task_obj.get("spec")
        if row_spec is not None and not isinstance(row_spec, str):
            msg = "Orca worker-list contained a malformed spec; settlement refused"
            raise TypeError(msg)
        spec_matches = bool(row_spec and cls._spec_matches_criteria(row_spec, criteria))
        row_title = (
            row.get("title") or task_obj.get("title") or dispatch_obj.get("title")
        )
        title_matches = bool(criteria["title"] and row_title == criteria["title"])
        row_wt = (
            row.get("worktree")
            or row.get("worktreeId")
            or row.get("worktree_id")
            or worker_obj.get("worktree")
            or worker_obj.get("worktreeId")
            or worker_obj.get("worktree_id")
            or dispatch_obj.get("worktree")
            or dispatch_obj.get("worktreeId")
            or dispatch_obj.get("worktree_id")
        )
        wt_matches = bool(
            row_wt
            and criteria["worktree"]
            and same_worktree(row_wt, criteria["worktree"])
        )
        if spec_matches or title_matches or wt_matches:
            ident = row_dispatch or row_task or "unknown"
            msg = (
                f"Orca worker {ident!r} in run {run_id!r} matches this launch; "
                "settlement refused"
            )
            raise ValueError(msg)

    @staticmethod
    def _settlement_criteria(intent) -> dict:
        request = intent.request or {}
        req_spec = request.get("spec") or {}
        evidence = intent.evidence or {}
        handle = intent.handle or {}
        req_brief = str(req_spec.get("brief") or "")
        req_title = str(
            req_spec.get("title")
            or (req_brief.strip().splitlines()[0] if req_brief.strip() else "")
        )[:120]
        request_ids = {
            str(v)
            for v in (
                evidence.get("worker_start_request_id"),
                *(
                    entry.get("worker_start_request_id") or entry.get("request_id")
                    for entry in (evidence.get("terminated_attempts") or [])
                    if isinstance(entry, dict)
                ),
            )
            if v
        }
        return {
            "brief": req_brief,
            "title": req_title,
            "external_spec_hash": str(evidence.get("external_spec_hash") or ""),
            "worktree": str(
                handle.get("worktree") or evidence.get("workspace_identity") or ""
            ),
            "request_ids": request_ids,
        }

    def _settlement_run_context(self, intent) -> tuple[str, str]:
        session_meta = (intent.session.metadata or {}) if intent.session_id else {}
        if not isinstance(session_meta, dict):
            msg = "Session metadata is malformed; settlement refused"
            raise TypeError(msg)
        place = self.environment or "local"
        saved_orca = (session_meta.get("orca") or {}).get(place) or {}
        if not isinstance(saved_orca, dict):
            msg = "Session Orca metadata is malformed; settlement refused"
            raise TypeError(msg)
        run_id = str(saved_orca.get("run") or "")
        mailbox = str(saved_orca.get("mailbox") or "")
        if not run_id:
            msg = (
                f"Orca run is not recorded on session {intent.session_id} for "
                f"environment {place!r}; cannot verify task-list"
            )
            raise ValueError(msg)
        return run_id, mailbox

    def verify_no_task_for_launch(self, intent) -> dict:
        """Read-only Orca verification that no task or worker exists for ``intent``."""
        from django_ergo.conversation.models import AgentLaunch

        self.verify_settlement_scope(intent)
        run_id, mailbox = self._settlement_run_context(intent)
        try:
            tasks = self._task_list_full(run_id, mailbox)
        except Exception as exc:
            msg = f"Orca task-list query failed: {exc}"
            raise ValueError(msg) from exc
        task_rows = self._validate_run_listing(
            tasks, command_name="task-list", list_key="tasks", run_id=run_id
        )
        try:
            workers = self.cli_json(["orchestration", "worker-list", "--run", run_id])
        except Exception as exc:
            msg = f"Orca worker-list query failed: {exc}"
            raise ValueError(msg) from exc
        worker_rows = self._validate_run_listing(
            workers, command_name="worker-list", list_key="workers", run_id=run_id
        )

        criteria = self._settlement_criteria(intent)
        if task_rows and not any(
            criteria[k] for k in ("brief", "title", "external_spec_hash")
        ):
            msg = "AgentLaunch has no spec or title to distinguish existing Orca tasks"
            raise ValueError(msg)
        if worker_rows and not any(
            criteria[k]
            for k in ("request_ids", "worktree", "title", "brief", "external_spec_hash")
        ):
            msg = (
                "AgentLaunch has no retry-request or workspace criteria to "
                "distinguish existing Orca workers"
            )
            raise ValueError(msg)

        sibling_handles = list(
            AgentLaunch.objects.filter(
                session_id=intent.session_id, bot_name=intent.bot_name
            )
            .exclude(pk=intent.pk)
            .values_list("handle", flat=True)
        )
        claimed_tasks = {
            str(row_handle["task"])
            for row_handle in sibling_handles
            if isinstance(row_handle, dict) and row_handle.get("task")
        }
        claimed_dispatches = {
            str(row_handle["dispatch"])
            for row_handle in sibling_handles
            if isinstance(row_handle, dict) and row_handle.get("dispatch")
        }
        for row in task_rows:
            if not isinstance(row, dict):
                msg = "Orca task-list contained a malformed task entry"
                raise TypeError(msg)
            self._ensure_no_matching_task(
                row,
                run_id=run_id,
                default_run=tasks.get("run_id") or tasks.get("runId"),
                criteria=criteria,
                claimed_tasks=claimed_tasks,
            )
        for row in worker_rows:
            if not isinstance(row, dict):
                msg = "Orca worker-list contained a malformed worker entry"
                raise TypeError(msg)
            self._ensure_no_matching_worker(
                row,
                run_id=run_id,
                default_run=workers.get("run_id") or workers.get("runId"),
                criteria=criteria,
                claimed=(claimed_tasks, claimed_dispatches),
            )
        return {
            "verified": True,
            "run": run_id,
            "mailbox": mailbox,
            "tasks_checked": len(task_rows),
            "matched_tasks": 0,
            "workers_checked": len(worker_rows),
            "matched_workers": 0,
            "checked_request_ids": sorted(criteria["request_ids"]),
        }

    @staticmethod
    def _workspace_residue_spec(handle: dict | None) -> tuple[str, list[str], str]:
        from django_ergo.bots import worker_chat_access

        handle = handle or {}
        if not isinstance(handle, dict):
            msg = "AgentLaunch handle is malformed"
            raise TypeError(msg)
        raw_chat = handle.get("chat_tools")
        raw_checkin = handle.get("checkin_files")
        for field_name, raw_val in (
            ("chat_tools", raw_chat),
            ("checkin_files", raw_checkin),
        ):
            if raw_val is not None and not isinstance(raw_val, list | tuple):
                msg = f"AgentLaunch handle {field_name} is malformed"
                raise TypeError(msg)
        known_files = tuple(
            dict.fromkeys(
                (
                    *worker_chat_access.WORKSPACE_FILES,
                    getattr(
                        worker_chat_access,
                        "CHECKIN_SCRIPT_NAME",
                        "ergo-worker-checkin-hook.py",
                    ),
                    getattr(
                        worker_chat_access,
                        "CHECKIN_CONFIG_NAME",
                        "ergo-worker-checkin.json",
                    ),
                )
            )
        )
        tools = [
            str(f) for f in dict.fromkeys((*(raw_chat or ()), *(raw_checkin or ())))
        ]
        handle_files = [f for f in tools if f in known_files]
        marker_owners = {
            f.removeprefix(CHAT_TOOLS_OWNER_PREFIX)
            for f in tools
            if f.startswith(CHAT_TOOLS_OWNER_PREFIX)
        }
        if len(marker_owners) > 1:
            msg = "AgentLaunch handle has conflicting chat_tools owner entries"
            raise ValueError(msg)
        marker_owner = next(iter(marker_owners), "")
        explicit_owner = handle.get("workspace_owner")
        if explicit_owner is not None and not isinstance(explicit_owner, str):
            msg = "AgentLaunch handle workspace_owner is malformed"
            raise TypeError(msg)
        explicit_owner = explicit_owner or ""
        if explicit_owner and marker_owner and explicit_owner != marker_owner:
            msg = "AgentLaunch handle workspace_owner conflicts with chat_tools owner"
            raise ValueError(msg)
        return (
            str(handle.get("path") or ""),
            handle_files,
            explicit_owner or marker_owner,
        )

    def cleanup_no_effect_residue(self, handle: dict | None) -> dict:
        """Check workspace files on the worktree and remove only provably owned files."""
        from django_ergo.bots import worker_chat_access

        root, handle_files, owner = self._workspace_residue_spec(handle)
        if not root:
            if handle_files or owner:
                msg = "AgentLaunch handle records workspace residue without a path"
                raise ValueError(msg)
            return {
                "path": "",
                "path_exists": False,
                "owner_marker": None,
                "expected_owner": None,
                "found": [],
                "removed": [],
                "pruned": [],
                "marker_removed": False,
            }

        known_files = list(
            dict.fromkeys(
                (
                    *worker_chat_access.WORKSPACE_FILES,
                    getattr(
                        worker_chat_access,
                        "CHECKIN_SCRIPT_NAME",
                        "ergo-worker-checkin-hook.py",
                    ),
                    getattr(
                        worker_chat_access,
                        "CHECKIN_CONFIG_NAME",
                        "ergo-worker-checkin.json",
                    ),
                )
            )
        )
        owned_hook_names = sorted(
            getattr(
                worker_chat_access,
                "ERGO_AGY_HOOK_NAMES",
                frozenset(
                    {
                        worker_chat_access.AGY_HOOK_NAME,
                        "ergo-worker-checkin-approve",
                    }
                ),
            )
        )
        payload = {
            "root": root,
            "workspace_files": known_files,
            "handle_files": handle_files,
            "owner_file": CHAT_TOOLS_OWNER_FILE,
            "expected_owner": owner,
            "agy_hooks_file": worker_chat_access.AGY_HOOKS,
            "owned_hook_names": owned_hook_names,
        }
        helper = Path(__file__).with_name("orca_residue.py").read_text(encoding="utf-8")
        proc = self._on_files_host(
            f"python3 - {shlex.quote(json.dumps(payload))}",
            input=helper.encode("utf-8"),
        )
        if proc.returncode:
            error = proc.stderr.decode(errors="replace").strip()[:300]
            msg = f"Could not inspect worktree residue: {error}"
            raise ValueError(msg)
        try:
            data = json.loads(proc.stdout.decode("utf-8"))
        except ValueError as exc:
            msg = "Worktree residue inspection returned invalid JSON"
            raise ValueError(msg) from exc
        if not isinstance(data, dict):
            msg = "Worktree residue inspection returned an incomplete response"
            raise TypeError(msg)
        if data.get("refused"):
            raise ValueError(str(data["refused"]))
        data["expected_owner"] = owner or None
        return data

    def _verify_predispatch_worktree(
        self, orig_spec: AgentSpec, worktree: str, path: str, evidence: dict
    ) -> str:
        from django_ergo.bots.agent_launches import PredispatchBlockedError

        if evidence.get("worktree") and evidence["worktree"] != worktree:
            msg = "AgentLaunch worktree evidence does not match recorded handle"
            raise PredispatchBlockedError(msg)
        if self.scoped_repositories is not None:
            expected_repo = self.scoped_repositories.get(orig_spec.workspace)
            if not expected_repo or evidence.get("repo") != expected_repo:
                msg = "Scoped workspace or repository no longer matches original launch"
                raise PredispatchBlockedError(msg)
            target_selector = worktree
            label = "Scoped worktree"
        else:
            target_selector = orig_spec.workspace
            label = "Worktree"
        # Call worktree show directly for both path: and id: selectors so
        # transient CLI/timeout errors fail closed without bricking the row
        # to recovery_blocked, and id: selectors are still verified live.
        shown_wt = self.cli_json(["worktree", "show", "--worktree", target_selector])
        if not isinstance(shown_wt, dict):
            msg = "Orca worktree show returned an incomplete response; recovery refused"
            raise TypeError(msg)
        wt_id = _first_key(shown_wt, ("id", "worktreeId"))
        wt_path = _first_path(shown_wt)
        if not wt_id:
            msg = "Orca worktree show returned no worktree identity; recovery refused"
            raise ValueError(msg)
        resolved_selector = f"id:{wt_id}"
        if resolved_selector != worktree:
            msg = (
                f"{label} mismatch for launch recovery: expected {worktree!r}, "
                f"got {resolved_selector!r}"
            )
            raise PredispatchBlockedError(msg)
        if path and wt_path and wt_path != path:
            msg = f"{label} path mismatch: expected {path!r}, got {wt_path!r}"
            raise PredispatchBlockedError(msg)
        return path or wt_path or ""

    def _verify_predispatch_task(
        self,
        ctx: ToolContext,
        orig_spec: AgentSpec,
        verified: dict,
        expected_hash: str,
    ) -> None:
        from django_ergo.bots.agent_launches import PredispatchBlockedError

        task_id = verified["task"]
        run_id = verified["run"]
        mailbox = verified["mailbox"]
        tasks = self._task_list_full(run_id, mailbox)
        if not isinstance(tasks, dict) or not isinstance(tasks.get("tasks"), list):
            msg = "Orca task-list returned an incomplete response; recovery refused"
            raise TypeError(msg)
        stored = next(
            (
                row
                for row in tasks["tasks"]
                if isinstance(row, dict) and row.get("id") == task_id
            ),
            None,
        )
        if not stored:
            if tasks.get("nextCursor"):
                msg = f"Orca task-list truncated before locating {task_id}; recovery refused"
                raise ValueError(msg)
            msg = f"Task {task_id} was not found in Run {run_id}; pre-dispatch recovery refused"
            raise PredispatchBlockedError(msg)
        task_run = stored.get("run_id") or stored.get("runId") or tasks.get("runId")
        if task_run != run_id:
            msg = f"Task {task_id} belongs to Run {task_run!r}, not {run_id!r}"
            raise PredispatchBlockedError(msg)
        if (
            stored.get("status") != "ready"
            or stored.get("result") is not None
            or stored.get("completed_at") is not None
        ):
            msg = (
                f"Task {task_id} status is {stored.get('status')!r} (not 'ready') or "
                "already has execution results; pre-dispatch recovery refused"
            )
            raise PredispatchBlockedError(msg)
        stored_spec = stored.get("spec")
        if (
            stored.get("spec_truncated")
            or not isinstance(stored_spec, str)
            or not stored_spec
        ):
            msg = f"Orca task-list returned incomplete or truncated spec for {task_id}; recovery refused"
            raise ValueError(msg)
        actual_hash = hashlib.sha256(stored_spec.encode("utf-8")).hexdigest()
        expected_brief, _, _ = self.launch_context(ctx, orig_spec)
        if actual_hash != expected_hash:
            msg = f"Task {task_id} spec hash mismatch; pre-dispatch recovery refused"
            raise PredispatchBlockedError(msg)
        if (
            not stored_spec.startswith(expected_brief)
            or instruction_protocol.CHECKPOINT_GUIDANCE not in stored_spec
        ):
            msg = f"Task {task_id} spec does not match original launch request"
            raise PredispatchBlockedError(msg)

    def _verify_predispatch_workers(self, task_id: str, run_id: str) -> None:
        from django_ergo.bots.agent_launches import PredispatchBlockedError

        listed_workers = self.cli_json(
            ["orchestration", "worker-list", "--run", run_id]
        )
        if (
            not isinstance(listed_workers, dict)
            or not isinstance(listed_workers.get("workers"), list)
            or listed_workers.get("truncated")
            or listed_workers.get("nextCursor")
        ):
            msg = "Orca worker-list returned an incomplete response; recovery refused"
            raise ValueError(msg)
        for row in listed_workers["workers"]:
            row_task = (
                row.get("taskId")
                or row.get("task_id")
                or (row.get("dispatch") or {}).get("task_id")
            )
            if row_task == task_id:
                row_dispatch = (
                    row.get("dispatchId") or row.get("dispatch_id") or "unknown"
                )
                msg = (
                    f"Task {task_id} already appears in Orca worker-list "
                    f"({row_dispatch}); pre-dispatch recovery refused"
                )
                raise PredispatchBlockedError(msg)

    def verify_predispatch(
        self, ctx: ToolContext, orig_spec: AgentSpec, intent
    ) -> dict:
        """Authoritatively verify the exact Orca task is ready with no dispatch."""
        from django_ergo.bots.agent_launches import PredispatchBlockedError

        handle = intent.handle or {}
        evidence = intent.evidence or {}
        task_id = str(handle.get("task") or "")
        run_id = str(handle.get("run") or "")
        mailbox = str(handle.get("mailbox") or "")
        worktree = str(handle.get("worktree") or "")
        path = str(handle.get("path") or "")
        expected_hash = str(evidence.get("external_spec_hash") or "")
        if not (task_id and run_id and mailbox and worktree and expected_hash):
            msg = "Incomplete AgentLaunch journal identities; pre-dispatch recovery refused"
            raise PredispatchBlockedError(msg)

        path = self._verify_predispatch_worktree(orig_spec, worktree, path, evidence)
        shown_dispatch = self.cli_json(
            ["orchestration", "dispatch-show", "--task", task_id, "--from", mailbox]
        )
        if not isinstance(shown_dispatch, dict) or "dispatch" not in shown_dispatch:
            msg = "Orca dispatch-show returned an incomplete response; recovery refused"
            raise ValueError(msg)
        if shown_dispatch["dispatch"] is not None:
            existing = (
                _first_key(
                    shown_dispatch["dispatch"], ("id", "dispatchId", "dispatch_id")
                )
                or "unknown"
            )
            msg = f"Task {task_id} already has Orca dispatch {existing}; pre-dispatch recovery refused"
            raise PredispatchBlockedError(msg)

        verified = {
            "task": task_id,
            "run": run_id,
            "mailbox": mailbox,
            "worktree": worktree,
            "path": path,
        }
        self._verify_predispatch_task(ctx, orig_spec, verified, expected_hash)
        self._verify_predispatch_workers(task_id, run_id)
        return verified

    def _prepare_recovery_environment(
        self, ctx: ToolContext, effective_spec: AgentSpec, worktree: str, path: str
    ) -> tuple[list[str], list[str], str, list[str], str]:
        from django_ergo.bots.agent_launches import checkpoint

        if effective_spec.agent in {"claude", "antigravity"}:
            if not path:
                msg = f"{effective_spec.agent} folder trust requires a resolved worktree path"
                raise ValueError(msg)
            if effective_spec.agent == "claude":
                self.seed_claude_trust(worktree, path)
            else:
                self.seed_agy_trust(worktree, path)
        chat_tools = self.attach_worker_chat_tools(ctx, effective_spec.agent, path)
        owner = self._claim_workspace_owner(
            effective_spec.agent, path, chat_tools=chat_tools
        )
        checkin_files = self.attach_worker_checkin_hook(
            effective_spec.agent, path, chat_tools=chat_tools, owner=owner
        )
        prep_handle: dict = {"path": path}
        if chat_tools:
            prep_handle["chat_tools"] = list(chat_tools)
        if checkin_files:
            prep_handle["checkin_files"] = list(checkin_files)
        if owner:
            prep_handle["workspace_owner"] = owner
        if chat_tools or checkin_files:
            checkpoint("task_verification", handle=prep_handle)
        try:
            launch = self.launch_model_args(
                worktree,
                effective_spec.agent,
                effective_spec.model,
                effective_spec.effort,
            )
            agy_terminal = ""
            if effective_spec.agent == "antigravity":
                checkpoint("agy_starting")
                agy_terminal = self.start_agy_terminal(
                    worktree,
                    effective_spec.title,
                    effective_spec.model,
                    effective_spec.effort,
                )
        except Exception:
            self.detach_worker_chat_tools(prep_handle)
            raise
        return chat_tools, checkin_files, owner, launch, agy_terminal

    def recover_predispatch_agent(
        self,
        ctx: ToolContext,
        orig_spec: AgentSpec,
        effective_spec: AgentSpec,
        intent,
        *,
        on_verified=None,
    ) -> dict:
        """Verify existing ready task in Orca and dispatch it once with fencing."""
        from django_ergo.bots.agent_launches import assert_owned
        from django_ergo.bots.agent_launches import current_worker_start_request_id
        from django_ergo.bots.agent_launches import sync_selected_state

        verified = self.verify_predispatch(ctx, orig_spec, intent)
        # Re-check row ownership after external Orca reads and BEFORE recording
        # telemetry, mutating watch_state, or writing host/worktree files.
        assert_owned(forbid_dispatch=True)
        if on_verified is not None:
            on_verified()
        if self.scoped_repositories is not None:
            self.manager.routing_providers(ctx, effective_spec)
            if (
                effective_spec.agent not in self.manager.agents
                or not effective_spec.model
            ):
                msg = "Scoped launch recovery requires an allowed agent and admitted subscription model"
                raise ValueError(msg)
            if effective_spec.agent in {"claude", "codex"}:
                effective_spec.model = (
                    effective_spec.model.partition("/")[2] or effective_spec.model
                )
            sync_selected_state(
                effective_spec.agent, effective_spec.model, effective_spec.effort
            )

        task_id, run_id, mailbox = (
            verified["task"],
            verified["run"],
            verified["mailbox"],
        )
        worktree, worktree_path = verified["worktree"], verified["path"]
        from django_ergo.bots.agent_launches import require_admitted_route

        require_admitted_route(effective_spec)
        chat_tools, checkin_files, owner, launch, agy_terminal = (
            self._prepare_recovery_environment(
                ctx, effective_spec, worktree, worktree_path
            )
        )
        request_id = current_worker_start_request_id()
        args = [
            "orchestration",
            "worker-start",
            "--task",
            task_id,
            "--worktree",
            worktree,
            *(
                ["--terminal", agy_terminal]
                if agy_terminal
                else ["--agent", effective_spec.agent]
            ),
            "--run",
            run_id,
            "--from",
            mailbox,
            *(["--retry-request", request_id] if request_id else []),
            *launch,
        ]
        ws_handle = {
            "agent": effective_spec.agent,
            "selected_model": effective_spec.model
            if effective_spec.agent == "omp"
            else "",
            **({"chat_tools": list(chat_tools)} if chat_tools else {}),
            **({"checkin_files": list(checkin_files)} if checkin_files else {}),
            **({"workspace_owner": owner} if owner else {}),
            **({"agy_terminal": agy_terminal} if agy_terminal else {}),
        }
        launch_argv = None
        if effective_spec.agent == "antigravity":
            from django_ergo.plugins.agy_child_path import agy_child_argv

            launch_argv = agy_child_argv(
                agy_launch_flags(effective_spec.model, effective_spec.effort)
            )
        try:
            receipt = self._invoke_worker_start(
                args,
                agy_terminal=agy_terminal,
                ws_handle=ws_handle,
                request_id=request_id,
                launch_argv=launch_argv,
            )
            dispatch_id = self._require_dispatch_id(receipt)
            checkin_files = self.bind_worker_checkin_hook(
                effective_spec.agent,
                worktree_path,
                receipt=receipt,
                mailbox=mailbox,
                task_id=task_id,
                dispatch_id=dispatch_id,
                run_id=run_id,
                checkin_files=checkin_files,
                owner=owner,
            )
        except Exception:
            self.detach_worker_chat_tools(
                {
                    "path": worktree_path,
                    "chat_tools": chat_tools,
                    "checkin_files": checkin_files,
                    **({"workspace_owner": owner} if owner else {}),
                }
            )
            raise
        return {
            "dispatch": dispatch_id,
            "run": run_id,
            "mailbox": mailbox,
            "task": task_id,
            "worktree": worktree,
            "path": worktree_path,
            "selected_model": ws_handle["selected_model"],
            "agent": effective_spec.agent,
            "launched_at": time.time(),
            **({"chat_tools": chat_tools} if chat_tools else {}),
            **({"checkin_files": checkin_files} if checkin_files else {}),
            **({"workspace_owner": owner} if owner else {}),
            **(
                {"agy_terminal": receipt["ergoAgyTerminal"]}
                if receipt.get("ergoAgyTerminal")
                else {}
            ),
            **(
                {
                    "launch_receipt": agy_launch_receipt(
                        effective_spec.model, effective_spec.effort
                    )
                }
                if effective_spec.agent == "antigravity"
                else {}
            ),
        }

    def start_agent(self, ctx: ToolContext, spec: AgentSpec) -> dict:
        from django_ergo.bots.agent_launches import require_admitted_route

        # Size the complete authority context before creating even a worktree.
        # Every check up to require_admitted_route is free of side effects.
        brief, _, _ = self.launch_context(ctx, spec)
        if (
            len(
                (brief + "\n\n" + instruction_protocol.CHECKPOINT_GUIDANCE).encode(
                    "utf-8"
                )
            )
            > 64 * 1024
        ):
            msg = "Orca task spec exceeds the 65536-byte launch limit"
            raise ValueError(msg)
        if not spec.tier:
            from django_ergo.bots.routing import coding_login_error
            from django_ergo.bots.routing import coding_login_store

            provider = spec.model.partition("/")[0] if spec.agent == "omp" else ""
            store = coding_login_store(spec.agent, provider)
            if error := coding_login_error(store):
                msg = f"{store}: {error}"
                raise ValueError(msg)
        if self.scoped_repositories is not None:
            self.manager.routing_providers(ctx, spec)
            if spec.agent not in self.manager.agents or not spec.model:
                msg = "Scoped launch requires an allowed agent and admitted subscription model"
                raise ValueError(msg)
            require_admitted_route(spec)
            if spec.agent in {"claude", "codex"}:
                spec.model = spec.model.partition("/")[2] or spec.model
            from django_ergo.bots.agent_launches import sync_selected_state

            sync_selected_state(spec.agent, spec.model, spec.effort)
            import uuid

            from django_ergo.bots.agent_launches import checkpoint

            worktree_name = f"ergo-{uuid.uuid4().hex}"
            checkpoint(
                "worktree_create",
                worktree_name=worktree_name,
                repo=self.scoped_repositories[spec.workspace],
            )
            created = self.cli_json(
                [
                    "worktree",
                    "create",
                    "--repo",
                    self.scoped_repositories[spec.workspace],
                    "--name",
                    worktree_name,
                    "--base-branch",
                    "origin/main",
                    "--setup",
                    "skip",
                    "--no-parent",
                ]
            )
            path = _first_path(created)
            worktree_id = _first_key(created, ("worktreeId", "id"))
            if not path or not worktree_id:
                msg = "Scoped worktree creation returned no stable identity/path; no agent launched"
                raise ValueError(msg)
            selector = f"id:{worktree_id}"
            checkpoint("worktree_created", handle={"worktree": selector, "path": path})
            try:
                checked = self.scope_metadata(path)
                if not checked.get("clean") or checked.get("head") != checked.get(
                    "base"
                ):
                    msg = "Created worktree is not clean at origin/main"
                    raise ValueError(msg)  # noqa: TRY301 — attach retained checkout on any launch failure
                # Recursive call is deliberately avoided: arbitrary workspace selectors
                # never pass scoped admission, even through generic ergo_agent_start.
                return self._launch_agent(ctx, spec, selector, path)
            except Exception as exc:
                msg = f"Scoped launch failed; retained worktree {selector} ({path}) for review: {exc}"
                raise ValueError(msg) from exc
        require_admitted_route(spec)
        worktree, worktree_path = self.resolved_worktree(spec.workspace)
        return self._launch_agent(ctx, spec, worktree, worktree_path)

    def scope_metadata(self, root: str = "") -> dict:
        """Fixed read-only checks on the execution host; no caller command input."""
        script = Path(__file__).with_name("orca_scope.py").read_text(encoding="utf-8")
        argv = (
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                self.files_host,
                f"python3 - {shlex.quote(root)}",
            ]
            if self.files_host
            else ["python3", "-", root]
        )
        proc = subprocess.run(  # noqa: S603 — fixed read-only helper
            argv,
            input=script,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
            env=scrubbed_env(),
        )
        if proc.returncode:
            msg = "Scoped runner metadata/checkout check failed; no agent launched"
            raise ValueError(msg)
        return json.loads(proc.stdout)

    @staticmethod
    def launch_context(ctx, spec):
        """Render all authority context before sizing or creating a worktree."""
        from django_ergo.bots.agents import authority_reference
        from django_ergo.bots.agents import superseded_worker_reference

        authority = authority_reference(ctx, spec.authority_message_id)
        supersedes = superseded_worker_reference(ctx, spec.supersedes_worker_id)
        brief = spec.brief
        if authority:
            brief += (
                "\n\nAuthority reference (context only; does not grant authorization): "
                + json.dumps(authority)
            )
        if supersedes:
            brief += (
                "\n\nSupersedes worker reference (context only; does not stop the worker): "
                + supersedes
            )
        return brief, authority, supersedes

    def attach_worker_chat_tools(self, ctx, agent: str, path: str) -> list[str]:
        """Write this agent's MCP config before worker-start, when the flag is on.

        No-op while off, without a worktree path, without a starting bot or
        user, or without ``WORKER_CHAT_TOOLS_URL``. A failure here does not
        start the worker with a broader scope: nothing is written.
        """
        from django_ergo.bots.worker_chat_access import AGENTS
        from django_ergo.bots.worker_chat_access import ChatToolsError
        from django_ergo.bots.worker_chat_access import enabled
        from django_ergo.bots.worker_chat_access import install_workspace_mcp
        from django_ergo.bots.worker_chat_access import mint_token
        from django_ergo.bots.worker_chat_access import tools_url

        if not enabled() or not path:
            return []
        session = getattr(ctx, "session", None)
        user = getattr(session, "user", None)
        bot_name = str(getattr(getattr(ctx, "bot", None), "name", "") or "")
        url = tools_url()
        if user is None or not bot_name or not url:
            return []
        if agent not in AGENTS:
            return []
        owner = uuid.uuid4().hex
        claimed = False
        written_so_far: list[str] = []

        def tracked_push(root: str, folder: str, name: str, data: bytes) -> str:
            res = self.push(root, folder, name, data)
            rel = name if folder in ("", ".") else f"{folder}/{name}"
            written_so_far.append(rel)
            return res

        try:
            token = mint_token(user, owner, bot_name)
            # Claim first: from here on an earlier watcher leaves these names alone.
            self.claim_chat_tools(path, owner)
            claimed = True
            existing_hooks = (
                self._read_existing_agy_hooks(path)
                if agent in {"antigravity", "agy"}
                else None
            )
            written = install_workspace_mcp(
                path,
                agent,
                token,
                url,
                tracked_push,
                existing_hooks=existing_hooks,
            )
        except (ChatToolsError, OSError, ValueError, subprocess.SubprocessError) as exc:
            log.warning("worker chat tools were not attached: %s", exc)
            if claimed:
                self.detach_worker_chat_tools(
                    {
                        "path": path,
                        "chat_tools": written_so_far,
                        "workspace_owner": owner,
                    }
                )
            return []
        return [*written, CHAT_TOOLS_OWNER_PREFIX + owner] if written else []

    @staticmethod
    def _decode_output(data: bytes | str | None) -> str:
        if isinstance(data, bytes):
            return data.decode("utf-8", errors="replace")
        return str(data or "")

    def _on_files_host(self, script: str, **kwargs) -> subprocess.CompletedProcess:
        argv = (
            ["ssh", "-o", "BatchMode=yes", self.files_host, script]
            if self.files_host
            else ["sh", "-c", script]
        )
        return subprocess.run(  # noqa: S603 — fixed script; paths are shell-quoted
            argv,
            capture_output=True,
            timeout=self.timeout,
            check=False,
            env=scrubbed_env(),
            **kwargs,
        )

    def claim_chat_tools(self, root: str, owner: str) -> None:
        """Record which launch owns the chat-tools files under ``root``.

        Written under the same directory lock cleanup holds, so an earlier
        watcher either removes its files before this claim or sees it.
        """
        script = (
            f"set -e; r=$(realpath -e -- {shlex.quote(root)}); "
            f'f="$r"/{CHAT_TOOLS_OWNER_FILE}; test ! -L "$f"; '
            'if command -v flock >/dev/null 2>&1; then exec 9<"$r"; flock -w 30 9; fi; '
            'cat > "$f"'
        )
        proc = self._on_files_host(script, input=owner.encode())
        if proc.returncode:
            error = self._decode_output(proc.stderr).strip()[:300]
            msg = f"Couldn't claim the chat-tools files: {error}"
            raise ValueError(msg)

    @staticmethod
    def _require_dispatch_id(receipt: dict) -> str:
        dispatch_id = _first_key(receipt, ("dispatchId", "dispatch_id"))
        if not dispatch_id:
            msg = f"worker-start gave no dispatch id: {json.dumps(receipt)[:400]}"
            raise ValueError(msg)
        return dispatch_id

    @staticmethod
    def _extract_owner(*groups: list[str] | None) -> str:
        for group in groups:
            for item in group or []:
                text = str(item)
                if text.startswith(CHAT_TOOLS_OWNER_PREFIX):
                    return text.removeprefix(CHAT_TOOLS_OWNER_PREFIX)
        return ""

    def _claim_workspace_owner(
        self, agent: str, path: str, *, chat_tools: list[str] | None = None
    ) -> str:
        owner = self._extract_owner(chat_tools)
        if owner:
            return owner
        if agent not in {"antigravity", "agy"} or not path:
            return ""
        owner = uuid.uuid4().hex
        try:
            self.claim_chat_tools(path, owner)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log.warning("worker check-in workspace claim failed: %s", exc)
            return ""
        return owner

    def _read_existing_agy_hooks(self, root: str) -> str | None:
        from django_ergo.bots.worker_chat_access import AGY_HOOKS

        script = (
            f"r=$(realpath -e -- {shlex.quote(root)}) 2>/dev/null || exit 0; "
            f'f="$r"/{shlex.quote(AGY_HOOKS)}; '
            'if [ -L "$f" ]; then echo "symlink" >&2; exit 5; fi; '
            'if [ -f "$f" ]; then cat -- "$f"; fi'
        )
        proc = self._on_files_host(script)
        if proc.returncode:
            error = self._decode_output(proc.stderr).strip()[:300]
            msg = f"Couldn't read {AGY_HOOKS}: {error}"
            raise ValueError(msg)
        text = self._decode_output(proc.stdout)
        return text or None

    def clear_worker_checkin_binding(self, root: str, *, owner: str = "") -> None:
        """Remove stale ``ergo-worker-checkin.json`` under flock if owned."""
        from django_ergo.bots.worker_chat_access import CHECKIN_CONFIG_NAME

        check = (
            f'm="$r"/{CHAT_TOOLS_OWNER_FILE}; '
            f'test ! -L "$m" && test "$(cat -- "$m" 2>/dev/null)" = {shlex.quote(owner)} || exit 0; '
            if owner
            else ""
        )
        script = (
            f"set -e; r=$(realpath -e -- {shlex.quote(root)}) 2>/dev/null || exit 0; "
            'if command -v flock >/dev/null 2>&1; then exec 9<"$r"; flock -w 30 9; fi; '
            f"{check}"
            f'f="$r"/{shlex.quote(CHECKIN_CONFIG_NAME)}; '
            'if [ -L "$f" ]; then echo "symlink" >&2; exit 5; '
            'elif [ -f "$f" ]; then rm -f -- "$f"; fi'
        )
        proc = self._on_files_host(script)
        if proc.returncode:
            error = self._decode_output(proc.stderr).strip()[:300]
            msg = f"Couldn't clear {CHECKIN_CONFIG_NAME}: {error}"
            raise ValueError(msg)

    def _cleanup_partial_checkin_files(
        self, path: str, written: list[str], owner: str, *, own_claim: bool
    ) -> None:
        if not owner:
            return
        if own_claim:
            self.detach_worker_chat_tools(
                {
                    "path": path,
                    "checkin_files": written,
                    "workspace_owner": owner,
                }
            )
            return
        if not written:
            return
        # Only remove partial check-in files; leave chat_tools & owner intact.
        from django_ergo.bots.worker_chat_access import AGY_HOOKS
        from django_ergo.bots.worker_chat_access import CHECKIN_SCRIPT_NAME
        from django_ergo.bots.worker_chat_access import WORKSPACE_FILES
        from django_ergo.bots.worker_checkin_hook import HOOK_NAME

        lock_and_check = (
            f"r=$(realpath -e -- {shlex.quote(path)}) 2>/dev/null || exit 0; "
            "command -v flock >/dev/null 2>&1 || exit 0; "
            'exec 9<"$r"; flock -w 30 9 || exit 0; '
            f'm="$r"/{CHAT_TOOLS_OWNER_FILE}; '
            f'test ! -L "$m" && test "$(cat -- "$m" 2>/dev/null)" = {shlex.quote(owner)} || exit 0; '
        )
        for rel in written:
            if rel == CHECKIN_SCRIPT_NAME and rel in WORKSPACE_FILES:
                script = (
                    lock_and_check + f'f="$r"/{shlex.quote(rel)}; '
                    'if [ ! -L "$f" ] && [ -f "$f" ]; then rm -f -- "$f"; fi'
                )
                self._on_files_host(script)
            elif rel == AGY_HOOKS:
                prune_py = (
                    "import json, sys; from pathlib import Path; "
                    "p = Path(sys.argv[1]); "
                    "data = json.loads(p.read_text(encoding='utf-8')); "
                    "assert isinstance(data, dict); "
                    f"data.pop({HOOK_NAME!r}, None); "
                    "p.unlink() if not data else p.write_text(json.dumps(data, indent=2) + '\\n', encoding='utf-8')"
                )
                script = (
                    lock_and_check + f'f="$r"/{shlex.quote(AGY_HOOKS)}; '
                    f'if [ ! -L "$f" ] && [ -f "$f" ]; then python3 -c {shlex.quote(prune_py)} "$f" 2>/dev/null || true; fi'
                )
                self._on_files_host(script)

    def attach_worker_checkin_hook(
        self,
        agent: str,
        path: str,
        *,
        chat_tools: list[str] | None = None,
        owner: str | None = None,
    ) -> list[str]:
        """Write agy's self-check-in PreToolUse hook before agy starts."""
        from django_ergo.bots.worker_chat_access import AGY_HOOKS
        from django_ergo.bots.worker_chat_access import install_worker_checkin_hook

        if agent not in {"antigravity", "agy"} or not path or owner == "":
            return []
        own_claim = False
        effective_owner = owner or self._extract_owner(chat_tools)
        written_so_far: list[str] = []

        def tracked_push(root: str, folder: str, name: str, data: bytes) -> str:
            res = self.push(root, folder, name, data)
            rel = name if folder in ("", ".") else f"{folder}/{name}"
            written_so_far.append(rel)
            return res

        try:
            if not effective_owner:
                effective_owner = uuid.uuid4().hex
                self.claim_chat_tools(path, effective_owner)
                own_claim = True
            self.clear_worker_checkin_binding(path, owner=effective_owner)
            existing_hooks = self._read_existing_agy_hooks(path)
            return install_worker_checkin_hook(
                path,
                agent,
                tracked_push,
                include_chat_tools=AGY_HOOKS in (chat_tools or []),
                existing_hooks=existing_hooks,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log.warning("worker check-in hook was not attached: %s", exc)
            self._cleanup_partial_checkin_files(
                path, written_so_far, effective_owner, own_claim=own_claim
            )
            return []

    def bind_worker_checkin_hook(  # noqa: PLR0913
        self,
        agent: str,
        path: str,
        *,
        receipt: dict,
        mailbox: str,
        task_id: str,
        dispatch_id: str,
        run_id: str,
        checkin_files: list[str],
        owner: str = "",
    ) -> list[str]:
        """Write the launch-bound identities into ``ergo-worker-checkin.json``."""
        from django_ergo.bots.worker_chat_access import write_worker_checkin_binding
        from django_ergo.bots.worker_checkin_hook import binding_from_mapping

        if agent not in {"antigravity", "agy"} or not path or not checkin_files:
            return checkin_files
        worker_terminal = str(
            receipt.get("ergoAgyTerminal")
            or _first_key(receipt, ("terminalHandle", "assigneeHandle"))
            or ""
        )
        binding = {
            "worker_terminal": worker_terminal,
            "coordinator_terminal": str(mailbox or ""),
            "task_id": str(task_id or ""),
            "dispatch_id": str(dispatch_id or ""),
            "run_id": str(run_id or ""),
        }
        if binding_from_mapping(binding) is None:
            log.warning(
                "worker check-in binding was not written: incomplete or invalid binding"
            )
            with suppress(OSError, ValueError, subprocess.SubprocessError):
                self.clear_worker_checkin_binding(path, owner=owner)
            return checkin_files
        try:
            rel = write_worker_checkin_binding(path, binding, self.push)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log.warning("worker check-in binding was not written: %s", exc)
            with suppress(OSError, ValueError, subprocess.SubprocessError):
                self.clear_worker_checkin_binding(path, owner=owner)
            return checkin_files
        updated = list(checkin_files)
        if rel not in updated:
            updated.append(rel)
        return updated

    def detach_worker_chat_tools(self, handle: dict | None) -> None:
        """Remove the per-worker MCP/hook files attached for this worker.

        Only the known file names (``WORKSPACE_FILES``) under the handle's own
        worktree, never through a symlink; an emptied ``.codex``/``.agents``
        folder goes too. Best effort: the token also expires on its own.

        A later worker in the same worktree writes these same names (its fence
        can be released before this watcher ends), so they are removed only
        while the worktree's owner marker still names this launch. A handle
        from before the marker removes them only from an unclaimed worktree.
        Anything else, including no ``flock``, leaves them in place.
        """
        import posixpath

        from django_ergo.bots.worker_chat_access import AGY_HOOKS
        from django_ergo.bots.worker_chat_access import ERGO_AGY_HOOK_NAMES
        from django_ergo.bots.worker_chat_access import WORKSPACE_FILES

        handle = handle or {}
        root = str(handle.get("path") or "")
        raw_files = [
            *(handle.get("chat_tools") or []),
            *(handle.get("checkin_files") or []),
        ]
        tools = [str(f) for f in dict.fromkeys(raw_files)]
        files = [f for f in tools if f in WORKSPACE_FILES]
        owner = str(handle.get("workspace_owner") or "") or self._extract_owner(tools)
        if not root or (not files and not owner):
            return
        check = (
            f'test ! -L "$m" && test "$(cat -- "$m" 2>/dev/null)" = {shlex.quote(owner)}'
            if owner
            else 'test ! -e "$m" && test ! -L "$m"'
        )
        prune_py = (
            "import json, sys; from pathlib import Path; "
            "p = Path(sys.argv[1]); names = set(sys.argv[2:]); "
            "data = json.loads(p.read_text(encoding='utf-8')); "
            "assert isinstance(data, dict); "
            "[data.pop(k, None) for k in names]; "
            "p.unlink() if not data else p.write_text(json.dumps(data, indent=2) + '\\n', encoding='utf-8')"
        )
        hook_args = " ".join(shlex.quote(n) for n in sorted(ERGO_AGY_HOOK_NAMES))
        steps = []
        for rel in files:
            folder = posixpath.dirname(rel)
            if rel == AGY_HOOKS:
                steps.append(
                    f'f="$r"/{shlex.quote(rel)}; '
                    'if [ -L "$f" ]; then :; elif [ -f "$f" ]; then '
                    f'python3 -c {shlex.quote(prune_py)} "$f" {hook_args} 2>/dev/null || true; fi'
                )
            else:
                steps.append(
                    f'f="$r"/{shlex.quote(rel)}; '
                    'if [ -L "$f" ]; then :; elif [ -f "$f" ]; then rm -f -- "$f"; fi'
                )
            if folder:
                steps.append(f'rmdir -- "$r"/{shlex.quote(folder)} 2>/dev/null || true')
        if owner:
            steps.append('rm -f -- "$m"')
        script = (
            f"r=$(realpath -e -- {shlex.quote(root)}) || exit 0; "
            "command -v flock >/dev/null 2>&1 || exit 0; "
            'exec 9<"$r"; flock -w 30 9 || exit 0; '
            f'm="$r"/{CHAT_TOOLS_OWNER_FILE}; {check} || exit 0; ' + "; ".join(steps)
        )
        try:
            self._on_files_host(script)
        except Exception as exc:  # noqa: BLE001 — the worker is finished either way
            log.warning("worker chat tools were not removed: %s", exc)

    def _launch_agent(self, ctx, spec, worktree, worktree_path) -> dict:
        """Create the Orca task and worker for ``spec``; the manager's handle."""
        # Only the scoped admission path or the stock selector resolver calls this.
        brief, authority, supersedes = self.launch_context(ctx, spec)
        from django_ergo.bots.agent_launches import checkpoint

        checkpoint(
            "launch_prepared",
            handle={
                "worktree": worktree,
                "path": worktree_path or "",
                "selected_model": spec.model if spec.agent == "omp" else "",
                "agent": spec.agent,
                "launched_at": time.time(),
                **({"authority": authority} if authority else {}),
                **({"supersedes_worker_id": supersedes} if supersedes else {}),
            },
        )
        if spec.agent in {"claude", "antigravity"}:
            if not worktree_path:
                msg = f"{spec.agent} folder trust requires a resolved worktree path"
                raise ValueError(msg)
            if spec.agent == "claude":
                self.seed_claude_trust(worktree, worktree_path)
            else:
                self.seed_agy_trust(worktree, worktree_path)
        # The MCP and check-in hook files are in the worktree before agy starts.
        chat_tools = self.attach_worker_chat_tools(ctx, spec.agent, worktree_path or "")
        owner = self._claim_workspace_owner(
            spec.agent, worktree_path or "", chat_tools=chat_tools
        )
        if chat_tools:
            checkpoint(
                "launch_prepared",
                handle={
                    "chat_tools": list(chat_tools),
                    **({"workspace_owner": owner} if owner else {}),
                },
            )
            from django_ergo.bots.worker_chat_access import brief_note

            if note := brief_note(spec.agent):
                brief += "\n\n" + note
        checkin_files = self.attach_worker_checkin_hook(
            spec.agent, worktree_path or "", chat_tools=chat_tools, owner=owner
        )
        if checkin_files:
            checkpoint(
                "launch_prepared",
                handle={
                    "checkin_files": list(checkin_files),
                    **({"workspace_owner": owner} if owner else {}),
                },
            )
        try:
            args = (brief, worktree, spec.agent, spec.title, spec.model, spec.effort)
            task_id, run_id, mailbox, receipt = self.dispatch(ctx, *args)
            dispatch_id = self._require_dispatch_id(receipt)
            checkin_files = self.bind_worker_checkin_hook(
                spec.agent,
                worktree_path or "",
                receipt=receipt,
                mailbox=mailbox,
                task_id=task_id,
                dispatch_id=dispatch_id,
                run_id=run_id,
                checkin_files=checkin_files,
                owner=owner,
            )
        except Exception:
            self.detach_worker_chat_tools(
                {
                    "path": worktree_path or "",
                    "chat_tools": chat_tools,
                    "checkin_files": checkin_files,
                    **({"workspace_owner": owner} if owner else {}),
                }
            )
            raise
        return {
            "dispatch": dispatch_id,
            "run": run_id,
            "mailbox": mailbox,
            "task": task_id,
            "worktree": worktree,
            "path": worktree_path or "",
            "selected_model": spec.model if spec.agent == "omp" else "",
            "agent": spec.agent,
            "launched_at": time.time(),
            **({"chat_tools": chat_tools} if chat_tools else {}),
            **({"checkin_files": checkin_files} if checkin_files else {}),
            **({"workspace_owner": owner} if owner else {}),
            **(
                {"agy_terminal": receipt["ergoAgyTerminal"]}
                if receipt.get("ergoAgyTerminal")
                else {}
            ),
            **(
                {"launch_receipt": agy_launch_receipt(spec.model, spec.effort)}
                if spec.agent == "antigravity"
                else {}
            ),
        }

    def capture_native_history(
        self, ctx, agent: str, worktree: str, history=None
    ) -> None:
        """Ingest exact omp session bytes returned by the execution host."""
        if agent != "omp":
            return
        from django_ergo.conversation.agent_history import ingest_omp_content
        from django_ergo.conversation.agent_history import omp_session_rows

        if isinstance(history, list):
            for item in history:
                if not isinstance(item, dict):
                    continue
                try:
                    content = base64.b64decode(str(item.get("content") or ""))
                except ValueError:
                    continue
                ingest_omp_content(
                    content,
                    source_name=str(item.get("name") or "omp.jsonl"),
                    host_namespace=self.files_host or "local",
                )
            return
        if self.files_host:
            return
        root = Path.home() / ".omp" / "agent" / "sessions"
        for path in root.glob("**/*.jsonl"):
            header, _ = omp_session_rows(path.read_bytes())
            if header.get("cwd") == worktree:
                ingest_omp_content(path.read_bytes(), source_name=path.name)

    def run_scanner(self, args: list[str]) -> subprocess.CompletedProcess:
        """Run agent_usage_scan.py with ``args`` where the worktrees are (over ssh
        with ``files_host``)."""
        script = (
            Path(__file__).with_name("agent_usage_scan.py").read_text(encoding="utf-8")
        )
        argv = (
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                self.files_host,
                f"python3 - {shlex.join(args)}",
            ]
            if self.files_host
            else ["python3", "-", *args]
        )
        return subprocess.run(  # noqa: S603 — fixed interpreter and scanner source
            argv,
            input=script,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
            env=scrubbed_env(),
        )

    def resolve_project(self, worker) -> dict | None:
        """The repository an agent worker's worktree belongs to, looked up now; for
        workers that ran before projects were recorded. None when it can't be read."""
        handle = (worker.args or {}).get("handle") or {}
        state = worker.state or {}
        worktree = state.get("worktree") or handle.get("path")
        if not worktree:
            return None
        stamp = worker.created_at.isoformat()
        args = [str(state.get("agent") or "codex"), str(worktree), stamp, stamp]
        try:
            proc = self.run_scanner([*args, "--project-only"])
            data = json.loads(proc.stdout) if not proc.returncode else {}
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        found = data.get("project") if isinstance(data, dict) else None
        return found if isinstance(found, dict) else None

    @staticmethod
    def _derive_project_tag(ctx, project: dict) -> None:
        """Best-effort stamp of ``project:<name>`` (derived) without overriding user/agent."""
        session = getattr(ctx, "session", None)
        if session is None:
            return
        confidence = str(project.get("confidence") or "").strip().lower()
        remote = str(project.get("remote") or "").strip()
        if confidence == "unresolved" or not remote:
            return
        name = str(project.get("name") or "").strip()
        if not name:
            name = remote.rstrip("/").rsplit("/", 1)[-1]
        if not name:
            return
        try:
            from django_ergo.bots.tags import derive_project_tag
            from django_ergo.bots.tags import tag_hints_for

            derive_project_tag(
                session,
                name,
                hints=tag_hints_for(getattr(ctx, "bot", None)),
            )
        except Exception:  # noqa: BLE001 — tag derivation must never break usage/worker completion
            log.warning(
                "Couldn't derive project tag for worker %s",
                getattr(getattr(ctx, "worker", None), "pk", None),
                exc_info=True,
            )

    def scan_usage(self, ctx, *, settled: bool = False) -> None:
        """Best-effort usage scan; failure leaves the last stored snapshot intact."""
        handle = (ctx.worker.args or {}).get("handle") or {}
        worktree = ctx.state.get("worktree") or handle.get("path")
        if not (agent := ctx.state.get("agent")) or not worktree:
            return
        now = time.time()
        previous = float(ctx.state.get("usage_scanned_at") or 0)
        if not settled and now - previous < self.usage_minutes * 60:
            return
        from django.utils import timezone

        since = ctx.worker.created_at - timedelta(minutes=1)
        until = ctx.worker.completed_at or timezone.now()
        args = [
            str(agent),
            str(worktree),
            since.isoformat(),
            until.isoformat(),
            "--history",
            "--project",
        ]
        try:
            proc = self.run_scanner(args)
            if proc.returncode:
                log.warning(
                    "Couldn't scan %s usage for worker %s: %s",
                    agent,
                    ctx.worker.pk,
                    (proc.stderr or proc.stdout).strip()[:300],
                )
                return
            data = json.loads(proc.stdout)
            if isinstance(data, dict) and isinstance(data.get("project"), dict):
                ctx.state["project"] = data["project"]
                self._derive_project_tag(ctx, data["project"])
            models = data.get("models") if isinstance(data, dict) else None
            if not isinstance(models, dict):
                log.warning(
                    "Usage scanner returned no models for worker %s", ctx.worker.pk
                )
                return

            def parse_at(value):
                return (
                    datetime.fromisoformat(value.replace("Z", "+00:00"))
                    if isinstance(value, str)
                    else None
                )

            record_agent_usage(
                ctx.worker,
                session=ctx.session,
                source="orca",
                agent=agent,
                models={
                    model: {
                        **usage,
                        "first_at": parse_at(usage.get("first_at")),
                        "last_at": parse_at(usage.get("last_at")),
                    }
                    for model, usage in models.items()
                    if isinstance(model, str) and isinstance(usage, dict)
                },
                replace=True,
            )
            ctx.state["usage_scanned_at"] = now
            self.capture_native_history(ctx, agent, str(worktree), data.get("history"))
        except Exception:  # noqa: BLE001 — agent session files are best effort
            log.warning(
                "Couldn't scan %s usage for worker %s",
                agent,
                ctx.worker.pk,
                exc_info=True,
            )

    def watch(self, ctx, dispatch: str, run: str):
        """Worker function ``orca:watch``, for workers started before ``agent:orca``."""
        from django_ergo.bots.agents import watch

        task = ctx.state.get("task", "")
        return watch(
            ctx, self.manager, {"dispatch": dispatch, "run": run, "task": task}
        )

    def verify_omp_model(self, ctx, handle: dict, shown: dict) -> None:
        """Stop an omp dispatch unless omp's own session log shows the selected
        ``provider/model``, and as soon as anything shows another one.

        omp's header names only a display name ("Claude Sonnet 5.5"), which a
        dozen providers in its catalog share, so the header can't prove the
        provider. The session log records ``provider/model`` for each model
        change and each answer; that is the proof. The terminal only fails fast:
        a quarantined provider or another model id named on screen."""
        selected = handle["selected_model"].lower().split(":", 1)[0]
        try:
            used = self.omp_session_models(handle)
        except (ValueError, subprocess.SubprocessError):
            used = {"models": [], "fallback": False}  # unverified, not proof
        models = [str(m).lower() for m in used.get("models") or []]
        if models:
            ctx.state.pop("omp_unverified_checks", None)
            wrong = [m for m in models if m != selected]
            if wrong or used.get("fallback"):
                observed = ", ".join(wrong) or f"a fallback for {selected}"
                _stop_omp(self, ctx, handle, observed, selected, "omp session log")
            _set_launch_model(ctx, models[-1], "omp session log")
            return
        terminal = (shown.get("worker") or {}).get("agent_terminal_handle")
        lines = []
        if terminal:
            read = self.cli_json(
                ["terminal", "read", "--terminal", terminal, "--limit", "100"]
            )
            lines = (read.get("terminal") or {}).get("tail") or []
        mentioned, header = _omp_terminal_model(lines)
        if mentioned and mentioned != selected:
            _stop_omp(self, ctx, handle, mentioned, selected, "omp terminal status")
        launched = handle.get("launched_at")
        if launched:
            waited = time.time() - launched >= OMP_MODEL_PROOF_SECONDS
        elif header:  # workers launched before session-log proof keep header checks
            return
        else:
            checks = ctx.state.get("omp_unverified_checks", 0) + 1
            ctx.state["omp_unverified_checks"] = checks
            waited = checks >= OMP_MODEL_CHECK_LIMIT
        if waited:
            self.end_worker(handle["dispatch"], "running", handle)
            msg = "Omp did not record its provider/model in its session log; worker stopped"
            raise RuntimeError(msg)

    def omp_session_models(self, handle: dict) -> dict:
        """omp's session log for the worker's worktree since launch: the distinct
        ``provider/model`` ids it used (read on the execution host, ids only)."""
        path = handle.get("path") or ""
        launched = handle.get("launched_at")
        if not path or not launched:  # no launch time: older runs would count
            return {"models": [], "fallback": False}
        since = str(float(launched) - OMP_SESSION_CLOCK_SLACK)
        script = (
            Path(__file__).with_name("orca_omp_session.py").read_text(encoding="utf-8")
        )
        argv = (
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                self.files_host,
                f"python3 - {shlex.quote(path)} {since}",
            ]
            if self.files_host
            else ["python3", "-", path, since]
        )
        proc = subprocess.run(  # noqa: S603 — fixed read-only helper; path as data
            argv,
            input=script,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
            env=scrubbed_env(),
        )
        if proc.returncode:
            msg = "Could not read omp's session log"
            raise ValueError(msg)
        return json.loads(proc.stdout)

    @staticmethod
    def _scope_blocked_report(report, dispatch, status):
        # Worker assertion only, never an authorization decision or inference.
        try:
            payload = json.loads((report or {}).get("payload") or "{}")
        except (TypeError, ValueError):
            return {}
        if (
            isinstance(payload, dict)
            and dispatch in (payload.get("dispatchId"), payload.get("dispatch_id"))
            and payload.get("outcome") == "failed"
            and ((report or {}).get("subject") or "").startswith("[scope_blocked] ")
            and (status == "failed" or status not in SETTLED)
        ):
            return {"disposition": "scope_blocked"}
        return {}

    @staticmethod
    def _work_disposition(report, dispatch):
        """Accept only an explicit, dispatch-scoped work result, never prose."""
        try:
            payload = json.loads((report or {}).get("payload") or "{}")
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict) or dispatch not in (
            payload.get("dispatchId"),
            payload.get("dispatch_id"),
        ):
            return None
        value = payload.get("work_disposition")
        return value if value in ("completed", "partial", "blocked", "failed") else None

    @staticmethod
    def _instruction_alerts(ctx, shown: dict, *, finished: bool = False) -> list[dict]:
        worker = getattr(ctx, "worker", None)
        unread = (
            instruction_protocol.unread_alerts(
                worker.pk, state=ctx.state, shown=shown, finished=finished
            )
            if worker is not None
            else []
        )
        activity = ctx.state.get("activity")
        if isinstance(activity, dict):
            if unread:
                activity["unread_instructions"] = unread
            else:
                activity.pop("unread_instructions", None)
        return unread

    def _settled_check(self, ctx, handle: dict, shown: dict, report, questions: list):
        from django_ergo.bots.workers import close_agent_mail

        dispatch = handle["dispatch"]
        status = str((shown.get("dispatch") or {}).get("status") or "")
        worker_state = str((shown.get("worker") or {}).get("state") or "")
        end_status = "abandoned" if worker_state == "abandoned" else status
        # Close the durable queue before releasing the remote terminal. An
        # instruction arriving during this final check is unsent, not a
        # reason to reopen the watcher and mail an already-settled worker.
        close_agent_mail(ctx.worker.pk, "Orca worker settled before delivery")
        self.end_worker(dispatch, end_status, handle)
        unread = self._instruction_alerts(ctx, shown, finished=True)
        progress = instruction_protocol.progress_note(unread, prefix="")
        body = (report or {}).get("body") or ""
        if status in ("failed", "abandoned", "cancelled") and not body:
            failure = (shown.get("dispatch") or {}).get("last_failure") or "no report"
            suffix = instruction_protocol.progress_note(unread)
            label = "failed" if status == "failed" else f"settled as {status}"
            return AgentCheck(
                "failed",
                progress=progress,
                questions=questions,
                error=f"The Orca worker {label}: {failure}{suffix}",
            )
        result = {
            "status": status or "completed",
            # Keep the structured assertion ahead of potentially long prose:
            # the coordinator's worker event has a bounded text preview.
            "work_disposition": self._work_disposition(report, dispatch),
            **({"unread_instructions": unread} if unread else {}),
            "subject": (report or {}).get("subject") or "",
            "report": body,
            "dispatch": dispatch,
        }
        result.update(self._scope_blocked_report(report, dispatch, status))
        return AgentCheck("done", progress=progress, questions=questions, report=result)

    @staticmethod
    def _running_progress(
        ctx, state: str, status: str, liveness: str, unread: list[dict]
    ) -> str:
        progress = state or status or "starting"
        progress += screen_note(ctx.state.get("screen"))
        if liveness:
            progress += f" · {liveness}"
        progress += instruction_protocol.progress_note(unread)
        if ctx.state.get("terminal_gone_since"):
            progress += (
                f" · agent terminal {ctx.state.get('terminal')}; "
                "failing it if it stays that way"
            )
        return progress

    def check(self, ctx, handle: dict) -> AgentCheck:
        """One look at an Orca worker: its status, new messages, latest output and
        usage. Fails it when its agent terminal is gone (``fail_if_terminal_gone``)."""
        dispatch, run = handle["dispatch"], handle["run"]
        shown = self.worker_show_full(dispatch)
        if handle.get("selected_model") and handle.get("agent", "omp") == "omp":
            self.verify_omp_model(ctx, handle, shown)
        status = str((shown.get("dispatch") or {}).get("status") or "")
        worker_info = shown.get("worker") or {}
        state = str(worker_info.get("state") or "")
        liveness = str((shown.get("observation") or {}).get("status") or "")
        report = None
        questions = []
        messages = self.run_messages(run, dispatch, handle.get("task", ""))
        instruction_protocol.reconcile(ctx, handle, shown, messages)
        for message in messages:
            kind = message.get("type")
            if kind == "worker_done" and report is None:
                report = message
            elif kind in ("question", "escalation"):
                questions.append(
                    AgentQuestion(
                        id=message["id"],
                        body=message.get("body") or "",
                        subject=message.get("subject") or "",
                        kind=kind,
                    )
                )
        self.record_activity(ctx, dispatch, shown)
        self.scan_usage(ctx, settled=report is not None or status in SETTLED)
        if report is not None or status in SETTLED:
            return self._settled_check(ctx, handle, shown, report, questions)
        in_stop_unknown = (
            state in ("stop_unknown", "stop_outcome_unknown")
            or worker_info.get("stage") == "stop_outcome_unknown"
        )
        if not ctx.stopping and in_stop_unknown:
            if settled_unknown := self._check_stop_unknown(
                ctx, handle, shown, questions, full=True
            ):
                return settled_unknown
        if not ctx.stopping:
            self.fail_if_agent_blocked(handle, shown, status)
            questions.extend(self.watch_screen(ctx, handle, shown))
            self.fail_if_terminal_gone(ctx, shown)
            if not in_stop_unknown:
                self.submit_brief_once(ctx, shown, status)
        ctx.state["worker_observation"] = {
            "observation": liveness,
            "worker_state": state,
        }
        unread = self._instruction_alerts(ctx, shown)
        progress = self._running_progress(ctx, state, status, liveness, unread)
        return AgentCheck("running", progress=progress, questions=questions)

    def _check_stop_unknown(
        self,
        ctx,
        handle: dict,
        shown: dict,
        questions: list[AgentQuestion],
        *,
        full: bool = False,
    ) -> AgentCheck | None:
        dispatch = handle["dispatch"]
        worker_info = shown.get("worker") or {}
        state_label = str(
            worker_info.get("state") or worker_info.get("stage") or "stop_unknown"
        )
        reconcile = self.reconcile_exited_stop_unknown(
            dispatch, handle=handle, shown=shown, full=full
        )
        if reconcile.get("reconciled"):
            outcome = reconcile["outcome"]
            ctx.state["reconciled_stop_unknown"] = {
                "dispatch": dispatch,
                "abandon": reconcile.get("abandon") or {},
                "retained_external_resource": outcome["retained_external_resource"],
                "descendant_warning": outcome["descendant_warning"],
            }
            suffix = (
                " Retained external resource / possible shell descendants must be verified before starting a replacement."
                if (
                    outcome["retained_external_resource"]
                    or outcome["descendant_warning"]
                )
                else ""
            )
            return AgentCheck(
                "failed",
                progress="stop_unknown reconciled via worker-abandon",
                questions=questions,
                error=(
                    f"Orca worker stuck in stop_unknown was conclusively exited and reconciled via worker-abandon "
                    f"(dispatch={dispatch}).{suffix}"
                ),
            )
        if reconcile.get("reason") and not reconcile["outcome"]["is_live"]:
            questions.append(
                AgentQuestion(
                    id=f"stop-unknown:{dispatch}",
                    subject=f"Orca dispatch {dispatch} is stop_unknown",
                    body=(
                        f"Orca dispatch {dispatch} is in {state_label} "
                        f"and was NOT auto-abandoned: {reconcile['reason']}. "
                        "Verify worker/terminal state before reconciling or replacing."
                    ),
                    kind="escalation",
                    reply_supported=False,
                    action=(
                        "Inspect with worker-show / terminal show, and reconcile only once exit is confirmed."
                    ),
                )
            )
        return None

    @staticmethod
    def _exit_incompleteness_reason(  # noqa: PLR0913
        *,
        primary_state: str,
        obs_status: str,
        is_stop_unknown: bool,
        last_error: str,
        worker_state: str,
        worker_stage: str,
    ) -> str:
        if primary_state == "gone":
            return (
                "missing terminal alone is not proof of exit "
                f"(observation={obs_status or 'unknown'})"
            )
        if obs_status != "exited":
            return f"observation status is {obs_status or 'unknown'!r}, not 'exited'"
        if primary_state != "exited":
            return f"primary terminal state is {primary_state!r}, not 'exited'"
        if not is_stop_unknown and last_error != "tab_not_found":
            return f"worker state={worker_state!r} stage={worker_stage!r} is not stop_unknown"
        return ""

    @classmethod
    def _ambiguity_reasons(  # noqa: PLR0913
        cls,
        *,
        identity_err: str,
        is_live: bool,
        conclusive: bool,
        obs_status: str,
        terminals: list[str],
        primary_state: str,
        is_stop_unknown: bool,
        last_error: str,
        worker_state: str,
        worker_stage: str,
        tr: dict | None,
        retained_external: bool,
        rr: list,
        descendant_warning: bool,
    ) -> list[str]:
        reasons = []
        if identity_err:
            reasons.append(identity_err)
        if is_live:
            reasons.append(
                f"worker still appears live (observation={obs_status or 'unknown'}, terminals={terminals})"
            )
        elif not conclusive:
            if detail := cls._exit_incompleteness_reason(
                primary_state=primary_state,
                obs_status=obs_status,
                is_stop_unknown=is_stop_unknown,
                last_error=last_error,
                worker_state=worker_state,
                worker_stage=worker_stage,
            ):
                reasons.append(detail)
        if retained_external and tr is not None:
            reasons.append(
                f"external resource {tr.get('id') or 'retained'} ({tr.get('releaseState') or 'retained'})"
            )
        if rr:
            reasons.append(f"{len(rr)} residualResources")
        if descendant_warning:
            reasons.append("terminal preview warns of SIGHUPed/running shell jobs")
        return reasons

    def inspect_dispatch_outcome(
        self,
        dispatch: str,
        handle: dict | None = None,
        *,
        shown: dict | None = None,
        full: bool = False,
    ) -> dict:
        """Inspect Orca dispatch, worker observation, terminals, and retained resources."""
        from django_ergo.bots.agent_launches import _release_identity_error
        from django_ergo.bots.agent_launches import has_descendant_warning

        handle = handle or {}
        if shown is None or not full:
            shown = self.worker_show_full(dispatch)
        shown_dispatch = shown.get("dispatch") or {}
        shown_worker = shown.get("worker") or {}
        liveness = (shown.get("projection") or {}).get("liveness") or {}
        raw_obs = shown.get("observation")
        obs = raw_obs if isinstance(raw_obs, dict) else {}
        dispatch_status = str(shown_dispatch.get("status") or "")
        worker_state = str(shown_worker.get("state") or "")
        worker_stage = str(shown_worker.get("stage") or "")
        last_error = str(
            shown_worker.get("last_error") or shown_worker.get("lastError") or ""
        )
        obs_status = str(obs.get("status") or "").lower()
        liveness_verdict = str(liveness.get("verdict") or "").lower()
        identity_err = _release_identity_error(handle, shown, dispatch)
        primary_state, primary_preview = self.agent_terminal(shown)
        terminals = [primary_state]
        previews = [
            primary_preview,
            str((shown.get("terminal") or {}).get("preview") or ""),
            str(obs.get("preview") or ""),
        ]
        if handle.get("agy_terminal"):
            agy_state, agy_preview = self.agent_terminal(
                {"worker": {"agent_terminal_handle": handle["agy_terminal"]}}
            )
            terminals.append(agy_state)
            previews.append(agy_preview)
        preview = next((p for p in previews if p and p.strip()), "")
        descendant_warning = any(has_descendant_warning(p) for p in previews)
        tr = (
            shown.get("terminalResource")
            if isinstance(shown.get("terminalResource"), dict)
            else None
        )
        rr = (
            shown.get("residualResources")
            if isinstance(shown.get("residualResources"), list)
            else []
        )
        retained_external = bool(tr and str(tr.get("releaseState") or "") != "released")
        is_live = (
            liveness_verdict == "live"
            or obs_status in {"alive", "running", "live"}
            or any(t == "live" for t in terminals)
        )
        is_stop_unknown = (
            worker_state in {"stop_unknown", "stop_outcome_unknown"}
            or worker_stage == "stop_outcome_unknown"
        )
        conclusive = bool(
            not identity_err
            and not is_live
            and dispatch_status not in SETTLED
            and (is_stop_unknown or last_error == "tab_not_found")
            and obs_status == "exited"
            and primary_state == "exited"
            and all(t in {"exited", "gone"} for t in terminals)
        )
        reasons = self._ambiguity_reasons(
            identity_err=identity_err,
            is_live=is_live,
            conclusive=conclusive,
            obs_status=obs_status,
            terminals=terminals,
            primary_state=primary_state,
            is_stop_unknown=is_stop_unknown,
            last_error=last_error,
            worker_state=worker_state,
            worker_stage=worker_stage,
            tr=tr,
            retained_external=retained_external,
            rr=rr,
            descendant_warning=descendant_warning,
        )
        return {
            "dispatch": dispatch,
            "dispatch_status": dispatch_status,
            "worker_state": worker_state,
            "worker_stage": worker_stage,
            "last_error": last_error,
            "observation_status": obs_status,
            "liveness_verdict": liveness_verdict,
            "identity_mismatch": bool(identity_err),
            "identity_reason": identity_err,
            "terminals": terminals,
            "primary_terminal": primary_state,
            "preview": preview,
            "descendant_warning": descendant_warning,
            "terminal_resource": tr,
            "retained_external_resource": retained_external,
            "residual_resources": rr,
            "is_live": is_live,
            "is_stop_unknown": is_stop_unknown,
            "conclusively_exited_for_abandon": conclusive,
            "ambiguity_reason": "; ".join(reasons),
        }

    def reconcile_exited_stop_unknown(
        self,
        dispatch: str,
        handle: dict | None = None,
        *,
        shown: dict | None = None,
        full: bool = False,
        retry_request: str = "",
    ) -> dict:
        """Reconcile a conclusively exited ``stop_unknown`` dispatch via ``worker-abandon``.

        Never abandons on missing terminal alone, uncertain observation, live state,
        or identity mismatch.
        """
        try:
            outcome = self.inspect_dispatch_outcome(
                dispatch, handle=handle, shown=shown, full=full
            )
        except Exception as exc:  # noqa: BLE001 — unreadable state stays fenced
            return {
                "reconciled": False,
                "already_settled": False,
                "reason": f"could not inspect dispatch {dispatch}: {exc}",
            }
        if outcome["dispatch_status"] in SETTLED and not outcome["identity_mismatch"]:
            return {
                "reconciled": False,
                "already_settled": True,
                "outcome": outcome,
                "reason": outcome["ambiguity_reason"],
            }
        if not outcome["conclusively_exited_for_abandon"]:
            return {
                "reconciled": False,
                "already_settled": False,
                "outcome": outcome,
                "reason": outcome["ambiguity_reason"]
                or "dispatch is not conclusively exited",
            }
        req_id = (
            retry_request
            or f"ergo-abandon-{hashlib.sha256(dispatch.encode()).hexdigest()[:16]}"
        )
        try:
            abandon = self.cli_json(
                [
                    "orchestration",
                    "worker-abandon",
                    "--dispatch",
                    dispatch,
                    "--retry-request",
                    req_id,
                ]
            )
        except Exception as exc:  # noqa: BLE001 — failed abandon keeps fence
            return {
                "reconciled": False,
                "already_settled": False,
                "outcome": outcome,
                "reason": f"worker-abandon failed: {exc}",
            }
        return {
            "reconciled": True,
            "already_settled": False,
            "abandon": abandon,
            "outcome": outcome,
        }

    def _end_worker_stop_unknown_note(self, dispatch: str, handle: dict | None) -> str:
        reconcile = self.reconcile_exited_stop_unknown(dispatch, handle=handle)
        if reconcile.get("reconciled"):
            return (
                "Orca stop_unknown dispatch reconciled via worker-abandon "
                "(dispatch failed/abandoned; external terminal resources may "
                "be retained — verify no surviving processes before replacement)."
            )
        if reconcile.get("already_settled"):
            outcome = reconcile.get("outcome") or {}
            if outcome.get("worker_state") == "abandoned":
                return (
                    "Orca dispatch is already settled (abandoned; external "
                    "terminal resources may be retained — verify no surviving "
                    "processes before starting a replacement)."
                )
            detail = f": {reconcile['reason']}" if reconcile.get("reason") else ""
            return f"Orca dispatch was already settled{detail}."
        if reconcile.get("reason"):
            return (
                f"Couldn't close its terminal (stop_unknown not abandoned): "
                f"{reconcile['reason']}"
            )
        return ""

    def end_worker(self, dispatch: str, status: str, handle: dict | None = None) -> str:
        """Close a finished worker's agent terminal, or each one stays open (an
        idle agent CLI holding its memory) until someone closes it by hand.
        ``worker-release`` once Orca has settled the dispatch (it archives the
        output first, so worker-read still works), else ``worker-stop``. When
        ``worker-stop`` fails because Orca is in ``stop_unknown``, reconciles
        conclusively exited dispatches via ``worker-abandon`` without touching
        live or missing-terminal uncertain ones. With ``handle``, its per-worker
        chat-tools files are removed too."""
        if handle:
            self.detach_worker_chat_tools(handle)
        if status == "abandoned":
            if handle and handle.get("agy_terminal"):
                self.stop_agy_terminal(handle["agy_terminal"])
            return (
                "Orca dispatch is abandoned (worker-release refuses abandoned; "
                "external terminal resources may be retained — verify no surviving "
                "processes before starting a replacement)."
            )
        command = "worker-release" if status in SETTLED else "worker-stop"
        try:
            self.cli_json(["orchestration", command, "--dispatch", dispatch])
        except Exception as exc:  # noqa: BLE001 — the worker is finished either way
            log.warning("Orca %s for %s failed: %s", command, dispatch, exc)
            code = getattr(exc, "code", "")
            if command == "worker-stop" and (
                code in {"dispatch_inactive", "stop_unknown", "stop_outcome_unknown"}
                or "stop_unknown" in str(exc)
            ):
                if note := self._end_worker_stop_unknown_note(dispatch, handle):
                    return note
            return f"Couldn't close its terminal: {exc}"
        finally:
            # Orca keeps a terminal it didn't create (start_agy_terminal's).
            if handle and handle.get("agy_terminal"):
                self.stop_agy_terminal(handle["agy_terminal"])
        return "Its agent terminal is closed."

    def agent_terminal(self, shown: dict) -> tuple[str, str]:
        """The agent's terminal: ("live" | "exited" | "gone" | "unknown", last output)."""
        handle = (shown.get("worker") or {}).get("agent_terminal_handle") or (
            shown.get("dispatch") or {}
        ).get("assignee_handle")
        if not handle:
            return "unknown", ""
        try:
            terminal = self.cli_json(["terminal", "show", "--terminal", handle])
        except ValueError as exc:
            stale = "terminal_handle_stale" in str(exc) or "not_found" in str(exc)
            return ("gone" if stale else "unknown"), ""
        info = terminal.get("terminal", terminal) if isinstance(terminal, dict) else {}
        preview = str(info.get("preview") or "")
        if info.get("connected") is False and info.get("paneRuntimeId") == -1:
            return "exited", preview
        return "live", preview

    def fail_if_agent_blocked(self, handle: dict, shown: dict, status: str) -> None:
        """Fail an unsettled worker whose agent can't be working: stuck at a
        folder-trust dialog, or exited back to the shell (``agent_blocked``).
        Any agent; the shell stays open, so ``fail_if_terminal_gone`` can't see it."""
        terminal = (shown.get("worker") or {}).get("agent_terminal_handle")
        if not terminal:
            return
        try:
            read = self.cli_json(
                ["terminal", "read", "--terminal", terminal, "--limit", "100"]
            )
        except (ValueError, OSError, subprocess.SubprocessError):
            return  # best effort; fail_if_terminal_gone handles a vanished terminal
        lines = (read.get("terminal") or {}).get("tail") or []
        dispatch = shown.get("dispatch") or {}
        checked_in = bool(dispatch.get("last_heartbeat_at")) or status not in (
            "",
            "dispatched",
        )
        reason = agent_blocked(
            lines, checked_in=checked_in, launched_at=handle.get("launched_at")
        )
        if not reason:
            return
        agent = handle.get("agent") or "coding"
        self.end_worker(handle["dispatch"], status, handle)
        msg = (
            f"The {agent} agent stopped without reporting done: {reason}. "
            "Start it again with ergo_agent_start if the task still needs doing."
        )
        raise RuntimeError(msg)

    def watch_screen(self, ctx, handle: dict, shown: dict) -> list[AgentQuestion]:
        """Read the agent's terminal and act on what ``orca_screen`` makes of it.

        Runs after ``fail_if_agent_blocked`` (#370), which already fails a worker
        at a trust dialog or back at a bare shell prompt. A CLI that printed its
        exit message or its own usage-limit or login error stops the worker at
        once with the line that shows it. A prompt it is blocked on, an error it keeps retrying
        and a screen unchanged for ``stall_minutes`` become one escalation each
        (the id is stable, so ``watch`` tells the chat once). Busy stays quiet.
        Best effort: an unreadable terminal changes nothing."""
        terminal = (shown.get("worker") or {}).get("agent_terminal_handle")
        if not terminal:
            return []
        try:
            read = self.cli_json(
                ["terminal", "read", "--terminal", terminal, "--limit", "100"]
            )
        except (ValueError, OSError, subprocess.SubprocessError):
            return []  # best effort, like fail_if_agent_blocked
        tail = (read.get("terminal") or {}).get("tail") or []
        agent = str(handle.get("agent") or "")
        verdict = orca_screen.classify(
            agent,
            tail,
            orca_screen.Snapshot.from_dict(ctx.state.get("screen")),
            time.time(),
            stall_after=getattr(self, "stall_minutes", STALL_MINUTES) * 60,
        )
        ctx.state["screen"] = verdict.snapshot.to_dict()
        line = f" Its screen: {verdict.evidence}" if verdict.evidence else ""
        if verdict.fatal:
            self.end_worker(handle["dispatch"], "running", handle)
            msg = (
                f"The {agent or 'agent'} worker is {verdict.state.replace('_', ' ')} "
                f"({verdict.reason}); it was stopped.{line} Fix the cause and start "
                "it again with orca_start_worker if the task still needs doing."
            )
            raise RuntimeError(msg)
        if verdict.state not in (
            orca_screen.WAITING,
            orca_screen.ERROR,
            orca_screen.STALLED,
        ):
            return []
        if verdict.state == orca_screen.STALLED:
            key = verdict.snapshot.fingerprint  # once per frozen screen
            minutes = round(verdict.unchanged_for / 60)
            subject = f"no new output for {minutes} minutes"
        else:
            # Retry counters and timers move; the message they sit in doesn't.
            key = hashlib.sha1(  # noqa: S324 — a dedupe key, not security
                re.sub(r"\d+", "#", verdict.evidence).encode()
            ).hexdigest()
            subject = verdict.reason
        body = (
            f"Screen check: the {agent or 'agent'} worker looks "
            f"{verdict.state.replace('_', ' ')} ({verdict.reason}).{line}\n"
            f"Terminal {terminal}; read it with orca_read "
            f'["terminal", "read", "--terminal", "{terminal}"].'
        )
        action = (
            "Answer or nudge it with ergo_orca_instruct, or stop it and start a "
            "successor if it can't go on."
        )
        return [
            AgentQuestion(
                id=f"screen:{verdict.state}:{key[:16]}",
                body=body,
                subject=subject,
                kind="escalation",
                reply_supported=False,
                action=action,
            )
        ]

    def fail_if_terminal_gone(self, ctx, shown: dict) -> None:
        """Fail the worker when its agent terminal exited or vanished without a
        worker_done and stays that way for ``TERMINAL_GONE_GRACE_SECONDS``."""
        from django.utils import timezone

        state, preview = self.agent_terminal(shown)
        if state not in ("exited", "gone"):
            ctx.state.pop("terminal_gone_since", None)
            ctx.state.pop("terminal", None)
            return
        now = timezone.now()
        since = ctx.state.get("terminal_gone_since")
        if not since:
            ctx.state["terminal_gone_since"] = now.isoformat()
            ctx.state["terminal"] = state
            return
        gone_for = (now - datetime.fromisoformat(since)).total_seconds()
        if gone_for < TERMINAL_GONE_GRACE_SECONDS:
            return
        last = f" Its last output: {preview.strip()[:300]}" if preview.strip() else ""
        msg = (
            f"The Orca worker's agent terminal {state} without reporting done.{last} "
            "Start it again with ergo_agent_start if the task still needs doing."
        )
        raise RuntimeError(msg)

    def record_activity(self, ctx, dispatch: str, shown: dict) -> None:
        """Keep the agent's latest output on the worker, with when it last did
        something: the newest transcript time or heartbeat, or this check if its
        output changed since the last one. Best effort: a failed read keeps the last."""
        try:
            read = self.cli_json(
                [
                    "orchestration",
                    "worker-read",
                    "--dispatch",
                    dispatch,
                    "--limit",
                    "20",
                ]
            )
        except Exception:  # noqa: BLE001 — the card keeps what the last check read
            read = None
        now = time.time()
        previous = ctx.state.get("activity") or {}
        source, entries = output_entries(read, ACTIVITY_CHARS) if read else ("", [])
        fingerprint = hashlib.sha1(  # noqa: S324 — a change check, not security
            json.dumps(entries, sort_keys=True).encode()
        ).hexdigest()
        times = [e["at"] for e in entries if e["at"]]
        times.append(_epoch((shown.get("dispatch") or {}).get("last_heartbeat_at")))
        if read is not None and fingerprint != ctx.state.get("activity_fingerprint"):
            times.append(now)
        times.append(_epoch(previous.get("at")))
        last = max((t for t in times if t), default=None)
        if read is not None:
            ctx.state["activity_fingerprint"] = fingerprint
        wait = (shown.get("observation") or {}).get("agentWait") or {}
        liveness = ((shown.get("projection") or {}).get("liveness") or {}).get(
            "verdict"
        )
        ctx.activity(
            entries[-ACTIVITY_ENTRIES:]
            if read is not None
            else previous.get("entries") or [],
            at=last,
            source=source or previous.get("source") or "",
            waiting=str(wait.get("reason") or "interactive prompt") if wait else "",
            liveness=str(liveness or ""),
            stall_after=self.stall_minutes * 60,
            checked_at=now,
        )

    def worker_log(self, worker) -> dict | None:
        """The whole recent output of an Orca agent's worker, read now."""
        handle = self.manager.worker_handle(worker) or (worker.args or {}).get("handle")
        dispatch = (handle or {}).get("dispatch")
        if not dispatch:
            return None
        # Orca clamps the limit: 50 transcript messages, or this many screen lines.
        read = self.cli_json(
            [
                "orchestration",
                "worker-read",
                "--dispatch",
                dispatch,
                "--limit",
                str(LOG_LINES),
            ]
        )
        source, entries = output_entries(read)
        return {"source": source, "entries": entries}

    def submit_brief_once(self, ctx, shown: dict, status: str) -> None:
        """Older Orca hosts can leave the injected brief unsubmitted in the agent's input
        box. On the first check, if the agent hasn't checked in yet, press Enter once in
        its terminal (an empty Enter does nothing to an agent that's already working)."""
        if ctx.state.get("nudged") or status != "dispatched":
            return
        ctx.state["nudged"] = True
        dispatch = shown.get("dispatch") or {}
        handle = (shown.get("worker") or {}).get(
            "agent_terminal_handle"
        ) or dispatch.get("assignee_handle")
        if dispatch.get("last_heartbeat_at") or not handle:
            return
        try:
            self.cli_json(["terminal", "send", "--terminal", handle, "--enter"])
            ctx.progress("pressed Enter to submit the brief")
        except ValueError:
            pass  # best effort; the next check reports what the agent is doing

    def run_messages(self, run: str, dispatch: str, task: str) -> list[dict]:
        """Messages to this Run about this dispatch, read without consuming them.

        A message whose payload carries an explicit ``dispatchId``/``dispatch_id``
        belongs only to that dispatch; never route a stale completion from an
        earlier dispatch onto a replacement on the same task.
        """
        inbox = self.cli_json(["orchestration", "inbox", "--limit", "100"])
        rows = inbox.get("messages", []) if isinstance(inbox, dict) else inbox
        mine = []
        for row in rows:
            if row.get("run_id") != run:
                continue
            try:
                payload = json.loads(row.get("payload") or "{}")
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            ids = {
                v for v in (payload.get("dispatchId"), payload.get("dispatch_id")) if v
            }
            tasks = {v for v in (payload.get("taskId"), payload.get("task_id")) if v}
            if ids:
                if dispatch in ids:
                    mine.append(row)
            elif task and task in tasks:
                mine.append(row)
        return sorted(mine, key=lambda r: r.get("sequence") or 0)

    def worker_functions(self) -> dict:
        return {"watch": self.watch}

    def agent_managers(self) -> dict[str, AgentManager]:
        return {self.manager.name: self.manager}

    @property
    def skill_requires(self) -> list[str]:
        return (
            ["agents", "workers"]
            if self.scoped_repositories is not None
            else ["agents"]
        )

    # -- plugin hooks ------------------------------------------------------

    def toolkits(self, ctx: ToolContext) -> list[Toolkit]:
        if not self._applies(ctx):
            return []
        return [FunctionToolkit(self._tools(), ctx)]

    def context_sources(self, ctx: ToolContext, message: str) -> list[ContextSource]:
        if not self._applies(ctx):
            return []
        if self.scoped_repositories is not None:
            return [
                TextContextSource(
                    "Scoped Orca",
                    "Use ergo_agent_start with workspace equal to a configured repository alias: "
                    f"{', '.join(self.scoped_repositories)}. Each launch creates a clean origin/main "
                    "worktree without setup hooks. Prefer tier=medium (normal subscription pace); "
                    "only listed, priced chat models on approved coding subscriptions are admitted. "
                    "Questions and completion return here durably. Use ergo_agent_reply, "
                    "ergo_agent_stop and ergo_worker_list for this chat only. No raw Orca tools "
                    "are exposed. Launch admission is not shell-level isolation: the agent runs "
                    "with the execution host user's permissions. Launch permission does not "
                    "authorize merge, deployment, installation, credentials, save writes or spending.",
                )
            ]
        where = (
            f"the {self.environment!r} environment" if self.environment else "this host"
        )
        approval = (
            "orca_run asks the user to approve each call"
            if self.approve_changes
            else "orca_run runs without approval"
        )
        return [
            TextContextSource(
                "Orca",
                f"You manage Orca on {where} with the {self.executable} CLI. "
                f"Use orca_read for inventory; {approval}. Output is compact JSON; long "
                'output keeps only its start and end, so pass fields (e.g. ["id", "path", "branch"]) '
                "to list commands. Start coding agents only with ergo_agent_start (or "
                "orca_start_worker): it makes a supervised Orca worker that reports back to "
                "this chat and tracks its progress. Never start one with orca_run "
                "(orchestration worker-start, or a terminal with --command and sent "
                "text): this chat can't follow that agent or get its report. If "
                "orca_start_worker fails, tell the user its error rather than working "
                "around it. Send follow-up guidance with ergo_orca_instruct, not raw "
                "orca_run mail or terminal input. Inspect ergo_orca_instruction_status: "
                "queued/delivered mail and unverified acknowledgement claims are not "
                "authenticated model acceptance. Status sender/pane metadata is "
                "self-asserted; acceptance remains unknown without upstream attestation. "
                "Before stopping workers or "
                'anything else unusual, read the CLI\'s guides with orca_read ["skills", '
                '"get", "orca-cli"] and ["skills", "get", "orchestration"], and check '
                "the run and worker lists so you don't duplicate work.",
            )
        ]

    def _tools(self) -> list[BotTool]:
        if self.scoped_repositories is not None:
            return []
        plugin = self

        @bot_tool(
            name="orca_read",
            repeat_safe=True,
            # Native MAX_OUTPUT_CHARS = 40,000 middle-preserving trim.
            max_output_bytes=None,
            description=(
                "Run a read-only Orca CLI command: status, worktree ps/list/show, "
                "terminal list/read/show, repo list/show, orchestration "
                "run-list/worker-list/worker-read/worker-show, search, skills get, "
                "or any command with --help."
            ),
            parameters=ARGS_SCHEMA,
            required=["args"],
        )
        def read(args: list[str], fields: list[str] | None = None) -> str:
            return plugin.read(args, fields)

        @bot_tool(
            name="orca_run",
            # Native MAX_OUTPUT_CHARS = 40,000 middle-preserving trim.
            max_output_bytes=None,
            description=(
                "Run an Orca CLI command that changes state: create or remove "
                "worktrees and terminals, send to a terminal, stop or release "
                "workers. Not for starting workers: use orca_start_worker, which "
                "tracks the worker's progress and brings its report back here."
            ),
            parameters=ARGS_SCHEMA,
            required=["args"],
            requires_approval=self.approve_changes,
        )
        def run(args: list[str], fields: list[str] | None = None) -> str:
            return plugin.change(args, fields)

        @bot_tool(
            name="orca_attach",
            takes_context=True,
            description=(
                "Copy a file from an Orca worktree into this chat as an attachment, e.g. a "
                "screenshot, report or log a worker wrote. Lee can then open it in the chat; "
                "use ergo_attachments_look to see an image or PDF yourself."
            ),
            parameters={
                "worktree": {
                    "type": "string",
                    "description": "Worktree selector, e.g. id:<repo-id>::<path> or a path",
                },
                "path": {
                    "type": "string",
                    "description": "File path, relative to the worktree (or absolute inside it)",
                },
                "filename": {
                    "type": "string",
                    "description": "Name for the attachment (default: the file's name)",
                },
            },
            required=["worktree", "path"],
        )
        def attach(
            ctx: ToolContext, worktree: str, path: str, filename: str = ""
        ) -> dict:
            return plugin.attach(ctx, worktree, path, filename)

        @bot_tool(
            name="orca_upload",
            takes_context=True,
            description=(
                "Copy files from this chat (or files another chat shared with you: pass "
                "its session_id) into a folder of an Orca worktree, so a worker can use "
                "them, e.g. design mockups and a Penpot tree export. Tell the worker the "
                "paths in its brief."
            ),
            parameters={
                "worktree": {
                    "type": "string",
                    "description": "Worktree selector, e.g. id:<repo-id>::<path> or a path",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Filenames or file ids",
                },
                "folder": {
                    "type": "string",
                    "description": 'Folder in the worktree (default "design"); created if missing',
                },
                "session_id": {
                    "type": "string",
                    "description": "The chat the files are in (default: this one)",
                },
            },
            required=["worktree", "files"],
            requires_approval=self.approve_changes,
        )
        def upload(
            ctx: ToolContext,
            worktree: str,
            files: list[str],
            folder: str = "design",
            session_id: str = "",
        ) -> list[dict]:
            return plugin.upload(ctx, worktree, files, folder, session_id)

        @bot_tool(
            name="orca_screenshot",
            takes_context=True,
            description=(
                "Take a screenshot of an Orca browser tab and attach it to this chat (no approval: "
                "it only looks). Give the worktree, and the page id from tab list if the worktree "
                "has several tabs. Use ergo_attachments_look to see it yourself."
            ),
            parameters={
                "worktree": {
                    "type": "string",
                    "description": "Worktree selector, e.g. path:/home/dev/p/x",
                },
                "page": {
                    "type": "string",
                    "description": "Browser page id (tab list); default the active tab",
                },
                "image_format": {"type": "string", "enum": ["png", "jpeg"]},
            },
            required=[],
        )
        def screenshot(
            ctx: ToolContext,
            worktree: str = "",
            page: str = "",
            image_format: str = "png",
        ) -> dict:
            return plugin.screenshot(ctx, worktree, page, image_format)

        @bot_tool(
            name="orca_start_worker",
            takes_context=True,
            description=(
                "Start a supervised coding agent (an Orca worker) on a task in a worktree. It runs "
                "for minutes to hours; this chat shows it as a worker, and its report comes back here "
                "as a message when it's done, so don't wait or poll. The spec must be self-contained: "
                "target, change, constraints, ownership, and how to prove it's done."
            ),
            parameters={
                "spec": {"type": "string", "description": "The task, self-contained"},
                "worktree": {
                    "type": "string",
                    "description": "Exact worktree selector (id:<repo-id>::<path>) or path:<path>",
                },
                "agent": {
                    "type": "string",
                    "description": "Optional agent pin: codex, claude, omp or antigravity; default uses medium capability and subscription pace",
                },
                "title": {
                    "type": "string",
                    "description": "A short title for the task",
                },
                "model": {
                    "type": "string",
                    "description": "Model id or provider/model selector (for omp, a worker-only subscription such as xai-oauth/grok-4.7; Claude and OpenAI models run only on claude and codex)",
                },
                "effort": {
                    "type": "string",
                    "description": "Reasoning effort: the same or higher than the capability tier's; lower refuses",
                },
                "tier": {
                    "type": "string",
                    "description": (
                        "Pick agent, model and effort for a configured agents tier in "
                        "providers.yaml (including custom names) from a subscription "
                        "with the best safe pace score; prefer tier over provider pins "
                        "(default medium; an agent or model given with a tier must be one "
                        "of that tier's candidates, effort may only rise)"
                    ),
                },
                "supersedes_worker_id": {
                    "type": "string",
                    "description": "Optional previous Orca worker in this chat; context only",
                },
                "launch_key": {
                    "type": "string",
                    "description": "Request identity: retry the same key and original arguments for recovery; distinct intended jobs need distinct keys",
                },
                "selection_kind": {
                    "type": "string",
                    "enum": ["user_pin", "capability", "continuation"],
                    "description": "Reason category required for explicit GPT selection; continuation needs supersedes_worker_id or a same-key retry of an existing launch",
                },
                "selection_reason": {
                    "type": "string",
                    "description": "Concrete reason for exceptional selection; a user pin also needs authenticated authority",
                },
                "reuse_worker_id": {
                    "type": "string",
                    "description": "Reuse a live exact same-task worker; all original arguments and scope must match. Never interrupts or starts a duplicate.",
                },
                "authority_message_id": {
                    "type": "string",
                    "description": "Optional authenticated user message in this chat; context only",
                },
            },
            required=["spec", "worktree"],
            requires_approval=self.approve_changes,
            aliases={"prompt": "spec"},
        )
        def start_worker(  # noqa: PLR0913
            ctx: ToolContext,
            spec: str,
            worktree: str,
            agent: str = "",
            title: str = "",
            model: str = "",
            effort: str = "",
            tier: str = "",
            authority_message_id: str = "",
            supersedes_worker_id: str = "",
            launch_key: str = "",
            selection_kind: str = "",
            selection_reason: str = "",
            reuse_worker_id: str = "",
        ) -> dict:
            return plugin.start_worker(
                ctx,
                spec,
                worktree,
                agent,
                title,
                model,
                effort,
                tier,
                authority_message_id,
                supersedes_worker_id,
                launch_key,
                selection_kind,
                selection_reason,
                reuse_worker_id,
            )

        @bot_tool(
            name="orca_recover_launch",
            takes_context=True,
            description=(
                "Recover a stalled Orca AgentLaunch in this chat by its exact launch_key, "
                "preserving the original verified task, spec, worktree and Run without creating "
                "duplicate tasks. Optionally switches to an existing working subscription provider "
                "(no paid/metered path) with an explicit journaled reason."
            ),
            parameters={
                "launch_key": {
                    "type": "string",
                    "description": "Exact launch_key of the stalled AgentLaunch in this chat",
                },
                "agent": {
                    "type": "string",
                    "description": "Optional subscription fallback agent: codex, claude, omp or antigravity",
                },
                "model": {
                    "type": "string",
                    "description": "Optional subscription fallback model id or provider/model selector",
                },
                "effort": {
                    "type": "string",
                    "description": "Optional reasoning effort for fallback model",
                },
                "tier": {
                    "type": "string",
                    "description": "Optional subscription agents tier (replaces agent/model/effort)",
                },
                "reason": {
                    "type": "string",
                    "description": "Required when changing provider/model/tier: why the authorized subscription fallback is used",
                },
            },
            required=["launch_key"],
            requires_approval=self.approve_changes,
        )
        def recover_launch(  # noqa: PLR0913
            ctx: ToolContext,
            launch_key: str,
            agent: str = "",
            model: str = "",
            effort: str = "",
            tier: str = "",
            reason: str = "",
        ) -> dict:
            return plugin.recover_launch(
                ctx,
                launch_key,
                agent=agent,
                model=model,
                effort=effort,
                tier=tier,
                reason=reason,
            )

        return [
            read.__bot_tool__,
            run.__bot_tool__,
            attach.__bot_tool__,
            upload.__bot_tool__,
            screenshot.__bot_tool__,
            start_worker.__bot_tool__,
            recover_launch.__bot_tool__,
            *instruction_protocol.tools(self),
        ]


class OrcaAgents(AgentManager):
    """Coding agents as supervised Orca workers, each in an Orca worktree."""

    name = "orca"

    def __init__(self, plugin: OrcaPlugin):
        self.plugin = plugin
        # antigravity runs only where the plugin config lists it (Google
        # workers need their own installed, signed-in CLI on the host).
        self.agents = tuple(plugin.config.get("agents") or ("codex", "claude", "omp"))
        if plugin.scoped_repositories is not None:
            self.agents = tuple(plugin.config.get("agents") or ("omp",))
            if not set(self.agents) <= {"claude", "codex", "omp"}:
                msg = "Scoped agents must be claude, codex or omp"
                raise ValueError(msg)
            self.default_agent = self.agents[0]
        self.requires_approval = plugin.approve_changes
        self.poll_seconds = plugin.poll_seconds
        place = plugin.environment or "this host"
        self.where = f"Orca worktrees on {place}"
        if plugin.scoped_repositories is not None:
            self.where += "; workspace is a repository alias: " + ", ".join(
                plugin.scoped_repositories
            )

    def available(self, ctx) -> bool:
        return self.plugin._applies(ctx)  # noqa: SLF001

    def routing_providers(self, ctx, spec):
        if self.plugin.scoped_repositories is None:
            return super().routing_providers(ctx, spec)
        if not self.available(ctx) or ctx.session is None:
            msg = "Scoped agents require an authorized chat"
            raise ValueError(msg)
        from django_ergo.bots.model_choice import AGENT
        from django_ergo.bots.model_choice import check

        spec.model = check(ctx.bot, spec.model, AGENT)
        if spec.workspace not in self.plugin.scoped_repositories:
            msg = "Scoped workspace must be a configured repository alias, not a path or worktree"
            raise ValueError(msg)
        if spec.agent and spec.agent not in self.agents:
            msg = f"Scoped Orca permits {', '.join(self.agents)}, not {spec.agent!r}"
            raise ValueError(msg)
        from django_ergo.plugins.orca_scope import admitted_providers

        providers, allowed = admitted_providers(
            ctx.bot.providers, self.plugin.scope_metadata()
        )
        from dataclasses import replace

        providers = replace(
            providers,
            routing=replace(
                providers.routing,
                agents={
                    tier: [choice for choice in choices if choice.agent in self.agents]
                    for tier, choices in providers.routing.agents.items()
                },
            ),
        )
        if (
            spec.tier
            and spec.tier in providers.routing.agents
            and not providers.routing.agents[spec.tier]
        ):
            configured = ctx.bot.providers.routing.agents[spec.tier]
            configured_agents = ", ".join(
                sorted({choice.agent for choice in configured})
            )
            msg = (
                f"The {spec.tier!r} agents tier exists but has no choices admitted "
                f"for this scoped runner: tier agents [{configured_agents}], "
                f"scope permits [{', '.join(self.agents)}]; choices must have an active "
                "OAuth subscription and an enabled, listed, priced chat model "
                "on its native CLI (or omp for providers without one)"
            )
            raise ValueError(msg)
        tier_choice = spec.tier and any(
            choice.agent == spec.agent and choice.model == spec.model
            for choice in providers.routing.agents.get(spec.tier, [])
        )
        if spec.model and spec.model not in allowed and not tier_choice:
            msg = "Scoped model must be an enabled, listed, priced chat candidate on an allowed subscription"
            raise ValueError(msg)
        if spec.model and not tier_choice:
            namespace, _, _ = spec.model.partition("/")
            required_agent = {"anthropic": "claude", "openai-codex": "codex"}.get(
                namespace, "omp"
            )
            if required_agent not in self.agents or (
                spec.agent and spec.agent != required_agent
            ):
                msg = f"Scoped model {spec.model!r} requires allowed agent {required_agent}"
                raise ValueError(msg)
            spec.agent = required_agent
        if not spec.model and not spec.tier:
            spec.tier = "medium"
        return providers

    def start(self, ctx, spec: AgentSpec) -> dict:
        return self.plugin.start_agent(ctx, spec)

    def recover_predispatch(
        self,
        ctx,
        orig_spec: AgentSpec,
        effective_spec: AgentSpec,
        intent,
        *,
        on_verified=None,
    ) -> dict:
        return self.plugin.recover_predispatch_agent(
            ctx, orig_spec, effective_spec, intent, on_verified=on_verified
        )

    def check(self, ctx, handle: dict) -> AgentCheck:
        return self.plugin.check(ctx, handle)

    def checkpoint(self, ctx, handle: dict) -> None:
        if not ctx.stopping:
            instruction_protocol.deliver(ctx, self.plugin, handle)

    def reply(self, ctx, handle: dict, question_id: str, text: str) -> str:
        place = self.plugin.environment or "local"
        saved = ((ctx.session.metadata or {}).get("orca") or {}).get(place) or {}
        run = handle.get("run")
        mailbox = handle.get("mailbox")
        if not mailbox and saved.get("run") == run:
            mailbox = saved.get("mailbox")  # Older handles predate per-run ownership.
        if not mailbox or not run:
            msg = (
                "The chat's Orca mailbox for this run is unavailable or has changed. "
                "Reconcile the durable question in Orca before sending an answer; "
                "do not impersonate the worker or resend an uncertain delivery."
            )
            raise OrcaError(msg)
        try:
            self.plugin.cli_json(
                [
                    "orchestration",
                    "reply",
                    "--id",
                    question_id,
                    "--body",
                    text,
                    "--run",
                    run,
                    "--from",
                    mailbox,
                ]
            )
        except subprocess.TimeoutExpired as exc:
            msg = (
                "Orca reply timed out; delivery is unknown. Reconcile the durable "
                "question in Orca before any manual retry."
            )
            raise OrcaError(msg) from exc
        except OrcaError as exc:
            msg = (
                f"{exc} Reconcile the durable question and mailbox authorization in "
                "Orca before any manual retry."
            )
            raise OrcaError(msg, exc.code) from exc
        return (
            f"Answer to {question_id} queued in Orca. "
            "Transport consumption and model acceptance are not confirmed."
        )

    def stop(self, handle: dict) -> str:
        return self.plugin.end_worker(handle.get("dispatch", ""), "", handle)

    def log(self, worker, handle: dict) -> dict | None:
        return self.plugin.worker_log(worker)

    def project(self, worker, handle: dict) -> dict | None:
        return self.plugin.resolve_project(worker)

    def worker_handle(self, worker) -> dict | None:
        if worker.function != "orca:watch":
            return None
        args = worker.args or {}
        return {
            "dispatch": args.get("dispatch", ""),
            "run": args.get("run", ""),
            "task": (worker.state or {}).get("task", ""),
        }


def register_wake_liveness_gate() -> None:
    """Register Orca's pre-wake liveness gate with ``django_ergo.bots.wakes``."""
    wakes.register_pre_wake_gate(
        "orca",
        orca_pre_wake_gate,
        applies=orca_pre_wake_gate_applies,
        recheck=orca_pre_wake_gate_recheck,
    )


register_wake_liveness_gate()
