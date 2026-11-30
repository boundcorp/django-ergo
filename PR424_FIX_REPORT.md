# Draft #424 review follow-up

Scope: draft code, tests and documentation only. No merge, deployment, restart, infra, runtime configuration, credential, funding or account mapping operation, nor paid provider call. Fake keys and loopback-only network namespace/MockTransport were used in validation.

The standalone host selector `ERGONAUT_OPENAI_API_KEY_ENV` is now registered with the same validation and name-only retention as other explicit aliases, including before Django setup. Role probes use a temporary HOME, import pytest and set `ERGO_TEST_ISOLATED=1` before Django setup, and install SDK tripwires before setup. They independently attempt chat, embedding and transcription, verify each request and explicit selected SDK argument, and fail if a missing selector constructs a client. The independent review controls are retained in `tests/test_openai_review_regressions.py`. A separate keyless child strips inherited env, installs tripwires before setup, applies real migrations and synthetic bot migrations, loads beat and runs empty maintenance. Role labels exercise shared consumer paths, not actual five production deployment commands; synthetic bot and empty maintenance paths do not prove arbitrary plugins or populated rentals.

## Validation and baseline qualification

The independent review's claim qualification remains: the previous whole-suite claim of 17 identical baseline failures was not confirmed. Its exact head `e5dc7e5f5cdde1c4f8b3c73a694b45f745e7ca2b` and base `37435fa1a7d29fad8105483ada5b5a37f255839e` bounded comparison reported 15 matching failures (12 isolated-import environment failures, three missing Kubernetes dependency) and 24 passes in selected analysis/admission cases; voice reported 44 passes, one missing-LiveKit dependency failure, 12 skips on both. Those counts are not full-suite results.

A second paired bounded comparison used separate editable installs of exact archived revisions, matched dependency versions, the project's declared `livekit-api==1.2.2`, and Kubernetes installed. `R=../org-openai-selector-review/review-artifacts/pr424/run.sh`; the runner creates a disposable HOME and loopback-only network namespace. For each exact checkout with its corresponding Python environment:

```sh
$R "$root" "$python" -m pytest tests/test_admission_paths.py::test_worker_process_crash_recovers_persisted_step_under_drain tests/test_analysis_log_isolation.py tests/test_analysis_security_review.py -q --tb=short -p no:cacheprovider
# from $root/ergonaut:
$R "$root" "$python" -m pytest ergonaut/api/tests/test_realtime_voice.py ergonaut/api/tests/test_realtime_voice_text.py ergonaut/api/tests/test_realtime_voice_interpreter.py ergonaut/api/tests/test_voice_credentials.py -q --tb=short -p no:cacheprovider
```

Both revisions: analysis/admission 38 passed and one failed (`test_real_parse_runs_in_child_and_returns_result`, child reported invalid input or resource limit; the exact cause remains unconfirmed); voice 46 passed and 11 skipped. This shows the earlier missing dependency failures were environment setup, and the remaining shared failure is not established as an environment defect or a PR regression. These are bounded comparisons, not full-suite certification. On the amended checkout, selector/child/reviewer controls passed 83 tests; reviewer controls plus media compatibility, pools, private inference and embedding/index/search passed 122 tests. Role and keyless command tests passed 20 tests. Voice passed 46 with 11 skips with declared LiveKit installed. No live provider request or paid certification occurred.

## Rollout gates (recommendations only)

Accounting alias continuity remains load-bearing: independently review same-account mapping (#407), retaining one real account, spent totals and outstanding holds across aliases before traffic changes. Existing legacy identity defaults can differ from the selected transport alias. Do not reset, fund, roll over or mutate accounting as part of this draft.

After review and separate operational approval, ship library support first. Consumer roles web, celery, bots, bot-tasks and voice-bridge need `ERGONAUT_OPENAI_API_KEY_ENV=BOUNDCORP_ORG_OPENAI_KEY` and the existing `BOUNDCORP_ORG_OPENAI_KEY`; optional `VOICE_OPENAI_API_KEY_ENV` takes precedence. The library setting is `DJANGO_ERGO['OPENAI_API_KEY_ENV']`. Migrate/init, beat and runpod-maintenance should leave both selectors and both OpenAI key names unset after command/plugin inventory approval. Remove old `OPENAI_API_KEY` from consumers only after support and org selection are established. Keep infra #353 draft until its own role, required-key, unmanaged-pod and authorization gates are resolved. Land ergo-bots #408 last, after consumer environments support its selectors; rollback reverses this order while both aliases remain available. Live image, environment, real deployment role, plugins, populated maintenance and accounting continuity remain unverified gates.
