import importlib

from ergonaut.settings import project


def test_lifecycle_events_environment_toggle_is_opt_in(monkeypatch):
    key = "ERGONAUT_LIFECYCLE_EVENTS"
    try:
        with monkeypatch.context() as env:
            env.delenv(key, raising=False)
            assert importlib.reload(project).DJANGO_ERGO["LIFECYCLE_EVENTS_ENABLED"] is False

            for value in ("1", "true", "yes", "on", "TrUe", "YES", "ON"):
                env.setenv(key, value)
                assert importlib.reload(project).DJANGO_ERGO["LIFECYCLE_EVENTS_ENABLED"] is True

            for value in ("", "0", "false", "enabled"):
                env.setenv(key, value)
                assert importlib.reload(project).DJANGO_ERGO["LIFECYCLE_EVENTS_ENABLED"] is False
    finally:
        importlib.reload(project)


def test_agy_usage_command_comes_from_the_environment(monkeypatch):
    key = "ERGONAUT_AGY_USAGE_COMMAND"
    try:
        with monkeypatch.context() as env:
            env.delenv(key, raising=False)
            assert importlib.reload(project).DJANGO_ERGO["AGY_USAGE_COMMAND"] == ""
            env.setenv(key, "  ssh devbox agy usage --json  ")
            assert importlib.reload(project).DJANGO_ERGO["AGY_USAGE_COMMAND"] == "ssh devbox agy usage --json"
            env.setenv(key, "")
            assert importlib.reload(project).DJANGO_ERGO["AGY_USAGE_COMMAND"] == ""
    finally:
        importlib.reload(project)


def test_agy_delegate_is_off_unless_the_environment_turns_it_on(monkeypatch):
    try:
        with monkeypatch.context() as env:
            env.delenv("ERGONAUT_AGY_DELEGATE", raising=False)
            env.delenv("ERGONAUT_AGY_DELEGATE_COMMAND", raising=False)
            env.delenv("ERGONAUT_AGY_DELEGATE_SSH_COMMAND", raising=False)
            reloaded = importlib.reload(project)
            assert reloaded.DJANGO_ERGO["AGY_DELEGATE_ENABLED"] is False
            assert reloaded.DJANGO_ERGO["AGY_DELEGATE_COMMAND"] == "agy"
            assert reloaded.DJANGO_ERGO["AGY_DELEGATE_SSH_COMMAND"] == ""
            for value in ("", "0", "false", "off", "no", "maybe"):
                env.setenv("ERGONAUT_AGY_DELEGATE", value)
                assert importlib.reload(project).DJANGO_ERGO["AGY_DELEGATE_ENABLED"] is False
            env.setenv("ERGONAUT_AGY_DELEGATE", " True ")
            env.setenv("ERGONAUT_AGY_DELEGATE_COMMAND", " /home/dev/.local/bin/agy ")
            env.setenv("ERGONAUT_AGY_DELEGATE_SSH_COMMAND", " ssh -T devbox ")
            reloaded = importlib.reload(project)
            assert reloaded.DJANGO_ERGO["AGY_DELEGATE_ENABLED"] is True
            assert reloaded.DJANGO_ERGO["AGY_DELEGATE_COMMAND"] == "/home/dev/.local/bin/agy"
            assert reloaded.DJANGO_ERGO["AGY_DELEGATE_SSH_COMMAND"] == "ssh -T devbox"
    finally:
        importlib.reload(project)


def test_worker_chat_tools_default_on_and_follow_the_environment(monkeypatch):
    key = "ERGONAUT_WORKER_CHAT_TOOLS"
    try:
        with monkeypatch.context() as env:
            env.delenv(key, raising=False)
            env.delenv("ERGONAUT_PUBLIC_URL", raising=False)
            reloaded = importlib.reload(project)
            assert reloaded.DJANGO_ERGO["WORKER_CHAT_TOOLS_ENABLED"] is True
            assert reloaded.DJANGO_ERGO["WORKER_CHAT_TOOLS_URL"] == ""
            env.setenv("ERGONAUT_PUBLIC_URL", "https://ergo.example.test")
            reloaded = importlib.reload(project)
            assert reloaded.DJANGO_ERGO["WORKER_CHAT_TOOLS_URL"] == "https://ergo.example.test/api/worker-chat-tools"
            for value in ("0", "false", "off", ""):
                env.setenv(key, value)
                assert importlib.reload(project).DJANGO_ERGO["WORKER_CHAT_TOOLS_ENABLED"] is False
    finally:
        importlib.reload(project)


def test_admission_drain_environment_toggle_is_opt_in(monkeypatch):
    key = "ERGONAUT_ADMISSION_DRAIN"
    try:
        with monkeypatch.context() as env:
            env.delenv(key, raising=False)
            assert importlib.reload(project).DJANGO_ERGO["ADMISSION_DRAIN_ENABLED"] is False
            for value in ("1", "true", "yes", "on", "True"):
                env.setenv(key, value)
                assert importlib.reload(project).DJANGO_ERGO["ADMISSION_DRAIN_ENABLED"] is True
            for value in ("", "0", "false", "off", "no"):
                env.setenv(key, value)
                assert importlib.reload(project).DJANGO_ERGO["ADMISSION_DRAIN_ENABLED"] is False
    finally:
        importlib.reload(project)


def test_local_auto_login_settings_rejects_non_loopback_bind_host(monkeypatch):
    import pytest
    from django.core.exceptions import ImproperlyConfigured

    try:
        with monkeypatch.context() as env:
            env.setenv("ERGONAUT_RUNTIME", "local")
            env.setenv("ERGONAUT_LOCAL_AUTO_LOGIN", "true")
            env.setenv("ERGONAUT_BIND_HOST", "0.0.0.0")
            with pytest.raises(ImproperlyConfigured, match="non-loopback"):
                importlib.reload(project)

            env.setenv("ERGONAUT_BIND_HOST", "127.0.0.1")
            reloaded = importlib.reload(project)
            assert reloaded.ERGONAUT_LOCAL_AUTO_LOGIN is True
            assert reloaded.ALLOWED_HOSTS == ["127.0.0.1", "localhost", "::1"]
            assert reloaded.CELERY_TASK_ALWAYS_EAGER is False
    finally:
        importlib.reload(project)
