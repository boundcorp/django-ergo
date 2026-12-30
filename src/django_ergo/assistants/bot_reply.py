"""A structured chat reply assistant, usable with or without a session."""

from __future__ import annotations

from typing import Any

from django_ergo.assistants.assistant import Assistant
from django_ergo.conversation.chat_reply import chat_reply_spec


class BotReplyAssistant(Assistant):
    """Assistant configured with the chat reply schema and optional reply updates.

    ``run(message, session=session)`` chains turns in an existing session; its
    result's ``parsed`` attribute is a ChatReply (or UpdatingChatReply).
    """

    kind = "chat_reply"

    def __init__(self, *, updates: Any = None, **kwargs: Any):
        spec = chat_reply_spec(
            toolkits=kwargs.pop("toolkits", None),
            instructions=kwargs.pop("instructions", ""),
            max_turns=kwargs.pop("max_turns", 100),
            max_tokens=kwargs.get("max_tokens"),
            updates=updates,
        )
        super().__init__(
            kind=spec.kind,
            instructions=spec.system_prompt,
            output=spec.response_model,
            toolkits=spec.toolkits,
            max_turns=spec.max_turns,
            wrap_up=spec.wrap_up,
            output_tool_name=spec.output_tool_name,
            text_output=spec.text_output,
            output_check=spec.output_check,
            **kwargs,
        )
