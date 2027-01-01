"""Shared limits and serialization constants."""

from __future__ import annotations

_PYTHON_WHITESPACE = "".join(chr(i) for i in range(0x110000) if chr(i).isspace())


PAGE_MESSAGES = 50


CARD_STATUS = {"queued": "queued", "delivered": "working", "waiting": "waiting", "answered": "done", "failed": "failed"}


MAX_TABLE_PAGE = 200


ADMIN_ONLY_PLUGINS = ("bash", "orca", "bot_management")


OPEN_REQUESTS = ["queued", "delivered", "waiting"]


RESUMABLE = ("failed", "turn_limited")


ERROR_KINDS = [
    (
        ("insufficient_quota", "no credits remaining", "exceeded your current quota"),
        "The model provider's account is out of credits.",
        "Add credits to the account, then Resume.",
    ),
    (
        ("Incorrect API key", "invalid_api_key", "401"),
        "The model provider rejected the API key.",
        "Fix the key in the server's environment, then Resume.",
    ),
    (("environment variable",), "The bot's API key isn't set.", "Set it in the server's environment, then Resume."),
    (
        ("429", "rate limit", "Rate limit"),
        "The model provider is rate-limiting requests.",
        "Wait a minute, then Resume.",
    ),
    (
        ("timed out", "Timeout", "Connection error", "APIConnectionError"),
        "Couldn't reach the model provider.",
        "Check the connection, then Resume.",
    ),
    (
        ("Crashed", "died", "no longer running"),
        "The turn stopped unexpectedly (the server restarted or crashed).",
        "Resume to pick up where it left off.",
    ),
]


RESUME_NOTE = (
    "[Resume] Your last turn stopped before it finished ({why}). Pick up where you left off: "
    "check what you already did above (tool calls and their results), don't repeat finished "
    "steps, and complete the request."
)


MAX_TOKENS_RESUME_NOTE = (
    "[Resume] Your last turn stopped before it finished ({why}). "
    "An unfinished tool call was not saved or run. Check the conversation and tool results "
    "to see what was actually completed, and don't repeat completed work. "
    "Write long content in smaller pieces: one file per call and split documents into "
    "parts of about 2,000 words."
)


THUMBNAIL_SIDE = 320  # px on the long side: sharp at the sidebar's 2x sizes


VIDEO_DEMUXERS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,ogg,flv"


SANDBOXED = "sandbox allow-scripts allow-modals allow-popups allow-popups-to-escape-sandbox allow-downloads"


RANGE_CHUNK = 4 * 1024 * 1024  # most bytes an open-ended range ("bytes=N-") gets per response


TREE_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", ".mypy_cache", ".pytest_cache", ".ruff_cache"}


MAX_TREE_FILES = 3000


MAX_SOURCE_BYTES = 500_000


__all__ = [
    "_PYTHON_WHITESPACE",
    "PAGE_MESSAGES",
    "CARD_STATUS",
    "MAX_TABLE_PAGE",
    "ADMIN_ONLY_PLUGINS",
    "OPEN_REQUESTS",
    "RESUMABLE",
    "ERROR_KINDS",
    "RESUME_NOTE",
    "MAX_TOKENS_RESUME_NOTE",
    "THUMBNAIL_SIDE",
    "VIDEO_DEMUXERS",
    "SANDBOXED",
    "RANGE_CHUNK",
    "TREE_SKIP_DIRS",
    "MAX_TREE_FILES",
    "MAX_SOURCE_BYTES",
]
