# agy delegate engine (design and prototype)

Status: prototype, off by default. Headless behavior was checked on devbox
with agy 1.5.23 and again with 1.5.25 on 2026-12-05 (see
[What was verified](#what-was-verified-agy-1525-devbox-2026-12-05)).
It is not turned on. The rollout plan is [agy-delegate-plan.md](agy-delegate-plan.md).
Read [antigravity.md](antigravity.md) first: it covers the terms and the
worker route.

## Decision

agy may run a bot's turn only if **agy owns the whole turn**. Ergo starts the
unmodified `agy` once per turn and gives it three things:

- the conversation as a prompt,
- the bot's instructions (in the prompt; headless agy ignores workspace rules),
- an MCP server that runs the bot's own tools.

Ergo then takes agy's final reply. Ergo never sends agy a model request, a
tool result or another agent's loop to continue. That is the line between
"calling it as a tool or subagent", which Google allows, and "a raw model
proxy for an external agent loop", which it forbids
([FAQ](https://antigravity.google/docs/faq)).

This is the opposite of the Claude Code and Codex engines. Those are
one-completion shims under Ergo's own loop (`structured.py`), and an agy
copy of them is ruled out (the 2026-12-02 finding; see [antigravity.md](antigravity.md)).

| | `claude_code` / `codex_cli` | agy delegate |
|---|---|---|
| Who runs the tool loop | Ergo (`structured._run_loop`) | agy |
| CLI processes per turn | one per model request | one per turn |
| Ergo's tools | listed to the CLI, denied, run by Ergo | served over MCP and actually run |
| Compaction, steering per step | Ergo | agy (none from Ergo) |

Lee agreed on 2026-12-03: this is the allowed reading. agy owns the loop,
and Ergo never re-feeds agy's output into a model.

## How a turn runs

`run_structured_call` checks `engine.delegates_turn` and hands the turn to
`conversation.delegate.run_delegated` in place of `_loop`. It skips
compaction, because agy keeps its own context and a summary would be a model
request.

1. **Guards** (before agy starts):
   - the owner-only guard (below);
   - the quota gate (below);
   - no budgeted turns, because agy's requests can't be metered per call.
2. **Workspace:** a fresh private temp dir with only Ergo's files:
   - the bot's instructions go in the prompt (`instructions_via: prompt`, the
     default; headless agy 1.5.23 and 1.5.25 do not load
     `.agents/rules/*.md`). `rules` still writes `.agents/rules/ergo-bot.md`
     for a later agy that loads it;
   - `.agents/mcp_config.json` (mode 600): one stdio server, `ergo`, which is
     `agy_mcp_bridge.py <socket>` with a per-turn token in its env;
   - `.agents/hooks.json`: a PreToolUse hook on every tool (`matcher: .*`),
     `agy_mcp_bridge.py --hook`. It answers `allow` (defer to `--settings`)
     only for `call_mcp_tool` on the `ergo` server and `deny` for anything
     else, including bad input. It is the same workspace-hook mechanism the
     coding workers use to pre-approve chat-history tools (#443); the file is
     built by the shared `engines.agy_workspace.pre_tool_use_hooks`.

   The temp dir is not added to agy's `trustedWorkspaces` and needs no
   folder-trust seed (#444): headless `--print=` doesn't show the trust
   screen and loads the workspace's MCP config and hooks anyway (1.5.25).
   There is no TUI, so the input-box wait that Orca's worker launch needs
   (#447) doesn't apply either: the prompt is one stream-json line on stdin.
3. **agy:** `agy --print= --input-format=stream-json --output-format=stream-json --settings <json> [--model <slug>]`
   is run in that directory, with one `{"event":"user",...}` line on stdin.
   This is the invocation Orca uses (stablyai/orca
   `commit-message-agent-specs-secondary.ts`). `--settings` allows
   `mcp(ergo/*)` and denies agy's own `read_file`, `write_file`, `command`,
   `read_url` and `execute_url`. Those rules don't cover every agy tool
   (`search_web` ran under them on 1.5.25, and a `search_web(*)` deny is
   ignored), so the hook above is what makes the bot's tools agy's only
   tools. agy runs a tool whose hook crashes, so both layers stay.
4. **Bridge:** agy starts the relay. The relay forwards `tools/list` and
   `tools/call` over a Unix socket to the Ergo process that runs the turn.
   That process runs each call through the same `_Run.run_tool` and
   `dispatch_tool` path as a normal turn, so the bot's `ToolContext`, user,
   skills and plugins are the same.
5. **End:** the reply is the bot's output tool (`send_reply`) if agy called it
   over MCP. Otherwise agy's final `result.response` text is taken as a plain
   reply. The call stores `metadata.delegate` with the tool calls and their
   outcomes, agy's step events, the duration, the conversation id, agy's
   `status`, `num_turns`, `usage`, `transport` (`local` or `ssh`), and
   `reported_model` (from agy's structured `init.model` event). agy's text is
   never fed into another model loop.

## Tool gates, approvals, budget, timeouts and attachments

- **Approvals:** a toolkit's automatic review (`bool` or
  `AutoApproveDecision`) may allow or cleanly deny a tool with the normal
  fence. Otherwise the delegate stops and the exact call plus a cryptographic
  `delegate_tool_revisions` digest (binding the tool schema, approval flags,
  callable bytecode fingerprint, and plugin configuration) is persisted as a
  pending approval. A shown, authenticated owner decision resumes it only if
  the live tool revision still matches across any hot reload, runs with an
  at-most-once execution receipt, then starts a fresh delegate with the
  outcome. A call whose outcome may already have changed state is not
  replayed. Identical tool arguments are refused for the rest of the same
  structured call except for explicitly marked read-only tools, including
  `orca_read` and `ergo_portfolio_status`. Other repeated reads remain a
  conservative limitation. The 2026-12-07 instruction supersedes
  the 2026-12-03 refusal-only decision.
- **Tool gates:** `AllowlistToolkit` and toolkit-level permission errors
  apply unchanged, because they live in dispatch.
- **Turn budget:** `max_turns` caps the number of **tool calls** that agy
  makes through the bridge. Later calls get "not run". agy has no max-turns
  flag, so its own model calls between tools are uncapped. Budgeted turns
  (`TurnBudget`) are refused.
- **Timeouts:** `delegate.timeout_seconds` (default 600) bounds the whole
  turn. Past it, agy's process group is sent TERM and then KILL, which also
  stops the relay. The call fails with category `timeout`. A tool that is
  already running in Ergo finishes.
- **Attachments:** the prompt shows `[image attachment]` placeholders.
  agy can't see bytes unless the bot has a tool that returns them (for example
  the attachments plugin's tools over MCP). Passing images as stream-json
  content blocks is unverified.

## Streaming and interim progress

agy's stream-json output is one JSON object per line, keyed by `event`. The
only shape we know for sure is the final
`{"event":"result","result":{"status":"SUCCESS","response":...}}` (Orca's
`antigravity-generation-stream.ts`). Every other event becomes a short step
record that keeps only its kind, a tool name and a status. Steps are kept on
the call and can be passed to an `on_step` callback. The prototype doesn't
push them to the chat UI yet.

The reliable interim channel is the bot's own `ergo_interim_reply` tool. In
chats with reply updates turned on, agy can call it over MCP like any other
tool.

Steering messages can't be added to a running agy process: the prompt is sent
once and stdin is closed. Ergo stops that process, drains its started tools,
and starts a fresh delegate with the steering message and recorded results.
The existing invocation receipts prevent automatic replay of started actions.

Context is that prompt's recent history (`history_messages`, default 40),
also bounded to 120,000 characters, keeping the newest text.
Instructions and dynamic system context over 160,000 characters are refused
before agy starts; they are not silently truncated.
Lee decided on 2026-12-03 not to pass `--conversation`: agy does not keep
its own context across turns.

## Failure and cancel

| Event | Result |
|---|---|
| Guard or quota refusal | Call `failed`, category `policy`; agy never starts |
| User presses stop | agy's process group is killed; call `stopped` |
| Timeout | Killed; call `failed`, category `timeout` |
| `result.status` other than `SUCCESS` or a nonzero exit | `failed`, category `model`, with agy's error or the tail of its stderr |
| No reply at all | `failed` ("agy finished without a reply") |
| Ergo crashes mid-turn | `_delegated` marks the call `failed`/`crash`; the `finally` blocks kill agy |

Whole delegate turns are not automatically replayed. A dead approval resume
is recovered from its authenticated decision and tool receipt: an unstarted
action can start once, a completed receipt can supply its result, and a
claimed but unfinished action fails for reconciliation. Once the fresh
delegate continuation has been reserved, a crash fails rather than replaying
that continuation. Rich results without a safely recoverable receipt also
fail for reconciliation. This is not a general exactly-once guarantee.

## Owner-only guard and whole-context provenance

A delegated turn runs on Lee's personal Google AI subscription, and Google's
terms forbid sharing an entitlement across users. The guard enforces bot,
session, and whole-context boundaries:

- **Per bot** (`bots.delegate.delegate_refusal`, checked when the engine is
  picked; always raises `PolicyError` and never falls back). It refuses unless:
  - `delegate.owner` is set;
  - `permissions.users` is exactly `[owner]` (empty means everyone);
  - the bot is not private and has no privacy pool / privacy policy;
  - the bot has no `telegram` plugin;
  - the bot does not combine approval-gated tools (such as `kubectl` with
    `approve: true`) with unapproved arbitrary host-execution plugins
    (`bash: approve: false`, `local_shell: approve: false`, or
    `orca: approve_changes: false`), which could bypass approval cards
    indirectly.

  This refuses `kitchen` (shared Telegram), `boundcorp` (no `users`),
  `personal` (private pool), and any bot whose unrestricted shell/Orca plugins
  contradict its approval-gated tools (such as `devbox` while `bash: approve:
  false` / `orca: approve_changes: false` coexist with `kubectl: approve: true`).
- **Per turn / session** (`conversation.delegate.owner_only_decision` and
  `bots.delegate.session_delegate_decision`). The owner must be the chat's only
  human participant:
  - Hard policy refusals (always fail closed, never fall back): wrong session
    user, another `django_user` participant, or an active turn carrying a
    service/untrusted envelope (`service_actor`, `untrusted_envelope`), bare
    `telegram_reply_target`, or an unverified or non-`super_admin`
    `telegram_actor`. Pre-start policy refusals write no session messages and
    never wedge subsequent clean turns on the session.
  - Legacy/mixed provenance skips (fail closed when `fallback: none`, or fall
    back safely before agy starts to the bot's existing subscription engine
    when `fallback: engine`, preserving active sessions without sending their
    history to Google): unattributed non-`tool_result` user content or
    attachments, privacy-origin sessions, historical Telegram messages,
    verified owner-`super_admin` cross-bot Telegram handovers (requiring
    non-empty `entry.username` positively bound to `delegate.owner` and strict
    `telegram_reply_target` field binding to the verified actor), or messages
    from unknown, private, or non-owner-only bots (such as `personal`,
    `boundcorp`, `storytime`, or `kitchen`).
- **Whole-context isolation on delegated turns:**
  - **Hindsight memory:** `HindsightMemoryPlugin` skips `always_context_sources`
    prefetch and refuses `memory_recall`/`memory_reflect` whenever its bank is
    shared with any private or non-owner-only bot (for example the shared
    `ergonaut` bank). Dedicated owner-only banks (such as `ficsit`'s `ficsit`
    bank) remain usable.
  - **Orchestration overview, thread list, and chat history:** `OverviewSource`,
    `ergo_thread_list`, `Bot.history_sources`, and `Bot.linked_source` omit
    non-owner-only bots and sessions that fail `owner_only_refusal`.
- **Telegram policy boundary (`#453`):** `Bot.resume` and
  `Bot.recover_delegate_approval` both enforce `envelope_refusal` before
  preparing or running any tool or continuation, never mint/copy a
  `TrustedEnvelope`, and reject any Telegram/service/untrusted envelope on
  delegated turns or recoveries.

## Metering and quota halt

agy workers and delegated turns share one Gemini 5-hour/weekly bucket, so
both use the same `antigravity` usage account (`bots.usage_sync`,
`ProviderUsage` rows of the `type: antigravity` providers). There is no
separate account. The turn is refused unless all of these hold:

- the account has been read;
- it isn't `halted` and has no error (for example, not signed in);
- it is under `AGY_DELEGATE_USAGE_MAX_AGE_SECONDS` old (15 min);
- no window is at `AGY_DELEGATE_HALT_USED_PERCENT` (90%) or more.

Lee decided on 2026-12-03 that 90% used is the halt point. Workers get no
reserved share of the bucket.

The turn's token counts come from `result.usage` and go on the call:
`input_tokens`, `output_tokens` (agy's `total_tokens` is input plus output, so
thinking is inside output), `reasoning_tokens` (agy's `thinking_tokens`),
`cache_read_input_tokens` and `turns_used` (`num_turns`). `cost_usd` stays
unset, because it's a subscription. The usage sync keeps its 10-minute
cadence and the prototype doesn't re-poll after each turn. agy's usage
report lags a turn: a reading seconds after a turn showed no change, and the
next reading a few minutes later did.

## Where agy runs

`AgyDelegateEngine` supports two execution modes:

- **Local (`AGY_DELEGATE_SSH_COMMAND` empty, default):** starts
  `DJANGO_ERGO["AGY_DELEGATE_COMMAND"]` (default `agy`) directly as a child of
  the Ergo process, using a local temp dir and Unix socket.
- **Remote over SSH (`AGY_DELEGATE_SSH_COMMAND` set — recommended for Ergonaut):**
  runs the unmodified `agy` binary on the single host where `agy` is installed
  and signed in (`devbox`), over Ergonaut's existing `BatchMode=yes` SSH route
  (`devbox-ssh-nodeport.devbox.svc.cluster.local:2222`, pinned NodePort host
  key, matching `ERGONAUT_AGY_USAGE_COMMAND`).

How the SSH route works:

1. Ergo listens on a private local Unix socket (`DelegateToolBridge`) and starts
   `ssh -o ExitOnForwardFailure=yes -R /tmp/ergo-agy-<id>.sock:<local_sock> ...`
   (devbox `sshd` has `AllowStreamLocalForwarding yes` and `StreamLocalBindMask 0177`,
   so the forwarded remote socket is mode `0600`).
2. Ergo sends one JSON bootstrap line over SSH stdin (keeping `ERGO_BRIDGE_TOKEN`
   and the conversation prompt out of `argv` and `ps`), which a small stdlib
   Python supervisor on devbox reads to create a private `0700` temp dir with
   `.agents/mcp_config.json` (mode `0600`), `.agents/hooks.json`, and
   `agy_mcp_bridge.py`, then spawns the unmodified `agy` binary in its own
   process group.
3. Ergo keeps SSH stdin open for the turn. On user stop, timeout, or pod crash,
   closing stdin triggers immediate `SIGTERM`/`SIGKILL` of `agy`'s process group
   and removal of the remote temp dir and forwarded socket.

Why SSH to devbox over running `/home/dev/.local/bin/agy` in an Ergonaut pod:
zero credential copies, zero credential migration, no cross-pod PID/SQLite WAL/daemon
contention on `~/.gemini/antigravity-cli/`, and no coupling of Ergonaut bot execution
to a broad `devbox-home` credential mount.

## Pre-turn fallback

Setting `delegate.fallback: engine` (default `none`) lets a bot fall back to its
own configured engine (Claude/Codex) **only before agy starts**:

- Quota or login gate closed (`quota_refusal`: unread, stale, halted, login
  error, or window >= 90%): `Bot.engine_spec` selects the bot's own engine
  directly; `agy` never starts, and `call.metadata["delegate_skipped"]` records
  the reason and stage (`quota`).
- Pre-start outage (`FileNotFoundError`/`PermissionError` spawning `agy`, or SSH
  transport/spawn failure exit `126`/`127`/`255` before `agy` emits `init`, with
  `0` tool calls executed): `run_structured_call` falls back once to the bot's
  engine and records `stage: pre_start`.
- **Never falls back** on per-bot owner/channel policy errors (`kitchen`,
  `boundcorp`, wrong `permissions.users` still raise `PolicyError`), per-turn
  non-owner participant refusals (`policy`), or any failure after `agy` emits
  `init` or executes any tool call (no partial tool-call replay).

## Turning it on (prototype)

All three must be true:

1. Host: `DJANGO_ERGO["AGY_DELEGATE_ENABLED"] = True`. The default is off.
   In Ergonaut that is `ERGONAUT_AGY_DELEGATE=true` (unset, empty or
   anything but 1/true/yes/on stays off), with `ERGONAUT_AGY_DELEGATE_COMMAND`
   (`~/.local/bin/agy`) and `ERGONAUT_AGY_DELEGATE_SSH_COMMAND` (the existing
   devbox SSH route).
2. Bot: `delegate: {agent: antigravity, enabled: true, owner: <email>, fallback: engine}`
   and `permissions: {users: [<email>]}`.
3. An enabled `type: antigravity` provider whose usage report is fresh.

The prototype bot is **ficsit**. It is Lee-only, and its tools are
Satisfactory blueprint files, so the stakes are low. Its ergo-bots config is
added with `enabled: false`, and `permissions.users` is left commented out
until Lee turns it on.


## What was verified (agy 1.5.25, devbox, 2026-12-05)

Re-run for #437 before merge, Hydrogen low. The Ergo-path checks are
`tests/test_agy_delegate_live.py` (`ERGO_LIVE_AGY=1`; skipped otherwise),
which run `Bot.ask` against a local test database with the real agy.

- **Rules:** still not loaded headless. With the same planted instruction
  ("end every reply with PINEAPPLE"), `instructions_via: prompt` answered
  "Hi! PINEAPPLE" and `rules` answered "Hi!". The default stays `prompt`.
- **Permissions:** the `mcp(ergo/*)` allow is only in the turn's
  `--settings`; agy's global `settings.json` has no allow rules. With the
  turn's `--settings` and hook, `search_web`, `run_command`, and `read_file`
  of `.agents/mcp_config.json` and of `ergo.sock` were all denied ("tool
  call denied by pre-tool hook"), the MCP call ran, and the bridge token
  never appeared in agy's output. Without the hook, `search_web` ran; a
  hook that exits non-zero lets the tool run.
- **Accounting:** a pantry turn completed in 10 s with one agy process:
  `metadata.delegate` had `status: ok`, `agy_status: SUCCESS`,
  `num_turns: 1`, a `conversation_id` and `usage`; the call had the same
  token counts and `cost_usd` unset. An agy that called `send_reply` ended
  the turn; the plain-text path is covered by the fake-agy tests (agy
  1.5.25 still called `send_reply` when asked to answer in plain text).
- **Quota halt:** with a Gemini window set to 93% used, the turn was refused
  (`policy`, "the Gemini weekly window is 93% used") and no agy process
  started.
- **Workspace trust:** fresh temp dirs never stopped at a trust screen and
  were not added to `trustedWorkspaces`.
- agy 1.5.25 lazy-loads MCP tools: before `call_mcp_tool` it tries
  `read_file` on its own schema cache
  (`~/.gemini/antigravity-cli/mcp/ergo/<tool>.json`). That read is denied
  (one error step) and the call still goes through. The cache is keyed by
  server name, so two concurrent delegated turns share it; harmless while
  only ficsit is delegated.

## What was verified (agy 1.5.23, devbox, 2026-12-05)

One Hydrogen-low turn each, in a fresh temp directory. Quota moved: the
Gemini 5-hour bucket went from 100% remaining to about 98.0% across three
small turns; `agy usage --json` itself stayed at `num_turns: 0`.

- `--settings` with `toolPermission: request-review`, `allow: [mcp(ergo/*)]`
  and `deny: [command(*), read_file(*)]` lets an MCP `tools/call` through
  with no prompt, and denies a shell command and a file read
  (`Permission denied ... Matches user-configured deny rule`).
- agy loads MCP servers from the workspace's `.agents/mcp_config.json` in
  headless `--print=` mode. It speaks newline JSON-RPC, sends
  `server/discover` before `initialize` (protocol `2025-11-25`), and
  continues if `server/discover` is rejected. The bridge's
  `2024-11-05` initialize reply was accepted by a stand-in; the real
  bridge still answers unknown methods with an error, which this run
  tolerated.
- `.agents/rules/ergo-bot.md` is not followed in headless mode (a rule
  "always say PINEAPPLE" did not appear). The same instruction in the
  prompt was followed. The default is therefore `instructions_via: prompt`.
- A fresh temp workspace did not stop at a workspace-trust prompt.
- Stream-json events are `init`, `step_update` and `result`. `result`
  carries `usage`, `conversation_id`, `num_turns` and `status`. Tool steps
  nest the name under `step_update.tool_info.parameters.ToolName`. A
  redacted transcript is `tests/fixtures/agy_stream_json_1_5_23.jsonl`.
- `--sandbox` was not passed. Orca's stored antigravity launch flag on
  this host is `--dangerously-skip-permissions`; Ergo does not pass that
  flag. Do not add it.

## Decisions (2026-12-03)

Lee answered the open questions. The design above already follows these:

1. **Subagent use:** agreed. Keep it as designed, with agy owning the loop.
2. **Approvals:** originally "refuse, tell the user"; superseded by the
   2026-12-07 scoped approval-continuation request above.
3. **Bot-started threads:** allowed when Lee is the only human participant
   and other bot authors resolve to known non-private bots. Unattributed user
   text or attachments, private-bot content, an unknown bot, another human's
   post, or another human as the chat's user is refused. Unattributed
   tool-result-only messages remain valid. No historic messages are rewritten.
4. **Context:** keep re-sending recent history. Do not pass `--conversation`.
5. **Quota:** keep halting at 90% used. Workers get no reserved share.
