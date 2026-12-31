# Client best practices

Start with a deterministic operation, then a cheap decision, then a bounded assistant; dispatch paid work after commit and apply its result in a separate transaction. Keep a human approval boundary for consequential actions. See [tiered thinking](tiered-thinking.md), [async assistants](async-assistants.md), and [batching](batching-for-cost.md).

## Golden path

For an incoming request, validate ownership and policy in ordinary application
code. Use a fixed decision rubric to classify the remaining uncertainty, then a
bounded assistant only for cases requiring generation or tool use. Persist the
intent and dispatch after commit; run model I/O outside the request and database
transaction, then lock a fresh row to apply the result. A proposal becomes an
external action only after the application's authorization and approval checks.

Keep the rubric version, tenant scope, input identity, result, spend attribution
and approval record together so an operator can explain why an item advanced.
The [async task reference](async-tasks.md) describes durable execution; the
[assistant reference](assistants.md) describes structured results and tool budgets.

## Ten engineering rules

1. Route application model calls through Ergo's assistant and decision abstractions, not raw provider SDKs. Configure spend hooks, telemetry and replay deliberately; these benefits require the relevant integration and are not automatic for arbitrary SDK calls.
2. Do not hold an HTTP request or `transaction.atomic()` open for model or network I/O. Commit durable intent, dispatch through `async_tasks`, then apply the result under a fresh transaction.
3. Never automatically retry a paid call after `UncertainTransportError` or worker loss: the provider may already have completed it. Reconcile provider and local records first.
4. `SpendHook` authorizes and reconciles; `zero_cash_mode()` refuses paid operations. The [cost ledger](cost-ledger.md) is passive observation, not an admission gate.
5. Use the [attention ladder](attention.md): auto-accept, bounded auto-retry, advisory bubble-up, then blocking human attention. Never let a generic retry policy override rule 3. Bind subject lifecycle with `bind_auto_close_signal` to prevent stale inbox items.
6. Give each assistant a small allowlist of tools with clear schemas, matching parameter names and aliases, and compact capped output. Prefer read-only inspection or proposals followed by explicit approval and an independent enforcement gate; see [toolkits](toolkits-and-bots.md).
7. Use content-addressed replay keyed on relevant input and rubric/configuration. Do not flush all calibration on every git SHA: deploys unrelated to behavior should retain deterministic cache keys. Include versioned semantic changes and scope/privacy boundaries in keys.
8. Tests must be offline and $0: use `zero_cash_mode()`, fake engines and clients, `FakeBatchClient`, injectable dispatchers, and import-layer and boundary tests. A fake does not prove a provider integration works.
9. Select `*_API_KEY_ENV` explicitly for each account and fail closed if the selected variable is missing. Do not silently fall back across accounts or put secrets in logs or cache keys.
10. Maintain one source for each rubric. Separate relational models, vector indexes, knowledge corpora, Hindsight working memory, and replay/prompt caches; each has different authority, retention and trust rules. See [RAG and memory](rag-and-memory.md).

## Agency spectrum

| Layer | Choose it when | Boundary |
| --- | --- | --- |
| Decision | `DecisionAssistant` packs classification, scoring or triage questions (900 per batch by default) with replay caching. | Fixed structured questions; use a single rubric. |
| Assistant | `Assistant` provides structured completion with bounded tool calls. | Set explicit tool and iteration budgets. |
| Agent | `django_ergo.bots.agents.AgentManager` manages headless CLI execution such as Claude, Codex or agy. | Constrain workspace, commands and permissions. |
| Bot | `BotReplyAssistant` handles structured replies and threads; full `django_ergo.bots` adds personality, skills, `BotTable`s, schedules, memory and `AttentionInbox`. | Adopt the factory only when those lifecycle capabilities are needed. |

See the [assistant](assistants.md), [decision](decisions.md) and [embedding](embedding-django-ergo.md) references.

## Anti-patterns and shipped patterns

| Anti-pattern | Shipped Ergo pattern |
| --- | --- |
| Expensive generation for every item | Deterministic checks → `DecisionAssistant.rank_candidates` → bounded `Assistant`. |
| Model calls inside request transactions | `make_async_assistant_mixin`, commit-before-dispatch, fresh locked apply. |
| Retry every timeout or worker crash | Non-idempotent paid preset, `UncertainTransportError`, operator reconciliation. |
| Treat cost observations as permission | `SpendHook` admission plus `zero_cash_mode()` for paid-call refusal; passive ledger for reporting. |
| Let unresolved failures disappear | Attention escalation policy and `bind_auto_close_signal`. |
| Expose an entire application's write surface | `FunctionToolkit` allowlist, capped results, proposal then authorized apply. |
| Bust every cache on every deploy | Content-addressed replay with semantic versions and tenant/privacy scope. |
| Infer provider readiness from mocks | Offline fake contracts, then separately controlled live integration verification. |
| Fall back to an ambient account key | Explicit `*_API_KEY_ENV` selection that fails closed when absent. |
| Store all text in one memory bucket | One rubric source; relational authority, reviewed corpora and scoped working memory with separate retention. |

## Choose the next guide

- [Tiered thinking](tiered-thinking.md): confidence calibration, ranking and fake-engine execution.
- [Async assistants](async-assistants.md): worker lifecycle, cancellation and safe application.
- [Batching for cost](batching-for-cost.md): packed decisions, concurrency, continuations and provider batches.
- [RAG and memory](rag-and-memory.md): storage authority, bounded retrieval and retention.
- [Toolkits and bots](toolkits-and-bots.md): bot-free tools, structured replies and the bot factory.

Use the [attention](attention.md), [embedding](embedding-django-ergo.md),
[decisions](decisions.md), [assistants](assistants.md), [async tasks](async-tasks.md)
and [cost ledger](cost-ledger.md) references for API details and installation.

## Read-only usage reports

Run `python manage.py ergo_usage_report --days 30` for an aggregate summary,
using `--json` for a versioned machine-readable report. Optional `--bot NAME`
restricts the scope; `--max-bytes 98304` bounds the UTF-8 JSON output including
its trailing newline (clamped to 4–512 KiB). Trimming is deterministic and marked
with `truncated` and `truncation_notes`; inspect `coverage` and
`scope.unavailable_modules` before interpreting empty data as zero activity.
The command is available with either the legacy `django_ergo` app or standalone
`django_ergo.knowledge` installed, including SQLite hosts.

The report reads existing tables inside an atomic transaction, enforcing
`SET TRANSACTION READ ONLY` and a 15-second statement timeout on PostgreSQL.
It does not load runtime bots/plugins, synchronize permanent chats, call model
APIs, or make network requests. Run it outside an existing write transaction.
Bot declarations come from `ERGO_BOTS_DIRS` or colon-separated `ERGONAUT_BOTS`,
including `ergonaut.yaml` manifests. Only bots declaring
`self_health: {scope: non_personal}` qualify; private, personal, undeclared, and
unclassified bots are excluded even when selected with `--bot`. Session denials
always win. Blank-bot, session-less inference remains visible to embedded hosts.

Reports contain counts, model/provider identifiers, known token/cost totals,
missing-value counts, and bounded telemetry groups. They never contain message
text, chat titles, user identities, tool inputs/results, or free-form errors.
USD values are decimal strings; null totals mean no known measurements.
Native agent events are reported separately from inference requests; cumulative
agent snapshots are excluded to avoid counting the same activity twice. Native
event totals are ledger contributions, with cross-session duplication caveats.
Latency and tool-size percentiles use bounded samples, marked when truncated.
Attention covers only items explicitly attributed to included conversation
sessions; unrecorded context sizes, retry/escalation counters, and wake-cap hits
are explicitly unknown. Pre-turn routing covers only persisted decisions with
matching bot/session metadata; unattributed decisions remain excluded.

Host applications can use
`from django_ergo.observability import build_usage_report, serialize_usage_report`.
`build_usage_report(days=30, bot=None, max_bytes=98304,
bot_definitions=None, bots_dirs=None)` accepts already parsed `BotDefinition`
objects or filesystem paths. Use `serialize_usage_report(report)` for the
canonical bounded JSON encoding; use the same permission checks as your host's
administrative tools if exposing these aggregates over HTTP.
