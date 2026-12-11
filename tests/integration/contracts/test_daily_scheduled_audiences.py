"""Prepare synthetic puzzles; retain the real coordinator, clock selection, audience SQL and durable journal."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import broadcast_jobs
from app.games import crocodile_daily, daily_2048
from app.handlers import daily_2048 as sprint
from app.handlers import daily_crocodile as crocodile
from app.handlers import daily_trivia as trivia
from app.queue_contracts import AdmissionState, QueueAdmission
from app.repos import crocodile_daily as subscriptions
from app.repos import settings_repo

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

INSTANT = datetime(2098, 2, 9, 13, tzinfo=UTC)
DAY = INSTANT.date()
GAMES = ("2048", "trivia", "crocodile")


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return INSTANT.astimezone(tz)


@pytest.fixture
def daily_tick():
    async def run():
        await crocodile.check_daily_crocodile_jobs(SimpleNamespace(bot=object(), application=object()))

    return run


@pytest.mark.parametrize(
    "default,condition", [(game, "ready") for game in GAMES] + [("2048", "off"), ("trivia", "one_not_ready")]
)
async def test_due_game_jobs_remain_idempotent_and_local(contract_pool, monkeypatch, daily_tick, default, condition):
    for mod in (sprint, trivia, crocodile):
        monkeypatch.setattr(mod, "datetime", FixedDateTime)
    monkeypatch.setattr(settings_repo, "_cache", {})
    await settings_repo.set_global_setting("daily_game_mode", default)
    await settings_repo.set_global_setting(
        subscriptions.DAILY_DELIVERY_SETTING_KEY, "off" if condition == "off" else "on"
    )
    monkeypatch.setattr(daily_2048, "ensure_prepared_puzzles", AsyncMock())
    monkeypatch.setattr(
        sprint.repo,
        "get_puzzle",
        AsyncMock(return_value=SimpleNamespace(status="pending" if condition == "one_not_ready" else "ready")),
    )
    monkeypatch.setattr(trivia, "ensure_prepared_puzzles", AsyncMock())
    puzzle = subscriptions.DailyPuzzle(DAY, "еж", "дом", "ru", hints=["раз", "два", "три"])
    monkeypatch.setattr(crocodile_daily, "ensure_prepared_puzzles", AsyncMock(return_value=[puzzle]))
    monkeypatch.setattr(crocodile_daily, "active_daily_difficulties", AsyncMock(return_value=["easy"]))

    queued = []

    async def enqueue(owner, action, payload, *, idempotency_key, lane, summary):
        assert owner == 0 and action == "broadcast_delivery" and lane == "broadcast"
        assert idempotency_key == "broadcast:" + payload["batch_id"]
        queued.append(payload["batch_id"])
        return QueueAdmission(AdmissionState.ACCEPTED, idempotency_key)

    queue = SimpleNamespace(
        enqueue_job=enqueue, read_job=AsyncMock(return_value=None), read_job_by_operation=AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        broadcast_jobs,
        "service",
        broadcast_jobs.BroadcastService(
            queue=queue, bot_provider=Mock(side_effect=AssertionError("scheduling must not send Telegram messages"))
        ),
    )

    # 1–3 explicitly select each game; 4 inherits the admin default. 5 is at 13:00
    # local for discovery. 6 is not at 13:00, 7 is not due until 14:00, 8 was
    # delivered earlier this local day, 9 was sent this absolute puzzle date.
    rows = [(i + 1, True, "UTC", 13, game, None, None) for i, game in enumerate(GAMES)] + [
        (4, True, "UTC", 13, None, None, None),
        (5, False, "UTC", 13, None, None, None),
        (6, False, "America/Los_Angeles", 13, None, None, None),
        (7, True, "UTC", 14, None, None, None),
        (8, True, "UTC", 13, "2048", DAY, None),
        (9, True, "UTC", 13, "trivia", None, DAY),
    ]
    async with contract_pool.acquire() as conn, conn.transaction():
        for i, subscribed, tz, hour, game, local, effective in rows:
            await conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", i)
            await conn.execute("INSERT INTO chats(user_id,token_count,memory_epoch) VALUES($1,0,$2)", i, 100 + i)
            await conn.execute(
                """INSERT INTO crocodile_daily_preferences(user_id,is_subscribed,timezone,preferred_local_hour,daily_game,last_sent_local_date,last_sent_puzzle_date)
                   VALUES($1,$2,$3,$4,$5,$6,$7)""",
                i,
                subscribed,
                tz,
                hour,
                game,
                local,
                effective,
            )

    expected = {(game, "delivery", i + 1) for i, game in enumerate(GAMES)} | {
        (default, "delivery", 4),
        (default, "offer", 5),
    }
    if condition == "off":
        expected = set()
    elif condition == "one_not_ready":
        expected = {row for row in expected if row[0] != "2048"}

    async def journal():
        return await contract_pool.fetch(
            """SELECT b.operation_id,b.batch_id,b.channel,b.effective_date,b.scheduled,b.variant,b.mode,
                      r.recipient_id,r.privacy_epoch,r.schedule_key,r.state
               FROM broadcast_batches b JOIN broadcast_recipients r USING(batch_id)
               ORDER BY b.variant,b.mode,r.recipient_id"""
        )

    await daily_tick()
    first = await journal()
    assert {(r["variant"], r["mode"], r["recipient_id"]) for r in first} == expected
    assert len(first) == len(expected)
    assert all(
        r["channel"] == "daily_challenge"
        and r["effective_date"] == DAY
        and r["scheduled"]
        and r["schedule_key"]
        and r["state"] == "pending"
        and r["privacy_epoch"] == 100 + r["recipient_id"]
        for r in first
    )
    assert set(queued) == {str(r["batch_id"]) for r in first}
    first_admissions = list(queued)
    await daily_tick()
    assert await journal() == first
    assert queued == first_admissions
