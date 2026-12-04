"""Revision changes resize one callback queue without replacing its holders."""

import asyncio

import pytest

from app.handlers import callback_capacity
from app.runtime_settings import budgets, store
from app.runtime_settings.lifecycle import runtime_settings_scope
from tests.test_runtime_settings_store import Database


@pytest.mark.parametrize(("configured", "expected"), [("", 4), ("12", 12)])
def test_heavy_callback_limit_loads_forwarded_environment(monkeypatch, configured, expected):
    from app.config import load_settings

    monkeypatch.setenv("MAX_CONCURRENT_HEAVY_CALLBACKS", configured)
    assert load_settings().MAX_CONCURRENT_HEAVY_CALLBACKS == expected


@pytest.mark.asyncio
async def test_waiting_callbacks_see_live_revisions_with_fifo_and_cancellation(monkeypatch):
    monkeypatch.setattr(store.db.db_manager, "pool", Database())
    monkeypatch.setattr(callback_capacity, "_RECHECK_SECONDS", 0.01)
    backend = store.RuntimeSettingsStore()
    for name in ("get_snapshot", "set_value"):
        monkeypatch.setattr(store, name, getattr(backend, name))

    async def set_limit(value, revision):
        return await budgets.save(
            "heavy-callbacks", {"max_concurrent": value}, expected_revision=revision, actor="test"
        )

    pinned = await set_limit(1, 0)
    slots = callback_capacity.HeavyCallbackSlots()
    order = []
    entered = {key: asyncio.Event() for key in ("a", "b", "c", "d")}
    release = {key: asyncio.Event() for key in entered}

    async def operation(key):
        async with slots:
            order.append(key)
            entered[key].set()
            await release[key].wait()

    tasks = {}
    try:
        async with runtime_settings_scope(pinned):
            for key in entered:
                tasks[key] = asyncio.create_task(operation(key))
                await asyncio.sleep(0)
            assert order == ["a"]
            tasks["b"].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks["b"]

            await set_limit(2, 1)
            await asyncio.wait_for(entered["c"].wait(), timeout=1)
            assert order == ["a", "c"]

            await set_limit(1, 2)
            release["a"].set()
            await tasks["a"]
            assert not entered["d"].is_set()
            tasks["c"].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks["c"]
            await asyncio.wait_for(entered["d"].wait(), timeout=1)
            assert order == ["a", "c", "d"]
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
