"""Pre-turn cognitive routing over skills, read-only RAG stores, and extra rubrics."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from types import MappingProxyType
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol

from django_ergo.assistants.assistant import _run_coro_sync
from django_ergo.decisions.assistant import DecisionAssistant
from django_ergo.decisions.assistant import arun_decision_call
from django_ergo.decisions.assistant import run_decision_call
from django_ergo.decisions.client import resolve_decisions_api_key
from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
from django_ergo.decisions.constants import DEFAULT_MAX_QUESTIONS_PER_BATCH
from django_ergo.decisions.types import BinaryAnswer
from django_ergo.decisions.types import BinaryQuestion
from django_ergo.decisions.types import DecisionAnswer
from django_ergo.decisions.types import DecisionInput
from django_ergo.decisions.types import DecisionQuestion
from django_ergo.decisions.types import DecisionResult
from django_ergo.decisions.types import DecisionTextInput
from django_ergo.decisions.types import is_finite_float

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Collection
    from collections.abc import Sequence

logger = logging.getLogger(__name__)

ROUTER_MODES = ("auto", "suggest", "off")
DEFAULT_AUTO_THRESHOLD = 0.78
DEFAULT_SUGGEST_THRESHOLD = 0.45
DEFAULT_MAX_AUTO_SKILLS_PER_TURN = 2
DEFAULT_MAX_ACTIVE_TOOLS = 28
DEFAULT_MAX_PRESEED_TOKENS = 2500
DEFAULT_IDLE_TURNS = 5
DEFAULT_ROUTER_TIMEOUT_SECONDS = 2.0
DEFAULT_MAX_HINT_TOKENS = 120
DEFAULT_MAX_EXACT_ENTRIES = 200
DEFAULT_RERANK_TRIGGER_COUNT = 5
DEFAULT_RERANK_MAX_KEEP = 5
CHARS_PER_TOKEN = 4
_MAX_KEY_CHARS = 64
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")
_MAX_ENTRY_SUMMARY_CHARS = 180
_MAX_RERANK_SNIPPET_CHARS = 800
_MIN_KEY_ROOM = 10
_ELLIPSIS_CHARS = 3


class ReadOnlyRetrieverError(PermissionError, ValueError):
    """Raised when a retriever is not strictly ``read_only=True`` or implies mutation."""


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def _trim_to_token_budget(text: str, max_tokens: int) -> str:
    if max_tokens <= 0 or not text:
        return ""
    if _estimate_tokens(text) <= max_tokens:
        return text
    max_chars = max_tokens * CHARS_PER_TOKEN
    if max_chars <= _ELLIPSIS_CHARS:
        return text[:max_chars]
    return text[: max_chars - _ELLIPSIS_CHARS].rstrip() + "..."


def _safe_wire_key(prefix: str, raw: str, existing: set[str] | None = None) -> str:
    slug = _SAFE_SLUG_RE.sub("_", str(raw)).strip("_-") or "item"
    candidate = f"{prefix}{slug}"
    if len(candidate) > _MAX_KEY_CHARS or (
        existing is not None and candidate in existing
    ):
        digest = hashlib.sha256(str(raw).encode("utf-8")).hexdigest()[:8]
        room = max(1, _MAX_KEY_CHARS - len(prefix) - len(digest) - 1)
        candidate = f"{prefix}{slug[:room]}_{digest}"
    if existing is not None:
        while candidate in existing:
            digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:8]
            room = max(1, _MAX_KEY_CHARS - len(prefix) - len(digest) - 1)
            candidate = f"{prefix}{slug[:room]}_{digest}"
        existing.add(candidate)
    return candidate


def _extract_binary_prob(answer: Any) -> float | None:
    if isinstance(answer, BinaryAnswer):
        return float(answer.noul)
    return None


async def _arun_decision_with_timeout(  # noqa: PLR0913
    spec: Any,
    input_data: DecisionInput,
    *,
    timeout_seconds: float,
    user: Any,
    client: Any,
    metadata: Mapping[str, Any] | None,
) -> tuple[DecisionResult | None, str]:
    try:
        result = await asyncio.wait_for(
            arun_decision_call(
                spec,
                input_data,
                user=user,
                client=client,
                metadata=metadata,
            ),
            timeout=timeout_seconds,
        )
    except TimeoutError:
        return None, "timeout"
    except Exception as exc:  # noqa: BLE001 - fail-open pre-turn router
        logger.warning("Pre-turn decision call failed open: %s", type(exc).__name__)
        return None, type(exc).__name__
    if not result.ok:
        reason = (
            result.error_code.value
            if result.error_code is not None
            else "provider_error"
        )
        return result, reason
    return result, ""


def _fit_store_snippets(hits: Sequence[RAGSnippet], remaining: int) -> list[RAGSnippet]:
    selected: list[RAGSnippet] = []
    for snippet in hits:
        candidate_text = _format_snippets([*selected, snippet])
        if _estimate_tokens(candidate_text) <= remaining:
            selected.append(snippet)
            continue
        if not selected:
            trimmed = _trim_to_token_budget(snippet.text, remaining)
            if trimmed:
                selected.append(
                    RAGSnippet(
                        snippet_id=snippet.snippet_id,
                        text=trimmed,
                        store_key=snippet.store_key,
                        title=snippet.title,
                        score=snippet.score,
                        metadata=snippet.metadata,
                    )
                )
        break
    return selected


def _has_credentials(
    *,
    client: Any = None,
    credential_resolver: Callable[[], str] | None = None,
) -> bool:
    if client is not None:
        return True
    return bool(resolve_decisions_api_key(credential_resolver=credential_resolver))


def _toolkit_tool_info(toolkit: Any) -> tuple[int, tuple[str, ...]]:
    if toolkit is None:
        return 0, ()
    tools_attr = getattr(toolkit, "tools", None)
    if isinstance(tools_attr, Mapping):
        names = tuple(str(k) for k in tools_attr)
        return len(names), names
    get_schemas = getattr(toolkit, "get_tools_schema", None)
    if callable(get_schemas):

        class _MinimalAdapter:
            def to_engine_schema(self, tool_config: Any) -> dict[str, Any]:
                return {"name": getattr(tool_config, "name", "")}

        try:
            schemas = list(get_schemas(_MinimalAdapter()) or [])
        except Exception:  # noqa: BLE001 - best-effort introspection
            return 0, ()
        names = tuple(
            str(
                (item.get("function") or {}).get("name")
                if isinstance(item.get("function"), Mapping)
                else item.get("name", "")
            )
            for item in schemas
            if isinstance(item, Mapping)
        )
        clean = tuple(n for n in names if n)
        return len(clean), clean
    return 0, ()


def _message_text(input_data: DecisionInput) -> str:
    if isinstance(input_data, str):
        return input_data
    parts: list[str] = []
    for block in input_data:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text.strip():
            parts.append(text.strip())
    return "\n".join(parts)


def _truncate_hint_lines(
    skill_names: Sequence[str],
    rag_labels: Sequence[str],
    *,
    max_tokens: int = DEFAULT_MAX_HINT_TOKENS,
) -> str:
    lines: list[str] = []
    if skill_names:
        lines.append(f"Available skills if needed: {', '.join(skill_names)}")
    if rag_labels:
        lines.append(f"Matching references: {', '.join(rag_labels)}")
    if not lines:
        return ""
    combined = "\n".join(lines)
    if _estimate_tokens(combined) <= max_tokens:
        return combined
    # Fit within the strict <=120 token hint budget by trimming lists cleanly.
    trimmed_skills = list(skill_names)
    trimmed_rag = list(rag_labels)
    while (trimmed_skills or trimmed_rag) and _estimate_tokens(combined) > max_tokens:
        if len(trimmed_rag) >= len(trimmed_skills) and trimmed_rag:
            trimmed_rag.pop()
        elif trimmed_skills:
            trimmed_skills.pop()
        lines = []
        if trimmed_skills:
            lines.append(f"Available skills if needed: {', '.join(trimmed_skills)}")
        if trimmed_rag:
            lines.append(f"Matching references: {', '.join(trimmed_rag)}")
        combined = "\n".join(lines)
    return _trim_to_token_budget(combined, max_tokens)


# ---------------------------------------------------------------------------
# Configuration & Policy
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PreTurnRouterConfig:
    """Configuration for ``PreTurnDecisionRouter`` (defaults enabled in ``auto`` mode)."""

    mode: str = "auto"
    auto_threshold: float = DEFAULT_AUTO_THRESHOLD
    suggest_threshold: float = DEFAULT_SUGGEST_THRESHOLD
    max_auto_skills_per_turn: int = DEFAULT_MAX_AUTO_SKILLS_PER_TURN
    max_active_tools: int = DEFAULT_MAX_ACTIVE_TOOLS
    max_preseed_tokens: int = DEFAULT_MAX_PRESEED_TOKENS
    idle_turns: int = DEFAULT_IDLE_TURNS
    timeout_seconds: float = DEFAULT_ROUTER_TIMEOUT_SECONDS
    gate_hindsight: bool = True
    max_hint_tokens: int = DEFAULT_MAX_HINT_TOKENS
    rerank_trigger_count: int = DEFAULT_RERANK_TRIGGER_COUNT
    rerank_max_keep: int = DEFAULT_RERANK_MAX_KEEP

    def __post_init__(self) -> None:
        if self.mode not in ROUTER_MODES:
            msg = f"preturn_router.mode must be one of {', '.join(ROUTER_MODES)}"
            raise ValueError(msg)
        for name, val in (
            ("auto_threshold", self.auto_threshold),
            ("suggest_threshold", self.suggest_threshold),
        ):
            if (
                isinstance(val, bool)
                or not is_finite_float(val)
                or not 0.0 <= float(val) <= 1.0
            ):
                msg = f"preturn_router.{name} must be a finite number in [0.0, 1.0]"
                raise ValueError(msg)
        if float(self.suggest_threshold) > float(self.auto_threshold):
            msg = "preturn_router.suggest_threshold must be <= auto_threshold"
            raise ValueError(msg)
        for name, val, minimum in (
            ("max_auto_skills_per_turn", self.max_auto_skills_per_turn, 0),
            ("max_active_tools", self.max_active_tools, 1),
            ("max_preseed_tokens", self.max_preseed_tokens, 0),
            ("idle_turns", self.idle_turns, 0),
            ("max_hint_tokens", self.max_hint_tokens, 1),
            ("rerank_trigger_count", self.rerank_trigger_count, 1),
            ("rerank_max_keep", self.rerank_max_keep, 1),
        ):
            if isinstance(val, bool) or not isinstance(val, int) or val < minimum:
                msg = f"preturn_router.{name} must be an integer >= {minimum}"
                raise ValueError(msg)
        if (
            isinstance(self.timeout_seconds, bool)
            or not is_finite_float(self.timeout_seconds)
            or float(self.timeout_seconds) <= 0.0
        ):
            msg = "preturn_router.timeout_seconds must be a positive finite number"
            raise ValueError(msg)
        if not isinstance(self.gate_hindsight, bool):
            msg = "preturn_router.gate_hindsight must be a boolean"
            raise TypeError(msg)


# ---------------------------------------------------------------------------
# Skill / Toolkit Selector
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SkillDescriptor:
    """Lightweight descriptor of an available skill or toolkit."""

    name: str
    description: str
    tool_count: int = 0
    toolkit: Any = None
    loaded: bool = False
    always: bool = False
    requires: tuple[str, ...] = ()
    tool_names: tuple[str, ...] = ()
    hint: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            msg = "SkillDescriptor.name must be a non-empty string"
            raise ValueError(msg)
        count = self.tool_count
        names = tuple(self.tool_names)
        if self.toolkit is not None and count == 0 and not names:
            count, names = _toolkit_tool_info(self.toolkit)
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "tool_count", max(0, int(count)))
        object.__setattr__(self, "requires", tuple(self.requires))
        object.__setattr__(self, "tool_names", names)
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class SkillSelectionResult:
    """Outcome of evaluating unloaded skills/toolkits against a user message."""

    auto_loaded: tuple[str, ...] = ()
    suggested: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    scores: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))
    auto_loaded_toolkits: tuple[Any, ...] = ()
    hint_text: str = ""
    used_fallback: bool = False
    fallback_reason: str = ""
    replayed: bool = False
    decision_result: DecisionResult | None = None


def _normalize_skill_registry(
    registry: Mapping[str, Any] | Sequence[SkillDescriptor],
) -> dict[str, SkillDescriptor]:
    descriptors: dict[str, SkillDescriptor] = {}
    if isinstance(registry, Mapping):
        for raw_name, item in registry.items():
            name = str(raw_name).strip()
            if isinstance(item, SkillDescriptor):
                descriptors[item.name] = item
            elif isinstance(item, tuple) and len(item) == 2:  # noqa: PLR2004
                desc, toolkit = item
                count, names = _toolkit_tool_info(toolkit)
                descriptors[name] = SkillDescriptor(
                    name=name,
                    description=str(desc or ""),
                    tool_count=count,
                    toolkit=toolkit,
                    tool_names=names,
                )
            elif isinstance(item, str):
                descriptors[name] = SkillDescriptor(name=name, description=item)
            else:
                msg = (
                    f"Unsupported skill registry entry for {name!r}: "
                    f"{type(item).__name__}"
                )
                raise TypeError(msg)
    else:
        for item in registry:
            if not isinstance(item, SkillDescriptor):
                msg = "Skill registry sequence items must be SkillDescriptor instances"
                raise TypeError(msg)
            descriptors[item.name] = item
    return descriptors


class DecisionToolkitSelector:
    """Evaluates unloaded skills/toolkits in a single ``DecisionAssistant`` batch."""

    def __init__(  # noqa: PLR0913
        self,
        registry: Mapping[str, Any] | Sequence[SkillDescriptor],
        *,
        auto_threshold: float = DEFAULT_AUTO_THRESHOLD,
        suggest_threshold: float = DEFAULT_SUGGEST_THRESHOLD,
        max_auto_skills_per_turn: int = DEFAULT_MAX_AUTO_SKILLS_PER_TURN,
        max_active_tools: int = DEFAULT_MAX_ACTIVE_TOOLS,
        model: str = DEFAULT_DECISIONS_MODEL,
        timeout_seconds: float = DEFAULT_ROUTER_TIMEOUT_SECONDS,
        client: Any = None,
        persist: bool = False,
        spend_hook: Any = None,
        spend_guard: Any = None,
        credential_resolver: Callable[[], str] | None = None,
        replay_cache: Any = None,
        use_cache: bool = True,
    ) -> None:
        self.config = PreTurnRouterConfig(
            mode="auto",
            auto_threshold=auto_threshold,
            suggest_threshold=suggest_threshold,
            max_auto_skills_per_turn=max_auto_skills_per_turn,
            max_active_tools=max_active_tools,
            timeout_seconds=timeout_seconds,
        )
        self.skills = _normalize_skill_registry(registry)
        self.model = model
        self.client = client
        self.persist = persist
        self.spend_hook = spend_hook
        self.spend_guard = spend_guard
        self.credential_resolver = credential_resolver
        self.replay_cache = replay_cache
        self.use_cache = use_cache

    def build_questions(
        self,
        loaded_skills: Collection[str] = (),
        *,
        allowed_skills: Collection[str] | None = None,
        used_keys: set[str] | None = None,
    ) -> tuple[dict[str, BinaryQuestion], dict[str, SkillDescriptor]]:
        """Build 1 ``BinaryQuestion`` per unloaded, allowed skill/toolkit."""
        loaded_set = set(loaded_skills)
        allowed_set = set(allowed_skills) if allowed_skills is not None else None
        key_pool = used_keys if used_keys is not None else set()
        questions: dict[str, BinaryQuestion] = {}
        key_map: dict[str, SkillDescriptor] = {}
        for name, skill in self.skills.items():
            if skill.always or skill.loaded or name in loaded_set:
                continue
            if allowed_set is not None and name not in allowed_set:
                continue
            wire_key = _safe_wire_key("skill__", name, key_pool)
            desc = " ".join((skill.description or "No description").split())
            hint_part = f" Hint: {skill.hint}." if skill.hint else ""
            tools_part = f" ({skill.tool_count} tools)" if skill.tool_count > 0 else ""
            questions[wire_key] = BinaryQuestion(
                instructions=(
                    f"Is the skill '{name}'{tools_part} needed to handle this user "
                    f"message? Description: {desc}.{hint_part}"
                ),
                true_description=(
                    f"The user's request directly requires capabilities from '{name}'."
                ),
                false_description=(
                    f"The request can be handled without loading '{name}'."
                ),
            )
            key_map[wire_key] = skill
        return questions, key_map

    def interpret_answers(  # noqa: PLR0913
        self,
        answers: Mapping[str, Any],
        key_map: Mapping[str, SkillDescriptor],
        *,
        base_tool_count: int = 0,
        mode: str = "auto",
        auto_threshold: float | None = None,
        suggest_threshold: float | None = None,
        max_auto_skills_per_turn: int | None = None,
        max_active_tools: int | None = None,
        max_hint_tokens: int = DEFAULT_MAX_HINT_TOKENS,
        decision_result: DecisionResult | None = None,
    ) -> SkillSelectionResult:
        """Apply the 3-band contract and hard caps to skill binary probabilities."""
        auto_thresh = (
            self.config.auto_threshold if auto_threshold is None else auto_threshold
        )
        suggest_thresh = (
            self.config.suggest_threshold
            if suggest_threshold is None
            else suggest_threshold
        )
        max_skills = (
            self.config.max_auto_skills_per_turn
            if max_auto_skills_per_turn is None
            else max_auto_skills_per_turn
        )
        max_tools = (
            self.config.max_active_tools
            if max_active_tools is None
            else max_active_tools
        )

        scores: dict[str, float] = {}
        high_candidates: list[tuple[float, SkillDescriptor]] = []
        medium_candidates: list[tuple[float, SkillDescriptor]] = []
        skipped: list[str] = []

        for wire_key, skill in key_map.items():
            prob = _extract_binary_prob(answers.get(wire_key))
            if prob is None:
                continue
            scores[skill.name] = prob
            if prob >= auto_thresh:
                high_candidates.append((prob, skill))
            elif prob >= suggest_thresh:
                medium_candidates.append((prob, skill))
            else:
                skipped.append(skill.name)

        high_candidates.sort(key=lambda item: (-item[0], item[1].name))
        medium_candidates.sort(key=lambda item: (-item[0], item[1].name))

        auto_loaded: list[str] = []
        auto_toolkits: list[Any] = []
        suggested: list[str] = []

        if mode == "auto":
            running_tools = max(0, int(base_tool_count))
            for _prob, skill in high_candidates:
                under_skill_cap = len(auto_loaded) < max_skills
                under_tool_cap = running_tools + skill.tool_count <= max_tools
                if under_skill_cap and under_tool_cap:
                    auto_loaded.append(skill.name)
                    if skill.toolkit is not None:
                        auto_toolkits.append(skill.toolkit)
                    running_tools += skill.tool_count
                else:
                    suggested.append(skill.name)
            suggested.extend(skill.name for _prob, skill in medium_candidates)
        elif mode == "suggest":
            suggested.extend(skill.name for _prob, skill in high_candidates)
            suggested.extend(skill.name for _prob, skill in medium_candidates)

        hint_text = _truncate_hint_lines(suggested, (), max_tokens=max_hint_tokens)
        return SkillSelectionResult(
            auto_loaded=tuple(auto_loaded),
            suggested=tuple(suggested),
            skipped=tuple(skipped),
            scores=MappingProxyType(scores),
            auto_loaded_toolkits=tuple(auto_toolkits),
            hint_text=hint_text,
            used_fallback=False,
            fallback_reason="",
            replayed=bool(decision_result.replayed) if decision_result else False,
            decision_result=decision_result,
        )

    def _assistant_for(
        self,
        questions: Mapping[str, BinaryQuestion],
        *,
        client: Any = None,
    ) -> DecisionAssistant:
        return DecisionAssistant(
            kind="preturn_skill_selector",
            questions=questions,
            model=self.model,
            timeout_seconds=self.config.timeout_seconds,
            persist=self.persist,
            spend_hook=self.spend_hook,
            spend_guard=self.spend_guard,
            credential_resolver=self.credential_resolver,
            use_cache=self.use_cache,
            replay_cache=self.replay_cache,
            client=self.client if client is None else client,
        )

    def select(  # noqa: PLR0913
        self,
        input_data: DecisionInput,
        *,
        loaded_skills: Collection[str] = (),
        allowed_skills: Collection[str] | None = None,
        base_tool_count: int = 0,
        mode: str = "auto",
        user: Any = None,
        client: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SkillSelectionResult:
        """Synchronously evaluate unloaded skills in one ``DecisionAssistant`` batch."""
        if mode == "off" or not _message_text(input_data).strip():
            return SkillSelectionResult()
        questions, key_map = self.build_questions(
            loaded_skills, allowed_skills=allowed_skills
        )
        if not questions:
            return SkillSelectionResult()
        active_client = self.client if client is None else client
        if (
            active_client is None
            and self.replay_cache is None
            and not _has_credentials(
                client=active_client,
                credential_resolver=self.credential_resolver,
            )
        ):
            return SkillSelectionResult(
                used_fallback=True, fallback_reason="missing_credentials"
            )
        assistant = self._assistant_for(questions, client=active_client)
        try:
            result = run_decision_call(
                assistant.spec,
                input_data,
                user=user,
                client=active_client,
                metadata=metadata,
            )
        except Exception as exc:  # noqa: BLE001 - fail-open selector
            logger.warning("Skill selector failed open: %s", type(exc).__name__)
            return SkillSelectionResult(
                used_fallback=True, fallback_reason=type(exc).__name__
            )
        if not result.ok:
            reason = (
                result.error_code.value
                if result.error_code is not None
                else "provider_error"
            )
            return SkillSelectionResult(
                used_fallback=True,
                fallback_reason=reason,
                decision_result=result,
            )
        return self.interpret_answers(
            result.answers,
            key_map,
            base_tool_count=base_tool_count,
            mode=mode,
            decision_result=result,
        )

    async def aselect(  # noqa: PLR0913
        self,
        input_data: DecisionInput,
        *,
        loaded_skills: Collection[str] = (),
        allowed_skills: Collection[str] | None = None,
        base_tool_count: int = 0,
        mode: str = "auto",
        user: Any = None,
        client: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SkillSelectionResult:
        """Asynchronously evaluate unloaded skills in one ``DecisionAssistant`` batch."""
        if mode == "off" or not _message_text(input_data).strip():
            return SkillSelectionResult()
        questions, key_map = self.build_questions(
            loaded_skills, allowed_skills=allowed_skills
        )
        if not questions:
            return SkillSelectionResult()
        active_client = self.client if client is None else client
        if (
            active_client is None
            and self.replay_cache is None
            and not _has_credentials(
                client=active_client,
                credential_resolver=self.credential_resolver,
            )
        ):
            return SkillSelectionResult(
                used_fallback=True, fallback_reason="missing_credentials"
            )
        assistant = self._assistant_for(questions, client=active_client)
        result, fail_reason = await _arun_decision_with_timeout(
            assistant.spec,
            input_data,
            timeout_seconds=self.config.timeout_seconds,
            user=user,
            client=active_client,
            metadata=metadata,
        )
        if fail_reason:
            return SkillSelectionResult(
                used_fallback=True,
                fallback_reason=fail_reason,
                decision_result=result,
            )
        return self.interpret_answers(
            result.answers,
            key_map,
            base_tool_count=base_tool_count,
            mode=mode,
            decision_result=result,
        )


# ---------------------------------------------------------------------------
# Strictly Read-Only RAG Router + Stage-2 Precision Reranker
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExactEntry:
    """Exact document/TOC or table entry eligible for Stage-1 zero-embedding pick."""

    entry_id: str
    title: str
    summary: str = ""
    content: str = ""
    store_key: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.entry_id, str) or not self.entry_id.strip():
            msg = "ExactEntry.entry_id must be a non-empty string"
            raise ValueError(msg)
        object.__setattr__(self, "entry_id", self.entry_id.strip())
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class RAGSnippet:
    """One retrieved snippet from a strictly read-only RAG retriever."""

    snippet_id: str
    text: str
    store_key: str = ""
    title: str = ""
    score: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))


def _validate_read_only_retriever(retriever: RAGRetriever) -> None:
    if not isinstance(retriever, RAGRetriever):
        msg = f"Expected RAGRetriever, got {type(retriever).__name__}"
        raise ReadOnlyRetrieverError(msg)
    if retriever.read_only is not True:
        msg = (
            f"Retriever {retriever.store_key!r} refused: "
            "retrievers must explicitly declare read_only=True"
        )
        raise ReadOnlyRetrieverError(msg)
    for flag in ("requires_approval", "mutates", "writes", "spend"):
        if getattr(retriever, flag, False):
            msg = (
                f"Retriever {retriever.store_key!r} refused: "
                f"read-only pre-turn retrieval cannot use {flag}=True"
            )
            raise ReadOnlyRetrieverError(msg)
    handler = retriever.handler
    if handler is not None:
        if getattr(handler, "requires_approval", False):
            msg = (
                f"Retriever {retriever.store_key!r} handler refused: "
                "requires_approval=True is not permitted"
            )
            raise ReadOnlyRetrieverError(msg)
        handler_ro = getattr(handler, "readonly", None)
        if handler_ro is False:
            msg = (
                f"Retriever {retriever.store_key!r} handler refused: "
                "readonly=False is not permitted"
            )
            raise ReadOnlyRetrieverError(msg)
        handler_ro2 = getattr(handler, "read_only", None)
        if handler_ro2 is False:
            msg = (
                f"Retriever {retriever.store_key!r} handler refused: "
                "read_only=False is not permitted"
            )
            raise ReadOnlyRetrieverError(msg)


@dataclass
class RAGRetriever:
    """Pluggable strictly read-only retriever for a named RAG/history/table store."""

    store_key: str
    description: str
    read_only: bool = False
    handler: Callable[..., Any] | None = None
    tool_name: str = ""
    entries: Sequence[ExactEntry] = ()
    gate_only: bool = False
    requires_approval: bool = False
    mutates: bool = False
    writes: bool = False
    spend: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.store_key, str) or not self.store_key.strip():
            msg = "RAGRetriever.store_key must be a non-empty string"
            raise ValueError(msg)
        self.store_key = self.store_key.strip()
        self.entries = tuple(self.entries)
        if not self.tool_name:
            self.tool_name = f"preseed_{_SAFE_SLUG_RE.sub('_', self.store_key)}"
        _validate_read_only_retriever(self)


@dataclass(frozen=True)
class RAGPreSeed:
    """Pre-seeded retrieval payload injected in the turn's dynamic tail."""

    store_key: str
    tool_name: str
    tool_input: Mapping[str, Any]
    content: str
    tokens: int
    hits: tuple[RAGSnippet, ...] = ()
    reranked: bool = False
    rerank_fallback: bool = False
    exact_entry_ids: tuple[str, ...] = ()

    def to_pre_seed_call(self) -> Any:
        """Convert lazily to ``django_ergo.conversation.structured.PreSeedCall``."""
        from django_ergo.conversation.structured import PreSeedCall

        payload = self.content
        return PreSeedCall(
            tool_name=self.tool_name,
            tool_input=dict(self.tool_input),
            handler=lambda _args, text=payload: text,
            per_turn=True,
        )


@dataclass(frozen=True)
class RAGRoutingResult:
    """Outcome of Stage-1 store/entry gating and optional Stage-2 reranking."""

    preseeds: tuple[RAGPreSeed, ...] = ()
    hints: tuple[str, ...] = ()
    hint_text: str = ""
    store_scores: Mapping[str, float] = field(
        default_factory=lambda: MappingProxyType({})
    )
    entry_scores: Mapping[str, float] = field(
        default_factory=lambda: MappingProxyType({})
    )
    hindsight_skipped: bool = False
    tokens_injected: int = 0
    reranked_stores: tuple[str, ...] = ()
    used_fallback: bool = False
    fallback_reason: str = ""
    replayed: bool = False
    stage1_result: DecisionResult | None = None
    stage2_result: DecisionResult | None = None


def _coerce_snippets(raw: Any, store_key: str) -> list[RAGSnippet]:
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        return (
            [RAGSnippet(snippet_id=f"{store_key}_0", text=text, store_key=store_key)]
            if text
            else []
        )
    if isinstance(raw, Mapping):
        raw_items = [raw]
    elif isinstance(raw, list | tuple):
        raw_items = list(raw)
    else:
        raw_items = [str(raw)]
    snippets: list[RAGSnippet] = []
    for idx, item in enumerate(raw_items):
        if isinstance(item, RAGSnippet):
            snippets.append(item)
        elif isinstance(item, Mapping):
            text = str(
                item.get("text") or item.get("content") or item.get("body") or ""
            ).strip()
            if not text:
                continue
            snippets.append(
                RAGSnippet(
                    snippet_id=str(
                        item.get("snippet_id") or item.get("id") or f"{store_key}_{idx}"
                    ),
                    text=text,
                    store_key=str(item.get("store_key") or store_key),
                    title=str(item.get("title") or ""),
                    score=float(item["score"])
                    if isinstance(item.get("score"), int | float)
                    else None,
                )
            )
        else:
            text = str(item).strip()
            if text:
                snippets.append(
                    RAGSnippet(
                        snippet_id=f"{store_key}_{idx}",
                        text=text,
                        store_key=store_key,
                    )
                )
    return snippets


def _invoke_handler_sync(
    retriever: RAGRetriever,
    query: str,
    selected_entries: Sequence[str],
    top_k: int,
) -> Any:
    _validate_read_only_retriever(retriever)
    handler = retriever.handler
    if handler is None:
        return ()
    return _call_with_accepted_kwargs(handler, query, selected_entries, top_k)


async def _invoke_handler_async(
    retriever: RAGRetriever,
    query: str,
    selected_entries: Sequence[str],
    top_k: int,
) -> Any:
    _validate_read_only_retriever(retriever)
    handler = retriever.handler
    if handler is None:
        return ()
    result = _call_with_accepted_kwargs(handler, query, selected_entries, top_k)
    if inspect.isawaitable(result):
        return await result
    return result


def _call_with_accepted_kwargs(
    handler: Callable[..., Any],
    query: str,
    selected_entries: Sequence[str],
    top_k: int,
) -> Any:
    sig = inspect.signature(handler)
    params = sig.parameters
    accepts_kwargs = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    kwargs: dict[str, Any] = {}
    if accepts_kwargs or "selected_entries" in params:
        kwargs["selected_entries"] = list(selected_entries)
    if accepts_kwargs or "top_k" in params:
        kwargs["top_k"] = top_k
    return handler(query, **kwargs)


def _format_snippets(snippets: Sequence[RAGSnippet]) -> str:
    blocks: list[str] = []
    for item in snippets:
        if item.title:
            blocks.append(f"### {item.title}\n{item.text}")
        else:
            blocks.append(item.text)
    return "\n\n".join(blocks)


class DecisionRAGRouter:
    """Two-stage cognitive RAG router with strict ``read_only=True`` enforcement."""

    def __init__(  # noqa: PLR0913
        self,
        retrievers: Sequence[RAGRetriever] | Mapping[str, RAGRetriever] = (),
        *,
        auto_threshold: float = DEFAULT_AUTO_THRESHOLD,
        suggest_threshold: float = DEFAULT_SUGGEST_THRESHOLD,
        max_preseed_tokens: int = DEFAULT_MAX_PRESEED_TOKENS,
        max_hint_tokens: int = DEFAULT_MAX_HINT_TOKENS,
        max_exact_entries: int = DEFAULT_MAX_EXACT_ENTRIES,
        rerank_trigger_count: int = DEFAULT_RERANK_TRIGGER_COUNT,
        rerank_max_keep: int = DEFAULT_RERANK_MAX_KEEP,
        gate_hindsight: bool = True,
        model: str = DEFAULT_DECISIONS_MODEL,
        timeout_seconds: float = DEFAULT_ROUTER_TIMEOUT_SECONDS,
        client: Any = None,
        persist: bool = False,
        spend_hook: Any = None,
        spend_guard: Any = None,
        credential_resolver: Callable[[], str] | None = None,
        replay_cache: Any = None,
        use_cache: bool = True,
    ) -> None:
        self.config = PreTurnRouterConfig(
            mode="auto",
            auto_threshold=auto_threshold,
            suggest_threshold=suggest_threshold,
            max_preseed_tokens=max_preseed_tokens,
            max_hint_tokens=max_hint_tokens,
            rerank_trigger_count=rerank_trigger_count,
            rerank_max_keep=rerank_max_keep,
            gate_hindsight=gate_hindsight,
            timeout_seconds=timeout_seconds,
        )
        self.max_exact_entries = max(1, int(max_exact_entries))
        self.model = model
        self.client = client
        self.persist = persist
        self.spend_hook = spend_hook
        self.spend_guard = spend_guard
        self.credential_resolver = credential_resolver
        self.replay_cache = replay_cache
        self.use_cache = use_cache
        self.retrievers: dict[str, RAGRetriever] = {}
        items = retrievers.values() if isinstance(retrievers, Mapping) else retrievers
        for retriever in items:
            self.register_retriever(retriever)

    def register_retriever(self, retriever: RAGRetriever) -> None:
        """Register a strictly ``read_only=True`` retriever."""
        _validate_read_only_retriever(retriever)
        self.retrievers[retriever.store_key] = retriever

    def build_stage1_questions(
        self,
        *,
        allowed_stores: Collection[str] | None = None,
        used_keys: set[str] | None = None,
        question_budget: int = DEFAULT_MAX_QUESTIONS_PER_BATCH,
    ) -> tuple[
        dict[str, BinaryQuestion],
        dict[str, str],
        dict[str, tuple[str, ExactEntry]],
    ]:
        """Build Stage-1 store gating + exact small/medium entry selection questions."""
        key_pool = used_keys if used_keys is not None else set()
        allowed = set(allowed_stores) if allowed_stores is not None else None
        questions: dict[str, BinaryQuestion] = {}
        store_key_map: dict[str, str] = {}
        entry_key_map: dict[str, tuple[str, ExactEntry]] = {}

        active_retrievers = [
            r for k, r in self.retrievers.items() if allowed is None or k in allowed
        ]
        for retriever in active_retrievers:
            if len(questions) >= question_budget:
                break
            wire_key = _safe_wire_key("rag__", retriever.store_key, key_pool)
            desc = " ".join((retriever.description or retriever.store_key).split())
            questions[wire_key] = BinaryQuestion(
                instructions=(
                    f"Does answering this user message require querying the "
                    f"'{retriever.store_key}' store? Store description: {desc}."
                ),
                true_description=(
                    f"The user message asks about information likely in '{retriever.store_key}'."
                ),
                false_description=(
                    f"The message is trivial, self-contained, or unrelated to '{retriever.store_key}'."
                ),
            )
            store_key_map[wire_key] = retriever.store_key

        for retriever in active_retrievers:
            if not (0 < len(retriever.entries) < self.max_exact_entries):
                continue
            for entry in retriever.entries:
                if len(questions) >= question_budget:
                    break
                wire_key = _safe_wire_key(
                    f"entry__{_SAFE_SLUG_RE.sub('_', retriever.store_key)}__",
                    entry.entry_id,
                    key_pool,
                )
                summary = " ".join((entry.summary or entry.title).split())[
                    :_MAX_ENTRY_SUMMARY_CHARS
                ]
                questions[wire_key] = BinaryQuestion(
                    instructions=(
                        f"Is '{entry.title}' (id={entry.entry_id} in {retriever.store_key}) "
                        f"directly relevant to this user message? Summary: {summary}"
                    ),
                    true_description="This exact entry directly helps answer the user's request.",
                    false_description="This entry is not needed for this turn.",
                )
                entry_key_map[wire_key] = (retriever.store_key, entry)

        return questions, store_key_map, entry_key_map

    def _collect_stage1_decisions(
        self,
        answers: Mapping[str, Any],
        store_key_map: Mapping[str, str],
        entry_key_map: Mapping[str, tuple[str, ExactEntry]],
        *,
        cfg: PreTurnRouterConfig,
    ) -> dict[str, Any]:
        store_scores: dict[str, float] = {}
        entry_scores: dict[str, float] = {}
        auto_stores: list[str] = []
        hint_labels: list[str] = []
        auto_entries: dict[str, list[ExactEntry]] = {}

        for wire_key, store_key in store_key_map.items():
            prob = _extract_binary_prob(answers.get(wire_key))
            if prob is None:
                continue
            store_scores[store_key] = prob
            if prob >= cfg.auto_threshold and cfg.mode == "auto":
                auto_stores.append(store_key)
            elif prob >= cfg.suggest_threshold and (
                prob < cfg.auto_threshold or cfg.mode == "suggest"
            ):
                hint_labels.append(store_key)

        for wire_key, (store_key, entry) in entry_key_map.items():
            prob = _extract_binary_prob(answers.get(wire_key))
            if prob is None:
                continue
            entry_scores[f"{store_key}:{entry.entry_id}"] = prob
            if prob >= cfg.auto_threshold and cfg.mode == "auto":
                auto_entries.setdefault(store_key, []).append(entry)
                if store_key not in auto_stores:
                    auto_stores.append(store_key)
            elif prob >= cfg.suggest_threshold and (
                prob < cfg.auto_threshold or cfg.mode == "suggest"
            ):
                hint_labels.append(entry.entry_id)

        hindsight_skipped = (
            cfg.gate_hindsight
            and cfg.mode != "off"
            and "hindsight" in store_scores
            and store_scores["hindsight"] < cfg.suggest_threshold
        )

        return {
            "store_scores": store_scores,
            "entry_scores": entry_scores,
            "auto_stores": auto_stores,
            "auto_entries": auto_entries,
            "hint_labels": list(dict.fromkeys(hint_labels)),
            "hindsight_skipped": hindsight_skipped,
        }

    def _rerank_request(
        self,
        input_data: DecisionInput,
        batches: Sequence[tuple[str, list[RAGSnippet]]],
    ) -> tuple[DecisionInput, dict[str, BinaryQuestion], dict[str, tuple[str, int]]]:
        blocks: list[Any] = [DecisionTextInput(_message_text(input_data))]
        questions: dict[str, BinaryQuestion] = {}
        mapping: dict[str, tuple[str, int]] = {}
        used: set[str] = set()
        for store_key, hits in batches:
            for idx, snippet in enumerate(hits):
                if len(questions) >= DEFAULT_MAX_QUESTIONS_PER_BATCH:
                    break
                label = f"{store_key}#{idx}"
                text = snippet.text[:_MAX_RERANK_SNIPPET_CHARS]
                blocks.append(DecisionTextInput(f"[Candidate {label}]\n{text}"))
                wire_key = _safe_wire_key("rerank__", f"{store_key}_{idx}", used)
                questions[wire_key] = BinaryQuestion(
                    instructions=(
                        f"Is [Candidate {label}] genuinely relevant and useful for "
                        "answering the user's message?"
                    ),
                    true_description="Directly relevant evidence or context for the message.",
                    false_description="Irrelevant noise or false positive match.",
                )
                mapping[wire_key] = (store_key, idx)
        return blocks, questions, mapping

    def _apply_rerank(
        self,
        hits_by_store: dict[str, list[RAGSnippet]],
        batches: Sequence[tuple[str, list[RAGSnippet]]],
        mapping: Mapping[str, tuple[str, int]],
        stage2_result: DecisionResult | None,
        *,
        suggest_threshold: float,
    ) -> tuple[dict[str, list[RAGSnippet]], set[str], set[str]]:
        keep = self.config.rerank_max_keep
        reranked: set[str] = set()
        rerank_fallback: set[str] = set()
        out = dict(hits_by_store)
        if stage2_result is None or not stage2_result.ok:
            for store_key, hits in batches:
                out[store_key] = hits[:keep]
                rerank_fallback.add(store_key)
            return out, reranked, rerank_fallback

        scored_by_store: dict[str, list[tuple[float, int, RAGSnippet]]] = {
            store_key: [] for store_key, _ in batches
        }
        for wire_key, (store_key, idx) in mapping.items():
            prob = _extract_binary_prob(stage2_result.answers.get(wire_key))
            if prob is None:
                continue
            if prob >= suggest_threshold:
                scored_by_store[store_key].append(
                    (prob, idx, hits_by_store[store_key][idx])
                )
        for store_key, _hits in batches:
            ranked = sorted(
                scored_by_store[store_key], key=lambda item: (-item[0], item[1])
            )
            out[store_key] = [item[2] for item in ranked[:keep]]
            reranked.add(store_key)
        return out, reranked, rerank_fallback

    def _build_preseeds(
        self,
        stage1: dict[str, Any],
        hits_by_store: Mapping[str, list[RAGSnippet]],
        rerank_state: tuple[set[str], set[str]],
        *,
        query: str,
        max_preseed_tokens: int,
    ) -> tuple[tuple[RAGPreSeed, ...], int]:
        reranked, rerank_fallback = rerank_state
        preseeds: list[RAGPreSeed] = []
        remaining = max(0, int(max_preseed_tokens))
        used_tokens = 0
        auto_entries: Mapping[str, list[ExactEntry]] = stage1["auto_entries"]
        for store_key in stage1["auto_stores"]:
            if remaining <= 0:
                break
            retriever = self.retrievers.get(store_key)
            hits = list(hits_by_store.get(store_key) or [])
            if retriever is None or retriever.gate_only or not hits:
                continue
            selected_snippets = _fit_store_snippets(hits, remaining)
            body = _format_snippets(selected_snippets)
            if not body:
                continue
            tokens = _estimate_tokens(body)
            remaining -= tokens
            used_tokens += tokens
            entry_ids = tuple(e.entry_id for e in auto_entries.get(store_key, ()))
            tool_input: dict[str, Any] = {"query": query}
            if entry_ids:
                tool_input["entries"] = list(entry_ids)
            preseeds.append(
                RAGPreSeed(
                    store_key=store_key,
                    tool_name=retriever.tool_name,
                    tool_input=tool_input,
                    content=body,
                    tokens=tokens,
                    hits=tuple(selected_snippets),
                    reranked=store_key in reranked,
                    rerank_fallback=store_key in rerank_fallback,
                    exact_entry_ids=entry_ids,
                )
            )
        return tuple(preseeds), used_tokens

    def _collect_hits_for_entries(
        self,
        retriever: RAGRetriever,
        entries: Sequence[ExactEntry],
        raw_hits: Any,
    ) -> list[RAGSnippet]:
        snippets = _coerce_snippets(raw_hits, retriever.store_key)
        if not snippets and entries:
            for entry in entries:
                body = entry.content or entry.summary
                if body:
                    snippets.append(
                        RAGSnippet(
                            snippet_id=entry.entry_id,
                            text=body,
                            store_key=retriever.store_key,
                            title=entry.title,
                        )
                    )
        return snippets

    def _rerank_assistant(
        self, questions: Mapping[str, BinaryQuestion], *, client: Any = None
    ) -> DecisionAssistant:
        return DecisionAssistant(
            kind="preturn_rag_reranker",
            questions=questions,
            model=self.model,
            timeout_seconds=self.config.timeout_seconds,
            persist=self.persist,
            spend_hook=self.spend_hook,
            spend_guard=self.spend_guard,
            credential_resolver=self.credential_resolver,
            use_cache=self.use_cache,
            replay_cache=self.replay_cache,
            client=self.client if client is None else client,
        )

    def _execute_retrievals_sync(
        self,
        input_data: DecisionInput,
        stage1: dict[str, Any],
        call_ctx: Mapping[str, Any],
        cfg: PreTurnRouterConfig | None = None,
    ) -> tuple[tuple[RAGPreSeed, ...], int, tuple[str, ...], DecisionResult | None]:
        user = call_ctx.get("user")
        client = call_ctx.get("client")
        metadata = call_ctx.get("metadata")
        active_cfg = self.config if cfg is None else cfg
        query = _message_text(input_data)
        hits_by_store: dict[str, list[RAGSnippet]] = {}
        auto_entries: dict[str, list[ExactEntry]] = stage1["auto_entries"]
        for store_key in stage1["auto_stores"]:
            retriever = self.retrievers.get(store_key)
            if retriever is None or retriever.gate_only:
                continue
            _validate_read_only_retriever(retriever)
            entries = auto_entries.get(store_key, [])
            selected_ids = [e.entry_id for e in entries]
            raw = (
                _invoke_handler_sync(
                    retriever,
                    query,
                    selected_ids,
                    active_cfg.rerank_max_keep,
                )
                if retriever.handler is not None
                else None
            )
            hits_by_store[store_key] = self._collect_hits_for_entries(
                retriever, entries, raw
            )

        batches = [
            (store_key, hits)
            for store_key, hits in hits_by_store.items()
            if len(hits) > active_cfg.rerank_trigger_count
        ]
        reranked: set[str] = set()
        rerank_fallback: set[str] = set()
        stage2_result: DecisionResult | None = None
        if batches:
            blocks, q_map, idx_map = self._rerank_request(input_data, batches)
            if q_map:
                active_client = self.client if client is None else client
                if (
                    active_client is not None
                    or self.replay_cache is not None
                    or _has_credentials(
                        client=active_client,
                        credential_resolver=self.credential_resolver,
                    )
                ):
                    try:
                        assistant = self._rerank_assistant(q_map, client=active_client)
                        stage2_result = run_decision_call(
                            assistant.spec,
                            blocks,
                            user=user,
                            client=active_client,
                            metadata=metadata,
                        )
                    except Exception:  # noqa: BLE001 - fail-open reranker
                        logger.warning(
                            "RAG Stage-2 reranker failed open", exc_info=True
                        )
                hits_by_store, reranked, rerank_fallback = self._apply_rerank(
                    hits_by_store,
                    batches,
                    idx_map,
                    stage2_result,
                    suggest_threshold=active_cfg.suggest_threshold,
                )

        preseeds, used_tokens = self._build_preseeds(
            stage1,
            hits_by_store,
            (reranked, rerank_fallback),
            query=query,
            max_preseed_tokens=active_cfg.max_preseed_tokens,
        )
        return preseeds, used_tokens, tuple(sorted(reranked)), stage2_result

    async def _execute_retrievals_async(
        self,
        input_data: DecisionInput,
        stage1: dict[str, Any],
        call_ctx: Mapping[str, Any],
        cfg: PreTurnRouterConfig | None = None,
    ) -> tuple[tuple[RAGPreSeed, ...], int, tuple[str, ...], DecisionResult | None]:
        user = call_ctx.get("user")
        client = call_ctx.get("client")
        metadata = call_ctx.get("metadata")
        active_cfg = self.config if cfg is None else cfg
        query = _message_text(input_data)
        hits_by_store: dict[str, list[RAGSnippet]] = {}
        auto_entries: dict[str, list[ExactEntry]] = stage1["auto_entries"]
        for store_key in stage1["auto_stores"]:
            retriever = self.retrievers.get(store_key)
            if retriever is None or retriever.gate_only:
                continue
            _validate_read_only_retriever(retriever)
            entries = auto_entries.get(store_key, [])
            selected_ids = [e.entry_id for e in entries]
            raw = (
                await _invoke_handler_async(
                    retriever,
                    query,
                    selected_ids,
                    active_cfg.rerank_max_keep,
                )
                if retriever.handler is not None
                else None
            )
            hits_by_store[store_key] = self._collect_hits_for_entries(
                retriever, entries, raw
            )

        batches = [
            (store_key, hits)
            for store_key, hits in hits_by_store.items()
            if len(hits) > active_cfg.rerank_trigger_count
        ]
        reranked: set[str] = set()
        rerank_fallback: set[str] = set()
        stage2_result: DecisionResult | None = None
        if batches:
            blocks, q_map, idx_map = self._rerank_request(input_data, batches)
            if q_map:
                active_client = self.client if client is None else client
                if (
                    active_client is not None
                    or self.replay_cache is not None
                    or _has_credentials(
                        client=active_client,
                        credential_resolver=self.credential_resolver,
                    )
                ):
                    assistant = self._rerank_assistant(q_map, client=active_client)
                    stage2_result, _ = await _arun_decision_with_timeout(
                        assistant.spec,
                        blocks,
                        timeout_seconds=active_cfg.timeout_seconds,
                        user=user,
                        client=active_client,
                        metadata=metadata,
                    )
                hits_by_store, reranked, rerank_fallback = self._apply_rerank(
                    hits_by_store,
                    batches,
                    idx_map,
                    stage2_result,
                    suggest_threshold=active_cfg.suggest_threshold,
                )

        preseeds, used_tokens = self._build_preseeds(
            stage1,
            hits_by_store,
            (reranked, rerank_fallback),
            query=query,
            max_preseed_tokens=active_cfg.max_preseed_tokens,
        )
        return preseeds, used_tokens, tuple(sorted(reranked)), stage2_result

    def route(  # noqa: PLR0913
        self,
        input_data: DecisionInput,
        *,
        allowed_stores: Collection[str] | None = None,
        mode: str = "auto",
        user: Any = None,
        client: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> RAGRoutingResult:
        """Synchronously gate stores, pick exact entries, execute read-only retrieval, and rerank."""
        if mode == "off" or not _message_text(input_data).strip():
            return RAGRoutingResult()
        questions, store_key_map, entry_key_map = self.build_stage1_questions(
            allowed_stores=allowed_stores
        )
        if not questions:
            return RAGRoutingResult()
        active_client = self.client if client is None else client
        if (
            active_client is None
            and self.replay_cache is None
            and not _has_credentials(
                client=active_client,
                credential_resolver=self.credential_resolver,
            )
        ):
            return RAGRoutingResult(
                used_fallback=True, fallback_reason="missing_credentials"
            )
        assistant = DecisionAssistant(
            kind="preturn_rag_gate",
            questions=questions,
            model=self.model,
            timeout_seconds=self.config.timeout_seconds,
            persist=self.persist,
            spend_hook=self.spend_hook,
            spend_guard=self.spend_guard,
            credential_resolver=self.credential_resolver,
            use_cache=self.use_cache,
            replay_cache=self.replay_cache,
            client=active_client,
        )
        try:
            stage1_res = run_decision_call(
                assistant.spec,
                input_data,
                user=user,
                client=active_client,
                metadata=metadata,
            )
        except Exception as exc:  # noqa: BLE001 - fail-open router
            logger.warning("RAG Stage-1 router failed open: %s", type(exc).__name__)
            return RAGRoutingResult(
                used_fallback=True, fallback_reason=type(exc).__name__
            )
        if not stage1_res.ok:
            reason = (
                stage1_res.error_code.value
                if stage1_res.error_code is not None
                else "provider_error"
            )
            return RAGRoutingResult(
                used_fallback=True,
                fallback_reason=reason,
                stage1_result=stage1_res,
            )
        active_cfg = replace(self.config, mode=mode)
        stage1 = self._collect_stage1_decisions(
            stage1_res.answers,
            store_key_map,
            entry_key_map,
            cfg=active_cfg,
        )
        preseeds, used_tokens, reranked_stores, stage2_res = (
            self._execute_retrievals_sync(
                input_data,
                stage1,
                {"user": user, "client": active_client, "metadata": metadata},
                cfg=active_cfg,
            )
            if mode == "auto" and stage1["auto_stores"]
            else ((), 0, (), None)
        )
        hints = tuple(stage1["hint_labels"])
        hint_text = _truncate_hint_lines(
            (), hints, max_tokens=self.config.max_hint_tokens
        )
        return RAGRoutingResult(
            preseeds=preseeds,
            hints=hints,
            hint_text=hint_text,
            store_scores=MappingProxyType(stage1["store_scores"]),
            entry_scores=MappingProxyType(stage1["entry_scores"]),
            hindsight_skipped=stage1["hindsight_skipped"],
            tokens_injected=used_tokens + _estimate_tokens(hint_text),
            reranked_stores=reranked_stores,
            used_fallback=False,
            fallback_reason="",
            replayed=bool(stage1_res.replayed),
            stage1_result=stage1_res,
            stage2_result=stage2_res,
        )

    async def aroute(  # noqa: PLR0913
        self,
        input_data: DecisionInput,
        *,
        allowed_stores: Collection[str] | None = None,
        mode: str = "auto",
        user: Any = None,
        client: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> RAGRoutingResult:
        """Asynchronously gate stores, pick exact entries, execute read-only retrieval, and rerank."""
        if mode == "off" or not _message_text(input_data).strip():
            return RAGRoutingResult()
        questions, store_key_map, entry_key_map = self.build_stage1_questions(
            allowed_stores=allowed_stores
        )
        if not questions:
            return RAGRoutingResult()
        active_client = self.client if client is None else client
        if (
            active_client is None
            and self.replay_cache is None
            and not _has_credentials(
                client=active_client,
                credential_resolver=self.credential_resolver,
            )
        ):
            return RAGRoutingResult(
                used_fallback=True, fallback_reason="missing_credentials"
            )
        assistant = DecisionAssistant(
            kind="preturn_rag_gate",
            questions=questions,
            model=self.model,
            timeout_seconds=self.config.timeout_seconds,
            persist=self.persist,
            spend_hook=self.spend_hook,
            spend_guard=self.spend_guard,
            credential_resolver=self.credential_resolver,
            use_cache=self.use_cache,
            replay_cache=self.replay_cache,
            client=active_client,
        )
        stage1_res, fail_reason = await _arun_decision_with_timeout(
            assistant.spec,
            input_data,
            timeout_seconds=self.config.timeout_seconds,
            user=user,
            client=active_client,
            metadata=metadata,
        )
        if fail_reason:
            return RAGRoutingResult(
                used_fallback=True,
                fallback_reason=fail_reason,
                stage1_result=stage1_res,
            )
        active_cfg = replace(self.config, mode=mode)
        stage1 = self._collect_stage1_decisions(
            stage1_res.answers,
            store_key_map,
            entry_key_map,
            cfg=active_cfg,
        )
        preseeds, used_tokens, reranked_stores, stage2_res = (
            await self._execute_retrievals_async(
                input_data,
                stage1,
                {"user": user, "client": active_client, "metadata": metadata},
                cfg=active_cfg,
            )
            if mode == "auto" and stage1["auto_stores"]
            else ((), 0, (), None)
        )
        hints = tuple(stage1["hint_labels"])
        hint_text = _truncate_hint_lines(
            (), hints, max_tokens=self.config.max_hint_tokens
        )
        return RAGRoutingResult(
            preseeds=preseeds,
            hints=hints,
            hint_text=hint_text,
            store_scores=MappingProxyType(stage1["store_scores"]),
            entry_scores=MappingProxyType(stage1["entry_scores"]),
            hindsight_skipped=stage1["hindsight_skipped"],
            tokens_injected=used_tokens + _estimate_tokens(hint_text),
            reranked_stores=reranked_stores,
            used_fallback=False,
            fallback_reason="",
            replayed=bool(stage1_res.replayed),
            stage1_result=stage1_res,
            stage2_result=stage2_res,
        )


# ---------------------------------------------------------------------------
# Pluggable Question Groups & Combined PreTurnDecisionRouter
# ---------------------------------------------------------------------------


class QuestionGroup(Protocol):
    """Pluggable rubric group merged into Stage-1's single ``DecisionAssistant`` call."""

    group_id: str

    def build_questions(
        self,
        message: str,
        context: Mapping[str, Any] | None = None,
    ) -> Mapping[str, DecisionQuestion]: ...


@dataclass(frozen=True)
class StaticQuestionGroup:
    """Convenience ``QuestionGroup`` wrapping a static mapping or callable."""

    group_id: str
    questions: (
        Mapping[str, DecisionQuestion]
        | Callable[[str, Mapping[str, Any] | None], Mapping[str, DecisionQuestion]]
    )
    interpret: Callable[[Mapping[str, DecisionAnswer], DecisionResult], Any] | None = (
        None
    )

    def build_questions(
        self,
        message: str,
        context: Mapping[str, Any] | None = None,
    ) -> Mapping[str, DecisionQuestion]:
        if callable(self.questions):
            return self.questions(message, context)
        return self.questions


@dataclass(frozen=True)
class PreTurnRouterResult:
    """Combined Stage-1 + Stage-2 pre-turn routing decision and telemetry."""

    mode: str = "auto"
    auto_loaded_skills: tuple[str, ...] = ()
    suggested_skills: tuple[str, ...] = ()
    auto_loaded_toolkits: tuple[Any, ...] = ()
    rag_preseeds: tuple[RAGPreSeed, ...] = ()
    rag_hints: tuple[str, ...] = ()
    hindsight_skipped: bool = False
    tokens_injected: int = 0
    router_ms: int = 0
    cache_hit: bool = False
    hint_text: str = ""
    skill_scores: Mapping[str, float] = field(
        default_factory=lambda: MappingProxyType({})
    )
    store_scores: Mapping[str, float] = field(
        default_factory=lambda: MappingProxyType({})
    )
    entry_scores: Mapping[str, float] = field(
        default_factory=lambda: MappingProxyType({})
    )
    extra_answers: Mapping[str, Mapping[str, DecisionAnswer]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    extra_outputs: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    used_fallback: bool = False
    fallback_reason: str = ""
    stage1_result: DecisionResult | None = None
    stage2_result: DecisionResult | None = None

    def to_pre_seed_calls(self) -> list[Any]:
        """Convert RAG pre-seeds lazily into ``PreSeedCall`` instances."""
        return [item.to_pre_seed_call() for item in self.rag_preseeds]

    def to_telemetry(self) -> dict[str, Any]:
        """Structured observability payload for ``StructuredCall.metadata['context']``."""
        payload: dict[str, Any] = {
            "mode": self.mode,
            "auto_loaded_skills": list(self.auto_loaded_skills),
            "suggested_skills": list(self.suggested_skills),
            "rag_preseeds": [item.store_key for item in self.rag_preseeds],
            "rag_hints": list(self.rag_hints),
            "hindsight_skipped": self.hindsight_skipped,
            "tokens_injected": self.tokens_injected,
            "router_ms": self.router_ms,
            "cache_hit": self.cache_hit,
        }
        if self.used_fallback or self.fallback_reason:
            payload["fallback_reason"] = self.fallback_reason or "fallback"
        return payload


class PreTurnDecisionRouter:
    """Combines skill selection, read-only RAG gating, and extra question groups."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        skill_selector: DecisionToolkitSelector | None = None,
        rag_router: DecisionRAGRouter | None = None,
        extra_question_groups: Sequence[QuestionGroup] = (),
        config: PreTurnRouterConfig | None = None,
        model: str = DEFAULT_DECISIONS_MODEL,
        client: Any = None,
        persist: bool = False,
        spend_hook: Any = None,
        spend_guard: Any = None,
        credential_resolver: Callable[[], str] | None = None,
        replay_cache: Any = None,
        use_cache: bool = True,
    ) -> None:
        self.config = config or PreTurnRouterConfig()
        self.skill_selector = skill_selector
        self.rag_router = rag_router
        self.extra_question_groups = tuple(extra_question_groups)
        self.model = model
        self.client = client
        self.persist = persist
        self.spend_hook = spend_hook
        self.spend_guard = spend_guard
        self.credential_resolver = credential_resolver
        self.replay_cache = replay_cache
        self.use_cache = use_cache

    def _build_combined_stage1(
        self,
        input_data: DecisionInput,
        *,
        loaded_skills: Collection[str],
        allowed_skills: Collection[str] | None,
        allowed_stores: Collection[str] | None,
        context: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        used_keys: set[str] = set()
        questions: dict[str, DecisionQuestion] = {}

        skill_key_map: dict[str, SkillDescriptor] = {}
        if self.skill_selector is not None:
            s_qs, skill_key_map = self.skill_selector.build_questions(
                loaded_skills,
                allowed_skills=allowed_skills,
                used_keys=used_keys,
            )
            questions.update(s_qs)

        extra_key_map: dict[str, tuple[QuestionGroup, str]] = {}
        message_text = _message_text(input_data)
        for group in self.extra_question_groups:
            group_qs = group.build_questions(message_text, context) or {}
            prefix = f"ext__{_SAFE_SLUG_RE.sub('_', str(group.group_id))}__"
            for orig_key, question in group_qs.items():
                wire_key = _safe_wire_key(prefix, str(orig_key), used_keys)
                questions[wire_key] = question
                extra_key_map[wire_key] = (group, str(orig_key))

        store_key_map: dict[str, str] = {}
        entry_key_map: dict[str, tuple[str, ExactEntry]] = {}
        if self.rag_router is not None:
            remaining_budget = max(0, DEFAULT_MAX_QUESTIONS_PER_BATCH - len(questions))
            if remaining_budget > 0:
                r_qs, store_key_map, entry_key_map = (
                    self.rag_router.build_stage1_questions(
                        allowed_stores=allowed_stores,
                        used_keys=used_keys,
                        question_budget=remaining_budget,
                    )
                )
                questions.update(r_qs)

        return {
            "questions": questions,
            "skill_key_map": skill_key_map,
            "store_key_map": store_key_map,
            "entry_key_map": entry_key_map,
            "extra_key_map": extra_key_map,
        }

    def _slice_extra_answers(
        self,
        answers: Mapping[str, DecisionAnswer],
        extra_key_map: Mapping[str, tuple[QuestionGroup, str]],
        stage1_result: DecisionResult,
    ) -> tuple[dict[str, Mapping[str, DecisionAnswer]], dict[str, Any]]:
        grouped: dict[str, dict[str, DecisionAnswer]] = {
            g.group_id: {} for g in self.extra_question_groups
        }
        for wire_key, (group, orig_key) in extra_key_map.items():
            if wire_key in answers:
                grouped.setdefault(group.group_id, {})[orig_key] = answers[wire_key]
        outputs: dict[str, Any] = {}
        for group in self.extra_question_groups:
            sliced = MappingProxyType(grouped.get(group.group_id, {}))
            grouped[group.group_id] = sliced  # type: ignore[assignment]
            interpreter = getattr(group, "interpret", None) or getattr(
                group, "on_answers", None
            )
            if callable(interpreter):
                try:
                    outputs[group.group_id] = interpreter(sliced, stage1_result)
                except Exception:  # noqa: BLE001 - extra group callback cannot break turn
                    logger.warning(
                        "QuestionGroup %r interpreter failed",
                        group.group_id,
                        exc_info=True,
                    )
        return grouped, outputs

    def _fail_open(
        self,
        *,
        reason: str,
        started: float,
        stage1_result: DecisionResult | None = None,
    ) -> PreTurnRouterResult:
        return PreTurnRouterResult(
            mode=self.config.mode,
            router_ms=int((time.monotonic() - started) * 1000),
            used_fallback=True,
            fallback_reason=reason,
            stage1_result=stage1_result,
        )

    def _finalize(  # noqa: PLR0913
        self,
        *,
        bundle: dict[str, Any],
        stage1_res: DecisionResult,
        stage2_res: DecisionResult | None,
        rag_preseeds: tuple[RAGPreSeed, ...],
        rag_tokens: int,
        stage1_rag: dict[str, Any],
        base_tool_count: int,
        started: float,
    ) -> PreTurnRouterResult:
        mode = self.config.mode
        skill_res = (
            self.skill_selector.interpret_answers(
                stage1_res.answers,
                bundle["skill_key_map"],
                base_tool_count=base_tool_count,
                mode=mode,
                auto_threshold=self.config.auto_threshold,
                suggest_threshold=self.config.suggest_threshold,
                max_auto_skills_per_turn=self.config.max_auto_skills_per_turn,
                max_active_tools=self.config.max_active_tools,
                max_hint_tokens=self.config.max_hint_tokens,
                decision_result=stage1_res,
            )
            if self.skill_selector is not None and bundle["skill_key_map"]
            else SkillSelectionResult()
        )
        extra_answers, extra_outputs = self._slice_extra_answers(
            stage1_res.answers,
            bundle["extra_key_map"],
            stage1_res,
        )
        rag_hints = tuple(stage1_rag["hint_labels"])
        hint_text = _truncate_hint_lines(
            skill_res.suggested,
            rag_hints,
            max_tokens=self.config.max_hint_tokens,
        )
        hint_tokens = _estimate_tokens(hint_text)
        return PreTurnRouterResult(
            mode=mode,
            auto_loaded_skills=skill_res.auto_loaded,
            suggested_skills=skill_res.suggested,
            auto_loaded_toolkits=skill_res.auto_loaded_toolkits,
            rag_preseeds=rag_preseeds,
            rag_hints=rag_hints,
            hindsight_skipped=bool(stage1_rag["hindsight_skipped"]),
            tokens_injected=rag_tokens + hint_tokens,
            router_ms=int((time.monotonic() - started) * 1000),
            cache_hit=bool(stage1_res.replayed),
            hint_text=hint_text,
            skill_scores=skill_res.scores,
            store_scores=MappingProxyType(stage1_rag["store_scores"]),
            entry_scores=MappingProxyType(stage1_rag["entry_scores"]),
            extra_answers=MappingProxyType(extra_answers),
            extra_outputs=MappingProxyType(extra_outputs),
            used_fallback=False,
            fallback_reason="",
            stage1_result=stage1_res,
            stage2_result=stage2_res,
        )

    def _stage1_assistant(
        self,
        questions: Mapping[str, DecisionQuestion],
        *,
        client: Any,
    ) -> DecisionAssistant:
        return DecisionAssistant(
            kind="preturn_decision_router",
            questions=questions,
            model=self.model,
            timeout_seconds=self.config.timeout_seconds,
            persist=self.persist,
            spend_hook=self.spend_hook,
            spend_guard=self.spend_guard,
            credential_resolver=self.credential_resolver,
            use_cache=self.use_cache,
            replay_cache=self.replay_cache,
            client=client,
        )

    def route(  # noqa: PLR0913
        self,
        input_data: DecisionInput,
        *,
        loaded_skills: Collection[str] = (),
        allowed_skills: Collection[str] | None = None,
        allowed_stores: Collection[str] | None = None,
        base_tool_count: int = 0,
        context: Mapping[str, Any] | None = None,
        user: Any = None,
        client: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> PreTurnRouterResult:
        """Synchronously execute combined Stage-1 routing + Stage-2 RAG execution/rerank."""
        started = time.monotonic()
        mode = self.config.mode
        if mode == "off" or not _message_text(input_data).strip():
            return PreTurnRouterResult(
                mode=mode, router_ms=int((time.monotonic() - started) * 1000)
            )
        bundle = self._build_combined_stage1(
            input_data,
            loaded_skills=loaded_skills,
            allowed_skills=allowed_skills,
            allowed_stores=allowed_stores,
            context=context,
        )
        questions = bundle["questions"]
        if not questions:
            return PreTurnRouterResult(
                mode=mode, router_ms=int((time.monotonic() - started) * 1000)
            )
        active_client = self.client if client is None else client
        if (
            active_client is None
            and self.replay_cache is None
            and not _has_credentials(
                client=active_client,
                credential_resolver=self.credential_resolver,
            )
        ):
            return self._fail_open(reason="missing_credentials", started=started)
        assistant = self._stage1_assistant(questions, client=active_client)
        try:
            stage1_res = run_decision_call(
                assistant.spec,
                input_data,
                user=user,
                client=active_client,
                metadata=metadata,
            )
        except Exception as exc:  # noqa: BLE001 - fail-open pre-turn router
            logger.warning("PreTurnDecisionRouter failed open: %s", type(exc).__name__)
            return self._fail_open(reason=type(exc).__name__, started=started)
        if not stage1_res.ok:
            reason = (
                stage1_res.error_code.value
                if stage1_res.error_code is not None
                else "provider_error"
            )
            return self._fail_open(
                reason=reason, started=started, stage1_result=stage1_res
            )

        stage1_rag = (
            self.rag_router._collect_stage1_decisions(  # noqa: SLF001
                stage1_res.answers,
                bundle["store_key_map"],
                bundle["entry_key_map"],
                cfg=self.config,
            )
            if self.rag_router is not None
            else {
                "store_scores": {},
                "entry_scores": {},
                "auto_stores": [],
                "auto_entries": {},
                "hint_labels": [],
                "hindsight_skipped": False,
            }
        )
        rag_preseeds: tuple[RAGPreSeed, ...] = ()
        rag_tokens = 0
        stage2_res: DecisionResult | None = None
        if self.rag_router is not None and mode == "auto" and stage1_rag["auto_stores"]:
            rag_preseeds, rag_tokens, _, stage2_res = (
                self.rag_router._execute_retrievals_sync(  # noqa: SLF001
                    input_data,
                    stage1_rag,
                    {"user": user, "client": active_client, "metadata": metadata},
                    cfg=self.config,
                )
            )
        return self._finalize(
            bundle=bundle,
            stage1_res=stage1_res,
            stage2_res=stage2_res,
            rag_preseeds=rag_preseeds,
            rag_tokens=rag_tokens,
            stage1_rag=stage1_rag,
            base_tool_count=base_tool_count,
            started=started,
        )

    async def aroute(  # noqa: PLR0913
        self,
        input_data: DecisionInput,
        *,
        loaded_skills: Collection[str] = (),
        allowed_skills: Collection[str] | None = None,
        allowed_stores: Collection[str] | None = None,
        base_tool_count: int = 0,
        context: Mapping[str, Any] | None = None,
        user: Any = None,
        client: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> PreTurnRouterResult:
        """Asynchronously execute combined Stage-1 routing + Stage-2 RAG execution/rerank."""
        started = time.monotonic()
        mode = self.config.mode
        if mode == "off" or not _message_text(input_data).strip():
            return PreTurnRouterResult(
                mode=mode, router_ms=int((time.monotonic() - started) * 1000)
            )
        bundle = self._build_combined_stage1(
            input_data,
            loaded_skills=loaded_skills,
            allowed_skills=allowed_skills,
            allowed_stores=allowed_stores,
            context=context,
        )
        questions = bundle["questions"]
        if not questions:
            return PreTurnRouterResult(
                mode=mode, router_ms=int((time.monotonic() - started) * 1000)
            )
        active_client = self.client if client is None else client
        if (
            active_client is None
            and self.replay_cache is None
            and not _has_credentials(
                client=active_client,
                credential_resolver=self.credential_resolver,
            )
        ):
            return self._fail_open(reason="missing_credentials", started=started)
        assistant = self._stage1_assistant(questions, client=active_client)
        stage1_res, fail_reason = await _arun_decision_with_timeout(
            assistant.spec,
            input_data,
            timeout_seconds=self.config.timeout_seconds,
            user=user,
            client=active_client,
            metadata=metadata,
        )
        if fail_reason:
            return self._fail_open(
                reason=fail_reason, started=started, stage1_result=stage1_res
            )

        stage1_rag = (
            self.rag_router._collect_stage1_decisions(  # noqa: SLF001
                stage1_res.answers,
                bundle["store_key_map"],
                bundle["entry_key_map"],
                cfg=self.config,
            )
            if self.rag_router is not None
            else {
                "store_scores": {},
                "entry_scores": {},
                "auto_stores": [],
                "auto_entries": {},
                "hint_labels": [],
                "hindsight_skipped": False,
            }
        )
        rag_preseeds: tuple[RAGPreSeed, ...] = ()
        rag_tokens = 0
        stage2_res: DecisionResult | None = None
        if self.rag_router is not None and mode == "auto" and stage1_rag["auto_stores"]:
            (
                rag_preseeds,
                rag_tokens,
                _,
                stage2_res,
            ) = await self.rag_router._execute_retrievals_async(  # noqa: SLF001
                input_data,
                stage1_rag,
                {"user": user, "client": active_client, "metadata": metadata},
                cfg=self.config,
            )
        return self._finalize(
            bundle=bundle,
            stage1_res=stage1_res,
            stage2_res=stage2_res,
            rag_preseeds=rag_preseeds,
            rag_tokens=rag_tokens,
            stage1_rag=stage1_rag,
            base_tool_count=base_tool_count,
            started=started,
        )

    def route_sync(
        self, input_data: DecisionInput, **kwargs: Any
    ) -> PreTurnRouterResult:
        """Bridge-safe synchronous entry point."""
        return _run_coro_sync(self.aroute, input_data, **kwargs)


__all__ = [
    "CHARS_PER_TOKEN",
    "DEFAULT_AUTO_THRESHOLD",
    "DEFAULT_IDLE_TURNS",
    "DEFAULT_MAX_ACTIVE_TOOLS",
    "DEFAULT_MAX_AUTO_SKILLS_PER_TURN",
    "DEFAULT_MAX_EXACT_ENTRIES",
    "DEFAULT_MAX_HINT_TOKENS",
    "DEFAULT_MAX_PRESEED_TOKENS",
    "DEFAULT_RERANK_MAX_KEEP",
    "DEFAULT_RERANK_TRIGGER_COUNT",
    "DEFAULT_ROUTER_TIMEOUT_SECONDS",
    "DEFAULT_SUGGEST_THRESHOLD",
    "ROUTER_MODES",
    "DecisionRAGRouter",
    "DecisionToolkitSelector",
    "ExactEntry",
    "PreTurnDecisionRouter",
    "PreTurnRouterConfig",
    "PreTurnRouterResult",
    "QuestionGroup",
    "RAGPreSeed",
    "RAGRetriever",
    "RAGRoutingResult",
    "RAGSnippet",
    "ReadOnlyRetrieverError",
    "SkillDescriptor",
    "SkillSelectionResult",
    "StaticQuestionGroup",
]
