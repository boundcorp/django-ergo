"""Recency-weighted cycle-time calibration primitives."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from django_ergo.conversation.pr_utils import classify_pr

if TYPE_CHECKING:
    from collections.abc import Sequence

WINDOW_SIZE = 30
EWMA_HALF_LIFE = 10
PR_CACHE_SECONDS = 180
MIN_KIND_SAMPLES = 3


def weighted_percentile(
    values: Sequence[float], percentile: float, *, half_life: float = EWMA_HALF_LIFE
) -> float | None:
    """Return a weighted empirical quantile; input is oldest to newest.

    Weights halve every ``half_life`` observations, so recent samples influence
    calibration smoothly and no deployment revision can clear the window.
    """
    if not 0 <= percentile <= 1:
        msg = "percentile must be between zero and one"
        raise ValueError(msg)
    if not math.isfinite(half_life) or half_life <= 0:
        msg = "half_life must be positive and finite"
        raise ValueError(msg)
    if not values:
        return None
    if any(not math.isfinite(v) or v < 0 for v in values):
        msg = "samples must be finite and nonnegative"
        raise ValueError(msg)
    weighted = sorted(
        (value, 2 ** (-(len(values) - 1 - index) / half_life))
        for index, value in enumerate(values)
    )
    threshold = percentile * sum(weight for _, weight in weighted)
    cumulative = 0.0
    for value, weight in weighted:
        cumulative += weight
        if cumulative >= threshold:
            return value
    return weighted[-1][0]


def fetch_prs(repo: str) -> list[dict]:
    """Fetch recent merged PRs; failures are deliberately treated as unavailable."""
    import json
    import subprocess
    import time

    from django_ergo.protected_env import scrubbed_env

    cached = _CACHE.get(repo)
    if cached and time.monotonic() - cached[0] < PR_CACHE_SECONDS:
        return cached[1]
    try:
        proc = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "gh",
                "pr",
                "list",
                "--repo",
                repo,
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
        rows = json.loads(proc.stdout) if proc.returncode == 0 else []
        if not isinstance(rows, list):
            rows = []
    except (OSError, subprocess.TimeoutExpired, ValueError):
        rows = []
    _CACHE[repo] = (time.monotonic(), rows)
    return rows


_CACHE: dict = {}


def estimate(  # noqa: C901, PLR0912, PLR0913, PLR0915
    repo: str,
    kind: str = "feature",
    execution_only_minutes: float | None = None,
    downstream_minutes: float = 0,
    include_open_prs: bool = True,
    *,
    pr_fetcher=None,
    session=None,
) -> dict:
    """Calibrate phase distributions from exact-revision history and explicit priors."""
    import re
    from datetime import UTC

    from django.conf import settings
    from django.utils.dateparse import parse_datetime

    from django_ergo.conversation.models import AgentLaunch
    from django_ergo.conversation.models import AgentWorkspaceObservation
    from django_ergo.conversation.models import ConversationAttachment
    from django_ergo.conversation.models import LiveWatch

    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        msg = "repo must be an owner/name slug"
        raise ValueError(msg)
    if kind not in {"feature", "hotfix"}:
        msg = "kind must be hotfix or feature"
        raise ValueError(msg)
    for value in (execution_only_minutes, downstream_minutes):
        if value is not None and (not math.isfinite(value) or value < 0):
            msg = "minutes must be finite and nonnegative"
            raise ValueError(msg)
    downstream_minutes = downstream_minutes or 0
    rows = list((pr_fetcher or fetch_prs)(repo) or [])
    seen = {row.get("number") for row in rows if row.get("number") is not None}
    for meta in (
        ConversationAttachment.objects.filter(
            metadata__repo=repo, metadata__link="github_pr", metadata__state="merged"
        )
        .order_by("-updated_at")
        .values_list("metadata", flat=True)[:WINDOW_SIZE]
    ):
        if (
            meta.get("number") in seen
            or not meta.get("created_at")
            or not meta.get("merged_at")
        ):
            continue
        seen.add(meta.get("number"))
        rows.append(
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
    samples = {"coding": [], "pr_to_merge": [], "merge_to_live": []}
    for pr in rows:
        try:
            created = parse_datetime(pr.get("createdAt") or "")
            merged = parse_datetime(pr.get("mergedAt") or "")
        except (ValueError, TypeError):
            continue
        if not created or not merged:
            continue
        # GitHub timestamps are UTC; legacy local metadata may be naive.
        created = (
            created.replace(tzinfo=UTC)
            if created.tzinfo is None
            else created.astimezone(UTC)
        )
        merged = (
            merged.replace(tzinfo=UTC)
            if merged.tzinfo is None
            else merged.astimezone(UTC)
        )
        if merged < created:
            continue
        category = classify_pr(pr)
        samples["pr_to_merge"].append(
            (merged, category, (merged - created).total_seconds() / 60)
        )
        sha = (pr.get("mergeCommit") or {}).get("oid") or ""
        if re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            watch = (
                LiveWatch.objects.filter(
                    revision=sha,
                    status="live",
                    settled_at__gte=merged
                    if settings.USE_TZ
                    else merged.replace(tzinfo=None),
                )
                .order_by("settled_at")
                .first()
            )
            if watch:
                samples["merge_to_live"].append(
                    (
                        merged,
                        category,
                        (
                            (
                                watch.settled_at.replace(tzinfo=UTC)
                                if watch.settled_at.tzinfo is None
                                else watch.settled_at
                            )
                            - merged
                        ).total_seconds()
                        / 60,
                    )
                )
    launches = (
        AgentLaunch.objects.select_related("worker")
        .filter(
            worker__status="completed",
            worker__started_at__isnull=False,
            worker__completed_at__isnull=False,
        )
        .order_by("-worker__completed_at")
    )
    observed_workers = set(
        AgentWorkspaceObservation.objects.filter(
            canonical_remote__in=[
                f"https://github.com/{repo}",
                f"ssh://github.com/{repo}",
            ],
            run_session__worker__isnull=False,
        ).values_list("run_session__worker_id", flat=True)
    )
    repo_count = kind_count = 0
    for launch in launches.iterator(chunk_size=200):
        request = launch.request or {}
        if not isinstance(request, dict):
            continue
        # Only unambiguous explicit repository identity qualifies.
        scope = request.get("scope") or {}
        repositories = scope.get("repositories") if isinstance(scope, dict) else None
        spec = request.get("spec") or {}
        workspace = spec.get("workspace") if isinstance(spec, dict) else None
        mapped = repositories.get(workspace) if isinstance(repositories, dict) else None
        worker = launch.worker
        observed = (
            request.get("repo") == repo
            or mapped == repo
            or worker.pk in observed_workers
        )
        if not observed:
            continue
        if worker.completed_at >= worker.started_at:
            category = (
                request.get("kind")
                if request.get("kind") in {"hotfix", "feature"}
                else None
            )
            if repo_count < WINDOW_SIZE or (
                category == kind and kind_count < WINDOW_SIZE
            ):
                samples["coding"].append(
                    (
                        worker.completed_at.replace(tzinfo=UTC)
                        if worker.completed_at.tzinfo is None
                        else worker.completed_at,
                        category,
                        (worker.completed_at - worker.started_at).total_seconds() / 60,
                    )
                )
            repo_count += 1
            kind_count += category == kind
            if repo_count >= WINDOW_SIZE and kind_count >= WINDOW_SIZE:
                break
    baseline = {
        "boundcorp/storytime": {"hotfix": 105, "feature": 180},
        "boundcorp/django-ergo": {"hotfix": 35, "feature": 45},
    }.get(repo.lower(), {"hotfix": 60, "feature": 120})[kind]
    priors = {
        "coding": baseline * 0.5,
        "pr_to_merge": baseline * 0.35,
        "merge_to_live": baseline * 0.15,
    }
    phases = {}
    tiers = []
    for phase, entries in samples.items():
        entries.sort(key=lambda x: x[0])
        kind_values = [v for _, k, v in entries if k == kind][-WINDOW_SIZE:]
        repo_values = [v for _, _, v in entries][-WINDOW_SIZE:]
        values = kind_values if len(kind_values) >= MIN_KIND_SAMPLES else repo_values
        tiers.append(
            "kind"
            if len(kind_values) >= MIN_KIND_SAMPLES
            else "repo"
            if values
            else "prior"
        )
        p50 = weighted_percentile(values, 0.5) if values else priors[phase]
        p80 = weighted_percentile(values, 0.8) if values else priors[phase] * 1.5
        phases[phase] = {
            "p50_minutes": p50,
            "p80_minutes": p80,
            "sample_count": len(values),
            "source": "empirical" if values else "assumed_prior",
        }
    source = (
        "fallback_prior"
        if all(x == "prior" for x in tiers)
        else "hybrid_empirical_plus_prior"
        if "prior" in tiers
        else "empirical_repo_kind"
        if all(x == "kind" for x in tiers)
        else "empirical_repo"
    )
    execution = (
        execution_only_minutes
        if execution_only_minutes is not None
        else phases["coding"]["p50_minutes"]
    )
    execution80 = (
        execution_only_minutes
        if execution_only_minutes is not None
        else phases["coding"]["p80_minutes"]
    )
    p50 = (
        execution
        + phases["pr_to_merge"]["p50_minutes"]
        + phases["merge_to_live"]["p50_minutes"]
        + downstream_minutes
    )
    p80 = (
        execution80
        + phases["pr_to_merge"]["p80_minutes"]
        + phases["merge_to_live"]["p80_minutes"]
        + downstream_minutes
    )
    open_prs = None
    if include_open_prs and session is not None:
        open_prs = list(
            ConversationAttachment.objects.filter(
                session=session,
                metadata__repo=repo,
                metadata__link="github_pr",
                metadata__state__in=["open", "draft"],
            ).values("url", "metadata")
        )
    return {
        "execution_only_eta": {
            "minutes": execution,
            "p50_minutes": execution,
            "p80_minutes": execution80,
            "range": f"{execution:.0f}-{execution80:.0f} minutes",
        },
        "all_in_eta": {
            "minutes": p50,
            "p50_minutes": p50,
            "p80_minutes": p80,
            "range": f"{p50:.0f}-{p80:.0f} minutes",
        },
        "p50_minutes": p50,
        "p80_minutes": p80,
        "sample_count": sum(x["sample_count"] for x in phases.values()),
        "window_size": WINDOW_SIZE,
        "calibration_source": source,
        "is_empirical": source != "fallback_prior",
        "phase_breakdown": phases,
        "open_prs": open_prs,
    }


def eta_toolkit(ctx):
    """Expose ETA calibration and session drift to every bot."""
    from django_ergo.bots import eta_drift
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import bot_tool

    @bot_tool(
        name="ergo_estimate_eta",
        description="Estimate execution and full delivery time with labeled empirical calibration and priors.",
        parameters={
            "repo": {"type": "string"},
            "kind": {"type": "string", "enum": ["hotfix", "feature"]},
            "execution_only_minutes": {"type": "number"},
            "downstream_minutes": {"type": "number"},
            "include_open_prs": {"type": "boolean"},
        },
        required=["repo"],
    )
    def estimate_eta(
        repo: str,
        kind: str = "feature",
        execution_only_minutes: float | None = None,
        downstream_minutes: float = 0,
        include_open_prs: bool = True,
    ) -> dict:
        try:
            result = estimate(
                repo,
                kind,
                execution_only_minutes,
                downstream_minutes,
                include_open_prs,
                session=ctx.session,
            )
            result["drift_ledger"] = (
                eta_drift.update(ctx.session.pk) if ctx.session else None
            )
            return result
        except ValueError as exc:
            return {"error": str(exc)}

    @bot_tool(
        name="ergo_eta_drift",
        description="Read or update the current session's ETA drift ledger. Revisions that exceed attribution thresholds require a reason code.",
        parameters={
            "current_eta_minutes": {"type": "number"},
            "reason_code": {"type": "string", "enum": sorted(eta_drift.REASONS)},
            "delta_minutes": {"type": "number"},
            "note": {"type": "string"},
        },
    )
    def drift(
        current_eta_minutes: float | None = None,
        reason_code: str = "",
        delta_minutes: float = 0,
        note: str = "",
    ) -> dict:
        if not ctx.session:
            return {"error": "A conversation session is required"}
        if not reason_code and (delta_minutes or note):
            return {
                "error": "A reason code is required to record a slip",
                "allowed_reason_codes": sorted(eta_drift.REASONS),
            }
        event = (
            {"reason_kind": reason_code, "delta_minutes": delta_minutes, "note": note}
            if reason_code
            else None
        )
        try:
            return {
                "drift_ledger": eta_drift.update(
                    ctx.session.pk,
                    current_eta_min=current_eta_minutes,
                    slip_event=event,
                )
            }
        except ValueError as exc:
            return {
                "error": str(exc),
                "allowed_reason_codes": sorted(eta_drift.REASONS),
            }

    return FunctionToolkit([estimate_eta.__bot_tool__, drift.__bot_tool__], ctx)
