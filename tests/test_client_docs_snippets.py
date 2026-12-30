"""Offline contracts for the client documentation."""

import ast
import importlib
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


@pytest.mark.parametrize("name", GUIDES)
def test_python_fences_parse_resolve_and_execute_offline(name, monkeypatch):
    def no_network(*args, **kwargs):
        msg = "documentation snippets must not use the network"
        raise AssertionError(msg)

    monkeypatch.setattr(socket.socket, "connect", no_network)
    content = (DOCS / name).read_text()
    fences = re.findall(r"```python\s*\n(.*?)```", content, flags=re.DOTALL)
    for snippet in fences:
        tree = ast.parse(snippet, filename=name)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
                "django_ergo"
            ):
                module = importlib.import_module(node.module)
                for alias in node.names:
                    assert hasattr(module, alias.name), (name, node.module, alias.name)
        exec(compile(tree, name, "exec"), {})


def test_documented_call_signatures():
    import inspect

    from django_ergo.assistants import Assistant
    from django_ergo.assistants import FakeBatchClient
    from django_ergo.assistants import make_async_assistant_mixin
    from django_ergo.decisions import DecisionAssistant

    assert {"tier", "thinking_budget", "max_tokens"} <= set(
        inspect.signature(Assistant).parameters
    )
    assert {
        "task_name",
        "assistant",
        "decision",
        "spend_hook",
        "metadata",
        "attention_policy",
    } <= set(inspect.signature(make_async_assistant_mixin).parameters)
    assert {"assistant", "items", "spend_hook"} <= set(
        inspect.signature(FakeBatchClient.submit_batch).parameters
    )
    assert hasattr(DecisionAssistant, "rank_candidates")
