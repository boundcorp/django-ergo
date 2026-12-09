# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

    make venv              # create .venv with uv, install deps
    make test              # run pytest
    make format            # ruff format + ruff check --fix
    make dev               # docker compose up (full stack)
    make freeze            # lock deps to requirements.freeze.txt
    pytest tests/path/test_file.py::test_name -v   # run single test

    bin/dc up -d           # docker compose wrapper (sets UID/GID)
    bin/dc exec backend bash
    bin/djmanage migrate
    bin/djmanage createsuperuser

## Architecture

### Adaptive Environment Detection

Settings auto-configure based on which env vars are present. No env vars = zero-dep mode (embedded postgres, filesystem storage, eager celery). All env vars set = full stack.

| Env Var | Set | Not Set |
|---------|-----|---------|
| `DATABASE_URL` | PostgreSQL via URL | Embedded pgserver (`~/.ergonaut/pgdata`) |
| `S3_ENDPOINT_URL` | S3Boto3Storage (Garage/AWS) | Django FileSystemStorage |
| `CELERY_BROKER_URL` | Redis async broker | Synchronous eager mode |

Settings load: `settings/project.py` → `settings/__init__.py` → optional `settings/local.py` (git-ignored, for dev overrides).

Test settings: loaded via `--ds=ergonaut.settings.test_settings` (configured in pyproject.toml). Uses pgserver, fast password hasher, in-memory email.

### API Layer

django-ninja mounted at `/api/`. Add new routers in `api/` directory and register them in `api/__init__.py` via `api.add_router("/prefix/", router)`.

JWT auth: `from ninja_jwt.authentication import JWTAuth`, use `auth=JWTAuth()` on endpoints. Interactive docs at `/api/docs`.

### Models

User model: `apps/users/models.py` extends AbstractUser with a string PK (`MediumIDMixin`), timestamps, a timezone and a Telegram id. `ApiKey` holds hashed API keys.

`utils/models.py` has the two mixins in use: `TimestampMixin` (created_at, updated_at with ordering) and `MediumIDMixin` (string primary key). Migrations import `_generate_medium_id` from it, so keep that name.

### Tasks

Use `@shared_task` from celery. Tasks are autodiscovered from `tasks.py` in any installed app. In zero-dep mode, tasks execute synchronously in-process.

### Telemetry

Prometheus metrics are exposed at `/metrics/` and, with `TELEMETRY_EXPORTER_PORT`, on a per-pod port (`observability/exporter.py`, multi-process via `PROMETHEUS_MULTIPROC_DIR`). `observability/` instruments HTTP, Celery, and (in `ergo.py`, from `django_ergo.signals` and `post_save`) turns, tokens, tools, workers and async work; `collector.py` serves cached DB gauges from the web role. Keep labels low-cardinality: never chat/thread/user/worker IDs.

Managed Grafana dashboard JSON lives in `docs/dashboards/`, and GitHub Actions syncs it with `scripts/sync_grafana_dashboards.py`. Keep dashboards `editable=false`, tagged `json-managed`, and on a `30s` refresh interval.

### Admin

Use `@register(Model)` decorator from `utils/admin.py` — it auto-configures `raw_id_fields` for all relation fields.

### Infrastructure

Docker Compose services: Django backend, PostgreSQL 16, Redis 7, Garage (S3), Celery worker, Celery beat, Vite frontend, Caddy ingress.

Env files loaded via `.envrc`: `infra/common/.env` → `infra/dev/.env` → `.env.local` (git-ignored).

Production: separate workloads from the same image:
- `main` via `infra/prod/start-uvicorn.sh`
- `celery` via `infra/prod/start-celery-worker.sh` (queues `turns`, `celery` and `bot_tasks`; turns route to `ERGONAUT_TURN_QUEUE`, see `../docs/ergonaut.md#production`)
- `beat` via `infra/prod/start-celery-beat.sh` (one replica)
- `bots` via `ergonaut bots` (one replica)

User-facing docs for running Ergonaut are in `../docs/ergonaut.md`; update them with behavior changes.

If a project defines `CELERY_BEAT_SCHEDULE`, `beat` must be deployed or those tasks will never run. See `infra/prod/README.md`.

## Test Patterns

Fixtures in `conftest.py`:
- `test_user` → returns `(user, client)` with user logged in
- `project_fixture_common` → `ProjectFixture` dataclass with settings, client, user
- `strong_pass` → "B0undC0rp!!"

User factory: `from ergonaut.apps.users.factories import UserFactory`

The Studio closure tests (`api/tests/test_studio_no_work_*.py`) load the real
Storytime bot and need `ERGO_BOTS_CHECKOUT` to point at an ergo-bots checkout.
Without one they skip locally and fail when `CI` is set. Run them with
`ERGO_TEST_ISOLATED=1`. This repository's CI does not run them (it is public,
the bot is private, and it gets no credential for it): only the private
ergo-bots `studio-fence.yml` does, and a release needs its green run at the
exact commits.
