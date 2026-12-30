"""Opt-in Hindsight working memory. See docs/hindsight-memory.md."""

from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait
from urllib.parse import quote

from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone
from django.utils.module_loading import import_string

from django_ergo import signals
from django_ergo.bots.plugins import BotPlugin
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.bots.tools import bot_tool
from django_ergo.conversation.context import CHARS_PER_TOKEN
from django_ergo.conversation.context import ContextSection
from django_ergo.conversation.context import ContextSource
from django_ergo.conversation.context import estimate_tokens
from django_ergo.settings import api_settings

logger = logging.getLogger(__name__)
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="hindsight-retain")
_recall_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="hindsight-recall")
PREFETCH_MODES = {"new_session", "every_turn", "off"}
RETAIN_MODES = {"after_turn", "off"}
BUDGETS = {"low", "mid", "high"}
SCOPES = {"bot_first", "user"}
TITLE = "Relevant long-term memory"
MODELS_TITLE = "Working memory"
MODELS_TTL = 600
TRUNCATED_SUFFIX = " [truncated]"
FACTS_HEADER = "Recalled facts:\n"
SECTION_SEP = "\n\n"
# Reserve up to half the memory budget for turn-relevant recalled facts when
# both mental models and recalled facts are present; unused room flows to the
# other half automatically.
FACT_BUDGET_SHARE = 0.5
MIN_COMBINED_MODEL_CHARS = 80
MIN_MODEL_SNIPPET_CHARS = 24
MIN_TRUNCATED_FACT_CHARS = 120
MIN_USABLE_FACT_SNIPPET_CHARS = 8
# Reranker floors, tuned on the audit's probe set (docs/hindsight-memory.md).
DEFAULT_MIN_SCORE = 0.5
DEFAULT_MIN_SCORE_SHARED = 0.8
DUPLICATE_SIMILARITY = 0.7

# Tools that only read the bot's own config, skills or docs.
CONFIG_READ_TOOLS = frozenset(
    {
        "ergo_self_read",
        "ergo_self_files",
        "ergo_skill_load",
        "ergo_config_repo_status",
        "ergo_config_repo_list",
        "ergo_config_repo_read",
        "ergo_config_repo_grep",
        "ergo_config_repo_diff",
    }
)
CHAT_CONTEXT = (
    "Ergonaut chat with the bot '{bot}'. That bot's configuration and docs "
    "(bot.yaml, agents.md, docs/, skills, ENVIRONMENT.md) are authoritative for "
    "its rules, policies, tools, tiers, hosts and procedures. Keep only the "
    "user's decisions, preferences, outcomes, incidents and app or project "
    "state. Never keep assistant offers, plans, check-in times, routing or "
    "relay narration, or restatements of rules or config."
)
_MENU_HEADING = re.compile(
    r"^\W*(suggested replies|suggested responses|suggestions|quick replies|options|choices)\b.*$",
    re.IGNORECASE,
)
_STATUS_LINE = re.compile(
    r"^\W*(status|progress|next check(?:[- ]?in)?|check[- ]?in|eta|next update)\s*[:\-\u2013\u2014].*$",
    re.IGNORECASE,
)
_LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)]|\(?[A-Za-z][.)])\s+\S")
_OFFER = re.compile(
    r"^\W*(want me to|would you like|should i|shall i|do you want me to|let me know)\b",
    re.IGNORECASE,
)
_DECISION = re.compile(
    r"\b(yes|yep|yeah|ok|okay|approve[ds]?|go ahead|do it|decid\w*|prefer\w*|always|never|"
    r"from now on|going forward|remember|don'?t|do not|stop|switch|instead|"
    r"let'?s|i want|i'd like|ship it|merge|use)\b",
    re.IGNORECASE,
)
_EXPLICIT_RETENTION_SIGNAL = re.compile(
    r"\b(remember|from now on|going forward|always|never|prefer\w*|decid\w*|"
    r"don'?t forget|do not forget)\b",
    re.IGNORECASE,
)
_RETENTION_CACHE_LIMIT = 2048
_WORDS = re.compile(r"[a-z0-9]+")
_models_cache: dict[tuple[str, str], tuple[float, dict | str | None]] = {}
_models_lock = threading.Lock()


def _service() -> tuple[str, str] | None:
    url = getattr(settings, "HINDSIGHT_URL", "").strip().rstrip("/")
    key = getattr(settings, "HINDSIGHT_API_KEY", "").strip()
    return (url, key) if url else None


def _request(method: str, bank: str, path: str, payload, timeout: float) -> dict:
    try:
        import httpx
    except ImportError as exc:
        msg = (
            "The 'hindsight_memory' plugin requires httpx; install 'django-ergo[bots]'."
        )
        raise ImportError(msg) from exc
    url, key = _service() or ("", "")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    target = f"{url}/v1/default/banks/{quote(bank, safe='')}/{path}"
    if method == "GET":
        response = httpx.get(target, headers=headers, timeout=timeout)
    else:
        response = httpx.post(target, json=payload, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.json()


def _post(bank: str, path: str, payload: dict, timeout: float) -> dict:
    return _request("POST", bank, path, payload, timeout)


PRIVACY_ITEM_KEY = "_ergo_privacy"


def retain_item(bank: str, item: dict, timeout: float = 30) -> None:
    """Worker entry point. Hindsight processes the item after the HTTP response.

    An item queued by privacy-restricted work carries its policy under
    ``_ergo_privacy`` (never sent): it is posted only to a bank that policy
    approved when it was queued."""
    item = dict(item)
    policy = item.pop(PRIVACY_ITEM_KEY, None)
    if policy is not None and (
        not isinstance(policy, dict) or bank not in (policy.get("banks") or [])
    ):
        logger.warning("Hindsight retain refused: bank %s isn't approved for it", bank)
        return
    try:
        _post(bank, "memories", {"items": [item], "async": True}, timeout)
    except Exception:  # memory failures cannot break a turn
        logger.exception("Hindsight retain failed for bank %s", bank)


def _enqueue(bank: str, item: dict) -> None:
    try:
        runner = getattr(api_settings, "HINDSIGHT_RETAIN_RUNNER", None)
        if runner:
            if isinstance(runner, str):
                runner = import_string(runner)
            runner(bank, item)
        else:
            retain_item(bank, item)
    except Exception:  # broker failure is best effort
        logger.exception("Could not queue Hindsight retain for bank %s", bank)


# -- retain pre-filter ---------------------------------------------------------


def clean_assistant_text(text: str) -> str:  # noqa: C901
    """The assistant's reply without suggestion menus, status lines and offers.

    Deterministic and conservative: it only removes things that are never
    durable facts. Hindsight's extractor sees the rest.
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if _MENU_HEADING.match(line.strip()):
            lines = lines[:index]
            break
    lines = [line for line in lines if not _STATUS_LINE.match(line.strip())]
    # A trailing option list: list items under a closing question.
    end = len(lines)
    while end and not lines[end - 1].strip():
        end -= 1
    start = end
    while start and _LIST_ITEM.match(lines[start - 1]):
        start -= 1
    if end - start >= 2 and start:  # noqa: PLR2004
        lead = start - 1
        while lead and not lines[lead].strip():
            lead -= 1
        if lines[lead].rstrip().endswith("?"):
            lines = lines[:lead]
            end = len(lines)
    while end and not lines[end - 1].strip():
        end -= 1
    lines = lines[:end]
    # A closing offer ("Want me to ...?") in the last paragraph.
    while lines and _OFFER.match(lines[-1].strip()):
        lines.pop()
        while lines and not lines[-1].strip():
            lines.pop()
    return "\n".join(lines).strip()


def has_decision(message: str) -> bool:
    """Whether a user message looks like it carries a decision or preference."""
    return bool(_DECISION.search(message))


def has_explicit_retention_signal(message: str) -> bool:
    """Whether a user message carries an explicit durable directive or preference."""
    return bool(_EXPLICIT_RETENTION_SIGNAL.search(message))


def _tokens(text: str) -> set[str]:
    return set(_WORDS.findall(text.lower()))


_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
    }
)
_METADATA_TAIL_RE = re.compile(
    r"(?:\s*\|\s*(?:when|context|source|chat|thread|bot)\s*:.*)+$",
    re.IGNORECASE,
)
_POLARITY_TOKENS = frozenset(
    {
        "not",
        "never",
        "no",
        "off",
        "on",
        "disable",
        "disabled",
        "enable",
        "enabled",
        "allow",
        "allowed",
        "forbid",
        "forbidden",
        "cancel",
        "cancelled",
        "canceled",
        "withdraw",
        "withdrawn",
    }
)
_PLATFORM_SCOPE_TOKENS = frozenset(
    {"android", "ios", "web", "telegram", "staging", "prod", "production"}
)
_PR_URL_RE = re.compile(
    r"https?://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)\b", re.IGNORECASE
)
_REPO_PR_RE = re.compile(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\b")
_DIRECT_NAME_PR_RE = re.compile(r"(?<![/\w.-])([A-Za-z][A-Za-z0-9_.-]{1,63})#(\d+)\b")
_NAME_PR_LABEL_RE = re.compile(
    r"\b([A-Za-z][A-Za-z0-9_.-]{1,63})\s+(?:pr|pull request)\s*#?(\d+)\b",
    re.IGNORECASE,
)
_BARE_PR_RE = re.compile(r"(?<![A-Za-z0-9_./-])#(\d+)\b")
_REPO_SLUG_RE = re.compile(
    r"\b([A-Za-z0-9_.-]*[A-Za-z][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]*[A-Za-z][A-Za-z0-9_.-]*)\b"
)
_VERSION_RE = re.compile(r"\b\d+\.\d+(?:\.\d+)+\b")
_ALNUM_CODE_RE = re.compile(
    r"\b(?:[a-z]+\d+[a-z0-9]*|\d+[a-z]+[a-z0-9]*)\b", re.IGNORECASE
)
_UNIT_OR_ORDINAL_RE = re.compile(
    r"^\d+(?:st|nd|rd|th|z|s|ms|h|m|d|k|x|kb|mb|gb|gib)$", re.IGNORECASE
)
_NON_REPO_QUALIFIERS = frozenset(
    {
        "a",
        "about",
        "all",
        "an",
        "any",
        "approved",
        "as",
        "at",
        "blocked",
        "both",
        "by",
        "check",
        "close",
        "closed",
        "created",
        "draft",
        "each",
        "failing",
        "first",
        "fix",
        "fixed",
        "for",
        "from",
        "in",
        "into",
        "issue",
        "issues",
        "last",
        "latest",
        "linked",
        "merge",
        "merged",
        "my",
        "new",
        "next",
        "of",
        "old",
        "on",
        "open",
        "opened",
        "other",
        "our",
        "passing",
        "pending",
        "pr",
        "previous",
        "prs",
        "pull",
        "ready",
        "related",
        "reopen",
        "review",
        "revert",
        "reverted",
        "same",
        "see",
        "some",
        "that",
        "the",
        "their",
        "these",
        "this",
        "those",
        "to",
        "update",
        "updated",
        "via",
        "with",
        "your",
    }
)


def _strip_metadata_tail(text: str) -> str:
    stripped = _METADATA_TAIL_RE.sub("", text).strip()
    return stripped or text.strip()


def _content_tokens(text: str) -> set[str]:
    core = _strip_metadata_tail(text)
    tokens = _tokens(core)
    filtered = tokens - _STOPWORDS
    return filtered or tokens


def _scope_identifiers(text: str) -> set[str]:
    core = _strip_metadata_tail(text).lower()
    ids: set[str] = set()
    # Amounts, dates, counts and limits are decision scope, not filler.
    # False negatives are safer than merging distinct grants or constraints.
    ids.update(f"number:{n}" for n in re.findall(r"\b\d+(?:[.,]\d+)*\b", core))
    ids.update(f"amount:{n}" for n in re.findall(r"[$€£]\s*\d+(?:[.,]\d+)*", core))
    ids.update(f"percent:{n}" for n in re.findall(r"\b\d+(?:\.\d+)?\s*%", core))
    ids.update(f"numeric-code:{n}" for n in re.findall(r"\b\w*\d\w*\b", core))
    ids.update(f"#{m.group(1)}" for m in _BARE_PR_RE.finditer(core))
    for match in _REPO_PR_RE.finditer(core):
        ids.add(match.group(1))
        ids.add(f"#{match.group(2)}")
    for match in _PR_URL_RE.finditer(core):
        ids.add(match.group(1))
        ids.add(f"#{match.group(2)}")
    ids.update(_REPO_SLUG_RE.findall(core))
    ids.update(_VERSION_RE.findall(core))
    for code in _ALNUM_CODE_RE.findall(core):
        if not _UNIT_OR_ORDINAL_RE.match(code):
            ids.add(code)
    words = _tokens(core)
    ids.update(words & _POLARITY_TOKENS)
    ids.update(words & _PLATFORM_SCOPE_TOKENS)
    return ids


def _repo_aliases(repo: str) -> set[str]:
    norm = repo.strip().lower().removesuffix(".git")
    if not norm:
        return set()
    aliases = {norm}
    if "/" in norm:
        aliases.add(norm.rsplit("/", 1)[-1])
    return aliases


MIN_OVERLAP_TOKENS = 5
DUPLICATE_OVERLAP_JACCARD = 0.55
DUPLICATE_OVERLAP_CONTAINMENT = 0.85


def _bind_known_repo_prs(
    text: str, bare: set[str], known_repos: set[str] | None, scoped: dict[str, set[str]]
) -> None:
    if not known_repos or not bare:
        return
    lower = text.lower()
    mentioned: set[str] = set()
    for repo in known_repos:
        aliases = _repo_aliases(repo)
        if any(
            re.search(rf"(?<![\w/-]){re.escape(a)}(?![\w/-])", lower) for a in aliases
        ):
            mentioned.update(aliases)
    if mentioned:
        for num in bare:
            scoped.setdefault(num, set()).update(mentioned)


def _extract_scoped_prs(
    text: str, *, known_repos: set[str] | None = None
) -> tuple[dict[str, set[str]], set[str]]:
    """Extract PR -> repo aliases and bare PR numbers from text."""
    scoped: dict[str, set[str]] = {}
    for pattern in (_PR_URL_RE, _REPO_PR_RE):
        for match in pattern.finditer(text):
            scoped.setdefault(match.group(2), set()).update(
                _repo_aliases(match.group(1))
            )
    for pattern in (_DIRECT_NAME_PR_RE, _NAME_PR_LABEL_RE):
        for match in pattern.finditer(text):
            name = match.group(1).lower()
            if name not in _NON_REPO_QUALIFIERS:
                scoped.setdefault(match.group(2), set()).update(_repo_aliases(name))
    bare = {match.group(1) for match in _BARE_PR_RE.finditer(text)}
    _bind_known_repo_prs(text, bare, known_repos, scoped)
    return scoped, bare


def _hit_metadata_repos(hit: dict, all_prs: set[str]) -> set[str]:
    meta_repos: set[str] = set()
    meta = hit.get("metadata")
    if isinstance(meta, dict):
        if meta.get("repo"):
            meta_repos.update(_repo_aliases(str(meta["repo"])))
        if meta.get("number") and str(meta["number"]).isdigit():
            all_prs.add(str(meta["number"]))
    for tag in hit.get("tags") or ():
        tag_str = str(tag)
        if tag_str.startswith("repo:"):
            meta_repos.update(_repo_aliases(tag_str[5:]))
    return meta_repos


def _hit_repo_evidence(hit: dict) -> tuple[dict[str, set[str]], set[str], set[str]]:
    """Return (pr_to_repos, all_pr_numbers, all_repo_aliases) for a recalled hit."""
    text = str(hit.get("text") or "")
    scoped, bare = _extract_scoped_prs(text)
    all_prs = set(scoped) | bare
    all_repos: set[str] = {alias for repos in scoped.values() for alias in repos} | {
        alias for slug in _REPO_SLUG_RE.findall(text) for alias in _repo_aliases(slug)
    }

    doc_id = str(hit.get("document_id") or "")
    if doc_id.startswith("pr:") and "#" in doc_id[3:]:
        doc_repo, doc_num = doc_id[3:].rsplit("#", 1)
        if doc_num.isdigit():
            aliases = _repo_aliases(doc_repo)
            scoped.setdefault(doc_num, set()).update(aliases)
            all_prs.add(doc_num)
            all_repos.update(aliases)

    meta_repos = _hit_metadata_repos(hit, all_prs)
    all_repos.update(meta_repos)
    for num in all_prs:
        if meta_repos:
            scoped.setdefault(num, set()).update(meta_repos)
    return scoped, all_prs, all_repos


def _pr_disambiguation_reason(
    hit: dict, query_scoped_prs: dict[str, set[str]]
) -> tuple[str, str] | None:
    """Detect cross-repo or unscoped PR-number collisions against repo-scoped queries."""
    if not query_scoped_prs:
        return None
    hit_scoped, hit_prs, hit_repos = _hit_repo_evidence(hit)
    shared_prs = hit_prs & set(query_scoped_prs)
    if not shared_prs:
        return None
    hit_words = _tokens(str(hit.get("text") or "")) | hit_repos
    for num in sorted(shared_prs):
        expected = query_scoped_prs[num]
        bound = hit_scoped.get(num, set())
        if bound & expected:
            continue
        if bound:
            return "cross_repo_pr_mismatch", num
        if hit_words & expected:
            continue
        if hit_repos:
            return "cross_repo_pr_mismatch", num
        return "unscoped_pr_collision", num
    return None


def _similar(a: str, b: str) -> bool:
    ca, cb = _content_tokens(a), _content_tokens(b)
    if not ca or not cb:
        return a.strip().lower() == b.strip().lower()
    if _scope_identifiers(a) != _scope_identifiers(b):
        return False
    jaccard = len(ca & cb) / len(ca | cb)
    if jaccard >= DUPLICATE_SIMILARITY:
        return True
    min_len = min(len(ca), len(cb))
    return (
        min_len >= MIN_OVERLAP_TOKENS
        and jaccard >= DUPLICATE_OVERLAP_JACCARD
        and (len(ca & cb) / min_len) >= DUPLICATE_OVERLAP_CONTAINMENT
    )


def _hit_quality(hit: dict) -> tuple[float, int, int, int]:
    """Higher tuple = higher quality item when breaking ties between near-duplicates."""
    raw_score = hit.get("score")
    score = float(raw_score) if isinstance(raw_score, int | float) else 0.0
    text = str(hit.get("text") or "")
    not_truncated = int(not text.rstrip().endswith(TRUNCATED_SUFFIX))
    has_provenance = int(
        bool(hit.get("document_id") or hit.get("tags") or hit.get("metadata"))
    )
    return (
        score,
        not_truncated,
        has_provenance,
        len(_content_tokens(text)),
    )


def _suppressed_entry(
    hit: dict, reason: str, *, kept_id: str = "", pr: str = ""
) -> dict:
    entry = {"id": hit["id"], "scope": hit["scope"], "reason": reason}
    if kept_id:
        entry["kept_id"] = kept_id
    if pr:
        entry["pr"] = pr
    return entry


def _find_duplicate_match(hit: dict, chosen: list[dict]) -> tuple[int, str] | None:
    for idx, other in enumerate(chosen):
        if _similar(hit["text"], other["text"]):
            same_id = bool(hit["id"] and hit["id"] == other["id"])
            return idx, ("exact_id" if same_id else "near_duplicate")
    return None


def _dedup_hits(
    candidates: list[dict],
    limit: int,
    *,
    query: str = "",
    known_repos: set[str] | None = None,
    bot_limit: int | None = None,
) -> tuple[list[dict], list[dict]]:
    """Conservatively suppress near-duplicates and cross-repo PR collisions."""
    query_scoped_prs, _ = _extract_scoped_prs(query, known_repos=known_repos)
    chosen: list[dict] = []
    suppressed: list[dict] = []
    bot_kept = 0
    for hit in candidates:
        pr_mismatch = _pr_disambiguation_reason(hit, query_scoped_prs)
        if pr_mismatch is not None:
            reason, pr_num = pr_mismatch
            suppressed.append(_suppressed_entry(hit, reason, pr=pr_num))
            continue

        matched = _find_duplicate_match(hit, chosen)
        if matched is not None:
            idx, match_reason = matched
            other = chosen[idx]
            if (
                hit["scope"] == other["scope"]
                and match_reason == "near_duplicate"
                and _hit_quality(hit) > _hit_quality(other)
            ):
                chosen[idx] = hit
                suppressed.append(
                    _suppressed_entry(other, match_reason, kept_id=hit["id"])
                )
            else:
                suppressed.append(
                    _suppressed_entry(hit, match_reason, kept_id=other["id"])
                )
            continue

        if bot_limit is not None and hit["scope"] == "bot" and bot_kept >= bot_limit:
            continue
        if len(chosen) >= limit:
            break
        chosen.append(hit)
        if hit["scope"] == "bot":
            bot_kept += 1
    return chosen, suppressed


def _merge(first: list[dict], shared: list[dict], limit: int) -> list[dict]:
    """Bot-scoped hits first, then user-wide ones, without near-duplicates."""
    chosen, _ = _dedup_hits([*first, *shared], limit)
    return chosen


def _normalize_cached_model(model_id: str, value: object) -> dict | None:
    """Normalize a cached mental-model entry (dict or legacy formatted string)."""
    if value is None:
        return None
    if isinstance(value, dict):
        content = str(value.get("content") or "").strip()
        if not content:
            return None
        return {
            "id": str(value.get("id") or model_id),
            "name": str(value.get("name") or model_id),
            "content": content,
        }
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.startswith("### ") and "\n" in text:
            header, rest = text.split("\n", 1)
            name = header[4:].strip() or model_id
            content = rest.strip()
        else:
            name = model_id
            content = text
        return {"id": model_id, "name": name, "content": content} if content else None
    return None


def _format_model(model: dict) -> str:
    return f"### {model['name']}\n{model['content']}"


def _last_whitespace(text: str) -> int:
    for idx in range(len(text) - 1, -1, -1):
        if text[idx].isspace():
            return idx
    return -1


def _trim_text(
    text: str, max_chars: int, *, prefer_lines: bool = False
) -> tuple[str, bool]:
    """Deterministically trim text to <= max_chars at a clean boundary.

    Returns ``("", True)`` when ``max_chars`` cannot even fit the truncation
    marker so callers never emit unmarked fragments.
    """
    if len(text) <= max_chars:
        return text, False
    if max_chars <= len(TRUNCATED_SUFFIX):
        return "", True
    body_limit = max_chars - len(TRUNCATED_SUFFIX)
    prefix = text[:body_limit]
    cut = prefix
    if prefer_lines:
        nl = prefix.rfind("\n")
        if nl >= body_limit // 2:
            cut = prefix[:nl]
        else:
            sp = _last_whitespace(prefix)
            if sp >= body_limit // 2:
                cut = prefix[:sp]
    else:
        sp = _last_whitespace(prefix)
        if sp >= body_limit // 2:
            cut = prefix[:sp]
    cut = cut.rstrip()
    if not cut:
        fallback = prefix.rstrip()
        if not fallback:
            return "", True
        cut = fallback
    return cut + TRUNCATED_SUFFIX, True


def _allocate_waterfill(sizes: list[int], budget: int) -> list[int]:
    """Water-filling share: short items keep full size; oversized share the rest."""
    if not sizes or budget <= 0:
        return [0] * len(sizes)
    alloc = [0] * len(sizes)
    remaining = list(range(len(sizes)))
    budget_left = budget
    while remaining and budget_left > 0:
        share = budget_left // len(remaining)
        short = [i for i in remaining if sizes[i] <= share]
        if short:
            for i in short:
                alloc[i] = sizes[i]
                budget_left -= sizes[i]
            remaining = [i for i in remaining if i not in short]
        else:
            rem = budget_left % len(remaining)
            for pos, i in enumerate(remaining):
                alloc[i] = share + (1 if pos < rem else 0)
            budget_left = 0
            break
    return alloc


def _select_fact_floors(
    full_lines: list[str], avail_total: int
) -> tuple[list[int], list[int]]:
    """Select leading facts in relevance order with minimum line floors."""
    min_truncated_line = 2 + MIN_TRUNCATED_FACT_CHARS + len(TRUNCATED_SUFFIX)
    min_first_line = 2 + MIN_USABLE_FACT_SNIPPET_CHARS + len(TRUNCATED_SUFFIX)
    kept_indices: list[int] = []
    min_allocs: list[int] = []
    min_used = 0
    for index, full_line in enumerate(full_lines):
        sep_cost = 1 if kept_indices else 0
        needed = min(len(full_line), min_truncated_line)
        if not kept_indices and needed > avail_total:
            needed = min(len(full_line), min_first_line)
        if min_used + sep_cost + needed > avail_total:
            break
        kept_indices.append(index)
        min_allocs.append(needed)
        min_used += sep_cost + needed
    return kept_indices, min_allocs


def _fit_facts(
    hits: list[dict], max_chars: int, *, prefix: str = ""
) -> tuple[str, list[dict], list[str], bool]:
    """Fit recalled facts in relevance order within max_chars via water-filling.

    Shorter facts survive verbatim instead of being starved by an oversized
    first fact; trailing lower-relevance facts that cannot fit a usable snippet
    are dropped cleanly without emitting unmarked fragments.
    """
    if not hits or max_chars <= len(prefix):
        return "", [], [h["id"] for h in hits], bool(hits)

    full_lines = [f"- {h['text']}" for h in hits]
    full_block = prefix + "\n".join(full_lines)
    if len(full_block) <= max_chars:
        included = [
            {"id": h["id"], "scope": h["scope"], "text": h["text"][:500]} for h in hits
        ]
        return full_block, included, [], False

    avail_total = max_chars - len(prefix)
    kept_indices, min_allocs = _select_fact_floors(full_lines, avail_total)
    if not kept_indices:
        return "", [], [h["id"] for h in hits], True

    surplus = avail_total - sum(min_allocs) - (len(kept_indices) - 1)
    extras = _allocate_waterfill(
        [
            len(full_lines[i]) - floor
            for i, floor in zip(kept_indices, min_allocs, strict=True)
        ],
        surplus,
    )
    allocs = [floor + extra for floor, extra in zip(min_allocs, extras, strict=True)]

    lines: list[str] = []
    included: list[dict] = []
    dropped_ids: list[str] = []
    for index, share in zip(kept_indices, allocs, strict=True):
        hit = hits[index]
        full_line = full_lines[index]
        if len(full_line) <= share:
            lines.append(full_line)
            included.append(
                {"id": hit["id"], "scope": hit["scope"], "text": hit["text"][:500]}
            )
            continue
        trimmed, _ = _trim_text(hit["text"], share - 2, prefer_lines=False)
        if trimmed:
            lines.append(f"- {trimmed}")
            included.append(
                {
                    "id": hit["id"],
                    "scope": hit["scope"],
                    "text": trimmed[:500],
                    "truncated": True,
                }
            )
        else:
            dropped_ids.append(hit["id"])

    dropped_ids.extend(h["id"] for h in hits[len(kept_indices) :])
    if not lines:
        return "", [], [h["id"] for h in hits], True
    return prefix + "\n".join(lines), included, dropped_ids, True


def _fit_models(
    models: list[dict], max_chars: int
) -> tuple[str, list[str], list[str], list[str], bool]:
    """Fit mental models in configured order with fair water-filling shares."""
    if not models or max_chars <= 0:
        return "", [], [], [m["id"] for m in models], bool(models)
    fulls = [_format_model(m) for m in models]
    joined = SECTION_SEP.join(fulls)
    if len(joined) <= max_chars:
        return joined, [m["id"] for m in models], [], [], False

    # Keep models in configured order that can fit both their full header and
    # a usable content snippet (never emitting header-only stubs).
    kept: list[dict] = []
    kept_headers: list[str] = []
    kept_min_contents: list[int] = []
    omitted_ids: list[str] = []
    min_used = 0
    for model in models:
        header = f"### {model['name']}\n"
        min_content = min(len(model["content"]), MIN_MODEL_SNIPPET_CHARS)
        min_total = len(header) + min_content
        sep_cost = len(SECTION_SEP) if kept else 0
        if min_used + sep_cost + min_total <= max_chars:
            kept.append(model)
            kept_headers.append(header)
            kept_min_contents.append(min_content)
            min_used += sep_cost + min_total
        else:
            omitted_ids.append(model["id"])

    if not kept:
        return "", [], [], omitted_ids, True

    surplus = max_chars - min_used
    content_extras = _allocate_waterfill(
        [
            len(m["content"]) - min_c
            for m, min_c in zip(kept, kept_min_contents, strict=True)
        ],
        surplus,
    )
    content_allocs = [
        min_c + extra
        for min_c, extra in zip(kept_min_contents, content_extras, strict=True)
    ]

    rendered_parts: list[str] = []
    included_ids: list[str] = []
    truncated_ids: list[str] = []
    for model, header, content_share in zip(
        kept, kept_headers, content_allocs, strict=True
    ):
        content = model["content"]
        if len(content) <= content_share:
            rendered_parts.append(f"{header}{content}")
            included_ids.append(model["id"])
            continue
        trimmed_content, _ = _trim_text(content, content_share, prefer_lines=True)
        if trimmed_content:
            rendered_parts.append(f"{header}{trimmed_content}")
            included_ids.append(model["id"])
            truncated_ids.append(model["id"])
        else:
            omitted_ids.append(model["id"])
    if not rendered_parts:
        return "", [], [], omitted_ids, True
    return (
        SECTION_SEP.join(rendered_parts),
        included_ids,
        truncated_ids,
        omitted_ids,
        True,
    )


def _memory_meta(
    facts_state: tuple[list[dict], list[str]],
    models_state: tuple[list[str], list[str], list[str]],
    *,
    recalled_count: int,
    truncated: bool,
) -> dict:
    facts, dropped_fact_ids = facts_state
    mental_models, truncated_models, omitted_models = models_state
    return {
        "ids": [f["id"] for f in facts],
        "facts": facts,
        "recalled_count": recalled_count,
        "dropped_fact_ids": dropped_fact_ids,
        "mental_models": mental_models,
        "truncated_models": truncated_models,
        "omitted_models": omitted_models,
        "truncated": truncated,
    }


def _render_combined_memory(
    models: list[dict], hits: list[dict], max_chars: int
) -> tuple[str, dict, bool]:
    """Assemble both models and recalled facts within max_chars."""
    models_full = SECTION_SEP.join(_format_model(m) for m in models)
    facts_full = FACTS_HEADER + "\n".join(f"- {h['text']}" for h in hits)
    if len(models_full) + len(SECTION_SEP) + len(facts_full) <= max_chars:
        inc_facts = [
            {"id": h["id"], "scope": h["scope"], "text": h["text"][:500]} for h in hits
        ]
        return (
            f"{models_full}{SECTION_SEP}{facts_full}",
            _memory_meta(
                (inc_facts, []),
                ([m["id"] for m in models], [], []),
                recalled_count=len(hits),
                truncated=False,
            ),
            True,
        )

    # Under very tiny budgets that cannot hold both a model snippet and a usable
    # recalled fact, prioritize turn-relevant recalled facts.
    min_combined = max(
        2 * MIN_COMBINED_MODEL_CHARS + len(SECTION_SEP),
        MIN_COMBINED_MODEL_CHARS + len(SECTION_SEP) + len(FACTS_HEADER) + 40,
    )
    if max_chars < min_combined:
        body, inc_facts, drop_ids, _ = _fit_facts(hits, max_chars, prefix="")
        return (
            body,
            _memory_meta(
                (inc_facts, drop_ids),
                ([], [], [m["id"] for m in models]),
                recalled_count=len(hits),
                truncated=True,
            ),
            False,
        )

    usable = max_chars - len(SECTION_SEP)
    facts_floor = int(usable * FACT_BUDGET_SHARE)
    models_floor = usable - facts_floor
    if len(facts_full) <= facts_floor:
        facts_budget = len(facts_full)
    elif len(models_full) <= models_floor:
        facts_budget = usable - len(models_full)
    else:
        facts_budget = facts_floor

    facts_body, inc_facts, drop_ids, facts_trunc = _fit_facts(
        hits, facts_budget, prefix=FACTS_HEADER
    )
    models_budget = (
        max_chars - len(SECTION_SEP) - len(facts_body) if facts_body else max_chars
    )
    models_body, inc_models, trunc_models, omit_models, models_trunc = _fit_models(
        models, models_budget
    )
    if not models_body:
        # No model could fit a usable snippet; give the full budget to facts.
        facts_body, inc_facts, drop_ids, facts_trunc = _fit_facts(
            hits, max_chars, prefix=""
        )
    body = (
        f"{models_body}{SECTION_SEP}{facts_body}"
        if models_body and facts_body
        else (models_body or facts_body)
    )
    any_trunc = facts_trunc or models_trunc or bool(omit_models) or bool(drop_ids)
    return (
        body,
        _memory_meta(
            (inc_facts, drop_ids),
            (inc_models, trunc_models, omit_models),
            recalled_count=len(hits),
            truncated=any_trunc,
        ),
        not any_trunc,
    )


def render_memory_block(
    models: list[dict], hits: list[dict], budget_tokens: int
) -> tuple[str, dict, bool]:
    """Assemble models and recalled facts deterministically within budget_tokens.

    Returns ``(body, meta, complete)``. Recalled facts receive a protected budget
    share whenever both models and facts are present so oversized mental models
    cannot truncate away turn-relevant recalled facts; unused budget from either
    half flows automatically to the other.
    """
    max_chars = max(0, budget_tokens) * CHARS_PER_TOKEN
    if max_chars <= 0 or (not models and not hits):
        return (
            "",
            _memory_meta(
                ([], [h["id"] for h in hits]),
                ([], [], [m["id"] for m in models]),
                recalled_count=len(hits),
                truncated=bool(models or hits),
            ),
            not (models or hits),
        )
    if not models:
        body, inc_facts, drop_ids, trunc = _fit_facts(hits, max_chars, prefix="")
        return (
            body,
            _memory_meta(
                (inc_facts, drop_ids),
                ([], [], []),
                recalled_count=len(hits),
                truncated=trunc,
            ),
            not trunc,
        )
    if not hits:
        body, inc_models, trunc_models, omit_models, trunc = _fit_models(
            models, max_chars
        )
        return (
            body,
            _memory_meta(
                ([], []),
                (inc_models, trunc_models, omit_models),
                recalled_count=0,
                truncated=trunc,
            ),
            not trunc,
        )
    return _render_combined_memory(models, hits, max_chars)


class MemorySource(ContextSource):
    """The prefetch block. Empty when nothing clears the floors."""

    def __init__(
        self,
        plugin: HindsightMemoryPlugin,
        session,
        message: str,
        bot: str,
        *,
        skip_prefetch: bool = False,
    ):
        self.plugin = plugin
        self.session = session
        self.message = message
        self.bot = bot
        self.weight = 1.0
        self.skip_prefetch = skip_prefetch
        self._prefetched: dict | None = None

    def render(self, budget_tokens: int) -> ContextSection | None:
        if budget_tokens <= 0 or self.skip_prefetch:
            return None
        if self._prefetched is None:
            self._prefetched = self.plugin.prefetch_block(
                self.session, self.message, self.bot
            )
        found = self._prefetched
        models = found.get("models") or []
        hits = found.get("hits") or []
        if not models and not hits:
            if not found.get("text"):
                return None
            # Fallback if a test/caller monkeypatched prefetch_block with text only.
            text, truncated = _trim_text(
                found["text"], budget_tokens * CHARS_PER_TOKEN, prefer_lines=True
            )
            if not text:
                return None
            details = dict(found.get("details") or {})
            details["truncated"] = truncated
            return ContextSection(
                TITLE,
                text,
                estimate_tokens(text),
                complete=True,
                details={"hindsight": details},
            )
        body, meta, _complete = render_memory_block(models, hits, budget_tokens)
        if not body:
            return None
        details = dict(found.get("details") or {})
        details.update(
            ids=meta["ids"],
            facts=meta["facts"],
            recalled_count=meta["recalled_count"],
            dropped_fact_ids=meta["dropped_fact_ids"],
            truncated=meta["truncated"],
            truncated_models=meta["truncated_models"],
            omitted_models=meta["omitted_models"],
        )
        if meta["mental_models"]:
            details["mental_models"] = meta["mental_models"]
        else:
            details.pop("mental_models", None)
        # Keep MemorySource strictly bounded to its allocated weight share
        # (complete=True) so truncated mental models never steal spare budget
        # from Recent messages or re-inflate on short conversations.
        return ContextSection(
            TITLE,
            body,
            estimate_tokens(body),
            complete=True,
            details={"hindsight": details},
        )


class HindsightMemoryPlugin(BotPlugin):
    name = "hindsight_memory"
    description = "Recall or save long-term Hindsight memory; reflect is slower"

    def delegate_unapproved_exec(self) -> bool:
        return False

    @property
    def skill_name(self) -> str:
        return "hindsight_memory"

    @property
    def skill_instructions(self) -> str:
        return "Use memory_recall for targeted facts, memory_reflect for slower synthesis, and memory_retain when explicitly asked to remember something."

    def on_load(self) -> None:
        self.bank = str(self.config.get("bank", "ergonaut"))
        self.retain = self.config.get("retain", "after_turn")
        self.prefetch = self.config.get("prefetch", "every_turn")
        if self.retain is False:
            self.retain = "off"
        if self.prefetch is False:
            self.prefetch = "off"
        if self.retain not in RETAIN_MODES or self.prefetch not in PREFETCH_MODES:
            msg = "Invalid hindsight_memory retain or prefetch mode"
            raise ValueError(msg)
        self.top_k = max(1, int(self.config.get("top_k", 5)))
        self.budget = self.config.get("budget", "low")
        if self.budget not in BUDGETS:
            msg = "hindsight_memory budget must be low, mid or high"
            raise ValueError(msg)
        self.timeout = max(0.1, float(self.config.get("timeout_seconds", 3)))
        self.min_score = float(self.config.get("min_score", DEFAULT_MIN_SCORE))
        self.min_score_shared = float(
            self.config.get("min_score_shared", DEFAULT_MIN_SCORE_SHARED)
        )
        for floor in (self.min_score, self.min_score_shared):
            if not 0 <= floor <= 1:
                msg = "hindsight_memory min_score must be between 0 and 1"
                raise ValueError(msg)
        self.scope = self.config.get("scope", "bot_first")
        if self.scope not in SCOPES:
            msg = "hindsight_memory scope must be bot_first or user"
            raise ValueError(msg)
        self.telegram_users = {str(u) for u in self.config.get("telegram_users") or []}
        self.mental_models = [str(m) for m in self.config.get("mental_models") or []]
        self.top_k_with_models = max(
            1, int(self.config.get("top_k_with_models", min(3, self.top_k)))
        )
        from django_ergo.plugins.hindsight_pr_events import PrEventsConfig

        self.pr_events = PrEventsConfig(
            self.config.get("pr_events") or {},
            list(getattr(getattr(self.bot, "definition", None), "pull_requests", [])),
        )
        from django_ergo.decisions.memory_gate import (
            DEFAULT_RETENTION_CONFIDENCE_THRESHOLD,
        )

        self.retention_gate = bool(self.config.get("retention_gate", True))
        self.retention_gate_timeout = max(
            0.1,
            float(
                self.config.get(
                    "retention_gate_timeout_seconds", min(self.timeout, 3.0)
                )
            ),
        )
        self.retention_gate_min_confidence = float(
            self.config.get(
                "retention_gate_min_confidence",
                DEFAULT_RETENTION_CONFIDENCE_THRESHOLD,
            )
        )
        if not 0 <= self.retention_gate_min_confidence <= 1:
            msg = (
                "hindsight_memory retention_gate_min_confidence must be between 0 and 1"
            )
            raise ValueError(msg)
        self.retention_gate_persist = bool(
            self.config.get("retention_gate_persist", True)
        )
        self.retention_gate_model = self.config.get("retention_gate_model")
        self._retention_gate_client = self.config.get("retention_gate_client")
        self._retention_gate_cache: dict[str, dict] = {}
        self.enabled = _service() is not None
        if not self.enabled:
            logger.warning("Hindsight memory disabled: HINDSIGHT_URL is unset")

    def _bank(self, ctx) -> str:
        # Config owns bank selection. A later per-bot/user template can use
        # this method without adding bank to any model-visible tool schema.
        return self.bank

    def _emit(self, event: str, outcome: str, **fields) -> None:
        try:
            signals.memory_event.send_robust(
                sender=type(self),
                plugin=self.name,
                bot_name=getattr(self.bot, "name", ""),
                event=event,
                outcome=outcome,
                reason=fields.pop("reason", ""),
                duration=fields.pop("duration", 0.0),
                count=fields.pop("count", 0),
            )
        except Exception:  # noqa: BLE001 - observation never breaks a turn
            logger.debug("memory_event receiver failed", exc_info=True)

    # -- who wrote the turn ----------------------------------------------------

    def machine_turn(self, meta: dict | None) -> str:
        """Why this turn was not written by a person, or "" for a human turn."""
        meta = meta or {}
        author = meta.get("message_author") or {}
        kind = author.get("kind")
        if kind == "telegram_user":
            if str(author.get("ref")) not in self.telegram_users:
                return "telegram_unmapped"
        elif author and kind != "django_user":
            return "author"
        if meta.get("message_provenance"):
            return "provenance"
        if meta.get("recurring_wake") or meta.get("periodic_checkins"):
            return "recurring_wake"
        return ""

    # -- tags and items --------------------------------------------------------

    def _tags(self, session, source: str = "chat") -> list[str]:
        tags = [f"bot:{self.bot.name}", f"chat:{session.id}", f"user:{session.user_id}"]
        if session.parent_id:
            tags.append(f"thread:{session.id}")
        tags.append(f"source:{source}")
        return tags

    def _item(
        self,
        session,
        content: str,
        *,
        document_id: str | None = None,
        source: str = "chat",
    ) -> dict:
        tags = self._tags(session, source)
        item = {
            "content": content,
            "timestamp": timezone.now().isoformat(),
            "context": CHAT_CONTEXT.format(bot=self.bot.name),
            "tags": tags,
            "metadata": {tag.split(":", 1)[0]: tag.split(":", 1)[1] for tag in tags},
        }
        if document_id:
            item["document_id"] = document_id
        return item

    def _privacy(self, session, *, reflect: bool = False) -> tuple[str, list[str]]:
        """(refusal or "", the restricted origin's policy names) for sending to
        or reading from this plugin's bank (``bots.pools.memory_refusal``)."""
        from django_ergo.bots import pools

        bank = self._bank(None)
        if getattr(self.bot, "providers", None) is None:  # no deployment config
            origin = list(pools.current_origin())
            return ("this work is under a privacy policy" if origin else ""), origin
        refusal = pools.memory_refusal(self.bot, session, bank, reflect=reflect)
        return refusal, list(pools.privacy_for(self.bot, session).names)

    def _retain(
        self,
        session,
        content: str,
        *,
        document_id: str | None = None,
        source: str = "chat",
    ) -> None:
        if self.enabled and content.strip():
            refusal, origin = self._privacy(session)
            if refusal:
                self._emit("retain", "skipped", reason="privacy")
                return
            bank = self._bank(None)
            item = self._item(session, content, document_id=document_id, source=source)
            if origin:
                from django_ergo.bots import pools

                # Labelled, and carried through the queue so the worker posts
                # only to the bank this policy approved (retain_item).
                item["tags"] = [*item["tags"], *(f"privacy:{n}" for n in origin)]
                item["metadata"][pools.ORIGIN_KEY] = ",".join(origin)
                item[PRIVACY_ITEM_KEY] = {"origin": origin, "banks": [bank]}
            try:
                _pool.submit(_enqueue, bank, item)
                self._emit("retain", "queued")
            except Exception:
                logger.exception(
                    "Could not schedule Hindsight retain for bank %s", self.bank
                )

    # -- recall ----------------------------------------------------------------

    def _scope(self, session) -> dict:
        return {"tags": [f"user:{session.user_id}"], "tags_match": "any_strict"}

    def _bot_scope(self, session) -> dict:
        return {
            "tag_groups": [
                {
                    "and": [
                        {"tags": [f"bot:{self.bot.name}"], "match": "any_strict"},
                        {"tags": [f"user:{session.user_id}"], "match": "any_strict"},
                    ]
                }
            ]
        }

    def _recall_payload(self, query: str, scope: dict, floor: float | None) -> dict:
        payload = {
            "query": query,
            "budget": self.budget,
            "max_tokens": 1000,
            "prefer_observations": True,
            "query_timestamp": timezone.now().strftime("%Y-%m-%dT%H:%M:%S"),
            **scope,
        }
        if floor:
            payload["min_scores"] = {"reranker": floor}
        return payload

    def _recall_hits(
        self, query: str, scope: dict, floor: float | None, timeout: float, label: str
    ) -> list[dict]:
        data = _post(
            self.bank,
            "memories/recall",
            self._recall_payload(query, scope, floor),
            timeout,
        )
        hits = []
        for item in data.get("results", []):
            if not item.get("text"):
                continue
            hit: dict = {
                "id": str(item.get("id") or ""),
                "text": item["text"],
                "scope": label,
            }
            score = item.get("score")
            if score is None:
                score = item.get("rerank_score")
            if isinstance(score, int | float):
                hit["score"] = float(score)
            if item.get("document_id"):
                hit["document_id"] = str(item["document_id"])
            if isinstance(item.get("tags"), list):
                hit["tags"] = [str(t) for t in item["tags"]]
            if isinstance(item.get("metadata"), dict):
                hit["metadata"] = dict(item["metadata"])
            hits.append(hit)
        return hits

    def _recall(self, session, query: str, *, timeout: float) -> str:
        """The explicit memory_recall tool: user-wide, no floor, observation-first."""
        if refusal := self._privacy(session)[0]:
            return f"Memory recall refused: {refusal}."
        hits = self._recall_hits(query, self._scope(session), None, timeout, "tool")
        return "\n".join(f"- {hit['text']}" for hit in hits[: self.top_k])

    def _fetch_model(self, model_id: str, timeout: float) -> dict | None:
        key = (self.bank, model_id)
        data = _request(
            "GET", self.bank, f"mental-models/{quote(model_id, safe='')}", None, timeout
        )
        content = (data.get("content") or "").strip()
        name = data.get("name") or model_id
        entry = {"id": model_id, "name": name, "content": content} if content else None
        with _models_lock:
            _models_cache[key] = (time.monotonic(), entry)
        return entry

    def _fetch_models(self, deadline: float) -> list[dict]:
        """Cached mental model entries in configured order; cold fetches respect deadline."""
        now = time.monotonic()
        by_id: dict[str, dict | None] = {}
        missing, futures = [], []
        for model_id in self.mental_models:
            with _models_lock:
                cached = _models_cache.get((self.bank, model_id))
            if cached and now - cached[0] < MODELS_TTL:
                by_id[model_id] = _normalize_cached_model(model_id, cached[1])
            else:
                missing.append(model_id)
                futures.append(
                    _recall_pool.submit(self._fetch_model, model_id, self.timeout)
                )
        if futures:
            done, _ = wait(futures, timeout=max(0.0, deadline - time.monotonic()))
            for model_id, future in zip(missing, futures, strict=True):
                if future in done and not future.exception():
                    by_id[model_id] = _normalize_cached_model(model_id, future.result())
                    continue
                with _models_lock:
                    stale = _models_cache.get((self.bank, model_id))
                if stale:
                    by_id[model_id] = _normalize_cached_model(model_id, stale[1])
        return [
            entry
            for model_id in self.mental_models
            if (entry := by_id.get(model_id)) is not None
        ]

    def _models_text(self, deadline: float) -> tuple[str, list[str]]:
        """Cached mental model contents. A cold fetch never waits past the deadline."""
        models = self._fetch_models(deadline)
        return SECTION_SEP.join(_format_model(m) for m in models), [
            m["id"] for m in models
        ]

    def _start_passes(self, session, message: str) -> dict:
        """Start the recall requests: bot-scoped and shared, or one user-wide."""
        submit = _recall_pool.submit
        if self.scope == "user":
            return {
                "user": submit(
                    self._recall_hits,
                    message,
                    self._scope(session),
                    self.min_score,
                    self.timeout,
                    "user",
                )
            }
        return {
            "bot": submit(
                self._recall_hits,
                message,
                self._bot_scope(session),
                self.min_score,
                self.timeout,
                "bot",
            ),
            "shared": submit(
                self._recall_hits,
                message,
                self._scope(session),
                self.min_score_shared,
                self.timeout,
                "shared",
            ),
        }

    def _known_repos(self) -> set[str]:
        repos: set[str] = set()
        definition = getattr(self.bot, "definition", None)
        for repo in getattr(definition, "pull_requests", None) or []:
            repos.add(str(repo))
        pr_events = getattr(self, "pr_events", None)
        for repo in getattr(pr_events, "repos", None) or []:
            repos.add(str(repo))
        return repos

    def _select_hits(
        self, got: dict[str, list[dict]], limit: int, *, query: str = ""
    ) -> tuple[list[dict], list[dict]]:
        known_repos = self._known_repos()
        if self.scope == "user":
            return _dedup_hits(
                got.get("user", []), limit, query=query, known_repos=known_repos
            )
        first_n = max(1, limit - 2)
        return _dedup_hits(
            [*got.get("bot", []), *got.get("shared", [])],
            limit,
            query=query,
            known_repos=known_repos,
            bot_limit=first_n,
        )

    def _choose(
        self, got: dict[str, list[dict]], limit: int, *, query: str = ""
    ) -> list[dict]:
        hits, _ = self._select_hits(got, limit, query=query)
        return hits

    def prefetch_block(self, session, message: str, bot: str = "") -> dict:  # noqa: C901, PLR0912
        """{"text", "details", "models", "hits"} within the timeout."""
        started = time.monotonic()
        deadline = started + self.timeout
        details: dict = {"outcome": "empty", "ids": [], "facts": []}
        try:
            models_future = None
            if self.mental_models:
                models_future = _recall_pool.submit(self._fetch_models, deadline)
            futures = self._start_passes(session, message)
            models_list: list[dict] = []
            if models_future is not None:
                done, _ = wait(
                    [models_future], timeout=max(0, deadline - time.monotonic())
                )
                if models_future in done and not models_future.exception():
                    models_list = models_future.result()
            models_text = SECTION_SEP.join(_format_model(m) for m in models_list)
            limit = (
                min(self.top_k, self.top_k_with_models) if models_list else self.top_k
            )
            done, pending = wait(
                futures.values(), timeout=max(0, deadline - time.monotonic())
            )
            got, errors = {}, 0
            for label, future in futures.items():
                if future not in done:
                    future.cancel()
                elif future.exception():
                    errors += 1
                    logger.warning(
                        "Hindsight prefetch failed for bank %s: %s",
                        self.bank,
                        future.exception(),
                    )
                else:
                    got[label] = future.result()
            hits, suppressed = self._select_hits(got, limit, query=message)
            if not hits and pending:
                outcome = "timeout"
                logger.warning("Hindsight prefetch timed out for bank %s", self.bank)
            elif not hits and errors:
                outcome = "error"
            else:
                outcome = "ok" if hits or models_list else "empty"
            details.update(
                outcome=outcome,
                ids=[h["id"] for h in hits],
                facts=[
                    {"id": h["id"], "scope": h["scope"], "text": h["text"][:500]}
                    for h in hits
                ],
                suppressed_facts=suppressed,
                suppressed_count=len(suppressed),
            )
            if models_list:
                details["mental_models"] = [m["id"] for m in models_list]
            self._emit(
                "prefetch",
                outcome,
                duration=time.monotonic() - started,
                count=len(hits),
            )
            facts = "\n".join(f"- {h['text']}" for h in hits)
            if models_text and facts:
                facts = f"{models_text}{SECTION_SEP}{FACTS_HEADER}{facts}"
            return {
                "text": facts or models_text,
                "details": details,
                "models": models_list,
                "hits": hits,
            }
        except Exception:  # prefetch is best effort
            logger.exception("Hindsight prefetch failed for bank %s", self.bank)
            details["outcome"] = "error"
            self._emit("prefetch", "error", duration=time.monotonic() - started)
            return {"text": "", "details": details, "models": [], "hits": []}

    # -- tools -----------------------------------------------------------------

    def _delegate_bank_blocked(self, ctx) -> bool:
        from django_ergo.bots.delegate import delegate_hindsight_bank_safe

        owner = str(((getattr(ctx, "turn", None) or {}).get("delegate_owner")) or "")
        return bool(
            owner and not delegate_hindsight_bank_safe(self.bot, self._bank(ctx), owner)
        )

    def make_toolkit(self, ctx):  # noqa: C901
        plugin = self

        @bot_tool(name="memory_recall")
        def recall(query: str) -> str:
            """Search long-term memory for relevant facts."""
            from django_ergo.bots.policy_review import is_restricted_actor

            if is_restricted_actor(ctx):
                return "Memory recall is not available for restricted actor turns."
            if plugin._delegate_bank_blocked(ctx):  # noqa: SLF001
                return "Memory recall is disabled on delegated turns for shared or unverified Hindsight banks."
            return plugin._recall(ctx.session, query, timeout=plugin.timeout)  # noqa: SLF001

        @bot_tool(name="memory_reflect")
        def reflect(question: str) -> str:
            """Ask Hindsight to synthesize an answer from memory. This can be slow."""
            from django_ergo.bots.policy_review import is_restricted_actor

            if is_restricted_actor(ctx):
                return "Memory reflect is not available for restricted actor turns."
            if plugin._delegate_bank_blocked(ctx):  # noqa: SLF001
                return "Memory reflect is disabled on delegated turns for shared or unverified Hindsight banks."
            refusal = plugin._privacy(ctx.session, reflect=True)[0]  # noqa: SLF001
            if refusal:
                return f"Memory reflect refused: {refusal}."
            data = _post(
                plugin._bank(ctx),  # noqa: SLF001
                "reflect",
                {
                    "query": question,
                    "budget": plugin.budget,
                    **plugin._scope(ctx.session),  # noqa: SLF001
                },
                60,
            )
            return data.get("text", "")

        @bot_tool(name="memory_retain")
        def retain(text: str) -> str:
            """Save an explicitly requested fact to long-term memory."""
            from django_ergo.bots.policy_review import is_restricted_actor

            if is_restricted_actor(ctx):
                return "Not saved: memory retain is not available for restricted actor turns."
            if refusal := plugin._privacy(ctx.session)[0]:  # noqa: SLF001
                return f"Not saved: {refusal}."
            plugin._retain(ctx.session, text, source="explicit")  # noqa: SLF001
            return "Queued for memory."

        return FunctionToolkit([f.__bot_tool__ for f in (recall, reflect, retain)], ctx)

    def toolkits(self, ctx):
        return [self.make_toolkit(ctx)] if self.enabled else []

    def _prefetch_skip_reason(self, ctx, message: str) -> str | None:  # noqa: PLR0911
        from django_ergo.bots.policy_review import is_restricted_actor

        if not self.enabled or not message.strip() or self.prefetch == "off":
            return ""
        if is_restricted_actor(ctx):
            return "restricted_actor"
        if self._delegate_bank_blocked(ctx):
            return "delegate_shared_bank"
        if self._privacy(ctx.session)[0]:
            return "privacy"
        if self.prefetch == "new_session" and ctx.session.messages.exists():
            return "not_new_session"
        if reason := self.machine_turn(getattr(ctx, "turn", None)):
            return reason
        if (getattr(ctx, "turn", None) or {}).get("preturn_hindsight_skip"):
            return "preturn_router"
        return None

    def can_prefetch(self, ctx, message: str) -> bool:
        """Whether Hindsight prefetch would run on this turn before pre-turn gating."""
        return self._prefetch_skip_reason(ctx, message) is None

    def always_context_sources(self, ctx, message):
        reason = self._prefetch_skip_reason(ctx, message)
        if reason is not None:
            if reason:
                self._emit("prefetch", "skipped", reason=reason)
            return []
        return [MemorySource(self, ctx.session, message, self.bot.name)]

    # -- retain ----------------------------------------------------------------

    @staticmethod
    def _tool_names(session, call) -> list[str]:
        first = getattr(call, "first_sequence", None)
        if first is None:
            return []
        from django_ergo.conversation.models import MessageBlock

        blocks = MessageBlock.objects.filter(
            message__session=session,
            message__sequence__gte=first,
            block_type="tool_use",
        )
        last = getattr(call, "last_sequence", None)
        if last is not None:
            blocks = blocks.filter(message__sequence__lte=last)
        return list(blocks.values_list("tool_name", flat=True))

    def _skip_retain(self, reason: str) -> None:
        self._emit("retain", "skipped", reason=reason)

    async def _passes_retention_gate(self, session, message: str, content: str) -> bool:
        """Fail-safe DecisionAssistant gate blocking ephemeral ops noise before retain."""
        if not self.retention_gate:
            return True
        if has_explicit_retention_signal(message):
            return True
        from django_ergo.decisions.client import resolve_decisions_api_key
        from django_ergo.decisions.memory_gate import aclassify_turn_retention

        if self._retention_gate_client is None and not resolve_decisions_api_key():
            return True
        if len(self._retention_gate_cache) >= _RETENTION_CACHE_LIMIT:
            self._retention_gate_cache.clear()
        try:
            session_user = await sync_to_async(
                lambda: getattr(session, "user", None),
                thread_sensitive=True,
            )()
            decision = await aclassify_turn_retention(
                content,
                client=self._retention_gate_client,
                user=session_user,
                confidence_threshold=self.retention_gate_min_confidence,
                persist=self.retention_gate_persist,
                replay_cache=self._retention_gate_cache,
                timeout_seconds=self.retention_gate_timeout,
                model=self.retention_gate_model,
                metadata={
                    "bot": getattr(self.bot, "name", ""),
                    "session_id": str(getattr(session, "id", "")),
                },
            )
        except Exception:  # noqa: BLE001 - gate failures must fall back to retaining
            logger.warning(
                "Hindsight retention gate errored for bot=%s; retaining turn",
                getattr(self.bot, "name", ""),
                exc_info=True,
            )
            return True
        if not decision.retain:
            logger.info(
                "Hindsight retention gate skipped turn bot=%s session=%s choice=%s confidence=%.3f replayed=%s",
                getattr(self.bot, "name", ""),
                getattr(session, "id", ""),
                decision.choice,
                decision.confidence or 0.0,
                decision.replayed,
            )
            self._skip_retain("ephemeral_ops_noise")
            return False
        if decision.used_fallback:
            logger.debug(
                "Hindsight retention gate fallback to retain bot=%s session=%s reason=%s",
                getattr(self.bot, "name", ""),
                getattr(session, "id", ""),
                decision.fallback_reason,
            )
        return True

    def _pre_retain_skip_reason(self, session, message: str, result) -> str:
        if not message.strip() or not result.text.strip():
            return "empty"
        if result.error or result.needs_approval or result.call is None:
            return "failed"
        meta = result.call.metadata or {}
        from django_ergo.bots.policy_review import is_restricted_actor
        from django_ergo.bots.tools import ToolContext

        if is_restricted_actor(
            ToolContext(
                bot=self.bot,
                session=session,
                user=getattr(session, "user", None),
                turn=meta,
            )
        ):
            return "restricted_actor"
        if reason := self.machine_turn(meta):
            return reason
        return ""

    async def after_turn(self, session, message, result) -> None:
        if not self.enabled or self.retain != "after_turn":
            return
        if skip_reason := self._pre_retain_skip_reason(session, message, result):
            self._skip_retain(skip_reason)
            return
        try:
            tools = await sync_to_async(self._tool_names, thread_sensitive=True)(
                session, result.call
            )
        except Exception:  # noqa: BLE001 - the filter is an optimisation
            logger.debug("Could not read the turn's tool calls", exc_info=True)
            tools = []
        if tools and set(tools) <= CONFIG_READ_TOOLS and not has_decision(message):
            self._skip_retain("config_only")
            return
        reply = clean_assistant_text(result.text)
        content = f"User: {message}"
        if reply:
            content += f"\nAssistant: {reply}"
        refusal, origin = self._privacy(session)
        if refusal:
            self._skip_retain("privacy")
            return
        if not origin and not await self._passes_retention_gate(
            session, message, content
        ):
            return
        self._retain(session, content, document_id=f"ergonaut-turn-{result.call.pk}")
