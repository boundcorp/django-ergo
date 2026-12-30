"""Initialize a private, single-owner local Ergonaut installation."""

import argparse
import json
import os
import tempfile
from pathlib import Path

STARTER = """name: dev
description: Your local development orchestrator
engine: {type: openai, config: {model: gpt-6-luna}}
orchestration: true
plugins:
  - {name: bash, approve: true}
# Optional Orca workers: {name: orca, approve_changes: true, files_host: ""}
skills: {include: [ergo-client, ergonaut-local]}
"""


def write_private_json(path: Path, value: dict) -> None:
    """Replace credentials atomically; the temporary file is private from creation."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".remote-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def initialize(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ergonaut init", description=__doc__)
    parser.add_argument("--dir", default=os.environ.get("DATA_DIR", "~/.ergonaut"))
    parser.add_argument(
        "--remote-config", default=os.environ.get("ERGONAUT_REMOTE_CONFIG", "~/.config/ergonaut/remote.json")
    )
    parser.add_argument("--username", default="local")
    parser.add_argument("--port", type=int, default=8822)
    parser.add_argument("--url", default="")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--no-default", action="store_true")
    parser.add_argument("--orca", action="store_true", help="Include the optional Orca worker plugin")
    args = parser.parse_args(argv)
    data = Path(args.dir).expanduser().resolve()
    remote = Path(args.remote_config).expanduser()
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    data.chmod(0o700)
    folder = data / "bots" / "dev"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    bot = folder / "bot.yaml"
    if args.force or not bot.exists():
        bot.write_text(
            STARTER.replace(
                '# Optional Orca workers: {name: orca, approve_changes: true, files_host: ""}',
                '  - {name: orca, approve_changes: true, files_host: ""}',
            )
            if args.orca
            else STARTER
        )
    # Initialization always targets embedded local Postgres, never a deployment's URL.
    os.environ.pop("DATABASE_URL", None)
    os.environ["DATA_DIR"] = str(data)
    os.environ["ERGONAUT_RUNTIME"] = "local"
    os.environ.setdefault("ERGONAUT_BOTS", str(data / "bots"))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ergonaut.settings")
    import django
    from django.core.management import call_command

    django.setup()
    call_command("migrate", interactive=False, verbosity=0)
    from ergonaut.apps.users.models import ApiKey, User

    user, created = User.objects.get_or_create(
        username=args.username, defaults={"is_staff": True, "is_superuser": True}
    )
    if created:
        user.set_unusable_password()
        user.save(update_fields=["password"])
    config = json.loads(remote.read_text()) if remote.exists() else {"servers": {}}
    servers = config.setdefault("servers", {})
    previous_key = servers.get("local", {}).get("key", "")
    existing = ApiKey.objects.filter(user=user, name="ergonaut-local", revoked_at__isnull=True)
    key_record = next((key for key in existing if key.key_hash == ApiKey.hash(previous_key)), None)
    if key_record is None:
        key_record, previous_key = ApiKey.issue(user, name="ergonaut-local")
    servers["local"] = {"url": args.url.rstrip("/") or f"http://127.0.0.1:{args.port}", "key": previous_key}
    if not args.no_default:
        config["default"] = "local"
    write_private_json(remote, config)
    print(f"Local owner: {user.username}; API key: {key_record.hint}…; credentials: {remote}")
    print(f"Bot: {bot}\nStart: ergonaut up --local --port {args.port}")
    return 0
