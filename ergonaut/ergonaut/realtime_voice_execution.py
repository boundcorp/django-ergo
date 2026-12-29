"""Mode B normal-thread execution helpers, bounded backpressure, and privacy boundary."""

from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform
from django_ergo.bots import pools
from django_ergo.conversation.inference_policy import PRIVATE_ENGINE_TYPES, PolicyError, names_private_model
from django_ergo.conversation.models import ThreadMessage

NORMAL_RESTRICTION = (
    "Normal originating-thread execution uses this bot's existing tools, engine, "
    "task limits and normal action approvals. Voice does not approve actions; "
    "use the originating thread's normal approval controls."
)

# Bounded in-flight backpressure: at most 4 pending requests per active voice session.
MAX_INFLIGHT = 4


def inflight_count(session) -> int:
    return session.delegations.exclude(message__status__in=("answered", "failed")).count()


def request_capacity(session) -> dict:
    inflight = inflight_count(session)
    return {
        "authorized": True,
        "max_inflight": MAX_INFLIGHT,
        "inflight": inflight,
        "remaining": max(0, MAX_INFLIGHT - inflight),
    }


def budget_projection(session) -> dict:
    """Bounded projection for UI/session polling; no lifetime request cap."""
    inflight = inflight_count(session)
    return {
        "limit": None,
        "remaining": None,
        "inflight_limit": MAX_INFLIGHT,
        "inflight_count": inflight,
        "inflight": bool(inflight),
        "collecting": False,
    }


def is_private_bot(bot, chat=None) -> bool:
    """Return True if ``bot`` or ``chat`` is configured for private inference.

    Covers ``bot.definition.private``, ``bot.private_pool`` (including nested
    inherited pools), private providers/models (``personal`` / ``fireworks``),
    and ``pools.privacy_for`` / ``bot_policy_names`` restrictions.
    """
    definition = getattr(bot, "definition", None)
    if getattr(definition, "private", False):
        return True
    if getattr(bot, "private_pool", None) is not None:
        return True
    if getattr(definition, "engine_type", "") in PRIVATE_ENGINE_TYPES:
        return True
    if getattr(chat, "engine_type", "") in PRIVATE_ENGINE_TYPES:
        return True

    engine_config = getattr(definition, "engine_config", None) or {}
    configured_model = str(engine_config.get("model") or "")
    chat_model = str(getattr(chat, "model", "") or "")
    if names_private_model(configured_model) or names_private_model(chat_model):
        return True

    providers = getattr(bot, "providers", None)
    if providers is not None:
        if providers.is_private(configured_model) or providers.is_private(chat_model):
            return True
        model_ref_fn = getattr(bot, "model_ref", None)
        if callable(model_ref_fn) and providers.is_private(model_ref_fn()):
            return True

    if definition is not None and providers is not None and hasattr(providers, "pools"):
        try:
            if pools.bot_policy_names(bot):
                return True
            if chat is not None and pools.privacy_for(bot, chat).restricted:
                return True
        except PolicyError:
            return True

    return False


def initial_state(chat, user) -> dict:
    """Carry forward only conversational voice state; never inherit grants."""
    saved = chat.metadata or {}
    return {
        key: value
        for key, value in saved.get("voice_state", {}).items()
        if key in ("decisions", "constraints", "completed_steps", "current_step")
    }


def thread_updates(session, delegations) -> list[dict]:
    """Observe accepted causal work and labeled launch-thread worker observations."""
    normal = [d for d in delegations if (d.message.metadata or {}).get("voice_execution_mode") == "normal_thread"]
    if not normal:
        return []
    root = normal[0]
    rows = (
        ThreadMessage.objects.annotate(voice_root=KeyTextTransform("voice_event_id", "metadata"))
        .filter(
            Q(
                metadata__voice_session_id=str(session.pk),
                voice_root__in=session.delegations.values("event_id"),
            )
            | (
                Q(recipient_session=session.chat, metadata__has_key="worker", created_at__gte=session.created_at)
                & ~Q(metadata__has_key="voice_session_id")
            )
        )
        .exclude(voice_delegation__session=session)
        .select_related("recipient_session", "sender_session")
        .order_by("created_at", "id")[:100]
    )
    updates = []
    for row in rows:
        if row.recipient_session.user_id != session.user_id or (
            row.sender_session_id and row.sender_session.user_id != session.user_id
        ):
            continue
        observation = not (row.metadata or {}).get("voice_event_id")
        updates.append(
            {
                "event_id": (row.metadata or {}).get("voice_event_id", root.event_id),
                "update_id": f"thread:{row.pk}:{row.status}",
                "text": ("Existing launch-thread worker report: " if observation else "Thread task: ") + row.text[:500],
                "status": row.status,
                "result": row.reply_text[:4000],
                "error": row.error[:4000],
                "chat_id": str(row.recipient_session_id),
                "observation": observation,
            }
        )
    return updates
