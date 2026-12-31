"""Ephemeral composer dictation. Audio and transcripts are never saved by this API."""

import asyncio
import json
import logging
import math
import re
import subprocess
import time
from decimal import Decimal
from difflib import SequenceMatcher

import openai
from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import DatabaseError, transaction
from django.db.models import Prefetch
from django_ergo.conversation import roles
from django_ergo.conversation.attachments import (
    MAX_TRANSCRIPTION_PROMPT_CHARS,
    openai_transcription,
    sanitize_transcription_prompt,
)
from django_ergo.conversation.models import (
    ContentBlockType,
    MessageBlock,
    SessionMessage,
    StructuredCall,
    StructuredCallStatus,
)
from django_ergo.openai_credentials import voice_openai_key
from django_ergo.protected_env import scrubbed_env
from ninja import Router
from ninja.errors import HttpError

from ergonaut.api.auth import user_auth
from ergonaut.api.bots import uuid_or_404, visible_sessions
from ergonaut.apps.bots.models import VoiceRateLimit

router = Router(tags=["voice"], auth=user_auth)

logger = logging.getLogger(__name__)

# USD per minute; token rates are USD per million. Source:
# https://developers.openai.com/api/docs/models/gpt-transcribe
# https://developers.openai.com/api/docs/models/gpt-4o-mini-transcribe
# https://developers.openai.com/api/docs/models/whisper-1
TRANSCRIPTION_PRICES = {
    "gpt-transcribe": {"minute": Decimal("0.0045")},
    "gpt-4o-mini-transcribe": {
        "minute": Decimal("0.003"),
        "audio_input": Decimal("3"),
        "text_input": Decimal("1.25"),
        "text_output": Decimal("5"),
    },
    "whisper-1": {"minute": Decimal("0.006")},
}

# Keep each provider request comfortably below its duration and 25 MB limits.
CHUNK_SECONDS = 300
CHUNK_OVERLAP = 3
PROVIDER_MAX_BYTES = 24 * 1000 * 1000
CHUNK_CONCURRENCY = 4


def _enabled():
    try:
        voice_openai_key()
    except ValueError:
        return False
    return bool(settings.VOICE_TRANSCRIPTION_ENABLED and settings.VOICE_TRANSCRIPTION_PROVIDER == "openai")


def _authorize(request, session_id):
    session = visible_sessions(request.auth).filter(id=uuid_or_404(session_id)).first()
    if session is None:
        raise HttpError(404, "No such session")
    return session


def build_voice_transcription_prompt(session, *, include_session_context: bool = True) -> str | None:
    """Build a concise, sanitized chat-context prompt strictly scoped to ``session``."""
    if session is None:
        return None
    header_parts: list[str] = []
    bot_label = sanitize_transcription_prompt(getattr(session, "bot_name", "") or "", max_chars=80)
    if bot_label:
        header_parts.append(f"Bot: {bot_label}")

    if not include_session_context:
        return sanitize_transcription_prompt(" | ".join(header_parts))

    meta = getattr(session, "metadata", None)
    meta = meta if isinstance(meta, dict) else {}
    user_title = getattr(session, "user_title", None)
    meta_title = meta.get("title")
    raw_title = (user_title if isinstance(user_title, str) else "") or (
        meta_title if isinstance(meta_title, str) else ""
    )
    if not raw_title and bot_label and meta.get("bot_role") == roles.MAIN:
        raw_title = "Main"
    title = sanitize_transcription_prompt(raw_title, max_chars=120)
    if title:
        header_parts.append(f"Thread: {title}")

    header = " | ".join(header_parts)
    excerpts: list[str] = []
    if getattr(session, "pk", None):
        recent_rows = list(
            SessionMessage.objects.filter(session_id=session.pk, role__in=("user", "assistant"))
            .prefetch_related(
                Prefetch(
                    "content_blocks",
                    queryset=MessageBlock.objects.filter(block_type=ContentBlockType.TEXT).order_by("sequence"),
                    to_attr="text_blocks",
                )
            )
            .order_by("-sequence")[:10]
        )
        for row in reversed(recent_rows):
            raw_text = " ".join(
                block.text for block in getattr(row, "text_blocks", ()) if isinstance(block.text, str) and block.text
            )
            excerpt = sanitize_transcription_prompt(raw_text, max_chars=160)
            if not excerpt:
                continue
            speaker = "User" if row.role == "user" else "Assistant"
            excerpts.append(f"{speaker}: {excerpt}")

    selected: list[str] = []
    if excerpts:
        prefix = f"{header} | Recent: " if header else "Recent: "
        budget = MAX_TRANSCRIPTION_PROMPT_CHARS - len(prefix)
        if budget > 20:
            used = 0
            for item in reversed(excerpts):
                cost = len(item) + (2 if selected else 0)
                if used + cost <= budget:
                    selected.append(item)
                    used += cost
                elif not selected:
                    truncated = sanitize_transcription_prompt(item, max_chars=budget)
                    if truncated:
                        selected.append(truncated)
                    break
                else:
                    break
            selected.reverse()

    parts = [part for part in (header, f"Recent: {'; '.join(selected)}" if selected else "") if part]
    if not parts:
        return None
    return sanitize_transcription_prompt(" | ".join(parts), max_chars=MAX_TRANSCRIPTION_PROMPT_CHARS)


def _record_transcription(user, session, model, response, duration):
    """Record usage only: never persist audio, transcript, or provider errors."""
    from django_ergo.conversation.inference_policy import effective_openai_base_url, is_local_endpoint
    from django_ergo.settings import api_settings

    response_local = getattr(response, "_ergo_transcription_local", None)
    if response_local is not None:
        is_local = bool(response_local)
    else:
        custom_base_url = str(getattr(api_settings, "VOICE_TRANSCRIPTION_BASE_URL", "") or "").strip()
        is_local = is_local_endpoint(custom_base_url or effective_openai_base_url())

    price = None if is_local else TRANSCRIPTION_PRICES.get(model)
    usage = getattr(response, "usage", None)
    input_tokens = getattr(usage, "input_tokens", None)
    output_tokens = getattr(usage, "output_tokens", None)
    details = getattr(usage, "input_token_details", None)
    audio_tokens = getattr(details, "audio_tokens", None)
    text_tokens = getattr(details, "text_tokens", None)
    if (
        text_tokens is None
        and isinstance(input_tokens, int)
        and not isinstance(input_tokens, bool)
        and isinstance(audio_tokens, int)
        and not isinstance(audio_tokens, bool)
    ):
        text_tokens = input_tokens - audio_tokens
    valid_tokens = (
        all(
            isinstance(n, int) and not isinstance(n, bool) and n >= 0
            for n in (input_tokens, output_tokens, audio_tokens, text_tokens)
        )
        and audio_tokens + text_tokens == input_tokens
    )
    parts = None
    estimated = False
    source = "unknown"
    seconds = None
    if is_local:
        parts = {"input": 0.0, "cache_write": 0.0, "cache_read": 0.0, "output": 0.0}
        source = "local"
        raw_seconds = getattr(usage, "seconds", None)
        if (
            isinstance(raw_seconds, int | float)
            and not isinstance(raw_seconds, bool)
            and math.isfinite(raw_seconds)
            and raw_seconds > 0
        ):
            seconds = raw_seconds
        elif (
            isinstance(duration, int | float)
            and not isinstance(duration, bool)
            and math.isfinite(duration)
            and duration > 0
        ):
            seconds = duration
    elif price and valid_tokens and "audio_input" in price:
        input_cost = (audio_tokens * price["audio_input"] + text_tokens * price["text_input"]) / Decimal(1000000)
        output_cost = output_tokens * price["text_output"] / Decimal(1000000)
        parts = {"input": float(input_cost), "cache_write": 0.0, "cache_read": 0.0, "output": float(output_cost)}
        source = "tokens"
    elif price:
        seconds = getattr(usage, "seconds", None)
        if (
            not isinstance(seconds, int | float)
            or isinstance(seconds, bool)
            or not math.isfinite(seconds)
            or seconds <= 0
        ):
            seconds = duration
            estimated = True
        amount = Decimal(str(seconds)) * price["minute"] / Decimal(60)
        parts = {"input": float(amount), "cache_write": 0.0, "cache_read": 0.0, "output": 0.0}
        source = "duration"
    else:
        logger.warning("No transcription price configured for model %s", model)
    metadata = {"transcription": {"cost_source": source, "estimated": estimated, "unpriced": parts is None}}
    if is_local:
        metadata["transcription"]["local"] = True
    if valid_tokens:
        metadata["transcription"].update(audio_tokens=audio_tokens, text_tokens=text_tokens)
    if seconds is not None and source in ("duration", "local"):
        metadata["transcription"]["seconds"] = seconds
    if parts is not None:
        metadata["cost_parts"] = parts
    call_id = getattr(response, "_ergo_transcription_call_id", None)
    values = dict(
        kind="voice_transcription",
        user=user,
        session=session,
        status=StructuredCallStatus.COMPLETED,
        engine_type="openai",
        model_name=model,
        input_tokens=input_tokens if valid_tokens else 0,
        output_tokens=output_tokens if valid_tokens else 0,
        cost_usd=Decimal(0) if is_local else (Decimal(str(sum(parts.values()))) if parts is not None else None),
        metadata=metadata,
    )
    if call_id:
        if parts is None:
            values.pop("cost_usd")
        StructuredCall.objects.filter(pk=call_id, kind="voice_transcription").update(**values)
    else:
        StructuredCall.objects.create(**values)


def _charge(user):
    # Lock the user row even for the first request, so creation and both counters
    # are serialized across all application processes and sessions.
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=user.pk)
        row, _ = VoiceRateLimit.objects.get_or_create(user=user)
        now = int(time.time())
        minute, day = now // 60, now // 86400
        reset = False
        if row.minute != minute:
            row.minute, row.minute_count = minute, 0
            reset = True
        if row.day != day:
            row.day, row.day_count = day, 0
            reset = True
        if (
            row.minute_count >= settings.VOICE_TRANSCRIPTION_PER_MINUTE
            or row.day_count >= settings.VOICE_TRANSCRIPTION_PER_DAY
        ):
            if reset:
                row.save(update_fields=["minute", "minute_count", "day", "day_count"])
            return False
        row.minute_count += 1
        row.day_count += 1
        row.save(update_fields=["minute", "minute_count", "day", "day_count"])
        return True


def _format(data, content_type):
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime in ("audio/webm", "video/webm") and data.startswith(b"\x1a\x45\xdf\xa3"):
        return "matroska", "audio/webm", "audio.webm"
    if mime in ("audio/mpeg", "audio/mp3") and (
        data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0)
    ):
        return "mp3", "audio/mpeg", "audio.mp3"
    if mime in ("audio/wav", "audio/wave", "audio/x-wav") and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav", "audio/wav", "audio.wav"
    if mime in ("audio/mp4", "video/mp4", "audio/m4a", "audio/x-m4a") and data[4:8] == b"ftyp":
        return "mov", "audio/mp4", "audio.m4a"
    raise HttpError(400, "Unsupported or invalid audio format")


def _duration(data, demuxer):
    # Probe packet timestamps rather than relying on container duration metadata:
    # browser MediaRecorder WebM streams often omit the latter. Restrict ffprobe
    # to stdin, preventing a crafted container from opening network/local URLs.
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "pipe",
                "-f",
                demuxer,
                "-select_streams",
                "a:0",
                "-show_entries",
                "packet=pts_time,duration_time",
                "-of",
                "json",
                "-i",
                "pipe:0",
            ],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=True,
            env=scrubbed_env(),
        )
        packets = json.loads(result.stdout)["packets"]
        if not packets:
            raise ValueError("no audio packets")
        times = [(float(p["pts_time"]), float(p.get("duration_time", 0))) for p in packets]
        if any(not math.isfinite(t) or not math.isfinite(d) or d < 0 for t, d in times):
            raise ValueError("invalid timestamp")
        return max(t + d for t, d in times) - min(t for t, _ in times)
    except FileNotFoundError:
        raise HttpError(503, "Audio validation is unavailable") from None
    except (
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
    ):
        raise HttpError(400, "Could not read audio duration") from None


def _chunks(data, demuxer, duration):
    """Transcode independently decodable, overlapping chunks without writing audio to disk."""
    chunks = []
    start = 0
    while start < duration:
        length = min(CHUNK_SECONDS, duration - start)
        try:
            result = subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-xerror",
                    "-protocol_whitelist",
                    "pipe",
                    "-f",
                    demuxer,
                    "-i",
                    "pipe:0",
                    "-ss",
                    str(start),
                    "-t",
                    str(length),
                    "-map",
                    "0:a:0",
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "32k",
                    "-f",
                    "mp3",
                    "pipe:1",
                ],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=120,
                check=True,
                env=scrubbed_env(),
            )
        except FileNotFoundError:
            raise HttpError(503, "Audio processing is unavailable") from None
        except subprocess.SubprocessError:
            raise HttpError(400, "Could not process audio") from None
        if not result.stdout or len(result.stdout) > PROVIDER_MAX_BYTES:
            raise HttpError(400, "Could not process audio")
        chunks.append((result.stdout, "audio/mpeg", "audio.mp3", length))
        if start + length >= duration:
            break
        start += CHUNK_SECONDS - CHUNK_OVERLAP
    return chunks


def _join_transcripts(texts):
    """Remove only matching multi-word overlaps; retain uncertain boundary words."""
    result = ""
    for text in texts:
        text = text.strip()
        if not text:
            continue
        previous = list(re.finditer(r"\S+", result))
        current = list(re.finditer(r"\S+", text))
        for count in range(min(len(previous), len(current), 30), 1, -1):
            left = [m.group().strip(".,!?;:\"'()[]{}").casefold() for m in previous[-count:]]
            right = [m.group().strip(".,!?;:\"'()[]{}").casefold() for m in current[:count]]
            if left == right and all(left):
                text = text[current[count - 1].end() :].lstrip()
                break
        else:
            # A provider can inflect one overlapping word differently. Require
            # four exact words and a shared stem before preferring the newer
            # rendition; shorter or less certain matches retain both sides.
            right = [m.group().strip(".,!?;:\"'()[]{}").casefold() for m in current]
            offset = 1 if right and right[0] == "and" else 0
            for count in range(min(len(previous), len(current) - offset, 30), 4, -1):
                left = [m.group().strip(".,!?;:\"'()[]{}").casefold() for m in previous[-count:]]
                pairs = list(zip(left, right[offset : offset + count]))
                changed = [(a, b) for a, b in pairs if a != b]
                if len(changed) != 1 or not all(a and b for a, b in pairs):
                    continue
                a, b = changed[0]
                stem = 0
                while stem < min(len(a), len(b)) and a[stem] == b[stem]:
                    stem += 1
                endings = {"", "s", "d", "ed", "es", "ing"}
                if stem >= 5 and a[stem:] in endings and b[stem:] in endings:
                    result = result[: previous[-count].start()].rstrip()
                    break
        if text:
            result = f"{result} {text}".strip()
    return result


@router.get("/sessions/{session_id}/voice")
def voice_config(request, session_id: str):
    _authorize(request, session_id)
    return {
        "enabled": _enabled(),
        "max_duration": settings.VOICE_TRANSCRIPTION_MAX_DURATION,
    }


@router.post("/sessions/{session_id}/voice")
def voice_transcribe(request, session_id: str):
    return _transcribe_voice(request, _authorize(request, session_id))


def _transcribe_voice(request, session):
    if not _enabled():
        raise HttpError(404, "Voice transcription is unavailable")
    try:
        allowed = _charge(request.auth)
    except DatabaseError:
        raise HttpError(503, "Voice transcription rate limiting is unavailable") from None
    if not allowed:
        raise HttpError(429, "Voice transcription rate limit exceeded")
    # Reject obviously oversized requests before Django parses/spools the body.
    try:
        length = int(request.headers.get("content-length") or 0)
    except ValueError:
        raise HttpError(400, "Invalid request size") from None
    if length > settings.VOICE_TRANSCRIPTION_MAX_BYTES + 65536:
        raise HttpError(413, "Audio is too large")
    audio = request.FILES.get("audio")
    if audio is None:
        raise HttpError(400, "Audio file is required")
    try:
        if audio.size > settings.VOICE_TRANSCRIPTION_MAX_BYTES:
            raise HttpError(413, "Audio is too large")
        data = audio.read(settings.VOICE_TRANSCRIPTION_MAX_BYTES + 1)
        if not data or len(data) > settings.VOICE_TRANSCRIPTION_MAX_BYTES:
            raise HttpError(400 if not data else 413, "Audio is empty or too large")
        demuxer, media_type, filename = _format(data, audio.content_type)
        duration = _duration(data, demuxer)
        if duration <= 0:
            raise HttpError(400, "Audio duration is invalid")
        if duration > settings.VOICE_TRANSCRIPTION_MAX_DURATION:
            raise HttpError(400, "Audio exceeds the maximum duration")

        if duration <= CHUNK_SECONDS and len(data) <= PROVIDER_MAX_BYTES:
            chunks = [(data, media_type, filename, duration)]
        else:
            chunks = _chunks(data, demuxer, duration)

        draft = request.POST.get("valid_draft")
        if draft is not None and len(draft) > 12000:
            raise HttpError(400, "Draft is too large")
        raw_scope = (request.POST.get("context_scope") or "session").strip().lower()
        try:
            prompt = build_voice_transcription_prompt(session, include_session_context=(raw_scope == "session"))
            if draft:
                hint = sanitize_transcription_prompt(draft, max_chars=500)
                suffix = f"Draft: {hint}"
                context = sanitize_transcription_prompt(
                    prompt or "", max_chars=MAX_TRANSCRIPTION_PROMPT_CHARS - len(suffix) - 3
                )
                prompt = " | ".join(part for part in (context, suffix) if part)
        except Exception:  # Optional context must never prevent transcription.
            logger.warning("Could not build voice transcription context", exc_info=True)
            prompt = None

        transcription_timeout = (
            min(settings.VOICE_TRANSCRIPTION_TIMEOUT, 8) if draft is not None else settings.VOICE_TRANSCRIPTION_TIMEOUT
        )

        async def transcribe():
            semaphore = asyncio.Semaphore(CHUNK_CONCURRENCY)

            async def one(chunk):
                async with semaphore:
                    kwargs = {
                        "model": settings.VOICE_TRANSCRIPTION_MODEL,
                        "request_timeout": transcription_timeout,
                    }
                    if prompt:
                        kwargs["prompt"] = prompt
                    return await asyncio.wait_for(
                        openai_transcription(*chunk[:3], **kwargs),
                        timeout=transcription_timeout,
                    )

            return await asyncio.gather(*(one(chunk) for chunk in chunks), return_exceptions=True)

        responses = async_to_sync(transcribe)()
        # Account for every successful provider call, even if another chunk failed.
        for chunk, response in zip(chunks, responses):
            if not isinstance(response, BaseException):
                _record_transcription(request.auth, session, settings.VOICE_TRANSCRIPTION_MODEL, response, chunk[3])
        if any(isinstance(response, openai.RateLimitError) for response in responses):
            raise HttpError(429, "Transcription provider rate limit exceeded")
        if any(
            isinstance(response, BaseException) or not isinstance(getattr(response, "text", None), str)
            for response in responses
        ):
            # Never log provider exceptions: they may contain request details.
            raise HttpError(502, "Voice transcription failed")
        transcript = _join_transcripts([response.text for response in responses])
        if draft is not None:
            transcript = _corrected_text(
                transcript, draft, request.POST.get("trailing_hotword", ""), request.POST.get("excluded_phrases", "[]")
            )
        return {"text": transcript}
    finally:
        audio.close()


def _corrected_text(transcript, draft, trailing_hotword="", excluded_phrases="[]"):
    words = lambda text: re.findall(r"\w+", text.casefold())  # noqa: E731
    matches = list(re.finditer(r"\w+", transcript))
    trailing = words(trailing_hotword)
    if trailing and [m.group().casefold() for m in matches[-len(trailing) :]] == trailing:
        transcript = transcript[: matches[-len(trailing)].start()].rstrip(" ,.!?;:")
    try:
        excluded = json.loads(excluded_phrases)
    except (ValueError, TypeError):
        return draft
    if not isinstance(excluded, list) or any(not isinstance(phrase, str) for phrase in excluded):
        return draft
    t_words, d_words = words(transcript), words(draft)
    normalized = " " + " ".join(t_words) + " "
    if any(words(phrase) and " " + " ".join(words(phrase)) + " " in normalized for phrase in excluded):
        return draft
    ratio = len(t_words) / max(len(d_words), 1)
    similarity = SequenceMatcher(None, " ".join(d_words), " ".join(t_words), autojunk=False).ratio()
    if not t_words or not d_words or not 0.5 <= ratio <= 1.6 or similarity < 0.55:
        return draft
    return transcript


DEFAULT_VOICE_HOTWORDS = [
    {"phrase": "send it", "action": "send"},
    {"phrase": "send message", "action": "send"},
    {"phrase": "scratch that", "action": "clear"},
    {"phrase": "clear buffer", "action": "clear"},
    {"phrase": "undo last", "action": "undo"},
    {"phrase": "stop listening", "action": "stop"},
    {"phrase": "new line", "action": "newline"},
]


def _voice_preferences(user):
    value = user.voice_preferences or {}
    return {
        "corrective_pass_enabled": value.get("corrective_pass_enabled", True),
        "hotwords": value.get("hotwords", DEFAULT_VOICE_HOTWORDS),
    }


def _validate_hotwords(items):
    if not isinstance(items, list) or len(items) > 30:
        raise HttpError(400, "Invalid hotwords")
    result, seen = [], set()
    for item in items:
        if not isinstance(item, dict) or set(item) - {"phrase", "action", "text"}:
            raise HttpError(400, "Invalid hotword")
        phrase, action, text = item.get("phrase"), item.get("action"), item.get("text", "")
        if (
            not isinstance(phrase, str)
            or not 1 <= len(phrase.strip()) <= 80
            or not isinstance(action, str)
            or action not in {"send", "clear", "undo", "stop", "newline", "text", "prefix"}
            or not isinstance(text, str)
            or len(text) > 300
        ):
            raise HttpError(400, "Invalid hotword")
        key = re.sub(r"[^\w\s]", "", phrase.casefold()).strip()
        if not key or key in seen or (action in {"text", "prefix"} and not text.strip()):
            raise HttpError(400, "Invalid or duplicate hotword")
        seen.add(key)
        result.append(
            {"phrase": phrase.strip(), "action": action, **({"text": text} if action in {"text", "prefix"} else {})}
        )
    return result


def _json_body(request):
    try:
        length = int(request.headers.get("content-length") or 0)
    except ValueError:
        raise HttpError(400, "Invalid request size") from None
    if length > 16000:
        raise HttpError(413, "Request too large")
    if len(request.body) > 16000:
        raise HttpError(413, "Request too large")
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        raise HttpError(400, "Invalid JSON") from None
    if not isinstance(data, dict):
        raise HttpError(400, "Invalid request")
    return data


@router.get("/voice/preferences")
def get_voice_preferences(request):
    return _voice_preferences(request.auth)


@router.put("/voice/preferences")
def put_voice_preferences(request):
    data = _json_body(request)
    if set(data) != {"corrective_pass_enabled", "hotwords"} or not isinstance(data["corrective_pass_enabled"], bool):
        raise HttpError(400, "Invalid preferences")
    value = {
        "corrective_pass_enabled": data["corrective_pass_enabled"],
        "hotwords": _validate_hotwords(data["hotwords"]),
    }
    request.auth.voice_preferences = value
    request.auth.save(update_fields=["voice_preferences"])
    return value


@router.post("/voice/classify-phrase")
def classify_phrase(request):
    from django_ergo.decisions import TranscriptPhraseClassifierDecision

    data = _json_body(request)
    session_id, phrase, recent = data.get("session_id"), data.get("phrase"), data.get("recent_phrases", [])
    if not isinstance(session_id, str) or not isinstance(phrase, str) or not phrase.strip() or len(phrase) > 2000:
        raise HttpError(400, "Invalid phrase or session")
    if not isinstance(recent, list) or len(recent) > 4 or any(not isinstance(p, str) or len(p) > 500 for p in recent):
        raise HttpError(400, "Invalid recent phrases")
    session = _authorize(request, session_id)
    try:
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=request.auth.pk)
            row, _ = VoiceRateLimit.objects.get_or_create(user=request.auth)
            minute = int(time.time()) // 60
            if row.classify_minute != minute:
                row.classify_minute, row.classify_count = minute, 0
            if row.classify_count >= 60:
                raise HttpError(429, "Voice classification rate limit exceeded")
            row.classify_count += 1
            row.save(update_fields=["classify_minute", "classify_count"])
    except DatabaseError:
        raise HttpError(503, "Voice classification rate limiting is unavailable") from None
    configured = _voice_preferences(request.auth)["hotwords"]
    # Client-provided commands cannot introduce actions that the user has not saved.
    if "hotwords" in data:
        supplied = _validate_hotwords(data["hotwords"])
        configured = [item for item in configured if item in supplied]
    # Context is optional and read-only; do not make a context failure block dictation.
    try:
        rows = list(
            SessionMessage.objects.filter(session_id=session.pk, role__in=("user", "assistant"))
            .prefetch_related(
                Prefetch(
                    "content_blocks",
                    queryset=MessageBlock.objects.filter(block_type=ContentBlockType.TEXT).order_by("sequence"),
                    to_attr="voice_text_blocks",
                )
            )
            .order_by("-sequence")[:2]
        )
        parts = ["Bot: " + sanitize_transcription_prompt(session.bot_name or "", max_chars=80)]
        for row in reversed(rows):
            excerpt = " ".join(block.text for block in row.voice_text_blocks if isinstance(block.text, str))
            parts.append(row.role + ": " + sanitize_transcription_prompt(excerpt, max_chars=160))
        context = " | ".join(parts)
    except Exception:
        context = ""
    return TranscriptPhraseClassifierDecision().classify(
        phrase, recent_phrases=recent, hotwords=configured, context=context[:600], user=request.auth
    )
