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

from ergonaut.studio_bridge.config import BridgeError, VerifiedCredential, is_valid_sha256

TRANSPORT_NAME = "direct_tls"
REQUEST_ID_PREFIX = "studio-render-bridge:"
QUEUE_TOOLS = (
    "ryan_image_queue_enqueue",
    "ryan_image_queue_authorize_free",
    "ryan_image_queue_auto",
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


def capability_for(credential: VerifiedCredential) -> service_intake.TransportAuthentication:
    """A fresh single-use capability naming the credential the transport verified."""
    if not isinstance(credential, VerifiedCredential) or not credential.fingerprint:
        raise BridgeError(401, "unauthorized", "No transport-verified credential")
    return _transport_minter().authenticated(key_id=intake_key_id(credential))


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
) -> list[dict[str, Any]]:
    """The exact queue calls the service turn is asked to make, in order."""
    calls: list[dict[str, Any]] = [
        {
            "tool": "ryan_image_queue_enqueue",
            "arguments": {
                "items_json": canonical_json(queue_items),
                "job": source_job_label,
            },
        }
    ]
    if authorize_free:
        calls.append(
            {
                "tool": "ryan_image_queue_authorize_free",
                "arguments": {
                    "project": storytime_project,
                    "episode": episode,
                    "intent_ids_json": canonical_json([item["intent_id"] for item in queue_items]),
                    "job": source_job_label,
                },
            }
        )
        if enable_auto_drain:
            calls.append(
                {
                    "tool": "ryan_image_queue_auto",
                    "arguments": {
                        "project": storytime_project,
                        "episode": episode,
                        "enabled": True,
                        "reason": auto_reason,
                    },
                }
            )
    return calls


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def build_text(*, job_id: Any, studio_project_id: str, episode: str, handoff_id: str, plan: list[dict]) -> str:
    """The service turn's request text: a fixed instruction plus the exact plan."""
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
