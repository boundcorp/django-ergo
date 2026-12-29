"""Mode B execution invariants: owner-scoping, privacy boundary, approvals, causality, no retries."""

# ruff: noqa: F811 -- imported pytest fixtures are intentional.

import json
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync
from django_ergo.bots import messaging, orchestrator, webhooks
from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.providers import Providers
from django_ergo.conversation.inference_policy import PrivatePool
from django_ergo.conversation.messages import add_message
from django_ergo.conversation.models import ConversationSession, ThreadMessage

from ergonaut.api import realtime_voice
from ergonaut.apps.bots.models import RealtimeVoiceSession
from ergonaut.apps.bots.tests.fakes import say, tool_call
from ergonaut.apps.bots.tests.test_api import bot_folder, cook, use_bots  # noqa: F401
from ergonaut.realtime_voice_execution import is_private_bot
from ergonaut.realtime_voice_outbox import claim_announcement, thread_update_event
from ergonaut.realtime_voice_text import PRIVATE_BOT_REFUSAL, begin_utterance, finish_utterance, voice_authorization


@pytest.fixture
def held_messages(settings):
    """Hold queued thread messages so tests control delivery explicitly."""
    held = []
    settings.DJANGO_ERGO = {**settings.DJANGO_ERGO, "THREAD_MESSAGE_RUNNER": held.append}
    return held


@pytest.fixture
def normal_voice(cook, bot_folder, use_bots, held_messages, settings, monkeypatch):  # noqa: F811
    config = bot_folder / "bot.yaml"
    config.write_text(config.read_text().replace("orchestration: false", "orchestration: true"))
    use_bots(say("Not called during authorization."))
    monkeypatch.setenv("OPENAI_API_KEY", "offline-never-contact-provider")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "offline-never-contact-elevenlabs")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    settings.REALTIME_VOICE_ENABLED = True
    settings.REALTIME_VOICE_USERS = {cook.get_username()}
    settings.VOICE_TRANSCRIPTION_MODEL = "gpt-transcribe"
    settings.REALTIME_VOICE_TTS_PROVIDER = "elevenlabs"
    settings.REALTIME_VOICE_TTS_MODEL = "eleven_flash_v2_5"
    settings.REALTIME_VOICE_TTS_VOICE = "JBFqnCBsd6RMkjVDRZzb"

    chat = ConversationSession.objects.create(
        user=cook,
        bot_name="kitchen",
        metadata={
            "bot_role": "main",
            "always_skills": ["orchestration"],
        },
    )
    target = ConversationSession.objects.create(
        user=cook,
        bot_name="kitchen",
        metadata={
            "bot_role": "thread",
            "title": "Existing disposable worker thread",
        },
    )
    async_to_sync(add_message)(chat, "user", [{"block_type": "text", "text": "Current task code is cobalt-spoon."}])
    result = realtime_voice.create_session(SimpleNamespace(auth=cook), realtime_voice.CreateIn(chat_id=str(chat.pk)))
    voice = RealtimeVoiceSession.objects.get(pk=result["id"])
    assert realtime_voice.claim_bridge(voice.pk, "mode-b-claim")
    voice.refresh_from_db()
    return chat, target, voice


def deliver(message):
    messaging.deliver(str(message.pk), registry=webhooks.get_registry())
    message.refresh_from_db()


def post(client, url, data):
    return client.post(url, json.dumps(data), content_type="application/json")


def submit(voice, identity, text, claim="mode-b-claim"):
    begin_utterance(voice.pk, claim, identity)
    return finish_utterance(voice.pk, claim, identity, text)


@pytest.mark.django_db(transaction=True)
def test_owner_can_start_voice_in_any_own_chat_or_thread_without_uuid_allowlist(normal_voice):
    chat, target, _ = normal_voice
    # No per-UUID JSON allowlist exists; both main chat and child thread work for owner.
    created_thread = realtime_voice.create_session(
        SimpleNamespace(auth=chat.user), realtime_voice.CreateIn(chat_id=str(target.pk))
    )
    assert created_thread["chat_id"] == str(target.pk)
    assert created_thread["mode"] == "mode_b"


@pytest.mark.django_db(transaction=True)
def test_normal_tools_dispatch_once_while_voice_continues_and_results_restore(
    normal_voice, use_bots, django_user_model
):  # noqa: F811
    chat, target, voice = normal_voice
    outsider = django_user_model.objects.create_user("outside-voice-owner")
    private = ConversationSession.objects.create(
        user=outsider,
        bot_name="kitchen",
        metadata={
            "bot_role": "thread",
            "title": "PRIVATE-OTHER-OWNER",
        },
    )
    write = tool_call("ergo_thread_send", {"thread": str(target.pk), "message": "Check the disposable task code."})
    conflict = tool_call("ergo_thread_send", {"thread": str(target.pk), "message": "Different unauthorized replay."})
    conflict.content[0].id = write.content[0].id
    scripted = use_bots(
        tool_call("ergo_thread_list", {}),
        tool_call("ergo_thread_send", {"thread": str(private.pk), "message": "Must be refused."}),
        write,
        write,
        conflict,
        tool_call("ergo_worker_list", {"active_only": True}),
        say("Submitted to the existing thread; awaiting its result."),
        say("The disposable worker completed cobalt-spoon."),
        say("The existing thread returned its result."),
    )
    root = submit(voice, "voice-request", "Ask the existing thread for its task code.")
    assert root.recipient_session_id == chat.pk and root.sender_session_id is None
    assert root.metadata["message_author"]["ref"] == str(chat.user_id)
    assert "turn_budget" not in root.metadata
    assert root.metadata["tool_execution_policy"] == "at_most_once"
    assert root.metadata["model_retry_policy"] == "never"
    deliver(root)
    assert root.status == "answered"
    assert submit(voice, "voice-request", "Ask the existing thread for its task code.").pk == root.pk
    child = ThreadMessage.objects.get(sender_session=chat, recipient_session=target)
    assert not ThreadMessage.objects.filter(recipient_session=private).exists()
    assert child.metadata["voice_event_id"] == root.metadata["voice_event_id"]
    assert child.metadata["parent_thread_message"] == str(root.pk)
    assert "already used with different arguments" in str(scripted.calls)
    assert "cobalt-spoon" in str(scripted.calls[0])
    assert "PRIVATE-OTHER-OWNER" not in str(scripted.calls)
    assert all(options["max_retries"] == 0 for options in scripted.options)

    pending = realtime_voice.bridge_state(voice.pk, include_briefing=False)
    assert pending["status"] == "active" and pending["thread_updates"][0]["status"] == "queued"

    # End voice is not task cancellation. The normal child turn and normal reply still execute.
    realtime_voice.end_voice_session(voice.pk)
    deliver(child)
    incoming = ThreadMessage.objects.get(in_reply_to=child)
    assert incoming.metadata["voice_session_id"] == str(voice.pk)
    deliver(incoming)
    restored = realtime_voice.bridge_state(voice.pk, include_briefing=False)
    assert restored["status"] == "ended"
    completed = next(row for row in restored["thread_updates"] if row["update_id"].startswith(f"thread:{child.pk}:"))
    assert completed["status"] == "answered" and "cobalt-spoon" in completed["result"]
    observed = realtime_voice.session_out(voice)
    assert any("cobalt-spoon" in event["text"] and event["kind"] == "result" for event in observed["events"])
    assert len(scripted.calls) == 9
    receipt = thread_update_event(voice.pk, completed)
    assert claim_announcement(receipt) and not claim_announcement(thread_update_event(voice.pk, completed))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("decision", ["approve", "deny", "uncertain"])
def test_real_thread_send_preserves_normal_owner_approval_and_uncertain_write_claim(
    normal_voice,
    use_bots,
    client,
    monkeypatch,
    decision,  # noqa: F811
):
    chat, target, voice = normal_voice
    monkeypatch.setattr(orchestrator.ergo_thread_send.__bot_tool__, "requires_approval", True)
    write = tool_call("ergo_thread_send", {"thread": str(target.pk), "message": "Owner-approved disposable action."})
    use_bots(write, say("The normal approval decision was applied."))
    root = submit(voice, "approval-request", "Send the disposable task after normal approval.")
    deliver(root)
    assert root.status == "waiting" and not ThreadMessage.objects.filter(sender_session=chat).exists()
    waiting = realtime_voice.bridge_state(voice.pk, include_briefing=False)["delegations"][0]
    event = thread_update_event(voice.pk, waiting)
    assert event.kind == "task_status" and "voice has not approved" in event.text
    call = chat.structured_calls.get()
    ids = [item["id"] for item in call.metadata["pending_approvals"]]
    endpoint = f"/api/sessions/{chat.pk}/approvals"
    assert post(client, endpoint, {"approve": True, "approval_ids": ["stale"]}).status_code == 409
    if decision == "uncertain":
        import hashlib

        signature = hashlib.sha256(
            json.dumps(
                ["ergo_thread_send", write.content[0].input],
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        call.metadata["tool_invocations"] = {ids[0]: {"signature": signature, "status": "claimed"}}
        call.save(update_fields=["metadata"])
    response = post(client, endpoint, {"approve": decision != "deny", "approval_ids": ids})
    assert response.status_code == 200
    root.refresh_from_db()
    assert root.status == "answered"
    assert ThreadMessage.objects.filter(sender_session=chat, recipient_session=target).count() == (
        decision == "approve"
    )
    assert post(client, endpoint, {"approve": True, "approval_ids": ids}).status_code == 409
    voice.refresh_from_db()
    assert voice.status == "active"


@pytest.mark.django_db(transaction=True)
def test_normal_task_transient_failure_is_not_retried_or_reported_answered(normal_voice, use_bots):  # noqa: F811
    from django_ergo.conversation.engine import automatic_request_retries

    _, target, voice = normal_voice
    client = use_bots(say("Must not run after the first failed request."))
    attempts = []

    class APIConnectionError(Exception):
        pass

    async def unavailable(**kwargs):
        attempts.append(kwargs)
        raise APIConnectionError("Disposable transport failure")

    client.create = unavailable
    root = submit(voice, "no-retry", "Run the disposable task.")
    deliver(root)
    assert len(attempts) == 1
    assert root.status == "failed" and not root.reply_text
    assert not ThreadMessage.objects.filter(recipient_session=target).exists()
    task = realtime_voice.bridge_state(voice.pk, include_briefing=False)["delegations"][0]
    assert thread_update_event(voice.pk, task).text == "The background request failed."
    assert automatic_request_retries.get() is True


@pytest.mark.django_db(transaction=True)
def test_private_bot_detection_covers_private_flag_pool_and_model(cook):
    pool = PrivatePool(
        name="personal",
        provider="fireworks",
        enabled=True,
        allowed_bots=frozenset({"personal"}),
        models={"flash": "accounts/fireworks/models/deepseek-v4p1-flash-1017"},
        default="flash",
    )
    providers = Providers(private_pools={"personal": pool})

    private_flag_bot = SimpleNamespace(
        name="secret",
        definition=BotDefinition(name="secret", private=True),
        private_pool=None,
        providers=Providers(),
    )
    assert is_private_bot(private_flag_bot)

    pool_bot = SimpleNamespace(
        name="personal",
        definition=BotDefinition(name="personal", engine_config={"model": "personal/flash"}),
        private_pool=pool,
        providers=providers,
    )
    assert is_private_bot(pool_bot)

    model_only_bot = SimpleNamespace(
        name="other",
        definition=BotDefinition(name="other", engine_config={"model": "personal"}),
        private_pool=None,
        providers=providers,
    )
    assert is_private_bot(model_only_bot)

    public_bot = SimpleNamespace(
        name="kitchen",
        definition=BotDefinition(name="kitchen", engine_type="claude"),
        private_pool=None,
        providers=Providers(),
    )
    chat = ConversationSession.objects.create(user=cook, bot_name="kitchen", model="personal/flash")
    assert not is_private_bot(public_bot)
    assert is_private_bot(public_bot, chat)


@pytest.mark.django_db(transaction=True)
def test_private_bot_refusal_triggers_without_cloud_keys(cook, settings, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    settings.REALTIME_VOICE_ENABLED = True
    settings.REALTIME_VOICE_USERS = {cook.get_username()}
    chat = ConversationSession.objects.create(user=cook, bot_name="personal")
    bot = SimpleNamespace(
        name="personal",
        definition=BotDefinition(name="personal", private=True),
        private_pool=None,
        providers=Providers(),
    )
    monkeypatch.setattr("ergonaut.api.bots.get_bot", lambda *_: bot)
    with pytest.raises(ValueError, match=PRIVATE_BOT_REFUSAL):
        voice_authorization(chat, cook)
