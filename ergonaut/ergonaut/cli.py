"""The ``ergonaut`` command.

ergonaut init     # initialize a private local owner, bot and API credentials
ergonaut up       # everything in one process tree; see ergonaut/up.py
ergonaut up --local  # single-process local runtime (no Redis/Celery/Garage)
ergonaut web      # migrate, then serve the web app, API, admin and webhooks
ergonaut worker   # Celery worker
ergonaut beat     # Celery beat
ergonaut bots     # every bot's long-running plugins
ergonaut check    # load the bots and report problems
ergonaut bot-cost BOT   # read-only per-turn context cost report (--json, --session ID)
ergonaut chat BOT # chat with a bot's root session in the terminal
ergonaut upgrade  # upgrade to the newest GitHub release once idle; see ergonaut/upgrades
ergonaut manage … # any manage.py command
ergonaut remote … # use another Ergonaut server's bots over its API (ergonaut remote -h)
"""

import os
import subprocess
import sys

from django_ergo.protected_env import scrubbed_env

USAGE = __doc__


def manage(*args: str) -> int:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ergonaut.settings")
    from django.core.management import execute_from_command_line

    execute_from_command_line(["ergonaut", *args])
    return 0


def run(*args: str, application: bool = False) -> int:
    # These trusted host services consume configured provider keys themselves;
    # they are not coding/tool children. Selective pod injection is the boundary.
    env = os.environ.copy() if application else scrubbed_env()
    return subprocess.call(list(args), env=env)


def remote(argv: list[str]) -> int:
    """The Ergo client skill's ergonaut-remote script, which also runs on its own."""
    import importlib.util
    from pathlib import Path

    import django_ergo.bots

    path = Path(django_ergo.bots.__file__).parent / "skill_library" / "ergo-client" / "scripts" / "ergonaut_remote.py"
    spec = importlib.util.spec_from_file_location("ergonaut_remote", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main(argv)


def remote_main() -> int:
    return remote(sys.argv[1:])


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in {"-h", "--help", "help"}:
        print(USAGE)
        return 0
    command, rest = argv[0], argv[1:]
    if command == "init":
        from ergonaut.init import initialize

        return initialize(rest)
    if command == "remote":
        return remote(rest)
    if command != "up":
        from ergonaut.up import attach

        attach()  # an ``ergonaut up`` running here: use its database, broker and storage
    port = os.environ.get("PORT", "8000")
    if command == "up":
        from ergonaut.up import up

        return up(rest)
    if command == "web":
        from ergonaut.apps.bots.local_runner import validate_local_auto_login

        try:
            validate_local_auto_login(bind_host="0.0.0.0", argv=rest, require_bind_host=True)
        except ValueError as exc:
            print(f"refusing to start: {exc}", file=sys.stderr)
            return 1
        manage("migrate", "--noinput")
        return run(
            sys.executable,
            "-m",
            "uvicorn",
            "ergonaut.asgi:application",
            "--host",
            "0.0.0.0",
            "--port",
            port,
            *rest,
            application=True,
        )
    if command == "worker":
        return run(sys.executable, "-m", "celery", "-A", "ergonaut", "worker", "-l", "info", *rest, application=True)
    if command == "beat":
        return run(sys.executable, "-m", "celery", "-A", "ergonaut", "beat", "-l", "info", *rest, application=True)
    if command == "bots":
        return manage("bots_serve", *rest)
    if command == "bot-cost":
        return manage("ergo_bot_cost", *rest)
    if command == "check":
        return manage("bots_check", *rest)
    if command == "chat":
        return manage("bots_chat", *rest)
    if command == "upgrade":
        return manage("upgrade", *rest)
    if command == "manage":
        return manage(*rest)
    print(f"Unknown command {command!r}\n{USAGE}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
