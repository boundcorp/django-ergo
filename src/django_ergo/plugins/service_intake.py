"""``service_intake`` plugin: authenticated external service submissions.

The protected ``bot.yaml`` block that names which services may submit work,
with which credential reference, for which projects. Admission, the sealed
envelope and the turn run live in ``django_ergo.bots.service_intake``; this
plugin holds the live config and records each service turn's outcome in its
durable outbox, routing any approval to the bot's real super_admin Telegram
destination::

    plugins:
      - name: telegram
        ...users/rooms/policy (required: roles come from these users)...
      - name: service_intake
        issuers:
          storytime-studio:
            transport: direct_tls             # name the receiver registers
            auth:
              cert_fingerprint: "sha256:<64 hex>"   # or key_id: studio-2026-12
            projects:
              slopdrama:
                humans: [747077773]           # optional subset of telegram users
                outbox_room: qa               # optional explicitly bound room

``auth`` is a reference the transport verifies, never a token: raw secrets
are refused at load. Removing an issuer, project or human, changing the
credential reference, or changing the human's role or the role policy
revokes every queued, parked or running piece of that work at its next
check.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django_ergo.bots.plugins import BotPlugin
from django_ergo.bots.service_intake import parse_service_issuers

if TYPE_CHECKING:
    from django_ergo.bots.runtime import TurnResult

logger = logging.getLogger(__name__)


class ServiceIntakePlugin(BotPlugin):
    name = "service_intake"
    description = ""

    def delegate_unapproved_exec(self) -> bool:
        """ServiceIntakePlugin exposes no tools or unapproved execution.

        Note: ``SHARED_CHANNEL_PLUGINS`` in ``django_ergo.bots.delegate``
        unconditionally blocks any bot loading ``service_intake`` from running
        on consumer ``agy`` (``delegate_refusal`` / ``PolicyError``), and
        service turns themselves remain ineligible for delegate engines and
        paid fallbacks via ``service_spend_problem`` and
        ``is_restricted_actor``.
        """
        return False

    def __init__(self, bot, config=None):
        super().__init__(bot, config)
        unknown = set(self.config) - {"name", "issuers"}
        if unknown:
            msg = f"service_intake: unknown keys {sorted(unknown)}"
            raise ValueError(msg)
        self.issuers = parse_service_issuers(self.config.get("issuers"))

    def on_load(self) -> None:
        telegram = self.bot.plugin("telegram")
        for issuer in self.issuers.values():
            for project in issuer.projects.values():
                if project.outbox_room and project.outbox_room not in (
                    getattr(telegram, "rooms", None) or {}
                ):
                    msg = (
                        f"service_intake project {project.key!r}: outbox_room "
                        f"{project.outbox_room!r} is not a configured telegram room"
                    )
                    raise ValueError(msg)

    async def after_turn(self, session, message: str, result: TurnResult) -> None:
        """Record a service turn's outcome (first run or a resumed approval)."""
        call = result.call
        meta = (call.metadata or {}) if call is not None else {}
        if "service_actor" not in meta:
            return
        try:
            await self._record(result)
        except Exception:
            actor = meta.get("service_actor")
            request_pk = (
                str((actor.get("handoff") or {}).get("service_request") or "")
                if isinstance(actor, dict)
                else ""
            )
            logger.exception("Recording service request %s outcome failed", request_pk)

    async def _record(self, result: TurnResult) -> None:
        from asgiref.sync import sync_to_async

        from django_ergo.bots import service_intake
        from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY

        call = result.call
        # Verify the call's service_actor seal, exact request/bot/session/body
        # bindings, and stored ExternalServiceRequest integrity BEFORE any
        # success, error, refusal, or approval mutation.
        row = await sync_to_async(
            service_intake.verified_call_request, thread_sensitive=True
        )(self.bot, call)
        if row is None:
            return
        if result.session is not None and str(result.session.pk) != str(row.session_id):
            return
        request_pk = str(row.pk)
        if result.error:
            if getattr(call, "error_category", "") == POLICY_REFUSED_CATEGORY:
                await sync_to_async(service_intake.settle, thread_sensitive=True)(
                    request_pk,
                    "refused",
                    {
                        "status": "refused",
                        "call_id": str(call.pk),
                        "reason": result.error,
                        "primary_refusal_key": f"resume:{call.pk}",
                    },
                    bot=self.bot,
                    call=call,
                    error=result.error,
                )
            else:
                await sync_to_async(service_intake.settle, thread_sensitive=True)(
                    request_pk,
                    "failed",
                    {
                        "status": "failed",
                        "call_id": str(call.pk),
                        "error": result.error,
                    },
                    bot=self.bot,
                    call=call,
                    error=result.error,
                )
            return
        # Re-check row integrity and live authorization before escalating an
        # approval or recording/delivering anything: integrity failures abort
        # with zero writes/sends; config revocations settle a durable refusal.
        integrity_ok, refusal = await sync_to_async(
            service_intake.check_live_request, thread_sensitive=True
        )(request_pk, self.bot)
        if not integrity_ok:
            return
        if refusal:
            if result.approvals and call is not None:
                await sync_to_async(
                    service_intake.fail_parked_call, thread_sensitive=True
                )(call, refusal)
            await sync_to_async(service_intake.settle, thread_sensitive=True)(
                request_pk,
                "refused",
                {
                    "status": "refused",
                    "call_id": str(call.pk),
                    "reason": refusal,
                    "primary_refusal_key": f"resume:{call.pk}",
                },
                bot=self.bot,
                call=call,
                error=refusal,
            )
            return
        if result.approvals:
            settled = await sync_to_async(service_intake.settle, thread_sensitive=True)(
                request_pk,
                "awaiting_approval",
                {"status": "awaiting_approval", "call_id": str(call.pk)},
                call=call,
            )
            if settled:
                await self._escalate(request_pk, result)
            return
        await sync_to_async(service_intake.settle, thread_sensitive=True)(
            request_pk,
            "completed",
            {"status": "completed", "call_id": str(call.pk), "text": result.text},
            bot=self.bot,
            call=call,
        )

    async def _escalate(self, request_pk: str, result: TurnResult) -> None:
        """Send the approval to a verified super_admin-only Telegram destination
        (the same route and buttons as a restricted Telegram actor's), never to
        the service and never to a partner room. Only that click can approve."""
        from asgiref.sync import sync_to_async

        from django_ergo.bots import service_intake
        from django_ergo.plugins.telegram import approvals_stamp

        telegram = self.bot.plugin("telegram")
        call = result.call
        if telegram is None or call is None:
            return
        row = await sync_to_async(
            service_intake.verified_call_request, thread_sensitive=True
        )(self.bot, call)
        if row is None or str(row.pk) != request_pk:
            return
        integrity_ok, refusal = await sync_to_async(
            service_intake.check_live_request, thread_sensitive=True
        )(request_pk, self.bot)
        if not integrity_ok or refusal:
            return
        ids = [a.tool_use_id for a in result.approvals]
        stamp = approvals_stamp(ids)
        key = f"approval:{stamp}"
        if not await telegram._claim_delivery(call, key):  # noqa: SLF001
            return
        names = ", ".join(a.tool_name for a in result.approvals)
        previews = "\n\n".join(
            f"{a.tool_name} preview:\n{a.preview}"
            for a in result.approvals
            if a.preview
        )[:3000]
        admin_text = (
            f"Approval requested by service {row.issuer_id} on behalf of "
            f"{row.human_platform_id} ({row.human_role}), project {row.project_id}, "
            f"script {row.script_revision} (sha256 {row.script_sha256[:12]}…), "
            f"request {row.request_id}:\n"
            + (result.text + "\n\n" if result.text else "")
            + f"Approve {names}?"
            + (f"\n\n{previews}" if previews else "")
        )
        markup = {
            "inline_keyboard": [
                [
                    {"text": "Approve", "callback_data": f"ok:{call.id}:{stamp}"},
                    {"text": "Deny", "callback_data": f"no:{call.id}:{stamp}"},
                ]
            ]
        }
        try:
            prompt_chat_id, sent, failure = await telegram._send_escalation_prompt(  # noqa: SLF001
                admin_text, markup
            )
            if sent is not None:
                registered = await telegram._save_approval_prompt(  # noqa: SLF001
                    call,
                    {
                        "chat_id": prompt_chat_id,
                        "origin_chat_id": None,
                        "message_id": sent["message_id"],
                        "stamp": stamp,
                        "non_blocking": True,
                        "service_request": request_pk,
                    },
                )
            else:
                registered = await telegram._save_escalation_pending(  # noqa: SLF001
                    call,
                    {
                        "status": "undelivered",
                        "stamp": stamp,
                        "text": admin_text,
                        "origin_chat_id": None,
                        "reason": failure,
                        "attempts": 1,
                    },
                )
            if registered:
                await telegram._park_non_blocking_escalation(  # noqa: SLF001
                    result.session, call, result.approvals
                )
        except Exception:
            await telegram._settle_delivery(call, key, "uncertain")  # noqa: SLF001
            raise
        await telegram._settle_delivery(call, key, "sent")  # noqa: SLF001
        # Only while still parked and integrity-verified: a concurrent approval
        # or settlement wins.
        await sync_to_async(
            service_intake.record_escalation_status, thread_sensitive=True
        )(request_pk, call.pk, "sent" if sent is not None else "queued")
