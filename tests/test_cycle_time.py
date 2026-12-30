import pytest

from django_ergo.bots.cycle_time import weighted_percentile


def test_weighted_percentile_tracks_recent_observations():
    values = [10.0] * 20 + [20.0] * 4
    assert weighted_percentile(values, 0.5) == 10
    assert weighted_percentile(values, 0.8) == 20
    assert weighted_percentile(values + [20.0] * 10, 0.5) == 20
    assert weighted_percentile([], 0.5) is None


@pytest.mark.parametrize(
    ("values", "percentile"), [([-1], 0.5), ([float("nan")], 0.5), ([1], 2)]
)
def test_invalid_percentile_inputs(values, percentile):
    with pytest.raises(ValueError, match=r"samples|percentile"):
        weighted_percentile(values, percentile)


@pytest.mark.django_db
def test_estimate_uses_exact_sha_and_labeled_priors():
    from datetime import timedelta

    from django.contrib.auth import get_user_model
    from django.utils import timezone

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
def test_toolkit_invocation_and_open_pr_scope(monkeypatch):
    import json

    from django.contrib.auth import get_user_model

    from django_ergo.bots import cycle_time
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
    assert result["drift_ledger"] is None
    result = json.loads(kit.execute_tool("ergo_eta_drift", {"current_eta_minutes": 10}))
    assert result["drift_ledger"]["initial_eta_minutes"] == 10
    missing = json.loads(kit.execute_tool("ergo_eta_drift", {"delta_minutes": 1}))
    assert missing["error"]
    assert set(missing["allowed_reason_codes"]) == {
        "scope_change",
        "bug_hotfix",
        "uncalibrated_stage",
        "infra_wait",
        "slow_rate",
    }


@pytest.mark.django_db
def test_coding_samples_from_scoped_worker():
    from datetime import timedelta

    from django.contrib.auth import get_user_model
    from django.utils import timezone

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
            "scope": {"repositories": {"local": "owner/repo"}},
        },
    )
    result = estimate("owner/repo", pr_fetcher=lambda repo: [])
    assert result["phase_breakdown"]["coding"]["p50_minutes"] == 20
    assert result["phase_breakdown"]["coding"]["source"] == "empirical"
    assert result["calibration_source"] == "hybrid_empirical_plus_prior"


@pytest.mark.django_db
def test_local_captured_pr_calibrates_offline():
    from datetime import timedelta

    from django.contrib.auth import get_user_model
    from django.utils import timezone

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
    from datetime import timedelta

    from django.contrib.auth import get_user_model
    from django.utils import timezone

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
