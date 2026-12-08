"""Authenticated external service intake (``service_issuers``).

A trusted service (for example Storytime Studio) submits work for a bot on
behalf of a human who is already a configured user of that bot. This module
is the runtime half: config parsing, the transport capability, admission,
the sealed ``service_actor`` envelope, its live re-verification, and the
run of one real bot turn per request. The receiver (the HTTP endpoint that
authenticates the transport) lives elsewhere and talks to this module only
through the hook contract below. See ``docs/service-intake.md``.

Hook contract for a receiver
----------------------------

1. Once per process, register the transport name the receiver authenticates
   and keep the returned minter private::

       MINTER = register_service_transport("direct_tls")

   A name can be registered once; a second registration raises.

2. After (and only after) the transport is authenticated, mint a single-use
   capability naming the credential that was verified, and admit the raw
   body with it (sync; runs the ORM)::

       auth = MINTER.authenticated(cert_fingerprint="sha256:<64 hex>")
       # or MINTER.authenticated(key_id="storytime-studio:3f9a1c0d2b7e")
       result = admit_service_request(auth, bot="storytime", body=raw_bytes)
       return JsonResponse(result.payload(), status=result.status)

   ``admit_service_request`` accepts nothing else as proof of authentication:
   not a bool, a dict, request JSON, a copied or pickled capability, a
   capability minted for another transport, or one already used or older
   than ``CAPABILITY_TTL`` seconds.

3. Poll the result outbox with ``service_request_status(auth, bot=..,
   request_id=..)`` (a fresh capability per call), or read
   ``ExternalServiceRequest.response``.

What a service can never do: act as ``super_admin`` (a service turn is
always restricted, Lee included), choose the human's role, approve or
satisfy an approval, reach Telegram outside the project's explicitly bound
room, or run on a metered (paid) model route.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any

if TYPE_CHECKING:
    from django_ergo.bots.runtime import Bot

log = logging.getLogger(__name__)

PLUGIN_NAME = "service_intake"
SEAL_PURPOSE = "service-intake"
SCHEMA_VERSION = 1
MAX_BODY_BYTES = 64 * 1024
MAX_TEXT_CHARS = 16000
CAPABILITY_TTL = 60.0
MAX_KEY_ID_CHARS = 64
MAX_REFERENCES = 4
MIN_SECRET_LOOKING_CHARS = 24
BODY_KEYS_REQUIRED = frozenset(
    {
        "schema_version",
        "issuer",
        "request_id",
        "project",
        "human_id",
        "script_revision",
        "script_sha256",
        "text",
    }
)
BODY_KEYS_OPTIONAL = frozenset({"script_text"})
SERVICE_REFUSAL = (
    "Stopped before running: the service access this was submitted under has "
    "changed since (the issuer, its credential, the project binding, the "
    "requester's role or the policy changed). Nothing was run."
)
MIXED_REFUSAL = "Mixed service and Telegram provenance; not running it."

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class ServiceConfigError(ValueError):
    pass


# -- config ----------------------------------------------------------------------


@dataclass(frozen=True)
class ServiceProject:
    key: str
    humans: tuple[str, ...] | None = None  # None: any configured bot user
    outbox_room: str = ""  # an explicitly bound Telegram room, else none


@dataclass(frozen=True)
class ServiceIssuer:
    """One issuer. ``auth`` is a REFERENCE (a key id or a certificate
    fingerprint the transport verifies), never a token or key material."""

    issuer_id: str
    transport: str
    # Accepted credential references (several only to overlap a rotation).
    key_ids: tuple[str, ...] = ()
    cert_fingerprints: tuple[str, ...] = ()
    projects: dict[str, ServiceProject] = field(default_factory=dict)

    def credential_matches(self, key_id: str, cert_fingerprint: str) -> bool:
        if self.key_ids:
            return bool(key_id) and key_id in self.key_ids and not cert_fingerprint
        return (
            bool(cert_fingerprint)
            and normalize_fingerprint(cert_fingerprint) in self.cert_fingerprints
            and not key_id
        )


def normalize_fingerprint(value: Any) -> str:
    """``sha256:<64 lowercase hex>`` from common spellings, else ''."""
    if not isinstance(value, str):
        return ""
    text = value.strip().lower()
    text = text.removeprefix("sha256:").removeprefix("sha256/")
    text = text.replace(":", "").replace(" ", "")
    return f"sha256:{text}" if _HEX64.match(text) else ""


def _looks_like_secret(value: str) -> bool:
    from django_ergo.bots.policy_review import _random_looking

    # A reference may embed a short identifier (e.g. 12 hex of a verifier
    # digest); a long random-looking run is key material.
    return len(value) > MAX_KEY_ID_CHARS or any(
        len(part) >= MIN_SECRET_LOOKING_CHARS and _random_looking(part)
        for part in re.split(r"[:._-]", value)
    )


def parse_service_issuers(raw: Any) -> dict[str, ServiceIssuer]:  # noqa: C901, PLR0912, PLR0915
    """Parse the protected ``issuers`` block; fail closed on anything odd."""
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict):
        msg = "service_intake.issuers must be a mapping"
        raise ServiceConfigError(msg)
    issuers: dict[str, ServiceIssuer] = {}
    for raw_id, spec in raw.items():
        issuer_id = str(raw_id)
        if not _ID.match(issuer_id) or not isinstance(spec, dict):
            msg = f"service_intake issuer {issuer_id!r} is invalid"
            raise ServiceConfigError(msg)
        unknown = set(spec) - {"transport", "auth", "projects"}
        if unknown:
            msg = f"service_intake issuer {issuer_id!r}: unknown keys {sorted(unknown)}"
            raise ServiceConfigError(msg)
        transport = str(spec.get("transport") or "")
        if not _ID.match(transport):
            msg = f"service_intake issuer {issuer_id!r} needs a transport name"
            raise ServiceConfigError(msg)
        auth = spec.get("auth")
        if not isinstance(auth, dict) or set(auth) - {"key_id", "cert_fingerprint"}:
            bad = sorted(set(auth or {}) - {"key_id", "cert_fingerprint"})
            msg = (
                f"service_intake issuer {issuer_id!r}: auth takes only key_id or "
                f"cert_fingerprint (a reference, never a token){': ' if bad else ''}"
                f"{', '.join(bad)}"
            )
            raise ServiceConfigError(msg)
        key_ids = _references(auth.get("key_id"))
        fingerprints_raw = _references(auth.get("cert_fingerprint"))
        if bool(key_ids) == bool(fingerprints_raw):
            msg = f"service_intake issuer {issuer_id!r}: set exactly one of key_id, cert_fingerprint"
            raise ServiceConfigError(msg)
        if any(not _ID.match(k) or _looks_like_secret(k) for k in key_ids):
            msg = (
                f"service_intake issuer {issuer_id!r}: key_id must be a short "
                "reference name, not key material"
            )
            raise ServiceConfigError(msg)
        fingerprints = tuple(normalize_fingerprint(f) for f in fingerprints_raw)
        if not all(fingerprints):
            msg = f"service_intake issuer {issuer_id!r}: cert_fingerprint must be sha256:<64 hex>"
            raise ServiceConfigError(msg)
        projects_raw = spec.get("projects")
        if not isinstance(projects_raw, dict) or not projects_raw:
            msg = f"service_intake issuer {issuer_id!r} needs at least one project binding"
            raise ServiceConfigError(msg)
        projects: dict[str, ServiceProject] = {}
        for raw_key, raw_project in projects_raw.items():
            key = str(raw_key)
            project = raw_project or {}
            if not _ID.match(key) or not isinstance(project, dict):
                msg = f"service_intake issuer {issuer_id!r}: project {key!r} is invalid"
                raise ServiceConfigError(msg)
            if set(project) - {"humans", "outbox_room"}:
                msg = f"service_intake project {key!r}: unknown keys"
                raise ServiceConfigError(msg)
            humans = project.get("humans")
            if humans is not None:
                if not isinstance(humans, list) or not all(
                    _platform_id(h) for h in humans
                ):
                    msg = f"service_intake project {key!r}: humans must be numeric ids"
                    raise ServiceConfigError(msg)
                humans = tuple(_platform_id(h) for h in humans)
            projects[key] = ServiceProject(
                key=key,
                humans=humans,
                outbox_room=str(project.get("outbox_room") or ""),
            )
        issuers[issuer_id] = ServiceIssuer(
            issuer_id=issuer_id,
            transport=transport,
            key_ids=key_ids,
            cert_fingerprints=fingerprints,
            projects=projects,
        )
    return issuers


def _references(value: Any) -> tuple[str, ...]:
    """One reference or a list of them (rotation overlap), as strings."""
    if value in (None, "", []):
        return ()
    items = value if isinstance(value, list) else [value]
    if not all(isinstance(v, str) and v for v in items) or len(items) > MAX_REFERENCES:
        msg = "credential references must be non-empty strings (at most 4)"
        raise ServiceConfigError(msg)
    return tuple(items)


def _platform_id(value: Any) -> str:
    """A positive numeric platform user id as a string, else ''."""
    from django_ergo.bots.policy_review import ANONYMOUS_TELEGRAM_IDS

    if isinstance(value, bool):
        return ""
    text = str(value).strip() if isinstance(value, int | str) else ""
    if not text.isdigit() or int(text) <= 0 or text in ANONYMOUS_TELEGRAM_IDS:
        return ""
    return text


def _issuing_bot(bot: Bot | None, bot_name: str) -> Bot | None:
    if bot is None or not bot_name:
        return None
    if bot_name == getattr(bot, "name", None):
        return bot
    bots = getattr(getattr(bot, "registry", None), "bots", None)
    return bots.get(bot_name) if isinstance(bots, dict) else None


def live_issuers(bot: Bot | None) -> dict[str, ServiceIssuer]:
    """The bot's current issuers (re-read on every use; a reload replaces them)."""
    plugin_fn = getattr(bot, "plugin", None)
    plugin = plugin_fn(PLUGIN_NAME) if callable(plugin_fn) else None
    issuers = getattr(plugin, "issuers", None)
    return issuers if isinstance(issuers, dict) else {}


def _telegram(bot: Bot | None):
    plugin_fn = getattr(bot, "plugin", None)
    return plugin_fn("telegram") if callable(plugin_fn) else None


# -- transport capability ------------------------------------------------------------

_LOCK = threading.Lock()
_TRANSPORTS: dict[str, TransportMinter] = {}
_ISSUED: dict[int, TransportAuthentication] = {}
_MINT = object()


class TransportAuthentication:
    """Proof, in this process, that a registered transport authenticated a
    credential just now. Single use, short-lived, never copied or pickled;
    only ``TransportMinter.authenticated`` makes one that admission accepts."""

    __slots__ = ("cert_fingerprint", "issued_at", "key_id", "transport")

    def __init__(self, token, *, transport: str, key_id: str, cert_fingerprint: str):
        if token is not _MINT:
            msg = "TransportAuthentication is minted only by a registered transport"
            raise TypeError(msg)
        self.transport = transport
        self.key_id = key_id
        self.cert_fingerprint = cert_fingerprint
        self.issued_at = time.monotonic()

    def __copy__(self):
        msg = "A transport capability cannot be copied"
        raise TypeError(msg)

    def __deepcopy__(self, memo):
        msg = "A transport capability cannot be copied"
        raise TypeError(msg)

    def __reduce__(self):
        msg = "A transport capability cannot be pickled"
        raise TypeError(msg)

    def __repr__(self) -> str:
        return f"<TransportAuthentication {self.transport}>"


class TransportMinter:
    """Held privately by one receiver; mints capabilities for its transport."""

    __slots__ = ("transport",)

    def __init__(self, token, transport: str):
        if token is not _MINT:
            msg = "Use register_service_transport()"
            raise TypeError(msg)
        self.transport = transport

    def __copy__(self):
        msg = "A transport minter cannot be copied"
        raise TypeError(msg)

    __deepcopy__ = __copy__  # type: ignore[assignment]

    def __reduce__(self):
        msg = "A transport minter cannot be pickled"
        raise TypeError(msg)

    def authenticated(
        self, *, key_id: str = "", cert_fingerprint: str = ""
    ) -> TransportAuthentication:
        """Call only after the transport verified this credential."""
        if _TRANSPORTS.get(self.transport) is not self:
            msg = "This minter is not the registered one for its transport"
            raise PermissionError(msg)
        key_id = str(key_id or "")
        fingerprint = (
            normalize_fingerprint(cert_fingerprint) if cert_fingerprint else ""
        )
        if (
            bool(key_id) == bool(fingerprint)
            or (cert_fingerprint and not fingerprint)
            or (key_id and not _ID.match(key_id))
        ):
            msg = "Name exactly one verified credential: key_id or cert_fingerprint"
            raise ValueError(msg)
        cap = TransportAuthentication(
            _MINT,
            transport=self.transport,
            key_id=key_id,
            cert_fingerprint=fingerprint,
        )
        now = time.monotonic()
        with _LOCK:
            for stale in [
                k for k, v in _ISSUED.items() if now - v.issued_at > CAPABILITY_TTL
            ]:
                _ISSUED.pop(stale, None)
            _ISSUED[id(cap)] = cap
        return cap


def register_service_transport(name: str) -> TransportMinter:
    """Register a receiver's transport once per process; keep the minter private."""
    if not isinstance(name, str) or not _ID.match(name):
        msg = f"Invalid transport name {name!r}"
        raise ValueError(msg)
    with _LOCK:
        if name in _TRANSPORTS:
            msg = f"Service transport {name!r} is already registered"
            raise PermissionError(msg)
        minter = TransportMinter(_MINT, name)
        _TRANSPORTS[name] = minter
        return minter


def _consume(auth: Any) -> TransportAuthentication | None:
    """The capability if it is a live, unused one this process minted."""
    if type(auth) is not TransportAuthentication:
        return None
    with _LOCK:
        issued = _ISSUED.pop(id(auth), None)
    if issued is not auth:
        return None
    if time.monotonic() - auth.issued_at > CAPABILITY_TTL:
        return None
    if auth.transport not in _TRANSPORTS:
        return None
    return auth


def _reset_transports_for_tests() -> None:
    with _LOCK:
        _TRANSPORTS.clear()
        _ISSUED.clear()


# -- envelope -------------------------------------------------------------------------


def _binding(env: dict) -> dict:
    handoff = env.get("handoff") if isinstance(env.get("handoff"), dict) else {}
    return {
        "bot": str(env.get("bot_name") or ""),
        "request": str(handoff.get("service_request") or ""),
        "session": str(handoff.get("session_id") or ""),
        "body": str(handoff.get("body_sha256") or ""),
    }


def _seal(env: dict) -> str:
    from django_ergo.bots.policy_review import _seal_envelope

    unsealed = {k: v for k, v in env.items() if k != "seal"}
    return _seal_envelope(
        {"service_actor": unsealed}, purpose=SEAL_PURPOSE, binding=_binding(unsealed)
    )


def _seal_ok(env: dict) -> bool:
    from django_ergo.bots.policy_review import verify_envelope_signature

    unsealed = {k: v for k, v in env.items() if k != "seal"}
    return verify_envelope_signature(
        {"service_actor": unsealed},
        env.get("seal"),
        purpose=SEAL_PURPOSE,
        binding=_binding(unsealed),
    )


@dataclass(frozen=True)
class ServiceActorCheck:
    """A ``service_actor`` that verified against the issuing bot's live config."""

    human_id: str
    role: str
    label: str
    bot_name: str
    issuer_id: str
    transport: str
    project_id: str
    script_revision: str
    script_sha256: str
    service_request_id: str
    policy_version: str
    policy_sha256: str


def verified_service_actor(  # noqa: C901, PLR0911
    raw: Any, bot: Bot | None
) -> ServiceActorCheck | None:
    """Re-validate a persisted ``service_actor`` on every use (no ORM).

    The runtime seal must verify (so the envelope is exactly what admission
    wrote for that request, session and body), and the issuing bot's LIVE
    config must still name the issuer with the same transport and credential
    reference, still bind the project (and the human, if listed), still
    configure the human with exactly this role, and still have the same role
    policy version and hash. Anything else fails closed.
    """
    from django_ergo.bots.policy_review import RolePolicy

    if not isinstance(raw, dict):
        return None
    if (
        type(raw.get("schema_version")) is not int
        or raw.get("schema_version") != SCHEMA_VERSION
        or raw.get("verified") is not True
        or raw.get("basis") != "service"
    ):
        return None
    if not _seal_ok(raw):
        return None
    issuer = raw.get("issuer") if isinstance(raw.get("issuer"), dict) else {}
    human = raw.get("human_actor") if isinstance(raw.get("human_actor"), dict) else {}
    handoff = raw.get("handoff") if isinstance(raw.get("handoff"), dict) else {}
    bot_name = str(raw.get("bot_name") or "")
    issuing = _issuing_bot(bot, bot_name)
    if issuing is None:
        return None
    live = live_issuers(issuing).get(str(issuer.get("service_id") or ""))
    if live is None or issuer.get("kind") != "service":
        return None
    if live.transport != issuer.get("transport") or not live.credential_matches(
        str(issuer.get("key_id") or ""), str(issuer.get("cert_fingerprint") or "")
    ):
        return None
    project = live.projects.get(str(handoff.get("project_id") or ""))
    if project is None:
        return None
    human_id = _platform_id(human.get("actor_id"))
    role = str(human.get("role") or "")
    if not human_id or not role or human.get("kind") != "telegram_user":
        return None
    if project.humans is not None and human_id not in project.humans:
        return None
    telegram = _telegram(issuing)
    entry_for = getattr(telegram, "user_entry_for", None)
    entry = entry_for(human_id) if callable(entry_for) else None
    if entry is None or entry.role != role:
        return None
    policy = getattr(telegram, "policy", None)
    if not isinstance(policy, RolePolicy) or role not in policy.roles:
        return None
    if (
        raw.get("policy_version") != policy.version
        or raw.get("policy_sha256") != policy.sha256
    ):
        return None
    return ServiceActorCheck(
        human_id=human_id,
        role=role,
        label=str(entry.label or human_id),
        bot_name=bot_name,
        issuer_id=live.issuer_id,
        transport=live.transport,
        project_id=project.key,
        script_revision=str(handoff.get("script_revision") or ""),
        script_sha256=str(handoff.get("script_sha256") or ""),
        service_request_id=str(handoff.get("service_request") or ""),
        policy_version=policy.version,
        policy_sha256=policy.sha256,
    )


def service_refusal(env: dict, bot: Bot | None) -> str:
    """Why work carrying a ``service_actor`` must not run now ('' if it may)."""
    if "telegram_actor" in env or "telegram_reply_target" in env:
        return MIXED_REFUSAL
    if verified_service_actor(env.get("service_actor"), bot) is None:
        return SERVICE_REFUSAL
    return ""


def envelope_for_request(row) -> dict:
    """The verified ``{"service_actor": ...}`` of a stored request, else the
    fail-closed integrity marker (runtime use: ``TrustedEnvelope``)."""
    from django_ergo.bots.policy_review import untrusted_envelope

    env = row.envelope if isinstance(row.envelope, dict) else {}
    handoff = env.get("handoff") if isinstance(env.get("handoff"), dict) else {}
    if (
        not _seal_ok(env)
        or str(handoff.get("service_request") or "") != str(row.pk)
        or str(handoff.get("session_id") or "") != str(row.session_id)
        or handoff.get("body_sha256") != row.body_sha256
        or not isinstance(row.body, dict)
        or body_sha256(row.body) != row.body_sha256
        or env.get("bot_name") != row.bot_name
    ):
        return untrusted_envelope("service_request_seal", request=str(row.pk))
    return {"service_actor": json.loads(json.dumps(env))}


# -- spend ----------------------------------------------------------------------------


def service_spend_problem(bot: Bot, session, engine) -> str:
    """Why a service turn may not use this engine ('' if it may). Runs the ORM.

    Stricter than ordinary turns: the bridge is free-only. The route checked is
    the one this engine was built for (``Bot.make_engine`` records it), never a
    second selection. It must be a providers.yaml provider billed as a
    subscription, with no spend guard; a metered route, a private pool, a
    delegate engine, an unknown provider or the legacy default engine (an API
    key) is refused before anything is sent.
    """
    if getattr(engine, "spend_guard", None) is not None:
        return "service requests run only on free (subscription) routes; this route is metered"
    spec = getattr(engine, "_ergo_engine_spec", None)
    config = getattr(spec, "config", None)
    if not isinstance(config, dict):
        return "service requests could not verify the route this turn selected"
    providers = getattr(getattr(bot, "providers", None), "providers", None) or {}
    provider = providers.get(str(config.get("provider") or ""))
    if provider is None or getattr(provider, "metered", True):
        return (
            "service requests run only on free (subscription) providers.yaml routes; "
            "this bot's route is not one"
        )
    return ""


# -- admission ------------------------------------------------------------------------


@dataclass(frozen=True)
class AdmissionResult:
    """What the receiver answers. ``status`` is the HTTP status to return."""

    status: int
    code: str
    created: bool = False
    request: Any = None
    detail: str = ""

    def payload(self) -> dict:
        out: dict[str, Any] = {"code": self.code}
        if self.detail:
            out["detail"] = self.detail
        if self.request is not None:
            out.update(
                id=str(self.request.pk),
                request_id=self.request.request_id,
                status=self.request.status,
                body_sha256=self.request.body_sha256,
            )
        return out


def _deny(status: int, code: str, detail: str = "") -> AdmissionResult:
    return AdmissionResult(status=status, code=code, detail=detail)


def _parse_body(body: Any) -> tuple[dict | None, AdmissionResult | None]:  # noqa: C901, PLR0911, PLR0912
    if isinstance(body, str):
        body = body.encode()
    if not isinstance(body, bytes | bytearray):
        return None, _deny(400, "invalid_body", "body must be raw JSON bytes")
    if len(body) > MAX_BODY_BYTES:
        return None, _deny(413, "body_too_large")
    try:
        data = json.loads(bytes(body).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, _deny(400, "invalid_json")
    if not isinstance(data, dict):
        return None, _deny(400, "invalid_body", "body must be a JSON object")
    keys = set(data)
    if missing := BODY_KEYS_REQUIRED - keys:
        return None, _deny(400, "missing_fields", ", ".join(sorted(missing)))
    if unknown := keys - BODY_KEYS_REQUIRED - BODY_KEYS_OPTIONAL:
        # e.g. role, approve, decisions, telegram_actor: never accepted
        return None, _deny(400, "unknown_fields", ", ".join(sorted(unknown)))
    if (
        type(data["schema_version"]) is not int
        or data["schema_version"] != SCHEMA_VERSION
    ):
        return None, _deny(400, "unsupported_schema_version")
    for key in ("issuer", "request_id", "project", "script_revision"):
        if not isinstance(data[key], str) or not _ID.match(data[key]):
            return None, _deny(400, "invalid_field", key)
    if not isinstance(data["script_sha256"], str) or not _HEX64.match(
        data["script_sha256"]
    ):
        return None, _deny(400, "invalid_field", "script_sha256")
    if not _platform_id(data["human_id"]) or isinstance(data["human_id"], float):
        return None, _deny(400, "invalid_field", "human_id")
    text = data["text"]
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
        return None, _deny(400, "invalid_field", "text")
    if "script_text" in data:
        script = data["script_text"]
        if not isinstance(script, str) or (
            hashlib.sha256(script.encode()).hexdigest() != data["script_sha256"]
        ):
            return None, _deny(400, "script_hash_mismatch")
    return data, None


def body_sha256(data: dict) -> str:
    canonical = json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _find_bot(bot: Any, registry=None) -> Bot | None:
    if not isinstance(bot, str):
        return bot
    from django_ergo.bots.background import find_bot

    try:
        return find_bot(bot, registry)
    except LookupError:
        return None


def admit_service_request(  # noqa: C901, PLR0911, PLR0912
    auth: TransportAuthentication, *, bot: str | Bot, body: bytes | str, registry=None
) -> AdmissionResult:
    """Admit one authenticated service submission (sync; runs the ORM).

    Callable only with a fresh capability from a registered transport (see
    the module docstring). Writes the append-only ``ExternalServiceRequest``
    and its sealed ``service_actor`` envelope, and queues one real bot turn in
    the issuer/project's dedicated session. Repeating a ``request_id`` with the
    same body returns the existing row (200) and starts nothing; a different
    body is a 409 conflict.
    """
    cap = _consume(auth)
    if cap is None:
        return _deny(401, "unauthenticated_transport")
    data, error = _parse_body(body)
    if error is not None:
        return error
    target = _find_bot(bot, registry)
    issuers = live_issuers(target)
    if target is None or not issuers:
        return _deny(404, "unknown_bot")
    issuer = issuers.get(data["issuer"])
    if issuer is None:
        return _deny(403, "unknown_issuer")
    if issuer.transport != cap.transport or not issuer.credential_matches(
        cap.key_id, cap.cert_fingerprint
    ):
        # The transport authenticated some other credential (another issuer's,
        # a rotated one, or another transport's): never this issuer.
        return _deny(403, "issuer_credential_mismatch")
    project = issuer.projects.get(data["project"])
    if project is None:
        return _deny(403, "project_not_bound")
    human_id = _platform_id(data["human_id"])
    if project.humans is not None and human_id not in project.humans:
        return _deny(403, "human_not_bound")
    telegram = _telegram(target)
    from django_ergo.bots.policy_review import RolePolicy

    policy = getattr(telegram, "policy", None)
    if not isinstance(policy, RolePolicy):
        return _deny(503, "policy_not_configured")
    entry_for = getattr(telegram, "user_entry_for", None)
    entry = entry_for(human_id) if callable(entry_for) else None
    if entry is None or entry.role not in policy.roles:
        return _deny(403, "unknown_human")
    digest = body_sha256(data)
    existing = _existing(target.name, issuer.issuer_id, data["request_id"])
    if existing is not None:
        return _duplicate(existing, digest)
    from django.db import IntegrityError

    try:
        row = _create(target, issuer, project, data, digest, entry, policy, cap)
    except IntegrityError:
        # A concurrent admission of the same id won the unique constraint.
        existing = _existing(target.name, issuer.issuer_id, data["request_id"])
        if existing is None:
            raise
        return _duplicate(existing, digest)
    except _NoOwnerError:
        return _deny(503, "no_session_owner")
    return AdmissionResult(status=201, code="admitted", created=True, request=row)


class _NoOwnerError(Exception):
    pass


def _existing(bot_name: str, issuer_id: str, request_id: str):
    from django_ergo.conversation.models import ExternalServiceRequest

    return ExternalServiceRequest.objects.filter(
        bot_name=bot_name, issuer_id=issuer_id, request_id=request_id
    ).first()


def _duplicate(existing, digest: str) -> AdmissionResult:
    if existing.body_sha256 != digest:
        return AdmissionResult(
            status=409,
            code="request_id_conflict",
            request=None,
            detail="this request_id was already admitted with a different body",
        )
    return AdmissionResult(status=200, code="duplicate", request=existing)


def _create(bot, issuer, project, data, digest, entry, policy, cap):  # noqa: PLR0913
    import uuid

    from django.db import transaction

    from django_ergo.conversation.models import ExternalServiceRequest

    with transaction.atomic():
        session = _dedicated_session(bot, issuer.issuer_id, project.key)
        row = ExternalServiceRequest(
            id=uuid.uuid4(),
            bot_name=bot.name,
            issuer_id=issuer.issuer_id,
            transport=cap.transport,
            auth_key_id=cap.key_id,
            auth_cert_fingerprint=cap.cert_fingerprint,
            request_id=data["request_id"],
            body_sha256=digest,
            body=data,
            human_platform_id=entry.telegram_id,
            human_role=entry.role,
            project_id=project.key,
            script_revision=data["script_revision"],
            script_sha256=data["script_sha256"],
            policy_version=policy.version,
            policy_sha256=policy.sha256,
            session=session,
            outbox_target=_outbox_target(bot, project),
        )
        env = {
            "schema_version": SCHEMA_VERSION,
            "verified": True,
            "basis": "service",
            "bot_name": bot.name,
            "issuer": {
                "kind": "service",
                "service_id": issuer.issuer_id,
                "transport": cap.transport,
                "authenticated_by": cap.transport,
                "key_id": cap.key_id,
                "cert_fingerprint": cap.cert_fingerprint,
            },
            "human_actor": {
                "kind": "telegram_user",
                "actor_id": entry.telegram_id,
                "role": entry.role,
                "verified": True,
            },
            "handoff": {
                "service_request": str(row.pk),
                "request_id": data["request_id"],
                "session_id": str(session.pk),
                "project_id": project.key,
                "script_revision": data["script_revision"],
                "script_sha256": data["script_sha256"],
                "body_sha256": digest,
                "batch_size": 1,
            },
            "policy_version": policy.version,
            "policy_sha256": policy.sha256,
        }
        env["seal"] = _seal(env)
        row.envelope = env
        with transaction.atomic():  # savepoint: a unique clash leaves the outer usable
            row.save(force_insert=True)
        rid = str(row.pk)
        transaction.on_commit(lambda: dispatch_service_request(rid))
    return row


def _outbox_target(bot, project: ServiceProject) -> dict:
    """The explicitly bound Telegram room for results, if the project names one."""
    if not project.outbox_room:
        return {}
    telegram = _telegram(bot)
    room = (getattr(telegram, "rooms", None) or {}).get(project.outbox_room)
    if room is None:
        return {}
    return {
        "channel": "telegram",
        "room_id": room.key,
        "chat_id": telegram.room_active_chat_id(room),
    }


def _dedicated_session(bot, issuer_id: str, project_id: str):
    """The one session per (issuer, project); created under the owner's lock."""
    from asgiref.sync import async_to_sync
    from django.contrib.auth import get_user_model

    telegram = _telegram(bot)
    owner = async_to_sync(telegram.thread_owner)() if telegram is not None else None
    if owner is None:
        raise _NoOwnerError
    get_user_model().objects.select_for_update().get(pk=owner.pk)
    found = (
        bot.sessions()
        .filter(
            metadata__service_intake__issuer=issuer_id,
            metadata__service_intake__project=project_id,
        )
        .order_by("created_at")
        .first()
    )
    if found is not None:
        return found
    return async_to_sync(bot.create_session)(
        owner,
        parent=async_to_sync(bot.root_session)(owner),
        title=f"Service: {issuer_id} / {project_id}",
        metadata={"service_intake": {"issuer": issuer_id, "project": project_id}},
    )


def service_request_status(
    auth: TransportAuthentication,
    *,
    bot: str | Bot,
    issuer: str,
    request_id: str,
    registry=None,
) -> AdmissionResult:
    """The outbox of one request, for its own authenticated issuer only."""
    cap = _consume(auth)
    if cap is None:
        return _deny(401, "unauthenticated_transport")
    target = _find_bot(bot, registry)
    live = live_issuers(target).get(str(issuer))
    if target is None or live is None:
        return _deny(404, "unknown_issuer")
    if live.transport != cap.transport or not live.credential_matches(
        cap.key_id, cap.cert_fingerprint
    ):
        return _deny(403, "issuer_credential_mismatch")
    row = _existing(target.name, live.issuer_id, str(request_id))
    if row is None:
        return _deny(404, "unknown_request")
    if row.project_id not in live.projects:
        return _deny(403, "project_not_bound")
    return AdmissionResult(
        status=200,
        code="status",
        request=row,
        detail=json.dumps(row.response or {}, default=str),
    )


# -- running ----------------------------------------------------------------------


def dispatch_service_request(request_pk: str) -> None:
    """Run the request's turn: ``DJANGO_ERGO["SERVICE_REQUEST_RUNNER"]`` (a
    broker task), else a background thread."""
    from django_ergo.settings import api_settings

    runner = getattr(api_settings, "SERVICE_REQUEST_RUNNER", None)
    if runner is not None:
        runner(request_pk)
        return
    threading.Thread(
        target=_run_in_thread,
        args=(request_pk,),
        daemon=True,
        name=f"service-request-{request_pk}",
    ).start()


def _run_in_thread(request_pk: str) -> None:
    from django.db import close_old_connections

    try:
        run_service_request(request_pk)
    except Exception:
        log.exception("Service request %s failed to run", request_pk)
    finally:
        close_old_connections()


def _claim(request_pk: str):
    from django.db import transaction

    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import ExternalServiceRequestStatus as S

    with transaction.atomic():
        row = ExternalServiceRequest.objects.filter(pk=request_pk).first()
        if row is None or row.status != S.ADMITTED:
            return None
        ConversationSession.objects.select_for_update().get(pk=row.session_id)
        row = ExternalServiceRequest.objects.select_for_update().get(pk=request_pk)
        if row.status != S.ADMITTED:
            return None
        if ExternalServiceRequest.objects.filter(
            session_id=row.session_id, status__in=(S.RUNNING, S.AWAITING_APPROVAL)
        ).exists():
            # One open turn per dedicated session: a parked request's resume
            # never interleaves with the next request; settling it drains.
            return None
        ExternalServiceRequest.objects.filter(pk=row.pk).update(status=S.RUNNING)
        row.status = S.RUNNING
        return row


def run_service_request(request_pk: str, registry=None) -> str:
    """Run one admitted request as a real bot turn (sync). Returns its status."""
    from asgiref.sync import async_to_sync

    from django_ergo.bots.policy_review import TrustedEnvelope
    from django_ergo.bots.policy_review import envelope_refusal
    from django_ergo.conversation.models import ExternalServiceRequestStatus as S

    row = _claim(str(request_pk))
    if row is None:
        return ""
    try:
        bot = _find_bot(row.bot_name, registry)
        if bot is None:
            settle(row.pk, S.FAILED, {"status": "failed", "error": "bot not loaded"})
            return S.FAILED
        env = TrustedEnvelope.for_service_request(row).verified_dict(row.session)
        if refusal := envelope_refusal(env, bot):
            settle(
                row.pk,
                S.REFUSED,
                {"status": "refused", "reason": refusal},
                bot=bot,
                error=refusal,
            )
            return S.REFUSED
        session = row.session
        actor = env["service_actor"]
        metadata = {
            **env,
            "message_provenance": {
                "kind": "service",
                "service_request": str(row.pk),
                "issuer": row.issuer_id,
                "project_id": row.project_id,
                "script_revision": row.script_revision,
                "script_sha256": row.script_sha256,
                "origin": {
                    "label": f"service {row.issuer_id} / {row.project_id}",
                    "timestamp": row.received_at.isoformat(),
                    "message_id": row.request_id,
                },
            },
        }
        author = {
            "kind": "service_request",
            "ref": str(row.pk),
            "display_name": (
                f"{row.issuer_id} for {actor['human_actor']['actor_id']} "
                f"({actor['human_actor']['role']})"
            ),
            "issuer": row.issuer_id,
            "human_platform_id": row.human_platform_id,
        }
        try:
            async_to_sync(bot.ask)(
                session, row.body["text"], author=author, turn_metadata=metadata
            )
        except Exception as exc:  # noqa: BLE001 — recorded in the outbox
            detail = str(exc)[:500] or type(exc).__name__
            settle(
                row.pk,
                S.FAILED,
                {"status": "failed", "error": detail},
                bot=bot,
                error=detail,
            )
            return S.FAILED
        # The plugin's after_turn recorded the outcome; a turn that ended in
        # neither (no plugin outcome) is settled from its call.
        return reconcile(row.pk, bot=bot)
    finally:
        _drain(row.session_id)


def _drain(session_id) -> None:
    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import ExternalServiceRequestStatus as S

    nxt = (
        ExternalServiceRequest.objects.filter(session_id=session_id, status=S.ADMITTED)
        .order_by("received_at")
        .values_list("pk", flat=True)
        .first()
    )
    if nxt is not None:
        dispatch_service_request(str(nxt))


# -- outbox ----------------------------------------------------------------------------

_OPEN = ("running", "awaiting_approval")


_TERMINAL = ("completed", "failed", "refused")


def settle(  # noqa: PLR0913
    request_pk,
    status: str,
    response: dict,
    *,
    bot=None,
    call=None,
    error: str = "",
    from_states: tuple[str, ...] = _OPEN,
) -> bool:
    """Record a request's outcome in its durable outbox (conditional update).

    A terminal outcome is posted to the bound room (``post_outbox``, which
    re-checks the binding) and frees the dedicated session for its next
    admitted request."""
    from django.utils import timezone

    from django_ergo.conversation.models import ExternalServiceRequest

    fields: dict[str, Any] = {
        "status": status,
        "response": {**response, "at": timezone.now().isoformat()},
        "error": error[:2000],
    }
    if call is not None:
        fields["call"] = call
    updated = ExternalServiceRequest.objects.filter(
        pk=request_pk, status__in=from_states
    ).update(**fields)
    if updated and status in _TERMINAL:
        if bot is not None:
            post_outbox(request_pk, bot)
        session_id = (
            ExternalServiceRequest.objects.filter(pk=request_pk)
            .values_list("session_id", flat=True)
            .first()
        )
        if session_id is not None:
            _drain(session_id)
    return bool(updated)


def live_refusal(row, bot) -> str:
    """Why a stored request may no longer act now ('' if it may): the live
    issuer, credential, project, human, role and policy, re-read (sync)."""
    from django_ergo.bots.policy_review import INTEGRITY_REFUSAL
    from django_ergo.bots.policy_review import TrustedEnvelope
    from django_ergo.bots.policy_review import envelope_refusal

    if row is None or bot is None:
        return SERVICE_REFUSAL
    try:
        env = TrustedEnvelope.for_service_request(row).verified_dict(row.session)
    except ValueError:
        return INTEGRITY_REFUSAL
    return envelope_refusal(env, bot) or ""


def outbox_text(row) -> str:
    response = row.response or {}
    head = f"[{row.issuer_id} / {row.project_id} · request {row.request_id}]"
    if row.status == "completed":
        return f"{head}\n{response.get('text') or '(no text)'}"
    if row.status == "refused":
        return f"{head} refused: {response.get('reason') or row.error}"
    return f"{head} failed: {response.get('error') or row.error or 'unknown error'}"


def _live_room_target(bot, row) -> dict | None:
    """The bound room, only if the live config still binds this exact room to
    the request's issuer (same transport and credential) and project."""
    if bot is None or getattr(bot, "name", None) != row.bot_name:
        return None
    issuer = live_issuers(bot).get(row.issuer_id)
    if issuer is None or issuer.transport != row.transport:
        return None
    if not issuer.credential_matches(
        row.auth_key_id or None, row.auth_cert_fingerprint or None
    ):
        return None
    project = issuer.projects.get(row.project_id)
    if project is None:
        return None
    live = _outbox_target(bot, project)
    stored = row.outbox_target or {}
    if (
        not live
        or live.get("room_id") != stored.get("room_id")
        or str(live.get("chat_id")) != str(stored.get("chat_id"))
    ):
        return None
    return {"chat_id": int(live["chat_id"]), "room_id": live.get("room_id")}


def _outbox_key(row) -> str:
    return (
        "service:" + hashlib.sha256(f"{row.pk}:{row.status}".encode()).hexdigest()[:40]
    )


def mark_service_notice_posted(request_pk: str, notice_key: str) -> None:
    """Monotonically advance a request's outbox to ``posted`` for its notice."""
    from django_ergo.conversation.models import ExternalServiceRequest

    ExternalServiceRequest.objects.filter(
        pk=request_pk,
        outbox_notice_key=notice_key,
        outbox_state__in=("", "due"),
    ).update(outbox_state="posted")


def _withhold_service_notice(request_pk: str, notice_key: str) -> None:
    from django_ergo.conversation.models import ExternalServiceRequest

    ExternalServiceRequest.objects.filter(
        pk=request_pk,
        outbox_notice_key=notice_key,
        outbox_state__in=("", "due"),
    ).update(outbox_state="withheld")


def verify_service_notice_delivery(  # noqa: C901, PLR0911, PLR0912
    bot, notice_key: str, target: dict | None
) -> tuple[bool, str | None]:
    """Re-verify a ``TelegramNotice`` before sending if it is a service notice.

    Returns ``(allowed, request_pk_or_none)``. Non-service notices return
    ``(True, None)``. Service notices fail closed whenever the originating
    ``ExternalServiceRequest`` cannot be verified, the live issuer/credential/
    project/room binding no longer matches the target, or (for completed
    results) ``live_refusal`` fails; revoked outbox rows are marked
    ``withheld`` (never downgrading ``posted``).
    """
    from django.core.exceptions import ValidationError

    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import TelegramNotice

    notice = TelegramNotice.objects.filter(notice_key=notice_key).first()
    stored_target = (
        notice.notice_target
        if notice is not None and isinstance(notice.notice_target, dict)
        else {}
    )
    passed_target = target if isinstance(target, dict) else {}
    is_service = (
        (notice is not None and notice.kind == "service")
        or notice_key.startswith(("service:", "service-refusal:"))
        or "service_request" in stored_target
        or "service_request" in passed_target
    )
    if not is_service:
        return True, None

    def _reject(row_pk: str | None = None) -> tuple[bool, str | None]:
        if row_pk is not None:
            _withhold_service_notice(row_pk, notice_key)
        return False, row_pk

    req_id = str(
        stored_target.get("service_request")
        or passed_target.get("service_request")
        or ""
    )
    row = None
    if req_id:
        try:
            row = (
                ExternalServiceRequest.objects.select_related("session")
                .filter(pk=req_id)
                .first()
            )
        except (ValueError, ValidationError):
            return _reject()
    elif notice_key.startswith("service:"):
        row = (
            ExternalServiceRequest.objects.select_related("session")
            .filter(outbox_notice_key=notice_key)
            .first()
        )
    if row is None:
        return _reject()
    row_pk = str(row.pk)
    if bot is None or getattr(bot, "name", None) != row.bot_name:
        return False, None
    is_followup_refusal = notice_key.startswith("service-refusal:")
    if notice_key.startswith("service:"):
        if (
            row.status not in _TERMINAL
            or row.outbox_notice_key != notice_key
            or notice_key != _outbox_key(row)
        ):
            return _reject(row_pk)
    elif not is_followup_refusal:
        return _reject(row_pk)
    room_target = _live_room_target(bot, row)
    if room_target is None or not passed_target:
        return _reject(row_pk)
    for candidate in (t for t in (stored_target, passed_target) if t):
        if str(candidate.get("chat_id")) != str(room_target["chat_id"]) or (
            candidate.get("room_id") != room_target.get("room_id")
        ):
            return _reject(row_pk)
    service_status = str(
        stored_target.get("service_status") or passed_target.get("service_status") or ""
    )
    if not is_followup_refusal and (
        row.status == "completed" or service_status == "completed"
    ):
        if live_refusal(row, bot):
            return _reject(row_pk)
    return True, row_pk


def post_outbox(request_pk, bot) -> None:
    """Post a settled result to the project's explicitly bound Telegram room.

    The binding is re-checked live first: a removed issuer, rotated
    credential, unbound project or changed room withholds the post (the
    outbox row stays the record). Completed results also re-check live human,
    role, policy, seal and body integrity before recording or posting;
    refusal/failure notices may still reach an unchanged bound room. The
    durable ``TelegramNotice`` row is created in the same transaction that
    claims the post, so a crash or a failed send leaves a notice the Telegram
    sweep retries (with live verification before every send); a request with
    no notice yet is recovered by ``sweep_service_requests``. Posting twice
    sends once, and ``outbox_state`` never downgrades from ``posted``."""
    from asgiref.sync import async_to_sync
    from django.db import transaction

    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import TelegramNotice

    row = (
        ExternalServiceRequest.objects.select_related("session")
        .filter(pk=request_pk)
        .first()
    )
    if row is None or row.status not in _TERMINAL:
        return
    target = row.outbox_target or {}
    if target.get("channel") != "telegram" or target.get("chat_id") is None:
        ExternalServiceRequest.objects.filter(pk=row.pk, outbox_state="").update(
            outbox_state="stored"
        )
        return
    telegram = _telegram(bot)
    record = getattr(telegram, "record_notice", None)
    post = getattr(telegram, "post_runtime_notice", None)
    if (
        not callable(record)
        or not callable(post)
        or getattr(bot, "name", None) != row.bot_name
    ):
        return  # not loaded here; the sweep retries with the bot loaded
    room_target = _live_room_target(bot, row)
    if room_target is None or (row.status == "completed" and live_refusal(row, bot)):
        ExternalServiceRequest.objects.filter(
            pk=row.pk, outbox_state__in=("", "due")
        ).update(outbox_state="withheld")
        if row.outbox_notice_key:
            TelegramNotice.objects.filter(
                notice_key=row.outbox_notice_key, notice__in=("due", "followup_due")
            ).update(notice="failed")
        return
    key = _outbox_key(row)
    text = outbox_text(row)
    notice_target = {
        **room_target,
        "service_request": str(row.pk),
        "service_status": row.status,
    }
    with transaction.atomic():
        claimed = (
            ExternalServiceRequest.objects.filter(
                pk=row.pk, status=row.status, outbox_state__in=("", "due")
            )
            .filter(outbox_notice_key__in=("", key))
            .update(outbox_notice_key=key, outbox_state="due")
        )
        if not claimed:
            return
        record(key, notice_target, text, kind="service")
    try:
        notice = TelegramNotice.objects.get(notice_key=key)
        posted = async_to_sync(post)(key, notice.notice_target, text)
    except Exception:  # noqa: BLE001 — the TelegramNotice row is retried by the sweep
        log.warning("Could not post service request %s to its bound room", row.pk)
        posted = False
    if posted:
        mark_service_notice_posted(str(row.pk), key)


def _find_call(row):
    from django_ergo.conversation.models import StructuredCall

    return row.call or (
        StructuredCall.objects.filter(
            session_id=row.session_id,
            metadata__service_actor__handoff__service_request=str(row.pk),
        )
        .order_by("-created_at")
        .first()
    )


def reconcile(request_pk, *, bot=None) -> str:
    """Settle an open request from its turn's call when no hook did.

    A call still in progress is left alone. A completed turn is re-checked
    live first and never completes when ``bot`` is not loaded: a revocation
    while it ran settles it ``refused``."""
    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import StructuredCallStatus as C

    row = (
        ExternalServiceRequest.objects.select_related("session")
        .filter(pk=request_pk)
        .first()
    )
    if row is None or row.status not in _OPEN:
        return row.status if row is not None else ""
    owner = _issuing_bot(bot, row.bot_name) if bot is not None else None
    call = _find_call(row)
    if call is None:
        settle(
            row.pk,
            "failed",
            {"status": "failed", "error": "turn did not start"},
            bot=owner,
            error="turn did not start",
        )
    elif call.status == C.IN_PROGRESS:
        return row.status  # resumed or still running: its hook settles it
    elif call.status == C.AWAITING_APPROVAL:
        if row.status != "awaiting_approval":  # the hook already recorded it otherwise
            settle(
                row.pk,
                "awaiting_approval",
                {"status": "awaiting_approval", "call_id": str(call.pk)},
                call=call,
            )
    elif call.error_category == POLICY_REFUSED_CATEGORY:
        why = call.error or "refused by policy"
        settle(
            row.pk,
            "refused",
            {"status": "refused", "call_id": str(call.pk), "reason": why},
            bot=owner,
            call=call,
            error=why,
        )
    elif call.status == C.COMPLETED:
        if owner is None:
            return row.status  # never complete without a live recheck
        refusal = live_refusal(row, owner)
        if refusal:
            settle(
                row.pk,
                "refused",
                {"status": "refused", "call_id": str(call.pk), "reason": refusal},
                bot=owner,
                call=call,
                error=refusal,
            )
        else:
            settle(
                row.pk,
                "completed",
                {
                    "status": "completed",
                    "call_id": str(call.pk),
                    "text": _call_text(call),
                },
                bot=owner,
                call=call,
            )
    else:
        why = call.error or call.error_category or call.status
        settle(
            row.pk,
            "failed",
            {"status": "failed", "call_id": str(call.pk), "error": why},
            bot=owner,
            call=call,
            error=why,
        )
    row.refresh_from_db()
    return row.status


def settle_call(bot, call) -> None:
    """Settle the request a (refused or finished) service call belongs to."""
    from django.core.exceptions import ValidationError

    from django_ergo.conversation.models import ExternalServiceRequest

    actor = (getattr(call, "metadata", None) or {}).get("service_actor")
    if not isinstance(actor, dict) or not _seal_ok(actor):
        return
    handoff = actor.get("handoff")
    if not isinstance(handoff, dict):
        return
    request_pk = str(handoff.get("service_request") or "")
    if not request_pk:
        return
    try:
        row = ExternalServiceRequest.objects.filter(pk=request_pk).first()
    except (ValueError, ValidationError):
        return
    if (
        row is None
        or actor.get("bot_name") != row.bot_name
        or str(handoff.get("session_id") or "") != str(row.session_id)
        or handoff.get("body_sha256") != row.body_sha256
    ):
        return
    ExternalServiceRequest.objects.filter(
        pk=request_pk, status__in=_OPEN, call__isnull=True
    ).update(call=call)
    reconcile(request_pk, bot=bot)


def _call_text(call) -> str:
    response = call.response if isinstance(call.response, dict) else {}
    return str(response.get("text") or "")


def _verified_refusal_actor(env: dict) -> tuple[str, str, str, str] | None:
    actor = (env or {}).get("service_actor")
    if (
        not isinstance(actor, dict)
        or type(actor.get("schema_version")) is not int
        or actor.get("schema_version") != SCHEMA_VERSION
        or actor.get("verified") is not True
        or actor.get("basis") != "service"
        or not _seal_ok(actor)
    ):
        return None
    handoff = actor.get("handoff")
    if not isinstance(handoff, dict):
        return None
    fields = (
        str(handoff.get("service_request") or ""),
        str(actor.get("bot_name") or ""),
        str(handoff.get("session_id") or ""),
        str(handoff.get("body_sha256") or ""),
    )
    return fields if all(fields) else None


def _resolve_issuing_bot(bot: Bot | None, bot_name: str) -> Bot | None:
    owner = _issuing_bot(bot, bot_name)
    if owner is not None:
        return owner
    found = _find_bot(bot_name)
    return found if getattr(found, "name", None) == bot_name else None


def _record_service_refusal(
    fields: tuple[str, str, str, str], ident: str, text: str
) -> tuple[Any, list[dict]]:
    from django.db import transaction
    from django.utils import timezone

    from django_ergo.conversation.models import ExternalServiceRequest

    request_pk, actor_bot_name, actor_session_id, actor_body_sha256 = fields
    with transaction.atomic():
        current = (
            ExternalServiceRequest.objects.select_for_update()
            .filter(pk=request_pk)
            .first()
        )
        if (
            current is None
            or actor_bot_name != current.bot_name
            or actor_session_id != str(current.session_id)
            or actor_body_sha256 != current.body_sha256
            or not isinstance(current.body, dict)
            or body_sha256(current.body) != current.body_sha256
        ):
            return None, []
        response = dict(current.response or {})
        refusals = list(response.get("refusals") or [])
        if not any(r.get("key") == ident for r in refusals if isinstance(r, dict)):
            refusals.append(
                {
                    "key": ident,
                    "reason": text[:500],
                    "at": timezone.now().isoformat(),
                }
            )
            response["refusals"] = refusals[-20:]
            ExternalServiceRequest.objects.filter(pk=current.pk).update(
                response=response
            )
        return current, refusals[-20:]


def announce_service_refusal(bot, env: dict, text: str, *, key: str = "") -> bool:  # noqa: PLR0911
    """Durably record that work under a service envelope was refused (sync).

    Verifies the HMAC seal and exact bot/session/request/body bindings before
    any mutation or notice. The refusal is appended to the request's outbox;
    a request still open is settled ``refused``. A bound room still bound to
    the project gets one notice per refused piece of work (``key``). Returns
    whether one was posted (or an open request was settled).
    """
    from asgiref.sync import async_to_sync
    from django.core.exceptions import ValidationError

    fields = _verified_refusal_actor(env)
    if fields is None:
        return False
    ident = key or hashlib.sha256(text.encode()).hexdigest()[:16]
    try:
        row, refusals = _record_service_refusal(fields, ident, text)
    except (ValueError, ValidationError):
        return False
    if row is None:
        return False
    owner = _resolve_issuing_bot(bot, row.bot_name)
    if row.status in ("admitted", *_OPEN):
        if settle(
            row.pk,
            "refused",
            {"status": "refused", "reason": text[:500], "refusals": refusals},
            bot=owner,
            error=text,
            from_states=("admitted", *_OPEN),
        ):
            return True
        # Lost a concurrent settle race (row became terminal meanwhile):
        # preserve the refusal entry in response and fall through to post
        # the follow-up refusal notice so it is not lost.
        row, refusals = _record_service_refusal(fields, ident, text)
        if row is None:
            return False
    telegram = _telegram(owner)
    record = getattr(telegram, "record_notice", None)
    post = getattr(telegram, "post_runtime_notice", None)
    room_target = _live_room_target(owner, row) if owner is not None else None
    if room_target is None or not callable(record) or not callable(post):
        return False
    notice_key = (
        "service-refusal:"
        + hashlib.sha256(f"{row.pk}:{ident}".encode()).hexdigest()[:40]
    )
    message = (
        f"[{row.issuer_id} / {row.project_id} · request {row.request_id}] "
        f"follow-up refused: {text[:500]}"
    )
    notice_target = {
        **room_target,
        "service_request": str(row.pk),
        "service_status": "refused",
    }
    if not record(notice_key, notice_target, message, kind="service"):
        return False
    try:
        return bool(async_to_sync(post)(notice_key, notice_target, message))
    except Exception:  # noqa: BLE001 — the notice row is retried by the sweep
        log.warning("Could not post a service refusal for request %s", row.pk)
        return False


def sweep_service_requests(bot_name: str = "", *, stale_after: int = 120) -> int:  # noqa: C901
    """Recover: re-dispatch admitted requests nobody ran, settle open ones
    whose turn ended without a hook (crash, refusal on resume), and post
    settled results whose bound-room notice was never recorded. Never re-runs
    a request that started a turn, never settles a call in progress, and never
    completes a call without the issuing bot loaded for live rechecks."""
    from datetime import timedelta

    from django.utils import timezone

    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import StructuredCallStatus as C
    from django_ergo.conversation.models import TelegramNotice

    cutoff = timezone.now() - timedelta(seconds=stale_after)
    rows = ExternalServiceRequest.objects.filter(updated_at__lt=cutoff)
    if bot_name:
        rows = rows.filter(bot_name=bot_name)
    handled = 0
    for row in rows.filter(status="admitted").order_by("received_at")[:50]:
        dispatch_service_request(str(row.pk))
        handled += 1
    for row in rows.filter(status__in=_OPEN).order_by("received_at")[:50]:
        call = _find_call(row)
        if call is None and row.status == "running":
            continue  # may still be starting; never re-run it
        if call is not None and call.status in (C.IN_PROGRESS, C.AWAITING_APPROVAL):
            continue
        bot = _find_bot(row.bot_name)
        if call is not None and call.status == C.COMPLETED and bot is None:
            continue
        before = row.status
        if reconcile(row.pk, bot=bot) != before:
            handled += 1
    pending = rows.filter(
        status__in=_TERMINAL,
        outbox_target__channel="telegram",
        outbox_state__in=("", "due"),
    ).order_by("updated_at")[:50]
    for row in pending:
        if (
            row.outbox_notice_key
            and TelegramNotice.objects.filter(notice_key=row.outbox_notice_key).exists()
        ):
            continue  # recorded: the Telegram notice sweep owns its delivery
        bot = _find_bot(row.bot_name)
        if bot is None:
            continue
        post_outbox(row.pk, bot)
        handled += 1
    return handled
