# Studio render bridge: video and speech follow-up (incomplete)

This branch currently implements only policy parsing and enforcement for image
intents. `allowed_kinds` defaults to `["image"]`; `max_intents_by_kind` defaults
to image 500, video 4, speech 8, and cannot exceed these limits.
`max_video_seconds` defaults to 5 and `max_speech_chars` to 2000. The image
limit and image opt-in are enforced, while the existing API schema continues to
reject video and speech fields. Setting a new kind in policy does not enable it.
`free_route_only` remains mandatory.

The remaining extension is not implemented: kind-bound request fingerprints,
video/speech validation and admission, source-image binding, queue projection,
streamed MP4/WAV verification, model migration, and end-to-end tests. A job-level
kind alone cannot represent a mixed-kind submit; the contract needs a decision
on homogeneous jobs or per-intent persisted kind before implementing that part.
The current artifact model already has `content_type` and `size_bytes`.

## Interface and approval gaps

The existing read-only audited video tool source inspected in ergo-bots exposes
`video_queue_enqueue(ctx, items_json="", manifest_path="")`,
`video_queue_status(ctx, project="", intent_id="", limit=50)`, and
`video_queue_register_title(ctx, slug, aliases_json, chapters_json, approval)`.
Registration's `approval` is evidence identifying who approved the title,
when and where; registration itself does not approve any shot. The audited
`_check_request` enforces its fixed frame recipe and disallows seed, so the
proposed broader aspect, seconds, and seed contract requires a compatible bot
revision. The inspected Storytime pipeline documentation says each video shot
also needs `video_queue_approve`; do not manufacture that approval or a Lee
actor. The bot owner supplied these pending, not-yet-live speech interfaces:

- `ryan_speech_queue_enqueue(items_json: str, job: str)`; items carry
  `intent_id`, `project`, `episode`, `revision`, `attempt`, `provider`, `model`,
  `text`, `language`, `seed`, and exactly one voice mode.
- `ryan_speech_queue_authorize_free(project, episode, intent_ids_json: str, job)`.
- `ryan_speech_queue_status(project, episode)` and
  `ryan_speech_queue_auto(project, episode, enabled: bool, reason: str)`.

Enqueue does not grant authorization. Status is expected to expose state,
fingerprint, original `sj_` reference, verified WAV path/hash/duration/format,
origin job and pause/recovery state; global concurrency is one and an unknown
POST is not resubmitted. Final field names and table schemas remain unconfirmed.
The bot owner states video enqueue takes `first_frame` and optional
`first_frame_sha256`, and that status will expose raw and derivative paths and
hashes. The raw audio flag requires probe evidence; derivatives strip audio.
The bridge must not infer that raw output has audio when evidence is absent.
These interfaces are not yet integrated or faked in this branch; no bot calls are
made here. The exact free-authorization and registration provenance still need
binding to the existing intake and its reviewed role policy.

## Additional partial work

The job now has an additive `kind` field defaulting to image. Artifact verification
recognizes MP4 and PCM16 24 kHz mono WAV, enforcing 100 MiB and 20 MiB limits
and checking the digest while reading chunks. The current return interface still
materializes the bounded artifact bytes in memory; it is not end-to-end streamed.
The pre-existing artifact fields already include content type and size.

Video and speech remain closed even when listed in policy: the public schema,
normalization, fingerprints, route and project/source-frame bindings, caps,
queue adapters and trusted intake authorization are still image-only. In
particular, video needs a per-shot authorization hook usable by the trusted
service receiver without a human Telegram actor; `video_queue_approve` as
currently documented does not establish such a hook. Speech needs the pending
queue tools and their trusted authorize-free integration and verified status
projection. No queue enqueue grants approval, and no new lane is authorized by
this partial work.
