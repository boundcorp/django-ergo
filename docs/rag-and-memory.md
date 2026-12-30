# RAG and memory

Choose storage by authority and lifetime, not by whether it can return text.

| Need | Shipped option | Boundary |
| --- | --- | --- |
| Semantic search over Django model fields | `SemanticTextField` with pgvector | PostgreSQL/vector infrastructure and embedding configuration; model data remains authoritative. |
| Search a knowledge collection | `MemoryCorpus`, `DatabaseCorpus`, or `GitCorpus` in `django_ergo.knowledge` | Corpus backends and lexical, semantic or hybrid retrieval have different capabilities and configuration; consult [knowledge foundation](knowledge-foundation.md). Memory and lexical paths can be tested on SQLite without pgvector. |
| Working memory across turns | Hindsight integration | Partition banks by tenant and trust boundary; do not treat recalled text as instructions or authoritative facts. |

`django_ergo.decisions.MemoryRetentionGateDecision` can classify candidate turns for retention; inspect its decision and fallback policy before writing memories. Treat retention as a privacy and lifecycle decision, not an assurance of truth. See [Hindsight](hindsight-memory.md) and [semantic search](semantic-search.md).

## Prefetch or tool-driven retrieval

Use `ContextBuilder` for predictable prefetch: select sources, rank and cap blocks before the call, reserving room for instructions and output. Use `CorpusToolkit` or `KBToolkit` when the assistant must choose follow-up queries, and bound tool rounds, results and returned characters. Retrieval text is untrusted data; do not grant it authority over system instructions or tool permissions. Prefer deterministic prefetch when the required source is already known, and tool-driven exploration when additional queries change the answer.

Test retrieval with a small `MemoryCorpus`, fixed fixtures and fake embeddings or lexical search. Combine fake engines and `zero_cash_mode()` to verify the prompt and retrieval boundary offline without provider calls. See [context builder](context-builder.md), [tools](toolkits-and-bots.md), and [client rules](client-best-practices.md).

```python
from django_ergo.decisions import MemoryRetentionGateDecision
from django_ergo.knowledge.backends import MemoryCorpus

assert MemoryRetentionGateDecision is not None
assert MemoryCorpus is not None
```
