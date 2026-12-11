"""Check the Live settings response against committed state on independent connections."""

import asyncio

import pytest
from quart import request

from app import web_miniapp
from app.repos import chats
from app.web import quart_app
from tests.factories import make_valid_init_data

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("change", ["none", "generation", "blocked"])
async def test_live_patch_reports_conflicting_save_without_false_success(change, contract_pool, db_conn, monkeypatch):
    user_id = 83271
    await db_conn.execute("INSERT INTO users(user_id, is_authorized) VALUES($1, 1)", user_id)
    epoch = await db_conn.fetchval(
        """INSERT INTO chats(user_id, live_voice_name, ltm_enabled)
           VALUES($1, 'Kore', true) RETURNING memory_epoch""",
        user_id,
    )
    original = chats.db_query

    async def read_then_change(sql, params, *, conn):
        rows = await original(sql, params, conn=conn)
        if not sql.lstrip().startswith("SELECT"):
            return rows
        owner = params[0]
        async with contract_pool.acquire() as peer:
            if change == "generation":
                assert (
                    await peer.fetchval(
                        "UPDATE chats SET ltm_enabled=false WHERE user_id=$1 RETURNING memory_epoch", owner
                    )
                    != epoch
                )
            elif change == "blocked":
                await peer.execute("UPDATE chats SET private_data_blocked=true WHERE user_id=$1", owner)
        return rows

    monkeypatch.setattr(chats, "db_query", read_then_change)
    headers = {"Authorization": "tma " + make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user_id=user_id)}
    client = quart_app.test_client()

    async def save_voice():
        return await client.patch("/webapp/api/live-settings", headers=headers, json={"live_voice_name": "Aoede"})

    response = await save_voice()
    stored = await db_conn.fetchval("SELECT live_voice_name FROM chats WHERE user_id=$1", user_id)
    if change == "none":
        assert response.status_code == 200 and stored == "Aoede"
        assert (await response.get_json())["live_settings"]["live_voice_name"] == stored
    else:
        assert stored == "Kore"
        assert response.status_code == 409 and await response.get_json() == {"error": "state_changed"}
        monkeypatch.setattr(chats, "db_query", original)
        if change == "blocked":
            await db_conn.execute("UPDATE chats SET private_data_blocked=false WHERE user_id=$1", user_id)
        retry = await save_voice()
        assert retry.status_code == 200 and (await retry.get_json())["live_settings"]["live_voice_name"] == "Aoede"
        assert await db_conn.fetchval("SELECT live_voice_name FROM chats WHERE user_id=$1", user_id) == "Aoede"


@pytest.mark.parametrize("race", ["live_last", "reset_last", "disjoint_live", "same_live_field", "first_concurrent"])
async def test_committed_live_fields_and_chat_reset_do_not_overwrite_each_other(race, db_conn, monkeypatch):
    user_id = 83279
    await db_conn.execute("INSERT INTO users(user_id, is_authorized) VALUES($1, 1)", user_id)
    if race != "first_concurrent":
        await db_conn.execute(
            """INSERT INTO chats(user_id, token_count, context_summary, live_voice_name, live_thinking_level)
               VALUES($1, 33, 'synthetic previous context', 'Kore', 'low')""",
            user_id,
        )
        await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','old')", user_id)
    client = quart_app.test_client()
    headers = {"Authorization": "tma " + make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user_id=user_id)}
    read, resume = asyncio.Event(), asyncio.Event()
    original = chats.db_query

    async def paused_read(sql, params, *, conn):
        rows = await original(sql, params, conn=conn)
        if sql.lstrip().startswith("SELECT") and request.headers.get("X-Test-Request") == "delayed":
            read.set()
            await asyncio.wait_for(resume.wait(), 5)
        return rows

    monkeypatch.setattr(chats, "db_query", paused_read)

    async def call(kind, tag):
        h = {**headers, "X-Test-Request": tag}
        if kind == "reset":
            return await client.post("/webapp/api/context/reset", headers=h)
        body = {
            "voice": {"live_voice_name": "Aoede"},
            "other_voice": {"live_voice_name": "Puck"},
            "thinking": {"live_thinking_level": "high"},
        }
        return await client.patch("/webapp/api/live-settings", headers=h, json=body[kind])

    first_returning, last_returning = {
        "live_last": ("reset", "voice"),
        "reset_last": ("voice", "reset"),
        "disjoint_live": ("thinking", "voice"),
        "same_live_field": ("other_voice", "voice"),
        "first_concurrent": ("thinking", "voice"),
    }[race]
    if last_returning == "reset":
        delayed = None
        try:
            async with db_conn.transaction():
                pid = await db_conn.fetchval("SELECT pg_backend_pid()")
                await db_conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
                delayed = asyncio.create_task(call("reset", "delayed"))
                async with asyncio.timeout(5):
                    while not await db_conn.fetchval(
                        "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE datname=current_database() "
                        "AND $1::int=ANY(pg_blocking_pids(pid)))",
                        pid,
                    ):
                        await asyncio.sleep(0.005)
                assert (await call("voice", "first")).status_code == 200
        finally:
            if delayed is not None:
                later = await asyncio.wait_for(delayed, 5)
    else:
        delayed = asyncio.create_task(call(last_returning, "delayed"))
        try:
            await asyncio.wait_for(read.wait(), 5)
            assert (await call(first_returning, "first")).status_code == 200
        finally:
            resume.set()
            later = await asyncio.wait_for(delayed, 5)
    if race == "first_concurrent":
        assert later.status_code == 409 and await later.get_json() == {"error": "state_changed"}
        later = await call(last_returning, "retry")
    assert later.status_code == 200
    row = await db_conn.fetchrow(
        "SELECT live_voice_name, live_thinking_level, token_count, context_summary FROM chats WHERE user_id=$1", user_id
    )
    assert row["live_voice_name"] == "Aoede"
    assert row["live_thinking_level"] == ("high" if race in {"disjoint_live", "first_concurrent"} else "low")
    if race != "reset_last":
        result = (await later.get_json())["live_settings"]
        assert (
            result["live_voice_name"] == row["live_voice_name"]
            and result["live_thinking_level"] == row["live_thinking_level"]
        )
    reset = "reset" in (first_returning, last_returning) or race == "first_concurrent"
    assert row["token_count"] == (0 if reset else 33)
    assert row["context_summary"] == (None if reset else "synthetic previous context")
    assert await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", user_id) == int(
        not reset
    )


@pytest.mark.parametrize("before", ["missing", "legacy", "legacy_blocked"])
async def test_first_live_save_preserves_legacy_values_and_uses_existing_account(before, db_conn):
    user_id = 83288
    await db_conn.execute("INSERT INTO users(user_id, is_authorized) VALUES($1, 1)", user_id)
    if before != "missing":
        await db_conn.execute(
            """INSERT INTO chats(user_id, token_count, temperature, private_data_blocked, live_thinking_level)
               VALUES ($1, NULL, .75, $2, 'medium')""",
            user_id,
            before == "legacy_blocked",
        )
    client = quart_app.test_client()
    headers = {"Authorization": "tma " + make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user_id=user_id)}
    no_change = await client.patch("/webapp/api/live-settings", headers=headers, json={"unrecognized": "anything"})
    assert no_change.status_code == 200 and (await no_change.get_json())["note"] == "no_changes"
    assert await db_conn.fetchval("SELECT count(*) FROM chats WHERE user_id=$1", user_id) == int(before != "missing")
    reply = await client.patch("/webapp/api/live-settings", headers=headers, json={"live_voice_name": "Aoede"})
    row = await db_conn.fetchrow("SELECT * FROM chats WHERE user_id=$1", user_id)
    if before == "legacy_blocked":
        assert reply.status_code == 409 and row["live_voice_name"] is None and row["token_count"] is None
        return
    assert reply.status_code == 200
    assert (await reply.get_json())["live_settings"]["live_voice_name"] == row["live_voice_name"] == "Aoede"
    assert row["token_count"] == 0
    assert row["temperature"] == (None if before == "missing" else 0.75)
    assert row["live_thinking_level"] == (None if before == "missing" else "medium")


@pytest.mark.parametrize("change", ["legacy_generation", "recreated_chat", "account_removed"])
async def test_live_edit_does_not_cross_a_legacy_generation_or_recreate_removed_data(change, db_conn, monkeypatch):
    user_id = 83292
    await db_conn.execute("INSERT INTO users(user_id, is_authorized) VALUES($1, 1)", user_id)
    await db_conn.execute(
        "INSERT INTO chats(user_id,token_count,ltm_enabled,live_voice_name) VALUES($1,$2,true,'Kore')",
        user_id,
        None if change == "legacy_generation" else 7,
    )
    original = chats.db_query

    async def at_snapshot(sql, params, *, conn):
        rows = await original(sql, params, conn=conn)
        if sql.lstrip().startswith("SELECT"):
            if change == "legacy_generation":
                await db_conn.execute("UPDATE chats SET ltm_enabled=false WHERE user_id=$1", user_id)
            elif change == "recreated_chat":
                await db_conn.execute("DELETE FROM chats WHERE user_id=$1", user_id)
                await db_conn.execute("INSERT INTO chats(user_id, live_voice_name) VALUES($1, 'Puck')", user_id)
            else:
                await db_conn.execute("DELETE FROM users WHERE user_id=$1", user_id)
        return rows

    monkeypatch.setattr(chats, "db_query", at_snapshot)
    headers = {"Authorization": "tma " + make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user_id=user_id)}
    response = await quart_app.test_client().patch(
        "/webapp/api/live-settings", headers=headers, json={"live_voice_name": "Aoede"}
    )
    assert response.status_code == 409 and await response.get_json() == {"error": "state_changed"}
    row = await db_conn.fetchrow("SELECT token_count, live_voice_name FROM chats WHERE user_id=$1", user_id)
    if change == "account_removed":
        assert row is None
    elif change == "legacy_generation":
        assert row["token_count"] is None and row["live_voice_name"] == "Kore"
    else:
        assert row["live_voice_name"] == "Puck"


async def test_failed_live_edit_rolls_back_legacy_initialization(db_conn):
    user_id = 83302
    await db_conn.execute("INSERT INTO users(user_id, is_authorized) VALUES($1, 1)", user_id)
    await db_conn.execute("INSERT INTO chats(user_id, token_count) VALUES($1, NULL)", user_id)
    await db_conn.execute("ALTER TABLE chats ADD CHECK (live_voice_name <> 'Aoede')")
    headers = {"Authorization": "tma " + make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user_id=user_id)}
    response = await quart_app.test_client().patch(
        "/webapp/api/live-settings", headers=headers, json={"live_voice_name": "Aoede"}
    )
    assert response.status_code == 500 and await response.get_json() == {"error": "internal_error"}
    row = await db_conn.fetchrow("SELECT token_count, live_voice_name FROM chats WHERE user_id=$1", user_id)
    assert row["token_count"] is None and row["live_voice_name"] is None


async def test_generic_initial_insert_still_accepts_explicit_live_defaults(db_conn):
    user_id = 83307
    await db_conn.execute("INSERT INTO users(user_id, is_authorized) VALUES($1, 1)", user_id)
    first = await chats.get_user_chat(user_id)
    assert first is not None and not first._has_persisted_chat
    first.live_voice_name, first.live_thinking_level, first.live_connection_mode = "Puck", "high", "standard"
    assert await chats.update_user_chat(user_id, first)
    record = await db_conn.fetchrow(
        "SELECT live_voice_name, live_thinking_level, live_connection_mode FROM chats WHERE user_id=$1", user_id
    )
    assert tuple(record) == ("Puck", "high", "standard")
