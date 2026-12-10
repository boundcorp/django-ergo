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
import time
from contextvars import ContextVar
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import replace
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

from django.db import transaction

from django_ergo.conversation.models import AgentLaunch

if TYPE_CHECKING:
    from uuid import UUID

MAX_KEY_LENGTH = 200
# Phases strictly after task-create returned a task_id and strictly before
# worker_start committed. Any earlier phase lacks a fenceable Orca task; any
# later phase may have invoked worker-start and must fail closed.
RECOVERABLE_PREDISPATCH_PHASES = frozenset({"task_verification", "agy_starting"})
_FENCED_EFFECT_PHASES = frozenset({"task_create", "agy_starting", "worker_start"})


class LaunchFencedError(ValueError):
    """Raised when a stale launch or recovery attempt lost row ownership."""


class PredispatchBlockedError(ValueError):
    """Raised when authoritative Orca state proves pre-dispatch recovery is unsafe."""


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


@dataclass(frozen=True)
class _RecoveryContext:
    orig_spec: object
    effective_spec: object
    fallback: ProviderFallback | None = None
    fallback_entry: dict | None = None


_current: ContextVar[_ActiveLaunch | None] = ContextVar("agent_launch", default=None)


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
                return intent.worker
            msg = "Launch already has a registered watcher for a different dispatch"
            raise LaunchFencedError(msg)
        if intent.status not in {"launching", "recovering"}:
            msg = f"Launch status is {intent.status!r}; caller fenced"
            raise LaunchFencedError(msg)
        if (intent.evidence or {}).get("active_attempt_id") != active.attempt_id:
            msg = "Launch attempt ownership changed; caller fenced"
            raise LaunchFencedError(msg)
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
    return _watch(ctx, active.intent_id)


def _watch(ctx, intent_id: UUID):
    with transaction.atomic():
        intent = AgentLaunch.objects.select_for_update().get(pk=intent_id)
        if intent.worker_id:
            if intent.status != "watching":
                intent.status = "watching"
                intent.save(update_fields=["status", "updated_at"])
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
    with transaction.atomic(durable=True):
        intent = AgentLaunch.objects.select_for_update().get(pk=intent_id)
        if intent.spec_hash != expected_digest:
            msg = "launch_key already binds a different spec or authorization scope"
            raise ValueError(msg)
        if intent.worker_id:
            return "worker", intent.worker, None
        if (intent.handle or {}).get("dispatch"):
            return "watch", intent, None
        if not _can_recover_predispatch(intent, manager):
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
        return "recover", intent, _ActiveLaunch(intent.pk, attempt_id, request_id)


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
            terminated = list(evidence.get("terminated_attempts") or [])
            terminated.append(
                {
                    "attempt_id": active.attempt_id,
                    "phase": phase,
                    "error_type": type(exc).__name__,
                    "terminated_at": time.time(),
                }
            )
            evidence["terminated_attempts"] = terminated
            evidence.pop("active_attempt_id", None)
            if isinstance(exc, PredispatchBlockedError):
                evidence["phase"] = "recovery_blocked"
                evidence["recovery_blocker"] = str(exc)[:400]
            intent.evidence = evidence
            intent.status = "recovery_needed"
            intent.save(update_fields=["status", "evidence", "updated_at"])
        return intent


def _finalize_existing(ctx, disposition: str, target):
    if disposition == "worker":
        # Registration may have committed before a notification/publish
        # callback failed. Requeue the existing row, never create a new one.
        from django_ergo.bots.workers import schedule

        schedule(target, 0)
        return target
    if disposition == "watch":
        return _watch(ctx, target.pk)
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
        )
    return replace(
        orig_spec,
        effort=fallback.effort,
        confinement=None,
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


def _run_recovery(
    ctx,
    intent: AgentLaunch,
    active: _ActiveLaunch,
    manager,
    plan: _RecoveryContext,
):
    from django_ergo.bots.agents import resolve_launch_route

    token = _current.set(active)
    try:
        effective_spec = (
            _build_fallback_candidate(plan.orig_spec, plan.fallback)
            if plan.fallback is not None and plan.fallback.active
            else replace(plan.orig_spec, confinement=None)
        )
        resolved: dict = {}

        def on_verified() -> None:
            # Record route telemetry and persist watch_state ONLY after
            # verify_predispatch succeeds and ownership is re-checked.
            authority, supersedes, state, title = resolve_launch_route(
                ctx, effective_spec, manager, allow_metered=False, record_pick=True
            )
            if plan.fallback_entry is not None:
                state = {
                    **state,
                    "dispatch_receipt": {
                        **(state.get("dispatch_receipt") or {}),
                        "provider_fallback": {
                            **plan.fallback_entry,
                            "attempt_id": active.attempt_id,
                        },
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
    except Exception as exc:
        intent = _mark_attempt_failed(active, exc)
        msg = f"{exc}. {_blocked(intent)}"
        raise ValueError(msg) from exc
    finally:
        _current.reset(token)


def launch(ctx, spec, manager, execute):
    key = spec.launch_key or str(uuid4())
    request, digest = _build_request(ctx, spec, manager, key)
    attempt_id = str(uuid4())
    request_id = f"ergo-ws-{uuid4().hex[:20]}"
    # durable=True refuses an outer transaction that could roll back an intent
    # after an external effect. No transaction is held during Orca commands.
    with transaction.atomic(durable=True):
        intent, created = AgentLaunch.objects.get_or_create(
            session=ctx.session,
            bot_name=ctx.bot.name,
            key=key,
            defaults={
                "request": request,
                "spec_hash": digest,
                "handle": {"launch_key": key},
                "evidence": {
                    "approval_reference": _approval_ref(ctx),
                    "automatically_approved": ctx.auto_approved,
                    "active_attempt_id": attempt_id,
                    "attempt_seq": 1,
                    "worker_start_request_id": request_id,
                },
            },
        )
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
    active = _ActiveLaunch(intent.pk, attempt_id, request_id)
    token = _current.set(active)
    try:
        return execute()
    except Exception as exc:
        # Do not stop: a failed stop cannot prove termination, and the original
        # dispatch must remain observable and recoverable.
        intent = _mark_attempt_failed(active, exc)
        if not (intent.evidence or {}).get("phase"):
            raise
        msg = f"{exc}. {_blocked(intent)}"
        raise ValueError(msg) from exc
    finally:
        _current.reset(token)


def recover(ctx, key: str, manager, *, fallback: ProviderFallback | None = None):
    """Explicitly recover an existing AgentLaunch by key in this chat.

    Preserves the immutable original request/spec verified against ``spec_hash``.
    When ``fallback`` is provided, validates a strictly subscription-only route
    and journals the authorized provider change without mutating ``request``.
    """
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

    plan = _RecoveryContext(orig_spec=orig_spec, effective_spec=orig_spec)
    if fallback is not None and fallback.active:
        # Validate subscription fallback BEFORE acquiring the recovery claim so
        # an invalid or metered fallback never mutates journal state or writes
        # RouteDecision rows.
        effective_spec, fallback_entry = _prepare_fallback(
            ctx, orig_spec, manager, fallback
        )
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
                "original dispatch cannot be established. No request recovery API is assumed."
            )
        )
    )
