"""DecisionAssistant rubric and batch classifier for thread auto-tagging."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from dataclasses import field
from types import MappingProxyType
from typing import TYPE_CHECKING
from typing import Any

from django_ergo.conversation.tag_syntax import TagError
from django_ergo.conversation.tag_syntax import TagHints
from django_ergo.conversation.tag_syntax import format_tag
from django_ergo.conversation.tag_syntax import parse_tag
from django_ergo.conversation.tag_syntax import slugify_tag_value
from django_ergo.decisions.assistant import DecisionAssistant
from django_ergo.decisions.assistant import arun_decision_call
from django_ergo.decisions.assistant import run_decision_call
from django_ergo.decisions.client import resolve_decisions_api_key
from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
from django_ergo.decisions.constants import DEFAULT_MAX_QUESTIONS_PER_BATCH
from django_ergo.decisions.constants import MAX_CHOICE_OPTION_CHARS
from django_ergo.decisions.constants import MAX_CRITERIA_COUNT
from django_ergo.decisions.constants import MAX_QUESTIONS_PER_REQUEST
from django_ergo.decisions.constants import MIN_CRITERIA_COUNT
from django_ergo.decisions.types import ChoiceAnswer
from django_ergo.decisions.types import ChoiceQuestion
from django_ergo.decisions.types import DecisionResult
from django_ergo.decisions.types import DecisionTextInput
from django_ergo.decisions.types import extract_choice_confidence
from django_ergo.decisions.types import is_finite_float

if TYPE_CHECKING:
    from collections.abc import Collection
    from collections.abc import Mapping
    from collections.abc import Sequence

logger = logging.getLogger(__name__)

AUTO_TAG_KEYS = ("kind", "priority", "project")
NO_PROJECT_CHOICE = "__none__"
DEFAULT_TAG_CONFIDENCE_THRESHOLD = 0.5
DEFAULT_TAGGER_TIMEOUT_SECONDS = 5.0

DEFAULT_KIND_CHOICES: dict[str, str] = {
    "feature": "New feature, capability build, or enhancement",
    "fix": "Bug fix, defect resolution, or regression repair",
    "ops": "Operations, deployment, monitoring, infra, or incident handling",
    "review": "Code review, PR review, audit, or feedback analysis",
    "research": "Investigation, exploration, architecture design, or spike",
    "question": "Q&A, explanation, lookup, or general assistance",
    "chore": "Routine maintenance, cleanup, dependency update, or refactor",
}

DEFAULT_PRIORITY_CHOICES: dict[str, str] = {
    "urgent": "Urgent / P0: immediate blocker, outage, or time-critical escalation",
    "high": "High / P1: important deliverable or active priority work",
    "medium": "Medium / P2: normal priority task or standard work item",
    "low": "Low / P3: minor cleanup, nice-to-have, or low-urgency question",
}

_KEY_INSTRUCTIONS: dict[str, str] = {
    "kind": "Classify the primary work kind of this thread.",
    "priority": "Classify the urgency/priority level of this thread.",
    "project": (
        "Identify which project this thread belongs to, or choose "
        f"'{NO_PROJECT_CHOICE}' if no project applies or it is unclear."
    ),
}


@dataclass(frozen=True)
class ThreadTagPrediction:
    """Typed prediction from ``ThreadAutoTaggerDecision``."""

    tags: tuple[str, ...] = ()
    answers: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    confidences: Mapping[str, float] = field(
        default_factory=lambda: MappingProxyType({})
    )
    used_fallback: bool = False
    fallback_reason: str = ""
    replayed: bool = False
    decision_result: DecisionResult | None = None


@dataclass(frozen=True)
class ThreadTagCandidate:
    """One session item for batched thread auto-tagging."""

    session_id: str
    text: str
    hints: TagHints | None = None
    include_keys: tuple[str, ...] = AUTO_TAG_KEYS
    known_projects: tuple[str, ...] = ()
    user: Any = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


def _validate_threshold(threshold: float) -> float:
    if not is_finite_float(threshold) or not 0.0 <= threshold <= 1.0:
        msg = "confidence_threshold must be between 0.0 and 1.0"
        raise ValueError(msg)
    return float(threshold)


def _validate_batch_size(batch_size: int) -> int:
    if (
        isinstance(batch_size, bool)
        or not isinstance(batch_size, int)
        or not 1 <= batch_size <= MAX_QUESTIONS_PER_REQUEST
    ):
        msg = "batch_size must be an integer between 1 and 1000"
        raise ValueError(msg)
    return batch_size


def _project_choices(
    key_hint: Any,
    known_projects: Sequence[str],
    *,
    strict: bool,
) -> dict[str, str]:
    choices: dict[str, str] = {}
    if key_hint is not None and key_hint.values:
        for item in key_hint.values:
            if len(item.value) <= MAX_CHOICE_OPTION_CHARS:
                choices[item.value] = item.description or f"Project: {item.value}"
    allow_extra = not strict or (key_hint is not None and key_hint.open is True)
    if allow_extra:
        for raw_proj in known_projects:
            slug = slugify_tag_value(str(raw_proj))
            if slug and slug not in choices and len(slug) <= MAX_CHOICE_OPTION_CHARS:
                choices[slug] = f"Project: {slug}"
    if not choices:
        return {}
    if len(choices) >= MAX_CRITERIA_COUNT:
        trimmed = list(choices.items())[: MAX_CRITERIA_COUNT - 1]
        choices = dict(trimmed)
    choices[NO_PROJECT_CHOICE] = "None of the listed projects / unclear"
    return choices


def _choices_for_key(
    key: str,
    hints: TagHints | None,
    known_projects: Sequence[str],
) -> dict[str, str]:
    strict = bool(hints is not None and hints.strict)
    key_hint = hints.key(key) if hints is not None else None
    if strict and key_hint is None:
        return {}
    if key == "project":
        allowed_proj = not strict or (
            key_hint is not None and (key_hint.values or key_hint.open is True)
        )
        return (
            _project_choices(key_hint, known_projects, strict=strict)
            if allowed_proj
            else {}
        )

    defaults = DEFAULT_KIND_CHOICES if key == "kind" else DEFAULT_PRIORITY_CHOICES
    if key_hint is not None and key_hint.values:
        configured = {
            item.value: (item.description or f"{key}: {item.value}")
            for item in key_hint.values
            if len(item.value) <= MAX_CHOICE_OPTION_CHARS
        }
        if len(configured) >= MIN_CRITERIA_COUNT:
            return dict(list(configured.items())[:MAX_CRITERIA_COUNT])
        return {} if strict else dict(defaults)
    return (
        {}
        if (strict and (key_hint is None or key_hint.open is not True))
        else dict(defaults)
    )


def build_thread_tag_questions(
    hints: TagHints | None = None,
    *,
    include_keys: Collection[str] | None = None,
    known_projects: Sequence[str] = (),
) -> dict[str, ChoiceQuestion]:
    """Build ``ChoiceQuestion``s for ``kind``, ``priority``, and ``project``."""
    allowed = set(AUTO_TAG_KEYS) if include_keys is None else set(include_keys)
    questions: dict[str, ChoiceQuestion] = {}
    for key in AUTO_TAG_KEYS:
        if key not in allowed:
            continue
        choices = _choices_for_key(key, hints, known_projects)
        if len(choices) < MIN_CRITERIA_COUNT:
            continue
        questions[key] = ChoiceQuestion(
            instructions=_KEY_INSTRUCTIONS[key],
            criteria=choices,
        )
    return questions


class ThreadAutoTaggerDecision(DecisionAssistant):
    """Fail-safe Decisions classifier predicting ``kind``, ``priority``, and ``project``."""

    kind = "thread_auto_tagger"
    questions = build_thread_tag_questions()
    model = DEFAULT_DECISIONS_MODEL
    timeout_seconds = DEFAULT_TAGGER_TIMEOUT_SECONDS


def _extract_confidence(answer: ChoiceAnswer) -> float:
    confidence, _ = extract_choice_confidence(answer)
    return confidence


def _interpret_answers(
    answers_by_key: Mapping[str, Any],
    *,
    threshold: float,
    hints: TagHints | None,
    result: DecisionResult,
) -> ThreadTagPrediction:
    tags: list[str] = []
    chosen: dict[str, str] = {}
    confidences: dict[str, float] = {}
    for key, answer in answers_by_key.items():
        if not isinstance(answer, ChoiceAnswer):
            continue
        confidence, valid_confidence = extract_choice_confidence(answer)
        confidences[key] = confidence
        if not valid_confidence or confidence < threshold:
            continue
        choice = answer.choice
        if key == "project" and choice == NO_PROJECT_CHOICE:
            continue
        if key == "project" and (hints is None or not hints.strict):
            choice = slugify_tag_value(choice)
            if not choice:
                continue
        candidate_tag = format_tag(key, choice)
        try:
            parsed_key, parsed_val = parse_tag(candidate_tag)
        except TagError:
            continue
        tags.append(format_tag(parsed_key, parsed_val))
        chosen[parsed_key] = parsed_val
    return ThreadTagPrediction(
        tags=tuple(sorted(set(tags))),
        answers=MappingProxyType(chosen),
        confidences=MappingProxyType(confidences),
        used_fallback=False,
        fallback_reason="",
        replayed=result.replayed,
        decision_result=result,
    )


def _fallback_prediction(
    reason: str, *, result: DecisionResult | None = None
) -> ThreadTagPrediction:
    return ThreadTagPrediction(
        tags=(),
        used_fallback=True,
        fallback_reason=reason,
        replayed=bool(result.replayed) if result is not None else False,
        decision_result=result,
    )


def _has_credentials(
    *,
    client: Any = None,
    assistant: ThreadAutoTaggerDecision | None = None,
    credential_resolver: Any = None,
) -> bool:
    if client is not None or (
        assistant is not None and assistant.decision_client is not None
    ):
        return True
    resolver = credential_resolver
    if resolver is None and assistant is not None:
        resolver = assistant.spec.credential_resolver
    return bool(resolve_decisions_api_key(credential_resolver=resolver))


def _resolve_tagger(
    assistant: ThreadAutoTaggerDecision | None,
    *,
    client: Any = None,
    **spec_options: Any,
) -> ThreadAutoTaggerDecision:
    if assistant is not None:
        return assistant
    options = {k: v for k, v in spec_options.items() if v is not None}
    return ThreadAutoTaggerDecision(client=client, **options)


def classify_thread_tags(  # noqa: PLR0913
    text: str,
    *,
    hints: TagHints | None = None,
    include_keys: Collection[str] | None = None,
    known_projects: Sequence[str] = (),
    assistant: ThreadAutoTaggerDecision | None = None,
    client: Any = None,
    user: Any = None,
    confidence_threshold: float = DEFAULT_TAG_CONFIDENCE_THRESHOLD,
    persist: bool | None = None,
    replay_cache: Any = None,
    timeout_seconds: float | None = None,
    credential_resolver: Any = None,
    model: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> ThreadTagPrediction:
    """Synchronously classify a single thread's text into ``ThreadTag`` values."""
    threshold = _validate_threshold(confidence_threshold)
    if not isinstance(text, str) or not text.strip():
        return _fallback_prediction("empty")
    questions = build_thread_tag_questions(
        hints, include_keys=include_keys, known_projects=known_projects
    )
    if not questions:
        return _fallback_prediction("no_questions")
    tagger = _resolve_tagger(
        assistant,
        client=client,
        persist=persist,
        replay_cache=replay_cache,
        timeout_seconds=timeout_seconds,
        credential_resolver=credential_resolver,
        model=model,
    )
    if not _has_credentials(
        client=client, assistant=tagger, credential_resolver=credential_resolver
    ):
        return _fallback_prediction("missing_credentials")
    spec = tagger.build_spec(questions=questions)
    active_client = tagger.decision_client if client is None else client
    try:
        result = run_decision_call(
            spec,
            text.strip(),
            user=user,
            client=active_client,
            metadata=metadata,
        )
    except Exception:  # noqa: BLE001 - fail-safe auto-tagger never breaks callers
        logger.warning("Thread auto-tagger failed; skipping tags", exc_info=True)
        return _fallback_prediction("exception")
    if not result.ok:
        reason = (
            result.error_code.value
            if result.error_code is not None
            else "provider_error"
        )
        return _fallback_prediction(reason, result=result)
    return _interpret_answers(
        {key: result.get(key) for key in questions},
        threshold=threshold,
        hints=hints,
        result=result,
    )


async def aclassify_thread_tags(  # noqa: PLR0913
    text: str,
    *,
    hints: TagHints | None = None,
    include_keys: Collection[str] | None = None,
    known_projects: Sequence[str] = (),
    assistant: ThreadAutoTaggerDecision | None = None,
    client: Any = None,
    user: Any = None,
    confidence_threshold: float = DEFAULT_TAG_CONFIDENCE_THRESHOLD,
    persist: bool | None = None,
    replay_cache: Any = None,
    timeout_seconds: float | None = None,
    credential_resolver: Any = None,
    model: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> ThreadTagPrediction:
    """Asynchronously classify a single thread's text into ``ThreadTag`` values."""
    threshold = _validate_threshold(confidence_threshold)
    if not isinstance(text, str) or not text.strip():
        return _fallback_prediction("empty")
    questions = build_thread_tag_questions(
        hints, include_keys=include_keys, known_projects=known_projects
    )
    if not questions:
        return _fallback_prediction("no_questions")
    tagger = _resolve_tagger(
        assistant,
        client=client,
        persist=persist,
        replay_cache=replay_cache,
        timeout_seconds=timeout_seconds,
        credential_resolver=credential_resolver,
        model=model,
    )
    if not _has_credentials(
        client=client, assistant=tagger, credential_resolver=credential_resolver
    ):
        return _fallback_prediction("missing_credentials")
    spec = tagger.build_spec(questions=questions)
    active_client = tagger.decision_client if client is None else client
    try:
        result = await arun_decision_call(
            spec,
            text.strip(),
            user=user,
            client=active_client,
            metadata=metadata,
        )
    except Exception:  # noqa: BLE001 - fail-safe auto-tagger never breaks callers
        logger.warning("Thread auto-tagger failed; skipping tags", exc_info=True)
        return _fallback_prediction("exception")
    if not result.ok:
        reason = (
            result.error_code.value
            if result.error_code is not None
            else "provider_error"
        )
        return _fallback_prediction(reason, result=result)
    return _interpret_answers(
        {key: result.get(key) for key in questions},
        threshold=threshold,
        hints=hints,
        result=result,
    )


def _pack_candidate_chunks(
    items: Sequence[tuple[int, ThreadTagCandidate, dict[str, ChoiceQuestion]]],
    chunk_limit: int,
) -> list[list[tuple[int, ThreadTagCandidate, dict[str, ChoiceQuestion]]]]:
    chunks: list[list[tuple[int, ThreadTagCandidate, dict[str, ChoiceQuestion]]]] = []
    current: list[tuple[int, ThreadTagCandidate, dict[str, ChoiceQuestion]]] = []
    current_q_count = 0
    for item in items:
        q_count = len(item[2])
        if current and current_q_count + q_count > chunk_limit:
            chunks.append(current)
            current = []
            current_q_count = 0
        current.append(item)
        current_q_count += q_count
    if current:
        chunks.append(current)
    return chunks


def _build_chunk_payload(
    chunk: Sequence[tuple[int, ThreadTagCandidate, dict[str, ChoiceQuestion]]],
) -> tuple[
    list[DecisionTextInput],
    dict[str, ChoiceQuestion],
    list[tuple[int, ThreadTagCandidate, dict[str, str]]],
]:
    blocks: list[DecisionTextInput] = []
    questions: dict[str, ChoiceQuestion] = {}
    mapping: list[tuple[int, ThreadTagCandidate, dict[str, str]]] = []
    for idx, candidate, item_questions in chunk:
        session_label = f"s{idx}"
        blocks.append(
            DecisionTextInput(f"[Session {session_label}]\n{candidate.text.strip()}")
        )
        key_map: dict[str, str] = {}
        for tag_key, question in item_questions.items():
            q_id = f"{session_label}__{tag_key}"
            key_map[tag_key] = q_id
            questions[q_id] = ChoiceQuestion(
                instructions=(
                    f"Evaluate ONLY [Session {session_label}]. Ignore all other sessions.\n"
                    f"{question.instructions}"
                ),
                criteria=question.criteria,
            )
        mapping.append((idx, candidate, key_map))
    return blocks, questions, mapping


def _collect_ready_candidates(
    candidates: Sequence[ThreadTagCandidate],
    predictions: list[ThreadTagPrediction],
) -> list[tuple[int, ThreadTagCandidate, dict[str, ChoiceQuestion]]]:
    ready: list[tuple[int, ThreadTagCandidate, dict[str, ChoiceQuestion]]] = []
    for idx, candidate in enumerate(candidates):
        if not isinstance(candidate.text, str) or not candidate.text.strip():
            continue
        item_questions = build_thread_tag_questions(
            candidate.hints,
            include_keys=candidate.include_keys,
            known_projects=candidate.known_projects,
        )
        if not item_questions:
            predictions[idx] = _fallback_prediction("no_questions")
            continue
        ready.append((idx, candidate, item_questions))
    return ready


@dataclass(frozen=True)
class _BatchRunConfig:
    tagger: ThreadAutoTaggerDecision
    active_client: Any
    user: Any
    chunk_limit: int
    threshold: float
    metadata: Mapping[str, Any] | None


def _apply_batch_chunk_result(
    chunk: Sequence[tuple[int, ThreadTagCandidate, dict[str, ChoiceQuestion]]],
    config: _BatchRunConfig,
    predictions: list[ThreadTagPrediction],
) -> None:
    blocks, questions, mapping = _build_chunk_payload(chunk)
    spec = config.tagger.build_spec(
        questions=questions, max_questions_per_batch=config.chunk_limit
    )
    try:
        result = run_decision_call(
            spec,
            blocks,
            user=config.user,
            client=config.active_client,
            metadata=config.metadata,
        )
    except Exception:  # noqa: BLE001 - fail-safe batch auto-tagger
        logger.warning(
            "Thread auto-tagger batch failed for %d sessions",
            len(chunk),
            exc_info=True,
        )
        for idx, _, _ in mapping:
            predictions[idx] = _fallback_prediction("exception")
        return
    if not result.ok:
        reason = (
            result.error_code.value
            if result.error_code is not None
            else "provider_error"
        )
        for idx, _, _ in mapping:
            predictions[idx] = _fallback_prediction(reason, result=result)
        return
    for idx, candidate, key_map in mapping:
        item_answers = {tag_key: result.get(q_id) for tag_key, q_id in key_map.items()}
        predictions[idx] = _interpret_answers(
            item_answers,
            threshold=config.threshold,
            hints=candidate.hints,
            result=result,
        )


def classify_threads_batch(  # noqa: PLR0913
    candidates: Sequence[ThreadTagCandidate],
    *,
    assistant: ThreadAutoTaggerDecision | None = None,
    client: Any = None,
    user: Any = None,
    confidence_threshold: float = DEFAULT_TAG_CONFIDENCE_THRESHOLD,
    batch_size: int = DEFAULT_MAX_QUESTIONS_PER_BATCH,
    persist: bool | None = None,
    replay_cache: Any = None,
    timeout_seconds: float | None = None,
    credential_resolver: Any = None,
    model: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> list[ThreadTagPrediction]:
    """Batch-classify thread candidates packing up to ``batch_size`` questions per call."""
    threshold = _validate_threshold(confidence_threshold)
    chunk_limit = _validate_batch_size(batch_size)
    if not candidates:
        return []
    tagger = _resolve_tagger(
        assistant,
        client=client,
        persist=persist,
        replay_cache=replay_cache,
        timeout_seconds=timeout_seconds,
        credential_resolver=credential_resolver,
        model=model,
    )
    if not _has_credentials(
        client=client, assistant=tagger, credential_resolver=credential_resolver
    ):
        return [_fallback_prediction("missing_credentials") for _ in candidates]

    predictions: list[ThreadTagPrediction] = [
        _fallback_prediction("empty") for _ in candidates
    ]
    ready = _collect_ready_candidates(candidates, predictions)
    config = _BatchRunConfig(
        tagger=tagger,
        active_client=tagger.decision_client if client is None else client,
        user=user,
        chunk_limit=chunk_limit,
        threshold=threshold,
        metadata=metadata,
    )
    for chunk in _pack_candidate_chunks(ready, chunk_limit):
        _apply_batch_chunk_result(chunk, config, predictions)
    return predictions
