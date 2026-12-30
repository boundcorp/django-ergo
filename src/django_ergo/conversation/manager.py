"""Session manager — orchestrates engine lifecycle."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.runtime import EngineSpec
from django_ergo.conversation.runtime import build_engine

if TYPE_CHECKING:
    from uuid import UUID

    from django_ergo.conversation.engine import Engine
    from django_ergo.models import Workflow


class SessionManager:
    def __init__(self):
        self._active_engines: dict[UUID, Engine] = {}

    async def create_session(  # noqa: PLR0913
        self,
        user,
        workflow: Workflow | None,
        engine_type: str,
        transport_type: str,
        metadata: dict | None = None,
        compaction_mode: str = "none",
        compaction_config: dict | None = None,
        system_prompt: str = "",
    ) -> ConversationSession:
        session = await ConversationSession.objects.acreate(
            user=user,
            workflow=workflow,
            engine_type=engine_type,
            transport_type=transport_type,
            status="active",
            metadata=metadata or {},
            compaction_mode=compaction_mode,
            compaction_config=compaction_config or {},
            system_prompt=system_prompt,
        )
        engine = self._build_engine(session)
        session.session_id = await engine.start_session(session)
        await session.asave(update_fields=["session_id", "updated_at"])
        self._active_engines[session.id] = engine
        return session

    async def get_engine(self, session: ConversationSession) -> Engine:
        if session.id in self._active_engines:
            return self._active_engines[session.id]
        engine = self._build_engine(session)
        await engine.resume_session(session)
        self._active_engines[session.id] = engine
        return engine

    async def close_session(self, session: ConversationSession) -> None:
        await session.arefresh_from_db(fields=["is_permanent"])
        session.require_closable()
        if engine := self._active_engines.pop(session.id, None):
            await engine.close_session(session)
        session.status = "completed"
        await session.asave(update_fields=["status", "updated_at"])

    def _build_engine(self, session: ConversationSession) -> Engine:
        return build_engine(
            EngineSpec(
                engine_type=session.engine_type,
                transport_type=session.transport_type,
                config=session.metadata,
            )
        )
