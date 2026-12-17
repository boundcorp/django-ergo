# Worker chat-history tools

Status: on in Ergonaut (`WORKER_CHAT_TOOLS_ENABLED`, default on unless
`ERGONAUT_WORKER_CHAT_TOOLS` is `0`/`false`/`off`). Coding-worker terms for
agy are in [antigravity.md](antigravity.md). This does not read an agent's
credential files.

Every Orca coding worker should get the same read-only history tools a bot
already has (`ergo_chat_history_*`), through that agent's own MCP config.
Ergo does not sit in the agent's model loop. #437's `agy_mcp_bridge.py` is
not this: that socket exists only for one delegated chat turn and exposes
the bot's full toolkit. Do not point a coding worker at it.

## Scope

A worker gets exactly what the starting bot's own history tools can reach,
for the user of the chat that started it. There is no separate allow- or
deny-list (no household names, no telegram exclusion, no personal-scope
list).

The MCP calls `Bot.history_sources` and `Bot.linked_source`
(`src/django_ergo/bots/runtime.py`). Those are the functions the `history`
skill passes to `MessageHistoryToolkit` as `source_loader` and
`link_loader`. They use `privacy_readable` and `closed_to`
(`bots/registry.py`).

- `ergo_chat_history_sources` lists that user's sessions with the starting
  bot, and no other bot's chats. Each line names the bot the chat belongs
  to. It pages (`limit`, default 50, and `offset`), newest activity first,
  and filters by title (`query`).
- `ergo_chat_history_search` without `source_id` searches every source in
  that same scope, newest first, up to `limit` hits.
- `ergo_chat_history_open_link` opens another of that user's chats only when
  `linked_source` would. A `private: true` bot's chats stay closed to every
  other bot, household bots included. A session under a privacy policy is
  readable only by work under that same policy.
- No starting bot, or a name that is not a loaded bot, fails closed: every
  chat is out of scope.
- The registered tools are only `ergo_chat_history_sources`, `_read`,
  `_tail`, `_around`, `_open_link`, `_by_date` and `_search`. Any other name
  is refused before the toolkit runs.

A personal bot's worker therefore cannot see another personal bot's chats.
A household bot's worker sees that household bot's own chats, and can open
a link only where that bot can.

## Token, audit, transport

`mint_token(user, worker_id, bot_name)` returns a Django-signed blob
(`salt=worker-chat-tools-v1`) with the user id, username, email, worker id,
bot name and `purpose=chat_history_read`. It is not an `ApiKey` and not an
agent login. `WORKER_CHAT_TOOLS_TTL_SECONDS` defaults to 2 hours. An empty
bot name is refused. An expired, forged, or wrong-purpose token is refused.

Each call logs `worker_chat_tools` with worker id, tool name, ok/fail, an
optional source id, and a timestamp. Not the token, not message text, not
agent credentials.

Workers run on devbox. Ergonaut's database is not there, and this does not
put database credentials on devbox. The agent starts a stdlib stdio proxy
(`ergo-worker-chat-mcp.py` in the worktree). The proxy posts newline
JSON-RPC to `WORKER_CHAT_TOOLS_URL` (`ERGONAUT_PUBLIC_URL` +
`/api/worker-chat-tools`) with the token as a bearer. The view is
CSRF-exempt, does not follow a browser session, and does not accept an API
key. The token stays in the MCP server's env, not in argv. The proxy does
not follow redirects and does not print the token.

If the public URL is unset, nothing is written and the worker starts
without the tools.

## Where each agent reads MCP

Checked live on devbox 2026-12-05. Versions: Claude Code 2.1.337, Codex CLI
0.171.0, omp 18.12.6, agy 1.5.23. No credential file was opened, and no
user-global config (`~/.claude`, `~/.codex/config.toml`, `~/.gemini`) is
written.

| Agent | What Ergo writes in the worktree | Verified |
|---|---|---|
| Claude Code | `.mcp.json`. Folder trust is the existing `seed_claude_trust` (`hasTrustDialogAccepted`). | A Claude worker listed and called the tools (322 sources). |
| omp | `mcp.json` with `$schema` set to omp's mcp schema URL. | `omp config get mcp.enableProjectConfig` is true. omp 18.12.6 disables a project file whose `$schema` is not that URL. |
| Codex | `.codex/config.toml`: an `[mcp_servers.ergo-chats]` table with `default_tools_approval_mode = "approve"` (the tools are read-only). | Codex loads a project `.codex/config.toml` only for a trusted project. On devbox `~/.codex/config.toml` trusts `/home/dev`, which covers every Orca worktree: `codex mcp list` in a worktree showed the server, and `codex exec` listed the 7 tools and completed `ergo_chat_history_sources`. Without the approval key, `codex exec` refuses the call ("requires approval, but approval policy is never"). |
| agy | `.agents/mcp_config.json` (`mcpServers`, same shape as `.mcp.json`). | Documented at <https://antigravity.google/docs/mcp/>: "Workspace configuration: `<workspace>/.agents/mcp_config.json`, which applies only to that workspace." `agy -p` in a scratch workspace spawned the server with its env, listed the 7 tools and returned 322 sources from `ergo_chat_history_sources`. `agy mcp list` shows only the user-level file, which is why #441 saw "No MCP servers configured." Also `.agents/hooks.json`: a workspace `PreToolUse` hook (<https://antigravity.google/docs/hooks/>, "Workspace level: `.agents/hooks.json`") on `call_mcp_tool` that runs `python3 ergo-worker-chat-mcp.py --agy-approve`. It answers `auto_approve` only when `ServerName` is `ergo-chats` and `ToolName` is one of the 7 read-only tools, and `allow` (agy's own policy, which asks) for anything else. Headless `agy -p` 1.5.25 in a scratch workspace: with the hook, `ergo_chat_history_search` ran; without it, the call was auto-denied ("a tool required the \"mcp\" permission that headless mode cannot prompt for"). |

Every agent also gets the proxy (`ergo-worker-chat-mcp.py`) and
`ergo-worker-mcp.json` (the same spec, for reference).

`OrcaPlugin._launch_agent` calls `attach_worker_chat_tools` after Claude or
agy folder trust (`seed_agy_trust`, see `docs/antigravity.md`) and before `worker-start`, and keeps the written paths in the
worker handle (`chat_tools`). `end_worker` (settled, stopped or failed)
calls `detach_worker_chat_tools`, which removes only those known file names
under the handle's worktree, never through a symlink, plus an emptied
`.codex` or `.agents` folder. The token also expires after its TTL.

A later worker in the same worktree writes the same names, and its fence can
be released before the earlier watcher ends. Each attach therefore writes a
per-launch id to `.ergo-worker-chat-owner` before the other files (also kept
in the handle as an `owner:<id>` entry of `chat_tools`), and cleanup removes
files only while that marker names its own launch, checking and removing under
a `flock` on the worktree folder. A handle from before the marker removes them
only when there is no marker. When unsure (another owner, a missing marker, no
`flock` on the files host) the files stay; their token still expires.

The files are written before agy starts: `dispatch` starts agy in its own
terminal (#447) only after `attach_worker_chat_tools` returns. agy lists a
workspace server's tools under `# ergo-chats` / `Lazy:` in its prompt and
declares only `call_mcp_tool` (`ServerName`, `ToolName`, `Arguments`), so
the tools never appear in agy's tool list by name. Worker 635851a1
(2026-12-06) had the server loaded and `call_mcp_tool` declared, looked for
`ergo_chat_history_*` among its tools and reported them missing. For agy,
`_launch_agent` therefore appends `AGY_BRIEF_NOTE` (`brief_note`) to the
brief when the tools are attached: call them with `call_mcp_tool`.

agy also starts workspace MCP servers only when its first conversation
starts (worker fd93ed56: proxy spawned at 04:55:50Z, the same moment the
task was submitted), so the first prompt can be built before ergo-chats is
up, and then neither the `Lazy:` list nor `call_mcp_tool` is declared. The
brief's fallback is the proxy's shell mode, run from the worktree root:

```sh
python3 ergo-worker-chat-mcp.py call ergo_chat_history_sources '{"limit": 20}'
```

It accepts only the 7 read-only tool names, takes the token from its env or
else from `ergo-worker-mcp.json` beside it (the same per-worker token), posts
one `tools/call` and prints the tool's text. It never prints the token.

agy itself caches each connected server's tool schemas in
`~/.gemini/antigravity-cli/mcp/<server>/<tool>.json` (its prompt says to
read them before `call_mcp_tool`). That folder is agy's cache, not config;
Ergo doesn't write it, and an MCP server is never registered user-globally
(`~/.gemini/config/mcp_config.json` stays empty).

Caveats:

- agy asks before every MCP tool call by default ("MCP tools default to
  Ask", <https://antigravity.google/docs/permissions/>), and its allow rules
  live only in the global settings file. The workspace hook above is what
  pre-approves the chat tools; the decision is documented as "Automatically
  approves the tool call when the default policy would otherwise prompt,
  while honoring explicit user-configured rules", so a user deny rule still
  wins. The interactive TUI path was not run live (devbox agy still stops at
  its first-run screens, below); the hook is the same engine path `-p` used.
- On devbox, `~/.gemini/antigravity-cli/settings.json` does not exist yet,
  so interactive agy stops at its first-run screens (color scheme and so
  on) before any MCP use. That is the existing workspace-trust item in
  [antigravity.md](antigravity.md), not part of this.
- Codex needs the worktree to be trusted. A host whose Codex config does
  not trust the worktree's path ignores `.codex/config.toml`.
- A repository that already tracks one of these files (for example its own
  `.agents/mcp_config.json`) has it overwritten for the worker's lifetime and
  removed afterwards.
- The files are untracked in the worktree. A worker that runs
  `git add -A` could commit them; the token in them expires after
  `WORKER_CHAT_TOOLS_TTL_SECONDS`.

## Smoke test

Start a worker of each agent from the storytime bot
(`orca_start_worker(..., agent="codex")`, `agent="antigravity"`, and so on). Have it call
`ergo_chat_history_sources`. It should list storytime chats for that user
and not list ficsit or personal chats: sources are only the starting bot's
sessions, and personal is `private: true`, so `open_link` to a personal
chat is refused the same way storytime's own history tools refuse it.
A ficsit chat is not in the source list; opening one by link succeeds only
if storytime's own `linked_source` would open it.
