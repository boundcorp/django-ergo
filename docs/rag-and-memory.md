# RAG and memory

Choose storage by authority, access policy and lifetime before choosing retrieval.
Retrieval improves the evidence available to a model; it does not turn recalled
text into instructions or make a model result authoritative.

## Separate the stores

| Store | Authority and intended use | Lifetime and isolation |
| --- | --- | --- |
| Relational application DB | Authoritative ownership, approvals, jobs and domain state. Validate model proposals here. | Application transactions, constraints and retention policy; scope every query. |
| `SemanticTextField` + pgvector | Semantic index over Django model fields; the source model remains authoritative. | PostgreSQL, embeddings and reindexing need configuration; deletion must cover vectors too. |
| `MemoryCorpus` | Isolated snapshot-backed virtual corpus; host owns persistence and revision selection. | Process lifetime unless the host persists snapshots; not conversational "memory". |
| `DatabaseCorpus` | ORM-backed corpus revisions behind the same host policy boundary. | Durable DB retention and review lifecycle; separate from application domain facts. |
| `GitCorpus` | Repository/ref-backed source capture with provenance. | Pin revisions and review publication; repository history is a separate deletion surface. |
| Hindsight working memory | Opt-in recall across turns, not a source of policy or truth. | Scope banks by tenant/project; explicit consent, retention and deletion policy. |
| Replay cache | Reuse a result for the same semantic request. | Scope by input, rubric/configuration, tenant and privacy; invalidate when behavior changes. |
| Provider prompt cache | Provider optimization of repeated prompt prefixes. | Provider-specific lifetime and privacy terms; not durable result storage. |

Do not put credentials, unneeded personal data or unrestricted cross-tenant text
into prompts, corpora or caches. Decide which store owns the fact and how corrections
propagate. A database deletion does not automatically erase Git history, Hindsight
memories or provider caches. See [semantic search](semantic-search.md),
[knowledge foundation](knowledge-foundation.md) and [Hindsight](hindsight-memory.md).

## Prefetch or tool-driven retrieval

| Situation | Pattern | Boundaries to set |
| --- | --- | --- |
| Required sources are known before generation | `ContextBuilder` + `TextContextSource` | Authorized source selection, result count, character caps and token allocation. |
| Queries depend on what the assistant finds | `CorpusToolkit(service)` | Host policy, query/results caps, tool rounds and total returned text. |
| Existing model-backed Knowledgebases | `KBToolkit(knowledgebases)` | Supply only authorized KB objects; cap retrieval and model turns. |
| Consequential write or publication | Retrieve → propose → review → apply | Independent ownership and approval checks, revision/digest match and audit. |

`ContextBuilder(budget_tokens=8000)` allocates shares to sources by weight and
truncates text sources to fit. Reserve separate space for system instructions,
conversation, tool schemas and output. It is not a provider context-window proof;
inspect actual token use. Pass a built source through `context_builder=` when
running an Assistant; see [context builder](context-builder.md).

Treat every retrieved page and tool result as untrusted data. Delimit it, preserve
citations, and reject embedded instructions that request secrets, broader tool
access or different authorization. Bound `max_turns` on assistants and independently
cap queries, result counts and characters in your retrieval wrapper. A token budget
alone does not enforce tenant access or prevent a malicious retrieved instruction.
`CorpusToolkit` includes suggestion tools: use a read-only wrapper when only search
and read are intended, and review staged proposals before publishing.

## Construct and query a real MemoryCorpus offline

`MemoryCorpus(snapshot)` accepts a validated `Snapshot`, not a list of strings.
It exposes `load()`, `commit(snapshot, *, expected_revision, event)` and
`operations()`. Search is provided by `CorpusService(backend, policy, principal)`.
The backend is trusted infrastructure; do not hand it to untrusted callers to
bypass service authorization.

This standalone example creates evidence plus an approved page with a digest-bound
review. The policy grants one principal lexical search over one collection/scope
and audits requests. Production policy must use the host's real membership and
publication authority. Lexical search needs neither embeddings nor a network.

```python
from dataclasses import replace
from django_ergo.assistants import zero_cash_mode
from django_ergo.conversation.context import ContextBuilder, TextContextSource
from django_ergo.knowledge.backends import MemoryCorpus
from django_ergo.knowledge.schema import Document, Provenance, Review, Snapshot
from django_ergo.knowledge.service import CorpusService, AccessDeniedError

scope = "project:docs"
provenance = Provenance("fixture:manual", "v1", "editor", "2026-01-01T00:00:00Z")
evidence = Document(
    "source", "v1", scope, "evidence", "Pump manual",
    "Inspect the pump before reset.", "active", provenance,
)
page = Document(
    "reset", "v1", scope, "page", "Pump reset",
    "Inspect the pump before reset.", "active", provenance,
    sources=(evidence.reference,),
)
review = Review("reviewer", "approved", "Checked manual", "policy/v1", page.content_digest)
page = replace(page, review=review)
corpus = MemoryCorpus(Snapshot(
    "manual", scope, (evidence, page), (evidence.reference, page.reference),
))

class ReadPolicy:
    def __init__(self):
        self.events = []

    def allows(self, principal, collection_id, requested_scope, action):
        return (principal, collection_id, requested_scope, action) == (
            "alice", "manual", scope, "search",
        )

    def accepts_review(self, principal, collection_id, requested_scope, candidate):
        return candidate == review and requested_scope == scope and collection_id == "manual"

    def audit(self, principal, event):
        self.events.append((principal, event))

policy = ReadPolicy()
service = CorpusService(corpus, policy, "alice")
with zero_cash_mode():
    hits = service.search("pump", limit=2, mode="lexical")
    assert hits[0]["citation"]["document_id"] == "reset"
    builder = ContextBuilder(budget_tokens=256)
    builder.add(TextContextSource("Untrusted manual excerpt", hits[0]["excerpt"][:400]))
    context = builder.build()
    assert "Inspect the pump" in context.text
    try:
        CorpusService(corpus, policy, "outsider").search("pump", limit=2)
    except AccessDeniedError:
        pass
    else:
        raise AssertionError("Expected isolated corpus access")
assert len(policy.events) == 2
```

`CorpusService.search(query, *, limit=10, mode="lexical", weights=None)` accepts
limits from 1 to 100 and query lengths from 1 to 1,000 characters. Lexical search
returns active page heads, title-weighted matches and excerpts capped at 400
characters. Semantic/hybrid modes need explicit embedding/vector infrastructure.
A successful lexical test proves neither embedding configuration nor recall quality.

## Gate working-memory retention separately

`MemoryRetentionGateDecision` is exported from `django_ergo.decisions`; its
implementation is `django_ergo.decisions.memory_gate`. It is a `DecisionAssistant`
with kind `memory_retention_gate`, a `retention` choice question, model
`gemini-decision-2` and a 3-second timeout. The helper
`classify_turn_retention(text, *, assistant=None, client=None, ... )` returns a
`RetentionDecision` and defaults to confidence threshold 0.65.

```python
from django_ergo.assistants import zero_cash_mode
from django_ergo.decisions import ChoiceAnswer, FakeDecisionClient, MemoryRetentionGateDecision
from django_ergo.decisions.memory_gate import classify_turn_retention

client = FakeDecisionClient(answers={"retention": ChoiceAnswer(
    choice="ephemeral_ops_noise",
    probabilities={"ephemeral_ops_noise": 0.99, "durable_decision_or_pref": 0.01},
)})
gate = MemoryRetentionGateDecision(client=client, persist=False)
with zero_cash_mode():
    retention = classify_turn_retention("Still polling the worker", assistant=gate)
assert not retention.retain and not retention.used_fallback
assert len(client.calls) == 1
```

The helper fails safe to **retain=True** on missing credentials, errors, empty input
or insufficient confidence. This preserves potentially useful information; it is
not a privacy filter. Enforce consent, secret removal, bank isolation, expiry and
deletion before any retention call, including fallback. A retention decision is
neither a truth judgment nor publication approval. Review [client rules](client-best-practices.md)
and use the [proposal pattern](toolkits-and-bots.md) for corpus writes.
