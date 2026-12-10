"""Real Telegram routing and voice queue capture with migrated PostgreSQL; no external speech or data."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.ext import CallbackQueryHandler, MessageHandler, filters

from app import state, voice_engine
from app.handlers import cb_ai_actions, cb_smart_actions, messages
from app.intent_router import IntentResult
from app.repos import chats
from app.voice_intent import build_voice_source_key
from tests.integration.contracts.test_telegram_settings_reads import MenuWire, make_application

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID, PEER = 837181, 837182
REPLY = "Ответ с локального тестового стенда."
TRIGGER = "Какая погода? Ответь голосом."


class TelegramWire(MenuWire):
    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        if url.endswith("/sendChatAction"):
            return 200, b'{"ok":true,"result":true}'
        return await super().do_request(url, method, request_data, *args, **kwargs)


@pytest.mark.parametrize("profile", ["custom", "empty", "default", "legacy", "absent", "blocked"])
async def test_actual_read_aloud_and_direct_reply_keep_settings_and_ignore_history(profile, db_conn, monkeypatch):
    state.purge_user_runtime_state(UID)
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", UID, PEER)
    await db_conn.execute("INSERT INTO chats(user_id,voice_id,tts_temperature) VALUES($1,'peer voice',0.97)", PEER)
    if profile != "absent":
        voice = {"custom": "Kore", "empty": "", "legacy": "legacy hidden", "blocked": "blocked hidden"}.get(profile)
        temp = {"custom": 0.61, "empty": 0.0, "legacy": 1.2, "blocked": 0.3}.get(profile)
        await db_conn.execute(
            """INSERT INTO chats(user_id,token_count,system_prompt,context_summary,voice_id,tts_temperature,memory_epoch,private_data_blocked)
               VALUES($1,$2,'private instructions','compressed private history',$3,$4,31,$5)""",
            UID,
            None if profile == "legacy" else 7,
            voice,
            temp,
            profile == "blocked",
        )
        await db_conn.execute(
            "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','unrelated historical turn')", UID
        )
    original_query = chats.db_query
    projections = []

    async def capture(sql, args=None, **kwargs):
        result = await original_query(sql, args, **kwargs)
        if "c.voice_id" in sql and args == (UID,):
            projections.append(" ".join(sql.split()))
        return result

    monkeypatch.setattr(chats, "db_query", capture)
    monkeypatch.setattr("app.middleware.debounce._DEFAULT_WINDOW_S", 0)
    monkeypatch.setattr("app.cache.redis_client", None)
    monkeypatch.setattr("app.intent_router.try_direct_intent", AsyncMock(return_value=IntentResult(REPLY)))
    manager = voice_engine.VoiceReplyManager()
    monkeypatch.setattr(voice_engine, "_voice_reply_manager", manager)
    gate = asyncio.Event()

    async def idle(_user_id):
        await gate.wait()

    monkeypatch.setattr(manager, "_run_user_queue", idle)
    monkeypatch.setattr(manager, "_schedule_refresh", lambda _: None)
    wire = TelegramWire()
    app = make_application(wire)
    app.add_handler(CallbackQueryHandler(cb_ai_actions.tts_reply_callback, pattern="^tts_reply$"))
    app.add_handler(CallbackQueryHandler(cb_smart_actions.intent_route_callback, pattern="^intent_route:"))
    app.add_handler(MessageHandler(filters.TEXT, messages.handle_request))
    user = {"id": UID, "is_bot": False, "first_name": "Fixture"}
    try:
        async with app:
            for index, route in enumerate(["tts_reply", "intent_route:tts", "direct"], 1):
                msg = {
                    "message_id": 19 + index,
                    "date": 1,
                    "chat": {"id": UID, "type": "private"},
                    "from": user,
                    "text": REPLY if route != "direct" else TRIGGER,
                }
                body = (
                    {"message": msg}
                    if route == "direct"
                    else {
                        "callback_query": {
                            "id": str(index),
                            "from": user,
                            "chat_instance": "fixture",
                            "data": route,
                            "message": msg,
                        }
                    }
                )
                wire.calls.clear()
                await app.process_update(Update.de_json({"update_id": index, **body}, app.bot))
                if route == "direct":
                    assert any(op == "sendMessage" and data["text"] == REPLY for op, data in wire.calls), wire.calls
                else:
                    assert sum(op == "answerCallbackQuery" for op, _ in wire.calls) == 1
        expected_count = 0 if profile in {"absent", "blocked"} else 3
        jobs = list(manager._queues.get(UID, []))
        assert len(jobs) == manager._retained_jobs == expected_count
        for job, mid in zip(jobs, [20, 21, 55]):
            assert job.user_id == job.chat_id == UID and job.reply_to_message_id == mid and job.response_text == REPLY
            assert job.voice == ("Kore" if profile == "custom" else "")
            expected_temp = {"custom": 0.61, "empty": 0.0}.get(profile)
            assert job.tts_temperature == (pytest.approx(expected_temp) if expected_temp is not None else None)
            assert job.expected_epoch == 31
            assert job.source_key.partition(":")[2] == build_voice_source_key("test", UID, mid).partition(":")[2]
        assert len(projections) == 3, projections
        assert all(
            sql.startswith("SELECT c.voice_id, c.tts_temperature FROM public.users")
            and "active_chat_messages" not in sql
            and "system_prompt" not in sql
            for sql in projections
        ), projections
    finally:
        await manager.close()
        state.purge_user_runtime_state(UID)


async def test_playback_projection_needs_no_grant_on_history_or_private_prompt(
    db_conn, contract_database_url, monkeypatch
):
    from uuid import uuid4

    import asyncpg

    from app.database import db_manager
    from app.db.rls import create_rls_policies

    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", UID, PEER)
    await db_conn.execute(
        "INSERT INTO chats(user_id,voice_id,tts_temperature) VALUES($1,'Kore',0.4),($2,'other',0.8)", UID, PEER
    )

    async def configure(sql, params=()):
        return await db_conn.fetch(sql, *params)

    for table in ("users", "chats"):
        await db_conn.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        await create_rls_policies(table, configure)
    role = "speech_fixture_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT(user_id) ON users TO "{role}"')
        await db_conn.execute(f'GRANT SELECT(user_id,token_count,voice_id,tts_temperature) ON chats TO "{role}"')

        async def assume(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=1, setup=assume) as pool:
            assert not await pool.fetchval(
                "SELECT has_table_privilege(current_user,'active_chat_messages','SELECT') OR has_column_privilege(current_user,'chats','system_prompt','SELECT')"
            )
            monkeypatch.setattr(db_manager, "pool", pool)
            for uid, voice, temperature in [(UID, "Kore", 0.4), (PEER, "other", 0.8), (UID + 2, None, None)]:
                actual = await chats.get_voice_reply_settings(uid)
                assert actual.voice_id == voice and actual.tts_temperature == (
                    pytest.approx(temperature) if temperature is not None else None
                )
            assert not await pool.fetchval("SELECT has_column_privilege(current_user,'chats','memory_epoch','SELECT')")
            await db_conn.execute(f'GRANT SELECT(memory_epoch) ON chats TO "{role}"')
            actual = await chats.get_direct_speech_settings(UID)
            assert actual.voice_id == "Kore" and actual.tts_temperature == pytest.approx(0.4)
            assert actual.memory_epoch == await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", UID)
            assert not await pool.fetchval("SELECT current_setting('app.is_admin',true)='true'")
            assert await pool.fetchval("SELECT count(user_id) FROM chats") == 0
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')
