# Worker chat-history tools

Status: designed, flag off. No agent is started, and no credential file is
read. Coding-worker terms for agy are in [antigravity.md](antigravity.md).

Every Orca coding worker (Claude Code, Codex, omp, agy) should get the same
read-only history tools a bot already has (`ergo_chat_history_*`), through
that agent's own MCP config. Ergo does not sit in the agent's model loop.

## What a worker gets today

Checked in this tree on 2026-12-05. There is no worker-facing Ergonaut MCP
server, and none is injected per agent.

`ergo_agent_start` / `orca_start_worker` create an Orca task and then run
`orca orchestration worker-start` (`src/django_ergo/plugins/orca.py`
`OrcaPlugin.dispatch`, the argv at lines 1074-1088). The arguments are
`--task`, `--worktree`, `--agent`, `--run`, `--from`, plus model flags from
`launch_model_args`. There is no MCP flag, no token, and no config file
written into the worktree before start.

`local_shell` (`src/django_ergo/plugins/local_shell.py` `argv`, lines
625-649) starts `claude -p` or `codex exec` with permission, sandbox and
model flags. It does not pass an MCP server. Codex transcripts can record
an `mcp_tool_call` (line 346) if the agent already had one configured; Ergo
does not add it.

`conversation/engines/claude_code_mcp.py` is not a worker relay. The Claude
Code **chat** engine starts it so the CLI can list Ergo's tools, then runs
in `dontAsk` so the CLI denies the calls and Ergo runs them. A call that
reaches the script gets an error. That is the prohibited shape for agy
(see antigravity.md) and it is not wired to Orca workers.

Claude Code and Codex workers can be given the `ergo-client` skill by hand
(`docs/agent-skills.md`). That skill's `ergonaut-remote` command uses a user
API key. The key is the whole API (threads, sends, approvals), not a
per-worker read-only history scope, and it is not minted at worker start.

## One endpoint, each agent's config

The server is `python3 -m django_ergo.bots.worker_chat_mcp`. It speaks
newline JSON-RPC and runs `MessageHistoryToolkit` inside the token's scope.
It is the same server for every agent. #437's `agy_mcp_bridge.py` is not
this: that socket exists only for one delegated chat turn and exposes the
bot's full toolkit. Do not point a coding worker at it.

`DJANGO_ERGO["WORKER_CHAT_TOOLS_ENABLED"]` defaults to false.
`WORKER_CHAT_TOOLS_TTL_SECONDS` defaults to 2 hours. While the flag is off,
`mint_token` and `write_workspace_mcp` raise, and the server returns a tool
error.

`mint_token(user, worker_id, bot_name)` returns a Django-signed blob
(`salt=worker-chat-tools-v1`) with the user id, username, email, worker id,
bot name and `purpose=chat_history_read`. It is not an `ApiKey` and not an
agent login. A household bot name (`kitchen`, `boundcorp`) cannot mint one.

A session is readable only when all of these hold:

- the token's bot is not excluded, and the session's bot is not excluded;
- `session.user` is the token's user (the chat that started the worker);
- the bot is not `kitchen` or `boundcorp`;
- the bot is not `private: true` and not `self_health.scope: personal`;
- the bot has no `telegram` plugin;
- no user message has an author other than that user. Empty author is the
  session owner. `kind: bot` and `kind: system` are Ergo. Any other kind
  closes the chat.

Unknown bot names (not in the loaded registry) are out of scope. `open_link`
cannot see a chat that failed this list. The registered tools are only
`ergo_chat_history_sources`, `_read`, `_tail`, `_around`, `_open_link`,
`_by_date` and `_search`.

Each call logs `worker_chat_tools` with worker id, tool name, ok/fail, an
optional source id, and a timestamp. Not the token, not message text, not
agent credentials.

## Where each agent reads MCP

From each CLI's own help on devbox, 2026-12-05. No credential file was opened.

| Agent | Supported config | What Ergo can write per worker | Gap |
|---|---|---|---|
| Claude Code | `claude mcp add --scope local` (default local; also `user`, `project`). Project servers live in `.mcp.json` and stay pending until the folder trusts them (`claude mcp` help: "Unapproved .mcp.json servers are shown as Pending"). | With the flag on, `write_workspace_mcp(..., "claude")` writes `.mcp.json` in the worktree. | Orca's `worker-start` argv has no `--mcp-config`. A fresh worktree still needs Claude's MCP approval, which this PR does not grant. |
| Codex | `codex mcp add` writes the user config `~/.codex/config.toml` (help: overrides load from that file). `--env` is for the server process. No project-scope flag in `codex mcp add --help`. | Nothing user-global. A per-worker token must not be written to `~/.codex`. | Needs an Orca/Codex per-run `-c` (or a project config Codex actually loads) that Ergonaut's `worker-start` does not pass. |
| omp | `omp --config` loads an extra config.yml overlay for one run (`omp --help`). `omp mcp` is not a subcommand; it falls through to launch help. No `mcpServers` key was found in omp's help. | Not written. | The overlay key for an MCP server is unverified. Do not invent one. |
| agy | Global `~/.gemini/config/mcp_config.json` (`mcpServers.<name>.command/args/env` or `url`). `agy mcp add [--env KEY=value] <name> <command>`. Headless `--print` also loads workspace `.agents/mcp_config.json` (observed on the #437 branch, agy 1.5.23). | With the flag on, `write_workspace_mcp(..., "antigravity")` writes `.agents/mcp_config.json`. Do not write the global file. | Interactive Orca workers may not load the workspace file. That is unverified. Confirm before relying on it. `--settings` is not the MCP store. |

`write_workspace_mcp` always also writes `ergo-worker-mcp.json` in the
worktree (the agent-agnostic spec). It does not run while the flag is off,
and `orca.py` does not call it yet: attaching it inside `dispatch` before
`worker-start` is the remaining launcher change, and it stays off until the
flag is on and the gaps above are closed for that agent.

## Turning it on

1. Lee confirms the scope (household names, personal bots, cross-bot reads
   of the same user).
2. Close the per-agent gap in the table for each agent that should receive
   the tools. Writing a file the agent does not load is not "automatic".
3. Set `WORKER_CHAT_TOOLS_ENABLED` and call `write_workspace_mcp` from
   `OrcaPlugin.dispatch` after the worktree exists and before
   `worker-start`, with a token minted for that chat's user and bot.
4. The MCP process must see Ergonaut's database and bot registry. A worker
   on devbox talking to a remote Ergonaut needs an HTTP form later; this
   cut is stdio.
