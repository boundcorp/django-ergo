"""Fail-closed Orca launch journal with fenced pre-dispatch recovery.

An interrupted worker-start may have had external effects and is never replayed.
Recovery is permitted only for:
- an already-known dispatch receipt (watcher registration only), or
- a synchronously terminated pre-dispatch failure (``status='recovery_needed'``
  at a phase strictly before ``worker_start``) whose existing Orca task is
  authoritatively verified ready with no dispatch.

New starts and recovery attempts are fenced at every effect boundary by an
attempt lease checked under a PostgreSQL row lock (``select_for_update``), and
pass a durable ``--retry-request`` ID to Orca ``worker-start``.
"""

from __future__ import annotations

import json
import posixpath
import re
import time
from contextlib import contextmanager
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import replace
from hashlib import sha256
from uuid import UUID
from uuid import uuid4

from django.db import transaction

from django_ergo.conversation.models import AgentLaunch

MAX_KEY_LENGTH = 200
REUSE_LIVENESS_SECONDS = 300
# Orca dispatch statuses after which Orca no longer runs the dispatch (mirrors
# plugins.orca.SETTLED; bots must not import plugins at module level).
SETTLED_DISPATCH = ("completed", "failed", "cancelled", "abandoned")
# Phases strictly after task-create returned a task_id and strictly before
# worker_start committed. Any earlier phase lacks a fenceable Orca task; any
# later phase may have invoked worker-start and must fail closed.
RECOVERABLE_PREDISPATCH_PHASES = frozenset({"task_verification", "agy_starting"})
_FENCED_EFFECT_PHASES = frozenset({"task_create", "agy_starting", "worker_start"})
SETTLED_NO_EFFECT_STATUS = "settled_no_effect"
# Phases strictly at or before launch_prepared, all provably before
# OrcaPlugin.dispatch() creates an Orca task:
# - "": pre-checkpoint row created in launch() before execute() (agent_launches.py:1069-1085, 580)
# - "worktree_create": scoped path before `worktree create` (plugins/orca.py:1916-1920)
# - "worktree_created": scoped path before scope_metadata / _launch_agent (plugins/orca.py:1942)
# - "launch_prepared": _launch_agent before trust seeding, chat tools, and dispatch() (plugins/orca.py:2141-2152, 2164)
PRE_TASK_PHASES = frozenset(
    {"", "worktree_create", "worktree_created", "launch_prepared"}
)
# Orca error codes that deterministically prove Orca rejected the request before
# creating a dispatch or running a worker (mirrors plugins.orca._SAFE_PRE_DISPATCH_ORCA_ERRORS;
# bots must not import plugins at module level).
SAFE_PRE_DISPATCH_WORKER_ERROR_CODES = frozenset(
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


class LaunchFencedError(ValueError):
    """Raised when a stale launch or recovery attempt lost row ownership."""


class PredispatchBlockedError(ValueError):
    """Raised when authoritative Orca state proves pre-dispatch recovery is unsafe."""


# What Orca must show for a failed agy terminal before anything replaces it.
AGY_STOPPED = frozenset({"exited", "gone"})
# Terminal preview evidence of surviving shell jobs / SIGHUPed descendants.
DESCENDANT_WARNING_RE = re.compile(
    r"(?i)(?:jobs?\s+sighuped|sighuped|\[\d+\]\s+[+-]?\s*running|still\s+running)"
)


def has_descendant_warning(preview: str) -> bool:
    """True when terminal output suggests surviving or SIGHUPed child jobs."""
    return bool(preview and DESCENDANT_WARNING_RE.search(str(preview)))


class AgyStartError(ValueError):
    """agy never became ready, so no task was sent. ``terminal`` is the one Ergo
    started and ``outcome`` what Orca showed of it after the stop."""

    def __init__(self, message: str, *, terminal: str = "", outcome: str = "unknown"):
        super().__init__(message)
        self.terminal = terminal
        self.outcome = outcome


@dataclass(frozen=True)
class ProviderFallback:
    """Explicit authorized subscription provider change for pre-dispatch recovery."""

    agent: str = ""
    model: str = ""
    effort: str = ""
    tier: str = ""
    reason: str = ""
    authorized_by: str = ""

    @property
    def active(self) -> bool:
        return bool(self.agent or self.model or self.effort or self.tier)


@dataclass(frozen=True)
class _ActiveLaunch:
    intent_id: UUID
    attempt_id: str
    worker_start_request_id: str
    # True only when the journal existed before this call (same-key retry or
    # recovery). A journal created by this very call is not prior lineage.
    preexisting: bool = False


@dataclass(frozen=True)
class _RecoveryContext:
    orig_spec: object
    effective_spec: object
    fallback: ProviderFallback | None = None
    fallback_entry: dict | None = None
    exclude_agents: frozenset[str] = frozenset()
    exclude_reason: str = ""


_current: ContextVar[_ActiveLaunch | None] = ContextVar("agent_launch", default=None)
# The pre-existing journal an explicit recovery is validating a fallback for,
# before it claims the journal (dry-run admission runs outside ``_current``).
_continuing: ContextVar[UUID | None] = ContextVar("agent_continuing", default=None)
_launch_outcome: ContextVar[dict | None] = ContextVar(
    "agent_launch_outcome", default=None
)


@contextmanager
def capture_launch_outcome():
    """Capture the authoritative locked transaction outcome of a launch/recovery."""
    outcome: dict = {}
    token = _launch_outcome.set(outcome)
    try:
        yield outcome
    finally:
        _launch_outcome.reset(token)


def _set_launch_outcome(
    *,
    fresh_launch: bool,
    idempotent_receipt: bool,
    recovered: bool = False,
    reused: bool = False,
) -> None:
    target = _launch_outcome.get()
    if target is not None:
        target.clear()
        target.update(
            {
                "fresh_launch": fresh_launch,
                "idempotent_receipt": idempotent_receipt,
                "recovered": recovered,
                "reused": reused,
            }
        )


def require_admitted_selection(agent: str, model: str, effort: str) -> None:
    """Internal launch methods cannot silently use a native CLI's defaults."""
    active = _current.get()
    if active is None:
        msg = "Launch through agents.start with a journaled subscription route"
        raise LaunchFencedError(msg)
    with transaction.atomic():
        intent = _lock_owned(active.intent_id, active.attempt_id, forbid_dispatch=True)
        state = intent.watch_state or {}
        receipt = state.get("dispatch_receipt") or {}
        selected = receipt.get("selected") or {}
        # Scoped native managers strip only the namespace, after admission.
        expected = selected.get("model", "")
        if agent in {"codex", "claude"}:
            expected = expected.partition("/")[2] or expected
        admitted = (
            model.partition("/")[2] or model if agent in {"codex", "claude"} else model
        )
        if receipt.get("guard_outcome") != "admitted" or (
            selected.get("agent"),
            expected,
            selected.get("effort"),
        ) != (agent, admitted, effort):
            msg = "Launch selection differs from the admitted journal route"
            raise LaunchFencedError(msg)


def preexisting_lineage(key: str) -> AgentLaunch | None:
    """The same-task journal this call continues, if it existed before the call.

    A fresh launch key creates its journal before routing runs, so the mere
    existence of a row for ``key`` proves nothing: only a journal claimed by a
    same-key retry or recovery counts as prior same-task lineage.
    """
    if not key:
        return None
    active = _current.get()
    if active is not None and active.preexisting:
        return AgentLaunch.objects.filter(pk=active.intent_id, key=key).first()
    continuing = _continuing.get()
    if active is None and continuing is not None:
        return AgentLaunch.objects.filter(pk=continuing, key=key).first()
    return None


def _legacy_pin_compat(spec, intent: AgentLaunch):
    """A GPT pin journaled before selection reasons existed recovers as itself.

    The stored request (and its hash) stays untouched; only the in-memory spec
    used for re-admission states that it continues its own original journal.
    """
    from django_ergo.bots.agents import explicit_gpt

    if spec.selection_kind or not explicit_gpt(spec.agent, spec.model):
        return spec
    return replace(
        spec,
        selection_kind="continuation",
        selection_reason=(
            f"recovery of launch journal {intent.key} admitted before explicit "
            "GPT selection reasons were required"
        ),
    )


def require_admitted_route(spec) -> None:
    require_admitted_selection(spec.agent, spec.model, spec.effort)


def _normalize_reuse_workspace(spec, manager, intent, original, request):
    # Workspace aliases do not change the task, but must resolve to the exact
    # original checkout. Never compare only repository prefixes.
    if request["spec"].get("workspace") != original.get("workspace"):
        resolved, _ = manager.plugin.resolved_worktree(spec.workspace)
        prior = (intent.handle or {}).get("worktree")
        if not prior:
            prior, _ = manager.plugin.resolved_worktree(original.get("workspace", ""))
        if same_worktree(resolved, prior):
            request["spec"]["workspace"] = original["workspace"]


def reuse_worker(ctx, spec, manager):
    """Reuse means keep the existing dispatch and context; never send a new task.

    Callers can send scoped continuation guidance using the existing instruction
    protocol. Reuse never grants authority or interrupts a running writer.
    """
    if manager.name != "orca":
        msg = "Worker reuse requires the Orca launch journal"
        raise ValueError(msg)
    intent = AgentLaunch.objects.filter(
        worker_id=spec.reuse_worker_id, session=ctx.session, bot_name=ctx.bot.name
    ).first()
    if intent is None:
        msg = "Reuse worker has no same-chat task identity"
        raise ValueError(msg)
    original = dict((intent.request or {}).get("spec") or {})
    candidate = replace(spec, reuse_worker_id="", launch_key=intent.key)
    request, _ = _build_request(ctx, candidate, manager, intent.key)
    # Old journal rows may predate these optional fields.
    for key in ("selection_kind", "selection_reason", "reuse_worker_id"):
        original.setdefault(key, "")
        request["spec"].setdefault(key, "")
    _normalize_reuse_workspace(spec, manager, intent, original, request)
    if request["spec"] != original or request["scope"] != intent.request.get("scope"):
        msg = "Reuse requires the exact same task, worktree, capability, pin and scope"
        raise ValueError(msg)
    worker = intent.worker
    handle = intent.handle or {}
    if not worker.active or not handle.get("dispatch"):
        msg = "Reuse worker is settled or lacks a dispatch"
        raise ValueError(msg)
    # The manager owns its CLI's dialects (``--full`` on current Orca).
    shown = manager.plugin.worker_show_full(handle["dispatch"])
    _epoch = manager.plugin.epoch
    dispatch = shown.get("dispatch") or {}
    observed = shown.get("observation") or {}
    remote_worker = shown.get("worker") or {}
    projection = shown.get("projection") or {}
    liveness = projection.get("liveness") or {}
    # Current supported full output uses camelCase; older hosts expose DB names.
    checked = (
        _epoch(liveness.get("observedAt"))
        or _epoch((projection.get("evidence") or {}).get("lastObservedAt"))
        or _epoch(dispatch.get("last_heartbeat_at"))
    )
    workspace = (
        remote_worker.get("worktreeId")
        or remote_worker.get("worktree_id")
        or (projection.get("workspace") or {}).get("id")
    )
    if (
        dispatch.get("id") != handle["dispatch"]
        or (dispatch.get("taskId") or dispatch.get("task_id")) != handle.get("task")
        or (dispatch.get("runId") or dispatch.get("run_id") or projection.get("runId"))
        != handle.get("run")
        or dispatch.get("status") not in {"running", "dispatched", "accepted"}
        or not same_worktree(workspace, handle.get("worktree"))
        or (
            liveness.get("verdict") != "live"
            and observed.get("status") not in {"alive", "running", "live"}
        )
        or checked is None
        or not 0 <= time.time() - checked <= REUSE_LIVENESS_SECONDS
    ):
        msg = "Reuse refused: stale or mismatched dispatch/task/run/worktree/liveness evidence"
        raise ValueError(msg)
    # Lock again after the read so a completed local watcher cannot be reused.
    with transaction.atomic():
        row = AgentLaunch.objects.select_for_update().get(pk=intent.pk)
        if row.worker_id != worker.pk or row.handle != intent.handle:
            msg = "Reuse ownership changed during liveness verification"
            raise LaunchFencedError(msg)
        worker.refresh_from_db()
        if not worker.active:
            msg = "Reuse worker settled during verification"
            raise LaunchFencedError(msg)
        evidence = dict(row.evidence or {})
        evidence["reuse"] = {
            "worker_id": str(worker.pk),
            "dispatch": handle["dispatch"],
            "checked_at": time.time(),
            "outcome": "same_task_live",
            "context_delivery": "existing instruction protocol required for new guidance",
        }
        row.evidence = evidence
        row.save(update_fields=["evidence", "updated_at"])
    _set_launch_outcome(
        fresh_launch=False, idempotent_receipt=True, recovered=False, reused=True
    )
    return worker


def record_routing_failure(receipt):
    active = _current.get()
    if active is not None:
        with transaction.atomic():
            intent = _lock_owned(
                active.intent_id, active.attempt_id, forbid_dispatch=True
            )
            intent.evidence = {**(intent.evidence or {}), "routing_failure": receipt}
            intent.save(update_fields=["evidence", "updated_at"])


def current_worker_start_request_id() -> str:
    """The durable Orca worker-start --retry-request ID for the active attempt."""
    active = _current.get()
    return active.worker_start_request_id if active is not None else ""


def _lock_owned(
    intent_id: UUID, attempt_id: str, *, forbid_dispatch: bool = False
) -> AgentLaunch:
    """Lock the journal row and verify this exact attempt still owns it."""
    intent = AgentLaunch.objects.select_for_update().get(pk=intent_id)
    if intent.worker_id is not None:
        msg = "Launch already has a registered watcher; caller fenced"
        raise LaunchFencedError(msg)
    if intent.status not in {"launching", "recovering"}:
        msg = f"Launch status is {intent.status!r}; caller fenced"
        raise LaunchFencedError(msg)
    if (intent.evidence or {}).get("active_attempt_id") != attempt_id:
        msg = "Launch attempt ownership changed; caller fenced"
        raise LaunchFencedError(msg)
    if forbid_dispatch and (intent.handle or {}).get("dispatch"):
        msg = "Launch already has a recorded dispatch; caller fenced"
        raise LaunchFencedError(msg)
    return intent


def assert_owned(*, forbid_dispatch: bool = False) -> None:
    """Verify the active attempt still owns its journal row under row lock."""
    active = _current.get()
    if active is None:
        return
    with transaction.atomic():
        _lock_owned(
            active.intent_id,
            active.attempt_id,
            forbid_dispatch=forbid_dispatch,
        )


def checkpoint(phase: str, *, handle: dict | None = None, **evidence) -> None:
    """Commit known identities under row lock before the next operation can fail."""
    active = _current.get()
    if active is None:
        return
    with transaction.atomic():
        intent = _lock_owned(
            active.intent_id,
            active.attempt_id,
            forbid_dispatch=phase in _FENCED_EFFECT_PHASES,
        )
        intent.evidence = {**(intent.evidence or {}), **evidence, "phase": phase}
        if handle:
            intent.handle = {**(intent.handle or {}), **handle}
        intent.save(update_fields=["evidence", "handle", "updated_at"])


def prepare(state: dict, title: str) -> None:
    active = _current.get()
    if active is None:
        return
    with transaction.atomic():
        intent = _lock_owned(active.intent_id, active.attempt_id)
        intent.watch_state = dict(state)
        intent.watch_title = title
        intent.save(update_fields=["watch_state", "watch_title", "updated_at"])


def record_agy_terminal(handle: str, model: str, effort: str) -> None:
    """Persist Orca's terminal-creation receipt before any later operation."""
    active = _current.get()
    if active is None:
        return
    from django_ergo.bots.routing import agy_launch_receipt

    with transaction.atomic():
        intent = _lock_owned(active.intent_id, active.attempt_id, forbid_dispatch=True)
        state = dict(intent.watch_state or {})
        receipt = dict(state.get("dispatch_receipt") or {})
        receipt.update(agy_launch_receipt(model, effort))
        state["dispatch_receipt"] = receipt
        intent.watch_state = state
        intent.handle = {**(intent.handle or {}), "agy_terminal": handle}
        intent.save(update_fields=["watch_state", "handle", "updated_at"])


def record_agy_terminal_stopped(terminal: str, outcome: str) -> None:
    """Journal a stopped agy terminal on the active launch; drop handle only once stopped."""
    active = _current.get()
    if active is None or not terminal:
        return
    with transaction.atomic():
        intent = _lock_owned(active.intent_id, active.attempt_id, forbid_dispatch=True)
        evidence = dict(intent.evidence or {})
        _record_agy_outcome(intent, evidence, terminal, outcome)
        intent.evidence = evidence
        intent.save(update_fields=["evidence", "handle", "updated_at"])


def sync_selected_state(agent: str, model: str, effort: str) -> None:
    """Persist normalized selected agent/model/effort into watch_state before worker-start."""
    active = _current.get()
    if active is None:
        return
    with transaction.atomic():
        intent = _lock_owned(active.intent_id, active.attempt_id)
        state = dict(intent.watch_state or {})
        state.update(agent=agent, model=model, effort=effort)
        receipt = dict(state.get("dispatch_receipt") or {})
        receipt["selected"] = {"agent": agent, "model": model, "effort": effort}
        state["dispatch_receipt"] = receipt
        intent.watch_state = state
        intent.save(update_fields=["watch_state", "updated_at"])


def register(ctx, handle: dict, state: dict, title: str):
    active = _current.get()
    if active is None:
        return None
    # Persist the receipt separately under row lock: a failed registration
    # transaction cannot roll it back. A crashed caller can replay without
    # calling manager.start. If a peer already attached the watcher for this
    # exact dispatch after worker_response committed, return it idempotently.
    with transaction.atomic():
        intent = AgentLaunch.objects.select_for_update().get(pk=active.intent_id)
        if intent.worker_id is not None:
            if (intent.handle or {}).get("dispatch") == handle.get("dispatch"):
                _set_launch_outcome(
                    fresh_launch=False, idempotent_receipt=True, recovered=False
                )
                return intent.worker
            msg = "Launch already has a registered watcher for a different dispatch"
            raise LaunchFencedError(msg)
        if intent.status not in {"launching", "recovering"}:
            msg = f"Launch status is {intent.status!r}; caller fenced"
            raise LaunchFencedError(msg)
        if (intent.evidence or {}).get("active_attempt_id") != active.attempt_id:
            msg = "Launch attempt ownership changed; caller fenced"
            raise LaunchFencedError(msg)
        was_recovery = intent.status == "recovering"
        intent.handle = {**(intent.handle or {}), **handle}
        intent.watch_state = dict(state)
        intent.watch_title = title
        intent.status = "watch_needed"
        evidence = dict(intent.evidence or {})
        evidence.pop("active_attempt_id", None)
        evidence["last_registered_attempt_id"] = active.attempt_id
        intent.evidence = evidence
        intent.save(
            update_fields=[
                "handle",
                "watch_state",
                "watch_title",
                "status",
                "evidence",
                "updated_at",
            ]
        )
    return _watch(ctx, active.intent_id, fresh_launch=True, recovered=was_recovery)


def _watch(
    ctx,
    intent_id: UUID,
    *,
    fresh_launch: bool = False,
    recovered: bool = False,
):
    with transaction.atomic():
        intent = AgentLaunch.objects.select_for_update().get(pk=intent_id)
        if intent.worker_id:
            if intent.status != "watching":
                intent.status = "watching"
                intent.save(update_fields=["status", "updated_at"])
            _set_launch_outcome(
                fresh_launch=False, idempotent_receipt=True, recovered=False
            )
            return intent.worker
        if not (intent.handle or {}).get("dispatch"):
            msg = "Launch has no known dispatch; operator reconciliation required"
            raise ValueError(msg)
        worker = ctx.workers.start(
            "agent:orca",
            title=intent.watch_title or "Recovered Orca launch",
            state=intent.watch_state,
            handle=intent.handle,
        )
        intent.worker = worker
        intent.status = "watching"
        evidence = dict(intent.evidence or {})
        evidence.pop("active_attempt_id", None)
        intent.evidence = evidence
        intent.save(update_fields=["worker", "status", "evidence", "updated_at"])
        _set_launch_outcome(
            fresh_launch=fresh_launch,
            idempotent_receipt=not fresh_launch,
            recovered=recovered,
        )
    return worker


def _approval_ref(ctx) -> dict:
    return {
        field: str(value)
        for field, value in (ctx.approval_decision or {}).items()
        if field in {"id", "actor_id", "call_id", "tool_use_id"}
    }


def _build_request(ctx, spec, manager, key: str) -> tuple[dict, str]:
    from django_ergo.bots.agents import authority_reference
    from django_ergo.bots.agents import superseded_worker_reference

    # Revalidate original chat and authenticated reference on every recovery.
    if str(getattr(ctx.user, "pk", "")) != str(ctx.session.user_id):
        msg = "Agent launch requires this chat's owner context"
        raise ValueError(msg)
    authority = authority_reference(ctx, spec.authority_message_id)
    superseded_worker_reference(ctx, spec.supersedes_worker_id)
    if len(key) > MAX_KEY_LENGTH:
        msg = "launch_key exceeds 200 characters"
        raise ValueError(msg)
    request = {
        "spec": asdict(spec),
        "owner": str(ctx.session.user_id),
        "authority": authority,
        "manager": manager.name,
        "session": str(ctx.session.pk),
        # Bind the admission configuration as well as the caller's workspace.
        "scope": {
            "environment": manager.plugin.environment,
            "repositories": manager.plugin.scoped_repositories,
            "agents": list(manager.agents),
            "files_host": manager.plugin.files_host,
            "executable": manager.plugin.executable,
        },
    }
    # New optional metadata must not change the digest of pre-existing journals
    # when omitted; same-key retry and startup recovery retain their old identity.
    for optional in ("selection_kind", "selection_reason", "reuse_worker_id"):
        if not request["spec"].get(optional):
            request["spec"].pop(optional, None)
    request["spec"]["launch_key"] = key
    digest = sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    return request, digest


def _can_recover_predispatch(intent: AgentLaunch, manager) -> bool:
    """True only when durable launch state proves pre-dispatch termination.

    ``status='recovery_needed'`` is written solely inside the synchronous
    exception handler after an attempt's execution stack has unwound.
    Combined with a phase strictly prior to ``worker_start`` and complete
    recorded Orca task identities, this establishes no prior worker-start
    was issued by that caller. In-flight or abruptly crashed attempts stay
    ``launching``/``recovering`` and fail closed.
    """
    handle = intent.handle or {}
    evidence = intent.evidence or {}
    return (
        intent.status == "recovery_needed"
        and intent.worker_id is None
        and not handle.get("dispatch")
        and evidence.get("phase") in RECOVERABLE_PREDISPATCH_PHASES
        and bool(
            handle.get("task")
            and handle.get("run")
            and handle.get("mailbox")
            and handle.get("worktree")
            and evidence.get("external_spec_hash")
        )
        and callable(getattr(manager, "recover_predispatch", None))
    )


def _claim_existing(
    intent_id: UUID,
    expected_digest: str,
    manager,
    *,
    fallback_entry: dict | None = None,
) -> tuple[str, AgentLaunch | object, _ActiveLaunch | None]:
    """Atomically resolve or claim an existing AgentLaunch under row lock."""
    _settle_agy_terminal(intent_id, expected_digest, manager)
    with transaction.atomic(durable=True):
        intent = AgentLaunch.objects.select_for_update().get(pk=intent_id)
        if intent.spec_hash != expected_digest:
            msg = "launch_key already binds a different spec or authorization scope"
            raise ValueError(msg)
        if intent.worker_id:
            return "worker", intent.worker, None
        if (intent.handle or {}).get("dispatch"):
            return "watch", intent, None
        if not _can_recover_predispatch(intent, manager) or (intent.handle or {}).get(
            "agy_terminal"
        ):
            raise ValueError(_blocked(intent))
        if _is_auto_fallback(fallback_entry) and _auto_fell_back(intent):
            raise ValueError(_blocked(intent))
        attempt_id = str(uuid4())
        evidence = dict(intent.evidence or {})
        attempt_seq = int(evidence.get("attempt_seq") or 1) + 1
        request_id = f"ergo-ws-{intent.pk.hex[:12]}-{attempt_seq}-{uuid4().hex[:8]}"
        evidence["active_attempt_id"] = attempt_id
        evidence["attempt_seq"] = attempt_seq
        evidence["worker_start_request_id"] = request_id
        evidence["recovery_prior_phase"] = evidence.get("phase", "")
        evidence["recovery_started_at"] = time.time()
        evidence.pop("auto_fallback_refusal", None)
        if fallback_entry is not None:
            fallbacks = list(evidence.get("provider_fallbacks") or [])
            fallbacks.append(
                {
                    **fallback_entry,
                    "attempt_id": attempt_id,
                    "attempt_seq": attempt_seq,
                }
            )
            evidence["provider_fallbacks"] = fallbacks
        intent.status = "recovering"
        intent.evidence = evidence
        intent.save(update_fields=["status", "evidence", "updated_at"])
        return (
            "recover",
            intent,
            _ActiveLaunch(intent.pk, attempt_id, request_id, preexisting=True),
        )


def _mark_attempt_failed(active: _ActiveLaunch, exc: Exception) -> AgentLaunch:
    """Release attempt ownership on synchronous failure without clobbering peers."""
    with transaction.atomic():
        intent = AgentLaunch.objects.select_for_update().get(pk=active.intent_id)
        if intent.worker_id:
            return intent
        evidence = dict(intent.evidence or {})
        owns_active = evidence.get("active_attempt_id") == active.attempt_id
        owns_watch_reg = (
            intent.status == "watch_needed"
            and evidence.get("last_registered_attempt_id") == active.attempt_id
        )
        if owns_active or owns_watch_reg:
            phase = evidence.get("phase", "")
            if not phase and isinstance(exc, ValueError):
                evidence["admission_refusal"] = str(exc)[:600]
            terminated = list(evidence.get("terminated_attempts") or [])
            attempt = {
                "attempt_id": active.attempt_id,
                "phase": phase,
                "error_type": type(exc).__name__,
                "terminated_at": time.time(),
            }
            terminated.append(attempt)
            evidence["terminated_attempts"] = terminated
            if isinstance(exc, AgyStartError) and exc.terminal:
                attempt["agy_terminal"] = exc.terminal
                attempt["agy_terminal_outcome"] = exc.outcome
                _record_agy_outcome(intent, evidence, exc.terminal, exc.outcome)
            evidence.pop("active_attempt_id", None)
            if isinstance(exc, PredispatchBlockedError):
                evidence["phase"] = "recovery_blocked"
                evidence["recovery_blocker"] = str(exc)[:400]
            intent.evidence = evidence
            intent.status = "recovery_needed"
            intent.save(update_fields=["status", "evidence", "handle", "updated_at"])
        return intent


def _cleanup_failed_attempt(
    manager, active: _ActiveLaunch, intent: AgentLaunch
) -> None:
    """Best-effort cleanup of per-worker hook/MCP files on failed launch.

    Runs only when this attempt owned the failed row and never recorded a
    dispatch; ``detach_worker_chat_tools`` checks the worktree owner marker
    under flock so a successor is never clobbered.
    """
    handle = intent.handle or {}
    if intent.worker_id is not None or handle.get("dispatch"):
        return
    terminated = (intent.evidence or {}).get("terminated_attempts") or []
    if not terminated or terminated[-1].get("attempt_id") != active.attempt_id:
        return
    detach = getattr(getattr(manager, "plugin", None), "detach_worker_chat_tools", None)
    if not callable(detach):
        return
    with suppress(Exception):
        detach(handle)


def _record_agy_outcome(intent, evidence: dict, terminal: str, outcome: str) -> None:
    """Journal a failed agy terminal; drop its handle only once it has stopped."""
    abandoned = [
        item
        for item in (evidence.get("abandoned_agy_terminals") or [])
        if item.get("terminal") != terminal
    ]
    abandoned.append({"terminal": terminal, "outcome": outcome, "at": time.time()})
    evidence["abandoned_agy_terminals"] = abandoned
    handle = dict(intent.handle or {})
    if outcome in AGY_STOPPED:
        handle.pop("agy_terminal", None)
    else:
        handle["agy_terminal"] = terminal
    intent.handle = handle


def _settle_agy_terminal(intent_id: UUID, expected_digest: str, manager) -> None:
    """Before a recovery claim, stop the earlier attempt's agy terminal and
    refuse the claim unless Orca shows it stopped."""
    intent = AgentLaunch.objects.get(pk=intent_id)
    terminal = (intent.handle or {}).get("agy_terminal")
    if (
        not terminal
        or intent.spec_hash != expected_digest
        or not _can_recover_predispatch(intent, manager)
    ):
        return
    manager.plugin.stop_agy_terminal(terminal)
    outcome = manager.plugin.confirm_agy_terminal_stopped(terminal)
    with transaction.atomic():
        intent = AgentLaunch.objects.select_for_update().get(pk=intent_id)
        if (intent.handle or {}).get("agy_terminal") != terminal:
            return
        evidence = dict(intent.evidence or {})
        _record_agy_outcome(intent, evidence, terminal, outcome)
        intent.evidence = evidence
        intent.save(update_fields=["evidence", "handle", "updated_at"])
    if outcome not in AGY_STOPPED:
        msg = (
            f"agy terminal {terminal} is not confirmed stopped ({outcome}); "
            f"no second worker was started. {_blocked(intent)}"
        )
        raise ValueError(msg)


def _finalize_existing(ctx, disposition: str, target):
    if disposition == "worker":
        # Registration may have committed before a notification/publish
        # callback failed. Requeue the existing row, never create a new one.
        from django_ergo.bots.workers import schedule

        _set_launch_outcome(
            fresh_launch=False, idempotent_receipt=True, recovered=False
        )
        schedule(target, 0)
        return target
    if disposition == "watch":
        return _watch(ctx, target.pk, fresh_launch=False, recovered=True)
    msg = f"Unexpected launch disposition: {disposition!r}"
    raise ValueError(msg)


def _build_fallback_candidate(orig_spec, fallback: ProviderFallback):
    """Apply only explicit fallback overrides while preserving other choices."""
    if fallback.tier and fallback.model:
        msg = "Specify either tier or model for provider fallback, not both"
        raise ValueError(msg)
    if fallback.tier:
        return replace(
            orig_spec,
            agent=fallback.agent,
            model="",
            effort=fallback.effort,
            tier=fallback.tier,
            confinement=None,
            selection_kind="continuation",
            selection_reason=fallback.reason,
        )
    if fallback.agent or fallback.model:
        switching_agent = bool(fallback.agent and fallback.agent != orig_spec.agent)
        return replace(
            orig_spec,
            agent=fallback.agent or orig_spec.agent,
            model=fallback.model
            if fallback.model
            else ("" if switching_agent else orig_spec.model),
            effort=fallback.effort
            if fallback.effort
            else ("" if switching_agent or fallback.model else orig_spec.effort),
            tier="",
            confinement=None,
            selection_kind="continuation",
            selection_reason=fallback.reason,
        )
    return replace(
        orig_spec,
        effort=fallback.effort,
        confinement=None,
        selection_kind="continuation",
        selection_reason=fallback.reason,
    )


def _prepare_fallback(ctx, orig_spec, manager, fallback: ProviderFallback):
    """Validate an explicit subscription-only fallback without DB side effects."""
    from django_ergo.bots.agents import resolve_launch_route

    if not fallback.reason.strip():
        msg = "Authorized provider fallback requires an explicit reason"
        raise ValueError(msg)
    candidate = _build_fallback_candidate(orig_spec, fallback)
    # Subscription-only dry-run validation before claiming row lock: record_pick=False
    # ensures blocked or losing concurrent calls write zero RouteDecision rows.
    resolve_launch_route(
        ctx, candidate, manager, allow_metered=False, record_pick=False
    )
    entry = {
        "from": {
            "agent": orig_spec.agent,
            "model": orig_spec.model,
            "effort": orig_spec.effort,
            "tier": orig_spec.tier,
        },
        "to": {
            "agent": candidate.agent,
            "model": candidate.model,
            "effort": candidate.effort,
            "tier": candidate.tier,
        },
        "billing_mode": "subscription",
        "reason": fallback.reason.strip()[:300],
        "authorized_by": fallback.authorized_by or str(ctx.user.pk),
        "approval_reference": _approval_ref(ctx),
        "at": time.time(),
    }
    return candidate, entry


def _selected_provider(receipt: dict) -> str:
    selected = receipt.get("selected") or {}
    for candidate in (receipt.get("selection") or {}).get("candidates") or []:
        if candidate.get("agent") == selected.get("agent") and candidate.get(
            "model"
        ) == selected.get("model"):
            return str(candidate.get("provider") or "")
    return ""


def _is_auto_fallback(entry) -> bool:
    return isinstance(entry, dict) and entry.get("kind") == "agy_starting_auto_fallback"


def _auto_fell_back(intent: AgentLaunch) -> bool:
    """One journal falls back automatically once."""
    fallbacks = (intent.evidence or {}).get("provider_fallbacks") or ()
    return any(_is_auto_fallback(item) for item in fallbacks)


def _should_auto_fallback_agy(
    intent: AgentLaunch, orig_spec, manager, exc: Exception
) -> bool:
    if not isinstance(exc, AgyStartError):
        return False
    if orig_spec.agent or orig_spec.model:
        return False
    evidence = intent.evidence or {}
    if evidence.get("phase") != "agy_starting":
        return False
    if _auto_fell_back(intent) or not _can_recover_predispatch(intent, manager):
        return False
    if exc.outcome not in AGY_STOPPED:
        refusal = f"agy terminal {exc.terminal} is not confirmed stopped"
        _record_auto_fallback_refusal(intent.pk, ValueError(refusal))
        return False
    return True


def _record_auto_fallback_refusal(intent_id: UUID, refusal_exc: Exception) -> None:
    with transaction.atomic():
        intent = AgentLaunch.objects.select_for_update().get(pk=intent_id)
        if intent.worker_id is None and intent.status == "recovery_needed":
            intent.evidence = {
                **(intent.evidence or {}),
                "auto_fallback_refusal": str(refusal_exc)[:600],
            }
            intent.save(update_fields=["evidence", "updated_at"])


def _auto_fallback_agy_recovery(
    ctx,
    intent: AgentLaunch,
    orig_spec,
    manager,
    failed_exc: Exception,
):
    from django_ergo.bots.agents import resolve_launch_route

    prior_state = intent.watch_state or {}
    prior_receipt = prior_state.get("dispatch_receipt") or {}
    prior_selected = dict(prior_receipt.get("selected") or {})
    prior_provider = _selected_provider(prior_receipt)
    prior_terminated = (intent.evidence or {}).get("terminated_attempts") or []
    prior_attempt = prior_terminated[-1] if prior_terminated else {}
    exclude_agents = frozenset({"antigravity"})
    exclude_reason = "agy_starting readiness failure"

    dry_spec = replace(orig_spec, confinement=None)
    token = _continuing.set(intent.pk)
    try:
        _, _, dry_state, _ = resolve_launch_route(
            ctx,
            dry_spec,
            manager,
            allow_metered=False,
            record_pick=False,
            exclude_agents=exclude_agents,
            exclude_reason=exclude_reason,
        )
    except Exception as refusal_exc:
        _record_auto_fallback_refusal(intent.pk, refusal_exc)
        msg = (
            f"{failed_exc}; automatic subscription fallback refused "
            f"(excluded antigravity): {refusal_exc}. {_blocked(intent)}"
        )
        raise ValueError(msg) from refusal_exc
    finally:
        _continuing.reset(token)

    dry_receipt = dry_state.get("dispatch_receipt") or {}
    dry_selected = dict(dry_receipt.get("selected") or {})
    tier = orig_spec.tier or "medium"
    fallback_entry = {
        "kind": "agy_starting_auto_fallback",
        "billing_mode": "subscription",
        "reason": "agy_starting readiness failure; automatic subscription fallback within same capability tier",
        "excluded_route": {
            "agent": prior_selected.get("agent", "antigravity"),
            "model": prior_selected.get("model", ""),
            "provider": prior_provider,
            "phase": "agy_starting",
        },
        "original_failure": {
            "phase": "agy_starting",
            "error_type": type(failed_exc).__name__,
            "message": str(failed_exc)[:400],
            "attempt_id": prior_attempt.get("attempt_id", ""),
            "attempt_seq": int((intent.evidence or {}).get("attempt_seq") or 1),
        },
        "from": {
            "agent": prior_selected.get("agent", "antigravity"),
            "model": prior_selected.get("model", ""),
            "effort": prior_selected.get("effort", ""),
            "tier": tier,
            "provider": prior_provider,
        },
        "to": {
            "agent": dry_selected.get("agent", ""),
            "model": dry_selected.get("model", ""),
            "effort": dry_selected.get("effort", ""),
            "tier": tier,
            "provider": _selected_provider(dry_receipt),
        },
        "fallback_selection": {
            "agent": dry_selected.get("agent", ""),
            "model": dry_selected.get("model", ""),
            "effort": dry_selected.get("effort", ""),
            "tier": tier,
            "provider": _selected_provider(dry_receipt),
        },
        "at": time.time(),
    }
    try:
        disposition, target, active = _claim_existing(
            intent.pk,
            intent.spec_hash,
            manager,
            fallback_entry=fallback_entry,
        )
        if disposition != "recover":
            return _finalize_existing(ctx, disposition, target)
        return _run_recovery(
            ctx,
            target,
            active,
            manager,
            _RecoveryContext(
                orig_spec=orig_spec,
                effective_spec=replace(orig_spec, confinement=None),
                fallback_entry=fallback_entry,
                exclude_agents=exclude_agents,
                exclude_reason=exclude_reason,
            ),
        )
    except ValueError as exc:
        msg = f"{failed_exc}; automatic subscription fallback also failed: {exc}"
        raise ValueError(msg) from exc


def _record_fallback_route(active: _ActiveLaunch, selection: dict) -> None:
    """Replace the dry-run route in the journal with the one actually picked."""
    with transaction.atomic():
        intent = _lock_owned(active.intent_id, active.attempt_id)
        evidence = dict(intent.evidence or {})
        evidence["provider_fallbacks"] = [
            {**item, "to": selection, "fallback_selection": selection}
            if item.get("attempt_id") == active.attempt_id
            else item
            for item in (evidence.get("provider_fallbacks") or [])
        ]
        intent.evidence = evidence
        intent.save(update_fields=["evidence", "updated_at"])


def _run_recovery(
    ctx,
    intent: AgentLaunch,
    active: _ActiveLaunch,
    manager,
    plan: _RecoveryContext,
):
    from django_ergo.bots.agents import resolve_launch_route

    token = _current.set(active)
    failed_exc: Exception | None = None
    try:
        if plan.fallback is not None and plan.fallback.active:
            effective_spec = _build_fallback_candidate(plan.orig_spec, plan.fallback)
        elif plan.exclude_agents:
            effective_spec = replace(plan.orig_spec, confinement=None)
        else:
            effective_spec = _legacy_pin_compat(
                replace(plan.orig_spec, confinement=None), intent
            )
        resolved: dict = {}

        def on_verified() -> None:
            # Record route telemetry and persist watch_state ONLY after
            # verify_predispatch succeeds and ownership is re-checked.
            authority, supersedes, state, title = resolve_launch_route(
                ctx,
                effective_spec,
                manager,
                allow_metered=False,
                record_pick=True,
                exclude_agents=plan.exclude_agents,
                exclude_reason=plan.exclude_reason,
            )
            if plan.fallback_entry is not None:
                fallback_payload = {
                    **plan.fallback_entry,
                    "attempt_id": active.attempt_id,
                    "attempt_seq": int((intent.evidence or {}).get("attempt_seq") or 1),
                }
                if plan.fallback_entry.get("kind") == "agy_starting_auto_fallback":
                    receipt = state.get("dispatch_receipt") or {}
                    selected = dict(receipt.get("selected") or {})
                    sel_provider = _selected_provider(receipt)
                    tier = plan.orig_spec.tier or "medium"
                    selection_info = {
                        "agent": selected.get("agent", ""),
                        "model": selected.get("model", ""),
                        "effort": selected.get("effort", ""),
                        "tier": tier,
                        "provider": sel_provider,
                    }
                    fallback_payload["to"] = selection_info
                    fallback_payload["fallback_selection"] = selection_info
                    _record_fallback_route(active, selection_info)
                state = {
                    **state,
                    "dispatch_receipt": {
                        **(state.get("dispatch_receipt") or {}),
                        "provider_fallback": fallback_payload,
                    },
                }
            prepare(state, title)
            resolved.update(
                authority=authority,
                supersedes=supersedes,
                state=state,
                title=title,
            )

        handle = manager.recover_predispatch(
            ctx,
            plan.orig_spec,
            effective_spec,
            intent,
            on_verified=on_verified,
        )
        state = resolved["state"]
        authority = resolved["authority"]
        supersedes = resolved["supersedes"]
        if effective_spec.confinement:
            handle["confinement"] = effective_spec.confinement
        state.update(
            agent=effective_spec.agent,
            model=effective_spec.model,
            effort=effective_spec.effort,
        )
        state["dispatch_receipt"]["selected"] = {
            key: state[key] for key in ("agent", "model", "effort")
        }
        launch_receipt = handle.pop("launch_receipt", None)
        if isinstance(launch_receipt, dict):
            from django_ergo.bots.routing import LAUNCH_RECEIPT_KEYS

            state["dispatch_receipt"].update(
                {
                    key: launch_receipt[key]
                    for key in LAUNCH_RECEIPT_KEYS
                    if key in launch_receipt
                }
            )
        handle.update(
            {
                key: value
                for key, value in (
                    ("authority", authority),
                    ("supersedes_worker_id", supersedes),
                )
                if value
            }
        )
        return register(
            ctx, handle, state, f"{effective_spec.agent}: {effective_spec.title}"
        )
    except Exception as exc:  # noqa: BLE001 — record termination and allow one auto-fallback
        intent = _mark_attempt_failed(active, exc)
        _cleanup_failed_attempt(manager, active, intent)
        failed_exc = exc
    finally:
        _current.reset(token)

    if (
        plan.fallback is None
        and not plan.exclude_agents
        and _should_auto_fallback_agy(intent, plan.orig_spec, manager, failed_exc)
    ):
        return _auto_fallback_agy_recovery(
            ctx, intent, plan.orig_spec, manager, failed_exc
        )
    msg = f"{failed_exc}. {_blocked(intent)}"
    raise ValueError(msg) from failed_exc


def canonical_workspace(selector: str | None) -> str | None:
    """Keep Orca's repo AND worktree path; the prefix alone is a repo id.

    Legacy opaque ids remain distinct from composite ids: missing path evidence
    is never enough to equate two worktrees in the same repository.
    """
    if not selector or not selector.startswith("id:"):
        return None
    repo, sep, path = selector.partition("::")
    if not sep or not path:
        # Orca also accepts the legacy opaque form with an empty :: suffix.
        return repo if repo != "id:" else None
    if not path.startswith("/"):
        return None
    return f"{repo}::{posixpath.normpath(path)}"


def same_worktree(observed, launched) -> bool:
    """Compare full composite identities or equal legacy opaque ids, never repos."""

    def identity(value):
        if not value:
            return None
        value = str(value)
        return canonical_workspace(value if value.startswith("id:") else f"id:{value}")

    left, right = identity(observed), identity(launched)
    return left is not None and left == right


def _no_effect_admission_failure(other: AgentLaunch) -> bool:
    # A terminated admission failure without a phase has performed no Orca
    # effects; an in-flight or uncertain start must continue to fence writers.
    return (
        other.status == "recovery_needed"
        and not (other.evidence or {}).get("phase")
        and not (other.handle or {}).get("task")
        and not (other.handle or {}).get("dispatch")
    )


def _pre_dispatch_rejected_failure(other: AgentLaunch) -> bool:
    """True only when Orca deterministically rejected the launch before any
    worker/dispatch existed and no live agy terminal remains.

    Prevents pre-task or deterministic pre-dispatch ``worker_error`` rows
    (such as stale ``selector_not_found`` coordinator handles) from leaving a
    sticky worktree lock blocking retries, while keeping ambiguous/uncertain
    failures (empty code, ``operation_unknown``, recorded dispatch, or live
    agy terminal) strictly fail-closed.
    """
    if other.status != "recovery_needed" or other.worker_id is not None:
        return False
    evidence = other.evidence or {}
    handle = other.handle or {}
    if (
        evidence.get("active_attempt_id")
        or handle.get("dispatch")
        or evidence.get("operation_unknown_dispatch")
        or handle.get("agy_terminal")
    ):
        return False
    phase = evidence.get("phase")
    if phase == "worker_error":
        return evidence.get("worker_error_code") in SAFE_PRE_DISPATCH_WORKER_ERROR_CODES
    if phase in {"mailbox", "task_create"} and not handle.get("task"):
        return (
            evidence.get("pre_task_error_code") in SAFE_PRE_DISPATCH_WORKER_ERROR_CODES
        )
    return False


def _release_verified(other: AgentLaunch) -> bool:
    release = (other.evidence or {}).get("external_release") or {}
    dispatch = (other.handle or {}).get("dispatch")
    return release.get("verified") is True and (
        not dispatch or release.get("dispatch") == dispatch
    )


def _settled_no_effect(other: AgentLaunch) -> bool:
    return (
        other.status == SETTLED_NO_EFFECT_STATUS
        and other.worker_id is None
        and not (other.handle or {}).get("task")
        and not (other.handle or {}).get("dispatch")
    )


def _worker_needs_external_release(worker) -> bool:
    """Whether a watcher's workspace fence still requires Orca external release proof."""
    from django_ergo.conversation.models import WorkerStatus

    if worker.status in (
        WorkerStatus.QUEUED,
        WorkerStatus.RUNNING,
        WorkerStatus.FAILED,
        WorkerStatus.CANCELLED,
    ):
        return True
    if worker.status == WorkerStatus.COMPLETED and isinstance(worker.result, dict):
        result_status = str(worker.result.get("status") or "")
        if result_status == "abandoned" or (
            result_status in ("cancelled", "failed") and not worker.result.get("report")
        ):
            return True
    return False


def _holds_fence(other: AgentLaunch) -> bool:
    """Whether an existing journal still claims its workspace for a writer.

    A ``completed`` watcher that observed a normal worker completion frees the
    workspace. Any active, failed, cancelled, or abandoned/unreported watcher
    keeps the fence until ``verify_external_release`` records Orca's settled
    dispatch and stopped agent terminal(s). Launches without a watcher
    (launching, uncertain) fence, unless explicitly settled as having had no effect.
    """
    if (
        _no_effect_admission_failure(other)
        or _pre_dispatch_rejected_failure(other)
        or _settled_no_effect(other)
    ):
        return False
    worker = other.worker
    if worker is None:
        return True
    if _worker_needs_external_release(worker):
        return not _release_verified(other)
    return False


def _fence_candidates(scope: dict, workspace: str, workspace_id: str):
    # Old #477 evidence stored only id:<repo>. Reconstruct from the actual
    # handle/request instead; never let that lossy evidence merge worktrees.
    rows = AgentLaunch.objects.filter(
        request__scope__environment=scope.get("environment"),
        request__scope__files_host=scope.get("files_host"),
    ).select_related("worker")
    for row in rows.iterator():
        handle = (row.handle or {}).get("worktree")
        requested = (row.request or {}).get("spec", {}).get("workspace")
        recorded = (row.evidence or {}).get("workspace_identity")
        identities = [handle, requested, recorded]
        # Only a populated repo::path is concrete; id:<repo>:: is opaque legacy.
        concrete = [v for v in identities if v and v.partition("::")[2]]
        if concrete:
            if any(same_worktree(v, workspace_id) for v in concrete):
                yield row
            continue
        # Pre-composite journals may contain only a path alias. It names the
        # same host checkout regardless of the incoming selector's spelling.
        paths = [v[5:] for v in identities if v and v.startswith("path:/")]
        target_path = workspace_id.partition("::")[2]
        # Only a composite target can be compared with a path alias; an
        # opaque legacy target falls through to exact legacy matching below.
        if paths and target_path:
            if any(posixpath.normpath(v) == target_path for v in paths):
                yield row
            continue
        # An actually pathless legacy journal remains uncertain for its repo;
        # do not silently release it merely because the new selector has a path.
        if any(same_worktree(v, workspace_id) for v in identities) or (
            "::" in workspace_id
            and any(
                v
                in {
                    workspace_id.partition("::")[0],
                    workspace_id.partition("::")[0][3:],
                }
                for v in identities
                if v
            )
        ):
            yield row


def _record_external_release_block(
    intent: AgentLaunch, dispatch: str, details: dict
) -> None:
    """Persist actionable release-fence ambiguity without releasing the fence."""
    with transaction.atomic():
        row = AgentLaunch.objects.select_for_update().get(pk=intent.pk)
        if (row.handle or {}).get("dispatch") != dispatch:
            return
        evidence = dict(row.evidence or {})
        evidence["external_release_blocked"] = {
            "dispatch": dispatch,
            "checked_at": time.time(),
            **details,
        }
        row.evidence = evidence
        row.save(update_fields=["evidence", "updated_at"])


def _clear_external_release_block(intent: AgentLaunch, dispatch: str) -> None:
    """Remove stale release-fence ambiguity when the latest block reason supersedes it."""
    if not (intent.evidence or {}).get("external_release_blocked"):
        return
    with transaction.atomic():
        row = AgentLaunch.objects.select_for_update().get(pk=intent.pk)
        if (row.handle or {}).get("dispatch") != dispatch:
            return
        evidence = dict(row.evidence or {})
        if evidence.pop("external_release_blocked", None) is not None:
            row.evidence = evidence
            row.save(update_fields=["evidence", "updated_at"])


def _release_identity_error(handle: dict, shown: dict, dispatch: str) -> str:
    """Return an error string if Orca's worker-show lacks or mismatches exact identity."""
    shown_dispatch = shown.get("dispatch") or {}
    shown_worker = shown.get("worker") or {}
    projection = shown.get("projection") or {}
    if not dispatch or shown_dispatch.get("id") != dispatch:
        return f"dispatch id mismatch: expected {dispatch!r}, got {shown_dispatch.get('id')!r}"
    shown_task = shown_dispatch.get("task_id") or shown_dispatch.get("taskId")
    shown_run = (
        shown_dispatch.get("run_id")
        or shown_dispatch.get("runId")
        or projection.get("runId")
    )
    shown_wt = (
        shown_worker.get("worktreeId")
        or shown_worker.get("worktree_id")
        or (projection.get("workspace") or {}).get("id")
    )
    checks = (
        ("task id", handle.get("task"), shown_task, False),
        ("run id", handle.get("run"), shown_run, False),
        ("worktree", handle.get("worktree"), shown_wt, True),
    )
    for label, expected, actual, is_worktree in checks:
        if not actual:
            return f"missing {label} in worker-show"
        matches = (
            same_worktree(actual, expected)
            if (is_worktree and expected)
            else (not expected or actual == expected)
        )
        if not matches:
            return f"{label} mismatch: expected {expected!r}, got {actual!r}"
    if not (
        shown_worker.get("agent_terminal_handle")
        or shown_dispatch.get("assignee_handle")
    ):
        return "missing terminal handle in worker-show"
    return ""


def _release_block_details(
    shown: dict,
    terminals: list[str],
    previews: list[str],
    status: str,
    worker_state: str,
) -> dict | None:
    """Return blocking details if Orca state is ambiguous, unverified, or retained."""
    observation = shown.get("observation") or {}
    obs_status = str(observation.get("status") or "").lower()
    terminal_resource = (
        shown.get("terminalResource")
        if isinstance(shown.get("terminalResource"), dict)
        else None
    )
    residual_resources = (
        shown.get("residualResources")
        if isinstance(shown.get("residualResources"), list)
        else []
    )
    retained_resource = bool(
        terminal_resource
        and str(terminal_resource.get("releaseState") or "") != "released"
    )
    descendant_warning = any(has_descendant_warning(p) for p in previews)
    if retained_resource or residual_resources or descendant_warning:
        parts = []
        if retained_resource:
            res_id = terminal_resource.get("id") or "external_terminal"
            rel_state = terminal_resource.get("releaseState") or "retained"
            parts.append(f"retained terminalResource {res_id} ({rel_state})")
        if residual_resources:
            parts.append(f"{len(residual_resources)} residualResources")
        if descendant_warning:
            parts.append("terminal preview warns of SIGHUPed/running shell jobs")
        return {
            "reason": "; ".join(parts),
            "kind": "retained_or_ambiguous_effects",
            "dispatch_status": status,
            "worker_state": worker_state,
            "observation": obs_status,
            "terminals": terminals,
            "terminal_resource": terminal_resource,
            "descendant_warning": descendant_warning,
        }
    is_abandoned = status == "abandoned" or worker_state == "abandoned"
    if is_abandoned and (
        obs_status != "exited" or any(state != "exited" for state in terminals)
    ):
        return {
            "reason": (
                f"abandoned dispatch without confirmed exited observation/terminal "
                f"(observation={obs_status or 'missing'!r}, terminals={terminals!r})"
            ),
            "kind": "abandoned_unverified",
            "dispatch_status": status,
            "worker_state": worker_state,
            "observation": obs_status,
            "terminals": terminals,
        }
    if obs_status != "exited" and any(state == "gone" for state in terminals):
        return {
            "reason": (
                f"missing terminal without exited observation "
                f"(observation={obs_status or 'unknown'!r})"
            ),
            "kind": "missing_terminal_uncertain",
            "dispatch_status": status,
            "worker_state": worker_state,
            "observation": obs_status,
            "terminals": terminals,
        }
    return None


def _evaluate_external_release(
    handle: dict, shown: dict, terminals: list[str], previews: list[str]
) -> tuple[bool, dict]:
    """Check whether Orca state proves safe external release with no ambiguity."""
    shown_dispatch = shown.get("dispatch") or {}
    shown_worker = shown.get("worker") or {}
    raw_observation = shown.get("observation")
    observation = raw_observation if isinstance(raw_observation, dict) else {}
    liveness = (shown.get("projection") or {}).get("liveness") or {}
    dispatch = str(handle.get("dispatch") or "")
    status = str(shown_dispatch.get("status") or "")
    worker_state = str(shown_worker.get("state") or "")
    obs_status = str(observation.get("status") or "").lower()
    liveness_verdict = str(liveness.get("verdict") or "").lower()

    block: dict | None = None
    if identity_err := _release_identity_error(handle, shown, dispatch):
        block = {"reason": identity_err, "kind": "identity_mismatch"}
    elif liveness_verdict == "live" or obs_status in {"alive", "running", "live"}:
        block = {
            "reason": "Orca observation/liveness still reports worker live",
            "kind": "live_worker",
            "observation": obs_status,
            "liveness": liveness_verdict,
        }
    elif not obs_status:
        block = {
            "reason": "missing observation.status in worker-show",
            "kind": "missing_observation",
            "dispatch_status": status,
            "worker_state": worker_state,
        }
    elif status not in SETTLED_DISPATCH:
        block = {
            "reason": f"Orca dispatch status is {status!r} (worker state={worker_state!r}), not settled",
            "kind": "unsettled_dispatch",
            "dispatch_status": status,
            "worker_state": worker_state,
        }
    elif any(state not in ("exited", "gone") for state in terminals):
        block = {
            "reason": f"agent terminal state is {terminals!r}, not confirmed exited/gone",
            "kind": "terminal_not_stopped",
            "terminals": terminals,
        }
    else:
        block = _release_block_details(shown, terminals, previews, status, worker_state)
        if block is None and obs_status not in {
            "exited",
            "dead",
            "stopped",
            "finished",
        }:
            block = {
                "reason": f"uncertain Orca observation status {obs_status!r}",
                "kind": "uncertain_observation",
                "dispatch_status": status,
                "worker_state": worker_state,
                "observation": obs_status,
            }
    if block is not None:
        return False, block
    return True, {
        "dispatch_status": status,
        "worker_state": worker_state,
        "observation": obs_status,
        "terminals": terminals,
    }


def verify_external_release(intent: AgentLaunch, plugin) -> bool:
    """Record verified release of a worker's external process from Orca state.

    Read-only Orca evidence only: exact dispatch/task/run/worktree/terminal
    identity and observation must match, the dispatch must be settled, every
    agent terminal must be exited or gone, and no retained external resource,
    shell descendant warning, or unverified abandoned/missing-terminal ambiguity
    may remain. On any doubt, keeps the fence and records actionable ambiguity
    in ``evidence``.
    """
    worker = intent.worker
    handle = intent.handle or {}
    dispatch = handle.get("dispatch")
    if worker is None or not _worker_needs_external_release(worker) or not dispatch:
        return False
    try:
        show_fn = getattr(plugin, "worker_show_full", None)
        shown = (
            show_fn(dispatch)
            if callable(show_fn)
            else plugin.cli_json(
                ["orchestration", "worker-show", "--dispatch", dispatch]
            )
        )
        primary_state, primary_preview = plugin.agent_terminal(shown)
        terminals = [primary_state]
        previews = [
            primary_preview,
            str((shown.get("terminal") or {}).get("preview") or ""),
            str((shown.get("observation") or {}).get("preview") or ""),
        ]
        if handle.get("agy_terminal"):
            agy_state, agy_preview = plugin.agent_terminal(
                {"worker": {"agent_terminal_handle": handle["agy_terminal"]}}
            )
            terminals.append(agy_state)
            previews.append(agy_preview)
    except Exception:  # noqa: BLE001 — unreadable state keeps the fence
        return False
    ok, details = _evaluate_external_release(handle, shown, terminals, previews)
    if not ok:
        if details.get("kind") in {
            "identity_mismatch",
            "retained_or_ambiguous_effects",
            "abandoned_unverified",
            "missing_terminal_uncertain",
            "missing_observation",
            "uncertain_observation",
        }:
            _record_external_release_block(intent, dispatch, details)
        else:
            _clear_external_release_block(intent, dispatch)
        return False
    with transaction.atomic():
        row = AgentLaunch.objects.select_for_update().get(pk=intent.pk)
        if (row.handle or {}).get("dispatch") != dispatch:
            return False
        evidence = dict(row.evidence or {})
        evidence.pop("external_release_blocked", None)
        evidence["external_release"] = {
            "verified": True,
            "dispatch": dispatch,
            "dispatch_status": details["dispatch_status"],
            "terminals": terminals,
            "worker_status": worker.status,
            "checked_at": time.time(),
        }
        row.evidence = evidence
        row.save(update_fields=["evidence", "updated_at"])
    return True


def _release_settled_fences(request, workspace_id, plugin) -> None:
    """Before admission, verify worker holders whose Orca dispatch already settled.

    For already-cancelled/failed watchers stuck in ``stop_unknown`` with a
    conclusively exited terminal and observation, reconcile Orca via
    ``worker-abandon`` first, then verify external release (preserving the fence
    if retained resources or descendant warnings remain).
    """
    from django_ergo.conversation.models import WorkerStatus

    if request["scope"].get("repositories") is not None or not workspace_id:
        return
    reconcile_fn = getattr(plugin, "reconcile_exited_stop_unknown", None)
    for other in _fence_candidates(
        request["scope"], request["spec"]["workspace"], workspace_id
    ):
        if (
            other.worker is not None
            and _worker_needs_external_release(other.worker)
            and _holds_fence(other)
        ):
            if verify_external_release(other, plugin):
                continue
            if (
                other.worker.status in (WorkerStatus.FAILED, WorkerStatus.CANCELLED)
                and (other.handle or {}).get("dispatch")
                and callable(reconcile_fn)
            ):
                dispatch = other.handle["dispatch"]
                reconciled = reconcile_fn(dispatch, handle=other.handle)
                if reconciled.get("reconciled"):
                    verify_external_release(other, plugin)
                elif reconciled.get("reason"):
                    outcome = reconciled.get("outcome") or {}
                    if not outcome.get("is_live"):
                        _record_external_release_block(
                            other,
                            dispatch,
                            {
                                "reason": reconciled["reason"],
                                "kind": "stop_unknown_unreconciled",
                                "dispatch_status": outcome.get("dispatch_status", ""),
                                "worker_state": outcome.get("worker_state", ""),
                                "observation": outcome.get("observation_status", ""),
                                "terminals": outcome.get("terminals", []),
                            },
                        )


def _fence_workspace(ctx, request, key, workspace_id):
    """Serialize competing starts for one explicit workspace on its execution host.

    PostgreSQL transaction locks cover different chats/bots as well as retry keys.
    SQLite's write transaction provides its coarse database serialization.
    The journal remains the durable fence after the transaction releases.
    """
    from django.db import connection

    scope = request["scope"]
    workspace = request["spec"]["workspace"]
    # Scoped aliases create a new generated worktree, so never claim the alias
    # as an exclusive existing workspace.
    if scope.get("repositories") is not None:
        return None
    identity = [scope.get("environment"), scope.get("files_host"), workspace_id]
    if connection.vendor == "postgresql":
        lock_id = int.from_bytes(
            sha256(json.dumps(identity).encode()).digest()[:8], signed=True
        )
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [lock_id])
            if not cursor.fetchone()[0]:
                msg = "Workspace launch admission is already in progress; retain the existing request"
                raise LaunchFencedError(msg)
    for other in _fence_candidates(scope, workspace, workspace_id):
        if (
            other.session_id == ctx.session.pk
            and other.bot_name == ctx.bot.name
            and other.key == key
        ):
            continue
        if not _holds_fence(other):
            continue
        blocked = (other.evidence or {}).get("external_release_blocked")
        detail = (
            f" Held because: {blocked['reason']}."
            if isinstance(blocked, dict) and blocked.get("reason")
            else ""
        )
        msg = (
            "Workspace already has an active or uncertain launch; reuse the "
            "same-task worker in its original chat or recover its original key "
            "before another start (a worker releases the workspace once Orca "
            f"shows its dispatch settled and its agent terminal stopped).{detail}"
        )
        raise LaunchFencedError(msg)
    return workspace_id


def _execute_launch(ctx, intent, orig_spec, active, manager, execute):  # noqa: PLR0913
    token = _current.set(active)
    failed_exc: Exception | None = None
    try:
        return execute()
    except Exception as exc:  # noqa: BLE001 — record termination and allow one auto-fallback
        # Do not stop: a failed stop cannot prove termination, and the original
        # dispatch must remain observable and recoverable.
        intent = _mark_attempt_failed(active, exc)
        _cleanup_failed_attempt(manager, active, intent)
        failed_exc = exc
    finally:
        _current.reset(token)

    if _should_auto_fallback_agy(intent, orig_spec, manager, failed_exc):
        return _auto_fallback_agy_recovery(ctx, intent, orig_spec, manager, failed_exc)
    if not (intent.evidence or {}).get("phase"):
        raise failed_exc
    msg = f"{failed_exc}. {_blocked(intent)}"
    raise ValueError(msg) from failed_exc


def launch(ctx, spec, manager, execute):
    key = spec.launch_key or str(uuid4())
    request, digest = _build_request(ctx, spec, manager, key)
    attempt_id = str(uuid4())
    request_id = f"ergo-ws-{uuid4().hex[:20]}"
    existing = AgentLaunch.objects.filter(
        session=ctx.session, bot_name=ctx.bot.name, key=key
    ).exists()
    # Resolve aliases through Orca's read-only interface before the transaction.
    workspace_identity = None
    if not existing and manager.plugin.scoped_repositories is None:
        resolved, _path = manager.plugin.resolved_worktree(spec.workspace)
        workspace_identity = canonical_workspace(resolved)
        if not workspace_identity:
            msg = (
                "Canonical worktree identity unavailable (Orca `worktree show` did "
                "not resolve this selector); refusing an unfenced launch. Pass an "
                "`id:` worktree selector or retry when Orca answers."
            )
            raise LaunchFencedError(msg)
        _release_settled_fences(request, workspace_identity, manager.plugin)
    # durable=True refuses an outer transaction that could roll back an intent
    # after an external effect. No transaction is held during Orca commands.
    with transaction.atomic(durable=True):
        if not existing:
            _fence_workspace(ctx, request, key, workspace_identity)
        intent, created = AgentLaunch.objects.get_or_create(
            session=ctx.session,
            bot_name=ctx.bot.name,
            key=key,
            defaults={
                "request": request,
                "spec_hash": digest,
                "handle": {"launch_key": key},
                "evidence": {
                    "workspace_identity": workspace_identity,
                    "approval_reference": _approval_ref(ctx),
                    "automatically_approved": ctx.auto_approved,
                    "active_attempt_id": attempt_id,
                    "attempt_seq": 1,
                    "worker_start_request_id": request_id,
                },
            },
        )
        if created and existing:
            msg = "Original launch journal disappeared during retry; refusing a replacement"
            raise LaunchFencedError(msg)
    if not created:
        if intent.spec_hash != digest:
            msg = "launch_key already binds a different spec or authorization scope"
            raise ValueError(msg)
        disposition, target, active = _claim_existing(intent.pk, digest, manager)
        if disposition != "recover":
            return _finalize_existing(ctx, disposition, target)
        return _run_recovery(
            ctx,
            target,
            active,
            manager,
            _RecoveryContext(orig_spec=spec, effective_spec=spec),
        )
    orig_spec = replace(spec, launch_key=key)
    active = _ActiveLaunch(intent.pk, attempt_id, request_id)
    return _execute_launch(ctx, intent, orig_spec, active, manager, execute)


def _validate_recover_target(
    ctx, key: str, manager, fallback: ProviderFallback | None
) -> tuple[AgentLaunch, object, str]:
    from django_ergo.bots.agents import AgentSpec

    if not key or len(key) > MAX_KEY_LENGTH:
        msg = "launch_key is required and must be at most 200 characters"
        raise ValueError(msg)
    if str(getattr(ctx.user, "pk", "")) != str(ctx.session.user_id):
        msg = "Agent launch recovery requires this chat's owner context"
        raise ValueError(msg)
    intent = AgentLaunch.objects.filter(
        session=ctx.session, bot_name=ctx.bot.name, key=key
    ).first()
    if intent is None:
        msg = f"No AgentLaunch with key {key!r} in this chat"
        raise ValueError(msg)
    stored_spec = (intent.request or {}).get("spec")
    if not isinstance(stored_spec, dict):
        msg = f"AgentLaunch {intent.pk} has no valid stored request spec"
        raise TypeError(msg)
    try:
        orig_spec = AgentSpec(**stored_spec)
    except TypeError as exc:
        msg = f"AgentLaunch {intent.pk} stored spec cannot be reconstructed"
        raise ValueError(msg) from exc
    _, expected_digest = _build_request(ctx, orig_spec, manager, key)
    if intent.spec_hash != expected_digest:
        msg = "launch_key already binds a different spec or authorization scope"
        raise ValueError(msg)
    if intent.status == SETTLED_NO_EFFECT_STATUS:
        raise ValueError(_blocked(intent))
    if intent.worker_id is not None and fallback is not None and fallback.active:
        msg = (
            f"Cannot apply provider fallback to launch_key {key!r}: worker "
            f"{intent.worker_id} already exists (status={intent.worker.status}); "
            "reconcile/verify it and start a new launch_key if replacement is needed."
        )
        raise ValueError(msg)
    return intent, orig_spec, expected_digest


def recover(ctx, key: str, manager, *, fallback: ProviderFallback | None = None):
    """Explicitly recover an existing AgentLaunch by key in this chat.

    Preserves the immutable original request/spec verified against ``spec_hash``.
    When ``fallback`` is provided, validates a strictly subscription-only route
    and journals the authorized provider change without mutating ``request``.
    """
    intent, orig_spec, expected_digest = _validate_recover_target(
        ctx, key, manager, fallback
    )

    plan = _RecoveryContext(orig_spec=orig_spec, effective_spec=orig_spec)
    if fallback is not None and fallback.active:
        # Validate subscription fallback BEFORE acquiring the recovery claim so
        # an invalid or metered fallback never mutates journal state or writes
        # RouteDecision rows.
        token = _continuing.set(intent.pk)
        try:
            effective_spec, fallback_entry = _prepare_fallback(
                ctx, orig_spec, manager, fallback
            )
        finally:
            _continuing.reset(token)
        plan = _RecoveryContext(
            orig_spec=orig_spec,
            effective_spec=effective_spec,
            fallback=fallback,
            fallback_entry=fallback_entry,
        )

    disposition, target, active = _claim_existing(
        intent.pk,
        expected_digest,
        manager,
        fallback_entry=plan.fallback_entry,
    )
    if disposition != "recover":
        return _finalize_existing(ctx, disposition, target)
    return _run_recovery(ctx, target, active, manager, plan)


def _blocked(intent: AgentLaunch) -> str:
    if intent.status == SETTLED_NO_EFFECT_STATUS:
        return (
            f"Orca launch {intent.pk} (launch_key={intent.key}) is settled_no_effect "
            "and cannot be recovered or retried; issue a new launch with a fresh launch_key."
        )
    evidence = intent.evidence or {}
    handle = intent.handle or {}
    phase = evidence.get("phase", "validation")
    return (
        f"Orca launch {intent.pk} (launch_key={intent.key}) requires recovery; "
        f"phase={phase}. "
        "Do not issue a replacement start. "
        + (
            "Retry the same key and exact original arguments to register/watch the known dispatch."
            if handle.get("dispatch")
            else (
                "Reconciled pre-dispatch recovery is available with the same key "
                "(orca_recover_launch or exact same-key retry) once Orca verifies the "
                "existing task is ready with no dispatch."
                if intent.status == "recovery_needed"
                and phase in RECOVERABLE_PREDISPATCH_PHASES
                and handle.get("task")
                else "Operator: inspect this AgentLaunch journal and reconcile its exact worktree, "
                "task and Run with Orca worker-show/task-list; retain blocked state if the "
                "original dispatch cannot be established, or settle a pre-task failure with "
                "manage.py settle_agent_launch. No request recovery API is assumed."
            )
        )
    )


def _validate_terminated_attempts(launch_pk: UUID, evidence: dict) -> tuple[int, int]:
    attempt_seq = evidence.get("attempt_seq")
    if (
        not isinstance(attempt_seq, int)
        or isinstance(attempt_seq, bool)
        or attempt_seq < 1
    ):
        msg = (
            f"AgentLaunch {launch_pk} has invalid or missing attempt_seq="
            f"{attempt_seq!r}"
        )
        raise ValueError(msg)
    terminated = evidence.get("terminated_attempts")
    if not isinstance(terminated, list) or len(terminated) != attempt_seq:
        count = len(terminated) if isinstance(terminated, list) else None
        msg = (
            f"AgentLaunch {launch_pk} terminated_attempts count ({count!r}) "
            f"does not match attempt_seq ({attempt_seq})"
        )
        raise ValueError(msg)
    seen_ids: set[str] = set()
    for index, entry in enumerate(terminated):
        if not isinstance(entry, dict):
            msg = f"AgentLaunch {launch_pk} terminated_attempts[{index}] is malformed"
            raise TypeError(msg)
        attempt_id = entry.get("attempt_id")
        if not attempt_id or not isinstance(attempt_id, str):
            msg = (
                f"AgentLaunch {launch_pk} terminated_attempts[{index}] "
                "is missing attempt_id"
            )
            raise ValueError(msg)
        if attempt_id in seen_ids:
            msg = (
                f"AgentLaunch {launch_pk} has duplicate terminated attempt_id "
                f"{attempt_id!r}"
            )
            raise ValueError(msg)
        seen_ids.add(attempt_id)
        if entry.get("terminated_at") is None:
            msg = (
                f"AgentLaunch {launch_pk} terminated_attempts[{index}] "
                "is missing terminated_at"
            )
            raise ValueError(msg)
    return attempt_seq, len(terminated)


def _validate_caller_identity(
    intent: AgentLaunch, *, launch_key: str, expected_session: UUID
) -> None:
    if intent.key != launch_key:
        msg = (
            f"AgentLaunch {intent.pk} launch_key mismatch: "
            f"expected {launch_key!r}, found {intent.key!r}"
        )
        raise ValueError(msg)
    if intent.session_id != expected_session:
        msg = (
            f"AgentLaunch {intent.pk} session mismatch: "
            f"expected {expected_session}, found {intent.session_id}"
        )
        raise ValueError(msg)


def _validate_journal_identity(intent: AgentLaunch) -> tuple[dict, dict]:
    handle = intent.handle
    request = intent.request
    if not isinstance(handle, dict):
        msg = f"AgentLaunch {intent.pk} handle is malformed"
        raise TypeError(msg)
    if not isinstance(request, dict):
        msg = f"AgentLaunch {intent.pk} request is malformed"
        raise TypeError(msg)
    req_spec = request.get("spec")
    if not isinstance(req_spec, dict):
        msg = f"AgentLaunch {intent.pk} request spec is malformed"
        raise TypeError(msg)
    checks = (
        (handle.get("launch_key"), intent.key, "handle launch_key"),
        (request.get("session"), str(intent.session_id), "request session"),
        (req_spec.get("launch_key"), intent.key, "request spec launch_key"),
        (request.get("owner"), str(intent.session.user_id), "request owner"),
    )
    for actual, expected, label in checks:
        if actual != expected:
            msg = (
                f"AgentLaunch {intent.pk} {label} {actual!r} "
                f"does not match {expected!r}"
            )
            raise ValueError(msg)
    return handle, request


def _validate_settlement_identity(
    intent: AgentLaunch,
    *,
    launch_key: str,
    expected_session: UUID,
) -> None:
    """Crosscheck caller-supplied (id, key, session) and internal journal fields."""
    _validate_caller_identity(
        intent, launch_key=launch_key, expected_session=expected_session
    )
    handle, request = _validate_journal_identity(intent)
    expected_digest = sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    if intent.spec_hash != expected_digest:
        msg = f"AgentLaunch {intent.pk} spec_hash does not match stored request"
        raise ValueError(msg)
    evidence = intent.evidence
    if evidence is not None and not isinstance(evidence, dict):
        msg = f"AgentLaunch {intent.pk} evidence is malformed"
        raise TypeError(msg)
    ev_worktree = (evidence or {}).get("worktree")
    handle_worktree = handle.get("worktree")
    if ev_worktree and handle_worktree and ev_worktree != handle_worktree:
        msg = (
            f"AgentLaunch {intent.pk} evidence worktree {ev_worktree!r} "
            f"does not match handle worktree {handle_worktree!r}"
        )
        raise ValueError(msg)


def _validate_no_effect_preconditions(intent: AgentLaunch) -> dict:
    """Validate all preconditions for settling a pre-task AgentLaunch row."""
    if intent.status != "recovery_needed":
        msg = (
            f"AgentLaunch {intent.pk} status is {intent.status!r}, "
            "expected 'recovery_needed'"
        )
        raise ValueError(msg)
    if intent.worker_id is not None:
        msg = f"AgentLaunch {intent.pk} already has watcher worker {intent.worker_id}"
        raise ValueError(msg)
    handle = intent.handle
    if not isinstance(handle, dict):
        msg = f"AgentLaunch {intent.pk} handle is malformed"
        raise TypeError(msg)
    for field in ("task", "run", "mailbox", "dispatch"):
        if handle.get(field):
            msg = (
                f"AgentLaunch {intent.pk} handle already records "
                f"{field}={handle[field]!r}"
            )
            raise ValueError(msg)
    evidence = intent.evidence
    if not isinstance(evidence, dict):
        msg = f"AgentLaunch {intent.pk} evidence is malformed"
        raise TypeError(msg)
    raw_phase = evidence.get("phase")
    phase = "" if raw_phase is None else raw_phase
    if not isinstance(phase, str) or phase not in PRE_TASK_PHASES:
        msg = (
            f"AgentLaunch {intent.pk} phase {raw_phase!r} is not eligible for "
            "no-effect settlement"
        )
        raise ValueError(msg)
    if evidence.get("active_attempt_id"):
        msg = (
            f"AgentLaunch {intent.pk} still has active_attempt_id="
            f"{evidence['active_attempt_id']!r}"
        )
        raise ValueError(msg)
    attempt_seq, terminated_count = _validate_terminated_attempts(intent.pk, evidence)
    return {
        "key": intent.key,
        "session_id": str(intent.session_id),
        "handle": dict(handle),
        "phase": phase,
        "attempt_seq": attempt_seq,
        "terminated_count": terminated_count,
    }


def _settled_summary(intent: AgentLaunch, *, already_settled: bool) -> dict:
    evidence = intent.evidence or {}
    return {
        "launch_id": str(intent.pk),
        "key": intent.key,
        "session": str(intent.session_id),
        "status": intent.status,
        "already_settled": already_settled,
        "settled_at": evidence.get("settled_at"),
        "settled_by": evidence.get("settled_by"),
        "reason": evidence.get("reason"),
        "orca_check": evidence.get("orca_check"),
        "local_residue": evidence.get("local_residue"),
    }


def _validate_already_settled(intent: AgentLaunch) -> None:
    if not _settled_no_effect(intent) or any(
        (intent.handle or {}).get(field) for field in ("run", "mailbox")
    ):
        msg = f"AgentLaunch {intent.pk} has corrupted settled_no_effect state"
        raise ValueError(msg)


def _parse_settlement_args(
    *,
    launch_key: str,
    session_id: UUID | str,
    reason: str,
    settled_by: str,
    plugin,
) -> tuple[str, UUID, str, str]:
    if not isinstance(launch_key, str) or not launch_key.strip():
        msg = "Settlement requires an explicit non-empty launch_key"
        raise ValueError(msg)
    raw_session = "" if session_id is None else str(session_id).strip()
    try:
        expected_session = UUID(raw_session)
    except (ValueError, AttributeError) as exc:
        msg = f"Invalid session ID {session_id!r}"
        raise ValueError(msg) from exc
    clean_reason = (reason or "").strip()
    if not clean_reason:
        msg = "Settlement requires an explicit non-empty reason"
        raise ValueError(msg)
    if plugin is None:
        msg = "Orca plugin is required to verify Orca and worktree state"
        raise ValueError(msg)
    return (
        launch_key.strip(),
        expected_session,
        clean_reason,
        (settled_by or "").strip() or "operator",
    )


def settle_no_effect(  # noqa: PLR0913
    launch_id: UUID | str,
    plugin,
    *,
    launch_key: str,
    session_id: UUID | str,
    reason: str,
    settled_by: str = "operator",
) -> dict:
    """Explicitly settle one pre-task AgentLaunch row after verifying no Orca effect."""
    from django.core.exceptions import ValidationError
    from django.utils import timezone

    clean_key, expected_session, clean_reason, clean_actor = _parse_settlement_args(
        launch_key=launch_key,
        session_id=session_id,
        reason=reason,
        settled_by=settled_by,
        plugin=plugin,
    )

    with transaction.atomic():
        try:
            intent = (
                AgentLaunch.objects.select_for_update(of=("self",))
                .select_related("session")
                .filter(pk=launch_id)
                .first()
            )
        except (ValidationError, ValueError) as exc:
            msg = f"Invalid AgentLaunch ID {launch_id!r}"
            raise ValueError(msg) from exc
        if intent is None:
            msg = f"No AgentLaunch {launch_id!r}"
            raise ValueError(msg)
        _validate_settlement_identity(
            intent, launch_key=clean_key, expected_session=expected_session
        )
        plugin.verify_settlement_scope(intent)
        if intent.status == SETTLED_NO_EFFECT_STATUS:
            _validate_already_settled(intent)
            return _settled_summary(intent, already_settled=True)
        snapshot = _validate_no_effect_preconditions(intent)

    orca_check = plugin.verify_no_task_for_launch(intent)
    local_residue = plugin.cleanup_no_effect_residue(snapshot["handle"])

    with transaction.atomic():
        row = (
            AgentLaunch.objects.select_for_update(of=("self",))
            .select_related("session")
            .get(pk=intent.pk)
        )
        _validate_settlement_identity(
            row, launch_key=clean_key, expected_session=expected_session
        )
        plugin.verify_settlement_scope(row)
        if row.status == SETTLED_NO_EFFECT_STATUS:
            _validate_already_settled(row)
            return _settled_summary(row, already_settled=True)
        current = _validate_no_effect_preconditions(row)
        if current != snapshot:
            msg = f"AgentLaunch {row.pk} changed concurrently during settlement"
            raise LaunchFencedError(msg)
        evidence = dict(row.evidence or {})
        evidence["settled_at"] = timezone.now().isoformat()
        evidence["settled_by"] = clean_actor[:100]
        evidence["reason"] = clean_reason[:500]
        evidence["orca_check"] = orca_check
        evidence["local_residue"] = local_residue
        row.status = SETTLED_NO_EFFECT_STATUS
        row.evidence = evidence
        row.save(update_fields=["status", "evidence", "updated_at"])
        return _settled_summary(row, already_settled=False)
