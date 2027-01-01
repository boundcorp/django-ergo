# ruff: noqa: SLF001  # Private facade helpers are shared within this package.
"""Agent trust, terminal startup and launch recovery entry points."""

from __future__ import annotations

import django_ergo.plugins.orca as _orca


class OrcaLaunch:
    def seed_claude_trust(self, worktree: str, path: str) -> None:
        """Trust only a registered Orca repo's worktree, before interactive Claude starts."""
        self.seed_folder_trust(worktree, path, "Claude")

    def seed_agy_trust(self, worktree: str, path: str) -> None:
        """Add a registered Orca repo's worktree to agy's ``trustedWorkspaces``.

        Without it agy opens at "Do you trust this folder?", Orca's ready check
        still passes, and the task paste goes to that dialog: agy kept only the
        tail of the preamble (no dispatch capability) and the paste's Enter
        answered the dialog. agy itself writes this list when trust is accepted."""
        self.seed_folder_trust(worktree, path, "agy")

    def _start_agy_terminal_once(
        self, worktree: str, title: str, model: str, effort: str, flags: list[str]
    ) -> tuple[str | None, dict]:
        """Run one agy PTY cold-start attempt; returns (handle, {}) on ready or
        (None, failure_info) after stopping and checking the dead terminal."""
        from django_ergo.bots.agent_launches import record_agy_terminal
        from django_ergo.plugins.agy_child_path import agy_child_command

        created = self.cli_json(
            [
                "terminal",
                "create",
                "--worktree",
                worktree,
                "--title",
                f"agy: {title}"[:80],
                "--command",
                agy_child_command(flags),
            ]
        )
        handle = _orca._first_key(
            created, ("handle", "terminalHandle")
        ) or _orca._first_key(
            created.get("terminal") or {}, ("handle", "terminalHandle")
        )
        if not handle:
            msg = f"Orca made no agy terminal: {_orca.json.dumps(created)[:300]}"
            raise ValueError(msg)
        try:
            record_agy_terminal(handle, model, effort)
        except Exception:
            self.stop_agy_terminal(handle)
            raise
        deadline = _orca.time.monotonic() + _orca.AGY_READY_TIMEOUT_SECONDS
        ready, last, seen = 0, [], False
        while True:
            try:
                read = self.cli_json(
                    ["terminal", "read", "--terminal", handle, "--limit", "40"]
                )
                last = _orca.agy_screen((read.get("terminal") or {}).get("tail") or [])
                seen = True
            except Exception as exc:  # noqa: BLE001 — retried until the deadline
                _orca.log.info("agy terminal %s not readable yet: %s", handle, exc)
                last = []
            ready = ready + 1 if _orca.agy_ready(last) else 0
            if ready >= _orca.AGY_READY_READS:
                return handle, {}
            if _orca.time.monotonic() >= deadline:
                break
            _orca.time.sleep(_orca.AGY_READY_POLL_SECONDS)
        self.stop_agy_terminal(handle)
        shown = " / ".join(line.strip() for line in last[-3:])[:200]
        signed_out = bool(_orca.AGY_NOT_READY.search("\n".join(last[-6:])))
        reason = (
            "agy isn't signed in or is at a dialog"
            if signed_out
            else "agy never showed its input box"
        )
        msg = f"{reason} after {_orca.AGY_READY_TIMEOUT_SECONDS}s; no task was sent (screen: {shown})"
        outcome = self.confirm_agy_terminal_stopped(handle)
        if outcome not in {"exited", "gone"}:
            msg += f"; its terminal {handle} is not confirmed stopped ({outcome})"
        return None, {
            "handle": handle,
            "msg": msg,
            "outcome": outcome,
            "seen": seen,
            "signed_out": signed_out,
        }

    def start_agy_terminal(
        self, worktree: str, title: str, model: str = "", effort: str = ""
    ) -> str:
        """Start agy in a new terminal of ``worktree``; its handle once agy is ready.

        ``model`` and ``effort`` become agy's own ``--model``/``--effort`` flags
        (checked against ``bots.routing.AGY_WORKER_MODELS``/``AGY_EFFORTS`` first,
        so an unknown id fails here, before agy runs); without them agy runs its
        own default.

        Ready means agy's signed-in input box ("> Auto mode: ... (shift+tab to
        cycle)") is the bottom of the screen on ``AGY_READY_READS`` reads in a
        row, with no sign-in or trust screen under it. On 2026-12-06 Orca's own
        ``--agent antigravity`` start pasted the preamble while agy still showed
        "You are currently not signed in. Select login method: > 1. Google
        OAuth"; the paste's Enter hit that menu and the task never arrived.
        On a transient cold-start timeout where agy never showed its input box,
        no task was sent, and the dead PTY is confirmed stopped, retries once
        cleanly before raising."""
        from django_ergo.bots.agent_launches import AgyStartError
        from django_ergo.bots.agent_launches import record_agy_terminal_stopped

        flags = _orca.agy_launch_flags(model, effort)
        failure: dict = {}
        for attempt in range(_orca.AGY_COLD_START_MAX_ATTEMPTS):
            handle, failure = self._start_agy_terminal_once(
                worktree, title, model, effort, flags
            )
            if handle is not None:
                return handle
            can_retry = (
                attempt + 1 < _orca.AGY_COLD_START_MAX_ATTEMPTS
                and failure["seen"]
                and not failure["signed_out"]
                and failure["outcome"] in {"exited", "gone"}
            )
            if not can_retry:
                break
            record_agy_terminal_stopped(failure["handle"], failure["outcome"])
            _orca.log.warning(
                "agy cold-start timed out on %s (confirmed %s, no task sent); "
                "retrying once with a fresh PTY",
                failure["handle"],
                failure["outcome"],
            )
        if not failure["seen"]:
            # Orca never showed the screen: not evidence about agy's readiness.
            raise ValueError(failure["msg"])
        raise AgyStartError(
            failure["msg"], terminal=failure["handle"], outcome=failure["outcome"]
        )

    def confirm_agy_terminal_stopped(self, handle: str) -> str:
        """What Orca shows of an agy terminal after ``stop_agy_terminal``:
        "exited" or "gone" mean agy stopped; "live" and "unknown" do not."""
        state = "unknown"
        for _ in range(3):
            try:
                state, _preview = self.agent_terminal(
                    {"worker": {"agent_terminal_handle": handle}}
                )
                if state == "live":
                    read = self.cli_json(
                        ["terminal", "read", "--terminal", handle, "--limit", "40"]
                    )
                    screen = _orca.agy_screen(
                        (read.get("terminal") or {}).get("tail") or []
                    )
                    if screen and _orca.SHELL_PROMPT.match(screen[-1].strip()):
                        state = "exited"  # the shell is left; agy is not
            except Exception as exc:  # noqa: BLE001 — unproven stays unproven
                _orca.log.info("agy terminal %s: state not read: %s", handle, exc)
                state = "unknown"
            if state in {"exited", "gone"}:
                break
            _orca.time.sleep(_orca.AGY_READY_POLL_SECONDS)
        return state

    def stop_agy_terminal(self, handle: str) -> None:
        """Quit agy in a terminal Ergo started: two interrupts end agy and its
        shell. Orca's worker-release keeps a terminal it didn't create, and
        ``terminal close`` can't close a background handle. Best effort."""
        for _ in range(2):
            try:
                self.cli_json(
                    [
                        "terminal",
                        "send",
                        "--terminal",
                        handle,
                        "--interrupt",
                        "--text",
                        "\x03",
                    ]
                )
            except Exception as exc:  # noqa: BLE001 — already gone is fine
                _orca.log.info("agy terminal %s: interrupt not sent: %s", handle, exc)
                return
            _orca.time.sleep(0.5)

    def seed_folder_trust(self, worktree: str, path: str, agent: str) -> None:
        """Seed ``agent``'s folder trust (Claude or agy) for a known Orca worktree."""
        shown = self.cli_json(["worktree", "show", "--worktree", worktree])
        info = shown.get("worktree") or shown
        repos = self.cli_json(["repo", "list"])
        known = {repo.get("id") for repo in repos.get("repos", [])}
        if (
            not info.get("repoId")
            or info["repoId"] not in known
            or info.get("path") != path
        ):
            msg = f"{agent} folder trust requires a known Orca worktree"
            raise ValueError(msg)
        script = (_orca.Path(__file__).parent.parent / "orca_trust.py").read_text(
            encoding="utf-8"
        )
        mode = ["--agy"] if agent == "agy" else []
        argv = (
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                self.files_host,
                _orca.shlex.join(["python3", "-", *mode, path]),
            ]
            if self.files_host
            else ["python3", "-", *mode, path]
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
            msg = f"Could not seed {agent} folder trust for known Orca worktree"
            raise ValueError(msg)

    def forget_mailbox(self, ctx: _orca.ToolContext) -> bool:
        """Drop the chat's saved mailbox and Run; returns whether there was one."""
        from django_ergo.conversation.metadata import update_metadata

        place = self.environment or "local"

        def _drop_mailbox(meta: dict) -> bool:
            orca_meta = dict(meta.get("orca") or {})
            if orca_meta.pop(place, None) is None:
                return False
            meta["orca"] = orca_meta
            return True

        return update_metadata(ctx.session, mutate=_drop_mailbox)

    def start_worker(  # noqa: PLR0913
        self,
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
        """``orca_start_worker``: ``bots.agents.start`` on this plugin's manager."""
        from django_ergo.bots import agent_launches
        from django_ergo.bots import agents
        from django_ergo.bots.workers import describe

        with agent_launches.capture_launch_outcome() as outcome:
            worker = agents.start(
                ctx,
                _orca.AgentSpec(
                    spec,
                    worktree,
                    agent,
                    model,
                    effort,
                    title,
                    tier,
                    authority_message_id,
                    supersedes_worker_id,
                    launch_key,
                    selection_kind=selection_kind,
                    selection_reason=selection_reason,
                    reuse_worker_id=reuse_worker_id,
                ),
                self.manager.name,
            )
        handle = worker.args["handle"]
        idempotent_receipt = bool(outcome.get("idempotent_receipt", False))
        fresh_launch = bool(outcome.get("fresh_launch", False))
        out = {
            **describe(worker),
            "launch_key": handle.get("launch_key", ""),
            "idempotent_receipt": idempotent_receipt,
            "fresh_launch": fresh_launch,
            "orca": {
                key: handle[key] for key in ("run", "task", "dispatch", "worktree")
            },
        }
        if idempotent_receipt and not worker.active:
            out["already_settled"] = True
            out["existing_worker_status"] = worker.status
            out["note"] = (
                f"Idempotent receipt only: existing worker {worker.pk} is already "
                f"{worker.status}; no fresh launch or execution occurred."
            )
        elif idempotent_receipt and outcome.get("recovered"):
            out["recovered"] = True
            out["note"] = (
                f"Idempotent receipt: attached watcher {worker.pk} to existing "
                f"Orca dispatch {handle.get('dispatch', '')}; no fresh launch occurred."
            )
        return out

    def recover_launch(  # noqa: PLR0913
        self,
        ctx: _orca.ToolContext,
        launch_key: str,
        agent: str = "",
        model: str = "",
        effort: str = "",
        tier: str = "",
        reason: str = "",
    ) -> dict:
        """``orca_recover_launch``: recover a stalled pre-dispatch or watch-needed launch."""
        from django_ergo.bots import agent_launches
        from django_ergo.bots import agents
        from django_ergo.bots.agent_launches import ProviderFallback
        from django_ergo.bots.workers import describe

        fallback = (
            ProviderFallback(
                agent=agent,
                model=model,
                effort=effort,
                tier=tier,
                reason=reason,
                authorized_by=str(getattr(ctx.user, "pk", "") or ""),
            )
            if (agent or model or effort or tier)
            else None
        )
        with agent_launches.capture_launch_outcome() as outcome:
            worker = agents.recover_launch(
                ctx, launch_key, self.manager.name, fallback=fallback
            )
        handle = worker.args["handle"]
        recovered = bool(outcome.get("recovered", False))
        fresh_launch = bool(outcome.get("fresh_launch", False))
        idempotent_receipt = bool(outcome.get("idempotent_receipt", False))
        out = {
            **describe(worker),
            "launch_key": handle.get("launch_key", ""),
            "recovered": recovered,
            "fresh_launch": fresh_launch,
            "idempotent_receipt": idempotent_receipt,
            "orca": {
                key: handle[key] for key in ("run", "task", "dispatch", "worktree")
            },
        }
        if not recovered and not worker.active:
            out["already_settled"] = True
            out["existing_worker_status"] = worker.status
            out["note"] = (
                f"Idempotent receipt only: existing worker {worker.pk} is already "
                f"{worker.status}; no fresh launch or execution occurred. Verify "
                f"Orca dispatch {handle.get('dispatch', '')} and start a new "
                "launch_key if replacement work is needed."
            )
        elif not recovered:
            out["already_watching"] = True
            out["note"] = (
                f"Idempotent receipt: existing worker {worker.pk} is already "
                f"{worker.status}; no new launch occurred."
            )
        elif not fresh_launch:
            out["note"] = (
                f"Attached watcher {worker.pk} to existing Orca dispatch "
                f"{handle.get('dispatch', '')}; no fresh launch occurred."
            )
        receipt = (worker.state or {}).get("dispatch_receipt") or {}
        if receipt.get("provider_fallback"):
            out["provider_fallback"] = receipt["provider_fallback"]
        return out
