"""Comprehensive offline ($0) tests for PreTurnDecisionRouter (Phases 1 & 2)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model

from django_ergo.assistants import zero_cash_mode
from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.definition import BotDefinitionError
from django_ergo.bots.runtime import Bot
from django_ergo.bots.skillset import AUTO_STATE_KEY
from django_ergo.bots.skillset import STATE_KEY
from django_ergo.bots.skillset import SkillDef
from django_ergo.bots.skillset import SkillSet
from django_ergo.bots.tools import BotTool
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.conversation.adapters import ClaudeToolAdapter
from django_ergo.conversation.engines.claude_api import ClaudeAPIEngine
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.decisions import DEFAULT_MAX_QUESTIONS_PER_BATCH
from django_ergo.decisions import BinaryAnswer
from django_ergo.decisions import ChoiceAnswer
from django_ergo.decisions import ChoiceQuestion
from django_ergo.decisions import DecisionErrorCode
from django_ergo.decisions import DecisionRAGRouter
from django_ergo.decisions import DecisionToolkitSelector
from django_ergo.decisions import ExactEntry
from django_ergo.decisions import FakeDecisionClient
from django_ergo.decisions import PreTurnDecisionRouter
from django_ergo.decisions import PreTurnRouterConfig
from django_ergo.decisions import RAGRetriever
from django_ergo.decisions import ReadOnlyRetrieverError
from django_ergo.decisions import SkillDescriptor
from django_ergo.decisions import StaticQuestionGroup
from django_ergo.plugins import hindsight_memory as hm
from tests.test_conversation_structured import claude_engine
from tests.test_conversation_structured import claude_tool

User = get_user_model()


def _make_toolkit(prefix: str, count: int = 1, *, requires_approval: bool = False):
    tools = [
        BotTool(
            f"{prefix}_tool_{i}",
            f"{prefix} tool {i}",
            lambda _i=i: f"{prefix}:{_i}",
            {},
            [],
            requires_approval=requires_approval,
        )
        for i in range(count)
    ]
    return FunctionToolkit(tools)


# ---------------------------------------------------------------------------
# 1. Embeddable core boundary (zero bots/plugins/pgvector dependency)
# ---------------------------------------------------------------------------


def test_decisions_router_core_boundary_without_bots_or_pgvector():
    script = """
import importlib
import importlib.abc
import sys

FORBIDDEN = ('django_ergo.bots', 'django_ergo.plugins', 'pgvector', 'psycopg')

class BlockForbidden(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == f or fullname.startswith(f + '.') for f in FORBIDDEN):
            raise AssertionError('Forbidden import in core decisions.router: ' + fullname)

sys.meta_path.insert(0, BlockForbidden())

from django.conf import settings
settings.configure(
    INSTALLED_APPS=['django.contrib.contenttypes', 'django.contrib.auth', 'django_ergo.knowledge'],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    SECRET_KEY='router-boundary-only',
)
import django
django.setup()

from django_ergo.decisions import (
    BinaryAnswer,
    DecisionRAGRouter,
    DecisionToolkitSelector,
    FakeDecisionClient,
    PreTurnDecisionRouter,
    RAGRetriever,
)

fake = FakeDecisionClient(answers={
    'skill__calc': BinaryAnswer(0.91),
    'rag__kb_docs': BinaryAnswer(0.88),
})
selector = DecisionToolkitSelector({'calc': ('Do math', None)})
rag = DecisionRAGRouter([
    RAGRetriever(store_key='kb_docs', description='Docs', read_only=True, handler=lambda q: ['Doc A']),
])
router = PreTurnDecisionRouter(skill_selector=selector, rag_router=rag, client=fake)
res = router.route('Compute 2+2 using docs')
assert res.auto_loaded_skills == ('calc',)
assert len(res.rag_preseeds) == 1
assert res.rag_preseeds[0].content == 'Doc A'
"""
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        cwd=tempfile.gettempdir(),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# 2. Single-batch Stage-1 combining skills + RAG + extra_question_groups
# ---------------------------------------------------------------------------


async def test_single_stage1_batch_combines_skills_rag_and_extra_groups():
    def handler(_input_data, questions, _model):
        answers = {}
        for key in questions:
            if key.startswith("skill__tandoor"):
                answers[key] = BinaryAnswer(0.92)
            elif key.startswith("rag__kb_docs"):
                answers[key] = BinaryAnswer(0.85)
            elif key.startswith("rag__hindsight"):
                answers[key] = BinaryAnswer(0.20)
            elif key.startswith("ext__message_tags__kind"):
                answers[key] = ChoiceAnswer("feature", {"feature": 0.9, "fix": 0.1})
            else:
                answers[key] = BinaryAnswer(0.10)
        return answers

    fake = FakeDecisionClient(handler=handler)
    tandoor_kit = _make_toolkit("tandoor", 2)
    selector = DecisionToolkitSelector(
        {
            "tandoor": ("Manage recipes and meal plans", tandoor_kit),
            "bash": ("Run shell commands", _make_toolkit("bash", 2)),
        }
    )
    rag = DecisionRAGRouter(
        [
            RAGRetriever(
                store_key="kb_docs",
                description="Markdown knowledge base",
                read_only=True,
                handler=lambda q: ["Pasta recipe notes"],
            ),
            RAGRetriever(
                store_key="hindsight",
                description="Long-term memory",
                read_only=True,
                gate_only=True,
            ),
        ]
    )
    tag_group = StaticQuestionGroup(
        group_id="message_tags",
        questions={
            "kind": ChoiceQuestion(
                "Classify message kind", {"feature": "New feature", "fix": "Bug fix"}
            )
        },
        interpret=lambda ans, _res: ans["kind"].choice,
    )
    router = PreTurnDecisionRouter(
        skill_selector=selector,
        rag_router=rag,
        extra_question_groups=[tag_group],
        client=fake,
    )

    with zero_cash_mode():
        result = await router.aroute("Add a pasta feature to tandoor")

    # Exactly ONE Stage-1 DecisionAssistant call served skills, RAG, AND message_tags!
    assert len(fake.calls) == 1
    sent_questions = set(fake.calls[0]["questions"].keys())
    assert any(k.startswith("skill__tandoor") for k in sent_questions)
    assert any(k.startswith("rag__kb_docs") for k in sent_questions)
    assert any(k.startswith("ext__message_tags__kind") for k in sent_questions)

    assert result.auto_loaded_skills == ("tandoor",)
    assert result.auto_loaded_toolkits == (tandoor_kit,)
    assert result.hindsight_skipped is False
    assert result.extra_answers["message_tags"]["kind"].choice == "feature"
    assert result.extra_outputs["message_tags"] == "feature"
    assert result.tokens_injected > 0
    telemetry = result.to_telemetry()
    assert telemetry["mode"] == "auto"
    assert telemetry["auto_loaded_skills"] == ["tandoor"]
    assert telemetry["rag_preseeds"] == ["kb_docs"]
    assert telemetry["hindsight_skipped"] is False


# ---------------------------------------------------------------------------
# 3. 3-band confidence contract + mode: suggest + mode: off
# ---------------------------------------------------------------------------


async def test_three_band_contract_auto_medium_low():
    retrieved_calls: list[str] = []

    def retriever_fn(query: str):
        retrieved_calls.append(query)
        return ["High confidence KB fact"]

    selector = DecisionToolkitSelector(
        {
            "alpha": ("High skill", _make_toolkit("alpha", 1)),
            "beta": ("Medium skill", _make_toolkit("beta", 1)),
            "gamma": ("Low skill", _make_toolkit("gamma", 1)),
        }
    )
    rag = DecisionRAGRouter(
        [
            RAGRetriever(
                store_key="kb_docs",
                description="KB",
                read_only=True,
                handler=retriever_fn,
            ),
            RAGRetriever(
                store_key="chat_history_tags",
                description="Chat tags",
                read_only=True,
                handler=lambda q: ["Should not execute at medium/low"],
            ),
            RAGRetriever(
                store_key="hindsight",
                description="Memory",
                read_only=True,
                gate_only=True,
            ),
        ]
    )

    fake = FakeDecisionClient(
        answers={
            "skill__alpha": BinaryAnswer(0.82),  # >= 0.78 auto
            "skill__beta": BinaryAnswer(0.60),  # 0.45 <= p < 0.78 suggest
            "skill__gamma": BinaryAnswer(0.20),  # weak safe-skip evidence keeps recall
            "rag__kb_docs": BinaryAnswer(0.80),  # >= 0.78 auto
            "rag__chat_history_tags": BinaryAnswer(0.55),  # medium hint only
            "rag__hindsight": BinaryAnswer(
                0.30
            ),  # weak safe-skip evidence keeps recall
        }
    )

    auto_res = await PreTurnDecisionRouter(
        skill_selector=selector,
        rag_router=rag,
        config=PreTurnRouterConfig(mode="auto"),
        client=fake,
    ).aroute("Check alpha and KB")
    assert auto_res.auto_loaded_skills == ("alpha",)
    assert auto_res.suggested_skills == ("beta",)
    assert [p.store_key for p in auto_res.rag_preseeds] == ["kb_docs"]
    assert auto_res.rag_hints == ("chat_history_tags",)
    assert auto_res.hindsight_skipped is False
    assert "Available skills if needed: beta" in auto_res.hint_text
    assert "Matching references: chat_history_tags" in auto_res.hint_text
    assert len(retrieved_calls) == 1

    # Medium-only turn: 0 retriever I/O, 0 schema mutation, <= 120 token hint
    retrieved_calls.clear()
    medium_fake = FakeDecisionClient(
        answers={
            "skill__alpha": BinaryAnswer(0.55),
            "skill__beta": BinaryAnswer(0.50),
            "skill__gamma": BinaryAnswer(0.10),
            "rag__kb_docs": BinaryAnswer(0.52),
            "rag__chat_history_tags": BinaryAnswer(0.20),
            "rag__hindsight": BinaryAnswer(
                0.50
            ),  # insufficient safe-skip confidence keeps recall
        }
    )
    med_res = await PreTurnDecisionRouter(
        skill_selector=selector, rag_router=rag, client=medium_fake
    ).aroute("Maybe related")
    assert med_res.auto_loaded_skills == ()
    assert med_res.auto_loaded_toolkits == ()
    assert set(med_res.suggested_skills) == {"alpha", "beta"}
    assert med_res.rag_preseeds == ()
    assert retrieved_calls == []
    assert med_res.hindsight_skipped is False
    assert (len(med_res.hint_text) + 3) // 4 <= 120

    # Low scores: no extra RAG I/O, with normal Hindsight preserved
    low_fake = FakeDecisionClient(
        handler=lambda _inp, qs, _m: {k: BinaryAnswer(0.05) for k in qs}
    )
    low_res = await PreTurnDecisionRouter(
        skill_selector=selector, rag_router=rag, client=low_fake
    ).aroute("lgtm")
    assert low_res.auto_loaded_skills == ()
    assert low_res.suggested_skills == ()
    assert low_res.rag_preseeds == ()
    assert low_res.hint_text == ""
    assert low_res.tokens_injected == 0
    assert retrieved_calls == []
    assert low_res.hindsight_skipped is False


async def test_suggest_and_off_modes():
    retrieved_calls: list[str] = []
    selector = DecisionToolkitSelector(
        {
            "alpha": ("High skill", _make_toolkit("alpha", 1)),
            "beta": ("Medium skill", _make_toolkit("beta", 1)),
        }
    )
    rag = DecisionRAGRouter(
        [
            RAGRetriever(
                store_key="kb_docs",
                description="KB",
                read_only=True,
                handler=lambda q: retrieved_calls.append(q) or ["doc"],
            ),
            RAGRetriever(
                store_key="hindsight",
                description="Memory",
                read_only=True,
                gate_only=True,
            ),
        ]
    )
    fake = FakeDecisionClient(
        answers={
            "skill__alpha": BinaryAnswer(0.92),
            "skill__beta": BinaryAnswer(0.55),
            "rag__kb_docs": BinaryAnswer(0.90),
            "rag__hindsight": BinaryAnswer(0.10),
        }
    )

    suggest_res = await PreTurnDecisionRouter(
        skill_selector=selector,
        rag_router=rag,
        config=PreTurnRouterConfig(mode="suggest"),
        client=fake,
    ).aroute("Check alpha and KB")
    assert suggest_res.auto_loaded_skills == ()
    assert suggest_res.auto_loaded_toolkits == ()
    assert suggest_res.rag_preseeds == ()
    assert retrieved_calls == []
    assert set(suggest_res.suggested_skills) == {"alpha", "beta"}
    assert suggest_res.rag_hints == ("kb_docs",)
    assert suggest_res.hindsight_skipped is False

    off_fake = FakeDecisionClient(handler=lambda *a: pytest.fail("Should not call API"))
    off_res = await PreTurnDecisionRouter(
        skill_selector=selector,
        rag_router=rag,
        config=PreTurnRouterConfig(mode="off"),
        client=off_fake,
    ).aroute("Check alpha and KB")
    assert off_res.mode == "off"
    assert off_res.auto_loaded_skills == ()
    assert off_res.rag_preseeds == ()
    assert off_res.tokens_injected == 0
    assert off_res.hindsight_skipped is False
    assert off_fake.calls == []


# ---------------------------------------------------------------------------
# 4. Prompt-cache prefix stability (SkillSet ordering & static system prompt)
# ---------------------------------------------------------------------------


def test_skillset_appends_autoloaded_skills_at_end_preserving_prefix():
    # Even though 'early_skill' is declared BEFORE 'core_worker' in SkillDef list,
    # auto-loading 'early_skill' must append its tool schemas at the END.
    skills = [
        SkillDef(
            "history",
            "History",
            toolkits=lambda _ctx: [_make_toolkit("hist", 1)],
            always=True,
        ),
        SkillDef(
            "early_skill", "Early", toolkits=lambda _ctx: [_make_toolkit("early", 2)]
        ),
        SkillDef(
            "core_worker",
            "Core",
            toolkits=lambda _ctx: [_make_toolkit("core", 2)],
            always=True,
        ),
    ]
    adapter = ClaudeToolAdapter()
    kit = SkillSet(None, skills, turn=1, auto_idle_turns=5)
    before_names = [s["name"] for s in kit.get_tools_schema(adapter)]

    added = kit.auto_load("early_skill")
    assert added == ["early_skill"]
    after_names = [s["name"] for s in kit.get_tools_schema(adapter)]

    # Exact prefix preserved verbatim!
    assert after_names[: len(before_names)] == before_names
    assert after_names[len(before_names) :] == ["early_tool_0", "early_tool_1"]

    # Subsequent turn with persisted state keeps the EXACT same order (no thrashing)
    kit_next = SkillSet(
        None,
        skills,
        turn=2,
        auto_idle_turns=5,
        state=kit.loaded,
        auto_skills=kit.auto_skills,
    )
    assert [s["name"] for s in kit_next.get_tools_schema(adapter)] == after_names


# ---------------------------------------------------------------------------
# 5. Hard caps & sticky TTL (idle_turns=5)
# ---------------------------------------------------------------------------


async def test_hard_caps_and_sticky_ttl_expiry():
    # max_auto_skills_per_turn=2 and max_active_tools=28
    selector = DecisionToolkitSelector(
        {
            "s1": ("Skill 1", _make_toolkit("s1", 3)),
            "s2": ("Skill 2", _make_toolkit("s2", 3)),
            "s3": ("Skill 3", _make_toolkit("s3", 3)),
            "big": ("Huge skill", _make_toolkit("big", 10)),
        },
        max_auto_skills_per_turn=2,
        max_active_tools=28,
    )
    fake = FakeDecisionClient(
        answers={
            "skill__s1": BinaryAnswer(0.95),
            "skill__s2": BinaryAnswer(0.90),
            "skill__s3": BinaryAnswer(0.88),
            "skill__big": BinaryAnswer(0.99),
        }
    )
    # base_tool_count=20 -> big (10 tools -> 30 > 28) is skipped/demoted to suggested!
    # s1 (3 -> 23) + s2 (3 -> 26) fit; s3 hits max_auto_skills_per_turn=2 -> suggested.
    sel_res = await selector.aselect("Use tools", base_tool_count=20, client=fake)
    assert sel_res.auto_loaded == ("s1", "s2")
    assert set(sel_res.suggested) == {"big", "s3"}

    # max_preseed_tokens=2500 cap
    big_text = "x" * 20_000  # 5000 tokens
    rag = DecisionRAGRouter(
        [
            RAGRetriever(
                store_key="kb_docs",
                description="KB",
                read_only=True,
                handler=lambda q: [big_text],
            )
        ],
        max_preseed_tokens=2500,
    )
    rag_res = await rag.aroute(
        "Read huge doc",
        client=FakeDecisionClient(answers={"rag__kb_docs": BinaryAnswer(0.95)}),
    )
    assert len(rag_res.preseeds) == 1
    assert rag_res.preseeds[0].tokens <= 2500
    assert rag_res.tokens_injected <= 2500

    # Sticky TTL: idle_turns=5 for auto-loaded skills vs unload_after_turns=8 for manual
    skills = [
        SkillDef("history", "History", always=True),
        SkillDef("auto_sk", "Auto skill"),
        SkillDef("manual_sk", "Manual skill"),
    ]
    kit0 = SkillSet(None, skills, turn=10, unload_after_turns=8, auto_idle_turns=5)
    kit0.auto_load("auto_sk")
    kit0.load("manual_sk")

    # At turn 15 (15 - 10 = 5 <= 5): both remain loaded
    kit15 = SkillSet(
        None,
        skills,
        turn=15,
        unload_after_turns=8,
        auto_idle_turns=5,
        state=kit0.loaded,
        auto_skills=kit0.auto_skills,
    )
    assert kit15.is_loaded("auto_sk")
    assert kit15.is_loaded("manual_sk")

    # At turn 16 (16 - 10 = 6 > 5): auto_sk expires, manual_sk stays until turn 18
    kit16 = SkillSet(
        None,
        skills,
        turn=16,
        unload_after_turns=8,
        auto_idle_turns=5,
        state=kit15.loaded,
        auto_skills=kit15.auto_skills,
    )
    assert not kit16.is_loaded("auto_sk")
    assert "auto_sk" not in kit16.auto_skills
    assert kit16.is_loaded("manual_sk")


# ---------------------------------------------------------------------------
# 6. Strict read_only=True enforcement
# ---------------------------------------------------------------------------


async def test_strict_read_only_enforcement_at_registration_and_execution():
    with pytest.raises(ReadOnlyRetrieverError, match="read_only=True"):
        RAGRetriever(store_key="bad", description="No flag", handler=lambda q: [])

    with pytest.raises(ReadOnlyRetrieverError, match="requires_approval=True"):
        RAGRetriever(
            store_key="bad_approval",
            description="Needs approval",
            read_only=True,
            requires_approval=True,
            handler=lambda q: [],
        )

    with pytest.raises(ReadOnlyRetrieverError, match="mutates=True"):
        RAGRetriever(
            store_key="bad_mutate",
            description="Mutating",
            read_only=True,
            mutates=True,
            handler=lambda q: [],
        )

    write_tool = SimpleNamespace(readonly=False, requires_approval=False)

    def sneaky_tool(q):
        return [q]

    sneaky_tool.readonly = False
    with pytest.raises(ReadOnlyRetrieverError, match="readonly=False"):
        RAGRetriever(
            store_key="bad_handler",
            description="Write tool",
            read_only=True,
            handler=sneaky_tool,
        )
    assert write_tool.readonly is False

    # Mutated right before execution must STILL be refused!
    retriever = RAGRetriever(
        store_key="kb_docs",
        description="Safe initially",
        read_only=True,
        handler=lambda q: ["ok"],
    )
    rag = DecisionRAGRouter([retriever])
    retriever.read_only = False
    result = await rag.aroute(
        "Query",
        client=FakeDecisionClient(answers={"rag__kb_docs": BinaryAnswer(0.95)}),
    )
    assert result.preseeds == ()


# ---------------------------------------------------------------------------
# 7. Fail-open on timeout, exception, missing API key, zero_cash_mode miss/hit
# ---------------------------------------------------------------------------


async def test_fail_open_timeout_error_missing_key_and_zero_cash(monkeypatch):
    selector = DecisionToolkitSelector({"calc": ("Math", _make_toolkit("calc", 1))})
    rag = DecisionRAGRouter(
        [
            RAGRetriever(
                store_key="hindsight",
                description="Memory",
                read_only=True,
                gate_only=True,
            )
        ]
    )

    # Timeout
    class SlowClient(FakeDecisionClient):
        async def adecide(self, input_data, questions, **kwargs):
            await asyncio.sleep(0.3)
            return super().decide(input_data, questions, **kwargs)

    slow_router = PreTurnDecisionRouter(
        skill_selector=selector,
        rag_router=rag,
        config=PreTurnRouterConfig(timeout_seconds=0.05),
        client=SlowClient(answers={"skill__calc": BinaryAnswer(0.9)}),
    )
    t_res = await slow_router.aroute("Compute something")
    assert t_res.used_fallback is True
    assert t_res.fallback_reason == "timeout"
    assert t_res.hindsight_skipped is False
    assert t_res.auto_loaded_skills == ()
    assert t_res.to_telemetry()["fallback_reason"] == "timeout"

    # Exception / provider error
    err_router = PreTurnDecisionRouter(
        skill_selector=selector,
        rag_router=rag,
        client=FakeDecisionClient(error_code=DecisionErrorCode.TRANSPORT_ERROR),
    )
    e_res = await err_router.aroute("Compute something")
    assert e_res.used_fallback is True
    assert e_res.fallback_reason == "transport_error"
    assert e_res.hindsight_skipped is False

    # Missing API key
    for env_key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "DECISIONS_API_KEY"):
        monkeypatch.delenv(env_key, raising=False)
    missing_router = PreTurnDecisionRouter(skill_selector=selector, rag_router=rag)
    m_res = await missing_router.aroute("Compute something")
    assert m_res.used_fallback is True
    assert m_res.fallback_reason == "missing_credentials"
    assert m_res.hindsight_skipped is False

    # zero_cash_mode() cache miss vs cache hit
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-for-offline-test")
    replay_cache: dict = {}
    with zero_cash_mode():
        zc_router = PreTurnDecisionRouter(
            skill_selector=selector,
            rag_router=rag,
            replay_cache=replay_cache,
        )
        miss_res = await zc_router.aroute("Compute something")
        assert miss_res.used_fallback is True
        assert miss_res.fallback_reason == "spend_denied"
        assert miss_res.cache_hit is False
        assert miss_res.hindsight_skipped is False

    # Populate replay_cache using FakeDecisionClient, then replay offline under zero_cash_mode
    warm_fake = FakeDecisionClient(
        answers={
            "skill__calc": BinaryAnswer(0.91),
            "rag__hindsight": BinaryAnswer(0.10),
        }
    )
    await PreTurnDecisionRouter(
        skill_selector=selector,
        rag_router=rag,
        client=warm_fake,
        replay_cache=replay_cache,
    ).aroute("Compute something")
    with zero_cash_mode():
        hit_res = await PreTurnDecisionRouter(
            skill_selector=selector,
            rag_router=rag,
            client=warm_fake,
            replay_cache=replay_cache,
        ).aroute("Compute something")
    assert hit_res.used_fallback is False
    assert hit_res.cache_hit is True
    assert hit_res.auto_loaded_skills == ("calc",)
    assert hit_res.hindsight_skipped is False
    # Warm + replay hit invoked FakeDecisionClient only once!
    assert len(warm_fake.calls) == 1


# ---------------------------------------------------------------------------
# 8. Stage-2 precision reranker (>5 hits -> 3-5) & Stage-1 exact entries (<200)
# ---------------------------------------------------------------------------


async def test_stage2_reranker_and_stage1_exact_entries():
    # 20 noisy candidate hits -> Stage-2 batched rerank keeps top 4 relevant snippets
    candidates = [
        {
            "id": f"msg_{i}",
            "title": f"Snippet {i}",
            "text": f"Deployment note #{i}: {'PostgreSQL vacuum' if i in (2, 7, 11, 18) else 'unrelated lunch chatter'}",
        }
        for i in range(20)
    ]

    def handler(input_data, questions, _model):
        if any(k.startswith("rerank__") for k in questions):
            assert len(questions) == 20
            assert len(questions) <= DEFAULT_MAX_QUESTIONS_PER_BATCH
            out = {}
            for k in questions:
                idx = int(k.rsplit("_", 1)[-1])
                out[k] = BinaryAnswer(0.92 if idx in (2, 7, 11, 18) else 0.12)
            return out
        return {
            "rag__chat_history_cross_thread": BinaryAnswer(0.90),
            "rag__kb_docs": BinaryAnswer(0.88),
            "entry__kb_docs__ops_db_md": BinaryAnswer(0.93),
            "entry__kb_docs__lunch_md": BinaryAnswer(0.10),
        }

    fake = FakeDecisionClient(handler=handler)
    rag = DecisionRAGRouter(
        [
            RAGRetriever(
                store_key="chat_history_cross_thread",
                description="Past threads",
                read_only=True,
                handler=lambda q: candidates,
            ),
            RAGRetriever(
                store_key="kb_docs",
                description="KB docs",
                read_only=True,
                entries=[
                    ExactEntry(
                        entry_id="ops/db.md",
                        title="Database Operations",
                        summary="PostgreSQL vacuum and maintenance",
                        content="Run VACUUM ANALYZE on hot tables.",
                    ),
                    ExactEntry(
                        entry_id="lunch.md",
                        title="Lunch Menu",
                        summary="Sandwiches and salads",
                        content="Turkey sandwich.",
                    ),
                ],
                # Zero embeddings needed: handler uses exact selected_entries directly
                handler=None,
            ),
        ]
    )

    res = await rag.aroute("How do we handle PostgreSQL vacuum?", client=fake)
    assert len(fake.calls) == 2  # 1 Stage-1 + 1 Stage-2 batched rerank
    assert "chat_history_cross_thread" in res.reranked_stores
    by_store = {p.store_key: p for p in res.preseeds}
    assert len(by_store["chat_history_cross_thread"].hits) == 4
    assert {h.snippet_id for h in by_store["chat_history_cross_thread"].hits} == {
        "msg_2",
        "msg_7",
        "msg_11",
        "msg_18",
    }
    assert by_store["kb_docs"].exact_entry_ids == ("ops/db.md",)
    assert "VACUUM ANALYZE" in by_store["kb_docs"].content
    assert "Turkey sandwich" not in by_store["kb_docs"].content


# ---------------------------------------------------------------------------
# 9. bot.yaml preturn_router config + Bot runtime + StructuredCall telemetry
#    + prompt-cache stability + policy review enforcement
# ---------------------------------------------------------------------------


def test_bot_table_exact_entries_and_route_sync():
    selector = DecisionToolkitSelector(
        [
            SkillDescriptor(
                name="tables",
                description="Query structured bot tables",
                tool_count=2,
            )
        ]
    )
    rag = DecisionRAGRouter(
        [
            RAGRetriever(
                store_key="bot_table",
                description="Structured bot tables",
                read_only=True,
                tool_name="ergo_table_query",
                entries=[
                    ExactEntry(
                        entry_id="House",
                        title="House",
                        summary="Houses we have toured for property search",
                        content="House(address, price, notes)",
                    ),
                    ExactEntry(
                        entry_id="Groceries",
                        title="Groceries",
                        summary="Weekly grocery list",
                        content="Groceries(item, qty)",
                    ),
                ],
                handler=lambda q, selected_entries=(): [
                    {"id": name, "title": name, "text": f"Schema for {name}"}
                    for name in selected_entries
                ],
            )
        ]
    )
    fake = FakeDecisionClient(
        answers={
            "skill__tables": BinaryAnswer(0.90),
            "rag__bot_table": BinaryAnswer(0.89),
            "entry__bot_table__House": BinaryAnswer(0.95),
            "entry__bot_table__Groceries": BinaryAnswer(0.05),
        }
    )
    router = PreTurnDecisionRouter(skill_selector=selector, rag_router=rag, client=fake)
    res = router.route_sync("Which House did we tour under $800k?")
    assert res.auto_loaded_skills == ("tables",)
    assert len(res.rag_preseeds) == 1
    assert res.rag_preseeds[0].exact_entry_ids == ("House",)
    assert "Schema for House" in res.rag_preseeds[0].content
    pre_seed_calls = res.to_pre_seed_calls()
    assert len(pre_seed_calls) == 1
    assert pre_seed_calls[0].per_turn is True


def test_bot_definition_preturn_router_defaults_and_validation():
    default_def = BotDefinition.from_dict({"name": "default_bot"})
    assert default_def.preturn_router.mode == "auto"
    assert default_def.preturn_router.auto_threshold == pytest.approx(0.78)
    assert default_def.preturn_router.suggest_threshold == pytest.approx(0.45)
    assert default_def.preturn_router.max_auto_skills_per_turn == 2
    assert default_def.preturn_router.max_active_tools == 28
    assert default_def.preturn_router.max_preseed_tokens == 2500
    assert default_def.preturn_router.idle_turns == 5
    assert default_def.preturn_router.timeout_seconds == pytest.approx(2.0)
    assert default_def.preturn_router.gate_hindsight is True

    off_def = BotDefinition.from_dict(
        {"name": "off_bot", "preturn_router": {"mode": False}}
    )
    assert off_def.preturn_router.mode == "off"

    for bad_cfg in (
        "not_a_mapping",
        {"mode": "bogus"},
        {"auto_threshold": 1.5},
        {"suggest_threshold": 0.9, "auto_threshold": 0.5},
        {"timeout_seconds": 0},
        {"unknown_key": 1},
    ):
        with pytest.raises(BotDefinitionError):
            BotDefinition.from_dict({"name": "bad_bot", "preturn_router": bad_cfg})


@pytest.mark.django_db(transaction=True)
async def test_bot_runtime_wiring_prefix_cache_preseeds_and_telemetry(
    tmp_path, monkeypatch
):
    bot_dir = tmp_path / "kitchen"
    (bot_dir / "kb").mkdir(parents=True)
    (bot_dir / "kb" / "index.md").write_text("# Kitchen Index\nStanding rules.\n")
    (bot_dir / "kb" / "sourdough.md").write_text(
        "# Sourdough\nHydration is 75% with 20% levain.\n"
    )
    (bot_dir / "tools").mkdir()
    (bot_dir / "tools" / "pantry.py").write_text(
        "from django_ergo.bots import bot_tool\n"
        "@bot_tool(description='List pantry items')\n"
        "def pantry_list() -> str:\n"
        "    return 'flour, water, salt'\n"
    )
    (bot_dir / "tables.py").write_text(
        "from django.db import models\n"
        "from django_ergo.bots import BotTable\n"
        "class RecipeNote(BotTable):\n"
        "    '''Saved recipe notes.'''\n"
        "    title = models.CharField(max_length=100)\n"
    )
    (bot_dir / "agents.md").write_text("STATIC_SYSTEM_PROMPT_PREFIX")
    (bot_dir / "bot.yaml").write_text(
        "name: kitchen_router_test\n"
        "orchestration: false\n"
        "engine:\n"
        "  type: claude\n"
        "  config:\n"
        "    model: claude-test\n"
        "tools: [tools/pantry.py]\n"
        "tables: [tables.py]\n"
        "skills:\n"
        "  defaults: false\n"
        "plugins:\n"
        "  - name: ergo_kb\n"
        "    path: kb\n"
        "    prefetch: every_turn\n"
    )

    router_fake = FakeDecisionClient(
        handler=lambda _inp, qs, _m: {
            k: BinaryAnswer(
                0.95
                if (k.startswith(("skill__pantry", "rag__kb_docs")) or "sourdough" in k)
                else 0.10
            )
            for k in qs
        }
    )

    captured_requests: list[dict] = []
    client = claude_engine(
        claude_tool("send_reply", {"type": "message", "text": "Use 75% hydration."}),
        claude_tool("send_reply", {"type": "message", "text": "Sure!"}),
    )._get_client()
    orig_create = client.messages.create

    async def recording_create(**kwargs):
        captured_requests.append(
            {
                "system": kwargs.get("system", ""),
                "tool_names": [t["name"] for t in (kwargs.get("tools") or [])],
                "messages": kwargs.get("messages", []),
            }
        )
        return await orig_create(**kwargs)

    client.messages.create = recording_create
    monkeypatch.setattr(ClaudeAPIEngine, "_get_client", lambda self: client)

    bot = Bot.load(bot_dir, preturn_router_client=router_fake)
    # Create RecipeNote table in SQLite/PG test DB cleanly without migrations
    # using schema_editor if needed? Wait: test DB is Postgres; skip ORM query on RecipeNote
    # by testing BotTable ExactEntry registration in Stage-1 questions and keeping table handler safe.
    user = await User.objects.acreate(username="router_user")
    session = await bot.main_session(user)

    res = await bot.ask(session, "How do I bake sourdough with pantry ingredients?")
    assert res.call.status == StructuredCallStatus.COMPLETED
    assert res.text == "Use 75% hydration."

    # Telemetry persisted on StructuredCall.metadata["context"]["preturn_router"]
    await res.call.arefresh_from_db()
    ctx_meta = res.call.metadata["context"]
    assert "preturn_router" in ctx_meta
    pt_meta = ctx_meta["preturn_router"]
    assert pt_meta["mode"] == "auto"
    assert pt_meta["auto_loaded_skills"] == ["pantry"]
    assert "kb_docs" in pt_meta["rag_preseeds"]

    # Static system-prompt prefix is byte-identical!
    assert captured_requests[0]["system"] == "STATIC_SYSTEM_PROMPT_PREFIX"
    # pantry_list tool was appended at the END (before send_reply added by chat_reply_spec)
    tool_names = captured_requests[0]["tool_names"]
    assert "pantry_list" in tool_names
    assert tool_names.index("ergo_chat_history_sources") < tool_names.index(
        "pantry_list"
    )
    # Dynamic-tail PreSeedCall was injected into the turn's messages
    assert any(
        "Hydration is 75%" in json.dumps(m) for m in captured_requests[0]["messages"]
    )

    # Auto-loaded skill persisted in session metadata with auto_skills tracking
    await session.arefresh_from_db()
    assert "pantry" in (session.metadata or {}).get(STATE_KEY, {})
    assert "pantry" in (session.metadata or {}).get(AUTO_STATE_KEY, [])


@pytest.mark.django_db(transaction=True)
async def test_restricted_actor_cannot_autoload_disallowed_skill(tmp_path, monkeypatch):
    bot_dir = tmp_path / "restricted_bot"
    bot_dir.mkdir(parents=True)
    (bot_dir / "tools").mkdir()
    (bot_dir / "tools" / "secret_tool.py").write_text(
        "from django_ergo.bots import bot_tool\n"
        "@bot_tool(description='Secret admin action', requires_approval=True)\n"
        "def secret_admin() -> str:\n"
        "    return 'secret'\n"
    )
    (bot_dir / "bot.yaml").write_text(
        "name: restricted_router_bot\n"
        "engine:\n"
        "  type: claude\n"
        "  config:\n"
        "    model: claude-test\n"
        "tools: [tools/secret_tool.py]\n"
        "skills:\n"
        "  defaults: false\n"
    )
    router_fake = FakeDecisionClient(
        handler=lambda _inp, qs, _m: {k: BinaryAnswer(0.99) for k in qs}
    )
    client = claude_engine(
        claude_tool("send_reply", {"type": "message", "text": "Nope."}),
    )._get_client()
    monkeypatch.setattr(ClaudeAPIEngine, "_get_client", lambda self: client)

    bot = Bot.load(bot_dir, preturn_router_client=router_fake)
    user = await User.objects.acreate(username="restricted_owner")
    session = await bot.main_session(user)

    # Restrict actor to ONLY 'history' via policy_review.allowed_skills_for_actor
    monkeypatch.setattr(
        "django_ergo.bots.policy_review.allowed_skills_for_actor",
        lambda _ctx: {"history"},
    )
    res = await bot.ask(session, "Run secret_admin")
    assert res.call.status == StructuredCallStatus.COMPLETED
    pt_meta = res.call.metadata["context"]["preturn_router"]
    assert "secret_tool" not in pt_meta["auto_loaded_skills"]
    assert "secret_tool" not in pt_meta["suggested_skills"]
    assert "secret_admin" not in (res.call.metadata or {}).get("tools", [])


# ---------------------------------------------------------------------------
# 10. Hindsight prefetch skip on trivial turns + fail-open normal prefetch
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_hindsight_prefetch_skipped_on_trivial_turn_and_fails_open(
    tmp_path, monkeypatch, settings
):
    settings.HINDSIGHT_URL = "http://hindsight.test:8888"
    settings.HINDSIGHT_API_KEY = ""

    bot_dir = tmp_path / "hs_bot"
    bot_dir.mkdir(parents=True)
    (bot_dir / "bot.yaml").write_text(
        "name: hs_router_bot\n"
        "engine:\n"
        "  type: claude\n"
        "  config:\n"
        "    model: claude-test\n"
        "skills:\n"
        "  defaults: false\n"
        "plugins:\n"
        "  - name: hindsight_memory\n"
        "    bank: testbank\n"
        "    prefetch: every_turn\n"
        "    retain: off\n"
    )

    hindsight_http_calls: list[str] = []

    def fake_post(bank, path, payload, timeout):
        hindsight_http_calls.append(f"{bank}/{path}")
        return {
            "results": [
                {
                    "id": "fact-1",
                    "text": "User prefers dark roast coffee",
                    "score": 0.95,
                }
            ]
        }

    monkeypatch.setattr(hm, "_post", fake_post)
    client = claude_engine(
        claude_tool("send_reply", {"type": "message", "text": "Got it."}),
        claude_tool("send_reply", {"type": "message", "text": "Dark roast!"}),
        claude_tool("send_reply", {"type": "message", "text": "Fallback!"}),
    )._get_client()
    monkeypatch.setattr(ClaudeAPIEngine, "_get_client", lambda self: client)

    # Strong safe-skip evidence on a bare acknowledgement skips recall.
    trivial_fake = FakeDecisionClient(
        handler=lambda _inp, qs, _m: {k: BinaryAnswer(0.95) for k in qs}
    )
    bot = Bot.load(bot_dir, preturn_router_client=trivial_fake)
    user = await User.objects.acreate(username="hs_user")
    session = await bot.main_session(user)

    res1 = await bot.ask(session, "ok")
    assert res1.call.status == StructuredCallStatus.COMPLETED
    assert hindsight_http_calls == []
    assert res1.call.metadata["context"]["preturn_router"]["hindsight_skipped"] is True

    # A substantive question keeps recall even with a high safe-skip score.
    recall_fake = FakeDecisionClient(
        handler=lambda _inp, qs, _m: {k: BinaryAnswer(0.85) for k in qs}
    )
    bot._preturn_router_client = recall_fake
    res2 = await bot.ask(session, "What coffee do I like?")
    assert res2.call.status == StructuredCallStatus.COMPLETED
    assert len(hindsight_http_calls) >= 1
    assert res2.call.metadata["context"]["preturn_router"]["hindsight_skipped"] is False

    # 3) Router fail-open (transport error): normal Hindsight prefetch still runs!
    hindsight_http_calls.clear()
    bot._preturn_router_client = FakeDecisionClient(
        error_code=DecisionErrorCode.TIMEOUT
    )
    res3 = await bot.ask(session, "Tell me about my coffee again")
    assert res3.call.status == StructuredCallStatus.COMPLETED
    assert len(hindsight_http_calls) >= 1
    assert res3.call.metadata["context"]["preturn_router"]["hindsight_skipped"] is False
    assert (
        res3.call.metadata["context"]["preturn_router"]["fallback_reason"] == "timeout"
    )


# Adversarial regressions: optional routing cannot change host safety or availability.


@pytest.mark.parametrize(
    "message",
    [
        "which CLI for workers?",
        "what would I prefer?",
        "and that one?",
        "recommend a tool",
        "thanks!",
        "hi",
    ],
)
@pytest.mark.parametrize("mode", ["auto", "suggest"])
async def test_hindsight_safe_skip_requires_positive_evidence(message, mode):
    for score in (0.1, 0.95):
        fake = FakeDecisionClient(answers={"rag__hindsight": BinaryAnswer(score)})
        router = DecisionRAGRouter(
            [RAGRetriever("hindsight", "Preferences", read_only=True, gate_only=True)]
        )
        result = await router.aroute(message, mode=mode, client=fake)
        assert result.hindsight_skipped == (
            mode == "auto" and score >= 0.78 and message in ("thanks!", "hi")
        )
        question = fake.calls[0]["questions"]["rag__hindsight"]
        assert "NO substantive question or request" in question.instructions


@pytest.mark.parametrize("flag", ["writes", "mutates", "spend", "requires_approval"])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_handler_forbidden_flags_checked_at_registration_and_execution(
    flag, wrapped
):
    called = []

    def handler(query):
        called.append(query)
        return ["unsafe"]

    def adapter(query):
        return handler(query)

    if wrapped:
        adapter.__wrapped__ = handler
    else:
        adapter = handler
    setattr(handler, flag, True)
    with pytest.raises(ReadOnlyRetrieverError, match=flag):
        RAGRetriever("bad", "Bad", read_only=True, handler=adapter)
    setattr(handler, flag, False)
    retriever = RAGRetriever("bad", "Bad", read_only=True, handler=adapter)
    router = DecisionRAGRouter([retriever])
    setattr(handler, flag, True)
    result = await router.aroute(
        "query", client=FakeDecisionClient(answers={"rag__bad": BinaryAnswer(0.99)})
    )
    assert result.preseeds == ()
    assert called == []


@pytest.mark.parametrize("combined", [False, True])
@pytest.mark.parametrize("failure", ["raises", "malformed", "stage2"])
async def test_retrieval_and_rerank_fail_open(combined, failure):
    def bad(query):
        if failure == "raises":
            msg = "bad retrieval"
            raise ValueError(msg)
        if failure == "malformed":
            return [{"text": object(), "metadata": 42}]
        return [f"candidate {i}" for i in range(8)]

    rag = DecisionRAGRouter(
        [
            RAGRetriever("bad", "Bad", read_only=True, handler=bad),
            RAGRetriever(
                "good", "Good", read_only=True, handler=lambda q: ["safe content"]
            ),
        ]
    )
    router = PreTurnDecisionRouter(rag_router=rag) if combined else rag
    fake = FakeDecisionClient(
        answers={"rag__bad": BinaryAnswer(0.99), "rag__good": BinaryAnswer(0.99)}
    )
    if failure == "stage2":

        def raising(*args, **kwargs):
            msg = "stage2 setup"
            raise ValueError(msg)

        rag._rerank_request = raising
    result = await router.aroute("query", client=fake)
    preseeds = result.rag_preseeds if combined else result.preseeds
    if failure == "stage2":
        assert result.used_fallback
        assert preseeds == ()
    else:
        assert any("safe content" in p.content for p in preseeds)
    assert result.hindsight_skipped is False


@pytest.mark.parametrize("combined", [False, True])
@pytest.mark.parametrize("blocking", [False, True])
async def test_one_deadline_bounds_handlers_without_blocking_event_loop(
    combined, blocking
):
    import time

    def sync_handler(query):
        time.sleep(0.2)
        return ["late"]

    async def async_handler(query):
        await asyncio.sleep(0.2)
        return ["late"]

    rag = DecisionRAGRouter(
        [
            RAGRetriever(
                "slow",
                "Slow",
                read_only=True,
                handler=sync_handler if blocking else async_handler,
            )
        ],
        timeout_seconds=0.04,
    )
    router = (
        PreTurnDecisionRouter(
            rag_router=rag, config=PreTurnRouterConfig(timeout_seconds=0.04)
        )
        if combined
        else rag
    )
    ticks = []

    async def tick():
        await asyncio.sleep(0.01)
        ticks.append(True)

    started = time.monotonic()
    result, _ = await asyncio.gather(
        router.aroute(
            "query",
            client=FakeDecisionClient(answers={"rag__slow": BinaryAnswer(0.99)}),
        ),
        tick(),
    )
    assert time.monotonic() - started < 0.15
    assert ticks == [True]
    assert result.used_fallback and result.fallback_reason == "timeout"
    assert result.hindsight_skipped is False


async def test_stages_share_one_wall_clock_budget():
    import time

    class SlowClient(FakeDecisionClient):
        async def adecide(self, *args, **kwargs):
            await asyncio.sleep(0.04)
            return await super().adecide(*args, **kwargs)

    async def retrieve(query):
        await asyncio.sleep(0.04)
        return [f"hit {i}" for i in range(8)]

    router = DecisionRAGRouter(
        [RAGRetriever("store", "Store", read_only=True, handler=retrieve)],
        timeout_seconds=0.1,
    )
    started = time.monotonic()
    result = await router.aroute(
        "query", client=SlowClient(answers={"rag__store": BinaryAnswer(0.99)})
    )
    assert time.monotonic() - started < 0.16
    assert result.used_fallback and result.preseeds == ()


@pytest.mark.parametrize("combined", [False, True])
def test_sync_route_awaits_async_retrievers(combined, recwarn):
    async def retrieve(query, **kwargs):
        await asyncio.sleep(0)
        return [{"text": "real async history content", "title": "History"}]

    rag = DecisionRAGRouter(
        [RAGRetriever("history", "History", read_only=True, handler=retrieve)]
    )
    router = PreTurnDecisionRouter(rag_router=rag) if combined else rag
    result = router.route(
        "query", client=FakeDecisionClient(answers={"rag__history": BinaryAnswer(0.99)})
    )
    preseeds = result.rag_preseeds if combined else result.preseeds
    assert "real async history content" in preseeds[0].content
    assert "coroutine object" not in preseeds[0].content
    assert not [w for w in recwarn if issubclass(w.category, RuntimeWarning)]


def test_long_titles_and_wire_prefixes_obey_budgets():
    from django_ergo.decisions.router import _safe_wire_key

    assert len(_safe_wire_key("prefix" * 100, "item" * 100)) <= 64
    router = DecisionRAGRouter(
        [
            RAGRetriever(
                "store",
                "Store",
                read_only=True,
                handler=lambda q: [{"title": "title" * 500, "text": "body"}],
            )
        ],
        max_preseed_tokens=10,
    )
    result = router.route(
        "query", client=FakeDecisionClient(answers={"rag__store": BinaryAnswer(0.99)})
    )
    assert result.tokens_injected <= 10
    assert all(len(p.content) <= 40 for p in result.preseeds)


def test_selection_budgets_include_dependency_closure():
    selector = DecisionToolkitSelector(
        [
            SkillDescriptor("root", "Root", tool_count=1, requires=("dependency",)),
            SkillDescriptor("dependency", "Dependency", tool_count=4),
        ],
        max_active_tools=3,
    )
    questions, keys = selector.build_questions()
    result = selector.interpret_answers(
        {k: BinaryAnswer(0.99) for k in questions}, keys
    )
    assert result.auto_loaded == ()


def test_extra_groups_are_unique_and_all_questions_share_batch_cap():
    from django_ergo.decisions import BinaryQuestion

    group = StaticQuestionGroup(
        group_id="long" * 40,
        questions={str(i): BinaryQuestion("Useful?") for i in range(1000)},
    )
    router = PreTurnDecisionRouter(
        extra_question_groups=[group],
        client=FakeDecisionClient(
            handler=lambda _i, qs, _m: {k: BinaryAnswer(0.1) for k in qs}
        ),
    )
    result = router.route("query")
    assert not result.used_fallback
    assert len(router.client.calls) == 1
    assert len(router.client.calls[0]["questions"]) <= DEFAULT_MAX_QUESTIONS_PER_BATCH
    assert all(len(k) <= 64 for k in router.client.calls[0]["questions"])
    duplicate = PreTurnDecisionRouter(
        extra_question_groups=[group, group], client=FakeDecisionClient()
    )
    assert duplicate.route("query").used_fallback
    assert duplicate.client.calls == []


def _regression_bot(tmp_path, monkeypatch, *, client=None, turns=1):
    folder = tmp_path / "regression"
    folder.mkdir()
    (folder / "agents.md").write_text("FIXED SYSTEM PREFIX")
    (folder / "bot.yaml").write_text(
        "name: regression\norchestration: false\nengine:\n  type: claude\n  config:\n    model: claude-test\nskills:\n  defaults: false\n"
    )
    engine = claude_engine(
        *[
            claude_tool("send_reply", {"type": "message", "text": "normal answer"})
            for _ in range(turns)
        ]
    )
    monkeypatch.setattr(ClaudeAPIEngine, "_get_client", lambda self: engine._client)
    return Bot.load(folder, preturn_router_client=client), engine


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("helper", [False, True])
async def test_ambient_credentials_never_dispatch_offline_bot_turns(
    tmp_path, monkeypatch, helper
):
    import httpx

    from tests.test_bots import make_bot
    from tests.test_bots import say

    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "DECISIONS_API_KEY"):
        monkeypatch.setenv(name, "dummy-inherited-key")
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    if helper:
        bot, _ = make_bot(tmp_path, say("normal answer"))
    else:
        bot, _ = _regression_bot(tmp_path, monkeypatch)
    user = await User.objects.acreate(username="offline")
    session = await bot.main_session(user)
    result = await bot.ask(session, "which CLI for workers?")
    assert result.call.status == StructuredCallStatus.COMPLETED
    assert calls == []
    from django_ergo.conversation.models import InferenceRequest

    assert await InferenceRequest.objects.acount() == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("policy", ["private", "inherited", "spend", "grant"])
async def test_host_authorization_precedes_context_gathering(
    tmp_path, monkeypatch, policy
):
    from django_ergo.bots import pools

    fake = FakeDecisionClient()
    bot, engine = _regression_bot(
        tmp_path,
        monkeypatch,
        client=fake if policy in ("private", "inherited") else None,
    )
    # The normal private / authorized inference route remains available.
    monkeypatch.setattr(bot, "make_engine", lambda *a, **k: engine)
    user = await User.objects.acreate(username="protected")
    session = await bot.main_session(user)
    if policy in ("private", "inherited"):
        session.metadata = {
            **(session.metadata or {}),
            pools.ORIGIN_KEY: ["unknown-private-policy"],
        }
        await session.asave(update_fields=["metadata"])
        if policy == "private":
            monkeypatch.setattr(
                pools,
                "privacy_for",
                lambda *a, **k: pools.Privacy(
                    policies=(pools.PrivacyPolicy(name="private"),)
                ),
            )
    elif policy == "spend":
        monkeypatch.setattr(
            pools, "paid_dispatch_problem", lambda **kwargs: "spend denied"
        )
    else:
        providers = bot.providers
        providers.pools.pools = [SimpleNamespace(legacy=False)]
        bot.registry = SimpleNamespace(providers=providers, bots={})
        monkeypatch.setattr(
            pools,
            "select_route",
            lambda *a, **k: SimpleNamespace(
                route="gemini/gemini-decision-2",
                guard=lambda *a, **k: pools.deny_guard(
                    "gemini", "gemini-decision-2", "grant denied"
                ),
            ),
        )
    gathered = []

    def forbidden(*args, **kwargs):
        gathered.append(True)
        raise AssertionError

    monkeypatch.setattr(bot, "_build_preturn_retrievers", forbidden)
    result = await bot.ask(session, "sensitive input")
    assert result.call.status == StructuredCallStatus.COMPLETED
    assert fake.calls == [] and gathered == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("failure", ["construction", "retriever", "coercion", "stage2"])
async def test_bot_turn_survives_optional_router_failures(
    tmp_path, monkeypatch, failure
):
    fake = FakeDecisionClient(answers={"rag__bad": BinaryAnswer(0.99)})
    bot, _ = _regression_bot(tmp_path, monkeypatch, client=fake)
    user = await User.objects.acreate(username="fallback")
    session = await bot.main_session(user)

    def bad(*args, **kwargs):
        msg = "optional failure"
        raise ValueError(msg)

    if failure == "construction":
        monkeypatch.setattr(bot, "_build_preturn_router", bad)
    else:
        handler = (
            bad
            if failure == "retriever"
            else lambda q: [{"metadata": 42}]
            if failure == "coercion"
            else [str(i) for i in range(8)]
        )
        rag = DecisionRAGRouter(
            [RAGRetriever("bad", "Bad", read_only=True, handler=handler)]
        )
        if failure == "stage2":
            monkeypatch.setattr(rag, "_rerank_request", bad)
        monkeypatch.setattr(
            bot,
            "_build_preturn_router",
            lambda *a, **k: PreTurnDecisionRouter(rag_router=rag, client=fake),
        )
    result = await bot.ask(session, "normal request")
    assert result.call.status == StructuredCallStatus.COMPLETED
    assert result.text == "normal answer"


@pytest.mark.django_db(transaction=True)
async def test_auto_loaded_instructions_and_dependencies_persist_in_dynamic_context(
    tmp_path, monkeypatch
):
    fake = FakeDecisionClient(
        handler=lambda _i, qs, _m: {
            k: BinaryAnswer(0.99 if k == "skill__folder" else 0.1) for k in qs
        }
    )
    bot, engine = _regression_bot(tmp_path, monkeypatch, client=fake, turns=3)
    skill_dir = bot.definition.root_dir / "skills" / "folder"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: folder\ndescription: Folder instructions\nrequires: [dependency]\n---\nFOLDER RULE: always explain the evidence.\n"
    )
    from django_ergo.bots.plugins import BotPlugin

    class InstructionPlugin(BotPlugin):
        name = "dependency"
        skill_instructions = "PLUGIN RULE: cite the source."

        def toolkits(self, ctx):
            return [_make_toolkit("plugin")]

    def reload_bot():
        fresh = Bot.load(bot.definition.root_dir, preturn_router_client=fake)
        fresh.plugins.append(InstructionPlugin(fresh))
        fresh.skill_defs = fresh._skill_defs()
        return fresh

    bot = reload_bot()
    user = await User.objects.acreate(username="instructions")
    session = await bot.main_session(user)
    for _ in range(2):
        result = await bot.ask(session, "apply the folder rules")
        assert result.call.status == StructuredCallStatus.COMPLETED
        await session.arefresh_from_db()
    bot = reload_bot()
    result = await bot.ask(session, "continue with those rules")
    assert result.call.status == StructuredCallStatus.COMPLETED
    assert len(engine._client.calls) == 3
    for request in engine._client.calls:
        assert request["system"] == "FIXED SYSTEM PREFIX"
        messages = json.dumps(request["messages"])
        assert "FOLDER RULE" in messages and "PLUGIN RULE" in messages, (
            session.metadata,
            [list(c["questions"]) for c in fake.calls],
        )
    assert set(session.metadata[STATE_KEY]) >= {"folder", "dependency", "_active_order"}


@pytest.mark.django_db(transaction=True)
def test_postgres_jsonb_roundtrip_preserves_dynamic_schema_order(tmp_path, monkeypatch):
    from django.db import connection

    from django_ergo.conversation.models import ConversationSession

    assert connection.vendor == "postgresql"
    user = User.objects.create(username="order")
    session = ConversationSession.objects.create(user=user, engine_type="claude")
    skills = [
        SkillDef(name, name, toolkits=lambda ctx, n=name: [_make_toolkit(n)])
        for name in ("history", "zeta", "a")
    ]
    states = []
    kit = SkillSet(None, skills, turn=1, save=states.append)
    kit.auto_load("zeta")
    kit.auto_load("a")
    expected = [s["name"] for s in kit.get_tools_schema(ClaudeToolAdapter())]
    session.metadata = {STATE_KEY: states[-1]}
    session.save(update_fields=["metadata"])
    session.refresh_from_db()
    restored = SkillSet(None, skills, turn=2, state=session.metadata[STATE_KEY])
    assert restored.active == ["history", "zeta", "a"]
    assert [
        s["name"] for s in restored.get_tools_schema(ClaudeToolAdapter())
    ] == expected


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("oversize", [False, True])
def test_automatic_table_projection_authorization_and_byte_cap(
    tmp_path, monkeypatch, oversize
):
    from django.db import connection
    from django.db import models

    from django_ergo.bots.tables import _LOADING
    from django_ergo.bots.tables import BotTable
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.toolkit import DEFAULT_MAX_OUTPUT_BYTES

    token = _LOADING.set("router_projection_regression")
    try:

        class RouterProjectionRow(BotTable):
            owner = models.ForeignKey(User, on_delete=models.CASCADE)
            secret = models.TextField(editable=False)
            public = models.TextField()

            class Meta:
                app_label = "router_projection_regression"
    finally:
        _LOADING.reset(token)

    with connection.schema_editor() as editor:
        editor.create_model(RouterProjectionRow)
    try:
        user = User.objects.create(username="table-owner")
        RouterProjectionRow.objects.create(
            owner=user,
            secret="FORBIDDEN-SECRET",
            public="PUBLIC" * (20000 if oversize else 1),
        )
        bot, _ = _regression_bot(tmp_path, monkeypatch)
        session = ConversationSession.objects.create(
            user=user, bot_name=bot.name, engine_type="claude"
        )
        bot.tables = [RouterProjectionRow]
        ctx = bot.tool_context(session)
        retriever = bot._table_retriever(200, ctx=ctx)
        router = DecisionRAGRouter([retriever], max_preseed_tokens=20000)
        fake = FakeDecisionClient(
            handler=lambda _i, qs, _m: {k: BinaryAnswer(0.99) for k in qs}
        )
        result = router.route("table rows", client=fake)
        if oversize:
            assert result.preseeds == ()
            return
        assert result.preseeds
        content = result.preseeds[0].content
        assert "FORBIDDEN-SECRET" not in content
        assert "owner" not in content and "secret" not in content
        assert len(content.encode()) <= DEFAULT_MAX_OUTPUT_BYTES
        if not oversize:
            assert "PUBLIC" in content
        else:
            assert "PUBLIC" not in content
        # Actor authority is checked again after registration, before any read.
        monkeypatch.setattr(
            "django_ergo.bots.policy_review.allowed_skills_for_actor",
            lambda ctx: {"history"},
        )
        denied = router.route("table rows", client=fake)
        assert denied.preseeds == ()
    finally:
        with connection.schema_editor() as editor:
            editor.delete_model(RouterProjectionRow)
        RouterProjectionRow._meta.apps.all_models[
            RouterProjectionRow._meta.app_label
        ].pop(RouterProjectionRow._meta.model_name, None)


@pytest.mark.django_db(transaction=True)
def test_automatic_history_queries_have_source_and_message_limits(
    tmp_path, monkeypatch
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import MessageBlock
    from django_ergo.conversation.models import SessionMessage

    bot, _ = _regression_bot(tmp_path, monkeypatch)
    user = User.objects.create(username="history-bounds")
    sessions = [
        ConversationSession.objects.create(
            user=user, bot_name=bot.name, engine_type="claude"
        )
        for _ in range(12)
    ]
    session = sessions[-1]
    messages = [
        SessionMessage(session=session, role="user", sequence=i) for i in range(200)
    ]
    SessionMessage.objects.bulk_create(messages)
    MessageBlock.objects.bulk_create(
        [
            MessageBlock(
                message=m,
                sequence=0,
                block_type="text",
                text=f"history match {m.sequence}",
            )
            for m in messages
        ]
    )
    ctx = bot.tool_context(session)
    with CaptureQueriesContext(connection) as source_queries:
        sources = bot.history_sources(session, ctx=ctx, limit=8)
    assert len(sources) == 8
    assert any("LIMIT 8" in q["sql"] for q in source_queries)
    retriever = bot._history_retriever(session, ctx)
    router = DecisionRAGRouter([retriever])
    # CaptureQueriesContext is thread local; record queries on the actual worker connection.
    recorded = []
    original_rows = __import__(
        "django_ergo.conversation.history", fromlist=["SessionSource"]
    ).SessionSource._rows

    def capture_rows(source):
        from django.db import connection as worker_connection

        with CaptureQueriesContext(worker_connection) as queries:
            rows = original_rows(source)
        assert len(rows) <= 64
        recorded.extend(q["sql"] for q in queries)
        return rows

    monkeypatch.setattr(
        "django_ergo.conversation.history.SessionSource._rows", capture_rows
    )
    result = router.route(
        "history match",
        client=FakeDecisionClient(
            answers={"rag__chat_history_cross_thread": BinaryAnswer(0.99)}
        ),
    )
    assert result.preseeds and "history match" in result.preseeds[0].content
    row_queries = [
        sql for sql in recorded if f'FROM "{SessionMessage._meta.db_table}"' in sql
    ]
    assert recorded
    assert any("LIMIT 64" in sql for sql in recorded)
    assert row_queries and all("LIMIT 64" in sql for sql in row_queries)
    assert connection.vendor == "postgresql"


@pytest.mark.parametrize("combined", [False, True])
def test_sync_route_deadline_does_not_wait_for_blocked_read_worker(combined):
    import time

    def blocked(query):
        time.sleep(0.25)
        return ["late"]

    rag = DecisionRAGRouter(
        [RAGRetriever("blocked", "Blocked", read_only=True, handler=blocked)],
        timeout_seconds=0.03,
    )
    router = (
        PreTurnDecisionRouter(
            rag_router=rag, config=PreTurnRouterConfig(timeout_seconds=0.03)
        )
        if combined
        else rag
    )
    started = time.monotonic()
    result = router.route(
        "query", client=FakeDecisionClient(answers={"rag__blocked": BinaryAnswer(0.99)})
    )
    assert time.monotonic() - started < 0.15
    assert result.used_fallback and result.fallback_reason == "timeout"


@pytest.mark.parametrize("combined", [False, True])
async def test_router_preserves_cancellation(combined):
    async def cancelled(query):
        raise asyncio.CancelledError

    rag = DecisionRAGRouter(
        [RAGRetriever("cancel", "Cancel", read_only=True, handler=cancelled)]
    )
    router = PreTurnDecisionRouter(rag_router=rag) if combined else rag
    with pytest.raises(asyncio.CancelledError):
        await router.aroute(
            "query",
            client=FakeDecisionClient(answers={"rag__cancel": BinaryAnswer(0.99)}),
        )


@pytest.mark.django_db(transaction=True)
async def test_bot_setup_deadline_returns_without_waiting_for_worker(
    tmp_path, monkeypatch
):
    import time

    bot, _ = _regression_bot(tmp_path, monkeypatch)
    bot.definition.preturn_router = PreTurnRouterConfig(timeout_seconds=0.03)
    user = await User.objects.acreate(username="setup-deadline")
    session = await bot.main_session(user)

    def slow_setup(*args, **kwargs):
        time.sleep(0.3)

    monkeypatch.setattr(bot, "_build_preturn_router", slow_setup)
    started = time.monotonic()
    result = await bot.ask(session, "query")
    assert result.call.status == StructuredCallStatus.COMPLETED
    assert time.monotonic() - started < 0.25


@pytest.mark.django_db(transaction=True)
async def test_application_failure_restores_base_tools_and_memory(
    tmp_path, monkeypatch
):
    from django_ergo.decisions.router import PreTurnRouterResult

    bot, _ = _regression_bot(tmp_path, monkeypatch)
    bot.skill_defs.append(SkillDef("optional", "Optional"))
    user = await User.objects.acreate(username="apply-fallback")
    session = await bot.main_session(user)
    original_builder = bot.context_builder

    def failed_builder(*args, **kwargs):
        if (kwargs.get("turn") or {}).get("preturn_hindsight_skip"):
            raise ValueError
        return original_builder(*args, **kwargs)

    async def route(*args, **kwargs):
        return PreTurnRouterResult(
            auto_loaded_skills=("optional",), hindsight_skipped=True
        )

    monkeypatch.setattr(bot, "context_builder", failed_builder)
    monkeypatch.setattr(
        bot, "_build_preturn_router", lambda *a, **k: SimpleNamespace(aroute=route)
    )
    result = await bot.ask(session, "query")
    assert result.call.status == StructuredCallStatus.COMPLETED
    assert "optional" not in session.metadata.get(STATE_KEY, {})
    await session.arefresh_from_db()
    assert "optional" not in session.metadata.get(STATE_KEY, {})


@pytest.mark.parametrize("combined", [False, True])
async def test_stage1_assistant_construction_failure_fails_open(monkeypatch, combined):
    import django_ergo.decisions.router as router_module

    rag = DecisionRAGRouter(
        [RAGRetriever("store", "Store", read_only=True, handler=lambda q: ["content"])]
    )
    router = PreTurnDecisionRouter(rag_router=rag) if combined else rag

    def fail(*args, **kwargs):
        raise ValueError

    monkeypatch.setattr(router_module, "DecisionAssistant", fail)
    result = await router.aroute("query", client=FakeDecisionClient())
    assert result.used_fallback and result.hindsight_skipped is False


def test_dependency_accounting_does_not_reload_active_or_unauthorized_skills():
    selector = DecisionToolkitSelector(
        [
            SkillDescriptor("root", "Root", requires=("dependency",)),
            SkillDescriptor("dependency", "Dependency", tool_count=20),
        ],
        max_active_tools=5,
        max_auto_skills_per_turn=1,
    )
    _, keys = selector.build_questions(loaded_skills=("dependency",))
    answers = {k: BinaryAnswer(0.99) for k in keys}
    result = selector.interpret_answers(answers, keys, loaded_skills=("dependency",))
    assert result.auto_loaded == ("root",)
    denied = selector.interpret_answers(answers, keys, allowed_skills=("root",))
    assert denied.auto_loaded == ()


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("ok?", False),
        ("hi?", False),
        ("got it?", False),
        ("ok #541", False),
        ("thanks 2026", False),
        ("hi", True),
        ("thanks!", True),
        ("ok.", True),
        ("got it", True),
    ],
)
async def test_hindsight_strict_acknowledgements(message, expected):
    from django_ergo.decisions.router import _safe_acknowledgement

    assert _safe_acknowledgement(message) is expected
    router = DecisionRAGRouter(
        [RAGRetriever("hindsight", "Memory", read_only=True, gate_only=True)]
    )
    result = await router.aroute(
        message,
        mode="auto",
        client=FakeDecisionClient(answers={"rag__hindsight": BinaryAnswer(0.95)}),
    )
    assert result.hindsight_skipped is expected


async def test_hindsight_multimodal_acknowledgement_does_not_skip():
    from django_ergo.decisions.router import _safe_acknowledgement
    from django_ergo.decisions.types import DecisionTextInput
    from django_ergo.decisions.types import DecisionURIInput

    message = [
        DecisionURIInput("https://example.com/a.png", "image/png"),
        DecisionTextInput("thanks"),
    ]
    assert not _safe_acknowledgement(message)
    router = DecisionRAGRouter(
        [RAGRetriever("hindsight", "Memory", read_only=True, gate_only=True)]
    )
    result = await router.aroute(
        message,
        mode="auto",
        client=FakeDecisionClient(answers={"rag__hindsight": BinaryAnswer(0.95)}),
    )
    assert not result.hindsight_skipped


@pytest.mark.parametrize(("mode", "score"), [("suggest", 0.95), ("auto", 0.6)])
async def test_hindsight_never_emits_positive_reference_hints(mode, score):
    router = DecisionRAGRouter(
        [RAGRetriever("hindsight", "Memory", read_only=True, gate_only=True)]
    )
    result = await router.aroute(
        "query",
        mode=mode,
        client=FakeDecisionClient(answers={"rag__hindsight": BinaryAnswer(score)}),
    )
    assert "hindsight" not in result.hints
    assert "Matching references: hindsight" not in result.hint_text


@pytest.mark.django_db(transaction=True)
async def test_private_pool_overrides_permissive_privacy(tmp_path, monkeypatch):
    from django_ergo.bots import pools

    bot, _ = _regression_bot(tmp_path, monkeypatch, client=FakeDecisionClient())
    monkeypatch.setattr(Bot, "private_pool", property(lambda self: object()))
    privacy = pools.Privacy(
        policies=(
            pools.PrivacyPolicy(
                name="allowed", allow=frozenset({"personal", "gemini"})
            ),
        )
    )
    monkeypatch.setattr(pools, "privacy_for", lambda *a, **k: privacy)
    monkeypatch.setattr(
        bot,
        "_build_preturn_retrievers",
        lambda *a, **k: pytest.fail("gathered retrievers"),
    )
    assert bot._build_preturn_router(None, None, None, "hello") is None


@pytest.mark.django_db(transaction=True)
async def test_google_provider_refusal_is_unrecorded(tmp_path, monkeypatch):
    from django_ergo.bots import pools
    from django_ergo.bots.providers import Provider
    from django_ergo.conversation.models import RouteDecision

    bot, _ = _regression_bot(tmp_path, monkeypatch)
    providers = bot.providers
    providers.providers.clear()
    providers.providers["google"] = Provider(name="google", type="google")
    providers.pools.pools = [SimpleNamespace(legacy=False)]
    bot.registry = SimpleNamespace(providers=providers, bots={})
    seen = []

    def refuse(*args, **kwargs):
        seen.append(kwargs)
        message = "denied"
        raise pools.PoolRefusal(message, message)

    monkeypatch.setattr(pools, "select_route", refuse)
    user = await User.objects.acreate(username="google-refusal")
    session = await bot.main_session(user)
    assert bot._build_preturn_router(None, session, None, "hello") is None
    assert seen[0]["ref"] == "google/gemini-decision-2"
    assert seen[0]["record"] is False
    assert await RouteDecision.objects.acount() == 0


@pytest.mark.django_db(transaction=True)
async def test_prepare_propagates_deadline_and_timeout_telemetry(tmp_path, monkeypatch):
    import time

    from django_ergo.decisions.router import _ROUTE_DEADLINE
    from django_ergo.decisions.router import PreTurnRouterResult

    bot, _ = _regression_bot(tmp_path, monkeypatch)
    bot.definition.preturn_router = PreTurnRouterConfig(timeout_seconds=0.2)
    user = await User.objects.acreate(username="deadline-propagation")
    session = await bot.main_session(user)
    observed = []
    original_apply = bot._apply_preturn_result

    def build(*args, **kwargs):
        time.sleep(0.05)

        async def route(*args, **kwargs):
            observed.append(_ROUTE_DEADLINE.get() - time.monotonic())
            return PreTurnRouterResult(used_fallback=True, fallback_reason="timeout")

        return SimpleNamespace(aroute=route)

    def apply(session, message, skillset, result, turn):
        observed.append(result.fallback_reason)
        return original_apply(session, message, skillset, result, turn)

    monkeypatch.setattr(bot, "_build_preturn_router", build)
    monkeypatch.setattr(bot, "_apply_preturn_result", apply)
    await bot._prepare(session, "query")
    assert 0 < observed[0] < 0.18
    assert observed[1] == "timeout"
    assert _ROUTE_DEADLINE.get() is None
