import stat
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model

from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.definition import ChatDefinition
from django_ergo.bots.runtime import Bot
from django_ergo.bots.skillset import STATE_KEY
from django_ergo.bots.skillset import SkillDef
from django_ergo.bots.skillset import SkillSet
from django_ergo.bots.tools import BotTool
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.conversation.context import TextContextSource
from django_ergo.conversation.delegate import _delegate_context
from django_ergo.conversation.engines.agy_delegate import _step_prompt_tokens
from django_ergo.conversation.engines.claude_api import ClaudeAPIEngine
from django_ergo.conversation.messages import add_message
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from tests.test_conversation_structured import claude_engine
from tests.test_conversation_structured import claude_tool

User = get_user_model()


def test_legacy_expiry_unload_and_current_reference():
    skills = [
        SkillDef("history", ""),
        SkillDef("core", "", always=True),
        SkillDef("lazy", ""),
    ]
    saved = []
    kit = SkillSet(None, skills, turn=10, state=["lazy", "core"], save=saved.append)
    assert kit.loaded["lazy"] == 10
    assert saved[-1]["lazy"] == 10
    assert "always loaded" in kit.unload("core")
    assert "wasn't loaded" in kit.unload("unknown")
    assert "Unloaded" in kit.unload("lazy")
    assert "wasn't loaded" in kit.unload("lazy")
    kit.load("lazy")
    assert kit.loaded["lazy"] == 10
    referenced = SkillSet(None, skills, turn=20, state=kit.loaded, message="use lazy")
    assert referenced.loaded["lazy"] == 20
    expired = SkillSet(None, skills, turn=29, state=referenced.loaded)
    assert not expired.is_loaded("lazy")
    assert expired.is_loaded("core")


def test_skillset_init_guards_multimodal_message():
    skills = [SkillDef("history", ""), SkillDef("lazy", "")]
    kit = SkillSet(
        None,
        skills,
        turn=10,
        state={"lazy": 8},
        message=[{"type": "text", "text": "use lazy"}],
    )
    assert kit.loaded == {"lazy": 8}


def test_compaction_prunes_recent_idle_skills_without_turn_mutation():
    skills = [
        SkillDef("history", ""),
        SkillDef("core", "", always=True),
        SkillDef("dep", ""),
        SkillDef("keep", "", requires=["dep"]),
        SkillDef("drop", ""),
    ]
    saved = []
    # Construct SkillSet directly at the compaction turn (turn - last <= unload_after_turns).
    kit = SkillSet(
        None,
        skills,
        turn=10,
        state={"dep": 6, "keep": 6, "drop": 6},
        unload_after_turns=8,
        save=saved.append,
    )
    assert set(kit.loaded) == {"dep", "keep", "drop"}
    kit.prune_compacted("Please use keep")
    assert set(kit.loaded) == {"keep", "dep"}
    assert set(saved[-1]) == {"keep", "dep", "_active_order"}
    assert saved[-1]["_active_order"] == ["dep", "keep"]
    assert kit.is_loaded("core")


def test_delegated_context_contains_only_safe_metrics():
    kit = SkillSet(
        None, [SkillDef("history", ""), SkillDef("lazy", "")], state={"lazy": 1}
    )
    run = SimpleNamespace(
        toolkits=[kit],
        tool_schemas=[{}, {}],
        transcript=SimpleNamespace(
            sections=[
                {"title": "Skills", "tokens": 3, "text": "secret", "complete": True},
                {"title": "Bad", "tokens": True, "text": "ignored"},
            ]
        ),
    )
    context = _delegate_context(
        run,
        "secret prompt",
        "secret rules",
        {"largest_request_tokens": 33},
        num_turns=2,
    )
    assert context == {
        "tool_count": 2,
        "active_skills": ["history", "lazy"],
        "section_tokens": {"Skills": 3},
        "sections": [{"title": "Skills", "tokens": 3, "complete": True}],
        "prompt_chars": 25,
        "largest_request_tokens": 33,
        "requests": 2,
    }
    bare = _delegate_context(
        run,
        "",
        "",
        {"largest_request_tokens": True},
        num_turns=False,
    )
    assert "largest_request_tokens" not in bare
    assert "requests" not in bare
    assert "secret" not in str(context)
    assert all("text" not in s for s in context["sections"])


def test_step_prompt_tokens_extracts_agy_step_usage():
    event = {
        "event": "step_update",
        "step_update": {
            "step_type": "agent_response",
            "usage": {
                "input_tokens": 2372,
                "output_tokens": 66,
                "cache_read_tokens": 9104,
            },
        },
    }
    assert _step_prompt_tokens(event) == 11476
    assert _step_prompt_tokens({"event": "step_update", "step_update": {}}) is None
    assert (
        _step_prompt_tokens(
            {
                "event": "step_update",
                "step_update": {"usage": {"input_tokens": True}},
            }
        )
        is None
    )


def test_tool_call_and_reload_refresh_idle_clock():
    class Tool:
        def has_tool(self, name):
            return name == "lazy_action"

        def execute_tool(self, name, arguments):
            return "ok"

    skills = [SkillDef("lazy", "", toolkits=lambda ctx: [Tool()])]
    saved = []
    kit = SkillSet(None, skills, turn=5, state={"lazy": 1}, save=saved.append)
    assert kit.execute_tool("lazy_action", {}) == "ok"
    assert saved[-1]["lazy"] == 5
    kit.turn = 10
    kit.load("lazy")
    assert saved[-1]["lazy"] == 10


def test_compaction_retained_tool_calls_and_incoming_message():
    from django_ergo.conversation.structured import _prune_compacted_skills

    skills = [
        SkillDef("history", ""),
        SkillDef("keep", ""),
        SkillDef("incoming", ""),
        SkillDef(
            "newline_tool_skill",
            "",
            toolkits=lambda ctx: [
                FunctionToolkit([BotTool("pantry_count", "", lambda: 1, {}, [])])
            ],
        ),
        SkillDef("tab_skill", ""),
        SkillDef("drop", ""),
    ]
    kit = SkillSet(
        None,
        skills,
        turn=10,
        state={
            "keep": 6,
            "incoming": 6,
            "newline_tool_skill": 6,
            "tab_skill": 6,
            "drop": 6,
        },
        unload_after_turns=8,
    )
    engine = SimpleNamespace(
        history_rows=lambda session, sequence: [
            (
                None,
                {
                    "role": "assistant",
                    "content": "Please run:\npantry_count\nkeep\t\ttab_skill",
                },
            )
        ]
    )
    _prune_compacted_skills(
        [kit], SimpleNamespace(pk=1), engine, 10, "Also check\nincoming"
    )
    assert set(kit.loaded) == {"keep", "incoming", "newline_tool_skill", "tab_skill"}


def test_compaction_pruning_ignores_multimodal_metadata_and_keeps_text_and_tool_names():
    from django_ergo.conversation.structured import _prune_compacted_skills
    from django_ergo.conversation.structured_types import MediaPart

    skills = [
        SkillDef("alpha_skill", ""),
        SkillDef("beta_skill", ""),
        SkillDef("gamma_skill", ""),
        SkillDef("delta_skill", ""),
        SkillDef(
            "tool_skill",
            "",
            toolkits=lambda ctx: [
                FunctionToolkit([BotTool("tool_skill_run", "", lambda: 1, {}, [])])
            ],
        ),
        SkillDef("text_keep_skill", ""),
        SkillDef("result_keep_skill", ""),
    ]
    kit = SkillSet(
        None,
        skills,
        turn=10,
        state={
            "alpha_skill": 6,
            "beta_skill": 6,
            "gamma_skill": 6,
            "delta_skill": 6,
            "tool_skill": 6,
            "text_keep_skill": 6,
            "result_keep_skill": 6,
        },
        unload_after_turns=8,
    )
    engine = SimpleNamespace(
        history_rows=lambda session, sequence: [
            (
                None,
                {
                    "role": "alpha_skill",
                    "type": "message",
                    "content": [
                        {"type": "text", "text": "Please preserve text_keep_skill"},
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/beta_skill",
                                "data": "gamma_skill_base64_payload",
                            },
                        },
                        {
                            "type": "image_ref",
                            "name": "delta_skill.png",
                            "media_type": "image/png",
                            "text": "[image: delta_skill.png]",
                            "url": "https://example.com/beta_skill.png",
                        },
                        {
                            "type": "media_part",
                            "mime_type": "application/gamma_skill",
                            "data": "alpha_skill_bytes",
                            "uri": "gs://bucket/delta_skill",
                        },
                        {
                            "type": "document",
                            "source": {
                                "type": "url",
                                "url": "https://example.com/alpha_skill.pdf",
                            },
                        },
                    ],
                },
            ),
            (
                None,
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_alpha_skill",
                            "type": "function",
                            "function": {
                                "name": "tool_skill_run",
                                "arguments": '{"ignored": "beta_skill"}',
                            },
                        }
                    ],
                },
            ),
            (
                None,
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_gamma_skill",
                            "content": [
                                {"type": "text", "text": "Checked result_keep_skill"},
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": "image/png",
                                        "data": "delta_skill",
                                    },
                                },
                            ],
                        }
                    ],
                },
            ),
        ]
    )
    incoming = [
        MediaPart.from_bytes(
            b"alpha_skill", "image/beta_skill", filename="gamma_skill.png"
        ),
        {"type": "text", "text": "unrelated incoming text"},
    ]
    _prune_compacted_skills([kit], SimpleNamespace(pk=1), engine, 10, incoming)
    assert set(kit.loaded) == {"tool_skill", "text_keep_skill", "result_keep_skill"}


@pytest.mark.django_db(transaction=True)
async def test_bot_compaction_prunes_idle_skill_and_its_context_sources(monkeypatch):
    user = await User.objects.acreate(username="prune-user", email="prune@example.com")
    definition = BotDefinition(
        name="prune_bot",
        description="Test bot",
        instructions="Base instructions.",
        engine_type="claude",
        engine_config={"model": "claude-test"},
        chats={"main": ChatDefinition("main")},
        unload_after_turns=8,
        orchestration=False,
        use_default_skills=False,
    )
    bot = Bot(definition)
    bot.skill_defs = [
        *bot.skill_defs,
        SkillDef(
            "secret_skill",
            "Secret skill",
            toolkits=lambda ctx: [
                FunctionToolkit(
                    [BotTool("secret_action", "Secret action", lambda: "ok", {}, [])]
                )
            ],
            context=lambda ctx, msg: [
                TextContextSource("Secret Skill Context", "SECRET_SKILL_MARKER")
            ],
        ),
    ]
    session = await bot.main_session(user)
    session.compaction_mode = "context_size"
    session.compaction_config = {"compact_at_tokens": 120, "keep_tokens": 10}
    session.metadata = {**(session.metadata or {}), STATE_KEY: {"secret_skill": 0}}
    await session.asave(
        update_fields=["compaction_mode", "compaction_config", "metadata"]
    )
    # Record an earlier completed turn so self.turn (1) > last (0).
    await StructuredCall.objects.acreate(
        user=user,
        session=session,
        kind="chat_reply",
        status=StructuredCallStatus.COMPLETED,
    )

    # Seed enough history to trigger compaction at compact_at_tokens=120,
    # keeping only the latest message in the retained tail (without mentioning secret_skill).
    for i in range(4):
        await add_message(
            session,
            "user",
            [{"block_type": "text", "text": f"Older question {i} " + ("word " * 25)}],
        )
        await add_message(
            session,
            "assistant",
            [{"block_type": "text", "text": f"Older answer {i} " + ("word " * 25)}],
        )

    captured_systems: list[str] = []
    client = claude_engine(
        claude_tool("submit_output", {"summary": "Compacted cleanly"}),
        claude_tool("send_reply", {"type": "message", "text": "Done"}),
    )._get_client()
    orig_create = client.messages.create

    async def recording_create(**kwargs):
        system = kwargs.get("system") or ""
        if "submit_output" not in str(kwargs.get("tools") or []):
            captured_systems.append(system if isinstance(system, str) else str(system))
        return await orig_create(**kwargs)

    client.messages.create = recording_create
    monkeypatch.setattr(ClaudeAPIEngine, "_get_client", lambda self: client)

    result = await bot.ask(session, "Final unrelated question")
    assert result.call.status == StructuredCallStatus.COMPLETED
    assert await session.compactions.acount() == 1
    await session.arefresh_from_db()
    assert "secret_skill" not in (session.metadata or {}).get(STATE_KEY, {})
    assert "secret_action" not in (result.call.metadata or {}).get("tools", [])
    assert captured_systems
    assert "SECRET_SKILL_MARKER" not in captured_systems[-1]


@pytest.mark.django_db(transaction=True)
async def test_delegated_fallback_compaction_refreshes_context_and_tools(
    tmp_path, monkeypatch, settings
):
    from tests.test_agy_delegate import FICSIT_YAML
    from tests.test_agy_delegate import OWNER
    from tests.test_agy_delegate import load_bot
    from tests.test_agy_delegate import providers
    from tests.test_agy_delegate import quota
    from tests.test_delegated_agy_efficiency import sync

    cmd_path = tmp_path / "agy"
    cmd_path.write_text("#!/bin/sh\nexit 127\n")
    cmd_path.chmod(cmd_path.stat().st_mode | stat.S_IEXEC)
    settings.DJANGO_ERGO = {
        **getattr(settings, "DJANGO_ERGO", {}),
        "AGY_DELEGATE_ENABLED": True,
        "AGY_DELEGATE_COMMAND": str(cmd_path),
    }
    monkeypatch.setattr(Bot, "providers", property(lambda self: providers()))

    await sync(quota)()
    yaml_text = FICSIT_YAML.replace(
        "timeout_seconds: 20",
        "timeout_seconds: 20\n      fallback: engine",
    )
    bot = load_bot(tmp_path, yaml_text)
    bot.skill_defs = [
        *bot.skill_defs,
        SkillDef(
            "secret_skill",
            "Secret skill",
            toolkits=lambda ctx: [
                FunctionToolkit(
                    [BotTool("secret_action", "Secret action", lambda: "ok", {}, [])]
                )
            ],
            context=lambda ctx, msg: [
                TextContextSource("Secret Skill Context", "FALLBACK_SKILL_MARKER")
            ],
        ),
    ]
    user = await User.objects.acreate(username=OWNER, email=OWNER)
    session = await bot.main_session(user)
    session.compaction_mode = "context_size"
    session.compaction_config = {"compact_at_tokens": 180, "keep_tokens": 20}
    session.metadata = {**(session.metadata or {}), STATE_KEY: {"secret_skill": 0}}
    await session.asave(
        update_fields=["compaction_mode", "compaction_config", "metadata"]
    )
    # Record an earlier completed turn so self.turn (1) > last (0).
    await StructuredCall.objects.acreate(
        user=user,
        session=session,
        kind="chat_reply",
        status=StructuredCallStatus.COMPLETED,
    )

    # Seed short history (< 180 tokens) so pre-turn delegated maybe_compact does
    # not trigger, while adding the current long user message pushes total >= 180
    # right before DelegatePreStartFallback runs maybe_compact on fb_engine.
    owner_author = {"kind": "django_user", "ref": str(session.user_id)}
    for i in range(2):
        await add_message(
            session,
            "user",
            [{"block_type": "text", "text": f"Short ask {i}"}],
            author=owner_author,
        )
        await add_message(
            session,
            "assistant",
            [{"block_type": "text", "text": f"Short reply {i}"}],
        )

    captured_systems: list[str] = []
    fallback_client = claude_engine(
        claude_tool("submit_output", {"summary": "Fallback compacted"}),
        claude_tool("send_reply", {"type": "message", "text": "Fallback ok"}),
    )._get_client()
    orig_create = fallback_client.messages.create

    async def recording_create(**kwargs):
        system = kwargs.get("system") or ""
        if "submit_output" not in str(kwargs.get("tools") or []):
            captured_systems.append(system if isinstance(system, str) else str(system))
        return await orig_create(**kwargs)

    fallback_client.messages.create = recording_create
    monkeypatch.setattr(ClaudeAPIEngine, "_get_client", lambda self: fallback_client)

    result = await bot.ask(session, "Unrelated final ask " + ("detail " * 80))
    assert result.call.status == StructuredCallStatus.COMPLETED
    assert result.call.metadata["delegate_skipped"]["stage"] == "pre_start"
    assert await session.compactions.acount() == 1
    await session.arefresh_from_db()
    assert "secret_skill" not in (session.metadata or {}).get(STATE_KEY, {})
    assert "secret_action" not in (result.call.metadata or {}).get("tools", [])
    assert captured_systems
    assert "FALLBACK_SKILL_MARKER" not in captured_systems[-1]
    assert not any(
        s.get("title") == "Secret Skill Context"
        for s in (result.call.metadata.get("context") or {}).get("sections", [])
    )


def test_compaction_pruning_skips_unhashable_block_type():
    from django_ergo.conversation.structured import _prune_compacted_skills

    retained = []
    kit = SimpleNamespace(prune_compacted=retained.append)
    engine = SimpleNamespace(
        history_rows=lambda session, sequence: [
            (1, {"type": ["text"], "text": "ignored"}),
            (2, {"content": "valid retained message"}),
        ]
    )
    _prune_compacted_skills([kit], SimpleNamespace(pk=1), engine, 2, "incoming")
    assert retained == ["incoming\nvalid retained message"]
