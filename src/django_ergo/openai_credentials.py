"""Explicit, fail-closed selection of OpenAI credentials by consumer."""

import os


def selected_openai_key(name: str = "") -> str:
    """Resolve the key from ``name``, else the host selector, else the legacy name.

    The legacy SDK name is used only when no selector is configured anywhere.
    """
    from django_ergo.openai_env import register_openai_alias

    register_openai_alias(name)
    source = name or host_openai_key_env() or "OPENAI_API_KEY"
    key = os.environ.get(source, "")
    if not key:
        msg = f"OpenAI API key is required: environment variable {source} is not set"
        raise ValueError(msg)
    return key


def host_openai_key_env() -> str:
    """The host-wide selector (``DJANGO_ERGO['OPENAI_API_KEY_ENV']``) or ""."""
    from django.conf import settings

    from django_ergo.openai_env import register_openai_alias

    if not settings.configured:  # standalone launchers read the env fallback
        return ""
    from django_ergo.settings import api_settings

    name = api_settings.OPENAI_API_KEY_ENV or ""
    register_openai_alias(name)
    return name


def voice_openai_key() -> str:
    from django_ergo.settings import api_settings

    return selected_openai_key(api_settings.VOICE_OPENAI_API_KEY_ENV)
