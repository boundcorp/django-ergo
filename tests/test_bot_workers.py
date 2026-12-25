from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model

from tests.coding_subscriptions import CODEX_ONLY
from tests.coding_subscriptions import CONFIG
from tests.coding_subscriptions import admitted_launch
from tests.coding_subscriptions import subscribe
from tests.test_bots import make_bot
from tests.test_bots import say


@pytest.fixture(autouse=True)
def _legacy_orca_worker_fixtures_have_healthy_logins(monkeypatch):
    """Existing lifecycle fixtures omit ergo-bots' separate login table."""
    monkeypatch.setattr(
        "django_ergo.bots.routing.coding_login_error", lambda _store: ""
    )


class _OmpPlugin:
    """verify_omp_model's collaborators: the terminal tail and omp's session log."""

    def __init__(self, tail=(), models=(), fallback=False):
        self.tail = list(tail)
        self.used = {"models": list(models), "fallback": fallback}
        self.stopped = []

    def cli_json(self, args):
        assert args[:2] == ["terminal", "read"]
        return {"terminal": {"tail": self.tail}}

    def omp_session_models(self, _handle):
        return self.used

    def end_worker(self, dispatch, status, handle=None):
        self.stopped.append((dispatch, status))


GROK_HEADER = "\x1b[2m╭── π / ◑ Grok 4.7 🙈 / 📁 …vbox / ⑂ main *3 ?1 ──9%──┃──500K──╮"
SHOWN = {"worker": {"agent_terminal_handle": "terminal_1"}}


def _omp_ctx():
    return SimpleNamespace(state={"dispatch_receipt": {"launch_model": None}})


def _omp_handle(model, launched_at=None):
    import time

    return {
        "dispatch": "dispatch_1",
        "selected_model": model,
        "path": "/w",
        "launched_at": time.time() if launched_at is None else launched_at,
    }


def test_omp_launch_guard_stops_quarantined_model():
    from django_ergo.plugins.orca import OrcaPlugin

    plugin = _OmpPlugin(tail=["Kimi K3"])
    ctx = _omp_ctx()
    with pytest.raises(RuntimeError, match="kimi k3 instead of selected"):
        OrcaPlugin.verify_omp_model(
            plugin, ctx, _omp_handle("anthropic/claude-sonnet-5-5"), SHOWN
        )
    assert plugin.stopped == [("dispatch_1", "running")]
    assert ctx.state["dispatch_receipt"]["launch_model"] == "kimi k3"


def test_omp_launch_guard_proves_provider_from_the_session_log():
    from django_ergo.plugins.orca import OrcaPlugin

    # The brief mentions the incident; the session log is what counts.
    plugin = _OmpPlugin(
        tail=[GROK_HEADER, "Kimi K3 fell back last time"],
        models=["xai-oauth/grok-4.7"],
    )
    ctx = _omp_ctx()
    OrcaPlugin.verify_omp_model(
        plugin, ctx, _omp_handle("xai-oauth/grok-4.7:high"), SHOWN
    )
    assert plugin.stopped == []
    receipt = ctx.state["dispatch_receipt"]
    assert receipt["launch_model"] == "xai-oauth/grok-4.7"
    assert receipt["launch_model_provenance"] == "omp session log"


@pytest.mark.parametrize(
    ("models", "fallback", "observed"),
    [
        # Same display name ("Claude Sonnet 5.5") in the header, another provider.
        (
            ["github-copilot/claude-sonnet-5-5"],
            False,
            "github-copilot/claude-sonnet-5-5",
        ),
        (
            ["anthropic/claude-sonnet-5-5", "fireworks/kimi-k3"],
            False,
            "fireworks/kimi-k3",
        ),
        (["anthropic/claude-sonnet-5-5"], True, "a fallback for"),
    ],
)
def test_omp_launch_guard_stops_another_provider_with_the_same_display_name(
    models, fallback, observed
):
    from django_ergo.plugins.orca import OrcaPlugin

    header = GROK_HEADER.replace("Grok 4.7 🙈", "Claude Sonnet 5.5")
    plugin = _OmpPlugin(tail=[header], models=models, fallback=fallback)
    with pytest.raises(RuntimeError, match=observed):
        OrcaPlugin.verify_omp_model(
            plugin, _omp_ctx(), _omp_handle("anthropic/claude-sonnet-5-5"), SHOWN
        )
    assert plugin.stopped == [("dispatch_1", "running")]


def test_omp_launch_guard_stops_a_kimi_header():
    from django_ergo.plugins.orca import OrcaPlugin

    plugin = _OmpPlugin(tail=[GROK_HEADER.replace("Grok 4.7", "Kimi K3")])
    ctx = _omp_ctx()
    with pytest.raises(RuntimeError, match="kimi k3 instead of selected"):
        OrcaPlugin.verify_omp_model(
            plugin, ctx, _omp_handle("xai-oauth/grok-4.7"), SHOWN
        )
    assert plugin.stopped == [("dispatch_1", "running")]
    assert ctx.state["dispatch_receipt"]["launch_model"] == "kimi k3"


def test_omp_launch_guard_header_alone_is_not_proof():
    import time

    from django_ergo.plugins.orca import OMP_MODEL_PROOF_SECONDS
    from django_ergo.plugins.orca import OrcaPlugin

    plugin = _OmpPlugin(tail=[GROK_HEADER])
    ctx = _omp_ctx()
    OrcaPlugin.verify_omp_model(plugin, ctx, _omp_handle("xai-oauth/grok-4.7"), SHOWN)
    assert plugin.stopped == []
    assert ctx.state["dispatch_receipt"]["launch_model"] is None
    late = _omp_handle("xai-oauth/grok-4.7", time.time() - OMP_MODEL_PROOF_SECONDS - 1)
    with pytest.raises(RuntimeError, match="did not record its provider/model"):
        OrcaPlugin.verify_omp_model(plugin, ctx, late, SHOWN)
    assert plugin.stopped == [("dispatch_1", "running")]


def test_omp_launch_guard_keeps_header_checks_for_workers_launched_before_it():
    from django_ergo.plugins.orca import OrcaPlugin

    # A worker started by the previous release: no launched_at, so its session
    # log can't be told apart from earlier runs in the worktree.
    plugin = _OmpPlugin(tail=[GROK_HEADER], models=["fireworks/kimi-k3"])
    plugin.omp_session_models = lambda handle: OrcaPlugin.omp_session_models(
        plugin, handle
    )
    ctx = _omp_ctx()
    handle = {"dispatch": "dispatch_1", "selected_model": "xai-oauth/grok-4.7"}
    handle["path"] = "/w"
    for _ in range(3):
        OrcaPlugin.verify_omp_model(plugin, ctx, handle, SHOWN)
    assert plugin.stopped == []


def test_omp_launch_guard_fails_closed_for_old_handles_without_model_status():
    from django_ergo.plugins.orca import OrcaPlugin

    plugin = _OmpPlugin()
    ctx = _omp_ctx()
    handle = {"dispatch": "dispatch_1", "selected_model": "anthropic/claude-sonnet-5-5"}
    OrcaPlugin.verify_omp_model(plugin, ctx, handle, SHOWN)
    with pytest.raises(RuntimeError, match="did not record its provider/model"):
        OrcaPlugin.verify_omp_model(plugin, ctx, handle, SHOWN)
    assert plugin.stopped == [("dispatch_1", "running")]


TOOLS = """
from django_ergo.bots import bot_task, bot_tool


@bot_task
def watch(ctx, target: str, polls: int = 2):
    seen = ctx.state.get("seen", 0) + 1
    ctx.state["seen"] = seen
    ctx.progress(f"checked {target} {seen} times")
    if seen < polls:
        return ctx.again(5, progress=f"waiting on {target}")
    return {"target": target, "checks": seen}


@bot_task(requires_approval=True)
def launch(target: str):
    return target


@bot_task
def open_pr():
    return {"pr": "https://github.com/boundcorp/django-ergo/pull/12", "status": "done"}


@bot_task
def explode(ctx):
    ctx.state["reached"] = "build"
    raise RuntimeError("the build broke")


@bot_tool
def pantry_count(item: str) -> int:
    return 4
"""

YAML = """
    name: kitchen
    tools: [tools/pantry.py]
"""

STEPS: list[tuple[str, float]] = []


def record_step(worker_id, delay):
    """A WORKER_RUNNER for tests: run steps by hand."""
    STEPS.append((worker_id, delay))


@pytest.fixture
def workers(settings):
    from django.conf import settings as django_settings

    STEPS.clear()
    settings.DJANGO_ERGO = {
        **getattr(django_settings, "DJANGO_ERGO", {}),
        "WORKER_RUNNER": "tests.test_bot_workers.record_step",
        "THREAD_MESSAGE_RUNNER": "tests.test_bots.record_message",
    }
    return STEPS


@pytest.mark.django_db(transaction=True)
def test_a_polling_worker_reports_back_to_its_thread(tmp_path, workers):
    from django_ergo.bots import workers as w
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import Worker

    bot, _ = make_bot(tmp_path, yaml_text=YAML, tools=TOOLS)
    user = get_user_model().objects.create(username="w")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)

    worker = ctx.workers.start(
        "watch", title="Watch the deploy", target="deploy", polls=3
    )
    assert (worker.function, worker.status) == ("task:watch", "queued")
    assert workers == [(str(worker.pk), 0)]

    assert w.run(str(worker.pk), bot.registry) == "running"
    worker.refresh_from_db()
    assert (worker.state, worker.progress, worker.polls) == (
        {"seen": 1},
        "waiting on deploy",
        1,
    )
    assert workers[-1] == (str(worker.pk), 5)
    assert w.run(str(worker.pk), bot.registry) == "running"
    assert w.run(str(worker.pk), bot.registry) == "completed"
    worker.refresh_from_db()
    assert worker.result == {"target": "deploy", "checks": 3}

    # The result comes back to the chat as a message, which starts a follow-up turn.
    message = ThreadMessage.objects.get(metadata__worker=str(worker.pk))
    assert message.recipient_session_id == session.pk
    assert '"checks": 3' in message.text
    from django_ergo.bots.messaging import turn_text

    assert message.sender_session_id is None
    assert message.metadata["message_author"] == {
        "kind": "system",
        "ref": f"worker:{worker.pk}",
        "display_name": "Worker: Watch the deploy",
    }
    assert message.metadata["message_provenance"] == {"kind": "event"}
    assert "automated notification, not a message from the user" in turn_text(message)
    assert turn_text(message).endswith("\n\n" + message.text)

    # Finished workers don't run again.
    assert w.run(str(worker.pk), bot.registry) == "completed"
    assert Worker.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_worker_updates_are_events_not_human_messages(tmp_path, workers):
    from django_ergo.bots.messaging import turn_text
    from django_ergo.bots.tools import ToolContext
    from django_ergo.bots.workers import WorkerContext
    from django_ergo.conversation.models import ThreadMessage

    bot, _ = make_bot(tmp_path, yaml_text=YAML, tools=TOOLS)
    user = get_user_model().objects.create(username="worker-update")
    session = async_to_sync(bot.main_session)(user)
    worker = ToolContext(bot=bot, session=session, user=user).workers.start(
        "watch", title="Deploy", target="site"
    )
    WorkerContext(bot, worker).tell("The agent needs a deployment decision.")

    message = ThreadMessage.objects.get(metadata__worker=str(worker.pk))
    assert message.sender_session_id is None
    assert message.metadata["update"] is True
    assert message.metadata["message_author"] == {
        "kind": "system",
        "ref": f"worker:{worker.pk}",
        "display_name": "Worker: Deploy",
    }
    assert message.metadata["message_provenance"] == {"kind": "event"}
    assert "automated notification, not a message from the user" in turn_text(message)
    assert turn_text(message).endswith("\n\nThe agent needs a deployment decision.")


@pytest.mark.django_db(transaction=True)
def test_a_worker_s_pull_requests_are_recorded_in_its_chat(tmp_path, workers):
    from django_ergo.bots import workers as w
    from django_ergo.bots.tools import ToolContext

    bot, _ = make_bot(tmp_path, yaml_text=YAML, tools=TOOLS)
    user = get_user_model().objects.create(username="w")
    session = async_to_sync(bot.main_session)(user)
    worker = ToolContext(bot=bot, session=session, user=user).workers.start(
        "open_pr", title="Open the PR"
    )
    assert w.run(str(worker.pk), bot.registry) == "completed"
    [pr] = session.attachments.filter(metadata__link="github_pr")
    assert (pr.url, pr.metadata["number"]) == (
        "https://github.com/boundcorp/django-ergo/pull/12",
        12,
    )


@pytest.mark.django_db(transaction=True)
def test_failed_and_cancelled_workers(tmp_path, workers):
    from django_ergo.bots import workers as w
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.models import ThreadMessage

    bot, _ = make_bot(tmp_path, yaml_text=YAML, tools=TOOLS)
    user = get_user_model().objects.create(username="w2")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)

    broken = ctx.workers.start("explode", title="Build")
    assert w.run(str(broken.pk), bot.registry) == "failed"
    broken.refresh_from_db()
    assert "the build broke" in broken.error
    assert broken.state["reached"] == "build"  # a failed step keeps its state
    assert (
        "failed: RuntimeError: the build broke"
        in ThreadMessage.objects.get(metadata__worker=str(broken.pk)).text
    )
    failed = ThreadMessage.objects.get(metadata__worker=str(broken.pk))
    assert failed.metadata["message_author"] == {
        "kind": "system",
        "ref": f"worker:{broken.pk}",
        "display_name": "Worker: Build",
    }
    assert failed.metadata["message_provenance"] == {"kind": "event"}

    quiet = ctx.workers.start("watch", title="Watch", notify=False, target="x", polls=5)
    w.run(str(quiet.pk), bot.registry)
    assert w.cancel(quiet).startswith("Cancelling")
    assert w.run(str(quiet.pk), bot.registry) == "cancelled"
    assert not ThreadMessage.objects.filter(metadata__worker=str(quiet.pk)).exists()

    with pytest.raises(LookupError, match="no task 'nope'"):
        ctx.workers.start("nope")
    with pytest.raises(TypeError):
        ctx.workers.start("watch", target=object())


@pytest.mark.django_db(transaction=True)
def test_the_workers_skill_lists_starts_and_cancels(tmp_path, workers):
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.adapters import ClaudeToolAdapter

    bot, engine = make_bot(tmp_path, say("ok"), yaml_text=YAML, tools=TOOLS)
    user = get_user_model().objects.create(username="w3")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    skill = next(d for d in bot.skill_defs if d.name == "workers")
    assert skill.always
    kit = skill.toolkits(ctx)[0]

    schema = next(
        s
        for s in kit.get_tools_schema(ClaudeToolAdapter())
        if s["name"] == "ergo_worker_start"
    )
    assert "launch" not in schema["input_schema"]["properties"]["task"]["enum"]
    with pytest.raises(ValueError, match="can't be started here"):
        kit.execute_tool(
            "ergo_worker_start",
            {"task": "launch", "title": "x", "args": {"target": "y"}},
        )
    started = json.loads(
        kit.execute_tool(
            "ergo_worker_start",
            {"task": "watch", "title": "Watch it", "args": {"target": "site"}},
        )
    )
    assert (started["title"], started["status"]) == ("Watch it", "queued")
    listed = json.loads(kit.execute_tool("ergo_worker_list", {"active_only": True}))
    assert [x["id"] for x in listed] == [started["id"]]
    assert kit.execute_tool(
        "ergo_worker_cancel", {"worker_id": started["id"]}
    ).startswith("Cancelling")
    with pytest.raises(ValueError, match="No worker"):
        kit.execute_tool(
            "ergo_worker_cancel", {"worker_id": "00000000-0000-0000-0000-000000000000"}
        )


def test_orca_reply_keeps_run_ownership_when_chat_moves_and_does_not_replay(
    monkeypatch,
):
    import subprocess
    from types import SimpleNamespace

    from django_ergo.plugins.orca import OrcaAgents
    from django_ergo.plugins.orca import OrcaError

    answered = {}
    attempts = []

    def reply(argv):
        attempts.append(argv)
        run = argv[argv.index("--run") + 1]
        sender = argv[argv.index("--from") + 1]
        question = argv[argv.index("--id") + 1]
        if (run, sender) not in {("run_1", "term_owner_1"), ("run_2", "term_owner_2")}:
            message = "consumer_fenced"
            raise OrcaError(message)
        if question != f"question_{run[-1]}":
            message = "question_not_found"
            raise OrcaError(message)
        answered.setdefault(question, argv[argv.index("--body") + 1])
        return {"question": {"status": "answered"}}

    plugin = SimpleNamespace(
        environment="test",
        approve_changes=False,
        poll_seconds=1,
        config={},
        scoped_repositories=None,
        cli_json=reply,
    )
    manager = OrcaAgents(plugin)
    ctx = SimpleNamespace(
        session=SimpleNamespace(
            metadata={"orca": {"test": {"mailbox": "term_owner_2", "run": "run_2"}}}
        )
    )
    older = {"run": "run_1", "mailbox": "term_owner_1", "dispatch": "dispatch_1"}
    newer = {"run": "run_2", "mailbox": "term_owner_2", "dispatch": "dispatch_2"}
    manager.reply(ctx, older, "question_1", "Keep old artifacts")
    manager.reply(ctx, newer, "question_2", "Proceed")
    assert answered == {"question_1": "Keep old artifacts", "question_2": "Proceed"}

    # Legacy handles may use a matching chat mailbox, never another run's.
    with pytest.raises(OrcaError, match="Reconcile"):
        manager.reply(ctx, {"run": "run_1"}, "question_1", "Again")
    assert len(attempts) == 2

    # The backend remains authoritative if a saved owner has been fenced.
    with pytest.raises(OrcaError, match=r"consumer_fenced.*Reconcile"):
        manager.reply(ctx, {**older, "mailbox": "term_fenced"}, "question_1", "Again")
    assert answered["question_1"] == "Keep old artifacts"

    def timeout(argv):
        attempts.append(argv)
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(plugin, "cli_json", timeout)
    before = len(attempts)
    with pytest.raises(OrcaError, match="delivery is unknown"):
        manager.reply(ctx, newer, "question_2", "Again")
    assert len(attempts) == before + 1


@pytest.mark.django_db(transaction=True)
def test_orca_start_worker_watches_the_dispatch_and_reports_back(  # noqa: PLR0915
    tmp_path, workers, monkeypatch
):
    import subprocess

    from django_ergo.bots import workers as w
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.models import ThreadMessage
    from tests.test_bot_plugins import orca_bot

    # ChatGPT for automatic picks; a worker-only xai-oauth subscription (no
    # native CLI of its own) backs the omp pin below. Claude and OpenAI
    # subscriptions run only on their native CLIs, never through omp.
    subscribe(
        monkeypatch,
        {
            "providers": {
                **CONFIG["providers"],
                "xai-oauth": {
                    "type": "omp",
                    "transport": "cli",
                    "account": "xai-oauth",
                },
            },
            "agents": CODEX_ONLY["agents"],
        },
    )
    import time

    from django_ergo.conversation.models import UsageSync

    monkeypatch.setattr(
        "django_ergo.bots.providers.shutil.which", lambda name: f"/usr/bin/{name}"
    )
    # omp's own login health is its account's latest usage report.
    UsageSync.objects.create(
        pk=1, accounts={"xai-oauth": {"error": "", "fetched_at": time.time()}}
    )
    bot, _, plugin = orca_bot(tmp_path)
    calls = []
    state = {"status": "dispatched", "inbox": []}

    fixed = {
        ("terminal", "create"): {"terminal": {"handle": "term_mail"}},
        ("orchestration", "run-create"): {"run": {"id": "run_1"}},
        ("worktree", "show"): {
            "worktree": {"id": "repo::/home/dev/p/site", "path": "/home/dev/p/site"}
        },
        ("orchestration", "task-create"): {"task": {"id": "task_1"}},
        ("orchestration", "worker-start"): {"dispatchId": "ctx_1", "taskId": "task_1"},
        ("terminal", "send"): {"send": {"accepted": True}},
        ("terminal", "show"): {"terminal": {"connected": True, "paneRuntimeId": 7}},
        ("terminal", "read"): {"terminal": {"tail": ["Working", "> "]}},
        ("orchestration", "reply"): {"sent": True},
        ("orchestration", "worker-release"): {"released": True},
    }

    def respond(args):
        command = tuple(args[1:3])
        if command == ("orchestration", "task-list"):
            create = next(
                c for c in reversed(calls) if c[1:3] == ["orchestration", "task-create"]
            )
            return {
                "tasks": [{"id": "task_1", "spec": create[create.index("--spec") + 1]}]
            }
        if command == ("orchestration", "worker-show"):
            return {
                "dispatch": {"status": state["status"]},
                "worker": {"state": "running", "agent_terminal_handle": "term_agent"},
                "observation": {"status": "alive"},
            }
        if command == ("orchestration", "inbox"):
            return {"messages": state["inbox"]}
        if command == ("orchestration", "worker-read"):
            return state.get("output") or {"terminal": {"tail": []}}
        return fixed[command]

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"ok": True, "result": respond(argv)}), stderr=""
        )

    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", fake_run)
    user = get_user_model().objects.create(username="orc")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    assert "orca_start_worker" in [t.name for t in plugin._tools()]
    assert next(
        t for t in plugin._tools() if t.name == "orca_start_worker"
    ).requires_approval

    started = plugin.start_worker(
        ctx,
        "Fix the footer.\nAcceptance: tests pass.",
        "path:/home/dev/p/site",
        title="Fix footer",
    )
    assert started["orca"] == {
        "run": "run_1",
        "task": "task_1",
        "dispatch": "ctx_1",
        "worktree": "id:repo::/home/dev/p/site",
    }
    worker_start = next(c for c in calls if c[1:3] == ["orchestration", "worker-start"])
    assert worker_start[worker_start.index("--from") + 1] == "term_mail"
    assert (
        worker_start[worker_start.index("--worktree") + 1]
        == "id:repo::/home/dev/p/site"
    )
    session.refresh_from_db()
    assert session.metadata["orca"]["devbox"] == {
        "mailbox": "term_mail",
        "run": "run_1",
    }

    # A second worker in the same chat reuses its mailbox and Run. It works
    # in its own worktree: a running writer fences its worktree.
    plugin.start_worker(ctx, "Another task", "id:repo-2::/home/dev/p/site")
    assert sum(c[1:3] == ["terminal", "create"] for c in calls) == 1

    # omp takes its model from the worktree, not from Orca's --model.
    pinned = []
    monkeypatch.setattr(
        type(plugin),
        "push",
        lambda self, root, folder, name, data: pinned.append(
            (root, folder, name, data)
        ),
    )
    # omp never runs a Claude or OpenAI subscription, before any Orca effect.
    before_refusal = list(calls)
    for refused in ("anthropic/claude-sonnet-5-5", "openai-codex/gpt-5.3-codex"):
        with pytest.raises(ValueError, match="native CLI"):
            plugin.start_worker(
                ctx,
                "Omp task",
                "id:repo-3::/home/dev/p/site",
                agent="omp",
                model=refused,
                effort="high",
            )
    assert calls == before_refusal
    plugin.start_worker(
        ctx,
        "Omp task",
        "id:repo-3::/home/dev/p/site",
        agent="omp",
        model="xai-oauth/grok-4.7",
        effort="high",
    )
    omp_start = [c for c in calls if c[1:3] == ["orchestration", "worker-start"]][-1]
    assert "--model" not in omp_start and "--effort" not in omp_start
    assert pinned == [
        (
            "/home/dev/p/site",
            ".omp",
            "config.yml",
            b"retry:\n  modelFallback: false\nprewalk:\n  enabled: false\nadvisor:\n  enabled: false\nmodelRoles:\n"
            b'  default: "xai-oauth/grok-4.7:high"\n'
            b'  smol: "xai-oauth/grok-4.7"\n'
            b'  slow: "xai-oauth/grok-4.7:high"\n'
            b'  vision: "xai-oauth/grok-4.7"\n'
            b'  plan: "xai-oauth/grok-4.7:high"\n'
            b'  commit: "xai-oauth/grok-4.7"\n'
            b'  tiny: "xai-oauth/grok-4.7"\n'
            b'  memory: "xai-oauth/grok-4.7"\n'
            b'  task: "xai-oauth/grok-4.7:high"\n'
            b'  advisor: "xai-oauth/grok-4.7:high"\n'
            b'  widget: "xai-oauth/grok-4.7"\n',
        ),
        ("/home/dev/p/site", ".omp", ".gitignore", b"*\n"),
    ]
    with pytest.raises(ValueError, match="Omp coding workers require"):
        plugin.start_worker(
            ctx, "x", "id:repo-4::/home/dev/p/site", agent="omp", effort="high"
        )

    worker_id = started["id"]
    assert w.run(worker_id, bot.registry) == "running"
    # First check: no heartbeat yet, so Enter goes to the agent's terminal, once.
    sends = [c for c in calls if c[1:3] == ["terminal", "send"]]
    assert (
        len(sends) == 1 and sends[0][sends[0].index("--terminal") + 1] == "term_agent"
    )
    state["inbox"] = [
        {
            "id": "msg_q",
            "run_id": "run_1",
            "type": "question",
            "subject": "Which color?",
            "body": "Blue or red?",
            "payload": json.dumps({"dispatchId": "ctx_1"}),
            "sequence": 1,
        },
        {
            "id": "msg_other",
            "run_id": "run_1",
            "type": "worker_done",
            "body": "someone else's",
            "payload": json.dumps({"dispatchId": "ctx_9"}),
            "sequence": 2,
        },
    ]
    assert w.run(worker_id, bot.registry) == "running"

    def sent(update):
        return [
            m
            for m in ThreadMessage.objects.filter(metadata__worker=worker_id)
            if bool(m.metadata.get("update")) is update
        ]

    [question] = sent(True)
    assert "Blue or red?" in question.text and "msg_q" in question.text
    from django_ergo.bots.messaging import turn_text

    assert question.metadata["message_author"]["kind"] == "system"
    assert question.metadata["message_author"]["ref"] == f"worker:{worker_id}"
    assert question.metadata["message_provenance"] == {"kind": "event"}
    assert "automated notification, not a message from the user" in turn_text(question)
    assert "ergo_agent_reply" in question.text
    from django_ergo.bots.agents import agent_toolkit

    agent_toolkit(bot, ctx).execute_tool(
        "ergo_agent_reply",
        {"worker_id": worker_id, "question_id": "msg_q", "answer": "Blue"},
    )
    assert w.run(worker_id, bot.registry) == "running"
    assert next(c for c in calls if c[1:3] == ["orchestration", "reply"])[1:7] == [
        "orchestration",
        "reply",
        "--id",
        "msg_q",
        "--body",
        "Blue",
    ]

    state["status"] = "completed"
    state["inbox"].append(
        {
            "id": "msg_done",
            "run_id": "run_1",
            "type": "worker_done",
            "subject": "Footer fixed",
            "body": "Done; tests pass.",
            "payload": json.dumps({"dispatchId": "ctx_1"}),
            "sequence": 3,
        }
    )
    assert w.run(worker_id, bot.registry) == "completed"
    # The finished worker's agent terminal is closed, not left running.
    assert ["orchestration", "worker-release", "--dispatch", "ctx_1"] in [
        c[1:5] for c in calls
    ]
    [done] = sent(False)
    assert "Done; tests pass." in done.text and "Footer fixed" in done.text
    assert sum("Blue or red?" in m.text for m in sent(True)) == 1
    assert (
        len([c for c in calls if c[1:3] == ["terminal", "send"]]) == 1
    )  # Enter was pressed only once


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("shown", "expected_worktree"),
    [
        (
            {"worktree": {"id": "repo::/home/dev/p/site"}},
            "id:repo::/home/dev/p/site",
        ),
        # No canonical identity: the duplicate-writer fence can't hold, so
        # the launch refuses before any Orca effect instead of guessing.
        (ValueError("worktree show unavailable"), None),
    ],
    ids=["missing-path", "show-error"],
)
def test_orca_start_worker_skips_usage_without_a_worktree_path(
    tmp_path, workers, monkeypatch, shown, expected_worktree
):
    from django_ergo.bots.tools import ToolContext
    from django_ergo.bots.workers import WorkerContext
    from django_ergo.conversation.models import Worker
    from tests.test_bot_plugins import orca_bot

    subscribe(monkeypatch, CODEX_ONLY)  # coding launches need a subscription
    bot, _, plugin = orca_bot(tmp_path)
    user = get_user_model().objects.create(username="no-usage-path")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    dispatched = []

    def cli_json(args):
        if isinstance(shown, Exception):
            raise shown
        return shown

    def dispatch(*args):
        dispatched.append(args[2])
        return "task_1", "run_1", "term_mail", {"dispatchId": "ctx_1"}

    def reject_scan(*args, **kwargs):
        msg = "usage scan must not run without a worktree path"
        raise AssertionError(msg)

    monkeypatch.setattr(plugin, "cli_json", cli_json)
    monkeypatch.setattr(plugin, "dispatch", dispatch)
    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", reject_scan)

    if expected_worktree is None:
        with pytest.raises(ValueError, match="Canonical worktree identity unavailable"):
            plugin.start_worker(ctx, "Count tokens", "path:/home/dev/p/site")
        assert dispatched == []
        return
    started = plugin.start_worker(ctx, "Count tokens", "path:/home/dev/p/site")

    assert dispatched == [expected_worktree]
    worker = Worker.objects.get(pk=started["id"])
    plugin.scan_usage(WorkerContext(bot, worker), settled=True)


@pytest.mark.django_db(transaction=True)
def test_orca_start_worker_uses_path_encoded_in_id_selector(
    tmp_path, workers, monkeypatch
):
    from unittest.mock import Mock

    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.models import Worker
    from tests.test_bot_plugins import orca_bot

    subscribe(monkeypatch, CODEX_ONLY)  # coding launches need a subscription
    bot, _, plugin = orca_bot(tmp_path)
    user = get_user_model().objects.create(username="id-worktree")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    selector = (
        "id:00000000-0000-0000-0000-000000000000::/home/dev/orca/workspaces/repo/task"
    )
    dispatched = []
    cli_json = Mock()

    def dispatch(*args):
        dispatched.append(args[2])
        return "task_1", "run_1", "term_mail", {"dispatchId": "ctx_1"}

    monkeypatch.setattr(plugin, "cli_json", cli_json)
    monkeypatch.setattr(plugin, "dispatch", dispatch)

    started = plugin.start_worker(ctx, "Count tokens", selector)
    cli_json.assert_not_called()

    assert dispatched == [selector]
    worker = Worker.objects.get(pk=started["id"])
    assert worker.function == "agent:orca"
    assert worker.args["handle"]["path"] == "/home/dev/orca/workspaces/repo/task"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "selector",
    [
        "id:00000000-0000-0000-0000-000000000000",
        "id:00000000-0000-0000-0000-000000000000::",
    ],
)
def test_orca_start_worker_skips_usage_for_id_selector_without_path(
    tmp_path, workers, monkeypatch, selector
):
    from unittest.mock import Mock

    from django_ergo.bots.tools import ToolContext
    from django_ergo.bots.workers import WorkerContext
    from django_ergo.conversation.models import Worker
    from tests.test_bot_plugins import orca_bot

    subscribe(monkeypatch, CODEX_ONLY)  # coding launches need a subscription
    bot, _, plugin = orca_bot(tmp_path)
    user = get_user_model().objects.create(username="id-without-path")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    dispatched = []
    cli_json = Mock()

    def dispatch(*args):
        dispatched.append(args[2])
        return "task_1", "run_1", "term_mail", {"dispatchId": "ctx_1"}

    def reject_scan(*args, **kwargs):
        msg = "usage scan must not run without a worktree path"
        raise AssertionError(msg)

    monkeypatch.setattr(plugin, "cli_json", cli_json)
    monkeypatch.setattr(plugin, "dispatch", dispatch)
    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", reject_scan)

    started = plugin.start_worker(ctx, "Count tokens", selector)
    cli_json.assert_not_called()

    assert dispatched == [selector]
    worker = Worker.objects.get(pk=started["id"])
    plugin.scan_usage(WorkerContext(bot, worker), settled=True)


@pytest.mark.django_db(transaction=True)
def test_orca_stale_mailbox_failure_does_not_reissue_launch(
    tmp_path, workers, monkeypatch
):
    import subprocess

    from django_ergo.bots.tools import ToolContext
    from tests.test_bot_plugins import orca_bot

    subscribe(monkeypatch, CODEX_ONLY)  # coding launches need a subscription
    bot, _, plugin = orca_bot(tmp_path)
    calls = []
    fixed = {
        ("terminal", "show"): {"terminal": {"connected": True, "paneRuntimeId": 7}},
        ("terminal", "create"): {"terminal": {"handle": "term_new"}},
        ("orchestration", "run-create"): {"run": {"id": "run_new"}},
        ("worktree", "show"): {
            "worktree": {"id": "repo::/home/dev/p/site", "path": "/home/dev/p/site"}
        },
        ("orchestration", "task-create"): {"task": {"id": "task_1"}},
        ("orchestration", "worker-start"): {"dispatchId": "ctx_1", "taskId": "task_1"},
    }

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[1:3] == ["orchestration", "worker-start"] and "term_gone" in argv:
            body = {"ok": False, "error": {"message": "selector_not_found"}}
            return subprocess.CompletedProcess(
                argv, 1, stdout=json.dumps(body), stderr=""
            )
        if argv[1:3] == ["orchestration", "task-list"]:
            create = next(
                c for c in reversed(calls) if c[1:3] == ["orchestration", "task-create"]
            )
            result = {
                "tasks": [{"id": "task_1", "spec": create[create.index("--spec") + 1]}]
            }
        else:
            result = fixed[tuple(argv[1:3])]
        body = {"ok": True, "result": result}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(body), stderr="")

    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", fake_run)
    user = get_user_model().objects.create(username="stale")
    session = async_to_sync(bot.main_session)(user)
    # The mailbox lived in a worktree that has since been removed.
    session.metadata = {
        **session.metadata,
        "orca": {"devbox": {"mailbox": "term_gone", "run": "run_old"}},
    }
    session.save(update_fields=["metadata"])
    ctx = ToolContext(bot=bot, session=session, user=user)

    from django_ergo.conversation.models import AgentLaunch

    with pytest.raises(ValueError, match="requires recovery"):
        plugin.start_worker(ctx, "Fix it", "path:/home/dev/p/site", launch_key="stale")
    starts = [c for c in calls if c[1:3] == ["orchestration", "worker-start"]]
    assert len(starts) == 1
    assert "term_gone" in starts[0]
    assert AgentLaunch.objects.get().handle["run"] == "run_old"
    before = list(calls)
    with pytest.raises(ValueError, match="Do not issue a replacement start"):
        plugin.start_worker(ctx, "Fix it", "path:/home/dev/p/site", launch_key="stale")
    assert calls == before
    session.refresh_from_db()
    assert session.metadata["orca"]["devbox"]["mailbox"] == "term_gone"


@pytest.mark.django_db(transaction=True)
def test_orca_watch_fails_a_worker_whose_agent_terminal_is_gone(
    tmp_path, workers, monkeypatch
):
    import subprocess
    from datetime import timedelta

    from django.utils import timezone

    from django_ergo.bots import workers as w
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.models import Worker
    from django_ergo.plugins import orca
    from tests.test_bot_plugins import orca_bot

    subscribe(monkeypatch, CODEX_ONLY)  # coding launches need a subscription
    bot, _, plugin = orca_bot(tmp_path)
    terminal = {"show": {"terminal": {"connected": True, "paneRuntimeId": 7}}}
    fixed = {
        ("terminal", "create"): {"terminal": {"handle": "term_mail"}},
        ("orchestration", "run-create"): {"run": {"id": "run_1"}},
        ("worktree", "show"): {
            "worktree": {"id": "repo::/home/dev/p/site", "path": "/home/dev/p/site"}
        },
        ("orchestration", "task-create"): {"task": {"id": "task_1"}},
        ("orchestration", "worker-start"): {"dispatchId": "ctx_1", "taskId": "task_1"},
        ("orchestration", "inbox"): {"messages": []},
        ("terminal", "read"): {"terminal": {"tail": ["Working", "> "]}},
        ("terminal", "send"): {"send": {"accepted": True}},
        ("orchestration", "worker-show"): {
            "dispatch": {"status": "dispatched", "last_heartbeat_at": "x"},
            "worker": {"state": "ready", "agent_terminal_handle": "term_agent"},
        },
    }

    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[1:3] == ["orchestration", "task-list"]:
            create = next(
                c for c in reversed(calls) if c[1:3] == ["orchestration", "task-create"]
            )
            result = {
                "tasks": [{"id": "task_1", "spec": create[create.index("--spec") + 1]}]
            }
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"ok": True, "result": result}), stderr=""
            )
        if argv[1:3] == ["terminal", "show"]:
            body = terminal["show"]
            code = 0 if body.get("ok", True) else 1
            payload = body if "ok" in body else {"ok": True, "result": body}
            return subprocess.CompletedProcess(
                argv, code, stdout=json.dumps(payload), stderr=""
            )
        body = {"ok": True, "result": fixed[tuple(argv[1:3])]}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(body), stderr="")

    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", fake_run)
    user = get_user_model().objects.create(username="gone")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    worker_id = plugin.start_worker(ctx, "Count files", "path:/home/dev/p/site")["id"]

    assert w.run(worker_id, bot.registry) == "running"  # terminal live

    # The agent's terminal exits (Orca still says "dispatched")...
    terminal["show"] = {
        "terminal": {
            "connected": False,
            "paneRuntimeId": -1,
            "preview": "zsh: warning: 1 jobs SIGHUPed",
        }
    }
    assert w.run(worker_id, bot.registry) == "running"  # ...first seen: wait
    row = Worker.objects.get(id=worker_id)
    assert "terminal_gone_since" in row.state
    assert "agent terminal exited" in row.progress

    # ...and if it comes back before the grace period ends, nothing happens.
    terminal["show"] = {"terminal": {"connected": True, "paneRuntimeId": 7}}
    assert w.run(worker_id, bot.registry) == "running"
    assert "terminal_gone_since" not in Worker.objects.get(id=worker_id).state

    # Gone for good: once the grace period passes, the worker fails with the reason.
    terminal["show"] = {"ok": False, "error": {"message": "terminal_handle_stale"}}
    assert w.run(worker_id, bot.registry) == "running"
    row = Worker.objects.get(id=worker_id)
    past = timezone.now() - timedelta(seconds=orca.TERMINAL_GONE_GRACE_SECONDS + 1)
    row.state = {**row.state, "terminal_gone_since": past.isoformat()}
    row.save(update_fields=["state"])
    assert w.run(worker_id, bot.registry) == "failed"
    row.refresh_from_db()
    assert "agent terminal gone without reporting done" in row.error


def test_orca_worker_output_reads_transcripts_and_screens():
    from django_ergo.plugins.orca import output_entries

    source, entries = output_entries(
        {
            "source": "transcript",
            "transcript": {
                "messages": [
                    {
                        "role": "assistant",
                        "timestamp": 1_790_000_000_000,
                        "blocks": [
                            {"type": "text", "text": "Running the tests."},
                            {
                                "type": "tool-call",
                                "name": "Bash",
                                "input": {"command": "pytest -q", "timeout": 60},
                            },
                        ],
                    },
                    {
                        "role": "tool",
                        "timestamp": None,
                        "blocks": [
                            {
                                "type": "tool-result",
                                "output": "2 failed",
                                "isError": True,
                            }
                        ],
                    },
                ]
            },
        }
    )
    assert source == "transcript"
    assert entries == [
        {"kind": "assistant", "text": "Running the tests.", "at": 1_790_000_000.0},
        {"kind": "tool", "text": "Bash pytest -q", "at": 1_790_000_000.0},
        {"kind": "error", "text": "2 failed", "at": None},
    ]
    # Older hosts and agents with no transcript give the screen, with its colors.
    source, entries = output_entries(
        {"terminal": {"tail": ["\x1b[1;32m✓ built\x1b[0m", "", "  waiting  "]}}
    )
    assert source == "terminal"
    assert [e["text"] for e in entries] == ["✓ built", "waiting"]


@pytest.mark.django_db(transaction=True)
def test_orca_watcher_keeps_the_agents_activity_and_reads_its_log(
    tmp_path, workers, monkeypatch
):
    import subprocess

    from django_ergo.bots import workers as w
    from django_ergo.conversation.models import Worker
    from tests.test_bot_plugins import orca_bot

    bot, _, _ = orca_bot(tmp_path, config="environment: devbox, stall_minutes: 5")
    clock = {"now": 1_790_000_000.0}
    monkeypatch.setattr("django_ergo.plugins.orca.time.time", lambda: clock["now"])
    screen = {"tail": ["Reading src/app.py"]}
    reads = []

    def fake_run(argv, **kwargs):
        command = tuple(argv[1:3])
        if command == ("orchestration", "worker-show"):
            result = {
                "dispatch": {"status": "dispatched", "last_heartbeat_at": None},
                "worker": {"state": "running"},
                "observation": {"agentWait": None},
                "projection": {"liveness": {"verdict": "live"}},
            }
        elif command == ("orchestration", "inbox"):
            result = {"messages": []}
        elif command == ("orchestration", "worker-read"):
            reads.append(argv)
            result = {"source": "terminal", "terminal": dict(screen)}
        else:
            result = {}
        body = {"ok": True, "result": result}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(body), stderr="")

    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", fake_run)
    user = get_user_model().objects.create(username="watcher")
    session = async_to_sync(bot.main_session)(user)
    worker = Worker.objects.create(
        session=session,
        bot_name=bot.name,
        title="codex: Fix footer",
        function="orca:watch",
        args={"dispatch": "ctx_1", "run": "run_1"},
        state={"task": "task_1", "seen": [], "nudged": True},
    )

    assert w.run(str(worker.pk), bot.registry) == "running"
    worker.refresh_from_db()
    shown = w.activity(worker)
    assert shown["entries"] == [
        {"kind": "terminal", "text": "Reading src/app.py", "at": None}
    ]
    assert (shown["at"], shown["stall_after"], shown["liveness"]) == (
        clock["now"],
        300,
        "live",
    )
    started = clock["now"]

    # Ten minutes on with the same screen: the last activity stays where it was.
    clock["now"] += 600
    assert w.run(str(worker.pk), bot.registry) == "running"
    worker.refresh_from_db()
    assert w.activity(worker)["at"] == started
    assert w.activity(worker)["checked_at"] == clock["now"]

    # New output moves it on.
    screen["tail"] = ["Reading src/app.py", "Editing footer.html"]
    clock["now"] += 120
    w.run(str(worker.pk), bot.registry)
    worker.refresh_from_db()
    assert w.activity(worker)["at"] == clock["now"]
    assert [e["text"] for e in w.activity(worker)["entries"]][
        -1
    ] == "Editing footer.html"

    # The full log is read now, with a bigger limit.
    log = w.log(bot, worker)
    assert log["live"] and log["source"] == "terminal" and len(log["entries"]) == 2
    assert reads[-1][reads[-1].index("--limit") + 1] == "400"

    # When Orca can't be reached, the log is what the last check kept.
    def broken(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no orca")

    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", broken)
    log = w.log(bot, worker)
    assert not log["live"] and "no orca" in log["error"]
    assert [e["text"] for e in log["entries"]][-1] == "Editing footer.html"


@pytest.mark.django_db(transaction=True)
def test_a_second_runner_call_skips_a_step_in_progress(tmp_path, workers):
    from django.utils import timezone

    from django_ergo.bots import workers as w
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.models import Worker

    bot, _ = make_bot(tmp_path, yaml_text=YAML, tools=TOOLS)
    user = get_user_model().objects.create(username="w-lease")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    worker = ctx.workers.start(
        "watch", title="Watch", notify=False, target="x", polls=3
    )

    # Another process is in the middle of a step: a late or duplicate call skips it.
    Worker.objects.filter(pk=worker.pk).update(
        status="running", step_started_at=timezone.now()
    )
    assert w.run(str(worker.pk), bot.registry) == "running"
    worker.refresh_from_db()
    assert worker.polls == 0

    # After the lease, the step is taken over (its process died).
    stale = timezone.now() - timezone.timedelta(seconds=w.STEP_LEASE_SECONDS + 1)
    Worker.objects.filter(pk=worker.pk).update(step_started_at=stale)
    assert w.run(str(worker.pk), bot.registry) == "running"
    worker.refresh_from_db()
    assert (worker.polls, worker.step_started_at) == (1, None)


@pytest.mark.django_db(transaction=True)
def test_wakeup_during_step_survives_skipped_runner(tmp_path, workers):
    from django.utils import timezone

    from django_ergo.bots import workers as w
    from django_ergo.bots.tools import ToolContext

    bot, _ = make_bot(tmp_path, yaml_text=YAML, tools=TOOLS)
    user = get_user_model().objects.create(username="w-followup")
    session = async_to_sync(bot.main_session)(user)
    worker = ToolContext(bot=bot, session=session, user=user).workers.start(
        "watch", notify=False, target="x", polls=3
    )
    claimed, _ = w._claim(str(worker.pk))
    assert claimed is not None
    w.schedule(worker, 0)
    requested_at = timezone.now()
    # An eager runner skips the active lease; it must not consume the request.
    assert w.run(str(worker.pk), bot.registry) == "running"
    assert w._apply_step(claimed, w.Again(600), "") == "running"
    worker.refresh_from_db()
    assert worker.polls == 1
    assert worker.step_started_at is None
    assert worker.next_poll_at <= requested_at
    assert workers[-1] == (str(worker.pk), 0)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
def test_terminal_worker_classifies_unsent_and_uncertain_mail(
    tmp_path, workers, outcome
):
    from django_ergo.bots import workers as w
    from django_ergo.bots.tools import ToolContext

    bot, _ = make_bot(tmp_path, yaml_text=YAML, tools=TOOLS)
    user = get_user_model().objects.create(username="w-terminal-mail")
    session = async_to_sync(bot.main_session)(user)
    worker = ToolContext(bot=bot, session=session, user=user).workers.start(
        "watch", notify=False, target="x", polls=3
    )
    worker.args["_agent_instructions"] = [
        {"id": "old", "status": "queued", "superseded_by": "new"},
        {"id": "new", "status": "queued"},
        {"id": "uncertain", "status": "processing"},
        {"id": "sent", "status": "transport_queued"},
    ]
    worker.args["_agent_replies"] = {
        "q1": {"answer": "yes", "status": "queued"},
        "q2": {"answer": "yes", "status": "processing"},
    }
    worker.save(update_fields=["args"])
    if outcome == "cancelled":
        w.cancel(worker)
    else:
        claimed, _ = w._claim(str(worker.pk))
        if outcome == "completed":
            # Orca closes mail on observed settlement before returning its report.
            w.close_agent_mail(worker.pk, "Remote worker settled")
        w._apply_step(claimed, None, "check failed" if outcome == "failed" else "")
    worker.refresh_from_db()
    assert worker.status == outcome
    assert worker.args["_agent_mail_closed"]
    rows = worker.args["_agent_instructions"]
    assert [row["status"] for row in rows] == [
        "unsent",
        "unsent",
        "unknown",
        "transport_queued",
    ]
    assert worker.args["_agent_replies"]["q1"]["status"] == "unsent"
    assert worker.args["_agent_replies"]["q2"]["status"] == "processing"
    published = list(workers)
    w.schedule(worker, 0)
    assert workers == published


def test_a_finished_event_names_output_files_without_hashes():
    from django_ergo.bots.workers import EVENT_OUTPUTS
    from django_ergo.bots.workers import result_for_chat

    outputs = [
        {"path": f"out/{n}.wav", "size": 4_653_200, "sha256": "ab" * 32}
        for n in range(EVENT_OUTPUTS + 3)
    ]
    text = result_for_chat(
        {"job": "j", "summary": "Done — 18 lines.", "outputs": outputs}
    )
    shown = json.loads(text)
    assert shown["summary"] == "Done — 18 lines."
    assert "Done — 18 lines." in text  # not escaped
    assert "sha256" not in text
    assert shown["outputs"][0] == "out/0.wav (4,653,200 bytes)"
    assert len(shown["outputs"]) == EVENT_OUTPUTS + 1
    assert shown["outputs"][-1] == "... 3 more; ergo_worker_list has them all"
    assert result_for_chat("plain text") == "plain text"
    assert json.loads(result_for_chat({"a": 1})) == {"a": 1}


@pytest.mark.django_db(transaction=True)
def test_orca_dispatch_verifies_the_complete_brief_before_launch(tmp_path, monkeypatch):
    from tests.test_bot_plugins import orca_bot

    _, _, plugin = orca_bot(tmp_path)
    calls = []
    task_spec = ""

    def cli(args):
        nonlocal task_spec
        calls.append(args)
        if args[:2] == ["orchestration", "task-create"]:
            task_spec = args[args.index("--spec") + 1]
            return {"taskId": "task-1"}
        if args[:2] == ["orchestration", "task-list"]:
            return {"tasks": [{"id": "task-1", "spec": task_spec}]}
        if args[:2] == ["orchestration", "worker-start"]:
            return {"dispatchId": "dispatch-1"}
        raise AssertionError(args)

    monkeypatch.setattr(plugin, "mailbox", lambda *_: ("mailbox", "run"))
    monkeypatch.setattr(plugin, "cli_json", cli)
    brief = "long requirement\n" * 2000 + "ACCEPTANCE_SENTINEL"
    with admitted_launch("cto", "codex"):
        plugin.dispatch(None, brief, "worktree", "codex", "title")
    assert task_spec.startswith(brief + "\n\n")
    assert any(c[:2] == ["orchestration", "worker-start"] for c in calls)

    calls.clear()
    with admitted_launch("cto", "codex"), pytest.raises(ValueError, match="65536-byte"):
        plugin.dispatch(None, "é" * 40000, "worktree", "codex", "title")
    assert calls == []

    def truncated(args):
        if args[:2] == ["orchestration", "task-list"]:
            calls.append(args)
            return {"tasks": [{"id": "task-1", "spec": task_spec[:-1]}]}
        return cli(args)

    monkeypatch.setattr(plugin, "cli_json", truncated)
    with (
        admitted_launch("cto", "codex"),
        pytest.raises(ValueError, match="could not be verified"),
    ):
        plugin.dispatch(None, brief, "worktree", "codex", "title")
    assert not any(c[:2] == ["orchestration", "worker-start"] for c in calls)
