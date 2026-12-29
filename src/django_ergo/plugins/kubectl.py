"""Kubectl plugin: run configured-cluster commands without exposing kubeconfig data.

    plugins:
      - name: kubectl
        clusters:
          cluster-name:
            kubeconfig: /mounted/kubeconfig
            namespace: default       # optional default for calls without -n/--namespace
        approve: true                # required; every kubectl_run waits for approval
        timeout: 120                 # seconds per command
        root_only: true              # only the root session gets these tools

``kubectl_read`` only permits inspection verbs (``get``, ``describe``,
``logs``, ``top``, ``events``, ``explain``, ``api-resources``, ``version`` and
``auth can-i``) without approval. ``kubectl_run`` handles every other verb,
always requires approval, and previews supported writes with server-side
dry-run before approval. Both tools require the configured cluster name and
execute an argv list with that cluster's kubeconfig.

Secret bodies are never returned: structured ``data`` and ``stringData`` fields
are redacted from every command result, and ``get secret`` rejects custom output
formats that could select a value.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import time
from typing import TYPE_CHECKING
from typing import Any

from django_ergo.bots.plugins import BotPlugin
from django_ergo.bots.tools import BotTool
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.bots.tools import bot_tool
from django_ergo.conversation.context import TextContextSource
from django_ergo.conversation.toolkit import ApprovalPreview
from django_ergo.plugins._common import trim
from django_ergo.protected_env import scrubbed_env

if TYPE_CHECKING:
    from collections.abc import Callable

    from django_ergo.bots.tools import ToolContext
    from django_ergo.bots.workers import WorkerContext
    from django_ergo.conversation.context import ContextSource
    from django_ergo.conversation.toolkit import Toolkit

MAX_OUTPUT_CHARS = 40_000
MAX_PREVIEW_CHARS = 3_000
K8S_JOB_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
K8S_JOB_NAME_MAX = 253
K8S_NAMESPACE_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
K8S_NAMESPACE_MAX = 63
DEFAULT_WATCH_POLL_SECONDS = 60
MIN_WATCH_POLL_SECONDS = 15
MAX_WATCH_POLL_SECONDS = 600
DEFAULT_WATCH_TIMEOUT_MINUTES = 180
MIN_WATCH_TIMEOUT_MINUTES = 1
MAX_WATCH_TIMEOUT_MINUTES = 360
DEFAULT_WATCH_TAIL_LOG_LINES = 40
MAX_WATCH_TAIL_LOG_LINES = 200
MAX_WATCH_LOG_CHARS = 4_000
MAX_WATCH_CONSECUTIVE_ERRORS = 5
MAX_WATCH_NOT_FOUND_POLLS = 2
MAX_ACTIVE_JOB_WATCHES = 5
READ_ONLY_VERBS = {
    "get",
    "describe",
    "logs",
    "top",
    "events",
    "explain",
    "api-resources",
    "version",
}
DENIED_FLAGS = {
    "--as",
    "--as-group",
    "--as-uid",
    "--as-user-extra",
    "--cache-dir",
    "--certificate-authority",
    "--client-certificate",
    "--client-key",
    "--cluster",
    "--context",
    "--disable-compression",
    "--insecure-skip-tls-verify",
    "--kubeconfig",
    "--password",
    "--proxy-url",
    "--request-timeout",
    "--server",
    "--tls-server-name",
    "--token",
    "--user",
    "--username",
    "-s",
}
# Short global flags kubectl accepts with the value packed on (``-shttps://x``).
DENIED_SHORT_FLAGS = ("-s",)
DENIED_READ_FLAGS = {"--raw"}
NAMESPACE_FLAGS = {"--namespace", "-n"}
ALL_NAMESPACES_FLAGS = {"--all-namespaces", "-A"}
SECRET_DATA_KEYS = {"data", "stringdata"}
DATA_KEY_LINE = re.compile(
    r"^(?P<indent>\s*)(?P<list>-\s+)?(?P<key>['\"]?(?:data|stringData)['\"]?)\s*:"
)
SENSITIVE_VALUE_KEYS = SECRET_DATA_KEYS | {
    "apikey",
    "authorization",
    "clientcertificate",
    "clientcertificatedata",
    "clientkey",
    "clientkeydata",
    "credential",
    "credentials",
    "password",
    "secret",
    "token",
}
SENSITIVE_KEY_LINE = re.compile(
    r"^(?P<indent>\s*)(?P<list>-\s+)?(?P<key>['\"]?(?:api[_-]?key|authorization|"
    r"client[_-]?(?:certificate|key)(?:[_-]?data)?|credentials?|password|secret|"
    r"token)['\"]?)\s*:",
    re.IGNORECASE,
)
# The key may be part of a longer env-style name (``DB_PASSWORD``, ``API_TOKEN``,
# ``DJANGO_SECRET_KEY``): ``_`` is a word character, so a bare ``\b`` misses them.
CREDENTIAL_VALUE = re.compile(
    r"(?im)\b(?P<key>(?:\w+?[_-])?(?:api[_-]?key|authorization|client[_-]?"
    r"(?:certificate|key)(?:[_-]?data)?|credentials?|password|secret|token)"
    r"(?:[_-]\w+)?)\s*(?P<separator>[:=])"
    r"\s*(?:Bearer\s+)?[^\s,;]+"
)
PREVIEW_VERBS = {
    "apply",
    "patch",
    "delete",
    "scale",
    "rollout",
    "label",
    "annotate",
    "create",
}
UNPREVIEWABLE_ROLLOUTS = {"restart", "status", "undo"}

ARGS_SCHEMA = {
    "cluster": {
        "type": "string",
        "description": "Configured cluster name from this bot's kubectl plugin settings",
    },
    "args": {
        "type": "array",
        "items": {"type": "string"},
        "description": 'Arguments after kubectl, for example ["get", "pods"]',
    },
}


def trim_preview(text: str) -> str:
    """Bound previews even after trim adds its omission marker."""
    return trim(text, MAX_PREVIEW_CHARS - 100)


def command_of(args: list[str]) -> tuple[str, ...]:
    """Return an exact kubectl command, never interpreting aliases or packed args."""
    if not args or args[0].startswith("-"):
        return ()
    if args[0] == "auth" and len(args) > 1 and not args[1].startswith("-"):
        return "auth", args[1]
    return (args[0],)


def is_read_only(args: list[str]) -> bool:
    """Whether ``args`` is one of the intentionally small inspection command set."""
    command = command_of(args)
    return command in {(verb,) for verb in READ_ONLY_VERBS} or command == (
        "auth",
        "can-i",
    )


def _flag_name(arg: str) -> str:
    return arg.split("=", 1)[0]


def _has_flag(args: list[str], flags: set[str]) -> bool:
    return any(_flag_name(arg) in flags or arg in flags for arg in args)


def _has_packed_short_flag(args: list[str], flags: tuple[str, ...]) -> bool:
    """A short flag, alone or with its value packed on, before any ``--``."""
    own = args[: args.index("--")] if "--" in args else args
    return any(
        arg.startswith(flag) and not arg.startswith("--")
        for arg in own
        for flag in flags
    )


def _has_namespace(args: list[str]) -> bool:
    return _has_flag(args, NAMESPACE_FLAGS | ALL_NAMESPACES_FLAGS) or any(
        arg.startswith("-n") and arg != "-n" for arg in args
    )


def _secret_resource(token: str) -> bool:
    """Recognize singular, plural and group-qualified Secret resource spellings."""
    for resource_token in token.lower().split(","):
        resource = resource_token.split("/", 1)[0].split(".", 1)[0]
        if resource in {"secret", "secrets"}:
            return True
    return False


def _reads_secret(args: list[str]) -> bool:
    return command_of(args) == ("get",) and any(
        not arg.startswith("-") and _secret_resource(arg) for arg in args[1:]
    )


def _secret_output_is_safe(args: list[str]) -> bool:
    """Only kubectl's no-body table/name formats are allowed for ``get secret``."""
    for index, arg in enumerate(args):
        name = _flag_name(arg)
        if name in {"--template", "--custom-columns"}:
            return False
        if name not in {"-o", "--output"} and not arg.startswith("-o"):
            continue
        if name in {"-o", "--output"}:
            if "=" in arg:
                value = arg.split("=", 1)[1]
            elif index + 1 < len(args):
                value = args[index + 1]
            else:
                return False
        else:
            value = arg[2:]
            if value.startswith("="):
                value = value[1:]
        if value.lower() not in {"name", "wide"}:
            return False
    return True


def _get_can_flatten_output(args: list[str]) -> bool:
    """Whether a get formatter could extract a Secret value without its data key."""
    for index, arg in enumerate(args):
        name = _flag_name(arg)
        if name in {"--template", "--custom-columns"}:
            return True
        if name not in {"-o", "--output"} and not arg.startswith("-o"):
            continue
        if name in {"-o", "--output"}:
            value = (
                arg.split("=", 1)[1]
                if "=" in arg
                else args[index + 1]
                if index + 1 < len(args)
                else ""
            )
        else:
            value = arg[2:].lstrip("=")
        if value.lower().startswith(
            ("jsonpath", "go-template", "template", "custom-columns")
        ):
            return True
    return False


def _redact_data(value: Any) -> Any:
    if isinstance(value, list):
        return [_redact_data(item) for item in value]
    if isinstance(value, dict):
        return {
            key: "[REDACTED]"
            if str(key).replace("-", "").replace("_", "").lower()
            in SENSITIVE_VALUE_KEYS
            else _redact_data(item)
            for key, item in value.items()
        }
    return value


def _redact_yaml_data(text: str) -> str:
    """Remove indented YAML data blocks without requiring a YAML dependency."""
    output: list[str] = []
    data_indent: int | None = None
    for line in text.splitlines(keepends=True):
        indent = len(line) - len(line.lstrip(" \t"))
        if data_indent is not None:
            if line.strip() and indent <= data_indent:
                data_indent = None
            else:
                continue
        match = DATA_KEY_LINE.match(line) or SENSITIVE_KEY_LINE.match(line)
        if match:
            output.append(
                f"{match.group('indent')}{match.group('list') or ''}{match.group('key')}: [REDACTED]\n"
            )
            data_indent = len(match.group("indent"))
        else:
            output.append(line)
    return "".join(output)


def redact_secret_data(text: str) -> str:
    """Redact Secret bodies and credential-shaped values from command output."""
    try:
        value = json.loads(text)
    except ValueError:
        clean = _redact_yaml_data(text)
    else:
        clean = json.dumps(
            _redact_data(value), separators=(",", ":"), ensure_ascii=False
        )
    return CREDENTIAL_VALUE.sub(
        lambda match: f"{match.group('key')}{match.group('separator')}[REDACTED]",
        clean,
    )


class KubectlPlugin(BotPlugin):
    name = "kubectl"
    description = (
        "Inspect configured Kubernetes clusters and run approved kubectl changes"
    )

    def delegate_unapproved_exec(self) -> bool:
        return not getattr(self, "approve", True)

    def on_load(self) -> None:
        configured = self.config.get("clusters")
        if not isinstance(configured, dict) or not configured:
            msg = "kubectl requires a non-empty clusters mapping"
            raise ValueError(msg)
        self.clusters: dict[str, dict[str, str]] = {}
        for name, value in configured.items():
            if not isinstance(name, str) or not name or not isinstance(value, dict):
                msg = "each kubectl cluster must have a name and mapping configuration"
                raise ValueError(msg)
            kubeconfig = value.get("kubeconfig")
            namespace = value.get("namespace", "")
            if not isinstance(kubeconfig, str) or not kubeconfig:
                msg = "each kubectl cluster requires a kubeconfig path"
                raise ValueError(msg)
            if not isinstance(namespace, str):
                msg = "kubectl cluster namespace must be a string"
                raise TypeError(msg)
            self.clusters[name] = {"kubeconfig": kubeconfig, "namespace": namespace}
        self.executable = str(self.config.get("executable") or "kubectl")
        if not bool(self.config.get("approve", True)):
            msg = "kubectl requires approve: true; cluster writes always need approval."
            raise ValueError(msg)
        self.approve = True
        self.root_only = bool(self.config.get("root_only", True))
        self.timeout = int(self.config.get("timeout", 120))

    def _cluster(self, cluster: str) -> dict[str, str]:
        try:
            return self.clusters[cluster]
        except KeyError as exc:
            msg = "That cluster is not configured for this bot."
            raise ValueError(msg) from exc

    def argv(self, cluster: str, args: list[str]) -> list[str]:
        if (
            not isinstance(args, list)
            or not args
            or not all(isinstance(arg, str) for arg in args)
        ):
            msg = 'Give kubectl arguments as a non-empty list, e.g. ["get", "pods"].'
            raise ValueError(msg)
        if any(not arg or "\x00" in arg for arg in args):
            msg = "kubectl arguments must be non-empty strings without NUL bytes."
            raise ValueError(msg)
        if _has_flag(args, DENIED_FLAGS) or _has_packed_short_flag(
            args, DENIED_SHORT_FLAGS
        ):
            msg = "This bot pins kubeconfig and identity to the selected configured cluster."
            raise ValueError(msg)
        selected = self._cluster(cluster)
        argv = [self.executable, *args, "--kubeconfig", selected["kubeconfig"]]
        if selected["namespace"] and not _has_namespace(args):
            argv.extend(["--namespace", selected["namespace"]])
        return argv

    def _run_argv_raw(self, argv: list[str]) -> tuple[int | None, str, str]:
        try:
            proc = subprocess.run(  # noqa: S603 -- argv list, no shell
                argv,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                stdin=subprocess.DEVNULL,
                check=False,
                env=scrubbed_env(),
            )
        except FileNotFoundError:
            return (
                None,
                "",
                f"The kubectl CLI ({self.executable}) is not installed on this host.",
            )
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout or ""
            err = exc.stderr or ""
            if isinstance(out, bytes):
                out = out.decode(errors="replace")
            if isinstance(err, bytes):
                err = err.decode(errors="replace")
            return None, out, f"Timed out after {self.timeout}s.\n{err}".strip()
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    def _run_argv(self, argv: list[str]) -> tuple[int | None, str]:
        code, stdout, stderr = self._run_argv_raw(argv)
        return code, redact_secret_data((stdout + stderr).strip())

    def execute(self, cluster: str, args: list[str]) -> str:
        if command_of(args) == ("get",) and _get_can_flatten_output(args):
            return "kubectl get does not permit output formats that can extract field values."
        if _reads_secret(args) and not _secret_output_is_safe(args):
            return "Secret reads do not permit custom output formats; use the default table or -o name."
        code, output = self._run_argv(self.argv(cluster, args))
        if code is None:
            return trim(output, MAX_OUTPUT_CHARS)
        return trim(f"Exit {code}\n{output or '(no output)'}", MAX_OUTPUT_CHARS)

    def _preview_skip_reason(self, args: list[str]) -> str | None:
        command = command_of(args)
        if command == ("exec",):
            return (
                "kubectl exec can change a container but has no cluster-state preview."
            )
        if command == ("rollout",):
            action = next((arg for arg in args[1:] if not arg.startswith("-")), "")
            if action in UNPREVIEWABLE_ROLLOUTS:
                return f"kubectl rollout {action} does not support a safe preview."
        if command not in {(verb,) for verb in PREVIEW_VERBS}:
            name = " ".join(command) or "this command"
            return f"kubectl {name} has no supported server-side preview."
        return None

    def preview(self, cluster: str, args: list[str]) -> ApprovalPreview:
        """Run read-only server validation before this tool call can be approved."""
        self._cluster(cluster)
        reason = self._preview_skip_reason(args)
        if reason:
            return ApprovalPreview(f"Preview skipped: {reason}")
        try:
            dry_run_argv = self.argv(cluster, [*args, "--dry-run=server"])
        except ValueError:
            return ApprovalPreview(
                "Preview failed before approval; the command arguments are invalid.",
                is_error=True,
            )
        code, output = self._run_argv(dry_run_argv)
        report = f"Server-side dry-run (exit {code if code is not None else 'error'}):\n{output or '(no output)'}"
        if code != 0:
            return ApprovalPreview(
                trim_preview(f"Preview failed; the command will not run.\n{report}"),
                is_error=True,
            )
        reports = [report]
        if command_of(args) in {("apply",), ("patch",)}:
            diff_args = ["diff", *args[1:]]
            try:
                diff_argv = self.argv(cluster, diff_args)
            except ValueError:
                return ApprovalPreview(
                    "Preview failed before approval; the diff arguments are invalid.",
                    is_error=True,
                )
            diff_code, diff_output = self._run_argv(diff_argv)
            diff_report = (
                f"kubectl diff (exit {diff_code if diff_code is not None else 'error'}):\n"
                f"{diff_output or '(no output)'}"
            )
            if diff_code is None or diff_code > 1:
                return ApprovalPreview(
                    trim_preview(
                        f"Preview failed; the command will not run.\n{report}\n\n{diff_report}"
                    ),
                    is_error=True,
                )
            reports.append(diff_report)
        return ApprovalPreview(trim_preview("\n\n".join(reports)))

    def read(self, cluster: str, args: list[str]) -> str:
        self._cluster(cluster)
        if not is_read_only(args) or _has_flag(args, DENIED_READ_FLAGS):
            return "kubectl_read only permits configured read-only verbs; use kubectl_run for other commands."
        return self.execute(cluster, args)

    def run(self, cluster: str, args: list[str]) -> str:
        self._cluster(cluster)
        if is_read_only(args):
            return "Use kubectl_read for read-only commands."
        return self.execute(cluster, args)

    def worker_functions(self) -> dict[str, Callable]:
        return {"watch_job": self.watch_job}

    def _validate_watch_args(  # noqa: PLR0913
        self,
        cluster: str,
        job: str,
        namespace: str = "",
        poll_seconds: int = DEFAULT_WATCH_POLL_SECONDS,
        timeout_minutes: int = DEFAULT_WATCH_TIMEOUT_MINUTES,
        tail_log_lines: int = DEFAULT_WATCH_TAIL_LOG_LINES,
    ) -> tuple[str, str, str, int, int, int]:
        selected = self._cluster(cluster)
        job_name = (job or "").strip() if isinstance(job, str) else ""
        if (
            not job_name
            or len(job_name) > K8S_JOB_NAME_MAX
            or not K8S_JOB_NAME_RE.match(job_name)
        ):
            msg = (
                "job must be a valid Kubernetes Job name "
                "(lowercase alphanumeric, '-' or '.'; no flags or resource prefixes)."
            )
            raise ValueError(msg)
        ns = (namespace or "").strip() if isinstance(namespace, str) else ""
        if ns and (len(ns) > K8S_NAMESPACE_MAX or not K8S_NAMESPACE_RE.match(ns)):
            msg = (
                "namespace must be a valid Kubernetes namespace label "
                "(lowercase alphanumeric or '-', up to 63 chars)."
            )
            raise ValueError(msg)
        effective_ns = ns or selected["namespace"]
        if (
            isinstance(poll_seconds, bool)
            or not isinstance(poll_seconds, int | float)
            or not math.isfinite(poll_seconds)
            or not MIN_WATCH_POLL_SECONDS <= poll_seconds <= MAX_WATCH_POLL_SECONDS
        ):
            msg = (
                f"poll_seconds must be between {MIN_WATCH_POLL_SECONDS} "
                f"and {MAX_WATCH_POLL_SECONDS} seconds."
            )
            raise ValueError(msg)
        if (
            isinstance(timeout_minutes, bool)
            or not isinstance(timeout_minutes, int | float)
            or not math.isfinite(timeout_minutes)
            or not MIN_WATCH_TIMEOUT_MINUTES
            <= timeout_minutes
            <= MAX_WATCH_TIMEOUT_MINUTES
        ):
            msg = (
                f"timeout_minutes must be between {MIN_WATCH_TIMEOUT_MINUTES} "
                f"and {MAX_WATCH_TIMEOUT_MINUTES} minutes."
            )
            raise ValueError(msg)
        if (
            isinstance(tail_log_lines, bool)
            or not isinstance(tail_log_lines, int)
            or not 0 <= tail_log_lines <= MAX_WATCH_TAIL_LOG_LINES
        ):
            msg = (
                f"tail_log_lines must be an integer between 0 and "
                f"{MAX_WATCH_TAIL_LOG_LINES}."
            )
            raise ValueError(msg)
        return (
            cluster,
            job_name,
            effective_ns,
            int(poll_seconds),
            int(timeout_minutes),
            tail_log_lines,
        )

    def start_watch_job(  # noqa: PLR0913
        self,
        ctx: ToolContext,
        cluster: str,
        job: str,
        namespace: str = "",
        poll_seconds: int = DEFAULT_WATCH_POLL_SECONDS,
        timeout_minutes: int = DEFAULT_WATCH_TIMEOUT_MINUTES,
        tail_log_lines: int = DEFAULT_WATCH_TAIL_LOG_LINES,
    ) -> dict[str, Any]:
        """Start a bounded, read-only background worker watching one K8s Job."""
        from django_ergo.conversation.models import Worker
        from django_ergo.conversation.models import WorkerStatus

        (
            cluster,
            job_name,
            effective_ns,
            poll_s,
            timeout_m,
            tail_lines,
        ) = self._validate_watch_args(
            cluster,
            job,
            namespace=namespace,
            poll_seconds=poll_seconds,
            timeout_minutes=timeout_minutes,
            tail_log_lines=tail_log_lines,
        )
        if ctx.session is None or ctx.workers is None:
            msg = "ergo_watch_k8s_job requires an active chat session with workers."
            raise ValueError(msg)
        active = list(
            Worker.objects.filter(
                session=ctx.session,
                function="kubectl:watch_job",
                status__in=[WorkerStatus.QUEUED, WorkerStatus.RUNNING],
            )
        )
        for existing in active:
            existing_args = existing.args or {}
            if (
                existing_args.get("cluster") == cluster
                and (existing_args.get("namespace") or "") == effective_ns
                and existing_args.get("job") == job_name
            ):
                return {
                    "worker_id": str(existing.pk),
                    "already_watching": True,
                    "cluster": cluster,
                    "namespace": effective_ns,
                    "job": job_name,
                    "note": (
                        f"Already watching job {job_name} in worker {existing.pk}. "
                        "Wait for its completion message or cancel it with ergo_worker_cancel."
                    ),
                }
        if len(active) >= MAX_ACTIVE_JOB_WATCHES:
            msg = (
                f"At most {MAX_ACTIVE_JOB_WATCHES} concurrent Kubernetes job watches "
                "are allowed per chat; cancel one with ergo_worker_cancel first."
            )
            raise ValueError(msg)
        ns_label = f"{effective_ns}/" if effective_ns else ""
        worker = ctx.workers.start(
            "kubectl:watch_job",
            title=f"Watch K8s job {cluster}:{ns_label}{job_name}"[:200],
            cluster=cluster,
            job=job_name,
            namespace=effective_ns,
            poll_seconds=poll_s,
            timeout_minutes=timeout_m,
            tail_log_lines=tail_lines,
        )
        return {
            "worker_id": str(worker.pk),
            "cluster": cluster,
            "namespace": effective_ns,
            "job": job_name,
            "poll_seconds": poll_s,
            "timeout_minutes": timeout_m,
            "note": (
                "Watching Kubernetes job in the background (read-only, zero LLM turns "
                "while waiting). You will receive one notification when the job "
                "succeeds, fails, errors, or times out. Do not chain ergo_wake_later "
                "turns to poll it; cancel with ergo_worker_cancel if no longer needed."
            ),
        }

    def _fetch_job_logs_tail(
        self, cluster: str, job_name: str, namespace: str, tail_log_lines: int
    ) -> str:
        if tail_log_lines <= 0:
            return ""
        args = ["logs", f"job/{job_name}", f"--tail={tail_log_lines}"]
        if namespace:
            args.extend(["-n", namespace])
        code, output = self._run_argv(self.argv(cluster, args))
        if not output:
            return ""
        prefix = "" if code == 0 else f"(logs exit {code}) "
        return trim(f"{prefix}{output}", MAX_WATCH_LOG_CHARS)

    @staticmethod
    def _extract_job_status(
        parsed: dict[str, Any],
    ) -> tuple[dict[str, Any], str, str, str]:
        status_obj = (
            parsed.get("status") if isinstance(parsed.get("status"), dict) else {}
        )
        conditions = (
            status_obj.get("conditions")
            if isinstance(status_obj.get("conditions"), list)
            else []
        )
        summary = {
            "active": int(status_obj.get("active") or 0),
            "succeeded": int(status_obj.get("succeeded") or 0),
            "failed": int(status_obj.get("failed") or 0),
            "start_time": status_obj.get("startTime"),
            "completion_time": status_obj.get("completionTime"),
        }
        for cond in conditions:
            if not isinstance(cond, dict):
                continue
            if str(cond.get("status", "")).lower() != "true":
                continue
            ctype = str(cond.get("type", ""))
            if ctype in ("Complete", "Failed"):
                terminal = "succeeded" if ctype == "Complete" else "failed"
                reason = redact_secret_data(str(cond.get("reason") or ""))
                message = redact_secret_data(str(cond.get("message") or ""))
                return summary, terminal, reason, message
        return summary, "", "", ""

    def watch_job(  # noqa: PLR0913
        self,
        ctx: WorkerContext,
        cluster: str,
        job: str,
        namespace: str = "",
        poll_seconds: int = DEFAULT_WATCH_POLL_SECONDS,
        timeout_minutes: int = DEFAULT_WATCH_TIMEOUT_MINUTES,
        tail_log_lines: int = DEFAULT_WATCH_TAIL_LOG_LINES,
    ) -> Any:
        """Read-only background poller for one Kubernetes Job with hard time & poll caps."""
        (
            cluster,
            job_name,
            effective_ns,
            poll_s,
            timeout_m,
            tail_lines,
        ) = self._validate_watch_args(
            cluster,
            job,
            namespace=namespace,
            poll_seconds=poll_seconds,
            timeout_minutes=timeout_minutes,
            tail_log_lines=tail_log_lines,
        )
        if ctx.stopping:
            return {
                "status": "cancelled",
                "cluster": cluster,
                "namespace": effective_ns,
                "job": job_name,
            }

        now = time.time()
        started_ts = float(ctx.state.setdefault("started_ts", now))
        deadline_ts = float(
            ctx.state.setdefault("deadline_ts", started_ts + timeout_m * 60)
        )
        polls = int(ctx.state.get("polls", 0)) + 1
        ctx.state["polls"] = polls
        max_polls = max(1, math.ceil((timeout_m * 60) / poll_s) + 1)
        elapsed = max(0.0, now - started_ts)

        args = ["get", "job", job_name, "-o", "json"]
        if effective_ns:
            args.extend(["-n", effective_ns])
        code, raw_stdout, raw_stderr = self._run_argv_raw(self.argv(cluster, args))
        output = redact_secret_data((raw_stdout + raw_stderr).strip())

        parsed: dict[str, Any] | None = None
        if code == 0:
            try:
                loaded = json.loads(raw_stdout)
                if isinstance(loaded, dict):
                    parsed = loaded
            except ValueError:
                parsed = None

        if parsed is None:
            return self._handle_watch_error(
                ctx,
                cluster=cluster,
                namespace=effective_ns,
                job_name=job_name,
                code=code,
                output=output,
                now=now,
                deadline_ts=deadline_ts,
                elapsed=elapsed,
                polls=polls,
                max_polls=max_polls,
                poll_s=poll_s,
            )

        ctx.state["consecutive_errors"] = 0
        ctx.state["not_found_count"] = 0
        summary, terminal_status, cond_reason, cond_message = self._extract_job_status(
            parsed
        )
        ctx.state["last_status"] = summary

        if terminal_status:
            logs_tail = self._fetch_job_logs_tail(
                cluster, job_name, effective_ns, tail_lines
            )
            return {
                "status": terminal_status,
                "cluster": cluster,
                "namespace": effective_ns,
                "job": job_name,
                **summary,
                "condition_reason": cond_reason,
                "condition_message": trim(cond_message, 1000),
                "elapsed_seconds": round(elapsed, 1),
                "polls": polls,
                **({"logs_tail": logs_tail} if logs_tail else {}),
            }

        if now >= deadline_ts or polls >= max_polls:
            logs_tail = self._fetch_job_logs_tail(
                cluster, job_name, effective_ns, tail_lines
            )
            return {
                "status": "timed_out",
                "cluster": cluster,
                "namespace": effective_ns,
                "job": job_name,
                **summary,
                "elapsed_seconds": round(elapsed, 1),
                "polls": polls,
                **({"logs_tail": logs_tail} if logs_tail else {}),
            }

        elapsed_min = round(elapsed / 60, 1)
        progress = (
            f"Job {job_name}: active={summary['active']}, "
            f"succeeded={summary['succeeded']}, failed={summary['failed']} "
            f"({elapsed_min}m/{timeout_m}m)"
        )
        next_wait = min(float(poll_s), max(1.0, deadline_ts - now))
        return ctx.again(next_wait, progress)

    def _handle_watch_error(  # noqa: PLR0913
        self,
        ctx: WorkerContext,
        *,
        cluster: str,
        namespace: str,
        job_name: str,
        code: int | None,
        output: str,
        now: float,
        deadline_ts: float,
        elapsed: float,
        polls: int,
        max_polls: int,
        poll_s: int,
    ) -> Any:
        lower_out = (output or "").lower()
        is_not_found = "notfound" in lower_out or "not found" in lower_out
        consecutive_errors = int(ctx.state.get("consecutive_errors", 0)) + 1
        ctx.state["consecutive_errors"] = consecutive_errors
        if is_not_found:
            not_found = int(ctx.state.get("not_found_count", 0)) + 1
            ctx.state["not_found_count"] = not_found
            if not_found >= MAX_WATCH_NOT_FOUND_POLLS:
                return {
                    "status": "not_found",
                    "cluster": cluster,
                    "namespace": namespace,
                    "job": job_name,
                    "error": trim(output or "Job not found", 1000),
                    "elapsed_seconds": round(elapsed, 1),
                    "polls": polls,
                }
        if consecutive_errors >= MAX_WATCH_CONSECUTIVE_ERRORS:
            return {
                "status": "error",
                "cluster": cluster,
                "namespace": namespace,
                "job": job_name,
                "error": trim(output or f"kubectl exited {code}", 1000),
                "elapsed_seconds": round(elapsed, 1),
                "polls": polls,
            }
        if now >= deadline_ts or polls >= max_polls:
            return {
                "status": "timed_out",
                "cluster": cluster,
                "namespace": namespace,
                "job": job_name,
                "last_error": trim(output or f"kubectl exited {code}", 1000),
                "last_status": ctx.state.get("last_status"),
                "elapsed_seconds": round(elapsed, 1),
                "polls": polls,
            }
        next_wait = min(float(poll_s), max(1.0, deadline_ts - now))
        return ctx.again(
            next_wait,
            f"Job {job_name}: transient kubectl error ({consecutive_errors}/{MAX_WATCH_CONSECUTIVE_ERRORS})",
        )

    def toolkits(self, ctx: ToolContext) -> list[Toolkit]:
        if not self._applies(ctx):
            return []
        return [FunctionToolkit(self._tools(), ctx)]

    def context_sources(self, ctx: ToolContext, message: str) -> list[ContextSource]:
        if not self._applies(ctx):
            return []
        return [
            TextContextSource(
                "Kubernetes",
                "kubectl_read can inspect only the configured clusters "
                f"({', '.join(self.clusters)}). Use ergo_watch_k8s_job to monitor "
                "long-running Kubernetes Jobs in the background (read-only, bounded "
                "up to 6h, zero LLM turns while waiting) instead of chaining "
                "ergo_wake_later turns. kubectl_run changes a selected cluster "
                "only after individual approval. Supported changes get a bounded, "
                "redacted server-side preview before approval; unsupported commands "
                "explicitly say why preview was skipped. Pass arguments as a list, "
                "never a shell command. Secret data is never returned.",
            )
        ]

    def _tools(self) -> list[BotTool]:
        plugin = self

        @bot_tool(
            name="kubectl_read",
            # Native MAX_OUTPUT_CHARS = 40,000 middle-preserving trim.
            max_output_bytes=None,
            description=(
                "Run a read-only kubectl command against one configured cluster: get, describe, logs, "
                "top, events, explain, api-resources, version, or auth can-i. Secret body output is blocked."
            ),
            parameters=ARGS_SCHEMA,
            required=["cluster", "args"],
        )
        def read(cluster: str, args: list[str]) -> str:
            return plugin.read(cluster, args)

        @bot_tool(
            name="kubectl_run",
            # Native MAX_OUTPUT_CHARS = 40,000 middle-preserving trim.
            max_output_bytes=None,
            description=(
                "Run a non-read-only kubectl command against one configured cluster. "
                "Each call requires approval; apply, patch, delete, scale, rollout, "
                "label, annotate, and create show a server-side preview first."
            ),
            parameters=ARGS_SCHEMA,
            required=["cluster", "args"],
            requires_approval=True,
            approval_preview=plugin.preview,
        )
        def run(cluster: str, args: list[str]) -> str:
            return plugin.run(cluster, args)

        @bot_tool(
            name="ergo_watch_k8s_job",
            description=(
                "Watch a long-running Kubernetes Job in the background (read-only) "
                "until it completes, fails, errors, or reaches timeout_minutes "
                f"({MIN_WATCH_TIMEOUT_MINUTES}-{MAX_WATCH_TIMEOUT_MINUTES}, default "
                f"{DEFAULT_WATCH_TIMEOUT_MINUTES}). Uses a background worker with "
                "zero LLM turns while waiting and notifies this chat once done; "
                "prefer this over chaining ergo_wake_later for K8s jobs."
            ),
            parameters={
                "cluster": {
                    "type": "string",
                    "description": "Configured cluster name from this bot's kubectl plugin settings",
                },
                "job": {
                    "type": "string",
                    "description": "Kubernetes Job name (RFC-1123 name, e.g. storytime-render-ep01)",
                },
                "namespace": {
                    "type": "string",
                    "description": "Kubernetes namespace (defaults to the cluster's configured namespace)",
                },
                "poll_seconds": {
                    "type": "integer",
                    "description": f"Seconds between read-only checks ({MIN_WATCH_POLL_SECONDS}-{MAX_WATCH_POLL_SECONDS}, default {DEFAULT_WATCH_POLL_SECONDS})",
                },
                "timeout_minutes": {
                    "type": "integer",
                    "description": f"Hard watch deadline in minutes ({MIN_WATCH_TIMEOUT_MINUTES}-{MAX_WATCH_TIMEOUT_MINUTES}, default {DEFAULT_WATCH_TIMEOUT_MINUTES})",
                },
                "tail_log_lines": {
                    "type": "integer",
                    "description": f"Tail of redacted job pod logs to include on completion/failure/timeout (0-{MAX_WATCH_TAIL_LOG_LINES}, default {DEFAULT_WATCH_TAIL_LOG_LINES})",
                },
            },
            required=["cluster", "job"],
            takes_context=True,
        )
        def watch_k8s_job(  # noqa: PLR0913
            ctx: ToolContext,
            cluster: str,
            job: str,
            namespace: str = "",
            poll_seconds: int = DEFAULT_WATCH_POLL_SECONDS,
            timeout_minutes: int = DEFAULT_WATCH_TIMEOUT_MINUTES,
            tail_log_lines: int = DEFAULT_WATCH_TAIL_LOG_LINES,
        ) -> dict[str, Any]:
            return plugin.start_watch_job(
                ctx,
                cluster=cluster,
                job=job,
                namespace=namespace,
                poll_seconds=poll_seconds,
                timeout_minutes=timeout_minutes,
                tail_log_lines=tail_log_lines,
            )

        return [read.__bot_tool__, run.__bot_tool__, watch_k8s_job.__bot_tool__]
