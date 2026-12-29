"""Offline Mode B voice bridge entrypoint and Silero VAD integration tests."""

# ruff: noqa: F811 -- imported pytest fixtures are intentional.

import asyncio
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync, sync_to_async

pytest.importorskip("livekit.plugins.silero")
from livekit import rtc
from livekit.agents import AgentSession
from livekit.agents.voice.io import AudioInput
from livekit.plugins import silero

from ergonaut import realtime_voice_bridge as bridge
from ergonaut import realtime_voice_text_bridge as text_bridge
from ergonaut.api import realtime_voice
from ergonaut.api.tests.test_realtime_voice_execution import (  # noqa: F401
    bot_folder,
    cook,
    held_messages,
    normal_voice,
    use_bots,
)
from ergonaut.apps.bots.models import RealtimeVoiceSession
from ergonaut.apps.bots.tests.fakes import say


@pytest.mark.django_db(transaction=True)
def test_voice_session_rejects_invalid_room_and_unclaimed_session(normal_voice, settings):
    _, _, voice = normal_voice
    shutdowns = []

    def make_ctx(room_name):
        return SimpleNamespace(
            job=SimpleNamespace(room=SimpleNamespace(name=room_name)),
            shutdown=lambda *, reason: shutdowns.append(reason),
        )

    async_to_sync(bridge.voice_session)(make_ctx("wrong-prefix-123"))
    async_to_sync(bridge.voice_session)(make_ctx(f"{settings.REALTIME_VOICE_ROOM_PREFIX}not-a-uuid"))
    # voice is already claimed by normal_voice fixture, so claiming again is rejected.
    async_to_sync(bridge.voice_session)(make_ctx(f"{settings.REALTIME_VOICE_ROOM_PREFIX}{voice.pk}"))
    assert shutdowns == ["invalid room", "invalid room", "voice session not active, already claimed, or not allowed"]


@pytest.mark.django_db(transaction=True)
def test_voice_session_dispatches_mode_b_and_cleans_up_on_init_failure(
    cook, bot_folder, use_bots, settings, monkeypatch
):
    from django_ergo.conversation.models import ConversationSession

    use_bots(say("Unused"))
    monkeypatch.setenv("OPENAI_API_KEY", "offline-never-contact-provider")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "offline-never-contact-elevenlabs")
    settings.REALTIME_VOICE_ENABLED = True
    settings.REALTIME_VOICE_USERS = {cook.get_username()}

    chat = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    result = realtime_voice.create_session(SimpleNamespace(auth=cook), realtime_voice.CreateIn(chat_id=str(chat.pk)))
    vid = result["id"]

    async def boom(*_args, **_kwargs):
        raise RuntimeError("simulated-bridge-failure")

    shutdowns = []
    ctx = SimpleNamespace(
        job=SimpleNamespace(room=SimpleNamespace(name=f"{settings.REALTIME_VOICE_ROOM_PREFIX}{vid}")),
        shutdown=lambda *, reason: shutdowns.append(reason),
    )
    with patch.object(bridge, "text_voice_session", side_effect=boom):
        with pytest.raises(RuntimeError, match="simulated-bridge-failure"):
            async_to_sync(bridge.voice_session)(ctx)

    assert shutdowns == ["voice initialization failed"]
    session = RealtimeVoiceSession.objects.get(pk=vid)
    assert session.status == "ended"
    lifecycle = [json.loads(e.text) for e in session.events.filter(kind="lifecycle")]
    assert any(item["boundary"] == "bridge_exit" and item["reason"] == "exception" for item in lifecycle)
    assert any(item["boundary"] == "session_ended" for item in lifecycle)


@pytest.mark.django_db(transaction=True)
def test_voice_session_end_to_end_standby_close_in_mode_b(cook, bot_folder, use_bots, settings, monkeypatch):
    from django_ergo.conversation.models import ConversationSession

    use_bots(say("Unused"))
    monkeypatch.setenv("OPENAI_API_KEY", "offline-never-contact-provider")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "offline-never-contact-elevenlabs")
    settings.REALTIME_VOICE_ENABLED = True
    settings.REALTIME_VOICE_STANDBY_ENABLED = True
    settings.REALTIME_VOICE_USERS = {cook.get_username()}

    chat = ConversationSession.objects.create(user=cook, bot_name="kitchen")
    result = realtime_voice.create_session(SimpleNamespace(auth=cook), realtime_voice.CreateIn(chat_id=str(chat.pk)))
    vid = result["id"]

    class Room:
        def __init__(self):
            self.handlers = {}
            self.disconnected = False

        def on(self, name):
            def register(fn):
                self.handlers[name] = fn
                return fn

            return register

        async def disconnect(self):
            self.disconnected = True
            if "disconnected" in self.handlers:
                self.handlers["disconnected"]()

    class Session:
        current_speech = None

        def __init__(self, **_kwargs):
            self.handlers = {}

        def on(self, name):
            def register(fn):
                self.handlers[name] = fn
                return fn

            return register

        async def start(self, **_kwargs):
            started.set()

        async def aclose(self):
            pass

    started = asyncio.Event()
    room = Room()
    shutdowns = []

    async def scenario():
        ctx = SimpleNamespace(
            job=SimpleNamespace(room=SimpleNamespace(name=f"{settings.REALTIME_VOICE_ROOM_PREFIX}{vid}")),
            room=room,
            connect=AsyncNoop(),
            shutdown=lambda *, reason: shutdowns.append(reason),
        )
        with (
            patch.object(text_bridge, "AgentSession", Session),
            patch.object(text_bridge.silero.VAD, "load", return_value=None),
            patch.object(
                text_bridge,
                "get_tts_provider",
                return_value=SimpleNamespace(
                    build_livekit_tts=lambda **_kw: SimpleNamespace(on=lambda *_: lambda f: f, aclose=AsyncNoop())
                ),
            ),
        ):
            task = asyncio.create_task(bridge.voice_session(ctx))
            await asyncio.wait_for(started.wait(), timeout=5)
            await sync_to_async(realtime_voice.request_standby)(SimpleNamespace(auth=cook), vid)
            await asyncio.wait_for(task, timeout=5)

    class AsyncNoop:
        async def __call__(self, *_a, **_kw):
            return None

    async_to_sync(scenario)()
    state = realtime_voice.bridge_state(vid, include_briefing=False)
    assert state["status"] == "active"
    assert state["standby_state"] == "standby"
    assert room.disconnected
    assert shutdowns == ["voice bridge closed"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("spoken", [False, True])
def test_silero_vad_drives_mode_b_user_states_offline(normal_voice, held_messages, spoken):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg with flite is required")
    speech = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "flite=text='Please check the pantry for coconut milk'",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "s16le",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
    ).stdout
    _, _, voice = normal_voice

    class Input(AudioInput):
        def __init__(self):
            super().__init__(label="synthetic PCM")
            self.frames = asyncio.Queue()

        async def __anext__(self):
            return await self.frames.get()

    async def scenario():
        recognizer = text_bridge.OriginatingThreadSTT(str(voice.pk), "mode-b-claim")
        assistant = text_bridge.TextAssistant(str(voice.pk), "mode-b-claim", recognizer, None)
        vad = silero.VAD.load()
        session = AgentSession(vad=vad)
        audio = Input()
        session.input.audio = audio
        states = []
        ended = asyncio.Event()
        inferred = asyncio.Event()

        @vad.on("metrics_collected")
        def on_inference(_event):
            inferred.set()

        @session.on("user_state_changed")
        def state_changed(event):
            states.append(event.new_state)
            assistant.user_state_changed(event)
            if "speaking" in states and event.new_state == "listening":
                ended.set()

        try:
            await session.start(agent=assistant, record=False, session_host=False)
            pcm = (speech if spoken else b"") + bytes(16000 * 2 * 2)
            for offset in range(0, len(pcm) - 639, 640):
                audio.frames.put_nowait(rtc.AudioFrame(pcm[offset : offset + 640], 16000, 1, 320))
            await asyncio.wait_for(inferred.wait(), timeout=10)
            if spoken:
                await asyncio.wait_for(ended.wait(), timeout=10)
                assert "speaking" in states
            else:
                assert "speaking" not in states
            assert not held_messages  # VAD alone never dispatches without recognized speech
        finally:
            assistant.closed = True
            await session.aclose()
            await recognizer.aclose()

    async_to_sync(scenario)()
