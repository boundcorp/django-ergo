---
name: ergonaut-local
description: Set up a local single-owner Ergonaut orchestrator and connect desktop development work to its software factory. Use for local onboarding, health checks, safe tool approvals and Antigravity report-work.
install: [claude, codex]
---
# Local Ergonaut

With Ergonaut installed (`uv tool install 'ergonaut[local]'`), setup takes about
60 seconds after package downloads:

```bash
ergonaut init
ergonaut up --local
```

Open http://127.0.0.1:8822. Initialization creates the private `~/.ergonaut/`
folder, embedded PostgreSQL database, `local` owner and starter `dev` bot.
Configure the bot's model/provider credentials before asking it to run a turn.
Optional Orca workers: use `ergonaut init --orca` on first setup; its
`approve_changes: true` and `files_host: ""` keep work on this host with approval.
The ordinary single-orchestrator bot does not require Orca or Redis/Celery.

`--dir` / `DATA_DIR` changes the data location. Export the same `DATA_DIR` when
starting the server. `--remote-config` / `ERGONAUT_REMOTE_CONFIG` changes the
client credentials file. It is mode 0600; never print its API key or commit it.
Existing bots and other saved servers survive initialization; `--force` replaces
only the starter bot. `--no-default` preserves the saved default server.

```bash
ergonaut remote --server local status
ergonaut remote --server local status --ensure-up --wait-timeout 60 --json
```

`status --ensure-up` starts `ergonaut up --local` detached only for loopback
URLs, and waits for authentication to succeed. Its log is
`$DATA_DIR/ergonaut-local.log` (default `~/.ergonaut/ergonaut-local.log`).
It refuses non-loopback auto-start and never replaces an authentication error
with a new server. Match `init --port` with `up --local --port` for custom ports.

## Approval

Use the companion `ergo-client` skill or `ergonaut remote show SESSION` to
inspect the pending tools. Preserve the exact **Approval call ID**
(`approval_call_id`, falling back to `id`) and complete **Approval batch**.

```bash
ergonaut remote show SESSION --json > reviewed.json
ergonaut remote approve SESSION --from-show reviewed.json
# Or use the exact --shown-call-id and --shown-approvals command printed by show.
```

The API receives `shown_call_id` and `shown_approvals` at
`POST /api/sessions/SESSION/approvals`. Approval evidence must come from the snapshot
the person actually reviewed. Never fetch a fresh batch silently to approve it.
Use `--deny` with the same evidence to reject it.

## Report desktop work

Report work from Antigravity or another editor without starting an Ergo turn:

```bash
ergonaut remote report-work --cwd . --summary "Implemented upload retry" --tags feature,uploads
ergonaut remote report-work --session UUID --summary "Tests pass; PR ready" --status completed --pr-url https://github.com/org/repo/pull/42
```

The client detects origin, repository root, current branch and origin/HEAD;
`--repo`, `--branch` and `--default-branch` override them. Credentials in git
remotes are stripped. `--bot` selects a bot (default devbox when accessible,
otherwise the first accessible bot); `--title`, `--source` and `--json` customize
reporting. Reuse the returned session UUID with `--session` to update that spoke.

The authenticated `/api/bots/spoke/report-work` endpoint records summary/status,
thread tags and a Worker project identity. When the target bot exposes
`sync_projects`, it also attempts DevProject discovery and factory enrollment.
`dev_project_synced` reports whether that hook succeeded; a failed hook leaves
the report intact for later discovery. A local path without a remote has a
local identity; using origin produces the shared remote identity.
