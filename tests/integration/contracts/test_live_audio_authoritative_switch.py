"""Read the Live switch with its deployed RLS policy and real non-owner database roles."""

import asyncio
from pathlib import Path
from types import MappingProxyType
from unittest.mock import AsyncMock
from urllib.parse import urlencode
from uuid import uuid4

import asyncpg
import pytest

from app import web_miniapp as live
from app.database import db_manager
from app.games.crocodile_flags import is_live_audio_enabled
from app.repos import settings_repo
from app.runtime_settings.store import SettingsSnapshot
from app.web import quart_app
from tests.factories import make_valid_init_data

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def ordinary(db_conn, contract_database_url, monkeypatch):
    monkeypatch.setattr(settings_repo, "_cache", {})
    role = "live_switch_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT(key_name,value_data) ON global_settings TO "{role}"')
        await db_conn.execute(f'GRANT SELECT ON users,chats,active_chat_messages TO "{role}"')

        async def assume(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=1, setup=assume) as pool:
            assert not await pool.fetchval("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")
            yield role, pool
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')


async def store(db, key, value):
    if value is None:
        await db.execute("DELETE FROM global_settings WHERE key_name=$1", key)
    else:
        await db.execute(
            "INSERT INTO global_settings(key_name,value_data) VALUES($1,$2) ON CONFLICT(key_name) DO UPDATE SET value_data=EXCLUDED.value_data",
            key,
            value,
        )


@pytest.mark.parametrize(
    ("raw", "enabled"),
    [
        (None, False),
        (" On ", True),
        ("ENABLED", True),
        ("1", True),
        ("  OFF\n", False),
        ("false", False),
        ("typo", False),
    ],
)
async def test_gate_returns_one_public_decision_without_leaking_control_scope(
    raw, enabled, ordinary, db_conn, monkeypatch
):
    _, pool = ordinary
    await store(db_conn, "unrelated_synthetic_setting", "fixture-only")
    await store(db_conn, "live_audio_enabled", raw)
    assert await is_live_audio_enabled() is enabled
    settings_repo._cache.clear()
    monkeypatch.setattr(db_manager, "pool", pool)
    assert await is_live_audio_enabled() is enabled
    assert not await pool.fetchval("SELECT current_setting('app.is_admin',true)='true'")
    assert (
        await pool.fetchval("SELECT value_data FROM global_settings WHERE key_name='unrelated_synthetic_setting'")
        is None
    )


async def test_gate_follows_committed_toggle_without_reusing_ordinary_defaults(ordinary, db_conn, monkeypatch):
    _, pool = ordinary
    monkeypatch.setattr(db_manager, "pool", pool)
    for raw, expected in [(None, False), ("off", False), ("on", True), ("off", False)]:
        await store(db_conn, "live_audio_enabled", raw)
        assert await is_live_audio_enabled() is expected


@pytest.mark.parametrize("route", ["live", "live-vertex"])
@pytest.mark.parametrize("state", ["on", "off", "denied", "missing_table", "hidden"])
async def test_signed_socket_checks_switch_before_provider_or_worker(route, state, ordinary, db_conn, monkeypatch):
    uid = 834501
    role, pool = ordinary
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await store(db_conn, "live_audio_enabled", "off" if state == "off" else "on")
    if state == "hidden":
        await store(db_conn, "live_audio_enabled", "off")
        await db_conn.execute(
            "CREATE POLICY hidden_live_fixture ON global_settings AS RESTRICTIVE FOR SELECT USING (key_name <> 'live_audio_enabled')"
        )
    if state == "denied":
        await db_conn.execute(f'REVOKE SELECT(key_name,value_data) ON global_settings FROM "{role}"')
    if state == "missing_table":
        await db_conn.execute("ALTER TABLE global_settings RENAME TO existing_settings_fixture")

    monkeypatch.setattr(db_manager, "pool", pool)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    monkeypatch.setattr("app.cache.redis_client", None)
    monkeypatch.setattr(live, "_vertex_live_enabled", lambda: True)
    monkeypatch.setattr("app.runtime_settings.lifecycle.refresh_runtime_settings", AsyncMock())
    monkeypatch.setattr(
        "app.runtime_settings.store.get_snapshot", AsyncMock(return_value=SettingsSnapshot(0, MappingProxyType({})))
    )
    resolve = AsyncMock(return_value=(None, "fixture", None, "offline_boundary", "Transport boundary"))
    monkeypatch.setattr(live, "_resolve_live_transport", resolve)
    worker = AsyncMock()
    monkeypatch.setattr(live, "start_workload_attempt", worker)

    q = urlencode({"initData": make_valid_init_data(live.settings.TELEGRAM_BOT_TOKEN, uid)})
    async with asyncio.timeout(5), quart_app.test_client().websocket(f"/webapp/{route}/ws?{q}") as socket:
        frame = await socket.receive_json()
        assert frame["type"] == "fatal"
        assert frame["reason"] == ("offline_boundary" if state == "on" else "disabled")
    assert resolve.await_count == int(state == "on")
    worker.assert_not_called()
    assert not await pool.fetchval("SELECT current_setting('app.is_admin',true)='true'")
    assert uid not in live.ACTIVE_LIVE_SESSIONS


@pytest.mark.parametrize("initial", [None, "off", "on", "legacy-invalid"])
async def test_migration_installs_default_once_without_changing_existing_decision(initial, db_conn, contract_pool):
    sql = Path("scripts/migrations/085_seed_live_audio_switch.sql").read_text(encoding="utf-8")
    key = "live_audio_enabled"
    await store(db_conn, key, initial)

    async def read(conn):
        return await conn.fetchrow("SELECT value_data,updated_at FROM global_settings WHERE key_name=$1", key)

    prior = await read(db_conn)
    async with contract_pool.acquire() as observer:
        tx = db_conn.transaction()
        await tx.start()
        try:
            await db_conn.execute(sql)
            assert await read(observer) == prior
        finally:
            await tx.rollback()
        assert await read(observer) == prior
        await db_conn.execute(sql)
        seeded = await read(observer)
        assert seeded["value_data"] == ("on" if initial is None else initial)
        assert prior is None or seeded == prior
        await db_conn.execute(sql)
        assert await read(observer) == seeded
    assert await is_live_audio_enabled() is (initial in (None, "on"))


async def test_signed_admin_controls_reports_migrated_flag_without_affecting_other_controls(db_conn):
    client = quart_app.test_client()
    path = "/api/admin/controls"
    assert (await client.get(path)).status_code == 401
    async with client.session_transaction() as session:
        session.update(authenticated=True, controls_csrf="synthetic-csrf")
    assert (await client.post(path, json={"section": "audio"})).status_code == 403
    assert await db_conn.fetchval("SELECT value_data FROM global_settings WHERE key_name='live_audio_enabled'") == "on"
    await store(db_conn, "fixture_private_unrelated", "never-show-this-synthetic-value")
    initial = None
    for raw, expected in [("on", True), ("off", False), (None, False), ("invalid", False), ("1", True)]:
        await store(db_conn, "live_audio_enabled", raw)
        response = await client.get(path)
        assert response.status_code == 200
        inventory = await response.get_json()
        assert inventory["base_provider"]["live_audio"]["enabled"] is expected
        assert "never-show-this-synthetic-value" not in str(inventory)
        unchanged = (inventory["revision"], inventory["audio"], inventory["budgets"])
        if initial is None:
            initial = unchanged
        assert unchanged == initial
