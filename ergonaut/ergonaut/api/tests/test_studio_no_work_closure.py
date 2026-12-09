"""Closure, fence and successor against the real Storytime bot on real PostgreSQL, no providers."""

from __future__ import annotations

import io
import json

import pytest
from django.core.management import CommandError, call_command

from ergonaut.api.tests.studio_closure_support import INTENT, PROJECT, no_network, studio  # noqa: F401
from ergonaut.apps.bots.models import StudioBridgeClosure, StudioBridgeJob
from ergonaut.studio_bridge.closure import LABEL, ClosureRefused, close_no_work
from ergonaut.studio_bridge.queue_ids import queue_intent_id

ENQUEUE = "ryan_image_queue_enqueue"


def _names(call):
    return {tool["name"] for tool in call["tools"]}


def _close(studio, job, **kwargs):  # noqa: F811
    dry = close_no_work(job_id=str(job.pk), bot=studio.bot)
    return close_no_work(
        job_id=str(job.pk),
        bot=studio.bot,
        apply=True,
        operator="test-operator",
        authorization_ref="test-authorization",
        expect_digest=dry["evidence_sha256"],
        **kwargs,
    )


def test_service_turn_is_offered_and_runs_the_real_enqueue_tool(studio):  # noqa: F811
    studio.client.mode = "follow"
    response = studio.submit()
    assert response.status_code == 201, response.content
    first = studio.client.calls[0]
    assert ENQUEUE in _names(first), sorted(_names(first))
    schema = next(t for t in first["tools"] if t["name"] == ENQUEUE)
    assert set(schema["input_schema"]["properties"]) == {"items_json", "job"}
    # Only the planned tool of the image skill: nothing else of it, paid approval included.
    assert not {n for n in _names(first) if "image_queue" in n} - {ENQUEUE}
    rows = list(studio.table("ImageJob").objects.all())
    assert [r.intent_id for r in rows] == [queue_intent_id(INTENT)]
    assert rows[0].state == "queued"
    status = studio.status(response.json()["job_id"]).json()
    assert status["status"] == "enqueued", status
    assert studio.reviewer.calls
    assert studio.network == []


def test_authorized_service_turn_is_offered_exactly_the_planned_tools(studio, settings):  # noqa: F811
    policy = json.loads(settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON)
    policy["account_bindings"]["studio_user:lee"]["approved_projects"][PROJECT]["auto_authorize_free"] = True
    settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(policy)
    studio.client.mode = "follow"
    response = studio.submit(authorize_free=True)
    assert response.status_code == 201, response.content
    planned = {ENQUEUE, "ryan_image_queue_authorize_free"}
    for call in studio.client.calls:
        assert {n for n in _names(call) if "image_queue" in n} == planned
    assert studio.table("RyanImageApproval").objects.count() == 1
    assert studio.status(response.json()["job_id"]).json()["authorized_free"] is True


def test_other_sessions_get_no_extra_tools(studio):  # noqa: F811
    from asgiref.sync import async_to_sync

    session = async_to_sync(studio.bot.create_session)(studio.lee, title="owner thread")
    toolkit = studio.bot.skillset(session)
    assert toolkit.offered == frozenset()


def test_stalled_job_closes_and_stays_closed(studio):  # noqa: F811
    job = studio.stalled()
    intent_id = INTENT

    dry = close_no_work(job_id=str(job.pk), bot=studio.bot)
    assert dry["status"] == "dry_run" and dry["label"] == LABEL
    job.refresh_from_db()
    assert job.status == "uncertain"
    assert not StudioBridgeClosure.objects.exists()
    assert not studio.table("ClosedQueueIntent").objects.exists()
    # The digest is stable across status syncs.
    studio.status(job.pk)
    assert close_no_work(job_id=str(job.pk), bot=studio.bot)["evidence_sha256"] == dry["evidence_sha256"]
    assert [c["name"] for c in dry["evidence"]["calls"][0]["tool_calls"]] == ["ergo_skill_load", "send_reply"]

    result = _close(studio, job)
    assert result["status"] == "closed"
    closure = StudioBridgeClosure.objects.get()
    assert closure.evidence_sha256 == dry["evidence_sha256"]
    assert (closure.operator, closure.authorization_ref) == ("test-operator", "test-authorization")
    assert studio.table("ClosedQueueIntent").objects.get().intent_id == queue_intent_id(intent_id)

    model_calls = len(studio.client.calls)
    view = studio.status(job.pk).json()
    assert view["status"] == "closed_no_work"
    assert view["reconciliation_required"] is False
    assert view["closure"]["label"] == LABEL
    assert view["intents"][0] | {"state": "closed_no_work", "closed_out": True} == view["intents"][0]
    replay = studio.submit()
    assert replay.status_code == 200, replay.content
    assert replay.json()["status"] == "closed_no_work" and replay.json()["job_id"] == str(job.pk)
    assert studio.dispatched == studio.dispatched[:1]
    assert len(studio.client.calls) == model_calls
    new_key = studio.submit(key="another-key")
    assert new_key.status_code == 409
    assert new_key.json()["error"]["code"] == "intent_closed"
    assert StudioBridgeJob.objects.count() == 1


def test_lost_ack_retry_and_stale_or_missing_inputs(studio):  # noqa: F811
    job = studio.stalled()
    dry = close_no_work(job_id=str(job.pk), bot=studio.bot)
    good = {"operator": "op", "authorization_ref": "ref", "expect_digest": dry["evidence_sha256"]}
    for broken, code in (
        ({"authorization_ref": ""}, "authorization_required"),
        ({"operator": " "}, "operator_required"),
        ({"expect_digest": ""}, "digest_required"),
        ({"expect_digest": "0" * 64}, "stale_digest"),
    ):
        with pytest.raises(ClosureRefused) as refused:
            close_no_work(job_id=str(job.pk), bot=studio.bot, apply=True, **{**good, **broken})
        assert refused.value.code == code
    assert not StudioBridgeClosure.objects.exists()
    first = close_no_work(job_id=str(job.pk), bot=studio.bot, apply=True, **good)
    again = close_no_work(job_id=str(job.pk), bot=studio.bot, apply=True, **good)
    assert again["status"] == "already_closed" and again["closure_id"] == first["closure_id"]
    assert StudioBridgeClosure.objects.count() == 1
    with pytest.raises(ClosureRefused) as refused:
        close_no_work(job_id=str(job.pk), bot=studio.bot, apply=True, **{**good, "authorization_ref": "other"})
    assert refused.value.code == "already_closed"


def test_operator_command_is_dry_run_by_default(studio):  # noqa: F811
    job = studio.stalled()
    out = io.StringIO()
    call_command("studio_close_no_work", job=str(job.pk), stdout=out)
    dry = json.loads(out.getvalue())
    assert dry["status"] == "dry_run" and not StudioBridgeClosure.objects.exists()
    args = {"job": str(job.pk), "apply": True, "operator": "op", "authorization": "ref"}
    with pytest.raises(CommandError, match="digest_required"):
        call_command("studio_close_no_work", **args, stdout=io.StringIO())
    with pytest.raises(CommandError, match="unknown_job"):
        call_command("studio_close_no_work", job="not-a-job", stdout=io.StringIO())
    out = io.StringIO()
    call_command("studio_close_no_work", **args, expect_digest=dry["evidence_sha256"], stdout=out)
    assert json.loads(out.getvalue())["status"] == "closed"
