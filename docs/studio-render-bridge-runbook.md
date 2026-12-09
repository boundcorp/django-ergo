# Studio Render Bridge — Operator Provisioning, Rotation & Rollback Runbook (Dry-Run Tested)

> **NOT APPROVED FOR EXECUTION.** The admission/runner code is rebuilt on cleared PR #457 (`d2c29043`) in the integration PR (§0), but nothing below is provisioned, approved or deployed, production dispatch stays closed by default, and nothing reports the renderer connected. Do not provision or roll out from this runbook until every §0 item before "provisioning" is done and Lee approves the exact source-to-target operations.

> **IMPORTANT:** This runbook documents the future privileged operator workflow. **Do NOT execute privileged SOPS, secret, certificate, `infra-octo`, or rollout commands without explicit Lee approval**, an Ergonaut quiet-window heads-up, and verified completion of all prerequisite code PRs (PR #453 + cleared PR #457 + reviewed receiver integration PR + Storytime consumer PR).

---

## 0. Remaining actions after the integration PR (2026-12-08)

In order. None of these has been performed; each item after the reviews is a
protected operation that needs Lee's exact approval.

1. **PR #457 (intake) independently cleared at `d2c29043`:** owner re-review
   of the exact rebuilt integration head (PR #457 `d2c29043` + PR #456
   `c8e68275` + this integration) and exact-head CI are required before any
   merge. It adds migration `ergonaut_bots.0013_studio_bridge_service_intake`
   (additive fields and status choices only) after
   `django_ergo.0071_external_service_request` and
   `ergonaut_bots.0012_studiobridgequeuebinding`; all are reversible.
2. **Storytime consumer and bot checks (not edited here):** confirm the real
   `ryan_image_queue_enqueue` / `_authorize_free` / `_auto` accept a service
   turn's context (`verified_actor(ctx).kind == "service"`, dedicated service
   session, no owner turn) and record its provenance; today
   `storytime/lib/image_ryan.py` `actor()` binds the owner and owning session,
   so a real service turn may be refused there until the bot is updated. Add
   the `image_queue` tool module to the Storytime policy's
   `non_super_admin_skills` and make sure paid entrypoints
   (`ryan_image_queue_approve`, `image_queue_grant`) refuse service actors.
   Studio must batch at most ~16 to 32 intents per request (contract §0.6).
3. **Storytime `bot.yaml`** (`boundcorp/ergo-bots`, protected): add
   `service_intake` with issuer `storytime-studio`, `transport: direct_tls`,
   `auth.key_id: ["storytime-studio:<primary fingerprint>"]` (add the next
   slot's id during a rotation), projects keyed by the approved
   `studio_project_id`s, optional `humans` and `outbox_room`; confirm the
   telegram `policy` exists and the bound human's role text allows free
   preview renders. The fingerprint is the first 12 hex of the verifier
   digest, not the token.
4. **Ergonaut runtime:** the Celery worker must serve the default queue
   (`ergonaut.run_service_request`) and beat must run
   (`sweep-service-requests`). The worker needs the Storytime bot loaded,
   since the turn runs there.
5. **Provisioning** (§1 to §3 below): verifier digest, TLS certificate/key,
   CA distribution, bridge policy JSON. Protected; exact approval required.
6. **Listener rollout** through `infra-octo` GitOps (§4), announced quiet
   window for Ergonaut, rollback owner named.
7. **First live check (approved, free only):** one small Title E request;
   verify `ExternalServiceRequest` row, reviewer audit entry on the call, the
   queue rows under the job label, Studio status and verified artifact
   bytes. No paid route.

Rollback for the code: disable `STORYTIME_RENDER_BRIDGE_ENABLED`, remove the
issuer from `bot.yaml` (queued and parked requests are refused at their next
check), leave migrations in place (additive and reversible).

## 1. Proposed Future `infra-octo` Targets (Metadata Only — Not Edited Here)

Consistent with `docs/studio-render-bridge-provisioning-proposal.md`:

| Target File (`boundcorp/infra-octo`) | Purpose & Strict Placement Boundary |
|---|---|
| `kubernetes/apps/ergonaut/app/storytime-studio-render-bridge.sops.yaml` (new) | SOPS/age-encrypted Secret `ergonaut/storytime-studio-render-bridge` containing ONLY `token_sha256` (64-hex lowercase SHA-256) and optional `token_sha256_next`. **NEVER stores raw token.** |
| `kubernetes/apps/ergonaut/app/kustomization.yaml` | Add `storytime-studio-render-bridge.sops.yaml` (and bridge policy ConfigMap / TLS cert reference). |
| `kubernetes/apps/ergonaut/app/deployment.yaml` | Add individual `secretKeyRef` env vars **ONLY** on Deployment `web` container `web` (or dedicated bridge TLS sidecar/container in `web`): `STORYTIME_RENDER_BRIDGE_TOKEN_SHA256` and optional `STORYTIME_RENDER_BRIDGE_TOKEN_SHA256_NEXT`, plus `STORYTIME_RENDER_BRIDGE_ENABLED`, `STORYTIME_RENDER_BRIDGE_ALLOWED_HOSTS`, `STORYTIME_RENDER_BRIDGE_POLICY_FILE`, and read-only TLS cert/key volume mount. **NEVER add to `ergonaut-runtime`, `celery`, `beat`, or `bots`.** |
| `kubernetes/apps/ergonaut/app/service-bridge.yaml` (new) | ClusterIP Service `ergonaut-bridge.ergonaut.svc.cluster.local:8443` targeting ONLY the direct-TLS bridge port `8443`. Never exposed via public Ingress. |
| `kubernetes/apps/audiographic/app/storytime-studio-render-bridge.sops.yaml` (new) | SOPS/age-encrypted Secret `audiographic/storytime-studio-render-bridge` containing ONLY key `token` (raw bearer token). |
| `kubernetes/apps/audiographic/app/kustomization.yaml` | Add `storytime-studio-render-bridge.sops.yaml` and bridge CA ConfigMap. |
| `kubernetes/apps/audiographic/app/backend.yaml` | Add `STORYTIME_RENDER_BRIDGE_TOKEN` via `secretKeyRef` **ONLY** on Deployment `backend` container `web` (plus `STORYTIME_RENDER_BRIDGE_URL=https://ergonaut-bridge.ergonaut.svc.cluster.local:8443` and `STORYTIME_RENDER_BRIDGE_CA_BUNDLE` mount). **NEVER add to `worker`, `initmigrate`, or shared `envFrom`.** |

---

## 2. Executable Dry-Run Validation (Safe — Zero Secrets / Zero Cluster Changes)

Run the included offline validator against synthetic test fixtures to verify policy syntax, digest formatting, and SOPS manifest structure before any future approval request:

```bash
cd ergonaut
.venv/bin/python scripts/studio_render_bridge_dryrun.py self-test
```

To validate a candidate policy JSON file offline (without secrets):

```bash
cd ergonaut
.venv/bin/python scripts/studio_render_bridge_dryrun.py validate-policy /path/to/candidate-policy.json
```

---

## 3. Approved Operator Provisioning Procedure (Protected Non-Logging Workstation Only)

Execute ONLY after explicit Lee approval for exact source→target, approved project/account bindings, and rollout window:

1. **Prepare isolated non-logging shell (`set +o history`, `umask 077`, `tmpfs`/`/dev/shm` scratch dir cleaned via `trap`).**
2. **Generate one fresh high-entropy bearer token in memory and derive exact UTF-8 SHA-256 digest:**
   - Encoding contract: token is 32+ bytes URL-safe ASCII (`secrets.token_urlsafe(48)`), UTF-8 encoded without trailing newline (`token.encode("utf-8")`), digest is lowercase 64-char hex (`hashlib.sha256(token.encode("utf-8")).hexdigest()`).
   - Never print raw token or digest to stdout, shell history, chat, Git plaintext, or command-line arguments.
3. **Encrypt separately with repo age/SOPS rules (`sops --encrypt --in-place`):**
   - Write raw `token` ONLY into `kubernetes/apps/audiographic/app/storytime-studio-render-bridge.sops.yaml` (`stringData.token`).
   - Write ONLY `token_sha256` into `kubernetes/apps/ergonaut/app/storytime-studio-render-bridge.sops.yaml` (`stringData.token_sha256`).
   - Verify with `sops -d` in memory (no stdout dump) and verify `git diff` contains ONLY SOPS-encrypted ciphertext blocks.
4. **Provision scoped cluster-internal TLS certificate & CA bundle:**
   - Issue an internal CA and leaf server cert with SAN `DNS:ergonaut-bridge.ergonaut.svc.cluster.local` (and optional client cert if mTLS is enabled).
   - Mount server cert+key read-only (`0400`) on `ergonaut` web bridge TLS container ONLY.
   - Mount CA public cert (never CA private key!) on `audiographic` backend `web` container ONLY.

---

## 4. Coordinated Rollout Order & Verification

1. **Pre-window baseline:**
   - Record current GitOps commit SHAs, deployed image digests for `ergonaut/web` and `audiographic/backend`, Flux reconciliation state, pod readiness, and baseline HTTP 5xx rates.
   - Post Ergonaut heads-up announcing quiet window, scope, and rollback owner.
2. **Stage 1 — Receiver first (`ergonaut`):**
   - Ensure PR #453 + receiver PR image is deployed and additive migration `0010_studio_render_bridge` has completed.
   - Reconcile `ergonaut` SOPS secret (`token_sha256`), protected policy file, TLS cert mount, and `ergonaut-bridge:8443` Service.
   - Confirm `ergonaut` `web` rolling update (`maxUnavailable: 1, maxSurge: 0`) stays healthy and `/api/healthz` remains `200`.
   - Verify fail-closed behavior: plaintext `:8000` returns `426 direct_tls_required`; unauthenticated `:8443` returns `401`.
3. **Stage 2 — Consumer second (`audiographic`, `Recreate` window):**
   - Reconcile `audiographic` SOPS secret (`token`), CA bundle mount, and `backend/web` env refs.
   - Observe single-replica `Recreate` transition cleanly; verify pod readiness.
   - Run mandatory non-purchase health checks: existing user sign-in, purchase **configuration** health (zero real-money purchases!), API 5xx vs baseline, and Ergonaut web/bot health.
4. **Stage 3 — Scoped bridge smoke check (approved non-sensitive scope only):**
   - Run enqueue-only (`authorize_free=false`) authenticated roundtrip + status lookup + cross-project denial check.
   - Verify zero bearer token substrings appear in `ergonaut` or `audiographic` logs.

---

## 5. Planned Rotation Overlap & Emergency Revocation / Rollback

### Planned Rotation (Zero-Downtime Overlap)
1. Generate replacement token + `SHA256` digest in protected non-logging environment.
2. Add new digest as `token_sha256_next` in `ergonaut/storytime-studio-render-bridge.sops.yaml` and roll `ergonaut` web. Verify both slots authenticate.
3. Update `token` in `audiographic/storytime-studio-render-bridge.sops.yaml` and roll `audiographic/backend` in an approved quiet window. Verify requests audit with `credential_slot="next"`.
4. Promote new digest to `token_sha256` and remove `token_sha256_next` on `ergonaut`, then roll `ergonaut` web. Old token immediately fails with `401`.

### Emergency Revocation / Kill Switch
- **Immediate bridge halt:** Set `STORYTIME_RENDER_BRIDGE_ENABLED=false` on `ergonaut` web and roll (all bridge requests fail closed with `503 bridge_disabled`).
- **Targeted credential revocation:** Add compromised digest to `STORYTIME_RENDER_BRIDGE_REVOKED_SHA256` (checked before primary and next slots) and roll `ergonaut` web.
- **Note:** Environment variables are read at process startup; deleting a Kubernetes Secret alone does not clear already-running pod memory until pods roll.

### Rollback
- Revert `infra-octo` bridge manifests/env refs via Git and reconcile Flux while keeping unrelated commerce, sign-in, and Ergonaut settings intact.
- If rollback was triggered by suspected credential compromise, **never** restore the compromised token/digest; keep `STORYTIME_RENDER_BRIDGE_ENABLED=false` until fresh credentials are issued under a new approval.

## 6. Terminal no-work fence (separate release, not executed)

Closes one stalled Studio image job as having no recorded queue work, and blocks any later one.

- **Pull requests:** `boundcorp/django-ergo` #465 and `boundcorp/ergo-bots` #456. They merge before
  `ergo-bots` #459.
- **Criterion (A0, `a0-2026-12-09`):** exactly one retained queue binding per intent, matching
  project, episode, intent id and fingerprint. It replaces the earlier "no binding" rule, which no
  admitted job could meet.
- **Label:** `no_queue_work_recorded_and_blocked`. It is about the receiver's records, not about
  any provider.
- **CI gate (2026-12-09):** the private `ergo-bots` `Studio fence` run at the exact two commits is
  the required evidence. Public CI here does not run the closure suites.
- **Release, rollback and restore:** [fence runbook](studio-no-work-fence-rollout.md). Roll back
  code only; keep the migrations, records and triggers.
