# ruff: noqa: SLF001

"""Bot runtime implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django_ergo.bots.admission_drain import async_execution

from ._facade import facade as _facade

if TYPE_CHECKING:
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.structured import TurnControl

    from . import TurnResult


class ContinuationsMixin:
    @async_execution
    async def resume(  # noqa: C901, PLR0911, PLR0912, PLR0913, PLR0915
        self,
        session: ConversationSession,
        decisions: dict[str, bool] | bool,
        *,
        control: TurnControl | None = None,
        revalidate_call_id: str = "",
        revalidate_digest: str = "",
        call_id: str = "",
        raise_on_call_error: bool = False,
    ) -> TurnResult:
        """Continue a turn that stopped for approval.

        ``decisions`` maps tool_use_id to approve/deny, or is one bool for
        every pending tool call. ``control`` works as in ``ask``.
        When ``call_id`` is supplied, resumes that exact awaiting call (including
        non-blocking parked escalations) instead of only the latest blocking call.
        ``raise_on_call_error`` propagates structured call rejections to the caller.
        """
        if call_id:
            from django_ergo.conversation.models import StructuredCallStatus

            call = (
                await session.structured_calls.filter(
                    pk=call_id, status=StructuredCallStatus.AWAITING_APPROVAL
                )
                .order_by("-created_at")
                .afirst()
            )
        else:
            call = await self.pending_call(session)
        if call is None:
            settled_call = await _facade().sync_to_async(
                _facade()._resume_pending_delegate_refusal, thread_sensitive=True
            )(self, session, call_id=call_id)
            return _facade().TurnResult(session=session, call=settled_call)
        if revalidate_digest and str(call.pk) != revalidate_call_id:
            return _facade().TurnResult(session=session)
        if isinstance(decisions, bool):
            pending = (call.metadata or {}).get("pending_approvals", [])
            decisions = {item["id"]: decisions for item in pending}
        from django_ergo.bots.policy_review import envelope_from_metadata
        from django_ergo.bots.policy_review import envelope_refusal
        from django_ergo.bots.service_intake import verify_call_service_envelope

        is_delegated = call.engine_type == "antigravity"
        from django_ergo.conversation.models import StructuredCallStatus

        await call.arefresh_from_db()
        integrity_ok, _service_row = await _facade().sync_to_async(
            verify_call_service_envelope, thread_sensitive=True
        )(self, call)
        if not integrity_ok:
            # Forged/malformed actor or tampered ExternalServiceRequest row:
            # abort immediately with zero DB writes, zero sends, zero tool runs.
            return _facade().TurnResult(session=session)
        resume_turn = envelope_from_metadata(call.metadata)
        if call.status == StructuredCallStatus.FAILED:
            if is_delegated:
                refused = await _facade().sync_to_async(
                    _facade().refuse_delegate_recovery, thread_sensitive=True
                )(
                    self,
                    call,
                    resume_turn,
                    call.error or "Delegated approval refused.",
                )
                if refused:
                    await self._settle_service_call(call, resume_turn)
                return _facade().TurnResult(
                    session=session, call=call if refused else None
                )
            settled = await _facade().sync_to_async(
                _facade().settle_failed_service_call, thread_sensitive=True
            )(self, call)
            return _facade().TurnResult(session=session, call=call if settled else None)
        refusal = envelope_refusal(resume_turn, self)
        if not refusal and is_delegated and resume_turn:
            refusal = "Delegated approval resume does not accept Telegram or external-service envelopes."
        if refusal:
            # The actor it paused for no longer verifies (or an external envelope
            # reached a delegated call): fail it durably and tell its origin room,
            # before any preparation, routing or model call.
            if is_delegated:
                refused = await _facade().sync_to_async(
                    _facade().refuse_delegate_resume, thread_sensitive=True
                )(self, call, resume_turn, refusal)
            else:
                refused = await _facade().sync_to_async(
                    _facade().messaging.refuse_resume, thread_sensitive=True
                )(self, call, resume_turn, refusal)
            await self._settle_service_call(call, resume_turn)
            return _facade().TurnResult(session=session, call=call if refused else None)
        from django_ergo.bots.policy_review import ENVELOPE_KEYS
        from django_ergo.bots.policy_review import OWNER_AUTHENTICATED_BY

        call_meta = call.metadata if isinstance(call.metadata, dict) else {}
        if resume_turn or call_meta.get("thread_message"):
            resume_turn["resumed"] = True
            # A delegated turn stays delegated when resumed (policy authorization
            # reads its delegated request messages, and verified internal bot
            # thread turns retain their thread_message/provenance across resume).
            if thread_message := call_meta.get("thread_message"):
                resume_turn["thread_message"] = thread_message
                for key in ("message_author", "message_provenance"):
                    if key in call_meta:
                        resume_turn[key] = call_meta[key]
        elif (
            not any(k in call_meta for k in (*ENVELOPE_KEYS, "message_provenance"))
            and isinstance((call_author := call_meta.get("message_author")), dict)
            and call_author.get("kind") == "django_user"
            and str(call_author.get("ref") or "") == str(session.user_id)
            and call_author.get("authenticated_by") in OWNER_AUTHENTICATED_BY
        ):
            resume_turn = {
                "resumed": True,
                "message_author": _facade().copy.deepcopy(call_author),
            }
        carried_origin = await _facade()._carried_origin_for_call(call)
        with _facade().pools.origin_scope(
            [
                *_facade().pools.bot_policy_names(self),
                *_facade().pools.session_origin(session),
                *carried_origin,
            ],
        ):
            from django_ergo.bots.delegate import delegate_enabled

            try:
                await _facade().sync_to_async(self.route, thread_sensitive=True)(
                    session
                )
                if is_delegated:
                    if self._engine_factory is None and not delegate_enabled(self):
                        refused = await _facade().sync_to_async(
                            _facade().refuse_delegate_resume, thread_sensitive=True
                        )(
                            self,
                            call,
                            resume_turn,
                            "Delegated execution was disabled before approval resumed.",
                        )
                        return _facade().TurnResult(
                            session=session, call=call if refused else None
                        )
                    turn_engine = await _facade().sync_to_async(
                        self.make_engine, thread_sensitive=True
                    )(
                        session,
                        turn=resume_turn or None,
                        allow_fallback=False,
                    )
                    if hard_refusal := str(
                        getattr(turn_engine, "hard_refusal", "") or ""
                    ):
                        refused = await _facade().sync_to_async(
                            _facade().refuse_delegate_resume, thread_sensitive=True
                        )(
                            self,
                            call,
                            resume_turn,
                            f"Refused to run this turn on agy: {hard_refusal}.",
                        )
                        return _facade().TurnResult(
                            session=session, call=call if refused else None
                        )
                    if not getattr(turn_engine, "delegates_turn", False):
                        refused = await _facade().sync_to_async(
                            _facade().refuse_delegate_resume, thread_sensitive=True
                        )(
                            self,
                            call,
                            resume_turn,
                            "Delegated execution was disabled before approval resumed.",
                        )
                        return _facade().TurnResult(
                            session=session, call=call if refused else None
                        )
                elif delegate_enabled(self):
                    turn_engine = await _facade().sync_to_async(
                        self.make_engine, thread_sensitive=True
                    )(
                        session,
                        allow_delegate=False,
                    )
                else:
                    turn_engine = await _facade().sync_to_async(
                        self.make_engine, thread_sensitive=True
                    )(session)
                if "service_actor" in resume_turn and (
                    problem := await self._service_spend_problem(session, turn_engine)
                ):
                    refused = await _facade().sync_to_async(
                        _facade().messaging.refuse_resume, thread_sensitive=True
                    )(self, call, resume_turn, problem)
                    await self._settle_service_call(call, resume_turn)
                    return _facade().TurnResult(
                        session=session, call=call if refused else None
                    )
                prepare_turn = dict(resume_turn)
                if getattr(turn_engine, "delegates_turn", False):
                    prepare_turn["delegate_owner"] = getattr(turn_engine, "owner", "")
                toolkits, builder = await self._prepare(
                    session, "", incoming=False, turn=prepare_turn or None
                )
            except _facade().PolicyError as exc:
                if not is_delegated:
                    raise
                refused = await _facade().sync_to_async(
                    _facade().refuse_delegate_resume, thread_sensitive=True
                )(self, call, resume_turn, str(exc))
                return _facade().TurnResult(
                    session=session, call=call if refused else None
                )
            from django_ergo.bots.recurring_reply import apply_notification_policy

            spec = apply_notification_policy(
                self.reply_spec(toolkits, session), call.metadata or {}
            )
            try:
                outcome = await _facade().resume_structured_call(
                    spec,
                    call,
                    decisions,
                    engine=turn_engine,
                    context_builder=builder,
                    control=control,
                    revalidate_digest=revalidate_digest,
                )
            except _facade().StructuredCallError as exc:
                _facade().logger.warning(
                    "Bot.resume rejected for session %s call %s (engine_type=%s): %s",
                    session.id,
                    call.pk,
                    call.engine_type,
                    exc,
                )
                if raise_on_call_error:
                    raise
                return _facade().TurnResult(
                    session=session
                )  # someone else answered it first
            result = _facade().TurnResult.from_call(session, outcome)
            for plugin in self.plugins:
                await _facade()._maybe_await(
                    plugin.after_turn(session, call.request, result)
                )
            await _facade().sync_to_async(
                _facade().messaging.finish_turn, thread_sensitive=True
            )(self, session, result)
            return result

    @async_execution
    async def recover_delegate_approval(  # noqa: C901, PLR0911, PLR0912
        self, session, call, *, control=None
    ) -> TurnResult:
        """Recover a dead delegated approval under the host's session lock."""
        from django_ergo.bots.delegate import delegate_enabled
        from django_ergo.bots.policy_review import envelope_from_metadata
        from django_ergo.bots.policy_review import envelope_refusal
        from django_ergo.bots.recurring_reply import apply_notification_policy
        from django_ergo.bots.service_intake import verify_call_service_envelope
        from django_ergo.conversation.models import StructuredCallStatus
        from django_ergo.conversation.structured import recover_delegated_approval

        await call.arefresh_from_db()
        integrity_ok, _service_row = await _facade().sync_to_async(
            verify_call_service_envelope, thread_sensitive=True
        )(self, call)
        if not integrity_ok:
            return _facade().TurnResult(session=session)
        resume_turn = envelope_from_metadata(call.metadata)
        if call.status == StructuredCallStatus.FAILED:
            if call.engine_type == "antigravity":
                refused = await _facade().sync_to_async(
                    _facade().refuse_delegate_recovery, thread_sensitive=True
                )(
                    self,
                    call,
                    resume_turn,
                    call.error or "Delegated approval refused.",
                )
                if refused:
                    await self._settle_service_call(call, resume_turn)
                return _facade().TurnResult(
                    session=session, call=call if refused else None
                )
            settled = await _facade().sync_to_async(
                _facade().settle_failed_service_call, thread_sensitive=True
            )(self, call)
            return _facade().TurnResult(session=session, call=call if settled else None)
        refusal = envelope_refusal(resume_turn, self)
        if not refusal and resume_turn:
            refusal = "Delegated approval recovery does not accept Telegram or external-service envelopes."
        if refusal:
            refused = await _facade().sync_to_async(
                _facade().refuse_delegate_recovery, thread_sensitive=True
            )(self, call, resume_turn, refusal)
            await self._settle_service_call(call, resume_turn)
            return _facade().TurnResult(session=session, call=call if refused else None)

        carried_origin = await _facade()._carried_origin_for_call(call)
        with _facade().pools.origin_scope(
            [
                *_facade().pools.bot_policy_names(self),
                *_facade().pools.session_origin(session),
                *carried_origin,
            ],
        ):
            try:
                if self._engine_factory is None and not delegate_enabled(self):
                    refused = await _facade().sync_to_async(
                        _facade().refuse_delegate_recovery, thread_sensitive=True
                    )(
                        self,
                        call,
                        resume_turn,
                        "Delegated execution was disabled before approval recovery.",
                    )
                    return _facade().TurnResult(
                        session=session, call=call if refused else None
                    )
                turn_engine = await _facade().sync_to_async(
                    self.make_engine, thread_sensitive=True
                )(session, allow_fallback=False)
                if hard_refusal := str(getattr(turn_engine, "hard_refusal", "") or ""):
                    refused = await _facade().sync_to_async(
                        _facade().refuse_delegate_recovery, thread_sensitive=True
                    )(
                        self,
                        call,
                        resume_turn,
                        f"Refused to run this turn on agy: {hard_refusal}.",
                    )
                    return _facade().TurnResult(
                        session=session, call=call if refused else None
                    )
                if not getattr(turn_engine, "delegates_turn", False):
                    refused = await _facade().sync_to_async(
                        _facade().refuse_delegate_recovery, thread_sensitive=True
                    )(
                        self,
                        call,
                        resume_turn,
                        "Delegated execution was disabled before approval recovery.",
                    )
                    return _facade().TurnResult(
                        session=session, call=call if refused else None
                    )
                prepare_turn: dict = {"resumed": True}
                if thread_message := (call.metadata or {}).get("thread_message"):
                    prepare_turn["thread_message"] = thread_message
                if getattr(turn_engine, "delegates_turn", False):
                    prepare_turn["delegate_owner"] = getattr(turn_engine, "owner", "")
                toolkits, builder = await self._prepare(
                    session, "", incoming=False, turn=prepare_turn
                )
            except _facade().PolicyError as exc:
                refused = await _facade().sync_to_async(
                    _facade().refuse_delegate_recovery, thread_sensitive=True
                )(self, call, resume_turn, str(exc))
                return _facade().TurnResult(
                    session=session, call=call if refused else None
                )
            spec = apply_notification_policy(
                self.reply_spec(toolkits, session), call.metadata or {}
            )
            outcome = await recover_delegated_approval(
                spec,
                call,
                engine=turn_engine,
                context_builder=builder,
                control=control,
            )
            result = _facade().TurnResult.from_call(session, outcome)
            for plugin in self.plugins:
                await _facade()._maybe_await(
                    plugin.after_turn(session, call.request, result)
                )
            await _facade().sync_to_async(
                _facade().messaging.finish_turn, thread_sensitive=True
            )(self, session, result)
            return result

    async def _settle_service_call(self, call, envelope: dict) -> None:
        """A refused resume of a service turn settles its request's outbox."""
        if (
            not isinstance(envelope, dict)
            or "service_actor" not in envelope
            or "telegram_actor" in envelope
            or "telegram_reply_target" in envelope
        ):
            return
        from django_ergo.bots.service_intake import settle_call
        from django_ergo.bots.service_intake import verify_call_service_envelope

        integrity_ok, _service_row = await _facade().sync_to_async(
            verify_call_service_envelope, thread_sensitive=True
        )(self, call)
        if not integrity_ok:
            return
        await _facade().sync_to_async(settle_call, thread_sensitive=True)(self, call)

    async def _service_spend_problem(self, session, engine) -> str:
        """A service-originated turn runs only on a free route (``bots.service_intake``)."""
        from django_ergo.bots.service_intake import service_spend_problem

        return await _facade().sync_to_async(
            service_spend_problem, thread_sensitive=True
        )(self, session, engine)

    async def serve(self) -> None:
        """Run every plugin's long-running ``serve`` (e.g. chat channels)."""
        await _facade().asyncio.gather(*(plugin.serve() for plugin in self.plugins))
