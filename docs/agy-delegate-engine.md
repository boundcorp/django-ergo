# agy delegate engine (design and prototype)

Status: prototype, off by default. Headless behavior was checked on devbox
with agy 1.5.23 on 2026-12-05 (see [What was verified](#what-was-verified-agy-1523-devbox-2026-12-05)).
It is not turned on.
Read [antigravity.md](antigravity.md) first: it covers the terms and the
worker route.

## Decision

agy may run a bot's turn only if **agy owns the whole turn**. Ergo starts the
unmodified `agy` once per turn and gives it three things:

- the conversation as a prompt,
- the bot's instructions as a workspace rule,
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
2. **Workspace:** a fresh private temp dir with only two files:
   - the bot's instructions in the prompt (`instructions_via: prompt`, the
     default; headless agy 1.5.23 does not load `.agents/rules/*.md`).
     `rules` still writes `.agents/rules/ergo-bot.md` for a later agy that
     loads it;
   - `.agents/mcp_config.json`: one stdio server, `ergo`, which is
     `agy_mcp_bridge.py <socket>` with a per-turn token.
3. **agy:** `agy --print= --input-format=stream-json --output-format=stream-json --settings <json> [--model <slug>]`
   is run in that directory, with one `{"event":"user",...}` line on stdin.
   This is the invocation Orca uses (stablyai/orca
   `commit-message-agent-specs-secondary.ts`). `--settings` allows
   `mcp(ergo/*)` and denies agy's own `read_file`, `write_file`, `command`,
   `read_url` and `execute_url`, so the bot's tools are its only tools.
4. **Bridge:** agy starts the relay. The relay forwards `tools/list` and
   `tools/call` over a Unix socket to the Ergo process that runs the turn.
   That process runs each call through the same `_Run.run_tool` and
   `dispatch_tool` path as a normal turn, so the bot's `ToolContext`, user,
   skills and plugins are the same.
5. **End:** the reply is the bot's output tool (`send_reply`) if agy called it
   over MCP. Otherwise agy's final `result.response` text is taken as a plain
   reply. The call stores `metadata.delegate` with the tool calls and their
   outcomes, agy's step events, the duration and the conversation id. agy's
   text is never fed into another model loop.

## Tool gates, approvals, budget, timeouts and attachments

- **Approvals:** a person can't be asked mid-turn, because the turn is
  agy's. A tool that `requires_approval` runs only if its toolkit's own
  `auto_approve` review passes, with the same fence as a normal turn.
  Otherwise agy gets a tool error that says it needs approval and wasn't run.
  There is no bypass and no pending-approval card. Lee decided on
  2026-12-03 to keep "refuse, tell the user".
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

Steering messages can't be added to agy's turn: the prompt is sent once and
stdin is closed. A message that arrives while agy is running goes into the
history, and agy sees it on the next turn.

Context is that prompt's recent history (`history_messages`, default 40).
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

There are no automatic retries. A retry would spend quota again on a turn
whose tool side effects may already have happened.

## Owner-only guard

A delegated turn runs on Lee's personal Google AI subscription, and Google's
terms forbid sharing an entitlement across users. The guard has two layers.

- **Per bot** (`bots.delegate.delegate_refusal`, checked when the engine is
  picked). It refuses unless:
  - `delegate.owner` is set;
  - `permissions.users` is exactly `[owner]` (empty means everyone);
  - the bot has no `telegram` plugin.

  This refuses kitchen (its Telegram thread is shared with the household) and
  the root `boundcorp` bot (no `users`, routes for the household).
- **Per turn** (`conversation.delegate.owner_only_refusal`). The owner must
  be the chat's only human participant. It refuses unless:
  - the chat's user is the owner (username or email);
  - every human-authored user message is from that user (`kind: django_user`
    and that user's id).

  Bot (`kind: bot`) and system (`kind: system`) messages from Ergo are
  allowed, so a thread that devbox or the root bot started for Lee can run.
  A Telegram user, another Django user, or any other human participant
  still refuses the turn.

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

The turn's token counts come from `result.usage` when agy reports them and
go on the call; cost stays 0, because it's a subscription. The usage sync
keeps its 10-minute cadence. The prototype doesn't re-poll after each turn.

## Turning it on (prototype)

All three must be true:

1. Host: `DJANGO_ERGO["AGY_DELEGATE_ENABLED"] = True`. The default is off.
2. Bot: `delegate: {agent: antigravity, enabled: true, owner: <email>}` and
   `permissions: {users: [<email>]}`.
3. An enabled `type: antigravity` provider whose usage report is fresh.

The prototype bot is **ficsit**. It is Lee-only, and its tools are
Satisfactory blueprint files, so the stakes are low. Its ergo-bots config is
added with `enabled: false`, and `permissions.users` is left commented out
until Lee turns it on.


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
2. **Approvals:** keep "refuse, tell the user". No pending card.
3. **Bot-started threads:** allowed when Lee is the only human participant.
   Every human-authored message must be Lee's. Bot and system messages from
   Ergo bots are allowed. Another human's post, or another human as the
   chat's user, is still refused. The per-bot guard is unchanged.
4. **Context:** keep re-sending recent history. Do not pass `--conversation`.
5. **Quota:** keep halting at 90% used. Workers get no reserved share.
