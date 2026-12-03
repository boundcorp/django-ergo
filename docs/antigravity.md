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
  [--model <agy slug>] --run <run> --from <mailbox>
```

`antigravity` is Orca's own agent ID for `agy` (see Orca's docs at
`docs/agents/antigravity.mdx`). Orca starts the installed `agy` binary in a
terminal of the worktree and gives it the task. Orca's preamble tells the agent
to report through `orca orchestration` commands. `agy` then works the task with
its own agent loop, tools, permissions and model calls. Ergo's watcher reads the
dispatch status, the inbox and the terminal, the same as for the other agents.
`--model` takes an agy model slug that already names its thinking level (for
example `gemini-4-neon-high`), so Ergo never passes `--effort` to agy.

Each piece is compliant for these reasons:

| Piece | Why it complies |
|---|---|
| Orca starts the official `agy` binary in a terminal | "Running the unmodified Antigravity harness through its supported interfaces"; this is the interactive CLI itself. |
| Ergo hands `agy` a coding task and reads its report | "Calling it as a tool or subagent from another harness". `agy` runs its own agent loop: Ergo never sends it model turns, tool results or another agent's context to complete. |
| `--model <slug>` | A supported CLI flag, chosen from the models `agy models` lists. |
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
  model argument must be one plain slug (`[a-z0-9][a-z0-9.-]*`), so no flag can
  be smuggled in through it.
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
itself runs every 5 minutes.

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

**Why poll rather than check only on demand.** A quota read is the same call
the `agy` TUI makes for `/usage`, and Orca's own status bar makes it more often
than once every 10 minutes. The router treats windows older than 15 minutes as
stale, so on-demand reads would leave Neon unranked most of the time. The
halt-on-billed-turn guard covers the one way polling could spend quota. If
Google ever says usage reads count against limits, set `AGY_USAGE_MIN_SECONDS`
higher or clear the command.

## Signing in

`agy`'s documented headless sign-in is a paste-code flow. On a host without a
browser, `agy` prints an authorization URL. You open it on another machine,
sign in, and paste the code the browser shows back into the terminal.
`agy acp --login` is the documented non-TUI way to start it.

Ergonaut's re-login page can drive paste-code flows, and the tokens stay with
the CLI. But its command allow-list (`ergonaut/apps/relogin/stores.py`
`COMMANDS`) is a security control. We have not run `agy` to confirm which
command prints the link without first stopping at the TUI's first-run prompts
(color scheme, rendering mode, workspace trust). We also don't know the sign-in
host, presumably `accounts.google.com`. So this PR does **not** add an `agy`
entry.

**Manual step, for now:** on devbox, in tmux, run `agy` in any project folder.
Complete the first-run prompts and Google's sign-in with the personal account
that has Google AI Pro, then quit.

The ergo-bots devbox bot points its `agy-cli` fix command at this step. Once
the first sign-in shows which command and URL host the flow uses, add them to
`COMMANDS`/`URL_HOSTS` and to ergo-bots' `RELOGIN_STORES` as
`shape: paste_code`. The `<code>#<state>` rule there applies only when the link
carries a `state`.

## Turning it on

1. Lee buys Google AI Pro on a **personal** Google account. Workspace accounts
   (boundcorp.net) get only a starter quota and no Pro limits.
2. Install on devbox as `dev`:
   `curl -fsSL https://antigravity.google/cli/install.sh | bash`. The binary
   goes to `~/.local/bin/agy` on the persistent home volume, so no image change
   is needed. agy updates itself with `agy update`. Check `agy --version`;
   `agy usage` needs 1.5.22 or later.
3. Sign in (see [Signing in](#signing-in)), then check
   `agy usage --json` and `agy models`.
4. In ergo-bots: `providers.yaml` already has the `google-ai` provider
   (`enabled: false`) and tier candidates. Set it to `enabled: true`, or
   toggle it on the Routing page. Add `antigravity` to the devbox Orca plugin's
   `agents`.
5. In Ergonaut's settings, set `DJANGO_ERGO["AGY_USAGE_COMMAND"]` to run on
   devbox, for example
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
  the `/usage` slash command and no `usage` subcommand. The `agy usage` and
  v1.5.22 details come from the task brief. Verify the real output once agy is
  installed, and add it as a fixture.
- **Orca's own Antigravity usage meter.** When the meter is on, Orca reads
  agy's native credential to work out which account a reading belongs to. We
  haven't checked whether it does this with no saved accounts. To be safe, keep
  Orca's Antigravity usage meter off on devbox (Settings → usage), never save
  agy accounts in Orca, and rely on Ergo's `agy usage` instead.
- **Workspace trust and permissions.** Check that a fresh Orca worktree doesn't
  stop at agy's workspace-trust prompt. Orca's `antigravity` agent rules handle
  the TUI, but this is unverified on devbox.
- **Token counts for Costs.** The usage scanner doesn't read agy's conversation
  files. Agy workers show no per-model token counts until there's a supported,
  credential-free source (for example Orca's `nativeUsageIdentity`, or a
  documented `agy conversations` export).
