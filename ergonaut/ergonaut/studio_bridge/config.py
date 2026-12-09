"""Fail-closed configuration, digest-only verifier checks, and protected policy loading."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from django.conf import settings

PROTOCOL_VERSION = "studio-render-bridge-v1"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
ALLOWED_OPERATIONS = frozenset({"submit", "status", "artifact_read"})
DEFAULT_SERVICE_ID = "storytime-studio"
DEFAULT_BOT_NAME = "storytime"
DEFAULT_TIMESTAMP_SKEW_SECONDS = 60
MAX_INTENTS_HARD_CAP = 500
MAX_IN_FLIGHT_HARD_CAP = 2
MAX_ATTEMPTS_HARD_CAP = 4


class BridgeError(Exception):
    """Typed, non-secret error raised by the Studio render bridge."""

    def __init__(self, status_code: int, code: str, message: str, *, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}

    def as_payload(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.extra:
            err.update(self.extra)
        return {"error": err}


@dataclass(frozen=True)
class VerifiedCredential:
    """Result of constant-time digest-only bearer verification (never holds raw token)."""

    service_id: str
    slot: str  # "primary" | "next"
    fingerprint: str  # first 12 hex chars of verifier SHA-256 (non-secret identifier)
    verified_digest: str = field(repr=False)  # exact 64-hex verifier SHA-256 (never logged/serialized)


@dataclass(frozen=True)
class ProjectBinding:
    """Server-owned binding from an approved Studio project to a canonical Storytime project."""

    studio_project_id: str
    storytime_project: str
    allowed_episodes: frozenset[str]
    free_route_only: bool
    auto_authorize_free: bool
    auto_drain_enabled: bool
    approved_script_sha256s: frozenset[str]
    require_script_approval_ref: bool
    max_intents_per_request: int
    max_in_flight: int
    max_attempts: int
    allowed_kinds: frozenset[str]
    max_intents_by_kind: dict[str, int]
    max_video_seconds: int
    max_speech_chars: int


@dataclass(frozen=True)
class AccountBinding:
    """Server-owned mapping from a verified Studio account ID to a verified Telegram actor + session."""

    studio_account_id: str
    telegram_user_id: int
    ergonaut_username: str
    allowed_roles: frozenset[str]
    owning_session_id: str
    approved_projects: dict[str, ProjectBinding]


@dataclass(frozen=True)
class BridgePolicy:
    """Protected server-side allowlist, credential-to-account bindings, and project bindings."""

    schema_version: int
    service_id: str
    bot_name: str
    allowed_operations: frozenset[str]
    credential_bindings: dict[str, frozenset[str]]
    account_bindings: dict[str, AccountBinding]
    policy_digest: str


@dataclass(frozen=True)
class BridgeRuntimeConfig:
    """Validated runtime configuration for the Studio render bridge."""

    enabled: bool
    service_id: str
    token_sha256: str
    token_sha256_next: str
    revoked_sha256s: frozenset[str]
    transport_mode: str
    allowed_hosts: frozenset[str]
    timestamp_skew_seconds: int
    allow_fixture_adapter: bool
    policy: BridgePolicy


def is_valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA256_RE.fullmatch(value))


def compute_token_sha256(raw_token: str) -> str:
    """Compute canonical receiver verifier digest over exact UTF-8 token bytes."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _parse_int_id(value: Any, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise BridgeError(503, "bridge_misconfigured", f"Bridge policy field {field!r} must be a positive integer")
    return value


def _parse_bounded_int(value: Any, *, field: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise BridgeError(
            503,
            "bridge_misconfigured",
            f"Bridge policy field {field!r} must be an integer between {minimum} and {maximum}",
        )
    return value


def _parse_nonempty_str(value: Any, *, field: str, max_len: int = 128) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > max_len:
        raise BridgeError(503, "bridge_misconfigured", f"Bridge policy field {field!r} must be a non-empty string")
    return value.strip()


def _parse_project_binding(studio_project_id: str, raw: Any) -> ProjectBinding:
    if not isinstance(raw, dict):
        raise BridgeError(503, "bridge_misconfigured", f"Project binding {studio_project_id!r} must be an object")
    allowed_keys = {
        "storytime_project",
        "allowed_episodes",
        "free_route_only",
        "auto_authorize_free",
        "auto_drain_enabled",
        "approved_script_sha256s",
        "require_script_approval_ref",
        "max_intents_per_request",
        "max_in_flight",
        "max_attempts",
        "allowed_kinds",
        "max_intents_by_kind",
        "max_video_seconds",
        "max_speech_chars",
    }
    unknown = set(raw) - allowed_keys
    if unknown:
        raise BridgeError(
            503,
            "bridge_misconfigured",
            f"Project binding {studio_project_id!r} contains unsupported keys: {sorted(unknown)}",
        )
    storytime_project = _parse_nonempty_str(
        raw.get("storytime_project"), field=f"approved_projects.{studio_project_id}.storytime_project", max_len=90
    )
    if raw.get("free_route_only") is not True:
        raise BridgeError(
            503,
            "bridge_misconfigured",
            f"Project binding {studio_project_id!r} must explicitly set free_route_only=true",
        )
    raw_episodes = raw.get("allowed_episodes")
    if not isinstance(raw_episodes, list) or not raw_episodes:
        raise BridgeError(
            503,
            "bridge_misconfigured",
            f"Project binding {studio_project_id!r} must list at least one allowed episode",
        )
    episodes = frozenset(
        _parse_nonempty_str(ep, field=f"approved_projects.{studio_project_id}.allowed_episodes[]", max_len=40)
        for ep in raw_episodes
    )
    raw_script_hashes = raw.get("approved_script_sha256s") or []
    if not isinstance(raw_script_hashes, list):
        raise BridgeError(
            503,
            "bridge_misconfigured",
            f"Project binding {studio_project_id!r} approved_script_sha256s must be a list",
        )
    script_hashes: list[str] = []
    for digest in raw_script_hashes:
        if not is_valid_sha256(digest):
            raise BridgeError(
                503,
                "bridge_misconfigured",
                f"Project binding {studio_project_id!r} has invalid SHA-256 in approved_script_sha256s",
            )
        script_hashes.append(digest)

    auto_authorize_free = raw.get("auto_authorize_free", False)
    auto_drain_enabled = raw.get("auto_drain_enabled", False)
    require_script_approval_ref = raw.get("require_script_approval_ref", True)
    if not all(isinstance(v, bool) for v in (auto_authorize_free, auto_drain_enabled, require_script_approval_ref)):
        raise BridgeError(
            503, "bridge_misconfigured", f"Project binding {studio_project_id!r} boolean flags must be booleans"
        )
    if auto_drain_enabled and not auto_authorize_free:
        raise BridgeError(
            503,
            "bridge_misconfigured",
            f"Project binding {studio_project_id!r} cannot enable auto_drain without auto_authorize_free",
        )

    max_intents = _parse_bounded_int(
        raw.get("max_intents_per_request", MAX_INTENTS_HARD_CAP),
        field="max_intents_per_request",
        minimum=1,
        maximum=MAX_INTENTS_HARD_CAP,
    )
    max_in_flight = _parse_bounded_int(
        raw.get("max_in_flight", MAX_IN_FLIGHT_HARD_CAP),
        field="max_in_flight",
        minimum=1,
        maximum=MAX_IN_FLIGHT_HARD_CAP,
    )
    max_attempts = _parse_bounded_int(
        raw.get("max_attempts", 1),
        field="max_attempts",
        minimum=1,
        maximum=MAX_ATTEMPTS_HARD_CAP,
    )
    raw_kinds = raw.get("allowed_kinds", ["image"])
    if (
        not isinstance(raw_kinds, list)
        or not raw_kinds
        or any(not isinstance(kind, str) or kind not in {"image", "video", "speech"} for kind in raw_kinds)
        or len(set(raw_kinds)) != len(raw_kinds)
    ):
        raise BridgeError(503, "bridge_misconfigured", "allowed_kinds must list unique supported kinds")
    raw_kind_caps = raw.get("max_intents_by_kind", {})
    if not isinstance(raw_kind_caps, dict) or set(raw_kind_caps) - {"image", "video", "speech"}:
        raise BridgeError(503, "bridge_misconfigured", "max_intents_by_kind must map supported kinds to limits")
    kind_hard_caps = {"image": MAX_INTENTS_HARD_CAP, "video": 4, "speech": 8}
    kind_caps = {
        kind: _parse_bounded_int(
            raw_kind_caps.get(kind, hard_cap), field=f"max_intents_by_kind.{kind}", minimum=1, maximum=hard_cap
        )
        for kind, hard_cap in kind_hard_caps.items()
    }
    max_video_seconds = _parse_bounded_int(
        raw.get("max_video_seconds", 5), field="max_video_seconds", minimum=1, maximum=5
    )
    max_speech_chars = _parse_bounded_int(
        raw.get("max_speech_chars", 2000), field="max_speech_chars", minimum=1, maximum=2000
    )
    return ProjectBinding(
        studio_project_id=studio_project_id,
        storytime_project=storytime_project,
        allowed_episodes=episodes,
        free_route_only=True,
        auto_authorize_free=auto_authorize_free,
        auto_drain_enabled=auto_drain_enabled,
        approved_script_sha256s=frozenset(script_hashes),
        require_script_approval_ref=require_script_approval_ref,
        max_intents_per_request=max_intents,
        max_in_flight=max_in_flight,
        max_attempts=max_attempts,
        allowed_kinds=frozenset(raw_kinds),
        max_intents_by_kind=kind_caps,
        max_video_seconds=max_video_seconds,
        max_speech_chars=max_speech_chars,
    )


def parse_bridge_policy(raw: Any, *, expected_service_id: str) -> BridgePolicy:
    """Validate protected server-side bridge policy; fail closed on any error."""
    if not isinstance(raw, dict):
        raise BridgeError(503, "bridge_misconfigured", "Bridge policy must be a JSON object")
    allowed_top_keys = {
        "schema_version",
        "service_id",
        "bot_name",
        "allowed_operations",
        "credential_bindings",
        "account_bindings",
    }
    unknown_top = set(raw) - allowed_top_keys
    if unknown_top:
        raise BridgeError(
            503, "bridge_misconfigured", f"Bridge policy contains unsupported keys: {sorted(unknown_top)}"
        )
    if raw.get("schema_version") != 1:
        raise BridgeError(503, "bridge_misconfigured", "Bridge policy schema_version must be 1")
    service_id = _parse_nonempty_str(raw.get("service_id"), field="service_id", max_len=100)
    if service_id != expected_service_id:
        raise BridgeError(503, "bridge_misconfigured", "Bridge policy service_id does not match runtime service_id")
    bot_name = _parse_nonempty_str(raw.get("bot_name", DEFAULT_BOT_NAME), field="bot_name", max_len=100)

    raw_ops = raw.get("allowed_operations")
    if not isinstance(raw_ops, list) or not raw_ops:
        raise BridgeError(503, "bridge_misconfigured", "Bridge policy allowed_operations must be a non-empty list")
    ops = frozenset(str(op) for op in raw_ops)
    if not ops.issubset(ALLOWED_OPERATIONS):
        disallowed = sorted(ops - ALLOWED_OPERATIONS)
        raise BridgeError(
            503,
            "bridge_misconfigured",
            f"Bridge policy contains forbidden operations: {disallowed}",
        )

    raw_bindings = raw.get("account_bindings")
    if not isinstance(raw_bindings, dict) or not raw_bindings:
        raise BridgeError(503, "bridge_misconfigured", "Bridge policy account_bindings must be a non-empty mapping")

    bindings: dict[str, AccountBinding] = {}
    allowed_binding_keys = {
        "telegram_user_id",
        "ergonaut_username",
        "allowed_roles",
        "owning_session_id",
        "approved_projects",
    }
    for raw_account_id, entry in raw_bindings.items():
        account_id = _parse_nonempty_str(raw_account_id, field="account_bindings key", max_len=128)
        if not isinstance(entry, dict):
            raise BridgeError(503, "bridge_misconfigured", f"Account binding {account_id!r} must be an object")
        unknown_b = set(entry) - allowed_binding_keys
        if unknown_b:
            raise BridgeError(
                503,
                "bridge_misconfigured",
                f"Account binding {account_id!r} contains unsupported keys: {sorted(unknown_b)}",
            )
        telegram_user_id = _parse_int_id(entry.get("telegram_user_id"), field=f"{account_id}.telegram_user_id")
        ergonaut_username = _parse_nonempty_str(
            entry.get("ergonaut_username"), field=f"{account_id}.ergonaut_username", max_len=150
        )
        raw_roles = entry.get("allowed_roles")
        if not isinstance(raw_roles, list) or not raw_roles:
            raise BridgeError(
                503, "bridge_misconfigured", f"Account binding {account_id!r} allowed_roles must be a non-empty list"
            )
        allowed_roles = frozenset(
            _parse_nonempty_str(r, field=f"{account_id}.allowed_roles[]", max_len=64) for r in raw_roles
        )
        raw_session_id = _parse_nonempty_str(
            entry.get("owning_session_id"), field=f"{account_id}.owning_session_id", max_len=64
        )
        try:
            owning_session_id = str(uuid.UUID(raw_session_id))
        except ValueError as exc:
            raise BridgeError(
                503, "bridge_misconfigured", f"Account binding {account_id!r} owning_session_id must be a valid UUID"
            ) from exc

        raw_projects = entry.get("approved_projects")
        if not isinstance(raw_projects, dict) or not raw_projects:
            raise BridgeError(
                503,
                "bridge_misconfigured",
                f"Account binding {account_id!r} approved_projects must be a non-empty mapping",
            )
        projects: dict[str, ProjectBinding] = {}
        for raw_pid, raw_proj in raw_projects.items():
            pid = _parse_nonempty_str(raw_pid, field=f"{account_id}.approved_projects key", max_len=128)
            projects[pid] = _parse_project_binding(pid, raw_proj)

        bindings[account_id] = AccountBinding(
            studio_account_id=account_id,
            telegram_user_id=telegram_user_id,
            ergonaut_username=ergonaut_username,
            allowed_roles=allowed_roles,
            owning_session_id=owning_session_id,
            approved_projects=projects,
        )

    raw_cred_bindings = raw.get("credential_bindings")
    if not isinstance(raw_cred_bindings, dict) or not raw_cred_bindings:
        raise BridgeError(
            503,
            "bridge_misconfigured",
            "Bridge policy credential_bindings must explicitly map verifier SHA-256 digests to allowed Studio accounts",
        )
    cred_bindings: dict[str, frozenset[str]] = {}
    for raw_digest, raw_accounts in raw_cred_bindings.items():
        if not is_valid_sha256(raw_digest):
            raise BridgeError(
                503, "bridge_misconfigured", "Bridge policy credential_bindings keys must be 64-hex SHA-256 digests"
            )
        if not isinstance(raw_accounts, list) or not raw_accounts:
            raise BridgeError(
                503,
                "bridge_misconfigured",
                "Bridge policy credential_bindings entries must be non-empty lists of Studio account IDs",
            )
        bound_accounts: list[str] = []
        for acct in raw_accounts:
            acct_id = _parse_nonempty_str(acct, field="credential_bindings[]", max_len=128)
            if acct_id not in bindings:
                raise BridgeError(
                    503,
                    "bridge_misconfigured",
                    f"Bridge policy credential_bindings references unknown Studio account {acct_id!r}",
                )
            bound_accounts.append(acct_id)
        cred_bindings[raw_digest] = frozenset(bound_accounts)

    canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    policy_digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return BridgePolicy(
        schema_version=1,
        service_id=service_id,
        bot_name=bot_name,
        allowed_operations=ops,
        credential_bindings=cred_bindings,
        account_bindings=bindings,
        policy_digest=policy_digest,
    )


def _load_raw_policy() -> Any:
    policy_file = str(getattr(settings, "STORYTIME_RENDER_BRIDGE_POLICY_FILE", "") or "").strip()
    policy_json = getattr(settings, "STORYTIME_RENDER_BRIDGE_POLICY_JSON", "")
    if policy_file:
        path = Path(policy_file)
        if not path.is_file():
            raise BridgeError(503, "bridge_misconfigured", "Bridge policy file is missing")
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BridgeError(503, "bridge_misconfigured", "Bridge policy file could not be parsed") from exc
    if isinstance(policy_json, dict) and policy_json:
        return policy_json
    if isinstance(policy_json, str) and policy_json.strip():
        try:
            return json.loads(policy_json)
        except json.JSONDecodeError as exc:
            raise BridgeError(503, "bridge_misconfigured", "Bridge policy JSON could not be parsed") from exc
    raise BridgeError(503, "bridge_misconfigured", "Bridge policy is not configured")


def load_runtime_config() -> BridgeRuntimeConfig:
    """Load and validate runtime settings fail-closed on every request."""
    enabled = bool(getattr(settings, "STORYTIME_RENDER_BRIDGE_ENABLED", False))
    if not enabled:
        raise BridgeError(503, "bridge_disabled", "Studio render bridge is disabled")

    service_id = _parse_nonempty_str(
        getattr(settings, "STORYTIME_RENDER_BRIDGE_SERVICE_ID", DEFAULT_SERVICE_ID),
        field="STORYTIME_RENDER_BRIDGE_SERVICE_ID",
        max_len=100,
    )
    primary = str(getattr(settings, "STORYTIME_RENDER_BRIDGE_TOKEN_SHA256", "") or "").strip()
    next_digest = str(getattr(settings, "STORYTIME_RENDER_BRIDGE_TOKEN_SHA256_NEXT", "") or "").strip()
    if not is_valid_sha256(primary):
        raise BridgeError(
            503,
            "bridge_misconfigured",
            "STORYTIME_RENDER_BRIDGE_TOKEN_SHA256 must be a 64-character lowercase hex SHA-256 digest",
        )
    if next_digest and not is_valid_sha256(next_digest):
        raise BridgeError(
            503,
            "bridge_misconfigured",
            "STORYTIME_RENDER_BRIDGE_TOKEN_SHA256_NEXT must be empty or a 64-character lowercase hex SHA-256 digest",
        )

    raw_revoked = getattr(settings, "STORYTIME_RENDER_BRIDGE_REVOKED_SHA256", "")
    if isinstance(raw_revoked, set | frozenset | list | tuple):
        revoked_items = [str(v).strip() for v in raw_revoked if str(v).strip()]
    else:
        revoked_items = [part.strip() for part in str(raw_revoked or "").split(",") if part.strip()]
    for digest in revoked_items:
        if not is_valid_sha256(digest):
            raise BridgeError(
                503,
                "bridge_misconfigured",
                "STORYTIME_RENDER_BRIDGE_REVOKED_SHA256 contains a malformed digest",
            )
    revoked_set = frozenset(revoked_items)

    transport_mode = str(getattr(settings, "STORYTIME_RENDER_BRIDGE_TRANSPORT_MODE", "direct_tls") or "").strip()
    if transport_mode != "direct_tls":
        raise BridgeError(
            503,
            "bridge_misconfigured",
            "STORYTIME_RENDER_BRIDGE_TRANSPORT_MODE must be 'direct_tls'",
        )

    raw_hosts = getattr(settings, "STORYTIME_RENDER_BRIDGE_ALLOWED_HOSTS", "")
    if isinstance(raw_hosts, set | frozenset | list | tuple):
        hosts = frozenset(str(h).strip().lower() for h in raw_hosts if str(h).strip())
    else:
        hosts = frozenset(h.strip().lower() for h in str(raw_hosts or "").split(",") if h.strip())
    if not hosts or "*" in hosts:
        raise BridgeError(
            503,
            "bridge_misconfigured",
            "STORYTIME_RENDER_BRIDGE_ALLOWED_HOSTS must list explicit non-wildcard bridge hostnames",
        )

    skew = _parse_bounded_int(
        int(getattr(settings, "STORYTIME_RENDER_BRIDGE_TIMESTAMP_SKEW_SECONDS", DEFAULT_TIMESTAMP_SKEW_SECONDS)),
        field="STORYTIME_RENDER_BRIDGE_TIMESTAMP_SKEW_SECONDS",
        minimum=5,
        maximum=300,
    )
    allow_fixture_adapter = bool(getattr(settings, "STORYTIME_RENDER_BRIDGE_ALLOW_FIXTURE_ADAPTER", False))
    policy = parse_bridge_policy(_load_raw_policy(), expected_service_id=service_id)

    return BridgeRuntimeConfig(
        enabled=True,
        service_id=service_id,
        token_sha256=primary,
        token_sha256_next=next_digest,
        revoked_sha256s=revoked_set,
        transport_mode=transport_mode,
        allowed_hosts=hosts,
        timestamp_skew_seconds=skew,
        allow_fixture_adapter=allow_fixture_adapter,
        policy=policy,
    )


def verify_bearer_token(raw_token: str, config: BridgeRuntimeConfig) -> VerifiedCredential:
    """Verify raw bearer token against digest-only verifiers in constant time.

    Checks revocation first, evaluates both primary and next slots without early
    return timing leakage, and never stores or logs the raw token.
    """
    if not isinstance(raw_token, str) or not raw_token or len(raw_token) < 16 or len(raw_token) > 512:
        raise BridgeError(401, "unauthorized", "Invalid bridge bearer credential")
    if any(ch.isspace() for ch in raw_token):
        raise BridgeError(401, "unauthorized", "Invalid bridge bearer credential")

    presented_digest = compute_token_sha256(raw_token)

    revoked_match = False
    for revoked in config.revoked_sha256s:
        if hmac.compare_digest(presented_digest, revoked):
            revoked_match = True

    primary_match = hmac.compare_digest(presented_digest, config.token_sha256)
    next_match = bool(config.token_sha256_next) and hmac.compare_digest(presented_digest, config.token_sha256_next)

    if revoked_match:
        raise BridgeError(401, "credential_revoked", "Bridge credential has been revoked")
    if primary_match:
        return VerifiedCredential(
            service_id=config.service_id,
            slot="primary",
            fingerprint=config.token_sha256[:12],
            verified_digest=config.token_sha256,
        )
    if next_match:
        return VerifiedCredential(
            service_id=config.service_id,
            slot="next",
            fingerprint=config.token_sha256_next[:12],
            verified_digest=config.token_sha256_next,
        )
    raise BridgeError(401, "unauthorized", "Invalid bridge bearer credential")
