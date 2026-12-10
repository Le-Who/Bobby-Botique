"""Availability is a process capability; a temporary read failure is not a schema answer."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.repos import memory


@pytest.fixture
def cold_probe(monkeypatch):
    clock = [-100.0]
    monkeypatch.setattr(memory, "_trgm_available", None)
    monkeypatch.setattr(memory, "_trgm_retry_after", float("-inf"), raising=False)
    monkeypatch.setattr(memory, "monotonic", lambda: clock[0], raising=False)
    return clock


async def test_concurrent_probes_fall_back_then_recover_without_a_restart(cold_probe, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0
    healthy = False

    async def query(sql, _params):
        nonlocal calls
        assert "pg_trgm" in sql
        calls += 1
        started.set()
        await release.wait()
        if not healthy:
            raise ConnectionError("synthetic transient DB outage")
        return [{"present": 1}]

    monkeypatch.setattr(memory, "db_query", query)

    async def wave(expected):
        started.clear()
        release.clear()
        group = asyncio.gather(*(memory._check_trgm_available() for _ in range(12)))
        await asyncio.wait_for(started.wait(), 1)
        release.set()
        assert await group == [expected] * 12

    await wave(False)
    assert calls == 1
    healthy = True
    cold_probe[0] += 1
    assert not await memory._check_trgm_available()
    assert calls == 1  # concurrent and hot outage reads do not hammer PostgreSQL
    cold_probe[0] += 120
    await wave(True)
    assert await memory._check_trgm_available()
    assert calls == 2


@pytest.mark.parametrize(("rows", "available"), [([], False), ([{"present": 1}], True)])
async def test_successful_extension_query_is_cached_even_if_absent(cold_probe, monkeypatch, rows, available):
    query = AsyncMock(return_value=rows)
    monkeypatch.setattr(memory, "db_query", query)
    assert await memory._check_trgm_available() is available
    cold_probe[0] += 100_000
    assert await memory._check_trgm_available() is available
    query.assert_awaited_once()


async def test_cancelled_probe_does_not_poison_the_next_reader(cold_probe, monkeypatch):
    started, hold = asyncio.Event(), asyncio.Event()

    async def query(*_args):
        started.set()
        await hold.wait()
        return [{"present": 1}]

    monkeypatch.setattr(memory, "db_query", query)
    first = asyncio.create_task(memory._check_trgm_available())
    await started.wait()
    follower = asyncio.create_task(memory._check_trgm_available())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    hold.set()
    assert await asyncio.wait_for(follower, 1)
    assert await memory._check_trgm_available()
