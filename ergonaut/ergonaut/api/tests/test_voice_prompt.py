from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django_ergo.conversation.attachments import MAX_TRANSCRIPTION_PROMPT_CHARS
from django_ergo.conversation.models import ContentBlockType, ConversationSession, MessageBlock, SessionMessage

from ergonaut.api import voice


def _add_message(session, sequence, role, text, block_type=ContentBlockType.TEXT):
    msg = SessionMessage.objects.create(session=session, sequence=sequence, role=role)
    MessageBlock.objects.create(message=msg, sequence=0, block_type=block_type, text=text)
    return msg


def test_build_voice_transcription_prompt_empty_and_none(db, django_user_model):
    assert voice.build_voice_transcription_prompt(None) is None
    user = django_user_model.objects.create_user("empty-voice-user")
    empty_session = ConversationSession.objects.create(user=user, bot_name="", engine_type="openai")
    assert voice.build_voice_transcription_prompt(empty_session) is None
    blank_session = ConversationSession.objects.create(user=user, bot_name="   ", engine_type="openai")
    assert voice.build_voice_transcription_prompt(blank_session) is None


def test_build_voice_transcription_prompt_strips_nul_and_control_chars_from_in_memory_session():
    session = SimpleNamespace(
        pk=None,
        bot_name="dev\x00box",
        user_title="Fix\x00\x07 live\r\ndictation\x1f",
        metadata={},
    )
    prompt = voice.build_voice_transcription_prompt(session)
    assert prompt == "Bot: dev box | Thread: Fix live dictation"


@pytest.mark.parametrize("bot_name", ["devbox", "boundcorp", "storytime"])
def test_build_voice_transcription_prompt_includes_bot_title_and_scoped_messages(db, django_user_model, bot_name):
    owner = django_user_model.objects.create_user(f"owner-{bot_name}")
    other = django_user_model.objects.create_user(f"other-{bot_name}")
    session = ConversationSession.objects.create(
        user=owner,
        bot_name=bot_name,
        user_title="Fix\x07 live\ndictation",
        engine_type="openai",
    )
    other_session_same_user = ConversationSession.objects.create(
        user=owner,
        bot_name="otherbot",
        user_title="Secret same user title",
        engine_type="openai",
    )
    other_user_session = ConversationSession.objects.create(
        user=other,
        bot_name="secretbot",
        user_title="Secret other user title",
        engine_type="openai",
    )
    _add_message(session, 1, "user", "Check\tSpeechRecognition\x1f and MediaRecorder")
    _add_message(session, 2, "assistant", "We updated VoiceRecorder.tsx")
    _add_message(session, 3, "assistant", "internal thinking secret", block_type=ContentBlockType.THINKING)
    _add_message(other_session_same_user, 1, "user", "CROSS_SESSION_LEAK_TOKEN")
    _add_message(other_user_session, 1, "user", "CROSS_USER_LEAK_TOKEN")

    prompt = voice.build_voice_transcription_prompt(session)
    assert prompt is not None
    assert f"Bot: {bot_name}" in prompt
    assert "Thread: Fix live dictation" in prompt
    assert "SpeechRecognition and MediaRecorder" in prompt
    assert "VoiceRecorder.tsx" in prompt
    assert "internal thinking secret" not in prompt
    assert "CROSS_SESSION_LEAK_TOKEN" not in prompt
    assert "CROSS_USER_LEAK_TOKEN" not in prompt
    assert "Secret same user title" not in prompt
    assert "Secret other user title" not in prompt
    assert "\x07" not in prompt
    assert "\x1f" not in prompt
    assert "\n" not in prompt
    assert len(prompt) <= MAX_TRANSCRIPTION_PROMPT_CHARS


def test_build_voice_transcription_prompt_caps_at_budget_and_keeps_newest(db, django_user_model):
    user = django_user_model.objects.create_user("cap-voice-user")
    session = ConversationSession.objects.create(
        user=user,
        bot_name="devbox",
        metadata={"title": "Long conversation " + ("t" * 200)},
        engine_type="openai",
    )
    for idx in range(1, 12):
        _add_message(session, idx, "user", f"Turn{idx:02d} " + ("alpha " * 30))

    prompt = voice.build_voice_transcription_prompt(session)
    assert prompt is not None
    assert len(prompt) <= MAX_TRANSCRIPTION_PROMPT_CHARS
    assert "Bot: devbox" in prompt
    assert "Thread: Long conversation" in prompt
    assert "Turn11" in prompt
    assert "Turn01" not in prompt


def test_post_voice_passes_session_context_prompt_and_preserves_empty_behavior(
    test_user, django_user_model, settings, monkeypatch
):
    user, client = test_user
    settings.VOICE_TRANSCRIPTION_ENABLED = True
    settings.VOICE_TRANSCRIPTION_MODEL = "gpt-transcribe"
    settings.VOICE_TRANSCRIPTION_PER_MINUTE = 10
    settings.VOICE_TRANSCRIPTION_PER_DAY = 100
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(voice, "_duration", lambda *_: 1.0)
    transcribe = AsyncMock(return_value=SimpleNamespace(text="retire A, B only", usage=None))
    monkeypatch.setattr(voice, "openai_transcription", transcribe)

    def audio():
        return SimpleUploadedFile("voice.wav", b"RIFF\0\0\0\0WAVEdata", content_type="audio/wav")

    rich = ConversationSession.objects.create(
        user=user,
        bot_name="devbox",
        user_title="Composer dictation",
        engine_type="openai",
    )
    _add_message(rich, 1, "user", "retire A, B only in VoiceRecorder")
    response = client.post(f"/api/sessions/{rich.id}/voice", {"audio": audio()})
    assert response.status_code == 200
    assert response.json() == {"text": "retire A, B only"}
    assert transcribe.call_args.kwargs["model"] == "gpt-transcribe"
    assert "prompt" in transcribe.call_args.kwargs
    passed_prompt = transcribe.call_args.kwargs["prompt"]
    assert "Bot: devbox" in passed_prompt
    assert "Thread: Composer dictation" in passed_prompt
    assert "retire A, B only in VoiceRecorder" in passed_prompt

    transcribe.reset_mock()
    blank_context = ConversationSession.objects.create(user=user, bot_name="   ", engine_type="openai")
    response = client.post(f"/api/sessions/{blank_context.id}/voice", {"audio": audio()})
    assert response.status_code == 200
    assert "prompt" not in transcribe.call_args.kwargs

    transcribe.reset_mock()
    other = django_user_model.objects.create_user("voice-prompt-other")
    other_session = ConversationSession.objects.create(
        user=other,
        bot_name="storytime",
        user_title="Private thread",
        engine_type="openai",
    )
    assert client.post(f"/api/sessions/{other_session.id}/voice", {"audio": audio()}).status_code == 404
    assert not transcribe.called


@pytest.mark.parametrize("metadata", [[], 123, None, {"title": 123}, {"title": {"k": "v"}}])
@pytest.mark.parametrize("invalid", [123, {"k": "v"}])
def test_prompt_ignores_malformed_optional_fields(metadata, invalid):
    session = SimpleNamespace(pk=None, bot_name=invalid, user_title=invalid, metadata=metadata)
    assert voice.build_voice_transcription_prompt(session) is None


def test_bot_only_prompt_never_queries_session_messages(db, django_assert_num_queries):
    session = SimpleNamespace(pk=123, bot_name="devbox", user_title="Main", metadata={"title": "Private"})
    with django_assert_num_queries(0):
        assert voice.build_voice_transcription_prompt(session, include_session_context=False) == "Bot: devbox"


def test_prompt_excludes_untrusted_roles(db, django_user_model):
    user = django_user_model.objects.create_user("prompt-roles")
    session = ConversationSession.objects.create(user=user, bot_name="devbox", engine_type="openai")
    _add_message(session, 1, "user", "public words")
    _add_message(session, 2, "assistant", "public reply")
    _add_message(session, 3, "system", "SYSTEM_SECRET")
    _add_message(session, 4, "tool", "TOOL_SECRET")
    prompt = voice.build_voice_transcription_prompt(session)
    assert "User: public words" in prompt
    assert "Assistant: public reply" in prompt
    assert "SECRET" not in prompt


@pytest.mark.parametrize("scope", [None, "session", "bot_only", "unknown", " BOT_ONLY "])
def test_post_voice_context_scope_and_prompt_failure(test_user, settings, monkeypatch, scope):
    user, client = test_user
    settings.VOICE_TRANSCRIPTION_ENABLED = True
    settings.VOICE_TRANSCRIPTION_PER_MINUTE = 10
    settings.VOICE_TRANSCRIPTION_PER_DAY = 100
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(voice, "_duration", lambda *_: 1.0)
    transcribe = AsyncMock(return_value=SimpleNamespace(text="spoken", usage=None))
    monkeypatch.setattr(voice, "openai_transcription", transcribe)
    session = ConversationSession.objects.create(user=user, bot_name="devbox", user_title="Main", engine_type="openai")
    _add_message(session, 1, "user", "MAIN_PRIVATE_MESSAGE")

    def post():
        data = {"audio": SimpleUploadedFile("voice.wav", b"RIFF\0\0\0\0WAVEdata", content_type="audio/wav")}
        if scope is not None:
            data["context_scope"] = scope
        return client.post(f"/api/sessions/{session.id}/voice", data)

    assert post().status_code == 200
    prompt = transcribe.call_args.kwargs["prompt"]
    if scope in (None, "session"):
        assert "Thread: Main" in prompt
        assert "MAIN_PRIVATE_MESSAGE" in prompt
    else:
        assert prompt == "Bot: devbox"

    def broken_context(*args, **kwargs):
        raise ValueError("bad optional context")

    monkeypatch.setattr(voice, "build_voice_transcription_prompt", broken_context)
    transcribe.reset_mock()
    response = post()
    assert response.status_code == 200
    assert response.json() == {"text": "spoken"}
    assert "prompt" not in transcribe.call_args.kwargs


@pytest.mark.parametrize("metadata", [["bad"], [], 123, None, {"title": 123}, {"title": {"k": "v"}}])
def test_prompt_keeps_valid_bot_with_malformed_metadata(metadata):
    session = SimpleNamespace(pk=None, bot_name="devbox", user_title=None, metadata=metadata)
    assert voice.build_voice_transcription_prompt(session) == "Bot: devbox"


@pytest.mark.parametrize("invalid", [123, {"k": "v"}])
def test_prompt_keeps_valid_optional_fields_when_other_fields_are_invalid(invalid):
    session = SimpleNamespace(pk=None, bot_name=invalid, user_title="Valid title", metadata=None)
    assert voice.build_voice_transcription_prompt(session) == "Thread: Valid title"
    session.bot_name = "devbox"
    session.user_title = invalid
    session.metadata = {"title": "Fallback"}
    assert voice.build_voice_transcription_prompt(session) == "Bot: devbox | Thread: Fallback"
