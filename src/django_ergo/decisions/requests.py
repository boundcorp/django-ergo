"""Deterministic request identity, conservative admission bounds and replay payloads."""

from __future__ import annotations

import base64
import hashlib
import json
from decimal import Decimal
from typing import TYPE_CHECKING

from django_ergo.decisions.client import estimate_decision_cost
from django_ergo.decisions.constants import AUDIO_TOKEN_UPPER_BOUND
from django_ergo.decisions.constants import IMAGE_TOKEN_UPPER_BOUND
from django_ergo.decisions.constants import TEXT_TOKEN_UPPER_BOUND
from django_ergo.decisions.constants import VIDEO_TOKEN_UPPER_BOUND
from django_ergo.decisions.types import BinaryAnswer
from django_ergo.decisions.types import ChoiceAnswer
from django_ergo.decisions.types import DecisionResult
from django_ergo.decisions.types import ScoreAnswer
from django_ergo.decisions.types import compute_rubric_hash
from django_ergo.decisions.types import serialize_decision_input
from django_ergo.decisions.types import validate_and_serialize_questions

if TYPE_CHECKING:
    from collections.abc import Mapping

    from django_ergo.decisions.types import DecisionInput
    from django_ergo.decisions.types import DecisionQuestion


def compute_request_fingerprint(
    input_data: DecisionInput,
    questions: Mapping[str, DecisionQuestion],
    *,
    model: str = "gemini-decision-2",
) -> str:
    """Hash content, raw media bytes and stable URI attributes, excluding credentials."""
    blocks = serialize_decision_input(input_data)
    normalized = []
    for block in blocks:
        item = dict(block)
        if "data" in item:
            item["sha256"] = hashlib.sha256(
                base64.b64decode(item.pop("data"))
            ).hexdigest()
        normalized.append(item)
    payload = {
        "model": model,
        "rubric_hash": compute_rubric_hash(questions, model=model),
        "questions": validate_and_serialize_questions(questions, enforce_limit=False),
        "inputs": normalized,
    }
    return hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def estimate_worst_case_input_tokens(
    input_data: DecisionInput,
    questions: Mapping[str, DecisionQuestion],
    *,
    model: str = "gemini-decision-2",
) -> int:
    """One UTF-8/JSON byte per text token plus overhead; conservative media floors.

    Raw media also reserves eight tokens per byte, so payload size can never
    lower a modality's minimum. URI media uses the modality maximum.
    """
    blocks = serialize_decision_input(input_data)
    floors = {
        "image": IMAGE_TOKEN_UPPER_BOUND,
        "video": VIDEO_TOKEN_UPPER_BOUND,
        "audio": AUDIO_TOKEN_UPPER_BOUND,
    }
    tokens = TEXT_TOKEN_UPPER_BOUND
    for block in blocks:
        if block["type"] in floors:
            tokens += max(
                floors[block["type"]], len(base64.b64decode(block.get("data", ""))) * 8
            )
    # Count the entire serialized wire body, including base64, escapes and keys.
    # This deliberately overcounts binary payloads instead of trusting a tokenizer heuristic.
    body = {
        "model": model,
        "input": blocks,
        "questions": validate_and_serialize_questions(questions, enforce_limit=False),
    }
    return tokens + len(json.dumps(body, ensure_ascii=True).encode("utf-8"))


def estimate_worst_case_cost_usd(
    input_data: DecisionInput,
    questions: Mapping[str, DecisionQuestion],
    *,
    model: str = "gemini-decision-2",
    max_output_tokens: int = 1024,
) -> Decimal:
    if model.startswith("accounts/fireworks/"):
        from django_ergo.pricing import exact_price

        price = exact_price("fireworks", model)
        if price is None:
            msg = f"No Fireworks tariff for {model!r}"
            raise ValueError(msg)
        return price.worst_case(
            4 * estimate_worst_case_input_tokens(input_data, questions, model=model)
            + 4096,
            max_output_tokens,
            cache_write=False,
        )
    cost = estimate_decision_cost(
        model, estimate_worst_case_input_tokens(input_data, questions, model=model)
    )
    if cost is None:
        msg = f"No Decisions input tariff for {model!r}"
        raise ValueError(msg)
    return cost


def response_payload(result: DecisionResult) -> dict:
    return {
        "answers": result.answers_to_json(),
        "model": result.model,
        "rubric_hash": result.rubric_hash,
        "input_tokens": result.input_tokens,
        "input_tokens_by_modality": dict(result.input_tokens_by_modality),
        "output_tokens": result.output_tokens,
        "http_status": result.http_status,
    }


def replay_result(payload: dict, fingerprint: str) -> DecisionResult:
    classes = {"noul": BinaryAnswer, "choice": ChoiceAnswer, "score": ScoreAnswer}
    answers = {
        key: classes[value["type"]](**value)
        for key, value in payload["answers"].items()
    }
    return DecisionResult(
        ok=True,
        model=payload["model"],
        rubric_hash=payload["rubric_hash"],
        answers=answers,
        input_tokens=0,
        input_tokens_by_modality={},
        output_tokens=0,
        cost_usd=Decimal(0),
        estimated_cost_usd=Decimal(0),
        reserved_usd=Decimal(0),
        replayed=True,
        request_fingerprint=fingerprint,
        http_status=payload.get("http_status"),
    )
