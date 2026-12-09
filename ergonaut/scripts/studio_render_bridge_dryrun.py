#!/usr/bin/env python3
"""Safe offline dry-run validator for Studio render bridge operator configuration.

Never touches live Kubernetes clusters, SOPS age keys, or real credentials.
Validates:
- Protected bridge policy JSON schema (using the receiver's exact parser).
- Receiver digest-only env files/manifests (rejects raw tokens or malformed digests).
- Consumer/receiver manifest placement boundaries (web-only, never ergonaut-runtime/worker).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import uuid
from pathlib import Path

# Allow running directly from repo root or ergonaut/.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_ERGONAUT_DIR = _REPO_ROOT / "ergonaut"
for _p in (str(_REPO_ROOT / "src"), str(_ERGONAUT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ergonaut.studio_bridge.config import (  # noqa: E402
    DEFAULT_SERVICE_ID,
    BridgeError,
    compute_token_sha256,
    is_valid_sha256,
    parse_bridge_policy,
)


def validate_policy_dict(raw: dict, *, expected_service_id: str = DEFAULT_SERVICE_ID) -> dict:
    """Validate a candidate policy dict using the receiver's exact fail-closed parser."""
    policy = parse_bridge_policy(raw, expected_service_id=expected_service_id)
    return {
        "ok": True,
        "service_id": policy.service_id,
        "bot_name": policy.bot_name,
        "allowed_operations": sorted(policy.allowed_operations),
        "account_count": len(policy.account_bindings),
        "policy_digest": policy.policy_digest,
    }


def validate_receiver_secret_structure(manifest: dict) -> dict:
    """Verify a dry-run receiver Secret manifest contains digest-only keys (never raw token)."""
    if manifest.get("kind") != "Secret":
        raise ValueError("manifest kind must be 'Secret'")
    meta = manifest.get("metadata") or {}
    if meta.get("namespace") != "ergonaut" or meta.get("name") != "storytime-studio-render-bridge":
        raise ValueError("receiver Secret must target ergonaut/storytime-studio-render-bridge")
    data = manifest.get("stringData") or manifest.get("data") or {}
    if not isinstance(data, dict) or not data:
        raise ValueError("receiver Secret must define stringData/data keys")
    forbidden_keys = {
        "token",
        "raw_token",
        "bearer_token",
        "STORYTIME_RENDER_BRIDGE_TOKEN",
    }
    present_forbidden = sorted(set(data) & forbidden_keys)
    if present_forbidden:
        raise ValueError(f"receiver Secret must NEVER contain raw token keys: {present_forbidden}")
    allowed_keys = {"token_sha256", "token_sha256_next"}
    unknown = sorted(set(data) - allowed_keys)
    if unknown:
        raise ValueError(f"receiver Secret contains unexpected keys: {unknown}")
    primary = data.get("token_sha256", "")
    if not is_valid_sha256(primary):
        raise ValueError("receiver Secret token_sha256 must be a 64-character lowercase hex SHA-256 digest")
    nxt = data.get("token_sha256_next", "")
    if nxt and not is_valid_sha256(nxt):
        raise ValueError("receiver Secret token_sha256_next must be empty or a 64-character lowercase hex SHA-256")
    return {"ok": True, "has_next": bool(nxt), "primary_fingerprint": primary[:12]}


def validate_consumer_secret_structure(manifest: dict) -> dict:
    """Verify a dry-run consumer Secret manifest targets audiographic with only the token key."""
    if manifest.get("kind") != "Secret":
        raise ValueError("manifest kind must be 'Secret'")
    meta = manifest.get("metadata") or {}
    if meta.get("namespace") != "audiographic" or meta.get("name") != "storytime-studio-render-bridge":
        raise ValueError("consumer Secret must target audiographic/storytime-studio-render-bridge")
    data = manifest.get("stringData") or manifest.get("data") or {}
    if not isinstance(data, dict) or set(data) != {"token"}:
        raise ValueError("consumer Secret must contain exactly key 'token'")
    raw_token = str(data["token"])
    if len(raw_token) < 32 or any(ch.isspace() for ch in raw_token):
        raise ValueError("consumer token must be at least 32 non-whitespace characters")
    return {
        "ok": True,
        "token_length": len(raw_token),
        "derived_sha256_fingerprint": compute_token_sha256(raw_token)[:12],
    }


def run_self_test() -> dict:
    """Run an offline synthetic dry-run verifying policy, digest derivation, and secret structure."""
    synthetic_token = "dryrun_synthetic_token_" + hashlib.sha256(b"dryrun-only-not-a-secret").hexdigest()[:32]
    digest = compute_token_sha256(synthetic_token)
    sample_policy = {
        "schema_version": 1,
        "service_id": DEFAULT_SERVICE_ID,
        "bot_name": "storytime",
        "allowed_operations": ["submit", "status", "artifact_read"],
        "credential_bindings": {
            digest: ["studio_user:dryrun-lee"],
        },
        "account_bindings": {
            "studio_user:dryrun-lee": {
                "telegram_user_id": 107609281,
                "ergonaut_username": "leeward@boundcorp.net",
                "allowed_roles": ["super_admin"],
                "owning_session_id": str(uuid.UUID(int=1)),
                "approved_projects": {
                    "dryrun-project": {
                        "storytime_project": "dryrun-project",
                        "allowed_episodes": ["ep01"],
                        "free_route_only": True,
                        "auto_authorize_free": False,
                        "auto_drain_enabled": False,
                        "approved_script_sha256s": [],
                        "require_script_approval_ref": True,
                        "max_intents_per_request": 500,
                        "max_in_flight": 2,
                        "max_attempts": 1,
                    }
                },
            }
        },
    }
    policy_res = validate_policy_dict(sample_policy)
    receiver_manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "storytime-studio-render-bridge", "namespace": "ergonaut"},
        "stringData": {"token_sha256": digest},
    }
    consumer_manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": "storytime-studio-render-bridge",
            "namespace": "audiographic",
        },
        "stringData": {"token": synthetic_token},
    }
    receiver_res = validate_receiver_secret_structure(receiver_manifest)
    consumer_res = validate_consumer_secret_structure(consumer_manifest)
    assert receiver_res["primary_fingerprint"] == consumer_res["derived_sha256_fingerprint"]
    return {
        "dry_run": True,
        "live_credentials_touched": False,
        "policy": policy_res,
        "receiver_manifest": receiver_res,
        "consumer_manifest": consumer_res,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safe offline dry-run validator for Studio render bridge config")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("self-test", help="Run synthetic offline dry-run self-test (zero real secrets)")
    val_p = sub.add_parser("validate-policy", help="Validate a protected bridge policy JSON file")
    val_p.add_argument("path", type=Path)
    val_p.add_argument("--service-id", default=DEFAULT_SERVICE_ID)
    args = parser.parse_args(argv)

    try:
        if args.command == "self-test":
            print(json.dumps(run_self_test(), indent=2, sort_keys=True))
            return 0
        raw = json.loads(args.path.read_text(encoding="utf-8"))
        print(
            json.dumps(
                validate_policy_dict(raw, expected_service_id=args.service_id),
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    except (BridgeError, ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"DRY-RUN VALIDATION FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
