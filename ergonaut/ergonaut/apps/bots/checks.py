import logging
import shutil

from django.conf import settings
from django.core.checks import Error, Warning, register

logger = logging.getLogger(__name__)


@register()
def voice_ffprobe_check(app_configs, **kwargs):
    if settings.VOICE_TRANSCRIPTION_ENABLED and shutil.which("ffprobe") is None:
        return [
            Warning(
                "Voice transcription is enabled, but ffprobe was not found on PATH.",
                hint="Install ffmpeg (which includes ffprobe) and make ffprobe available on PATH.",
                id="ergonaut_bots.W001",
            )
        ]
    return []


@register()
def message_tags_config_check(app_configs, **kwargs):
    """Report malformed bot message_tags / message_tagging_enabled definitions."""
    from django_ergo.bots import webhooks
    from django_ergo.conversation.tag_syntax import TagError, parse_message_tags

    registry = webhooks.get_registry()
    if registry is None:
        return []

    errors = []
    for folder, err in (getattr(registry, "failed", None) or {}).items():
        if "message_tags" in err or "message_tagging_enabled" in err:
            errors.append(
                Error(
                    f"Invalid message_tags config in {folder}: {err}",
                    id="ergonaut_bots.E001",
                )
            )
    for bot in registry:
        raw_tags = (getattr(bot.definition, "raw", None) or {}).get("message_tags")
        if raw_tags is not None:
            try:
                parse_message_tags(raw_tags)
            except TagError as exc:
                errors.append(
                    Error(
                        f"Bot {bot.name!r} has invalid message_tags: {exc}",
                        id="ergonaut_bots.E002",
                    )
                )
    return errors


def warn_if_voice_ffprobe_missing():
    for warning in voice_ffprobe_check(None):
        logger.warning("%s %s", warning.msg, warning.hint)
