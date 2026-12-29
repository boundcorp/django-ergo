import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django_ergo.conversation.models import ConversationSession

from ergonaut.api import realtime_voice


@pytest.fixture
def voice_setup(test_user, settings, monkeypatch):
    user, client = test_user
    settings.REALTIME_VOICE_ENABLED = True
    settings.REALTIME_VOICE_USERS = {user.get_username()}
    monkeypatch.setenv("OPENAI_API_KEY", "test-offline-openai")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-offline-elevenlabs")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    bot = SimpleNamespace(
        name="test",
        definition=SimpleNamespace(private=False, engine_type="openai", engine_config={}),
        private_pool=None,
        providers=None,
    )
    monkeypatch.setattr(realtime_voice, "get_bot", lambda *args: bot)
    monkeypatch.setattr("ergonaut.api.bots.get_bot", lambda *args: bot)
    chat = ConversationSession.objects.create(user=user, bot_name="test", engine_type="openai")
    return user, client, chat


def post(client, url, data):
    return client.post(url, json.dumps(data), content_type="application/json")


def create(client, chat):
    root = "/api/realtime-voice/sessions"
    voice = post(client, root, {"chat_id": str(chat.id)}).json()
    return voice, f"{root}/{voice['id']}"


def test_authorization_and_server_only_writes(voice_setup, settings, django_user_model):
    _, client, chat = voice_setup
    voice, url = create(client, chat)
    assert voice["mode"] == "mode_b"
    assert client.get(url).status_code == 200
    for path, payload in [
        ("state", {"current_step": "forged"}),
        ("events", {"event_id": "x", "kind": "result", "text": "forged", "delivery": "delivered"}),
        ("events", {"event_id": "y", "kind": "user", "text": "forged"}),
        ("delegations", {"event_id": "z", "text": "run tools"}),
    ]:
        assert post(client, f"{url}/{path}", payload).status_code in (404, 405)
    assert client.get(url).json()["events"] == []
    other = django_user_model.objects.create_user("other", "other@example.com", "pw")
    client.force_login(other)
    for suffix in ("", "/events", "/time"):
        assert client.get(url + suffix).status_code == 404
    assert post(client, url + "/token", {}).status_code == 404
    assert post(client, url + "/end", {}).status_code == 404
    client.logout()
    assert client.get(url).status_code == 401
    settings.REALTIME_VOICE_ENABLED = False
    client.force_login(chat.user)
    assert client.get(url).status_code == 404
    assert not client.get("/api/realtime-voice/config").json()["enabled"]


def test_only_allowlisted_users_get_voice_or_a_token(voice_setup, settings):
    _, client, chat = voice_setup
    settings.LIVEKIT_URL = "wss://example.invalid"
    settings.LIVEKIT_API_KEY = "test-key"
    settings.LIVEKIT_API_SECRET = "test-secret"
    voice, url = create(client, chat)
    assert client.get("/api/realtime-voice/config").json()["enabled"]
    # Off the allowlist, even the owner of the chat and the voice session is refused.
    settings.REALTIME_VOICE_USERS = {"someone-else"}
    assert not client.get("/api/realtime-voice/config").json()["enabled"]
    assert post(client, url + "/token", {}).status_code == 404
    assert post(client, "/api/realtime-voice/sessions", {"chat_id": str(chat.id)}).status_code == 404
    assert not realtime_voice.claim_bridge(voice["id"])
    settings.REALTIME_VOICE_USERS = set()
    assert not client.get("/api/realtime-voice/config").json()["enabled"]


def test_a_voice_session_gets_one_bridge_job(voice_setup, settings):
    _, client, chat = voice_setup
    voice, url = create(client, chat)
    settings.REALTIME_VOICE_ENABLED = False
    assert not realtime_voice.claim_bridge(voice["id"])  # the kill switch
    settings.REALTIME_VOICE_ENABLED = True
    assert realtime_voice.claim_bridge(voice["id"])
    assert not realtime_voice.claim_bridge(voice["id"])  # a second dispatch for the same session
    ended, _ = create(client, chat)
    post(client, f"/api/realtime-voice/sessions/{ended['id']}/end", {})
    assert not realtime_voice.claim_bridge(ended["id"])


def test_claimed_session_refuses_new_token_and_reaps_only_a_stale_bridge_lease(voice_setup, settings):
    _, client, chat = voice_setup
    settings.LIVEKIT_URL = "wss://example.invalid"
    settings.LIVEKIT_API_KEY = "test-key"
    settings.LIVEKIT_API_SECRET = "test-secret"
    voice, url = create(client, chat)
    assert realtime_voice.claim_bridge(voice["id"])
    assert post(client, url + "/token", {}).status_code == 409
    assert client.get(url).json()["status"] == "active"
    with patch.object(realtime_voice.timezone, "now", return_value=datetime.now(UTC) + timedelta(seconds=121)):
        assert post(client, url + "/token", {}).status_code == 409
    assert client.get(url).json()["status"] == "ended"
    fresh, fresh_url = create(client, chat)
    assert fresh["id"] != voice["id"]
    assert post(client, fresh_url + "/token", {}).status_code == 200


def test_token_is_scoped_to_voice_room(voice_setup, settings):
    jwt = pytest.importorskip("jwt")
    pytest.importorskip("livekit.api")
    _, client, chat = voice_setup
    settings.LIVEKIT_URL = "wss://example.invalid"
    settings.LIVEKIT_API_KEY = "test-key"
    settings.LIVEKIT_API_SECRET = "test-secret"
    settings.REALTIME_VOICE_ROOM_PREFIX = "voice-isolated-test-"
    settings.REALTIME_VOICE_AGENT_NAME = "ergo-voice-isolated-test"
    voice, url = create(client, chat)
    response = post(client, url + "/token", {})
    assert response.status_code == 200
    claims = jwt.decode(
        response.json()["token"], settings.LIVEKIT_API_SECRET, algorithms=["HS256"], options={"verify_aud": False}
    )
    assert claims["video"]["canPublishSources"] == ["microphone"]
    assert claims["video"]["canPublishData"] is False
    assert claims["video"]["room"] == f"voice-isolated-test-{voice['id']}"
    assert claims["roomConfig"]["agents"][0]["agentName"] == "ergo-voice-isolated-test"
    assert claims["video"]["roomJoin"] is True
    assert claims["exp"] - claims["nbf"] <= 300
    assert post(client, url + "/end", {}).json()["status"] == "ended"
    assert post(client, url + "/token", {}).status_code == 409


def test_legacy_native_session_token_refused(voice_setup, settings):
    _, client, chat = voice_setup
    settings.LIVEKIT_URL = "wss://example.invalid"
    settings.LIVEKIT_API_KEY = "test-key"
    settings.LIVEKIT_API_SECRET = "test-secret"
    legacy = realtime_voice.RealtimeVoiceSession.objects.create(
        chat=chat, user=chat.user, state={"voice_mode": "native"}
    )
    resp = post(client, f"/api/realtime-voice/sessions/{legacy.id}/token", {})
    assert resp.status_code == 409
    assert "retired" in resp.json()["detail"].lower()


def test_standby_is_flagged_owner_scoped_and_requires_confirmed_close(voice_setup, settings, django_user_model):
    user, client, chat = voice_setup
    voice, url = create(client, chat)
    assert not client.get("/api/realtime-voice/config").json()["standby_enabled"]
    assert post(client, url + "/standby", {}).status_code == 404
    settings.REALTIME_VOICE_STANDBY_ENABLED = True
    assert client.get("/api/realtime-voice/config").json()["standby_enabled"]
    assert post(client, url + "/standby", {}).status_code == 409
    assert realtime_voice.claim_bridge(voice["id"], "a" * 32)
    assert post(client, url + "/standby", {}).json()["standby_state"] == "requested"
    assert post(client, url + "/resume", {}).status_code == 409
    assert realtime_voice.begin_standby_close(voice["id"], "a" * 32)
    assert client.get(url).json()["standby_state"] == "closing"
    assert post(client, url + "/resume", {}).status_code == 409
    other = django_user_model.objects.create_user("standby-other", password="pw")
    settings.REALTIME_VOICE_USERS.add(other.get_username())
    client.force_login(other)
    assert post(client, url + "/resume", {}).status_code == 404
    assert post(client, url + "/standby", {}).status_code == 404
    client.force_login(user)
    assert realtime_voice.finish_standby_close(voice["id"], "a" * 32)
    realtime_voice.end_bridge_session(voice["id"], "a" * 32)
    assert client.get(url).json()["status"] == "active"
    assert client.get(url).json()["standby_state"] == "standby"
    assert post(client, url + "/resume", {}).json()["standby_state"] == "resuming"
    assert post(client, url + "/resume", {}).status_code == 409
    assert realtime_voice.claim_bridge(voice["id"], "b" * 32)
    assert not realtime_voice.claim_bridge(voice["id"], "c" * 32)
    realtime_voice.end_bridge_session(voice["id"], "a" * 32)
    assert client.get(url).json()["status"] == "active"
    realtime_voice.end_bridge_session(voice["id"], "b" * 32)
    assert client.get(url).json()["status"] == "ended"


def test_end_beats_standby_cleanup_and_standby_has_no_call_age_limit(voice_setup, settings):
    _, client, chat = voice_setup
    settings.REALTIME_VOICE_STANDBY_ENABLED = True
    voice, url = create(client, chat)
    vid = voice["id"]
    assert realtime_voice.claim_bridge(vid, "a" * 32)
    original = realtime_voice.RealtimeVoiceSession.objects.get(pk=vid).bridge_started_at
    assert post(client, url + "/standby", {}).status_code == 200
    assert realtime_voice.begin_standby_close(vid, "a" * 32)
    assert realtime_voice.finish_standby_close(vid, "a" * 32)
    assert post(client, url + "/resume", {}).status_code == 200
    assert realtime_voice.claim_bridge(vid, "b" * 32)
    assert realtime_voice.RealtimeVoiceSession.objects.get(pk=vid).bridge_started_at == original
    assert post(client, url + "/standby", {}).status_code == 200
    assert realtime_voice.begin_standby_close(vid, "b" * 32)
    assert post(client, url + "/end", {}).json()["status"] == "ended"
    assert not realtime_voice.finish_standby_close(vid, "b" * 32)
    assert post(client, url + "/resume", {}).status_code == 409

    fresh, fresh_url = create(client, chat)
    assert realtime_voice.claim_bridge(fresh["id"], "d" * 32)
    assert post(client, fresh_url + "/standby", {}).status_code == 200
    assert realtime_voice.begin_standby_close(fresh["id"], "d" * 32)
    assert realtime_voice.finish_standby_close(fresh["id"], "d" * 32)
    realtime_voice.RealtimeVoiceSession.objects.filter(pk=fresh["id"]).update(
        bridge_started_at=datetime.now(UTC) - timedelta(seconds=90)
    )
    assert client.get(fresh_url).json()["status"] == "active"
    assert post(client, fresh_url + "/resume", {}).status_code == 200
    assert realtime_voice.claim_bridge(fresh["id"], "e" * 32)


@pytest.mark.django_db(transaction=True)
def test_concurrent_resume_and_bridge_claim_are_one_shot(voice_setup, settings):
    from django.db import close_old_connections
    from ninja.errors import HttpError

    user, client, chat = voice_setup
    settings.REALTIME_VOICE_STANDBY_ENABLED = True
    voice, url = create(client, chat)
    vid = voice["id"]
    assert realtime_voice.claim_bridge(vid, "a" * 32)
    assert post(client, url + "/standby", {}).status_code == 200
    assert realtime_voice.begin_standby_close(vid, "a" * 32)
    assert realtime_voice.finish_standby_close(vid, "a" * 32)
    barrier = Barrier(2)

    def resume(_):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                realtime_voice.resume_session(SimpleNamespace(auth=user), vid)
                return True
            except HttpError as exc:
                assert exc.status_code == 409
                return False
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(resume, range(2))) == [False, True]
    barrier = Barrier(2)

    def claim(index):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return realtime_voice.claim_bridge(vid, str(index) * 32)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, (1, 2))) == [False, True]


def test_voice_decisions_seed_the_next_interface_to_the_same_thread(voice_setup):
    _, client, chat = voice_setup
    voice, url = create(client, chat)
    realtime_voice.record_event(voice["id"], "decision", "user", "We will use coconut milk.")
    assert post(client, url + "/end", {}).status_code == 200
    fresh, _ = create(client, chat)
    assert fresh["id"] != voice["id"]
    assert fresh["state"]["decisions"] == ["We will use coconut milk."]
    assert not chat.messages.filter(provenance__voice_event_id="decision").exists()


def draft(turn_id, role="user", text="Partial transcript"):
    return {
        "turn_id": turn_id,
        "role": role,
        "text": text,
        "is_final": False,
        "delivery": "unknown",
        "created_at": datetime.now(UTC).isoformat(),
    }


def test_progressive_transcript_is_owner_scoped_bounded_and_finalized_only(voice_setup, django_user_model):
    user, client, chat = voice_setup
    voice, url = create(client, chat)
    vid = voice["id"]
    assert voice["transcript"] == []
    assert voice["runtime"] == realtime_voice.UNKNOWN_RUNTIME
    assert realtime_voice.claim_bridge(vid, "claim")
    drafts = [draft(f"turn-{i}", text="x" * 5000) for i in range(8)]
    runtime = {"user_state": "listening", "agent_state": "thinking", "observed_at": datetime.now(UTC).isoformat()}
    assert realtime_voice.publish_live_state(vid, "claim", drafts, runtime)
    current = client.get(url).json()
    assert len(current["transcript"]) == 4
    assert all(len(turn["text"]) == 4000 and not turn["is_final"] for turn in current["transcript"])
    assert current["events"] == []
    assert current["runtime"] == runtime
    assert realtime_voice.LIVE_STATE_KEY not in current["state"]
    assert not chat.messages.exists()
    realtime_voice.record_event(vid, "turn-7", "user", "Final transcript", bridge_claim_id="claim")
    assert realtime_voice.publish_live_state(vid, "claim", drafts, runtime)
    current = client.get(url).json()
    [final] = [turn for turn in current["transcript"] if turn["turn_id"] == "turn-7"]
    assert final["is_final"] and final["event_id"] == "turn-7" and final["text"] == "Final transcript"
    assert datetime.fromisoformat(final["created_at"]).tzinfo
    assert len(current["events"]) == 1
    other = django_user_model.objects.create_user("progressive-other", password="pw")
    client.force_login(other)
    assert client.get(url).status_code == 404
    assert client.get(url + "/events").status_code == 404
    client.force_login(user)
    for path in ("transcript", "runtime"):
        assert post(client, f"{url}/{path}", {"text": "forged", "agent_state": "speaking"}).status_code == 404


def test_browser_playback_reports_are_owner_scoped_bounded_and_never_history(voice_setup, django_user_model):
    user, client, chat = voice_setup
    voice, url = create(client, chat)
    report = url + "/client-audio"
    blocked = {"event_id": "r-1", "status": "playback_blocked", "detail": "NotAllowedError"}
    assert post(client, report, blocked).json() == {"recorded": True}
    assert post(client, report, blocked).json() == {"recorded": True}
    assert post(client, report, {"event_id": "r-1", "status": "playback_started"}).status_code == 409
    for invalid in (
        {"event_id": "r-2", "status": "delivered"},
        {"event_id": "r 2!", "status": "playback_started"},
        {"event_id": "r-2", "status": "playback_failed", "detail": "<speaker name>"},
    ):
        assert post(client, report, invalid).status_code == 400
    current = client.get(url).json()
    assert [(e["kind"], e["text"]) for e in current["events"]] == [
        ("client_audio", "Browser blocked assistant audio playback. (NotAllowedError)")
    ]
    assert current["transcript"] == [] and not chat.messages.exists()
    for index in range(realtime_voice.MAX_CLIENT_AUDIO_EVENTS - 1):
        assert post(client, report, {"event_id": f"n-{index}", "status": "track_subscribed"}).json()["recorded"]
    assert post(client, report, {"event_id": "over", "status": "turn_unplayed"}).json() == {"recorded": False}
    assert post(client, report, blocked).json() == {"recorded": True}
    other = django_user_model.objects.create_user("playback-other", password="pw")
    client.force_login(other)
    assert post(client, report, {"event_id": "x", "status": "playback_started"}).status_code == 404
    client.force_login(user)
    post(client, url + "/end", {})
    assert post(client, report, {"event_id": "late", "status": "playback_started"}).status_code == 409


def test_live_state_and_final_callbacks_are_claim_scoped_across_standby_stop_and_abandonment(voice_setup, settings):
    _, client, chat = voice_setup
    settings.REALTIME_VOICE_STANDBY_ENABLED = True
    voice, url = create(client, chat)
    vid = voice["id"]
    runtime = {"user_state": "listening", "agent_state": "speaking", "observed_at": datetime.now(UTC).isoformat()}
    assert realtime_voice.claim_bridge(vid, "first")
    assert realtime_voice.publish_live_state(vid, "first", [draft("draft")], runtime)
    assert post(client, url + "/standby", {}).status_code == 200
    assert realtime_voice.begin_standby_close(vid, "first")
    assert client.get(url).json()["runtime"] == realtime_voice.UNKNOWN_RUNTIME
    assert not realtime_voice.publish_live_state(vid, "first", [draft("late")], runtime)
    assert realtime_voice.finish_standby_close(vid, "first")
    assert client.get(url).json()["transcript"] == []
    assert post(client, url + "/resume", {}).json()["runtime"] == realtime_voice.UNKNOWN_RUNTIME
    assert realtime_voice.claim_bridge(vid, "second")
    assert not realtime_voice.publish_live_state(vid, "first", [draft("late")], runtime)
    assert realtime_voice.record_event(vid, "stale-final", "assistant", "Old callback", bridge_claim_id="first") is None
    assert realtime_voice.publish_live_state(vid, "second", [draft("new")], runtime)
    accepted_at = datetime.now(UTC)
    assert post(client, url + "/end", {}).json()["runtime"] == realtime_voice.UNKNOWN_RUNTIME
    assert realtime_voice.record_event(
        vid, "accepted", "assistant", "Accepted before stop", bridge_claim_id="second", received_at=accepted_at
    )
    assert realtime_voice.record_event(vid, "after", "assistant", "Too late", bridge_claim_id="second") is None
    assert not realtime_voice.publish_live_state(vid, "second", [draft("after")], runtime)
    ended = client.get(url).json()
    assert ended["runtime"] == realtime_voice.UNKNOWN_RUNTIME
    assert [(turn["turn_id"], turn["is_final"]) for turn in ended["transcript"]] == [("accepted", True)]
    fresh, fresh_url = create(client, chat)
    assert fresh["transcript"] == [] and fresh["runtime"] == realtime_voice.UNKNOWN_RUNTIME
    assert realtime_voice.claim_bridge(fresh["id"], "abandoned")
    with patch.object(realtime_voice.timezone, "now", return_value=datetime.now(UTC) + timedelta(seconds=121)):
        assert not realtime_voice.publish_live_state(fresh["id"], "abandoned", [draft("expired")], runtime)
        assert (
            realtime_voice.record_event(fresh["id"], "expired", "assistant", "Expired", bridge_claim_id="abandoned")
            is None
        )
        assert client.get(fresh_url).json()["status"] == "ended"
    assert client.get(fresh_url).json()["runtime"] == realtime_voice.UNKNOWN_RUNTIME


def test_transcript_keeps_only_last_hundred_final_events_and_never_duplicates(voice_setup):
    _, client, chat = voice_setup
    voice, url = create(client, chat)
    vid = voice["id"]
    for index in range(105):
        realtime_voice.record_event(vid, str(index), "assistant", f"Final {index}", "interrupted")
    realtime_voice.record_event(vid, "104", "assistant", "Final 104", "interrupted")
    current = client.get(url).json()
    assert len(current["events"]) == len(current["transcript"]) == 100
    assert len({turn["turn_id"] for turn in current["transcript"]}) == 100
    assert all(turn["is_final"] and turn["delivery"] == "interrupted" for turn in current["transcript"])


@pytest.mark.parametrize("restriction", ["kill_switch", "allowlist"])
def test_live_publisher_and_late_finals_obey_voice_access_switches(voice_setup, settings, restriction):
    _, client, chat = voice_setup
    voice, url = create(client, chat)
    vid = voice["id"]
    assert realtime_voice.claim_bridge(vid, "restricted")
    if restriction == "kill_switch":
        settings.REALTIME_VOICE_ENABLED = False
    else:
        settings.REALTIME_VOICE_USERS = set()
    assert not realtime_voice.publish_live_state(
        vid, "restricted", [draft("forbidden")], dict(realtime_voice.UNKNOWN_RUNTIME)
    )
    assert realtime_voice.record_event(vid, "forbidden", "user", "Forbidden", bridge_claim_id="restricted") is None
    assert client.get(url).status_code == 404
    assert not chat.messages.exists()
    assert not realtime_voice.RealtimeVoiceSession.objects.get(pk=vid).events.exists()


def test_healthy_bridge_renews_past_ninety_seconds_without_reopening_or_resetting_identity(voice_setup):
    _, client, chat = voice_setup
    voice, url = create(client, chat)
    start = datetime.now(UTC)
    with patch.object(realtime_voice.timezone, "now", return_value=start) as clock:
        assert realtime_voice.claim_bridge(voice["id"], "long-call")
        for elapsed in range(60, 601, 60):
            clock.return_value = start + timedelta(seconds=elapsed)
            assert realtime_voice.renew_bridge_lease(voice["id"], "long-call")
            observed = client.get(url).json()
            assert observed["status"] == "active" and observed["id"] == voice["id"]
            assert datetime.fromisoformat(observed["bridge_started_at"]) == start
            assert not realtime_voice.claim_bridge(voice["id"], "second-connection")
        assert post(client, url + "/end", {}).json()["status"] == "ended"
        assert not realtime_voice.renew_bridge_lease(voice["id"], "long-call")
        assert not realtime_voice.claim_bridge(voice["id"], "restart-ended")


@pytest.mark.parametrize("observer", ["poll", "token"])
@pytest.mark.parametrize("concurrent_transition", ["renew", "standby"])
def test_stale_poll_or_token_cannot_end_a_renewed_or_standby_session(
    voice_setup, settings, observer, concurrent_transition
):
    _, client, chat = voice_setup
    settings.REALTIME_VOICE_STANDBY_ENABLED = True
    voice, url = create(client, chat)
    assert realtime_voice.claim_bridge(voice["id"], "racing-lease")
    original_expired = realtime_voice.bridge_lease_expired
    stale_seen = False

    def observed_stale_snapshot(session, now=None):
        nonlocal stale_seen
        if not stale_seen:
            stale_seen = True
            if concurrent_transition == "standby":
                realtime_voice.RealtimeVoiceSession.objects.filter(pk=session.pk).update(standby_state="standby")
            else:
                realtime_voice.RealtimeVoiceSession.objects.filter(pk=session.pk).update(
                    state={
                        **session.state,
                        "_voice_bridge_lease": {
                            "claim_id": session.bridge_claim_id,
                            "seen_at": datetime.now(UTC).isoformat(),
                        },
                    }
                )
            return True
        return original_expired(session, now)

    with patch.object(realtime_voice, "bridge_lease_expired", side_effect=observed_stale_snapshot):
        if observer == "poll":
            assert client.get(url).json()["status"] == "active"
        else:
            assert post(client, url + "/token", {}).status_code == 409
    retained = client.get(url).json()
    assert retained["status"] == "active"
    assert retained["standby_state"] == ("standby" if concurrent_transition == "standby" else "live")
