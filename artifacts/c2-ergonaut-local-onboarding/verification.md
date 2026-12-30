# EOY C2 Phase 2: local onboarding and desktop spokes

Branch: `leewardbound/c2-ergonaut-local-onboarding`.
Base: merged Phase 1, `779a8ccaf3d99d34301984fdb7f92a3f39e87052`.

## Implementation

- `ergonaut init` runs before `up.attach`, creates a private local data directory,
  creates a valid starter `dev` orchestrator, migrates embedded PostgreSQL,
  creates or reuses the owner and API key, and atomically writes private client
  credentials while preserving other saved servers. Optional Orca configuration
  explicitly uses `approve_changes: true` and `files_host: ""`.
- `[local]` needs neither Celery nor Redis; `[distributed]` retains them. The
  adapter uses real Celery task wrappers unchanged whenever Celery is installed.
  The fallback supports bound tasks, retry context, dispatch and scheduler lookup,
  including built-in minute and daily schedules. `make venv` and CI explicitly
  install the distributed extra. Docker continues using its unchanged frozen
  dependency set and separate frontend build; only backend support files were
  added to its source-copy instruction.
- PEP 517 builds include 51 compiled SPA files in both the universal wheel and
  sdist. Source builds compile missing assets with npm; rebuilding a wheel from
  the sdist needs no Node. Resolution checks `FRONTEND_DIST`, editable
  `frontend/dist`, then packaged `ergonaut/frontend_dist`.
- Safe approval display and snapshot parsing prefer `approval_call_id`, falling
  back to call `id`. Printed commands include shell-quoted exact evidence;
  approval POSTs retain `shown_call_id` and `shown_approvals` from the reviewed
  snapshot. Delegated requests also display exact evidence and a command.
- Both CLI entrypoints expose `status` and `report-work`. Status authenticates,
  only starts loopback servers, logs privately and bounds health polling.
  Report-work detects git metadata and removes remote credentials before sending.
- The authenticated spoke API validates repository identity, enforces both bot
  access and same-owner spoke-session updates, normalizes thread tags, and upserts
  the external Worker project state. Remote keys match native agent scanner
  canonicalization and SHA-256 truncation. Local keys follow the requested
  normalized-path schema. `sync_projects` is best effort, including async tools.
  Worker recovery excludes externally driven `spoke:` records.
- `ergonaut-local` is discoverable/installable alongside the companion
  `ergo-client` skill. No models or migrations were added or changed.

## Verification

Full isolated Ergonaut suite on the finished tree: **1199 passed, 107 skipped**,
1102 warnings, 256.41 seconds. Command, from `ergonaut/`:
`env -u DATABASE_URL ERGO_TEST_ISOLATED=1 .venv/bin/python -m pytest -q -n 4`.
The earlier serial full-suite run also passed (1190 passed, 107 skipped); the
final run includes the additional regression tests added during review.

- Targeted Ergonaut regression suite: **87 passed**, 19 warnings, 39.37 seconds.
  Command, from `ergonaut/`:
  `env -u DATABASE_URL ERGO_TEST_ISOLATED=1 .venv/bin/python -m pytest ergonaut/apps/bots/tests/test_onboarding.py ergonaut/apps/bots/tests/test_remote_local.py ergonaut/apps/bots/tests/test_spoke.py ergonaut/apps/bots/tests/test_optional_celery.py ergonaut/apps/bots/tests/test_packaging.py ergonaut/apps/bots/tests/test_local_runner.py ergonaut/apps/bots/tests/test_client_cli.py -q`.
- Root skill discovery/loader/installer suite: **6 passed**, 1 warning, 0.59 seconds.
  `env -u DATABASE_URL ERGO_TEST_ISOLATED=1 ergonaut/.venv/bin/python -m pytest tests/test_agent_skills.py -q`.
- Ruff lint and format checks: **20 touched Python files**, all passing.
  `git diff --check` passes.
- Ergonaut and root Django example application migration checks both report
  **No changes detected**, using worktree-local temporary embedded PostgreSQL
  data directories and `env -u DATABASE_URL`.
- `make frontend_bundle`: passed (shared chat UI, TypeScript, Vite, bundle copy).
  `uv build --directory ergonaut`: passed, including wheel rebuild from the sdist.
  Both distributions contain **51 SPA files**; the wheel is `py3-none-any`.
  Metadata confines Celery/Redis to the distributed extra and includes both
  `ergonaut` and `ergonaut-remote` console entrypoints.
- A separate `[local]` environment with **neither Celery nor Redis installed**
  successfully initialized a fresh embedded PostgreSQL cluster, reran init without
  issuing another key, loaded the starter with `ergonaut check`, authenticated the
  initialized key against `/api/auth/me`, retried a bound local task and resolved
  scheduler tasks. An installed-wheel smoke test ran `ergonaut up --local`, served
  the bundled SPA, accepted authenticated `report-work`, and passed
  `status --ensure-up`; the process group was terminated after verification.

## Limits and production compatibility

Docker image build capability was not supplied in the task environment. An image
build was not run. The Docker frozen dependency file is unchanged, distributed
Celery wrappers remain the real Celery implementation when installed, existing
local/Celery regression tests pass, and the new PEP 517 backend works for editable
and packaged installs. Existing frontend lockfile audit/chunk-size warnings were
left unchanged. Full-suite skips reflect existing conditional tests for unavailable
external/private/Docker services; they are not evidence that those integrations
ran. Existing test warnings include PostgreSQL teardown connections, default test
secret/static paths, Celery deprecations, and pytest async fixture warnings.

## Changed files

- `.github/workflows/ergonaut.yml`
- `artifacts/c2-ergonaut-local-onboarding/verification.md`
- `ergonaut/.gitignore`
- `ergonaut/Dockerfile`
- `ergonaut/Makefile`
- `ergonaut/README.md`
- `ergonaut/build_backend.py`
- `ergonaut/build_frontend.py`
- `ergonaut/ergonaut/__init__.py`
- `ergonaut/ergonaut/api/bots.py`
- `ergonaut/ergonaut/api/spoke.py`
- `ergonaut/ergonaut/apps/bots/loading.py`
- `ergonaut/ergonaut/apps/bots/local_runner.py`
- `ergonaut/ergonaut/apps/bots/tasks.py`
- `ergonaut/ergonaut/apps/bots/tests/test_onboarding.py`
- `ergonaut/ergonaut/apps/bots/tests/test_optional_celery.py`
- `ergonaut/ergonaut/apps/bots/tests/test_packaging.py`
- `ergonaut/ergonaut/apps/bots/tests/test_remote_local.py`
- `ergonaut/ergonaut/apps/bots/tests/test_spoke.py`
- `ergonaut/ergonaut/apps/relogin/tasks.py`
- `ergonaut/ergonaut/cli.py`
- `ergonaut/ergonaut/init.py`
- `ergonaut/ergonaut/settings/project.py`
- `ergonaut/ergonaut/task_adapter.py`
- `ergonaut/pyproject.toml`
- `src/django_ergo/bots/skill_library/ergo-client/SKILL.md`
- `src/django_ergo/bots/skill_library/ergo-client/scripts/ergonaut_remote.py`
- `src/django_ergo/bots/skill_library/ergonaut-local/SKILL.md`
- `tests/test_agent_skills.py`
