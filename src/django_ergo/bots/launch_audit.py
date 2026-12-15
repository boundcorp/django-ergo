"""Offline audit of exported launch receipts. No provider/Orca/model calls."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

# Mirrors bots.routing.NATIVE_CLI (this auditor runs without Django): Claude
# and OpenAI subscriptions run only on their native CLI.
NATIVE_CLI = {"anthropic": "claude", "openai": "codex", "openai-codex": "codex"}
# Bounded request fields an export may carry (never the brief).
REQUEST_FIELDS = ("tier", "agent", "model", "effort")


def project_launch(row):
    """Export only bounded policy evidence, never task briefs or credentials."""
    request = row.request or {}
    spec = request.get("spec") or {}
    state = (row.worker.state if row.worker_id else row.watch_state) or {}
    evidence = row.evidence or {}
    handle = row.handle or {}
    receipt = state.get("dispatch_receipt") or {}
    return {
        "launch_id": str(row.pk),
        "created_at": row.created_at.isoformat(),
        "task": handle.get("task"),
        "dispatch": handle.get("dispatch"),
        "scope": request.get("scope"),
        "worktree": handle.get("worktree") or spec.get("workspace"),
        "required_tier": receipt.get("required_tier"),
        "reuse": evidence.get("reuse") or receipt.get("reuse"),
        "pin": receipt.get("pin"),
        "selection": receipt.get("selection") or evidence.get("routing_failure"),
        # A refused admission never wrote a receipt: fall back to the stored
        # request's bounded routing fields.
        "requested": receipt.get("requested")
        or {key: spec.get(key, "") for key in REQUEST_FIELDS},
        "selected": receipt.get("selected"),
        # The executed command wins: agy's canonical child argv (``launched``)
        # over a worker-start that only handed Orca a ready terminal.
        "requested_argv": evidence.get("requested_argv"),
        "accepted_argv": (receipt.get("launched") or {}).get("argv")
        or evidence.get("accepted_argv"),
        "orca_worker_start_argv": evidence.get("orca_worker_start_argv"),
        "argv_provenance": "launched.argv (agy_child_argv)"
        if (receipt.get("launched") or {}).get("argv")
        else evidence.get("argv_provenance", "unknown"),
        "planned": receipt.get("planned"),
        "launched": receipt.get("launched"),
        "actual_model": receipt.get("actual_model"),
        "actual_model_provenance": receipt.get("actual_model_provenance", "unknown"),
        "launch_model": receipt.get("launch_model"),
        "launch_model_provenance": receipt.get("launch_model_provenance", "unknown"),
        "billing_mode": receipt.get("billing_mode", "unknown"),
        "billing_mode_provenance": receipt.get("billing_mode_provenance", "unknown"),
        "billing_verified": False,
        "guard_outcome": receipt.get("guard_outcome")
        or ("refused" if evidence.get("admission_refusal") else "unknown"),
        "guard_reason": evidence.get("admission_refusal"),
        "status": row.status,
        "failure_types": [
            attempt.get("error_type")
            for attempt in evidence.get("terminated_attempts", [])
        ],
    }


def guard_outcome(record) -> str:
    """``admitted`` (an actual launch), ``refused`` or ``unknown``."""
    outcome = record.get("guard_outcome")
    return outcome if outcome in {"admitted", "refused"} else "unknown"


def native_cli_violation(agent, model) -> bool:
    namespace, separator, _ = (model or "").partition("/")
    required = NATIVE_CLI.get(namespace) if separator else None
    return bool(agent and required and agent != required)


def audit(records, limit=20):  # noqa: C901, PLR0912
    """The first ``limit`` actual (admitted) launches; refusals are counted
    separately and never fill the target."""
    seen = set()
    launches = []
    refused = []
    unclassified = []
    for record in records:
        identity = record.get("launch_id")
        if not identity or identity in seen:
            continue
        seen.add(identity)
        selection = record.get("selection") or {}
        unknown = [
            name
            for name in (
                "task",
                "scope",
                "worktree",
                "required_tier",
                "requested_argv",
                "accepted_argv",
            )
            if not record.get(name)
        ]
        if record.get("actual_model") in (None, "", "unobserved", "unknown"):
            unknown.append("actual_model")
        if not record.get("billing_verified"):
            unknown.append("billing_verification")
        if not selection.get("candidates"):
            unknown.append("candidate_evidence")
        pin = record.get("pin") or {}
        selected = record.get("selected") or {}
        requested = record.get("requested") or {}
        # Mirrors bots.agents.explicit_gpt; this auditor runs without Django.
        requested_model = (requested.get("model") or "").lower()
        explicit_gpt = (
            requested.get("agent") == "codex"
            or "gpt-" in requested_model
            or requested_model.partition("/")[0] in {"openai", "openai-codex"}
        )
        violations = []
        if explicit_gpt and (
            not pin.get("reason")
            or pin.get("kind") not in {"user_pin", "capability", "continuation"}
        ):
            violations.append("explicit_gpt_reason_missing")
        if pin.get("kind") == "user_pin" and not pin.get("authority"):
            violations.append("user_pin_authority_missing")
        if record.get("billing_mode") == "metered":
            violations.append("paid_route")
        if any(
            native_cli_violation(side.get("agent"), side.get("model"))
            for side in (requested, selected)
        ):
            violations.append("native_cli_violation")
        outcome = guard_outcome(record)
        if outcome == "unknown":
            unknown.append("guard_outcome")
        entry = {
            **record,
            "selected": selected,
            "unknown": unknown,
            "violations": violations,
        }
        if outcome == "refused":
            refused.append(entry)
            continue
        if outcome == "unknown":
            unclassified.append(entry)
            continue
        launches.append(entry)
        if len(launches) >= limit:
            break
    return {
        "target": limit,
        "observed": len(launches),
        "remaining": max(0, limit - len(launches)),
        "refused": len(refused),
        "unclassified": len(unclassified),
        "violations": sum(bool(r["violations"]) for r in launches),
        "refused_violations": sum(bool(r["violations"]) for r in refused),
        "launches": launches,
        "refusals": refused,
        "unclassified_records": unclassified,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "input", type=Path, help="JSONL exported from natural launch journals"
    )
    args = parser.parse_args()
    records = [
        json.loads(line) for line in args.input.read_text().splitlines() if line.strip()
    ]
    print(json.dumps(audit(records), indent=2))  # noqa: T201


if __name__ == "__main__":
    main()
