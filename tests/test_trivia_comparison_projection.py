import pytest

from app.games.trivia_similarity import FactIdentity, check_fact_pair, compare_facts


def identity(parts: tuple[str, str, str]) -> FactIdentity:
    return FactIdentity.create(subject=parts[0], relation=parts[1], answer=parts[2])


@pytest.mark.parametrize(
    ("left", "right", "questions", "method", "score"),
    [
        (("Ёж", "вес", "240 г"), ("еж", "вес", "240 г"), ("", ""), "identity_hash", 1.0),
        (
            ("aa bb", "relation 1", "cc dd"),
            ("aa aa bb", "relation 2", "dd cc"),
            ("same", "same"),
            "subject_answer",
            0.975,
        ),
        (("abcdefgh", "relation", "mango"), ("bacdefgh", "relation", "mango"), ("", ""), "typo_identity", 0.96),
        (("ёж 20", "полевой тест", "яркий"), ("еж 21", "полевой тест", "яркий"), ("", ""), "lexical", 0.79),
        (
            ("кот", "цвет", "петь"),
            ("кит", "род", "пить"),
            ("новый вопрос", "другое дело"),
            "lexical",
            0.4641304347826086,
        ),
        (("x", "r", "y"), ("a", "b", "c"), ("abc", "abc"), "lexical", 0.15),
        (("甲", "甲", "甲"), ("и", "и", "и"), ("😀", "😀"), "lexical", 0.0),
    ],
)
async def test_public_scores_and_publication_evidence(left, right, questions, method, score):
    a, b = identity(left), identity(right)
    kwargs = {"first_question": questions[0], "second_question": questions[1]}
    full = await compare_facts(a, b, **kwargs)
    assert (full.method, full.score) == (method, score)
    assert full.is_duplicate == (method != "lexical")
    assert await check_fact_pair(a, b, **kwargs) == (full if full.is_duplicate else None)


@pytest.mark.parametrize("judgement", [True, False])
async def test_question_only_ambiguity_preserves_semantic_verdict_and_arguments(judgement):
    a = identity(("x", "r", "y"))
    b = identity(("a", "b", "c"))
    calls = []

    async def judge(left, right):
        calls.append((left, right))
        return judgement, 0.81, "проверено"

    for check in (check_fact_pair, compare_facts):
        match = await check(a, b, first_question="маяк?", second_question="маяк!", semantic_judge=judge)
        assert match is not None
        assert (match.is_duplicate, match.method, match.score, match.reason) == (
            judgement,
            "semantic_judge",
            0.81,
            "проверено",
        )
    assert calls == [(a.canonical_claim, b.canonical_claim)] * 2


async def test_publication_reports_first_conflict_and_stops_before_later_hash_match():
    from app.games.daily_trivia_authoring import BankFact, DuplicateQuestionError, validate_authored_day
    from app.games.trivia_similarity import SimilarityMatch
    from app.repos.daily_trivia import TriviaQuestion

    candidate = identity(("x", "r", "y"))
    questions = [
        TriviaQuestion(n, "тема", "Где маяк?", ["один", "два", "три", "четыре"], 0, "", candidate) for n in range(8)
    ]
    bank = [BankFact(identity(parts), "Где маяк?") for parts in [("a", "b", "c"), ("д", "г", "ж")]]
    bank.append(BankFact(candidate, "Та же запись"))
    calls = []

    async def judge(left, right):
        calls.append((left, right))
        return len(calls) == 2, 0.73, "тот же факт"

    with pytest.raises(DuplicateQuestionError) as exc:
        await validate_authored_day(questions[:5], questions[5:], historical_facts=bank, semantic_judge=judge)
    conflict = exc.value.conflict
    assert conflict.candidate is questions[0]
    assert conflict.existing is bank[1]
    assert conflict.match == SimilarityMatch(True, 0.73, "semantic_judge", "тот же факт")
    assert calls == [(candidate.canonical_claim, prior.identity.canonical_claim) for prior in bank[:2]]


def test_bounded_distance_matches_exact_including_transpositions_on_band_edges():
    from itertools import product

    from app.games.trivia_similarity import _damerau_levenshtein

    words = ["".join(chars) for n in range(5) for chars in product("ab", repeat=n)]
    for a, b in product(words, repeat=2):
        exact = _damerau_levenshtein(a, b)
        for limit in range(3):
            assert _damerau_levenshtein(a, b, limit=limit) == min(exact, limit + 1)


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("ab", "ba", 1),
        ("ca", "abc", 3),
        ("котик а" * 20, "коитк а" + "котик а" * 19, 1),
        ("аб" * 80 + "де", "аб" * 80 + "ед", 1),
        ("б" * 180, "а" * 180, 3),
    ],
)
def test_bounded_distance_returns_exact_through_two_edits_else_three(a, b, expected):
    from app.games.trivia_similarity import _damerau_levenshtein

    assert _damerau_levenshtein(a, b, limit=2) == expected
