"""Round-trip the production metrics writer/reader against migrated PostgreSQL."""

from datetime import date, datetime, timedelta

import pytest

from app.metrics import MetricsCollector, PerformanceMetrics
from app.repos.analytics import get_engagement_summary
from app.utils.time import get_kyiv_tz

pytestmark = pytest.mark.integration


async def _save_snapshot(collector, *, count, api_calls, model_usage):
    collector.daily_metrics[date.today().isoformat()] = PerformanceMetrics(
        request_count=count,
        total_response_time=1.5,
        api_calls=api_calls,
        model_usage=model_usage,
    )
    await collector._save_metrics_to_db()


async def _load():
    collector = MetricsCollector()
    await collector._load_metrics_from_db()
    return collector.metrics


async def test_single_snapshot_round_trip(db_conn):
    collector = MetricsCollector()
    await _save_snapshot(
        collector,
        count=10,
        api_calls={"gemini_streaming": 5},
        model_usage={"gemini-2.5-flash": 3},
    )
    loaded = await _load()
    assert loaded.request_count == 10
    assert loaded.total_response_time == pytest.approx(1.5)
    assert loaded.api_calls == {"gemini_streaming": 5}
    assert loaded.model_usage == {"gemini-2.5-flash": 3}
    row = await db_conn.fetchrow("SELECT api_calls, model_usage FROM metrics WHERE metric_date = CURRENT_DATE")
    assert isinstance(row["api_calls"], dict)
    assert isinstance(row["model_usage"], dict)
    assert collector.daily_metrics[date.today().isoformat()].request_count == 0


async def test_repeated_delta_saves_accumulate_jsonb_counters(db_conn):
    collector = MetricsCollector()
    await _save_snapshot(
        collector,
        count=5,
        api_calls={"gemini_streaming": 3, "tavily": 1},
        model_usage={"gemini-2.5-flash": 2, "gemini-3.1-flash-lite": 1},
    )
    await _save_snapshot(
        collector,
        count=7,
        api_calls={"gemini_streaming": 4, "gemini_search": 2},
        model_usage={"gemini-2.5-flash": 3},
    )
    loaded = await _load()
    assert loaded.request_count == 12
    assert loaded.total_response_time == pytest.approx(3.0)
    assert loaded.api_calls == {"gemini_streaming": 7, "gemini_search": 2, "tavily": 1}
    assert loaded.model_usage == {"gemini-2.5-flash": 5, "gemini-3.1-flash-lite": 1}


async def test_repeated_user_delta_saves_accumulate_model_usage(db_conn_with_user):
    collector = MetricsCollector()
    today = date.today().isoformat()
    for count in (2, 3):
        collector._user_daily[today][999999] = {
            "request_count": count,
            "model_usage": {"gemini-2.5-flash": count},
        }
        await _save_snapshot(
            collector,
            count=count,
            api_calls={"gemini_streaming": count},
            model_usage={"gemini-2.5-flash": count},
        )
    row = await db_conn_with_user.fetchrow(
        "SELECT request_count, model_usage FROM user_metrics WHERE user_id = $1 AND metric_date = CURRENT_DATE",
        999999,
    )
    assert row["request_count"] == 5
    assert row["model_usage"] == {"gemini-2.5-flash": 5}


async def test_delayed_user_metrics_update_streak_once_per_active_day(db_conn_with_user):
    collector = MetricsCollector()
    first = datetime.now(get_kyiv_tz()).date() - timedelta(days=3)
    for offset, count in [(0, 0), (0, 2), (0, 1), (1, 3), (2, 0), (3, 1)]:
        day = first + timedelta(days=offset)
        collector._user_daily[day.isoformat()][999999] = {"request_count": count, "model_usage": {"model": 1}}
        await collector._save_metrics_to_db()
    rows = await db_conn_with_user.fetch(
        "SELECT request_count, current_streak, longest_streak, model_usage FROM user_metrics "
        "WHERE user_id = 999999 AND metric_date BETWEEN $1 AND $2 ORDER BY metric_date",
        first,
        first + timedelta(days=3),
    )
    assert [tuple(row) for row in rows] == [
        (3, 1, 1, {"model": 3}),
        (3, 2, 2, {"model": 1}),
        (0, 0, 0, {"model": 1}),
        (1, 1, 1, {"model": 1}),
    ]
    summary = await get_engagement_summary(999999)
    assert summary["current_streak"] == 1
    assert summary["longest_streak"] == 2
    assert summary["total_requests_7d"] == 7
    assert summary["active_days_7d"] == 3


async def test_reader_aggregates_dates_and_ignores_old_rows(db_conn):
    today = await db_conn.fetchval("SELECT CURRENT_DATE")
    await db_conn.executemany(
        "INSERT INTO metrics (metric_date, request_count, api_calls, model_usage) VALUES ($1, $2, $3, $4)",
        [
            (today - timedelta(days=1), 5, {"gemini_streaming": 3}, {"gemini-2.5-flash": 2}),
            (today, 10, {"gemini_streaming": 7, "gemini_search": 1}, {"gemini-2.5-flash": 5}),
            (today - timedelta(days=31), 100, {"obsolete": 100}, {"obsolete": 100}),
        ],
    )
    loaded = await _load()
    assert loaded.request_count == 15
    assert loaded.api_calls == {"gemini_streaming": 10, "gemini_search": 1}
    assert loaded.model_usage == {"gemini-2.5-flash": 7}


async def test_empty_jsonb_objects_round_trip(db_conn):
    await _save_snapshot(MetricsCollector(), count=1, api_calls={}, model_usage={})
    loaded = await _load()
    assert loaded.request_count == 1
    assert loaded.api_calls == {}
    assert loaded.model_usage == {}


async def test_empty_delta_keeps_existing_jsonb_counters(db_conn):
    collector = MetricsCollector()
    await _save_snapshot(collector, count=2, api_calls={"gemini_streaming": 2}, model_usage={"gemini-2.5-flash": 2})
    await _save_snapshot(collector, count=1, api_calls={}, model_usage={})

    loaded = await _load()
    assert loaded.request_count == 3
    assert loaded.api_calls == {"gemini_streaming": 2}
    assert loaded.model_usage == {"gemini-2.5-flash": 2}


@pytest.mark.parametrize("legacy", [None, [1, 2, 3], "legacy"])
async def test_writer_replaces_non_object_legacy_counters_with_new_delta(db_conn, legacy):
    await db_conn.execute(
        "INSERT INTO metrics (metric_date, request_count, api_calls, model_usage) VALUES (CURRENT_DATE, 1, $1, $1)",
        legacy,
    )
    await _save_snapshot(
        MetricsCollector(), count=2, api_calls={"gemini_streaming": 2}, model_usage={"gemini-2.5-flash": 2}
    )

    loaded = await _load()
    assert loaded.request_count == 3
    assert loaded.api_calls == {"gemini_streaming": 2}
    assert loaded.model_usage == {"gemini-2.5-flash": 2}


@pytest.mark.parametrize("legacy", [None, [1, 2, 3], "legacy"])
async def test_writer_replaces_non_object_user_model_usage(db_conn_with_user, legacy):
    await db_conn_with_user.execute(
        "INSERT INTO user_metrics (user_id, metric_date, request_count, model_usage) VALUES (999999, CURRENT_DATE, 1, $1)",
        legacy,
    )
    collector = MetricsCollector()
    collector._user_daily[date.today().isoformat()][999999] = {
        "request_count": 2,
        "model_usage": {"gemini-2.5-flash": 2},
    }
    await _save_snapshot(collector, count=2, api_calls={}, model_usage={"gemini-2.5-flash": 2})

    row = await db_conn_with_user.fetchrow(
        "SELECT request_count, model_usage FROM user_metrics WHERE user_id = 999999 AND metric_date = CURRENT_DATE"
    )
    assert row["request_count"] == 3
    assert row["model_usage"] == {"gemini-2.5-flash": 2}


async def test_reader_skips_legacy_non_object_jsonb(db_conn):
    today = await db_conn.fetchval("SELECT CURRENT_DATE")
    await db_conn.executemany(
        "INSERT INTO metrics (metric_date, request_count, api_calls, model_usage) VALUES ($1, $2, $3, $4)",
        [
            (today - timedelta(days=1), 5, {"gemini_streaming": 3}, {"gemini-2.5-flash": 2}),
            (today - timedelta(days=2), 1, [1, 2, 3], "not_an_object"),
        ],
    )
    loaded = await _load()
    assert loaded.api_calls == {"gemini_streaming": 3}
    assert loaded.model_usage == {"gemini-2.5-flash": 2}
