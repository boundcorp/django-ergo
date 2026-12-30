"""``ergonaut up``: run everything in one container.

Each backing service starts only when its URL is not set, so the same
command runs fully self-contained on a laptop and as a thin app container
next to managed Postgres, Redis and S3:

=====================  ============================================  ==============
Setting                Unset                                         Set
=====================  ============================================  ==============
``DATABASE_URL``       embedded Postgres + pgvector (pgserver)       use it
``CELERY_BROKER_URL``  ``redis-server`` if installed, else no queue  use it
``S3_ENDPOINT_URL``    ``garage`` if installed, else local files     use it
=====================  ============================================  ==============

Then it runs the web app, the Celery worker and beat (when there is a
broker) and the bot runner, and stops them all if any one exits. Data
lives under ``DATA_DIR`` (``/data`` in the image).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from ergonaut.apps.bots.local_runner import is_loopback_host, local_auto_login_enabled, validate_local_auto_login

GARAGE_CONFIG = """\
metadata_dir = "{data}/meta"
data_dir = "{data}/data"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "127.0.0.1:3901"
rpc_public_addr = "127.0.0.1:3901"
rpc_secret = "{rpc_secret}"

[s3_api]
s3_region = "garage"
api_bind_addr = "127.0.0.1:{port}"
root_domain = ".s3.garage.localhost"
"""


def log(message: str) -> None:
    print(f"[ergonaut up] {message}", file=sys.stderr, flush=True)


def data_dir() -> Path:
    path = Path(os.environ.get("DATA_DIR") or os.path.expanduser("~/.ergonaut"))
    path.mkdir(parents=True, exist_ok=True)
    return path


STATE_FILE = "up.json"


def write_state(sup: Supervisor, data: Path) -> None:
    """Record the services this ``up`` started, so other ``ergonaut`` commands
    (``manage shell``, ``chat``) use the same database, broker and storage."""
    started = {k: v for k, v in sup.env.items() if os.environ.get(k) != v}
    path = data / STATE_FILE
    path.touch(mode=0o600)
    path.write_text(json.dumps({"pid": os.getpid(), "env": started}))


def clear_state(data: Path) -> None:
    path = data / STATE_FILE
    with contextlib.suppress(OSError, ValueError):
        if json.loads(path.read_text()).get("pid") == os.getpid():
            path.unlink()


def attach() -> list[str]:
    """Take the services of a running ``up`` for settings this process doesn't set.

    Without it, ``ergonaut manage shell`` next to ``ergonaut up`` has no broker:
    tasks run inline, so a queued bot turn runs inside the shell (which then
    doesn't exit until the turn ends) and its in-process inbox and lock miss the
    real ones. Returns the names it set.
    """
    path = data_dir() / STATE_FILE
    try:
        state = json.loads(path.read_text())
        os.kill(int(state["pid"]), 0)
    except (OSError, ValueError, KeyError, TypeError):
        return []
    added = [k for k in state.get("env", {}) if k not in os.environ]
    for key in added:
        os.environ[key] = state["env"][key]
    return added


def free_port(preferred: int) -> int:
    """``preferred`` if nothing listens on it, else any free local port."""
    import socket

    for candidate in (preferred, 0):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return sock.getsockname()[1]
    raise RuntimeError("no free port")


def wait_for(check, what: str, timeout: float = 30) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if check():
                return
        except Exception:  # noqa: BLE001 - keep polling until the deadline
            pass
        time.sleep(0.3)
    raise RuntimeError(f"{what} did not start within {timeout:.0f}s")


@dataclass
class Supervisor:
    env: dict = field(default_factory=lambda: dict(os.environ))
    procs: dict = field(default_factory=dict)
    keep: list = field(default_factory=list)

    def start(self, name: str, *args: str, **kwargs) -> subprocess.Popen:
        log(f"starting {name}: {' '.join(args)}")
        proc = subprocess.Popen(list(args), env=self.env, **kwargs)
        self.procs[name] = proc
        return proc

    def stop(self) -> None:
        for proc in self.procs.values():
            if proc.poll() is None:
                proc.terminate()
        end = time.monotonic() + 20
        for proc in self.procs.values():
            try:
                proc.wait(timeout=max(0.1, end - time.monotonic()))
            except subprocess.TimeoutExpired:
                proc.kill()
        for item in self.keep:
            stop = getattr(item, "cleanup", None)
            if stop:
                stop()

    def watch(self) -> int:
        while True:
            for name, proc in self.procs.items():
                code = proc.poll()
                if code is not None:
                    log(f"{name} exited with {code}; stopping everything")
                    return code or 1
            time.sleep(0.5)


# -- backing services ---------------------------------------------------------


def start_postgres(sup: Supervisor, data: Path) -> None:
    for name in ("LC_ALL", "LANG", "LC_CTYPE"):
        os.environ.setdefault(name, "C.UTF-8")
    import pgserver

    server = pgserver.get_server(str(data / "pgdata"), cleanup_mode="stop")
    sup.keep.append(server)
    server.psql("CREATE EXTENSION IF NOT EXISTS vector;")
    sup.env["DATABASE_URL"] = server.get_uri()
    log(f"embedded Postgres at {data / 'pgdata'}")


def start_redis(sup: Supervisor, data: Path) -> bool:
    binary = shutil.which("redis-server")
    if not binary:
        log("no CELERY_BROKER_URL and no redis-server: tasks run inline, no worker or beat")
        return False
    port = sup.env.get("ERGONAUT_REDIS_PORT") or str(free_port(6379))
    folder = data / "redis"
    folder.mkdir(exist_ok=True)
    sup.start(
        "redis",
        binary,
        "--bind", "127.0.0.1",
        "--port", port,
        "--dir", str(folder),
        "--appendonly", "yes",
        "--save", "",
    )  # fmt: skip
    url = f"redis://127.0.0.1:{port}/0"
    wait_for(lambda: _redis_ping(int(port)), "redis")
    sup.env["CELERY_BROKER_URL"] = url
    sup.env.setdefault("REDIS_URL", url)
    return True


def _redis_ping(port: int) -> bool:
    import socket

    with socket.create_connection(("127.0.0.1", port), timeout=1) as sock:
        sock.sendall(b"PING\r\n")
        return sock.recv(16).startswith(b"+PONG")


def start_garage(sup: Supervisor, data: Path) -> None:
    binary = shutil.which("garage")
    if not binary:
        log("no S3_ENDPOINT_URL and no garage: files are stored under DATA_DIR")
        sup.env.setdefault("MEDIA_ROOT", str(data / "media"))
        return
    folder = data / "garage"
    folder.mkdir(exist_ok=True)
    port = sup.env.get("ERGONAUT_GARAGE_PORT", "3900")
    state_file = folder / "ergonaut.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    if not state:
        state = {
            "rpc_secret": secrets.token_hex(32),
            "key_id": "GK" + secrets.token_hex(12),
            "secret": secrets.token_hex(32),
            "bucket": sup.env.get("AWS_STORAGE_BUCKET_NAME", "ergonaut-media"),
            "ready": False,
        }
        state_file.write_text(json.dumps(state))
        state_file.chmod(0o600)
    config = folder / "garage.toml"
    config.write_text(GARAGE_CONFIG.format(data=folder, rpc_secret=state["rpc_secret"], port=port))
    config.chmod(0o600)

    sup.env.setdefault("RUST_LOG", "garage=warn")
    sup.start("garage", binary, "-c", str(config), "server")

    def garage(*args: str) -> str:
        return subprocess.run([binary, "-c", str(config), *args], check=True, capture_output=True, text=True).stdout

    wait_for(lambda: garage("status"), "garage")
    if not state["ready"]:
        node = garage("node", "id", "-q").strip().split("@")[0]
        garage("layout", "assign", "-z", "local", "-c", "10G", node)
        garage("layout", "apply", "--version", "1")
        garage("key", "import", "--yes", "-n", "ergonaut", state["key_id"], state["secret"])
        garage("bucket", "create", state["bucket"])
        garage("bucket", "allow", "--read", "--write", "--owner", state["bucket"], "--key", "ergonaut")
        state["ready"] = True
        state_file.write_text(json.dumps(state))
    sup.env.update(
        S3_ENDPOINT_URL=f"http://127.0.0.1:{port}",
        AWS_ACCESS_KEY_ID=state["key_id"],
        AWS_SECRET_ACCESS_KEY=state["secret"],
        AWS_STORAGE_BUCKET_NAME=state["bucket"],
        AWS_S3_REGION_NAME="garage",
    )
    log(f"embedded Garage at {folder}, bucket {state['bucket']}")


# -- the app ------------------------------------------------------------------


def _parse_up_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="ergonaut up", add_help=True)
    parser.add_argument(
        "--local", action="store_true", help="Run single-process local runtime without Redis/Celery/Garage."
    )
    parser.add_argument("--host", default=None, help="Bind host for the web server.")
    parser.add_argument("--port", default=None, help="Bind port for the web server.")
    parser.add_argument("roles", nargs="*", help="Roles to start (default: all).")
    return parser.parse_args(argv)


def up(argv: list[str]) -> int:
    try:
        args = _parse_up_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    sup = Supervisor()
    default_host = "127.0.0.1" if args.local else "0.0.0.0"
    default_port = "8822" if args.local else "8000"
    host = args.host or sup.env.get("ERGONAUT_HOST") or sup.env.get("UVICORN_HOST") or default_host
    port = str(args.port or sup.env.get("ERGONAUT_PORT") or sup.env.get("PORT") or default_port)

    if local_auto_login_enabled(sup.env):
        if not is_loopback_host(host):
            log(
                f"refusing to start: ERGONAUT_LOCAL_AUTO_LOGIN requires a loopback bind host "
                f"(127.0.0.1, localhost, ::1), got {host!r}"
            )
            return 1
        try:
            validate_local_auto_login(bind_host=host, env=sup.env, argv=argv, require_bind_host=True)
        except ValueError as exc:
            log(f"refusing to start: {exc}")
            return 1

    data = data_dir()
    sup.env["DATA_DIR"] = str(data)
    sup.env["ERGONAUT_BIND_HOST"] = host
    if args.local:
        sup.env["ERGONAUT_RUNTIME"] = "local"
        sup.env.pop("CELERY_BROKER_URL", None)
        sup.env.pop("REDIS_URL", None)
        sup.env.setdefault("ERGONAUT_LIVE_ROLES", "web")
    if not sup.env.get("SECRET_KEY"):
        # A key of its own, kept with the data, instead of the insecure default.
        key_file = data / "secret_key"
        if not key_file.exists():
            key_file.write_text(secrets.token_urlsafe(50))
            key_file.chmod(0o600)
        sup.env["SECRET_KEY"] = key_file.read_text().strip()
    python = sys.executable
    roles = {"web"} if args.local else (set(args.roles) or {"web", "worker", "beat", "bots"})

    def handle(signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, handle)
    try:
        if not sup.env.get("DATABASE_URL"):
            start_postgres(sup, data)
        if args.local:
            broker = False
            if not sup.env.get("S3_ENDPOINT_URL"):
                sup.env.setdefault("MEDIA_ROOT", str(data / "media"))
        else:
            broker = bool(sup.env.get("CELERY_BROKER_URL")) or start_redis(sup, data)
            if not sup.env.get("S3_ENDPOINT_URL"):
                start_garage(sup, data)

        write_state(sup, data)
        subprocess.run([python, "-m", "ergonaut.cli", "manage", "migrate", "--noinput"], env=sup.env, check=True)
        # Bot tables: each bot folder's own migrations/ (see django_ergo.bots.tables).
        # Match ergonaut.apps.bots.loading.bot_paths() (which needs Django set up).
        default_bots = str(data / "bots") if args.local else "/bot"
        bots = [p for p in (sup.env.get("ERGONAUT_BOTS") or default_bots).split(":") if p.strip()]
        if bots:
            subprocess.run([python, "-m", "ergonaut.cli", "manage", "ergo_bot_migrate", *bots], env=sup.env, check=True)
        if "web" in roles:
            sup.start(
                "web",
                python,
                "-m",
                "uvicorn",
                "ergonaut.asgi:application",
                "--host",
                host,
                "--port",
                port,
                "--lifespan",
                "on",
            )
        if broker and "worker" in roles:
            sup.start("worker", python, "-m", "celery", "-A", "ergonaut", "worker", "-l", "info")
            # @bot_task work gets its own worker, so turns waiting on it can't starve it.
            sup.start(
                "bot-tasks",
                python,
                "-m",
                "celery",
                "-A",
                "ergonaut",
                "worker",
                "-l",
                "info",
                "-Q",
                "bot_tasks",
                "-n",
                "bot-tasks@%h",
                "-c",
                "2",
            )
        if broker and "beat" in roles:
            schedule = str(data / "celerybeat-schedule")
            sup.start("beat", python, "-m", "celery", "-A", "ergonaut", "beat", "-l", "info", "-s", schedule)
        if "bots" in roles:
            sup.start("bots", python, "-m", "ergonaut.cli", "bots")
        return sup.watch()
    except KeyboardInterrupt:
        log("stopping")
        return 0
    finally:
        sup.stop()
        clear_state(data)
