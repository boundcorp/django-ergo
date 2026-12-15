"""Fresh subscription evidence for tests that launch coding agents.

A coding launch is admitted only on a configured subscription CLI with a
healthy login and fresh quota windows (docs/subscription-launch-policy.md);
no native CLI default runs unchecked. Tests about agent lifecycle (questions,
replies, mail, stop) state that precondition here, explicitly, instead of
relying on a manager default. Routing policy itself is tested elsewhere.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from uuid import uuid4

CONFIG = {
    "providers": {
        "claude": {
            "type": "claude",
            "transport": "cli",
            "models": ["claude-sonnet-5-5"],
        },
        "chatgpt": {
            "type": "openai",
            "transport": "cli",
            "models": ["gpt-5.3-codex"],
        },
    },
    "agents": {
        "medium": [
            {"agent": "claude", "provider": "claude", "model": "claude-sonnet-5-5"},
            {"agent": "codex", "provider": "chatgpt", "model": "gpt-5.3-codex"},
        ]
    },
}


# A deployment with only a ChatGPT subscription: automatic selection is codex.
CODEX_ONLY = {
    "providers": {"chatgpt": CONFIG["providers"]["chatgpt"]},
    "agents": {"medium": [CONFIG["agents"]["medium"][1]]},
}


def fresh_usage(*providers: str, now: float | None = None) -> None:
    """Fresh, behind-pace weekly and five-hour windows for each provider."""
    from django_ergo.bots.routing import record_usage_windows

    now = time.time() if now is None else now
    for name in providers:
        record_usage_windows(
            name,
            {
                "weekly": {"used": 10, "resets_at": now + 3 * 86400},
                "five_hour": {"used": 1, "resets_at": now + 4 * 3600},
            },
        )


def fresh_usage_snapshot(*providers: str, now: float | None = None):
    """The ``routing.current_usage()`` value fresh_usage would record, without
    the database (for tests that mock ``current_usage``)."""
    from django_ergo.bots import routing

    now = time.time() if now is None else now
    usage = routing._Usage()
    for name in providers:
        for window, used, resets_at in (
            ("weekly", 10, now + 3 * 86400),
            ("five_hour", 1, now + 4 * 3600),
        ):
            usage.setdefault(name, {})[window] = float(used)
            usage.windows.setdefault(name, {})[window] = {
                "used": used,
                "resets_at": resets_at,
                "observed_at": now,
            }
    return usage


def subscribe(monkeypatch, config: dict | None = None, *, record: bool = True):
    """Every bot sees these subscription CLIs, logged in, with fresh usage
    (``record=False`` leaves the usage rows to a test with database access)."""
    from django_ergo.bots.providers import Providers
    from django_ergo.bots.runtime import Bot

    configured = Providers.from_dict(config or CONFIG)
    monkeypatch.setattr(Bot, "providers", property(lambda _self: configured))
    monkeypatch.setattr("django_ergo.bots.routing.coding_login_error", lambda _: "")
    if record:
        fresh_usage(*configured.providers)
    return configured


@contextmanager
def admitted_launch(bot_name: str, agent: str, model: str = "", effort: str = ""):
    """Run manager internals inside an owned, admitted launch journal attempt,
    as ``agents.start`` does (internal dispatch refuses anything else)."""
    from django.contrib.auth import get_user_model

    from django_ergo.bots import agent_launches
    from django_ergo.conversation.models import AgentLaunch
    from django_ergo.conversation.models import ConversationSession

    user = get_user_model().objects.create(username=f"launch-{uuid4().hex[:8]}")
    session = ConversationSession.objects.create(user=user, bot_name=bot_name)
    attempt = str(uuid4())
    intent = AgentLaunch.objects.create(
        session=session,
        bot_name=bot_name,
        key=f"test-{uuid4().hex}",
        spec_hash="test",
        evidence={"active_attempt_id": attempt},
        watch_state={
            "dispatch_receipt": {
                "guard_outcome": "admitted",
                "selected": {"agent": agent, "model": model, "effort": effort},
            }
        },
    )
    token = agent_launches._current.set(
        agent_launches._ActiveLaunch(intent.pk, attempt, f"ergo-ws-{attempt[:8]}")
    )
    try:
        yield intent
    finally:
        agent_launches._current.reset(token)
