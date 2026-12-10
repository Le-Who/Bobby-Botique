"""Exercise signed Live WebSockets and the app's actual PostgreSQL preferences, offline."""

import asyncio
from types import MappingProxyType
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode
from uuid import uuid4

import asyncpg
import pytest

from app import web_miniapp as live
from app.database import db_manager
from app.repos import settings_repo
from app.runtime_settings.store import SettingsSnapshot
from app.web import quart_app
from tests.asgi_websocket import websocket_close_event
from tests.factories import make_valid_init_data

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
OWNER, OTHER = 830151, 830152
EXTENDED = "gemini-3.8-live-extended-thinking"


@pytest.fixture
def transport(monkeypatch):
    from app import cache, config
    from app.providers import gemini

    client = MagicMock()
    session = AsyncMock()

    async def silent_provider():
        for response in ():
            yield response

    session.__aenter__.return_value = session
    session.receive = silent_provider
    client.aio.live.connect.return_value = session
    monkeypatch.setattr(gemini, "get_live_api_client", lambda: client)
    monkeypatch.setattr(gemini, "get_vertex_live_client", lambda: client)
    monkeypatch.setattr(cache, "redis_client", None)
    monkeypatch.setattr(config, "GEMINI_LIVE_MODEL", EXTENDED)
    monkeypatch.setattr(live, "_vertex_live_enabled", lambda: True)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    monkeypatch.setattr(settings_repo, "_cache", {})
    monkeypatch.setattr("app.runtime_settings.lifecycle.refresh_runtime_settings", AsyncMock())
    monkeypatch.setattr(
        "app.runtime_settings.store.get_snapshot", AsyncMock(return_value=SettingsSnapshot(0, MappingProxyType({})))
    )
    return client


def url(uid, route):
    params = {
        "initData": make_valid_init_data(live.settings.TELEGRAM_BOT_TOKEN, uid),
        "turnDetection": "manual",
        "resumptionToken": "local-fixture",
    }
    return f"/webapp/{route}/ws?{urlencode(params)}"


@pytest.fixture
async def read_without_history(db_conn, contract_database_url, monkeypatch):
    role = f"socket_reader_{uuid4().hex}"
    await db_conn.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT(user_id,is_authorized) ON users TO "{role}"')
        await db_conn.execute(
            f'GRANT SELECT(user_id,token_count,live_voice_name,live_thinking_level,system_prompt) ON chats TO "{role}"'
        )
        await db_conn.execute(f'GRANT SELECT ON global_settings TO "{role}"')

        async def assume_role(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=2, setup=assume_role) as restricted:
            assert not await restricted.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
            assert not await restricted.fetchval(
                "SELECT has_table_privilege(current_user,'active_chat_messages','SELECT')"
            )
            monkeypatch.setattr(db_manager, "pool", restricted)
            yield
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')


@pytest.mark.parametrize("route", ["live", "live-vertex"])
@pytest.mark.parametrize("state", ["custom", "no_chat", "legacy", "empty", "invalid_prefs"])
async def test_socket_uses_owner_fields_not_history(route, state, db_conn, read_without_history, transport):
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", OWNER, OTHER)
    await db_conn.execute(
        "INSERT INTO chats(user_id,system_prompt,live_voice_name) VALUES($1,'foreign-role','Aoede')", OTHER
    )
    await db_conn.execute(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','private-history')", OWNER
    )
    preferences = {
        "custom": (7, "Я свой. 🪐", "Kore", "high"),
        "legacy": (None, "ignore-legacy", "Kore", "high"),
        "empty": (0, "", None, None),
        "invalid_prefs": (3, None, "made-up", "impossible"),
    }
    if state != "no_chat":
        await db_conn.execute(
            "INSERT INTO chats(user_id,token_count,system_prompt,live_voice_name,live_thinking_level) VALUES($1,$2,$3,$4,$5)",
            OWNER,
            *preferences[state],
        )

    async with asyncio.timeout(4), quart_app.test_client().websocket(url(OWNER, route)) as ws:
        assert await ws.receive_json() == {"type": "connected"}
        assert await ws.receive_json() == {"type": "session_resumed"}
        connect = transport.aio.live.connect.call_args.kwargs
        config = connect["config"]
        assert connect["model"] == (EXTENDED if route == "live" else live._VERTEX_LIVE_MODEL)
        assert config.session_resumption.handle == "local-fixture"
        assert config.realtime_input_config.automatic_activity_detection.disabled
        assert config.speech_config.voice_config.prebuilt_voice_config.voice_name == (
            "Kore" if state == "custom" else live._default_live_voice_name()
        )
        instruction = config.system_instruction.parts[0].text
        expected = "Я свой. 🪐" if state == "custom" else live.get_prompt_text("live.default")
        assert instruction.startswith(expected) and not any(
            x in instruction for x in ("foreign-role", "private-history", "ignore-legacy")
        )
        if route == "live":
            assert config.thinking_config.thinking_level.value.lower() == ("high" if state == "custom" else "low")
        else:
            assert config.tools[0].google_search is not None and config.thinking_config is None
    assert transport.aio.live.connect.call_count == 1
    assert OWNER not in live.ACTIVE_LIVE_SESSIONS


@pytest.mark.parametrize("condition", ["disabled", "revoked", "vertex_disabled", "already_live"])
async def test_socket_stops_before_reading_preferences(condition, db_conn, monkeypatch, transport):
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,$2)", OWNER, int(condition != "revoked"))
    if condition == "disabled":
        await settings_repo.set_global_setting("live_audio_enabled", "off")
    if condition == "vertex_disabled":
        monkeypatch.setattr(live, "_vertex_live_enabled", lambda: False)
    if condition == "already_live":
        monkeypatch.setattr(live, "ACTIVE_LIVE_SESSIONS", {OWNER})
    from app.repos import chats

    preference_reads = AsyncMock(wraps=chats.db_query)
    monkeypatch.setattr(chats, "db_query", preference_reads)
    path = url(OWNER, "live-vertex" if condition == "vertex_disabled" else "live")
    if condition == "disabled":
        async with asyncio.timeout(4), quart_app.test_client().websocket(path) as ws:
            event = await ws.receive_json()
            assert event["type"] == "fatal" and event["reason"] == "disabled"
    else:
        closed = await websocket_close_event(quart_app, path)
        assert closed["code"] == {"revoked": 4003, "vertex_disabled": 4403, "already_live": 4009}[condition]
    preference_reads.assert_not_awaited()
    transport.aio.live.connect.assert_not_called()
    if condition != "already_live":
        assert OWNER not in live.ACTIVE_LIVE_SESSIONS
