# Studio no-work closure: rollout, operation and rollback

How to release and use the terminal closure of one stalled Studio image job. Nothing here
authorizes a merge, deploy, backup, restart, closure, successor or generation; each needs its own
approval.

## What ships

| Repository | Change |
|---|---|
| `ergo-bots` | Storytime migration `0027_closed_queue_intent`: the `ClosedQueueIntent` table and triggers on the image, video and speech job tables and on image approvals. |
| `django-ergo` | Ergonaut migration `ergonaut_bots.0016_studio_no_work_fence` (closure record, `successor_of`, triggers), the `studio_close_no_work` command, successor admission on `/submit`, and `SERVICE_TURN_TOOLS`. |

Both migrations are additive and PostgreSQL only.

**The service-turn tool fix.** A service turn is told to load no skills, but the queue tools live
in the lazy `image_queue` skill, so the model was never offered `ryan_image_queue_enqueue`.
`DJANGO_ERGO["SERVICE_TURN_TOOLS"]` now offers a service turn exactly the tools its sealed plan
names, in its own dedicated session only. It widens no permission: the skill must already be
allowed for the actor, and every call still passes the plan guard and the role policy reviewer.

## CI

The closure, race and refusal suites need the real Storytime bot from the private `ergo-bots`
repository. They run in two places, and both fail rather than skip when they cannot run:

| Where | Tests which code | Needs |
|---|---|---|
| `ergo-bots` `studio-fence.yml`: its pull requests and main, nightly, and by hand | that `ergo-bots` revision against `django-ergo` main (or a named ref) | nothing: `django-ergo` is public |
| `django-ergo` `studio-fence.yml`: pull requests touching the closure, main and nightly | that `django-ergo` revision against `ergo-bots` main | secret `ERGO_BOTS_READ_TOKEN` |

`ERGO_BOTS_READ_TOKEN` must be able to read `boundcorp/ergo-bots` contents and nothing else.
Until it is added the `django-ergo` job is red, and the only CI evidence for a `django-ergo`
change is a manual `ergo-bots` run: `gh workflow run studio-fence.yml -R boundcorp/ergo-bots
-f django_ergo_ref=<commit>`. Neither job gates the image deploy.

## Release order

1. Coordinate a quiet merge window with the runtime owner. Merges of Ergonaut and ergo-bots
   deploy on their own.
2. Back up first (below).
3. Merge `ergo-bots`. The bot pull runs `ergo_bot_migrate`; the new triggers do not change what
   current code may do, because no tombstone exists yet.
4. Merge `django-ergo`. The web start script runs `manage.py migrate`.
5. Wait until web, worker, beat and bots all run the new revision.
6. Verify the migrations and all ten triggers:

   ```sh
   ergonaut manage showmigrations ergonaut_bots ergo_bot_storytime
   ```

   ```sql
   SELECT tgrelid::regclass, tgname, tgenabled FROM pg_trigger
    WHERE tgname LIKE 'studio\_%\_guard' OR tgname LIKE 'storytime\_%\_fence'
    ORDER BY 1, 2;
   -- Expect 5 studio_*_guard and 5 storytime_*_fence rows, all tgenabled = 'O'.
   ```

The other merge order is also safe: the closure refuses (`queue_fence_unavailable` or
`guard_missing`) until both sides are in place.

## Backup, before either merge

Find the PostgreSQL server and database that the running Ergonaut actually uses; do not assume
it. Use the cluster's supported backup procedure, or at least a custom-format dump:

```sh
pg_dump --format=custom --file=ergonaut-pre-studio-fence.dump "$DATABASE_URL"
createdb -h <isolated server> ergonaut_restore_check
pg_restore --no-owner -h <isolated server> -d ergonaut_restore_check ergonaut-pre-studio-fence.dump
```

Record the backup id, time, size, where it is kept and how long. It counts only once restored to
an isolated server and checked (the `ergonaut_bots_studiobridge*` and `ergo_bot_storytime_*`
tables are present with matching row counts). The dump holds private data: keep it off the
repositories and never start Ergonaut against it with live credentials.

## Closing one job

Only an image job, status `uncertain`, whose intake is terminal and which has no recorded queue
work. Run where the bot folders are loaded (`ERGONAUT_BOTS` set).

```sh
# 1. Dry run (the default). Writes nothing.
ergonaut manage studio_close_no_work --job <job id>

# 2. Read the evidence. Then apply with the digest it printed.
ergonaut manage studio_close_no_work --job <job id> --apply \
  --expect-digest <evidence_sha256> \
  --authorization "<reference of the approval>" --operator "<who>"
```

The label is `no_queue_work_recorded_and_blocked`. It means the receiver's records are intact and
show no open, unfinished or delegated work and no queue row or approval in any scope, and that
the database now refuses to create one. It does **not** mean no provider ever saw the work.

If the response is lost, run the same apply again: with the same digest and authorization it
answers `already_closed` and writes nothing. There is no force option and no reopen.

### Refusals

A refusal writes nothing. Do not edit rows to get past one.

| Code | Meaning |
|---|---|
| `closure_busy` | A writer holds a row or intent id. Retry later. |
| `stale_digest` | The evidence changed since the dry run. Run and review a new one. |
| `work_in_flight`, `approval_pending` | A request or call is admitted, running or waiting for approval, or a call has no recognised terminal status (`completed`, `failed`, `turn_limited`, `stopped`). |
| `work_recorded` | A queue row, approval, enabled drain, artifact or provider reference exists. |
| `work_tool_called`, `tool_unfinished`, `delegated_work` | The turn did, started or handed off something. |
| `binding_mismatch`, `intent_shared`, `fingerprint_mismatch`, `plan_mismatch` | The identity records disagree. |
| `call_integrity`, `call_log_incomplete`, `intake_*`, `plan_rejected` | The sealed evidence is missing or does not verify. |
| `kind_unsupported`, `job_not_stalled`, `fixture_job` | Not a job this closes. |
| `guard_missing`, `queue_fence_unavailable`, `isolation_unsupported`, `bot_unavailable`, `evidence_unreadable` | The environment cannot support a closure. |

## After a closure

The job reads `closed_no_work`, `reconciliation_required: false`, with a `closure` block
(`closure_id`, `label`, `evidence_sha256`, `closed_at`). Its intents read `closed_no_work` and
`closed_out`. Re-posting the original key and body returns that closed job and runs nothing. Any
other key with a closed intent id answers `409 intent_closed`.

### Successor

One linked retry per closed job, as an ordinary `/submit` with a **new** `Idempotency-Key`, a
**new** intent id and `"successor_of": "<closed job id>"`. It must keep the account, mapped
user, project, episode, script revision and hash and the kind, repeat each intent once, and use
`max_attempts: 1`. Nothing carries over: authorization and auto-drain are only what the new
request asks and the policy allows. A seed left out is derived anew for the new intent id; pass
the old one to keep it.

If the response is lost, post the same key and body again, or read
`/jobs/by-idempotency/{key}`. Never try another key. Refusals: `predecessor_not_found`,
`predecessor_not_closed`, `successor_mismatch`, `successor_reuses_intent`,
`successor_not_single_attempt`, `successor_exists`.

Closing a job approves no successor, and neither raises any image, video or speech cap.

## Rollback

Roll back **code only**. Keep both migrations, the tables, the records and every trigger.

- Before any closure or successor exists, either migration can be reversed, though there is no
  reason to.
- Once one closure exists, reversing either migration is refused. Do not work around it.
- Code from before this change cannot reopen a closed job, change its records, or queue its
  intent ids: the database refuses. Such code may answer an error for a closed job's status
  reads or submits, which is the intended failure.
- Rolling back `django-ergo` also removes the tool fix, so service turns stall again. Hold new
  submits.
- Restoring a backup taken before a closure **loses the fence**. Keep such a restore isolated
  until the closure records and tombstones are re-established and checked. Export
  `ergonaut_bots_studiobridgeclosure` and `ergo_bot_storytime_closedqueueintent` after applying
  a closure.

## What the guards do not cover

- A database owner or superuser can disable or drop triggers or truncate tables. The guards
  hold against application code, old or new, not against database administration.
- The queue fence is by intent id. The same shot under a different id (a successor, or an owner
  enqueueing by hand) is allowed.
- Only the image, video and speech queues and image approvals are fenced. Work outside them
  (shell, direct provider calls, other tools' own stores) is neither detected nor blocked.
- Closure writers use read committed isolation; the queue, intent and artifact triggers reject other
  levels.
- The artifact trigger locks the parent job row, so an artifact write and a closure of that job
  never overlap: the closure answers `closure_busy`, or the write waits and is refused.
- Video and speech bridge jobs cannot be closed with this.
