"""Offline contracts for the client documentation."""

import ast
import importlib
import inspect
import re
import socket
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
GUIDES = (
    "client-best-practices.md",
    "tiered-thinking.md",
    "async-assistants.md",
    "batching-for-cost.md",
    "rag-and-memory.md",
    "toolkits-and-bots.md",
)
REFERENCES = (
    "assistants.md",
    "decisions.md",
    "attention.md",
    "embedding-django-ergo.md",
)
PAGES = (*GUIDES, "README.md", "embedding-django-ergo.md")


def test_index_and_attention_status():
    index = (DOCS / "README.md").read_text()
    for name in (*GUIDES, *REFERENCES):
        assert (DOCS / name).is_file()
        assert f"]({name})" in index
    embedding = (DOCS / "embedding-django-ergo.md").read_text()
    row = next(
        line for line in embedding.splitlines() if "`django_ergo.attention`" in line
    )
    assert "Not yet present" not in row


@pytest.mark.parametrize("name", PAGES)
def test_relative_links(name):
    path = DOCS / name
    links = re.findall(r"(?<!!)\[[^\]]*\]\(([^\s)]+)(?:\s+[^)]*)?\)", path.read_text())
    for link in links:
        if ":" in link or link.startswith(("#", "/")):
            continue
        target = unquote(link.split("#", 1)[0].split("?", 1)[0])
        if target:
            assert (path.parent / target).exists(), (name, link)


def _execute_doc_fences():
    namespaces = []
    executed = set()
    for name in GUIDES:
        content = (DOCS / name).read_text()
        fences = re.findall(r"```python[^\n]*\n(.*?)```", content, flags=re.DOTALL)
        for number, snippet in enumerate(fences, 1):
            filename = f"{name}:python-block-{number}"
            tree = ast.parse(snippet, filename=filename)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
                    "django_ergo"
                ):
                    module = importlib.import_module(node.module)
                    for alias in node.names:
                        assert hasattr(module, alias.name), (
                            name,
                            node.module,
                            alias.name,
                        )
            namespace = {"__name__": "client_docs_example"}
            exec(compile(tree, filename, "exec"), namespace)
            namespaces.append(namespace)
            executed.add(name)

    return namespaces, executed


@pytest.mark.django_db(transaction=True)
def test_python_fences_parse_resolve_execute_and_cover_apis(monkeypatch):
    from django_ergo.assistants import Assistant
    from django_ergo.assistants import BotReplyAssistant
    from django_ergo.assistants import FakeBatchClient
    from django_ergo.assistants import FunctionToolkit
    from django_ergo.assistants import is_zero_cash_mode
    from django_ergo.conversation.engine import Engine
    from django_ergo.decisions import FakeDecisionClient
    from django_ergo.knowledge.backends import MemoryCorpus

    def no_network(*args, **kwargs):
        msg = "documentation snippets must not use the network"
        raise AssertionError(msg)

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    original_arun = Assistant.arun
    engine_calls = []

    async def observe_arun(self, *args, **kwargs):
        engine = kwargs.get("engine") or self.engine
        assert isinstance(engine, Engine)
        before = len(engine.calls)
        assert is_zero_cash_mode(), (
            "fake Assistant execution must remain under zero cash"
        )
        result = await original_arun(self, *args, **kwargs)
        assert result.ok, result.error
        assert len(engine.calls) > before, (
            "must execute the fake engine, not just configure it"
        )
        engine_calls.append((type(self), engine))
        return result

    monkeypatch.setattr(Assistant, "arun", observe_arun)
    namespaces, executed = _execute_doc_fences()

    assert executed == set(GUIDES) - {"client-best-practices.md"}
    objects = [value for namespace in namespaces for value in namespace.values()]
    assert any(cls is Assistant for cls, _ in engine_calls)
    assert any(cls is BotReplyAssistant for cls, _ in engine_calls)
    assert len(engine_calls) >= 5
    assert any(isinstance(obj, FakeDecisionClient) and obj.calls for obj in objects)
    assert any(
        isinstance(obj, FakeBatchClient) and obj.submissions and obj.poll_calls
        for obj in objects
    )
    assert any(
        isinstance(obj, FakeBatchClient)
        and obj.enforce_zero_cash
        and not obj.submissions
        for obj in objects
    )
    assert any(
        isinstance(obj, FunctionToolkit) and obj.has_tool("propose_title")
        for obj in objects
    )
    assert any(
        isinstance(obj, MemoryCorpus) and obj.load().documents for obj in objects
    )
    # The concrete job came from make_async_assistant_mixin and completed its apply hook.
    jobs = [namespace["job"] for namespace in namespaces if "job" in namespace]
    assert len(jobs) == 1 and jobs[0].accepted
    assert jobs[0].async_review_status == "completed"
    assert hasattr(type(jobs[0]), "_django_ergo_async_task_spec")


def test_documented_call_signatures():
    from django_ergo.assistants import Assistant
    from django_ergo.assistants import BotReplyAssistant
    from django_ergo.assistants import FakeBatchClient
    from django_ergo.assistants import SQLiteSettlementStore
    from django_ergo.assistants import TieredBatchFunnel
    from django_ergo.assistants import arun_batch
    from django_ergo.assistants import make_async_assistant_mixin
    from django_ergo.assistants import poll_provider_batch_step
    from django_ergo.assistants import run_batch
    from django_ergo.async_tasks import AsyncTaskPreset
    from django_ergo.decisions import DecisionAssistant

    contracts = (
        (
            Assistant,
            {
                "tier": None,
                "model": None,
                "engine": None,
                "thinking_budget": None,
                "max_tokens": None,
            },
        ),
        (
            make_async_assistant_mixin,
            {
                "assistant": None,
                "decision": None,
                "preset": AsyncTaskPreset.NON_IDEMPOTENT_PAID,
                "spend_hook": None,
                "metadata": None,
                "attention_policy": None,
            },
        ),
        (BotReplyAssistant, {"updates": None}),
        (run_batch, {"max_concurrency": 5}),
        (
            arun_batch,
            {
                "max_concurrency": 5,
                "shared_prefix": "",
                "warm_prefix": True,
                "cache_namespace": None,
            },
        ),
        (
            TieredBatchFunnel,
            {
                "confidence_threshold": 0.85,
                "pack_questions": True,
                "batch_size": 900,
                "max_concurrency": 5,
                "escalate_on_error": True,
            },
        ),
        (
            FakeBatchClient.submit_batch,
            {"spend_hook": None, "metadata": None, "model": None},
        ),
        (
            poll_provider_batch_step,
            {"countdown": 60.0, "collect_kwargs": None, "poll_kwargs": None},
        ),
        (SQLiteSettlementStore, {"path": None}),
    )
    for target, defaults in contracts:
        parameters = inspect.signature(target).parameters
        for name, default in defaults.items():
            assert parameters[name].default == default, (target, name)
    required_names = (
        (Assistant, {"kind", "output", "max_turns", "engine_spec"}),
        (make_async_assistant_mixin, {"task_name"}),
        (run_batch, {"assistant", "items"}),
        (
            TieredBatchFunnel,
            {"tier1", "tier2", "decision_predicate", "escalation_predicate"},
        ),
        (FakeBatchClient.submit_batch, {"assistant", "items"}),
        (poll_provider_batch_step, {"client", "batch_id", "assistant"}),
        (DecisionAssistant.rank_candidates, {"self", "candidates", "rubric"}),
    )
    for target, names in required_names:
        assert names <= set(inspect.signature(target).parameters)
    for target in (BotReplyAssistant, run_batch, DecisionAssistant.rank_candidates):
        assert any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in inspect.signature(target).parameters.values()
        )
