# ruff: noqa: SLF001  # Private facade helpers are shared within this package.
"""Mailbox ownership, task creation and worker dispatch."""

from __future__ import annotations

import django_ergo.plugins.orca as _orca


class OrcaDispatch:
    def cli_json(self, args: list[str], *, timeout: float | None = None) -> dict:
        """Run a CLI command and return its JSON result; raise with Orca's error."""
        proc = _orca.subprocess.run(
            self.argv(args),
            capture_output=True,
            text=True,
            timeout=self.timeout if timeout is None else timeout,
            check=False,
            env=_orca.scrubbed_env(),
        )
        try:
            payload = _orca.json.loads(proc.stdout)
        except ValueError:
            payload = {}
        if proc.returncode or payload.get("ok") is False:
            details = payload.get("error") or {}
            recorded_dispatch = ""
            if args[:2] == ["orchestration", "worker-start"]:
                from django_ergo.bots.agent_launches import checkpoint

                result = payload.get("result") or {}
                dispatch_id = _orca._first_key(result, ("dispatchId", "dispatch_id"))
                known = {"dispatch": dispatch_id} if dispatch_id else {}
                if "nativeUsageIdentity" in result:
                    known["nativeUsageIdentity"] = result["nativeUsageIdentity"]
                err_extra = {}
                if details.get("code"):
                    err_extra["worker_error_code"] = str(details["code"])
                err_data = details.get("data") or {}
                unknown_dispatch = (
                    _orca._first_key(err_data, ("dispatchId", "dispatch_id"))
                    if isinstance(err_data, dict)
                    else ""
                )
                if unknown_dispatch:
                    err_extra["operation_unknown_dispatch"] = unknown_dispatch
                recorded_dispatch = dispatch_id or unknown_dispatch or ""
                checkpoint("worker_error", handle=known, **err_extra)
            elif args[:2] == ["orchestration", "task-create"] and details.get("code"):
                from django_ergo.bots.agent_launches import checkpoint

                checkpoint("task_create", pre_task_error_code=str(details["code"]))
            error = details.get("message") or (proc.stderr or proc.stdout).strip()[:600]
            msg = f"orca {' '.join(_orca.command_of(args))} failed: {error}"
            raise _orca.OrcaError(
                msg,
                str(details.get("code") or ""),
                dispatch_id=recorded_dispatch,
            )
        return payload.get("result", payload)

    def _mailbox_terminal_state(self, handle: str) -> str:
        """Probe a saved coordinator mailbox terminal: 'live' | 'stale' | 'unknown'."""
        try:
            terminal = self.cli_json(["terminal", "show", "--terminal", handle])
        except _orca.OrcaError as exc:
            is_stale = (
                _orca._is_stale_mailbox_error(exc) or "not_found" in str(exc).lower()
            )
            return "stale" if is_stale else "unknown"
        except (OSError, _orca.subprocess.SubprocessError):
            return "unknown"
        info = terminal.get("terminal", terminal) if isinstance(terminal, dict) else {}
        if not isinstance(info, dict):
            return "unknown"
        exited = (
            (info.get("connected") is False and info.get("paneRuntimeId") == -1)
            or info.get("closed") is True
            or str(info.get("status") or "").lower() in {"exited", "closed", "gone"}
        )
        return "stale" if exited else "live"

    def _create_mailbox(self, ctx: _orca.ToolContext, worktree: str) -> tuple[str, str]:
        """Create a fresh coordinator mailbox terminal and Orca Run for this chat."""

        session = ctx.session
        meta = dict(session.metadata or {})
        place = self.environment or "local"
        title = (session.user_title or meta.get("title") or f"{ctx.bot.name} chat")[:60]
        terminal = self.cli_json(
            [
                "terminal",
                "create",
                "--worktree",
                worktree,
                "--title",
                f"Ergo {ctx.bot.name} mailbox: {title}",
            ]
        )
        handle = _orca._first_key(terminal, ("handle", "terminalHandle"))
        if not handle:
            msg = f"Orca made no mailbox terminal: {_orca.json.dumps(terminal)[:300]}"
            raise ValueError(msg)
        run = self.cli_json(
            [
                "orchestration",
                "run-create",
                "--objective",
                f"{ctx.bot.name}: {title}",
                "--from",
                handle,
            ]
        )
        run_id = _orca._first_key(run, ("runId", "run_id", "id"))
        from django_ergo.conversation.metadata import update_metadata

        def _set_mailbox(meta: dict) -> None:
            orca_meta = dict(meta.get("orca") or {})
            orca_meta[place] = {"mailbox": handle, "run": run_id}
            meta["orca"] = orca_meta

        if not update_metadata(session, mutate=_set_mailbox):
            orca = dict(meta.get("orca") or {})
            orca[place] = {"mailbox": handle, "run": run_id}
            meta["orca"] = orca
            session.metadata = meta
        return handle, run_id

    def _forget_matching_mailbox(
        self, ctx: _orca.ToolContext | None, mailbox: str, run_id: str
    ) -> bool:
        """Drop the chat's saved mailbox only if it still matches the stale pair."""
        from django_ergo.conversation.metadata import update_metadata

        session = getattr(ctx, "session", None)
        if session is None:
            return False
        place = self.environment or "local"

        def _drop_if_matching(meta: dict) -> bool:
            orca_meta = dict(meta.get("orca") or {})
            saved = orca_meta.get(place)
            if not isinstance(saved, dict) or (
                saved.get("mailbox") != mailbox or saved.get("run") != run_id
            ):
                return False
            orca_meta.pop(place, None)
            meta["orca"] = orca_meta
            return True

        return update_metadata(session, mutate=_drop_if_matching)

    def mailbox(
        self, ctx: _orca.ToolContext, worktree: str, *, force_new: bool = False
    ) -> tuple[str, str]:
        """This chat's Orca mailbox terminal and Run, created on first use and kept in
        the session's metadata. Workers report to the Run; Orca needs a terminal to
        bind the Run to (a remote run-create otherwise binds whatever is active).
        If the saved mailbox terminal has exited or vanished, creates a fresh
        mailbox terminal and Run (existing workers keep their own Run/mailbox handles)."""
        session = ctx.session
        meta = dict(session.metadata or {})
        place = self.environment or "local"
        saved = (meta.get("orca") or {}).get(place) or {}
        if not force_new and saved.get("mailbox") and saved.get("run"):
            state = self._mailbox_terminal_state(saved["mailbox"])
            if state != "stale":
                return saved["mailbox"], saved["run"]
            _orca.log.warning(
                "Saved Orca mailbox %s for run %s is exited/missing; "
                "creating a fresh mailbox terminal and Run",
                saved["mailbox"],
                saved["run"],
            )
        return self._create_mailbox(ctx, worktree)

    epoch = staticmethod(_orca._epoch)

    def worker_show_full(self, dispatch: str, *, timeout: float | None = None) -> dict:
        """``worker-show`` with the full projection; older Orca prints it by
        default and doesn't know ``--full``."""
        args = ["orchestration", "worker-show", "--dispatch", dispatch]
        started = _orca.time.monotonic() if timeout is not None else None
        try:
            return self.cli_json(
                [*args, "--full"],
                **({"timeout": timeout} if timeout is not None else {}),
            )
        except _orca.OrcaError as exc:
            if "Unknown flag --full" not in str(exc):
                raise
            if timeout is not None:
                remaining = timeout - (_orca.time.monotonic() - started)
                if remaining <= 0:
                    msg = "Orca worker-show timeout exceeded"
                    raise TimeoutError(msg) from exc
                return self.cli_json(args, timeout=remaining)
            return self.cli_json(args)

    def resolved_worktree(self, selector: str) -> tuple[str, str | None]:
        """Resolve the stable Orca selector and, when encoded, its host path."""
        if selector.startswith("id:"):
            _, separator, path = selector.partition("::")
            return selector, path if separator and path.startswith("/") else None
        try:
            shown = self.cli_json(["worktree", "show", "--worktree", selector])
        except (OSError, _orca.subprocess.TimeoutExpired, ValueError):
            _orca.log.warning(
                "Couldn't resolve worktree path for usage capture", exc_info=True
            )
            return selector, None
        worktree_id = _orca._first_key(shown, ("id",))
        if not worktree_id:
            msg = f"No worktree {selector!r}"
            raise ValueError(msg)
        return f"id:{worktree_id}", _orca._first_path(shown)

    def pin_omp_model(self, worktree: str, model: str, effort: str = "") -> None:
        """Make omp in this worktree use ``model`` (at ``effort``) for every chat
        model role: a project ``.omp/config.yml`` overrides the host's roles. A
        role left out would keep the host's model (subtasks on another
        subscription than the one the router picked). The folder ignores
        itself, so the setting never shows up in git."""
        root = self.worktree_path(worktree)
        selector = f"{model}:{effort}" if effort else model
        config = (
            "retry:\n  modelFallback: false\n"
            "prewalk:\n  enabled: false\n"
            "advisor:\n  enabled: false\n"
            "modelRoles:\n"
        ) + "".join(
            f"  {role}: {_orca.json.dumps(selector if role in _orca.OMP_EFFORT_ROLES else model)}\n"
            for role in _orca.OMP_MODEL_ROLES
        )
        self.push(root, ".omp", "config.yml", config.encode())
        self.push(root, ".omp", ".gitignore", b"*\n")

    def launch_model_args(
        self, worktree: str, agent: str, model: str, effort: str
    ) -> list[str]:
        """worker-start's model flags for ``agent`` (omp's go in its worktree)."""
        from django_ergo.bots.routing import google_agent_refusal

        if refusal := google_agent_refusal(agent, model):
            raise ValueError(refusal)
        if agent == "omp" and model:
            # Orca can't pass a model to omp at launch; omp reads it from the worktree.
            self.pin_omp_model(worktree, model, effort)
            return []
        if agent == "omp" and effort:
            msg = "omp takes effort only together with a model"
            raise ValueError(msg)
        if agent == "antigravity":
            # Ergo starts agy itself (start_agy_terminal) and hands Orca that
            # terminal; worker-start takes no --model/--effort with --terminal,
            # so agy's own flags go on agy's launch command instead.
            _orca.agy_launch_flags(model, effort)
            return []
        return [
            *(["--model", model] if model else []),
            *(["--effort", effort] if effort else []),
        ]

    def _create_task_with_mailbox_heal(
        self, ctx: _orca.ToolContext, worktree: str, full_spec: str, title: str
    ) -> tuple[str, str, str]:
        """Resolve mailbox/Run and create the Orca task, recreating a stale mailbox once."""
        from django_ergo.bots.agent_launches import checkpoint

        place = self.environment or "local"
        session = getattr(ctx, "session", None)
        prior_saved = (
            ((session.metadata or {}).get("orca") or {}).get(place) or {}
            if session is not None
            else {}
        )
        mailbox, run_id = self.mailbox(ctx, worktree)
        reused_saved = (
            session is not None
            and bool(prior_saved.get("mailbox"))
            and mailbox == prior_saved.get("mailbox")
            and run_id == prior_saved.get("run")
        )
        checkpoint(
            "task_create",
            handle={"mailbox": mailbox, "run": run_id},
            pre_task_error_code="",
        )
        try:
            task = self.cli_json(
                [
                    "orchestration",
                    "task-create",
                    "--spec",
                    full_spec,
                    "--task-title",
                    title,
                    "--run",
                    run_id,
                    "--from",
                    mailbox,
                ]
            )
        except _orca.OrcaError as exc:
            if not (reused_saved and _orca._is_stale_mailbox_error(exc)):
                raise
            _orca.log.warning(
                "Orca task-create rejected stale mailbox %s (run %s): %s; "
                "recreating mailbox terminal and Run once",
                mailbox,
                run_id,
                exc,
            )
            mailbox, run_id = self._create_mailbox(ctx, worktree)
            checkpoint(
                "task_create",
                handle={"mailbox": mailbox, "run": run_id},
                pre_task_error_code="",
            )
            task = self.cli_json(
                [
                    "orchestration",
                    "task-create",
                    "--spec",
                    full_spec,
                    "--task-title",
                    title,
                    "--run",
                    run_id,
                    "--from",
                    mailbox,
                ]
            )
        task_id = _orca._first_key(task, ("taskId", "task_id", "id"))
        return task_id, run_id, mailbox

    def dispatch(  # noqa: PLR0913
        self,
        ctx: _orca.ToolContext,
        spec: str,
        worktree: str,
        agent: str,
        title: str,
        model: str = "",
        effort: str = "",
    ) -> tuple[str, str, str, dict]:
        """Create the task and worker: task id, run id, owning mailbox, receipt."""
        from django_ergo.bots.agent_launches import checkpoint
        from django_ergo.bots.agent_launches import require_admitted_selection

        if agent == "antigravity":
            # An unknown agy model or effort fails before any Orca task exists.
            _orca.agy_launch_flags(model, effort)
        require_admitted_selection(agent, model, effort)

        full_spec = spec + "\n\n" + _orca.instruction_protocol.CHECKPOINT_GUIDANCE
        # Bound the argv below the per-argument limit on Linux as well as Orca's
        # prompt budget. Count UTF-8 bytes, including our checkpoint guidance.
        if len(full_spec.encode("utf-8")) > 64 * 1024:
            msg = "Orca task spec exceeds the 65536-byte launch limit"
            raise ValueError(msg)
        checkpoint(
            "mailbox",
            worktree=worktree,
            external_spec_hash=_orca.hashlib.sha256(
                full_spec.encode("utf-8")
            ).hexdigest(),
        )
        task_id, run_id, mailbox = self._create_task_with_mailbox_heal(
            ctx, worktree, full_spec, title
        )
        checkpoint("task_verification", handle={"task": task_id})
        listing = ["orchestration", "task-list", "--run", run_id, "--from", mailbox]
        try:
            tasks = self.cli_json([*listing, "--full"])
        except _orca.OrcaError as exc:
            # Older Orca returns full rows by default and does not know --full.
            if "Unknown flag --full" not in str(exc):
                raise
            tasks = self.cli_json(listing)
        stored = next(
            (row for row in tasks.get("tasks", []) if row.get("id") == task_id), None
        )
        if not task_id or not stored or stored.get("spec") != full_spec:
            msg = "Orca task spec could not be verified in full; no worker launched"
            raise ValueError(msg)
        launch = self.launch_model_args(worktree, agent, model, effort)
        agy_terminal = ""
        if agent == "antigravity":
            # Orca would paste the preamble as soon as its tui-idle check passes,
            # which agy's transient sign-in screen satisfies. Start agy here, wait
            # for its ready input box, then hand Orca that terminal.
            checkpoint("agy_starting")
            agy_terminal = self.start_agy_terminal(worktree, title, model, effort)
        from django_ergo.bots.agent_launches import current_worker_start_request_id

        request_id = current_worker_start_request_id()
        args = [
            "orchestration",
            "worker-start",
            "--task",
            task_id,
            "--worktree",
            worktree,
            *(["--terminal", agy_terminal] if agy_terminal else ["--agent", agent]),
            "--run",
            run_id,
            "--from",
            mailbox,
            *(["--retry-request", request_id] if request_id else []),
            *launch,
        ]
        ws_handle = {"agy_terminal": agy_terminal} if agy_terminal else None
        launch_argv = None
        if agent == "antigravity":
            from django_ergo.plugins.agy_child_path import agy_child_argv

            # #475's canonical child argv is what runs agy; worker-start only
            # hands Orca the ready terminal and carries no model or effort.
            launch_argv = agy_child_argv(_orca.agy_launch_flags(model, effort))
        try:
            receipt = self._invoke_worker_start(
                args,
                agy_terminal=agy_terminal,
                ws_handle=ws_handle,
                request_id=request_id,
                launch_argv=launch_argv,
            )
        except _orca.OrcaError as exc:
            if exc.code in _orca._STALE_MAILBOX_ERRORS and not exc.dispatch_id:
                self._forget_matching_mailbox(ctx, mailbox, run_id)
            raise
        return task_id, run_id, mailbox, receipt

    def _invoke_worker_start(
        self,
        args: list[str],
        *,
        agy_terminal: str,
        ws_handle: dict | None,
        request_id: str,
        launch_argv: list[str] | None = None,
    ) -> dict:
        """``launch_argv``: the agent's own command when worker-start doesn't
        carry it (agy's canonical child argv); else worker-start's argv is it."""
        from django_ergo.bots.agent_launches import checkpoint

        requested = launch_argv if launch_argv is not None else args
        try:
            checkpoint(
                "worker_start",
                handle=ws_handle or None,
                requested_argv=requested,
                orca_worker_start_argv=args,
                **({"worker_start_request_id": request_id} if request_id else {}),
            )
        except Exception:
            if agy_terminal:
                self.stop_agy_terminal(agy_terminal)
            raise
        try:
            receipt = self.cli_json(args)
        except Exception as exc:
            if agy_terminal and _orca._can_safely_stop_agy(exc):
                from django_ergo.bots.agent_launches import record_agy_terminal_stopped

                self.stop_agy_terminal(agy_terminal)
                outcome = self.confirm_agy_terminal_stopped(agy_terminal)
                with _orca.suppress(Exception):
                    record_agy_terminal_stopped(agy_terminal, outcome)
            raise
        if agy_terminal:
            receipt = {**receipt, "ergoAgyTerminal": agy_terminal}
        dispatch_id = _orca._first_key(receipt, ("dispatchId", "dispatch_id"))
        known = {"dispatch": dispatch_id} if dispatch_id else {}
        if "nativeUsageIdentity" in receipt:
            known["nativeUsageIdentity"] = receipt["nativeUsageIdentity"]
        checkpoint(
            "worker_response",
            handle=known,
            accepted_argv=requested if dispatch_id else None,
            argv_provenance=(
                "agy canonical child argv (agy_child_argv); worker-start returned "
                "dispatch identity; model acceptance unverified"
                if launch_argv is not None
                else "worker-start returned dispatch identity; model acceptance unverified"
            ),
        )
        return receipt
