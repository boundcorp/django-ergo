# Studio-to-Ergonaut Render Bridge Contract (`studio-render-bridge-v1`)

> **Integration, 2026-12-08: code complete in the rebuilt integration PR (on cleared PR #457 `d2c29043`), not live.** Submissions are admitted through PR #457's service intake as one restricted, policy-reviewed service turn; the receiver never writes the queue or builds a tool context (§0). Production dispatch stays closed by default (`STORYTIME_RENDER_BRIDGE_ENABLED=false`) and nothing reports the renderer connected. Nothing is provisioned or deployed: no credential, certificate, `bot.yaml` issuer entry or listener exists, and the Storytime queue tools have not yet been run by a real service turn (see the [runbook](studio-render-bridge-runbook.md) §0 and [security review](studio-render-bridge-security-review.md)). An empty `approved_script_sha256s` list approves no scripts. Submit bodies are limited to 4 MiB.

- **Status:** Receiver code, tests, client protocol, and dry-run runbook implemented in `django-ergo` (`ergonaut/ergonaut/studio_bridge/`, `ergonaut/ergonaut/api/studio_render_bridge.py`). **Not deployed, no credentials or certificates provisioned, no live provider calls, renderer not connected.**
- **Prerequisites:** [django-ergo PR #453](https://github.com/boundcorp/django-ergo/pull/453) (Telegram role policy, merged) and PR #457 (external service intake, cleared at `d2c29043`). Without PR #453's runtime on the host the receiver **fails closed** with `503 role_policy_unsupported`.
- **Consumer:** `audiographic` (`boundcorp/storytime` Studio backend, preserving canonical commit `1779b7d`).
- **Receiver:** Load-bearing `ergonaut` web workload (`django-ergo`).

---

## 0. Service intake integration (contract changes for the consumer)

**Flow.** `POST /submit` → socket-checked direct TLS → digest-only bearer →
protected policy (credential → account → project, live role, episode,
approved script hash) → durable job and queue-ID bindings, with the exact
intake body bytes and digest stored on the job → `admit_service_request` with a
single-use `direct_tls` capability for `key_id = "<service_id>:<verifier
fingerprint (12 hex)>"`. The intake writes an append-only
`ExternalServiceRequest` (request id `studio-render-bridge:<job_id>`, issuer
= `service_id`, project = `studio_project_id`, human = the bound Telegram
user, script revision and hash) and queues one restricted service turn in
its dedicated session. A Celery worker runs it: real `Bot.ask` →
`StructuredCall` → each queue tool call reviewed by the role policy reviewer
and audited in `StructuredCall.metadata["policy_reviews"]` → the bot's own
`ryan_image_queue_enqueue`, then (when the project allows it and the request
asks) `ryan_image_queue_authorize_free` and `ryan_image_queue_auto`. The model
is offered exactly those planned tools without loading a skill
(`DJANGO_ERGO["SERVICE_TURN_TOOLS"]`). The turn
is free-only; an escalation goes to the super_admin Telegram route, never to
Studio.

**What changed for Studio (v1 wire format unchanged otherwise):**

1. `201` from `/submit` now means *admitted*: `status` is `admitted` (no
   queue rows yet). Queue state follows asynchronously; poll the job.
2. New `status` values: `admitted` (turn queued), `awaiting_approval`
   (reviewer escalated; nothing was queued), `refused` (the intake refused
   the turn: issuer, credential, project, human, role or policy changed).
   `in_progress` also covers a running turn. `uncertain` now also means
   "admission outcome unknown" or "turn ended but the bound intents are not
   in the queue"; reconcile, do not resubmit with a new key.
3. `authorized_free`, `free_authorization_id`, `cost_basis` and
   `auto_drain_enabled` are read back from the queue's own tables, not from
   a tool response, so a lost tool response no longer leaves them unknown.
4. Replays: re-POSTing the same `Idempotency-Key` with the same body is now
   the recovery path for a lost `/submit` response. If admission did not
   happen, the receiver admits the stored bytes once; if it did, the intake
   answers duplicate and nothing new runs. A changed body is still `409
   idempotency_conflict`.
5. New error codes (status kept from the intake): `intake_<code>`, for
   example `403 intake_issuer_credential_mismatch` (key id not listed),
   `404 intake_unknown_issuer`, `403 intake_unknown_human`,
   `503 intake_policy_not_configured`, `409 intake_request_integrity_error`;
   plus `413 intake_request_too_large` and `409 intake_body_mismatch`.
   Status and artifact reads also re-check the issuer credential and sealed
   intake row integrity through the intake.
6. **Batch size:** one request must fit one service turn (16,000 characters
   of request text). Measured: about 32 intents with 60-character prompts,
   25 to 28 with 200-character prompts, 16 to 18 with 500-character prompts.
   Larger batches answer `413 intake_request_too_large`; split them.
7. Results are posted to Telegram only when the issuer's project names an
   `outbox_room`; otherwise they stay in the outbox and the job status.

Operator configuration this needs (not provisioned): a `service_intake`
issuer in the Storytime `bot.yaml` whose id equals the bridge `service_id`,
`transport: direct_tls`, `auth.key_id` listing
`<service_id>:<fingerprint>` for each active verifier slot, and a project
entry keyed by each `studio_project_id`.

## 1. Security & Transport Architecture

### 1.1 Why Existing Cluster HTTP (`:8000`) and Public Ingress Are Rejected
- `ergonaut.ergonaut.svc.cluster.local:8000` speaks **plaintext HTTP** (`start-uvicorn.sh`). Transmitting a bearer token over unencrypted cluster HTTP is forbidden.
- Public ingress `ergo.octo.boundcorp.net` terminates TLS at the ingress controller and forwards plaintext HTTP (`X-Forwarded-Proto: https`) to `:8000`. That does **not** provide end-to-end encryption to the Ergonaut pod, and `ERGONAUT_BEHIND_TLS_PROXY=1` makes Django's `request.is_secure()` return `True` even over an internal plaintext hop.

### 1.2 Tradeoff Analysis: Direct-TLS Listener vs Application-Layer Encryption
| Option | Preserves Digest-Only Receiver (`token_sha256` only)? | Protects Headers, Paths, Bodies & Binary Artifact Streams? | Operational Complexity | Decision |
|---|---|---|---|---|
| **Symmetric application-layer AEAD using bearer token** | **NO** — requires raw shared secret on Ergonaut, violating the digest-only receiver proposal | Partial (not HTTP headers/paths) | High (custom crypto framing, breaks proposal) | **Rejected** |
| **Asymmetric application-layer JWE/HPKE** | Yes, but still requires provisioning a dedicated private decryption key on Ergonaut | Partial (does not encrypt HTTP headers/status/binary streaming cleanly) | High (non-standard framing + key rotation) | **Rejected** |
| **Dedicated Direct-TLS Listener (`DirectTLSBridgeASGI`, port `8443`) + Digest-Only SHA-256 Bearer + Durable Replay Protection** | **YES** — Ergonaut holds ONLY `STORYTIME_RENDER_BRIDGE_TOKEN_SHA256` (+ optional `_NEXT`); zero raw token on Ergonaut | **YES** — full end-to-end TLS >= 1.2/1.3 across headers, JSON, and binary artifact streams; optional mTLS supported | Standard OpenSSL/Uvicorn TLS with cluster-internal scoped cert/CA | **Selected & Implemented** |

### 1.3 Direct-TLS Fail-Closed Enforcement
1. **Dedicated listener** started by `ergonaut/infra/prod/start-uvicorn-bridge-tls.sh` on a separate internal port (default `8443`), using the socket-checking Uvicorn protocol with a configured certificate and key and proxy headers disabled.
2. **Bridge-only surface on `:8443`:** Any path outside `/api/studio-render-bridge/v1/*` returns `404`.
3. **Unforgeable in-process direct-TLS marker:** The listener protocol verifies the actual TLS transport before providing a process-private socket marker; `DirectTLSBridgeASGI` requires that marker and `scope["scheme"] == "https"`, rejects any proxy header (`X-Forwarded-Proto`, `X-Forwarded-For`, `X-Forwarded-Host`, `Forwarded`) with `403 proxy_hop_forbidden`, and stamps a process-private `object()` sentinel onto the ASGI scope.
4. **Plaintext `:8000` refuses bridge calls fail-closed:** Requests arriving on `:8000` (even with spoofed `X-Forwarded-Proto: https` and `ERGONAUT_BEHIND_TLS_PROXY=1`) lack the process-private sentinel and fail with `426 direct_tls_required`.
5. **Host allowlist & no redirects:** `Host` must match explicit non-wildcard `STORYTIME_RENDER_BRIDGE_ALLOWED_HOSTS` (e.g. `ergonaut-bridge.ergonaut.svc.cluster.local:8443`). No `3xx` redirects are issued; the reference client refuses all redirects and rejects `http://` or `verify=False`.
6. **Token redaction:** Credentials in URL query parameters (`?token=...`) are rejected (`400 token_in_query_forbidden`) and stripped from Uvicorn access logs (`ergonaut/access_logging.py`). Raw tokens are never stored, logged, or echoed in error responses.

---

## 2. Authentication, Replay Protection & Scoped Identity

### 2.1 Digest-Only Service Credential
- **Consumer (`audiographic` web only):** `STORYTIME_RENDER_BRIDGE_TOKEN` (high-entropy raw token, sent in `Authorization: Bearer <token>`). Never mounted on `worker`, `initmigrate`, or shared `envFrom`.
- **Receiver (`ergonaut` web only):**
  - `STORYTIME_RENDER_BRIDGE_TOKEN_SHA256`: 64-char lowercase hex `SHA256(token.encode("utf-8"))`.
  - `STORYTIME_RENDER_BRIDGE_TOKEN_SHA256_NEXT`: optional 64-char hex overlap verifier during planned rotation.
  - `STORYTIME_RENDER_BRIDGE_REVOKED_SHA256`: optional comma-separated revoked 64-hex digests checked before active slots.
  - Never placed in `ergonaut-runtime`.
- **Domain isolation:** Bridge tokens are rejected (`401`) on all regular Ergonaut endpoints (`/api/auth/me`, `/api/sessions`, `/api/bots`, `/api/costs`, etc.). Regular Ergonaut `ApiKey` (`ergo_...`), JWT, and session cookies are rejected (`401`) on bridge endpoints.

### 2.2 Required Request Headers (Every Endpoint)
| Header | Required On | Validation |
|---|---|---|
| `Authorization` | All | `Bearer <token>` verified in constant time against SHA-256 verifiers |
| `X-Bridge-Protocol` | All | Exact literal `"studio-render-bridge-v1"` |
| `X-Bridge-Timestamp` | All | Unix UTC epoch integer within `±STORYTIME_RENDER_BRIDGE_TIMESTAMP_SKEW_SECONDS` (default `60s`) |
| `X-Bridge-Nonce` | All | `16..64` URL-safe chars (`[A-Za-z0-9_-]`), uniquely recorded in Postgres `StudioBridgeNonce` (`409 replay_detected` on reuse) |
| `X-Studio-Account-Id` | All | Verified Studio user identifier from Studio's authenticated principal (mapped server-side; never trusted as authority) |
| `Idempotency-Key` | `POST /submit` | `1..128` non-space chars; uniquely bound to `(service_id, idempotency_key)` + canonical `request_sha256` |

### 2.3 Protected Server-Side Policy (`STORYTIME_RENDER_BRIDGE_POLICY_FILE` / `_JSON`)
Callers can **never** supply Telegram IDs, roles, `service_actor` blocks, owning sessions, providers, models, spend flags, URLs, or file paths. All authority comes exclusively from server-owned read-only policy:

```json
{
  "schema_version": 1,
  "service_id": "storytime-studio",
  "bot_name": "storytime",
  "allowed_operations": ["submit", "status", "artifact_read"],
  "credential_bindings": {
    "<64-hex-token-sha256>": ["<verified_studio_account_id>"]
  },
  "account_bindings": {
    "<verified_studio_account_id>": {
      "telegram_user_id": 107609281,
      "ergonaut_username": "leeward@boundcorp.net",
      "allowed_roles": ["super_admin"],
      "owning_session_id": "<uuid-of-previously-authenticated-owner-session>",
      "approved_projects": {
        "<studio_project_id>": {
          "storytime_project": "<canonical_storytime_project_slug>",
          "allowed_episodes": ["ep01"],
          "free_route_only": true,
          "auto_authorize_free": false,
          "auto_drain_enabled": false,
          "approved_script_sha256s": [],
          "require_script_approval_ref": true,
          "max_intents_per_request": 500,
          "max_in_flight": 2,
          "max_attempts": 1
        }
      }
    }
  }
}
```

- **Credential-to-account binding (`credential_bindings`):** Every verifier SHA-256 digest (`primary` and during rotation `next`) MUST be explicitly bound to its permitted `studio_account_id`(s) in server-owned policy. Caller JSON cannot supply `studio_account_id` (rejected via `extra="forbid"`), and a service credential can never assert an account outside its `credential_bindings` entry (`403 credential_account_scope_denied`).
- **Fresh live role recheck (never stale config):** On every request, the receiver forces a fresh `ReloadingRegistry` check (failing closed with `503 role_policy_stale` if the bot's config failed to reload), verifies PR #453's `TelegramPlugin.user_entry_for` + `policy` (and `policy_review.policy_for_bot` when installed), and fails closed with `503 role_policy_unsupported` if the PR #453 runtime hook is absent.

### 2.4 PR #453 Live Role-Recheck Seam
On **every** request (`submit`, `status`, `artifact_read`), `ergonaut/studio_bridge/policy_seam.py`:
1. Inspects the loaded `storytime` bot's `telegram` plugin for PR #453's `user_entry_for(telegram_user_id)` and `policy` (`version`, `sha256`, `roles`).
2. If absent → **fails closed** with `503 role_policy_unsupported` (never copies PR #453 trust logic or falls back to `session.user`).
3. Verifies live `entry.role in plugin.policy.roles` and `entry.role in binding.allowed_roles`. Any role demotion/removal immediately denies subsequent `submit`, `status`, and `artifact_read` calls (`403 actor_role_denied`).
4. Verifies active Ergonaut `User` (`is_active=True`, `user.telegram_id == binding.telegram_user_id`) and pre-existing `ConversationSession` (`id == binding.owning_session_id`, `bot_name == "storytime"`, `user == owning_user`).
5. Builds a legitimate `ToolContext(bot=..., session=..., user=..., turn={"service_actor": ...})` compliant with PR #453 §2.3 (`ctx.owner_turn` is always `False`; never fakes `_ThreadContext`).

---

## 3. HTTP Wire Contract (`/api/studio-render-bridge/v1/`)

All JSON error responses share the shape `{"error": {"code": "<stable_code>", "message": "<non-secret message>"}}` with `Cache-Control: no-store`.

### 3.1 `POST /api/studio-render-bridge/v1/submit`
Strict schema (`extra="forbid"` — unknown keys like `role`, `telegram_user_id`, `service_actor`, `provider`, `model`, `paid`, `url`, `path`, `references` return `400 invalid_payload`).

**Request body:**
```json
{
  "studio_project_id": "title-e",
  "episode": "ep01",
  "handoff_id": "handoff-42",
  "script_revision": 3,
  "script_content_sha256": "<64-hex>",
  "bible_content_sha256": "<optional-64-hex>",
  "season_content_sha256": "<optional-64-hex>",
  "script_approval_ref": "studio-approval:42",
  "origin_request_id": "req-uuid",
  "authorize_free": false,
  "enable_auto_drain": false,
  "max_in_flight": 2,
  "max_attempts": 1,
  "intents": [
    {
      "intent_id": "shot-001-r3",
      "shot": "S001",
      "revision": 3,
      "attempt": 1,
      "prompt": "Atmospheric coastal lighthouse at dusk...",
      "aspect_ratio": "16:9",
      "megapixels": "1",
      "expand_prompt": false,
      "seed": 12345
    }
  ]
}
```
- **Auth enqueued != approved:** `authorize_free` defaults to `false` (enqueues intents only; `status="enqueued"`, `authorized_free=false`, `cost_basis=""`). Setting `authorize_free=true` succeeds **only** when the server-side project binding has `free_route_only=true` AND `auto_authorize_free=true` (otherwise `403 free_authorization_not_permitted`). Paid routes are structurally impossible.
- **Idempotency & Dedup:**
  - New `Idempotency-Key` → `201 Created`.
  - Same `Idempotency-Key` + identical canonical payload → `200 OK` with `X-Idempotent-Replay: true` (no duplicate enqueue/authorization).
  - Same `Idempotency-Key` + differing payload or cross-account/cross-project reuse → `409 idempotency_conflict`.
- **Bounds:** `1 <= len(intents) <= min(500, policy.max_intents_per_request)`, `1 <= max_in_flight <= 2`, `1 <= max_attempts <= 4`, `references` forbidden, route fixed to `ryan-h3/h3`.

### 3.2 `GET /api/studio-render-bridge/v1/jobs/{job_id}`
Optional query parameter: `?studio_project_id=<id>` (recommended; asserts exact project match).

**Response (`200 OK`):**
```json
{
  "job_id": "<uuid>",
  "idempotency_key": "<key>",
  "request_sha256": "<64-hex>",
  "service_id": "storytime-studio",
  "studio_account_id": "<verified_account_id>",
  "mapped_telegram_user_id": 107609281,
  "mapped_role": "super_admin",
  "policy_version": "2026-12-07.1",
  "studio_project_id": "title-e",
  "storytime_project": "title-e",
  "episode": "ep01",
  "handoff_id": "handoff-42",
  "script_revision": 3,
  "script_content_sha256": "<64-hex>",
  "bible_content_sha256": "<64-hex>",
  "season_content_sha256": "<64-hex>",
  "script_approval_ref": "studio-approval:42",
  "origin_channel": "studio",
  "origin_request_id": "req-uuid",
  "route": {"provider": "ryan-h3", "model": "h3"},
  "cost_basis": "",
  "authorized_free": false,
  "free_authorization_id": "",
  "auto_drain_enabled": false,
  "max_in_flight": 2,
  "max_attempts": 1,
  "is_fixture": false,
  "status": "enqueued",
  "paused": false,
  "pause_reason": "",
  "reconciliation_required": false,
  "intents": [
    {
      "intent_id": "shot-001-r3",
      "shot": "S001",
      "revision": 3,
      "attempt": 1,
      "max_attempts": 1,
      "aspect_ratio": "16:9",
      "seed": 12345,
      "fingerprint": "<64-hex>",
      "state": "queued",
      "provider_ref": "",
      "closed_out": false,
      "reconciliation_required": false,
      "artifact": null
    }
  ],
  "artifacts": [],
  "created_at": "2026-12-08T01:30:00+00:00",
  "updated_at": "2026-12-08T01:30:00+00:00"
}
```
When an intent completes (`state="done"`) and passes server-side containment + SHA-256 + magic-byte + PIL verification, `intent.artifact` and `artifacts[]` contain:
```json
{
  "artifact_id": "<uuid>",
  "intent_id": "shot-001-r3",
  "artifact_kind": "verified_render",
  "is_fixture": false,
  "content_type": "image/png",
  "sha256": "<64-hex>",
  "size_bytes": 12345,
  "width": 1024,
  "height": 576,
  "script_revision": 3,
  "script_content_sha256": "<64-hex>",
  "download_path": "/api/studio-render-bridge/v1/jobs/<job_id>/artifacts/<artifact_id>",
  "verified_at": "2026-12-08T01:35:00+00:00"
}
```

### 3.3 `GET /api/studio-render-bridge/v1/jobs/by-idempotency/{idempotency_key}`
Safe unknown-POST reconciliation endpoint. If a `POST /submit` times out or returns a network error, Studio **must NOT blindly resubmit with a new key**: query this endpoint first with a fresh `X-Bridge-Nonce`. The receiver records a job before calling the queue; an interrupted queue operation remains `uncertain` and must be reconciled, not automatically resubmitted. A `404` indicates no receiver job was recorded.

### 3.4 `GET /api/studio-render-bridge/v1/jobs/{job_id}/artifacts/{artifact_id}`
Streams verified raw bytes (`image/png`, `image/jpeg`, `image/webp`, `<= 10 MiB`, `<= 8192x8192`, `<= 16M` pixels) after re-verifying:
- live Telegram role recheck + bound account + approved project,
- exact `(job_id, artifact_id, studio_project_id, script_content_sha256, is_fixture)` ownership match,
- relative path containment inside workspace root (no `..`, no symlinks, no URLs/SSRF),
- byte length, SHA-256 digest, magic bytes, and PIL image integrity.

**Response Headers:**
- `Content-Type`: `image/png` | `image/jpeg` | `image/webp`
- `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`
- `X-Artifact-SHA256`: 64-hex SHA-256
- `X-Artifact-Size`: exact byte count
- `X-Artifact-Kind`: `verified_render` | `synthetic_fixture`
- `X-Bridge-Synthetic-Fixture`: `false` | `true`
- `X-Bridge-Job-Id`, `X-Bridge-Intent-Id`, `X-Bridge-Project-Id`, `X-Bridge-Script-SHA256`

---

## 4. Storytime Studio Consumer Integration Guide

The reference client in `ergonaut/ergonaut/studio_bridge/client.py` (`StudioRenderBridgeClient`) implements the exact consumer wire protocol. In `boundcorp/storytime` (`storytime/apps/studio/preview_adapter.py`):

1. **Keep canonical offline mode (`1779b7d`) intact:** Default `STUDIO_RENDER_BRIDGE_ENABLED=False` so `renderer_connected` remains `False` and `submit_intents()` keeps failing closed with `503 transport_disabled` unless explicitly configured with:
   - `STORYTIME_RENDER_BRIDGE_URL` (must be `https://...`, e.g. `https://ergonaut-bridge.ergonaut.svc.cluster.local:8443`)
   - `STORYTIME_RENDER_BRIDGE_TOKEN` (raw bearer token from dedicated `audiographic` SOPS secret, web container ONLY)
   - `STORYTIME_RENDER_BRIDGE_CA_BUNDLE` (path to mounted cluster-internal bridge CA certificate; NEVER `verify=False`)
   - Optional `STORYTIME_RENDER_BRIDGE_CLIENT_CERT` / `_KEY` for mTLS.
2. **Account binding:** Set `X-Studio-Account-Id` strictly from the authenticated Django user's immutable Studio account ID (never from request body/query/UI text).
3. **Unknown POST handling:** On timeout/5xx during `POST /submit`, call `mark_intent_uncertain` locally, then query `GET /jobs/by-idempotency/{key}` with a fresh `X-Bridge-Nonce` before calling `reconcile_intent`. Never blindly generate a new `Idempotency-Key` for an uncertain submission.
4. **Artifact ingestion:** Download via `GET /jobs/{job_id}/artifacts/{artifact_id}`, verify `X-Artifact-SHA256` against downloaded bytes and `X-Bridge-Synthetic-Fixture == "false"` before calling `ingest_artifact(..., is_fixture=False, expected_sha256=..., expected_project_id=..., expected_script_sha256=...)`. Reject `X-Bridge-Synthetic-Fixture: true` for real render ingestion!

---

## 5. Minimal Proposed `ergo-bots` Hook (Read-Only Proposal — Not Edited Here)

`StorytimeBotQueueAdapter` already invokes the existing four allowlisted functions on `storytime/tools/image_queue.py`:
- `ryan_image_queue_enqueue(ctx, items_json, job)`
- `ryan_image_queue_authorize_free(ctx, project, episode, intent_ids_json, job)`
- `ryan_image_queue_status(ctx, project, episode)`
- `ryan_image_queue_auto(ctx, project, episode, enabled, reason)`

Proposed minimal defense-in-depth hardening in `boundcorp/ergo-bots` (`storytime/lib/image_ryan.py`):
1. Reject paid entrypoints (`approve`, `image_queue_grant`) whenever `ctx.turn.get("service_actor")` is present.
2. Record non-secret `service_actor` provenance (`service_id`, `human_actor.actor_id`, `handoff.script_sha256`, `handoff.dedup_key`) in `ImageJobEvent.evidence` alongside existing `owner_id`/`session_id`/`job` without altering the existing `origin` equality check.
3. Ensure approved canonical `Episode` rows exist for explicitly approved Studio projects prior to live enablement (no auto-creation from bridge requests).

---

## 6. Remaining Privileged Actions (Not Performed Here)

After independent code/PR reviews for `django-ergo` (PR #453 + this receiver PR), `storytime` consumer PR, and optional `ergo-bots` hook complete, a single consolidated Lee approval is required before any privileged action:
1. Approve exact `studio_account_id` → Lee Telegram `107609281` binding, approved `studio_project_id` / `allowed_episodes`, and owning session UUID.
2. Provision scoped internal TLS certificate/key for Ergonaut bridge listener (`:8443`) + CA trust bundle for `audiographic` backend web.
3. Generate high-entropy bridge token in a protected non-logging environment, encrypt raw token into `infra-octo` `kubernetes/apps/audiographic/app/storytime-studio-render-bridge.sops.yaml` (web container ONLY) and SHA-256 digest into `kubernetes/apps/ergonaut/app/storytime-studio-render-bridge.sops.yaml` (web container ONLY, NEVER `ergonaut-runtime`).
4. Announce quiet rollout window for load-bearing Ergonaut and coordinate `audiographic` `Recreate` rollout with rollback owner and non-purchase health checks (see `docs/studio-render-bridge-runbook.md`).

### Closed jobs and successors

An operator can close a stalled image job that never reached the queue
([runbook](studio-no-work-fence-rollout.md)); the bridge has no route for it.

- `status: "closed_no_work"` is terminal. `reconciliation_required` is `false`,
  intents read `state: "closed_no_work"` and `closed_out: true`, and the job
  carries `closure: {closure_id, label, evidence_sha256, closed_at}` with
  `label: "no_queue_work_recorded_and_blocked"`. That is a statement about the
  receiver's records, not about any provider.
- Re-posting the original key and body returns the closed job (`200`) and runs
  nothing. Any other key with a closed intent id answers `409 intent_closed`.
- `POST /submit` accepts an optional `successor_of: "<closed job id>"` (part of
  `request_sha256` only when present) for one linked retry: new key, new intent
  ids, the same account, user, project, episode, script revision and hash and
  kind, each intent once, `max_attempts: 1`. The new job reports
  `successor_of`; the closed one reports `successor_job_id`.
- Errors: `404 predecessor_not_found`; `409 predecessor_not_closed`,
  `successor_mismatch`, `successor_reuses_intent`,
  `successor_not_single_attempt`, `successor_exists`.

### Receiver-owned queue identifiers

The Studio wire protocol retains its original intent ID (including 64-hex IDs).
For the internal Storytime queue only, the receiver maps each ID to `stb_` plus
the first 52 lowercase hex characters of SHA-256 over the UTF-8 bytes of
`studio-render-bridge/queue-intent-id/v1`, one NUL byte, and the original ID's
UTF-8 bytes. The result is 56 characters. A durable, globally unique binding
of queue ID to original ID and request fingerprint must reject collisions or
changed fingerprints; the mapping alone is not collision detection. Queue
IDs are never the consumer's canonical IDs.
