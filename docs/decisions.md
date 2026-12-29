# Assistants & Decisions API

`django_ergo.assistants` and `django_ergo.decisions` present structured
generative calls and Google Decisions API (`gemini-decision-2`) rubric calls as
one cohesive **Assistant** family:

- **`Assistant`** (alias **`StructuredAssistant`**) — declarative wrapper over
  `StructuredCallSpec` / `run_structured_call` for generative structured output
  and tool loops.
- **`DecisionAssistant`** — declarative sibling for Google Decisions API
  (`POST https://generativelanguage.googleapis.com/v1beta/decisions`) calibrated
  boolean, rubric-score, and single-choice evaluations.
- **`SpendHook`** (`SpendContext`, `SpendDeniedError`) — shared pluggable
  admission and reconciliation hook for both `Assistant` and
  `DecisionAssistant` (for example, enforcing a rolling weekly dollar cap across
  generative and decision calls).

All existing `django_ergo.conversation.structured.StructuredCallSpec` and
`run_structured_call` callers remain 100% backward-compatible.

---

## Ergonaut `StructuredCallSpec` DX Audit

Before introducing `django_ergo.assistants`, we audited every existing
`StructuredCallSpec` / `run_structured_call` call site across `django-ergo` and
`ergonaut`:

- `ergonaut/ergonaut/api/illustrate.py` (`_suggest`, `_generate_spec`)
- `src/django_ergo/plugins/attachments.py` (`AttachmentsPlugin.look`)
- `src/django_ergo/plugins/browser.py` (`BrowserPlugin.run_task`)
- `src/django_ergo/bots/routing.py` (`compile_routing`, `ensure_compiled`)
- `src/django_ergo/bots/runtime.py` (`Bot.thread_metadata`, `Bot.ask`)
- `src/django_ergo/conversation/chat_reply.py` (`chat_reply_spec`)
- `src/django_ergo/conversation/compaction.py` (`structured_summarizer`)
- `src/django_ergo/conversation/structured.py`, `engines/google_api.py`,
  `engines/google_spend.py`, `pricing.py`

### Concrete Gaps Observed & Improvements Shipped

1. **Repeated `async_to_sync(run_structured_call)` boilerplate in sync Django
   views, tools, and Celery tasks** (`illustrate.py`, `attachments.py`,
   `browser.py`, `routing.py`).
   - *Fix*: `Assistant` and `DecisionAssistant` provide first-class synchronous
     `.run(...)` AND asynchronous `await .arun(...)`. Calling `Assistant.run()`
     from inside a running asyncio event loop raises a clear `RuntimeError`
     guiding callers to `await assistant.arun(...)`.
2. **`spec.max_tokens` silently ignored when an explicit `engine` is passed**
   (`illustrate.py:361` worked around this by mutating `engine.max_tokens`
   directly without restoring it).
   - *Fix*: `_scoped_max_tokens` in `structured.py` applies `spec.max_tokens`
     for the duration of the call even on caller-supplied engines and restores
     the previous value in `finally`.
3. **Ad-hoc inline `StructuredCallSpec` construction** repeated across call
   sites with no declarative class/instance pattern or shared model/tier
   shorthand.
   - *Fix*: `Assistant` supports both direct instantiation and declarative
     subclassing, with `model=` (`"gemini-2.5-flash"`, `"claude/claude-sonnet-5-5"`,
     etc.), `tier=` (`"small"`, `"medium"`, `"large"`, `"xlarge"`, configurable
     via `DJANGO_ERGO["ASSISTANT_TIER_MODELS"]`), and `.spec` / `.build_spec()`.
4. **Validation retries conflated with `max_turns`**. Invalid `submit_output` or
   `output_parser` outputs looped until `max_turns` was exhausted (which can be
   up to 100 turns in tool-enabled sessions).
   - *Fix*: `StructuredCallSpec.max_validation_retries` (optional `None` for
     legacy callers) and bounded `Assistant.max_validation_retries` (default `2`,
     validated `0 <= n <= 10`) fail fast with `error_category="validation"` once
     the retry budget is exceeded.
5. **No shared external spend/ledger hook**. `google_spend.py` / `spend_guard`
   is coupled to Ergonaut's `providers.yaml` metered pools, leaving host apps
   with rolling caps (e.g. a `$40/wk` cap across generative + decision calls)
   without a clean admission/reconciliation seam.
   - *Fix*: Shared `SpendHook` protocol (`before_call`, `after_call`,
     `on_error`) wired into both `Assistant` and `DecisionAssistant`.

---

## Generative `Assistant`

```python
from pydantic import BaseModel
from django_ergo.assistants import Assistant, DecisionAssistant


class Plan(BaseModel):
    title: str
    steps: list[str]


class PlannerAssistant(Assistant):
    kind = "planner"
    instructions = "Break the request into concise, actionable steps."
    output = Plan
    tier = "medium"
    max_tokens = 2000
    max_validation_retries = 2


# Synchronous (Django views, Celery tasks, management commands)
result = PlannerAssistant().run("Launch Decisions API", user=user)

# Asynchronous (ASGI views, async bot turns)
result = await PlannerAssistant().arun("Launch Decisions API", user=user)
```

`Assistant` can also be instantiated directly (`Assistant(kind=..., instructions=..., output=..., model="google/gemini-2.5-flash", ...)`). `StructuredAssistant` is exported as an alias of `Assistant`.

---

## Decisions API (`django_ergo.decisions`)

`django_ergo.decisions` implements the Google Decisions API
(`POST https://generativelanguage.googleapis.com/v1beta/decisions`, default
model `gemini-decision-2`, priced at `$0.10 / 1M` input tokens in
`django_ergo.pricing.DEFAULT_PRICES`).

### Question & Answer Primitives

- **`BinaryQuestion(instructions)`** (alias **`NoulQuestion`**) -> wire
  `{"type": "noul", "instructions": ...}` -> **`BinaryAnswer(noul, confidence)`**
  (alias **`NoulAnswer`**, with `.probability` returning `.noul`).
- **`ScoreQuestion(instructions, criteria=[...])`** (2..255 ordered rubric
  levels) -> wire `{"type": "score", "instructions": ..., "criteria": [...]}` ->
  **`ScoreAnswer(score, probabilities, level_count, legend, confidence)`** with:
  - `.normalized_score` — expected score scaled to `[0.0, 1.0]`
  - `.top_level_index` — 0-based index of highest-probability level
  - `.one_based_score` — continuous expected score on `1..N`
  - `.one_based_level` — 1-based index of highest-probability level
- **`ChoiceQuestion(instructions, criteria={key: desc, ...})`** (2..255 options;
  option keys 1..128 chars, `<= 512` UTF-8 bytes, no leading/trailing spaces or
  control chars) -> **`ChoiceAnswer(choice, probabilities, confidence)`**.

Question keys must match `^[A-Za-z0-9_-]{1,64}$`, with 1..1000 questions per
request.

### Multimodal Inputs

Pass either a non-empty `str` or a non-empty sequence of typed input blocks:

- `DecisionTextInput(text)`
- `DecisionImageInput(data, mime_type="image/png", resolution="medium", label=None)`
  (accepts `bytes`/`bytearray`/`memoryview` or strict base64 `str`; enforces
  20 MiB per-image and total-image caps)
- `DecisionVideoInput(data, mime_type="video/mp4", label=None)` (4 MiB cap)
- `DecisionAudioInput(data, mime_type="audio/wav", label=None)` (4 MiB cap)

### Deterministic Rubric Hashing

```python
from django_ergo.decisions import BinaryQuestion, compute_rubric_hash

rubric_hash = compute_rubric_hash(
    {"safe": BinaryQuestion("Is this text safe for children?")},
    model="gemini-decision-2",
)
```

`compute_rubric_hash` returns a 64-character SHA-256 hex digest of canonical
JSON (`sort_keys=True`, compact separators) over `{"model", "questions"}`. It is
invariant to dictionary insertion order and changes whenever the model, question
keys, instructions, or criteria change.

### `DecisionAssistant`, `DecisionSpec`, and Runners

```python
from django_ergo.assistants import DecisionAssistant
from django_ergo.decisions import BinaryQuestion, ChoiceQuestion, ScoreQuestion


class StoryRubricAssistant(DecisionAssistant):
    kind = "story_rubric"
    questions = {
        "child_safe": BinaryQuestion("Is this story safe for ages 5-8?"),
        "tone": ChoiceQuestion(
            "What is the primary tone of this story?",
            criteria={
                "gentle": "Warm, calm, reassuring tone.",
                "playful": "Lighthearted, funny, energetic tone.",
                "tense": "Suspenseful, scary, or anxious tone.",
            },
        ),
        "clarity": ScoreQuestion(
            "How clear and coherent is the narrative?",
            criteria=[
                "Confusing or incoherent",
                "Mostly understandable with gaps",
                "Clear, engaging, and well-paced",
            ],
        ),
    }


result = StoryRubricAssistant().run(story_text, user=user)
if result.ok:
    result["child_safe"].probability
    result["tone"].choice
    result["clarity"].one_based_score
    result.call_id  # UUID of the persisted DecisionCall row
```

For lower-level or dynamic rubrics, use `DecisionSpec` with
`run_decision_call(spec, input_data, ...)` (sync) or
`await arun_decision_call(spec, input_data, ...)` (async).

### Credentials & Security Defaults

- API key resolution order at send time (never stored in repr, logs, or errors,
  and redacted from error messages):
  1. Explicit `api_key` on `GeminiDecision2Client`
  2. Injectable `credential_resolver` callable
  3. `settings.DJANGO_ERGO["DECISIONS_API_KEY"]`
  4. `settings.DJANGO_ERGO["GOOGLE_API_KEY"]`
  5. `GEMINI_API_KEY` environment variable
  6. `GOOGLE_API_KEY` environment variable
- Endpoint validation fails closed to
  `https://generativelanguage.googleapis.com/v1beta/decisions` (port 443, no
  userinfo/query/fragment) unless `allow_custom_endpoint=True` is explicitly
  passed (which still blocks private inference hosts via
  `assert_public_endpoint`).
- Requests send `x-goog-api-key`, `follow_redirects=False`, `trust_env=False`.

---

## Audit Persistence (`DecisionCall`) & `SpendHook`

Every persisted call creates a `DecisionCall` row (in `django_ergo`, viewable
read-only in Django admin) capturing `kind`, `rubric_hash`, `model`, `user`,
`input_tokens`, `input_tokens_by_modality`, `output_tokens`,
`estimated_cost_usd`, `latency_ms`, `ok`, `error_code`, `error_message`,
`http_status`, `answers_json`, and `metadata`. Network I/O runs strictly outside
any database transaction.

### Rolling Weekly Cap Example (`SpendHook`)

```python
from datetime import timedelta
from decimal import Decimal
from django.db.models import Sum
from django.utils import timezone
from django_ergo.assistants import SpendContext, SpendDeniedError
from django_ergo.decisions.models import DecisionCall


class RollingWeeklyCapHook:
    def __init__(self, weekly_cap_usd: Decimal = Decimal("40.00")):
        self.weekly_cap_usd = weekly_cap_usd

    def before_call(self, context: SpendContext):
        cutoff = timezone.now() - timedelta(days=7)
        spent = (
            DecisionCall.objects.filter(created_at__gte=cutoff)
            .aggregate(total=Sum("estimated_cost_usd"))
            .get("total")
            or Decimal("0")
        )
        if spent >= self.weekly_cap_usd:
            raise SpendDeniedError(
                f"Weekly spend cap of ${self.weekly_cap_usd} reached (${spent})"
            )
        return {"spent_at_admission": spent}

    def after_call(self, context: SpendContext, result) -> None:
        # Reconcile actual cost in an external ledger if desired.
        pass

    def on_error(self, context: SpendContext, error: BaseException) -> None:
        # Release any pre-reserved amount if an unexpected exception occurs.
        pass
```

When `before_call` raises `SpendDeniedError`:

- **`DecisionAssistant` / `run_decision_call`** skips network I/O, returns a
  fail-closed `DecisionResult(ok=False, error_code=DecisionErrorCode.SPEND_DENIED, ...)`,
  and still persists the `DecisionCall` audit row when `persist=True`.
- **`Assistant`** skips the model call and returns a failed
  `StructuredCallResult` (`result.ok is False`,
  `result.call.error_category == "spend"`).

---

## `$0` Offline Testing

Tests never need live API keys or network access:

1. **`FakeDecisionClient`** (alias **`StubDecisionClient`**) — drop-in sync +
   async test double that validates inputs/rubrics, computes `rubric_hash` and
   `estimated_cost_usd`, and records calls in `.calls`:

   ```python
   from django_ergo.decisions import BinaryAnswer, FakeDecisionClient

   fake = FakeDecisionClient(
       answers={"child_safe": BinaryAnswer(noul=0.96, confidence=0.96)},
       input_tokens=150,
   )
   result = StoryRubricAssistant().run("Once upon a time...", client=fake)
   assert result.ok
   assert len(fake.calls) == 1
   ```

2. **`httpx.MockTransport`** — pass `transport=` (sync) or `async_transport=`
   (async) to `GeminiDecision2Client` to exercise full wire serialization,
   header handling, HTTP error classification, and strict response parsing
   without touching the network. Caller-supplied transports are wrapped in a
   non-closing proxy so they remain reusable across requests.
