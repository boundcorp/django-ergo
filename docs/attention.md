# `django_ergo.attention` — Pluggable Attention Inbox & Escalation Ladder

`django_ergo.attention` is a **100% optional, standalone Django app** for structured human-in-the-loop approvals, decisions, reviews, exceptions, and bounded 4-stage escalation.

- **Zero coupling:** Does not import `ergonaut`, `telegram`, `orca`, `kubernetes`, `openai`, `pgvector`, or `psycopg`.
- **Opt-in by `INSTALLED_APPS`:** Apps opt in solely by adding `"django_ergo.attention"` to `INSTALLED_APPS` and running migrations. When omitted, zero tables, migrations, hooks, or runtime overhead exist.

---

## Core Concepts

1. **`AttentionItem` (`django_ergo.attention.models`)**
   - Polymorphic subject binding: `subject_type`, `subject_id`, `scope` (e.g. `bot:devbox`, `episode:<id>`), and optional open-item `idempotency_key` (enforced via a conditional unique constraint on `status='open'` + non-empty `idempotency_key` so retries update in place while closed items never block future work).
   - Classification: standard `kind` constants (`approval`, `decision`, `review`, `exception`) plus arbitrary custom strings; `stage` (`advisory` vs `blocking`); `urgency` (`low`, `normal`, `high`, `critical`).
   - Structured payload: `title`, `summary`, `choices` (`[{id, label, style?, description?}]`), `context`, optional SHA-256 `payload_hash` (`compute_payload_hash` / `verify_payload_hash`), and `expires_at`.
   - Strict lifecycle: only `open` items can transition to terminal states (`resolved`, `dismissed`, `expired`, `superseded`); invalid transitions raise `AttentionStateError`.

2. **4-Stage Escalation Ladder (`django_ergo.attention.escalation`)**
   - **Stage 0 (`auto_accept`)**: Silent pass (no `AttentionItem` created).
   - **Stage 1 (`auto_retry`)**: Bounded self-healing with `max_auto_attempts`, a pluggable `control_mutator(failure, attempt, control_vars)` hook, and repeat failure signature tracking (`ScarTracker` + `scar_threshold`) that promotes repeated identical failures cleanly to Stage 2/3.
   - **Stage 2 (`bubble_up`)**: Emits a non-blocking `advisory` `AttentionItem` (digest item; never halts work).
   - **Stage 3 (`needs_human`)**: Emits a `blocking` `AttentionItem`.
   - Policies are registered via `register_policy(...)` / `get_policy(...)` or passed directly to `escalate(policy, context)`.

3. **Pluggable Sinks (`django_ergo.attention.sinks`)**
   - Register 0, 1, or N `AttentionSink`s with `SinkFilter(min_urgency=..., kinds=..., scopes=..., scope_prefixes=..., stages=..., events=...)`.
   - Dispatched via `transaction.on_commit(...)` with per-sink exception isolation so sink errors never abort DB writes or skip other sinks.

4. **Subject Adapters, Validators & Auto-Close (`django_ergo.attention.adapters` & `service.py`)**
   - `AttentionInbox.emit(...)` / `open(...)`, `summary(...)` (bounded indexed SQL aggregation), `resolve(...)`, `dismiss(...)`, `close_for_subject(...)`, and `expire_stale(...)`.
   - `register_subject_adapter(...)`, `register_resolution_validator(...)` (global or per-`subject_type`), and `bind_auto_close_signal(...)` so closing a subject automatically closes all open `AttentionItem`s with zero zombie badges.

---

## Minimal Adoption Recipes

### 1. AudioGraphic / Storytime (Episode/Shot Escalation + Auto-Close)

```python
from django_ergo.attention import (
    AttentionInbox, EscalationContext, EscalationLadderPolicy,
    EscalationStage, bind_auto_close_signal, escalate,
)

shot_policy = EscalationLadderPolicy(
    max_auto_attempts=2,
    scar_threshold=2,
    exhausted_stage=EscalationStage.BUBBLE_UP,
    control_mutator=lambda err, attempt, vars: {**vars, "temperature": max(0.1, vars.get("temperature", 0.7) - 0.2)},
)
result = escalate(shot_policy, EscalationContext(
    subject_type="shot", subject_id=str(shot.id), scope=f"episode:{shot.episode_id}",
    attempt=retry_count, error=err, control_vars={"temperature": 0.7}, idempotency_key=f"render:{shot.id}",
))
bind_auto_close_signal(Shot, subject_type="shot", should_close=lambda s, **_: s.status in ("approved", "rendered"))
```

### 2. Yodel (Custom Notification Sink + Subject Adapter)

```python
from django_ergo.attention import SinkFilter, register_sink, register_subject_adapter

class YodelThreadAdapter:
    subject_type = "yodel_thread"
    def subject_id(self, obj): return str(obj.pk)
    def derive_scope(self, obj): return f"channel:{obj.channel_slug}"
    def display_metadata(self, obj): return {"channel": obj.channel_slug, "author": obj.author_id}

class YodelDigestSink:
    def notify(self, event, item):
        post_digest_notice(channel=item.scope, title=item.title, stage=item.stage)

register_subject_adapter("yodel_thread", YodelThreadAdapter())
register_sink("yodel-high-priority", YodelDigestSink(), sink_filter=SinkFilter(min_urgency="high", events={"opened"}))
```

### 3. PDS (Approval `payload_hash` Integrity + Principal Validator)

```python
from django_ergo.attention import (
    AttentionInbox, AttentionValidationError, compute_payload_hash, register_resolution_validator,
)

payload = {"action": "deploy_release", "version": "2026.12.29", "cost_usd": 42.0}
item = AttentionInbox.emit(
    subject_type="pds_release", subject_id="rel-42", scope="pds:prod", kind="approval",
    title="Approve production deploy", payload_hash=compute_payload_hash(payload),
)

def require_release_approver(item, *, resolved_by="", resolution_payload=None, principal=None):
    if not getattr(principal, "is_release_manager", False):
        raise AttentionValidationError("Release manager role required")

register_resolution_validator("pds-approver", require_release_approver, subject_type="pds_release")
AttentionInbox.resolve(item.id, resolved_by="ops-lead", expected_payload_hash=compute_payload_hash(payload), principal=user)
```

### 4. Ergonaut (Built-In Adoption)

Ergonaut enables `"django_ergo.attention"` in `INSTALLED_APPS`:
- **Bot tool (`ergo_ask_human`)**: Enabled automatically via `django_ergo.bots.attention`, binding structured items to `conversation_session` (`scope="bot:<bot_name>"`). Blocking items suspend the structured call as `awaiting_approval` with `metadata.pending_attention`; remaining tools in that response are skipped. Advisory items continue normally. Resolving or dismissing the blocking item atomically consumes that pending state and schedules continuation with the structured human decision only after commit. Session closure cancels the suspension; stale or duplicate decisions cannot resume it twice.
- **Session lifecycle & thread list**: `ergonaut.api.bots` batch-attaches open `AttentionItem`s (`attach_attention`, zero N+1), keeps `attention=False` / `waiting_for=""` on completed threads, and auto-closes open items on thread resolve/archive/completion.
- **HTTP API**: `GET /api/attention/inbox`, `POST /api/attention/<id>/resolve`, `POST /api/attention/<id>/dismiss` (accessible with user session or Bearer API key; enforced by Ergonaut's ownership, `payload_hash`, and `choice_id` validator).
- **CLI**: `ergonaut-remote inbox`, `ergonaut-remote attention-resolve`, `ergonaut-remote attention-dismiss`.
- **Fail-safe crash recovery**: `recover_dead_turns` uses `EscalationLadderPolicy(max_auto_attempts=1)` to auto-retry a crashed turn **only** when recorded tools and the entire active skillset are verified read-only (`turn_is_verified_read_only`), escalating immediately to a blocking `needs_human` `AttentionItem` otherwise or if the retry also crashes. The failed call stores a durable `metadata.dead_turn_retry_outbox` before dispatch. Recovery reconciles pending dispatches and reservations or enqueued tasks older than two minutes, checking child calls and the session turn lock first. Dispatch has a two-publish budget; persistent broker failure or exhausted delivery attempts escalate to blocking human attention. Origin, parent, and attempt metadata follow the retry into its new structured call, so unrelated session calls cannot reset the one-retry limit.

Subject adapters may implement `attention_closed(item, *, closing_subject=False)`
to consume application state inside the item's closing transaction. Schedule any
continuation with `transaction.on_commit`; `closing_subject=True` identifies bulk
subject closure, which should cancel suspended work. Notification sinks remain
independent and run after commit. UUID subject lookups accept both hyphenated and
compact forms; new idempotent UUID subjects use the canonical hyphenated form.

Resolution authorization hooks registered with `register_resolution_authorizer(name,
authorizer)` receive `(item, *, resolved_by, principal)` inside the row lock, before
state, expiry, hash, and payload validation for both resolve and dismiss. Raise
`PermissionError` to deny access without exposing item state; remove hooks with
`unregister_resolution_authorizer(name)`. Choice/payload checks remain resolution
validators. `AttentionInbox.resolve(require_payload_hash=True)` requires callers
to provide a matching hash whenever the locked item has one. Ergonaut's API treats
an empty hash as omitted, so it only succeeds for items without a hash.
