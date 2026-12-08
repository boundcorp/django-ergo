# External service intake

Status: runtime library only (stacked on PR #453). No endpoint, credential,
certificate or deployment is part of this change. A receiver (for example
the Studio render bridge, PR #456) integrates through the hook contract
below and is reviewed separately.

An authenticated service (Storytime Studio, say) can submit work to a bot on
behalf of a human who is already a configured user of that bot. Each
submission becomes one append-only `ExternalServiceRequest`, a sealed
`service_actor` envelope, and one real bot turn in a dedicated session. The
turn is always restricted, reviewed by the bot's plain-text role policy, and
free-only. Code: `django_ergo.bots.service_intake` (runtime) and
`django_ergo.plugins.service_intake` (config and outcome hook).

## Configuration (`bot.yaml`)

```yaml
plugins:
  - name: telegram            # required: humans and roles come from here
    users:
      747077773: {role: writer, label: Gabe}
    rooms:
      qa: {chat_id: -1005632426809, ...}
    policy: {version: "2026-12-07.1", roles: {...}}
  - name: service_intake
    issuers:
      storytime-studio:
        transport: direct_tls           # the name the receiver registers
        auth:
          key_id: storytime-studio:3f9a1c0d2b7e   # or cert_fingerprint: "sha256:<64 hex>"
        projects:
          slopdrama:
            humans: [747077773]         # optional subset of telegram users
            outbox_room: qa             # optional, explicitly bound room
```

- `auth` is a reference the transport verifies: a key id (a list of up to 4
  to overlap a rotation) or certificate fingerprints. Tokens, secrets and key
  material are refused at load (unknown keys, long random-looking ids).
- The human is named by numeric Telegram user id. Their role is always read
  from the live `telegram.users`; a submission cannot state a role.
- The telegram role `policy` is required; without it admission answers 503.
- `outbox_room` must be a configured telegram room. Without it, results stay
  in the outbox only.

The config is protected like the rest of `bot.yaml`. Every use re-reads it:
removing an issuer, project or human, changing a credential reference, the
human's role or the policy revokes queued, parked and running work at its
next check.

## Receiver hook contract

```python
from django_ergo.bots.service_intake import (
    admit_service_request, register_service_transport, service_request_status,
)

MINTER = register_service_transport("direct_tls")   # once per process; keep private

# after the transport authenticated the caller:
auth = MINTER.authenticated(key_id="storytime-studio:3f9a1c0d2b7e")
result = admit_service_request(auth, bot="storytime", body=request.body)  # sync, ORM
return JsonResponse(result.payload(), status=result.status)
```

- `register_service_transport(name)` returns the only minter for that name;
  a second registration raises `PermissionError`.
- `MINTER.authenticated(key_id=... | cert_fingerprint=...)` names exactly one
  credential the transport verified. The capability is single use, expires
  after 60 s, and cannot be copied or pickled. `admit_service_request`
  accepts nothing else: a bool, dict, request JSON, a foreign or reused
  capability all answer 401.
- For PR #456's bearer-digest verification, use
  `key_id=f"{credential.service_id}:{credential.fingerprint}"` (the 12-hex
  non-secret verifier fingerprint), and list both slots' ids in `auth.key_id`
  during a rotation.
- From async code call it with `sync_to_async`.

Body (JSON, at most 64 KiB, unknown keys refused, including `role`,
`approve`, `decisions` and any envelope key):

| Key | |
|---|---|
| `schema_version` | `1` |
| `issuer` | configured issuer id; must own the authenticated credential |
| `request_id` | unique per issuer; the idempotency key |
| `project` | bound project key |
| `human_id` | numeric Telegram user id of a configured user |
| `script_revision`, `script_sha256` | script evidence (64 hex) |
| `text` | the request, at most 16000 characters |
| `script_text` | optional; must hash to `script_sha256` |

| Status | Code |
|---|---|
| 201 | `admitted` (a turn is queued) |
| 200 | `duplicate`: same `request_id`, same canonical body; nothing new starts |
| 409 | `request_id_conflict`: same id, different body |
| 400 | `invalid_json`, `invalid_body`, `missing_fields`, `unknown_fields`, `invalid_field`, `script_hash_mismatch`, `unsupported_schema_version` |
| 401 | `unauthenticated_transport` |
| 403 | `issuer_credential_mismatch`, `unknown_issuer`, `project_not_bound`, `human_not_bound`, `unknown_human` |
| 404 | `unknown_bot` |
| 413 | `body_too_large` |
| 503 | `policy_not_configured`, `no_session_owner` |

`service_request_status(auth, bot=, issuer=, request_id=)` returns the
outbox (`detail` is its JSON: `status` of `admitted`, `running`,
`awaiting_approval`, `completed`, `failed` or `refused`, with `text`,
`error` or `reason`), only to the issuer's own credential.

## What runs

1. Admission writes `ExternalServiceRequest` (issuer, transport, credential
   reference, body and canonical hash, human and role at admission, project,
   script, policy version and hash, session, sealed envelope). Admission
   fields never change (`save` refuses, rows are never deleted).
2. The envelope is `ctx.turn["service_actor"]`, sealed with the runtime seal
   (`salted_hmac`, purpose `service-intake`) bound to bot, request, session
   and body hash. `TrustedEnvelope.for_service_request(row)` re-reads and
   re-verifies it; a broken seal yields the integrity marker.
3. `run_service_request` (via `DJANGO_ERGO["SERVICE_REQUEST_RUNNER"]`, else a
   thread) runs one turn at a time per dedicated session
   (`metadata.service_intake = {issuer, project}`, owned by the telegram
   plugin's owner) with `Bot.ask`. The user message is stored with author
   `{"kind": "service_request", "ref": <request pk>}` and provenance
   `{"kind": "service", ...}`; it never claims to be a Telegram message.
4. `verified_actor(ctx)` returns `VerifiedActor(kind="service",
   basis="service", is_super_admin=False, role=<live role>, issuer_id,
   project_id, script_revision, script_sha256, service_request_id)`. It is
   `None` for an unsigned or tampered envelope, a mixed service + Telegram
   envelope, or any live-config change. `is_restricted_actor` is always
   true, Lee included; `owner_turn` is false; `ctx.telegram_actor` is None.
5. Every tool goes through the existing policy review. The reviewer payload
   and the audit entry (`StructuredCall.metadata["policy_reviews"]`) carry
   `basis`, issuer, transport, project, script and request; the role's
   plain-text policy decides. There is no separate allowlist.
6. `envelope_refusal` re-checks the service actor before the turn, before
   every worker step and background task, before a delegated turn and before
   a resume.
7. Free only: before the model is called (and again on resume), the turn's
   route must be a providers.yaml provider billed as a subscription, with no
   spend guard. Metered routes, private pools, unknown providers and the
   legacy default engine are refused; the request fails with the reason.
8. Approvals: an `escalate` goes to the bot's verified super_admin-only
   Telegram destination (approval chat, approval room, or a super_admin's
   DM) with the usual buttons, and is parked. Only that click resumes it. A
   service cannot decide an approval, and its text never counts as one.
   After the click the approver sees a confirmation; the result goes to the
   outbox.
9. Results: the outbox row (`status`, `response`). With `outbox_room`, the
   result is also posted to that room as a durable `TelegramNotice`
   (`TelegramPlugin.announce`: retries, sweep, honest follow-up). No other
   Telegram delivery.

`sweep_service_requests()` re-dispatches admitted requests nobody ran and
settles open ones whose turn ended without the hook (for example a refused
resume). It never re-runs a request that started a turn.

## Ergonaut

Ergonaut runs each admitted request with the Celery task
`ergonaut.run_service_request` (`SERVICE_REQUEST_RUNNER` =
`ergonaut.apps.bots.tasks.queue_service_request`; without a broker, a
background thread) and sweeps every minute with `ergonaut.sweep_service_requests`
(beat), which calls `sweep_service_requests` for each bot with this plugin.

The Studio render bridge receiver (`ergonaut/studio_bridge/intake.py`,
[contract](studio-render-bridge-contract.md) §0) is the first transport: it
registers `direct_tls`, and after its socket-checked TLS listener and
digest-only bearer check it mints `key_id=f"{service_id}:{fingerprint}"`.

## Not in this change

- Any credential, certificate, bot.yaml issuer entry or deployment.
