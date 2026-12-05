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
