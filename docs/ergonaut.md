# Running Ergonaut

Ergonaut is the Django project in `ergonaut/` that hosts bot folders. It
runs the web app and API, Celery workers for turns and background work,
Celery beat for schedules and housekeeping, and each bot's long-running
plugins such as Telegram. It lives in this repo so Ergo changes and the
Ergonaut code that uses them land together.

Each assistant reply has a **Context** button showing its first request's
context sections, native message count, stubbed tool results, active summary,
and the model window. Prompt tokens are the turn total from the call's usage
fields. Sections and the active summary expand to their recorded text;
click an “Earlier messages summarized” divider to read an older summary.
Older replies made before context recording have no Context button. See
[Session compaction](compaction.md) for policy keys and migration rollout.

Automated input appears as a source-labeled **Event** notification rather than
the chat owner's message: GitHub checks, worker questions/results and scheduled
prompts still start bot turns. **Resume** also records an Ergo event when it
continues a failed turn; it does not invent a message written by the user.
Event bodies remain separate from generated model attribution, and the API/SSE
carry their system author and event provenance.
When a reply hits its output-length limit, the failure stays visible until you
choose **Resume** or dismiss it. Resume asks the bot to avoid repeating completed
work and write long content in smaller pieces: one file per call and documents
in parts of about 2,000 words. An unfinished tool call was not saved or run.
Resuming is manual, including after a repeated output-limit failure.

## Reply updates

Each chat has a **Reply updates** switch in its options, on by default for
new and existing chats. Owners can switch it off per chat; that choice stays
off. When it is on, the bot can revise one of its replies in place instead of adding a
new bubble: the reply shows its latest version where it was posted, and
**Updated · N earlier versions** opens every earlier version with its files.
Only updates the server accepted change a reply; separate replies and
questions always stay separate. If the revised reply is in older history that
is not loaded yet, the update shows on its own until that history loads. The
chat follows new activity only while you are at the bottom. See
[Reply updates](bots.md#reply-updates).

## Markdown attachments

Markdown attachments in chat appear as document cards. Open the card to read
the document without leaving the conversation; Escape or Close returns to chat.
On desktop the reader fills the viewport, with a separate document scroll area.
On desktop, browser Back closes the reader without leaving chat, and Forward
reopens it. Return to chat and Escape also close the reader. Reloading a reader
entry returns to chat; on mobile the reader does not add a history entry.
The reader offers **Copy raw source** and **Download original**. It fetches the
existing authenticated download only when opened, and limits the reader to
500,000 bytes; larger files can still be downloaded. Images are not loaded,
raw HTML is shown as text, and unsafe links are disabled. Fragment links scroll
within the reader to headings: lowercase heading text becomes an ID with
punctuation removed, spaces replaced by hyphens, and duplicate IDs suffixed
`-1`, `-2`, and so on. Relative and root-relative links are marked unsupported;
absolute HTTP, HTTPS, and mail links open separately. Downloading always uses
the original file and the existing attachment access controls.

## Realtime voice calls

The originating thread's options → **Voice call** opens its dedicated page.
Opening it does not capture a microphone; Start/Resume are explicit, and an
active call survives in-tab navigation. End call stops voice, not accepted
background work. Healthy calls have no fixed application maximum duration.
The desktop panel and mobile drawer group Conversation (voice/files),
Model & reasoning, Thread data (export) and Thread lifecycle (resolve).
Resolve explicitly completes the thread after checking that no workers,
approvals or messages are pending; stop or finish pending work first. Direct
user replies reopen it. Bot routing requires `intent=followup` for the same
outcome or `intent=new_work` with a stable request key for a fresh top-level
task; delayed reports are recorded without reopening completed work (see
[bots](bots.md)). Idle archival remains resumable by ordinary messages.
Resolve is separated and danger-styled. Rename and pins remain in thread details. Keyboard focus enters
the panel/dialog and Escape returns it.

Before connecting, choose **Native live voice** (default) or **Text assistant +
speech**. The alternate transcribes finalized utterances into durably identified
normal originating-thread requests and speaks verified results; each new turn
submits automatically. Speaking interrupts audio, not accepted work. The mode
cannot change during a call or manual resume. Alternate Start remains disabled
with an actionable reason until the existing STT integration, explicit supported
TTS model/voice and separate exact owner/chat/bot media-cost consent are configured.
Native interpreter consent does not authorize additional STT/TTS spending.
See [alternate setup, prices and release gates](realtime-voice.md#optional-text-assistant-speech-pipeline--draft-not-activated).


Start call joins voice and requests microphone access. **Enable sound** is
different: it stays visible while connected until the browser confirms the
assistant's audio is playing, and unlocks sound on the existing call
without joining again or changing capture. If the assistant speaks while
playback is not confirmed, the page shows an alert. Mute/Unmute
controls the microphone separately. The conversation and actionable failures/
normal approval links remain upfront; IDs, transport/provider/playback details,
route settings and runtime events are under **Diagnostics**.

**Collect route diagnostics** is user-triggered and local: it reads existing
element/capture state and redacted browser capabilities, never device IDs or
names, and never opens capture/a room. Physical Bluetooth output stays unknown.
The known handset is Android; browser-specific output restrictions and
communication-versus-media routing must not be presented as user setup errors.

Normal Boundcorp task execution is separate from the experimental API-only
read budget. Its successor policy is default-off, exact-chat/owner/bot scoped,
requires distinct reviewed normal-task-cost authorization, and preserves the
existing normal action approval UI. Voice speech does not approve actions.
See [release evidence, limits and policy contract](realtime-voice.md).

## Voice input

In a chat or on the new-thread page, the microphone records only after you press
it. Stop transcribes the recording into the editable draft at the cursor; it never sends a message.
When needed, a space separates the transcription from the text before it.
Cancel or Escape discards it. Recordings exceeding the server's configured limits
are rejected; on failure, retry or download the captured audio. If a browser
produces an unsupported format, download the recording instead of retrying
transcription. If no audio was captured, retry starts a new recording. The browser
requests a screen wake lock while recording when supported, and reacquires it
after returning to a visible tab. The browser needs a secure context, microphone permission and
MediaRecorder support for WebM, MP4, MP3 or WAV. It selects a supported format
instead of the browser default; browsers that can only record Ogg cannot use
voice input. The voice API rejects Ogg; it accepts WebM, MP4/M4A, MP3 and WAV
with matching content types and audio signatures. The control is unavailable
until voice transcription is enabled and an OpenAI API key is configured.
The compact control shows a red recording indicator and timer, a spinner while
transcribing, or an error icon with dismiss and, where applicable, retry controls. When idle it
occupies only the microphone button's width, and expands for status controls as
needed. The microphone's tooltip and accessible label describe OpenAI processing;
error details are available in the icon's tooltip and accessible label.
On narrow screens the empty composer placeholder truncates to one line; typed
drafts still wrap and grow as usual.

Recording and pending sends continue while you navigate within Ergonaut. A
background control shows their status and offers recovery; retrying a failed
transcription resumes the pending Send, while Cancel discards it. The browser
may warn on reload or tab close, but recordings are held only in memory and can
be lost on close, crash, or forced page replacement. The transcribed draft
remains until the message request is acknowledged; if the request fails, check
the conversation before retrying because its outcome may be unknown. For a new
thread, the error links to the created conversation. There is no automatic retry
of a failed message request or server-side send deduplication.

Audio is sent to the Ergonaut server and then to OpenAI, including from private
pool chats; do not record material that must remain in a private inference pool.
Ergonaut does not create a chat attachment or message for the recording.
Django may use a temporary upload file, which is closed after the request.
Retries keep the audio in browser memory until dismissed or the page is forcibly left.
Successful dictations appear in Costs as `voice_transcription`, attributed to
the signed-in user and chat. New-thread dictations are attributed to the bot's
main chat, since the new thread does not exist until it is sent.
`gpt-transcribe` is priced at $0.0045 per minute
of audio. When provider duration usage is missing, the ledger estimates cost
from the measured recording duration. For older models, token usage is priced at
$3/million audio input, $1.25/million text input and $5/million output for
`gpt-4o-mini-transcribe`; duration is priced at $0.003/min for that model or
$0.006/min for `whisper-1`. Other models are unpriced until added to the
transcription price table. The ledger stores no audio or transcript. Check
[OpenAI model pricing](https://developers.openai.com/api/docs/models/gpt-transcribe)
and availability before use.

Enable with `VOICE_TRANSCRIPTION_ENABLED=true` and `OPENAI_API_KEY`. The
server requires `ffprobe` and `ffmpeg` on PATH to inspect and split recordings;
the release image includes them. Startup logs and Django system checks warn if
`ffprobe` is missing. Long or oversized provider inputs are converted to
overlapping five-minute chunks and transcribed in order. Matching multi-word
overlaps and some near-matches differing by a word ending are deduplicated;
ambiguous overlaps may remain repeated, and repeated speech at a join can be
mistaken for overlap. If any chunk fails, the request fails rather than
returning a partial transcript. Successful
provider calls are recorded individually, including overlaps and calls in a
failed request. The HTTP connection must remain open through processing; any
reverse proxy request and upload limits must accommodate the configured limits.
Limits apply per user across
sessions in fixed UTC minute and day windows, not rolling windows. An authorized
and enabled request consumes an attempt before upload validation and provider
processing, including malformed uploads and provider failures; a request rejected
by the limit does not consume another attempt. A zero or negative limit blocks
all requests. The database keeps at most one counter row per user (removed when
the user is deleted); PostgreSQL row locks serialize concurrent requests across
application processes. If the limiter's database operation fails, the request
is rejected with HTTP 503 rather than bypassing the limit. Settings:

| Variable | Default | Purpose |
| --- | --- | --- |
| `VOICE_TRANSCRIPTION_ENABLED` | `false` | Enable the chat microphone |
| `VOICE_TRANSCRIPTION_PROVIDER` | `openai` | Transcription provider |
| `VOICE_TRANSCRIPTION_MODEL` | `gpt-transcribe` | OpenAI transcription model |
| `VOICE_TRANSCRIPTION_MAX_DURATION` | `3600` | Maximum recording duration in seconds |
| `VOICE_TRANSCRIPTION_MAX_BYTES` | `188743680` | Maximum uploaded bytes |
| `VOICE_TRANSCRIPTION_TIMEOUT` | `30` | Timeout per provider chunk in seconds |
| `VOICE_TRANSCRIPTION_PER_MINUTE` | `5` | Attempts per user per minute |
| `VOICE_TRANSCRIPTION_PER_DAY` | `100` | Attempts per user per UTC day |

## Illustrations in chat

The **Illustrate** action above a chat composer creates an immutable, static
HTML attachment from a bounded recent-message snapshot. It offers timeline,
status, and plan suggestions plus a 500-character “Something else” request;
custom requests may be used alone or with suggestions. The attachment records
its session, generated time, snapshot message boundary, selected category, and
cited source message lines. Files use unique flat
`illustration-<timestamp>-<descriptive-stub>-<id>.html` names because session
attachment storage intentionally strips path components; older illustrations
remain in the session Files list.

The text suggestion call for the bot named `personal` uses its authorized
`personal` private pool, with purpose `illustrate_suggest` and the pool's
normal ledger and spend cap. If the pool or call fails, suggestions are
unavailable; the thread is not retried on a public model. Other bots cannot
route suggestion calls to a private pool. This policy applies to suggestions,
not to the subsequent illustration generation job.

Illustrations only read the active session and caller-visible history. The
model never writes markup. It returns a typed spec: a title, summary and
takeaways plus 3 to 14 components (timeline, status board, flow, diagram,
comparison, cards, stats, chart, prose), each tagged with the topic it serves
and citing message lines. `ergonaut/api/illustration_render.py` draws every tag,
colour and SVG coordinate, so text is always escaped and pages have no scripts,
network requests or model-supplied HTML. The page has a hero with a short
version, one numbered band per selected topic, a limits panel, a verbatim
Sources list for every cited line, and a provenance footer (snapshot boundary,
model, time). Pages follow the system light/dark scheme and reflow to a phone:
grids wrap, tables become stacked cards, and wide diagrams fall back to
stacked stages.

Depth scales with the request (`depth_for`): a thin thread needs about three
components and one visual; a rich thread with three topics needs at least 11
components and four visuals. The spec model rejects thinner or text-only output
and the model is asked again with the validation error. The prompt receives the
title and purpose of each suggestion the user ticked, not just its id.

Figures are never decorated. `stats` and `chart` components are drawn only when
the cited message actually contains the number; otherwise the panel shows
“No figures to show” and the limits panel says what was left out. Flame graphs
and live `.jhtml` pages are not generated.

Generation uses the chat's own model (the picked model, else the bot's
default, with `auto/<tier>` resolved as for a chat turn) in one structured call
with no tools or skills. Its output budget is set to 8,000 tokens on the engine
itself, because `StructuredCallSpec.max_tokens` is ignored when an engine is
passed in.

Suggestions run in the web request. Generation is a durable Celery job (see
below), so a slow model cannot hold a web request.

## Which bots it runs

`ERGONAUT_BOTS` (default `/bot`) is a path, or several joined with `:`.
Every folder at or under each path with a `bot.yaml` is a bot; a bot folder
inside another is its sub-bot.

A path can instead hold an `ergonaut.yaml` listing bot folders and the
people who use them:

```yaml
bots: [kitchen, ../sysadmin]
people:
  lee: {telegram: 123456789, timezone: America/Los_Angeles, email: lee@example.com, name: Lee Bound}
```

Each person becomes a Django user (created without a password; set one with
`ergonaut manage changepassword`), and their Telegram id reaches every
Telegram plugin. `people:` may also sit in a bot's own bot.yaml.

## Commands

| Command | What it does |
| --- | --- |
| `ergonaut up [ROLES]` | Everything in one process tree (below) |
| `ergonaut web` | Migrate, then serve the web app, API, admin and webhooks |
| `ergonaut worker` / `ergonaut beat` | Celery worker and scheduler |
| `ergonaut bots` | Every bot's long-running plugins (Telegram polling or webhook setup) |
| `ergonaut check` | Load the bots; list skills, tools, plugins, people and missing secrets |
| `ergonaut chat BOT [--user NAME]` | Chat with a bot's main chat in the terminal |
| `ergonaut manage ...` | Any `manage.py` command, e.g. `ergo_bot_makemigrations`, `ergo_bot_preview` |
| `ergonaut manage wait_idle` | Wait until no bot turn or worker is running, before a restart |
| `ergonaut remote ...` | Use another Ergonaut server's bots over its API (the [`ergonaut-remote` client](agent-skills.md)) |
| `ergonaut manage api_key create USER --name WHERE` | Make an API key (also `list`, `revoke ID`); see [API keys](#api-keys) |
| `ergonaut upgrade [--check]` | Upgrade to the newest GitHub release once idle (see [Upgrading](#upgrading)) |

Commands other than `up` find a running `ergonaut up` on the same machine
(through `DATA_DIR/up.json`) and use its database, broker and storage, so
`ergonaut manage shell` next to it sees the same data and queues work to the
same workers.

## ergonaut up

`up` starts only what you haven't supplied:

| Setting | Unset | Set |
| --- | --- | --- |
| `DATABASE_URL` | embedded PostgreSQL with pgvector (pgserver) | use it |
| `CELERY_BROKER_URL` | `redis-server` if installed, else no broker | use it |
| `S3_ENDPOINT_URL` | `garage` with a generated key and bucket, if installed, else local files | use it |
| `SECRET_KEY` | generated once and kept in `DATA_DIR/secret_key` | use it |

Then it runs `migrate`, applies each bot folder's table migrations
(`ergo_bot_migrate`), and starts the web server (port `PORT`, default
8000), a Celery worker, a second worker for the `bot_tasks` queue, beat,
and the bots process. If any one exits, it stops them all.

Pass roles to run a subset: `ergonaut up web bots`.

Without a broker there is no worker or beat. Turns then run inside the
web process, and schedules, self-wakes, worker polling and repo pulls by beat
don't happen, so install Redis for anything beyond trying a bot.

Illustration generation is deliberately unavailable without
`CELERY_BROKER_URL` and a running `ergonaut worker -Q celery,bot_tasks`: it
uses a durable Celery job (170-second soft limit, 200-second hard limit, two
retries) instead of holding an HTTP request open.

Data lives under `DATA_DIR` (default `~/.ergonaut`, `/data` in the image).

## Settings

| Variable | Default | What it does |
| --- | --- | --- |
| `ERGONAUT_BOTS` | `/bot` | bot folders to serve (`:`-separated) |
| `ERGONAUT_PUBLIC_URL` | unset | this server's public URL; turns on webhooks (`<url>/hooks/...`), so Telegram uses a webhook instead of polling |
| `ERGONAUT_DEBUG_USERS` | unset | comma-separated Django usernames allowed to use the devbox debug shortcut; no automatic admin bypass |
| `OPENAI_API_KEY` | unset | also turns on transcription of voice notes and audio attachments (Telegram voice clips) with OpenAI |
| `ERGONAUT_BOTS_PULL_SECONDS` | unset | fast-forward each clean bot checkout from its upstream on this interval, so merged PRs go live |
| `DATA_DIR` | `~/.ergonaut` | embedded database, Redis, Garage, secret key |
| `PORT` | `8000` | web server port |
| `DATABASE_URL`, `CELERY_BROKER_URL`, `S3_ENDPOINT_URL` | unset | external services (see above) |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_STORAGE_BUCKET_NAME` | | S3 credentials when `S3_ENDPOINT_URL` is set |
| `MEDIA_ROOT` | `DATA_DIR/media` under `up`, else `static/uploads` in the app | where attachments are stored without S3. Running the roles as separate containers (Kubernetes) without `up`, point it at a volume every container mounts: the default is inside the image, so each container gets its own copy and a restart wipes it |
| `ATTACHMENT_UPLOAD_MAX_BYTES` | `209715200` (200 MB) | largest file a person can upload to a chat. A proxy in front of Ergonaut (nginx `client_max_body_size`, ingress-nginx `proxy-body-size`) must allow bodies this large too |
| `SECRET_KEY` | generated by `up` | Django secret key; the web refuses the insecure default outside `DEBUG` unless `ERGONAUT_ALLOW_DEFAULT_SECRET=1` |
| `DEBUG` | false | Django debug mode |
| `ERGONAUT_BEHIND_TLS_PROXY` | unset | set to `true` behind a proxy that ends TLS (a Kubernetes ingress): trusts `X-Forwarded-Proto` so logins and CSRF work over https, and marks cookies secure |
| `ERGONAUT_ALLOWED_HOSTS` | any host | comma-separated host names the web answers to (localhost always) |
| `ERGONAUT_CSRF_TRUSTED_ORIGINS` | `BASE_URL` | extra origins (comma-separated) allowed to send writes, outside `DEBUG` |
| `TELEMETRY_METRICS_TOKEN` | unset | outside `DEBUG`, `/metrics/` answers only with `Authorization: Bearer <token>` or an admin's session |
| `TELEMETRY_EXPORTER_PORT` | unset (off) | each role serves its metrics on this port for an in-cluster scrape; see [Metrics](#metrics) |
| `PROMETHEUS_MULTIPROC_DIR` | unset | a directory inside the container for multi-process metrics; needed so Celery's prefork children are counted |
| `TELEMETRY_STATE_COLLECTOR` | `auto` | database gauges (workers, wakes, open messages, queue lengths, agent tokens): `auto` serves them from the web role only, `on`/`off` force it |
| `TELEMETRY_STATE_TTL_SECONDS` | `30` | how long one database snapshot is reused between scrapes |
| `TELEMETRY_CELERY_QUEUES` | `celery,bot_tasks,runpod_maintenance` | Redis queues whose length is reported |
| `SENTRY_BACKEND_URL` | unset | Sentry DSN |
| `ERGONAUT_UPGRADER`, `ERGONAUT_AUTO_UPGRADE_SECONDS` | unset | how and how often to upgrade to new releases; see [Upgrading](#upgrading) |

Which models chats may use comes from a `providers.yaml` at the top of the
bot path; see [Models and providers](building-bots.md#models-and-providers).

Bots read their own secrets (API keys, tokens) from the environment by the
names their bot.yaml and tools use: `engine.api_key_env`, `token_env`,
`ctx.secret("NAME")`, or the SDK default `OPENAI_API_KEY` (plus
`ANTHROPIC_API_KEY` if a bot uses the optional Claude engine).
`ergonaut check` lists any that are missing. Keep them in an env file
outside the bot repo. `FIREWORKS_API_KEY` is the exception: see
[Private inference](#private-inference).

A provider with `transport: cli` needs the Claude Code CLI installed where
turns run (the worker) and logged in, either in its `CLAUDE_CONFIG_DIR` or
with `CLAUDE_CODE_OAUTH_TOKEN`; see
[Claude on your subscription](building-bots.md#claude-on-your-subscription).
An `openai` provider with `transport: cli` needs the Codex CLI there instead,
logged in with ChatGPT (`codex login`, kept in its `CODEX_HOME`); see
[OpenAI on your ChatGPT subscription](building-bots.md#openai-on-your-chatgpt-subscription).

## The web app

Sign in with a Django user. Admins see everything; other users see the
bots whose `permissions.users` include them (or that set none), and only
their own sessions. Only admins can approve tools of bots with the `bash`,
`orca` or `bot_management` plugins. After 10 wrong passwords for one
username (or 50 from one address) in 15 minutes, the web app and `/mgmt/`
refuse logins until the window passes.

The debug shortcut is opt-in. For example, a deployment could set:

```sh
ERGONAUT_DEBUG_USERS=lee
```

Verify the actual authenticated Django username in each deployment before
configuring this; `lee` is only an example. The user must be able to use a
`devbox` bot with orchestration enabled, and the source chat must be their own
(even an admin cannot use the shortcut on someone else's chat). The shortcut
opens a new-thread draft containing a normal private chat link; it does not send
the draft automatically. The link is not a share token and grants no access to
the chat to another user or bot. Devbox can read it only under the existing
same-user linked-chat access rules.
Devbox drafts are stored per account in browser local storage, which is not
protected from someone with access to the browser profile. Previously saved
unscoped devbox drafts are not migrated because their owner is unknown.

- **Workspace and Threads dashboard**: Workspace (`/`) keeps the four most
  recent conversations and links to the full Threads dashboard (`/threads`).
  The dashboard summarizes loaded waiting/review/working/unread conversations;
  each nonzero count jumps to a matching group, including pinned items.
  A delivered bot report marks a never-opened recipient chat unread; opening it
  clears the indicator. Queued reports do not mark a chat unread.
  Pinned, Ready for review, Waiting on you, Working, Idle and Resolved retain
  their order, activity sorting, remembered expansion and Show more behavior.
  Bot filters still use the `bot` URL parameter. New-thread shortcuts and
  pinned files/pages are also visible outside the navigation drawer. PR links,
  worker progress and unread labels remain visible on phones. Pins have named,
  touch-sized controls; fetch failures offer Try again without clearing loaded
  conversations. See the [dashboard design note](dashboard-ux.md).
- **Sidebar and account menu**: the sidebar header's Threads icon opens the
  Threads dashboard; its badge counts threads waiting on you. The Search icon
  opens a dialog for accessible chats and threads, including resolved threads.
  Search matches titles and message text, with title matches first; select a
  result to open the conversation. Use Ctrl+K or Command+K to open search,
  arrow keys and Enter to choose a result, and Escape to close it.
  Bots and their chats and threads remain in the sidebar. History, Costs, Routing,
  and API keys live in the avatar account menu in the top bar, together with theme
  and sign-out actions. The account menu is keyboard accessible; Arrow keys, Home
  and End move between menu items, and Escape closes it.
- **Top bar**: shows where you are: a chat shows its bot and parent thread
  as links, then its title; bot pages show the bot name; the home page shows
  Workspace. When queued or running workers exist, its Work control names
  the active count and opens their status (queued or running) and reported progress,
  including on narrow screens. The usage control summarizes the reported
  window closest to its routing limit; its ring shows usage and a tick marks
  elapsed window time. The dropdown combines synced provider accounts with
  configured routes, showing each reported window's usage, reset countdown and
  elapsed percentage. Missing usage stays unknown; stale snapshots and sync
  failures are marked. The source may report providers without a configured
  route, and does not imply quotas for providers that report none. Links lead
  to Routing and Costs.
- **Narrow screens**: the sidebar becomes a modal navigation drawer. Opening
  it moves focus into the drawer; Tab stays inside it and Escape or its
  backdrop closes it and returns focus to Menu.
- **Chat**: the header shows the bot's name above the thread title (both
  truncate). Use **Rename** in the header (or in the phone's session sheet) to
  set a title shared by everyone who can view the session. Titles are trimmed,
  stripped of control characters, and limited to 200 characters; empty titles
  are rejected, so clearing does not restore automatic naming. A user-set
  title takes precedence over later automatic titles. Beside the actions, a
  token sparkline has one bar per hour for the last six (rolling, newest on the right).
  Each bar stacks the chat's own
  calls (turns, compaction, titles) under attributable coding-agent tokens,
  with recorded totals underneath; hover a bar for its counts.
  It refreshes on new messages and every minute, and sits in the phone sheet
  on narrow screens. It reads `GET /api/sessions/{id}/usage?hours=6`. Select
  the sparkline for six-hour and seven-day bar charts and all-time token-part
  and model breakdowns for that thread. Focus, hover, or select a chart bar
  for its thread and estimated known-agent counts; daily dates are UTC.
  Direct thread calls use recorded request times. **Agent history is incomplete:**
  local-shell aggregates from explicitly owned run transcripts
  (`source=local_shell_run_v1`) are included as recorded figures, and Orca
  watcher scans (`source=orca`, cwd/time matches of agent session files) are
  included as **estimates**, reported separately as `agent_tokens_estimated`
  (`agent_tokens` is the total; history has `all_time.agents_estimated`). The
  UI marks them "~"/"est.". Estimates can double count when workers share a
  worktree and overlap in time; `AgentUsage` stores no cwd, so overlap is not
  flagged. Hourly and daily placement is spread across the worker's active
  span. Native-session events and legacy aggregates are excluded. Zero agent
  tokens does not mean no agent usage; collection is periodic.
  Both usage APIs return `agent_usage_complete: false` and an
  `agent_usage_coverage` object (`excluded`, `estimated`, periodic collection,
  inconclusive zero).
  Undated attributable totals appear only in all-time results.
  These are recorded tokens, not costs or a claim of complete all-token usage. History reads
  `GET /api/sessions/{id}/usage/history` with the same session visibility rules.
  When the chat has a todo list (see
  [Bots](bots.md#todo-lists)), a floating "Todo X/Y" button (done/total) sits
  beside Illustrate above the composer; it shows or hides the list, with each
  item and its status, at the bottom of the chat, and the browser remembers
  the choice. On a phone (640px and under) the site header hides the account
  address (it stays in the menu) and the session title, meta, actions, waiting
  list, workers and pins collapse into one bar. Opening that bar shows them in
  a sheet. The composer is a one-line box, with attach, the model line and
  send on one row. Wider screens keep the full header. The model (with a
  `providers.yaml`) shows in the composer as "Model: Sonnet 5.5"; it opens the
  thread options, where the picker is: an Options dropdown in the header, or
  the top of the phone sheet. Below the picker, an effort slider sets the
  chat's reasoning effort (low, medium, high, xhigh; medium by default) on
  whichever model it is on. The page itself never scrolls: the transcript
  (Markdown rendered) scrolls inside it, opening at the latest message, and
  the composer stays docked at the bottom, above the phone keyboard. The
  transcript shows tool calls you can open, images a
  tool returned under its call, files the bot made where it made them,
  approvals with
  Approve and Deny, suggested replies that appear as soon as the latest reply
  arrives, and need a 700ms press-and-hold to send, file uploads and pasted
  images. A chip fills left to right while it is held; hold Enter or Space for
  the same duration when it has keyboard focus.
  Send while the bot is working to steer the running turn; Stop ends it, and
  Stop & send interrupts it with your message. Pinned files
  and pages open as tabs above the transcript. The transcript follows new
  messages only while you're at the bottom; scrolled up, it stays put and a
  "Jump to bottom" button (or "New messages") takes you back. Sending a
  message always scrolls to the bottom. A long chat loads the newest page
  and keeps a See more button for older ones. Scrolling until that button
  is in the transcript (the same scroller on a phone and on a wide screen)
  loads the next older page; the messages you were reading stay put, and
  the button moves up as they arrive. It stays clickable, shows Loading…
  while a page is in flight, and does not retry a failed load until you
  press it. When there is no older page, the button goes away. When a thread this chat asked for
  something is paused on an approval, the "Waiting on" banner shows the tool
  calls with Approve and Reject, and the chat sits under Waiting on you as
  Blocked, so the approval is answered without opening the other thread.
  Stop also ends a turn that waits for approval, declining its tool calls.
- **Message links**: the link icon after a message's time copies its link
  (`/s/<chat id>#m-<line>`) and outlines the message. Opening a link
  loads older messages back to that line, scrolls to it and highlights it. Paste one to a bot and it reads the
  message with `ergo_chat_history_open_link` (any of your chats, with any
  bot). Outside agents read it with `ergonaut-remote show <link>`.
- **Forwarded messages**: a distinct incoming card names the actual author
  (including a Telegram or bot marker), the forwarding bot, and the linked
  source chat and original time. Forwarding notes and shared files are
  separate from the author's verbatim words; attribution wraps on phones.
  Ordinary bot-to-bot messages, reports and replies name the bot rather than
  the chat owner. Old messages retain their existing presentation.
- **Tool calls**: each call is one header line: status (read aloud as
  running, ok, error or needs approval), the tool name (an `mcp__server__`
  prefix is shown muted; hover for the full name), a short preview of the
  arguments and the time it took. Every call starts folded to that line and
  opens on click or tap, with the arguments as a key/value list (paths, ids and code in monospace;
  long or multiline strings clamped behind "Show more"; short scalar arrays as
  chips; nested values as indented JSON; input that is not a JSON object as
  raw text). "Raw JSON" shows the full arguments, and "Copy" copies the
  arguments or the result. The result is folded behind a one-line summary
  (size and first line) and opens on click, capped in height with its own
  scroll; a failed call's error starts open once the call is. A call you opened
  stays open as the chat streams. The earlier calls of a long run fold into a
  "+N more" row naming the tools, which unfolds them in place. Calls that need
  approval or failed, and thread cards, always show.
- **Thread cards**: work a chat sends to another chat (`ergo_thread_send`,
  `ergo_message_up`) shows as a card instead of a tool call: the chat it went
  to, with the bot's icon, a live status (queued, working, waiting on you,
  done, failed), the reply, and the pull requests that came out of it. The
  card opens that chat. Messaging activity cards clamp notes and message previews
  behind Show more. Model-facing result guidance stays in Tool details. When a
  live request card shows that a queued message has moved on, the call no longer
  shows its old queue position; without live request data the original status
  remains. Workers (`ergo_agent_start`, `orca_start_worker`, `ergo_worker_start`)
  show as badges, never as full-width rows: workers started one after another
  share one line, side by side. A badge has a state dot (running, waiting on
  you in amber, stalled past the plugin's `stall_minutes`, queued, done,
  failed), a short title and the short model ("Haiku 5.5"; "?" for workers
  that never recorded one). Its tooltip has the rest: agent, model, effort and
  tier, how long it has run and since its last output, its latest line, error
  or progress, and PRs. Clicking it opens a terminal view that reads the
  agent's recent transcript or screen from Orca: monospace, escape codes
  stripped, line breaks kept and long lines scrolling sideways, refreshed
  every 5 seconds while it runs and following the end unless you scroll up,
  with the worker's PRs underneath.
- **Activity**: under the chat's title (on a phone, under the session bar,
  which no longer counts workers), one line holds a badge per worker, side by
  side, waiting-on-you first, the same badges as in the transcript. When they
  don't fit, the line scrolls sideways and a "+N" lists every worker. Open
  requests sit behind a toggle on the same line. A reply from another chat
  is one row you can open, the user message whose turn sent work on says
  "Sent to" the chat, and chat ids in a bot's text are links with a status
  dot.
- **Pull requests**: a PR URL in a bot's reply or a worker's result is
  recorded as a file in that chat (see [attachments.md](attachments.md)),
  shown as a chip with its live state (open, draft, merged, closed) and CI.
  Ergonaut reads the state with `gh` every minute (`refresh-pull-requests`).
- **Files** panel: the chat's files and pull requests; files can be pinned, downloaded and archived.
- **Bot page**: description, instructions and skills (as Markdown), schedules with their next run, recent
  jobs, tables with a row browser, the bot folder's files, and for a bot
  with `bot_management`, its proposed changes with diffs and Merge, Close
  and Discard.
- **Memory**: the bot's knowledge base articles, rendered as Markdown.
- **Sessions**: every session, searchable, including threads.
- **Costs**: usage for the last 7, 30, or 90 UTC calendar dates, including
  today so far, optionally filtered by bot.
  One row of headline figures: estimated bot spend and calls, bot tokens and
  cache hit rate, the share of bot tokens on a subscription, agent workers
  with their project and token counts, and what the agents' tokens would cost
  at list price. Below them are daily bot spend and one breakdown card with
  tabs: **Projects**, **Agents**, **Threads**, **Bots**, **Models** and **Call
  types** (the tab is remembered per browser). Each row shows a thin bar whose
  length is its share of the largest row and whose colors are its token mix
  (input, cache writes, cache reads, output; hover for the counts and what each
  part cost), plus tokens, cache hit and cost. Rows with children expand:
  a project lists its agent workers, a bot its threads, chat replies their
  bots. The first eight rows show, with **Show all** for the rest.
  A project is every worktree and clone of one git remote, recorded on each
  Orca agent worker by its usage scan (see [Bots](bots.md#orca)); workers
  from before that show under "(no project recorded)" until
  `ergonaut manage agent_projects` looks theirs up. Agents run on
  subscriptions, so their cost is a list-price equivalent, kept apart from bot
  spend. Claude CLI subscription calls show `sub` instead of dollars and are
  excluded from estimated bot spend. Admins see everyone's calls and agent
  workers; others see their own.
- **Routing & capacity**: for chats on an Auto model and Orca workers started
  with a tier. The top bar is the **source sync** health (healthy, stale,
  partial, failed or no data yet), the last successful sync time, and
  **Refresh limits**, which runs `omp usage --redact --json` now. A Celery
  beat task runs the same sync every 5 minutes
  (`ERGONAUT_USAGE_SYNC_SECONDS`, `0` turns it off). **Provider windows**
  has a card per account (Claude, Codex, Grok) with its 5-hour and 7-day
  windows: percent used, reset countdown, and a meter whose dark tick marks
  the elapsed share of the window (fill past the tick is faster than an even
  rate), plus any scoped window the account reports (Claude's Fable weekly,
  Grok Build). A window the provider does not report, or that has not synced,
  is **Unavailable**, never 0%. Values older than 15 minutes keep their number
  but show a **Stale** badge with the time they were observed; a provider whose
  sync failed shows the error. When omp has disabled an account's login (an
  expired OAuth refresh token, say), the error says so: sign in to that
  provider again in omp on the Ergonaut host. **Pay-per-token providers** lists API-key
  providers separately: chats can use them when their tier lists them,
  but coding agents use subscriptions only. **Tiers** shows every configured
  tier (including custom names, not just `small`, `medium`, `large` and `xlarge`) and the
  model each tier picks now; skipped candidates are struck through with the
  reason. Tier names are non-empty single path segments, selected in chats
  as `auto/<tier>`. The priorities in plain words, the compiled rules with
  each window's label, and recent switches are shown below. Admins can edit
  the priorities; the text is saved in the database and replaces the bot
  repo's `routing.md` until **Use routing.md**. The data is
  `GET /api/routing` (`PUT` and `DELETE` to save or reset the text;
  `POST /api/routing/refresh` runs the usage sync and returns the page). A turn a
  provider refused at its limit, or that the model declined (a safety
  refusal), offers **Retry on** the tier's next model in the chat, never on
  its own.
  To omit a window from the capacity cards and top-bar usage display for a
  particular omp account, set `hidden_usage_windows` in `providers.yaml`, for
  example `hidden_usage_windows: {anthropic: [five_hour], openai-codex: [five_hour]}`.
  Keys are account IDs and stored window keys, not provider types or durations.
  This only changes display; reported measurements and routing rules remain intact.

Django's admin is at `/mgmt/`. The API is at `/api/` with docs at
`/api/docs`.

### Pages

Pages in the viewer (pins, chat files, `/pages/view?session=<id>&pin=<path or id>`
for "Open in a new tab") use two routes:

- `POST /api/bots/<bot>/actions/<name>` runs a [page action](bots.md#page-actions)
  as the logged-in user (or API key). The body is
  `{args, page, session_id, approval}`; the answer is `{"result": {...}}`, or
  `{"needs_approval": true, "preview": "...", "approval": "<token>"}` for an
  action that needs a confirm. Every call is stored as a `PageActionCall`,
  listed in Django admin.
- `GET /api/bots/<bot>/tables/events?tables=A,B[&since=<fingerprints>]` is a
  server-sent event stream of table changes for [live refresh](bots.md#live-refresh).
  Each event is `{"changed": [...], "fingerprints": {...}}`; the first is a
  baseline, or a catch-up when `since` is given. A fingerprint is a table's row
  count, latest `updated_at` and highest id. With `REDIS_URL` set, the stream
  wakes on notices published on the `ergonaut:tables` channel (payload
  `<bot>:<Table>`); without Redis it checks every second. Without Redis, a
  table changed only by `.update()` plus `touch()` shows up when something
  else moves its fingerprint.

Bot-folder `.jhtml` pages are served sandboxed, like chat pages (opaque
origin, no cookies, no direct API calls). Their relative asset references are
rewritten to `/api/bots/<bot>/assets/<token>/<path>`, where the token is a signed
path segment valid for an hour for that user and bot folder. It never serves
`.jhtml` files, and allows cross-origin loading so module scripts and CSS
`url()` work from the opaque origin.

### Request performance

With `TELEMETRY_METRICS_ENABLED` (on by default), responses include
`Server-Timing`: `total`, `db`, `db_queries`, and measured page phases.
`session_lookup` covers permission-scoped session/status lookups, `history`
covers the requested message window, `serialization` covers call normalization,
and `sidebar` covers navigation or thread accessory/status assembly. Framework
JSON encoding and middleware overhead remain in `total`, not `serialization`.
Database time measures SQL execution, not Python model/JSON conversion.
Streaming responses measure setup only; their bodies are never consumed for
telemetry. Buffered response bytes are measured before compression.

The protected `/metrics/` endpoint exposes the existing
`ergonaut_http_requests_total` and `ergonaut_http_request_duration_seconds`,
plus `ergonaut_http_request_db_queries`, `ergonaut_http_request_db_duration_seconds`,
`ergonaut_http_request_phase_duration_seconds`, and `ergonaut_http_response_size_bytes`
histograms (`TELEMETRY_NAMESPACE` changes the prefix). Labels contain route
templates, an allowlisted HTTP method, and fixed `host="all"`; the counter also
has HTTP status and the phase histogram has one of the four phase names.
Unresolved paths use `unmatched`. No usernames, session/bot IDs, request bodies,
SQL text/parameters or message contents are recorded.

For example, after configuring an authorized Prometheus scrape:

```promql
histogram_quantile(0.95, sum by (le, route) (rate(ergonaut_http_request_duration_seconds_bucket[5m])))
sum by (route, phase) (rate(ergonaut_http_request_phase_duration_seconds_sum[5m]))
sum by (route, status_code) (rate(ergonaut_http_requests_total{status_code=~"5.."}[5m]))
```

Each web process has its own in-memory registry. Scrape each pod directly, not
the load-balanced Service, and aggregate in Prometheus; a single-process
cumulative mean is not a fleet percentile. Configure a dedicated scrape bearer
token through the deployment's secret/GitOps workflow rather than an expiring
admin cookie. Neither enabled metrics nor a healthy scrape proves that pages
are fast or usable. Browser Network timing separates TTFB, transfer and client
rendering; `Server-Timing` explains the server portion.

### Metrics

Every role can serve Prometheus metrics on its own port: set
`TELEMETRY_EXPORTER_PORT` (Octo uses 9464) and the web (uvicorn), the Celery
worker and beat parents and `ergonaut bots` each start a small HTTP server on
it at startup. The port is not the web port, so neither the Service nor the
Ingress reaches it; scrape the pods directly (Octo: a `PodMonitor` in
`boundcorp/infra-octo` `kubernetes/apps/ergonaut/app/podmonitor.yaml`, which
also adds a `role` label from the pod's `app.kubernetes.io/component`). The
public `/metrics/` route keeps its token rule.

With `PROMETHEUS_MULTIPROC_DIR` set, every process writes its metrics to that
directory and the exporter sums them, so the Celery prefork children count.
When a child exits (`--max-tasks-per-child`), its counters and histograms are
folded into `*_archive.db` files, so the directory stays small. Keep the
directory in the container's own filesystem (not a volume), so a restart
starts it empty.

What's measured (prefix `ergonaut_`; labels never include chat, thread, user
or worker IDs, or any text):

| Metric | Labels | What |
|---|---|---|
| `llm_calls_total` | bot, kind, engine, model, status | structured call runs (bot turns; a resumed approval is a second run) |
| `llm_call_errors_total` | bot, engine, model, category | failed runs by error category |
| `llm_call_duration_seconds` | bot, kind, status | run wall time, tools included |
| `llm_calls_in_progress` | bot, kind | runs executing now |
| `llm_requests_total` | bot, engine, model | model responses |
| `llm_tokens_total` | bot, engine, model, type | `input`, `output`, `cache_write`, `cache_read`, `reasoning` (part of output) |
| `llm_cost_usd_total` | bot, engine, model | estimated cost from list prices |
| `tool_calls_total`, `tool_call_duration_seconds` | tool, outcome | every tool dispatch (`unknown` for a tool no toolkit has) |
| `workers_started_total`, `workers_finished_total` | bot, function, agent, model (, status) | workers: `agent:orca`, `agent:local_shell`, `task:<name>` |
| `worker_duration_seconds`, `worker_polls_total` | bot, function (, status) | lifetime and watcher steps |
| `thread_messages_total` | source | async messages queued: person, bot, reply, wake, recurring_wake, worker, event |
| `wakes_scheduled_total`, `wakes_fired_total`, `recurring_wake_occurrences_total` | bot (, status) | self-wakes |
| `schedule_runs_total`, `schedule_runs_finished_total` | bot, schedule (, status) | bot.yaml schedules |
| `celery_task_{started,succeeded,failures,retries}_total`, `celery_task_latency_seconds` | task_name | Celery tasks |
| `celery_task_published_total` | task_name | tasks this process sent (in beat: periodic tasks fired) |
| `http_*` | see [Request performance](#request-performance) | web requests |

From the database, cached for `TELEMETRY_STATE_TTL_SECONDS` and served by the
web role only (so two web replicas report the same values: aggregate with
`max by (...)`): `workers{bot,function,status}` (queued/running),
`wakes_pending{bot}`, `recurring_wakes{bot,status}`,
`thread_messages_open{bot,status}`, `celery_queue_length{queue}`,
`agent_tokens_total{bot,source,agent,model,type}` and
`agent_requests_total` (coding agents' own session files, as the worker
watchers record them), plus `state_up` and `state_read_seconds`.

Turns, tools and workers are observed through `django_ergo.signals`
(`structured_call_started`, `structured_call_finished`, `tool_call_finished`)
and `post_save` on the library's models; any host can connect to the same
signals.

The Grafana dashboard is `ergonaut/docs/dashboards/ergonaut-overview.json`
(rows: Overview, Tokens & cost, Assistants & turns, Agents & workers, Async &
Celery, HTTP & process; variables bot, model and role). The
`Sync Grafana Dashboards` workflow upserts it into Grafana on every push to
`main` that changes it, as in the BoundCorp cookiecutter; it needs the repo
secrets `GRAFANA_URL`, `GRAFANA_SA_TOKEN` and
`GRAFANA_PROMETHEUS_DATASOURCE_UID` (optionally `GRAFANA_FOLDER_UID`, or the
`GRAFANA_FOLDER_TITLE` variable, default "Ergonaut").

## Re-login of CLI logins

Staff can redo a broken CLI login (omp providers, the Claude CLI, the Codex CLI) from
`/relogin/?bot=<bot>&store=<key>`, with no ssh and nothing pasted into chat. The commands come
from a fixed allow-list. See [relogin.md](relogin.md).

## API keys

Scripts and agents use the API with a key instead of a login:
`Authorization: Bearer ergo_...`. A key acts as the user it belongs to, with
the same access, and needs no CSRF token. Make one under **API keys** in the
account menu (it is shown once), or on the server:

```bash
ergonaut manage api_key create lee@example.com --name rigel-claude   # prints the key
ergonaut manage api_key list
ergonaut manage api_key revoke <id>
```

Only a hash is stored. Keys are made and revoked from a signed-in session
(`/api/auth/keys`), not with another key. Make one per place a key is used
so each can be revoked alone. The [`ergonaut-remote` command](agent-skills.md) uses them.

## Reloading

Ergonaut fingerprints the bot folders and reloads a bot when its files
change: prompts, bot.yaml, skills and tools are live on the next turn. A
bot folder that fails to load is skipped and its last good version kept;
admins see the error in the sidebar. Long-running plugins (Telegram
polling) only pick up a new bot when `ergonaut bots` restarts.

## Restarting

A restart of the web or worker processes ends every turn in progress, in
every chat. Wait for idle first:

```bash
ergonaut manage wait_idle --quiet-for 30 && systemctl restart ergonaut   # or your run script
```

`wait_idle` exits once no turn is running and no worker is queued or
running (`--quiet-for` waits until nothing has run for that many seconds in
a row), or fails after `--timeout` (30 minutes by default).
`--ignore-workers` waits for turns only: a polling worker survives a
restart (beat resumes it), but one in the middle of a step loses that step.
Thread messages that were waiting are redelivered. A bot's pending self-wake
(`ergo_wake_later`) is a database row, so it fires after the restart; one that
had already fired is never sent again.

Telegram messages and albums accepted but not started survive a bots-process
restart and are rebuilt from their saved jobs. A turn interrupted after its
durable execution claim is not automatically repeated: once its session lock
is free, recovery warns the chat that actions may already have completed and
marks the jobs failed. Wait for idle before restarting to avoid uncertain
tool outcomes; see [Telegram outages](bots.md#telegram).

Telegram runtime notices (an upload that may already be in the chat, a
refused delegated or resumed request) are database rows too. Beat's
`sweep_telegram_notices` (every minute, each bot with a Telegram plugin)
posts the ones still due with bounded backoff and sends one honest follow-up
for a notice whose post died mid-way, so a webhook bot's quiet room is not
left waiting for its next message; see
[the room policy contract](telegram-room-policy-contract.md) §3.3.

External service requests ([service intake](service-intake.md)) run as
Celery tasks too: `SERVICE_REQUEST_RUNNER` is
`ergonaut.apps.bots.tasks.queue_service_request`, one
`ergonaut.run_service_request` task per admitted request (claimed once, so
a duplicate delivery runs nothing). Beat's `sweep_service_requests` (every
minute) re-dispatches admitted requests whose task was lost, settles open
ones whose turn ended without settling (a killed worker, a refused resume),
never re-runs a request that started a turn, and refreshes the Studio render
bridge jobs that follow those requests.

A Studio image job whose turn ended without queueing anything stays
`uncertain`. An operator can close it for good with `ergonaut manage
studio_close_no_work --job <id>` (a dry run unless `--apply`); see
[the no-work closure runbook](studio-no-work-fence-rollout.md).

With Celery a restart is gentler on workers than that suggests: each worker
is a database row plus one short Celery step at a time, a step in flight
finishes during Celery's warm shutdown, and beat's `resume_workers`
reschedules any worker whose next step is over 3 minutes late. A worker whose
real work runs outside Ergonaut (an Orca agent in another pod) isn't touched
at all. Such a deployment can stop the automatic upgrade from waiting for
workers with `ERGONAUT_UPGRADE_WAIT_FOR_WORKERS=0`.

## Deploy watches

Bots can ask to be told when a commit is running on this server
(`ergo_notify_when_live`, see [deploy watches](bots.md#deploy-watches)).
Every long-running process reports the revision it was built from
(`ergonaut/runtime_report.py`):

| Role | Process | Ready when |
| --- | --- | --- |
| `web` | uvicorn (`ergonaut.asgi`) | the app has loaded (migrations ran before it) |
| `celery` | a Celery worker consuming `celery`, `turns` or `ERGONAUT_TURN_QUEUE` | the worker is consuming (`worker_ready`) |
| `bot-tasks` | a Celery worker consuming `bot_tasks` | the same |
| `beat` | Celery beat | beat has started |
| `bots` | `ergonaut bots` | every bot has loaded |

A worker on any other queue reports that queue's name with dashes as its role
(`runpod-maintenance`), which watches don't require. A worker consuming several
kinds of queue (`ergonaut up`) reports each role.
The revision is `/app/BUILD_REVISION`, which the image's build writes from the
`ERGONAUT_VERSION` build argument (the image also carries it as the
`org.opencontainers.image.revision` label); without that file, the same lookup
as upgrades (`ERGONAUT_VERSION`, pip's `git+` record, the checkout's HEAD).
Reports are refreshed every 30 seconds and withdrawn on a clean shutdown; a
process killed without one stops counting after two minutes.

A short SHA is resolved with GitHub (the upgrade repository and token), and
an image digest (`sha256:...`) by reading that image's config from the
registry (`ERGONAUT_IMAGE`, default `ghcr.io/boundcorp/ergonaut`; for GHCR the
GitHub token is used to pull). A running commit newer than the target counts
when GitHub's compare API says it contains the target.

| Variable | Default | What it does |
| --- | --- | --- |
| `ERGONAUT_LIVE_ROLES` | `web,celery,bot-tasks,beat,bots` with a broker, else `web,bots` | roles that must all run a revision; empty turns watches off |
| `ERGONAUT_LIVE_WATCH_EVENT_SETTLE` | `""` (`False`) | set `1`/`true` to settle pending deploy watches immediately when a pod's readiness or withdrawal makes the revision live; set `0`/unset to roll back to 30s beat polling only (no DB migration) |
| `ERGONAUT_ROLE` | from the process | comma-separated roles this process reports instead |
| `ERGONAUT_RUNTIME_REPORT_SECONDS` | `30` | report interval; `0` stops this process reporting |
| `ERGONAUT_BUILD_REVISION_FILE` | `/app/BUILD_REVISION` | where the baked revision is read |
| `ERGONAUT_IMAGE` | `ghcr.io/boundcorp/ergonaut` | registry and repository for digest lookups |

A deployment that runs a role not in the list (the voice bridge, RunPod
maintenance) doesn't hold watches back; one that leaves out a listed role must
set `ERGONAUT_LIVE_ROLES`, or no revision is ever live there.

## Upgrading

Ergonaut can upgrade itself when a new release of django-ergo is published
on GitHub. The steps are fixed and only the last one is pluggable:

1. Find the running commit: `ERGONAUT_VERSION` (the image sets it to the
   commit it was built from), else the commit pip recorded for a `git+`
   install, else the HEAD of the checkout Ergonaut runs from.
2. Find the newest release (not a draft or prerelease) and ask GitHub
   whether it is ahead of the running commit. An instance that is up to
   date, or runs a newer commit, is left alone.
3. Wait until no turn or worker is running (the `wait_idle` gate).
4. Hand the release to the upgrader.

```bash
ergonaut upgrade --check      # running commit, latest release, whether it's newer
ergonaut upgrade              # wait for idle (--timeout), then upgrade
ergonaut upgrade --status     # the last check and attempt
```

The bottom of the web app's sidebar shows the running commit and its date,
and a notice when a newer one is out. Admins also see when the last check
ran, what it found, and a failed upgrade's error. The last check and attempt
are kept in Redis (`ergonaut:upgrade:state`), or `DATA_DIR/upgrade.json`
without it. GitHub calls use `GITHUB_TOKEN`, `GH_TOKEN` or the logged-in
`gh` CLI's token when there is one.

With `ERGONAUT_AUTO_UPGRADE_SECONDS` set (say `900`), beat runs the same
check on that interval. A busy instance waits up to a minute (`ERGONAUT_AUTO_UPGRADE_WAIT_SECONDS`) and is checked
again next time; a release whose upgrade failed is retried after six hours
(or with `ergonaut upgrade --force`).

| Variable | Default | What it does |
| --- | --- | --- |
| `ERGONAUT_UPGRADER` | unset (no upgrades) | `systemd`, `command`, or your own upgrader as `package.module:Class` or `/path/to/file.py:Class` |
| `ERGONAUT_AUTO_UPGRADE_SECONDS` | unset | check for a new release on this interval (needs beat) |
| `ERGONAUT_UPGRADE_REPO` | `boundcorp/django-ergo` | where releases come from (a fork) |
| `ERGONAUT_UPGRADE_CHANNEL` | `releases` | `releases`, or `branch:main` to follow a branch's head |
| `ERGONAUT_AUTO_UPGRADE_WAIT_SECONDS` | `60` | how long each automatic check waits for a 20-second gap with no turn running before giving up until the next check |
| `ERGONAUT_UPGRADE_WAIT_FOR_WORKERS` | `1` | `0` makes the idle gate wait for bot turns only, not queued or running workers |
| `GITHUB_TOKEN` or `GH_TOKEN` | the `gh` CLI's login | GitHub API token; without any, 60 requests an hour |

### systemd

For Ergonaut run from a git checkout under systemd, for example this unit
running `ergonaut up`:

```ini
# /etc/systemd/system/ergonaut.service
[Service]
User=ergonaut
WorkingDirectory=/srv/django-ergo/ergonaut
EnvironmentFile=/etc/ergonaut.env
ExecStart=/srv/django-ergo/ergonaut/.venv/bin/ergonaut up
Restart=always
KillMode=mixed
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
```

```bash
ERGONAUT_UPGRADER=systemd
ERGONAUT_AUTO_UPGRADE_SECONDS=900
```

The `systemd` upgrader checks out the release's commit (refusing if the
checkout has local changes), reinstalls it into the running virtualenv
(`uv pip` or `pip`, `-e .[legacy,bots] -e ergonaut`), rebuilds the frontend
with `npm ci && npm run build`, and runs `systemctl --no-block restart
ergonaut`. If the install fails, the checkout goes back to the old commit.
`ergonaut up` and `ergonaut web` run the migrations as they start.

| Variable | Default | What it does |
| --- | --- | --- |
| `ERGONAUT_SYSTEMD_UNITS` | `ergonaut` | units to restart (space-separated, or a target) |
| `ERGONAUT_SYSTEMD_USER` | unset | `1` for user units (`systemctl --user`) |
| `ERGONAUT_SYSTEMD_RESTART` | unset | your own restart command instead, e.g. `sudo systemctl restart ergonaut` |
| `ERGONAUT_UPGRADE_CHECKOUT` | the checkout Ergonaut runs from | the django-ergo checkout to move |
| `ERGONAUT_UPGRADE_EXTRAS` | `legacy,bots` | django-ergo extras to install |
| `ERGONAUT_UPGRADE_FRONTEND` | `1` | `0` skips the frontend build |

A system unit's own user can't restart it without permission: run it as a
user unit, or allow the restart with a sudoers line or a polkit rule and set
`ERGONAUT_SYSTEMD_RESTART`.

### Your own upgrader

Experimental admission-drain integration is default off and refuses external
upgrade handoff when enabled. See [admission behavior and remaining
activation requirements](admission-drain.md).

`command` runs `ERGONAUT_UPGRADE_COMMAND` in a shell with
`ERGONAUT_UPGRADE_TAG`, `ERGONAUT_UPGRADE_SHA`, `ERGONAUT_UPGRADE_REPO` and
`ERGONAUT_UPGRADE_URL` set. For more, subclass `Upgrader`, for example in
your bot repo, to roll out a Kubernetes deployment:

```python
# deploy/upgrader.py; ERGONAUT_UPGRADER=/bot/deploy/upgrader.py:KubeUpgrader
import subprocess

from ergonaut.upgrades import Release, Upgrader


class KubeUpgrader(Upgrader):
    name = "kubernetes"

    def upgrade(self, release: Release) -> str:
        image = f"ghcr.io/you/ergonaut:sha-{release.sha}"
        for deployment in ["ergonaut-web", "ergonaut-worker", "ergonaut-beat", "ergonaut-bots"]:
            subprocess.run(["kubectl", "set", "image", f"deployment/{deployment}", f"*={image}"], check=True)
        return f"rolling out {release.tag}"
```

`upgrade(release)` runs after the idle gate, in a Celery worker or in
`ergonaut upgrade`, and may restart the process it runs in. Return a line
saying what it did; raise `NotReady` when the release can't be installed
yet (its image isn't published), so the next check tries again; raise
anything else to report a failure. Override `current_version()`
if the running commit is known some other way (the deployed image tag).

## Development

In `ergonaut/`:

```bash
make venv                         # Ergo editable from .. plus Ergonaut
source .venv/bin/activate
ERGONAUT_BOTS=../examples/hello ergonaut up
cd frontend && npm run dev        # Vite on :3000, proxying /api and /mgmt to :8000
make test                         # Ergonaut's tests
make format
```

Edits to Ergo under `src/` and to Ergonaut's Python are picked up when you
restart `up`; the Vite dev server reloads the frontend as you edit.
`make dev` runs the same stack in Docker Compose instead (Postgres, Redis,
Garage, worker, beat, Vite and Caddy; app at http://localhost:2228).

## Containers

The Dockerfile builds from the repo root:

```bash
docker build -f ergonaut/Dockerfile --target release -t ergonaut .
```

The image is the app alone: run it next to Postgres, Redis and S3 storage
(set `DATABASE_URL`, `CELERY_BROKER_URL` and `S3_ENDPOINT_URL`), one
container per role, as in Production below. It includes an agent toolchain
for bots that shell out: `git`, `openssh-client`, `gh`, Claude Code (`claude`), `omp` (with Bun) and the Orca
CLI (`orca`). Orca is a pinned Linux AppImage (`ORCA_VERSION`,
`ORCA_LINUX_APPIMAGE_SHA256` build args), checksum-verified, extracted to
`/opt/orca`. Pushes to `main` publish the `release` image to
`ghcr.io/boundcorp/ergonaut` as `sha-<commit>` and move the `main` tag to it,
once a smoke test (`ergonaut up` with `examples/hello`) passes. The
all-in-one `aio` image, which bundled Redis and Garage, is gone; run
`ergonaut up` on a host instead.

## Production

Run the `release` image as separate workloads with external Postgres
(with pgvector), Redis and S3:

| Workload | Command | Replicas |
| --- | --- | --- |
| web | `ergonaut web` (or `infra/prod/start-uvicorn.sh`) | any (two or more for rolling updates) |
| worker | `ergonaut worker -Q turns,celery,bot_tasks` (or `infra/prod/start-celery-worker.sh`) | any |
| turn worker (recommended) | `celery -A ergonaut worker -Q turns --prefetch-multiplier 1` with `ERGONAUT_TURN_QUEUE=turns` on every workload | any |
| beat | `ergonaut beat` | exactly one |
| bots | `ergonaut bots` | exactly one |
| RunPod maintenance (opt-in) | `celery -A ergonaut worker -Q runpod_maintenance --concurrency=1` (or `infra/prod/start-runpod-maintenance.sh`) | one independent supervised consumer on the rental host |

Turns (a user's message, an approval answer, a bot-to-bot delivery) go to
`ERGONAUT_TURN_QUEUE`, default `celery`. Set it to `turns` on every workload,
together with a worker consuming `turns`, so a message never waits behind
maintenance tasks or the `celery` queue's backlog: each turn holds a worker slot
for its whole model run, so size that worker's concurrency for the turns you
expect at once. At most one inbox turn and one delivery per session wait in the
broker at a time, a turn task is killed after `ERGONAUT_TURN_TIME_LIMIT_SECONDS`
(default 3600), and beat's `redispatch-inboxes` gives a turn to any message left
over a minute in an idle chat's inbox with none queued (its task was lost).

Beat's `recover-dead-turns` fails abandoned turns once their heartbeat is over
ten minutes old and their Redis turn lock is gone. It also fails any delivered
thread message whose latest attempt was recovered this way, including messages
orphaned by earlier versions, and sends the normal delivery-failure reply to its
sender. Recovery takes the recipient's turn lock and rechecks the attempt before
settling a message; queued work, retries and pending approvals remain intact.
This prevents a crashed delivery from indefinitely blocking thread resolution.

Enabling the [native RunPod plugin](runpod.md) additionally requires its private
server policy, migrations and the same durable rental filesystem/credential
binding on the controller and maintenance consumer. Beat schedules maintenance
every minute even if a bot or its Worker disappears. `ergonaut up` does not
start this optional consumer: install it explicitly before enabling rentals.
No Kubernetes Job or bot-folder schedule substitutes for it.

Mount or check out the bot repo at `ERGONAUT_BOTS` in every workload, run
`ergonaut manage ergo_bot_migrate <bot paths>` on deploy (`web` only runs
Django's own migrations), and set `ERGONAUT_PUBLIC_URL` so channels use
webhooks. With `ERGONAUT_BOTS_PULL_SECONDS`, each workload's checkout must
be able to pull.

To keep the web app answering through an upgrade, run two or more web
replicas and roll them one at a time (on Kubernetes, `maxUnavailable: 0`,
`maxSurge: 1`) with a readiness check on `GET /api/healthz`, so the old pods
serve until a new one is ready. Workers end the turns they are running
when they stop, so gate the rollout with the upgrade's idle check (above),
or `ergonaut manage wait_idle` in a pre-stop hook with a long enough grace
period.

## Private inference

A private pool (`private_pools` in providers.yaml; see
[Bot reference](bots.md#private-inference)) sends to Fireworks with the
key in `FIREWORKS_API_KEY`, for the bots it lists in `allowed_bots` only.

### Provisioning the key

Inject `FIREWORKS_API_KEY` into the Ergonaut runtime through the
deployment's secret mechanism. Never put it in a bot.yaml, providers.yaml,
this repo, omp config or a `local_shell` secret.

- **Kubernetes**: a dedicated Secret, referenced by the Ergonaut
  deployment. For Boundcorp that's in `boundcorp/infra-octo`, referenced
  from `kubernetes/apps/ergonaut/app/deployment.yaml`, encrypted with SOPS
  per that repo's convention. Workers run turns; the web also needs it,
  since picking a private model for a chat fails with 409 while it isn't
  set.
- **systemd**: an `EnvironmentFile` readable only by the service, for
  example `EnvironmentFile=/etc/ergonaut/fireworks.env` owned by root with
  mode 0600.

Rotate the key through the same mechanism, then restart (after
`ergonaut manage wait_idle`). The engine reads the variable at send time,
so nothing else holds a copy.

### Enabling

Add the pool with `enabled: false`, the bots in `allowed_bots`, and a
`daily_usd_cap`. Provision the key (a new variable needs a restart), then
set `enabled: true`; providers.yaml reloads like the bot folders. A pool
without the key, or still disabled, refuses every send; nothing falls back
to a public model.

### API

- `GET /api/bots/<bot>/models` has a `private_models` list, separate from
  `models` and only for a bot a pool allows. Each entry has `id`
  (`personal/<alias>`), `label`, `engine_type` (`fireworks`), `billing`
  (`api`), `default`, and `available` (the pool is enabled and the key is
  set).
- `POST /api/sessions/<id>/model` (and a new thread's `model`) with a
  private selector returns 403 for any other bot, or when the pool is
  disabled, and 409 when the key isn't set.
- `GET /api/costs` has a `private` block: API-billed pool requests from the
  `InferenceRequest` ledger, by pool, provider, exact model and bot, with
  requests, sent attempts, prompt, cached, output and reasoning tokens,
  cost, `unknown_cost_requests` (sent, but no price or usage, so cost
  unknown rather than 0) and `unsettled_reserved` (worst-case reservations
  still held for those). It's a billing view: those calls are already in
  the totals. Admins see everyone's; others see their own.
- `GET /api/costs` also returns `since`/`until`/`timezone` (one explicit UTC
  window, frozen per request: `days` UTC dates ending with today's partial
  day, so `by_day` sums to the totals) and an `estimate` block: model-table
  token estimates for `bot` calls (including subscription CLI calls), `agents`
  and `combined`. Aggregated tokens cannot recover per-request long-context
  surcharges, so these estimates are not exact equivalents. `total.cost`
  uses recorded or estimated API spend and excludes subscription costs; it is
  not a verified bill. Actual billed amounts are unknown without reconciliation.
  Neither view is an invoice or subscription quota. Each scope gives uncached
  input, writes, reads, output, the `cache_denominator` (uncached input +
  writes + reads, output excluded) with `cache_hit` null when it is 0,
  per-part costs, and priced vs `unpriced_*` rows, tokens and models. Costs
  cover priced rows only. `no_usage_rows` counts rows with no token data;
  their usage and cost are unknown, not confirmed zero.
  Agent rows are lifetime totals of workers active in the window, not
  clipped: `exact_window` is false, rows carry `first_at`/`last_at`/`spillover`,
  and the scope reports `spillover_rows`/`spillover_tokens`. The page's
  estimate cards show all of this. A high cache hit rate is not a matching
  saving: writes and output are priced separately.

The web app's model picker and Costs page don't show `private_models` or
the `private` block yet.

### Residual risks

- The key is in the Ergonaut process's environment. Code running in that
  process or as the same OS user (a Python tool, a bash command reading
  `/proc`) can read it; stripping `FIREWORKS_*` from subprocesses and
  `ctx.secret()` is defense in depth, not a sandbox.
- Bash and login shells can read shell startup files, so don't keep the key
  in one for the service user.
- Orca remote workers' own environments are outside Ergonaut's checks.
- omp and Orca can't enforce a private model for a coding agent, so agents
  refuse private models altogether.

### Phase 2

A separate, credential-isolated private inference service: its own
workload and service user, the key mounted only there, signed short-lived
grants from Ergonaut, and network egress limited to Fireworks. The bot and
tool processes then never see the key.

The Costs page also shows a passive cost-ledger panel from `GET /api/costs/ledger`:
per category and currency, unknown amounts shown as unknown, reservations and
subscription/API-equivalent values marked not spend, plus the declared source
coverage. See [cost-ledger.md](cost-ledger.md).

Chats can be marked permanent or have permanence removed from the chat options
menu. Removing permanence requires an interactive session; API keys cannot remove
it because they may be used by bot tools. Permanent chats cannot be resolved or automatically archived; pinning,
activity state, and clearing completed todos are independent. Configured
`permanent_chats` IDs are initialized on bot load. An explicit user choice persists
across subsequent configuration reloads and restarts.

### Isolated analysis runtime settings

Analysis remains off by default. After separately approved runtime acceptance,
Ergonaut reads `ERGO_ANALYSIS_ENABLED`, `ERGO_ANALYSIS_CONTROLLER_URL`,
`ERGO_ANALYSIS_CONTROLLER_KEY`, optional `ERGO_ANALYSIS_CONTROLLER_CA_FILE`, and
`ERGO_ANALYSIS_RETENTION_DAYS` (1–365, default 30). The key is UTF-8 text matching
the controller key bytes exactly. The CA setting names a mounted public PEM
bundle; certificate and hostname verification remain required, with no ambient
proxies or redirects. Invalid booleans, retention or CA configuration fail closed
without including their contents in errors.

Enabling adds a daily 03:00 Celery beat task using `cleanup_analysis`; disabling
makes even an already queued cleanup task a no-op before database/network work.
Cleanup requires controller-confirmed retirement and preserves active execution
and transfer fences. See [the analysis rollout plan](isolated-analysis-plan.md)
for the unresolved B7 container-log quota gate and all infrastructure approvals.

The Pools funding controls also inspect and set explicit recurring UTC weekly (ISO week)
provider consent. Admin account assertions are separate from funding; provider
caps aggregate every bot, thread, model and key. Existing cumulative grants stay
cumulative unless new recurring funding is explicitly approved. See
[Recurring provider budgets](model-pools.md#recurring-provider-budgets-utc-iso-weeks)
for versioned API schemas, migration behavior and the conservative treatment of
historical/unknown exposure. No provider consent or account state is created by
installation or config alone.

## One OpenAI key for the whole host

Set `ERGONAUT_OPENAI_API_KEY_ENV` to the name of the environment variable that
holds the OpenAI key (for example `BOUNDCORP_ORG_OPENAI_KEY`). Ergonaut then
sets `DJANGO_ERGO["OPENAI_API_KEY_ENV"]`, and every OpenAI consumer without its
own selector uses that variable: the default chat engine (always built with an
explicit `api_key`), embeddings (`EMBEDDING_PROVIDER_CONFIG["api_key_env"]`),
voice, and audio transcription. A missing or empty variable refuses; the old
`OPENAI_API_KEY` is never consulted. Per-consumer selectors
(`VOICE_OPENAI_API_KEY_ENV`, a bot's `api_key_env`, a provider's `api_key_env`)
still win. With the variable unset nothing changes. Processes that never call
OpenAI (migrate, beat, runpod-maintenance) boot without either name.
Library users outside Ergonaut can set `DJANGO_ERGO["OPENAI_API_KEY_ENV"]`
directly.
