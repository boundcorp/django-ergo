# Bot reference

The full list of bot.yaml keys, tool APIs and official plugin options.
For a guided introduction, start with [Building bots](building-bots.md).

A bot is a folder:

```
kitchen/
  agents.md        # instructions (the system prompt)
  bot.yaml         # configuration
  tools/tandoor.py # tool modules
```

Install the extra for YAML support: `pip install 'django-ergo[bots]'`.

## bot.yaml

```yaml
name: kitchen
description: Household kitchen manager
icon: "🍳" # shown before the name in Ergonaut (default: its first letter)
color: amber # a palette name or hex like "#f59e0b" (default: picked from the name)
instructions: agents.md # default
engine:
  type: openai # or claude (optional); default is the settings engine (openai)
  config: { model: gpt-6-luna }
  api_key_env: KITCHEN_OPENAI_KEY # read at runtime, never stored
  # with a providers.yaml: config: {model: openai/gpt-6.1-sol}
  # transport: cli                   # the logged-in Claude Code or Codex CLI, no key
  # a bot in a private pool's allowed_bots: config: {model: personal/heavy} (see Private inference)
delegate: # optional: agy runs whole turns (see agy-delegate-engine.md); owner-only bots
  agent: antigravity
  enabled: false # also needs DJANGO_ERGO["AGY_DELEGATE_ENABLED"]
  owner: lee@example.com # must equal permissions.users exactly; no telegram plugin
  # model: gemini-4-neon-high   timeout_seconds: 600   instructions_via: prompt   history_messages: 40
root: # context budget for main and named chats
  recent: 15 # legacy; ignored by bots
  budget_tokens: 8000
  granularity: conversation # legacy; ignored by bots
orchestration: true # may the bot delegate at all (false: never)
private: true # no other bot may message it or read its chats and files (default false)
timezone: America/Los_Angeles # default for users without a timezone
current_time: true # current time in every turn, send time on each user message
todos: true # the todo list tools in every chat and thread (false: none)
tool_results_in_context: 6 # large tool results each model call keeps in full
tool_results_tokens: 40000 # optional budget for older ones; default 20% of model window
chats:
  main: # every user's main chat (always there)
    skills: [orchestration, tandoor] # loaded from the start (default: [orchestration])
    compaction: { compact_at_tokens: 80000, keep_tokens: 25000 } # optional; default 75% / 25% of the window
  reports: # a named chat: one per user, its own purpose
    description: Weekly reports
    instructions: Keep each report short. # added to agents.md in this chat
    skills: [analytics]
    retired: false # true hides it from navigation and disallows schedule targets
threads: # child threads (`sessions:` also works)
  skills: []
  allow_create: true # may chats (this bot's or other bots') start threads of it?
  archive_after_days: 7 # archive threads idle this long (0 = never)
  default_compaction: {
      mode: context_size,
      config: { compact_at_tokens: 150000, keep_tokens: 50000 },
    } # optional; window-relative defaults
skills:
  folder: skills # default
  unload_after_turns: 30 # drop a loaded skill unused this many turns
  requires: { meal-planning: [tandoor] }
  include: [skillbuilder] # skills from Ergo's library (docs/skills.md)
  exclude: [skillbuilder] # leave out some of DJANGO_ERGO["DEFAULT_SKILLS"]
  defaults: true # false: none of the default skills
tags: # optional autocomplete hints (open by default; see docs/tags.md)
  keys:
    kind:
      exclusive: true
      values: { fix: "Bug fix", feature: "New capability" }
tools: [tools/tandoor.py]
toolkits: ["myapp.toolkits:make_toolkit"] # factory(ctx) -> Toolkit or list
plugins:
  - name: ergo_kb
    knowledgebase: Kitchen
  - name: myapp.plugins:AuditPlugin
pull_requests: [boundcorp/ergo-bots] # repos whose open PRs orchestrating chats see
permissions:
  call_bots: [sysadmin] # other bots this bot may message
```

Only files listed under `tools` are imported, and only from inside the bot
folder, so loading a definition never runs code it didn't name.

`color` takes a hex color or one of `slate`, `red`, `orange`, `amber`,
`yellow`, `lime`, `green`, `emerald`, `teal`, `cyan`, `sky`, `blue`,
`indigo`, `violet`, `purple`, `fuchsia`, `pink` or `rose`. Ergonaut shows the
icon in that color before the bot's name in the sidebar and on its page.

## Tools

```python
from django_ergo.bots import bot_tool

@bot_tool(description="Find recipes")
def find_recipe(query: str, limit: int = 5) -> list[dict]:
    ...

@bot_tool(requires_approval=True, takes_context=True)
def add_to_list(ctx, item: str) -> str:
    """Add an item to the shopping list."""
    ...   # ctx.bot, ctx.session, ctx.user, ctx.is_root
```

An approval-required tool may opt into automatic review with
`auto_approve=review`, where the synchronous `review(ctx, tool_name, arguments,
tool_id)` returns `True` only for an exact call it authorizes. `ctx` carries the
bot, session and user; arguments are a copy. Errors, modified arguments and
anything other than `True` leave the normal human approval flow in place.
The tool sees `ctx.auto_approved` only while executing an automatically
approved call; it is false for human approvals and ordinary calls. Review is
not a durable grant: tools whose authority can change must revalidate it at
execution under the appropriate locks.

`ctx.turn` is the turn's metadata (`message_author`, `message_provenance`,
`thread_message` ...), and `ctx.owner_turn` is true only when the turn answers
a message the session's owner wrote themselves: its author is the session's
Django user (as Ergonaut's web app authenticates it) and it didn't come from
another chat, bot, worker, schedule or wake. Telegram turns, unknown authors
and resumed turns (after an approval) are false. So
`auto_approve=lambda ctx, *_: ctx.owner_turn` skips the prompt only when the
owner asked in this turn.

For authenticated web approvals, `ctx.approval_decision` contains the persisted
decision ID, actor ID, structured-call ID and tool-use ID for that exact human
decision. It is `None` for automatic approvals and approval paths without
authenticated evidence; a session owner alone is not evidence of an approval.
The web client shows each tool's complete input and submits the displayed batch
and structured-call ID with its decision. The API rejects a batch or call ID
that differs from the locked current pending call; only a match supplies `ctx.approval_decision`.
Legacy approval requests without the displayed batch can still answer ordinary
tools, but cannot supply authenticated approval evidence to a tool. Delegated
(`antigravity`) turns require both `shown_call_id` and `shown_approvals` from
the active session owner and fail fast (`403`/`400`/`409`) when ownership,
displayed-batch evidence, or approval expiry checks fail rather than queuing a
doomed resume.

After a scoped policy changes, the active session owner may explicitly POST
`/api/sessions/{session_id}/approvals/revalidate` with `call_id` and
`shown_approvals` for the exact currently displayed pending batch. This is not
a human approval and cannot revive a grant. The worker holds the session turn
lock, checks the latest call and durable tool-use transcript, and asks the
current automatic policy about every item. Any changed, superseded, already
invoked, mixed out-of-scope or unapproved batch stays pending. Tools are not
eligible by default: a tool must explicitly set `revalidate_pending=True` and
recheck its mutable grant at execution under its own locks. Execution uses a
durable at-most-once receipt, so an uncertain invocation is not resent.

Parameters come from type hints (`str`, `int`, `float`, `bool`, `list`,
`dict`), or pass `parameters=` as JSON Schema properties. Non-string results
are sent back as JSON. A tool can also return images, which the model sees
directly:

```python
from django_ergo.bots import ToolImage, ToolResult, bot_tool

@bot_tool
def sales_chart(days: int = 7) -> ToolResult:
    """Chart of sales."""
    return ToolResult(f"Sales, last {days} days", [ToolImage(png_bytes, name="sales.png")])
```

The image bytes are saved as a file in the chat (`ToolImage.from_attachment(row)`
points at a file the chat already has) and history keeps a reference. Only the
latest two images go to the model on each call (`DJANGO_ERGO["IMAGES_IN_CONTEXT"]`),
plus every image in the newest round of tool results (up to 8), so looking at
four files at once shows all four; images are downscaled to 1024px with Pillow
when it's installed; older ones show as
`[image omitted: name (id=...)]`. See [attachments.md](attachments.md).

Large tool results get the same treatment: each model call carries the
newest six (`tool_results_in_context` in bot.yaml, default
`DJANGO_ERGO["TOOL_RESULTS_IN_CONTEXT"]`) in full, plus older ones while the
kept results fit a token budget: `tool_results_tokens` in bot.yaml or
`DJANGO_ERGO["TOOL_RESULTS_TOKENS"]`, defaulting to 20% of the engine's
context window (`DJANGO_ERGO["TOOL_RESULTS_CHARS_IN_CONTEXT"]`, when set,
gives the budget in characters instead). Older ones over 500 characters go
as a stub naming the tool and its size, so a long turn that keeps reading a
big dump doesn't re-send every earlier copy; errors and images stay. The bot
should note the detail it needs when it first reads a result, and call the
tool again only if it still needs the detail. History keeps every result.
See [structured-calls.md](structured-calls.md).

A tool module can also define
`toolkits(ctx) -> list[Toolkit]` for class-based toolkits.

A tool module can also declare [page actions](#page-actions), functions a
`.jhtml` page calls as the viewer:

```python
from django_ergo.bots import page_action

@page_action(requires_approval=True)
def restock(ctx, item: str, qty: int = 1) -> dict:
    """Order more of an item."""
    ...
    return {"message": f"Ordered {qty} {item}"}
```

Tool code reads credentials with `ctx.secret("TANDOOR_API_KEY")`. It
returns the environment variable `TANDOOR_API_KEY__<USERNAME>` (the user's
name upper-cased, other characters as `_`) when set, else
`TANDOOR_API_KEY`, so each person can bring their own key. `ctx.now()` is
the current time in the user's `timezone` attribute, the bot's `timezone`,
or Django's `TIME_ZONE`, in that order.

## Background tasks

Slow work in a tool file can run off the chat turn. Mark a function with
`@bot_task` and start it from a tool with `ctx.tasks`:

```python
from django_ergo.bots import bot_task, bot_tool

@bot_task
def import_receipts(month: str) -> dict:
    ...

@bot_tool(takes_context=True)
def receipts(ctx, month: str) -> dict:
    job = ctx.tasks.start(import_receipts, month)   # returns at once
    return job.wait(timeout=300)                    # or `await job`
```

`ctx.tasks.run(fn, *args, timeout=...)` starts and waits in one call; tasks
can be async functions too. Arguments and results must be JSON-serializable.
`DJANGO_ERGO["BOT_TASK_RUNNER"]` decides where tasks run: Ergonaut sends them
to its Celery workers; without it they run in a thread pool in the same
process. A worker only runs tasks the bot's own tool files declared.

## Schedules

A bot can message its chats on a schedule, set in its bot.yaml:

```yaml
schedules:
  - name: weekly-meal-plan
    cron: "0 17 * * sun" # minute hour day-of-month month day-of-week
    message: Propose next week's dinners with the meal-planning skill.
    to: main # main (default), a named chat, or a new thread:
    # to: {thread: "Reports {n}", in: main}   # {n} run number, {date:%b %d} and strftime codes
  - name: weekly-stats # or an ordered list of actions
    cron: "0 8 * * mon"
    actions:
      - run: tools/analytics.py:pull_stats # a function in a .py file in the bot folder
        args: { days: 7 } # it may take ctx (a ToolContext) first
        stop_if_empty: true # returns nothing: skip the rest, quietly
      - prompt: "Summarize last week: {result}" # {result}: the last run step's value
        to: { thread: "Stats {date:%b %d}" }
    users:
      [lee] # default: permissions.users, else everyone with a chat
      # (a schedule of only run steps: once, as the first admin)
    enabled: true
    id: weekly-stats # stable key (default: name), so `name` can change
    allow_self_resolve: false # default: scheduled threads stay open
    continuity: true # default false: new threads list earlier runs
    continuity_runs: 5 # how many, default 5, at most 20
```

Cron fields take `*`, numbers, ranges, `*/n` steps, lists and day/month
names, read in each person's timezone (theirs, else the bot's, else
`TIME_ZONE`). `django_ergo.bots.schedules.run_due(bots)` sends due messages
(Ergonaut's beat runs it every minute, and a Celery task carries out each run);
a `ScheduleRun` row keeps each from running twice. Actions run in order: a
`run` step calls the function and is recorded as a `BotJob` (status, result,
error, traceback; the bot page lists recent ones), and a failing step stops
the rest. A `prompt` step is queued as an automated event from
`Schedule: <name>`, not as a message authored by the person who owns the chat.
The bot answers in a turn of its own under an `[Event from Schedule: <name>:
automated notification, not a message from the user. …]` header. The reply
stays in that chat, and the Telegram plugin passes it on for a main chat.

Use `workflow:` instead of `actions:` for context-aware Python checks and
safe conditional prompts:

```yaml
schedules:
  - name: weekly-model-discovery
    cron: "0 9 * * sun"
    timezone: UTC
    workflow:
      - python: ergo.models.check_available
        save_as: models
      - if: models.notify
      - prompt: "Review {models}; propose catalog updates as a PR, never auto-enable."
        to: { thread: "New models available {date:%Y-%m-%d}" }
```

`python` selects the registered core check or a trusted bot file callable
(`tools/check.py:check`), receiving a unified `BotContext` (supporting both
attribute access like `ctx.table(...)` / `ctx.bot` / `ctx.result` and mapping
access like `ctx["bot"]` / `ctx["models"]`) and optional `args`.
`save_as` exposes its result to later conditions and `{name}` prompt templates.
False `if` ends silently without a chat message or LLM turn. Conditions read
JSON data only; no function calls or arbitrary Python evaluation.
`llm: false` on a prompt posts without invoking a model. `timezone` pins the
cron and date templates to an IANA timezone instead of the person's timezone.
Runs retain status, step results, timestamps, and sanitized errors; failures
notify main without an LLM turn. Model checks use only catalogs/list endpoints,
persist an idempotent diff, and never change routing. Their first successful
run seeds the catalog for that bot folder/name, user, and schedule, returning
`baseline_seeded: true`, `model_count`, and a summary such as
`"Baseline seeded, 234 models"` instead of dumping every model as new.
It sets `notify: true` once with empty diffs/flags; subsequent unchanged runs
are silent and later real changes produce ordinary diffs. A separate bot table
refresh does not establish this baseline; existing core baselines are preserved.
Private models and quarantined providers are not coding/shared-routing
candidates. Coding flags also require explicit `kind: chat` metadata; non-chat
and missing-kind records fail closed, even when priced. Task tokens in model
IDs (for example `realtime` or `tts`) also exclude coding when an upstream cache
mislabels them as chat. Discovery flags and a
deployment's `ModelsAvailable` table are not core worker execution allowlists:
explicit worker models and configured agent tiers do not consult them.
See [Schedules](schedules.md#workflows) for the complete format and safety rules,
and [Identity and continuity](schedules.md#identity-and-continuity) for `id`,
run-thread links and the earlier-runs list.

## Skills

Everything a bot can do beyond answering is a **skill**, and every skill
loads the same way (`django_ergo.bots.skillset`):

- a skill folder: `skills/<name>.md` or `skills/<name>/SKILL.md`, optionally
  with `skills/<name>/tools.py`;
- a tool file from `tools:` (`tools/tandoor.py` is the `tandoor` skill; its
  module docstring is the description);
- a plugin that adds tools (`kb`, `config_repo`, `orca`, `bash`, `browser`,
  `attachments`, ...) and each `toolkits:` factory;
- built-ins: `history` (always loaded), `workers`, `todos` (always loaded,
  see [Todo lists](#todo-lists)), `orchestration`, `models` (see
  [Model choice for tasks](#model-choice-for-tasks)), and `introspection` for
  bots loaded from a folder;
- Ergo's skill library (`skillbuilder`), when bot.yaml or a skill names one,
  or by default (`DJANGO_ERGO["DEFAULT_SKILLS"]`, unless bot.yaml excludes it).

`introspection` is read-only and needs no plugin, so every bot can see what
it's made of, whether or not it can change its repository (that's
`bot_management`): `ergo_self_overview` (folder, model, skills and their
sources, plugins with secret-looking config hidden, tables, schedules, chats,
sub-bots), `ergo_self_files` and `ergo_self_read` (files in the bot folder, by
line range; `ergo:` paths read Ergo's own source, e.g.
`ergo:plugins/attachments.py`). Paths cannot escape their respective folders;
for other files in the bot's config repository, use the `config_repo` skill's
`ergo_config_repo_list` and `ergo_config_repo_read` tools if available. Hidden
files such as `.env` are never listed or read.

```markdown
---
name: meal-planning
description: Plan a week of dinners from the recipe library
requires: [tandoor] # load these too
always_load: false # load in every chat from the start
plugins: { bot_management: { mode: propose_pr } } # plugins it needs, with settings
---

1. Review the last 60 days of the meal plan with view_meal_plan.
```

Every turn's context has a compact `Skills` section: each skill, whether it
is loaded, and its one-line description. `ergo_skills_list` remains available
when the model needs the fuller listing, including tool counts and hints.
`ergo_skill_load(name)` returns the skill's instructions and context and
offers its tools from the next model call on (the same turn); using a skill's
tool keeps it loaded, and one unused for `skills.unload_after_turns` turns
(default 30, counting every turn in the chat) is dropped again.
`ergo_skill_unload` drops one sooner. Loaded skills are kept per chat.
`history` and the skills a chat lists under `chats.<name>.skills` (or
`threads.skills`) are always loaded there.

A host can offer an external service turn single tools without loading their
skill: `DJANGO_ERGO["SERVICE_TURN_TOOLS"]` takes the `ToolContext` and returns
tool names. Only tools of skills the turn's actor may already use are offered,
no skill is marked loaded, and the usual call checks still apply. Ergonaut uses
it for the planned queue tools of a Studio render turn
([contract](studio-render-bridge-contract.md)).

A plugin's `context_sources` are part of its skill (in context while it's
loaded); `always_context_sources` stay on regardless (the KB's root article
and prefetch).

## Tables

A bot can keep its own data in real Django models. List the files that
declare them under `tables:`:

```yaml
tables: [tables.py]
```

```python
from django.db import models
from django_ergo.bots import BotTable

class House(BotTable):
    """Houses we've looked at for the property search."""

    address = models.CharField(max_length=200)
    price = models.IntegerField(null=True, blank=True)
```

Each bot is a Django app (label `ergo_bot_<name>`, tables
`ergo_bot_<name>_<model>`), so the ORM and admin work on its tables.
Everyone shares the rows. Every row gets `created_at` and `updated_at`.

Schema changes are ordinary Django migrations kept in the bot folder's
`migrations/`, so they're reviewed with the model change and data migrations
have a place to live:

- `python -m django ergo_bot_makemigrations <bot folder>` writes them
  (`--check` fails when one is missing). The bot_management plugin runs it
  before showing a diff and before publishing, so a proposal that changes a
  table carries its migration in the same commit.
- `python -m django ergo_bot_migrate <paths>` applies what's committed.
  Ergonaut runs it at start (`ergonaut up`) and after pulling a bot repo.

A bot with tables gets the `tables` skill: `ergo_table_schema` describes
writable fields and unique keys; `ergo_table_query` and `ergo_table_aggregate`
read bounded results; `ergo_table_add`, `ergo_table_update` and
`ergo_table_batch` validate writes. `ergo_table_delete` waits for approval.
Loading the skill describes each table's fields; a model's docstring is its
description. See [Data tables](tables.md#what-the-bot-can-do).

## Pages and pins

A `.jhtml` file is a live page: a Jinja template rendered over the bot's
tables each time it's opened (`django_ergo.bots.pages`).

```html
<h1>Ad spend</h1>
<p>
  {{ table("AdStat").filter(date__gte=days_ago(7)).sum("spend") | money }} this
  week
</p>
{{ blocks.metric(label="Installs", table="AdStat", aggregate="sum",
field="installs") }} {{ blocks.chart(table="AdStat", x="date", y="spend",
group="campaign") }} {% for row in table("AdStat").order_by("-date").limit(10)
%}{{ row.campaign }} {{ row.spend | money }}<br />{% endfor %}
```

Pages run in Jinja's sandbox and can only read: `table(name)` is a view with
`filter`, `exclude`, `order_by`, `limit`, `count`, `sum`, `avg`, `min`,
`max`, `group(...)`, `first` and `rows`, never a queryset. `blocks.*` (`heading`,
`markdown`, `metric`, `form`, `table`, `button`, `action_button`, `filter_bar`,
`badge`, `card_grid`, `chart`, `html`) render common pieces; `now`, `today`,
`days_ago(n)`, `user`, `bot` and the `money`, `number`, `percent` and `markdown`
filters are there too, and `{% include %}` loads other files from
the bot folder. Rows give dates as ISO strings, so for date math use`as_datetime`(back to a datetime),`seconds_until`(seconds from now,
negative once past) and`duration`(seconds as`2h 15m`):
`{{ row.resets_at | seconds_until | duration }}`. A page without an `<html>` tag gets a layout with Chart.js.

Pages come from two places:

- **The bot folder**, reviewed like the rest of the repo. Pin them in a chat
  with `chats.<name>.pins: [pages/dashboard.jhtml]`, or give a pin a title
  and an icon: `pins: [{path: pages/dashboard.jhtml, title: Dashboard, icon: "📊"}]`.
  Without them a pin shows its file name and an icon for its file type, in the
  chat's pin bar and under the chat in the sidebar. Ergonaut serves bot-folder
  pages and assets (`.html`, `.mjs`, `.js`, `.css`, images, JSON, CSV, never
  Python, YAML or dotfiles) at `/api/bots/<bot>/files/<path>`. Pages are
  sandboxed like chat pages (below); their relative `src`, `href`, `poster`
  and CSS `url()` references are rewritten to signed asset URLs, so a page
  loads its own scripts and styles.
  A bot proposing a page through `bot_management` can check it first with
  `ergo_config_repo_preview(path)`: it renders the draft's page in a separate
  process, inside a transaction that's rolled back, after applying the
  draft's migrations and adding sample rows to empty tables (one filled in,
  others with some or all optional fields empty). The same check is
  `python -m django ergo_bot_preview <bot folder> <page>`.
- **Files the bot writes** into a chat with the `pages` plugin. They're
  served from the file's own URL and sandboxed (`Content-Security-Policy:
sandbox`): scripts run, but without the app's cookies or API.
  A page the bot writes can call page actions too, if its bot declares them.

Any chat file can be pinned (`metadata.pinned`, from the Files panel or
`ergo_page_pin`). Pinned files show as tabs at the top of the chat and open in
place of the transcript.

Both kinds are sandboxed: scripts run with an opaque origin, without the
app's cookies, and can't call the API. A folder page's relative asset
references (`script`, `link`, `img`, `source`, `video`, `audio`, `poster`, and
`url()` in `<style>` blocks and `style` attributes) are rewritten when the
page renders to `/api/bots/<bot>/assets/<token>/<path>`. The token is a signed
path segment, valid for an hour for that user and bot folder; it never serves
`.jhtml` files. Imports inside an asset (`import "./util.mjs"`, `url(font.woff)`)
resolve under the same token. What a script builds at run time, like
`fetch("data.json")`, isn't rewritten: read data from tables, not files.

### The `ergo` bridge

Every page gets a small script defining `window.ergo`:

- `ergo.call(name, args)` calls a [page action](#page-actions) and returns a
  Promise of its result object; it rejects with an `Error` carrying the
  message when the action fails or the viewer says no.
- `ergo.on("table:Pantry", handler)` handles changes to a table yourself (see
  [Live refresh](#live-refresh)).
- `ergo.reload()` re-renders the page.
- `ergo.tables` lists the tables the page read.

The page never makes the request: it posts to the viewer, which calls the API
as the logged-in user for the bot and chat the page was opened from. A page
opened outside Ergonaut's viewer gets an `ergo.call` that rejects with "Open
this page in Ergonaut to use its buttons".

### Page actions

A page action is a function a page may call as the viewer. Declare it next to
the bot's tools:

```python
from django_ergo.bots import page_action

@page_action(requires_approval=True, approval_preview=lambda ctx, item, qty: f"Order {qty} × {item}")
def restock(ctx, item: str, qty: int = 1) -> dict:
    """Order more of an item."""
    ctx.table("Pantry").objects.filter(name=item).update(on_order=qty)
    ctx.table("Pantry").touch()
    return {"message": f"Ordered {qty} {item}"}
```

```html
<button
  onclick="ergo.call('restock', {item: 'flour', qty: 2}).catch(e => alert(e.message))"
>
  Restock
</button>
```

- The first parameter is the unified `BotContext` (`ToolContext` is an alias):
  `ctx.user` is the viewer, `ctx.session` the chat the page was opened from (or
  `None`), `ctx.page` the page (a bot-folder path or a chat file's id), and
  `ctx.table(...)` opens the bot's tables. Other parameters come from
  type hints like `@bot_tool`'s, or pass `parameters=` and `required=`. `name=`
  and `description=` override the function's.
- A function may carry both `@bot_tool` and `@page_action`; they're independent,
  and plain tools are never callable from pages. Action names are unique per
  bot, including those in skill folders' `tools.py`.
- Arguments are checked first: a missing required one, an unknown one or the
  wrong JSON type answers 400 with the reason.
- Return a JSON-serializable dict. `message` shows as a toast, `reload: true`
  re-renders the page at once, `open` is a URL for the viewer to open; the
  rest goes to the page as the result. Other return values arrive as
  `{"value": ...}`.
- `requires_approval=True` makes the viewer show a confirm dialog first, with
  `approval_preview(ctx, **args)` (or a default) as its text. The server
  answers the first call with `needs_approval`, a preview and a token signed
  over the user, bot, action and a hash of the arguments, valid 5 minutes; the
  viewer repeats the call with it on Yes. The token never reaches the page,
  doesn't work for other arguments, and works once (its nonce is kept in
  Django's cache). Use it for anything that spends money,
  messages people or is hard to undo.
- A `ValueError` or Django `ValidationError` answers 400 with its text, which
  the page sees as the rejection's message. Any other exception answers 500
  with "The action failed" and is logged.
- An action has 30 seconds (`page_actions.TIMEOUT_SECONDS`, 504 after). Start
  longer work with `ctx.tasks` and return at once; the task writes rows as it
  goes and [live refresh](#live-refresh) shows them.

Ergonaut records each call (`PageActionCall`: who, action, args, result or
error, approved, duration; in Django admin). When the call came from a chat,
the bot sees the last 20 on its next turn in the context section "Page
actions since your last reply". Without Ergonaut the host runs
`call_page_action(bot, name, args, ...)` in `django_ergo.bots.page_actions`.

### Interactive dashboard blocks (zero hand-rolled JS)

Pages can write tables and build interactive dashboards declaratively without
writing DOM scripts.

- `blocks.action_button(action, label, args=..., confirm=..., style=..., refresh=True)`:
  calls a `@page_action` via `ergo.call` with built-in disabled/busy loading
  state, inline error display, optional confirmation prompt, allowlisted style
  (`primary`, `secondary`, `danger`, `ghost`), and automatic refresh on
  success.
- `blocks.filter_bar(target_id, fields=[...], search=True)`:
  adds client-side search and dropdown filtering for a `blocks.table(id=target_id, ...)`.
  `fields` accepts column key strings (auto-populated from the table's unique
  values) or `{"key": ..., "label": ..., "options": [...]}` objects, with a
  Clear button and empty-match message.
- `blocks.badge(text, tone="neutral")`:
  renders a status pill with allowlisted tones (`neutral`, `info`, `success`,
  `warning`, `danger`).
- `blocks.card_grid(items=[...], columns=None)`:
  responsive grid of cards supporting `title`/`label`, `value`,
  `subtitle`/`description`, `badge`/`tone`, `href`, `meta`, and `actions`.
- `blocks.form(table=...)` and `blocks.table(table=..., edit=True, delete=True, id=...)`:
  call the built-in `ergo.table.add`, `ergo.table.update`, and
  `ergo.table.delete` actions using the model's `full_clean` validation. Set
  `page_writes = False` on a `BotTable` model to opt out.
- `blocks.button(label, action, args={}, confirm="", ask="")` / `ergo.ask(text, {chat})`:
  invokes an action or sends `From the <page> page: <text>` to `"main"`, a
  named chat, or `"new"` (new thread).

Example interactive dashboard in under 30 lines with zero custom JS:

```html
{{ blocks.heading(text="Pantry Operations", level=1) }}
{{ blocks.action_button("sync_inventory", "Sync now", style="primary", confirm="Refresh stock from supplier?") }}
{{ blocks.action_button("ergo.ask", "Review shortages", args={"text": "What should I order?", "chat": "main"}, style="ghost") }}

{{ blocks.card_grid(items=[
  {"label": "Total items", "value": table("Pantry").count(), "badge": "Live", "tone": "success"},
  {"label": "Low stock", "value": table("Pantry").filter(quantity__lte=2).count(), "badge": "Attention", "tone": "warning",
   "actions": [{"action": "restock_low", "label": "Restock low", "style": "secondary"}]}
]) }}

{{ blocks.filter_bar(target_id="pantry-rows", fields=["status", "owner"], search=True) }}
{{ blocks.table(id="pantry-rows", table="Pantry", columns=["name", "status", "owner", "quantity"], edit=True, delete=True) }}
```

### Live refresh

A page re-renders when a table it reads changes (`ergo.tables` lists them,
including tables read through `blocks`). Row saves and deletes announce
themselves; after bulk writes call `ctx.table("X").touch()` (see
[tables](tables.md#live-refresh)).

Ergonaut's page viewer opens one stream per page,
`GET /api/bots/<bot>/tables/events?tables=A,B`, shows a green "Live" dot while
it's connected, and on a change:

- re-renders the page 1 second after the last change, waiting while a form
  field has focus so typing isn't lost; scroll position is kept;
- for tables the page handles itself with `ergo.on("table:Name", fn)`, calls
  `fn({type: "changed", table})` instead and doesn't re-render. The event has
  no rows (the page has no API access): call `ergo.reload()` or update the DOM
  yourself;
- re-renders at once after an action returns `reload: true`.

In a chat, the viewer also reloads an open file when a new message arrives,
except audio and video, so a recording or clip keeps playing while the bot works.

A viewer that was disconnected catches up with one event when it reconnects.
So pages don't need to poll or reload on a timer.

Pins open in a new tab from the viewer at `/pages/view`, which hosts the same
viewer, so the bridge works there too.

## Workers

Experimental admission-drain integration is default off and refuses external
upgrade handoff when enabled. See [admission behavior and remaining
activation requirements](admission-drain.md).

A **Worker** is long-running work a chat or thread started: a build, a data
pull, a coding agent in Orca. The tool that starts it returns at once, the
chat shows as busy (a spinner in the sidebar, a strip above the transcript
with the worker's latest progress), and when the worker finishes its result
comes back as an automated event from `Worker: <title>`, so the bot follows
up with a reply (`django_ergo.bots.workers`, model `Worker`). The worker's
updates, questions, completion and failure notices are not human-authored
messages, even though they wake a turn in a person's chat.

```python
@bot_task
def watch_deploy(ctx, release: str):       # ctx is a WorkerContext
    status = check(release)
    if status != "done":
        return ctx.again(60, progress=f"deploy {status}")   # run again in a minute
    return {"release": release, "status": status}

@bot_tool(takes_context=True)
def deploy(ctx, release: str) -> str:
    ctx.workers.start("watch_deploy", title=f"Deploy {release}", release=release)
    return "Deploying; I'll tell you when it's live."
```

- A worker function runs once, or **polls** by returning `ctx.again(seconds)`.
  Each poll is a fresh task (Ergonaut: a Celery task on the `bot_tasks` queue),
  so nothing holds a process while it waits and a restart loses nothing (beat
  restarts overdue workers). A step holds its worker while it runs, so a late
  or duplicate runner call skips it; a step whose process died is taken over
  after 30 minutes. `ctx.state` is a dict kept between polls,
  `ctx.progress(text)` updates the status line, `ctx.tell(text)` sends the chat
  a message while it keeps running (e.g. a question), and `ctx.stopping` turns
  true when it's cancelled.
- Functions are the bot's `@bot_task`s (`task:<name>`), plugin worker
  functions (`<plugin>:<name>`, from `BotPlugin.worker_functions()`) and
  agent watchers (`agent:<manager>`, see [Agents](#agents)).
- When a worker finishes, its chat gets an event with the result (up to 6,000
  characters). An agent job report's `outputs` show as `path (size)` for the
  first 20 files, without hashes; `ergo_worker_list` returns the full result.
- Every chat has the `workers` skill: `ergo_worker_list`, `ergo_worker_cancel`
  (which also stops a coding agent the worker watches), and `ergo_worker_start`
  for the bot's `@bot_task`s.
- `DJANGO_ERGO["WORKER_RUNNER"]` runs the steps (default: a thread);
  `SESSION_NOTIFIER` wakes live views when a worker changes.

The Orca plugin's agent manager starts a supervised Orca worker (with
approval) in the worktree the brief names, and its watcher polls the dispatch
every `worker_poll_seconds` (default 120), passes the agent's questions to the
chat (`ergo_agent_reply` answers them with `orchestration reply`), and returns
its `worker_done` report. The result includes `work_disposition`, separate from
Orca transport status: `completed`, `partial`, `blocked`, or `failed` only when
the dispatch-scoped report explicitly supplies that value in its JSON payload;
otherwise it is null. Orca’s existing `--payload` option can carry this field;
its `--outcome` still describes transport completion or failure.
New worker briefs explain how to emit it. Orca rejects mixing `--payload` with
structured payload flags, so replace **all** of `--task-id`, `--dispatch-id`,
`--outcome`, `--files-modified` and `--report-path` with a complete JSON payload
on the original, single `worker_done` command (keep its sender and capability):

```sh
--payload '{"taskId":"<task>","dispatchId":"<dispatch>","outcome":"succeeded","work_disposition":"partial","filesModified":["example.py"],"reportPath":"report.md"}'
```

Here `partial` is the worker's assertion even if the transport settled
successfully. Missing or malformed payloads remain unknown; no report prose is
parsed. The structured field precedes prose in the coordinator's bounded result
preview and remains in the full `ergo_worker_list` result. It proves neither
authenticated task acceptance nor verified execution.

Native per-worker token usage is not attributed here; it waits on the exact
session-interval export (stablyai/orca#44173) and its consumer (#361).
Missing evidence remains unknown.

`orca_start_worker(spec, worktree, agent)` is the
same as `ergo_agent_start` with Orca's parameter names; workers started before
agents existed (`orca:watch`) keep working. When worker chat tools are on,
every coding worker (Claude, omp, Codex and agy) also gets the starting
bot's read-only history tools ([worker chat tools](worker-tools.md)),
through a config file in its worktree that is removed when the worker ends.
Each check also
reads the agent's latest output (`orchestration worker-read`: its transcript,
or its terminal) into the worker's activity (`WorkerContext.activity`), with
the time it last did something: the newest transcript time or heartbeat, or
the check that first saw new output. A running worker quiet for
`stall_minutes` (default 8) shows as stalled, unless Orca says it's waiting
on a person. Each check also reads the agent's terminal screen and labels it
per CLI (`claude`, `codex`, `omp`; `plugins/orca_screen.py`, regex tables from
real devbox screens): busy, waiting on a prompt, stalled, exited, error loop or
done. On top of the trust-dialog and shell-prompt checks below, an agent whose
CLI printed its exit message or its own usage-limit or login error is stopped
at once and the worker fails with the screen line that shows it. A prompt it is blocked on, generic error text or a retry loop, and a screen
unchanged for `stall_minutes` (a frozen spinner counts; idle with its own
background shells or monitors running doesn't) each reach the chat once as an
escalation with that line. Busy stays quiet. `BotPlugin.worker_log` reads a worker's full recent output on
demand (Orca: up to 50 transcript messages or 400 screen lines). `model` and `effort` go to Orca's
`--model`/`--effort`, except for `agent: omp` (worker-only subscriptions such
as `xai-oauth`; never a Claude or OpenAI model), which Orca can't give a model
at launch: the plugin writes the worktree's `.omp/config.yml`
(`modelRoles`, git-ignored by its own folder) and omp picks it up. Every
chat role (`default`, `smol`, `task` subagents and the rest) is set to that
model, with the effort on the roles that do the agent's work, so no role
falls back to the host's omp config and spends another subscription. With `tier: <name>` instead (small, medium, large, xlarge, or a
custom name), the agent, model and effort come from the `agents` tiers in
providers.yaml, by the best safe subscription pace score, prioritizing unused
weekly quota near reset while respecting shorter windows (see
[Routing by tier](building-bots.md#routing-by-tier)). Each chat keeps one Orca mailbox terminal and Run for its
workers; if Orca no longer knows them (their worktree was removed, Orca was
reset), starting an agent makes new ones and tries once more. If a worker's agent
terminal exits or vanishes without a `worker_done` (Orca keeps such a dispatch
"dispatched"), the watcher fails the worker after five minutes and tells the
chat why. The watcher also fails a worker as soon as its agent can't be
working, for any agent. Either its terminal's last line is a bare shell
prompt (the agent CLI exited and the shell came back), or a folder-trust
dialog is on screen and the agent never checked in. It checks every
few seconds for the first half minute after launch, then at the normal
interval. When a worker settles, the watcher closes its agent terminal
(`orchestration worker-release`, or `worker-stop` if Orca hasn't settled the
dispatch yet), and `ergo_agent_stop` runs `worker-stop`, so finished workers
don't leave idle agent CLIs holding memory on the Orca host.

Follow-up Orca guidance uses the `orca` skill's `ergo_orca_instruct` and
`ergo_orca_instruction_status`, not raw mail or terminal input (see
[instruction checkpoints](plugins.md#orca-instruction-checkpoints)).
Each instruction has a durable id/version and explicit supersession. Enqueue
persists an immediate watcher wake in `next_poll_at`, including during a running
step, so a later normal poll does not overwrite it. This preserves the request,
not a wall-clock delivery deadline or an interruption of an active step.
The watcher sends instructions before question replies, rechecks Orca lifecycle
under the local worker lock, and closes queued mail before terminal release.
Completion, cancellation and watcher failure classify unattempted queued mail
as `unsent`; interrupted sends remain `unknown` and are not replayed.
This fences locally observed completion, not a remote completion racing the
separate preflight/send calls. A status acknowledgement's sender/pane fields
are not attested by the current Orca protocol: even matching claims remain
`acknowledgement_claim` with `verification: "unverified"`, authenticated
`acknowledgement` stays `null`, and model `acceptance` stays `unknown`.
Transport consumption and claimed next actions never prove model acceptance.
The status ledger distinguishes transport queue, read and timestamp evidence;
normal bookkeeping does not wake the chat, while send failures and uncertain
outcomes remain actionable notifications.

The watcher also scans its agent's session files on the worktree host every
`usage_minutes` (default 10) and once after settlement. Claude Code, Codex,
and omp tokens appear per worker on Costs, grouped by project: the scan also
runs git in the worktree and saves the repository (name, canonical remote,
branch and the same `project_key` as agent history) in the worker's
`state["project"]`, so every worktree of one remote counts as one project.
`ergonaut manage agent_projects` looks it up for older workers (a worktree
that's gone is recorded as unresolved, named after its folder). Set
`files_host` to the SSH host that holds the worktrees, or `""` to scan files
locally. It is best effort: an unreadable session file preserves the last
recorded counts and does not fail the worker. Counts are attributed by
worktree and the worker time window, so overlapping workers in one worktree
can each include the same agent requests.
These ambiguous scans remain legacy estimates on Costs, not exact per-thread
accounting: the thread sparkline and history exclude them entirely. OMP native
collection now stores immutable unattributed events without creating thread
links or assigning/reassigning event `run_session` from the scanning worker.
Existing ambiguous links and run IDs are not ownership evidence and are not
automatically repaired or backfilled.

## Todo lists

Every chat and thread keeps its own todo list, like Claude Code's TodoWrite
(`django_ergo.bots.todos`). The built-in `todos` skill is always loaded, so
the model can plan multi-step work and check it off as it goes:

- `ergo_todo_write` replaces the whole list with `[{content, status}]` items
  (`status` is `pending`, `in_progress` or `completed`); an empty list clears it.
- `ergo_todo_update` changes one item by its number (from 1): its status, its
  wording, or both.

The list is kept in the session's metadata (`todos`), is in the model's
context on every turn while it has items, and Ergonaut shows it in the thread
view behind a "Todo X/Y" button beside Illustrate. `todos: false`
in bot.yaml leaves the skill out.

## Self-wakes

A bot can schedule one later turn of its own in a chat or thread
(`django_ergo.bots.wakes`), for work it can't finish now and can't hand to
anyone: waiting out a rate limit ("try again in a few minutes") or a long
external job. The built-in `wake` skill is loaded in every chat and thread:

- `ergo_wake_later(note, delay_minutes | at)` schedules it 1 minute to 24 hours
  ahead (`at` is ISO 8601; without an offset it is in the user's timezone).
  The note is for the bot's future self: what it was doing and what to retry.
- `ergo_wake_cancel()` cancels the chat's pending wake (and one that fired
  but is still queued behind a busy turn).

When it is due, the chat gets an automated event from "Self-wake" (not the
user) with the note and whether the user wrote since it was scheduled, and the
bot carries on. It is not for waiting on a person, reminders or a worker's
result (that comes back by itself).

Each wake is a `Wake` row (in the admin), with limits so it can't loop:

- It fires at most once: `fire_due` claims the row (pending to fired) in the
  same transaction that queues its message, so a duplicate task, a double beat
  tick or a restart finds it already fired. The message is a thread message,
  which waits for a busy chat and is itself delivered once.
- A failure is final: a send that raises, a delivery that fails or a turn that
  ends without an answer marks the wake `failed`, and nothing retries it.
- One pending wake per chat (a database constraint).
- At most 8 wakes in a row: a wake scheduled after one fired counts as one more
  unless the user wrote (or a bot.yaml schedule prompt arrived) in between.
  Replies from other chats and worker results don't reset it, since the bot can
  cause those itself. Past the cap the tool refuses and the bot tells the user.
- The wake's message keeps the delegation depth of the message the scheduling
  turn answered, so a wake never resets the cap on hops between chats: threads
  that wake and start more threads stop at the usual limit.
- A human message doesn't cancel a pending wake.

The pending wake is in the model's context each turn. Ergonaut fires due wakes
from beat every 30 seconds (`ergonaut.fire_wakes`) and shows the pending one
above the composer and in the phone session bar. Without Ergonaut, call
`django_ergo.bots.wakes.fire_due()` every 30-60 seconds.

### Recurring checks

For an explicit user request such as “check this chat every 5 minutes for the
next 10 hours”, the same built-in skill provides `ergo_wake_recurring`,
`ergo_wake_recurring_list` and `ergo_wake_recurring_control`. A finite expiry or
maximum occurrence count is mandatory; minimum interval and per-thread/global
quotas are configurable. Pause/resume/cancel and next run/expiry/count/status
are visible in the chat. Busy and approval-waiting threads coalesce checks;
final failures block rather than retry automatically. Unchanged updates stay
quiet unless periodic check-ins were requested. These are ordinary turns, not
new permissions, approval grants or financial authority. Worker/task results
continue to arrive naturally. A hard cap stops the timer after 12 model wakes;
an explicit ended wait stops it immediately. Periodic check-ins and model claims
of progress do not bypass the cap. This may stop useful monitoring; it is not a
semantic progress verifier. See [recurring thread wakes](recurring-thread-wakes.md)
for settings, timezone and cancellation semantics, durability and acceptance.


## Deploy watches

A chat that asked for a fix can be told once the fix is actually running,
instead of polling with self-wakes (`django_ergo.bots.live_watch`). The
built-in `deploys` skill is offered when the host reports its processes
(`LIVE_ROLES` is set; Ergonaut does):

- `ergo_notify_when_live(revision, note?, hours?)` arms a watch for a commit
  (Ergonaut also takes a short SHA or an image digest and resolves it to the
  commit). The chat gets one automated event from "Deploy watch" when it is
  live, or one "NOT live after N hours" event naming what was still missing
  when the watch expires (6 hours by default, at most 48).
- `ergo_live_watches()` lists the chat's watches and what each role runs now.
- `ergo_live_watch_cancel(watch_id)` cancels one.

**What counts as live** is only what the running processes say about
themselves. Each long-running process reports, per role it serves, the
revision baked into its own build and whether it has finished starting
(`live_watch.report`), refreshed on an interval and withdrawn on a clean exit.
A revision is live when every role in `LIVE_ROLES` has at least one process
that reported within `LIVE_REPORT_STALE_SECONDS`, and every such process is
ready and runs the revision or a commit containing it. Descendants count only
when `REVISION_ANCESTRY` can say so (Ergonaut asks GitHub's compare API and
caches definite answers); otherwise only an exact match is live. A merged pull
request, a published image or a manifest pin is never evidence: an old pod that
still runs keeps the revision from being live until it stops, and a role nobody
reports for is never live.

Delivery follows the self-wake rules. A watch is a `LiveWatch` row, unique per
(chat, revision), so a chat hears about a revision once; asking again while
it is pending returns the same watch, and a cancelled or expired one can be
re-armed. `check_due` claims a pending row with a conditional UPDATE in the
same transaction that queues the event, so concurrent checkers, a double beat
tick or a restart send it once and a crash before the commit sends nothing.
A send that raises marks the watch `failed`, not retried. The event keeps the
delegation depth of the turn that armed it. Watches belong to the chat whose
turn created them: the tools take no chat id, and list and cancel only that
chat's watches. A chat holds at most 5 pending watches.

| `DJANGO_ERGO` key | Default | |
| --- | --- | --- |
| `LIVE_ROLES` | `[]` (off) | roles that must all run the revision |
| `LIVE_WATCH_EVENT_SETTLE` | `False` | settle pending watches immediately when readiness/withdrawal changes make a revision live |
| `LIVE_REPORT_STALE_SECONDS` | `120` | a report older than this stops counting |
| `LIVE_WATCH_HOURS` / `LIVE_WATCH_MAX_HOURS` | `6` / `48` | default and longest watch |
| `REVISION_RESOLVER` | none: full SHAs only | `callable(text) -> full commit` |
| `REVISION_ANCESTRY` | none: exact match only | `callable(target, revision) -> True/False/None` |

Ergonaut checks watches from beat every 30 seconds (`ergonaut.check_live_watches`).
When `LIVE_WATCH_EVENT_SETTLE` is enabled, `report`, `withdraw` (only on
meaningful revision/readiness/staleness changes and with a durable delivery
route), and `ergo_notify_when_live` also settle ready watches immediately; setting
it back to `False` reverts cleanly to beat polling with no schema changes.
Without Ergonaut, have each process call `live_watch.report` every 30 seconds
and `withdraw` on exit, and call `live_watch.check_due()` every 30-60 seconds.


## Agents

A coding agent (Codex, Claude Code, omp) works on a brief for minutes to
hours, on a subscription and never an API key. An **agent manager** is
whatever can run one: the Orca plugin and the `local_shell` plugin (job
folders on this host) today; a host over ssh is next. A plugin adds managers from `agent_managers()`:

```python
from django_ergo.bots.agents import AgentCheck, AgentManager, AgentQuestion

class BoxAgents(AgentManager):
    agents = ("codex", "claude")     # empty: any
    requires_approval = True         # start, reply and stop ask first
    poll_seconds = 120
    where = "the build box"

    def start(self, ctx, spec): ...  # AgentSpec(brief, workspace, agent, model,
                                     # effort, title, tier); return a JSON handle
    def check(self, ctx, handle):    # one look, from the watcher
        return AgentCheck("running", progress="editing", questions=[
            AgentQuestion(id="q1", body="Blue or red?")])
        # or AgentCheck("done", report=...), AgentCheck("failed", error=...)
    def reply(self, ctx, handle, question_id, text): ...
    def stop(self, handle): ...      # optional
    def log(self, worker, handle): ...  # optional: full recent output

class BoxPlugin(BotPlugin):
    name = "box"
    def on_load(self): self.manager = BoxAgents()
    def agent_managers(self): return {"box": self.manager}
```

The optional `checkpoint(ctx, handle)` hook runs before question replies, so
control-plane mail can be sent before a slow reply. Keep it bounded. A pending
or uncertain reply does not suppress the following `check`; it is not evidence
that the agent has accepted the answer.

A bot with a manager has the `agents` skill, which loads the `models` skill
with it (see [Model choice for tasks](#model-choice-for-tasks)):

- `ergo_agent_start(brief, workspace, title, tier | agent/model/effort,
manager)` asks the manager to start the agent and starts a polling Worker,
  `agent:<manager>`, with the handle as its argument. With `tier`, the agent,
  model and effort come from providers.yaml's `agents` tiers. Built-in
  small/medium/large/xlarge lists are derived from listed subscription catalog models
  even without YAML tier declarations; `agents.<name>` replaces that
  name's list, and custom names are supported. Chat `tiers.<name>` overrides
  are independent. Restart Ergonaut and its bot workers after editing
  providers.yaml (see [Routing by tier](building-bots.md#routing-by-tier)).
  Routing picks only among the tier's candidates the manager runs (list
  `claude` and `codex` candidates; `omp` only for worker-only subscriptions
  such as `xai-oauth`, since Claude and OpenAI subscriptions run only on their
  native CLIs and omp candidates on them are refused), so a
  used-up subscription falls back to another one. `manager` is needed only when the
  chat has more than one.
  Without `tier` or `model` the launch uses the `medium` capability, never the
  manager's native default; a bot with no `agents.medium` derives medium
  candidates from its `claude`/`openai` subscription CLI providers. Every
  launch, pinned or not, needs a logged-in subscription with fresh usage (see
  [Subscription launch policy](subscription-launch-policy.md)). `effort` may
  match or exceed the tier's, never go below it. Forcing GPT (`agent: codex`,
  a GPT model) needs `selection_kind` (`user_pin`, `capability`,
  `continuation`) and `selection_reason`; `reuse_worker_id` returns a live
  same-task worker instead of starting another.
  Worker-only Grok subscriptions use `type: omp`, `transport: cli`,
  `account: xai-oauth` and explicit `agent: omp` / `xai-oauth/<model>`
  worker entries. They cannot list chat models or be a chat tier/default;
  the routing host must have `omp` installed. See
  [Worker-only Grok subscription](building-bots.md#worker-only-grok-subscription)
  for a proposed low-tier configuration and the limits of availability checks.
  Google Antigravity is the same shape: `type: antigravity`, `transport: cli`,
  explicit `agent: antigravity` / `antigravity/<agy model slug>` worker
  entries, run by Orca (add `antigravity` to the plugin's `agents`). It is
  admitted only with a fresh `agy-cli` login check and a fresh agy usage
  report. Ergo starts agy with its own `--model <slug>` and `--effort
  <level>` flags; the slug must be one of `bots.routing.AGY_WORKER_MODELS`,
  or the launch fails before agy runs. With no model, agy keeps its own default
  (`launch_model: "agy default"`). The receipt records `planned` argv before launch and `launched` argv after
  confirmed terminal creation, apart from `actual_model`, which stays `"unobserved"`. See [Google Antigravity (agy)](antigravity.md) for the terms and
  guardrails: it must never become a chat engine, and omp (or any other
  agent) is refused a Google, Gemini or Antigravity provider or model. If agy
never becomes ready, an unpinned launch falls back once to another
subscription, and repeated failures demote antigravity for a while: see
[when agy doesn't become ready](antigravity.md#how-ergo-invokes-agy).
- Each check (`AgentManager.check`) passes new questions to the chat once,
  as a message naming the worker and question. `ergo_agent_reply(worker_id,
question_id, answer)` queues the answer for the worker and returns without
  waiting for the manager; repeated answers to the same question are rejected,
  and so is an id the agent never asked (the error names its open question).
  The worker reports delivery errors and continues polling for the next question
  or report. `done` finishes the worker with the report as its result, which
  comes back as a message; `failed` fails it.
  If delivery is interrupted, its outcome may be unknown: the worker reports
  this and keeps waiting rather than risk delivering the same answer twice.
  An operator must check the agent before intervening.
  While an earlier reply remains uncertain, checks still observe status but defer
  surfacing and marking later questions, preserving the original question context.
  A terminal result closes queued replies as unsent rather than scheduling another
  delivery after completion; interrupted replies retain their uncertain outcome.
  Orca workers retain their chat-owned mailbox and run in the dispatch handle:
  a newer dispatch replacing the chat's current mailbox does not change an older
  worker's sender. Orca still verifies the run's current consumer; a fenced or
  missing mailbox requires durable-question reconciliation, not an automatic
  resend or rebinding. Legacy handles use the chat mailbox only for a matching
  run. If delivery times out, reconcile before any manual retry. A worker
  terminal is never used as the sender.
  A successful Orca reply reports only that the answer was queued: neither a
  transport read flag nor `delivered_at` proves that the model accepted guidance.
  For follow-up changes of direction, use `ergo_orca_instruct` and inspect
  `ergo_orca_instruction_status` from the `orca` skill. They maintain versioned
  instructions, explicit supersession, and separate worker acknowledgements
  naming the instruction and next action. See [instruction checkpoints](plugins.md#orca-instruction-checkpoints)
  for delivery limits and the cooperative urgent-stop protocol.
- Agent worker descriptions include a `dispatch_receipt`: requested and selected
  agent/model/effort, and only quota windows applicable to the selected model
  when tier routing provided them. Window names are restricted to known public
  names (`other` otherwise); arbitrary provider labels are not copied. Stale
  observations remain marked stale, and custom-router reasons stay unknown.
  Launch-effective model and billing mode remain unknown unless independently
  reported. Worker step claims
  count watcher steps, not model calls. Usage rows link observed models by worker;
  list-price estimates are not billed amounts, and unpriced rows are excluded.
  An exited question requiring `needs_new_run` is shown as “Needs new run” in
  both the collapsed transcript disclosure and expanded worker card, not as a
  successful task completion.
- `ergo_agent_stop(worker_id)`, or cancelling the worker, calls the
  manager's `stop` and cancels the worker.
- The worker card's log (`workers.log`) reads `AgentManager.log`. A check
  may also keep activity and state on the worker (`ctx.activity`,
  `ctx.state`), as Orca's does.


## Model choice for tasks

Every bot has the built-in `models` skill, loaded with `agents` and with the
browser plugin. Its `ergo_models_list(kind)` lists what this bot may hand a
sub-agent or task it starts, and what routing would pick for each tier now:

- `agent_tiers`: the `agents` tiers of providers.yaml, for `tier` on
  `ergo_agent_start` and `orca_start_worker` (local_shell jobs too).
- `model_tiers` and `models`: `auto/<tier>` and the public `provider/model`s,
  for a task that runs an Ergo model, like `ergo_browser_task(model=...)`.
- For a bot in a private pool, only that pool's members and no agent tiers.

`bots.model_choice.check(bot, model, kind)` is the one rule for a model
argument, with `kind` `agent` (a coding agent CLI) or `model` (an Ergo
engine call). It refuses a private model for any other bot, an unknown
tier or model for a `model` task, and for a bot in a private pool anything
outside its pool (and every coding agent). A bot's own tools that start
tasks call it the same way and list `models` in their skill's `requires`:

```python
from django_ergo.bots import model_choice

model = model_choice.check(ctx.bot, model, model_choice.MODEL) or "auto/small"
```

## Chats

Every user has a persistent, top-level **main** chat with each bot, plus
one non-completed chat per named entry in `chats:`, created when first opened.
Named chats add their own `instructions` to agents.md and have their own
skills and pinned files. Task-scoped threads are children of a chat, have no
chat-specific instructions, and may be auto-resolved when idle. Both keep
history, and history tools can reach the user's other sessions with the bot.
Instructions are rebuilt every turn, so edits to agents.md and bot.yaml reach
existing chats. `bot.main_session(user)` and `bot.chat_session(user, name)`
open them (`root_session` still works).

Set `retired: true` on a named chat to hide it from navigation and prevent
new schedules from targeting it, without deleting its session, files or
threads. Existing links and history still work, and
`bot.chat_session(user, name)` still opens it for integrations. Removing a
chat from bot.yaml also preserves existing sessions and their history, but
removes their chat-specific configuration; prefer retirement while code
still refers to the chat by name.

To turn an existing thread into a named chat without changing its ID, see
the [adoption and rollback commands](building-bots.md#chats-and-threads).

Ergonaut loads thread messages in bounded pages; older history and live updates
keep their existing sequence boundaries. Navigation counts incoming and outgoing
requests independently, and repeated sent-request cards reuse recipient status
within one response (not across requests). See
[request performance](ergonaut.md#request-performance) for privacy-bounded
Server-Timing and Prometheus diagnostics.

## Knowledge base folder

A `kb/` folder in the bot folder is the bot's knowledge base: Markdown
articles it can search and read (the `ergo_kb` plugin, added automatically).
The root article, `kb/index.md`, is in context on every turn, so it is the
place for what the bot should always know.

## Context functions

A tool module can also put live data into every turn's context:

```python
from django_ergo.bots import bot_context

@bot_context(title="Shopping list", weight=1.0)
def shopping_list(ctx, message: str) -> str:
    return render(tandoor(ctx).shopping_list())
```

Each function's text becomes a section of the turn's context, trimmed to
its share of `root.budget_tokens`. An empty string adds nothing, and an
exception is logged and adds nothing, so an outage in one source never
fails the turn. The current date and time is added the same way unless
`current_time: false`, and each user message then goes to the model with
a `[Sent: ...]` line in the same timezone, so the bot can tell how long
ago something was said.

Tools with `requires_approval=True` are not run. The turn ends with a
`PendingApproval` instead, and `bot.resume(session, {tool_use_id: True})`
continues it. Declined calls go back to the model as errors.

## Running a bot

```python
from django_ergo.bots.runtime import Bot

bot = Bot.load("bots/kitchen")
main = await bot.main_session(user)          # one per (bot, user)
result = await bot.ask(main, "What's for dinner?")
result.reply          # ChatReply
result.text, result.suggestions, result.approvals
await bot.resume(main, True)                 # approve what the turn is waiting on
```

Every turn is a **chat reply**: a [structured call](structured-calls.md) of
kind `chat_reply` against the session. The bot uses its tools, then answers
by calling `send_reply` with a `ChatReply`:

- `type: message`: what to tell the user, optionally with suggested
  follow-ups.
- `type: question`: something the bot needs from the user, with 2 to 4
  suggested answers. Channels show suggestions as buttons, and the user can
  still type anything.
- `status` (optional, both types): one line for thread lists, saying what
  the bot needs from the user or what it is doing now. Ergonaut shows it
  under the thread's title.
- `attachments` (optional): files to show with the reply, by id or
  filename (the chat's own files or ones shared with it). Ergonaut shows
  several images or videos as a gallery that opens into a slideshow, and
  audio and video with players.

If the model answers in plain text instead, that text is taken as a
`message` reply (no suggestions or status) and stored as a `send_reply`
call, so the user gets it without a second model call and later turns only
see replies given through the tool.

History stores each reply as readable text, with its suggestions, so later
turns and the history tools see the conversation as the user did. A tool
marked `requires_approval` pauses the turn (`result.approvals`), and
`bot.resume(session, decisions)` continues it. `ChatReply` and
`chat_reply_spec` live in `django_ergo.conversation.chat_reply` and work for
any chat session, not only bots.

### Reply updates

**Reply updates** are on by default (`ConversationSession.reply_updates`)
for new chats and existing chats upgraded by migration 0066. That migration
introduces the preference; it does not repeatedly overwrite saved choices.
Owners can turn updates off for each chat in Ergonaut thread options or with
`POST /api/sessions/{id}/reply-updates {"enabled": false}`; an explicit off
choice stays off. With updates on, the turn also gets:

- `ergo_interim_reply`, which never ends the turn. `action: "append"` posts a
  new reply; `action: "update"` revises one of the bot's replies, given its
  `reply_id` and the `revision` the bot last saw. Each call returns a receipt,
  `{"reply_id", "revision", "action"}`.
- `send_reply` fields `update_reply_id` and `update_revision`, so the final
  reply can revise a reply instead of adding one. `send_reply` still ends the
  turn exactly as before.
- Instructions that prefer updating the latest reply for progress on the same
  work, while allowing separate replies, and a context section listing the
  replies it can still update with their current revisions.

A reply's id is the tool_use id of the call that made it. The server checks
every update (`django_ergo.conversation.reply_updates`): the reply is in this
chat, written by this bot, delivered, not a question and not itself an
update, and no human message came after it (events and Ergo's notes are not
boundaries). A stale revision is refused with the current revision and text;
a concurrent update loses on a unique constraint; a replayed tool call returns
its first receipt; repeating an applied update under a new call reports
`already_applied`. Errors are JSON with a `code` (`stale`, `human_boundary`,
`foreign_author`, `question`, `is_update`, `not_found`, `not_delivered`,
`disabled`, `missing_target`, `replay_mismatch`). Each accepted revision is a
`ReplyRevision` row, and every call stays in the transcript, so history keeps
all versions. Questions are always new replies. Channels other than the web
chat (Telegram) still deliver only the turn's final reply.


The **main chat** and each named chat keep full native history, compacted
by tokens (see [compaction.md](compaction.md)), and have history tools over
every session this bot has with the user. `root.recent` and
`root.granularity` still parse but do nothing for bots;
`root.budget_tokens` sizes the per-turn context block. That block is
prepended to the current turn's user message, preserving a stable system
prompt for caching. The `orchestration` skill (loaded in main by default) has:

| Tool                  | What it does                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| --------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ergo_bot_list`       | The bots it can message, with their `description`s (also in the context block below)                                                                                                                                                                                                                                                                                                                                                                                                |
| `ergo_thread_list`    | A bot's main chat, named chats and threads with the user (default: this bot). Use `query` to find a specific thread by title, chat name or ID prefix; all words must match, and resolved threads are included by default. Without a query only active threads are listed; `include_archived` overrides that choice. Results are newest first, limited to 50 by default and at most 50; use `limit` for fewer. Read a known thread ID directly with chat history instead of listing. |
| `ergo_portfolio_status` | One read-only call for a **stored** status snapshot of the user's work across the bots this bot can message: active chats and threads, recently resolved threads, workers, pull requests and recent files. See [Portfolio status snapshot](#portfolio-status-snapshot) |
| `ergo_thread_send`    | Message a bot's `main` chat, a named chat, a thread id, or a `new` thread; returns at once. A busy thread queues the message (in order, as its next turn) instead of refusing it; optional `interrupt` replaces this chat's own running request there                                                                                                                                                                                                                               |
| `ergo_thread_forward` | Hand the user's own message (the one this turn answers) to a chat or thread, word for word with its author, time and files, plus an optional `note`. The recipient treats it as the user speaking and answers there; nothing comes back. Refused when the turn isn't answering the user                                                                                                                                                                                             |
| `ergo_thread_stop`    | Stop the running turn of a thread this bot started (or one of its own), or end its turn that waits for approval (declining those tool calls), and cancel what it queued there                                                                                                                                                                                                                                                                                                       |
| `ergo_thread_resolve` | Resolve a finished thread (this one, one of this bot's, or another bot's it started), with a one-line `summary`; refused while workers run, a request is open, an approval is pending, or its last reply asks the user something. History stays readable; direct user replies or typed same-outcome followups reopen it. `ergo_thread_archive` is a deprecated alias                                                                                                                                                     |
| `ergo_thread_tag`     | Add or remove open key-value tags (`key:value` or bare `key`) on this thread or a thread in scope, with `source="agent"` (cannot overwrite or remove `user` tags). See [Thread tags](tags.md)                                                                                                                                                                                                                                                                                                   |

List entries and successful send, forward, upward-message, stop and resolve
results include `session_id`, `title` (the bot-and-chat display label), and
`bot` for the target. Send and forward retain `thread_id` and report delivery
`status` (`sent` or `queued`, with `queue_position` when queued). List entries
retain `id` and their session `status`. Resolve and its archive alias return an
object with `status: "resolved"` and the original confirmation text in `note`;
older stored results may be plain text. A refused call that concerns a known
thread (stop or resolve refused, send to the chat itself, a nudge right after a
reply) fails with a JSON object: the reason in `error`, plus the same
`session_id`, `title` and `bot`; other failures stay plain text.

Text one agent writes for another must read as plain sentences. Some models
drop the spaces between words when they write for an agent rather than a person
("Measured openingboundaryconfirmed: deliveredVO003guestline ends14.35s"), so
`ergo_thread_send` and `ergo_message_up` messages, `ergo_thread_forward` notes,
`ergo_agent_start` briefs and `ergo_agent_reply` answers with several
run-together words are refused with a request to rewrite them
(`django_ergo.bots.plain_text`). Paths, URLs, ids, hashes, file names and
hyphenated compounds don't count.

Messages between sessions are asynchronous, like thread-to-thread
delegation in Codex (`django_ergo.bots.messaging`). `ergo_thread_send`
stores a `ThreadMessage` and returns. The recipient runs a turn of its own,
with a header identifying the sender and whether a reply is expected.
Resolved destinations require an explicit routing decision. Both
`ergo_thread_send` and `ergo_thread_forward` accept `intent`:

- `followup` reopens the existing thread for a correction or continuation of
  the same outcome. The caller must choose this explicitly; there is no topic
  classifier and the engine cannot prove that the outcome is the same.
- `new_work` creates an owned top-level task for a distinct deliverable. Set
  `thread` to the prior thread id (or `new`) and provide a stable `request_key`
  of at most 128 characters. The new task answers the user there, owns its
  worker reporting destination, and carries only a prior-thread reference;
  historical messages and approvals are not copied into its initial context.
  Normal bounded history tools can retrieve relevant context on demand.
  This mode requires default delivery options (no ask, interrupt or return mode).

For example, `ergo_thread_forward(thread="<finished-thread-id>",
intent="new_work", request_key="<stable-request-id>")` forwards the exact
current authenticated user message, author, origin and shared files. The
forward preserves approval words as text; authenticated approval remains scoped
to the individual tool call and is never transferred to the new task.
When `ergo_thread_send(intent="new_work")` runs in a turn answering an
authenticated user message, it automatically uses this same forward envelope
instead of the model-written `message`: exact user text, author, origin and
files are mandatory. In turns answering bots or events, send creates a
bot-authored task with bot attribution.

New-work destination creation and message enqueue share a transaction. A
nullable database uniqueness key on `(sender_session, request_key)` and a
sender-row lock ensure exact concurrent retries create one destination and
one message. Reusing the key with changed content, destination, title or
forward provenance is refused. This guarantee applies to `new_work` tool
requests, not to ordinary sends, arbitrary tool retries or external effects.
Existing access, privacy, private export, file and delegation-depth checks
run before destination creation and again before enqueue. Starter-only
permission to report to another bot does not grant permission to create tasks
there. A denied route never becomes a fallback route.

Without intent, bot requests/forwards to explicitly resolved work return an
actionable error. Late replies, reports, notifications and system events are
stored as attributed history without reopening it. Explicit record mode always
stays history-only. Actionable events still run on active threads; verified
workers still running on a legacy closed thread, or finishing after its known
resolution time, can reopen it so their result or question is not lost.
Direct user replies through the app or Telegram continue to reopen threads.
The same identity adapter recognizes queued legacy worker, schedule and PR
events before deciding whether a senderless delivery is a direct user reply.
Outgoing requests and resolution serialize under the sender lifecycle lock as
well as the recipient lock, acquired in session-id order. A resolved sender
must reopen before requesting more work; its final reports and replies remain
allowed. History sequence allocation uses a non-key row lock, so opposing
record deliveries serialize without blocking each other's foreign-key checks.

The `reply_mode` argument controls delivery and automatic replies:

- `auto` (the default) follows the route's existing semantics: ordinary
  requests send a reply back to the sender as a new message (`[Reply from
  ...]`), starting a turn there; report routes are one-way, as described below.
- `response` sends the recipient's reply back, even on a report route. It
  takes precedence over `ask: false`.
- `record` stores the message immediately in recipient history and marks the
  chat unread, without invoking a model or returning a reply. Use it for status
  and results needing no action. It works while the recipient is busy; it cannot
  be combined with `ask: true` or `interrupt: true`.
- `notification` is one-way: it still invokes a recipient turn, but its
  reply is not sent back to the sender.

For compatibility, `ask: true` with `auto` requests a response even on a
report route. `notification` or `record` with `ask: true` is rejected; choose `response`
when an answer is needed. Replies are never answered back, chains of delegation
stop after six hops, and a recipient that is mid-turn finishes first. A turn
that stops for approval resumes once the user decides; only response-mode turns
route their reply back. A message from a person
routes nothing back, so a bot's main chat can take delegated work without its
replies reaching Telegram.

Use `return_mode: "record"` on an ordinary `auto` request only when its eventual
answer is informational and needs no action. Its automatic answer and worker
follow-up are recorded; questions still wake the sender. The default preserves
waking replies. `THREAD_REPORTS_RECORD` may disable this opt-in. A record to a
resolved thread stays in its history and does not reopen it; inspect resolved
threads to see those records. Full history includes records once; compacted or
per-turn history receives otherwise hidden records in context. Records arriving
during tool work are deferred past outstanding tool results.

Explicit notifications also suppress automatic delivery-failure messages.
For compatibility, default one-way reports can still return a delivery failure.
Delivery goes through `DJANGO_ERGO["THREAD_MESSAGE_RUNNER"]` (Ergonaut
queues a Celery task) or a background thread. Set `orchestration: false` for
a bot that never delegates; it has no `orchestration` skill (it still
answers messages sent to it, and can message upward, below).


Browser session holders (`browser:session`) remain visible in the worker
inventory but do not count as running work. A chat with queued/running tasks
and no active model turn shows `waiting_on_worker` ("waiting on worker"), while
approval and active-turn states take precedence.

### Portfolio status snapshot

`ergo_portfolio_status(bot="", lookback_hours=72, limit=30, offset=0,
resolved_limit=10, sources=[])` is in the `orchestration` skill (main chats of
orchestrating bots load it by default), so a bot like Boundcorp Main answers
"what is going on?" in one call instead of listing and reading threads.
Implementation: `django_ergo.bots.snapshot`.

It is a **stored snapshot**: rows already in the database, read in about 25
queries however many chats there are. It never calls GitHub, another bot, a
worker's host or a model, and has no live refresh. `snapshot.mode` says
`stored_snapshot` and `snapshot.live_refresh` says `not performed`.

| Key | Content |
| --- | --- |
| `snapshot` | `mode`, `generated_at`, `lookback_hours`/`lookback_from`, the freshness note |
| `scope` | bots in scope (this bot, bots it may message that the user may use), the `bot` filter, sources |
| `threads` | main chats, named chats and open threads, newest activity first: `state` (`working`, `waiting_for_approval`, `idle`), `recorded` signals, the latest compaction `summary` and `latest_reply` (text, type, time), links (`/s/<id>`) |
| `resolved` | threads resolved within the lookback (`updated_at >= now - lookback`, so the boundary is included): who, when, the `resolved_summary` |
| `workers` | owner chat, status, progress line, last activity (a worker's own activity time when it keeps one); running first |
| `pull_requests` | the stored PR inventory (`github_pr` files of chats in scope, deduplicated by URL, with the chats that recorded it): `state`, `checks`, `checks_stored_at`, `review: "not stored"`, `mergeable: "not stored"` |
| `attachments` | recent file metadata with a download `link` only for files the caller may read |
| `coverage` | per source: `status`, `returned`, `limit`, `total`, `truncated`, `freshness` (`read_at`, `newest`, `oldest`), and `next_offset` for threads |
| `errors`, `partial` | a failing source is named (`"workers unavailable (RuntimeError)"`, never the error text); the others still return |

Rules it keeps:

- **Recorded state only.** Blockers are what is stored: a pending approval, open
  requests in and out, a reply that asks the user, a chat waiting on another
  chat's approval. Nothing is inferred, so there is no "ready to resolve" and no
  "stalled". A state that isn't stored reads `unknown` or `not stored`.
- **Freshness.** PR `state`, `checks` and `checks_stored_at` are whatever the
  last refresh (`conversation.links.refresh_pull_request`, run by the app on a
  schedule) stored; a PR that was never refreshed says `not stored`. The
  snapshot never implies a check was fetched now. Review state is not stored
  anywhere today, so it is always `not stored`.
- **Permissions.** Only the caller's user's chats, only bots the caller may
  message (private bots never appear, and a `bot` filter naming one fails with
  the same error as a missing bot). Workers and PRs appear only under chats in
  scope. A file of another chat is listed only when this bot's `attachments`
  plugin allows other sessions, and a private-export copy only in the chat it
  was exported to; no count, name or link outside that scope is returned.
- **Bounded.** Defaults and maximums: threads 30/100, resolved 10/30, workers
  20/50, PRs 20/50, files 15/40, lookback 72h/720h; summaries are clipped to 300
  characters and replies to 500. Truncation is marked in `coverage`.
- **Read-only.** Named and permanent chats are listed as they are; the call
  changes no chat, worker or file.

Limitations: ordering of active chats uses the latest structured call or
session update, not external events; the `attachments` and PR lists scan stored
rows only (a PR recorded as text but never turned into a file is absent);
links are relative to the Ergonaut host; a PR's review state and mergeability
need a future stored field.

### Budgeted turns

A thread message can carry a hard budget for the turn that answers it
(`messaging.send(..., metadata=budget.attach({}, TurnBudget(...)))`, or
`Bot.ask(..., budget=...)`). It is opt-in: a message without one runs exactly
as above. The turn runner then holds the turn to a number of model turns,
input and output tokens in total, a wall-clock deadline and a list of allowed
tools (`django_ergo.conversation.budget`); it makes no retries (its own or the
SDK's), no compaction and no model routing, never pauses for approval (a tool
that needs one is refused), and refuses worker, agent and background-task
starts and thread sends even from an allowed tool (the tool result is a
`budget_refused` error that names the action). Only the Claude and OpenAI
API engines can hold a request to a budget; a subclass has to claim that
itself, so the subscription CLIs refuse a budgeted turn before any request.
When a limit is hit the call ends `failed` with `error_category` `budget`,
the message ends `failed` with an error that says which limit, what was used
and that there is no final answer, and `call.metadata["budget"]` keeps the
numbers. A budget that can't be read, or whose start window passed while the
chat was busy, fails the message ("Not run: ...") rather than running it
unbudgeted. The realtime voice prototype is the user:
[realtime-voice.md](realtime-voice.md) has the limits table and conditional
cost estimate, not a provider-billing ceiling. Its offline native interpreter uses
same-connection GPT-Live Responses delegation and one narrow `ergo_voice_intent`
function. Only completed native arguments can become task text; display captions
and VAD are never assembled into requests. The deployed client bridge remains
unsafe for cross-turn attribution; the prototype is not containment or a rollout.
The session card distinguishes generated speech from
durable submitted/queued/answered/failed work and explicitly reports when
no background request or verified history result exists.
Voice transcripts retain individual SDK segments rather than guessing reply boundaries;
delivery uncertainty is summarized in Diagnostics, not repeated on each bubble.

Voice is an interface to its exact launch thread, not a separate orchestrator
or a global owner briefing. PR #293 (deployed `06284d4`) restores that thread's bounded
instructions, history/summary, decisions and attachment references. Startup now
also carries a bounded timestamped exact-thread work/current-session evidence
snapshot (three active workers and two recent request/result summaries);
recorded status is not liveness or model consumption. Unrelated threads remain
on-demand through the owning bot's authorized tools. Budgeted voice is restricted, and a
subscription/CLI launch thread cannot silently switch to an API model to run
delegation. The successor's **default-off** normal-thread execution policy is
separate from the priced voice lookup: exact chat, owner, bot and a reviewed
normal-task-cost approval reference are required in settings and in the durable
session grant. It uses the existing normal bot engine/tools/context and action
approval path, never voice-approved actions or globally granted tools. Accepted
normal work uses durable provider-invocation claims; an uncertain external write
is not automatically repeated. Causal thread updates retain the original voice
delegation ID, including across reconnect and after End. No live policy is enabled
by this source change; ordinary non-voice turns and budgeted-turn guards are unchanged.
The durable normal grant still requires reviewed costs. Native follow-ups require
explicit `unlimited_intentional_requests: true` and a new reviewed cost reference;
the retired `max_requests` policy is rejected, not silently widened. Four in-flight
tasks provide backpressure, not a lifetime quota. A single-request grant stays single.
Exact envelope identity/payload is committed before admission; replay returns the original receipt.
Clarification, status, continuation and reading results start no new work. Known
corrections/cancellation that cannot safely change submitted work are refused with
normal thread-control guidance. Unknown or evicted referents clarify rather than
inventing a target. Native model arguments are not action approval or semantic proof.
Only fresh sessions receive changed grants. Native PR #335 deployed November 14,
removing the fixed 90-second application cutoff: healthy calls renew a liveness
lease, while abandoned workers, true disconnects and explicit End still close voice.
Explicit standby keeps the logical session without a maximum age. Durable indexed
replay identities outlive bounded context/cache eviction; no session-total evidence
quota replaces the removed limits. Further main releases auto-promote and require
a fresh announced quiet gate; no arbitrary paid test is authorized.
Payload-free `lifecycle` events in Diagnostics distinguish provider/socket, SDK,
room, browser and application close observations, with server timing and teardown
markers. Unknown causes stay unknown; a browser `CLIENT_INITIATED` SDK reason is
not proof of a user hangup. This adds observability, not a demonstrated repair of
the November 15 premature hangup. See [close-cause diagnostics](realtime-voice.md#close-cause-diagnostics).
Handler acceptance, result persistence and an announcement claim remain distinct
from actual model execution/consumption, playback and physical hearing.
Routine queued/delivered voice updates persist as silent, task-identified context
without claiming an announcement; unchanged polling does not repeat them. Approval
waits and terminal outcomes keep their single announcement attempt. A root handoff
and its downstream task's result are distinct. This removes explicit routine-status
commentary, not native tool continuations or possible model-generated status wording.
See the [current release and capability evidence](realtime-voice-causal-review.md#current-release-reconciliation--2026-11-12)
and [acceptance gates](realtime-voice-progress.md#hosted-phone-acceptance-and-follow-ups--2026-11-12).

An optional, separately default-off **Text assistant + speech** mode instead
uses the existing OpenAI STT helper, durably identified finalized audio turns,
the same normal originating-thread bot handler, and explicitly configured
supported TTS. There is no voice LLM/interpreter in this mode, no per-turn Send,
and no inference from native captions. Mode selection is explicit before Start
and immutable during the call. Its exact owner/chat/bot STT/TTS cost consent is
separate from normal-task and native-interpreter approval; unavailable setup
denies Start without protocol fallback. Interruption stops audio, not accepted
normal work or normal action approvals.
Normal workers started by those turns retain a durable originating-message
binding through state resets and later system-authored completion notifications,
including after End; apply core migration `0051_worker_originating_message`
before running the updated source. See
[setup and pricing](realtime-voice.md#configuration-and-distinct-spending-consent).

The web entry is the originating thread's top-bar options → Voice call.
Its dedicated page keeps one app-owned connection across in-tab navigation;
End call stops voice, not submitted thread work. Progressive drafts are not
normal chat history until finalized, and displayed SDK activity is an
observation, not proof of playback or background execution.
Thread options share desktop/mobile purpose groups for conversation actions,
model/reasoning, export and worker-stopping thread resolution. Resolve warns
that reopening the thread does not resume cancelled work. The voice page keeps
conversation, observed activity, capture controls and actionable failures/
approvals visible; identifiers, transport/provider details, route configuration
and runtime events are collapsed under Diagnostics. Enable sound unlocks
playback on the existing room (not another join or microphone start) and stays
visible until the browser confirms the assistant's audio is playing.
Microphone state observes the existing capture track and publication instead of
assuming a successful enable remains live. Device changes do not automatically
capture or unmute. Recover microphone is absent from healthy/default controls;
an explicit error-only action can request capture on the same room without
resetting its deadline. The click-only existing-track probe records/uploads
nothing. Capture, publication, Silero speech, pre-send queueing
and provider transcription are separate evidence boundaries; none identifies
phone/headset hardware or proves remote receipt by itself. See
[microphone diagnostics and recovery](realtime-voice.md#microphone-input-evidence-and-explicit-recovery).

Mute/unmute and recovery exclude one another per room; End/disconnect or lost
publication ownership stops late capture. Explicit recovery can restore an
SDK-muted track without overriding intentional owner mute, and a successful
Unmute clears stale capture errors only after live publication is observed.
The owner/time-filtered `voice_audit` management
command exports sanitized session/event/call metadata in JSON/CSV inside a
PostgreSQL READ ONLY snapshot, without loading engines or dispatching tasks.
See the [all-session audit and schema](realtime-voice-audit-20261113.md).

Composer dictation is separate from voice calls: Stop finalizes into the latest
editable draft without sending or deleting selected text; Send stops recording,
awaits final transcription and uses the normal handler exactly once. Duplicate
clicks/Enter share finalization. Concurrent edits survive; failed transcription
keeps draft, recoverable audio and the send intent; Retry resumes it once.
Dictation and pending sends continue across in-app navigation, with status and
recovery controls available outside the originating chat. The originating draft
is retained until send acknowledgement; an ambiguous send failure requires
checking the conversation before retrying. Recordings remain in browser memory,
not durable storage; browser close, crash or forced page replacement can discard
them. Cancel invalidates late callbacks and pending sends.


### Message identity

Forwarded and cross-chat messages store the words separately from their
identity. `SessionMessage.role` remains the provider role (`user` for incoming
messages, including bot messages); it is not the person's identity.
`author` is an extensible JSON snapshot with `kind` (`django_user`, `bot`,
`telegram_user` or `system`), a string `ref` scoped by that kind, and
`display_name`. `provenance` records the message kind (`forwarded`, `message`,
`report` or `reply`), an `origin` snapshot (session id/label and timestamp,
plus original message id, sequence and structured-call id when available),
and, for a forward, `forwarded_by` (the sending bot's identity and chat).
Optional notes and shared files stay separate from the author's words.
Re-forwarding preserves the original author, origin and files; only the
latest forwarding chat and its note change.

Claude, OpenAI and history context generate attribution and routing
instructions from those fields at read time. The HTTP and SSE APIs instead
return the unprefixed body alongside `author` and `provenance`; the web app
shows the original author, forwarding bot, linked origin chat, original
time, note and files. `Bot.ask(..., author={...})` lets a trusted channel
identify its actual sender. Identity is attribution, not authorization:
session ownership and tool permissions are unchanged.

Migration `0034_sessionmessage_identity` adds two JSON fields with empty
defaults; it does not rewrite history or guess identities from old textual
preambles. Existing rows keep their prior rendering, while queued legacy
forwards use their existing structured `ThreadMessage` metadata when
delivered. This is groundwork, not shared-chat membership: participant
rosters, access control, invitations, identity linking and avatars are
not implemented.

Every turn of a chat with the `orchestration` skill loaded also gets a
**Bots and threads** context block (`django_ergo.bots.overview`), so it can
answer "what's going on?" without asking anyone:

- this bot and each bot it can message, with its description;
- under each, its main chat, named chats and open threads with this user:
  working, waiting for approval or idle, when it last moved, who started it,
  requests open in and out, running workers, and "blocked" when a chat it
  waits on is paused for the user's approval
  (`orchestrator.thread_status(session)`, which UIs can use too);
- the latest five messages of each chat as short snippets (the newest gets
  more room; the current chat's are in its native history);
- open pull requests of the repos in bot.yaml's `pull_requests`, from the gh
  CLI (cached five minutes), or from `DJANGO_ERGO["OPEN_PRS"]`
  (`callable(bot) -> [{repo, number, title, draft}]`) when an app keeps its
  own record of them.

It's capped at about 3k tokens: the least recently active chats lose their
snippets first, then drop out, and the block says how many it left out
(`ergo_thread_list` and the history tools still reach them). With seven bots
and nine open chats it is about 2.4k tokens.

Every bot chat also gets a short **This chat** block saying which chat it is:
"You are devbox · Main, the main chat", or for a thread "You are devbox ·
Deploy, a thread started by boundcorp · Main. Do the work here; … your final
reply goes back to it automatically" (`orchestrator.chat_identity`). Shared
agents.md instructions can then say what main does and what a thread does.

Who may message whom:

- **Upward.** Any chat may message its own bot's main chat. With
  `orchestration` on, any chat may also message its parent bot's main chat,
  named chats, or threads directly. Bots with `orchestration: false` get the
  always-loaded `ergo_message_up` tool for their own main chat and, from
  their main chat, the parent's main chat.
- **Downward** to sub-bots needs `orchestration` (on by default).
- **Sideways** to another bot, including a sibling bot, needs
  `permissions.call_bots`, except for the exact starter chat. The user's
  `permissions.users` access to the target bot is required in every case;
  superusers retain access. A chat may message any same-user chat or thread
  of an authorized bot.
- **New threads are the target's call.** `thread: "new"` needs the target
  bot's `threads.allow_create`, whether the sender is the bot itself or
  another bot; otherwise the sender messages its main chat. A thread another
  bot started records `started_by` (the sending chat), `started_by_bot` and
  `started_by_label` in its metadata; Ergonaut links back to that chat from
  the thread's header, and `ergo_thread_list` shows it.
- **Reach the exact starter.** A thread may use `ergo_thread_send` or
  `ergo_thread_forward` with the starter's bot name and the starter session
  ID as `thread`, even if the bot would otherwise be unreachable. This also
  applies to starters recorded on same-bot ancestor threads, so a nested
  thread can reach its inherited starter. The exception is for those exact
  chats, not other chats of otherwise unauthorized bots.
  Starter references must identify an existing session belonging to the
  same user and recorded bot. Forwarding still delivers the user's words
  without routing a reply back.
- **Resolving.** The orchestration skill's instructions tell every
  orchestrator when to resolve: when the work is finished (PR merged or
  closed, answer delivered, the user wrapped it up), never while it waits on
  the user, a worker, a reply or an approval, or has an open PR. A bot may
  resolve (or stop) its own threads and threads a chat of its own started on
  another bot (`orchestrator.can_resolve`); a parent can't close a sub-bot's
  self-started thread, since that could end work the sub-bot still tracks.
  The Bots and threads block marks quiet threads with nothing open as "ready
  to resolve" only where the viewing bot may resolve them; on other bots'
  threads it says "looks finished (devbox resolves it)". A refused call names
  who can resolve the thread. A thread resolves itself after its final report.
  A resolved thread keeps `resolved_by` and `resolved_summary` in its metadata
  until it reopens.
- **Reports get no reply.** A thread's message to its own main chat, a chat's
  message to its parent bot's main chat (unless the parent is also in
  `permissions.call_bots`), or a message addressed by session ID to an exact
  or inherited starter is a one-way report by default with `reply_mode:
  "auto"`. The recipient's turn starts with `[Report from …]` and its reply
  isn't sent back, so a status update doesn't cost the sender an
  acknowledgement turn. Set `reply_mode: "response"` or pass `ask: true`
  to `ergo_thread_send` when an answer is needed (or `ask: true` to
  `ergo_message_up` for its upward destinations).
- **Worker results reach the starter.** A thread often answers a request
  with "I've started a worker". When that worker finishes, the thread's reply
  to the result goes to the chat that started the thread as a report
  (`[Result of <worker>]`), unless that turn already messaged the starter.
  Workers' progress updates and questions stay in the thread.
- **Follow-ups are fine; status pings aren't.** A chat may send a thread
  several messages while its earlier request there is still open: they queue
  in order (see below), each is its own turn there, and each reply comes back
  separately, so `waiting_on` counts every open request. Nothing is refused
  because an earlier request is open. The one short-message rule left: in the
  turn that handles a chat's reply, a bot can't send that chat a short
  follow-up ("please continue", thanks): under 400 characters is refused
  unless the reply asked a question. A complete new request still goes
  through. The tool description, the reply header and the orchestration
  instructions tell bots to send follow-ups with something new in them, never
  a status ping.
- **A busy thread queues, never refuses.** A message to a thread that is
  mid-turn, waiting for approval or has earlier messages waiting is stored
  and goes out as its next turn, after the current one and in the order it
  was sent (one turn per message, so each keeps its own reply routing). The
  tool returns `status: "queued"` and the `queue_position` (1 = next); an
  idle thread returns `status: "sent"`. A queued message stays `queued` (so
  `ergo_thread_stop` cancels it) until its turn starts, and queues are sent
  on whenever the thread's turn ends, whether it completed, failed or was
  stopped. `ergo_thread_send` never interrupts the thread's turn unless
  `interrupt: true`, and that only replaces a request _this chat_ sent that
  the thread is working on right now: a turn that answers the user (their
  message, a forward of it, a schedule or a worker) or another chat is never
  stopped by a bot, and the message queues behind it (the result says
  `interrupted: false` and why). It also needs `TURN_STOPPER`. Messages the
  user types in Ergonaut keep their own path: they steer a running turn, or
  `interrupt` it, whoever started it.
- **Managing what it started.** `ergo_thread_stop` and `ergo_thread_resolve`
  (with `bot`) work on threads of other bots that a chat of this bot
  started. Stopping a turn goes through
  `DJANGO_ERGO["TURN_STOPPER"]` (`callable(session_id) -> bool`; Ergonaut
  sets its stop flag, which the turn checks at its next step, and ends a
  turn paused for approval by declining its tool calls, so the request gets
  an answer and what queued behind it goes out). Without it,
  `ergo_thread_stop` only cancels this bot's queued messages there.

Threads idle longer than `sessions.archive_after_days` (default 7) are
archived by `django_ergo.bots.archival.archive_idle_threads`, which
Ergonaut's Celery beat runs hourly; threads with a turn in progress, a
pending approval, an unanswered thread message or a running worker are left
alone. Main and named chats are never idle archived. Explicit resolution
records `resolved_at` separately from idle archival. Resolve checks pending
workers, approvals and messages while holding the same session row lock used
by enqueue and claim; worker completion and its notification commit together.
The app's Resolve button refuses pending work too; stop or finish it first.
Direct user replies and typed same-outcome followups reopen resolved work;
ordinary messages still reopen idle archives. Legacy `resolved_by` records
and the engine's known explicit user/tool archive reasons are protected as
explicit completion. Other unmarked completed records retain idle-archive
behavior; ambiguous history is not rewritten or classified from its text.
Low-level `archival.archive` without explicit resolution parameters retains
its legacy force-archive/cancel behavior for callers that need it.

`BotRegistry.discover("bots/")` loads every folder at or under `bots/` that
has a `bot.yaml`, and lets bots find each other by name. Bot folders can
nest: a bot folder inside another bot's folder is its sub-bot, and the
parent may message its sub-bots with `ergo_thread_send` (as well as
any bot in `permissions.call_bots`), and any chat with orchestration enabled
may message its parent bot's chats and threads. A thread may also reach its
exact starter as described above. Each session starts with an
`ergo_bot_list` result already in its history, built from each bot's
`description` in bot.yaml, so instructions don't need to list the bots.

A bot with `private: true` is closed to other bots: none of them, its parent
and bots that list it in `call_bots` included, can message it, list its chats,
see it in the "Bots and threads" block, open a link to one of its chats with
the history tools, or open its source files (attachments, `orca_upload`).
Ordinary outbound sends and forwards to another bot are also blocked, before
creating a recipient or interrupting it. Same-bot work and legitimate incoming
replies from a child it started remain available. Public bots' ordinary file
sharing is unchanged.

### Approved private exports

The opt-in `private_exports` plugin requires `private: true`. It is the narrow
route for releasing a reviewed brief and selected files to another bot:

```yaml
private: true
permissions:
  call_bots: [research] # explicit outward export targets, not inbound access
plugins:
  - name: private_exports
```

1. Inspect the source files and compose the exact brief to release. Call
   `ergo_private_export_prepare(destination, message, attachments)` with the
   **exact existing destination session UUID**, the exact brief text, and
   optional file references owned by the source session.
2. Preparation returns the exact arguments for `ergo_private_export`:
   `destination`, `message`, and `artifacts` containing each file's `id`,
   `sha256`, `filename`, and `media_type`. Preparation does not send anything.
3. Submit those arguments unchanged to `ergo_private_export`. The chat's
   authenticated owner must approve that exact shown pending batch (the web
   approval card or `ergonaut-remote approve` with its shown-batch arguments).
   Automatic review, a bare library `resume(True)`, and channels without
   authenticated shown-batch evidence cannot authorize exports. The reviewed
   text is the exact text sent; artifact IDs and digests bind the inspected
   source files. No hidden transcript or source history is copied.

Approval fails closed if destination or content changes, a source file mutates,
the turn is older than 15 minutes, or the approval is replayed or stale
(including a newer call or message). An approval is for one exact current
call, not general permission to export or a model's claim of user consent.

Exported files are immutable, destination-owned snapshots, readable only by
that exact destination session. They grant no access to source IDs, history,
or sibling sessions, and cannot be forwarded or shared onward, including
through Telegram, Orca, or local-shell file transfer tools. Historical share
metadata does not override private source-file isolation. The receipt records
authorization, source/destination IDs, selected artifact hashes and result IDs,
not private bodies. Limits: ten stored files, 5 MB per file, an 8000-character
brief; URL-only files are refused. Normal parent/starter routing permissions
still apply, but never waive approval. See
[Attachments](attachments.md#private-export-snapshots).

Activation requires the framework version containing the plugin and its
database migration, applying that migration, and reviewing the bot's config
and instructions. A config change alone is not activation; these repository
changes do not activate or deploy a running bot.

This is a boundary for Ergo's tools, **not a hardened execution sandbox**:
bash or custom code may still reach the host's files, clients, or database.
The bot's instructions **MUST forbid shell, client, database, and direct-file
fallbacks around export approval**. Do not use those routes to send a brief,
copy files, or otherwise bypass a rejected or unavailable export.

### Pre-seeded tool calls

A toolkit's `pre_seeds()` names tool calls that run before a session's first
model call; their results are written into the history as if the model had
made the calls. They are seeded once per session, and again on the first
turn after compaction folds the prior seeded call (window chats from
`conversation.window`, whose model calls carry only the current turn, seed
every turn). `FunctionToolkit(tools, ctx, seed=["tool_name"])` seeds
zero-argument tools. Skills are listed in the per-turn `Skills` context
section; the bots a chat can reach are in the "Bots and threads" context
block instead.

```
boundcorp/
  bot.yaml          # orchestration on
  kitchen/
    bot.yaml        # a sub-bot of boundcorp, orchestration: false
    skills/
    kb/
```

Engines are built per turn from the definition. The API key is read from
`engine.api_key_env` each time and never written to the session.

## Plugins

A plugin adds tools and context and hooks into the bot lifecycle:

```python
from django_ergo.bots.plugins import BotPlugin

class AuditPlugin(BotPlugin):
    name = "audit"

    def on_load(self): ...                            # bot constructed
    def toolkits(self, ctx): return []                # tools per session
    def context_sources(self, ctx, message): return []  # context per turn
    async def on_session_created(self, session): ...
    async def before_turn(self, session, message): ...
    async def after_turn(self, session, message, result): ...
    async def on_session_closed(self, session): ...
    async def serve(self): ...                        # long-running, e.g. a chat channel
    def worker_functions(self): return {}             # "<plugin>:<name>" workers
    def agent_managers(self): return {}               # where coding agents run (Agents)
```

Hooks may be sync or async. Every key in a plugin's `bot.yaml` entry other
than `name` is passed as `self.config`. Plugins are named by dotted path
(`module:Class`), by a short name registered in
`DJANGO_ERGO["BOT_PLUGINS"]`, or by a built-in name. `bot.serve()` runs
every plugin's `serve()` together.

## Webhooks

A plugin can serve webhooks by returning handlers from `webhooks()`:

```python
class GitHubPlugin(BotPlugin):
    name = "github"

    def webhooks(self):
        return {"push": self.on_push}

    async def on_push(self, request):
        ...                      # check the signature, then act
        return {"ok": True}     # JSON, an HttpResponse, or None for 200
```

The project mounts every plugin's webhooks with one URL pattern and tells
Ergo which bots this process serves:

```python
# urls.py
path("hooks/", include("django_ergo.bots.urls")),

# startup, e.g. AppConfig.ready()
from django_ergo.bots import webhooks
webhooks.set_registry(BotRegistry.discover("bots/"))
```

A request to `hooks/<bot>/<plugin>/<name>/` reaches that handler; anything
else is a 404. Set `DJANGO_ERGO["BOT_WEBHOOK_BASE_URL"]` to the public URL
of that mount (`https://bots.example.com/hooks`) and
`plugin.webhook_url(name)` gives the full URL to register with the outside
service. Handlers check their own secrets.

## Official plugins

Ergo's own plugins live in `django_ergo.plugins`, one module each, and bot.yaml
names them by short name. Tools that belong to one bot (like a kitchen bot's
Tandoor tools) go in that bot folder's `tools/` instead.

### observability

```yaml
- name: observability
  profiles:
    prod:
      grafana_url: http://grafana.monitoring.svc
      public_url: https://grafana.example.com
      token_env: GRAFANA_VIEWER_TOKEN
      datasources: [prometheus]
```

Read-only Grafana and Prometheus. Keys: `profiles` (name to `grafana_url`,
`public_url`, `token_env`, `token_file`, `datasources`, `mode` proxy|direct,
`prometheus_url`, `renderer`, `ownership`) and `root_only` (default false). The model
cannot supply URLs, headers, credentials or datasource uids outside `datasources`.
Direct mode accepts at most one configured datasource uid as the fixed origin's
identity. Renderer authorization fails closed for unresolved datasource references;
the allowlist is not a replacement for Grafana-side token permissions.
Tools: `ergo_grafana_search`, `ergo_grafana_dashboard`, `ergo_prom_query`,
`ergo_prom_targets`, `ergo_grafana_link`, `ergo_prom_chart` (and
`ergo_grafana_panel_render` when a profile has `renderer: true`). Charts need
`django-ergo[observability]`. See [Observability](observability.md).

### runpod

```yaml
- name: runpod
  account: gpu_jobs
  profiles: [h3_frozen]
  root_only: false
```

Provides `ergo_runpod_profiles`, `ergo_runpod_stock` (live stock for a
profile's envelope), `ergo_runpod_start`, `ergo_runpod_status` (including the
chosen offer and fallback attempts), `ergo_runpod_collect` and
`ergo_runpod_terminate`, backed by a real
`runpod:watch` Worker and a separate durable rental ledger. Only `account`,
`profiles` and `root_only` are bot-editable. `root_only` defaults to true;
false exposes tools in threads, not spending authority.

The optional resource app, server-only principal/bot/profile policy, durable
single-host rental filesystem, credential binding and independent maintenance
consumer are required. Start needs human approval, fresh maintenance and an
active allowlisted superuser. Defaults are one real/unresolved lifetime
rental, a planned $3 project cap and ≤1h absolute deadline; no replacement or
uncertain-create replay. The host's `budget_usd` sets the project cap and
`max_rental_usd` (default $3) the per-rental ceiling. Cleanup-complete
zero-create attempts, including creates refused for capacity, cost $0 and do
not consume `max_rentals`; unresolved intents still reserve a slot.
The first reviewed adapter is the frozen six-shot H3 comparison, not chapter
execution or arbitrary commands. See [native installation](runpod.md) and
[image/runtime preparation](runpod-h3.md). Bot YAML alone never enables spending.
The host profile declares a hardware envelope (`config.hardware`: ordered GPU
preferences, VRAM/RAM/vCPU/driver/compute-capability minimums, regions, stock
wait) and an hourly ceiling; none of it is bot-editable. The Worker picks the
best in-stock offer inside it at launch, falls back to the next offer when a
create is refused for capacity, and waits for stock up to the profile's deadline
(`ergo_runpod_stock` previews it; status shows the choice and attempts).
Changing GPUs, regions or caps is a policy-file edit, not a deploy; see
[offer selection](runpod.md#launch-time-offer-selection-and-stock-fallback).
Provider REST `imageName` is normalized before strict ownership checks; missing
or mismatched image evidence never authorizes deletion.
Host-only `reconciled_costs` can record an explicitly reviewed conservative cost
after confirmed terminal cleanup; it never clears real-rental admission counts or
authorizes an active/uncertain rental, replacement or top-up. The host binds
`ssh_private_key_file` to the approved public key; the Worker maintains an
authenticated per-job SSH tunnel to the loopback-only model service, bounded by
the original cutoff. Fingerprint-bound launcher failures stop work promptly.
Collection also retains authenticated launcher failure state, observed timings
and a bounded redacted model stderr tail as `launcher-failure.json`, before
provider cleanup removes access to the rental's logs.

### ergo_kb

```yaml
- name: ergo_kb
  path: kb # Markdown folder, relative to the bot folder
  # or knowledgebases: [Kitchen] (knowledgebase: Kitchen for one), or toolkit: "myapp.kb:make_toolkit"
  # owner: "42"                      # knowledgebases: pick the owner's KB when several share a name
  write: false # path KBs: the bot may save articles (ergo_kb_write)
  commit: true # ...committed and pushed when the KB is in a git checkout
  prefetch: new_session # new_session | every_turn | off
  search_tool: ergo_kb_search
  top_k: 5
```

Adds the KB tools to every session. Prefetch calls the search tool with the
user's message and puts the results in that turn's context block: on a
session's first turn by default, or every turn (useful for a root session,
which rarely starts over). Results are not stored, and a failed search never
blocks the turn. `toolkit:` accepts any factory `(ctx) -> Toolkit`, for
example one returning a `CorpusToolkit`; set `search_tool` to its search tool.

With `path`, the knowledge base is a folder of Markdown files (it may sit
next to the bot folder, as `../kb`, in the same repo). Each file is an
article titled by its first `# Heading`. The bot gets `ergo_kb_search` (keyword
search), `ergo_kb_read` and `ergo_kb_list`, and prefetch adds matching articles to the
context only when something matches. Add the `bot_management` plugin and the
bot can edit articles with `ergo_config_repo_write` and propose them with
`ergo_config_repo_publish`, which is how it keeps notes such as household preferences up
to date under your review.
With `write: true` the bot also gets `ergo_kb_write(path, content)` and keeps
its own notes: only `.md` files inside the KB folder, each write committed
and pushed to the checkout's branch at once (`commit: false` leaves it
uncommitted). Use it for things a bot should learn, like preferences; use
`bot_management` for changes you want to review.

### hindsight_memory

Add `hindsight_memory` for automatic long-term working memory alongside the
Markdown KB. It retains completed human turns asynchronously, recalls relevant
facts into the turn context, and provides recall, reflect, and explicit retain
tools. Prefetch is skipped on machine turns, recall is bot-scoped first with a
score floor, and config-only or suggestion-heavy turns are filtered before
retain (config and docs stay the source of truth). Keys: `bank`, `retain`,
`prefetch`, `top_k`, `budget`, `timeout_seconds`, `scope`, `min_score`,
`min_score_shared`, `telegram_users`, `mental_models`, `top_k_with_models`,
`pr_events` (pull request outcomes into memory).
See [Hindsight working memory](hindsight-memory.md) for configuration,
environment variables, and scope.

### pages

```yaml
- name: pages
  max_bytes: 500000
```

Lets the bot write live pages into a chat. `ergo_page_write(filename, title,
blocks | source, pin=true)` writes or rewrites a `.jhtml` page from blocks
(`heading`, `markdown`, `metric`, `table`, `chart`, `html`) or Jinja source,
and returns a text preview of the render or the error, so the bot can fix it
in the same turn. `ergo_page_get` returns a page's blocks and source,
`ergo_page_preview` renders a chat page, a bot-folder page or some source, and
`ergo_page_pin` pins or unpins any file in the chat, with an optional `title`
and `icon` (an emoji) for the pin. Loading the skill loads
`tables` too.

### bot_management

```yaml
- name: bot_management
  mode: propose_pr # or merge_main
  main_branch: main
  approve_publish: true
  watch_checks: true # message the chat when its own PR's checks pass or fail
  root_only: false # true: top-level chats only, not threads
  run: # optional: ergo_config_repo_run
    approve: true # each run waits for approval (default)
    auto_approve: [toolkit-test] # optional: these commands run without asking
    timeout: 300
    commands:
      toolkit-test: { argv: [npm, test], cwd: ficsit/toolkit }
      node: { argv: [node], cwd: ficsit/toolkit, args: true }
```

Lets the bot maintain the git repository its folder lives in, so it can
change its own instructions, config and tools, or add new bots.
`ergo_config_repo_status`, `ergo_config_repo_list`, `ergo_config_repo_read`,
`ergo_config_repo_grep` and `ergo_config_repo_diff` inspect the files.
Use `ergo_config_repo_edit` for an exact, targeted replacement in an existing
file; `ergo_config_repo_write` creates or replaces a whole file. Ranged reads
return numbered lines, and all paths can't leave the repo or touch `.git`.
Files that cannot be decoded as UTF-8 are treated as binary: reads report their
size, edits reject them, and grep identifies a named binary file or skips and
counts binary files when searching a directory, including when nothing matches.
`ergo_config_repo_discard` throws unpublished edits away.

In `merge_main` mode the bot edits the checkout it runs from, and
`ergo_config_repo_publish` commits, rebases on main and pushes. In `propose_pr` mode it
edits a draft instead: a separate git worktree of main kept inside `.git`,
so the running bots don't change until you merge. `ergo_config_repo_publish` then rebases
the changes onto the latest main, pushes a `bot/<name>/<time>-<title>` branch and opens a
pull request with `gh`; if the changes conflict with main it refuses and names the files.
A draft with no changes follows main, so work after a merge starts from the merged
version, and `ergo_config_repo_status` says when main has moved past a draft with changes.
Publishing needs approval unless `approve_publish: false`. `ergo_config_repo_pull`
fast-forwards main and `ergo_config_repo_prs` lists open pull requests. Changes take
effect when the bot is loaded again (Ergonaut reloads changed bot files on
its own, and with `ERGONAUT_BOTS_PULL_SECONDS` pulls merged changes too).
For review screens the plugin also has `draft_diff()`, `pull_requests()`,
`pull_request_diff(n)`, `merge_pull_request(n)` (squash-merge, then pull) and
`close_pull_request(n)`; Ergonaut's bot page uses them for its Changes section.

The bot can also follow its pull requests through review and CI.
`ergo_config_repo_pr_status(number)` shows any PR's state, mergeability, review
decision, each check with its link, the last lines of each failed GitHub Actions
job's log (`gh run view --log-failed`), reviews and the latest comments. The rest
only work on the bot's own open PRs, the ones on a `bot/<name>/` branch.
`ergo_config_repo_checkout_pr(number)` makes the draft that PR's branch (the draft
must have no unpublished changes), so the bot reads and edits the files as the PR
has them; `ergo_config_repo_publish` then pushes a commit to the same PR instead of
opening another (on top of anything else pushed there meanwhile), and the draft
goes back to main. `ergo_config_repo_discard` drops the PR draft without pushing.
`ergo_config_repo_close_pr(number, comment)` closes a PR the bot replaced or no
longer wants and deletes its branch; it waits for approval like publishing.

A published PR is recorded in the chat, and the host refreshes recorded PRs
(Ergonaut every minute). With `watch_checks` (on by default), when the checks of one
of the bot's own PRs finish, failing or passing, the chat gets an automated
event from `GitHub` that starts a turn. Its source identity is `system` /
`github`, with event provenance; it is not a new request or approval from
the person. The event provides the check result and repository policy:
on a failure the bot reads the logs and pushes a fix to the same PR, and
on a pass it tells the person the PR is ready for review. A passing event
does not authorize merging. It hears again only when the result changes,
such as after a fix is pushed. Existing publish approvals still apply.

With `run.commands`, `ergo_config_repo_run(command, args)` runs one of those
commands in the draft, so the bot can test code it wrote before publishing
it. Commands are argv lists (no shell) with a `cwd` in the repo; only one with
`args: true` takes the bot's arguments. They come from the live bot.yaml, not
the draft. A run gets a bare environment (`PATH`, `HOME`, `LANG`, `CI=1`, none
of the server's secrets), stdin closed, the timeout and trimmed output with the
exit code. It still runs draft code as the user Ergonaut runs as, so each run
waits for approval unless `approve: false`.

`run.auto_approve` lists command names that run without asking even with
`approve: true`, such as a linter or the test suite; any other command still
waits for approval. It is read from the live bot.yaml only (no tool argument
can add to it), names must be configured commands, and leaving it out keeps
every run asking. A listed command with `args: true` runs with whatever
arguments the bot passes, so list one only when its arguments can't do more
than the draft code it already runs.

### orca

```yaml
- name: orca
  environment: devhost # every call is pinned to this Orca environment
  executable: orca-ide # default: orca-ide if installed, else orca
  files_host: devhost # SSH host holding worktrees; "" means local
  max_attach_bytes: 20000000 # largest worktree file orca_attach brings into a chat
  max_upload_bytes: 200000000 # largest chat file orca_upload copies to a worktree (streamed)
  usage_minutes: 10 # minimum minutes between agent session scans
  approve_changes: true
  root_only: true
```

Lets the bot run the Orca CLI on its host to manage worktrees, terminals and
supervised workers. `orca_read` runs inventory commands with no approval
(`status`, `worktree ps|list|show`, `terminal list|read|show`, `repo
list|show`, `orchestration run-list|worker-list|worker-read|worker-show`,
`search`, `skills get`, anything with `--help`). `orca_run` runs everything
else, such as `worktree create`, `terminal send` or `orchestration
worker-stop`, and waits for approval unless `approve_changes: false`. It
refuses `orchestration worker-start`: workers start only through
`orca_start_worker` or `ergo_agent_start`, which watch them and bring their
report back to the chat. When the chat's saved mailbox terminal is gone or
lost its pane after an Orca restart, they make a new one and retry once.
Arguments are an argv list, never a shell string, and `--json` is added for
the bot. With `environment` set, the bot can't point a call elsewhere.
It is also the `orca` agent manager (see [Agents](#agents)): `agents`
(default `[codex, claude, omp]`) lists what `ergo_agent_start` may start, and
loading the `orca` skill loads `agents` with it.

#### Scoped coding admission

For bots that need supervised coding without an Orca administration console:

```yaml
- name: orca
  environment: devhost
  files_host: devhost
  scoped_repositories: {app: "name:app"}
  approve_changes: true
  root_only: false
```

`scoped_repositories` is a nonempty trusted alias-to-Orca-repository mapping.
`ergo_agent_start(brief, workspace="app", tier="medium", manager="orca", title=...)`
creates a new worktree from the repository's `origin/main`, skips setup hooks,
and verifies a clean checkout at that ref before launching. Existing worktrees,
paths and external repository selectors are rejected, including through the
generic agent tool. The repository ref must already exist; admission does not
fetch or install anything. Failed launches retain the created worktree and
report its selector/path for operator review; no automatic destructive cleanup.

Scoped mode exposes **no** raw Orca tools (inventory, terminal, mutation,
upload, attachment or screenshot). It cannot be configured alongside `bash` or
`local_shell`. It runs only `omp`, pinning every chat role to the selected model.
The shared `agents` skill provides launch/reply/stop; load `workers` for chat-owned
`ergo_worker_list`/`ergo_worker_cancel` status/cancellation tools. Loading the
scoped `orca` skill loads both. Questions,
answers and completion use the existing durable watcher. Worker status/logs in
Ergonaut remain session-owned; a launch grants no access to another chat's jobs.
Optional source-message and prior-worker references preserve provenance without
granting permission or stopping work; see [instruction checkpoints](plugins.md#orca-instruction-checkpoints).

Routing uses the normal tier subscription-pace scorer, filtered before selection.
Only anthropic, openai, openai-codex and xai-oauth coding identities qualify
(scoped runners don't run `antigravity`);
OpenAI CLI subscriptions use the `openai-codex` selector. Explicit models require
canonical `provider/model` selectors. Both explicit and tier candidates must be
listed, enabled, priced public **chat** models in the execution host's local
omp catalog and the deployment's configured chat-model allowlist (worker-only
subscriptions use the catalog). Missing metadata fails closed. The host must
have an active OAuth credential for the provider, with no enabled non-OAuth
credential or corresponding API-key environment variable; there is no paid API
fallback. No supplied model/tier defaults to `medium`. Invalid explicit arguments
are rejected even when a tier would otherwise replace them.

Deploy this runtime **before** enabling the config: older runtimes do not
recognize the scoped option. Verify the live tool surface before claiming access.
The files host needs Python 3, Git, omp and its existing read-only `models.db` and
OAuth credential registry; admission reads credential kinds/disabled flags only,
never credential payloads. It does not provision credentials or install tools.

This is a **launch boundary, not a shell/credential/network sandbox**. Agents still
run as the execution-host user and can execute code with that user's permissions.
Model roles and admission do not prevent later agent-initiated model/config
changes, shell commands, network spending or host access; use separate OS-level
controls if those require hard enforcement. Scope/PR-only/no-merge, deployment,
installation, save-write and spending restrictions must remain in the brief and
operator review. Launch approval (including `approve_changes: false`) grants no
downstream approval bypass. Request compact reports with changed paths, tests,
sample provenance, limitations and a reviewable PR URL, not huge transcripts.

### local_shell

```yaml
- name: local_shell
  root: ~/agent-jobs/ads # each job is <root>/<workspace>
  template: ~/kits/creative # optional: copied into each new job folder
  agents: [claude, codex]
  executables: { claude: claude-subscription } # default: the agent's name
  command_prefix: [] # e.g. [sudo, -n, -u, agentrunner] or a bwrap sandbox
  allowed_tools: [Read, Write, Edit, Glob, Grep, Bash]
  disallowed_tools: []
  permission_mode: dontAsk # Claude Code: anything not allowed is refused
  codex_sandbox: workspace-write
  codex_network_access: true # false disables networking in workspace-write
  max_turns: 100
  pass_env: [PATH, HOME, LANG, LC_ALL, TZ, USER]
  secrets: [HIGGSFIELD_API_KEY] # bot secrets every job gets
  timeout_minutes: 60
  max_concurrent: 2
  approve: true
  root_only: false
  poll_seconds: 30
```

The `local` agent manager (see [Agents](#agents)): `ergo_agent_start` with a
job name as `workspace` makes `<root>/<name>/` (copying `template` the first
time, without symlinks), writes the brief to `brief.md` and runs the agent
there headless (`claude -p --output-format stream-json`, or `codex exec
--json`). A small supervisor runs it detached in its own process group and
keeps the transcript, a heartbeat and the exit status in `<job>/.ergo/`, so a
worker in another process or pod that shares the folder can watch it. A run
whose heartbeat stops (its pod restarted) fails the worker. The agent and
everything it starts get the highest OOM score, so a job that runs its pod out
of memory is killed instead of the Ergonaut process that launched it, and the
worker fails saying so. A final message
that starts `NEEDS_INPUT:` reaches the chat as a question; `ergo_agent_reply`
resumes the same Claude session with the answer. An exited Codex run cannot be
resumed: its worker finishes with `needs_new_run` and retains the question and
outputs. Replies are rejected immediately. If authorized, start a new run
explicitly with the answer, existing artifacts and constraints in the brief;
no successor is started automatically. A worker follows the
run it started and the runs that answered its questions; once another
`ergo_agent_start` begins a fresh run in the same folder, the older worker
closes (done, or failed if its run never finished) and stops repeating the
newer run's questions. Before every run,
including a resumed one, the job's copy of the template is brought up to
date: files it lacks are copied in, and files still exactly as the template
gave them (hashes in `.ergo/template.json`) get the template's new version;
files the job changed are never overwritten. So a job made before a kit fix
or a new helper still gets it. The report lists the
files the run made or changed, with sizes and SHA-256 hashes.

Each job's token counts go to Costs and the chat's usage chart, for Claude
Code and Codex alike: every 5 minutes while a run is going and again when it
ends. They now come only from explicitly owned run transcripts: Claude Code's
`result` events (`modelUsage` per model) or assistant messages while running,
and Codex's `turn.completed` usage. Native session files matched by job folder
are not used, because another worker or resumed session may share that cwd.
A handle must name its starting run; legacy handles without one record no new
usage. A later fresh run in the same folder is excluded. The versioned
`AgentUsage.source=local_shell_run_v1` marks this collection boundary, with a
durable thread FK even after worker deletion. The thread history never adds
native events or legacy aggregates to these totals, and labels agent history
incomplete; hourly/daily placement is approximate. Existing older rows are not
automatically converted. `ergonaut manage agent_usage [--dry-run] [--session <id>]`
can explicitly reread surviving owned-run transcripts for missed workers.

Local Codex jobs default to the `workspace-write` sandbox with network
access enabled globally, without changing the CLI's home configuration.
Set `codex_network_access: false` to disable network access in that sandbox.
`codex_sandbox` still selects the sandbox; this setting does not affect Claude
or grant writes outside the workspace.

The agent's environment is rebuilt from `pass_env` plus `secrets`; variables
that would move an agent CLI onto API billing (`ANTHROPIC_API_KEY`,
`OPENAI_API_KEY` and the like) are never passed, and listing one in `secrets`
is an error. The bot's other secrets never reach it. A listed secret that
isn't set in the process launching the run is left out, and
`ergo_agent_start` (as `warnings`) or the reply's result says which ones.
The Ergonaut release image also installs its pinned PyYAML version for the base
`/usr/local/bin/python3`, so job shells that select that interpreter can parse
YAML without relying on the application's virtualenv.
Processes read their environment when they start, so after adding a key to a
deployment's secret, restart every process that runs tools and workers, not
just one of them. Job runs live in the process that launched them, so a
restart ends them: `ergonaut manage wait_idle` (and the upgrader) wait for
running `local_shell` jobs even with `--ignore-workers` /
`ERGONAUT_UPGRADE_WAIT_FOR_WORKERS=0`. Runs time out after
`timeout_minutes` and at most `max_concurrent` jobs run under `root`.
`local_shell_jobs` lists the newest 30 jobs (`limit=0` for all), `local_shell_upload` copies chat files into a
job folder and `local_shell_attach` copies a job's file into the chat
(paths stay inside the job, `.ergo/` and secret-looking names are refused);
none of them asks first.
Use `local_shell_upload(job="render", files=["<shared-id>"], session_id="<source-session-id>")`
for a file explicitly shared with this chat. The ID alone also works; the
optional `session_id` restricts every file to that source. Filenames resolve
only in the current chat. Shared files stay in their source session and require
the attachments plugin with `other_sessions: true` and the same session owner;
unshared cross-session IDs are rejected, including an ID only quoted in a
message's text. A chat that received a share can pass it on: give its ID to
`ergo_thread_send` (or `ergo_message_up`) `attachments`, and the next chat can open
or upload it in turn.


### kubectl

```yaml
- name: kubectl
  clusters:
    cluster-name:
      kubeconfig: /mounted/kubeconfig
      namespace: default # optional default for calls without -n/--namespace
  approve: true # required; every kubectl_run call waits for approval
  timeout: 120
  root_only: true
```

Runs the `kubectl` binary only against named clusters configured in the bot
file. `kubectl_read(cluster, args)` needs no approval, but permits only
`get`, `describe`, `logs`, `top`, `events`, `explain`, `api-resources`,
`version`, and `auth can-i`; aliases and packed shell-style arguments are not
accepted. Every `kubectl_run(cluster, args)` call needs individual approval;
`approve: false` is rejected. Before approval, `apply`, `patch`, `delete`,
`scale`, `rollout`, `label`, `annotate`, and `create` first run against the
selected cluster with `--dry-run=server`; `apply` and `patch` also run
`kubectl diff`. The approval request shows bounded, redacted output. `exec`
and `rollout restart`, `undo`, or `status` explicitly state that their preview
is skipped because Kubernetes has no safe cluster-state preview for them.
Arguments are always an argv list. The plugin pins the selected cluster's
kubeconfig and rejects flags that could change the kubeconfig, context, cluster,
server (including the short `-s`), proxy, TLS server name or identity. It redacts structured `data`, `stringData`, and credential-shaped
output (including env-style names such as `DB_PASSWORD=`) and refuses `get secret` custom formats, so Secret values are never
returned.

### bash

```yaml
- name: bash
  cwd: ~ # working directory
  approve: true # every command waits for approval (review: see below; false: none)
  timeout: 120
  root_only: true
```

Gives the bot `ergo_bash_run(command, cwd?)`, which runs `bash -lc` on the
host as the user Ergonaut runs as. Output is stdout and stderr with the exit
code, trimmed to its start and end when long. It is the whole machine, so
keep `approve: true` unless you trust the bot with it.

#### Reviewed approval

`approve: review` keeps approval for every command except routine reads the
user clearly asked for, which a reviewer model lets through:

```yaml
- name: bash
  approve: review
  reviewer: # optional; these are the defaults except ssh_hosts
    model: auto/small # a providers.yaml model or auto/<tier>, picked by routing
    ssh_hosts: [rigel] # ssh aliases whose remote commands may be reviewed (default none)
    timeout: 45 # seconds; a slower review waits for the user
```

A command runs without asking only when all of this holds; anything else,
including any error, a timeout, an unreadable verdict or a missing model,
waits for the user's approval exactly as with `approve: true`:

- **Plain read-only shell.** Programs that only read (`ls`, `cat`, `head`,
  `tail`, `find`, `grep`, `stat`, `file`, `du`, `wc`, `sort`, `diff`, `cd`,
  ...), joined by `;`, `&&`, `||` or `|`, with output only discarded
  (`2>/dev/null`, `2>&1`), or `ssh <host> '<command>'` to a listed host whose
  remote command passes the same check. `$`, backticks, `$()`, `<`,
  heredocs, other redirections, subshells, escapes, interpreters, nested
  ssh, options that write or recurse (`sort -o`, `find -exec`/`-delete`,
  `grep -r`), globs in file reads, and paths that look like credentials
  (`.ssh`, `.env`, `/proc`, keys, tokens, shell history, ...) never pass.
- **The user's own words, this turn.** Every user message of the current
  turn is the chat owner's: sent from a signed-in Ergonaut browser session
  (not an API key) by an active admin, or such a message forwarded word for
  word with `ergo_thread_forward` that no newer message in its chat has
  superseded. A turn another bot, a worker, a schedule, an API key, voice or
  Telegram started or steered has no authorization, and an earlier turn's
  never carries over. Bot messages, tool output, file contents and
  forwarding notes never reach the reviewer, so they can't grant anything.
- **No secrets in the command.** A command or cwd that redaction would
  change (a token, `password=...`, a credential in a URL) waits.
- **The reviewer allows it.** The model sees the exact command, cwd, where it
  runs and those messages (secrets redacted), and must answer
  `{"decision": "allow"}` for a read that fits the request; it's told to
  escalate anything that writes, touches credentials, goes beyond the
  request or is unclear. The call is tool-less; a bot in a private pool has
  no reviewer.
- **Nothing changed meanwhile.** A message or stop that arrives during the
  review, or before the command starts, means the request changed: the
  command and the rest of that step's tool calls get a "Not run" result,
  then the message goes in and the model decides again.

Each call is reviewed on its own (no decision is cached) and every decision
is recorded in the turn's `StructuredCall.metadata["bash_reviews"]`:
decision, reason, model, a keyed hash of the command, the command and cwd
with secrets redacted, the tool call, turn and message ids, and how long it
took. The log line (`django_ergo.plugins.bash_review`) leaves out the command.

Accepted residual risks (Lee, 2026-11-13):

- Secret screening of the messages sent to the reviewer is best-effort:
  known token formats, private keys, `.env`-style and `password=`
  assignments, credentials in URLs, high-entropy strings and values of secret
  environment variables are redacted. A secret in no recognizable form can
  reach the reviewer model.
- Reads are approved by path. Nothing binds the reviewed path to the file
  the shell opens, locally or over ssh (`ssh rigel cat <path>`): a symlink
  can make the command read a different file than the one reviewed.

This is not a sandbox: Bash still runs as the Ergonaut OS user with a
scrubbed environment and login-shell startup files. Rollback: set
`approve: true` again.

### web_search

```yaml
- name: web_search
  backend: auto # auto, brave, claude_code or anthropic
  brave_api_key_env: BRAVE_API_KEY
  anthropic_api_key_env: ANTHROPIC_API_KEY
  model: "" # claude_code: haiku; anthropic: claude-haiku-5-5
  count: 8 # results per search
  timeout: 90 # seconds per search or fetch
  max_page_chars: 20000 # ergo_web_fetch trims pages to this
```

Gives the bot `ergo_web_search(query, count?)`, which returns the top results
as markdown links with snippets, and `ergo_web_fetch(url)`, which reads a page
as text. The tools are the same whichever engine a chat is routed to; the
backend decides where a search runs:

- `brave`: the Brave Search API, with the key in `brave_api_key_env`.
- `claude_code`: a short `claude -p` call that may only use Claude Code's
  WebSearch tool, on the host's subscription login (the one the Claude Code
  engine uses). No API cost, one small model call per search.
- `anthropic`: one Messages API call with Anthropic's server-side web search
  tool, billed per search on `anthropic_api_key_env`.
- `auto` (the default): `brave` when its key is set, else `claude_code` when
  the `claude` CLI is installed, else `anthropic` when its key is set.

`ergo_web_fetch` is a plain GET from the Ergonaut host and only reaches
public addresses: localhost, the private network and cloud metadata are
refused, also through a redirect. Use the `browser` plugin for pages behind a
sign-in or that block datacenter IPs. Add the `web_search` skill to the chats
that should search, or let the bot load it when it needs to.

### browser

```yaml
- name: browser
  cdp_url: http://127.0.0.1:9222 # Chrome's --remote-debugging-port, as ssh_host sees it
  ssh_host: rigel # optional: reach cdp_url through an ssh master on this host
  takeover: the Chrome window on rigel # where a person signs in for the bot
  sessions: true # browser tools need an approved ergo_browser_start
  idle_minutes: 30 # a session with no browser calls this long ends
  poll_seconds: 120 # how often the session worker checks Chrome
  launch_command: "" # run over ssh_host at start when Chrome doesn't answer
  approve_actions: false # clicks, typing and key presses also wait for approval
  root_only: true
  timeout: 30 # seconds per browser call
  max_snapshot_chars: 20000
  driver_model: auto/small # the model ergo_browser_task drives the browser with
  driver_steps: 30 # its tool calls per task, at most
```

Attaches to a running Chrome over CDP with Playwright (the `browser`
extra). `ergo_browser_start` always waits for approval and opens one
browser session for the bot, shown as a `browser:session` worker that
checks Chrome and ends after `idle_minutes` without a browser call;
`ergo_browser_stop` ends it and closes the tabs it opened. While a session
is open the bot has `ergo_browser_tabs`, `ergo_browser_open`,
`ergo_browser_snapshot`, `ergo_browser_screenshot`, `ergo_browser_wait`
(wait while the user signs in), and `ergo_browser_click`,
`ergo_browser_type` and `ergo_browser_press`, which also wait for approval
with `approve_actions: true`, as do `ergo_browser_batch` (several steps in
one call, one snapshot at the end) and `ergo_browser_task` (a goal handed
to `driver_model`, which drives the other tools in its own loop in a
`browser:task` worker and reports back in the chat; its `model` argument
picks another driver for one task). Public browser tasks route only to
available CLI subscriptions, using the tier's normal quota rules; an API
provider model name resolves to the same model on a CLI subscription, or
fails if none is safe. A private-pool bot's browser uses the chat's exact
private model, not a different pool member. Actions refuse to run in a tab the user has taken over (navigated
since the bot last looked, or scrolled, clicked or typed in between 3 of
the bot's calls within 5 minutes). With `sessions: false`
there are no start and stop tools and the browser tools always work.
Snapshots are accessibility trees whose refs (`e12`) the actions take; a
Playwright selector works too. The bot is told to hand sign-ins, two-factor
codes and captchas to the user in `takeover`. With `ssh_host`, calls go
through an ssh ControlMaster forwarding a local port, one per host or pod.
Setting up Chrome and SSH: [Browser control](browser.md).

### attachments

```yaml
- name: attachments
  max_bytes: 5000000 # largest file the bot may write
  # Optional, off by default; absolute artifact roots on configured SSH aliases.
  import_roots: {rigel: /home/linked/artifacts}
  # Optional: directories inside a host's root whose files import without asking.
  import_auto_approve: {rigel: [/home/linked/artifacts/renders]}
  max_look_bytes: 20000000 # largest file ergo_attachments_look sends to the model
  other_sessions: true # may read files in the user's other sessions
  video_model: gemini-flash-latest # watches videos for ergo_attachments_look
  gemini_api_key_env: GEMINI_API_KEY
  max_video_bytes: 2000000000 # largest video sent to Gemini
```

Files in a chat session are `ConversationAttachment` rows: sent with a
message, uploaded to the session (Ergonaut's Files panel), or written by the
bot (`source` says which; session files have no `message_sequence`). The bot
gets `ergo_attachments_list`, `ergo_attachments_read`,
`ergo_attachments_create` and `ergo_attachments_update`, plus guarded
`ergo_attachments_edit` and `ergo_attachments_append` (see
[attachments](attachments.md)). It writes text
files only in its own session, reads files in the same user's other
sessions, and sees the session's file list in every turn's context.
`ergo_attachments_read` supports inclusive line ranges, with a 50,000-character
text budget and a version/hash marker. Ranges require a file no larger than the
plugin's `max_bytes`; larger uploads retain the existing bounded preview.
When `import_roots` is configured, `ergo_attachments_import(host, path)` asks
for approval, then copies one file from the configured absolute root on the
named SSH host (`local` means this host) into this chat. It rejects paths
outside the root, secret-looking filenames, oversized files and malformed
common image/PDF formats. The original is unchanged; only metadata, not file
bytes or base64, is returned to the bot. Imported files are visible in the
chat and downloadable. The source host needs Python 3 and a POSIX filesystem
with `O_NOFOLLOW`. Imports reject symlinks in any path component, including
the configured root and its ancestors, and reject non-normalized paths.
Grant roots narrowly: the host account's file access is not an OS sandbox,
and a source file can change between approval and reading.
`import_auto_approve` maps a host to directories (a string or a list), each a
normalized absolute path inside that host's import root; a file under one of
them is imported without asking. The path must be normalized (no `..`, `.` or
`//`) and strictly inside the directory; the import still refuses symlinks in
every component, so a link in the directory can't reach a file outside it, and
an automatically approved import re-checks the path it read. Anything else
still asks. Leaving it out keeps every import asking.
`ergo_attachments_look(attachment_id, question)` lets it see an image or PDF.
An image comes back in the tool result, so the bot looks at it itself. A PDF
or other file goes to the bot's own model as an attachment in a separate call
(kind `attachment_look`) that answers the question. A video goes to
Gemini, which watches it with its sound (optionally only from
`start_seconds` to `end_seconds`) and answers; it needs `GEMINI_API_KEY`.
`ergo_attachments_frames(attachment_id, count | times)` takes up to 8 still
frames with ffmpeg (one low-memory run per frame) that the bot sees itself
and that are saved in the chat. See [Attachments: Video](attachments.md#video).
Files the model can't see at all (an archive) are refused with a note to
process them elsewhere first. Files sent with a
message (Ergonaut's 📎 button or a pasted image) reach the model natively.
Only the latest two images stay in what's sent to the model (plus those the
bot's newest round of tool calls just returned); older ones
become `[image omitted: name (id=...)]`, and the bot can look again by id.
`ergo_attachments_archive` clears old files out of the bot's working set
(by id, or `all_files` with optional `older_than_days` / `keep_latest`);
`ergo_attachments_unarchive` brings them back. See
[attachments.md](attachments.md#archiving-session-files).

### service_intake

```yaml
- name: service_intake
  issuers:
    storytime-studio:
      transport: direct_tls
      auth: {key_id: storytime-studio:3f9a1c0d2b7e}   # or cert_fingerprint: "sha256:<64 hex>"
      projects:
        slopdrama: {humans: [747077773], outbox_room: qa}
```

Authenticated external service submissions on behalf of a configured
telegram user (requires the telegram plugin's `users` and `policy`). Keys:
`issuers` (id to `transport`, `auth` with a `key_id` or `cert_fingerprint`
reference, never a token, and `projects` with optional `humans` and
`outbox_room`). Each submission is an append-only `ExternalServiceRequest`
and one restricted, policy-reviewed, free-only turn in a dedicated session;
approvals go to the bot's super_admin Telegram route; results go to the
outbox and, only with `outbox_room`, that room. Adds no tools. See
[service-intake.md](service-intake.md).

### telegram

```yaml
- name: telegram
  token_env: KITCHEN_TELEGRAM_TOKEN
  users: { 123456789: lee } # Telegram user or chat id -> Django username
  respond_to:
    users: all # all, or Telegram ids and @usernames (default: those in users)
    messages:
      all # all, private (1:1 chats only), or mentions (in groups,
      # only @mentions of the bot and replies to it)
  target_thread: Telegram # every chat goes into one shared thread with this title
  passive_group_chats: [-100123] # optional group/supergroup chat IDs to capture as context
  owner: lee # the thread's owner, a username or email (default: the first admin)
  replies:
    auto # auto: answers go back to the chat; tool: the bot sends
    # with ergo_telegram_message
  photo_batch_wait: 0 # seconds to gather photos sent one at a time (0 = off)
  album_wait: 1.5 # seconds to collect an album's photos
  mode: auto # webhook, polling, or auto
  secret_env: KITCHEN_TELEGRAM_SECRET # optional webhook secret
  notify_delegations: true # pass delegated replies in the main chat on to Telegram
  history_redirect: "" # optional: told to restricted (non-super_admin) actors when
  # ergo_chat_history_* cannot open another chat, e.g. which bot tool to use instead
  # Multi-room permanent sessions & plain-text role policy (optional; see
  # docs/telegram-room-policy-contract.md for full schema and envelopes):
  # rooms:
  #   admin: {chat_id: -1001, legacy_chat_ids: [-1], session_id: "<uuid>", passive_capture: true, respond_to: {roles: [super_admin, owner, writer], messages: tags}}
  #   qa:    {chat_id: -1002, legacy_chat_ids: [-2], title: "Telegram: QA", passive_capture: true, respond_to: {roles: [super_admin, owner, writer], messages: tags}}
  # policy:
  #   version: "2026-12-07.1"
  #   reviewer: {model: auto/small, timeout: 30}
  #   roles: {super_admin: "...", owner: "...", writer: "..."}
```

For multi-room permanent session routing, immutable `telegram_actor` / `telegram_reply_target` envelopes, deterministic non-`super_admin` isolation, and versioned plain-text policy review (`django_ergo.bots.policy_review`), see [Telegram room & policy contract](telegram-room-policy-contract.md).

In `auto` mode Telegram uses a webhook when `BOT_WEBHOOK_BASE_URL` is set:
`bot.serve()` registers it and returns, and updates arrive at
`hooks/<bot>/telegram/update/` with Telegram's secret-token header. Without
a public URL it long-polls.

Polling first deletes any existing Telegram webhook. Transient network errors,
HTTP 408, 429 and 5xx retry indefinitely with delays doubling from one second
to a maximum of 60 seconds (an HTTP 429 `retry_after` or `Retry-After` raises
the wait to that value, capped at 300 seconds); polling starts only after
deletion succeeds. An unsupported `api_base` is a permanent configuration error.
Other failures, including authorization and configuration errors, disable
this Telegram poller and are logged without exception details or token-bearing
URLs; other plugins and bots continue. Correct the cause and restart the bot
runner to retry a permanent failure. A running process is therefore not proof
that every Telegram poller started. Cancellation interrupts the async wait;
an in-flight standard-library HTTP request runs in a thread and can remain
until its 60-second request timeout.

**Outages.** Each update is saved (as a `BotJob`, target `plugin:telegram`)
before Telegram is told it arrived: a webhook answers 500, and polling keeps
its offset, when the database can't take it, so Telegram sends it again.
A saved update the database failed on **before execution** is replayed after
two minutes (up to three tries); startup also queues recent updates the
process died before starting. A database failure after execution starts
does not automatically repeat tools. Other failures tell the chat that
handling failed. Dead database connections are dropped after a failure,
so a Postgres failover doesn't wedge the poller.

Polling and webhooks acknowledge button taps as soon as their updates are
saved, independently of turn execution. Messages run through a FIFO worker
per chat (one shared queue when `target_thread` is set), including album
collection, media downloads and turn-lock waits. Without `target_thread`,
an approval from another person in a group can bypass messages waiting on
an unrelated person's session; authorization is unchanged, same-person
messages and taps keep their order, and turns still take the session lock.
Idle queues are removed and worker failures are logged.

**Deployment boundary.** The intake FIFO is process-local, not a distributed
ordering guarantee. Durable acceptance uses check-then-insert deduplication;
concurrent webhook workers can race when accepting the same update. A single
polling process for a bot avoids those concurrent intake paths, provided no
second poller or webhook consumer handles that bot (including during rollouts).
Session locks do not turn multiple intake queues into one globally ordered
queue. Do not infer cross-worker ordering or exactly-once delivery from the
FIFO or replay behavior.

Ergonaut waits for a busy session with asynchronous polling and serialized,
nonblocking lock probes, not blocked executor threads or shared worker
slots. Busy sessions and long Telegram turns therefore do not prevent
unlocked chats, other bots, or unrelated approval decisions from running.
Intake and lock release retain executor capacity.

Every source job stays `pending` while queued, collecting an album or photo
batch, preparing media, or waiting for the host's turn lock. An album is
rebuilt from its saved `media_group_id` and chat on restart. All collected
source jobs are claimed as `in_progress` in one database transaction under
the session lock immediately before execution; competing replay processes
cannot run the same claimed sources again. The grouped turn delivers its
result and marks all sources `completed` before releasing that lock.
`photo_batch_wait` collections also stay inside the FIFO and retain their
source jobs until completion.

A crash before the claim leaves replayable jobs; a crash inside the claim
transaction rolls all claims back. A crash **after** the claim has an
uncertain outcome: some tools may already have run. Recovery waits for the
same session lock (so a live replica can finish), warns the Telegram chat
that execution was interrupted and must be checked, and marks the stranded
jobs `failed` without rerunning tools. A failed warning remains retryable;
a crash between warning and status update can repeat the warning, not the
tools. Approval decisions additionally retain their atomic resume claim,
so a double tap cannot execute an approved tool twice.

Polling advances its offset only after durable acceptance.
`await plugin.drain()` waits for saved updates to finish when using the
plugin directly. No migration or new configuration is required.

**Where messages go.** Without `target_thread`, each message's sender is
looked up in `users`, then its chat, so in a shared group chat each person
talks to the bot as themselves (in their own main chat) and the reply goes
back to the group; anyone else is ignored. With `target_thread`, every
message goes into one thread under the owner's main chat, whoever sent it,
so the household shares one conversation that also shows in the app. The
thread loads the main chat's skills and the `telegram` skill from the
start, and an archived thread comes back with the next message.
`respond_to: {users: all}` needs a `target_thread`.

**Who and what it answers.** `respond_to.users` is `all`, or a list of
Telegram user or chat ids and `@usernames`; by default it is whoever
`users` lists. `respond_to.messages` is `all`, `private` (1:1 chats only),
or `mentions`: in a group only messages that @mention the bot or reply to
it get a turn. `tags` is stricter: only an explicit @mention of the bot
starts a group turn; a reply alone does not. In all modes 1:1 chats always
pass the message filter (sender authorization still applies).

**Passive group context.** `passive_group_chats` is an opt-in list of
explicit Telegram group or supergroup chat IDs and requires `target_thread`.
For Storytime (`@storytime69bot`), use the actual numeric sender and group IDs:

```yaml
plugins:
  - name: telegram
    token_env: STORYTIME_TELEGRAM_TOKEN
    users: {LEE_TELEGRAM_ID: lee}
    owner: lee
    target_thread: Telegram
    passive_group_chats: [GROUP_CHAT_ID]
    respond_to:
      users: [LEE_TELEGRAM_ID]
      messages: tags
```

Replace both placeholders with numeric IDs; do not put a token in the bot
configuration. Obtain group members' consent before enabling passive capture.
Disable the Telegram bot's group privacy mode in BotFather so Telegram
delivers ordinary group messages. Telegram cannot backfill messages from before
the bot joined the group. Discover the group ID from existing session metadata
or a separate discovery bot, not a second `getUpdates` consumer using an
already-running bot's token. See the [Storytime operations handoff](telegram-storytime-handoff.md)
for the concrete sender policy and deployment prerequisites; kitchen defaults
remain unchanged.

Telegram gives a group a new id (`-100...`) when it becomes a supergroup,
which happens when it gains admin features such as message links. The
plugin follows the upgrade's service message: the new id is recorded as
passive (kept in the target thread's metadata, so it survives restarts), the
chat used for replies moves to it, and a warning asks you to put the new id
in `passive_group_chats`. An upgrade that happened before this was in place
was missed, so list the supergroup's id yourself (a `t.me/c/<n>/...` message
link means id `-100<n>`). Untagged messages from a group that is not listed
are dropped, with an info-level log line saying so.

In an opted-in group, messages that do not otherwise get a response are
stored in the target thread as user messages, without starting a bot turn or
changing the chat used for replies. They retain the real Telegram author and
`telegram_passive` provenance, including the originating chat and message IDs
and, when present, the replied-to message ID. Captions and downloaded media
are saved as message attachments; passive audio is not transcribed and passive
capture does not fetch author profiles. This is untrusted context, not an
instruction to the bot or authorization to act.
Active response authorization in these groups matches the sender only, never
the group ID; configure `respond_to.users` accordingly. Messages in opted-in
groups are processed individually, not batched as albums or photo collections,
so each message is authorized independently. Without the opt-in, existing
message handling and defaults are unchanged.

Active and passive message writes share a short database row lock while
allocating a sequence and saving content blocks. Concurrent first messages
recheck thread creation under an owner-row lock. Passive capture does not use
`CHANNEL_TURN_RUNNER`: it must not clear stop flags or dispatch queued work.
These database locks protect storage, not distributed intake order.

**Replies.** With `replies: auto` the turn's answer goes back to the chat
it came from. With `replies: tool` it stays in the app, and the bot writes
to Telegram with `ergo_telegram_message` (text, and `reply: true` to quote
the latest Telegram message), which sends to the chat that last wrote to
this conversation. In group rooms under `replies: tool`, a turn's final
text and background job completions are never auto-posted; only explicit
tool sends reach the room, so a requested file arrives without trailing
commentary. Delivering a file does not use up the room request's one text:
`ergo_telegram_message` can still send an answer or question after it. DMs and
`replies: auto` post final text as usual, also after a file. After an approval
pressed outside the room, the approver is told whether the resumed turn
actually posted anything there. `ergo_telegram_file(attachment_id, caption, reply, session_id)`
sends a saved file by ID or filename: images as photos, videos as videos, and
other files as documents. It uses the current session unless `session_id` names
another session owned by the same user; cross-session access requires the
attachments plugin with `other_sessions: true`. To send a design from another
bot, have it call `ergo_thread_send` to the Telegram thread with the file in
`attachments`. On the user's explicit request, call `ergo_telegram_file` in
that thread with the shared file's ID as `attachment_id` and its source thread ID
as `session_id`. The shared reference remains in the destination message and the
original stays in its source session; no file is moved. URL-only attachments
cannot be uploaded; uploads are limited to 50,000,000 bytes and inbound downloads
to 20,000,000 bytes. Telegram can impose stricter limits. Approval prompts and
errors reach the chat either way. An upload is recorded before it is sent and
never sent twice: if Telegram's answer is lost, the runtime tells the chat the
file may already be there (a durable notice, retried and, after a crash, followed
by one status update), and the tool tells the model not to retry; see
[the room policy contract](telegram-room-policy-contract.md) §3.3.

Both send tools report the Telegram message id, and the conversation remembers
the last 50 messages they sent (`telegram_sent` in its metadata).
`ergo_telegram_delete(message_id)` deletes one of the bot's messages from the
conversation's chat; without `message_id` it deletes the latest one sent. An id
the bot sent before ids were remembered can still be named. Telegram allows a
bot to delete its own messages for 48 hours in groups (longer in private chats).
A Telegram message that replies to one of the bot's messages starts with
`[Replying to your message N]`, so "delete this" can name it.

**People.** The message's `author` is the Telegram user (`telegram_user`,
their id and name), whichever chat it lands in, and the plugin keeps an
`AuthorProfile` for each one with their username and profile photo
(refreshed daily). Ergonaut shows the photo next to their name. Forwarding
preserves this `telegram_user` identity.

**Media.** Photos, videos, voice notes, audio and documents become attachments.
Active voice and audio are transcribed when `DJANGO_ERGO["AUDIO_TRANSCRIBER"]`
is set (Ergonaut sets it when `OPENAI_API_KEY` is); passive audio is not.
The photos of an album arrive as one active turn, and with `photo_batch_wait`
so do photos a person sends one at a time (handy for a recipe in several
screenshots); a text they send while photos are gathering goes with them at once.
Downloads are limited to 20,000,000 bytes per file; empty, oversized or failed
downloads are represented by a not-downloaded note. Telegram may enforce
stricter media and upload restrictions.


A turn that stops for approval replies with Approve and Deny buttons for the
pending batch of tool calls (in a shared thread anyone it answers may press
them; otherwise only the mapped session user may). The clicked prompt's
keyboard is removed before the resumed tools run, on a best-effort basis;
repeated or stale buttons never approve a newer batch. Telegram rejecting a
callback acknowledgement or message edit does not discard an otherwise
authorized decision. The final message's chat ID, message ID and approval
fingerprint are saved with the call so completion or a changed approval batch
also retires the prompt when the decision comes from another channel. A new
text message declines the pending batch and retires its prompt before starting
its own turn. Approval requests do not automatically expire.
The `tags` filter governs new group messages, not an authorized person's
explicit decision on an existing approval prompt. Lee can press a current
Approve/Deny button without adding a tag. Callbacks still require sender
authorization (never a group-ID substitute in an opted-in group), the matching
bot/thread, and the current pending-batch fingerprint checked under the turn
lock; a partner cannot approve through a shared group mapping.
Failure to clear the saved prompt after a turn is logged without failing an
already executed turn or withholding its result.
`plugin.notify(user, text)` sends a message from other code. Turns run
through `DJANGO_ERGO["CHANNEL_TURN_RUNNER"]` when it is set, which Ergonaut
uses to hold the session's turn lock so Telegram and the app take turns.

### Model context windows

In `providers.yaml`, a model may set `context_window` directly or inside
`config`. For example:

```yaml
providers:
  subscription:
    type: claude
    transport: cli
    models:
      - name: claude-opus-5-5[1m]
        context_window: 1000000
```

When unset, `[1m]` names use 1,000,000 tokens and all other names use 200,000.
The CLI receives the model name unchanged; display labels and price lookup
strip the suffix. Native compaction defaults to 75% of that window and
keeps 25% verbatim. `max_context_tokens` remains a threshold alias;
`rolling`/`stream` map to `context_size` and ignore message-count keys.

## Model pools

providers.yaml can group routes into ordered, user-owned **pools**
(`pools:`), with an `auto_rollover` gate, time-bounded spend grants for
metered (API-billed) routes, provider on/off switches and inherited
**privacy** policies (`privacy:`; every private pool is one). Chats, titles, browser tasks, coding agents and
background work all select through `django_ergo.bots.pools`. Without a
`pools:` section nothing changes. See [Model pools](model-pools.md).

### Google Gemini models

`type: google` runs Gemini models on the Gemini API
(`generativelanguage.googleapis.com`, `v1beta` `generateContent`) with chats,
tool loops (parallel calls included), structured calls, image and PDF input,
and thinking. It needs no extra package. The key is read from the environment
when a request is sent (`key_env`, also spelled `api_key_env`; it defaults to
`GEMINI_API_KEY`, and `GOOGLE_API_KEY` is the fallback). The key is never
stored in config, metadata or errors; a missing key fails the turn with an
authentication error and sends nothing.

```yaml
providers:
  google:
    type: google
    key_env: GEMINI_API_KEY
    config: {reasoning_effort: medium} # none|minimal|low|medium|high -> thinking config
    models:
      - name: gemini-3.1-pro-preview
        price:
          input: 2.00
          cached: 0.20
          output: 12.00
          long_context: {threshold: 200000, input: 4.00, cached: 0.40, output: 18.00}
      - name: gemini-3-flash-preview
        price: {input: 0.50, cached: 0.05, output: 3.00}
      - name: gemini-2.5-flash
        price: {input: 0.30, cached: 0.03, output: 2.50}
```

- **Prices are configuration, not facts.** `price` is the one exact schema
  every metered route uses (see [Model pools](model-pools.md)): USD per
  million tokens as exact decimals, `output` includes thinking tokens, `cached`
  defaults to `input`, and `long_context` gives the whole request's absolute
  rates once its prompt passes `threshold`. A metered Gemini route is only
  listed when its model has a `price`; the built-in telemetry table
  (`pricing.DEFAULT_PRICES`) only prices finished calls for the cost pages and
  is never spend authority. Re-verify before relying on a number.
- **Metered use** (pools configured) goes through the spend guard with the
  Gemini adapter (`engines/google_spend.py`): every HTTP attempt (a retry
  included, there are no hidden ones) is bounded and reserved first. The input
  bound is the JSON size of `contents`, `systemInstruction`, `tools` and the
  generation options; `generationConfig.maxOutputTokens` is set or clamped to
  the pool's ceiling (thinking counts against it); the worst case is reserved
  at the dearest rate that can apply. Usage comes from `usageMetadata`: cached
  prompt tokens are split out, `thoughtsTokenCount` is output, and a missing,
  negative, inconsistent or non-text count keeps the reservation (cost
  `unknown`, never a priced zero). Refused before sending: image, PDF, audio,
  video and file parts, server-side tools (`googleSearch`, `codeExecution`,
  `urlContext`, ...), `cachedContent`, several candidates, other response
  modalities and options it can't bound, and a prompt that could pass 200,000
  tokens on a model whose price has no `long_context`. Gemini video analysis in
  the attachments plugin stays refused while pools are configured.
- **Prices checked 2026-11-25** (Standard paid tier, text/image/video, USD per
  1M tokens; the page shows no "last updated" date). Source:
  <https://aistudio.google.com/docs/pricing> (where
  `ai.google.dev/gemini-api/docs/pricing` redirects). Status:
  <https://aistudio.google.com/docs/models> and `/docs/deprecations`.

  | Model | Input | Output | Cached input | Notes |
  | --- | --- | --- | --- | --- |
  | `gemini-3.1-pro-preview` | 2.00 (4.00 over 200k) | 12.00 (18.00 over 200k) | 0.20 (0.40 over 200k) | long-context tier |
  | `gemini-3-flash-preview` | 0.50 | 3.00 | 0.05 | preview |
  | `gemini-3.1-flash-lite` | 0.25 | 1.50 | 0.025 | |
  | `gemini-3.5-flash-lite` | 0.30 | 2.50 | 0.03 | |
  | `gemini-2.5-pro` | 1.25 (2.50 over 200k) | 10.00 (15.00 over 200k) | 0.125 (0.25 over 200k) | deprecated: from 2026-12-01 requests route to `gemini-3.8-flash` and bill at its rates |
  | `gemini-2.5-flash` | 0.30 | 2.50 | 0.03 | deprecated: from 2026-12-01 routes to `gemini-3.5-flash-lite` |
  | `gemini-2.5-flash-lite` | 0.10 | 0.40 | 0.01 | |
  | `gemini-4-neon` | 3.00 | 15.00 | 0.15 | |
  | `gemini-4-hydrogen` | 1.50 | 7.50 | 0.075 | |

  Not in the built-in table: `gemini-4-carbon`/`gemini-4-argon` (input 2.00 and
  output 10.00 through 2026-11-30, double from 2026-12-01) and
  `gemini-3.8-flash`/`gemini-3.6-flash` (0.75 / 3.75 through 2026-12-31, double
  from 2027-01-01): a table row has one price, so put the current one in
  `price:` yourself and update it on the date. Audio input is priced higher
  than the text rows above and isn't modeled. `gemini-3-pro-preview` is listed
  as shut down (2026-03-09, replaced by `gemini-3.1-pro-preview`), so it has no
  price here; avoid it.
- **Thought signatures.** Gemini 3 models return a `thoughtSignature` on
  function-call parts, and the next request must send it back unchanged. It is
  stored on the tool-use block (`MessageBlock.provider_metadata`, e.g.
  `{"google": {"thought_signature": "..."}}`) and replayed from there. A call
  with no stored signature (history from another engine) gets Google's
  documented dummy value on Gemini 3 models. Other engines never read the field.
- **Thinking.** Chat effort (or `reasoning_effort`) maps to `thinkingLevel` on
  Gemini 3 and `thinkingBudget` on 2.5, clamped to what each model accepts
  (2.5 Pro and Gemini 3 can't turn thinking off). `thinking_level`,
  `thinking_budget` and `include_thoughts` set them directly. Thinking tokens
  count as output and toward `max_tokens`.
- **Other config:** `max_tokens`, `temperature`, `timeout` (seconds), `stream:
  true` (uses `streamGenerateContent` and merges the chunks).
- **Errors** are typed so routing can tell them apart: `AuthenticationError`
  (missing or rejected key), `QuotaExhaustedError` (429 for a daily, billing or
  spend quota: move to another model), `RateLimitError` (429 per minute, with
  `retry_after`), `OverloadedError` and `InternalServerError` (retried by
  structured calls), `BadRequestError`. A safety block ends the turn as a
  refusal, so the chat can offer it on another model.
- Google is never a coding-agent provider here; pools and tiers decide where
  Gemini may be used.

## Private inference

A **private pool** is a set of API-billed models that only the bots it
names may use. Pools are listed under `private_pools` in providers.yaml,
never under `providers` (`django_ergo.bots.providers`,
`django_ergo.conversation.inference_policy`):

```yaml
private_pools:
  personal:
    enabled: false
    provider: fireworks
    allowed_bots: [personal]
    default: flash
    daily_usd_cap: 5 # optional; example value — Lee chooses
    models:
      flash: accounts/fireworks/models/deepseek-v4p1-flash-1017
      glm: accounts/fireworks/models/glm-5p3
      heavy: accounts/fireworks/models/kimi-k3
```

| Key             | What it does                                                                                                                  |
| --------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| `enabled`       | `true` or `false` (default). Nothing sends to the pool until it's `true`.                                                     |
| `provider`      | Only `fireworks`: the endpoint is fixed at `https://api.fireworks.ai/inference/v1` and the key comes from `FIREWORKS_API_KEY` |
| `allowed_bots`  | The bots that may use the pool. The host controls this list; a bot's own files can't add it.                                  |
| `default`       | The alias `personal` alone means; one of `models`                                                                             |
| `models`        | Alias to exact model ID. An alias is one path segment; a model ID appears once across all pools.                              |
| `daily_usd_cap` | Optional, more than 0: US dollars per UTC day (see [Spend cap](#spend-cap))                                                   |

The file is parsed strictly. Any of these is a load error (a reload keeps
the last good public models and disables every previously loaded private pool, a fresh start
skips the file; admins see the error either way, and `personal` is never
replaced by a public model):

- an unknown key in a pool, a duplicate YAML key under `private_pools`, or a
  pool named like a provider or `auto`;
- a top-level key that starts with `private` but isn't `private_pools` (a
  typo such as `private_pool`);
- a public provider, model, `default`, `tiers` or `agents` entry that names
  something private: a pool selector, a pool member's model ID, a Fireworks
  model ID (`accounts/fireworks/...`) or anything containing `fireworks`;
- a public provider named `personal`, with a `base_url`, `api_base` or
  `endpoint` on a `fireworks.ai` host, or with an `api_key_env` that is a
  protected name (`FIREWORKS_*`, see [Secret hygiene](#secret-hygiene-and-its-limits)).

`personal` is a reserved selector even when no pool by that name is
configured: a bot that asks for it fails instead of getting a public model.

### Using a pool

A bot listed in `allowed_bots` selects a member in its bot.yaml, as
`personal` (the pool's `default`) or `personal/<alias>`:

While its pool is configured, chat selections and engine construction reject
public, auto, and other-pool models, including old session overrides. Use a
private selector in the bot's own configuration as shown below: membership is
derived from the loaded pool configuration. Bot access control (`private: true`) is a separate setting and does
not put a bot in a private inference pool.

```yaml
engine:
  config: { model: personal/heavy, max_tokens: 8192 }
```

Other engine options such as `max_tokens` and `temperature` pass through.
The endpoint, key and model come from the pool: `api_key`, `api_key_env`,
`base_url`, `api_base`, `endpoint`, `url`, `organization`, `project`,
`default_headers`, `default_query`, `http_client` and `max_retries` in
`engine.config`, or `engine.api_key_env`, fail the turn. `engine.type:
fireworks` can't be set directly; only a pool selector builds that engine.

In Ergonaut, `GET /api/bots/<bot>/models` lists the members under
`private_models`, apart from `models`, and only for an allowlisted bot.
Picking one for a chat (`POST /api/sessions/<id>/model`, or the model of a
new thread) returns 403 for any other bot (see
[Running Ergonaut](ergonaut.md#private-inference)).

For a bot listed in a pool's `allowed_bots`, thread titles, illustration
text suggestions, and compaction summaries use that pool's default model and
its ledger and cap, regardless of the chat's model selection. They require an
authorized pool (a disabled pool still counts, and refuses) and never fall
back to a public model. Other bots cannot use a private engine for these
ancillary calls. Illustration generation itself
is unchanged.

Audio transcription isn't one of them: `DJANGO_ERGO["AUDIO_TRANSCRIBER"]`
is a deployment setting, so where it's set (for example to
`openai_transcriber`), a voice note in an allowlisted bot's chat is
transcribed by that public service, as in any other chat.

### What fails closed

A refusal is a `PolicyError`. The structured call records it with
`error_category` `policy`, never retries it, and never falls back to a
public model. It is raised when:

- the bot isn't in `allowed_bots`, the pool is disabled, the alias is
  unknown, or `personal` isn't configured;
- a chat's picked private model can't be used any more: the pick is kept
  and the turn fails, rather than moving to the bot's public default;
- `FIREWORKS_API_KEY` isn't set.

Public selection never reaches a pool: auto tiers, routers, the
providers.yaml `default`, the model list and `agents` tiers hold only public
models.

Only `Bot.make_engine` mints a **grant**, one per engine (one turn), from
the bot's reviewed config or its chat's authenticated pick. It is bound to
the bot, the exact model ID, the session, the user and the purpose, lives
in memory only (never read from session metadata, engine config, prompts or
messages; it can't be copied or pickled) and expires after 6 hours. Nothing
inherits it: a new thread gets its own grant on its own turns, and a
delegated sub-bot is checked under its own name.

The private engine (`conversation/engines/fireworks_api.py`) checks the
grant before every HTTP attempt, before it reads the key. It speaks
OpenAI-compatible Chat Completions to the fixed endpoint, reads
`FIREWORKS_API_KEY` at send time inside its HTTP transport, sends only the
grant's model, one HTTP request per attempt, and doesn't stream. The SDK's
retries are off; the structured call's retry of transient failures (same
model) is the only retry, and each attempt is checked and recorded again.

The public engines refuse private endpoints. The OpenAI and Claude API
engines, the legacy workflow engine, audio transcription and OpenAI
embeddings fail on an effective base URL on a `fireworks.ai` host, including
one from `OPENAI_BASE_URL` or `ANTHROPIC_BASE_URL`.

### Cost ledger

Each HTTP attempt is an `InferenceRequest` row, written before it's sent:
bot, session, user, structured call, selector, pool, provider, exact model,
purpose, attempt number, `billing_mode` (`api`), prompt, cached, output and
reasoning tokens (reasoning is part of output), the rates used, the
reservation (`reserved_usd`), `cost_usd` and `cost_status` (`priced`,
`unknown` or `not_sent`), and the outcome (`ok`, `error` or `not_sent`).
No key or grant is stored.

Prices are exact by provider and model ID (`pricing.EXACT_API_PRICES`),
with no prefix matching. A model without an exact price, or a response
without usage, leaves the cost unknown, never 0. USD per million tokens,
Fireworks standard serverless, checked 2026-10-28:

| Model (`accounts/fireworks/models/...`) | Input | Cached input | Output |
| --------------------------------------- | ----- | ------------ | ------ |
| `deepseek-v4p1-flash-1017`              | 0.30  | 0.006        | 1.20   |
| `deepseek-v4p1-flash`                   | 0.30  | 0.006        | 1.20   |
| `glm-5p3`                               | 1.40  | 0.26         | 4.40   |
| `glm-5p3-flash`                         | 0.15  | 0.03         | 0.50   |
| `kimi-k3`                               | 3.00  | 0.30         | 15.00  |

GLM 5.3 Flash rates were checked against its
[Fireworks model page](https://fireworks.ai/models/fireworks/glm-5p3-flash)
and [serverless pricing](https://docs.fireworks.ai/serverless/pricing) on
2026-10-29.

The structured call's cost uses the same prices, so cost totals include
private spend. Ergonaut's Costs API also breaks it down by pool, provider,
model and bot (the `private` block).

### Spend cap

With `daily_usd_cap` set, each attempt reserves its worst-case cost before
it's sent: every request byte counted as an uncached input token, plus the
full output limit (`max_tokens`, 32000 by default) at the output price.
Under a lock (a PostgreSQL advisory lock), the attempt is refused
(`SpendCapError`, a `PolicyError`, no HTTP) when today's spend plus held
reservations plus this one would pass the cap. Days are UTC. It is also
refused when the model has no exact price or the request has no output
limit, since its cost can't be bounded.

Priced attempts count at their cost. Attempts in flight, and failed
attempts that may have reached Fireworks, keep their reservation; attempts
refused before sending count nothing. Without a cap nothing limits spend,
so set one.

### Coding agents

Coding workers follow the active pool ([Model pools](model-pools.md#coding-agents));
a privacy-restricted origin (a private pool's bots, their nested bots and
threads) can't start them. `ergo_agent_start`, `orca_start_worker` and `agents.start` refuse a private
selector, a Fireworks model ID or any model containing `fireworks`, before
any side effect, including a model picked from an `agents` tier. Their
harnesses can't carry or enforce a grant, so private coding agents aren't
supported. For the same reason a bot in a private pool's `allowed_bots`
can't start coding agents at all: its brief would leave the pool.

### Secret hygiene and its limits

Environment variables starting with `FIREWORKS_`, plus any prefixes in
`DJANGO_ERGO["PROTECTED_ENV_PREFIXES"]` (which can add to the defaults,
never remove them), are protected:

- they are left out of the environment of the bash and kubectl tools, the
  Codex and Claude Code CLI engines, Orca and browser commands, git and the
  other subprocesses Ergo starts;
- `local_shell` refuses them in `secrets` and drops them from `pass_env`;
- `ctx.secret()` raises `PolicyError` for them;
- the telegram plugin's `token_env` and `secret_env`, a public provider's
  `api_key_env` and a bot's `engine.api_key_env` can't name them.

This is defense in depth, not a sandbox. The key is in the Ergonaut
process's environment, so code running in that process or as the same OS
user (a Python tool, a bash command reading `/proc` or a shell startup
file) can still read it. Orca remote workers' own environments are outside
these checks. The planned second phase moves private inference into a
separate, credential-isolated service: its own workload and service user,
the key mounted only there, signed short-lived grants, and network egress
limited to Fireworks.

### Self-health metrics

`ergo_self_health_metrics(end_utc, session_ids)` returns stored aggregate counts
for a half-open seven-day UTC window ending at the timezone-aware `end_utc`.
Only sessions the owner positively classified as non-personal are counted.

Classification comes from `bot.yaml`, never from a bot or chat name:

```yaml
self_health:
  scope: non_personal        # or personal; unset means unclassified
  include_sessions: []       # session UUIDs counted although the bot is unclassified
  exclude_sessions: []       # session UUIDs never counted
```

A session counts when its bot is not `private`, it is not in `exclude_sessions`,
and either the bot declares `scope: non_personal` or the session is in
`include_sessions`. Everything else is excluded: private bots, `scope: personal`
bots, denied sessions, and unclassified bots (the default). Exclusion wins over
inclusion.

When `session_ids` is omitted or empty, the tool discovers sessions: the
caller's own sessions in the calling bot and the bots it may message, with a
stored message, worker start or completion, fired wake or dispatched recurring
wake inside the window, that classify as non-personal. They are ordered by
creation time then id and capped at 200. The response's `scope.discovery`
reports how many active sessions were considered and included, excluded counts
by reason (`private_bot`, `personal_bot`, `denied_session`, `unclassified`,
`out_of_scope`), and whether the cap truncated the list; truncation or any
exclusion makes coverage "partial". An explicit `session_ids` list (maximum
200) must pass the same classification and belong to the current user, or the
call fails. The caller must be the authenticated session owner and have access
to the calling bot. No message text, titles or tool arguments are returned.

Workers are counted once per stored worker row by creation or completion time,
with current status for completed rows; one-shot and recurring wakes use separate
fired and dispatch timestamps. `workers.work_assertions.counts` separately counts
the explicit structured result field (`completed`, `partial`, `blocked`, `failed`,
or `unknown`); absent/malformed fields are unknown regardless of transport status
or report prose. These are worker assertions, not acceptance/execution evidence.
Tool failures are stored error result blocks, with
stored result blocks as denominator, not a complete count of attempted calls.
Agent token totals come only from timestamped native usage events linked to the
selected workers, never cumulative worker totals. When multiple native sessions
contribute, totals are null because their events may overlap. Any token field with missing values is suppressed rather than reported as a partial sum. Null token fields and missing
or untimestamped events remain unknown, and event coverage is partial. Counts
are observations of stored data, not a live refresh or a historical status audit.

`routing_denials` counts refused cross-thread sends from the selected sessions,
by kind: `delegation_hop_limit` (the `MAX_DEPTH` chain cap), `route_denied` (a
bot the caller may not message, or `threads.allow_create` refusing a new
thread), `permission_denied` (the user may not use the bot), `privacy_denied`
(a private or privacy-policy origin without an approved export),
`target_not_found` (an unknown bot or thread id) and `self_target`. Each
refused `ergo_thread_send`, `ergo_thread_forward` or `ergo_message_up` call
stores one `RoutingDenial` row (`django_ergo.bots.routing_denials`): kind,
tool, source session and bot, target bot, thread argument and session when it
exists, hop count for the depth cap. Never the message, note or refusal text.
Validation errors (bad `reply_mode`, attachments, budget) are not counted.
Recording happens after the tool's transaction rolls back, never changes the
refusal and never fails the tool. Rows exist only from migration
`django_ergo.0068_routing_denial` onward: `recording_since` is when this
database applied it, and a window that starts earlier is partial coverage
(unknown before that time, not zero).

A bot can list session UUIDs under `permanent_chats` in `bot.yaml`. Loading the
bot initializes matching sessions belonging to that bot as permanent, including
threads. An explicit user choice persists across configuration reloads. Main
chats, named chats and channel chats start permanent; ordinary task threads do not, even when titled. Permanence is
separate from pinning and prevents resolving or idle archival. Existing
archived chats are marked where applicable but stay archived, with their
history and status unchanged.

### Context cost report

`python -m django ergo_bot_cost path/to/bot [--session ID] [--json]` (or
`ergonaut bot-cost`) prints where one turn's context goes: system instructions,
tool schemas (loader and loaded skills, Claude-shaped JSON), context sections,
stored history by block kind with the largest tool results, and what each
unloaded skill adds when loaded. Read only: no model call, and a rolled-back
throwaway session unless `--session` is given. Numbers are exact character
counts (a proxy), `chars/4` token estimates, or, labelled separately,
input-token counts a provider recorded on the last stored reply. See
`django_ergo.bots.cost`.
## Review briefs

Enable `plugins: [{name: dev}]` for reusable review instructions. See [Review briefs](reviews.md) for kinds, orchestration, overrides and the CLI.

Recurring metered funding uses an explicit `iso_week_utc` approval, separate
from providers.yaml ceilings and independent provider-wide recurring consent.
Each vendor is capped per UTC ISO week (Monday 00:00 to Monday 00:00 UTC; the amount is set by explicit consent) across aliases and all
bots/threads/models/keys; outstanding holds carry forward and cumulative issued
grants retain their lifetime limits. Config alone never funds this mode. See
[model-pools.md](model-pools.md#recurring-provider-budgets-utc-iso-weeks)
for the secondary API schema and authenticated account/consent workflow. Existing
personal privacy restrictions and paid coding refusals still apply.

### OpenAI consumer selection and child environments

An OpenAI API engine can select a credential explicitly, for example
`engine: {type: openai, api_key_env: BOUNDCORP_ORG_OPENAI_KEY}` in a bot or
`api_key_env` on an OpenAI entry in `providers.yaml`. Direct engine config also
accepts `api_key_env`. A configured missing or empty key fails closed even when
an inline key or `OPENAI_API_KEY` is available. With no selector configured,
legacy inline/SDK credential behavior remains. Embeddings and voice have their
own selectors; see [semantic search](semantic-search.md),
[attachments](attachments.md) and [realtime voice](realtime-voice.md).

Ordinary Claude/Codex, local-shell and Bash/tool children exclude
`OPENAI_API_KEY`, `BOUNDCORP_ORG_OPENAI_KEY`, and explicit OpenAI consumer aliases.
The final launch environment is scrubbed after overrides and on local-shell
resume, so `pass_env`, `secrets` and environment overrides cannot restore them.
The existing subscription-auth rules and private `FIREWORKS_` protection remain.
The existing explicitly confined metered launch path keeps its own policy.

Alias collection reads only known Django voice/chat/embedding settings and
parsed OpenAI bot/provider/model selectors, including disabled OpenAI providers.
Consumers also register their selector before looking up a key. Names must be
valid environment identifiers of at most 256 characters. Collection never walks
plugin config or unrelated YAML files, scans provider suffixes, imports an
unrelated embedding provider, or switches to a global minimal environment on a
file error. Loaded names are retained for the process lifetime across reloads.
A file must pass its normal parser/load path before its new selectors are known;
a changed file that has not been loaded is outside this collection boundary.
Restarting clears retired names only after the new configuration is loaded.

Existing Ads/Storytime Gemini, MiniMax, ElevenLabs and Sume media lists continue
to launch as on main. **General-agent media credential exposure remains
unresolved.** This OpenAI-only subset does not certify a hard sandbox or a paid
spending cap. Same-UID processes, credential files and shell startup profiles
can grant access beyond environment inheritance. Keep existing media approvals
and limits; a separately reviewed trusted media executor is future work.
Renaming the OpenAI key alone cannot isolate roles while broad `envFrom` remains.
