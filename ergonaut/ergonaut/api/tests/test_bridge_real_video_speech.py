"""Real read-only video/speech projections against the exact #452 table shapes (in-repo fakes).

The bridge reads the bot's tables through the real ``StorytimeBotQueueAdapter``: no tool run,
no ToolContext, no writes. Bot tool stand-ins write the fake tables the way the real tools do.
"""

# ruff: noqa: F811
from __future__ import annotations

import hashlib
import os

import pytest

from ergonaut.api.tests.bridge_table_fakes import MP4_BYTES, TableBackedAdapter, wav_bytes
from ergonaut.api.tests.test_studio_bridge_kinds import (
    _capture_sql_writes,
    _frame,
    _get,
    _opt_in,
    _post,
    _speech_body,
    _video_body,
    bridge_env,  # noqa: F401
)
from ergonaut.apps.bots.models import StudioBridgeArtifact, StudioBridgeIntent, StudioBridgeJob
from ergonaut.studio_bridge import kinds
from ergonaut.studio_bridge.config import BridgeError
from ergonaut.studio_bridge.queue_adapter import (
    FREE_COST_BASIS,
    StorytimeBotQueueAdapter,
    map_bot_state,
    override_queue_adapter,
)
from ergonaut.studio_bridge.queue_ids import queue_intent_id

pytestmark = pytest.mark.django_db


@pytest.fixture
def tb(bridge_env):
    adapter = TableBackedAdapter(bridge_env.adapter.root, bridge_env.bot)
    bridge_env.adapter = adapter
    with override_queue_adapter(adapter):
        yield adapter


def _video_job(env, tb, **intent):
    _opt_in(env)
    frame = _frame(env)
    job_id = _post(_video_body(frame, **intent), "idem-v").json()["job_id"]
    env.drain()
    return job_id, frame


def _speech_job(env, tb, n=1):
    _opt_in(env)
    job_id = _post(_speech_body(n=n), "idem-s").json()["job_id"]
    env.drain()
    return job_id


def _intent(job_id, wire):
    return StudioBridgeIntent.objects.get(job_id=job_id, intent_id=wire)


# -- end to end: enqueue -> authorize -> status -> verified artifact ------------------------------


def test_video_enqueue_authorize_status_and_verified_artifact(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    assert [c["tool"] for c in bridge_env.media_seen] == ["video_queue_enqueue", "video_queue_authorize_free"]
    label = StudioBridgeJob.objects.get(id=job_id).source_job_label
    row = tb.row(kinds.VIDEO, "vid-1")
    assert row.approval and tb.tables["VideoJobEvent"].rows[0].evidence["source"]["job"] == label
    data = _get(f"/jobs/{job_id}").json()
    assert data["kind"] == "video" and data["status"] == "authorized_free" and data["authorized_free"] is True
    assert data["intents"][0]["state"] == "queued"
    tb.row(kinds.VIDEO, "vid-1").state = "running"
    tb.row(kinds.VIDEO, "vid-1").remote_job_id = "vj_0001"
    data = _get(f"/jobs/{job_id}").json()
    assert data["status"] == "in_progress" and data["intents"][0]["provider_ref"] == "vj_0001"
    tb.complete_video("vid-1", audio=[])
    data = _get(f"/jobs/{job_id}").json()
    assert data["status"] == "completed"
    art = data["artifacts"][0]
    assert (art["content_type"], art["has_audio"], art["size_bytes"]) == ("video/mp4", False, len(MP4_BYTES))
    assert art["sha256"] == hashlib.sha256(MP4_BYTES).hexdigest()
    got = _get(f"/jobs/{job_id}/artifacts/{art['artifact_id']}")
    assert got.status_code == 200 and got.streaming
    assert hashlib.sha256(b"".join(got.streaming_content)).hexdigest() == art["sha256"]
    stored = StudioBridgeArtifact.objects.get(id=art["artifact_id"])
    assert stored.storage_relpath == f"video-queue/title-e/ep01/{queue_intent_id('vid-1')}.mp4"  # relative, contained
    assert tb.real_reads > 0


def test_speech_enqueue_authorize_status_and_verified_artifact(bridge_env, tb):
    job_id = _speech_job(bridge_env, tb)
    assert [c["tool"] for c in bridge_env.media_seen] == [
        "ryan_speech_queue_enqueue",
        "ryan_speech_queue_authorize_free",
    ]
    data = _get(f"/jobs/{job_id}").json()
    # authorized, but the scope's drain is not enabled: the bot's own pause state is surfaced
    assert data["status"] == "paused" and data["authorized_free"] is True
    assert data["cost_basis"] == FREE_COST_BASIS
    tb.complete_speech("sp-1")
    data = _get(f"/jobs/{job_id}").json()
    assert data["status"] == "completed"
    art = data["artifacts"][0]
    assert (art["content_type"], art["duration_ms"], art["size_bytes"]) == ("audio/wav", 100, len(wav_bytes()))
    got = _get(f"/jobs/{job_id}/artifacts/{art['artifact_id']}")
    assert hashlib.sha256(b"".join(got.streaming_content)).hexdigest() == art["sha256"]
    assert StudioBridgeArtifact.objects.get(id=art["artifact_id"]).storage_relpath.startswith("speech-queue/")


def test_speech_auto_drain_enabled_unpauses(bridge_env, tb):
    _opt_in(bridge_env, auto_drain_enabled=True)
    body = _speech_body()
    body["enable_auto_drain"] = True
    job_id = _post(body, "idem-auto").json()["job_id"]
    bridge_env.drain()
    data = _get(f"/jobs/{job_id}").json()
    assert data["auto_drain_enabled"] is True and data["status"] == "authorized_free"


# -- state mapping ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bot_state", "intent_state", "job_status", "reconcile"),
    [
        ("queued", "queued", "authorized_free", False),
        ("submitting", "submitting", "in_progress", False),
        ("submitted", "submitted", "in_progress", False),
        ("running", "running", "in_progress", False),
        ("downloading", "downloading", "in_progress", False),
        ("cancel_requested", "cancel_requested", "in_progress", False),
        ("failed", "failed", "failed", False),
        ("cancelled", "cancelled", "failed", False),
        ("ambiguous", "ambiguous", "uncertain", True),
        ("remote_missing", "remote_missing", "uncertain", True),
        ("download_failed", "download_failed", "uncertain", True),
        ("surprise", "unknown", "uncertain", True),
        ("", "unknown", "uncertain", True),
    ],
)
@pytest.mark.parametrize("kind", [kinds.VIDEO, kinds.SPEECH])
def test_state_mapping(bridge_env, tb, kind, bot_state, intent_state, job_status, reconcile):
    if kind == kinds.VIDEO:
        job_id, _ = _video_job(bridge_env, tb)
        wire = "vid-1"
    else:
        job_id, wire = _speech_job(bridge_env, tb), "sp-1"
        tb.tables["SpeechQueueControl"].add(project="title-e", episode="ep01", enabled=True, reason="")
    tb.row(kind, wire).state = bot_state
    data = _get(f"/jobs/{job_id}").json()
    assert data["status"] == job_status
    intent = _intent(job_id, wire)
    assert intent.state == intent_state and intent.reconciliation_required is reconcile
    assert not StudioBridgeArtifact.objects.filter(intent=intent).exists()


def test_map_bot_state_unit():
    assert map_bot_state("done") == "done" and map_bot_state(None) == "unknown" and map_bot_state("x") == "unknown"


# -- video artifact selection and audio evidence --------------------------------------------------


@pytest.mark.parametrize(
    ("audio", "expected"),
    [([], False), (["aac"], True), (None, None), ("aac", None)],
)
def test_video_has_audio_only_from_probe_evidence(bridge_env, tb, audio, expected):
    job_id, _ = _video_job(bridge_env, tb)
    row = tb.complete_video("vid-1", audio=[])
    row.probe = {} if audio is None else {"audio": audio}
    assert _get(f"/jobs/{job_id}").json()["artifacts"][0]["has_audio"] is expected


def test_raw_mp4_preferred_over_derivative(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    tb.complete_video("vid-1", audio=["aac"], derivative=MP4_BYTES + b"trim")
    art = _get(f"/jobs/{job_id}").json()["artifacts"][0]
    assert art["sha256"] == hashlib.sha256(MP4_BYTES).hexdigest() and art["has_audio"] is True


def test_derivative_only_is_silent_never_audio(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    trimmed = MP4_BYTES + b"trim"
    row = tb.complete_video("vid-1", audio=["aac"], derivative=trimmed)
    row.output, row.sha256 = "", ""
    art = _get(f"/jobs/{job_id}").json()["artifacts"][0]
    assert art["sha256"] == hashlib.sha256(trimmed).hexdigest() and art["has_audio"] is False


# -- refusals: nothing unverified is ever adopted -------------------------------------------------


def _expect_unverified(job_id, wire):
    data = _get(f"/jobs/{job_id}").json()
    assert data["status"] == "uncertain" and data["artifacts"] == []
    intent = _intent(job_id, wire)
    assert intent.reconciliation_required and not StudioBridgeArtifact.objects.filter(intent=intent).exists()


def test_video_output_outside_artifact_root(bridge_env, tb, tmp_path):
    job_id, _ = _video_job(bridge_env, tb)
    row = tb.complete_video("vid-1")
    outside = tmp_path / "elsewhere.mp4"
    outside.write_bytes(MP4_BYTES)
    row.output = str(outside)
    _expect_unverified(job_id, "vid-1")


def test_video_output_dotdot_escape(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    row = tb.complete_video("vid-1")
    row.output = str(tb.root / "video-queue" / ".." / ".." / "x.mp4")
    _expect_unverified(job_id, "vid-1")


def test_video_symlink_output_refused(bridge_env, tb, tmp_path):
    job_id, _ = _video_job(bridge_env, tb)
    row = tb.complete_video("vid-1")
    target = tmp_path / "real.mp4"
    target.write_bytes(MP4_BYTES)
    os.unlink(row.output)
    os.symlink(target, row.output)
    _expect_unverified(job_id, "vid-1")


@pytest.mark.parametrize("sha", ["", "zz", "0" * 64])
def test_video_bad_or_wrong_hash(bridge_env, tb, sha):
    job_id, _ = _video_job(bridge_env, tb)
    tb.complete_video("vid-1").sha256 = sha
    _expect_unverified(job_id, "vid-1")


def test_video_size_disagreement(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    tb.complete_video("vid-1").size_bytes = len(MP4_BYTES) + 1
    _expect_unverified(job_id, "vid-1")


def test_video_not_an_mp4_header(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    tb.complete_video("vid-1", raw=b"not an mp4 at all" * 20)
    _expect_unverified(job_id, "vid-1")


def test_video_done_without_output(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    row = tb.complete_video("vid-1")
    row.output = ""
    _expect_unverified(job_id, "vid-1")


def test_video_wrong_lane_or_route_not_adopted(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    tb.complete_video("vid-1").route = "runpod"
    _expect_unverified(job_id, "vid-1")


def test_video_fingerprint_drift_needs_reconciliation(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    _get(f"/jobs/{job_id}")  # first observation pins the fingerprint
    tb.row(kinds.VIDEO, "vid-1").prompt_sha256 = "e" * 64
    tb.complete_video("vid-1")
    _expect_unverified(job_id, "vid-1")


@pytest.mark.parametrize("rate", [22050, 48000])
def test_speech_wrong_sample_rate_row(bridge_env, tb, rate):
    job_id = _speech_job(bridge_env, tb)
    tb.complete_speech("sp-1", rate=rate)
    _expect_unverified(job_id, "sp-1")


def test_speech_wav_header_not_24k_mono_pcm16(bridge_env, tb):
    job_id = _speech_job(bridge_env, tb)
    tb.complete_speech("sp-1", data=wav_bytes(rate=16000))  # row claims 24 kHz; the file says otherwise
    _expect_unverified(job_id, "sp-1")


def test_speech_hash_and_size_mismatch(bridge_env, tb):
    job_id = _speech_job(bridge_env, tb)
    tb.complete_speech("sp-1").bytes = 5
    _expect_unverified(job_id, "sp-1")
    tb.row(kinds.SPEECH, "sp-1").bytes = len(wav_bytes())
    tb.row(kinds.SPEECH, "sp-1").sha256 = "0" * 64
    _expect_unverified(job_id, "sp-1")


def test_speech_output_outside_root_and_wrong_suffix(bridge_env, tb, tmp_path):
    job_id = _speech_job(bridge_env, tb)
    row = tb.complete_speech("sp-1")
    row.output = str(tmp_path / "x.wav")
    _expect_unverified(job_id, "sp-1")
    row.output = row.output.replace(".wav", ".mp3")
    _expect_unverified(job_id, "sp-1")


def test_foreign_source_job_not_adopted(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    tb.tables["VideoJobEvent"].rows[0].evidence["source"]["job"] = "studio-bridge:someone-else"
    tb.complete_video("vid-1")
    _expect_unverified(job_id, "vid-1")


def _free(tb, kind, wire, job):
    row = tb.row(kind, wire)
    return StorytimeBotQueueAdapter().read_status(
        tb.bot, project="title-e", episode="ep01", intent_ids=[row.intent_id], job=job, kind=kind
    )["free_authorization"]


NOT_AUTHORIZED = {"authorized": False, "authorization_id": "", "cost_basis": ""}


def test_video_authorization_projection_refusals(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    label = StudioBridgeJob.objects.get(id=job_id).source_job_label
    assert _free(tb, "video", "vid-1", label)["authorized"] is True
    assert _free(tb, "video", "vid-1", label)["cost_basis"] == "ryan_hosted_free"
    assert _free(tb, "video", "vid-1", "studio-bridge:other") == NOT_AUTHORIZED  # other source job
    events, row = tb.tables["VideoJobEvent"], tb.row(kinds.VIDEO, "vid-1")
    approval = events.rows[-1]
    approval.evidence["free_authorization"]["cost_basis"] = "paid"
    assert _free(tb, "video", "vid-1", label) == NOT_AUTHORIZED
    approval.evidence["free_authorization"].update(cost_basis="ryan_hosted_free", members={"x": {}})
    assert _free(tb, "video", "vid-1", label) == NOT_AUTHORIZED  # intent not a member
    approval.evidence["free_authorization"]["members"] = {row.intent_id: {}}
    row.approval = ""  # never approved / revoked while queued
    assert _free(tb, "video", "vid-1", label) == NOT_AUTHORIZED
    row.approval = "exact free video authorization"
    assert _free(tb, "video", "vid-1", label)["authorized"] is True
    events.add(job=row, note="free authorization revoked", evidence={})
    assert _free(tb, "video", "vid-1", label) == NOT_AUTHORIZED


def test_speech_authorization_projection_refusals(bridge_env, tb):
    job_id = _speech_job(bridge_env, tb)
    label = StudioBridgeJob.objects.get(id=job_id).source_job_label
    row = tb.row(kinds.SPEECH, "sp-1")
    assert _free(tb, "speech", "sp-1", label)["authorized"] is True
    assert _free(tb, "speech", "sp-1", "studio-bridge:other") == NOT_AUTHORIZED
    row.authorization["revoked"] = True
    assert _free(tb, "speech", "sp-1", label) == NOT_AUTHORIZED
    row.authorization.update(revoked=False, cost_basis="paid")
    assert _free(tb, "speech", "sp-1", label) == NOT_AUTHORIZED
    row.authorization.update(cost_basis=FREE_COST_BASIS, members={"someone-else": {}})
    assert _free(tb, "speech", "sp-1", label) == NOT_AUTHORIZED
    row.authorization = {}
    assert _free(tb, "speech", "sp-1", label) == NOT_AUTHORIZED


# -- the projection itself is read-only and exact-id ----------------------------------------------


def test_read_status_is_exact_ids_only_and_never_writes(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    tb.tables["VideoJob"].add(
        **{**{k: v for k, v in tb.row(kinds.VIDEO, "vid-1").__dict__.items() if k != "pk"}, "intent_id": "stb_other"}
    )
    before = [dict(r.__dict__) for r in tb.tables["VideoJob"].rows]
    status = StorytimeBotQueueAdapter().read_status(
        tb.bot,
        project="title-e",
        episode="ep01",
        intent_ids=[queue_intent_id("vid-1")],
        job=StudioBridgeJob.objects.get(id=job_id).source_job_label,
        kind="video",
    )
    assert [r["intent_id"] for r in status["jobs"]] == [queue_intent_id("vid-1")]
    assert before == [dict(r.__dict__) for r in tb.tables["VideoJob"].rows]


def test_speech_status_reports_global_blocker_and_scope_pause(bridge_env, tb):
    _speech_job(bridge_env, tb)
    row = tb.row(kinds.SPEECH, "sp-1")
    row.state = "ambiguous"
    status = StorytimeBotQueueAdapter().read_status(
        tb.bot, project="title-e", episode="ep01", intent_ids=[row.intent_id], job="x", kind="speech"
    )
    assert status["blocked_for_reconciliation"] is True and status["paused"] is True
    assert status["max_in_flight"] == 1 and status["jobs"][0]["state"] == "ambiguous"


def test_video_queue_control_pause_is_surfaced(bridge_env, tb):
    job_id, _ = _video_job(bridge_env, tb)
    ctl = tb.tables["VideoQueueControl"].rows[0]
    ctl.paused, ctl.pause_reason = True, "Ryan daily limit"
    data = _get(f"/jobs/{job_id}").json()
    assert data["status"] == "paused" and data["pause_reason"] == "Ryan daily limit"


def test_real_adapter_writes_still_fail_closed():
    adapter = StorytimeBotQueueAdapter()
    for call in (
        lambda: adapter.enqueue(None, items_json="[]", job="j", kind="video"),
        lambda: adapter.authorize_free(None, project="p", episode="e", intent_ids_json="[]", job="j", kind="speech"),
        lambda: adapter.set_auto(None, project="p", episode="e", enabled=True, reason="r", kind="speech"),
    ):
        with pytest.raises(BridgeError) as exc:
            call()
        assert exc.value.code == "service_actor_policy_unsupported"


# -- capability preflight: absent tools/tables keep the kind closed, zero writes ------------------


class _Tools:
    def __init__(self, *names):
        self.tools = [type("T", (), {"name": n, "function": None})() for n in names]


class _Bot:
    def __init__(self, tools, tables):
        self.tool_modules = [_Tools(*tools)]
        self._tables = set(tables)

    def table(self, name):
        if name not in self._tables:
            raise LookupError(name)
        return object()


@pytest.mark.parametrize("kind", [kinds.VIDEO, kinds.SPEECH])
def test_preflight_passes_with_tools_and_tables(kind):
    from ergonaut.studio_bridge.queue_adapter import KIND_TABLES

    spec = kinds.spec_for(kind)
    bot = _Bot(spec.always_required + tuple(spec.tools), KIND_TABLES[kind])
    StorytimeBotQueueAdapter().preflight(bot, required_tools=tuple(spec.tools), kind=kind)


@pytest.mark.parametrize("kind", [kinds.VIDEO, kinds.SPEECH])
def test_preflight_closed_without_tables_or_tools(kind):
    from ergonaut.studio_bridge.queue_adapter import KIND_TABLES

    spec = kinds.spec_for(kind)
    adapter = StorytimeBotQueueAdapter()
    full_tools, full_tables = spec.always_required + tuple(spec.tools), KIND_TABLES[kind]
    cases = [_Bot(full_tools, full_tables[1:]), _Bot(full_tools, ()), object(), None]
    cases += [_Bot([t for t in full_tools if t != missing], full_tables) for missing in spec.always_required]
    for bot in cases:
        with pytest.raises(BridgeError) as exc:
            adapter.preflight(bot, kind=kind)
        assert (exc.value.status_code, exc.value.code) == (503, "kind_unavailable")
    for bot in (_Bot(full_tools, ()), object(), None):  # status reads need the tables too
        with pytest.raises(BridgeError) as exc:
            adapter.read_status(bot, project="p", episode="e", intent_ids=["x"], job="j", kind=kind)
        assert exc.value.code == "kind_unavailable"


def test_preflight_unknown_tool_not_on_allowlist():
    from ergonaut.studio_bridge.queue_adapter import KIND_TABLES

    bot = _Bot(["video_queue_approve"], KIND_TABLES["video"])
    with pytest.raises(BridgeError) as exc:
        StorytimeBotQueueAdapter().preflight(bot, required_tools=("video_queue_approve",), kind="video")
    assert exc.value.code == "tool_not_allowed"


def test_submit_closed_when_bot_lacks_video_tables_zero_writes(bridge_env, tb):
    _opt_in(bridge_env)
    frame = _frame(bridge_env)
    for name in ("VideoJob", "VideoJobEvent", "VideoQueueControl"):
        del tb.tables[name]
    resp, writes = _capture_sql_writes(lambda: _post(_video_body(frame), "idem-notables"))
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "kind_unavailable"
    assert writes == [] and tb.enqueue_calls_by_kind == ["image"]


def test_submit_closed_when_bot_lacks_speech_table_zero_writes(bridge_env, tb):
    _opt_in(bridge_env)
    del tb.tables["SpeechQueueControl"]
    resp, writes = _capture_sql_writes(lambda: _post(_speech_body(), "idem-nospeech"))
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "kind_unavailable"
    assert writes == []


def test_submit_closed_when_bot_lacks_required_tool_zero_writes(bridge_env, monkeypatch):
    _opt_in(bridge_env)
    adapter = TableBackedAdapter(bridge_env.adapter.root, bridge_env.bot)
    bridge_env.adapter = adapter
    real = adapter.real

    def no_authorize(bot, *, name):
        return name != "ryan_speech_queue_authorize_free"

    monkeypatch.setattr(real, "_has_tool", lambda bot, name: no_authorize(bot, name=name))
    with override_queue_adapter(adapter):
        resp, writes = _capture_sql_writes(lambda: _post(_speech_body(), "idem-notool"))
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "kind_unavailable"
    assert writes == [] and StudioBridgeJob.objects.count() == 0
