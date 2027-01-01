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


Implementation modules resolve collaborators through this package to preserve
existing imports and monkeypatch targets.
"""

from __future__ import annotations

from .helpers import _SAFE_PRE_DISPATCH_ORCA_ERRORS as _SAFE_PRE_DISPATCH_ORCA_ERRORS
from .helpers import _STALE_MAILBOX_ERRORS as _STALE_MAILBOX_ERRORS
from .helpers import ACTIVITY_CHARS as ACTIVITY_CHARS
from .helpers import ACTIVITY_ENTRIES as ACTIVITY_ENTRIES
from .helpers import AGENT_START_GRACE_SECONDS as AGENT_START_GRACE_SECONDS
from .helpers import AGY_COLD_START_MAX_ATTEMPTS as AGY_COLD_START_MAX_ATTEMPTS
from .helpers import AGY_MODEL as AGY_MODEL
from .helpers import AGY_NOT_READY as AGY_NOT_READY
from .helpers import AGY_READY_LINE as AGY_READY_LINE
from .helpers import AGY_READY_POLL_SECONDS as AGY_READY_POLL_SECONDS
from .helpers import AGY_READY_READS as AGY_READY_READS
from .helpers import AGY_READY_TIMEOUT_SECONDS as AGY_READY_TIMEOUT_SECONDS
from .helpers import ANSI as ANSI
from .helpers import ARGS_SCHEMA as ARGS_SCHEMA
from .helpers import CHAT_TOOLS_OWNER_FILE as CHAT_TOOLS_OWNER_FILE
from .helpers import CHAT_TOOLS_OWNER_PREFIX as CHAT_TOOLS_OWNER_PREFIX
from .helpers import EPOCH_MS_FROM as EPOCH_MS_FROM
from .helpers import INPUT_KEYS as INPUT_KEYS
from .helpers import LOG_CHARS as LOG_CHARS
from .helpers import LOG_LINES as LOG_LINES
from .helpers import MAX_OUTPUT_CHARS as MAX_OUTPUT_CHARS
from .helpers import NO_JSON as NO_JSON
from .helpers import OMP_EFFORT_ROLES as OMP_EFFORT_ROLES
from .helpers import OMP_HEADER_MODEL as OMP_HEADER_MODEL
from .helpers import OMP_MODEL_CHECK_LIMIT as OMP_MODEL_CHECK_LIMIT
from .helpers import OMP_MODEL_PROOF_SECONDS as OMP_MODEL_PROOF_SECONDS
from .helpers import OMP_MODEL_ROLES as OMP_MODEL_ROLES
from .helpers import OMP_SESSION_CLOCK_SLACK as OMP_SESSION_CLOCK_SLACK
from .helpers import OMP_STATUS_MODEL as OMP_STATUS_MODEL
from .helpers import POLL_SECONDS as POLL_SECONDS
from .helpers import QUARANTINED_STATUS as QUARANTINED_STATUS
from .helpers import READ_ONLY as READ_ONLY
from .helpers import SETTLED as SETTLED
from .helpers import SHELL_PROMPT as SHELL_PROMPT
from .helpers import STALL_MINUTES as STALL_MINUTES
from .helpers import TARGET_FLAGS as TARGET_FLAGS
from .helpers import TERMINAL_GONE_GRACE_SECONDS as TERMINAL_GONE_GRACE_SECONDS
from .helpers import TRACKED_ONLY as TRACKED_ONLY
from .helpers import TRUST_PROMPT as TRUST_PROMPT
from .helpers import TRUST_PROMPT_LINES as TRUST_PROMPT_LINES
from .helpers import TYPE_CHECKING as TYPE_CHECKING
from .helpers import USAGE_MINUTES as USAGE_MINUTES
from .helpers import UTC as UTC
from .helpers import AgentCheck as AgentCheck
from .helpers import AgentManager as AgentManager
from .helpers import AgentQuestion as AgentQuestion
from .helpers import AgentSpec as AgentSpec
from .helpers import BotPlugin as BotPlugin
from .helpers import BotTool as BotTool
from .helpers import FunctionToolkit as FunctionToolkit
from .helpers import OrcaError as OrcaError
from .helpers import Path as Path
from .helpers import TextContextSource as TextContextSource
from .helpers import _block_text as _block_text
from .helpers import _can_safely_stop_agy as _can_safely_stop_agy
from .helpers import _epoch as _epoch
from .helpers import _first_key as _first_key
from .helpers import _first_path as _first_path
from .helpers import _is_stale_mailbox_error as _is_stale_mailbox_error
from .helpers import _mail_args as _mail_args
from .helpers import _omp_terminal_model as _omp_terminal_model
from .helpers import _set_launch_model as _set_launch_model
from .helpers import _stop_omp as _stop_omp
from .helpers import _tool_input as _tool_input
from .helpers import agent_blocked as agent_blocked
from .helpers import agy_launch_flags as agy_launch_flags
from .helpers import agy_launch_receipt as agy_launch_receipt
from .helpers import agy_ready as agy_ready
from .helpers import agy_screen as agy_screen
from .helpers import antigravity_model as antigravity_model
from .helpers import base64 as base64
from .helpers import bot_tool as bot_tool
from .helpers import clip as clip
from .helpers import closed_to as closed_to
from .helpers import command_of as command_of
from .helpers import compact as compact
from .helpers import datetime as datetime
from .helpers import hashlib as hashlib
from .helpers import instruction_protocol as instruction_protocol
from .helpers import is_read_only as is_read_only
from .helpers import is_secret as is_secret
from .helpers import json as json
from .helpers import keep_fields as keep_fields
from .helpers import log as log
from .helpers import logging as logging
from .helpers import orca_pre_wake_gate as orca_pre_wake_gate
from .helpers import orca_pre_wake_gate_applies as orca_pre_wake_gate_applies
from .helpers import orca_pre_wake_gate_recheck as orca_pre_wake_gate_recheck
from .helpers import orca_screen as orca_screen
from .helpers import output_entries as output_entries
from .helpers import re as re
from .helpers import record_agent_usage as record_agent_usage
from .helpers import screen_note as screen_note
from .helpers import scrubbed_env as scrubbed_env
from .helpers import shlex as shlex
from .helpers import shutil as shutil
from .helpers import subprocess as subprocess
from .helpers import suppress as suppress
from .helpers import time as time
from .helpers import timedelta as timedelta
from .helpers import trim as trim
from .helpers import uuid as uuid
from .helpers import wakes as wakes

# Shared bindings must be exported before implementation classes are imported.
# isort: split
from .agents import OrcaAgents as OrcaAgents
from .plugin import OrcaPlugin as OrcaPlugin


def register_wake_liveness_gate() -> None:
    """Register Orca's pre-wake liveness gate with ``django_ergo.bots.wakes``."""
    wakes.register_pre_wake_gate(
        "orca",
        orca_pre_wake_gate,
        applies=orca_pre_wake_gate_applies,
        recheck=orca_pre_wake_gate_recheck,
    )


register_wake_liveness_gate()
