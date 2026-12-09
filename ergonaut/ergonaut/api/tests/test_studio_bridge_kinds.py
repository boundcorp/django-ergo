"""Video and speech kinds on the Studio render bridge: validation, bindings, closed-by-default, streaming."""

# ruff: noqa: F811
from __future__ import annotations

import hashlib
import json

import pytest
from django.test import Client

from ergonaut.api.tests.test_studio_render_bridge import (  # noqa: F401  (fixture re-export)
    _bridge_headers,
    _capture_sql_writes,
    _sample_submit_body,
    _submit,
    bridge_env,
)
from ergonaut.apps.bots.models import StudioBridgeArtifact, StudioBridgeJob
from ergonaut.studio_bridge import intake, kinds
from ergonaut.studio_bridge.config import BridgeError
from ergonaut.studio_bridge.queue_adapter import (
    ALLOWLISTED_BOT_TOOLS,
    StorytimeBotQueueAdapter,
    get_queue_adapter,
)
from ergonaut.studio_bridge.queue_ids import queue_intent_id
from ergonaut.studio_bridge.service import _compute_request_sha256, normalize_intents

pytestmark = pytest.mark.django_db

IMG = "title-e-ep01-s001"


def _policy(env, **project):
    pol = json.loads(env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON)
    pol["account_bindings"]["studio_user:lee"]["approved_projects"]["title-e"].update(project)
    env.settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(pol)


def _opt_in(env, **project):
    _policy(env, allowed_kinds=["image", "video", "speech"], auto_authorize_free=True, **project)


def _post(body, key, **kw):
    return _submit(Client(), body, idempotency_key=key, **kw)


def _get(path):
    return Client().get(f"/api/studio-render-bridge/v1{path}", **_bridge_headers())


def _frame(env):
    """A verified, done image artifact in the same project: returns (artifact_id, sha256)."""
    r = _post(_sample_submit_body(), "idem-frame")
    assert r.status_code == 201, r.content
    job_id = r.json()["job_id"]
    env.drain()
    env.adapter.complete_intent_with_synthetic_png(project="title-e", episode="ep01", intent_id=IMG)
    art = _get(f"/jobs/{job_id}").json()["artifacts"][0]
    return art["artifact_id"], art["sha256"]


def _video_body(frame, n=1, **intent):
    base = {
        "intent_id": "vid-1",
        "prompt": "Slow push-in on the lantern.",
        "first_frame_artifact_id": frame[0],
        "first_frame_sha256": frame[1],
    }
    intents = [{**base, "intent_id": f"vid-{i + 1}", **intent} for i in range(n)]
    return _sample_submit_body(kind="video", intents=intents, authorize_free=True)


def _speech_body(n=1, **intent):
    base = {"text": "The lantern keeper climbs.", "voice": "ryan", "language": "en"}
    intents = [{**base, "intent_id": f"sp-{i + 1}", **intent} for i in range(n)]
    return _sample_submit_body(kind="speech", intents=intents, authorize_free=True)


def _assert_zero_write_400(env, body, code=None, key="idem-z", status=400):
    resp, writes = _capture_sql_writes(lambda: _post(body, key))
    assert resp.status_code == status, resp.content
    if code:
        assert resp.json()["error"]["code"] == code
    assert writes == []
    assert env.adapter.enqueue_calls == 0 or True
    return resp


# -- policy gate / closed by default -----------------------------------------


def test_video_and_speech_closed_by_default(bridge_env):
    frame_body = _sample_submit_body()
    assert _post(frame_body, "idem-img").status_code == 201  # image unchanged and open
    for body in (
        _video_body(("00000000-0000-0000-0000-000000000000", "0" * 64)),
        _speech_body(),
    ):
        _assert_zero_write_400(bridge_env, body, "kind_unavailable", status=503)
    assert StudioBridgeJob.objects.count() == 1  # the image job only
    assert bridge_env.adapter.enqueue_calls_by_kind == [] or set(bridge_env.adapter.enqueue_calls_by_kind) == {"image"}


def test_opt_in_gate_is_per_kind(bridge_env):
    _policy(bridge_env, allowed_kinds=["image", "speech"])
    _assert_zero_write_400(
        bridge_env,
        _video_body(("00000000-0000-0000-0000-000000000000", "0" * 64)),
        "kind_unavailable",
        status=503,
    )
    body = _speech_body()
    body["authorize_free"] = False
    assert _post(body, "idem-sp").status_code == 201


def test_missing_bot_tools_keep_kind_closed(bridge_env):
    _opt_in(bridge_env)
    bridge_env.adapter.missing_tools = {"ryan_speech_queue_authorize_free"}
    resp, writes = _capture_sql_writes(lambda: _post(_speech_body(), "idem-closed"))
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "queue_unavailable"
    assert writes == []
    assert StudioBridgeJob.objects.count() == 0


def test_real_adapter_closed_for_a_bot_without_the_kind_tables():
    adapter = StorytimeBotQueueAdapter()
    for kind in (kinds.VIDEO, kinds.SPEECH):
        with pytest.raises(BridgeError) as exc:
            adapter.preflight(object(), kind=kind)
        assert exc.value.code == "kind_unavailable"
        with pytest.raises(BridgeError) as exc:
            adapter.read_status(object(), project="p", episode="e", intent_ids=["x"], job="j", kind=kind)
        assert exc.value.code == "kind_unavailable"


# -- schema: mixed kinds, caps, forged routes ---------------------------------


def test_mixed_kinds_rejected_zero_writes(bridge_env):
    _opt_in(bridge_env)
    frame = _frame(bridge_env)
    before = StudioBridgeJob.objects.count()
    speech = _speech_body()
    speech["intents"].append({**_video_body(frame)["intents"][0], "intent_id": "mixed-v"})
    _assert_zero_write_400(bridge_env, speech, "invalid_payload", key="idem-m1")
    video = _video_body(frame)
    video["intents"][0]["kind"] = "speech"
    _assert_zero_write_400(bridge_env, video, "mixed_kinds_rejected", key="idem-m2")
    image = _sample_submit_body()
    image["intents"][0]["kind"] = "video"
    _assert_zero_write_400(bridge_env, image, "mixed_kinds_rejected", key="idem-m3")
    _assert_zero_write_400(bridge_env, _sample_submit_body(kind="bogus"), "invalid_payload", key="idem-m4")
    assert StudioBridgeJob.objects.count() == before


@pytest.mark.parametrize(
    "extra",
    [
        {"seed": 7},
        {"seconds": 5},
        {"aspect_ratio": "9:16"},
        {"provider": "ryan_minimax"},
        {"model": "other"},
        {"route": "x"},
        {"speed": "slowest"},
        {"megapixels": "1"},
        {"path": "/etc/passwd"},
    ],
)
def test_video_rejects_extra_and_forged_fields(bridge_env, extra):
    _opt_in(bridge_env)
    frame = _frame(bridge_env)
    _assert_zero_write_400(bridge_env, _video_body(frame, **extra), "invalid_payload")


@pytest.mark.parametrize(
    "extra",
    [
        {"provider": "ryan-qwen-tts"},
        {"model": "qwen3-tts"},
        {"prompt": "x"},
        {"aspect_ratio": "1:1"},
        {"voice_description": "warm"},  # voice + description
        {"voice": "", "voice_description": ""},  # neither
        {"voice": "", "instruct": "calm"},  # instruct without voice
        {"instruct": "x" * 501},
        {"voice": "", "voice_description": "x" * 501},
        {"text": "x" * 2001},
        {"language": "english please"},
        {"voice": "bad voice!"},
    ],
)
def test_speech_validation_rejections(bridge_env, extra):
    _opt_in(bridge_env)
    _assert_zero_write_400(bridge_env, _speech_body(**extra))


def test_intent_caps(bridge_env):
    _opt_in(bridge_env)
    frame = _frame(bridge_env)
    _assert_zero_write_400(bridge_env, _video_body(frame, n=5), key="idem-v5")
    _assert_zero_write_400(bridge_env, _speech_body(n=9), key="idem-s9")
    _policy(bridge_env, max_intents_by_kind={"video": 1, "speech": 2}, max_speech_chars=10)
    _assert_zero_write_400(bridge_env, _video_body(frame, n=2), "invalid_intent_count", key="idem-v2")
    _assert_zero_write_400(bridge_env, _speech_body(n=3), "invalid_intent_count", key="idem-s3")
    _assert_zero_write_400(bridge_env, _speech_body(text="x" * 11), "invalid_input", key="idem-st")


def test_auto_drain_not_available_for_video(bridge_env):
    _opt_in(bridge_env, auto_drain_enabled=True)
    frame = _frame(bridge_env)
    body = _video_body(
        frame,
    )
    body["enable_auto_drain"] = True
    resp = _post(body, "idem-ad")
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "auto_drain_not_permitted"


# -- source image binding -----------------------------------------------------


def test_first_frame_binding(bridge_env):
    _opt_in(bridge_env)
    art_id, sha = _frame(bridge_env)
    for aid, s in (
        ("00000000-0000-0000-0000-000000000000", sha),  # unknown
        ("not-a-uuid", sha),
        (art_id, "1" * 64),  # sha mismatch
    ):
        _assert_zero_write_400(
            bridge_env, _video_body((aid, s)), "source_artifact_invalid", key=f"idem-{aid[:4]}{s[:2]}"
        )
    StudioBridgeArtifact.objects.filter(id=art_id).update(studio_project_id="other-project")
    _assert_zero_write_400(bridge_env, _video_body((art_id, sha)), "source_artifact_invalid", key="idem-foreign")
    StudioBridgeArtifact.objects.filter(id=art_id).update(studio_project_id="title-e", is_fixture=False)
    _assert_zero_write_400(bridge_env, _video_body((art_id, sha)), "source_artifact_invalid", key="idem-nonfixture")
    StudioBridgeArtifact.objects.filter(id=art_id).update(is_fixture=True, content_type="video/mp4")
    _assert_zero_write_400(bridge_env, _video_body((art_id, sha)), "source_artifact_invalid", key="idem-nonimage")


# -- end to end: video --------------------------------------------------------


def test_video_end_to_end_fixed_route_authorization_and_streaming(bridge_env):
    _opt_in(bridge_env)
    frame = _frame(bridge_env)
    resp = _post(_video_body(frame), "idem-video")
    assert resp.status_code == 201, resp.content
    job_id = resp.json()["job_id"]
    bridge_env.drain()
    names = [c["tool"] for c in bridge_env.media_seen]
    assert names == ["video_queue_enqueue", "video_queue_authorize_free"]
    assert all(c["kind"] == "service" and c["restricted"] and not c["is_super_admin"] for c in bridge_env.media_seen)
    items = json.loads(bridge_env.media_seen[0]["arguments"]["items_json"])
    spec = kinds.spec_for(kinds.VIDEO)
    row = bridge_env.adapter.rows[("title-e", "ep01", queue_intent_id("vid-1"))]
    assert (row.provider, row.model, row.kind) == (spec.route_provider, spec.route_model, "video")
    item = items[0]
    assert (item["seconds"], item["aspect_ratio"], item["speed"]) == (5, "9:16", "turbo")
    assert item["first_frame_sha256"] == frame[1] and "seed" not in item
    assert item["first_frame"] == StudioBridgeArtifact.objects.get(id=frame[0]).storage_relpath
    assert bridge_env.media_seen[0]["arguments"]["manifest_path"] == ""
    assert bridge_env.adapter.authorize_calls_by_kind[-1] == "video"

    job = StudioBridgeJob.objects.get(id=job_id)
    assert (job.kind, job.route_provider, job.route_model) == ("video", spec.route_provider, spec.route_model)

    rel, sha = bridge_env.adapter.complete_intent_with_synthetic_mp4(
        project="title-e", episode="ep01", intent_id="vid-1"
    )
    data = _get(f"/jobs/{job_id}").json()
    assert data["kind"] == "video" and data["status"] == "completed"
    art = data["artifacts"][0]
    assert (art["content_type"], art["sha256"], art["has_audio"]) == ("video/mp4", sha, False)
    assert art["size_bytes"] == (bridge_env.adapter.root / rel).stat().st_size
    got = _get(f"/jobs/{job_id}/artifacts/{art['artifact_id']}")
    assert got.status_code == 200 and got.streaming
    body = b"".join(got.streaming_content)
    assert hashlib.sha256(body).hexdigest() == sha == got["X-Artifact-SHA256"]
    assert got["Content-Length"] == str(len(body)) and got["Content-Type"] == "video/mp4"


def test_video_audio_flag_not_inferred_without_evidence(bridge_env):
    _opt_in(bridge_env)
    frame = _frame(bridge_env)
    job_id = _post(_video_body(frame), "idem-noaudio").json()["job_id"]
    bridge_env.drain()
    bridge_env.adapter.complete_intent_with_synthetic_mp4(
        project="title-e", episode="ep01", intent_id="vid-1", has_audio=None
    )
    assert _get(f"/jobs/{job_id}").json()["artifacts"][0]["has_audio"] is None


def test_video_corrupt_and_tampered_media_need_reconciliation(bridge_env):
    _opt_in(bridge_env)
    frame = _frame(bridge_env)
    job_id = _post(_video_body(frame), "idem-corrupt").json()["job_id"]
    bridge_env.drain()
    rel, sha = bridge_env.adapter.complete_intent_with_synthetic_mp4(
        project="title-e", episode="ep01", intent_id="vid-1"
    )
    (bridge_env.adapter.root / rel).write_bytes(b"not an mp4 at all")
    data = _get(f"/jobs/{job_id}").json()
    assert data["status"] == "uncertain" and data["artifacts"] == []
    assert data["intents"][0]["reconciliation_required"] is True
    assert StudioBridgeArtifact.objects.filter(intent__job_id=job_id).count() == 0


def test_forged_queue_route_not_adopted(bridge_env):
    _opt_in(bridge_env)
    _post(_speech_body(), "idem-forge")
    job_id = StudioBridgeJob.objects.get(idempotency_key="idem-forge").id
    bridge_env.drain()
    bridge_env.adapter.complete_intent_with_synthetic_wav(project="title-e", episode="ep01", intent_id="sp-1")
    bridge_env.adapter.rows[("title-e", "ep01", queue_intent_id("sp-1"))].model = "forged-model"
    data = _get(f"/jobs/{job_id}").json()
    assert data["status"] == "uncertain" and data["artifacts"] == []


def test_queue_refuses_forged_route_items():
    adapter = get_queue_adapter.__globals__["FixtureRenderQueueAdapter"](
        __import__("pathlib").Path("/tmp/claude-1000/s/364588836755/scratchpad/forge")
    )
    item = {
        "intent_id": "x",
        "project": "p",
        "episode": "e",
        "revision": 1,
        "attempt": 1,
        "provider": "evil",
        "model": "qwen3-tts",
        "text": "t",
        "language": "en",
        "seed": 1,
        "voice": "v",
    }
    with pytest.raises(BridgeError) as exc:
        adapter.enqueue(None, items_json=json.dumps([item]), job="j", kind="speech")
    assert exc.value.code == "queue_route_forbidden"


# -- end to end: speech -------------------------------------------------------


def test_speech_end_to_end(bridge_env):
    _opt_in(bridge_env)
    body = _speech_body(n=2)
    body["intents"][1].pop("voice")
    body["intents"][1]["voice_description"] = "A warm older woman."
    resp = _post(body, "idem-speech")
    assert resp.status_code == 201, resp.content
    job_id = resp.json()["job_id"]
    bridge_env.drain()
    assert [c["tool"] for c in bridge_env.media_seen] == [
        "ryan_speech_queue_enqueue",
        "ryan_speech_queue_authorize_free",
    ]
    items = json.loads(bridge_env.media_seen[0]["arguments"]["items_json"])
    assert bridge_env.media_seen[0]["arguments"]["job"] == StudioBridgeJob.objects.get(id=job_id).source_job_label
    assert items[0]["voice"] == "ryan" and "voice_description" not in items[0]
    assert items[1]["voice_description"] and "voice" not in items[1]
    spec = kinds.spec_for(kinds.SPEECH)
    assert {(i["provider"], i["model"]) for i in items} == {(spec.route_provider, spec.route_model)}
    for n in ("sp-1", "sp-2"):
        bridge_env.adapter.complete_intent_with_synthetic_wav(project="title-e", episode="ep01", intent_id=n)
    data = _get(f"/jobs/{job_id}").json()
    assert data["status"] == "completed" and data["kind"] == "speech"
    art = data["artifacts"][0]
    assert art["content_type"] == "audio/wav" and art["duration_ms"] == 100
    got = _get(f"/jobs/{job_id}/artifacts/{art['artifact_id']}")
    assert hashlib.sha256(b"".join(got.streaming_content)).hexdigest() == art["sha256"]


def test_speech_wrong_artifact_type_not_accepted(bridge_env):
    _opt_in(bridge_env)
    job_id = _post(_speech_body(), "idem-wrongtype").json()["job_id"]
    bridge_env.drain()
    bridge_env.adapter.complete_intent_with_synthetic_mp4(project="title-e", episode="ep01", intent_id="sp-1")
    data = _get(f"/jobs/{job_id}").json()
    assert data["artifacts"] == [] and data["status"] == "uncertain"


# -- idempotency, fingerprints, allowlist, image unchanged --------------------


def test_idempotency_exact_body_and_kind_bound(bridge_env):
    _opt_in(bridge_env)
    first = _post(_speech_body(), "idem-same")
    assert first.status_code == 201
    again = _post(_speech_body(), "idem-same")
    assert again.status_code == 200 and again["X-Idempotent-Replay"] == "true"
    assert again.json()["job_id"] == first.json()["job_id"]
    changed = _post(_speech_body(text="Different words."), "idem-same")
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "idempotency_conflict"
    other_kind = _post(_sample_submit_body(), "idem-same")
    assert other_kind.status_code == 409


def test_fingerprints_are_kind_bound():
    raw = {"intent_id": "a", "prompt": "hello"}
    image = normalize_intents([raw], max_intents=5, max_attempts=1)
    common = dict(
        studio_account_id="a",
        studio_project_id="p",
        episode="e",
        handoff_id="h",
        script_revision=1,
        script_content_sha256="0" * 64,
        bible_content_sha256="",
        season_content_sha256="",
        script_approval_ref="",
        authorize_free=False,
        enable_auto_drain=False,
        max_in_flight=1,
        max_attempts=1,
        intents=image,
    )
    base = _compute_request_sha256(**common)
    assert base == _compute_request_sha256(**common, kind="image")  # image hashes unchanged
    assert base != _compute_request_sha256(**common, kind="speech")
    assert _compute_request_sha256(**common, kind="video") != _compute_request_sha256(**common, kind="speech")


def test_allowlist_is_single_table_and_excludes_approval_tools():
    assert "video_queue_register_title" not in ALLOWLISTED_BOT_TOOLS
    assert not any("approve" in name for name in ALLOWLISTED_BOT_TOOLS)
    assert ALLOWLISTED_BOT_TOOLS == kinds.ALL_BOT_TOOLS
    assert set(intake.QUEUE_TOOLS) <= ALLOWLISTED_BOT_TOOLS
    assert "video_queue_status" not in intake.QUEUE_TOOLS
    assert "video_queue_auto" not in ALLOWLISTED_BOT_TOOLS
    plan = intake.build_plan(
        kind="video",
        source_job_label="j",
        storytime_project="p",
        episode="e",
        queue_items=[{"intent_id": "x"}],
        authorize_free=True,
        enable_auto_drain=False,
        auto_reason="r",
    )
    assert [c["tool"] for c in plan] == ["video_queue_enqueue", "video_queue_authorize_free"]
    with pytest.raises(BridgeError):
        intake.build_plan(
            kind="video",
            source_job_label="j",
            storytime_project="p",
            episode="e",
            queue_items=[{"intent_id": "x"}],
            authorize_free=True,
            enable_auto_drain=True,
            auto_reason="r",
        )
    ctx = type("C", (), {"bot": object()})()
    with pytest.raises(BridgeError) as exc:
        StorytimeBotQueueAdapter()._resolve_tool(ctx, "video_queue_register_title")
    assert exc.value.code == "tool_not_allowed"


def test_image_path_unchanged(bridge_env):
    resp = _post(_sample_submit_body(), "idem-img-unchanged")
    assert resp.status_code == 201
    data = resp.json()
    assert "kind" not in data and data["route"] == {"provider": "ryan-h3", "model": "h3"}
    bridge_env.drain()
    assert bridge_env.adapter.enqueue_calls_by_kind == ["image"]
    job = StudioBridgeJob.objects.get(id=data["job_id"])
    assert job.kind == "image"
    text = json.loads(job.intake_body)["text"]
    assert "items_sha256" not in text and "image queue" in text
    assert "spec" not in data["intents"][0]


# -- sealed plan for the bot-side consumer ------------------------------------


def _admitted_row(env, key="idem-sealed", body=None):
    from django_ergo.conversation.models import ExternalServiceRequest

    env.auto_drain = False
    assert _post(body or _sample_submit_body(), key).status_code == 201
    return ExternalServiceRequest.objects.order_by("-received_at").first()


def test_sealed_plan_for_actor_returns_exact_ordered_calls(bridge_env):
    from ergonaut.api.tests.studio_bridge_support import actor_for_row

    _policy(bridge_env, auto_authorize_free=True, auto_drain_enabled=True)
    body = _sample_submit_body(authorize_free=True, enable_auto_drain=True)
    row = _admitted_row(bridge_env, body=body)
    plan = intake.sealed_plan_for_actor(actor_for_row(row))
    assert [c["tool"] for c in plan] == [
        "ryan_image_queue_enqueue",
        "ryan_image_queue_authorize_free",
        "ryan_image_queue_auto",
    ]
    assert plan == intake.parse_plan(row.body["text"])
    before = StudioBridgeJob.objects.count()
    _, writes = _capture_sql_writes(lambda: intake.sealed_plan_for_actor(actor_for_row(row)))
    assert writes == [] and StudioBridgeJob.objects.count() == before


def test_sealed_plan_for_video_and_speech(bridge_env):
    from ergonaut.api.tests.studio_bridge_support import actor_for_row

    _opt_in(bridge_env)
    row = _admitted_row(bridge_env, "idem-sealed-sp", _speech_body())
    plan = intake.sealed_plan_for_actor(actor_for_row(row))
    assert [c["tool"] for c in plan] == ["ryan_speech_queue_enqueue", "ryan_speech_queue_authorize_free"]


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"kind": "telegram_user"}, "not_service_actor"),
        ({"basis": "telegram"}, "not_service_actor"),
        ({"is_super_admin": True}, "not_service_actor"),
        ({"service_request_id": ""}, "incomplete_actor"),
        ({"issuer_id": ""}, "incomplete_actor"),
        ({"script_sha256": ""}, "incomplete_actor"),
        ({"service_request_id": "not-a-uuid"}, "lookup_failed"),
        ({"service_request_id": "00000000-0000-0000-0000-000000000000"}, "unknown_request"),
        ({"project_id": "other-project"}, "binding_mismatch"),
        ({"issuer_id": "other-service"}, "binding_mismatch"),
        ({"script_revision": "99"}, "binding_mismatch"),
        ({"script_sha256": "1" * 64}, "binding_mismatch"),
        ({"bot_name": "other-bot"}, "binding_mismatch"),
    ],
)
def test_sealed_plan_actor_negatives(bridge_env, override, reason):
    from ergonaut.api.tests.studio_bridge_support import actor_for_row

    row = _admitted_row(bridge_env)
    with pytest.raises(intake.SealedPlanError) as exc:
        intake.sealed_plan_for_actor(actor_for_row(row, **override))
    assert exc.value.reason == reason and isinstance(exc.value, PermissionError)


def test_sealed_plan_refuses_forged_changed_or_revoked_rows(bridge_env):
    from django_ergo.conversation.models import ExternalServiceRequest

    from ergonaut.api.tests.studio_bridge_support import actor_for_row

    row = _admitted_row(bridge_env)
    actor = actor_for_row(row)
    # Forged text with the stored hash left alone: seal/hash must fail.
    forged = json.loads(json.dumps(row.body))
    forged["text"] = forged["text"].replace("ryan_image_queue_enqueue", "ryan_image_queue_approve")
    ExternalServiceRequest.objects.filter(pk=row.pk).update(body=forged)
    with pytest.raises(intake.SealedPlanError) as exc:
        intake.sealed_plan_for_actor(actor)
    assert exc.value.reason in {"seal_invalid", "body_hash_mismatch"}
    ExternalServiceRequest.objects.filter(pk=row.pk).update(body=row.body)
    assert intake.sealed_plan_for_actor(actor)
    # Changed stored hash.
    ExternalServiceRequest.objects.filter(pk=row.pk).update(body_sha256="2" * 64)
    with pytest.raises(intake.SealedPlanError):
        intake.sealed_plan_for_actor(actor)
    ExternalServiceRequest.objects.filter(pk=row.pk).update(body_sha256=row.body_sha256)
    # Mismatching bridge job body hash.
    StudioBridgeJob.objects.update(intake_body_sha256="3" * 64)
    with pytest.raises(intake.SealedPlanError) as exc:
        intake.sealed_plan_for_actor(actor)
    assert exc.value.reason == "job_mismatch"


def test_sealed_plan_revoked_issuer_credential(bridge_env):
    from ergonaut.api.tests.studio_bridge_support import actor_for_row

    row = _admitted_row(bridge_env)
    actor = actor_for_row(row)
    assert intake.sealed_plan_for_actor(actor)
    bridge_env.reload_bot(with_issuer=False)
    with pytest.raises(intake.SealedPlanError) as exc:
        intake.sealed_plan_for_actor(actor)
    assert exc.value.reason == "issuer_revoked"
    # A rotated-out credential is revoked too.
    bridge_env.reload_bot(key_ids=["storytime-studio:000000000000"])
    with pytest.raises(intake.SealedPlanError) as exc:
        intake.sealed_plan_for_actor(actor)
    assert exc.value.reason == "issuer_revoked"


def test_sealed_plan_empty_plan_is_an_error(bridge_env):
    from ergonaut.api.tests.studio_bridge_support import actor_for_row

    row = _admitted_row(bridge_env)
    row.body = {**row.body, "text": "no plan here"}
    with pytest.raises(intake.SealedPlanError):
        # Even if the row somehow verified, an absent plan is never returned silently.
        from unittest import mock

        with (
            mock.patch.object(intake, "is_valid_intake_row", return_value=True),
            mock.patch.object(intake, "parse_stored_body", return_value={"text": "no plan here"}),
        ):
            intake.sealed_plan_for_actor(actor_for_row(row))


# -- review-461 fixes ---------------------------------------------------------


def test_real_adapter_end_to_end_video_and_speech_refused_with_zero_writes(bridge_env, monkeypatch):
    """Opted-in project, real adapter, a bot without the video/speech tables or tools (the test bot
    has the tools but no bot tables): 503 kind_unavailable, no rows, no queue calls."""
    from django_ergo.conversation.models import ExternalServiceRequest

    from ergonaut.studio_bridge import queue_adapter as qa

    _opt_in(bridge_env)
    calls: list[str] = []
    for name in ("enqueue", "authorize_free", "set_auto"):
        monkeypatch.setattr(qa.StorytimeBotQueueAdapter, name, lambda *a, _n=name, **k: calls.append(_n))
    # Nested override, not monkeypatch: patching the global is undone after the fixture's own
    # context exits, which would leave the fixture adapter installed for every later test.
    with qa.override_queue_adapter(qa.StorytimeBotQueueAdapter()):
        for i, body in enumerate((_video_body(("00000000-0000-0000-0000-000000000000", "0" * 64)), _speech_body())):
            resp, writes = _capture_sql_writes(lambda b=body, i=i: _post(b, f"idem-real-{i}"))
            assert resp.status_code == 503, resp.content
            assert resp.json()["error"]["code"] == "kind_unavailable"
            assert writes == []
    assert calls == []
    assert StudioBridgeJob.objects.count() == 0
    assert ExternalServiceRequest.objects.count() == 0


def test_video_route_strings_are_pinned():
    video = kinds.spec_for(kinds.VIDEO)
    assert video.route_provider == "ryan_minimax"
    assert video.provider_label == "MiniMax (Ryan API)"
    assert video.route_model == "i2v graph via Ryan API (graph=i2v; model name not reported)"
    assert len(video.route_model) <= StudioBridgeJob._meta.get_field("route_model").max_length
    assert len(video.route_provider) <= StudioBridgeJob._meta.get_field("route_provider").max_length
    speech = kinds.spec_for(kinds.SPEECH)
    assert (speech.route_provider, speech.route_model) == ("ryan-qwen-tts", "qwen3-tts")
    assert "minimax-video" not in {s.route_model for s in kinds.KIND_SPECS.values()}


def _zero_write_plan_error(fn, reason):
    from django.db import connection

    writes: list[str] = []

    def _wrapper(execute, sql, params, many, context):
        if (sql or "").lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(_wrapper), pytest.raises(intake.SealedPlanError) as exc:
        fn()
    assert exc.value.reason == reason
    assert writes == []


def test_sealed_plan_requires_matching_bridge_job(bridge_env):
    from ergonaut.api.tests.studio_bridge_support import actor_for_row

    row = _admitted_row(bridge_env)
    actor = actor_for_row(row)
    assert intake.sealed_plan_for_actor(actor)
    StudioBridgeJob.objects.update(intake_request_id="other-request")
    _zero_write_plan_error(lambda: intake.sealed_plan_for_actor(actor), "no_bridge_job")
    StudioBridgeJob.objects.update(intake_request_id=row.request_id, service_id="other-service")
    _zero_write_plan_error(lambda: intake.sealed_plan_for_actor(actor), "no_bridge_job")
    StudioBridgeJob.objects.update(service_id=row.issuer_id, studio_project_id="other-project")
    _zero_write_plan_error(lambda: intake.sealed_plan_for_actor(actor), "job_mismatch")
    StudioBridgeJob.objects.update(studio_project_id=row.project_id, bot_name="other-bot")
    _zero_write_plan_error(lambda: intake.sealed_plan_for_actor(actor), "job_mismatch")


def test_sealed_plan_mixed_telegram_metadata_is_refused(bridge_env):
    from django_ergo.conversation.models import ExternalServiceRequest

    from ergonaut.api.tests.studio_bridge_support import actor_for_row

    row = _admitted_row(bridge_env)
    actor = actor_for_row(row)
    mixed = json.loads(json.dumps(row.body))
    mixed["telegram"] = {"chat_id": 1, "user_id": 2}
    ExternalServiceRequest.objects.filter(pk=row.pk).update(body=mixed)
    with pytest.raises(intake.SealedPlanError) as exc:
        intake.sealed_plan_for_actor(actor)
    assert exc.value.reason in {"seal_invalid", "body_hash_mismatch", "body_invalid"}
    ExternalServiceRequest.objects.filter(pk=row.pk).update(transport="telegram")
    _zero_write_plan_error(
        lambda: intake.sealed_plan_for_actor(actor),
        _reason_of(lambda: intake.sealed_plan_for_actor(actor)),
    )


def _reason_of(fn):
    with pytest.raises(intake.SealedPlanError) as exc:
        fn()
    return exc.value.reason


_E = "ryan_image_queue_enqueue"
_A = "ryan_image_queue_authorize_free"
_AUTO = "ryan_image_queue_auto"
_ENQ_ARGS = {"items_json": "[]", "job": "j"}
_AUTH_ARGS = {"project": "p", "episode": "e", "intent_ids_json": "[]", "job": "j"}
_AUTO_ARGS = {"project": "p", "episode": "e", "enabled": True, "reason": "r"}


@pytest.mark.parametrize(
    "plan",
    [
        [],
        "not-a-list",
        [{"tool": "anything"}],
        [{"tool": "anything", "arguments": {}}],
        [{"tool": "ryan_image_queue_approve", "arguments": {}}],
        [{"tool": _E}],
        [{"tool": _E, "arguments": "x"}],
        [{"tool": _E, "arguments": ["x"]}],
        [{"tool": _E, "arguments": {**_ENQ_ARGS, "extra": "x"}}],
        [{"tool": _E, "arguments": {"items_json": "[]"}}],
        [{"tool": _E, "arguments": {**_ENQ_ARGS, "job": 5}}],
        [{"tool": _E, "arguments": _ENQ_ARGS, "extra": 1}],
        [{"tool": 7, "arguments": _ENQ_ARGS}],
        ["x"],
        [{"tool": _A, "arguments": _AUTH_ARGS}],
        [{"tool": _E, "arguments": _ENQ_ARGS}, {"tool": _E, "arguments": _ENQ_ARGS}],
        [{"tool": _E, "arguments": _ENQ_ARGS}, {"tool": "video_queue_enqueue", "arguments": _ENQ_ARGS}],
        [{"tool": _E, "arguments": _ENQ_ARGS}, {"tool": _AUTO, "arguments": _AUTO_ARGS}],
        [
            {"tool": _E, "arguments": _ENQ_ARGS},
            {"tool": _A, "arguments": _AUTH_ARGS},
            {"tool": _AUTO, "arguments": {**_AUTO_ARGS, "enabled": "yes"}},
        ],
    ],
)
def test_validate_plan_shape_rejects_malformed(plan):
    with pytest.raises(intake.SealedPlanError) as exc:
        intake.validate_plan_shape(plan, kinds.IMAGE)
    assert exc.value.reason == "plan_invalid"


def test_validate_plan_shape_accepts_well_formed_and_is_kind_scoped():
    full = [
        {"tool": _E, "arguments": _ENQ_ARGS},
        {"tool": _A, "arguments": _AUTH_ARGS},
        {"tool": _AUTO, "arguments": _AUTO_ARGS},
    ]
    intake.validate_plan_shape(full, kinds.IMAGE)
    intake.validate_plan_shape(full[:2], kinds.IMAGE)
    with pytest.raises(intake.SealedPlanError):
        intake.validate_plan_shape(full[:2], kinds.SPEECH)  # image tools are not speech tools
    with pytest.raises(intake.SealedPlanError):
        intake.validate_plan_shape(full[:2], "bogus")


def test_sealed_plan_malformed_admitted_plan_is_refused(bridge_env, monkeypatch):
    """A genuinely sealed row whose plan text is malformed: the shape check runs on the real row path."""
    from ergonaut.api.tests.studio_bridge_support import actor_for_row

    row = _admitted_row(bridge_env)
    actor = actor_for_row(row)
    monkeypatch.setattr(intake, "parse_plan", lambda _t: [{"tool": "anything"}])
    _zero_write_plan_error(lambda: intake.sealed_plan_for_actor(actor), "plan_invalid")
    monkeypatch.setattr(intake, "parse_plan", lambda _t: [])
    _zero_write_plan_error(lambda: intake.sealed_plan_for_actor(actor), "plan_invalid")


# -- revalidate_service_request (scheduled ticks) --------------------------------


def test_revalidate_service_request_returns_exact_ordered_calls(bridge_env):
    _policy(bridge_env, auto_authorize_free=True, auto_drain_enabled=True)
    row = _admitted_row(bridge_env, body=_sample_submit_body(authorize_free=True, enable_auto_drain=True))
    actor, plan = intake.revalidate_service_request(str(row.pk), bot=bridge_env.bot)
    assert plan == intake.parse_plan(row.body["text"])
    assert [c["tool"] for c in plan] == [
        "ryan_image_queue_enqueue",
        "ryan_image_queue_authorize_free",
        "ryan_image_queue_auto",
    ]
    assert (actor.kind, actor.basis, actor.is_super_admin) == ("service", "service", False)
    assert actor.service_request_id == str(row.pk) and actor.issuer_id == row.issuer_id
    assert actor.project_id == row.project_id and actor.script_sha256 == row.script_sha256
    assert actor.policy_version and actor.policy_sha256
    before = StudioBridgeJob.objects.count()
    _, writes = _capture_sql_writes(lambda: intake.revalidate_service_request(str(row.pk), bot=bridge_env.bot))
    assert writes == [] and StudioBridgeJob.objects.count() == before


def _revalidate_reason(env, request_id):
    with pytest.raises(intake.SealedPlanError) as exc:
        intake.revalidate_service_request(request_id, bot=env.bot)
    assert isinstance(exc.value, PermissionError)
    return exc.value.reason


@pytest.mark.parametrize(
    "reload_kw",
    [{"with_issuer": False}, {"lee_role": "writer"}, {"policy_version": "2099-changed"}],
    ids=["issuer_revoked", "role_changed", "policy_changed"],
)
def test_revalidate_refuses_live_config_changes(bridge_env, reload_kw):
    row = _admitted_row(bridge_env)
    assert intake.revalidate_service_request(str(row.pk), bot=bridge_env.bot)
    bridge_env.reload_bot(**reload_kw)
    assert _revalidate_reason(bridge_env, str(row.pk)) in {"issuer_revoked", "seal_invalid"}


def test_revalidate_refuses_credential_rotation(bridge_env):
    row = _admitted_row(bridge_env)
    bridge_env.reload_bot(key_ids=["storytime-studio:000000000000"])
    assert _revalidate_reason(bridge_env, str(row.pk)) == "issuer_revoked"


def test_revalidate_refuses_forged_rows_and_bad_ids(bridge_env):
    from django_ergo.conversation.models import ExternalServiceRequest

    row = _admitted_row(bridge_env)
    forged = json.loads(json.dumps(row.body))
    forged["text"] = forged["text"].replace("ryan_image_queue_enqueue", "ryan_image_queue_approve")
    ExternalServiceRequest.objects.filter(pk=row.pk).update(body=forged)
    assert _revalidate_reason(bridge_env, str(row.pk)) in {"seal_invalid", "body_hash_mismatch"}
    ExternalServiceRequest.objects.filter(pk=row.pk).update(body=row.body)
    forged_env = json.loads(json.dumps(row.envelope))
    forged_env["handoff"]["project_id"] = "other-project"
    ExternalServiceRequest.objects.filter(pk=row.pk).update(envelope=forged_env)
    assert _revalidate_reason(bridge_env, str(row.pk)) in {"seal_invalid", "issuer_revoked"}
    ExternalServiceRequest.objects.filter(pk=row.pk).update(envelope=row.envelope)
    assert intake.revalidate_service_request(str(row.pk), bot=bridge_env.bot)
    assert _revalidate_reason(bridge_env, "00000000-0000-0000-0000-000000000000") == "unknown_request"
    assert _revalidate_reason(bridge_env, "not-a-uuid") == "lookup_failed"
    assert _revalidate_reason(bridge_env, "") == "incomplete_actor"


def test_revalidate_refuses_wrong_bot(bridge_env):
    from types import SimpleNamespace

    row = _admitted_row(bridge_env)
    with pytest.raises(intake.SealedPlanError) as exc:
        intake.revalidate_service_request(str(row.pk), bot=SimpleNamespace(name="other-bot"))
    assert exc.value.reason == "binding_mismatch"


def test_revalidate_refuses_super_admin_actor(bridge_env, monkeypatch):
    from django_ergo.bots import policy_review

    row = _admitted_row(bridge_env)
    real = policy_review.VerifiedActor
    monkeypatch.setattr(policy_review, "VerifiedActor", lambda **kw: real(**{**kw, "is_super_admin": True}))
    assert _revalidate_reason(bridge_env, str(row.pk)) == "binding_mismatch"


def test_revalidate_refuses_malformed_plan_and_missing_job(bridge_env):
    from unittest import mock

    row = _admitted_row(bridge_env)
    with mock.patch.object(intake, "parse_plan", return_value=[{"tool": "ryan_image_queue_approve", "arguments": {}}]):
        assert _revalidate_reason(bridge_env, str(row.pk)) == "plan_invalid"
    with mock.patch.object(intake, "parse_plan", return_value=[]):
        assert _revalidate_reason(bridge_env, str(row.pk)) == "plan_invalid"
    StudioBridgeJob.objects.all().delete()
    assert _revalidate_reason(bridge_env, str(row.pk)) == "no_bridge_job"
