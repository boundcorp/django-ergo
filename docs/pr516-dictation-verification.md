# PR #516 dictation regression verification

All five P1 and both P2 findings are addressed. Final transcripts use the maintained committed-draft anchor; textarea and mirror share one display model; native edits map back to committed text; selection and scroll are preserved; placeholders are hidden during preview; prompt context tolerates malformed optional fields and fails open; new-thread transcription requests bot-only context; message roles are allowlisted; preview and final insertion share leading/trailing spacing rules.

Regression coverage exercises both Chat and NewThread: moved cursors during pending transcription, edits before/after/inside/across preview, preview-only deletion, repeated-character diff ambiguity, committed edits without a preview, exact textarea/overlay text parity, selection ranges across interim updates, separator-induced caret restoration, native-height and scroll parity, draft persistence, placeholder CSS in dark mode, final spacing before words/punctuation, and the bot-only API option/form field. Backend regressions cover malformed field types, zero message queries for bot-only context, session/default/unknown scope behavior, excluded system/tool roles, and successful transcription after prompt-builder exceptions.

Verification used Python 3.12.11, Django 5.2.20 and Ruff 0.12.5. Dependencies were installed with `uv sync --all-extras`, the Ergonaut dependencies listed in `ergonaut/pyproject.toml`, and `bun install` in both frontend packages. Generated dependency lockfiles were removed; dependency manifests were unchanged.

## Results

- Backend: `PYTHONPATH=ergonaut:src uv run --no-sync pytest --ds=ergonaut.settings.test_settings tests/test_openai_transcription_prompt.py ergonaut/ergonaut/api/tests/test_voice*.py` exited 0: `90 passed, 2 skipped, 34 warnings in 18.41s`. The two existing skips require optional LiveKit OpenAI plugins; warnings concern runtime-directory fallback, development secret configuration and absent static assets. Full output: `backend-check.log` at the worktree root.
- The originally requested `ergonaut/ergonaut/tests/test_voice_prompt.py` and `ergonaut/ergonaut/tests/test_voice*.py` paths do not exist. The command above uses their actual locations under `api/tests` and the Ergonaut test settings, rather than the root project's example-app settings.
- Frontend, in `ergonaut/frontend`: `bun test` exited 0: `547 pass`, `0 fail`, `2317 expect() calls`, `Ran 547 tests across 52 files. [15.34s]`. Full output: `ergonaut/frontend/frontend-check.log`.
- Frontend: `bun run build` exited 0 (`tsc -b && vite build`), `143 modules transformed`, `built in 5.59s`. Vite reports its existing large-chunk advisory; output JS is 1,647.39 kB / 483.38 kB gzip. Full output: `ergonaut/frontend/frontend-build.log`.
- Shared package, in `packages/ergo-chat-ui`: `bun run typecheck && bun run test && bun run build` exited 0. Typecheck succeeded; Vitest reported `Test Files 6 passed (6)` and `Tests 49 passed (49)` in `1.88s`; ESM, CJS and declaration builds succeeded. Existing React act warnings and the bundled `use client` advisory remain nonfatal. No package source files changed.
- Repository lint: `uv run --no-sync ruff check . --extend-exclude ergo-worker-chat-mcp.py` exited 0: `All checks passed!`.
- Repository formatting: `uv run --no-sync ruff format --check . --config 'extend-exclude = ["ergo-worker-chat-mcp.py"]'` exited 0: `834 files already formatted`.
- The exclusion applies only to the pre-existing untracked Orca chat-history helper injected into this worktree. Unmodified workflow commands otherwise report its 16 lint errors / formatting failure; it is not part of this branch. Existing repository exclusions remain in effect.
- Explicit Ruff check and format check on all four touched Python files exited 0: `All checks passed!` and `4 files already formatted`.
- `git diff --check` passed. No realtime voice or voice-bridge files were modified.

The full logs named above are local ignored artifacts. The verification report is committed with the implementation and regression tests; the terminal completion message supplies the resulting commit SHA and push confirmation.
