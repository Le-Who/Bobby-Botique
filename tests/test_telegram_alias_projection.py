from types import MappingProxyType

import pytest
from telegram.ext import CommandHandler, MessageHandler, filters

from app.command_aliases import AliasCommandFilter, install_command_aliases
from app.runtime_settings import store
from app.runtime_settings.lifecycle import runtime_settings_scope
from tests.test_command_aliases import callback, make_application, make_update


@pytest.mark.asyncio
async def test_command_alias_filter_tracks_published_changes_without_losing_pinned_command(monkeypatch):
    monkeypatch.setattr(store, "_store", store.RuntimeSettingsStore())
    app = make_application([(0, CommandHandler("draw", callback)), (1, MessageHandler(filters.COMMAND, callback))])
    install_command_aliases(app)
    control = app.handlers[1][0]
    first = store._store._accept({**store._baseline(), "revision": 7, "values": {"command_aliases:draw": ["холст"]}})
    async with runtime_settings_scope(first):
        assert control.check_update(make_update(app, "холст"))
        second = store._store._accept({**store._baseline(), "revision": 7, "values": {"command_aliases:draw": []}})
        assert control.check_update(make_update(app, "холст"))
    async with runtime_settings_scope(second):
        assert not control.check_update(make_update(app, "холст"))
    async with runtime_settings_scope(first):
        assert control.check_update(make_update(app, "холст"))


@pytest.mark.asyncio
async def test_external_read_only_view_is_not_a_frozen_generation():
    table = {"command_aliases:draw": ("кисть",)}
    snapshot = store.SettingsSnapshot(11, MappingProxyType(table))
    app = make_application([])
    control = AliasCommandFilter([{"id": "draw", "text_patterns": []}])
    message = make_update(app, "КИСТЬ").message
    async with runtime_settings_scope(snapshot):
        assert control.filter(message)
        table["command_aliases:draw"] = ()
        assert not control.filter(message)
        table["command_aliases:draw"] = ("кисть",)
        assert control.filter(message)
