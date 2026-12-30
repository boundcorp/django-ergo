# Ergo documentation

## Client implementation guides

- [Client best practices](client-best-practices.md): golden path and agency spectrum
- [Tiered thinking](tiered-thinking.md): confidence bands and model escalation
- [Async assistants](async-assistants.md): commit-before-I/O and paid-call safety
- [Batching for cost](batching-for-cost.md): packing, concurrent and provider batches
- [RAG and memory](rag-and-memory.md): storage boundaries and retrieval
- [Toolkits and bots](toolkits-and-bots.md): embeddable tools and progressive bot architecture
- [Assistants](assistants.md), [decisions](decisions.md), [attention](attention.md), and [embedding django-ergo](embedding-django-ergo.md): API and integration references

## Building bots

| Guide                                   | Covers                                                                                              |
| --------------------------------------- | --------------------------------------------------------------------------------------------------- |
| [Getting started](getting-started.md)   | Running Ergonaut with the hello bot, your first tool                                                |
| [Building bots](building-bots.md)       | The bot folder, bot.yaml, chats and threads, sub-bots, knowledge, tables and pages, self-management |
| [Skills](skills.md)                     | Skill folders, tool files and plugins as skills; loading and unloading                              |
| [Tools](tools.md)                       | `@bot_tool`, the tool context, secrets, approvals, images, background tasks, workers, toolkits      |
| [Schedules](schedules.md)               | Cron, targets, Python/prompt workflows, conditions, model discovery and run audit                   |
| [Recurring thread wakes](recurring-thread-wakes.md) | Finite recurring checks, quiet updates, quotas, pause/resume/cancel and durability |
| [Thread tags](tags.md)                 | Open key-value thread tags, source precedence, filter grammar, API/tools and UI tagging |
| [Memory and knowledge bases](memory.md) | Chat history, the `kb/` folder, prefetch, bots that take notes, other KBs                           |
| [Data tables](tables.md)                | `BotTable` models, migrations, the `tables` skill, pages over tables                                |
| [Attachments](attachments.md)           | Files in chats, the attachments plugin, images and audio                                            |
| [Plugins](plugins.md)                   | Official plugins, writing your own, hooks, channels, webhooks, workers                              |
| [Browser control](browser.md)           | The `browser` plugin, a Chrome a person can sign in to, tunnels                                     |
| [Bot reference](bots.md)                | Every bot.yaml key and official plugin option; private inference pools                              |
| [Running Ergonaut](ergonaut.md)         | Commands, settings, the web app, reloading, containers, production, private inference               |
| [Private Telegram archive bot](telegram-archive-bot.md) | Telethon runtime extra, `google_api` credentials, Gemini Decisions API schema, privacy contracts, bot migrations & page preview APIs |
| [Google Antigravity (agy)](antigravity.md) | Google's agy CLI as an Orca coding worker: terms, guardrails, quota, sign-in |
| [Worker chat tools](worker-tools.md) | Read-only Ergonaut history tools for every Orca coding worker (Claude, omp, Codex, agy), scoped like the starting bot |
| [agy delegate plan](agy-delegate-plan.md) | Plan to take the #437 delegate engine from prototype to bot chat |
| [Re-login](relogin.md) | Staff re-login of a bot's CLI logins: allow-listed commands over ssh, paste hand-off, audit |
| [Google OAuth](google-oauth.md) | Human-only page to connect Google accounts to a private bot: PKCE, encrypted token storage, disconnect |
| [Observability](observability.md)       | Read-only Grafana and Prometheus: bounded PromQL, target health, dashboard links, chart attachments |
| [RunPod workers](runpod.md)             | Native GPU workers, scoped admission, durable rental ownership and independent cleanup              |
| [External service intake](service-intake.md) | Authenticated service submissions for a configured human: sealed envelope, restricted free-only turn, Lee-only approvals, durable outbox |
| [Realtime voice](realtime-voice.md) | Native live voice and optional STT → normal text assistant → TTS; separate media consent and release gates |
| [Model pools](model-pools.md)          | Ordered model pools, rollover gates, metered budgets, coding confinement and inherited privacy        |
| [Agent skills](agent-skills.md)         | Ergo's skills for Claude Code and Codex, the `ergonaut-remote` command and API keys                 |

## Library

- [Hindsight working memory](hindsight-memory.md): opt-in automatic memory beside the Markdown KB

| Doc                                                           | Covers                                                                    |
| ------------------------------------------------------------- | ------------------------------------------------------------------------- |
| [Structured calls](structured-calls.md)                       | `StructuredCall`, typed responses with tools, revisions                   |
| [Async tasks](async-tasks.md)                                 | Celery-only model mixin, generic dispatcher, stale-task reaper, admin     |
| [Lifecycle events](lifecycle-events.md)                       | Opt-in event ledger, evidence reports, retention and rollout              |
| [Cost ledger](cost-ledger.md)                                 | Passive economic observations, idempotency, settlement projections and adapter coverage |
| [Compaction](compaction.md)                                   | Session compaction modes and summaries                                    |
| [Context builder and window chats](context-builder.md)        | Budgeted context blocks; chats with a fixed-size window                   |
| [Message history](message-history.md)                         | Reading sessions and Claude Code / Codex transcripts; the history toolkit |
| [Semantic fields and search](semantic-search.md)              | `SemanticTextField`, vector search, embedding providers                   |
| [Knowledge foundation](knowledge-foundation.md)               | Backend-neutral corpora, retrieval and usage tracking                     |
| [Knowledge paths](knowledge-paths.md)                         | Path-first KB APIs and reviewed moves                                     |
| [Filesystem and vector integration](fs-vector-integration.md) | Repository snapshots, Markdown projection, wiki proposals                 |

## Project

- [Development](development.md): setup, tests, lint, CI, conventions
- [Git releases](git-release.md): installing from a reviewed commit
- [TODO.md](../TODO.md): the current backlog
- [Frozen H3 runner](runpod-h3.md) and [Runpod cleaner preparation](runpod-cleaner.md):
  explicit six-shot commands, image/checkpoint/schema, exports, estimates and independent supervision
- [archive/](archive/README.md): earlier plans, specs and status documents, kept for history
- [preservation/](preservation/2026-09-10/README.md): byte-identical historical evidence
