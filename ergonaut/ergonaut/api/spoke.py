"""Project identity and persistence for desktop development spokes (no new tables)."""

import hashlib
import os
import re
import unicodedata
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit, urlunsplit


def project_identity(repo: str, *, repo_root: str = "", branch: str = "", default_branch: str = "") -> dict:
    if not repo.strip() or any(unicodedata.category(char) == "Cc" for char in repo):
        raise ValueError("repo must be non-empty and contain no control characters")
    repo = repo.strip()
    if re.match(r"^(?:https?|ssh|ftp|file):", repo, re.IGNORECASE) and "://" not in repo:
        raise ValueError("Invalid repository URL")
    scp = re.fullmatch(r"(?:[^/@:\s]+@)?([^/:\s]+):([^\s]+)", repo)
    if scp and "://" not in repo and not re.match(r"^[A-Za-z]:[\\/]", repo):
        repo = f"ssh://{scp[1]}/{scp[2]}"
    remote = ""
    if "://" in repo:
        parsed = urlsplit(repo)
        if parsed.scheme not in {"http", "https", "ssh"} or not parsed.hostname:
            raise ValueError("repo must be an http, https or ssh git URL, or a local path")
        host = parsed.hostname.lower()
        if any(c.isspace() for c in host) or any(c in host for c in "\\%"):
            raise ValueError("Invalid repository host")
        port = parsed.port  # validates malformed ports
        if ":" in host:
            host = f"[{host}]"
        path = parsed.path.rstrip("/").removesuffix(".git")
        if (
            not path
            or path == "/"
            or any(c.isspace() or c == "\\" for c in path)
            or any(unicodedata.category(c) == "Cc" for c in unquote(path))
        ):
            raise ValueError("Invalid repository path")
        scheme = parsed.scheme
        # Keep the transport/port used by agent_usage_scan.canonical_remote so
        # desktop and native workers share the exact same remote project key.
        remote = urlunsplit((scheme, host + (f":{port}" if port else ""), path, "", ""))
        identity, confidence = remote, "remote"
    else:
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", repo):
            raise ValueError("Invalid repository URL")
        identity = os.path.normpath(os.path.abspath(os.path.expanduser(repo)))
        confidence = "local"
    key = f"{confidence}:{hashlib.sha256(identity.encode()).hexdigest()[:24]}"
    return {
        "confidence": confidence,
        "remote": remote,
        "key": key,
        "name": PurePosixPath(remote or identity).name,
        "repo_root": repo_root or (identity if confidence == "local" else ""),
        "branch": branch,
        "default_branch": default_branch,
    }


def sync_dev_project(bot, session) -> bool:
    """Use the bot's own tool so its schema and factory enrollment stay authoritative."""
    import inspect

    from asgiref.sync import async_to_sync

    skills = bot.skillset(session)
    if not skills.has_tool("sync_projects"):
        return False
    result = skills.execute_tool("sync_projects", {})
    if inspect.isawaitable(result):

        async def await_result():
            return await result

        result = async_to_sync(await_result)()
    if isinstance(result, dict) and (result.get("error") or result.get("ok") is False):
        return False
    return True
