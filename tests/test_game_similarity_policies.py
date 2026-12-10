from unittest.mock import AsyncMock

import pytest

from app.games import judge, judgement_cache
from app.games.trivia_similarity import FactIdentity, compare_facts


@pytest.mark.parametrize(
    ("target", "guess", "croc_exact", "trivia_duplicate"),
    [
        ("abcd", "abcde", False, True),
        ("abcde", "abcd", True, True),
        ("номер 12", "номер 13", True, False),
        ("cтОл?!", "стол", True, True),
        ("жук", "лук", False, False),
    ],
)
async def test_games_keep_separate_typo_policies(monkeypatch, target, guess, croc_exact, trivia_duplicate):
    answer = judge.GuessJudgement(status="cold", score=0.13, hint="далеко")
    cache = AsyncMock(return_value=answer)
    monkeypatch.setattr(judgement_cache, "get_cached_judgement", cache)
    monkeypatch.setattr(judge, "cache_identity", AsyncMock(return_value="test"))
    monkeypatch.setattr("app.games.daily_ai.get_daily_text_model_for", AsyncMock(return_value="test"))
    status, result = await judge.judge_guess(target, guess)
    assert status == ("exact_match" if croc_exact else "cold")
    assert (result.cached, result.score) == ((False, 1.0) if croc_exact else (True, 0.13))
    assert cache.await_count == int(not croc_exact)
    identities = [FactIdentity.create(subject=s, answer="тип", relation="категория") for s in (target, guess)]
    assert (await compare_facts(*identities)).is_duplicate == trivia_duplicate


def test_existing_keyword_forms_for_both_exact_distance_entry_points():
    from app.games import trivia_similarity

    assert (
        judge._damerau_levenshtein(s="ab", t="ba") == trivia_similarity._damerau_levenshtein(left="ab", right="ba") == 1
    )
