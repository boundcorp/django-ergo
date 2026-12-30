"""Shared pull request classification and GitHub repository slug validation."""

from __future__ import annotations

import re

_HOTFIX_RE = re.compile(r"(?:^|[\W_])(hotfix|bug|fix)(?:$|[\W_])", re.I)
_REPO_SLUG_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]+$",
    re.ASCII,
)


def validate_repo_slug(repo: object) -> str:
    """Validate and return a strict ASCII GitHub ``owner/name`` slug."""
    if not isinstance(repo, str) or not _REPO_SLUG_RE.fullmatch(repo):
        msg = "repo must be an owner/name slug"
        raise ValueError(msg)
    _, name = repo.split("/", 1)
    if name in {".", ".."} or name.startswith("-"):
        msg = "repo must be an owner/name slug"
        raise ValueError(msg)
    return repo


def classify_pr(pr: dict) -> str:
    """Classify PRs from their labels, title and branch."""
    if not isinstance(pr, dict):
        return "feature"
    raw_labels = pr.get("labels")
    if isinstance(raw_labels, str | bytes):
        raw_labels = [raw_labels]
    elif not isinstance(raw_labels, list | tuple | set):
        raw_labels = []
    label_parts: list[str] = []
    for item in raw_labels:
        if isinstance(item, dict):
            label_parts.append(str(item.get("name") or ""))
        elif item is not None:
            label_parts.append(str(item))
    labels = " ".join(label_parts)
    text = " ".join(
        [labels, str(pr.get("title") or ""), str(pr.get("headRefName") or "")]
    )
    return "hotfix" if _HOTFIX_RE.search(text) else "feature"
