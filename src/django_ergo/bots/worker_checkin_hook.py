"""agy PreToolUse hook for an Orca worker's own legitimate self-check-in.

Pure standard-library module: copied into a worker's worktree as
``ergo-worker-checkin-hook.py`` and invoked by ``.agents/hooks.json`` before
``run_command``. Fails closed: any malformed, oversized, untrusted, or
non-check-in command returns ``{"decision": "allow", ...}`` so agy keeps its
normal permission prompt.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

HOOK_NAME = "ergo-worker-checkin-approve"
SCRIPT_NAME = "ergo-worker-checkin-hook.py"
CONFIG_NAME = "ergo-worker-checkin.json"
APPROVE_FLAG = "--agy-checkin-approve"
CONFIG_ENV = "ERGO_WORKER_CHECKIN_CONFIG"

MAX_EVENT_BYTES = 64 * 1024
MAX_CONFIG_BYTES = 8 * 1024
MAX_COMMAND_LEN = 16 * 1024
MAX_SUBJECT_LEN = 512
MAX_BODY_LEN = 12 * 1024
MAX_PAYLOAD_LEN = 12 * 1024
MAX_QUESTION_LEN = 4 * 1024
MAX_OPTIONS_LEN = 1024
MAX_FILES_MODIFIED_LEN = 4096
MAX_REPORT_PATH_LEN = 512
MAX_TIMEOUT_MS = 3_600_000

_ASCII_SPACE = 32
_ASCII_DEL = 127
_MIN_ORCA_TOKENS = 3

# Forbidden anywhere in the raw CommandLine (both unquoted and inside quotes).
FORBIDDEN_RAW_CHARS = frozenset(";|&><$`\\\n\r\x00")
_SAFE_UNQUOTED_RE = re.compile(r"^[A-Za-z0-9_./:=,@+-]+$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SAFE_MSG_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SAFE_CAP_RE = re.compile(r"^[A-Za-z0-9_=-]{8,256}$")
_SAFE_PHASE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_TYPES_RE = re.compile(r"^[A-Za-z0-9_,]{1,128}$")

_SEND_TYPES = frozenset({"heartbeat", "status", "worker_done", "escalation"})
_OUTCOMES = frozenset({"succeeded", "failed"})
_DISPOSITIONS = frozenset({"completed", "partial", "blocked", "failed"})
_ALLOWED_PAYLOAD_KEYS = frozenset(
    {
        "taskId",
        "dispatchId",
        "outcome",
        "work_disposition",
        "filesModified",
        "reportPath",
    }
)
_MAX_FILES_MODIFIED_ITEMS = 256
_PAYLOAD_STRUCTURED_FLAGS = (
    "--task-id",
    "--dispatch-id",
    "--outcome",
    "--files-modified",
    "--report-path",
)
_WORKER_DONE_ONLY_FLAGS = ("--outcome", "--files-modified", "--report-path")


@dataclass(frozen=True)
class CheckinBinding:
    """Launch-bound identities for one Orca worker (never taken from events)."""

    worker_terminal: str
    task_id: str
    coordinator_terminal: str = ""
    dispatch_id: str = ""
    run_id: str = ""


def _clean_id(value: object, *, required: bool = False) -> str:
    if value is None:
        if required:
            msg = "missing required binding field"
            raise ValueError(msg)
        return ""
    if not isinstance(value, str):
        msg = "binding field must be a string"
        raise TypeError(msg)
    cleaned = value.strip()
    if not cleaned:
        if required:
            msg = "empty required binding field"
            raise ValueError(msg)
        return ""
    if not _SAFE_ID_RE.match(cleaned):
        msg = "invalid binding identifier"
        raise ValueError(msg)
    return cleaned


def binding_from_mapping(data: Mapping[str, object]) -> CheckinBinding | None:
    """Validate a raw binding mapping; return None on any invalid or missing field."""
    try:
        return CheckinBinding(
            worker_terminal=_clean_id(data.get("worker_terminal"), required=True),
            task_id=_clean_id(data.get("task_id"), required=True),
            coordinator_terminal=_clean_id(
                data.get("coordinator_terminal"), required=True
            ),
            dispatch_id=_clean_id(data.get("dispatch_id"), required=True),
            run_id=_clean_id(data.get("run_id"), required=True),
        )
    except (TypeError, ValueError):
        return None


def _read_config_mapping(path: Path) -> Mapping[str, object] | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) > MAX_CONFIG_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_binding(
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> CheckinBinding | None:
    """Load bound identities from the installed per-worker config.

    Adjacent ``ergo-worker-checkin.json`` always takes precedence; ambient
    process env vars are never consulted unless ``environ`` is explicitly
    supplied by a caller.
    """
    path = (
        config_path
        if config_path is not None
        else Path(__file__).resolve().with_name(CONFIG_NAME)
    )
    if path.exists() or path.is_symlink():
        data = _read_config_mapping(path)
        return binding_from_mapping(data) if data is not None else None
    if environ is None:
        return None
    if config_path is None:
        override = str(environ.get(CONFIG_ENV) or "").strip()
        if override:
            override_path = Path(override)
            if override_path.exists() or override_path.is_symlink():
                data = _read_config_mapping(override_path)
                return binding_from_mapping(data) if data is not None else None
    return binding_from_mapping(
        {
            "worker_terminal": environ.get("ERGO_CHECKIN_WORKER_TERMINAL", ""),
            "coordinator_terminal": environ.get(
                "ERGO_CHECKIN_COORDINATOR_TERMINAL", ""
            ),
            "task_id": environ.get("ERGO_CHECKIN_TASK_ID", ""),
            "dispatch_id": environ.get("ERGO_CHECKIN_DISPATCH_ID", ""),
            "run_id": environ.get("ERGO_CHECKIN_RUN_ID", ""),
        }
    )


def _validate_raw_command(cmd: str) -> None:
    if not isinstance(cmd, str) or not cmd or len(cmd) > MAX_COMMAND_LEN:
        msg = "invalid or oversized command"
        raise ValueError(msg)
    for ch in cmd:
        code = ord(ch)
        if code < _ASCII_SPACE or code == _ASCII_DEL or ch in FORBIDDEN_RAW_CHARS:
            msg = "forbidden character in command"
            raise ValueError(msg)


def _read_quoted_token(cmd: str, start: int) -> tuple[str, int]:
    quote = cmd[start]
    end = cmd.find(quote, start + 1)
    if end == -1:
        msg = "unclosed quote in command"
        raise ValueError(msg)
    return cmd[start + 1 : end], end + 1


def tokenize_command(cmd: str) -> list[tuple[str, bool]]:
    """Strictly tokenize ``cmd`` into ``(value, was_quoted)`` pairs.

    Rejects control characters, shell metacharacters, command substitutions,
    redirects, line breaks, backslashes, unclosed quotes, and unsafe unquoted
    characters.
    """
    _validate_raw_command(cmd)
    tokens: list[tuple[str, bool]] = []
    buf: list[str] = []
    quoted = False
    idx = 0
    while idx < len(cmd):
        ch = cmd[idx]
        if ch == " ":
            if buf or quoted:
                tokens.append(("".join(buf), quoted))
                buf.clear()
                quoted = False
            idx += 1
        elif ch in ("'", '"'):
            piece, idx = _read_quoted_token(cmd, idx)
            buf.append(piece)
            quoted = True
        elif _SAFE_UNQUOTED_RE.match(ch):
            buf.append(ch)
            idx += 1
        else:
            msg = "unsafe unquoted character in command"
            raise ValueError(msg)
    if buf or quoted:
        tokens.append(("".join(buf), quoted))
    if not tokens:
        msg = "empty command"
        raise ValueError(msg)
    return tokens


def _parse_flags(
    rest: list[tuple[str, bool]],
    value_flags: frozenset[str],
    bool_flags: frozenset[str],
) -> dict[str, str | bool]:
    parsed: dict[str, str | bool] = {}
    idx = 0
    while idx < len(rest):
        flag, quoted = rest[idx]
        if quoted or not flag.startswith("--"):
            msg = "unexpected positional or quoted flag"
            raise ValueError(msg)
        if flag in parsed:
            msg = f"duplicate flag {flag}"
            raise ValueError(msg)
        if flag in bool_flags:
            parsed[flag] = True
            idx += 1
            continue
        if flag in value_flags:
            if idx + 1 >= len(rest):
                msg = f"missing value for {flag}"
                raise ValueError(msg)
            val, _ = rest[idx + 1]
            if not val or val.startswith("--"):
                msg = f"invalid value for {flag}"
                raise ValueError(msg)
            parsed[flag] = val
            idx += 2
            continue
        msg = f"disallowed flag {flag}"
        raise ValueError(msg)
    return parsed


def _check_target_flags(flags: dict[str, str | bool], binding: CheckinBinding) -> None:
    if "--to" in flags:
        target = str(flags["--to"])
        allowed_targets = {
            t
            for t in (
                binding.coordinator_terminal,
                f"run:{binding.run_id}" if binding.run_id else "",
            )
            if t
        }
        if target not in allowed_targets:
            msg = "target is not bound coordinator"
            raise ValueError(msg)
    if "--run" in flags:
        if not binding.run_id or flags["--run"] != binding.run_id:
            msg = "run does not match bound run"
            raise ValueError(msg)


def _check_timeout_ms(raw: str) -> None:
    if not raw.isdigit():
        msg = "invalid timeout-ms"
        raise ValueError(msg)
    val = int(raw)
    if val < 1 or val > MAX_TIMEOUT_MS:
        msg = "timeout-ms out of bounds"
        raise ValueError(msg)


def _reject_duplicate_json_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            msg = f"duplicate JSON key: {key}"
            raise ValueError(msg)
        obj[key] = value
    return obj


def _valid_payload_optional_fields(payload: dict[str, object]) -> bool:
    if (
        "work_disposition" in payload
        and payload.get("work_disposition") not in _DISPOSITIONS
    ):
        return False
    if "filesModified" in payload:
        files_modified = payload["filesModified"]
        if (
            not isinstance(files_modified, list)
            or len(files_modified) > _MAX_FILES_MODIFIED_ITEMS
            or not all(
                isinstance(item, str) and 0 < len(item) <= MAX_REPORT_PATH_LEN
                for item in files_modified
            )
            or sum(len(item) for item in files_modified) > MAX_FILES_MODIFIED_LEN
        ):
            return False
    if "reportPath" in payload:
        report_path = payload["reportPath"]
        if not isinstance(report_path, str) or len(report_path) > MAX_REPORT_PATH_LEN:
            return False
    return True


def _payload_precheck(flags: dict[str, str | bool], msg_type: str) -> str:
    raw_payload = str(flags["--payload"])
    if msg_type != "worker_done":
        return "payload is only permitted for worker_done"
    if "--phase" in flags:
        return "phase not valid on worker_done"
    if any(k in flags for k in _PAYLOAD_STRUCTURED_FLAGS):
        return "cannot mix --payload with structured flags"
    if "--body" not in flags:
        return "worker_done requires --body"
    if len(raw_payload) > MAX_PAYLOAD_LEN:
        return "oversized payload"
    return ""


def _validate_send_payload(
    flags: dict[str, str | bool], binding: CheckinBinding, msg_type: str
) -> tuple[bool, str]:
    if err := _payload_precheck(flags, msg_type):
        return False, err

    try:
        payload = json.loads(
            str(flags["--payload"]), object_pairs_hook=_reject_duplicate_json_keys
        )
    except (ValueError, TypeError):
        return False, "invalid payload JSON"
    if not isinstance(payload, dict):
        return False, "payload must be a JSON object"
    if set(payload.keys()) - _ALLOWED_PAYLOAD_KEYS:
        return False, "disallowed keys in payload"
    valid = (
        bool(binding.dispatch_id)
        and bool(binding.task_id)
        and payload.get("taskId") == binding.task_id
        and payload.get("dispatchId") == binding.dispatch_id
        and payload.get("outcome") in _OUTCOMES
        and _valid_payload_optional_fields(payload)
    )
    if not valid:
        return False, "payload failed identity or outcome check"
    return True, "worker self check-in (worker_done)"


def _validate_worker_done_flags(flags: dict[str, str | bool]) -> tuple[bool, str]:
    err = ""
    if flags.get("--outcome") not in _OUTCOMES or "--body" not in flags:
        err = "worker_done requires valid outcome and body"
    elif "--phase" in flags:
        err = "phase not valid on worker_done"
    elif (
        "--files-modified" in flags
        and len(str(flags["--files-modified"])) > MAX_FILES_MODIFIED_LEN
    ):
        err = "oversized files-modified"
    elif (
        "--report-path" in flags
        and len(str(flags["--report-path"])) > MAX_REPORT_PATH_LEN
    ):
        err = "oversized report-path"
    if err:
        return False, err
    return True, "worker self check-in (worker_done)"


def _validate_send_body_flags(
    flags: dict[str, str | bool], msg_type: str
) -> tuple[bool, str]:
    if msg_type == "worker_done":
        return _validate_worker_done_flags(flags)
    if any(k in flags for k in _WORKER_DONE_ONLY_FLAGS):
        return False, "worker_done flag on non-worker_done message"
    if msg_type == "heartbeat":
        if "--phase" in flags and not _SAFE_PHASE_RE.match(str(flags["--phase"])):
            return False, "invalid heartbeat phase"
        return True, "worker self check-in (heartbeat)"
    if "--phase" in flags or "--body" not in flags:
        return False, f"{msg_type} requires --body and forbids --phase"
    return True, f"worker self check-in ({msg_type})"


def _validate_send_envelope(
    flags: dict[str, str | bool], binding: CheckinBinding
) -> str:
    msg_type = str(flags.get("--type") or "")
    subject = str(flags.get("--subject") or "")
    if flags.get("--from") != binding.worker_terminal:
        return "sender does not match bound worker terminal"
    if not _SAFE_CAP_RE.match(str(flags.get("--dispatch-capability") or "")):
        return "missing or invalid dispatch capability"
    if msg_type not in _SEND_TYPES:
        return "unsupported orchestration message type"
    if not subject or len(subject) > MAX_SUBJECT_LEN:
        return "missing or oversized subject"
    if "--body" in flags and len(str(flags["--body"])) > MAX_BODY_LEN:
        return "oversized body"
    _check_target_flags(flags, binding)
    return ""


def _validate_send(
    rest: list[tuple[str, bool]], binding: CheckinBinding
) -> tuple[bool, str]:
    flags = _parse_flags(
        rest,
        value_flags=frozenset(
            {
                "--from",
                "--dispatch-capability",
                "--type",
                "--subject",
                "--body",
                "--task-id",
                "--dispatch-id",
                "--outcome",
                "--files-modified",
                "--report-path",
                "--phase",
                "--payload",
                "--to",
                "--run",
            }
        ),
        bool_flags=frozenset({"--json"}),
    )
    err = _validate_send_envelope(flags, binding)
    if err:
        return False, err
    msg_type = str(flags["--type"])
    if "--payload" in flags:
        return _validate_send_payload(flags, binding, msg_type)
    if not binding.dispatch_id or flags.get("--task-id") != binding.task_id:
        return False, "task-id or bound dispatch-id mismatch"
    needs_dispatch = msg_type in {"heartbeat", "status", "worker_done"}
    if (needs_dispatch or "--dispatch-id" in flags) and (
        flags.get("--dispatch-id") != binding.dispatch_id
    ):
        return False, "dispatch-id mismatch"
    return _validate_send_body_flags(flags, msg_type)


def _validate_check(
    rest: list[tuple[str, bool]], binding: CheckinBinding
) -> tuple[bool, str]:
    flags = _parse_flags(
        rest,
        value_flags=frozenset(
            {"--terminal", "--run", "--ack", "--types", "--timeout-ms"}
        ),
        bool_flags=frozenset({"--unread", "--peek", "--all", "--wait", "--json"}),
    )
    if flags.get("--terminal") != binding.worker_terminal:
        return False, "terminal does not match bound worker terminal"
    _check_target_flags(flags, binding)
    if "--ack" in flags and not _SAFE_MSG_ID_RE.match(str(flags["--ack"])):
        return False, "invalid ack identifier"
    if "--types" in flags and not _SAFE_TYPES_RE.match(str(flags["--types"])):
        return False, "invalid types filter"
    if "--timeout-ms" in flags:
        _check_timeout_ms(str(flags["--timeout-ms"]))
    return True, "worker self check-in (check)"


def _validate_ask(
    rest: list[tuple[str, bool]], binding: CheckinBinding
) -> tuple[bool, str]:
    flags = _parse_flags(
        rest,
        value_flags=frozenset(
            {
                "--from",
                "--dispatch-capability",
                "--question",
                "--resume",
                "--options",
                "--timeout-ms",
                "--to",
                "--run",
            }
        ),
        bool_flags=frozenset({"--json"}),
    )
    has_q = "--question" in flags
    has_r = "--resume" in flags
    err = ""
    if flags.get("--from") != binding.worker_terminal:
        err = "sender does not match bound worker terminal"
    elif not _SAFE_CAP_RE.match(str(flags.get("--dispatch-capability") or "")):
        err = "missing or invalid dispatch capability"
    elif has_q == has_r:
        err = "ask requires exactly one of --question or --resume"
    elif has_q and len(str(flags["--question"])) > MAX_QUESTION_LEN:
        err = "oversized question"
    elif has_r and not _SAFE_MSG_ID_RE.match(str(flags["--resume"])):
        err = "invalid resume message id"
    elif "--options" in flags and len(str(flags["--options"])) > MAX_OPTIONS_LEN:
        err = "oversized options"
    if err:
        return False, err
    _check_target_flags(flags, binding)
    if "--timeout-ms" in flags:
        _check_timeout_ms(str(flags["--timeout-ms"]))
    return True, "worker self check-in (ask)"


def _validate_reply(
    rest: list[tuple[str, bool]], binding: CheckinBinding
) -> tuple[bool, str]:
    flags = _parse_flags(
        rest,
        value_flags=frozenset({"--id", "--body", "--run", "--from"}),
        bool_flags=frozenset({"--json"}),
    )
    if flags.get("--from") != binding.worker_terminal:
        return False, "sender does not match bound worker terminal"
    if not binding.run_id or flags.get("--run") != binding.run_id:
        return False, "missing or mismatched run"
    _check_target_flags(flags, binding)
    if not _SAFE_MSG_ID_RE.match(str(flags.get("--id") or "")):
        return False, "missing or invalid message id"
    body = str(flags.get("--body") or "")
    if not body or len(body) > MAX_BODY_LEN:
        return False, "missing or oversized body"
    return True, "worker self check-in (reply)"


_SUBCOMMAND_VALIDATORS = {
    "send": _validate_send,
    "check": _validate_check,
    "ask": _validate_ask,
    "reply": _validate_reply,
}


def evaluate_command(cmd: str, binding: CheckinBinding) -> tuple[bool, str]:
    """Return ``(True, reason)`` only for a valid bound Orca self-check-in."""
    try:
        tokens = tokenize_command(cmd)
        if len(tokens) < _MIN_ORCA_TOKENS:
            return False, "not an orca orchestration command"
        binary, b_quoted = tokens[0]
        group, g_quoted = tokens[1]
        subcmd, s_quoted = tokens[2]
        if b_quoted or g_quoted or s_quoted:
            return False, "quoted command or subcommand"
        if binary != "orca" or group != "orchestration":
            return False, "not an orca orchestration command"
        validator = _SUBCOMMAND_VALIDATORS.get(subcmd)
        if validator is None:
            return False, "unsupported orca orchestration subcommand"
        return validator(tokens[3:], binding)
    except (ValueError, TypeError):
        return False, "malformed or unsafe command"


def _extract_command_line(event: object) -> tuple[str | None, str]:
    err = ""
    cmd: str | None = None
    if not isinstance(event, dict):
        err = "invalid event"
    elif event.get("hookEventName") not in (None, "PreToolUse"):
        err = "not a PreToolUse event"
    else:
        call = event.get("toolCall")
        args = call.get("args") if isinstance(call, dict) else None
        if not isinstance(call, dict) or call.get("name") != "run_command":
            err = "not a run_command call"
        elif not isinstance(args, dict):
            err = "missing toolCall args"
        elif args.get("IsDaemon"):
            err = "daemon commands are not auto-approved"
        elif not isinstance(args.get("CommandLine"), str):
            err = "missing CommandLine"
        else:
            cmd = args["CommandLine"]
    return cmd, err


def decide(event: object, binding: CheckinBinding | None) -> dict[str, str]:
    """Return ``auto_approve`` only for a bound worker self check-in; else ``allow``."""
    if binding is None:
        return {"decision": "allow", "reason": "missing binding"}
    cmd, err = _extract_command_line(event)
    if cmd is None:
        return {"decision": "allow", "reason": err}
    ok, reason = evaluate_command(cmd, binding)
    return {
        "decision": "auto_approve" if ok else "allow",
        "reason": reason,
    }


def approve_hook() -> None:
    """agy PreToolUse hook entrypoint: read bounded JSON on stdin, fail closed."""
    result = {"decision": "allow", "reason": "not a bound worker check-in"}
    try:
        raw = sys.stdin.read(MAX_EVENT_BYTES + 1)
        if len(raw) <= MAX_EVENT_BYTES:
            event = json.loads(raw or "{}")
            result = decide(event, load_binding(environ={}))
        else:
            result = {"decision": "allow", "reason": "oversized PreToolUse event"}
    except Exception:  # noqa: BLE001 — must never fail non-zero (agy fails open)
        result = {"decision": "allow", "reason": "hook parse error"}
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    if sys.argv[1:] == [APPROVE_FLAG]:
        approve_hook()
    else:
        sys.stderr.write(f"usage: {SCRIPT_NAME} {APPROVE_FLAG}\n")
        sys.exit(2)
