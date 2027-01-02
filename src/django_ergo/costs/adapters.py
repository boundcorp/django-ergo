"""Explicit, passive source adapters. Nothing here is scheduled or auto-invoked.

An adapter turns one already-durable local record into ledger observations. It
never sends, retries, cancels or alters the financial operation: a ledger failure
(permission, conflict, bad data) propagates to the caller and must not cause the
external operation to be repeated. Calls are idempotent by source identity.
"""

from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.db import transaction

from .ledger import record_observation
from .types import SYSTEM_ACTOR
from .types import CostKind
from .types import ObservationSpec
from .types import OperationSpec
from .types import TokenUsage
from .types import normalize_tokens

INFERENCE_SOURCE = "inference-request-v1"
STRUCTURED_CALL_SOURCE = "structured-call-v1"
STANDALONE_COST_SOURCE = "standalone-cost-v1"


def require_owned(owner, *records):
    """Every referenced record must belong to the owner; opaque ids grant nothing."""
    for record in records:
        if record is not None and (
            record.__class__.objects.select_for_update()
            .filter(pk=record.pk)
            .values_list("user_id", flat=True)
            .first()
            != owner.pk
        ):
            msg = "Referenced record belongs to another owner"
            raise PermissionDenied(msg)


def _inference_owner(actor, request):
    owner = request.user
    is_system = actor is SYSTEM_ACTOR
    if owner is None and not is_system:
        msg = "A request without an owner requires explicit system attribution"
        raise PermissionDenied(msg)
    if owner is not None and is_system:
        msg = "User-owned request cannot be recorded as system-owned"
        raise PermissionDenied(msg)
    persisted = (
        request.__class__.objects.select_for_update()
        .filter(pk=request.pk)
        .values("user_id", "session_id", "structured_call_id")
        .first()
    )
    if persisted != {
        "user_id": request.user_id,
        "session_id": request.session_id,
        "structured_call_id": request.structured_call_id,
    }:
        msg = "Request ownership changed"
        raise PermissionDenied(msg)
    if is_system:
        if any(
            record is not None and record.user_id is not None
            for record in (request.session, request.structured_call)
        ):
            msg = "Unowned request attached to a user-owned record"
            raise PermissionDenied(msg)
    else:
        require_owned(owner, request.session, request.structured_call)
    return owner, is_system


@transaction.atomic
def record_inference_request(*, actor, request):
    """Record one `InferenceRequest` as per-request observations.

    - reservation: `reserved_usd`, a ceiling, separate from spend
    - release: only when the request was refused before any HTTP request
    - estimate: priced `cost_usd` (list-price, never final), once finished
    - unknown: a finished attempt without a priced cost, not zero

    Only `billing_mode == "api"` rows are ledger-billable; others return [] (that is
    not evidence of free usage). Returns [(CostObservation, created)].
    """
    from django_ergo.conversation.models import InferenceOutcome

    owner, is_system = _inference_owner(actor, request)
    if request.billing_mode != "api":
        return []
    operation = OperationSpec(
        provider=request.provider,
        account_ref=request.pool,
        operation_key=f"inference-request:{request.pk}",
        currency="USD",
        bot_name=request.bot_name,
    )
    session_ref = str(request.session_id) if request.session_id else ""
    attempt_ref = f"{request.pk}:{request.attempt}"
    provenance = {"model": request.model, "funding": "metered_api"}

    def spec(kind, suffix, amount, when, **extra):
        return ObservationSpec(
            source=INFERENCE_SOURCE,
            source_event_id=f"{request.pk}:{suffix}",
            kind=kind,
            revision=1,
            occurred_at=when,
            amount=amount,
            session_ref=session_ref,
            attempt_ref=attempt_ref,
            provenance=provenance,
            **extra,
        )

    specs = []
    if request.reserved_usd is not None:
        specs.append(
            spec(
                CostKind.RESERVATION,
                "reservation",
                request.reserved_usd,
                request.created_at,
            )
        )
    finished = request.finished_at
    if request.outcome == InferenceOutcome.NOT_SENT:
        if request.reserved_usd is not None:
            specs.append(
                spec(CostKind.RELEASE, "release", request.reserved_usd, finished)
            )
    elif request.outcome != InferenceOutcome.PENDING:
        # Prompt includes cache writes, but the source does not retain that
        # bucket. It cannot be subtracted to recover disjoint uncached input.
        tokens = normalize_tokens(
            input_tokens=request.prompt_tokens,
            input_semantics="total",
            cache_read=request.cached_tokens,
            output=request.output_tokens,
            reasoning=request.reasoning_tokens,
        )
        if request.cost_status == "priced" and request.cost_usd is not None:
            specs.append(
                spec(
                    CostKind.ESTIMATE,
                    "estimate",
                    request.cost_usd,
                    finished,
                    tokens=tokens,
                )
            )
        else:
            specs.append(
                spec(CostKind.UNKNOWN, "unknown", None, finished, tokens=tokens)
            )
    with transaction.atomic():
        return [
            record_observation(
                actor=actor,
                owner=owner,
                system=is_system,
                operation=operation,
                observation=s,
            )
            for s in specs
        ]


def _structured_call_tokens(call) -> TokenUsage:
    counts = (
        call.input_tokens,
        call.cache_creation_input_tokens,
        call.cache_read_input_tokens,
        call.output_tokens,
        call.reasoning_tokens,
    )
    if (call.turns_used or 0) == 0 and all((c or 0) == 0 for c in counts):
        return TokenUsage()
    return TokenUsage(
        uncached_input=call.input_tokens or 0,
        cache_write=call.cache_creation_input_tokens or 0,
        cache_read=call.cache_read_input_tokens or 0,
        output=call.output_tokens or 0,
        reasoning=call.reasoning_tokens or 0,
    )


def _provenance_dict(
    *,
    model: str = "",
    funding: str = "metered_api",
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    result: dict[str, str] = {}
    if funding:
        result["funding"] = funding
    if model:
        result["model"] = model
    if extra:
        result.update(extra)
    return result


@transaction.atomic
def record_structured_call(  # noqa: C901, PLR0913
    *,
    call,
    actor=None,
    system: bool = False,
    provider: str = "",
    account_ref: str = "",
    bot_name: str = "",
    project_ref: str = "",
    job_ref: str = "",
    currency: str = "USD",
    reserved_usd: Decimal | None = None,
    released: bool = False,
    funding: str = "metered_api",
):
    """Idempotently record a ``StructuredCall`` into ``CostOperation`` / ``CostObservation``.

    Supports user-owned calls (enforcing strict user ownership & session ownership)
    and unowned/background calls via explicit ``system=True`` or ``actor=SYSTEM_ACTOR``.
    Returns ``[(CostObservation, created)]``.
    """
    from django_ergo.assistants.base_models import StructuredCallStatus

    persisted = (
        call.__class__.objects.select_for_update()
        .filter(pk=call.pk)
        .values("user_id", "session_id")
        .first()
    )
    if persisted != {
        "user_id": call.user_id,
        "session_id": call.session_id,
    }:
        msg = "StructuredCall ownership changed"
        raise PermissionDenied(msg)

    session = getattr(call, "session", None)
    is_system_request = bool(system or actor is SYSTEM_ACTOR)
    if call.user_id is not None:
        if is_system_request:
            msg = "User-owned structured call cannot be recorded as system-owned"
            raise PermissionDenied(msg)
        owner = call.user
        require_owned(owner, session)
        effective_actor = actor
        effective_system = False
    else:
        if (
            call.session_id is not None
            and getattr(session, "user_id", None) is not None
        ):
            msg = "Unowned structured call attached to a user-owned session"
            raise PermissionDenied(msg)
        if not is_system_request:
            msg = "A structured call without an owner requires explicit system attribution"
            raise PermissionDenied(msg)
        owner = None
        effective_actor = SYSTEM_ACTOR if actor is None else actor
        effective_system = True

    meta = call.metadata if isinstance(call.metadata, dict) else {}
    resolved_provider = provider or call.engine_type or "unknown"
    resolved_account = account_ref or "default"
    resolved_bot = bot_name or str(meta.get("bot") or "")
    resolved_project = project_ref or str(meta.get("project_ref") or "")
    resolved_job = job_ref or str(meta.get("job_ref") or "")

    operation = OperationSpec(
        provider=resolved_provider,
        account_ref=resolved_account,
        operation_key=f"structured-call:{call.pk}",
        currency=currency,
        bot_name=resolved_bot,
        project_ref=resolved_project,
        job_ref=resolved_job,
    )
    session_ref = str(call.session_id) if call.session_id else ""
    provenance = _provenance_dict(model=call.model_name or "", funding=funding)

    def spec(kind, suffix, amount, when, **extra):
        return ObservationSpec(
            source=STRUCTURED_CALL_SOURCE,
            source_event_id=f"{call.pk}:{suffix}",
            kind=kind,
            revision=1,
            occurred_at=when,
            amount=amount,
            session_ref=session_ref,
            provenance=provenance,
            **extra,
        )

    specs: list[ObservationSpec] = []
    if reserved_usd is not None:
        specs.append(
            spec(CostKind.RESERVATION, "reservation", reserved_usd, call.created_at)
        )
    if released and reserved_usd is not None:
        specs.append(spec(CostKind.RELEASE, "release", reserved_usd, call.updated_at))

    terminal = {
        StructuredCallStatus.COMPLETED,
        StructuredCallStatus.FAILED,
        StructuredCallStatus.TURN_LIMITED,
        StructuredCallStatus.STOPPED,
    }
    if call.status in terminal:
        tokens = _structured_call_tokens(call)
        if call.cost_usd is not None:
            specs.append(
                spec(
                    CostKind.ESTIMATE,
                    "estimate",
                    call.cost_usd,
                    call.updated_at,
                    tokens=tokens,
                )
            )
        elif not released:
            specs.append(
                spec(
                    CostKind.UNKNOWN,
                    "unknown",
                    None,
                    call.updated_at,
                    tokens=tokens,
                )
            )

    with transaction.atomic():
        return [
            record_observation(
                actor=effective_actor,
                owner=owner,
                system=effective_system,
                operation=operation,
                observation=s,
            )
            for s in specs
        ]


@transaction.atomic
def record_standalone_cost(  # noqa: C901, PLR0913
    *,
    operation_key: str,
    provider: str,
    account_ref: str = "default",
    model: str = "",
    currency: str = "USD",
    actor=None,
    owner=None,
    system: bool = False,
    bot_name: str = "",
    project_ref: str = "",
    job_ref: str = "",
    session_ref: str = "",
    worker_ref: str = "",
    tool_ref: str = "",
    attempt_ref: str = "",
    source: str = STANDALONE_COST_SOURCE,
    source_event_prefix: str = "",
    occurred_at=None,
    reserved_usd: Decimal | None = None,
    released: bool = False,
    cost_usd: Decimal | None = None,
    cost_status: str = "priced",
    kind: CostKind | None = None,
    revision: int = 1,
    tokens: TokenUsage | None = None,
    input_tokens: int | None = None,
    input_semantics: str = "uncached",
    cache_write_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    output_tokens: int | None = None,
    reasoning_tokens: int | None = None,
    funding: str = "metered_api",
    provenance: dict[str, str] | None = None,
):
    """Idempotently record a standalone model/API call into the cost ledger.

    Designed for standalone ``Assistant`` calls, metered jobs, and future
    ``DecisionAssistant`` calls that need ``project_ref`` / ``job_ref``
    attribution and optional system-owned (``owner=None``) recording.

    Records:
    - ``reservation`` when ``reserved_usd`` is provided
    - ``release`` when ``released=True`` and ``reserved_usd`` is provided
    - ``estimate`` (or explicit ``kind``) when ``cost_status == "priced"`` and
      ``cost_usd`` is non-None
    - ``unknown`` when ``cost_status == "unknown"`` or a finished non-released
      call has no ``cost_usd`` (never records unknown cost as zero)

    Returns ``[(CostObservation, created)]``.
    """
    is_system = bool(system or actor is SYSTEM_ACTOR)
    if is_system:
        if owner is not None:
            msg = "System cost recording cannot attribute user-owned records"
            raise PermissionDenied(msg)
        effective_actor = SYSTEM_ACTOR if actor is None else actor
        effective_owner = None
    else:
        effective_actor = actor
        effective_owner = actor if owner is None else owner

    operation = OperationSpec(
        provider=provider,
        account_ref=account_ref,
        operation_key=operation_key,
        currency=currency,
        bot_name=bot_name,
        project_ref=project_ref,
        job_ref=job_ref,
    )
    if tokens is None:
        if any(
            v is not None
            for v in (
                input_tokens,
                cache_write_tokens,
                cache_read_tokens,
                output_tokens,
                reasoning_tokens,
            )
        ):
            tokens = normalize_tokens(
                input_tokens=input_tokens,
                input_semantics=input_semantics,
                cache_write=cache_write_tokens,
                cache_read=cache_read_tokens,
                output=output_tokens,
                reasoning=reasoning_tokens,
            )
        else:
            tokens = TokenUsage()

    prov = _provenance_dict(model=model, funding=funding, extra=provenance)
    prefix = source_event_prefix or operation_key

    def make_spec(obs_kind: CostKind, suffix: str, amount: Decimal | None, **extra):
        return ObservationSpec(
            source=source,
            source_event_id=f"{prefix}:{suffix}",
            kind=obs_kind,
            revision=revision,
            occurred_at=occurred_at,
            amount=amount,
            session_ref=session_ref,
            worker_ref=worker_ref,
            tool_ref=tool_ref,
            attempt_ref=attempt_ref,
            provenance=prov,
            **extra,
        )

    specs: list[ObservationSpec] = []
    if reserved_usd is not None:
        specs.append(make_spec(CostKind.RESERVATION, "reservation", reserved_usd))
    if released and reserved_usd is not None:
        specs.append(make_spec(CostKind.RELEASE, "release", reserved_usd))

    if cost_status == "pending":
        pass
    elif cost_status == "priced" and cost_usd is not None:
        obs_kind = CostKind.ESTIMATE if kind is None else CostKind(kind)
        specs.append(make_spec(obs_kind, obs_kind.value, cost_usd, tokens=tokens))
    elif not released:
        specs.append(make_spec(CostKind.UNKNOWN, "unknown", None, tokens=tokens))

    with transaction.atomic():
        return [
            record_observation(
                actor=effective_actor,
                owner=effective_owner,
                system=is_system,
                operation=operation,
                observation=s,
            )
            for s in specs
        ]
