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
class _ActorBinding:
    """Verified, seal-checked bindings extracted from a ``service_actor``."""

    request_pk: str
    bot_name: str
    session_id: str
    body_sha256: str
    seal: str


def _log_integrity_failure(where: str, request_pk: Any, detail: str = "") -> None:
    suffix = f" ({detail})" if detail else ""
    log.error(
        "ExternalServiceRequest %s failed integrity check in %s%s; "
        "refusing to mutate or send",
        request_pk or "<unknown>",
        where,
        suffix,
    )


def _verified_actor_binding(actor: Any) -> _ActorBinding | None:
    """Verify a ``service_actor`` dict's schema, HMAC seal and core bindings."""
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
    request_pk = str(handoff.get("service_request") or "")
    bot_name = str(actor.get("bot_name") or "")
    session_id = str(handoff.get("session_id") or "")
    digest = str(handoff.get("body_sha256") or "")
    seal = str(actor.get("seal") or "")
    if not (request_pk and bot_name and session_id and digest and seal):
        return None
    return _ActorBinding(
        request_pk=request_pk,
        bot_name=bot_name,
        session_id=session_id,
        body_sha256=digest,
        seal=seal,
    )


def _session_bot_name(obj) -> str | None:
    """Read the authoritative live ``ConversationSession.bot_name`` for a row or call."""
    from django_ergo.conversation.models import ConversationSession

    session_id = getattr(obj, "session_id", None)
    if session_id is not None:
        return (
            ConversationSession.objects.filter(pk=session_id)
            .values_list("bot_name", flat=True)
            .first()
        )
    session = getattr(obj, "session", None)
    return getattr(session, "bot_name", None) if session is not None else None


def _row_integrity_ok(row) -> bool:
    """Shared row-integrity predicate: verify a stored ``ExternalServiceRequest``'s
    sealed envelope, canonical body hash, live session-bot binding, and exact
    column-to-envelope bindings."""
    if row is None:
        return False
    env = row.envelope if isinstance(row.envelope, dict) else None
    binding = _verified_actor_binding(env)
    if binding is None or not isinstance(row.body, dict):
        return False
    if (
        binding.request_pk != str(row.pk)
        or binding.bot_name != row.bot_name
        or binding.session_id != str(row.session_id)
        or binding.body_sha256 != row.body_sha256
        or body_sha256(row.body) != row.body_sha256
    ):
        return False
    if _session_bot_name(row) != row.bot_name:
        return False
    issuer = env.get("issuer") if isinstance(env.get("issuer"), dict) else {}
    human = env.get("human_actor") if isinstance(env.get("human_actor"), dict) else {}
    handoff = env.get("handoff") if isinstance(env.get("handoff"), dict) else {}
    return (
        issuer.get("kind") == "service"
        and str(issuer.get("service_id") or "") == row.issuer_id
        and str(issuer.get("transport") or "") == row.transport
        and str(issuer.get("key_id") or "") == str(row.auth_key_id or "")
        and str(issuer.get("cert_fingerprint") or "")
        == str(row.auth_cert_fingerprint or "")
        and human.get("kind") == "telegram_user"
        and str(human.get("actor_id") or "") == row.human_platform_id
        and str(human.get("role") or "") == row.human_role
        and str(handoff.get("request_id") or "") == row.request_id
        and str(handoff.get("project_id") or "") == row.project_id
        and str(handoff.get("script_revision") or "") == row.script_revision
        and str(handoff.get("script_sha256") or "") == row.script_sha256
        and str(env.get("policy_version") or "") == row.policy_version
        and str(env.get("policy_sha256") or "") == row.policy_sha256
    )


def _actor_matches_row(binding: _ActorBinding, row) -> bool:
    """Whether a verified actor binding matches an integrity-checked row."""
    env = row.envelope if isinstance(row.envelope, dict) else {}
    return (
        binding.request_pk == str(row.pk)
        and binding.bot_name == row.bot_name
        and binding.session_id == str(row.session_id)
        and binding.body_sha256 == row.body_sha256
        and binding.seal == str(env.get("seal") or "")
    )


def _envelope_integrity_error(meta: Any) -> str:
    """Return a detail string if raw metadata has malformed or mixed envelope keys."""
    from django_ergo.bots.policy_review import ENVELOPE_KEYS

    if not isinstance(meta, dict):
        return ""
    for key in ENVELOPE_KEYS:
        if key in meta and not isinstance(meta[key], dict):
            return f"malformed non-dict {key}"
    if "service_actor" in meta and (
        "telegram_actor" in meta or "telegram_reply_target" in meta
    ):
        return "mixed service and telegram envelope"
    return ""


def _call_matches_row(call, row) -> bool:
    """Whether a ``StructuredCall`` carries a valid sealed actor bound to ``row``."""
    if call is None or row is None:
        return False
    if str(getattr(call, "session_id", "") or "") != str(row.session_id):
        return False
    meta = getattr(call, "metadata", None) or {}
    if _envelope_integrity_error(meta):
        return False
    actor = meta.get("service_actor")
    binding = _verified_actor_binding(actor)
    if binding is None or not _actor_matches_row(binding, row):
        return False
    return row.call_id is None or str(row.call_id) == str(call.pk)


def verified_call_request(bot: Bot | None, call):  # noqa: C901, PLR0911
    """Verify a direct turn call's ``service_actor`` seal, exact bindings
    (bot, session, request, body, call), and stored ``ExternalServiceRequest``
    integrity. Returns the row if valid, else ``None`` (zero writes/sends)."""
    from django.core.exceptions import ValidationError

    from django_ergo.conversation.models import ExternalServiceRequest

    if call is None:
        return None
    meta = getattr(call, "metadata", None)
    if not isinstance(meta, dict) or "service_actor" not in meta:
        return None
    if err := _envelope_integrity_error(meta):
        _log_integrity_failure("verified_call_request", getattr(call, "pk", ""), err)
        return None
    actor = meta.get("service_actor")
    binding = _verified_actor_binding(actor)
    if binding is None:
        req = (
            str((actor.get("handoff") or {}).get("service_request") or "")
            if isinstance(actor, dict)
            else ""
        )
        _log_integrity_failure("verified_call_request", req, "invalid call actor seal")
        return None
    if bot is None or getattr(bot, "name", None) != binding.bot_name:
        return None
    if str(getattr(call, "session_id", "") or "") != binding.session_id:
        return None
    try:
        row = (
            ExternalServiceRequest.objects.select_related("session")
            .filter(pk=binding.request_pk)
            .first()
        )
    except (ValueError, ValidationError):
        _log_integrity_failure("verified_call_request", binding.request_pk, "bad pk")
        return None
    if row is None or not _row_integrity_ok(row):
        _log_integrity_failure("verified_call_request", binding.request_pk)
        return None
    if not _actor_matches_row(binding, row):
        _log_integrity_failure(
            "verified_call_request", row.pk, "actor does not match stored row"
        )
        return None
    if row.call_id is not None and str(row.call_id) != str(call.pk):
        _log_integrity_failure(
            "verified_call_request", row.pk, "call does not match bound call"
        )
        return None
    return row


def verify_call_service_envelope(  # noqa: C901, PLR0911, PLR0912
    bot: Bot | None, call, *, lock_row: bool = False
) -> tuple[bool, Any]:
    """Verify a ``StructuredCall``'s raw envelope and ``service_actor`` integrity
    BEFORE any DB write, notice, or tool execution.

    Returns ``(integrity_ok, service_row_or_none)``:
    - Any present key in ``ENVELOPE_KEYS`` whose raw value is not a dict fails
      integrity immediately (``(False, None)``).
    - Any mixed ``service_actor`` combined with ``telegram_actor`` or
      ``telegram_reply_target`` fails integrity immediately (``(False, None)``).
    - If ``service_actor`` is absent and all present envelope keys are dicts,
      returns ``(True, None)``.
    - If ``service_actor`` is present, verifies the HMAC seal, schema, stored
      ``ExternalServiceRequest`` integrity, exact row match, and call/session/
      bot binding (for cross-session calls, requires a matching delegated
      ``ThreadMessage`` carrying the same sealed actor for ``call.session``).
      When ``lock_row=True`` (inside a transaction), locks the stored
      ``ExternalServiceRequest`` row before verifying it.
    """
    from django_ergo.conversation.models import ThreadMessage

    if call is None:
        return True, None
    bot_has_name = bot is not None and hasattr(bot, "name")
    if bot_has_name:
        call_bot_name = _session_bot_name(call)
        bot_name = getattr(bot, "name", None)
        if not bot_name or call_bot_name != bot_name:
            _log_integrity_failure(
                "verify_call_service_envelope",
                getattr(call, "pk", ""),
                "call session bot does not match bot",
            )
            return False, None
    raw_meta = getattr(call, "metadata", None)
    if not isinstance(raw_meta, dict):
        return True, None
    if err := _envelope_integrity_error(raw_meta):
        _log_integrity_failure(
            "verify_call_service_envelope",
            getattr(call, "pk", ""),
            err,
        )
        return False, None
    if "service_actor" not in raw_meta:
        return True, None
    if bot is not None and not bot_has_name:
        _log_integrity_failure(
            "verify_call_service_envelope",
            getattr(call, "pk", ""),
            "bot missing name for service envelope check",
        )
        return False, None
    actor = raw_meta["service_actor"]
    row = verified_envelope_request({"service_actor": actor}, lock_row=lock_row)
    if row is None:
        return False, None
    call_session_id = str(getattr(call, "session_id", "") or "")
    if call_session_id == str(row.session_id):
        if bot is not None and getattr(bot, "name", None) != row.bot_name:
            _log_integrity_failure(
                "verify_call_service_envelope",
                row.pk,
                "call bot does not match request bot",
            )
            return False, None
        if row.call_id is not None and str(row.call_id) != str(call.pk):
            _log_integrity_failure(
                "verify_call_service_envelope",
                row.pk,
                "call does not match bound call",
            )
            return False, None
        return True, row
    # Cross-session call: require an authentic delegated ThreadMessage targeting
    # this session that carries the exact same verified service_actor seal.
    tm_id = raw_meta.get("thread_message")
    if not tm_id:
        _log_integrity_failure(
            "verify_call_service_envelope",
            row.pk,
            "call session does not match request session",
        )
        return False, None
    try:
        tm = ThreadMessage.objects.filter(
            pk=tm_id, recipient_session_id=call.session_id
        ).first()
    except Exception:  # noqa: BLE001 — malformed UUID fails closed
        _log_integrity_failure(
            "verify_call_service_envelope",
            row.pk,
            "malformed delegated thread_message id",
        )
        return False, None
    if tm is None or not isinstance(tm.metadata, dict):
        _log_integrity_failure(
            "verify_call_service_envelope",
            row.pk,
            "delegated thread_message missing or session mismatch",
        )
        return False, None
    if err := _envelope_integrity_error(tm.metadata):
        _log_integrity_failure(
            "verify_call_service_envelope",
            row.pk,
            f"delegated thread_message {err}",
        )
        return False, None
    tm_binding = _verified_actor_binding(tm.metadata.get("service_actor"))
    if tm_binding is None or not _actor_matches_row(tm_binding, row):
        _log_integrity_failure(
            "verify_call_service_envelope",
            row.pk,
            "delegated thread_message actor mismatch",
        )
        return False, None
    return True, row


def verified_envelope_request(env: dict | None, *, lock_row: bool = False):
    """Verify a ``{"service_actor": ...}`` envelope's seal, bindings, and stored
    ``ExternalServiceRequest`` row integrity (supports cross-bot/delegated
    contexts where the caller runs on another bot or session)."""
    from django.core.exceptions import ValidationError

    from django_ergo.conversation.models import ExternalServiceRequest

    if not isinstance(env, dict) or "service_actor" not in env:
        return None
    if err := _envelope_integrity_error(env):
        _log_integrity_failure("verified_envelope_request", "", err)
        return None
    actor = env.get("service_actor")
    binding = _verified_actor_binding(actor)
    if binding is None:
        req = (
            str((actor.get("handoff") or {}).get("service_request") or "")
            if isinstance(actor, dict)
            else ""
        )
        _log_integrity_failure("verified_envelope_request", req, "invalid actor seal")
        return None
    try:
        qs = ExternalServiceRequest.objects.select_related("session")
        if lock_row:
            qs = qs.select_for_update(of=("self",))
        row = qs.filter(pk=binding.request_pk).first()
    except (ValueError, ValidationError):
        _log_integrity_failure(
            "verified_envelope_request", binding.request_pk, "bad pk"
        )
        return None
    if (
        row is None
        or not _row_integrity_ok(row)
        or not _actor_matches_row(binding, row)
    ):
        _log_integrity_failure("verified_envelope_request", binding.request_pk)
        return None
    return row


def check_live_request(request_pk: str, bot: Bot | None) -> tuple[bool, str]:
    """Re-verify stored row integrity and live authorization for ``request_pk``.

    Returns ``(integrity_ok, refusal_reason)``. When ``integrity_ok`` is
    ``False``, callers must abort with zero writes and zero sends.
    """
    from django.core.exceptions import ValidationError

    from django_ergo.conversation.models import ExternalServiceRequest

    try:
        row = (
            ExternalServiceRequest.objects.select_related("session")
            .filter(pk=request_pk)
            .first()
        )
    except (ValueError, ValidationError):
        _log_integrity_failure("check_live_request", request_pk, "bad pk")
        return False, ""
    if row is None or not _row_integrity_ok(row):
        _log_integrity_failure("check_live_request", request_pk)
        return False, ""
    return True, live_refusal(row, bot)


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


def verified_service_actor(raw: Any, bot: Bot | None) -> ServiceActorCheck | None:
    """``_verified_service_actor`` on one snapshot of the issuing bot's
    Telegram users and policy (``policy_review.one_protected_snapshot``)."""
    from django_ergo.bots.policy_review import one_protected_snapshot

    name = str(raw.get("bot_name") or "") if isinstance(raw, dict) else ""
    with one_protected_snapshot(_issuing_bot(bot, name)):
        return _verified_service_actor(raw, bot)


def _verified_service_actor(  # noqa: C901, PLR0911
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

    if not _row_integrity_ok(row):
        return untrusted_envelope(
            "service_request_seal",
            request=str(getattr(row, "pk", "") or ""),
        )
    return {"service_actor": json.loads(json.dumps(row.envelope))}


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
    if registry is not None:
        bots = getattr(registry, "bots", None)
        if isinstance(bots, dict):
            return bots.get(bot)
        return registry.get(bot) if bot in registry else None
    from django_ergo.bots.background import find_bot

    try:
        return find_bot(bot, None)
    except LookupError:
        return None


def admit_service_request(
    auth: TransportAuthentication, *, bot: str | Bot, body: bytes | str, registry=None
) -> AdmissionResult:
    """``_admit_service_request`` on one snapshot of the target bot's
    Telegram users and policy (``policy_review.one_protected_snapshot``)."""
    from django_ergo.bots.policy_review import one_protected_snapshot

    target = _find_bot(bot, registry)
    with one_protected_snapshot(target):
        return _admit_service_request(
            auth, bot=bot if target is None else target, body=body, registry=registry
        )


def _admit_service_request(  # noqa: C901, PLR0911, PLR0912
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
    if not _row_integrity_ok(existing):
        _log_integrity_failure("_duplicate", getattr(existing, "pk", ""))
        return _deny(409, "request_integrity_error")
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


def service_request_status(  # noqa: PLR0911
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
    if not _row_integrity_ok(row):
        _log_integrity_failure("service_request_status", row.pk)
        return _deny(409, "request_integrity_error")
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
    from django.core.exceptions import ValidationError
    from django.db import transaction

    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import ExternalServiceRequestStatus as S

    with transaction.atomic():
        try:
            row = ExternalServiceRequest.objects.filter(pk=request_pk).first()
        except (ValueError, ValidationError):
            return None
        if row is None or row.status != S.ADMITTED:
            return None
        ConversationSession.objects.select_for_update().get(pk=row.session_id)
        row = (
            ExternalServiceRequest.objects.select_for_update()
            .filter(pk=request_pk)
            .first()
        )
        if row is None or row.status != S.ADMITTED:
            return None
        if not _row_integrity_ok(row):
            _log_integrity_failure("_claim", row.pk)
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

    from django_ergo.bots.policy_review import UNTRUSTED_ENVELOPE_KEY
    from django_ergo.bots.policy_review import TrustedEnvelope
    from django_ergo.bots.policy_review import envelope_refusal
    from django_ergo.conversation.models import ExternalServiceRequestStatus as S

    row = _claim(str(request_pk))
    if row is None:
        return ""
    try:
        bot = _find_bot(row.bot_name, registry)
        if bot is None:
            settled = settle(
                row.pk, S.FAILED, {"status": "failed", "error": "bot not loaded"}
            )
            return S.FAILED if settled else ""
        env = TrustedEnvelope.for_service_request(row).verified_dict(row.session)
        if UNTRUSTED_ENVELOPE_KEY in env:
            _log_integrity_failure("run_service_request", row.pk)
            return ""
        if refusal := envelope_refusal(env, bot):
            settled = settle(
                row.pk,
                S.REFUSED,
                {"status": "refused", "reason": refusal},
                bot=bot,
                error=refusal,
            )
            return S.REFUSED if settled else ""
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
            settled = settle(
                row.pk,
                S.FAILED,
                {"status": "failed", "error": detail},
                bot=bot,
                error=detail,
            )
            return S.FAILED if settled else ""
        # The plugin's after_turn recorded the outcome; a turn that ended in
        # neither (no plugin outcome) is settled from its call.
        return reconcile(row.pk, bot=bot)
    finally:
        _drain(row.session_id)


def _drain(session_id) -> None:
    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import ExternalServiceRequestStatus as S

    for row in ExternalServiceRequest.objects.filter(
        session_id=session_id, status=S.ADMITTED
    ).order_by("received_at")[:50]:
        if not _row_integrity_ok(row):
            _log_integrity_failure("_drain", row.pk)
            continue
        dispatch_service_request(str(row.pk))
        return


# -- outbox ----------------------------------------------------------------------------

_OPEN = ("running", "awaiting_approval")


_TERMINAL = ("completed", "failed", "refused")


def settle(  # noqa: C901, PLR0913
    request_pk,
    status: str,
    response: dict,
    *,
    bot=None,
    call=None,
    error: str = "",
    from_states: tuple[str, ...] = _OPEN,
) -> bool:
    """Record a request's outcome in its durable outbox (locked integrity-checked
    conditional update).

    A terminal outcome is posted to the bound room (``post_outbox``, which
    re-checks row integrity and live bindings) and frees the dedicated session
    for its next admitted request. Invalid/tampered rows cause zero writes and
    zero sends."""
    from django.core.exceptions import ValidationError
    from django.db import transaction
    from django.utils import timezone

    from django_ergo.conversation.models import ExternalServiceRequest

    session_id = None
    with transaction.atomic():
        try:
            row = (
                ExternalServiceRequest.objects.select_for_update()
                .filter(pk=request_pk)
                .first()
            )
        except (ValueError, ValidationError):
            return False
        if row is None or row.status not in from_states:
            return False
        if not _row_integrity_ok(row):
            _log_integrity_failure("settle", row.pk)
            return False
        fields: dict[str, Any] = {
            "status": status,
            "response": {**response, "at": timezone.now().isoformat()},
            "error": error[:2000],
        }
        if call is not None:
            fields["call"] = call
        updated = ExternalServiceRequest.objects.filter(
            pk=row.pk, status__in=from_states
        ).update(**fields)
        if not updated:
            return False
        if status == "refused":
            from django_ergo.bots.policy_review import record_notice_receipt

            primary_key = str((response or {}).get("primary_refusal_key") or "") or (
                f"resume:{call.pk}" if call is not None else ""
            )
            if primary_key:
                record_notice_receipt(
                    bot_name=row.bot_name,
                    kind="service_primary_claim",
                    notice_key=_primary_claim_receipt_key(row.pk),
                    event_key=primary_key,
                    call_id=str(call.pk)
                    if call is not None
                    else str(row.call_id or ""),
                    service_request_id=str(row.pk),
                )
        session_id = row.session_id
    if status in _TERMINAL:
        if bot is not None:
            post_outbox(request_pk, bot)
        if session_id is not None:
            _drain(session_id)
    return True


def fail_parked_call(call, refusal: str) -> None:
    """Fail a parked ``AWAITING_APPROVAL`` call under policy refusal and retire
    any pending escalation retry payload."""
    from django.db import transaction
    from django.utils import timezone

    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.models import StructuredCallStatus

    escalation_key = "telegram_approval_delivery"
    if call is None:
        return
    with transaction.atomic():
        saved = (
            StructuredCall.objects.select_for_update(of=("self",))
            .select_related("session")
            .filter(pk=call.pk, status=StructuredCallStatus.AWAITING_APPROVAL)
            .first()
        )
        if saved is None:
            return
        integrity_ok, _ = verify_call_service_envelope(None, saved, lock_row=True)
        if not integrity_ok:
            return
        now = timezone.now()
        saved.status = StructuredCallStatus.FAILED
        saved.error = refusal
        saved.error_category = POLICY_REFUSED_CATEGORY
        saved.updated_at = now
        update_fields = ["status", "error", "error_category", "updated_at"]
        meta = dict(saved.metadata or {})
        if isinstance(meta.get(escalation_key), dict):
            record = dict(meta[escalation_key])
            record["status"] = "stale"
            record["last_attempt_at"] = now.isoformat()
            record.pop("text", None)
            meta[escalation_key] = record
            saved.metadata = meta
            update_fields.append("metadata")
        saved.save(update_fields=update_fields)


def record_escalation_status(request_pk: str, call_pk, approval_status: str) -> bool:
    """Record approval prompt delivery status on a parked request (locked and
    integrity-checked)."""
    from django.core.exceptions import ValidationError
    from django.db import transaction
    from django.utils import timezone

    from django_ergo.conversation.models import ExternalServiceRequest

    with transaction.atomic():
        try:
            row = (
                ExternalServiceRequest.objects.select_for_update()
                .filter(pk=request_pk)
                .first()
            )
        except (ValueError, ValidationError):
            return False
        if (
            row is None
            or row.status != "awaiting_approval"
            or str(row.call_id) != str(call_pk)
        ):
            return False
        if not _row_integrity_ok(row):
            _log_integrity_failure("record_escalation_status", row.pk)
            return False
        ExternalServiceRequest.objects.filter(
            pk=row.pk, status="awaiting_approval", call_id=call_pk
        ).update(
            response={
                "status": "awaiting_approval",
                "call_id": str(call_pk),
                "approval": approval_status,
                "at": timezone.now().isoformat(),
            }
        )
        return True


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


def _primary_claim_receipt_key(request_pk: Any) -> str:
    return f"service-primary:{request_pk}"


def _followup_refusal_notice_key(request_pk: Any, ident: str) -> str:
    return (
        "service-refusal:"
        + hashlib.sha256(f"{request_pk}:{ident}".encode()).hexdigest()[:40]
    )


def _is_primary_refusal_owner(row, ident: str) -> bool:
    """Authoritative check of whether ``ident`` owns ``row``'s primary refusal outbox.

    Consults only the earliest verified append-only ``NoticeDeliveryReceipt``
    (``service_primary_claim``) or the bound ``row.call_id`` when no authentic
    claim receipt exists yet (pre-upgrade rows or forged-only rows). Never
    trusts unsealed fields in ``row.response`` or unverified receipt rows.
    """
    from django_ergo.bots.policy_review import verified_primary_claim_owner

    if row is None or not ident:
        return False
    claim_key = _primary_claim_receipt_key(row.pk)
    owner_event = verified_primary_claim_owner(
        bot_name=row.bot_name,
        notice_key=claim_key,
        service_request_id=str(row.pk),
    )
    if owner_event is not None:
        return owner_event == ident
    return row.call_id is not None and ident == f"resume:{row.call_id}"


def service_refusal_delivery_settled(row, bot, event_key: str) -> bool:  # noqa: PLR0911
    """Whether ``row`` and its durable delivery intent for ``event_key`` are
    actually settled (checked against authoritative row state and receipts,
    never trusting unsealed metadata tombstones)."""
    from django_ergo.bots.policy_review import has_verified_notice_receipt
    from django_ergo.conversation.models import TelegramNotice

    if row is None or not _row_integrity_ok(row):
        return False
    if row.status in ("admitted", *_OPEN):
        return False
    target = row.outbox_target or {}
    is_tg = target.get("channel") == "telegram" and target.get("chat_id") is not None
    if row.status == "refused" and is_tg and row.outbox_state == "":
        return False
    if not is_tg:
        return True
    if row.status == "refused" and _is_primary_refusal_owner(row, event_key):
        return row.outbox_state != ""
    if not event_key:
        return True
    owner = _resolve_issuing_bot(bot, row.bot_name)
    if owner is not None and _live_room_target(owner, row) is None:
        return True  # bound room revoked: no follow-up notice can be sent
    fup_key = _followup_refusal_notice_key(row.pk, event_key)
    if TelegramNotice.objects.filter(
        notice_key=fup_key, bot_name=row.bot_name
    ).exists():
        return True
    call_id = (
        event_key.removeprefix("resume:") if event_key.startswith("resume:") else ""
    )
    return has_verified_notice_receipt(
        bot_name=row.bot_name,
        kind="service_followup",
        notice_key=fup_key,
        event_key=event_key,
        call_id=call_id,
        service_request_id=str(row.pk),
    )


_TERMINAL_NOTICE_OUTBOX_STATE = {
    "sent": "posted",
    "followup_sent": "posted",
    "failed": "failed",
    "followup_unsure": "uncertain",
}


def _transition_outbox_state(request_pk: str, notice_key: str, new_state: str) -> bool:
    """Atomically advance an integrity-verified row's ``outbox_state`` from
    ``("", "due")`` to ``new_state`` for its bound ``notice_key`` and record
    an append-only delivery receipt for terminal outcomes."""
    from django.core.exceptions import ValidationError
    from django.db import transaction

    from django_ergo.bots.policy_review import record_notice_receipt
    from django_ergo.conversation.models import ExternalServiceRequest

    with transaction.atomic():
        try:
            row = (
                ExternalServiceRequest.objects.select_for_update()
                .filter(pk=request_pk)
                .first()
            )
        except (ValueError, ValidationError):
            return False
        if row is None:
            return False
        if not _row_integrity_ok(row):
            _log_integrity_failure("_transition_outbox_state", row.pk)
            return False
        if row.outbox_notice_key != notice_key:
            return False
        if row.outbox_state in ("", "due"):
            ExternalServiceRequest.objects.filter(
                pk=row.pk,
                outbox_notice_key=notice_key,
                outbox_state__in=("", "due"),
            ).update(outbox_state=new_state)
            changed = True
        else:
            changed = False
        if new_state in ("posted", "failed", "uncertain") and notice_key.startswith(
            "service:"
        ):
            record_notice_receipt(
                bot_name=row.bot_name,
                kind="service_primary",
                notice_key=notice_key,
                event_key=row.status,
                call_id=str(row.call_id or ""),
                service_request_id=str(row.pk),
            )
        return changed


def sync_service_notice_receipt_for_prune(  # noqa: C901, PLR0911, PLR0912
    bot_name: str,
    notice_key: str,
    notice_state: str,
    notice_target: dict | None,
) -> bool:
    """Sync one terminal service ``TelegramNotice`` candidate into authoritative
    storage (``ExternalServiceRequest.outbox_state`` + ``NoticeDeliveryReceipt``)
    before retention pruning. Returns ``True`` ONLY when durable receipt storage
    is verified in PostgreSQL; callers must skip deleting candidates that return
    ``False``."""
    from django.core.exceptions import ValidationError

    from django_ergo.bots.policy_review import record_notice_receipt
    from django_ergo.conversation.models import ExternalServiceRequest

    if (
        not bot_name
        or not notice_key
        or notice_state not in _TERMINAL_NOTICE_OUTBOX_STATE
    ):
        return False
    target = notice_target if isinstance(notice_target, dict) else {}
    req_id = str(target.get("service_request") or "")

    if notice_key.startswith("service:"):
        row = None
        if req_id:
            try:
                row = ExternalServiceRequest.objects.filter(pk=req_id).first()
            except (ValueError, ValidationError):
                row = None
        if row is None:
            row = ExternalServiceRequest.objects.filter(
                bot_name=bot_name, outbox_notice_key=notice_key
            ).first()
        if row is not None:
            if not _row_integrity_ok(row):
                _log_integrity_failure("sync_service_notice_receipt_for_prune", row.pk)
                return False
            if row.bot_name != bot_name:
                return False
            if row.outbox_state in ("", "due") and row.outbox_notice_key == notice_key:
                sync_service_notice_state(str(row.pk), notice_key, notice_state)
                row.refresh_from_db()
                if row.outbox_state in ("", "due"):
                    return False
            return record_notice_receipt(
                bot_name=row.bot_name,
                kind="service_primary",
                notice_key=notice_key,
                event_key=row.status,
                call_id=str(row.call_id or ""),
                service_request_id=str(row.pk),
            )
        if not req_id:
            return False
        return record_notice_receipt(
            bot_name=bot_name,
            kind="service_primary",
            notice_key=notice_key,
            event_key=str(target.get("service_status") or ""),
            call_id="",
            service_request_id=req_id,
        )

    if notice_key.startswith("service-refusal:"):
        if not req_id:
            return False
        try:
            row = ExternalServiceRequest.objects.filter(pk=req_id).first()
        except (ValueError, ValidationError):
            row = None
        if row is not None and (not _row_integrity_ok(row) or row.bot_name != bot_name):
            _log_integrity_failure("sync_service_notice_receipt_for_prune", row.pk)
            return False
        event_key = str(target.get("event_key") or "")
        call_id = str(target.get("call_id") or "")
        return record_notice_receipt(
            bot_name=bot_name,
            kind="service_followup",
            notice_key=notice_key,
            event_key=event_key,
            call_id=call_id,
            service_request_id=req_id,
        )

    return False


def mark_service_notice_posted(request_pk: str, notice_key: str) -> None:
    """Monotonically advance a request's outbox to ``posted`` for its notice."""
    _transition_outbox_state(request_pk, notice_key, "posted")


def _withhold_service_notice(request_pk: str, notice_key: str) -> None:
    _transition_outbox_state(request_pk, notice_key, "withheld")


def sync_service_notice_state(
    request_pk: str, notice_key: str, notice_state: str
) -> bool:
    """Persist a terminal ``TelegramNotice`` state onto its ``ExternalServiceRequest``
    before retention pruning (never overwriting ``posted`` or ``withheld``)."""
    new_state = _TERMINAL_NOTICE_OUTBOX_STATE.get(notice_state)
    if not new_state or not notice_key.startswith("service:"):
        return False
    return _transition_outbox_state(request_pk, notice_key, new_state)


def sync_terminal_service_notices(  # noqa: C901
    bot_name: str, *, notice_keys: list[str] | tuple[str, ...] | None = None
) -> int:
    """Persist terminal ``TelegramNotice`` states (``sent``, ``followup_sent``,
    ``failed``, ``followup_unsure``) onto pending ``ExternalServiceRequest`` rows
    so retention pruning never causes notice recreation or blind resends.

    When ``notice_keys`` is provided, syncs all matching ``service:`` rows for
    those exact keys with no batch cap. When omitted, drains all unsynced rows
    that have a matching terminal ``TelegramNotice`` in bounded batches.
    """
    from django.db.models import Exists
    from django.db.models import OuterRef

    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import TelegramNotice

    if not bot_name:
        return 0
    synced = 0
    if notice_keys is not None:
        service_keys = [
            k for k in notice_keys if isinstance(k, str) and k.startswith("service:")
        ]
        if not service_keys:
            return 0
        terminal = dict(
            TelegramNotice.objects.filter(
                bot_name=bot_name,
                notice_key__in=service_keys,
                notice__in=tuple(_TERMINAL_NOTICE_OUTBOX_STATE),
            ).values_list("notice_key", "notice")
        )
        if not terminal:
            return 0
        rows = list(
            ExternalServiceRequest.objects.filter(
                bot_name=bot_name,
                outbox_state__in=("", "due"),
                outbox_notice_key__in=list(terminal),
            ).values_list("pk", "outbox_notice_key")
        )
        for pk, key in rows:
            notice_state = terminal.get(key)
            if notice_state and sync_service_notice_state(str(pk), key, notice_state):
                synced += 1
        return synced

    terminal_notice = TelegramNotice.objects.filter(
        bot_name=bot_name,
        notice_key=OuterRef("outbox_notice_key"),
        notice__in=tuple(_TERMINAL_NOTICE_OUTBOX_STATE),
    )
    last_pk = None
    while True:
        qs = (
            ExternalServiceRequest.objects.filter(
                bot_name=bot_name,
                outbox_state__in=("", "due"),
                outbox_notice_key__startswith="service:",
            )
            .annotate(_has_terminal=Exists(terminal_notice))
            .filter(_has_terminal=True)
            .order_by("pk")
        )
        if last_pk is not None:
            qs = qs.filter(pk__gt=last_pk)
        rows = list(qs.values_list("pk", "outbox_notice_key")[:200])
        if not rows:
            break
        last_pk = rows[-1][0]
        keys = [key for _, key in rows]
        terminal = dict(
            TelegramNotice.objects.filter(
                bot_name=bot_name,
                notice_key__in=keys,
                notice__in=tuple(_TERMINAL_NOTICE_OUTBOX_STATE),
            ).values_list("notice_key", "notice")
        )
        for pk, key in rows:
            notice_state = terminal.get(key)
            if notice_state and sync_service_notice_state(str(pk), key, notice_state):
                synced += 1
    return synced


def verify_service_notice_delivery(  # noqa: C901, PLR0911, PLR0912
    bot, notice_key: str, target: dict | None
) -> tuple[bool, str | None]:
    """Re-verify a ``TelegramNotice`` before sending if it is a service notice.

    Returns ``(allowed, request_pk_or_none)``. Non-service notices return
    ``(True, None)``. Service notices fail closed whenever the originating
    ``ExternalServiceRequest`` fails row integrity (zero DB writes, zero sends),
    is already in a non-deliverable ``outbox_state`` (such as ``withheld``,
    ``posted``, ``failed``, ``uncertain`` or ``stored``), fails the live
    issuer/credential/project/room binding, or (for completed results) fails
    ``live_refusal``. Legitimately revoked outbox rows are marked ``withheld``
    (never downgrading ``posted``).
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
            return False, None
    elif notice_key.startswith("service:"):
        row = (
            ExternalServiceRequest.objects.select_related("session")
            .filter(outbox_notice_key=notice_key)
            .first()
        )
    if row is None:
        return False, None
    if not _row_integrity_ok(row):
        _log_integrity_failure("verify_service_notice_delivery", row.pk)
        return False, None
    row_pk = str(row.pk)
    if bot is None or getattr(bot, "name", None) != row.bot_name:
        return False, None
    is_followup_refusal = notice_key.startswith("service-refusal:")
    if notice_key.startswith("service:"):
        from django_ergo.bots.policy_review import has_verified_notice_receipt

        if row.outbox_state not in ("", "due"):
            return False, None
        if has_verified_notice_receipt(
            bot_name=row.bot_name,
            kind="service_primary",
            notice_key=notice_key,
            service_request_id=row_pk,
        ):
            return False, None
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
    return True, (row_pk if notice_key.startswith("service:") else None)


def post_outbox(request_pk, bot) -> None:  # noqa: C901, PLR0911, PLR0912, PLR0915
    """Post a settled result to the project's explicitly bound Telegram room.

    Validates row integrity on a fresh locked row before any write or send
    (across all statuses, including refused, failed, and non-room targets).
    The binding is re-checked live first: a removed issuer, rotated credential,
    unbound project or changed room withholds the post (and fails any queued
    or unconfirmed notice). Completed results also re-check live human, role
    and policy before recording or posting; refusal/failure notices may still
    reach an unchanged bound room. The durable ``TelegramNotice`` row is
    created in the same transaction that claims the post; ``outbox_state``
    advances monotonically and never downgrades from terminal states."""
    from asgiref.sync import async_to_sync
    from django.core.exceptions import ValidationError
    from django.db import transaction

    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import TelegramNotice

    notice_key = ""
    text = ""
    row_pk = ""
    post = None
    with transaction.atomic():
        try:
            row = (
                ExternalServiceRequest.objects.select_for_update(of=("self",))
                .select_related("session")
                .filter(pk=request_pk)
                .first()
            )
        except (ValueError, ValidationError):
            return
        if row is None or row.status not in _TERMINAL:
            return
        if not _row_integrity_ok(row):
            _log_integrity_failure("post_outbox", row.pk)
            return
        target = row.outbox_target or {}
        if target.get("channel") != "telegram" or target.get("chat_id") is None:
            if row.outbox_state == "":
                ExternalServiceRequest.objects.filter(
                    pk=row.pk, outbox_state=""
                ).update(outbox_state="stored")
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
        if row.outbox_state not in ("", "due"):
            return
        room_target = _live_room_target(bot, row)
        if room_target is None or (
            row.status == "completed" and live_refusal(row, bot)
        ):
            ExternalServiceRequest.objects.filter(
                pk=row.pk, outbox_state__in=("", "due")
            ).update(outbox_state="withheld")
            if row.outbox_notice_key:
                TelegramNotice.objects.filter(
                    notice_key=row.outbox_notice_key,
                    notice__in=("due", "followup_due", "unconfirmed"),
                ).update(notice="failed")
            return
        key = _outbox_key(row)
        if row.outbox_notice_key not in ("", key):
            return
        from django_ergo.bots.policy_review import has_verified_notice_receipt

        if has_verified_notice_receipt(
            bot_name=row.bot_name,
            kind="service_primary",
            notice_key=key,
            service_request_id=str(row.pk),
        ):
            # Already reached a terminal delivery outcome (survives 365-day
            # notice pruning and any outbox_state reset): never resend.
            ExternalServiceRequest.objects.filter(
                pk=row.pk, outbox_state__in=("", "due")
            ).update(outbox_notice_key=key, outbox_state="posted")
            return
        text = outbox_text(row)
        notice_target = {
            **room_target,
            "service_request": str(row.pk),
            "service_status": row.status,
        }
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
        notice_key = key
        row_pk = str(row.pk)
    try:
        notice = TelegramNotice.objects.get(notice_key=notice_key)
        posted = async_to_sync(post)(notice_key, notice.notice_target, text)
    except Exception:  # noqa: BLE001 — the TelegramNotice row is retried by the sweep
        log.warning("Could not post service request %s to its bound room", row_pk)
        posted = False
    if posted:
        mark_service_notice_posted(row_pk, notice_key)
    else:
        latest = (
            TelegramNotice.objects.filter(notice_key=notice_key)
            .values_list("notice", flat=True)
            .first()
        )
        if latest in _TERMINAL_NOTICE_OUTBOX_STATE:
            sync_service_notice_state(row_pk, notice_key, latest)


def request_calls(row) -> list[tuple[Any, bool]]:
    """Every ``StructuredCall`` naming ``row``, oldest first, each with whether its
    sealed ``service_actor`` verifies against the stored request (pure read)."""
    from django.db.models import Q

    from django_ergo.conversation.models import StructuredCall

    ref = str(row.pk)
    named = Q(metadata__service_actor__handoff__service_request=ref) | Q(
        metadata__message_provenance__service_request=ref
    )
    if row.call_id is not None:
        named |= Q(pk=row.call_id)
    return [
        (call, _call_matches_row(call, row))
        for call in StructuredCall.objects.filter(named).order_by("created_at", "pk")
    ]


def _find_call(row):
    from django_ergo.conversation.models import StructuredCall

    if row.call is not None:
        return row.call if _call_matches_row(row.call, row) else None
    for candidate in StructuredCall.objects.filter(
        session_id=row.session_id,
        metadata__service_actor__handoff__service_request=str(row.pk),
    ).order_by("-created_at")[:5]:
        if _call_matches_row(candidate, row):
            return candidate
    return None


def reconcile(request_pk, *, bot=None) -> str:  # noqa: C901, PLR0911, PLR0912
    """Settle an open request from its turn's call when no hook did.

    Verifies stored row integrity before any branch or write (invalid/tampered
    rows cause zero writes and zero sends). A call still in progress is left
    alone. Completed and awaiting-approval turns are re-checked live first and
    never settle without ``bot`` loaded: a revocation settles ``refused`` (and
    fails a parked ``AWAITING_APPROVAL`` call)."""
    from django.core.exceptions import ValidationError

    from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import StructuredCallStatus as C

    try:
        row = (
            ExternalServiceRequest.objects.select_related("session", "call")
            .filter(pk=request_pk)
            .first()
        )
    except (ValueError, ValidationError):
        return ""
    if row is None:
        return ""
    if not _row_integrity_ok(row):
        _log_integrity_failure("reconcile", row.pk)
        return row.status
    if row.status not in ("admitted", *_OPEN):
        return row.status
    if row.call_id is not None and not _call_matches_row(row.call, row):
        _log_integrity_failure("reconcile", row.pk, "bound call actor mismatch")
        return row.status
    owner = _issuing_bot(bot, row.bot_name) if bot is not None else None
    call = _find_call(row)
    if row.status == "admitted":
        if (
            call is None
            or call.status != C.FAILED
            or call.error_category != POLICY_REFUSED_CATEGORY
        ):
            return row.status
        why = call.error or "refused by policy"
        settle(
            row.pk,
            "refused",
            {
                "status": "refused",
                "call_id": str(call.pk),
                "reason": why,
                "primary_refusal_key": f"resume:{call.pk}",
            },
            bot=owner,
            call=call,
            error=why,
            from_states=("admitted", *_OPEN),
        )
        row.refresh_from_db()
        return row.status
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
        if owner is None:
            return row.status  # never settle awaiting_approval without a live recheck
        refusal = live_refusal(row, owner)
        if refusal:
            fail_parked_call(call, refusal)
            settle(
                row.pk,
                "refused",
                {
                    "status": "refused",
                    "call_id": str(call.pk),
                    "reason": refusal,
                    "primary_refusal_key": f"resume:{call.pk}",
                },
                bot=owner,
                call=call,
                error=refusal,
            )
        elif row.status != "awaiting_approval":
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
            {
                "status": "refused",
                "call_id": str(call.pk),
                "reason": why,
                "primary_refusal_key": f"resume:{call.pk}",
            },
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


def settle_call(bot, call) -> None:  # noqa: C901, PLR0911
    """Settle the request a (refused or finished) service call belongs to."""
    from django.core.exceptions import ValidationError
    from django.db import transaction

    from django_ergo.conversation.models import ExternalServiceRequest

    raw_meta = getattr(call, "metadata", None)
    if err := _envelope_integrity_error(raw_meta):
        _log_integrity_failure("settle_call", getattr(call, "pk", ""), err)
        return
    actor = (
        (raw_meta or {}).get("service_actor") if isinstance(raw_meta, dict) else None
    )
    binding = _verified_actor_binding(actor)
    if binding is None:
        if actor is not None:
            _log_integrity_failure("settle_call", "", "invalid call actor seal")
        return
    if bot is None or getattr(bot, "name", None) != binding.bot_name:
        return  # wrong bot; never attach another bot's call to issuing request
    if str(getattr(call, "session_id", "") or "") != binding.session_id:
        return  # delegated call on another session; do not attach to issuing request
    with transaction.atomic():
        try:
            row = (
                ExternalServiceRequest.objects.select_for_update()
                .filter(pk=binding.request_pk)
                .first()
            )
        except (ValueError, ValidationError):
            return
        if row is None:
            return
        if not _row_integrity_ok(row):
            _log_integrity_failure("settle_call", row.pk)
            return
        if not _actor_matches_row(binding, row):
            _log_integrity_failure("settle_call", row.pk, "actor mismatch")
            return
        if row.call_id is not None and str(row.call_id) != str(call.pk):
            _log_integrity_failure("settle_call", row.pk, "bound call mismatch")
            return
        from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY
        from django_ergo.conversation.models import StructuredCallStatus as C

        attach_states = (
            ("admitted", *_OPEN)
            if (
                getattr(call, "status", None) == C.FAILED
                and getattr(call, "error_category", None) == POLICY_REFUSED_CATEGORY
            )
            else _OPEN
        )
        if row.status in attach_states and row.call_id is None:
            ExternalServiceRequest.objects.filter(
                pk=row.pk, status__in=attach_states, call__isnull=True
            ).update(call=call)
    reconcile(binding.request_pk, bot=bot)
    fresh = ExternalServiceRequest.objects.filter(pk=binding.request_pk).first()
    if (
        fresh is not None
        and fresh.status in _TERMINAL
        and (fresh.outbox_target or {}).get("channel") == "telegram"
        and fresh.outbox_state == ""
        and _row_integrity_ok(fresh)
    ):
        post_outbox(binding.request_pk, bot)


def _call_text(call) -> str:
    response = call.response if isinstance(call.response, dict) else {}
    return str(response.get("text") or "")


def _resolve_issuing_bot(bot: Bot | None, bot_name: str) -> Bot | None:
    """Resolve the issuing bot: passed ``bot`` and ``bot.registry`` are
    authoritative and never fall back to stale global registries. Global
    lookup runs only when no ``bot`` was passed."""
    if bot is not None:
        return _issuing_bot(bot, bot_name)
    found = _find_bot(bot_name)
    return found if getattr(found, "name", None) == bot_name else None


def announce_service_refusal(  # noqa: C901, PLR0911, PLR0915
    bot, env: dict, text: str, *, key: str = ""
) -> bool:
    """Durably record that work under a service envelope was refused (sync).

    Verifies the HMAC seal, stored row integrity, and exact bot/session/request/
    body bindings before any mutation or notice. Uses durable refusal event
    identity under a row lock so:
    - an open request is settled ``refused`` and owns the primary ``service:``
      outbox for ``key``; retrying the same ``key`` after a crash before a
      caller's settlement marker never creates a second ``service-refusal:``
      notice, and idempotently finishes the primary outbox if still unposted;
    - a follow-up refusal on an already-terminal request records its
      ``TelegramNotice`` and ``notice_recorded`` marker in the same transaction;
      replaying the same ``key`` after 365-day retention pruning never recreates
      the notice or blind-resends.
    Mixed service + Telegram envelopes are rejected with zero writes and zero
    sends. Passed ``bot``/``bot.registry`` is authoritative (no fallback to
    stale global bots). Returns whether a new settlement or notice post
    occurred.
    """
    from asgiref.sync import async_to_sync
    from django.core.exceptions import ValidationError
    from django.db import transaction
    from django.utils import timezone

    from django_ergo.bots.policy_review import has_verified_notice_receipt
    from django_ergo.bots.policy_review import record_notice_receipt
    from django_ergo.conversation.models import ExternalServiceRequest
    from django_ergo.conversation.models import TelegramNotice

    if (
        not isinstance(env, dict)
        or "telegram_actor" in env
        or "telegram_reply_target" in env
    ):
        return False
    binding = _verified_actor_binding(env.get("service_actor"))
    if binding is None:
        return False
    ident = key or hashlib.sha256(text.encode()).hexdigest()[:16]

    attempt_primary_settle = False
    settle_response: dict = {}
    action = "noop"
    row_pk = ""
    owner = None
    post = None
    notice_key = ""
    notice_target: dict = {}
    message = ""

    def _inspect_or_prepare(*, allow_primary_claim: bool) -> None:  # noqa: C901, PLR0912, PLR0915
        nonlocal attempt_primary_settle, settle_response, action, row_pk, owner
        nonlocal post, notice_key, notice_target, message

        attempt_primary_settle = False
        settle_response = {}
        action = "noop"
        with transaction.atomic():
            row = (
                ExternalServiceRequest.objects.select_for_update()
                .filter(pk=binding.request_pk)
                .first()
            )
            if row is None:
                return
            if not _row_integrity_ok(row) or not _actor_matches_row(binding, row):
                _log_integrity_failure("announce_service_refusal", row.pk)
                return
            row_pk = str(row.pk)
            owner = _resolve_issuing_bot(bot, row.bot_name)
            now_iso = timezone.now().isoformat()
            response = dict(row.response or {})
            refusals = [
                dict(r) for r in (response.get("refusals") or []) if isinstance(r, dict)
            ]
            existing_idx = next(
                (i for i, r in enumerate(refusals) if r.get("key") == ident), None
            )
            existing_entry = (
                refusals[existing_idx] if existing_idx is not None else None
            )

            if allow_primary_claim and row.status in ("admitted", *_OPEN):
                entry = {
                    **(existing_entry or {}),
                    "key": ident,
                    "reason": text[:500],
                    "at": (existing_entry or {}).get("at") or now_iso,
                    "delivery": "primary_outbox",
                }
                if existing_idx is not None:
                    refusals[existing_idx] = entry
                else:
                    refusals.append(entry)
                response["refusals"] = refusals[-20:]
                ExternalServiceRequest.objects.filter(pk=row.pk).update(
                    response=response
                )
                settle_response = {
                    "status": "refused",
                    "reason": text[:500],
                    "refusals": refusals[-20:],
                    "primary_refusal_key": ident,
                }
                attempt_primary_settle = True
            elif row.status == "refused" and _is_primary_refusal_owner(row, ident):
                # This event authoritatively owns the primary outbox (anchored
                # by NoticeDeliveryReceipt or bound call_id): never emit a
                # duplicate service-refusal: notice.
                record_notice_receipt(
                    bot_name=row.bot_name,
                    kind="service_primary_claim",
                    notice_key=_primary_claim_receipt_key(row.pk),
                    event_key=ident,
                    call_id=str(row.call_id or ""),
                    service_request_id=str(row.pk),
                )
                if owner is not None and row.outbox_state in ("", "due"):
                    action = "ensure_primary_outbox"
            else:
                notice_key = _followup_refusal_notice_key(row.pk, ident)
                fup_call_id = (
                    ident.removeprefix("resume:") if ident.startswith("resume:") else ""
                )
                message = (
                    f"[{row.issuer_id} / {row.project_id} · request {row.request_id}] "
                    f"follow-up refused: {text[:500]}"
                )
                telegram = _telegram(owner)
                record = getattr(telegram, "record_notice", None)
                post = getattr(telegram, "post_runtime_notice", None)
                live_notice = TelegramNotice.objects.filter(
                    notice_key=notice_key, bot_name=row.bot_name
                ).first()
                if live_notice is not None:
                    record_notice_receipt(
                        bot_name=row.bot_name,
                        kind="service_followup",
                        notice_key=notice_key,
                        event_key=ident,
                        call_id=fup_call_id,
                        service_request_id=str(row.pk),
                    )
                    if (
                        live_notice.notice in ("due", "followup_due")
                        and owner is not None
                        and callable(post)
                        and _live_room_target(owner, row) is not None
                    ):
                        notice_target = dict(live_notice.notice_target or {})
                        message = live_notice.text
                        action = "post_existing_followup"
                elif has_verified_notice_receipt(
                    bot_name=row.bot_name,
                    kind="service_followup",
                    notice_key=notice_key,
                    event_key=ident,
                    call_id=fup_call_id,
                    service_request_id=str(row.pk),
                ):
                    # Authoritative append-only receipt proves this follow-up
                    # notice was already recorded once: never recreate or blind-
                    # resend after 365-day retention pruning.
                    action = "noop"
                else:
                    room_target = (
                        _live_room_target(owner, row) if owner is not None else None
                    )
                    can_record = (
                        owner is not None
                        and callable(record)
                        and callable(post)
                        and room_target is not None
                    )
                    recorded_now = False
                    created = False
                    if can_record:
                        notice_target = {
                            **room_target,
                            "service_request": str(row.pk),
                            "service_status": "refused",
                            "event_key": ident,
                            **({"call_id": fup_call_id} if fup_call_id else {}),
                        }
                        created = bool(
                            record(notice_key, notice_target, message, kind="service")
                        )
                        record_notice_receipt(
                            bot_name=row.bot_name,
                            kind="service_followup",
                            notice_key=notice_key,
                            event_key=ident,
                            call_id=fup_call_id,
                            service_request_id=str(row.pk),
                        )
                        recorded_now = True
                    entry = {
                        **(existing_entry or {}),
                        "key": ident,
                        "reason": text[:500],
                        "at": (existing_entry or {}).get("at") or now_iso,
                        "delivery": "followup_notice",
                        "notice_key": notice_key,
                        "notice_recorded": recorded_now,
                    }
                    if existing_idx is not None:
                        refusals[existing_idx] = entry
                    else:
                        refusals.append(entry)
                    response["refusals"] = refusals[-20:]
                    ExternalServiceRequest.objects.filter(pk=row.pk).update(
                        response=response
                    )
                    if created:
                        action = "post_new_followup"

    try:
        _inspect_or_prepare(allow_primary_claim=True)
    except (ValueError, ValidationError):
        return False

    if attempt_primary_settle:
        if settle(
            row_pk,
            "refused",
            settle_response,
            bot=owner,
            error=text,
            from_states=("admitted", *_OPEN),
        ):
            return True
        # Lost a concurrent settle race (row became terminal meanwhile):
        # re-inspect under lock so a same-event refusal winner finishes the
        # primary outbox without duplicating, while a different terminal winner
        # records and posts the follow-up refusal notice.
        try:
            _inspect_or_prepare(allow_primary_claim=False)
        except (ValueError, ValidationError):
            return False

    if action == "ensure_primary_outbox":
        post_outbox(row_pk, owner)
        return False
    if action in ("post_new_followup", "post_existing_followup"):
        try:
            return bool(async_to_sync(post)(notice_key, notice_target, message))
        except Exception:  # noqa: BLE001 — the notice row is retried by the sweep
            log.warning("Could not post a service refusal for request %s", row_pk)
            return False
    return False


def sweep_service_requests(bot_name: str = "", *, stale_after: int = 120) -> int:  # noqa: C901, PLR0912, PLR0915
    """Recover: re-dispatch admitted requests nobody ran, settle open ones
    whose turn ended without a hook (crash, refusal on resume, or revoked while
    parked), and post settled results whose bound-room notice was never
    recorded. Skips integrity-failed rows with zero writes and zero sends.
    Never re-runs a request that started a turn, never settles a call in
    progress, and never completes/parks a call without the issuing bot loaded
    for live rechecks."""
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
    for row in (
        rows.select_related("session", "call")
        .filter(status="admitted")
        .order_by("received_at")[:50]
    ):
        if not _row_integrity_ok(row):
            _log_integrity_failure("sweep_service_requests", row.pk)
            continue
        if row.call_id is not None and not _call_matches_row(row.call, row):
            _log_integrity_failure(
                "sweep_service_requests", row.pk, "bound call actor mismatch"
            )
            continue
        existing_call = _find_call(row)
        if existing_call is not None:
            from django_ergo.bots.policy_review import POLICY_REFUSED_CATEGORY

            if (
                existing_call.status == C.FAILED
                and existing_call.error_category == POLICY_REFUSED_CATEGORY
            ):
                bot = _find_bot(row.bot_name)
                if reconcile(row.pk, bot=bot) != "admitted":
                    handled += 1
            continue  # never re-run a request that already started a call
        dispatch_service_request(str(row.pk))
        handled += 1
    for row in (
        rows.select_related("session", "call")
        .filter(status__in=_OPEN)
        .order_by("received_at")[:50]
    ):
        if not _row_integrity_ok(row):
            _log_integrity_failure("sweep_service_requests", row.pk)
            continue
        if row.call_id is not None and not _call_matches_row(row.call, row):
            _log_integrity_failure(
                "sweep_service_requests", row.pk, "bound call actor mismatch"
            )
            continue
        call = _find_call(row)
        if call is None and row.status == "running":
            continue  # may still be starting; never re-run it
        if call is not None and call.status == C.IN_PROGRESS:
            continue
        bot = _find_bot(row.bot_name)
        if call is not None and call.status == C.COMPLETED and bot is None:
            continue
        if call is not None and call.status == C.AWAITING_APPROVAL:
            if bot is None:
                continue
            if row.status == "awaiting_approval" and not live_refusal(row, bot):
                continue
        before = row.status
        if reconcile(row.pk, bot=bot) != before:
            handled += 1
    pending = (
        rows.select_related("session")
        .filter(
            status__in=_TERMINAL,
            outbox_target__channel="telegram",
            outbox_state__in=("", "due"),
        )
        .order_by("updated_at")[:50]
    )
    for row in pending:
        if not _row_integrity_ok(row):
            _log_integrity_failure("sweep_service_requests", row.pk)
            continue
        if row.outbox_notice_key:
            notice = TelegramNotice.objects.filter(
                notice_key=row.outbox_notice_key
            ).first()
            if notice is not None:
                if notice.notice in _TERMINAL_NOTICE_OUTBOX_STATE:
                    sync_service_notice_state(
                        str(row.pk), row.outbox_notice_key, notice.notice
                    )
                continue  # recorded: the Telegram notice sweep owns its delivery
        bot = _find_bot(row.bot_name)
        if bot is None:
            continue
        post_outbox(row.pk, bot)
        handled += 1
    return handled
