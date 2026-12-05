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
  bot, and no other bot's chats.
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

Checked on devbox 2026-12-05. Versions: Claude Code 2.1.337, Codex CLI
0.171.0, omp 18.12.6, agy 1.5.23. No credential file was opened.

| Agent | What Ergo writes | Verified | Not wired, and why |
|---|---|---|---|
| Claude Code | `.mcp.json` in the worktree, plus the proxy. Folder trust is the existing `seed_claude_trust` (`hasTrustDialogAccepted`). | In a temp `HOME`, a trusted folder's `claude mcp list` and `claude mcp get` started the stdio command from `.mcp.json` (health check, not "Pending"). Trust alone was enough; the extra approval keys were not required for that check. | A live Orca worker session was not started. `worker-start` has no `--mcp-config`; the project file is what this Claude loads. |
| omp | `mcp.json` in the worktree, `$schema` set to omp's mcp schema URL, plus the proxy. | `omp config get mcp.enableProjectConfig` is true ("Load .mcp.json/mcp.json from project root"). omp 18.12.6's binary disables a project file whose `$schema` is not that URL. | The binary was not observed spawning the server (no headless list command that connects without a model turn). |
| Codex | Nothing. | `codex mcp list` with an isolated `CODEX_HOME` loaded `$CODEX_HOME/config.toml` and did not load a project `.codex/config.toml`. `worker-start --help` has no `-c` and no env flag. | A per-worker token must not be written to `~/.codex`. No verified per-run config Orca passes. |
| agy | Nothing. | `agy mcp list` in a directory that contained `.agents/mcp_config.json` printed "No MCP servers configured." The binary's documented store is `~/.gemini/config/mcp_config.json`. That file was not read and is not written. | Interactive and `--print` workspace load were not verified. A `--print` check would start a model turn. Do not guess. |

`OrcaPlugin._launch_agent` calls `attach_worker_chat_tools` after Claude
folder trust and before `worker-start`. Claude and omp get the files.
Codex and agy get none.

## Smoke test

Start a Claude or omp worker from the storytime bot. Have it call
`ergo_chat_history_sources`. It should list storytime chats for that user
and not list ficsit or personal chats: sources are only the starting bot's
sessions, and personal is `private: true`, so `open_link` to a personal
chat is refused the same way storytime's own history tools refuse it.
A ficsit chat is not in the source list; opening one by link succeeds only
if storytime's own `linked_source` would open it.
