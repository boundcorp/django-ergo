"""Opt-in Hindsight working memory. See docs/hindsight-memory.md."""

from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait
from urllib.parse import quote

import httpx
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
MIN_TRUNCATED_FACT_CHARS = 64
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
_WORDS = re.compile(r"[a-z0-9]+")
_models_cache: dict[tuple[str, str], tuple[float, dict | None]] = {}
_models_lock = threading.Lock()


def _service() -> tuple[str, str] | None:
    url = getattr(settings, "HINDSIGHT_URL", "").strip().rstrip("/")
    key = getattr(settings, "HINDSIGHT_API_KEY", "").strip()
    return (url, key) if url else None


def _request(method: str, bank: str, path: str, payload, timeout: float) -> dict:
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


def _tokens(text: str) -> set[str]:
    return set(_WORDS.findall(text.lower()))


def _similar(a: str, b: str) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return a.strip().lower() == b.strip().lower()
    return len(ta & tb) / len(ta | tb) >= DUPLICATE_SIMILARITY or ta <= tb or tb <= ta


def _merge(first: list[dict], shared: list[dict], limit: int) -> list[dict]:
    """Bot-scoped hits first, then user-wide ones, without near-duplicates."""
    chosen: list[dict] = []
    for hit in [*first, *shared]:
        if len(chosen) >= limit:
            break
        if any(_similar(hit["text"], other["text"]) for other in chosen):
            continue
        chosen.append(hit)
    return chosen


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
    """Deterministically trim text to <= max_chars at a clean boundary."""
    if len(text) <= max_chars:
        return text, False
    if max_chars <= 0:
        return "", True
    if max_chars <= len(TRUNCATED_SUFFIX):
        return text[:max_chars].rstrip(), True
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


def _fit_facts(
    hits: list[dict], max_chars: int, *, prefix: str = ""
) -> tuple[str, list[dict], list[str], bool]:
    """Fit recalled facts in relevance order within max_chars."""
    if not hits or max_chars <= len(prefix):
        return "", [], [h["id"] for h in hits], bool(hits)
    lines: list[str] = []
    included: list[dict] = []
    dropped_ids: list[str] = []
    used = len(prefix)
    any_truncated = False
    for index, hit in enumerate(hits):
        sep = "\n" if lines else ""
        full_line = f"- {hit['text']}"
        avail = max_chars - used - len(sep)
        if len(full_line) <= avail:
            lines.append(full_line)
            used += len(sep) + len(full_line)
            included.append(
                {"id": hit["id"], "scope": hit["scope"], "text": hit["text"][:500]}
            )
            continue
        any_truncated = True
        min_needed = (
            4 if not lines else MIN_TRUNCATED_FACT_CHARS + len(TRUNCATED_SUFFIX) + 2
        )
        if avail >= min_needed:
            trimmed, _ = _trim_text(hit["text"], avail - 2, prefer_lines=False)
            if trimmed:
                line = f"- {trimmed}"
                lines.append(line)
                used += len(sep) + len(line)
                included.append(
                    {
                        "id": hit["id"],
                        "scope": hit["scope"],
                        "text": hit["text"][:500],
                        "truncated": True,
                    }
                )
                dropped_ids.extend(h["id"] for h in hits[index + 1 :])
                break
        dropped_ids.extend(h["id"] for h in hits[index:])
        break
    if not lines:
        return "", [], [h["id"] for h in hits], True
    return prefix + "\n".join(lines), included, dropped_ids, any_truncated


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

    # Keep as many models (in configured order) as can fit a usable snippet.
    kept: list[dict] = []
    min_used = 0
    for model in models:
        header = f"### {model['name']}\n"
        needed = min(len(_format_model(model)), len(header) + MIN_MODEL_SNIPPET_CHARS)
        sep_cost = len(SECTION_SEP) if kept else 0
        if not kept or min_used + sep_cost + needed <= max_chars:
            kept.append(model)
            min_used += sep_cost + needed
        else:
            break
    omitted_ids = [m["id"] for m in models[len(kept) :]]
    sep_total = (len(kept) - 1) * len(SECTION_SEP)
    avail = max(0, max_chars - sep_total)
    kept_fulls = [_format_model(m) for m in kept]
    allocs = _allocate_waterfill([len(t) for t in kept_fulls], avail)

    rendered_parts: list[str] = []
    included_ids: list[str] = []
    truncated_ids: list[str] = []
    for model, full, share in zip(kept, kept_fulls, allocs, strict=True):
        if share <= 0:
            omitted_ids.append(model["id"])
            continue
        if len(full) <= share:
            rendered_parts.append(full)
            included_ids.append(model["id"])
            continue
        header = f"### {model['name']}\n"
        if share > len(header):
            trimmed_content, _ = _trim_text(
                model["content"], share - len(header), prefer_lines=True
            )
            part = (
                f"{header}{trimmed_content}"
                if trimmed_content
                else _trim_text(full, share, prefer_lines=False)[0]
            )
        else:
            part, _ = _trim_text(full, share, prefer_lines=False)
        if part:
            rendered_parts.append(part)
            included_ids.append(model["id"])
            truncated_ids.append(model["id"])
        else:
            omitted_ids.append(model["id"])
    return (
        SECTION_SEP.join(rendered_parts),
        included_ids,
        truncated_ids,
        omitted_ids,
        True,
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
            {
                "ids": [],
                "facts": [],
                "recalled_count": len(hits),
                "dropped_fact_ids": [h["id"] for h in hits],
                "mental_models": [],
                "truncated_models": [],
                "omitted_models": [m["id"] for m in models],
                "truncated": bool(models or hits),
            },
            not (models or hits),
        )

    if not models:
        body, inc_facts, drop_ids, trunc = _fit_facts(hits, max_chars, prefix="")
        return (
            body,
            {
                "ids": [f["id"] for f in inc_facts],
                "facts": inc_facts,
                "recalled_count": len(hits),
                "dropped_fact_ids": drop_ids,
                "mental_models": [],
                "truncated_models": [],
                "omitted_models": [],
                "truncated": trunc,
            },
            not trunc,
        )

    if not hits:
        body, inc_models, trunc_models, omit_models, trunc = _fit_models(
            models, max_chars
        )
        return (
            body,
            {
                "ids": [],
                "facts": [],
                "recalled_count": 0,
                "dropped_fact_ids": [],
                "mental_models": inc_models,
                "truncated_models": trunc_models,
                "omitted_models": omit_models,
                "truncated": trunc,
            },
            not trunc,
        )

    # Both models and recalled facts are present.
    models_full = SECTION_SEP.join(_format_model(m) for m in models)
    facts_full = FACTS_HEADER + "\n".join(f"- {h['text']}" for h in hits)
    if len(models_full) + len(SECTION_SEP) + len(facts_full) <= max_chars:
        body = f"{models_full}{SECTION_SEP}{facts_full}"
        inc_facts = [
            {"id": h["id"], "scope": h["scope"], "text": h["text"][:500]} for h in hits
        ]
        return (
            body,
            {
                "ids": [h["id"] for h in hits],
                "facts": inc_facts,
                "recalled_count": len(hits),
                "dropped_fact_ids": [],
                "mental_models": [m["id"] for m in models],
                "truncated_models": [],
                "omitted_models": [],
                "truncated": False,
            },
            True,
        )

    # Under very tiny budgets that cannot hold both a model snippet and a usable
    # recalled fact, prioritize turn-relevant recalled facts.
    min_combined = MIN_COMBINED_MODEL_CHARS + len(SECTION_SEP) + len(FACTS_HEADER) + 40
    if max_chars < min_combined:
        body, inc_facts, drop_ids, _ = _fit_facts(hits, max_chars, prefix="")
        return (
            body,
            {
                "ids": [f["id"] for f in inc_facts],
                "facts": inc_facts,
                "recalled_count": len(hits),
                "dropped_fact_ids": drop_ids,
                "mental_models": [],
                "truncated_models": [],
                "omitted_models": [m["id"] for m in models],
                "truncated": True,
            },
            False,
        )

    usable = max_chars - len(SECTION_SEP)
    facts_floor = int(usable * FACT_BUDGET_SHARE)
    models_floor = usable - facts_floor
    if len(facts_full) <= facts_floor:
        facts_budget = len(facts_full)
        models_budget = usable - facts_budget
    elif len(models_full) <= models_floor:
        models_budget = len(models_full)
        facts_budget = usable - models_budget
    else:
        facts_budget = facts_floor
        models_budget = models_floor

    facts_body, inc_facts, drop_ids, facts_trunc = _fit_facts(
        hits, facts_budget, prefix=FACTS_HEADER
    )
    if facts_body:
        models_budget = max_chars - len(SECTION_SEP) - len(facts_body)
    else:
        models_budget = max_chars

    models_body, inc_models, trunc_models, omit_models, models_trunc = _fit_models(
        models, models_budget
    )
    if models_body and facts_body:
        body = f"{models_body}{SECTION_SEP}{facts_body}"
    else:
        body = models_body or facts_body
    any_trunc = facts_trunc or models_trunc or bool(omit_models) or bool(drop_ids)
    return (
        body,
        {
            "ids": [f["id"] for f in inc_facts],
            "facts": inc_facts,
            "recalled_count": len(hits),
            "dropped_fact_ids": drop_ids,
            "mental_models": inc_models,
            "truncated_models": trunc_models,
            "omitted_models": omit_models,
            "truncated": any_trunc,
        },
        not any_trunc,
    )


class MemorySource(ContextSource):
    """The prefetch block. Empty when nothing clears the floors."""

    def __init__(self, plugin: HindsightMemoryPlugin, session, message: str, bot: str):
        self.plugin = plugin
        self.session = session
        self.message = message
        self.bot = bot
        self.weight = 1.0
        self._prefetched: dict | None = None

    def render(self, budget_tokens: int) -> ContextSection | None:
        if budget_tokens <= 0:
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
                complete=not truncated,
                details={"hindsight": details},
            )
        body, meta, complete = render_memory_block(models, hits, budget_tokens)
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
        return ContextSection(
            TITLE,
            body,
            estimate_tokens(body),
            complete=complete,
            details={"hindsight": details},
        )


class HindsightMemoryPlugin(BotPlugin):
    name = "hindsight_memory"
    description = "Recall or save long-term Hindsight memory; reflect is slower"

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
        return [
            {"id": str(item.get("id") or ""), "text": item["text"], "scope": label}
            for item in data.get("results", [])
            if item.get("text")
        ]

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
                by_id[model_id] = cached[1]
            else:
                missing.append(model_id)
                futures.append(
                    _recall_pool.submit(self._fetch_model, model_id, self.timeout)
                )
        if futures:
            done, _ = wait(futures, timeout=max(0.0, deadline - time.monotonic()))
            for model_id, future in zip(missing, futures, strict=True):
                if future in done and not future.exception():
                    by_id[model_id] = future.result()
                    continue
                with _models_lock:
                    stale = _models_cache.get((self.bank, model_id))
                if stale:
                    by_id[model_id] = stale[1]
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

    def _choose(self, got: dict[str, list[dict]], limit: int) -> list[dict]:
        if self.scope == "user":
            return _merge([], got.get("user", []), limit)
        first_n = max(1, limit - 2)
        return _merge(got.get("bot", [])[:first_n], got.get("shared", []), limit)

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
            hits = self._choose(got, limit)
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

    def make_toolkit(self, ctx):
        plugin = self

        @bot_tool(name="memory_recall")
        def recall(query: str) -> str:
            """Search long-term memory for relevant facts."""
            return plugin._recall(ctx.session, query, timeout=plugin.timeout)  # noqa: SLF001

        @bot_tool(name="memory_reflect")
        def reflect(question: str) -> str:
            """Ask Hindsight to synthesize an answer from memory. This can be slow."""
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
            if refusal := plugin._privacy(ctx.session)[0]:  # noqa: SLF001
                return f"Not saved: {refusal}."
            plugin._retain(ctx.session, text, source="explicit")  # noqa: SLF001
            return "Queued for memory."

        return FunctionToolkit([f.__bot_tool__ for f in (recall, reflect, retain)], ctx)

    def toolkits(self, ctx):
        return [self.make_toolkit(ctx)] if self.enabled else []

    def always_context_sources(self, ctx, message):
        if not self.enabled or not message.strip() or self.prefetch == "off":
            return []
        if self._privacy(ctx.session)[0]:
            self._emit("prefetch", "skipped", reason="privacy")
            return []
        if self.prefetch == "new_session" and ctx.session.messages.exists():
            self._emit("prefetch", "skipped", reason="not_new_session")
            return []
        if reason := self.machine_turn(getattr(ctx, "turn", None)):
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

    async def after_turn(self, session, message, result) -> None:
        if not self.enabled or self.retain != "after_turn":
            return
        if not message.strip() or not result.text.strip():
            self._skip_retain("empty")
            return
        if result.error or result.needs_approval or result.call is None:
            self._skip_retain("failed")
            return
        meta = result.call.metadata or {}
        if reason := self.machine_turn(meta):
            self._skip_retain(reason)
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
        self._retain(session, content, document_id=f"ergonaut-turn-{result.call.pk}")
