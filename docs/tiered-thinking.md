# Tiered thinking

Spend reasoning effort where it changes an outcome. Start with deterministic checks,
measure the remaining uncertainty, and give each escalation a bounded budget. The
engineering tiers below are an application design; they are not Ergo model tier names.

| Tier | Method | Exit condition |
| --- | --- | --- |
| 0 | Deterministic validation, lookup and policy | Known answer or explicit policy rejection. |
| 1 | `DecisionAssistant` classification, score or ranking | Calibrated decision, otherwise escalate. |
| 2 | Small `Assistant`, `thinking_budget=0` where supported | Mechanical extraction or formatting passes validation. |
| 3 | Medium `Assistant` with bounded tools | Ambiguous synthesis passes the domain checks. |
| 4 | Large/xlarge `Assistant`, then human review | Difficult reasoning yields evidence for an authorized decision. |

## Calibrate the routing policy

For a binary probability that an item meets a rubric, a starting evaluation policy
might auto-accept at `p >= 0.95`, escalate `0.10 < p < 0.95`, and auto-reject at
`p <= 0.10`. These are illustrative application thresholds, not library defaults.
Keep auto-rejection reversible and route consequential decisions to a person.

Confidence alone is not proof. Choose thresholds on held-out examples, report false
accepts and false rejects separately, and test the uncertain band rather than only
average accuracy. Recalibrate when prompts, models, populations or policies change.
A score is rubric-relative; a binary probability is not interchangeable with a
choice margin or an arbitrary model's self-reported confidence.

Use roughly ten cheap comparisons to narrow or verify a candidate set before an
expensive generation only when evaluation shows that this helps. Pairwise ranking
costs quadratically in candidate count. Apply deterministic filters first, and use
`method="score"` for larger sets when independent scores are adequate.

## Shortlist before generating

This standalone example uses the shipped `rank_candidates` wrapper with two
`Candidate` objects and an offline pairwise answer. `noul` is the probability of
"yes" for the binary comparison. Production rubrics should come from one shared,
versioned source, and candidates must already be authorized for the current tenant.

```python
from django_ergo.assistants import zero_cash_mode
from django_ergo.decisions import (
    BinaryAnswer, BinaryQuestion, Candidate, DecisionAssistant, FakeDecisionClient,
)

client = FakeDecisionClient(answers={"pair_0_1": BinaryAnswer(noul=0.98)})
judge = DecisionAssistant(
    kind="shortlist", questions={"relevant": BinaryQuestion("Relevant?")},
    persist=False, client=client,
)
with zero_cash_mode():
    ranked = judge.rank_candidates(
        [Candidate("a", "Documented reset procedure"), Candidate("b", "Guess a reset")],
        "Prefer procedures supported by the supplied evidence.",
        method="pairwise", confidence_threshold=0.9,
    )
assert ranked.ok and ranked.ranked[0].id == "a"
shortlist = [entry.candidate for entry in ranked.ranked[:1]]
assert len(shortlist) == 1 and len(client.calls) == 1
```

Pass only the shortlisted evidence to the next assistant, preserving IDs and
citations. Ranking does not authorize an action or make the winning text trusted.
For classification, use fixed `BinaryQuestion`, `ChoiceQuestion` or `ScoreQuestion`
rubrics instead; see the [decision reference](decisions.md).

## Model and token controls

`Assistant` accepts `model`, `tier`, `engine_spec`, and injected `engine`. Choose one
model-selection path for a workflow. Its shipped `DEFAULT_TIER_MODELS` mapping is:

| `tier` | Default model string |
| --- | --- |
| `small` | `google/gemini-2.5-flash-lite` |
| `medium` | `google/gemini-2.5-flash` |
| `large` | `claude/claude-sonnet-5-5` |
| `xlarge` | `claude/claude-opus-5-5` |

`low` aliases `small`, `high` aliases `large`, and `auto/` prefixes are accepted.
There is no built-in `nano` tier. Hosts may override mappings with
`DJANGO_ERGO["ASSISTANT_TIER_MODELS"]`; these names are configuration defaults,
not assertions about currently available provider models or relative prices.

`max_turns` defaults to 10. `max_tokens=None` leaves the output limit to engine
configuration; an explicit value must be a positive integer and propagates to an
injected engine as well. `thinking_budget=None` leaves the setting unspecified;
`0` explicitly disables thinking, while positive integers request a token budget.
Booleans and negative budgets are rejected. `thinking_level` is a separate,
non-empty string control. Provider support and compatibility vary by model.

For thinking-enabled calls, leave output headroom beyond the thinking budget so
reasoning does not consume all room for structured JSON. A 16k–65k output ceiling
can be a useful experiment for supported models, not a default or a minimum.
Check the provider's context/output bounds, measure actual reasoning and output
usage, and inspect truncation. Increasing `max_tokens` also increases the possible
spend reservation. A large limit does not ensure valid or correct output.

## Execute an Assistant offline

Run this in a configured Django application with the conversation tables migrated.
The fake inherits the shipped engine's message and schema behavior and replaces
`complete()` with a local `Completion`, the injection point used by standalone
structured calls. It exercises `Assistant.run`, response parsing and validation;
it does not exercise a live SDK, credential selection, pricing or provider wiring.
`zero_cash_mode()` remains active throughout; do not copy this fake into production.

```python
from pydantic import BaseModel
from django_ergo.assistants import Assistant, zero_cash_mode

from django_ergo.conversation.engine import Completion, EngineResponse
from django_ergo.conversation.engines.claude_api import ClaudeAPIEngine

class OfflineEngine(ClaudeAPIEngine):
    """Test engine: replace completion entirely; never construct an SDK client."""

    def __init__(self, tool_name, payload):
        super().__init__(config={"model": "claude-sonnet-5-5", "max_tokens": 512})
        self.tool_name, self.payload = tool_name, payload
        self.calls = []

    async def complete(self, messages, *, system="", tools=None):
        self.calls.append((messages, system, tools))
        call = {"id": "offline_1", "name": self.tool_name, "input": self.payload}
        return Completion(
            message={"role": "assistant", "content": [{"type": "tool_use", **call}]},
            events=[EngineResponse(event_type="tool_use", tool_use=call)],
            model=self.model,
        )

class Extraction(BaseModel):
    title: str

engine = OfflineEngine("submit_output", {"title": "Reset procedure"})
assistant = Assistant(
    kind="extract_title", output=Extraction, engine=engine,
    thinking_budget=0, max_tokens=1024, max_turns=2,
)
with zero_cash_mode():
    result = assistant.run("Extract the title: Reset procedure")
assert result.ok and result.parsed.title == "Reset procedure"
assert len(engine.calls) == 1
```

Apply independent business validation after schema validation. Stop and reconcile
[uncertain paid calls](async-assistants.md) instead of routing them into another
tier. Use [batching](batching-for-cost.md) for independent items and return to the
[client rules](client-best-practices.md) for spend and approval boundaries.
