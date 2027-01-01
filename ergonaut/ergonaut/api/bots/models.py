"""Model selection, routing configuration and inference effort."""

from __future__ import annotations

from ergonaut.api import bots as _facade


def models_out(bot: _facade.Bot, user=None, session=None) -> dict:
    """The models a chat with ``bot`` can use, from the same eligibility the
    runtime enforces (``django_ergo.bots.pools``): a privacy-restricted bot
    sees only its private models; with pools configured, the active pool's
    models and tiers; otherwise every providers.yaml model."""
    from django_ergo.bots import pools

    privacy = pools.privacy_for(bot, session)
    private = _facade.private_models_out(bot)
    if bot.private_pool or privacy.restricted:
        default = bot.model_ref()
        return {
            "default": default,
            "default_engine_type": "fireworks" if bot.private_pool else "",
            "models": private,
            "private_models": private,
            "privacy": {"restricted": True, "label": privacy.label(), "policies": list(privacy.names)},
        }
    if not bot.providers.pools.legacy:
        return _facade.pool_models_out(bot, user, private, session)
    return _facade.legacy_models_out(bot, private)


def pool_models_out(bot: _facade.Bot, user, private: list[dict], session=None) -> dict:
    from django_ergo.bots import pools

    view = pools.listing(bot, session, user_id=getattr(user, "pk", None))
    active = next((p for p in view["pools"] if p["name"] == view["active"]), None)
    models = []
    if active is not None:
        for m in active["models"]:
            provider = bot.providers.providers[m["id"].partition("/")[0]]
            models.append(
                {
                    "id": m["id"],
                    "name": m["id"].partition("/")[2],
                    "label": m["label"].removesuffix("[1m]"),
                    "provider": provider.name,
                    "engine_type": provider.type,
                    "billing": m["billing"],
                    # Selectable now: the same full eligibility the server
                    # selects with (pool, grant, price, adapter, capacity).
                    "available": m["available"],
                    "configured": m.get("configured", True),
                    "status": m.get("status", ""),
                    "why": m["why"],
                }
            )
        tier_available = active.get("tier_available") or {}
        models += [
            {
                "id": f"auto/{tier}",
                "name": f"auto/{tier}",
                "label": tier,
                "provider": "auto",
                "engine_type": "auto",
                "available": bool(tier_available.get(tier, True)),
                "configured": True,
                "status": "selectable" if tier_available.get(tier, True) else "not_selectable",
                "why": "" if tier_available.get(tier, True) else "no model of this tier is selectable now",
            }
            for tier in active["tiers"]
        ]
    return {
        "default": bot.model_ref(),
        "default_engine_type": "",
        "models": models,
        "private_models": private,
        "pool": {"active": view["active"], "label": active["label"] if active else "", "mode": view["mode"]},
        "privacy": {"restricted": False, "label": "", "policies": []},
    }


def legacy_models_out(bot: _facade.Bot, private: list[dict]) -> dict:
    try:
        spec = bot.engine_spec()
        # No model in bot.yaml: the engine's own default.
        default = bot.model_ref() or str(spec.config.get("model") or getattr(bot.make_engine(), "model", ""))
        default_type = spec.engine_type
    except Exception:  # noqa: BLE001 - e.g. its API key isn't set
        default = bot.model_ref() or str(bot.definition.engine_config.get("model") or "")
        default_type = bot.definition.engine_type
    return {
        "default": default,
        "default_engine_type": default_type,
        "models": [
            {
                "id": m.id,
                "name": m.name,
                "label": (m.label or m.name).removesuffix("[1m]"),
                "provider": m.provider,
                "engine_type": bot.providers.providers[m.provider].type,
                "available": bot.providers.providers[m.provider].available,
            }
            for m in bot.providers.models()
        ]
        + [
            {
                "id": f"auto/{tier}",
                "name": f"auto/{tier}",
                "label": tier,
                "provider": "auto",
                "engine_type": "auto",
                "available": True,
            }
            for tier, refs in bot.providers.routing.tiers.items()
            if refs
        ],
        # Only for a bot its private pools list in allowed_bots; kept apart
        # from "models" so the ordinary picker never lists them.
        "private_models": private,
        "privacy": {"restricted": False, "label": "", "policies": []},
    }


def private_models_out(bot: _facade.Bot) -> list[dict]:
    """The private pool members ``bot`` may select (``personal/<alias>``)."""
    return [
        {
            "id": f"{pool.name}/{alias}",
            "name": f"{pool.name}/{alias}",
            "label": f"{alias} ({pool.name}, API-billed)",
            "provider": pool.name,
            "engine_type": pool.provider,
            "billing": "api",
            "default": alias == pool.default,
            "available": pool.enabled and bool(_facade.os.environ.get(_facade.FIREWORKS_KEY_ENV)),
        }
        for pool in [bot.private_pool]
        if pool is not None
        for alias in pool.models
    ]


def check_model(bot: _facade.Bot, model: str) -> None:
    if bot.private_pool:
        from django_ergo.bots.model_choice import MODEL, check

        try:
            check(bot, model, MODEL)
        except _facade.PolicyError as exc:
            raise _facade.HttpError(403, str(exc)) from exc
        except ValueError as exc:
            raise _facade.HttpError(400, str(exc)) from exc
    if bot.providers.is_private(model):
        try:
            bot.private_target(model)
        except _facade.PolicyError as exc:
            raise _facade.HttpError(403, str(exc)) from exc
        if not _facade.os.environ.get(_facade.FIREWORKS_KEY_ENV):
            raise _facade.HttpError(409, f"The private pool has no API key set ({_facade.FIREWORKS_KEY_ENV})")
        return
    if model.startswith("auto/") and bot.providers.knows(model):
        return
    found = bot.providers.find(model)
    if found is None:
        raise _facade.HttpError(400, f"{model!r} isn't a model in providers.yaml")
    provider, _ = found
    if not provider.available:
        raise _facade.HttpError(409, f"{provider.name} has no API key set ({provider.api_key_env})")


def bot_models(request, bot: str, session: str = ""):
    """``session``: list what that chat may use (its own pool and privacy)."""
    found = _facade.get_bot(bot, request.auth)
    chat = None
    if session:
        chat = (
            _facade.visible_sessions(request.auth).filter(id=_facade.uuid_or_404(session), bot_name=found.name).first()
        )
        if chat is None:
            raise _facade.HttpError(404, "No such chat")
    return _facade.models_out(found, request.auth, chat)


def routing_out(request) -> dict:
    from django_ergo.bots.routing import routing_report

    return {**routing_report(_facade.registry().providers), "editable": request.auth.is_superuser}


def compile_routing_text(retry: bool = False) -> None:
    """Compile the routing text in the background on a loaded bot's default engine."""
    from django_ergo.bots.routing import ensure_compiled

    bots = _facade.registry()
    bot = next(iter(bots), None)
    if bot is None:
        return
    ensure_compiled(
        bots.providers,
        lambda: bot.make_engine(model=bot.resolve_ref("auto/small", None)),
        retry=retry,
    )


def routing(request):
    """The Routing page: subscriptions against their limits, what each tier
    picks now, the routing text and recent switches (shared by every bot)."""
    return _facade.routing_out(request)


def refresh_routing(request):
    """Fetch every subscription's limits now (the Refresh button) and return the
    Routing page. A fetch that is already running isn't started twice; a failed
    one is reported in ``capacity.sync``, not as an error here."""
    from django_ergo.bots.usage_sync import sync_usage

    sync_usage(_facade.registry().providers)
    return _facade.routing_out(request)


def save_routing(request, data: _facade.RoutingIn):
    """Save this deployment's routing priorities in plain words (replacing
    routing.md) and compile them."""
    from django_ergo.conversation.models import RoutingText

    if not request.auth.is_superuser:
        raise _facade.HttpError(403, "Only an admin can change routing")
    text = data.text.strip()
    if len(text) > 4000:
        raise _facade.HttpError(400, "Keep the routing text under 4000 characters")
    saved = RoutingText.objects.first() or RoutingText()
    saved.text, saved.updated_by = text, request.auth
    saved.save()
    RoutingText.objects.exclude(pk=saved.pk).delete()
    _facade.compile_routing_text(retry=True)
    return _facade.routing_out(request)


def reset_routing(request):
    """Go back to the bot repo's routing.md."""
    from django_ergo.conversation.models import RoutingText

    if not request.auth.is_superuser:
        raise _facade.HttpError(403, "Only an admin can change routing")
    RoutingText.objects.all().delete()
    _facade.compile_routing_text(retry=True)
    return _facade.routing_out(request)


async def set_session_model(request, session_id: str, data: _facade.ModelIn):
    """Pick the model this chat's next turns use, on any engine (messages are
    stored engine-neutral). A running turn finishes on the model it started with."""
    session = await _facade.get_session(request, session_id)
    found = _facade.get_bot(session.bot_name, request.auth)
    model = data.model.strip()
    if model:
        _facade.check_model(found, model)
    from django_ergo.bots.pools import PoolRefusal

    try:
        await _facade.sync_to_async(found.pick_model)(session, model)
    except PoolRefusal as exc:
        raise _facade.HttpError(409, str(exc)) from exc
    except _facade.PolicyError as exc:
        raise _facade.HttpError(403, str(exc)) from exc
    return await _facade.sync_to_async(_facade.session_out)(session)


async def set_session_effort(request, session_id: str, data: _facade.EffortIn):
    """Pick the reasoning effort this chat's next turns use, on whichever model
    it is on. Engines without an effort setting ignore it."""
    session = await _facade.get_session(request, session_id)
    found = _facade.get_bot(session.bot_name, request.auth)
    try:
        await _facade.sync_to_async(found.pick_effort)(session, data.effort.strip())
    except ValueError as exc:
        raise _facade.HttpError(400, str(exc)) from exc
    return await _facade.sync_to_async(_facade.session_out)(session)


__all__ = [
    "models_out",
    "pool_models_out",
    "legacy_models_out",
    "private_models_out",
    "check_model",
    "bot_models",
    "routing_out",
    "compile_routing_text",
    "routing",
    "refresh_routing",
    "save_routing",
    "reset_routing",
    "set_session_model",
    "set_session_effort",
]
