# Plan to production: agy delegate engine (#437)

Status: plan only. The prototype stays off
(`DJANGO_ERGO["AGY_DELEGATE_ENABLED"]` default false, ficsit
`delegate.enabled: false`). This does not merge #437, start a bot on agy,
or touch agy's credentials. Terms and the allowed shape are in
[antigravity.md](antigravity.md) and the draft
[agy-delegate-engine.md](agy-delegate-engine.md) on
`leewardbound/antigravity-agy-engine`.

The allowed shape does not change: one unmodified `agy` process per turn,
agy owns the loop, Ergo serves bot tools over MCP and takes the final
reply. No `agy -p` shim under `structured._run_loop`. No omp. No credential
files.

## Remaining live checks

Run these on devbox with agy 1.5.23 (or newer), one Hydrogen-low turn each,
on ficsit only, flag on in a local settings override that is not committed.
Stop if any check fails. Do not pass `--dangerously-skip-permissions`.

**Done 2026-12-05 on agy 1.5.25, all three passed** (details in
[agy-delegate-engine.md](agy-delegate-engine.md#what-was-verified-agy-1525-devbox-2026-12-05);
rerun with `ERGO_LIVE_AGY=1 pytest tests/test_agy_delegate_live.py -s`).
They ran through `Bot.ask` on a local test database with a ficsit-shaped
bot, not in Ergonaut. Check 2 found that `--settings` does not deny
`search_web`; #437 now adds a default-deny PreToolUse hook. What only
production can show: whether agy runs in an Ergonaut pod at all (see
"Where agy runs" in the engine doc).

1. **System prompt via rules.** Already failed on 2026-12-05: headless agy
   did not follow `.agents/rules/ergo-bot.md`. The prototype default is
   `instructions_via: prompt`, which did follow a planted sentence. Before
   production, re-check a current agy: if rules still do not load, keep
   `prompt` and record the version. Do not depend on rules until a transcript
   shows the planted sentence from the file and not from the prompt.
2. **MCP permission location.** Already checked: `--settings` with
   `allow: [mcp(ergo/*)]` and `deny` on `command(*)` and `read_file(*)` let
   an MCP call through and denied a shell and a file read. Re-check that
   the allow entry is the workspace `--settings` file the prototype writes,
   not `~/.gemini/antigravity-cli/settings.json` (that global allow is for
   Orca reporting, a different permission). Confirm a denied tool cannot
   be reached by asking agy to read the socket path or the token env.
3. **Turn and usage accounting.** Confirm `result.usage`, `num_turns`,
   `conversation_id` and `status` land on `metadata.delegate` and on the
   call's token fields, cost stays 0, and `agy usage --json` still shows
   `num_turns: 0` for the usage command itself. Confirm a turn that ends
   without `send_reply` stores agy's final text and does not start a second
   model call. Confirm the 90% halt refuses the next turn without starting
   agy.

## Rollout order

1. Land #437 still default-off. CI only. No Ergonaut setting change.
2. **ficsit only.** Lee-only, blueprint files, low stakes. First decide where
   agy runs for Ergonaut turns (engine doc, "Where agy runs"). Then set
   `permissions.users` to Lee's email, `delegate.owner` to that same email,
   `delegate.enabled: true` in ergo-bots, and on Ergonaut
   `ERGONAUT_AGY_DELEGATE=true` plus `ERGONAUT_AGY_DELEGATE_COMMAND` (the
   `ergonaut-config` configmap in boundcorp/infra-octo). One chat, Lee
   watching.
3. Next bots, only after ficsit has a week of turns with no guard refusal
   surprise and no tool that needed a human approval: owner-only bots with
   no Telegram plugin and no household audience. Not kitchen. Not the root
   `boundcorp` bot. Not any bot whose `permissions.users` is empty or lists
   anyone else. Not a private or `self_health.scope: personal` bot.
4. Do not add a second Google account to spread load. That is the rotation
   the terms forbid.

## Quota

Bot chat and coding workers share one Gemini 5-hour and weekly bucket on
one AI Pro login. The prototype already refuses a delegated turn at 90%
used and does not reserve a share for workers. Keep that. Consequences:

- A busy coding-worker hour can halt bot chat, and a long bot chat can
  make `antigravity` workers unroutable. That is the point of one bucket.
- Do not poll usage faster than the existing 10-minute floor. A usage read
  that shows `num_turns > 0` still halts polling.
- Before relying on the bucket, record a week of ficsit plus normal worker
  use: 5-hour remaining at peak, weekly remaining, and how often the 90%
  gate fired. If bot chat alone would sit over 90% most days, do not move
  more bots, and do not downgrade Claude.

## Fallback to Claude

When the quota gate, the login check, or the agy process fails, the turn
must not retry on agy (side effects may already have run). It also must
not silently re-enter an agy loop.

The fallback is the bot's existing Claude engine for the **next** user
message, not a second model call inside the failed turn:

- Guard or quota refusal: call `failed` / `policy`, agy never starts, the
  user sees the refusal. The following message routes to Claude if
  `delegate` is skipped when the gate is closed. That skip is the missing
  piece: today a delegate-enabled bot has no second engine for that turn.
  Implement "gate closed → this turn uses the bot's Claude engine" only
  for a refusal that happens **before** agy starts. After agy has started,
  the turn stays failed and the user sends again.
- agy down, timeout, or non-SUCCESS: turn failed, category as the prototype
  specifies. No automatic Claude continuation of agy's partial tool calls.
- Workers already fall through the router when the antigravity candidate
  is stale or halted (`docs/antigravity.md`). Leave that path. Do not add
  a worker fallback that calls agy as a model.

### Design: pre-start fallback (next PR after #437)

Not built in #437. Proposed title: "feat: agy delegate falls back to the
bot's engine before agy starts".

- **Where it plugs in:** `Bot.engine_spec` calls
  `bots.delegate.delegate_engine_spec(bot)`. Give it the session and a
  `delegate.fallback: engine` key (default `none`, today's behavior). With
  `engine`, it runs the same gate `run_delegated` runs first
  (`quota_refusal` on the `antigravity` account: unread, stale, halted,
  login error, or a window at 90%) and returns `None` when the gate is
  closed, so `engine_spec` continues to the bot's own `engine:` (Claude)
  exactly as on main. agy never starts.
- **What does not fall back:** the per-bot owner guard (a config error
  stays a `PolicyError`), and anything after agy's process started:
  timeout, non-SUCCESS, crash, stop. Those keep failing the turn. The one
  start-time case that may fall back is the spawn itself failing
  (`FileNotFoundError`/`PermissionError` from `create_subprocess_exec`),
  because nothing ran. It would surface as a new `DelegateUnavailable` that
  `run_structured_call` turns into one `_loop` run on the bot's engine.
- **Record:** the turn's call gets `metadata.delegate_skipped =
  {"reason": ..., "engine": ...}`, so the 90% gate firing is countable
  (the plan's "how often the 90% gate fired").
- **Sessions:** messages are engine-neutral and `_session_engine` already
  switches a session's engine per turn, so a chat can alternate between agy
  and Claude turns. The Claude turn compacts as usual; a delegated turn
  skips compaction.
- **Race:** `run_delegated` keeps its own guards. If the gate closes
  between selection and start, the turn is refused (`policy`) as today,
  not re-routed.
- **Open question for Lee:** should a chat that fails the per-turn owner
  check (another human in the thread) also fall back to Claude rather than
  be refused? That is main's behavior for that chat, and agy never starts.
- **Tests:** gate closed (each of the four quota reasons) gives the
  `claude` spec and no agy process; spawn failure falls back once;
  timeout and non-SUCCESS don't; fallback `none` keeps today's refusal.

## Latency

A delegated turn is one agy process plus MCP round-trips, not one API
completion. Expect the first token later than Claude Code's shim, because
agy plans before it calls `send_reply`. The prototype timeout is 600s for
the whole turn. For ficsit, log `metadata.delegate` duration and the step
count for the first 20 turns. If the median is over a minute for a
one-tool reply, stop the rollout and look at model slug (Hydrogen-low vs
Neon) before adding bots. Do not compensate by skipping the owner guard
or by passing `--dangerously-skip-permissions`.

## Approval tools

Unchanged from Lee's 2026-12-03 decision: a tool that
`requires_approval` runs only when its toolkit `auto_approve` review
passes. Otherwise agy gets an error and the tool does not run. No pending
card, no bypass, no "approve in the next turn" that replays the call.
Bots moved onto agy must not depend on a human approval mid-turn. If a
bot does, it stays on Claude.

## ToS: how each prohibition is avoided

| Prohibition | How this plan avoids it |
|---|---|
| Raw model proxy for an external agent loop | agy owns the turn. Ergo does not send model requests, tool results, or another agent's loop into agy. The Claude/Codex shim is not copied. |
| Credentials outside agy | Usage and login health run `agy` and read stdout. No reads of `~/.gemini/` credential files. The chat-tools token is an Ergonaut signature, not an agy token. |
| Account sharing or rotation | One login, Lee's bots, owner-only guard, no second account, no Orca "save account / select". |
| Modified runtime | Official binary, no wrapper that rewrites requests, no `--dangerously-skip-permissions`. `--settings` allow/deny is supported configuration. |

## Before Claude $100 → $20

Today every bot chat runs on the Claude subscription. All of the following
must be true, in this order, before that spend can drop. None of them is
true yet.

1. #437 is merged, still default-off, and the three live checks above
   passed on the merged code, not only on the prototype branch.
2. ficsit has run on the subscription for a week with the audit log and
   the 90% gate behaving as written.
3. The bots that would leave Claude are listed, each one owner-only, no
   shared channel, and none of them need mid-turn approval. Kitchen,
   boundcorp, and any multi-user bot stay on Claude (or on a metered API,
   not on agy).
4. A measured week shows the shared Gemini bucket staying under 90% with
   those bots plus coding workers. If it does not, the $20 Claude plan
   still has to carry the overflow, so the downgrade waits.
5. The pre-start Claude fallback exists and has been seen to take a turn
   when agy is halted, without starting agy.
6. Lee accepts that a failed mid-turn (timeout, crash, tool side effects)
   is not replayed on Claude, so some turns will just fail.
7. Orca's Antigravity usage meter stays off, and nobody saves agy accounts
   in Orca (see antigravity.md open questions).

Until those hold, the $100 Claude plan is what bot chat runs on. Do not
downgrade first and backfill the engine.
