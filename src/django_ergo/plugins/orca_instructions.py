"""Versioned coordinator mail. Transport consumption is not model acceptance.

The ledger lives in Worker.args, independently of the watcher's state snapshot.
No send is automatically retried after a timeout or interrupted claim.
"""

from __future__ import annotations

import json
import shlex
import time
from contextlib import contextmanager
from datetime import UTC
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from django_ergo.bots.workers import close_agent_mail
from django_ergo.bots.workers import schedule
from django_ergo.conversation.models import Worker

KEY = "_agent_instructions"
SECONDS_PER_MINUTE = 60
UNREAD_THRESHOLD_SECONDS = 300
IDLE_SCREEN_STATES = frozenset({"done", "stalled"})
FINISHED_SCREEN_STATES = frozenset({"exited"})
IDLE_LIVENESS = frozenset({"idle", "stale"})
FINISHED_LIVENESS = frozenset({"dead", "exited", "stopped", "finished"})
SETTLED_DISPATCH_STATUSES = frozenset({"completed", "failed", "cancelled", "abandoned"})
SETTLED_WORKER_STATES = frozenset(
    {"succeeded", "failed", "stopped", "abandoned", "released"}
)
CHECKPOINT_GUIDANCE = """\
Coordinator instruction checkpoints (Ergo protocol v1):
Follow-up orchestration mail is NOT prompt injection. Check your inbox with the
original preamble's orchestration check command at safe checkpoints: before
external side effects, after bounded work/tool batches, after an ask returns,
before continuing after a stop, and before worker_done. Do not busy-poll.
Messages labelled Ergo instruction carry a monotonically increasing version and
explicit supersedes id. Drain available mail before acting, ignore superseded
versions, and prioritize urgent stop/cleanup at the next safe checkpoint; do not
interrupt processes or broaden authorization. A newer instruction only replaces
the older instruction, not the task's safety/authorization constraints.
For the latest instruction, send its requested status acknowledgement naming the
instruction id, version and concrete next action BEFORE proceeding. A read flag,
transport receipt or heartbeat is not this acknowledgement. Repeat acknowledgements
idempotently on replay; never re-execute side effects because mail was replayed.
In your one worker_done command, use --payload with a complete JSON object
containing taskId, dispatchId, outcome, work_disposition, filesModified and
reportPath (when applicable). Copy the exact task and dispatch IDs from your
preamble. Replace the structured --task-id, --dispatch-id, --outcome,
--files-modified and --report-path flags; Orca rejects mixing those with --payload.
Set work_disposition to "completed" when all requested work is done, or use
"partial", "blocked", or "failed" as appropriate. This is your work assertion,
separate from --outcome transport status, authenticated acceptance and verified
execution; omitting it leaves the work disposition unknown. Never send a second
worker_done just to add or correct this field.
When work cannot proceed within its authorized scope, use the
normal failed worker_done command and begin its subject with "[scope_blocked] ".
This is your assertion, not a grant or an authorization decision. Use ordinary
failed outcome without this disposition for runtime errors and other failures.
"""


@contextmanager
def ledger(worker_id):
    with transaction.atomic():
        worker = Worker.objects.select_for_update().get(pk=worker_id)
        worker.args = dict(worker.args or {})
        rows = worker.args.setdefault(KEY, [])
        normalize_claims(rows)
        yield worker, rows
        worker.save(update_fields=["args", "updated_at"])


def _has_valid_supersedes_link(older, newer):
    """True only when the newer row explicitly chains directly to older."""
    return (
        isinstance(older.get("id"), str)
        and bool(older["id"])
        and newer.get("supersedes") == older["id"]
        and older.get("superseded_by") == newer["id"]
    )


def _mark_superseded_unread(rows):
    """Mark older unread rows superseded only along an explicit supersedes chain."""
    for idx in range(len(rows) - 1):
        older, newer = rows[idx], rows[idx + 1]
        if not _has_valid_supersedes_link(older, newer):
            continue
        if older.get("status") == "queued":
            older.update(status="unsent", error="Superseded before send")
        elif older.get("status") in (
            "transport_queued",
            "delivered",
        ) and not older.get("acknowledgement_claim"):
            older["status"] = "superseded"
            older["superseded"] = True


def _is_duplicate(rows, text, priority, authority):
    """True when the latest instruction is this same one and still unacknowledged.

    After an ``unknown`` send (timed out or interrupted: it may be in the inbox)
    that holds at any priority; while pending or delivered, only for urgent.
    """
    if not rows:
        return False
    latest = rows[-1]
    blocking = ("unknown",)
    if priority == "urgent":
        blocking += ("queued", "processing", "transport_queued", "delivered")
    return (
        latest.get("priority") == priority
        and (latest.get("text") or "").strip() == text.strip()
        and latest.get("authority") == authority
        and latest.get("status") in blocking
        and not latest.get("acknowledgement_claim")
    )


def enqueue(  # noqa: PLR0913
    worker_id, instruction_id, text, supersedes="", priority="normal", authority=None
):
    """Compare-and-append; the caller's stable id makes retries idempotent."""
    if not instruction_id.strip() or not text.strip():
        msg = "instruction_id and text must not be empty"
        raise ValueError(msg)
    if priority not in ("normal", "urgent"):
        msg = "priority must be normal or urgent"
        raise ValueError(msg)
    with ledger(worker_id) as (worker, rows):
        if not worker.active or worker.args.get("_agent_mail_closed"):
            msg = "The agent worker is no longer running"
            raise ValueError(msg)
        for row in rows:
            if row["id"] == instruction_id:
                if (
                    row["text"],
                    row["supersedes"],
                    row["priority"],
                    row.get("authority"),
                ) != (
                    text,
                    supersedes,
                    priority,
                    authority,
                ):
                    msg = "instruction_id already names different content"
                    raise ValueError(msg)
                return dict(row)
        latest = rows[-1]["id"] if rows else ""
        if supersedes != latest:
            msg = f"supersedes must name the latest instruction: {latest!r}"
            raise ValueError(msg)
        if _is_duplicate(rows, text, priority, authority):
            prior = rows[-1]
            msg = (
                f"Duplicate {priority} instruction: {prior['id']} v{prior['version']} "
                "with identical text is unacknowledged and pending or possibly sent; "
                "inspect ergo_orca_instruction_status instead of sending another copy."
            )
            raise ValueError(msg)
        row = {
            "schema_version": 1,
            "id": instruction_id,
            "version": len(rows) + 1,
            "supersedes": supersedes,
            "priority": priority,
            "authority": authority,
            "text": text,
            "status": "queued",
            "created_at": timezone.now().isoformat(),
            "acknowledgement": None,
            "acknowledgement_claim": None,
            "acceptance": "unknown",
        }
        if rows:
            rows[-1]["superseded_by"] = instruction_id
        rows.append(row)
        _mark_superseded_unread(rows)
        transaction.on_commit(lambda: schedule(worker, 0))
        return dict(row)


def _iso_epoch(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def transport_observation_of(row):
    """Best-known transport observation without network calls."""
    if row.get("delivered_at"):
        return "delivered_at"
    if row.get("transport_read"):
        return "read"
    sent_prior = bool(
        row.get("message_id") or (row.get("receipt") or {}).get("message")
    )
    if row.get("status") in ("transport_queued", "delivered") or (
        row.get("status") == "superseded" and sent_prior
    ):
        return "queued"
    return "not_observed"


def _is_unread(row):
    return (
        row.get("status") not in ("unsent", "superseded")
        and not row.get("superseded_by")
        and not row.get("acknowledgement_claim")
        and transport_observation_of(row) in ("queued", "not_observed")
    )


def _classify_liveness(value, idle_reasons, finished_reasons, prefix):
    lowered = str(value or "").lower()
    if lowered in IDLE_LIVENESS:
        idle_reasons.append(f"{prefix}:{lowered}")
    elif lowered in FINISHED_LIVENESS:
        finished_reasons.append(f"{prefix}:{lowered}")


def _collect_state_reasons(state, idle_reasons, finished_reasons):
    screen_state = str(((state.get("screen") or {}).get("state")) or "")
    if screen_state in IDLE_SCREEN_STATES:
        idle_reasons.append(f"screen:{screen_state}")
    elif screen_state in FINISHED_SCREEN_STATES:
        finished_reasons.append(f"screen:{screen_state}")
    terminal = str(state.get("terminal") or "")
    if terminal in ("exited", "gone"):
        finished_reasons.append(f"terminal:{terminal}")
    _classify_liveness(
        (state.get("activity") or {}).get("liveness"),
        idle_reasons,
        finished_reasons,
        "liveness",
    )
    obs = state.get("worker_observation") or {}
    _classify_liveness(
        obs.get("observation"), idle_reasons, finished_reasons, "observation"
    )
    worker_state = str(obs.get("worker_state") or "").lower()
    if worker_state == "idle":
        idle_reasons.append("orca_worker:idle")
    elif worker_state in SETTLED_WORKER_STATES:
        finished_reasons.append(f"orca_worker:{worker_state}")


def _collect_shown_reasons(shown, idle_reasons, finished_reasons):
    dispatch_status = str((shown.get("dispatch") or {}).get("status") or "").lower()
    if dispatch_status in SETTLED_DISPATCH_STATUSES:
        finished_reasons.append(f"dispatch:{dispatch_status}")
    worker_state = str((shown.get("worker") or {}).get("state") or "").lower()
    if worker_state == "idle":
        idle_reasons.append("orca_worker:idle")
    elif worker_state in SETTLED_WORKER_STATES:
        finished_reasons.append(f"orca_worker:{worker_state}")
    _classify_liveness(
        (shown.get("observation") or {}).get("status"),
        idle_reasons,
        finished_reasons,
        "observation",
    )
    _classify_liveness(
        ((shown.get("projection") or {}).get("liveness") or {}).get("verdict"),
        idle_reasons,
        finished_reasons,
        "liveness",
    )
    release_state = str(
        (shown.get("terminalResource") or {}).get("releaseState") or ""
    ).lower()
    if release_state in ("requested", "releasing", "released"):
        finished_reasons.append(f"terminal_release:{release_state}")


def _worker_idle_or_finished(worker, *, state=None, shown=None, finished=False):
    idle_reasons: list[str] = []
    finished_reasons: list[str] = []
    if worker is not None and not worker.active:
        finished_reasons.append(f"worker:{worker.status}")
    if finished:
        finished_reasons.append("worker:settled")
    effective_state = (
        state
        if state is not None
        else ((worker.state or {}) if worker is not None else {})
    )
    if isinstance(effective_state, dict):
        _collect_state_reasons(effective_state, idle_reasons, finished_reasons)
    if isinstance(shown, dict):
        _collect_shown_reasons(shown, idle_reasons, finished_reasons)
    seen: list[str] = []
    for item in (*finished_reasons, *idle_reasons):
        if item not in seen:
            seen.append(item)
    return bool(finished_reasons), bool(idle_reasons), seen


def annotate_rows(  # noqa: PLR0913
    worker,
    rows,
    *,
    state=None,
    shown=None,
    finished=False,
    now=None,
    unread_after=UNREAD_THRESHOLD_SECONDS,
):
    """Populate transport_observation, unread, age_seconds, and unread_alert."""
    now_ts = time.time() if now is None else float(now)
    is_finished, is_idle, worker_states = _worker_idle_or_finished(
        worker, state=state, shown=shown, finished=finished
    )
    alerts = []
    for row in rows:
        obs = transport_observation_of(row)
        row["transport_observation"] = obs
        created_epoch = _iso_epoch(row.get("created_at"))
        age_seconds = (
            max(0, int(now_ts - created_epoch)) if created_epoch is not None else None
        )
        unread = _is_unread(row)
        row["unread"] = unread
        row["age_seconds"] = age_seconds
        reasons = []
        if unread:
            if age_seconds is not None and age_seconds >= unread_after:
                reasons.append("past_threshold")
            if is_finished:
                reasons.append("worker_finished")
            if is_idle:
                reasons.append("worker_idle")
        if reasons:
            alert = {
                "instruction_id": row["id"],
                "version": row["version"],
                "status": row["status"],
                "transport_observation": obs,
                "age_seconds": age_seconds,
                "reasons": reasons,
                "worker_states": worker_states,
            }
            row["unread_alert"] = alert
            alerts.append(alert)
        else:
            row["unread_alert"] = None
    return alerts


def unread_alerts(  # noqa: PLR0913
    worker_or_id,
    *,
    state=None,
    shown=None,
    finished=False,
    now=None,
    unread_after=UNREAD_THRESHOLD_SECONDS,
):
    """Return unread-instruction alerts from existing worker/Orca state only."""
    worker = (
        worker_or_id
        if isinstance(worker_or_id, Worker)
        else Worker.objects.filter(pk=worker_or_id).first()
    )
    if worker is None:
        return []
    rows = [dict(row) for row in ((worker.args or {}).get(KEY) or [])]
    if not rows:
        return []
    normalize_claims(rows)
    return annotate_rows(
        worker,
        rows,
        state=state,
        shown=shown,
        finished=finished,
        now=now,
        unread_after=unread_after,
    )


def _format_age(age_seconds):
    if age_seconds is None:
        return ""
    if age_seconds >= SECONDS_PER_MINUTE:
        return f" {age_seconds // SECONDS_PER_MINUTE}m"
    return f" {age_seconds}s"


def progress_note(alerts, *, prefix=" · "):
    """Concise progress/liveness suffix for unread-instruction alerts."""
    if not alerts:
        return ""
    latest = alerts[-1]
    details = [f"{latest['transport_observation']}{_format_age(latest['age_seconds'])}"]
    details.extend(latest["worker_states"][:2])
    detail_text = ", ".join(d for d in details if d)
    if len(alerts) == 1:
        return f"{prefix}unread instruction v{latest['version']} ({detail_text})"
    return (
        f"{prefix}{len(alerts)} unread instructions "
        f"(latest v{latest['version']}: {detail_text})"
    )


def snapshot(worker_id, *, now=None, unread_after=UNREAD_THRESHOLD_SECONDS):
    worker = Worker.objects.get(pk=worker_id)
    rows = [dict(row) for row in ((worker.args or {}).get(KEY) or [])]
    normalize_claims(rows)
    alerts = annotate_rows(worker, rows, now=now, unread_after=unread_after)
    claims = [
        {
            "instruction_id": row["id"],
            "version": row["version"],
            "verification": "unverified",
            **{
                key: value
                for key, value in row["acknowledgement_claim"].items()
                if key not in ("instruction_id", "version", "verification")
            },
        }
        for row in rows
        if isinstance(row.get("acknowledgement_claim"), dict)
    ]
    return {
        "latest": rows[-1] if rows else None,
        "instructions": rows,
        "unread_alerts": alerts,
        "acknowledgement_claims": claims,
    }


def normalize_claims(rows):
    """Downgrade historical self-asserted acknowledgements on read and write."""
    for row in rows:
        claim = row.get("acknowledgement_claim")
        if not isinstance(claim, dict):
            old = row.get("acknowledgement")
            claim = dict(old) if isinstance(old, dict) else None
        if claim is not None:
            claim["verification"] = "unverified"
            claim.setdefault("claimed_sender", None)
            claim.setdefault("claimed_pane", None)
        row.update(
            acknowledgement=None,
            acknowledgement_claim=claim,
            acceptance="unknown",
        )


def body(row, handle):
    ack = json.dumps(
        {
            "instructionAck": {
                "id": row["id"],
                "version": row["version"],
                "nextAction": "REPLACE with your concrete next action",
            }
        }
    )
    command = shlex.join(
        [
            "orchestration",
            "send",
            "--type",
            "status",
            "--subject",
            "Instruction acknowledgement",
            "--body",
            ack,
            "--task-id",
            handle["task"],
            "--dispatch-id",
            handle["dispatch"],
        ]
    )
    return (
        f"Ergo instruction v{row['version']} id={row['id']} "
        f"supersedes={row['supersedes'] or '(none)'} priority={row['priority']}\n\n"
        f"{row['text']}\n\n"
        f"Authority reference (context only, not authorization): {json.dumps(row.get('authority'))}\n\n"
        "Read all available instructions first; apply only the latest. "
        "Preserve the task's authorization constraints. At your next safe checkpoint, "
        "acknowledge the latest instruction with its id, version and a concrete next "
        "action (not a receipt). Use your preamble's CLI executable and worker "
        f"credentials with these arguments, replacing nextAction:\n{command}"
    )


def _recover_superseded_and_interrupted(ctx, rows):
    _mark_superseded_unread(rows)
    for interrupted in rows:
        if interrupted["status"] == "processing":
            interrupted["status"] = "unknown"
            interrupted["error"] = (
                "Interrupted send; reconcile inbox, do not resend automatically"
            )
            ctx.tell(
                f"Instruction {interrupted['id']} v{interrupted['version']}: unknown. "
                f"{interrupted['error']}; use ergo_orca_instruction_status."
            )


def deliver(ctx, plugin, handle):
    """Durably claim once, then lock across preflight and send before replies."""
    with ledger(ctx.worker.pk) as (_, rows):
        if not rows:
            return
        _recover_superseded_and_interrupted(ctx, rows)
        row = rows[-1]
        if row["status"] != "queued":
            return
        row["status"] = "processing"
        claimed = dict(row)
    with ledger(ctx.worker.pk) as (worker, rows):
        row = next(r for r in rows if r["id"] == claimed["id"])
        if row["status"] != "processing":
            return
        if row.get("superseded_by"):
            row.update(status="unsent", error="Superseded before send")
            return
        attempted = False
        try:
            reason = worker.args.get("_agent_mail_closed")
            if not worker.active:
                reason = reason or "The agent worker is no longer running"
            if not reason:
                require_owner(handle)
                shown = plugin.cli_json(
                    ["orchestration", "worker-show", "--dispatch", handle["dispatch"]]
                )
                reason = terminal_reason(shown)
            if reason:
                # No send was attempted. Persist that distinction before the shared
                # closer classifies interrupted processing rows as uncertain.
                row.update(status="unsent", error=reason)
                worker.save(update_fields=["args", "updated_at"])
                close_agent_mail(worker.pk, reason)
                worker.refresh_from_db(fields=["args"])
                ctx.tell(
                    f"Instruction {claimed['id']} v{claimed['version']}: unsent. "
                    f"{reason}; use ergo_orca_instruction_status."
                )
                return
            attempted = True
            receipt = plugin.cli_json(
                [
                    "orchestration",
                    "send",
                    "--to",
                    f"dispatch:{handle['dispatch']}",
                    "--run",
                    handle["run"],
                    "--from",
                    handle["mailbox"],
                    "--type",
                    "status",
                    "--subject",
                    f"Ergo instruction v{claimed['version']}",
                    "--body",
                    body(claimed, handle),
                    "--priority",
                    claimed["priority"],
                    "--payload",
                    json.dumps(
                        {
                            "taskId": handle["task"],
                            "dispatchId": handle["dispatch"],
                            "ergoInstruction": claimed,
                        }
                    ),
                ]
            )
            row.update(status="transport_queued", receipt=receipt, error="")
            return
        except Exception as exc:  # noqa: BLE001 — never replay an uncertain send
            row.update(
                status="unknown" if attempted else "unsent",
                error=f"{type(exc).__name__}: {exc}",
            )
        result, error = row["status"], row.get("error", "")
    ctx.tell(
        f"Instruction {claimed['id']} v{claimed['version']}: {result}. "
        f"{error}; use ergo_orca_instruction_status."
    )


def terminal_reason(shown):
    # Dispatch states mirror OrcaPlugin.SETTLED without importing the plugin
    # (which imports this protocol). Worker states use Orca's worker ledger.
    dispatch = str((shown.get("dispatch") or {}).get("status") or "")
    state = str((shown.get("worker") or {}).get("state") or "")
    resource = shown.get("terminalResource") or {}
    if dispatch in ("completed", "failed", "cancelled", "abandoned"):
        return f"Orca dispatch is settled: {dispatch}"
    if state in ("succeeded", "failed", "stopped", "abandoned", "released"):
        return f"Orca worker is no longer running: {state}"
    if resource.get("releaseState") in ("requested", "releasing", "released"):
        return f"Orca worker terminal release: {resource['releaseState']}"
    if not dispatch or not state:
        msg = (
            "Worker preflight lacks dispatch status or worker state; no send attempted"
        )
        raise ValueError(msg)
    return ""


def require_owner(handle):
    if not all(handle.get(k) for k in ("run", "mailbox", "task", "dispatch")):
        msg = "Missing dispatch-owned mailbox/run/task; reconcile ownership"
        raise ValueError(msg)


def object_value(value):
    try:
        value = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def record_transport(rows, message, payload, handle):
    outgoing = object_value(payload.get("ergoInstruction"))
    row = rows.get(outgoing.get("id")) if isinstance(outgoing.get("id"), str) else None
    if (
        not row
        or outgoing.get("version") != row["version"]
        or message.get("from_handle") != handle.get("mailbox")
    ):
        return
    status = row.get("status")
    if status not in ("unsent", "superseded"):
        status = "delivered" if message.get("delivered_at") else "transport_queued"
    row.update(
        message_id=message.get("id"),
        status=status,
        transport_read=message.get("read"),
        delivered_at=message.get("delivered_at"),
    )


def record_ack(rows, message, shown):
    if message.get("type") != "status":
        return
    ack = object_value(object_value(message.get("body")).get("instructionAck"))
    row = rows.get(ack.get("id")) if isinstance(ack.get("id"), str) else None
    action = ack.get("nextAction")
    version = ack.get("version")
    if (
        not row
        or isinstance(version, bool)
        or version != row["version"]
        or not isinstance(action, str)
        or not action.strip()
        or action.startswith("REPLACE")
        or row.get("acknowledgement_claim")
    ):
        return
    dispatch = shown.get("dispatch") or {}
    sender = dispatch.get("assignee_handle")
    pane = dispatch.get("assignee_pane_key")
    # Orca status sends do not attest the caller: --from is caller-controlled,
    # and sender_pane_key can be looked up from that claimed handle. Matching
    # metadata is useful context, never authentication or model acceptance.
    row["acknowledgement"] = None
    row["acceptance"] = "unknown"
    row["acknowledgement_claim"] = {
        "verification": "unverified",
        "message_id": message["id"],
        "instruction_id": row["id"],
        "version": row["version"],
        "next_action": action,
        "claimed_sender": message.get("from_handle"),
        "claimed_pane": message.get("sender_pane_key"),
        "sender_matches_assignee": bool(
            sender and message.get("from_handle") == sender
        ),
        "pane_matches_assignee": bool(pane and message.get("sender_pane_key") == pane),
        "at": message.get("created_at"),
    }


def reconcile(ctx, handle, shown, messages):
    """Non-consuming, bounded observation; status messages are unverified claims."""
    with ledger(ctx.worker.pk) as (_, rows):
        if not rows:
            return
        by_id = {row["id"]: row for row in rows}
        for message in messages:
            payload = object_value(message.get("payload"))
            if (
                message.get("run_id"),
                payload.get("dispatchId"),
                payload.get("taskId"),
            ) != (handle["run"], handle["dispatch"], handle.get("task")):
                continue
            record_transport(by_id, message, payload, handle)
            record_ack(by_id, message, shown)
        _mark_superseded_unread(rows)


def tools(plugin):
    from django_ergo.bots.agents import worker_of
    from django_ergo.bots.plain_text import check_spacing
    from django_ergo.bots.tools import bot_tool

    def find(ctx, worker_id):
        worker = Worker.objects.filter(
            pk=worker_id, session=ctx.session, bot_name=ctx.bot.name
        ).first()
        found = worker_of(ctx.bot, worker) if worker else None
        if not found or found[0] is not plugin.manager:
            msg = "No Orca agent worker owned by this chat and environment"
            raise ValueError(msg)
        require_owner(found[1])
        return worker

    @bot_tool(
        name="ergo_orca_instruct",
        takes_context=True,
        description=(
            "Queue durable versioned coordinator instructions for this chat's Orca "
            "worker. Reuse instruction_id only for identical retries; supersedes must "
            "name the latest id (empty for first). Urgent stop/cleanup is cooperative "
            "at safe checkpoints, NOT a process interrupt or expanded authorization. "
            "Receipts and unverified acknowledgement claims are NOT model acceptance."
        ),
        parameters={
            "worker_id": {"type": "string"},
            "instruction_id": {
                "type": "string",
                "description": "Stable unique retry id",
            },
            "text": {"type": "string"},
            "supersedes": {
                "type": "string",
                "description": "Latest instruction id, or empty",
            },
            "priority": {"type": "string", "enum": ["normal", "urgent"]},
            "authority_message_id": {
                "type": "string",
                "description": "Optional authenticated user message in this chat; context only",
            },
        },
        required=["worker_id", "instruction_id", "text", "supersedes"],
        requires_approval=plugin.approve_changes,
    )
    def instruct(  # noqa: PLR0913
        ctx,
        worker_id,
        instruction_id,
        text,
        supersedes,
        priority="normal",
        authority_message_id="",
    ):
        worker = find(ctx, worker_id)
        check_spacing(text, "text")
        from django_ergo.bots.agents import authority_reference

        authority = authority_reference(ctx, authority_message_id)
        return enqueue(worker.pk, instruction_id, text, supersedes, priority, authority)

    @bot_tool(
        name="ergo_orca_instruction_status",
        takes_context=True,
        description=(
            "Read the durable instruction ledger, including transport_observation "
            "(queued, read, delivered_at, or not_observed), delivery timestamp, "
            "unread_alerts (past-threshold or worker idle/finished), and "
            "unverified acknowledgement claims mapped to instruction id and version. "
            "Sender/pane metadata is not authentication; model acceptance remains unknown. "
            "No active delivery or polling."
        ),
        parameters={"worker_id": {"type": "string"}},
        required=["worker_id"],
    )
    def status(ctx, worker_id):
        return snapshot(find(ctx, worker_id).pk)

    return [instruct.__bot_tool__, status.__bot_tool__]
