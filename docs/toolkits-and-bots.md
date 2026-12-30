# Toolkits and bots

Start with a small bot-free tool bundle. Add structured replies and conversation
history when needed, then adopt the bot factory when the product needs its broader
lifecycle. Keep authorization and application state independent of model output.

## Functions first

`@tool` derives a schema from annotations and a description from the docstring.
`FunctionToolkit(tools, context=None, *, seed=None)` accepts annotated callables
or `ToolDef` objects, rejects duplicate names, and supports sync and async functions.
It exposes only the tools you supply. Keep schemas small, results compact, and
parameter names consistent with the callable signature.

`ToolDef` requires `name`, `description`, `function`, `parameters` and `required`.
Optional controls include `requires_approval`, `approval_preview`, `takes_context`,
`seed`, `auto_approve`, `revalidate_pending`, `repeat_safe`, `param_types`,
`max_output_bytes`, `defs` and `aliases`. `aliases` maps **parameter** aliases to
canonical parameter names, not alternate tool names. Conflicting alias/canonical
values are rejected; aliases do not expand authorization.

This standalone example executes both a decorated function and an explicit
`ToolDef`. Neither function writes state or contacts a provider. The output cap is
in bytes; apply application-level list and character limits before serialization too.

```python
import json
from django_ergo.assistants import FunctionToolkit, tool
from django_ergo.conversation.toolkit import ToolDef

@tool
def inspect_title(title: str) -> str:
    """Return a bounded title for inspection."""
    return title[:80]

def propose_title(title: str) -> dict:
    """Build a proposal; an independently authorized endpoint applies it later."""
    return {"proposed_title": title[:80], "requires_review": True}

proposal_tool = ToolDef(
    name="propose_title", description="Propose a title without writing it.",
    function=propose_title, parameters={"title": {"type": "string"}},
    required=["title"], aliases={"heading": "title"}, max_output_bytes=512,
)
toolkit = FunctionToolkit([inspect_title, proposal_tool])
assert toolkit.execute_tool("inspect_title", {"title": "x" * 100}) == "x" * 80
proposal = json.loads(toolkit.execute_tool("propose_title", {"heading": "Reviewed title"}))
assert proposal == {"proposed_title": "Reviewed title", "requires_review": True}
try:
    toolkit.execute_tool("propose_title", {"title": "A", "heading": "B"})
except ValueError:
    pass
else:
    raise AssertionError("Conflicting aliases must fail")
```

Subclass `Toolkit` for scoped integrations with shared state. Implement
`has_tool(tool_name)`, `execute_tool(tool_name, arguments)`,
`get_tools_schema(adapter)` and `render_overview()`. Bind an authorized principal
and narrow data scope when constructing the bundle. Do not fetch a global object
by an unchecked model-supplied ID. See the [tool reference](tools.md).

## Proposal then apply

For Storytime-style editing, first expose read/inspect and propose operations. A
proposal contains a bounded patch, target identity, expected revision and evidence.
The model may explain the proposal; it cannot grant permission to apply it.

1. Authenticate the caller and constrain the proposed target before retrieval.
2. Render the exact change for review; bind approval to its digest and revision.
3. Recheck ownership, policy and current revision at apply time under a fresh lock.
4. Commit domain changes and an audit record. Dispatch external side effects after
   commit with their own durable identity and failure policy.

`requires_approval=True` participates in runner approval handling, but direct
`FunctionToolkit.execute_tool` calls execute the function. Enforce writes in the
application service as well; do not rely on descriptions, a returned
`requires_review` flag, or a model saying "approved". Tool argument validation
protects shape, not ownership. See [attention](attention.md) for human routing and
[async assistants](async-assistants.md) for commit and I/O boundaries.

## Structured chat without the factory

`BotReplyAssistant` builds on `Assistant` with `chat_reply_spec()`. Its kind defaults
to `chat_reply`, `max_turns` to 100, and final output tool to `send_reply`. Set a
smaller `max_turns` for a bounded workflow. `ChatReply` has `type` (`message` or
`question`), `text`, `suggestions` (up to 6), `status`, and `attachments` (up to 50).
`UpdatingChatReply` adds `update_reply_id` and `update_revision` when `updates=`
supplies a session supporting reply updates. `session=` chains conversation history;
`updates=` enables reply-update controls and is a distinct option.

The constructor controls `output`, `response_model`, `wrap_up`, `output_tool_name`,
`text_output` and `output_check`; passing any of them raises `TypeError`. Supply
`instructions`, `toolkits`, `engine`, model selection and budgets through the
inherited Assistant interface. `chat_reply_spec` also works directly with the
structured-call runtime; it is not a method on `BotReplyAssistant`.

This executable example needs configured Django conversation tables. The local
engine replaces `complete()` entirely, returns a schema-shaped event and counts
actual calls. It does not construct an SDK client or contact a provider.

```python
from django_ergo.assistants import BotReplyAssistant, zero_cash_mode
from django_ergo.conversation.chat_reply import ChatReply, chat_reply_spec

from django_ergo.conversation.engine import Completion, EngineResponse
from django_ergo.conversation.engines.claude_api import ClaudeAPIEngine

class OfflineEngine(ClaudeAPIEngine):
    """Test engine: replace completion entirely; never construct an SDK client."""

    def __init__(self, tool_name, payload):
        super().__init__(config={"model": "claude-sonnet-5-5", "max_tokens": 512})
        self.tool_name, self.payload = tool_name, payload
        self.calls = []

    async def complete(self, messages, *, system="", tools=None):
        self.calls.append((messages, system, tools))
        call = {"id": "offline_1", "name": self.tool_name, "input": self.payload}
        return Completion(
            message={"role": "assistant", "content": [{"type": "tool_use", **call}]},
            events=[EngineResponse(event_type="tool_use", tool_use=call)],
            model=self.model,
        )

spec = chat_reply_spec(instructions="Answer briefly.", max_turns=2)
assert spec.response_model is ChatReply and spec.output_tool_name == "send_reply"
engine = OfflineEngine("send_reply", {
    "type": "question", "text": "Apply the reviewed proposal?",
    "suggestions": ["Approve", "Revise"], "status": "Waiting for review",
})
bot = BotReplyAssistant(engine=engine, instructions="Answer briefly.", max_turns=2)
with zero_cash_mode():
    reply = bot.run("Prepare a review question.")
assert reply.ok and isinstance(reply.parsed, ChatReply)
assert reply.parsed.is_question and reply.parsed.suggestions == ["Approve", "Revise"]
assert len(engine.calls) == 1
```

For persistent threads, pass an authorized `ConversationSession` to
`bot.run(message, session=session)`. Check session ownership before each turn and
keep tenant-specific toolkits scoped to it. Standalone calls above have no session
history; fake completion verifies parsing and orchestration, not live transport.
`zero_cash_mode()` refuses paid dispatch but is not a general network sandbox.
The documentation test also blocks socket connections.

## Graduate to the bot factory when needed

| Need | Smallest useful layer |
| --- | --- |
| Read-only retrieval or a proposal function | `@tool` + `FunctionToolkit`, or a scoped `Toolkit`. |
| Typed one-shot output | Bounded `Assistant` with an output schema. |
| Structured chat and optional threaded history | `BotReplyAssistant`, optionally `ConversationSession`. |
| YAML configuration, personality, skills and managed data | Full `django_ergo.bots` factory. |
| Background schedules, `.jhtml` pages, memory and human attention | Factory integrations plus explicit lifecycle and ownership policy. |

The full factory adds `BotTable` models, skills, schedules, `.jhtml` templates,
memory and `AttentionInbox` integration. These are capabilities to configure, not
permissions granted merely by naming a bot. Keep core tool logic factory-independent
so an embedded host can reuse it without adopting every bot lifecycle feature.
Follow [building bots](building-bots.md), [tables](tables.md),
[embedding](embedding-django-ergo.md), [RAG and memory](rag-and-memory.md) and
[client best practices](client-best-practices.md) for the corresponding boundaries.
