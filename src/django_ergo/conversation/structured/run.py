# ruff: noqa: F821, SLF001

"""Structured call run."""

from __future__ import annotations

from ._facade import facade as _facade


@_facade().dataclass
class _Run:
    """Everything one call's loop needs, so it can stop and resume."""

    engine: Engine
    transcript: Any
    call: StructuredCall
    spec: StructuredCallSpec
    user: Any
    workflow: Any
    allow_approvals: bool
    control: TurnControl | None = None
    meter: BudgetMeter | None = _facade().field(init=False, default=None)
    review_signal: TurnSignal | None = _facade().field(init=False, default=None)
    attempts: list[AttemptTelemetry] = _facade().field(init=False, default_factory=list)

    def record_attempt(
        self,
        *,
        kind: AttemptKind,
        succeeded: bool,
        error: BaseException | None = None,
        usage: dict[str, Any] | None = None,
    ) -> AttemptTelemetry:
        info = usage or {}
        entry = _facade().AttemptTelemetry(
            attempt_number=len(self.attempts) + 1,
            kind=kind,
            provider=str(
                info.get("provider") or getattr(self.engine, "engine_type", "") or ""
            ),
            model=str(
                info.get("model")
                or getattr(self.engine, "model", "")
                or self.call.model_name
                or ""
            ),
            receipt=info.get("receipt"),
            input_tokens=int(info.get("input_tokens") or 0),
            output_tokens=int(info.get("output_tokens") or 0),
            cached_tokens=int(info.get("cached_tokens") or 0),
            thinking_tokens=int(info.get("thinking_tokens") or 0),
            succeeded=succeeded,
            error_type="" if error is None else type(error).__name__,
            status_code=_facade().extract_status_code(error),
        )
        self.attempts.append(entry)
        return entry

    def __post_init__(self):
        spec = self.spec
        self.submit = (
            _facade().StructuredOutputToolkit(
                spec.response_model, spec.output_tool_name, spec.output_check
            )
            if spec.response_model is not None
            else None
        )
        self.toolkits = [*spec.toolkits, *([self.submit] if self.submit else [])]
        self.adapter = self.engine.get_tool_adapter()
        if spec.budget is not None:
            # The meter the ``budgeted`` wrapper started, so its clock began before the setup;
            # a budgeted call never waits for a person: nothing could resume it under the budget.
            self.meter = _facade().current_meter.get() or _facade().BudgetMeter(
                spec.budget
            )
            self.meter.tools = next(
                (t for t in spec.toolkits if isinstance(t, _facade().AllowlistToolkit)),
                None,
            )
            self.allow_approvals = False

    @property
    def tool_schemas(self) -> list[dict] | None:
        # Rebuilt for every model call: a toolkit's tools can change mid-turn
        # (loading a skill adds its tools to the next call).
        return _facade().collect_toolkit_schemas(self.toolkits, self.adapter) or None

    def needs_approval(self, name: str) -> bool:
        return _facade().requires_approval(name, self.toolkits)

    @property
    def fence(self) -> Callable[[], bool] | None:
        return getattr(self.control, "pending", None)

    async def autoapprove(  # noqa: C901, PLR0911
        self, name: str, args: dict, tool_id: str
    ) -> AutoApproveDecision:
        """The toolkit's automatic review of this exact call.

        Returns ``AutoApproveDecision("allow" | "deny" | "escalate", reason)``.
        Any failure or unexpected result fails closed to ``escalate``.
        """
        toolkit = _facade().find_toolkit(self.toolkits, name)
        if toolkit is None:
            return _facade().AutoApproveDecision("escalate")
        if self.control is not None and not callable(self.fence):
            # A control that can't say what's waiting can't stop the tool right
            # before it starts: a person decides.
            return _facade().AutoApproveDecision("escalate")
        original = _facade().copy.deepcopy(args)
        try:
            verdict = await toolkit.auto_approve(
                name, _facade().copy.deepcopy(args), tool_id
            )
        except Exception as exc:  # noqa: BLE001 — any reviewer failure needs a person
            # The type only: an exception's text can carry the command or the task.
            _facade().log.warning(
                "Automatic review failed (%s): call=%s",
                type(exc).__name__,
                self.call.pk,
            )
            return _facade().AutoApproveDecision("escalate")
        if args != original:
            return _facade().AutoApproveDecision("escalate")
        if isinstance(verdict, _facade().AutoApproveDecision):
            decision, reason = verdict.decision, verdict.reason
        elif verdict is True:
            decision, reason = "allow", ""
        else:
            decision, reason = "escalate", ""
        if decision == "deny":
            _facade().log.info(
                "Automatic policy denial: call=%s tool_use=%s",
                self.call.pk,
                tool_id,
            )
            return _facade().AutoApproveDecision("deny", reason)
        if decision != "allow":
            return _facade().AutoApproveDecision("escalate", reason)
        if self.control is not None:
            signal = await self.control.check()
            if signal.stop or signal.messages:
                # The request changed during the review; the loop closes the
                # batch with results before the messages go in.
                self.review_signal = signal
                _facade().log.info(
                    "Automatic approval superseded by a message or stop: call=%s",
                    self.call.pk,
                )
                return _facade().AutoApproveDecision("escalate")
        _facade().log.info(
            "Automatic approval: call=%s tool_use=%s", self.call.pk, tool_id
        )
        return _facade().AutoApproveDecision("allow", reason)

    async def run_tool(  # noqa: PLR0913
        self,
        name: str,
        args: dict,
        tool_id: str,
        *,
        fence: Callable[[], bool] | None = None,
        automatically_approved: bool = False,
        force_once: bool = False,
    ) -> tuple[Any, bool]:
        """Run one tool call. With ``fence``, the call first checks it on the
        tool's thread and returns ``(_REVOKED, True)`` without running when
        it's true (or fails)."""
        retry_token = _facade().automatic_request_retries.set(
            _facade().automatic_request_retries.get()
            and (self.call.metadata or {}).get("model_retry_policy") != "never"
        )
        # Output validation has no external effect and must repopulate the
        # fresh submit toolkit's accepted value after approval continuation.
        once = force_once or (
            (self.call.metadata or {}).get("tool_execution_policy") == "at_most_once"
            and (
                self.submit is None
                or _facade().find_toolkit(self.toolkits, name) is not self.submit
            )
        )

        def start() -> tuple[Any, bool]:
            if fence is not None:
                try:
                    revoked = fence()
                except Exception:  # noqa: BLE001 — can't tell: don't start it
                    revoked = True
                if revoked:
                    return _facade()._REVOKED, True
            token = _facade().auto_approved.set(automatically_approved)
            call_token = _facade().current_tool_use_id.set(tool_id)
            try:
                if once:
                    return _facade().dispatch_tool_once(
                        self.call,
                        tool_id,
                        name,
                        args,
                        self.toolkits,
                        fence=fence,
                        revoked=_facade()._REVOKED,
                    )
                return _facade().dispatch_tool(name, args, self.toolkits)
            finally:
                _facade().current_tool_use_id.reset(call_token)
                _facade().auto_approved.reset(token)

        try:
            return await _facade().sync_to_async(start, thread_sensitive=True)()
        finally:
            _facade().automatic_request_retries.reset(retry_token)

    async def approval_preview(self, name: str, args: dict) -> ApprovalPreview | None:
        toolkit = _facade().find_toolkit(self.toolkits, name)
        preview = getattr(toolkit, "approval_preview", None)
        if not callable(preview):
            return None
        try:
            return await _facade().sync_to_async(preview, thread_sensitive=True)(
                name, args
            )
        except Exception:  # noqa: BLE001 -- preview errors must never permit execution
            return _facade().ApprovalPreview(
                "Preview failed before approval; this tool call will not run.",
                is_error=True,
            )

    async def steer(self) -> bool:
        """Add any steering messages to the call; True when the control says stop."""
        if self.control is None:
            return False
        signal = await self.control.check()
        for message in signal.messages:
            await self.transcript.append_user(
                message.text, message.attachments, author=message.author
            )
        return signal.stop
