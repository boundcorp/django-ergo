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
object. ``config`` must return an explicit non-empty ``api_key`` and only keys
from ``ALLOWED_CONFIG``; anything else (a missing key, ``api_key_env``, pool
selectors, unknown keys) fails closed with ``EngineUnavailable`` before an
engine is built, so a provider SDK never falls back to the process environment
or a host-wide selector. The session is created with metadata naming only the
embed conversation (``SessionManager`` would persist the engine config), and
only the session id is kept, in ``runtime_ref``. A session is reused only if it
belongs to the resolved host user, this engine and transport, and this embed
conversation; anything else fails the turn.

Approvals are not supported: a turn that needs one fails with
``approval_required``; nothing is auto-approved.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from asgiref.sync import async_to_sync

from django_ergo.embed.host import EngineFailure
from django_ergo.embed.host import EngineUnavailable
from django_ergo.embed.host import TurnControl
from django_ergo.embed.host import TurnRequest
from django_ergo.embed.host import TurnResult

if TYPE_CHECKING:
    from collections.abc import Callable

# Providers whose engine takes an explicit ``api_key`` from config. Fireworks
# is excluded: its engine reads only the process environment (private pools).
API_ENGINES = {"claude", "openai", "google"}
ALLOWED_CONFIG = {
    "api_key",
    "model",
    "base_url",
    "max_tokens",
    "temperature",
    "context_window",
    "timeout",
    "reasoning_effort",
    "stream",
}


def explicit_config(raw) -> dict:
    """Return a vetted copy of host config, or raise ``EngineUnavailable``."""
    if not isinstance(raw, dict) or not raw:
        raise EngineUnavailable
    key = raw.get("api_key")
    if not isinstance(key, str) or not key.strip():
        raise EngineUnavailable
    if set(raw) - ALLOWED_CONFIG:
        raise EngineUnavailable
    return dict(raw)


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
        engine_config = explicit_config(config(request))
        return async_to_sync(_run)(request, control, engine_config)

    async def _run(request, control, engine_config):
        from django_ergo.conversation.models import ConversationSession
        from django_ergo.conversation.runner import PendingApproval
        from django_ergo.conversation.runner import run_conversation_turn
        from django_ergo.conversation.runtime import EngineSpec
        from django_ergo.conversation.runtime import build_engine

        owner = await _call(user, request)
        if owner is None or getattr(owner, "pk", None) is None:
            raise EngineUnavailable
        session = None
        if request.runtime_ref:
            session = await _owned_session(
                ConversationSession, request, owner, engine_type
            )
        engine = build_engine(
            EngineSpec(
                engine_type=engine_type, transport_type="api", config=engine_config
            )
        )
        if getattr(engine, "api_key", None) != engine_config["api_key"]:
            raise EngineUnavailable  # the engine chose its own credential
        if session is None:
            session = await ConversationSession.objects.acreate(
                user=owner,
                engine_type=engine_type,
                transport_type="api",
                status="active",
                metadata={"embed_conversation_id": request.conversation_id},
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
                # Never auto-approve and never report a truncated turn as done.
                raise EngineFailure("approval_required")
            if event.text:
                parts.append(event.text)
            if await _call(control.should_stop):
                break
        return TurnResult(text="".join(parts), runtime_ref=str(session.id))

    return run


async def _owned_session(model, request, owner, engine_type):
    """The persisted session, only if it is provably this conversation's."""
    try:
        pk = uuid.UUID(str(request.runtime_ref))
    except ValueError:
        raise EngineUnavailable from None
    session = await model.objects.filter(pk=pk).afirst()
    if (
        session is None
        or session.user_id != owner.pk
        or session.engine_type != engine_type
        or session.transport_type != "api"
        or (session.metadata or {}).get("embed_conversation_id")
        != request.conversation_id
    ):
        raise EngineUnavailable
    return session


async def _call(fn, *args):
    from asgiref.sync import sync_to_async

    return await sync_to_async(fn)(*args)
