"""Atomically seed Claude Code or agy folder trust for a verified Orca worktree.

This file is also executed over SSH with its source on stdin, so it uses only
the Python standard library and prints no credential or settings content.
Usage: ``python3 - <path>`` (Claude) or ``python3 - --agy <path>`` (agy).
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
from pathlib import Path

ORCA_ROOT = Path("/home/dev/orca/workspaces")
# agy's own settings file (not its login): `trustedWorkspaces` is the list agy
# itself appends to when someone answers "Yes, I trust this folder".
AGY_SETTINGS = Path(".gemini", "antigravity-cli", "settings.json")


def _worktree(path: str, root: Path | None, agent: str) -> Path:
    root = (root or ORCA_ROOT).resolve()
    worktree = Path(path).resolve(strict=True)
    if root not in worktree.parents:
        msg = f"{agent} folder trust path is outside Orca workspaces"
        raise ValueError(msg)
    return worktree


def _replace_json(target: Path, data: dict, indent: int | None = None) -> None:
    """Write ``data`` to ``target`` atomically, keeping its file mode."""
    fd, temporary = tempfile.mkstemp(prefix=f"{target.name}.orca-", dir=target.parent)
    try:
        os.fchmod(fd, target.stat().st_mode & 0o777 if target.exists() else 0o600)
        with os.fdopen(fd, "w") as output:
            json.dump(data, output, indent=indent)
            output.flush()
            os.fsync(output.fileno())
        Path(temporary).replace(target)
    finally:
        Path(temporary).unlink(missing_ok=True)


def seed_trust(
    path: str, *, root: Path | None = None, home: Path | None = None
) -> None:
    worktree = _worktree(path, root, "Claude")
    home = home or Path.home()
    target = home / ".claude.json"
    with (home / ".claude.json.orca-lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(target.read_text()) if target.exists() else {}
        projects = data.setdefault("projects", {})
        projects.setdefault(str(worktree), {})["hasTrustDialogAccepted"] = True
        _replace_json(target, data)


def seed_agy_trust(
    path: str, *, root: Path | None = None, home: Path | None = None
) -> None:
    """Add the worktree to agy's ``trustedWorkspaces`` so agy starts at its
    prompt, not at "Do you trust this folder?" (which swallows a pasted task).
    Entries for Orca worktrees that no longer exist are dropped; every other
    key and entry is kept."""
    worktree = _worktree(path, root, "agy")
    orca_root = (root or ORCA_ROOT).resolve()
    target = (home or Path.home()) / AGY_SETTINGS
    target.parent.mkdir(parents=True, exist_ok=True)
    with (target.parent / "settings.json.orca-lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(target.read_text() or "{}") if target.exists() else {}
        trusted = [
            entry
            for entry in data.get("trustedWorkspaces") or []
            if isinstance(entry, str)
            and (orca_root not in Path(entry).parents or Path(entry).exists())
        ]
        if str(worktree) not in trusted:
            trusted.append(str(worktree))
        if trusted == data.get("trustedWorkspaces"):
            return
        data["trustedWorkspaces"] = trusted
        _replace_json(target, data, indent=2)


if __name__ == "__main__":
    if sys.argv[1] == "--agy":
        seed_agy_trust(sys.argv[2])
    else:
        seed_trust(sys.argv[1])
