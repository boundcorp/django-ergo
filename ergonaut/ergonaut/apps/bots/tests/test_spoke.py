"""Desktop spoke ownership, project identity and discovery contracts."""

import hashlib

import pytest
from django_ergo.bots import webhooks
from django_ergo.conversation.models import ConversationSession, ThreadTag, Worker

from ergonaut.api.spoke import project_identity, sync_dev_project
from ergonaut.apps.bots.loading import load_registry
from ergonaut.apps.bots.tests.fakes import fake_registry
from ergonaut.apps.users.models import ApiKey, User


@pytest.fixture
def spoke(client, tmp_path):
    folder = tmp_path / "devbox"
    folder.mkdir()
    (folder / "bot.yaml").write_text("name: devbox\nengine: {type: claude}\n")
    registry, _ = fake_registry(folder)
    webhooks.set_registry(registry)
    user = User.objects.create_user("spoke-owner")
    _, key = ApiKey.issue(user, "desktop")
    client.defaults["HTTP_AUTHORIZATION"] = f"Bearer {key}"
    yield client, user, registry.get("devbox")
    webhooks.set_registry(load_registry)


def post(client, **values):
    return client.post(
        "/api/bots/spoke/report-work",
        {"repo": "git@github.com:org/repo.git", "summary": "Implemented retries", **values},
        content_type="application/json",
    )


@pytest.mark.parametrize(
    "repo",
    [
        "git@github.com:org/repo.git",
        "github.com:org/repo.git",
        "https://token@github.com/org/repo.git/?token=secret#frag",
        "ssh://git@github.com/org/repo.git",
    ],
)
def test_remote_identity(repo):
    from django_ergo.plugins.agent_usage_scan import canonical_remote

    project = project_identity(repo)
    canonical = "https://github.com/org/repo" if repo.startswith("https:") else "ssh://github.com/org/repo"
    assert project["remote"] == canonical
    assert project["key"] == "remote:" + hashlib.sha256(canonical.encode()).hexdigest()[:24]
    if "?" not in repo and ("@" in repo or "://" in repo):
        assert project["remote"] == canonical_remote(repo)
    assert set(project) == {"confidence", "remote", "key", "name", "repo_root", "branch", "default_branch"}


def test_local_identity(tmp_path):
    project = project_identity(str(tmp_path / "repo" / ".." / "repo"))
    normalized = str(tmp_path / "repo")
    assert project["key"] == "local:" + hashlib.sha256(normalized.encode()).hexdigest()[:24]
    assert project["confidence"] == "local"
    assert project["remote"] == ""
    assert project["repo_root"] == normalized

    win = project_identity(r"C:\Users\dev\sub\..\repo")
    assert win["confidence"] == "local"
    assert win["remote"] == ""
    assert win["name"] == "repo"
    assert win["repo_root"] == r"C:\Users\dev\repo"
    assert win["key"] == "local:" + hashlib.sha256(rb"C:\Users\dev\repo").hexdigest()[:24]


@pytest.mark.parametrize(
    "repo",
    [
        "",
        "\n",
        "~",
        "~/repo",
        ".",
        "./repo",
        "../repo",
        "relative/repo",
        "C:relative",
        "javascript:alert(1)",
        "data:text/html,hi",
        "mailto:user@example.com",
        "https://host/repo\x00",
        "ftp://host/repo",
        "https:example.com/repo",
        "https:///repo",
        "https://host:broken/repo",
        "https://host/%0aevil",
        "https://host/space here",
        "https://host/repo\x85",
    ],
)
def test_invalid_identity(repo):
    with pytest.raises(ValueError):
        project_identity(repo)


@pytest.mark.django_db(transaction=True)
def test_report_upserts_owned_spoke_and_tags(spoke):
    client, user, _ = spoke
    response = post(
        client, tags=["kind:feature", "Urgent"], branch="feature", default_branch="main", repo_root="/work/repo"
    )
    assert response.status_code == 200, response.content
    result = response.json()
    assert result["dev_project_synced"] is False
    session = ConversationSession.objects.get(pk=result["session_id"])
    assert session.user == user
    assert set(session.tags) == {"spoke", "antigravity", "kind:feature", "urgent"}
    assert ThreadTag.objects.filter(session=session).count() == 4
    worker = Worker.objects.get(session=session)
    assert worker.state["project"] == result["project"]
    assert worker.state["project"]["branch"] == "feature"
    assert worker.function == "spoke:antigravity"
    response = post(
        client, session_id=str(session.pk), status="completed", summary="Ready for review", title="Retry fix"
    )
    assert response.status_code == 200
    assert Worker.objects.filter(session=session).count() == 1
    worker.refresh_from_db()
    session.refresh_from_db()
    assert worker.status == session.status == "completed"
    assert session.user_title == "Retry fix"
    assert session.metadata["spoke"]["summary"] == "Ready for review"
    assert post(client, session_id=str(session.pk), summary="Follow-up").status_code == 200
    session.refresh_from_db()
    assert session.user_title == "Retry fix"


@pytest.mark.django_db(transaction=True)
def test_best_effort_sync(spoke, monkeypatch):
    client, _, bot = spoke
    calls = []

    class Skills:
        def has_tool(self, name):
            return name == "sync_projects"

        def requires_approval(self, name):
            return False

        def execute_tool(self, name, args):
            calls.append((name, args))
            assert Worker.objects.filter(function="spoke:antigravity").exists()
            return {"ok": True}

    monkeypatch.setattr(bot, "skillset", lambda session: Skills())
    assert post(client).json()["dev_project_synced"] is True
    assert calls == [("sync_projects", {})]
    monkeypatch.setattr(bot, "skillset", lambda session: 1 / 0)
    response = post(client)
    assert response.status_code == 200
    assert response.json()["dev_project_synced"] is False


@pytest.mark.django_db(transaction=True)
def test_ownership_and_validation(spoke):
    client, user, bot = spoke
    other = User.objects.create_user("someone-else")
    session = ConversationSession.objects.create(
        user=other,
        bot_name=bot.name,
        engine_type="claude",
        transport_type="api",
        status="active",
        metadata={"spoke": {}},
    )
    assert post(client, session_id=str(session.pk)).status_code == 404
    user.is_superuser = True
    user.save()
    assert post(client, session_id=str(session.pk)).status_code == 404
    assert post(client, bot="missing").status_code == 404
    assert post(client, summary=" ").status_code == 422
    assert post(client, repo="https:///oops").status_code == 400
    bot.definition.allowed_users = ["someone-else"]
    user.is_superuser = False
    user.save()
    assert post(client, bot=bot.name).status_code == 404
    client.defaults.clear()
    assert post(client).status_code == 401


@pytest.mark.django_db(transaction=True)
def test_local_report_falls_back_to_first_bot_and_normalizes_source(spoke, tmp_path):
    client, _, _ = spoke
    folder = tmp_path / "dev"
    folder.mkdir()
    (folder / "bot.yaml").write_text("name: dev\nengine: {type: claude}\n")
    registry, _ = fake_registry(folder)
    webhooks.set_registry(registry)
    response = post(client, repo=str(tmp_path / "local-repo"), source="Desktop Editor")
    assert response.status_code == 200, response.content
    result = response.json()
    assert result["bot"] == "dev"
    assert result["project"]["confidence"] == "local"
    assert result["project"]["key"] == project_identity(str(tmp_path / "local-repo"))["key"]
    session = ConversationSession.objects.get(pk=result["session_id"])
    assert set(session.tags) == {"spoke", "desktop-editor"}


@pytest.mark.django_db(transaction=True)
def test_async_project_sync_and_error_result(spoke, monkeypatch):
    client, _, bot = spoke

    class Skills:
        def has_tool(self, name):
            return True

        def requires_approval(self, name):
            return False

        async def execute_tool(self, name, args):
            return {"ok": True}

    monkeypatch.setattr(bot, "skillset", lambda session: Skills())
    assert post(client).json()["dev_project_synced"] is True
    monkeypatch.setattr(Skills, "execute_tool", lambda *args: {"error": "sync unavailable"})
    assert post(client).json()["dev_project_synced"] is False


def test_sync_dev_project_with_real_bot_tool_and_function_toolkit():
    from types import SimpleNamespace

    from django_ergo.bots import bot_tool
    from django_ergo.conversation.images import ToolResult
    from django_ergo.conversation.toolkit import FunctionToolkit

    @bot_tool
    def sync_projects_fail() -> dict:
        return {"error": "sync unavailable", "ok": False}

    sync_projects_fail.__ergo_tool__.name = "sync_projects"
    bot_fail = SimpleNamespace(skillset=lambda session: FunctionToolkit([sync_projects_fail]))
    assert sync_dev_project(bot_fail, None) is False

    @bot_tool
    def sync_projects_ok() -> dict:
        return {"ok": True}

    sync_projects_ok.__ergo_tool__.name = "sync_projects"
    bot_ok = SimpleNamespace(skillset=lambda session: FunctionToolkit([sync_projects_ok]))
    assert sync_dev_project(bot_ok, None) is True

    executed = []

    @bot_tool(requires_approval=True)
    def sync_projects_gated() -> dict:
        executed.append(True)
        return {"ok": True}

    sync_projects_gated.__ergo_tool__.name = "sync_projects"
    bot_gated = SimpleNamespace(skillset=lambda session: FunctionToolkit([sync_projects_gated]))
    assert sync_dev_project(bot_gated, None) is False
    assert executed == []

    @bot_tool
    def sync_projects_tool_result() -> ToolResult:
        return ToolResult(text='{"error": "boom", "ok": false}')

    sync_projects_tool_result.__ergo_tool__.name = "sync_projects"
    bot_tool_result = SimpleNamespace(skillset=lambda session: FunctionToolkit([sync_projects_tool_result]))
    assert sync_dev_project(bot_tool_result, None) is False


@pytest.mark.django_db(transaction=True)
def test_report_update_with_session_id_and_empty_bot_uses_session_bot(spoke, tmp_path):
    from django_ergo.bots.runtime import Bot

    client, _user, _ = spoke
    devbox_dir = tmp_path / "multi" / "devbox"
    alpha_dir = tmp_path / "multi" / "alpha"
    devbox_dir.mkdir(parents=True)
    alpha_dir.mkdir(parents=True)
    (devbox_dir / "bot.yaml").write_text("name: devbox\nengine: {type: claude}\n")
    (alpha_dir / "bot.yaml").write_text("name: alpha\nengine: {type: claude}\n")
    registry, _ = fake_registry(devbox_dir)
    registry.add(Bot.load(alpha_dir))
    webhooks.set_registry(registry)

    created = post(client, bot="alpha", summary="Initial alpha work")
    assert created.status_code == 200, created.content
    session_id = created.json()["session_id"]
    assert created.json()["bot"] == "alpha"

    # Updating with session_id and empty bot resolves the owned session's bot ("alpha").
    updated = post(client, session_id=session_id, bot="", summary="Follow-up alpha work")
    assert updated.status_code == 200, updated.content
    assert updated.json()["bot"] == "alpha"
    session = ConversationSession.objects.get(pk=session_id)
    assert session.bot_name == "alpha"
    assert session.metadata["spoke"]["summary"] == "Follow-up alpha work"

    # Revoking access to alpha returns 404 even when bot is omitted.
    registry.get("alpha").definition.allowed_users = ["someone-else"]
    assert post(client, session_id=session_id, bot="", summary="Unauthorized").status_code == 404

    # Rejects relative/tilde/script repos with 400.
    assert post(client, repo="~/repo").status_code == 400
    assert post(client, repo=".").status_code == 400
    assert post(client, repo="javascript:alert(1)").status_code == 400


@pytest.mark.django_db(transaction=True)
def test_recovery_does_not_dispatch_external_spoke_workers(spoke, monkeypatch):
    from django.utils import timezone
    from django_ergo.bots import workers

    from ergonaut.apps.bots.tasks import resume_workers

    client, _, _ = spoke
    result = post(client).json()
    session = ConversationSession.objects.get(pk=result["session_id"])
    ordinary = Worker.objects.create(session=session, bot_name="devbox", title="Managed work", function="task:managed")
    Worker.objects.filter(session=session).update(created_at=timezone.now() - timezone.timedelta(minutes=4))
    scheduled = []
    monkeypatch.setattr(workers, "schedule", lambda worker, delay: scheduled.append(worker.pk))
    assert resume_workers() == 1
    assert scheduled == [ordinary.pk]
    external = Worker.objects.get(pk=result["worker_id"])
    assert external.status == "running"
    assert external.next_poll_at is None
