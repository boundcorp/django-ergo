# Private Telegram Archive Bot Runtime & Contracts

Reference for building a private Telegram archive bot on `django-ergo` and `ergonaut`.

## 1. Runtime Dependencies (`telethon`)

- `pyproject.toml` defines the optional extra `telegram = ["telethon>=1.42,<2"]` and includes `"telethon>=1.42,<2"` in `dev`.
- `ergonaut/pyproject.toml`, `ergonaut/Makefile`, `ergonaut/Dockerfile`, and `.github/workflows/ergonaut.yml` include `telegram` in `django-ergo`'s installed extras.
- `ergonaut/requirements.freeze.txt` locks `telethon==1.46.0` (with transitive dependencies `pyaes==1.6.1`, `pyasn1==0.6.5`, `rsa==4.9.1`), resolved via `uv`.
- Minimal `django-ergo` installs (without extras, e.g. `django_ergo.knowledge`) remain free of `telethon`.

## 2. Existing Gemini Credential & Header Contract (`google_api.py`)

Inspected `src/django_ergo/conversation/engines/google_api.py` and `src/django_ergo/conversation/engines/google_wire.py` (generic engine behavior is unchanged):

- **Environment variable naming**: `google_wire.KEY_ENVS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")`. `GoogleAPIEngine._key()` checks `self.api_key_env` if configured (e.g. `engine.api_key_env` or `providers.yaml` `key_env`), otherwise falls back to `wire.api_key()` which reads `GEMINI_API_KEY` first and `GOOGLE_API_KEY` second.
- **Header & transport usage**: `GoogleAPIEngine._send()` reads the key at send time, calls `assert_public_endpoint(url, ...)`, and sends `headers = {"x-goog-api-key": key, "content-type": "application/json"}` via `httpx.AsyncClient(follow_redirects=False, trust_env=False)`. The key is never placed in URLs, session metadata, or error strings (`google_wire.scrub` redacts it).
- **Important limitation**: `GoogleAPIEngine._url()` only builds `{base_url}/v1beta/models/{model}:generateContent` and `:streamGenerateContent?alt=sse`, and `GoogleAdapter` (`google_spend.py`) only bounds/prices `generateContent` payloads. Do **not** route `/v1beta/decisions` through `GoogleAPIEngine` without explicit engine support; bot code calling `/v1beta/decisions` directly with `httpx` should reuse the same `GEMINI_API_KEY` / `GOOGLE_API_KEY` + `x-goog-api-key` + `assert_public_endpoint` pattern.

## 3. Gemini Decisions API (`gemini-decision-2`) Verified Schema

Verified against official public documentation and the `googleapis/python-genai` SDK schemas (no authenticated calls or spend performed):

- **Docs**:
  - Decisions API guide: `https://ai.google.dev/gemini-api/docs/decisions` (redirects to `https://aistudio.google.com/docs/decisions`)
  - Model reference: `https://aistudio.google.com/docs/models/gemini-decision-2`
- **SDK type definitions (`googleapis/python-genai`)**:
  - `https://github.com/googleapis/python-genai/blob/main/google/genai/_gaos/types/decisions/createdecisionrequest.py`
  - `https://github.com/googleapis/python-genai/blob/main/google/genai/_gaos/types/decisions/createdecisionresponse.py`
  - `https://github.com/googleapis/python-genai/blob/main/google/genai/_gaos/types/decisions/noulquestion.py`
  - `https://github.com/googleapis/python-genai/blob/main/google/genai/_gaos/types/decisions/noulcriteria.py`
  - `https://github.com/googleapis/python-genai/blob/main/google/genai/_gaos/types/decisions/noulanswer.py`
  - `https://github.com/googleapis/python-genai/blob/main/google/genai/_gaos/types/decisions/promptfeedback.py`
  - `https://github.com/googleapis/python-genai/blob/main/google/genai/_gaos/types/interactions/usage.py`
  - `https://github.com/googleapis/python-genai/blob/main/google/genai/_gaos/types/interactions/modalitytokens.py`

### Endpoint & Request (Multi-Independent Boolean Questions)

- **Endpoint**: `POST https://generativelanguage.googleapis.com/v1beta/decisions`
- **Headers**: `x-goog-api-key: <key>`, `Content-Type: application/json`
- **Top-level JSON fields**:
  - `model`: `"gemini-decision-2"` (required string)
  - `input`: `string | Content | Content[]` (required, non-empty; supports `text`, `image`, `audio`, `video`, `document` blocks; total context window 262,144 tokens across `input` and all `questions`)
  - `questions`: object mapping caller-defined keys (`^[A-Za-z0-9_-]{1,64}$`, 1 to 1,000 questions) to question objects.
- **Boolean (`noul`) question object**:
  - `type`: `"noul"` (required; **not** `"bool"`)
  - `instructions`: `string | TextContent | TextContent[]` (required, text only)
  - `criteria` (optional): `{"true_description": "<str>", "false_description": "<str>"}` (either or both optional)

Example multi-question REST request:

```json
{
  "model": "gemini-decision-2",
  "input": [
    {"type": "text", "text": "Room: engineering\nSender: Alice\nMessage: ..."}
  ],
  "questions": {
    "is_actionable": {
      "type": "noul",
      "instructions": "Does this message request a concrete follow-up action?",
      "criteria": {
        "true_description": "Explicit ask, task, or bug report needing follow-up.",
        "false_description": "Casual chatter, acknowledgement, or FYI only."
      }
    },
    "mentions_deadline": {
      "type": "noul",
      "instructions": "Does this message mention a specific date or deadline?"
    }
  }
}
```

### Response Schema (`answers` and `usage`)

```json
{
  "answers": {
    "is_actionable": {
      "type": "noul",
      "noul": 0.94,
      "confidence": 0.94
    },
    "mentions_deadline": {
      "type": "noul",
      "noul": 0.03,
      "confidence": 0.97
    }
  },
  "usage": {
    "total_input_tokens": 100,
    "input_tokens_by_modality": [{"modality": "text", "tokens": 100}],
    "total_output_tokens": 0,
    "total_tokens": 100
  }
}
```

- `answers.<key>.noul`: calibrated `P(true)` in `[0.0, 1.0]` (`gemini-decision-2` uses full `[0, 1]`, unlike `gemini-decision-1` which clamped `[0.01, 0.99]`).
- `answers.<key>.confidence`: `max(noul, 1 - noul)` in `[0.5, 1.0]` for `noul` questions. (For `choice`, `confidence = p_max`; for `score`, `gemini-decision-2` uses spread-aware confidence rather than `max(probabilities)`.)
- `usage.total_output_tokens` is always `0` (input tokens only).
- Input content filter blocks return HTTP `400` with `{"error": {"code": "safety" | "prohibited_content" | "blocklist" | "image_safety" | "content_blocked", "message": "..."}}` (SDK type also defines optional `prompt_feedback`).

### Unsupported Assumptions & Pitfalls

1. **Type is `"noul"`, not `"bool"` or `"boolean"`.**
2. **The model never sees question keys** (`"is_actionable"`, etc.): put the entire question in `instructions`.
3. **Batch packing variance**: Questions do not attend to each other, but on `gemini-decision-2`, adding/removing sibling questions can cause small numeric shifts due to unaligned batch packing — calibrate thresholds against the production question batch shape.
4. **Not `generateContent`**: `/v1beta/decisions` rejects `contents`, `systemInstruction`, `generationConfig`, `tools`, `responseSchema`, `gs://` URIs, thought/tool-call blocks, context caching, Batch API, and Flex/Priority inference. Media blocks use Interactions-style `{"type": "image"|"audio"|"video"|"document", "data"|"uri": ..., "mime_type": ...}`.
5. **External transmission**: `generativelanguage.googleapis.com/v1beta/decisions` is an external Google API endpoint. Sending any Telegram message to it transmits that content outside the pod.

## 4. Privacy Assessment & Engine Contracts

### `private: true` (`bots/definition.py`, `bots/registry.py`)

- **What it enforces**: Closes the bot to **other bots** (`BotRegistry.may_call`, `closed_to`, `overview.collect`, `Bot.history_sources`, `Bot.linked_source`, `plugins/attachments.py`, `plugins/orca.py`, `plugins/analysis_service.py`). Only chats the private bot started can reply back to their starter (`bots/orchestrator.py`). Enables opt-in `private_exports`.
- **What it does NOT enforce**:
  - **External LLM routing**: `private: true` is separate from `providers.yaml` `privacy:` / `private_pools:` (`docs/bots.md`). Without a `privacy:` policy in `providers.yaml`, a `private: true` bot still routes turns, thread titles, and compaction to external providers.
  - **Superuser session visibility**: `ergonaut/ergonaut/api/bots.py:visible_sessions` allows any `user.is_superuser` to view all bot sessions.
  - **Per-user/per-room table isolation or OS sandboxing**: `private: true` does not partition `BotTable` rows or sandbox shell/Python code.

### Table & Page Permissions (`bots/tables.py`, `bots/pages.py`, `bots/page_actions.py`, `ergonaut/ergonaut/api/bots.py`)

- **Shared table rows**: Every `BotTable` row is shared across all users allowed on the bot (`may_use(bot, user)`). Set `permissions.users: [<owner>]` in `bot.yaml` (an empty list allows all authenticated users).
- **Read endpoints**: `GET /api/bots/{bot_name}/tables/{table}/rows` and `.jhtml` pages (`GET /api/bots/{bot_name}/files/{path}`, `GET /api/attachments/{id}/download?inline=true`) expose table data to every `may_use` user.
- **Write boundaries**: `generic_writes = False` (or a subset like `{"add"}`) and `page_writes = False` block generic `ergo_table_*` tools and built-in `ergo.table.*` page actions (`add`, `update`, `delete`), but do **not** restrict custom `@bot_tool` / `@page_action` ORM calls, migrations, or cascades.
- **Page sandbox & prompt leakage paths**:
  - `.jhtml` templates run in Jinja's read-only `TableView` sandbox (`MAX_ROWS = 1000`) and iframe CSP `sandbox allow-scripts ...` (opaque origin, no cookies).
  - `ergo.ask` / `blocks.button(ask=...)` posts text into a chat session (`ask_page_action`), triggering an LLM turn.
  - `page_actions.context_text(session)` (`bots/runtime.py`) injects recent `@page_action` calls (args and results) into unrestricted LLM turns automatically.
  - `ergo_page_preview` and `ergo_config_repo_preview` return up to 1,500 / 3,000 chars of rendered page text (including live table rows if populated) into the LLM tool loop.

### Engine Contracts for Non-Advanced Telegram Rooms

To guarantee Telegram messages in non-advanced rooms **never enter external model prompts by default**:

1. **Do not store non-advanced room messages as `SessionMessage`s of an LLM chat**: Even `TelegramPlugin.capture_passive()` (which stores `SessionMessage` rows without starting a turn) exposes those rows to the *next* turn's `MessageContextSource` / native history, `OverviewSource`, `ergo_chat_history_*`, compaction, and title generation. Archive non-advanced Telegram rooms directly into `BotTable` rows via Telethon instead, and fail closed on any room not explicitly marked advanced/opted in.
2. **Gate all external calls (including `gemini-decision-2`) behind explicit room opt-in**: Neither `Bot.ask()`, `run_structured_call()`, `make_ancillary_engine()`, nor direct `POST /v1beta/decisions` calls may run on a room unless the room is explicitly configured/approved for external inference.
3. **Disable/restrict automatic LLM context & memory plugins**:
   - `Bot.context_builder()` (`bots/runtime.py`) automatically runs `@bot_context` functions, `page_actions.context_text`, `recorded_reports`, `OverviewSource` (`orchestration`, carrying up to 5 latest message snippets per visible session), `ergo_kb`, and `hindsight_memory` (`always_context_sources` + `after_turn` retain).
   - For a private archive bot, omit `hindsight_memory` (or set `prefetch: off` and `retain: off`), avoid `@bot_context` helpers that dump non-advanced table rows, and keep `private: true`.
   - Do not send non-advanced room audio through `DJANGO_ERGO["AUDIO_TRANSCRIBER"]` (which may call a public transcriber such as `openai_transcriber`).
4. **Enforce `providers.yaml` `privacy:` / `private_pools:` (`bots/pool_config.py`, `bots/pools.py`)**:
   - Listing the bot under `privacy.<policy>.bots` in `providers.yaml` with `allow: [<private_pool>]` (or `allow: []` for zero external inference) causes `Bot._normal_engine_spec`, `Bot.make_engine`, `Bot.make_ancillary_engine`, `pools.privacy_for`, `registry.privacy_readable`, `overview.collect`, `history_sources`, `hindsight_memory`, and `web_search` to fail closed (`PolicyError`) before any external model, ancillary call, or public search can run.
   - Direct `/v1beta/decisions` helpers in bot tools/workers should likewise check `pools.privacy_for(bot, session)` and refuse when the active privacy policy does not allow `google/gemini-decision-2`.

## 5. Bot Migrations & Page Preview / Testing APIs

### Generated Bot Migrations (`src/django_ergo/management/commands/`)

```bash
# Generate migrations for a bot folder's tables (into <bot>/migrations/)
python -m django ergo_bot_makemigrations path/to/bot [--name add_archive] [--check]
ergonaut manage ergo_bot_makemigrations path/to/bot [--name add_archive] [--check]

# Apply committed bot-folder migrations (Ergonaut also runs this on start/pull)
python -m django ergo_bot_migrate path/to/bots [more/bots ...]
ergonaut manage ergo_bot_migrate path/to/bots
```

The `bot_management` plugin also invokes `ergo_bot_makemigrations` automatically in `make_migrations()` before `preview()` and `diff()`.

### Page Preview & Testing APIs

- **CLI preview (rolled-back transaction, runs bot migrations and seeds up to 4 sample rows per empty table)**:
  - `python -m django ergo_bot_preview path/to/bot pages/dashboard.jhtml [--no-samples]` (or `ergonaut manage ergo_bot_preview ...`), defined in `src/django_ergo/management/commands/ergo_bot_preview.py`. Outputs JSON `{"ok": true, "preview": "...", "notes": [...]}` or `{"ok": false, "error": "...", "notes": [...]}`.
- **Bot tools**:
  - `ergo_page_preview(page="", source="")` (`src/django_ergo/plugins/pages.py`) -> `PagesPlugin.preview()` -> `PagesPlugin.check()` -> `render_page()` + `page_text(html, 1500)`.
  - `ergo_config_repo_preview(path)` (`src/django_ergo/plugins/bot_management.py`) -> runs `ergo_bot_makemigrations` + `ergo_bot_preview` against the draft checkout.
- **Python library APIs (`src/django_ergo/bots/pages.py`)**:
  - `render_page(bot, source, *, user=None, title="", page_path="", asset_url=None) -> str` (raises `PageError`)
  - `page_text(html, limit=4000) -> str`
  - `blocks_source(title, blocks) -> str`
  - `error_page(message, title="") -> str`
  - `bot_file(bot, relative) -> Path | None`
- **Ergonaut HTTP endpoints (`ergonaut/ergonaut/api/bots.py`)**:
  - `GET /api/bots/{bot_name}/files/{path}` (renders `.jhtml` sandboxed via `render_or_error`)
  - `GET /api/attachments/{attachment_id}/download?inline=true` (renders chat `.jhtml` attachments sandboxed)
  - `POST /api/bots/{bot}/actions/{name}` (executes `@page_action`, `ergo.table.*`, `ergo.ask`)

## 6. Archive table read boundary and deployment contract

`BotTable.generic_reads` is a boolean, inherited and `True` by default. Set
`generic_reads = False` **and** `generic_writes = False` on every archive message,
user, room and tag model. Leave Playbook at the defaults (`True` for both).
This requires no database migration. The archive bot's tables are owned by its
bot repository; this engine branch does not contain those model definitions.

The flag hides the table from the automatic tables skill's instructions and
context listing and excludes it from every generic table tool (including writes
that could return a row). Direct schema/description/query/aggregation entry
points refuse it. Forward FK names, `_id` aliases, nested traversal, filtering,
exclusion, boolean predicates, projection, grouping and metrics cannot refer to
a hidden target, including when the starting table is readable. Default row
serialization omits such FKs. Unknown table tool calls give a concise error
listing only readable tables. There are no separate generic table get, export
or related tools in this source tree; any future ones must use these guards.

Owner HTTP table browsing, trusted `ctx.table(...).objects`, Python schedules,
and owner page rendering remain available. Model-facing page previews (both the
pages plugin and `ergo_bot_preview`, also used by config-repo preview) refuse to
render bots with hidden tables, before reading rows or generating samples.
Custom Python tools, context callbacks, page action results and files are trusted
code, not sandboxed by this flag: do not return archive content from them into
model context. `private: true` restricts cross-bot access, not process access.

There is **no supported bot-local blanket inference-disable option** in the
current definition/runtime. The supported routing control is a valid policy in
the registry's effective `providers.yaml`, at the top of a configured bot path
(`ergonaut/apps/bots/loading.py:_add_providers`, `bots/providers.py:load_providers`):

```yaml
privacy:
  archive_no_inference:
    bots: [YOUR_EXACT_ARCHIVE_BOT_NAME]
    allow: []
```

This policy blocks ordinary engine selection and ancillary engines (including
titles/compaction); trusted Python schedules/tools/pages do not need an engine.
Do not treat a file inside an individual bot directory as automatically active:
`Bot.providers` reads the current registry provider configuration. Validate that
the registry actually loaded this policy before admitting archive data; initial
provider parse failure is logged and can leave default Providers in place.
This task does not modify deployment configuration. If only bot-local edits are
available, blanket inference disable is blocked pending registry policy adoption.
Direct authorized Decisions HTTP helpers bypass engine routing and require their
own explicit consent/data gate; the empty allow list is not an HTTP firewall.

`ToolContext.secret(name)` uses exactly
`name + "__" + re.sub(r"\W", "_", user.get_username()).upper()` when a user
exists, then falls back to the unsuffixed name, then the supplied default.
Protected names are rejected and empty values fall through. This formula was
verified from source without reading any users or secret values.

Isolated regression command (SQLite memory database; no dotenv/live settings):

```bash
.venv/bin/pytest -q -o addopts='' --ds=tests.privacy_boundary.settings \
  --confcutdir=tests/privacy_boundary tests/privacy_boundary
```

## Phase 1 rollout decision — Lee, 2026-12-20 18:42 UTC

The companion bot uses the built-in `ConversationAttachment.file.storage` backend
with separate hidden `TelegramAttachment` records: no archive
`ConversationAttachment`/`SessionMessage` rows or automatic model context. Hash-keyed
bot/owner paths under `ergo/attachments/telegram-private/` must not be publicly
served or exposed as URLs. Reuse existing storage; no new PVC or storage service.
This provides application ACL separation, not sandbox isolation from trusted code,
same-UID processes or administrators. Verify the deployed backend remains private
before admitting credentials or archive bytes.

CDN-only attachments may remain visibly `deferred_cdn` for Phase 1, never falsely
reported downloaded. Same-DC and cross-DC download paths remain included.
Telegram credentials will be supplied later; inactive rollout must leave all
credential-dependent work as no-ops and Decisions tagging disabled. Deploy this
runtime privacy boundary first, then the companion bot; verify the effective root
`providers.yaml` deny-inference policy before future credential activation.
