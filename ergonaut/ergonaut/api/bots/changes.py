"""Bot folder browsing and repository change management."""

from __future__ import annotations

from ergonaut.api import bots as _facade


def bot_root(bot_name: str, user):
    if not user.is_superuser:
        raise _facade.HttpError(403, "Only an admin can browse a bot's files")
    root = _facade.get_bot(bot_name, user).definition.root_dir
    if root is None:
        raise _facade.HttpError(404, "This bot has no folder")
    return root.resolve()


def hidden(relative) -> bool:
    """Secrets never show: .env files and anything named like a secret file."""
    name = relative.name.lower()
    return name.startswith(".env") or name.endswith((".pem", ".key")) or "secret" in name


def shown(relative) -> bool:
    return not _facade.hidden(relative) and not any(part in _facade.TREE_SKIP_DIRS for part in relative.parts[:-1])


def proposal_view(bot_name: str, user, version: str):
    """The bot_management plugin holding ``version`` of this bot's folder, and the folder's
    path inside the repository ("" when the bot is the repository root)."""
    from pathlib import Path

    root = _facade.bot_root(bot_name, user)
    _, plugin = _facade.change_manager(bot_name, user)
    try:
        prefix = root.relative_to(plugin.repo)
    except ValueError:
        raise _facade.HttpError(404, "This bot's folder isn't in its manager's repository") from None
    if version != "draft" and not version.startswith("pr-"):
        raise _facade.HttpError(400, "version is live, draft or pr-<number>")
    return plugin, Path(prefix) if str(prefix) != "." else Path()


def in_folder(prefix, repo_path: str):
    """``repo_path`` relative to the bot folder, or None if it's outside."""
    from pathlib import Path

    path = Path(repo_path)
    if prefix == Path():
        return path
    return path.relative_to(prefix) if path.is_relative_to(prefix) else None


def bot_tree(request, bot_name: str, version: str = "live"):
    """Every file in the bot folder (sub-bots included), live or in a proposal, with what changed."""
    import os
    from pathlib import Path

    root = _facade.bot_root(bot_name, request.auth)
    if version != "live":
        plugin, prefix = _facade.proposal_view(bot_name, request.auth, version)
        try:
            paths, changed = plugin.version_files(version)
        except ValueError as e:
            raise _facade.HttpError(400, str(e)) from e
        files = []
        for repo_path in sorted(set(paths) | set(changed)):
            relative = _facade.in_folder(prefix, repo_path)
            if relative is None or not _facade.shown(relative):
                continue
            files.append({"path": str(relative), "size": 0, "status": changed.get(repo_path, "")})
        return {"files": files[: _facade.MAX_TREE_FILES], "truncated": len(files) > _facade.MAX_TREE_FILES}
    files = []
    for directory, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _facade.TREE_SKIP_DIRS)
        for name in sorted(names):
            path = Path(directory) / name
            relative = path.relative_to(root)
            if _facade.hidden(relative) or path.is_symlink():
                continue
            files.append({"path": str(relative), "size": path.stat().st_size, "status": ""})
            if len(files) >= _facade.MAX_TREE_FILES:
                return {"files": files, "truncated": True}
    return {"files": files, "truncated": False}


def as_text(data: bytes | None) -> str | None:
    if data is None or len(data) > _facade.MAX_SOURCE_BYTES or b"\0" in data[:8000]:
        return None
    return data.decode("utf-8", "replace")


def bot_source(request, bot_name: str, path: str, version: str = "live"):
    """One file of the bot folder: its text, or (for images and other binaries) where to see it.
    For a proposal, also the diff against the live file."""
    import difflib

    from django_ergo.bots.pages import bot_file
    from django_ergo.conversation.attachments import guess_media_type

    root = _facade.bot_root(bot_name, request.auth)
    target = (root / path).resolve()
    relative = target.relative_to(root) if target.is_relative_to(root) else None
    if relative is None or not _facade.shown(relative):
        raise _facade.HttpError(404, "No such file")
    media_type = guess_media_type(target.name)
    if version != "live":
        plugin, prefix = _facade.proposal_view(bot_name, request.auth, version)
        repo_path = str(prefix / relative)
        try:
            new = plugin.version_read(version, repo_path)
        except ValueError as e:
            raise _facade.HttpError(400, str(e)) from e
        old = plugin.live_read(repo_path)
        if new is None and old is None:
            raise _facade.HttpError(404, "No such file")
        new_text, old_text = _facade.as_text(new), _facade.as_text(old)
        diff = ""
        if new != old and (new is None or new_text is not None) and (old is None or old_text is not None):
            diff = "".join(
                difflib.unified_diff(
                    (old_text or "").splitlines(keepends=True),
                    (new_text or "").splitlines(keepends=True),
                    f"live/{relative}" if old is not None else "/dev/null",
                    f"{version}/{relative}" if new is not None else "/dev/null",
                )
            )
        return {
            "path": str(relative),
            "size": len(new or b""),
            "media_type": media_type,
            "text": new_text,
            "url": "",
            "deleted": new is None,
            "diff": diff,
        }
    if not target.is_file() or target.is_symlink():
        raise _facade.HttpError(404, "No such file")
    text = _facade.as_text(target.read_bytes()) if target.stat().st_size <= _facade.MAX_SOURCE_BYTES else None
    url = f"/api/bots/{bot_name}/files/{relative}" if bot_file(_facade.registry().get(bot_name), str(relative)) else ""
    return {
        "path": str(relative),
        "size": target.stat().st_size,
        "media_type": media_type,
        "text": text,
        "url": url,
        "deleted": False,
        "diff": "",
    }


def bot_proposals(request, bot_name: str):
    """Proposed versions of this bot's folder: the unpublished draft and open pull requests
    that touch it."""
    from pathlib import Path

    _facade.bot_root(bot_name, request.auth)
    try:
        manager, plugin = _facade.change_manager(bot_name, request.auth)
    except _facade.HttpError:
        return {"managed_by": "", "proposals": []}
    _, prefix = _facade.proposal_view(bot_name, request.auth, "draft")
    out = []
    try:
        _, changed = plugin.version_files("draft")
        mine = {str(r): s for p, s in changed.items() if (r := _facade.in_folder(prefix, p)) is not None}
        if mine:
            out.append({"version": "draft", "title": "Unpublished changes", "number": None, "url": "", "changed": mine})
        if plugin.mode == "propose_pr":
            for pr in plugin.pull_requests():
                files = [f.get("path", "") for f in pr.get("files") or []]
                touched = [str(r) for p in files if (r := _facade.in_folder(prefix, p)) is not None]
                if touched or prefix == Path():
                    out.append(
                        {
                            "version": f"pr-{pr['number']}",
                            "title": pr.get("title", ""),
                            "number": pr["number"],
                            "url": pr.get("url", ""),
                            "changed": dict.fromkeys(touched, "M"),
                        }
                    )
    except (ValueError, OSError) as e:
        return {"managed_by": manager.name, "proposals": out, "error": str(e)}
    return {"managed_by": manager.name, "proposals": out}


def change_manager(bot: str, user=None):
    """The bot_management plugin that maintains ``bot``'s repo (its own, or a parent's)."""
    found = _facade.get_bot(bot, user)
    seen = set()
    current = found
    while current is not None and current.name not in seen:
        seen.add(current.name)
        plugin = current.plugin("bot_management")
        if plugin is not None:
            return current, plugin
        current = _facade.registry().get(current.parent_name) if current.parent_name in _facade.registry() else None
    raise _facade.HttpError(404, f"No bot manages {bot}'s repository (bot_management plugin)")


def require_admin(request):
    if not request.auth.is_superuser:
        raise _facade.HttpError(403, "Only an admin can merge or close changes")


def bot_changes(request, bot: str):
    manager, plugin = _facade.change_manager(bot, request.auth)
    out = {
        "managed_by": manager.name,
        "repo": str(plugin.repo),
        "mode": plugin.mode,
        "draft_diff": "",
        "pull_requests": [],
    }
    try:
        out["draft_diff"] = plugin.draft_diff()
        if plugin.mode == "propose_pr":
            out["pull_requests"] = [
                {
                    "number": pr["number"],
                    "title": pr.get("title", ""),
                    "url": pr.get("url", ""),
                    "branch": pr.get("headRefName", ""),
                    "author": (pr.get("author") or {}).get("login", ""),
                    "created_at": pr.get("createdAt", ""),
                    "body": pr.get("body", ""),
                    "additions": pr.get("additions") or 0,
                    "deletions": pr.get("deletions") or 0,
                    "changed_files": pr.get("changedFiles") or 0,
                }
                for pr in plugin.pull_requests()
            ]
    except (ValueError, OSError) as e:
        out["error"] = str(e)
    return out


def bot_change_diff(request, bot: str, number: int):
    _, plugin = _facade.change_manager(bot, request.auth)
    try:
        return {"diff": plugin.pull_request_diff(number)}
    except ValueError as e:
        raise _facade.HttpError(400, str(e)) from e


def merge_bot_change(request, bot: str, number: int):
    _facade.require_admin(request)
    _, plugin = _facade.change_manager(bot, request.auth)
    try:
        return {"result": plugin.merge_pull_request(number)}
    except ValueError as e:
        raise _facade.HttpError(400, str(e)) from e


def close_bot_change(request, bot: str, number: int):
    _facade.require_admin(request)
    _, plugin = _facade.change_manager(bot, request.auth)
    try:
        return {"result": plugin.close_pull_request(number)}
    except ValueError as e:
        raise _facade.HttpError(400, str(e)) from e


def discard_bot_draft(request, bot: str):
    _facade.require_admin(request)
    _, plugin = _facade.change_manager(bot, request.auth)
    return {"result": plugin.discard()}


__all__ = [
    "bot_root",
    "hidden",
    "shown",
    "proposal_view",
    "in_folder",
    "bot_tree",
    "as_text",
    "bot_source",
    "bot_proposals",
    "change_manager",
    "require_admin",
    "bot_changes",
    "bot_change_diff",
    "merge_bot_change",
    "close_bot_change",
    "discard_bot_draft",
]
