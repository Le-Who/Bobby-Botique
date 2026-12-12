from __future__ import annotations

import asyncio
import importlib
import importlib.util
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.errors import ErrorCode, tag_error
from app.games import daily_trivia as game
from app.providers.gemini import GeminiModelValidationStatus
from app.repos import daily_trivia as repo
from app.runtime_settings import store


@pytest.fixture(autouse=True)
def _offline_runtime_settings(monkeypatch):
    from app.runtime_settings import lifecycle, store

    monkeypatch.setattr(lifecycle, "refresh_runtime_settings", AsyncMock())
    monkeypatch.setattr(store, "get_snapshot", AsyncMock(return_value=store.SettingsSnapshot(0, {})))


def _question(question_id: int, text: str) -> repo.TriviaQuestion:
    return repo.TriviaQuestion(
        id=question_id,
        topic="Наука",
        question=text,
        options=["Верный", "Неверный 1", "Неверный 2", "Неверный 3"],
        correct_index=0,
        explanation="Объяснение",
    )


def _identified_question(question_id: int, subject: str, relation: str, answer: str) -> repo.TriviaQuestion:
    similarity = importlib.import_module("app.games.trivia_similarity")
    return repo.TriviaQuestion(
        id=question_id,
        topic="Общие знания",
        question=f"{relation}: {subject}?",
        options=[answer, "Неверный 1", "Неверный 2", "Неверный 3"],
        correct_index=0,
        explanation=f"Ответ: {answer}",
        identity=similarity.FactIdentity.create(subject=subject, relation=relation, answer=answer),
    )


async def test_save_main_questions_preserves_existing_super_questions(monkeypatch) -> None:
    puzzle_date = date(2026, 8, 3)
    main = [_question(index, f"Обычный {index}") for index in range(1, 6)]
    existing_super = [_question(index, f"Супер {index}") for index in range(1, 4)]
    captured: dict[str, object] = {}

    async def fake_db_query(sql: str, params: tuple = (), conn=None):
        captured["sql"] = sql
        captured["params"] = params
        return [
            {
                "puzzle_date": puzzle_date,
                "questions": params[1],
                "super_questions": repo.questions_to_dict_list(existing_super),
                "status": "ready",
                "prepared_at": datetime(2026, 8, 3),
            }
        ]

    monkeypatch.setattr(repo.db, "db_query", fake_db_query)

    saved = await repo.save_main_questions(puzzle_date, main, status="ready")

    assert saved.super_questions == existing_super
    assert "super_questions =" not in str(captured["sql"])


async def test_ensure_prepared_puzzles_generates_dates_sequentially(monkeypatch) -> None:
    active = 0
    max_active = 0
    started_dates: list[date] = []

    async def fake_prepare(puzzle_date: date):
        nonlocal active, max_active
        started_dates.append(puzzle_date)
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0)
        active -= 1
        return repo.DailyTriviaPuzzle(
            puzzle_date=puzzle_date,
            questions=[],
            super_questions=[],
            status="ready",
            prepared_at=None,
        )

    monkeypatch.setattr(game, "prepare_daily_puzzle", fake_prepare)

    puzzles = await game.ensure_prepared_puzzles(now=datetime(2026, 8, 3))

    expected_dates = [date(2026, 8, 3 + offset) for offset in range(repo.DAILY_TRIVIA_PREP_DAYS_AHEAD + 1)]
    assert started_dates == expected_dates
    assert [puzzle.puzzle_date for puzzle in puzzles] == expected_dates
    assert max_active == 1


async def test_ensure_prepared_puzzles_continues_after_future_failure(monkeypatch) -> None:
    start = date(2026, 8, 3)
    failed_date = start + __import__("datetime").timedelta(days=1)
    attempted: list[date] = []

    async def fake_prepare(puzzle_date: date):
        attempted.append(puzzle_date)
        if puzzle_date == failed_date:
            raise RuntimeError("provider unavailable")
        return repo.DailyTriviaPuzzle(
            puzzle_date=puzzle_date,
            questions=[],
            super_questions=[],
            status="ready",
            prepared_at=None,
        )

    mark_cooldown = AsyncMock()
    monkeypatch.setattr(game, "prepare_daily_puzzle", fake_prepare)
    monkeypatch.setattr(game, "_is_preparation_cooling_down", AsyncMock(return_value=False), raising=False)
    monkeypatch.setattr(game, "_mark_preparation_cooldown", mark_cooldown, raising=False)

    puzzles = await game.ensure_prepared_puzzles(now=datetime(2026, 8, 3))

    expected_dates = [
        start + __import__("datetime").timedelta(days=offset) for offset in range(repo.DAILY_TRIVIA_PREP_DAYS_AHEAD + 1)
    ]
    assert attempted == expected_dates
    assert [puzzle.puzzle_date for puzzle in puzzles] == [day for day in expected_dates if day != failed_date]
    mark_cooldown.assert_awaited_once_with(failed_date, "provider unavailable", seconds=900)


async def test_ensure_prepared_puzzles_skips_future_date_in_cooldown(monkeypatch) -> None:
    start = date(2026, 8, 3)
    cooling_date = start + __import__("datetime").timedelta(days=2)
    attempted: list[date] = []

    async def fake_prepare(puzzle_date: date):
        attempted.append(puzzle_date)
        return repo.DailyTriviaPuzzle(
            puzzle_date=puzzle_date,
            questions=[],
            super_questions=[],
            status="ready",
            prepared_at=None,
        )

    async def is_cooling(puzzle_date: date) -> bool:
        return puzzle_date == cooling_date

    monkeypatch.setattr(game, "prepare_daily_puzzle", fake_prepare)
    monkeypatch.setattr(game, "_is_preparation_cooling_down", is_cooling, raising=False)

    await game.ensure_prepared_puzzles(now=datetime(2026, 8, 3))

    assert start in attempted
    assert cooling_date not in attempted


async def test_generate_question_lane_uses_approved_model_plan(monkeypatch) -> None:
    valid_questions = [
        {
            "id": index,
            "topic": "Наука",
            "question": f"Вопрос {index}?",
            "options": ["Верный", "A", "B", "C"],
            "correct_index": 0,
            "explanation": "Объяснение",
            "key": {"subject": f"Объект {index}", "relation": "свойство", "answer": "Верный"},
        }
        for index in range(1, 6)
    ]

    class PlanRouter:
        def __init__(self) -> None:
            self.model_plan: list[str] = []
            self.history: list = []

        async def execute_gemini_model_plan(self, model_plan, history, *, parse_response, **kwargs):
            self.model_plan = list(model_plan)
            self.history = history
            return parse_response(__import__("json").dumps(valid_questions, ensure_ascii=False))

    router = PlanRouter()
    monkeypatch.setattr(repo, "get_recent_bank_facts", AsyncMock(return_value=[]))
    rejected = _identified_question(1, "Старый объект", "свойство", "Старый ответ").identity

    questions = await game.generate_question_lane(
        date(2026, 8, 22),
        lane="main",
        model_name="gemini-3.7-flash",
        router=router,
        rejected_facts=[rejected],
    )

    assert len(questions) == 5
    assert router.model_plan == [
        "gemini-3.7-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash",
        "gemini-3.5-flash-lite",
    ]
    assert rejected.canonical_claim in router.history[0]["parts"][0]["text"]


def test_trivia_bank_context_includes_oldest_recent_fact() -> None:
    from app.games.trivia_similarity import FactIdentity

    facts = [
        repo.StoredTriviaFact(
            identity=FactIdentity.create(subject=f"Объект {index}", relation="свойство", answer=f"Ответ {index}"),
            question=f"Вопрос {index}?",
            puzzle_date=date(2026, 7, 25),
            lane="main",
            position=index,
        )
        for index in range(425)
    ]

    assert facts[-1].identity.canonical_claim in game._bank_context(facts)


async def test_duplicate_retry_highlights_rejected_facts_to_generator(monkeypatch) -> None:
    authoring_module = importlib.import_module("app.games.daily_trivia_authoring")
    main = [_identified_question(index, f"Объект {index}", "свойство", f"Ответ {index}") for index in range(1, 6)]
    super_questions = [
        _identified_question(index, f"Супер объект {index}", "свойство", f"Супер ответ {index}")
        for index in range(1, 4)
    ]
    prior = authoring_module.BankFact(
        identity=_identified_question(1, "Старый объект", "свойство", "Старый ответ").identity,
        question="Старый вопрос?",
        puzzle_date=date(2026, 7, 25),
    )
    conflict = authoring_module.DuplicateConflict(
        candidate=main[0],
        existing=prior,
        match=__import__("app.games.trivia_similarity", fromlist=["SimilarityMatch"]).SimilarityMatch(
            True, 0.99, "semantic_bank_audit", "same fact"
        ),
    )
    generated = AsyncMock(side_effect=[main, super_questions, main, super_questions])
    published = object()
    with (
        patch("app.repos.daily_trivia.get_puzzle", new=AsyncMock(return_value=None)),
        patch("app.repos.settings_repo.get_global_setting", new=AsyncMock(return_value="gemini-3.8-flash")),
        patch("app.games.daily_trivia.generate_question_lane", new=generated),
        patch(
            "app.games.daily_trivia_authoring.publish_authored_day",
            new=AsyncMock(side_effect=[authoring_module.DuplicateQuestionError(conflict), published]),
        ),
    ):
        result = await game.prepare_daily_puzzle(date(2026, 9, 26))

    assert result is published
    assert generated.await_args_list[2].kwargs["rejected_facts"] == [main[0].identity, prior.identity]
    assert generated.await_args_list[3].kwargs["rejected_facts"] == [main[0].identity, prior.identity]


async def test_generate_question_lane_preserves_tagged_provider_error(monkeypatch) -> None:
    router = AsyncMock()

    async def execute_plan(model_plan, history, *, parse_response, **kwargs):
        return parse_response(tag_error(ErrorCode.GENERIC, "Gemini API: 404 NOT_FOUND for gemini-primary"))

    router.execute_gemini_model_plan.side_effect = execute_plan
    monkeypatch.setattr(repo, "get_recent_bank_facts", AsyncMock(return_value=[]))

    with pytest.raises(RuntimeError, match="404 NOT_FOUND"):
        await game.generate_question_lane(
            date(2026, 8, 22),
            lane="main",
            model_name="gemini-primary",
            router=router,
        )

    router.execute_gemini_model_plan.assert_awaited_once()


@pytest.mark.parametrize("failure", [TimeoutError(), RuntimeError(tag_error(ErrorCode.OVERLOADED, "503"))])
async def test_preparation_retries_super_without_regenerating_main(monkeypatch, failure) -> None:
    main = [_question(index, f"Main {index}") for index in range(5)]
    super_questions = [_question(index, f"Super {index}") for index in range(3)]
    generated = AsyncMock(side_effect=[main, failure, super_questions])
    published = AsyncMock(return_value=object())
    sleep = AsyncMock()
    monkeypatch.setattr(repo, "get_puzzle", AsyncMock(return_value=None))
    monkeypatch.setattr("app.repos.settings_repo.get_global_setting", AsyncMock(return_value=game.TRIVIA_MODEL))
    monkeypatch.setattr(game, "generate_question_lane", generated)
    monkeypatch.setattr("app.games.daily_trivia_authoring.publish_authored_day", published)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    result = await game.prepare_daily_puzzle(date(2026, 11, 3))

    assert result is published.return_value
    assert [call.kwargs["lane"] for call in generated.await_args_list] == ["main", "super", "super"]
    assert published.await_args.kwargs["main"] is main
    published.assert_awaited_once()
    assert [call.args[0] for call in sleep.await_args_list] == [15]


@pytest.mark.parametrize(
    ("failure", "attempts", "delays"),
    [
        (TimeoutError(), 3, [15, 30]),
        (RuntimeError(tag_error(ErrorCode.OVERLOADED, "503")), 3, [15, 30]),
        (ValueError("invalid questions"), 1, []),
        (RuntimeError("Local quota limit reached"), 1, []),
        (RuntimeError("401 invalid key"), 1, []),
        (RuntimeError("No Gemini keys available for the requested model plan"), 1, []),
        (asyncio.CancelledError(), 1, []),
    ],
)
async def test_preparation_generation_retry_is_bounded_and_selective(monkeypatch, failure, attempts, delays) -> None:
    generated = AsyncMock(side_effect=failure)
    published = AsyncMock()
    sleep = AsyncMock()
    monkeypatch.setattr(repo, "get_puzzle", AsyncMock(return_value=None))
    monkeypatch.setattr("app.repos.settings_repo.get_global_setting", AsyncMock(return_value=game.TRIVIA_MODEL))
    monkeypatch.setattr(game, "generate_question_lane", generated)
    monkeypatch.setattr("app.games.daily_trivia_authoring.publish_authored_day", published)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(type(failure)):
        await game.prepare_daily_puzzle(date(2026, 11, 3))

    assert generated.await_count == attempts
    assert [call.args[0] for call in sleep.await_args_list] == delays
    published.assert_not_awaited()


@pytest.mark.parametrize("recover", [True, False])
async def test_transient_key_suspension_preserves_retry_and_short_cooldown(monkeypatch, recover) -> None:
    from app import cache

    future = date(2026, 11, 3)
    today = repo.DailyTriviaPuzzle(
        puzzle_date=date(2026, 11, 2),
        questions=[_question(index, f"Main {index}") for index in range(5)],
        super_questions=[_question(index, f"Super {index}") for index in range(3)],
        status="ready",
        prepared_at=None,
    )
    transient = RuntimeError(tag_error(ErrorCode.OVERLOADED, "503"))
    no_keys = RuntimeError("No Gemini keys available for the requested model plan")
    responses = [transient, no_keys]
    responses.extend([today.questions, today.super_questions] if recover else [no_keys])
    generated = AsyncMock(side_effect=responses)
    published = AsyncMock(return_value=SimpleNamespace(puzzle_date=future))
    redis = AsyncMock()
    redis.exists.return_value = False
    sleep = AsyncMock()
    monkeypatch.setattr(cache, "redis_client", redis)
    monkeypatch.setattr(game, "_preparation_cooldowns", {})
    monkeypatch.setattr(repo, "get_puzzle", AsyncMock(side_effect=[today, None]))
    monkeypatch.setattr("app.repos.settings_repo.get_global_setting", AsyncMock(return_value=game.TRIVIA_MODEL))
    monkeypatch.setattr(game, "generate_question_lane", generated)
    monkeypatch.setattr("app.games.daily_trivia_authoring.publish_authored_day", published)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    result = await game.ensure_prepared_puzzles(now=datetime(2026, 11, 2), days_ahead=1)

    assert [call.args[0] for call in sleep.await_args_list] == [15, 30]
    if recover:
        assert [puzzle.puzzle_date for puzzle in result] == [today.puzzle_date, future]
        published.assert_awaited_once()
        redis.setex.assert_not_awaited()
    else:
        assert [puzzle.puzzle_date for puzzle in result] == [today.puzzle_date]
        assert generated.await_count == 3
        published.assert_not_awaited()
        redis.setex.assert_awaited_once_with(game._preparation_cooldown_key(future), 900, str(transient))


@pytest.mark.parametrize("failure", [TimeoutError(), RuntimeError("503 unavailable")])
async def test_transient_preparation_recovers_at_next_hourly_run(monkeypatch, failure) -> None:
    from app import cache

    clock = [1000.0]
    prepared_dates = []
    future = date(2026, 11, 3)

    async def prepare(puzzle_date):
        prepared_dates.append(puzzle_date)
        if puzzle_date == future and clock[0] == 1000:
            raise failure
        return SimpleNamespace(puzzle_date=puzzle_date)

    monkeypatch.setattr(cache, "redis_client", None)
    monkeypatch.setattr(game, "_preparation_cooldowns", {})
    monkeypatch.setattr(game.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(game, "prepare_daily_puzzle", prepare)
    await game.ensure_prepared_puzzles(now=datetime(2026, 11, 2), days_ahead=1)
    assert await game._is_preparation_cooling_down(future)
    clock[0] += 3600
    result = await game.ensure_prepared_puzzles(now=datetime(2026, 11, 2, 1), days_ahead=1)
    assert prepared_dates.count(future) == 2
    assert future in [puzzle.puzzle_date for puzzle in result]
    assert not await game._is_preparation_cooling_down(future)


@pytest.mark.parametrize("message", ["Local quota limit reached", "401 invalid key"])
async def test_transient_recovery_stops_when_quota_or_permanent_error_follows(monkeypatch, message) -> None:
    terminal = RuntimeError(message)
    generated = AsyncMock(side_effect=[TimeoutError(), terminal])
    sleep = AsyncMock()
    monkeypatch.setattr(game, "generate_question_lane", generated)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(RuntimeError) as caught:
        await game._generate_lane_with_recovery(
            date(2026, 11, 3), lane="main", model_name=game.TRIVIA_MODEL, rejected_facts=[]
        )

    assert caught.value is terminal
    assert generated.await_count == 2
    assert [call.args[0] for call in sleep.await_args_list] == [15]


async def test_preparation_does_not_retry_uncertain_publication(monkeypatch) -> None:
    generated = AsyncMock(side_effect=[[_question(1, "Main")], [_question(1, "Super")]])
    published = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(repo, "get_puzzle", AsyncMock(return_value=None))
    monkeypatch.setattr("app.repos.settings_repo.get_global_setting", AsyncMock(return_value=game.TRIVIA_MODEL))
    monkeypatch.setattr(game, "generate_question_lane", generated)
    monkeypatch.setattr("app.games.daily_trivia_authoring.publish_authored_day", published)

    with pytest.raises(TimeoutError):
        await game.prepare_daily_puzzle(date(2026, 11, 3))

    published.assert_awaited_once()
    assert generated.await_count == 2


@pytest.mark.parametrize(
    ("failure", "expected_seconds"),
    [(TimeoutError(), 900), (RuntimeError("Local quota limit reached"), 10800)],
)
async def test_preparation_cooldown_uses_same_duration_in_redis_and_locally(monkeypatch, failure, expected_seconds):
    from app import cache

    redis = AsyncMock()
    clock = [1000.0]
    future = date(2026, 11, 3)

    async def prepare(puzzle_date):
        if puzzle_date == future:
            raise failure
        return SimpleNamespace(puzzle_date=puzzle_date)

    monkeypatch.setattr(cache, "redis_client", redis)
    monkeypatch.setattr(game, "_preparation_cooldowns", {})
    monkeypatch.setattr(game.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(game, "prepare_daily_puzzle", prepare)
    redis.exists.return_value = False
    await game.ensure_prepared_puzzles(now=datetime(2026, 11, 2), days_ahead=1)
    redis.setex.assert_awaited_once_with(game._preparation_cooldown_key(future), expected_seconds, str(failure))
    clock[0] += expected_seconds - 1
    assert await game._is_preparation_cooling_down(future)
    clock[0] += 1
    assert not await game._is_preparation_cooling_down(future)


def test_trivia_similarity_module_exists() -> None:
    assert importlib.util.find_spec("app.games.trivia_similarity") is not None


async def test_fact_identity_detects_paraphrase_across_main_and_super() -> None:
    similarity = importlib.import_module("app.games.trivia_similarity")
    first = similarity.FactIdentity.create(
        subject="Пенициллин",
        relation="первооткрыватель",
        answer="Александр Флеминг",
    )
    paraphrase = similarity.FactIdentity.create(
        subject=" пенициллин ",
        relation="Кто впервые открыл",
        answer="Александр  Флеминг",
    )

    match = await similarity.compare_facts(
        first,
        paraphrase,
        first_question="Кто открыл пенициллин?",
        second_question="Какой учёный первым обнаружил пенициллин?",
    )

    assert match.is_duplicate is True
    assert match.score >= 0.9


async def test_fact_similarity_uses_semantic_judge_only_for_ambiguous_pair() -> None:
    similarity = importlib.import_module("app.games.trivia_similarity")
    first = similarity.FactIdentity.create(
        subject="Bluetooth",
        relation="происхождение названия",
        answer="король Харальд Синезубый",
    )
    paraphrase = similarity.FactIdentity.create(
        subject="Bluetooth",
        relation="в честь кого назван",
        answer="Харальд Синезубый",
    )
    judge_calls: list[tuple[str, str]] = []

    async def semantic_judge(left: str, right: str) -> tuple[bool, float, str]:
        judge_calls.append((left, right))
        return True, 0.97, "Обе формулировки проверяют происхождение одного названия"

    match = await similarity.compare_facts(first, paraphrase, semantic_judge=semantic_judge)

    assert match.is_duplicate is True
    assert match.method == "semantic_judge"
    assert len(judge_calls) == 1


async def test_fact_similarity_keeps_related_but_distinct_facts() -> None:
    similarity = importlib.import_module("app.games.trivia_similarity")
    inventor = similarity.FactIdentity.create(
        subject="телефон",
        relation="изобретатель",
        answer="Александр Белл",
    )
    year = similarity.FactIdentity.create(
        subject="телефон",
        relation="год патента",
        answer="1876",
    )

    match = await similarity.compare_facts(inventor, year)

    assert match.is_duplicate is False


async def test_fact_similarity_uses_crocodile_typo_tolerance_but_protects_numbers() -> None:
    similarity = importlib.import_module("app.games.trivia_similarity")
    canonical = similarity.FactIdentity.create(
        subject="Пенициллин",
        relation="первооткрыватель",
        answer="Александр Флеминг",
    )
    typo = similarity.FactIdentity.create(
        subject="Пеницилин",
        relation="первооткрыватель",
        answer="Александр Флемминг",
    )
    year_1876 = similarity.FactIdentity.create(subject="телефон", relation="год патента", answer="1876")
    year_1877 = similarity.FactIdentity.create(subject="телефон", relation="год патента", answer="1877")

    typo_match = await similarity.compare_facts(canonical, typo)
    number_match = await similarity.compare_facts(year_1876, year_1877)

    assert typo_match.is_duplicate is True
    assert typo_match.method == "typo_identity"
    assert number_match.is_duplicate is False


def test_question_json_round_trip_preserves_fact_identity() -> None:
    similarity = importlib.import_module("app.games.trivia_similarity")
    identity = similarity.FactIdentity.create(
        subject="Пенициллин",
        relation="первооткрыватель",
        answer="Александр Флеминг",
    )
    question = repo.TriviaQuestion(
        id=1,
        topic="Наука",
        question="Кто открыл пенициллин?",
        options=["Александр Флеминг", "Луи Пастер", "Роберт Кох", "Эдвард Дженнер"],
        correct_index=0,
        explanation="Пенициллин открыл Александр Флеминг.",
        identity=identity,
    )

    restored = repo.normalize_questions(repo.questions_to_dict_list([question]))

    assert restored == [question]
    assert restored[0].identity.identity_hash == identity.identity_hash


def test_generated_question_builds_identity_from_structured_key() -> None:
    raw = [
        {
            "topic": "История науки",
            "question": "Кто открыл пенициллин?",
            "options": ["Александр Флеминг", "Луи Пастер", "Роберт Кох", "Эдвард Дженнер"],
            "correct_index": 0,
            "explanation": "Пенициллин открыл Александр Флеминг.",
            "key": {
                "subject": "Пенициллин",
                "relation": "первооткрыватель",
                "answer": "Александр Флеминг",
            },
        }
    ]

    question = game.shuffle_options_and_update_correct_index(raw)[0]

    assert question.identity is not None
    assert question.identity.subject == "пенициллин"
    assert question.identity.answer == "александр флеминг"


def test_daily_trivia_authoring_module_exists() -> None:
    assert importlib.util.find_spec("app.games.daily_trivia_authoring") is not None


async def test_authoring_rejects_same_fact_between_main_and_super() -> None:
    authoring_module = importlib.import_module("app.games.daily_trivia_authoring")
    main = [_identified_question(index, f"Объект {index}", "свойство", f"Ответ {index}") for index in range(1, 6)]
    super_questions = [
        _identified_question(1, "Объект 1", "свойство", "Ответ 1"),
        _identified_question(2, "Супер объект 2", "свойство", "Супер ответ 2"),
        _identified_question(3, "Супер объект 3", "свойство", "Супер ответ 3"),
    ]

    with __import__("pytest").raises(authoring_module.DuplicateQuestionError):
        await authoring_module.validate_authored_day(main, super_questions, historical_facts=[])


async def test_authoring_accepts_complete_unique_day() -> None:
    authoring_module = importlib.import_module("app.games.daily_trivia_authoring")
    main = [_identified_question(index, f"Объект {index}", "свойство", f"Ответ {index}") for index in range(1, 6)]
    super_questions = [
        _identified_question(index, f"Супер объект {index}", "свойство", f"Супер ответ {index}")
        for index in range(1, 4)
    ]

    validated = await authoring_module.validate_authored_day(main, super_questions, historical_facts=[])

    assert validated.main == tuple(main)
    assert validated.super_questions == tuple(super_questions)


async def test_semantic_duplicate_judge_parses_strict_json() -> None:
    authoring_module = importlib.import_module("app.games.daily_trivia_authoring")
    router = AsyncMock()
    router.get_response.return_value = (
        '{"is_duplicate": true, "confidence": 0.98, "reason": "Один и тот же факт о происхождении названия"}',
        None,
    )

    judge = authoring_module.build_semantic_judge(router=router, model_name="test-model")
    result = await judge(
        "bluetooth — происхождение названия: харальд синезубый",
        "bluetooth — в честь кого назван: король харальд синезубый",
    )

    assert result == (True, 0.98, "Один и тот же факт о происхождении названия")
    assert router.get_response.await_count == 1


async def test_semantic_judge_reuses_validated_fallback_only_within_one_run() -> None:
    from app.games import daily_trivia_authoring as authoring

    router = AsyncMock()
    requested_models = []

    async def respond(*, preferred_model, on_model_used=None, **kwargs):
        requested_models.append(preferred_model)
        if on_model_used:
            on_model_used("gemini-3.6-flash")
        return '{"is_duplicate": false, "confidence": 0.98, "reason": "Different facts"}', None

    router.get_response.side_effect = respond
    judge = authoring.build_semantic_judge(router=router, model_name="gemini-3.8-flash")
    assert await judge("A", "B") == (False, 0.98, "Different facts")
    assert await judge("C", "D") == (False, 0.98, "Different facts")
    next_run = authoring.build_semantic_judge(router=router, model_name="gemini-3.8-flash")
    await next_run("E", "F")

    assert requested_models == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.8-flash"]


@pytest.mark.parametrize("cancel", [False, True])
async def test_semantic_judge_does_not_promote_invalid_or_cancelled_response(cancel) -> None:
    from app.games import daily_trivia_authoring as authoring

    router = AsyncMock()
    requested_models = []

    async def respond(*, preferred_model, on_model_used=None, **kwargs):
        requested_models.append(preferred_model)
        if on_model_used:
            on_model_used("gemini-3.6-flash")
        if len(requested_models) == 1:
            if cancel:
                raise asyncio.CancelledError
            return '{"is_duplicate": false, "confidence": 2, "reason": "Invalid confidence"}', None
        return '{"is_duplicate": true, "confidence": 0.98, "reason": "Same fact"}', None

    router.get_response.side_effect = respond
    judge = authoring.build_semantic_judge(router=router, model_name="gemini-3.8-flash")
    with pytest.raises(asyncio.CancelledError if cancel else authoring.SemanticAuditUnavailableError):
        await judge("A", "B")
    assert await judge("C", "D") == (True, 0.98, "Same fact")
    assert requested_models == ["gemini-3.8-flash", "gemini-3.8-flash"]


async def test_semantic_judge_preserves_explicit_model_order_after_fallback(monkeypatch) -> None:
    from app.games import daily_trivia_authoring as authoring

    router = AsyncMock()
    explicit_models = ("gemini-3.8-flash", "gemini-3.6-flash")
    policy = SimpleNamespace(explicit=False, models=explicit_models)
    monkeypatch.setattr(authoring, "resolve_process", AsyncMock(side_effect=lambda *args: policy))

    async def respond(*, on_model_used=None, **kwargs):
        if on_model_used:
            on_model_used("gemini-3.6-flash")
        return '{"is_duplicate": false, "confidence": 0.98, "reason": "Different facts"}', None

    plans = []

    async def execute(model_plan, history, *, parse_response, **kwargs):
        plans.append(tuple(model_plan))
        return parse_response('{"is_duplicate": false, "confidence": 0.98, "reason": "Different facts"}')

    router.get_response.side_effect = respond
    router.execute_gemini_model_plan.side_effect = execute
    judge = authoring.build_semantic_judge(router=router, model_name="gemini-3.8-flash")
    await judge("A", "B")
    policy.explicit = True
    await judge("C", "D")
    await judge("E", "F")

    assert plans == [explicit_models, explicit_models]
    assert router.get_response.await_count == 1


def test_puzzle_serialization_exposes_revision_and_lane_readiness() -> None:
    puzzle = repo.DailyTriviaPuzzle(
        puzzle_date=date(2026, 8, 3),
        questions=[_question(index, f"Обычный {index}") for index in range(1, 6)],
        super_questions=[_question(index, f"Супер {index}") for index in range(1, 3)],
        status="draft",
        prepared_at=None,
        revision=4,
        published_revision_id=91,
    )

    payload = __import__("app.web", fromlist=["_serialize_daily_trivia_puzzle"])._serialize_daily_trivia_puzzle(puzzle)

    assert payload["revision"] == 4
    assert payload["published_revision_id"] == 91
    assert payload["readiness"] == {
        "main": {"count": 5, "required": 5, "ready": True},
        "super": {"count": 2, "required": 3, "ready": False},
        "publishable": False,
    }


async def test_new_result_is_pinned_to_published_revision(monkeypatch) -> None:
    queries: list[str] = []

    async def fake_db_query(sql: str, params: tuple = (), conn=None):
        queries.append(sql)
        if sql.lstrip().startswith("SELECT"):
            return []
        return [
            {
                "user_id": 7,
                "puzzle_date": date(2026, 8, 3),
                "status": "active",
                "current_question": 0,
                "correct_count": 0,
                "final_score": 0,
                "elapsed_ms": 0,
                "answers": [],
                "started_at": datetime(2026, 8, 3),
                "finished_at": None,
                "super_delta": None,
                "super_correct": None,
                "puzzle_revision_id": 91,
            }
        ]

    monkeypatch.setattr(repo.db, "db_query", fake_db_query)

    result = await repo.get_or_create_result(7, date(2026, 8, 3))

    insert_sql = next(sql for sql in queries if sql.lstrip().startswith("INSERT"))
    assert "published_revision_id" in insert_sql
    assert result.puzzle_revision_id == 91


async def test_publish_revision_rejects_stale_admin_edit() -> None:
    class FakeConnection:
        async def fetchrow(self, sql: str, *args):
            if "FOR UPDATE" in sql:
                return {"revision": 4}
            raise AssertionError("A stale edit must fail before any write")

    with __import__("pytest").raises(repo.RevisionConflictError):
        await repo._publish_revision_on_conn(
            FakeConnection(),
            date(2026, 8, 3),
            [_identified_question(index, f"Объект {index}", "свойство", f"Ответ {index}") for index in range(1, 6)],
            [
                _identified_question(index, f"Супер объект {index}", "свойство", f"Супер ответ {index}")
                for index in range(1, 4)
            ],
            expected_revision=3,
            actor="admin",
        )


async def test_publish_revision_passes_python_values_to_registered_jsonb_codec() -> None:
    class FakeConnection:
        def __init__(self) -> None:
            self.fact_id = 0
            self.variant_id = 0

        async def fetchrow(self, sql: str, *args):
            if "SELECT revision" in sql and "FOR UPDATE" in sql:
                return {"revision": 0}
            if "INSERT INTO public.daily_trivia_puzzle_revisions" in sql:
                return {"revision_id": 91}
            if "INSERT INTO public.daily_trivia_facts" in sql:
                self.fact_id += 1
                return {"fact_id": self.fact_id}
            if "INSERT INTO public.daily_trivia_question_variants" in sql:
                assert isinstance(args[3], list)
                self.variant_id += 1
                return {"variant_id": self.variant_id}
            if "UPDATE public.daily_trivia_puzzles" in sql:
                assert isinstance(args[1], list)
                assert isinstance(args[2], list)
                return {
                    "puzzle_date": args[0],
                    "questions": args[1],
                    "super_questions": args[2],
                    "status": args[3],
                    "prepared_at": None,
                    "revision": args[4],
                    "published_revision_id": args[5],
                }
            raise AssertionError(sql)

        async def execute(self, sql: str, *args):
            assert "daily_trivia_question_occurrences" in sql

    main = [_identified_question(index, f"Объект {index}", "свойство", f"Ответ {index}") for index in range(1, 6)]
    super_questions = [
        _identified_question(index, f"Супер объект {index}", "свойство", f"Супер ответ {index}")
        for index in range(1, 4)
    ]

    puzzle = await repo._publish_revision_on_conn(
        FakeConnection(),
        date(2026, 8, 3),
        main,
        super_questions,
        expected_revision=0,
    )

    assert puzzle.questions == main
    assert puzzle.super_questions == super_questions
    assert puzzle.published_revision_id == 91


async def test_load_bank_facts_reads_main_and_super_occurrences(monkeypatch) -> None:
    async def fake_db_query(sql: str, params: tuple = (), conn=None):
        assert "daily_trivia_question_occurrences" in sql
        return [
            {
                "subject_norm": "пенициллин",
                "relation_norm": "первооткрыватель",
                "answer_norm": "александр флеминг",
                "identity_hash": "hash-1",
                "question": "Кто открыл пенициллин?",
                "puzzle_date": date(2026, 7, 20),
                "lane": "super",
                "position": 2,
            }
        ]

    monkeypatch.setattr(repo.db, "db_query", fake_db_query)

    facts = await repo.get_recent_bank_facts(reference_date=date(2026, 8, 3), days=90)

    assert len(facts) == 1
    assert facts[0].identity.identity_hash == "hash-1"
    assert facts[0].lane == "super"
    assert facts[0].puzzle_date == date(2026, 7, 20)


async def test_main_regeneration_publishes_with_untouched_super_lane(monkeypatch) -> None:
    authoring_module = importlib.import_module("app.games.daily_trivia_authoring")
    existing_main = [
        _identified_question(index, f"Старый объект {index}", "свойство", f"Старый ответ {index}")
        for index in range(1, 6)
    ]
    existing_super = [
        _identified_question(index, f"Супер объект {index}", "свойство", f"Супер ответ {index}")
        for index in range(1, 4)
    ]
    generated_main = [
        _identified_question(index, f"Новый объект {index}", "свойство", f"Новый ответ {index}")
        for index in range(1, 6)
    ]
    existing = repo.DailyTriviaPuzzle(
        puzzle_date=date(2026, 8, 3),
        questions=existing_main,
        super_questions=existing_super,
        status="ready",
        prepared_at=None,
        revision=7,
        published_revision_id=70,
    )
    published = repo.DailyTriviaPuzzle(
        puzzle_date=existing.puzzle_date,
        questions=generated_main,
        super_questions=existing_super,
        status="ready",
        prepared_at=None,
        revision=8,
        published_revision_id=71,
    )
    monkeypatch.setattr(repo, "get_puzzle", AsyncMock(return_value=existing))
    generate_lane = AsyncMock(return_value=generated_main)
    monkeypatch.setattr(game, "generate_question_lane", generate_lane)
    publish = AsyncMock(return_value=published)
    monkeypatch.setattr(authoring_module, "publish_authored_day", publish)
    monkeypatch.setattr(
        __import__("app.repos.settings_repo", fromlist=["get_global_setting"]),
        "get_global_setting",
        AsyncMock(return_value="test-model"),
    )

    result = await game.prepare_daily_puzzle(existing.puzzle_date, force=True, mode="main")

    assert result == published
    generate_lane.assert_awaited_once()
    assert generate_lane.await_args.kwargs["lane"] == "main"
    publish.assert_awaited_once()
    assert publish.await_args.kwargs["super_questions"] == existing_super
    assert publish.await_args.kwargs["expected_revision"] == 7


async def test_admin_regenerate_preflight_preserves_server_revision() -> None:
    from types import SimpleNamespace

    from app.games import admin_jobs
    from app.queue_contracts import QueueConflict

    current = SimpleNamespace(revision=1)
    queue = SimpleNamespace(read_job_by_operation=AsyncMock(return_value=None), enqueue_job=AsyncMock())
    with (
        patch("app.repos.daily_trivia.get_puzzle", AsyncMock(return_value=current)),
        patch.object(admin_jobs, "effective_policy", AsyncMock(return_value={"models": [], "revision": 0})),
    ):
        command = admin_jobs.DailyCommand.parse(
            {"kind": "trivia.regenerate", "date": "2026-08-03", "expected_revision": 0}
        )
        with pytest.raises(QueueConflict, match="revision_conflict"):
            await admin_jobs.enqueue(command, "operation-123", queue=queue)
    queue.enqueue_job.assert_not_awaited()
    assert current.revision == 1


async def test_admin_generation_reports_confirmed_provider_outage_without_auto_retry() -> None:
    from app.games import admin_jobs
    from app.queue_contracts import JobOutcome

    with (
        patch.object(admin_jobs, "effective_policy", AsyncMock(return_value={"models": ["synthetic"], "revision": 0})),
        patch("app.repos.daily_trivia.get_puzzle", AsyncMock(return_value=None)),
        patch(
            "app.games.daily_trivia.prepare_daily_puzzle",
            AsyncMock(side_effect=RuntimeError(tag_error(ErrorCode.OVERLOADED, "synthetic provider outage"))),
        ),
    ):
        result = await admin_jobs.execute(
            command={"kind": "trivia.regenerate", "date": "2026-09-26", "expected_revision": 0}
        )
    assert result.outcome is JobOutcome.PERMANENT_FAILURE
    assert result.reason_code == "generation_unavailable"
    assert result.result_summary["generated"] == 0


def test_admin_trivia_model_control_accepts_direct_model_id() -> None:
    template = (Path(__file__).parents[1] / "app" / "templates" / "admin_daily.html").read_text(encoding="utf-8")

    assert 'id="trivia-model-input"' in template
    assert 'list="trivia-model-options"' in template
    assert 'id="trivia-model-save"' in template


async def test_admin_trivia_settings_accepts_role_alias_without_remote_validation() -> None:
    web_module = __import__("app.web", fromlist=["quart_app"])
    save_setting = AsyncMock(
        return_value=store.SettingsSnapshot(
            1, {"process:daily.trivia": {"models": ["gemini-3.5-flash-lite"], "strategy": "sequential"}}
        )
    )
    validate = AsyncMock()

    with (
        patch("app.web._is_authenticated", return_value=True),
        patch("app.runtime_settings.processes.save_primary_model_at_revision", save_setting),
        patch("app.providers.gemini.validate_gemini_chat_model_capability", validate),
    ):
        response = await web_module.quart_app.test_client().post(
            "/api/admin/dailytrivia/settings",
            json={"llm_model": "gemini-economy", "expected_revision": 0},
        )

    body = await response.get_json()
    assert response.status_code == 200
    assert body["success"] is True and body["llm_model"] == "gemini-3.5-flash-lite"
    assert body["settings_revision"] == 1
    save_setting.assert_awaited_once_with("daily.trivia", "gemini-3.5-flash-lite", expected_revision=0, actor="admin")
    validate.assert_not_awaited()


async def test_admin_trivia_stats_exposes_aliases_and_configured_gemini_models() -> None:
    web_module = __import__("app.web", fromlist=["quart_app"])

    with (
        patch("app.web._is_authenticated", return_value=True),
        patch("app.web.settings", SimpleNamespace(AVAILABLE_MODELS=["gemini-3.7-flash", "gemini-3.6-flash"])),
        patch("app.repos.daily_trivia.db.db_query", new_callable=AsyncMock, return_value=[]),
        patch(
            "app.repos.daily_trivia.get_delivery_status",
            new_callable=AsyncMock,
            return_value={"total_subscribed": 7, "sent_today": 3, "pending_today": 4},
        ) as delivery,
        patch(
            "app.repos.settings_repo.get_global_setting",
            new_callable=AsyncMock,
            side_effect=["on", "gemini-3.7-flash"],
        ),
    ):
        response = await web_module.quart_app.test_client().get("/api/admin/dailytrivia/stats")

    body = await response.get_json()
    assert response.status_code == 200
    delivery.assert_awaited_once()
    assert (body["total_subscribed"], body["sent_today"], body["pending_today"]) == (7, 3, 4)
    assert body["llm_models"] == [
        "gemini-primary",
        "gemini-economy",
        "gemini-3.7-flash",
        "gemini-3.6-flash",
    ]


async def test_admin_trivia_settings_validates_and_saves_direct_gemini_model() -> None:
    web_module = __import__("app.web", fromlist=["quart_app"])
    save_setting = AsyncMock(
        return_value=store.SettingsSnapshot(
            1, {"process:daily.trivia": {"models": ["gemini-3.7-flash"], "strategy": "sequential"}}
        )
    )

    with (
        patch("app.web._is_authenticated", return_value=True),
        patch("app.runtime_settings.processes.save_primary_model_at_revision", save_setting),
        patch(
            "app.providers.gemini.validate_gemini_chat_model_capability",
            new_callable=AsyncMock,
            return_value=GeminiModelValidationStatus.SUPPORTED,
        ) as validate,
    ):
        response = await web_module.quart_app.test_client().post(
            "/api/admin/dailytrivia/settings",
            json={"llm_model": "gemini-3.7-flash", "expected_revision": 0},
        )

    body = await response.get_json()
    assert response.status_code == 200
    assert body["success"] is True and body["llm_model"] == "gemini-3.7-flash"
    assert body["settings_revision"] == 1
    validate.assert_awaited_once_with("gemini-3.7-flash")
    save_setting.assert_awaited_once_with("daily.trivia", "gemini-3.7-flash", expected_revision=0, actor="admin")


async def test_admin_trivia_settings_rejects_invalid_model_id_without_remote_validation() -> None:
    web_module = __import__("app.web", fromlist=["quart_app"])
    save_setting = AsyncMock()
    validate = AsyncMock()

    with (
        patch("app.web._is_authenticated", return_value=True),
        patch("app.runtime_settings.processes.save_primary_model_at_revision", save_setting),
        patch("app.providers.gemini.validate_gemini_chat_model_capability", validate),
    ):
        response = await web_module.quart_app.test_client().post(
            "/api/admin/dailytrivia/settings",
            json={"llm_model": "not-a-gemini-model", "expected_revision": 0},
        )

    body = await response.get_json()
    assert response.status_code == 400
    assert body["success"] is False
    save_setting.assert_not_awaited()
    validate.assert_not_awaited()


@pytest.mark.parametrize(
    ("validation", "expected_status"),
    [
        (GeminiModelValidationStatus.UNSUPPORTED, 400),
        (GeminiModelValidationStatus.UNAVAILABLE, 503),
    ],
)
async def test_admin_trivia_settings_does_not_save_unvalidated_model(validation, expected_status) -> None:
    web_module = __import__("app.web", fromlist=["quart_app"])
    save_setting = AsyncMock()

    with (
        patch("app.web._is_authenticated", return_value=True),
        patch("app.runtime_settings.processes.save_primary_model_at_revision", save_setting),
        patch(
            "app.providers.gemini.validate_gemini_chat_model_capability",
            new_callable=AsyncMock,
            return_value=validation,
        ),
    ):
        response = await web_module.quart_app.test_client().post(
            "/api/admin/dailytrivia/settings",
            json={"llm_model": "gemini-does-not-exist", "expected_revision": 0},
        )

    body = await response.get_json()
    assert response.status_code == expected_status
    assert body["success"] is False
    assert "error" in body
    save_setting.assert_not_awaited()


def test_admin_question_parser_keeps_structured_fact_identity() -> None:
    web_module = __import__("app.web", fromlist=["_parse_admin_trivia_question"])
    parsed = web_module._parse_admin_trivia_question(
        {
            "id": 1,
            "topic": "История науки",
            "question": "Кто открыл пенициллин?",
            "options": ["Флеминг", "Пастер", "Кох", "Дженнер"],
            "correct_index": 0,
            "explanation": "Это сделал Александр Флеминг.",
            "identity": {
                "subject": "Пенициллин",
                "relation": "первооткрыватель",
                "answer": "устаревшее значение из формы",
            },
        },
        0,
    )

    assert parsed.identity is not None
    assert parsed.identity.subject == "пенициллин"
    assert parsed.identity.relation == "первооткрыватель"
    assert parsed.identity.answer == "флеминг"


async def test_get_puzzle_revision_reconstructs_the_immutable_snapshot(monkeypatch) -> None:
    identity = {
        "subject_norm": "пенициллин",
        "relation_norm": "первооткрыватель",
        "answer_norm": "александр флеминг",
        "identity_hash": "fact-hash",
    }

    async def fake_db_query(sql: str, params: tuple = (), conn=None):
        assert params == (91,)
        return [
            {
                **identity,
                "puzzle_date": date(2026, 8, 3),
                "revision_no": 4,
                "revision_id": 91,
                "status": "ready",
                "published_at": datetime(2026, 8, 3),
                "lane": "main",
                "position": 1,
                "topic": "Наука",
                "question": "Кто открыл пенициллин?",
                "options": ["Флеминг", "Пастер", "Кох", "Дженнер"],
                "correct_index": 0,
                "explanation": "Флеминг.",
            },
            {
                **identity,
                "puzzle_date": date(2026, 8, 3),
                "revision_no": 4,
                "revision_id": 91,
                "status": "ready",
                "published_at": datetime(2026, 8, 3),
                "lane": "super",
                "position": 1,
                "topic": "Наука",
                "question": "Сложная формулировка?",
                "options": ["Флеминг", "Пастер", "Кох", "Дженнер"],
                "correct_index": 0,
                "explanation": "Флеминг.",
            },
        ]

    monkeypatch.setattr(repo.db, "db_query", fake_db_query)

    puzzle = await repo.get_puzzle_revision(91)

    assert puzzle is not None
    assert puzzle.revision == 4
    assert puzzle.published_revision_id == 91
    assert len(puzzle.questions) == 1
    assert len(puzzle.super_questions) == 1
    assert puzzle.questions[0].identity.identity_hash == "fact-hash"


async def test_semantic_bank_audit_catches_nonlexical_paraphrase() -> None:
    authoring_module = importlib.import_module("app.games.daily_trivia_authoring")
    candidate = authoring_module.BankFact(
        identity=__import__("app.games.trivia_similarity", fromlist=["FactIdentity"]).FactIdentity.create(
            subject="лекарство, полученное из плесени",
            relation="имя учёного, обнаружившего антибактериальный эффект",
            answer="Александр Флеминг",
        ),
        question="Какой исследователь заметил действие плесени на бактерии?",
        lane="main",
        position=1,
    )
    historical = authoring_module.BankFact(
        identity=__import__("app.games.trivia_similarity", fromlist=["FactIdentity"]).FactIdentity.create(
            subject="пенициллин",
            relation="первооткрыватель",
            answer="Александр Флеминг",
        ),
        question="Кто открыл пенициллин?",
        puzzle_date=date(2026, 7, 1),
        lane="super",
        position=2,
    )
    router = AsyncMock()
    router.get_response.return_value = (
        '{"conflicts":[{"candidate_index":0,"bank_index":0,"confidence":0.99,'
        '"reason":"Обе формулировки спрашивают об открытии пенициллина"}]}',
        None,
    )

    conflicts = await authoring_module.audit_semantic_bank(
        [candidate],
        [historical],
        router=router,
        model_name="test-model",
    )

    assert len(conflicts) == 1
    assert conflicts[0].existing == historical
    assert conflicts[0].match.method == "semantic_bank_audit"


@pytest.mark.parametrize("response", [tag_error(ErrorCode.OVERLOADED, "Попробуйте позже"), "non-JSON output"])
async def test_semantic_bank_audit_identifies_provider_error(response: str) -> None:
    authoring_module = importlib.import_module("app.games.daily_trivia_authoring")
    candidate = authoring_module.BankFact(
        identity=_identified_question(1, "Новый объект", "свойство", "Новый ответ").identity,
        question="Новый вопрос?",
    )
    historical = authoring_module.BankFact(
        identity=_identified_question(1, "Старый объект", "свойство", "Старый ответ").identity,
        question="Старый вопрос?",
    )
    router = AsyncMock()
    router.get_response.return_value = (response, None)

    with pytest.raises(authoring_module.SemanticAuditUnavailableError):
        await authoring_module.audit_semantic_bank([candidate], [historical], router=router, model_name="test-model")


async def test_publication_uses_deterministic_checks_when_semantic_audit_unavailable() -> None:
    authoring_module = importlib.import_module("app.games.daily_trivia_authoring")
    main = [_identified_question(index, f"Объект {index}", "свойство", f"Ответ {index}") for index in range(1, 6)]
    super_questions = [
        _identified_question(index, f"Супер объект {index}", "свойство", f"Супер ответ {index}")
        for index in range(1, 4)
    ]
    published = object()
    with (
        patch("app.repos.daily_trivia.get_recent_bank_facts", new=AsyncMock(return_value=[])),
        patch(
            "app.games.daily_trivia_authoring.audit_semantic_bank",
            new=AsyncMock(side_effect=authoring_module.SemanticAuditUnavailableError("provider unavailable")),
        ),
        patch("app.repos.daily_trivia.publish_revision", new=AsyncMock(return_value=published)) as save,
    ):
        result = await authoring_module.publish_authored_day(
            date(2026, 9, 26), main=main, super_questions=super_questions, model_name="gemini-3.8-flash"
        )

    assert result is published
    save.assert_awaited_once()


async def test_publication_recovers_when_pairwise_semantic_judge_is_unavailable() -> None:
    authoring_module = importlib.import_module("app.games.daily_trivia_authoring")
    main = [_identified_question(index, f"Объект {index}", "свойство", f"Ответ {index}") for index in range(1, 6)]
    super_questions = [
        _identified_question(index, f"Супер объект {index}", "свойство", f"Супер ответ {index}")
        for index in range(1, 4)
    ]
    prior = SimpleNamespace(
        identity=_identified_question(1, "Объект 1", "свойство", "Исторический ответ").identity,
        question="Каково свойство объекта 1?",
        puzzle_date=date(2026, 9, 1),
        lane="main",
        position=1,
    )
    judge = AsyncMock(side_effect=authoring_module.SemanticAuditUnavailableError("provider unavailable"))
    with (
        patch("app.repos.daily_trivia.get_recent_bank_facts", new=AsyncMock(return_value=[prior])),
        patch("app.games.daily_trivia_authoring.audit_semantic_bank", new=AsyncMock(return_value=[])),
        patch("app.games.daily_trivia_authoring.build_semantic_judge", return_value=judge),
        patch("app.repos.daily_trivia.publish_revision", new=AsyncMock(return_value=object())) as save,
    ):
        await authoring_module.publish_authored_day(
            date(2026, 9, 26), main=main, super_questions=super_questions, model_name="gemini-3.8-flash"
        )

    judge.assert_awaited()
    save.assert_awaited_once()


def test_cutover_migration_preserves_every_result_before_today() -> None:
    migration = (
        Path(__file__).parents[1] / "scripts" / "migrations" / "066_reset_daily_trivia_from_2026_08_03.sql"
    ).read_text(encoding="utf-8")

    assert "cutoff_date CONSTANT DATE := DATE '2026-08-03'" in migration
    assert "DELETE FROM public.daily_trivia_results\n    WHERE puzzle_date >= cutoff_date" in migration
    assert "DELETE FROM public.daily_trivia_super_results\n    WHERE puzzle_date >= cutoff_date" in migration
    assert "WHERE puzzle_date < cutoff_date" not in migration
    assert "WHERE puzzle_date <= cutoff_date" not in migration


def test_question_bank_migration_unwraps_and_guards_legacy_json_scalars() -> None:
    migration = (Path(__file__).parents[1] / "scripts" / "migrations" / "065_daily_trivia_question_bank.sql").read_text(
        encoding="utf-8"
    )

    first_array_expansion = migration.index("jsonb_array_elements")
    questions_repair = migration.index("SET questions = (questions #>> '{}')::jsonb")
    super_repair = migration.index("SET super_questions = (super_questions #>> '{}')::jsonb")

    assert questions_repair < first_array_expansion
    assert super_repair < first_array_expansion
    assert migration.count("CASE WHEN jsonb_typeof(p.questions) = 'array' THEN p.questions ELSE '[]'::jsonb END") == 3
    assert (
        migration.count(
            "CASE WHEN jsonb_typeof(p.super_questions) = 'array' THEN p.super_questions ELSE '[]'::jsonb END"
        )
        == 3
    )
