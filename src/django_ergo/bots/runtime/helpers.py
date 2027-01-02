"""Bot runtime implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._facade import facade as _facade

if TYPE_CHECKING:
    from django_ergo.bots.tools import ToolContext


async def _maybe_await(value):
    if _facade().inspect.isawaitable(value):
        return await value
    return value


def with_effort(config: dict, engine_type: str, transport: str, picked: str) -> None:
    """Put a chat's reasoning effort in an engine config. Subscription CLIs
    (Claude Code, Codex) run at ``picked``, else the configured effort, else
    medium. The OpenAI API takes ``picked`` as ``reasoning_effort``; other
    engines have no effort setting."""
    if transport == "cli":
        config["effort"] = (
            picked
            or config.get("effort")
            or config.get("reasoning_effort")
            or _facade().DEFAULT_EFFORT
        )
    elif engine_type in ("openai", "google") and picked:
        config["reasoning_effort"] = picked


def _as_list(made) -> list:
    if made is None:
        return []
    return list(made) if isinstance(made, list | tuple) else [made]


def _service_turn_tools(ctx: ToolContext) -> set[str]:
    """The tools a service turn is offered without loading their skill."""
    if "service_actor" not in (ctx.turn or {}):
        return set()
    from django_ergo.settings import api_settings

    provider = api_settings.SERVICE_TURN_TOOLS
    if provider is None:
        return set()
    try:
        return {str(name) for name in provider(ctx)}
    except Exception:  # noqa: BLE001
        _facade().logger.exception(
            "Could not read the service turn's tools; offering none"
        )
        return set()
