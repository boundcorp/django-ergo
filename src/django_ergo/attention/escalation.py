from __future__ import annotations

import threading
from dataclasses import dataclass
from dataclasses import field
from enum import StrEnum
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol
from typing import runtime_checkable

from django_ergo.attention.types import STAGE_ADVISORY
from django_ergo.attention.types import STAGE_BLOCKING
from django_ergo.attention.types import URGENCY_NORMAL
from django_ergo.attention.types import AttentionKind

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime


class EscalationStage(StrEnum):
    """4-stage escalation ladder from silent pass to blocking human review."""

    AUTO_ACCEPT = "auto_accept"
    AUTO_RETRY = "auto_retry"
    BUBBLE_UP = "bubble_up"
    NEEDS_HUMAN = "needs_human"


STAGE_LEVELS: dict[EscalationStage, int] = {
    EscalationStage.AUTO_ACCEPT: 0,
    EscalationStage.AUTO_RETRY: 1,
    EscalationStage.BUBBLE_UP: 2,
    EscalationStage.NEEDS_HUMAN: 3,
}


@runtime_checkable
class ScarTracker(Protocol):
    """Tracks repeated identical failure signatures across attempts."""

    def record(self, signature: str, *, scope: str = "") -> int:
        """Increment and return the failure count for ``signature``."""

    def count(self, signature: str, *, scope: str = "") -> int:
        """Return the current failure count for ``signature``."""

    def reset(self, signature: str, *, scope: str = "") -> None:
        """Clear recorded failures for ``signature``."""


class InMemoryScarTracker:
    """Thread-safe in-memory failure signature tracker."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._counts: dict[tuple[str, str], int] = {}

    def record(self, signature: str, *, scope: str = "") -> int:
        key = (scope, signature)
        with self._lock:
            self._counts[key] = self._counts.get(key, 0) + 1
            return self._counts[key]

    def count(self, signature: str, *, scope: str = "") -> int:
        with self._lock:
            return self._counts.get((scope, signature), 0)

    def reset(self, signature: str, *, scope: str = "") -> None:
        with self._lock:
            self._counts.pop((scope, signature), None)


class DictScarTracker:
    """Stateful ScarTracker backed by any caller-supplied dict (e.g. model metadata)."""

    def __init__(self, store: dict[str, int] | None = None) -> None:
        self.store: dict[str, int] = store if store is not None else {}
        self._lock = threading.Lock()

    def _key(self, signature: str, scope: str) -> str:
        return f"{scope}|{signature}" if scope else signature

    def record(self, signature: str, *, scope: str = "") -> int:
        key = self._key(signature, scope)
        with self._lock:
            self.store[key] = int(self.store.get(key, 0)) + 1
            return self.store[key]

    def count(self, signature: str, *, scope: str = "") -> int:
        with self._lock:
            return int(self.store.get(self._key(signature, scope), 0))

    def reset(self, signature: str, *, scope: str = "") -> None:
        with self._lock:
            self.store.pop(self._key(signature, scope), None)


@dataclass
class EscalationContext:
    """Inputs evaluated by an EscalationPolicy."""

    subject_type: str
    subject_id: str
    scope: str = ""
    attempt: int = 0
    error: BaseException | str | None = None
    failure_signature: str = ""
    control_vars: dict[str, Any] = field(default_factory=dict)
    kind: str = AttentionKind.EXCEPTION
    title: str = ""
    summary: str = ""
    urgency: str = URGENCY_NORMAL
    choices: list[dict[str, Any]] = field(default_factory=list)
    idempotency_key: str = ""
    payload_hash: str = ""
    expires_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    can_auto_accept: bool = False
    force_bubble_up: bool = False
    force_human: bool = False


@dataclass
class EscalationDecision:
    """Result of policy evaluation prior to/alongside AttentionItem persistence."""

    stage: EscalationStage
    reason: str = ""
    attempt: int = 0
    next_attempt: int = 0
    control_vars: dict[str, Any] = field(default_factory=dict)
    failure_signature: str = ""
    scar_count: int = 0
    promoted_from: EscalationStage | None = None
    attention_kwargs: dict[str, Any] = field(default_factory=dict)

    @property
    def level(self) -> int:
        return STAGE_LEVELS[self.stage]


@dataclass
class EscalationResult:
    """Combined decision and emitted AttentionItem (if Stage 2 or Stage 3)."""

    decision: EscalationDecision
    item: Any | None = None
    created: bool = False


@runtime_checkable
class EscalationPolicy(Protocol):
    """Protocol for pluggable 4-stage escalation policies."""

    def evaluate(self, context: EscalationContext) -> EscalationDecision:
        """Evaluate ``context`` and return an ``EscalationDecision``."""


def default_failure_signature(context: EscalationContext) -> str:
    """Derive a stable failure signature from ``context``."""
    if context.failure_signature:
        return context.failure_signature
    if context.error is None:
        return ""
    if isinstance(context.error, BaseException):
        return f"{type(context.error).__name__}:{context.error}"[:200]
    return str(context.error).strip()[:200]


class EscalationLadderPolicy:
    """Configurable 4-stage escalation policy with bounded retry and scar promotion."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        max_auto_attempts: int = 1,
        scar_threshold: int = 3,
        exhausted_stage: EscalationStage = EscalationStage.NEEDS_HUMAN,
        scar_promoted_stage: EscalationStage = EscalationStage.NEEDS_HUMAN,
        control_mutator: Callable[[Any, int, dict[str, Any]], dict[str, Any]]
        | None = None,
        scar_tracker: ScarTracker | None = None,
        signature_fn: Callable[[EscalationContext], str] | None = None,
        accept_predicate: Callable[[EscalationContext], bool] | None = None,
        retry_predicate: Callable[[EscalationContext], bool] | None = None,
    ) -> None:
        if exhausted_stage not in (
            EscalationStage.BUBBLE_UP,
            EscalationStage.NEEDS_HUMAN,
        ):
            msg = "exhausted_stage must be BUBBLE_UP or NEEDS_HUMAN"
            raise ValueError(msg)
        if scar_promoted_stage not in (
            EscalationStage.BUBBLE_UP,
            EscalationStage.NEEDS_HUMAN,
        ):
            msg = "scar_promoted_stage must be BUBBLE_UP or NEEDS_HUMAN"
            raise ValueError(msg)
        self.max_auto_attempts = max(0, int(max_auto_attempts))
        self.scar_threshold = max(0, int(scar_threshold))
        self.exhausted_stage = exhausted_stage
        self.scar_promoted_stage = scar_promoted_stage
        self.control_mutator = control_mutator
        self.scar_tracker: ScarTracker = (
            scar_tracker if scar_tracker is not None else InMemoryScarTracker()
        )
        self.signature_fn = signature_fn or default_failure_signature
        self.accept_predicate = accept_predicate
        self.retry_predicate = retry_predicate

    def evaluate(self, context: EscalationContext) -> EscalationDecision:
        """Evaluate ``context`` across Stages 0..3."""
        if context.force_human:
            return self._item_decision(
                context,
                stage=EscalationStage.NEEDS_HUMAN,
                reason="forced_human",
                signature=self.signature_fn(context),
            )
        if context.force_bubble_up:
            return self._item_decision(
                context,
                stage=EscalationStage.BUBBLE_UP,
                reason="forced_bubble_up",
                signature=self.signature_fn(context),
            )
        if context.can_auto_accept or (
            self.accept_predicate is not None and self.accept_predicate(context)
        ):
            return EscalationDecision(
                stage=EscalationStage.AUTO_ACCEPT,
                reason="auto_accepted",
                attempt=context.attempt,
                next_attempt=context.attempt,
                control_vars=dict(context.control_vars),
            )

        signature = self.signature_fn(context)
        scar_count = 0
        if signature and self.scar_tracker is not None:
            scar_count = self.scar_tracker.record(signature, scope=context.scope)
            if self.scar_threshold > 0 and scar_count >= self.scar_threshold:
                return self._item_decision(
                    context,
                    stage=self.scar_promoted_stage,
                    reason=f"scar_threshold_reached:{scar_count}",
                    signature=signature,
                    scar_count=scar_count,
                    promoted_from=EscalationStage.AUTO_RETRY,
                )

        retry_allowed = self.retry_predicate is None or bool(
            self.retry_predicate(context)
        )
        if context.attempt < self.max_auto_attempts and retry_allowed:
            next_attempt = context.attempt + 1
            mutated = (
                dict(
                    self.control_mutator(
                        context.error, next_attempt, dict(context.control_vars)
                    )
                )
                if self.control_mutator is not None
                else dict(context.control_vars)
            )
            return EscalationDecision(
                stage=EscalationStage.AUTO_RETRY,
                reason="auto_retry",
                attempt=context.attempt,
                next_attempt=next_attempt,
                control_vars=mutated,
                failure_signature=signature,
                scar_count=scar_count,
            )

        reason = (
            "retry_disallowed"
            if not retry_allowed
            else f"attempts_exhausted:{context.attempt}"
        )
        return self._item_decision(
            context,
            stage=self.exhausted_stage,
            reason=reason,
            signature=signature,
            scar_count=scar_count,
            promoted_from=(
                EscalationStage.AUTO_RETRY
                if context.attempt > 0 or not retry_allowed
                else None
            ),
        )

    def _item_decision(  # noqa: PLR0913
        self,
        context: EscalationContext,
        *,
        stage: EscalationStage,
        reason: str,
        signature: str = "",
        scar_count: int = 0,
        promoted_from: EscalationStage | None = None,
    ) -> EscalationDecision:
        item_stage = (
            STAGE_ADVISORY if stage == EscalationStage.BUBBLE_UP else STAGE_BLOCKING
        )
        title = (
            context.title
            or f"{context.subject_type} {context.subject_id} needs attention"
        )
        summary = context.summary or (str(context.error) if context.error else "")
        item_context = {
            **context.metadata,
            "escalation_stage": str(stage),
            "escalation_reason": reason,
            "attempt": context.attempt,
            **({"failure_signature": signature} if signature else {}),
            **({"scar_count": scar_count} if scar_count else {}),
            **({"promoted_from": str(promoted_from)} if promoted_from else {}),
        }
        return EscalationDecision(
            stage=stage,
            reason=reason,
            attempt=context.attempt,
            next_attempt=context.attempt,
            control_vars=dict(context.control_vars),
            failure_signature=signature,
            scar_count=scar_count,
            promoted_from=promoted_from,
            attention_kwargs={
                "subject_type": context.subject_type,
                "subject_id": context.subject_id,
                "scope": context.scope,
                "kind": context.kind,
                "stage": item_stage,
                "urgency": context.urgency,
                "title": title,
                "summary": summary,
                "choices": list(context.choices),
                "context": item_context,
                "idempotency_key": context.idempotency_key,
                "payload_hash": context.payload_hash,
                "expires_at": context.expires_at,
            },
        )


DefaultEscalationPolicy = EscalationLadderPolicy

_LOCK = threading.RLock()
_POLICIES: dict[str, EscalationPolicy] = {}


def register_policy(name: str, policy: EscalationPolicy) -> None:
    """Register or replace a named escalation policy."""
    with _LOCK:
        _POLICIES[name] = policy


def unregister_policy(name: str) -> bool:
    """Unregister a named escalation policy; returns True if present."""
    with _LOCK:
        return _POLICIES.pop(name, None) is not None


def get_policy(name: str) -> EscalationPolicy | None:
    """Return a registered escalation policy by name, or None."""
    with _LOCK:
        return _POLICIES.get(name)


def list_policies() -> dict[str, EscalationPolicy]:
    """Return a snapshot of registered escalation policies."""
    with _LOCK:
        return dict(_POLICIES)


def clear_policies() -> None:
    """Clear all registered escalation policies."""
    with _LOCK:
        _POLICIES.clear()


def escalate(
    policy: EscalationPolicy | str,
    context: EscalationContext,
    *,
    emit_kwargs: dict[str, Any] | None = None,
) -> EscalationResult:
    """Evaluate ``policy`` on ``context`` and emit an AttentionItem for Stages 2/3."""
    if isinstance(policy, str):
        resolved = get_policy(policy)
        if resolved is None:
            msg = f"Unknown escalation policy {policy!r}"
            raise KeyError(msg)
        policy = resolved

    decision = policy.evaluate(context)
    if decision.stage in (EscalationStage.AUTO_ACCEPT, EscalationStage.AUTO_RETRY):
        return EscalationResult(decision=decision, item=None, created=False)

    from django_ergo.attention.service import AttentionInbox

    kwargs = {**decision.attention_kwargs, **(emit_kwargs or {})}
    item, created = AttentionInbox.emit_or_update(**kwargs)
    return EscalationResult(decision=decision, item=item, created=created)
