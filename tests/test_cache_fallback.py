"""Tests for MultiLayerCache graceful degradation when Redis is unavailable."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.cache import MultiLayerCache


@pytest.fixture
def cache():
    """Fresh MultiLayerCache instance."""
    return MultiLayerCache()


@pytest.fixture(autouse=True)
def _patch_metrics():
    """Suppress metrics calls during cache tests."""
    with patch("app.cache.metrics_collector") as mock_mc:
        mock_mc.record_cache_hit = AsyncMock()
        mock_mc.record_cache_miss = AsyncMock()
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload", ["[]", "{}", '{"q":"question","a":42}', '{"q":null,"a":"answer"}', '{"q":"q","a":"a","tone":[]}']
)
async def test_invalid_inline_context_is_a_miss(payload):
    from app.cache import get_inline_context

    with patch("app.cache.redis_client") as redis:
        redis.get = AsyncMock(return_value=payload)
        assert await get_inline_context("synthetic") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("clear", [True, False])
async def test_late_redis_read_cannot_undo_a_local_change(cache, clear):
    from app.cache import clear_cache

    started, release = asyncio.Event(), asyncio.Event()

    async def slow_read(key):
        started.set()
        await release.wait()
        return b'{"answer":"old"}'

    with patch("app.cache.multi_layer_cache", cache), patch("app.cache.redis_client") as redis:
        redis.get = slow_read
        redis.scan = AsyncMock(return_value=(0, []))
        redis.setex = AsyncMock()
        reader = asyncio.create_task(cache.get("key", "qna"))
        await started.wait()
        if clear:
            await clear_cache()
        else:
            await cache.set("key", "qna", {"answer": "new"})
        release.set()
        await reader
    with patch("app.cache.redis_client", None):
        assert await cache.get("key", "qna") == (None if clear else {"answer": "new"})


class TestCacheRedisUnavailable:
    """When Redis is down, cache should fall back to memory-only mode."""

    @pytest.mark.asyncio
    async def test_get_returns_none_when_redis_disconnected(self, cache):
        """With no memory hit and Redis unavailable, get() returns None (not raises)."""
        from redis.exceptions import ConnectionError as RedisConnectionError

        with patch("app.cache.redis_client") as mock_redis:
            mock_redis.get = AsyncMock(side_effect=RedisConnectionError("Connection refused"))

            result = await cache.get("missing-key", "qna")

        assert result is None

    @pytest.mark.asyncio
    async def test_set_stores_in_memory_when_redis_down(self, cache):
        """set() should still store in memory even if Redis write fails."""
        from redis.exceptions import ConnectionError as RedisConnectionError

        data = {"answer": "42"}
        with patch("app.cache.redis_client") as mock_redis:
            mock_redis.setex = AsyncMock(side_effect=RedisConnectionError("Connection refused"))

            await cache.set("key1", "qna", data)

        result = await cache.get("key1", "qna")
        assert result == data

    @pytest.mark.asyncio
    async def test_memory_hit_bypasses_redis_entirely(self, cache):
        """If value is in memory cache, Redis is never consulted."""
        data = {"answer": "cached"}
        cache.qna_cache["test-key"] = data

        with patch("app.cache.redis_client") as mock_redis:
            mock_redis.get = AsyncMock()

            result = await cache.get("test-key", "qna")

        assert result == data
        mock_redis.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_memory_hits_are_included_in_cache_metrics(self, cache):
        cache.qna_cache["test-key"] = {"answer": "cached"}
        with patch("app.cache.metrics_collector") as metrics:
            metrics.record_cache_hit = AsyncMock()
            metrics.record_cache_miss = AsyncMock()
            assert await cache.get("test-key", "qna") == {"answer": "cached"}
        metrics.record_cache_hit.assert_awaited_once_with()
        metrics.record_cache_miss.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", ["[]", "null", '"text"', "42"])
    async def test_invalid_redis_payload_is_a_miss(self, cache, payload):
        with patch("app.cache.redis_client") as redis:
            redis.get = AsyncMock(return_value=payload)
            assert await cache.get("malformed-key", "qna") is None
        assert "malformed-key" not in cache.qna_cache

    @pytest.mark.asyncio
    async def test_redis_none_client_handled_gracefully(self, cache):
        """If redis_client is None (not configured), cache should work memory-only."""
        with patch("app.cache.redis_client", None):
            await cache.set("k1", "search", {"data": "value"})
            result = await cache.get("k1", "search")

        assert result == {"data": "value"}


class TestCacheMultiLayer:
    """Test the multi-layer (memory → Redis) lookup behavior."""

    @pytest.mark.asyncio
    async def test_redis_hit_populates_memory_cache(self, cache):
        """A Redis hit should also store the value in memory for next access."""
        import json

        data = {"result": "from_redis"}

        with patch("app.cache.redis_client") as mock_redis:
            mock_redis.get = AsyncMock(return_value=json.dumps(data))

            result = await cache.get("redis-key", "qna")

        assert result == data
        assert "redis-key" in cache.qna_cache

    @pytest.mark.asyncio
    async def test_search_type_routes_to_correct_cache(self, cache):
        """Different search types use different TTLCache instances."""
        cache.qna_cache["key"] = {"type": "qna"}
        cache.search_cache["key"] = {"type": "search"}

        with patch("app.cache.redis_client", None):
            qna_result = await cache.get("key", "qna")
            search_result = await cache.get("key", "search")

        assert qna_result["type"] == "qna"
        assert search_result["type"] == "search"

    @pytest.mark.asyncio
    async def test_redis_write_uses_bytes_payload(self, cache):
        with patch("app.cache.redis_client") as mock_redis:
            mock_redis.setex = AsyncMock()

            await cache.set("bytes-key", "qna", {"answer": "сорок два"})

        mock_redis.setex.assert_awaited_once()
        assert isinstance(mock_redis.setex.await_args.args[2], bytes)
