"""Mode B voice admission: STT -> normal originating-thread request -> pluggable TTS.

No LiveKit SDK imports here: web and bridge enforce the same owner-scoped contract
and private-bot privacy boundary.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.db.models import CharField, Exists, OuterRef, Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django_ergo.bots import messaging
from django_ergo.conversation.identity import django_user_identity
from django_ergo.conversation.inference_policy import PolicyError, assert_public_endpoint, effective_openai_base_url
from django_ergo.conversation.models import StructuredCall, StructuredCallStatus, ThreadMessage
from django_ergo.openai_credentials import voice_openai_key

from ergonaut.apps.bots.models import RealtimeVoiceDelegation, RealtimeVoiceLedgerEntry, RealtimeVoiceSession
from ergonaut.realtime_voice_execution import MAX_INFLIGHT, inflight_count, is_private_bot
from ergonaut.realtime_voice_tts import configured_tts_settings, get_tts_provider

PRIVATE_BOT_REFUSAL = "Voice requires local/private STT and TTS for private bots."
MAX_STT_PROMPT_CHARS = 600
_LOCAL_HOST_SUFFIXES = (".local", ".internal", ".svc", ".svc.cluster.local")


def _is_local_url(url: str) -> bool:
    host = (urlsplit(str(url or "").strip()).hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1") or any(host.endswith(suffix) for suffix in _LOCAL_HOST_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback


def stt_is_cloud() -> bool:
    custom_base_url = str(getattr(settings, "DJANGO_ERGO", {}).get("VOICE_TRANSCRIPTION_BASE_URL") or "").strip()
    url = custom_base_url or effective_openai_base_url()
    return not _is_local_url(url)


def stt_prompt_for_session(session: RealtimeVoiceSession) -> str:
    """Build a bounded (<= 600 chars) STT hint strictly from this exact chat session.

    Includes only bot name, thread title, and recent message snippets from this
    session. Never includes system prompts, bot instructions, or other sessions.
    """
    chat = session.chat
    parts: list[str] = []
    bot_name = " ".join((chat.bot_name or "").split())
    if bot_name:
        parts.append(f"Bot: {bot_name[:80]}")
    meta = chat.metadata or {}
    title = " ".join(str(chat.user_title or meta.get("title") or meta.get("chat") or "").split())
    if title:
        parts.append(f"Thread: {title[:120]}")

    recent_messages = list(chat.messages.order_by("-sequence").prefetch_related("content_blocks")[:4])
    snippets: list[str] = []
    for message in reversed(recent_messages):
        if message.role not in ("user", "assistant"):
            continue
        texts = [
            " ".join(block.text.split())
            for block in message.content_blocks.all()
            if block.block_type == "text" and block.text.strip()
        ]
        if texts:
            snippets.append(" ".join(texts)[:120])
    if snippets:
        parts.append("Recent: " + " | ".join(snippets))

    prompt = "\n".join(parts).strip()
    if len(prompt) > MAX_STT_PROMPT_CHARS:
        prompt = prompt[:MAX_STT_PROMPT_CHARS].rstrip()
    return prompt


def voice_authorization(chat, user) -> dict:
    """Validate owner-scoped Mode B voice eligibility, private-bot boundary, and media config."""
    from ergonaut.api.bots import get_bot
    from ergonaut.api.realtime_voice import voice_allowed
    from ergonaut.api.voice import TRANSCRIPTION_PRICES

    if not voice_allowed(user):
        raise ValueError("Realtime voice is disabled or user is not allowlisted.")
    if chat.user_id != user.pk:
        raise ValueError("Only the thread owner may use realtime voice.")
    bot = get_bot(chat.bot_name, user)

    tts_provider_name, tts_model, tts_voice = configured_tts_settings()
    tts_provider = get_tts_provider(tts_provider_name)

    if is_private_bot(bot, chat) and (stt_is_cloud() or tts_provider.is_cloud):
        raise ValueError(PRIVATE_BOT_REFUSAL)

    stt_model = str(getattr(settings, "VOICE_TRANSCRIPTION_MODEL", "gpt-transcribe") or "").strip()
    if stt_is_cloud():
        if stt_model not in TRANSCRIPTION_PRICES:
            raise ValueError("Select a supported and priced transcription model before enabling realtime voice.")
    elif not stt_model:
        raise ValueError("Configure a non-empty transcription model before enabling realtime voice.")
    custom_base_url = str(getattr(settings, "DJANGO_ERGO", {}).get("VOICE_TRANSCRIPTION_BASE_URL") or "").strip()
    if not custom_base_url:
        try:
            voice_openai_key()
        except ValueError as exc:
            raise ValueError("Configure the OpenAI transcription API key before starting realtime voice.") from exc
    try:
        assert_public_endpoint(custom_base_url or effective_openai_base_url(), what="Realtime voice STT")
    except PolicyError:
        raise ValueError("Realtime voice STT cannot use a private inference endpoint.") from None

    tts_provider.validate_config(model=tts_model, voice=tts_voice)

    return {
        "owner": user.get_username(),
        "bot": chat.bot_name,
        "chat_id": str(chat.pk),
        "stt_model": stt_model,
        "tts_provider": tts_provider.name,
        "tts_model": tts_model,
        "tts_voice": tts_voice,
    }


def availability(chat, user) -> dict:
    try:
        voice_authorization(chat, user)
    except ValueError as exc:
        return {"enabled": False, "reason": str(exc)}
    return {
        "enabled": True,
        "reason": "Uses normal originating-thread execution, action approvals, and speech I/O.",
    }


def status(session) -> dict:
    from ergonaut.api.realtime_voice import bridge_lease_expired

    try:
        voice_authorization(session.chat, session.user)
        if session.status != "active" or bridge_lease_expired(session):
            raise ValueError("Voice has ended; accepted normal work and results remain in the originating thread.")
    except ValueError as exc:
        return {
            "context": "",
            "execution_mode": "normal_thread",
            "delegation_available": False,
            "restriction": str(exc),
            "reason": str(exc),
        }
    return {
        "context": "",
        "execution_mode": "normal_thread",
        "delegation_available": True,
        "restriction": "Normal originating-thread execution and action approvals; speech I/O via configured STT/TTS.",
    }


def require_session(session, claim_id: str) -> dict:
    from ergonaut.api.realtime_voice import bridge_lease_expired

    if (
        session.state.get("voice_mode") == "native"
        or session.status != "active"
        or session.bridge_claim_id != claim_id
        or not claim_id
        or not session.bridge_started_at
        or session.standby_state not in ("live", "requested")
        or bridge_lease_expired(session)
    ):
        raise ValueError("Realtime voice is no longer active on this bridge.")
    return voice_authorization(session.chat, session.user)


def _record(session, claim_id: str, utterance_id: str):
    if not isinstance(utterance_id, str) or not utterance_id or len(utterance_id) > 80:
        raise ValueError("Invalid finalized utterance identity.")
    identity = json.dumps([claim_id, utterance_id], separators=(",", ":"))
    digest = hashlib.sha256(identity.encode()).hexdigest()
    row = session.native_ledger.filter(namespace="text_turn", key_sha256=digest).first()
    if row and row.identity != identity:
        raise ValueError("Utterance identity conflict.")
    return row, identity, digest


def begin_utterance(voice_id, claim_id: str, utterance_id: str):
    """Reserve the finalized audio-batch identity BEFORE calling STT; store no audio."""
    with transaction.atomic():
        session = RealtimeVoiceSession.objects.select_for_update().select_related("chat", "user").get(pk=voice_id)
        require_session(session, claim_id)
        old, identity, digest = _record(session, claim_id, utterance_id)
        if old:
            return old
        if inflight_count(session) >= MAX_INFLIGHT:
            raise ValueError("Four background requests are already in flight; wait for capacity before a new request.")
        return RealtimeVoiceLedgerEntry.objects.create(
            session=session,
            namespace="text_turn",
            key_sha256=digest,
            identity=identity,
            data={"status": "transcribing", "event_id": f"text:{digest}"},
            pending=True,
        )


def finish_utterance(voice_id, claim_id: str, utterance_id: str, text: str):
    """One finalized utterance, one durable normal request; End and replay serialize here."""
    from ergonaut.api.realtime_voice import record_event

    with transaction.atomic():
        session = RealtimeVoiceSession.objects.select_for_update().select_related("chat", "user").get(pk=voice_id)
        row, _, _ = _record(session, claim_id, utterance_id)
        if row is None:
            raise ValueError("No reserved finalized utterance.")
        if row.data["status"] == "submitted":
            if row.data["text"] != text:
                raise ValueError("Finalized utterance identity already has different text.")
            return session.delegations.get(event_id=row.data["event_id"]).message
        require_session(session, claim_id)
        if not row.pending:
            raise ValueError("This finalized utterance was already rejected; no automatic retry.")
        if inflight_count(session) >= MAX_INFLIGHT:
            raise ValueError("Four background requests are already in flight; wait for capacity before a new request.")
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError("Finalized speech is empty or exceeds the per-utterance text limit.")
        event_id = row.data["event_id"]
        metadata = {
            "voice_session_id": str(session.pk),
            "voice_event_id": event_id,
            "voice_execution_mode": "normal_thread",
            "tool_execution_policy": "at_most_once",
            "model_retry_policy": "never",
            "voice_text_identity": {"claim_id": claim_id, "utterance_id": utterance_id},
            "message_author": django_user_identity(session.user),
            "message_provenance": {"kind": "message", "voice_session_id": str(session.pk)},
        }
        message = messaging.send(None, session.chat, text, metadata=metadata)
        RealtimeVoiceDelegation.objects.create(session=session, event_id=event_id, text=text, message=message)
        row.data = {**row.data, "status": "submitted", "text": text, "message_id": str(message.pk)}
        row.pending = False
        row.save(update_fields=["data", "pending"])
        record_event(voice_id, event_id, "user", text, bridge_claim_id=claim_id)
    message.refresh_from_db()
    return message


def fail_utterance(voice_id, claim_id: str, utterance_id: str):
    """A failed/late media operation is visible but cannot become unreviewed retry work."""
    from ergonaut.api.realtime_voice import record_event

    with transaction.atomic():
        session = RealtimeVoiceSession.objects.select_for_update().get(pk=voice_id)
        row, _, _ = _record(session, claim_id, utterance_id)
        if row is None or not row.pending:
            return
        row.data = {**row.data, "status": "not_submitted"}
        row.pending = False
        row.save(update_fields=["data", "pending"])
        record_event(
            voice_id,
            f"failed:{row.data['event_id']}",
            "background_status",
            "Speech could not be submitted. Check transcription availability and the originating thread; no automatic retry.",
            bridge_claim_id=claim_id,
        )


def pending_outputs(voice_id) -> list[dict]:
    """Read a bounded batch of unannounced outcomes, never the bounded restore window."""
    session = RealtimeVoiceSession.objects.get(pk=voice_id)
    if session.status != "active":
        return []
    bindings = (
        session.native_ledger.filter(namespace="text_output")
        .annotate(
            bound_message=KeyTextTransform("message_id", "data"),
            bound_status=KeyTextTransform("status", "data"),
        )
        .filter(
            bound_message=Cast(OuterRef("pk"), CharField()),
            bound_status=OuterRef("status"),
        )
    )
    roots = session.delegations.filter(event_id=OuterRef("root_event"))
    rows = list(
        ThreadMessage.objects.filter(
            metadata__voice_session_id=str(session.pk),
            metadata__voice_execution_mode="normal_thread",
            recipient_session__user_id=session.user_id,
            status__in=("waiting", "answered", "failed"),
        )
        .filter(Q(sender_session__isnull=True) | Q(sender_session__user_id=session.user_id))
        .annotate(
            root_event=KeyTextTransform("voice_event_id", "metadata"),
            authorized_root=Exists(roots),
            output_claimed=Exists(bindings),
        )
        .filter(
            authorized_root=True,
            output_claimed=False,
        )
        .select_related("recipient_session")
        .order_by("created_at", "pk")[:32]
    )
    root_messages = set(
        session.delegations.filter(message_id__in=[row.pk for row in rows]).values_list("message_id", flat=True)
    )
    return [
        {
            "message_id": str(row.pk),
            "event_id": row.metadata["voice_event_id"],
            **({} if row.pk in root_messages else {"update_id": f"thread:{row.pk}:{row.status}"}),
            "text": row.text[:500],
            "status": row.status,
            "result": row.reply_text[:4000],
            "error": row.error[:4000],
            "execution_mode": "normal_thread",
            "chat_id": str(row.recipient_session_id),
            "observation": False,
        }
        for row in rows
    ]


def claim_output(voice_id, claim_id: str, event, task: dict) -> bool:
    from ergonaut.realtime_voice_outbox import claim_announcement

    with transaction.atomic():
        session = RealtimeVoiceSession.objects.select_for_update().select_related("chat", "user").get(pk=voice_id)
        require_session(session, claim_id)
        identity = event.event_id
        digest = hashlib.sha256(identity.encode()).hexdigest()
        row, created = session.native_ledger.get_or_create(
            namespace="text_output",
            key_sha256=digest,
            defaults={
                "identity": identity,
                "data": {
                    "message_id": task["message_id"],
                    "status": task["status"],
                    "root_event_id": task["event_id"],
                    "task_identity": task.get("update_id", f"root:{task['event_id']}"),
                    "result_event_id": event.event_id,
                    "claim_id": claim_id,
                    "speech_event_id": f"spoken:{event.event_id}",
                },
            },
        )
        if not created or row.identity != identity:
            return False
        return claim_announcement(event)


def record_synthesis(voice_id, provider_name: str, model: str, usage) -> None:
    """Record TTS character/token usage and list-price estimate; unknown models stay unpriced."""
    session = RealtimeVoiceSession.objects.get(pk=voice_id)
    provider = get_tts_provider(provider_name)
    characters = getattr(usage, "characters_count", 0) or 0
    input_tokens = getattr(usage, "input_tokens", 0) or 0
    output_tokens = getattr(usage, "output_tokens", 0) or 0
    amount = provider.estimate_cost_usd(
        model=model,
        characters=characters,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )
    metadata: dict = {
        "synthesis": {
            "provider": provider.name,
            "voice_session_id": str(session.pk),
            "provider_request_id": getattr(usage, "request_id", ""),
            "speech_id": getattr(usage, "speech_id", None),
            "characters": characters,
            "audio_seconds": getattr(usage, "audio_duration", 0.0),
            "cancelled": bool(getattr(usage, "cancelled", False)),
            "estimated": True,
            "unpriced": amount is None,
        },
    }
    if amount is not None:
        metadata["cost_parts"] = {
            "input": float(amount),
            "cache_write": 0.0,
            "cache_read": 0.0,
            "output": 0.0,
        }
    StructuredCall.objects.create(
        kind="voice_synthesis",
        user_id=session.user_id,
        session_id=session.chat_id,
        status=StructuredCallStatus.COMPLETED,
        engine_type=provider.name,
        model_name=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=amount,
        metadata=metadata,
    )
