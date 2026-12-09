"""A real bot for Studio render bridge tests: real Telegram role policy, real
PR #457 service intake, real ``Bot.ask`` / ``StructuredCall`` and policy
reviewer, with only the provider, the reviewer model and the Telegram API faked.

The bot's ``ryan_image_queue_*`` tools write through the test-only
``FixtureRenderQueueAdapter`` with the service turn's own ``ToolContext`` and
record what that context verified. No network, credentials or provider calls.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from types import SimpleNamespace

from django_ergo.bots.runtime import Bot
from django_ergo.conversation.engine import Completion, EngineResponse
from django_ergo.conversation.engines.claude_api import ClaudeAPIEngine

from ergonaut.studio_bridge.intake import parse_plan

POLICY_VERSION = "2026-12-07.1"

QUEUE_TOOLS = textwrap.dedent(
    '''
    """Test stand-in for Storytime's Ryan H3 queue facade (writes the fixture queue)."""
    from django_ergo.bots import bot_tool
    from django_ergo.bots.policy_review import is_restricted_actor, verified_actor

    SEEN = []


    def _adapter():
        from ergonaut.studio_bridge.queue_adapter import get_queue_adapter

        return get_queue_adapter(allow_fixture=True)


    def _record(ctx, name, arguments):
        actor = verified_actor(ctx)
        SEEN.append({
            "tool": name,
            "arguments": arguments,
            "kind": actor.kind if actor else None,
            "basis": actor.basis if actor else None,
            "role": actor.role if actor else None,
            "issuer": actor.issuer_id if actor else None,
            "is_super_admin": actor.is_super_admin if actor else None,
            "restricted": is_restricted_actor(ctx),
            "owner_turn": ctx.owner_turn,
            "telegram_actor": ctx.telegram_actor,
            "session_id": str(ctx.session.pk) if ctx.session is not None else None,
        })
        if actor is None or actor.kind != "service":
            raise PermissionError("service actor required")


    @bot_tool(takes_context=True, requires_approval=False)
    def ryan_image_queue_enqueue(ctx, items_json: str, job: str) -> dict:
        """Record H3 executable intents; never dispatch or approve."""
        _record(ctx, "ryan_image_queue_enqueue", {"items_json": items_json, "job": job})
        return _adapter().enqueue(ctx, items_json=items_json, job=job)


    @bot_tool(takes_context=True, requires_approval=False)
    def ryan_image_queue_authorize_free(ctx, project: str, episode: str, intent_ids_json: str, job: str) -> dict:
        """Bind exact intents to the free fixed Ryan H3 route."""
        _record(ctx, "ryan_image_queue_authorize_free", {"project": project, "episode": episode,
                                                         "intent_ids_json": intent_ids_json, "job": job})
        return _adapter().authorize_free(ctx, project=project, episode=episode,
                                         intent_ids_json=intent_ids_json, job=job)


    @bot_tool(takes_context=True, requires_approval=False)
    def ryan_image_queue_auto(ctx, project: str, episode: str, enabled: bool, reason: str) -> dict:
        """Turn free auto-drain on or off for one scope."""
        _record(ctx, "ryan_image_queue_auto", {"project": project, "episode": episode,
                                               "enabled": enabled, "reason": reason})
        return _adapter().set_auto(ctx, project=project, episode=episode, enabled=enabled, reason=reason)


    @bot_tool(takes_context=True, requires_approval=True)
    def ryan_image_queue_approve(ctx, project: str, episode: str) -> dict:
        """Paid approval: never offered to a service turn by the plan."""
        _record(ctx, "ryan_image_queue_approve", {"project": project, "episode": episode})
        raise PermissionError("paid approval is not part of the bridge")
    '''
)


MEDIA_TOOLS = textwrap.dedent(
    '''
    """Test stand-ins for the video and speech queue tools of ergo-bots #452 (write the fixture queue)."""
    from django_ergo.bots import bot_tool
    from django_ergo.bots.policy_review import is_restricted_actor, verified_actor

    SEEN = []


    def _adapter():
        from ergonaut.studio_bridge.queue_adapter import get_queue_adapter

        return get_queue_adapter(allow_fixture=True)


    def _record(ctx, name, arguments):
        actor = verified_actor(ctx)
        SEEN.append({
            "tool": name,
            "arguments": arguments,
            "kind": actor.kind if actor else None,
            "restricted": is_restricted_actor(ctx),
            "is_super_admin": actor.is_super_admin if actor else None,
        })
        if actor is None or actor.kind != "service":
            raise PermissionError("service actor required")


    @bot_tool(takes_context=True, requires_approval=False)
    def video_queue_enqueue(ctx, items_json: str = "", manifest_path: str = "") -> dict:
        """Record video shot intents; never dispatch or approve."""
        _record(ctx, "video_queue_enqueue", {"items_json": items_json, "manifest_path": manifest_path})
        job = ""
        import json as _json
        items = _json.loads(items_json)
        job = items[0].get("job", "") if items else ""
        return _adapter().enqueue(ctx, items_json=items_json, job=job, kind="video")


    @bot_tool(takes_context=True, requires_approval=False)
    def video_queue_authorize_free(ctx, project: str, episode: str, intent_ids_json: str, job: str) -> dict:
        """Per-shot free-route authorization (no human actor)."""
        _record(ctx, "video_queue_authorize_free", {"project": project, "episode": episode,
                                                    "intent_ids_json": intent_ids_json, "job": job})
        return _adapter().authorize_free(ctx, project=project, episode=episode,
                                         intent_ids_json=intent_ids_json, job=job, kind="video")


    @bot_tool(takes_context=True, requires_approval=False)
    def video_queue_status(ctx, project: str = "", intent_id: str = "", limit: int = 50) -> dict:
        """Read-only status (the bridge reads tables, not this tool)."""
        return {}


    @bot_tool(takes_context=True, requires_approval=True)
    def video_queue_register_title(ctx, slug: str, aliases_json: str, chapters_json: str, approval: str) -> dict:
        """Registration is approval evidence: never part of the bridge plan."""
        _record(ctx, "video_queue_register_title", {"slug": slug})
        raise PermissionError("registration is not part of the bridge")


    @bot_tool(takes_context=True, requires_approval=False)
    def ryan_speech_queue_enqueue(ctx, items_json: str, job: str) -> dict:
        """Record speech line intents."""
        _record(ctx, "ryan_speech_queue_enqueue", {"items_json": items_json, "job": job})
        return _adapter().enqueue(ctx, items_json=items_json, job=job, kind="speech")


    @bot_tool(takes_context=True, requires_approval=False)
    def ryan_speech_queue_authorize_free(ctx, project: str, episode: str, intent_ids_json: str, job: str) -> dict:
        """Free-route authorization for speech lines."""
        _record(ctx, "ryan_speech_queue_authorize_free", {"project": project, "episode": episode,
                                                          "intent_ids_json": intent_ids_json, "job": job})
        return _adapter().authorize_free(ctx, project=project, episode=episode,
                                         intent_ids_json=intent_ids_json, job=job, kind="speech")


    @bot_tool(takes_context=True, requires_approval=False)
    def ryan_speech_queue_status(ctx, project: str, episode: str) -> dict:
        """Read-only status."""
        return {}


    @bot_tool(takes_context=True, requires_approval=False)
    def ryan_speech_queue_auto(ctx, project: str, episode: str, enabled: bool, reason: str) -> dict:
        """Speech auto-drain toggle."""
        _record(ctx, "ryan_speech_queue_auto", {"project": project, "episode": episode,
                                                "enabled": enabled, "reason": reason})
        return _adapter().set_auto(ctx, project=project, episode=episode, enabled=enabled, reason=reason, kind="speech")
    '''
)


def bot_yaml(
    *,
    lee_id: int,
    lee_username: str,
    key_ids: list[str],
    bot_name: str = "storytime",
    studio_project_id: str = "studio-proj-1",
    lee_role: str = "super_admin",
    issuer: str = "storytime-studio",
    with_issuer: bool = True,
    policy_version: str = POLICY_VERSION,
    outbox_room: bool = False,
    media_tools: bool = True,
) -> str:
    keys = ", ".join(json.dumps(k) for k in key_ids)
    issuers = (
        f"""      {issuer}:
        transport: direct_tls
        auth: {{key_id: [{keys}]}}
        projects:
          {studio_project_id}: {{{"outbox_room: qa" if outbox_room else ""}}}
"""
        if with_issuer
        else ""
    )
    media_list = ", tools/media_queue.py" if media_tools else ""
    media_skill = ", media_queue" if media_tools else ""
    return f"""
name: {bot_name}
description: {bot_name} (bridge test)
engine: {{type: claude, config: {{model: claude-test}}}}
tools: [tools/image_queue.py{media_list}]
plugins:
  - name: telegram
    token_env: TEST_TELEGRAM_TOKEN
    owner: {json.dumps(lee_username)}
    replies: tool
    users:
      {lee_id}: {{username: {json.dumps(lee_username)}, role: {lee_role}, label: Lee}}
      2002: {{role: writer, label: Writer}}
    rooms:
      qa:
        chat_id: -100222
        title: "Telegram: QA"
        respond_to: {{roles: [super_admin, writer], messages: tags}}
    policy:
      version: "{policy_version}"
      reviewer: {{model: claude/small, timeout: 15}}
      non_super_admin_skills: [attachments, telegram, image_queue{media_skill}]
      roles:
        super_admin: Full authority.
        writer: Drafts and QA notes only. Free preview renders allowed; deny spend.
  - name: service_intake
    issuers:
{issuers}      other-service:
        transport: direct_tls
        auth: {{key_id: other-2026-12}}
        projects:
          misc: {{}}
"""


def write_bot(folder: Path, yaml_text: str) -> Path:
    (folder / "tools").mkdir(parents=True, exist_ok=True)
    (folder / "agents.md").write_text("You run Storytime.")
    (folder / "tools" / "image_queue.py").write_text(QUEUE_TOOLS)
    if "media_queue.py" in yaml_text:
        (folder / "tools" / "media_queue.py").write_text(MEDIA_TOOLS)
    (folder / "bot.yaml").write_text(textwrap.dedent(yaml_text))
    return folder


def _usage():
    return SimpleNamespace(input_tokens=10, output_tokens=5, cache_creation_input_tokens=0, cache_read_input_tokens=0)


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    out = []
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            out.append(block.get("text") or "")
    return "\n".join(out)


class PlanFollowingClient:
    """Fake Anthropic client: makes the plan's calls in order, then replies.

    It is the provider fake; everything after the model (tool dispatch,
    policy review, audit, the tools) is real.
    """

    def __init__(self, *, deviate: dict | None = None):
        self.calls: list[dict] = []
        self.messages = self
        self.deviate = deviate

    async def create(self, **kwargs):
        self.calls.append(json.loads(json.dumps(kwargs, default=str)))
        messages = kwargs.get("messages") or []
        plan: list[dict] = []
        start = 0
        # The service session is shared by jobs: follow the LAST plan and count only calls after it.
        for index, message in enumerate(messages):
            if message.get("role") == "user":
                found = parse_plan(_text_of(message.get("content")))
                if found:
                    plan, start = found, index
        if self.deviate is not None:
            plan = [self.deviate]
        done = sum(
            1
            for message in messages[start:]
            if message.get("role") == "assistant"
            for block in (message.get("content") or [])
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") != "send_reply"
        )
        if done < len(plan):
            step = plan[done]
            block = SimpleNamespace(
                type="tool_use", id=f"toolu_{done + 1}", name=step["tool"], input=dict(step["arguments"])
            )
            return SimpleNamespace(content=[block], stop_reason="tool_use", usage=_usage())
        reply = SimpleNamespace(
            type="tool_use",
            id=f"reply_{done + 1}",
            name="send_reply",
            input={"type": "message", "text": f"Recorded {done} queue call(s)."},
        )
        return SimpleNamespace(content=[reply], stop_reason="tool_use", usage=_usage())


def load_bot(folder: Path, client: PlanFollowingClient) -> Bot:
    def factory():
        engine = ClaudeAPIEngine(config={"model": "claude-test", "max_tokens": 512})
        engine._client = client
        return engine

    return Bot.load(folder, engine_factory=factory)


class FakeReviewerEngine:
    """Deterministic policy reviewer model; records each payload it judged."""

    def __init__(self, decision: str = "allow", reason: str = "free preview within writer policy"):
        self.decision = decision
        self.reason = reason
        self.calls: list[dict] = []

    def user_message(self, text: str) -> dict:
        return {"role": "user", "content": text}

    async def complete(self, messages, *, system: str = ""):
        self.calls.append({"messages": messages, "system": system})
        return Completion(
            message={},
            events=[
                EngineResponse(event_type="text", text=json.dumps({"decision": self.decision, "reason": self.reason})),
                EngineResponse(event_type="done", raw={"stop_reason": "end_turn"}),
            ],
        )


class FakeTelegramApi:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def call(self, method, **params):
        self.calls.append((method, params))
        if method == "sendMessage":
            return {"message_id": 50 + len(self.calls), "chat": {"id": params["chat_id"]}}
        if method == "getMe":
            return {"id": 4242, "username": "StorytimeBot"}
        return True

    async def download(self, file_id):
        return b""

    def sent(self):
        return [p for m, p in self.calls if m == "sendMessage"]


def actor_for_row(row, **overrides):
    """A ``VerifiedActor`` shaped like the one a real service turn gets for an admitted
    ``ExternalServiceRequest`` row (reusable by other repos' tests for ``sealed_plan_for_actor``)."""
    from django_ergo.bots.policy_review import VerifiedActor

    fields = {
        "kind": "service",
        "actor_id": row.human_platform_id,
        "role": row.human_role,
        "is_super_admin": False,
        "basis": "service",
        "bot_name": row.bot_name,
        "issuer_id": row.issuer_id,
        "transport": row.transport,
        "project_id": row.project_id,
        "script_revision": str(row.script_revision),
        "script_sha256": row.script_sha256,
        "service_request_id": str(row.pk),
    }
    fields.update(overrides)
    return VerifiedActor(**fields)
