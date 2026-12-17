# Subscription launch policy (draft; no activation)

Scoped epic: [#476](https://github.com/boundcorp/django-ergo/issues/476).

Ordinary `ergo_agent_start` and `orca_start_worker` requests without a model use
`medium` capability. A configured custom tier or agent constraint remains binding;
no route silently downgrades the capability to find spare quota. A bot whose
providers.yaml has no `agents.medium` tier (including `local_shell` bots and
library consumers) still gets automatic selection: its medium candidates are
derived from every enabled subscription CLI provider of type `claude` or
`openai` (that CLI at its first listed model, or the CLI's own default when the
provider lists none), and they pass exactly the same hard gates. A bot with no
such provider refuses with an actionable reason; a native CLI default is never
launched without subscription admission. An agent the manager can't run is
refused before any comparison.

Claude and OpenAI subscriptions run only on their native CLIs (`claude` and
`codex`), on every route: explicit and tier launches, legacy deployments and
pools, implicit medium derivation, and recovery. `omp` is admitted only for
worker-only subscriptions without a native CLI (for example `xai-oauth`); omp
with an `anthropic/`, `openai/` or `openai-codex/` model, or on a `claude`/
`openai` provider, refuses before any Orca effect. No user-authorization
exception exists; the offline auditor flags any such launch as
`native_cli_violation`.

Automatic GPT selection is valid when its admitted subscription wins the
comparison. A forced GPT agent/model (`codex`, a `gpt-` model, or an `openai/`
or `openai-codex/` model) requires `selection_kind` (`user_pin`,
`capability`, or `continuation`) and a concrete `selection_reason`. A `user_pin`
also needs an existing authenticated owner message. That proves message origin,
not semantic permission: the tool never fabricates a user choice. `continuation`
must prove pre-existing same-task lineage: `supersedes_worker_id` naming this
chat's previous worker, or a same-key retry/recovery of a journal that existed
before the call. A fresh `launch_key` creates its journal before routing runs, so
that journal is never accepted as its own lineage. Recovery of a GPT pin
journaled before these reasons existed re-admits as continuation of its own
journal (its stored request and hash are unchanged).

Effort follows the capability: omit it to take the tier's effort, or ask for
the same or a higher effort (recorded as `effort_choice` in the receipt). A
lower effort than the required tier's refuses. An explicit pin keeps its
requested effort.

Every coding launch, including a legacy explicit model and verified pre-dispatch
recovery, passes subscription, enabled, login-health, fresh applicable quota,
exhaustion and short-window gates. Google uses only its Gemini quota group;
weekly ahead-of-pace usage scores alongside every other subscription. Weekly
caps are soft: if all candidates exceed them, choose the best hard-gate-safe
candidate instead of deadlocking. Short-window pace and exhaustion remain hard.
Custom routers receive only the surviving candidates and cannot return an
excluded model. There is no paid fallback. Unknown timing is not spare capacity.

Quota freshness is a hard gate for every coding subscription, by the owner's
decision: missing usage, a reading older than 15 minutes, a window without
`used`/`resets_at`, or one past its reset (until the next sync records it)
refuses that candidate. Deployed Ergonaut syncs every 300 seconds
(`ERGONAUT_USAGE_SYNC_SECONDS`), well inside the limit. When every candidate is
refused, no coding launch starts on any bot that shares the usage table; the
refusal names the provider, the reading's age, the last usage-sync error for
that account, and the supported refresh (the Routing page's Refresh, or the
`ergonaut.sync_provider_usage` task); Gemini (agy) freshness refusals say the
same. Reading that last sync error is diagnostic only: when the database
can't answer, the note is dropped and the refusal stands. Exhausted,
logged-out or unknown subscriptions are never treated as fresh or spare.

A capability tier given together with a model that is not one of that tier's
candidates is a mismatch (`pin_out_of_pool`), never pool exhaustion, so it
never triggers rollover. A pool holding subscription routes never falls back
to its own paid routes, even under a manager that could confine and bound
metered spend; a paid route runs only as the owner's separate choice (a paid
pool, or a pin naming it), and its receipt records it as metered.

The Orca manager offers `antigravity` only where its plugin config lists it.

Pins retain their exact admitted model. A supplied capability tier intersects
that pin, and conflicting configured effort refuses rather than weakening the
tier. Receipts include the full capability comparison, pin origin/reason,
candidate admission results and window timing, selected flags, and separate
runtime-model/billing provenance. Raw quota extension fields and account labels
are excluded from the receipt. For antigravity, `requested_argv` and
`accepted_argv` are #475's canonical `agy_child_argv` (the command that runs
agy, with its model and effort); Orca's own `worker-start` arguments are kept
separately as `orca_worker_start_argv`, and the auditor prefers the receipt's
`launched.argv`. An argv accepted by Orca is not independently verified model
acceptance or billing.

## Reuse and writer fencing

Choose a stable `launch_key` before starting a task. Same-key replay remains
idempotent and can recover the original watcher even after a process restart.
Empty new metadata does not change pre-existing journal request hashes. An
existing watcher is never relaunched solely to refresh routing.

For a live suitable same-task worker, pass `reuse_worker_id` with the exact
original brief, workspace, tier and pins to either launch tool. Reuse verifies
the original owner/chat/bot/configuration scope and the existing dispatch's task,
Run, canonical worktree and fresh liveness (five minutes). It supports current
Orca `worker-show --full` projections and older full-output hosts. Missing,
settled, stale, cross-task or cross-scope evidence refuses before any dispatch.
It returns the existing watcher and preserves its context; it does not send new
instructions implicitly. For same-task follow-up guidance, use the existing
`ergo_orca_instruct` protocol and retain its instruction status/acknowledgement.
A retained terminal alone is not proof of suitable live work.

Unscoped starts resolve the worktree using Orca's read-only interface, then take
a PostgreSQL transaction advisory lock over execution environment, files host and
canonical workspace. The canonical identity is `id:<worktree>`: `id:W::/path`
and a `path:` alias resolved to `id:W` share one lock and one fence. The
committed journal fences a second start, including a different key or chat,
while its watcher is queued/running or its external disposition is uncertain.
A `completed` watcher (Orca settled the dispatch and its terminal was released)
frees the workspace. A `queued`, `running`, `failed` or `cancelled` watcher does
not prove the agent stopped: the next start into that workspace reads Orca (`worker-show`, then
`terminal show` for the agent terminal and any agy terminal) and records
`external_release` on the old journal only when the dispatch is settled and
every terminal has exited or is gone. Until then the fence holds, and the
refusal says what releases it. No worker is interrupted or stopped by this
check. Scoped repository aliases generate
separate worktrees; their same-task reuse still requires the original journal.
This fence covers Ergo journaled launches, not arbitrary terminal processes or
unmanaged Orca jobs; it cannot establish ownership of an unjournaled writer.

Internal Orca start/dispatch methods require the selected route from the owned
journal attempt. The public raw `worker-start` command remains tracked-only.
Pre-dispatch recovery re-verifies external task identity and re-runs admission;
watcher-only recovery does not launch anything. No runtime configuration,
credentials, schedules, vendor files or shared imports are changed here.

## Next twenty natural launches

No twenty-launch observation has been performed. Set an explicit UTC baseline
and retain the authorized chat/bot identity before observation starts. Let normal
work produce launches; do not generate test jobs for this audit. No schedule is
installed. The following operator commands read existing journals only:

```sh
python manage.py audit_agent_launches --since BASELINE_ISO_WITH_TIMEZONE \
  --session AUTHORIZED_CHAT_UUID --bot BOT_NAME --jsonl > natural-launches.jsonl
PYTHONPATH=src python -m django_ergo.bots.launch_audit natural-launches.jsonl
```

The exporter takes the first twenty actual (admitted) launches after that
baseline in creation order, scoped to one chat and bot; refused admissions in
the same window are exported too but counted separately (`refused`), and rows
without a recorded outcome are `unclassified`, never launches. A refusal's
`requested` falls back to the stored request's tier/agent/model/effort. It
excludes briefs, capability tokens and
credentials. Treat the export as private operational evidence: workspace and
scope references remain visible. Refresh that same bounded export as normal
launches settle; do not move the baseline to hide exceptions. Reuse events stay
on their original journal, with their latest verified reuse result, and do not
inflate the launch count. Failed admission attempts remain visible.

For each row inspect task/dispatch/scope/worktree, reuse, required capability,
pin/reason/authority, every candidate's applicable windows and freshness, guard
outcome, selection explanation, requested/accepted arguments, actual-model
provenance and billing verification. A row also carries `attempt_seq`,
`terminated_attempts`, `provider_fallbacks` (with the route actually picked),
`auto_fallback_refusal`, `abandoned_agy_terminals` and `dispatch_health`; see
[when agy doesn't become ready](antigravity.md#how-ergo-invokes-agy). A launch
with a fallback still counts once. The offline auditor deduplicates journals,
reports progress toward twenty, identifies missing explicit-GPT reason or user
pin authority, omp running a Claude/OpenAI model (`native_cli_violation`), and keeps missing evidence unknown. Billing is unverified even
when route metadata says subscription. Interactive agy actual model stays
unobserved; an Omp session-log observation can populate actual model separately
from launch flags. No new model requests are made by either command.

## Read-only configuration findings

The referenced providers configuration already has native Claude, Codex and
Google agy candidates in coding `agents.medium`, and the devbox manager already
admits antigravity. No separate providers delta is required for medium coding
pace comparison. The configured chat `tiers.medium` lists Opus and Sol only;
those are separate chat transports. Adding the worker-only Google provider to
that list is not a valid coordinator transport configuration.

## Gemini coordinator transport evidence

Reviewed official documentation on 2026-12-15 UTC, without running a model,
logging in, reading credentials or changing configuration:

- Google's [FAQ](https://antigravity.google/docs/faq/) and
  [Additional Terms section 6](https://antigravity.google/terms/) permit the
  unmodified runtime through supported interfaces, including headless mode and
  ACP; turning that harness into an inference proxy under another agent loop
  is prohibited. The [headless](https://antigravity.google/docs/cli/headless/)
  and [ACP](https://antigravity.google/docs/cli/acp/) docs describe those native
  interfaces. The runtime can own a whole coordinator turn; that is a different
  design from a one-completion adapter under Ergo's loop.
- Local [delegate-engine documentation](agy-delegate-engine.md) and
  [rollout plan](agy-delegate-plan.md), plus `AgyDelegateEngine` and
  `AGY_DELEGATE_ENABLED=False`, show an existing native whole-turn implementation.
  The library defaults off. Read-only current configuration already stages
  delegate blocks for design/ficsit, while devbox has no delegate block. This
  supersedes the older plan's blanket “off” wording; effective deployed settings
  and current runtime success were not verified here. Historical local checks
  were not repeated or promoted to current production proof. This work enables
  nothing.
- A newer official [Ultra pilot](https://aistudio.google.com/docs/google-ai-plan-in-other-apps)
  permits inference in listed eligible apps through January 9, 2027. It requires
  personal Ultra; Pro/Plus do not qualify. Omp is listed; Ergo is not. Its monthly
  third-party allowance is separate from Antigravity quota. This is not a grant
  to copy coding credentials into Ergo or treat current Pro coding capacity as
  chat capacity. Account eligibility and runtime integration were not tested.
- Direct Gemini API access is a separate API-key route. It is not evidence that
  subscription-backed chat has been integrated, and no API route, credit-funded
  fallback or subscription upgrade is authorized by this draft.

No `providers.yaml`-only delta makes the worker provider a coordinator chat
candidate. A separate ergo-bots PR for devbox would need an explicitly reviewed
`devbox/bot.yaml` delegate block (`agent: antigravity`, owner identity, native
`model: gemini-4-neon-high`, `timeout_seconds: 600`, `fallback: engine`) staged
with `enabled: false`, together with an owner-only user/session policy. Devbox
currently receives inter-bot work; do not silently narrow or broaden its access
or turn untrusted inter-bot provenance into owner authority. The matching
library host flag and supported native command/SSH transport must be verified
through the separately authorized deployment process. Activation needs current
runtime/tool/approval/quota evidence. No new provider entry, API credential or
coding-login repurpose is required for this native whole-turn design.

## Review and rollback

This branch is for code, offline tests, the scoped epic and a draft PR only.
PR #475 is merged (`87abbb7b`) and live; #474 is untouched. No merge, rollout or restart is
performed. Before activation rollback means closing the draft; after any future
separately approved activation, revert this branch's commits through the normal
reviewed deployment process. No data migration is introduced.
