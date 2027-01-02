"""Baseline API inventory for the bot runtime facade."""

import inspect

from django_ergo.bots import runtime

BASELINE_EXPORTS = [
    "AUTO_STATE_KEY",
    "AutoRecallContextSource",
    "Bot",
    "BotDefinition",
    "BotPlugin",
    "CHAT_ROLE",
    "COMPACTION_KEY",
    "ChatReply",
    "CompactionMode",
    "ContextBuilder",
    "ConversationSession",
    "DEFAULT_EFFORT",
    "EFFORTS",
    "EngineSpec",
    "FIREWORKS",
    "FunctionToolkit",
    "MAIN",
    "MAIN_ROLE",
    "MessageContextSource",
    "MessageHistoryToolkit",
    "PRIVATE_ENGINE_TYPES",
    "PRIVATE_RESERVED_CONFIG",
    "PluginSpec",
    "PolicyError",
    "Providers",
    "ROOT_ROLE",
    "STATE_KEY",
    "SessionSource",
    "Skill",
    "SkillDef",
    "SkillSet",
    "StructuredCall",
    "StructuredCallError",
    "THREAD_ROLE",
    "TYPE_CHECKING",
    "TextContextSource",
    "ToolContext",
    "TurnBudget",
    "TurnResult",
    "_as_list",
    "_carried_origin_for_call",
    "_maybe_await",
    "_notice_target_fields",
    "_refusal_notice_outbox_spec",
    "_refusal_side_effects_settled",
    "_resume_pending_delegate_refusal",
    "_service_turn_tools",
    "annotations",
    "apply_budget",
    "async_execution",
    "asyncio",
    "build_engine",
    "chat_reply_spec",
    "copy",
    "dataclass",
    "delegate_refusal_needs_settlement",
    "ensure_compiled",
    "field",
    "get_default_engine_spec",
    "import_string",
    "inspect",
    "is_auto",
    "is_protected_env",
    "library_skills",
    "load_skills",
    "load_tool_module",
    "logger",
    "logging",
    "messaging",
    "mint_grant",
    "normalize_compaction_mode",
    "os",
    "page_actions",
    "pools",
    "record_switch",
    "refuse_delegate_call",
    "refuse_delegate_recovery",
    "refuse_delegate_resume",
    "resolve_plugin_class",
    "resume_structured_call",
    "roles",
    "route_model",
    "routing_retry_model",
    "run_structured_call",
    "service_refusal_needs_settlement",
    "settle_failed_service_call",
    "sync_to_async",
    "thread_message_identity",
    "tier_of",
    "time",
    "update_metadata",
    "with_effort",
]

BASELINE_FUNCTIONS = [
    "_maybe_await",
    "with_effort",
    "_carried_origin_for_call",
    "_notice_target_fields",
    "_refusal_notice_outbox_spec",
    "_refusal_side_effects_settled",
    "delegate_refusal_needs_settlement",
    "service_refusal_needs_settlement",
    "settle_failed_service_call",
    "_resume_pending_delegate_refusal",
    "refuse_delegate_call",
    "refuse_delegate_resume",
    "refuse_delegate_recovery",
    "_as_list",
    "_service_turn_tools",
]

BASELINE_TURN_RESULT_METHODS = [
    "from_call",
    "text",
    "suggestions",
    "needs_approval",
    "error",
]

BASELINE_BOT_METHODS = [
    "__init__",
    "_named_skills",
    "_default_skills",
    "_with_skill_plugins",
    "_skill_defs",
    "code",
    "table",
    "_module_toolkits",
    "load",
    "plugin",
    "providers",
    "private_pool",
    "model_ref",
    "private_target",
    "session_model",
    "pick_model",
    "session_effort",
    "pick_effort",
    "session_model_ref",
    "route",
    "_check_switched_on",
    "_route_pools",
    "_set_routed",
    "retry_model",
    "reroute",
    "resolve_ref",
    "_select_engine_spec",
    "engine_spec",
    "_normal_engine_spec",
    "_add_key",
    "_private_spec",
    "thread_metadata",
    "make_ancillary_engine",
    "_compaction_ref",
    "_public_compaction_engine_factory",
    "_delegate_compaction_engine_factory",
    "_try_delegate_spec",
    "make_engine",
    "_pooled",
    "_pool_dispatch",
    "_check_dispatch",
    "_attach_spend_guard",
    "ancillary_decision",
    "sessions",
    "main_session",
    "chat_session",
    "always_loaded_chars",
    "warn_if_instructions_large",
    "instructions_for",
    "chat_name",
    "create_session",
    "_initial_message_tagging_enabled",
    "_create",
    "inherited_origin",
    "close_session",
    "tool_context",
    "is_root",
    "is_main",
    "is_window",
    "history_sources",
    "history_scope_note",
    "linked_source",
    "skillset",
    "_function_context_sources",
    "toolkits",
    "_attach_message_tag_sources",
    "context_builder",
    "_build_preturn_retrievers",
    "_kb_retriever",
    "_table_retriever",
    "_history_retriever",
    "_build_preturn_router",
    "_apply_preturn_result",
    "_prepare",
    "_refresh_instructions",
    "_refresh_compaction",
    "reply_spec",
    "ask",
    "_ask",
    "pending_call",
    "resume",
    "recover_delegate_approval",
    "_settle_service_call",
    "_service_spend_problem",
    "serve",
]


def test_legacy_exports_are_available():
    assert len(BASELINE_EXPORTS) == 92
    assert not (set(BASELINE_EXPORTS) - set(vars(runtime)))


def test_legacy_functions_are_available():
    assert len(BASELINE_FUNCTIONS) == 15
    assert all(
        inspect.isfunction(getattr(runtime, name)) for name in BASELINE_FUNCTIONS
    )


def test_legacy_class_methods_are_available():
    assert len(BASELINE_TURN_RESULT_METHODS) == 5
    assert len(BASELINE_BOT_METHODS) == 85
    assert all(
        hasattr(runtime.TurnResult, name) for name in BASELINE_TURN_RESULT_METHODS
    )
    assert all(hasattr(runtime.Bot, name) for name in BASELINE_BOT_METHODS)


def test_root_session_alias():
    assert runtime.Bot.root_session is runtime.Bot.main_session


def test_runtime_class_module_identity():
    assert runtime.Bot.__module__ == "django_ergo.bots.runtime"
    assert runtime.TurnResult.__module__ == "django_ergo.bots.runtime"


def test_legacy_signatures_match_baseline():
    import hashlib

    def digest(owner, names):
        signatures = []
        for name in names:
            member = inspect.getattr_static(owner, name)
            if isinstance(member, property):
                member = member.fget
            if isinstance(member, classmethod | staticmethod):
                member = member.__func__
            signatures.append(f"{name}:{inspect.signature(member)}")
        return hashlib.sha256("\n".join(signatures).encode()).hexdigest()

    assert digest(runtime.Bot, BASELINE_BOT_METHODS) == (
        "0294e39de2a10661a82f029898b7f642054f29504266097d836c8ae129058291"
    )
    assert digest(runtime.TurnResult, BASELINE_TURN_RESULT_METHODS) == (
        "4ba6b728f1ab954a3697afb222516ca90cbd1123d330022e440446ffe9994a9f"
    )
    assert digest(runtime, BASELINE_FUNCTIONS) == (
        "5de201ee06209901f285116bbe41a67c6ccfd62bd1cb599dceeafbc890416312"
    )


def test_framework_handle_identity():
    from django_ergo.conversation.toolkit import _is_framework_handle

    assert _is_framework_handle(object.__new__(runtime.Bot))
    assert _is_framework_handle(runtime.TurnResult(session=None))


def test_facade_routing_patches(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    providers = SimpleNamespace(
        pools=SimpleNamespace(legacy=True),
        is_private=lambda ref: False,
        check_public=lambda model, **kwargs: model,
    )
    bot = SimpleNamespace(
        providers=providers,
        private_pool=None,
        session_model=lambda session: "auto/small",
        _check_switched_on=lambda ref: None,
        _set_routed=Mock(),
    )
    compiled = Mock()
    route = Mock(return_value="model-a")
    monkeypatch.setattr(runtime, "ensure_compiled", compiled)
    monkeypatch.setattr(runtime, "route_model", route)
    session = SimpleNamespace(metadata={})
    assert runtime.Bot.route(bot, session) == "model-a"
    compiled.assert_called_once()
    route.assert_called_once_with(providers, "small", "")


def test_facade_build_engine_patch(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    spec = runtime.EngineSpec("openai")
    engine = SimpleNamespace()
    build = Mock(return_value=engine)
    monkeypatch.setattr(runtime, "build_engine", build)
    bot = SimpleNamespace(
        _try_delegate_spec=lambda *args, **kwargs: (None, None),
        _pool_dispatch=lambda *args: (None, ""),
        _select_engine_spec=lambda *args, **kwargs: (spec, None),
        _engine_factory=None,
        _attach_spend_guard=Mock(),
        definition=SimpleNamespace(
            tool_results_in_context=None, tool_results_tokens=None, current_time=False
        ),
    )
    assert runtime.Bot.make_engine(bot) is engine
    build.assert_called_once_with(spec)


def test_all_submodules_import_in_fresh_processes():
    import os
    import subprocess
    import sys
    from pathlib import Path

    import pytest

    package = Path(runtime.__file__).parent
    for path in sorted(package.glob("*.py")):
        if path.name == "__init__.py":
            continue
        code = (
            "import django; django.setup(); "
            f"import importlib; importlib.import_module('django_ergo.bots.runtime.{path.stem}')"
        )
        env = {**os.environ, "DJANGO_SETTINGS_MODULE": "tests.example_app.settings"}
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if result.returncode:
            pytest.fail(f"{path.name}: {result.stderr}")
