# ruff: noqa: SLF001  # Private facade helpers are shared within this package.
"""Scoped agent launches, workspace ownership and check-in hooks."""

from __future__ import annotations

import django_ergo.plugins.orca as _orca


class OrcaBindings:
    def start_agent(self, ctx: _orca.ToolContext, spec: _orca.AgentSpec) -> dict:
        from django_ergo.bots.agent_launches import require_admitted_route

        # Size the complete authority context before creating even a worktree.
        # Every check up to require_admitted_route is free of side effects.
        brief, _, _ = self.launch_context(ctx, spec)
        if (
            len(
                (
                    brief + "\n\n" + _orca.instruction_protocol.CHECKPOINT_GUIDANCE
                ).encode("utf-8")
            )
            > 64 * 1024
        ):
            msg = "Orca task spec exceeds the 65536-byte launch limit"
            raise ValueError(msg)
        if not spec.tier:
            from django_ergo.bots.routing import coding_login_error
            from django_ergo.bots.routing import coding_login_store

            provider = spec.model.partition("/")[0] if spec.agent == "omp" else ""
            store = coding_login_store(spec.agent, provider)
            if error := coding_login_error(store):
                msg = f"{store}: {error}"
                raise ValueError(msg)
        if self.scoped_repositories is not None:
            self.manager.routing_providers(ctx, spec)
            if spec.agent not in self.manager.agents or not spec.model:
                msg = "Scoped launch requires an allowed agent and admitted subscription model"
                raise ValueError(msg)
            require_admitted_route(spec)
            if spec.agent in {"claude", "codex"}:
                spec.model = spec.model.partition("/")[2] or spec.model
            from django_ergo.bots.agent_launches import sync_selected_state

            sync_selected_state(spec.agent, spec.model, spec.effort)
            import uuid

            from django_ergo.bots.agent_launches import checkpoint

            worktree_name = f"ergo-{uuid.uuid4().hex}"
            checkpoint(
                "worktree_create",
                worktree_name=worktree_name,
                repo=self.scoped_repositories[spec.workspace],
            )
            created = self.cli_json(
                [
                    "worktree",
                    "create",
                    "--repo",
                    self.scoped_repositories[spec.workspace],
                    "--name",
                    worktree_name,
                    "--base-branch",
                    "origin/main",
                    "--setup",
                    "skip",
                    "--no-parent",
                ]
            )
            path = _orca._first_path(created)
            worktree_id = _orca._first_key(created, ("worktreeId", "id"))
            if not path or not worktree_id:
                msg = "Scoped worktree creation returned no stable identity/path; no agent launched"
                raise ValueError(msg)
            selector = f"id:{worktree_id}"
            checkpoint("worktree_created", handle={"worktree": selector, "path": path})
            try:
                checked = self.scope_metadata(path)
                if not checked.get("clean") or checked.get("head") != checked.get(
                    "base"
                ):
                    msg = "Created worktree is not clean at origin/main"
                    raise ValueError(msg)  # noqa: TRY301 — attach retained checkout on any launch failure
                # Recursive call is deliberately avoided: arbitrary workspace selectors
                # never pass scoped admission, even through generic ergo_agent_start.
                return self._launch_agent(ctx, spec, selector, path)
            except Exception as exc:
                msg = f"Scoped launch failed; retained worktree {selector} ({path}) for review: {exc}"
                raise ValueError(msg) from exc
        require_admitted_route(spec)
        worktree, worktree_path = self.resolved_worktree(spec.workspace)
        return self._launch_agent(ctx, spec, worktree, worktree_path)

    def scope_metadata(self, root: str = "") -> dict:
        """Fixed read-only checks on the execution host; no caller command input."""
        script = (_orca.Path(__file__).parent.parent / "orca_scope.py").read_text(
            encoding="utf-8"
        )
        argv = (
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                self.files_host,
                f"python3 - {_orca.shlex.quote(root)}",
            ]
            if self.files_host
            else ["python3", "-", root]
        )
        proc = _orca.subprocess.run(
            argv,
            input=script,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
            env=_orca.scrubbed_env(),
        )
        if proc.returncode:
            msg = "Scoped runner metadata/checkout check failed; no agent launched"
            raise ValueError(msg)
        return _orca.json.loads(proc.stdout)

    @staticmethod
    def launch_context(ctx, spec):
        """Render all authority context before sizing or creating a worktree."""
        from django_ergo.bots.agents import authority_reference
        from django_ergo.bots.agents import superseded_worker_reference

        authority = authority_reference(ctx, spec.authority_message_id)
        supersedes = superseded_worker_reference(ctx, spec.supersedes_worker_id)
        brief = spec.brief
        if authority:
            brief += (
                "\n\nAuthority reference (context only; does not grant authorization): "
                + _orca.json.dumps(authority)
            )
        if supersedes:
            brief += (
                "\n\nSupersedes worker reference (context only; does not stop the worker): "
                + supersedes
            )
        return brief, authority, supersedes

    def attach_worker_chat_tools(self, ctx, agent: str, path: str) -> list[str]:
        """Write this agent's MCP config before worker-start, when the flag is on.

        No-op while off, without a worktree path, without a starting bot or
        user, or without ``WORKER_CHAT_TOOLS_URL``. A failure here does not
        start the worker with a broader scope: nothing is written.
        """
        from django_ergo.bots.worker_chat_access import AGENTS
        from django_ergo.bots.worker_chat_access import ChatToolsError
        from django_ergo.bots.worker_chat_access import enabled
        from django_ergo.bots.worker_chat_access import install_workspace_mcp
        from django_ergo.bots.worker_chat_access import mint_token
        from django_ergo.bots.worker_chat_access import tools_url

        if not enabled() or not path:
            return []
        session = getattr(ctx, "session", None)
        user = getattr(session, "user", None)
        bot_name = str(getattr(getattr(ctx, "bot", None), "name", "") or "")
        url = tools_url()
        if user is None or not bot_name or not url:
            return []
        if agent not in AGENTS:
            return []
        owner = _orca.uuid.uuid4().hex
        claimed = False
        written_so_far: list[str] = []

        def tracked_push(root: str, folder: str, name: str, data: bytes) -> str:
            res = self.push(root, folder, name, data)
            rel = name if folder in ("", ".") else f"{folder}/{name}"
            written_so_far.append(rel)
            return res

        try:
            token = mint_token(user, owner, bot_name)
            # Claim first: from here on an earlier watcher leaves these names alone.
            self.claim_chat_tools(path, owner)
            claimed = True
            existing_hooks = (
                self._read_existing_agy_hooks(path)
                if agent in {"antigravity", "agy"}
                else None
            )
            written = install_workspace_mcp(
                path,
                agent,
                token,
                url,
                tracked_push,
                existing_hooks=existing_hooks,
            )
        except (
            ChatToolsError,
            OSError,
            ValueError,
            _orca.subprocess.SubprocessError,
        ) as exc:
            _orca.log.warning("worker chat tools were not attached: %s", exc)
            if claimed:
                self.detach_worker_chat_tools(
                    {
                        "path": path,
                        "chat_tools": written_so_far,
                        "workspace_owner": owner,
                    }
                )
            return []
        return [*written, _orca.CHAT_TOOLS_OWNER_PREFIX + owner] if written else []

    @staticmethod
    def _decode_output(data: bytes | str | None) -> str:
        if isinstance(data, bytes):
            return data.decode("utf-8", errors="replace")
        return str(data or "")

    def _on_files_host(
        self, script: str, **kwargs
    ) -> _orca.subprocess.CompletedProcess:
        argv = (
            ["ssh", "-o", "BatchMode=yes", self.files_host, script]
            if self.files_host
            else ["sh", "-c", script]
        )
        return _orca.subprocess.run(
            argv,
            capture_output=True,
            timeout=self.timeout,
            check=False,
            env=_orca.scrubbed_env(),
            **kwargs,
        )

    def claim_chat_tools(self, root: str, owner: str) -> None:
        """Record which launch owns the chat-tools files under ``root``.

        Written under the same directory lock cleanup holds, so an earlier
        watcher either removes its files before this claim or sees it.
        """
        script = (
            f"set -e; r=$(realpath -e -- {_orca.shlex.quote(root)}); "
            f'f="$r"/{_orca.CHAT_TOOLS_OWNER_FILE}; test ! -L "$f"; '
            'if command -v flock >/dev/null 2>&1; then exec 9<"$r"; flock -w 30 9; fi; '
            'cat > "$f"'
        )
        proc = self._on_files_host(script, input=owner.encode())
        if proc.returncode:
            error = self._decode_output(proc.stderr).strip()[:300]
            msg = f"Couldn't claim the chat-tools files: {error}"
            raise ValueError(msg)

    @staticmethod
    def _require_dispatch_id(receipt: dict) -> str:
        dispatch_id = _orca._first_key(receipt, ("dispatchId", "dispatch_id"))
        if not dispatch_id:
            msg = f"worker-start gave no dispatch id: {_orca.json.dumps(receipt)[:400]}"
            raise ValueError(msg)
        return dispatch_id

    @staticmethod
    def _extract_owner(*groups: list[str] | None) -> str:
        for group in groups:
            for item in group or []:
                text = str(item)
                if text.startswith(_orca.CHAT_TOOLS_OWNER_PREFIX):
                    return text.removeprefix(_orca.CHAT_TOOLS_OWNER_PREFIX)
        return ""

    def _claim_workspace_owner(
        self, agent: str, path: str, *, chat_tools: list[str] | None = None
    ) -> str:
        owner = self._extract_owner(chat_tools)
        if owner:
            return owner
        if agent not in {"antigravity", "agy"} or not path:
            return ""
        owner = _orca.uuid.uuid4().hex
        try:
            self.claim_chat_tools(path, owner)
        except (OSError, ValueError, _orca.subprocess.SubprocessError) as exc:
            _orca.log.warning("worker check-in workspace claim failed: %s", exc)
            return ""
        return owner

    def _read_existing_agy_hooks(self, root: str) -> str | None:
        from django_ergo.bots.worker_chat_access import AGY_HOOKS

        script = (
            f"r=$(realpath -e -- {_orca.shlex.quote(root)}) 2>/dev/null || exit 0; "
            f'f="$r"/{_orca.shlex.quote(AGY_HOOKS)}; '
            'if [ -L "$f" ]; then echo "symlink" >&2; exit 5; fi; '
            'if [ -f "$f" ]; then cat -- "$f"; fi'
        )
        proc = self._on_files_host(script)
        if proc.returncode:
            error = self._decode_output(proc.stderr).strip()[:300]
            msg = f"Couldn't read {AGY_HOOKS}: {error}"
            raise ValueError(msg)
        text = self._decode_output(proc.stdout)
        return text or None

    def clear_worker_checkin_binding(self, root: str, *, owner: str = "") -> None:
        """Remove stale ``ergo-worker-checkin.json`` under flock if owned."""
        from django_ergo.bots.worker_chat_access import CHECKIN_CONFIG_NAME

        check = (
            f'm="$r"/{_orca.CHAT_TOOLS_OWNER_FILE}; '
            f'test ! -L "$m" && test "$(cat -- "$m" 2>/dev/null)" = {_orca.shlex.quote(owner)} || exit 0; '
            if owner
            else ""
        )
        script = (
            f"set -e; r=$(realpath -e -- {_orca.shlex.quote(root)}) 2>/dev/null || exit 0; "
            'if command -v flock >/dev/null 2>&1; then exec 9<"$r"; flock -w 30 9; fi; '
            f"{check}"
            f'f="$r"/{_orca.shlex.quote(CHECKIN_CONFIG_NAME)}; '
            'if [ -L "$f" ]; then echo "symlink" >&2; exit 5; '
            'elif [ -f "$f" ]; then rm -f -- "$f"; fi'
        )
        proc = self._on_files_host(script)
        if proc.returncode:
            error = self._decode_output(proc.stderr).strip()[:300]
            msg = f"Couldn't clear {CHECKIN_CONFIG_NAME}: {error}"
            raise ValueError(msg)

    def _cleanup_partial_checkin_files(
        self, path: str, written: list[str], owner: str, *, own_claim: bool
    ) -> None:
        if not owner:
            return
        if own_claim:
            self.detach_worker_chat_tools(
                {
                    "path": path,
                    "checkin_files": written,
                    "workspace_owner": owner,
                }
            )
            return
        if not written:
            return
        # Only remove partial check-in files; leave chat_tools & owner intact.
        from django_ergo.bots.worker_chat_access import AGY_HOOKS
        from django_ergo.bots.worker_chat_access import CHECKIN_SCRIPT_NAME
        from django_ergo.bots.worker_chat_access import WORKSPACE_FILES
        from django_ergo.bots.worker_checkin_hook import HOOK_NAME

        lock_and_check = (
            f"r=$(realpath -e -- {_orca.shlex.quote(path)}) 2>/dev/null || exit 0; "
            "command -v flock >/dev/null 2>&1 || exit 0; "
            'exec 9<"$r"; flock -w 30 9 || exit 0; '
            f'm="$r"/{_orca.CHAT_TOOLS_OWNER_FILE}; '
            f'test ! -L "$m" && test "$(cat -- "$m" 2>/dev/null)" = {_orca.shlex.quote(owner)} || exit 0; '
        )
        for rel in written:
            if rel == CHECKIN_SCRIPT_NAME and rel in WORKSPACE_FILES:
                script = (
                    lock_and_check + f'f="$r"/{_orca.shlex.quote(rel)}; '
                    'if [ ! -L "$f" ] && [ -f "$f" ]; then rm -f -- "$f"; fi'
                )
                self._on_files_host(script)
            elif rel == AGY_HOOKS:
                prune_py = (
                    "import json, sys; from pathlib import Path; "
                    "p = Path(sys.argv[1]); "
                    "data = json.loads(p.read_text(encoding='utf-8')); "
                    "assert isinstance(data, dict); "
                    f"data.pop({HOOK_NAME!r}, None); "
                    "p.unlink() if not data else p.write_text(json.dumps(data, indent=2) + '\\n', encoding='utf-8')"
                )
                script = (
                    lock_and_check + f'f="$r"/{_orca.shlex.quote(AGY_HOOKS)}; '
                    f'if [ ! -L "$f" ] && [ -f "$f" ]; then python3 -c {_orca.shlex.quote(prune_py)} "$f" 2>/dev/null || true; fi'
                )
                self._on_files_host(script)

    def attach_worker_checkin_hook(
        self,
        agent: str,
        path: str,
        *,
        chat_tools: list[str] | None = None,
        owner: str | None = None,
    ) -> list[str]:
        """Write agy's self-check-in PreToolUse hook before agy starts."""
        from django_ergo.bots.worker_chat_access import AGY_HOOKS
        from django_ergo.bots.worker_chat_access import install_worker_checkin_hook

        if agent not in {"antigravity", "agy"} or not path or owner == "":
            return []
        own_claim = False
        effective_owner = owner or self._extract_owner(chat_tools)
        written_so_far: list[str] = []

        def tracked_push(root: str, folder: str, name: str, data: bytes) -> str:
            res = self.push(root, folder, name, data)
            rel = name if folder in ("", ".") else f"{folder}/{name}"
            written_so_far.append(rel)
            return res

        try:
            if not effective_owner:
                effective_owner = _orca.uuid.uuid4().hex
                self.claim_chat_tools(path, effective_owner)
                own_claim = True
            self.clear_worker_checkin_binding(path, owner=effective_owner)
            existing_hooks = self._read_existing_agy_hooks(path)
            return install_worker_checkin_hook(
                path,
                agent,
                tracked_push,
                include_chat_tools=AGY_HOOKS in (chat_tools or []),
                existing_hooks=existing_hooks,
            )
        except (OSError, ValueError, _orca.subprocess.SubprocessError) as exc:
            _orca.log.warning("worker check-in hook was not attached: %s", exc)
            self._cleanup_partial_checkin_files(
                path, written_so_far, effective_owner, own_claim=own_claim
            )
            return []

    def bind_worker_checkin_hook(  # noqa: PLR0913
        self,
        agent: str,
        path: str,
        *,
        receipt: dict,
        mailbox: str,
        task_id: str,
        dispatch_id: str,
        run_id: str,
        checkin_files: list[str],
        owner: str = "",
    ) -> list[str]:
        """Write the launch-bound identities into ``ergo-worker-checkin.json``."""
        from django_ergo.bots.worker_chat_access import write_worker_checkin_binding
        from django_ergo.bots.worker_checkin_hook import binding_from_mapping

        if agent not in {"antigravity", "agy"} or not path or not checkin_files:
            return checkin_files
        worker_terminal = str(
            receipt.get("ergoAgyTerminal")
            or _orca._first_key(receipt, ("terminalHandle", "assigneeHandle"))
            or ""
        )
        binding = {
            "worker_terminal": worker_terminal,
            "coordinator_terminal": str(mailbox or ""),
            "task_id": str(task_id or ""),
            "dispatch_id": str(dispatch_id or ""),
            "run_id": str(run_id or ""),
        }
        if binding_from_mapping(binding) is None:
            _orca.log.warning(
                "worker check-in binding was not written: incomplete or invalid binding"
            )
            with _orca.suppress(OSError, ValueError, _orca.subprocess.SubprocessError):
                self.clear_worker_checkin_binding(path, owner=owner)
            return checkin_files
        try:
            rel = write_worker_checkin_binding(path, binding, self.push)
        except (OSError, ValueError, _orca.subprocess.SubprocessError) as exc:
            _orca.log.warning("worker check-in binding was not written: %s", exc)
            with _orca.suppress(OSError, ValueError, _orca.subprocess.SubprocessError):
                self.clear_worker_checkin_binding(path, owner=owner)
            return checkin_files
        updated = list(checkin_files)
        if rel not in updated:
            updated.append(rel)
        return updated

    def detach_worker_chat_tools(self, handle: dict | None) -> None:
        """Remove the per-worker MCP/hook files attached for this worker.

        Only the known file names (``WORKSPACE_FILES``) under the handle's own
        worktree, never through a symlink; an emptied ``.codex``/``.agents``
        folder goes too. Best effort: the token also expires on its own.

        A later worker in the same worktree writes these same names (its fence
        can be released before this watcher ends), so they are removed only
        while the worktree's owner marker still names this launch. A handle
        from before the marker removes them only from an unclaimed worktree.
        Anything else, including no ``flock``, leaves them in place.
        """
        import posixpath

        from django_ergo.bots.worker_chat_access import AGY_HOOKS
        from django_ergo.bots.worker_chat_access import ERGO_AGY_HOOK_NAMES
        from django_ergo.bots.worker_chat_access import WORKSPACE_FILES

        handle = handle or {}
        root = str(handle.get("path") or "")
        raw_files = [
            *(handle.get("chat_tools") or []),
            *(handle.get("checkin_files") or []),
        ]
        tools = [str(f) for f in dict.fromkeys(raw_files)]
        files = [f for f in tools if f in WORKSPACE_FILES]
        owner = str(handle.get("workspace_owner") or "") or self._extract_owner(tools)
        if not root or (not files and not owner):
            return
        check = (
            f'test ! -L "$m" && test "$(cat -- "$m" 2>/dev/null)" = {_orca.shlex.quote(owner)}'
            if owner
            else 'test ! -e "$m" && test ! -L "$m"'
        )
        prune_py = (
            "import json, sys; from pathlib import Path; "
            "p = Path(sys.argv[1]); names = set(sys.argv[2:]); "
            "data = json.loads(p.read_text(encoding='utf-8')); "
            "assert isinstance(data, dict); "
            "[data.pop(k, None) for k in names]; "
            "p.unlink() if not data else p.write_text(json.dumps(data, indent=2) + '\\n', encoding='utf-8')"
        )
        hook_args = " ".join(_orca.shlex.quote(n) for n in sorted(ERGO_AGY_HOOK_NAMES))
        steps = []
        for rel in files:
            folder = posixpath.dirname(rel)
            if rel == AGY_HOOKS:
                steps.append(
                    f'f="$r"/{_orca.shlex.quote(rel)}; '
                    'if [ -L "$f" ]; then :; elif [ -f "$f" ]; then '
                    f'python3 -c {_orca.shlex.quote(prune_py)} "$f" {hook_args} 2>/dev/null || true; fi'
                )
            else:
                steps.append(
                    f'f="$r"/{_orca.shlex.quote(rel)}; '
                    'if [ -L "$f" ]; then :; elif [ -f "$f" ]; then rm -f -- "$f"; fi'
                )
            if folder:
                steps.append(
                    f'rmdir -- "$r"/{_orca.shlex.quote(folder)} 2>/dev/null || true'
                )
        if owner:
            steps.append('rm -f -- "$m"')
        script = (
            f"r=$(realpath -e -- {_orca.shlex.quote(root)}) || exit 0; "
            "command -v flock >/dev/null 2>&1 || exit 0; "
            'exec 9<"$r"; flock -w 30 9 || exit 0; '
            f'm="$r"/{_orca.CHAT_TOOLS_OWNER_FILE}; {check} || exit 0; '
            + "; ".join(steps)
        )
        try:
            self._on_files_host(script)
        except Exception as exc:  # noqa: BLE001 — the worker is finished either way
            _orca.log.warning("worker chat tools were not removed: %s", exc)

    def _launch_agent(self, ctx, spec, worktree, worktree_path) -> dict:
        """Create the Orca task and worker for ``spec``; the manager's handle."""
        # Only the scoped admission path or the stock selector resolver calls this.
        brief, authority, supersedes = self.launch_context(ctx, spec)
        from django_ergo.bots.agent_launches import checkpoint

        checkpoint(
            "launch_prepared",
            handle={
                "worktree": worktree,
                "path": worktree_path or "",
                "selected_model": spec.model if spec.agent == "omp" else "",
                "agent": spec.agent,
                "launched_at": _orca.time.time(),
                **({"authority": authority} if authority else {}),
                **({"supersedes_worker_id": supersedes} if supersedes else {}),
            },
        )
        if spec.agent in {"claude", "antigravity"}:
            if not worktree_path:
                msg = f"{spec.agent} folder trust requires a resolved worktree path"
                raise ValueError(msg)
            if spec.agent == "claude":
                self.seed_claude_trust(worktree, worktree_path)
            else:
                self.seed_agy_trust(worktree, worktree_path)
        # The MCP and check-in hook files are in the worktree before agy starts.
        chat_tools = self.attach_worker_chat_tools(ctx, spec.agent, worktree_path or "")
        owner = self._claim_workspace_owner(
            spec.agent, worktree_path or "", chat_tools=chat_tools
        )
        if chat_tools:
            checkpoint(
                "launch_prepared",
                handle={
                    "chat_tools": list(chat_tools),
                    **({"workspace_owner": owner} if owner else {}),
                },
            )
            from django_ergo.bots.worker_chat_access import brief_note

            if note := brief_note(spec.agent):
                brief += "\n\n" + note
        checkin_files = self.attach_worker_checkin_hook(
            spec.agent, worktree_path or "", chat_tools=chat_tools, owner=owner
        )
        if checkin_files:
            checkpoint(
                "launch_prepared",
                handle={
                    "checkin_files": list(checkin_files),
                    **({"workspace_owner": owner} if owner else {}),
                },
            )
        try:
            args = (brief, worktree, spec.agent, spec.title, spec.model, spec.effort)
            task_id, run_id, mailbox, receipt = self.dispatch(ctx, *args)
            dispatch_id = self._require_dispatch_id(receipt)
            checkin_files = self.bind_worker_checkin_hook(
                spec.agent,
                worktree_path or "",
                receipt=receipt,
                mailbox=mailbox,
                task_id=task_id,
                dispatch_id=dispatch_id,
                run_id=run_id,
                checkin_files=checkin_files,
                owner=owner,
            )
        except Exception:
            self.detach_worker_chat_tools(
                {
                    "path": worktree_path or "",
                    "chat_tools": chat_tools,
                    "checkin_files": checkin_files,
                    **({"workspace_owner": owner} if owner else {}),
                }
            )
            raise
        return {
            "dispatch": dispatch_id,
            "run": run_id,
            "mailbox": mailbox,
            "task": task_id,
            "worktree": worktree,
            "path": worktree_path or "",
            "selected_model": spec.model if spec.agent == "omp" else "",
            "agent": spec.agent,
            "launched_at": _orca.time.time(),
            **({"chat_tools": chat_tools} if chat_tools else {}),
            **({"checkin_files": checkin_files} if checkin_files else {}),
            **({"workspace_owner": owner} if owner else {}),
            **(
                {"agy_terminal": receipt["ergoAgyTerminal"]}
                if receipt.get("ergoAgyTerminal")
                else {}
            ),
            **(
                {"launch_receipt": _orca.agy_launch_receipt(spec.model, spec.effort)}
                if spec.agent == "antigravity"
                else {}
            ),
        }
