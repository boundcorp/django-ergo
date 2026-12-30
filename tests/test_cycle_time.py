import json
import subprocess
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from django_ergo.bots import cycle_time
from django_ergo.bots.cycle_time import weighted_percentile
from django_ergo.conversation.pr_utils import classify_pr
from django_ergo.conversation.pr_utils import validate_repo_slug


def test_weighted_percentile_tracks_recent_observations():
    values = [10.0] * 20 + [20.0] * 4
    assert weighted_percentile(values, 0.5) == 10
    assert weighted_percentile(values, 0.8) == 20
    assert weighted_percentile(values + [20.0] * 10, 0.5) == 20
    assert weighted_percentile([], 0.5) is None


@pytest.mark.parametrize(
    ("values", "percentile", "half_life"),
    [
        ([-1], 0.5, 10),
        ([float("nan")], 0.5, 10),
        ([1], 2, 10),
        ([True], 0.5, 10),
        ([1], True, 10),
        ([1], 0.5, False),
    ],
)
def test_invalid_percentile_inputs(values, percentile, half_life):
    with pytest.raises(ValueError, match=r"samples|percentile|half_life"):
        weighted_percentile(values, percentile, half_life=half_life)


def test_classify_pr_handles_null_malformed_labels_and_underscore_names():
    assert classify_pr({"labels": None, "title": "feat: add cache"}) == "feature"
    assert (
        classify_pr({"labels": ["bug", None, 42, {"name": "ci"}], "title": "misc"})
        == "hotfix"
    )
    assert classify_pr({"labels": [], "title": "", "headRefName": "hotfix_auth"}) == (
        "hotfix"
    )
    assert classify_pr({"labels": [], "title": "bug_fix_123"}) == "hotfix"
    assert classify_pr({"labels": [], "title": "prefix fixtures"}) == "feature"


@pytest.mark.parametrize(
    "bad_repo",
    [
        "--flag/x",
        "owner/-flag",
        "owner/.",
        "owner/..",
        "../..",
        "owner/r\u00e9po",
        "onlyonepart",
        "",
        123,
        None,
        True,
    ],
)
def test_repo_slug_validation_rejects_invalid_inputs(bad_repo):
    with pytest.raises(ValueError, match="owner/name"):
        validate_repo_slug(bad_repo)
    with pytest.raises(ValueError, match="owner/name"):
        cycle_time.fetch_prs(bad_repo)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="owner/name"):
        cycle_time.estimate(bad_repo, pr_fetcher=lambda repo: [])  # type: ignore[arg-type]


def test_fetch_prs_no_error_caching_bounded_lru_and_copy_isolation(monkeypatch):
    cycle_time._CACHE.clear()
    seen_cmd: list[list[str]] = []

    def fail_once(cmd, **kwargs):
        seen_cmd.append(cmd)
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(subprocess, "run", fail_once)
    assert cycle_time.fetch_prs("owner/repo") == []
    assert "owner/repo" not in cycle_time._CACHE
    assert "--repo=owner/repo" in seen_cmd[-1]

    def timeout_once(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=15)

    monkeypatch.setattr(subprocess, "run", timeout_once)
    assert cycle_time.fetch_prs("owner/repo") == []
    assert "owner/repo" not in cycle_time._CACHE

    calls = 0

    def succeed(cmd, **kwargs):
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps([{"number": 7, "title": "feat: one", "labels": []}]),
        )

    monkeypatch.setattr(subprocess, "run", succeed)
    first = cycle_time.fetch_prs("Owner/Repo")
    assert len(first) == 1
    first[0]["title"] = "mutated"
    first.append({"number": 999})
    second = cycle_time.fetch_prs("owner/repo")
    assert calls == 1  # served from case-normalized cache
    assert len(second) == 1
    assert second[0]["title"] == "feat: one"

    # Bounded LRU eviction at PR_CACHE_MAX_ENTRIES.
    monkeypatch.setattr(cycle_time, "PR_CACHE_MAX_ENTRIES", 3)
    cycle_time._CACHE.clear()
    for i in range(5):
        cycle_time.fetch_prs(f"owner/repo-{i}")
    assert len(cycle_time._CACHE) == 3
    assert list(cycle_time._CACHE.keys()) == [
        "owner/repo-2",
        "owner/repo-3",
        "owner/repo-4",
    ]
    cycle_time._CACHE.clear()


@pytest.mark.django_db
def test_estimate_uses_exact_sha_and_labeled_priors():
    from django_ergo.bots.cycle_time import estimate
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import LiveWatch

    now = timezone.now()
    user = get_user_model().objects.create(username="cycle-estimate")
    session = ConversationSession.objects.create(user=user)
    sha = "a" * 40
    LiveWatch.objects.create(
        session=session,
        bot_name="test",
        revision=sha[:12],
        status="live",
        settled_at=now + timedelta(minutes=5),
        expires_at=now + timedelta(hours=1),
    )
    rows = [
        {
            "title": "fix: issue",
            "labels": [],
            "createdAt": (now - timedelta(minutes=30)).isoformat(),
            "mergedAt": now.isoformat(),
            "mergeCommit": {"oid": sha},
        }
    ]
    result = estimate(
        "boundcorp/django-ergo",
        "hotfix",
        execution_only_minutes=10,
        downstream_minutes=7,
        include_open_prs=False,
        pr_fetcher=lambda repo: rows,
    )
    assert result["calibration_source"] == "hybrid_empirical_plus_prior"
    assert result["phase_breakdown"]["merge_to_live"]["source"] == "assumed_prior"
    assert result["phase_breakdown"]["pr_to_merge"]["p50_minutes"] == 30
    assert result["execution_only_eta"]["minutes"] == 10
    assert result["p50_minutes"] == 10 + 30 + 35 * 0.15 + 7
    assert result["pr_cycles_count"] == 1
    assert result["open_prs"] is None

    LiveWatch.objects.create(
        session=session,
        bot_name="test",
        revision=sha,
        status="live",
        settled_at=now + timedelta(minutes=8),
        expires_at=now + timedelta(hours=1),
    )
    result = estimate("boundcorp/django-ergo", "hotfix", pr_fetcher=lambda repo: rows)
    assert result["phase_breakdown"]["merge_to_live"]["p50_minutes"] == 8
    prior = estimate("other/repo", pr_fetcher=lambda repo: [])
    assert prior["calibration_source"] == "fallback_prior"
    assert prior["is_empirical"] is False
    assert all(
        phase["source"] == "assumed_prior"
        for phase in prior["phase_breakdown"].values()
    )


@pytest.mark.django_db
def test_two_part_eta_p50_p80_bounds_and_open_prs_factoring():
    from django_ergo.bots.cycle_time import estimate
    from django_ergo.conversation.models import ConversationAttachment
    from django_ergo.conversation.models import ConversationSession

    # Separate p50/p80 execution and downstream bounds with 0 explicit open PRs.
    zero_prs = estimate(
        "boundcorp/django-ergo",
        "hotfix",
        execution_only_p50_min=10,
        execution_only_p80_min=25,
        downstream_p50_min=5,
        downstream_p80_min=15,
        open_prs=[],
        pr_fetcher=lambda repo: [],
    )
    assert zero_prs["execution_only_eta"]["p50_minutes"] == 10
    assert zero_prs["execution_only_eta"]["p80_minutes"] == 25
    assert zero_prs["downstream_eta"]["p50_minutes"] == 5
    assert zero_prs["downstream_eta"]["p80_minutes"] == 15
    assert zero_prs["pr_cycles_count"] == 0
    assert zero_prs["pr_cycle_breakdown"] == []
    assert zero_prs["all_in_eta"]["p50_minutes"] == 15
    assert zero_prs["all_in_eta"]["p80_minutes"] == 40

    # Validation: p80 < p50 rejected.
    with pytest.raises(ValueError, match="execution_only_p80_min"):
        estimate(
            "boundcorp/django-ergo",
            execution_only_p50_min=20,
            execution_only_p80_min=10,
            pr_fetcher=lambda repo: [],
        )
    with pytest.raises(ValueError, match="downstream_p80_min"):
        estimate(
            "boundcorp/django-ergo",
            downstream_p50_min=20,
            downstream_p80_min=10,
            pr_fetcher=lambda repo: [],
        )

    # Explicit 2 open PRs (hotfix + feature) both factored into all_in_eta.
    two_prs = estimate(
        "boundcorp/django-ergo",
        "hotfix",
        execution_only_p50_min=10,
        execution_only_p80_min=20,
        open_prs=[
            {"repo": "boundcorp/django-ergo", "kind": "hotfix", "number": 10},
            {"repo": "boundcorp/django-ergo", "kind": "feature", "number": 11},
        ],
        pr_fetcher=lambda repo: [],
    )
    assert two_prs["pr_cycles_count"] == 2
    assert len(two_prs["pr_cycle_breakdown"]) == 2
    # Hotfix prior PR+live = 35 * (0.35 + 0.15) = 17.5; Feature = 45 * 0.5 = 22.5
    assert two_prs["all_in_eta"]["p50_minutes"] == pytest.approx(10 + 17.5 + 22.5)
    assert two_prs["all_in_eta"]["p80_minutes"] == pytest.approx(
        20 + 17.5 * 1.5 + 22.5 * 1.5
    )

    # Session discovery includes state="", matches repo case-insensitively,
    # deduplicates PR numbers before slicing, and factors all discovered PRs.
    user = get_user_model().objects.create(username="eta-open-prs")
    session = ConversationSession.objects.create(user=user)
    ConversationAttachment.objects.create(
        session=session,
        source="bot",
        kind="document",
        url="https://github.com/Boundcorp/Django-Ergo/pull/101",
        metadata={
            "link": "github_pr",
            "repo": "Boundcorp/Django-Ergo",
            "number": 101,
            "state": "",
            "title": "",
        },
    )
    ConversationAttachment.objects.create(
        session=session,
        source="bot",
        kind="document",
        url="https://github.com/boundcorp/django-ergo/pull/101?dup=1",
        metadata={
            "link": "github_pr",
            "repo": "boundcorp/django-ergo",
            "number": 101,
            "state": "open",
            "title": "",
        },
    )
    ConversationAttachment.objects.create(
        session=session,
        source="bot",
        kind="document",
        url="https://github.com/boundcorp/django-ergo/pull/102",
        metadata={
            "link": "github_pr",
            "repo": "boundcorp/django-ergo",
            "number": 102,
            "state": "draft",
            "title": "fix: urgent bug",
        },
    )
    discovered = estimate(
        "boundcorp/django-ergo",
        "feature",
        execution_only_minutes=10,
        session=session,
        pr_fetcher=lambda repo: [],
    )
    assert discovered["pr_cycles_count"] == 2
    assert len(discovered["open_prs"]) == 2
    # PR #101 (no title/kind -> falls back to feature: 22.5), PR #102 (fix title -> hotfix: 17.5).
    assert discovered["all_in_eta"]["p50_minutes"] == pytest.approx(10 + 22.5 + 17.5)


@pytest.mark.django_db
def test_batched_live_watch_single_query_and_case_insensitive_sha():
    from django_ergo.bots.cycle_time import estimate
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import LiveWatch

    now = timezone.now()
    user = get_user_model().objects.create(username="eta-batch-lw")
    session = ConversationSession.objects.create(user=user)
    rows = []
    for i in range(10):
        sha_lower = f"{i:040x}"
        LiveWatch.objects.create(
            session=session,
            bot_name="test",
            revision=sha_lower,
            status="live",
            settled_at=now + timedelta(minutes=5 + i),
            expires_at=now + timedelta(hours=1),
        )
        rows.append(
            {
                "number": i + 1,
                "title": f"feat: pr {i}",
                "labels": [],
                "createdAt": (now - timedelta(minutes=20)).isoformat(),
                "mergedAt": now.isoformat(),
                "mergeCommit": {"oid": sha_lower.upper()},
            }
        )

    with CaptureQueriesContext(connection) as ctx:
        result = estimate(
            "owner/repo",
            "feature",
            include_open_prs=False,
            pr_fetcher=lambda repo: rows,
        )
    live_watch_queries = [q["sql"] for q in ctx if "livewatch" in q["sql"].lower()]
    assert len(live_watch_queries) == 1
    assert result["phase_breakdown"]["merge_to_live"]["sample_count"] == 10
    assert result["phase_breakdown"]["merge_to_live"]["source"] == "empirical"


@pytest.mark.django_db
def test_toolkit_invocation_error_handling_and_open_pr_scope(monkeypatch):
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.models import ConversationAttachment
    from django_ergo.conversation.models import ConversationSession

    user = get_user_model().objects.create(username="eta-tool")
    session = ConversationSession.objects.create(user=user)
    other = ConversationSession.objects.create(user=user)
    for item in (session, other):
        ConversationAttachment.objects.create(
            session=item,
            source="bot",
            kind="document",
            url=f"https://example.com/{item.pk}",
            metadata={"repo": "owner/repo", "link": "github_pr", "state": "open"},
        )
    monkeypatch.setattr(cycle_time, "fetch_prs", lambda repo: [])
    kit = cycle_time.eta_toolkit(ToolContext(session=session))
    assert set(kit.tools) == {"ergo_estimate_eta", "ergo_eta_drift"}
    result = json.loads(kit.execute_tool("ergo_estimate_eta", {"repo": "owner/repo"}))
    assert len(result["open_prs"]) == 1
    assert result["pr_cycles_count"] == 1
    assert result["drift_ledger"] is None

    # Bad arguments return structured error dicts instead of raising TypeError/ValueError.
    bad_repo = json.loads(kit.execute_tool("ergo_estimate_eta", {"repo": "--flag/x"}))
    assert "error" in bad_repo
    bad_bool = json.loads(
        kit.execute_tool(
            "ergo_estimate_eta",
            {"repo": "owner/repo", "execution_only_minutes": True},
        )
    )
    assert "error" in bad_bool

    # Set baseline, update with delta_minutes=None + reason_code, complete via tool.
    result = json.loads(
        kit.execute_tool(
            "ergo_eta_drift", {"current_eta_minutes": 10, "task_key": "t1"}
        )
    )
    assert result["drift_ledger"]["initial_eta_minutes"] == 10
    assert result["drift_ledger"]["task_key"] == "t1"

    none_delta = json.loads(
        kit.execute_tool(
            "ergo_eta_drift",
            {
                "reason_code": "infra_wait",
                "delta_minutes": None,
                "note": "runner",
                "task_key": "t1",
            },
        )
    )
    assert "error" not in none_delta
    assert (
        none_delta["drift_ledger"]["slip_attribution"]["infra_wait"][0]["delta_minutes"]
        == 0.0
    )

    completed = json.loads(
        kit.execute_tool("ergo_eta_drift", {"task_key": "t1", "complete": True})
    )
    assert completed["drift_ledger"]["status"] == "completed"

    # Estimate reads the requested task_key ledger.
    with_ledger = json.loads(
        kit.execute_tool("ergo_estimate_eta", {"repo": "owner/repo", "task_key": "t1"})
    )
    assert with_ledger["drift_ledger"]["task_key"] == "t1"
    assert with_ledger["drift_ledger"]["status"] == "completed"

    missing = json.loads(kit.execute_tool("ergo_eta_drift", {"delta_minutes": 1}))
    assert missing["error"]
    assert set(missing["allowed_reason_codes"]) == {
        "scope_change",
        "bug_hotfix",
        "uncalibrated_stage",
        "infra_wait",
        "slow_rate",
    }

    bad_drift_bool = json.loads(
        kit.execute_tool("ergo_eta_drift", {"current_eta_minutes": True})
    )
    assert "error" in bad_drift_bool


@pytest.mark.django_db
def test_coding_samples_from_scoped_worker_and_recency_bounds():
    from django_ergo.bots.cycle_time import estimate
    from django_ergo.conversation.models import AgentLaunch
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import Worker

    user = get_user_model().objects.create(username="eta-worker")
    session = ConversationSession.objects.create(user=user)
    now = timezone.now()
    worker = Worker.objects.create(
        session=session,
        bot_name="bot",
        title="coding",
        function="orca:watch",
        status="completed",
        started_at=now - timedelta(minutes=20),
        completed_at=now,
    )
    AgentLaunch.objects.create(
        session=session,
        bot_name="bot",
        key="launch",
        spec_hash="x",
        worker=worker,
        request={
            "spec": {"workspace": "local"},
            "scope": {"repositories": {"local": "Owner/Repo"}},
        },
    )
    # Older than LOOKBACK_DAYS (90d) should be ignored.
    stale_worker = Worker.objects.create(
        session=session,
        bot_name="bot",
        title="ancient",
        function="orca:watch",
        status="completed",
        started_at=now - timedelta(days=120, minutes=90),
        completed_at=now - timedelta(days=120),
    )
    AgentLaunch.objects.create(
        session=session,
        bot_name="bot",
        key="launch-old",
        spec_hash="x",
        worker=stale_worker,
        request={"repo": "owner/repo"},
    )
    result = estimate("owner/repo", pr_fetcher=lambda repo: [])
    assert result["phase_breakdown"]["coding"]["p50_minutes"] == 20
    assert result["phase_breakdown"]["coding"]["sample_count"] == 1
    assert result["phase_breakdown"]["coding"]["source"] == "empirical"
    assert result["calibration_source"] == "hybrid_empirical_plus_prior"


@pytest.mark.django_db
def test_local_captured_pr_calibrates_offline():
    from django_ergo.bots.cycle_time import estimate
    from django_ergo.conversation.models import ConversationAttachment
    from django_ergo.conversation.models import ConversationSession

    user = get_user_model().objects.create(username="eta-local-pr")
    session = ConversationSession.objects.create(user=user)
    now = timezone.now()
    ConversationAttachment.objects.create(
        session=session,
        source="bot",
        kind="document",
        url="https://example.com/pr/1",
        metadata={
            "link": "github_pr",
            "repo": "owner/repo",
            "number": 1,
            "state": "merged",
            "kind": "hotfix",
            "created_at": (now - timedelta(minutes=25)).isoformat(),
            "merged_at": now.isoformat(),
        },
    )
    result = estimate("owner/repo", "hotfix", pr_fetcher=lambda repo: [])
    assert result["phase_breakdown"]["pr_to_merge"]["p50_minutes"] == 25
    assert result["phase_breakdown"]["pr_to_merge"]["source"] == "empirical"


@pytest.mark.django_db
def test_worker_history_is_filtered_before_window():
    from django_ergo.bots.cycle_time import estimate
    from django_ergo.conversation.models import AgentLaunch
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import Worker

    user = get_user_model().objects.create(username="eta-worker-window")
    session = ConversationSession.objects.create(user=user)
    now = timezone.now()
    workers = Worker.objects.bulk_create(
        [
            Worker(
                session=session,
                bot_name="bot",
                title="coding",
                function="orca:watch",
                status="completed",
                started_at=now - timedelta(minutes=20),
                completed_at=now - timedelta(minutes=1),
            )
            for _ in range(301)
        ]
        + [
            Worker(
                session=session,
                bot_name="bot",
                title="older",
                function="orca:watch",
                status="completed",
                started_at=now - timedelta(minutes=80),
                completed_at=now - timedelta(minutes=40),
            )
        ]
    )
    AgentLaunch.objects.bulk_create(
        [
            AgentLaunch(
                session=session,
                bot_name="bot",
                key=f"launch-{i}",
                spec_hash="x",
                worker=worker,
                request={"repo": "owner/target" if i == 301 else "other/repo"},
            )
            for i, worker in enumerate(workers)
        ]
    )
    result = estimate("owner/target", pr_fetcher=lambda repo: [])
    assert result["phase_breakdown"]["coding"]["p50_minutes"] == 40
    assert result["phase_breakdown"]["coding"]["sample_count"] == 1


def test_eta_skill_instructions_explain_two_part_eta_and_anti_zeno():
    assert "execution_only_eta" in cycle_time.ETA_INSTRUCTIONS
    assert "all_in_eta" in cycle_time.ETA_INSTRUCTIONS
    assert "ergo_eta_drift" in cycle_time.ETA_INSTRUCTIONS
    assert "complete=true" in cycle_time.ETA_INSTRUCTIONS


@pytest.mark.django_db
def test_workspace_observation_prioritized_and_avoids_prefix_collision():
    from django_ergo.bots.cycle_time import estimate
    from django_ergo.conversation.models import AgentLaunch
    from django_ergo.conversation.models import AgentRunSession
    from django_ergo.conversation.models import AgentSession
    from django_ergo.conversation.models import AgentWorkspaceObservation
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import Worker

    user = get_user_model().objects.create(username="eta-obs")
    session = ConversationSession.objects.create(user=user)
    now = timezone.now()
    agent_session = AgentSession.objects.create(
        owner=user,
        cli="codex",
        host_namespace="local",
        native_session_id="obs-1",
    )

    matching_worker = Worker.objects.create(
        session=session,
        bot_name="bot",
        title="match",
        function="orca:watch",
        status="completed",
        started_at=now - timedelta(minutes=35),
        completed_at=now,
    )
    matching_run = AgentRunSession.objects.create(
        worker=matching_worker,
        session=agent_session,
        launch_key="k1",
        segment_key="s1",
    )
    AgentWorkspaceObservation.objects.create(
        session=agent_session,
        run_session=matching_run,
        source_event_key="ev-1",
        observed_cwd="/tmp/repo",
        evidence_kind="git",
        canonical_remote="git@github.com:Owner/Target.git",
        project_key="target",
    )
    AgentLaunch.objects.create(
        session=session,
        bot_name="bot",
        key="obs-match",
        spec_hash="x",
        worker=matching_worker,
        request={},
    )

    # Prefix-colliding repo owner/target-extra must NOT match owner/target.
    other_worker = Worker.objects.create(
        session=session,
        bot_name="bot",
        title="other",
        function="orca:watch",
        status="completed",
        started_at=now - timedelta(minutes=99),
        completed_at=now,
    )
    other_run = AgentRunSession.objects.create(
        worker=other_worker,
        session=agent_session,
        launch_key="k2",
        segment_key="s2",
    )
    AgentWorkspaceObservation.objects.create(
        session=agent_session,
        run_session=other_run,
        source_event_key="ev-2",
        observed_cwd="/tmp/repo-extra",
        evidence_kind="git",
        canonical_remote="https://github.com/owner/target-extra",
        project_key="target-extra",
    )
    AgentLaunch.objects.create(
        session=session,
        bot_name="bot",
        key="obs-other",
        spec_hash="x",
        worker=other_worker,
        request={},
    )

    result = estimate("owner/target", pr_fetcher=lambda repo: [])
    assert result["phase_breakdown"]["coding"]["sample_count"] == 1
    assert result["phase_breakdown"]["coding"]["p50_minutes"] == 35


@pytest.mark.parametrize("labels", [42, True, {"name": "hotfix"}])
def test_classify_pr_ignores_non_sequence_labels(labels):
    assert classify_pr({"labels": labels, "title": "feature"}) == "feature"


@pytest.mark.parametrize(
    ("main_history", "execution", "prs", "source", "empirical", "count"),
    [
        (True, 10, [{"repo": "other/unseen"}], "fallback_prior", False, 0),
        (
            True,
            None,
            [{"repo": "other/unseen"}],
            "hybrid_empirical_plus_prior",
            True,
            3,
        ),
        (False, 10, [{"repo": "other/empirical"}], "empirical_repo_kind", True, 6),
        (
            False,
            None,
            [{"repo": "other/empirical"}],
            "hybrid_empirical_plus_prior",
            True,
            6,
        ),
        (
            False,
            10,
            [{"repo": "other/empirical"}, {"repo": "OTHER/EMPIRICAL"}],
            "empirical_repo_kind",
            True,
            6,
        ),
        (False, 10, [], "caller_supplied", False, 0),
    ],
)
def test_aggregate_provenance_uses_only_active_components(  # noqa: PLR0913
    monkeypatch, main_history, execution, prs, source, empirical, count
):
    samples = [(timezone.now(), "feature", 10.0)] * 3
    monkeypatch.setattr(
        cycle_time,
        "_collect_coding_samples",
        lambda repo: samples if main_history else [],
    )
    monkeypatch.setattr(
        cycle_time,
        "_collect_pr_samples",
        lambda repo, **kwargs: (samples, samples)
        if repo.lower() == "other/empirical"
        or (repo.lower() == "main/repo" and main_history)
        else ([], []),
    )
    result = cycle_time.estimate(
        "main/repo", execution_only_minutes=execution, open_prs=prs
    )
    assert (
        result["calibration_source"],
        result["is_empirical"],
        result["sample_count"],
    ) == (source, empirical, count)
    assert result["execution_only_eta"]["source"] == (
        "caller_supplied"
        if execution is not None
        else ("empirical" if main_history else "assumed_prior")
    )
    assert result["downstream_eta"]["source"] == "none"


def test_aggregate_provenance_deduplicates_kind_and_repo_windows(monkeypatch):
    now = timezone.now()
    samples = [(now, "feature", 10.0)] * 3 + [(now, "hotfix", 20.0)] * 3
    monkeypatch.setattr(cycle_time, "_collect_coding_samples", lambda repo: [])
    monkeypatch.setattr(
        cycle_time, "_collect_pr_samples", lambda repo, **kwargs: (samples, samples)
    )
    prs = [
        {"repo": "a/b", "kind": "feature"},
        {"repo": "a/b", "kind": "hotfix"},
        {"repo": "A/B", "kind": "feature"},
    ]
    result = cycle_time.estimate(
        "main/repo", execution_only_minutes=10, open_prs=prs, downstream_p50_min=0
    )
    assert result["sample_count"] == 12
    assert result["calibration_source"] == "empirical_repo_kind"
    assert result["downstream_eta"]["source"] == "caller_supplied"
    # With fewer hotfix samples, its repo-wide window subsumes feature history.
    samples.pop()
    result = cycle_time.estimate("main/repo", execution_only_minutes=10, open_prs=prs)
    assert result["sample_count"] == 10
    assert result["calibration_source"] == "empirical_repo"
