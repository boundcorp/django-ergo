# Assistants, Bot-Free Toolkits & Spend-Guard Hardening

This guide documents the declarative `Assistant` / `StructuredAssistant` API,
bot-free `@tool` + `FunctionToolkit`, strict provider credential env isolation,
rolling 7-day spend windows, `zero_cash_mode`, and cost ledger extensions.

---

## 1. `Assistant` / `StructuredAssistant` (`django_ergo.assistants`)

`Assistant` (aliased as `StructuredAssistant`) wraps
`django_ergo.conversation.structured` (`StructuredCallSpec`,
`run_structured_call`, `revise_structured_call`) with a declarative API suited
to Django views, Celery workers, and async services.

### Declarative usage

```python
from pydantic import BaseModel
from django_ergo.assistants import Assistant, FunctionToolkit, tool


class Plan(BaseModel):
    title: str
    steps: list[str]


@tool(description="Look up recent release notes")
def release_notes(service: str, limit: int = 5) -> list[str]:
    ...


class ReleasePlanner(Assistant):
    kind = "release_planner"
    instructions = "Draft a concise, verified release plan."
    output = Plan
    tier = "medium"          # small | medium | large | xlarge (or explicit model="...")
    max_tokens = 2000        # propagated even to caller-supplied Engine instances
    max_validation_retries = 2
    toolkits = [FunctionToolkit([release_notes])]


# Synchronous (safe in WSGI, Celery workers, AND inside running ASGI event loops)
result = ReleasePlanner().run_sync("Plan v2.4 rollout", user=user)
result = ReleasePlanner().run("Plan v2.4 rollout", user=user)  # delegates to run_sync()

# Asynchronous (ASGI views, async pipelines)
result = await ReleasePlanner().arun("Plan v2.4 rollout", user=user)

# Follow-up revision
revised = ReleasePlanner().revise_sync(result.call, "Drop the canary step")
revised = ReleasePlanner().revise(result.call, "Drop the canary step")
revised = await ReleasePlanner().arevise(result.call, "Drop the canary step")
```

Key guarantees:

- **WSGI, Celery, and ASGI-safe `run_sync()` / `revise_sync()`**: calling
  `.run_sync()` / `.run()` or `.revise_sync()` / `.revise()` works in
  synchronous WSGI views, Celery workers, AND inside an already-running
  `asyncio` event loop (such as ASGI). When a loop is already running on the
  current thread, the coroutine executes in a dedicated worker thread that
  propagates `contextvars.Context` (so `zero_cash_mode` and similar ContextVars
  carry through) and closes Django DB connections before exiting.
- **Model & tier resolution**: accepts `model` (`"google/gemini-2.5-flash"`,
  `"claude/claude-sonnet-5-5"`, `"openai/gpt-6-luna"`, or bare model names),
  `tier` (`small`, `medium`, `large`, `xlarge`, plus aliases `low`/`high` and
  `auto/<tier>`, overridable via `DJANGO_ERGO["ASSISTANT_TIER_MODELS"]`), or an
  explicit `engine_spec` / `engine`.
- **Scoped `max_tokens` and `thinking_level` / `thinking_budget`**: when
  configured on the `Assistant` or per call, `_scoped_max_tokens` and
  `_scoped_thinking` apply them for the call duration and restore caller-supplied
  `Engine` attributes afterward. Explicit `thinking_budget=0` is preserved via
  `is not None` checks (never truthiness) to disable thinking (`thinkingBudget: 0`
  on Gemini 2.5 Flash / Flash-Lite, `thinking={"type": "disabled"}` on Claude).
  Negative integers and booleans are rejected.
- **Dynamic per-call `response_model` override**: pass `response_model=OtherModel`
  to `build_spec()`, `arun()`, `run()`, `run_sync()`, `arevise()`, `revise()`,
  or `revise_sync()` to override the output schema for a single call without
  mutating `self.output`. Conflicting `response_model` + `output_parser` raises
  `ValueError`.
- **Bounded `max_validation_retries`**: caps Pydantic / `output_parser` retry
  attempts in `0..MAX_VALIDATION_RETRIES` (default `2` on `Assistant`; `None`
  on legacy `StructuredCallSpec` to preserve existing behavior), feeding
  `ValidationError` details back to the model while retaining token counts from
  every failed attempt.

### Native Multimodal Input (`MediaPart`)

Pass raw bytes or URIs with explicit MIME types via `MediaPart` (exported from
`django_ergo.assistants` and `django_ergo.conversation.structured`) using either
`media=[...]` or a list-of-parts `message`:

```python
from django_ergo.assistants import Assistant, MediaPart

result = await Assistant(kind="reviewer", output=Review).arun(
    "Compare the cover image and PDF draft.",
    media=[
        MediaPart(data=png_bytes, mime_type="image/png"),
        MediaPart(uri="gs://my-bucket/draft.pdf", mime_type="application/pdf"),
    ],
)

# List-of-parts message is also supported:
result = await Assistant(kind="reviewer", output=Review).arun(
    ["Inspect this page:", MediaPart.from_uri("https://example.com/p1.png", "image/png")]
)
```

- Validates non-empty `mime_type` and mutually exclusive `data` (`bytes`) vs
  `uri` (`str`).
- **Gemini (`google_wire` / `GoogleAPIEngine`)**: bytes map to `inlineData`;
  URIs map natively to `fileData: {"mimeType": ..., "fileUri": ...}` (never
  degraded to `[image: ...]` text).
- **Claude (`ClaudeAPIEngine`)**: maps natively to `image` / `document` blocks
  with `base64` or `url` sources.

### Pluggable `SpendHook`, `UncertainTransportError` & Per-Attempt Telemetry

Attach a sync or async `SpendHook` to gate calls before any network I/O and
reconcile usage afterward:

- `before_call(context: SpendContext)` may return a reservation token, return
  `SpendCheckResult(allowed=True/False, reason=..., reservation=...)`, or raise
  `SpendDeniedError`. A denied call records a `StructuredCall` with
  `status="failed"` and `error_category="spend"` without invoking the engine.
- `after_call(context: SpendContext, result)` receives `context.record` (a
  typed `SpendRecord` snapshot with aggregate tokens covering all attempts
  including schema-repair retries, status, model, `cost_usd`, and `attempts`)
  and `context.attempts` (matching `result.attempts`).
- `on_uncertain_error(context: SpendContext, error)` (optional) runs when
  `UncertainTransportError` occurs (such as a post-dispatch read timeout,
  connection drop, or engine raising `UncertainTransportError`). These failures
  enforce **zero automatic retries** (neither transport nor schema-repair retry)
  so providers are never double-billed; if the hook does not define
  `on_uncertain_error`, dispatch falls back to `on_error(context, error)`.
- `on_error(context: SpendContext, error)` runs on ordinary unexpected errors.

Each LLM call attempt is captured as an `AttemptTelemetry` record (exported from
`django_ergo.assistants` and `django_ergo.conversation.structured`) on
`StructuredCallResult.attempts`, `SpendRecord.attempts`, and
`SpendContext.attempts` with `attempt_number`, `kind` (`"initial"`,
`"transport_retry"`, or `"schema_repair"`), `provider`, `model`, `receipt`,
`input_tokens`, `output_tokens`, `cached_tokens`, `thinking_tokens`,
`succeeded`, `error_type`, and `status_code`. Transient 429/503 retries are
recorded distinctly as `"transport_retry"`, while Pydantic/parser correction
turns are recorded as `"schema_repair"`.

---

## 2. Bot-Free `@tool` + `FunctionToolkit` (`django_ergo.conversation.toolkit`)

`@tool`, `ToolDef`, and `FunctionToolkit` live in
`django_ergo.conversation.toolkit` (also re-exported from
`django_ergo.assistants`) with **zero dependency on `django_ergo.bots`**.

```python
from enum import Enum
from typing import Annotated, Literal
from pydantic import BaseModel, Field
from django_ergo.conversation.toolkit import FunctionToolkit, tool


class Priority(str, Enum):
    LOW = "low"
    HIGH = "high"


class TicketFilter(BaseModel):
    project: str
    open_only: bool = True


@tool
async def list_tickets(
    flt: TicketFilter,
    priority: Priority = Priority.LOW,
    sort: Literal["asc", "desc"] = "desc",
    limit: Annotated[int, Field(ge=1, le=50, description="Maximum tickets")] = 10,
) -> dict:
    """List matching tickets.

    Args:
        flt: Filter criteria for tickets.
        sort: Sort direction.
    """
    ...


kit = FunctionToolkit([list_tickets])
```

- **Full JSON Schema inference**: supports Pydantic `BaseModel` (including
  nested `$defs` and automatic dict-to-model validation/coercion at call time),
  `Enum` (with value-to-member coercion), `Literal`, `Annotated` (plain string
  descriptions and Pydantic `Field` / `annotated_types` constraints), `Optional`,
  `Union` (`anyOf`), `list`/`set`/`tuple`/`dict`, defaults, and Google-style or
  Sphinx-style docstring parameter descriptions.
- **Sync and async callables**: `execute_tool()` runs sync tools directly and
  bridges `async def` tools via `async_to_sync`; `aexecute_tool()` executes
  natively in async code.
- **100% `django_ergo.bots.tools` compatibility**: `BotTool`, `bot_tool`,
  `FunctionToolkit`, `ToolContext`, `check_arguments`, `page_action`,
  `bot_task`, and `bot_context` remain exported from `django_ergo.bots.tools`
  as thin wrappers delegating to `django_ergo.conversation.toolkit`.

---

## 3. Packaging & Strict API-Key Env Isolation

### Packaging (`pyproject.toml`)

- `pydantic>=2.0` is now a core `[project].dependencies` requirement alongside
  `django>=5.0` and `django-environ`.
- Optional provider/runtime extras:
  - `django-ergo[google]` (`httpx`)
  - `django-ergo[claude]` (`anthropic`)
  - `django-ergo[openai]` (`openai<3`, `httpx`)
  - `django-ergo[celery]` (`celery>=5.3`)

### Host-wide credential env selectors (`DJANGO_ERGO`)

In `settings.py`, `GEMINI_API_KEY_ENV` and `ANTHROPIC_API_KEY_ENV` mirror
`OPENAI_API_KEY_ENV`:

```python
DJANGO_ERGO = {
    "OPENAI_API_KEY_ENV": "MY_APP_OPENAI_KEY",
    "GEMINI_API_KEY_ENV": "MY_APP_GEMINI_KEY",
    "ANTHROPIC_API_KEY_ENV": "MY_APP_ANTHROPIC_KEY",
}
```

Strict fail-closed isolation (zero ambient fallback):

- **`GoogleAPIEngine` & `google_wire`**: when `config["api_key_env"]` or
  `DJANGO_ERGO["GEMINI_API_KEY_ENV"]` is non-empty, ONLY that environment
  variable is read. Ambient `GEMINI_API_KEY` and `GOOGLE_API_KEY` are never
  consulted; a missing or empty value raises `AuthenticationError`. When both
  selectors are empty, legacy `GEMINI_API_KEY` -> `GOOGLE_API_KEY` behavior
  applies.
- **`ClaudeAPIEngine`**: when `config["api_key_env"]` or
  `DJANGO_ERGO["ANTHROPIC_API_KEY_ENV"]` is non-empty, ONLY that environment
  variable is read. A missing or empty value raises `AuthenticationError`
  before `AsyncAnthropic` is constructed, and when present an explicit
  `api_key=...` argument is always passed to `AsyncAnthropic` so the SDK cannot
  silently fall back to ambient `ANTHROPIC_API_KEY`.
- **`transport_identity`**: reflects the active `api_key_env` (per-engine or
  host-wide) for both Google and Claude engines.

---

## 4. Spend-Guard Extensions (`rolling_7d` & `zero_cash_mode`)

### Rolling 7-day budget period (`ROLLING_7D = "rolling_7d"`)

`django_ergo.conversation.weekly_budgets` and `spend_guard` now support
`rolling_7d` alongside `cumulative` and `iso_week_utc`:

- Counts priced spend whose attempt started within the sliding UTC window
  `[now - timedelta(days=7), now]`.
- Preserves the fail-closed invariant: unresolved (`pending`) or `unknown`
  exposure from *any* earlier time continues to consume availability until
  reconciled.
- Supported in `totals()`, `validate_pool_period()`, `spent_and_reserved()`,
  `family_spent_and_reserved()`, `Terms`, `reserve()`, and
  `bots.pools.save_pool_budget()`.

### `zero_cash_mode` ContextVar guard

`zero_cash_mode(enabled: bool = True)` and `is_zero_cash_mode() -> bool` live
in `django_ergo.conversation.spend_guard` and are re-exported from
`django_ergo.assistants`.

```python
from django_ergo.assistants import is_zero_cash_mode, zero_cash_mode

with zero_cash_mode():
    assert is_zero_cash_mode() is True
    # Any paid dispatch raises SpendDenied before HTTP/SDK I/O.
```

While active, `paid_dispatch_problem()`, `check_unguarded_dispatch()`,
`reserve()`, and `MeteredGuard.call()` all refuse immediately with
`SpendDenied` before any external HTTP or SDK call can execute.

---

## 5. Cost Ledger Extensions (`django_ergo.costs`)

- **Nullable `CostOperation.owner` (migration `0076_costoperation_nullable_owner`)**:
  allows background/system operations without a Django `User` while retaining
  `on_delete=models.PROTECT`.
- **Strict authorization preserved**:
  - User-owned operations (`owner is not None`) keep 100% identical owner and
    cross-tenant enforcement.
  - System-owned operations (`owner=None`) require explicit `actor=SYSTEM_ACTOR`
    or `system=True` (with `owner=None`; regular non-superuser accounts cannot
    write or read `owner=None` rows, and `SYSTEM_ACTOR` cannot read or write
    user-owned rows).
- **Idempotent adapters (`django_ergo.costs.adapters`)**:
  - `record_structured_call(...)`: maps a `StructuredCall` into
    `CostOperation` / `CostObservation` (`reservation`, `release`, `estimate`,
    `unknown`, token buckets, `project_ref`, `job_ref`, `bot_name`), supporting
    both user-owned and explicit system-owned calls.
  - `record_standalone_cost(...)`: records standalone model or API calls
    (supporting `project_ref`, `job_ref`, `bot_name`, `provider`,
    `account_ref`, `model`, normalized tokens, reservation/release/estimate/unknown,
    and nullable/system owner) for both metered standalone calls and future
    `DecisionAssistant` runs.
  - `summarize_costs(...)` supports filtering by `bot_name`, `project_ref`, and
    `job_ref`.

---

## 6. `pgvector` Coupling & Import Hygiene

- `django_ergo.assistants`, `django_ergo.conversation.toolkit`,
  `django_ergo.conversation.spend_guard`, and `django_ergo.costs` (and
  `django_ergo.costs.types`) do **not** import `pgvector` at module import
  time.
- `django_ergo.models` and the existing 75 migrations in
  `django_ergo.migrations` remain unchanged and require PostgreSQL + `pgvector`
  when installing the full legacy `django_ergo` app. Lightweight consumers
  (such as `django_ergo.knowledge` or pure schema/toolkit/spend-guard code) can
  import the new modules without `pgvector` installed.

---

## 7. Ergonaut 8-Site Backward-Compatibility Audit

All 8 existing `StructuredCallSpec` / `run_structured_call` call sites remain
100% backward compatible (`StructuredCallSpec.max_validation_retries` defaults
to `None`, legacy signatures are unchanged, and `_scoped_max_tokens` only
applies when `spec.max_tokens` is set):

| # | Call site | `kind` / usage | Compatibility status |
|---|-----------|----------------|----------------------|
| 1 | `ergonaut/ergonaut/api/illustrate.py` | `illustrate_suggest`, `illustrate_generate` (`async_to_sync(run_structured_call)`) | Unchanged; `_scoped_max_tokens` also honors `spec.max_tokens` cleanly on explicit engines. |
| 2 | `src/django_ergo/bots/runtime.py` | `new_thread_metadata` & chat turns (`await run_structured_call`) | Unchanged; `max_validation_retries=None` keeps existing turn bounds. |
| 3 | `src/django_ergo/bots/routing.py` | `routing_rules` compiler (`await run_structured_call`) | Unchanged; `RoutingRules` validation behavior preserved. |
| 4 | `src/django_ergo/conversation/chat_reply.py` | `chat_reply_spec()` (`ChatReply` / `UpdatingChatReply`) | Unchanged; custom `output_tool_name`, `text_output`, and `output_check` intact. |
| 5 | `src/django_ergo/conversation/compaction.py` | `compaction` summarizer (`CompactionSummary`) | Unchanged; private/public compaction engine resolution intact. |
| 6 | `src/django_ergo/conversation/delegate.py` | Delegated agy turns invoked from `run_structured_call` | Unchanged; MCP bridge and toolkit dispatch unaffected. |
| 7 | `src/django_ergo/plugins/attachments.py` | `attachment_look` (`output_parser=str`, `max_turns=1`) | Unchanged; single-turn attachment inspection preserved. |
| 8 | `src/django_ergo/plugins/browser.py` | `browser_task` (`Watched(FunctionToolkit)` subclass + `TaskReport`) | Unchanged; `bots.tools.FunctionToolkit` subclassing and `execute_tool` override preserved. |
