# Subscription launch policy implementation

Base: `119ebf4aecb9eda93fde4df66a5fb67325d123d8`. Branch:
`leewardbound/subscription-pace-launch-policy`. The earlier Gemini-only commit `f2700cc5`
is retained and completed by the successor changes. Scoped epic:
https://github.com/boundcorp/django-ergo/issues/476 (related lifecycle epic #317).
Draft PR: https://github.com/boundcorp/django-ergo/pull/477.
Implementation commit: `2f47c3ee`; initial Gemini scoring commit: `f2700cc5`.
The report/PR linkage is a separate documentation-only completion commit.

## Implemented behavior

- Ordinary launch requests use configured medium capability instead of the native
  manager's Codex default. Explicit/custom capability tiers and manager agent
  restrictions remain binding. A tier and model intersect; conflicting required
  effort refuses instead of downgrading.
- Exceptional explicit GPT selection requires a category and concrete reason.
  User pins additionally resolve an authenticated same-chat owner message;
  message provenance is distinguished from semantic authorization. Recovery
  records continuation of its existing journal and its supplied reason. The
  implementation does not invent a user pin or replace an explicit admitted model.
- Legacy explicit models now pass subscription selection, login health, enabled,
  quota freshness/timing, exhaustion and short-window gates. Internal Orca start
  and dispatch require an admitted owned journal selection. Pre-dispatch recovery
  reruns admission after external task verification; watcher recovery preserves
  its original dispatch. Empty new metadata preserves older request hashes.
- Gemini weekly pace competes normally. Only its applicable Gemini quota group
  participates; unrelated third-party quota does not. When every subscription is
  ahead of weekly pace or above weekly soft caps, the best hard-gate-safe candidate
  remains selectable. Custom routers see only safe candidates under applicable
  soft caps, with the same safe all-over fallback. No paid fallback was added.
- Same-task reuse is exposed on both launch tools using `reuse_worker_id` and the
  original task/workspace/capability/pin arguments. It verifies chat/bot/owner and
  configuration scope, dispatch/task/Run/worktree identity, fresh liveness, and
  local watcher ownership. It supports current full Orca projections and older
  full-output hosts, refuses stale/cross-scope/settled evidence, returns the same
  watcher and starts nothing. New guidance uses the existing instruction protocol.
- Canonical unscoped worktree starts take a bounded PostgreSQL transaction
  admission lock and a durable journal fence. Another key/chat/bot cannot create
  a duplicate writer while an existing journal is active or uncertain; a failed
  watcher is not proof that its external agent stopped. Worktree aliases must
  resolve before admission. Scoped aliases continue generating distinct worktrees.
  This covers Ergo journaled launches, not arbitrary terminal processes or
  unmanaged Orca writers. No active worker is interrupted.
- Receipts record complete capability candidates, guard outcomes, applicable
  windows and freshness, pace explanation, pin provenance, requested/accepted
  launch argv and separate model/billing provenance. Admission failures preserve
  their policy reason and available comparison. Quota extension fields/account
  labels are omitted. An accepted command is not independent model acceptance.
  Runtime model remains unknown except supported observations such as an Omp
  session log; billing verification remains unknown.

## Validation

All provider, Orca and worker-start effects in these tests are fakes. Tests run
serially against the existing isolated test environment, without changing shared
imports or using a live deployment database:

```sh
PYTHONPATH="$PWD/src" /tmp/ergo-fix-venv/bin/python -m pytest -q \
  tests/test_agent_launches.py tests/test_bot_routing.py \
  tests/test_gemini_weekly_guard.py tests/test_subscription_launch_policy.py \
  tests/test_launch_guard_gaps.py tests/test_routing_tiers.py \
  tests/test_browser_subscription_routing.py
```

Final bounded run: **196 passed in 54.88 seconds**. The only warning is the
existing platformdirs `XDG_RUNTIME_DIR` fallback. Ruff lint/format and
`git diff --check` passed on all changed Python files. Repository pre-commit
hooks passed, and configured-exclusion lint/format passed for all 757 tracked
Python files eligible under the repository configuration. The whole repository test suite
and live model/runtime acceptance are not claimed. Existing fixtures that
assumed unmeasured native defaults were updated to supply fresh quota/configuration;
stale-window expectations now enforce refusal or use another eligible subscription.

## Independent review corrections (#477 review: P0 1, P1 4, P2 5)

- The workspace fence releases on a `completed` watcher. A `failed` or
  `cancelled` watcher holds it until read-only Orca evidence (settled dispatch,
  every agent terminal exited or gone) is recorded as `external_release`.
  Fence and lock identity is canonical `id:<worktree>`.
- Bots without `agents.medium` derive medium candidates from their
  `claude`/`openai` subscription CLIs under the same hard gates; with none, the
  launch refuses with an actionable reason (no native default bypass).
- Freshness stays a hard gate; its refusal names the reading's age, the last
  usage-sync error and the supported refresh.
- `continuation` needs `supersedes_worker_id` or a journal that existed before
  the call; pre-policy GPT pins recover as continuation of their own journal.
- Effort may meet or exceed the tier's, never go below it. Antigravity is
  offered only where configured. Agy receipts record #475's `agy_child_argv`.
- The wider serial run found and fixed further regressions (model pools, bot
  workers, launch guard gaps). The finding-by-finding mapping, exact counts
  and main baselines are in the untracked `review-resolution.md` handed to the
  coordinator.

## Configuration and supported Gemini transport

The read-only configuration reference already lists Google alongside Claude and
Codex in coding medium tiers, and its devbox manager admits antigravity. No
coding `providers.yaml` change is required, and no shared configuration was edited.
The coordinator chat medium tier separately lists Opus/Sol; adding the worker-only
Google provider to that list is not a valid transport change.

Official evidence reviewed 2026-12-15 UTC: Antigravity's
[FAQ](https://antigravity.google/docs/faq/) and
[terms](https://antigravity.google/terms/) permit the native runtime through
supported headless/ACP interfaces while prohibiting an external inference proxy.
The repository already implements a whole-turn native delegate engine. Its
library default is off; current read-only bot configuration already stages
owner-only design/ficsit delegation, superseding older blanket “off” documentation.
Devbox has no delegate stanza. Effective deployed flags and current runtime
success were not tested.

The official [Ultra eligible-app pilot](https://aistudio.google.com/docs/google-ai-plan-in-other-apps)
is a separate monthly allowance through January 9, 2027: personal Ultra and listed
apps only; Pro/Plus do not qualify and Ergo is not listed. Account eligibility
was not tested. Direct Gemini API access is an API-key option, not proof of a
subscription coordinator integration. No login, token extraction, model request,
API spend, credit fallback or upgrade was performed.

Exact separate-PR boundary: no `providers.yaml` delta for coding. A devbox
coordinator change would stage `devbox/bot.yaml`'s native delegate block disabled,
with agent/owner/model/timeout/fallback and an explicitly reviewed owner-only
session/user policy; preserve inter-bot provenance refusals. Host enablement and
native command/SSH transport need separately authorized verification/activation.
This task does not authorize applying that configuration. Full details and
sources: `docs/subscription-launch-policy.md`.

## Next twenty natural launches

No twenty-launch observation is claimed and no synthetic live dispatch was made.
`audit_agent_launches --since <timezone-aware baseline> --session <authorized UUID>
--bot <name> --jsonl` exports the first twenty existing journal rows in creation
order. `python -m django_ergo.bots.launch_audit <export.jsonl>` audits that file
without calling Orca, providers or models. The plan in
`docs/subscription-launch-policy.md` preserves task/scope/reuse, required tier,
pin/reason, candidate windows/freshness/explanation, requested/accepted argv,
actual-model provenance, billing unknown and guard results. Reuses remain on their
original journal and do not inflate launch counts. No schedule was installed.

## Scope and rollback

Work is code/tests/docs/epic and DRAFT PR only. #475 remains HOLD and #474 is
untouched. No merge, rollout, restart, pause/drain, live configuration/dashboard,
credential, schedule, vendor, shared-import or spend changes occurred. Active
unrelated workers and initial untracked worker-support files were preserved.
Before activation rollback is closing the draft; after any future separately
approved activation, revert this branch's commits through normal review/deployment.
There is no schema/data migration. Review and separately authorized activation,
plus the next twenty natural observations, remain future work.

## Delivery state

Draft PR #477 is open against unchanged main `119ebf4a`, linked to scoped epic
#476. Both implementation commits are pushed; the final report/linkage commit
only updates this artifact. Local validation is complete; GitHub checks may
still be running. No activation or live launch observation is claimed.
