# Telegram Multi-Room Routing, Actor Envelope & Policy Review Contract

- **Canonical Epic:** `boundcorp/ergo-bots#441`
- **Scope:** Authoritative `django-ergo` runtime contract for:
  1. `telegram` plugin `bot.yaml` schema (`rooms`, `users`, `policy`) — backward-compatible with legacy `target_thread` / `passive_group_chats` / `users: {id: username}`.
  2. Verified immutable actor & reply-target provenance envelopes in `ToolContext.turn`, `StructuredCall.metadata`, `ThreadMessage.metadata`, and `Worker`/`BotTasks` execution.
  3. Service-issuer vs verified-human distinction for future Studio / internal adapter handoffs (no new public endpoint or credentials provisioned in this slice).
  4. Generalized plain-text policy reviewer (`django_ergo.bots.policy_review`) reusing `bash_review` primitives.
  5. Deterministic read/write scope isolation guarantees.

---

## 1. `bot.yaml` Telegram Plugin Schema (Backward-Compatible)

Existing bots using `users: {12345: username}`, `target_thread`, `passive_group_chats`, and `respond_to: {users, messages}` continue to work unchanged.

New multi-room + policy-governed bots configure `rooms`, rich `users`, and `policy`:

```yaml
plugins:
  - name: telegram
    token_env: STORYTIME_TELEGRAM_TOKEN
    owner: leeward@boundcorp.net
    mode: polling
    replies: tool
    notify_delegations: false

    # Values may be a legacy Django username string OR a mapping.
    # Role binding is ALWAYS by numeric Telegram user ID (never display name or handle).
    # A user's role applies identically across all configured rooms (no room-based downgrade).
    users:
      107609281:
        username: leeward@boundcorp.net   # optional Django username/email
        role: super_admin                 # required when policy is configured
        label: Lee                        # optional human label (data only)
      # Additional numeric IDs enabled only after explicit owner confirmation:
      # 788285750: {role: owner, label: Ryan}
      # 1269252143: {role: owner, label: Carter}
      # 747077773: {role: writer, label: Gabe}

    # Permanent 1-session-per-room mapping. Never merges rooms or forks per topic.
    rooms:
      admin:
        chat_id: -1004484535044                          # canonical active chat ID
        legacy_chat_ids: [-5426989418]                   # optional pre-upgrade group aliases
        session_id: ebea16bc-78e6-4628-a0f0-b286049d07f0 # optional existing permanent session UUID
        title: Telegram                                  # title when creating a new session
        passive_capture: true                            # record untagged/unallowed group messages passively
        respond_to:
          roles: [super_admin, owner, writer]            # role allowlist for active turns in this room
          messages: tags                                 # all | private | mentions | tags
        # Optional per-room skill allowlist for non-super_admin turns (overrides policy default).
        non_super_admin_skills: [attachments, telegram, storytime_qa]

      qa:
        chat_id: -1005632426809
        legacy_chat_ids: [-5499813838]
        title: "Telegram: SlopDrama QA"
        passive_capture: true
        respond_to:
          roles: [super_admin, owner, writer]
          messages: tags
        non_super_admin_skills: [attachments, telegram, storytime_qa]

    # Protected versioned plain-text role policy evaluated by automatic approval reviewer.
    # Immutable at runtime; chat text and tool output can never edit or override it.
    policy:
      version: "2026-12-07.1"
      super_admin_roles: [super_admin]                   # default: [super_admin]
      non_super_admin_skills: [attachments, telegram]    # default safe baseline if room omits it
      non_super_admin_call_bots: []                      # default: [] (no cross-bot calls); the bot's own name: may message its other existing chats (not other rooms)
      review_exempt_tools: [ergo_telegram_message]       # default: plain-text reply in bound room only
      reviewer:
        model: auto/small                                # public claude/openai model or auto/<tier>
        timeout: 30                                      # 1..300 seconds
      roles:
        super_admin: |
          ...canonical plain-text role description...
        owner: |
          ...canonical plain-text role description...
        writer: |
          ...canonical plain-text role description...
```

### Schema Validation Rules (Fail Closed on Load)
- Every `room.chat_id` and `room.legacy_chat_ids[]` must be a numeric Telegram ID (never `bool`).
- No two rooms may share a `chat_id`, `legacy_chat_ids` entry, or `session_id`.
- If `room.session_id` is set, it must be a valid UUID; at runtime, if that explicit session does not exist in Postgres for this bot, `session_for()` logs an error and returns `None` rather than silently creating a split history.
- If `policy` is configured:
  - `policy.version` must be a non-empty string.
  - `policy.roles` must be a non-empty mapping of `role_name -> non-empty plain-text description`.
  - Every `role` referenced in `users` or `rooms.<k>.respond_to.roles` must exist in `policy.roles`.
  - `policy.sha256` is deterministically computed at load time over canonical JSON of `{version, super_admin_roles, roles}`.

---

## 2. Verified Immutable Envelopes (`ToolContext.turn` & Propagation)

**Never derive authority from `ctx.session.user` or `ctx.user` on shared Telegram room sessions.** Both rooms are owned by the thread owner (`leeward@boundcorp.net`), so `ctx.session.user` is always Lee regardless of who sent the Telegram message.

### 2.1 `ctx.turn["telegram_actor"]` (Verified Human Actor Envelope)
Populated **exclusively** by `TelegramPlugin` after deterministic numeric-ID sender verification (rejecting unknown senders, `is_bot=true`, `sender_chat`/anonymous admins, and ignoring forwarded/quoted text):

```json
{
  "schema_version": 1,
  "channel": "telegram",
  "verified": true,
  "issuer": {
    "kind": "channel_plugin",
    "name": "telegram",
    "bot_name": "storytime"
  },
  "bot_name": "storytime",
  "telegram_user_id": "747077773",
  "is_bot": false,
  "username": "HexenH",
  "django_username": "",
  "display_name": "Hex",
  "label": "Gabe",
  "role": "writer",
  "is_super_admin": false,
  "room_id": "qa",
  "chat_id": -1005632426809,
  "source_chat_id": -1005632426809,
  "message_id": 7,
  "is_topic_message": false,
  "message_thread_id": null,
  "update_id": 503945541,
  "policy_version": "2026-12-07.1",
  "policy_sha256": "<64-hex-sha256>"
}
```

### 2.2 `ctx.turn["telegram_reply_target"]` (Immutable Delivery Binding)
Bound at message intake and propagated untouched through tool calls, approval pauses/resumes, `ThreadMessage` delegations/replies, and `Worker` completions:

```json
{
  "schema_version": 1,
  "channel": "telegram",
  "bot_name": "storytime",
  "room_id": "qa",
  "chat_id": -1005632426809,
  "source_chat_id": -1005632426809,
  "title": "Telegram: SlopDrama QA",
  "message_id": 7,
  "is_topic_message": false,
  "message_thread_id": null,
  "reply_threading": true,
  "update_id": 503945541
}
```

**Topic & Alias Rules:**
- `chat_id` is always the room's **canonical active supergroup ID** (never a superseded legacy pre-upgrade group ID).
- `message_thread_id` is populated **only** when the incoming message had `is_topic_message === true` and `source_chat_id == chat_id`. For non-forum supergroups where Telegram populates `message_thread_id` on ordinary replies (`is_topic_message` is `false`/`null`), `message_thread_id` is `null` and `reply_threading` is `true` so outbound calls use `reply_parameters.message_id` instead of `message_thread_id`.
- `ergo_telegram_message`, `ergo_telegram_file`, `ergo_telegram_delete`, `deliver()`, and `after_turn()` bind strictly to `ctx.turn["telegram_reply_target"]` (or the session's bound `telegram_room`), never letting a later turn's mutable `chat_link` hijack delivery across rooms or topics.

### 2.3 Service Issuer vs Verified Human Actor Contract (Studio / Internal Adapter Alignment)
No public HTTP renderer endpoint or new credentials are added in this task. To keep downstream Studio/adapter contracts aligned without allowing a service submission to impersonate `session.user` (Lee):

- **Rule 1 — Never collapse issuer into `session.user`:** A service submission MUST NEVER rely on `session.user` or omit actor metadata to inherit `owner(ctx)` / `super_admin` privileges. `ToolContext.owner_turn` is `False` whenever `thread_message`, `message_provenance`, `telegram_actor`, or `service_actor` is present.
- **Rule 2 — Separate `issuer` from `human_actor` (original verified human):** Any future authenticated service handoff envelope (`ctx.turn["service_actor"]` or `ThreadMessage.metadata["service_actor"]`) MUST carry:
  ```json
  {
    "schema_version": 1,
    "verified": true,
    "issuer": {
      "kind": "service",
      "service_id": "storytime-studio",
      "authenticated_by": "<transport_auth_mechanism>"
    },
    "human_actor": {
      "kind": "telegram_user | django_user | studio_user",
      "actor_id": "<stable_numeric_or_uuid_id>",
      "role": "writer | owner | super_admin",
      "verified": true
    },
    "handoff": {
      "project_id": "<project_slug_or_id>",
      "script_version": "<version_id>",
      "script_sha256": "<sha256>",
      "batch_size": 1,
      "dedup_key": "<stable_idempotency_key>",
      "canonical_response_origin": {
        "channel": "telegram | studio",
        "room_id": "qa",
        "chat_id": -1005632426809,
        "message_thread_id": null,
        "request_id": "<origin_request_id>"
      }
    }
  }
  ```
- **Rule 3 — Fail closed on service submissions:** In this runtime slice, any turn carrying `service_actor` without a verified `super_admin` human actor (or any unverified envelope) is treated as `is_restricted_actor(ctx) == True`, and `owner_turn` is always `False`.
- **Implemented (stacked PR, [service-intake.md](service-intake.md)):** `service_actor` is accepted only when written by `admit_service_request` after an authenticated transport (sealed, purpose `service-intake`). It verifies as `VerifiedActor(kind="service", is_super_admin=False)` and is **always** restricted, a super_admin human included.

### 2.4 Existing Trusted Internal Durable Transports vs Proposed
| Transport | Status | What Exists in `django-ergo` Today |
|---|---|---|
| `ThreadMessage` (`django_ergo.bots.messaging`) | **Exists (live)** | Durable Postgres queue between `ConversationSession`s with `request_key` idempotency, row locks, `metadata` propagation (`telegram_actor`, `telegram_reply_target` now preserved immutably), and Celery dispatch (`THREAD_MESSAGE_RUNNER`). |
| `BotJob` (`django_ergo.conversation.models.BotJob`) | **Exists (live)** | Durable Postgres intake table (`target="plugin:telegram"`) with atomic `_claim` / `_complete` at-most-once execution and startup/periodic replay. |
| `Worker` (`django_ergo.bots.workers`) | **Exists (live)** | Durable Postgres polling workers dispatched via `WORKER_RUNNER` (Celery), now carrying `_telegram_actor` and `_telegram_reply_target` into `WorkerContext` and completion/update events. |
| `BotTable` (`django_ergo.bots.tables`) | **Exists (live)** | Durable per-bot Postgres models usable by tools for append-only drafts, QA comments, and durable queue state. |
| `BotPlugin.webhooks()` (`hooks/<bot>/<plugin>/<name>/`) | **Exists (mechanism only)** | Generic signed webhook hook per plugin; **NOT** provisioned or exposed for Studio in this task. |
| `ExternalServiceRequest` + `admit_service_request` (`django_ergo.bots.service_intake`) | **Library only (stacked PR)** | Append-only intake record, sealed `service_actor`, one restricted free-only turn per request, durable outbox. See [service-intake.md](service-intake.md). |
| Authenticated Studio-to-Ergonaut service handoff endpoint / bridge | **Proposed only** | The receiver (PR #456) integrates through the service-intake hook contract; endpoint, credentials and deployment need their own review. |

---

## 3. Runtime Helper APIs for Bot Tools (`ergo-bots` Consumers)

Bot tools in `ergo-bots` (e.g., `storytime/lib/owner_evidence.py`, `storytime/tools/qa_drafts.py`, `storytime/tools/telegram_delivery.py`) should consume these runtime primitives rather than inspecting `ctx.session.user` or duplicating policy checks:

### 3.1 `ToolContext` Properties (`django_ergo.bots.tools`)
- `ctx.telegram_actor -> dict | None`: Defensive copy of the verified `telegram_actor` envelope if present and verified, else `None`.
- `ctx.telegram_reply_target -> dict | None`: Defensive copy of `telegram_reply_target` if present, else `None`.
- `ctx.actor_role -> str | None`: Verified role string (`"super_admin"`, `"owner"`, `"writer"`, ...) from `telegram_actor` (re-validated against bot policy), or `"super_admin"` for direct signed-in superuser web turns (`ctx.owner_turn`), else `None`.
- `ctx.is_restricted_actor -> bool`: `True` for any non-`super_admin` actor, any unverified Telegram/service actor, or any unverified turn on a policy-governed Telegram room session.

### 3.2 Policy Review Helpers (`django_ergo.bots.policy_review`)
- `verified_actor(ctx) -> VerifiedActor | None`: Deterministic verified actor extraction (fails closed on unverified/forged/missing actor).
- `is_restricted_actor(ctx) -> bool`: Deterministic isolation check used before reads, skill loading, attachments, history, Hindsight, and orchestration.
- `policy_for_bot(bot) -> RolePolicy | None`: Returns the bot's immutable `RolePolicy` (including `version`, `sha256`, `roles`, `super_admin_roles`, optional `approval_chat_id` / `approval_room`).
- `arguments_hash(tool_name, arguments) -> str`: Public HMAC-SHA256 digest helper matching `StructuredCall.metadata["policy_reviews"][*]["arguments_hash"]` so bot tools (`ergo-bots`) can verify runtime audit parity without private-symbol coupling.
- `policy_auto_approve(ctx, tool_name, arguments, tool_id) -> AutoApproveDecision`: Async automatic approval hook usable directly as `@bot_tool(requires_approval=True, auto_approve=policy_auto_approve)`.
  - On restricted-actor turns when `telegram.policy` is configured, `SkillSet` automatically routes **every actual tool** (including `requires_approval=False` effects/reads and tools declaring bespoke `auto_approve=True` hooks, excluding only skill-loader meta-tools and `policy.review_exempt_tools` which defaults to `["ergo_telegram_message"]`) through `review_tool_call`. Tools cannot bypass canonical policy review by exposing `requires_approval=False` or `auto_approve=True`, and deterministic native gates (such as `ergo_attachments_import`) cannot be weakened by the reviewer. `super_admin` turns retain all existing capabilities unchanged.
  - **Narrow internal-bot `ergo_telegram_file` exemption (`verified_internal_bot_thread_message`):** `ergo_telegram_file` is NOT added to `DEFAULT_REVIEW_EXEMPT_TOOLS` globally (human non-`super_admin` Telegram turns remain policy-reviewed). Instead, `_decide_policy` grants a narrow, fail-closed `allow` (`reason="verified_internal_bot_thread_message"`, audited in `StructuredCall.metadata["policy_reviews"]`) ONLY when `tool_name == "ergo_telegram_file"` and DB verification proves ALL of:
    1. `ctx.session` is a persisted session (`id`, `user_id`), an active `IN_PROGRESS` `StructuredCall` (`current_call`) is bound to `ctx.session.id` and the exact `ctx.turn["thread_message"]` UUID (non-thread calls fail closed), and none of `ENVELOPE_KEYS` (`telegram_actor`, `telegram_reply_target`, `service_actor`, `untrusted_envelope`) are present anywhere on `ctx.turn`, `current_envelope`, or the active `StructuredCall.metadata`.
    2. `ctx.turn["thread_message"]` resolves to a persisted, active DB `ThreadMessage` row (`status` in `QUEUED`/`DELIVERED`/`WAITING` — never `ANSWERED` or `FAILED`, and never `reply_mode="record"`) with `recipient_session_id == ctx.session.id`, `sender_session_id is not None`, `sender_session_id != ctx.session.id`, and a verified loaded internal non-room, non-private bot `sender_session` (`bot_name` non-empty and resolved in registry/runtime, not `private: true`, not `closed_to(ctx.bot, sender)`, `user_id == ctx.session.user_id`, no `telegram_room`, no `service_request`, no `ENVELOPE_KEYS`).
    3. Neither the `ThreadMessage` DB row nor any ancestor in its full `in_reply_to` chain (walked with cycle and depth protection up to `MAX_THREAD_MESSAGE_ANCESTOR_DEPTH`) carries `ENVELOPE_KEYS`, `forwarded`, `reply_mode="record"`, or a non-internal/private/room/restricted sender, and provenance/author verify strictly as an internal bot delivery (`message`, `report`, or `reply` from `author={"kind": "bot", "ref": sender.bot_name}`).
    4. In `messaging.send()`, any `ThreadMessage` originating from a `telegram_room` session without an envelope fails closed with `untrusted_envelope` when `sender_bot` cannot be resolved/loaded, or when `sender_bot` is policy-governed outside a verified `owner_turn` (no `in_reply_to`) or an `in_reply_to` reply directed strictly back to the verified internal non-room, non-private bot `orig_sender` (with clean non-forwarded provenance and full ancestry).
    5. `is_restricted_actor(ctx)` remains `True` on bot-originated `ThreadMessage` turns without a `super_admin` envelope: skill isolation (`non_super_admin_skills`, no bash/shell), other policy-gated tools, and `link_for_context(ctx)` room binding (failing closed to `{}` whenever a `telegram_room` session's room is de-configured OR `self.rooms` is empty — never falling back to a stale `chat_link`) all stay strictly enforced.
  - Returns `AutoApproveDecision(decision="allow" | "deny" | "escalate", reason=...)`:
    - `allow`: Executes immediately without interrupting `super_admin`.
    - `deny`: Returns a clean tool error (`"<tool> denied by policy: <reason>"`) to the model without pausing or pinging `super_admin`.
    - `escalate`: Routes interactive Approve/Deny buttons only to a **verified super_admin-only** destination (`policy.approval_chat_id` -> `policy.approval_room` -> each `super_admin`'s DM). A DM qualifies when its user is a configured `super_admin`; a group qualifies only when Telegram reports its members are exactly the bot plus configured `super_admin`s (`getChatMemberCount` / `getChatMember`, re-checked every 10 minutes). The originating partner room is **never** a destination. The escalated call is always parked non-blocking, so the shared room is never locked, and the partner room gets one honest pending notice without the prompt, preview or buttons.
    - If no destination accepts the prompt (e.g. Lee has not opened a DM with the bot: Telegram 403), the escalation is kept on the call as `metadata["telegram_approval_delivery"] = {"status": "undelivered", "reason": "dm_not_opened" | "send_failed" | "no_super_admin_destination", "attempts", "next_attempt_at", ...}` and retried in the background with doubling backoff (capped at 6 hours), and immediately when a `super_admin` writes to the bot privately. The partner is told once that it is queued and nothing has run; they are not re-notified on retries. On delivery the status becomes `delivered` (or `stale` if the call was decided meanwhile). The call also stays visible as awaiting approval in Ergonaut.
  - Fails closed on any error, timeout, missing policy, invalid JSON/stop-reason, mid-review message change, or audit-write failure (never returns `allow`).
  - Appends an immutable audit entry (including `policy_version`, `policy_sha256`, `actor_id`, `actor_role`, `room_id`, `tool_name`, `arguments_hash`, `decision`, `reason`, `model`, `tool_use_id`, `message_ids`, `ms`) to `StructuredCall.metadata["policy_reviews"]`.

### 3.3 Media Delivery & Async Visibility Contract (`django_ergo.plugins.telegram`)
- **Telegram-exclusive partner media primitive (`TelegramPlugin.deliver_media`):**
  ```python
  receipt = await plugin.deliver_media(
      ctx,
      file_path=...,          # OR attachment_id=...
      caption=...,
      reply=True,
      reply_target=target,    # defaults to plugin.link_for_context(ctx)
      transcode_oversize_video=True,
  )
  ```
  - Strictly binds to `reply_target` (`chat_id`, `message_thread_id` only when `is_topic_message is True`, and `reply_parameters` when `reply=True`).
  - Always passes `supports_streaming=True` on `sendVideo` (serialized as `"true"` in multipart form-data).
  - Verifies a positive integer Telegram `message_id` receipt before returning `delivered: True` and recording the sent message in `telegram_sent` (bound to the active `call_id`).
  - **At most one upload per operation, never a blind resend.** Before uploading, the operation is claimed in its own durable row (`TelegramMediaDelivery`, unique `operation_key`, under a row lock; there is no per-conversation cap, so a claim cannot be lost to later uploads, and rows outlive their conversation; see Retention below for the one deletion rule). Its identity (`receipt["operation_key"]`) is the scope (the running turn's `StructuredCall`, else the running worker, else the conversation) plus chat, topic, reply-to message, send method, `source_sha256` and caption, so a retry, a resumed turn or a re-run worker step is the same operation and a new request (a new turn) is a new one. A caller with no turn, worker or saved conversation has nothing to scope the record by and is refused with `ValueError` before anything is sent. Outcomes:
    - Confirmed: recorded as `sent` with the message id. The same operation again returns the recorded receipt with `repeated: True` and uploads nothing (a first delivery has `repeated: False`).
    - Any other failure once the upload started (timeout, lost response, network error, 5xx, missing `message_id` receipt; treated as possibly delivered): recorded as `uncertain`, a durable notice to the origin room/topic that the file may already be there is scheduled and attempted (subject to the limits below: retries are bounded, a notice may still never arrive, and it may be posted twice), and `TelegramDeliveryUncertainError` (a `RuntimeError`; `.state`, `.operation_key`, `.told`) is raised from the original error. The same operation again raises it without uploading.
    - A claim whose process died between claim and result stays `sending`: a repeat raises `TelegramDeliveryUncertainError(state="sending")` (it may still be in flight, as for a concurrent duplicate); after 15 minutes it becomes `uncertain` and its notice is due. Nothing is ever re-uploaded automatically.
    - Upgrade from unmerged heads: before migration 0069, unmerged PR heads (7c86f10 and earlier) kept upload claims in `ConversationSession.metadata["telegram_media_deliveries"]`. Those heads were never merged or deployed, so no live session should hold such claims; as a cheap read-only safeguard, an operation with no row whose conversation still has a legacy entry for the same key (any state but `rejected`) is treated as `uncertain`: it raises `TelegramDeliveryUncertainError` and is never uploaded. Session history is not rewritten and no row is created. Because there is no row, such a legacy-only claim gets **no** durable "may already be here" notice: nothing is posted for it, now or by the sweep, and the error's `.told` is `False`. This is the one exception to the notice described below.
    - The "may already be here" notice has its own durable state on the row, recorded `due` in the same write that records `uncertain`. It is claimed (`due` → `sending`, a conditional update, so of several processes one wins) before it is posted. Outcomes of a post: posted → `sent`. Refused for now (HTTP 429 honoring `Retry-After`, 408, 5xx, `ok: false`, or no configured room/chat to post to) → `due` again with exponential backoff (60 s doubling, at most 6 h; `notice_retry_at`), and after 8 refused attempts `failed`. Refused for good (any other 4xx, e.g. the bot was removed from the chat) → `failed` at once. Both `failed` cases are logged at error level. No answer (timeout, connection lost) → `unconfirmed`: it may have arrived, so it is not posted again as is.
    - Crash recovery and the follow-up: a notice still `sending` 10 minutes after it was claimed (`NOTICE_STALE`; the process died during or before the post), or `unconfirmed` for 10 minutes, gets exactly **one** follow-up (`followup_due` → `followup_sending` → `followup_sent`), worded to be true whether or not the first arrived ("Status update: "x.mp4" may or may not have been delivered to this chat, and my earlier note about it may not have arrived either. Please check the chat before asking for it again; …"). The follow-up retries refusals the same bounded way; a follow-up that itself dies mid-post becomes `followup_unsure` and nothing more is ever sent. So a room may see the notice twice (the first and the follow-up) in crash or timeout cases: **never exactly once**, and at most two notice messages per operation. Delivery is **not guaranteed** either: notices are retried with bounded attempts and backoff, and one may still never arrive if every attempt is lost (the first post and its follow-up both unanswered), the retries run out, or Telegram refuses it permanently (`failed`, logged).
    - Who sweeps: the plugin's `sweep_notices` (upload notices via `sweep_media_deliveries`, plus refusal notices) runs with `replay` (startup, each poll, each received webhook) and from Ergonaut's beat every 60 s (`ergonaut.sweep_telegram_notices`, every bot with a Telegram plugin), so recovery does not wait for traffic in webhook mode. Each run handles bounded, ordered batches (50 notices posted, 50 stale claims settled, 50 stale notice claims recovered, stalest first across first posts and follow-ups so neither starves the other, 500 deletions per step); every change is a conditional update or row-locked claim, so several web, bots, worker and beat processes may sweep at once.
    - Retention: `sent` and `rejected` rows untouched for 365 days (`KEEP_MEDIA_RECORDS`) are deleted by the sweep. The DELETE itself re-checks that age and state, so a `rejected` row claimed again (now `sending`) between the sweep's select and its delete is kept. After that, replaying the very same operation (same call, worker or conversation scope, chat, topic, reply-to, method, source hash and caption) would be treated as new and could upload again; nothing in the runtime replays operations that old. `sending` and `uncertain` rows are never deleted.
    - Telegram refusing outright (HTTP 4xx or `ok: false`, `TelegramRejectedError`): nothing arrived, recorded as `rejected`, and the same operation may be tried again.
    - Provenance (migrations 0072 and 0073): each new row records the group-room request it was made for (`room_request`, the request's upload scope `room:<bot>:<request key>`, NULL when there is none) and the source file's hash (`content_sha256`). A group-room upload looks for a row of the same request and bytes in the same chat and topic from these columns before claiming (a confirmed row's topic is its receipt's, an unconfirmed row's the topic of the target it was claimed for, so an upload in one forum topic never stands for another), so its receipt (or its uncertainty) stands whatever key the row was claimed under and however many messages the conversation has sent since. A recorded upload is only ever reused for the same bytes: a row whose hash is known (its column, else its receipt's `source_sha256`) and differs is another asset, so a revised file at the same saved path or under the same attachment id uploads again. Rows recorded before 0072 keep NULL in both columns and keep the earlier lookups (the attachment-keyed request key and the per-operation key, and for a confirmed receipt the call `sent_note` recorded in the conversation's sent-message history), with the receipt's hash checked when it has one; a saved file matched by its local path alone, or named by an attachment id whose recorded hash is not the bytes sent (revised since it was saved), needs a row known to be of the same bytes. 0072 adds the two nullable columns (no default, no rewrite); 0073 builds their index with `CREATE INDEX CONCURRENTLY` in a non-atomic migration after 0072 commits, so the table stays readable and writable during the build (an INVALID index left by an interrupted build is dropped and rebuilt on the next migrate; other backends build it normally). Rollback: `migrate django_ergo 0071_external_service_request` drops the index (concurrently), then the two columns.
    - `ergo_telegram_file` goes through `deliver_media`, so the tool gets the same guarantee; its error tells the model not to retry and whether the chat was told.
  - **Never falls back to private `/s/...` web links or local paths as `"delivered"`:** refuses `/s/...` or remote URL strings fail-closed.
  - **Login-free `>50 MB` fallback (no new credential service or public endpoint):** For oversized `video/*` files, validates local container magic/demuxer with `ffprobe -protocol_whitelist file` (rejecting disguised `#EXTM3U` HLS/concat playlists and disabling MOV external `drefs`), runs a bounded `ffmpeg` preview transcode (`+faststart`, H.264/AAC MP4 fitting within `MAX_UPLOAD_BYTES` with duration truncation verification), and uploads the preview (`preview_transcoded: True`, reporting distinct `source_sha256` and `delivered_sha256`); if transcode is unavailable/fails or the file is non-video, raises `ValueError` honestly. `source_sha256` is always hashed from the source bytes as they are streamed (local or object storage), in the same pass that stages a non-local file; the staging name is reduced to a safe basename inside the temporary directory; all file I/O, hashing and transcoding run in a thread, off the event loop; a preview more than 5% (at most 2 s) shorter than the source is refused, short clips included.
- **Origin-bound async completion & failure visibility (`after_turn` / `deliver`):**
  - Even under `replies: tool` and `notify_delegations: false`, turns carrying an immutable `telegram_reply_target` always surface `result.error` and `result.approvals`, and deliver origin-bound async/worker completions, worker progress/questions (`update=True`), and delegated replies (`is_reply=True`) whenever the turn did not already call a Telegram delivery tool in the same `StructuredCall` (preventing both silent drops and duplicate sends). In a group room under `replies: tool`, completion, progress and delegated-reply **text** is not posted: only tool sends reach the room.

### 3.4 Trust Boundary: Where an Actor Envelope Can Come From

There is exactly **one** place a `telegram_actor` is created: `TelegramPlugin.handle_messages`, which builds it with `actor_envelope_for(message)` from a Telegram update the plugin received itself (polling, or the webhook with its secret) and passes it to `Bot.ask(turn_metadata=...)`. The runtime persists it on that turn's `StructuredCall.metadata`. Every other envelope is a copy of that persisted record, carried by the runtime:

| Carrier | How the envelope travels | What a caller can do |
|---|---|---|
| `ThreadMessage` (`messaging.send` / `send_event`) | From the sender's running turn (`active_turn_envelope`), the message it answers (`cause`), or a worker row (`_trusted_envelope=TrustedEnvelope.for_worker(worker)`). | Envelope keys in caller `metadata` are dropped. `_trusted_envelope` must be a `TrustedEnvelope`, which only names a worker row: there is no constructor from a dict and no `seal()`. The runtime re-reads that worker from the database, re-verifies its seal, and refuses it unless the worker belongs to the recipient session. |
| `Worker` (`workers.start`) | The running turn's envelope is sealed into `Worker.args` with a MAC bound to `(bot, session, worker id, function)`. | Envelope keys in `args` are dropped (and `ergo_worker_start` rejects `_`-prefixed keys). `WorkerContext` takes no envelope argument. |
| `BotTasks.start` / `background.execute` | The running turn's envelope is sealed into the task kwargs with a MAC bound to `(bot, task name)`. | Envelope kwargs are dropped at `start`. `execute` refuses to run a task whose envelope is unsigned, tampered, or sealed for another bot or task (`PermissionError`). |
| `Bot.resume` | Re-reads the envelope from the paused `StructuredCall`, keeps `thread_message` for delegated turns, and adds `resumed: True`. | Nothing: it reads only the persisted call. |
| `ExternalServiceRequest` (`service_intake.run_service_request`) | `TrustedEnvelope.for_service_request(row)` re-reads the row and verifies its `service-intake` seal (bound to bot, request, session, body hash). | Nothing: admission needs a single-use capability from a registered transport. |

Seals (`policy_review._seal_envelope`, runtime-internal) use Django's `salted_hmac` with the existing `SECRET_KEY`, domain-separated by seal version and purpose (`django_ergo.bots.policy_review.ergo-envelope-v2.worker` / `.task`). No new key or credential exists. `verify_envelope_signature(envelope, seal, purpose=..., binding=...)` is public for checks; there is no public signing function.

**Fail closed, never open.** A worker or task whose seal no longer verifies (tampered row, a seal replayed from another worker, or a rotated `SECRET_KEY`) gets the `untrusted_envelope` marker instead of an actor, never `{}`: `verified_actor` is `None`, `is_restricted_actor` is `True`, `owner_turn` is `False`, the worker step refuses to run (the worker fails with an integrity error), and the marker propagates on its completion event.

**Stale actors never run work.** Before **every** worker step (`workers.run`, including each `Again` poll and a recovered step) and before every background task (`background.execute`), the runtime re-validates the carried `telegram_actor` exactly as `verified_actor` does (user, role still in the current policy, room/chat, issuing bot); a `service_actor` or the integrity marker also refuses. If it no longer verifies (user removed or demoted, role dropped from the policy, room changed; a policy version bump alone is not a revocation), the function is not called: the worker fails with `ProvenanceRefusedError` (error text starts `Stopped before running: the Telegram access this was started under has changed since ...`), the task raises `PermissionError`, and the runtime posts that reason directly to the envelope's origin room/topic (`policy_review.announce_refusal` → `TelegramPlugin.announce`, no model turn; only to a room and chat that are still configured, a configured passive group, or a configured user's DM; with a role policy a group chat with no room on the target must be one of those), so a Telegram-only partner sees it. The refusal notice is durable: it is recorded first as a `TelegramNotice` row (one per refused thread message, call, worker or task origin, so announcing it twice posts it once) and has the same states, bounded retries, sweep and single honest follow-up as the upload notice in 3.3. The worker's usual failure event still reaches its conversation. The same check runs before a delegated turn starts (`messaging._run_turn`, before `Bot.ask` for a queued `ThreadMessage`) and before a paused turn resumes (`Bot.resume`, before anything is prepared or routed). A refused delegated message fails durably (`ThreadMessage.status = failed`, the refusal as its error) without a reply to its sender, since that reply would start the sender's own model turn. A refused resume fails the paused call (`status = failed`, `error_category = "policy_refused"`, only while it still awaits approval, so a second approval click finds nothing) and its delegated message, and the session's queue moves on. Either way no model is called and the refusal is posted once to the origin room/topic, through the issuing bot's Telegram plugin; `TelegramPlugin.deliver` does not post a `policy_refused` call again. Work with no envelope (Lee in Ergonaut, schedules, other bots, bots without Telegram policy) is unaffected; Lee's Telegram work under the current policy runs unchanged.

**Every use re-checks the live config.** `verified_actor(ctx)` / `is_restricted_actor(ctx)` re-validate a `telegram_actor` against the **issuing** bot's current telegram plugin (looked up by the envelope's `bot_name` in the registry): the numeric user must still be configured with exactly that role, the role must still be in the current policy, and a room-bound envelope must name a configured room and one of its chat IDs. A removed or demoted user, a role dropped from the policy, a de-authorized room or chat, or an unknown issuing bot fails closed. The `policy_version`/`policy_sha256` the envelope was stamped with are **not** compared, on the issuing bot or another one: a policy rollover is not a revocation, every tool call is reviewed against the CURRENT policy text, and the returned `VerifiedActor` carries the current version and hash (the envelope is never rewritten). A cross-bot delegation is checked against the bot that issued it (a partner stays restricted on the recipient bot; Lee stays `super_admin`).

**The bots process follows bot.yaml.** The web app and Celery reload a bot when its files change (Ergonaut's `ReloadingRegistry`); the long-running `bots` process keeps its plugins. `TelegramPlugin.refresh_protected_config()` re-reads `users`, `policy`, `rooms`, `respond_to` and `history_redirect` from the bot's `bot.yaml` when the file changed (a stat at most every 2 s, from `poll_once`, update processing, approval callbacks and every actor verification), so that process verifies actors, picks partner skills and reviews tool calls under the same policy as the rest of Ergonaut without a restart. The reload is atomic: the protected settings live in one read-only snapshot (`protected_snapshot()`, read once by code that needs several settings to agree); a reload builds the new settings completely from a fresh plugin and publishes them in one reference store, under a lock so two reloads never interleave, keeping each unchanged room's active chat and learned supergroup aliases. A bot.yaml that does not load keeps the last good settings (fail closed); it is logged once per file version without a traceback and with likely secrets redacted (`policy_review.redact`), and retried at the next check. The token, mode and other settings still need a restart. Incident 2026-12-09: the `bots` process kept serving Storytime policy `2026-12-09.1` after the checkout moved to `.3`.

**Cross-bot delegations re-validate instead of pinning.** On a bot other than the issuer (a `ThreadMessage` forwarded with `ergo_thread_send`, and that recipient's own turn, workers and tasks), the issuer's policy text is never evaluated, so `policy_version`/`policy_sha256` are not compared. The actor is re-validated against the issuer's **current** config instead: the numeric user is still configured at exactly that role, the role is still in the current policy, the room and chat are still configured, the issuer may still message the recipient (`permissions.call_bots`, parent or sub-bot: `BotRegistry.may_call`), and a non-`super_admin` role may still message it under the issuer's existing `policy.non_super_admin_call_bots` (the rule `allowed_call_bots_for_actor` applies at send; narrowing it refuses queued work, as the pin did). These read the newest registry (`BotRegistry.latest()`), so a reload during a long turn is seen by its later checks. An actor without a room is trusted only for what Telegram intake produces, same-bot or cross-bot: a private chat must be the actor's own, a configured room's chat must carry its room, and on a bot with rooms but no `target_thread` (Storytime) a group chat outside a room fails closed, so stripping `room_id` never skips the room/chat check. A policy rollover between stamp and delivery is not a refusal, cross-bot or same-bot. This matters because the Ergonaut `bots` process stamps envelopes with the policy it loaded at startup, while Celery delivers with a registry that reloads the bot checkout (incident 2026-12-09: stamped `2026-12-09.1`, delivered under `2026-12-09.3`). Any real decrease still refuses with `STALE_ACTOR_REFUSAL`, and the precise reason is logged (`Refusing work of Telegram actor ...: role changed (super_admin -> owner)`). The envelope is never rewritten; `VerifiedActor.delegated` is `True` and its `policy_version`/`policy_sha256` are the issuer's current ones. Same-bot work is re-validated the same way (without the delegation checks) since the 2026-12-09 acceptance fix; `delegated` is `False` there. A refused message stays `failed` and is never replayed.

**A one-way delegation's answer goes back to its room.** When a recipient answers a one-way forward (`report: true`, not a reply) that the issuing bot itself sent (the message's sender session belongs to the bot named in the verified `telegram_actor`, and the answering session is its recipient), `messaging.route_delegated_reply` (called from `finish_turn`) posts the final reply once to the actor's origin. The `telegram_reply_target` must name exactly the verified actor's chat, room and topic (and the issuer); any other room, DM or topic posts nothing. It posts through the **issuing** bot's Telegram plugin: a `TelegramNotice` with kind `delegated_reply` keyed by the thread message and its `NoticeDeliveryReceipt` are written in one transaction before the post (as for refusal notices), so a retry, or a call after the sweep pruned the row, posts nothing new. The text is headed `<recipient> (asked via @<issuer>):`, passed through `policy_review.redact`, and cut to one bounded Telegram message (3500 characters, with a marker); an empty answer posts `(no reply)`. Only the final reply is posted (or, for a turn that ended without one, its honest `(no reply: ...)` text): nothing is added to the issuer's transcript. It is not posted if the actor no longer verifies, the turn is waiting for approval, the envelope is a service/untrusted one, the message is a sub-delegation the recipient made onward (it inherits the envelope, but its sender is not the issuer), or it is a silent `notification`/`record` message, an event or a worker result. Two-way requests keep their reply to the sender, which posts it itself.

**What this boundary is, and is not.** It protects against model-controlled tool arguments, caller-supplied dicts, kwargs and metadata, database or broker rows that were altered or replayed, key rotation, and config drift. It is not a sandbox for bot Python code: a tool file runs in the same process as the runtime and is trusted, reviewed code. A `service_actor` is accepted only from `admit_service_request` (sealed; see [service-intake.md](service-intake.md)); an unsigned, tampered, mixed (service + Telegram) or no-longer-configured one fails closed, and a verified one is still always restricted.

**For `ergo-bots`:** decide on `verified_actor(ctx)` and `is_restricted_actor(ctx)` (or `ctx.actor_role` / `ctx.is_restricted_actor`) only. Do not build, seal or verify envelopes in bot code, and do not look for a `TrustedEnvelope` in `ctx.turn`: the runtime never puts one there. `TrustedEnvelope.seal`, `sign_envelope` and `TrustedEnvelope(envelope=..., signature=...)` no longer exist.

**Delivery is at most once per call and phase.** `send_result` (used by `after_turn`, `deliver` and the callback) durably claims `metadata["telegram_deliveries"][key]` (`reply`, or `approval:<stamp>`) before sending. A second path for the same call (e.g. `after_turn` inside `Bot.resume` and then `handle_callback`'s `deliver`, or a replayed click) sends nothing. A send that raised is recorded as `uncertain` and is not resent, so a timeout never turns into a duplicate. Media uploads (`deliver_media`, `ergo_telegram_file`) have their own per-operation ledger with the same rule (section 3.3).

**Parked escalations in a shared room.** Policy authorization for a turn counts only the actor's own messages (and, for a delegated turn, its delegated request). Another verified participant's message in the room (their own turn while this call was parked) is skipped, never counted, so it neither authorizes nor breaks a resumed call; any other unverified human message still fails closed. Lee's Approve on a parked call waits (with a note) while a different call in that chat is still blocking on approval, so tool use/result pairing is never broken.

### 3.5 Trusted-Provenance API for Bot Tools (the only supported calls)

Bot tools (including `ergo-bots` `owner_evidence`) decide who is acting with these calls only. All of them are pure reads of `ctx` plus the live bot config. None of them takes an envelope argument, and none of them can be satisfied by a dict the tool builds.

| Call | Signature | Returns | Fail-closed behavior |
|---|---|---|---|
| `verified_actor` | `django_ergo.bots.policy_review.verified_actor(ctx: ToolContext \| None) -> VerifiedActor \| None` | `VerifiedActor(kind, actor_id, role, is_super_admin, room_id, chat_id, message_id, is_topic_message, message_thread_id, label, bot_name, policy_version, policy_sha256)`. `kind` is `"telegram_user"` (from the turn's `telegram_actor`, re-validated as in 3.4), `"django_user"` (a signed-in, active superuser writing in Ergonaut: `ctx.owner_turn`), or `"service"` (a sealed `service_actor` re-validated against the live `service_intake` and telegram config; `is_super_admin` always `False`; extra fields `basis`, `issuer_id`, `transport`, `project_id`, `script_revision`, `script_sha256`, `service_request_id`). | `None` for: no actor; a `service_actor` that is unsigned, tampered, mixed with a Telegram actor or reply target, or no longer matches the live config; `untrusted_envelope` present; a `telegram_reply_target` without a verified actor; an actor whose user, role (or the role's presence in the current policy), room/chat or issuing bot no longer matches the live config, or whose issuer may no longer message this bot (cross-bot). `policy_review.telegram_actor_check(raw, bot)` returns the same actor with the reason it failed. |
| `is_restricted_actor` | `django_ergo.bots.policy_review.is_restricted_actor(ctx: ToolContext \| None) -> bool` | `False` only for a verified `super_admin`, or for a turn that carries no envelope at all outside a policy-governed Telegram room session (e.g. Lee in Ergonaut, schedules, bots without Telegram policy; unchanged behavior). | `True` for every non-`super_admin` actor and for every case where `verified_actor` returns `None` on an enveloped turn or a policy-governed room session. |
| `ToolContext.actor_role` | property `-> str \| None` | `verified_actor(ctx).role` | `None` when `verified_actor` is `None`. |
| `ToolContext.is_restricted_actor` | property `-> bool` | `is_restricted_actor(ctx)` | as above |
| `ToolContext.telegram_actor` | property `-> dict \| None` | a copy of the turn's `telegram_actor` dict, only when `verified_actor` verifies it | `None` otherwise |
| `ToolContext.telegram_reply_target` | property `-> dict \| None` | a copy of the immutable delivery target (where to answer, not who may act) | `None` when absent, and absent under `untrusted_envelope` |
| `ToolContext.owner_turn` | property `-> bool` | `True` only for a message the session owner wrote in Ergonaut (`authenticated_by == "ergonaut_session"`) with no envelope, delegation or provenance keys | `False` otherwise |
| `ToolContext.approval_decision` | property `-> dict \| None` | the authenticated human decision recorded for this exact tool call (`authenticated_approval_decisions`), Telegram callback or Ergonaut | `None` for automatic approval or no recorded decision |

**Live role check outside a turn (scheduled ticks, drains).** When there is no `ctx` with an actor (e.g. a schedule re-checking that a queued request's numeric Telegram user is still allowed), use the bot's live Telegram plugin, fetched fresh on each tick (`bot.plugin("telegram")`, since a config reload replaces the plugin):

| Call | Signature | Returns | Fail-closed behavior |
|---|---|---|---|
| `TelegramPlugin.user_entry_for` | `(sender_id: int \| str) -> TelegramUserConfig \| None` | the configured user right now: `TelegramUserConfig(telegram_id: str, username: str, role: str, label: str)` (frozen) | `None` for a user not in the live config (removed), a non-numeric, zero/negative, `bool` or `None` id, and Telegram's anonymous/service ids |
| `TelegramPlugin.is_super_admin_role` | `(role: str) -> bool` | whether `role` is in the live policy's `super_admin_roles` (`"super_admin"` without a policy) | `False` otherwise |
| `TelegramPlugin.policy` | attribute `RolePolicy \| None` | the live policy (`version`, `sha256`, `roles`) | `None` when no policy is configured |

"Is user N still role R for this bot now" is `(entry := plugin.user_entry_for(N)) is not None and entry.role == R`; treat a missing plugin or `None` as no. This is a stable runtime API. It checks membership and role only: it does not make the work an actor's turn, it does not compare policy versions (store `policy.version` with the queued request and compare it too if a policy bump should cancel it, as workers and tasks do), and it grants no capability by itself.

**Media delivery outcomes (`TelegramPlugin.deliver_media`, see 3.3).** The runtime owns the "may already be here" notice for media uploads. Callers must not post their own uncertainty or "may have been delivered" notice, and must not retry the upload.

| Outcome | What it means | What the runtime has done | What the caller does |
|---|---|---|---|
| returns a receipt, `repeated: False` | Delivered now; `sent_message_id` is Telegram's verified message id. | Recorded the operation as `sent`. | Treat it as delivered. |
| returns a receipt, `repeated: True` | The same operation was already delivered; nothing was uploaded this time. | Nothing new. | Treat it as already delivered; do not announce it again. |
| raises `TelegramDeliveryUncertainError` (`RuntimeError`; `.state` is `uncertain` or `sending`, `.operation_key`, `.told`) | Possibly delivered: the request went out and no confirmation came back (timeout, lost answer, interrupted process, or a pre-0069 session ledger entry), or an identical upload is still in flight (`sending`). | Recorded it durably and will never upload it again. It owns the origin room/topic's "may already be here" notice: durable, retried with bounded backoff (on the next attempt of the operation, on replay and by Ergonaut's beat sweep), given up on visibly after a permanent refusal, and followed by at most one honest status update if its own post died or went unanswered. Never exactly once, and not guaranteed: it may still be lost if every attempt is lost, retries run out, or Telegram refuses it permanently. A pre-0069 session ledger entry (legacy-only claim, no row) gets no notice at all. `.told` is `True` only if this very attempt posted the first notice; `False` says nothing about earlier or later posts. | Record the delivery as uncertain and post nothing. Do not retry the upload in this turn or worker. |
| raises `TelegramRejectedError` (`RuntimeError`) | A definite failure: Telegram answered and refused the request (HTTP 4xx or `ok: false`), so nothing arrived. | Recorded it as `rejected`; no notice. The row is kept 365 days. | Treat it as failed. The same operation may be tried again, for example after fixing the file. |
| raises `ValueError` | Refused before sending (bad target, private link, oversize non-video, or no turn, worker or saved conversation to record the operation). | Nothing was sent. | Treat it as failed. |

Use `is_restricted_actor` to gate, `verified_actor` / `actor_role` to name the actor, and `approval_decision` as evidence of a human approval. Treat `None` and `True` as "deny or escalate", never as "fall back to the session owner". Removed and unsupported: `TrustedEnvelope.seal`, `sign_envelope`, `TrustedEnvelope(envelope=..., signature=...)`, and any `trusted_envelope` key in `ctx.turn`. `verify_envelope_signature(envelope, seal, *, purpose, binding)` remains public for runtime checks only; bot tools have no seal to verify.

## 4. Deterministic Scope Isolation Matrix (Enforced Before Reads & Writes)

When `is_restricted_actor(ctx)` is `True`:
1. **Skills (`Bot.skillset`) & Execution Guards**: Only `room.non_super_admin_skills` (or `policy.non_super_admin_skills`, default `["attachments", "telegram"]`) plus scoped `history` are visible/loadable/callable. Persisted loaded skills from `super_admin` turns on the same shared session (`local_shell`, `bash`, `bot_management`, `orca`, `agents`, `introspection`, `hindsight_memory`, `orchestration`, `workers`, `kubectl`, `browser`, etc.) are filtered out and cannot be loaded or invoked; restricted turns do not overwrite `super_admin` skill state. As defense-in-depth, `local_shell`, `bash`, `bot_management`, `agents`, `introspection`, `tables`, `workers`, `private_exports`, and `orchestrator` also enforce execution-time `is_restricted_actor(ctx)` / `allowed_skills_for_actor(ctx)` checks, and `Bot._function_context_sources` / `Bot.context_builder` / `kb` / `private_exports` skip non-permitted `@bot_context`, `recorded_reports`, `page_actions`, and `always_context_sources` for restricted actors.
2. **Chat History (`Bot.history_sources`, `Bot.linked_source`)**: Scoped strictly to `[SessionSource(ctx.session)]`; cross-room and cross-bot `session_id` links return `None`.
3. **Attachments (`AttachmentsPlugin.session_for`, `file_for`, `auto_approve_import`, `ergo_telegram_file`)**: Cross-session reads/transfers are refused (`ergo_attachments_list`/`read`/`look`/`frames` always block `session_id != ctx.session.id` when `is_restricted_actor(ctx)` is `True`); `ergo_attachments_import` never auto-approves. Shared canonical Storytime asset handles must be delivered through explicit authorized bot wrappers. The sole narrow cross-session carve-out in `ergo_telegram_file` applies ONLY when `verified_internal_bot_thread_message(ctx)` succeeds and `attachment_id` + `session_id` are valid UUIDs matching an explicit `(id, session)` pair in that verified DB `ThreadMessage.metadata["attachments"]` list—while still enforcing `attachments.other_sessions`, `closed_to`, `attachments._delegate_session_allowed`, non-room `source`, non-`private_source` cross-bot checks, strict UUID-only `ConversationAttachment` lookup (no filename lookups), `check_snapshot_access(row, ctx.session, transfer=True)`, and `link_for_context(ctx)` room binding.
4. **Hindsight Memory (`HindsightMemoryPlugin`)**: `always_context_sources` prefetch, `after_turn` retain, and `memory_*` tools are skipped/refused.
5. **Orchestration (`bots/orchestrator.py`, `bots/overview.py`)**: Cross-bot calls refused unless explicitly listed in `policy.non_super_admin_call_bots` (default `[]`); messages to the bot's OTHER chats and threads (same owner) are refused too unless that list names the bot itself, and then only to existing chats and threads (never `new`) and never to another Telegram room's session (only the actor's own origin room), still policy-reviewed and carrying the actor's envelope (a writer's free-edit handoff from a room to Production). The answer to a one-way handoff (`ergo_thread_forward`, an upward report to main) from the actor's room to a non-room chat is posted to that origin room only, durably and once (`messaging.route_delegated_reply`), in a private chat; in a group room it stays in its thread (`kept_in_thread`, see "One reply per group-room request"); `ergo_thread_list` / `OverviewSource` restricted to `ctx.session`; `ergo_portfolio_status` and `ergo_self_health_metrics` refused.
6. **Telegram Callbacks (`TelegramPlugin.handle_callback`)**: When `rooms` or `policy` is configured, only verified `super_admin` users may approve/deny pending approval prompts, and callbacks are strictly bound to the originating room session and prompt `chat_id`. Non-`super_admin` clicks cannot approve/deny or retire buttons.
7. **Telegram Deletes (`ergo_telegram_delete`)**: Bound strictly to `telegram_reply_target["chat_id"]`; restricted actors may only delete message IDs recorded in `telegram_sent` for that room.

## Background failures stay internal in group rooms

Incident 2026-12-09. A refusal notice (`refusal:` key: a refused delegated message, resume, worker or task) and the persistent "still waiting on super_admin approval" follow-up (`escalation-undelivered:` key) are never posted to a group room or topic (negative chat id), whichever room it is. `TelegramPlugin.post_runtime_notice` settles such a `TelegramNotice` as `suppressed` (terminal: never claimed, retried, followed up or flushed by a later sweep, including rows recorded before this rule) and logs it at WARNING; the undelivered escalation still logs its ERROR for ops, and refusals still write their note to the sending chat. Private chats keep these notices. Requested deliveries (`delegated_reply:`, uploads, service results) are unchanged. A stale approval can be retired without resuming the bot: `manage.py ergo_retire_approval <call-id> ... --reason "..." [--by NAME] [--dry-run]` stops the call (`error_category = "approval_retired"`, audit in `metadata["approval_retired"]`), stops its escalation retries, closes any open tool use with a "not run" result and fails a waiting delegated message without a sender reply; no tool, model or Telegram call is made.

The same rule covers the other background failures a group room used to see. They are logged at WARNING and noted at most once per incident in the owner's main chat (`TelegramPlugin.keep_internal`): a non-waking Ergo note with no turn and no Telegram post, so it cannot loop. Each note carries a durable incident key (`turn-error:<call>`, `approval-undelivered:<call>`, `update:<update_id>`, `upload:<operation>`, `handoff-failed:<message>`, `worker-failed:<worker>`, or the notice key), checked under the session row lock as it is written (`conversation.messages.add_note_once`). Replays, retries and both approval paths therefore write one note. The note is a passive record (`delivery_mode: record`), so `model_rows` never places it between a running turn's tool use and its result. None of these failures is ever posted to the room:
- A turn's error. A failed reply, or a worker, scheduled, recurring-wake or delegated outcome routed back by `after_turn`: `send_result` sends only the reply text, if there is any, and `deliver` sends nothing for an error-only result. Both settle the call's reply ledger as `internal`.
- A failed worker or handoff, judged by the originating outcome rather than by the reporting turn (`messaging.origin_failure`). That covers a worker whose own status is `failed` or `cancelled`, a one-way handoff whose turn ended without a reply (`metadata.handoff_failed`, or the `(no reply: ...)` text on older rows), and a reply to such a handoff. Its `delegated_reply:` notice is settled `suppressed`, including rows queued before this rule. Private chats still get the honest `(no reply: ...)` text.
- An uncertain upload's "may already be here" notice (`TelegramMediaDelivery.notice`). It is settled `suppressed` under its operation key before any post, including legacy `due`/`unconfirmed` rows. The upload itself stays at most once.
- Approvals. Approver routing is kept separate from room eligibility. In a group room, only an explicitly requested action that the requester can decide gets a prompt there, and only one per call (`room_prompt` in the delivery ledger), never one per approval batch. Every other approval goes to the approver only: anything only super_admin can act on, any background work (schedules, wakes, worker events), and a later batch on the same call. When only super_admin can act, the room gets no status. If the approver cannot be reached, the owner is noted once per call.
- A turn interrupted by a restart (`recover`).
- An update that failed to be handled (`_failed`).

An `escalation-undelivered:` notice is re-checked at dispatch. If its call no longer waits on an undelivered approval (stopped, retired or decided), the notice is settled `suppressed` and nothing is announced, in any chat. `ergo_retire_approval` also settles a queued notice and clears the retry marker (`persistent_notice: settled`, no `next_attempt_at`), including for a call that is already stopped.

Private chats keep the previous behavior. Replies to a request, completed assets and a question that needs the requester's decision are still sent once each.

## One reply per group-room request

Incident 2026-12-10 (Storytime QA room, call 2cdc0e6a). One tagged request got four bot messages: the turn's own `ergo_telegram_message`, the answers of the two threads it forwarded to (`delegated_reply:` notices), and the new thread's answer to a reply it got from the other thread (`after_turn`). In a group room or topic (negative chat id), an authenticated request now gets exactly one text reply (`bots/room_replies.py`):

- The request is the verified actor's Telegram message: issuing bot, the chat the message is in and its message id from `telegram_actor` (a message that came in through a legacy room alias keeps its source chat and `source_message_id`).
- The origin turn (the call the Telegram message started: no `thread_message`, no service actor) owns the request's one text reply: its first `ergo_telegram_message` to the room, or else (`replies: auto` only; under `replies: tool` a group room never gets final text) its final reply. A delivered file does not use up the slot. The reply is a slot: a post claims it, sends, then settles it. The slot is a series of append-only `NoticeDeliveryReceipt` rows (kind `room_reply`, key `room_reply:<chat_id>:<message_id>`): `attempt:N` claims it (the unique constraint settles concurrent claims), `sent:N` records the post, `released:N` gives it back only after a result that proves nothing was posted: Telegram's own refusal (`ok: false` with a 4xx `error_code`, on HTTP 200 or on that 4xx), a 429 (an HTTP 429, or `error_code: 429` in an HTTP 200 body, with its `retry_after`), or a request that never left (connection refused, DNS failure, no token). The turn's next text or its final reply may then post. Any other failure leaves `attempt:N` standing: an HTTP 408 or 5xx (a gateway may have lost Telegram's answer to a post that arrived), a timeout or a reset after the request was sent, a 4xx without Telegram's body, an HTTP 200 body that is not Telegram's answer (no `ok`, not JSON: `TelegramUnrecognizedResponseError`), or `ok: false` without a 4xx `error_code`. The outcome is uncertain, it is never resent, nothing else posts, and the tool reports the failure, not success. A final reply Telegram refused for good is recorded `reply: rejected` in the call's delivery ledger and may be delivered again. A final reply refused for now (a 429) or never sent is kept (`reply: queued`): its bounded text is a `TelegramNotice` (`room_retry:` key, kind `room_reply_retry`) that the notice sweep posts after Telegram's wait, under the same slot (claim, send, settle), so it posts at most once, never after another reply took the slot or after an uncertain attempt, and the model and its tools never run again. The update itself completes.
- One claimed reply is one Telegram message: a reply over 4,096 characters is cut, ending "(full reply in the thread)". It is never split into chunks (a DM still is).
- A second text `ergo_telegram_message` of the origin turn to the room is refused with a non-retryable `ToolError` (`category: policy`; nothing posted), and the tool is no longer offered to that call, so its loop ends instead of repeating the message. Its final reply after such a text is kept in the session: the delivery ledger records `reply: superseded`, not a failure, and the owner gets no note. Under `replies: auto` a final reply alone posts once; under `replies: tool` it is not posted, also on a rooms-only bot (no `policy`). An empty final reply posts nothing (`reply: empty`), never a `(no reply)` placeholder; the turn should say what it did ("handed to the B1 thread").
- Work the request handed off never posts text to the room: a same-bot `ergo_thread_forward` (followup or new_work) thread's answer, what that thread delegates on, a thread reply returning into the room session (a response-style request), a forwarded thread's worker progress and results (and the room session's own worker results), and a delegate's own `ergo_telegram_message` to the inherited room target (refused with a non-retryable `ToolError`, and the tool is no longer offered to that call). Its answer stays in its thread or session and is recorded `kept_in_thread`: the `delegated_reply:` notice is settled in that state (never posted, retried or followed up), and a turn's final reply is `reply: kept_in_thread` in its delivery ledger. This is not a failure and the owner gets no note. The rule does not need the request's identity: a queued `delegated_reply:` (or `room_handoff:`, from an earlier build of this rule) row for a group room is settled `kept_in_thread` by the next sweep, whatever its actor envelope holds (an old alias actor without a message id included), unless it is cross-bot. A `delegated_reply:` row records its issuer and the bot that answered (`notice_target.handoff`), so this is decided from the row, not from the live sessions. A row from before that posts only when its thread message still proves it cross-bot (it exists and went between two bots' sessions); with a session or the thread message deleted it stays `kept_in_thread` (fails closed). A failed handoff stays a background failure (suppressed, owner noted once; see above).
- Exceptions for handed-off work: files and media it was asked for, sent with `ergo_telegram_file` (once, as real attachments; a caption is allowed). An upload for a request is identified by the request and the asset (its content hash, so a saved file named by attachment id or by its local path is one asset) in the room and topic, not by the caller, caption or reply options: the origin, a forwarded thread or a worker sending the same asset again for the same request gets the first upload's receipt and nothing is sent, and an upload an earlier build recorded under its per-operation key (or the attachment-keyed request key) is honoured the same way when it is of the same bytes (the row records its request and content hash, section 3.3); different assets, including a revised file at the same path, each upload; its own approval prompt, under the approval rules above; and a cross-bot one-way handoff's answer (`<bot> (asked via @<issuer>)`, once per handoff, in the issuer's room, never repeated by the sweep: a first send that may have arrived (HTTP 408 or 5xx, a timeout, a body that is not Telegram's) is recorded `unconfirmed` and is not retried, only a provable refusal is; the user asked for that bot's answer and the issuer cannot relay it otherwise).
- A real decision gets one prompt (unchanged), and the completion after an authenticated decision gets its own reply (under `replies: tool`, only through `ergo_telegram_message`), keyed to the decision (`room_reply:<chat_id>:<message_id>:d<digest>` of the latest `authenticated_approval_decisions` batch), once. That holds for a returned turn too (a thread reply into the room session that asked for a decision): the decision is read before the turn is classified as handed-off work, and a file the turn uploaded does not stop its text.
- Unchanged: scheduled results, other chats, DMs and private chats.
