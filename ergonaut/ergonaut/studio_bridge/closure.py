"""Terminal "no queue work recorded" closure of one stalled image bridge job.

Operator only (``studio_close_no_work``): no HTTP route, no bot tool, no force
option and no reopen. A dry run is the default and writes nothing; applying
needs the authorization reference, the operator and the evidence digest a dry
run printed, and recomputes that digest under lock.

What it establishes: the receiver's own records are intact and show no open,
unfinished or delegated work and no queue row or approval for the job in any
scope, and the database then refuses to create any. It does **not** establish
that no provider ever saw the work: nothing here queries a provider, so work
done outside the queue, or a record removed before this ran, stays unprovable.
The label is therefore ``no_queue_work_recorded_and_blocked``.

Every lock is ``NOWAIT`` (or an advisory try-lock), so closure never waits and
never deadlocks: a concurrent writer makes it refuse with ``closure_busy``.
Anything missing, unreadable or unexpected refuses with zero writes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from typing import Any

from django.db import OperationalError, connection, transaction
from django.db.models import Q, TextField
from django.db.models.functions import Cast
from django_ergo.bots import service_intake
from django_ergo.conversation.models import (
    AgentLaunch,
    ConversationSession,
    ExternalServiceRequest,
    MessageBlock,
    SessionMessage,
    StructuredCall,
    ThreadMessage,
    Wake,
    Worker,
)

from ergonaut.apps.bots.models import (
    StudioBridgeArtifact,
    StudioBridgeClosure,
    StudioBridgeIntent,
    StudioBridgeJob,
    StudioBridgeQueueBinding,
)
from ergonaut.studio_bridge import intake, kinds
from ergonaut.studio_bridge.config import MAX_ATTEMPTS_HARD_CAP, BridgeError, is_valid_sha256
from ergonaut.studio_bridge.queue_ids import queue_intent_id

log = logging.getLogger(__name__)

LABEL = "no_queue_work_recorded_and_blocked"
CRITERION_VERSION = "a0-2026-12-09"
# Tools a stalled turn may have called: they load instructions or post the reply, and change no queue.
INERT_TOOLS = frozenset({"ergo_skill_load", "ergo_skill_unload", "ergo_skills_list", "send_reply"})
BOT_TABLES = (
    "ClosedQueueIntent",
    "ImageJob",
    "ImageJobEvent",
    "ImageQueueControl",
    "RyanImageApproval",
    "RyanImageDrain",
    "SpeechJob",
    "VideoJob",
)
TERMINAL_REQUEST = ("completed", "failed", "refused")
# An allowlist: a blank, unknown or newer status is not evidence that a call ended.
TERMINAL_CALL = ("completed", "failed", "turn_limited", "stopped")


class ClosureRefused(Exception):
    """Nothing was written. ``code`` is a short non-secret reason."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def _refuse_if(condition: Any, code: str, detail: str = "") -> None:
    if condition:
        raise ClosureRefused(code, detail)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _tables(bot: Any) -> dict[str, Any]:
    try:
        return {name: bot.table(name) for name in BOT_TABLES}
    except Exception as exc:
        raise ClosureRefused(
            "queue_fence_unavailable", "the bot has no queue tables with the closed-intent fence"
        ) from exc


def _require_guards(tables: dict[str, Any]) -> None:
    """The database guards, not this process's code, are what holds after closure."""
    guards = [
        (StudioBridgeClosure, "studio_closure_guard"),
        (StudioBridgeJob, "studio_job_guard"),
        (StudioBridgeIntent, "studio_intent_guard"),
        (StudioBridgeQueueBinding, "studio_binding_guard"),
        (StudioBridgeArtifact, "studio_artifact_guard"),
        (tables["ImageJob"], "storytime_queue_job_fence"),
        (tables["VideoJob"], "storytime_queue_job_fence"),
        (tables["SpeechJob"], "storytime_queue_job_fence"),
        (tables["RyanImageApproval"], "storytime_image_approval_fence"),
        (tables["ClosedQueueIntent"], "storytime_closed_queue_intent_fence"),
    ]
    with connection.cursor() as cursor:
        cursor.execute("SHOW transaction_isolation")
        _refuse_if(cursor.fetchone()[0] != "read committed", "isolation_unsupported")
        for model, trigger in guards:
            cursor.execute(
                "SELECT 1 FROM pg_trigger WHERE tgrelid = to_regclass(%s) AND tgname = %s AND tgenabled = 'O'",
                [model._meta.db_table, trigger],
            )
            _refuse_if(cursor.fetchone() is None, "guard_missing", f"{trigger} on {model._meta.db_table}")


def _lock_queue_ids(qids: list[str]) -> None:
    with connection.cursor() as cursor:
        for qid in sorted(qids):
            cursor.execute("SELECT storytime_queue_intent_try_lock(%s)", [qid])
            _refuse_if(not cursor.fetchone()[0], "closure_busy", "a queue writer holds one of the intent ids")


def _job_evidence(job: StudioBridgeJob, bot: Any) -> dict[str, Any]:
    from ergonaut.studio_bridge.service import _verify_job_intake_integrity

    _refuse_if(job.kind != kinds.IMAGE, "kind_unsupported", "only image jobs can be closed")
    _refuse_if(job.is_fixture, "fixture_job")
    _refuse_if(job.status != StudioBridgeJob.Status.UNCERTAIN, "job_not_stalled", job.status)
    _refuse_if(job.intake_status not in TERMINAL_REQUEST, "intake_not_terminal", job.intake_status)
    _refuse_if(
        job.authorized_free or job.free_authorization_id or job.cost_basis or job.auto_drain_enabled,
        "work_recorded",
        "the job records an authorization or auto-drain",
    )
    _verify_job_intake_integrity(job, bot=bot)
    return {
        "id": str(job.id),
        "service_id": job.service_id,
        "idempotency_key": job.idempotency_key,
        "request_sha256": job.request_sha256,
        "studio_account_id": job.studio_account_id,
        "mapped_telegram_user_id": job.mapped_telegram_user_id,
        "studio_project_id": job.studio_project_id,
        "storytime_project": job.storytime_project,
        "episode": job.episode,
        "script_revision": job.script_revision,
        "script_content_sha256": job.script_content_sha256,
        "kind": job.kind,
        "status": job.status,
        "intake_status": job.intake_status,
        "intake_body_sha256": job.intake_body_sha256,
        "source_job_label": job.source_job_label,
    }


def _intent_evidence(job: StudioBridgeJob, intents: list[StudioBridgeIntent]) -> list[dict[str, Any]]:
    from ergonaut.studio_bridge.service import normalize_intents

    _refuse_if(not intents, "no_intents")
    out = []
    for intent in intents:
        _refuse_if(
            intent.state != "unknown" or intent.provider_ref or intent.queue_fingerprint or intent.closed_out,
            "work_recorded",
            f"intent {intent.intent_id} has queue state",
        )
        recomputed = normalize_intents(
            [
                {
                    name: getattr(intent, name)
                    for name in (
                        "intent_id",
                        "shot",
                        "revision",
                        "attempt",
                        "prompt",
                        "aspect_ratio",
                        "megapixels",
                        "expand_prompt",
                        "seed",
                    )
                }
            ],
            max_intents=1,
            max_attempts=MAX_ATTEMPTS_HARD_CAP,
        )[0]
        _refuse_if(recomputed.fingerprint != intent.fingerprint, "fingerprint_mismatch", intent.intent_id)
        out.append(
            {
                "intent_id": intent.intent_id,
                "queue_intent_id": queue_intent_id(intent.intent_id),
                "shot": intent.shot,
                "revision": intent.revision,
                "attempt": intent.attempt,
                "fingerprint": intent.fingerprint,
                "state": intent.state,
                "provider_ref": intent.provider_ref,
                "queue_fingerprint": intent.queue_fingerprint,
                "closed_out": intent.closed_out,
                "reconciliation_required": intent.reconciliation_required,
            }
        )
    return out


def _binding_evidence(job, intents, bindings: list[StudioBridgeQueueBinding]) -> list[dict[str, Any]]:
    """Exactly one retained binding per intent, naming exactly this project, episode, id and fingerprint."""
    out = []
    for intent in intents:
        qid = queue_intent_id(intent.intent_id)
        found = [b for b in bindings if b.queue_intent_id == qid or b.original_intent_id == intent.intent_id]
        _refuse_if(len(found) != 1, "binding_mismatch", f"{len(found)} bindings for {intent.intent_id}")
        binding = found[0]
        _refuse_if(
            (binding.queue_intent_id, binding.original_intent_id, binding.fingerprint)
            != (qid, intent.intent_id, intent.fingerprint)
            or (binding.storytime_project, binding.episode) != (job.storytime_project, job.episode),
            "binding_mismatch",
            intent.intent_id,
        )
        _refuse_if(
            StudioBridgeIntent.objects.filter(intent_id=intent.intent_id).exclude(job=job).exists(),
            "intent_shared",
            f"another job uses intent {intent.intent_id}",
        )
        out.append(
            {
                "queue_intent_id": binding.queue_intent_id,
                "original_intent_id": binding.original_intent_id,
                "storytime_project": binding.storytime_project,
                "episode": binding.episode,
                "fingerprint": binding.fingerprint,
            }
        )
    return out


def _plan_check(job, row, intents) -> None:
    """The sealed plan must name exactly this job's intents."""
    plan = intake._plan_for_row(row)
    enqueue = plan[0]["arguments"]
    items = json.loads(enqueue["items_json"])
    _refuse_if(
        enqueue.get("job") != job.source_job_label
        or sorted(i["intent_id"] for i in items) != sorted(queue_intent_id(i.intent_id) for i in intents)
        or any((i["project"], i["episode"]) != (job.storytime_project, job.episode) for i in items),
        "plan_mismatch",
    )


def _tool_log(call: StructuredCall, results: set[str]) -> tuple[list[dict], str]:
    """The call's complete message span: contiguous, every tool use answered, only inert tools."""
    if call.first_sequence is None or call.last_sequence is None:
        _refuse_if(call.turns_used or call.status == "completed", "call_log_incomplete", str(call.pk))
        return [], _sha256([])
    messages = list(
        SessionMessage.objects.filter(
            session_id=call.session_id, sequence__gte=call.first_sequence, sequence__lte=call.last_sequence
        )
        .order_by("sequence")
        .prefetch_related("content_blocks")
    )
    _refuse_if(
        [m.sequence for m in messages] != list(range(call.first_sequence, call.last_sequence + 1)),
        "call_log_incomplete",
        str(call.pk),
    )
    used, record = [], []
    for message in messages:
        for block in message.content_blocks.all():
            record.append(
                [
                    message.sequence,
                    block.sequence,
                    block.block_type,
                    block.text,
                    block.tool_use_id,
                    block.tool_name,
                    block.tool_input,
                    block.tool_result_for,
                    block.tool_result_content,
                    block.is_error,
                ]
            )
            if block.block_type == "tool_use":
                _refuse_if(block.tool_name not in INERT_TOOLS, "work_tool_called", str(block.tool_name))
                _refuse_if(block.tool_use_id not in results, "tool_unfinished", str(block.tool_name))
                used.append({"id": block.tool_use_id, "name": block.tool_name})
    return used, _sha256(record)


def _call_evidence(row, calls) -> list[dict[str, Any]]:
    _refuse_if(row.status == "completed" and not calls, "call_log_incomplete", "no call for a completed request")
    results = set(
        MessageBlock.objects.filter(message__session_id=row.session_id, block_type="tool_result").values_list(
            "tool_result_for", flat=True
        )
    )
    out = []
    for call, sealed in calls:
        _refuse_if(not sealed, "call_integrity", f"call {call.pk} does not carry this request's seal")
        _refuse_if(call.status not in TERMINAL_CALL, "work_in_flight", f"call {call.pk} is {call.status!r}")
        _refuse_if((call.metadata or {}).get("pending_approvals"), "approval_pending", str(call.pk))
        tools, digest = _tool_log(call, results)
        out.append(
            {
                "id": str(call.pk),
                "status": call.status,
                "turns_used": call.turns_used,
                "first_sequence": call.first_sequence,
                "last_sequence": call.last_sequence,
                "tool_calls": tools,
                "log_sha256": digest,
            }
        )
    return out


def _delegation_check(row, intents) -> None:
    """Nothing open on the dedicated session, and nothing spawned from it since the request arrived."""
    session_id, since = row.session_id, row.received_at
    _refuse_if(
        ExternalServiceRequest.objects.filter(session_id=session_id).exclude(status__in=TERMINAL_REQUEST).exists(),
        "work_in_flight",
        "the service session has an unsettled request",
    )
    _refuse_if(
        StructuredCall.objects.filter(session_id=session_id).exclude(status__in=TERMINAL_CALL).exists(),
        "work_in_flight",
        "the service session has a call without a terminal status",
    )
    spawned = {
        "thread_message": ThreadMessage.objects.filter(
            Q(sender_session_id=session_id, created_at__gte=since)
            | Q(metadata__service_actor__handoff__service_request=str(row.pk))
        ),
        "worker": Worker.objects.filter(session_id=session_id, created_at__gte=since),
        "agent": AgentLaunch.objects.filter(session_id=session_id, created_at__gte=since),
        "wake": Wake.objects.filter(session_id=session_id, status="pending"),
        "child_thread": ConversationSession.objects.filter(parent_id=session_id, created_at__gte=since),
    }
    for name, query in spawned.items():
        _refuse_if(query.exists(), "delegated_work", name)
    # A queue tool naming these ids in any chat, by any bot.
    names = Q()
    for intent in intents:
        names |= Q(input_text__contains=intent.intent_id) | Q(input_text__contains=queue_intent_id(intent.intent_id))
    _refuse_if(
        MessageBlock.objects.filter(block_type="tool_use", tool_name__contains="queue")
        .annotate(input_text=Cast("tool_input", TextField()))
        .filter(names)
        .exists(),
        "work_tool_called",
        "a queue tool call names one of the intent ids",
    )


def _queue_evidence(tables, job, row, intents) -> dict[str, Any]:
    """Zero queue work in every scope: rows, events, approvals, drains and artifacts."""
    qids = [queue_intent_id(i.intent_id) for i in intents]
    request_ref, label = str(row.pk), job.source_job_label
    same_shot = Q()
    for intent in intents:
        same_shot |= Q(shot=intent.shot, revision=intent.revision)
    found = {
        "image_jobs": tables["ImageJob"].objects.filter(
            Q(intent_id__in=qids) | (Q(project=job.storytime_project, episode=job.episode) & same_shot)
        ),
        "image_events": tables["ImageJobEvent"].objects.filter(
            Q(evidence__job=label) | Q(evidence__evidence__service_request_id=request_ref)
        ),
        "video_jobs": tables["VideoJob"].objects.filter(intent_id__in=qids),
        "speech_jobs": tables["SpeechJob"].objects.filter(
            Q(intent_id__in=qids) | Q(origin__job=label) | Q(origin__evidence__service_request_id=request_ref)
        ),
        "image_approvals": tables["RyanImageApproval"].objects.filter(
            Q(members__has_any_keys=qids)
            | Q(job=label)
            | Q(approval_decision__actor_evidence__service_request_id=request_ref)
        ),
        "enabled_drains": tables["RyanImageDrain"].objects.filter(session_id=str(row.session_id), enabled=True),
        "tombstones": tables["ClosedQueueIntent"].objects.filter(intent_id__in=qids),
        "artifacts": StudioBridgeArtifact.objects.filter(job=job),
    }
    counts = {name: query.count() for name, query in found.items()}
    for name, count in counts.items():
        _refuse_if(count, "work_recorded", f"{count} {name}")
    return counts


def _gather(job: StudioBridgeJob, bot: Any, tables: dict[str, Any]):
    """Take every lock in order and read the evidence under them."""
    from ergonaut.studio_bridge.service import _intake_row, _verify_intake_row_matches_job

    intents = list(StudioBridgeIntent.objects.select_for_update(nowait=True).filter(job=job).order_by("position"))
    qids = [queue_intent_id(i.intent_id) for i in intents]
    bindings = list(
        StudioBridgeQueueBinding.objects.select_for_update(nowait=True)
        .filter(Q(queue_intent_id__in=qids) | Q(original_intent_id__in=[i.intent_id for i in intents]))
        .order_by("queue_intent_id")
    )
    _lock_queue_ids(qids)
    unlocked = _intake_row(job)
    _refuse_if(unlocked is None, "intake_missing")
    ConversationSession.objects.select_for_update(nowait=True).get(pk=unlocked.session_id)
    row = ExternalServiceRequest.objects.select_for_update(nowait=True).get(pk=unlocked.pk)
    _refuse_if(row.session_id != unlocked.session_id, "closure_busy")
    _verify_intake_row_matches_job(row, job, bot=bot)  # HMAC seal, body hash and every binding
    _refuse_if(row.status not in TERMINAL_REQUEST, "work_in_flight", f"the request is {row.status}")
    _refuse_if(row.status != job.intake_status, "intake_status_mismatch")
    calls = service_intake.request_calls(row)
    list(StructuredCall.objects.select_for_update(nowait=True).filter(pk__in=[c.pk for c, _ in calls]))
    calls = service_intake.request_calls(row)
    list(
        tables["ImageQueueControl"]
        .objects.select_for_update(nowait=True)
        .filter(project=job.storytime_project, episode=job.episode)
    )

    job_part = _job_evidence(job, bot)
    intent_part = _intent_evidence(job, intents)
    binding_part = _binding_evidence(job, intents, bindings)
    _plan_check(job, row, intents)
    _delegation_check(row, intents)
    call_part = _call_evidence(row, calls)
    evidence = {
        "label": LABEL,
        "criterion_version": CRITERION_VERSION,
        "limits": "Receiver records only: historical provider and out-of-band absence is not asserted.",
        "job": job_part,
        "intents": intent_part,
        "bindings": binding_part,
        "request": {
            "id": str(row.pk),
            "request_id": row.request_id,
            "status": row.status,
            "body_sha256": row.body_sha256,
            "session_id": str(row.session_id),
            "seal": "verified",
        },
        "calls": call_part,
        "queue": _queue_evidence(tables, job, row, intents),
    }
    return intents, evidence


def _closed_result(closure: StudioBridgeClosure, status: str) -> dict[str, Any]:
    return {
        "status": status,
        "job_id": str(closure.job_id),
        "closure_id": str(closure.pk),
        "label": closure.criterion,
        "evidence_sha256": closure.evidence_sha256,
        "authorization_ref": closure.authorization_ref,
        "operator": closure.operator,
        "evidence": closure.evidence,
    }


def _write(job, intents, tables, evidence, digest, *, operator: str, authorization_ref: str) -> StudioBridgeClosure:
    from ergonaut.studio_bridge.service import record_audit

    closure_id = uuid.uuid4()
    # Tombstones first: their trigger re-checks every queue under the exclusive id lock.
    for intent in intents:
        tables["ClosedQueueIntent"].objects.create(intent_id=queue_intent_id(intent.intent_id), closure_id=closure_id)
    for intent in intents:
        intent.state = "closed_no_work"
        intent.closed_out = True
        intent.reconciliation_required = False
        intent.save(update_fields=["state", "closed_out", "reconciliation_required", "updated_at"])
    job.status = StudioBridgeJob.Status.CLOSED_NO_WORK
    job.last_error_code = ""
    job.last_error_message = ""
    job.save(update_fields=["status", "last_error_code", "last_error_message", "updated_at"])
    closure = StudioBridgeClosure.objects.create(
        id=closure_id,
        job=job,
        criterion=LABEL,
        evidence=evidence,
        evidence_sha256=digest,
        authorization_ref=authorization_ref,
        operator=operator,
    )
    record_audit(
        operation="close_no_work",
        outcome="allowed",
        reason_code=LABEL,
        detail=f"closure {closure_id} evidence {digest} authorization {authorization_ref} operator {operator}",
        studio_project_id=job.studio_project_id,
        job=job,
    )
    return closure


def close_no_work(
    *,
    job_id: str,
    bot: Any,
    apply: bool = False,
    operator: str = "",
    authorization_ref: str = "",
    expect_digest: str = "",
) -> dict[str, Any]:
    """Dry-run (default) or apply the closure of one job. Raises ``ClosureRefused``.

    Repeating an applied closure with the same digest and authorization returns the stored record
    (``already_closed``), so a lost response is safe to retry.
    """
    operator, authorization_ref = operator.strip(), authorization_ref.strip()
    if apply:
        _refuse_if(not authorization_ref or len(authorization_ref) > 255, "authorization_required")
        _refuse_if(not operator or len(operator) > 255, "operator_required")
        _refuse_if(not is_valid_sha256(expect_digest), "digest_required", "run a dry run first")
    try:
        job_pk = uuid.UUID(str(job_id))
    except ValueError:
        raise ClosureRefused("unknown_job") from None
    try:
        with transaction.atomic(durable=True):
            job = StudioBridgeJob.objects.select_for_update(nowait=True).filter(pk=job_pk).first()
            _refuse_if(job is None, "unknown_job")
            existing = StudioBridgeClosure.objects.filter(job=job).first()
            if existing is not None:
                if apply:
                    _refuse_if(
                        (existing.evidence_sha256, existing.authorization_ref) != (expect_digest, authorization_ref),
                        "already_closed",
                        "closed under another digest or authorization",
                    )
                return _closed_result(existing, "already_closed")
            _refuse_if(bot is None or getattr(bot, "name", None) != job.bot_name, "bot_unavailable")
            tables = _tables(bot)
            _require_guards(tables)
            intents, evidence = _gather(job, bot, tables)
            digest = _sha256(evidence)
            if not apply:
                transaction.set_rollback(True)
                return {
                    "status": "dry_run",
                    "job_id": str(job.pk),
                    "label": LABEL,
                    "evidence_sha256": digest,
                    "evidence": evidence,
                }
            _refuse_if(digest != expect_digest, "stale_digest", "the evidence changed since the dry run")
            closure = _write(
                job, intents, tables, evidence, digest, operator=operator, authorization_ref=authorization_ref
            )
            return _closed_result(closure, "closed")
    except ClosureRefused:
        raise
    except intake.SealedPlanError as exc:
        raise ClosureRefused("plan_rejected", exc.reason) from exc
    except BridgeError as exc:
        raise ClosureRefused(exc.code) from exc
    except OperationalError as exc:
        if getattr(exc.__cause__, "sqlstate", "") == "55P03":
            raise ClosureRefused("closure_busy", "another writer holds a row this closure needs") from exc
        raise ClosureRefused("evidence_unreadable", type(exc).__name__) from exc
    except Exception as exc:
        log.exception("Studio bridge closure of %s failed", job_pk)
        raise ClosureRefused("evidence_unreadable", type(exc).__name__) from exc
