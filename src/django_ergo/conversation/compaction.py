"""Token-based native-history compaction, preserving complete turns and tool findings.

``context_size`` compacts at 75% of the engine window and keeps the newest
25% verbatim. Legacy ``rolling``/``stream`` policies use the same rule;
``max_context_tokens`` still overrides the threshold. ``time`` and ``none``
retain their behavior. Messages are never deleted: summaries replace only
model context, and history tools can still read all stored messages.

Summaries use digest tool output and run in bounded chunks, carrying the
previous summary forward. Each request is a recorded structured call.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async
from django.utils import timezone
from pydantic import BaseModel
from pydantic import Field

from django_ergo.conversation.messages import OUTPUT_ACCEPTED
from django_ergo.conversation.renderer import ConversationRenderer

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable
    from datetime import datetime

    from django_ergo.conversation.engine import Engine
    from django_ergo.conversation.models import ConversationCompaction
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.structured import StructuredCallResult

    # Returns summary text, or a structured call result whose parsed value
    # has render() (see CompactionSummary).
    Summarizer = Callable[[str, str], Awaitable["str | StructuredCallResult"]]

log = logging.getLogger(__name__)

DEFAULT_CONFIG = {
    "time": {"idle_seconds": 3600, "keep_recent": 0},
    "context_size": {},
}
# Delegated turns cap rendered prompt history to 120,000 chars (~30k tokens),
# so default delegated compaction scales to that prompt window unless the
# session explicitly sets compact_at_tokens / max_context_tokens.
DELEGATE_COMPACTION_WINDOW_TOKENS = 30_000
DELEGATE_COMPACTION_MIN_FRESH_TURNS = 2


def estimate_message_tokens(message: dict) -> int:
    """Estimate tokens from JSON content, including tool calls and thinking."""
    content = {k: v for k, v in message.items() if k != "role"}
    return (len(json.dumps(content, ensure_ascii=False, default=str)) + 3) // 4


SUMMARY_SYSTEM = """\
You maintain a running summary of a conversation so it can continue without \
the full transcript. Given the previous summary (possibly empty) and the \
newer messages, write an updated summary that keeps:
- what the user wants and any decisions or constraints they gave
- facts, names, numbers, file paths and identifiers that may be needed later
- what was done (including what tools found) and what is still open

Tool results are shown truncated. Preserve their findings: paths, ids, numbers, \
errors and conclusions. Drop pleasantries and repetition. Write plain prose or \
short lists. Do not address the user."""


class CompactionSummary(BaseModel):
    """What a compaction call returns."""

    summary: str = Field(description="The running summary, in prose or short lists")
    decisions: list[str] = Field(
        default_factory=list, description="Decisions and constraints the user gave"
    )
    open_items: list[str] = Field(
        default_factory=list, description="Questions or work still open"
    )

    def render(self) -> str:
        parts = [self.summary.strip()]
        if self.decisions:
            parts.append("Decisions:\n" + "\n".join(f"- {d}" for d in self.decisions))
        if self.open_items:
            parts.append("Open:\n" + "\n".join(f"- {o}" for o in self.open_items))
        return "\n\n".join(p for p in parts if p)


@dataclass(frozen=True)
class CompactionDecision:
    reason: str
    keep_recent: int = 0
    keep_tokens: int | None = None


def compaction_config(
    session: ConversationSession, context_window: int = 200_000
) -> dict:
    """Return the session's compaction parameters merged over the mode defaults."""
    from django_ergo.conversation.models import normalize_compaction_mode

    defaults = DEFAULT_CONFIG.get(
        normalize_compaction_mode(session.compaction_mode), {}
    )
    config = {**defaults, **(session.compaction_config or {})}
    if normalize_compaction_mode(session.compaction_mode) == "context_size":
        if config.get("compact_at_tokens") is None:
            max_ctx = config.get("max_context_tokens")
            config["compact_at_tokens"] = (
                max_ctx if max_ctx is not None else int(context_window * 0.75)
            )
        if config.get("keep_tokens") is None:
            config["keep_tokens"] = int(context_window * 0.25)
    return config


def latest_compaction(session) -> ConversationCompaction | None:
    """Return the compaction engines should apply, or None.

    Sessions with compaction turned off always get full history.
    """
    from django_ergo.conversation.models import CompactionMode
    from django_ergo.conversation.models import ConversationSession

    if not isinstance(session, ConversationSession):
        return None
    if session.compaction_mode == CompactionMode.NONE:
        return None
    return session.compactions.order_by("-upto_sequence").first()


def render_summary_message(compaction: ConversationCompaction) -> str:
    return (
        "<conversation-summary>\n"
        f"Messages up to #{compaction.upto_sequence} of this conversation were "
        "compacted into this summary. The full messages are still stored and "
        "can be read with history tools.\n\n"
        f"{compaction.summary}\n"
        "</conversation-summary>"
    )


def apply_native_window(session, messages: list[dict]) -> list[dict]:
    """Trim engine context to the current turn when the session asks for it.

    With ``compaction_config["native_history"] == "turn"`` the engine only
    replays messages from the latest user turn onward (plus system
    messages). Earlier history reaches the model through a context builder
    and history tools instead; see ``conversation.window.WindowChat``.

    A user message that follows tool results (a steering message, or the next
    message after a stopped turn) continues that turn rather than starting one,
    so the model keeps the tool work it was in the middle of.
    """
    from django_ergo.conversation.models import ConversationSession

    if not isinstance(session, ConversationSession):
        return messages
    if (session.compaction_config or {}).get(
        "native_history"
    ) != "turn" and not getattr(session, "active_tag_scope", None):
        return messages
    system = [m for m in messages if m.get("role") == "system"]
    start = native_turn_start(messages) or 0
    return system + [m for m in messages[start:] if m.get("role") != "system"]


def native_turn_start(messages: list[dict], *, incoming: bool = False) -> int | None:
    """Index in ``messages`` where the per-turn native window starts.

    None when no message starts a turn (the whole history is the turn).
    With ``incoming``, a new user message is about to be added: the window
    starts there (``len(messages)``) unless it continues a turn left in the
    middle of tool work. Context builders use this to leave out what the
    engine already sends natively.
    """
    rest = [(i, m) for i, m in enumerate(messages) if m.get("role") != "system"]
    if incoming:
        rest.append((len(messages), {"role": "user", "content": [{"type": "text"}]}))
    starts = []
    continuing = False
    for k, (i, message) in enumerate(rest):
        if _is_turn_start(message):
            previous = rest[k - 1][1] if k else None
            continuing = previous is not None and (
                (_is_tool_results(previous) and not _answered(rest[:k])) or continuing
            )
            if not continuing:
                starts.append(i)
        elif message.get("role") != "user":
            continuing = False
    return starts[-1] if starts else None


def _answered(before: list[tuple[int, dict]]) -> bool:
    """True when the tool results just before a message include an accepted answer.

    The turn ended there: the answer's plain-text copy, which would otherwise
    sit between the results and the next message, isn't sent to the model.
    """
    for _, message in reversed(before):
        if not _is_tool_results(message):
            return False
        if message.get("role") == "tool":
            if message.get("content") == OUTPUT_ACCEPTED and not message.get(
                "is_error"
            ):
                return True
            continue
        if any(
            block.get("type") == "tool_result"
            and not block.get("is_error")
            and block.get("content") == OUTPUT_ACCEPTED
            for block in message.get("content") or []
        ):
            return True
    return False


def _is_tool_results(message: dict) -> bool:
    """True for tool results: an OpenAI tool message, or a Claude user message of them."""
    if message.get("role") == "tool":
        return True
    content = message.get("content")
    return (
        message.get("role") == "user"
        and isinstance(content, list)
        and any(block.get("type") == "tool_result" for block in content)
    )


def _message_rows(session: ConversationSession):
    return session.messages


def _is_turn_start(message: dict) -> bool:
    """True for a user message carrying text (not tool results)."""
    if message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return any(block.get("type") == "text" for block in content)
    return False


def _prompt_tokens(row) -> int:
    return sum(
        getattr(row, name, None) or 0
        for name in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        )
    )


def _decide_context_size(  # noqa: PLR0913
    session: ConversationSession,
    rows,
    *,
    context_window: int,
    delegated: bool,
    history_messages: int | None,
    current: ConversationCompaction | None,
) -> CompactionDecision | None:
    from django_ergo.conversation.engines.claude_api import claude_message_dict

    raw_config = session.compaction_config or {}
    explicit_token_limit = (
        raw_config.get("compact_at_tokens") is not None
        or raw_config.get("max_context_tokens") is not None
    )
    effective_window = (
        min(context_window, DELEGATE_COMPACTION_WINDOW_TOKENS)
        if delegated and not explicit_token_limit
        else context_window
    )
    config = compaction_config(session, effective_window)
    last = rows.filter(role="assistant").order_by("-sequence").first()

    total_tokens = 0
    row_count = 0
    for row in rows.prefetch_related("content_blocks").iterator(chunk_size=500):
        total_tokens += estimate_message_tokens(claude_message_dict(row))
        row_count += 1

    # Delegated usage can sum many internal agent requests, rather than the
    # size of the conversation prompt.  Estimate its rendered history instead.
    size = (
        total_tokens
        if delegated
        else max(
            _prompt_tokens(last)
            if last is not None
            and (current is None or last.created_at > current.created_at)
            else 0,
            total_tokens,
        )
    )
    if size >= config["compact_at_tokens"]:
        return CompactionDecision(
            reason=f"context reached {size} tokens",
            keep_tokens=config["keep_tokens"],
        )
    if delegated and not explicit_token_limit:
        default_msg_limit = max(int(history_messages or 40) * 2, 80)
        raw_msg_limit = config.get("compact_at_messages")
        msg_limit = (
            int(raw_msg_limit) if raw_msg_limit is not None else default_msg_limit
        )
        if msg_limit > 0 and row_count >= msg_limit:
            raw_keep_recent = config.get("keep_recent")
            keep_recent = (
                int(raw_keep_recent)
                if raw_keep_recent is not None
                else min(max(int(history_messages or 40) // 2, 10), 20)
            )
            return CompactionDecision(
                reason=f"delegated history reached {row_count} messages",
                keep_recent=keep_recent,
            )
    return None


async def decide_compaction(
    session: ConversationSession,
    *,
    now: datetime | None = None,
    context_window: int = 200_000,
    delegated: bool = False,
    history_messages: int | None = None,
) -> CompactionDecision | None:
    """Decide whether the session should be compacted before its next message."""
    from django_ergo.conversation.models import CompactionMode
    from django_ergo.conversation.models import normalize_compaction_mode

    mode = normalize_compaction_mode(session.compaction_mode)
    if mode == CompactionMode.NONE:
        return None
    config = compaction_config(session, context_window)
    current = await sync_to_async(latest_compaction)(session)
    rows = _message_rows(session).all()
    if current:
        rows = rows.filter(sequence__gt=current.upto_sequence)

    if mode == CompactionMode.TIME:
        last = await rows.order_by("-sequence").afirst()
        if last is None:
            return None
        idle = (now or timezone.now()) - last.created_at
        if idle > timedelta(seconds=config["idle_seconds"]):
            return CompactionDecision(
                reason=f"idle for {int(idle.total_seconds())}s",
                keep_recent=config["keep_recent"],
            )
        return None

    if mode == CompactionMode.CONTEXT_SIZE:
        # Require fresh turns after a delegated summary before summarizing again.
        if delegated and current:
            fresh = rows.filter(role="user", created_at__gt=current.created_at)
            if await fresh.acount() < DELEGATE_COMPACTION_MIN_FRESH_TURNS:
                return None
        return await sync_to_async(_decide_context_size)(
            session,
            rows,
            context_window=context_window,
            delegated=delegated,
            history_messages=history_messages,
            current=current,
        )

    msg = f"Unknown compaction mode: {mode}"
    raise ValueError(msg)


async def _resolve_compaction_engine(  # noqa: C901, PLR0912
    engine: Engine,
    session: ConversationSession,
    engine_factory=None,
    *,
    allow_public_factory: bool = False,
) -> Engine:
    from django_ergo.conversation.inference_policy import FIREWORKS
    from django_ergo.conversation.inference_policy import PolicyError
    from django_ergo.conversation.inference_policy import check_grant
    from django_ergo.conversation.runtime import EngineSpec
    from django_ergo.conversation.runtime import build_engine

    if engine_factory is not None and allow_public_factory:
        if getattr(engine, "engine_type", "") == FIREWORKS:
            msg = "Private turns cannot use a public compaction factory"
            raise PolicyError(msg)
        active = await sync_to_async(engine_factory, thread_sensitive=True)()
        if (
            getattr(active, "delegates_turn", False)
            or getattr(active, "engine_type", "") == FIREWORKS
        ):
            msg = "Public compaction requires a public non-delegated engine"
            raise PolicyError(msg)
        return active

    if getattr(engine, "delegates_turn", False):
        if engine_factory is not None:
            active = await sync_to_async(engine_factory, thread_sensitive=True)()
        elif fallback := getattr(engine, "fallback_spec", None):
            active = build_engine(EngineSpec(**fallback))
        else:
            msg = "Delegated compaction requires a non-delegated compaction engine"
            raise PolicyError(msg)
        if getattr(active, "delegates_turn", False):
            msg = "Compaction requires a non-delegated engine"
            raise PolicyError(msg)
        if getattr(active, "engine_type", "") == FIREWORKS:
            msg = "Delegated compaction cannot use a private engine"
            raise PolicyError(msg)
        return active

    active = (
        await sync_to_async(engine_factory, thread_sensitive=True)()
        if engine_factory
        else engine
    )
    private = getattr(active, "engine_type", "") == FIREWORKS
    if engine_factory is not None:
        if not private:
            msg = "Private compaction requires a private engine"
            raise PolicyError(msg)
        grant = check_grant(getattr(active, "grant", None), model_id=active.model)
        if (
            grant.bot != session.bot_name
            or grant.selector != grant.pool.name
            or grant.purpose != "compaction"
            or str(grant.session_id) != str(session.pk)
            or str(grant.user_id) != str(session.user_id)
        ):
            msg = "Private compaction requires its own session-bound grant"
            raise PolicyError(msg)
    elif private:
        msg = "Private compaction needs the bot runtime's private engine factory"
        raise PolicyError(msg)
    return active


def structured_summarizer(
    engine: Engine,
    session: ConversationSession,
    engine_factory=None,
    *,
    allow_public_factory: bool = False,
) -> Summarizer:
    """Summarize on the turn engine, or on ``engine_factory``'s engine.

    For non-delegated turns, a factory defaults to private-pool routing and
    requires a compaction grant for this session. Public factory routing must
    be explicitly enabled and cannot use private or delegated engines.

    For delegated turns (``engine.delegates_turn``), the delegate engine itself
    cannot serve model requests, so ``engine_factory`` (or ``engine.fallback_spec``)
    supplies a public, non-delegated ancillary engine for compaction.
    """

    async def summarize(previous_summary: str, transcript: str):
        from django_ergo.conversation.structured import StructuredCallSpec
        from django_ergo.conversation.structured import run_structured_call

        active = await _resolve_compaction_engine(
            engine, session, engine_factory, allow_public_factory=allow_public_factory
        )
        spec = StructuredCallSpec(
            kind="compaction",
            system_prompt=SUMMARY_SYSTEM,
            response_model=CompactionSummary,
            max_turns=3,
        )
        prompt = (
            f"Previous summary:\n{previous_summary or '(none)'}\n\n"
            f"Newer messages:\n{transcript}"
        )
        return await run_structured_call(
            spec,
            prompt,
            user=await sync_to_async(lambda: session.user)(),
            engine=active,
            metadata={
                "compacted_session": str(session.pk),
                "bot_name": session.bot_name,
            },
        )

    return summarize


async def compact_session(  # noqa: PLR0913
    session: ConversationSession,
    engine: Engine,
    *,
    keep_recent: int = 0,
    keep_tokens: int | None = None,
    reason: str = "manual",
    summarizer: Summarizer | None = None,
    engine_factory=None,
    allow_public_factory: bool = False,
) -> ConversationCompaction | None:
    """Fold older messages, retaining ``keep_tokens`` and complete turns.

    Explicit ``keep_recent`` remains available for manual library callers.

    Returns None when there is nothing to fold.
    """
    from django_ergo.conversation.models import ConversationCompaction
    from django_ergo.conversation.models import normalize_compaction_mode

    current = await sync_to_async(latest_compaction)(session)
    after = current.upto_sequence if current else None
    rows = await sync_to_async(engine.history_rows)(session, after)
    rows = [(row, message) for row, message in rows if message["role"] != "system"]

    target = max(len(rows) - keep_recent, 0)
    if keep_tokens is not None:
        target = len(rows)
        tokens = 0
        while target > 0 and tokens < keep_tokens:
            target -= 1
            tokens += estimate_message_tokens(rows[target][1])
    # Move the cut back to the nearest turn start so the kept tail opens on
    # a user message and no tool result is cut off from its call.
    boundary = target
    while 0 < boundary < len(rows) and not _is_turn_start(rows[boundary][1]):
        boundary -= 1
    if boundary <= 0:
        return None

    folded = rows[:boundary]
    renderer = ConversationRenderer(detail="digest")
    limit = max(1, min(100_000, int(engine.context_window * 0.4))) * 4
    chunks = renderer.render_chunks([message for _, message in folded], limit)
    summarize = summarizer or structured_summarizer(
        engine, session, engine_factory, allow_public_factory=allow_public_factory
    )
    summary = current.summary if current else ""
    call = None
    for chunk in chunks:
        outcome = await summarize(summary, chunk)
        if isinstance(outcome, str):
            summary = outcome.strip()
        else:
            call = outcome.call
            if not outcome.ok:
                log.warning(
                    "compaction of session %s failed: %s", session.pk, outcome.error
                )
                return None
            parsed = outcome.parsed
            summary = parsed.render() if hasattr(parsed, "render") else str(parsed)
        if not summary:
            log.warning(
                "compaction of session %s produced an empty summary", session.pk
            )
            return None

    return await ConversationCompaction.objects.acreate(
        session=session,
        mode=normalize_compaction_mode(session.compaction_mode),
        reason=reason[:255],
        from_sequence=folded[0][0].sequence,
        upto_sequence=folded[-1][0].sequence,
        message_count=len(folded),
        summary=summary,
        structured_call=call,
    )


async def maybe_compact(  # noqa: PLR0913
    session: ConversationSession,
    engine: Engine,
    *,
    now: datetime | None = None,
    summarizer: Summarizer | None = None,
    engine_factory=None,
    allow_public_factory: bool = False,
) -> ConversationCompaction | None:
    """Compact the session if its policy says so. Never raises.

    Called before each turn. A failed summary leaves the session uncompacted
    rather than blocking the turn.
    """
    from django_ergo.conversation.models import ConversationSession

    if not isinstance(session, ConversationSession):
        return None
    try:
        delegated = bool(getattr(engine, "delegates_turn", False))
        history_messages = (
            int(getattr(engine, "history_messages", 40) or 40) if delegated else None
        )
        decision = await decide_compaction(
            session,
            now=now,
            context_window=engine.context_window,
            delegated=delegated,
            history_messages=history_messages,
        )
        if decision is None:
            return None
        return await compact_session(
            session,
            engine,
            keep_recent=decision.keep_recent,
            keep_tokens=decision.keep_tokens,
            reason=decision.reason,
            summarizer=summarizer,
            engine_factory=engine_factory,
            allow_public_factory=allow_public_factory,
        )
    except Exception:
        log.exception("compaction failed for session %s", session.pk)
        return None
