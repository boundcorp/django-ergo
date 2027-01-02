"""Pure Tier-1 DecisionAssistant multi-label classifier for message tagging."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from dataclasses import field
from types import MappingProxyType
from typing import TYPE_CHECKING
from typing import Any

from django_ergo.decisions.assistant import DecisionAssistant
from django_ergo.decisions.assistant import arun_decision_call
from django_ergo.decisions.assistant import run_decision_call
from django_ergo.decisions.client import resolve_decisions_api_key
from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
from django_ergo.decisions.types import QUESTION_KEY_PATTERN
from django_ergo.decisions.types import BinaryAnswer
from django_ergo.decisions.types import BinaryQuestion
from django_ergo.decisions.types import DecisionResult
from django_ergo.decisions.types import DecisionTextInput
from django_ergo.decisions.types import is_finite_float

if TYPE_CHECKING:
    from collections.abc import Mapping
    from collections.abc import Sequence

    from django_ergo.conversation.tag_syntax import MessageTagCatalog

logger = logging.getLogger(__name__)

MAX_TAGS_PER_MESSAGE = 8
DEFAULT_MESSAGE_TAG_CONFIDENCE_THRESHOLD = 0.5
DEFAULT_MESSAGE_TAGGER_TIMEOUT_SECONDS = 5.0
MAX_CONTEXT_TURNS = 3
MAX_CONTEXT_TURN_CHARS = 400
MAX_TARGET_TEXT_CHARS = 3000

_PLACEHOLDER_QUESTION = BinaryQuestion(
    instructions="Does this message match the configured topic?",
)


@dataclass(frozen=True)
class MessageTagPrediction:
    """Typed multi-label prediction from ``MessageAutoTaggerDecision``."""

    tags: tuple[str, ...] = ()
    confidences: Mapping[str, float] = field(
        default_factory=lambda: MappingProxyType({})
    )
    used_fallback: bool = False
    fallback_reason: str = ""
    replayed: bool = False
    decision_result: DecisionResult | None = None


def _validate_threshold(threshold: float) -> float:
    if not is_finite_float(threshold) or not 0.0 <= threshold <= 1.0:
        msg = "confidence_threshold must be between 0.0 and 1.0"
        raise ValueError(msg)
    return float(threshold)


def _question_key_for_slug(slug: str, used: set[str]) -> str:
    if QUESTION_KEY_PATTERN.fullmatch(slug) and slug not in used:
        used.add(slug)
        return slug
    digest = hashlib.sha256(slug.encode("utf-8")).hexdigest()[:8]
    candidate = f"tag_{digest}"
    while candidate in used:
        digest = hashlib.sha256(f"{slug}:{candidate}".encode()).hexdigest()[:8]
        candidate = f"tag_{digest}"
    used.add(candidate)
    return candidate


def message_tag_question_map(
    catalog: MessageTagCatalog,
) -> tuple[dict[str, BinaryQuestion], dict[str, str]]:
    """Build one ``BinaryQuestion`` per catalog tag and map ``q_key -> slug``."""
    questions: dict[str, BinaryQuestion] = {}
    q_to_slug: dict[str, str] = {}
    used: set[str] = set()
    for tag in catalog:
        q_key = _question_key_for_slug(tag.slug, used)
        q_to_slug[q_key] = tag.slug
        questions[q_key] = BinaryQuestion(
            instructions=(
                f"Does the Target Message relate to '{tag.label}' ({tag.slug})? "
                f"Criteria: {tag.description}. "
                "Use Recent Context only to disambiguate short replies."
            ),
            true_description=f"Yes, matches '{tag.label}': {tag.description}",
            false_description=f"No, does not match '{tag.label}'.",
        )
    return questions, q_to_slug


def build_message_tag_questions(
    catalog: MessageTagCatalog,
) -> dict[str, BinaryQuestion]:
    """Build multi-label ``BinaryQuestion``s for every tag in ``catalog``."""
    questions, _ = message_tag_question_map(catalog)
    return questions


def format_message_tag_input(
    target_text: str,
    *,
    role: str = "user",
    recent_turns: Sequence[tuple[str, str]] = (),
) -> str:
    """Format recent 2-3 conversational turns plus target message for classification."""
    cleaned_target = " ".join(str(target_text or "").split())[:MAX_TARGET_TEXT_CHARS]
    if not cleaned_target:
        return ""
    role_label = str(role or "user").strip().upper()
    parts: list[str] = []
    context_lines: list[str] = []
    for turn_role, turn_text in list(recent_turns)[-MAX_CONTEXT_TURNS:]:
        cleaned = " ".join(str(turn_text or "").split())[:MAX_CONTEXT_TURN_CHARS]
        if cleaned:
            context_lines.append(f"{str(turn_role or 'user').upper()}: {cleaned}")
    if context_lines:
        parts.append("Recent context:\n" + "\n".join(context_lines))
    parts.append(f"Target message ({role_label}):\n{cleaned_target}")
    return "\n\n".join(parts)


class MessageAutoTaggerDecision(DecisionAssistant):
    """Fail-safe Tier-1 Decisions classifier for YAML-defined message tags."""

    kind = "message_auto_tagger"
    questions = {"_default": _PLACEHOLDER_QUESTION}
    model = DEFAULT_DECISIONS_MODEL
    timeout_seconds = DEFAULT_MESSAGE_TAGGER_TIMEOUT_SECONDS


def _fallback_prediction(
    reason: str, *, result: DecisionResult | None = None
) -> MessageTagPrediction:
    return MessageTagPrediction(
        tags=(),
        used_fallback=True,
        fallback_reason=reason,
        replayed=bool(result.replayed) if result is not None else False,
        decision_result=result,
    )


def _has_credentials(
    *,
    client: Any = None,
    assistant: MessageAutoTaggerDecision | None = None,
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
    assistant: MessageAutoTaggerDecision | None,
    *,
    client: Any = None,
    **spec_options: Any,
) -> MessageAutoTaggerDecision:
    if assistant is not None:
        return assistant
    options = {k: v for k, v in spec_options.items() if v is not None}
    return MessageAutoTaggerDecision(client=client, **options)


def _interpret_answers(
    result: DecisionResult,
    q_to_slug: Mapping[str, str],
    *,
    threshold: float,
    max_tags: int,
) -> MessageTagPrediction:
    matched: list[tuple[float, str]] = []
    confidences: dict[str, float] = {}
    for q_key, slug in q_to_slug.items():
        answer = result.get(q_key)
        if not isinstance(answer, BinaryAnswer) or not is_finite_float(answer.noul):
            continue
        score = float(answer.noul)
        confidences[slug] = score
        if score >= threshold:
            matched.append((score, slug))
    matched.sort(key=lambda item: (-item[0], item[1]))
    capped = tuple(slug for _, slug in matched[: max(0, max_tags)])
    return MessageTagPrediction(
        tags=capped,
        confidences=MappingProxyType(confidences),
        used_fallback=False,
        fallback_reason="",
        replayed=result.replayed,
        decision_result=result,
    )


def classify_message_tags(  # noqa: PLR0913
    text: str,
    *,
    catalog: MessageTagCatalog,
    role: str = "user",
    recent_turns: Sequence[tuple[str, str]] = (),
    assistant: MessageAutoTaggerDecision | None = None,
    client: Any = None,
    user: Any = None,
    confidence_threshold: float = DEFAULT_MESSAGE_TAG_CONFIDENCE_THRESHOLD,
    max_tags: int = MAX_TAGS_PER_MESSAGE,
    persist: bool | None = None,
    replay_cache: Any = None,
    timeout_seconds: float | None = None,
    credential_resolver: Any = None,
    model: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> MessageTagPrediction:
    """Synchronously classify one conversational message into closed-catalog tags."""
    threshold = _validate_threshold(confidence_threshold)
    if not catalog:
        return _fallback_prediction("empty_catalog")
    formatted = format_message_tag_input(text, role=role, recent_turns=recent_turns)
    if not formatted:
        return _fallback_prediction("empty")
    questions, q_to_slug = message_tag_question_map(catalog)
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
            [DecisionTextInput(formatted)],
            user=user,
            client=active_client,
            metadata=metadata,
        )
    except Exception:  # noqa: BLE001 - fail-safe auto-tagger never breaks callers
        logger.warning("Message auto-tagger failed; skipping tags", exc_info=True)
        return _fallback_prediction("exception")
    if not result.ok:
        reason = (
            result.error_code.value
            if result.error_code is not None
            else "provider_error"
        )
        return _fallback_prediction(reason, result=result)
    return _interpret_answers(result, q_to_slug, threshold=threshold, max_tags=max_tags)


async def aclassify_message_tags(  # noqa: PLR0913
    text: str,
    *,
    catalog: MessageTagCatalog,
    role: str = "user",
    recent_turns: Sequence[tuple[str, str]] = (),
    assistant: MessageAutoTaggerDecision | None = None,
    client: Any = None,
    user: Any = None,
    confidence_threshold: float = DEFAULT_MESSAGE_TAG_CONFIDENCE_THRESHOLD,
    max_tags: int = MAX_TAGS_PER_MESSAGE,
    persist: bool | None = None,
    replay_cache: Any = None,
    timeout_seconds: float | None = None,
    credential_resolver: Any = None,
    model: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> MessageTagPrediction:
    """Asynchronously classify one conversational message into closed-catalog tags."""
    threshold = _validate_threshold(confidence_threshold)
    if not catalog:
        return _fallback_prediction("empty_catalog")
    formatted = format_message_tag_input(text, role=role, recent_turns=recent_turns)
    if not formatted:
        return _fallback_prediction("empty")
    questions, q_to_slug = message_tag_question_map(catalog)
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
            [DecisionTextInput(formatted)],
            user=user,
            client=active_client,
            metadata=metadata,
        )
    except Exception:  # noqa: BLE001 - fail-safe auto-tagger never breaks callers
        logger.warning("Message auto-tagger failed; skipping tags", exc_info=True)
        return _fallback_prediction("exception")
    if not result.ok:
        reason = (
            result.error_code.value
            if result.error_code is not None
            else "provider_error"
        )
        return _fallback_prediction(reason, result=result)
    return _interpret_answers(result, q_to_slug, threshold=threshold, max_tags=max_tags)
