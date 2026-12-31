"""Capability-tier routing by subscription pace, shared by chats and workers.

Tier lists define eligible models and capability/cost tie-break order, not a
provider preference. Weekly elapsed-minus-used quota drives the score, with
an urgency bonus for unused quota near reset. Short windows more than ten
percentage points ahead of pace, and exhausted windows, exclude a candidate.
Configured percentage caps still apply; when all candidates exceed a soft
cap the best non-exhausted, short-window-safe candidate remains eligible.

``current_usage`` preserves the numeric mapping passed to custom MODEL_ROUTER
callbacks, carrying timing metadata separately. Legacy tier lists, aliases,
explicit models, percentage limits and custom router signatures still work.
``routing.soft_preferences`` adds a bounded, optional fractional-score nudge.
``routing.prefer`` (provider names, in order) picks a listed provider outright
while it is eligible: past its login check, with fresh usage on every window,
under its limits and not pace-blocked. Otherwise the pace score decides.
Picks and the Routing page expose the same pace calculation and reasons.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
import time
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING

from pydantic import BaseModel
from pydantic import Field

from django_ergo.conversation import roles
from django_ergo.conversation.usage_windows import WINDOW_NAMES
from django_ergo.conversation.usage_windows import arecord_usage_windows  # noqa: F401
from django_ergo.conversation.usage_windows import claude_windows  # noqa: F401
from django_ergo.conversation.usage_windows import codex_windows  # noqa: F401
from django_ergo.conversation.usage_windows import record_usage_windows  # noqa: F401
from django_ergo.conversation.usage_windows import window_period
from django_ergo.daemon import start_daemon

if TYPE_CHECKING:
    from django_ergo.bots.providers import Providers

logger = logging.getLogger(__name__)

TIERS = ("small", "medium", "large", "xlarge")
# Names the tiers had before small/large; existing auto/low chats keep working.
TIER_ALIASES = {"low": "small", "high": "large"}
# Reasoning effort is chosen apart from the tier: a chat's effort setting
# (Bot.pick_effort), else medium, on every engine that takes one.
EFFORTS = ("low", "medium", "high", "xhigh")
DEFAULT_EFFORT = "medium"
AUTO = "auto/"
DEFAULT_MAX_USED = 98.0
USAGE_STALE_SECONDS = 15 * 60  # three missed 5-minute syncs
EXHAUSTED_PERCENT = 100
WEEK_SECONDS = 7 * 24 * 3600
SHORT_PACE_MARGIN = 0.10
CODING_PROVIDERS = frozenset(
    {"anthropic", "openai", "openai-codex", "xai-oauth", "antigravity"}
)
# The coding agents a manager may start. ``antigravity`` is Google's official
# ``agy`` CLI, run unmodified by Orca (docs/antigravity.md).
CODING_AGENTS = ("claude", "codex", "omp", "antigravity")
# Worker-only provider type -> the one agent that may run its subscription.
WORKER_AGENTS = {"omp": "omp", "antigravity": "antigravity"}
# A subscription with a native coding CLI runs only on that CLI (developer
# policy, as scoped Orca enforces): omp is for worker-only subscriptions
# without one (xai-oauth). There is no user-authorization exception today.
NATIVE_CLI = {"anthropic": "claude", "openai": "codex", "openai-codex": "codex"}

# agy model slugs, the same shape Orca passes to ``--model`` (plugins.orca.AGY_MODEL).
_AGY_SLUG = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}")
_GOOGLE_SEGMENT = re.compile(
    r"^(?:google(?:-antigravity|-vertex|-ai)?|gemini|antigravity)(?:$|[-.])",
    re.IGNORECASE,
)


def agy_model_slug(model: str) -> str:
    """The slug of an agy selector (``antigravity/<slug>`` or a bare slug), else ""."""
    slug = str(model or "").removeprefix("antigravity/")
    if not slug or "/" in slug or not _AGY_SLUG.fullmatch(slug):
        return ""
    return slug


def _google_shaped(*values: str) -> bool:
    for value in values:
        for segment in str(value or "").split("/"):
            if _GOOGLE_SEGMENT.match(segment):
                return True
    return False


def google_agent_refusal(agent: str, model: str = "", provider=None) -> str:
    """'' when this coding agent may run ``model``; else why not.

    A Google, Gemini or Antigravity provider or model runs only as Orca's
    ``antigravity`` agent, which starts the unmodified ``agy`` CLI. That
    provider is bound to that agent only. The metered Gemini API
    (``type: google``) is a chat engine, not a coding route: this refuses it
    as an agent pairing, not as chat.
    """
    agent = str(agent or "")
    model = str(model or "")
    provider_type = str(getattr(provider, "type", "") or "")
    shaped = provider_type in {"google", "antigravity"} or _google_shaped(
        model,
        str(getattr(provider, "name", "") or ""),
        str(getattr(provider, "account", "") or ""),
    )
    if agent == "antigravity":
        if provider is not None and provider_type != "antigravity":
            return (
                "agent antigravity only runs the antigravity provider "
                "(the official agy CLI)"
            )
        if model and not agy_model_slug(model):
            return f"agent antigravity only takes an agy model slug, not {model!r}"
        return ""
    if shaped:
        who = agent or "another agent"
        return (
            "Google, Gemini and Antigravity models run only through the official "
            f"agy CLI (agent: antigravity), never through {who}"
        )
    return ""


# The Gemini models an Orca ``antigravity`` worker may launch with ``agy
# --model``. From ``agy models`` on agy 1.5.27 (2026-12-10); keep it in step
# with that listing. agy also lists Claude and orchestrator ids; those are not
# Gemini coding-worker models, so they are left out on purpose.
AGY_WORKER_MODELS = frozenset(
    {
        *(f"gemini-4-neon-{e}" for e in ("low", "medium", "high", "xhigh")),
        *(f"gemini-4-carbon-{e}" for e in ("low", "medium", "high")),
        *(f"gemini-4-hydrogen-{e}" for e in ("low", "medium", "high", "xhigh")),
    }
)
# ``agy --help`` (1.5.27): --effort none|low|medium|high|xhigh|max.
AGY_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
AGY_DEFAULT = "agy default"
# Dispatch-health pacing for Google Antigravity (`agy` CLI) pre-dispatch
# readiness failures (phase `agy_starting`). Derived solely from recorded
# AgentLaunch `terminated_attempts` in the DB; never admits new candidates.
AGY_DISPATCH_FAILURE_THRESHOLD = 2
AGY_DISPATCH_FAILURE_WINDOW_SECONDS = 30 * 60
AGY_DISPATCH_DEMOTION_SECONDS = 30 * 60
AGY_DISPATCH_HEALTH_SCAN_LIMIT = 100
GROK_WORKER_MODELS = frozenset({"grok-4.6", "grok-4.7"})


def grok_model_slug(model: str) -> str:
    """The slug of an omp Grok selector (``xai-oauth/<slug>``), else ""."""
    head, sep, slug = str(model or "").partition("/")
    if not sep or head != "xai-oauth" or not slug or "/" in slug:
        return ""
    return slug


def grok_launch_refusal(model: str = "") -> str:
    """'' when an omp Grok worker may launch with this model, else why not.

    An unknown id is refused before omp starts, never swapped for another model.
    Both grok-4.6 and grok-4.7 are supported xai-oauth catalog ids; the caller
    keeps the one it named."""
    if not model:
        return ""
    slug = grok_model_slug(model)
    if not slug:
        return f"omp Grok workers take xai-oauth/<model>, not {model!r}"
    if slug not in GROK_WORKER_MODELS:
        known = ", ".join(sorted(GROK_WORKER_MODELS))
        return (
            f"omp model {slug!r} is not a supported Grok worker model "
            f"(supported: {known}); no worker was started"
        )
    return ""


def agy_launch_refusal(model: str = "", effort: str = "") -> str:
    """'' when an Orca agy worker may launch with this model and effort, else why not.

    An unknown id is refused before agy starts, never swapped for another model."""
    if model:
        slug = agy_model_slug(model)
        if not slug:
            return f"agent antigravity only takes an agy model slug, not {model!r}"
        if slug not in AGY_WORKER_MODELS:
            known = ", ".join(sorted(AGY_WORKER_MODELS))
            return (
                f"agy model {slug!r} is not a supported Gemini worker model "
                f"(supported: {known}); no worker was started"
            )
    if effort and effort not in AGY_EFFORTS:
        return (
            f"agy effort {effort!r} is not one of {', '.join(AGY_EFFORTS)}; "
            "no worker was started"
        )
    return ""


def agy_launch_flags(model: str = "", effort: str = "") -> list[str]:
    """agy's own ``--model``/``--effort`` flags for a checked model and effort."""
    if refusal := agy_launch_refusal(model, effort):
        raise ValueError(refusal)
    slug = agy_model_slug(model) if model else ""
    return [
        *(["--model", slug] if slug else []),
        *(["--effort", effort] if effort else []),
    ]


def agy_launch_plan(model: str = "", effort: str = "") -> dict:
    """Validated command planned for agy, without asserting a launch."""
    from django_ergo.bots.agy_child_path import agy_child_argv

    flags = agy_launch_flags(model, effort)
    slug = agy_model_slug(model) if model else ""
    return {
        "planned": {
            "argv": agy_child_argv(flags),
            "model": slug or AGY_DEFAULT,
            "effort": effort or AGY_DEFAULT,
        },
        "actual_model": "unobserved",
        "actual_model_provenance": "agy's interactive session reports no model to Ergo",
    }


def agy_launch_receipt(model: str = "", effort: str = "") -> dict:
    """The dispatch receipt's launch fields for an agy worker.

    ``launched`` is the command accepted for terminal creation, not independent
    proof of process start. ``actual_model`` is what agy itself reports; its
    interactive TUI reports nothing to Ergo, so it stays
    "unobserved" and is never copied from the requested flag."""
    from django_ergo.bots.agy_child_path import agy_child_argv

    flags = agy_launch_flags(model, effort)
    slug = agy_model_slug(model) if model else ""
    return {
        "launch_model": slug or AGY_DEFAULT,
        "launch_model_provenance": (
            "agy --model flag on the launch command"
            if slug
            else "no --model flag: agy chooses its own default model"
        ),
        "launch_evidence": "Orca terminal creation returned a handle; process start is not independently observed",
        "launched": {
            "argv": agy_child_argv(flags),
            "model": slug or AGY_DEFAULT,
            "effort": effort or AGY_DEFAULT,
        },
        "actual_model": "unobserved",
        "actual_model_provenance": "agy's interactive session reports no model to Ergo",
    }


# Launch-time receipt keys a manager's ``launch_receipt`` may set.
LAUNCH_RECEIPT_KEYS = (
    "launch_model",
    "launch_model_provenance",
    "launch_evidence",
    "launched",
    "actual_model",
    "actual_model_provenance",
)


def coding_login_store(agent: str, provider: str) -> str:
    """The credential store the selected agent actually opens."""
    if agent == "claude":
        return "claude-cli"
    if agent == "codex":
        return "codex-cli"
    if agent == "antigravity":
        return "agy-cli"
    return f"omp/{provider}"


def coding_login_error(store: str) -> str:
    """Read ergo-bots' latest login check without reading credential files."""
    from django.db import DatabaseError
    from django.db import connection
    from django.utils.dateparse import parse_datetime

    from django_ergo.settings import api_settings

    stale = "login health is stale, run orca_refresh_limits"
    try:
        if "ergo_bot_devbox_accountlogin" not in connection.introspection.table_names():
            return stale
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT state, reason, headline, fix_command, last_checked_at "
                "FROM ergo_bot_devbox_accountlogin WHERE provider = %s",
                [store],
            )
            row = cursor.fetchone()
    except DatabaseError:
        return stale
    if row is None:
        return stale
    state, reason, headline, fix, checked = row
    if isinstance(checked, str):
        checked = parse_datetime(checked)
    if (
        checked is None
        or time.time() - checked.timestamp() > api_settings.LOGIN_HEALTH_MAX_AGE_SECONDS
    ):
        return stale
    if state != "ok":
        return "; ".join(
            part
            for part in (headline or reason or state, f"run {fix}" if fix else "")
            if part
        )
    return ""


def coding_provider(provider) -> str:
    """The subscription behind a configured CLI provider alias."""
    return {
        "claude": "anthropic",
        "openai": "openai-codex",
        "omp": provider.account,
        "antigravity": provider.account,
    }.get(provider.type, "")


def native_cli_violation(agent: str, model: str, provider=None) -> str:
    """Why ``agent`` may not run ``model``: Claude and OpenAI subscriptions
    (named by the model's namespace or by the provider that backs the route)
    run only on their own CLI. Empty when the route is allowed."""
    head, sep, _ = (model or "").partition("/")
    namespaces = {head} if sep else set()
    if provider is not None:
        namespaces.add(coding_provider(provider))
    for namespace in sorted(namespaces):
        required = NATIVE_CLI.get(namespace)
        if required and agent and agent != required:
            return (
                f"{namespace} subscriptions run only on their native CLI "
                f"({required}), never {agent}"
            )
    return ""


class Limit(BaseModel):
    provider: str = Field(description="Provider name from providers.yaml, or * for all")
    window: str = Field(
        description="Reported window ID, e.g. five_hour, weekly, weekly_fable"
    )
    max_used: float = Field(
        description="Skip the provider once this window is at least this % used"
    )


class RoutingRules(BaseModel):
    limits: list[Limit] = Field(default_factory=list)
    soft_preferences: dict[str, float] = Field(default_factory=dict)
    prefer: list[str] = Field(
        default_factory=list,
        description="Set in providers.yaml only; never compiled from routing text",
    )


@dataclass
class AgentChoice:
    agent: str
    model: str
    provider: str
    effort: str = ""

    @classmethod
    def from_dict(cls, data: dict) -> AgentChoice:
        return cls(
            agent=str(data["agent"]),
            model=str(data.get("model") or ""),
            provider=str(data["provider"]),
            effort=str(data.get("effort") or ""),
        )


@dataclass
class Routing:
    """The ``tiers``, ``agents`` and ``routing`` parts of providers.yaml."""

    tiers: dict[str, list[str]] = field(default_factory=dict)
    agents: dict[str, list[AgentChoice]] = field(default_factory=dict)
    rules: RoutingRules = field(default_factory=RoutingRules)
    text: str = ""  # routing.md

    @property
    def text_sha(self) -> str:
        return text_sha(self.text)


def text_sha(text: str) -> str:
    # Recompile policies whose prompt described provider-first selection.
    return hashlib.sha256(f"routing-v3:{text}".encode()).hexdigest() if text else ""


def routing_text(routing: Routing) -> str:
    """The priorities in force: the text saved on Ergonaut's Routing page
    (:class:`RoutingText`) while there is one, else routing.md. Runs the ORM."""
    from django_ergo.conversation.models import RoutingText

    saved = RoutingText.objects.values_list("text", flat=True).first()
    return (routing.text if saved is None else saved).strip()


def is_auto(ref: str) -> bool:
    return str(ref or "").startswith(AUTO)


def tier_of(ref: str) -> str:
    """The tier named by ``auto/<tier>`` (or a bare tier), aliases resolved."""
    tier = str(ref).removeprefix(AUTO)
    return TIER_ALIASES.get(tier, tier)


# -- usage windows ------------------------------------------------------------


class _Usage(dict):
    """Numeric usage for custom routers, plus timing for the built-in scorer."""

    def __init__(self):
        super().__init__()
        self.windows: dict[str, dict] = {}


def current_usage(now: float | None = None) -> dict[str, dict]:
    """{provider: {window: used %}}, with timing metadata in ``.windows``."""
    from django_ergo.conversation.models import ProviderUsage

    now = time.time() if now is None else now
    usage = _Usage()
    for row in ProviderUsage.objects.all():
        for name, window in (row.windows or {}).items():
            resets = window.get("resets_at")
            if resets and resets <= now:
                continue
            if window.get("used") is not None:
                usage.setdefault(row.provider, {})[name] = float(window["used"])
                usage.windows.setdefault(row.provider, {})[name] = window
    return usage


# -- picking ------------------------------------------------------------------


def active_rules(routing: Routing) -> RoutingRules:
    """routing.md's compiled rules when they're current, else the YAML rules."""
    text = routing_text(routing)
    if text:
        from django_ergo.conversation.models import RoutingPolicy

        compiled = (
            RoutingPolicy.objects.filter(source_sha=text_sha(text))
            .values_list("rules", flat=True)
            .first()
        )
        if compiled is not None:
            # routing.prefer is a providers.yaml switch: the text never sets it.
            rules = RoutingRules.model_validate(compiled)
            rules.prefer = list(routing.rules.prefer)
            return rules
    return routing.rules


def limit_of(provider: str, window: str, rules: RoutingRules) -> float:
    caps = [
        r.max_used
        for r in rules.limits
        if r.provider in (provider, "*") and r.window == window
    ]
    return min(caps, default=DEFAULT_MAX_USED)


def applicable_usage(provider: str, usage: dict, model: str = "") -> dict:
    """Model-specific windows never disqualify unrelated models."""
    windows = getattr(usage, "windows", {})
    out = {}
    for name, used in (usage.get(provider) or {}).items():
        details = windows.get(provider, {}).get(name)
        if details is None and isinstance(used, dict):
            details = used
        scope = (
            details["model"]
            if details is not None and "model" in details
            else name.removeprefix("weekly_")
            if name.startswith("weekly_")
            else ""
        )
        if scope and scope.lower() not in model.lower():
            continue
        value = used.get("used") if isinstance(used, dict) else used
        if value is not None:
            out[name] = value
    return out


def gemini_weekly_block(provider: str, usage: dict, now: float | None = None) -> str:
    """Require fresh Gemini windows and enforce exhaustion and short-window pace.

    Weekly pace is scored alongside other providers rather than excluding Google.
    """
    now = time.time() if now is None else now
    details = getattr(usage, "windows", usage).get(provider, {})
    for name, seconds in (("weekly", WEEK_SECONDS), ("five_hour", 18000)):
        window = details.get(name)
        if not isinstance(window, dict):
            return f"{provider} Gemini {name} usage missing"
        observed, used, resets = (
            window.get(k) for k in ("observed_at", "used", "resets_at")
        )
        if (
            not isinstance(observed, int | float)
            or not 0 <= now - observed <= USAGE_STALE_SECONDS
        ):
            return f"{provider} Gemini {name} usage stale"
        if (
            not all(
                isinstance(v, int | float) and math.isfinite(v) for v in (used, resets)
            )
            or not 0 <= used <= EXHAUSTED_PERCENT
            or not now < resets <= now + seconds
        ):
            return f"{provider} Gemini {name} pace unavailable"
        if used >= EXHAUSTED_PERCENT:
            return f"{provider} Gemini {name} exhausted"
        pace = window_pace({**window, "period_seconds": seconds}, now=now)
        if name == "five_hour" and pace["pace_delta"] < -SHORT_PACE_MARGIN:
            return f"{provider} Gemini {name} ahead of pace"
    return ""


def gemini_usage_only(usage: _Usage, providers: set[str]) -> _Usage:
    """Only the Gemini quota group is used for Gemini worker candidates.

    Custom routers and tests may hand a plain ``{provider: {window: used}}``
    dict; without Gemini candidates it passes through unchanged."""
    if not providers:
        return usage
    windows = getattr(usage, "windows", {})
    scoped = _Usage()
    scoped.update(usage)
    scoped.windows.update(windows)
    for provider in providers:
        scoped[provider] = {
            k: v
            for k, v in usage.get(provider, {}).items()
            if k in {"weekly", "five_hour"}
        }
        scoped.windows[provider] = {
            k: v
            for k, v in windows.get(provider, {}).items()
            if k in {"weekly", "five_hour"}
        }
    return scoped


def window_pace(window: dict, *, now: float | None = None) -> dict:
    """Fractions, not percentages; unknown/stale timing earns no urgency."""
    now = time.time() if now is None else now
    used = window.get("used")
    resets = window.get("resets_at")
    period = window.get("period_seconds") or window.get("period")
    seconds = {"5h": 18000, "7d": 604800, "1w": 604800}.get(period)
    if seconds is None and isinstance(period, int | float):
        seconds = period
    hours = max(0.0, (resets - now) / 3600) if resets else None
    elapsed = None
    if seconds and seconds > 0 and resets and resets > now:
        elapsed = min(1.0, max(0.0, 1 - (resets - now) / seconds))
    used_frac = used / 100 if used is not None else None
    return {
        "elapsed_frac": elapsed,
        "used_frac": used_frac,
        "pace_delta": elapsed - used_frac
        if elapsed is not None and used_frac is not None
        else None,
        "hours_to_reset": hours,
    }


def _paced_windows(provider: str, usage: dict, model: str, now: float):
    details = getattr(usage, "windows", usage).get(provider, {})
    for name in applicable_usage(provider, usage, model):
        window = details.get(name)
        if not isinstance(window, dict):
            continue
        observed = window.get("observed_at")
        if observed is None or now - observed > USAGE_STALE_SECONDS:
            continue
        window = {"period": window_period(name), **window}
        pace = window_pace(window, now=now)
        if pace["pace_delta"] is not None:
            yield name, window, pace


def pace_block(provider: str, usage: dict, model: str = "") -> str:
    """Hard constraints, never bypassed by the all-over-soft-caps fallback."""
    for name, used in applicable_usage(provider, usage, model).items():
        if used >= EXHAUSTED_PERCENT:
            return f"{provider} {name} exhausted"
    for name, window, pace in _paced_windows(provider, usage, model, time.time()):
        period = window.get("period_seconds") or window.get("period")
        weekly = period in ("7d", "1w") or (
            isinstance(period, int | float) and period >= WEEK_SECONDS
        )
        if not weekly and pace["pace_delta"] < -SHORT_PACE_MARGIN:
            return f"{provider} {name} {-100 * pace['pace_delta']:.0f}% ahead of pace"
    return ""


def pace_score(
    provider: str,
    usage: dict,
    rules: RoutingRules,
    model: str = "",
    *,
    now: float | None = None,
) -> float:
    """Worst weekly window dominates; short windows constrain, never reward."""
    weekly, short = [], []
    now = time.time() if now is None else now
    for _name, window, pace in _paced_windows(provider, usage, model, now):
        delta = pace["pace_delta"]
        period = window.get("period_seconds") or window.get("period")
        is_weekly = period in ("7d", "1w") or (
            isinstance(period, int | float) and period >= WEEK_SECONDS
        )
        if is_weekly:
            urgency = 1 + min(7.0, 24 / max(1.0, pace["hours_to_reset"]))
            weekly.append(delta * urgency if delta > 0 else 2 * delta)
        else:
            short.append(2 * min(0.0, delta))
    preference = max(-0.1, min(0.1, rules.soft_preferences.get(provider, 0.0)))
    return min(weekly, default=0.0) + min(short, default=0.0) + preference


def usage_fresh(provider: str, usage: dict, model: str = "", now: float | None = None):
    """Every applicable window was observed within USAGE_STALE_SECONDS (and
    there is at least one): a preference never rests on an old reading."""
    now = time.time() if now is None else now
    details = getattr(usage, "windows", usage).get(provider, {})
    names = applicable_usage(provider, usage, model)
    if not names:
        return False
    for name in names:
        window = details.get(name)
        observed = window.get("observed_at") if isinstance(window, dict) else None
        if (
            not isinstance(observed, int | float)
            or not 0 <= now - observed <= USAGE_STALE_SECONDS
        ):
            return False
    return True


def preferred(  # noqa: PLR0913
    candidates: list,
    provider_of,
    usage: dict,
    rules: RoutingRules,
    model_of=lambda c: "",
    now: float | None = None,
) -> list:
    """The candidates of the first ``rules.prefer`` provider that is eligible:
    fresh usage, not pace-blocked and under every limit. Empty means no
    preference applies and the pace score decides as usual."""
    for name in rules.prefer:
        ready = [
            c
            for c in candidates
            if provider_of(c) == name
            and usage_fresh(name, usage, model_of(c), now)
            and not why_over(name, usage, rules, model_of(c))
        ]
        if ready:
            return ready
    return []


def pick_reason(
    provider: str, usage: dict, rules: RoutingRules, model: str = ""
) -> str:
    windows = list(_paced_windows(provider, usage, model, time.time()))
    if not windows:
        return f"chose {provider}: pace unavailable; capability/cost tie-break"
    if provider in rules.prefer and preferred(
        [provider], str, usage, rules, lambda _c: model
    ):
        name, _window, pace = next((w for w in windows if w[0] == "weekly"), windows[0])
        return (
            f"chose {provider}: preferred (routing.prefer) and eligible, "
            f"{name.replace('_', ' ')} {pace['used_frac'] * 100:.0f}% used, "
            f"resets in {pace['hours_to_reset']:.1f}h "
            f"(score {pace_score(provider, usage, rules, model):.2f})"
        )
    # Explain the weekly budget first; short-window constraints are separate.
    name, _window, pace = next((w for w in windows if w[0] == "weekly"), windows[0])
    delta = pace["pace_delta"]
    return (
        f"chose {provider}: {abs(delta) * 100:.0f}% "
        f"{'under' if delta >= 0 else 'ahead of'} {name.replace('_', ' ')} pace, "
        f"resets in {pace['hours_to_reset']:.1f}h "
        f"(score {pace_score(provider, usage, rules, model):.2f})"
    )


def why_over(provider: str, usage: dict, rules: RoutingRules, model: str = "") -> str:
    """Why this candidate is skipped, or "" while under its applicable limits."""
    if blocked := pace_block(provider, usage, model):
        return blocked
    for window, used in applicable_usage(provider, usage, model).items():
        cap = limit_of(provider, window, rules)
        if used >= cap:
            return (
                f"{provider} {WINDOW_NAMES.get(window, window.replace('_', ' '))} "
                f"at {used:.0f}% (limit {cap:g}%)"
            )
    return ""


def over_limit(
    provider: str, usage: dict, rules: RoutingRules, model: str = ""
) -> bool:
    return bool(why_over(provider, usage, rules, model))


def choose(  # noqa: PLR0913 - preserve custom-router/current contract, add candidate model scope
    candidates: list,
    provider_of,
    usage: dict,
    rules: RoutingRules,
    current=None,
    model_of=lambda c: "",
):
    """Best pace among safe candidates; cache affinity breaks exact ties only.
    An eligible ``rules.prefer`` provider narrows the field to its candidates."""
    if not candidates:
        return None
    from django.utils.module_loading import import_string

    from django_ergo.settings import api_settings

    # Custom policy can choose only after the common hard gates and soft caps.
    safe = [c for c in candidates if not pace_block(provider_of(c), usage, model_of(c))]
    ok = [c for c in safe if not over_limit(provider_of(c), usage, rules, model_of(c))]
    eligible = ok or safe
    if not eligible:
        return None
    custom = getattr(api_settings, "MODEL_ROUTER", None)
    if custom:
        router = import_string(custom) if isinstance(custom, str) else custom
        picked = router(
            eligible, usage, rules, current if current in eligible else None
        )
        if picked is not None and picked not in eligible:
            msg = f"MODEL_ROUTER returned {picked!r}, which isn't one of its candidates (it is offered only hard-gate-eligible ones)"
            raise ValueError(msg)
        return picked
    clock = time.time()  # All candidates share one instant, including exact ties.
    eligible = preferred(ok, provider_of, usage, rules, model_of, clock) or eligible
    picked = max(
        eligible,
        key=lambda c: (
            pace_score(provider_of(c), usage, rules, model_of(c), now=clock),
            c == current,
        ),
    )
    logger.info("%s", pick_reason(provider_of(picked), usage, rules, model_of(picked)))
    return picked


def switched_off() -> set[str]:
    """Providers switched off at runtime (Ergonaut's Routing page). Runs the ORM."""
    from django_ergo.bots.pools import disabled_providers

    return disabled_providers()


def pick_model(providers: Providers, tier: str, current: str = "") -> str:
    """A ``provider/model`` for a bot chat at ``tier`` (runs the ORM)."""
    tier = tier_of(tier)
    off = switched_off()
    routing = providers.routing
    listed = routing.tiers.get(tier)
    if not listed:
        msg = f"providers.yaml has no {tier!r} tier"
        raise ValueError(msg)
    candidates = [
        ref
        for ref in listed
        if not providers.is_private(ref)
        and (found := providers.find(ref)) is not None
        and found[0].available
        and found[0].name not in off
    ]
    if not candidates:
        msg = f"No provider in the {tier!r} tier is available"
        raise ValueError(msg)
    picked = choose(
        candidates,
        lambda ref: ref.partition("/")[0],
        current_usage(),
        active_rules(routing),
        current if current in candidates else None,
        model_of=lambda ref: ref.partition("/")[2],
    )
    if picked is None:
        msg = f"No safe provider in the {tier!r} tier"
        raise ValueError(msg)
    return providers.check_public(picked, where=f"auto/{tier}")


def _eligible_coding_logins(
    providers: Providers,
    candidates: list[AgentChoice],
    tier: str,
    errors_out: list[str] | None = None,
):
    """Reject coding candidates with failed, missing, or stale login health."""
    from django_ergo.conversation.models import UsageSync

    sync = UsageSync.objects.filter(pk=1).first()
    errors = []
    healthy = []
    accounts = (sync.accounts if sync else None) or {}
    for candidate in candidates:
        store = coding_login_store(
            candidate.agent, coding_provider(providers.providers[candidate.provider])
        )
        if store_error := coding_login_error(store):
            errors.append(f"{store}: {store_error}")
            continue
        if candidate.agent in ("omp", "antigravity"):
            # Worker-only subscriptions also need a fresh usage report: for agy it
            # is the only proof of a working login (we never read its tokens).
            from django_ergo.settings import api_settings

            account = coding_provider(providers.providers[candidate.provider])
            info = accounts.get(account) or {}
            fetched = info.get("fetched_at")
            stale = not isinstance(fetched, int | float) or (
                time.time() - fetched > api_settings.LOGIN_HEALTH_MAX_AGE_SECONDS
            )
            error = info.get("error") or (
                "login health is stale, run orca_refresh_limits" if stale else ""
            )
            if error:
                errors.append(f"{store}: {error}")
                continue
        healthy.append(candidate)
    if not healthy:
        msg = f"No eligible coding model for tier {tier}: " + "; ".join(
            dict.fromkeys(errors)
        )
        raise ValueError(msg)
    if errors_out is not None:
        errors_out.extend(dict.fromkeys(errors))
    return healthy


USAGE_REFRESH_HINT = (
    "refresh subscription usage (Ergonaut Routing page Refresh, or the "
    "ergonaut.sync_provider_usage task) and retry; unknown or stale usage is "
    "never treated as spare capacity"
)


def stale_usage_refusal(provider: str, usage: dict, model: str = "") -> str:
    """Why a coding subscription's quota evidence can't admit a launch, with the
    last usage-sync error and the supported refresh. Freshness is a hard gate:
    the reading's age, a missing window or a failed sync each refuse."""
    now = time.time()
    details = getattr(usage, "windows", usage).get(provider, {})
    names = applicable_usage(provider, usage, model)
    if not names:
        state = (
            f"{provider} usage missing (no current quota window; a window past "
            "its reset stays unknown until the next sync)"
        )
    else:
        ages = [
            now - observed
            for name in names
            if isinstance(
                observed := (details.get(name) or {}).get("observed_at"), int | float
            )
        ]
        state = (
            f"{provider} usage stale (oldest reading {int(max(ages))}s old, "
            f"limit {USAGE_STALE_SECONDS}s)"
            if ages and len(ages) == len(names)
            else f"{provider} usage has no observation time"
        )
    error = last_usage_sync_error(provider)
    sync_note = f"; last usage sync error: {error[:200]}" if error else ""
    return f"{state}{sync_note}; {USAGE_REFRESH_HINT}"


def last_usage_sync_error(provider: str) -> str:
    """The last usage sync's error for ``provider`` (diagnostic only: the
    refusal it annotates stands whether or not the database can say why).
    Runs the ORM."""
    from django.db import DatabaseError

    from django_ergo.conversation.models import UsageSync

    try:
        sync = UsageSync.objects.filter(pk=1).first()
    except DatabaseError:  # unmigrated or unreachable: no diagnostic
        return ""
    error = ""
    if sync is not None:
        error = sync.error or ""
        for account in (sync.accounts or {}).values():
            if (
                isinstance(account, dict)
                and provider in (account.get("targets") or [])
                and account.get("error")
            ):
                error = account["error"]
    return error


def gemini_coding_block(provider: str, usage: dict) -> str:
    """The Gemini gate, with the same actionable freshness refusal as
    Claude/Codex: why, the last sync error and how to refresh."""
    block = gemini_weekly_block(provider, usage)
    if block.endswith(("usage missing", "usage stale", "pace unavailable")):
        error = last_usage_sync_error(provider)
        sync_note = f"; last usage sync error: {error[:200]}" if error else ""
        return (
            f"{block} (readings older than {USAGE_STALE_SECONDS}s or missing "
            f"refuse){sync_note}; {USAGE_REFRESH_HINT}"
        )
    return block


def coding_usage_block(  # noqa: C901, PLR0911
    candidate: AgentChoice, providers: Providers, usage: dict
) -> str:
    """Coding launches need fresh subscription evidence, including explicit pins."""
    provider = providers.providers[candidate.provider]
    if provider.metered or provider.transport != "cli":
        return "coding launch requires a subscription CLI"
    if candidate.agent == "antigravity":
        if provider.workers_paused():
            return "Google workers paused by provider configuration"
        return gemini_coding_block(candidate.provider, usage)
    for name, used in applicable_usage(
        candidate.provider, usage, candidate.model
    ).items():
        if used >= EXHAUSTED_PERCENT:
            return f"{candidate.provider} {name} exhausted"
    if not usage_fresh(candidate.provider, usage, candidate.model):
        return stale_usage_refusal(candidate.provider, usage, candidate.model)
    details = getattr(usage, "windows", usage).get(candidate.provider, {})
    now = time.time()
    for name in applicable_usage(candidate.provider, usage, candidate.model):
        window = details.get(name) or {}
        used, resets = (window.get(key) for key in ("used", "resets_at"))
        if (
            isinstance(used, int | float)
            and math.isfinite(used)
            and used == 0
            and resets is None
        ):
            continue  # An idle rolling window has not acquired a reset time yet.
        values = (used, resets)
        if not all(
            isinstance(value, int | float) and math.isfinite(value) for value in values
        ):
            return f"{candidate.provider} {name} quota timing unavailable"
        if not 0 <= window["used"] <= EXHAUSTED_PERCENT or window["resets_at"] <= now:
            return f"{candidate.provider} {name} quota invalid or expired"
    return pace_block(candidate.provider, usage, candidate.model)


def agy_dispatch_health(now: float | None = None) -> dict:
    """Bounded DB-derived dispatch-health signal for the antigravity route.

    Scans recent AgentLaunch journals (up to ``AGY_DISPATCH_HEALTH_SCAN_LIMIT``)
    for ``agy_starting`` readiness failures (``AgyStartError``). When at least
    ``AGY_DISPATCH_FAILURE_THRESHOLD`` (2) failures occur within
    ``AGY_DISPATCH_FAILURE_WINDOW_SECONDS`` (30m), automatic routing demotes
    ``antigravity`` for ``AGY_DISPATCH_DEMOTION_SECONDS`` (30m) past the
    triggering failure. Never admits new candidates.
    """
    from django.db import DatabaseError

    from django_ergo.conversation.models import AgentLaunch

    clock = time.time() if now is None else now
    base = {
        "route": "antigravity",
        "demoted": False,
        "failure_count": 0,
        "recent_failure_count": 0,
        "threshold": AGY_DISPATCH_FAILURE_THRESHOLD,
        "window_seconds": AGY_DISPATCH_FAILURE_WINDOW_SECONDS,
        "demotion_seconds": AGY_DISPATCH_DEMOTION_SECONDS,
        "demoted_until": None,
        "reason": "",
    }
    try:
        rows = list(
            AgentLaunch.objects.order_by("-updated_at").values_list(
                "evidence", flat=True
            )[:AGY_DISPATCH_HEALTH_SCAN_LIMIT]
        )
    except DatabaseError:
        return base

    timestamps = sorted(
        float(attempt["terminated_at"])
        for evidence in rows
        if isinstance(evidence, dict)
        for attempt in (evidence.get("terminated_attempts") or ())
        if isinstance(attempt, dict)
        and attempt.get("phase") == "agy_starting"
        # A later failure can keep the earlier phase without ever starting agy.
        and attempt.get("error_type") == "AgyStartError"
        and isinstance(attempt.get("terminated_at"), int | float)
        and not isinstance(attempt.get("terminated_at"), bool)
        and float(attempt["terminated_at"]) <= clock + 1.0
    )
    recent = [t for t in timestamps if clock - t <= AGY_DISPATCH_FAILURE_WINDOW_SECONDS]
    demoted_until: float | None = None
    span = AGY_DISPATCH_FAILURE_THRESHOLD - 1
    for idx in range(span, len(timestamps)):
        newest = timestamps[idx]
        oldest = timestamps[idx - span]
        if newest - oldest <= AGY_DISPATCH_FAILURE_WINDOW_SECONDS:
            until = newest + AGY_DISPATCH_DEMOTION_SECONDS
            if demoted_until is None or until > demoted_until:
                demoted_until = until
    demoted = demoted_until is not None and clock < demoted_until
    remaining = max(0, round(demoted_until - clock)) if demoted else 0
    reason = (
        f"antigravity demoted for {remaining}s after "
        f"{AGY_DISPATCH_FAILURE_THRESHOLD}+ agy_starting failures within "
        f"{AGY_DISPATCH_FAILURE_WINDOW_SECONDS // 60}m"
        if demoted
        else ""
    )
    return {
        **base,
        "demoted": demoted,
        "failure_count": len(timestamps),
        "recent_failure_count": len(recent),
        "demoted_until": demoted_until if demoted else None,
        "reason": reason,
    }


def apply_dispatch_health(
    candidates: list[AgentChoice],
    health: dict | None,
    *,
    automatic: bool,
) -> tuple[list[AgentChoice], bool]:
    """Demote unhealthy antigravity candidates in automatic routing when alternatives exist.

    Eligibility stays fail-closed: this only demotes an already-eligible
    antigravity candidate behind healthy ones, never admitting new candidates.
    """
    if not automatic or not health or not health.get("demoted"):
        return candidates, False
    if not any(c.agent == "antigravity" for c in candidates):
        return candidates, False
    healthy = [c for c in candidates if c.agent != "antigravity"]
    return (healthy or candidates), True


def _candidate_guard(  # noqa: PLR0911, PLR0913
    c: AgentChoice,
    providers: Providers,
    usage: dict,
    agents: tuple[str, ...],
    off: set[str],
    exclude_agents: frozenset[str],
    exclude_reason: str,
) -> str:
    if c.agent in exclude_agents:
        return f"excluded: {exclude_reason or 'route excluded'}"
    provider = providers.providers.get(c.provider)
    if provider is None or not provider.enabled or c.provider in off:
        return "provider missing or disabled"
    if agents and c.agent not in agents:
        return "manager does not support this agent"
    if providers.is_private(c.model) or google_agent_refusal(
        c.agent, c.model, provider
    ):
        return "model outside admitted coding routes"
    if provider.type == "omp" and (refusal := grok_launch_refusal(c.model)):
        return refusal
    if violation := native_cli_violation(c.agent, c.model, provider):
        return violation
    if provider.worker_only and not provider.available:
        return "worker CLI unavailable"
    try:
        _eligible_coding_logins(providers, [c], "audit")
    except ValueError as exc:
        return str(exc)
    return coding_usage_block(c, providers, usage)


def candidate_receipts(  # noqa: PLR0913
    candidates,
    providers,
    usage,
    rules,
    agents=(),
    *,
    exclude_agents: frozenset[str] = frozenset(),
    exclude_reason: str = "",
    dispatch_health: dict | None = None,
):
    """Bounded quota and admission evidence for every listed capability candidate."""
    if not candidates:
        return []
    now = time.time()
    details = getattr(usage, "windows", usage)
    off = switched_off()
    receipts = []
    for c in candidates:
        guard = _candidate_guard(
            c, providers, usage, agents, off, exclude_agents, exclude_reason
        )
        entry = {
            "provider": c.provider,
            "agent": c.agent,
            "model": c.model,
            "guard": guard or "eligible",
            "soft_cap": why_over(c.provider, usage, rules, c.model),
            "score": pace_score(c.provider, usage, rules, c.model, now=now),
            "fresh": usage_fresh(c.provider, usage, c.model, now),
            "windows": [
                {
                    "name": name if name in WINDOW_NAMES else "other",
                    **{
                        key: (details.get(c.provider, {}).get(name) or {}).get(key)
                        for key in (
                            "used",
                            "observed_at",
                            "resets_at",
                            "period_seconds",
                        )
                    },
                }
                for name in applicable_usage(c.provider, usage, c.model)
            ],
        }
        if dispatch_health is not None and c.agent == "antigravity":
            entry["dispatch_health"] = dispatch_health
        receipts.append(entry)
    return receipts


IMPLICIT_AGENT_FOR = {"claude": "claude", "openai": "codex"}


def implicit_agent_candidates(providers: Providers) -> list[AgentChoice]:
    """Default-capability candidates for a bot whose providers.yaml has no
    ``agents`` tier: each enabled subscription CLI provider's own coding CLI at
    its first listed model (the pools' derivation for legacy deployments). They
    pass exactly the same hard gates as configured candidates."""
    return [
        AgentChoice(
            agent=IMPLICIT_AGENT_FOR[p.type],
            model=next(iter(p.models), ""),
            provider=p.name,
            effort=DEFAULT_EFFORT,
        )
        for p in providers.providers.values()
        if p.type in IMPLICIT_AGENT_FOR and p.transport == "cli" and not p.metered
    ]


def pick_agent(  # noqa: C901, PLR0912, PLR0913, PLR0915
    providers: Providers,
    tier: str,
    agents: tuple[str, ...] = (),
    *,
    receipt: dict | None = None,
    implicit: bool = False,
    exclude_agents: frozenset[str] = frozenset(),
    exclude_reason: str = "",
    automatic: bool = True,
) -> AgentChoice:
    """A coding agent, model and effort for ``tier``, on a subscription only.
    ``agents`` (a manager's) keeps the candidates it can run; empty means any.
    ``implicit`` (a defaulted, not requested, tier) derives candidates from the
    subscription CLI providers when providers.yaml lists no such tier."""
    tier = tier_of(tier)
    routing = providers.routing
    listed = routing.agents.get(tier)
    derived = False
    if not listed and implicit:
        listed = implicit_agent_candidates(providers)
        derived = bool(listed)
    if not listed:
        msg = f"providers.yaml has no {tier!r} tier under agents" + (
            " and no subscription CLI provider (claude or openai type, transport "
            "cli) to derive one from; add an agents.medium tier or such a "
            "provider. A native CLI default is never launched without "
            "subscription admission"
            if implicit
            else ""
        )
        raise ValueError(msg)
    usage = current_usage()
    usage = gemini_usage_only(
        usage, {c.provider for c in listed if c.agent == "antigravity"}
    )
    rules = active_rules(routing)
    has_agy = any(c.agent == "antigravity" for c in listed)
    health = agy_dispatch_health() if has_agy else None
    if receipt is not None:
        receipt.update(
            source="provider_usage",
            selected_at=time.time(),
            candidates=candidate_receipts(
                listed,
                providers,
                usage,
                rules,
                agents,
                exclude_agents=exclude_agents,
                exclude_reason=exclude_reason,
                dispatch_health=health,
            ),
            tier_source=(
                "derived from subscription CLI providers (no agents tier configured)"
                if derived
                else f"providers.yaml agents.{tier}"
            ),
        )
        if exclude_agents:
            receipt["excluded_routes"] = [
                {"agent": agent, "reason": exclude_reason or "route excluded"}
                for agent in sorted(exclude_agents)
            ]
    off = switched_off()
    candidates = [
        c
        for c in listed
        if (p := providers.providers.get(c.provider)) is not None
        and coding_provider(p) in CODING_PROVIDERS
        and ("/" not in c.model or c.model.partition("/")[0] == coding_provider(p))
        and p.transport == "cli"
        and not providers.is_private(c.model)
        and (not p.worker_only or p.available)
        and p.enabled
        and p.name not in off
        and not google_agent_refusal(c.agent, c.model, p)
        and not (p.type == "omp" and grok_launch_refusal(c.model))
        and not native_cli_violation(c.agent, c.model, p)
    ]
    if not candidates:
        msg = f"No subscription provider in the {tier!r} agents tier"
        raise ValueError(msg)
    if agents:
        runnable = [c for c in candidates if c.agent in agents]
        if not runnable:
            listed_agents = ", ".join(sorted({c.agent for c in candidates}))
            msg = (
                f"The {tier!r} agents tier lists {listed_agents}, and this manager "
                f"runs {', '.join(agents)}: add {' or '.join(agents)} candidates to "
                "the tier in providers.yaml"
            )
            raise ValueError(msg)
        candidates = runnable
    excluded_notes: list[str] = []
    if exclude_agents:
        excluded_notes = [
            f"{a} excluded ({exclude_reason or 'route excluded'})"
            for a in sorted(exclude_agents)
            if any(c.agent == a for c in candidates)
        ]
        candidates = [c for c in candidates if c.agent not in exclude_agents]
        if not candidates:
            detail = "; ".join(excluded_notes) or ", ".join(sorted(exclude_agents))
            msg = (
                f"No eligible subscription candidate in the {tier!r} agents tier "
                f"after exclusion ({detail})"
            )
            raise ValueError(msg)
    login_errors: list[str] = []
    try:
        candidates = _eligible_coding_logins(providers, candidates, tier, login_errors)
    except ValueError as exc:
        if excluded_notes:
            msg = f"{exc}; " + "; ".join(excluded_notes)
            raise ValueError(msg) from exc
        raise
    errors = [coding_usage_block(c, providers, usage) for c in candidates]
    candidates = [c for c, error in zip(candidates, errors, strict=True) if not error]
    if not candidates:
        raise ValueError(
            f"No safe subscription in the {tier!r} agents tier; "
            + "; ".join(dict.fromkeys(excluded_notes + login_errors + errors))
        )
    pool, demotion_applied = apply_dispatch_health(
        candidates,
        health,
        automatic=automatic and tier != "explicit",
    )
    picked = choose(
        pool,
        lambda c: c.provider,
        usage,
        rules,
        model_of=lambda c: c.model,
    )
    if picked is None:
        reasons = (
            excluded_notes
            + login_errors
            + [pace_block(c.provider, usage, c.model) for c in candidates]
        )
        msg = f"No safe subscription in the {tier!r} agents tier; " + "; ".join(
            dict.fromkeys(reason for reason in reasons if reason)
        )
        raise ValueError(msg)
    if receipt is not None:
        from django_ergo.settings import api_settings

        now = time.time()
        windows = getattr(usage, "windows", {}).get(picked.provider, {})
        applicable = applicable_usage(picked.provider, usage, picked.model)
        explanation = pick_reason(picked.provider, usage, rules, picked.model)
        base_reason = (
            "custom router; reason unavailable"
            if getattr(api_settings, "MODEL_ROUTER", None)
            else "subscription pace routing"
            if any(_paced_windows(picked.provider, usage, picked.model, now))
            else "pace unavailable; capability/cost tie-break"
        )
        if health is not None and (health["demoted"] or health["failure_count"]):
            receipt["dispatch_health"] = {
                "antigravity": {**health, "applied": demotion_applied}
            }
        if demotion_applied and health is not None and health.get("reason"):
            explanation = f"{explanation}; {health['reason']}"
            base_reason = f"{base_reason}; {health['reason']}"
        receipt.update(
            {
                "source": "provider_usage",
                "explanation": explanation,
                "selected_at": now,
                "reason": base_reason,
                "windows": [
                    {
                        "name": name if name in WINDOW_NAMES else "other",
                        "used": w.get("used"),
                        "observed_at": w.get("observed_at"),
                        "resets_at": w.get("resets_at"),
                        "period_seconds": w.get("period_seconds"),
                        "fresh": w.get("observed_at") is not None
                        and now - w["observed_at"] <= USAGE_STALE_SECONDS,
                    }
                    for name, w in windows.items()
                    if name in applicable
                ],
            }
        )
    providers.check_public(picked.model, where=f"The {tier} agents tier")
    return picked


# -- routing.md -----------------------------------------------------------------

COMPILE_PROMPT = """\
You turn a deployment's model routing priorities into optional percentage caps
and soft_preferences (provider name to a small fractional-score nudge).
Providers (name: type, transport, models):
{providers}

The router ALREADY scores elapsed fraction minus used fraction for every
window, prioritizes weekly budgets with unused quota expiring soon, excludes
exhausted windows and guards short windows more than 10 points over pace.
Do not invent raw percentage caps for pace instructions. Weekly 23% used with
one hour left is preferable to weekly 5% used just after reset.
Use configured provider NAME exactly. GPT/ChatGPT/Codex means the OpenAI CLI
subscription, NOT an API-key provider. Windows include five_hour, weekly,
weekly_fable (only Fable), and other reported IDs.
Only explicit maximum-used instructions become limits. Provider preference is
optional soft_preferences, bounded -0.1 to 0.1; never encode it in tier order.
Return no limits/preferences the text does not request.
"""


def providers_summary(providers: Providers) -> str:
    return "\n".join(
        f"- {p.name}: {p.type}, {p.transport}, {', '.join(p.models)}; "
        + (
            "ChatGPT/Codex/GPT subscription"
            if p.type == "openai" and p.transport == "cli"
            else "Claude subscription"
            if p.transport == "cli"
            else "pay-per-token API, NOT a subscription"
        )
        for p in providers.providers.values()
    )


async def compile_routing(
    providers: Providers, *, text: str | None = None, user=None, engine=None
) -> RoutingRules:
    """Compile the routing text (routing.md, or the Routing page's) into
    rules and store them (one structured call)."""
    from asgiref.sync import sync_to_async

    from django_ergo.conversation.models import RoutingPolicy
    from django_ergo.conversation.structured import StructuredCallSpec
    from django_ergo.conversation.structured import run_structured_call

    routing = providers.routing
    if text is None:
        text = await sync_to_async(routing_text)(routing)
    if not text:
        return routing.rules
    spec = StructuredCallSpec(
        kind="routing_rules",
        system_prompt=COMPILE_PROMPT.format(providers=providers_summary(providers)),
        response_model=RoutingRules,
        max_turns=2,
    )
    result = await run_structured_call(
        spec, text, user=user, engine=engine, metadata={"routing": "compile"}
    )
    if result.parsed is None:
        msg = f"Couldn't compile routing.md: {result.call.error or 'no rules returned'}"
        raise ValueError(msg)
    rules = result.parsed
    for rule in rules.limits:
        if rule.provider != "*" and rule.provider not in providers.providers:
            msg = f"Unknown routing provider {rule.provider!r}; use a configured provider name"
            raise ValueError(msg)
    await sync_to_async(RoutingPolicy.objects.update_or_create)(
        source_sha=text_sha(text),
        defaults={"source": text, "rules": rules.model_dump()},
    )
    return rules


_compiling: set[str] = set()
_failed: dict[str, str] = {}  # sha -> why it didn't compile, for the Routing page


def ensure_compiled(providers: Providers, make_engine, *, retry: bool = False) -> None:
    """Compile the routing text in the background if this version isn't
    stored yet (runs the ORM). Picks use the YAML rules until it's done. A
    version that failed to compile is tried again only with ``retry``."""
    from django_ergo.conversation.models import RoutingPolicy

    text = routing_text(providers.routing)
    sha = text_sha(text)
    if not sha or sha in _compiling or (sha in _failed and not retry):
        return
    if RoutingPolicy.objects.filter(source_sha=sha).exists():
        return
    _compiling.add(sha)
    _failed.pop(sha, None)

    def run():
        try:
            asyncio.run(compile_routing(providers, text=text, engine=make_engine()))
        except Exception as exc:  # noqa: BLE001 - the YAML rules stay in use
            logger.warning("Couldn't compile routing.md", exc_info=True)
            _failed[sha] = str(exc)[:300]
        finally:
            _compiling.discard(sha)

    start_daemon(run, name="ergo-routing-compile")


# -- switches and the Routing page ----------------------------------------------


def switch_reason(
    providers: Providers, before: str, after: str, usage: dict, rules: RoutingRules
) -> str:
    """Why a chat moved from ``before`` to ``after`` (both provider/model)."""
    old = before.partition("/")[0]
    found = providers.find(before)
    if found is None or not found[0].available:
        return f"{before} isn't available"
    if why := why_over(old, usage, rules, before.partition("/")[2]):
        return why
    return pick_reason(after.partition("/")[0], usage, rules, after.partition("/")[2])


def record_switch(  # noqa: PLR0913
    providers: Providers, session, tier: str, before: str, after: str, reason: str = ""
) -> None:
    """Log a chat's move to another model for the Routing page (runs the ORM)."""
    from django_ergo.conversation.models import RoutingSwitch

    reason = reason or switch_reason(
        providers, before, after, current_usage(), active_rules(providers.routing)
    )
    title = roles.title(session)
    RoutingSwitch.objects.create(
        session=session,
        label=f"{session.bot_name} · {title}"[:300],
        tier=tier,
        from_model=before,
        to_model=after,
        reason=reason[:300],
    )


# Substrings of a failed turn's error that mean a provider refused it for a
# subscription or rate limit.
LIMIT_ERRORS = (
    "usage limit",
    "rate limit",
    "rate_limit",
    "limit reached",
    "hit your limit",
    "429",
)


def is_limit_error(error: str) -> bool:
    error = (error or "").lower()
    return any(needle in error for needle in LIMIT_ERRORS)


def is_refusal_error(error: str) -> bool:
    """A turn the model's safety system declined (see structured.REFUSAL_ERROR)."""
    return "(refusal" in (error or "")


def retry_model(providers: Providers, tier: str, failed: str, error: str) -> str:
    """Offer an under-limit alternative, including the same subscription when
    only a model-specific limit was reached or the model refused the turn.
    Nothing retries automatically."""
    tier = tier_of(tier)
    routing = providers.routing
    usage, rules = current_usage(), active_rules(routing)
    failed_provider = failed.partition("/")[0]
    refused = is_refusal_error(error)
    off = switched_off()
    if not (
        refused
        or is_limit_error(error)
        or over_limit(failed_provider, usage, rules, failed.partition("/")[2])
    ):
        return ""
    # A refusal or a model-specific limit leaves the provider's other models.
    scoped_limit = refused or (
        over_limit(failed_provider, usage, rules, failed.partition("/")[2])
        and not over_limit(failed_provider, usage, rules)
    )
    candidates = []
    for ref in routing.tiers.get(tier, []):
        name = ref.partition("/")[0]
        found = providers.find(ref)
        if (
            ref == failed
            or (name == failed_provider and not scoped_limit)
            or found is None
            or not found[0].available
            or found[0].name in off
            or providers.is_private(ref)
            or over_limit(name, usage, rules, ref.partition("/")[2])
        ):
            continue
        candidates.append(ref)
    return (
        choose(
            candidates,
            lambda ref: ref.partition("/")[0],
            usage,
            rules,
            model_of=lambda ref: ref.partition("/")[2],
        )
        or ""
    )


def agent_label(choice: AgentChoice) -> str:
    return " · ".join(x for x in (choice.agent, choice.model, choice.effort) if x)


def record_agent_pick(
    providers: Providers, tier: str, choice: AgentChoice, label: str, session=None
) -> None:
    """Log every coding-agent tier selection and its pace reason."""
    from django_ergo.conversation.models import RoutingSwitch

    tier = tier_of(tier)
    first = (providers.routing.agents.get(tier) or [None])[0]
    if first is None:
        return
    usage, rules = current_usage(), active_rules(providers.routing)
    reason = pick_reason(choice.provider, usage, rules, choice.model)
    RoutingSwitch.objects.create(
        session=session,
        label=label[:300],
        tier=tier,
        from_model=agent_label(first),
        to_model=agent_label(choice),
        reason=reason[:300],
    )


def _unavailable(provider) -> str:
    if provider.worker_only:
        cli = "agy" if provider.type == "antigravity" else "omp"
        return f"{cli} CLI isn't installed (worker-only subscription)"
    if provider.transport == "cli":
        cli = "Codex" if provider.type == "openai" else "Claude Code"
        return f"{cli} CLI isn't installed"
    return f"{provider.api_key_env} isn't set"


@dataclass
class _Now:
    """What a Routing page report is computed against."""

    providers: Providers
    usage: dict
    rules: RoutingRules

    def state(
        self, name: str, *, model: str = "", is_pick: bool = False, remote: bool = False
    ) -> tuple[str, str]:
        provider = self.providers.providers.get(name)
        if provider is None:
            return "unavailable", f"{name} isn't in providers.yaml"
        if (not remote or provider.worker_only) and not provider.available:
            return "unavailable", _unavailable(provider)
        why = why_over(name, self.usage, self.rules, model)
        if is_pick:
            return "pick", pick_reason(name, self.usage, self.rules, model)
        return (
            ("skip", why)
            if why
            else ("ok", pick_reason(name, self.usage, self.rules, model))
        )


def _tier_rows(now: _Now) -> list[dict]:
    from django_ergo.conversation.models import ConversationSession

    out = []
    for tier, refs in now.providers.routing.tiers.items():
        if not refs:
            continue
        try:
            picked = pick_model(now.providers, tier)
        except ValueError:
            picked = ""
        rows = []
        for ref in refs:
            name = ref.partition("/")[0]
            state, reason = now.state(
                name, model=ref.partition("/")[2], is_pick=ref == picked
            )
            found = now.providers.find(ref)
            label = (found[1].label or found[1].name) if found else ref
            rows.append(
                {
                    "provider": name,
                    "ref": ref,
                    "label": label,
                    "state": state,
                    "reason": reason,
                }
            )
        chats = ConversationSession.objects.filter(model=f"{AUTO}{tier}").count()
        out.append({"name": tier, "picked": picked, "chats": chats, "candidates": rows})
    return out


def _agent_rows(now: _Now) -> list[dict]:
    out = []
    for tier, choices in now.providers.routing.agents.items():
        if not choices:
            continue
        try:
            picked = pick_agent(now.providers, tier)
        except ValueError:
            picked = None
        rows = []
        for choice in choices:
            state, reason = now.state(
                choice.provider,
                model=choice.model,
                is_pick=choice == picked,
                remote=True,
            )
            rows.append(
                {
                    **vars(choice),
                    "label": agent_label(choice),
                    "state": state,
                    "reason": reason,
                }
            )
        out.append({"name": tier, "candidates": rows})
    return out


def window_view(name: str, seen: dict, clock: float) -> dict:
    """A stored window as the Routing page shows it: a window past its reset
    has no usage until the next report, and a window is stale once its own
    observation (not the row's last write) is old."""
    resets = seen.get("resets_at")
    expired = bool(resets and resets <= clock)
    used = seen.get("used") if not expired else None
    observed = seen.get("observed_at")
    return {
        **seen,
        "label": seen.get("label")
        or WINDOW_NAMES.get(name, name.replace("_", " ")).removesuffix(" window"),
        "used": used,
        "remaining": 100 - used if used is not None else None,
        "resets_at": resets,
        "status": "reset" if expired else seen.get("status", ""),
        "period": seen.get("period") or window_period(name),
        "observed_at": observed,
        "stale": observed is None or clock - observed > USAGE_STALE_SECONDS,
        **window_pace({"period": window_period(name), **seen, "used": used}, now=clock),
    }


def _provider_rows(now: _Now, in_use: set[str]) -> list[dict]:
    from django_ergo.conversation.models import ProviderUsage

    reported = {row.provider: row for row in ProviderUsage.objects.all()}
    clock = time.time()
    out = []
    for name, provider in now.providers.providers.items():
        row = reported.get(name)
        windows = {
            window: {
                **window_view(window, seen, clock),
                "limit": limit_of(name, window, now.rules),
            }
            for window, seen in ((row.windows or {}) if row else {}).items()
        }
        state, reason = now.state(name)
        if provider.worker_only:
            reason = f"Worker-only subscription ({provider.account}); no chat engine. {reason}"
        status = {"unavailable": "unavailable", "skip": "skipped"}.get(state)
        if status is None:
            status = (
                "in_use"
                if name in in_use
                else ("standby" if provider.transport == "cli" else "api_key")
            )
        out.append(
            {
                "name": name,
                "type": provider.type,
                "transport": provider.transport,
                "worker_only": provider.worker_only,
                "account": provider.account,
                "subscription": provider.transport == "cli",
                "api_key_env": provider.api_key_env,
                "status": status,
                "reason": reason,
                "windows": windows,
                "reported_at": row.updated_at.isoformat() if row else None,
                "stale": any(
                    w["stale"] for w in windows.values() if w["status"] != "reset"
                ),
            }
        )
    return out


def routing_report(providers: Providers) -> dict:
    """What the router sees and would pick now, for Ergonaut's Routing page:
    each provider's windows against its limits, every tier's candidates, the
    routing text and whether it's compiled, and recent switches."""
    from django_ergo.bots.usage_sync import capacity_report
    from django_ergo.conversation.models import RoutingPolicy
    from django_ergo.conversation.models import RoutingSwitch
    from django_ergo.conversation.models import RoutingText

    routing = providers.routing
    saved = RoutingText.objects.first()
    text = routing_text(routing)
    sha = text_sha(text)
    now = _Now(providers, current_usage(), active_rules(routing))
    tiers, agents = _tier_rows(now), _agent_rows(now)
    in_use = {
        c["provider"]
        for t in tiers + agents
        for c in t["candidates"]
        if c["state"] == "pick"
    }
    source = "page" if saved is not None else ("file" if routing.text else "")
    return {
        "providers": _provider_rows(now, in_use),
        "capacity": capacity_report(providers),
        "tiers": tiers,
        "agents": agents,
        "text": text,
        "text_source": source,
        "file_text": routing.text,
        "updated_at": saved.updated_at.isoformat() if saved else None,
        "compiled": bool(sha) and RoutingPolicy.objects.filter(source_sha=sha).exists(),
        "compiling": sha in _compiling,
        "compile_error": _failed.get(sha, ""),
        "rules": now.rules.model_dump(),
        "default_max_used": DEFAULT_MAX_USED,
        "usage": now.usage,
        "switches": [
            {
                "at": switch.created_at.isoformat(),
                "session_id": str(switch.session_id) if switch.session_id else None,
                "label": switch.label,
                "tier": switch.tier,
                "from": switch.from_model,
                "to": switch.to_model,
                "reason": switch.reason,
            }
            for switch in RoutingSwitch.objects.all()[:20]
        ],
    }
