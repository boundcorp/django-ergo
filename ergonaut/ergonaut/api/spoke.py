"""Project identity and persistence for desktop development spokes (no new tables)."""

import hashlib
import ntpath
import posixpath
import re
import unicodedata
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import unquote, urlsplit, urlunsplit


def project_identity(repo: str, *, repo_root: str = "", branch: str = "", default_branch: str = "") -> dict:
    if not repo.strip() or any(unicodedata.category(char) == "Cc" for char in repo):
        raise ValueError("repo must be non-empty and contain no control characters")
    repo = repo.strip()
    if re.match(r"^(?:https?|ssh|ftp|file):", repo, re.IGNORECASE) and "://" not in repo:
        raise ValueError("Invalid repository URL")
    scp = re.fullmatch(r"(?:[^/@:\s]+@([^/:\s]+)|([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)):([^\s]+)", repo)
    if scp and "://" not in repo and not re.match(r"^[A-Za-z]:[\\/]", repo):
        host_part = scp[1] or scp[2]
        repo = f"ssh://{host_part}/{scp[3].lstrip('/')}"
    remote = ""
    if "://" in repo:
        parsed = urlsplit(repo)
        if parsed.scheme not in {"http", "https", "ssh"} or not parsed.hostname:
            raise ValueError("repo must be an http, https or ssh git URL, or an absolute local path")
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
        name = PurePosixPath(remote).name
    else:
        if re.match(r"^[A-Za-z]:[\\/]", repo):
            identity = ntpath.normpath(repo)
            name = PureWindowsPath(identity).name
        elif repo.startswith("/"):
            identity = posixpath.normpath(repo)
            name = PurePosixPath(identity).name
        elif re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", repo):
            raise ValueError("Invalid repository URL")
        else:
            raise ValueError("Local repository path must be an absolute POSIX or Windows path")
        confidence = "local"
    key = f"{confidence}:{hashlib.sha256(identity.encode()).hexdigest()[:24]}"
    return {
        "confidence": confidence,
        "remote": remote,
        "key": key,
        "name": name,
        "repo_root": repo_root or (identity if confidence == "local" else ""),
        "branch": branch,
        "default_branch": default_branch,
    }


def sync_dev_project(bot, session) -> bool:
    """Use the bot's own tool so its schema and factory enrollment stay authoritative."""
    import inspect
    import json

    from asgiref.sync import async_to_sync

    skills = bot.skillset(session)
    if not skills.has_tool("sync_projects"):
        return False
    if skills.requires_approval("sync_projects"):
        return False
    result = skills.execute_tool("sync_projects", {})
    if inspect.isawaitable(result):

        async def await_result():
            return await result

        result = async_to_sync(await_result)()
    payload = result.text if hasattr(result, "text") else result
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            pass
    if isinstance(payload, dict) and (payload.get("error") or payload.get("ok") is False):
        return False
    return True
