"""Config reload ownership with overdue synchronous readers and async watchers."""

import asyncio
import gc

import pytest

from app import config


def isolated_manager(monkeypatch):
    cached = config.Settings.model_construct(
        TELEGRAM_BOT_TOKEN="123:synthetic",
        DATABASE_URL="postgresql://synthetic.invalid/test",
        ADMIN_ID=71,
        DEFAULT_MODEL="synthetic-old-model",
    )
    monkeypatch.setattr(config, "get_settings_safe", lambda: cached)
    monkeypatch.setattr(config.time, "time", lambda: 600.0)
    monkeypatch.setattr(config, "_settings_instance", cached)
    monkeypatch.setattr(config, "settings", cached)
    manager = config.ConfigManager()
    manager._last_reload = 0.0
    return manager, cached


def test_overdue_sync_setting_read_does_not_abandon_reload_coroutine(monkeypatch, recwarn):
    manager, cached = isolated_manager(monkeypatch)
    reads = []

    def load_settings():
        reads.append("external read")
        raise AssertionError("Synchronous setting reads must not reload external config")

    monkeypatch.setattr(config, "load_settings", load_settings)
    assert manager.get_setting("DEFAULT_MODEL") == "synthetic-old-model"
    assert manager.settings is cached
    assert manager._reload_task is None
    assert reads == []
    gc.collect()
    assert [(item.category, str(item.message)) for item in recwarn] == []


def test_overdue_sync_reader_keeps_next_async_reload_opportunity(monkeypatch, recwarn):
    manager, cached = isolated_manager(monkeypatch)
    refreshed = cached.model_copy(deep=True)
    refreshed.DEFAULT_MODEL = "synthetic-new-model"
    reads = []

    def load_settings():
        reads.append("external read")
        return refreshed

    monkeypatch.setattr(config, "load_settings", load_settings)
    assert manager.settings is cached
    assert reads == []

    async def next_reader():
        assert manager.settings is cached
        reload_task = manager._reload_task
        assert reload_task is not None
        await asyncio.wait_for(reload_task, 2)

    asyncio.run(next_reader())
    assert reads == ["external read"]
    assert cached.DEFAULT_MODEL == "synthetic-new-model"
    gc.collect()
    assert [(item.category, str(item.message)) for item in recwarn] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("callable_object", [False, True])
async def test_overdue_async_reader_owns_one_reload_until_watcher_finishes(monkeypatch, callable_object):
    manager, cached = isolated_manager(monkeypatch)
    refreshed = cached.model_copy(deep=True)
    refreshed.DEFAULT_MODEL = "synthetic-new-model"
    reads = []
    entered = asyncio.Event()
    release = asyncio.Event()
    exited = asyncio.Event()
    notifications = []

    def load_settings():
        reads.append("external read")
        return refreshed

    async def watcher(old, new):
        notifications.append((old.DEFAULT_MODEL, new.DEFAULT_MODEL))
        entered.set()
        try:
            await release.wait()
        finally:
            exited.set()

    class Watcher:
        async def __call__(self, old, new):
            await watcher(old, new)

    monkeypatch.setattr(config, "load_settings", load_settings)
    manager.add_watcher(Watcher() if callable_object else watcher)
    assert manager.settings is cached
    reload_task = manager._reload_task
    assert reload_task is not None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert cached.DEFAULT_MODEL == "synthetic-new-model"
        assert not reload_task.done()
        assert not exited.is_set()
        monkeypatch.setattr(config.time, "time", lambda: 1200.0)
        assert manager.get_setting("DEFAULT_MODEL") == "synthetic-new-model"
        assert manager._reload_task is reload_task
        assert reads == ["external read"]
        assert notifications == [("synthetic-old-model", "synthetic-new-model")]
        release.set()
        await asyncio.wait_for(reload_task, 2)
    finally:
        if not reload_task.done():
            reload_task.cancel()
        await asyncio.gather(reload_task, return_exceptions=True)
    assert reload_task.done()
    assert exited.is_set()
    assert config.settings is cached
    assert config._settings_instance is cached


@pytest.mark.asyncio
async def test_cancelled_reload_awaits_watcher_cleanup_before_task_returns(monkeypatch):
    manager, cached = isolated_manager(monkeypatch)
    monkeypatch.setattr(config, "load_settings", lambda: cached.model_copy(deep=True))
    entered = asyncio.Event()
    exited = asyncio.Event()

    async def watcher(_old, _new):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            exited.set()

    manager.add_watcher(watcher)
    assert manager.settings is cached
    reload_task = manager._reload_task
    assert reload_task is not None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        reload_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reload_task
        assert reload_task.done()
        assert exited.is_set()
    finally:
        if not reload_task.done():
            reload_task.cancel()
        await asyncio.gather(reload_task, return_exceptions=True)
