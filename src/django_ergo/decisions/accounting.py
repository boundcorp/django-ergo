"""Short, committed reservation/settlement transactions; never performs HTTP I/O."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.db import connection
from django.db import transaction
from django.db.models import Q

from django_ergo.assistants.spend import SpendDeniedError
from django_ergo.decisions.requests import response_payload
from django_ergo.pricing import exact_price


@dataclass
class Reservation:
    operation_key: str
    amount: Decimal
    row: Any = None
    inference_id: Any = None
    paid: bool = True


def assert_dispatch_outside_atomic() -> None:
    """A caller-owned atomic block would keep a reservation uncommitted."""
    if connection.in_atomic_block or (
        connection.connection is not None and not connection.autocommit
    ):
        msg = "Decisions live dispatch cannot run inside transaction.atomic() or with autocommit disabled"
        raise SpendDeniedError(msg)


def _ledger(reservation, spec, user, metadata, **kwargs):
    from django_ergo.costs.adapters import record_standalone_cost

    return record_standalone_cost(
        operation_key=reservation.operation_key,
        provider="google",
        model=spec.model,
        actor=user,
        owner=user,
        system=user is None,
        project_ref=str(metadata.get("project_ref", "")),
        job_ref=str(metadata.get("job_ref", "")),
        reserved_usd=reservation.amount,
        source="decision_call",
        **kwargs,
    )


def _reserve_inference(spec, amount, user, guard):
    from django_ergo.conversation.models import InferenceRequest
    from django_ergo.conversation.spend_guard import SpendDenied
    from django_ergo.conversation.spend_guard import authorize
    from django_ergo.conversation.spend_guard import reserve

    price = exact_price("google", spec.model)
    if price is None or price.input != Decimal("0.10") or price.output != 0:
        msg = "Decisions requires an exact input-only gemini-decision-2 tariff"
        raise SpendDeniedError(msg)
    fields = {
        "purpose": spec.kind[:32],
        "selector": f"google/{spec.model}",
        "rates": price.snapshot(),
    }
    if guard is None:
        return InferenceRequest.objects.create(
            provider="google",
            vendor="google",
            model=spec.model,
            pool="decisions:google",
            billing_mode="metered",
            reserved_usd=amount,
            user=user,
            **fields,
        ).pk
    if guard.deny_reason:
        raise SpendDenied(guard.deny_reason)
    if guard.model != spec.model:
        msg = "Decisions spend guard provider/model does not match the request"
        raise SpendDenied(msg)
    terms = authorize(
        grant_id=guard.grant_id, user_id=guard.user_id, current=guard.current
    )
    price = guard.price or exact_price("google", spec.model)
    if terms.prices is not None:
        price = terms.prices.get(f"{guard.provider}/{spec.model}")
    if price is None or price.input != Decimal("0.10") or price.output != 0:
        msg = "Decisions requires the exact input-only gemini-decision-2 tariff"
        raise SpendDenied(msg)
    guard.attempts += 1
    return reserve(
        grant_id=guard.grant_id,
        provider=guard.provider,
        model=spec.model,
        amount=amount,
        user_id=guard.user_id,
        fields={**fields, "attempt": guard.attempts},
        current=guard.current,
        output_tokens=0,
        price=price,
    )


def begin(spec, fingerprint, amount, *, user, metadata, persist, paid, guard=None):  # noqa: PLR0913
    from django_ergo.conversation.models import InferenceRequest
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.spend_guard import paid_dispatch_problem
    from django_ergo.conversation.weekly_budgets import ROLLING_7D
    from django_ergo.conversation.weekly_budgets import lock_family
    from django_ergo.conversation.weekly_budgets import rolling_7d_start
    from django_ergo.conversation.weekly_budgets import totals
    from django_ergo.decisions.models import DecisionCall
    from django_ergo.settings import api_settings

    reservation = Reservation(
        f"decision:{uuid.uuid4()}", amount if paid else Decimal(0), paid=paid
    )
    if not paid and not persist:
        return reservation
    if paid:
        assert_dispatch_outside_atomic()
    with transaction.atomic():
        if paid:
            lock_family("google")
            if problem := paid_dispatch_problem():
                raise SpendDeniedError(problem)
            rows = InferenceRequest.objects.filter(
                Q(provider="google")
                | Q(vendor="google")
                | Q(model__startswith="gemini")
            )
            spent, held = totals(rows, period=ROLLING_7D)
            # Standalone generative assistants without an InferenceRequest also
            # consume the shared Gemini cap; avoid counting guarded calls twice.
            from django.db.models import Sum

            standalone = StructuredCall.objects.filter(
                model_name__startswith="gemini",
                inference_requests__isnull=True,
                created_at__gte=rolling_7d_start(),
            ).aggregate(total=Sum("cost_usd"))["total"] or Decimal(0)
            cap = Decimal(str(api_settings.GEMINI_WEEKLY_BUDGET_USD))
            if (
                not cap.is_finite()
                or cap < 0
                or spent + held + standalone + amount > cap
            ):
                msg = f"Gemini rolling 7-day ${cap} budget exceeded"
                raise SpendDeniedError(msg)
            reservation.inference_id = _reserve_inference(spec, amount, user, guard)
            _ledger(reservation, spec, user, metadata, cost_status="pending")
        if persist:
            reservation.row = DecisionCall.objects.create(
                id=uuid.UUID(reservation.operation_key.removeprefix("decision:")),
                kind=spec.kind,
                model=spec.model,
                rubric_hash=spec.rubric_hash,
                request_fingerprint=fingerprint,
                user=user,
                metadata=metadata,
                reserved_usd=reservation.amount,
                inference_request_id=reservation.inference_id,
            )
    return reservation


def finish(reservation, spec, result, *, user, metadata):
    from django_ergo.conversation.models import InferenceOutcome
    from django_ergo.conversation.spend_guard import _finish

    if reservation.inference_id is None and reservation.row is None:
        return
    known = result.cost_usd is not None
    with transaction.atomic():
        if reservation.inference_id:
            _finish(
                reservation.inference_id,
                outcome=InferenceOutcome.OK if result.ok else InferenceOutcome.ERROR,
                cost_usd=result.cost_usd,
                cost_status="priced" if known else "unknown",
                prompt_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                error=result.error_message,
            )
            _ledger(
                reservation,
                spec,
                user,
                metadata,
                released=known,
                cost_usd=result.cost_usd,
                cost_status="priced" if known else "unknown",
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
            )
        if reservation.row is not None:
            row = reservation.row
            row.ok = result.ok
            row.answers_json = result.answers_to_json()
            row.cached_response = response_payload(result) if result.ok else {}
            row.input_tokens = result.input_tokens
            row.input_tokens_by_modality = dict(result.input_tokens_by_modality)
            row.output_tokens = result.output_tokens
            row.estimated_cost_usd = result.estimated_cost_usd
            row.cost_usd = result.cost_usd
            row.cost_status = "priced" if known else "unknown"
            row.latency_ms = result.latency_ms
            row.error_code = result.error_code.value if result.error_code else ""
            row.error_message = result.error_message
            row.http_status = result.http_status
            row.replayed = result.replayed
            row.save()


def lookup(spec, fingerprint, user, metadata, paid):
    from django_ergo.decisions.models import DecisionCall

    rows = DecisionCall.objects.filter(
        request_fingerprint=fingerprint,
        kind=spec.kind,
        user=user,
        ok=True,
        replayed=False,
    ).exclude(cached_response={})
    rows = rows.filter(reserved_usd__gt=0) if paid else rows.filter(reserved_usd=0)
    # Cache reads cannot expose another project's responses.
    for row in rows:
        if row.metadata.get("project_ref") == metadata.get("project_ref"):
            return row.cached_response
    return None


def persist_denial(spec, result, fingerprint, *, user, metadata):
    from django_ergo.decisions.models import DecisionCall

    return DecisionCall.objects.create(
        kind=spec.kind,
        model=spec.model,
        rubric_hash=spec.rubric_hash,
        request_fingerprint=fingerprint,
        user=user,
        metadata=metadata,
        ok=False,
        error_code=result.error_code.value,
        error_message=result.error_message,
        cost_usd=Decimal(0),
        cost_status="priced",
    )
