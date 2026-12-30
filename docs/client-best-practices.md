# Client best practices

Start with a deterministic operation, then a cheap decision, then a bounded assistant; dispatch paid work after commit and apply its result in a separate transaction. Keep a human approval boundary for consequential actions. See [tiered thinking](tiered-thinking.md), [async assistants](async-assistants.md), and [batching](batching-for-cost.md).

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
