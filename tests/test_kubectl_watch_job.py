"""Unit and safety tests for KubectlPlugin's bounded read-only ergo_watch_k8s_job watcher."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model

from django_ergo.bots import wakes
from django_ergo.bots.tools import ToolContext
from django_ergo.bots.workers import Again
from django_ergo.conversation.models import Worker
from django_ergo.conversation.models import WorkerStatus
from django_ergo.plugins.kubectl import MAX_ACTIVE_JOB_WATCHES
from django_ergo.plugins.kubectl import MAX_WATCH_CONSECUTIVE_ERRORS
from django_ergo.plugins.kubectl import MAX_WATCH_NOT_FOUND_POLLS
from tests.test_bots import make_bot

User = get_user_model()


def _make_kubectl_bot(tmp_path):
    yaml_text = """
        name: kube
        chats: {main: {skills: [kubectl]}}
        plugins:
          - name: kubectl
            executable: kubectl-test
            clusters:
              configured:
                kubeconfig: /mounted/kubeconfig
                namespace: default
    """
    bot, engine = make_bot(tmp_path, yaml_text=yaml_text, name="kube")
    return bot, engine, bot.plugin("kubectl")


class FakeWorkerContext:
    def __init__(self, *, stopping: bool = False, state: dict | None = None):
        self.stopping = stopping
        self.state = {} if state is None else dict(state)
        self.progress_lines: list[str] = []

    def progress(self, text: str) -> None:
        self.progress_lines.append(text)

    def again(self, seconds: float = 30.0, progress: str = "") -> Again:
        if progress:
            self.progress(progress)
        return Again(seconds=seconds, progress=progress)


def _job_json(
    *,
    active: int = 0,
    succeeded: int = 0,
    failed: int = 0,
    conditions: list[dict] | None = None,
    extra_spec: dict | None = None,
) -> str:
    payload = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": "render-ep01"},
        "spec": extra_spec or {},
        "status": {
            "active": active,
            "succeeded": succeeded,
            "failed": failed,
            "startTime": "2026-12-25T10:00:00Z",
            **({"conditions": conditions} if conditions is not None else {}),
        },
    }
    return json.dumps(payload)


@pytest.mark.django_db
def test_ergo_watch_k8s_job_tool_registration_and_wake_guidance(tmp_path):
    bot, _, plugin = _make_kubectl_bot(tmp_path)
    user = User.objects.create(username="k8s-ops")
    session = bot.sessions().create(
        user=user, bot_name=bot.name, metadata={"bot_role": "main"}
    )
    ctx = ToolContext(bot=bot, session=session, user=user)
    tools = {t.name: t for t in plugin.toolkits(ctx)[0].tools.values()}

    assert "ergo_watch_k8s_job" in tools
    assert tools["ergo_watch_k8s_job"].requires_approval is False
    assert "watch_job" in plugin.worker_functions()
    assert "ergo_watch_k8s_job" in wakes.LATER_DESCRIPTION
    assert wakes.MAX_CHAIN == 8


@pytest.mark.django_db
def test_ergo_watch_k8s_job_rejects_invalid_inputs_and_enforces_dedup_and_cap(
    tmp_path, monkeypatch
):
    bot, _, plugin = _make_kubectl_bot(tmp_path)
    user = User.objects.create(username="k8s-guard")
    session = bot.sessions().create(
        user=user, bot_name=bot.name, metadata={"bot_role": "main"}
    )
    started = []

    def fake_start(self, function: str, *, title: str, **kwargs):
        w = Worker.objects.create(
            session=self.session,
            bot_name=self.bot.name,
            title=title,
            function=function,
            args=kwargs,
            status=WorkerStatus.RUNNING,
        )
        started.append(w)
        return w

    monkeypatch.setattr("django_ergo.bots.workers.WorkerStarter.start", fake_start)
    ctx = ToolContext(bot=bot, session=session, user=user)

    with pytest.raises(ValueError, match="not configured"):
        plugin.start_watch_job(ctx, cluster="unknown", job="render-1")
    for bad_job in (
        "",
        "--kubeconfig=/etc/shadow",
        "job/foo,secret/bar",
        "Render_Upper",
        "a b",
    ):
        with pytest.raises(ValueError, match="valid Kubernetes Job name"):
            plugin.start_watch_job(ctx, cluster="configured", job=bad_job)
    with pytest.raises(ValueError, match="valid Kubernetes namespace"):
        plugin.start_watch_job(
            ctx, cluster="configured", job="render-1", namespace="-bad"
        )
    for bad_poll in (0, 5, 601, True):
        with pytest.raises(ValueError, match="poll_seconds"):
            plugin.start_watch_job(
                ctx, cluster="configured", job="render-1", poll_seconds=bad_poll
            )
    for bad_timeout in (0, 361, -1, False):
        with pytest.raises(ValueError, match="timeout_minutes"):
            plugin.start_watch_job(
                ctx,
                cluster="configured",
                job="render-1",
                timeout_minutes=bad_timeout,
            )
    for bad_tail in (-1, 500, True):
        with pytest.raises(ValueError, match="tail_log_lines"):
            plugin.start_watch_job(
                ctx, cluster="configured", job="render-1", tail_log_lines=bad_tail
            )

    first = plugin.start_watch_job(ctx, cluster="configured", job="render-0")
    assert first["cluster"] == "configured"
    assert first["namespace"] == "default"
    assert first["job"] == "render-0"
    assert len(started) == 1

    # Duplicate active watch on the same (cluster, namespace, job) returns the existing worker.
    dup = plugin.start_watch_job(ctx, cluster="configured", job="render-0")
    assert dup["already_watching"] is True
    assert dup["worker_id"] == first["worker_id"]
    assert len(started) == 1

    # Up to MAX_ACTIVE_JOB_WATCHES concurrent watches allowed; the next raises ValueError.
    for idx in range(1, MAX_ACTIVE_JOB_WATCHES):
        plugin.start_watch_job(ctx, cluster="configured", job=f"render-{idx}")
    assert len(started) == MAX_ACTIVE_JOB_WATCHES
    with pytest.raises(ValueError, match="concurrent Kubernetes job watches"):
        plugin.start_watch_job(ctx, cluster="configured", job="render-overflow")


@pytest.mark.django_db
def test_watch_job_polls_then_completes_with_redacted_logs_and_credential_safe_spec(
    tmp_path, monkeypatch
):
    _, _, plugin = _make_kubectl_bot(tmp_path)
    calls = []
    # Include a credential-shaped string in Job spec.args to verify JSON parsing never breaks.
    spec_with_env_str = {
        "template": {"spec": {"containers": [{"args": ["API_TOKEN=supersecret123"]}]}}
    }
    responses = [
        subprocess.CompletedProcess(
            [], 0, stdout=_job_json(active=1, extra_spec=spec_with_env_str), stderr=""
        ),
        subprocess.CompletedProcess(
            [],
            0,
            stdout=_job_json(
                succeeded=1,
                conditions=[
                    {"type": "Complete", "status": "True", "reason": "Completed"}
                ],
                extra_spec=spec_with_env_str,
            ),
            stderr="",
        ),
        subprocess.CompletedProcess(
            [],
            0,
            stdout="Rendered 120 frames\nDB_PASSWORD=hunter2\nDone!",
            stderr="",
        ),
    ]

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return responses.pop(0)

    monkeypatch.setattr("django_ergo.plugins.kubectl.subprocess.run", fake_run)
    wctx = FakeWorkerContext()

    step1 = plugin.watch_job(
        wctx,
        cluster="configured",
        job="render-ep01",
        namespace="storytime",
        poll_seconds=30,
        timeout_minutes=120,
        tail_log_lines=20,
    )
    assert isinstance(step1, Again)
    assert step1.seconds == 30
    assert "active=1" in step1.progress
    assert calls[0] == [
        "kubectl-test",
        "get",
        "job",
        "render-ep01",
        "-o",
        "json",
        "-n",
        "storytime",
        "--kubeconfig",
        "/mounted/kubeconfig",
    ]

    step2 = plugin.watch_job(
        wctx,
        cluster="configured",
        job="render-ep01",
        namespace="storytime",
        poll_seconds=30,
        timeout_minutes=120,
        tail_log_lines=20,
    )
    assert step2["status"] == "succeeded"
    assert step2["succeeded"] == 1
    assert step2["polls"] == 2
    assert "Rendered 120 frames" in step2["logs_tail"]
    assert "hunter2" not in step2["logs_tail"]
    assert "DB_PASSWORD=[REDACTED]" in step2["logs_tail"]
    assert "supersecret123" not in json.dumps(step2)


@pytest.mark.django_db
def test_watch_job_reports_failed_job_and_redacts_condition_message(
    tmp_path, monkeypatch
):
    _, _, plugin = _make_kubectl_bot(tmp_path)
    responses = [
        subprocess.CompletedProcess(
            [],
            0,
            stdout=_job_json(
                failed=3,
                conditions=[
                    {
                        "type": "Failed",
                        "status": "True",
                        "reason": "BackoffLimitExceeded",
                        "message": "Pod failed with OPENAI_API_KEY=sk-secret999",
                    }
                ],
            ),
            stderr="",
        ),
        subprocess.CompletedProcess([], 0, stdout="OOMKilled", stderr=""),
    ]
    monkeypatch.setattr(
        "django_ergo.plugins.kubectl.subprocess.run",
        lambda argv, **kw: responses.pop(0),
    )
    wctx = FakeWorkerContext()
    result = plugin.watch_job(
        wctx, cluster="configured", job="render-fail", tail_log_lines=10
    )
    assert result["status"] == "failed"
    assert result["condition_reason"] == "BackoffLimitExceeded"
    assert "sk-secret999" not in result["condition_message"]
    assert "OPENAI_API_KEY=[REDACTED]" in result["condition_message"]
    assert result["logs_tail"] == "OOMKilled"


@pytest.mark.django_db
def test_watch_job_enforces_deadline_max_polls_not_found_and_error_caps(
    tmp_path, monkeypatch
):
    _, _, plugin = _make_kubectl_bot(tmp_path)

    # 1. Hard deadline cap guarantees termination even if job stays active forever.
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr("django_ergo.plugins.kubectl.time.time", lambda: clock.now)
    monkeypatch.setattr(
        "django_ergo.plugins.kubectl.subprocess.run",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv, 0, stdout=_job_json(active=1), stderr=""
        ),
    )
    wctx = FakeWorkerContext()
    first = plugin.watch_job(
        wctx,
        cluster="configured",
        job="render-slow",
        poll_seconds=30,
        timeout_minutes=2,
        tail_log_lines=0,
    )
    assert isinstance(first, Again)
    clock.now += 125.0  # past 2-minute deadline
    timed_out = plugin.watch_job(
        wctx,
        cluster="configured",
        job="render-slow",
        poll_seconds=30,
        timeout_minutes=2,
        tail_log_lines=0,
    )
    assert timed_out["status"] == "timed_out"
    assert timed_out["polls"] == 2

    # 2. Hard max_polls cap terminates even if wall clock never advances.
    wctx_polls = FakeWorkerContext()
    out = None
    for _ in range(10):
        out = plugin.watch_job(
            wctx_polls,
            cluster="configured",
            job="render-stuck-clock",
            poll_seconds=30,
            timeout_minutes=1,
            tail_log_lines=0,
        )
        if not isinstance(out, Again):
            break
    assert isinstance(out, dict) and out["status"] == "timed_out"

    # 3. NotFound fails fast after MAX_WATCH_NOT_FOUND_POLLS.
    monkeypatch.setattr(
        "django_ergo.plugins.kubectl.subprocess.run",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv,
            1,
            stdout="",
            stderr='Error from server (NotFound): jobs.batch "typo-job" not found',
        ),
    )
    wctx_nf = FakeWorkerContext()
    nf_out = None
    for _ in range(MAX_WATCH_NOT_FOUND_POLLS):
        nf_out = plugin.watch_job(
            wctx_nf,
            cluster="configured",
            job="typo-job",
            poll_seconds=15,
            timeout_minutes=60,
        )
    assert isinstance(nf_out, dict) and nf_out["status"] == "not_found"
    assert nf_out["polls"] == MAX_WATCH_NOT_FOUND_POLLS

    # 4. Persistent kubectl errors stop after MAX_WATCH_CONSECUTIVE_ERRORS.
    monkeypatch.setattr(
        "django_ergo.plugins.kubectl.subprocess.run",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv,
            1,
            stdout="",
            stderr="Unable to connect to the server: dial tcp timeout",
        ),
    )
    wctx_err = FakeWorkerContext()
    err_out = None
    for _ in range(MAX_WATCH_CONSECUTIVE_ERRORS):
        err_out = plugin.watch_job(
            wctx_err,
            cluster="configured",
            job="render-err",
            poll_seconds=15,
            timeout_minutes=60,
        )
    assert isinstance(err_out, dict) and err_out["status"] == "error"
    assert err_out["polls"] == MAX_WATCH_CONSECUTIVE_ERRORS

    # 5. Stopping flag cancels immediately with zero kubectl calls.
    called = []
    monkeypatch.setattr(
        "django_ergo.plugins.kubectl.subprocess.run",
        lambda argv, **kw: called.append(argv),
    )
    cancelled = plugin.watch_job(
        FakeWorkerContext(stopping=True), cluster="configured", job="render-cancel"
    )
    assert cancelled["status"] == "cancelled"
    assert called == []
