"""The bridge's one trusted admission path: PR #457's external service intake.

After the socket-checked direct-TLS listener and the digest-only bearer check
have produced a ``VerifiedCredential``, the receiver mints a single-use
transport capability for exactly that credential and calls
``admit_service_request``. The intake writes the append-only
``ExternalServiceRequest`` with its sealed ``service_actor`` envelope and
queues one restricted service turn in the issuer/project's dedicated
session. Queue writes happen only inside that turn, through the bot's own
Storytime queue tools, each reviewed by the role policy reviewer.

The receiver never builds a ``ToolContext``, never names an owner session or
Telegram identity for the turn, and never calls a queue tool itself.

Idempotency: the intake ``request_id`` is derived from the bridge job's id,
and the exact body bytes and SHA-256 digest are stored on the job before
admission, so a replay of the same Studio request sends byte-identical intake
bodies (intake answers ``duplicate``) and never starts a second turn.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
from typing import Any

from django_ergo.bots import policy_review, service_intake

from ergonaut.studio_bridge import kinds as _kinds
from ergonaut.studio_bridge.config import BridgeError, VerifiedCredential, is_valid_sha256

TRANSPORT_NAME = "direct_tls"
REQUEST_ID_PREFIX = "studio-render-bridge:"
# Tools a service turn may be asked to call (never status: reads need no tool; never approve).
QUEUE_TOOLS = tuple(
    name
    for spec in _kinds.KIND_SPECS.values()
    for name in (spec.enqueue_tool, spec.authorize_tool, spec.auto_tool)
    if name
)
PLAN_OPEN = "<studio_render_bridge_plan>"
PLAN_CLOSE = "</studio_render_bridge_plan>"

_lock = threading.Lock()
_minter: service_intake.TransportMinter | None = None


def _transport_minter() -> service_intake.TransportMinter:
    """The process's one minter for ``direct_tls`` (registered on first use)."""
    global _minter
    with _lock:
        if _minter is None:
            _minter = service_intake.register_service_transport(TRANSPORT_NAME)
        return _minter


def _reset_for_tests() -> None:
    global _minter
    with _lock:
        _minter = None
    service_intake._reset_transports_for_tests()


def intake_key_id(credential: VerifiedCredential) -> str:
    """The non-secret credential reference bot.yaml lists in ``auth.key_id``."""
    return f"{credential.service_id}:{credential.fingerprint}"


def verified_key_id(credential: VerifiedCredential) -> str:
    """Validate and derive ``<service_id>:<verified_digest[:12]>`` from a transport-verified credential.

    Never trusts a presented ``credential.fingerprint`` without verifying in constant time
    that it matches the first 12 hex characters of ``credential.verified_digest``.
    """
    if (
        not isinstance(credential, VerifiedCredential)
        or not isinstance(credential.service_id, str)
        or not credential.service_id
        or not service_intake._ID.match(credential.service_id)
        or not is_valid_sha256(credential.verified_digest)
        or not isinstance(credential.fingerprint, str)
        or not credential.fingerprint
        or not credential.fingerprint.isascii()
        or not hmac.compare_digest(credential.fingerprint, credential.verified_digest[:12])
    ):
        raise BridgeError(401, "unauthorized", "No transport-verified credential")
    key_id = f"{credential.service_id}:{credential.verified_digest[:12]}"
    if not service_intake._ID.match(key_id):
        raise BridgeError(401, "unauthorized", "No transport-verified credential")
    return key_id


def capability_for(credential: VerifiedCredential) -> service_intake.TransportAuthentication:
    """A fresh single-use capability naming the credential the transport verified."""
    return _transport_minter().authenticated(key_id=verified_key_id(credential))


def preflight_admission(
    credential: VerifiedCredential,
    *,
    bot: Any,
    issuer_id: str,
    project_id: str,
    human_id: int,
) -> None:
    """Read-only preflight mirroring ``service_intake.admit_service_request`` checks.

    Must run BEFORE the first database write on ``/submit`` so rejected requests
    (key_id mismatch, cross-service fingerprint, unbound issuer/project/human,
    missing role policy, or missing session owner) write zero rows anywhere.
    """
    from asgiref.sync import async_to_sync

    key_id = verified_key_id(credential)
    if issuer_id != credential.service_id:
        raise BridgeError(403, "intake_issuer_credential_mismatch", "Service intake refused the request")
    issuers = service_intake.live_issuers(bot)
    if bot is None or not issuers:
        raise BridgeError(404, "intake_unknown_bot", "Service intake refused the request")
    issuer = issuers.get(issuer_id)
    if issuer is None:
        raise BridgeError(403, "intake_unknown_issuer", "Service intake refused the request")
    if issuer.transport != TRANSPORT_NAME or not issuer.credential_matches(key_id, ""):
        raise BridgeError(403, "intake_issuer_credential_mismatch", "Service intake refused the request")
    project = issuer.projects.get(project_id)
    if project is None:
        raise BridgeError(403, "intake_project_not_bound", "Service intake refused the request")
    human_str = service_intake._platform_id(human_id)
    if not human_str or (project.humans is not None and human_str not in project.humans):
        raise BridgeError(403, "intake_human_not_bound", "Service intake refused the request")
    telegram = bot.plugin("telegram") if callable(getattr(bot, "plugin", None)) else None
    policy = getattr(telegram, "policy", None)
    if not isinstance(policy, policy_review.RolePolicy):
        raise BridgeError(503, "intake_policy_not_configured", "Service intake refused the request")
    entry_for = getattr(telegram, "user_entry_for", None)
    entry = entry_for(human_str) if callable(entry_for) else None
    if entry is None or entry.role not in policy.roles:
        raise BridgeError(403, "intake_unknown_human", "Service intake refused the request")
    owner_fn = getattr(telegram, "thread_owner", None)
    owner = async_to_sync(owner_fn)() if callable(owner_fn) else None
    if owner is None:
        raise BridgeError(503, "intake_no_session_owner", "Service intake refused the request")


def intake_request_id(job_id: Any) -> str:
    return f"{REQUEST_ID_PREFIX}{job_id}"


def build_plan(
    *,
    source_job_label: str,
    storytime_project: str,
    episode: str,
    queue_items: list[dict[str, Any]],
    authorize_free: bool,
    enable_auto_drain: bool,
    auto_reason: str,
    kind: str = _kinds.IMAGE,
) -> list[dict[str, Any]]:
    """The exact queue calls the service turn is asked to make, in order (tools from the kind table)."""
    spec = _kinds.spec_for(kind)
    enqueue_args: dict[str, Any] = {"items_json": canonical_json(queue_items), **spec.enqueue_fixed_args}
    if spec.enqueue_takes_job:
        enqueue_args["job"] = source_job_label
    calls: list[dict[str, Any]] = [{"tool": spec.enqueue_tool, "arguments": enqueue_args}]
    if authorize_free:
        calls.append(
            {
                "tool": spec.authorize_tool,
                "arguments": {
                    "project": storytime_project,
                    "episode": episode,
                    "intent_ids_json": canonical_json([item["intent_id"] for item in queue_items]),
                    "job": source_job_label,
                },
            }
        )
        if enable_auto_drain:
            if not spec.auto_tool:
                raise BridgeError(403, "auto_drain_not_permitted", f"Auto-drain is not available for {kind} jobs")
            calls.append(
                {
                    "tool": spec.auto_tool,
                    "arguments": {
                        "project": storytime_project,
                        "episode": episode,
                        "enabled": True,
                        "reason": auto_reason,
                    },
                }
            )
    allowed = {spec.enqueue_tool, spec.authorize_tool, spec.auto_tool}
    if any(call["tool"] not in allowed for call in calls):
        raise BridgeError(403, "tool_not_allowed", "Plan names a tool outside the kind's allowlist")
    return calls


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def build_text(
    *,
    job_id: Any,
    studio_project_id: str,
    episode: str,
    handoff_id: str,
    plan: list[dict],
    kind: str = _kinds.IMAGE,
    items_sha256: str = "",
) -> str:
    """The service turn's request text: a fixed instruction plus the exact plan.

    Image text is byte-identical to the original. Video and speech name their own queue and pin
    the canonical item list by SHA-256 inside the plan.
    """
    if kind != _kinds.IMAGE:
        label = {"video": "Ryan video shot", "speech": "Ryan speech line"}[kind]
        return (
            f"Studio render bridge job {job_id} (Studio project {studio_project_id}, "
            f"episode {episode}, handoff {handoff_id}).\n"
            f"Record these free {label} intents in the Storytime {kind} queue by calling "
            "exactly the tools below, in order, with exactly these arguments. Do not change, "
            "add or drop intents or calls, do not approve paid work, do not register titles "
            "and do not call any other tool. Reply with each tool's result.\n"
            f"{PLAN_OPEN}{canonical_json({'calls': plan, 'kind': kind, 'items_sha256': items_sha256})}{PLAN_CLOSE}"
        )
    return (
        f"Studio render bridge job {job_id} (Studio project {studio_project_id}, "
        f"episode {episode}, handoff {handoff_id}).\n"
        "Record these free Ryan H3 preview intents in the Storytime image queue by calling "
        "exactly the tools below, in order, with exactly these arguments. Do not change, "
        "add or drop intents or calls, do not approve paid work and do not call any other "
        "tool. Reply with each tool's result.\n"
        f"{PLAN_OPEN}{canonical_json({'calls': plan})}{PLAN_CLOSE}"
    )


def parse_plan(text: str) -> list[dict[str, Any]]:
    """The plan embedded in a request text ([] if absent or malformed)."""
    start = text.find(PLAN_OPEN)
    end = text.find(PLAN_CLOSE, start + 1)
    if start < 0 or end < 0:
        return []
    try:
        data = json.loads(text[start + len(PLAN_OPEN) : end])
    except ValueError:
        return []
    calls = data.get("calls") if isinstance(data, dict) else None
    return calls if isinstance(calls, list) else []


def build_body(
    *,
    issuer: str,
    job_id: Any,
    intake_project: str,
    human_id: int,
    script_revision: int,
    script_sha256: str,
    text: str,
) -> bytes:
    """Canonical intake body bytes (schema_version 1, no optional keys)."""
    body = canonical_json(
        {
            "schema_version": service_intake.SCHEMA_VERSION,
            "issuer": issuer,
            "request_id": intake_request_id(job_id),
            "project": intake_project,
            "human_id": int(human_id),
            "script_revision": str(script_revision),
            "script_sha256": script_sha256,
            "text": text,
        }
    ).encode("utf-8")
    if len(text) > service_intake.MAX_TEXT_CHARS or len(body) > service_intake.MAX_BODY_BYTES:
        raise BridgeError(
            413,
            "intake_request_too_large",
            "Request is too large for one service turn; submit fewer intents per request",
        )
    return body


def body_sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def parse_stored_body(body_text: str, expected_sha256: str) -> dict[str, Any] | None:
    """Verify stored canonical UTF-8 intake bytes against their digest and parse as JSON object."""
    if not isinstance(body_text, str) or not body_text or not is_valid_sha256(expected_sha256):
        return None
    raw = body_text.encode("utf-8")
    if not hmac.compare_digest(body_sha256(raw), expected_sha256):
        return None
    try:
        parsed = json.loads(body_text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    # Canonical digest must also match service_intake's canonical dict hash.
    if not hmac.compare_digest(service_intake.body_sha256(parsed), expected_sha256):
        return None
    return parsed


class SealedPlanError(PermissionError):
    """The sealed plan of a service turn could not be established; ``reason`` is a short non-secret code."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def sealed_plan_for_actor(actor: Any) -> list[dict[str, Any]]:
    """The exact ordered tool calls a verified bridge service turn was admitted to make.

    For a bot-side consumer (ergo-bots) to check a queue call against what the bridge sealed.
    Pure read: no writes, no tool execution. Any failure raises ``SealedPlanError`` with a short
    reason code; a partial or empty plan is never returned.
    """
    from django_ergo.conversation.models import ExternalServiceRequest

    if (
        getattr(actor, "kind", None) != "service"
        or getattr(actor, "basis", None) != "service"
        or getattr(actor, "is_super_admin", True) is not False
    ):
        raise SealedPlanError("not_service_actor")
    fields = ("service_request_id", "issuer_id", "project_id", "script_revision", "script_sha256", "bot_name")
    values = {name: getattr(actor, name, "") for name in fields}
    if any(not isinstance(v, str) or not v for v in values.values()):
        raise SealedPlanError("incomplete_actor")
    try:
        row = ExternalServiceRequest.objects.filter(pk=values["service_request_id"]).first()
    except Exception:  # malformed pk or ORM failure
        raise SealedPlanError("lookup_failed") from None
    if row is None:
        raise SealedPlanError("unknown_request")
    if (
        row.bot_name != values["bot_name"]
        or row.issuer_id != values["issuer_id"]
        or row.project_id != values["project_id"]
        or str(row.script_revision) != values["script_revision"]
        or row.script_sha256 != values["script_sha256"]
    ):
        raise SealedPlanError("binding_mismatch")
    try:
        sealed = is_valid_intake_row(row)
    except Exception:
        sealed = False
    if not sealed:
        raise SealedPlanError("seal_invalid")
    # Revocation: the issuer, its credential and the project binding must still be live in bot.yaml.
    try:
        from django_ergo.bots import webhooks

        registry = webhooks.get_registry()
        bot = registry.get(row.bot_name) if registry is not None and row.bot_name in registry else None
        issuer = (service_intake.live_issuers(bot) or {}).get(row.issuer_id) if bot is not None else None
    except Exception:
        issuer = None
    if (
        issuer is None
        or row.project_id not in issuer.projects
        or not issuer.credential_matches(row.auth_key_id or "", row.auth_cert_fingerprint or "")
    ):
        raise SealedPlanError("issuer_revoked")
    return _plan_for_row(row)


def _plan_for_row(row: Any) -> list[dict[str, Any]]:
    """The one plan validator: stored body hash, strict plan parse, matching bridge job, allowlist shape."""
    if not isinstance(row.body, dict):
        raise SealedPlanError("body_invalid")
    parsed = parse_stored_body(canonical_json(row.body), row.body_sha256)
    if parsed is None:
        raise SealedPlanError("body_hash_mismatch")
    text = parsed.get("text")
    plan = parse_plan(text) if isinstance(text, str) else []
    from ergonaut.apps.bots.models import StudioBridgeJob

    job = StudioBridgeJob.objects.filter(intake_request_id=row.request_id, service_id=row.issuer_id).first()
    if job is None:
        raise SealedPlanError("no_bridge_job")
    if job.status == StudioBridgeJob.Status.CLOSED_NO_WORK:
        raise SealedPlanError("job_closed")
    if (
        job.bot_name != row.bot_name
        or job.intake_body_sha256 != row.body_sha256
        or job.studio_project_id != row.project_id
        or job.script_content_sha256 != row.script_sha256
        or str(job.script_revision) != str(row.script_revision)
    ):
        raise SealedPlanError("job_mismatch")
    validate_plan_shape(plan, job.kind)
    return [dict(call) for call in plan]


def service_turn_tools(ctx: Any) -> list[str]:
    """``DJANGO_ERGO["SERVICE_TURN_TOOLS"]``: the planned queue tools of this service turn.

    A service turn loads no skills, so its sealed plan's tools are offered to the model directly.
    Only in the request's own dedicated session, only the tools the validated plan names; every
    call is still checked against the plan and the role policy when it runs. Empty on any doubt.
    """
    envelope = (getattr(ctx, "turn", None) or {}).get("service_actor")
    session_id = getattr(getattr(ctx, "session", None), "pk", None)
    if not isinstance(envelope, dict) or session_id is None:
        return []
    row = service_intake.verified_envelope_request({"service_actor": envelope})
    if row is None or row.session_id != session_id or row.bot_name != getattr(ctx.bot, "name", None):
        return []
    try:
        return [call["tool"] for call in _plan_for_row(row)]
    except SealedPlanError:
        return []


def revalidate_service_request(service_request_id: str, *, bot: Any) -> tuple[Any, list[dict[str, Any]]]:
    """Re-verify a stored service request from its id alone, for scheduled bot ticks.

    Loads the ``ExternalServiceRequest``, requires its runtime seal and ``row.bot_name == bot.name``,
    rebuilds the actor ONLY via ``service_intake.envelope_for_request`` +
    ``service_intake.verified_service_actor`` (live issuer, transport, credential, project, human role,
    policy version and hash are re-checked now; a stored actor dict is never trusted), and returns
    ``(VerifiedActor, plan calls)`` using the same plan validation as ``sealed_plan_for_actor``.
    Pure read; any failure raises ``SealedPlanError`` with a short non-secret reason code.
    """
    from django_ergo.bots.policy_review import VerifiedActor
    from django_ergo.conversation.models import ExternalServiceRequest

    if not isinstance(service_request_id, str) or not service_request_id or bot is None:
        raise SealedPlanError("incomplete_actor")
    try:
        row = ExternalServiceRequest.objects.filter(pk=service_request_id).first()
    except Exception:  # malformed pk or ORM failure
        raise SealedPlanError("lookup_failed") from None
    if row is None:
        raise SealedPlanError("unknown_request")
    if row.bot_name != getattr(bot, "name", None):
        raise SealedPlanError("binding_mismatch")
    try:
        sealed = is_valid_intake_row(row)
        env = service_intake.envelope_for_request(row) if sealed else {}
        check = service_intake.verified_service_actor(env.get("service_actor"), bot) if sealed else None
    except Exception:
        sealed, check = False, None
    if not sealed:
        raise SealedPlanError("seal_invalid")
    if check is None:
        raise SealedPlanError("issuer_revoked")
    actor = VerifiedActor(
        kind="service",
        actor_id=check.human_id,
        role=check.role,
        is_super_admin=False,
        basis="service",
        bot_name=check.bot_name,
        issuer_id=check.issuer_id,
        transport=check.transport,
        project_id=check.project_id,
        script_revision=check.script_revision,
        script_sha256=check.script_sha256,
        service_request_id=check.service_request_id,
        label=check.label,
        policy_version=check.policy_version,
        policy_sha256=check.policy_sha256,
    )
    # A service turn is never a super admin (the runtime builds it restricted, whatever the human's role).
    if (
        actor.is_super_admin is not False
        or actor.kind != "service"
        or actor.basis != "service"
        or check.service_request_id != str(row.pk)
        or check.issuer_id != row.issuer_id
        or check.project_id != row.project_id
        or check.script_revision != str(row.script_revision)
        or check.script_sha256 != row.script_sha256
    ):
        raise SealedPlanError("binding_mismatch")
    return actor, _plan_for_row(row)


def _expected_arg_keys(kind: str, tool: str) -> tuple[frozenset[str], frozenset[str]]:
    """(required keys, allowed keys) of one planned call's ``arguments``, mirroring ``build_plan``."""
    spec = _kinds.spec_for(kind)
    if tool == spec.enqueue_tool:
        required = {"items_json", *spec.enqueue_fixed_args}
        if spec.enqueue_takes_job:
            required.add("job")
        return frozenset(required), frozenset(required)
    if tool == spec.authorize_tool:
        keys = frozenset({"project", "episode", "intent_ids_json", "job"})
        return keys, keys
    keys = frozenset({"project", "episode", "enabled", "reason"})
    return keys, keys


def validate_plan_shape(plan: Any, kind: str) -> None:
    """Whole-plan validation against the bridge's own allowlist for ``kind``; raises ``SealedPlanError``."""
    if kind not in _kinds.KIND_SPECS:
        raise SealedPlanError("plan_invalid")
    spec = _kinds.spec_for(kind)
    if not isinstance(plan, list) or not plan:
        raise SealedPlanError("plan_invalid")
    order = [spec.enqueue_tool, spec.authorize_tool] + ([spec.auto_tool] if spec.auto_tool else [])
    seen: list[str] = []
    for call in plan:
        if not isinstance(call, dict) or set(call) != {"tool", "arguments"}:
            raise SealedPlanError("plan_invalid")
        tool, args = call["tool"], call["arguments"]
        if not isinstance(tool, str) or tool not in spec.tools or not isinstance(args, dict):
            raise SealedPlanError("plan_invalid")
        required, allowed = _expected_arg_keys(kind, tool)
        if set(args) != required or set(args) - allowed:
            raise SealedPlanError("plan_invalid")
        for key, value in args.items():
            if key == "enabled":
                if value is not True:
                    raise SealedPlanError("plan_invalid")
            elif not isinstance(value, str):
                raise SealedPlanError("plan_invalid")
        seen.append(tool)
    # Exactly the bridge's own order: enqueue first, then authorize, then (image only) auto; no repeats.
    if seen != order[: len(seen)] or seen[0] != spec.enqueue_tool:
        raise SealedPlanError("plan_invalid")


def is_valid_intake_row(row: Any) -> bool:
    """Verify an ``ExternalServiceRequest`` row's HMAC seal, body hash, live session bot, and bindings."""
    if row is None:
        return False
    env = service_intake.envelope_for_request(row)
    return isinstance(env, dict) and policy_review.UNTRUSTED_ENVELOPE_KEY not in env and "service_actor" in env


# Intake refusal codes -> bridge error (status is kept; codes are namespaced).
def admit(credential: VerifiedCredential, *, bot: Any, body: bytes) -> service_intake.AdmissionResult:
    """Admit the stored body for this authenticated credential (sync, ORM)."""
    return service_intake.admit_service_request(capability_for(credential), bot=bot, body=body)


def admission_error(result: service_intake.AdmissionResult) -> BridgeError:
    return BridgeError(
        result.status,
        f"intake_{result.code}",
        "Service intake refused the request" + (f": {result.detail}" if result.detail else ""),
    )


def outbox_status(credential: VerifiedCredential, *, bot: Any, issuer: str, request_id: str):
    """The intake outbox, read with this request's own authenticated credential."""
    return service_intake.service_request_status(
        capability_for(credential), bot=bot, issuer=issuer, request_id=request_id
    )
