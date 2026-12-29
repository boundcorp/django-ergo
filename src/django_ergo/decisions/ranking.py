"""Multimodal round-robin pairwise, rubric-score and choice ranking."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from typing import TYPE_CHECKING

from django_ergo.assistants.assistant import _run_coro_sync
from django_ergo.decisions.assistant import DecisionAssistant
from django_ergo.decisions.assistant import arun_decision_call
from django_ergo.decisions.types import BinaryAnswer
from django_ergo.decisions.types import BinaryQuestion
from django_ergo.decisions.types import ChoiceAnswer
from django_ergo.decisions.types import ChoiceQuestion
from django_ergo.decisions.types import DecisionInput
from django_ergo.decisions.types import DecisionResult
from django_ergo.decisions.types import DecisionTextInput
from django_ergo.decisions.types import ScoreAnswer
from django_ergo.decisions.types import ScoreQuestion
from django_ergo.decisions.types import is_finite_float
from django_ergo.decisions.types import serialize_decision_input

if TYPE_CHECKING:
    from collections.abc import Sequence
    from decimal import Decimal


_TIE_PROBABILITY = 0.5


@dataclass(frozen=True)
class Candidate:
    id: str
    input_data: DecisionInput
    label: str = ""

    def __post_init__(self):
        if not isinstance(self.id, str) or not self.id.strip():
            msg = "Candidate.id must be a non-empty string"
            raise ValueError(msg)
        serialize_decision_input(self.input_data)


@dataclass(frozen=True)
class RankedCandidate:
    candidate: Candidate
    score: float
    wins: int = 0
    ties: int = 0
    margin: float = 0.0
    mean_confidence: float = 0.0
    original_index: int = 0

    @property
    def id(self):
        return self.candidate.id


@dataclass(frozen=True)
class RankingResult:
    ok: bool
    ranked: tuple[RankedCandidate, ...]
    decision: DecisionResult
    method: str

    @property
    def cost_usd(self) -> Decimal | None:
        return self.decision.cost_usd

    @property
    def error_message(self) -> str:
        return self.decision.error_message

    @property
    def candidates(self):
        return self.ranked


def _ranking_request(candidates, rubric, method, criteria):
    blocks = []
    for i, candidate in enumerate(candidates):
        blocks.append(
            DecisionTextInput(f"Candidate c{i} (id={candidate.id}): {candidate.label}")
        )
        blocks.extend(
            [DecisionTextInput(candidate.input_data)]
            if isinstance(candidate.input_data, str)
            else candidate.input_data
        )
    if method == "pairwise":
        questions = {
            f"pair_{i}_{j}": BinaryQuestion(
                f"{rubric}\nIs candidate c{i} better than candidate c{j}? Compare only these two candidates."
            )
            for i, j in combinations(range(len(candidates)), 2)
        }
    elif method == "score":
        questions = {
            f"candidate_{i}": ScoreQuestion(
                f"{rubric}\nScore candidate c{i} only.", criteria
            )
            for i in range(len(candidates))
        }
    else:
        questions = {
            "choice": ChoiceQuestion(
                rubric,
                {
                    f"c{i}": f"Candidate c{i}: {c.label or c.id}"
                    for i, c in enumerate(candidates)
                },
            )
        }
    return blocks, questions


def _aggregate(candidates, decision, method, threshold):  # noqa: C901, PLR0912
    if not decision.ok:
        return ()
    stats = [
        {"score": 0.0, "wins": 0, "ties": 0, "margin": 0.0, "confidence": []}
        for _ in candidates
    ]
    if decision.ok and method == "pairwise":
        for i, j in combinations(range(len(candidates)), 2):
            answer = decision[f"pair_{i}_{j}"]
            if not isinstance(answer, BinaryAnswer):
                msg = "Pairwise ranking requires BinaryAnswer responses"
                raise TypeError(msg)
            confidence = (
                answer.confidence
                if answer.confidence is not None
                else max(answer.noul, 1 - answer.noul)
            )
            for k in (i, j):
                stats[k]["confidence"].append(confidence)
            if confidence < threshold or answer.noul == _TIE_PROBABILITY:
                for k in (i, j):
                    stats[k]["ties"] += 1
                    stats[k]["score"] += 0.5
            else:
                winner = i if answer.noul > _TIE_PROBABILITY else j
                stats[winner]["wins"] += 1
                stats[winner]["score"] += 1
                margin = 2 * answer.noul - 1
                stats[i]["margin"] += margin
                stats[j]["margin"] -= margin
    elif decision.ok and method == "score":
        for i, stat in enumerate(stats):
            answer = decision[f"candidate_{i}"]
            if not isinstance(answer, ScoreAnswer):
                msg = "Score ranking requires ScoreAnswer responses"
                raise TypeError(msg)
            confidence = (
                answer.confidence
                if answer.confidence is not None
                else max(answer.probabilities.values(), default=0.0)
            )
            stat["confidence"].append(confidence)
            stat["score"] = answer.normalized_score if confidence >= threshold else 0.0
    elif decision.ok:
        answer = decision["choice"]
        if not isinstance(answer, ChoiceAnswer):
            msg = "Choice ranking requires ChoiceAnswer responses"
            raise TypeError(msg)
        confidence = (
            answer.confidence
            if answer.confidence is not None
            else max(answer.probabilities.values(), default=0.0)
        )
        for i, stat in enumerate(stats):
            stat["confidence"].append(confidence)
            stat["score"] = (
                answer.probabilities.get(f"c{i}", 0.0)
                if confidence >= threshold
                else 0.0
            )
    ranked = [
        RankedCandidate(
            candidate,
            stat["score"],
            stat["wins"],
            stat["ties"],
            stat["margin"],
            sum(stat["confidence"]) / len(stat["confidence"])
            if stat["confidence"]
            else 0.0,
            i,
        )
        for i, (candidate, stat) in enumerate(zip(candidates, stats, strict=True))
    ]
    return tuple(
        sorted(
            ranked,
            key=lambda r: (
                -r.score,
                -r.wins,
                -r.margin,
                -r.mean_confidence,
                r.id,
                r.original_index,
            ),
        )
    )


async def arank_candidates(  # noqa: PLR0913
    candidates: Sequence[Candidate],
    rubric: str,
    *,
    assistant: DecisionAssistant | None = None,
    method: str = "pairwise",
    confidence_threshold: float | None = None,
    criteria: Sequence[str] = ("poor", "fair", "good", "very good", "excellent"),
    **kwargs,
) -> RankingResult:
    """Rank all pairs, score each candidate, or rank a joint choice distribution.

    Ties resolve by aggregate score, wins, margin, mean confidence, ID and input
    index. Low-confidence judgments contribute ties (pairwise) or zero scores.
    """
    candidates = tuple(candidates)
    if len(candidates) < 2 or any(not isinstance(c, Candidate) for c in candidates):  # noqa: PLR2004
        msg = "Ranking requires at least two Candidate objects"
        raise ValueError(msg)
    if len({c.id for c in candidates}) != len(candidates):
        msg = "Candidate IDs must be unique"
        raise ValueError(msg)
    if not isinstance(rubric, str) or not rubric.strip():
        msg = "Ranking rubric must be non-empty"
        raise ValueError(msg)
    if confidence_threshold is not None and (
        not is_finite_float(confidence_threshold) or not 0 <= confidence_threshold <= 1
    ):
        msg = "confidence_threshold must be between 0 and 1"
        raise ValueError(msg)
    method = {
        "round_robin": "pairwise",
        "all_pairs": "pairwise",
        "multi_candidate": "score",
        "multi": "score",
    }.get(method, method)
    if method not in {"pairwise", "score", "choice"}:
        msg = "Ranking method must be pairwise, score, or choice"
        raise ValueError(msg)
    if confidence_threshold is None:
        confidence_threshold = 0.5 if method == "pairwise" else 0.0
    blocks, questions = _ranking_request(candidates, rubric, method, criteria)
    runner = assistant or DecisionAssistant(
        kind="candidate_ranking", questions=questions
    )
    spec = runner.build_spec(questions=questions)
    client = kwargs.pop("client", None)
    decision = await arun_decision_call(
        spec,
        blocks,
        client=runner.decision_client if client is None else client,
        **kwargs,
    )
    return RankingResult(
        decision.ok,
        _aggregate(candidates, decision, method, confidence_threshold),
        decision,
        method,
    )


def rank_candidates(candidates, rubric, **kwargs) -> RankingResult:
    return _run_coro_sync(
        arank_candidates, candidates, rubric, _sync_dispatch=True, **kwargs
    )


rank_candidates_sync = rank_candidates
