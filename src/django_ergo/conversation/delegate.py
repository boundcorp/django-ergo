"""Delegated turns: an external agent (agy) runs the whole turn.

``run_structured_call`` hands a turn here instead of to its own tool loop
when the engine says ``delegates_turn`` (``engines.agy_delegate``). Then:

1. **Guards** refuse the turn before agy starts: the owner must be the
   chat's only human participant (``owner_only_refusal``; Ergo bots may
   start the thread), and the ``antigravity`` usage account must be fresh,
   healthy and not nearly spent (``quota_refusal``).
2. **The bridge** serves the bot's own tools to agy's MCP relay over a
   private Unix socket. Each call goes through the same dispatch as a normal
   turn. A tool that needs approval runs only if its toolkit's automatic
   review allows it; otherwise the delegate stops and the owner can approve
   the exact persisted call before a fresh delegate continues the turn.
3. **agy's final reply** ends the turn: ideally through the bot's output tool
   (``send_reply``) over MCP, else agy's final text as a plain reply.

agy's interim events are kept as short step records on the call. Nothing
agy produced is fed back into an Ergo model loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import math
import secrets
import time
import uuid
from typing import TYPE_CHECKING
from typing import Any

from asgiref.sync import sync_to_async

from django_ergo.conversation.engine import session_system_prompt
from django_ergo.conversation.structured import soft_budget_threshold
from django_ergo.conversation.structured import soft_budget_warning
from django_ergo.conversation.thread_state import build_timeout_summary
from django_ergo.conversation.thread_state import render_thread_state
from django_ergo.conversation.tool_dispatch import collect_toolkit_schemas

if TYPE_CHECKING:
    from collections.abc import Callable

    from django_ergo.conversation.models import ConversationSession

log = logging.getLogger(__name__)

AGY_ACCOUNT = "antigravity"  # bots.usage_sync.AGY_ACCOUNT, shared with agy workers
APPROVAL_REFUSED = (
    "{name} needs the user's approval, which a turn run by agy cannot ask "
    "for. It was not run. Tell the user what you wanted to do, so they can "
    "do it or ask again in a normal chat."
)
TOOL_LIMIT = "Not run: this turn reached its limit of {limit} tool calls."
HISTORY_MAX_CHARS = 120_000
RULES_MAX_CHARS = 160_000
DEFAULT_WALL_CLOCK_WARNING_RATIO = 0.8


def wall_clock_warning_threshold(
    timeout_seconds: float | None,
    ratio: float = DEFAULT_WALL_CLOCK_WARNING_RATIO,
) -> float | None:
    """Return the elapsed-seconds threshold for the wall-clock wrap-up warning."""
    if (
        timeout_seconds is None
        or ratio is None
        or isinstance(timeout_seconds, bool)
        or isinstance(ratio, bool)
    ):
        return None
    try:
        timeout_f = float(timeout_seconds)
        ratio_f = float(ratio)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(timeout_f) and math.isfinite(ratio_f)):
        return None
    if timeout_f <= 0.0 or not (0.0 < ratio_f < 1.0):
        return None
    return timeout_f * ratio_f


def wall_clock_warning(elapsed_seconds: float, timeout_seconds: float) -> str:
    """One-time wrap-up notice injected when elapsed turn time hits the warning threshold."""
    elapsed_i = max(0, round(elapsed_seconds))
    total_i = max(1, round(timeout_seconds))
    remaining_i = max(0, total_i - elapsed_i)
    return (
        f"Wall-clock time warning: {elapsed_i}s / {total_i}s elapsed "
        f"({remaining_i}s remaining before hard timeout). "
        "Stop exploratory reads now, launch or confirm workers or arm a wake "
        "if needed, save a concise status summary, and end your turn cleanly "
        "before the hard kill."
    )


# Turn/call metadata keys that carry external or untrusted actor envelopes.
DELEGATE_FORBIDDEN_ENVELOPE_KEYS = (
    "telegram_actor",
    "telegram_reply_target",
    "service_actor",
    "untrusted_envelope",
)


class DelegatePreStartFallback(Exception):  # noqa: N818
    """Raised ONLY before agy starts (0 tool calls, no init) when fallback=engine."""

    def __init__(self, *, reason: str, stage: str, fallback_spec: dict):
        super().__init__(reason)
        self.reason = reason
        self.stage = stage
        self.fallback_spec = fallback_spec


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------


def owner_matches(user, owner: str) -> bool:
    if user is None or not owner:
        return False
    names = {user.get_username(), getattr(user, "email", "") or ""}
    return owner in names


def _non_bot_attachment_refusal(
    non_bot_attachments: list,
    own_ref: str,
    attributed_user_sequences: list[int],
) -> tuple[str, bool]:
    """Verify every non-bot attachment is a sealed owner upload or bound to an attributed user turn."""
    from django_ergo.conversation.attachments import UPLOAD_ATTRIBUTION_KEY
    from django_ergo.conversation.attachments import verified_upload_user_id
    from django_ergo.conversation.models import AttachmentSource

    attributed_sequence_set = set(attributed_user_sequences)
    for attachment in non_bot_attachments:
        meta = attachment.metadata if isinstance(attachment.metadata, dict) else {}
        verified_uploader = verified_upload_user_id(attachment)
        if attachment.source == AttachmentSource.UPLOAD:
            if verified_uploader != own_ref:
                return (
                    "this chat contains user content with unverified authorship",
                    True,
                )
            continue
        if (
            attachment.message_sequence is None
            or attachment.message_sequence not in attributed_sequence_set
        ):
            return "this chat contains user content with unverified authorship", True
        if (
            UPLOAD_ATTRIBUTION_KEY in meta or "uploaded_as" in meta
        ) and verified_uploader != own_ref:
            return "this chat contains user content with unverified authorship", True
    return "", False


def owner_only_decision(  # noqa: C901, PLR0911, PLR0912
    session: ConversationSession, owner: str, *, bot_owner_only=None
) -> tuple[str, bool]:
    """Return ``(refusal_reason, fallback_allowed)`` for running ``session`` on agy.

    Hard owner/account violations (wrong chat owner, another Django user,
    missing owner, unknown participant kind) are checked FIRST and always return
    ``fallback_allowed=False`` so they can never silently fall back via
    ``privacy_origin``, legacy content, or quota checks. Legacy/mixed provenance
    (unattributed user content/attachments, privacy origin, historical Telegram
    messages, or private/unknown/non-owner-only bot messages) returns
    ``fallback_allowed=True`` so ``fallback: engine`` can preserve existing
    sessions on their original engine without sending their history to Google.

    ``bot_owner_only`` is an optional ``(bot_name, owner) -> bool`` predicate
    injected by the bots layer so ``conversation`` never imports upward. When
    omitted, messages authored by other bots fail closed as unverified.
    """
    if not owner:
        return "the bot's delegate config names no owner", False
    if not owner_matches(session.user, owner):
        return "this chat doesn't belong to the subscription holder", False
    from django.db.models import Q

    # Phase 1: check EVERY user message for hard participant violations FIRST,
    # before returning any fallback-eligible legacy/privacy reason.
    own_ref = str(session.user_id)
    verified_bots = set()
    legacy_fallback_reason = ""
    attributed_user_sequences: list[int] = []
    for sequence, author in session.messages.filter(role="user").values_list(
        "sequence", "author"
    ):
        author = author or {}  # noqa: PLW2901
        kind = author.get("kind")
        if not author or kind is None:
            continue
        if kind == "system":
            attributed_user_sequences.append(sequence)
            continue
        if kind == "django_user":
            if str(author.get("ref")) == own_ref:
                attributed_user_sequences.append(sequence)
                continue
            return "this chat has another participant (django_user)", False
        if kind == "bot":
            name = str(author.get("ref") or "")
            if name and (name == session.bot_name or name in verified_bots):
                attributed_user_sequences.append(sequence)
                continue
            if not name or not callable(bot_owner_only):
                legacy_fallback_reason = (
                    legacy_fallback_reason
                    or "this chat contains content from an unverified bot"
                )
                continue
            if not bot_owner_only(name, owner):
                legacy_fallback_reason = (
                    legacy_fallback_reason
                    or "this chat contains content from a private or non-owner-only bot"
                )
                continue
            verified_bots.add(name)
            attributed_user_sequences.append(sequence)
            continue
        if kind == "telegram_user":
            legacy_fallback_reason = (
                legacy_fallback_reason
                or "this chat has another participant (telegram_user)"
            )
            continue
        return f"this chat has another participant ({kind or 'unknown'})", False

    from django_ergo.conversation.attachments import verified_upload_user_id
    from django_ergo.conversation.models import AttachmentSource

    non_bot_attachments = list(session.attachments.exclude(source=AttachmentSource.BOT))
    if any(
        (uploader := verified_upload_user_id(attachment)) is not None
        and uploader != own_ref
        for attachment in non_bot_attachments
    ):
        return "this chat has another participant (django_user)", False

    # Phase 2: fallback-eligible legacy/privacy provenance checks.
    if (session.metadata or {}).get("privacy_origin"):
        return "this chat has a private origin", True
    if session.attachments.filter(private_export__isnull=False).exists():
        return "this chat has a private origin", True

    from django_ergo.conversation.models import StructuredCallStatus

    envelope_q = Q()
    for key in DELEGATE_FORBIDDEN_ENVELOPE_KEYS:
        envelope_q |= Q(metadata__has_key=key)
    # Pre-start policy refusals never ran a model or wrote session messages, so
    # they must not permanently wedge subsequent clean turns on the session.
    never_ran_refused = Q(
        status=StructuredCallStatus.FAILED,
        error_category__in=("policy", "policy_refused"),
        first_sequence__isnull=True,
        last_sequence__isnull=True,
    )
    if session.structured_calls.filter(envelope_q).exclude(never_ran_refused).exists():
        return "this chat contains a Telegram or external-service turn", True

    if legacy_fallback_reason:
        return legacy_fallback_reason, True

    unattributed = session.messages.filter(role="user").filter(
        Q(author={}) | Q(author__isnull=True) | Q(author__kind__isnull=True)
    )
    if (
        unattributed.filter(content_blocks__isnull=False)
        .exclude(content_blocks__block_type="tool_result")
        .exists()
    ):
        return "this chat contains user content with unverified authorship", True

    return _non_bot_attachment_refusal(
        non_bot_attachments, own_ref, attributed_user_sequences
    )


def owner_only_refusal(
    session: ConversationSession, owner: str, *, bot_owner_only=None
) -> str:
    """Why this chat may not run on the owner's agy subscription; "" when it may."""
    reason, _ = owner_only_decision(session, owner, bot_owner_only=bot_owner_only)
    return reason


def quota_refusal(targets: list[str], *, now: float | None = None) -> str:  # noqa: PLR0911
    """Why the ``antigravity`` account can't take a turn now; "" when it can.

    agy workers and delegated turns draw from the same Gemini quota, so this
    reads the account the usage sync keeps for both (bots.usage_sync)."""
    from django_ergo.conversation.models import ProviderUsage
    from django_ergo.conversation.models import UsageSync
    from django_ergo.settings import api_settings

    now = time.time() if now is None else now
    max_age = float(getattr(api_settings, "AGY_DELEGATE_USAGE_MAX_AGE_SECONDS", 900))
    halt_at = float(getattr(api_settings, "AGY_DELEGATE_HALT_USED_PERCENT", 90))
    sync = UsageSync.objects.filter(pk=1).first()
    account = ((sync.accounts if sync else None) or {}).get(AGY_ACCOUNT)
    if not targets:
        return "no antigravity provider is configured"
    if not account:
        return "agy's usage hasn't been read yet"
    if account.get("halted"):
        return "agy usage polling is halted"
    if account.get("error"):
        return f"agy usage: {account['error']}"[:300]
    if now - float(account.get("fetched_at") or 0) > max_age:
        return "agy's usage reading is stale"
    for row in ProviderUsage.objects.filter(provider__in=targets):
        for name, window in (row.windows or {}).items():
            used = (window or {}).get("used")
            if used is not None and float(used) >= halt_at:
                return f"the Gemini {name} window is {float(used):.0f}% used"
    return ""


# ---------------------------------------------------------------------------
# Context for agy
# ---------------------------------------------------------------------------


def _block_text(block: Any, *, include_results: bool = False) -> str:  # noqa: PLR0911
    if isinstance(block, str):
        return block
    if not isinstance(block, dict):
        return ""
    kind = block.get("type")
    if kind == "text":
        return str(block.get("text") or "")
    if kind == "tool_use":
        args = (
            f" {json.dumps(block.get('input'), default=str)[:4000]}"
            if include_results
            else ""
        )
        return f"[used tool {block.get('name')}{args}]"
    if kind == "tool_result" and include_results:
        return f"[tool result: {str(block.get('content') or '')[:4000]}]"
    if kind in ("image", "document", "file"):
        return f"[{kind} attachment]"
    return ""  # other block types have no textual representation


def _is_summary_message(message: dict) -> bool:
    content = message.get("content")
    if isinstance(content, str):
        return content.lstrip().startswith("<conversation-summary>")
    if isinstance(content, list):
        return any(
            isinstance(block, dict)
            and block.get("type") == "text"
            and str(block.get("text") or "")
            .lstrip()
            .startswith("<conversation-summary>")
            for block in content
        )
    return False


def _truncate_history(lines: list[str], *, leading_summary_rendered: bool) -> str:
    history = "\n\n".join(lines)
    if len(history) <= HISTORY_MAX_CHARS:
        return history
    min_summary_and_tail = 2
    if leading_summary_rendered and len(lines) >= min_summary_and_tail:
        summary_block = lines[0]
        tail_text = "\n\n".join(lines[1:])
        sep_marker = "\n\n[Earlier conversation truncated]\n\n"
        tail_budget = HISTORY_MAX_CHARS - len(summary_block) - len(sep_marker)
        if tail_budget > 0:
            return summary_block + sep_marker + tail_text[-tail_budget:]
        if len(sep_marker) + 20 < HISTORY_MAX_CHARS:
            summary_budget = max(20, (HISTORY_MAX_CHARS - len(sep_marker)) // 2)
            clipped_summary = summary_block[:summary_budget].rstrip()
            rem = HISTORY_MAX_CHARS - len(clipped_summary) - len(sep_marker)
            return clipped_summary + sep_marker + tail_text[-rem:]
    marker = "[Earlier conversation truncated]\n\n"
    return marker + history[-(HISTORY_MAX_CHARS - len(marker)) :]


def render_history(
    messages: list[dict], keep: int, *, include_results: bool = False
) -> str:
    """The newest messages, capped by both count and rendered character size.

    Preserves a leading ``<conversation-summary>`` message so long
    post-compaction tool chains never slice the compacted summary off.
    """
    if keep <= 0 or not messages:
        return ""
    if len(messages) > keep and _is_summary_message(messages[0]):
        selected = (
            [messages[0], *messages[-(keep - 1) :]]
            if keep > 1
            else ([messages[0], messages[-1]] if len(messages) > 1 else [messages[0]])
        )
    else:
        selected = messages[-keep:]
    has_leading_summary = bool(selected) and _is_summary_message(selected[0])
    lines = []
    leading_summary_rendered = False
    for idx, message in enumerate(selected):
        content = message.get("content")
        blocks = content if isinstance(content, list) else [content]
        text = "\n".join(
            t
            for block in blocks
            if (t := _block_text(block, include_results=include_results))
        ).strip()
        if text:
            if idx == 0 and has_leading_summary:
                leading_summary_rendered = True
            lines.append(f"{message.get('role', 'user')}: {text}")
    return _truncate_history(lines, leading_summary_rendered=leading_summary_rendered)


def build_prompt(history: str, tool_name: str | None, *, thread_state: str = "") -> str:
    finish = (
        f"Finish by calling the {tool_name} tool from the ergo MCP server "
        "exactly once with your reply."
        if tool_name
        else "Finish with your reply as plain text."
    )
    state_block = f"\n\n{thread_state}" if thread_state else ""
    return (
        "You are answering the latest message of this chat as the bot the "
        "workspace rules describe. Use only the tools of the ergo MCP server.\n"
        f"{finish}{state_block}\n\n<conversation>\n{history}\n</conversation>"
    )


# ---------------------------------------------------------------------------
# The bridge: agy's MCP calls run the bot's own tools
# ---------------------------------------------------------------------------


class DelegateToolBridge:
    """Answers the relay's ``tools/list`` and ``tools/call`` for one turn."""

    def __init__(  # noqa: PLR0913
        self,
        run,
        *,
        max_calls: int,
        previous_calls: int = 0,
        warning_sent: bool = False,
        timeout_seconds: float | None = None,
        wall_clock_warning_ratio: float = DEFAULT_WALL_CLOCK_WARNING_RATIO,
        wall_clock_warning_sent: bool = False,
        started_monotonic: float | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.run = run
        self.max_calls = max_calls
        self.previous_calls = previous_calls
        self.total_budget = previous_calls + max_calls
        self.warning_sent = warning_sent
        self.timeout_seconds = timeout_seconds
        self.wall_clock_warning_ratio = wall_clock_warning_ratio
        self.wall_clock_warning_sent = wall_clock_warning_sent
        self._clock = clock
        self.started_monotonic = (
            self._now() if started_monotonic is None else float(started_monotonic)
        )
        self.calls = 0
        self.steps: list[dict] = []
        self.token = secrets.token_urlsafe(32)
        self.pending = None
        self.pending_revision = ""
        self.blocked = False
        self.steered = False
        self.lock = asyncio.Lock()
        self.active_connections: set[asyncio.Task] = set()

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    def _maybe_budget_warning(self, name: str, outcome: str) -> str:
        output_tool = getattr(getattr(self.run, "spec", None), "output_tool_name", None)
        if (
            self.warning_sent
            or name == output_tool
            or outcome in {"limit", "approval_pending", "revoked"}
        ):
            return ""
        threshold = soft_budget_threshold(self.total_budget)
        if threshold is None:
            return ""
        total_calls = self.previous_calls + self.calls
        remaining = self.total_budget - total_calls
        if total_calls >= threshold and remaining > 0:
            self.warning_sent = True
            return soft_budget_warning(remaining)
        return ""

    def _maybe_wall_clock_warning(self, name: str, outcome: str) -> str:
        output_tool = getattr(getattr(self.run, "spec", None), "output_tool_name", None)
        if (
            self.wall_clock_warning_sent
            or name == output_tool
            or outcome in {"limit", "approval_pending", "revoked"}
        ):
            return ""
        threshold = wall_clock_warning_threshold(
            self.timeout_seconds, self.wall_clock_warning_ratio
        )
        if threshold is None:
            return ""
        elapsed = max(0.0, self._now() - self.started_monotonic)
        if elapsed >= threshold:
            self.wall_clock_warning_sent = True
            return wall_clock_warning(elapsed, float(self.timeout_seconds))
        return ""

    def list_tools(self) -> dict:
        schemas = collect_toolkit_schemas(self.run.toolkits, self.run.adapter)
        tools = [
            {
                "name": schema["name"],
                "description": schema.get("description") or "",
                "inputSchema": schema.get("input_schema")
                or {"type": "object", "properties": {}},
            }
            for schema in schemas
        ]
        return {"tools": tools}

    async def call_tool(self, params: dict) -> dict:
        async with self.lock:
            return await self._call_tool(params)

    async def _call_tool(self, params: dict) -> dict:
        from django_ergo.conversation.tool_dispatch import find_toolkit

        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return _tool_result("Arguments must be an object.", is_error=True)
        if self.pending is not None or self.blocked:
            return _tool_result(
                "The turn is waiting for approval; no further tools can run.",
                is_error=True,
            )
        signature = hashlib.sha256(
            json.dumps([name, args], sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        tool_id = f"agy_{uuid.uuid4().hex}"
        toolkit = find_toolkit(self.run.toolkits, name)
        repeat_safe = getattr(toolkit, "repeat_safe", None)
        safe_to_repeat = bool(
            callable(repeat_safe)
            and repeat_safe(name) is True
            and not self.run.needs_approval(name)
        )
        if not safe_to_repeat and any(
            receipt.get("signature") == signature
            for receipt in (self.run.call.metadata or {})
            .get("tool_invocations", {})
            .values()
            if isinstance(receipt, dict)
        ):
            return _tool_result(
                "This tool call already started in this turn; it will not be replayed.",
                is_error=True,
            )
        started = time.monotonic()
        result, is_error, outcome = await self._dispatch(name, args, tool_id)
        if (
            outcome in {"ran", "auto_approved"}
            and name != self.run.spec.output_tool_name
        ):
            from django_ergo.conversation.engine import SeededToolCall

            await self.run.transcript.append_tool_exchange(
                [SeededToolCall(tool_id, name, args, result, is_error)]
            )
        self.steps.append(
            {
                "tool": name,
                "outcome": outcome,
                "is_error": is_error,
                "seconds": round(time.monotonic() - started, 3),
            }
        )
        notices = [
            n
            for n in (
                self._maybe_budget_warning(name, outcome),
                self._maybe_wall_clock_warning(name, outcome),
            )
            if n
        ]
        return _tool_result(result, is_error=is_error, notices=notices)

    async def _dispatch(self, name: str, args: dict, tool_id: str):  # noqa: C901, PLR0911
        from django_ergo.conversation.structured import _REVOKED

        run = self.run
        if self.calls >= self.max_calls:
            return TOOL_LIMIT.format(limit=self.total_budget), True, "limit"
        self.calls += 1
        if run.needs_approval(name):
            # Only the toolkit's own automatic review can let it through without
            # pausing; policy denials stop immediately; anything else pauses for
            # the authenticated owner.
            if run.allow_approvals:
                verdict = await run.autoapprove(name, args, tool_id)
                decision = getattr(verdict, "decision", None)
                if verdict is True or decision == "allow":
                    result, is_error = await run.run_tool(
                        name,
                        args,
                        tool_id,
                        fence=run.fence,
                        automatically_approved=True,
                        force_once=True,
                    )
                    if result is _REVOKED:
                        self.blocked = True
                        return "Not run: the request changed.", True, "revoked"
                    return result, is_error, "auto_approved"
                if decision == "deny":
                    reason = getattr(verdict, "reason", "")
                    detail = f": {reason}" if reason else ""
                    return f"{name} denied by policy{detail}", True, "policy_denied"
            if run.allow_approvals and run.review_signal is None:
                from django_ergo.conversation.runner import PendingApproval
                from django_ergo.conversation.toolkit import tool_revision_for

                revision = tool_revision_for(run.toolkits, name)
                if not revision:
                    return (
                        "The tool revision could not be verified; the tool was not executed.",
                        True,
                        "revision_error",
                    )
                preview = await run.approval_preview(name, args)
                if preview and preview.is_error:
                    return (
                        "The approval preview failed; the tool was not executed.",
                        True,
                        "preview_error",
                    )
                self.pending = PendingApproval(
                    tool_id,
                    name,
                    args,
                    preview.text if preview else "",
                    preview.is_error if preview else False,
                )
                self.pending_revision = revision
                return (
                    "The turn is paused for the user's approval.",
                    True,
                    "approval_pending",
                )
            if run.review_signal is not None:
                self.blocked = True
            return APPROVAL_REFUSED.format(name=name), True, "approval_refused"
        result, is_error = await run.run_tool(
            name,
            args,
            tool_id,
            fence=run.fence,
            force_once=run.submit is None or name != run.spec.output_tool_name,
        )
        if result is _REVOKED:
            self.blocked = True
            return "Not run: the request changed.", True, "revoked"
        return result, is_error, "ran"

    async def handle(self, request: dict) -> dict:
        if not hmac.compare_digest(str(request.get("token") or ""), self.token):
            return {"error": "Refused: wrong token"}
        method = request.get("method")
        if method == "tools/list":
            return {"result": self.list_tools()}
        if method == "tools/call":
            return {"result": await self.call_tool(request.get("params") or {})}
        return {"error": f"Unknown method {method}"}

    async def serve(self, socket_path: str):
        async def on_connect(reader, writer):
            task = asyncio.current_task()
            self.active_connections.add(task)
            try:
                try:
                    line = await asyncio.wait_for(reader.readline(), timeout=10)
                    try:
                        request = json.loads(line)
                    except ValueError:
                        request = {}
                    reply = await self.handle(
                        request if isinstance(request, dict) else {}
                    )
                except Exception as exc:  # noqa: BLE001 — agy gets an error, never a crash
                    log.warning("Delegate bridge failed (%s)", type(exc).__name__)
                    reply = {"error": "Ergo couldn't run that tool call"}
                writer.write(json.dumps(reply, default=str).encode() + b"\n")
                with contextlib.suppress(Exception):
                    await writer.drain()
            finally:
                writer.close()
                self.active_connections.discard(task)

        return await asyncio.start_unix_server(on_connect, path=socket_path)

    async def wait_idle(self):
        # Closing a listening socket does not join handlers. A tool that has
        # started must finish before the turn is saved or offered for approval.
        await asyncio.sleep(0)
        while self.active_connections:
            await asyncio.gather(*self.active_connections, return_exceptions=True)


def _tool_result(
    result: Any,
    *,
    is_error: bool,
    notice: str = "",
    notices: list[str] | None = None,
) -> dict:
    text = result if isinstance(result, str) else json.dumps(result, default=str)
    content = [{"type": "text", "text": text}]
    extra = [
        item for item in ([notice] if notice else []) + list(notices or []) if item
    ]
    content.extend({"type": "text", "text": item} for item in extra)
    return {"isError": bool(is_error), "content": content}


# ---------------------------------------------------------------------------
# The turn
# ---------------------------------------------------------------------------


def _delegate_context(
    run, prompt: str, rules: str, usage: dict, *, num_turns: int = 0
) -> dict:
    """Record sizes and names only; never retain the delegate prompt or rules."""
    raw_sections = getattr(run.transcript, "sections", None) or []
    sections = []
    section_tokens = {}
    for section in raw_sections:
        if not isinstance(section, dict):
            continue
        title = section.get("title")
        tokens = section.get("tokens")
        if (
            isinstance(title, str)
            and isinstance(tokens, int)
            and not isinstance(tokens, bool)
        ):
            sections.append(
                {
                    "title": title,
                    "tokens": tokens,
                    "complete": bool(section.get("complete", True)),
                }
            )
            section_tokens[title] = tokens
    context: dict[str, Any] = {
        "tool_count": len(run.tool_schemas or []),
        "active_skills": sorted(
            {
                name
                for kit in run.toolkits
                for name in (
                    kit.active_skill_names()
                    if hasattr(kit, "active_skill_names")
                    else ()
                )
            }
        ),
        "section_tokens": section_tokens,
        "sections": sections,
        "prompt_chars": len(prompt) + len(rules),
    }
    largest = usage.get("largest_request_tokens")
    if isinstance(largest, int) and not isinstance(largest, bool) and largest >= 0:
        context["largest_request_tokens"] = largest
    if isinstance(num_turns, int) and not isinstance(num_turns, bool) and num_turns > 0:
        context["requests"] = num_turns
    return context


async def run_delegated(run, *, continuation=None, initial_seed=None):  # noqa: C901, PLR0912, PLR0915
    """Run ``run``'s turn on its delegate engine; returns a StructuredCallResult."""
    from django_ergo.conversation.models import StructuredCallStatus
    from django_ergo.conversation.structured import MAX_ERROR_CHARS
    from django_ergo.conversation.structured import StructuredCallResult
    from django_ergo.conversation.structured import _accept
    from django_ergo.conversation.structured import _fail
    from django_ergo.conversation.structured import _stop

    call, spec, transcript, engine = run.call, run.spec, run.transcript, run.engine
    session = getattr(transcript, "session", None)
    parsed = None
    refusal = str(getattr(engine, "hard_refusal", "") or "")
    if not refusal and session is None:
        refusal = "a delegate engine runs chat turns only"
    elif not refusal and run.meter is not None:
        refusal = (
            "a budgeted turn can't be delegated: agy's requests aren't metered per call"
        )
    if not refusal:
        meta = call.metadata or {}
        if any(key in meta for key in DELEGATE_FORBIDDEN_ENVELOPE_KEYS):
            refusal = (
                "delegated turns do not accept Telegram or external-service envelopes"
            )
    if not refusal:
        refusal, fallback_safe = await sync_to_async(
            owner_only_decision, thread_sensitive=True
        )(
            session,
            engine.owner,
            bot_owner_only=getattr(engine, "bot_owner_only", None),
        )
        if (
            refusal
            and fallback_safe
            and continuation is None
            and getattr(engine, "fallback", "none") == "engine"
            and getattr(engine, "fallback_spec", None)
        ):
            raise DelegatePreStartFallback(
                reason=refusal,
                stage="provenance",
                fallback_spec=dict(engine.fallback_spec),
            )
    if not refusal:
        refusal = await sync_to_async(quota_refusal, thread_sensitive=True)(
            engine.usage_targets
        )
        if (
            refusal
            and continuation is None
            and getattr(engine, "fallback", "none") == "engine"
            and getattr(engine, "fallback_spec", None)
        ):
            raise DelegatePreStartFallback(
                reason=refusal,
                stage="quota",
                fallback_spec=dict(engine.fallback_spec),
            )
    if refusal:
        _fail(call, f"Refused to run this turn on agy: {refusal}.", "policy")
        if initial_seed is None:
            await transcript.finish()
        await call.asave(
            update_fields=["status", "error", "error_category", "updated_at"]
        )
        return StructuredCallResult(call=call, parsed=None)

    own = await sync_to_async(session_system_prompt, thread_sensitive=True)(session)
    extra = getattr(transcript, "extra_system", "") or spec.system_prompt
    rules = "\n\n".join(p for p in (own, extra) if p)
    if len(rules) > RULES_MAX_CHARS:
        _fail(
            call, "Delegate instructions and context exceed their size limit.", "policy"
        )
        if initial_seed is None:
            await transcript.finish()
        await call.asave(
            update_fields=["status", "error", "error_category", "updated_at"]
        )
        return StructuredCallResult(call=call, parsed=None)

    if initial_seed is not None:
        await initial_seed()

    messages = await sync_to_async(engine.reconstruct_messages, thread_sensitive=True)(
        session
    )
    thread_state = await sync_to_async(render_thread_state, thread_sensitive=True)(
        session, exclude_call_id=call.pk
    )
    prompt = build_prompt(
        render_history(
            messages,
            max(engine.history_messages, 2 * spec.max_turns + 5)
            if continuation is not None
            else engine.history_messages,
            include_results=continuation is not None,
        ),
        spec.output_tool_name if run.submit is not None else None,
        thread_state=thread_state,
    )
    if continuation is not None:
        transition = (
            "The owner revised the request during the previous delegate turn."
            if isinstance(continuation, dict) and "steering" in continuation
            else "The previous delegate turn stopped for approval. The approved or declined tool outcome follows."
        )
        prompt += (
            f"\n\n{transition} Do not repeat any action that already started:\n"
            + json.dumps(continuation, default=str)[:20000]
            + "\n\nOriginal request (possibly truncated):\n"
            + str(call.request or "")[:20000]
        )
    previous_calls = int((call.metadata or {}).get("delegate_tool_call_count", 0))
    warning_sent = bool(
        (call.metadata or {}).get("delegate_budget_warning_sent", False)
    )
    bridge = DelegateToolBridge(
        run,
        max_calls=max(spec.max_turns - previous_calls, 0),
        previous_calls=previous_calls,
        warning_sent=warning_sent,
        timeout_seconds=getattr(engine, "timeout", None),
        wall_clock_warning_ratio=getattr(
            engine, "wall_clock_warning_ratio", DEFAULT_WALL_CLOCK_WARNING_RATIO
        ),
        wall_clock_warning_sent=False,
    )

    async def should_stop() -> bool:
        # agy's headless run can't take a message mid-turn. A stop ends it; a
        # steering message goes into the history for the next turn.
        if bridge.pending is not None:
            return True
        if bridge.blocked:
            signal = run.review_signal
            if signal is None and run.control is not None:
                signal = await run.control.check()
            if signal is not None:
                for message in signal.messages:
                    await transcript.append_user(
                        message.text, message.attachments, author=message.author
                    )
                self_steered = bool(signal.messages) and not signal.stop
                bridge.steered = self_steered
            return True
        if run.control is None:
            return False
        pending = getattr(run.control, "pending", None)
        if callable(pending) and not await sync_to_async(pending)():
            return False
        signal = await run.control.check()
        if signal.stop or signal.messages:
            bridge.blocked = True
            bridge.steered = bool(signal.messages) and not signal.stop
        for message in signal.messages:
            await transcript.append_user(
                message.text, message.attachments, author=message.author
            )
        return signal.stop or bool(signal.messages)

    workdir = engine.new_workdir()
    try:
        socket_path = f"{workdir.name}/ergo.sock"
        server = await bridge.serve(socket_path)
        try:
            bridge.started_monotonic = bridge._now()  # noqa: SLF001
            outcome = await engine.run_turn(
                prompt=prompt,
                rules=rules,
                socket_path=socket_path,
                token=bridge.token,
                workdir=workdir.name,
                should_stop=should_stop,
            )
        finally:
            bridge.blocked = True
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()
            await bridge.wait_idle()
    finally:
        workdir.cleanup()

    if (
        outcome.pre_start
        and continuation is None
        and bridge.calls == 0
        and not outcome.init_seen
        and getattr(engine, "fallback", "none") == "engine"
        and getattr(engine, "fallback_spec", None)
    ):
        raise DelegatePreStartFallback(
            reason=outcome.error or "agy unavailable before start",
            stage="pre_start",
            fallback_spec=dict(engine.fallback_spec),
        )

    if bridge.pending is not None and run.control is not None:
        check_pending = getattr(run.control, "pending", None)
        if not callable(check_pending) or await sync_to_async(check_pending)():
            signal = await run.control.check()
            for message in signal.messages:
                await transcript.append_user(
                    message.text, message.attachments, author=message.author
                )
            if signal.stop or signal.messages:
                bridge.pending = None
                outcome.status = "stopped"
                bridge.steered = bool(signal.messages) and not signal.stop

    transport = "ssh" if engine.resolved_ssh_command() else "local"
    reported_model = outcome.reported_model
    resolved_model = reported_model or engine.agy_model
    previous_delegate = (call.metadata or {}).get("delegate")
    prior_segments = list((call.metadata or {}).get("delegate_previous_segments") or [])
    if continuation is not None and previous_delegate:
        prior_segments.append(previous_delegate)
    terminates_as_timeout = (
        outcome.status == "timeout" and not bridge.steered and bridge.pending is None
    )
    timeout_summary = (
        build_timeout_summary(
            elapsed_seconds=outcome.duration,
            timeout_seconds=float(getattr(engine, "timeout", 0.0) or 0.0),
            total_calls=previous_calls + bridge.calls,
            segment_calls=bridge.calls,
            steps=bridge.steps,
            wall_clock_warning_sent=bridge.wall_clock_warning_sent,
            budget_warning_sent=bridge.warning_sent,
        )
        if terminates_as_timeout
        else None
    )
    updated_meta = dict(call.metadata or {})
    updated_meta.pop("delegate_timeout_summary", None)
    delegate_usage = dict(outcome.usage or {})
    largest_step = getattr(outcome, "largest_request_tokens", None)
    if (
        "largest_request_tokens" not in delegate_usage
        and isinstance(largest_step, int)
        and not isinstance(largest_step, bool)
        and largest_step >= 0
    ):
        delegate_usage["largest_request_tokens"] = largest_step
    prev_ctx = (
        updated_meta.get("context")
        if isinstance(updated_meta.get("context"), dict)
        else {}
    )
    new_ctx = _delegate_context(
        run,
        prompt,
        rules,
        delegate_usage,
        num_turns=int(getattr(outcome, "num_turns", 0) or 0),
    )
    if "preturn_router" in prev_ctx:
        new_ctx["preturn_router"] = prev_ctx["preturn_router"]
    updated_meta["context"] = new_ctx
    call.metadata = {
        **updated_meta,
        "delegate_tool_call_count": previous_calls + bridge.calls,
        "delegate_budget_warning_sent": bridge.warning_sent,
        "delegate_wall_clock_warning_sent": bridge.wall_clock_warning_sent,
        "delegate_previous_segments": prior_segments,
        **(
            {"delegate_timeout_summary": timeout_summary}
            if timeout_summary is not None
            else {}
        ),
        "delegate": {
            "agent": "antigravity",
            "transport": transport,
            "model": resolved_model,
            "requested_model": engine.agy_model,
            "reported_model": reported_model,
            "status": outcome.status,
            "seconds": round(outcome.duration, 3),
            "conversation_id": outcome.conversation_id,
            # agy's own result: its status, model turns and token counts.
            "agy_status": outcome.agy_status,
            "num_turns": outcome.num_turns,
            "usage": outcome.usage,
            "tool_calls": bridge.steps,
            "steps": outcome.steps,
            **(
                {"timeout_summary": timeout_summary}
                if timeout_summary is not None
                else {}
            ),
        },
    }
    usage = outcome.usage
    call.input_tokens += int(usage.get("input_tokens") or 0)
    call.output_tokens += int(usage.get("output_tokens") or 0)
    # agy 1.5.25: total_tokens = input + output, so thinking is inside output.
    call.reasoning_tokens += int(usage.get("thinking_tokens") or 0)
    call.cache_read_input_tokens += int(usage.get("cache_read_tokens") or 0)
    call.turns_used += outcome.num_turns
    # cost_usd stays unset: the turn is on the agy subscription, not metered.
    call.model_name = resolved_model or "agy"

    if bridge.steered:
        if run.submit is not None:
            run.submit.accepted = None
        return await run_delegated(
            run,
            continuation={
                "steering": "The owner revised the request; follow the latest message."
            },
        )

    if bridge.pending is not None:
        from datetime import timedelta

        from django.utils import timezone

        from django_ergo.conversation.messages import add_message
        from django_ergo.conversation.messages import tool_use_block
        from django_ergo.conversation.structured import _lifecycle_approvals
        from django_ergo.settings import api_settings

        a = bridge.pending
        ttl_seconds = float(
            getattr(api_settings, "AGY_DELEGATE_APPROVAL_TTL_SECONDS", 3600) or 3600
        )
        expires_at = (timezone.now() + timedelta(seconds=ttl_seconds)).isoformat()
        await add_message(
            session,
            "assistant",
            [tool_use_block(a.tool_use_id, a.tool_name, a.arguments)],
            stop_reason="tool_use",
        )
        call.status = StructuredCallStatus.AWAITING_APPROVAL
        call.metadata = {
            **call.metadata,
            "delegate_tool_revisions": {a.tool_use_id: bridge.pending_revision},
            "delegate_approval_expires_at": expires_at,
            "pending_approvals": [
                {
                    "id": a.tool_use_id,
                    "name": a.tool_name,
                    "input": a.arguments,
                    **({"preview": a.preview} if a.preview else {}),
                    **({"preview_error": True} if a.preview_error else {}),
                }
            ],
        }
        await transcript.finish()
        await call.asave()
        await sync_to_async(_lifecycle_approvals, thread_sensitive=True)(
            call, [a], "blocker_created"
        )
        return StructuredCallResult(call=call, parsed=None, approvals=[a])
    if outcome.status == "stopped":
        _stop(call)
    elif outcome.status == "timeout":
        _fail(call, outcome.error, "timeout")
    elif outcome.status != "ok":
        _fail(call, f"agy failed: {outcome.error}", "model")
    elif run.submit is not None:
        if (
            run.submit.accepted is None
            and outcome.response.strip()
            and spec.text_output
        ):
            arguments = spec.text_output(outcome.response.strip())
            # agy answered in plain text: take it as the output tool's call.
            with contextlib.suppress(ValueError):
                run.submit.execute_tool(spec.output_tool_name, arguments)
                call.metadata = {**call.metadata, "text_answer": True}
        if run.submit.accepted is not None:
            parsed = await _accept(run)
        else:
            _fail(call, "agy finished without a reply", "model")
    else:
        try:
            parsed = spec.parse_text(outcome.response)
        except Exception as exc:  # noqa: BLE001
            _fail(call, f"agy's reply failed validation: {exc}", "model")
        else:
            call.response = parsed
            call.status = StructuredCallStatus.COMPLETED
            if outcome.response:
                await transcript.append_response_text(outcome.response)

    await transcript.finish()
    call.error = (call.error or "")[:MAX_ERROR_CHARS]
    await call.asave()
    return StructuredCallResult(call=call, parsed=parsed)
