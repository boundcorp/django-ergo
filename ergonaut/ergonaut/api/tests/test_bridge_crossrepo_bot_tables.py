"""Pair the bridge with the REAL Storytime video/speech tools and tables of ergo-bots PR #452.

Path based: set ``ERGO_BOTS_452_CHECKOUT`` (default: the review checkout on this devbox). Skipped
with a clear reason when that checkout is unavailable. The checkout is only read (import-only;
run with PYTHONDONTWRITEBYTECODE=1). Tables are created in the isolated test database, the real
tools run with the bridge's sealed service turn, a fake provider/no provider is called, and the
bridge's real read-only projection then yields the verified artifact.
"""

# ruff: noqa: F811, F401
from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ergonaut.api.tests.bridge_table_fakes import MP4_BYTES, wav_bytes
from ergonaut.api.tests.test_studio_render_bridge import bridge_env  # noqa: F401  (fixture re-export)

CHECKOUT = Path(
    os.environ.get("ERGO_BOTS_452_CHECKOUT", "/home/dev/orca/workspaces/ergo-bots/ergo-bots-452-review-0a2c94b")
)
STORYTIME = CHECKOUT / "storytime"
pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        not (STORYTIME / "tables.py").is_file() or not (STORYTIME / "tools" / "speech_queue.py").is_file(),
        reason=f"ergo-bots #452 checkout unavailable at {CHECKOUT} (set ERGO_BOTS_452_CHECKOUT)",
    ),
]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def storytime_tables():
    from django_ergo.bots.tables import _LOADING

    token = _LOADING.set("ergo_bot_storytime")
    try:
        return _load("crossrepo_storytime_tables", STORYTIME / "tables.py")
    finally:
        _LOADING.reset(token)


def _imports():
    from django_ergo.bots import policy_review, service_intake
    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.structured import current_call

    from ergonaut.api.tests.test_studio_bridge_kinds import (
        _admitted_row,
        _frame,
        _get,
        _opt_in,
        _speech_body,
        _video_body,
    )
    from ergonaut.studio_bridge.intake import sealed_plan_for_actor

    return locals()


class _RealRows:
    """The bridge's own real adapter, flagged fixture only because the job was admitted under the
    test harness's fixture adapter (this changes the artifact_kind label, nothing else)."""

    @staticmethod
    def make():
        from ergonaut.studio_bridge.queue_adapter import StorytimeBotQueueAdapter

        class Adapter(StorytimeBotQueueAdapter):
            is_fixture = True

        return Adapter()


def _create(connection, models):
    with connection.schema_editor() as editor:
        for model in models:
            editor.create_model(model)


def _drop(connection, models):
    with connection.schema_editor() as editor:
        for model in reversed(models):
            editor.delete_model(model)


def _sealed_ctx(m, env, key, body):
    row = m["_admitted_row"](env, key, body)
    envelope = m["service_intake"].envelope_for_request(row)
    ctx = m["ToolContext"](bot=env.bot, session=row.session, user=row.session.user, turn=envelope)
    actor = m["policy_review"].verified_actor(ctx)
    assert actor and actor.kind == "service"
    calls = m["sealed_plan_for_actor"](actor)
    assert env.drain() == ["completed"]
    call = m["StructuredCall"].objects.filter(session=row.session).order_by("-created_at").first()
    return row, ctx, calls, call


def test_real_bot_video_enqueue_authorize_status_verified_artifact(bridge_env, storytime_tables, monkeypatch):
    from django.db import connection

    from ergonaut.apps.bots.models import StudioBridgeIntent, StudioBridgeJob
    from ergonaut.studio_bridge.queue_adapter import override_queue_adapter

    m = _imports()
    video = _load("crossrepo_video_queue", STORYTIME / "tools" / "video_queue.py")
    t = storytime_tables
    models = [t.VideoJob, t.VideoJobEvent, t.VideoQueueControl, t.VideoTitleIdentity]
    m["_opt_in"](bridge_env)
    frame = m["_frame"](bridge_env)
    row, ctx, calls, call = _sealed_ctx(m, bridge_env, "xrepo-video", m["_video_body"](frame))
    assert [c["tool"] for c in calls] == ["video_queue_enqueue", "video_queue_authorize_free"]
    _create(connection, models)
    try:
        names = {model.__name__: model for model in models}
        ctx.table = names.__getitem__
        t.VideoTitleIdentity.objects.create(
            slug="title-e", aliases=[], chapters={"ep01": ["ep01"]}, approval="fixture reviewed"
        )
        monkeypatch.setattr(bridge_env.bot, "table", names.__getitem__, raising=False)
        plugin = bridge_env.bot.plugin
        root = bridge_env.adapter.root
        monkeypatch.setattr(
            bridge_env.bot, "plugin", lambda n: SimpleNamespace(root=root) if n == "local_shell" else plugin(n)
        )
        bound = m["current_call"].set(call)
        try:
            created = video.video_queue_enqueue(ctx, **calls[0]["arguments"])["created"]
            assert video.video_queue_authorize_free(ctx, **calls[1]["arguments"])["authorized"] == created
        finally:
            m["current_call"].reset(bound)
        job_id = str(StudioBridgeJob.objects.get(kind="video").id)
        # The harness admitted the job under its fixture queue, which pinned fixture fingerprints; the
        # real projection computes its own, so clear the pin (swapping adapters mid-job is harness-only).
        StudioBridgeIntent.objects.filter(job_id=job_id).update(queue_fingerprint="")
        with override_queue_adapter(_RealRows.make()):
            data = m["_get"](f"/jobs/{job_id}").json()
            # the lane is paused ("not activated") until an operator activates it: surfaced, not hidden
            assert data["status"] == "paused" and data["authorized_free"] is True, data
            assert data["pause_reason"] == "not activated"
            t.VideoQueueControl.objects.update_or_create(
                lane="ryan_minimax", defaults={"paused": False, "pause_reason": ""}
            )
            assert m["_get"](f"/jobs/{job_id}").json()["status"] == "authorized_free"
            # what the bot's drain records on success: absolute output, hash, size, ffprobe evidence
            saved = t.VideoJob.objects.get(intent_id=created[0])
            out = root / "video-queue" / saved.project / (saved.episode or "-") / f"{saved.intent_id}.mp4"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(MP4_BYTES)
            saved.state, saved.remote_job_id, saved.output = "done", "vj_cross_1", str(out)
            saved.sha256, saved.size_bytes = hashlib.sha256(MP4_BYTES).hexdigest(), len(MP4_BYTES)
            saved.probe = {"codec": "h264", "width": 540, "height": 960, "duration_s": 5.0, "audio": []}
            saved.save()
            data = m["_get"](f"/jobs/{job_id}").json()
            assert data["status"] == "completed", data
            art = data["artifacts"][0]
            assert (art["content_type"], art["has_audio"], art["size_bytes"]) == ("video/mp4", False, len(MP4_BYTES))
            got = m["_get"](f"/jobs/{job_id}/artifacts/{art['artifact_id']}")
            assert hashlib.sha256(b"".join(got.streaming_content)).hexdigest() == art["sha256"] == saved.sha256
    finally:
        _drop(connection, models)


def test_real_bot_speech_enqueue_authorize_auto_status_verified_artifact(bridge_env, storytime_tables, monkeypatch):
    from django.db import connection

    from ergonaut.apps.bots.models import StudioBridgeIntent, StudioBridgeJob
    from ergonaut.studio_bridge.queue_adapter import override_queue_adapter

    m = _imports()
    speech = _load("crossrepo_speech_queue", STORYTIME / "tools" / "speech_queue.py")
    t = storytime_tables
    models = [t.Episode, t.SpeechJob, t.SpeechQueueFence, t.SpeechQueueControl]
    m["_opt_in"](bridge_env, auto_drain_enabled=True)
    body = m["_speech_body"]()
    body["enable_auto_drain"] = True
    row, ctx, calls, call = _sealed_ctx(m, bridge_env, "xrepo-speech", body)
    assert [c["tool"] for c in calls] == [
        "ryan_speech_queue_enqueue",
        "ryan_speech_queue_authorize_free",
        "ryan_speech_queue_auto",
    ]
    _create(connection, models)
    try:
        names = {model.__name__: model for model in models}
        ctx.table = names.__getitem__
        t.Episode.objects.create(project="title-e", key="ep01")
        monkeypatch.setattr(bridge_env.bot, "table", names.__getitem__, raising=False)
        root = bridge_env.adapter.root
        plugin = bridge_env.bot.plugin
        monkeypatch.setattr(
            bridge_env.bot, "plugin", lambda n: SimpleNamespace(root=root) if n == "local_shell" else plugin(n)
        )
        bound = m["current_call"].set(call)
        try:
            created = speech.ryan_speech_queue_enqueue(ctx, **calls[0]["arguments"])["created"]
            assert speech.ryan_speech_queue_authorize_free(ctx, **calls[1]["arguments"])["authorized"] == created
            assert speech.ryan_speech_queue_auto(ctx, **calls[2]["arguments"])["enabled"]
        finally:
            m["current_call"].reset(bound)
        job_id = str(StudioBridgeJob.objects.get().id)
        # The harness admitted the job under its fixture queue, which pinned fixture fingerprints; the
        # real projection computes its own, so clear the pin (swapping adapters mid-job is harness-only).
        StudioBridgeIntent.objects.filter(job_id=job_id).update(queue_fingerprint="")
        with override_queue_adapter(_RealRows.make()):
            data = m["_get"](f"/jobs/{job_id}").json()
            assert data["status"] == "authorized_free" and data["authorized_free"] is True, data
            assert data["auto_drain_enabled"] is True
            saved = t.SpeechJob.objects.get(intent_id=created[0])
            wav = wav_bytes()
            digest = hashlib.sha256(wav).hexdigest()
            out = root / "speech-queue" / saved.project / saved.episode / f"{saved.intent_id}-{digest}.wav"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(wav)
            saved.state, saved.provider_ref, saved.output, saved.sha256 = "done", "sj_cross_1", str(out), digest
            saved.bytes, saved.duration_s, saved.sample_rate, saved.channels = len(wav), 0.1, 24000, 1
            saved.save()
            data = m["_get"](f"/jobs/{job_id}").json()
            assert data["status"] == "completed", data
            art = data["artifacts"][0]
            assert (art["content_type"], art["duration_ms"], art["size_bytes"]) == ("audio/wav", 100, len(wav))
            got = m["_get"](f"/jobs/{job_id}/artifacts/{art['artifact_id']}")
            assert hashlib.sha256(b"".join(got.streaming_content)).hexdigest() == digest
    finally:
        _drop(connection, models)
