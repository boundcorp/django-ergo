# Tiered thinking

Use the least costly reliable method, measure accuracy against a held-out set, and escalate only unresolved cases:

| Tier | Method | Typical use |
| --- | --- | --- |
| 0 | Deterministic code | Validation, exact lookup and policy rules. |
| 1 | `DecisionAssistant` | Fixed classification, scores and triage. |
| 2 | Small assistant, `thinking_budget=0` where supported | Mechanical extraction, formatting and compaction. |
| 3 | Medium assistant | Ambiguous cases requiring synthesis. |
| 4 | Large or xlarge assistant | Difficult cases with high consequences. |

Design a solution space where roughly ten rapid cheap calls can narrow or verify candidates before an expensive thinking call. This is a design target, not a promise that more calls always improve quality. Apply calibrated confidence bands: auto-accept above a validated threshold, auto-reject below another, and escalate the uncertain band. Review errors and recalibrate when input distributions change; model confidence alone is not proof.

Use `rank_candidates` to shortlist before expensive generation. Its rubric and candidate set should be stable and testable; see [decisions](decisions.md). `Assistant` supports `tier` values `small`, `medium`, `large`, and `xlarge` (and configurable mappings), plus `model`, `thinking_budget`, and `max_tokens`; there is no built-in `nano` tier. Provider support for thinking controls varies. For thinking-enabled calls, start with 16k–65k `max_tokens` headroom where the model and budget permit, then measure truncation and cost: thinking tokens can otherwise crowd out structured JSON. A larger limit is not a guarantee of valid output.

```python
from django_ergo.assistants import Assistant, zero_cash_mode

with zero_cash_mode():
    mechanical = Assistant(kind="mechanical", tier="small", thinking_budget=0, max_tokens=1024)
    assert mechanical.thinking_budget == 0

from django_ergo.decisions import BinaryAnswer, BinaryQuestion, DecisionAssistant, FakeDecisionClient

with zero_cash_mode():
    decision = DecisionAssistant(
        kind="safety", questions={"safe": BinaryQuestion("Is this safe?")},
        persist=False, client=FakeDecisionClient(answers={"safe": BinaryAnswer(0.9)}),
    )
    assert decision.run("A harmless example").ok
```

Continue with [batching](batching-for-cost.md) and [client rules](client-best-practices.md).
