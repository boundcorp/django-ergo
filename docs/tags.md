# Thread tags

Threads can carry tags from a vocabulary. The vocabulary is config. The
stored tags are rows plus a filter index. Deciders, the chat UI and the
agent tool that edits tags are not built yet. See
`docs/design/thread-tags-and-deciders.md`.

## Where the vocabulary comes from

Three layers, later ones win on the same family name:

1. `DJANGO_ERGO["DEFAULT_TAGS"]` in `django_ergo.settings`. Today that is
   `kind` (shown bare, one value), `priority` (`low`, `medium`, `high`,
   `urgent`; not `paused`, which is already a session status) and `project`
   (one value, filled from the registry).
2. `tags.yaml` at the top of the bot path, beside `providers.yaml`. It holds
   shared families and the `projects:` registry (slug, name, aliases, repos,
   tier). A missing file means the defaults. A file that does not parse is
   skipped and the error is recorded with the other bot-load failures; bots
   still start.
3. A `tags:` block in `bot.yaml`: `include`, `exclude`, `families` (bot-only)
   and `extend` (add values to a family). Unknown keys are an error.

A tag is stored as `family:value`. `kind` is `display: bare`, so a chip may
show `fix` and a filter accepts `fix` or `kind:fix`. That is config. Project
aliases normalize (`project:meditate` becomes the registry slug).

## Storage

`ConversationSession.tags` is a Postgres array and the filter index (GIN).
`ThreadTag` rows are the history: a removal sets `removed_at` and is not
deleted. Only `django_ergo.bots.tags.set_tags` writes either, inside one
transaction, and it does not touch `updated_at`.

Precedence is user, then agent, then derived, then decider. A lower source
cannot remove or replace a higher one. An exclusive family keeps one live
value. Adding a tag a lower source already set upgrades that row.

`set_tags` rejects unknown values. A user may invent a value only in a family
marked `open: true` (off by default). `priority` can be set by a user or an
agent, not by a decider.

## Filtering

`filter_sessions(qs, tags, not_tags=..., vocabulary=...)` is the read path.
Each list item is ANDed. A comma inside one item is OR. `project:*` means any
project tag; `-project:*` means none. The Ergonaut `?tag=` API is not wired
yet; it should call this.
