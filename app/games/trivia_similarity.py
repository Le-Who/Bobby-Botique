"""Similarity primitives for Daily Trivia fact identities.

The pipeline follows the Crocodile judge's rule: character metrics are useful
for normalization and typo-level comparisons, but semantic decisions belong to
a semantic judge.  Callers may additionally supply embeddings for a fast
semantic shortlist.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from difflib import SequenceMatcher

SemanticJudge = Callable[[str, str], Awaitable[tuple[bool, float, str]]]

_EN_TO_RU_HOMOGLYPHS = {
    "a": "а",
    "c": "с",
    "e": "е",
    "o": "о",
    "p": "р",
    "x": "х",
    "y": "у",
    "k": "к",
    "m": "м",
    "t": "т",
    "h": "н",
    "b": "в",
}
_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)


def normalize_fact_text(value: str) -> str:
    """Normalize fact text using the same typo-safe ideas as Crocodile."""
    text = unicodedata.normalize("NFKC", value or "").casefold().replace("ё", "е")
    has_cyrillic = any("а" <= char <= "я" for char in text)
    if has_cyrillic:
        text = "".join(_EN_TO_RU_HOMOGLYPHS.get(char, char) for char in text)
    return " ".join(_WORD_RE.sub(" ", text).split())


def _same_tokens(left: str, right: str) -> bool:
    return bool(left and right) and (left == right or set(left.split()) == set(right.split()))


def _text_similarity(left_norm: str, right_norm: str) -> float:
    if not left_norm or not right_norm:
        return 0.0
    if left_norm == right_norm:
        return 1.0
    left_tokens = set(left_norm.split())
    right_tokens = set(right_norm.split())
    token_score = len(left_tokens & right_tokens) / max(1, len(left_tokens | right_tokens))
    return 1.0 if token_score == 1.0 else max(token_score, SequenceMatcher(None, left_norm, right_norm).ratio())


def _damerau_levenshtein(left: str, right: str, *, limit: int | None = None) -> int:
    """Return the restricted edit distance, or limit + 1 for a distance beyond the cutoff."""
    rows, columns = len(left), len(right)
    radius = max(rows, columns) if limit is None else limit
    over = radius + 1
    if abs(rows - columns) > radius:
        return over
    if columns == 0:
        return rows
    if rows == 0:
        return columns

    previous_previous = [0] * (columns + 1)
    previous = list(range(columns + 1))
    current = [0] * (columns + 1)

    for row in range(1, rows + 1):
        start = max(1, row - radius)
        end = min(columns, row + radius)
        current[start - 1] = row if start == 1 else over
        if end < columns:
            current[end + 1] = over
        left_char = left[row - 1]
        left_previous_char = left[row - 2] if row > 1 else None
        for column in range(start, end + 1):
            right_char = right[column - 1]
            cost = 0 if left_char == right_char else 1
            current[column] = min(
                previous[column] + 1,
                current[column - 1] + 1,
                previous[column - 1] + cost,
            )
            if row > 1 and column > 1 and left_char == right[column - 2] and left_previous_char == right_char:
                current[column] = min(
                    current[column],
                    previous_previous[column - 2] + cost,
                )

        if limit is not None and min(current[start - 1 : end + 1]) > radius:
            return over
        previous_previous, previous, current = previous, current, previous_previous

    return min(previous[columns], over)


def _allowed_edits(length: int) -> int:
    if length <= 4:
        return 0
    if length <= 7:
        return 1
    return 2


def _is_typo_equivalent(left_norm: str, right_norm: str) -> bool:
    if not left_norm or not right_norm:
        return False
    if left_norm == right_norm:
        return True
    limit = _allowed_edits(max(len(left_norm), len(right_norm)))
    if not limit or abs(len(left_norm) - len(right_norm)) > limit:
        return False
    if re.findall(r"\d+", left_norm) != re.findall(r"\d+", right_norm):
        return False
    return _damerau_levenshtein(left_norm, right_norm, limit=limit) <= limit


@dataclass(frozen=True)
class FactIdentity:
    subject: str
    relation: str
    answer: str
    identity_hash: str

    @classmethod
    def create(cls, *, subject: str, relation: str, answer: str) -> FactIdentity:
        normalized_subject = normalize_fact_text(subject)
        normalized_relation = normalize_fact_text(relation)
        normalized_answer = normalize_fact_text(answer)
        payload = "\x1f".join((normalized_subject, normalized_relation, normalized_answer))
        return cls(
            subject=normalized_subject,
            relation=normalized_relation,
            answer=normalized_answer,
            identity_hash=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        )

    @property
    def canonical_claim(self) -> str:
        return f"{self.subject} — {self.relation}: {self.answer}"


@dataclass(frozen=True)
class SimilarityMatch:
    is_duplicate: bool
    score: float
    method: str
    reason: str = ""


async def compare_facts(
    first: FactIdentity,
    second: FactIdentity,
    *,
    first_question: str = "",
    second_question: str = "",
    semantic_judge: SemanticJudge | None = None,
) -> SimilarityMatch:
    """Compare two identities, including the exact lexical score for distinct facts."""
    result = await check_fact_pair(
        first,
        second,
        first_question=first_question,
        second_question=second_question,
        semantic_judge=semantic_judge,
        score_distinct=True,
    )
    assert result is not None
    return result


async def check_fact_pair(
    first: FactIdentity,
    second: FactIdentity,
    *,
    first_question: str = "",
    second_question: str = "",
    semantic_judge: SemanticJudge | None = None,
    score_distinct: bool = False,
) -> SimilarityMatch | None:
    """Run identical duplicate gates; publication does not need scores for discarded misses."""
    if first.identity_hash == second.identity_hash:
        return SimilarityMatch(True, 1.0, "identity_hash", "Совпадает canonical identity")

    subject = normalize_fact_text(first.subject), normalize_fact_text(second.subject)
    answer = normalize_fact_text(first.answer), normalize_fact_text(second.answer)
    relation = normalize_fact_text(first.relation), normalize_fact_text(second.relation)

    def question_score():
        return _text_similarity(normalize_fact_text(first_question), normalize_fact_text(second_question))

    if _same_tokens(*subject) and _same_tokens(*answer):
        score = max(0.95, (1.0 + _text_similarity(*relation) + 1.0 + question_score()) / 4)
        return SimilarityMatch(True, score, "subject_answer", "Совпадают предмет и canonical answer")

    if _is_typo_equivalent(*subject) and _is_typo_equivalent(*relation) and _is_typo_equivalent(*answer):
        return SimilarityMatch(True, 0.96, "typo_identity", "Идентичность отличается только опечатками")

    if not score_distinct and semantic_judge is None:
        return None
    subject_score = _text_similarity(*subject)
    answer_score = _text_similarity(*answer)
    ambiguous = subject_score >= 0.60 or answer_score >= 0.60
    q_score = None if ambiguous and semantic_judge is not None else question_score()
    if semantic_judge is not None and (ambiguous or (q_score is not None and q_score >= 0.70)):
        duplicate, confidence, reason = await semantic_judge(first.canonical_claim, second.canonical_claim)
        return SimilarityMatch(duplicate, confidence, "semantic_judge", reason)

    if not score_distinct:
        return None
    assert q_score is not None
    score = 0.30 * subject_score + 0.30 * answer_score + 0.25 * _text_similarity(*relation) + 0.15 * q_score
    return SimilarityMatch(False, score, "lexical", "Недостаточно признаков одного факта")
