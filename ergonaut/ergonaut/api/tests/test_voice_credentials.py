"""Actual installed voice SDK constructors, without sessions or provider requests."""

from django.test import override_settings

from ergonaut.api import voice


def test_composer_missing_explicit_key_is_disabled(monkeypatch, settings):
    settings.VOICE_TRANSCRIPTION_ENABLED = True
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-fake")
    with override_settings(DJANGO_ERGO={"VOICE_OPENAI_API_KEY_ENV": "VOICE_ONLY"}):
        assert not voice._enabled()
        monkeypatch.setenv("VOICE_ONLY", "voice-fake")
        assert voice._enabled()


def test_host_services_keep_selected_credentials_but_command_children_do_not(monkeypatch):
    from ergonaut import cli

    monkeypatch.setenv("BOUNDCORP_ORG_OPENAI_KEY", "fake-host-only")
    seen = []
    monkeypatch.setattr(cli.subprocess, "call", lambda *args, **kwargs: seen.append(kwargs["env"]) or 0)
    cli.run("offline-command")
    cli.run("offline-service", application=True)
    assert "BOUNDCORP_ORG_OPENAI_KEY" not in seen[0]
    assert seen[1]["BOUNDCORP_ORG_OPENAI_KEY"] == "fake-host-only"
