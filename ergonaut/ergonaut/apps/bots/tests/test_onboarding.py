"""Private local bootstrap, API credential and editable/frontend contracts."""

import json
import stat
from unittest.mock import patch

import pytest
from django_ergo.bots.runtime import Bot

from ergonaut.cli import main
from ergonaut.init import initialize


@pytest.mark.django_db(transaction=True)
def test_init_private_idempotent_owner_and_api_key(tmp_path, monkeypatch, capsys, client):
    from ergonaut.apps.users.models import ApiKey, User

    for name in ("DATA_DIR", "ERGONAUT_RUNTIME", "ERGONAUT_BOTS", "DJANGO_SETTINGS_MODULE"):
        monkeypatch.setenv(name, __import__("os").environ.get(name, ""))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    data = tmp_path / "data"
    remote = tmp_path / "config" / "remote.json"
    remote.parent.mkdir()
    remote.write_text(json.dumps({"default": "prod", "servers": {"prod": {"url": "https://prod", "key": "old"}}}))
    args = ["--dir", str(data), "--remote-config", str(remote)]
    # The test database already has migrations; assert init uses migrate without
    # invoking it against the active transaction. Separate subprocess smoke tests
    # exercise migration against a fresh embedded PostgreSQL cluster.
    with patch("django.core.management.call_command") as migrate:
        assert initialize(args) == 0
    migrate.assert_called_once_with("migrate", interactive=False, verbosity=0)
    config = json.loads(remote.read_text())
    secret = config["servers"]["local"]["key"]
    output = capsys.readouterr().out
    assert secret not in output
    assert str(remote) in output
    assert config["default"] == "local"
    assert config["servers"]["prod"]["key"] == "old"
    assert stat.S_IMODE(data.stat().st_mode) == 0o700
    assert stat.S_IMODE(remote.stat().st_mode) == 0o600
    owner = User.objects.get(username="local")
    assert owner.is_staff and owner.is_superuser and not owner.has_usable_password()
    assert ApiKey.user_for(secret) == owner
    response = client.get("/api/auth/me", HTTP_AUTHORIZATION=f"Bearer {secret}")
    assert response.status_code == 200
    bot = data / "bots" / "dev" / "bot.yaml"
    definition = Bot.load(bot.parent).definition
    assert definition.name == "dev"
    assert definition.orchestration
    assert not any(plugin.name == "orca" for plugin in definition.plugins)
    bot.write_text("name: customized\n")
    with patch("django.core.management.call_command"):
        assert initialize(args) == 0
    assert bot.read_text() == "name: customized\n"
    assert ApiKey.objects.filter(user=owner, name="ergonaut-local").count() == 1
    assert json.loads(remote.read_text())["servers"]["local"]["key"] == secret
    monkeypatch.setenv("DATA_DIR", str(data))
    monkeypatch.setenv("ERGONAUT_REMOTE_CONFIG", str(remote))
    config["default"] = "prod"
    remote.write_text(json.dumps(config))
    with patch("django.core.management.call_command"):
        assert initialize(["--force", "--orca", "--no-default", "--port", "9988"]) == 0
    definition = Bot.load(bot.parent).definition
    orca = next(plugin for plugin in definition.plugins if plugin.name == "orca")
    assert orca.config["approve_changes"] is True
    assert orca.config["files_host"] == ""
    assert json.loads(remote.read_text())["default"] == "prod"
    assert json.loads(remote.read_text())["servers"]["local"]["url"] == "http://127.0.0.1:9988"


def test_init_cli_does_not_attach(monkeypatch):
    monkeypatch.setattr("ergonaut.init.initialize", lambda args: 42)
    monkeypatch.setattr("ergonaut.up.attach", lambda: pytest.fail("init attached to a deployment"))
    assert main(["init"]) == 42


def test_private_config_parent(tmp_path):
    from ergonaut.init import write_private_json

    path = tmp_path / "new" / "remote.json"
    write_private_json(path, {"servers": {}})
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_frontend_resolution(tmp_path, monkeypatch):
    from ergonaut.settings import project

    settings_file = tmp_path / "ergonaut" / "settings" / "project.py"
    settings_file.parent.mkdir(parents=True)
    settings_file.touch()
    monkeypatch.setattr(project, "__file__", str(settings_file))
    monkeypatch.delenv("FRONTEND_DIST", raising=False)
    assert project.frontend_dist() == str(tmp_path / "ergonaut" / "frontend_dist")
    editable = tmp_path / "frontend" / "dist"
    editable.mkdir(parents=True)
    assert project.frontend_dist() == str(editable)
    monkeypatch.setenv("FRONTEND_DIST", "/explicit/frontend")
    assert project.frontend_dist() == "/explicit/frontend"
