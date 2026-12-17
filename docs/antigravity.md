# Google Antigravity (agy) as a coding worker

Ergo can start Google's Antigravity CLI, `agy`, as a supervised Orca coding
worker, beside Claude Code, Codex and omp. The work runs on the Google AI
subscription that `agy` is signed in to, and gives coding workers Gemini 4
Neon, Hydrogen and Google's other models. This page describes how Ergo runs it,
why that complies with Google's terms, and the guardrails that keep it
compliant. Read it before you change anything that touches `agy`.

Status: draft. Nothing here is turned on until a person installs `agy`, signs
in, and enables the provider (see [Turning it on](#turning-it-on)).

## The terms

These quotes are from Google's [Antigravity FAQ](https://antigravity.google/docs/faq)
and [Additional Terms §6](https://antigravity.google/terms/), as updated on
2026-12-01 and read on 2026-12-02.

**Allowed:** "Running the unmodified Antigravity harness through its supported
interfaces is permitted." Google's examples include wrapping it with a
third-party UI (for example via the Agent Client Protocol), calling it as a tool
or subagent from another harness, and using the CLI in headless mode
(`agy -p`).

**Prohibited:**

- using Antigravity entitlements or credentials, such as OAuth tokens, directly
  inside third-party software outside the official runtime
- modifying or bypassing the runtime
- "repurposing the Antigravity harness as a raw model proxy for an external
  agent loop or inference backend"
- sharing, pooling or reselling entitlements across users
- automated account rotation

For direct model access outside Antigravity, Google points to a Gemini API key
(see [Gemini models in chat](#gemini-models-in-chat-a-separate-metered-route)).
The penalty for a violation is suspension of Antigravity access, with an appeal
path.

## How Ergo invokes agy

**Through Orca, interactively, unmodified.** `ergo_agent_start` /
`orca_start_worker` with `agent: antigravity` runs:

```
orca orchestration worker-start --task <id> --worktree <wt> --agent antigravity \
  --run <run> --from <mailbox>
```

`antigravity` is Orca's own agent ID for `agy` (see Orca's docs at
`docs/agents/antigravity.mdx`). Orca starts the installed `agy` binary in a
terminal of the worktree and gives it the task. Orca's preamble tells the agent
to report through `orca orchestration` commands. `agy` then works the task with
its own agent loop, tools, permissions and model calls. Ergo's watcher reads the
dispatch status, the inbox and the terminal, the same as for the other agents.

**Folder trust comes first.** In a folder it hasn't trusted, agy opens at "Do
you trust the contents of this project?" instead of its prompt. Orca still
pastes the task once its ready check passes. The dialog lost the start of the
paste, and the paste's Enter answered the dialog. In the first live worker
(2026-12-06, `agy-live-check`), agy got only the last 3,393 characters of the
preamble: no task or dispatch ID, and no dispatch capability, so Orca rejected
its `worker_done`. When agy trusts the folder, the whole paste arrives: a 9 KB
bracketed paste was submitted intact. So `OrcaPlugin._launch_agent` calls
`seed_agy_trust` before `worker-start`. It runs `orca_trust.py --agy` on the
files host, which adds the worktree (it must be a known Orca worktree under
`/home/dev/orca/workspaces`) to `trustedWorkspaces` in
`~/.gemini/antigravity-cli/settings.json`. That is agy's settings file, not its
login, and agy itself appends to the same list when someone accepts the dialog.
The script also drops entries for Orca worktrees that no longer exist, and keeps
every other key and entry. Ergo never opens agy's credential files.

**The task goes in only once agy's input box is ready.** While its login
loads, agy first draws a bare `>` box and can flash "You are currently not
signed in. Select login method: > 1. Google OAuth". Orca's `tui-idle` check
passes on both, so `worker-start --agent antigravity` could paste the preamble
into the wrong screen: on 2026-12-06 (worker 6402dd4f, `agy-e2e-verify`) agy
then showed its signed-in prompt with no task. So for antigravity,
`OrcaPlugin.dispatch` starts agy itself (`terminal create --command agy`, via
`start_agy_terminal`), reads the terminal every second until the bottom of the
screen shows the signed-in input line (`> Auto mode: ... (shift+tab to
cycle)`) on two reads in a row with no sign-in menu, and only then runs
`worker-start --terminal <that terminal>`, so Orca pastes into a ready box.
If agy isn't ready within 90 seconds, Ergo quits it and fails the launch
before any task is sent. Orca's `worker-release` keeps a terminal it didn't
create (and `terminal close` can't close a background handle), so
`end_worker` quits agy with two interrupts, which ends its terminal too. The
handle keeps the terminal as `agy_terminal`.

**When agy doesn't become ready.** Only this case (the screen was read and the
input box never appeared, so no task was sent) is an `AgyStartError`. A failed
`terminal create`, or a screen Orca never showed, is an ordinary launch error.

- **The terminal must be stopped first.** After the interrupts Ergo asks Orca
  what is left: `exited` or `gone` (the pane closed, or a bare shell prompt)
  lets the launch continue. `live` or `unknown` starts nothing else, keeps
  `agy_terminal` on the journal, and refuses the automatic fallback. A same-key
  retry or `orca_recover_launch` interrupts it and checks again before claiming
  the launch. `abandoned_agy_terminals` records each handle and outcome.
- **One automatic fallback.** An unpinned launch (no `agent` or `model`) is
  retried once, in the same journal and Orca task, on another subscription in
  the same tier with antigravity excluded. Every quota, login and native-CLI
  guard still applies, and a metered route is never used. With no candidate
  left the launch stays `recovery_needed` with `auto_fallback_refusal`. A
  pinned launch never reroutes: it waits for an explicit recovery.
- **Demotion.** Two readiness failures within 30 minutes move antigravity
  behind the other eligible candidates for 30 minutes after the newest one, in
  automatic routing only. It is still used when nothing else is eligible.
  Demotion is applied before pace ranking, so a healthy subscription over its
  soft cap is preferred to an antigravity under its cap: a soft cap is a
  preference, while a route that just failed to start loses the task's time.
  Hard limits still apply. The dispatch receipt shows `dispatch_health`.

**The model and effort are agy's own flags.** agy 1.5.27 takes `--model
<id>` and `--effort none|low|medium|high|xhigh|max` (`agy --help`; Google's
docs show `agy --model gemini-4-neon-xhigh`,
<https://antigravity.google/docs/models/>). Orca's `worker-start` can't carry
them here: the installed Orca's help lists `--model` for Claude, Codex and
Cursor only, and says neither `--model` nor `--effort` can combine with
`--terminal`, which Ergo needs for the ready check above. Ergo starts agy
itself, so `start_agy_terminal` puts the flags on agy's launch command:
`terminal create --command "agy --model gemini-4-neon-xhigh --effort xhigh"`.
Nothing wraps or rewrites agy; these are agy's own CLI flags.

- With no model, agy runs its own default (the model last chosen with `/model`)
  and the receipt says `launch_model: "agy default"`. With no effort, Ergo
  passes no `--effort`.
- The model must be in `bots.routing.AGY_WORKER_MODELS`, the Gemini 4 ids
  `agy models` listed on 2026-12-10 (Neon low to xhigh, Carbon low to high,
  Hydrogen low to xhigh). Effort must be one of `AGY_EFFORTS`. Anything else
  fails the launch before an Orca task exists or agy starts
  (`resolve_launch_route`, then `dispatch`/`start_agy_terminal` again), and
  is never replaced by another model. When `agy models` lists a new Gemini
  id, add it to the allowlist.
- The dispatch receipt keeps these things apart: `requested` (what the caller
  asked for), `selected` (after tier routing), `planned` (the validated command),
  `launched` (`argv`, `model`, `effort`: recorded after Orca confirms terminal
  creation, not proof the process accepted the flags) with `launch_model`, and
  `actual_model`. The last is what agy itself reports. agy's interactive
  session reports no model to Ergo, so it stays `"unobserved"`; Ergo never
  copies the requested flag into it.

Not yet observed: no live worker has run with these flags (Google workers are
paused until 2026-12-12T22:02:34Z). Whether agy honors `--model` and `--effort`
in its interactive session is Google's documented behavior, not something Ergo
has watched happen. Check it with the canary below once the pause ends.

**Canary after the pause.** Start one small Orca worker with
`agent: antigravity, model: antigravity/gemini-4-hydrogen-low, effort: low`
and a trivial brief. Then check three things. The Orca terminal's command is
`agy --model gemini-4-hydrogen-low --effort low`. The worker's
`dispatch_receipt.launched.argv` matches it. agy's own footer or `/model` shows
Gemini 4 Hydrogen (Low). Record what agy showed, but leave `actual_model` alone
until agy reports a model through a supported channel.

Each piece is compliant for these reasons:

| Piece | Why it complies |
|---|---|
| Orca starts the official `agy` binary in a terminal | "Running the unmodified Antigravity harness through its supported interfaces"; this is the interactive CLI itself. |
| Ergo hands `agy` a coding task and reads its report | "Calling it as a tool or subagent from another harness". `agy` runs its own agent loop: Ergo never sends it model turns, tool results or another agent's context to complete. |
| Login health and quota come from `agy`'s own usage report | Only `agy` reads its credentials. Ergo runs it and reads what it prints. |
| Sign-in | A person signs in through `agy`'s own flow (see [Signing in](#signing-in)). Ergo never sees a token. |

**What Ergo does not do.** These are the prohibited patterns, and the code
refuses or avoids each:

- **No raw model proxy.** The `antigravity` provider type is worker-only. It
  has no chat models, no engine, no key and no config; `providers.yaml`
  rejects `models`, `api_key_env` and `config` on it. It can't be a default, a
  chat tier member or a model-picker option, so a bot's chat turns never reach
  it. Ergo has no `agy -p` model engine and must not get one. Wrapping
  `agy -p` as a model backend under Ergo's tool loop, or feeding it another
  agent's loop, is exactly what Google prohibits. The one exception being
  prototyped is the opposite shape, where agy owns a whole bot turn and calls
  the bot's tools over MCP: see [agy delegate engine](agy-delegate-engine.md).
  It is off by default and only for owner-only bots. Draft PR #329 (closed) built an `agy` stream-json decoder
  that would let omp use agy as an inference backend. That is now explicitly
  prohibited, and nothing from it is reused.
- **No other agent, and never omp.** A coding start is refused when the agent
  is not `antigravity` and the provider or model is Google, Gemini or
  Antigravity (`bots.routing.google_agent_refusal`). `type: antigravity` stays
  bound to `agent: antigravity` only. The metered Gemini API (`type: google`,
  an API key) remains a separate chat engine; this guard is the coding-agent
  pairing, not that chat route.
- **No credential access.** Ergo never reads, copies, forwards or stores
  `agy`'s login. On Linux that login is in the Secret Service keyring or, on a
  headless host, a credential file under `~/.gemini/antigravity-cli/`. Ergo
  stays out of that directory entirely; even the usage scanner, which reads
  Claude, Codex and omp session files for token counts, doesn't read `agy`'s.
  The login-health check runs `agy` and reads its output. It doesn't inspect
  files, unlike the Claude and Codex checks.
- **No runtime changes.** Ergo uses the binary Google's installer puts at
  `~/.local/bin/agy`. It uses no patches, no wrappers that rewrite requests, no
  hooks that alter the harness, and no `--dangerously-skip-permissions`. The
  model argument must be one plain slug (`[a-z0-9][a-z0-9.-]*`) from the
  allowlist and the effort one of agy's own levels, so no flag can be smuggled
  in through either.
- **One account, one user.** `agy` keeps one login per machine. Ergo models it
  as a single provider (`account: antigravity`, the only value accepted), used
  by Lee's own bots on Lee's devbox. Bots used by other people must not list it.
  This is the same rule `providers.yaml` already states for CLI subscriptions.
- **No rotation.** Ergo has no code that switches `agy` accounts. Do not use
  Orca's **Settings → AI Provider Accounts → Antigravity → Save current
  account / Select** on the Orca host either. That feature writes saved logins
  into `agy`'s credential store, which is third-party software handling
  Antigravity tokens, and switching accounts is rotation. A commenter on
  [stablyai/orca#53895](https://github.com/stablyai/orca/issues/53895)
  flagged it, and Orca's code
  (`src/main/antigravity/native-account-*.ts`) confirms it reads the native
  credential (refresh token or identity) to key its usage readings. See
  [Open questions](#open-questions) about Orca's usage meter.

## Quota and login health

Ergonaut's usage sync (`bots.usage_sync.sync_agy_usage`) runs the operator's
`DJANGO_ERGO["AGY_USAGE_COMMAND"]`. The command is empty by default, so agy
never runs. It runs only when a provider of type `antigravity` exists, and at
most once every `AGY_USAGE_MIN_SECONDS` (10 minutes), even though the sync
itself runs every 5 minutes. The check allows a tenth of that interval, so agy
runs on every second 5-minute tick. Before, a tick landing milliseconds early
was skipped, agy ran every 15 minutes (the router's staleness limit), and after
a beat restart `routing.prefer` passed over a stale google-ai (a tier-low start
went to Claude at 04:55:23 UTC on 2026-12-06).

The recommended command is `agy usage --json`, which needs agy 1.5.22 or later.
Older agy versions can use `agy -p /usage --output-format json --print-timeout 20s`
instead. Run it on the host where agy is signed in (devbox), over ssh. Ergo
sets `AGY_CLI_DISABLE_AUTO_UPDATE=true` for the call; over ssh, prefix it with
`env AGY_CLI_DISABLE_AUTO_UPDATE=true` yourself.

- The parser accepts the `agy -p /usage` print envelope
  (`status: SUCCESS`, `command.name: usage`, `command.data.groups[].buckets[]`
  with `id`, `window` (`5h` or `weekly`), `remaining_fraction`, `reset_time`
  and `disabled`). Orca verified this shape against agy 1.2.11. The parser
  also accepts the same `groups` object printed bare, which is what we expect
  `agy usage --json` to print. That second shape is unverified until agy is
  installed (see [Open questions](#open-questions)).
- The Gemini group maps to the router's `five_hour` and `weekly` windows.
  Other groups get a suffix, for example `five_hour_3p` for Claude and GPT
  inside Antigravity. A disabled bucket is unmetered, so it is left out, never
  shown as 0% used.
- **A billed turn halts polling.** Google's docs don't say whether a usage
  read can spend quota. Orca found that agy before 1.1.11, or `/usage` with
  `--disable-slash-commands`, sends the text as a billed prompt. If an output
  shows `num_turns > 0` or a `conversation_id`, Ergo records the account as
  `halted` and stops calling agy. Polling resumes only after the operator
  changes `AGY_USAGE_COMMAND`.
- An `authentication required` or similar error is stored as
  "agy isn't signed in". The last good windows are kept and age; they are
  never replaced with zeros.
- **Router gate.** An `antigravity` candidate is admitted only when:
  - the provider is enabled
  - `agy` is installed
  - the `agy-cli` login check (recorded by ergo-bots' devbox bot from this
    usage report) is fresh and `ok`
  - the `antigravity` usage account is fresh and has no error

  Until all of these hold, routing skips it and picks another subscription.
  An explicit `agent: antigravity` start without a tier still requires the
  `agy-cli` login check.
- **Preferring agy.** `routing: {prefer: [google-ai]}` in providers.yaml
  picks agy at every tier that lists it while it is admitted, its usage is
  fresh and its windows are under their limits; otherwise the pace score
  picks as usual (docs/building-bots.md, "routing.prefer").

**Why poll rather than check only on demand.** A quota read is the same call
the `agy` TUI makes for `/usage`, and Orca's own status bar makes it more often
than once every 10 minutes. The router treats windows older than 15 minutes as
stale, so on-demand reads would leave Neon unranked most of the time. The
halt-on-billed-turn guard covers the one way polling could spend quota. If
Google ever says usage reads count against limits, set `AGY_USAGE_MIN_SECONDS`
higher or clear the command.

## Signing in

agy 1.5.23 was installed on devbox on 2026-12-02 (see [Turning it on](#turning-it-on)). It has
no `login` subcommand. `agy acp --login` ("Log in with Google interactively, then exit (ACP
terminal auth)") is the non-TUI sign-in, and the TUI's first run offers the same Google login.
Neither command has been run yet; Lee signs in.

The sign-in is a **paste-code** flow, and it works without a browser on devbox. These prompts
come from the agy 1.5.23 binary; Ergo hasn't seen them on screen yet:

```
Open this link in a browser to log in with Google:
https://accounts.google.com/o/oauth2/…&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback…
Then paste the authorization code, or the full URL of the page you land on, and press Enter:
```

You open the link on any machine and sign in with the Google AI Pro account. The
`antigravity.google/oauth-callback` page then shows a code, which you paste back. agy reads the
code from its terminal (`/dev/tty`). The binary also contains a `HeadlessAuthRequired` state
and an SSH detector, so the flow agy picks may depend on whether it thinks it is remote. If it
ever chooses a localhost callback instead, the link's `redirect_uri` would be `http://localhost:…`.

**From Ergonaut.** The re-login allow-list has `agy acp --login` (`shape: paste_code`, host
`accounts.google.com`). It requires the link's `redirect_uri` to be
`https://antigravity.google/oauth-callback`, and the code is pasted bare, without
`<code>#<state>` (see `docs/relogin.md`). If agy prints a different link, or stops at a
first-run prompt before printing it, the session fails closed and the page shows the manual
command. ergo-bots' devbox bot declares the `agy-cli` store; its post-check runs
`agy usage --json` and reads only what agy prints.

**By hand** (in an Orca terminal on devbox, or over ssh to devbox as `dev`):

1. `cd ~ && agy acp --login`. If it doesn't print a link, run `agy` instead and finish the
   first-run prompts (color scheme, rendering mode, workspace trust); it then offers the Google
   login.
2. Open the printed `accounts.google.com` link in a browser on your own machine, and sign in
   with the personal Google account that has Google AI Pro.
3. Copy the code the `antigravity.google` page shows, or the full address of that page. Paste
   it at agy's prompt and press Enter.
4. Check with `env AGY_CLI_DISABLE_AUTO_UPDATE=true agy usage --json` and `agy models`, then
   quit agy if it's still open.

## Turning it on

1. Lee buys Google AI Pro on a **personal** Google account. Workspace accounts
   (boundcorp.net) get only a starter quota and no Pro limits.
2. Install on devbox as `dev`:
   `curl -fsSL https://antigravity.google/cli/install.sh | bash`. The binary
   goes to `~/.local/bin/agy` on the persistent home volume, so no image change
   is needed. agy updates itself with `agy update`. Check `agy --version`;
   `agy usage` needs 1.5.22 or later. Done on 2026-12-02: 1.5.23 (installer
   sha256 `62966c07…5042`; it downloads from Google's
   `antigravity-cli-auto-updater-…run.app` and checks the sha512 in the manifest).
3. Sign in (see [Signing in](#signing-in)), then check
   `agy usage --json` and `agy models`.
4. In ergo-bots: `providers.yaml` has the `google-ai` provider and tier
   candidates, and the devbox Orca plugin lists `antigravity`. Routing still
   skips it until the provider is enabled, agy is signed in, and its usage
   report is fresh.
5. In Ergonaut, set `ERGONAUT_AGY_USAGE_COMMAND`. That becomes
   `DJANGO_ERGO["AGY_USAGE_COMMAND"]`. Empty means agy never runs. The command
   must run on devbox, where agy is signed in, for example over the same ssh
   route the re-login page uses:
   `ssh -o BatchMode=yes <devbox ssh alias> env AGY_CLI_DISABLE_AUTO_UPDATE=true ~/.local/bin/agy usage --json`.
6. Allow `agy` to run Orca's reporting commands without a prompt. Add
   `"permissions": {"allow": ["command(orca orchestration)"]}` to
   `~/.gemini/antigravity-cli/settings.json` (supported configuration, not a
   runtime change). Without it, a worker under `request-review` stops at a
   permission prompt when it tries to report.

## Gemini models in chat (a separate, metered route)

Using Gemini 4 Neon or Hydrogen as a bot's **chat** model cannot use the
subscription; that would be the prohibited raw-model-proxy pattern. The
compliant route is the Gemini API with an AI Studio key. Ergo already has it:
provider `type: google` (`conversation.engines.google_api`, PR #406), whose key
is read from `GEMINI_API_KEY`. The API is metered: it spends money per token,
and it is not part of the subscription.

The key is already deployed: boundcorp/infra-octo#72 added `GEMINI_API_KEY` to
Ergonaut's `ergonaut-runtime` secret, and the live secret has it (checked by
key name only on 2026-12-02). ergo-bots' `providers.yaml` has no `google`
provider yet, so no bot can pick a Gemini chat model. We don't know the key's
billing tier, whether it's on the free tier, or its spend limit; check them in
AI Studio. Neon has no free tier.

These are Google's current list prices, checked on 2026-12-02 at
<https://aistudio.google.com/docs/pricing>, in USD per million tokens at the
Standard tier. Output prices include thinking tokens, and neither model has a
long-context tier.

| Model | API ID | Input | Cached input | Output | Free tier | Context |
|---|---|---|---|---|---|---|
| Gemini 4 Neon | `gemini-4-neon` (GA 2026-11-18) | $3.00 | $0.15 | $15.00 | no | 1,048,576 |
| Gemini 4 Hydrogen | `gemini-4-hydrogen` (GA 2026-11-12) | $1.50 | $0.075 | $7.50 | yes (data used to improve products) | 1,048,576 |

Batch and Flex cost half: Neon $1.50/$7.50, Hydrogen $0.75/$3.75. Priority
costs 1.8×.

A `providers.yaml` entry would be the following. Don't add it without Lee's go-ahead, because it spends money:

```yaml
google:
  type: google
  key_env: GEMINI_API_KEY
  enabled: false
  models:
    - {name: gemini-4-neon, label: Gemini 4 Neon, price: {input: 3.00, cached: 0.15, output: 15.00}}
    - {name: gemini-4-hydrogen, label: Gemini 4 Hydrogen, price: {input: 1.50, cached: 0.075, output: 7.50}}
```

## Open questions

- **`agy usage --json` output.** Google's docs (read 2026-12-02) document only
  the `/usage` slash command. agy 1.5.23 does have `agy usage [--json |
  --output-format text|json|stream-json]` ("Show account quota usage"). Its
  signed-in output is unverified until Lee signs in; add it as a fixture then.
- **Orca's own Antigravity usage meter.** When the meter is on, Orca reads
  agy's native credential to work out which account a reading belongs to. We
  haven't checked whether it does this with no saved accounts. To be safe, keep
  Orca's Antigravity usage meter off on devbox (Settings → usage), never save
  agy accounts in Orca, and rely on Ergo's `agy usage` instead.
- **Token counts for Costs.** The usage scanner doesn't read agy's conversation
  files. Agy workers show no per-model token counts until there's a supported,
  credential-free source (for example Orca's `nativeUsageIdentity`, or a
  documented `agy conversations` export).

### Worker pace and temporary pauses

Automatic agy worker selection requires fresh Gemini weekly and five-hour usage
with valid reset times. Weekly pace is scored alongside other subscription
candidates; the five-hour window independently blocks exhaustion and usage more
than ten percentage points ahead of pace. Other agy quota groups do not score
Gemini. Missing, stale, or expired Gemini windows fail closed. Explicit model
requests pass the same gates and retain their exact admitted model. See the
[draft launch policy](subscription-launch-policy.md) for default tiers, pin
provenance, reuse and natural-launch auditing.

To pause new agy workers until a specific time, set `worker_pause_until` on the
`type: antigravity` provider in `providers.yaml` to a timezone-aware ISO 8601
instant, for example `worker_pause_until: "2026-12-12T22:02:34Z"`. Both tier
picks and explicit agy worker launches are refused before that instant; at the
instant the pause expires without changing `enabled` or any runtime switches.
This does not stop existing workers or control agy bot-chat delegation; disable
the bot's `delegate.enabled` separately if needed. Remove the field to roll
back the pause early. The setting is effective only after this version of Ergo
is deployed and the provider configuration is reloaded.
