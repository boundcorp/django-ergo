"""Tests for the built-in bot plugins: ergo_kb, bot_management and telegram."""

from __future__ import annotations

import asyncio
import json
import subprocess
import textwrap

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model

from django_ergo.bots.runtime import Bot
from django_ergo.conversation.models import ConversationAttachment
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.toolkit import Toolkit
from tests.test_bot_workers import workers  # noqa: F401 — fixture
from tests.test_bots import make_bot
from tests.test_bots import say
from tests.test_bots import write_bot
from tests.test_conversation_structured import claude_text
from tests.test_conversation_structured import claude_tool

User = get_user_model()


# ---------------------------------------------------------------------------
# ergo_kb
# ---------------------------------------------------------------------------


class FakeKB(Toolkit):
    searches: list = []

    def has_tool(self, tool_name):
        return tool_name == "kb_search"

    def execute_tool(self, tool_name, arguments):
        FakeKB.searches.append(arguments)
        if arguments["query"] == "boom":
            msg = "index offline"
            raise RuntimeError(msg)
        return f"Article 1A: Tacos (for {arguments['query']!r})"

    def get_tools_schema(self, adapter):
        return [{"name": "kb_search", "input_schema": {"type": "object"}}]

    def render_overview(self):
        return ""


def fake_kb(ctx):
    return FakeKB()


def kb_yaml(prefetch="new_session"):
    return f"""
        name: kitchen
        plugins:
          - name: ergo_kb
            toolkit: tests.test_bot_plugins:fake_kb
            prefetch: {prefetch}
            top_k: 3
    """


@pytest.mark.django_db(transaction=True)
async def test_kb_prefetch_on_new_session_only(tmp_path):
    FakeKB.searches = []
    user = await User.objects.acreate(username="kb-new")
    bot, engine = make_bot(tmp_path, say("Tacos."), say("Ok."), yaml_text=kb_yaml())
    thread = await bot.create_session(user)

    await bot.ask(thread, "dinner ideas")
    first = engine._client.calls[0]
    assert "## Knowledge base results for this message" in _turn_context(first)
    assert "Article 1A: Tacos (for 'dinner ideas')" in _turn_context(first)
    # Prefetch works whether or not the kb skill is loaded; its tools wait.
    assert "kb_search" not in {t["name"] for t in first["tools"]}
    assert FakeKB.searches == [{"query": "dinner ideas", "top_k": 3}]

    await bot.ask(thread, "and lunch?")
    assert "Knowledge base results" not in _turn_context(engine._client.calls[1])
    assert len(FakeKB.searches) == 1


@pytest.mark.django_db(transaction=True)
async def test_kb_prefetch_every_turn_survives_errors(tmp_path):
    FakeKB.searches = []
    user = await User.objects.acreate(username="kb-every")
    bot, engine = make_bot(
        tmp_path,
        say("a"),
        say("b"),
        yaml_text=kb_yaml("every_turn"),
    )
    root = await bot.root_session(user)
    await bot.ask(root, "first")
    await bot.ask(root, "boom")
    assert "for 'first'" in _turn_context(engine._client.calls[0])
    assert "prefetch failed: index offline" in _turn_context(engine._client.calls[1])


@pytest.mark.django_db
def test_kb_plugin_config(tmp_path):
    from django_ergo.kb_toolkit import KBToolkit
    from django_ergo.models import Knowledgebase

    Knowledgebase.objects.create(name="Kitchen", description="Recipes")
    yaml_text = """
        name: kb
        plugins: [{name: ergo_kb, knowledgebases: [Kitchen], prefetch: off}]
    """
    bot = Bot.load(write_bot(tmp_path, yaml_text, name="kb"))
    plugin = bot.plugin("ergo_kb")
    toolkit = plugin.make_toolkit(None)
    assert isinstance(toolkit, KBToolkit)
    assert list(toolkit._name_to_id) == ["Kitchen"]
    assert plugin.context_sources(None, "hello") == []

    bad = """
        name: kb2
        plugins: [{name: ergo_kb, knowledgebases: [Nope]}]
    """
    bot = Bot.load(write_bot(tmp_path, bad, name="kb2"))
    with pytest.raises(ValueError, match="Unknown knowledge bases: Nope"):
        bot.plugin("ergo_kb").make_toolkit(None)
    with pytest.raises(ValueError, match="needs path, knowledgebases or toolkit"):
        Bot.load(write_bot(tmp_path, "name: kb3\nplugins: [ergo_kb]\n", name="kb3"))

    # The singular form from the docs works too.
    single = "name: kb5\nplugins: [{name: ergo_kb, knowledgebase: Kitchen}]\n"
    plugin = Bot.load(write_bot(tmp_path, single, name="kb5")).plugin("ergo_kb")
    assert [kb.name for kb in plugin.knowledgebases()] == ["Kitchen"]

    # Names aren't unique across owners: a shared name is refused, never merged,
    # until owner picks one.
    Knowledgebase.objects.create(
        name="Kitchen", description="Someone else's", owner_id="7"
    )
    with pytest.raises(ValueError, match="Several knowledge bases are named Kitchen"):
        plugin.make_toolkit(None)
    owned = (
        "name: kb6\nplugins: [{name: ergo_kb, knowledgebases: [Kitchen], owner: 7}]\n"
    )
    plugin = Bot.load(write_bot(tmp_path, owned, name="kb6")).plugin("ergo_kb")
    assert [kb.description for kb in plugin.knowledgebases()] == ["Someone else's"]
    with pytest.raises(ValueError, match="prefetch must be one of"):
        Bot.load(
            write_bot(
                tmp_path,
                "name: kb4\nplugins: [{name: ergo_kb, toolkit: x:y, prefetch: x}]\n",
                name="kb4",
            )
        )


# ---------------------------------------------------------------------------
# bot_management
# ---------------------------------------------------------------------------


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def bot_repo(tmp_path, monkeypatch):
    """A bare remote and a clone whose bots/manager folder is a bot."""
    for key, value in {
        "GIT_AUTHOR_NAME": "Bot",
        "GIT_AUTHOR_EMAIL": "bot@example.com",
        "GIT_COMMITTER_NAME": "Bot",
        "GIT_COMMITTER_EMAIL": "bot@example.com",
    }.items():
        monkeypatch.setenv(key, value)
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    work = tmp_path / "work"
    git(tmp_path, "clone", str(remote), str(work))
    git(work, "checkout", "-b", "main")
    (work / "README.md").write_text("bots\n")
    git(work, "add", "-A")
    git(work, "commit", "-m", "init")
    git(work, "push", "-u", "origin", "main")
    return remote, work


def management_bot(work, mode, *responses, root_only=False):
    yaml_text = f"""
        name: manager
        chats: {{main: {{skills: [config_repo]}}}}
        plugins: [{{name: bot_management, mode: {mode}, root_only: {str(root_only).lower()}}}]
    """
    folder = work / "bots"
    folder.mkdir(exist_ok=True)
    bot, engine = make_bot(folder, *responses, yaml_text=yaml_text, name="manager")
    return bot, engine, bot.plugin("bot_management")


@pytest.mark.django_db(transaction=True)
async def test_bot_edits_and_merges_its_own_config(bot_repo):
    remote, work = bot_repo
    bot, engine, plugin = management_bot(
        work,
        "merge_main",
        claude_tool(
            "ergo_config_repo_write",
            {"path": "bots/manager/agents.md", "content": "Be brief."},
            tool_id="w1",
        ),
        claude_tool(
            "ergo_config_repo_publish",
            {"message": "Shorter instructions"},
            tool_id="p1",
        ),
        say("Published."),
    )
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    user = await User.objects.acreate(username="manager")
    root = await bot.root_session(user)

    paused = await bot.ask(root, "Make your instructions shorter")
    # merge_main edits the running bots, so the write itself needs approval.
    assert [a.tool_name for a in paused.approvals] == ["ergo_config_repo_write"]
    assert (work / "bots/manager/agents.md").read_text() != "Be brief."
    paused = await bot.resume(root, {"w1": True})
    assert [a.tool_name for a in paused.approvals] == ["ergo_config_repo_publish"]
    assert (work / "bots/manager/agents.md").read_text() == "Be brief."
    assert "Shorter" not in git(remote, "log", "--oneline", "main")

    done = await bot.resume(root, {"p1": True})
    assert done.text == "Published."
    assert "Shorter instructions" in git(remote, "log", "--oneline", "main")
    assert "Pushed" in engine._client.calls[-1]["messages"][-1]["content"][0]["content"]
    assert "(clean)" in plugin.status()
    assert plugin.publish("again") == "Nothing to publish: there are no changes."


@pytest.mark.django_db
def test_bot_proposes_pr_and_returns_to_main(bot_repo, monkeypatch):
    remote, work = bot_repo
    bot, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    calls = []
    real_run = plugin.run

    def run(args, cwd=None):
        if args[0] == "gh":
            calls.append(args)
            return "https://github.com/acme/bots/pull/7\n"
        return real_run(args, cwd)

    monkeypatch.setattr(plugin, "run", run)

    plugin.write("bots/manager/tools/new.py", "x = 1\n")
    assert "bots/manager/tools/new.py" in plugin.diff()
    assert "bots/manager/tools/new.py" in plugin.list_files("bots/manager")
    # The draft lives beside the checkout: the running bots don't see it.
    assert not (work / "bots/manager/tools/new.py").exists()
    assert git(work, "status", "--porcelain").strip() == ""
    result = plugin.publish("Add a tool", title="New tool")

    assert result.startswith(
        "Opened https://github.com/acme/bots/pull/7 from bot/manager/"
    )
    branch = result.split(" from ")[1].split(";")[0]
    assert branch.endswith("-new-tool")
    assert calls[0][:3] == ["gh", "pr", "create"]
    assert calls[0][calls[0].index("--head") + 1] == branch
    assert "Add a tool" in git(remote, "log", "--oneline", branch)
    assert git(work, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert not (work / "bots/manager/tools/new.py").exists()
    assert result.endswith("it goes live once merged.")
    assert not plugin.draft_dir.exists()
    # The next draft starts again from main.
    assert "(clean)" in plugin.status()

    with pytest.raises(ValueError, match="outside the repository"):
        plugin.read("../remote.git/config")
    with pytest.raises(ValueError, match="outside the repository"):
        plugin.write(".git/hooks/pre-commit", "evil")


def test_bot_management_runs_configured_commands_in_the_draft(bot_repo, monkeypatch):
    _, work = bot_repo
    yaml_text = """
        name: manager
        chats: {main: {skills: [config_repo]}}
        plugins:
          - name: bot_management
            mode: propose_pr
            run:
              approve: false
              timeout: 5
              commands:
                check: {argv: [python3, check.py], cwd: tools}
                py: {argv: [python3], cwd: tools, args: true}
    """
    folder = work / "bots"
    folder.mkdir(exist_ok=True)
    bot, _ = make_bot(folder, yaml_text=yaml_text, name="manager")
    plugin = bot.plugin("bot_management")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    monkeypatch.setenv("SECRET_TOKEN", "hunter2")
    plugin.write(
        "tools/check.py",
        "import os, sys; print('ok', os.environ.get('SECRET_TOKEN')); sys.exit(3)\n",
    )
    plugin.write("tools/hello.py", "import sys; print('hi', sys.argv[1])\n")

    # It runs the draft (not the checkout), without the server's secrets.
    assert plugin.run_command("check") == "check: exit 3\nok None"
    assert plugin.run_command("py", ["hello.py", "there"]) == "py: exit 0\nhi there"
    # A model that sends one string gets it split like a shell would, not per character.
    assert plugin.run_command("py", "hello.py there") == "py: exit 0\nhi there"
    with pytest.raises(ValueError, match="takes no arguments"):
        plugin.run_command("check", ["x"])
    with pytest.raises(ValueError, match="configured: check, py"):
        plugin.run_command("rm")
    tools = {t.name: t for t in plugin._tools()}
    assert not tools["ergo_config_repo_run"].requires_approval
    assert "py (takes arguments)" in tools["ergo_config_repo_run"].description

    # Without run.commands there is no tool.
    plugin.run_commands = {}
    assert "ergo_config_repo_run" not in {t.name for t in plugin._tools()}


def run_bot(work, *responses, run_config, sub="bots"):
    yaml_text = f"""
        name: manager
        chats: {{main: {{skills: [config_repo]}}}}
        plugins:
          - name: bot_management
            mode: merge_main
            run:
              {run_config}
              commands:
                check: {{argv: [python3, -c, "print('checked')"]}}
                tests: {{argv: [python3, -c, "import sys; print(sys.argv[1:])"], args: true}}
                other: {{argv: [python3, -c, "print('other')"]}}
    """
    folder = work / sub
    folder.mkdir(exist_ok=True)
    return make_bot(folder, *responses, yaml_text=yaml_text, name="manager")


async def run_review(plugin, arguments):
    from django_ergo.bots.tools import FunctionToolkit

    toolkit = FunctionToolkit(plugin._tools())
    return await toolkit.auto_approve("ergo_config_repo_run", arguments, "t1")


def test_bot_management_auto_approves_only_listed_commands(bot_repo):
    from asgiref.sync import async_to_sync

    _, work = bot_repo
    bot, _ = run_bot(
        work, run_config="approve: true\n              auto_approve: [check, tests]"
    )
    plugin = bot.plugin("bot_management")
    assert plugin.run_auto_approve == {"check", "tests"}
    tool = {t.name: t for t in plugin._tools()}["ergo_config_repo_run"]
    assert tool.requires_approval
    review = async_to_sync(run_review)
    assert review(plugin, {"command": "check"}) is True
    assert review(plugin, {"command": "tests", "args": ["-k", "x"]}) is True
    # Anything else, or a malformed call, still asks.
    for arguments in [
        {"command": "other"},
        {"command": "rm"},
        {"command": ["check"]},
        {"command": "check "},
        {"args": ["check"]},
        {},
    ]:
        assert review(plugin, arguments) is False, arguments

    # The default is unchanged: every run asks.
    bot, _ = run_bot(work, run_config="approve: true", sub="plain")
    plugin = bot.plugin("bot_management")
    assert plugin.run_auto_approve == frozenset()
    assert review(plugin, {"command": "check"}) is False
    # The list only names configured commands.
    with pytest.raises(ValueError, match="unknown commands: nope"):
        run_bot(work, run_config="auto_approve: [check, nope]", sub="typo")
    with pytest.raises(ValueError, match="list of command names"):
        run_bot(work, run_config="auto_approve: {check: true}", sub="mapping")


@pytest.mark.django_db(transaction=True)
async def test_bot_management_runs_listed_commands_without_asking(bot_repo):
    _, work = bot_repo
    bot, _ = run_bot(
        work,
        claude_tool("ergo_config_repo_run", {"command": "check"}, tool_id="run1"),
        claude_tool("ergo_config_repo_run", {"command": "other"}, tool_id="run2"),
        say("Done."),
        run_config="approve: true\n              auto_approve: [check]",
    )
    user = await User.objects.acreate(username="run-user")
    session = await bot.root_session(user)
    paused = await bot.ask(session, "Lint, then run the other one")
    # check ran without a prompt; other waits for the user.
    assert [a.tool_name for a in paused.approvals] == ["ergo_config_repo_run"]
    assert [a.arguments for a in paused.approvals] == [{"command": "other"}]
    done = await bot.resume(session, {"run2": True})
    assert done.text == "Done."


def test_bot_management_reads_edits_and_greps_files(bot_repo, monkeypatch):
    _, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    plugin.write("notes.txt", "one\ntwo\none\n")

    assert plugin.read("notes.txt", start_line=2, end_line=2) == (
        "notes.txt lines 2-2 of 3\n2: two"
    )
    assert plugin.grep("two", "notes.txt") == "notes.txt:2:two"
    assert plugin.edit("README.md", "bots", "configured bots") == (
        "Edited README.md (1 replacement)"
    )
    assert (work / "README.md").read_text() == "bots\n"
    with pytest.raises(ValueError, match="wasn't found"):
        plugin.edit("notes.txt", "three", "THREE")
    with pytest.raises(ValueError, match="matches 2 times"):
        plugin.edit("notes.txt", "one", "ONE")
    assert plugin.edit("notes.txt", "two", "TWO") == "Edited notes.txt (1 replacement)"
    assert plugin.edit("notes.txt", "one", "ONE", replace_all=True) == (
        "Edited notes.txt (2 replacements)"
    )
    assert plugin.read("notes.txt") == "ONE\nTWO\nONE\n"
    with pytest.raises(ValueError, match="outside"):
        plugin.edit("../remote.git/config", "x", "y")

    monkeypatch.setattr("django_ergo.plugins.bot_management.MAX_READ_CHARS", 8)
    truncated = plugin.read("notes.txt")
    assert "3 total lines" in truncated
    assert "start_line=3" in truncated


def test_bot_management_binary_files(bot_repo, monkeypatch):
    _, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    plugin.write("search/text.txt", "needle\n")
    (plugin.workdir / "search/a.bin").write_bytes(b"\x9b\x00")
    (plugin.workdir / "search/z.bin").write_bytes(b"\xfe")

    assert plugin.read("search/a.bin") == "search/a.bin is a binary file (2 bytes)"
    assert plugin.read("search/a.bin", start_line=1) == (
        "search/a.bin is a binary file (2 bytes)"
    )
    assert plugin.grep("needle", "search/a.bin") == (
        "search/a.bin is a binary file (2 bytes)"
    )
    assert plugin.grep("needle", "search") == (
        "search/text.txt:1:needle\n[skipped 2 binary file(s)]"
    )
    assert plugin.grep("missing", "search") == (
        "No matches.\n[skipped 2 binary file(s)]"
    )
    monkeypatch.setattr("django_ergo.plugins.bot_management.MAX_GREP_MATCHES", 1)
    assert plugin.grep("needle", "search") == (
        "search/text.txt:1:needle\n[truncated at 1 matches]\n[skipped 2 binary file(s)]"
    )
    with pytest.raises(ValueError, match="binary file"):
        plugin.edit("search/a.bin", "x", "y")
    assert (plugin.workdir / "search/a.bin").read_bytes() == b"\x9b\x00"


def test_bot_management_pull_ignores_multiple_tracking_branches(bot_repo, tmp_path):
    remote, work = bot_repo
    _, _, plugin = management_bot(work, "merge_main")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    git(work, "branch", "other")
    git(work, "push", "origin", "other")
    git(work, "config", "--add", "branch.main.merge", "refs/heads/other")

    old_pull = subprocess.run(
        ["git", "pull", "--rebase"],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    assert old_pull.returncode
    assert "Cannot rebase onto multiple branches" in old_pull.stderr

    _merge_on_remote(tmp_path, remote, "pulled.txt", "from main", "remote update")
    assert "Fast-forward" in plugin.pull()
    assert (work / "pulled.txt").read_text() == "from main"


def test_bot_management_pull_names_diverged_main(bot_repo, tmp_path):
    remote, work = bot_repo
    _, _, plugin = management_bot(work, "merge_main")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    _merge_on_remote(tmp_path, remote, "remote.txt", "remote", "remote update")
    (work / "local.txt").write_text("local")
    git(work, "add", "local.txt")
    git(work, "commit", "-m", "local update")

    with pytest.raises(ValueError, match="has diverged from origin/main"):
        plugin.pull()


@pytest.mark.django_db
def test_bot_discards_a_draft(bot_repo):
    _, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    plugin.write("bots/manager/agents.md", "Be loud.")
    assert "Be loud." in plugin.diff()
    assert plugin.discard() == "Discarded the unpublished changes."
    assert plugin.diff() == "(no changes)"
    assert "bot/manager/draft" in git(work, "branch")


def test_bot_moves_a_file_by_writing_then_deleting(bot_repo):
    _, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    assert "ergo_config_repo_delete" in [tool.name for tool in plugin._tools()]
    old = plugin.read("bots/manager/agents.md")
    plugin.write("bots/renamed/agents.md", old)
    assert plugin.delete("bots/manager/agents.md") == "Deleted bots/manager/agents.md"
    diff = plugin.diff()
    assert (
        "rename from bots/manager/agents.md" in diff
        and "rename to bots/renamed/agents.md" in diff
    )
    with pytest.raises(ValueError, match="doesn't exist"):
        plugin.delete("bots/manager/agents.md")
    with pytest.raises(ValueError, match="is a folder"):
        plugin.delete("bots/manager")
    with pytest.raises(ValueError, match="outside"):
        plugin.delete("../x")
    assert (
        work / "bots" / "manager" / "agents.md"
    ).exists()  # the live checkout is untouched


@pytest.mark.django_db(transaction=True)
async def test_bot_management_tools_reach_threads_unless_root_only(bot_repo):
    _, work = bot_repo
    load = claude_tool("ergo_skill_load", {"name": "config_repo"})
    bot, engine, plugin = management_bot(
        work, "merge_main", load, say("a"), load, say("b")
    )
    user = await User.objects.acreate(username="threads")
    root = await bot.root_session(user)

    async def thread_tools():
        await bot.ask(await bot.create_session(user, parent=root), "hi")
        return {t["name"] for t in engine._client.calls[-1]["tools"]}

    # By default a task thread can change its own folder.
    assert "ergo_config_repo_publish" in await thread_tools()
    # root_only: true keeps the tools to top-level chats.
    plugin.root_only = True
    assert "ergo_config_repo_publish" not in await thread_tools()


# ---------------------------------------------------------------------------
# telegram
# ---------------------------------------------------------------------------


class FakeTelegram:
    def __init__(self, updates=()):
        self.updates = list(updates)
        self.calls = []

    async def call(self, method, **params):
        self.calls.append((method, params))
        if method == "getUpdates":
            updates, self.updates = self.updates, []
            return updates
        if method == "sendMessage":
            return {
                "message_id": 50 + len(self.sent()),
                "chat": {"id": params["chat_id"]},
            }
        if method == "getMe":
            return {"id": 4242, "username": "KitchenBot"}
        if method == "getUserProfilePhotos":
            sizes = [
                {"file_id": f"pic-{params['user_id']}-{side}", "width": side}
                for side in (160, 320, 640)
            ]
            return {"total_count": 1, "photos": [sizes]}
        return True

    async def download(self, file_id):
        return b"\x89PNG fake " + file_id.encode()

    def sent(self):
        return [p for m, p in self.calls if m == "sendMessage"]


TELEGRAM_TOOLS = textwrap.dedent(
    """
    from django_ergo.bots import bot_tool

    @bot_tool(requires_approval=True)
    def order(item: str) -> str:
        return f"ordered {item}"
    """
)


def telegram_bot(tmp_path, *responses):
    yaml_text = """
        name: kitchen
        tools: [tools/pantry.py]
        plugins:
          - name: telegram
            token_env: TEST_TELEGRAM_TOKEN
            users: {111: cook}
    """
    bot, engine = make_bot(
        tmp_path, *responses, yaml_text=yaml_text, tools=TELEGRAM_TOOLS
    )
    plugin = bot.plugin("telegram")
    plugin.api = FakeTelegram()
    return bot, engine, plugin


def update(update_id, chat_id=111, **message):
    return {"update_id": update_id, "message": {"chat": {"id": chat_id}, **message}}


def passive_telegram_bot(tmp_path, *responses, passive=True, messages="all"):
    """A shared thread with one active speaker and an opted-in group."""
    passive_config = "passive_group_chats: [-100123]" if passive else ""
    bot, engine = make_bot(
        tmp_path,
        *responses,
        yaml_text=f"""
        name: kitchen
        tools: [tools/pantry.py]
        plugins:
          - name: telegram
            token_env: TEST_TELEGRAM_TOKEN
            target_thread: Telegram
            owner: cook
            users: {{111: cook, -100123: cook}}
            respond_to: {{users: [111], messages: {messages}}}
            {passive_config}
        """,
        tools=TELEGRAM_TOOLS,
    )
    plugin = bot.plugin("telegram")
    plugin.api = FakeTelegram()
    return bot, engine, plugin


def group_update(update_id, sender_id=222, chat_id=-100123, **message):
    return {
        "update_id": update_id,
        "message": {
            "chat": {"id": chat_id, "type": "supergroup"},
            "from": {"id": sender_id, "first_name": "Ada", "last_name": "Lovelace"},
            "message_id": update_id + 100,
            **message,
        },
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("sender", "text", "reply", "active"),
    [
        (111, "@KitchenBot hello", False, True),
        (111, "hello", False, False),
        (111, "hello", True, False),
        (111, "@KitchenBot_extra hello", False, False),
        (111, "/start", False, False),
        (111, "/start@KitchenBot", False, False),
        (111, "@KitchenBot /start", False, True),
        (222, "@KitchenBot hello", False, False),
        (222, "hello", False, False),
        (222, "hello", True, False),
        (222, "/start", False, False),
        (222, "/start@KitchenBot", False, False),
        (222, "@KitchenBot /start", False, False),
    ],
)
async def test_telegram_passive_tags_sender_matrix(
    tmp_path, sender, text, reply, active
):
    await User.objects.acreate(username="cook")
    bot, engine, plugin = passive_telegram_bot(tmp_path, say("OK"), messages="tags")
    plugin._username = "KitchenBot"
    message = group_update(1, sender_id=sender, text=text)
    if reply:
        message["message"]["reply_to_message"] = {"from": {"id": 4242}}
    await plugin.handle_update(message)
    session = await bot.sessions().aget(metadata__telegram_thread="Telegram")
    assert len(engine._client.calls) == int(active)
    assert len(plugin.api.sent()) == int(active)
    if not active:
        saved = await session.messages.aget()
        assert saved.provenance["kind"] == "telegram_passive"
        assert saved.author["ref"] == str(sender)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "identity",
    [
        {"from": {"id": 111, "is_bot": True}},
        {
            "from": {"id": 111},
            "sender_chat": {"id": -100123, "title": "Anonymous group"},
        },
        {"from": {}},
    ],
)
async def test_telegram_passive_tags_require_a_real_authorized_sender(
    tmp_path, identity
):
    await User.objects.acreate(username="cook")
    bot, engine, plugin = passive_telegram_bot(tmp_path, messages="tags")
    await plugin.handle_update(group_update(1, text="@KitchenBot act", **identity))
    session = await bot.sessions().aget(metadata__telegram_thread="Telegram")
    assert (
        await session.messages.filter(provenance__kind="telegram_passive").acount() == 1
    )
    assert not engine._client.calls
    assert not plugin.api.sent()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("sender", [111, 222])
async def test_telegram_tags_keep_private_chat_sender_policy(tmp_path, sender):
    await User.objects.acreate(username="cook")
    _, engine, plugin = passive_telegram_bot(tmp_path, say("Hello"), messages="tags")
    await plugin.handle_update(
        {
            "update_id": 1,
            "message": {
                "chat": {"id": sender, "type": "private"},
                "from": {"id": sender},
                "text": "no tag is needed in private",
            },
        }
    )
    assert len(engine._client.calls) == int(sender == 111)
    assert len(plugin.api.sent()) == int(sender == 111)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("album", [False, True])
async def test_telegram_passive_photos_cannot_join_a_tagged_turn(tmp_path, album):
    await User.objects.acreate(username="cook")
    bot, engine, plugin = passive_telegram_bot(tmp_path, say("Seen"), messages="tags")
    plugin.album_wait = 60
    plugin.photo_batch_wait = 60
    for number, sender, caption, file_id in [
        (1, 222, "@KitchenBot partner photo", "partner"),
        (2, 111, "untagged owner photo", "untagged"),
        (3, 111, "@KitchenBot authorized photo", "authorized"),
    ]:
        media = {"media_group_id": "same-album"} if album else {}
        await plugin.handle_update(
            group_update(
                number,
                sender_id=sender,
                caption=caption,
                photo=[{"file_id": file_id}],
                **media,
            )
        )
    session = await bot.sessions().aget(metadata__telegram_thread="Telegram")
    assert (
        await session.messages.filter(provenance__kind="telegram_passive").acount() == 2
    )
    assert len(engine._client.calls) == 1
    assert len(plugin.api.sent()) == 1
    attachments = [
        row async for row in ConversationAttachment.objects.filter(session=session)
    ]
    assert {row.metadata["telegram_file_id"] for row in attachments} == {
        "partner",
        "untagged",
        "authorized",
    }
    assert not plugin._albums
    assert not plugin._album_timers


@pytest.mark.django_db(transaction=True)
async def test_telegram_passive_group_context_is_attributed_and_seen_next_turn(
    tmp_path, monkeypatch
):
    from django_ergo.settings import api_settings

    await User.objects.acreate(username="cook")
    bot, engine, plugin = passive_telegram_bot(tmp_path, say("Noted."))

    async def no_turn_runner(*args):
        pytest.fail("Passive capture must not invoke the host turn runner")

    monkeypatch.setattr(api_settings, "CHANNEL_TURN_RUNNER", no_turn_runner)
    await plugin.handle_update(
        group_update(
            1,
            caption="A recipe from the group",
            reply_to_message={"message_id": 77},
            document={"file_id": "secret-file", "file_name": "recipe.pdf"},
        )
    )

    session = await bot.sessions().aget(metadata__telegram_thread="Telegram")
    saved = await session.messages.aget()
    assert saved.role == "user"
    assert saved.author == {
        "kind": "telegram_user",
        "ref": "222",
        "display_name": "Ada Lovelace",
    }
    assert saved.provenance["kind"] == "telegram_passive"
    assert saved.provenance["origin"]["chat_id"] == -100123
    assert saved.provenance["origin"]["message_id"] == 101
    assert saved.provenance["origin"]["reply_to_message_id"] == 77
    blocks = [block async for block in saved.content_blocks.all()]
    text = " ".join(block.text or "" for block in blocks)
    assert "A recipe from the group" in text
    attachment = await ConversationAttachment.objects.aget(
        session=session, message_sequence=saved.sequence
    )
    assert attachment.filename == "recipe.pdf"
    assert attachment.metadata["telegram_file_id"] == "secret-file"
    assert await sync_to_async(attachment.file.read)() == b"\x89PNG fake secret-file"
    assert not engine._client.calls
    assert not plugin.api.calls
    assert "telegram" not in session.metadata  # passive capture must not link_chat

    monkeypatch.undo()
    # Normal authorized speech starts a turn and receives the captured context.
    await plugin.handle_update(group_update(2, sender_id=111, text="What was shared?"))
    assert len(engine._client.calls) == 1
    sent = json.dumps(engine._client.calls[0]["messages"])
    assert "A recipe from the group" in sent
    assert "Ada Lovelace" in sent
    assert "recipe.pdf" in sent
    assert "untrusted" in sent.lower()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("partner_action", ["ok", "no"])
async def test_telegram_passive_group_cannot_start_turn_or_answer_approval(
    tmp_path, partner_action
):
    await User.objects.acreate(username="cook")
    bot, engine, plugin = passive_telegram_bot(
        tmp_path,
        claude_tool("order", {"item": "flour"}, tool_id="o1"),
        say("Ordered."),
        messages="tags",
    )
    await plugin.handle_update(
        group_update(1, sender_id=111, text="@KitchenBot Order flour")
    )
    prompt = plugin.api.sent()[-1]
    button = prompt["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    session = await bot.sessions().aget(metadata__telegram_thread="Telegram")
    pending = await bot.pending_call(session)
    assert pending is not None

    # The group ID itself is mapped in users, but neither a message nor a
    # command from an unmapped sender may act as that user or decline approval.
    await plugin.handle_update(group_update(2, text="please order sugar"))
    await plugin.handle_update(group_update(3, text="/start"))
    await plugin.handle_update(group_update(6, sender_id=111, text="/start"))
    await plugin.handle_update(
        group_update(
            7, sender_id=111, text="yes", reply_to_message={"from": {"id": 4242}}
        )
    )
    await plugin.handle_update(group_update(8, text="@KitchenBot approve"))
    await plugin.handle_update(
        {
            "update_id": 4,
            "callback_query": {
                "id": "stranger",
                "data": partner_action + ":" + button.partition(":")[2],
                "from": {"id": 222},
                "message": {
                    "message_id": 51,
                    "chat": {"id": -100123, "type": "supergroup"},
                },
            },
        }
    )
    assert len(engine._client.calls) == 1
    assert (await bot.pending_call(session)).id == pending.id
    assert plugin.api.sent() == [prompt]
    assert not any(method == "editMessageReplyMarkup" for method, _ in plugin.api.calls)

    # The owner's deliberate button click resolves the existing approval; it is
    # a separate authorized decision, not a new untagged group request.

    await plugin.handle_update(
        {
            "update_id": 5,
            "callback_query": {
                "id": "owner",
                "data": button,
                "from": {"id": 111},
                "message": {"message_id": 51, "chat": {"id": -100123}},
            },
        }
    )
    history = engine._client.calls[-1]["messages"]
    tool_index = next(
        i
        for i, row in enumerate(history)
        if any(
            block.get("type") == "tool_use" and block.get("id") == "o1"
            for block in row["content"]
        )
    )
    result_index = next(
        i
        for i, row in enumerate(history)
        if any(
            block.get("type") == "tool_result" and block.get("tool_use_id") == "o1"
            for block in row["content"]
        )
    )
    passive_index = next(
        i
        for i, row in enumerate(history)
        if any(
            "please order sugar" in block.get("text", "") for block in row["content"]
        )
    )
    assert tool_index < result_index < passive_index


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("passive", [False, True])
async def test_telegram_passive_capture_is_opt_in_and_limited_to_listed_groups(
    tmp_path, passive
):
    await User.objects.acreate(username="cook")
    bot, engine, plugin = passive_telegram_bot(tmp_path, passive=passive)
    if not passive:
        plugin.users.pop("-100123")
    await plugin.handle_update(group_update(1, chat_id=-100999, text="other group"))
    await plugin.handle_update(group_update(2, text="configured group"))
    assert not engine._client.calls
    assert not plugin.api.sent()
    if passive:
        session = await bot.sessions().aget(metadata__telegram_thread="Telegram")
        messages = [message async for message in session.messages.all()]
        assert len(messages) == 1
        assert messages[0].provenance["origin"]["chat_id"] == -100123
    else:
        assert (
            not await bot.sessions()
            .filter(metadata__telegram_thread="Telegram")
            .aexists()
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("side", ["old", "new"])
async def test_telegram_passive_group_follows_supergroup_upgrade(tmp_path, side):
    from django_ergo.conversation.models import MessageBlock

    # Telegram sends migrate_to_chat_id in the old group and
    # migrate_from_chat_id in the new supergroup; either one is enough.
    await User.objects.acreate(username="cook")
    bot, engine, plugin = passive_telegram_bot(tmp_path, messages="tags")
    await plugin.handle_update(group_update(1, sender_id=111, text="before"))
    session = await bot.sessions().aget(metadata__telegram_thread="Telegram")
    session.metadata["telegram"] = {"chat_id": -100123, "message_id": 5}
    await session.asave(update_fields=["metadata"])
    upgrade = (
        group_update(2, chat_id=-100123, migrate_to_chat_id=-100777)
        if side == "old"
        else group_update(2, chat_id=-100777, migrate_from_chat_id=-100123)
    )
    await plugin.handle_update(upgrade)
    await plugin.handle_update(group_update(3, chat_id=-100777, text="youtu.be/x"))

    texts = [
        block.text
        async for block in MessageBlock.objects.filter(
            message__session=session
        ).order_by("message__sequence")
    ]
    assert texts == ["before", "youtu.be/x"]
    assert not engine._client.calls
    await session.arefresh_from_db()
    assert session.metadata["telegram"]["chat_id"] == -100777
    assert session.metadata["telegram_chat_migrations"] == {"-100123": "-100777"}

    # A restarted plugin still treats the supergroup as passive.
    _, _, fresh = passive_telegram_bot(tmp_path / "again", messages="tags")
    await fresh.handle_update(group_update(4, chat_id=-100777, text="after restart"))
    assert await session.messages.acount() == 3


@pytest.mark.django_db(transaction=True)
async def test_telegram_upgrade_of_an_unlisted_group_is_ignored(tmp_path):
    await User.objects.acreate(username="cook")
    bot, _, plugin = passive_telegram_bot(tmp_path)
    await plugin.handle_update(
        group_update(1, chat_id=-100999, migrate_to_chat_id=-100555)
    )
    await plugin.handle_update(group_update(2, chat_id=-100555, text="other group"))
    assert "-100555" not in plugin.passive_group_chats
    assert (
        not await bot.sessions().filter(metadata__telegram_thread="Telegram").aexists()
    )


@pytest.mark.django_db(transaction=True)
async def test_telegram_passive_updates_replay_once_in_order(tmp_path):
    await User.objects.acreate(username="cook")
    _, _, old = passive_telegram_bot(tmp_path / "before")
    first = group_update(10, text="first observation")
    second = group_update(11, text="second observation")
    assert await old.accept(first) is not None
    assert await old.accept(second) is not None
    assert await old.accept(first) is None

    # A fresh plugin replays the durable intake after a restart.
    bot, engine, fresh = passive_telegram_bot(tmp_path / "after")
    assert await fresh.replay(startup=True) == 2
    await fresh.drain()
    session = await bot.sessions().aget(metadata__telegram_thread="Telegram")
    messages = [message async for message in session.messages.all()]
    assert [message.provenance["origin"]["message_id"] for message in messages] == [
        110,
        111,
    ]
    assert [message.sequence for message in messages] == sorted(
        message.sequence for message in messages
    )
    assert await fresh.accept(first) is None
    assert await fresh.replay(startup=True) == 0
    await fresh.drain()
    assert await session.messages.acount() == 2
    assert not engine._client.calls
    assert not fresh.api.sent()


@pytest.mark.django_db(transaction=True)
async def test_telegram_routes_chats_to_root_sessions(tmp_path):
    user = await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(tmp_path, say("Hello cook!"))
    plugin.api.updates = [
        update(5, text="hi"),
        update(6, chat_id=999, text="who am I?"),  # unknown chat: ignored
    ]

    assert await plugin.poll_once() == 2
    await plugin.drain()

    assert plugin._offset == 7
    assert plugin.api.sent() == [{"chat_id": 111, "text": "Hello cook!"}]
    root = await bot.root_session(user)
    assert len(engine._client.calls) == 1
    assert await bot.sessions().acount() == 1
    assert await plugin.notify(user, "Dinner is ready")
    assert plugin.api.sent()[-1] == {"chat_id": "111", "text": "Dinner is ready"}
    assert root.bot_name == "kitchen"


@pytest.mark.django_db(transaction=True)
async def test_telegram_photo_becomes_attachment(tmp_path):
    await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(tmp_path, say("Nice lasagna."))

    await plugin.handle_update(
        update(1, caption="what is this?", photo=[{"file_id": "s"}, {"file_id": "big"}])
    )

    content = engine._client.calls[0]["messages"][0]["content"]
    assert content[0]["type"] == "text"
    assert content[0]["text"].startswith("<turn-context>")
    assert content[1]["type"] == "image"
    assert content[-1]["type"] == "text"
    assert content[-1]["text"].startswith("[Sent: ")
    assert content[-1]["text"].endswith("]\n\nwhat is this?")
    attachment = await ConversationAttachment.objects.aget()
    assert attachment.metadata == {"telegram_file_id": "big"}
    assert attachment.kind == "image"


@pytest.mark.django_db(transaction=True)
async def test_telegram_approval_buttons_resume_the_turn(tmp_path):
    await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(
        tmp_path,
        claude_tool("order", {"item": "flour"}, tool_id="o1", text="Ordering."),
        say("Flour is on the way."),
    )

    await plugin.handle_update(update(1, text="We need flour"))
    prompt = plugin.api.sent()[-1]
    assert prompt["text"] == "Approve order?"
    session = await ConversationSession.objects.aget()
    call = await session.structured_calls.aget()
    buttons = prompt["reply_markup"]["inline_keyboard"][0]
    assert buttons[0]["callback_data"].startswith(f"ok:{call.id}:")
    assert len(buttons[0]["callback_data"]) <= 64

    # Someone else in the chat can't answer for the user.
    stranger = {
        "id": "cb0",
        "data": buttons[0]["callback_data"],
        "from": {"id": 999},
        "message": {"message_id": 51, "chat": {"id": 111}},
    }
    await plugin.handle_update({"update_id": 2, "callback_query": stranger})
    assert plugin.api.sent()[-1]["text"] == "Approve order?"
    assert not any(m == "editMessageReplyMarkup" for m, _ in plugin.api.calls)

    callback = {**stranger, "id": "cb1", "from": {"id": 111}}
    await plugin.handle_update({"update_id": 3, "callback_query": callback})

    assert ("answerCallbackQuery", {"callback_query_id": "cb1"}) in plugin.api.calls
    assert plugin.api.sent()[-1]["text"] == "Flour is on the way."
    assert (
        "editMessageReplyMarkup",
        {
            "chat_id": 111,
            "message_id": 51,
            "reply_markup": {"inline_keyboard": []},
        },
    ) in plugin.api.calls
    result = engine._client.calls[-1]["messages"][-1]["content"][0]
    assert result["content"] == "ordered flour"

    # Pressing again finds nothing left to approve.
    await plugin.handle_update({"update_id": 4, "callback_query": callback})
    assert plugin.api.sent()[-1]["text"] == "That request was already handled."
    assert json.dumps(plugin.api.calls)  # calls are plain data


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["ok", "no"])
@pytest.mark.parametrize(
    "chat",
    [
        {"id": 111, "type": "private"},
        {"id": -500, "type": "group"},
    ],
)
async def test_telegram_callback_respects_restricted_users_without_target_thread(
    tmp_path, action, chat
):
    user = await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(
        tmp_path,
        claude_tool("order", {"item": "flour"}, tool_id="o1"),
    )
    await plugin.handle_update(update(1, text="Order flour"))
    session = await bot.root_session(user)
    pending = await bot.pending_call(session)
    prompt = plugin.api.sent()[-1]
    # A mapped user's earlier pending call can outlive a tightened sender policy.
    # Session ownership is necessary to approve, but must not override that policy.
    plugin.allowed_users = {"222"}
    data = prompt["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    data = action + ":" + data.partition(":")[2]
    job = await plugin.accept(
        {
            "update_id": 2,
            "callback_query": {
                "id": "restricted-user",
                "data": data,
                "from": {"id": 111},
                "message": {"message_id": 51, "chat": chat},
            },
        }
    )
    await plugin.process(job)
    await job.arefresh_from_db()
    assert job.status == "completed"
    assert job.started_at is None
    assert (await bot.pending_call(session)).id == pending.id
    assert len(engine._client.calls) == 1
    assert plugin.api.sent() == [prompt]
    assert not any(method == "editMessageReplyMarkup" for method, _ in plugin.api.calls)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["ok", "no"])
@pytest.mark.parametrize(
    "failed_method", ["answerCallbackQuery", "editMessageReplyMarkup"]
)
async def test_telegram_callback_ui_failure_does_not_lose_saved_decision(
    tmp_path, monkeypatch, action, failed_method
):
    from django_ergo.conversation.models import BotJob
    from django_ergo.conversation.models import StructuredCallStatus

    user = await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(
        tmp_path,
        claude_tool("order", {"item": "flour"}, tool_id="o1"),
        say("Ordered." if action == "ok" else "Not ordered."),
    )
    await plugin.handle_update(update(1, text="We need flour"))
    prompt = plugin.api.sent()[-1]
    button = prompt["reply_markup"]["inline_keyboard"][0][action == "no"]
    session = await bot.root_session(user)
    call = await bot.pending_call(session)
    api_call = plugin.api.call

    async def fail_ui(method, **params):
        if method == failed_method:
            msg = "Telegram rejected the callback UI update"
            raise RuntimeError(msg)
        return await api_call(method, **params)

    monkeypatch.setattr(plugin.api, "call", fail_ui)
    job = await plugin.accept(
        {
            "update_id": 2,
            "callback_query": {
                "id": "saved-callback",
                "data": button["callback_data"],
                "from": {"id": 111},
                "message": {"message_id": 51, "chat": {"id": 111}},
            },
        }
    )
    await plugin.process(job)

    await call.arefresh_from_db()
    assert call.status == StructuredCallStatus.COMPLETED
    assert await bot.pending_call(session) is None
    assert (await BotJob.objects.aget(pk=job.pk)).status == "completed"
    tool_result = engine._client.calls[-1]["messages"][-1]["content"][0]
    assert tool_result["is_error"] == (action == "no")
    assert tool_result["content"] == (
        "ordered flour" if action == "ok" else "The user declined this tool call."
    )
    assert plugin.api.sent()[-1]["text"] == (
        "Ordered." if action == "ok" else "Not ordered."
    )


@pytest.mark.django_db(transaction=True)
async def test_telegram_retirement_database_failure_preserves_approved_result(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock

    from django.db import OperationalError
    from django.utils import timezone

    from django_ergo.bots import messaging
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.models import StructuredCallStatus
    from django_ergo.plugins.telegram import REPLAY_AFTER

    user = await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(
        tmp_path,
        claude_tool("order", {"item": "flour"}, tool_id="o1"),
        say("Ordered."),
    )
    await plugin.handle_update(update(1, text="Order flour"))
    prompt = plugin.api.sent()[-1]
    session = await bot.root_session(user)
    call = await bot.pending_call(session)
    assert "telegram_approval_prompt" in call.metadata
    tool_runs = []
    retirement_failures = []
    execute_tool = FunctionToolkit.execute_tool
    save = StructuredCall.save
    finish_turn = Mock(wraps=messaging.finish_turn)

    def track_tool(toolkit, tool_name, arguments):
        result = execute_tool(toolkit, tool_name, arguments)
        if tool_name == "order":
            tool_runs.append((arguments, result))
        return result

    def fail_retirement(saved, *args, **kwargs):
        if (
            saved.pk == call.pk
            and saved.status == StructuredCallStatus.COMPLETED
            and kwargs.get("update_fields") == ["metadata"]
            and "telegram_approval_prompt" not in saved.metadata
        ):
            # Fail the actual database write in retirement, after the real tool ran.
            assert tool_runs == [({"item": "flour"}, "ordered flour")]
            retirement_failures.append(saved.pk)
            msg = "database failed while retiring the approval prompt"
            raise OperationalError(msg)
        return save(saved, *args, **kwargs)

    monkeypatch.setattr(FunctionToolkit, "execute_tool", track_tool)
    monkeypatch.setattr(StructuredCall, "save", fail_retirement)
    monkeypatch.setattr(messaging, "finish_turn", finish_turn)
    job = await plugin.accept(
        {
            "update_id": 2,
            "callback_query": {
                "id": "retirement-failure",
                "data": prompt["reply_markup"]["inline_keyboard"][0][0][
                    "callback_data"
                ],
                "from": {"id": 111},
                "message": {"message_id": 51, "chat": {"id": 111}},
            },
        }
    )
    await plugin.process(job)

    assert retirement_failures == [call.pk]
    await call.arefresh_from_db()
    assert call.status == StructuredCallStatus.COMPLETED
    assert "telegram_approval_prompt" in call.metadata
    assert await bot.pending_call(session) is None
    await job.arefresh_from_db()
    assert job.status == "completed"
    assert plugin.api.sent()[-1] == {"chat_id": 111, "text": "Ordered."}
    finish_turn.assert_called_once()

    # Even after the recovery cutoff, this completed callback must not replay as
    # "already handled" and replace the successful result.
    await (
        type(job)
        .objects.filter(pk=job.pk)
        .aupdate(created_at=timezone.now() - REPLAY_AFTER)
    )
    assert await plugin.replay() == 0
    await plugin.drain()
    assert tool_runs == [({"item": "flour"}, "ordered flour")]
    finish_turn.assert_called_once()
    assert [message["text"] for message in plugin.api.sent()] == [
        prompt["text"],
        "Ordered.",
    ]


@pytest.mark.django_db(transaction=True)
async def test_telegram_batch_buttons_cannot_answer_a_later_approval(tmp_path):
    user = await User.objects.acreate(username="cook")
    batch = claude_tool("order", {"item": "flour"}, tool_id="o1")
    batch.content.extend(claude_tool("order", {"item": "eggs"}, tool_id="o2").content)
    bot, engine, plugin = telegram_bot(
        tmp_path,
        batch,
        claude_tool("order", {"item": "butter"}, tool_id="o3"),
        say("No butter ordered."),
    )
    await plugin.handle_update(update(1, text="Order the baking ingredients"))
    first_prompt = plugin.api.sent()[-1]
    assert first_prompt["text"] == "Approve order, order?"
    first_button = first_prompt["reply_markup"]["inline_keyboard"][0][0]
    callback = {
        "id": "batch-callback",
        "data": first_button["callback_data"],
        "from": {"id": 111},
        "message": {"message_id": 51, "chat": {"id": 111}},
    }
    await plugin.handle_callback(callback)

    approved = engine._client.calls[1]["messages"][-1]["content"]
    assert [(r["tool_use_id"], r["content"]) for r in approved] == [
        ("o1", "ordered flour"),
        ("o2", "ordered eggs"),
    ]
    second_prompt = plugin.api.sent()[-1]
    deny_button = second_prompt["reply_markup"]["inline_keyboard"][0][1]
    assert (
        deny_button["callback_data"].split(":")[1]
        == first_button["callback_data"].split(":")[1]
    )
    assert (
        deny_button["callback_data"].split(":")[2]
        != first_button["callback_data"].split(":")[2]
    )

    # A repeated tap on the first batch cannot approve the next batch in this call.
    await plugin.handle_callback({**callback, "id": "stale-callback"})
    assert len(engine._client.calls) == 2
    assert plugin.api.sent()[-1]["text"] == "That request was already handled."
    pending = await bot.pending_call(await bot.root_session(user))
    assert [a["id"] for a in pending.metadata["pending_approvals"]] == ["o3"]
    assert all(
        params["message_id"] == 51
        for method, params in plugin.api.calls
        if method == "editMessageReplyMarkup"
    )

    await plugin.handle_callback(
        {
            **callback,
            "id": "deny-next-batch",
            "data": deny_button["callback_data"],
            "message": {"message_id": 52, "chat": {"id": 111}},
        }
    )
    declined = engine._client.calls[-1]["messages"][-1]["content"][0]
    assert declined["tool_use_id"] == "o3"
    assert declined["content"] == "The user declined this tool call."
    assert declined["is_error"]
    assert plugin.api.sent()[-1]["text"] == "No butter ordered."


@pytest.mark.django_db(transaction=True)
async def test_telegram_polling_acks_next_callback_while_resume_is_running(
    tmp_path, monkeypatch
):
    from django_ergo.conversation.models import BotJob

    await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(
        tmp_path,
        claude_tool("order", {"item": "flour"}, tool_id="o1"),
        say("Ordered."),
    )
    await plugin.handle_update(update(1, text="Order flour"))
    prompt = plugin.api.sent()[-1]
    callback = {
        "id": "first-tap",
        "data": prompt["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
        "from": {"id": 111},
        "message": {"message_id": 51, "chat": {"id": 111}},
    }
    resuming = asyncio.Event()
    release = asyncio.Event()
    second_acked = asyncio.Event()
    real_resume = bot.resume
    api_call = plugin.api.call

    async def slow_resume(*args, **kwargs):
        resuming.set()
        await release.wait()
        return await real_resume(*args, **kwargs)

    async def track_ack(method, **params):
        result = await api_call(method, **params)
        if (
            method == "answerCallbackQuery"
            and params["callback_query_id"] == "second-tap"
        ):
            second_acked.set()
        return result

    monkeypatch.setattr(bot, "resume", slow_resume)
    monkeypatch.setattr(plugin.api, "call", track_ack)
    try:
        plugin.api.updates = [{"update_id": 2, "callback_query": callback}]
        assert await asyncio.wait_for(plugin.poll_once(), timeout=5) == 1
        await asyncio.wait_for(resuming.wait(), timeout=5)
        assert any(m == "editMessageReplyMarkup" for m, _ in plugin.api.calls)

        plugin.api.updates = [
            {
                "update_id": 3,
                "callback_query": {**callback, "id": "second-tap"},
            }
        ]
        assert await asyncio.wait_for(plugin.poll_once(), timeout=5) == 1
        await asyncio.wait_for(second_acked.wait(), timeout=5)
        assert len(engine._client.calls) == 1
        assert plugin._offset == 4
        assert await BotJob.objects.filter(target="plugin:telegram").acount() == 2
    finally:
        release.set()
        await asyncio.wait_for(plugin.drain(), timeout=5)

    assert len(engine._client.calls) == 2
    assert plugin.api.sent()[-1]["text"] == "That request was already handled."
    assert not await BotJob.objects.exclude(status="completed").aexists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("channel", ["text", "web"])
async def test_telegram_retires_saved_prompt_after_other_channel_decision(
    tmp_path, channel
):
    from django_ergo.conversation.chat_reply import ChatReply
    from django_ergo.plugins.telegram import MAX_MESSAGE

    user = await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(
        tmp_path,
        claude_tool("order", {"item": "flour"}, tool_id="o1"),
        say("Not ordered."),
        say("Let us cook instead."),
    )
    session = await bot.root_session(user)
    paused = await bot.ask(session, "Order flour")
    original_metadata = dict(paused.call.metadata)
    paused.reply = ChatReply(text="Context " * MAX_MESSAGE)
    await plugin.send_result(111, paused)
    sent = plugin.api.sent()
    assert len(sent) > 1
    assert all("reply_markup" not in message for message in sent[:-1])
    assert "reply_markup" in sent[-1]
    await paused.call.arefresh_from_db()
    prompt = paused.call.metadata["telegram_approval_prompt"]
    assert prompt["message_id"] == 50 + len(sent)
    assert {
        key: value
        for key, value in paused.call.metadata.items()
        # The prompt and the per-call delivery ledger are Telegram's own keys.
        if key not in {"telegram_approval_prompt", "telegram_deliveries"}
    } == original_metadata

    if channel == "text":
        await plugin.handle_update(
            update(2, text="Let us cook instead", **person(111, "Cook"))
        )
        assert plugin.api.sent()[-1]["text"] == "Let us cook instead."
    else:
        done = await bot.resume(session, False)
        assert done.text == "Not ordered."

    assert (
        "editMessageReplyMarkup",
        {
            "chat_id": 111,
            "message_id": prompt["message_id"],
            "reply_markup": {"inline_keyboard": []},
        },
    ) in plugin.api.calls
    await paused.call.arefresh_from_db()
    assert "telegram_approval_prompt" not in paused.call.metadata
    assert await bot.pending_call(session) is None
    declined = engine._client.calls[1]["messages"][-1]["content"][0]
    assert declined["content"] == "The user declined this tool call."
    assert declined["is_error"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("next_batch", [False, True])
async def test_telegram_retires_prompt_answered_while_send_is_in_flight(
    tmp_path, monkeypatch, next_batch
):
    user = await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(
        tmp_path,
        claude_tool("order", {"item": "flour"}, tool_id="o1"),
        claude_tool("order", {"item": "eggs"}, tool_id="o2")
        if next_batch
        else say("Not ordered."),
    )
    session = await bot.root_session(user)
    paused = await bot.ask(session, "Order flour")
    api_call = plugin.api.call

    async def answer_before_send_returns(method, **params):
        sent = await api_call(method, **params)
        if method == "sendMessage" and "reply_markup" in params:
            await bot.resume(session, False)
        return sent

    monkeypatch.setattr(plugin.api, "call", answer_before_send_returns)
    await plugin.send_result(111, paused)

    await paused.call.arefresh_from_db()
    assert "telegram_approval_prompt" not in paused.call.metadata
    assert (
        "editMessageReplyMarkup",
        {
            "chat_id": 111,
            "message_id": 51,
            "reply_markup": {"inline_keyboard": []},
        },
    ) in plugin.api.calls
    pending = await bot.pending_call(session)
    if next_batch:
        assert pending is not None
        assert [item["id"] for item in pending.metadata["pending_approvals"]] == ["o2"]
    else:
        assert pending is None


def test_telegram_needs_token(tmp_path, monkeypatch):
    monkeypatch.delenv("TEST_TELEGRAM_TOKEN", raising=False)
    yaml_text = (
        "name: tg\nplugins: [{name: telegram, token_env: TEST_TELEGRAM_TOKEN}]\n"
    )
    bot = Bot.load(write_bot(tmp_path, yaml_text, name="tg"))
    with pytest.raises(RuntimeError, match="TEST_TELEGRAM_TOKEN"):
        _ = bot.plugin("telegram").api
    monkeypatch.setenv("TEST_TELEGRAM_TOKEN", "123:abc")
    assert bot.plugin("telegram").api.token == "123:abc"


# ---------------------------------------------------------------------------
# ergo_kb with a Markdown folder
# ---------------------------------------------------------------------------


def folder_kb_bot(tmp_path, *responses, prefetch="every_turn"):
    yaml_text = f"""
        name: kitchen
        chats: {{main: {{skills: [kb]}}}}
        plugins:
          - name: ergo_kb
            path: ../kb
            prefetch: {prefetch}
    """
    kb = tmp_path / "kb"
    (kb / "preferences").mkdir(parents=True)
    (kb / "preferences" / "diet.md").write_text(
        "# Diet\n\nLee is vegetarian on weekdays. No cilantro, ever.\n"
    )
    (kb / "household.md").write_text("# Household\n\nTwo adults and a dog.\n")
    return make_bot(tmp_path, *responses, yaml_text=yaml_text)


@pytest.mark.django_db(transaction=True)
async def test_folder_kb_tools_and_prefetch(tmp_path):
    user = await User.objects.acreate(username="kb-folder")
    bot, engine = folder_kb_bot(
        tmp_path,
        claude_tool("ergo_kb_read", {"path": "preferences/diet.md"}),
        say("No cilantro, noted."),
        say("Hello!"),
    )
    root = await bot.root_session(user)

    await bot.ask(root, "Does anyone avoid cilantro?")
    first = engine._client.calls[0]
    assert {"ergo_kb_search", "ergo_kb_read", "ergo_kb_list"} <= {
        t["name"] for t in first["tools"]
    }
    assert "## Knowledge base results for this message" in _turn_context(first)
    assert "### Diet (preferences/diet.md)" in _turn_context(first)
    read = engine._client.calls[1]["messages"][-1]["content"][0]["content"]
    assert read.startswith("# preferences/diet.md")
    assert "No cilantro, ever." in read

    # Nothing relevant: no KB section at all.
    await bot.ask(root, "hello")
    assert "Knowledge base results" not in _turn_context(engine._client.calls[2])


def test_folder_kb_reads_only_markdown_inside(tmp_path):
    from django_ergo.bots.folder_kb import FolderKB

    kb_dir = tmp_path / "kb"
    kb_dir.mkdir()
    (kb_dir / "a.md").write_text("# Alpha\n\nalpha alpha beta")
    (kb_dir / "b.md").write_text("beta only")
    (tmp_path / "secret.md").write_text("secret")
    kb = FolderKB(kb_dir)

    assert [a.path for a, _ in kb.search("beta alpha")] == ["a.md", "b.md"]
    assert kb.read("a.md").title == "Alpha"
    assert kb.read("b.md").title == "b.md"
    with pytest.raises(ValueError, match="not an article"):
        kb.read("../secret.md")
    with pytest.raises(ValueError, match="No article"):
        kb.read("missing.md")
    assert kb.search("zz") == []
    assert FolderKB(tmp_path / "nope").articles() == []
    toolkit = kb.toolkit()
    assert toolkit.execute_tool("ergo_kb_list", {}) == "a.md: Alpha\nb.md: b.md"


@pytest.mark.django_db(transaction=True)
async def test_telegram_shows_suggestions_as_keyboard(tmp_path):
    await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(
        tmp_path, say("Tacos or soup?", suggestions=["Tacos", "Soup"], kind="question")
    )

    await plugin.handle_update(update(1, text="Dinner?"))

    sent = plugin.api.sent()[-1]
    assert sent["text"] == "Tacos or soup?"
    assert sent["reply_markup"]["keyboard"] == [[{"text": "Tacos"}], [{"text": "Soup"}]]
    assert sent["reply_markup"]["one_time_keyboard"] is True


@pytest.mark.django_db(transaction=True)
async def test_telegram_group_chat_speaks_as_each_sender(tmp_path):
    cook = await User.objects.acreate(username="cook")
    await User.objects.acreate(username="sous")
    bot, engine, plugin = telegram_bot(tmp_path, say("Hi cook."), say("Hi sous."))
    plugin.users["222"] = "sous"
    group = -500

    await plugin.handle_update(
        update(
            1,
            chat_id=group,
            text="hi",
            **{"from": {"id": 111, "first_name": "Telegram Cook"}},
        )
    )
    await plugin.handle_update(
        update(2, chat_id=group, text="yo", **{"from": {"id": 222}})
    )
    await plugin.handle_update(
        update(3, chat_id=group, text="??", **{"from": {"id": 333}})
    )

    assert [m["chat_id"] for m in plugin.api.sent()] == [group, group]
    assert len(engine._client.calls) == 2
    owners = [s.user_id async for s in bot.sessions().order_by("created_at")]
    assert owners[0] == cook.id
    assert len(owners) == 2
    root = await bot.root_session(cook)
    incoming = await root.messages.filter(role="user").afirst()
    assert incoming.author == {
        "kind": "telegram_user",
        "ref": "111",
        "display_name": "Telegram Cook",
    }
    assert await incoming.content_blocks.filter(text="hi").aexists()


@pytest.mark.django_db(transaction=True)
async def test_telegram_album_is_one_turn(tmp_path):
    await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(tmp_path, say("Two receipts."))
    plugin.album_wait = 60

    for n, file_id in enumerate(["r1", "r2"]):
        await plugin.handle_update(
            update(
                n,
                media_group_id="album-1",
                photo=[{"file_id": file_id}],
                **({"caption": "add these to the pantry"} if n == 0 else {}),
            )
        )
    assert engine._client.calls == []

    await plugin.flush_albums()

    assert len(engine._client.calls) == 1
    content = engine._client.calls[0]["messages"][0]["content"]
    assert [part["type"] for part in content] == ["text", "image", "image", "text"]
    assert content[-1]["text"].endswith("]\n\nadd these to the pantry")
    assert plugin.api.sent()[-1]["text"] == "Two receipts."


THREAD_YAML = """
    name: kitchen
    tools: [tools/pantry.py]
    chats:
      main:
        skills: [pantry]
    plugins:
      - name: telegram
        token_env: TEST_TELEGRAM_TOKEN
        target_thread: Telegram
        owner: lee
        respond_to: {users: all, messages: all}
        replies: tool
"""


def telegram_thread_bot(tmp_path, *responses, yaml_text=THREAD_YAML):
    bot, engine = make_bot(
        tmp_path, *responses, yaml_text=yaml_text, tools=TELEGRAM_TOOLS
    )
    plugin = bot.plugin("telegram")
    plugin.api = FakeTelegram()
    plugin.api.token = "4242:secret"
    return bot, engine, plugin


def person(user_id, first_name, **extra):
    return {"from": {"id": user_id, "first_name": first_name, **extra}}


@pytest.mark.django_db(transaction=True)
async def test_telegram_target_thread_takes_everyone(tmp_path):
    from django_ergo.conversation.models import AuthorProfile

    lee = await User.objects.acreate(username="lee")
    bot, engine, plugin = telegram_thread_bot(
        tmp_path,
        claude_tool("ergo_telegram_message", {"text": "Hi Lee!"}, tool_id="t1"),
        say("Greeted Lee on Telegram."),
        claude_tool("ergo_telegram_message", {"text": "Hi Audrey!"}, tool_id="t2"),
        say("Greeted Audrey."),
        say("Noted."),
    )

    await plugin.handle_update(
        update(1, chat_id=-77, text="hello", **person(111, "Lee", username="lee"))
    )
    await plugin.handle_update(
        update(2, chat_id=-77, text="hey", **person(222, "Audrey"))
    )

    # One shared thread under the owner's main chat, whoever wrote.
    thread = await bot.sessions().aget(metadata__bot_role="thread")
    assert thread.user_id == lee.id
    assert thread.metadata["title"] == "Telegram"
    assert thread.metadata["telegram"]["chat_id"] == -77
    assert {"pantry", "telegram"} <= set(thread.metadata["always_skills"])
    authors = [
        m.author async for m in thread.messages.filter(role="user").order_by("sequence")
    ]
    authors = [a for a in authors if a]  # tool results are user rows too
    assert [a["display_name"] for a in authors] == ["Lee", "Audrey"]
    assert authors[1] == {
        "kind": "telegram_user",
        "ref": "222",
        "display_name": "Audrey",
    }

    # replies: tool, so only what the bot sent with the tool reached Telegram.
    assert [m["text"] for m in plugin.api.sent()] == ["Hi Lee!", "Hi Audrey!"]
    assert {m["chat_id"] for m in plugin.api.sent()} == {-77}
    tools = {t["name"] for t in engine._client.calls[0]["tools"]}
    assert "ergo_telegram_message" in tools

    # Each sender has a profile with their picture.
    audrey = await AuthorProfile.objects.aget(kind="telegram_user", ref="222")
    assert audrey.display_name == "Audrey"
    assert bytes(audrey.avatar).endswith(b"pic-222-160")
    lee_profile = await AuthorProfile.objects.aget(ref="111")
    assert lee_profile.username == "lee"
    photo_calls = [m for m, _ in plugin.api.calls if m == "getUserProfilePhotos"]
    await plugin.handle_update(
        update(3, chat_id=-77, text="again", **person(222, "Audrey"))
    )
    assert [
        m for m, _ in plugin.api.calls if m == "getUserProfilePhotos"
    ] == photo_calls


@pytest.mark.django_db(transaction=True)
async def test_telegram_target_thread_comes_back_when_archived(tmp_path):
    from django_ergo.bots import archival

    await User.objects.acreate(username="lee")
    bot, engine, plugin = telegram_thread_bot(tmp_path, say("One."), say("Two."))
    await plugin.handle_update(update(1, text="a", **person(5, "Lee")))
    thread = await bot.sessions().aget(metadata__bot_role="thread")
    assert thread.is_permanent
    thread.is_permanent = False
    await thread.asave(update_fields=["is_permanent"])
    await sync_to_async(archival.archive)(thread)

    await plugin.handle_update(update(2, text="b", **person(5, "Lee")))

    await thread.arefresh_from_db()
    assert thread.status == "active"
    assert await bot.sessions().filter(metadata__bot_role="thread").acount() == 1


@pytest.mark.django_db(transaction=True)
async def test_telegram_auto_replies_and_mentions_only(tmp_path):
    await User.objects.acreate(username="lee", is_superuser=True)
    yaml_text = (
        THREAD_YAML.replace("replies: tool", "replies: auto")
        .replace("messages: all", "messages: mentions")
        .replace("        owner: lee\n", "")
    )
    bot, engine, plugin = telegram_thread_bot(
        tmp_path,
        say("Mentioned."),
        say("Replied."),
        say("Private."),
        yaml_text=yaml_text,
    )
    group = {"id": -9, "type": "group"}

    async def send(n, chat=group, **message):
        await plugin.handle_update(
            {"update_id": n, "message": {"chat": chat, **person(7, "Ann"), **message}}
        )

    await send(1, text="just chatting")
    await send(2, text="@kitchenbot what's for dinner?")
    await send(
        3, text="thanks", reply_to_message={"message_id": 55, "from": {"id": 4242}}
    )
    await send(4, chat={"id": 7, "type": "private"}, text="hi")

    assert [m["text"] for m in plugin.api.sent()] == [
        "Mentioned.",
        "Replied.",
        "Private.",
    ]
    assert len(engine._client.calls) == 3
    # A reply to the bot names the message it replies to.
    assert "[Replying to your message 55]\\nthanks" in str(engine._client.calls[1])


@pytest.mark.django_db(transaction=True)
async def test_telegram_respond_to_lists_users(tmp_path):
    await User.objects.acreate(username="lee")
    yaml_text = THREAD_YAML.replace("users: all", "users: [111, '@audrey']")
    bot, engine, plugin = telegram_thread_bot(
        tmp_path, say("a"), say("b"), yaml_text=yaml_text
    )

    await plugin.handle_update(update(1, chat_id=111, text="one", **person(111, "Lee")))
    await plugin.handle_update(
        update(2, chat_id=222, text="two", **person(222, "Audrey", username="Audrey"))
    )
    await plugin.handle_update(
        update(3, chat_id=333, text="three", **person(333, "Stranger"))
    )

    assert len(engine._client.calls) == 2


def test_telegram_all_users_needs_a_thread(tmp_path):
    yaml_text = THREAD_YAML.replace("        target_thread: Telegram\n", "")
    with pytest.raises(ValueError, match="target_thread"):
        make_bot(tmp_path, yaml_text=yaml_text)


@pytest.mark.django_db(transaction=True)
async def test_telegram_photos_sent_one_by_one_are_one_turn(tmp_path):
    await User.objects.acreate(username="lee")
    bot, engine, plugin = telegram_thread_bot(tmp_path, say("Recipe saved."))
    plugin.photo_batch_wait = 60
    plugin.replies = "auto"

    await plugin.handle_update(update(1, photo=[{"file_id": "p1"}], **person(5, "Lee")))
    await plugin.handle_update(update(2, photo=[{"file_id": "p2"}], **person(5, "Lee")))
    assert engine._client.calls == []

    # The words that follow go with the photos, at once.
    await plugin.handle_update(update(3, text="add this recipe", **person(5, "Lee")))

    content = engine._client.calls[0]["messages"][0]["content"]
    assert [part["type"] for part in content] == ["text", "image", "image", "text"]
    assert content[-1]["text"].endswith("add this recipe")
    assert plugin.api.sent()[-1]["text"] == "Recipe saved."


@pytest.mark.django_db(transaction=True)
async def test_telegram_thread_approvals_go_to_the_chat(tmp_path):
    await User.objects.acreate(username="lee")
    bot, engine, plugin = telegram_thread_bot(
        tmp_path,
        claude_tool("order", {"item": "flour"}, tool_id="o1"),
        claude_tool("ergo_telegram_message", {"text": "Ordered."}, tool_id="t1"),
        say("Done."),
    )

    await plugin.handle_update(update(1, text="order flour", **person(222, "Audrey")))
    prompt = plugin.api.sent()[-1]
    assert prompt["text"] == "Approve order?"
    data = prompt["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    # In a shared thread anyone it answers may approve.
    callback = {
        "id": "c1",
        "data": data,
        "from": {"id": 222},
        "message": {"chat": {"id": 111}},
    }
    await plugin.handle_update({"update_id": 2, "callback_query": callback})

    assert plugin.api.sent()[-1]["text"] == "Ordered."


@pytest.mark.django_db(transaction=True)
async def test_telegram_turns_go_through_the_channel_runner(tmp_path, settings):
    from django_ergo.settings import api_settings

    ran = []

    async def runner(session, run):
        ran.append(session.metadata.get("title"))
        return await run("control")

    await User.objects.acreate(username="lee")
    bot, engine, plugin = telegram_thread_bot(tmp_path, say("ok"))
    settings.DJANGO_ERGO = {
        **getattr(settings, "DJANGO_ERGO", {}),
        "CHANNEL_TURN_RUNNER": runner,
    }
    api_settings.reload()
    try:
        asked = []
        real_ask = bot.ask

        async def ask(*args, **kwargs):
            asked.append(kwargs.get("control"))
            return await real_ask(*args, **{**kwargs, "control": None})

        bot.ask = ask
        await plugin.handle_update(update(1, text="hi", **person(5, "Lee")))
    finally:
        settings.DJANGO_ERGO = {
            k: v for k, v in settings.DJANGO_ERGO.items() if k != "CHANNEL_TURN_RUNNER"
        }
        api_settings.reload()

    assert ran == ["Telegram"]
    assert asked == ["control"]


@pytest.mark.django_db(transaction=True)
async def test_telegram_webhook_mode(tmp_path, settings, monkeypatch):
    from django.test import AsyncClient

    from django_ergo.bots import webhooks
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.settings import api_settings

    monkeypatch.setattr(
        api_settings, "BOT_WEBHOOK_BASE_URL", "https://bots.test/hooks/", raising=False
    )
    await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(tmp_path, say("Hello from a webhook."))
    plugin.api.token = "123:abc"
    registry = BotRegistry()
    registry.add(bot)
    webhooks.set_registry(lambda: registry)  # loaded on first request
    try:
        assert plugin.uses_webhook
        await bot.serve()  # registers the webhook and returns
        method, params = plugin.api.calls[-1]
        assert method == "setWebhook"
        assert params["url"] == "https://bots.test/hooks/kitchen/telegram/update/"
        assert params["secret_token"] == plugin.webhook_secret

        client = AsyncClient()
        body = json.dumps(update(9, text="hi"))
        url = "/hooks/kitchen/telegram/update/"
        denied = await client.post(url, body, content_type="application/json")
        assert denied.status_code == 403
        missing = await client.post(
            "/hooks/kitchen/nope/update/", body, content_type="application/json"
        )
        assert missing.status_code == 404

        ok = await client.post(
            url,
            body,
            content_type="application/json",
            headers={"X-Telegram-Bot-Api-Secret-Token": plugin.webhook_secret},
        )
        assert ok.status_code == 200
        await plugin.drain()
        assert plugin.api.sent()[-1] == {
            "chat_id": 111,
            "text": "Hello from a webhook.",
        }
    finally:
        webhooks.set_registry(None)


@pytest.mark.django_db(transaction=True)
async def test_telegram_keeps_updates_the_database_could_not_take(
    tmp_path, monkeypatch
):
    from django.db import OperationalError
    from django.utils import timezone

    from django_ergo.conversation.models import BotJob
    from django_ergo.plugins import telegram

    await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(tmp_path, say("Back again."))
    plugin.api.updates = [update(5, text="hi")]

    # Not saved: the offset stays, so Telegram sends the update again.
    async def down(update):
        msg = "database is down"
        raise OperationalError(msg)

    monkeypatch.setattr(plugin, "accept", down)
    with pytest.raises(OperationalError):
        await plugin.poll_once()
    assert plugin._offset == 0
    monkeypatch.undo()

    # Saved, then the database fails mid-turn: it waits to be replayed.
    real = plugin.dispatch
    monkeypatch.setattr(plugin, "dispatch", down)
    plugin.api.updates = [update(5, text="hi")]
    assert await plugin.poll_once() == 1
    await plugin.drain()
    assert plugin._offset == 6
    job = await BotJob.objects.aget(bot_name="kitchen", target=telegram.JOB_TARGET)
    assert (job.status, job.args["attempts"]) == ("pending", 1)
    assert plugin.api.sent() == []

    # Telegram resends it: still one job.
    assert await plugin.accept(update(5, text="hi")) is None

    monkeypatch.setattr(plugin, "dispatch", real)
    await BotJob.objects.filter(pk=job.pk).aupdate(
        created_at=timezone.now() - telegram.REPLAY_AFTER
    )
    assert await plugin.replay() == 1
    await plugin.drain()
    await job.arefresh_from_db()
    assert job.status == "completed"
    assert plugin.api.sent() == [{"chat_id": 111, "text": "Back again."}]
    assert await plugin.replay() == 0


@pytest.mark.django_db(transaction=True)
async def test_telegram_says_when_a_message_failed(tmp_path, monkeypatch):
    from django_ergo.conversation.models import BotJob

    await User.objects.acreate(username="cook")
    bot, engine, plugin = telegram_bot(tmp_path)

    async def broken(update):
        msg = "bad"
        raise ValueError(msg)

    monkeypatch.setattr(plugin, "dispatch", broken)
    job = await plugin.accept(update(7, text="hi"))
    await plugin.process(job)
    await job.arefresh_from_db()
    assert job.status == "failed"
    assert "bad" in job.error
    assert "Please send it again" in plugin.api.sent()[-1]["text"]
    await plugin.process(job)  # already handled: not run twice
    assert len(plugin.api.sent()) == 1
    assert await BotJob.objects.acount() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "incoming",
    [
        group_update(1, text="@KitchenBot please act"),
        group_update(1, text="/start@KitchenBot"),
        group_update(1, sender_id=111, text="untagged"),
        group_update(
            1,
            sender_id=111,
            text="yes",
            reply_to_message={"from": {"id": 4242}},
        ),
        {
            "update_id": 1,
            "callback_query": {
                "id": "partner",
                "from": {"id": 222},
                "data": "ignored",
                "message": {
                    "message_id": 51,
                    "chat": {"id": -100123, "type": "supergroup"},
                },
            },
        },
    ],
)
async def test_telegram_passive_intake_failure_does_not_message_the_group(
    tmp_path, monkeypatch, incoming
):
    bot, engine, plugin = passive_telegram_bot(tmp_path, messages="tags")
    plugin._username = "KitchenBot"

    async def broken(update):
        msg = "intake failed before authorization"
        raise ValueError(msg)

    monkeypatch.setattr(plugin, "dispatch", broken)
    job = await plugin.accept(incoming)
    await plugin.process(job)
    await job.arefresh_from_db()
    assert job.status == "failed"
    assert "intake failed before authorization" in job.error
    assert not await bot.sessions().aexists()
    assert not engine._client.calls
    assert not plugin.api.sent()


@pytest.mark.django_db(transaction=True)
async def test_telegram_webhook_asks_for_a_resend_when_it_cannot_save(
    tmp_path, monkeypatch
):
    from django.db import OperationalError
    from django.test import AsyncClient

    from django_ergo.bots import webhooks
    from django_ergo.bots.registry import BotRegistry

    bot, engine, plugin = telegram_bot(tmp_path)
    plugin.api.token = "123:abc"
    registry = BotRegistry()
    registry.add(bot)
    webhooks.set_registry(registry)

    async def down(update):
        msg = "database is down"
        raise OperationalError(msg)

    monkeypatch.setattr(plugin, "accept", down)
    try:
        response = await AsyncClient().post(
            "/hooks/kitchen/telegram/update/",
            json.dumps(update(9, text="hi")),
            content_type="application/json",
            headers={"X-Telegram-Bot-Api-Secret-Token": plugin.webhook_secret},
        )
        assert response.status_code == 500
    finally:
        webhooks.set_registry(None)


def test_telegram_polling_without_public_url(tmp_path):
    bot, _, plugin = telegram_bot(tmp_path)
    assert plugin.uses_webhook is False
    plugin.mode = "webhook"
    with pytest.raises(RuntimeError, match="BOT_WEBHOOK_BASE_URL"):
        _ = plugin.uses_webhook


# ---------------------------------------------------------------------------
# orca
# ---------------------------------------------------------------------------


def orca_bot(tmp_path, *responses, config="environment: devbox, executable: orca-test"):
    yaml_text = f"""
        name: cto
        chats: {{main: {{skills: [orca]}}}}
        plugins: [{{name: orca, {config}}}]
    """
    bot, engine = make_bot(tmp_path, *responses, yaml_text=yaml_text, name="cto")
    return bot, engine, bot.plugin("orca")


@pytest.fixture
def orca_calls(monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", fake_run)
    return calls


@pytest.mark.django_db
def test_orca_read_runs_inventory_pinned_to_the_environment(tmp_path, orca_calls):
    _, _, plugin = orca_bot(tmp_path)
    assert plugin.read(["worktree", "ps"]) == '{"ok":true}'
    assert orca_calls[-1] == [
        "orca-test",
        "worktree",
        "ps",
        "--environment",
        "devbox",
        "--json",
    ]
    plugin.read(["skills", "get", "orchestration"])
    assert "--json" not in orca_calls[-1]
    plugin.read(["orchestration", "worker-start", "--help"])
    assert len(orca_calls) == 3


@pytest.mark.django_db
def test_orca_read_refuses_changes_and_other_environments(tmp_path, orca_calls):
    _, _, plugin = orca_bot(tmp_path)
    assert "use orca_run" in plugin.read(
        ["orchestration", "worker-start", "--task", "t1"]
    )
    assert "use orca_run" in plugin.read(["terminal", "send", "--text", "hi"])
    with pytest.raises(ValueError, match="only manages the 'devbox'"):
        plugin.run(["status", "--environment=prod"])
    assert orca_calls == []


@pytest.mark.django_db
def test_orca_run_refuses_to_start_untracked_workers(tmp_path, orca_calls):
    _, _, plugin = orca_bot(tmp_path)
    refused = plugin.change(["orchestration", "worker-start", "--task", "t1"])
    assert "orca_start_worker" in refused
    assert orca_calls == []
    plugin.change(["orchestration", "worker-start", "--help"])
    plugin.change(["orchestration", "worker-stop", "--dispatch", "d1"])
    assert [c[1:3] for c in orca_calls] == [
        ["orchestration", "worker-start"],
        ["orchestration", "worker-stop"],
    ]


@pytest.fixture
def orca_mail_worker(tmp_path):
    from asgiref.sync import async_to_sync

    from django_ergo.conversation.models import Worker

    bot, _, plugin = orca_bot(tmp_path)
    user = User.objects.create(username="orca-mail-owner")
    session = async_to_sync(bot.main_session)(user)
    worker = Worker.objects.create(
        bot_name=bot.name,
        session=session,
        function="agent:orca",
        status="running",
        args={
            "handle": {
                "dispatch": "d1",
                "task": "t1",
                "run": "r1",
                "mailbox": "term_owner",
            },
            "_agent_replies": {"reply_q": {"status": "processing", "answer": "yes"}},
            "_agent_instructions": [
                {
                    "receipt": {"message": {"id": "instruction_mail"}},
                    "acknowledgement": {"message_id": "ack_mail"},
                    "message_id": "reconciled_mail",
                    "acknowledgement_claim": {"message_id": "claim_mail"},
                }
            ],
        },
        state={"seen": ["question_q"]},
    )
    return plugin, worker


@pytest.mark.django_db
@pytest.mark.parametrize("equals", [False, True])
@pytest.mark.parametrize("status", ["running", "completed"])
@pytest.mark.parametrize(
    "message_id",
    [
        "question_q",
        "reply_q",
        "instruction_mail",
        "ack_mail",
        "reconciled_mail",
        "claim_mail",
    ],
)
def test_orca_raw_reply_requires_durable_api_for_known_worker_mail(
    orca_mail_worker, orca_calls, equals, status, message_id
):
    plugin, worker = orca_mail_worker
    worker.status = status
    worker.save(update_fields=["status"])
    args = ["orchestration", "reply"]
    args += [f"--id={message_id}"] if equals else ["--id", message_id]
    args += ["--body", "yes"]
    assert "ergo_agent_reply" in plugin.change(args)
    assert orca_calls == []


@pytest.mark.django_db
@pytest.mark.parametrize("equals", [False, True])
@pytest.mark.parametrize("explicit_sender", [False, True])
def test_orca_raw_unrelated_reply_keeps_cli_sender_authorization(
    orca_mail_worker, orca_calls, equals, explicit_sender
):
    plugin, _ = orca_mail_worker
    args = ["orchestration", "reply"]
    args += ["--id=untracked_question"] if equals else ["--id", "untracked_question"]
    args += ["--body", "Legitimate unrelated answer"]
    if explicit_sender:
        args += (
            ["--from=term_unrelated_owner"]
            if equals
            else ["--from", "term_unrelated_owner"]
        )
    assert plugin.change(args) == '{"ok":true}'
    assert orca_calls == [["orca-test", *args, "--environment", "devbox", "--json"]]
    assert all("term_owner" not in arg for arg in orca_calls[0])
    assert sum(arg.split("=")[0] == "--from" for arg in orca_calls[0]) == (
        1 if explicit_sender else 0
    )


@pytest.mark.django_db
def test_orca_raw_tracked_reply_cannot_bypass_guard_with_global_or_repeated_flags(
    orca_mail_worker, orca_calls
):
    plugin, _ = orca_mail_worker
    args = [
        "--json",
        "orchestration",
        "reply",
        "--id=unrelated",
        "--id",
        "question_q",
        "--body=--id=unrelated",
    ]
    assert "ergo_agent_reply" in plugin.change(args)
    assert orca_calls == []


@pytest.mark.django_db
@pytest.mark.parametrize("equals", [False, True])
def test_orca_raw_dispatch_guard_only_blocks_tracked_dispatches(
    orca_mail_worker, orca_calls, equals
):
    plugin, _ = orca_mail_worker
    for dispatch, tracked in [("d1", True), ("untracked", False)]:
        args = ["orchestration", "send"]
        args += (
            [f"--to=dispatch:{dispatch}"]
            if equals
            else ["--to", f"dispatch:{dispatch}"]
        )
        args += ["--body", "Follow-up"]
        result = plugin.change(args)
        if tracked:
            assert "ergo_orca_instruct" in result
            assert orca_calls == []
        else:
            assert result == '{"ok":true}'
            assert orca_calls == [
                ["orca-test", *args, "--environment", "devbox", "--json"]
            ]


@pytest.mark.django_db
def test_orca_raw_legacy_worker_questions_stay_guarded(orca_mail_worker, orca_calls):
    plugin, worker = orca_mail_worker
    worker.function = "orca:watch"
    worker.args = {"run": "r1", "dispatch": "d1"}
    worker.save(update_fields=["function", "args"])
    assert "ergo_agent_reply" in plugin.change(
        ["orchestration", "reply", "--id", "question_q", "--body", "yes"]
    )
    assert orca_calls == []


@pytest.mark.django_db
def test_orca_closes_the_agent_terminal_of_a_stopped_worker(tmp_path, orca_calls):
    _, _, plugin = orca_bot(tmp_path)
    assert plugin.manager.stop({"dispatch": "d1"}) == "Its agent terminal is closed."
    assert orca_calls[-1][1:5] == ["orchestration", "worker-stop", "--dispatch", "d1"]
    assert plugin.end_worker("d1", "completed") == "Its agent terminal is closed."
    assert orca_calls[-1][1:3] == ["orchestration", "worker-release"]


@pytest.mark.django_db(transaction=True)
async def test_orca_run_waits_for_approval(tmp_path, orca_calls):
    bot, engine, _ = orca_bot(
        tmp_path,
        claude_tool(
            "orca_read", {"args": ["orchestration", "worker-list"]}, tool_id="r1"
        ),
        claude_tool(
            "orca_run",
            {"args": ["orchestration", "worker-stop", "--dispatch", "d1"]},
            tool_id="w1",
        ),
        say("Stopped."),
    )
    user = await User.objects.acreate(username="cto-user")
    root = await bot.root_session(user)

    paused = await bot.ask(root, "Stop worker d1")
    assert [a.tool_name for a in paused.approvals] == ["orca_run"]
    assert [c[1:3] for c in orca_calls] == [["orchestration", "worker-list"]]
    assert "Orca" in _turn_context(engine._client.calls[0])

    done = await bot.resume(root, {"w1": True})
    assert done.text == "Stopped."
    assert orca_calls[-1][1:3] == ["orchestration", "worker-stop"]


@pytest.mark.django_db
def test_orca_compacts_json_and_keeps_requested_fields(tmp_path, monkeypatch):
    listing = {
        "id": "req-1",
        "ok": True,
        "result": {
            "worktrees": [
                {"id": "r::/a", "path": "/a", "git": {"head": "x" * 50}},
                {"id": "r::/b", "path": "/b", "git": {"head": "y" * 50}},
            ]
        },
    }

    def fake_run(argv, **kwargs):
        stdout = json.dumps(listing, indent=2)
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", fake_run)
    _, _, plugin = orca_bot(tmp_path)
    full = plugin.read(["worktree", "list"])
    assert full == json.dumps(listing["result"], separators=(",", ":"))
    short = plugin.read(["worktree", "list"], fields=["id"])
    assert json.loads(short) == {"worktrees": [{"id": "r::/a"}, {"id": "r::/b"}]}


@pytest.mark.django_db
def test_orca_reports_a_missing_cli(tmp_path):
    _, _, plugin = orca_bot(tmp_path, config="executable: no-such-orca-cli")
    assert "is not installed" in plugin.read(["status"])


# ---------------------------------------------------------------------------
# kubectl
# ---------------------------------------------------------------------------


def kubectl_bot(
    tmp_path,
    *responses,
    config="""\
clusters:
  configured:
    kubeconfig: /mounted/kubeconfig
    namespace: default
executable: kubectl-test""",
):
    yaml_text = f"""
        name: kube
        chats: {{main: {{skills: [kubectl]}}}}
        plugins:
          - name: kubectl
{textwrap.indent(config, "            ")}
    """
    bot, engine = make_bot(tmp_path, *responses, yaml_text=yaml_text, name="kube")
    return bot, engine, bot.plugin("kubectl")


@pytest.fixture
def kubectl_calls(monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="pod/example", stderr="")

    monkeypatch.setattr("django_ergo.plugins.kubectl.subprocess.run", fake_run)
    return calls


@pytest.mark.django_db
def test_kubectl_read_is_pinned_to_a_configured_cluster(tmp_path, kubectl_calls):
    _, _, plugin = kubectl_bot(tmp_path)

    assert plugin.read("configured", ["get", "pods"]) == "Exit 0\npod/example"
    assert kubectl_calls[-1] == [
        "kubectl-test",
        "get",
        "pods",
        "--kubeconfig",
        "/mounted/kubeconfig",
        "--namespace",
        "default",
    ]
    plugin.read("configured", ["get", "pods", "-n", "other"])
    assert kubectl_calls[-1][-2:] == ["--kubeconfig", "/mounted/kubeconfig"]
    with pytest.raises(ValueError, match="not configured"):
        plugin.read("other", ["get", "pods"])
    with pytest.raises(ValueError, match="not configured"):
        plugin.run("other", ["delete", "pod", "example"])


@pytest.mark.django_db
def test_kubectl_read_refuses_aliases_sensitive_flags_and_secret_formats(
    tmp_path, kubectl_calls
):
    _, _, plugin = kubectl_bot(tmp_path)

    assert "only permits" in plugin.read("configured", ["g", "pods"])
    assert "only permits" in plugin.read("configured", ["get pods"])
    assert (
        "pins kubeconfig"
        in pytest.raises(
            ValueError,
            plugin.read,
            "configured",
            ["get", "pods", "--context=other"],
        ).value.args[0]
    )
    for flags in (
        ["-s", "https://attacker.example"],
        ["-shttps://attacker.example"],
        ["-s=https://attacker.example"],
        ["--cluster=other"],
        ["--tls-server-name", "attacker.example"],
        ["--proxy-url=http://attacker.example"],
    ):
        with pytest.raises(ValueError, match="pins kubeconfig"):
            plugin.read("configured", ["get", "pods", *flags])
    assert "Secret reads" in plugin.read("configured", ["get", "secrets.v1", "-ojson"])
    assert "does not permit output formats" in plugin.read(
        "configured",
        ["get", "pods,secrets", "-ojsonpath={.items[*].data.token}"],
    )
    assert kubectl_calls == []


def test_kubectl_redacts_nested_secret_data_from_json_and_yaml():
    from django_ergo.plugins.kubectl import redact_secret_data

    json_output = json.dumps(
        {
            "items": [
                {"data": {"token": "secret-value"}},
                {"nested": {"stringData": {"password": "another-secret"}}},
            ]
        }
    )
    redacted = redact_secret_data(json_output)
    assert "secret-value" not in redacted
    assert "another-secret" not in redacted
    assert json.loads(redacted) == {
        "items": [{"data": "[REDACTED]"}, {"nested": {"stringData": "[REDACTED]"}}]
    }
    assert "secret-value" not in redact_secret_data(
        "items:\n  - data:\n      token: secret-value\n"
    )


def test_kubectl_redacts_env_style_credential_names():
    from django_ergo.plugins.kubectl import redact_secret_data

    logs = (
        "DB_PASSWORD=hunter2\nAPI_TOKEN: abc123\nDJANGO_SECRET_KEY=zzz\n"
        "OPENAI_API_KEY=sk-live-999\nreplicas: 3\n"
    )
    redacted = redact_secret_data(logs)
    for value in ("hunter2", "abc123", "zzz", "sk-live-999"):
        assert value not in redacted
    assert "DB_PASSWORD=[REDACTED]" in redacted
    assert "replicas: 3" in redacted


@pytest.mark.django_db
def test_kubectl_rejects_disabled_write_approval(tmp_path):
    with pytest.raises(ValueError, match="always need approval"):
        kubectl_bot(
            tmp_path,
            config="""\
clusters:
  configured:
    kubeconfig: /mounted/kubeconfig
approve: false""",
        )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "args",
    [
        ["apply", "-f", "workload.yaml"],
        ["patch", "deployment", "example", "--type=merge", "-p", "{}"],
        ["delete", "pod", "example"],
        ["scale", "deployment", "example", "--replicas=2"],
        ["rollout", "pause", "deployment/example"],
        ["label", "pod", "example", "team=platform"],
        ["annotate", "pod", "example", "owner=lee"],
        ["create", "configmap", "example", "--from-literal=key=value"],
    ],
)
def test_kubectl_supported_writes_get_server_dry_run_previews(
    tmp_path, kubectl_calls, args
):
    _, _, plugin = kubectl_bot(tmp_path)

    preview = plugin.preview("configured", args)

    assert not preview.is_error
    assert "Server-side dry-run (exit 0)" in preview.text
    assert kubectl_calls[0][1 : len(args) + 1] == args
    assert "--dry-run=server" in kubectl_calls[0]
    assert kubectl_calls[0][-4:] == [
        "--kubeconfig",
        "/mounted/kubeconfig",
        "--namespace",
        "default",
    ]
    if args[0] in {"apply", "patch"}:
        assert len(kubectl_calls) == 2
        assert kubectl_calls[1][1] == "diff"
        assert kubectl_calls[1][2 : len(args) + 1] == args[1:]
        assert "kubectl diff (exit 0)" in preview.text
    else:
        assert len(kubectl_calls) == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["exec", "pod/example", "--", "touch", "/tmp/changed"], "kubectl exec"),
        (["rollout", "restart", "deployment/example"], "rollout restart"),
        (["rollout", "undo", "deployment/example"], "rollout undo"),
        (["rollout", "status", "deployment/example"], "rollout status"),
    ],
)
def test_kubectl_unsupported_previews_explain_the_skip(
    tmp_path, kubectl_calls, args, reason
):
    _, _, plugin = kubectl_bot(tmp_path)

    preview = plugin.preview("configured", args)

    assert not preview.is_error
    assert preview.text.startswith("Preview skipped:")
    assert reason in preview.text
    assert kubectl_calls == []


@pytest.mark.django_db
def test_kubectl_preview_redacts_and_bounds_output(
    tmp_path, kubectl_calls, monkeypatch
):
    _, _, plugin = kubectl_bot(tmp_path)

    def fake_run(argv, **kwargs):
        kubectl_calls.append(argv)
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=(
                "data:\n  token: secret-value\npassword: another-secret\n"
                "Authorization: Bearer credential-value\n" + "x" * 4_000
            ),
            stderr="",
        )

    monkeypatch.setattr("django_ergo.plugins.kubectl.subprocess.run", fake_run)

    preview = plugin.preview("configured", ["delete", "pod", "example"])

    assert len(preview.text) <= 3_000
    assert "[... " in preview.text
    assert "secret-value" not in preview.text
    assert "another-secret" not in preview.text
    assert "credential-value" not in preview.text


@pytest.mark.django_db(transaction=True)
def test_kubectl_preview_error_blocks_approved_write(
    tmp_path, kubectl_calls, monkeypatch
):
    from asgiref.sync import async_to_sync

    def fake_run(argv, **kwargs):
        kubectl_calls.append(argv)
        if "--dry-run=server" not in argv:
            pytest.fail("an approved write ran after its preview failed")
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout="data:\n  token: secret-value\n",
            stderr="Authorization: Bearer credential-value",
        )

    monkeypatch.setattr("django_ergo.plugins.kubectl.subprocess.run", fake_run)
    bot, _, _ = kubectl_bot(
        tmp_path,
        claude_tool(
            "kubectl_run",
            {"cluster": "configured", "args": ["delete", "pod", "example"]},
            tool_id="w1",
        ),
        say("Preview failed."),
    )
    user = User.objects.create(username="preview-error")
    root = async_to_sync(bot.root_session)(user)

    paused = async_to_sync(bot.ask)(root, "Remove the example pod")

    approval = paused.approvals[0]
    assert approval.preview_error
    assert "Preview failed" in approval.preview
    assert "secret-value" not in approval.preview
    assert "credential-value" not in approval.preview
    assert paused.call.metadata["pending_approvals"][0]["preview"] == approval.preview
    done = async_to_sync(bot.resume)(root, {"w1": True})
    assert done.text == "Preview failed."
    assert len(kubectl_calls) == 1


@pytest.mark.django_db(transaction=True)
def test_kubectl_run_waits_for_each_approval_and_shows_preview(tmp_path, kubectl_calls):
    from asgiref.sync import async_to_sync

    bot, engine, _ = kubectl_bot(
        tmp_path,
        claude_tool(
            "kubectl_read",
            {"cluster": "configured", "args": ["get", "pods"]},
            tool_id="r1",
        ),
        claude_tool(
            "kubectl_run",
            {"cluster": "configured", "args": ["delete", "pod", "example"]},
            tool_id="w1",
        ),
        say("Deleted."),
    )
    user = User.objects.create(username="kube-user")
    root = async_to_sync(bot.root_session)(user)

    paused = async_to_sync(bot.ask)(root, "Remove the example pod")
    assert [approval.tool_name for approval in paused.approvals] == ["kubectl_run"]
    assert "Server-side dry-run" in paused.approvals[0].preview
    assert kubectl_calls[-1][1:4] == ["delete", "pod", "example"]
    assert "--dry-run=server" in kubectl_calls[-1]
    assert kubectl_calls[-2][1:3] == ["get", "pods"]
    assert "Kubernetes" in _turn_context(engine._client.calls[0])

    done = async_to_sync(bot.resume)(root, {"w1": True})
    assert done.text == "Deleted."
    assert kubectl_calls[-1][1:4] == ["delete", "pod", "example"]


# ---------------------------------------------------------------------------
# bash
# ---------------------------------------------------------------------------


def bash_bot(tmp_path, *responses, config="cwd: /tmp"):
    yaml_text = f"""
        name: ops
        chats: {{main: {{skills: [bash]}}}}
        plugins: [{{name: bash, {config}}}]
    """
    bot, engine = make_bot(tmp_path, *responses, yaml_text=yaml_text, name="ops")
    return bot, engine, bot.plugin("bash")


@pytest.mark.django_db
def test_bash_runs_commands_with_exit_code_and_output(tmp_path):
    _, _, plugin = bash_bot(tmp_path, config=f"cwd: {tmp_path}")
    assert plugin.run("pwd") == f"Exit 0\n{tmp_path}"
    assert plugin.run("echo oops >&2; exit 3") == "Exit 3\noops"
    assert plugin.run("ls", cwd=str(tmp_path / "missing")).startswith(
        "No such directory"
    )
    long = plugin.run("seq 1 20000")
    assert "characters skipped" in long
    assert long.endswith("20000")


@pytest.mark.django_db(transaction=True)
async def test_bash_waits_for_approval(tmp_path):
    marker = tmp_path / "ran"
    bot, engine, _ = bash_bot(
        tmp_path,
        claude_tool("ergo_bash_run", {"command": f"touch {marker}"}, tool_id="b1"),
        say("Done."),
    )
    user = await User.objects.acreate(username="ops-user")
    root = await bot.root_session(user)
    paused = await bot.ask(root, "Touch the marker")
    assert [a.tool_name for a in paused.approvals] == ["ergo_bash_run"]
    assert not marker.exists()
    assert "ergo_bash_run runs bash commands" in _turn_context(engine._client.calls[0])
    done = await bot.resume(root, {"b1": True})
    assert done.text == "Done."
    assert marker.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stdout", "stderr", "expected_tail"),
    [
        (b"partial out\n", None, "\npartial out"),
        (None, b"partial err\n", "\npartial err"),
        (b"out\n", b"err\n", "\nout\nerr"),
        ("str out\n", None, "\nstr out"),
        (None, None, ""),
    ],
)
def test_bash_timeout_expired_decodes_mixed_stdout_stderr_without_typeerror(
    tmp_path, monkeypatch, stdout, stderr, expected_tail
):
    from django_ergo.plugins import bash as bash_mod

    _, _, plugin = bash_bot(tmp_path, config=f"cwd: {tmp_path}")

    def raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(
            cmd=["bash", "-lc", "sleep 200"],
            timeout=60,
            output=stdout,
            stderr=stderr,
        )

    monkeypatch.setattr(bash_mod.subprocess, "run", raise_timeout)
    out = plugin.run("sleep 200")
    assert out.startswith("Timed out after 60s. ")
    assert "timeout_seconds (up to 300)" in out
    if expected_tail:
        assert out.endswith(expected_tail)


@pytest.mark.django_db
def test_bash_timeout_seconds_default_and_bounded_up_to_300(tmp_path, monkeypatch):
    from django_ergo.plugins import bash as bash_mod

    seen_timeouts = []
    _, _, plugin = bash_bot(tmp_path, config=f"cwd: {tmp_path}")
    assert plugin.timeout == 60
    assert plugin.max_timeout == 300

    def fake_run(*_args, **kwargs):
        seen_timeouts.append(kwargs["timeout"])
        if kwargs["timeout"] == 300:
            raise subprocess.TimeoutExpired(
                cmd=["bash", "-lc", "long"],
                timeout=300,
                output=b"still working",
                stderr=None,
            )
        return subprocess.CompletedProcess(
            args=["bash", "-lc", "ok"], returncode=0, stdout="ok\n", stderr=""
        )

    monkeypatch.setattr(bash_mod.subprocess, "run", fake_run)
    assert plugin.run("echo ok") == "Exit 0\nok"
    assert plugin.run("sleep 10", timeout_seconds=45) == "Exit 0\nok"
    max_out = plugin.run("long", timeout_seconds=300)
    assert max_out.startswith("Timed out after 300s. ")
    assert "max timeout_seconds (300s)" in max_out
    assert max_out.endswith("\nstill working")
    assert seen_timeouts == [60, 45, 300]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "bad_args",
    [
        {"command": "pwd", "timeout_seconds": 0},
        {"command": "pwd", "timeout_seconds": -5},
        {"command": "pwd", "timeout_seconds": 301},
        {"command": "pwd", "timeout_seconds": True},
        {"command": "pwd", "timeout_seconds": False},
        {"command": "pwd", "timeout_seconds": "60"},
        {"command": "pwd", "timeout_seconds": 12.5},
        {"command": None},
        {"command": 123},
        {"command": "pwd", "cwd": 123},
    ],
)
def test_bash_rejects_invalid_arguments_with_clear_validation_error(tmp_path, bad_args):
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.tool_dispatch import dispatch_tool

    _, _, plugin = bash_bot(
        tmp_path, config=f"cwd: {tmp_path}, approve: false, root_only: false"
    )
    ctx = ToolContext(bot=plugin.bot, session=None, user=None)
    toolkits = plugin.toolkits(ctx)

    result, is_error = dispatch_tool("ergo_bash_run", bad_args, toolkits)
    assert is_error is True
    payload = json.loads(result)
    assert payload["category"] == "invalid_argument"
    assert "internal" not in payload["category"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "bad_config",
    [
        "timeout: 0",
        "timeout: true",
        "max_timeout: 0",
        "max_timeout: 301",
        "max_timeout: true",
    ],
)
def test_bash_plugin_validates_timeout_config(tmp_path, bad_config):
    with pytest.raises(ValueError, match="bash:"):
        bash_bot(tmp_path, config=f"cwd: {tmp_path}, {bad_config}")


# ---------------------------------------------------------------------------
# browser
# ---------------------------------------------------------------------------

BROWSER_PAGE = (
    'data:text/html,<title>Search</title><form onsubmit="document.title='
    "'sent '%2Bq.value;return false\"><label>Query <input id=q></label>"
    "<button>Go</button></form>"
)


def browser_bot(tmp_path, *responses, config=""):
    yaml_text = f"""
        name: surfer
        chats: {{main: {{skills: [browser]}}}}
        plugins: [{{name: browser, {config}}}]
    """
    bot, engine = make_bot(tmp_path, *responses, yaml_text=yaml_text, name="surfer")
    return bot, engine, bot.plugin("browser")


def _chrome_binary():
    import os
    import shutil
    from pathlib import Path

    if os.environ.get("CHROME_BIN"):
        return os.environ["CHROME_BIN"]
    for name in ("google-chrome", "chromium", "chromium-browser"):
        if found := shutil.which(name):
            return found
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            path = p.chromium.executable_path
    except Exception:  # noqa: BLE001 — no Playwright or no bundled browser
        return None
    return path if Path(path).exists() else None


@pytest.fixture
def chrome(tmp_path):
    """A headless Chrome with remote debugging, like the one a person runs."""
    import socket
    import time
    import urllib.request

    pytest.importorskip("playwright")
    binary = _chrome_binary()
    if not binary:
        pytest.skip("no Chrome to drive")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    proc = subprocess.Popen(
        [
            binary,
            "--headless=new",
            "--no-sandbox",
            "--no-first-run",
            "--force-dark-mode",  # the user's theme, which the bot must leave alone
            f"--remote-debugging-port={port}",
            f"--user-data-dir={tmp_path / 'chrome-profile'}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(f"{url}/json/version", timeout=1)
            break
        except OSError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.skip("Chrome did not start")
    yield url
    proc.kill()
    proc.wait()


def _tool_results(engine) -> list:
    return [
        json.loads(block["content"])
        if block["content"][:1] in "[{"
        else block["content"]
        for message in engine._client.calls[-1]["messages"]
        if isinstance(message.get("content"), list)
        for block in message["content"]
        if block.get("type") == "tool_result"
    ]


@pytest.mark.django_db(transaction=True)
async def test_browser_actions_can_wait_for_approval(tmp_path):
    bot, engine, _ = browser_bot(
        tmp_path,
        claude_tool("ergo_browser_click", {"target": "e3"}, tool_id="c1"),
        say("Skipped."),
        config="sessions: false, approve_actions: true, "
        "takeover: the Chrome window on the desk",
    )
    user = await User.objects.acreate(username="surfer-user")
    root = await bot.root_session(user)
    paused = await bot.ask(root, "Click it")
    assert [a.tool_name for a in paused.approvals] == ["ergo_browser_click"]
    context = _turn_context(engine._client.calls[0])
    assert "the Chrome window on the desk" in context
    assert "wait for the user's approval" in context
    assert "ergo_browser_start" not in context


@pytest.mark.django_db
def test_browser_reports_an_unreachable_chrome(tmp_path):
    pytest.importorskip("playwright")
    _, _, plugin = browser_bot(
        tmp_path, config="cdp_url: http://127.0.0.1:9, timeout: 2, sessions: false"
    )
    with pytest.raises(RuntimeError, match="Can't reach the browser"):
        plugin.tabs(type("Ctx", (), {"session": None})())


@pytest.mark.django_db
def test_browser_launch_says_why_chrome_did_not_answer(tmp_path):
    pytest.importorskip("playwright")
    _, _, plugin = browser_bot(
        tmp_path,
        config="cdp_url: http://127.0.0.1:9, timeout: 2, launch_command: 'true'",
    )
    with pytest.raises(
        RuntimeError, match="Chrome didn't answer: Can't reach the browser"
    ):
        plugin._launch()


def test_browser_snapshot_refs_are_numbered_as_the_next_call_sees_them():
    from django_ergo.plugins.browser import REF
    from django_ergo.plugins.browser import fresh_refs

    # After a navigation the main frame's refs carry a frame number; a new
    # connection numbers it bare and the iframes f1, f2... in order.
    seen = (
        '- generic [ref=f1e1]:\n  - button "Two" [ref=f1e2]\n'
        '  - iframe [ref=f1e3]:\n    - button "Inner" [ref=f2e2]'
    )
    assert fresh_refs(seen) == (
        '- generic [ref=e1]:\n  - button "Two" [ref=e2]\n'
        '  - iframe [ref=e3]:\n    - button "Inner" [ref=f1e2]'
    )
    assert fresh_refs("- button [ref=e4]\n- iframe:\n  - link [ref=f1e2]") == (
        "- button [ref=e4]\n- iframe:\n  - link [ref=f1e2]"
    )
    assert REF.fullmatch("f4e17") and REF.fullmatch("e3")
    assert not REF.fullmatch("input")


@pytest.mark.django_db
def test_the_browser_leaves_the_pages_color_scheme_alone(tmp_path, chrome):
    _, _, plugin = browser_bot(tmp_path, config=f"cdp_url: {chrome}, sessions: false")
    ctx = type("Ctx", (), {"session": None})()
    plugin.open(ctx, BROWSER_PAGE, new_tab=True)
    dark = plugin._run(
        lambda context: [
            page.evaluate("matchMedia('(prefers-color-scheme: dark)').matches")
            for page in context.pages
        ]
    )
    assert dark and all(dark)  # Playwright's default would emulate light


@pytest.mark.django_db
def test_browser_tools_need_a_session(tmp_path):
    _, _, plugin = browser_bot(tmp_path)
    with pytest.raises(RuntimeError, match="start one with ergo_browser_start"):
        plugin.tabs(type("Ctx", (), {"session": None})())
    assert plugin.stop(None) == "No browser session is open."


@pytest.mark.usefixtures("workers")
@pytest.mark.django_db(transaction=True)
async def test_a_browser_session_is_approved_used_and_stopped(
    tmp_path, settings, chrome
):
    from asgiref.sync import sync_to_async

    from django_ergo.bots import workers as w
    from django_ergo.conversation.models import Worker

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, engine, plugin = browser_bot(
        tmp_path,
        claude_tool("ergo_browser_start", {}, tool_id="go"),
        claude_tool(
            "ergo_browser_open", {"url": BROWSER_PAGE, "new_tab": True}, tool_id="o1"
        ),
        claude_tool(
            "ergo_browser_type",
            {"target": "e4", "text": "tacos", "submit": True},
            tool_id="t1",
        ),
        claude_tool("ergo_browser_screenshot", {}, tool_id="s1"),
        claude_tool("ergo_browser_tabs", {}, tool_id="l1"),
        say("Searched."),
        claude_tool("ergo_browser_stop", {}, tool_id="x1"),
        say("Closed."),
        config=f"cdp_url: {chrome}",
    )
    user = await User.objects.acreate(username="surfer-user")
    root = await bot.root_session(user)
    paused = await bot.ask(root, "Search for tacos")
    assert [a.tool_name for a in paused.approvals] == ["ergo_browser_start"]
    done = await bot.resume(root, {"go": True})
    assert done.text == "Searched."

    started, opened, typed, shot, tabs = _tool_results(engine)
    assert started.startswith("Browser session open on 127.0.0.1:")
    assert opened["title"] == "Search"
    assert 'textbox "Query" [ref=e4]' in opened["snapshot"]
    # A new connection resolves the ref against a fresh snapshot.
    assert typed["title"] == "sent tacos"
    assert shot["filename"].startswith("browser-")
    assert [tab["tab"] for tab in tabs if tab.get("current")] == [opened["tab"]]

    session = await Worker.objects.aget(function="browser:session")
    assert session.state["current"] == {str(root.pk): opened["tab"]}
    assert session.state["opened"] == [opened["tab"]]
    # The session worker checks Chrome and polls again.
    assert await sync_to_async(w.run)(str(session.pk), bot.registry) == "running"
    await session.arefresh_from_db()
    assert session.progress.startswith("Chrome on 127.0.0.1:")

    done = await bot.ask(root, "Close the browser")
    assert done.text == "Closed."
    assert (
        _tool_results(engine)[-1] == "Browser session ended; closed 1 tab(s) it opened."
    )
    await session.arefresh_from_db()
    assert session.status == "cancelled"
    left = await sync_to_async(
        lambda: [
            t["tab"]
            for t in plugin._run(lambda c: [{"tab": i} for i, _ in plugin._pages(c)])
        ]
    )()
    assert opened["tab"] not in left


@pytest.mark.django_db
def test_a_browser_batch_runs_its_steps_and_stops_at_a_failure(tmp_path, chrome):
    _, _, plugin = browser_bot(tmp_path, config=f"cdp_url: {chrome}, sessions: false")
    ctx = type("Ctx", (), {"session": None})()
    plugin.open(ctx, BROWSER_PAGE, new_tab=True)
    done = plugin.batch(
        ctx,
        [
            {"action": "type", "target": "#q", "text": "tacos"},
            {"action": "click", "target": "text=Go"},
            {"action": "wait", "seconds": 0},
        ],
    )
    assert done["done"] == 3
    assert done["title"] == "sent tacos"
    assert "failed" not in done

    failed = plugin.batch(
        ctx,
        [
            {"action": "type", "target": "#q", "text": "nachos"},
            {"action": "jump"},
            {"action": "click", "target": "text=Go"},
        ],
    )
    assert failed["done"] == 1
    assert failed["failed"]["step"] == 2
    assert "Unknown action 'jump'" in failed["failed"]["error"]
    assert failed["title"] == "sent tacos"  # the third step never ran


@pytest.mark.django_db
def test_the_browser_leaves_a_tab_the_user_took_over(tmp_path, chrome):
    _, _, plugin = browser_bot(tmp_path, config=f"cdp_url: {chrome}, sessions: false")
    ctx = type("Ctx", (), {"session": None})()
    tab = plugin.open(ctx, BROWSER_PAGE, new_tab=True)["tab"]
    other = "data:text/html,<title>Theirs</title><p>signing in"

    def person_navigates(context):
        page = next(p for i, p in plugin._pages(context) if i == tab)
        page.goto(other)

    plugin._run(person_navigates)
    with pytest.raises(RuntimeError, match="moved from .* since your last look"):
        plugin.click(ctx, "text=Go")
    with pytest.raises(RuntimeError, match="moved from"):
        plugin.batch(ctx, [{"action": "press", "key": "Tab"}])

    looked = plugin.snapshot(ctx)
    assert looked["title"] == "Theirs"
    assert "someone may be using it" in looked["note"]
    assert "note" not in plugin.snapshot(ctx)
    assert plugin.press(ctx, "Tab")["title"] == "Theirs"  # carrying on after a look

    waited = plugin.wait(ctx, seconds=10, until="signing in")
    assert waited["waited_until_done"] is True
    assert plugin.wait(ctx, seconds=1)["waited_until_done"] is False


@pytest.mark.django_db
def test_the_browser_moves_off_a_tab_the_user_keeps_using(tmp_path, chrome):
    _, _, plugin = browser_bot(tmp_path, config=f"cdp_url: {chrome}, sessions: false")
    ctx = type("Ctx", (), {"session": None})()
    tab = plugin.open(ctx, BROWSER_PAGE, new_tab=True)["tab"]

    def person_scrolls(context):
        page = next(p for i, p in plugin._pages(context) if i == tab)
        page.mouse.move(40, 40)
        page.mouse.wheel(0, 200)
        page.mouse.wheel(0, 200)  # one scroll is many wheel events

    plugin._run(person_scrolls)
    assert "1 of 3 times" in plugin.press(ctx, "Tab")["note"]
    assert "note" not in plugin.press(ctx, "Tab")  # the bot's own keys don't count
    plugin._run(person_scrolls)
    assert (
        "2 of 3 times" in plugin.batch(ctx, [{"action": "press", "key": "Tab"}])["note"]
    )
    plugin._run(person_scrolls)
    with pytest.raises(RuntimeError, match="they've taken it over"):
        plugin.press(ctx, "Tab")
    with pytest.raises(RuntimeError, match="has taken over tab"):
        plugin.click(ctx, "text=Go")
    assert "took this tab over" in plugin.snapshot(ctx)["note"]
    assert "note" not in plugin.press(ctx, "Tab")  # handed back after a look


@pytest.mark.usefixtures("workers")
@pytest.mark.django_db(transaction=True)
async def test_a_browser_task_runs_its_driver_model_in_a_worker(
    tmp_path, chrome, monkeypatch
):
    from django_ergo.bots import workers as w
    from django_ergo.bots.providers import Provider
    from django_ergo.bots.providers import parse_providers
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.models import Worker

    bot, engine, _ = browser_bot(
        tmp_path,
        claude_tool(
            "ergo_browser_task",
            {"goal": "Search for tacos", "done_when": "the title says sent tacos"},
            tool_id="task",
        ),
        say("It's searching; I'll report back."),
        # The worker's driver loop, on the same fake client.
        claude_tool(
            "ergo_browser_open", {"url": BROWSER_PAGE, "new_tab": True}, tool_id="d1"
        ),
        claude_tool(
            "ergo_browser_batch",
            {
                "steps": [
                    {"action": "type", "target": "#q", "text": "tacos", "submit": True}
                ]
            },
            tool_id="d2",
        ),
        claude_tool(
            "submit_output",
            {"status": "done", "summary": "Searched for tacos."},
            tool_id="d3",
        ),
        config=f"cdp_url: {chrome}, sessions: false, driver_model: auto/small",
    )
    registry = BotRegistry()
    registry.providers = parse_providers(
        """
providers:
  chatgpt:
    type: openai
    transport: cli
    models: [gpt-6.1-terra]
tiers:
  small: [chatgpt/gpt-6.1-terra]
"""
    )
    registry.add(bot)
    monkeypatch.setattr(Provider, "available", property(lambda self: True))
    user = await User.objects.acreate(username="surfer-user")
    root = await bot.root_session(user)
    done = await bot.ask(root, "Search for tacos")
    assert done.text == "It's searching; I'll report back."
    (started,) = _tool_results(engine)
    assert started.startswith("Started the browser task as worker ")

    worker = await Worker.objects.aget(function="browser:task")
    assert worker.title == "Browser: Search for tacos"
    assert await sync_to_async(w.run)(str(worker.pk), bot.registry) == "completed"
    await worker.arefresh_from_db()
    assert worker.result["status"] == "done"
    assert worker.result["summary"] == "Searched for tacos."
    assert worker.result["steps"] == 2
    assert worker.result["page"]["title"] == "sent tacos"
    assert worker.progress.startswith("batch ")
    assert [e["text"].split()[0] for e in worker.state["activity"]["entries"]] == [
        "open",
        "batch",
    ]
    call = await StructuredCall.objects.aget(kind="browser_task")
    assert "Goal: Search for tacos" in call.request
    assert "Done when: the title says sent tacos" in call.request


def test_a_browser_task_is_approved_as_a_whole(tmp_path):
    _, _, plugin = browser_bot(tmp_path, config="approve_actions: true")
    outer = {t.name: t.requires_approval for t in plugin._tools()}
    assert outer["ergo_browser_task"] and outer["ergo_browser_batch"]
    driving = {t.name: t.requires_approval for t in plugin._tools(driving=True)}
    assert "ergo_browser_task" not in driving  # a driver can't hand off again
    assert "ergo_browser_wait" in driving
    assert "ergo_browser_start" not in driving
    assert not any(driving.values())


@pytest.mark.usefixtures("workers")
@pytest.mark.django_db(transaction=True)
def test_an_idle_browser_session_ends_itself(tmp_path, chrome):
    import time

    from asgiref.sync import async_to_sync

    from django_ergo.bots import workers as w
    from django_ergo.bots.tools import ToolContext

    bot, _, plugin = browser_bot(tmp_path, config=f"cdp_url: {chrome}, idle_minutes: 1")
    user = User.objects.create(username="idle-user")
    session = async_to_sync(bot.root_session)(user)
    plugin.start(ToolContext(bot=bot, session=session, user=user))
    worker = plugin.session()
    worker.state = {**worker.state, "used_at": time.time() - 120}
    worker.save()
    assert w.run(str(worker.pk), bot.registry) == "completed"
    worker.refresh_from_db()
    assert worker.result.startswith("Browser session ended after 1 idle minutes")
    assert plugin.session() is None


FAKE_SSH = """#!/usr/bin/env python3
# Enough of ssh for the browser plugin: -fN -S sock -L (a forwarding master
# in the background), -O check|exit, and a failing host.
import os, signal, socket, sys, threading
args = sys.argv[1:]
if args[-1] == "nowhere":
    sys.exit("ssh: Could not resolve hostname nowhere")
control = args[args.index("-S") + 1] if "-S" in args else ""
if "-O" in args:
    op = args[args.index("-O") + 1]
    try:
        pid = int(open(control).read())
        os.kill(pid, 0)
    except (OSError, ValueError):
        sys.exit(255)
    if op == "exit":
        os.kill(pid, signal.SIGTERM)
        os.unlink(control)
    sys.exit(0)
_, port, host, rport = args[args.index("-L") + 1].split(":")
server = socket.create_server(("127.0.0.1", int(port)))
pid = os.fork()
if pid:
    open(control, "w").write(str(pid))
    sys.exit(0)
os.setsid()
def pipe(a, b):
    while data := a.recv(65536):
        b.sendall(data)
    b.close()
while True:
    client, _ = server.accept()
    upstream = socket.create_connection((host, int(rport)))
    threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
    threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()
"""


def fake_ssh(tmp_path, monkeypatch):
    import os
    import tempfile

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(FAKE_SSH)
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


@pytest.mark.django_db
def test_browser_reaches_chrome_through_an_ssh_master(tmp_path, monkeypatch, chrome):
    fake_ssh(tmp_path, monkeypatch)
    _, _, plugin = browser_bot(
        tmp_path, config=f"cdp_url: {chrome}, ssh_host: rigel, sessions: false"
    )
    ctx = type("Ctx", (), {"session": None})()
    opened = plugin.open(ctx, BROWSER_PAGE)
    assert opened["title"] == "Search"
    port = plugin._port_file.read_text()
    # The next call reuses the master and its port.
    assert [tab["tab"] for tab in plugin.tabs(ctx) if tab.get("current")] == [
        opened["tab"]
    ]
    assert plugin._port_file.read_text() == port
    assert plugin.close_tunnel()
    assert not plugin._control.exists()
    assert not plugin.close_tunnel()


@pytest.mark.django_db
def test_browser_says_when_ssh_fails(tmp_path, monkeypatch):
    pytest.importorskip("playwright")
    fake_ssh(tmp_path, monkeypatch)
    _, _, plugin = browser_bot(
        tmp_path, config="ssh_host: nowhere, timeout: 5, sessions: false"
    )
    with pytest.raises(RuntimeError, match="ssh nowhere failed: .*Could not resolve"):
        plugin.tabs(type("Ctx", (), {"session": None})())


# ---------------------------------------------------------------------------
# attachments
# ---------------------------------------------------------------------------


def files_bot(tmp_path, *responses, config="max_bytes: 100"):
    yaml_text = f"""
        name: filer
        chats: {{main: {{skills: [attachments]}}}}
        plugins: [{{name: attachments, {config}}}]
    """
    bot, engine = make_bot(tmp_path, *responses, yaml_text=yaml_text, name="filer")
    return bot, engine, bot.plugin("attachments")


@pytest.mark.django_db(transaction=True)
async def test_import_artifact_requires_approval_and_preserves_png(tmp_path, settings):
    from io import BytesIO

    from PIL import Image

    settings.MEDIA_ROOT = str(tmp_path / "media")
    folder = tmp_path / "art"
    folder.mkdir()
    image = BytesIO()
    Image.new("RGB", (2, 2), "green").save(image, format="PNG")
    data = image.getvalue()
    artifact = folder / "preview.png"
    artifact.write_bytes(data)
    bot, _, _ = files_bot(
        tmp_path,
        claude_tool(
            "ergo_attachments_import",
            {"host": "local", "path": str(artifact)},
            tool_id="import1",
        ),
        say("Attached."),
        config=f"max_bytes: 1000, import_roots: {{local: '{folder}'}}",
    )
    user = await User.objects.acreate(username="artifact-user")
    session = await bot.root_session(user)
    paused = await bot.ask(session, "Attach the preview")
    assert [a.tool_name for a in paused.approvals] == ["ergo_attachments_import"]
    assert await session.attachments.acount() == 0
    done = await bot.resume(session, {"import1": True})
    assert done.text == "Attached."
    row = await session.attachments.aget()
    assert row.media_type == "image/png"
    assert row.file.read() == data
    assert artifact.read_bytes() == data


@pytest.mark.django_db
def test_import_artifact_rejects_escape_secrets_wrong_type_and_oversize(
    tmp_path, settings
):
    from django_ergo.bots.tools import ToolContext

    settings.MEDIA_ROOT = str(tmp_path / "media")
    folder = tmp_path / "art"
    folder.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"not an image")
    (folder / "link.png").symlink_to(outside)
    (folder / ".env").write_text("private")
    (folder / "hidden.bin").symlink_to(folder / ".env")
    (folder / "bad.png").write_bytes(b"not an image")
    (folder / "big.bin").write_bytes(b"x" * 101)
    (folder / "good.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    bot, _, plugin = files_bot(
        tmp_path, config=f"max_bytes: 100, import_roots: {{local: '{folder}'}}"
    )
    user = User.objects.create(username="artifact-owner")
    session = ConversationSession.objects.create(user=user, bot_name="filer")
    ctx = ToolContext(bot=bot, session=session, user=user)
    for host, path in [
        ("unknown", folder / "good.svg"),
        ("local", outside),
        ("local", folder / "link.png"),
        ("local", folder / ".env"),
        ("local", folder / "hidden.bin"),
        ("local", folder / "bad.png"),
        ("local", folder / "big.bin"),
    ]:
        with pytest.raises(ValueError, match="."):
            plugin.import_file(ctx, host, str(path))
    with pytest.raises(ValueError, match="normalized absolute"):
        plugin.import_file(ctx, "local", f"{folder}/sub/../good.svg")
    linked_root = tmp_path / "linked-root"
    linked_root.symlink_to(folder, target_is_directory=True)
    plugin.import_roots["local"] = str(linked_root)
    with pytest.raises(ValueError, match="Couldn't read"):
        plugin.import_file(ctx, "local", f"{linked_root}/good.svg")
    plugin.import_roots["local"] = str(folder)
    made = plugin.import_file(ctx, "local", str(folder / "good.svg"))
    row = session.attachments.get(id=made["id"])
    assert row.media_type == "image/svg+xml"
    assert row.file.read() == (folder / "good.svg").read_bytes()


@pytest.mark.django_db(transaction=True)
async def test_import_from_auto_approved_dir_skips_the_prompt(tmp_path, settings):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    root = tmp_path / "art"
    renders = root / "renders"
    renders.mkdir(parents=True)
    (renders / "mark.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    (root / "other.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    bot, _, _ = files_bot(
        tmp_path,
        claude_tool(
            "ergo_attachments_import",
            {"host": "local", "path": str(renders / "mark.svg")},
            tool_id="import1",
        ),
        claude_tool(
            "ergo_attachments_import",
            {"host": "local", "path": str(root / "other.svg")},
            tool_id="import2",
        ),
        say("Attached."),
        config=(
            f"max_bytes: 1000, import_roots: {{local: '{root}'}}, "
            f"import_auto_approve: {{local: ['{renders}']}}"
        ),
    )
    user = await User.objects.acreate(username="auto-import-user")
    session = await bot.root_session(user)
    paused = await bot.ask(session, "Attach both")
    # The render imported without asking; the file outside renders/ waits.
    assert [a.arguments["path"] for a in paused.approvals] == [str(root / "other.svg")]
    assert [r.filename async for r in session.attachments.all()] == ["mark.svg"]
    done = await bot.resume(session, {"import2": True})
    assert done.text == "Attached."
    assert await session.attachments.acount() == 2


@pytest.mark.django_db
def test_import_auto_approve_refuses_traversal_and_symlinks(tmp_path, settings):
    from asgiref.sync import async_to_sync

    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.toolkit import auto_approved

    settings.MEDIA_ROOT = str(tmp_path / "media")
    root = tmp_path / "art"
    renders = root / "renders"
    renders.mkdir(parents=True)
    svg = '<svg xmlns="http://www.w3.org/2000/svg"/>'
    (renders / "mark.svg").write_text(svg)
    (root / "private.svg").write_text(svg)
    (renders / "link.svg").symlink_to(root / "private.svg")
    (renders / "dir").symlink_to(root, target_is_directory=True)
    (root / "renders-evil").mkdir()
    (root / "renders-evil" / "x.svg").write_text(svg)
    bot, _, plugin = files_bot(
        tmp_path,
        config=(
            f"max_bytes: 1000, import_roots: {{local: '{root}'}}, "
            f"import_auto_approve: {{local: '{renders}'}}"
        ),
    )
    toolkit = FunctionToolkit(plugin._tools())

    def review(host, path):
        return async_to_sync(toolkit.auto_approve)(
            "ergo_attachments_import", {"host": host, "path": path}, "t1"
        )

    assert review("local", f"{renders}/mark.svg") is True
    for host, path in [
        ("local", f"{renders}/../private.svg"),  # traversal
        ("local", f"{renders}/./mark.svg"),
        ("local", f"{renders}//mark.svg"),
        ("local", f"{root}/renders-evil/x.svg"),  # a sibling sharing the prefix
        ("local", str(renders)),  # the directory itself
        ("local", f"{root}/private.svg"),
        ("local", "renders/mark.svg"),
        ("rigel", f"{renders}/mark.svg"),
        ("local", 7),
    ]:
        assert review(host, path) is False, path

    # A symlink inside the directory passes the lexical review, but the import
    # refuses it: no path component may be a symlink.
    user = User.objects.create(username="auto-import-owner")
    session = ConversationSession.objects.create(user=user, bot_name="filer")
    ctx = ToolContext(bot=bot, session=session, user=user)
    token = auto_approved.set(True)
    try:
        for path in [f"{renders}/link.svg", f"{renders}/dir/private.svg"]:
            assert review("local", path) is True
            with pytest.raises(ValueError, match="Couldn't read"):
                plugin.import_file(ctx, "local", path)
        # An automatically approved call outside the directories is refused.
        with pytest.raises(ValueError, match="auto-approved directories"):
            plugin.import_file(ctx, "local", f"{root}/private.svg")
        assert plugin.import_file(ctx, "local", f"{renders}/mark.svg")["filename"]
    finally:
        auto_approved.reset(token)
    assert session.attachments.count() == 1

    # The default is unchanged: no list, every import asks.
    _, _, plain = files_bot(
        tmp_path / "plain", config=f"max_bytes: 1000, import_roots: {{local: '{root}'}}"
    )
    plain_kit = FunctionToolkit(plain._tools())
    assert (
        async_to_sync(plain_kit.auto_approve)(
            "ergo_attachments_import",
            {"host": "local", "path": f"{renders}/mark.svg"},
            "t1",
        )
        is False
    )
    # Only directories inside the host's root, normalized, may be listed.
    for number, bad in enumerate(
        [
            f"{{local: '{tmp_path}'}}",
            f"{{local: '{renders}/../renders'}}",
            f"{{rigel: '{renders}'}}",
            "{local: 'relative'}",
        ]
    ):
        with pytest.raises(ValueError, match="import_auto_approve"):
            files_bot(
                tmp_path / f"bad{number}",
                config=(
                    f"max_bytes: 1000, import_roots: {{local: '{root}'}}, "
                    f"import_auto_approve: {bad}"
                ),
            )


@pytest.mark.django_db(transaction=True)
async def test_bot_writes_and_reads_files_in_its_session(tmp_path, settings):
    from asgiref.sync import sync_to_async

    from django_ergo.conversation.attachments import save_session_file

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, engine, _ = files_bot(
        tmp_path,
        claude_tool(
            "ergo_attachments_create",
            {"filename": "plan.md", "content": "# Plan\nTacos"},
        ),
        say("Saved."),
        claude_tool("ergo_attachments_list", {}),
        say("Listed."),
    )
    user = await User.objects.acreate(username="filer-user")
    root = await bot.root_session(user)
    await sync_to_async(save_session_file)(root, "notes.txt", b"bring napkins")

    await bot.ask(root, "Write a plan")
    rows = [r async for r in root.attachments.order_by("filename")]
    assert [(r.filename, r.source, r.message_sequence) for r in rows] == [
        ("notes.txt", "upload", None),
        ("plan.md", "bot", None),
    ]
    assert "Files in this chat" in _turn_context(engine._client.calls[0])
    assert "notes.txt (text/plain" in _turn_context(engine._client.calls[0])

    await bot.ask(root, "What files are there?")
    listed = engine._client.calls[-1]["messages"][-1]["content"][0]["content"]
    assert "plan.md" in listed
    assert "notes.txt" in listed


@pytest.mark.django_db
def test_attachments_access_rules(tmp_path, settings):
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.attachments import save_session_file

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, _, plugin = files_bot(tmp_path)
    lee = User.objects.create(username="lee-files")
    other = User.objects.create(username="someone-else")
    mine = ConversationSession.objects.create(user=lee, bot_name="filer")
    older = ConversationSession.objects.create(user=lee, bot_name="kitchen")
    theirs = ConversationSession.objects.create(user=other, bot_name="filer")
    recipe = save_session_file(older, "recipe.md", b"# Soup")
    secret = save_session_file(theirs, "secret.txt", b"nope")
    photo = save_session_file(mine, "fridge.jpg", b"\xff\xd8jpeg")
    ctx = ToolContext(bot=bot, session=mine, user=lee)

    assert plugin.read(ctx, str(recipe.id)).endswith("# Soup")
    assert [f["filename"] for f in plugin.list_files(ctx, str(older.id))] == [
        "recipe.md"
    ]
    assert "image attachment: fridge.jpg" in plugin.read(ctx, str(photo.id))
    with pytest.raises(ValueError, match="No file"):
        plugin.read(ctx, str(secret.id))
    with pytest.raises(ValueError, match="No session"):
        plugin.list_files(ctx, str(theirs.id))
    with pytest.raises(ValueError, match="read-only"):
        plugin.update(ctx, str(recipe.id), "# Stew")
    with pytest.raises(ValueError, match="not a text file"):
        plugin.update(ctx, str(photo.id), "x")
    with pytest.raises(ValueError, match="too large"):
        plugin.create(ctx, "big.txt", "x" * 101)

    # Files in another of the user's chats open by filename with its session id.
    assert plugin.read(ctx, "recipe.md", str(older.id)).endswith("# Soup")
    with pytest.raises(ValueError, match="No file 'stew.md' in that chat"):
        plugin.read(ctx, "stew.md", str(older.id))
    with pytest.raises(ValueError, match="No session"):
        plugin.read(ctx, "secret.txt", str(theirs.id))

    made = plugin.create(ctx, "list.md", "- eggs")
    updated = plugin.update(ctx, made["id"], "- eggs\n- milk")
    assert updated["size"] == len("- eggs\n- milk")
    assert plugin.read(ctx, made["id"]).endswith("- eggs\n- milk")
    window = plugin.read(ctx, made["id"], start_line=2, end_line=2)
    assert "lines 2-2 of 2" in window and "2: - milk" in window
    assert "sha256 " in window and "version 2" in window
    with pytest.raises(ValueError, match="No file"):
        plugin.read(ctx, str(secret.id), start_line=1)
    large = save_session_file(mine, "large.txt", b"x" * 101)
    assert plugin.read(ctx, str(large.id)).endswith("x" * 101)
    with pytest.raises(ValueError, match="ranged read limit"):
        plugin.read(ctx, str(large.id), start_line=1)


@pytest.mark.django_db
def test_attachments_archive_and_unarchive(tmp_path, settings):
    from datetime import timedelta

    from django.utils import timezone

    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.models import ConversationAttachment

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, _, plugin = files_bot(tmp_path)
    lee = User.objects.create(username="lee-archive")
    mine = ConversationSession.objects.create(user=lee, bot_name="filer")
    elsewhere = ConversationSession.objects.create(user=lee, bot_name="kitchen")
    ctx = ToolContext(bot=bot, session=mine, user=lee)
    now = timezone.now()
    rows = {}
    for days, name in [(10, "old.md"), (5, "mid.md"), (1, "new.md"), (0, "now.md")]:
        row = save_session_file(mine, name, name.encode())
        ConversationAttachment.objects.filter(id=row.id).update(
            updated_at=now - timedelta(days=days)
        )
        rows[name] = str(row.id)
    other = save_session_file(elsewhere, "keep.md", b"x")

    def names(**kw):
        return [f["filename"] for f in plugin.list_files(ctx, **kw)]

    # Needs ids or all_files; ids must be files of this session.
    with pytest.raises(ValueError, match="all_files"):
        plugin.archive(ctx)
    with pytest.raises(ValueError, match="No file"):
        plugin.archive(ctx, [str(other.id)])
    with pytest.raises(ValueError, match="No file nope"):
        plugin.archive(ctx, ["nope"])

    done = plugin.archive(ctx, [rows["old.md"]])
    assert [f["filename"] for f in done["archived"]] == ["old.md"]
    assert done["archived"][0]["archived_at"]
    assert done["remaining"] == 3
    assert names() == ["now.md", "new.md", "mid.md"]
    assert names(include_archived=True) == ["now.md", "new.md", "mid.md", "old.md"]
    # Still readable by id, and its age is kept.
    assert plugin.read(ctx, rows["old.md"]).endswith("old.md")
    assert ConversationAttachment.objects.get(id=rows["old.md"]).updated_at < now

    # All, but only older than 2 days and never the latest one.
    done = plugin.archive(ctx, all_files=True, older_than_days=2, keep_latest=1)
    assert [f["filename"] for f in done["archived"]] == ["mid.md"]
    done = plugin.archive(ctx, all_files=True, keep_latest=1)
    assert [f["filename"] for f in done["archived"]] == ["new.md"]
    assert names() == ["now.md"]
    assert ConversationAttachment.objects.get(id=other.id).archived_at is None

    # Hidden from the context listing and the skill hint, with a note.
    text = plugin.context_sources(ctx, "hi")[0].text()
    assert "now.md" in text
    assert "old.md" not in text
    assert "3 archived files not listed" in text
    assert plugin.skill_hint(ctx) == "1 file in this chat"

    back = plugin.unarchive(ctx, [rows["old.md"], rows["now.md"]])
    assert [f["filename"] for f in back["unarchived"]] == ["old.md"]
    assert "archived_at" not in back["unarchived"][0]
    assert names() == ["now.md", "old.md"]
    with pytest.raises(ValueError, match="attachment_ids"):
        plugin.unarchive(ctx, [])


@pytest.mark.django_db
def test_files_in_this_chat_lists_only_the_newest(tmp_path, settings):
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.plugins.attachments import CONTEXT_LISTED

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, _, plugin = files_bot(tmp_path)
    lee = User.objects.create(username="lee-many-files")
    mine = ConversationSession.objects.create(user=lee, bot_name="filer")
    ctx = ToolContext(bot=bot, session=mine, user=lee)
    for n in range(CONTEXT_LISTED + 5):
        save_session_file(mine, f"f{n:02}.txt", b"x" * 1500)

    text = plugin.context_sources(ctx, "hi")[0].text()
    assert text.count("\n- ") == CONTEXT_LISTED
    assert f"f{CONTEXT_LISTED + 4:02}.txt (text/plain, 1,500 bytes) id=" in text
    assert "f00.txt" not in text
    assert "5 older files not listed; ergo_attachments_list shows them" in text
    # The tool still lists them all.
    assert len(plugin.list_files(ctx)) == CONTEXT_LISTED + 5


@pytest.mark.django_db(transaction=True)
async def test_bot_archives_its_files(tmp_path, settings):
    from asgiref.sync import sync_to_async

    from django_ergo.conversation.attachments import save_session_file

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, engine, _ = files_bot(
        tmp_path,
        claude_tool("ergo_attachments_archive", {"all_files": True}),
        say("Cleared."),
        say("Nothing here."),
    )
    user = await User.objects.acreate(username="archiver")
    root = await bot.root_session(user)
    await sync_to_async(save_session_file)(root, "notes.txt", b"bring napkins")

    await bot.ask(root, "Clear out the old files")
    assert "notes.txt (text/plain" in _turn_context(engine._client.calls[0])
    row = await root.attachments.aget()
    assert row.archived_at is not None
    assert row.file  # still stored

    await bot.ask(root, "Any files?")
    system = _turn_context(engine._client.calls[-1])
    assert "notes.txt (text/plain" not in system
    assert "1 archived file not listed" in system


@pytest.mark.django_db(transaction=True)
async def test_bot_looks_at_an_uploaded_image(tmp_path, settings):
    import base64

    from asgiref.sync import sync_to_async

    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.models import MessageBlock
    from django_ergo.conversation.models import StructuredCall

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, engine, _ = files_bot(tmp_path, config="max_bytes: 100")
    user = await User.objects.acreate(username="looker")
    root = await bot.root_session(user)
    photo = await sync_to_async(save_session_file)(root, "fridge.png", b"\x89PNGfake")
    engine._client.responses = [
        claude_tool(
            "ergo_attachments_look",
            {"attachment_id": str(photo.id), "question": "Any eggs?"},
        ),
        say("You have eggs."),
    ]
    result = await bot.ask(root, "What's in my fridge photo?")
    assert result.text == "You have eggs."
    # No side call: the image comes back in the tool result itself.
    assert not await StructuredCall.objects.filter(kind="attachment_look").aexists()
    tool_result = engine._client.calls[1]["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result"
    text, image = tool_result["content"]
    assert text["text"].startswith(f"fridge.png (image/png, id={photo.id})")
    assert "Any eggs?" in text["text"]
    assert image == {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/png",
            "data": base64.b64encode(b"\x89PNGfake").decode(),
        },
    }
    # History keeps a reference to the file, not the bytes.
    block = await MessageBlock.objects.aget(
        block_type="tool_result", message__session=root, tool_result_for="toolu_1"
    )
    assert block.tool_result_content[1]["attachment_id"] == str(photo.id)
    assert "data" not in block.tool_result_content[1]


@pytest.mark.django_db(transaction=True)
async def test_bot_sees_every_image_it_looks_at_in_one_round(tmp_path, settings):
    """Four looks at once (two sent with a message, two a tool saved as bot files)
    all come back as images, not as ``[image omitted]``."""
    import io
    from types import SimpleNamespace

    from asgiref.sync import sync_to_async
    from PIL import Image

    from django_ergo.conversation.attachments import Attachment
    from django_ergo.conversation.attachments import save_session_file
    from tests.test_conversation_structured import _usage

    def png(size, mode):
        out = io.BytesIO()
        Image.new(mode, size, (10, 20, 30, 255)[: len(mode)]).save(out, "PNG")
        return out.getvalue()

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, engine, _ = files_bot(tmp_path, config="max_bytes: 100")
    user = await User.objects.acreate(username="batch-looker")
    root = await bot.root_session(user)
    engine._client.responses = [say("Got them.")]
    await bot.ask(
        root,
        "Here are two screenshots",
        attachments=[
            Attachment(
                media_type="image/png", data=png((64, 48), "RGB"), filename="a.png"
            ),
            Attachment(
                media_type="image/png", data=png((64, 48), "RGB"), filename="b.png"
            ),
        ],
    )
    sent_with_message = [r async for r in root.attachments.order_by("position")]
    renders = [
        await sync_to_async(save_session_file)(
            root, name, png(size, "RGBA"), source="bot", metadata={"penpot": {}}
        )
        for name, size in (("Home.png", (1500, 2000)), ("Menu.png", (400, 300)))
    ]
    rows = [*renders, *sent_with_message]
    engine._client.responses = [
        SimpleNamespace(
            content=[
                SimpleNamespace(
                    type="tool_use",
                    id=f"toolu_{i}",
                    name="ergo_attachments_look",
                    input={"attachment_id": str(row.id)},
                )
                for i, row in enumerate(rows)
            ],
            stop_reason="tool_use",
            usage=_usage(),
        ),
        say("All four look right."),
    ]

    result = await bot.ask(root, "Compare all four")

    assert result.text == "All four look right."
    results = engine._client.calls[-1]["messages"][-1]["content"]
    assert [b["tool_use_id"] for b in results] == [f"toolu_{i}" for i in range(4)]
    for block, row in zip(results, rows, strict=True):
        text, image = block["content"]
        assert row.filename in text["text"]
        assert image["type"] == "image", image
        assert image["source"]["media_type"] == "image/png"


@pytest.mark.django_db(transaction=True)
def test_looking_at_a_video_without_a_gemini_key_points_at_frames(
    tmp_path, settings, monkeypatch
):
    from asgiref.sync import async_to_sync

    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.attachments import save_session_file

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, _, plugin = files_bot(tmp_path, config="max_bytes: 100, max_look_bytes: 10")
    user = User.objects.create(username="video-looker")
    root = async_to_sync(bot.root_session)(user)
    clip = save_session_file(root, "clip.mp4", b"x" * 50, media_type="video/mp4")
    ctx = ToolContext(bot=bot, session=root, user=user)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    # Not "too large": max_look_bytes is for files sent to the bot's own model.
    with pytest.raises(
        ValueError, match=r"needs GEMINI_API_KEY.*ergo_attachments_frames"
    ):
        plugin.look(ctx, str(clip.id))


@pytest.mark.django_db(transaction=True)
async def test_bot_looks_at_a_pdf_in_a_side_call(tmp_path, settings):
    from asgiref.sync import sync_to_async

    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.models import StructuredCall

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, engine, _ = files_bot(tmp_path, config="max_bytes: 100")
    user = await User.objects.acreate(username="pdf-looker")
    root = await bot.root_session(user)
    receipt = await sync_to_async(save_session_file)(
        root, "receipt.pdf", b"%PDF-1.4 fake"
    )
    engine._client.responses = [
        claude_tool(
            "ergo_attachments_look",
            {"attachment_id": str(receipt.id), "question": "Total?"},
        ),
        claude_text("The total is $12."),
        say("It came to $12."),
    ]
    result = await bot.ask(root, "What did the receipt say?")
    assert result.text == "It came to $12."
    parts = engine._client.calls[1]["messages"][0]["content"]
    assert [p["type"] for p in parts] == ["document", "text"]
    assert parts[1]["text"] == "Total?"
    answer = engine._client.calls[2]["messages"][-1]["content"][0]["content"]
    assert answer == "receipt.pdf: The total is $12."
    looked = await StructuredCall.objects.aget(kind="attachment_look")
    assert looked.user_id == user.id
    assert looked.metadata["attachment"] == str(receipt.id)


@pytest.mark.django_db
def test_bot_management_review_helpers(bot_repo, monkeypatch):
    _, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    assert plugin.draft_diff() == ""
    assert not plugin.draft_dir.exists()  # looking doesn't start a draft
    plugin.write("bots/manager/agents.md", "Be kind.")
    assert "Be kind." in plugin.draft_diff()

    calls = []
    real_run = plugin.run

    def run(args, cwd=None):
        if args[0] == "gh":
            calls.append(args[:4])
            if args[1:3] == ["pr", "list"]:
                return json.dumps([{"number": 3, "title": "Add CTO"}])
            return "diff --git a/x b/x\n"
        return real_run(args, cwd)

    monkeypatch.setattr(plugin, "run", run)
    assert plugin.pull_requests() == [{"number": 3, "title": "Add CTO"}]
    assert plugin.pull_request_diff(3).startswith("diff --git")
    assert plugin.merge_pull_request(3) == "Merged #3."
    assert plugin.close_pull_request(4) == "Closed #4."
    assert [c[:3] for c in calls[1:]] == [
        ["gh", "pr", "diff"],
        ["gh", "pr", "merge"],
        ["gh", "pr", "close"],
    ]


@pytest.mark.django_db(transaction=True)
async def test_telegram_hears_about_delegated_replies_in_the_root_chat(
    tmp_path, settings
):
    from asgiref.sync import sync_to_async

    from django_ergo.bots import messaging
    from django_ergo.conversation.models import ThreadMessage

    settings.DJANGO_ERGO = {"THREAD_MESSAGE_RUNNER": "tests.test_bots.record_message"}
    bot, engine, plugin = telegram_bot(
        tmp_path, say("The meal thread says tacos."), say("Done.")
    )
    cook = await User.objects.acreate(username="cook")
    root = await bot.root_session(cook)
    thread = await bot.create_session(cook, parent=root, title="Meals")
    request = await ThreadMessage.objects.acreate(
        sender_session=root,
        recipient_session=thread,
        text="Plan dinner",
        status="answered",
    )
    reply = await ThreadMessage.objects.acreate(
        sender_session=thread,
        recipient_session=root,
        in_reply_to=request,
        text="Tacos",
        depth=1,
    )
    await sync_to_async(messaging.deliver)(str(reply.id))
    assert str(plugin.api.sent()[-1]["chat_id"]) == "111"
    assert plugin.api.sent()[-1]["text"] == "The meal thread says tacos."

    # A request answered back to another thread isn't sent to Telegram.
    before = len(plugin.api.sent())
    asked = await ThreadMessage.objects.acreate(
        sender_session=thread, recipient_session=root, text="Status?"
    )
    await sync_to_async(messaging.deliver)(str(asked.id))
    assert len(plugin.api.sent()) == before


@pytest.mark.django_db
def test_a_writable_kb_saves_commits_and_pushes(bot_repo):
    remote, work = bot_repo
    folder = work / "bots"
    folder.mkdir()
    bot, _ = make_bot(
        folder,
        yaml_text="""
            name: cook
            plugins: [{name: ergo_kb, path: kb, write: true}]
        """,
        name="cook",
    )
    (bot.definition.root_dir / "kb").mkdir()
    (bot.definition.root_dir / "kb" / "index.md").write_text("# Kitchen\n")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add cook")
    git(work, "push")
    toolkit = bot.plugin("ergo_kb").make_toolkit(None)
    assert "ergo_kb_write" in toolkit.tools

    result = toolkit.execute_tool(
        "ergo_kb_write",
        {
            "path": "preferences/breakfast.md",
            "content": "# Breakfast\nChocolate Soylent.",
        },
    )
    assert result == "Created preferences/breakfast.md. Saved and pushed."
    assert "kb: created preferences/breakfast.md" in git(
        remote, "log", "--oneline", "main"
    )
    assert git(work, "status", "--porcelain").strip() == ""

    again = toolkit.execute_tool(
        "ergo_kb_write",
        {
            "path": "preferences/breakfast.md",
            "content": "# Breakfast\nChocolate Soylent.",
        },
    )
    assert again == "Updated preferences/breakfast.md. No change to save."
    for bad in ("../agents.md", "notes.txt", "/etc/passwd.md"):
        with pytest.raises(ValueError, match="must be a .md file inside"):
            toolkit.execute_tool("ergo_kb_write", {"path": bad, "content": "x"})


@pytest.mark.django_db
def test_kb_writing_is_off_by_default(tmp_path):
    bot, _ = make_bot(
        tmp_path,
        yaml_text="name: reader\nplugins: [{name: ergo_kb, path: kb}]\n",
        name="reader",
    )
    assert "ergo_kb_write" not in bot.plugin("ergo_kb").make_toolkit(None).tools


def test_orca_help_cannot_smuggle_a_command():
    from django_ergo.plugins.orca import is_read_only

    assert is_read_only(["orchestration", "worker-start", "--help"])
    assert is_read_only(["worktree", "ps"])
    for sneaky in (
        ["terminal", "send", "--terminal", "t1", "--text", "-h", "--enter"],
        ["terminal", "send", "--text", "--help"],
        ["terminal", "create", "--title", "-h"],
        ["orchestration", "worker-stop", "-h"],
    ):
        assert not is_read_only(sneaky), sneaky


@pytest.mark.django_db
def test_merge_main_discard_stashes_and_writes_need_approval(bot_repo):
    _, work = bot_repo
    _, _, plugin = management_bot(work, "merge_main")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    tools = {t.name: t for t in plugin._tools()}
    assert tools["ergo_config_repo_write"].requires_approval
    assert tools["ergo_config_repo_edit"].requires_approval
    assert tools["ergo_config_repo_discard"].requires_approval
    (work / "notes.txt").write_text("a person's work in progress")
    assert plugin.discard() == "Set the unpublished changes aside (git stash)."
    assert "discarded by manager" in git(work, "stash", "list")
    assert plugin.discard() == "Nothing to discard."


def _merge_on_remote(tmp_path, remote, path, text, message):
    """Someone else's change lands on the remote main (a PR merged)."""
    other = tmp_path / "other"
    if not other.exists():
        git(tmp_path, "clone", "-b", "main", str(remote), str(other))
    git(other, "pull", "origin", "main")
    (other / path).parent.mkdir(parents=True, exist_ok=True)
    (other / path).write_text(text)
    git(other, "add", "-A")
    git(other, "commit", "-m", message)
    git(other, "push", "origin", "main")


@pytest.mark.django_db
def test_merge_main_publish_conflict_leaves_the_checkout_clean(bot_repo, tmp_path):
    remote, work = bot_repo
    _, _, plugin = management_bot(work, "merge_main")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    _merge_on_remote(tmp_path, remote, "README.md", "theirs\n", "remote edit")
    (work / "README.md").write_text("ours\n")

    with pytest.raises(ValueError, match="conflict with origin/main in README.md"):
        plugin.publish("Our edit")
    assert not (work / ".git" / "rebase-merge").exists()
    assert not (work / ".git" / "rebase-apply").exists()
    assert (work / "README.md").read_text() == "ours\n"
    assert "README.md" in git(work, "status", "--porcelain")


@pytest.mark.django_db
def test_a_clean_draft_follows_main_after_a_merge(bot_repo, tmp_path, monkeypatch):
    remote, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    monkeypatch.setattr("django_ergo.plugins.bot_management.PR_FETCH_SECONDS", 0)
    assert "(clean)" in plugin.status()  # the draft exists, made from main

    _merge_on_remote(tmp_path, remote, "bots/manager/skills/new.md", "hi", "merged PR")

    assert plugin.read("bots/manager/skills/new.md") == "hi"
    assert "merged PR" in plugin.status()
    assert plugin.diff() == "(no changes)"


@pytest.mark.django_db
def test_publish_rebases_a_draft_that_main_moved_past(bot_repo, tmp_path, monkeypatch):
    remote, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    real_run = plugin.run
    monkeypatch.setattr(
        plugin,
        "run",
        lambda args, cwd=None: (
            "https://github.com/acme/bots/pull/8\n"
            if args[0] == "gh"
            else real_run(args, cwd)
        ),
    )
    monkeypatch.setattr("django_ergo.plugins.bot_management.PR_FETCH_SECONDS", 0)
    plugin.write("bots/manager/agents.md", "Be kind.")
    _merge_on_remote(tmp_path, remote, "bots/manager/skills/new.md", "hi", "merged PR")

    assert "has 1 commit(s) this draft doesn't" in plugin.status()
    assert "Be kind." in plugin.diff()  # changes are never moved under the bot

    branch = plugin.publish("Kinder", title="Kinder").split(" from ")[1].split(";")[0]
    log = git(remote, "log", "--format=%s", branch).splitlines()
    assert log[:2] == ["Kinder", "merged PR"]
    files = git(remote, "diff", "--name-only", f"main...{branch}").split()
    assert files == ["bots/manager/agents.md"]


@pytest.mark.django_db
def test_publish_refuses_a_draft_that_conflicts_with_main(
    bot_repo, tmp_path, monkeypatch
):
    remote, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    plugin.write("bots/manager/agents.md", "Be kind.")
    _merge_on_remote(tmp_path, remote, "bots/manager/agents.md", "Be terse.", "x")

    with pytest.raises(
        ValueError, match="conflict with origin/main in bots/manager/agents.md"
    ):
        plugin.publish("Kinder", title="Kinder")
    assert "Be kind." in plugin.diff()  # kept, uncommitted, on the draft
    assert "bot/manager/draft" in git(work, "branch")


@pytest.mark.django_db
def test_a_failed_publish_keeps_the_draft(bot_repo, monkeypatch):
    _, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    real_run = plugin.run

    def run(args, cwd=None):
        if args[0] == "gh":
            msg = "gh: not logged in"
            raise ValueError(msg)
        return real_run(args, cwd)

    monkeypatch.setattr(plugin, "run", run)
    plugin.write("bots/manager/agents.md", "Be kind.")
    with pytest.raises(ValueError, match="not logged in"):
        plugin.publish("Kinder", title="Kinder")
    assert "Be kind." in plugin.diff()  # still there, uncommitted, to publish again
    assert "bot/manager/draft" in git(work, "branch")


@pytest.mark.django_db(transaction=True)
def test_orca_attach_copies_a_worktree_file_into_the_chat(
    tmp_path, monkeypatch, settings
):
    from asgiref.sync import async_to_sync

    from django_ergo.bots.tools import ToolContext

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, _, plugin = orca_bot(
        tmp_path, config='environment: devbox, executable: orca-test, files_host: ""'
    )
    worktree = tmp_path / "wt"
    (worktree / "out").mkdir(parents=True)
    (worktree / "out" / "report.md").write_text("# Done")
    (worktree / ".env").write_text("TOKEN=x")
    (tmp_path / "outside.txt").write_text("nope")
    (worktree / "out" / "link.txt").symlink_to(tmp_path / "outside.txt")
    (worktree / "out" / "safe-name").symlink_to(worktree / ".env")
    monkeypatch.setattr(type(plugin), "worktree_path", lambda self, w: str(worktree))
    assert "orca_attach" in [tool.name for tool in plugin._tools()]

    user = User.objects.create(username="attach")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    attached = plugin.attach(ctx, "wt", "out/report.md")
    assert (attached["filename"], attached["media_type"]) == (
        "report.md",
        "text/markdown",
    )
    row = session.attachments.get()
    assert row.file.read() == b"# Done"
    assert row.metadata["from_orca"]["path"].endswith("/out/report.md")

    for path, error in (
        ("../outside.txt", "outside the worktree"),
        (".env", "looks like a secret"),
        ("out/link.txt", "outside the worktree"),
        ("out/safe-name", "secret"),
        ("out", "not a file"),
        ("out/missing.md", "Couldn't read"),
    ):
        with pytest.raises(ValueError, match=error):
            plugin.attach(ctx, "wt", path)
    plugin.max_attach_bytes = 3
    with pytest.raises(ValueError, match="larger than 3 bytes"):
        plugin.attach(ctx, "wt", "out/report.md")


@pytest.mark.django_db(transaction=True)
def test_orca_upload_copies_chat_files_into_a_worktree_folder(
    tmp_path, monkeypatch, settings
):
    from asgiref.sync import async_to_sync

    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.attachments import save_session_file

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, _, plugin = orca_bot(
        tmp_path, config='environment: devbox, executable: orca-test, files_host: ""'
    )
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (worktree / "escape").symlink_to(tmp_path / "elsewhere")
    monkeypatch.setattr(type(plugin), "worktree_path", lambda self, w: str(worktree))
    tool = next(t for t in plugin._tools() if t.name == "orca_upload")
    assert tool.requires_approval

    user = User.objects.create(username="uploader")
    session = async_to_sync(bot.main_session)(user)
    design = ConversationSession.objects.create(user=user, bot_name="design")
    save_session_file(design, "home.png", b"\x89PNG home")
    save_session_file(design, "tree.json", b'{"boards": []}')
    save_session_file(session, "brief.md", b"# Build it")
    ctx = ToolContext(bot=bot, session=session, user=user)

    written = plugin.upload(
        ctx, "wt", ["home.png", "tree.json"], "design", str(design.id)
    )
    assert [(w["file"], w["size"]) for w in written] == [
        ("home.png", 9),
        ("tree.json", 14),
    ]
    assert (worktree / "design" / "home.png").read_bytes() == b"\x89PNG home"
    plugin.upload(
        ctx, "wt", ["brief.md"], "docs/spec"
    )  # this chat's files, a nested folder
    assert (worktree / "docs" / "spec" / "brief.md").read_text() == "# Build it"

    for files, folder, error in (
        (["home.png"], "../out", "outside the worktree"),
        (["home.png"], "escape", "outside the worktree"),
        (["nope.png"], "design", "No file 'nope.png'"),
    ):
        with pytest.raises(ValueError, match=error):
            plugin.upload(ctx, "wt", files, folder, str(design.id))
    with pytest.raises(ValueError, match="can't be written"):
        plugin.push(str(worktree), "design", ".env", b"x")
    assert not (tmp_path / "elsewhere" / "home.png").exists()
    # Uploads have their own limit (200 MB by default), apart from orca_attach's.
    assert plugin.max_upload_bytes == 200_000_000
    plugin.max_upload_bytes = 5
    with pytest.raises(ValueError, match="larger than 5 bytes"):
        plugin.upload(ctx, "wt", ["home.png"], "design", str(design.id))


@pytest.mark.django_db(transaction=True)
def test_orca_screenshot_attaches_the_image(tmp_path, monkeypatch, settings):
    import base64

    from asgiref.sync import async_to_sync

    from django_ergo.bots.tools import ToolContext
    from django_ergo.plugins.orca import is_read_only

    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, _, plugin = orca_bot(tmp_path)
    calls = []
    png = b"\x89PNG\r\n\x1a\nfake"

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if "--page" in argv and argv[argv.index("--page") + 1] == "gone":
            out = '{"ok": false, "error": {"message": "Screenshot timed out"}}'
        else:
            out = json.dumps(
                {
                    "ok": True,
                    "result": {"data": base64.b64encode(png).decode(), "format": "png"},
                }
            )
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr("django_ergo.plugins.orca.subprocess.run", fake_run)
    user = User.objects.create(username="shooter")
    session = async_to_sync(bot.main_session)(user)
    ctx = ToolContext(bot=bot, session=session, user=user)
    shot = plugin.screenshot(ctx, worktree="path:/w", page="p1")
    assert shot["filename"].startswith("screenshot-") and shot["filename"].endswith(
        ".png"
    )
    assert session.attachments.get().file.read() == png
    assert calls[-1][:7] == [
        "orca-test",
        "screenshot",
        "--format",
        "png",
        "--worktree",
        "path:/w",
        "--page",
    ]
    assert calls[-1][-3:] == ["--environment", "devbox", "--json"]
    with pytest.raises(ValueError, match="Screenshot timed out"):
        plugin.screenshot(ctx, page="gone")
    assert "orca_screenshot" in [tool.name for tool in plugin._tools()]
    assert (
        is_read_only(["tab", "list"])
        and is_read_only(["snapshot"])
        and not is_read_only(["click"])
    )


def _turn_context(call):
    return "\n".join(
        block.get("text", "")
        for message in call["messages"]
        if isinstance(message.get("content"), list)
        for block in message["content"]
        if block.get("type") == "text"
        and block.get("text", "").startswith("<turn-context>")
    )


def _fake_gh(plugin, monkeypatch, prs, logs=None):
    """Answer the plugin's gh calls from ``prs`` (number -> pr view JSON)."""
    calls = []
    real_run = plugin.run

    def run(args, cwd=None):
        if args[0] != "gh":
            return real_run(args, cwd)
        calls.append(args)
        if args[1:3] == ["pr", "view"]:
            return json.dumps(prs[int(args[3])])
        if args[1:3] == ["run", "view"]:
            return (logs or {})[args[5]]
        return ""

    monkeypatch.setattr(plugin, "run", run)
    return calls


@pytest.mark.django_db
def test_bot_fixes_its_own_pr_instead_of_opening_another(bot_repo, monkeypatch):
    remote, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    branch = "bot/manager/20261029-1200-kinder"
    git(work, "checkout", "-b", branch)
    (work / "bots/manager/agents.md").write_text("Be kindd.")
    git(work, "add", "-A")
    git(work, "commit", "-m", "Kinder")
    git(work, "push", "origin", branch)
    git(work, "checkout", "main")
    pr = {
        "number": 9,
        "url": "https://github.com/acme/bots/pull/9",
        "state": "OPEN",
        "headRefName": branch,
        "isCrossRepository": False,
    }
    others = {**pr, "number": 10, "headRefName": "claude/someone-else"}
    calls = _fake_gh(plugin, monkeypatch, {9: pr, 10: others})

    with pytest.raises(ValueError, match="isn't a pull request manager opened"):
        plugin.checkout_pr(10)
    plugin.write("bots/manager/notes.md", "wip")
    with pytest.raises(ValueError, match="unpublished changes"):
        plugin.checkout_pr(9)
    plugin.discard()

    assert "PR #9" in plugin.checkout_pr(9)
    assert plugin.read("bots/manager/agents.md") == "Be kindd."  # the PR's files
    assert "updates PR #9" in plugin.status()
    plugin.write("bots/manager/agents.md", "Be kind.")
    result = plugin.publish("Fix the typo")

    assert result.startswith("Pushed ") and "to PR #9" in result
    assert git(remote, "log", "--format=%s", branch).splitlines()[:2] == [
        "Fix the typo",
        "Kinder",
    ]
    assert not any(c[:3] == ["gh", "pr", "create"] for c in calls)
    assert plugin.draft_pr is None  # the next change starts from main again
    assert "(clean)" in plugin.status()
    assert plugin.read("bots/manager/agents.md") != "Be kind."

    pr["state"] = "MERGED"
    with pytest.raises(ValueError, match="#9 is merged"):
        plugin.checkout_pr(9)


@pytest.mark.django_db
def test_pushing_to_a_pr_keeps_commits_someone_else_pushed(
    bot_repo, tmp_path, monkeypatch
):
    remote, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    branch = "bot/manager/1-x"
    git(work, "push", "origin", f"main:{branch}")
    pr = {"number": 3, "state": "OPEN", "headRefName": branch, "url": ""}
    _fake_gh(plugin, monkeypatch, {3: pr})
    plugin.checkout_pr(3)
    plugin.write("bots/manager/a.md", "a")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-b", branch, str(remote), str(other))
    (other / "b.md").write_text("b")
    git(other, "add", "-A")
    git(other, "commit", "-m", "theirs")
    git(other, "push", "origin", branch)

    plugin.publish("mine")
    assert git(remote, "log", "--format=%s", branch).splitlines()[:2] == [
        "mine",
        "theirs",
    ]


@pytest.mark.django_db
def test_pr_status_shows_failed_checks_with_their_logs(bot_repo, monkeypatch):
    _, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    pr = {
        "number": 9,
        "title": "Kinder",
        "url": "https://github.com/acme/bots/pull/9",
        "state": "OPEN",
        "isDraft": False,
        "headRefName": "bot/manager/x",
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "statusCheckRollup": [
            {
                "name": "pytest",
                "conclusion": "FAILURE",
                "detailsUrl": "https://github.com/acme/bots/actions/runs/11/job/22",
            },
            {"name": "lint", "conclusion": "SUCCESS", "detailsUrl": ""},
        ],
        "latestReviews": [
            {"author": {"login": "lee"}, "state": "CHANGES_REQUESTED", "body": "Typo"}
        ],
        "comments": [{"author": {"login": "lee"}, "body": "see CI"}],
    }
    log = (
        "pytest\tRun tests\t2026-10-29T17:40:01.1234567Z FAILED test_launch\n"
        "pytest\tRun tests\t2026-10-29T17:40:01.2Z assert 1000 == 4000\n"
    )
    calls = _fake_gh(plugin, monkeypatch, {9: pr}, {"22": log})

    out = plugin.pr_status(9)
    assert "Checks: failing" in out
    assert (
        "- pytest: failure https://github.com/acme/bots/actions/runs/11/job/22" in out
    )
    assert "- lint: success" in out
    assert "FAILED test_launch\nassert 1000 == 4000" in out
    assert "Review by lee: changes_requested\nTypo" in out
    assert "Comment by lee:\nsee CI" in out
    assert ["gh", "run", "view", "11", "--job", "22", "--log-failed"] in calls


@pytest.mark.django_db
def test_closing_only_the_bots_own_prs(bot_repo, monkeypatch):
    _, work = bot_repo
    _, _, plugin = management_bot(work, "propose_pr")
    mine = {"number": 1, "state": "OPEN", "headRefName": "bot/manager/a"}
    theirs = {"number": 2, "state": "OPEN", "headRefName": "bot/other/a"}
    calls = _fake_gh(plugin, monkeypatch, {1: mine, 2: theirs})
    with pytest.raises(ValueError, match="isn't a pull request manager opened"):
        plugin.close_pr(2)
    assert plugin.close_pr(1, "Replaced by #3") == "Closed #1."
    assert calls[-1] == [
        "gh", "pr", "close", "1", "--delete-branch", "--comment", "Replaced by #3",
    ]  # fmt: skip
    tools = {t.name: t for t in plugin._tools()}
    assert tools["ergo_config_repo_close_pr"].requires_approval
    assert not tools["ergo_config_repo_checkout_pr"].requires_approval
    plugin.mode = "merge_main"
    names = {t.name for t in plugin._tools()}
    assert "ergo_config_repo_pr_status" in names
    assert "ergo_config_repo_checkout_pr" not in names


@pytest.mark.django_db
def test_publish_records_the_pr_in_the_chat(bot_repo, monkeypatch):
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.models import ConversationSession

    _, work = bot_repo
    bot, _, plugin = management_bot(work, "propose_pr")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add bot")
    git(work, "push")
    real_run = plugin.run
    monkeypatch.setattr(
        plugin,
        "run",
        lambda args, cwd=None: (
            "https://github.com/acme/bots/pull/8\n"
            if args[0] == "gh"
            else real_run(args, cwd)
        ),
    )
    user = User.objects.create_user("lee")
    session = ConversationSession.objects.create(user=user, bot_name="manager")
    ctx = ToolContext(bot=bot, session=session, user=user)
    toolkit = FunctionToolkit(plugin._tools(ctx), ctx)
    plugin.write("bots/manager/agents.md", "Be kind.")
    toolkit.execute_tool("ergo_config_repo_publish", {"message": "Kinder"})
    assert list(session.attachments.values_list("url", flat=True)) == [
        "https://github.com/acme/bots/pull/8"
    ]
