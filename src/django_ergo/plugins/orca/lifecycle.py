# ruff: noqa: SLF001  # Private facade helpers are shared within this package.
"""Worker polling, outcome reconciliation, teardown and activity logs."""

from __future__ import annotations

import django_ergo.plugins.orca as _orca


class OrcaLifecycle:
    @staticmethod
    def _scope_blocked_report(report, dispatch, status):
        # Worker assertion only, never an authorization decision or inference.
        try:
            payload = _orca.json.loads((report or {}).get("payload") or "{}")
        except (TypeError, ValueError):
            return {}
        if (
            isinstance(payload, dict)
            and dispatch in (payload.get("dispatchId"), payload.get("dispatch_id"))
            and payload.get("outcome") == "failed"
            and ((report or {}).get("subject") or "").startswith("[scope_blocked] ")
            and (status == "failed" or status not in _orca.SETTLED)
        ):
            return {"disposition": "scope_blocked"}
        return {}

    @staticmethod
    def _work_disposition(report, dispatch):
        """Accept only an explicit, dispatch-scoped work result, never prose."""
        try:
            payload = _orca.json.loads((report or {}).get("payload") or "{}")
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict) or dispatch not in (
            payload.get("dispatchId"),
            payload.get("dispatch_id"),
        ):
            return None
        value = payload.get("work_disposition")
        return value if value in ("completed", "partial", "blocked", "failed") else None

    @staticmethod
    def _instruction_alerts(ctx, shown: dict, *, finished: bool = False) -> list[dict]:
        worker = getattr(ctx, "worker", None)
        unread = (
            _orca.instruction_protocol.unread_alerts(
                worker.pk, state=ctx.state, shown=shown, finished=finished
            )
            if worker is not None
            else []
        )
        activity = ctx.state.get("activity")
        if isinstance(activity, dict):
            if unread:
                activity["unread_instructions"] = unread
            else:
                activity.pop("unread_instructions", None)
        return unread

    def _settled_check(self, ctx, handle: dict, shown: dict, report, questions: list):
        from django_ergo.bots.workers import close_agent_mail

        dispatch = handle["dispatch"]
        status = str((shown.get("dispatch") or {}).get("status") or "")
        worker_state = str((shown.get("worker") or {}).get("state") or "")
        end_status = "abandoned" if worker_state == "abandoned" else status
        # Close the durable queue before releasing the remote terminal. An
        # instruction arriving during this final check is unsent, not a
        # reason to reopen the watcher and mail an already-settled worker.
        close_agent_mail(ctx.worker.pk, "Orca worker settled before delivery")
        self.end_worker(dispatch, end_status, handle)
        unread = self._instruction_alerts(ctx, shown, finished=True)
        progress = _orca.instruction_protocol.progress_note(unread, prefix="")
        body = (report or {}).get("body") or ""
        if status in ("failed", "abandoned", "cancelled") and not body:
            failure = (shown.get("dispatch") or {}).get("last_failure") or "no report"
            suffix = _orca.instruction_protocol.progress_note(unread)
            label = "failed" if status == "failed" else f"settled as {status}"
            return _orca.AgentCheck(
                "failed",
                progress=progress,
                questions=questions,
                error=f"The Orca worker {label}: {failure}{suffix}",
            )
        result = {
            "status": status or "completed",
            # Keep the structured assertion ahead of potentially long prose:
            # the coordinator's worker event has a bounded text preview.
            "work_disposition": self._work_disposition(report, dispatch),
            **({"unread_instructions": unread} if unread else {}),
            "subject": (report or {}).get("subject") or "",
            "report": body,
            "dispatch": dispatch,
        }
        result.update(self._scope_blocked_report(report, dispatch, status))
        return _orca.AgentCheck(
            "done", progress=progress, questions=questions, report=result
        )

    @staticmethod
    def _running_progress(
        ctx, state: str, status: str, liveness: str, unread: list[dict]
    ) -> str:
        progress = state or status or "starting"
        progress += _orca.screen_note(ctx.state.get("screen"))
        if liveness:
            progress += f" · {liveness}"
        progress += _orca.instruction_protocol.progress_note(unread)
        if ctx.state.get("terminal_gone_since"):
            progress += (
                f" · agent terminal {ctx.state.get('terminal')}; "
                "failing it if it stays that way"
            )
        return progress

    def check(self, ctx, handle: dict) -> _orca.AgentCheck:
        """One look at an Orca worker: its status, new messages, latest output and
        usage. Fails it when its agent terminal is gone (``fail_if_terminal_gone``)."""
        dispatch, run = handle["dispatch"], handle["run"]
        shown = self.worker_show_full(dispatch)
        if handle.get("selected_model") and handle.get("agent", "omp") == "omp":
            self.verify_omp_model(ctx, handle, shown)
        status = str((shown.get("dispatch") or {}).get("status") or "")
        worker_info = shown.get("worker") or {}
        state = str(worker_info.get("state") or "")
        liveness = str((shown.get("observation") or {}).get("status") or "")
        report = None
        questions = []
        messages = self.run_messages(run, dispatch, handle.get("task", ""))
        _orca.instruction_protocol.reconcile(ctx, handle, shown, messages)
        for message in messages:
            kind = message.get("type")
            if kind == "worker_done" and report is None:
                report = message
            elif kind in ("question", "escalation"):
                questions.append(
                    _orca.AgentQuestion(
                        id=message["id"],
                        body=message.get("body") or "",
                        subject=message.get("subject") or "",
                        kind=kind,
                    )
                )
        self.record_activity(ctx, dispatch, shown)
        self.scan_usage(ctx, settled=report is not None or status in _orca.SETTLED)
        if report is not None or status in _orca.SETTLED:
            return self._settled_check(ctx, handle, shown, report, questions)
        in_stop_unknown = (
            state in ("stop_unknown", "stop_outcome_unknown")
            or worker_info.get("stage") == "stop_outcome_unknown"
        )
        if not ctx.stopping and in_stop_unknown:
            if settled_unknown := self._check_stop_unknown(
                ctx, handle, shown, questions, full=True
            ):
                return settled_unknown
        if not ctx.stopping:
            self.fail_if_agent_blocked(handle, shown, status)
            questions.extend(self.watch_screen(ctx, handle, shown))
            self.fail_if_terminal_gone(ctx, shown)
            if not in_stop_unknown:
                self.submit_brief_once(ctx, shown, status)
        ctx.state["worker_observation"] = {
            "observation": liveness,
            "worker_state": state,
        }
        unread = self._instruction_alerts(ctx, shown)
        progress = self._running_progress(ctx, state, status, liveness, unread)
        return _orca.AgentCheck("running", progress=progress, questions=questions)

    def _check_stop_unknown(
        self,
        ctx,
        handle: dict,
        shown: dict,
        questions: list[_orca.AgentQuestion],
        *,
        full: bool = False,
    ) -> _orca.AgentCheck | None:
        dispatch = handle["dispatch"]
        worker_info = shown.get("worker") or {}
        state_label = str(
            worker_info.get("state") or worker_info.get("stage") or "stop_unknown"
        )
        reconcile = self.reconcile_exited_stop_unknown(
            dispatch, handle=handle, shown=shown, full=full
        )
        if reconcile.get("reconciled"):
            outcome = reconcile["outcome"]
            ctx.state["reconciled_stop_unknown"] = {
                "dispatch": dispatch,
                "abandon": reconcile.get("abandon") or {},
                "retained_external_resource": outcome["retained_external_resource"],
                "descendant_warning": outcome["descendant_warning"],
            }
            suffix = (
                " Retained external resource / possible shell descendants must be verified before starting a replacement."
                if (
                    outcome["retained_external_resource"]
                    or outcome["descendant_warning"]
                )
                else ""
            )
            return _orca.AgentCheck(
                "failed",
                progress="stop_unknown reconciled via worker-abandon",
                questions=questions,
                error=(
                    f"Orca worker stuck in stop_unknown was conclusively exited and reconciled via worker-abandon "
                    f"(dispatch={dispatch}).{suffix}"
                ),
            )
        if reconcile.get("reason") and not reconcile["outcome"]["is_live"]:
            questions.append(
                _orca.AgentQuestion(
                    id=f"stop-unknown:{dispatch}",
                    subject=f"Orca dispatch {dispatch} is stop_unknown",
                    body=(
                        f"Orca dispatch {dispatch} is in {state_label} "
                        f"and was NOT auto-abandoned: {reconcile['reason']}. "
                        "Verify worker/terminal state before reconciling or replacing."
                    ),
                    kind="escalation",
                    reply_supported=False,
                    action=(
                        "Inspect with worker-show / terminal show, and reconcile only once exit is confirmed."
                    ),
                )
            )
        return None

    @staticmethod
    def _exit_incompleteness_reason(  # noqa: PLR0913
        *,
        primary_state: str,
        obs_status: str,
        is_stop_unknown: bool,
        last_error: str,
        worker_state: str,
        worker_stage: str,
    ) -> str:
        if primary_state == "gone":
            return (
                "missing terminal alone is not proof of exit "
                f"(observation={obs_status or 'unknown'})"
            )
        if obs_status != "exited":
            return f"observation status is {obs_status or 'unknown'!r}, not 'exited'"
        if primary_state != "exited":
            return f"primary terminal state is {primary_state!r}, not 'exited'"
        if not is_stop_unknown and last_error != "tab_not_found":
            return f"worker state={worker_state!r} stage={worker_stage!r} is not stop_unknown"
        return ""

    @classmethod
    def _ambiguity_reasons(  # noqa: PLR0913
        cls,
        *,
        identity_err: str,
        is_live: bool,
        conclusive: bool,
        obs_status: str,
        terminals: list[str],
        primary_state: str,
        is_stop_unknown: bool,
        last_error: str,
        worker_state: str,
        worker_stage: str,
        tr: dict | None,
        retained_external: bool,
        rr: list,
        descendant_warning: bool,
    ) -> list[str]:
        reasons = []
        if identity_err:
            reasons.append(identity_err)
        if is_live:
            reasons.append(
                f"worker still appears live (observation={obs_status or 'unknown'}, terminals={terminals})"
            )
        elif not conclusive:
            if detail := cls._exit_incompleteness_reason(
                primary_state=primary_state,
                obs_status=obs_status,
                is_stop_unknown=is_stop_unknown,
                last_error=last_error,
                worker_state=worker_state,
                worker_stage=worker_stage,
            ):
                reasons.append(detail)
        if retained_external and tr is not None:
            reasons.append(
                f"external resource {tr.get('id') or 'retained'} ({tr.get('releaseState') or 'retained'})"
            )
        if rr:
            reasons.append(f"{len(rr)} residualResources")
        if descendant_warning:
            reasons.append("terminal preview warns of SIGHUPed/running shell jobs")
        return reasons

    def inspect_dispatch_outcome(
        self,
        dispatch: str,
        handle: dict | None = None,
        *,
        shown: dict | None = None,
        full: bool = False,
    ) -> dict:
        """Inspect Orca dispatch, worker observation, terminals, and retained resources."""
        from django_ergo.bots.agent_launches import _release_identity_error
        from django_ergo.bots.agent_launches import has_descendant_warning

        handle = handle or {}
        if shown is None or not full:
            shown = self.worker_show_full(dispatch)
        shown_dispatch = shown.get("dispatch") or {}
        shown_worker = shown.get("worker") or {}
        liveness = (shown.get("projection") or {}).get("liveness") or {}
        raw_obs = shown.get("observation")
        obs = raw_obs if isinstance(raw_obs, dict) else {}
        dispatch_status = str(shown_dispatch.get("status") or "")
        worker_state = str(shown_worker.get("state") or "")
        worker_stage = str(shown_worker.get("stage") or "")
        last_error = str(
            shown_worker.get("last_error") or shown_worker.get("lastError") or ""
        )
        obs_status = str(obs.get("status") or "").lower()
        liveness_verdict = str(liveness.get("verdict") or "").lower()
        identity_err = _release_identity_error(handle, shown, dispatch)
        primary_state, primary_preview = self.agent_terminal(shown)
        terminals = [primary_state]
        previews = [
            primary_preview,
            str((shown.get("terminal") or {}).get("preview") or ""),
            str(obs.get("preview") or ""),
        ]
        if handle.get("agy_terminal"):
            agy_state, agy_preview = self.agent_terminal(
                {"worker": {"agent_terminal_handle": handle["agy_terminal"]}}
            )
            terminals.append(agy_state)
            previews.append(agy_preview)
        preview = next((p for p in previews if p and p.strip()), "")
        descendant_warning = any(has_descendant_warning(p) for p in previews)
        tr = (
            shown.get("terminalResource")
            if isinstance(shown.get("terminalResource"), dict)
            else None
        )
        rr = (
            shown.get("residualResources")
            if isinstance(shown.get("residualResources"), list)
            else []
        )
        retained_external = bool(tr and str(tr.get("releaseState") or "") != "released")
        is_live = (
            liveness_verdict == "live"
            or obs_status in {"alive", "running", "live"}
            or any(t == "live" for t in terminals)
        )
        is_stop_unknown = (
            worker_state in {"stop_unknown", "stop_outcome_unknown"}
            or worker_stage == "stop_outcome_unknown"
        )
        conclusive = bool(
            not identity_err
            and not is_live
            and dispatch_status not in _orca.SETTLED
            and (is_stop_unknown or last_error == "tab_not_found")
            and obs_status == "exited"
            and primary_state == "exited"
            and all(t in {"exited", "gone"} for t in terminals)
        )
        reasons = self._ambiguity_reasons(
            identity_err=identity_err,
            is_live=is_live,
            conclusive=conclusive,
            obs_status=obs_status,
            terminals=terminals,
            primary_state=primary_state,
            is_stop_unknown=is_stop_unknown,
            last_error=last_error,
            worker_state=worker_state,
            worker_stage=worker_stage,
            tr=tr,
            retained_external=retained_external,
            rr=rr,
            descendant_warning=descendant_warning,
        )
        return {
            "dispatch": dispatch,
            "dispatch_status": dispatch_status,
            "worker_state": worker_state,
            "worker_stage": worker_stage,
            "last_error": last_error,
            "observation_status": obs_status,
            "liveness_verdict": liveness_verdict,
            "identity_mismatch": bool(identity_err),
            "identity_reason": identity_err,
            "terminals": terminals,
            "primary_terminal": primary_state,
            "preview": preview,
            "descendant_warning": descendant_warning,
            "terminal_resource": tr,
            "retained_external_resource": retained_external,
            "residual_resources": rr,
            "is_live": is_live,
            "is_stop_unknown": is_stop_unknown,
            "conclusively_exited_for_abandon": conclusive,
            "ambiguity_reason": "; ".join(reasons),
        }

    def reconcile_exited_stop_unknown(
        self,
        dispatch: str,
        handle: dict | None = None,
        *,
        shown: dict | None = None,
        full: bool = False,
        retry_request: str = "",
    ) -> dict:
        """Reconcile a conclusively exited ``stop_unknown`` dispatch via ``worker-abandon``.

        Never abandons on missing terminal alone, uncertain observation, live state,
        or identity mismatch.
        """
        try:
            outcome = self.inspect_dispatch_outcome(
                dispatch, handle=handle, shown=shown, full=full
            )
        except Exception as exc:  # noqa: BLE001 — unreadable state stays fenced
            return {
                "reconciled": False,
                "already_settled": False,
                "reason": f"could not inspect dispatch {dispatch}: {exc}",
            }
        if (
            outcome["dispatch_status"] in _orca.SETTLED
            and not outcome["identity_mismatch"]
        ):
            return {
                "reconciled": False,
                "already_settled": True,
                "outcome": outcome,
                "reason": outcome["ambiguity_reason"],
            }
        if not outcome["conclusively_exited_for_abandon"]:
            return {
                "reconciled": False,
                "already_settled": False,
                "outcome": outcome,
                "reason": outcome["ambiguity_reason"]
                or "dispatch is not conclusively exited",
            }
        req_id = (
            retry_request
            or f"ergo-abandon-{_orca.hashlib.sha256(dispatch.encode()).hexdigest()[:16]}"
        )
        try:
            abandon = self.cli_json(
                [
                    "orchestration",
                    "worker-abandon",
                    "--dispatch",
                    dispatch,
                    "--retry-request",
                    req_id,
                ]
            )
        except Exception as exc:  # noqa: BLE001 — failed abandon keeps fence
            return {
                "reconciled": False,
                "already_settled": False,
                "outcome": outcome,
                "reason": f"worker-abandon failed: {exc}",
            }
        return {
            "reconciled": True,
            "already_settled": False,
            "abandon": abandon,
            "outcome": outcome,
        }

    def _end_worker_stop_unknown_note(self, dispatch: str, handle: dict | None) -> str:
        reconcile = self.reconcile_exited_stop_unknown(dispatch, handle=handle)
        if reconcile.get("reconciled"):
            return (
                "Orca stop_unknown dispatch reconciled via worker-abandon "
                "(dispatch failed/abandoned; external terminal resources may "
                "be retained — verify no surviving processes before replacement)."
            )
        if reconcile.get("already_settled"):
            outcome = reconcile.get("outcome") or {}
            if outcome.get("worker_state") == "abandoned":
                return (
                    "Orca dispatch is already settled (abandoned; external "
                    "terminal resources may be retained — verify no surviving "
                    "processes before starting a replacement)."
                )
            detail = f": {reconcile['reason']}" if reconcile.get("reason") else ""
            return f"Orca dispatch was already settled{detail}."
        if reconcile.get("reason"):
            return (
                f"Couldn't close its terminal (stop_unknown not abandoned): "
                f"{reconcile['reason']}"
            )
        return ""

    def end_worker(self, dispatch: str, status: str, handle: dict | None = None) -> str:
        """Close a finished worker's agent terminal, or each one stays open (an
        idle agent CLI holding its memory) until someone closes it by hand.
        ``worker-release`` once Orca has settled the dispatch (it archives the
        output first, so worker-read still works), else ``worker-stop``. When
        ``worker-stop`` fails because Orca is in ``stop_unknown``, reconciles
        conclusively exited dispatches via ``worker-abandon`` without touching
        live or missing-terminal uncertain ones. With ``handle``, its per-worker
        chat-tools files are removed too."""
        if handle:
            self.detach_worker_chat_tools(handle)
        if status == "abandoned":
            if handle and handle.get("agy_terminal"):
                self.stop_agy_terminal(handle["agy_terminal"])
            return (
                "Orca dispatch is abandoned (worker-release refuses abandoned; "
                "external terminal resources may be retained — verify no surviving "
                "processes before starting a replacement)."
            )
        command = "worker-release" if status in _orca.SETTLED else "worker-stop"
        try:
            self.cli_json(["orchestration", command, "--dispatch", dispatch])
        except Exception as exc:  # noqa: BLE001 — the worker is finished either way
            _orca.log.warning("Orca %s for %s failed: %s", command, dispatch, exc)
            code = getattr(exc, "code", "")
            if command == "worker-stop" and (
                code in {"dispatch_inactive", "stop_unknown", "stop_outcome_unknown"}
                or "stop_unknown" in str(exc)
            ):
                if note := self._end_worker_stop_unknown_note(dispatch, handle):
                    return note
            return f"Couldn't close its terminal: {exc}"
        finally:
            # Orca keeps a terminal it didn't create (start_agy_terminal's).
            if handle and handle.get("agy_terminal"):
                self.stop_agy_terminal(handle["agy_terminal"])
        return "Its agent terminal is closed."

    def agent_terminal(self, shown: dict) -> tuple[str, str]:
        """The agent's terminal: ("live" | "exited" | "gone" | "unknown", last output)."""
        handle = (shown.get("worker") or {}).get("agent_terminal_handle") or (
            shown.get("dispatch") or {}
        ).get("assignee_handle")
        if not handle:
            return "unknown", ""
        try:
            terminal = self.cli_json(["terminal", "show", "--terminal", handle])
        except ValueError as exc:
            stale = "terminal_handle_stale" in str(exc) or "not_found" in str(exc)
            return ("gone" if stale else "unknown"), ""
        info = terminal.get("terminal", terminal) if isinstance(terminal, dict) else {}
        preview = str(info.get("preview") or "")
        if info.get("connected") is False and info.get("paneRuntimeId") == -1:
            return "exited", preview
        return "live", preview

    def fail_if_agent_blocked(self, handle: dict, shown: dict, status: str) -> None:
        """Fail an unsettled worker whose agent can't be working: stuck at a
        folder-trust dialog, or exited back to the shell (``agent_blocked``).
        Any agent; the shell stays open, so ``fail_if_terminal_gone`` can't see it."""
        terminal = (shown.get("worker") or {}).get("agent_terminal_handle")
        if not terminal:
            return
        try:
            read = self.cli_json(
                ["terminal", "read", "--terminal", terminal, "--limit", "100"]
            )
        except (ValueError, OSError, _orca.subprocess.SubprocessError):
            return  # best effort; fail_if_terminal_gone handles a vanished terminal
        lines = (read.get("terminal") or {}).get("tail") or []
        dispatch = shown.get("dispatch") or {}
        checked_in = bool(dispatch.get("last_heartbeat_at")) or status not in (
            "",
            "dispatched",
        )
        reason = _orca.agent_blocked(
            lines, checked_in=checked_in, launched_at=handle.get("launched_at")
        )
        if not reason:
            return
        agent = handle.get("agent") or "coding"
        self.end_worker(handle["dispatch"], status, handle)
        msg = (
            f"The {agent} agent stopped without reporting done: {reason}. "
            "Start it again with ergo_agent_start if the task still needs doing."
        )
        raise RuntimeError(msg)

    def watch_screen(self, ctx, handle: dict, shown: dict) -> list[_orca.AgentQuestion]:
        """Read the agent's terminal and act on what ``orca_screen`` makes of it.

        Runs after ``fail_if_agent_blocked`` (#370), which already fails a worker
        at a trust dialog or back at a bare shell prompt. A CLI that printed its
        exit message or its own usage-limit or login error stops the worker at
        once with the line that shows it. A prompt it is blocked on, an error it keeps retrying
        and a screen unchanged for ``stall_minutes`` become one escalation each
        (the id is stable, so ``watch`` tells the chat once). Busy stays quiet.
        Best effort: an unreadable terminal changes nothing."""
        terminal = (shown.get("worker") or {}).get("agent_terminal_handle")
        if not terminal:
            return []
        try:
            read = self.cli_json(
                ["terminal", "read", "--terminal", terminal, "--limit", "100"]
            )
        except (ValueError, OSError, _orca.subprocess.SubprocessError):
            return []  # best effort, like fail_if_agent_blocked
        tail = (read.get("terminal") or {}).get("tail") or []
        agent = str(handle.get("agent") or "")
        verdict = _orca.orca_screen.classify(
            agent,
            tail,
            _orca.orca_screen.Snapshot.from_dict(ctx.state.get("screen")),
            _orca.time.time(),
            stall_after=getattr(self, "stall_minutes", _orca.STALL_MINUTES) * 60,
        )
        ctx.state["screen"] = verdict.snapshot.to_dict()
        line = f" Its screen: {verdict.evidence}" if verdict.evidence else ""
        if verdict.fatal:
            self.end_worker(handle["dispatch"], "running", handle)
            msg = (
                f"The {agent or 'agent'} worker is {verdict.state.replace('_', ' ')} "
                f"({verdict.reason}); it was stopped.{line} Fix the cause and start "
                "it again with orca_start_worker if the task still needs doing."
            )
            raise RuntimeError(msg)
        if verdict.state not in (
            _orca.orca_screen.WAITING,
            _orca.orca_screen.ERROR,
            _orca.orca_screen.STALLED,
        ):
            return []
        if verdict.state == _orca.orca_screen.STALLED:
            key = verdict.snapshot.fingerprint  # once per frozen screen
            minutes = round(verdict.unchanged_for / 60)
            subject = f"no new output for {minutes} minutes"
        else:
            # Retry counters and timers move; the message they sit in doesn't.
            key = _orca.hashlib.sha1(
                _orca.re.sub(r"\d+", "#", verdict.evidence).encode()
            ).hexdigest()
            subject = verdict.reason
        body = (
            f"Screen check: the {agent or 'agent'} worker looks "
            f"{verdict.state.replace('_', ' ')} ({verdict.reason}).{line}\n"
            f"Terminal {terminal}; read it with orca_read "
            f'["terminal", "read", "--terminal", "{terminal}"].'
        )
        action = (
            "Answer or nudge it with ergo_orca_instruct, or stop it and start a "
            "successor if it can't go on."
        )
        return [
            _orca.AgentQuestion(
                id=f"screen:{verdict.state}:{key[:16]}",
                body=body,
                subject=subject,
                kind="escalation",
                reply_supported=False,
                action=action,
            )
        ]

    def fail_if_terminal_gone(self, ctx, shown: dict) -> None:
        """Fail the worker when its agent terminal exited or vanished without a
        worker_done and stays that way for ``TERMINAL_GONE_GRACE_SECONDS``."""
        from django.utils import timezone

        state, preview = self.agent_terminal(shown)
        if state not in ("exited", "gone"):
            ctx.state.pop("terminal_gone_since", None)
            ctx.state.pop("terminal", None)
            return
        now = timezone.now()
        since = ctx.state.get("terminal_gone_since")
        if not since:
            ctx.state["terminal_gone_since"] = now.isoformat()
            ctx.state["terminal"] = state
            return
        gone_for = (now - _orca.datetime.fromisoformat(since)).total_seconds()
        if gone_for < _orca.TERMINAL_GONE_GRACE_SECONDS:
            return
        last = f" Its last output: {preview.strip()[:300]}" if preview.strip() else ""
        msg = (
            f"The Orca worker's agent terminal {state} without reporting done.{last} "
            "Start it again with ergo_agent_start if the task still needs doing."
        )
        raise RuntimeError(msg)

    def record_activity(self, ctx, dispatch: str, shown: dict) -> None:
        """Keep the agent's latest output on the worker, with when it last did
        something: the newest transcript time or heartbeat, or this check if its
        output changed since the last one. Best effort: a failed read keeps the last."""
        try:
            read = self.cli_json(
                [
                    "orchestration",
                    "worker-read",
                    "--dispatch",
                    dispatch,
                    "--limit",
                    "20",
                ]
            )
        except Exception:  # noqa: BLE001 — the card keeps what the last check read
            read = None
        now = _orca.time.time()
        previous = ctx.state.get("activity") or {}
        source, entries = (
            _orca.output_entries(read, _orca.ACTIVITY_CHARS) if read else ("", [])
        )
        fingerprint = _orca.hashlib.sha1(
            _orca.json.dumps(entries, sort_keys=True).encode()
        ).hexdigest()
        times = [e["at"] for e in entries if e["at"]]
        times.append(
            _orca._epoch((shown.get("dispatch") or {}).get("last_heartbeat_at"))
        )
        if read is not None and fingerprint != ctx.state.get("activity_fingerprint"):
            times.append(now)
        times.append(_orca._epoch(previous.get("at")))
        last = max((t for t in times if t), default=None)
        if read is not None:
            ctx.state["activity_fingerprint"] = fingerprint
        wait = (shown.get("observation") or {}).get("agentWait") or {}
        liveness = ((shown.get("projection") or {}).get("liveness") or {}).get(
            "verdict"
        )
        ctx.activity(
            entries[-_orca.ACTIVITY_ENTRIES :]
            if read is not None
            else previous.get("entries") or [],
            at=last,
            source=source or previous.get("source") or "",
            waiting=str(wait.get("reason") or "interactive prompt") if wait else "",
            liveness=str(liveness or ""),
            stall_after=self.stall_minutes * 60,
            checked_at=now,
        )

    def worker_log(self, worker) -> dict | None:
        """The whole recent output of an Orca agent's worker, read now."""
        handle = self.manager.worker_handle(worker) or (worker.args or {}).get("handle")
        dispatch = (handle or {}).get("dispatch")
        if not dispatch:
            return None
        # Orca clamps the limit: 50 transcript messages, or this many screen lines.
        read = self.cli_json(
            [
                "orchestration",
                "worker-read",
                "--dispatch",
                dispatch,
                "--limit",
                str(_orca.LOG_LINES),
            ]
        )
        source, entries = _orca.output_entries(read)
        return {"source": source, "entries": entries}

    def submit_brief_once(self, ctx, shown: dict, status: str) -> None:
        """Older Orca hosts can leave the injected brief unsubmitted in the agent's input
        box. On the first check, if the agent hasn't checked in yet, press Enter once in
        its terminal (an empty Enter does nothing to an agent that's already working)."""
        if ctx.state.get("nudged") or status != "dispatched":
            return
        ctx.state["nudged"] = True
        dispatch = shown.get("dispatch") or {}
        handle = (shown.get("worker") or {}).get(
            "agent_terminal_handle"
        ) or dispatch.get("assignee_handle")
        if dispatch.get("last_heartbeat_at") or not handle:
            return
        try:
            self.cli_json(["terminal", "send", "--terminal", handle, "--enter"])
            ctx.progress("pressed Enter to submit the brief")
        except ValueError:
            pass  # best effort; the next check reports what the agent is doing

    def run_messages(self, run: str, dispatch: str, task: str) -> list[dict]:
        """Messages to this Run about this dispatch, read without consuming them.

        A message whose payload carries an explicit ``dispatchId``/``dispatch_id``
        belongs only to that dispatch; never route a stale completion from an
        earlier dispatch onto a replacement on the same task.
        """
        inbox = self.cli_json(["orchestration", "inbox", "--limit", "100"])
        rows = inbox.get("messages", []) if isinstance(inbox, dict) else inbox
        mine = []
        for row in rows:
            if row.get("run_id") != run:
                continue
            try:
                payload = _orca.json.loads(row.get("payload") or "{}")
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            ids = {
                v for v in (payload.get("dispatchId"), payload.get("dispatch_id")) if v
            }
            tasks = {v for v in (payload.get("taskId"), payload.get("task_id")) if v}
            if ids:
                if dispatch in ids:
                    mine.append(row)
            elif task and task in tasks:
                mine.append(row)
        return sorted(mine, key=lambda r: r.get("sequence") or 0)
