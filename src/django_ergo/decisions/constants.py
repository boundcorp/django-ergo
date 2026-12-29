"""Wire contract and validation constants for the Google Decisions API."""

from __future__ import annotations

from decimal import Decimal

DECISIONS_API_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
DECISIONS_ALLOWED_HOST = "generativelanguage.googleapis.com"
DECISIONS_ALLOWED_PATH = "/v1beta/decisions"
DEFAULT_DECISIONS_MODEL = "gemini-decision-2"
DEFAULT_TIMEOUT_SECONDS = 20.0

MAX_QUESTIONS_PER_REQUEST = 1000
MIN_CRITERIA_COUNT = 2
MAX_CRITERIA_COUNT = 255

MAX_CHOICE_OPTION_CHARS = 128
MAX_CHOICE_OPTION_UTF8_BYTES = 512

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 4 * 1024 * 1024
MAX_AUDIO_BYTES = 4 * 1024 * 1024

VALID_IMAGE_RESOLUTIONS = frozenset({"low", "medium", "high", "ultra_high"})
VALID_IMAGE_MIME_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "image/heic",
        "image/heif",
    }
)
VALID_VIDEO_MIME_TYPES = frozenset({"video/mp4", "video/webm"})
VALID_AUDIO_MIME_TYPES = frozenset(
    {"audio/mpeg", "audio/wav", "audio/ogg", "audio/flac"}
)

DECISIONS_PRICE_PER_MILLION_INPUT_TOKENS_USD = Decimal("0.10")

# Minimum conservative reservation per media block. Byte-size bounds may be larger.
IMAGE_TOKEN_UPPER_BOUND = 16_384
VIDEO_TOKEN_UPPER_BOUND = 32_768
AUDIO_TOKEN_UPPER_BOUND = 16_384
TEXT_TOKEN_UPPER_BOUND = 1_024
DEFAULT_MAX_QUESTIONS_PER_BATCH = 900
