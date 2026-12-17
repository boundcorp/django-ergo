from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model

from django_ergo.bots import agents
from django_ergo.bots import workers as runner
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import Worker
from django_ergo.plugins import orca_instructions as protocol
from tests.coding_subscriptions import subscribe
from tests.test_bot_plugins import orca_bot
from tests.test_bot_workers import workers  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def instruction_worker(tmp_path, monkeypatch, workers):  # noqa: F811
    bot, _, plugin = orca_bot(tmp_path, config="approve_changes: false")
    subscribe(monkeypatch)
    # Orca's read-only `worktree show` resolves the selector to its stable id.
    monkeypatch.setattr(plugin, "resolved_worktree", lambda _: ("id:site", None))
    user = get_user_model().objects.create(username="instruction-owner")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    handle = {
        "run": "run_1",
        "task": "task_1",
        "dispatch": "ctx_1",
        "mailbox": "term_owner",
    }
    monkeypatch.setattr(plugin.manager, "start", lambda ctx, spec: dict(handle))
    worker = agents.start(ctx, agents.AgentSpec("Fix the footer", "site"), "orca")
    state = {"messages": [], "sends": [], "timeout": False}
    shown = {
        "dispatch": {
            "status": "dispatched",
            "assignee_handle": "term_worker",
            "assignee_pane_key": "pane_1",
        },
        "worker": {"state": "running"},
    }

    def cli(args):
        command = tuple(args[:2])
        if command == ("orchestration", "send"):
            state["sends"].append(args)
            if state["timeout"]:
                raise subprocess.TimeoutExpired(args, 1)
            return {"message": {"id": "msg_out", "read": 0, "delivered_at": None}}
        if command == ("orchestration", "worker-show"):
            return shown
        if command == ("orchestration", "inbox"):
            return {"messages": state["messages"]}
        msg = f"Unexpected command: {args}"
        raise AssertionError(msg)

    monkeypatch.setattr(plugin, "cli_json", cli)
    for name in (
        "record_activity",
        "scan_usage",
        "fail_if_terminal_gone",
        "submit_brief_once",
    ):
        monkeypatch.setattr(plugin, name, lambda *args, **kwargs: None)
    kit = FunctionToolkit(plugin._tools(), ctx)
    return SimpleNamespace(
        bot=bot,
        plugin=plugin,
        worker=worker,
        handle=handle,
        ctx=ctx,
        kit=kit,
        state=state,
        shown=shown,
    )


def queue(
    env,
    instruction_id="i1",
    text="Stop before any external side effect",
    supersedes="",
    priority="urgent",
):
    return json.loads(
        env.kit.execute_tool(
            "ergo_orca_instruct",
            {
                "worker_id": str(env.worker.pk),
                "instruction_id": instruction_id,
                "text": text,
                "supersedes": supersedes,
                "priority": priority,
            },
        )
    )


def status(env):
    return json.loads(
        env.kit.execute_tool(
            "ergo_orca_instruction_status", {"worker_id": str(env.worker.pk)}
        )
    )


def ack(
    env,
    instruction_id="i1",
    version=1,
    action="Stop edits; inspect only the authorized cleanup scope",
    **overrides,
):
    return {
        "id": f"ack_{instruction_id}",
        "run_id": "run_1",
        "from_handle": "term_worker",
        "sender_pane_key": "pane_1",
        "type": "status",
        "sequence": version,
        "payload": json.dumps({"taskId": "task_1", "dispatchId": "ctx_1"}),
        "body": json.dumps(
            {
                "instructionAck": {
                    "id": instruction_id,
                    "version": version,
                    "nextAction": action,
                }
            }
        ),
        **overrides,
    }


def run(env):
    return runner.run(str(env.worker.pk), env.bot.registry)


def test_supersession_is_atomic_idempotent_and_skips_stale_unsent(instruction_worker):
    env = instruction_worker
    first = queue(env)
    assert queue(env) == first
    with pytest.raises(ValueError, match="different content"):
        queue(env, text="Proceed")
    with pytest.raises(ValueError, match="latest instruction"):
        queue(env, instruction_id="i2", text="Proceed")
    latest = queue(
        env,
        instruction_id="i2",
        text="Proceed with read-only analysis",
        supersedes="i1",
        priority="normal",
    )
    assert latest["version"] == 2
    assert run(env) == "running"
    assert len(env.state["sends"]) == 1
    payload = json.loads(env.state["sends"][0][-1])
    assert payload["ergoInstruction"]["id"] == "i2"
    assert status(env)["instructions"][0]["status"] == "unsent"
    assert status(env)["instructions"][0]["superseded_by"] == "i2"


def test_superseded_interrupted_send_is_reported_without_replay(
    instruction_worker, monkeypatch
):
    env = instruction_worker
    queue(env)
    with protocol.ledger(env.worker.pk) as (_, rows):
        rows[-1]["status"] = "processing"
    queue(env, instruction_id="i2", text="Proceed carefully", supersedes="i1")
    notices = []
    monkeypatch.setattr(
        runner.WorkerContext, "tell", lambda self, text: notices.append(text)
    )
    run(env)
    run(env)
    first, latest = status(env)["instructions"]
    assert first["status"] == "unknown"
    assert latest["status"] == "transport_queued"
    assert len(notices) == 1
    assert "i1" in notices[0] and "unknown" in notices[0]
    assert len(env.state["sends"]) == 1
    assert json.loads(env.state["sends"][0][-1])["ergoInstruction"]["id"] == "i2"


def test_transport_and_matching_forged_claim_never_authenticate_acceptance(
    instruction_worker,
):
    env = instruction_worker
    queue(env)
    run(env)
    assert status(env)["latest"]["status"] == "transport_queued"
    assert status(env)["latest"]["acknowledgement"] is None
    args = env.state["sends"][0]
    outgoing = {
        "id": "msg_out",
        "run_id": "run_1",
        "from_handle": "term_owner",
        "payload": args[-1],
        "body": args[args.index("--body") + 1],
        "delivered_at": "2026-11-12T00:00:00Z",
        "read": 1,
    }
    env.state["messages"] = [outgoing, ack(env, action="")]
    run(env)
    latest = status(env)["latest"]
    assert latest["status"] == "delivered"
    assert latest["acknowledgement"] is None
    env.state["messages"].append(ack(env))
    run(env)
    latest = status(env)["latest"]
    claim = latest["acknowledgement_claim"]
    assert claim["instruction_id"] == "i1"
    assert claim["next_action"].startswith("Stop edits")
    assert claim["verification"] == "unverified"
    assert claim["claimed_sender"] == "term_worker"
    assert claim["claimed_pane"] == "pane_1"
    assert claim["sender_matches_assignee"] is True
    assert claim["pane_matches_assignee"] is True
    assert latest["acknowledgement"] is None
    assert latest["acceptance"] == "unknown"
    assert len(env.state["sends"]) == 1


def test_transport_observations_and_claim_do_not_wake_chat(instruction_worker):
    env = instruction_worker
    queue(env)
    run(env)
    latest = status(env)["latest"]
    assert latest["status"] == "transport_queued"
    assert latest["transport_observation"] == "queued"
    args = env.state["sends"][0]
    outgoing = {
        "id": "msg_out",
        "run_id": "run_1",
        "from_handle": "term_owner",
        "payload": args[-1],
        "read": 1,
        "delivered_at": None,
    }
    env.state["messages"] = [outgoing, ack(env)]
    run(env)
    latest = status(env)["latest"]
    assert latest["status"] == "transport_queued"
    assert latest["transport_observation"] == "read"
    assert latest["delivered_at"] is None
    assert latest["acknowledgement_claim"]["verification"] == "unverified"
    assert latest["acknowledgement"] is None
    assert latest["acceptance"] == "unknown"
    outgoing["delivered_at"] = "2026-11-12T00:00:00Z"
    run(env)
    latest = status(env)["latest"]
    assert latest["status"] == "delivered"
    assert latest["transport_observation"] == "delivered_at"
    assert latest["acceptance"] == "unknown"
    assert len(env.state["sends"]) == 1
    assert not ThreadMessage.objects.filter(
        metadata__worker=str(env.worker.pk)
    ).exists()


def test_status_does_not_deliver_or_reconcile(instruction_worker, monkeypatch):
    env = instruction_worker
    queue(env)

    def unexpected_cli(args):
        msg = f"Status called Orca: {args}"
        raise AssertionError(msg)

    monkeypatch.setattr(env.plugin, "cli_json", unexpected_cli)
    latest = status(env)["latest"]
    assert latest["status"] == "queued"
    assert latest["transport_observation"] == "not_observed"
    assert env.state["sends"] == []


@pytest.mark.parametrize("failure", ["send", "preflight", "interrupted"])
def test_delivery_failure_notifies_once_without_replay(
    instruction_worker, monkeypatch, failure
):
    env = instruction_worker
    queue(env)
    notices = []
    monkeypatch.setattr(
        runner.WorkerContext, "tell", lambda self, text: notices.append(text)
    )
    original = env.plugin.cli_json
    if failure == "send":
        env.state["timeout"] = True
    elif failure == "preflight":

        def unavailable(args):
            if args[:2] == ["orchestration", "worker-show"]:
                raise subprocess.TimeoutExpired(args, 1)
            return original(args)

        monkeypatch.setattr(env.plugin, "cli_json", unavailable)
    else:
        with protocol.ledger(env.worker.pk) as (_, rows):
            rows[-1]["status"] = "processing"
    ctx = runner.WorkerContext(env.bot, env.worker)
    protocol.deliver(ctx, env.plugin, env.handle)
    protocol.deliver(ctx, env.plugin, env.handle)
    expected = "unsent" if failure == "preflight" else "unknown"
    assert status(env)["latest"]["status"] == expected
    assert len(notices) == 1
    assert expected in notices[0]
    assert len(env.state["sends"]) == (1 if failure == "send" else 0)


@pytest.mark.parametrize(
    ("override", "retained"),
    [
        ({"from_handle": "term_other"}, True),
        ({"sender_pane_key": "pane_old"}, True),
        ({"run_id": "run_other"}, False),
        (
            {"payload": json.dumps({"taskId": "task_1", "dispatchId": "ctx_old"})},
            False,
        ),
        (
            {"payload": json.dumps({"taskId": "task_other", "dispatchId": "ctx_1"})},
            False,
        ),
    ],
)
def test_mismatching_or_foreign_claim_cannot_authenticate(
    instruction_worker, override, retained
):
    env = instruction_worker
    queue(env)
    env.state["messages"] = [ack(env, **override)]
    run(env)
    latest = status(env)["latest"]
    assert latest["acknowledgement"] is None
    assert latest["acceptance"] == "unknown"
    claim = latest["acknowledgement_claim"]
    assert bool(claim) is retained
    if retained:
        assert claim["verification"] == "unverified"
        assert claim["claimed_sender"] == override.get("from_handle", "term_worker")
        assert claim["claimed_pane"] == override.get("sender_pane_key", "pane_1")


def test_old_claim_is_retained_but_never_applies_to_latest(instruction_worker):
    env = instruction_worker
    queue(env)
    run(env)
    queue(env, instruction_id="i2", text="Proceed with analysis only", supersedes="i1")
    env.state["messages"] = [ack(env), ack(env, instruction_id="i2", version=1)]
    run(env)
    ledger = status(env)
    assert ledger["instructions"][0]["acknowledgement_claim"]["instruction_id"] == "i1"
    assert ledger["latest"]["acknowledgement"] is None
    assert ledger["latest"]["acknowledgement_claim"] is None
    env.state["messages"] += [ack(env, instruction_id="i2", version=2)]
    run(env)
    latest = status(env)["latest"]
    assert latest["acknowledgement_claim"]["version"] == 2
    assert latest["acknowledgement"] is None
    assert latest["acceptance"] == "unknown"


def test_timeout_and_interrupted_claim_are_not_resent(instruction_worker):
    env = instruction_worker
    queue(env)
    env.state["timeout"] = True
    run(env)
    run(env)
    assert status(env)["latest"]["status"] == "unknown"
    assert len(env.state["sends"]) == 1
    queue(env, instruction_id="i2", text="Remain stopped", supersedes="i1")
    with protocol.ledger(env.worker.pk) as (_, rows):
        rows[-1]["status"] = "processing"
    run(env)
    assert status(env)["latest"]["status"] == "unknown"
    assert len(env.state["sends"]) == 1


def test_urgent_instruction_and_claim_are_not_starved_by_uncertain_reply(
    instruction_worker,
):
    env = instruction_worker
    env.worker.args["_agent_replies"] = {
        "q": {"status": "processing", "answer": "old answer"}
    }
    env.worker.save(update_fields=["args"])
    queue(env)
    env.state["messages"] = [ack(env)]
    run(env)
    assert len(env.state["sends"]) == 1
    assert status(env)["latest"]["acknowledgement_claim"]["instruction_id"] == "i1"
    assert status(env)["latest"]["acknowledgement"] is None


def test_other_chat_cannot_steer_and_closed_worker_rejects_new_instruction(
    instruction_worker,
):
    env = instruction_worker
    other = async_to_sync(env.bot.main_session)(
        get_user_model().objects.create(username="other")
    )
    kit = FunctionToolkit(env.plugin._tools(), ToolContext(bot=env.bot, session=other))
    with pytest.raises(ValueError, match="owned by this chat"):
        kit.execute_tool(
            "ergo_orca_instruct",
            {
                "worker_id": str(env.worker.pk),
                "instruction_id": "foreign",
                "text": "Proceed",
                "supersedes": "",
            },
        )
    Worker.objects.filter(pk=env.worker.pk).update(status="completed")
    with pytest.raises(ValueError, match="no longer running"):
        queue(env)


def test_timeout_is_reconciled_by_durable_mail_without_duplicate_send(
    instruction_worker,
):
    env = instruction_worker
    queue(env)
    env.state["timeout"] = True
    run(env)
    args = env.state["sends"][0]
    env.state["messages"] = [
        {
            "id": "late_mail",
            "run_id": "run_1",
            "from_handle": "term_owner",
            "payload": args[-1],
            "body": "Human-readable instruction, not JSON",
            "read": 0,
            "delivered_at": None,
        }
    ]
    run(env)
    latest = status(env)["latest"]
    assert latest["status"] == "transport_queued"
    assert latest["message_id"] == "late_mail"
    assert latest["acknowledgement"] is None
    assert len(env.state["sends"]) == 1


def test_instruction_queued_during_final_check_is_unsent_before_release(
    instruction_worker, monkeypatch
):
    env = instruction_worker
    released = []
    env.shown["dispatch"]["status"] = "completed"

    def final_messages(*args):
        queue(env)
        return []

    def release(*args):
        assert status(env)["latest"]["status"] == "unsent"
        released.append(True)

    monkeypatch.setattr(env.plugin, "run_messages", final_messages)
    monkeypatch.setattr(env.plugin, "end_worker", release)
    assert run(env) == "completed"
    assert released == [True]
    assert env.state["sends"] == []
    assert status(env)["latest"]["acknowledgement"] is None
    with pytest.raises(ValueError, match="no longer running"):
        queue(env, instruction_id="i2", supersedes="i1")


@pytest.mark.parametrize(
    "content",
    [
        {"instructionAck": {"id": [], "version": 1, "nextAction": "Stop"}},
        {"instructionAck": []},
        ["not an acknowledgement"],
    ],
)
def test_malformed_ack_does_not_break_supervision(instruction_worker, content):
    env = instruction_worker
    queue(env)
    env.state["messages"] = [ack(env, body=json.dumps(content))]
    assert run(env) == "running"
    assert status(env)["latest"]["acknowledgement"] is None


def test_other_bot_in_same_session_cannot_be_steered(instruction_worker):
    env = instruction_worker
    Worker.objects.filter(pk=env.worker.pk).update(bot_name="other-bot")
    with pytest.raises(ValueError, match="owned by this chat"):
        queue(env)


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("dispatch", "status", "completed"),
        ("dispatch", "status", "failed"),
        ("dispatch", "status", "cancelled"),
        ("dispatch", "status", "abandoned"),
        ("worker", "state", "succeeded"),
        ("worker", "state", "failed"),
        ("worker", "state", "stopped"),
        ("worker", "state", "abandoned"),
        ("worker", "state", "released"),
        ("terminalResource", "releaseState", "requested"),
        ("terminalResource", "releaseState", "releasing"),
        ("terminalResource", "releaseState", "released"),
    ],
)
def test_preflight_observed_terminal_or_release_never_sends(
    instruction_worker, section, field, value
):
    env = instruction_worker
    queue(env)
    env.shown.setdefault(section, {})[field] = value
    ctx = runner.WorkerContext(env.bot, env.worker)
    protocol.deliver(ctx, env.plugin, env.handle)
    latest = status(env)["latest"]
    assert env.state["sends"] == []
    assert latest["status"] == "unsent"
    assert latest["error"]
    assert latest["acknowledgement"] is None
    env.worker.refresh_from_db()
    assert env.worker.args["_agent_mail_closed"]
    with pytest.raises(ValueError, match="no longer running"):
        queue(env, instruction_id="i2", supersedes="i1")


@pytest.mark.parametrize("closed", [False, True])
def test_local_inactive_or_closed_worker_never_sends(instruction_worker, closed):
    env = instruction_worker
    queue(env)
    if closed:
        runner.close_agent_mail(env.worker.pk, "Observed completion before release")
    else:
        Worker.objects.filter(pk=env.worker.pk).update(status="completed")
    protocol.deliver(runner.WorkerContext(env.bot, env.worker), env.plugin, env.handle)
    assert env.state["sends"] == []
    assert status(env)["latest"]["status"] == "unsent"
    with pytest.raises(ValueError, match="no longer running"):
        queue(env)


def test_preflight_failure_is_unsent_and_not_automatically_retried(
    instruction_worker, monkeypatch
):
    env = instruction_worker
    queue(env)
    original = env.plugin.cli_json

    def unavailable(args):
        if args[:2] == ["orchestration", "worker-show"]:
            raise subprocess.TimeoutExpired(args, 1)
        return original(args)

    monkeypatch.setattr(env.plugin, "cli_json", unavailable)
    ctx = runner.WorkerContext(env.bot, env.worker)
    protocol.deliver(ctx, env.plugin, env.handle)
    monkeypatch.setattr(env.plugin, "cli_json", original)
    protocol.deliver(ctx, env.plugin, env.handle)
    assert status(env)["latest"]["status"] == "unsent"
    assert env.state["sends"] == []


def test_watcher_failure_closes_mail_queued_during_check(
    instruction_worker, monkeypatch
):
    env = instruction_worker

    def failing_check(ctx, handle):
        queue(env)
        msg = "Watcher lost the worker before completion"
        raise RuntimeError(msg)

    monkeypatch.setattr(env.plugin.manager, "check", failing_check)
    assert run(env) == "failed"
    assert status(env)["latest"]["status"] == "unsent"
    assert env.state["sends"] == []
    env.worker.refresh_from_db()
    assert env.worker.args["_agent_mail_closed"]


def test_active_instruction_send_precedes_question_reply(
    instruction_worker, monkeypatch
):
    env = instruction_worker
    queue(env)
    env.worker.refresh_from_db()
    env.worker.args["_agent_replies"] = {
        "q": {"status": "queued", "answer": "Read-only work is authorized"}
    }
    env.worker.save(update_fields=["args"])
    order = []
    original = env.plugin.cli_json

    def cli(args):
        if args[:2] == ["orchestration", "send"]:
            order.append("instruction")
        return original(args)

    def reply(*args):
        order.append("reply")
        return "Answer queued"

    monkeypatch.setattr(env.plugin, "cli_json", cli)
    monkeypatch.setattr(env.plugin.manager, "reply", reply)
    assert run(env) == "running"
    assert order == ["instruction", "reply"]


def test_acknowledgement_claim_replay_is_recorded_once(instruction_worker):
    env = instruction_worker
    queue(env)
    env.state["messages"] = [ack(env)]
    run(env)
    first = status(env)["latest"]["acknowledgement_claim"]
    env.state["messages"].append(ack(env, action="Forged replacement next action"))
    run(env)
    latest = status(env)["latest"]
    assert latest["acknowledgement_claim"] == first
    assert latest["acknowledgement"] is None
    assert latest["acceptance"] == "unknown"


def test_historical_self_asserted_acknowledgement_is_downgraded(instruction_worker):
    env = instruction_worker
    queue(env)
    env.worker.refresh_from_db()
    row = env.worker.args[protocol.KEY][0]
    row.pop("acknowledgement_claim")
    row.pop("acceptance")
    row["acknowledgement"] = {
        "message_id": "old_ack",
        "instruction_id": "i1",
        "version": 1,
        "next_action": "Old unauthenticated next action",
    }
    env.worker.save(update_fields=["args"])
    latest = status(env)["latest"]
    assert latest["acknowledgement"] is None
    assert latest["acceptance"] == "unknown"
    claim = latest["acknowledgement_claim"]
    assert claim["verification"] == "unverified"
    assert claim["next_action"] == "Old unauthenticated next action"
    assert claim["claimed_sender"] is None
    assert claim["claimed_pane"] is None
    with protocol.ledger(env.worker.pk):
        pass
    env.worker.refresh_from_db()
    assert env.worker.args[protocol.KEY][0]["acknowledgement"] is None


def test_instruction_queued_during_active_step_preserves_immediate_wake(
    instruction_worker,
    monkeypatch,
    workers,  # noqa: F811
):
    env = instruction_worker
    workers.clear()

    def still_running(ctx, handle):
        queue(env)
        assert workers == []
        return agents.AgentCheck("running")

    monkeypatch.setattr(env.plugin.manager, "check", still_running)
    assert run(env) == "running"
    assert workers == [(str(env.worker.pk), 0.0)]
    assert status(env)["latest"]["status"] == "queued"
    assert env.state["sends"] == []


@pytest.mark.parametrize("version", [0, 2, "1", None])
def test_stale_or_wrong_version_claim_is_not_applied(instruction_worker, version):
    env = instruction_worker
    queue(env)
    env.state["messages"] = [ack(env, version=version)]
    assert run(env) == "running"
    latest = status(env)["latest"]
    assert latest["acknowledgement_claim"] is None
    assert latest["acknowledgement"] is None
    assert latest["acceptance"] == "unknown"


def test_authority_reference_is_scoped_and_idempotent(instruction_worker):
    from django_ergo.conversation.models import SessionMessage

    env = instruction_worker
    user = env.ctx.session.user
    message = SessionMessage.objects.create(
        session=env.ctx.session,
        role="user",
        sequence=1,
        author={
            "kind": "django_user",
            "ref": str(user.pk),
            "authenticated_by": "ergonaut_session",
        },
    )
    args = {
        "worker_id": str(env.worker.pk),
        "instruction_id": "authority-1",
        "text": "Continue within scope",
        "supersedes": "",
        "authority_message_id": str(message.pk),
    }
    first = json.loads(env.kit.execute_tool("ergo_orca_instruct", args))
    assert first["authority"]["authorization"] == "not_evaluated"
    assert json.loads(env.kit.execute_tool("ergo_orca_instruct", args)) == first
    with pytest.raises(ValueError, match="different content"):
        env.kit.execute_tool("ergo_orca_instruct", {**args, "authority_message_id": ""})
    assert run(env) == "running"
    payload = json.loads(env.state["sends"][0][-1])
    assert payload["ergoInstruction"]["authority"] == first["authority"]
    assert (
        "context only"
        in env.state["sends"][0][env.state["sends"][0].index("--body") + 1]
    )


def test_authority_reference_rejects_unverified_and_other_chat(instruction_worker):
    from django_ergo.conversation.models import SessionMessage

    env = instruction_worker
    user = env.ctx.session.user
    message = SessionMessage.objects.create(
        session=env.ctx.session, role="user", sequence=1
    )
    with pytest.raises(ValueError, match="authenticated user"):
        agents.authority_reference(env.ctx, str(message.pk))
    message.author = {
        "kind": "django_user",
        "ref": str(user.pk),
        "authenticated_by": "ergonaut_session",
    }
    message.provenance = {"kind": "forwarded"}
    message.save()
    with pytest.raises(ValueError, match="authenticated user"):
        agents.authority_reference(env.ctx, str(message.pk))
    other_user = get_user_model().objects.create(username="other-authority-owner")
    other = async_to_sync(env.bot.main_session)(other_user)
    message.session = other
    message.provenance = {}
    message.save()
    with pytest.raises(ValueError, match="authenticated user"):
        agents.authority_reference(env.ctx, str(message.pk))
    with pytest.raises(ValueError, match="Invalid"):
        agents.authority_reference(env.ctx, "not-a-uuid")


def test_orca_launch_passes_authority_reference_to_brief(
    instruction_worker, monkeypatch
):
    from django_ergo.conversation.models import SessionMessage

    env = instruction_worker
    message = SessionMessage.objects.create(
        session=env.ctx.session,
        role="user",
        sequence=1,
        author={
            "kind": "django_user",
            "ref": str(env.ctx.session.user_id),
            "authenticated_by": "ergonaut_session",
        },
    )
    calls = []
    monkeypatch.setattr(
        env.plugin,
        "dispatch",
        lambda *args: (
            calls.append(args) or ("task", "run", "mail", {"dispatchId": "dispatch"})
        ),
    )
    spec = agents.AgentSpec(
        "Do work", "site", "codex", title="Work", authority_message_id=str(message.pk)
    )
    env.plugin._launch_agent(env.ctx, spec, "site", None)
    assert str(message.pk) in calls[0][1]
    assert "does not grant authorization" in calls[0][1]


def test_launch_supersedes_only_this_chats_worker(instruction_worker, monkeypatch):
    env = instruction_worker
    calls = []
    monkeypatch.setattr(
        env.plugin,
        "dispatch",
        lambda *args: (
            calls.append(args) or ("task", "run", "mail", {"dispatchId": "dispatch"})
        ),
    )
    spec = agents.AgentSpec(
        "Follow up",
        "site",
        "codex",
        title="Work",
        supersedes_worker_id=str(env.worker.pk),
    )
    env.plugin._launch_agent(env.ctx, spec, "site", None)
    assert str(env.worker.pk) in calls[0][1]
    assert "does not stop" in calls[0][1]
    spec.supersedes_worker_id = "00000000-0000-0000-0000-000000000000"
    with pytest.raises(ValueError, match="Superseded worker"):
        env.plugin._launch_agent(env.ctx, spec, "site", None)
    assert len(calls) == 1


def test_authority_reference_rejects_missing_and_other_author(instruction_worker):
    from django_ergo.conversation.models import SessionMessage

    env = instruction_worker
    with pytest.raises(ValueError, match="authenticated user"):
        agents.authority_reference(env.ctx, "00000000-0000-0000-0000-000000000000")
    message = SessionMessage.objects.create(
        session=env.ctx.session,
        role="user",
        sequence=1,
        author={
            "kind": "django_user",
            "ref": "another-user",
            "authenticated_by": "ergonaut_session",
        },
    )
    with pytest.raises(ValueError, match="authenticated user"):
        agents.authority_reference(env.ctx, str(message.pk))


def test_queued_unread_past_threshold_surfaces_in_status_and_progress_without_chat_noise(
    instruction_worker,
):
    from datetime import timedelta

    from django.utils import timezone

    env = instruction_worker
    env.worker.state = {**(env.worker.state or {}), "activity": {}}
    env.worker.save(update_fields=["state"])
    queue(env, instruction_id="i1", text="Stop and report")
    run(env)
    with protocol.ledger(env.worker.pk) as (_, rows):
        rows[-1]["created_at"] = (timezone.now() - timedelta(minutes=31)).isoformat()

    snap = status(env)
    assert snap["latest"]["unread"] is True
    assert snap["latest"]["transport_observation"] == "queued"
    assert snap["latest"]["unread_alert"]["reasons"] == ["past_threshold"]
    assert len(snap["unread_alerts"]) == 1

    assert run(env) == "running"
    env.worker.refresh_from_db()
    assert "unread instruction v1 (queued" in env.worker.progress
    assert len(env.worker.state["activity"]["unread_instructions"]) == 1
    assert not ThreadMessage.objects.filter(
        metadata__worker=str(env.worker.pk)
    ).exists()

    # Once the worker acknowledges, the alert clears from both status and liveness.
    env.state["messages"] = [ack(env, instruction_id="i1", version=1)]
    assert run(env) == "running"
    env.worker.refresh_from_db()
    snap = status(env)
    assert snap["unread_alerts"] == []
    assert snap["latest"]["unread"] is False
    assert snap["latest"]["unread_alert"] is None
    assert "unread instruction" not in env.worker.progress
    assert "unread_instructions" not in env.worker.state["activity"]


def test_idle_or_finished_worker_surfaces_unread_instruction_without_chat_noise(
    instruction_worker, monkeypatch
):
    env = instruction_worker
    queue(env, instruction_id="i1", text="Report findings before stopping")
    run(env)
    # Idle worker (even below threshold): observation=idle and screen=done.
    env.worker.state = {
        **(env.worker.state or {}),
        "activity": {},
        "screen": {"state": "done"},
    }
    env.worker.save(update_fields=["state"])
    env.shown["observation"] = {"status": "idle"}

    snap = status(env)
    assert snap["latest"]["unread"] is True
    assert snap["latest"]["unread_alert"]["reasons"] == ["worker_idle"]
    assert "screen:done" in snap["latest"]["unread_alert"]["worker_states"]

    assert run(env) == "running"
    env.worker.refresh_from_db()
    assert "unread instruction v1" in env.worker.progress
    assert "unread_instructions" in env.worker.state["activity"]
    assert not ThreadMessage.objects.filter(
        metadata__worker=str(env.worker.pk)
    ).exists()

    # Finished worker (worker_done received while instruction still queued/unread).
    monkeypatch.setattr(env.plugin, "end_worker", lambda *a, **kw: "closed")
    env.shown["dispatch"]["status"] = "completed"
    env.state["messages"] = [
        {
            "id": "done_1",
            "run_id": "run_1",
            "type": "worker_done",
            "sequence": 10,
            "subject": "Done",
            "body": "Completed main task.",
            "payload": json.dumps(
                {
                    "taskId": "task_1",
                    "dispatchId": "ctx_1",
                    "outcome": "succeeded",
                    "work_disposition": "completed",
                }
            ),
        }
    ]
    assert run(env) == "completed"
    env.worker.refresh_from_db()
    assert env.worker.result["unread_instructions"][0]["instruction_id"] == "i1"
    rendered = runner.result_for_chat(env.worker.result)
    assert rendered.index('"unread_instructions"') < rendered.index('"report"')
    assert "unread instruction v1" in env.worker.progress
    assert "worker_finished" in status(env)["unread_alerts"][0]["reasons"]


def test_not_observed_instruction_past_threshold_surfaces_alert(
    instruction_worker, monkeypatch
):
    from datetime import timedelta

    from django.utils import timezone

    env = instruction_worker
    queue(env, instruction_id="i1", text="Check status")
    env.state["timeout"] = True
    notices = []
    monkeypatch.setattr(
        runner.WorkerContext, "tell", lambda self, text: notices.append(text)
    )
    run(env)
    with protocol.ledger(env.worker.pk) as (_, rows):
        rows[-1]["created_at"] = (timezone.now() - timedelta(minutes=10)).isoformat()

    snap = status(env)
    assert snap["latest"]["status"] == "unknown"
    assert snap["latest"]["transport_observation"] == "not_observed"
    assert snap["latest"]["unread"] is True
    assert snap["unread_alerts"][0]["transport_observation"] == "not_observed"
    assert snap["unread_alerts"][0]["reasons"] == ["past_threshold"]


def test_several_unread_instructions_mark_older_superseded_and_map_acks(
    instruction_worker,
):
    env = instruction_worker
    queue(env, instruction_id="i1", text="First instruction", priority="urgent")
    run(env)
    i1_args = env.state["sends"][0]
    assert status(env)["latest"]["status"] == "transport_queued"

    # Supersede unread i1 with i2, then supersede queued i2 with i3.
    queue(
        env,
        instruction_id="i2",
        text="Second instruction",
        supersedes="i1",
        priority="urgent",
    )
    queue(
        env,
        instruction_id="i3",
        text="Third instruction",
        supersedes="i2",
        priority="urgent",
    )
    assert run(env) == "running"

    # Only i1 (before supersession) and i3 (newest) were sent; i2 was never sent.
    assert len(env.state["sends"]) == 2
    sent_ids = [json.loads(s[-1])["ergoInstruction"]["id"] for s in env.state["sends"]]
    assert sent_ids == ["i1", "i3"]

    snap = status(env)
    r1, r2, r3 = snap["instructions"]
    assert r1["status"] == "superseded"
    assert r1["superseded_by"] == "i2"
    assert r1["unread"] is False
    assert r1["text"] == "First instruction"
    assert r2["status"] == "unsent"
    assert r2["superseded_by"] == "i3"
    assert r2["text"] == "Second instruction"
    assert r3["status"] == "transport_queued"
    assert r3["text"] == "Third instruction"

    # Reconciling i1's transport row and acks maps each ack to its exact (id, version)
    # without clobbering i1's superseded status or accepting bool version=True.
    env.state["messages"] = [
        {
            "id": "msg_i1",
            "run_id": "run_1",
            "from_handle": "term_owner",
            "payload": i1_args[-1],
            "read": 0,
            "delivered_at": None,
        },
        ack(env, instruction_id="i1", version=1, action="Acked old v1"),
        ack(env, instruction_id="i3", version=True, action="Forged bool version"),
        ack(env, instruction_id="i3", version=3, action="Apply only latest v3"),
    ]
    run(env)
    snap = status(env)
    r1, r2, r3 = snap["instructions"]
    assert r1["status"] == "superseded"
    assert r1["acknowledgement_claim"]["instruction_id"] == "i1"
    assert r1["acknowledgement_claim"]["version"] == 1
    assert r1["acknowledgement_claim"]["verification"] == "unverified"
    assert r3["acknowledgement_claim"]["instruction_id"] == "i3"
    assert r3["acknowledgement_claim"]["version"] == 3
    assert r3["acknowledgement_claim"]["verification"] == "unverified"
    assert r3["acknowledgement"] is None
    assert r3["acceptance"] == "unknown"
    assert [
        (c["instruction_id"], c["version"], c["verification"])
        for c in snap["acknowledgement_claims"]
    ] == [
        ("i1", 1, "unverified"),
        ("i3", 3, "unverified"),
    ]


def test_duplicate_urgent_copy_while_pending_unacked_is_refused(instruction_worker):
    env = instruction_worker
    first = queue(
        env,
        instruction_id="u1",
        text="Stop before touching prod",
        supersedes="",
        priority="urgent",
    )
    assert (
        queue(
            env,
            instruction_id="u1",
            text="Stop before touching prod",
            supersedes="",
            priority="urgent",
        )
        == first
    )
    run(env)
    assert len(env.state["sends"]) == 1

    # New instruction_id with identical urgent text while u1 is unacked is refused.
    with pytest.raises(ValueError, match="Duplicate urgent instruction"):
        queue(
            env,
            instruction_id="u2",
            text="  Stop before touching prod  ",
            supersedes="u1",
            priority="urgent",
        )
    assert len(env.state["sends"]) == 1
    assert len(status(env)["instructions"]) == 1

    # Distinct instruction text is still allowed via explicit supersedes chain.
    u2 = queue(
        env,
        instruction_id="u2",
        text="Stop before touching prod and summarize diff",
        supersedes="u1",
        priority="urgent",
    )
    assert u2["version"] == 2
    run(env)
    assert len(env.state["sends"]) == 2


@pytest.mark.parametrize("priority", ["urgent", "normal"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_duplicate_copy_after_an_uncertain_send_is_refused(
    instruction_worker, interrupted, priority
):
    env = instruction_worker
    first = {"instruction_id": "u1", "text": "Stop now", "priority": priority}
    queue(env, **first)
    if interrupted:
        with protocol.ledger(env.worker.pk) as (_, rows):
            rows[-1]["status"] = "processing"  # the process died mid-send
    else:
        env.state["timeout"] = True
    run(env)
    env.state["timeout"] = False
    assert status(env)["latest"]["status"] == "unknown"
    sent = len(env.state["sends"])

    # Retrying the same id returns that row; a new id with the same content is refused.
    assert queue(env, **first)["status"] == "unknown"
    with pytest.raises(ValueError, match=f"Duplicate {priority} instruction"):
        queue(env, **{**first, "instruction_id": "u2"}, supersedes="u1")
    run(env)
    assert len(env.state["sends"]) == sent
    assert len(status(env)["instructions"]) == 1

    # Changed text is a distinct instruction, and may be changed back.
    queue(env, "u2", "Stop and report", supersedes="u1", priority=priority)
    run(env)
    queue(env, "u3", "Stop now", supersedes="u2", priority=priority)
    run(env)
    assert len(env.state["sends"]) == sent + 2


def test_no_automatic_superseding_without_valid_supersedes_chain(instruction_worker):
    env = instruction_worker
    queue(env, instruction_id="i1", text="First", priority="normal")
    run(env)
    # Simulate an unchained second row (no valid supersedes / superseded_by link).
    with protocol.ledger(env.worker.pk) as (_, rows):
        rows.append(
            {
                "schema_version": 1,
                "id": "i2",
                "version": 2,
                "supersedes": "",
                "priority": "normal",
                "authority": None,
                "text": "Second unchained",
                "status": "transport_queued",
                "created_at": rows[0]["created_at"],
                "acknowledgement": None,
                "acknowledgement_claim": None,
                "acceptance": "unknown",
            }
        )
    run(env)
    snap = status(env)
    assert [r["id"] for r in snap["instructions"]] == ["i1", "i2"]
    assert [r["status"] for r in snap["instructions"]] == [
        "transport_queued",
        "transport_queued",
    ]
