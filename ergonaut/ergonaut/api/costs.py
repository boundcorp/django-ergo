"""Spending: every structured call's tokens, priced with django_ergo.pricing.

    GET /api/costs?days=7&limit=200

Totals by kind, with chat replies (bot turns) split by bot, plus totals by
model and by day. Tokens and cost are split into uncached input, cache writes,
cache reads and output, each priced at its own rate. Superusers see everyone's calls; others see their own.

``GET /api/sessions/{id}/usage?hours=6`` is one chat's token usage per
hour (rolling hours ending now) for the sparkline in the chat header: its own
structured calls, and separately the coding agents its workers ran.

A call that ran for a chat without being one of its turns (a browser task's
driver, a look at an attachment) has no session of its own but names the
chat in ``metadata["session"]``; it counts for that chat and its bot.

``private`` breaks recorded private pool API spend (``private_pools`` in
providers.yaml) down by pool, provider, exact model and bot, from the
per-request ``InferenceRequest`` ledger. It is not a reconciled invoice.
"""

from __future__ import annotations

import heapq
import uuid
from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, localcontext

from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Count,
    F,
    FloatField,
    JSONField,
    Max,
    Min,
    Q,
    Sum,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, Coalesce, TruncDate
from django.utils import timezone
from django_ergo.bots.registry import may_use
from django_ergo.conversation.chat_reply import CHAT_REPLY_KIND
from django_ergo.conversation.models import (
    AgentUsage,
    ConversationSession,
    InferenceOutcome,
    InferenceRequest,
    StructuredCall,
)
from django_ergo.costs.coverage import coverage_manifest
from django_ergo.costs.ledger import summarize_costs
from django_ergo.pricing import Price, price_for
from ninja import Router, Schema
from ninja.errors import HttpError

from ergonaut.api.auth import user_auth
from ergonaut.api.bots import registry, uuid_or_404, visible_sessions

router = Router(tags=["costs"], auth=user_auth)


def _historical_price(model: str, cache_writes: int = 0) -> Price | None:
    """Price aggregate rows with an unambiguous configured tariff as fallback."""
    price = price_for(model)
    if price is not None:
        return price
    from django_ergo.bots import webhooks
    from django_ergo.conversation.inference_policy import names_private_model

    if not model or names_private_model(model):
        return None
    active = webhooks.get_registry()
    if active is None:
        return None
    providers = active.latest().providers
    found = providers.find(model)
    if found:
        candidates = [found[1]]
    elif "/" not in model:
        candidates = [entry for entry in providers.models() if entry.name == model]
    else:
        candidates = []
    if len(candidates) != 1 or candidates[0].price is None:
        return None
    tariff = candidates[0].price
    if cache_writes and tariff.cache_write is None:
        return None
    return Price(
        input=float(tariff.input),
        output=float(tariff.output),
        cache_write=float(tariff.cache_write if tariff.cache_write is not None else tariff.input),
        cache_read=float(tariff.cached),
    )


class Bucket(Schema):
    name: str
    calls: int
    # Uncached input only; cache writes and reads are counted separately.
    input_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    output_tokens: int
    reasoning_tokens: int = 0  # part of output_tokens (billed as output)
    input_cost: float
    cache_write_cost: float
    cache_read_cost: float
    output_cost: float
    cost: float
    unpriced_calls: int
    subscription_calls: int


class DayOut(Schema):
    date: str
    cost: float
    calls: int


class UsageHeadline(Schema):
    threads: int
    tokens: int
    cache_hit: float
    main_chats: float
    subscription: float
    api_spend: float
    compaction: float


class UsageThread(Schema):
    id: str
    title: str
    bot: str
    model: str
    role: str
    subscription: bool
    input_tokens: int
    output_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    tokens: int
    cache_hit: float
    share: float
    cost: float


class UsageOut(Schema):
    headline: UsageHeadline
    threads: list[UsageThread]


class AgentHeadline(Schema):
    sessions: int
    tokens: int
    cache_hit: float
    projects: int = 0
    cost: float = 0.0  # API-equivalent list price; agents run on subscriptions
    priced_rows: int = 0
    unpriced_rows: int = 0
    billed_usd: float | None = None  # The usage aggregate is not an invoice.


class AgentUsageRow(Schema):
    worker_id: str
    worker_title: str
    agent: str
    model: str
    chat_id: str
    chat_title: str
    bot: str
    worker_status: str
    input_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    output_tokens: int
    reasoning_tokens: int
    tokens: int
    cache_hit: float
    requests: int
    project_key: str = ""
    project: str = ""
    project_remote: str = ""
    branch: str = ""
    cost: float = 0.0
    priced: bool = False
    # Lifetime totals of this worker/model, selected because it was active in the window.
    first_at: str | None = None
    last_at: str | None = None
    spillover: bool = False  # began before the window: tokens are not window-clipped


class AgentProject(Schema):
    """Agent work in one repository: every worktree and clone of one remote."""

    key: str
    name: str
    remote: str
    workers: int
    agents: list[str]
    models: list[str]
    input_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    output_tokens: int
    tokens: int
    cache_hit: float
    requests: int
    cost: float
    unpriced_models: list[str]
    last_at: str | None


class AgentsOut(Schema):
    headline: AgentHeadline
    rows: list[AgentUsageRow]
    by_project: list[AgentProject] = []


class PrivateSpendRow(Schema):
    """API-billed private pool requests for one (pool, provider, model, bot)."""

    pool: str
    provider: str
    model: str
    bot: str
    billing_mode: str
    requests: int  # HTTP attempts recorded, including those refused before sending
    sent: int  # attempts that reached (or may have reached) the provider
    prompt_tokens: int
    cached_tokens: int
    output_tokens: int
    reasoning_tokens: int = 0  # part of output_tokens
    cost: float  # priced attempts only
    unknown_cost_requests: int  # sent, but no price or no usage: cost unknown, not 0
    unsettled_reserved: float  # worst-case reservations still held for those


class PrivateSpendOut(Schema):
    cost: float
    unknown_cost_requests: int
    rows: list[PrivateSpendRow]


class UsageHour(Schema):
    start: str  # ISO time the hour starts; it ends at the next one's start (or ``until``)
    thread_tokens: int  # the chat's own calls: turns, compaction, titles
    agent_tokens: int  # coding agents run by the chat's workers (includes the estimated part)
    agent_tokens_estimated: int = 0  # the part derived from Orca session-file scans


class AgentUsageCoverage(Schema):
    # A zero recorded total does not establish that no agent tokens were used.
    status: str = "partial"
    excluded: list[str] = ["native_session", "legacy"]
    estimated: list[str] = ["orca"]
    collection: str = "periodic"
    zero_is_conclusive: bool = False


class SessionUsageOut(Schema):
    until: str
    hours: list[UsageHour]
    thread_tokens: int
    agent_tokens: int
    agent_tokens_estimated: int = 0
    agent_usage_complete: bool = False
    agent_usage_coverage: AgentUsageCoverage = AgentUsageCoverage()


class UsageTokenParts(Schema):
    input_tokens: int
    output_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int


class UsageHistoryTotals(Schema):
    thread: UsageTokenParts
    agents: UsageTokenParts
    agents_estimated: UsageTokenParts


class UsageDay(Schema):
    date: str
    thread_tokens: int
    agent_tokens: int
    agent_tokens_estimated: int = 0


class UsageModel(Schema):
    model: str
    thread_tokens: int
    agent_tokens: int
    agent_tokens_estimated: int = 0


class SessionUsageHistoryOut(Schema):
    until: str
    timezone: str
    days: list[UsageDay]
    all_time: UsageHistoryTotals
    models: list[UsageModel]
    agent_usage_complete: bool = False
    agent_usage_coverage: AgentUsageCoverage = AgentUsageCoverage()


class CostsOut(Schema):
    days: int
    since: str = ""
    until: str = ""
    timezone: str = "UTC"
    total: Bucket
    by_kind: list[Bucket]
    chat_reply_by_bot: list[Bucket]
    by_model: list[Bucket]
    by_day: list[DayOut]
    unpriced_models: list[str]
    agents: AgentsOut
    usage: UsageOut
    private: PrivateSpendOut
    estimate: EstimateOut


DEFAULT_COST_DAYS = 7
MAX_COST_DAYS = 366
DEFAULT_COST_LIMIT = 200
MAX_COST_LIMIT = 1000
STREAM_CHUNK_SIZE = 500
SESSION_LOOKUP_CHUNK = 1000


def _private_spend(requests) -> dict:
    sent_q = ~Q(outcome=InferenceOutcome.NOT_SENT)
    priced_q = sent_q & Q(cost_status="priced", cost_usd__isnull=False)
    unknown_q = sent_q & ~(Q(cost_status="priced") & Q(cost_usd__isnull=False))
    grouped = (
        requests.values("pool", "provider", "model", "bot_name")
        .annotate(
            billing_mode=Min("billing_mode"),
            requests=Count("id"),
            sent=Count("id", filter=sent_q),
            prompt_tokens=Coalesce(Sum("prompt_tokens", filter=sent_q), 0),
            cached_tokens=Coalesce(Sum("cached_tokens", filter=sent_q), 0),
            output_tokens=Coalesce(Sum("output_tokens", filter=sent_q), 0),
            reasoning_tokens=Coalesce(Sum("reasoning_tokens", filter=sent_q), 0),
            cost=Coalesce(Sum("cost_usd", filter=priced_q), Decimal(0)),
            unknown_cost_requests=Count("id", filter=unknown_q),
            unsettled_reserved=Coalesce(Sum("reserved_usd", filter=unknown_q), Decimal(0)),
        )
        .iterator(chunk_size=STREAM_CHUNK_SIZE)
    )
    ordered = [
        {
            "pool": row["pool"],
            "provider": row["provider"],
            "model": row["model"],
            "bot": row["bot_name"],
            "billing_mode": row["billing_mode"] or "api",
            "requests": row["requests"],
            "sent": row["sent"],
            "prompt_tokens": row["prompt_tokens"],
            "cached_tokens": row["cached_tokens"],
            "output_tokens": row["output_tokens"],
            "reasoning_tokens": row["reasoning_tokens"],
            "cost": float(row["cost"]),
            "unknown_cost_requests": row["unknown_cost_requests"],
            "unsettled_reserved": float(row["unsettled_reserved"]),
        }
        for row in grouped
    ]
    ordered.sort(key=lambda r: (-r["cost"], r["pool"], r["model"], r["bot"]))
    return {
        "cost": sum(r["cost"] for r in ordered),
        "unknown_cost_requests": sum(r["unknown_cost_requests"] for r in ordered),
        "rows": ordered,
    }


# (bucket token key, StructuredCall field, Price attribute)
PARTS = (
    ("input", "input_tokens", "input"),
    ("cache_write", "cache_creation_input_tokens", "cache_write"),
    ("cache_read", "cache_read_input_tokens", "cache_read"),
    ("output", "output_tokens", "output"),
)


def _empty(name: str) -> dict:
    bucket = {
        "name": name,
        "calls": 0,
        "cost": 0.0,
        "unpriced_calls": 0,
        "subscription_calls": 0,
        "reasoning_tokens": 0,
    }
    for part, _, _ in PARTS:
        bucket[f"{part}_tokens"] = 0
        bucket[f"{part}_cost"] = 0.0
    return bucket


def _sorted(buckets: dict) -> list[dict]:
    return sorted(buckets.values(), key=lambda b: (-b["cost"], -b["calls"], b["name"]))


def _tokens(bucket: dict) -> int:
    return sum(bucket[f"{part}_tokens"] for part, _, _ in PARTS)


def _cache_hit(bucket: dict) -> float:
    denominator = bucket["input_tokens"] + bucket["cache_write_tokens"] + bucket["cache_read_tokens"]
    return bucket["cache_read_tokens"] / denominator if denominator else 0.0


def _for_chat(calls):
    """Calls that are a chat's turns, or ran for it (``metadata["session"]``)."""
    return calls.annotate(for_chat=KeyTextTransform("session", "metadata"))


def _of_chats(calls, sessions):
    """``calls`` (from ``_for_chat``) that belong to one of ``sessions``."""
    ids = sessions.annotate(text_id=Cast("id", CharField())).values("text_id")
    return calls.filter(Q(session__in=sessions) | Q(session__isnull=True, for_chat__in=ids))


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def _usage(
    total: dict,
    by_session: dict[str, dict],
    main: int,
    subscription: int,
    compaction: int,
) -> dict:
    token_total = _tokens(total)
    threads = []
    for row in by_session.values():
        bucket = row.pop("bucket")
        row_tokens = _tokens(bucket)
        threads.append(
            {
                **row,
                **{f"{part}_tokens": bucket[f"{part}_tokens"] for part, _, _ in PARTS},
                "tokens": row_tokens,
                "cache_hit": _cache_hit(bucket),
                "share": row_tokens / token_total if token_total else 0.0,
                "cost": bucket["cost"],
            }
        )
    threads.sort(key=lambda row: (-row["share"], row["title"], row["id"]))
    return {
        "headline": {
            "threads": len(threads),
            "tokens": token_total,
            "cache_hit": _cache_hit(total),
            "main_chats": main / token_total if token_total else 0.0,
            "subscription": subscription / token_total if token_total else 0.0,
            "api_spend": total["cost"],
            "compaction": compaction / token_total if token_total else 0.0,
        },
        "threads": threads,
    }


AGENT_PARTS = ("input", "cache_write", "cache_read", "output")


def _hit(row: dict) -> float:
    denominator = row["input_tokens"] + row["cache_write_tokens"] + row["cache_read_tokens"]
    return row["cache_read_tokens"] / denominator if denominator else 0.0


class EstimateScope(Schema):
    """Tokens and API list-price-equivalent cost for one population (bot calls, agent rows, both).

    Costs cover priced rows only; ``unpriced_*`` say what they leave out. A list-price
    estimate is not an invoice and not subscription quota use. ``cache_hit`` is
    cache_read / (uncached input + cache writes + cache reads), output excluded; None when
    that denominator is 0 (nothing recorded), which is not the same as a 0% hit rate."""

    rows: int
    input_tokens: int  # uncached input
    cache_write_tokens: int
    cache_read_tokens: int
    output_tokens: int
    tokens: int
    cache_denominator: int
    cache_hit: float | None
    list_cost: float
    input_cost: float
    cache_write_cost: float
    cache_read_cost: float
    output_cost: float
    priced_rows: int
    unpriced_rows: int
    priced_tokens: int
    unpriced_tokens: int
    unpriced_models: list[str]
    no_usage_rows: int  # rows with no token data; usage and cost are unknown
    exact_window: bool  # False: rows are lifetime totals selected by activity in the window
    spillover_rows: int = 0  # lifetime rows that began before ``since``
    spillover_tokens: int = 0
    first_at: str | None = None
    last_at: str | None = None


class EstimateOut(Schema):
    """List-price-equivalent view over the same window for bot calls and coding agents."""

    basis: str
    bot: EstimateScope
    agents: EstimateScope
    combined: EstimateScope


def _scope() -> dict:
    return {
        "rows": 0,
        "tokens": 0,
        "list_cost": 0.0,
        "priced_rows": 0,
        "unpriced_rows": 0,
        "priced_tokens": 0,
        "unpriced_tokens": 0,
        "unpriced_models": set(),
        "no_usage_rows": 0,
        "spillover_rows": 0,
        "spillover_tokens": 0,
        "first_at": None,
        "last_at": None,
        **{f"{part}_tokens": 0 for part in AGENT_PARTS},
        **{f"{part}_cost": 0.0 for part in AGENT_PARTS},
    }


def _scope_add(scope: dict, counts: dict[str, int], parts: dict[str, float] | None, model: str) -> None:
    tokens = sum(counts.values())
    scope["rows"] += 1
    scope["tokens"] += tokens
    for part in AGENT_PARTS:
        scope[f"{part}_tokens"] += counts[part]
    if not tokens:
        scope["no_usage_rows"] += 1
        return
    if parts is None:
        scope["unpriced_rows"] += 1
        scope["unpriced_tokens"] += tokens
        scope["unpriced_models"].add(model or "(unknown)")
        return
    scope["priced_rows"] += 1
    scope["priced_tokens"] += tokens
    for part in AGENT_PARTS:
        scope[f"{part}_cost"] += parts.get(part, 0.0)
    scope["list_cost"] += sum(parts.values())


def _scope_stamp(scope: dict, first, last) -> None:
    for key, at, better in (("first_at", first, min), ("last_at", last, max)):
        if at is not None:
            scope[key] = at if scope[key] is None else better(scope[key], at)


def _scope_out(scope: dict, exact_window: bool) -> dict:
    denominator = scope["input_tokens"] + scope["cache_write_tokens"] + scope["cache_read_tokens"]
    return {
        **scope,
        "cache_denominator": denominator,
        "cache_hit": scope["cache_read_tokens"] / denominator if denominator else None,
        "unpriced_models": sorted(scope["unpriced_models"]),
        "exact_window": exact_window,
        "first_at": scope["first_at"].isoformat() if scope["first_at"] else None,
        "last_at": scope["last_at"].isoformat() if scope["last_at"] else None,
    }


def _merge_scopes(*scopes: dict) -> dict:
    merged = _scope()
    for scope in scopes:
        for key, value in scope.items():
            if key == "unpriced_models":
                merged[key] |= value
            elif key in ("first_at", "last_at"):
                _scope_stamp(merged, value if key == "first_at" else None, value if key == "last_at" else None)
            else:
                merged[key] += value
    return merged


LOCAL_SHELL_SOURCE = "local_shell_run_v1"
ORCA_SOURCE = "orca"
AGENT_SOURCES = (LOCAL_SHELL_SOURCE, ORCA_SOURCE)
AGENT_FIELDS = tuple(f"{part}_tokens" for part in AGENT_PARTS)


def _spread(bins: list[int], since, hour: timedelta, first, last, tokens: int) -> None:
    """Add ``tokens`` spent evenly over [first, last] to the hours they overlap."""
    first = first or last
    span = (last - first).total_seconds()
    if span <= 0:
        index = int((last - since) / hour)
        if index >= 0:
            bins[min(index, len(bins) - 1)] += tokens
        return
    for index in range(len(bins)):
        start = since + index * hour
        overlap = (min(start + hour, last) - max(start, first)).total_seconds()
        if overlap > 0:
            bins[index] += round(tokens * overlap / span)


@router.get("/sessions/{session_id}/usage", response=SessionUsageOut)
def session_usage(request, session_id: str, hours: int = 6):
    """Direct chat calls and provenance-marked worker-run totals over rolling hours.

    Orca-derived worker totals are included as estimates (``agent_tokens_estimated``).
    Agent history is incomplete; native-session events and legacy aggregates have
    no reliable thread ownership and are deliberately excluded.
    """
    session = visible_sessions(request.auth).filter(id=uuid_or_404(session_id)).first()
    if session is None:
        raise HttpError(404, "No such session")
    hours = max(1, min(hours, 48))
    hour = timedelta(hours=1)
    until = timezone.now()
    since = until - hours * hour
    thread = [0] * hours
    agents = [0] * hours
    estimated = [0] * hours

    def slot(at) -> int:
        return min(hours - 1, int((at - since) / hour))

    fields = [field for _, field, _ in PARTS]
    own = _of_chats(_for_chat(StructuredCall.objects.all()), ConversationSession.objects.filter(pk=session.pk))
    for row in own.filter(created_at__gte=since, created_at__lte=until).values_list("created_at", *fields):
        thread[slot(row[0])] += sum(n or 0 for n in row[1:])

    totals = AgentUsage.objects.filter(session=session, source__in=AGENT_SOURCES, last_at__gte=since)
    for usage in totals:
        tokens = sum(getattr(usage, field) for field in AGENT_FIELDS)
        # Orca rows are cwd/time scans of session files: placement and totals are estimates.
        bins = estimated if usage.source == ORCA_SOURCE else agents
        _spread(bins, since, hour, usage.first_at, min(usage.last_at, until), tokens)

    return {
        "until": until.isoformat(),
        "hours": [
            {
                "start": (since + index * hour).isoformat(),
                "thread_tokens": thread[index],
                "agent_tokens": agents[index] + estimated[index],
                "agent_tokens_estimated": estimated[index],
            }
            for index in range(hours)
        ],
        "thread_tokens": sum(thread),
        "agent_tokens": sum(agents) + sum(estimated),
        "agent_tokens_estimated": sum(estimated),
    }


@router.get("/sessions/{session_id}/usage/history", response=SessionUsageHistoryOut)
def session_usage_history(request, session_id: str):
    """Seven UTC calendar days and all-time recorded totals for a chat.

    Local-shell run aggregates and Orca-derived estimates contribute agent tokens;
    the Orca part is reported separately. Native events and legacy aggregates are
    excluded. Agent history remains incomplete, including for deleted workers.
    """
    session = visible_sessions(request.auth).filter(id=uuid_or_404(session_id)).first()
    if session is None:
        raise HttpError(404, "No such session")
    until = timezone.now().astimezone(UTC)
    today = until.date()
    since = datetime.combine(today - timedelta(days=6), time.min, tzinfo=UTC)
    day = timedelta(days=1)
    days = [
        {
            "date": (since + index * day).date().isoformat(),
            "thread_tokens": 0,
            "agent_tokens": 0,
            "agent_tokens_estimated": 0,
        }
        for index in range(7)
    ]
    models = defaultdict(lambda: {"thread_tokens": 0, "agent_tokens": 0, "agent_tokens_estimated": 0})
    all_time = {scope: {field: 0 for field in AGENT_FIELDS} for scope in ("thread", "agents", "agents_estimated")}
    own = _of_chats(_for_chat(StructuredCall.objects.all()), ConversationSession.objects.filter(pk=session.pk))
    # The versioned source marks totals collected only from explicitly owned run
    # transcripts. The session FK survives worker deletion. Never infer event
    # ownership from thread links, cwd, or the mutable legacy run_session field.
    totals = AgentUsage.objects.filter(session=session, source=LOCAL_SHELL_SOURCE)
    orca = AgentUsage.objects.filter(session=session, source=ORCA_SOURCE)
    call_fields = [field for _, field, _ in PARTS]

    def grouped(query, model_field, fields, scope):
        key = {"thread": "thread_tokens", "agents": "agent_tokens", "agents_estimated": "agent_tokens_estimated"}[scope]
        sums = {f"sum_{index}": Sum(field) for index, field in enumerate(fields)}
        for row in query.values(model_field).annotate(**sums):
            counts = [row[f"sum_{index}"] or 0 for index in range(len(fields))]
            for part, value in zip((part for part, _, _ in PARTS), counts):
                all_time[scope][f"{part}_tokens"] += value
            bucket = models[row[model_field] or ""]
            bucket[key] += sum(counts)
            if scope == "agents_estimated":  # estimates are part of the agent total
                bucket["agent_tokens"] += sum(counts)
                for part, value in zip(AGENT_FIELDS, counts):
                    all_time["agents"][part] += value

    grouped(own, "model_name", call_fields, "thread")
    grouped(totals, "model", AGENT_FIELDS, "agents")
    grouped(orca, "model", AGENT_FIELDS, "agents_estimated")

    def daily(query, date_field, fields, key):
        sums = {f"sum_{index}": Sum(field) for index, field in enumerate(fields)}
        rows = (
            query.filter(**{f"{date_field}__gte": since, f"{date_field}__lte": until})
            .annotate(usage_date=TruncDate(date_field, tzinfo=UTC))
            .values("usage_date")
            .annotate(**sums)
        )
        for row in rows:
            index = (row["usage_date"] - since.date()).days
            days[index][key] += sum(row[f"sum_{i}"] or 0 for i in range(len(fields)))

    daily(own, "created_at", call_fields, "thread_tokens")
    bins = {False: [0] * 7, True: [0] * 7}
    active = AgentUsage.objects.filter(session=session, source__in=AGENT_SOURCES, last_at__gte=since).filter(
        Q(first_at__lte=until) | Q(first_at__isnull=True)
    )
    for usage in active:
        tokens = sum(getattr(usage, field) for field in AGENT_FIELDS)
        _spread(bins[usage.source == ORCA_SOURCE], since, day, usage.first_at, min(usage.last_at, until), tokens)
    for index in range(7):
        days[index]["agent_tokens"] += bins[False][index] + bins[True][index]
        days[index]["agent_tokens_estimated"] += bins[True][index]
    return {
        "until": until.isoformat(),
        "timezone": "UTC",
        "days": days,
        "all_time": all_time,
        "models": [{"model": model, **counts} for model, counts in sorted(models.items())],
    }


def _add_counts(
    bucket: dict,
    *,
    count: int,
    subscription_count: int,
    tokens: dict[str, int],
    reasoning_tokens: int,
    costs: dict[str, float] | None,
) -> None:
    bucket["calls"] += count
    bucket["subscription_calls"] += subscription_count
    for part, _, _ in PARTS:
        bucket[f"{part}_tokens"] += tokens[part]
    bucket["reasoning_tokens"] += reasoning_tokens
    if costs is None:
        bucket["unpriced_calls"] += count
        return
    for part, value in costs.items():
        bucket[f"{part}_cost"] += value
    bucket["cost"] += sum(costs.values())


def _session_info_map(session_ids: set[str]) -> dict[str, dict]:
    """Fetch only display metadata for the referenced sessions, never full JSON blobs."""
    valid = [sid for sid in session_ids if _is_uuid(sid)]
    found: dict[str, dict] = {}
    for offset in range(0, len(valid), SESSION_LOOKUP_CHUNK):
        chunk = valid[offset : offset + SESSION_LOOKUP_CHUNK]
        for row in (
            ConversationSession.objects.filter(id__in=chunk)
            .annotate(
                meta_title=KeyTextTransform("title", "metadata"),
                meta_role=KeyTextTransform("bot_role", "metadata"),
            )
            .values("id", "bot_name", "user_title", "transport_type", "meta_title", "meta_role")
        ):
            sid = str(row["id"])
            bot_name = row["bot_name"] or ""
            found[sid] = {
                "id": sid,
                "title": row["user_title"] or row["meta_title"] or f"{bot_name or 'Bot'} main",
                "bot": bot_name or "(no bot)",
                "role": row["meta_role"] or "",
                "subscription": row["transport_type"] == "cli",
            }
    return found


def _grouped_call_rows(calls_qs):
    """Aggregate StructuredCall rows in PostgreSQL without loading transcripts/prompts/metadata blobs."""
    voice_recorded = Q(kind="voice_transcription") & Q(cost_usd__isnull=False)
    other_recorded = (
        ~Q(kind="voice_transcription")
        & Q(cost_usd__isnull=False)
        & Q(metadata__has_key="cost_parts")
        & ~Q(metadata__cost_parts=Value(None, JSONField()))
        & ~Q(metadata__cost_parts={})
    )
    recorded_q = voice_recorded | other_recorded
    no_usage_q = Q(
        input_tokens=0,
        output_tokens=0,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )
    return (
        calls_qs.annotate(
            call_date=TruncDate("created_at", tzinfo=UTC),
            for_chat_id=Case(
                When(session_id__isnull=True, then=KeyTextTransform("session", "metadata")),
                default=Value(""),
                output_field=CharField(),
            ),
            has_recorded_cost=Case(
                When(recorded_q, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
            has_cache_writes=Case(
                When(cache_creation_input_tokens__gt=0, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
            session_bot=F("session__bot_name"),
            session_transport=F("session__transport_type"),
            subscription_call=Case(
                When(metadata__subscription=True, then=Value(True)),
                When(metadata__subscription=False, then=Value(False)),
                When(engine_type="antigravity", then=Value(True)),
                When(session__transport_type="cli", then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
        )
        .values(
            "kind",
            "model_name",
            "call_date",
            "session_id",
            "for_chat_id",
            "session_bot",
            "session_transport",
            "subscription_call",
            "has_recorded_cost",
            "has_cache_writes",
        )
        .annotate(
            call_count=Count("id"),
            no_usage_count=Count("id", filter=no_usage_q),
            input_tokens=Coalesce(Sum("input_tokens"), 0),
            cache_write_tokens=Coalesce(Sum("cache_creation_input_tokens"), 0),
            cache_read_tokens=Coalesce(Sum("cache_read_input_tokens"), 0),
            output_tokens=Coalesce(Sum("output_tokens"), 0),
            reasoning_tokens=Coalesce(Sum("reasoning_tokens"), 0),
            rec_input=Coalesce(
                Sum(
                    Coalesce(
                        Cast(KeyTextTransform("input", KeyTransform("cost_parts", "metadata")), FloatField()),
                        Case(
                            When(kind="voice_transcription", then=Cast("cost_usd", FloatField())),
                            default=Value(0.0),
                            output_field=FloatField(),
                        ),
                    ),
                    filter=recorded_q,
                ),
                0.0,
            ),
            rec_cache_write=Coalesce(
                Sum(
                    Cast(KeyTextTransform("cache_write", KeyTransform("cost_parts", "metadata")), FloatField()),
                    filter=recorded_q,
                ),
                0.0,
            ),
            rec_cache_read=Coalesce(
                Sum(
                    Cast(KeyTextTransform("cache_read", KeyTransform("cost_parts", "metadata")), FloatField()),
                    filter=recorded_q,
                ),
                0.0,
            ),
            rec_output=Coalesce(
                Sum(
                    Cast(KeyTextTransform("output", KeyTransform("cost_parts", "metadata")), FloatField()),
                    filter=recorded_q,
                ),
                0.0,
            ),
            first_at=Min("created_at"),
            last_at=Max("created_at"),
        )
        .iterator(chunk_size=STREAM_CHUNK_SIZE)
    )


class _BoundedAgentRow:
    """Reverse-ordered wrapper so a min-heap retains the top-N rows by (-tokens, worker_title, model)."""

    __slots__ = ("key", "row")

    def __init__(self, row: dict) -> None:
        self.key = (-row["tokens"], row["worker_title"], row["model"])
        self.row = row

    def __lt__(self, other: _BoundedAgentRow) -> bool:
        return self.key > other.key


def _stream_agents_and_estimate(agent_qs, since, *, limit: int) -> tuple[dict, dict]:
    """Stream projected AgentUsage rows once, keeping O(limit) rows while preserving exact totals."""
    top_heap: list[_BoundedAgentRow] = []
    projects: dict[str, dict] = {}
    agents_scope = _scope()
    seen_workers: set[str] = set()
    total_parts = {f"{part}_tokens": 0 for part in AGENT_PARTS}
    total_tokens = 0
    total_cost = 0.0
    priced_rows = 0
    unpriced_rows = 0

    projected = (
        agent_qs.annotate(
            worker_project=KeyTransform("project", "worker__state"),
            session_meta_title=KeyTextTransform("title", "session__metadata"),
        )
        .values(
            "pk",
            "worker_id",
            "worker__title",
            "worker__status",
            "worker_project",
            "session_id",
            "session__user_title",
            "session__bot_name",
            "session_meta_title",
            "bot_name",
            "agent",
            "model",
            "input_tokens",
            "cache_write_tokens",
            "cache_read_tokens",
            "output_tokens",
            "reasoning_tokens",
            "requests",
            "first_at",
            "last_at",
        )
        .iterator(chunk_size=STREAM_CHUNK_SIZE)
    )
    for usage in projected:
        counts = {part: usage[f"{part}_tokens"] or 0 for part in AGENT_PARTS}
        row_tokens = sum(counts.values())
        price = _historical_price(usage["model"], counts["cache_write"])
        est_parts = (
            None if price is None else {part: counts[part] * getattr(price, part) / 1_000_000 for part in AGENT_PARTS}
        )
        _scope_add(agents_scope, counts, est_parts, usage["model"])
        _scope_stamp(agents_scope, usage["first_at"], usage["last_at"])
        if usage["first_at"] is None or usage["first_at"] < since:
            agents_scope["spillover_rows"] += 1
            agents_scope["spillover_tokens"] += row_tokens

        cost = None if (not row_tokens or est_parts is None) else sum(est_parts.values())
        project = usage["worker_project"] if isinstance(usage["worker_project"], dict) else {}
        worker_id = str(usage["worker_id"] or "")
        session_bot = usage["session__bot_name"] or ""
        row = {
            "worker_id": worker_id,
            "worker_title": usage["worker__title"] if usage["worker_id"] is not None else "(deleted worker)",
            "agent": usage["agent"],
            "model": usage["model"],
            "chat_id": str(usage["session_id"]),
            "chat_title": usage["session__user_title"] or usage["session_meta_title"] or f"{session_bot or 'Bot'} main",
            "bot": usage["bot_name"],
            "worker_status": usage["worker__status"] if usage["worker_id"] is not None else "deleted",
            **{f"{part}_tokens": counts[part] for part in AGENT_PARTS},
            "reasoning_tokens": usage["reasoning_tokens"] or 0,
            "tokens": row_tokens,
            "requests": usage["requests"] or 0,
            "project_key": str(project.get("key") or ""),
            "project": str(project.get("name") or ""),
            "project_remote": str(project.get("remote") or ""),
            "branch": str(project.get("branch") or ""),
            "cost": cost or 0.0,
            "priced": cost is not None,
            "first_at": usage["first_at"].isoformat() if usage["first_at"] else None,
            "last_at": usage["last_at"].isoformat() if usage["last_at"] else None,
            "spillover": since is not None and (usage["first_at"] is None or usage["first_at"] < since),
        }
        row["cache_hit"] = _hit(row)

        seen_workers.add(worker_id)
        for part in AGENT_PARTS:
            total_parts[f"{part}_tokens"] += counts[part]
        total_tokens += row_tokens
        total_cost += row["cost"]
        if row["priced"]:
            priced_rows += 1
        else:
            unpriced_rows += 1

        wrapped = _BoundedAgentRow(row)
        if len(top_heap) < limit:
            heapq.heappush(top_heap, wrapped)
        elif wrapped.key < top_heap[0].key:
            heapq.heapreplace(top_heap, wrapped)

        key = row["project_key"]
        group = projects.setdefault(
            key,
            {
                "key": key,
                "name": row["project"] or "(no project recorded)",
                "remote": row["project_remote"],
                "workers": set(),
                "agents": set(),
                "models": set(),
                **{f"{part}_tokens": 0 for part in AGENT_PARTS},
                "requests": 0,
                "cost": 0.0,
                "unpriced_models": set(),
                "last_at": None,
            },
        )
        group["workers"].add(worker_id or f"deleted:{usage['pk']}")
        group["agents"].add(usage["agent"])
        group["models"].add(usage["model"])
        for part in AGENT_PARTS:
            group[f"{part}_tokens"] += counts[part]
        group["requests"] += row["requests"]
        group["cost"] += row["cost"]
        if cost is None:
            group["unpriced_models"].add(usage["model"])
        if usage["last_at"] and (group["last_at"] is None or usage["last_at"] > group["last_at"]):
            group["last_at"] = usage["last_at"]

    output = [item.row for item in top_heap]
    output.sort(key=lambda row: (-row["tokens"], row["worker_title"], row["model"]))
    by_project = []
    for group in projects.values():
        group["tokens"] = sum(group[f"{part}_tokens"] for part in AGENT_PARTS)
        group["cache_hit"] = _hit(group)
        group["workers"] = len(group["workers"])
        for name in ("agents", "models", "unpriced_models"):
            group[name] = sorted(group[name])
        group["last_at"] = group["last_at"].isoformat() if group["last_at"] else None
        by_project.append(group)
    # Unattributed work last, whatever its size.
    by_project.sort(key=lambda g: (not g["key"], -g["tokens"], g["name"]))
    agents_out = {
        "headline": {
            "sessions": len(seen_workers),
            "tokens": total_tokens,
            "cache_hit": _hit(total_parts),
            "projects": sum(1 for group in by_project if group["key"]),
            "cost": total_cost,
            "priced_rows": priced_rows,
            "unpriced_rows": unpriced_rows,
            "billed_usd": None,
        },
        "rows": output,
        "by_project": by_project,
    }
    return agents_out, agents_scope


@router.get("/costs", response=CostsOut)
def costs(request, days: int = DEFAULT_COST_DAYS, bot: str = "", limit: int = DEFAULT_COST_LIMIT):
    days = max(1, min(days, MAX_COST_DAYS))
    limit = max(1, min(limit, MAX_COST_LIMIT))
    until = timezone.now().astimezone(UTC)
    # Calendar-aligned UTC window: `days` UTC dates ending with today's partial day, so the
    # day series and the totals cover exactly the same instants.
    since = (until - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    calls_qs = StructuredCall.objects.filter(created_at__gte=since, created_at__lte=until)
    if not request.auth.is_superuser:
        calls_qs = calls_qs.filter(user=request.auth)
    if bot:
        calls_qs = _of_chats(_for_chat(calls_qs), ConversationSession.objects.filter(bot_name=bot))

    total = _empty("total")
    by_kind: dict[str, dict] = {}
    by_bot: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    by_day: dict[str, dict] = defaultdict(lambda: {"cost": 0.0, "calls": 0})
    unpriced: set[str] = set()
    session_buckets: dict[str, dict] = {}
    compaction_tokens = 0
    subscription_tokens = 0
    bot_scope = _scope()

    for row in _grouped_call_rows(calls_qs):
        kind = row["kind"]
        model_name = row["model_name"] or ""
        model_label = model_name or "(unknown)"
        count = row["call_count"]
        no_usage_count = row["no_usage_count"]
        tokens = {
            "input": row["input_tokens"],
            "cache_write": row["cache_write_tokens"],
            "cache_read": row["cache_read_tokens"],
            "output": row["output_tokens"],
        }
        group_tokens = sum(tokens.values())
        reasoning = row["reasoning_tokens"]
        is_subscription = row["subscription_call"] and kind != "voice_transcription"
        sub_count = count if is_subscription else 0
        if is_subscription:
            subscription_tokens += group_tokens

        if is_subscription:
            parts: dict[str, float] | None = dict.fromkeys(AGENT_PARTS, 0.0)
        elif row["has_recorded_cost"]:
            parts = {
                "input": float(row["rec_input"] or 0.0),
                "cache_write": float(row["rec_cache_write"] or 0.0),
                "cache_read": float(row["rec_cache_read"] or 0.0),
                "output": float(row["rec_output"] or 0.0),
            }
        elif kind == "voice_transcription":
            parts = None
        else:
            price = _historical_price(model_name, tokens["cache_write"])
            parts = (
                None
                if price is None
                else price.parts(
                    tokens["input"],
                    tokens["output"],
                    tokens["cache_write"],
                    tokens["cache_read"],
                    one_request=False,
                )
            )

        cost = None if parts is None else sum(parts.values())
        if parts is None:
            unpriced.add(model_label)

        _add_counts(
            total,
            count=count,
            subscription_count=sub_count,
            tokens=tokens,
            reasoning_tokens=reasoning,
            costs=parts,
        )
        _add_counts(
            by_kind.setdefault(kind, _empty(kind)),
            count=count,
            subscription_count=sub_count,
            tokens=tokens,
            reasoning_tokens=reasoning,
            costs=parts,
        )
        _add_counts(
            by_model.setdefault(model_label, _empty(model_label)),
            count=count,
            subscription_count=sub_count,
            tokens=tokens,
            reasoning_tokens=reasoning,
            costs=parts,
        )
        if kind == CHAT_REPLY_KIND:
            chat_bot = (row["session_bot"] or "") or "(no bot)"
            _add_counts(
                by_bot.setdefault(chat_bot, _empty(chat_bot)),
                count=count,
                subscription_count=sub_count,
                tokens=tokens,
                reasoning_tokens=reasoning,
                costs=parts,
            )
        if kind == "compaction":
            compaction_tokens += group_tokens

        day_key = row["call_date"].isoformat()
        day = by_day[day_key]
        day["calls"] += count
        day["cost"] += cost or 0.0

        eff_session_id = str(row["session_id"]) if row["session_id"] is not None else (row["for_chat_id"] or "")
        if eff_session_id and (row["session_id"] is not None or _is_uuid(eff_session_id)):
            entry = session_buckets.get(eff_session_id)
            if entry is None:
                entry = {"bucket": _empty(eff_session_id), "model": "(unknown)", "model_at": None}
                session_buckets[eff_session_id] = entry
            _add_counts(
                entry["bucket"],
                count=count,
                subscription_count=sub_count,
                tokens=tokens,
                reasoning_tokens=reasoning,
                costs=parts,
            )
            if model_name and (entry["model_at"] is None or row["last_at"] >= entry["model_at"]):
                entry["model"] = model_name
                entry["model_at"] = row["last_at"]

        # List-price estimate for bot calls (reuses token sums directly; no second pass).
        bot_scope["rows"] += count
        bot_scope["tokens"] += group_tokens
        for part in AGENT_PARTS:
            bot_scope[f"{part}_tokens"] += tokens[part]
        bot_scope["no_usage_rows"] += no_usage_count
        usage_rows = count - no_usage_count
        if usage_rows > 0:
            est_price = None if kind == "voice_transcription" else _historical_price(model_name, tokens["cache_write"])
            if kind == "voice_transcription" and parts is not None:
                bot_scope["priced_rows"] += usage_rows
                bot_scope["priced_tokens"] += group_tokens
                for part in AGENT_PARTS:
                    bot_scope[f"{part}_cost"] += parts.get(part, 0.0)
                bot_scope["list_cost"] += sum(parts.values())
            elif est_price is None:
                bot_scope["unpriced_rows"] += usage_rows
                bot_scope["unpriced_tokens"] += group_tokens
                bot_scope["unpriced_models"].add(model_label)
            else:
                est_parts = est_price.parts(
                    tokens["input"],
                    tokens["output"],
                    tokens["cache_write"],
                    tokens["cache_read"],
                    one_request=False,
                )
                bot_scope["priced_rows"] += usage_rows
                bot_scope["priced_tokens"] += group_tokens
                for part in AGENT_PARTS:
                    bot_scope[f"{part}_cost"] += est_parts.get(part, 0.0)
                bot_scope["list_cost"] += sum(est_parts.values())
        _scope_stamp(bot_scope, row["first_at"], row["last_at"])

    sessions_meta = _session_info_map(set(session_buckets))
    by_session: dict[str, dict] = {}
    main_tokens = 0
    for sid, entry in session_buckets.items():
        meta = sessions_meta.get(sid)
        if meta is None:
            continue
        bucket = entry["bucket"]
        session_tokens = _tokens(bucket)
        if meta["role"] != "thread":
            main_tokens += session_tokens
        by_session[sid] = {
            **meta,
            "subscription": meta["subscription"] or bucket["subscription_calls"] > 0,
            "model": entry["model"],
            "bucket": bucket,
        }

    usage_out = _usage(total, by_session, main_tokens, subscription_tokens, compaction_tokens)
    usage_out["threads"] = usage_out["threads"][:limit]

    agent_rows = AgentUsage.objects.filter(last_at__gte=since, last_at__lte=until)
    if not request.auth.is_superuser:
        agent_rows = agent_rows.filter(session__user=request.auth)
    if bot:
        agent_rows = agent_rows.filter(bot_name=bot)
    agents_out, agents_scope = _stream_agents_and_estimate(agent_rows, since, limit=limit)

    private = InferenceRequest.objects.filter(created_at__gte=since, created_at__lte=until)
    if not request.auth.is_superuser:
        private = private.filter(user=request.auth)
    if bot:
        private = private.filter(bot_name=bot)

    first_day = since.date()
    series = [
        {"date": d, **by_day.get(d, {"cost": 0.0, "calls": 0})}
        for d in ((first_day + timedelta(days=n)).isoformat() for n in range(days))
    ]
    combined = _merge_scopes(bot_scope, agents_scope)
    return {
        "days": days,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "timezone": "UTC",
        "total": total,
        "by_kind": _sorted(by_kind),
        "chat_reply_by_bot": _sorted(by_bot),
        "by_model": _sorted(by_model),
        "by_day": series,
        "unpriced_models": sorted(unpriced),
        "agents": agents_out,
        "usage": usage_out,
        "private": _private_spend(private),
        "estimate": {
            "basis": "Model-table token estimate; aggregated totals omit per-request surcharges, billed amounts unknown",
            "bot": _scope_out(bot_scope, True),
            "agents": _scope_out(agents_scope, False),
            "combined": _scope_out(combined, agents_scope["rows"] == 0),
        },
    }


class LedgerBucket(Schema):
    kind: str
    currency: str
    known_amount: str | None  # Decimal text; null = every row unknown, never "0"
    known_count: int
    unknown_count: int
    operation_count: int
    partial_period_count: int
    undated_count: int


class LedgerCoverageEntry(Schema):
    source: str
    status: str
    granularity: str
    uncertainty: str
    duplicate_rule: str


class LedgerCoverage(Schema):
    live_ingestion: bool
    complete: bool
    note: str
    sources: list[LedgerCoverageEntry]


class LedgerOut(Schema):
    days: int
    since: str
    until: str
    timezone: str = "UTC"
    bot: str = ""
    basis: str
    buckets: list[LedgerBucket]
    coverage: LedgerCoverage


LEDGER_BASIS = (
    "One status per economic operation (final > provider reported > estimate > unknown), "
    "windowed by that status's event time or overlapping resource period (not prorated). "
    "Per currency, no FX. Reservations, releases, API-equivalent and subscription are "
    "separate, not spend. Separate from the token estimate above: never add the two."
)


def _decimal_text(value) -> str | None:
    """Plain Decimal text without storage-scale zeros; None stays None (unknown)."""
    if value is None:
        return None
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


@router.get("/costs/ledger", response=LedgerOut)
def costs_ledger(request, days: int = 30, bot: str = ""):
    """Project only the owner's costs for bots they may use; superusers see every owner."""
    days = max(1, min(days, 366))
    until = timezone.now().astimezone(UTC)
    since = (until - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if request.auth.is_superuser:
        rows = summarize_costs(request.auth, bot_name=bot or None, since=since, until=until)
    else:
        allowed = {item.name for item in registry() if may_use(item, request.auth)}
        if bot and bot not in allowed:
            raise HttpError(404, f"No bot {bot!r}")
        # The projection accepts one bot at a time. Merge its currency/kind buckets
        # without ever querying rows for a bot the owner cannot access.
        combined = {}
        for name in (bot,) if bot else sorted(allowed):
            for row in summarize_costs(request.auth, bot_name=name, since=since, until=until):
                key = (row["kind"], row["currency"])
                if key not in combined:
                    combined[key] = row
                    continue
                bucket = combined[key]
                if row["known_amount"] is not None:
                    with localcontext() as context:
                        context.prec = 80
                        bucket["known_amount"] = (bucket["known_amount"] or 0) + row["known_amount"]
                for field in (
                    "known_count",
                    "unknown_count",
                    "operation_count",
                    "partial_period_count",
                    "undated_count",
                ):
                    bucket[field] += row[field]
        rows = [combined[key] for key in sorted(combined)]
    buckets = [{**row, "known_amount": _decimal_text(row["known_amount"])} for row in rows]
    return {
        "days": days,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "bot": bot,
        "basis": LEDGER_BASIS,
        "buckets": buckets,
        "coverage": coverage_manifest(),
    }
