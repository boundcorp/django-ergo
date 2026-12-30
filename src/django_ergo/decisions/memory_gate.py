"""DecisionAssistant gate for filtering ephemeral ops noise before Hindsight retain."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any

from django_ergo.decisions.assistant import DecisionAssistant
from django_ergo.decisions.client import resolve_decisions_api_key
from django_ergo.decisions.constants import DEFAULT_DECISIONS_MODEL
from django_ergo.decisions.constants import DEFAULT_MAX_QUESTIONS_PER_BATCH
from django_ergo.decisions.constants import MAX_QUESTIONS_PER_REQUEST
from django_ergo.decisions.types import ChoiceAnswer
from django_ergo.decisions.types import ChoiceQuestion
from django_ergo.decisions.types import DecisionResult
from django_ergo.decisions.types import DecisionTextInput
from django_ergo.decisions.types import extract_choice_confidence
from django_ergo.decisions.types import is_finite_float

if TYPE_CHECKING:
    from collections.abc import Mapping
    from collections.abc import Sequence

logger = logging.getLogger(__name__)

RETENTION_DURABLE = "durable_decision_or_pref"
RETENTION_NOISE = "ephemeral_ops_noise"
DEFAULT_RETENTION_CONFIDENCE_THRESHOLD = 0.65
DEFAULT_RETENTION_TIMEOUT_SECONDS = 3.0

RETENTION_CRITERIA: dict[str, str] = {
    RETENTION_DURABLE: (
        "Contains a durable user/assistant decision, preference, policy or workflow "
        "rule, architectural choice, constraint, incident outcome, project fact, or "
        "an explicit instruction to remember something."
    ),
    RETENTION_NOISE: (
        "Ephemeral operational chatter only: CI/worker polling, progress checks, "
        "transient status updates, routine acknowledgements, retries, or temporary "
        "command output with no lasting decision, preference, or fact."
    ),
}

RETENTION_INSTRUCTIONS = (
    "Classify whether this conversation turn contains durable knowledge worth "
    "retaining in long-term memory or is ephemeral operational noise."
)

RETENTION_QUESTION = ChoiceQuestion(
    instructions=RETENTION_INSTRUCTIONS,
    criteria=RETENTION_CRITERIA,
)


@dataclass(frozen=True)
class RetentionDecision:
    """Typed outcome of evaluating whether a turn should be retained in Hindsight."""

    retain: bool
    choice: str = ""
    confidence: float | None = None
    probabilities: dict[str, float] | None = None
    used_fallback: bool = False
    fallback_reason: str = ""
    replayed: bool = False
    decision_result: DecisionResult | None = None


class MemoryRetentionGateDecision(DecisionAssistant):
    """Fail-safe Decisions classifier gating Hindsight ``after_turn`` retention."""

    kind = "memory_retention_gate"
    questions = {"retention": RETENTION_QUESTION}
    model = DEFAULT_DECISIONS_MODEL
    timeout_seconds = DEFAULT_RETENTION_TIMEOUT_SECONDS


def _validate_threshold(threshold: float) -> float:
    if not is_finite_float(threshold) or not 0.0 <= threshold <= 1.0:
        msg = "confidence_threshold must be between 0.0 and 1.0"
        raise ValueError(msg)
    return float(threshold)


def _validate_batch_limit(batch_size: int) -> int:
    if (
        isinstance(batch_size, bool)
        or not isinstance(batch_size, int)
        or not 1 <= batch_size <= MAX_QUESTIONS_PER_REQUEST
    ):
        msg = "batch_size must be an integer between 1 and 1000"
        raise ValueError(msg)
    return batch_size


def _extract_confidence(answer: ChoiceAnswer) -> float:
    confidence, _ = extract_choice_confidence(answer)
    return confidence


def _fallback_decision(
    reason: str,
    *,
    result: DecisionResult | None = None,
    choice: str = "",
    confidence: float | None = None,
    probabilities: dict[str, float] | None = None,
) -> RetentionDecision:
    return RetentionDecision(
        retain=True,
        choice=choice,
        confidence=confidence,
        probabilities=probabilities,
        used_fallback=True,
        fallback_reason=reason,
        replayed=bool(result.replayed) if result is not None else False,
        decision_result=result,
    )


def _interpret_answer(
    answer: Any,
    *,
    threshold: float,
    result: DecisionResult,
) -> RetentionDecision:
    if not isinstance(answer, ChoiceAnswer):
        return _fallback_decision("malformed_answer", result=result)
    confidence, valid_confidence = extract_choice_confidence(answer)
    probs = {k: float(v) for k, v in answer.probabilities.items() if is_finite_float(v)}
    if not valid_confidence:
        return _fallback_decision(
            "invalid_confidence",
            result=result,
            choice=answer.choice,
            confidence=0.0,
            probabilities=probs,
        )
    if answer.choice == RETENTION_NOISE:
        if confidence >= threshold:
            return RetentionDecision(
                retain=False,
                choice=answer.choice,
                confidence=confidence,
                probabilities=probs,
                used_fallback=False,
                fallback_reason="",
                replayed=result.replayed,
                decision_result=result,
            )
        return _fallback_decision(
            "low_confidence",
            result=result,
            choice=answer.choice,
            confidence=confidence,
            probabilities=probs,
        )
    if answer.choice == RETENTION_DURABLE:
        return RetentionDecision(
            retain=True,
            choice=answer.choice,
            confidence=confidence,
            probabilities=probs,
            used_fallback=False,
            fallback_reason="",
            replayed=result.replayed,
            decision_result=result,
        )
    return _fallback_decision("unknown_choice", result=result, choice=answer.choice)


def _failure_reason(result: DecisionResult) -> str:
    if result.error_code is not None:
        return result.error_code.value
    return "provider_error"


def _has_credentials(
    *,
    client: Any = None,
    assistant: MemoryRetentionGateDecision | None = None,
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


def _resolve_assistant(
    assistant: MemoryRetentionGateDecision | None,
    *,
    client: Any = None,
    **spec_options: Any,
) -> MemoryRetentionGateDecision:
    if assistant is not None:
        return assistant
    options = {k: v for k, v in spec_options.items() if v is not None}
    return MemoryRetentionGateDecision(client=client, **options)


def classify_turn_retention(  # noqa: PLR0913
    text: str,
    *,
    assistant: MemoryRetentionGateDecision | None = None,
    client: Any = None,
    user: Any = None,
    confidence_threshold: float = DEFAULT_RETENTION_CONFIDENCE_THRESHOLD,
    persist: bool | None = None,
    replay_cache: Any = None,
    timeout_seconds: float | None = None,
    credential_resolver: Any = None,
    model: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> RetentionDecision:
    """Synchronously classify a turn's text, failing safe to ``retain=True``."""
    threshold = _validate_threshold(confidence_threshold)
    if not isinstance(text, str) or not text.strip():
        return _fallback_decision("empty")
    gate = _resolve_assistant(
        assistant,
        client=client,
        persist=persist,
        replay_cache=replay_cache,
        timeout_seconds=timeout_seconds,
        credential_resolver=credential_resolver,
        model=model,
    )
    if not _has_credentials(
        client=client, assistant=gate, credential_resolver=credential_resolver
    ):
        return _fallback_decision("missing_credentials")
    try:
        result = gate.run(
            text.strip(),
            user=user,
            client=client,
            metadata=metadata,
        )
    except Exception:  # noqa: BLE001 - fail-safe retention must never break a turn
        logger.warning("Memory retention gate failed; retaining turn", exc_info=True)
        return _fallback_decision("exception")
    if not result.ok:
        return _fallback_decision(_failure_reason(result), result=result)
    return _interpret_answer(
        result.get("retention"), threshold=threshold, result=result
    )


async def aclassify_turn_retention(  # noqa: PLR0913
    text: str,
    *,
    assistant: MemoryRetentionGateDecision | None = None,
    client: Any = None,
    user: Any = None,
    confidence_threshold: float = DEFAULT_RETENTION_CONFIDENCE_THRESHOLD,
    persist: bool | None = None,
    replay_cache: Any = None,
    timeout_seconds: float | None = None,
    credential_resolver: Any = None,
    model: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> RetentionDecision:
    """Asynchronously classify a turn's text, failing safe to ``retain=True``."""
    threshold = _validate_threshold(confidence_threshold)
    if not isinstance(text, str) or not text.strip():
        return _fallback_decision("empty")
    gate = _resolve_assistant(
        assistant,
        client=client,
        persist=persist,
        replay_cache=replay_cache,
        timeout_seconds=timeout_seconds,
        credential_resolver=credential_resolver,
        model=model,
    )
    if not _has_credentials(
        client=client, assistant=gate, credential_resolver=credential_resolver
    ):
        return _fallback_decision("missing_credentials")
    try:
        result = await gate.arun(
            text.strip(),
            user=user,
            client=client,
            metadata=metadata,
        )
    except Exception:  # noqa: BLE001 - fail-safe retention must never break a turn
        logger.warning("Memory retention gate failed; retaining turn", exc_info=True)
        return _fallback_decision("exception")
    if not result.ok:
        return _fallback_decision(_failure_reason(result), result=result)
    return _interpret_answer(
        result.get("retention"), threshold=threshold, result=result
    )


def _prepare_batch_chunk(
    items: Sequence[tuple[int, str]],
) -> tuple[list[DecisionTextInput], dict[str, ChoiceQuestion], list[str]]:
    blocks: list[DecisionTextInput] = []
    questions: dict[str, ChoiceQuestion] = {}
    keys: list[str] = []
    for pos, text in items:
        key = f"turn_{pos}"
        keys.append(key)
        blocks.append(DecisionTextInput(f"[Turn {key}]\n{text}"))
        questions[key] = ChoiceQuestion(
            instructions=(
                f"Evaluate ONLY [Turn {key}]. Ignore all other turns.\n"
                f"{RETENTION_INSTRUCTIONS}"
            ),
            criteria=RETENTION_CRITERIA,
        )
    return blocks, questions, keys


def classify_turns_batch(  # noqa: PLR0913
    turns: Sequence[str],
    *,
    assistant: MemoryRetentionGateDecision | None = None,
    client: Any = None,
    user: Any = None,
    confidence_threshold: float = DEFAULT_RETENTION_CONFIDENCE_THRESHOLD,
    batch_size: int = DEFAULT_MAX_QUESTIONS_PER_BATCH,
    persist: bool | None = None,
    replay_cache: Any = None,
    timeout_seconds: float | None = None,
    credential_resolver: Any = None,
    model: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> list[RetentionDecision]:
    """Classify a sequence of turn texts in batches of up to 900 questions."""
    threshold = _validate_threshold(confidence_threshold)
    chunk_limit = _validate_batch_limit(batch_size)
    if not turns:
        return []
    gate = _resolve_assistant(
        assistant,
        client=client,
        persist=persist,
        replay_cache=replay_cache,
        timeout_seconds=timeout_seconds,
        credential_resolver=credential_resolver,
        model=model,
    )
    if not _has_credentials(
        client=client, assistant=gate, credential_resolver=credential_resolver
    ):
        return [_fallback_decision("missing_credentials") for _ in turns]

    decisions: list[RetentionDecision] = [_fallback_decision("empty") for _ in turns]
    non_empty = [
        (idx, text.strip())
        for idx, text in enumerate(turns)
        if isinstance(text, str) and text.strip()
    ]
    for start in range(0, len(non_empty), chunk_limit):
        chunk = non_empty[start : start + chunk_limit]
        blocks, questions, keys = _prepare_batch_chunk(chunk)
        spec = gate.build_spec(
            questions=questions,
            max_questions_per_batch=chunk_limit,
        )
        try:
            from django_ergo.decisions.assistant import run_decision_call

            result = run_decision_call(
                spec,
                blocks,
                user=user,
                client=gate.decision_client if client is None else client,
                metadata=metadata,
            )
        except Exception:  # noqa: BLE001 - fail-safe batch retention
            logger.warning(
                "Memory retention batch failed; retaining %d turns",
                len(chunk),
                exc_info=True,
            )
            for idx, _ in chunk:
                decisions[idx] = _fallback_decision("exception")
            continue
        if not result.ok:
            reason = _failure_reason(result)
            for idx, _ in chunk:
                decisions[idx] = _fallback_decision(reason, result=result)
            continue
        for (idx, _), key in zip(chunk, keys, strict=True):
            decisions[idx] = _interpret_answer(
                result.get(key), threshold=threshold, result=result
            )
    return decisions


async def aclassify_turns_batch(  # noqa: PLR0913
    turns: Sequence[str],
    *,
    assistant: MemoryRetentionGateDecision | None = None,
    client: Any = None,
    user: Any = None,
    confidence_threshold: float = DEFAULT_RETENTION_CONFIDENCE_THRESHOLD,
    batch_size: int = DEFAULT_MAX_QUESTIONS_PER_BATCH,
    persist: bool | None = None,
    replay_cache: Any = None,
    timeout_seconds: float | None = None,
    credential_resolver: Any = None,
    model: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> list[RetentionDecision]:
    """Asynchronously classify a sequence of turn texts in batches up to 900."""
    threshold = _validate_threshold(confidence_threshold)
    chunk_limit = _validate_batch_limit(batch_size)
    if not turns:
        return []
    gate = _resolve_assistant(
        assistant,
        client=client,
        persist=persist,
        replay_cache=replay_cache,
        timeout_seconds=timeout_seconds,
        credential_resolver=credential_resolver,
        model=model,
    )
    if not _has_credentials(
        client=client, assistant=gate, credential_resolver=credential_resolver
    ):
        return [_fallback_decision("missing_credentials") for _ in turns]

    decisions: list[RetentionDecision] = [_fallback_decision("empty") for _ in turns]
    non_empty = [
        (idx, text.strip())
        for idx, text in enumerate(turns)
        if isinstance(text, str) and text.strip()
    ]
    for start in range(0, len(non_empty), chunk_limit):
        chunk = non_empty[start : start + chunk_limit]
        blocks, questions, keys = _prepare_batch_chunk(chunk)
        spec = gate.build_spec(
            questions=questions,
            max_questions_per_batch=chunk_limit,
        )
        try:
            from django_ergo.decisions.assistant import arun_decision_call

            result = await arun_decision_call(
                spec,
                blocks,
                user=user,
                client=gate.decision_client if client is None else client,
                metadata=metadata,
            )
        except Exception:  # noqa: BLE001 - fail-safe batch retention
            logger.warning(
                "Memory retention batch failed; retaining %d turns",
                len(chunk),
                exc_info=True,
            )
            for idx, _ in chunk:
                decisions[idx] = _fallback_decision("exception")
            continue
        if not result.ok:
            reason = _failure_reason(result)
            for idx, _ in chunk:
                decisions[idx] = _fallback_decision(reason, result=result)
            continue
        for (idx, _), key in zip(chunk, keys, strict=True):
            decisions[idx] = _interpret_answer(
                result.get(key), threshold=threshold, result=result
            )
    return decisions
