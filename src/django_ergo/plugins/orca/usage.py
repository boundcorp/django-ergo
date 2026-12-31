# ruff: noqa: SLF001  # Private facade helpers are shared within this package.
"""Agent session usage, project attribution and model verification."""

from __future__ import annotations

import django_ergo.plugins.orca as _orca


class OrcaUsage:
    def capture_native_history(
        self, ctx, agent: str, worktree: str, history=None
    ) -> None:
        """Ingest exact omp session bytes returned by the execution host."""
        if agent != "omp":
            return
        from django_ergo.conversation.agent_history import ingest_omp_content
        from django_ergo.conversation.agent_history import omp_session_rows

        if isinstance(history, list):
            for item in history:
                if not isinstance(item, dict):
                    continue
                try:
                    content = _orca.base64.b64decode(str(item.get("content") or ""))
                except ValueError:
                    continue
                ingest_omp_content(
                    content,
                    source_name=str(item.get("name") or "omp.jsonl"),
                    host_namespace=self.files_host or "local",
                )
            return
        if self.files_host:
            return
        root = _orca.Path.home() / ".omp" / "agent" / "sessions"
        for path in root.glob("**/*.jsonl"):
            header, _ = omp_session_rows(path.read_bytes())
            if header.get("cwd") == worktree:
                ingest_omp_content(path.read_bytes(), source_name=path.name)

    def run_scanner(self, args: list[str]) -> _orca.subprocess.CompletedProcess:
        """Run agent_usage_scan.py with ``args`` where the worktrees are (over ssh
        with ``files_host``)."""
        script = (_orca.Path(__file__).parent.parent / "agent_usage_scan.py").read_text(
            encoding="utf-8"
        )
        argv = (
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                self.files_host,
                f"python3 - {_orca.shlex.join(args)}",
            ]
            if self.files_host
            else ["python3", "-", *args]
        )
        return _orca.subprocess.run(
            argv,
            input=script,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
            env=_orca.scrubbed_env(),
        )

    def resolve_project(self, worker) -> dict | None:
        """The repository an agent worker's worktree belongs to, looked up now; for
        workers that ran before projects were recorded. None when it can't be read."""
        handle = (worker.args or {}).get("handle") or {}
        state = worker.state or {}
        worktree = state.get("worktree") or handle.get("path")
        if not worktree:
            return None
        stamp = worker.created_at.isoformat()
        args = [str(state.get("agent") or "codex"), str(worktree), stamp, stamp]
        try:
            proc = self.run_scanner([*args, "--project-only"])
            data = _orca.json.loads(proc.stdout) if not proc.returncode else {}
        except (OSError, ValueError, _orca.subprocess.TimeoutExpired):
            return None
        found = data.get("project") if isinstance(data, dict) else None
        return found if isinstance(found, dict) else None

    @staticmethod
    def _derive_project_tag(ctx, project: dict) -> None:
        """Best-effort stamp of ``project:<name>`` (derived) without overriding user/agent."""
        session = getattr(ctx, "session", None)
        if session is None:
            return
        confidence = str(project.get("confidence") or "").strip().lower()
        remote = str(project.get("remote") or "").strip()
        if confidence == "unresolved" or not remote:
            return
        name = str(project.get("name") or "").strip()
        if not name:
            name = remote.rstrip("/").rsplit("/", 1)[-1]
        if not name:
            return
        try:
            from django_ergo.bots.tags import derive_project_tag
            from django_ergo.bots.tags import tag_hints_for

            derive_project_tag(
                session,
                name,
                hints=tag_hints_for(getattr(ctx, "bot", None)),
            )
        except Exception:  # noqa: BLE001 — tag derivation must never break usage/worker completion
            _orca.log.warning(
                "Couldn't derive project tag for worker %s",
                getattr(getattr(ctx, "worker", None), "pk", None),
                exc_info=True,
            )

    def scan_usage(self, ctx, *, settled: bool = False) -> None:
        """Best-effort usage scan; failure leaves the last stored snapshot intact."""
        handle = (ctx.worker.args or {}).get("handle") or {}
        worktree = ctx.state.get("worktree") or handle.get("path")
        if not (agent := ctx.state.get("agent")) or not worktree:
            return
        now = _orca.time.time()
        previous = float(ctx.state.get("usage_scanned_at") or 0)
        if not settled and now - previous < self.usage_minutes * 60:
            return
        from django.utils import timezone

        since = ctx.worker.created_at - _orca.timedelta(minutes=1)
        until = ctx.worker.completed_at or timezone.now()
        args = [
            str(agent),
            str(worktree),
            since.isoformat(),
            until.isoformat(),
            "--history",
            "--project",
        ]
        try:
            proc = self.run_scanner(args)
            if proc.returncode:
                _orca.log.warning(
                    "Couldn't scan %s usage for worker %s: %s",
                    agent,
                    ctx.worker.pk,
                    (proc.stderr or proc.stdout).strip()[:300],
                )
                return
            data = _orca.json.loads(proc.stdout)
            if isinstance(data, dict) and isinstance(data.get("project"), dict):
                ctx.state["project"] = data["project"]
                self._derive_project_tag(ctx, data["project"])
            models = data.get("models") if isinstance(data, dict) else None
            if not isinstance(models, dict):
                _orca.log.warning(
                    "Usage scanner returned no models for worker %s", ctx.worker.pk
                )
                return

            def parse_at(value):
                return (
                    _orca.datetime.fromisoformat(value.replace("Z", "+00:00"))
                    if isinstance(value, str)
                    else None
                )

            _orca.record_agent_usage(
                ctx.worker,
                session=ctx.session,
                source="orca",
                agent=agent,
                models={
                    model: {
                        **usage,
                        "first_at": parse_at(usage.get("first_at")),
                        "last_at": parse_at(usage.get("last_at")),
                    }
                    for model, usage in models.items()
                    if isinstance(model, str) and isinstance(usage, dict)
                },
                replace=True,
            )
            ctx.state["usage_scanned_at"] = now
            self.capture_native_history(ctx, agent, str(worktree), data.get("history"))
        except Exception:  # noqa: BLE001 — agent session files are best effort
            _orca.log.warning(
                "Couldn't scan %s usage for worker %s",
                agent,
                ctx.worker.pk,
                exc_info=True,
            )

    def watch(self, ctx, dispatch: str, run: str):
        """Worker function ``orca:watch``, for workers started before ``agent:orca``."""
        from django_ergo.bots.agents import watch

        task = ctx.state.get("task", "")
        return watch(
            ctx, self.manager, {"dispatch": dispatch, "run": run, "task": task}
        )

    def verify_omp_model(self, ctx, handle: dict, shown: dict) -> None:
        """Stop an omp dispatch unless omp's own session log shows the selected
        ``provider/model``, and as soon as anything shows another one.

        omp's header names only a display name ("Claude Sonnet 5.5"), which a
        dozen providers in its catalog share, so the header can't prove the
        provider. The session log records ``provider/model`` for each model
        change and each answer; that is the proof. The terminal only fails fast:
        a quarantined provider or another model id named on screen."""
        selected = handle["selected_model"].lower().split(":", 1)[0]
        try:
            used = self.omp_session_models(handle)
        except (ValueError, _orca.subprocess.SubprocessError):
            used = {"models": [], "fallback": False}  # unverified, not proof
        models = [str(m).lower() for m in used.get("models") or []]
        if models:
            ctx.state.pop("omp_unverified_checks", None)
            wrong = [m for m in models if m != selected]
            if wrong or used.get("fallback"):
                observed = ", ".join(wrong) or f"a fallback for {selected}"
                _orca._stop_omp(
                    self, ctx, handle, observed, selected, "omp session log"
                )
            _orca._set_launch_model(ctx, models[-1], "omp session log")
            return
        terminal = (shown.get("worker") or {}).get("agent_terminal_handle")
        lines = []
        if terminal:
            read = self.cli_json(
                ["terminal", "read", "--terminal", terminal, "--limit", "100"]
            )
            lines = (read.get("terminal") or {}).get("tail") or []
        mentioned, header = _orca._omp_terminal_model(lines)
        if mentioned and mentioned != selected:
            _orca._stop_omp(
                self, ctx, handle, mentioned, selected, "omp terminal status"
            )
        launched = handle.get("launched_at")
        if launched:
            waited = _orca.time.time() - launched >= _orca.OMP_MODEL_PROOF_SECONDS
        elif header:  # workers launched before session-log proof keep header checks
            return
        else:
            checks = ctx.state.get("omp_unverified_checks", 0) + 1
            ctx.state["omp_unverified_checks"] = checks
            waited = checks >= _orca.OMP_MODEL_CHECK_LIMIT
        if waited:
            self.end_worker(handle["dispatch"], "running", handle)
            msg = "Omp did not record its provider/model in its session log; worker stopped"
            raise RuntimeError(msg)

    def omp_session_models(self, handle: dict) -> dict:
        """omp's session log for the worker's worktree since launch: the distinct
        ``provider/model`` ids it used (read on the execution host, ids only)."""
        path = handle.get("path") or ""
        launched = handle.get("launched_at")
        if not path or not launched:  # no launch time: older runs would count
            return {"models": [], "fallback": False}
        since = str(float(launched) - _orca.OMP_SESSION_CLOCK_SLACK)
        script = (_orca.Path(__file__).parent.parent / "orca_omp_session.py").read_text(
            encoding="utf-8"
        )
        argv = (
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                self.files_host,
                f"python3 - {_orca.shlex.quote(path)} {since}",
            ]
            if self.files_host
            else ["python3", "-", path, since]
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
            msg = "Could not read omp's session log"
            raise ValueError(msg)
        return _orca.json.loads(proc.stdout)
