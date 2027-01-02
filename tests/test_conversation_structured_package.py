"""Static compatibility baseline captured from the original structured module."""

import hashlib
import inspect

from django_ergo.conversation import structured

BASELINE_EXPORTS = [
    "AllowlistToolkit",
    "Any",
    "ApprovalPreview",
    "AttemptKind",
    "AttemptTelemetry",
    "AutoApproveDecision",
    "BUDGET_ERROR_CATEGORY",
    "BaseModel",
    "BudgetExceeded",
    "BudgetMeter",
    "ClaudeToolAdapter",
    "ContextVar",
    "ConversationSession",
    "DEFAULT_OUTPUT_TOOL",
    "EngineSpec",
    "MAX_ERROR_CHARS",
    "MAX_VALIDATION_RETRIES",
    "MIN_SOFT_BUDGET_TURNS",
    "MediaPart",
    "MessageBlock",
    "OUTPUT_ACCEPTED",
    "OpenAIToolAdapter",
    "PendingApproval",
    "PreSeedCall",
    "Protocol",
    "REFUSAL_ERROR",
    "RETRY_DELAYS",
    "STOPPED_NOTICE",
    "SeededToolCall",
    "SteeringMessage",
    "StructuredCall",
    "StructuredCallError",
    "StructuredCallResult",
    "StructuredCallSpec",
    "StructuredCallStatus",
    "StructuredOutputToolkit",
    "TYPE_CHECKING",
    "Toolkit",
    "TurnBudget",
    "TurnControl",
    "TurnSignal",
    "USAGE_FIELDS",
    "UncertainTransportError",
    "ValidationError",
    "_BUDGET_NOT_RUN",
    "_ERROR_CATEGORIES",
    "_INVALID_TOOL_ARGUMENTS",
    "_MAX_TOKENS_STOPS",
    "_MemoryTranscript",
    "_NON_TEXT_BLOCK_TYPES",
    "_NOT_RUN",
    "_REFUSAL_STOPS",
    "_REVOKED",
    "_Run",
    "_SessionTranscript",
    "_TEXT_BLOCK_TYPES",
    "_TOKEN_FIELDS",
    "_TOOL_CALL_BLOCK_TYPES",
    "_TRANSIENT_ERRORS",
    "_TRUNCATED_TOOL_CALL",
    "_accept",
    "_append_delegate_result_once",
    "_append_nonempty_str",
    "_blocking_attention_payload",
    "_budget_stop",
    "_call_bot_name",
    "_claim_pending_review",
    "_collect_dict_text_values",
    "_collect_nested_text_fields",
    "_collect_text_values",
    "_collect_tool_call_names",
    "_current_pending_review",
    "_decode_json_fields",
    "_delegate_approval_expired",
    "_delegate_tool_revision_matches",
    "_delegated",
    "_delegated_or_fallback",
    "_delegated_recovery_evidence",
    "_engine",
    "_error_category",
    "_extra_system",
    "_fail",
    "_fail_delegated_in_progress",
    "_is_retryable_rate_limit",
    "_is_transient",
    "_lifecycle_approvals",
    "_lifecycle_thread_turn",
    "_loop",
    "_loop_inner",
    "_mark_delegate_continuation",
    "_media_to_attachments",
    "_normalize_message_and_media",
    "_observed",
    "_persist_delegate_result_marker",
    "_policy_refusal",
    "_prune_compacted_skills",
    "_record_tools",
    "_resolve_session_pre_seeds",
    "_response_text",
    "_run_loop",
    "_run_pre_seeds",
    "_save_usage",
    "_scoped_max_tokens",
    "_scoped_thinking",
    "_seed_initial_call",
    "_session_engine",
    "_session_people",
    "_should_skip_delegated_compaction",
    "_stop",
    "_storable",
    "_strip_bytes",
    "_submit_nudge",
    "_take_text_answer",
    "_wants_container",
    "_with_retry",
    "_wrap_up_note",
    "add_request_cost",
    "anext_sequence",
    "annotations",
    "approval_decision",
    "approval_pending_digest",
    "apps",
    "asyncio",
    "authenticated_approval_batch",
    "auto_approved",
    "automatic_request_retries",
    "budget_chars",
    "budgeted",
    "build_engine",
    "collect_toolkit_schemas",
    "contextlib",
    "copy",
    "current_call",
    "current_meter",
    "current_tool_use_id",
    "dataclass",
    "dispatch_tool",
    "dispatch_tool_once",
    "extract_status_code",
    "field",
    "find_toolkit",
    "get_args",
    "get_default_engine_spec",
    "get_origin",
    "hashlib",
    "is_ref",
    "is_uncertain_transport_error",
    "json",
    "log",
    "logging",
    "maybe_compact",
    "prepare_messages",
    "record_kb_usage",
    "recover_delegated_approval",
    "render_call",
    "requires_approval",
    "resume_structured_call",
    "revise_structured_call",
    "run_structured_call",
    "soft_budget_threshold",
    "soft_budget_warning",
    "storable_ref",
    "structured_call_finished",
    "structured_call_started",
    "sync_to_async",
    "system_identity",
    "text_to_tool_use",
    "time",
    "timezone",
    "transaction",
    "trim_tool_results",
    "uuid",
    "validate_thinking_budget",
    "validate_thinking_level",
]

BASELINE_FUNCTIONS = [
    "_accept",
    "_append_delegate_result_once",
    "_append_nonempty_str",
    "_blocking_attention_payload",
    "_budget_stop",
    "_call_bot_name",
    "_claim_pending_review",
    "_collect_dict_text_values",
    "_collect_nested_text_fields",
    "_collect_text_values",
    "_collect_tool_call_names",
    "_current_pending_review",
    "_decode_json_fields",
    "_delegate_approval_expired",
    "_delegate_tool_revision_matches",
    "_delegated",
    "_delegated_or_fallback",
    "_delegated_recovery_evidence",
    "_engine",
    "_error_category",
    "_extra_system",
    "_fail",
    "_fail_delegated_in_progress",
    "_is_retryable_rate_limit",
    "_is_transient",
    "_lifecycle_approvals",
    "_lifecycle_thread_turn",
    "_loop",
    "_loop_inner",
    "_mark_delegate_continuation",
    "_media_to_attachments",
    "_normalize_message_and_media",
    "_observed",
    "_persist_delegate_result_marker",
    "_policy_refusal",
    "_prune_compacted_skills",
    "_record_tools",
    "_resolve_session_pre_seeds",
    "_response_text",
    "_run_loop",
    "_run_pre_seeds",
    "_save_usage",
    "_scoped_max_tokens",
    "_scoped_thinking",
    "_seed_initial_call",
    "_session_engine",
    "_session_people",
    "_should_skip_delegated_compaction",
    "_stop",
    "_storable",
    "_strip_bytes",
    "_submit_nudge",
    "_take_text_answer",
    "_wants_container",
    "_with_retry",
    "_wrap_up_note",
    "recover_delegated_approval",
    "render_call",
    "resume_structured_call",
    "revise_structured_call",
    "run_structured_call",
    "soft_budget_threshold",
    "soft_budget_warning",
]

BASELINE_METHODS = {
    "PreSeedCall": ["__init__", "__repr__", "__eq__"],
    "SteeringMessage": ["__init__", "__repr__", "__eq__"],
    "StructuredCallError": [],
    "StructuredCallResult": [
        "session",
        "status",
        "ok",
        "error",
        "__init__",
        "__repr__",
        "__eq__",
    ],
    "StructuredCallSpec": [
        "all_pre_seeds",
        "__post_init__",
        "parse_text",
        "__init__",
        "__repr__",
        "__eq__",
    ],
    "StructuredOutputToolkit": [
        "__init__",
        "has_tool",
        "get_tools_schema",
        "execute_tool",
        "render_overview",
    ],
    "TurnControl": ["check", "__subclasshook__", "__init__"],
    "TurnSignal": ["__init__", "__repr__", "__eq__"],
    "_MemoryTranscript": [
        "__init__",
        "append_user",
        "append_tool_exchange",
        "append_tool_results",
        "append_response_text",
        "answer_as_tool_call",
        "respond",
        "finish",
    ],
    "_Run": [
        "record_attempt",
        "__post_init__",
        "tool_schemas",
        "needs_approval",
        "fence",
        "autoapprove",
        "run_tool",
        "approval_preview",
        "steer",
        "__init__",
        "__repr__",
        "__eq__",
    ],
    "_SessionTranscript": [
        "__init__",
        "_rows",
        "append_user",
        "append_initial_user",
        "append_tool_exchange",
        "append_tool_results",
        "append_response_text",
        "answer_as_tool_call",
        "respond",
        "finish",
        "_add_usage",
    ],
}

BASELINE_SIGNATURES = {
    "PreSeedCall": "17b9d16b8fe2e0aea95fcedcf50ffb6adb30bd8afb98007dc34db141ca099a8c",
    "SteeringMessage": "1623ba75d35c3d11790382e6d7fa4660c73477fa2dfe17dcad99e56c89e4bd87",
    "StructuredCallError": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "StructuredCallResult": "0505e9634195b253c7bb2813afe3801d6a7e31f0a09f5b5cb9f0b557422f13e7",
    "StructuredCallSpec": "c2e3c8702e6c697e177cef1484511c7fd5885a4eaa7edabb5f7e2443a12f4ee5",
    "StructuredOutputToolkit": "579bcd492604e03d046e4ac7b65ef397b44f9120a955aa46792fcee908b56221",
    "TurnControl": "f46c74ecf487c6259a30c17818941b89f5cb3a49a3a14a146f3e804a8c8ac56c",
    "TurnSignal": "77f5a36ada80eb51eedb502342d4fc3c566a3f9e61aa7d6662550b4d109a7824",
    "_MemoryTranscript": "7d1e995c52d03aa329e3f0a0801926d8742d44f2b31388cc799e06eac2d2f99d",
    "_Run": "81cdfa308e4cf2d919fd900aec3cd2864db6d4e31261ba933b36259b6382b92a",
    "_SessionTranscript": "a7e7036f6f2edeb9e061169e38595dae4955774ad340679d1f78db9324947d63",
}

FUNCTION_SIGNATURES = "2cbba78ad8184181bc51c5dd18e017aeb8d2e17942719e449023c24013227a2b"


def _digest(owner, names):
    signatures = []
    for name in names:
        member = inspect.getattr_static(owner, name)
        if isinstance(member, property):
            member = member.fget
        if isinstance(member, classmethod | staticmethod):
            member = member.__func__
        signatures.append(f"{name}:{inspect.signature(member)}")
    return hashlib.sha256("\n".join(signatures).encode()).hexdigest()


def test_legacy_exports_and_signatures():
    assert not (set(BASELINE_EXPORTS) - set(vars(structured)))
    assert _digest(structured, BASELINE_FUNCTIONS) == FUNCTION_SIGNATURES
    for name, methods in BASELINE_METHODS.items():
        assert _digest(getattr(structured, name), methods) == BASELINE_SIGNATURES[name]


def test_shared_facade_objects():
    from django_ergo.conversation.structured import _facade
    from django_ergo.conversation.structured import loop

    assert _facade.facade().current_call is structured.current_call
    assert loop._facade().current_call is structured.current_call
    assert loop._facade()._REVOKED is structured._REVOKED
    assert structured.logger is structured.log
    assert structured.logger.name == "django_ergo.conversation.structured"


def test_package_modules_import_in_fresh_process():
    import os
    import subprocess
    import sys

    code = """\
import django
import importlib
import pkgutil
django.setup()
import django_ergo.conversation.structured as package
for module in pkgutil.iter_modules(package.__path__, package.__name__ + '.'):
    importlib.import_module(module.name)
"""
    env = {**os.environ, "DJANGO_SETTINGS_MODULE": "tests.example_app.settings"}
    subprocess.run([sys.executable, "-c", code], env=env, check=True)


def test_package_module_size():
    from pathlib import Path

    package = Path(structured.__file__).parent
    assert package.is_dir()
    assert all(
        len(path.read_text().splitlines()) <= 550 for path in package.glob("*.py")
    )


def test_facade_patch_targets_are_resolved_dynamically():
    import ast
    from pathlib import Path

    package = Path(structured.__file__).parent
    accesses = set()
    for path in package.glob("*.py"):
        tree = ast.parse(path.read_text())
        accesses.update(
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "_facade"
        )
    assert {
        "RETRY_DELAYS",
        "maybe_compact",
        "_loop",
        "_engine",
        "_delegated",
        "_claim_pending_review",
        "current_call",
        "_REVOKED",
    } <= accesses


async def test_facade_retry_delays_patch(monkeypatch):
    import pytest

    from django_ergo.conversation.structured import preparation

    class APIConnectionError(Exception):
        pass

    attempts = 0

    async def fail():
        nonlocal attempts
        attempts += 1
        raise APIConnectionError

    monkeypatch.setattr(structured, "RETRY_DELAYS", ())
    with pytest.raises(APIConnectionError):
        await preparation._with_retry(fail)
    assert attempts == 1


async def test_facade_delegated_patch(monkeypatch):
    from unittest.mock import AsyncMock

    from django_ergo.conversation.structured import delegation

    fake = AsyncMock(return_value=object())
    monkeypatch.setattr(structured, "_delegated", fake)
    run = object()
    result = await delegation._delegated_or_fallback(run, session=None)
    assert result is fake.return_value
    fake.assert_awaited_once_with(run, initial_seed=None)


def test_legacy_annotations_and_qualified_names():
    from typing import get_type_hints

    assert structured.StructuredCallError.__module__ == structured.__name__
    assert structured._fail.__module__ == structured.__name__
    assert get_type_hints(structured._fail)["call"] is structured.StructuredCall


async def test_facade_delegated_fallback_patches(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from unittest.mock import Mock

    from django_ergo.conversation.delegate import DelegatePreStartFallback
    from django_ergo.conversation.structured import delegation

    fallback = SimpleNamespace(engine_type="test", transport_type="http")
    engine = SimpleNamespace(engine_type="test", model="model", transport_type="http")
    call = SimpleNamespace(
        engine_type="", model_name="", metadata={}, asave=AsyncMock()
    )
    run = SimpleNamespace(
        spec=SimpleNamespace(budget=None),
        call=call,
        transcript=SimpleNamespace(),
        user=None,
        workflow=None,
        allow_approvals=False,
        control=None,
    )
    delegated = AsyncMock(
        side_effect=DelegatePreStartFallback(
            reason="test", stage="start", fallback_spec={}
        )
    )
    engine_factory = Mock(return_value=engine)
    compact = AsyncMock(return_value=None)
    loop = AsyncMock(return_value="done")
    monkeypatch.setattr(structured, "_delegated", delegated)
    monkeypatch.setattr(structured, "EngineSpec", lambda **kwargs: fallback)
    monkeypatch.setattr(structured, "_engine", engine_factory)
    monkeypatch.setattr(structured, "_session_engine", AsyncMock(return_value=engine))
    monkeypatch.setattr(structured, "maybe_compact", compact)
    monkeypatch.setattr(structured, "_Run", Mock(return_value=run))
    monkeypatch.setattr(structured, "_loop", loop)

    session = object()
    assert await delegation._delegated_or_fallback(run, session=session) == "done"
    engine_factory.assert_called_once_with(run.spec, fallback)
    compact.assert_awaited_once()
    loop.assert_awaited_once_with(run)
