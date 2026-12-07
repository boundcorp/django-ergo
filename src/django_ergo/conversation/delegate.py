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
   review allows it; otherwise agy gets a refusal. A delegated turn never
   pauses for a person and never skips an approval.
3. **agy's final reply** ends the turn: ideally through the bot's output tool
   (``send_reply``) over MCP, else agy's final text as a plain reply.

agy's interim events are kept as short step records on the call. Nothing
agy produced is fed back into an Ergo model loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import secrets
import time
import uuid
from typing import TYPE_CHECKING
from typing import Any

from asgiref.sync import sync_to_async

from django_ergo.conversation.engine import session_system_prompt
from django_ergo.conversation.tool_dispatch import collect_toolkit_schemas

if TYPE_CHECKING:
    from django_ergo.conversation.models import ConversationSession

log = logging.getLogger(__name__)

AGY_ACCOUNT = "antigravity"  # bots.usage_sync.AGY_ACCOUNT, shared with agy workers
APPROVAL_REFUSED = (
    "{name} needs the user's approval, which a turn run by agy cannot ask "
    "for. It was not run. Tell the user what you wanted to do, so they can "
    "do it or ask again in a normal chat."
)
TOOL_LIMIT = "Not run: this turn reached its limit of {limit} tool calls."
# Authors that are not another human. Ergo itself (nudges, schedules,
# worker reports) and Ergo bots may start or message a thread for the
# owner. The chat's own user is matched separately.
OWN_AUTHOR_KINDS = {"system", "bot"}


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


def owner_only_refusal(session: ConversationSession, owner: str) -> str:
    """Why this chat may not run on the owner's agy subscription; "" when it may.

    One account, one user (Google's terms): the owner must be the chat's only
    human participant. Bot and system messages from Ergo are allowed, so a
    thread a bot started for the owner can run. Another human's post, or a
    chat that belongs to someone else, is refused."""
    if not owner:
        return "the bot's delegate config names no owner"
    if not owner_matches(session.user, owner):
        return "this chat doesn't belong to the subscription holder"
    own_ref = str(session.user_id)
    for author in session.messages.filter(role="user").values_list("author", flat=True):
        author = author or {}  # noqa: PLW2901
        kind = author.get("kind")
        if not author or kind in OWN_AUTHOR_KINDS:
            continue
        if kind == "django_user" and str(author.get("ref")) == own_ref:
            continue
        return f"this chat has another participant ({kind or 'unknown'})"
    return ""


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


def _block_text(block: Any) -> str:
    if isinstance(block, str):
        return block
    if not isinstance(block, dict):
        return ""
    kind = block.get("type")
    if kind == "text":
        return str(block.get("text") or "")
    if kind == "tool_use":
        return f"[used tool {block.get('name')}]"
    if kind in ("image", "document", "file"):
        return f"[{kind} attachment]"
    return ""  # tool results stay out: agy can call the tools again


def render_history(messages: list[dict], keep: int) -> str:
    """The chat so far as plain text, newest ``keep`` messages."""
    lines = []
    for message in messages[-keep:] if keep else []:
        content = message.get("content")
        blocks = content if isinstance(content, list) else [content]
        text = "\n".join(t for t in map(_block_text, blocks) if t).strip()
        if text:
            lines.append(f"{message.get('role', 'user')}: {text}")
    return "\n\n".join(lines)


def build_prompt(history: str, tool_name: str | None) -> str:
    finish = (
        f"Finish by calling the {tool_name} tool from the ergo MCP server "
        "exactly once with your reply."
        if tool_name
        else "Finish with your reply as plain text."
    )
    return (
        "You are answering the latest message of this chat as the bot the "
        "workspace rules describe. Use only the tools of the ergo MCP server.\n"
        f"{finish}\n\n<conversation>\n{history}\n</conversation>"
    )


# ---------------------------------------------------------------------------
# The bridge: agy's MCP calls run the bot's own tools
# ---------------------------------------------------------------------------


class DelegateToolBridge:
    """Answers the relay's ``tools/list`` and ``tools/call`` for one turn."""

    def __init__(self, run, *, max_calls: int):
        self.run = run
        self.max_calls = max_calls
        self.calls = 0
        self.steps: list[dict] = []
        self.token = secrets.token_urlsafe(32)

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
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return _tool_result("Arguments must be an object.", is_error=True)
        tool_id = f"agy_{uuid.uuid4().hex[:16]}"
        started = time.monotonic()
        result, is_error, outcome = await self._dispatch(name, args, tool_id)
        self.steps.append(
            {
                "tool": name,
                "outcome": outcome,
                "is_error": is_error,
                "seconds": round(time.monotonic() - started, 3),
            }
        )
        return _tool_result(result, is_error=is_error)

    async def _dispatch(self, name: str, args: dict, tool_id: str):
        from django_ergo.conversation.structured import _REVOKED

        run = self.run
        if self.calls >= self.max_calls:
            return TOOL_LIMIT.format(limit=self.max_calls), True, "limit"
        self.calls += 1
        if run.needs_approval(name):
            # Only the toolkit's own automatic review can let it through; a
            # person can't be asked mid-turn, so anything else is refused.
            if run.allow_approvals and await run.autoapprove(name, args, tool_id):
                result, is_error = await run.run_tool(
                    name, args, tool_id, fence=run.fence, automatically_approved=True
                )
                if result is _REVOKED:
                    return "Not run: the request changed.", True, "revoked"
                return result, is_error, "auto_approved"
            return APPROVAL_REFUSED.format(name=name), True, "approval_refused"
        result, is_error = await run.run_tool(name, args, tool_id)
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
            try:
                line = await reader.readline()
                try:
                    request = json.loads(line)
                except ValueError:
                    request = {}
                reply = await self.handle(request if isinstance(request, dict) else {})
            except Exception as exc:  # noqa: BLE001 — agy gets an error, never a crash
                log.warning("Delegate bridge failed (%s)", type(exc).__name__)
                reply = {"error": "Ergo couldn't run that tool call"}
            writer.write(json.dumps(reply, default=str).encode() + b"\n")
            with contextlib.suppress(Exception):
                await writer.drain()
                writer.close()

        return await asyncio.start_unix_server(on_connect, path=socket_path)


def _tool_result(result: Any, *, is_error: bool) -> dict:
    text = result if isinstance(result, str) else json.dumps(result, default=str)
    return {"isError": bool(is_error), "content": [{"type": "text", "text": text}]}


# ---------------------------------------------------------------------------
# The turn
# ---------------------------------------------------------------------------


async def run_delegated(run):  # noqa: C901, PLR0912, PLR0915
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
    refusal = ""
    if session is None:
        refusal = "a delegate engine runs chat turns only"
    elif run.meter is not None:
        refusal = (
            "a budgeted turn can't be delegated: agy's requests aren't metered per call"
        )
    if not refusal:
        refusal = await sync_to_async(owner_only_refusal, thread_sensitive=True)(
            session, engine.owner
        )
    if not refusal:
        refusal = await sync_to_async(quota_refusal, thread_sensitive=True)(
            engine.usage_targets
        )
        if (
            refusal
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
        await transcript.finish()
        await call.asave()
        return StructuredCallResult(call=call, parsed=None)

    messages = await sync_to_async(engine.reconstruct_messages, thread_sensitive=True)(
        session
    )
    prompt = build_prompt(
        render_history(messages, engine.history_messages),
        spec.output_tool_name if run.submit is not None else None,
    )
    own = await sync_to_async(session_system_prompt, thread_sensitive=True)(session)
    extra = getattr(transcript, "extra_system", "") or spec.system_prompt
    rules = "\n\n".join(p for p in (own, extra) if p)
    bridge = DelegateToolBridge(run, max_calls=max(spec.max_turns, 1))

    async def should_stop() -> bool:
        # agy's headless run can't take a message mid-turn. A stop ends it; a
        # steering message goes into the history for the next turn.
        pending = getattr(run.control, "pending", None)
        if callable(pending) and not await sync_to_async(pending)():
            return False
        signal = await run.control.check()
        for message in signal.messages:
            await transcript.append_user(
                message.text, message.attachments, author=message.author
            )
        return signal.stop

    workdir = engine.new_workdir()
    try:
        socket_path = f"{workdir.name}/ergo.sock"
        server = await bridge.serve(socket_path)
        try:
            outcome = await engine.run_turn(
                prompt=prompt,
                rules=rules,
                socket_path=socket_path,
                token=bridge.token,
                workdir=workdir.name,
                should_stop=should_stop if run.control is not None else None,
            )
        finally:
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()
    finally:
        workdir.cleanup()

    if (
        outcome.pre_start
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

    transport = "ssh" if engine.resolved_ssh_command() else "local"
    reported_model = outcome.reported_model
    resolved_model = reported_model or engine.agy_model
    call.metadata = {
        **(call.metadata or {}),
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
        },
    }
    usage = outcome.usage
    call.input_tokens += int(usage.get("input_tokens") or 0)
    call.output_tokens += int(usage.get("output_tokens") or 0)
    # agy 1.5.25: total_tokens = input + output, so thinking is inside output.
    call.reasoning_tokens += int(usage.get("thinking_tokens") or 0)
    call.cache_read_input_tokens += int(usage.get("cache_read_tokens") or 0)
    call.turns_used = outcome.num_turns
    # cost_usd stays unset: the turn is on the agy subscription, not metered.
    call.model_name = resolved_model or "agy"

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
