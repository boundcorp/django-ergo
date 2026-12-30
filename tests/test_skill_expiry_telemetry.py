from types import SimpleNamespace

from django_ergo.bots.skillset import SkillDef
from django_ergo.bots.skillset import SkillSet
from django_ergo.conversation.delegate import _delegate_context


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


def test_compaction_preserves_referenced_skills_and_dependencies():
    skills = [
        SkillDef("history", ""),
        SkillDef("core", "", always=True),
        SkillDef("dep", ""),
        SkillDef("keep", "", requires=["dep"]),
        SkillDef("drop", ""),
    ]
    saved = []
    kit = SkillSet(
        None,
        skills,
        turn=5,
        state={"dep": 1, "keep": 1, "drop": 1},
        unload_after_turns=30,
        save=saved.append,
    )
    kit.turn = 40
    kit.prune_compacted("Please use keep")
    assert set(kit.loaded) == {"keep", "dep"}
    assert set(saved[-1]) == {"keep", "dep"}
    assert kit.is_loaded("core")


def test_delegated_context_contains_only_safe_metrics():
    kit = SkillSet(
        None, [SkillDef("history", ""), SkillDef("lazy", "")], state={"lazy": 1}
    )
    run = SimpleNamespace(
        toolkits=[kit],
        tool_schemas=[{}, {}],
        transcript=SimpleNamespace(
            sections=[{"title": "Skills", "tokens": 3, "text": "secret"}]
        ),
    )
    context = _delegate_context(
        run, "secret prompt", "secret rules", {"largest_request_tokens": 33}
    )
    assert context == {
        "tool_count": 2,
        "active_skills": ["history", "lazy"],
        "section_tokens": {"Skills": 3},
        "prompt_chars": 25,
        "largest_request_tokens": 33,
    }
    assert "largest_request_tokens" not in _delegate_context(run, "", "", {})
    assert "secret" not in str(context)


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
        SkillDef("drop", ""),
    ]
    kit = SkillSet(
        None,
        skills,
        turn=5,
        state={"keep": 1, "incoming": 1, "drop": 1},
        unload_after_turns=30,
    )
    engine = SimpleNamespace(
        history_rows=lambda session, sequence: [
            (None, {"role": "assistant", "content": "keep"})
        ]
    )
    kit.turn = 40
    _prune_compacted_skills([kit], SimpleNamespace(pk=1), engine, 10, "incoming")
    assert set(kit.loaded) == {"keep", "incoming"}
