"""agy's per-workspace files under ``<workspace>/.agents/``.

Shared by agy coding workers (``bots.worker_chat_access``) and the agy
delegate engine (``engines.agy_delegate``). agy reads these itself
(https://antigravity.google/docs/mcp/, https://antigravity.google/docs/hooks/).
Nothing here touches agy's user-global settings or its login.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

MCP_CONFIG = ".agents/mcp_config.json"
HOOKS = ".agents/hooks.json"


def pre_tool_use_hooks_bundle(
    entries: Sequence[tuple[str, str, str, int]],
) -> str:
    """``hooks.json`` with one or more named PreToolUse hooks.

    Each entry is ``(name, command, matcher, timeout)``. agy runs ``command``
    (one JSON event on stdin) before each tool whose name matches ``matcher``
    and obeys its ``{"decision": ...}`` (``auto_approve``, ``allow``, ``ask``
    or ``deny``).

    agy 1.5.25 runs a tool when the hook itself fails (checked live on devbox
    2026-12-05), so a hook must answer even on bad input.
    """
    hooks = {
        name: {
            "PreToolUse": [
                {
                    "matcher": matcher,
                    "hooks": [
                        {"type": "command", "command": command, "timeout": timeout}
                    ],
                }
            ]
        }
        for name, command, matcher, timeout in entries
    }
    return json.dumps(hooks, indent=2) + "\n"


def pre_tool_use_hooks(
    name: str, command: str, *, matcher: str, timeout: int = 10
) -> str:
    """``hooks.json`` with one PreToolUse hook."""
    return pre_tool_use_hooks_bundle([(name, command, matcher, timeout)])
