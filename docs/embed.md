# Embedding a chatbot in a Django host (`django_ergo.embed`)

A small, additive app for hosts that want to put a chat in their own product
(a WSGI app with Django-Q, an ASGI app with Celery, ...). It provides:

- a host-authorized service boundary: create conversation, **submit**, **status**,
  **history**, **stop**;
- durable, database-backed turns with cursor pagination (polling is the
  contract; SSE can be added later on the same cursor);
- a broker-neutral worker, `django_ergo.embed.worker.run_turn(turn_id)`, with
  thin Celery and Django-Q adapters;
- plain Django JSON views (`django_ergo.embed.urls`); no Ninja, no DRF.

Status: draft foundation. Not deployed anywhere; no existing Ergonaut path
uses it.

## Installability verdict

| Piece | Installs without pgvector / the legacy `django_ergo` app? |
| --- | --- |
| `django_ergo.embed` (this app: service, views, worker, models, migrations) | **Yes.** Tested: `INSTALLED_APPS = ["django_ergo.embed"]`, SQLite, `check`, `migrate`, `makemigrations --check`, and a full submit → worker → history run, with `pgvector`, `psycopg`, `openai`, `celery`, `ninja`, `django_q`, `django_ergo.models`, `django_ergo.conversation` and `django_ergo.bots` import-blocked (`tests/test_embed_install.py`). |
| Real engines behind it (`embed.legacy_runtime`) | **No, not yet.** It reuses `ConversationSession` and `run_conversation_turn`, which live in the legacy `django_ergo` app; that app still refuses to load without pgvector (`ImproperlyConfigured`, also tested). |

So the *boundary* is independently installable and testable; a host that wants
the existing Ergo engines still needs the legacy app (and PostgreSQL/pgvector)
until the conversation-storage split below lands. A host can instead register
any callable engine today (see below).

## Design: why an additive app and not an in-place split

`ConversationSession` and ~50 other models live in the `django_ergo` app label
(`conversation/models.py`) and `ConversationSession.workflow` is a foreign key
to `Workflow`, whose module imports pgvector. Migrations 0000/0001 create the
vector extension. Moving those models to a new app label means rewriting table
ownership with `SeparateDatabaseAndState` across a 60-migration history that
the live Ergonaut database has applied, which is not a bounded or safely
reviewable step. So this change:

- adds `django_ergo.embed` (label `ergo_embed`, tables `ergo_embed_*`, own
  `0001_initial`), following the precedent of `django_ergo.knowledge`;
- does **not** touch the legacy app, its migrations, tables or imports.
  Ergonaut needs no new migration and keeps working unchanged. (Hosts that add
  `django_ergo.embed` to `INSTALLED_APPS` get three new tables on `migrate`;
  nothing is applied by this PR.)
- avoids a second LLM runtime: `embed.legacy_runtime.api_engine()` runs turns on
  the existing conversation runtime. `EmbedConversation.runtime_ref` holds the
  `ConversationSession` id, so the embed record is an authorization/turn/
  history envelope, and the legacy session stays the source of model context.
  Chat text is therefore stored twice in that mode (embed history, plus the
  session's own messages); this is deliberate for the first stage and the
  duplication ends when stage 2 lands.

### Staged plan (remaining gate is stage 2)

1. **This PR**: embed app + adapter over the legacy runtime. Opt-in; no change
   to deployed paths.
2. **Conversation storage split** (not started; needs its own design review and
   a rehearsal against a copy of the Ergonaut database): move the session,
   message, attachment and structured-call models to a new app that does not
   import `Workflow`/pgvector, using `SeparateDatabaseAndState` so table names
   and data stay put, with `db_table` pinned and a re-export shim at the old
   import paths. The `Workflow` FK becomes a nullable plain id or moves to the
   legacy app. Only then is the full Ergo conversation runtime installable
   without pgvector, and `EmbedConversation` can point at a session by real FK
   instead of `runtime_ref`.
3. Optional: SSE on the existing message-id cursor (ASGI hosts).

## Host contract

Subclass `django_ergo.embed.host.EmbedHost` and set `ERGO_EMBED_HOST` to its
dotted path (class or instance). With nothing configured every operation fails
closed (`EmbedConfigurationError`, HTTP 503).

```python
class MyHost(EmbedHost):
    def authenticate(self, request):        # HTTP views only; None -> 401
        return request.user if request.user.is_authenticated else None

    def scope(self, principal):             # who is this, in which tenant
        return Scope(tenant=str(principal.site_id), owner=str(principal.pk))

    def authorize(self, principal, action, conversation):   # optional ACLs
        # action: create | list | submit | status | history | stop
        return super().authorize(principal, action, conversation)

    def engines(self):                      # the allowlist
        return {"support": support_engine}

    def enqueue(self, turn_id):             # called after commit
        from django_ergo.embed.adapters.django_q import enqueue
        enqueue(turn_id)
```

Rules the service enforces:

- Every operation calls `scope()` then looks the conversation up **inside the
  caller's tenant**, then calls `authorize()`. The default `authorize` allows
  only the owner. A missing id, another tenant's id, another owner's id, a
  hook that returns anything but `True` and a hook that raises are all the
  same `NotFound` (HTTP 404): ids reveal nothing.
- A turn is only reachable through its own conversation.
- No Ergonaut user or API-key model is assumed. Tenant and owner are opaque
  strings.

### Credentials and engines

- `engines()` is the allowlist: `{ref: callable}`. A conversation stores only
  the `ref`. There is no kwargs/metadata/config field on any embed model.
- An engine is `run(request: TurnRequest, control: TurnControl) -> str | TurnResult`.
  It resolves credentials itself when called (settings, a secret manager) and
  raises `EngineUnavailable` if it has none: the turn fails with a generic
  `engine_unavailable`. There is no fallback to another provider or a CLI.
- `control.should_stop()` reports a stop (and renews the lease); engines
  should poll it between model rounds. The lease is also renewed by a
  heartbeat thread, so a single long provider call does not need to poll.
- `legacy_runtime.api_engine(engine_type=..., config=..., user=...)` accepts
  only API engines (`claude`, `openai`, `google`; never a CLI transport, and
  not `fireworks`, whose engine reads only the process environment). `config`
  must return a dict with an explicit non-empty `api_key` and only the keys in
  `legacy_runtime.ALLOWED_CONFIG`; a missing key, `api_key_env`, pool selectors
  or unknown keys raise `EngineUnavailable` before any engine is built, so the
  provider SDK can never fall back to `OPENAI_API_KEY`/`ANTHROPIC_API_KEY`, a
  host-wide key selector or another provider.
- The adapter creates the `ConversationSession` with metadata holding only the
  embed conversation id (the stock `SessionManager` would persist the engine
  config). A stored session is reused only if it belongs to the host-resolved
  user, this engine type, `api` transport and this embed conversation;
  otherwise the turn fails `engine_unavailable` and nothing is read or changed.
  `create_conversation` rejects a caller-supplied `runtime_ref`; it is only
  ever set by the worker from the engine result.
- A turn that hits a tool approval fails as `approval_required` (nothing is
  approved or run, and no partial reply is stored as complete).
- Failures are stored as a fixed code (`engine_error`, `engine_unavailable`,
  `not_configured`, `approval_required`, `worker_lost`) with a generic message.
  Exception text is never stored, returned or logged: hook, enqueue, view and
  engine failures log only the exception type.
- Malformed ids and non-string or malformed idempotency keys return 404/400,
  never 500.

## API

All JSON. Mount with `path("chat/", include("django_ergo.embed.urls"))`. POSTs
keep Django CSRF protection; token-authenticated hosts wrap them in
`csrf_exempt`.

| Method and path | Purpose |
| --- | --- |
| `POST conversations/` `{engine_ref}` | create → `{id, engine_ref}` |
| `POST conversations/<id>/turns/` `{message, idempotency_key?}` (or `Idempotency-Key` header) | queue a turn → turn |
| `GET conversations/<id>/turns/<turn>/` | status → `{status, error, ...}` |
| `GET conversations/<id>/turns/list/?cursor=<seq>&limit=` | turns, ascending, `next_cursor` |
| `GET conversations/<id>/history/?cursor=<message id>&limit=` | messages after the cursor; `has_more`; limit capped at 100 |
| `POST conversations/<id>/turns/<turn>/stop/` | idempotent stop |

Poll status (or history with the last cursor) at a modest interval; each call
is a short indexed query and never blocks a worker process. The Python
functions in `django_ergo.embed.service` take the same arguments for hosts that
do not want these views.

Limits (`settings.ERGO_EMBED`, all optional): `MAX_MESSAGE_CHARS` (8000),
`MAX_REPLY_CHARS` (32000), `LEASE_SECONDS` (120), `MAX_ATTEMPTS` (3).

## Turn lifecycle

```
queued ──claim──▶ running ──▶ completed
   │                 │  └───▶ failed
   │ stop            │ stop
   ▼                 ▼
stopped ◀── stop_requested (worker finishes it as stopped)
```

- **Submit** inserts the turn and the user message in one transaction and calls
  `host.enqueue(turn_id)` via `transaction.on_commit`. The request process never
  runs the engine. If the hand-off fails the turn stays `queued`;
  `worker.dispatch_queued()` re-enqueues old queued turns.
- **One active turn per conversation**, enforced by a partial unique
  constraint, so racing submits get HTTP 409 rather than interleaving.
- **Idempotent submit**: a repeated `idempotency_key` with the same message
  returns the same turn; with a different message, 409.
- **Claim**: `run_turn` flips `queued → running` with one conditional UPDATE.
  Duplicate broker deliveries and concurrent workers get `"skipped"`. Tested
  with six concurrent threads on PostgreSQL.
- **Stop**: `queued` stops immediately; `running` becomes `stop_requested` and
  the worker finishes it as `stopped`, keeping any text as a message flagged
  `partial`. A stop racing completion wins. Stop after a terminal state is a
  no-op returning the final state.
- **Crash recovery**: a running turn holds a lease (`LEASE_SECONDS`, renewed every
  `HEARTBEAT_SECONDS`, default a third of the lease, by one daemon thread per
  running turn that is joined when the turn ends, and by `should_stop()`). `worker.recover_stale()` (run it every minute from cron,
  Celery beat or a Django-Q schedule) re-queues turns whose lease expired, up
  to `MAX_ATTEMPTS`, then fails them as `worker_lost`; a stale
  `stop_requested` becomes `stopped`. A worker whose claim was recovered cannot
  overwrite the result (writes are conditional on `claimed_by` and attempt). If
  the heartbeat stops (process killed) the lease expires and recovery may run
  the engine again: that is the at-least-once case below. A live worker never
  loses its lease to a slow engine call.
- **Delivery semantics are at-least-once.** Duplicate deliveries are harmless,
  but a crash after an engine produced side effects and before the result was
  saved means the engine runs again on recovery. Engines with external side
  effects must be idempotent (use `request.turn_id` as the key). Exactly-once
  is not claimed.

### Celery and Django-Q

```python
# Celery (host tasks.py): the core never imports celery
from django_ergo.embed.adapters.celery import register, register_recovery
run_embed_turn = register(app)   # host.enqueue -> run_embed_turn.delay(turn_id)

# Django-Q: host.enqueue -> django_ergo.embed.adapters.django_q.enqueue(turn_id)
```

Any other runner (management command, thread pool, cron) can call
`run_turn(turn_id)` directly.

## Not included

SSE streaming, tool approvals in the embed contract (the legacy adapter fails
the turn as `approval_required`), attachments, knowledge bases, rate limiting and per-tenant
spend limits (hosts apply their own), and the `@ergo/chat-ui` wiring (the
frontend package is already merged; a host adapter over the endpoints above is
a follow-up).
