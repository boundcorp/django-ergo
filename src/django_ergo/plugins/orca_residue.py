"""Inspect and remove launch-owned chat/check-in files in a worktree under flock.

This file is executed on the worktree's ``files_host`` via ``python3 - <json>``
with its source on stdin, so it uses only the Python standard library.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import stat
import sys
import time
from contextlib import suppress
from pathlib import Path


def _lexists(path: Path) -> bool:
    return path.is_symlink() or path.exists()


def _open_regular_nofollow(path: Path) -> tuple[str, os.stat_result]:
    """Read a regular non-symlink file using ``O_NOFOLLOW``; return text and stat."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            msg = f"{path.name} is not a regular file"
            raise ValueError(msg)
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
            fd = -1
            return fh.read(), st
    finally:
        if fd != -1:
            os.close(fd)


def _acquire_dir_lock(real_root: Path, timeout: float) -> tuple[int, str | None]:
    """Open ``real_root`` and acquire an exclusive non-blocking flock with timeout."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    dir_fd = os.open(str(real_root), dir_flags)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if (
                    exc.errno not in (errno.EAGAIN, errno.EACCES)
                    or time.monotonic() >= deadline
                ):
                    return -1, "timed out locking worktree directory"
                time.sleep(0.05)
        st_fd = os.fstat(dir_fd)
        st_path = os.lstat(str(real_root))
        if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
            return -1, "worktree directory changed while acquiring lock"
    except OSError as exc:
        os.close(dir_fd)
        return -1, f"failed locking worktree directory: {exc}"
    return dir_fd, None


def _read_hooks_json(
    hooks_path: Path, hooks_rel: str, found: list[str]
) -> tuple[dict | None, dict | None]:
    try:
        raw_text, _ = _open_regular_nofollow(hooks_path)
        data = json.loads(raw_text)
    except (OSError, ValueError) as exc:
        return None, {
            "refused": f"worktree {hooks_rel} could not be parsed safely: {exc}",
            "found": found,
        }
    if not isinstance(data, dict):
        return None, {
            "refused": f"worktree {hooks_rel} is not a JSON object; cannot safely prune",
            "found": found,
        }
    return data, None


def _plan_hooks_action(
    real_root: Path,
    hooks_rel: str,
    owned_hook_names: set[str],
    found: list[str],
) -> tuple[str, dict | None, dict | None]:
    """Validate ``.agents/hooks.json`` and decide whether to unlink, prune, or keep."""
    rel_path = Path(hooks_rel)
    if rel_path.parent != Path() and (real_root / rel_path.parent).is_symlink():
        return "skip", None, None
    hooks_path = real_root / rel_path
    if hooks_path.is_symlink() or not _lexists(hooks_path):
        return "skip", None, None
    data, err = _read_hooks_json(hooks_path, hooks_rel, found)
    if err is not None:
        return "refuse", None, err
    assert data is not None
    remaining = {k: v for k, v in data.items() if k not in owned_hook_names}
    if len(remaining) == len(data):
        action = "unchanged"
    elif not remaining:
        action = "unlink"
    else:
        action = "prune"
    return action, (remaining if action == "prune" else None), None


def _write_pruned_hooks(hooks_path: Path, remaining: dict) -> None:
    """Rewrite ``.agents/hooks.json`` in place without following symlinks."""
    flags = os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(hooks_path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            msg = "hooks.json is not a regular file"
            raise ValueError(msg)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(json.dumps(remaining, indent=2) + "\n")
    finally:
        if fd != -1:
            os.close(fd)


def _inspect_marker(
    owner_path: Path,
) -> tuple[bool, str | None, os.stat_result | None, dict | None]:
    if owner_path.is_symlink():
        return False, None, None, {"refused": "ownership marker is a symlink"}
    if not _lexists(owner_path):
        return False, None, None, None
    try:
        value, st = _open_regular_nofollow(owner_path)
    except (OSError, ValueError) as exc:
        return (
            True,
            None,
            None,
            {"refused": f"could not safely inspect ownership marker: {exc}"},
        )
    return True, value, st, None


def _scan_workspace_files(real_root: Path, workspace_files: list[str]) -> list[str]:
    found = []
    for rel in workspace_files:
        rel_path = Path(rel)
        if rel_path.parent != Path() and (real_root / rel_path.parent).is_symlink():
            continue
        if _lexists(real_root / rel_path):
            found.append(rel)
    return found


def _check_ownership(
    *,
    marker_exists: bool,
    marker_value: str | None,
    expected_owner: str,
    found: list[str],
) -> tuple[str | None, bool, dict | None]:
    if marker_exists:
        if not expected_owner:
            return (
                None,
                False,
                {
                    "refused": "worktree has an ownership marker but launch has no expected owner",
                    "found": found,
                },
            )
        if marker_value != expected_owner:
            return (
                None,
                False,
                {
                    "refused": "worktree ownership marker belongs to another launch",
                    "found": found,
                },
            )
        return "matched", True, None
    if not expected_owner and found:
        return (
            None,
            False,
            {
                "refused": "worktree has unowned residue without an ownership marker",
                "found": found,
            },
        )
    return None, False, None


def _clean_handle_files(
    real_root: Path,
    handle_files: list[str],
    *,
    hooks_rel: str,
    hooks_action: str,
    hooks_remaining: dict | None,
) -> tuple[list[str], list[str]]:
    removed: list[str] = []
    pruned: list[str] = []
    for rel in handle_files:
        rel_path = Path(rel)
        parent = rel_path.parent if rel_path.parent != Path() else None
        if parent is not None and (real_root / parent).is_symlink():
            continue
        target = real_root / rel_path
        if rel == hooks_rel:
            if hooks_action == "unlink":
                target.unlink()
                removed.append(rel)
                if parent is not None:
                    with suppress(OSError):
                        (real_root / parent).rmdir()
            elif hooks_action == "prune" and hooks_remaining is not None:
                _write_pruned_hooks(target, hooks_remaining)
                pruned.append(rel)
        elif _lexists(target) and not target.is_symlink() and target.is_file():
            target.unlink()
            removed.append(rel)
            if parent is not None:
                with suppress(OSError):
                    (real_root / parent).rmdir()
    return removed, pruned


def _remove_owner_marker(
    owner_path: Path, marker_stat: os.stat_result | None
) -> dict | None:
    if owner_path.is_symlink():
        return {"refused": "ownership marker became a symlink"}
    current_stat = owner_path.lstat()
    if marker_stat is None or (current_stat.st_dev, current_stat.st_ino) != (
        marker_stat.st_dev,
        marker_stat.st_ino,
    ):
        return {"refused": "ownership marker changed during cleanup"}
    owner_path.unlink()
    return None


def _process_locked_residue(real_root: Path, cfg: dict) -> dict:
    owner_path = real_root / cfg["owner_file"]
    marker_exists, marker_value, marker_stat, marker_err = _inspect_marker(owner_path)
    if marker_err is not None:
        return marker_err
    found = _scan_workspace_files(real_root, cfg["workspace_files"])
    owner_status, can_remove, own_err = _check_ownership(
        marker_exists=marker_exists,
        marker_value=marker_value,
        expected_owner=cfg["expected_owner"],
        found=found,
    )
    if own_err is not None:
        return own_err

    hooks_rel = cfg.get("agy_hooks_file") or ""
    owned_hooks = set(cfg.get("owned_hook_names") or ())
    hooks_action, hooks_remaining = "skip", None
    if can_remove and hooks_rel and hooks_rel in cfg["handle_files"]:
        hooks_action, hooks_remaining, hooks_err = _plan_hooks_action(
            real_root, hooks_rel, owned_hooks, found
        )
        if hooks_err is not None:
            return hooks_err

    removed: list[str] = []
    pruned: list[str] = []
    marker_removed = False
    if can_remove:
        removed, pruned = _clean_handle_files(
            real_root,
            cfg["handle_files"],
            hooks_rel=hooks_rel,
            hooks_action=hooks_action,
            hooks_remaining=hooks_remaining,
        )
        if marker_exists:
            unlink_err = _remove_owner_marker(owner_path, marker_stat)
            if unlink_err is not None:
                return unlink_err
            marker_removed = True

    return {
        "path": str(real_root),
        "path_exists": True,
        "owner_marker": owner_status,
        "found": found,
        "removed": removed,
        "pruned": pruned,
        "marker_removed": marker_removed,
    }


def process_residue(cfg: dict) -> dict:
    """Inspect ``cfg['workspace_files']`` and clean only provably owned files."""
    root_path = Path(cfg["root"])
    if not _lexists(root_path):
        return {
            "path": str(root_path),
            "path_exists": False,
            "owner_marker": None,
            "found": [],
            "removed": [],
            "pruned": [],
            "marker_removed": False,
        }
    real_root = root_path.resolve()
    if not real_root.is_dir():
        return {"refused": "worktree path is not a directory"}

    dir_fd, lock_err = _acquire_dir_lock(
        real_root, float(cfg.get("lock_timeout", 30.0))
    )
    if lock_err:
        return {"refused": lock_err}
    try:
        return _process_locked_residue(real_root, cfg)
    finally:
        os.close(dir_fd)


if __name__ == "__main__":
    sys.stdout.write(json.dumps(process_residue(json.loads(sys.argv[1]))) + "\n")
