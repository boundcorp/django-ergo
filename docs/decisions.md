# Decisions assistants

`django_ergo.decisions` evaluates reusable rubrics using Google's
`gemini-decision-2` Decisions endpoint. It shares the spend-hook and cost-ledger
contracts of `django_ergo.assistants`; the generative Assistant API is unchanged.
There is no enablement flag. Install the `google` extra for HTTP transport, run
migrations through `0077_decisioncall`, and configure a credential.

## Typed questions and inputs

```python
from django_ergo.decisions import (
    BinaryQuestion, ChoiceQuestion, ScoreQuestion, DecisionAssistant,
    DecisionImageInput, DecisionTextInput,
)

class StorySafety(DecisionAssistant):
    kind = "story_safety"
    questions = {
        "safe": BinaryQuestion("Is this story appropriate for young children?"),
        "quality": ScoreQuestion("Rate the narrative", ["poor", "fair", "good", "excellent"]),
        "tone": ChoiceQuestion("Choose the tone", {"calm": "calm", "exciting": "exciting"}),
    }

result = StorySafety().run(
    [DecisionTextInput("A bunny found a carrot."), DecisionImageInput(png_bytes)],
    user=user,
    metadata={"project_ref": "storytime", "job_ref": "story-42"},
)
if result.ok:
    probability_safe = result["safe"].probability
    quality = result["quality"].normalized_score
    tone = result["tone"].choice
```

`NoulQuestion` / `NoulAnswer` alias `BinaryQuestion` / `BinaryAnswer`. Binary
answers expose calibrated `noul` / `probability`; score answers expose the
expected zero-based `score`, `normalized_score`, `top_level_index`, and
`one_based_score` / `one_based_level`; choice answers expose `choice` and option
`probabilities`. Optional `confidence` is retained. The transport validates
answer keys, answer types, ranges and distributions and redacts credentials
from errors. Failures return `DecisionResult(ok=False, error_code=...,
error_message=...)`; unexpected programming errors and raised
`UncertainTransportError`s propagate after accounting and hooks run.

A `DecisionInput` is a string or an ordered sequence of `DecisionTextInput`,
`DecisionImageInput`, `DecisionVideoInput`, `DecisionAudioInput`, and
`DecisionURIInput` blocks. Image input accepts bytes or strict base64. Audio and
video accept bytes. Image MIME type/resolution and raw payload size are
validated, including the total image size. Labels become text blocks. URI
inputs contain `uri`, `mime_type`, `modality` (`image`, `video`, `audio`) and
`resolution`; supported URI schemes are `https` and `gs`. Use immutable,
content-addressed URIs when replay correctness matters: a URI fingerprint
identifies the URI attributes, without downloading its contents.

`DecisionSpec(kind=..., questions=...)` is immutable. Its `rubric_hash` is a
SHA-256 digest of model and normalized questions. Instantiate an assistant
directly, subclass it, or use `run_decision_call(spec, input_data, ...)` /
`await arun_decision_call(spec, input_data, ...)`. `assistant.build_spec(...)`
returns a derived specification with overrides.

## Credentials and isolation

Resolution happens at send time. An explicit `GeminiDecision2Client(api_key=...)`
argument takes precedence. If `DJANGO_ERGO["GEMINI_API_KEY_ENV"]` names an
environment variable (for example `STUDIO_GEMINI_API_KEY`), **only that variable**
is read. A missing or blank selected variable yields `missing_credentials`;
ambient `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `DECISIONS_API_KEY`, settings keys,
and credential resolvers cannot bypass that isolation.

When the selector is empty, the order is explicit `api_key`, an explicitly
supplied `credential_resolver`, `DJANGO_ERGO["DECISIONS_API_KEY"]`,
`GEMINI_API_KEY`, then `GOOGLE_API_KEY`. An explicit blank API key refuses
credentials instead of falling back. Environment `DECISIONS_API_KEY` and
settings `GOOGLE_API_KEY` are not credential fallbacks.

The default endpoint is
`https://generativelanguage.googleapis.com/v1beta/decisions`. Host, scheme,
port and path are checked; redirects and environment proxy discovery are
disabled. Custom public endpoints require `allow_custom_endpoint=True` and HTTPS. Hosts
are IDNA-normalized before the private-provider policy check; localhost and
non-public IP literals are refused. Userinfo, whitespace, query strings and
fragments (including empty `?` or `#` suffixes) are forbidden. Custom transports
and HTTP clients must have automatic transport retries disabled.
Request fingerprints contain no API key or credential configuration.

## Reservation, spend hooks and ledgers

The tariff is $0.10 per million input tokens and $0 for output. Both
`price_for("gemini-decision-2")` and
`exact_price("google", "gemini-decision-2")` contain that tariff, and provider
routes can declare `price: {input: 0.10, cached: 0.10, output: 0.0}`.
Live Decisions calls require the exact input-only tariff.

The exported reservation floors per media block are:

| Modality | Token upper-bound floor |
| --- | ---: |
| Image (`IMAGE_TOKEN_UPPER_BOUND`) | 16,384 |
| Video (`VIDEO_TOKEN_UPPER_BOUND`) | 32,768 |
| Audio (`AUDIO_TOKEN_UPPER_BOUND`) | 16,384 |

`estimate_worst_case_input_tokens(input_data, questions, model=...)` reserves
at least these modality bounds, eight tokens per raw media byte when larger,
1,024 text/transport overhead tokens (`TEXT_TOKEN_UPPER_BOUND`), and the complete
ASCII-escaped JSON body size, including questions and labels. It does not
use a characters-divided-by-four text heuristic. URI blocks use their modality
bound. `estimate_worst_case_cost_usd(...)` prices the resulting input bound.

For every uncached live chunk, the high-level runner:

1. Checks `zero_cash_mode` and caller transaction state; invokes
   `SpendHook.before_call` with `SpendContext.estimated_cost_usd` set to the bound.
   Hooks may raise `SpendDeniedError` or return a denied `SpendCheckResult`.
2. In a short transaction, locks the shared Google budget family, verifies the
   paid-dispatch latch, checks the rolling seven-day Gemini cap, and creates a
   pending `InferenceRequest` and standalone cost reservation. When `persist`
   is true, it also creates the pending `DecisionCall`. This transaction commits
   **before HTTP dispatch**.
3. Sends exactly one request, outside all runner-owned transactions. A
   caller-owned `transaction.atomic()` or disabled autocommit refuses live
   dispatch; move the call outside the transaction (including `ATOMIC_REQUESTS`
   views). The low-level HTTP client also rejects atomic and zero-cash dispatch.
4. Settles in a separate transaction. Known usage records priced spend and a
   cost-ledger release/estimate. Missing usage keeps the **entire reservation**
   with `cost_status="unknown"` and `cost_usd=None`. Timeouts, connection resets,
   cancellations and raised transport errors also retain the entire hold.
   There are **zero automatic retries**, including on uncertain transport errors.
5. Invokes `after_call` for returned results, `on_uncertain_error` for uncertain
   transport outcomes, and `on_error` for pre-dispatch failures or ordinary fake
   client exceptions. The uncertain hook falls back to `on_error` when absent,
   matching the shared hook contract. Hook implementations must preserve their
   own holds when usage/outcome is unknown. `SpendContext.record` carries the
   reconciled `SpendRecord`.

`DJANGO_ERGO["GEMINI_WEEKLY_BUDGET_USD"]` defaults to `"40"`. The check uses
`weekly_budgets.totals(..., period="rolling_7d")` over the shared Google
`InferenceRequest` ledger; standalone Gemini `StructuredCall` costs without a
linked inference request also count, without double counting guarded calls.
Priced requests roll out after seven days; unresolved holds remain counted
regardless of age. This cap is checked by every live Decisions caller and is
not a separate allowance per rubric, assistant, or batch.

Pass `spend_guard=MeteredGuard(...)` on a spec, assistant, or run call to add the
existing grant/envelope/route and provider-family budget checks. Revocation,
current authority, provider/pool switches, route model and exact tariff are
rechecked before dispatch. The client's credential-source identity must match
`guard.transport_identity` when supplied. For named pool accounts, pass the
matching `account_ref` to `GeminiDecision2Client`; inline/opaque credentials
cannot impersonate a guard's named environment source. Supply the same
`spend_hook` used by generative assistants for application-specific shared caps.

`DecisionCall` is exported from `django_ergo.decisions` and
`django_ergo.models`, and has a read-only Django Admin. It stores typed answer
JSON, indexed request fingerprint, replay payload, reservation/cost/status,
usage, latency, HTTP/error information, metadata and the inference-request ID.
The standalone operation key is `decision:<DecisionCall UUID>` when persisted.
`record_standalone_cost` creates `CostOperation` and `CostObservation` records
for reservations, releases, estimates or unknown costs. `user=None` explicitly
uses system ownership; `project_ref` and `job_ref` metadata are propagated.
`persist=False` skips the Decisions audit row/DB replay cache, while **live
spend reservations and cost recording remain mandatory**.

## Zero-cash mode and offline clients

```python
from django_ergo.assistants import zero_cash_mode
from django_ergo.decisions import BinaryAnswer, FakeDecisionClient

fake = FakeDecisionClient(answers={"safe": BinaryAnswer(noul=0.98)})
assistant = DecisionAssistant(
    kind="offline_safety", questions={"safe": BinaryQuestion("Safe?")},
    client=fake, persist=False,
)
with zero_cash_mode():
    result = assistant.run_sync("A bunny found a carrot.")
assert result.ok and result.cost_usd == 0
```

`FakeDecisionClient` and its alias `StubDecisionClient` work in both sync and
async paths without credentials or network. They support static `answers`, a
scripted `results` sequence, a dynamic `handler(input_data, questions, model)`,
or simulated error codes. `.calls` records invocations. Fake results retain
synthetic token counts and the old `estimated_cost_usd` telemetry, but their
actual `cost_usd` and `reserved_usd` are zero; they create no paid inference or
cost observations. With `persist=True`, they create only Decisions audit rows.
With `persist=False` and no DB cache, fake runs require no database queries.
Spend hooks still run for uncached fake calls and receive a zero estimate.

Inside `zero_cash_mode`, live cache misses return `spend_denied` before hooks,
reservations or network. Successful cache replays and fake calls are allowed
at zero cost. Cache results are checked before the live-dispatch denial.

## Replay cache

Caching ships enabled (`use_cache=True`). `request_fingerprint` is SHA-256 over
normalized model, rubric hash, questions and ordered input blocks. Text content
and all MIME/resolution attributes participate; inline media use the digest of
raw bytes, making equivalent raw/base64 image inputs identical. Question-map
order does not change the digest. URI inputs use URI + MIME + resolution.

Successful responses are stored in `DecisionCall.cached_response`. Identical
requests replay without HTTP, spend hooks, new spend reservations, or new cost
observations. Returned results have `replayed=True` / `cached=True`,
`cost_usd=Decimal("0")`, `estimated_cost_usd=Decimal("0")`, and zero billed token
counts. Original answers and rubric hash are retained. Replays do not create a
new audit row and have no new `call_id`; the original audit row retains its
original charge or unknown hold. An unknown-usage success can be replayed,
without releasing its original hold.

DB cache reads are scoped by kind, user and `metadata["project_ref"]` and `metadata["job_ref"]`, and fake
responses cannot replay as live provider results. Set `use_cache=False` or
`replay_cache=False` to bypass caching. A `replay_cache` object with synchronous
`get(key)` / `set(key, payload)` methods, or a mutable mapping such as `{}`, is a
pluggable alternative, including with `persist=False`. Keys include kind,
user, project, live/offline namespace and fingerprint. Use a thread-safe cache
for concurrent callers. Simultaneous identical misses can each reserve and
send; the replay cache does not provide in-flight request deduplication.

## Chunked large rubrics

`max_questions_per_batch=900` is supported on `DecisionSpec`,
`DecisionAssistant`, and both runners. The value must be an integer from 1 to
`MAX_QUESTIONS_PER_REQUEST` (1,000). Specs accept larger total rubrics; the
low-level HTTP client still enforces the 1,000-question wire limit.

A 2,000-question rubric sends ordered chunks of 900, 900 and 200. Each chunk
uses its own fingerprint/cache, committed reservation, hook lifecycle and cost
recording. Answers are reassembled with exact original question keys and
ordering; input/output tokens, modality counts and cost are summed. Unknown
usage or cost keeps the aggregate unknown. `chunk_results` exposes per-chunk
results. The runner stops at the first failed chunk, returns `ok=False` with
`"Chunk N failed: ..."`, and retains completed chunks' answers and accounting.
Unexpected raised errors propagate after their chunk's hold is retained.

## Multimodal ranking

```python
from django_ergo.decisions import Candidate, DecisionVideoInput, rank_candidates

ranking = rank_candidates(
    [Candidate("scene-a", [DecisionImageInput(image_a), DecisionTextInput("Sunrise")]),
     Candidate("scene-b", [DecisionVideoInput(video_b)])],
    "Best composition and fit for the story",
    method="pairwise", confidence_threshold=0.8,
    metadata={"project_ref": "storytime", "job_ref": "rank-42"},
)
if ranking.ok:
    best_id = ranking.ranked[0].id
```

Module exports include `Candidate`, `RankedCandidate`, `RankingResult`,
`rank_candidates` / `rank_candidates_sync`, and `arank_candidates`. The same
methods are available on an assistant, inheriting its client, model, hooks,
guard, metadata, persistence, replay cache and batch size.

- `pairwise` (aliases `all_pairs`, `round_robin`) compares every pair using a
  binary preference question. Wins score 1; low-confidence or equal-probability
  comparisons become ties worth 0.5. Probability margins and mean confidence
  are aggregated per candidate.
- `score` (aliases `multi`, `multi_candidate`) asks a `ScoreQuestion` for each
  candidate using configurable `criteria` (default five quality levels).
  Ranking uses normalized expected scores; low-confidence scores become zero.
- `choice` jointly evaluates all candidates using a single `ChoiceQuestion`
  and ranks their option probabilities. It inherits the 255-choice limit.
  Low-confidence distributions contribute zero scores.

All candidate text/image/video/audio blocks are labeled and presented in stable
input order. IDs must be unique. `confidence_threshold` is a finite number in
[0, 1]; absent provider confidence falls back to binary preference certainty
or the largest score/choice probability. Ties resolve deterministically by
score, wins, margin, mean confidence, candidate ID, then original input index.
`RankingResult.decision` exposes the underlying combined result and errors.
Every ranking call passes through the ordinary runner, inheriting cache,
chunking, zero-cash checks and both ledgers.

## Pre-turn cognitive routing (`PreTurnDecisionRouter`)

`PreTurnDecisionRouter` (`django_ergo.decisions.router`) combines
`DecisionToolkitSelector`, `DecisionRAGRouter`, and optional pluggable
`QuestionGroup` rubrics into a **single batched Stage-1 `DecisionAssistant`
request** before an LLM turn runs, with a strict fail-open budget
(`timeout_seconds=2.0`) and zero `bots`/`pgvector` dependency in the core
library.

### 3-band confidence contract

Both skill selection and RAG store/entry routing evaluate calibrated `BinaryQuestion`
probabilities (`auto_threshold=0.78`, `suggest_threshold=0.45`):

| Band | `mode: auto` (default) | `mode: suggest` | `mode: off` |
| --- | --- | --- | --- |
| `p >= 0.78` (High) | Auto-loads up to `max_auto_skills_per_turn=2` (capped at `max_active_tools=28`) at the **END** of the tool list with `idle_turns=5` sticky TTL; runs strictly `read_only=True` RAG retrievers (capped at `max_preseed_tokens=2500`) and injects synthetic `PreSeedCall` results in the dynamic tail. | Emits lightweight dynamic-tail pointers (`<= 120` tokens) without mutating tool schemas or running retrievers. | No-op (0 calls). |
| `0.45 <= p < 0.78` (Medium) | Emits compact 1-line hints (`Available skills if needed: ...` / `Matching references: ...`, strictly `<= 120` tokens) in the dynamic tail; zero schema mutation and zero retriever I/O. | Same lightweight dynamic-tail hints. | No-op. |
| `p < 0.45` (Low) | 0 tokens, 0 retriever I/O. | 0 tokens. | No-op. |

### `DecisionToolkitSelector` and `DecisionRAGRouter`

- **`DecisionToolkitSelector`** accepts `{name: (description, toolkit)}` or
  `SkillDescriptor` objects, asks 1 `BinaryQuestion` per unloaded skill/toolkit,
  and enforces `max_auto_skills_per_turn` and `max_active_tools` while
  preserving the prompt-cache prefix (existing tool schemas keep their exact
  order; newly auto-loaded skills are appended at the end).
- **`DecisionRAGRouter`** accepts pluggable retrievers (`RAGRetriever`) for
  stores such as `chat_history_tags`, `chat_history_cross_thread`, `kb_docs`,
  `hindsight`, and `bot_table`. Every retriever **must** explicitly set
  `read_only=True` (validated at both registration and right before execution;
  write, mutation, spend, or approval-gated retrievers raise
  `ReadOnlyRetrieverError`).
  - **Stage 1** gates stores (skipping all RAG + Hindsight on trivial turns)
    and directly picks exact `ExactEntry` doc/TOC or `BotTable` entries when a
    store has `< 200` entries, with zero embeddings required.
  - **Stage 2 (Precision Reranker)** runs when a retriever returns `> 5`
    candidate hits: 1 batched `DecisionAssistant` call (`BinaryQuestion` per
    candidate, up to `DEFAULT_MAX_QUESTIONS_PER_BATCH = 900`) prunes false
    positives down to the top 3–5 snippets before capping to
    `max_preseed_tokens`.
- **`extra_question_groups`** (`QuestionGroup` / `StaticQuestionGroup`) lets
  external rubrics (such as `message_tags`) share the exact same single Stage-1
  `DecisionAssistant` HTTP request and receive their sliced `DecisionAnswer`s
  via `result.extra_answers[group_id]`.

### `bot.yaml` configuration and Hindsight gating

Bots ship with `preturn_router` enabled in `auto` mode by default:

```yaml
preturn_router:
  mode: auto                   # auto | suggest | off
  auto_threshold: 0.78
  suggest_threshold: 0.45
  max_auto_skills_per_turn: 2
  max_active_tools: 28
  max_preseed_tokens: 2500
  idle_turns: 5
  timeout_seconds: 2.0
  gate_hindsight: true
```

In `auto` mode with `gate_hindsight: true`, Hindsight prefetch is skipped only
when Stage 1 affirms a greeting or acknowledgement with probability at least
`max(0.78, auto_threshold)` and the text matches the strict acknowledgement
allowlist (such as `"hi"`, `"thanks!"`, or `"got it"`). Multimodal inputs and
questions do not qualify. A skip performs zero Hindsight I/O
(`hindsight_skipped: true`); `suggest` mode never skips Hindsight. On router timeout, error,
missing Decisions credentials, `mode: off`, or `zero_cash_mode()` cache miss,
the router fails open cleanly to base tools, manual `ergo_skill_load`, and
normal Hindsight prefetch. Per-turn telemetry is persisted on
`StructuredCall.metadata["context"]["preturn_router"]`.

### Standalone `Assistant` / `FunctionToolkit` usage

```python
from django_ergo.decisions import (
    DecisionRAGRouter,
    DecisionToolkitSelector,
    PreTurnDecisionRouter,
    RAGRetriever,
)

selector = DecisionToolkitSelector(
    {"recipes": ("Search recipes and meal plans", recipes_toolkit)}
)
rag = DecisionRAGRouter(
    [
        RAGRetriever(
            store_key="kb_docs",
            description="Project reference docs",
            read_only=True,
            handler=search_docs_readonly,
        )
    ]
)
router = PreTurnDecisionRouter(skill_selector=selector, rag_router=rag)
decision = await router.aroute("Find a pasta recipe in our docs")
# Attach decision.to_pre_seed_calls() and decision.auto_loaded_toolkits to Assistant
```

## Sync, async and imports

Use `await assistant.arun(...)` / `await arun_decision_call(...)` in async code.
`.run`, `.run_sync` and `run_decision_call_sync` are safe in WSGI, Celery and a
thread with a running asyncio loop. They reuse the merged Assistant bridge:
contextvars (including zero-cash mode) propagate, worker exceptions propagate,
and worker-thread Django connections close on exit. Sync and async spend-hook
implementations are supported; synchronous hooks run through Django's
thread-sensitive bridge.

The public Decisions package does not import `pgvector`. Its model export is
lazy, allowing typed questions, clients, estimators and ranking APIs to import
without the legacy vector dependencies. The parent application's existing
Django model registration and dependencies are unchanged.
