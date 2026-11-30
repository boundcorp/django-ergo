"""Opt-in adapter onto the existing Ergonaut/legacy conversation runtime.

It reuses ``ConversationSession`` and ``run_conversation_turn``; it does not
add a second LLM runtime. It needs the legacy ``django_ergo`` app installed
(pgvector and PostgreSQL), so it is imported only when a host registers it,
never by the embed core. Nothing here changes how existing Ergonaut paths run.

    class Host(EmbedHost):
        def engines(self):
            return {"openai": api_engine(
                engine_type="openai",
                config=lambda request: {"api_key": my_secret_store("openai")},
                user=lambda request: User.objects.get(pk=request.owner),
            )}

Credentials come from ``config`` at call time and live only in the engine
object. The session is created with empty metadata (``SessionManager`` would
persist the engine config there), and only the session id is kept, in
``runtime_ref``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from asgiref.sync import async_to_sync

from django_ergo.embed.host import EngineUnavailable
from django_ergo.embed.host import TurnControl
from django_ergo.embed.host import TurnRequest
from django_ergo.embed.host import TurnResult

if TYPE_CHECKING:
    from collections.abc import Callable

API_ENGINES = {"claude", "openai", "google", "fireworks"}


def api_engine(
    *,
    engine_type: str,
    config: Callable[[TurnRequest], dict | None],
    user: Callable[[TurnRequest], object],
    system_prompt: str = "",
    extra_tools: Callable[[TurnRequest], list] | None = None,
):
    if engine_type not in API_ENGINES:
        msg = f"engine_type {engine_type!r} is not an allowed API engine"
        raise ValueError(msg)

    def run(request: TurnRequest, control: TurnControl) -> TurnResult:
        engine_config = config(request)
        if not engine_config:  # fail closed: no credential, no fallback
            raise EngineUnavailable
        return async_to_sync(_run)(request, control, engine_config)

    async def _run(request, control, engine_config):
        from django_ergo.conversation.models import ConversationSession
        from django_ergo.conversation.runner import PendingApproval
        from django_ergo.conversation.runner import run_conversation_turn
        from django_ergo.conversation.runtime import EngineSpec
        from django_ergo.conversation.runtime import build_engine

        engine = build_engine(
            EngineSpec(
                engine_type=engine_type, transport_type="api", config=engine_config
            )
        )
        session = None
        if request.runtime_ref:
            session = await ConversationSession.objects.filter(
                pk=request.runtime_ref
            ).afirst()
        if session is None:
            owner = await _call(user, request)
            session = await ConversationSession.objects.acreate(
                user=owner,
                engine_type=engine_type,
                transport_type="api",
                status="active",
                metadata={},
                system_prompt=system_prompt,
            )
            session.session_id = await engine.start_session(session)
            await session.asave()
        else:
            await engine.resume_session(session)
        tools = await _call(extra_tools, request) if extra_tools else None
        parts: list[str] = []
        async for event in run_conversation_turn(
            engine, session, request.message, extra_tools=tools
        ):
            if isinstance(event, PendingApproval):
                continue  # approvals are not part of the embed contract yet
            if event.text:
                parts.append(event.text)
            if await _call(control.should_stop):
                break
        return TurnResult(text="".join(parts), runtime_ref=str(session.id))

    return run


async def _call(fn, *args):
    from asgiref.sync import sync_to_async

    return await sync_to_async(fn)(*args)
