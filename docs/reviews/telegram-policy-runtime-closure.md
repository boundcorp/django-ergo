# Telegram room policy: runtime review closure (PR #453)

This page records how the runtime side of PR #453 addresses the independent
final runtime reviews of commits `263f8f4`, `43e3c2c`, `7c86f10`, `e5725ef`, `835a6be` and `f1cd1d7`. The trust boundary itself is
specified in
[the Telegram room & policy contract](../telegram-room-policy-contract.md),
section 3.4. Each finding has a regression test in
`tests/test_telegram_policy_trust_boundary.py` (the `43e3c2c` findings in
`tests/test_telegram_revocation_and_upload_ledger.py`, the `7c86f10` findings
in `tests/test_telegram_runtime_final_review.py`, the `e5725ef` findings in
`tests/test_telegram_notice_recovery.py` and Ergonaut's
`apps/bots/tests/test_telegram_notice_sweep.py`, the `835a6be` and `f1cd1d7` findings in
`tests/test_telegram_sweep_bounds.py`). The test replays the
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
| P0 (review of `43e3c2c`): a queued worker still ran its task after its actor's policy went stale; the step only rejected the integrity marker. | `policy_review.envelope_refusal` re-validates the carried actor exactly as `verified_actor` does, before every worker step (each `Again` poll included) and every `background.execute`. A stale, removed or demoted actor (or a `service_actor`) never reaches the function: the worker fails with `ProvenanceRefusedError` and a clear reason, the task raises `PermissionError`, and the reason is posted to the origin room/topic directly (`notify_reply_target`, no model turn, configured chats only). Work with no envelope (Lee in Ergonaut) is unchanged. | `tests/test_telegram_revocation_and_upload_ledger.py`: `test_worker_never_runs_after_its_actor_is_revoked` (policy bump, removal, demotion), `test_worker_is_revalidated_before_every_step`, `test_background_task_never_runs_after_its_actor_is_revoked`, `test_lee_workers_are_unchanged`, `test_refusal_notice_only_goes_to_a_configured_room` |
| P1 (review of `43e3c2c`): an upload whose response was lost could be uploaded again by a retry. | `deliver_media` claims each upload in a durable per-conversation ledger (`telegram_media_deliveries`) under a stable operation key before sending. Confirmed uploads repeat as the recorded receipt (`repeated: True`); a failure after the request went out is `uncertain`, the room is told once, and `TelegramDeliveryUncertainError` is raised; an interrupted claim is never re-uploaded. Only an outright Telegram refusal (`TelegramRejectedError`) may be retried. See contract section 3.3. | `test_upload_timeout_after_accept_is_uncertain_and_not_resent`, `test_upload_tool_caller_reports_uncertainty_and_does_not_resend`, `test_upload_interrupted_between_claim_and_result`, `test_concurrent_duplicate_uploads_send_once`, `test_rejected_upload_may_retry_and_a_new_request_is_a_new_operation`, `test_sessionless_upload_in_a_worker_is_durable_and_not_resent`, `test_sessionless_upload_without_scope_refuses_before_sending` |
| P1 (review of `7c86f10`): the upload ledger was capped at 200 entries per conversation (JSONB order not even preserved), so an uncertain, in-flight or confirmed claim could be evicted and the operation uploaded again; with no saved conversation the ledger was process-local. | Each operation is its own `TelegramMediaDelivery` row (migration `0069`, a new table only) with a unique `operation_key`, claimed under a row lock; nothing is evicted. Only `sent`/`rejected` rows untouched for a year are deleted by the sweep; `sending` and `uncertain` rows never are. Rows outlive their conversation. A caller with no turn, worker or conversation to scope the record is refused before sending. | `tests/test_telegram_runtime_final_review.py`: `test_upload_claim_is_never_evicted_by_later_uploads` (uncertain, sending, sent), `test_upload_records_outlive_their_conversation`, `test_media_sweep_forgets_only_old_confirmed_or_refused_records` |
| P1 (review of `7c86f10`): a delegated `ThreadMessage` and `Bot.resume` started a turn without the live-actor gate. | `messaging._run_turn` runs `envelope_refusal` before `Bot.ask`; `Bot.resume` runs it (`messaging.refuse_resume`) before preparing or routing. A refusal makes no model call, fails the message (no sender reply, which would be a model turn) or the paused call (`error_category = "policy_refused"`, once), and posts one notice to the origin room/topic through the issuing bot's plugin. `TelegramPlugin.deliver` skips `policy_refused` calls, so the approval callback does not post it twice. | `test_revoked_delegated_message_never_enters_a_bot_turn`, `test_live_or_unenveloped_delegated_message_still_runs` (Gabe live, Lee live, no envelope), `test_resume_refuses_a_revoked_actor_before_any_preparation`, `test_resume_of_a_live_actor_proceeds` |
| P1 (review of `7c86f10`): a failed uncertainty notice, or one lost to a crash after `uncertain` was recorded, was never retried. | The notice has its own state on the row (`due` → `sending` → `sent`, or `unconfirmed` if the send timed out), set `due` in the same write as `uncertain`. A retry of the operation or the periodic `sweep_media_deliveries` (run with `replay`) posts a due notice; the claim makes it at most one delivered notice; the file is never uploaded again. | `test_failed_uncertainty_notice_is_retried_until_posted_once`, `test_crash_after_recording_uncertainty_still_posts_notice_once`, `test_notice_with_unknown_outcome_is_never_posted_again` |
| P1-1 (review of `e5725ef`): claims in the pre-0069 session ledger (`metadata["telegram_media_deliveries"]`) were ignored, so a replayed operation could upload again. | That ledger only existed on unmerged heads (`7c86f10` and earlier); production runs `61bcee8` and #453 was never deployed, so no data migration is needed. As a cheap read-only safeguard, a claim with no row whose conversation still has a legacy entry for the key (any state but `rejected`) is `uncertain`: no upload, no new row, session history untouched. | `test_legacy_session_ledger_claim_is_uncertain_and_never_reuploaded` (uncertain, sending, sent), `test_legacy_rejected_claim_may_be_tried_again` |
| P1-2a (review of `e5725ef`): a notice stuck in `sending` (the process died mid-post) was never recovered. | After `NOTICE_STALE` (10 min) the sweep moves a stale `sending` or an `unconfirmed` notice to `followup_due` and posts one follow-up worded to be true either way ("Status update: … may or may not have been delivered …"). A follow-up that dies is `followup_unsure`; nothing more is sent. Migration `0070` adds two nullable columns and one new table. | `test_crashed_notice_claim_gets_exactly_one_honest_followup`, `test_fresh_notice_claim_is_left_alone`, `test_followup_that_dies_mid_post_is_never_retried`, `test_unconfirmed_notice_gets_one_followup_after_the_stale_window` |
| P1-2b (review of `e5725ef`): in webhook mode the sweep only ran when traffic arrived. | Beat runs `ergonaut.sweep_telegram_notices` every 60 s for every bot with a Telegram plugin (existing beat; no new deployment). Claims are conditional updates, so it is safe beside the bots process's own sweep and several replicas. | `test_telegram_notice_sweep_runs_on_beat`, `test_sweep_task_sweeps_every_telegram_bot`, `test_concurrent_sweeps_post_a_due_notice_once` |
| P1-2c (review of `e5725ef`): an HTTP 4xx or `ok: false` on the notice was recorded `unconfirmed`. | `_notice_failure` classifies: 429 (honoring `Retry-After`), 408, 5xx and `ok: false` are retried with exponential backoff (60 s doubling, 6 h cap, 8 attempts); any other 4xx is `failed` at once; both failures are logged at error level. The text API's `ok: false` now raises `TelegramRejectedError` (still a `RuntimeError`). Only no answer is `unconfirmed`. | `test_permanent_4xx_notice_rejection_fails_visibly_not_unconfirmed`, `test_rate_limited_notice_waits_retry_after_then_posts`, `test_transient_notice_rejection_retries_with_bounded_backoff`, `test_text_api_ok_false_is_a_rejection`, `test_notice_with_no_token_in_this_process_stays_due_uncounted` |
| P1-2d (review of `e5725ef`): `announce_refusal` was best effort. | It records a `TelegramNotice` row first (keyed by the refused thread message, call, worker, or the task origin and text) and posts it through the same state machine, so a failed refusal notice is retried by the sweep and announced once. | `test_refusal_notice_that_fails_is_retried_by_the_sweep_once`, `test_refusal_notice_crashed_mid_post_gets_one_followup`, `test_refusal_with_a_permanent_rejection_gives_up` |
| P1 (review of `835a6be`): the retention sweep selected old terminal row IDs and deleted by ID alone, so a `rejected` row reclaimed (now `sending`) in between was deleted and a second upload of the operation could start. | `_delete_batch` deletes with the sweep's own predicate (age and terminal state) plus the selected IDs, in one `DELETE ... WHERE` statement, so a reclaimed row no longer matches and is kept. | `tests/test_telegram_sweep_bounds.py`: `test_retention_sweep_never_deletes_a_reclaimed_upload`, `test_retention_delete_is_one_statement_carrying_the_predicate`, `test_retention_sweep_still_deletes_old_terminal_rows_in_bounded_batches` |
| P2 (review of `835a6be`): notice recovery updated every stale `sending`/`unconfirmed` and `followup_sending` notice in two unbounded statements. | `_recover_notices` selects at most `NOTICE_SWEEP_BATCH` (50) IDs, oldest first, across both kinds, and updates them with the state predicate kept; a backlog is worked off over later sweeps. Contract 3.3/3.5 also no longer promise "at least once": notices may still be lost when every attempt fails, retries run out or Telegram refuses for good, and a legacy-only claim gets no notice. | `test_notice_recovery_changes_at_most_one_batch_per_call`, `test_media_notice_recovery_is_bounded_too` |
| P2 (review of `f1cd1d7`): recovery always took up to 50 first-phase (`sending`/`unconfirmed`) rows before any `followup_sending` row, each group ordered by primary key, so a sustained first-phase backlog left an older stale follow-up claim stuck forever; contract 3.3 still said the room "is told once" after an uncertain upload. | `_recover_notices` selects one batch of at most 50 rows across both kinds, ordered by `notice_at` (missing first) then primary key, and updates each kind within that batch with its state and staleness predicates kept. The contract now says a durable notice is scheduled and attempted, subject to the limits that follow. | `test_followup_recovery_is_not_starved_by_a_first_phase_backlog`, `test_notice_recovery_takes_the_stalest_rows_first` |
| P2 (review of `e5725ef`): unbounded sweep; contract overstated retention and notice certainty; a group notice target with no room had no configured-chat check. | Each sweep step works one ordered, limited batch (no whole querysets). Contract 3.3/3.5 now state the 365-day retention of `sent`/`rejected` rows, at-least-once (never exactly-once) notices, and what `.told` and the two errors mean. With a role policy, a group target with no room must be a configured room chat or passive group. | `test_sweep_handles_one_bounded_batch_per_run`, `test_group_notice_target_without_room_must_be_configured`, `test_unpoliced_legacy_group_bot_keeps_group_notices` |
| P2-RT-7: `context_builder` ignored `turn` when called without `skillset=`. An error was hidden when the reply also had partial text. Repo hygiene. | `context_builder` passes `turn` to `skillset`. An error is appended to any partial text. This page replaces the earlier review artifact that was committed to the repo. Lint passes with the repo's ruff. | `test_p2_rt7_context_builder_restricts_without_skillset` |

## Not changed, by design

- Bot tool code runs in the runtime's process and is trusted, reviewed
  code. The boundary defends against model-controlled arguments, dicts and
  kwargs supplied by callers, altered or replayed rows, key rotation, and
  config drift.
- A policy version bump invalidates envelopes that are in flight (parked
  escalations, workers, tasks). They fail closed, the origin room is told,
  and the person asks again. This includes Lee's own Telegram-started work;
  Lee's Ergonaut work carries no envelope and is unaffected.
- Runtime notices are never exactly once and not guaranteed: after a crash
  or timeout the room may get the first notice and its one follow-up, and a
  notice may still never arrive if every attempt is lost, the bounded
  retries run out, or Telegram refuses it for good (`failed`, logged, not
  retried forever). A legacy-only claim (pre-0069 session ledger, no row)
  gets no notice.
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

`deliver_media` keeps its signature. Its receipt gains `operation_key` and
`repeated`; a repeat of a confirmed upload returns `repeated: True` (treat it
as already delivered, do not announce it twice). An uncertain upload raises
`TelegramDeliveryUncertainError` (a `RuntimeError`, with `.state`,
`.operation_key` and `.told`) instead of the raw timeout: do not retry it in
the same turn or worker. Unchanged since `7c86f10`: the signature, receipt
and error shape are the same. `deliver_media` now refuses (`ValueError`, nothing
sent) only a caller with no turn, worker or saved conversation, which bot tools
and workers always have. A repeat after the chat was already told says so in
the error text. The runtime owns the uncertainty notice: durable, retried
with bounded backoff, and followed by at most one status update after a crash
(bounded retries, not exactly once and not guaranteed; `.told` only says
whether this attempt posted the first notice). On `TelegramDeliveryUncertainError` record the
delivery as uncertain and post nothing; on `TelegramRejectedError` treat it as
a definite failure (nothing arrived). The table in contract section 3.5 spells
out each outcome. Telegram's outright refusals raise
`TelegramRejectedError` (also a `RuntimeError`).
