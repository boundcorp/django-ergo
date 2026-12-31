# ruff: noqa: SLF001  # Private facade helpers are shared within this package.
"""Settlement verification and recovery before agent dispatch."""

from __future__ import annotations

import django_ergo.plugins.orca as _orca


class OrcaRecovery:
    def _task_list_full(self, run_id: str, mailbox: str = "") -> dict:
        listing = ["orchestration", "task-list", "--run", run_id]
        if mailbox:
            listing.extend(["--from", mailbox])
        try:
            return self.cli_json([*listing, "--full"])
        except _orca.OrcaError as exc:
            if "Unknown flag --full" not in str(exc):
                raise
            return self.cli_json(listing)

    def verify_settlement_scope(self, intent) -> dict:
        """Verify ``intent.request['scope']`` is present and matches this plugin."""
        request = intent.request
        if not isinstance(request, dict):
            msg = "AgentLaunch request is malformed; settlement refused"
            raise TypeError(msg)
        scope = request.get("scope")
        if (
            not isinstance(scope, dict)
            or not scope
            or "environment" not in scope
            or "files_host" not in scope
        ):
            msg = "AgentLaunch scope is missing or empty; settlement refused"
            raise ValueError(msg)
        if (
            str(scope.get("environment") or "") != self.environment
            or str(scope.get("files_host") or "") != self.files_host
        ):
            msg = "Orca plugin scope does not match AgentLaunch scope"
            raise ValueError(msg)
        return scope

    @staticmethod
    def _validate_run_listing(
        response: object, *, command_name: str, list_key: str, run_id: str
    ) -> list[dict]:
        if not isinstance(response, dict) or not isinstance(
            response.get(list_key), list
        ):
            msg = (
                f"Orca {command_name} returned an incomplete response; "
                "settlement refused"
            )
            raise TypeError(msg)
        if response.get("truncated") or response.get("nextCursor"):
            msg = (
                f"Orca {command_name} response was truncated or paginated; "
                "settlement refused"
            )
            raise ValueError(msg)
        top_run = response.get("run_id") or response.get("runId")
        if top_run and top_run != run_id:
            msg = f"Orca {command_name} returned run {top_run!r}, expected {run_id!r}"
            raise ValueError(msg)
        return response[list_key]

    @staticmethod
    def _extract_retry_request_ids(*mappings: object) -> set[str]:
        keys = (
            "retryRequest",
            "retry_request",
            "retryRequestId",
            "retry_request_id",
            "requestId",
            "request_id",
            "workerStartRequestId",
            "worker_start_request_id",
        )
        found: set[str] = set()
        for mapping in mappings:
            if not isinstance(mapping, dict):
                continue
            for key in keys:
                val = mapping.get(key)
                if isinstance(val, str) and val:
                    found.add(val)
        return found

    @staticmethod
    def _spec_matches_criteria(spec_text: str, criteria: dict) -> bool:
        spec_hash = _orca.hashlib.sha256(spec_text.encode("utf-8")).hexdigest()
        req_brief = criteria["brief"]
        external_spec_hash = criteria["external_spec_hash"]
        return bool(
            (external_spec_hash and spec_hash == external_spec_hash)
            or (
                req_brief
                and (spec_text == req_brief or spec_text.startswith(req_brief))
            )
        )

    @classmethod
    def _ensure_no_matching_task(
        cls,
        row: dict,
        *,
        run_id: str,
        default_run: str | None,
        criteria: dict,
        claimed_tasks: set[str],
    ) -> None:
        from django_ergo.bots.agent_launches import same_worktree

        row_id = _orca._first_key(row, ("id", "taskId", "task_id"))
        if not row_id:
            msg = "Orca task-list contained a task without an id"
            raise ValueError(msg)
        row_run = row.get("run_id") or row.get("runId") or default_run
        if row_run and row_run != run_id:
            msg = (
                f"Orca task-list returned task {row_id!r} for run {row_run!r}, "
                f"expected {run_id!r}"
            )
            raise ValueError(msg)
        row_spec = row.get("spec")
        if row.get("spec_truncated") or not isinstance(row_spec, str) or not row_spec:
            msg = (
                "Orca task-list returned incomplete or truncated spec for "
                f"task {row_id}"
            )
            raise ValueError(msg)
        row_request_ids = cls._extract_retry_request_ids(row)
        matched_req = row_request_ids & criteria["request_ids"]
        if matched_req:
            req_id = next(iter(sorted(matched_req)))
            msg = (
                f"Orca task {row_id!r} in run {run_id!r} matches launch "
                f"retry-request {req_id!r}"
            )
            raise ValueError(msg)
        spec_matches = cls._spec_matches_criteria(row_spec, criteria)
        title_matches = bool(
            criteria["title"]
            and row.get("title") == criteria["title"]
            and row_id not in claimed_tasks
        )
        row_wt = row.get("worktree") or row.get("worktreeId") or row.get("worktree_id")
        wt_matches = bool(
            row_wt
            and criteria["worktree"]
            and same_worktree(row_wt, criteria["worktree"])
            and row_id not in claimed_tasks
        )
        if spec_matches or title_matches or wt_matches:
            has_dispatch = bool(
                row.get("dispatch") or row.get("dispatchId") or row.get("dispatch_id")
            )
            suffix = " (has dispatch)" if has_dispatch else ""
            msg = f"Orca task {row_id!r} in run {run_id!r} matches this launch{suffix}"
            raise ValueError(msg)

    @classmethod
    def _ensure_no_matching_worker(
        cls,
        row: dict,
        *,
        run_id: str,
        default_run: str | None,
        criteria: dict,
        claimed: tuple[set[str], set[str]],
    ) -> None:
        from django_ergo.bots.agent_launches import same_worktree

        claimed_tasks, claimed_dispatches = claimed

        for nested_key in ("dispatch", "worker", "task"):
            nested_val = row.get(nested_key)
            if nested_val is not None and not isinstance(nested_val, dict):
                msg = (
                    f"Orca worker-list contained a malformed {nested_key} entry; "
                    "settlement refused"
                )
                raise TypeError(msg)
        dispatch_obj = row.get("dispatch") or {}
        worker_obj = row.get("worker") or {}
        task_obj = row.get("task") or {}

        row_run = (
            row.get("run_id")
            or row.get("runId")
            or dispatch_obj.get("run_id")
            or dispatch_obj.get("runId")
            or worker_obj.get("run_id")
            or worker_obj.get("runId")
            or task_obj.get("run_id")
            or task_obj.get("runId")
            or default_run
        )
        if row_run and row_run != run_id:
            msg = (
                f"Orca worker-list returned worker for run {row_run!r}, "
                f"expected {run_id!r}"
            )
            raise ValueError(msg)

        row_request_ids = cls._extract_retry_request_ids(
            row, dispatch_obj, worker_obj, task_obj
        )
        matched_req = row_request_ids & criteria["request_ids"]
        if matched_req:
            req_id = next(iter(sorted(matched_req)))
            msg = (
                f"Orca worker-list in run {run_id!r} matches launch "
                f"retry-request {req_id!r}"
            )
            raise ValueError(msg)

        row_dispatch = _orca._first_key(
            row, ("dispatchId", "dispatch_id")
        ) or _orca._first_key(dispatch_obj, ("id", "dispatchId", "dispatch_id"))
        row_task = (
            _orca._first_key(row, ("taskId", "task_id"))
            or _orca._first_key(dispatch_obj, ("taskId", "task_id"))
            or _orca._first_key(task_obj, ("id", "taskId", "task_id"))
        )
        is_claimed = bool(
            (row_dispatch and row_dispatch in claimed_dispatches)
            or (row_task and row_task in claimed_tasks)
        )
        if is_claimed:
            return

        row_spec = row.get("spec") or task_obj.get("spec")
        if row_spec is not None and not isinstance(row_spec, str):
            msg = "Orca worker-list contained a malformed spec; settlement refused"
            raise TypeError(msg)
        spec_matches = bool(row_spec and cls._spec_matches_criteria(row_spec, criteria))
        row_title = (
            row.get("title") or task_obj.get("title") or dispatch_obj.get("title")
        )
        title_matches = bool(criteria["title"] and row_title == criteria["title"])
        row_wt = (
            row.get("worktree")
            or row.get("worktreeId")
            or row.get("worktree_id")
            or worker_obj.get("worktree")
            or worker_obj.get("worktreeId")
            or worker_obj.get("worktree_id")
            or dispatch_obj.get("worktree")
            or dispatch_obj.get("worktreeId")
            or dispatch_obj.get("worktree_id")
        )
        wt_matches = bool(
            row_wt
            and criteria["worktree"]
            and same_worktree(row_wt, criteria["worktree"])
        )
        if spec_matches or title_matches or wt_matches:
            ident = row_dispatch or row_task or "unknown"
            msg = (
                f"Orca worker {ident!r} in run {run_id!r} matches this launch; "
                "settlement refused"
            )
            raise ValueError(msg)

    @staticmethod
    def _settlement_criteria(intent) -> dict:
        request = intent.request or {}
        req_spec = request.get("spec") or {}
        evidence = intent.evidence or {}
        handle = intent.handle or {}
        req_brief = str(req_spec.get("brief") or "")
        req_title = str(
            req_spec.get("title")
            or (req_brief.strip().splitlines()[0] if req_brief.strip() else "")
        )[:120]
        request_ids = {
            str(v)
            for v in (
                evidence.get("worker_start_request_id"),
                *(
                    entry.get("worker_start_request_id") or entry.get("request_id")
                    for entry in (evidence.get("terminated_attempts") or [])
                    if isinstance(entry, dict)
                ),
            )
            if v
        }
        return {
            "brief": req_brief,
            "title": req_title,
            "external_spec_hash": str(evidence.get("external_spec_hash") or ""),
            "worktree": str(
                handle.get("worktree") or evidence.get("workspace_identity") or ""
            ),
            "request_ids": request_ids,
        }

    def _settlement_run_context(self, intent) -> tuple[str, str]:
        session_meta = (intent.session.metadata or {}) if intent.session_id else {}
        if not isinstance(session_meta, dict):
            msg = "Session metadata is malformed; settlement refused"
            raise TypeError(msg)
        place = self.environment or "local"
        saved_orca = (session_meta.get("orca") or {}).get(place) or {}
        if not isinstance(saved_orca, dict):
            msg = "Session Orca metadata is malformed; settlement refused"
            raise TypeError(msg)
        run_id = str(saved_orca.get("run") or "")
        mailbox = str(saved_orca.get("mailbox") or "")
        if not run_id:
            msg = (
                f"Orca run is not recorded on session {intent.session_id} for "
                f"environment {place!r}; cannot verify task-list"
            )
            raise ValueError(msg)
        return run_id, mailbox

    def verify_no_task_for_launch(self, intent) -> dict:
        """Read-only Orca verification that no task or worker exists for ``intent``."""
        from django_ergo.conversation.models import AgentLaunch

        self.verify_settlement_scope(intent)
        run_id, mailbox = self._settlement_run_context(intent)
        try:
            tasks = self._task_list_full(run_id, mailbox)
        except Exception as exc:
            msg = f"Orca task-list query failed: {exc}"
            raise ValueError(msg) from exc
        task_rows = self._validate_run_listing(
            tasks, command_name="task-list", list_key="tasks", run_id=run_id
        )
        try:
            workers = self.cli_json(["orchestration", "worker-list", "--run", run_id])
        except Exception as exc:
            msg = f"Orca worker-list query failed: {exc}"
            raise ValueError(msg) from exc
        worker_rows = self._validate_run_listing(
            workers, command_name="worker-list", list_key="workers", run_id=run_id
        )

        criteria = self._settlement_criteria(intent)
        if task_rows and not any(
            criteria[k] for k in ("brief", "title", "external_spec_hash")
        ):
            msg = "AgentLaunch has no spec or title to distinguish existing Orca tasks"
            raise ValueError(msg)
        if worker_rows and not any(
            criteria[k]
            for k in ("request_ids", "worktree", "title", "brief", "external_spec_hash")
        ):
            msg = (
                "AgentLaunch has no retry-request or workspace criteria to "
                "distinguish existing Orca workers"
            )
            raise ValueError(msg)

        sibling_handles = list(
            AgentLaunch.objects.filter(
                session_id=intent.session_id, bot_name=intent.bot_name
            )
            .exclude(pk=intent.pk)
            .values_list("handle", flat=True)
        )
        claimed_tasks = {
            str(row_handle["task"])
            for row_handle in sibling_handles
            if isinstance(row_handle, dict) and row_handle.get("task")
        }
        claimed_dispatches = {
            str(row_handle["dispatch"])
            for row_handle in sibling_handles
            if isinstance(row_handle, dict) and row_handle.get("dispatch")
        }
        for row in task_rows:
            if not isinstance(row, dict):
                msg = "Orca task-list contained a malformed task entry"
                raise TypeError(msg)
            self._ensure_no_matching_task(
                row,
                run_id=run_id,
                default_run=tasks.get("run_id") or tasks.get("runId"),
                criteria=criteria,
                claimed_tasks=claimed_tasks,
            )
        for row in worker_rows:
            if not isinstance(row, dict):
                msg = "Orca worker-list contained a malformed worker entry"
                raise TypeError(msg)
            self._ensure_no_matching_worker(
                row,
                run_id=run_id,
                default_run=workers.get("run_id") or workers.get("runId"),
                criteria=criteria,
                claimed=(claimed_tasks, claimed_dispatches),
            )
        return {
            "verified": True,
            "run": run_id,
            "mailbox": mailbox,
            "tasks_checked": len(task_rows),
            "matched_tasks": 0,
            "workers_checked": len(worker_rows),
            "matched_workers": 0,
            "checked_request_ids": sorted(criteria["request_ids"]),
        }

    @staticmethod
    def _workspace_residue_spec(handle: dict | None) -> tuple[str, list[str], str]:
        from django_ergo.bots import worker_chat_access

        handle = handle or {}
        if not isinstance(handle, dict):
            msg = "AgentLaunch handle is malformed"
            raise TypeError(msg)
        raw_chat = handle.get("chat_tools")
        raw_checkin = handle.get("checkin_files")
        for field_name, raw_val in (
            ("chat_tools", raw_chat),
            ("checkin_files", raw_checkin),
        ):
            if raw_val is not None and not isinstance(raw_val, list | tuple):
                msg = f"AgentLaunch handle {field_name} is malformed"
                raise TypeError(msg)
        known_files = tuple(
            dict.fromkeys(
                (
                    *worker_chat_access.WORKSPACE_FILES,
                    getattr(
                        worker_chat_access,
                        "CHECKIN_SCRIPT_NAME",
                        "ergo-worker-checkin-hook.py",
                    ),
                    getattr(
                        worker_chat_access,
                        "CHECKIN_CONFIG_NAME",
                        "ergo-worker-checkin.json",
                    ),
                )
            )
        )
        tools = [
            str(f) for f in dict.fromkeys((*(raw_chat or ()), *(raw_checkin or ())))
        ]
        handle_files = [f for f in tools if f in known_files]
        marker_owners = {
            f.removeprefix(_orca.CHAT_TOOLS_OWNER_PREFIX)
            for f in tools
            if f.startswith(_orca.CHAT_TOOLS_OWNER_PREFIX)
        }
        if len(marker_owners) > 1:
            msg = "AgentLaunch handle has conflicting chat_tools owner entries"
            raise ValueError(msg)
        marker_owner = next(iter(marker_owners), "")
        explicit_owner = handle.get("workspace_owner")
        if explicit_owner is not None and not isinstance(explicit_owner, str):
            msg = "AgentLaunch handle workspace_owner is malformed"
            raise TypeError(msg)
        explicit_owner = explicit_owner or ""
        if explicit_owner and marker_owner and explicit_owner != marker_owner:
            msg = "AgentLaunch handle workspace_owner conflicts with chat_tools owner"
            raise ValueError(msg)
        return (
            str(handle.get("path") or ""),
            handle_files,
            explicit_owner or marker_owner,
        )

    def cleanup_no_effect_residue(self, handle: dict | None) -> dict:
        """Check workspace files on the worktree and remove only provably owned files."""
        from django_ergo.bots import worker_chat_access

        root, handle_files, owner = self._workspace_residue_spec(handle)
        if not root:
            if handle_files or owner:
                msg = "AgentLaunch handle records workspace residue without a path"
                raise ValueError(msg)
            return {
                "path": "",
                "path_exists": False,
                "owner_marker": None,
                "expected_owner": None,
                "found": [],
                "removed": [],
                "pruned": [],
                "marker_removed": False,
            }

        known_files = list(
            dict.fromkeys(
                (
                    *worker_chat_access.WORKSPACE_FILES,
                    getattr(
                        worker_chat_access,
                        "CHECKIN_SCRIPT_NAME",
                        "ergo-worker-checkin-hook.py",
                    ),
                    getattr(
                        worker_chat_access,
                        "CHECKIN_CONFIG_NAME",
                        "ergo-worker-checkin.json",
                    ),
                )
            )
        )
        owned_hook_names = sorted(
            getattr(
                worker_chat_access,
                "ERGO_AGY_HOOK_NAMES",
                frozenset(
                    {
                        worker_chat_access.AGY_HOOK_NAME,
                        "ergo-worker-checkin-approve",
                    }
                ),
            )
        )
        payload = {
            "root": root,
            "workspace_files": known_files,
            "handle_files": handle_files,
            "owner_file": _orca.CHAT_TOOLS_OWNER_FILE,
            "expected_owner": owner,
            "agy_hooks_file": worker_chat_access.AGY_HOOKS,
            "owned_hook_names": owned_hook_names,
        }
        helper = (_orca.Path(__file__).parent.parent / "orca_residue.py").read_text(
            encoding="utf-8"
        )
        proc = self._on_files_host(
            f"python3 - {_orca.shlex.quote(_orca.json.dumps(payload))}",
            input=helper.encode("utf-8"),
        )
        if proc.returncode:
            error = proc.stderr.decode(errors="replace").strip()[:300]
            msg = f"Could not inspect worktree residue: {error}"
            raise ValueError(msg)
        try:
            data = _orca.json.loads(proc.stdout.decode("utf-8"))
        except ValueError as exc:
            msg = "Worktree residue inspection returned invalid JSON"
            raise ValueError(msg) from exc
        if not isinstance(data, dict):
            msg = "Worktree residue inspection returned an incomplete response"
            raise TypeError(msg)
        if data.get("refused"):
            raise ValueError(str(data["refused"]))
        data["expected_owner"] = owner or None
        return data

    def _verify_predispatch_worktree(
        self, orig_spec: _orca.AgentSpec, worktree: str, path: str, evidence: dict
    ) -> str:
        from django_ergo.bots.agent_launches import PredispatchBlockedError

        if evidence.get("worktree") and evidence["worktree"] != worktree:
            msg = "AgentLaunch worktree evidence does not match recorded handle"
            raise PredispatchBlockedError(msg)
        if self.scoped_repositories is not None:
            expected_repo = self.scoped_repositories.get(orig_spec.workspace)
            if not expected_repo or evidence.get("repo") != expected_repo:
                msg = "Scoped workspace or repository no longer matches original launch"
                raise PredispatchBlockedError(msg)
            target_selector = worktree
            label = "Scoped worktree"
        else:
            target_selector = orig_spec.workspace
            label = "Worktree"
        # Call worktree show directly for both path: and id: selectors so
        # transient CLI/timeout errors fail closed without bricking the row
        # to recovery_blocked, and id: selectors are still verified live.
        shown_wt = self.cli_json(["worktree", "show", "--worktree", target_selector])
        if not isinstance(shown_wt, dict):
            msg = "Orca worktree show returned an incomplete response; recovery refused"
            raise TypeError(msg)
        wt_id = _orca._first_key(shown_wt, ("id", "worktreeId"))
        wt_path = _orca._first_path(shown_wt)
        if not wt_id:
            msg = "Orca worktree show returned no worktree identity; recovery refused"
            raise ValueError(msg)
        resolved_selector = f"id:{wt_id}"
        if resolved_selector != worktree:
            msg = (
                f"{label} mismatch for launch recovery: expected {worktree!r}, "
                f"got {resolved_selector!r}"
            )
            raise PredispatchBlockedError(msg)
        if path and wt_path and wt_path != path:
            msg = f"{label} path mismatch: expected {path!r}, got {wt_path!r}"
            raise PredispatchBlockedError(msg)
        return path or wt_path or ""

    def _verify_predispatch_task(
        self,
        ctx: _orca.ToolContext,
        orig_spec: _orca.AgentSpec,
        verified: dict,
        expected_hash: str,
    ) -> None:
        from django_ergo.bots.agent_launches import PredispatchBlockedError

        task_id = verified["task"]
        run_id = verified["run"]
        mailbox = verified["mailbox"]
        tasks = self._task_list_full(run_id, mailbox)
        if not isinstance(tasks, dict) or not isinstance(tasks.get("tasks"), list):
            msg = "Orca task-list returned an incomplete response; recovery refused"
            raise TypeError(msg)
        stored = next(
            (
                row
                for row in tasks["tasks"]
                if isinstance(row, dict) and row.get("id") == task_id
            ),
            None,
        )
        if not stored:
            if tasks.get("nextCursor"):
                msg = f"Orca task-list truncated before locating {task_id}; recovery refused"
                raise ValueError(msg)
            msg = f"Task {task_id} was not found in Run {run_id}; pre-dispatch recovery refused"
            raise PredispatchBlockedError(msg)
        task_run = stored.get("run_id") or stored.get("runId") or tasks.get("runId")
        if task_run != run_id:
            msg = f"Task {task_id} belongs to Run {task_run!r}, not {run_id!r}"
            raise PredispatchBlockedError(msg)
        if (
            stored.get("status") != "ready"
            or stored.get("result") is not None
            or stored.get("completed_at") is not None
        ):
            msg = (
                f"Task {task_id} status is {stored.get('status')!r} (not 'ready') or "
                "already has execution results; pre-dispatch recovery refused"
            )
            raise PredispatchBlockedError(msg)
        stored_spec = stored.get("spec")
        if (
            stored.get("spec_truncated")
            or not isinstance(stored_spec, str)
            or not stored_spec
        ):
            msg = f"Orca task-list returned incomplete or truncated spec for {task_id}; recovery refused"
            raise ValueError(msg)
        actual_hash = _orca.hashlib.sha256(stored_spec.encode("utf-8")).hexdigest()
        expected_brief, _, _ = self.launch_context(ctx, orig_spec)
        if actual_hash != expected_hash:
            msg = f"Task {task_id} spec hash mismatch; pre-dispatch recovery refused"
            raise PredispatchBlockedError(msg)
        if (
            not stored_spec.startswith(expected_brief)
            or _orca.instruction_protocol.CHECKPOINT_GUIDANCE not in stored_spec
        ):
            msg = f"Task {task_id} spec does not match original launch request"
            raise PredispatchBlockedError(msg)

    def _verify_predispatch_workers(self, task_id: str, run_id: str) -> None:
        from django_ergo.bots.agent_launches import PredispatchBlockedError

        listed_workers = self.cli_json(
            ["orchestration", "worker-list", "--run", run_id]
        )
        if (
            not isinstance(listed_workers, dict)
            or not isinstance(listed_workers.get("workers"), list)
            or listed_workers.get("truncated")
            or listed_workers.get("nextCursor")
        ):
            msg = "Orca worker-list returned an incomplete response; recovery refused"
            raise ValueError(msg)
        for row in listed_workers["workers"]:
            row_task = (
                row.get("taskId")
                or row.get("task_id")
                or (row.get("dispatch") or {}).get("task_id")
            )
            if row_task == task_id:
                row_dispatch = (
                    row.get("dispatchId") or row.get("dispatch_id") or "unknown"
                )
                msg = (
                    f"Task {task_id} already appears in Orca worker-list "
                    f"({row_dispatch}); pre-dispatch recovery refused"
                )
                raise PredispatchBlockedError(msg)

    def verify_predispatch(
        self, ctx: _orca.ToolContext, orig_spec: _orca.AgentSpec, intent
    ) -> dict:
        """Authoritatively verify the exact Orca task is ready with no dispatch."""
        from django_ergo.bots.agent_launches import PredispatchBlockedError

        handle = intent.handle or {}
        evidence = intent.evidence or {}
        task_id = str(handle.get("task") or "")
        run_id = str(handle.get("run") or "")
        mailbox = str(handle.get("mailbox") or "")
        worktree = str(handle.get("worktree") or "")
        path = str(handle.get("path") or "")
        expected_hash = str(evidence.get("external_spec_hash") or "")
        if not (task_id and run_id and mailbox and worktree and expected_hash):
            msg = "Incomplete AgentLaunch journal identities; pre-dispatch recovery refused"
            raise PredispatchBlockedError(msg)

        path = self._verify_predispatch_worktree(orig_spec, worktree, path, evidence)
        shown_dispatch = self.cli_json(
            ["orchestration", "dispatch-show", "--task", task_id, "--from", mailbox]
        )
        if not isinstance(shown_dispatch, dict) or "dispatch" not in shown_dispatch:
            msg = "Orca dispatch-show returned an incomplete response; recovery refused"
            raise ValueError(msg)
        if shown_dispatch["dispatch"] is not None:
            existing = (
                _orca._first_key(
                    shown_dispatch["dispatch"], ("id", "dispatchId", "dispatch_id")
                )
                or "unknown"
            )
            msg = f"Task {task_id} already has Orca dispatch {existing}; pre-dispatch recovery refused"
            raise PredispatchBlockedError(msg)

        verified = {
            "task": task_id,
            "run": run_id,
            "mailbox": mailbox,
            "worktree": worktree,
            "path": path,
        }
        self._verify_predispatch_task(ctx, orig_spec, verified, expected_hash)
        self._verify_predispatch_workers(task_id, run_id)
        return verified

    def _prepare_recovery_environment(
        self,
        ctx: _orca.ToolContext,
        effective_spec: _orca.AgentSpec,
        worktree: str,
        path: str,
    ) -> tuple[list[str], list[str], str, list[str], str]:
        from django_ergo.bots.agent_launches import checkpoint

        if effective_spec.agent in {"claude", "antigravity"}:
            if not path:
                msg = f"{effective_spec.agent} folder trust requires a resolved worktree path"
                raise ValueError(msg)
            if effective_spec.agent == "claude":
                self.seed_claude_trust(worktree, path)
            else:
                self.seed_agy_trust(worktree, path)
        chat_tools = self.attach_worker_chat_tools(ctx, effective_spec.agent, path)
        owner = self._claim_workspace_owner(
            effective_spec.agent, path, chat_tools=chat_tools
        )
        checkin_files = self.attach_worker_checkin_hook(
            effective_spec.agent, path, chat_tools=chat_tools, owner=owner
        )
        prep_handle: dict = {"path": path}
        if chat_tools:
            prep_handle["chat_tools"] = list(chat_tools)
        if checkin_files:
            prep_handle["checkin_files"] = list(checkin_files)
        if owner:
            prep_handle["workspace_owner"] = owner
        if chat_tools or checkin_files:
            checkpoint("task_verification", handle=prep_handle)
        try:
            launch = self.launch_model_args(
                worktree,
                effective_spec.agent,
                effective_spec.model,
                effective_spec.effort,
            )
            agy_terminal = ""
            if effective_spec.agent == "antigravity":
                checkpoint("agy_starting")
                agy_terminal = self.start_agy_terminal(
                    worktree,
                    effective_spec.title,
                    effective_spec.model,
                    effective_spec.effort,
                )
        except Exception:
            self.detach_worker_chat_tools(prep_handle)
            raise
        return chat_tools, checkin_files, owner, launch, agy_terminal

    def recover_predispatch_agent(
        self,
        ctx: _orca.ToolContext,
        orig_spec: _orca.AgentSpec,
        effective_spec: _orca.AgentSpec,
        intent,
        *,
        on_verified=None,
    ) -> dict:
        """Verify existing ready task in Orca and dispatch it once with fencing."""
        from django_ergo.bots.agent_launches import assert_owned
        from django_ergo.bots.agent_launches import current_worker_start_request_id
        from django_ergo.bots.agent_launches import sync_selected_state

        verified = self.verify_predispatch(ctx, orig_spec, intent)
        # Re-check row ownership after external Orca reads and BEFORE recording
        # telemetry, mutating watch_state, or writing host/worktree files.
        assert_owned(forbid_dispatch=True)
        if on_verified is not None:
            on_verified()
        if self.scoped_repositories is not None:
            self.manager.routing_providers(ctx, effective_spec)
            if (
                effective_spec.agent not in self.manager.agents
                or not effective_spec.model
            ):
                msg = "Scoped launch recovery requires an allowed agent and admitted subscription model"
                raise ValueError(msg)
            if effective_spec.agent in {"claude", "codex"}:
                effective_spec.model = (
                    effective_spec.model.partition("/")[2] or effective_spec.model
                )
            sync_selected_state(
                effective_spec.agent, effective_spec.model, effective_spec.effort
            )

        task_id, run_id, mailbox = (
            verified["task"],
            verified["run"],
            verified["mailbox"],
        )
        worktree, worktree_path = verified["worktree"], verified["path"]
        from django_ergo.bots.agent_launches import require_admitted_route

        require_admitted_route(effective_spec)
        chat_tools, checkin_files, owner, launch, agy_terminal = (
            self._prepare_recovery_environment(
                ctx, effective_spec, worktree, worktree_path
            )
        )
        request_id = current_worker_start_request_id()
        args = [
            "orchestration",
            "worker-start",
            "--task",
            task_id,
            "--worktree",
            worktree,
            *(
                ["--terminal", agy_terminal]
                if agy_terminal
                else ["--agent", effective_spec.agent]
            ),
            "--run",
            run_id,
            "--from",
            mailbox,
            *(["--retry-request", request_id] if request_id else []),
            *launch,
        ]
        ws_handle = {
            "agent": effective_spec.agent,
            "selected_model": effective_spec.model
            if effective_spec.agent == "omp"
            else "",
            **({"chat_tools": list(chat_tools)} if chat_tools else {}),
            **({"checkin_files": list(checkin_files)} if checkin_files else {}),
            **({"workspace_owner": owner} if owner else {}),
            **({"agy_terminal": agy_terminal} if agy_terminal else {}),
        }
        launch_argv = None
        if effective_spec.agent == "antigravity":
            from django_ergo.plugins.agy_child_path import agy_child_argv

            launch_argv = agy_child_argv(
                _orca.agy_launch_flags(effective_spec.model, effective_spec.effort)
            )
        try:
            receipt = self._invoke_worker_start(
                args,
                agy_terminal=agy_terminal,
                ws_handle=ws_handle,
                request_id=request_id,
                launch_argv=launch_argv,
            )
            dispatch_id = self._require_dispatch_id(receipt)
            checkin_files = self.bind_worker_checkin_hook(
                effective_spec.agent,
                worktree_path,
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
                    "path": worktree_path,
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
            "path": worktree_path,
            "selected_model": ws_handle["selected_model"],
            "agent": effective_spec.agent,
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
                {
                    "launch_receipt": _orca.agy_launch_receipt(
                        effective_spec.model, effective_spec.effort
                    )
                }
                if effective_spec.agent == "antigravity"
                else {}
            ),
        }
