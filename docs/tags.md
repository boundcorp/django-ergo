# Thread tags

Threads and chats carry **open key-value tags** (such as `project:storytime`,
`kind:fix`, `priority:high`, or bare `urgent`). There is no core project
registry and no closed vocabulary: any valid key-value tag is accepted by
default, while bots may optionally declare autocomplete hints in `bot.yaml`
(or deployment-wide in `ergonaut.yaml`).

## Storage & precedence

- **`ThreadTag` (`django_ergo.conversation.models.ThreadTag`)**:
  Source-of-truth rows storing `session`, `key`, `value` (`""` for bare tags),
  `source` (`user`, `agent`, or `derived`), `actor`, `reason`, `created_at`,
  `removed_at`, and `removed_by`. Active rows (`removed_at IS NULL`) have a
  partial unique constraint on `(session, key, value)`. Removals set
  `removed_at` rather than deleting history.
- **`ConversationSession.tags`**:
  A PostgreSQL `ArrayField` with a GIN index (`session_tags_gin`) mirroring
  sorted active tags formatted as `"key:value"` (or `"key"` when `value == ""`).
  Tags never live in `ConversationSession.metadata`, avoiding read-modify-write
  clobbers.
- **Canonical writer (`django_ergo.bots.tags.set_tags` / `update_tags`)**:
  Updates `ThreadTag` rows and `ConversationSession.tags` together inside
  `transaction.atomic()` with `select_for_update()` on the session row, without
  touching `ConversationSession.updated_at`.
- **Source precedence (`user > agent > derived`)**:
  - Lower-precedence writers cannot remove or overwrite higher-precedence
    active tags (`derived` cannot remove/replace `agent` or `user`; `agent`
    cannot remove/replace `user`).
  - Adding an already-active tag from a higher-precedence source upgrades that
    row's `source` (and `actor`/`reason`).
  - By default keys are multi-valued (`topic:a` and `topic:b` can coexist).
    Keys marked `exclusive: true` in `tags:` hints (or passed via
    `exclusive_keys`) keep at most one active value per key.
  - Project auto-derivation (`derive_project_tag`) is conservative: if `user` or
    `agent` holds any active `project` tag, `derived` leaves all `project` tags
    untouched; otherwise it maintains a single `derived` `project:<slug>` tag.

## Validation & limits

- **Key**: must match `^[a-z0-9][a-z0-9._-]{0,63}$`.
- **Value**: `""` for bare key tags; otherwise stripped, at most 128 characters,
  forbidding whitespace, commas (`,`), wildcards (`*`), and Unicode control
  characters.
- **Per-thread cap**: at most `MAX_TAGS_PER_THREAD` (32) active tags per
  thread.

## Optional `tags:` hints in `bot.yaml` and `ergonaut.yaml`

Both `bot.yaml` and `ergonaut.yaml` accept an optional `tags:` block for UI
autocomplete hints and optional per-key `exclusive` behavior:

```yaml
tags:
  strict: false # open by default; set true only to reject unconfigured tags
  keys:
    kind:
      description: Work category
      exclusive: true
      values:
        fix: Bug fix
        feature: New capability
        ops: Operations
    priority:
      exclusive: true
      values: [low, medium, high, urgent]
    urgent:
      description: Needs immediate attention
```

When `strict` is `false` (the default), ad-hoc valid tags are never rejected.
When `strict: true`, only configured keys (and configured values unless the key
sets `open: true`) are accepted.

## Filter grammar

`django_ergo.bots.tags.filter_sessions(qs, tags)` parses one or more filter
terms and compiles them against `ConversationSession.tags` (using GIN `@>` /
`&&` for exact tags):

- **Exact**: `project:storytime` (or bare `urgent` for `value == ""`)
- **Wildcard**: `project:*` (matches any active tag whose key is `project`)
- **Negation**: `-kind:ops`, `-project:*` (excludes matching sessions)
- **Comma OR within one term**: `project:storytime,project:pds` (or mixed
  `kind:ops,-env:prod`, or `-kind:ops,-kind:test` which ORs the negated atoms:
  matches sessions without `kind:ops` OR without `kind:test`)
- **Repeated terms ANDed**: `["project:storytime", "-kind:ops"]` (or
  `["-kind:ops", "-kind:test"]` to exclude both)

Malformed expressions raise `TagError` (HTTP 400 in the API, `ToolError` in
agent tools).

## Read & mutation surfaces

- **API (`ergonaut/ergonaut/api/bots.py`)**:
  - `GET /api/sessions?tag=...` (repeatable `tag` query param) and
    `SessionOut.tags` (`list[str]`).
  - `GET /api/bots/{bot}` (`BotDetailOut.tags`) and `GET /api/bots/{bot}/tags`
    expose merged autocomplete hints.
  - `POST /api/sessions/{session_id}/tags` (`{"tags": [...]}`) replaces the
    session's active tags as `source="user"`.
  - `PATCH /api/sessions/{session_id}/tags` (`{"add": [...], "remove": [...],
    "reason": "..."}`) adds/removes tags as `source="user"`.
  - Both endpoints are owner-scoped and return `{"id", "tags", "entries"}`.
- **Agent tools (`django_ergo.bots.orchestrator`)**:
  - `ergo_thread_list(tags=...)` and `ergo_portfolio_status(tags=...)` accept
    optional `tags` filters and include `tags` in returned thread rows.
  - `ergo_thread_tag(thread_id="", bot="", add=[...], remove=[...], reason="")`
    writes with `source="agent"`.
- **Orca auto-derivation (`django_ergo.plugins.orca`)**:
  - When `scan_usage` resolves a verified `project` (`remote` present and
    `confidence != "unresolved"`), it slugifies the project name and stamps
    `project:<name>` with `source="derived"` via `derive_project_tag` (never
    overriding `user` or `agent` `project` tags, and wrapped defensively so
    derivation never breaks usage recording or worker completion).
- **UI (`ergonaut/frontend`)**:
  - Compact tag chips on `Sidebar`, `ThreadsPage`, and `Sessions`.
  - Free-form + autocomplete `TagFilterControl` on `ThreadsPage` and `Sessions`
    wired to `GET /api/sessions?tag=...`.
  - Inline removable tag chips + `+ tag` editor beside the session title in
    `Chat.tsx`.
