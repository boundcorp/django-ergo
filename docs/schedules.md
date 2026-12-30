# Schedules

A schedule makes a bot do something on its own: send a weekly plan, pull
data every morning, post a report into a fresh thread. Schedules live in
the bot's `bot.yaml`.

```yaml
schedules:
  - name: weekly-meal-plan
    cron: "0 17 * * sun"
    message: Propose next week's dinners with the meal-planning skill.
```

At 5pm every Sunday, in each person's timezone, the bot gets that message in
their main chat as an automated event from `Schedule: weekly-meal-plan`.
The model sees an `[Event from Schedule: weekly-meal-plan: automated
notification, not a message from the user. …]` header, not a new message or
approval from the chat's owner. It still starts a turn and the Telegram
plugin passes the reply on for a main chat, so the person sees it on their phone.

## Cron

Five fields: minute, hour, day of month, month, day of week. Each takes
`*`, numbers, `a-b` ranges, `*/n` and `a-b/n` steps, comma lists, and names
(`mon`, `jan`). Day of week 0 and 7 are Sunday. When both day fields are
set, either may match, as in cron.

| Cron              | Runs                                    |
| ----------------- | --------------------------------------- |
| `0 8 * * *`       | 8:00 every day                          |
| `0 8 * * mon-fri` | 8:00 on weekdays                        |
| `*/15 9-17 * * *` | every 15 minutes during the working day |
| `0 0,12 * * *`    | midnight and noon                       |
| `0 9 1 * *`       | 9:00 on the first of the month          |

Times are read in the person's `timezone`, else the bot's `timezone`, else
Django's `TIME_ZONE`.

Set `timezone: UTC` (or another IANA timezone) on a schedule to use a fixed
timezone instead of each person's timezone.

## Who it runs for

```yaml
users: [lee] # default: permissions.users, else everyone with a chat
enabled: true # false pauses it
```

A schedule runs once per person. A schedule with only `run` steps (below)
and no `users` runs once in total, as the first admin.

## Where the message goes

```yaml
to: main # default
to: reports # a named chat
to: { thread: "Weekly report {n}" } # a new thread under main
to: { thread: "Stats {date:%b %d}", in: reports } # a new thread under a named chat
```

Thread names are templates: `{n}` is the run number, `{date:%b %d}` the run
date with strftime codes. A new thread per run keeps each report
separate and the main chat quiet.

## Actions

For more than one message, list `actions`. They run in order, and a failing
step stops the rest:

```yaml
schedules:
  - name: daily-ads
    cron: "0 7 * * *"
    actions:
      - run: tools/meta_ads.py:pull_yesterday # a function in the bot folder
        args: { account: main }
      - prompt: "New ad numbers: {result}. Flag anything unusual."
        to: { thread: "Ads {date:%b %d}" }
```

- `run: <file.py>:<function>` calls a function from a Python file in the
  bot folder, with `args` as keyword arguments. It may take a `ToolContext`
  first (`ctx.table(...)`, `ctx.secret(...)`). Each run is recorded as a
  `BotJob` with its status, result and any traceback, listed on the bot's
  page.
- `stop_if_empty: true` on a `run` step ends the run there, as a success,
  when the function returns nothing (`None`, `""`, `[]` or `{}`). An alert
  check returns its findings, and the prompt after it only goes out when
  there are some.
- `prompt:` sends a message to `to` (default `main`). `{result}` is the
  value the last `run` step returned.
- `message:` with `to:` at the top level is shorthand for one `prompt`.

`run` steps are how a bot keeps its tables fresh without spending model
calls: pull the data in code, then prompt only when there's something to
say, or never and let a pinned page show it.

```python
# tools/meta_ads.py
def pull_yesterday(ctx, account: str) -> dict:
    rows = fetch_insights(ctx.secret("META_TOKEN"), account)
    for row in rows:
        ctx.table("AdStat").objects.update_or_create(date=row.date, campaign=row.campaign,
                                                     defaults={"spend": row.spend})
    return {"rows": len(rows), "spend": sum(r.spend for r in rows)}
```

## Workflows

Use `workflow` instead of `actions` for deterministic checks, named results,
and conditional prompts. Existing `message` and `actions` schedules still
work unchanged.

```yaml
schedules:
  - name: weekly-model-discovery
    cron: "0 9 * * sun"
    timezone: UTC
    users: [lee]
    workflow:
      - python: ergo.models.check_available
        save_as: models
      - if: models.notify
      - prompt: |
          Review this model catalog diff: {models}
          Propose catalog/config updates as a PR. Do not enable models or
          change routing automatically; unknown pricing needs verification.
        to: { thread: "New models available {date:%Y-%m-%d}" }
```

Steps run in order:

- `python: ergo.models.check_available` selects the registered built-in check.
  `python: ergo.tables.query` and `python: ergo.tables.aggregate` run bounded,
  bot-scoped queries over the bot's own tables.
  `python: tools/checks.py:check` calls a trusted bot-folder function via the
  same loader as bot tools, not an arbitrary installed Python import.
  It receives a unified `BotContext` first (supporting both mapping access
  `ctx["bot"]`, `ctx["user"]`, `ctx["run"]`, `ctx["result"]`, `ctx["foo"] = bar`
  and attribute access `ctx.bot`, `ctx.user`, `ctx.run`, `ctx.result`,
  `ctx.table(...)`, `ctx.vars`, `ctx.steps`, `ctx.params`), followed by optional
  `args` keyword arguments. The context exposes `bot`, `user`, `run`, `result`
  (the previous Python result), and results named by earlier `save_as` steps.
  JSON-safe variables written to `ctx["name"] = value` also flow to later
  steps. Return JSON data, not credentials or provider response objects.
- `save_as: models` names a Python result for later steps. `{models}` in a
  prompt inserts its JSON representation; `{result}` uses the previous result.
- `if: models.notify` continues only when the expression is truthy. A false
  condition ends the run successfully without creating a chat/thread, sending
  a message, or running an LLM turn. Conditions support JSON values, names,
  dictionary field/index lookups, `and`, `or`, `not`, and comparisons; they
  cannot call functions or execute arbitrary Python.
- `prompt` uses the existing targets: main chat, named chat, or a new thread
  with a date/title template. By default it queues an LLM turn. `llm: false`
  writes the message without invoking a model.

Bot repositories are trusted executable configuration. Python steps have the
same process permissions as bot tools; the condition evaluator is not a
sandbox for untrusted bot Python. Keep secrets in-process, never in returned
results, prompt templates, or step arguments.

### Built-in table queries (`ergo.tables.query` & `ergo.tables.aggregate`)

Both steps resolve `table` strictly from `ctx["bot"].table(table)` (never
across bots or arbitrary Django models), enforce `generic_reads`
(`check_generic_reads`), validate argument shapes at config load and runtime,
enforce all `table_query` bounds (`limit`, `offset`, predicate depth, term
budget), and support [relative date/time filter tokens](tables.md#relative-datetime-filter-tokens).

- **`python: ergo.tables.query`**
  - Arguments: `table` (required), `filters`, `exclude`, `predicate`,
    `order_by`, `fields`, `limit` (default `20`, max `200`), `offset` (default
    `0`, max `100,000`), `count_only` (default `false`).
  - Returns: `{"count": N, "rows": [...], "has_more": bool, "next_offset": int | null}`
    (when `count_only: true`, returns `{"count": N, "rows": [], "has_more": false, "next_offset": null}`).
- **`python: ergo.tables.aggregate`**
  - Arguments: `table` (required), `metrics` (required), `group_by`,
    `filters`, `exclude`, `predicate`, `order_by` (requires `group_by`; accepts
    metric aliases or grouped fields with optional `-`), `limit` (default `100`,
    max `200`).
  - Returns: `{<alias>: value, ...}` when ungrouped, or `{"groups": [{...}, ...]}`
    when `group_by` is set.

```yaml
schedules:
  - name: stale-projects
    cron: "0 9 * * mon"
    timezone: UTC
    users: [lee]
    workflow:
      - python: ergo.tables.query
        args:
          table: Project
          filters:
            status: open
            updated_at__lt: "-14d"
          order_by: [updated_at]
          fields: [name, status, updated_at]
          limit: 20
        save_as: projects
      - if: projects.count
      - prompt: |
          These open projects have not been updated in 14 days:
          {projects}
        to: { thread: "Stale projects {date:%Y-%m-%d}" }
```

### Model availability

`ergo.models.check_available` reads catalogs only; it never performs inference,
enables a model, or modifies providers, routing, or a bot's model table.
It persists the last successful catalog snapshot in the database and returns
`new`, `removed`, `changed`, `flagged`, `notify`, provider `coverage`,
`baseline_seeded`, `model_count`, and a concise `summary`.
Repeated checks of an unchanged catalog produce empty diffs and
`notify: false`. A provider fetch failure fails the step rather than treating
the provider's entire catalog as removed.

The first successful check for a bot folder/name, user, and schedule seeds
the entire discovered catalog without listing every existing model as new.
It returns `baseline_seeded: true`, `model_count: N`, and
`summary: "Baseline seeded, N models"`, with empty `new`, `removed`, `changed`,
and `flagged` lists. `notify: true` allows the workflow to announce this summary
once. Later checks return `baseline_seeded: false`; only actual differences
produce model records or notifications. Even an empty catalog is seeded only
once. Existing persisted baselines are never reseeded by this behavior.

This baseline is independent of a bot's own model table or another schedule's
refresh history. Its database
scope includes the definition's root directory, bot name, user primary key,
and schedule name, not the run ID, timestamp, or process-local object identity.
Reconstructed tasks and pod restarts reuse it when those values stay the same.
Moving the bot folder or renaming the schedule creates a different scope;
keep those identities stable to retain the existing baseline.

The complete report is validated against workflow JSON limits before the
snapshot commits (10,000 values, depth 32, 1 MB encoded JSON). Flags contain a
`selector`, `reason`, and `severity`, referring to the full model record in
the diff instead of copying its metadata for every warning. If a report
exceeds a limit, the check fails visibly and retains its prior snapshot;
the discovery diff is not consumed.

Each discovered model carries policy and metadata flags, including
`allowed_for_coding`, `routable`, `priced`, and `private`. Coding candidates
require an allowed provider (`anthropic`, `openai`, `openai-codex`, or
`xai-oauth`) and explicit `kind: chat` capability metadata. Explicitly unsupported
tools, unknown/non-chat kinds (including TTS, STT, embedding, image, realtime,
and moderation), and missing kind metadata fail closed. Clear task tokens in
the model ID (`tts`, `stt`, `transcribe`, `transcription`, `embedding(s)`,
`realtime`, `moderation`, `image`, `video`, `audio`, delimited by `-`, `.`, `_`,
or `/`) also exclude coding, even if an upstream cache mislabels the model as
chat. Text input, generation limits, or tool support alone do not prove a chat
endpoint. Provider and capability exclusions are flagged separately.
`routable` additionally requires
known pricing and no private/quarantine restriction; it is a review flag, not
permission to execute. Other providers, including Google and Fireworks, remain
excluded from coding; private pool models are never shared/general-routing
candidates. Unknown pricing stays unknown. Removal of a model used by
configured routing is flagged for review.

List endpoints often omit prices. Catalog metadata and its provenance are
reported when available; check the provider's official pricing before
recommending a configuration change. Discovery is a review trigger, not an
automatic routing decision.

The core does not consume a deployment's `ModelsAvailable` table when launching
workers. `orca_start_worker` delegates to `agents.start`; explicit model
selectors and configured agent tiers use provider/private-pool policy, and tiers
require a CLI subscription. They do not consult discovery's `routable` flag or
the table's enabled/pricing fields. Enforce deployment-specific selection in
that deployment's tools and reviewed provider/tier configuration; do not treat
this report or its baseline as an execution allowlist.

Sources are discovered from the bot registry and the host's configured omp
providers. The omp model cache is opened read-only; saved OAuth credential
payloads are never read or refreshed. Cache membership is not proof that a
subscription will accept a model, and cache prices may be stale.

| Provider        | Non-inference source                                                                                                                          | Pricing                                                                                                                       |
| --------------- | --------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| Anthropic       | CLI subscription: local omp cache. API: paginated [`GET /v1/models`](https://platform.claude.com/docs/en/api/models/list) with configured key | Cache metadata, with [official pricing](https://platform.claude.com/docs/en/about-claude/pricing) linked for review           |
| OpenAI          | API `GET /v1/models`; local cache enriches matching IDs                                                                                       | Cache metadata; [official pricing](https://openai.com/api/pricing/) is not included in the list response                      |
| OpenAI Codex    | Local omp subscription catalog; no inference or saved OAuth token use                                                                         | Catalog prices, not a claim about subscription billing                                                                        |
| xAI / xAI OAuth | API [`GET /v1/models`](https://docs.x.ai/developers/rest-api-reference/inference/models) / local OAuth catalog                                | API token prices normalized to USD/million; cache prices retain catalog provenance                                            |
| Fireworks       | Local catalog; paginated [account model list](https://docs.fireworks.ai/api-reference/list-models) when key and `FIREWORKS_ACCOUNT_ID` exist  | Catalog metadata; [official pricing](https://fireworks.ai/pricing) requires review. Always private/non-routable here          |
| Google          | Local catalog; paginated [`GET /v1beta/models`](https://ai.google.dev/api/models) with `GEMINI_API_KEY` or `GOOGLE_API_KEY`                   | List response has capabilities, not prices; [official pricing](https://ai.google.dev/gemini-api/docs/pricing) requires review |

Missing credentials/catalogs, unsupported providers, and custom endpoints
appear explicitly in `coverage`; their prior snapshot is retained, not
interpreted as an empty catalog. Subscription sources never substitute an
API account's membership for the subscription's catalog. Official requests
use fixed HTTPS list endpoints, never redirects or billable inference.

## Identity and continuity

Each schedule has a stable identity and, optionally, memory of its earlier runs.

```yaml
schedules:
  - id: weekly-report # stable key; defaults to name
    aliases: [Monday review] # earlier keys (the old name) this schedule adopts
    name: Monday review # what people see; rename it freely
    cron: "0 8 * * mon"
    message: Review the week.
    to: { thread: "Report {date:%b %d}" }
    continuity: true # default false
    continuity_runs: 5 # default 5, at most 20
```

- **`id`** is letters, digits, `-`, `_` and `.` (at most 100). Without it the
  schedule's key is its `name`, so existing schedules keep the identity they
  had. Set `id` before renaming a schedule; renaming one without an `id`
  starts a new identity, and its older threads are no longer found.
- **Adding an `id` to an existing schedule.** Its runs and threads so far are
  recorded under its old name, which may not even be a valid id. List the old
  name in `aliases` (as in the example above) and they are adopted: continuity
  and run lookups match the `id` and every alias, and a run already claimed
  under an alias in a minute stops a second claim under the new id. Old
  `ScheduleRun` rows were backfilled with their name as key (migration 0054).
  An `id` or alias may belong to only one schedule in a bot (`bot.yaml` is
  rejected otherwise), and a run whose key matches no schedule's id or alias
  fails; it is never run as a different schedule that happens to share the
  name. A schedule is claimed at most once per key, person and minute, so
  renaming within the same minute cannot deliver it twice.
- **Links.** Every thread a run creates (`to: {thread: ...}`) records
  `schedule_id`, `schedule` (the name then) and `schedule_run` (the
  `ScheduleRun` id) in its metadata, and the run row records `schedule_key`.
  Threads created before this (which only had `schedule`) are matched by name.
  Links are never rewritten, so they survive renames, disabling a schedule and
  removing it from `bot.yaml`; a run that can't find its schedule fails as
  before and creates no thread. A run is claimed once, so a retried task does
  not create a second thread.
- **Continuity** (`continuity: true`) ends the prompt that opens each new
  thread with a list of that person's earlier threads from the same schedule:
  title, UTC time, state (`active`, `resolved`...), chat id and `/s/<id>` link,
  and the first 400 characters of the thread's latest compaction summary if it
  has one. It is newest first, at most `continuity_runs` entries and about
  6,000 characters, leaves out the current run and threads since deleted,
  includes resolved and archived threads, and is left out when there are none.
  It reads stored rows only: no model call. It applies to prompts that go to
  a new thread and call a model (`llm: true`); prompts to main or named chats
  and `llm: false` messages get no list.
- **Reading earlier runs.** The bot opens a listed chat with the history tools
  (`ergo_chat_history_open_link`, `_tail`, `_read`, `_search`). Those already
  cover all of the same person's chats with the same bot, resolved ones
  included, and nobody else's (`open_link` also opens that person's chats with
  their other, non-private bots, an existing rule), so there is no separate
  schedule tool. A run's
  list only ever names that person's threads with that bot.

With `continuity` unset nothing changes: no list is added.

The bot page in Ergonaut shows each schedule's name, its `id` when different,
and "remembers last N runs" for continuity schedules. It is read-only: change
a schedule by editing `bot.yaml` (or its PR).

## How schedules run

`django_ergo.bots.schedules.run_due(bots)` checks every bot's schedules and
starts what's due. A `ScheduleRun` row per bot, schedule, person and minute
makes sure nothing runs twice, even with several beat processes. A prompt
waits for a busy chat like any other message.

Ergonaut's Celery beat calls `run_due` every minute and hands each run to a
worker, so schedules need beat and a broker (Redis). Outside Ergonaut, call
`run_due` from your own scheduler and set `DJANGO_ERGO["SCHEDULE_RUNNER"]`
to queue runs.

The bot's page in Ergonaut lists its schedules with their next run time,
and recent jobs with their results.

Every run records its status, timestamps, step results, and sanitized errors
on `ScheduleRun`. A failed step stops later steps and posts a failure notice
to the bot's main chat without an LLM turn. Nothing-to-report success stays
silent. Scheduled LLM prompts are queued events: the run records enqueueing,
not completion of the later LLM turn.

## Keeping scheduled threads open

Threads opened by a schedule stay open by default: the bot cannot resolve its
own thread, and idle archival skips it. A person can resolve it in the UI, and
an authorized different chat can resolve it explicitly. Set `allow_self_resolve:
true` on the schedule to permit self-resolution and idle archival. The option
applies to both `actions` and `workflow`, and is recorded with each new thread;
changing the schedule does not change existing threads. Older schedule-linked
threads without the flag also default to staying open.
