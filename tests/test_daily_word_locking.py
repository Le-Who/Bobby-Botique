from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.games import daily_ai, word_bank
from app.repos import crocodile_daily as repo


@pytest.mark.parametrize("candidate", [None, ("ёлка", "ru", "Разное", True)])
async def test_daily_word_recheck_excludes_spelling_variants(monkeypatch, candidate):
    async def query(sql, *args, **kwargs):
        if "SELECT target_word" in sql:
            return [{"target_word": "  Елка "}]
        pytest.fail("A spelling variant of a used word reached the insert")

    monkeypatch.setattr(repo, "get_puzzle", AsyncMock(return_value=None))
    monkeypatch.setattr(repo, "ensure_puzzle_day", AsyncMock())
    monkeypatch.setattr(repo.db, "db_query", query)
    monkeypatch.setattr(word_bank, "WORD_BANK", {"ru": {"Разное": ["ёлка"]}})
    with pytest.raises(repo.DailyCrocNotReady):
        await repo._create_puzzle_if_missing_with_conn(
            date(2026, 9, 8), conn=object(), candidate=candidate, image_model="pollinations"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("regenerate", [False, True])
@pytest.mark.parametrize("candidate,collision", [("кот", None), ("кот", "кот"), ("котёнок", "котенок")])
async def test_ai_candidate_generated_before_transaction_and_rechecked(monkeypatch, regenerate, candidate, collision):
    state = {"transaction": False, "used": {"старое"}, "generated": False}
    day = date(2026, 9, 8)
    old = repo.DailyPuzzle(day, "старое", "Животные", "ru")

    @asynccontextmanager
    async def transaction():
        assert state["generated"], "AI must finish before opening the table transaction"
        state["transaction"] = True
        if collision:
            state["used"].add(collision)
        try:
            yield
        finally:
            state["transaction"] = False

    conn = SimpleNamespace(
        transaction=transaction,
        execute=AsyncMock(),
        fetchrow=AsyncMock(
            return_value={"puzzle_date": day, "target_word": "старое", "topic": "Животные", "lang": "ru"}
        ),
        fetchval=AsyncMock(return_value=False),
    )

    @asynccontextmanager
    async def acquire():
        yield conn

    async def get_puzzle(*args, **kwargs):
        return old if regenerate else None

    async def used(**kwargs):
        return set(state["used"])

    async def generate(*args):
        assert not state["transaction"]
        state["generated"] = True
        return candidate

    async def fallback(topic, **kwargs):
        assert not state["transaction"], "External fallback must finish before the puzzle transaction"
        assert repo.normalize_daily_word(candidate) in kwargs["used_words"]
        return "собака", "ru", topic.category, False

    async def query(sql, params=(), **kwargs):
        assert state["transaction"]
        word = params[0] if "UPDATE" in sql else params[2]
        assert repo.normalize_daily_word(word) not in state["used"], (
            "candidate uniqueness must be checked after locking"
        )
        return [{"puzzle_date": day, "target_word": word, "topic": "Животные", "lang": "ru"}]

    monkeypatch.setattr(repo.db.db_manager, "pool", SimpleNamespace(acquire=acquire, _closed=False))
    monkeypatch.setattr(repo, "get_puzzle", get_puzzle)
    monkeypatch.setattr(repo, "get_used_daily_words", used)
    monkeypatch.setattr(repo, "ensure_puzzle_day", AsyncMock())
    monkeypatch.setattr(repo.db, "db_query", query)
    monkeypatch.setattr(daily_ai, "get_daily_text_model", AsyncMock(return_value="gemini-3.6-flash"))
    monkeypatch.setattr(daily_ai, "generate_daily_word", generate)
    monkeypatch.setattr(word_bank, "pick_random_word_for_topic", fallback)
    monkeypatch.setattr(repo, "_pick_local_daily_word", lambda topic, **kwargs: ("собака", "ru", topic.category, False))
    monkeypatch.setattr("app.games.crocodile_daily.get_daily_image_model", AsyncMock(return_value="pollinations"))

    result = await (
        repo.regenerate_puzzle_word(day, expected_revision=1) if regenerate else repo.create_puzzle_if_missing(day)
    )
    assert result.target_word == ("собака" if collision else candidate)
