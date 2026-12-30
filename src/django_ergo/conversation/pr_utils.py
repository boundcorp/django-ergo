"""Shared pull request classification."""


def classify_pr(pr: dict) -> str:
    """Classify PRs from their labels, title and branch."""
    import re

    labels = " ".join(str(x.get("name", "")) for x in pr.get("labels", []))
    text = " ".join([labels, pr.get("title") or "", pr.get("headRefName") or ""])
    return "hotfix" if re.search(r"\b(hotfix|bug|fix)\b", text, re.I) else "feature"
