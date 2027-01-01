"""Page rendering and authenticated bot actions."""

from __future__ import annotations

from ergonaut.api import bots as _facade


def page_response(html: str, *, sandboxed: bool) -> _facade.HttpResponse:
    response = _facade.HttpResponse(html, content_type="text/html; charset=utf-8")
    response["Cache-Control"] = "no-store"
    response["X-Frame-Options"] = "SAMEORIGIN"  # shown in the chat's page viewer
    if sandboxed:
        response["Content-Security-Policy"] = _facade.SANDBOXED
    return response


def render_or_error(bot: _facade.Bot, source: str, user, title: str, **page) -> str:
    from django_ergo.bots.pages import PageError, error_page, render_page

    try:
        return render_page(bot, source, user=user, title=title, **page)
    except PageError as exc:
        return error_page(str(exc), title)


def record_page_action(
    bot_name: str, name: str, data: _facade.PageActionIn, user, session, started: float, **outcome
) -> None:
    from ergonaut.apps.bots.models import PageActionCall

    PageActionCall.objects.create(
        bot=bot_name,
        action=name,
        user=user,
        session=session,
        page=data.page[:500],
        args=data.args if isinstance(data.args, dict) else {},
        duration_ms=int((_facade.time.monotonic() - started) * 1000),
        **outcome,
    )


def page_title(page: str) -> str:
    """A readable page label for a message handed to a bot."""
    from pathlib import PurePosixPath

    name = PurePosixPath(page).stem if page.endswith(".jhtml") else ""
    return name.replace("_", " ").replace("-", " ").title() or "this"


def ask_page_action(bot: _facade.Bot, args: _facade.Any, user, page: str) -> dict:
    """Send a page request through the same queue as a user chat message."""
    from django_ergo.bots.page_actions import PageActionError

    if not isinstance(args, dict):
        raise PageActionError(400, "args must be an object")
    text = args.get("text")
    chat = args.get("chat", "main")
    if not isinstance(text, str) or not text.strip():
        raise PageActionError(400, "ergo.ask: text must be a non-empty string")
    if not isinstance(chat, str):
        raise PageActionError(400, "ergo.ask: chat must be string")
    unknown = set(args) - {"text", "chat"}
    if unknown:
        raise PageActionError(400, f"ergo.ask: unknown argument(s) {', '.join(sorted(unknown))}")
    text = f"From the {_facade.page_title(page)} page: {text.strip()}"
    if chat == "new":
        parent = _facade.async_to_sync(bot.main_session)(user)
        target = _facade.async_to_sync(bot.create_session)(
            user, parent=parent, title=_facade.provisional_title(args["text"])
        )
        chat_label = target.metadata.get("title") or "new thread"
    elif chat == "main":
        target = _facade.async_to_sync(bot.main_session)(user)
        chat_label = "main"
    else:
        if chat not in bot.definition.chats:
            raise PageActionError(400, f"{bot.name} has no chat named {chat!r}")
        target = _facade.async_to_sync(bot.chat_session)(user, chat)
        chat_label = chat
    author_user_id = str(user.pk) if user is not None and getattr(user, "pk", None) is not None else None
    _facade.queue_message(target.id, text, [], author_user_id=author_user_id)
    return {
        "session_id": str(target.id),
        "chat": chat_label,
        "message": f"Sent to {chat_label}",
    }


def run_page_action(bot: _facade.Bot, name: str, data: _facade.PageActionIn, user, session) -> dict:
    """Run one page action call (in a worker thread: it may take a while) and record it."""
    from django.db import connections
    from django_ergo.bots.page_actions import PageActionError, call_page_action

    started = _facade.time.monotonic()
    try:
        try:
            if name == "ergo.ask":
                result = _facade.ask_page_action(bot, data.args, user, data.page[:500])
                _facade.record_page_action(bot.name, name, data, user, session, started, result=result)
                return {"result": result}
            outcome = call_page_action(
                bot,
                name,
                data.args,
                user=user,
                session=session,
                page=data.page[:500] or None,
                approval=data.approval,
            )
        except PageActionError as exc:
            if exc.ran:
                _facade.record_page_action(bot.name, name, data, user, session, started, error=exc.message)
            raise _facade.HttpError(exc.status, exc.message) from exc
        if outcome.needs_approval:
            return {"needs_approval": True, "preview": outcome.preview, "approval": outcome.approval}
        _facade.record_page_action(
            bot.name, name, data, user, session, started, result=outcome.result, approved=outcome.approved
        )
        return {"result": outcome.result}
    finally:
        connections.close_all()  # this worker thread's own connection


async def page_action_call(request, bot: str, name: str, data: _facade.PageActionIn):
    """Run one of the bot's page actions (``@page_action``) as the signed-in user, for a page
    shown in the web app. Answers ``{"result": {...}}``, or ``{"needs_approval": true, "preview",
    "approval"}`` for an action that wants the viewer's confirmation first: repeat the call with
    that ``approval`` token. Runs in the request, for at most ``page_actions.TIMEOUT_SECONDS``."""
    from django_ergo.bots import page_actions

    found = _facade.get_bot(bot, request.auth)
    session = None
    if data.session_id:
        session = (
            await _facade.visible_sessions(request.auth)
            .filter(id=_facade.uuid_or_404(data.session_id), bot_name=bot)
            .afirst()
        )
        if session is None:
            raise _facade.HttpError(404, "No such session")
    work = _facade.sync_to_async(_facade.run_page_action, thread_sensitive=False)(
        found, name, data, request.auth, session
    )
    try:
        return await _facade.asyncio.wait_for(work, page_actions.TIMEOUT_SECONDS)
    except TimeoutError:
        # The thread can't be stopped: it records the call when it finishes.
        raise _facade.HttpError(
            504, f"{name} took longer than {page_actions.TIMEOUT_SECONDS} s; start a task with ctx.tasks instead"
        ) from None


def author_avatar(request, kind: str, ref: str):
    """An external message author's picture (a Telegram user's profile photo)."""
    from django_ergo.conversation.models import AuthorProfile

    row = AuthorProfile.objects.filter(kind=kind, ref=ref).values("avatar", "avatar_type").first()
    if not row or not row["avatar"]:
        raise _facade.HttpError(404, "No picture")
    response = _facade.HttpResponse(bytes(row["avatar"]), content_type=row["avatar_type"] or "image/jpeg")
    response["Cache-Control"] = "private, max-age=3600"
    return response


__all__ = [
    "page_response",
    "render_or_error",
    "record_page_action",
    "page_title",
    "ask_page_action",
    "run_page_action",
    "page_action_call",
    "author_avatar",
]
