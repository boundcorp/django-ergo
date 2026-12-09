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

## CI: what counts as evidence

The closure, race, refusal and restore suites need the real Storytime bot from the private
`ergo-bots` repository. **They run in one place: the `Studio fence` workflow in `ergo-bots`.** It
fails, never skips, when a suite is missing, skipped or red.

This repository's CI does not run them. It is public, and no token that can read `ergo-bots` is
put in it (decided 2026-12-09). Its `test` job excludes `test_studio_no_work_*.py` and says so in
the run summary, so **a green pull request or `main` here is no evidence about the closure.**

Nothing automatic stops a merge or an image deploy: neither `main` is protected. The gate is the
release step below, run and read by a person.

## Release order

1. Coordinate a quiet merge window with the runtime owner. Merges of Ergonaut and ergo-bots
   deploy on their own.
2. Bring both pull request branches up to date with their `main`, and let nothing else merge to
   either until the window ends.
3. **Run the private suite at the exact commits** (full 40-character SHA for `django-ergo`):

   ```sh
   gh workflow run studio-fence.yml -R boundcorp/ergo-bots \
     --ref <ergo-bots branch> -f django_ergo_sha=<django-ergo head sha>
   ```

   The run's summary lists the `ergo-bots` and `django-ergo` commits it tested. Release needs a
   **green run whose two SHAs are the ones being merged**. Record its URL. A pull request or
   nightly run does not count unless its summary shows those same two SHAs.
4. Back up (below).
5. Merge `ergo-bots`. The bot pull runs `ergo_bot_migrate`; the new triggers do not change what
   current code may do, because no tombstone exists yet.
6. Run step 3 again with `--ref main` and the same `django-ergo` SHA: it must be green, and its
   `ergo-bots` SHA is the bot revision that deploys.
7. Merge `django-ergo`. The web start script runs `manage.py migrate`. Check that what merged is
   what was tested: `git diff <tested sha> origin/main` must print nothing. If it prints
   anything, run step 3 against the merged commit and close nothing until it is green.
8. Wait until web, worker, beat and bots all run the new revision.
9. Rollout check: the migrations and all ten triggers.

   ```sh
   ergonaut manage showmigrations ergonaut_bots ergo_bot_storytime
   ```

   ```sql
   SELECT tgrelid::regclass, tgname, tgenabled FROM pg_trigger
    WHERE tgname LIKE 'studio\_%\_guard' OR tgname LIKE 'storytime\_%\_fence'
    ORDER BY 1, 2;
   -- Expect 5 studio_*_guard and 5 storytime_*_fence rows, all tgenabled = 'O'.
   ```

10. Only then, and under its own approval, close a job: a dry run, then apply with the digest
    from that dry run (below). Take a new digest if anything changed or time has passed.

The `django-ergo` and `ergo-bots` changes for this fence (#465 and #456) merge before
`ergo-bots` #459, which then renumbers its Storytime migration to `0028` on top of `0027` here.

Merging the other way round is also safe for data: the closure refuses (`queue_fence_unavailable`
or `guard_missing`) until both sides are in place.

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
- Restoring a backup taken before a closure **loses the fence**. Follow the next section.

## Restoring a backup without losing the fence

A closure is only as durable as the newest backup that holds it.

**After every closure, and after every successor submission:**

1. Take a new whole-database backup, as above. This is the one to restore from.
2. Also export the fences, and keep the file with the backups:

   ```sh
   psql -X -At "$LIVE_URL" -f docs/studio-no-work-fence-export.sql > studio-fence-replay.sql
   ```

**When restoring**, restore the whole database, never single tables, and prefer the newest backup
that holds every closure. If the one you must use is older than a closure:

1. Restore it to an isolated database. No web, worker, beat or bots may point at it, and it gets
   no provider credentials and no traffic.
2. If it predates the fence migrations, apply them there (`ergonaut manage migrate` and
   `ergonaut manage ergo_bot_migrate`).
3. Replay the newest export:

   ```sh
   psql -X -v ON_ERROR_STOP=1 "$ISOLATED_RESTORE_URL" -f studio-fence-replay.sql
   ```

4. It must end by printing `studio_fence_verified` with the closure and tombstone counts you
   expect. Then run `studio_close_no_work --job <id>` for each closed job: it answers
   `already_closed` with the recorded digest. Running it writes nothing.
5. Reconnect only after both checks pass.

If the replay stops with an error, **leave the restore isolated** and do not edit rows to get past
it. The tombstones are committed first, so they stay in place unless the error was in them (the
restored database holds queue work under a closed id, which needs a person to explain). A
`not in a closable state` error means the backup predates the job itself.

Anything recorded after the backup is gone, including a successor job and whatever it queued or
generated. A restored closed job then looks as if it never had a successor. Keep
`STORYTIME_RENDER_BRIDGE_ENABLED` off and queue drains stopped, and submit no successor, until
that work has been accounted for by hand.

The replay is tested with the closure suites against a simulated loss of the closure and
tombstone rows. A whole-database restore of production has not been rehearsed.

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

## Follow-up (not a release stop)

An earlier, since-replaced commit of this change (`39656783`) is still reachable by SHA in this
public repository. It contains a non-credential fingerprint prefix and a project slug that belong
in the private bot configuration. They are not credentials and grant no access. Removing them
from public history is left for a separately approved cleanup.
