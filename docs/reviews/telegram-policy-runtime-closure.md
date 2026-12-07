# Telegram room policy: runtime review closure (PR #453)

This page records how the runtime side of PR #453 addresses the independent
final runtime review of commit `263f8f4`. The trust boundary itself is
specified in
[the Telegram room & policy contract](../telegram-room-policy-contract.md),
section 3.4. Each finding has a regression test in
`tests/test_telegram_policy_trust_boundary.py`. The test replays the
reviewer's held-out repro and checks the fixed behavior. The tests are
synthetic: Telegram's API is faked and they make no network or model calls.

This page records the fixes; it does not approve the PR. The PR still needs
its own independent review and CI. `ergo-bots` PR #443 has to follow the
contract (see "For ergo-bots" below) and needs a separate review.

## Findings and fixes

| Finding | Fix | Test |
|---|---|---|
| P0-RT-1: `TrustedEnvelope.seal` signed any dict a caller passed, `service_actor` included. Seals had no binding or domain separation. `BotTasks` kwargs were trusted unsigned, and `workers.start` re-signed them. `WorkerContext(turn_envelope=...)` accepted a raw dict. | `TrustedEnvelope` now only names a worker row (`for_worker`). `verified_dict` re-reads the row, re-verifies its seal, and refuses any session other than the worker's own. `seal` and `sign_envelope` are removed. Seals use `salted_hmac` per version and purpose. A worker seal is bound to (bot, session, worker, function) and a task seal to (bot, task). `BotTasks.start` seals the envelope, and `execute` refuses one that is unsigned, tampered or sealed for something else. `WorkerContext` takes no envelope. `service_actor` still fails closed. | `test_p0_rt1_no_caller_minting_and_seals_are_bound` |
| P0-RT-2: a tampered worker seal, or one checked after a `SECRET_KEY` rotation, returned `{}`, which is unrestricted outside a room. Removed users, demoted users, envelopes from before a policy bump, and envelopes replayed from another bot still verified as `super_admin`. | A seal that fails verification yields the `untrusted_envelope` marker: restricted, no actor, `owner_turn` False. The worker step refuses to run. `verified_actor` re-validates on every use against the issuing bot's live config: the user must be present with exactly that role, `policy_version` and `policy_sha256` must be current (never rewritten), and the room and chat must be configured. | `test_p0_rt2_tampered_worker_fails_closed_and_never_runs`, `test_p0_rt2_removed_demoted_policy_bumped_and_cross_bot_fail_closed`, `test_p0_rt2_cross_bot_actor_is_checked_against_the_issuing_bot` |
| P0-RT-3: if Lee's DM was unopened, the raw prompt, preview and buttons went to the partner QA room instead. If every send failed, the code raised before parking the call, which locked the room. | Prompts go only to verified super_admin-only chats: super_admin DMs, or groups whose members Telegram reports as exactly the bot plus super_admins. The partner room is never a destination. The call is always parked non-blocking. A prompt that could not be delivered is stored on the call and retried with backoff, and right away when a super_admin writes to the bot privately. The partner gets one honest notice and no repeats. | `test_p0_rt3_unopened_dm_is_queued_not_leaked_and_room_stays_open`, `test_p0_rt3_shared_room_is_never_an_approval_destination` |
| P0-RT-4: a resumed `ThreadMessage` escalation sent its reply twice: once from `after_turn` in `Bot.resume`, then again from the callback's `deliver`. | Before sending, `send_result` records a durable claim on the call in `telegram_deliveries`, keyed `reply` or `approval:<stamp>`. A send that raised is recorded as `uncertain` and is not resent. | `test_p0_rt4_resumed_thread_message_escalation_replies_once`, `test_p0_rt4_uncertain_delivery_is_not_resent` |
| P1-RT-5: a partner message posted in between made the resumed call's authorization fail. `Bot.resume` dropped `thread_message`. A parked call could resume while another call's `tool_use` was still open. | Another verified participant's own message is skipped and never counts as authorization. `Bot.resume` keeps `thread_message`. While a different call in that chat is blocked on approval, the callback waits and sends a note. | `test_p1_rt5_intervening_partner_and_resumed_delegation_authorize`, `test_p1_rt5_callback_waits_for_a_blocking_call` |
| P1-RT-6: an oversized source that was not on local disk reported the preview's hash as its own. Filenames containing `../` escaped the staging directory. Reads blocked the event loop. Short clips had a truncation floor of 0 s. | One streaming pass hashes the source and stages it in the temp directory under a sanitized name. All media I/O runs in a thread. The truncation floor is `max(0.95·d, d−2) − 0.1 s`. | `test_p1_rt6_media_hash_staging_and_truncation` |
| P2-RT-7: `context_builder` ignored `turn` when called without `skillset=`. An error was hidden when the reply also had partial text. Repo hygiene. | `context_builder` passes `turn` to `skillset`. An error is appended to any partial text. This page replaces the earlier review artifact that was committed to the repo. Lint passes with the repo's ruff. | `test_p2_rt7_context_builder_restricts_without_skillset` |

## Not changed, by design

- Bot tool code runs in the runtime's process and is trusted, reviewed
  code. The boundary defends against model-controlled arguments, dicts and
  kwargs supplied by callers, altered or replayed rows, key rotation, and
  config drift.
- A policy version bump invalidates envelopes that are in flight (parked
  escalations, workers, tasks). They fail closed and the person asks again.
- The skill set hides the optional privileged plugins (`orca`, `kubectl`,
  `browser`, `dev`, `runpod`) from restricted actors. They have no
  additional guard at execution time. That would be a P2 defense-in-depth
  addition; no current path reaches them.
- No Studio or other service endpoint can submit an actor. No keys or
  credentials were added.

## For ergo-bots

Base decisions only on `verified_actor(ctx)` / `is_restricted_actor(ctx)` (or
`ctx.actor_role` / `ctx.is_restricted_actor`). Do not build, seal or verify
envelopes in bot code. `TrustedEnvelope.seal`, `sign_envelope` and
`TrustedEnvelope(envelope=..., signature=...)` no longer exist, and the
runtime never puts a `TrustedEnvelope` in `ctx.turn`. If `approval_room` is
set, it must be a super_admin-only chat; otherwise the runtime skips it and
uses the super_admin's DM.
