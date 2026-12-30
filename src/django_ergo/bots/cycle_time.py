"""Recency-weighted cycle-time calibration primitives."""

from __future__ import annotations

import copy
import math
import re
from collections import OrderedDict
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any

from django_ergo.conversation.pr_utils import classify_pr
from django_ergo.conversation.pr_utils import validate_repo_slug

if TYPE_CHECKING:
    from collections.abc import Sequence

WINDOW_SIZE = 30
EWMA_HALF_LIFE = 10
PR_CACHE_SECONDS = 180
PR_CACHE_MAX_ENTRIES = 128
MIN_KIND_SAMPLES = 3
LOOKBACK_DAYS = 90
OBSERVATION_SCAN_CAP = 500
LAUNCH_SCAN_CAP = 500

_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_CACHE: OrderedDict[str, tuple[float, list[dict[str, Any]]]] = OrderedDict()

ETA_INSTRUCTIONS = (
    "When giving delivery ETAs, call `ergo_estimate_eta` and report both parts: "
    "`execution_only_eta` (coding/execution work only) and `all_in_eta` (execution "
    "plus PR review/merge, deploy-to-live cycles for open or planned PRs, and any "
    "downstream waits), citing whether calibration is empirical or assumed prior. "
    "Track active task ETAs with `ergo_eta_drift` (scoped by `task_key`): on-time "
    "or early countdowns update freely, while extensions past the Anti-Zeno "
    "thresholds (`slip_ratio > 1.5` or `reset_count >= 2`) require a `reason_code` "
    "(`scope_change`, `bug_hotfix`, `uncalibrated_stage`, `infra_wait`, `slow_rate`). "
    "Pass `complete=true` when a task finishes so subsequent tasks start with a "
    "clean baseline."
)


def _parse_float(value: Any, msg: str) -> float:
    if isinstance(value, bool):
        raise ValueError(msg)  # noqa: TRY004
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(msg) from exc


def _nonneg_float(value: Any, name: str) -> float:
    msg = f"{name} must be finite and nonnegative"
    numeric = _parse_float(value, msg)
    if not math.isfinite(numeric) or numeric < 0:
        raise ValueError(msg)
    return numeric


def weighted_percentile(
    values: Sequence[float], percentile: float, *, half_life: float = EWMA_HALF_LIFE
) -> float | None:
    """Return a weighted empirical quantile; input is oldest to newest.

    Weights halve every ``half_life`` observations, so recent samples influence
    calibration smoothly and no deployment revision can clear the window.
    """
    percentile_msg = "percentile must be between zero and one"
    percentile_f = _parse_float(percentile, percentile_msg)
    if not math.isfinite(percentile_f) or not 0 <= percentile_f <= 1:
        raise ValueError(percentile_msg)

    half_life_msg = "half_life must be positive and finite"
    half_life_f = _parse_float(half_life, half_life_msg)
    if not math.isfinite(half_life_f) or half_life_f <= 0:
        raise ValueError(half_life_msg)

    if not values:
        return None
    cleaned = [_nonneg_float(raw, "samples") for raw in values]
    weighted = sorted(
        (value, 2 ** (-(len(cleaned) - 1 - index) / half_life_f))
        for index, value in enumerate(cleaned)
    )
    threshold = percentile_f * sum(weight for _, weight in weighted)
    cumulative = 0.0
    for value, weight in weighted:
        cumulative += weight
        if cumulative >= threshold:
            return value
    return weighted[-1][0]


def fetch_prs(repo: str) -> list[dict]:
    """Fetch recent merged PRs; failures are treated as unavailable without caching."""
    import json
    import subprocess
    import time

    from django_ergo.protected_env import scrubbed_env

    repo = validate_repo_slug(repo)
    cache_key = repo.lower()
    cached = _CACHE.get(cache_key)
    if cached is not None:
        if time.monotonic() - cached[0] < PR_CACHE_SECONDS:
            _CACHE.move_to_end(cache_key)
            return copy.deepcopy(cached[1])
        _CACHE.pop(cache_key, None)
    try:
        proc = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "gh",
                "pr",
                "list",
                f"--repo={repo}",
                "--state",
                "merged",
                "--limit",
                str(WINDOW_SIZE),
                "--json",
                "number,title,labels,createdAt,mergedAt,mergeCommit,headRefName",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=scrubbed_env(),
        )
        if proc.returncode != 0:
            return []
        rows = json.loads(proc.stdout)
        if not isinstance(rows, list):
            return []
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    cleaned = [copy.deepcopy(row) for row in rows if isinstance(row, dict)]
    _CACHE[cache_key] = (time.monotonic(), cleaned)
    _CACHE.move_to_end(cache_key)
    while len(_CACHE) > PR_CACHE_MAX_ENTRIES:
        _CACHE.popitem(last=False)
    return copy.deepcopy(cleaned)


def _baseline_priors(repo: str, kind: str) -> dict[str, float]:
    baseline = {
        "boundcorp/storytime": {"hotfix": 105, "feature": 180},
        "boundcorp/django-ergo": {"hotfix": 35, "feature": 45},
    }.get(repo.lower(), {"hotfix": 60, "feature": 120})[kind]
    return {
        "coding": baseline * 0.5,
        "pr_to_merge": baseline * 0.35,
        "merge_to_live": baseline * 0.15,
    }


def _to_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _load_local_merged_prs(repo: str, seen: set[Any]) -> list[dict[str, Any]]:
    from django_ergo.conversation.models import ConversationAttachment

    extra: list[dict[str, Any]] = []
    for meta in (
        ConversationAttachment.objects.filter(
            metadata__repo__iexact=repo,
            metadata__link="github_pr",
            metadata__state="merged",
        )
        .order_by("-updated_at")
        .values_list("metadata", flat=True)[:WINDOW_SIZE]
    ):
        if (
            not isinstance(meta, dict)
            or meta.get("number") in seen
            or not meta.get("created_at")
            or not meta.get("merged_at")
        ):
            continue
        seen.add(meta.get("number"))
        extra.append(
            {
                "number": meta.get("number"),
                "title": meta.get("title", ""),
                "labels": [{"name": meta.get("kind", "feature")}],
                "headRefName": meta.get("branch", ""),
                "createdAt": meta["created_at"],
                "mergedAt": meta["merged_at"],
                "mergeCommit": {"oid": meta.get("merge_commit_sha") or ""},
            }
        )
    return extra


def _attach_live_watches(
    pr_shas: list[tuple[datetime, str, str]],
) -> list[tuple[datetime, str, float]]:
    from django_ergo.conversation.models import LiveWatch

    if not pr_shas:
        return []
    lower_shas = sorted({sha for _, _, sha in pr_shas})
    watches_by_sha: dict[str, list[datetime]] = {}
    for rev, settled in (
        LiveWatch.objects.filter(
            revision__in=lower_shas,
            status="live",
            settled_at__isnull=False,
        )
        .order_by("settled_at")
        .values_list("revision", "settled_at")
    ):
        watches_by_sha.setdefault(rev.lower(), []).append(_to_utc(settled))

    samples: list[tuple[datetime, str, float]] = []
    for merged_utc, category, sha_lower in pr_shas:
        for settled_utc in watches_by_sha.get(sha_lower, ()):
            if settled_utc >= merged_utc:
                samples.append(
                    (
                        merged_utc,
                        category,
                        (settled_utc - merged_utc).total_seconds() / 60,
                    )
                )
                break
    return samples


def _collect_pr_samples(
    repo: str, *, pr_fetcher=None
) -> tuple[list[tuple[datetime, str, float]], list[tuple[datetime, str, float]]]:
    from django.utils.dateparse import parse_datetime

    rows = list((pr_fetcher or fetch_prs)(repo) or [])
    seen = {
        row.get("number")
        for row in rows
        if isinstance(row, dict) and row.get("number") is not None
    }
    rows.extend(_load_local_merged_prs(repo, seen))

    pr_to_merge: list[tuple[datetime, str, float]] = []
    pr_shas: list[tuple[datetime, str, str]] = []
    for pr in rows:
        if not isinstance(pr, dict):
            continue
        try:
            created = parse_datetime(pr.get("createdAt") or "")
            merged = parse_datetime(pr.get("mergedAt") or "")
        except (ValueError, TypeError):
            continue
        if not created or not merged:
            continue
        created_utc = _to_utc(created)
        merged_utc = _to_utc(merged)
        if merged_utc < created_utc:
            continue
        category = classify_pr(pr)
        pr_to_merge.append(
            (merged_utc, category, (merged_utc - created_utc).total_seconds() / 60)
        )
        commit = pr.get("mergeCommit")
        sha = commit.get("oid") if isinstance(commit, dict) else ""
        if isinstance(sha, str) and _SHA40_RE.fullmatch(sha):
            pr_shas.append((merged_utc, category, sha.lower()))

    return pr_to_merge, _attach_live_watches(pr_shas)


def _launch_matches_repo(
    launch, repo_lower: str, observed_workers: set[Any]
) -> tuple[bool, str | None]:
    request = launch.request or {}
    if not isinstance(request, dict):
        request = {}
    scope = request.get("scope") or {}
    repositories = scope.get("repositories") if isinstance(scope, dict) else None
    spec = request.get("spec") or {}
    workspace = spec.get("workspace") if isinstance(spec, dict) else None
    mapped = repositories.get(workspace) if isinstance(repositories, dict) else None
    req_repo = request.get("repo")
    matched = (
        (isinstance(req_repo, str) and req_repo.lower() == repo_lower)
        or (isinstance(mapped, str) and mapped.lower() == repo_lower)
        or launch.worker_id in observed_workers
    )
    category = (
        request.get("kind") if request.get("kind") in {"hotfix", "feature"} else None
    )
    return matched, category


def _observed_worker_ids(repo_lower: str, cutoff: datetime) -> set[Any]:
    from django_ergo.conversation.models import AgentWorkspaceObservation

    obs_rows = (
        AgentWorkspaceObservation.objects.filter(
            created_at__gte=cutoff,
            canonical_remote__icontains=repo_lower,
            run_session__worker__isnull=False,
        )
        .order_by("-created_at")
        .values_list("canonical_remote", "run_session__worker_id")[
            :OBSERVATION_SCAN_CAP
        ]
    )
    suffixes = (f"/{repo_lower}", f":{repo_lower}")
    return {
        worker_id
        for remote, worker_id in obs_rows
        if (remote or "")
        .strip()
        .lower()
        .removesuffix(".git")
        .rstrip("/")
        .endswith(suffixes)
    }


def _collect_coding_samples(repo: str) -> list[tuple[datetime, str | None, float]]:
    from django.utils import timezone

    from django_ergo.conversation.models import AgentLaunch

    repo_lower = repo.lower()
    cutoff = timezone.now() - timedelta(days=LOOKBACK_DAYS)
    observed_workers = _observed_worker_ids(repo_lower, cutoff)

    base_launches = (
        AgentLaunch.objects.select_related("worker")
        .filter(
            worker__status="completed",
            worker__started_at__isnull=False,
            worker__completed_at__isnull=False,
            worker__completed_at__gte=cutoff,
        )
        .order_by("-worker__completed_at")
    )

    samples: list[tuple[datetime, str | None, float]] = []
    seen_launch_ids: set[Any] = set()

    def _consume(launch) -> None:
        worker = launch.worker
        if worker.completed_at < worker.started_at:
            return
        matched, category = _launch_matches_repo(launch, repo_lower, observed_workers)
        if not matched:
            return
        completed_utc = _to_utc(worker.completed_at)
        started_utc = _to_utc(worker.started_at)
        samples.append(
            (
                completed_utc,
                category,
                (completed_utc - started_utc).total_seconds() / 60,
            )
        )

    if observed_workers:
        for launch in base_launches.filter(worker_id__in=observed_workers)[
            :WINDOW_SIZE
        ]:
            seen_launch_ids.add(launch.pk)
            _consume(launch)
            if len(samples) >= WINDOW_SIZE:
                return samples

    fallback_qs = (
        base_launches.exclude(pk__in=seen_launch_ids)
        if seen_launch_ids
        else base_launches
    )
    for launch in fallback_qs[:LAUNCH_SCAN_CAP]:
        _consume(launch)
        if len(samples) >= WINDOW_SIZE:
            break
    return samples


def _summarize_phase(
    entries: list[tuple[datetime, str | None, float]], kind: str, prior_value: float
) -> tuple[str, dict[str, Any]]:
    ordered = sorted(entries, key=lambda x: x[0])
    kind_values = [v for _, k, v in ordered if k == kind][-WINDOW_SIZE:]
    repo_values = [v for _, _, v in ordered][-WINDOW_SIZE:]
    values = kind_values if len(kind_values) >= MIN_KIND_SAMPLES else repo_values
    tier = (
        "kind"
        if len(kind_values) >= MIN_KIND_SAMPLES
        else "repo"
        if values
        else "prior"
    )
    p50 = weighted_percentile(values, 0.5) if values else prior_value
    p80 = weighted_percentile(values, 0.8) if values else prior_value * 1.5
    return tier, {
        "p50_minutes": p50,
        "p80_minutes": p80,
        "sample_count": len(values),
        "source": "empirical" if values else "assumed_prior",
    }


def _discover_session_open_prs(session, repo: str) -> list[dict[str, Any]]:
    from django_ergo.conversation.models import ConversationAttachment

    if session is None or session.pk is None or session._state.adding:  # noqa: SLF001
        return []
    discovered: list[dict[str, Any]] = []
    seen_keys: set[tuple[Any, ...]] = set()
    for row in (
        ConversationAttachment.objects.filter(
            session=session,
            metadata__link="github_pr",
            metadata__repo__iexact=repo,
            metadata__state__in=["open", "draft", ""],
        )
        .order_by("-updated_at")
        .values("url", "metadata")
    ):
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        pr_repo = str(meta.get("repo") or repo).lower()
        pr_num = meta.get("number")
        dedup_key: tuple[Any, ...] = (
            ("num", pr_repo, pr_num)
            if pr_num is not None
            else ("url", str(row.get("url") or ""))
        )
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        discovered.append(row)
        if len(discovered) >= WINDOW_SIZE:
            break
    return discovered


def _resolve_open_pr_entry(
    entry: Any, default_repo: str, default_kind: str
) -> tuple[str, str, int | None, str | None]:
    if not isinstance(entry, dict):
        msg = "each open_prs entry must be a dict"
        raise TypeError(msg)
    meta = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
    raw_repo = entry.get("repo") or meta.get("repo") or default_repo
    pr_repo = validate_repo_slug(raw_repo)

    raw_kind = entry.get("kind") if "kind" in entry else meta.get("kind")
    if raw_kind is not None and raw_kind != "":
        if raw_kind not in {"hotfix", "feature"}:
            msg = "PR kind must be hotfix or feature"
            raise ValueError(msg)
        pr_kind = raw_kind
    else:
        labels = entry.get("labels") if "labels" in entry else meta.get("labels")
        title = entry.get("title") if "title" in entry else meta.get("title")
        branch = (
            entry.get("headRefName")
            if "headRefName" in entry
            else (entry.get("branch") or meta.get("branch"))
        )
        if labels or title or branch:
            pr_kind = classify_pr(
                {
                    "labels": labels,
                    "title": title or "",
                    "headRefName": branch or "",
                }
            )
        else:
            pr_kind = default_kind

    pr_number = (
        entry.get("number") if entry.get("number") is not None else meta.get("number")
    )
    pr_url = entry.get("url")
    return pr_repo, pr_kind, pr_number, pr_url


def _resolve_bounds(  # noqa: PLR0913
    scalar: float | None,
    p50_arg: float | None,
    p80_arg: float | None,
    *,
    name: str,
    default_p50: float,
    default_p80: float,
) -> tuple[float, float]:
    scalar_val = (
        _nonneg_float(scalar, f"{name}_minutes") if scalar is not None else None
    )
    p50_val = _nonneg_float(p50_arg, f"{name}_p50_min") if p50_arg is not None else None
    p80_val = _nonneg_float(p80_arg, f"{name}_p80_min") if p80_arg is not None else None
    if p50_val is not None or p80_val is not None:
        resolved_p50 = (
            p50_val
            if p50_val is not None
            else (scalar_val if scalar_val is not None else p80_val)
        )
        resolved_p80 = p80_val if p80_val is not None else resolved_p50
        assert resolved_p50 is not None
        assert resolved_p80 is not None
        if resolved_p80 < resolved_p50:
            msg = f"{name}_p80_min must be >= {name}_p50_min"
            raise ValueError(msg)
        return resolved_p50, resolved_p80
    if scalar_val is not None:
        return scalar_val, scalar_val
    return default_p50, default_p80


def _aggregate_provenance(
    active_components: list[tuple[str, str, str, str, int]],
) -> tuple[str, bool, int]:
    """Summarize distinct calibration histories contributing to the estimate."""
    active_tiers = [component[3] for component in active_components]
    if not active_tiers:
        source = "caller_supplied"
        is_empirical = False
    elif all(tier == "prior" for tier in active_tiers):
        source = "fallback_prior"
        is_empirical = False
    elif "prior" in active_tiers:
        source = "hybrid_empirical_plus_prior"
        is_empirical = True
    elif all(tier == "kind" for tier in active_tiers):
        source = "empirical_repo_kind"
        is_empirical = True
    else:
        source = "empirical_repo"
        is_empirical = True

    grouped: dict[tuple[str, str], list[tuple[str, str, int]]] = {}
    for component_repo, phase, component_kind, tier, count in active_components:
        if tier != "prior":
            grouped.setdefault((component_repo, phase), []).append(
                (component_kind, tier, count)
            )
    sample_count = 0
    for components in grouped.values():
        repo_counts = [count for _, tier, count in components if tier == "repo"]
        if repo_counts:
            sample_count += max(repo_counts)
        else:
            kind_counts = {
                component_kind: count for component_kind, _, count in components
            }
            sample_count += sum(kind_counts.values())

    return source, is_empirical, sample_count


def estimate(  # noqa: C901, PLR0913, PLR0915
    repo: str,
    kind: str = "feature",
    execution_only_minutes: float | None = None,
    downstream_minutes: float | None = 0,
    include_open_prs: bool = True,
    *,
    execution_only_p50_min: float | None = None,
    execution_only_p80_min: float | None = None,
    downstream_p50_min: float | None = None,
    downstream_p80_min: float | None = None,
    open_prs: list[dict] | None = None,
    pr_fetcher=None,
    session=None,
) -> dict:
    """Calibrate phase distributions from exact-revision history and explicit priors."""
    repo = validate_repo_slug(repo)
    if kind not in {"feature", "hotfix"}:
        msg = "kind must be hotfix or feature"
        raise ValueError(msg)
    if not isinstance(include_open_prs, bool):
        msg = "include_open_prs must be a boolean"
        raise TypeError(msg)
    if open_prs is not None and not isinstance(open_prs, list):
        msg = "open_prs must be a list of PR dicts"
        raise ValueError(msg)

    # Validate explicit open_prs early before hitting DB/subprocess.
    resolved_explicit_prs: list[tuple[str, str, int | None, str | None]] | None = None
    if open_prs is not None:
        resolved_explicit_prs = [
            _resolve_open_pr_entry(entry, repo, kind) for entry in open_prs
        ]

    execution_supplied = any(
        value is not None
        for value in (
            execution_only_minutes,
            execution_only_p50_min,
            execution_only_p80_min,
        )
    )
    downstream_supplied = (
        (downstream_minutes is not None and downstream_minutes != 0)
        or downstream_p50_min is not None
        or downstream_p80_min is not None
    )

    # Validate numeric bounds early.
    _resolve_bounds(
        execution_only_minutes,
        execution_only_p50_min,
        execution_only_p80_min,
        name="execution_only",
        default_p50=0.0,
        default_p80=0.0,
    )
    down_p50, down_p80 = _resolve_bounds(
        0.0 if downstream_minutes is None else downstream_minutes,
        downstream_p50_min,
        downstream_p80_min,
        name="downstream",
        default_p50=0.0,
        default_p80=0.0,
    )

    pr_samples_cache: dict[
        str,
        tuple[list[tuple[datetime, str, float]], list[tuple[datetime, str, float]]],
    ] = {}

    def _get_pr_samples(
        target_repo: str,
    ) -> tuple[list[tuple[datetime, str, float]], list[tuple[datetime, str, float]]]:
        key = target_repo.lower()
        if key not in pr_samples_cache:
            pr_samples_cache[key] = _collect_pr_samples(
                target_repo, pr_fetcher=pr_fetcher
            )
        return pr_samples_cache[key]

    pr_to_merge_samples, merge_to_live_samples = _get_pr_samples(repo)
    coding_samples = _collect_coding_samples(repo)
    samples = {
        "coding": coding_samples,
        "pr_to_merge": pr_to_merge_samples,
        "merge_to_live": merge_to_live_samples,
    }
    priors = _baseline_priors(repo, kind)
    phases: dict[str, dict[str, Any]] = {}
    tiers: dict[str, str] = {}
    for phase, entries in samples.items():
        tier, summary = _summarize_phase(entries, kind, priors[phase])
        tiers[phase] = tier
        phases[phase] = summary

    exec_p50, exec_p80 = _resolve_bounds(
        execution_only_minutes,
        execution_only_p50_min,
        execution_only_p80_min,
        name="execution_only",
        default_p50=phases["coding"]["p50_minutes"],
        default_p80=phases["coding"]["p80_minutes"],
    )

    discovered_open_prs: list[dict[str, Any]] | None = None
    if open_prs is None and include_open_prs and session is not None:
        discovered_open_prs = _discover_session_open_prs(session, repo)

    def _pr_cycle_phases(
        pr_repo: str, pr_kind: str
    ) -> tuple[str, dict[str, Any], str, dict[str, Any]]:
        if pr_repo.lower() == repo.lower() and pr_kind == kind:
            return (
                tiers["pr_to_merge"],
                phases["pr_to_merge"],
                tiers["merge_to_live"],
                phases["merge_to_live"],
            )
        p2m_samples, m2l_samples = _get_pr_samples(pr_repo)
        pr_priors = _baseline_priors(pr_repo, pr_kind)
        p2m_tier, p2m = _summarize_phase(p2m_samples, pr_kind, pr_priors["pr_to_merge"])
        m2l_tier, m2l = _summarize_phase(
            m2l_samples, pr_kind, pr_priors["merge_to_live"]
        )
        return p2m_tier, p2m, m2l_tier, m2l

    active_components: list[tuple[str, str, str, str, int]] = []
    if not execution_supplied:
        active_components.append(
            (
                repo.lower(),
                "coding",
                kind,
                tiers["coding"],
                phases["coding"]["sample_count"],
            )
        )

    pr_cycle_breakdown: list[dict[str, Any]] = []
    if open_prs is not None:
        result_open_prs: list[dict[str, Any]] | None = [dict(x) for x in open_prs]
        assert resolved_explicit_prs is not None
        for pr_repo, pr_kind, pr_number, pr_url in resolved_explicit_prs:
            p2m_tier, p2m, m2l_tier, m2l = _pr_cycle_phases(pr_repo, pr_kind)
            active_components.extend(
                [
                    (
                        pr_repo.lower(),
                        "pr_to_merge",
                        pr_kind,
                        p2m_tier,
                        p2m["sample_count"],
                    ),
                    (
                        pr_repo.lower(),
                        "merge_to_live",
                        pr_kind,
                        m2l_tier,
                        m2l["sample_count"],
                    ),
                ]
            )
            pr_cycle_breakdown.append(
                {
                    "repo": pr_repo,
                    "kind": pr_kind,
                    "number": pr_number,
                    "url": pr_url,
                    "pr_to_merge": p2m,
                    "merge_to_live": m2l,
                    "p50_minutes": p2m["p50_minutes"] + m2l["p50_minutes"],
                    "p80_minutes": p2m["p80_minutes"] + m2l["p80_minutes"],
                }
            )
        pr_cycles_count = len(pr_cycle_breakdown)
    elif discovered_open_prs:
        result_open_prs = discovered_open_prs
        for entry in discovered_open_prs:
            pr_repo, pr_kind, pr_number, pr_url = _resolve_open_pr_entry(
                entry, repo, kind
            )
            p2m_tier, p2m, m2l_tier, m2l = _pr_cycle_phases(pr_repo, pr_kind)
            active_components.extend(
                [
                    (
                        pr_repo.lower(),
                        "pr_to_merge",
                        pr_kind,
                        p2m_tier,
                        p2m["sample_count"],
                    ),
                    (
                        pr_repo.lower(),
                        "merge_to_live",
                        pr_kind,
                        m2l_tier,
                        m2l["sample_count"],
                    ),
                ]
            )
            pr_cycle_breakdown.append(
                {
                    "repo": pr_repo,
                    "kind": pr_kind,
                    "number": pr_number,
                    "url": pr_url,
                    "pr_to_merge": p2m,
                    "merge_to_live": m2l,
                    "p50_minutes": p2m["p50_minutes"] + m2l["p50_minutes"],
                    "p80_minutes": p2m["p80_minutes"] + m2l["p80_minutes"],
                }
            )
        pr_cycles_count = len(pr_cycle_breakdown)
    else:
        result_open_prs = discovered_open_prs
        p2m = phases["pr_to_merge"]
        m2l = phases["merge_to_live"]
        active_components.extend(
            [
                (
                    repo.lower(),
                    "pr_to_merge",
                    kind,
                    tiers["pr_to_merge"],
                    p2m["sample_count"],
                ),
                (
                    repo.lower(),
                    "merge_to_live",
                    kind,
                    tiers["merge_to_live"],
                    m2l["sample_count"],
                ),
            ]
        )
        pr_cycle_breakdown.append(
            {
                "repo": repo,
                "kind": kind,
                "number": None,
                "url": None,
                "planned": True,
                "pr_to_merge": p2m,
                "merge_to_live": m2l,
                "p50_minutes": p2m["p50_minutes"] + m2l["p50_minutes"],
                "p80_minutes": p2m["p80_minutes"] + m2l["p80_minutes"],
            }
        )
        pr_cycles_count = 1

    source, is_empirical, sample_count = _aggregate_provenance(active_components)

    pr_p50 = sum(c["p50_minutes"] for c in pr_cycle_breakdown)
    pr_p80 = sum(c["p80_minutes"] for c in pr_cycle_breakdown)
    p50 = exec_p50 + pr_p50 + down_p50
    p80 = exec_p80 + pr_p80 + down_p80

    return {
        "execution_only_eta": {
            "source": "caller_supplied"
            if execution_supplied
            else phases["coding"]["source"],
            "minutes": exec_p50,
            "p50_minutes": exec_p50,
            "p80_minutes": exec_p80,
            "range": f"{exec_p50:.0f}-{exec_p80:.0f} minutes",
        },
        "downstream_eta": {
            "source": "caller_supplied"
            if downstream_supplied or down_p50 > 0 or down_p80 > 0
            else "none",
            "minutes": down_p50,
            "p50_minutes": down_p50,
            "p80_minutes": down_p80,
            "range": f"{down_p50:.0f}-{down_p80:.0f} minutes",
        },
        "all_in_eta": {
            "minutes": p50,
            "p50_minutes": p50,
            "p80_minutes": p80,
            "range": f"{p50:.0f}-{p80:.0f} minutes",
        },
        "p50_minutes": p50,
        "p80_minutes": p80,
        "sample_count": sample_count,
        "window_size": WINDOW_SIZE,
        "calibration_source": source,
        "is_empirical": is_empirical,
        "phase_breakdown": phases,
        "pr_cycles_count": pr_cycles_count,
        "pr_cycle_breakdown": pr_cycle_breakdown,
        "open_prs": result_open_prs,
    }


def _build_drift_tool_event(
    reason_code: Any, delta_minutes: Any, note: Any
) -> dict[str, Any] | None:
    if reason_code is None:
        reason_code = ""
    if not isinstance(reason_code, str):
        msg = "reason_code must be a string"
        raise TypeError(msg)
    if note is None:
        note = ""
    if not isinstance(note, str):
        msg = "note must be a string"
        raise TypeError(msg)
    if isinstance(delta_minutes, bool):
        msg = "delta_minutes must be a finite nonnegative number"
        raise ValueError(msg)  # noqa: TRY004
    has_delta = delta_minutes is not None and delta_minutes != 0
    if not reason_code and (has_delta or note):
        msg = "A reason code is required to record a slip"
        raise ValueError(msg)
    if not reason_code:
        return None
    return {
        "reason_kind": reason_code,
        "delta_minutes": 0 if delta_minutes is None else delta_minutes,
        "note": note,
    }


def eta_toolkit(ctx):
    """Expose ETA calibration and session drift to every bot."""
    from django_ergo.bots import eta_drift
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import bot_tool

    @bot_tool(
        name="ergo_estimate_eta",
        description=(
            "Estimate execution-only and all-in delivery time with labeled "
            "empirical calibration, priors, optional p50/p80 bounds, and open PRs."
        ),
        parameters={
            "repo": {"type": "string"},
            "kind": {"type": "string", "enum": ["hotfix", "feature"]},
            "execution_only_minutes": {"type": "number"},
            "execution_only_p50_min": {"type": "number"},
            "execution_only_p80_min": {"type": "number"},
            "downstream_minutes": {"type": "number"},
            "downstream_p50_min": {"type": "number"},
            "downstream_p80_min": {"type": "number"},
            "include_open_prs": {"type": "boolean"},
            "open_prs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string"},
                        "kind": {"type": "string", "enum": ["hotfix", "feature"]},
                        "number": {"type": "integer"},
                        "title": {"type": "string"},
                        "headRefName": {"type": "string"},
                        "labels": {"type": "array"},
                        "url": {"type": "string"},
                    },
                },
            },
            "task_key": {"type": "string"},
        },
        required=["repo"],
    )
    def estimate_eta(  # noqa: PLR0913
        repo: str,
        kind: str = "feature",
        execution_only_minutes: float | None = None,
        downstream_minutes: float | None = 0,
        include_open_prs: bool = True,
        execution_only_p50_min: float | None = None,
        execution_only_p80_min: float | None = None,
        downstream_p50_min: float | None = None,
        downstream_p80_min: float | None = None,
        open_prs: list[dict] | None = None,
        task_key: str = "default",
    ) -> dict:
        try:
            result = estimate(
                repo,
                kind,
                execution_only_minutes,
                downstream_minutes,
                include_open_prs,
                execution_only_p50_min=execution_only_p50_min,
                execution_only_p80_min=execution_only_p80_min,
                downstream_p50_min=downstream_p50_min,
                downstream_p80_min=downstream_p80_min,
                open_prs=open_prs,
                session=ctx.session,
            )
            has_persisted_session = (
                ctx.session is not None
                and ctx.session.pk is not None
                and not ctx.session._state.adding  # noqa: SLF001
            )
            result["drift_ledger"] = (
                eta_drift.update(ctx.session.pk, task_key=task_key)
                if has_persisted_session
                else None
            )
            return result
        except (ValueError, TypeError) as exc:
            return {"error": str(exc)}

    @bot_tool(
        name="ergo_eta_drift",
        description=(
            "Read, update, or complete a task's ETA drift ledger in the current "
            "session. Revisions that extend past attribution thresholds require "
            "a reason code; on-time or early countdowns do not."
        ),
        parameters={
            "current_eta_minutes": {"type": "number"},
            "reason_code": {"type": "string", "enum": sorted(eta_drift.REASONS)},
            "delta_minutes": {"type": "number"},
            "note": {"type": "string"},
            "task_key": {"type": "string"},
            "complete": {"type": "boolean"},
        },
    )
    def drift(  # noqa: PLR0913
        current_eta_minutes: float | None = None,
        reason_code: str | None = "",
        delta_minutes: float | None = 0,
        note: str | None = "",
        task_key: str = "default",
        complete: bool = False,
    ) -> dict:
        if (
            ctx.session is None or ctx.session.pk is None or ctx.session._state.adding  # noqa: SLF001
        ):
            return {"error": "A conversation session is required"}
        try:
            event = _build_drift_tool_event(reason_code, delta_minutes, note)
            ledger = eta_drift.update(
                ctx.session.pk,
                current_eta_min=current_eta_minutes,
                slip_event=event,
                task_key=task_key,
                complete=complete,
            )
        except (ValueError, TypeError) as exc:
            return {
                "error": str(exc),
                "allowed_reason_codes": sorted(eta_drift.REASONS),
            }
        is_write = current_eta_minutes is not None or event is not None or complete
        if ledger is None and is_write:
            return {"error": "Conversation session not found"}
        return {"drift_ledger": ledger}

    return FunctionToolkit([estimate_eta.__bot_tool__, drift.__bot_tool__], ctx)
