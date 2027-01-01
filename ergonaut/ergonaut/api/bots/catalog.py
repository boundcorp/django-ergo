"""Bot lookup, schedules, tables and configured resources."""

from __future__ import annotations

from ergonaut.api import bots as _facade


def registry():
    found = _facade.webhooks.get_registry()
    if found is None:
        raise _facade.HttpError(503, "No bots are loaded")
    return found


def schedules_out(bot: _facade.Bot, user) -> list[dict]:
    """The bot's schedules and their steps, with the next run in the viewer's timezone."""
    from django.utils import timezone
    from django_ergo.bots.schedules import local_now

    out = []
    for schedule in bot.definition.schedules:
        now = local_now(bot, user, timezone.now(), schedule)
        upcoming = schedule.cron.next_after(now) if schedule.enabled else None
        out.append(
            {
                "name": schedule.name,
                "id": schedule.key,
                "continuity": schedule.continuity,
                "continuity_runs": schedule.continuity_runs,
                "cron": schedule.cron.expression,
                "users": list(schedule.users),
                "enabled": schedule.enabled,
                "timezone": schedule.timezone,
                "next_run": upcoming.isoformat() if upcoming else None,
                "actions": [
                    {
                        "kind": a.kind,
                        "message": a.message,
                        "to": a.to,
                        "thread_title": a.thread_title,
                        "thread_in": a.thread_in,
                        "run": f"{a.path}:{a.function}" if a.path else a.function,
                        "save_as": a.save_as,
                        "expression": a.expression,
                        "llm": a.llm,
                        "args": a.args,
                    }
                    for a in schedule.actions
                ],
            }
        )
    return out


def tables_out(bot: _facade.Bot) -> list[dict]:
    """The bot's tables with row counts (a table not migrated yet shows rows=None)."""
    out = []
    for model in bot.tables:
        try:
            rows = model.objects.count()
        except Exception:  # noqa: BLE001 — e.g. the migration hasn't run yet
            rows = None
        doc = (model.__doc__ or "").strip()
        out.append({"name": model.__name__, "description": doc.splitlines()[0] if doc else "", "rows": rows})
    return out


def bot_table(bot_name: str, table: str, user):
    bot = _facade.get_bot(bot_name, user)
    try:
        return bot.table(table)
    except LookupError as e:
        raise _facade.HttpError(404, str(e)) from e


def _cell(value):
    from datetime import date, datetime
    from decimal import Decimal

    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def table_rows(  # noqa: PLR0913
    request, bot_name: str, table: str, page: int = 1, page_size: int = 50, order: str = "", q: str = ""
):
    """Browse a bot table: one page of rows, sorted by ``order`` (a field, "-" for descending),
    filtered by ``q`` (contained in any text field)."""
    from django.db import models

    model = _facade.bot_table(bot_name, table, request.auth)
    fields = [f for f in model._meta.concrete_fields]  # noqa: SLF001
    names = [f.name for f in fields]
    qs = model.objects.all()
    if q.strip():
        text = [f.name for f in fields if isinstance(f, models.CharField | models.TextField)]
        match = _facade.Q()
        for name in text:
            match |= _facade.Q(**{f"{name}__icontains": q.strip()})
        qs = qs.filter(match) if text else qs.none()
    if order.lstrip("-") in names:
        qs = qs.order_by(order, "-pk")
    size = max(1, min(int(page_size), _facade.MAX_TABLE_PAGE))
    count = qs.count()
    start = (max(1, int(page)) - 1) * size
    rows = [
        {name: _facade._cell(getattr(obj, f.attname)) for name, f in zip(names, fields, strict=True)}
        for obj in qs[start : start + size]
    ]
    return {
        "table": model.__name__,
        "description": (model.__doc__ or "").strip().splitlines()[0] if model.__doc__ else "",
        "fields": [{"name": f.name, "type": f.get_internal_type()} for f in fields],
        "count": count,
        "page": max(1, int(page)),
        "page_size": size,
        "rows": rows,
    }


def pages_out(bot: _facade.Bot) -> list[dict]:
    """Bot-folder pages pinned in any chat, plus any other .jhtml files under pages/."""
    from django_ergo.bots.pages import bot_file

    paths = [p for chat in bot.definition.chats.values() for p in chat.pins]
    root = bot.definition.root_dir
    if root is not None and (root / "pages").is_dir():
        paths += [str(p.relative_to(root)) for p in sorted((root / "pages").rglob("*.jhtml"))]
    seen = list(dict.fromkeys(paths))
    return [{"path": p, "url": f"/api/bots/{bot.name}/files/{p}", "exists": bot_file(bot, p) is not None} for p in seen]


def jobs_out(bot: _facade.Bot) -> list[dict]:
    """The bot's latest background jobs (schedule run steps, tasks)."""
    from django_ergo.conversation.models import BotJob

    return [
        {
            "id": job.id,
            "name": job.name,
            "target": job.target,
            "status": job.status,
            "error": job.error,
            "result": job.result,
            "created_at": job.created_at,
            "completed_at": job.completed_at,
        }
        # Saved Telegram updates show only when they did not go through.
        for job in BotJob.objects.filter(bot_name=bot.name).exclude(target="plugin:telegram", status="completed")[:20]
    ]


def get_bot(name: str, user=None) -> _facade.Bot:
    bots = _facade.registry()
    if name not in bots or not _facade.may_use(bots.get(name), user):
        raise _facade.HttpError(404, f"No bot {name!r}")
    return bots.get(name)


def require_admin_for_risky_tools(bot: _facade.Bot, user) -> None:
    """Shell, Orca and repo tools act on the host: only an admin may approve them."""
    if not user.is_superuser and any(bot.plugin(name) for name in _facade.ADMIN_ONLY_PLUGINS):
        raise _facade.HttpError(403, "Only an admin can approve this bot's tools")


def uuid_or_404(value: str, what: str = "session") -> str:
    try:
        return str(_facade.uuid.UUID(str(value)))
    except ValueError:
        raise _facade.HttpError(404, f"No such {what}") from None


def bot_kbs(bot: _facade.Bot) -> list[dict]:
    """The knowledge bases attached to ``bot`` through its ergo_kb plugins."""
    found = []
    for index, plugin in enumerate(p for p in bot.plugins if p.name == "ergo_kb"):
        folder = getattr(plugin, "folder", None)
        if folder is not None:
            root = folder.root_article()
            articles = [
                {"path": a.path, "title": a.title, "root": root is not None and a.path == root.path}
                for a in folder.articles()
            ]
            articles.sort(key=lambda a: (not a["root"], a["path"]))
            found.append(
                {
                    "id": f"folder-{index}",
                    "name": folder.root.name,
                    "kind": "folder",
                    "location": str(folder.root),
                    "articles": articles,
                    "_source": folder,
                }
            )
        for kb in plugin.knowledgebases():
            found.append(
                {
                    "id": str(kb.id),
                    "name": kb.name,
                    "kind": "database",
                    "location": kb.description,
                    "articles": [
                        {"path": str(a.id), "title": a.title}
                        for a in kb.articles.order_by("hierarchy_code", "title")[:2000]
                    ],
                    "_source": kb,
                }
            )
    return found


def list_kbs(request, bot: str):
    return _facade.bot_kbs(_facade.get_bot(bot, request.auth))


def read_kb_article(request, bot: str, kb_id: str, path: str):
    kb = next((k for k in _facade.bot_kbs(_facade.get_bot(bot, request.auth)) if k["id"] == kb_id), None)
    if kb is None:
        raise _facade.HttpError(404, "No such knowledge base")
    source = kb["_source"]
    if kb["kind"] == "folder":
        try:
            article = source.read(path)
        except (ValueError, FileNotFoundError, OSError) as e:
            raise _facade.HttpError(404, str(e)) from e
        return {"path": article.path, "title": article.title, "body": article.body}
    article = source.articles.filter(id=int(path)).first() if str(path).isdigit() else None
    if article is None:
        raise _facade.HttpError(404, "No such article")
    return {"path": str(article.id), "title": article.title, "body": article.content or ""}


__all__ = [
    "registry",
    "schedules_out",
    "tables_out",
    "bot_table",
    "_cell",
    "table_rows",
    "pages_out",
    "jobs_out",
    "get_bot",
    "require_admin_for_risky_tools",
    "uuid_or_404",
    "bot_kbs",
    "list_kbs",
    "read_kb_article",
]
