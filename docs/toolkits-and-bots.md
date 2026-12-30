# Toolkits and bots

Start with bot-free tools. `@tool` derives a schema from annotations, and `FunctionToolkit` exposes an allowlisted collection without importing the bot factory:

```python
from django_ergo.assistants import FunctionToolkit, tool

@tool
def summarize_title(title: str) -> str:
    """Return a bounded title for inspection."""
    return title[:80]

toolkit = FunctionToolkit([summarize_title])
assert "summarize_title" in toolkit.tools
```

For richer integrations subclass `Toolkit` and implement its protocol; use explicit schemas, small result limits and consistent parameter names. Where `ToolDef` supports `aliases=`, use aliases for genuine equivalent names and normalize them at the boundary. Follow the Storytime-style proposal/inspection pattern: tools return a compact proposal and a separate authorized operation validates and applies it. Tool descriptions alone are not authorization. Gate writes independently, verify ownership and approval, and cap lists and text before returning them to the model. See [tools](tools.md).

## Progressive bot architecture

Use `BotReplyAssistant` for a lightweight structured reply, optionally with `ConversationSession` for threaded history. Its `chat_reply_spec()` produces `ChatReply`, or `UpdatingChatReply` when updates are enabled. Add bounded tools as needed. Graduate to full `django_ergo.bots` when you need the YAML factory, personality, skills, `BotTable`s, schedules, `.jhtml` pages, memory, or `AttentionInbox`; see [building bots](building-bots.md), [tables](tables.md), and [attention](attention.md). Keep your core toolkit independent of the factory so it remains usable and testable in an embedded Django application.
