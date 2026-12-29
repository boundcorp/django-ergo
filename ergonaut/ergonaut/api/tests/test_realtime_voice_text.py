"""Offline Mode B voice suite: real DB, normal handler/tools/approvals, ElevenLabs TTS, STT prompt, privacy boundary."""

# ruff: noqa: F811 -- shared existing fixtures

import asyncio
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.db import close_old_connections
from django_ergo.bots import orchestrator
from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.providers import Providers
from django_ergo.conversation.inference_policy import PrivatePool
from django_ergo.conversation.messages import add_message
from django_ergo.conversation.models import StructuredCall, ThreadMessage
from ninja.errors import HttpError

from ergonaut.api import realtime_voice
from ergonaut.api.tests.test_realtime_voice_execution import (  # noqa: F401
    bot_folder,
    cook,
    deliver,
    held_messages,
    normal_voice,
    post,
    use_bots,
)
from ergonaut.apps.bots.models import RealtimeVoiceSession
from ergonaut.apps.bots.tests.fakes import say, tool_call
from ergonaut.realtime_voice_text import (
    PRIVATE_BOT_REFUSAL,
    availability,
    begin_utterance,
    claim_output,
    fail_utterance,
    finish_utterance,
    record_synthesis,
    require_session,
    stt_prompt_for_session,
    voice_authorization,
)
from ergonaut.realtime_voice_tts import (
    DEFAULT_ELEVENLABS_VOICE_ID,
    ElevenLabsTTSProvider,
    get_tts_provider,
    register_tts_provider,
)


@pytest.fixture
def mode_b_voice(normal_voice):
    return normal_voice


def submit(voice, identity, text="Check the disposable task code.", claim="mode-b-claim"):
    begin_utterance(voice.pk, claim, identity)
    return finish_utterance(voice.pk, claim, identity, text)


@pytest.mark.django_db(transaction=True)
def test_owner_scoped_authorization_without_json_allowlists(mode_b_voice, settings, monkeypatch):
    chat, target, voice = mode_b_voice
    request = SimpleNamespace(auth=chat.user)
    # Any own chat or thread works when REALTIME_VOICE_ENABLED=True and user in REALTIME_VOICE_USERS.
    created = realtime_voice.create_session(request, realtime_voice.CreateIn(chat_id=str(target.pk)))
    assert created["mode"] == "mode_b"
    assert realtime_voice.config(request, str(chat.pk))["available"] is True

    # Missing ElevenLabs key disables availability and fails closed in both API and bridge.
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    cfg = realtime_voice.config(request, str(chat.pk))
    assert not cfg["available"]
    assert "ELEVENLABS_API_KEY" in cfg["reason"]
    with pytest.raises(HttpError, match="ELEVENLABS_API_KEY"):
        realtime_voice.create_session(request, realtime_voice.CreateIn(chat_id=str(chat.pk)))
    with pytest.raises(ValueError, match="ELEVENLABS_API_KEY"):
        begin_utterance(voice.pk, "mode-b-claim", "missing-key")
    assert not voice.delegations.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["private_flag", "private_pool"])
def test_private_bot_refused_in_both_api_and_bridge_when_cloud_media_active(mode_b_voice, monkeypatch, kind):
    chat, _, voice = mode_b_voice
    pool = PrivatePool(
        name="personal",
        provider="fireworks",
        enabled=True,
        allowed_bots=frozenset({"personal"}),
        models={"flash": "accounts/fireworks/models/deepseek-v4p1-flash-1017"},
        default="flash",
    )
    private_bot = SimpleNamespace(
        name="personal",
        definition=BotDefinition(
            name="personal",
            private=(kind == "private_flag"),
            engine_config={"model": "personal/flash"} if kind == "private_pool" else {},
        ),
        private_pool=pool if kind == "private_pool" else None,
        providers=Providers(private_pools={"personal": pool}) if kind == "private_pool" else Providers(),
    )
    monkeypatch.setattr("ergonaut.api.bots.get_bot", lambda *_: private_bot)

    request = SimpleNamespace(auth=chat.user)
    cfg = realtime_voice.config(request, str(chat.pk))
    assert cfg["available"] is False
    assert cfg["reason"] == PRIVATE_BOT_REFUSAL

    with pytest.raises(HttpError) as exc:
        realtime_voice.create_session(request, realtime_voice.CreateIn(chat_id=str(chat.pk)))
    assert exc.value.status_code == 409
    assert PRIVATE_BOT_REFUSAL in str(exc.value)

    unclaimed = RealtimeVoiceSession.objects.create(chat=chat, user=chat.user, state={"voice_mode": "mode_b"})
    with pytest.raises(HttpError) as token_exc:
        realtime_voice.token(request, str(unclaimed.pk))
    assert token_exc.value.status_code == 409
    assert PRIVATE_BOT_REFUSAL in str(token_exc.value)

    with pytest.raises(ValueError, match=PRIVATE_BOT_REFUSAL):
        require_session(voice, "mode-b-claim")


@pytest.fixture
def local_tts_provider():
    class LocalTTSProvider:
        name = "local_kokoro"
        is_cloud = False

        def validate_config(self, *, model: str, voice: str) -> None:
            return None

        def estimate_cost_usd(self, **_kwargs):
            return Decimal("0")

        def build_livekit_tts(self, **_kwargs):
            return None

    register_tts_provider(LocalTTSProvider())
    try:
        yield "local_kokoro"
    finally:
        from ergonaut.realtime_voice_tts import _PROVIDERS

        _PROVIDERS.pop("local_kokoro", None)


@pytest.mark.django_db(transaction=True)
def test_private_bot_allowed_when_local_stt_and_local_tts_configured(
    mode_b_voice, settings, monkeypatch, local_tts_provider
):
    import httpx
    import openai
    from django_ergo.conversation.attachments import openai_transcription

    chat, _, _ = mode_b_voice
    private_bot = SimpleNamespace(
        name="personal",
        definition=BotDefinition(name="personal", private=True),
        private_pool=None,
        providers=Providers(),
    )
    monkeypatch.setattr("ergonaut.api.bots.get_bot", lambda *_: private_bot)

    settings.REALTIME_VOICE_TTS_PROVIDER = local_tts_provider
    settings.VOICE_TRANSCRIPTION_MODEL = "whisper-large-v3"
    settings.DJANGO_ERGO = {**settings.DJANGO_ERGO, "VOICE_TRANSCRIPTION_BASE_URL": "http://whisper.local:8080/v1"}
    grant = voice_authorization(chat, chat.user)
    assert grant["stt_model"] == "whisper-large-v3"
    assert grant["tts_provider"] == local_tts_provider
    assert availability(chat, chat.user)["enabled"] is True

    seen = []
    real_async_openai = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai,
        "AsyncOpenAI",
        lambda **kw: real_async_openai(
            **kw,
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: seen.append(str(req.url)) or httpx.Response(200, json={"text": "local whisper"})
                )
            ),
        ),
    )
    resp = async_to_sync(openai_transcription)(b"RIFF", "audio/wav", "a.wav", model="whisper-large-v3")
    assert resp.text == "local whisper"
    assert seen == ["http://whisper.local:8080/v1/audio/transcriptions"]


@pytest.mark.django_db(transaction=True)
def test_private_bot_stt_tts_privacy_boundaries_and_fireworks_guard(
    mode_b_voice, settings, monkeypatch, local_tts_provider
):
    chat, _, _ = mode_b_voice
    private_bot = SimpleNamespace(
        name="personal",
        definition=BotDefinition(name="personal", private=True),
        private_pool=None,
        providers=Providers(),
    )
    monkeypatch.setattr("ergonaut.api.bots.get_bot", lambda *_: private_bot)

    # VOICE_TRANSCRIPTION_PROVIDER="local" without a local base URL still targets api.openai.com -> refused.
    settings.VOICE_TRANSCRIPTION_PROVIDER = "local"
    settings.REALTIME_VOICE_TTS_PROVIDER = local_tts_provider
    settings.DJANGO_ERGO = {**settings.DJANGO_ERGO, "VOICE_TRANSCRIPTION_BASE_URL": ""}
    with pytest.raises(ValueError, match=PRIVATE_BOT_REFUSAL):
        voice_authorization(chat, chat.user)

    # Local STT + cloud TTS -> refused.
    settings.VOICE_TRANSCRIPTION_PROVIDER = "openai"
    settings.REALTIME_VOICE_TTS_PROVIDER = "elevenlabs"
    settings.DJANGO_ERGO = {**settings.DJANGO_ERGO, "VOICE_TRANSCRIPTION_BASE_URL": "http://whisper.local:8080/v1"}
    with pytest.raises(ValueError, match=PRIVATE_BOT_REFUSAL):
        voice_authorization(chat, chat.user)

    # Cloud STT + local TTS -> refused.
    settings.REALTIME_VOICE_TTS_PROVIDER = local_tts_provider
    settings.DJANGO_ERGO = {**settings.DJANGO_ERGO, "VOICE_TRANSCRIPTION_BASE_URL": ""}
    with pytest.raises(ValueError, match=PRIVATE_BOT_REFUSAL):
        voice_authorization(chat, chat.user)

    # Fireworks private inference endpoint is still refused on non-private bots too.
    public_bot = SimpleNamespace(
        name="kitchen",
        definition=BotDefinition(name="kitchen", private=False),
        private_pool=None,
        providers=Providers(),
    )
    monkeypatch.setattr("ergonaut.api.bots.get_bot", lambda *_: public_bot)
    settings.DJANGO_ERGO = {
        **settings.DJANGO_ERGO,
        "VOICE_TRANSCRIPTION_BASE_URL": "https://api.fireworks.ai/inference/v1",
    }
    with pytest.raises(ValueError, match="Realtime voice STT cannot use a private inference endpoint."):
        voice_authorization(chat, chat.user)


@pytest.mark.django_db(transaction=True)
def test_final_identity_not_captions_creates_one_exact_normal_request(mode_b_voice, use_bots, held_messages):
    chat, _, voice = mode_b_voice
    scripted = use_bots(say("The disposable code is cobalt-spoon."))
    realtime_voice.record_event(voice.pk, "native-caption", "user", "Do NOT execute this caption.")
    assert held_messages == []
    root = submit(voice, "utterance-one", "What is the current task code?")
    assert submit(voice, "utterance-one", "What is the current task code?").pk == root.pk
    with pytest.raises(ValueError, match="different text"):
        submit(voice, "utterance-one", "Conflicting replay must never execute.")
    assert held_messages == [str(root.pk)]
    assert root.text == "What is the current task code?"
    assert root.recipient_session_id == chat.pk and root.sender_session_id is None
    assert root.metadata["message_author"]["ref"] == str(chat.user_id)
    assert "turn_budget" not in root.metadata
    assert not chat.messages.filter(provenance__voice_session_id=str(voice.pk)).exists()
    deliver(root)
    assert root.status == "answered" and "cobalt-spoon" in root.reply_text
    assert "Current task code is cobalt-spoon" in str(scripted.calls[0])
    assert "Do NOT execute this caption" not in str(scripted.calls[0])


@pytest.mark.django_db(transaction=True)
def test_bounded_four_inflight_backpressure_and_unlimited_completed_turns(mode_b_voice, use_bots, held_messages):
    _, _, voice = mode_b_voice
    use_bots(*[say(f"Reply {i}") for i in range(10)])
    begin_utterance(voice.pk, "mode-b-claim", "concurrent")

    def finalize():
        close_old_connections()
        try:
            return finish_utterance(voice.pk, "mode-b-claim", "concurrent", "One identified request").pk
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: finalize(), range(2))
    assert first == second

    # Fill remaining 3 in-flight slots (total 4 in-flight).
    queued = [first]
    for index in range(3):
        queued.append(submit(voice, f"inflight-{index}", f"Concurrent request {index}").pk)
    assert len(held_messages) == 4

    # 5th concurrent request is rejected by bounded 4-in-flight backpressure.
    with pytest.raises(ValueError, match="Four background requests"):
        begin_utterance(voice.pk, "mode-b-claim", "fifth-inflight")

    # Once an in-flight request finishes, later turns succeed without a lifetime cap.
    deliver(ThreadMessage.objects.get(pk=queued[0]))
    for index in range(4):
        msg = submit(voice, f"later-{index}", f"Distinct finalized turn {index}")
        deliver(msg)
    assert voice.delegations.count() == 8


@pytest.mark.django_db(transaction=True)
def test_end_preserves_accepted_work_but_late_stt_and_stale_claims_cannot_admit(mode_b_voice, use_bots):
    _, _, voice = mode_b_voice
    use_bots(say("The accepted task survived hangup."))
    root = submit(voice, "accepted")
    begin_utterance(voice.pk, "mode-b-claim", "late")
    with pytest.raises(ValueError, match="no longer active"):
        begin_utterance(voice.pk, "replaced-claim", "stale")
    realtime_voice.end_voice_session(voice.pk)
    with pytest.raises(ValueError, match="no longer active"):
        finish_utterance(voice.pk, "mode-b-claim", "late", "Must not execute after End")
    fail_utterance(voice.pk, "mode-b-claim", "late")
    deliver(root)
    restored = realtime_voice.session_out(voice)
    assert restored["status"] == "ended" and voice.delegations.count() == 1
    assert any("survived hangup" in event["text"] for event in restored["events"] if event["kind"] == "result")
    assert finish_utterance(voice.pk, "mode-b-claim", "accepted", "Check the disposable task code.").pk == root.pk
    assert not voice.native_ledger.filter(namespace="text_turn", pending=True).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("approve", [False, True])
def test_mode_b_uses_real_normal_approval_and_child_identity(mode_b_voice, use_bots, monkeypatch, client, approve):
    chat, target, voice = mode_b_voice
    from ergonaut.realtime_voice_outbox import thread_update_event
    from ergonaut.realtime_voice_text import pending_outputs

    monkeypatch.setattr(orchestrator.ergo_thread_send.__bot_tool__, "requires_approval", True)
    use_bots(
        tool_call("ergo_thread_send", {"thread": str(target.pk), "message": "Approved disposable child"}),
        say("Applied the normal approval decision."),
        say("The approved child completed."),
    )
    root = submit(voice, "approval", "Ask that existing thread, subject to normal approval.")
    deliver(root)
    assert root.status == "waiting" and not ThreadMessage.objects.filter(sender_session=chat).exists()
    [waiting] = pending_outputs(voice.pk)
    assert waiting["message_id"] == str(root.pk) and waiting["status"] == "waiting"
    assert claim_output(voice.pk, "mode-b-claim", thread_update_event(voice.pk, waiting), waiting)
    assert pending_outputs(voice.pk) == []
    call = chat.structured_calls.get()
    ids = [item["id"] for item in call.metadata["pending_approvals"]]
    endpoint = f"/api/sessions/{chat.pk}/approvals"
    assert post(client, endpoint, {"approve": True, "approval_ids": ["stale"]}).status_code == 409
    assert post(client, endpoint, {"approve": approve, "approval_ids": ids}).status_code == 200
    children = ThreadMessage.objects.filter(sender_session=chat, recipient_session=target)
    assert children.count() == int(approve)
    if approve:
        assert children.get().metadata["voice_event_id"] == root.metadata["voice_event_id"]
        assert children.get().metadata["parent_thread_message"] == str(root.pk)
        child = children.get()
        deliver(child)
        child_outcome = next(row for row in pending_outputs(voice.pk) if row["message_id"] == str(child.pk))
        assert child_outcome["update_id"] == f"thread:{child.pk}:answered"
        assert child_outcome["event_id"] == root.metadata["voice_event_id"]
    root_outcome = next(row for row in pending_outputs(voice.pk) if row["message_id"] == str(root.pk))
    assert root_outcome["status"] == "answered" and "update_id" not in root_outcome
    assert post(client, endpoint, {"approve": True, "approval_ids": ids}).status_code == 409


@pytest.mark.django_db(transaction=True)
def test_stt_prompt_is_session_scoped_bounded_and_excludes_secrets_and_system_prompts(mode_b_voice):
    chat, target, voice = mode_b_voice
    chat.user_title = "Coconut Chicken Dinner"
    chat.system_prompt = "SECRET_SYSTEM_PROMPT_NEVER_LEAK"
    chat.save(update_fields=["user_title", "system_prompt"])
    async_to_sync(add_message)(target, "user", [{"block_type": "text", "text": "OTHER_THREAD_SECRET_TEXT"}])
    async_to_sync(add_message)(
        chat,
        "assistant",
        [{"block_type": "text", "text": "Use 2 tablespoons of gochujang and simmer for 10 minutes. " * 10}],
    )
    prompt = stt_prompt_for_session(voice)
    assert len(prompt) <= 600
    assert "Bot: kitchen" in prompt
    assert "Thread: Coconut Chicken Dinner" in prompt
    assert "gochujang" in prompt
    assert "SECRET_SYSTEM_PROMPT_NEVER_LEAK" not in prompt
    assert "OTHER_THREAD_SECRET_TEXT" not in prompt


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("ending", ["success", "provider_error", "late_after_end"])
def test_installed_sdk_batch_stt_passes_session_prompt_and_never_submits_failed_or_late_audio(
    mode_b_voice, monkeypatch, ending
):
    pytest.importorskip("livekit.agents")
    from livekit import rtc
    from livekit.agents import APIConnectOptions, APIError

    from ergonaut import realtime_voice_text_bridge as bridge

    chat, _, voice = mode_b_voice
    chat.user_title = "Pantry Check"
    chat.save(update_fields=["user_title"])
    response = SimpleNamespace(text="SDK-finalized disposable speech", usage=None)
    seen_prompts = []

    async def transcribe(*args, **kwargs):
        assert args[0][:4] == b"RIFF" and kwargs["model"] == "gpt-transcribe"
        seen_prompts.append(kwargs.get("prompt"))
        if ending == "provider_error":
            raise RuntimeError("secret provider detail must not be relayed")
        if ending == "late_after_end":
            await sync_to_async(realtime_voice.end_voice_session)(voice.pk)
        return response

    monkeypatch.setattr(bridge, "openai_transcription", transcribe)

    async def scenario():
        recognizer = bridge.OriginatingThreadSTT(str(voice.pk), "mode-b-claim")
        frame = rtc.AudioFrame(data=bytes(4800), sample_rate=24000, num_channels=1, samples_per_channel=2400)
        if ending == "success":
            result = await recognizer.recognize(buffer=frame, conn_options=APIConnectOptions(max_retry=0))
            assert result.alternatives[0].text == response.text
        else:
            with pytest.raises(APIError, match="Speech could not be submitted"):
                await recognizer.recognize(buffer=frame, conn_options=APIConnectOptions(max_retry=0))
        await recognizer.aclose()

    async_to_sync(scenario)()
    assert len(seen_prompts) == 1
    assert "Pantry Check" in seen_prompts[0]
    assert len(seen_prompts[0]) <= 600
    assert voice.delegations.count() == int(ending == "success")
    assert not voice.native_ledger.filter(namespace="text_turn", pending=True).exists()
    assert StructuredCall.objects.filter(kind="voice_transcription").count() == int(ending != "provider_error")


@pytest.mark.django_db(transaction=True)
def test_verified_result_is_formatted_for_speech_while_thread_keeps_markdown(mode_b_voice, use_bots):
    pytest.importorskip("livekit.agents")
    from ergonaut.realtime_voice_text_bridge import TextAssistant

    chat, _, voice = mode_b_voice
    rich_reply = "Verified result:\n```python\nprint('cobalt-spoon')\n```\nSee https://example.com/details"
    use_bots(say(rich_reply))
    root = submit(voice, "result")
    deliver(root)
    assert "```python" in root.reply_text  # Full rich markdown remains untouched in the chat thread.

    async def scenario():
        recognizer = SimpleNamespace(pending=0)
        assistant = TextAssistant(str(voice.pk), "mode-b-claim", None, None)
        assistant.recognizer = recognizer
        handle = SimpleNamespace(interrupted=False, exception=lambda: None)
        said = []

        class Output:
            def say(self, text, **_):
                said.append(text)
                return handle

        async def played(*_):
            return None

        assistant.observe_output = played
        with patch.object(TextAssistant, "session", new_callable=PropertyMock, return_value=Output()):
            assistant.user_speaking = True
            await assistant.deliver_results()
            assert said == []
            assistant.user_speaking = False
            await assistant.deliver_results()
            await assistant.deliver_results()
            assert len(said) == 1
            assert "I shared a code block in the chat." in said[0]
            assert "a link to example.com" in said[0]
            assert "```" not in said[0]
            assert "https://" not in said[0]

    async_to_sync(scenario)()
    [binding] = voice.native_ledger.filter(namespace="text_output")
    assert binding.data["root_event_id"] == root.metadata["voice_event_id"]
    assert binding.data["task_identity"] == f"root:{root.metadata['voice_event_id']}"
    event = voice.events.get(event_id=binding.data["result_event_id"])
    with pytest.raises(ValueError, match="no longer active"):
        claim_output(voice.pk, "stale-bridge", event, {"event_id": root.metadata["voice_event_id"]})


@pytest.mark.django_db(transaction=True)
def test_barge_in_interrupts_audio_not_accepted_work_and_keeps_new_turn(mode_b_voice, use_bots):
    pytest.importorskip("livekit.agents")
    from ergonaut.realtime_voice_text_bridge import TextAssistant

    _, _, voice = mode_b_voice
    use_bots(say("The first request has a verified answer."))
    answered = submit(voice, "answered")
    deliver(answered)
    pending = submit(voice, "pending", "Continue accepted work in the background.")

    async def scenario():
        assistant = TextAssistant(str(voice.pk), "mode-b-claim", None, None)
        assistant.recognizer = SimpleNamespace(pending=0)
        begun = asyncio.Event()
        stopped = asyncio.Event()

        class Playback:
            interrupted = False

            def __await__(self):
                return stopped.wait().__await__()

            def exception(self):
                return None

        playback = Playback()

        class Output:
            def say(self, *_args, **_kwargs):
                begun.set()
                return playback

            def interrupt(self, *, force):
                assert force
                playback.interrupted = True
                stopped.set()

        with patch.object(TextAssistant, "session", new_callable=PropertyMock, return_value=Output()):
            delivery = asyncio.create_task(assistant.deliver_results())
            await asyncio.wait_for(begun.wait(), timeout=3)
            assistant.user_state_changed(SimpleNamespace(new_state="speaking"))
            await asyncio.wait_for(delivery, timeout=3)
            await sync_to_async(submit)(voice, "barge-in", "New spoken request after interruption.")

    async_to_sync(scenario)()
    pending.refresh_from_db()
    assert pending.status == "queued"
    assert voice.events.filter(kind="assistant", delivery="interrupted").count() == 1
    assert voice.delegations.count() == 3


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "model,characters,expected",
    [
        ("eleven_flash_v2_5", 1000, "0.04000000"),
        ("eleven_turbo_v2_5", 250, "0.01000000"),
        ("eleven_unknown_model", 500, None),
    ],
)
def test_elevenlabs_synthesis_cost_and_usage_recording(mode_b_voice, model, characters, expected, caplog):
    chat, _, voice = mode_b_voice
    record_synthesis(
        voice.pk,
        "elevenlabs",
        model,
        SimpleNamespace(
            characters_count=characters,
            input_tokens=0,
            output_tokens=0,
            request_id="offline-el-req",
            speech_id="el-speech-1",
            audio_duration=1.2,
            cancelled=False,
        ),
    )
    row = StructuredCall.objects.get(kind="voice_synthesis")
    assert row.engine_type == "elevenlabs"
    assert row.model_name == model
    assert row.session_id == chat.pk and row.user_id == chat.user_id
    assert row.cost_usd == (Decimal(expected) if expected else None)
    assert row.metadata["synthesis"]["provider"] == "elevenlabs"
    assert row.metadata["synthesis"]["characters"] == characters
    assert row.metadata["synthesis"]["unpriced"] is (expected is None)
    assert "offline-never-contact-elevenlabs" not in caplog.text


def test_elevenlabs_provider_builds_livekit_plugin_without_leaking_key(monkeypatch):
    pytest.importorskip("livekit.plugins.elevenlabs")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "sk_test_never_log_me")
    provider = get_tts_provider("elevenlabs")
    assert isinstance(provider, ElevenLabsTTSProvider)
    assert provider.resolve_voice_id("") == DEFAULT_ELEVENLABS_VOICE_ID
    assert provider.resolve_voice_id("sarah") == "EXAVITQu4vr4xnSDxMaL"
    assert provider.resolve_voice_id("CustomVoiceId123") == "CustomVoiceId123"
    tts_instance = provider.build_livekit_tts(model="eleven_flash_v2_5", voice="JBFqnCBsd6RMkjVDRZzb")
    assert tts_instance._opts.model == "eleven_flash_v2_5"
    assert tts_instance._opts.voice_id == "JBFqnCBsd6RMkjVDRZzb"
    assert tts_instance._opts.api_key == "sk_test_never_log_me"


@pytest.mark.django_db(transaction=True)
def test_oldest_unannounced_answer_is_spoken_after_more_than_restore_window_requests(mode_b_voice, use_bots):
    pytest.importorskip("livekit.agents")
    from ergonaut.apps.bots.models import RealtimeVoiceDelegation
    from ergonaut.realtime_voice_outbox import thread_update_event
    from ergonaut.realtime_voice_text_bridge import TextAssistant

    chat, _, voice = mode_b_voice
    prior = ThreadMessage.objects.bulk_create(
        [
            ThreadMessage(
                recipient_session=chat,
                text=f"Prior request {index}",
                status="answered",
                reply_text="Already announced.",
                metadata={
                    "voice_session_id": str(voice.pk),
                    "voice_event_id": f"prior-{index}",
                    "voice_execution_mode": "normal_thread",
                },
            )
            for index in range(100)
        ]
    )
    RealtimeVoiceDelegation.objects.bulk_create(
        [
            RealtimeVoiceDelegation(session=voice, event_id=row.metadata["voice_event_id"], text=row.text, message=row)
            for row in prior
        ]
    )
    for row in prior:
        task = {
            "message_id": str(row.pk),
            "event_id": row.metadata["voice_event_id"],
            "status": "answered",
            "result": row.reply_text,
        }
        assert claim_output(voice.pk, "mode-b-claim", thread_update_event(voice.pk, task), task)
    use_bots(say("The oldest accepted request finally completed."))
    oldest = submit(voice, "oldest")
    for index in range(3):
        submit(voice, f"newer-{index}", f"Later distinct request {index}")
    deliver(oldest)
    snapshot = realtime_voice.bridge_state(voice.pk, include_briefing=False)
    assert snapshot["thread_updates"] == []

    async def scenario():
        assistant = TextAssistant(str(voice.pk), "mode-b-claim", None, None)
        assistant.recognizer = SimpleNamespace(pending=0)
        said = []

        class Output:
            def say(self, text, **_):
                said.append(text)
                return None

        async def played(*_):
            return None

        assistant.observe_output = played
        with patch.object(TextAssistant, "session", new_callable=PropertyMock, return_value=Output()):
            await assistant.deliver_results()
        assert said == ["The oldest accepted request finally completed."]

    async_to_sync(scenario)()


@pytest.mark.django_db(transaction=True)
def test_end_between_output_claim_and_authoritative_event_write_never_starts_tts(mode_b_voice, use_bots, monkeypatch):
    pytest.importorskip("livekit.agents")
    from ergonaut import realtime_voice_text_bridge as bridge

    _, _, voice = mode_b_voice
    use_bots(say("Verified result retained after End."))
    root = submit(voice, "ending")
    deliver(root)
    original_claim = bridge.claim_output

    def claim_then_end(*args):
        claimed = original_claim(*args)
        if claimed:
            realtime_voice.end_voice_session(voice.pk)
        return claimed

    monkeypatch.setattr(bridge, "claim_output", claim_then_end)

    async def scenario():
        assistant = bridge.TextAssistant(str(voice.pk), "mode-b-claim", None, None)
        assistant.recognizer = SimpleNamespace(pending=0)
        said = []

        class Output:
            def say(self, text, **_):
                said.append(text)
                return None

        async def played(*_):
            return None

        assistant.observe_output = played
        with patch.object(bridge.TextAssistant, "session", new_callable=PropertyMock, return_value=Output()):
            await assistant.deliver_results()
        assert said == []

    async_to_sync(scenario)()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("ended", [False, True])
@pytest.mark.parametrize("child", [False, True])
def test_normal_worker_completion_keeps_durable_root_after_its_state_is_replaced(
    mode_b_voice, bot_folder, use_bots, settings, ended, child
):
    from django_ergo.bots import webhooks, workers
    from django_ergo.conversation.models import Worker

    from ergonaut.realtime_voice_text import pending_outputs

    chat, target, voice = mode_b_voice
    tools = bot_folder / "tools" / "pantry.py"
    tools.write_text(
        tools.read_text()
        + """
from django_ergo.bots import bot_task

@bot_task
def finish_later(ctx):
    ctx.state.clear()
    return "Verified worker result: cobalt-spoon."

@bot_tool(takes_context=True)
def launch_later(ctx):
    return str(ctx.workers.start("finish_later", title="Disposable voice worker").pk)

@bot_tool(takes_context=True)
def request_child(ctx, thread_id: str):
    from django_ergo.bots.messaging import send
    from django_ergo.conversation.models import ConversationSession
    target = ConversationSession.objects.get(pk=thread_id)
    return str(send(ctx.session, target, "Start the disposable worker.", registry=ctx.bot.registry).pk)
"""
    )
    held_workers = []
    settings.DJANGO_ERGO = {
        **settings.DJANGO_ERGO,
        "WORKER_RUNNER": lambda identity, delay: held_workers.append(identity),
    }
    responses = [
        tool_call("launch_later", {}),
        say("The worker is running."),
        say("Verified worker result: cobalt-spoon."),
    ]
    if child:
        responses[:0] = [
            tool_call("request_child", {"thread_id": str(target.pk)}),
            say("The child thread has the request."),
        ]
    use_bots(*responses)
    root = submit(voice, "worker-root", "Start the disposable background worker.")
    deliver(root)
    origin = root
    if child:
        origin = ThreadMessage.objects.get(sender_session=chat, recipient_session=target)
        deliver(origin)
    [worker_id] = held_workers
    worker = Worker.objects.get(pk=worker_id)
    if ended:
        realtime_voice.end_voice_session(voice.pk)
    assert workers.run(worker_id, webhooks.get_registry()) == "completed"
    notification = ThreadMessage.objects.get(metadata__worker=worker_id, metadata__worker_finished=True)
    assert notification.metadata["voice_session_id"] == str(voice.pk)
    assert notification.metadata["voice_event_id"] == root.metadata["voice_event_id"]
    assert notification.metadata["parent_thread_message"] == str(origin.pk)
    assert notification.metadata["message_author"]["kind"] == "system"
    assert notification.metadata["message_author"]["ref"] == f"worker:{worker.pk}"
    deliver(notification)
    assert notification.status == "answered" and "cobalt-spoon" in notification.reply_text
    restored = realtime_voice.session_out(voice)
    update = next(row for row in restored["thread_updates"] if row["update_id"] == f"thread:{notification.pk}:answered")
    assert update["event_id"] == root.metadata["voice_event_id"] and update["observation"] is False
    worker.refresh_from_db()
    assert worker.state == {} and worker.status == "completed"
    if ended:
        assert pending_outputs(voice.pk) == []
    else:
        outcome = next(row for row in pending_outputs(voice.pk) if row["message_id"] == str(notification.pk))
        assert outcome["event_id"] == root.metadata["voice_event_id"]
        assert outcome["update_id"] == f"thread:{notification.pk}:answered"
        assert outcome["result"] == notification.reply_text


@pytest.mark.django_db(transaction=True)
def test_owner_disconnect_rejects_drained_stt_but_preserves_previously_accepted_work(
    mode_b_voice, use_bots, monkeypatch
):
    pytest.importorskip("livekit.agents")
    from livekit import rtc
    from livekit.agents import APIConnectOptions, APIError

    from ergonaut import realtime_voice_text_bridge as bridge

    chat, _, voice = mode_b_voice
    use_bots(say("The accepted task survived transport loss."))
    accepted = submit(voice, "before-transport-loss")

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        room = rtc.Room()
        observations = {}

        async def transcribe(*_args, **_kwargs):
            started.set()
            await release.wait()
            return SimpleNamespace(text="Late drained speech must not start work.", usage=None)

        class DrainingSession:
            current_speech = None

            def __init__(self, **_):
                pass

            def on(self, _event):
                return lambda callback: callback

            async def start(self, *, agent, **_):
                frame = rtc.AudioFrame(data=bytes(4800), sample_rate=24000, num_channels=1, samples_per_channel=2400)
                self.recognition = asyncio.create_task(
                    agent.recognizer.recognize(buffer=frame, conn_options=APIConnectOptions(max_retry=0))
                )
                await started.wait()
                room.emit("participant_disconnected", SimpleNamespace(identity=f"user-{chat.user_id}"))

            async def aclose(self):
                observations["status_before_drain"] = await sync_to_async(
                    lambda: RealtimeVoiceSession.objects.get(pk=voice.pk).status
                )()
                release.set()
                try:
                    await self.recognition
                except APIError:
                    observations["rejected"] = True

        async def connected():
            pass

        monkeypatch.setattr(bridge, "openai_transcription", transcribe)
        monkeypatch.setattr(bridge, "AgentSession", DrainingSession)
        monkeypatch.setattr(
            bridge,
            "get_tts_provider",
            lambda _name: SimpleNamespace(
                build_livekit_tts=lambda **_kw: SimpleNamespace(on=lambda *_: lambda f: f, aclose=connected)
            ),
        )
        ctx = SimpleNamespace(room=room, connect=connected, shutdown=lambda **_: None)
        await bridge.text_voice_session(ctx, str(voice.pk), "mode-b-claim", {"user_id": chat.user_id})
        assert observations["status_before_drain"] == "ended"
        assert observations.get("rejected") is True

    async_to_sync(scenario)()
    assert voice.delegations.count() == 1
    assert not voice.native_ledger.filter(namespace="text_turn", pending=True).exists()
    deliver(accepted)
    assert accepted.status == "answered" and "survived transport loss" in accepted.reply_text
