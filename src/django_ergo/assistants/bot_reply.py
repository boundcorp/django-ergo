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
    max_turns = 100
    updates = None

    def __init__(self, *, updates: Any = None, **kwargs: Any):
        controlled = {
            "output",
            "response_model",
            "wrap_up",
            "output_tool_name",
            "text_output",
            "output_check",
        }
        conflicts = controlled.intersection(kwargs)
        if conflicts:
            msg = f"Chat reply spec controls: {', '.join(sorted(conflicts))}"
            raise TypeError(msg)
        cls = type(self)
        instructions = kwargs.pop("instructions", None)
        system_prompt = kwargs.pop("system_prompt", None)
        if instructions is not None and system_prompt is not None:
            msg = "Pass instructions or system_prompt, not both"
            raise ValueError(msg)
        toolkits = kwargs.pop("toolkits", None)
        max_turns = kwargs.pop("max_turns", None)
        kind = kwargs.pop("kind", None)
        spec = chat_reply_spec(
            toolkits=cls.toolkits if toolkits is None else toolkits,
            instructions=instructions
            if instructions is not None
            else (
                system_prompt
                if system_prompt is not None
                else (cls.instructions or cls.system_prompt)
            ),
            max_turns=cls.max_turns if max_turns is None else max_turns,
            max_tokens=kwargs.get("max_tokens")
            if kwargs.get("max_tokens") is not None
            else cls.max_tokens,
            updates=cls.updates if updates is None else updates,
        )
        super().__init__(
            kind=cls.kind if kind is None else kind,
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
