---
name: ergo-client
description: Use an Ergonaut server's bots from outside it (Claude Code, Codex, a script or another server's bot). List bots, start threads, send messages and wait for replies, follow workers and PRs, and answer approvals. Use it whenever work should be delegated to an Ergo bot or you need to check what a bot is doing.
install: [claude, codex]
---
# Ergo client

Ergonaut hosts Ergo bots. Each person has a **main chat** with each bot, and
can also have **named chats** and **threads**, which are child chats for one
piece of work. A turn can call tools, start **workers** (background jobs such
as an Orca coding agent), message other bots' threads, and stop to wait for
someone to **approve** a risky tool call. Everything you can do in the web
app, you can also do through its API with an API key.

## Connecting

You need the server's URL and an API key (`ergo_...`). The person makes the
key in the web app (**API keys**, at the bottom of the sidebar), or an admin
runs `ergonaut manage api_key create <user> --name <where>` on the server. A
key acts as that person, with their access. Never print a key, commit it or
put it in a prompt.

```bash
ergonaut-remote login https://ergo.example.com --name prod     # asks for the key; saved in ~/.config/ergonaut/remote.json (0600)
ergonaut-remote whoami                                         # who you are and the server's version
```

`ergonaut-remote` is `scripts/ergonaut_remote.py` in this skill's folder. If the installer put it
on your PATH, run `ergonaut-remote`. Otherwise run `python3 <this skill's folder>/scripts/ergonaut_remote.py`.
It needs only Python 3.10+. On a machine with Ergonaut installed,
`ergonaut remote ...` is the same command. `ERGONAUT_URL` with `ERGONAUT_API_KEY`, or
`ERGONAUT_SERVER=<name>`, override the saved default. `--server NAME` picks a
server for one command.

When you are an Ergo bot using this skill, the `ergo_client_*` tools run the
same commands against `ERGONAUT_URL` with `ERGONAUT_API_KEY`, which are secrets set
on your server.

## Finding your way

```bash
ergonaut-remote bots                            # bots you can use, their chats, whether they take threads
ergonaut-remote bot devbox                      # its skills and tools, schedules, tables, model
ergonaut-remote threads --bucket waiting        # chats waiting on you (approval, question, failure)
ergonaut-remote threads --bot devbox --limit 10 # newest first, each with its status line, workers and PRs
ergonaut-remote show <session>                  # transcript (tool calls clipped), workers, requests, PRs, approvals
ergonaut-remote show <session> --full --limit 100
ergonaut-remote show 'https://ergo.example.com/s/<id>#m-12'   # a linked message and the ones around it
```

Wherever a command takes a session, you can give a full id, a unique id
prefix of 6 or more characters, a chat link, `BOT` for your main chat with
it, or `BOT:CHAT` for a named chat.

When someone pastes a link to a chat message (`https://<host>/s/<chat id>#m-<line>`,
from the time on a message in the web app), open it with `ergonaut-remote show <link>`:
it prints the messages around that line and marks the linked one. The link's
host picks the saved server with that URL.

Thread buckets mean the same as in the sidebar:

- `waiting`: needs the person.
- `working`: a turn or worker is running.
- `review`: idle with an open PR.
- `idle`: nothing running and nothing open.
- `resolved`: archived.

## Delegating work

Start a **thread** for each self-contained task. Use the **main chat** for
quick questions and for asking an orchestrating bot to route work.

```bash
ergonaut-remote new devbox "Fix the flaky upload test in django-ergo; open a PR" --title "Flaky upload test"
ergonaut-remote new devbox "..." --wait                  # block until the reply (default limit 900s)
ergonaut-remote send <session> "Also add a regression test" --wait
ergonaut-remote send <session> "Here are the deliverables" --attach preview.png --attach artwork.svg
ergonaut-remote wait <session>                           # wait for whatever runs now, then print the reply
```
`--attach` uploads each local file to that same chat, then sends the message
with its attachment IDs. Run the client on the host holding the artifacts; it
does not put base64 or file contents into the message. The server's upload limit
also applies. Do not upload the same deliverable twice.


- A message sent while a turn runs steers that turn. `--interrupt` stops
  the running turn first, so your message starts a new one.
- Write the task the way you would brief a colleague. Say what done means
  (a PR, a report, an answer), which repo and branch to use, and any
  constraint. The bot can't see your conversation.
- Long work (an Orca worker writing code) keeps going after the reply. The
  thread shows `workers:1/1`, and the bot gets a new message when the worker
  finishes. Check back with `ergonaut-remote show` or `ergonaut-remote threads` rather than
  holding a `--wait` open for hours.
- `ergonaut-remote worker-log <session> <worker-id>` shows a worker's recent output
  when you need to see why it stalled.
- Exit code 3 from `--wait` means it is still working. That is not a
  failure; check later.

## Approvals, failures and control

```bash
ergonaut-remote show <session>               # inspect the complete pending batch and call ID
ergonaut-remote approve <session> --shown-call-id '<id>' --shown-approvals '<batch JSON>' --wait
ergonaut-remote approve <session> --call-id '<id>' --shown-approvals-file batch.json --deny
ergonaut-remote approve <session> --from-show reviewed_show.txt --wait
ergonaut-remote resume <session>             # retry a turn that failed or hit its step limit
ergonaut-remote stop <session>               # stop the running turn
ergonaut-remote close <session>              # archive a finished thread
ergonaut-remote close <session> --deny-pending --from-show reviewed_show.txt
ergonaut-remote models devbox                # models the bot's chats can use
ergonaut-remote models --session <session> --set openai/gpt-6-sol
```

Copy the displayed call ID and complete batch unchanged (or save `show` output to
a file and pass `--from-show <file>`, which reads only your saved snapshot and
never re-fetches from the server). The server rejects a different or stale
batch; never reconstruct it from a summary. `close --deny-pending` requires the
same reviewed approval evidence and fails closed without it. The bot tool
`ergo_client_approve` takes the same values, so its own approval shows exactly
what will be approved remotely.

Approve only what the person asked for or would clearly want. Tool calls
that spend money, message people, merge, deploy or delete need the
person's own say-so. When in doubt, show them the pending call (`ergonaut-remote show`)
and ask.

## Anything else

`ergonaut-remote api METHOD PATH [JSON]` calls any endpoint, for example
`ergonaut-remote api GET /bots/devbox/tree` or `ergonaut-remote api GET /calls/<call-id>` for a
turn's full system prompt and transcript. Add `--json` to any command for
the raw API output. The schema browser is at `<server>/api/docs` for staff
users.

## Local hosts and desktop spokes

For local installation and setup, use the `ergonaut-local` skill.
`ergonaut-remote status --ensure-up --wait-timeout 60` authenticates against the
configured server and can start an unreachable loopback host in the background.
`ergonaut-remote report-work --summary "Work completed" --cwd . --tags feature`
reports the repository, branch and summary to a spoke session without running
an inference turn. Reuse its session ID with `--session` for later updates.
For pending approvals, prefer `approval_call_id` when present; `id` is the
fallback for older calls. Always send the reviewed `shown_call_id` and complete
`shown_approvals` batch unchanged.
