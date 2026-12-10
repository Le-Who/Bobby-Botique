from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app import web, web_miniapp
from app.database import db_manager
from app.games.trivia_similarity import FactIdentity
from app.repos import daily_trivia as repo
from tests.factories import make_valid_init_data

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


def _lanes(revision):
    return [
        [
            repo.TriviaQuestion(
                i,
                f"Тема {lane}",
                f"Вопрос «{revision}:{lane}:{i}»?",
                ["Один", "Два", "Три", "Четыре"],
                i % 4,
                "Строка 1\nСтрока 2",
                FactIdentity.create(subject=f"{revision} {lane} {i}", relation="тип", answer="факт"),
            )
            for i in range(1, size + 1)
        ]
        for lane, size in (("main", 5), ("super", 3))
    ]


def _public(q):
    return {
        "id": q.id,
        "topic": q.topic,
        "question": q.question,
        "options": q.options,
        "correct_index": q.correct_index,
        "explanation": q.explanation,
    }


async def test_persisted_admin_current_and_player_pinned_views_have_locked_field_sets(db_conn, monkeypatch):
    day = date(2031, 3, 22)
    uid, revoked = 721911, 721912
    signing = SimpleNamespace(ADMIN_SECRET="fixture-admin", ADMIN_ID=88, TELEGRAM_BOT_TOKEN="fixture-signing")
    monkeypatch.setattr(web, "settings", signing)
    monkeypatch.setattr(web_miniapp, "settings", signing)
    monkeypatch.setattr("app.repos.crocodile_daily.today_puzzle_date", lambda: day)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,0)", uid, revoked)
    old_lanes, new_lanes = _lanes(1), _lanes(2)
    old = await repo.publish_revision(day, *old_lanes)
    await repo.get_or_create_result(uid, day, puzzle_revision_id=old.published_revision_id)
    new = await repo.publish_revision(day, *new_lanes, expected_revision=old.revision)
    legacy = await repo.save_puzzle(day - timedelta(days=1), [repo.TriviaQuestion(9, "x", "?", [], 0, "")])
    assert legacy is not None

    client = web.quart_app.test_client()
    admin_url, player_url = "/api/admin/dailytrivia", "/webapp/api/miniapp/trivia/today"
    signed = make_valid_init_data(signing.TELEGRAM_BOT_TOKEN, user_id=uid)
    assert (await client.get(admin_url, headers={"Authorization": f"tma {signed}"})).status_code == 401
    denied = await client.get(
        player_url, headers={"X-TG-INIT-DATA": make_valid_init_data(signing.TELEGRAM_BOT_TOKEN, user_id=revoked)}
    )
    assert denied.status_code == 403 and (await denied.get_json()) == {"error": "Access revoked"}

    admin = await client.get(admin_url, headers={"X-Auth-Token": signing.ADMIN_SECRET})
    assert admin.status_code == 200
    calendar = (await admin.get_json())["puzzles"]
    by_day = {p["date"]: p for p in calendar}
    editable = by_day[day.isoformat()]
    assert editable["published_revision_id"] == new.published_revision_id and editable["readiness"]["publishable"]
    assert by_day[(day - timedelta(days=1)).isoformat()]["questions"][0]["identity"] is None
    assert by_day[(day + timedelta(days=1)).isoformat()]["questions"] == []
    stored = await db_conn.fetchrow(
        "SELECT questions,super_questions FROM daily_trivia_puzzles WHERE puzzle_date=$1", day
    )
    for key, questions in zip(("questions", "super_questions"), new_lanes, strict=True):
        assert stored[key] == editable[key]
        for row, question in zip(stored[key], questions, strict=True):
            fact = question.identity
            assert row == {
                **_public(question),
                "identity": {
                    "subject": fact.subject,
                    "relation": fact.relation,
                    "answer": fact.answer,
                    "identity_hash": fact.identity_hash,
                },
            }

    for headers, selected, revision in (({}, new_lanes, new), ({"X-TG-INIT-DATA": signed}, old_lanes, old)):
        response = await client.get(player_url, headers=headers)
        assert response.status_code == 200
        body = await response.get_json()
        assert body["revision_id"] == revision.published_revision_id
        assert bool(body["user_result"]) is bool(headers) and body["user_super_result"] is None
        for key, questions in zip(("questions", "super_questions"), selected, strict=True):
            assert body[key] == [_public(question) for question in questions]
