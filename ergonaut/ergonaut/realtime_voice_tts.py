"""Pluggable TTS provider registry and ElevenLabs default implementation.

No LiveKit SDK imports at module level so both web (.venv) and bridge (.voice-venv)
can validate configuration, privacy boundaries, and list-price usage estimates.
"""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Any, Protocol

from django.conf import settings

DEFAULT_TTS_PROVIDER = "elevenlabs"
DEFAULT_TTS_MODEL = "eleven_flash_v2_5"
# George (premade ElevenLabs voice ID; works out of the box without a lookup call).
DEFAULT_ELEVENLABS_VOICE_ID = "JBFqnCBsd6RMkjVDRZzb"

# Optional friendly-name -> ElevenLabs premade voice ID map; unknown values pass through as IDs.
ELEVENLABS_VOICE_IDS: dict[str, str] = {
    "alice": "Xb7hH8MSUJpSbSDYk0k2",
    "adam": "pNInz6obpgDQGcFmaJgB",
    "bill": "pqHfZKP75CvOlQylNhV4",
    "brian": "nPczCjzI2devNBz1zQrb",
    "callum": "N2lVS1w4EtoT3dr4eOWO",
    "charlie": "IKne3meq5aSn9XLyUdCD",
    "charlotte": "XB0fDUnXU5powFXDhCwa",
    "chris": "iP95p4xoKVk53GoZ742B",
    "daniel": "onwK4e9ZLuTAKqWW03F9",
    "eric": "cjVigY5qzO86Huf0OWal",
    "george": "JBFqnCBsd6RMkjVDRZzb",
    "jessica": "cgSgspJ2msm6clMCkdW9",
    "laura": "FGY2WhTYpPnrIDTdsKH5",
    "liam": "TX3LPaxmHKxFdv7VOQHJ",
    "lily": "pFZP5JQG7iQjIQuC4Bku",
    "matilda": "XrExE9yKIg1WjnnlVkGX",
    "rachel": "21m00Tcm4TlvDq8ikWAM",
    "river": "SAz9YHcvj6GT2YYXdXww",
    "roger": "CwhRBWXzGAHq8TQ4Fs17",
    "sarah": "EXAVITQu4vr4xnSDxMaL",
    "will": "bIHbv24MWmeRgasZH58o",
}

# List-price estimates in USD per 1,000,000 characters.
# ElevenLabs Flash v2.5 / Turbo v2.5 consume 0.5 credits/char; published API list price
# for Flash v2.5 is $0.04 per 1,000 characters ($40.00 per 1,000,000 characters).
# Models not listed here remain unpriced (None / unpriced=True) rather than guessed.
ELEVENLABS_USD_PER_MILLION_CHARS: dict[str, Decimal] = {
    "eleven_flash_v2_5": Decimal("40"),
    "eleven_flash_v2": Decimal("40"),
    "eleven_turbo_v2_5": Decimal("40"),
    "eleven_turbo_v2": Decimal("40"),
}


class TTSProvider(Protocol):
    """Pluggable interface for Mode B text-to-speech synthesis providers."""

    name: str
    is_cloud: bool

    def validate_config(self, *, model: str, voice: str) -> None: ...

    def estimate_cost_usd(
        self,
        *,
        model: str,
        characters: int,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> Decimal | None: ...

    def build_livekit_tts(self, *, model: str, voice: str) -> Any: ...


class ElevenLabsTTSProvider:
    """Cloud ElevenLabs TTS provider using ``ELEVENLABS_API_KEY``."""

    name = "elevenlabs"
    is_cloud = True

    @staticmethod
    def _api_key() -> str:
        return os.environ.get("ELEVENLABS_API_KEY", "").strip()

    @staticmethod
    def resolve_voice_id(voice: str) -> str:
        cleaned = (voice or "").strip()
        if not cleaned:
            return DEFAULT_ELEVENLABS_VOICE_ID
        return ELEVENLABS_VOICE_IDS.get(cleaned.casefold(), cleaned)

    def validate_config(self, *, model: str, voice: str) -> None:
        if not self._api_key():
            raise ValueError("ElevenLabs TTS requires ELEVENLABS_API_KEY.")
        if not (model or "").strip():
            raise ValueError("Configure REALTIME_VOICE_TTS_MODEL for ElevenLabs TTS.")
        if not self.resolve_voice_id(voice):
            raise ValueError("Configure REALTIME_VOICE_TTS_VOICE for ElevenLabs TTS.")

    def estimate_cost_usd(
        self,
        *,
        model: str,
        characters: int,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> Decimal | None:
        rate = ELEVENLABS_USD_PER_MILLION_CHARS.get((model or "").strip())
        if rate is None or characters < 0:
            return None
        return (Decimal(characters) * rate) / Decimal(1_000_000)

    def build_livekit_tts(self, *, model: str, voice: str) -> Any:
        from livekit.plugins import elevenlabs

        self.validate_config(model=model, voice=voice)
        return elevenlabs.TTS(
            voice_id=self.resolve_voice_id(voice),
            model=model.strip(),
            api_key=self._api_key(),
        )


_PROVIDERS: dict[str, TTSProvider] = {}


def register_tts_provider(provider: TTSProvider) -> None:
    key = provider.name.strip().lower()
    if not key:
        raise ValueError("TTS provider name cannot be empty.")
    _PROVIDERS[key] = provider


def get_tts_provider(name: str) -> TTSProvider:
    key = (name or "").strip().lower()
    provider = _PROVIDERS.get(key)
    if provider is None:
        known = ", ".join(sorted(_PROVIDERS)) or "none"
        raise ValueError(f"Unsupported realtime voice TTS provider {name!r} (configured: {known}).")
    return provider


def list_tts_providers() -> tuple[str, ...]:
    return tuple(sorted(_PROVIDERS))


def configured_tts_settings() -> tuple[str, str, str]:
    provider = (
        (getattr(settings, "REALTIME_VOICE_TTS_PROVIDER", DEFAULT_TTS_PROVIDER) or DEFAULT_TTS_PROVIDER).strip().lower()
    )
    model = (getattr(settings, "REALTIME_VOICE_TTS_MODEL", DEFAULT_TTS_MODEL) or DEFAULT_TTS_MODEL).strip()
    voice = (
        getattr(settings, "REALTIME_VOICE_TTS_VOICE", DEFAULT_ELEVENLABS_VOICE_ID) or DEFAULT_ELEVENLABS_VOICE_ID
    ).strip()
    return provider, model, voice


register_tts_provider(ElevenLabsTTSProvider())
