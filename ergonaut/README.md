# Ergonaut

Ergonaut hosts [Ergo](../README.md) bots. Point it at bot folders and it
runs them: the web app, API and admin, Celery workers and beat, and each
bot's channels such as Telegram.

The full guide is [docs/ergonaut.md](../docs/ergonaut.md). To build bots,
start at [docs/getting-started.md](../docs/getting-started.md).

## Quick start

```bash
make venv && source .venv/bin/activate   # Ergo editable from .. plus Ergonaut
(cd frontend && npm install && npm run build)
ERGONAUT_BOTS=../examples/hello ergonaut up
ergonaut manage createsuperuser           # in a second terminal
```

Open http://localhost:8000. With no `DATABASE_URL`, `ergonaut up` runs an
embedded PostgreSQL; it also starts `redis-server` and `garage` when
they're installed.

| Command | What it does |
| --- | --- |
| `ergonaut up [ROLES]` | Backing services that have no URL set, then web, worker, beat and bots |
| `ergonaut web` | Migrate, then serve the web app, API, admin and webhooks |
| `ergonaut worker` / `ergonaut beat` | Celery worker and scheduler |
| `ergonaut bots` | Every bot's long-running plugins |
| `ergonaut check` | Load the bots; list tools, plugins, people and missing secrets |
| `ergonaut chat BOT [--user NAME]` | Chat with a bot in the terminal |
| `ergonaut manage ...` | Any `manage.py` command |
| `ergonaut manage wait_idle` | Wait until no bot turn or worker is running; run it before a restart (`ergonaut manage wait_idle && <restart>`) so running turns aren't cut off |
| `ergonaut upgrade` | Upgrade to the newest GitHub release once idle, through `ERGONAUT_UPGRADER` (`systemd`, `command` or your own); see docs/ergonaut.md |

## Layout

- `ergonaut/cli.py`, `ergonaut/up.py`: the `ergonaut` command and the
  all-in-one supervisor.
- `ergonaut/apps/bots/`: loading bot folders and people, reloading and
  repo pulls, Celery tasks for turns, schedules, workers and thread
  messages.
- `ergonaut/api/`: the django-ninja API the web app uses (`/api/docs`).
- `frontend/`: the React + Vite web app. `npm run dev` serves it on :3000
  and proxies `/api` and `/mgmt` to Django on :8000.
- `infra/`: Docker Compose for `make dev`, and start scripts for production
  workloads.
- `Dockerfile`: builds the `release` image (the app alone) from the repo
  root: `docker build -f ergonaut/Dockerfile --target release .`.

## Docker Compose

`make dev` runs Django, PostgreSQL 16 with pgvector, Redis 7, Garage, a
Celery worker and beat, Vite and Caddy. The app is at
http://localhost:2228 (Django on 8822, Vite on 2288).

Garage needs a one-time layout after the first `docker compose up`:

    docker exec <garage-container> /garage status        # note the node id
    docker exec <garage-container> /garage layout assign -z dc1 -c 1G NODE_ID
    docker exec <garage-container> /garage layout apply --version 1
    docker exec <garage-container> /garage key create dev-key
    docker exec <garage-container> /garage bucket create ergonaut-media
    docker exec <garage-container> /garage bucket allow --read --write --owner ergonaut-media --key dev-key

Put the key id and secret in `infra/dev/.env`.

## Tests and formatting

    make test                    # pytest (embedded PostgreSQL)
    make test_backend_coverage   # with coverage
    make format                  # ruff format + ruff check --fix

## Telemetry

Prometheus metrics are at `/metrics/` (`TELEMETRY_METRICS_ENABLED`,
`TELEMETRY_METRICS_PATH`, `TELEMETRY_NAMESPACE`) and, with
`TELEMETRY_EXPORTER_PORT`, on a separate per-pod port for in-cluster scraping:
HTTP requests, Celery tasks, bot turns, model tokens and cost, tool calls,
workers and coding agents, wakes, schedules and async messages. See
"Metrics" in `../docs/ergonaut.md`. Grafana dashboards are in
`docs/dashboards/`; `.github/workflows/sync-grafana-dashboards.yml` installs
them.

## Local single-owner install

```bash
uv tool install 'ergonaut[local]'
ergonaut init
ergonaut up --local
# Another terminal:
ergonaut remote status --ensure-up
ergonaut remote report-work --cwd . --summary "Implemented the upload fix" --tags fix
```

The local runtime uses embedded PostgreSQL and in-process workers. Celery and
Redis are optional: distributed hosts install `ergonaut[distributed]`; `make
venv` and CI request that extra, while Docker retains its frozen requirements.
Initialization creates a private data directory (0700), a starter `dev` bot,
a local owner and API credentials in `~/.config/ergonaut/remote.json` (0600).
It prints only a key hint. Set provider credentials for the starter bot's model
before sending a turn. Add `--orca` at initialization for optional Orca workers.

Use `ergonaut init --dir PATH --remote-config FILE --port 8822` to customize
locations; export the same `DATA_DIR` / `ERGONAUT_REMOTE_CONFIG` for subsequent
commands. Reinitialization preserves the bot and other saved servers;
`--force` replaces the starter and `--no-default` preserves the default server.
`status --ensure-up` starts only loopback servers and writes
`$DATA_DIR/ergonaut-local.log`; authentication failures do not start a server.

The bundled `ergonaut-local` and `ergo-client` agent skills document safe
approval snapshots and `report-work` updates. Reuse the returned session UUID
with `report-work --session UUID` when updating a desktop spoke.

## Building packages

`make frontend_bundle` installs/builds the shared chat UI and Vite frontend.
`uv build` bundles the SPA under `ergonaut/frontend_dist`; it builds missing
assets with npm when building from the checkout. The sdist already contains
the assets, so installing it requires no Node. Editable installs use
`frontend/dist`; packaged installs use the bundle, and `FRONTEND_DIST` overrides
both. Docker continues to build and serve `/app/frontend/dist` independently.
When using `poetry build` directly, run `make frontend_bundle` first.
