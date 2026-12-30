"""Tests for WorkerLivenessClassifierDecision and smart pre-wake gating."""

from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.test import override_settings
from django.utils import timezone

from django_ergo.bots import wakes
from django_ergo.conversation.models import SessionMessage
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import Worker
from django_ergo.conversation.models import WorkerStatus
from django_ergo.decisions import WORKER_LIVENESS_STATES
from django_ergo.decisions import ChoiceAnswer
from django_ergo.decisions import DecisionCall
from django_ergo.decisions import DecisionErrorCode
from django_ergo.decisions import FakeDecisionClient
from django_ergo.decisions import GeminiDecision2Client
from django_ergo.decisions import WorkerLivenessClassifierDecision
from django_ergo.decisions import bound_terminal_lines
from django_ergo.plugins.orca import register_wake_liveness_gate
from tests.test_bots import SENT
from tests.test_bots import make_bot
from tests.test_bots import thread_messages  # noqa: F401 — test fixture

User = get_user_model()

pytestmark = pytest.mark.usefixtures("thread_messages")

ORCA_BOT_YAML = """
name: coord
chats:
  main:
    skills: [orca]
plugins:
  - name: orca
    environment: devbox
    executable: orca-test
"""


def _choice_answer(
    state: str,
    *,
    confidence: float | None = 0.92,
    probs: dict[str, float] | None = None,
) -> ChoiceAnswer:
    if probs is None:
        base = confidence if confidence is not None else 0.9
        rest = max(0.0, (1.0 - base) / (len(WORKER_LIVENESS_STATES) - 1))
        probs = {s: (base if s == state else rest) for s in WORKER_LIVENESS_STATES}
    return ChoiceAnswer(choice=state, probabilities=probs, confidence=confidence)


def _setup_orca_chat(tmp_path, username="coord-user"):
    register_wake_liveness_gate()
    bot, engine = make_bot(tmp_path, yaml_text=ORCA_BOT_YAML, name="coord")
    user = User.objects.create(username=username)
    session = bot.sessions().create(
        user=user, bot_name=bot.name, metadata={"bot_role": "main"}
    )
    plugin = bot.plugin("orca")
    return bot, engine, session, plugin


def _create_orca_worker(
    session,
    *,
    dispatch="ctx_1",
    terminal="term_1",
    title="Implement feature",
    status=WorkerStatus.RUNNING,
):
    return Worker.objects.create(
        session=session,
        bot_name="coord",
        title=title,
        function="agent:orca",
        status=status,
        args={
            "handle": {"dispatch": dispatch, "agent": "claude", "terminal": terminal}
        },
        state={"agent": "claude"},
        started_at=timezone.now(),
    )


def _stub_orca_cli(plugin, screens_by_dispatch: dict[str, dict]):
    """Stub ``worker_show_full`` and ``cli_json`` on an OrcaPlugin instance."""

    def worker_show_full(dispatch: str) -> dict:
        entry = screens_by_dispatch[dispatch]
        if isinstance(entry.get("show_error"), Exception):
            raise entry["show_error"]
        return {
            "dispatch": {
                "status": entry.get("dispatch_status", "running"),
                "last_heartbeat_at": entry.get("heartbeat"),
            },
            "worker": {
                "state": entry.get("worker_state", "running"),
                "agent_terminal_handle": entry.get("terminal", f"term_{dispatch}"),
            },
            "observation": {"status": entry.get("observation", "alive")},
        }

    def cli_json(args: list[str]) -> dict:
        assert args[:2] == ["terminal", "read"]
        term = args[args.index("--terminal") + 1]
        for dispatch, entry in screens_by_dispatch.items():
            expected_term = entry.get("terminal", f"term_{dispatch}")
            if term == expected_term:
                if isinstance(entry.get("read_error"), Exception):
                    raise entry["read_error"]
                return {"terminal": {"tail": list(entry.get("tail", []))}}
        msg = f"unknown terminal {term}"
        raise ValueError(msg)

    plugin.worker_show_full = worker_show_full
    plugin.cli_json = cli_json


def _human_message(session):
    last = session.messages.order_by("-sequence").first()
    return SessionMessage.objects.create(
        session=session,
        role="user",
        sequence=(last.sequence + 1) if last else 0,
        author={"kind": "django_user", "ref": str(session.user_id)},
    )


# ---------------------------------------------------------------------------
# WorkerLivenessClassifierDecision unit tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("state", WORKER_LIVENESS_STATES)
def test_classifier_all_five_states_via_fake_client(state):
    fake = FakeDecisionClient(
        answers={"liveness": _choice_answer(state, confidence=0.91)},
        input_tokens=320,
    )
    classifier = WorkerLivenessClassifierDecision(client=fake, persist=False)

    result = classifier.classify(
        ["\x1b[32mRunning tests...\x1b[0m", "pytest tests/test_app.py"],
        worker_id="w-1",
        agent="claude",
        worker_status="running",
        worker_state="working",
        elapsed_seconds=180,
        since_last_output_seconds=12,
        output_changed=True,
        extension_count=1,
    )

    assert result.ok is True
    assert result.state == state
    assert result.confidence == pytest.approx(0.91)
    assert "confidence=0.91" in result.reason
    assert result.worker_id == "w-1"
    assert result.output_changed is True
    assert len(fake.calls) == 1
    prompt = fake.calls[0]["input_data"]
    assert "worker_id: w-1" in prompt
    assert "output_changed_since_last_check: true" in prompt
    assert "\x1b" not in prompt


async def test_classifier_async_and_probability_confidence_fallback():
    fake = FakeDecisionClient(
        answers={
            "liveness": ChoiceAnswer(
                choice="waiting_prompt",
                probabilities={
                    "progressing": 0.05,
                    "waiting_prompt": 0.87,
                    "stuck_loop": 0.03,
                    "env_broken": 0.03,
                    "done_unreported": 0.02,
                },
                confidence=None,
            )
        }
    )
    classifier = WorkerLivenessClassifierDecision(client=fake, persist=False)

    result = await classifier.aclassify(
        ["Allow command `rm -rf build`? [y/n]"],
        worker_id="w-async",
        output_changed=True,
    )

    assert result.ok is True
    assert result.state == "waiting_prompt"
    assert result.confidence == pytest.approx(0.87)
    assert "interactive prompt" in result.reason


def test_bound_terminal_lines_caps_lines_and_tokens():
    noisy = [f"\x1b[31mline {i:03d} " + ("x" * 300) + "\x1b[0m" for i in range(100)]
    noisy.append("   ")
    bounded = bound_terminal_lines(noisy)

    assert len(bounded) <= 40
    assert all("\x1b" not in line for line in bounded)
    assert all(len(line) <= 200 for line in bounded)
    assert sum(len(line) for line in bounded) <= 6000
    assert bounded[-1].startswith("line 099 ")


@pytest.mark.django_db(transaction=True)
def test_classifier_mock_http_sub_cent_cost_and_audit(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "answers": {
                    "liveness": {
                        "type": "choice",
                        "choice": "progressing",
                        "probabilities": {
                            "progressing": 0.94,
                            "waiting_prompt": 0.02,
                            "stuck_loop": 0.02,
                            "env_broken": 0.01,
                            "done_unreported": 0.01,
                        },
                        "confidence": 0.94,
                    }
                },
                "usage": {
                    "total_input_tokens": 420,
                    "input_tokens_by_modality": [{"modality": "TEXT", "tokens": 420}],
                    "total_output_tokens": 0,
                },
            },
        )

    client = GeminiDecision2Client(
        api_key="test-decisions-key",
        transport=httpx.MockTransport(handler),
    )
    classifier = WorkerLivenessClassifierDecision(client=client)
    result = classifier.classify(
        ["Running pytest...", "12 passed"],
        worker_id="w-http",
        output_changed=True,
    )

    assert result.ok is True
    assert result.state == "progressing"
    assert result.confidence == pytest.approx(0.94)
    assert result.decision is not None
    assert result.decision.estimated_cost_usd is not None
    assert result.decision.estimated_cost_usd < Decimal("0.01")
    assert DecisionCall.objects.filter(kind="worker_liveness", ok=True).count() == 1
    body = json.loads(captured[0].content.decode("utf-8"))
    assert body["model"] == "gemini-decision-2"


def test_classifier_error_returns_fail_open_result():
    fake = FakeDecisionClient(
        error_code=DecisionErrorCode.TIMEOUT,
        error_message="timed out",
    )
    classifier = WorkerLivenessClassifierDecision(client=fake, persist=False)

    result = classifier.classify(["still working"], worker_id="w-err")
    assert result.ok is False
    assert result.state == ""
    assert result.error_code == DecisionErrorCode.TIMEOUT


# ---------------------------------------------------------------------------
# Smart pre-wake gating integration tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_silent_extension_preserves_chain_and_tracks_metadata(tmp_path):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    worker = _create_orca_worker(session, dispatch="ctx_prog")
    screens = {
        "ctx_prog": {"tail": ["Step 1: reading files", "Step 2: editing module"]}
    }
    _stub_orca_cli(plugin, screens)

    fake = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing", confidence=0.93)}
    )
    plugin.liveness_client = fake

    now = timezone.now()
    wake = wakes.schedule(session, "check worker progress", delay_minutes=5, now=now)
    initial_due = wake.due_at

    # First due check -> silently extends by original ~5m delay.
    check_1_at = initial_due + timedelta(seconds=5)
    assert wakes.fire_due(now=check_1_at) == []
    assert not ThreadMessage.objects.exists()
    assert len(SENT) == 0

    wake.refresh_from_db()
    assert wake.status == "pending"
    assert wake.chain == 1
    assert abs((wake.due_at - (check_1_at + timedelta(minutes=5))).total_seconds()) < 1

    session.refresh_from_db()
    gate_meta = session.metadata["_wake_gate"][str(wake.id)]
    assert gate_meta["extensions"] == 1
    assert gate_meta["delay_seconds"] == pytest.approx(300.0, abs=1.0)
    assert str(worker.pk) in gate_meta["fingerprints"]
    fp_1 = gate_meta["fingerprints"][str(worker.pk)]

    # Second check with NEW terminal output -> extends again, keeping ~5m delay.
    screens["ctx_prog"]["tail"] = ["Step 2: editing module", "Step 3: running tests"]
    check_2_at = wake.due_at + timedelta(seconds=2)
    assert wakes.fire_due(now=check_2_at) == []
    assert not ThreadMessage.objects.exists()

    wake.refresh_from_db()
    assert wake.status == "pending"
    assert wake.chain == 1
    assert abs((wake.due_at - (check_2_at + timedelta(minutes=5))).total_seconds()) < 1

    session.refresh_from_db()
    gate_meta_2 = session.metadata["_wake_gate"][str(wake.id)]
    assert gate_meta_2["extensions"] == 2
    assert gate_meta_2["fingerprints"][str(worker.pk)] != fp_1
    assert len(fake.calls) == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "bad_state",
    ["waiting_prompt", "stuck_loop", "env_broken", "done_unreported"],
)
def test_non_progressing_states_wake_coordinator_with_diagnosis(tmp_path, bad_state):
    _, _, session, plugin = _setup_orca_chat(tmp_path, username=f"u-{bad_state}")
    worker = _create_orca_worker(session, dispatch="ctx_bad")
    _stub_orca_cli(plugin, {"ctx_bad": {"tail": ["Allow tool execution? [y/n]"]}})
    plugin.liveness_client = FakeDecisionClient(
        answers={"liveness": _choice_answer(bad_state, confidence=0.89)}
    )

    now = timezone.now()
    wake = wakes.schedule(session, "watch worker", delay_minutes=5, now=now)
    fired = wakes.fire_due(now=now + timedelta(minutes=6))
    assert fired == [str(wake.id)]

    wake.refresh_from_db()
    assert wake.status == "fired"
    msg = ThreadMessage.objects.get(recipient_session=session)
    assert "Pre-wake worker liveness check:" in msg.text
    assert str(worker.pk) in msg.text
    assert f"state={bad_state}" in msg.text
    assert "confidence=0.89" in msg.text

    session.refresh_from_db()
    assert "_wake_gate" not in (session.metadata or {})


@pytest.mark.django_db(transaction=True)
def test_multi_worker_mixed_wakes_coordinator_with_all_diagnoses(tmp_path):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    w1 = _create_orca_worker(
        session, dispatch="ctx_1", terminal="term_1", title="Worker one"
    )
    w2 = _create_orca_worker(
        session, dispatch="ctx_2", terminal="term_2", title="Worker two"
    )
    _stub_orca_cli(
        plugin,
        {
            "ctx_1": {"terminal": "term_1", "tail": ["compiling crate foo..."]},
            "ctx_2": {"terminal": "term_2", "tail": ["Press Enter to continue"]},
        },
    )
    plugin.liveness_client = FakeDecisionClient(
        handler=lambda inp, qs, model: {
            "liveness": _choice_answer(
                "waiting_prompt" if "Press Enter" in inp else "progressing",
                confidence=0.90,
            )
        },
    )

    now = timezone.now()
    wake = wakes.schedule(session, "watch both workers", delay_minutes=5, now=now)
    fired = wakes.fire_due(now=now + timedelta(minutes=6))
    assert fired == [str(wake.id)]

    msg = ThreadMessage.objects.get(recipient_session=session)
    assert str(w1.pk) in msg.text
    assert "state=progressing" in msg.text
    assert str(w2.pk) in msg.text
    assert "state=waiting_prompt" in msg.text


@pytest.mark.django_db(transaction=True)
def test_stale_unchanged_terminal_output_wakes_coordinator(tmp_path):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    worker = _create_orca_worker(session, dispatch="ctx_stale")
    _stub_orca_cli(plugin, {"ctx_stale": {"tail": ["Still compiling..."]}})

    fake = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing", confidence=0.96)}
    )
    plugin.liveness_client = fake

    now = timezone.now()
    wake = wakes.schedule(session, "watch worker", delay_minutes=5, now=now)

    # First check extends and records fingerprint.
    assert wakes.fire_due(now=now + timedelta(minutes=6)) == []
    assert len(fake.calls) == 1

    # Second check sees identical output -> immediate coordinator wake without calling classifier.
    wake.refresh_from_db()
    fired = wakes.fire_due(now=wake.due_at + timedelta(seconds=10))
    assert fired == [str(wake.id)]
    assert len(fake.calls) == 1

    msg = ThreadMessage.objects.get(recipient_session=session)
    assert str(worker.pk) in msg.text
    assert "state=stale" in msg.text
    assert "unchanged" in msg.text


@pytest.mark.django_db(transaction=True)
def test_low_confidence_progressing_wakes_coordinator(tmp_path):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    worker = _create_orca_worker(session, dispatch="ctx_low")
    _stub_orca_cli(plugin, {"ctx_low": {"tail": ["ambiguous log line"]}})
    plugin.liveness_client = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing", confidence=0.65)}
    )

    now = timezone.now()
    wake = wakes.schedule(session, "watch worker", delay_minutes=5, now=now)
    fired = wakes.fire_due(now=now + timedelta(minutes=6))
    assert fired == [str(wake.id)]

    msg = ThreadMessage.objects.get(recipient_session=session)
    assert str(worker.pk) in msg.text
    assert "confidence=0.65" in msg.text
    assert "0.80" in msg.text


@pytest.mark.django_db(transaction=True)
def test_safety_ceilings_max_extensions_and_wall_clock(tmp_path, settings):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    _create_orca_worker(session, dispatch="ctx_ceil")
    counter = {"n": 0}

    def cli_json(args):
        counter["n"] += 1
        return {"terminal": {"tail": [f"working step {counter['n']}"]}}

    _stub_orca_cli(plugin, {"ctx_ceil": {"tail": []}})
    plugin.cli_json = cli_json
    plugin.liveness_client = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing", confidence=0.95)}
    )

    base_cfg = dict(settings.DJANGO_ERGO)

    # 1) Max extensions ceiling (2 extensions max -> 3rd due check wakes coordinator).
    with override_settings(
        DJANGO_ERGO={
            **base_cfg,
            "WAKE_LIVENESS_MAX_EXTENSIONS": 2,
            "WAKE_LIVENESS_MAX_WALL_CLOCK_SECONDS": 24 * 60 * 60,
        }
    ):
        now = timezone.now()
        wake = wakes.schedule(session, "watch", delay_minutes=5, now=now)
        assert wakes.fire_due(now=now + timedelta(minutes=6)) == []
        wake.refresh_from_db()
        assert wakes.fire_due(now=wake.due_at + timedelta(seconds=1)) == []
        wake.refresh_from_db()
        assert wakes.fire_due(now=wake.due_at + timedelta(seconds=1)) == [str(wake.id)]
        msg = ThreadMessage.objects.filter(recipient_session=session).latest(
            "created_at"
        )
        assert "2/2 silent extensions" in msg.text

    # 2) Max wall-clock duration ceiling (even with max_extensions=100).
    with override_settings(
        DJANGO_ERGO={
            **base_cfg,
            "WAKE_LIVENESS_MAX_EXTENSIONS": 100,
            "WAKE_LIVENESS_MAX_WALL_CLOCK_SECONDS": 600,
        }
    ):
        t0 = timezone.now()
        wake2 = wakes.schedule(session, "watch wall", delay_minutes=5, now=t0)
        assert wakes.fire_due(now=t0 + timedelta(minutes=6)) == []
        wake2.refresh_from_db()
        # Advance past 600s wall-clock limit since wake2.created_at.
        wall_hit = wake2.created_at + timedelta(seconds=601)
        assert wakes.fire_due(
            now=max(wall_hit, wake2.due_at + timedelta(seconds=1))
        ) == [str(wake2.id)]
        msg2 = ThreadMessage.objects.filter(recipient_session=session).latest(
            "created_at"
        )
        assert "600s limit" in msg2.text


@pytest.mark.django_db(transaction=True)
def test_human_message_before_or_during_check_wakes_immediately(tmp_path):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    _create_orca_worker(session, dispatch="ctx_human")
    _stub_orca_cli(plugin, {"ctx_human": {"tail": ["building..."]}})

    fake = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing", confidence=0.95)}
    )
    plugin.liveness_client = fake

    # Case A: human wrote before wake is due -> classifier never even runs.
    t0 = timezone.now()
    wake1 = wakes.schedule(session, "watch", delay_minutes=5, now=t0)
    _human_message(session)
    assert wakes.fire_due(now=t0 + timedelta(minutes=6)) == [str(wake1.id)]
    assert len(fake.calls) == 0

    # Case B: human writes while classifier HTTP call is in-flight -> refuses extension.
    t1 = timezone.now() + timedelta(minutes=10)
    wake2 = wakes.schedule(session, "watch 2", delay_minutes=5, now=t1)

    def handler_with_concurrent_human(inp, qs, model):
        _human_message(session)
        return {"liveness": _choice_answer("progressing", confidence=0.99)}

    plugin.liveness_client = FakeDecisionClient(handler=handler_with_concurrent_human)
    assert wakes.fire_due(now=t1 + timedelta(minutes=6)) == [str(wake2.id)]
    msg = ThreadMessage.objects.filter(recipient_session=session).latest("created_at")
    assert "The user has written in this chat" in msg.text


@pytest.mark.django_db(transaction=True)
def test_non_worker_wake_and_completed_worker_bypass_gate(tmp_path):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    plugin.liveness_client = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing", confidence=0.99)}
    )

    # No workers at all (e.g., rate limit wake).
    t0 = timezone.now()
    wake1 = wakes.schedule(session, "rate limit retry", delay_minutes=5, now=t0)
    assert wakes.fire_due(now=t0 + timedelta(minutes=6)) == [str(wake1.id)]
    msg1 = ThreadMessage.objects.get(recipient_session=session)
    assert "Pre-wake worker liveness check" not in msg1.text

    # Only a completed worker exists -> not active -> normal wake.
    _create_orca_worker(session, dispatch="ctx_done", status=WorkerStatus.COMPLETED)
    t1 = timezone.now() + timedelta(minutes=10)
    wake2 = wakes.schedule(session, "deploy check", delay_minutes=5, now=t1)
    assert wakes.fire_due(now=t1 + timedelta(minutes=6)) == [str(wake2.id)]
    assert len(plugin.liveness_client.calls) == 0


@pytest.mark.django_db(transaction=True)
def test_config_presence_default_on_and_fail_open_paths(
    tmp_path, monkeypatch, settings
):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    _create_orca_worker(session, dispatch="ctx_cfg")
    _stub_orca_cli(plugin, {"ctx_cfg": {"tail": ["running tests..."]}})
    base_cfg = dict(settings.DJANGO_ERGO)

    # 1) Unconfigured Decisions API key -> fails open to normal wake without calling API.
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with override_settings(DJANGO_ERGO=base_cfg):
        t0 = timezone.now()
        wake1 = wakes.schedule(session, "unconfigured", delay_minutes=5, now=t0)
        assert wakes.fire_due(now=t0 + timedelta(minutes=6)) == [str(wake1.id)]

    # 2) Decisions API key present -> gate is ON by default (no *_ENABLED flag needed!).
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-present")
    with override_settings(DJANGO_ERGO=base_cfg):
        called = {"count": 0}

        def fake_http(request: httpx.Request) -> httpx.Response:
            called["count"] += 1
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "liveness": {
                            "type": "choice",
                            "choice": "progressing",
                            "probabilities": {
                                "progressing": 0.92,
                                "waiting_prompt": 0.02,
                                "stuck_loop": 0.02,
                                "env_broken": 0.02,
                                "done_unreported": 0.02,
                            },
                            "confidence": 0.92,
                        }
                    },
                    "usage": {"total_input_tokens": 200, "total_output_tokens": 0},
                },
            )

        from django_ergo.decisions import assistant as dec_assistant

        orig_build = dec_assistant._build_default_client
        monkeypatch.setattr(
            dec_assistant,
            "_build_default_client",
            lambda spec: GeminiDecision2Client(
                api_key="test-key-present",
                transport=httpx.MockTransport(fake_http),
            ),
        )
        t1 = timezone.now() + timedelta(minutes=10)
        wakes.schedule(session, "default on", delay_minutes=5, now=t1)
        assert wakes.fire_due(now=t1 + timedelta(minutes=6)) == []
        assert called["count"] == 1
        wakes.cancel(session)
        monkeypatch.setattr(dec_assistant, "_build_default_client", orig_build)

    # 3) Emergency kill-switch WAKE_LIVENESS_GATE_ENABLED=False disables gate.
    plugin.liveness_client = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing", confidence=0.99)}
    )
    with override_settings(
        DJANGO_ERGO={**base_cfg, "WAKE_LIVENESS_GATE_ENABLED": False}
    ):
        t2 = timezone.now() + timedelta(minutes=20)
        wake3 = wakes.schedule(session, "kill switch", delay_minutes=5, now=t2)
        assert wakes.fire_due(now=t2 + timedelta(minutes=6)) == [str(wake3.id)]
        assert len(plugin.liveness_client.calls) == 0


@pytest.mark.django_db(transaction=True)
def test_fail_open_on_classifier_and_orca_failures(tmp_path):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    worker = _create_orca_worker(session, dispatch="ctx_fail")

    # 1) Classifier error -> wakes coordinator with diagnosis.
    _stub_orca_cli(plugin, {"ctx_fail": {"tail": ["working..."]}})
    plugin.liveness_client = FakeDecisionClient(
        error_code=DecisionErrorCode.UPSTREAM_ERROR,
        error_message="service unavailable",
    )
    t0 = timezone.now()
    wake1 = wakes.schedule(session, "w1", delay_minutes=5, now=t0)
    assert wakes.fire_due(now=t0 + timedelta(minutes=6)) == [str(wake1.id)]
    msg1 = ThreadMessage.objects.filter(recipient_session=session).latest("created_at")
    assert str(worker.pk) in msg1.text
    assert "classifier unavailable" in msg1.text

    # 2) Classifier raises exception -> wakes coordinator with diagnosis.
    def boom(*args, **kwargs):
        msg = "unexpected crash"
        raise RuntimeError(msg)

    plugin.liveness_client = FakeDecisionClient(handler=boom)
    t1 = timezone.now() + timedelta(minutes=10)
    wake2 = wakes.schedule(session, "w2", delay_minutes=5, now=t1)
    assert wakes.fire_due(now=t1 + timedelta(minutes=6)) == [str(wake2.id)]
    msg2 = ThreadMessage.objects.filter(recipient_session=session).latest("created_at")
    assert "unexpected crash" in msg2.text

    # 3) Orca terminal read raises -> wakes coordinator with diagnosis.
    _stub_orca_cli(
        plugin,
        {"ctx_fail": {"read_error": ValueError("terminal_handle_stale")}},
    )
    plugin.liveness_client = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing", confidence=0.95)}
    )
    t2 = timezone.now() + timedelta(minutes=20)
    wake3 = wakes.schedule(session, "w3", delay_minutes=5, now=t2)
    assert wakes.fire_due(now=t2 + timedelta(minutes=6)) == [str(wake3.id)]
    msg3 = ThreadMessage.objects.filter(recipient_session=session).latest("created_at")
    assert "Orca read failed" in msg3.text


def _run_concurrent_wake_ticks(wake_id, now, count=4):
    barrier = threading.Barrier(count)
    results = []

    def tick():
        try:
            barrier.wait()
            results.append(wakes.fire(wake_id, now=now))
        finally:
            close_old_connections()

    threads = [threading.Thread(target=tick) for _ in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


@pytest.mark.django_db(transaction=True)
def test_concurrent_ticks_evaluate_gate_once_without_duplicate_extend_or_fire(
    tmp_path,
):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    _create_orca_worker(session, dispatch="ctx_conc")
    _stub_orca_cli(plugin, {"ctx_conc": {"tail": ["running tests..."]}})

    calls = {"n": 0}
    lock = threading.Lock()

    def slow_answer(state, confidence):
        def handler(inp, qs, model):
            with lock:
                calls["n"] += 1
            time.sleep(0.05)
            return {"liveness": _choice_answer(state, confidence=confidence)}

        return handler

    plugin.liveness_client = FakeDecisionClient(
        handler=slow_answer("progressing", 0.94)
    )
    t0 = timezone.now()
    wake = wakes.schedule(session, "conc", delay_minutes=5, now=t0)

    results = _run_concurrent_wake_ticks(wake.id, t0 + timedelta(minutes=6))
    assert calls["n"] == 1
    assert all(r is None for r in results)
    assert not ThreadMessage.objects.exists()
    session.refresh_from_db()
    assert session.metadata["_wake_gate"][str(wake.id)]["extensions"] == 1

    # Now advance terminal output, switch to waiting_prompt and fire concurrently -> exactly one ThreadMessage.
    calls["n"] = 0
    _stub_orca_cli(plugin, {"ctx_conc": {"tail": ["Allow tool? [y/n]"]}})
    plugin.liveness_client = FakeDecisionClient(
        handler=slow_answer("waiting_prompt", 0.91)
    )
    wake.refresh_from_db()
    results2 = _run_concurrent_wake_ticks(wake.id, wake.due_at + timedelta(seconds=5))
    assert calls["n"] == 1
    assert sum(r is not None for r in results2) == 1
    assert ThreadMessage.objects.filter(recipient_session=session).count() == 1


@pytest.mark.django_db(transaction=True)
def test_cancel_clears_gate_metadata(tmp_path):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    _create_orca_worker(session, dispatch="ctx_cancel")
    _stub_orca_cli(plugin, {"ctx_cancel": {"tail": ["working..."]}})
    plugin.liveness_client = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing", confidence=0.95)}
    )

    t0 = timezone.now()
    wake = wakes.schedule(session, "cancel me", delay_minutes=5, now=t0)
    assert wakes.fire_due(now=t0 + timedelta(minutes=6)) == []
    session.refresh_from_db()
    assert str(wake.id) in session.metadata["_wake_gate"]

    assert wakes.cancel(session) == 1
    session.refresh_from_db()
    assert "_wake_gate" not in (session.metadata or {})


def test_redacts_credentials_before_prompt_and_reason():
    from django_ergo.decisions.worker_liveness import _concise_reason
    from django_ergo.decisions.worker_liveness import format_worker_liveness_input

    secret_lines = [
        "pytest tests/test_safe.py passed",
        "Authorization: Bearer abcsecret",
        "https://user:pass@db.example/path",
        'API_KEY="secret_value"',
        "--password hunter2",
        "cookie: sessionid=supersecret",
        "sk-ant-abcdef ghp_abcdef xoxb-abcdef AKIA12345678",
        "eyJabc.eyJdef.signature",
        "-----BEGIN " + "PRIVATE KEY-----",
        "verysecretprivatekey",
        "-----END " + "PRIVATE KEY-----",
        "-----BEGIN RSA " + "PRIVATE KEY-----",
        "unfinishedprivatekey",
    ]
    prompt = format_worker_liveness_input(
        secret_lines, extra_metadata={"access_token": "metasecret"}
    )
    reason = _concise_reason(
        "progressing", 0.9, ["PASSWORD=hunter2"], output_changed=True
    )
    for secret in (
        "abcsecret",
        "user:pass",
        "secret_value",
        "hunter2",
        "supersecret",
        "sk-ant-abcdef",
        "ghp_abcdef",
        "xoxb-abcdef",
        "AKIA12345678",
        "eyJabc.eyJdef.signature",
        "verysecretprivatekey",
        "unfinishedprivatekey",
        "metasecret",
    ):
        assert secret not in prompt
        assert secret not in reason
    assert "pytest tests/test_safe.py passed" in prompt
    assert "https://[REDACTED]@db.example/path" in prompt


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("entrypoint", ["fire", "fire_due"])
def test_cold_lazy_registry_loads_gate(tmp_path, entrypoint):
    bot, _, session, plugin = _setup_orca_chat(tmp_path)
    _create_orca_worker(session)
    _stub_orca_cli(plugin, {"ctx_1": {"tail": ["working"]}})
    plugin.liveness_client = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing")}
    )
    wake = wakes.schedule(session, "watch", delay_minutes=5)
    now = wake.due_at + timedelta(seconds=1)
    wakes.clear_pre_wake_gates()

    class LazyRegistry:
        def current(self):
            register_wake_liveness_gate()
            return self

        def __contains__(self, name):
            return name == bot.name

        def get(self, name):
            return bot

    registry = LazyRegistry()
    if entrypoint == "fire":
        assert wakes.fire(wake.id, now=now, registry=registry) is None
    else:
        assert wakes.fire_due(now=now, registry=registry) == []
    assert len(plugin.liveness_client.calls) == 1
    wake.refresh_from_db()
    assert wake.status == "pending"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["complete", "new_orca", "new_other"])
def test_worker_set_changes_during_classifier_fire_wake(tmp_path, change):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    worker = _create_orca_worker(session)
    _stub_orca_cli(plugin, {"ctx_1": {"tail": ["working"]}})

    def handler(inp, qs, model):
        if change == "complete":
            Worker.objects.filter(pk=worker.pk).update(status=WorkerStatus.COMPLETED)
        else:
            new = _create_orca_worker(session, dispatch="ctx_new")
            if change == "new_other":
                Worker.objects.filter(pk=new.pk).update(function="other:worker")
        return {"liveness": _choice_answer("progressing")}

    plugin.liveness_client = FakeDecisionClient(handler=handler)
    wake = wakes.schedule(session, "watch", delay_minutes=5)
    assert wakes.fire_due(now=wake.due_at + timedelta(seconds=1)) == [str(wake.id)]
    assert (
        "Worker state or active worker set changed"
        in ThreadMessage.objects.get(recipient_session=session).text
    )


@pytest.mark.django_db(transaction=True)
def test_mixed_workers_skip_gate(tmp_path):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    _create_orca_worker(session)
    other = _create_orca_worker(session, dispatch="other")
    Worker.objects.filter(pk=other.pk).update(function="other:worker")
    plugin.liveness_client = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing")}
    )
    wake = wakes.schedule(session, "watch", delay_minutes=5)
    assert wakes.fire_due(now=wake.due_at + timedelta(seconds=1)) == [str(wake.id)]
    assert not plugin.liveness_client.calls


@pytest.mark.django_db(transaction=True)
def test_expired_claim_fires_without_reevaluation(tmp_path):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    _create_orca_worker(session)
    plugin.liveness_client = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing")}
    )
    wake = wakes.schedule(session, "watch", delay_minutes=5)
    original_due = wake.due_at
    wakes._write_gate_state(
        session.id,
        wake.id,
        {"claim_active": True, "claim_original_due_at": original_due.isoformat()},
    )
    wake.due_at = original_due + timedelta(seconds=90)
    wake.save(update_fields=["due_at"])
    assert wakes.fire(wake.id, now=wake.due_at + timedelta(seconds=1)) is not None
    wake.refresh_from_db()
    assert wake.due_at == original_due
    assert (
        "timed out; failing open"
        in ThreadMessage.objects.get(recipient_session=session).text
    )
    assert not plugin.liveness_client.calls


@pytest.mark.django_db(transaction=True)
def test_budget_exhaustion_and_timeout_passed(tmp_path, monkeypatch):
    from django_ergo.plugins import orca_wake_gate

    _, _, session, plugin = _setup_orca_chat(tmp_path)
    _create_orca_worker(session)
    timeouts = []

    def show(dispatch, *, timeout=None):
        timeouts.append(timeout)
        return {
            "dispatch": {"status": "running"},
            "worker": {"agent_terminal_handle": "term"},
        }

    def read(args, *, timeout=None):
        timeouts.append(timeout)
        return {"terminal": {"tail": ["working"]}}

    plugin.worker_show_full = show
    plugin.cli_json = read
    plugin.liveness_client = FakeDecisionClient(
        answers={"liveness": _choice_answer("progressing")}
    )
    wake = wakes.schedule(session, "watch", delay_minutes=5)
    assert wakes.fire(wake.id, now=wake.due_at + timedelta(seconds=1)) is None
    assert len(timeouts) == 2
    assert all(0 < timeout <= 10 for timeout in timeouts)
    wakes.cancel(session)
    monkeypatch.setattr(orca_wake_gate, "DEFAULT_GATE_EVALUATION_BUDGET_SECONDS", 0.0)
    wake = wakes.schedule(session, "watch again", delay_minutes=5)
    assert wakes.fire(wake.id, now=wake.due_at + timedelta(seconds=1)) is not None
    assert (
        "budget exceeded" in ThreadMessage.objects.get(recipient_session=session).text
    )


def test_orca_worker_show_timeout_is_forwarded(monkeypatch):
    from types import SimpleNamespace

    from django_ergo.plugins.orca import OrcaPlugin

    plugin = OrcaPlugin.__new__(OrcaPlugin)
    plugin.timeout = 120
    plugin.argv = lambda args: args
    calls = []

    def run(args, **kwargs):
        calls.append(kwargs["timeout"])
        return SimpleNamespace(stdout='{"ok": true}', returncode=0)

    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", run)
    plugin.worker_show_full("ctx", timeout=3.0)
    plugin.worker_show_full("ctx")
    assert calls == [3.0, 120]


@pytest.mark.django_db(transaction=True)
def test_terminal_secrets_never_reach_classifier_or_wake(tmp_path):
    _, _, session, plugin = _setup_orca_chat(tmp_path)
    _create_orca_worker(session)
    _stub_orca_cli(
        plugin,
        {
            "ctx_1": {
                "tail": [
                    "pytest tests/test_safe.py",
                    "PASSWORD=verysecret",
                    "Bearer abcdefsecret",
                ]
            }
        },
    )
    plugin.liveness_client = FakeDecisionClient(
        answers={"liveness": _choice_answer("waiting_prompt")}
    )
    wake = wakes.schedule(session, "watch", delay_minutes=5)
    assert wakes.fire(wake.id, now=wake.due_at + timedelta(seconds=1)) is not None
    prompt = plugin.liveness_client.calls[0]["input_data"]
    diagnosis = ThreadMessage.objects.get(recipient_session=session).text
    assert "pytest tests/test_safe.py" in prompt
    for secret in ("verysecret", "abcdefsecret"):
        assert secret not in prompt
        assert secret not in diagnosis


@pytest.mark.parametrize(
    "secret",
    [
        "sk-abcdef",
        "sk-ant-abcdef",
        "sk-proj-abcdef",
        "AIzaabcdef",
        "ghp_abcdef",
        "gho_abcdef",
        "ghu_abcdef",
        "ghs_abcdef",
        "ghr_abcdef",
        "github_pat_abcdef",
        "xoxb-abcdef",
        "xoxp-abcdef",
        "xapp-abcdef",
        "AKIAABCDEFGH",
        "ASIAABCDEFGH",
        "hf_abcdef",
        "npm_abcdef",
        "pypi-abcdef",
        "whsec_abcdef",
        "rk_live_abcdef",
        "sk_live_abcdef",
        "pk_live_abcdef",
        "eyJabc.eyJdef.signature",
    ],
)
def test_known_token_prefixes_are_redacted(secret):
    assert secret not in "\n".join(bound_terminal_lines([f"value is {secret}"]))


def test_redacts_additional_credentials_and_pem():
    from django_ergo.decisions.worker_liveness import redact_terminal_text

    text = "\n".join(
        [
            "--dispatch-capability dcap_abc123",
            "--dispatch-capability=dcap_def456",
            "redis://:myredispass@redis.internal:6379/0",
            "https://mysecrettoken@github.com/org/repo.git",
            "https://github.com/org/repo",
            "Authorization: ApiKey secret123",
            r'{"api_key": "abc\"def_rest"}',
            "  -----BEGIN " + "PRIVATE KEY-----",
            "  verysecretprivatekey",
            "  -----END " + "PRIVATE KEY-----",
            " | ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef",
            " | shortbase64",
            " | -----END " + "PRIVATE KEY-----",
            "glpat-abc sk_test_abc",
        ]
    )
    result = redact_terminal_text(text)
    for secret in (
        "dcap_abc123",
        "dcap_def456",
        "myredispass",
        "mysecrettoken",
        "secret123",
        "def_rest",
        "verysecretprivatekey",
        "shortbase64",
        "glpat-abc",
        "sk_test_abc",
    ):
        assert secret not in result
    assert "https://github.com/org/repo" in result


def test_redaction_long_input_is_fast():
    from django_ergo.decisions.worker_liveness import redact_terminal_text

    for text in (
        "a-" * 5000,
        "--a" * 3333,
        "12345678-1234-1234-1234-123456789abc " * 280,
    ):
        start = time.perf_counter()
        redact_terminal_text(text)
        assert time.perf_counter() - start < 0.1
        start = time.perf_counter()
        bound_terminal_lines([text])
        assert time.perf_counter() - start < 0.1


def test_only_extending_gates_are_rechecked():
    from types import SimpleNamespace

    skip = SimpleNamespace(
        name="skip", evaluate=lambda ctx: wakes.PreWakeGateDecision(action="skip")
    )
    extend = SimpleNamespace(
        name="extend", evaluate=lambda ctx: wakes.PreWakeGateDecision(action="extend")
    )
    selected = []
    decision = wakes._evaluate_gates([skip, extend], SimpleNamespace(), selected)
    assert decision.action == "extend"
    assert selected == [(extend, selected[0][1])]
    assert selected[0][1].action == "extend"


def test_registry_failure_is_caught_once():
    class BrokenRegistry:
        def __init__(self):
            self.calls = 0

        def current(self):
            self.calls += 1
            msg = "cold start"
            raise RuntimeError(msg)

    registry = BrokenRegistry()
    assert wakes._prime_registry(registry) is None
    assert registry.calls == 1


@pytest.mark.django_db(transaction=True)
def test_only_extending_gate_rechecked_and_wake_locks_are_scoped(tmp_path, monkeypatch):
    from django.db.models.query import QuerySet

    _, _, session, _ = _setup_orca_chat(tmp_path)
    monkeypatch.setattr(wakes, "_PRE_WAKE_GATES", {})
    calls = []
    locks = []
    original = QuerySet.select_for_update

    def select_for_update(queryset, *args, **kwargs):
        result = original(queryset, *args, **kwargs)
        if queryset.model is wakes.Wake:
            locks.append(result.query.select_for_update_of)
        return result

    monkeypatch.setattr(QuerySet, "select_for_update", select_for_update)
    wakes.register_pre_wake_gate(
        "skip",
        lambda ctx: wakes.PreWakeGateDecision(action="skip"),
        recheck=lambda ctx, decision: calls.append("skip"),
    )
    wakes.register_pre_wake_gate(
        "extend",
        lambda ctx: wakes.PreWakeGateDecision(action="extend", reason="individual"),
        recheck=lambda ctx, decision: calls.append(decision.reason),
    )
    wake = wakes.schedule(session, "watch", delay_minutes=5)
    assert wakes.fire(wake.id, now=wake.due_at + timedelta(seconds=1)) is None
    assert calls == ["individual"]
    assert locks == [("self",), ("self",)]


@pytest.mark.django_db(transaction=True)
def test_cold_registry_failure_skips_gate_inside_transaction(tmp_path, monkeypatch):
    from django.db import connection

    _, _, session, _ = _setup_orca_chat(tmp_path)
    calls = []

    class BrokenRegistry:
        def current(self):
            calls.append(connection.in_atomic_block)
            msg = "cold start"
            raise RuntimeError(msg)

    monkeypatch.setattr(wakes, "_PRE_WAKE_GATES", {})
    wakes.register_pre_wake_gate("unexpected", lambda ctx: pytest.fail("gate ran"))
    wake = wakes.schedule(session, "watch", delay_minutes=5)
    assert (
        wakes.fire(
            wake.id, now=wake.due_at + timedelta(seconds=1), registry=BrokenRegistry()
        )
        is not None
    )
    assert calls == [False]
