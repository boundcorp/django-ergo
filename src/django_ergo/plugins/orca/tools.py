# Private facade helpers are shared within this package.
"""Plugin tool schemas, toolkit registration and context sources."""

from __future__ import annotations

import django_ergo.plugins.orca as _orca


class OrcaTools:
    def worker_functions(self) -> dict:
        return {"watch": self.watch}

    def agent_managers(self) -> dict[str, _orca.AgentManager]:
        return {self.manager.name: self.manager}

    @property
    def skill_requires(self) -> list[str]:
        return (
            ["agents", "workers"]
            if self.scoped_repositories is not None
            else ["agents"]
        )

    # -- plugin hooks ------------------------------------------------------

    def toolkits(self, ctx: _orca.ToolContext) -> list[_orca.Toolkit]:
        if not self._applies(ctx):
            return []
        return [_orca.FunctionToolkit(self._tools(), ctx)]

    def context_sources(
        self, ctx: _orca.ToolContext, message: str
    ) -> list[_orca.ContextSource]:
        if not self._applies(ctx):
            return []
        if self.scoped_repositories is not None:
            return [
                _orca.TextContextSource(
                    "Scoped Orca",
                    "Use ergo_agent_start with workspace equal to a configured repository alias: "
                    f"{', '.join(self.scoped_repositories)}. Each launch creates a clean origin/main "
                    "worktree without setup hooks. Prefer tier=medium (normal subscription pace); "
                    "only listed, priced chat models on approved coding subscriptions are admitted. "
                    "Questions and completion return here durably. Use ergo_agent_reply, "
                    "ergo_agent_stop and ergo_worker_list for this chat only. No raw Orca tools "
                    "are exposed. Launch admission is not shell-level isolation: the agent runs "
                    "with the execution host user's permissions. Launch permission does not "
                    "authorize merge, deployment, installation, credentials, save writes or spending.",
                )
            ]
        where = (
            f"the {self.environment!r} environment" if self.environment else "this host"
        )
        approval = (
            "orca_run asks the user to approve each call"
            if self.approve_changes
            else "orca_run runs without approval"
        )
        return [
            _orca.TextContextSource(
                "Orca",
                f"You manage Orca on {where} with the {self.executable} CLI. "
                f"Use orca_read for inventory; {approval}. Output is compact JSON; long "
                'output keeps only its start and end, so pass fields (e.g. ["id", "path", "branch"]) '
                "to list commands. Start coding agents only with ergo_agent_start (or "
                "orca_start_worker): it makes a supervised Orca worker that reports back to "
                "this chat and tracks its progress. Never start one with orca_run "
                "(orchestration worker-start, or a terminal with --command and sent "
                "text): this chat can't follow that agent or get its report. If "
                "orca_start_worker fails, tell the user its error rather than working "
                "around it. Send follow-up guidance with ergo_orca_instruct, not raw "
                "orca_run mail or terminal input. Inspect ergo_orca_instruction_status: "
                "queued/delivered mail and unverified acknowledgement claims are not "
                "authenticated model acceptance. Status sender/pane metadata is "
                "self-asserted; acceptance remains unknown without upstream attestation. "
                "Before stopping workers or "
                'anything else unusual, read the CLI\'s guides with orca_read ["skills", '
                '"get", "orca-cli"] and ["skills", "get", "orchestration"], and check '
                "the run and worker lists so you don't duplicate work.",
            )
        ]

    def _tools(self) -> list[_orca.BotTool]:
        if self.scoped_repositories is not None:
            return []
        plugin = self

        @_orca.bot_tool(
            name="orca_read",
            repeat_safe=True,
            # Native MAX_OUTPUT_CHARS = 40,000 middle-preserving trim.
            max_output_bytes=None,
            description=(
                "Run a read-only Orca CLI command: status, worktree ps/list/show, "
                "terminal list/read/show, repo list/show, orchestration "
                "run-list/worker-list/worker-read/worker-show, search, skills get, "
                "or any command with --help."
            ),
            parameters=_orca.ARGS_SCHEMA,
            required=["args"],
        )
        def read(args: list[str], fields: list[str] | None = None) -> str:
            return plugin.read(args, fields)

        @_orca.bot_tool(
            name="orca_run",
            # Native MAX_OUTPUT_CHARS = 40,000 middle-preserving trim.
            max_output_bytes=None,
            description=(
                "Run an Orca CLI command that changes state: create or remove "
                "worktrees and terminals, send to a terminal, stop or release "
                "workers. Not for starting workers: use orca_start_worker, which "
                "tracks the worker's progress and brings its report back here."
            ),
            parameters=_orca.ARGS_SCHEMA,
            required=["args"],
            requires_approval=self.approve_changes,
        )
        def run(args: list[str], fields: list[str] | None = None) -> str:
            return plugin.change(args, fields)

        @_orca.bot_tool(
            name="orca_attach",
            takes_context=True,
            description=(
                "Copy a file from an Orca worktree into this chat as an attachment, e.g. a "
                "screenshot, report or log a worker wrote. Lee can then open it in the chat; "
                "use ergo_attachments_look to see an image or PDF yourself."
            ),
            parameters={
                "worktree": {
                    "type": "string",
                    "description": "Worktree selector, e.g. id:<repo-id>::<path> or a path",
                },
                "path": {
                    "type": "string",
                    "description": "File path, relative to the worktree (or absolute inside it)",
                },
                "filename": {
                    "type": "string",
                    "description": "Name for the attachment (default: the file's name)",
                },
            },
            required=["worktree", "path"],
        )
        def attach(
            ctx: _orca.ToolContext, worktree: str, path: str, filename: str = ""
        ) -> dict:
            return plugin.attach(ctx, worktree, path, filename)

        @_orca.bot_tool(
            name="orca_upload",
            takes_context=True,
            description=(
                "Copy files from this chat (or files another chat shared with you: pass "
                "its session_id) into a folder of an Orca worktree, so a worker can use "
                "them, e.g. design mockups and a Penpot tree export. Tell the worker the "
                "paths in its brief."
            ),
            parameters={
                "worktree": {
                    "type": "string",
                    "description": "Worktree selector, e.g. id:<repo-id>::<path> or a path",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Filenames or file ids",
                },
                "folder": {
                    "type": "string",
                    "description": 'Folder in the worktree (default "design"); created if missing',
                },
                "session_id": {
                    "type": "string",
                    "description": "The chat the files are in (default: this one)",
                },
            },
            required=["worktree", "files"],
            requires_approval=self.approve_changes,
        )
        def upload(
            ctx: _orca.ToolContext,
            worktree: str,
            files: list[str],
            folder: str = "design",
            session_id: str = "",
        ) -> list[dict]:
            return plugin.upload(ctx, worktree, files, folder, session_id)

        @_orca.bot_tool(
            name="orca_screenshot",
            takes_context=True,
            description=(
                "Take a screenshot of an Orca browser tab and attach it to this chat (no approval: "
                "it only looks). Give the worktree, and the page id from tab list if the worktree "
                "has several tabs. Use ergo_attachments_look to see it yourself."
            ),
            parameters={
                "worktree": {
                    "type": "string",
                    "description": "Worktree selector, e.g. path:/home/dev/p/x",
                },
                "page": {
                    "type": "string",
                    "description": "Browser page id (tab list); default the active tab",
                },
                "image_format": {"type": "string", "enum": ["png", "jpeg"]},
            },
            required=[],
        )
        def screenshot(
            ctx: _orca.ToolContext,
            worktree: str = "",
            page: str = "",
            image_format: str = "png",
        ) -> dict:
            return plugin.screenshot(ctx, worktree, page, image_format)

        @_orca.bot_tool(
            name="orca_start_worker",
            takes_context=True,
            description=(
                "Start a supervised coding agent (an Orca worker) on a task in a worktree. It runs "
                "for minutes to hours; this chat shows it as a worker, and its report comes back here "
                "as a message when it's done, so don't wait or poll. The spec must be self-contained: "
                "target, change, constraints, ownership, and how to prove it's done."
            ),
            parameters={
                "spec": {"type": "string", "description": "The task, self-contained"},
                "worktree": {
                    "type": "string",
                    "description": "Exact worktree selector (id:<repo-id>::<path>) or path:<path>",
                },
                "agent": {
                    "type": "string",
                    "description": "Optional agent pin: codex, claude, omp or antigravity; default uses medium capability and subscription pace",
                },
                "title": {
                    "type": "string",
                    "description": "A short title for the task",
                },
                "model": {
                    "type": "string",
                    "description": "Model id or provider/model selector (for omp, a worker-only subscription such as xai-oauth/grok-4.7; Claude and OpenAI models run only on claude and codex)",
                },
                "effort": {
                    "type": "string",
                    "description": "Reasoning effort: the same or higher than the capability tier's; lower refuses",
                },
                "tier": {
                    "type": "string",
                    "description": (
                        "Pick agent, model and effort for a configured agents tier in "
                        "providers.yaml (including custom names) from a subscription "
                        "with the best safe pace score; prefer tier over provider pins "
                        "(default medium; an agent or model given with a tier must be one "
                        "of that tier's candidates, effort may only rise)"
                    ),
                },
                "supersedes_worker_id": {
                    "type": "string",
                    "description": "Optional previous Orca worker in this chat; context only",
                },
                "launch_key": {
                    "type": "string",
                    "description": "Request identity: retry the same key and original arguments for recovery; distinct intended jobs need distinct keys",
                },
                "selection_kind": {
                    "type": "string",
                    "enum": ["user_pin", "capability", "continuation"],
                    "description": "Reason category required for explicit GPT selection; continuation needs supersedes_worker_id or a same-key retry of an existing launch",
                },
                "selection_reason": {
                    "type": "string",
                    "description": "Concrete reason for exceptional selection; a user pin also needs authenticated authority",
                },
                "reuse_worker_id": {
                    "type": "string",
                    "description": "Reuse a live exact same-task worker; all original arguments and scope must match. Never interrupts or starts a duplicate.",
                },
                "authority_message_id": {
                    "type": "string",
                    "description": "Optional authenticated user message in this chat; context only",
                },
            },
            required=["spec", "worktree"],
            requires_approval=self.approve_changes,
            aliases={"prompt": "spec"},
        )
        def start_worker(  # noqa: PLR0913
            ctx: _orca.ToolContext,
            spec: str,
            worktree: str,
            agent: str = "",
            title: str = "",
            model: str = "",
            effort: str = "",
            tier: str = "",
            authority_message_id: str = "",
            supersedes_worker_id: str = "",
            launch_key: str = "",
            selection_kind: str = "",
            selection_reason: str = "",
            reuse_worker_id: str = "",
        ) -> dict:
            return plugin.start_worker(
                ctx,
                spec,
                worktree,
                agent,
                title,
                model,
                effort,
                tier,
                authority_message_id,
                supersedes_worker_id,
                launch_key,
                selection_kind,
                selection_reason,
                reuse_worker_id,
            )

        @_orca.bot_tool(
            name="orca_recover_launch",
            takes_context=True,
            description=(
                "Recover a stalled Orca AgentLaunch in this chat by its exact launch_key, "
                "preserving the original verified task, spec, worktree and Run without creating "
                "duplicate tasks. Optionally switches to an existing working subscription provider "
                "(no paid/metered path) with an explicit journaled reason."
            ),
            parameters={
                "launch_key": {
                    "type": "string",
                    "description": "Exact launch_key of the stalled AgentLaunch in this chat",
                },
                "agent": {
                    "type": "string",
                    "description": "Optional subscription fallback agent: codex, claude, omp or antigravity",
                },
                "model": {
                    "type": "string",
                    "description": "Optional subscription fallback model id or provider/model selector",
                },
                "effort": {
                    "type": "string",
                    "description": "Optional reasoning effort for fallback model",
                },
                "tier": {
                    "type": "string",
                    "description": "Optional subscription agents tier (replaces agent/model/effort)",
                },
                "reason": {
                    "type": "string",
                    "description": "Required when changing provider/model/tier: why the authorized subscription fallback is used",
                },
            },
            required=["launch_key"],
            requires_approval=self.approve_changes,
        )
        def recover_launch(  # noqa: PLR0913
            ctx: _orca.ToolContext,
            launch_key: str,
            agent: str = "",
            model: str = "",
            effort: str = "",
            tier: str = "",
            reason: str = "",
        ) -> dict:
            return plugin.recover_launch(
                ctx,
                launch_key,
                agent=agent,
                model=model,
                effort=effort,
                tier=tier,
                reason=reason,
            )

        return [
            read.__bot_tool__,
            run.__bot_tool__,
            attach.__bot_tool__,
            upload.__bot_tool__,
            screenshot.__bot_tool__,
            start_worker.__bot_tool__,
            recover_launch.__bot_tool__,
            *_orca.instruction_protocol.tools(self),
        ]
