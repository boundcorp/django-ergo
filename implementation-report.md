# Subscription pacing implementation — partial work

Base verified with `git ls-remote origin refs/heads/main`: 119ebf4aecb9eda93fde4df66a5fb67325d123d8. This is incomplete and is not ready for activation or merge.

The local change removes the special Gemini weekly-ahead exclusion while preserving the fresh-window, exhaustion, and five-hour checks. Weekly pace is scored by the existing common scoring function. Added an all-ahead scoring regression and fixed a date-dependent pause fixture. Offline command: `PYTHONPATH="$PWD/src" /tmp/ergo-fix-venv/bin/python -m pytest -q tests/test_gemini_weekly_guard.py tests/test_bot_routing.py` — 41 passed, one XDG runtime warning. `git diff --check` passed.

Important unresolved work: automatic capability-tier defaults across all start and recovery paths; explicit GPT reason validation; same-task identity and live-worker reuse; receipt completeness; comprehensive guard regressions; custom router and cap semantics; official transport research; epic and draft PR. In particular `choose` invokes custom routers before its common safety filter, and its all-over-soft-caps behavior requires policy review. Explicit launch paths and legacy manager defaults still bypass automatic pacing. Do not treat this partial change as implementing the requested policy.

The read-only configuration reference is `/home/dev/p/boundcorp/ergo-bots/providers.yaml`; its required delta has not been determined. Local `docs/antigravity.md` describes an existing metered Gemini API chat route and an agy coding-worker route; neither feasibility nor runtime proof of a subscription-backed Gemini coordinator was established in this work.

Rollback if this isolated change is later deployed: revert its commit and use the normal deployment process; no activation was performed here.

## Next 20 natural launches: validation template, not observed results

For each organically occurring launch record: task and scope/worktree identity; eligible same-task worker and reuse outcome; required capability tier; explicit pin and authenticated reason; fresh candidate windows with observation/reset times, guard results and selection explanation; requested arguments and accepted/confirmed launch arguments; actual runtime model and provenance; billing mode and whether independently verified. Flag missing/stale evidence as unknown. Report counts and exceptions without initiating synthetic dispatches. A receipt audit command remains to be implemented; no launches were observed as part of this work.
