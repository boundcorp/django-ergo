# Studio render bridge: video and speech kinds (final state of PR #461)

Status: implemented and tested offline. **Closed by default** (per-project
opt-in). The real adapter now has read-only video and speech status projections
and a real capability preflight against the bot tables/tools defined by ergo-bots
PR #452 (`docs/studio-video-speech-adapter-contract.md`, PR-only there, not
deployed); a bot lacking them keeps the kind `503 kind_unavailable`. No provider,
queue, cluster or secret was touched.

## Contract

- **Jobs are homogeneous.** One `kind` per submit (`image` default, `video`,
  `speech`), stored in `StudioBridgeJob.kind`. A submit whose body kind is
  unknown, whose intents carry fields of another kind, or whose intents declare a
  different `kind`, is rejected 400 with zero writes (`invalid_payload`,
  `mixed_kinds_rejected`). Image requests, hashes, intake text and responses are
  byte-identical to before (`kind` is omitted from image responses).
- **Opt-in gate.** Project policy `allowed_kinds` (default `["image"]`) is
  checked first: a kind not listed is `503 kind_unavailable` (the same code the
  real adapter returns), before any other check and with zero writes. Per-kind caps: `max_intents_by_kind` (hard caps image 500, video 4,
  speech 8), `max_video_seconds` (fixed recipe is 5), `max_speech_chars` (<=2000).
  `free_route_only` stays mandatory.
- **Fixed route bindings** (server side, never client-supplied; a client
  `provider`/`model`/`route` key is a 400): image `ryan-h3/h3`, video
  `ryan_minimax` with model `i2v graph via Ryan API (graph=i2v; model name not
  reported)` (descriptive provider label `MiniMax (Ryan API)`; the Ryan API reports
  no real model id, 59 chars, within the 64-char `route_model` column), speech `ryan-qwen-tts/qwen3-tts`.
  A queue row that reports another provider/model is never adopted
  (`reconciliation_required`, job `uncertain`).
- **Video intent**: `intent_id, shot, revision, attempt, prompt (<=2000), speed
  (quality|balanced|fast|turbo, default turbo), first_frame_artifact_id,
  first_frame_sha256`. The recipe is fixed at 5 s, 9:16; `seed`, `seconds`,
  `aspect_ratio`, `megapixels` and anything else are rejected. The first frame
  must be a done, verified **image** artifact of the same bridge project,
  account, service and bot (same fixture mode) whose SHA-256 equals
  `first_frame_sha256`; every failure returns one uniform
  `400 source_artifact_invalid`. The queue item carries the artifact's contained
  relpath as `first_frame` plus `first_frame_sha256`; the bot uploads, Studio
  never does.
- **Speech intent**: `intent_id, shot, revision, attempt, text (<=2000 and <=
  policy), language ("auto" or a code), seed (derived from intent_id if absent)`
  and exactly one voice mode: `voice` (preset, optional `instruct` <=500) or
  `voice_description` (<=500); `instruct` without `voice` is rejected.
- **Fingerprints.** Per-intent fingerprints hash the kind, fixed route and
  normalized parameters (video: first-frame artifact id and sha); the request
  SHA-256 adds `kind` and route for non-image kinds, so the same body under
  another kind never replays. Idempotency is exact-body (409
  `idempotency_conflict` otherwise). The service turn text pins the canonical
  items by `items_sha256` and the bridge script hash is part of the intake body.
- **No approval minted.** Authorization for video/speech goes only through the
  bot's own authorize tools inside the restricted service turn (no human actor,
  `is_super_admin` false), exactly like image `authorize_free`, reviewed by the
  role policy. `video_queue_register_title`, `*_approve` and any paid tool are
  not allowlisted. Auto-drain: image and speech only; video has no auto tool and
  `enable_auto_drain` is `403 auto_drain_not_permitted`.

## Single constants table (`studio_bridge/kinds.py`)

Route bindings, tool names, extra enqueue args and content types per kind live in
`KIND_SPECS`; `queue_adapter.ALLOWLISTED_BOT_TOOLS` and `intake.QUEUE_TOOLS` are
derived from it, and `build_plan` refuses any tool outside the kind's entry.
Shapes as defined by ergo-bots #452 (one-line changes there):

| kind | enqueue | authorize | status | auto |
|---|---|---|---|---|
| image | `ryan_image_queue_enqueue(items_json, job)` | `ryan_image_queue_authorize_free(project, episode, intent_ids_json, job)` | `ryan_image_queue_status` | `ryan_image_queue_auto` |
| video | `video_queue_enqueue(items_json, manifest_path="")`; the job label rides in each item as `job` | `video_queue_authorize_free(project, episode, intent_ids_json, job)` | `video_queue_status` | none |
| speech | `ryan_speech_queue_enqueue(items_json, job)` | `ryan_speech_queue_authorize_free(...)` | `ryan_speech_queue_status` | `ryan_speech_queue_auto` |

Items: video `intent_id, project, episode, shot, revision, attempt, provider,
model, prompt, seconds=5, aspect_ratio=9:16, speed, first_frame,
first_frame_sha256, job`; speech `intent_id, project, episode, revision, attempt,
provider, model, text, language, seed, voice[+instruct] | voice_description`.

## Status and artifacts

- `read_status(kind=...)` is a read-only projection by the exact globally bound
  queue intent ids (no tool run, no `ToolContext`, no actor, no write). Row
  fields consumed by the service: `intent_id, state, fingerprint, provider_ref,
  output, sha256, job, closed_out`, optional `provider`, `model`, `content_type`,
  `size_bytes` (a disagreement with the verified bytes needs reconciliation) and,
  for video, `has_audio`. The bridge reports `has_audio: null` unless the row
  supplies a boolean; it never infers it. Speech artifacts report `duration_ms`
  from the verified WAV header.
- **Real video projection** (`VideoJob`, `VideoJobEvent`, `VideoQueueControl`):
  `job` is the enqueue event's `evidence.source.job`; `provider_ref` is
  `remote_job_id`; `fingerprint` is a bridge-side SHA-256 over enqueue-fixed
  identity (`intent_id, project, episode, revision, attempt, prompt_sha256,
  first_frame_sha256, route, lane`; the table has none), so later drift needs
  reconciliation; a lane/route other than `ryan_minimax` is reported as another
  provider and never adopted. Free authorization is reported only for a row with
  `approval` set whose latest `approved:` event carries `free_authorization`
  with this exact source `job`, `cost_basis == "ryan_hosted_free"` and the
  intent among its `members`, and with no `free authorization revoked` event.
  Pause state is the `ryan_minimax` `VideoQueueControl` (absent control = paused).
  The **raw MP4 is preferred** (`output` + `sha256` + `size_bytes`); the trimmed
  derivative is used only when no raw output is recorded and is always reported
  `has_audio: false` (it is the bot's `-an` cut), never with audio. For raw,
  `has_audio` is `bool(probe["audio"])` only when that is a list, else `null`.
- **Real speech projection** (`SpeechJob`, `SpeechQueueControl`): `job` is
  `origin.job`; `provider_ref` the persisted `sj_` reference; `fingerprint` the
  row's. Free authorization needs `authorization` with `revoked is False`, the
  Ryan free `cost_basis`, the intent among `members` and a matching origin job.
  The scope is paused unless its `SpeechQueueControl.enabled` (auto-drain state).
  The status also carries `blocked_for_reconciliation` (global
  `submitting`/`ambiguous` rows) and `max_in_flight: 1`. An output is adopted
  only when the row records `sample_rate == 24000`, `channels == 1`, a hash and a
  `.wav` path; the WAV header (PCM16 24 kHz mono, exact RIFF extent) is then
  re-verified from the bytes.
- **State mapping.** Known bot states (`queued, submitting, submitted, running,
  downloading, done, failed, ambiguous, remote_missing, download_failed,
  cancel_requested, cancelled`) map to the same names in the bridge vocabulary
  (in flight / terminal / reconciliation as for image); any other value maps to
  `unknown`, which needs reconciliation and is never progress or success.
- **Output paths.** The bot stores absolute paths. The adapter turns one into a
  path relative to the `local_shell` artifact root only when it is lexically
  inside it (no `..`); anything else (including a video queue dir configured
  outside the root via `STORYTIME_VIDEO_QUEUE_DIR`) yields no output, so the
  intent needs reconciliation. The later no-follow, spooled-snapshot
  verification and streaming are the existing shared code, not duplicated.
- Artifacts: `content_type` and `size_bytes` are stored per artifact (already in
  the model). The artifact type must match the kind (`video/mp4`, `audio/wav`,
  image types) or the intent needs reconciliation.
- **Streaming.** MP4 (100 MiB, `ftyp` box) and WAV (20 MiB, RIFF/WAVE PCM16
  24 kHz mono; the RIFF declared size must equal the file, every chunk must fit
  inside it, exactly one `fmt ` before one `data`) are copied in 64 KiB chunks into a
  private anonymous spool while the SHA-256 is computed incrementally, then
  verified from that copy. Reads are served with a `StreamingHttpResponse`
  (`Content-Length`, `X-Artifact-SHA256`) **from the spool**, so the bytes sent are
  exactly the verified snapshot; a later change to the source file never reaches
  the client. The spool is closed when the response ends.
  Images keep the bounded in-memory path (10 MiB, decoded for validation).
- Migration `0015_studio_bridge_intent_spec` adds `StudioBridgeIntent.spec`
  (JSON, kind-specific normalized parameters; empty for image). `0014` added
  `StudioBridgeJob.kind`.

## What remains closed, and what the bot must provide

Closed by design:

- **Capability preflight.** `StorytimeBotQueueAdapter.preflight` for video and
  speech requires the kind's tables (`queue_adapter.KIND_TABLES`) and every
  `always_required` tool (plus the authorize/auto tools when requested) on the
  loaded bot, on every submit and every status read. Missing anything is `503
  kind_unavailable` with zero writes. Queue writes by the receiver still fail
  closed (`service_actor_policy_unsupported`); writes happen only in the
  restricted service turn through the bot's own tools.
- **Project policy.** No project is opted in by default (`allowed_kinds`). Do
  not raise it until ergo-bots #452 is deployed.
- **No approval minting.** Enqueue grants nothing; free route only; the plan
  names only enqueue, authorize_free and (speech) auto. `video_queue_register_title`,
  `video_queue_revoke_free`, `*_approve`, speech revoke/reconcile are never
  allowlisted. Video has no auto tool.
- The video `route_model` is the descriptive constant `kinds.VIDEO_MODEL_LABEL`
  (identical to the bot's `MODEL`).

Residual gaps (stated exactly):

1. #452 is PR-only and undeployed; nothing here ran against a live bot or provider.
2. The job-level `authorized_free` flag is latched true by the service once seen
   (as for image); a later bot-side revocation is reflected by the projection but
   does not clear it.
3. The video fingerprint is bridge-derived (no bot column); speech scope pause is
   the scope-wide `SpeechQueueControl` (the bridge cannot check its origin actor).
4. Speech drain by Studio's service origin needs the sealed auto-drain call
   (`enable_auto_drain` and project `auto_drain_enabled`); without it speech rows
   stay queued by design.
5. The image leg of the cross-repo pairing is the existing fixture image queue
   (used as the video first frame), not the bot's real `ImageJob` tools.
6. Video outputs outside the `local_shell` root are not adopted.

## Tests

`api/tests/test_studio_bridge_kinds.py` (video/speech caps, schema, forged
routes, mixed kinds, opt-in gate, source-image binding, missing tools,
real-adapter closure, end-to-end through the real service turn and policy
reviewer, streaming reads, corrupt/tampered media, idempotency, kind-bound
fingerprints, allowlist, image unchanged) and `test_bridge_media_artifacts.py`
(MP4/WAV verification, chunking, tamper after verify, limits, symlinks).
`test_bridge_real_video_speech.py` (+ `bridge_table_fakes.py`, a faithful in-repo
fake of the exact #452 table shapes) drives the real projection through the real
service: enqueue -> authorize -> status -> verified streamed artifact for video
and speech, every state mapping, audio evidence, raw/derivative selection, and
each refusal (outside root, `..`, symlink, bad/wrong hash, size or header
mismatch, wrong rate, foreign job, wrong route, revoked/foreign authorization,
fingerprint drift, missing tables/tools with zero writes).
`test_bridge_crossrepo_bot_tables.py` loads the real #452 `tables.py` and
`video_queue.py`/`speech_queue.py` from a checkout (`ERGO_BOTS_452_CHECKOUT`,
default the devbox review checkout; skipped with a reason if absent) and runs
the real tools under the bridge's sealed service turn, then the bridge reads
the real tables. Conversely the #452 `storytime/integration/bridge_service_fixture.py`
runs against this branch (see that repo's contract doc for the command).

## Sealed plan helper for the bot-side consumer

`ergonaut.studio_bridge.intake.sealed_plan_for_actor(actor) -> list[dict]` returns
the exact ordered calls (`{"tool", "arguments"}`) the bridge sealed into an
admitted service request, for a bot tool to compare against the call it is about
to make. Pure read. It requires a `VerifiedActor` with `kind == basis ==
"service"`, `is_super_admin` false and non-empty `service_request_id`,
`issuer_id`, `project_id`, `script_revision`, `script_sha256`, `bot_name`; loads
the `ExternalServiceRequest`; checks the bindings, the runtime seal
(`is_valid_intake_row`), that the issuer, its credential and the project are
still live in `bot.yaml` (revocation), the stored canonical body hash, and the
**required** matching `StudioBridgeJob` (`intake_request_id`, bot, issuer, Studio
project, script). The whole plan is then validated against the job kind's
allowlisted tools: a non-empty list of `{tool, arguments}` dicts (no extra keys),
each tool in the kind's enqueue/authorize/auto set, in that order without repeats,
with exactly the expected string arguments (`enabled` is `true`). Any failure raises
`intake.SealedPlanError(PermissionError)` with a short `reason` code
(`not_service_actor, incomplete_actor, no_bridge_job, lookup_failed, unknown_request,
binding_mismatch, seal_invalid, issuer_revoked, body_invalid, body_hash_mismatch,
plan_invalid, job_mismatch`); a partial or empty plan is never returned.

### Scheduled ticks: `revalidate_service_request`

`intake.revalidate_service_request(service_request_id: str, *, bot) -> tuple[VerifiedActor, list[dict]]`
is for scheduled ticks (ergo-bots) that hold only a stored request id and their bot.
It loads the `ExternalServiceRequest` by pk, requires the runtime seal
(`is_valid_intake_row`) and `row.bot_name == bot.name`, and rebuilds the actor
only through the runtime (`service_intake.envelope_for_request(row)` then
`service_intake.verified_service_actor(env["service_actor"], bot)`), so the live
issuer, transport, credential reference, project, human role and policy
version/hash are re-checked at call time; a stored actor dict is never trusted.
The result must be a `kind == basis == "service"`, non-super-admin actor whose
`service_request_id`, `issuer_id`, `project_id`, `script_revision` and
`script_sha256` match the row. The plan comes from the same validator as
`sealed_plan_for_actor` (stored body hash, strict plan parse, required matching
`StudioBridgeJob`, kind allowlist shape). Pure read: no writes, no tool execution.
Any failure raises `intake.SealedPlanError(PermissionError)` with a short reason
code (the codes above; `issuer_revoked` also covers a changed role, policy
version/hash or credential, `seal_invalid` a forged or mutated row, and
`binding_mismatch` a wrong bot or actor/row disagreement).

Reproducing the real admission fixture elsewhere: copy `bridge_env` from
`api/tests/test_studio_render_bridge.py` with `api/tests/studio_bridge_support.py`
(real bot, telegram role policy, service intake; only provider, reviewer and
Telegram API are faked), submit with `_submit(...)` and `bridge_env.auto_drain =
False`, take the `ExternalServiceRequest`, and build the actor with
`studio_bridge_support.actor_for_row(row, **overrides)`. The tests are the
`test_sealed_plan_*` cases in `api/tests/test_studio_bridge_kinds.py`.
