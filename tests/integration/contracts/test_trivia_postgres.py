"""ST-09: immutable publication, result pins, rollback and score idempotence."""

import asyncio
from datetime import date, timedelta

import asyncpg
import pytest

from app.games.trivia_similarity import FactIdentity
from app.repos import daily_trivia as trivia

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
DAY = date(2026, 10, 9)


def questions(prefix, count):
    return [
        trivia.TriviaQuestion(
            id=index,
            topic="Science",
            question=f"{prefix} question {index}?",
            options=[f"answer {index}", "b", "c", "d"],
            correct_index=0,
            explanation="Controlled fact",
            identity=FactIdentity.create(
                subject=f"{prefix} subject {index}", relation="answer", answer=f"answer {index}"
            ),
        )
        for index in range(1, count + 1)
    ]


async def publish(prefix, *, expected_revision=0, conn=None):
    return await trivia.publish_revision(
        DAY,
        questions(prefix + " main", 5),
        questions(prefix + " super", 3),
        expected_revision=expected_revision,
        actor=prefix,
        conn=conn,
    )


@pytest.mark.parametrize("existing", [False, True], ids=["absent-day", "existing-day"])
async def test_concurrent_publish_has_one_complete_revision(contract_pool, db_conn, existing):
    if existing:
        await publish("seed")
    barrier = asyncio.Barrier(2)
    pids = set()

    async def contender(actor):
        async with contract_pool.acquire() as connection, connection.transaction():
            pids.add(await connection.fetchval("SELECT pg_backend_pid()"))
            await barrier.wait()
            return await publish(actor, expected_revision=int(existing), conn=connection)

    outcomes = await asyncio.gather(contender("left"), contender("right"), return_exceptions=True)
    assert len(pids) == 2
    winners = [result for result in outcomes if isinstance(result, trivia.DailyTriviaPuzzle)]
    assert len(winners) == 1
    assert sum(isinstance(result, trivia.RevisionConflictError) for result in outcomes) == 1
    winner = winners[0]
    assert winner.revision == int(existing) + 1
    assert await db_conn.fetchval("SELECT count(*) FROM daily_trivia_puzzle_revisions") == int(existing) + 1
    lanes = await db_conn.fetch(
        "SELECT lane, count(*) AS count FROM daily_trivia_question_occurrences WHERE revision_id=$1 GROUP BY lane ORDER BY lane",
        winner.published_revision_id,
    )
    assert [tuple(row) for row in lanes] == [("main", 5), ("super", 3)]
    snapshot = await trivia.get_puzzle_revision(winner.published_revision_id)
    assert [question.question for question in snapshot.questions] == [
        question.question for question in winner.questions
    ]
    assert [question.question for question in snapshot.super_questions] == [
        question.question for question in winner.super_questions
    ]
    assert await db_conn.fetchval("SELECT count(*) FROM daily_trivia_facts") == 8 * (int(existing) + 1)


async def test_existing_main_and_super_results_keep_original_snapshot(db_conn):
    await db_conn.execute("INSERT INTO users(user_id) VALUES(81001)")
    first = await publish("original")
    main = await trivia.get_or_create_result(81001, DAY)
    second = await publish("replacement", expected_revision=1)
    super_result = await trivia.get_or_create_super_result(81001, DAY, puzzle_revision_id=second.published_revision_id)
    reread = await trivia.get_or_create_result(81001, DAY, puzzle_revision_id=second.published_revision_id)
    assert (
        main.puzzle_revision_id
        == reread.puzzle_revision_id
        == super_result.puzzle_revision_id
        == first.published_revision_id
    )
    old = await trivia.get_puzzle_revision(main.puzzle_revision_id)
    assert old.questions[0].question == "original main question 1?"
    assert old.super_questions[0].question == "original super question 1?"
    assert (await trivia.get_puzzle(DAY)).questions[0].question == "replacement main question 1?"


async def test_publication_failure_rolls_back_bank_and_projection(db_conn):
    first = await publish("original")
    await db_conn.execute("""
        CREATE FUNCTION reject_contract_publication() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'controlled publication failure'; END $$;
        CREATE TRIGGER reject_contract_publication BEFORE UPDATE ON daily_trivia_puzzles
        FOR EACH ROW EXECUTE FUNCTION reject_contract_publication();
    """)
    with pytest.raises(asyncpg.RaiseError, match="controlled publication failure"):
        await publish("failed", expected_revision=1)
    assert (await trivia.get_puzzle(DAY)).published_revision_id == first.published_revision_id
    for table, count in [
        ("daily_trivia_facts", 8),
        ("daily_trivia_question_variants", 8),
        ("daily_trivia_puzzle_revisions", 1),
        ("daily_trivia_question_occurrences", 8),
    ]:
        assert await db_conn.fetchval(f"SELECT count(*) FROM {table}") == count


@pytest.mark.parametrize("completion_status", ["completed", "active"], ids=["explicit-status", "default-status"])
async def test_super_completion_replay_does_not_add_score_twice(db_conn, completion_status):
    await db_conn.execute("INSERT INTO users(user_id) VALUES(81001)")
    await publish("original")
    await trivia.get_or_create_result(81001, DAY)
    await trivia.get_or_create_super_result(81001, DAY)
    await db_conn.execute("UPDATE daily_trivia_results SET final_score=100, status='completed'")
    args = {
        "delta_score": 30,
        "correct_count": 3,
        "elapsed_ms": 1000,
        "answers": [{"answer": 0}],
        "status": completion_status,
        "finished": True,
    }
    await trivia.update_super_result_answer(81001, DAY, **args)
    await trivia.update_super_result_answer(81001, DAY, **args)
    row = await db_conn.fetchrow("SELECT final_score, super_delta, super_correct FROM daily_trivia_results")
    assert tuple(row) == (130, 30, 3)


async def test_late_active_answer_cannot_reopen_completed_super_game(db_conn):
    await db_conn.execute("INSERT INTO users(user_id) VALUES(81001)")
    await publish("original")
    await trivia.get_or_create_result(81001, DAY)
    await trivia.get_or_create_super_result(81001, DAY)
    await db_conn.execute("UPDATE daily_trivia_results SET final_score=100, status='completed'")
    completed = await trivia.update_super_result_answer(
        81001,
        DAY,
        delta_score=30,
        correct_count=3,
        elapsed_ms=1000,
        answers=[{"answer": 0}],
        status="completed",
        finished=True,
    )
    late = await trivia.update_super_result_answer(
        81001, DAY, delta_score=10, correct_count=1, elapsed_ms=10, answers=[], status="active", finished=False
    )
    assert late.status == "completed" and late.delta_score == completed.delta_score == 30
    assert late.finished_at == completed.finished_at


async def test_concurrent_super_completions_apply_only_winning_delta(db_conn):
    await db_conn.execute("INSERT INTO users(user_id) VALUES(81001)")
    await publish("original")
    await trivia.get_or_create_result(81001, DAY)
    await trivia.get_or_create_super_result(81001, DAY)
    await db_conn.execute("UPDATE daily_trivia_results SET final_score=100, status='completed'")
    barrier = asyncio.Barrier(2)

    async def finish(delta):
        await barrier.wait()
        return await trivia.update_super_result_answer(
            81001,
            DAY,
            delta_score=delta,
            correct_count=3,
            elapsed_ms=1000,
            answers=[{"delta": delta}],
            status="completed",
            finished=True,
        )

    results = await asyncio.gather(finish(30), finish(40))
    assert results[0].delta_score == results[1].delta_score
    winner = results[0].delta_score
    assert winner in {30, 40}
    row = await db_conn.fetchrow("SELECT final_score,super_delta FROM daily_trivia_results")
    assert tuple(row) == (100 + winner, winner)


async def test_super_completion_score_failure_rolls_back_finished_transition(db_conn):
    await db_conn.execute("INSERT INTO users(user_id) VALUES(81001)")
    await publish("original")
    await trivia.get_or_create_result(81001, DAY)
    await trivia.get_or_create_super_result(81001, DAY)
    await db_conn.execute("UPDATE daily_trivia_results SET final_score=100, status='completed'")
    await db_conn.execute("""
        CREATE FUNCTION reject_contract_score() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'controlled score failure'; END $$;
        CREATE TRIGGER reject_contract_score BEFORE UPDATE ON daily_trivia_results
        FOR EACH ROW EXECUTE FUNCTION reject_contract_score();
    """)
    with pytest.raises(asyncpg.RaiseError, match="controlled score failure"):
        await trivia.update_super_result_answer(
            81001,
            DAY,
            delta_score=30,
            correct_count=3,
            elapsed_ms=1000,
            answers=[{"answer": 0}],
            status="completed",
            finished=True,
        )
    super_row = await db_conn.fetchrow("SELECT status,delta_score,finished_at,answers FROM daily_trivia_super_results")
    assert tuple(super_row) == ("active", 0, None, [])
    assert await db_conn.fetchval("SELECT final_score FROM daily_trivia_results") == 100


async def test_answer_submission_keeps_pinned_questions_after_republication(db_conn):
    await db_conn.execute("INSERT INTO users(user_id) VALUES(81001)")
    original = await publish("original")
    await trivia.get_or_create_result(81001, DAY)
    replacement_main = [
        trivia.TriviaQuestion(**{**question.__dict__, "correct_index": 1})
        for question in questions("replacement main", 5)
    ]
    await trivia.publish_revision(
        DAY, replacement_main, questions("replacement super", 3), expected_revision=1, actor="replacement"
    )
    accepted = await trivia.submit_answer(81001, DAY, question_index=0, selected_index=0, elapsed_ms=7500)
    assert accepted.result.puzzle_revision_id == original.published_revision_id
    assert accepted.result.final_score == 250
    assert accepted.result.answers[0]["is_correct"] is True
    displayed = await trivia.get_result_puzzle(accepted.result, DAY)
    assert displayed.questions[0].question == "original main question 1?"


async def test_concurrent_answer_replay_counts_once_and_completed_main_never_reopens(db_conn):
    await db_conn.execute("INSERT INTO users(user_id) VALUES(81001)")
    await publish("original")
    barrier = asyncio.Barrier(2)

    async def answer_first():
        await barrier.wait()
        return await trivia.submit_answer(81001, DAY, question_index=0, selected_index=0, elapsed_ms=7500)

    replies = await asyncio.gather(answer_first(), answer_first())
    assert sorted(reply.applied for reply in replies) == [False, True]
    first = await trivia.get_result_if_exists(81001, DAY)
    assert first.correct_count == 1 and first.final_score == 250 and len(first.answers) == 1
    with pytest.raises(trivia.TriviaSubmissionError, match="answer_out_of_order"):
        await trivia.submit_answer(81001, DAY, question_index=4, selected_index=0, elapsed_ms=7500)
    for index in range(1, 5):
        await trivia.submit_answer(81001, DAY, question_index=index, selected_index=0, elapsed_ms=7500)
    late = await trivia.submit_answer(81001, DAY, question_index=3, selected_index=1, elapsed_ms=1)
    assert late.already_completed and not late.applied
    final = await trivia.get_result_if_exists(81001, DAY)
    assert final.status == "completed" and final.current_question == 5
    assert final.correct_count == 5 and final.final_score == 1250 and len(final.answers) == 5
    assert await db_conn.fetchval("SELECT jsonb_typeof(answers) FROM daily_trivia_results") == "array"


async def test_invalid_first_answer_rolls_back_creation_of_ranked_result(db_conn):
    await db_conn.execute("INSERT INTO users(user_id) VALUES(81001)")
    await publish("original")
    with pytest.raises(trivia.TriviaSubmissionError, match="invalid_answer_index"):
        await trivia.submit_answer(81001, DAY, question_index=0, selected_index=99, elapsed_ms=1)
    assert await trivia.get_result_if_exists(81001, DAY) is None


async def test_authoritative_super_completion_is_atomic_and_replay_safe(db_conn):
    await db_conn.execute("INSERT INTO users(user_id) VALUES(81001)")
    await publish("original")
    for index in range(5):
        await trivia.submit_answer(81001, DAY, question_index=index, selected_index=0, elapsed_ms=7500)
    for index in range(2):
        await trivia.submit_answer(81001, DAY, question_index=index, selected_index=0, elapsed_ms=7500, is_super=True)
    await db_conn.execute("""
        CREATE FUNCTION reject_new_contract_score() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'controlled authoritative score failure'; END $$;
        CREATE TRIGGER reject_new_contract_score BEFORE UPDATE ON daily_trivia_results
        FOR EACH ROW EXECUTE FUNCTION reject_new_contract_score();
    """)
    with pytest.raises(asyncpg.RaiseError, match="controlled authoritative score failure"):
        await trivia.submit_answer(81001, DAY, question_index=2, selected_index=0, elapsed_ms=7500, is_super=True)
    partial = await trivia.get_super_result_if_exists(81001, DAY)
    assert partial.status == "active" and partial.delta_score == 1000 and len(partial.answers) == 2
    assert (await trivia.get_result_if_exists(81001, DAY)).final_score == 1250
    await db_conn.execute("DROP TRIGGER reject_new_contract_score ON daily_trivia_results")
    barrier = asyncio.Barrier(2)

    async def finish():
        await barrier.wait()
        return await trivia.submit_answer(
            81001, DAY, question_index=2, selected_index=0, elapsed_ms=7500, is_super=True
        )

    replies = await asyncio.gather(finish(), finish())
    assert sorted(reply.applied for reply in replies) == [False, True]
    final = await trivia.get_result_if_exists(81001, DAY)
    assert final.final_score == 2750 and final.super_delta == 1500 and final.super_correct == 3
    assert await db_conn.fetchval("SELECT jsonb_typeof(answers) FROM daily_trivia_super_results") == "array"


async def test_legacy_completed_main_starts_super_on_legacy_snapshot(db_conn):
    await db_conn.execute("INSERT INTO users(user_id) VALUES(81001)")
    original = await publish("original")
    await trivia.get_or_create_result(81001, DAY)
    await db_conn.execute("UPDATE daily_trivia_puzzle_revisions SET actor='legacy_import'")
    await db_conn.execute(
        "UPDATE daily_trivia_results SET status='completed', puzzle_revision_id=NULL, final_score=1000"
    )
    await publish("replacement", expected_revision=1)
    accepted = await trivia.submit_answer(
        81001,
        DAY,
        question_index=0,
        selected_index=0,
        elapsed_ms=7500,
        puzzle_revision_id=original.published_revision_id,
        is_super=True,
    )
    assert accepted.result.puzzle_revision_id == original.published_revision_id
    assert accepted.result.delta_score == 500


@pytest.mark.parametrize("super_round", [False, True], ids=["main", "super"])
async def test_contended_result_open_reads_the_winning_pin(contract_pool, db_conn, super_round):
    await db_conn.execute("INSERT INTO users(user_id) VALUES(81001),(81002)")
    first = await publish("first")
    second = await publish("second", expected_revision=1)
    read = trivia.get_super_result_if_exists if super_round else trivia.get_result_if_exists
    open_result = trivia.get_or_create_super_result if super_round else trivia.get_or_create_result
    assert await read(81001, DAY) is None

    async with contract_pool.acquire() as other, asyncio.TaskGroup() as group:
        writer_pid = await db_conn.fetchval("SELECT pg_backend_pid()")
        other_pid = await other.fetchval("SELECT pg_backend_pid()")
        async with db_conn.transaction():
            winner = await open_result(81001, DAY, puzzle_revision_id=first.published_revision_id, conn=db_conn)
            pending = group.create_task(
                open_result(81001, DAY, puzzle_revision_id=second.published_revision_id, conn=other)
            )
            async with asyncio.timeout(8):
                while not await db_conn.fetchval("SELECT $1::int = ANY(pg_blocking_pids($2))", writer_pid, other_pid):
                    await asyncio.sleep(0.01)

    assert winner.puzzle_revision_id == first.published_revision_id
    assert pending.result() == winner == await read(81001, DAY)
    assert await read(81002, DAY) is None


async def test_player_results_preserve_each_independent_lane(db_conn):
    await db_conn.execute("INSERT INTO users(user_id) VALUES(81001),(81002),(81003),(81004)")
    original = await publish("first-pair")
    await publish("replacement-pair", expected_revision=1)
    for offset in range(4):
        uid = 81001 + offset
        if offset & 1:
            await trivia.get_or_create_result(uid, DAY, puzzle_revision_id=original.published_revision_id)
        if offset & 2:
            await trivia.get_or_create_super_result(uid, DAY, puzzle_revision_id=original.published_revision_id)
        expected = (await trivia.get_result_if_exists(uid, DAY), await trivia.get_super_result_if_exists(uid, DAY))
        assert await trivia.get_player_results(uid, DAY) == expected
        assert await trivia.get_player_results(uid, DAY + timedelta(days=1)) == (None, None)
    for table in ("daily_trivia_results", "daily_trivia_super_results"):
        assert await db_conn.fetchval(f"SELECT count(*) FROM {table}") == 2


async def test_signed_reload_during_bonus_completion_is_one_snapshot(db_conn, monkeypatch):
    from app import web_miniapp
    from app.repos import crocodile_daily
    from app.web import quart_app
    from tests.factories import make_valid_init_data

    uid = 81001
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    original = await publish("signed-pair")
    for index, (choice, ms) in enumerate(((0, 0), (0, 7500), (1, 18000), (0, 15000), (0, 25500))):
        await trivia.submit_answer(uid, DAY, question_index=index, selected_index=choice, elapsed_ms=ms)
    for index, (choice, ms) in enumerate(((1, 0), (0, 7500))):
        await trivia.submit_answer(uid, DAY, question_index=index, selected_index=choice, elapsed_ms=ms, is_super=True)

    monkeypatch.setattr(crocodile_daily, "today_puzzle_date", lambda: DAY)
    monkeypatch.setattr(web_miniapp, "get_bot", lambda: None)
    header = {"X-TG-INIT-DATA": make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user_id=uid)}
    endpoint = "/webapp/api/miniapp/trivia"
    sampled, resume = asyncio.Event(), asyncio.Event()
    original_query = trivia.db.db_query

    async def after_first_result_read(sql, params=(), *args, **kwargs):
        rows = await original_query(sql, params, *args, **kwargs)
        if not sampled.is_set() and "FROM public.daily_trivia_results" in sql and params == (uid, DAY):
            sampled.set()
            await resume.wait()
        return rows

    monkeypatch.setattr(trivia.db, "db_query", after_first_result_read)
    async with asyncio.TaskGroup() as group:
        pending = group.create_task(quart_app.test_client().get(endpoint + "/today", headers=header))
        try:
            async with asyncio.timeout(5):
                await sampled.wait()
                done = await quart_app.test_client().post(
                    endpoint + "/submit_super_answer",
                    headers=header,
                    json={
                        "question_index": 2,
                        "selected_index": 1,
                        "elapsed_ms": 15000,
                        "revision_id": original.published_revision_id,
                    },
                )
                assert done.status_code == 200 and not (await done.get_json())["already_completed"]
        finally:
            resume.set()

    async def state(response):
        assert response.status_code == 200
        payload = await response.get_json()
        main, bonus = payload["user_result"], payload["user_super_result"]
        return main["final_score"], main["super_delta"], bonus["status"], bonus["delta_score"]

    assert await state(pending.result()) == (950, None, "active", -100)
    assert await state(await quart_app.test_client().get(endpoint + "/today", headers=header)) == (
        450,
        -500,
        "completed",
        -500,
    )
