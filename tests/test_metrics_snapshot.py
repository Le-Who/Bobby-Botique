"""Tests for the metrics snapshot race condition fix.

Validates that:
1. Events arriving during DB I/O are NOT lost (atomic snapshot+reset).
2. DB failure triggers compensating re-add of snapshot values.
3. Per-user metrics are also atomically snapshotted.
"""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from app.utils import time as time_utils


@pytest.fixture
def metrics_collector():
    """Create a fresh MetricsCollector for testing."""
    from app.metrics import MetricsCollector

    collector = MetricsCollector()
    collector.running = False
    return collector


class TestMetricsSnapshotAtomicity:
    """Test that snapshot-then-reset is atomic under the lock."""

    async def test_retry_previous_day_before_computing_next_streak(self, metrics_collector):
        today = datetime.now(time_utils.get_kyiv_tz()).date()
        yesterday = today - timedelta(days=1)
        for day in (yesterday, today):
            metrics_collector._user_daily[day.isoformat()][1] = {"request_count": 1, "model_usage": {}}
        metrics_collector.daily_metrics[today.isoformat()].cache_hits = 1
        with (
            patch("app.metrics.db.db_execute_many", side_effect=[OSError(), None, None]) as write,
            patch("app.metrics.db.db_query") as save_global,
        ):
            await metrics_collector._save_metrics_to_db()
            save_global.assert_awaited_once()
            assert save_global.await_args.args[1][5] == 1
            await metrics_collector._save_metrics_to_db()
            save_global.assert_awaited_once()
        assert [call.args[1][0][1] for call in write.await_args_list] == [yesterday, yesterday, today]
        assert not metrics_collector._user_daily

    @pytest.mark.parametrize("failure", [None, OSError, asyncio.CancelledError])
    async def test_only_unwritten_user_deltas_survive_a_flush(self, metrics_collector, failure):
        today = datetime.now(time_utils.get_kyiv_tz()).date().isoformat()
        for uid in range(1, 101):
            await metrics_collector.record_model_response("model", user_id=uid)

        async def write(_sql, batch):
            assert len(batch) == 100
            await metrics_collector.record_model_response("model", user_id=1)
            metrics_collector._drain_events()
            if failure:
                raise failure()

        with patch("app.metrics.db.db_execute_many", side_effect=write) as save:
            if failure is asyncio.CancelledError:
                with pytest.raises(asyncio.CancelledError):
                    await metrics_collector._save_metrics_to_db()
            else:
                await metrics_collector._save_metrics_to_db()
        save.assert_awaited_once()
        pending = metrics_collector._user_daily[today]
        assert len(pending) == (100 if failure else 1)
        assert sum(row["model_usage"]["model"] for row in pending.values()) == (101 if failure else 1)

    @pytest.mark.parametrize("timestamp", ["2026-11-14T21:36:11+02:00", "2026-11-14T21:36:11"])
    async def test_error_flush_preserves_occurrence_time(self, metrics_collector, timestamp):
        occurred_at = datetime.fromisoformat("2026-11-14T21:36:11+02:00")
        metrics_collector.error_log.append(
            {"timestamp": timestamp, "type": "Synthetic", "message": "failure", "request_id": "test"}
        )
        with (
            patch("app.metrics.db.db_query", new_callable=AsyncMock),
            patch("app.metrics.db.db_execute_many", new_callable=AsyncMock) as execute_many,
        ):
            await metrics_collector._save_metrics_day(occurred_at.date())
        query, rows = execute_many.await_args.args
        assert rows == [("Synthetic", "failure", "test", occurred_at)]
        assert "created_at" in query
        assert metrics_collector.error_log[-1]["saved"] is True

    @pytest.mark.asyncio
    async def test_events_during_db_write_are_preserved(self, metrics_collector):
        """Core race condition test: events arriving during DB I/O must survive."""
        today = datetime.now(time_utils.get_kyiv_tz()).date().isoformat()

        metrics_collector.daily_metrics[today].request_count = 5
        metrics_collector.daily_metrics[today].total_response_time = 2.5
        metrics_collector.daily_metrics[today].cache_hits = 3

        db_write_started = asyncio.Event()
        db_write_done = asyncio.Event()

        original_db_query = AsyncMock()

        async def slow_db_query(*args, **kwargs):
            db_write_started.set()
            await db_write_done.wait()
            return await original_db_query(*args, **kwargs)

        with patch("app.metrics.db.db_query", side_effect=slow_db_query):
            with patch("app.metrics.db.db_execute_many", new_callable=AsyncMock):
                save_task = asyncio.create_task(metrics_collector._save_metrics_to_db())

                await asyncio.wait_for(db_write_started.wait(), timeout=2.0)

                metrics_collector.daily_metrics[today].request_count += 3
                metrics_collector.daily_metrics[today].total_response_time += 1.0
                metrics_collector.daily_metrics[today].cache_hits += 2

                summary = await metrics_collector.get_metrics_summary(include_traffic=False)
                db_write_done.set()
                await asyncio.wait_for(save_task, timeout=2.0)

        assert summary["daily_metrics"][today]["requests"] == 8
        daily = metrics_collector.daily_metrics[today]
        assert daily.request_count == 3, f"Expected 3 (events during save), got {daily.request_count}"
        assert daily.total_response_time == 1.0
        assert daily.cache_hits == 2

    @pytest.mark.asyncio
    async def test_db_failure_compensates(self, metrics_collector):
        """If DB write fails, snapshot values must be re-added to live counters."""
        today = datetime.now(time_utils.get_kyiv_tz()).date().isoformat()

        metrics_collector.daily_metrics[today].request_count = 10
        metrics_collector.daily_metrics[today].error_count = 2
        metrics_collector.daily_metrics[today].cache_misses = 5
        metrics_collector.daily_metrics[today].api_calls["gemini"] = 7
        metrics_collector.daily_metrics[today].model_usage["flash"] = 4

        with patch("app.metrics.db.db_query", side_effect=Exception("DB down")):
            await metrics_collector._save_metrics_to_db()

        daily = metrics_collector.daily_metrics[today]
        assert daily.request_count == 10, f"Expected 10 (compensated), got {daily.request_count}"
        assert daily.error_count == 2
        assert daily.cache_misses == 5
        assert daily.api_calls.get("gemini") == 7
        assert daily.model_usage.get("flash") == 4

    @pytest.mark.asyncio
    async def test_request_activity_does_not_issue_per_user_queries(self, metrics_collector):
        from datetime import date

        day = date.today().isoformat()
        for uid in range(1, 101):
            metrics_collector._user_daily[day][uid]["request_count"] = 1
        metrics_collector.daily_metrics[day].request_count = 100
        with (
            patch("app.metrics.db.db_query", AsyncMock(return_value=[])) as query,
            patch("app.metrics.db.db_execute_many", AsyncMock()) as batch,
        ):
            await metrics_collector._save_metrics_to_db()
        query.assert_awaited_once()
        batch.assert_awaited_once()
        assert len(batch.await_args.args[1]) == 100

    @pytest.mark.asyncio
    async def test_per_user_metrics_atomically_snapshotted(self, metrics_collector):
        """Per-user metrics must be snapshotted and reset together with daily metrics."""
        today = datetime.now(time_utils.get_kyiv_tz()).date().isoformat()

        metrics_collector._user_daily[today][42]["request_count"] = 8
        metrics_collector._user_daily[today][42]["model_usage"]["gemini-flash"] = 6
        metrics_collector.daily_metrics[today].request_count = 8

        with (
            patch("app.metrics.db.db_query", new_callable=AsyncMock),
            patch("app.metrics.db.db_execute_many", new_callable=AsyncMock) as execute_many,
        ):
            await metrics_collector._save_metrics_to_db()

        user_data = metrics_collector._user_daily[today][42]
        assert user_data["request_count"] == 0, f"Expected 0 (reset after save), got {user_data['request_count']}"
        assert user_data["model_usage"] == {}
        assert execute_many.await_count == 1
        per_user_sql = execute_many.await_args.args[0]
        assert "INSERT INTO public.users" not in per_user_sql
        assert "FROM public.users AS app_user" in per_user_sql
        assert "WHERE app_user.user_id = $1" in per_user_sql

    @pytest.mark.asyncio
    async def test_queued_metrics_never_recreate_erased_user(self, metrics_collector):
        """A pre-erasure snapshot may flush later but must not recreate users."""
        today = datetime.now(time_utils.get_kyiv_tz()).date().isoformat()
        metrics_collector._user_daily[today][404]["request_count"] = 1
        metrics_collector.daily_metrics[today].request_count = 1

        with (
            patch("app.metrics.db.db_query", new_callable=AsyncMock),
            patch("app.metrics.db.db_execute_many", new_callable=AsyncMock) as execute_many,
        ):
            await metrics_collector._save_metrics_to_db()

        all_sql = "\n".join(call.args[0] for call in execute_many.await_args_list)
        assert "INSERT INTO public.users" not in all_sql
        assert "INSERT INTO user_metrics" in all_sql
        assert "FROM public.users AS app_user" in all_sql

    @pytest.mark.asyncio
    async def test_per_user_db_failure_compensates(self, metrics_collector):
        """Per-user metrics must be restored on DB write failure."""
        today = datetime.now(time_utils.get_kyiv_tz()).date().isoformat()

        metrics_collector._user_daily[today][99]["request_count"] = 5
        metrics_collector._user_daily[today][99]["model_usage"]["flash"] = 3
        metrics_collector.daily_metrics[today].request_count = 5

        call_count = 0

        async def selective_fail(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return None
            raise Exception("User metrics write failed")

        with (
            patch("app.metrics.db.db_query", side_effect=selective_fail),
            patch("app.metrics.db.db_execute_many", side_effect=Exception("Batch insert failed")),
        ):
            await metrics_collector._save_metrics_to_db()

        user_data = metrics_collector._user_daily[today][99]
        assert user_data["request_count"] == 5
        assert user_data["model_usage"].get("flash") == 3

        assert metrics_collector.daily_metrics[today].request_count == 0

    @pytest.mark.asyncio
    async def test_api_only_interval_is_persisted(self, metrics_collector):
        instant = datetime(2026, 10, 23, 23, 59, 59, 999000, tzinfo=time_utils.get_kyiv_tz())
        event_day = instant.date()
        with (
            patch("app.metrics.datetime", wraps=datetime) as clock,
            patch("app.metrics.db.db_query", new_callable=AsyncMock) as query,
            patch("app.metrics.db.db_execute_many", new_callable=AsyncMock) as execute_many,
        ):
            clock.now.side_effect = lambda tz: instant.astimezone(tz)
            await metrics_collector.record_api_call("gemini", "flash", request_id="test", user_id=42)
            instant += timedelta(milliseconds=2)
            await metrics_collector._save_metrics_to_db()
        assert query.await_count == 2
        assert [entry.args[1][0] for entry in query.await_args_list] == [event_day, event_day]
        assert query.await_args_list[0].args[1][7] == {"gemini": 1}
        assert query.await_args_list[1].args[1][2] == 1
        assert execute_many.await_count == 1
        assert execute_many.await_args.args[1] == [(42, event_day, 0, {"flash": 1})]
        assert metrics_collector._user_daily[event_day.isoformat()][42]["model_usage"] == {}

    @pytest.mark.asyncio
    async def test_cache_only_failed_interval_is_restored(self, metrics_collector):
        today = datetime.now(time_utils.get_kyiv_tz()).date().isoformat()
        metrics_collector.daily_metrics[today].cache_hits = 3
        with patch("app.metrics.db.db_query", side_effect=RuntimeError("offline")):
            await metrics_collector._save_metrics_to_db()
        assert metrics_collector.daily_metrics[today].cache_hits == 3

    @pytest.mark.asyncio
    async def test_daily_summary_survives_successful_flush(self, metrics_collector):
        today = datetime.now(time_utils.get_kyiv_tz()).date().isoformat()
        metrics_collector.daily_metrics[today].request_count = 5
        metrics_collector.daily_metrics[today].total_response_time = 10.0
        with patch("app.metrics.db.db_query", new_callable=AsyncMock):
            await metrics_collector._save_metrics_to_db()
        metrics_collector.daily_metrics[today].request_count += 2
        metrics_collector.daily_metrics[today].total_response_time += 4.0
        summary = await metrics_collector.get_metrics_summary()
        assert summary["daily_metrics"][today] == {"requests": 7, "errors": 0, "avg_response_time": 2.0}

    @pytest.mark.asyncio
    async def test_previous_day_pending_metrics_are_saved(self, metrics_collector):
        previous_day = datetime.now(time_utils.get_kyiv_tz()).date() - timedelta(days=1)
        day_key = previous_day.isoformat()
        metrics_collector.daily_metrics[day_key].request_count = 2
        metrics_collector._user_daily[day_key][42]["request_count"] = 2
        with (
            patch("app.metrics.db.db_query", new_callable=AsyncMock) as query,
            patch("app.metrics.db.db_execute_many", new_callable=AsyncMock) as execute_many,
        ):
            await metrics_collector._save_metrics_to_db()
        assert query.await_args.args[1][:2] == (previous_day, 2)
        assert execute_many.await_args.args[1] == [(42, previous_day, 2, {})]

    @pytest.mark.asyncio
    async def test_loaded_metrics_are_not_persisted_as_new_events(self, metrics_collector):
        today = datetime.now(time_utils.get_kyiv_tz()).date()
        loaded = {
            "metric_date": today,
            "request_count": 10,
            "total_response_time": 20.0,
            "error_count": 1,
            "search_queries": 2,
            "cache_hits": 3,
            "cache_misses": 4,
            "api_calls": {"gemini": 5},
            "model_usage": {"flash": 5},
        }
        with patch("app.metrics.db.db_query", new_callable=AsyncMock) as query:
            query.side_effect = [[], [], [], [loaded], []]
            await metrics_collector._load_metrics_from_db()
        with patch("app.metrics.db.db_query", new_callable=AsyncMock) as query:
            await metrics_collector._save_metrics_to_db()
        query.assert_not_awaited()
        summary = await metrics_collector.get_metrics_summary()
        assert summary["daily_metrics"][today.isoformat()]["requests"] == 10

    @pytest.mark.asyncio
    async def test_cleanup_flushes_events_waiting_in_queue(self, metrics_collector):
        await metrics_collector.record_request("chat", 2.0, user_id=42)
        await metrics_collector.record_error("ProviderError", "synthetic failure")
        with (
            patch("app.metrics.db.db_manager") as manager,
            patch("app.metrics.db.db_query", new_callable=AsyncMock) as query,
            patch("app.metrics.db.db_execute_many", new_callable=AsyncMock),
        ):
            manager.is_connected = True
            await metrics_collector.cleanup()
        assert metrics_collector._events_queue.empty()
        assert query.await_args.args[1][1:3] == (1, 2.0)
        assert metrics_collector.error_log[-1]["saved"] is True

    @pytest.mark.asyncio
    async def test_cancelled_flush_restores_pending_counters(self, metrics_collector):
        today = datetime.now(time_utils.get_kyiv_tz()).date().isoformat()
        metrics_collector.daily_metrics[today].request_count = 2
        started = asyncio.Event()

        async def blocked_write(*args, **kwargs):
            started.set()
            await asyncio.Future()

        with patch("app.metrics.db.db_query", side_effect=blocked_write):
            task = asyncio.create_task(metrics_collector._save_metrics_to_db())
            await asyncio.wait_for(started.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert metrics_collector.daily_metrics[today].request_count == 2

    @pytest.mark.asyncio
    async def test_zero_requests_skips_db_write(self, metrics_collector):
        """If no requests accumulated, DB write should be skipped entirely."""
        today = datetime.now(time_utils.get_kyiv_tz()).date().isoformat()
        metrics_collector.daily_metrics[today].request_count = 0

        with patch("app.metrics.db.db_query", new_callable=AsyncMock) as mock_query:
            with patch("app.metrics.db.db_execute_many", new_callable=AsyncMock):
                await metrics_collector._save_metrics_to_db()

        mock_query.assert_not_called()

    @pytest.mark.asyncio
    async def test_record_error_sanitizes_before_queue_and_persistence(self, metrics_collector):
        token = "987654321:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi_12"

        await metrics_collector.record_error("ProviderError", f"failed URL /bot{token}/getMe")

        event = metrics_collector._events_queue.get_nowait()
        assert token not in event["error_message"]
        assert event["message_fingerprint"]

        metrics_collector._process_event(event)
        stored = metrics_collector.error_log[-1]
        assert token not in stored["message"]
        assert stored["message_fingerprint"] == event["message_fingerprint"]
