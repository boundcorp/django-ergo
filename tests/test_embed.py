import threading

import pytest
from django.db import connection
from django.utils import timezone

from django_ergo.embed import service
from django_ergo.embed import worker
from django_ergo.embed.host import Conflict
from django_ergo.embed.host import EmbedConfigurationError
from django_ergo.embed.host import InvalidRequest
from django_ergo.embed.host import NotFound
from django_ergo.embed.models import EmbedConversation
from django_ergo.embed.models import EmbedMessage
from django_ergo.embed.models import EmbedTurn
from tests import embed_host

ALICE = "acme:alice"
BOB = "acme:bob"
EVE = "other:alice"  # same owner name, different tenant

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def host(settings):
    settings.ROOT_URLCONF = "tests.embed_urls"
    settings.ERGO_EMBED_HOST = "tests.embed_host.Host"
    embed_host.ENQUEUED.clear()
    embed_host.CALLS.clear()
    embed_host.BEHAVIOR.clear()
    embed_host.BEHAVIOR["mode"] = "echo"


def make(principal=ALICE):
    return service.create_conversation(principal, engine_ref="fake")["id"]


def submit(cid, text="hi", principal=ALICE, **kw):
    return service.submit_turn(principal, cid, text, idempotency_key=kw.get("key", ""))


# --- host auth, ownership, tenant ------------------------------------------


def test_no_host_configured_fails_closed(settings):
    del settings.ERGO_EMBED_HOST
    with pytest.raises(EmbedConfigurationError):
        service.create_conversation(ALICE, engine_ref="fake")


def test_unknown_engine_ref_is_rejected_and_nothing_is_stored():
    with pytest.raises(InvalidRequest):
        service.create_conversation(ALICE, engine_ref="claude-cli")
    assert not EmbedConversation.objects.exists()


def test_principal_without_scope_is_denied():
    with pytest.raises(NotFound):
        service.create_conversation("anonymous", engine_ref="fake")


@pytest.mark.parametrize("intruder", [BOB, EVE])
def test_every_operation_denies_other_owner_and_other_tenant(intruder):
    cid = make()
    turn = submit(cid)
    calls = [
        lambda: submit(cid, principal=intruder),
        lambda: service.turn_status(intruder, cid, turn["id"]),
        lambda: service.list_turns(intruder, cid),
        lambda: service.history(intruder, cid),
        lambda: service.request_stop(intruder, cid, turn["id"]),
    ]
    for call in calls:
        with pytest.raises(NotFound):
            call()
    assert EmbedTurn.objects.get(pk=turn["id"]).status == "queued"


def test_denied_and_missing_are_indistinguishable():
    cid = make()
    with pytest.raises(NotFound) as denied:
        service.history(BOB, cid)
    with pytest.raises(NotFound) as missing:
        service.history(BOB, "00000000-0000-0000-0000-000000000000")
    assert str(denied.value) == str(missing.value)


def test_turn_of_another_conversation_is_not_reachable():
    a, b = make(), make()
    turn = submit(a)
    with pytest.raises(NotFound):
        service.turn_status(ALICE, b, turn["id"])
    with pytest.raises(NotFound):
        service.request_stop(ALICE, b, turn["id"])


def test_host_authorize_hook_per_action_and_hook_errors_deny(monkeypatch):
    cid = make()
    with pytest.raises(NotFound):
        service.submit_turn("acme:ro:alice", cid, "x")
    assert service.history("acme:ro:alice", cid)["messages"] == []

    def boom(*args):
        raise RuntimeError

    monkeypatch.setattr(embed_host.Host, "authorize", boom)
    with pytest.raises(NotFound):
        service.history(ALICE, cid)


# --- no stored credentials --------------------------------------------------


def test_only_safe_refs_are_persisted():
    fields = {
        f.name
        for m in (EmbedConversation, EmbedTurn, EmbedMessage)
        for f in m._meta.get_fields()
    }
    assert not fields & {"config", "kwargs", "metadata", "api_key", "credentials"}
    cid = make()
    row = EmbedConversation.objects.get(pk=cid)
    assert row.engine_ref == "fake"


def test_engine_failure_text_is_never_stored():
    embed_host.BEHAVIOR["mode"] = "boom"
    turn = submit(make())
    assert worker.run_turn(turn["id"]) == "failed"
    row = EmbedTurn.objects.get(pk=turn["id"])
    assert row.error_code == "engine_error"
    assert "sk-" not in row.error_message + row.error_code
    assert "secret" not in row.error_message


def test_missing_credential_fails_closed_without_fallback():
    embed_host.BEHAVIOR["mode"] = "unavailable"
    turn = submit(make())
    assert worker.run_turn(turn["id"]) == "failed"
    assert EmbedTurn.objects.get(pk=turn["id"]).error_code == "engine_unavailable"


def test_engine_removed_from_allowlist_fails_the_turn(monkeypatch):
    cid = make()
    turn = submit(cid)
    monkeypatch.setattr(embed_host.Host, "engines", lambda self: {})
    assert worker.run_turn(turn["id"]) == "failed"
    with pytest.raises(Conflict):
        submit(cid)


# --- submit, idempotency, bounds -------------------------------------------


def test_submit_enqueues_after_commit_and_does_not_run(
    django_capture_on_commit_callbacks,
):
    cid = make()
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        turn = submit(cid)
    assert embed_host.ENQUEUED == []  # not before commit
    assert embed_host.CALLS == []  # never in the request
    for callback in callbacks:
        callback()
    assert [turn["id"]] == embed_host.ENQUEUED
    assert turn["status"] == "queued"


def test_enqueue_failure_leaves_turn_queued_for_the_sweep(
    monkeypatch, django_capture_on_commit_callbacks
):
    def fail(self, turn_id):
        raise ConnectionError("broker down")

    monkeypatch.setattr(embed_host.Host, "enqueue", fail)
    cid = make()
    with django_capture_on_commit_callbacks(execute=True):
        turn = submit(cid)
    assert EmbedTurn.objects.get(pk=turn["id"]).status == "queued"
    EmbedTurn.objects.update(created_at=timezone.now() - timezone.timedelta(minutes=5))
    monkeypatch.undo()
    assert worker.dispatch_queued(older_than_seconds=60) == 1
    assert [turn["id"]] == embed_host.ENQUEUED


def test_idempotent_submit_returns_the_same_turn():
    cid = make()
    first = submit(cid, "hello", key="k1")
    again = submit(cid, "hello", key="k1")
    assert first["id"] == again["id"]
    assert EmbedTurn.objects.count() == 1
    with pytest.raises(Conflict):
        submit(cid, "different", key="k1")


def test_one_active_turn_per_conversation():
    cid = make()
    submit(cid)
    with pytest.raises(Conflict):
        submit(cid, "second")


def test_input_bounds():
    cid = make()
    for bad in ("", "  ", None, "x" * 9000):
        with pytest.raises(InvalidRequest):
            service.submit_turn(ALICE, cid, bad)
    with pytest.raises(InvalidRequest):
        submit(cid, key="bad key!")


# --- worker, lifecycle -------------------------------------------------------


def test_duplicate_delivery_runs_once():
    turn = submit(make())
    assert worker.run_turn(turn["id"]) == "completed"
    assert worker.run_turn(turn["id"]) == "skipped"
    assert len(embed_host.CALLS) == 1
    assert EmbedMessage.objects.filter(role="assistant").count() == 1


def test_claim_is_exclusive_when_status_already_running():
    turn = submit(make())
    EmbedTurn.objects.filter(pk=turn["id"]).update(status="running", attempts=1)
    assert worker.run_turn(turn["id"]) == "skipped"
    assert embed_host.CALLS == []


def test_second_turn_sees_prior_history():
    cid = make()
    worker.run_turn(submit(cid, "one")["id"])
    worker.run_turn(submit(cid, "two")["id"])
    assert embed_host.CALLS[-1].history == (
        ("user", "one"),
        ("assistant", "echo[0]: one"),
    )


def test_stop_before_run():
    turn = submit(make())
    stopped = service.request_stop(ALICE, turn["conversation_id"], turn["id"])
    assert stopped["status"] == "stopped"
    assert worker.run_turn(turn["id"]) == "skipped"
    assert embed_host.CALLS == []
    assert (
        service.request_stop(ALICE, turn["conversation_id"], turn["id"])["status"]
        == "stopped"
    )


def test_stop_during_run_is_seen_by_engine():
    cid = make()
    turn = submit(cid)
    embed_host.BEHAVIOR.update(
        mode="stop_aware",
        during=lambda: service.request_stop(ALICE, cid, turn["id"]),
    )
    assert worker.run_turn(turn["id"]) == "stopped"
    msg = EmbedMessage.objects.get(role="assistant")
    assert (msg.text, msg.partial) == ("partial", True)


def test_stop_racing_completion_wins():
    cid = make()
    turn = submit(cid)
    embed_host.BEHAVIOR.update(
        mode="finish_during_stop",
        during=lambda: service.request_stop(ALICE, cid, turn["id"]),
    )
    assert worker.run_turn(turn["id"]) == "stopped"
    assert EmbedMessage.objects.get(role="assistant").partial is True


def test_stop_after_completion_is_a_no_op():
    turn = submit(make())
    worker.run_turn(turn["id"])
    assert (
        service.request_stop(ALICE, turn["conversation_id"], turn["id"])["status"]
        == "completed"
    )


def test_oversized_reply_is_truncated(settings):
    settings.ERGO_EMBED = {"MAX_REPLY_CHARS": 5}
    turn = submit(make(), "abcdefghij")
    worker.run_turn(turn["id"])
    assert EmbedMessage.objects.get(role="assistant").text == "echo["


# --- crash recovery -----------------------------------------------------------


def expire(turn_id, **fields):
    EmbedTurn.objects.filter(pk=turn_id).update(
        lease_expires_at=timezone.now() - timezone.timedelta(seconds=5), **fields
    )


def test_crashed_worker_is_requeued_then_failed_after_max_attempts():
    turn = submit(make())
    EmbedTurn.objects.filter(pk=turn["id"]).update(
        status="running", attempts=1, claimed_by="dead"
    )
    expire(turn["id"])
    assert worker.recover_stale(max_attempts=2)["requeued"] == 1
    assert EmbedTurn.objects.get(pk=turn["id"]).status == "queued"
    assert turn["id"] in embed_host.ENQUEUED
    EmbedTurn.objects.filter(pk=turn["id"]).update(status="running", attempts=2)
    expire(turn["id"])
    assert worker.recover_stale(max_attempts=2)["failed"] == 1
    assert EmbedTurn.objects.get(pk=turn["id"]).error_code == "worker_lost"


def test_crashed_stop_requested_turn_becomes_stopped_and_live_leases_are_left():
    live = submit(make())
    EmbedTurn.objects.filter(pk=live["id"]).update(
        status="running",
        attempts=1,
        lease_expires_at=timezone.now() + timezone.timedelta(minutes=1),
    )
    assert worker.recover_stale() == {"requeued": 0, "failed": 0, "stopped": 0}
    EmbedTurn.objects.filter(pk=live["id"]).update(status="stop_requested")
    expire(live["id"])
    assert worker.recover_stale()["stopped"] == 1


def test_a_stale_worker_cannot_overwrite_a_recovered_turn(monkeypatch):
    """Worker A is recovered and B re-runs; A's late finish is discarded."""
    turn = submit(make())
    state = {}

    def slow(request, control):
        # Simulate crash recovery while this (first) attempt is mid-run.
        if "done" not in state:
            state["done"] = True
            expire(request.turn_id)
            worker.recover_stale()
            assert worker.run_turn(request.turn_id) == "completed"  # attempt 2
            return "stale reply"
        return "fresh reply"

    monkeypatch.setattr(embed_host.Host, "engines", lambda self: {"fake": slow})
    assert worker.run_turn(turn["id"]) == "skipped"
    assert EmbedMessage.objects.get(role="assistant").text == "fresh reply"


# --- pagination -----------------------------------------------------------------


def test_history_and_turn_pagination():
    cid = make()
    for i in range(3):
        worker.run_turn(submit(cid, f"m{i}")["id"])
    first = service.history(ALICE, cid, limit=4)
    assert [m["role"] for m in first["messages"]] == ["user", "assistant"] * 2
    assert first["has_more"] is True
    rest = service.history(ALICE, cid, after=first["next_cursor"], limit=100)
    assert len(rest["messages"]) == 2 and rest["has_more"] is False
    empty = service.history(ALICE, cid, after=rest["next_cursor"])
    assert empty["messages"] == [] and empty["next_cursor"] == rest["next_cursor"]
    page = service.list_turns(ALICE, cid, limit=2)
    assert [t["seq"] for t in page["turns"]] == [1, 2] and page["next_cursor"] == 2
    assert [t["seq"] for t in service.list_turns(ALICE, cid, after_seq=2)["turns"]] == [
        3
    ]
    assert len(service.history(ALICE, cid, limit=10_000)["messages"]) == 6
    with pytest.raises(InvalidRequest):
        service.history(ALICE, cid, after="x")


# --- HTTP views + full flow ---------------------------------------------------


def test_http_flow_submit_worker_poll_history_stop(client):
    hdr = {"headers": {"X-Principal": ALICE}}
    assert (
        client.post(
            "/embed/conversations/", {}, content_type="application/json"
        ).status_code
        == 401
    )
    cid = client.post(
        "/embed/conversations/",
        {"engine_ref": "fake"},
        content_type="application/json",
        **hdr,
    ).json()["id"]
    r = client.post(
        f"/embed/conversations/{cid}/turns/",
        {"message": "hello"},
        content_type="application/json",
        **hdr,
    )
    assert r.status_code == 200
    turn = r.json()
    status_url = f"/embed/conversations/{cid}/turns/{turn['id']}/"
    assert client.get(status_url, **hdr).json()["status"] == "queued"
    assert (
        worker.run_turn(embed_host.ENQUEUED[-1] if embed_host.ENQUEUED else turn["id"])
        == "completed"
    )
    assert client.get(status_url, **hdr).json()["status"] == "completed"
    messages = client.get(f"/embed/conversations/{cid}/history/", **hdr).json()[
        "messages"
    ]
    assert [m["text"] for m in messages] == ["hello", "echo[0]: hello"]
    assert client.get(status_url, headers={"X-Principal": BOB}).status_code == 404
    assert client.post(status_url + "stop/", **hdr).json()["status"] == "completed"
    assert (
        client.get(f"/embed/conversations/{cid}/history/?limit=abc", **hdr).status_code
        == 400
    )


# --- concurrency (real row locks need PostgreSQL) ----------------------------


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor == "sqlite", reason="needs concurrent connections"
)
def test_concurrent_deliveries_claim_once():
    turn = submit(make())
    results = []

    def go():
        try:
            results.append(worker.run_turn(turn["id"]))
        finally:
            connection.close()

    threads = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == ["completed"] + ["skipped"] * 5
    assert len(embed_host.CALLS) == 1


# --- hardening: logging, malformed input, runtime_ref, lease ------------------


def test_hook_exception_text_is_never_logged(caplog, monkeypatch):
    caplog.set_level("DEBUG")

    def boom(*a, **k):
        raise RuntimeError("sk-HOOK-SECRET")

    with monkeypatch.context() as m:
        m.setattr(embed_host.Host, "scope", boom)
        with pytest.raises(NotFound):
            service.create_conversation(ALICE, engine_ref="fake")
    with monkeypatch.context() as m:
        m.setattr(embed_host.Host, "authorize", boom)
        with pytest.raises(NotFound):
            service.create_conversation(ALICE, engine_ref="fake")
    cid = make()
    monkeypatch.setattr(embed_host.Host, "enqueue", boom)
    submit(cid)
    assert "RuntimeError" in caplog.text
    assert "sk-HOOK-SECRET" not in caplog.text
    assert not [r for r in caplog.records if r.exc_info]


def test_view_exception_text_is_never_logged(client, monkeypatch, caplog):
    caplog.set_level("DEBUG")

    def boom(*a, **k):
        raise RuntimeError("sk-VIEW-SECRET")

    monkeypatch.setattr(service, "create_conversation", boom)
    r = client.post(
        "/embed/conversations/",
        data="{}",
        content_type="application/json",
        headers={"X-Principal": ALICE},
    )
    assert r.status_code == 500
    assert "sk-VIEW-SECRET" not in caplog.text + r.content.decode()
    assert not [x for x in caplog.records if x.exc_info]


@pytest.mark.parametrize("bad", ["nope", "123", "", "x" * 40, 5, None])
def test_malformed_ids_are_not_found_not_errors(bad):
    cid = make()
    turn = submit(cid)
    with pytest.raises(NotFound):
        service.history(ALICE, bad)
    with pytest.raises(NotFound):
        service.turn_status(ALICE, cid, bad)
    with pytest.raises(NotFound):
        service.request_stop(ALICE, cid, bad)
    with pytest.raises(NotFound):
        service.submit_turn(ALICE, bad, "hi")
    assert turn["id"]


@pytest.mark.parametrize("key", [5, ["a"], {"a": 1}, "bad key!", "k" * 200, b"x"])
def test_non_string_or_malformed_idempotency_keys_are_invalid(key):
    cid = make()
    with pytest.raises(InvalidRequest):
        service.submit_turn(ALICE, cid, "hi", idempotency_key=key)
    assert not EmbedTurn.objects.exists()


def test_views_return_4xx_for_malformed_input(client):
    hdr = {"headers": {"X-Principal": ALICE}}
    cid = make()
    r = client.post(
        f"/embed/conversations/{cid}/turns/",
        data='{"message": "hi", "idempotency_key": 5}',
        content_type="application/json",
        **hdr,
    )
    assert r.status_code == 400
    r = client.post(
        f"/embed/conversations/{cid}/turns/",
        data='{"message": "hi", "idempotency_key": ["x"]}',
        content_type="application/json",
        **hdr,
    )
    assert r.status_code == 400
    r = client.get("/embed/conversations/not-a-uuid/history/", **hdr)
    assert r.status_code in (400, 404)
    r = client.get(f"/embed/conversations/{cid}/turns/not-a-uuid/", **hdr)
    assert r.status_code in (400, 404)


def test_caller_cannot_choose_a_runtime_ref():
    with pytest.raises(InvalidRequest):
        service.create_conversation(
            ALICE, engine_ref="fake", runtime_ref="11111111-1111-1111-1111-111111111111"
        )
    assert not EmbedConversation.objects.exists()
    cid = service.create_conversation(ALICE, engine_ref="fake", runtime_ref="")["id"]
    assert EmbedConversation.objects.get(pk=cid).runtime_ref == ""


@pytest.mark.django_db(transaction=True)
def test_lease_is_renewed_during_one_long_engine_call(settings, monkeypatch):
    """No engine yield, no should_stop poll: the lease must still outlive it."""
    import time

    settings.ERGO_EMBED = {"LEASE_SECONDS": 1, "HEARTBEAT_SECONDS": 0.1}
    seen = {}

    def slow(request, control):
        time.sleep(2.5)  # > 2x the lease, with no should_stop() call
        seen["recover"] = worker.recover_stale()
        seen["live"] = EmbedTurn.objects.get(pk=request.turn_id).status
        return "slow reply"

    monkeypatch.setattr(embed_host.Host, "engines", lambda self: {"fake": slow})
    turn = submit(make())
    before = threading.active_count()
    assert worker.run_turn(turn["id"]) == "completed"
    assert seen["recover"] == {"requeued": 0, "failed": 0, "stopped": 0}
    assert seen["live"] == "running"
    assert EmbedMessage.objects.get(role="assistant").text == "slow reply"
    assert threading.active_count() <= before  # heartbeat thread is gone
    assert EmbedTurn.objects.get(pk=turn["id"]).lease_expires_at is None


@pytest.mark.django_db(transaction=True)
def test_a_recovered_turn_fences_out_the_old_workers_writes(settings, monkeypatch):
    settings.ERGO_EMBED = {"LEASE_SECONDS": 60}

    def raced(request, control):
        # another worker took over (what recover_stale + a new claim does)
        EmbedTurn.objects.filter(pk=request.turn_id).update(
            attempts=99, claimed_by="other"
        )
        return "stale reply"

    monkeypatch.setattr(embed_host.Host, "engines", lambda self: {"fake": raced})
    turn = submit(make())
    assert worker.run_turn(turn["id"]) == "skipped"
    assert not EmbedMessage.objects.filter(role="assistant").exists()
    row = EmbedTurn.objects.get(pk=turn["id"])
    assert row.status == "running" and row.claimed_by == "other"
