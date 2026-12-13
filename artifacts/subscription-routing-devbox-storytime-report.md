# Storytime restricted job routing (django-ergo)

Canonical epic: `8801a87c`. Worktree: `subscription-routing-devbox-storytime` @ `119ebf4a` + this PR.

## Supported launch IDs

| Route | Transport | IDs | Chat? |
|---|---|---|---|
| Native AGY Gemini workers | unmodified `agy` (`type: antigravity`) | `gemini-4-neon-{low,medium,high,xhigh}`, `gemini-4-carbon-{low,medium,high}`, `gemini-4-hydrogen-{low,medium,high,xhigh}` | No |
| Subscription OMP Grok workers | `omp` / `account: xai-oauth` | `xai-oauth/grok-4.6`, `xai-oauth/grok-4.7` | No |
| Storytime / Devbox coordinator chat | official chat engines only (`type: google` metered Gemini API, Claude, OpenAI) | not worker-only | Yes |

Both `grok-4.6` and `grok-4.7` exist in the local `xai-oauth` omp catalog. This host's OMP **client default** is `xai-oauth/grok-4.6:medium`. Routing never rewrites 4.6→4.7.

AGY worker launch flags unchanged (`agy --model <slug> --effort …`). Receipt `actual_model` stays `unobserved`.

## Fail-closed (not relaxed)

- `type: omp` / `type: antigravity` remain worker-only: no chat engine, no `tiers`/`default` membership.
- omp never carries Gemini; agy never carries Grok (`google_agent_refusal` + worker-agent binding).
- Unknown Grok slugs (`grok-4`, etc.) refuse at providers.yaml parse and `pick_agent`.
- Unknown AGY slugs refuse at launch (`agy_launch_refusal`); no substitution.
- Storytime is still not an agy-delegate owner-only bot. **Gemini coordinator chat via Antigravity subscription is unsupported** (Google forbids raw proxy / OMP-Gemini). Official metered `type: google` remains the only Gemini **chat** engine.
- No token reuse, no OMP-Gemini, no dashboard/spend/credential changes.

## Pace scenario (tests)

Claude weekly exhausted → skipped. Codex 90% used / 7.9% elapsed on five_hour → ahead of pace → skipped. Google pause `2026-12-12T22:02:34Z` expired → AGY eligible. Grok 0% used wins automatic pick among remaining workers when listed. Explicit `("antigravity",)` / `("omp",)` keep requested IDs.

## OMP config verification (generated local, not global)

Generated `.omp-isolated/config.yml`: `default: xai-oauth/grok-4.6:medium`, `advisor.enabled: false`, `prewalk.enabled: false`, `retry.modelFallback: false`, providers `[xai-oauth]` only. Global `~/.omp/agent/config.yml` still has advisor/prewalk on and extra providers; **not mutated**. Isolated venv `.venv-iso` (not shared editable).

## Tests run

Isolated `.venv-iso`: `pytest tests/test_storytime_subscription_routing.py tests/test_bot_routing.py tests/test_bot_providers.py tests/test_antigravity.py` → **170 passed**. After ruff format: `tests/test_storytime_subscription_routing.py tests/test_bot_routing.py tests/test_bot_providers.py` → **80 passed**.

`test_gemini_weekly_guard.py::test_config_and_automatic_selection` still asserts Claude while `worker_pause_until` is in the past; that is the expired pause, not this PR.

## Ergo-bots config contract (out of scope)

Deployment `providers.yaml` must list `xai-oauth` omp workers with `xai-oauth/grok-4.6` or `grok-4.7` and `google-ai` antigravity workers with allowlisted Gemini slugs. Report separately; this PR is django-ergo only.

## Deploy

No merge, no Ergonaut restart. Load-bearing auto-activation needs independent review + active-job check.

## Rollback

Revert the PR commit. No migrations.
