"""Dispatch real Telegram /start commands without sending network messages."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
from telegram import Update
from telegram.ext import Application, CommandHandler
from telegram.request import BaseRequest

from app.handlers.commands import start_command

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class CommandWire(BaseRequest):
    read_timeout = 1

    def __init__(self):
        self.sent = []

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        action = url.rsplit("/", 1)[-1]
        if action == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "Fixture", "username": "fixture_bot"}
        elif action == "deleteMessage":
            result = True
        else:
            assert action == "sendMessage" and request_data is not None
            data = request_data.parameters
            self.sent.append(data["text"])
            result = {
                "message_id": len(self.sent) + 90,
                "date": 1,
                "chat": {"id": data["chat_id"], "type": "private"},
                "text": data["text"],
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()


@pytest.fixture
async def start_app(monkeypatch, db_conn):
    query, answer = "A synthetic question?", "A synthetic answer."
    context = json.dumps({"q": query, "a": answer}, ensure_ascii=False)
    monkeypatch.setattr("app.cache.redis_client", SimpleNamespace(get=AsyncMock(return_value=context)))
    monkeypatch.setattr("app.providers.get_provider_router", lambda: object())
    ai = AsyncMock(return_value=(answer, None))
    monkeypatch.setattr("app.process_policies.execute_text_process", ai)
    await db_conn.execute(
        """INSERT INTO daily_trivia_puzzles(puzzle_date, questions, status)
           VALUES ('2030-05-01', $1::jsonb, 'ready')""",
        [
            {
                "id": 1,
                "question": query,
                "options": ["a", "b", "c", "d"],
                "correct_index": 0,
                "explanation": "Synthetic fact",
            }
        ],
    )
    wire = CommandWire()
    app = (
        Application.builder()
        .token("123:synthetic")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    app.add_handler(CommandHandler("start", start_command))

    async def follow(uid, kind):
        payload = "ctx_synthetic" if kind == "inline" else "trivia_q_20300501_0"
        update = Update.de_json(
            {
                "update_id": uid,
                "message": {
                    "message_id": 7,
                    "date": 1,
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid, "is_bot": False, "first_name": "Fixture"},
                    "text": f"/start {payload}",
                    "entities": [{"offset": 0, "length": 6, "type": "bot_command"}],
                },
            },
            app.bot,
        )
        await app.process_update(update)

    async with app:
        yield follow, wire, ai, query, answer


@pytest.mark.parametrize("kind", ["inline", "trivia"])
async def test_each_follow_appends_exactly_its_own_pair_without_rewriting_old_messages(db_conn, start_app, kind):
    follow, wire, ai, query, answer = start_app
    mismatches = []
    for count in (0, 1, 19, 20, 21, 30):
        uid = 87500 + count
        await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
        await db_conn.execute("INSERT INTO chats(user_id) VALUES($1)", uid)
        await db_conn.execute(
            """INSERT INTO active_chat_messages(user_id,role,content)
               SELECT $1, 'user', 'old-' || n FROM generate_series(1, $2::int)n""",
            uid,
            count,
        )
        sql = "SELECT id, role, content FROM active_chat_messages WHERE user_id=$1 ORDER BY id"
        old = await db_conn.fetch(sql, uid)
        for visit in (1, 2):
            await follow(uid, kind)
            if kind == "trivia":
                assert ai.await_args.args[0] == "trivia.explain" and ai.await_args.kwargs["user_id"] == uid
                query = ai.await_args.args[2][0]["parts"][0]
                assert answer in wire.sent[-1]
            else:
                assert "Контекст загружен" in wire.sent[-1]
            current = await db_conn.fetch(sql, uid)
            appended = [(r["role"], r["content"]) for r in current[len(old) :]]
            if current[: len(old)] != old or appended != [("user", query), ("model", answer)]:
                mismatches.append((count, visit, len(old), len(current), len(appended)))
            old = current
    assert not mismatches, mismatches


@pytest.mark.parametrize("kind", ["inline", "trivia"])
async def test_rejected_history_append_does_not_confirm_inline_context_or_hide_trivia_answer(db_conn, start_app, kind):
    follow, wire, _, _, answer = start_app
    uid = 87599
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute("INSERT INTO chats(user_id,private_data_blocked) VALUES($1,true)", uid)
    await follow(uid, kind)
    assert await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", uid) == 0
    if kind == "inline":
        assert "Контекст загружен" not in wire.sent[-1] and "повтор" in wire.sent[-1].lower()
    else:
        assert answer in wire.sent[-1]


@pytest.mark.parametrize("kind", ["inline", "trivia"])
@pytest.mark.parametrize("change", ["settings", "generation", "block", "first", "first_blocked"])
async def test_interleaved_chat_writer_does_not_lose_settings_or_cross_generation(
    db_conn, contract_pool, start_app, kind, change
):
    follow, wire, _, _, answer = start_app
    uid = 761020
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    if not change.startswith("first"):
        await db_conn.execute("INSERT INTO chats(user_id,model) VALUES($1,'old')", uid)
    sql = {
        "settings": "model='new', token_count=21, system_prompt='role-b', context_summary='new summary', search_enabled=true",
        "generation": "memory_epoch=nextval('memory_consent_epoch_seq')",
        "block": "private_data_blocked=true",
    }.get(change)
    async with contract_pool.acquire() as writer:
        async with writer.transaction():
            pid = await writer.fetchval("SELECT pg_backend_pid()")
            if sql is not None:
                await writer.execute(f"UPDATE chats SET {sql} WHERE user_id=$1", uid)
            else:
                await writer.execute(
                    "INSERT INTO chats(user_id,model,search_enabled,private_data_blocked) VALUES($1,'chosen',true,$2)",
                    uid,
                    change == "first_blocked",
                )
            pending = asyncio.create_task(follow(uid, kind))
            async with asyncio.timeout(10):
                while not pending.done():
                    if await db_conn.fetchval(
                        """SELECT EXISTS(SELECT FROM pg_stat_activity
                           WHERE datname=current_database() AND $1::int=ANY(pg_blocking_pids(pid)))""",
                        pid,
                    ):
                        break
                    await asyncio.sleep(0.005)
        await asyncio.wait_for(pending, 10)
    count = await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", uid)
    saved = change in ("settings", "first")
    assert count == (2 if saved else 0)
    if change.startswith("first"):
        assert tuple(await db_conn.fetchrow("SELECT model,search_enabled FROM chats WHERE user_id=$1", uid)) == (
            "chosen",
            True,
        )
    if change == "settings":
        meta = await db_conn.fetchrow(
            "SELECT model,token_count,system_prompt,context_summary,search_enabled FROM chats WHERE user_id=$1", uid
        )
        assert tuple(meta) == ("new", 21, "role-b", "new summary", True)
    if kind == "inline":
        assert ("Контекст загружен" in wire.sent[-1]) is saved
        if not saved:
            assert "повтор" in wire.sent[-1].lower()
    else:
        assert answer in wire.sent[-1]


async def test_first_use_and_legacy_zero_initialize_only_the_missing_fields(db_conn):
    from app.repos.chats import _default_model, append_chat_exchange

    uid, legacy, missing = 761021, 761022, 761023
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", uid, legacy)
    await db_conn.execute(
        """INSERT INTO chats(user_id,token_count,model,memory_epoch,system_prompt,search_enabled,ltm_enabled)
           VALUES($1,NULL,'chosen',0,'keep role',true,true)""",
        legacy,
    )
    assert not await append_chat_exchange(missing, "not stored", "not stored")
    assert await append_chat_exchange(uid, "first", "reply")
    assert await append_chat_exchange(legacy, "same", "same")
    assert tuple(await db_conn.fetchrow("SELECT token_count,model FROM chats WHERE user_id=$1", uid)) == (
        0,
        _default_model(),
    )
    assert tuple(
        await db_conn.fetchrow(
            "SELECT token_count,model,memory_epoch,system_prompt,search_enabled FROM chats WHERE user_id=$1", legacy
        )
    ) == (0, "chosen", 0, "keep role", True)


async def test_failed_second_message_rolls_back_first_chat_and_pair(db_conn):
    from app.repos.chats import append_chat_exchange

    uid = 761024
    await db_conn.execute("INSERT INTO users(user_id) VALUES($1)", uid)
    await db_conn.execute("ALTER TABLE active_chat_messages ADD CHECK(role <> 'model')")
    with pytest.raises(asyncpg.CheckViolationError):
        await append_chat_exchange(uid, "first", "rejected")
    for table in ("active_chat_messages", "chats"):
        assert not await db_conn.fetchval(f"SELECT EXISTS(SELECT FROM {table} WHERE user_id=$1)", uid)


async def test_append_needs_no_read_permission_on_historical_messages(contract_database_url, db_conn, monkeypatch):
    from app.database import db_manager
    from app.repos.chats import append_chat_exchange

    uid = 761025
    await db_conn.execute("INSERT INTO users(user_id) VALUES($1)", uid)
    await db_conn.execute(
        """INSERT INTO active_chat_messages(user_id,role,content)
           SELECT $1,'user','old' FROM generate_series(1,1000)""",
        uid,
    )
    role = "append_only_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT,UPDATE,INSERT ON chats,users TO "{role}"')
        await db_conn.execute(f'GRANT INSERT ON active_chat_messages TO "{role}"')
        await db_conn.execute(
            f'GRANT USAGE ON SEQUENCE active_chat_messages_id_seq,memory_consent_epoch_seq TO "{role}"'
        )

        async def assume_role(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=1, setup=assume_role) as pool:
            assert not await pool.fetchval("SELECT has_table_privilege('active_chat_messages','SELECT')")
            monkeypatch.setattr(db_manager, "pool", pool)
            assert await append_chat_exchange(uid, "new", "reply")
        assert await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", uid) == 1002
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"')
        await db_conn.execute(f'DROP ROLE "{role}"')


@pytest.mark.parametrize("fault", ["cancel", "sql"])
async def test_failure_before_commit_never_leaves_a_partial_exchange(db_conn, monkeypatch, fault):
    from app.repos import chats

    uid = 761026
    await db_conn.execute("INSERT INTO users(user_id) VALUES($1)", uid)

    async def fail_cleanup(*, conn, raise_on_error):
        assert raise_on_error is True
        assert await conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", uid) == 2
        if fault == "cancel":
            raise asyncio.CancelledError
        await conn.execute("SELECT 1 / 0")

    monkeypatch.setattr(chats, "clear_user_context", fail_cleanup)
    with pytest.raises(asyncio.CancelledError if fault == "cancel" else asyncpg.DivisionByZeroError):
        await chats.append_chat_exchange(uid, "first", "second")
    assert not await db_conn.fetchval("SELECT EXISTS(SELECT FROM active_chat_messages WHERE user_id=$1)", uid)
    assert not await db_conn.fetchval("SELECT EXISTS(SELECT FROM chats WHERE user_id=$1)", uid)
