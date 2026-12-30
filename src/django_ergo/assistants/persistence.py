"""Resolve call persistence without importing either concrete model module."""

from django.apps import apps


def get_structured_call_model():
    """Use the factory identity when installed, otherwise the standalone app."""
    label = "django_ergo" if apps.is_installed("django_ergo") else "ergo_assistants"
    return apps.get_model(label, "StructuredCall")
