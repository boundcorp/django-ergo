"""Isolated LiveKit Mode B voice bridge worker."""

import asyncio
import logging
import os
import uuid
from datetime import UTC, datetime

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ergonaut.settings")

import django

django.setup()

from asgiref.sync import sync_to_async  # noqa: E402
from django.conf import settings  # noqa: E402
from livekit import agents  # noqa: E402
from livekit.agents import AgentServer  # noqa: E402

from ergonaut.api.realtime_voice import bridge_state, claim_bridge, end_bridge_session  # noqa: E402
from ergonaut.realtime_voice_diagnostics import record_worker_lifecycle  # noqa: E402
from ergonaut.realtime_voice_text_bridge import text_voice_session  # noqa: E402

logger = logging.getLogger(__name__)
_job_claimed = False

# One prewarmed job process (each loads Django and Silero), not one per CPU.
server = AgentServer(num_idle_processes=1)


@server.rtc_session(agent_name=settings.REALTIME_VOICE_AGENT_NAME)
async def voice_session(ctx: agents.JobContext):
    global _job_claimed
    if _job_claimed or not getattr(settings, "REALTIME_VOICE_ENABLED", False):
        ctx.shutdown(reason="voice disabled or local one-job limit reached")
        return
    # The local test harness can also cap the whole bridge launch at one job.
    cap_file = os.environ.get("ERGO_VOICE_CALL_CAP_FILE")
    if cap_file:
        try:
            fd = os.open(cap_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError:
            ctx.shutdown(reason="one-shot call cap already used or unavailable")
            return
        os.close(fd)
        _job_claimed = True
    room = ctx.job.room.name
    prefix = settings.REALTIME_VOICE_ROOM_PREFIX
    if not prefix or not room.startswith(prefix):
        ctx.shutdown(reason="invalid room")
        return
    try:
        voice_id = str(uuid.UUID(room.removeprefix(prefix)))
    except ValueError:
        ctx.shutdown(reason="invalid room")
        return
    claim_id = uuid.uuid4().hex
    if not await sync_to_async(claim_bridge, thread_sensitive=True)(voice_id, claim_id):
        ctx.shutdown(reason="voice session not active, already claimed, or not allowed")
        return
    try:
        snapshot = await sync_to_async(bridge_state, thread_sensitive=True)(voice_id, include_briefing=False)
        await text_voice_session(ctx, voice_id, claim_id, snapshot)
    except BaseException as exc:
        failed_at = datetime.now(UTC)
        await sync_to_async(end_bridge_session, thread_sensitive=True)(voice_id, claim_id)
        try:
            await asyncio.wait_for(
                sync_to_async(record_worker_lifecycle, thread_sensitive=False)(
                    voice_id,
                    claim_id,
                    "bridge_exit",
                    reason="exception",
                    error_type=type(exc).__name__,
                    observed_at=failed_at,
                ),
                timeout=1,
            )
        except (Exception, asyncio.CancelledError):
            pass  # Diagnostic loss must not prevent the original initialization cleanup.
        ctx.shutdown(reason="voice initialization failed")
        raise


if __name__ == "__main__":
    from ergonaut import runtime_report

    runtime_report.start(["voice-bridge"], ready=True)
    agents.cli.run_app(server)
