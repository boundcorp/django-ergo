"""Actual installed voice SDK constructors, without sessions or provider requests."""

from types import SimpleNamespace

import pytest
from django.test import override_settings

from ergonaut.api import voice


def test_composer_missing_explicit_key_is_disabled(monkeypatch, settings):
    settings.VOICE_TRANSCRIPTION_ENABLED = True
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-fake")
    with override_settings(DJANGO_ERGO={"VOICE_OPENAI_API_KEY_ENV": "VOICE_ONLY"}):
        assert not voice._enabled()
        monkeypatch.setenv("VOICE_ONLY", "voice-fake")
        assert voice._enabled()


@pytest.mark.asyncio
async def test_text_bridge_tts_uses_elevenlabs_key_and_refuses_missing_key(monkeypatch):
    pytest.importorskip("livekit.plugins.elevenlabs")
    from ergonaut import realtime_voice_text_bridge as bridge

    monkeypatch.setattr(
        bridge,
        "media_scope",
        lambda *_: (
            None,
            {
                "tts_provider": "elevenlabs",
                "tts_model": "eleven_flash_v2_5",
                "tts_voice": "JBFqnCBsd6RMkjVDRZzb",
            },
        ),
    )
    monkeypatch.setattr(bridge.silero.VAD, "load", lambda **_: None)

    def stop_before_session(**_):
        raise RuntimeError("offline constructor check")

    monkeypatch.setattr(bridge, "AgentSession", stop_before_session)

    monkeypatch.setenv("ELEVENLABS_API_KEY", "eleven-fake-key")
    with pytest.raises(RuntimeError, match="offline constructor check"):
        await bridge.text_voice_session(SimpleNamespace(), "offline", "offline", {})

    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    with pytest.raises(ValueError, match="ELEVENLABS_API_KEY"):
        await bridge.text_voice_session(SimpleNamespace(), "offline", "offline", {})


def test_host_services_keep_selected_credentials_but_command_children_do_not(monkeypatch):
    from ergonaut import cli

    monkeypatch.setenv("BOUNDCORP_ORG_OPENAI_KEY", "fake-host-only")
    seen = []
    monkeypatch.setattr(cli.subprocess, "call", lambda *args, **kwargs: seen.append(kwargs["env"]) or 0)
    cli.run("offline-command")
    cli.run("offline-service", application=True)
    assert "BOUNDCORP_ORG_OPENAI_KEY" not in seen[0]
    assert seen[1]["BOUNDCORP_ORG_OPENAI_KEY"] == "fake-host-only"
