import asyncio
from contextlib import asynccontextmanager

import pytest

from app import database


class Pool:
    _closed = False

    @asynccontextmanager
    async def acquire(self):
        assert not self._closed
        yield self

    async def fetch(self, _query):
        return [{"value": 1}]

    async def close(self):
        assert not self._closed
        self._closed = True


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr(database.DatabaseManager, "_instance", None)
    return database.DatabaseManager()


@pytest.mark.asyncio
async def test_concurrent_queries_share_one_pool_and_close_it(manager, monkeypatch):
    created = []

    async def create_pool(**_options):
        await asyncio.sleep(0)
        created.append(Pool())
        return created[-1]

    monkeypatch.setattr(database.asyncpg, "create_pool", create_pool)
    try:
        queries = [manager.query("SELECT 1 AS value", retries=0) for _ in range(100)]
        assert await asyncio.gather(*queries) == [[{"value": 1}]] * 100
    finally:
        await manager.close()
    assert len(created) == 1
    assert created[0]._closed


@pytest.mark.asyncio
async def test_failed_creation_is_shared_until_a_fresh_attempt(manager, monkeypatch):
    attempts = 0

    async def fail(**_options):
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(0)
        raise OSError("connection refused")

    monkeypatch.setattr(database.asyncpg, "create_pool", fail)
    errors = await asyncio.gather(*(manager.create_pool() for _ in range(20)), return_exceptions=True)
    assert all(isinstance(error, database.DatabaseConnectionError) for error in errors)
    assert attempts == 1
    with pytest.raises(database.DatabaseConnectionError):
        await manager.create_pool()
    assert attempts == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("close,healthy", [(False, False), (True, False), (True, True)])
async def test_late_health_check_respects_pool_lifecycle(manager, monkeypatch, close, healthy):
    entered, release = asyncio.Event(), asyncio.Event()
    pools = []

    async def create_pool(**_options):
        pools.append(Pool())
        return pools[-1]

    async def health_check():
        entered.set()
        await release.wait()
        return healthy

    monkeypatch.setattr(database, "db_manager", manager)
    monkeypatch.setattr(database.asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(database, "check_database_health", health_check)
    try:
        await manager.create_pool()
        checking = asyncio.create_task(database.ensure_database_connection())
        await entered.wait()
        if close:
            await manager.close()
        else:
            await manager.reconnect()
        release.set()
        assert await checking is not close
        assert pools[0]._closed
        if close:
            assert len(pools) == 1 and manager.pool is None and manager._monitor_task is None
        else:
            assert len(pools) == 2 and not pools[1]._closed
    finally:
        await manager.close()


@pytest.mark.parametrize("error", [TimeoutError, database.asyncpg.PostgresError, database.asyncpg.InterfaceError])
async def test_close_during_backoff_stops_the_old_query(manager, monkeypatch, error):
    from unittest.mock import AsyncMock

    create = AsyncMock(side_effect=lambda **kwargs: Pool())
    monkeypatch.setattr(database.asyncpg, "create_pool", create)
    pool = await manager.create_pool()
    pool.fetch = AsyncMock(side_effect=error("interrupted query"))
    sleep = asyncio.sleep

    async def close_on_backoff(delay):
        if delay == 1:
            await manager.close()
        else:
            await sleep(delay)

    monkeypatch.setattr(database.asyncio, "sleep", close_on_backoff)
    try:
        with pytest.raises(error):
            await manager.query("SELECT 1", retries=1)
        assert manager.pool is None and manager._monitor_task is None
        assert await manager.query("SELECT 1", retries=0) == [{"value": 1}]
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("closing", [False, True])
async def test_cancelled_opener_allows_waiter_retry_only_before_close(manager, monkeypatch, closing):
    started = asyncio.Event()
    attempts = 0

    async def create_pool(**_options):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            started.set()
            await asyncio.Event().wait()
        return Pool()

    monkeypatch.setattr(database.asyncpg, "create_pool", create_pool)
    try:
        opening = asyncio.create_task(manager.create_pool())
        await started.wait()
        waiter = asyncio.create_task(manager.create_pool())
        await asyncio.sleep(0)
        shutdown = asyncio.create_task(manager.close()) if closing else None
        await asyncio.sleep(0)
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        if shutdown is not None:
            await shutdown
            with pytest.raises(database.DatabasePoolError):
                await waiter
            assert attempts == 1 and manager.pool is None
            await manager.create_pool()
        else:
            assert await waiter is manager.pool
        assert attempts == 2 and manager.is_connected
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_close_waits_for_pending_creation(manager, monkeypatch):
    started = asyncio.Event()
    proceed = asyncio.Event()
    pool = Pool()

    async def create_pool(**_options):
        started.set()
        await proceed.wait()
        return pool

    monkeypatch.setattr(database.asyncpg, "create_pool", create_pool)
    try:
        opening = asyncio.create_task(manager.create_pool())
        await started.wait()
        closing = asyncio.create_task(manager.close())
        await asyncio.sleep(0)
        proceed.set()
        await asyncio.gather(opening, closing)
        assert pool._closed and manager.pool is None
    finally:
        await manager.close()
