"""Everything that must refuse a closure, with zero closure writes; faults; guards against old writers."""

from __future__ import annotations

import importlib.util
import uuid

import pytest
from django.db import DatabaseError, connection, transaction
from django.utils import timezone
from django_ergo.bots import service_intake
from django_ergo.conversation.models import (
    ConversationSession,
    ExternalServiceRequest,
    MessageBlock,
    SessionMessage,
    StructuredCall,
    ThreadMessage,
    Wake,
    Worker,
)

from ergonaut.api.tests.studio_closure_support import (  # noqa: F401
    EPISODE,
    INTENT,
    PROJECT,
    fence_migrations,
    no_network,
    studio,
)
from ergonaut.apps.bots.models import (
    StudioBridgeArtifact,
    StudioBridgeClosure,
    StudioBridgeIntent,
    StudioBridgeJob,
    StudioBridgeQueueBinding,
)
from ergonaut.studio_bridge import closure as closure_module
from ergonaut.studio_bridge.closure import ClosureRefused, close_no_work
from ergonaut.studio_bridge.queue_ids import queue_intent_id

QID = queue_intent_id(INTENT)


def _row(job):
    return ExternalServiceRequest.objects.get(request_id=job.intake_request_id)


def _call(job):
    return StructuredCall.objects.get(session_id=_row(job).session_id)


def _blocks(job, kind):
    return MessageBlock.objects.filter(message__session_id=_row(job).session_id, block_type=kind)


def _image_row(studio, **fields):  # noqa: F811
    values = {"intent_id": QID, "project": "elsewhere", "episode": "x", "shot": "S9", "fingerprint": "f" * 64}
    return studio.table("ImageJob").objects.create(**{**values, **fields})


def _approval(studio, **fields):  # noqa: F811
    values = {
        "project": "elsewhere",
        "episode": "x",
        "owner_id": "o",
        "session_id": "s",
        "job": "other",
        "card": "c",
        "cap_nanos": 0,
        "prior_nanos": 0,
        "prior_evidence": "e",
        "bound_nanos": 0,
        "members": {QID: "f"},
        "approval_decision": {},
    }
    return studio.table("RyanImageApproval").objects.create(**{**values, **fields})


def _edit(queryset, **values):
    assert queryset.update(**values)


def _extra_call(job, **fields):
    call = StructuredCall.objects.filter(session_id=_row(job).session_id).order_by("created_at", "pk").first()
    call.pk = uuid.uuid4()
    call._state.adding = True
    for name, value in fields.items():
        setattr(call, name, value)
    call.save()
    return call


def _open_call_behind_five_newer(job, status):
    """The open call is the sixth newest, outside the five that ``_find_call`` reads.

    The request names no single call, so all six carry a valid seal and only the status is wrong.
    """
    _edit(ExternalServiceRequest.objects.filter(pk=_row(job).pk), call=None)
    for _ in range(5):
        _extra_call(job, status="completed")
    oldest = StructuredCall.objects.filter(session_id=_row(job).session_id).order_by("created_at", "pk").first()
    _edit(StructuredCall.objects.filter(pk=oldest.pk), status=status)


def _forge_seal(job):
    row = _row(job)
    envelope = {**row.envelope, "seal": "v1:" + "0" * 64}
    _edit(ExternalServiceRequest.objects.filter(pk=row.pk), envelope=envelope)


def _forge_call_seal(job):
    call = _call(job)
    metadata = call.metadata
    metadata["service_actor"] = {**metadata["service_actor"], "seal": "v1:" + "0" * 64}
    _edit(StructuredCall.objects.filter(pk=call.pk), metadata=metadata)


def _drop_a_message(job):
    call = _call(job)
    SessionMessage.objects.get(session_id=call.session_id, sequence=call.first_sequence + 1).delete()


CASES = {
    "request admitted": ("work_in_flight", lambda s, j: _edit(ExternalServiceRequest.objects, status="admitted")),
    "request running": ("work_in_flight", lambda s, j: _edit(ExternalServiceRequest.objects, status="running")),
    "request awaiting approval": (
        "work_in_flight",
        lambda s, j: _edit(ExternalServiceRequest.objects, status="awaiting_approval"),
    ),
    "call in progress": ("work_in_flight", lambda s, j: _edit(StructuredCall.objects, status="in_progress")),
    "call parked": ("work_in_flight", lambda s, j: _edit(StructuredCall.objects, status="awaiting_approval")),
    "call status unknown": ("work_in_flight", lambda s, j: _edit(StructuredCall.objects, status="superseded")),
    "call status blank": ("work_in_flight", lambda s, j: _edit(StructuredCall.objects, status="")),
    "sixth-oldest call open": ("work_in_flight", lambda s, j: _open_call_behind_five_newer(j, "in_progress")),
    "sixth-oldest call unknown": ("work_in_flight", lambda s, j: _open_call_behind_five_newer(j, "superseded")),
    "request seal forged": ("intake_request_integrity_error", lambda s, j: _forge_seal(j)),
    "call seal forged": ("call_integrity", lambda s, j: _forge_call_seal(j)),
    "second call without the seal": (
        "call_integrity",
        lambda s, j: _extra_call(
            j, metadata={"message_provenance": {"service_request": str(_row(j).pk)}}, status="completed"
        ),
    ),
    "log gap": ("call_log_incomplete", lambda s, j: _drop_a_message(j)),
    "tool without result": (
        "tool_unfinished",
        lambda s, j: _blocks(j, "tool_result").filter(tool_result_for__startswith="load_").delete(),
    ),
    "queue tool in the log": (
        "work_tool_called",
        lambda s, j: _edit(
            _blocks(j, "tool_use").filter(tool_name="ergo_skill_load"), tool_name="ryan_image_queue_enqueue"
        ),
    ),
    "shell tool in the log": (
        "work_tool_called",
        lambda s, j: _edit(_blocks(j, "tool_use").filter(tool_name="ergo_skill_load"), tool_name="ergo_agent_start"),
    ),
    "queue tool elsewhere names the id": (
        "work_tool_called",
        lambda s, j: MessageBlock.objects.create(
            message=SessionMessage.objects.create(
                session=ConversationSession.objects.exclude(pk=_row(j).session_id).first(),
                role="assistant",
                sequence=900,
            ),
            sequence=0,
            block_type="tool_use",
            tool_use_id="t1",
            tool_name="image_queue_enqueue",
            tool_input={"items_json": QID},
        ),
    ),
    "delegated message": (
        "delegated_work",
        lambda s, j: ThreadMessage.objects.create(
            sender_session_id=_row(j).session_id,
            recipient_session=ConversationSession.objects.exclude(pk=_row(j).session_id).first(),
            text="please render",
        ),
    ),
    "worker": (
        "delegated_work",
        lambda s, j: Worker.objects.create(
            session_id=_row(j).session_id, bot_name="storytime", title="w", function="task:x"
        ),
    ),
    "pending wake": (
        "delegated_work",
        lambda s, j: Wake.objects.create(
            session_id=_row(j).session_id, bot_name="storytime", note="later", due_at=timezone.now()
        ),
    ),
    "child thread": (
        "delegated_work",
        lambda s, j: ConversationSession.objects.create(bot_name="storytime", user=s.lee, parent_id=_row(j).session_id),
    ),
    "queue row in another scope": ("work_recorded", lambda s, j: _image_row(s)),
    "same shot already queued": (
        "work_recorded",
        lambda s, j: _image_row(s, intent_id="manual", project=PROJECT, episode=EPISODE, shot="S001"),
    ),
    "approval in another scope": ("work_recorded", lambda s, j: _approval(s)),
    "approval for the job label": (
        "work_recorded",
        lambda s, j: _approval(s, job=j.source_job_label, members={"other": "f"}),
    ),
    "speech row with the id": (
        "work_recorded",
        lambda s, j: s.table("SpeechJob").objects.create(
            intent_id=QID, project="elsewhere", episode="x", revision=1, attempt=1, fingerprint="f" * 64, origin={}
        ),
    ),
    "drain enabled for the service session": (
        "work_recorded",
        lambda s, j: s.table("RyanImageDrain").objects.create(
            project=PROJECT, episode=EPISODE, owner_id="o", session_id=str(_row(j).session_id), enabled=True
        ),
    ),
    "binding missing": ("binding_mismatch", lambda s, j: StudioBridgeQueueBinding.objects.all().delete()),
    "binding fingerprint differs": (
        "binding_mismatch",
        lambda s, j: _edit(StudioBridgeQueueBinding.objects, fingerprint="0" * 64),
    ),
    "binding episode differs": ("binding_mismatch", lambda s, j: _edit(StudioBridgeQueueBinding.objects, episode="z")),
    "second binding for the id": (
        "binding_mismatch",
        lambda s, j: StudioBridgeQueueBinding.objects.create(
            queue_intent_id="stb_extra",
            original_intent_id=INTENT,
            storytime_project=PROJECT,
            episode=EPISODE,
            fingerprint="0" * 64,
        ),
    ),
    "intent prompt altered": ("fingerprint_mismatch", lambda s, j: _edit(StudioBridgeIntent.objects, prompt="other")),
    "intent has provider ref": ("work_recorded", lambda s, j: _edit(StudioBridgeIntent.objects, provider_ref="gj_1")),
    "job authorized": ("work_recorded", lambda s, j: _edit(StudioBridgeJob.objects, authorized_free=True)),
    "job not stalled": ("job_not_stalled", lambda s, j: _edit(StudioBridgeJob.objects, status="enqueued")),
    "fixture job": ("fixture_job", lambda s, j: _edit(StudioBridgeJob.objects, is_fixture=True)),
    "video job": ("kind_unsupported", lambda s, j: _edit(StudioBridgeJob.objects, kind="video")),
    "job body altered": ("intake_body_mismatch", lambda s, j: _edit(StudioBridgeJob.objects, intake_body="{}")),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_refuses_and_writes_nothing(studio, name):  # noqa: F811
    code, breaking = CASES[name]
    job = studio.stalled()
    # The control: the same job is closable before it is broken.
    assert close_no_work(job_id=str(job.pk), bot=studio.bot)["status"] == "dry_run"
    breaking(studio, job)
    job.refresh_from_db()
    before = (job.status, job.updated_at, list(StudioBridgeIntent.objects.values_list("state", "closed_out")))
    with pytest.raises(ClosureRefused) as refused:
        close_no_work(job_id=str(job.pk), bot=studio.bot)
    assert refused.value.code == code, str(refused.value)
    job.refresh_from_db()
    assert (job.status, job.updated_at, list(StudioBridgeIntent.objects.values_list("state", "closed_out"))) == before
    assert not StudioBridgeClosure.objects.exists()
    assert not studio.table("ClosedQueueIntent").objects.exists()


@pytest.mark.parametrize("status", ["in_progress", "awaiting_approval", "superseded", ""])
def test_each_call_check_alone_requires_a_terminal_status(studio, status):  # noqa: F811
    """C4 (every call naming the request) and the session-wide check each fail closed on their own."""
    job = studio.stalled()
    _open_call_behind_five_newer(job, status)
    row, intents = _row(job), list(job.intents.all())
    calls = service_intake.request_calls(row)
    assert len(calls) == 6 and all(sealed for _call_, sealed in calls)
    assert calls[0][0].status == status
    for check in (
        lambda: closure_module._call_evidence(row, calls),
        lambda: closure_module._delegation_check(row, intents),
    ):
        with pytest.raises(ClosureRefused) as refused:
            check()
        assert refused.value.code == "work_in_flight"


def test_six_sealed_terminal_calls_can_close(studio):  # noqa: F811
    """The control for the sixth-oldest cases: the extra calls alone refuse nothing."""
    job = studio.stalled()
    _open_call_behind_five_newer(job, "completed")
    result = close_no_work(job_id=str(job.pk), bot=studio.bot)
    assert [c["status"] for c in result["evidence"]["calls"]] == ["completed"] * 6


@pytest.mark.parametrize("status", ["completed", "failed", "turn_limited", "stopped"])
def test_every_terminal_call_status_can_close(studio, status):  # noqa: F811
    job = studio.stalled()
    _edit(StructuredCall.objects, status=status)
    assert close_no_work(job_id=str(job.pk), bot=studio.bot)["status"] == "dry_run"


def test_refuses_when_the_calls_cannot_be_read(studio, monkeypatch):  # noqa: F811
    job = studio.stalled()

    def unreadable(_row_):
        raise DatabaseError("calls unavailable")

    monkeypatch.setattr(service_intake, "request_calls", unreadable)
    with pytest.raises(ClosureRefused) as refused:
        close_no_work(job_id=str(job.pk), bot=studio.bot)
    assert refused.value.code == "evidence_unreadable"
    assert not StudioBridgeClosure.objects.exists()


def test_refuses_without_the_database_guards(studio):  # noqa: F811
    job = studio.stalled()
    with connection.cursor() as cursor:
        cursor.execute("ALTER TABLE ergo_bot_storytime_imagejob DISABLE TRIGGER storytime_queue_job_fence")
    try:
        with pytest.raises(ClosureRefused) as refused:
            close_no_work(job_id=str(job.pk), bot=studio.bot)
        assert refused.value.code == "guard_missing"
    finally:
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE ergo_bot_storytime_imagejob ENABLE TRIGGER storytime_queue_job_fence")


def _apply(studio, job, digest):  # noqa: F811
    return close_no_work(
        job_id=str(job.pk), bot=studio.bot, apply=True, operator="op", authorization_ref="ref", expect_digest=digest
    )


@pytest.mark.parametrize("seam", ["after tombstones", "after job and intents", "after closure", "at commit"])
def test_fault_between_writes_rolls_everything_back(studio, monkeypatch, seam):  # noqa: F811
    job = studio.stalled()
    digest = close_no_work(job_id=str(job.pk), bot=studio.bot)["evidence_sha256"]

    def boom(*_a, **_k):
        raise RuntimeError("injected")

    with monkeypatch.context() as patch:
        if seam == "after tombstones":
            patch.setattr(StudioBridgeJob, "save", boom)
        elif seam == "after job and intents":
            patch.setattr(StudioBridgeClosure.objects, "create", boom)
        elif seam == "after closure":
            patch.setattr("ergonaut.studio_bridge.service.record_audit", boom)
        else:
            real = closure_module._write

            def write_then_fail(*args, **kwargs):
                real(*args, **kwargs)
                boom()

            patch.setattr(closure_module, "_write", write_then_fail)
        with pytest.raises(ClosureRefused) as refused:
            _apply(studio, job, digest)
        assert refused.value.code == "evidence_unreadable"
    job.refresh_from_db()
    assert job.status == "uncertain"
    assert not StudioBridgeClosure.objects.exists()
    assert not studio.table("ClosedQueueIntent").objects.exists()
    assert list(StudioBridgeIntent.objects.values_list("state", "closed_out")) == [("unknown", False)]
    assert _apply(studio, job, digest)["status"] == "closed"


def test_database_refuses_old_and_raw_writers_after_closure(studio):  # noqa: F811
    job = studio.stalled()
    stale_job = StudioBridgeJob.objects.get(pk=job.pk)
    stale_intent = job.intents.get()
    binding = StudioBridgeQueueBinding.objects.get()
    _apply(studio, job, close_no_work(job_id=str(job.pk), bot=studio.bot)["evidence_sha256"])
    jobs = studio.table("ImageJob").objects
    other = jobs.create(intent_id="free-id", project=PROJECT, episode=EPISODE, shot="S2", fingerprint="a" * 64)
    attempts = {
        "stale job save": stale_job.save,
        "job update": lambda: StudioBridgeJob.objects.filter(pk=job.pk).update(status="uncertain"),
        "job delete": lambda: StudioBridgeJob.objects.filter(pk=job.pk)._raw_delete("default"),
        "stale intent save": stale_intent.save,
        "intent delete": lambda: StudioBridgeIntent.objects.filter(pk=stale_intent.pk)._raw_delete("default"),
        "binding change": lambda: StudioBridgeQueueBinding.objects.filter(pk=binding.pk).update(fingerprint="0" * 64),
        "binding delete": lambda: StudioBridgeQueueBinding.objects.filter(pk=binding.pk).delete(),
        "artifact": lambda: StudioBridgeArtifact.objects.create(
            job_id=job.pk,
            intent_id=stale_intent.pk,
            studio_project_id=PROJECT,
            storytime_project=PROJECT,
            episode=EPISODE,
            script_revision=3,
            script_content_sha256="a" * 64,
            content_type="image/png",
            sha256="a" * 64,
            size_bytes=1,
            storage_relpath="x.png",
            verified_at=timezone.now(),
        ),
        "closure change": lambda: StudioBridgeClosure.objects.update(operator="x"),
        "closure delete": lambda: StudioBridgeClosure.objects.all().delete(),
        "image row": lambda: _image_row(studio),
        "image row renamed to the id": lambda: jobs.filter(pk=other.pk).update(intent_id=QID),
        "approval": lambda: _approval(studio),
        "video row": lambda: studio.table("VideoJob").objects.create(
            intent_id=QID, project="p", prompt_sha256="a" * 64
        ),
        "speech row": lambda: studio.table("SpeechJob").objects.create(
            intent_id=QID, project="p", episode="e", revision=1, attempt=1, fingerprint="f" * 64, origin={}
        ),
        "tombstone change": lambda: studio.table("ClosedQueueIntent").objects.update(intent_id="x"),
        "tombstone delete": lambda: studio.table("ClosedQueueIntent").objects.all().delete(),
    }
    for name, attempt in attempts.items():
        with pytest.raises(DatabaseError), transaction.atomic():
            attempt()
            pytest.fail(f"{name} was not refused")
    assert StudioBridgeClosure.objects.count() == 1


def test_rollback_of_either_migration_is_refused_after_closure(studio):  # noqa: F811
    job = studio.stalled()
    _apply(studio, job, close_no_work(job_id=str(job.pk), bot=studio.bot)["evidence_sha256"])
    ergonaut_migration = importlib.import_module("ergonaut.apps.bots.migrations.0016_studio_no_work_fence")
    with pytest.raises(DatabaseError), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(ergonaut_migration.REVERSE)
    [path] = fence_migrations(studio.bot.definition.root_dir)
    spec = importlib.util.spec_from_file_location("closed_queue_intent_migration", path)
    bot_migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot_migration)
    with pytest.raises(RuntimeError, match="cannot remove"), transaction.atomic(), connection.schema_editor() as editor:
        bot_migration.remove(None, editor)
    assert close_no_work(job_id=str(job.pk), bot=studio.bot)["status"] == "already_closed"
