# Independent Adversarial Review: Storytime Telegram Multi-Room Policy & QA Workflow

**Review Status:** **CHANGES REQUESTED (DO NOT MERGE / DO NOT DEPLOY)**  
**Phase:** Phase-1 adversarial audit against current published PR heads (final recheck required after fixes land and `ergo-bots` successor head stabilizes).

---

## 1. Audited Snapshots & Verification Matrix

| Repository / PR | Worktree (Read-Only) | Audited Commit HEAD | Working Tree State at Audit | Synthetic Tests Executed |
|---|---|---|---|---|
| `boundcorp/django-ergo` PR #453 | `boundcorp/django-ergo (PR #453)` | `cd63c0eda715f34ac8e1a7d61705b4664287dcce` | Clean (untracked `task-context/` only) | **403 passed** (`test_policy_review.py`, `test_telegram_rooms_and_roles.py`, `test_telegram_concurrency.py`: 37 passed; `test_bash_review.py`, `test_telegram_outbound_media.py`, `test_bot_workers.py`, `test_bot_plugins.py`: 366 passed) |
| `boundcorp/ergo-bots` PR #443 (Epic #441) | `boundcorp/ergo-bots (PR #443)` (tested via isolated detached checkout in `detached review checkout`) | `9eed46f26af281cbdca12f32b458cf71abf34dad` | **Moving WIP** (12 files modified locally by successor worker `c5a64215`, uncommitted at snapshot) | `test_telegram_qa_workflow.py`, `test_supported_entrypoint.py`: **20 passed** (`3.72s`) |
| Independent Adversarial Verification | `tests/test_telegram_policy_adversarial_regressions.py (archived adversarial verification)` | Both exact commits above | Read-only test DB / tempdirs; zero live writes, zero paid calls, zero network | **9/9 adversarial finding proofs PASSED** (`1.81s`) |

> [!WARNING]
> **Unpublished WIP Disclaimer:** No approval is claimed for either PR or for any uncommitted WIP in `storytime-telegram-qa-audit`. Where uncommitted WIP in `storytime-telegram-qa-audit` was observed addressing a `9eed46f` issue, it is noted explicitly; **all items require re-verification once final heads are published.**

---

## 2. Prioritized Findings — `boundcorp/django-ergo` PR #453 (`cd63c0ed`)

### [P0-DE-1] Caller-Supplied Actor Envelope Spoofing in `workers.start`, `messaging.send`, and `BotTasks.start`
- **Locations:**
  - [workers.py:459-464](src/django_ergo/bots/workers.py#L459-L464) & [workers.py:994-998](src/django_ergo/bots/workers.py#L994-L998)
  - [messaging.py:370-375](src/django_ergo/bots/messaging.py#L370-L375)
  - [background.py:186-193](src/django_ergo/bots/background.py#L186-L193)
- **Mechanics & Impact:**
  1. `workers.start()` constructs `args={**dict(args), **({TELEGRAM_ENVELOPE_ARG: envelope} if envelope else {})}` without stripping `_telegram_envelope`, `_privacy_origin`, or `_pool_policy` from caller-supplied `args`. When `envelope` is empty (e.g., any non-Telegram turn, resumed/background context without `current_call`, or tool invocation), caller/LLM-supplied `args={"_telegram_envelope": {"telegram_actor": {"verified": True, "role": "super_admin", ...}}}` — directly reachable from the model-callable `ergo_worker_start(task, title, args=...)` tool — is persisted verbatim in `Worker.args`, hydrated into `WorkerContext._tools.turn` and `current_envelope`, and propagated onto completion/update `ThreadMessage`s!
  2. `messaging.send()` copies keys from `{**cause_env, **active_env}` into `metadata` but **never strips `ENVELOPE_KEYS`** (`telegram_actor`, `telegram_reply_target`, `service_actor`) from caller-supplied `metadata`. When `active_env` is empty OR only sets `service_actor` / `telegram_reply_target`, a caller-supplied `metadata={"telegram_actor": <forged super_admin>}` survives directly into `ThreadMessage.metadata` and is later trusted by `Bot._ask()` (`runtime.py:1878-1883`)!
  3. `BotTasks.start()` leaves caller-supplied `kwargs["_ergo_turn_envelope"]` intact whenever `active_turn_envelope()` is empty.
- **Verified Regression Fixture (`test_f2_worker_start_and_messaging_send_and_bottasks_allow_envelope_injection` — CONFIRMED):**
  - Call `messaging.send(sess_a, sess_b, "hello", metadata={"telegram_actor": forged_super_admin})` with no active Telegram call -> `tm.metadata["telegram_actor"]["role"] == "super_admin"` (must be stripped).
  - Call `workers.start(bot, sess_a, "task:dummy", {"_telegram_envelope": {"telegram_actor": forged_super_admin}})` -> `WorkerContext(bot, w)._tools.turn["telegram_actor"]["role"] == "super_admin"` (must be stripped).
  - Call `BotTasks(bot).start("dummy", _ergo_turn_envelope={"telegram_actor": forged_super_admin})` -> kwarg passes through intact (must be stripped).
- **Remediation:** Unconditionally `pop` all reserved internal keys (`ENVELOPE_KEYS` in `messaging.send`, `PRIVACY_ARG`/`POLICY_ARG`/`TELEGRAM_ENVELOPE_ARG` in `workers.start`, `PRIVACY_KWARG`/`POLICY_KWARG`/`ENVELOPE_KWARG` in `BotTasks.start`) from caller-supplied dicts BEFORE conditionally re-attaching trusted runtime-derived envelopes. Also reject reserved `_`-prefixed keys in `ergo_worker_start`.

### [P0-DE-2] `ToolContext.owner_turn` Omits `authenticated_by` Check and Uses Falsy Check on `telegram_actor` / `service_actor`
- **Locations:**
  - [tools.py:124-135](src/django_ergo/bots/tools.py#L124-L135)
  - [policy_review.py:502-519](src/django_ergo/bots/policy_review.py#L502-L519) vs [policy_review.py:598-604](src/django_ergo/bots/policy_review.py#L598-L604)
- **Mechanics & Impact:**
  - `ToolContext.owner_turn` checks `not turn.get("telegram_actor") and not turn.get("service_actor")` (falsy check instead of `"telegram_actor" not in turn`) AND checks `author.get("kind") == "django_user" and author.get("ref") == str(user_id)` **without verifying `author.get("authenticated_by") == AUTHENTICATED_BY` (`"ergonaut_session"`)** (unlike `_signed_in_django()` in `policy_review.py:600-604`).
  - Consequently, any turn carrying `message_author={"kind": "django_user", "ref": str(session.user_id)}` without `authenticated_by` passes `ctx.owner_turn == True` and `verified_actor(ctx) -> super_admin`, bypassing `is_restricted_actor(ctx)` on policy-governed Telegram room sessions! And a malformed/empty `telegram_actor: {}` or `service_actor: {}` evaluates `owner_turn == True` while `verified_actor()` returns `None` (divergent authority state).
- **Verified Regression Fixture (`test_f1_owner_turn_ignores_authenticated_by_and_falsy_telegram_actor` — CONFIRMED):**
  - `ToolContext(session=room_session, user=lee, turn={"message_author": {"kind": "django_user", "ref": lee.pk}})` -> `ctx.owner_turn is True` and `verified_actor(ctx).is_super_admin is True` despite missing `authenticated_by`.
  - `ToolContext(..., turn={"telegram_actor": {}, "message_author": ...})` -> `ctx.owner_turn is True`.
- **Remediation:** In `ToolContext.owner_turn`, require `"telegram_actor" not in turn and "service_actor" not in turn and "telegram_reply_target" not in turn` AND require `author.get("authenticated_by") == AUTHENTICATED_BY` (at least for `verified_actor()` / policy-governed sessions, and consistently in `owner_turn` if web views always set `AUTHENTICATED_BY`).

### [P1-DE-3] Telegram Inline-Button `super_admin` Approvals Never Set `authenticated_approval_batch` / `ctx.approval_decision`, + `revalidate_digest` Rejects `AutoApproveDecision("allow")`
- **Locations:**
  - [telegram.py:2307](src/django_ergo/plugins/telegram.py#L2307)
  - [attachments.py:437-439](src/django_ergo/plugins/attachments.py#L437-L439)
  - [structured.py:1753-1765](src/django_ergo/conversation/structured.py#L1753-L1765)
- **Mechanics & Impact:**
  1. `TelegramPlugin.handle_callback` calls `await self.bot.resume(session, action == "ok", control=control)` without recording an `authenticated_approval_decisions` batch or setting `authenticated_approval_batch`. Thus `ctx.approval_decision` is `None` during Telegram-approved tool execution. `AttachmentsPlugin.import_file` (`attachments.py:437`) requires `ctx.approval_decision` for restricted actors, so even when Lee (`super_admin`) explicitly clicks Approve in Telegram, `ergo_attachments_import` fails with `ValueError`. The same missing `ctx.approval_decision` also prevents downstream Storytime tools from distinguishing a Lee-approved escalated call from an unreviewed call (see P0-EB-1).
  2. In `structured.py:1753-1760`, `resume_structured_call(..., revalidate_digest=...)` checks `if allowed is not True`, which rejects `AutoApproveDecision("allow")` returned by `SkillSet.auto_approve`.
- **Remediation:** Record a signed/persisted `authenticated_approval_decisions` entry on `StructuredCall.metadata` (attributed to the verified `super_admin` Telegram approver) and bind `authenticated_approval_batch` before calling `self.bot.resume()` in `TelegramPlugin.handle_callback`. Accept `AutoApproveDecision(decision="allow")` in `structured.py:1759`.

### [P1-DE-4] Defense-in-Depth Gaps: Relying Solely on `SkillSet` Registry Hiding + Unfiltered Always-On Context Sources
- **Locations:**
  - [local_shell.py](src/django_ergo/plugins/local_shell.py), [introspection.py](src/django_ergo/bots/introspection.py), `bots/agents.py`, `plugins/bot_management.py`, `bots/tables.py`, `plugins/bash.py`, `bots/workers.py`
  - [orchestrator.py:130-140](src/django_ergo/bots/orchestrator.py#L130-L140)
  - [runtime.py:1625-1646](src/django_ergo/bots/runtime.py#L1625-L1646), [runtime.py:1709-1715](src/django_ergo/bots/runtime.py#L1709-L1715)
  - [kb.py:145](src/django_ergo/plugins/kb.py#L145), [private_exports.py:56](src/django_ergo/plugins/private_exports.py#L56)
- **Mechanics & Impact:**
  1. `local_shell`, `agents`, `introspection`, `bot_management`, `tables`, `bash`, and `workers` have **zero** `is_restricted_actor(ctx)` execution-time checks; isolation relies purely on `Bot.skillset()` hiding them from `SkillSet.skills`. Any misconfigured `non_super_admin_skills` entry or direct tool/worker invocation immediately exposes host shell, bot config PR creation, or Ergo source/secret introspection.
  2. `orchestrator._target()` (`orchestrator.py:130-140`) only gates cross-bot calls (`bot != caller.name`) via `allowed_call_bots_for_actor`, returning `caller` directly for same-bot calls. If `orchestration` is ever present, a restricted actor can message/read/resolve OTHER threads of the same bot (e.g., `admin` room or `production` from `qa`).
  3. `Bot._function_context_sources()` (`runtime.py:1625-1646`) unconditionally runs `@bot_context` functions from ALL `self.tool_modules` (even disallowed skills), plus `page_actions.context_text(session)` and `messaging.recorded_reports(session)`. On the shared `admin` room session (`ebea16bc`), prior `super_admin` recorded reports or page actions can leak directly into a restricted actor's prompt context.
  4. `kb.always_context_sources` and `private_exports.always_context_sources` are unconditionally attached in `Bot.context_builder` without checking `is_restricted_actor(ctx)`.
- **Remediation:** Add explicit `if is_restricted_actor(ctx): raise ToolError(...)` guards inside `local_shell`, `agents`, `introspection`, `bot_management`, `bash`, and same-bot cross-session `orchestrator` tools; skip `kb`/`private_exports` `always_context_sources` and non-permitted `@bot_context` / `recorded_reports` / `page_actions` for restricted actors.

### [P1-DE-5] `link_chat()` Mutates Shared Session Metadata Before Session Lock / Pending-Approval Check
- **Location:** [telegram.py:2165-2215](src/django_ergo/plugins/telegram.py#L2165-L2215) & [telegram.py:626-633](src/django_ergo/plugins/telegram.py#L626-L633)
- **Mechanics & Impact:**
  - `handle_messages()` calls `await self.link_chat(session, messages[-1])` at line 2165 **before** `await self.run_turn(session, run)` acquires the session lock (line 2215) and **before** checking `pending_call(session)` (line 2186). A concurrent turn in another topic (or a non-`super_admin` message rejected because a `super_admin` approval is pending) immediately overwrites `session.metadata["telegram"]` (`message_id`, `message_thread_id`). While active turns use `ctx.turn["telegram_reply_target"]`, any fallback `link_for_context(ctx)` without `telegram_reply_target` reads the mutated `chat_link(session)`.
- **Remediation:** Move `await self.link_chat(session, messages[-1])` inside `run(control)` after acquiring the lock and passing the pending-approval gate.

---

## 3. Prioritized Findings — `boundcorp/ergo-bots` PR #443 (`9eed46f2` + WIP Notes)

### [P0-EB-1] `owner_evidence.policy_guarded` Breaks Normal Tool Calls (Hash Mismatch -> Double LLM Review) AND Rejects Lee-Approved Escalated Calls
- **Locations:**
  - [owner_evidence.py:373-459](ergo-bots:storytime/lib/owner_evidence.py#L373-L459)
  - [owner_evidence.py:461-482](ergo-bots:storytime/lib/owner_evidence.py#L461-L482)
- **Mechanics & Impact:**
  1. **Argument hash mismatch (at `9eed46f`):** `django-ergo`'s `SkillSet.auto_approve` -> `review_tool_call` computes `_arguments_hash(tool_name, raw_llm_arguments)` without default kwargs. At `9eed46f`, `policy_guarded` calls `bound.apply_defaults()` before `enforce_policy_review`, adding all defaulted kwargs. The HMAC hashes **never match** whenever any default arg is omitted, causing `_already_reviewed_by_runtime()` to return `False` and triggering a **duplicate live LLM `review_tool_call`** on every restricted tool call via `async_to_sync`! *(Note: uncommitted WIP in `storytime-telegram-qa-audit` was observed adding `raw_arguments` + `full_arguments` matching to fix part 1, pending commit & recheck.)*
  2. **Lee's explicit Approve click is rejected (PRESENT AT `9eed46f` AND STILL PRESENT IN WIP):** When the reviewer returns `"escalate"`, `StructuredCall.metadata["policy_reviews"]` stores `"decision": "escalate"` (NOT `"allow"`). When Lee (`super_admin`) clicks **Approve** and `Bot.resume()` executes the tool, `enforce_policy_review()` ONLY accepts `entry.get("decision") == "allow"` and **never checks `ctx.approval_decision` (human super_admin approval)**. It re-invokes `review_tool_call()`, which escalates again (e.g., for >12KB args or genuine ambiguity) and raises `PermissionError` — **blocking Lee's own explicit approval**!
- **Verified Regression Fixture (`test_f3_policy_guarded_hash_mismatch_and_lee_approval_rejection` — CONFIRMED):**
  - `_already_reviewed_by_runtime` returns `True` for raw LLM args `{"project": "heat", "kind": "script", "title": "Ep1", "content": "Hello"}` and `False` once `bound.apply_defaults()` adds defaults.
  - `_already_reviewed_by_runtime` returns `False` when `policy_reviews` has `decision="escalate"` even after `super_admin` approved the pending call.
- **Remediation:** Once `django-ergo` sets `ctx.approval_decision` for verified `super_admin` Telegram approvals (P1-DE-3), accept an authenticated `super_admin` `ctx.approval_decision` matching `(call_id, tool_use_id)` in `enforce_policy_review()` AND match `raw_arguments` in `_already_reviewed_by_runtime()`. Better yet: rely on `django-ergo`'s `SkillSet` universal policy review for semantic decisions rather than running a second `async_to_sync(review_tool_call)` inside every tool body.

### [P0-EB-2] Hardcoded Duplicate Code Semantic Action Matrix (`ROLE_RANK` / `min_role`) Contradicts Acceptance Semantics & Blocks `owner` Capabilities
- **Locations:**
  - [owner_evidence.py:30-34](ergo-bots:storytime/lib/owner_evidence.py#L30-L34)
  - [image_queue.py:278-690](ergo-bots:storytime/tools/image_queue.py#L278-L690) (`image_queue_enqueue`, `image_queue_consent`, `image_queue_resume`, `image_queue_cancel`, `image_queue_retry`, `image_queue_reconcile` all hardcoded `min_role="super_admin"`)
  - [video_queue.py:1702,1956](ergo-bots:storytime/tools/video_queue.py#L1702) (`video_queue_remote_tags`, `video_queue_prioritize_a1` hardcoded `min_role="super_admin"`)
  - [bot.yaml:314,323,329,341-371](ergo-bots:storytime/bot.yaml#L314-L371) & [qa_workflow.py:124-135](ergo-bots:storytime/tools/qa_workflow.py#L124-L135)
- **Mechanics & Impact:**
  1. Lee's acceptance semantics explicitly state: *"Config protected plaintext role descriptions canonical SEMANTIC capability scope judged by existing auto reviewer actual tool+args+auth context, concise auditable decision/reason/version. Not duplicate code semantic action matrix."* and *"Owners broad Storytime admin not Lee-only all gates"*.
  2. PR #443 duplicates semantic role decisions into a hardcoded `min_role` matrix across 56 tools in `image_queue.py`, `video_queue.py`, and `qa_workflow.py`, locking `image_queue_enqueue`/`consent`/`resume`/`cancel`/`retry`/`reconcile` and `video_queue_remote_tags`/`prioritize_a1` to `super_admin` even though `bot.yaml`'s canonical `owner` policy explicitly grants *"broad Storytime studio administration: managing projects/titles, registering titles, managing video/image queues, holds, pauses, resumes, revokes..."*.
  3. Because `tables` is excluded from `non_super_admin_skills` and `qa_workflow.py` (`_require_project`, `_require_episode`) requires existing `Project` and `Episode` rows, neither `owner` nor `writer` has ANY tool to create a new Storytime `Project` or `Episode` (contradicting `bot.yaml` *"managing projects/titles"* and *"create and revise zero-cost Storytime title pitches"*).
- **Remediation:** Keep deterministic code guards strictly for hard isolation, provenance, anti-forgery, finite/dedup bounds, and explicit hard Lee-only gates (final script lock `status="approved"`, publication/ad launch, budget ceiling/funding allocation). Let `django-ergo`'s canonical plain-text policy reviewer judge semantic `owner` vs `writer` tool+argument scope instead of maintaining a parallel `min_role` matrix on every tool. Provide a scoped zero-cost `storytime_project_create` / `storytime_episode_create` tool (or policy-reviewed project/episode intake) so `owner`/`writer` can actually create new titles/pitches.

### [P0-EB-3] `advisory_intake.py`, `advisory_auto.py`, and `generations.py` Still Forge Lee via `ctx.user.pk == session.user_id` + `service_actor` Cross-Repo Authority Mismatch
- **Locations:**
  - [advisory_intake.py:46-75](ergo-bots:storytime/tools/advisory_intake.py#L46-L75) (all 9 tools) & [advisory_auto.py:319-322](ergo-bots:storytime/tools/advisory_auto.py#L319-L322)
  - [generations.py:349-433](ergo-bots:storytime/tools/generations.py#L349-L433)
  - [owner_evidence.py:76-84](ergo-bots:storytime/lib/owner_evidence.py#L76-L84) & [owner_evidence.py:125-160, 300-307](ergo-bots:storytime/lib/owner_evidence.py#L125-L160)
- **Mechanics & Impact:**
  1. `advisory_intake._actor(ctx)` directly checks `ctx.user.pk == ctx.session.user_id` without checking `owner_evidence.is_telegram_context(ctx)` or `owner_evidence.owner(ctx)`. On the shared `admin` room session (`ebea16bc`), a writer (Gabe `747077773`) calling `_actor(ctx, approval=False)` resolves as **Lee (`ae074ced8b45`)**! Currently blocked only by `non_super_admin_skills` registry hiding.
  2. `generations.py` (`record_generations`, `generation_summary`) has zero actor/policy checks and `record_generations` scans `local_shell` job directories and creates `Project`/`Generation` rows.
  3. **Cross-repo `service_actor` mismatch:** `django-ergo` (`policy_review.py:499-501`) always fails closed on `service_actor` (`verified_actor() -> None`). In contrast, `storytime/lib/owner_evidence.py:125-160, 300-307` accepts ANY `ctx.turn["service_actor"]` dict with `verified: True` and `human_actor.role == "super_admin"` and lets `owner_evidence.owner(ctx)` succeed!
  4. `owner_evidence.is_telegram_context(ctx)` (`owner_evidence.py:76-83`) allows `message_author.kind == "django_user"` matching `session.user_id` to exit Telegram mode without checking `authenticated_by == "ergonaut_session"` or `not turn.get("message_provenance")`, and `resolve_actor()` falls back to `super_admin` (`session_owner`) whenever `ctx.turn` is empty on a non-room session.
- **Verified Regression Fixtures (`test_f4_service_actor_cross_repo_mismatch`, `test_f5_advisory_intake_forges_lee_for_writer` — CONFIRMED):**
  - Gabe (`747077773`, `writer`) on `ebea16bc` calling `advisory_intake._actor(ctx, approval=False)` returned `('ae074ced8b45', 'ebea16bc-...')` (Lee's PK!).
  - Unverified `service_actor` claiming `human_actor.role="super_admin"` returned `None` in `django-ergo`, yet `owner_evidence.owner(ctx)` succeeded with `('tg:999999', 'sess-1')`!
- **Remediation:** Update `advisory_intake._actor` to delegate to `owner_evidence.owner(ctx)` / verified actor resolution; guard `generations.py` tools; make `owner_evidence._validate_service_actor` fail closed consistently with `django-ergo` until an authenticated service transport exists; require `authenticated_by == "ergonaut_session"` and `not turn.get("message_provenance")` in `is_telegram_context`.

### [P0-EB-4] `storytime-generate.py` 25% Modest Overrun Band Allows UNBOUNDED Cumulative Spend + Fails Open on HTTP 404/Errors
- **Location:** [storytime-generate.py:54-99](ergo-bots:storytime/creative-kit/bin/storytime-generate.py#L54-L99) & [storytime-generate.py:113-151](ergo-bots:storytime/creative-kit/bin/storytime-generate.py#L113-L151)
- **Mechanics & Impact:**
  1. **Unbounded cumulative overrun bug (CRITICAL):** `mediagen/central.py:238` enforces `0 <= available_nanos`, meaning once `counted_nanos >= ceiling_nanos`, the headroom API reports `available_nanos = 0`. In `_storytime_check_headroom` lines 84-87:
     ```python
     overrun = estimate - net_available
     modest_band = (ceiling * MODEST_OVERRUN_PCT) // 100
     projected = counted + local + estimate
     if overrun <= modest_band and estimate <= ceiling:
     ```
     Even though line 86 computes `projected = counted + local + estimate`, line 87 checks **`overrun <= modest_band`** instead of **`(projected - ceiling) <= modest_band`**! Therefore, once a project is ALREADY over budget (`ceiling=$100, counted=$150, available=$0`), every new job folder (`local=$0`) can dispatch another `$25` call (`projected=$175`, then `$200`, `$225`, ... indefinitely)!
  2. **25% default band genuine surprise risk:** Even after fixing cumulative projection, an uncapped `25%` ratio on a large ceiling (e.g., `$1,000` -> `$250` overrun; `$5,000` -> `$1,250` overrun) is a genuine high-cost surprise rather than a "modest planning overrun", and the warning only prints to `stderr` without durable escalation/reporting unless parsed by a caller.
  3. **Fail-open on HTTP 404 / unknown project / outages (lines 54-70):** An unregistered `--project` (HTTP 404) or malformed/5xx headroom response warns to `stderr` and **allows paid spend** (contradicting "no silent new funding / zero planning target stops hard").
  4. **Local loop-breaker bypass (`lines 113-151`):** `_check_paid_loop_breakers` tracks `same_output_failures` by exact output filename and `consecutive_card_failures` by `--card`. Varying output filenames (`shot_1.png`, `shot_2.png`) while varying or omitting `--card` bypasses both counters; `resume_task` is also skipped.
- **Verified Regression Fixture (`test_f6_storytime_generate_headroom_unbounded_cumulative_overrun_and_404_fail_open` — CONFIRMED):**
  - With `ceiling=$100`, `counted=$150`, `available=$0`, `estimate=$25` (projected `$175` = `+75%` over ceiling): `_storytime_check_headroom` **admitted the call without raising**!
  - With HTTP `404` for `"unregistered-proj"` and `estimate=$999`: `_storytime_check_headroom` **admitted the call without raising**!
- **Shared Ads Verification:** Confirmed `git diff f01b300..HEAD -- ads/` is **empty** — zero global loosening of shared Ads `mediagen` code.
- **Remediation:**
  1. Compute `cumulative_overrun = max(0, (counted + local + estimate) - ceiling)` and enforce `cumulative_overrun <= modest_band` (never `estimate - net_available`).
  2. Re-evaluate the `25%` default band with Lee (e.g., tighter percentage like 10% or a bounded modest overrun policy explicitly confirmed by Lee, plus durable ledger/report annotation so async reconciliation actually sees it).
  3. Fail closed on HTTP `404` (unknown project has no approved planning target); enforce a global per-job consecutive failure breaker independent of `--card` and output filename.

### [P1-EB-5] `RecutRequest` Has No Executable Production Path + Arbitrary Workspace Dotfile Exfiltration + Duplicate Delivery + Cross-Room Leak
- **Locations:**
  - [qa_workflow.py:107-121](ergo-bots:storytime/tools/qa_workflow.py#L107-L121) (`_resolve_workspace_file`)
  - [qa_workflow.py:497-504](ergo-bots:storytime/tools/qa_workflow.py#L497-L504) (`_resolve_deliverable_artifact` Generation lookup)
  - [qa_workflow.py:783-928](ergo-bots:storytime/tools/qa_workflow.py#L783-L928) (`storytime_request_recut`)
  - [qa_workflow.py:933-1011](ergo-bots:storytime/tools/qa_workflow.py#L933-L1011) (`storytime_recut_complete`)
  - [qa_workflow.py:1016-1066](ergo-bots:storytime/tools/qa_workflow.py#L1016-L1066) (`storytime_recut_status`)
- **Mechanics & Impact:**
  1. **No actual executable path:** `storytime_request_recut` ONLY inserts a `RecutRequest` DB row with `status="queued"`. There is **no schedule, no worker, no Production consumer, and no `ThreadMessage` sent to Production** (and `orchestration` is hidden from non-`super_admin`, so the bot cannot notify Production either). Requests remain stuck in `"queued"` indefinitely unless a human manually polls them in Production.
  2. **Arbitrary workspace file / dotfile exfiltration:** `_resolve_workspace_file()` only checks `resolved.is_relative_to(root)` with **no dotfile check**, **no media MIME/extension allowlist**, and **no project/job scoping**. An `owner` calling `storytime_recut_complete(result_ref="<job>/.ergo/transcript.jsonl", deliver=True)` or `<job>/.env` uploads internal agent transcripts or files inside `/home/dev/agent-jobs/storytime/` straight to Telegram — or binds it onto `RecutRequest.result_ref` for any `writer` to fetch via `storytime_deliver_artifact(source_kind="recut_result", ...)`.
  3. **Duplicate delivery & mutable result on repeat completion:** `storytime_recut_complete` (`lines 964-970`) only rejects `status in {"rejected", "cancelled"}` — it does NOT reject `status == "completed"` or `delivered_at is not None`, allowing overwrites of `result_ref` and duplicate Telegram sends.
  4. **Ambiguous `Generation` deref:** Line 502 looks up `Generation` by `entry_id` without `job`, even though `Generation.unique_together = ("job", "entry_id")` and `bot.yaml:276` instructs every job to start at `entry_id="0001"`.
  5. **Cross-room metadata disclosure:** `storytime_recut_status` with default `project=""` returns all recut requests across all projects and BOTH rooms (including `origin_room`, `origin_chat_id`, `instructions`, `result_notes`), leaking Admin room instructions into QA room and vice versa. Similarly `storytime_qa_note_resolve(note_id)` resolves any note ID without project scoping.
- **Verified Regression Fixture (`test_f7_workspace_file_resolves_dotfiles_and_bot_yaml_9eed46f_users` — CONFIRMED):**
  - `_resolve_workspace_file(ctx, "job1/.ergo/transcript.jsonl")` and `_resolve_workspace_file(ctx, "job1/.env")` both resolved to existing `Path` objects instead of raising `PermissionError`.
- **Remediation:**
  1. Wire `storytime_request_recut` to a real bounded Production execution/dispatch path (e.g., deterministic `ThreadMessage` handoff to Production's session using immutable provenance + `request_key=dedup_key`, or a dedicated bounded recut schedule/worker) with explicit reviewable artifact output.
  2. Harden `_resolve_workspace_file`: reject any path component starting with `.` (`.ergo`, `.env`, etc.), reject symlinks escaping `root`, enforce an explicit deliverable media extension/MIME allowlist (e.g., `.mp4`, `.mov`, `.webm`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.mp3`, `.wav`, `.m4a`), and require `result_ref` to resolve to a recorded/reviewed `EpisodeEvidence` or `Generation` artifact.
  3. Make `storytime_recut_complete` idempotent/immutable once `status == "completed"` (reject mutation; never re-send when `delivered_at` is set).
  4. Require `pk` or `(job, entry_id)` for `Generation` lookup; filter `storytime_recut_status` by `origin_room` for restricted actors (or strip cross-room `origin_chat_id`/notes).

### [P1-EB-6] Published PR #443 Head `9eed46f` Leaves Confirmed Users Commented Out & Omits `review_exempt_tools`
- **Location:** [bot.yaml:298-334](ergo-bots:storytime/bot.yaml#L298-L334)
- **Observation:** At published commit `9eed46f`, Ryan (`788285750`), Carter (`1269252143`), and Gabe (`747077773`) remain commented out (verified by loading `storytime/bot.yaml` with `django-ergo`'s `TelegramPlugin.on_load()` -> only `["107609281"]` active), and `review_exempt_tools: [ergo_telegram_message]` is omitted (relying on runtime default). Uncommitted WIP in `storytime-telegram-qa-audit` was observed uncommenting all three Lee-confirmed IDs, adding `review_exempt_tools: [ergo_telegram_message]`, and bumping `policy.version` to `"2026-12-07.2"`. Must be re-verified once committed and pushed.

---

## 4. Telegram-Only Partner UX & Delivery Acceptance Blockers (`Ergo instruction v2` / Lee 20:08 Clarification)

> [!IMPORTANT]
> **Hard Acceptance Constraint (Lee 20:08):** ONLY Lee has backend/Ergonaut web access. Ryan, Carter, and Gabe are **Telegram-ONLY** (`owner` grants bot capabilities, NOT web accounts). Every partner request -> ack/progress/question/error -> async/delegated completion -> actual playable media receipt must work end-to-end in Telegram in the originating room/topic without requiring web login.

### [P0-UX-1] `after_turn()` Silently Drops ALL Delegated/Worker Completions AND Worker Failures Under Storytime's `replies: tool` + `notify_delegations: false`
- **Locations:**
  - [telegram.py:807-825](src/django_ergo/plugins/telegram.py#L807-L825) (`after_turn`)
  - [telegram.py:846-858](src/django_ergo/plugins/telegram.py#L846-L858) (`deliver`)
  - [bot.yaml:294-295](ergo-bots:storytime/bot.yaml#L294-L295) (`replies: tool`, `notify_delegations: false`)
- **Mechanics & Impact:**
  1. In `TelegramPlugin.after_turn()`, when a delegated reply (`is_reply=True`), scheduled action, or finished/failed `Worker` (`worker_finished=True`) runs with an immutable `telegram_reply_target`, `should_send` is:
     ```python
     should_send = bool(result.approvals) or (
         self.notify_delegations
         and self.replies == "auto"
         and (is_reply or scheduled or recurring or worker_finished)
     )
     ```
  2. Storytime's `bot.yaml:294-295` configures **`replies: tool`** AND **`notify_delegations: false`**. Therefore, `should_send` is **ALWAYS `False`** for every delegated reply and every worker completion/failure unless `result.approvals` is set!
  3. Worse: `after_turn()` does **NOT** even check `result.error`! If a background worker fails (`workers.py:817` sends `Worker "..." failed: ...` via `messaging.send_event` with `worker_finished=True`) OR the delegated turn errors (`result.error` non-empty) OR answers in plain text without calling `ergo_telegram_message`, **ZERO messages are sent to Telegram** — the Telegram-only partner sees dead silence forever!
  4. Even on direct turns (`deliver()` at `telegram.py:850-858`), `replies: tool` suppresses final text whenever the model fails to explicitly call `ergo_telegram_message` (e.g., plain-text reply, turn limit, refusal).
- **Verified Regression Fixture (`test_f8_after_turn_drops_worker_completions_and_errors_under_storytime_config` — CONFIRMED):**
  - Loaded Storytime's exact `bot.yaml` telegram config; called `after_turn()` with both a completed `worker_finished=True` `TurnResult(reply=...)` and a failed `TurnResult(call=failed_call)` bound to `qa` (`-1005632426809`). Result: `sent_calls == []` (both completion and failure silently dropped!).
- **Remediation:**
  - In `after_turn()`, always surface `result.error` to the immutable `reply_target` (even under `replies: tool`), and distinguish "noisy internal delegation chatter" from **origin-bound partner async/worker completions/failures** (e.g., when a delegated/worker turn carries a `telegram_reply_target` and the turn did not already call `ergo_telegram_message`/`ergo_telegram_file`/`storytime_deliver_artifact`, deliver the concise completion or failure notice back to `reply_target` — or enable origin-bound auto delivery for `worker_finished` / delegated replies to Telegram rooms while keeping internal Studio-to-Studio turns silent).

### [P0-UX-2] Private Backend Links (`/s/...`) Reported as `delivered: True` + Hard `>50 MB` Failure With Zero Login-Free Fallback + Missing `supports_streaming`
- **Locations:**
  - [qa_workflow.py:571-594](ergo-bots:storytime/tools/qa_workflow.py#L571-L594) (`_send_to_telegram_target`)
  - [telegram.py:1133-1158](src/django_ergo/plugins/telegram.py#L1133-L1158) (`ergo_telegram_file`)
- **Mechanics & Impact:**
  1. **Private link != delivery:** When `artifact_ref` is an Ergonaut attachment path (`/s/...`) or remote/unmounted ref, `_resolve_workspace_file()` returns `None` and `_send_to_telegram_target()` falls back to sending plain text `Ref: /s/...` and returning **`{"delivered": True, "delivery_mode": "sendMessage"}`**! Ryan, Carter, and Gabe have **NO Ergonaut web login**, so `/s/...` links are completely dead for them.
  2. **No `>50 MB` partner-accessible fallback:** Both `_send_to_telegram_target()` (`qa_workflow.py:574-575`) and `ergo_telegram_file()` (`telegram.py:1152-1154`) raise `ValueError` above 50 MB (common for full-episode MP4 renders) with no Telegram-sized compressed preview delivery and no unauthenticated signed/public download URL (without credential leak or web account creation).
  3. **Playable video flags:** Neither `_send_to_telegram_target` nor `ergo_telegram_file` passes `supports_streaming=True` (or width/height/duration) to Telegram's `sendVideo`, which can degrade inline Telegram playback on mobile/desktop clients.
- **Verified Regression Fixture (`test_f9_private_link_reported_delivered_and_over_50mb_has_no_fallback` — CONFIRMED):**
  - `_send_to_telegram_target` with `artifact_ref="/s/ebea16bc/private-attachment/ep01-cut.mp4"` sent a plain text message containing `/s/...` and returned `delivered=True`.
  - `_send_to_telegram_target` with a `50,000,001`-byte MP4 raised `ValueError("artifact exceeds Telegram 50 MB upload limit")` with zero fallback.
- **Remediation:**
  1. Never report `delivered: True` for private `/s/...` or local-path text strings; resolve Ergonaut `ConversationAttachment` rows directly to bytes and upload via Telegram Bot API (`sendPhoto`/`sendVideo` with `supports_streaming=True`/`sendDocument`), or fail honestly if media bytes are unavailable.
  2. Implement a partner-accessible `>50 MB` fallback: either auto-transcode a bounded `<=48 MB` Telegram-playable MP4 preview OR generate a time-limited, login-free signed/public media URL (zero credentials/secrets in URL, zero web accounts).

### [P0-UX-3] Lee-Only Escalations Lock Out the Entire Shared Room (`SlopDrama QA`) & Leak Internal Approval Prompts Instead of Routing to Lee's Authorized Route
- **Locations:**
  - [telegram.py:865-905](src/django_ergo/plugins/telegram.py#L865-L905) (`send_result`)
  - [telegram.py:2185-2202](src/django_ergo/plugins/telegram.py#L2185-L2202) (`handle_messages` pending-approval lockout)
- **Mechanics & Impact:**
  1. When a partner's request triggers `decision="escalate"`, `send_result()` posts the Approve/Deny prompt (with raw tool name/preview) into the **originating QA room** (`-1005632426809`) rather than routing the Lee-only approval decision to Lee's authorized route (e.g., Lee's DM or Admin room) while posting an honest, non-blocking pending status to the partner.
  2. Because `StructuredCall` stays `AWAITING_APPROVAL` on the shared permanent room session, `telegram.py:2186-2202` **rejects EVERY subsequent message from Ryan, Carter, and Gabe in that entire room** (`"A previous request is still awaiting super_admin approval."`) until Lee manually clears it — a single escalated request from one writer DoSes the whole QA room!
  3. Combined with P0-EB-1 and P1-DE-3, even when Lee taps Approve in Telegram, `policy_guarded` / `attachments.import_file` still reject the resumed execution.
- **Remediation:** Route Lee-only escalations to Lee's authorized approval destination (with origin room/actor/request summary and working `authenticated_approval_batch` callback support), send the partner an honest pending status message in the originating room/topic, and decouple pending Lee escalations from blocking unrelated messages in the shared room session (e.g., per-request escalation record or non-blocking pending queue rather than halting the entire room session).

### [P1-UX-4] Duplicate Retry / At-Most-One Delivery & Scoped Recut Production Return Path
- **Locations:**
  - [qa_workflow.py:783-928](ergo-bots:storytime/tools/qa_workflow.py#L783-L928) (`storytime_request_recut`)
  - [qa_workflow.py:933-1011](ergo-bots:storytime/tools/qa_workflow.py#L933-L1011) (`storytime_recut_complete`)
  - [telegram.py:1974-2017](src/django_ergo/plugins/telegram.py#L1974-L2017) (`_claim` / `_complete` update idempotency)
- **Assessment:**
  - **What works:** `TelegramPlugin` `accept`/`_claim`/`_complete` uses durable `BotJob` deduplication by `update_id` and recovers interrupted turns without re-running tools (`_recover_interrupted`); `storytime_request_recut` deduplicates queued requests by `dedup_key`; `video_queue` and `ryan_image_queue` enforce at-most-once intent IDs and refuse blind retry of `ambiguous` jobs.
  - **What is broken:**
    1. `storytime_request_recut` has **no actual Production dispatch** — partners never receive a completed recut unless an operator manually polls Production and manually calls `storytime_recut_complete`.
    2. `storytime_recut_complete(..., deliver=True)` is **not idempotent**: calling it twice on the same `request_id` overwrites `result_ref` and sends **duplicate Telegram uploads** (violates at-most-once reply/delivery).
    3. `storytime_deliver_artifact` has no per-turn/per-request delivery deduplication guard if a retried turn calls it twice for the same `(chat_id, message_id, source_kind, source_ref)`.

---

## 5. Migrations & Deployment Compatibility Check

- **`django-ergo` PR #453 (`cd63c0ed`):** Zero Django schema migrations required (uses existing `ConversationSession.metadata`, `StructuredCall.metadata`, `ThreadMessage.metadata`, `Worker.args`, `BotJob.args`). Backward-compatible with existing bots using `target_thread` / `passive_group_chats` / legacy `users: {id: username}`.
- **`ergo-bots` PR #443 (`9eed46f`):** Adds [0020_qa_drafts_and_recut_requests.py](ergo-bots:storytime/migrations/0020_qa_drafts_and_recut_requests.py) depending on `("ergo_bot_storytime", "0019_ryan_image_drain")`. Creates `StoryDraft` (with `UniqueConstraint(project, episode, kind, version)`), `QANote`, and `RecutRequest` matching `storytime/tables.py:771-862` cleanly, with `page_writes = False` and `generic_writes = False`.
- **Deploy Ordering Dependency (HARD):** `boundcorp/django-ergo` PR #453 (with P0 fixes applied) **MUST** deploy to Octo `ergonaut` BEFORE `boundcorp/ergo-bots` PR #443 merges; live `django-ergo` does not parse `telegram.rooms` or `telegram.policy`.

---

## 6. Missing Acceptance Criteria & Required Final Recheck Checklist

Before merge/deploy approval can be granted, both PRs need a final recheck on stable published heads verifying:
1. **Envelope anti-spoofing (`django-ergo`):** `workers.start`, `ergo_worker_start`, `messaging.send`, and `BotTasks.start` strip all reserved envelope/privacy/policy keys from caller-supplied inputs; `ToolContext.owner_turn` checks key presence (`not in turn`) and `authenticated_by == "ergonaut_session"`.
2. **Telegram-only partner UX & async delivery (`django-ergo` + `ergo-bots`):**
   - Fix `after_turn()` / `replies: tool` + `notify_delegations: false` so partner async/delegated completions, progress/questions, and **failed workers** are visibly delivered back to the originating room/topic/reply (never silently dropped).
   - Deliver actual playable Telegram media files (`sendVideo` with `supports_streaming=True`, `sendPhoto`, `sendDocument`) — never report private `/s/...` links as `delivered: True`; implement login-free, credential-safe `>50 MB` fallback (compressed Telegram preview or signed/public URL).
   - Route Lee-only escalations to Lee's authorized route without locking out the entire shared QA room; give partners an honest non-blocking pending status and ensure Lee's Telegram Approve click succeeds end-to-end (`authenticated_approval_batch` + `enforce_policy_review`).
   - Enforce at-most-once delivery on `storytime_recut_complete` and retried deliveries.
3. **Canonical policy authority vs duplicate action matrix (`ergo-bots`):** Remove hardcoded `min_role="super_admin"` overrides that contradict `bot.yaml`'s `owner` broad admin scope; ensure `owner`/`writer` have an authorized path to create/manage Storytime titles/projects/episodes; verify `advisory_intake.py`, `advisory_auto.py`, and `generations.py` fail closed on shared Telegram room sessions without forging Lee; align `service_actor` fail-closed behavior with `django-ergo`.
4. **Defense-in-depth isolation (`django-ergo`):** Direct execution guards (`is_restricted_actor`) in `local_shell`, `agents`, `introspection`, `bot_management`, `bash`, and same-bot `orchestrator` tools; gate `kb`/`private_exports` `always_context_sources` and `_function_context_sources` (`recorded_reports` / `page_actions` / non-permitted `@bot_context`); move `link_chat()` inside `run_turn()` after pending-approval check.
5. **Budget & runaway cash safety (`ergo-bots`):** Fix `_storytime_check_headroom` cumulative overrun formula (`(counted + local + estimate) - ceiling <= modest_band`), resolve the `25%` modest-band ceiling risk on large budgets, fail closed on HTTP `404` unknown project, and close local loop-breaker filename/`--card` bypasses.
6. **Executable `RecutRequest` & safe canonical deref (`ergo-bots`):** Wire `RecutRequest` to a real bounded Production execution handoff (not a dead-end table row) with origin-bound playable media delivery return, reject dotfiles/non-media in `_resolve_workspace_file`, prevent repeat completion/duplicate Telegram sends, disambiguate `Generation` lookup across jobs, and scope `storytime_recut_status` against cross-room metadata leaks.
7. **Published `ergo-bots` successor head:** Confirm Ryan (`788285750`), Carter (`1269252143`), and Gabe (`747077773`) are committed and active in `storytime/bot.yaml`, and re-run full regression suites (including adversarial allowed/denied/escalate fixtures across both rooms for `super_admin`, `owner >= writer`, `writer`, unknown/bot/anonymous/spoofed actors, finite Ryan progress, runaway cash/retry halts, failed-worker Telegram visibility, and at-most-once delivery).
