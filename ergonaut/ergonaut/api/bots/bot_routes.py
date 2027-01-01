"""Bot discovery, details, chats and thread creation."""

from __future__ import annotations

from ergonaut.api import bots as _facade


def report_work(request, data: _facade.SpokeReportIn):
    from ergonaut.api.spoke import project_identity, sync_dev_project

    try:
        project = project_identity(
            data.repo, repo_root=data.repo_root, branch=data.branch, default_branch=data.default_branch
        )
    except ValueError as exc:
        raise _facade.HttpError(400, str(exc)) from None
    title = data.title.strip()[:200]
    with _facade.transaction.atomic():
        if data.session_id:
            # Even a superuser cannot write a different owner's spoke session.
            queryset = _facade.ConversationSession.objects.select_for_update().filter(
                pk=data.session_id, user=request.auth, metadata__spoke__isnull=False
            )
            if data.bot:
                found = _facade.get_bot(data.bot, request.auth)
                target = data.bot
                session = queryset.filter(bot_name=target).first()
                if session is None:
                    raise _facade.HttpError(404, "No owned spoke session")
            else:
                session = queryset.first()
                if session is None:
                    raise _facade.HttpError(404, "No owned spoke session")
                target = session.bot_name
                found = _facade.get_bot(target, request.auth)
        else:
            allowed = [bot for bot in _facade.registry() if _facade.may_use(bot, request.auth)]
            target = data.bot or next(
                (bot.name for bot in allowed if bot.name == "devbox"), allowed[0].name if allowed else ""
            )
            found = _facade.get_bot(target, request.auth)
            session = _facade.ConversationSession.objects.create(
                user=request.auth,
                bot_name=target,
                engine_type=found.definition.engine_type,
                transport_type="api",
                status=data.status,
                metadata={"bot_role": "thread"},
            )
        title = title or session.user_title or project["name"][:200]
        session.user_title = title
        session.status = data.status
        session.metadata = {
            **session.metadata,
            "spoke": {
                "summary": data.summary,
                "source": data.source,
                "pr_url": data.pr_url,
                "project": project,
            },
        }
        session.save(update_fields=["user_title", "status", "metadata", "updated_at"])
        try:
            _facade.set_tags(
                session,
                add=[
                    "spoke",
                    "antigravity" if data.source == "antigravity-desktop" else _facade.slugify_tag_value(data.source),
                    *(tag.strip().lower() for tag in data.tags),
                ],
                source="user",
                actor=request.auth.get_username(),
            )
        except _facade.TagError as exc:
            raise _facade.HttpError(400, str(exc)) from None
        worker, _ = _facade.Worker.objects.update_or_create(
            bot_name=target,
            function="spoke:antigravity",
            session=session,
            defaults={
                "title": title,
                "status": "completed" if data.status == "completed" else "running",
                "progress": data.summary,
                "notify": False,
                "state": {"project": project},
                "completed_at": _facade.timezone.now() if data.status == "completed" else None,
            },
        )
    synced = False
    try:
        synced = sync_dev_project(found, session)
    except Exception:
        _facade.logger.exception("Spoke project sync failed for bot %s", target)
    return {
        "session_id": str(session.id),
        "worker_id": str(worker.id),
        "bot": target,
        "status": session.status,
        "project": project,
        "dev_project_synced": synced,
    }


async def list_bots(request):
    out = []
    for bot in [b for b in _facade.registry() if _facade.may_use(b, request.auth)]:
        chats = await _facade.sync_to_async(_facade.chats_out)(bot, request.auth)
        out.append(
            {
                "name": bot.name,
                "description": bot.definition.description,
                "icon": bot.definition.icon,
                "color": bot.definition.color,
                "orchestration": bot.definition.orchestration,
                "knowledge": any(p.name == "ergo_kb" for p in bot.plugins),
                "parent": bot.parent_name,
                "root_session_id": chats[0]["session_id"],
                "chats": chats,
                "message_tags": bot.definition.message_tags.to_dict(),
                "message_tagging_enabled": bot._initial_message_tagging_enabled(),
            }
        )
    return out


def chats_out(bot: _facade.Bot, user) -> list[dict]:
    """The bot's main chat and named chats, with the user's session for each."""
    sessions = {}
    for session in (
        bot.sessions(user)
        .filter(parent__isnull=True, metadata__bot_role__in=list(_facade.roles.TOP))
        .exclude(status="completed")
        .order_by("created_at")
    ):
        sessions.setdefault((session.metadata or {}).get("chat") or "main", str(session.id))
    return [
        {"name": name, "description": chat.description, "session_id": sessions.get(name)}
        for name, chat in bot.definition.chats.items()
        if not chat.retired
    ]


def search_sessions(request, q: str = ""):
    """Search titles and the latest 100 messages in the 500 newest accessible sessions."""
    q = q.strip()
    if not q:
        return []
    if len(q) > 200:
        raise _facade.HttpError(400, "Search query is too long")

    allowed_bots = [bot.name for bot in _facade.registry() if _facade.may_use(bot, request.auth)]
    visible = _facade.visible_sessions(request.auth).filter(user=request.auth, bot_name__in=allowed_bots)
    recent_sessions = visible.order_by("-created_at", "-pk").values("pk")[:500]
    oldest_recent_line = (
        _facade.SessionMessage.objects.filter(session_id=_facade.OuterRef("pk"))
        .order_by("-sequence")
        .values("sequence")[99:100]
    )

    # Search the same effective title that is displayed, including default titles.
    title = _facade.Coalesce(
        _facade.NullIf("user_title", _facade.Value("")),
        _facade.NullIf(_facade.KeyTextTransform("title", "metadata"), _facade.Value("")),
        _facade.Case(
            _facade.When(metadata__bot_role="main", then=_facade.Value("Main")),
            default=_facade.Value("Thread"),
            output_field=_facade.CharField(),
        ),
        output_field=_facade.CharField(),
    )
    matches = (
        _facade.MessageBlock.objects.filter(
            message__session_id=_facade.OuterRef("pk"),
            message__sequence__gte=_facade.OuterRef("search_min_line"),
            block_type="text",
            text__icontains=q,
        )
        .order_by("-message__sequence", "-sequence", "-pk")
        .annotate(
            excerpt=_facade.Substr(
                "text",
                _facade.Greatest(
                    _facade.StrIndex(_facade.Lower("text"), _facade.Value(q.lower())) - _facade.Value(60),
                    _facade.Value(1),
                ),
                180,
            )
        )
        .values("excerpt")[:1]
    )
    rows = (
        visible.annotate(
            search_min_line=_facade.Coalesce(_facade.Subquery(oldest_recent_line), _facade.Value(-2147483648))
        )
        .annotate(
            search_title=title,
            search_snippet=_facade.Case(
                _facade.When(pk__in=_facade.Subquery(recent_sessions), then=_facade.Subquery(matches))
            ),
            search_line=_facade.Case(
                _facade.When(
                    pk__in=_facade.Subquery(recent_sessions), then=_facade.Subquery(matches.values("message__sequence"))
                )
            ),
        )
        .filter(_facade.Q(search_title__icontains=q) | _facade.Q(search_snippet__isnull=False))
        .annotate(
            title_match=_facade.Case(
                _facade.When(search_title__icontains=q, then=_facade.Value(0)), default=_facade.Value(1)
            )
        )
        .order_by("title_match", "-updated_at", "pk")[:50]
    )
    return [
        {
            "id": str(session.id),
            "title": _facade.roles.title(session),
            "bot": session.bot_name,
            "resolved": session.status == "completed",
            "last_activity": session.updated_at,
            "snippet": session.search_snippet or "",
            "line": session.search_line,
        }
        for session in rows
    ]


def list_sessions(
    request,
    bot: str = "",
    q: str = "",
    status: str = "",
    tag: list[str] = _facade.Query(default=[]),  # noqa: B008
):
    qs = _facade.navigation_sessions(request.auth)
    if isinstance(tag, _facade.Param):
        tag = []
    if bot:
        qs = qs.filter(bot_name=bot)
    if status:
        qs = qs.filter(status=status)
    if tag:
        try:
            qs = _facade.filter_sessions(qs, tag)
        except _facade.TagError as exc:
            raise _facade.HttpError(400, str(exc)) from None
    if q:
        qs = qs.filter(
            _facade.Q(messages__content_blocks__text__icontains=q)
            | _facade.Q(user_title__icontains=q)
            | (_facade.Q(user_title__isnull=True) & _facade.Q(metadata__title__icontains=q))
        ).distinct()
    with _facade.request_phase("sidebar"):
        rows = _facade.attach_attention(
            _facade.attach_prs(list(_facade.with_open_counts(qs).order_by("-updated_at")[:200]))
        )
        return [_facade.session_out(s) for s in rows]


def list_active_workers(request):
    """Every queued or running worker visible to this user, for the shell status control."""
    from django_ergo.bots.workers import describe

    rows = (
        _facade.Worker.objects.filter(
            session__in=_facade.visible_sessions(request.auth), status__in=["queued", "running"]
        )
        .select_related("session")
        .order_by("created_at")
    )
    return [{**describe(worker), "session_id": str(worker.session_id)} for worker in rows]


async def open_root(request, bot: str):
    """The user's main chat (the endpoint keeps its old name)."""
    session = await _facade.get_bot(bot, request.auth).main_session(request.auth)
    session.user = request.auth
    return _facade.session_out(session)


async def open_chat(request, bot: str, name: str):
    """Open (creating on first use) the main chat or a named chat."""
    found = _facade.get_bot(bot, request.auth)
    if name != "main" and name not in found.definition.chats:
        raise _facade.HttpError(404, f"{bot} has no chat named {name!r}")
    session = await found.chat_session(request.auth, name)
    session.user = request.auth
    return _facade.session_out(session)


def _tools_and_skills(bot: _facade.Bot, user) -> dict:
    skills = _facade.skills_out(bot, user)
    tools = [tool for skill in skills for tool in skill["tools"]]
    return {"skills": skills, "tools": tools}


def skills_out(bot: _facade.Bot, user) -> list[dict]:
    """Every skill the bot can load, with its tools and where it loads from the start."""
    from django_ergo.bots.skillset import SkillSet
    from django_ergo.conversation.adapters import ClaudeToolAdapter

    probe = _facade.ConversationSession(bot_name=bot.name, user=user, metadata={"bot_role": "main"})
    skillset = SkillSet(bot.tool_context(probe), bot.skill_defs)
    always = {name: [] for name in skillset.skills}
    for chat in bot.definition.chats.values():
        for name in SkillSet(bot.tool_context(probe), bot.skill_defs, always=set(chat.skills)).always:
            always.setdefault(name, []).append(chat.name)
    for name in SkillSet(bot.tool_context(probe), bot.skill_defs, always=set(bot.definition.thread_skills)).always:
        always.setdefault(name, []).append("threads")
    out = []
    for name, skill in skillset.skills.items():
        tools = []
        for toolkit in skillset.toolkits_of(name):
            for schema in toolkit.get_tools_schema(ClaudeToolAdapter()):
                tools.append(
                    {
                        "name": schema["name"],
                        "description": schema.get("description", ""),
                        "requires_approval": bool(toolkit.requires_approval(schema["name"])),
                    }
                )
        if not tools and not skill.instructions:
            continue
        out.append(
            {
                "name": name,
                "description": skill.description,
                "body": skill.instructions,
                "source": skill.source,
                "tools": tools,
                "always_in": always.get(name, []),
            }
        )
    return out


async def bot_detail(request, bot: str):
    found = _facade.get_bot(bot, request.auth)
    chats = await _facade.sync_to_async(_facade.chats_out)(found, request.auth)
    definition = found.definition
    try:
        spec = found.engine_spec()
        engine, model = spec.engine_type, str(spec.config.get("model") or "")
    except Exception:  # noqa: BLE001 - e.g. its API key isn't set
        engine, model = definition.engine_type, str(definition.engine_config.get("model") or "")
    return {
        "name": found.name,
        "description": definition.description,
        "icon": definition.icon,
        "color": definition.color,
        "orchestration": definition.orchestration,
        "knowledge": any(p.name == "ergo_kb" for p in found.plugins),
        "parent": found.parent_name,
        "root_session_id": chats[0]["session_id"],
        "chats": chats,
        "engine": engine,
        "model": model,
        "timezone": definition.timezone,
        "folder": str(definition.root_dir or ""),
        "instructions": definition.instructions,
        "plugins": [type(p).__name__ for p in found.plugins],
        "manages_repo": found.plugin("bot_management") is not None,
        "schedules": _facade.schedules_out(found, request.auth),
        "jobs": await _facade.sync_to_async(_facade.jobs_out)(found),
        "tables": await _facade.sync_to_async(_facade.tables_out)(found),
        "pages": _facade.pages_out(found),
        "tags": _facade.tag_hints_for(found).to_dict(),
        "message_tags": found.definition.message_tags.to_dict(),
        "message_tagging_enabled": found._initial_message_tagging_enabled(),
        **await _facade.sync_to_async(_facade._tools_and_skills)(found, request.auth),
    }


async def bot_tag_hints(request, bot: str):
    """Optional tag autocomplete hints from bot.yaml / ergonaut.yaml."""
    found = _facade.get_bot(bot, request.auth)
    return _facade.tag_hints_for(found).to_dict()


async def bot_message_tags(request, bot: str):
    """Closed YAML-defined message tag catalog and default enabled flag for ``bot``."""
    found = _facade.get_bot(bot, request.auth)
    return {
        "message_tags": found.definition.message_tags.to_dict(),
        "message_tagging_enabled": found._initial_message_tagging_enabled(),
    }


async def new_thread(request, bot: str, data: _facade.NewThreadIn):
    found = _facade.get_bot(bot, request.auth)
    if not found.definition.orchestration:
        raise _facade.HttpError(409, f"{bot} has threads turned off (orchestration: false)")
    root = await found.root_session(request.auth)
    title = data.title.strip() or _facade.provisional_title(data.message)
    model = data.model.strip()
    if model:
        _facade.check_model(found, model)
    session = await found.create_session(
        request.auth, parent=root, title=title, metadata={"model": model} if model else None
    )
    session.user = request.auth
    if data.message.strip() and not data.title.strip():
        from ergonaut.apps.bots.tasks import queue_thread_naming

        await _facade.sync_to_async(queue_thread_naming)(str(session.id), data.message)
    return _facade.session_out(session)


def provisional_title(message: str) -> str:
    words = message.split()
    return " ".join(words[:6]) + ("…" if len(words) > 6 else "") if words else ""


__all__ = [
    "report_work",
    "list_bots",
    "chats_out",
    "search_sessions",
    "list_sessions",
    "list_active_workers",
    "open_root",
    "open_chat",
    "_tools_and_skills",
    "skills_out",
    "bot_detail",
    "bot_tag_hints",
    "bot_message_tags",
    "new_thread",
    "provisional_title",
]
