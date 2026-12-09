"""Both orders of every race, on real PostgreSQL with separate connections and explicit barriers.

A thread is paused at a named seam while it holds its locks; the other side then either refuses
at once (closure never waits) or is observed blocked through ``pg_blocking_pids`` before the first
is released. No sleeps decide an outcome.
"""

from __future__ import annotations

import contextlib
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import DatabaseError, connection, connections, transaction
from django.utils import timezone
from django_ergo.bots import service_intake
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.models import ExternalServiceRequest

from ergonaut.api.tests.studio_closure_support import EPISODE, INTENT, PROJECT, no_network, studio  # noqa: F401
from ergonaut.apps.bots.models import (
    StudioBridgeArtifact,
    StudioBridgeClosure,
    StudioBridgeJob,
    StudioBridgeQueueBinding,
)
from ergonaut.studio_bridge import closure as closure_module
from ergonaut.studio_bridge import recovery
from ergonaut.studio_bridge import service as service_module
from ergonaut.studio_bridge.closure import ClosureRefused, close_no_work
from ergonaut.studio_bridge.queue_ids import queue_intent_id

QID = queue_intent_id(INTENT)


class Held:
    """A call paused at ``seam`` on its own thread and connection until released."""

    def __init__(self):
        self.reached = threading.Event()
        self.release = threading.Event()

    def pause(self):
        if threading.current_thread().name.startswith("held"):
            self.reached.set()
            assert self.release.wait(30), "never released"


@contextlib.contextmanager
def held(monkeypatch, owner, name, call):
    """Run ``call`` on a thread that stops right after ``owner.name`` returns; yield its future."""
    gate = Held()
    real = getattr(owner, name)

    def paused(*args, **kwargs):
        result = real(*args, **kwargs)
        gate.pause()
        return result

    monkeypatch.setattr(owner, name, paused)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="held") as pool:
        future = pool.submit(_on_own_connection, call)
        try:
            assert gate.reached.wait(30), f"{name} not reached: {future.done() and future.result()}"
            yield future, gate
        finally:
            gate.release.set()


def _on_own_connection(call, pid=None):
    try:
        if pid is not None:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pid.append(cursor.fetchone()[0])
        return call()
    finally:
        connections.close_all()


def _wait_blocked(pid, future):
    deadline = time.monotonic() + 20
    while True:
        assert not future.done(), f"did not block: {future.result()!r}"
        if pid:
            with connection.cursor() as cursor:
                cursor.execute("SELECT cardinality(pg_blocking_pids(%s))", [pid[0]])
                if cursor.fetchone()[0]:
                    return
        assert time.monotonic() < deadline, "never blocked"
        time.sleep(0.01)


def _contend(gate, call):
    """Start ``call``, prove it is waiting on the held transaction, release, return its outcome."""
    pid: list[int] = []

    def outcome():
        try:
            return ("ok", call())
        except Exception as exc:  # noqa: BLE001 - the outcome is the assertion
            return ("raised", exc)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_on_own_connection, outcome, pid)
        try:
            _wait_blocked(pid, future)
        finally:
            gate.release.set()
        return future.result(timeout=30)


def _dry(studio, job):  # noqa: F811
    return close_no_work(job_id=str(job.pk), bot=studio.bot)["evidence_sha256"]


def _apply(studio, job, digest):  # noqa: F811
    return close_no_work(
        job_id=str(job.pk), bot=studio.bot, apply=True, operator="op", authorization_ref="ref", expect_digest=digest
    )


def _closing(monkeypatch, studio, job):  # noqa: F811
    """The closure with every lock taken and every write made, not yet committed."""
    digest = _dry(studio, job)
    return held(monkeypatch, closure_module, "_write", lambda: _apply(studio, job, digest))


def _refused(call, code):
    with pytest.raises(ClosureRefused) as refused:
        call()
    assert refused.value.code == code, str(refused.value)


def _no_closure(studio):  # noqa: F811
    assert not StudioBridgeClosure.objects.exists()
    assert not studio.table("ClosedQueueIntent").objects.exists()


def _image(studio):  # noqa: F811
    return studio.table("ImageJob").objects.create(
        intent_id=QID, project="elsewhere", episode="x", shot="S9", fingerprint="f" * 64
    )


def _approval(studio):  # noqa: F811
    return studio.table("RyanImageApproval").objects.create(
        project="elsewhere", episode="x", owner_id="o", session_id="s", job="j", card="c", cap_nanos=0,
        prior_nanos=0, prior_evidence="e", bound_nanos=0, members={QID: "f"}, approval_decision={},
    )  # fmt: skip


@pytest.mark.parametrize("writer", [_image, _approval], ids=["enqueue", "approval"])
def test_queue_writer_first_closure_is_busy_then_refuses(studio, monkeypatch, writer):  # noqa: F811
    job = studio.stalled()
    digest = _dry(studio, job)
    done = threading.Event()

    def write():
        with transaction.atomic():
            writer(studio)
            done.set()
            gate.pause()

    gate = Held()
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="held") as pool:
        future = pool.submit(_on_own_connection, write)
        assert done.wait(30)
        _refused(lambda: _apply(studio, job, digest), "closure_busy")
        gate.release.set()
        future.result(timeout=30)
    _refused(lambda: _apply(studio, job, digest), "work_recorded")
    _no_closure(studio)


@pytest.mark.parametrize("writer", [_image, _approval], ids=["enqueue", "approval"])
def test_closure_first_queue_writer_waits_then_is_rejected(studio, monkeypatch, writer):  # noqa: F811
    job = studio.stalled()
    with _closing(monkeypatch, studio, job) as (future, gate):
        kind, error = _contend(gate, lambda: writer(studio))
        assert future.result(timeout=30)["status"] == "closed"
    assert kind == "raised" and isinstance(error, DatabaseError), error
    assert "permanently closed" in str(error)
    assert not studio.table("ImageJob").objects.exists()
    assert not studio.table("RyanImageApproval").objects.exists()


# -- artifact writers ----------------------------------------------------------


def _artifact_fields(job):
    return {
        "id": uuid.uuid4(),
        "job_id": job.pk,
        "intent_id": job.intents.get().pk,
        "studio_project_id": PROJECT,
        "storytime_project": PROJECT,
        "episode": EPISODE,
        "script_revision": 3,
        "script_content_sha256": "a" * 64,
        "artifact_kind": "verified_render",
        "is_fixture": False,
        "content_type": "image/png",
        "sha256": "a" * 64,
        "size_bytes": 1,
        "storage_relpath": "x.png",
        "verified_at": timezone.now(),
        "created_at": timezone.now(),
    }


def _orm_artifact(fields):
    return StudioBridgeArtifact.objects.create(**fields)


def _raw_artifact(fields):
    """Code from before this change: plain SQL that takes no lock and knows no closure."""
    table = StudioBridgeArtifact._meta.db_table
    columns, marks = ", ".join(fields), ", ".join(["%s"] * len(fields))
    with connection.cursor() as cursor:
        cursor.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", list(fields.values()))  # noqa: S608


ARTIFACT_WRITERS = pytest.mark.parametrize("writer", [_orm_artifact, _raw_artifact], ids=["orm", "raw_sql"])


@ARTIFACT_WRITERS
def test_artifact_writer_first_closure_is_busy_then_refuses(studio, writer):  # noqa: F811
    """The insert has passed its trigger and is not committed: closure must not read zero artifacts."""
    job = studio.stalled()
    digest = _dry(studio, job)
    fields = _artifact_fields(job)
    done, gate = threading.Event(), Held()

    def write():
        with transaction.atomic():
            writer(fields)
            done.set()
            gate.pause()

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="held") as pool:
        future = pool.submit(_on_own_connection, write)
        try:
            assert done.wait(30), future.done() and future.result()
            _refused(lambda: _apply(studio, job, digest), "closure_busy")
            _no_closure(studio)
        finally:
            gate.release.set()
        future.result(timeout=30)
    _refused(lambda: _apply(studio, job, digest), "work_recorded")
    _no_closure(studio)
    assert StudioBridgeArtifact.objects.filter(job=job).count() == 1


@ARTIFACT_WRITERS
@pytest.mark.parametrize("seam", ["_queue_evidence", "_write"], ids=["artifacts_counted", "closure_written"])
def test_closure_first_artifact_writer_waits_then_is_rejected(studio, monkeypatch, writer, seam):  # noqa: F811
    """After closure counted zero artifacts, before and after it wrote its record."""
    job = studio.stalled()
    digest = _dry(studio, job)
    fields = _artifact_fields(job)

    def write():
        with transaction.atomic():
            writer(fields)

    with held(monkeypatch, closure_module, seam, lambda: _apply(studio, job, digest)) as (future, gate):
        kind, error = _contend(gate, write)
        assert future.result(timeout=30)["status"] == "closed"
    assert kind == "raised" and isinstance(error, DatabaseError), error
    assert "permanently closed" in str(error)
    assert not StudioBridgeArtifact.objects.exists()


def test_artifact_writers_must_read_committed(studio):  # noqa: F811
    """A stale snapshot could miss a closure, so other isolation levels are refused outright."""
    fields = _artifact_fields(studio.stalled())
    with pytest.raises(DatabaseError, match="read committed"), transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        _raw_artifact(fields)
    assert not StudioBridgeArtifact.objects.exists()


def test_two_queue_writers_do_not_block_each_other(studio):  # noqa: F811
    with transaction.atomic():
        _image(studio)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(_on_own_connection, lambda: _approval(studio)).result(timeout=10)


def test_drain_tick_after_closure_claims_nothing(studio):  # noqa: F811
    job = studio.stalled()
    _apply(studio, job, _dry(studio, job))
    studio.table("RyanImageDrain").objects.create(
        project=PROJECT, episode=EPISODE, owner_id=str(studio.lee.pk), session_id=str(uuid.uuid4()), enabled=True
    )
    drain_tick = studio.bot.code("tools/image_queue.py").ryan_drain_tick
    result = drain_tick(ToolContext(bot=studio.bot, user=studio.lee, session=None))
    assert not studio.table("ImageJob").objects.exists(), result
    assert studio.network == []


def test_sync_first_closure_is_busy(studio, monkeypatch):  # noqa: F811
    job = studio.stalled()
    digest = _dry(studio, job)
    with held(monkeypatch, service_module, "_preflight_adapter", lambda: recovery.sync_job(job)) as (future, gate):
        _refused(lambda: _apply(studio, job, digest), "closure_busy")
        _no_closure(studio)
        gate.release.set()
        future.result(timeout=30)
    assert _apply(studio, job, digest)["status"] == "closed"


def test_closure_first_stale_sync_waits_and_changes_nothing(studio, monkeypatch):  # noqa: F811
    job = studio.stalled()
    stale = StudioBridgeJob.objects.get(pk=job.pk)
    with _closing(monkeypatch, studio, job) as (future, gate):
        kind, synced = _contend(gate, lambda: recovery.sync_job(stale))
        future.result(timeout=30)
    assert kind == "ok" and synced.status == "closed_no_work", synced
    job.refresh_from_db()
    assert job.status == "closed_no_work"


def test_both_sweeps_after_closure_start_no_turn(studio):  # noqa: F811
    job = studio.stalled()
    _apply(studio, job, _dry(studio, job))
    updated = StudioBridgeJob.objects.get().updated_at
    calls = len(studio.client.calls)
    recovery.sweep_bridge_jobs()
    ExternalServiceRequest.objects.update(updated_at="2020-01-01T00:00:00+00:00")
    service_intake.sweep_service_requests("storytime", stale_after=0)
    pk = str(ExternalServiceRequest.objects.get().pk)
    assert service_intake.run_service_request(pk) == ""  # duplicate task delivery
    assert studio.drain() == []
    assert len(studio.client.calls) == calls
    assert StudioBridgeJob.objects.get().updated_at == updated
    assert not studio.table("ImageJob").objects.exists()


def test_replay_first_closure_is_busy(studio, monkeypatch):  # noqa: F811
    job = studio.stalled()
    digest = _dry(studio, job)
    with held(monkeypatch, service_module, "_commit_replay_nonce", studio.submit) as (future, gate):
        _refused(lambda: _apply(studio, job, digest), "closure_busy")
        gate.release.set()
        assert future.result(timeout=30).json()["status"] == "uncertain"
    assert _apply(studio, job, digest)["status"] == "closed"


def test_closure_first_replay_waits_and_sees_the_closed_job(studio, monkeypatch):  # noqa: F811
    job = studio.stalled()
    with _closing(monkeypatch, studio, job) as (future, gate):
        kind, response = _contend(gate, studio.submit)
        future.result(timeout=30)
    assert kind == "ok" and response.status_code == 200, response
    assert response.json()["status"] == "closed_no_work", response.json()
    assert len(ExternalServiceRequest.objects.all()) == 1


def test_stale_admission_object_cannot_rewrite_the_closed_job(studio, monkeypatch):  # noqa: F811
    job = studio.stalled()
    stale = StudioBridgeJob.objects.get(pk=job.pk)
    result = type("R", (), {"request": ExternalServiceRequest.objects.get()})()
    with _closing(monkeypatch, studio, job) as (future, gate):
        kind, error = _contend(gate, lambda: service_module._record_admission(stale, result))
        future.result(timeout=30)
    assert kind == "ok", error
    assert StudioBridgeJob.objects.get().status == "closed_no_work"
    assert stale.status == "closed_no_work"


def test_new_key_same_intent_first_closure_refuses(studio, monkeypatch):  # noqa: F811
    job = studio.stalled()
    digest = _dry(studio, job)
    submit = lambda: studio.submit(key="other-key", run=False)  # noqa: E731
    with held(monkeypatch, service_module, "_commit_replay_nonce", submit) as (future, gate):
        _refused(lambda: _apply(studio, job, digest), "closure_busy")
        gate.release.set()
        assert future.result(timeout=30).status_code == 201
    _refused(lambda: _apply(studio, job, digest), "intent_shared")
    _no_closure(studio)


def test_closure_first_new_key_same_intent_waits_then_is_refused(studio, monkeypatch):  # noqa: F811
    job = studio.stalled()
    with _closing(monkeypatch, studio, job) as (future, gate):
        kind, response = _contend(gate, lambda: studio.submit(key="other-key", run=False))
        future.result(timeout=30)
    assert kind == "ok" and response.status_code == 409, response
    assert response.json()["error"]["code"] == "intent_closed"
    assert StudioBridgeJob.objects.count() == 1
    assert StudioBridgeQueueBinding.objects.count() == 1


def test_two_closures_make_one_record(studio, monkeypatch):  # noqa: F811
    job = studio.stalled()
    digest = _dry(studio, job)
    with held(monkeypatch, closure_module, "_write", lambda: _apply(studio, job, digest)) as (future, gate):
        _refused(lambda: _apply(studio, job, digest), "closure_busy")
        gate.release.set()
        assert future.result(timeout=30)["status"] == "closed"
    assert _apply(studio, job, digest)["status"] == "already_closed"
    assert StudioBridgeClosure.objects.count() == 1


# -- successor ----------------------------------------------------------------


def _closed(studio):  # noqa: F811
    job = studio.stalled()
    _apply(studio, job, _dry(studio, job))
    return job


def _successor(studio, job, key="retry-1", intent="second-image", **kwargs):  # noqa: F811
    return studio.submit(key=key, intent=intent, successor_of=str(job.pk), **kwargs)


def _code(response):
    return response.json()["error"]["code"]


def test_one_successor_enqueues_once_and_replays_after_a_lost_response(studio):  # noqa: F811
    job = _closed(studio)
    studio.client.mode = "follow"
    response = _successor(studio, job)
    assert response.status_code == 201, response.content
    new_id = response.json()["job_id"]
    calls = len(studio.client.calls)
    rows = studio.table("ImageJob").objects
    assert [r.intent_id for r in rows.all()] == [queue_intent_id("second-image")]
    replay = _successor(studio, job)
    assert replay.status_code == 200 and replay.json()["job_id"] == new_id, replay.content
    assert replay.json()["successor_of"] == str(job.pk)
    assert len(studio.client.calls) == calls and rows.count() == 1
    assert studio.status(job.pk).json()["successor_job_id"] == new_id
    second = _successor(studio, job, key="retry-2", intent="third-image")
    assert (second.status_code, _code(second)) == (409, "successor_exists")
    assert StudioBridgeJob.objects.count() == 2


def test_successor_refusals_write_nothing(studio):  # noqa: F811
    job = studio.stalled()
    open_predecessor = _successor(studio, job)
    assert _code(open_predecessor) == "predecessor_not_closed"
    _apply(studio, job, _dry(studio, job))
    two = [{"intent_id": f"n{i}", "shot": f"S{i}", "prompt": "p", "revision": 1} for i in (1, 2)]
    cases = {
        "intent_closed": {"intent": INTENT},
        "successor_mismatch": {"script_revision": 4},
        "successor_not_single_attempt": {"max_attempts": 2},
        "predecessor_not_found": {"successor_of": "11111111-1111-1111-1111-111111111111"},
        "invalid_input": {"successor_of": "nope"},
    }
    for code, change in cases.items():
        kwargs = {"key": f"k-{code}", "intent": "second-image", "successor_of": str(job.pk), **change}
        response = studio.submit(**kwargs)
        assert _code(response) == code, (code, response.json())
    response = studio.submit(key="k-two", successor_of=str(job.pk), intents=two)
    assert _code(response) == "successor_not_single_attempt", response.json()
    assert StudioBridgeJob.objects.count() == 1
    assert StudioBridgeQueueBinding.objects.count() == 1
    with pytest.raises(DatabaseError), transaction.atomic():
        StudioBridgeJob.objects.filter(pk=job.pk).update(successor_of=job)


def test_concurrent_successors_with_different_keys_admit_one(studio, monkeypatch):  # noqa: F811
    job = _closed(studio)
    first = lambda: _successor(studio, job, run=False)  # noqa: E731
    with held(monkeypatch, service_module, "_commit_replay_nonce", first) as (future, gate):
        kind, response = _contend(gate, lambda: _successor(studio, job, key="retry-2", intent="third-image", run=False))
        assert future.result(timeout=30).status_code == 201
    assert kind == "ok" and _code(response) == "successor_exists", response.content
    assert StudioBridgeJob.objects.count() == 2
