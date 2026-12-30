"""Opt-in, pluggable attention inbox and escalation primitives for Django apps.

Add ``"django_ergo.attention"`` to ``INSTALLED_APPS`` to enable models and
database persistence. When omitted, zero tables, migrations, hooks, or runtime
overhead are registered.
"""

from __future__ import annotations

from importlib import import_module

__all__ = [
    "AttentionError",
    "AttentionInbox",
    "AttentionItem",
    "AttentionKind",
    "AttentionPayloadHashError",
    "AttentionSink",
    "AttentionStage",
    "AttentionStateError",
    "AttentionStatus",
    "AttentionUrgency",
    "AttentionValidationError",
    "DefaultEscalationPolicy",
    "DictScarTracker",
    "EscalationContext",
    "EscalationDecision",
    "EscalationLadderPolicy",
    "EscalationPolicy",
    "EscalationResult",
    "EscalationStage",
    "InMemoryScarTracker",
    "ResolutionValidator",
    "ScarTracker",
    "SinkFilter",
    "SubjectAdapter",
    "authorize_resolution",
    "bind_auto_close_signal",
    "clear_policies",
    "clear_resolution_validators",
    "clear_sinks",
    "clear_subject_adapters",
    "compute_payload_hash",
    "escalate",
    "get_policy",
    "get_subject_adapter",
    "list_policies",
    "list_resolution_validators",
    "list_sinks",
    "list_subject_adapters",
    "register_policy",
    "register_resolution_authorizer",
    "register_resolution_validator",
    "register_sink",
    "register_subject_adapter",
    "unbind_auto_close_signal",
    "unregister_policy",
    "unregister_resolution_authorizer",
    "unregister_resolution_validator",
    "unregister_sink",
    "unregister_subject_adapter",
    "verify_payload_hash",
]

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "unregister_resolution_authorizer": (
        "django_ergo.attention.adapters",
        "unregister_resolution_authorizer",
    ),
    "register_resolution_authorizer": (
        "django_ergo.attention.adapters",
        "register_resolution_authorizer",
    ),
    "authorize_resolution": ("django_ergo.attention.adapters", "authorize_resolution"),
    "AttentionError": ("django_ergo.attention.types", "AttentionError"),
    "AttentionKind": ("django_ergo.attention.types", "AttentionKind"),
    "AttentionPayloadHashError": (
        "django_ergo.attention.types",
        "AttentionPayloadHashError",
    ),
    "AttentionStateError": ("django_ergo.attention.types", "AttentionStateError"),
    "AttentionValidationError": (
        "django_ergo.attention.types",
        "AttentionValidationError",
    ),
    "compute_payload_hash": ("django_ergo.attention.types", "compute_payload_hash"),
    "verify_payload_hash": ("django_ergo.attention.types", "verify_payload_hash"),
    "AttentionItem": ("django_ergo.attention.models", "AttentionItem"),
    "AttentionStage": ("django_ergo.attention.models", "AttentionStage"),
    "AttentionStatus": ("django_ergo.attention.models", "AttentionStatus"),
    "AttentionUrgency": ("django_ergo.attention.models", "AttentionUrgency"),
    "AttentionInbox": ("django_ergo.attention.service", "AttentionInbox"),
    "AttentionSink": ("django_ergo.attention.sinks", "AttentionSink"),
    "SinkFilter": ("django_ergo.attention.sinks", "SinkFilter"),
    "clear_sinks": ("django_ergo.attention.sinks", "clear_sinks"),
    "list_sinks": ("django_ergo.attention.sinks", "list_sinks"),
    "register_sink": ("django_ergo.attention.sinks", "register_sink"),
    "unregister_sink": ("django_ergo.attention.sinks", "unregister_sink"),
    "ResolutionValidator": ("django_ergo.attention.adapters", "ResolutionValidator"),
    "SubjectAdapter": ("django_ergo.attention.adapters", "SubjectAdapter"),
    "bind_auto_close_signal": (
        "django_ergo.attention.adapters",
        "bind_auto_close_signal",
    ),
    "clear_resolution_validators": (
        "django_ergo.attention.adapters",
        "clear_resolution_validators",
    ),
    "clear_subject_adapters": (
        "django_ergo.attention.adapters",
        "clear_subject_adapters",
    ),
    "get_subject_adapter": ("django_ergo.attention.adapters", "get_subject_adapter"),
    "list_resolution_validators": (
        "django_ergo.attention.adapters",
        "list_resolution_validators",
    ),
    "list_subject_adapters": (
        "django_ergo.attention.adapters",
        "list_subject_adapters",
    ),
    "register_resolution_validator": (
        "django_ergo.attention.adapters",
        "register_resolution_validator",
    ),
    "register_subject_adapter": (
        "django_ergo.attention.adapters",
        "register_subject_adapter",
    ),
    "unbind_auto_close_signal": (
        "django_ergo.attention.adapters",
        "unbind_auto_close_signal",
    ),
    "unregister_resolution_validator": (
        "django_ergo.attention.adapters",
        "unregister_resolution_validator",
    ),
    "unregister_subject_adapter": (
        "django_ergo.attention.adapters",
        "unregister_subject_adapter",
    ),
    "DefaultEscalationPolicy": (
        "django_ergo.attention.escalation",
        "DefaultEscalationPolicy",
    ),
    "DictScarTracker": ("django_ergo.attention.escalation", "DictScarTracker"),
    "EscalationContext": ("django_ergo.attention.escalation", "EscalationContext"),
    "EscalationDecision": ("django_ergo.attention.escalation", "EscalationDecision"),
    "EscalationLadderPolicy": (
        "django_ergo.attention.escalation",
        "EscalationLadderPolicy",
    ),
    "EscalationPolicy": ("django_ergo.attention.escalation", "EscalationPolicy"),
    "EscalationResult": ("django_ergo.attention.escalation", "EscalationResult"),
    "EscalationStage": ("django_ergo.attention.escalation", "EscalationStage"),
    "InMemoryScarTracker": ("django_ergo.attention.escalation", "InMemoryScarTracker"),
    "ScarTracker": ("django_ergo.attention.escalation", "ScarTracker"),
    "clear_policies": ("django_ergo.attention.escalation", "clear_policies"),
    "escalate": ("django_ergo.attention.escalation", "escalate"),
    "get_policy": ("django_ergo.attention.escalation", "get_policy"),
    "list_policies": ("django_ergo.attention.escalation", "list_policies"),
    "register_policy": ("django_ergo.attention.escalation", "register_policy"),
    "unregister_policy": ("django_ergo.attention.escalation", "unregister_policy"),
}


def __getattr__(name: str):
    if name in _LAZY_EXPORTS:
        module_name, attr_name = _LAZY_EXPORTS[name]
        module = import_module(module_name)
        return getattr(module, attr_name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
