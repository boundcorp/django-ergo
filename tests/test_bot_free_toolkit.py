"""Offline tests for bot-free @tool + FunctionToolkit and bots.tools compatibility."""

from __future__ import annotations

import enum
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Annotated
from typing import Literal

import pytest
from pydantic import BaseModel
from pydantic import Field

from django_ergo.bots.tools import BotTool
from django_ergo.bots.tools import FunctionToolkit as BotFunctionToolkit
from django_ergo.bots.tools import ToolContext
from django_ergo.bots.tools import bot_tool
from django_ergo.bots.tools import check_arguments
from django_ergo.conversation.adapters import ClaudeToolAdapter
from django_ergo.conversation.adapters import OpenAIToolAdapter
from django_ergo.conversation.tool_dispatch import ToolError
from django_ergo.conversation.toolkit import FunctionToolkit
from django_ergo.conversation.toolkit import ToolDef
from django_ergo.conversation.toolkit import tool


class Severity(str, enum.Enum):
    LOW = "low"
    HIGH = "high"


class Code(int, enum.Enum):
    OK = 200
    ERR = 500


class Tag(BaseModel):
    key: str
    value: str


class TicketInput(BaseModel):
    title: str
    severity: Severity = Severity.LOW
    tags: list[Tag] = Field(default_factory=list)


class TicketOutput(BaseModel):
    id: str
    title: str


def test_conversation_toolkit_has_zero_dependency_on_django_ergo_bots():
    script = """
import importlib.abc
import sys

class BlockBots(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'django_ergo.bots' or fullname.startswith('django_ergo.bots.'):
            raise AssertionError('Unexpected bots import: ' + fullname)

sys.meta_path.insert(0, BlockBots())
from django_ergo.conversation.toolkit import FunctionToolkit, ToolDef, tool

@tool(description='Echo text')
def echo(text: str) -> str:
    return text

kit = FunctionToolkit([echo])
assert kit.execute_tool('echo', {'text': 'hi'}) == 'hi'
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
    )
    assert proc.returncode == 0, proc.stderr


def test_full_json_schema_inference_pydantic_enum_literal_annotated_unions_docstrings():
    @tool
    def create_ticket(  # noqa: PLR0913
        payload: TicketInput,
        severity: Severity = Severity.LOW,
        code: Code = Code.OK,
        mode: Literal["fast", "safe"] = "safe",
        retries: Annotated[int, Field(ge=0, le=5, description="Retry budget")] = 2,
        note: Annotated[str, "Operator note"] = "",
        labels: set[str] | None = None,
        weights: dict[str, float] | None = None,
        identifier: int | str = "auto",
        coords: tuple[int, int] | None = None,
    ) -> TicketOutput:
        """Create a tracked ticket.

        Args:
            payload: Structured ticket payload.
            mode: Execution mode to use.
            labels: Optional deduplicated labels.
        """
        return TicketOutput(id=f"{code.value}:{identifier}", title=payload.title)

    td: ToolDef = create_ticket.__ergo_tool__
    schema = td.json_schema()
    props = schema["properties"]

    assert schema["required"] == ["payload"]
    # Nested BaseModel $defs lifted to top-level $defs
    assert "Tag" in schema["$defs"]
    assert props["payload"]["type"] == "object"
    assert props["payload"]["description"] == "Structured ticket payload."

    # Enums
    assert props["severity"]["type"] == "string"
    assert props["severity"]["enum"] == ["low", "high"]
    assert props["severity"]["default"] == "low"
    assert props["code"]["type"] == "integer"
    assert props["code"]["enum"] == [200, 500]
    assert props["code"]["default"] == 200

    # Literal + docstring description
    assert props["mode"]["type"] == "string"
    assert props["mode"]["enum"] == ["fast", "safe"]
    assert props["mode"]["default"] == "safe"
    assert props["mode"]["description"] == "Execution mode to use."

    # Annotated + Field constraints
    assert props["retries"]["type"] == "integer"
    assert props["retries"]["minimum"] == 0
    assert props["retries"]["maximum"] == 5
    assert props["retries"]["description"] == "Retry budget"
    assert props["retries"]["default"] == 2
    assert props["note"]["description"] == "Operator note"

    # Collections & Unions
    assert props["labels"]["type"] == "array"
    assert props["labels"]["items"] == {"type": "string"}
    assert props["labels"]["uniqueItems"] is True
    assert props["labels"]["description"] == "Optional deduplicated labels."
    assert props["weights"] == {
        "type": "object",
        "additionalProperties": {"type": "number"},
    }
    assert props["identifier"]["anyOf"] == [{"type": "integer"}, {"type": "string"}]
    assert props["coords"] == {
        "type": "array",
        "prefixItems": [{"type": "integer"}, {"type": "integer"}],
    }


def test_sphinx_docstring_parameter_descriptions():
    @tool
    def fetch_item(item_id: str, expand: bool = False) -> dict:
        """Fetch one item.

        :param item_id: Canonical item identifier.
        :param expand: Whether to include nested fields.
        """
        return {"id": item_id, "expand": expand}

    props = fetch_item.__ergo_tool__.parameters
    assert props["item_id"]["description"] == "Canonical item identifier."
    assert props["expand"]["description"] == "Whether to include nested fields."


def test_pydantic_and_enum_coercion_and_validation_errors():
    seen: dict = {}

    @tool
    def submit(ticket: TicketInput, severity: Severity) -> TicketOutput:
        seen["ticket"] = ticket
        seen["severity"] = severity
        return TicketOutput(id="t-1", title=ticket.title)

    kit = FunctionToolkit([submit])
    out = kit.execute_tool(
        "submit",
        {
            "ticket": {"title": "Fix bug", "tags": [{"key": "env", "value": "prod"}]},
            "severity": "high",
        },
    )
    assert isinstance(seen["ticket"], TicketInput)
    assert seen["ticket"].tags == [Tag(key="env", value="prod")]
    assert seen["severity"] is Severity.HIGH
    assert json.loads(out) == {"id": "t-1", "title": "Fix bug"}

    with pytest.raises(ToolError, match="invalid argument 'ticket'") as exc_info:
        kit.execute_tool("submit", {"ticket": {"tags": []}, "severity": "high"})
    assert exc_info.value.category == "invalid_arguments"
    assert exc_info.value.retryable is True

    with pytest.raises(ToolError, match="invalid argument 'severity'"):
        kit.execute_tool("submit", {"ticket": {"title": "ok"}, "severity": "unknown"})


def test_sync_and_async_tool_execution_sync_path():
    @tool
    def add(a: int, b: int = 1) -> int:
        return a + b

    @tool
    async def async_multiply(a: int, b: int) -> int:
        return a * b

    kit = FunctionToolkit([add, async_multiply])
    assert kit.execute_tool("add", {"a": 4}) == "5"
    assert kit.execute_tool("async_multiply", {"a": 6, "b": 7}) == "42"

    openai_schemas = kit.get_tools_schema(OpenAIToolAdapter())
    assert [s["function"]["name"] for s in openai_schemas] == ["add", "async_multiply"]
    claude_schemas = kit.get_tools_schema(ClaudeToolAdapter())
    assert [s["name"] for s in claude_schemas] == ["add", "async_multiply"]


async def test_sync_and_async_tool_execution_async_path():
    @tool
    def sync_echo(msg: str) -> str:
        return f"sync:{msg}"

    @tool
    async def async_echo(msg: str) -> str:
        return f"async:{msg}"

    kit = FunctionToolkit([sync_echo, async_echo])
    assert await kit.aexecute_tool("sync_echo", {"msg": "ok"}) == "sync:ok"
    assert await kit.aexecute_tool("async_echo", {"msg": "ok"}) == "async:ok"


def test_bots_tools_backward_compatibility_delegation():
    @bot_tool(description="Find item", takes_context=True)
    def find_item(ctx, query: str, limit: int = 5) -> dict:
        return {"user": ctx.user, "query": query, "limit": limit}

    assert isinstance(find_item.__bot_tool__, BotTool)
    assert isinstance(find_item.__bot_tool__, ToolDef)
    assert find_item.__ergo_tool__ is find_item.__bot_tool__
    assert find_item.__bot_tool__.json_schema() == {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer"},
        },
        "required": ["query"],
    }
    check_arguments(find_item.__bot_tool__, {"query": "milk"})
    kit = BotFunctionToolkit.from_functions([find_item], ToolContext(user="alice"))
    assert isinstance(kit, FunctionToolkit)
    assert json.loads(kit.execute_tool("find_item", {"query": "milk"})) == {
        "user": "alice",
        "query": "milk",
        "limit": 5,
    }
