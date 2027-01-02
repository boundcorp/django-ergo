"""Short, committed reservation/settlement transactions; never performs HTTP I/O."""

from __future__ import annotations

import json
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


def reference(metadata, name):
    value = metadata.get(name)
    return "" if value is None else str(value)


def _ledger(reservation, spec, user, metadata, **kwargs):
    from django_ergo.costs.adapters import record_standalone_cost

    return record_standalone_cost(
        operation_key=reservation.operation_key,
        provider="fireworks"
        if spec.model.startswith("accounts/fireworks/")
        else "google",
        model=spec.model,
        actor=user,
        owner=user,
        system=user is None,
        project_ref=reference(metadata, "project_ref"),
        job_ref=reference(metadata, "job_ref"),
        reserved_usd=reservation.amount,
        source="decision_call",
        **kwargs,
    )


def _check_price(price):
    if (
        price is None
        or price.input != Decimal("0.10")
        or price.cached != Decimal("0.10")
        or price.output != 0
        or price.long_context is not None
    ):
        msg = "Decisions requires the exact input-only gemini-decision-2 tariff"
        raise SpendDeniedError(msg)


def _shared_budget_context(amount, identity):
    """Called under the Google provider lock, before any envelope locks."""
    from django.db.models import Sum

    from django_ergo.conversation import weekly_budgets as weekly
    from django_ergo.conversation.models import InferenceRequest
    from django_ergo.conversation.models import ProviderBudgetFamily
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.spend_guard import paid_dispatch_problem
    from django_ergo.conversation.spend_guard import provider_switched_off
    from django_ergo.settings import api_settings

    if provider_switched_off("google"):
        msg = "provider 'google' is switched off"
        raise SpendDeniedError(msg)
    if problem := paid_dispatch_problem():
        raise SpendDeniedError(problem)
    rows = InferenceRequest.objects.filter(
        Q(provider="google") | Q(vendor="google") | Q(model__startswith="gemini")
    )
    context = {}
    if ProviderBudgetFamily.objects.filter(pk="google").exists():
        context = weekly.reservation_context(identity, amount, required=True)
        if context["provider_family"].pk != "google":
            msg = "Decisions requires a Google provider account"
            raise SpendDeniedError(msg)
        # Pre-enrollment standalone API attempts retain their original private
        # ledger attribution, but still consume the newly enrolled family cap.
        family = context["provider_family"]
        consent = family.consents.order_by("-version").first()
        exposure = InferenceRequest.objects.filter(
            Q(provider_family=family)
            | Q(pool="decisions:google", provider_family__isnull=True)
        )
        spent, held = weekly.totals(exposure, period=weekly.WEEKLY)
        if spent + held + amount > consent.weekly_usd:
            msg = "Provider google UTC weekly budget is used"
            raise SpendDeniedError(msg)
    spent, held = weekly.totals(rows, period=weekly.ROLLING_7D)
    standalone = StructuredCall.objects.filter(
        model_name__startswith="gemini",
        inference_requests__isnull=True,
        created_at__gte=weekly.rolling_7d_start(),
    ).aggregate(total=Sum("cost_usd"))["total"] or Decimal(0)
    cap = Decimal(str(api_settings.GEMINI_WEEKLY_BUDGET_USD))
    if not cap.is_finite() or cap < 0 or spent + held + standalone + amount > cap:
        msg = f"Gemini rolling 7-day ${cap} budget exceeded"
        raise SpendDeniedError(msg)
    return context


def _reserve_fireworks(spec, amount, user, guard, identity, max_output_tokens, grant):  # noqa: C901, PLR0913, PLR0915
    from django_ergo.conversation import inference_ledger
    from django_ergo.conversation import weekly_budgets as weekly
    from django_ergo.conversation.models import InferenceRequest
    from django_ergo.conversation.spend_guard import authorize
    from django_ergo.conversation.spend_guard import paid_dispatch_problem
    from django_ergo.conversation.spend_guard import provider_switched_off
    from django_ergo.conversation.spend_guard import reserve

    price = exact_price("fireworks", spec.model)
    if price is None:
        msg = "Missing Fireworks tariff"
        raise SpendDeniedError(msg)

    def budget_check():
        if provider_switched_off("fireworks"):
            msg = "Fireworks provider is switched off"
            raise SpendDeniedError(msg)
        if problem := paid_dispatch_problem(legacy=False):
            raise SpendDeniedError(problem)
        pool = grant.pool
        inference_ledger._lock(pool.name)  # noqa: SLF001 -- shared pool lock
        context = weekly.reservation_context(identity, amount, required=False)
        if (
            pool.daily_usd_cap is not None
            and inference_ledger.spent_today(pool.name) + amount > pool.daily_usd_cap
        ):
            msg = "Private pool daily cap exceeded"
            raise SpendDeniedError(msg)
        if context and context["provider_family"].pk != "fireworks":
            msg = "Fireworks provider account required"
            raise SpendDeniedError(msg)
        return context

    fields = {
        "purpose": spec.kind[:32],
        "selector": grant.selector,
        "rates": price.snapshot(),
    }
    if guard is None:
        with transaction.atomic():
            weekly.lock_family("fireworks")
            context = budget_check()
            return InferenceRequest.objects.create(
                provider="fireworks",
                vendor="fireworks",
                model=spec.model,
                pool=grant.pool.name,
                bot_name=grant.bot,
                cost_status="pending",
                billing_mode="api",
                reserved_usd=amount,
                user=user,
                **fields,
                **context,
            ).pk
    if guard.deny_reason:
        raise SpendDeniedError(guard.deny_reason)
    if guard.user_id is not None and (user is None or user.pk != guard.user_id):
        msg = "Decisions spend guard belongs to another user"
        raise SpendDeniedError(msg)
    captured = getattr(guard.current, "identity", "") or guard.transport_identity
    try:
        family = weekly.family_of(captured) if captured else ""
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        msg = "Invalid Decisions spend guard identity"
        raise SpendDeniedError(msg) from exc
    if (
        guard.model != spec.model
        or guard.pool != grant.pool.name
        or guard.provider != "fireworks"
        or family != "fireworks"
    ):
        msg = "Decisions spend guard provider/model mismatch"
        raise SpendDeniedError(msg)
    terms = authorize(
        grant_id=guard.grant_id, user_id=guard.user_id, current=guard.current
    )
    authorized_price = (
        terms.prices.get(f"{guard.provider}/{spec.model}")
        if terms.prices is not None
        else guard.price or price
    )
    if authorized_price != price:
        msg = "Fireworks tariff mismatch"
        raise SpendDeniedError(msg)
    guard.attempts += 1
    return reserve(
        grant_id=guard.grant_id,
        provider=guard.provider,
        model=spec.model,
        amount=amount,
        user_id=guard.user_id,
        fields={
            **fields,
            "user_id": guard.user_id,
            "bot_name": (guard.bot or "")[:100],
            "attempt": guard.attempts,
        },
        current=guard.current,
        output_tokens=max_output_tokens,
        price=price,
        provider_families=("fireworks",),
        reservation_check=budget_check,
    )


def _reserve_inference(spec, amount, user, guard, identity, max_output_tokens, grant):  # noqa: PLR0913
    from django_ergo.conversation import weekly_budgets as weekly
    from django_ergo.conversation.models import InferenceRequest
    from django_ergo.conversation.spend_guard import authorize
    from django_ergo.conversation.spend_guard import reserve

    if spec.model.startswith("accounts/fireworks/"):
        return _reserve_fireworks(
            spec, amount, user, guard, identity, max_output_tokens, grant
        )
    price = exact_price("google", spec.model)
    _check_price(price)
    fields = {
        "purpose": spec.kind[:32],
        "selector": f"google/{spec.model}"[:200],
        "rates": price.snapshot(),
    }
    if guard is None:
        with transaction.atomic():
            weekly.lock_family("google")
            context = _shared_budget_context(amount, identity)
            return InferenceRequest.objects.create(
                provider="google",
                vendor="google",
                model=spec.model,
                pool="decisions:google",
                # This standalone API ledger has its own shared Gemini cap.
                # Before enrollment it is excluded from ambiguous grant history.
                billing_mode="api",
                reserved_usd=amount,
                user=user,
                **fields,
                **context,
            ).pk
    if guard.deny_reason:
        raise SpendDeniedError(guard.deny_reason)
    if guard.user_id is not None and (user is None or user.pk != guard.user_id):
        msg = "Decisions spend guard belongs to another user"
        raise SpendDeniedError(msg)
    captured = getattr(guard.current, "identity", "") or guard.transport_identity
    try:
        family = weekly.family_of(captured) if captured else ""
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        msg = "Invalid Decisions spend guard identity"
        raise SpendDeniedError(msg) from exc
    if (
        guard.model != spec.model
        or guard.provider
        in {"openai", "anthropic", "claude", "fireworks", "fireworks_metered"}
        or (captured and family != "google")
        or (not family and guard.provider not in {"google", "studio-gemini"})
    ):
        msg = "Decisions spend guard provider/model does not match the Google request"
        raise SpendDeniedError(msg)
    # These functions own their transactions: authority revocations must commit
    # even when authorization/reservation subsequently refuses the dispatch.
    terms = authorize(
        grant_id=guard.grant_id, user_id=guard.user_id, current=guard.current
    )
    price = guard.price or price
    if terms.prices is not None:
        price = terms.prices.get(f"{guard.provider}/{spec.model}")
    _check_price(price)
    guard.attempts += 1
    return reserve(
        grant_id=guard.grant_id,
        provider=guard.provider,
        model=spec.model,
        amount=amount,
        user_id=guard.user_id,
        fields={
            **fields,
            "rates": price.snapshot(),
            "user_id": guard.user_id,
            "bot_name": (guard.bot or "")[:100],
            "selector": f"{guard.provider}/{spec.model}"[:200],
            "attempt": guard.attempts,
        },
        current=guard.current,
        output_tokens=0,
        price=price,
        provider_families=("google",),
        reservation_check=lambda: _shared_budget_context(amount, captured or identity),
    )


def begin(  # noqa: PLR0913
    spec,
    fingerprint,
    amount,
    *,
    user,
    metadata,
    persist,
    paid,
    guard=None,
    identity="",
    max_output_tokens=0,
    grant=None,
):
    reservation = Reservation(
        f"decision:{uuid.uuid4()}", amount if paid else Decimal(0), paid=paid
    )
    if not paid and not persist:
        return reservation

    from django_ergo.decisions.models import DecisionCall

    if paid:
        from django_ergo.conversation.models import InferenceOutcome
        from django_ergo.conversation.spend_guard import _finish

        assert_dispatch_outside_atomic()
        reservation.inference_id = _reserve_inference(
            spec, amount, user, guard, identity, max_output_tokens, grant
        )
    try:
        with transaction.atomic():
            if paid:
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
    except BaseException:
        if reservation.inference_id is not None:
            _finish(
                reservation.inference_id,
                outcome=InferenceOutcome.NOT_SENT,
                cost_usd=Decimal(0),
                cost_status="priced",
                error="Decisions audit creation failed before dispatch",
            )
        raise
    return reservation


def finish(reservation, spec, result, *, user, metadata):
    if reservation.inference_id is None and reservation.row is None:
        return

    from django_ergo.decisions.types import DecisionErrorCode

    not_sent = result.error_code in {
        DecisionErrorCode.MISSING_CREDENTIALS,
        DecisionErrorCode.INVALID_INPUT,
    }
    cost = Decimal(0) if not_sent else result.cost_usd
    known = cost is not None
    with transaction.atomic():
        if reservation.inference_id:
            from django_ergo.conversation.models import InferenceOutcome
            from django_ergo.conversation.spend_guard import _finish

            _finish(
                reservation.inference_id,
                outcome=InferenceOutcome.NOT_SENT
                if not_sent
                else (InferenceOutcome.OK if result.ok else InferenceOutcome.ERROR),
                cost_usd=cost,
                cost_status="not_sent"
                if not_sent
                else ("priced" if known else "unknown"),
                prompt_tokens=result.input_tokens,
                cached_tokens=result.input_tokens_by_modality.get("cached_input"),
                output_tokens=result.output_tokens,
                error=result.error_message,
            )
            _ledger(
                reservation,
                spec,
                user,
                metadata,
                released=known,
                cost_usd=cost,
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
    # Scope JSON references in SQL before fetching the response blob. Missing
    # and JSON-null refs are the same empty scope; the string "None" is distinct.
    for name in ("project_ref", "job_ref"):
        value = metadata.get(name)
        if value is None or value == "":
            rows = rows.filter(
                Q(**{f"metadata__{name}__isnull": True})
                | Q(**{f"metadata__{name}": None})
                | Q(**{f"metadata__{name}": ""})
            )
        else:
            rows = rows.filter(**{f"metadata__{name}": value})
    return rows.values_list("cached_response", flat=True).first()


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
