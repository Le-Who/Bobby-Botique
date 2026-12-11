"""Native PTB commands and PostgreSQL save/restore, including old rows and concurrent writers."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from telegram import Update
from telegram.ext import CallbackQueryHandler, CommandHandler

from app.db.rls import create_rls_policies
from app.handlers import cb_conversations, cmd_conversations
from app.prompt_registry import DEFAULT_ROLES
from app.repos import chats
from app.repos import conversations as repo
from tests.integration.contracts.test_telegram_settings_reads import MenuWire, dispatch, make_application

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def owner(db, uid, prompt=None):
    await db.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db.execute("INSERT INTO chats(user_id,token_count,system_prompt) VALUES($1,20,$2)", uid, prompt)


async def turns(db, uid):
    return [
        (r["role"], r["content"])
        for r in await db.fetch("SELECT role,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", uid)
    ]


def telegram():
    wire = MenuWire()
    app = make_application(wire)
    app.add_handler(CommandHandler("save", cmd_conversations.save_conversation_command))
    app.add_handler(CommandHandler("switch", cmd_conversations.switch_conversation_command))
    app.add_handler(CallbackQueryHandler(cb_conversations.conv_switch_to_callback, pattern="^conv_switch_to:"))
    return app, wire


async def switch(app, wire, uid, cid, button):
    if not button:
        return json.loads(await dispatch(app, wire, uid, f"switch {cid}"))[0]
    user = {"id": uid, "is_bot": False, "first_name": "Owner"}
    msg = {"date": 1, "message_id": 13, "from": user, "chat": {"id": uid, "type": "private"}, "text": "saved"}
    cb = {"id": "synthetic", "from": user, "message": msg, "chat_instance": "local", "data": f"conv_switch_to:{cid}"}
    wire.calls.clear()
    await app.process_update(Update.de_json({"update_id": 3, "callback_query": cb}, app.bot))
    assert {m for m, _ in wire.calls} == {"answerCallbackQuery", "editMessageText"}
    return wire.calls


@pytest.mark.parametrize("profile", ["builtin", "composite", "freeform", "none", "empty", "personal"])
async def test_saving_and_switching_exact_role_through_real_bot(profile, db_conn):
    uid = 93211
    peer = uid + 1
    key, meta = next(iter(DEFAULT_ROLES.items()))
    prompt = {
        "builtin": meta["prompt"],
        "composite": meta["prompt"] + " keep this exact suffix",
        "freeform": "unregistered 🎨 custom instruction",
        "none": None,
        "empty": "",
        "personal": "custom role body",
    }[profile]
    await owner(db_conn, uid, prompt)
    await owner(db_conn, peer, "peer setting")
    await db_conn.execute(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user',E'\\t'),($1,'user','My first question? Details'),($1,'model','The answer'),($2,'user','Private peer turn')",
        uid,
        peer,
    )
    local_id = None
    if profile == "personal":
        local_id = await db_conn.fetchval(
            "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'Mine',$2) RETURNING id", uid, prompt
        )
        await db_conn.execute("INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'Not mine',$2)", peer, prompt)
    app, wire = telegram()
    async with app:
        for command, title in [("save", "My first question?"), ("save Named chat", "Named chat")]:
            received = json.loads(await dispatch(app, wire, uid, command))[0][0][1]["text"]
            row = await db_conn.fetchrow("SELECT * FROM conversations WHERE user_id=$1 ORDER BY id DESC LIMIT 1", uid)
            assert received == f"✅ Беседа сохранена с ID: {row['id']}" and row["title"] == title
            snap = row["role_snapshot"]
            assert snap["v"] == 1 and snap["prompt"] == prompt
            assert row["role_id"] == local_id
            if profile in {"builtin", "composite"}:
                assert snap["key"] == key and snap["title"] == meta["title"] and row["role_type"] is None
            if profile == "personal":
                assert row["role_type"] == "user_role" and snap["title"] == "Mine"
        for button in (False, True):
            await db_conn.execute("UPDATE chats SET system_prompt='unrelated' WHERE user_id=$1", uid)
            await db_conn.execute("DELETE FROM active_chat_messages WHERE user_id=$1", uid)
            await switch(app, wire, uid, row["id"], button)
            assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", uid) == prompt
            assert await turns(db_conn, uid) == [
                ("user", "\t"),
                ("user", "My first question? Details"),
                ("model", "The answer"),
            ]
            await switch(app, wire, peer, row["id"], button)
            assert await turns(db_conn, peer) == [("user", "Private peer turn")]
            assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", peer) == "peer setting"
        if local_id:
            await db_conn.execute("UPDATE user_roles SET prompt='edited role' WHERE id=$1", local_id)
            await switch(app, wire, uid, row["id"], False)
            assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", uid) == "edited role"
            await db_conn.execute("DELETE FROM user_roles WHERE id=$1", local_id)
            await switch(app, wire, uid, row["id"], True)
            assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", uid) == prompt
    exported = await repo.export_user_conversations(uid)
    assert len(exported) == 2 and all(c["role_snapshot"]["prompt"] == prompt for c in exported)


async def test_legacy_numeric_and_unknown_role_do_not_reinterpret_history(db_conn):
    uid = 93212
    await owner(db_conn, uid, "current")
    rid = await db_conn.fetchval("INSERT INTO roles(key,title,prompt) VALUES('local','Existing','known') RETURNING id")
    cid = await db_conn.fetchval(
        "INSERT INTO conversations(user_id,title,role_type,role_id) VALUES($1,'old','role',$2) RETURNING id", uid, rid
    )
    assert await repo.switch_to_conversation(uid, cid)
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", uid) == "known"
    await db_conn.execute("UPDATE roles SET prompt='new revision' WHERE id=$1", rid)
    assert await repo.switch_to_conversation(uid, cid)
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", uid) == "new revision"
    old = await db_conn.fetchval("INSERT INTO conversations(user_id,title) VALUES($1,'old unknown') RETURNING id", uid)
    assert await repo.switch_to_conversation(uid, old)
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", uid) == "new revision"
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','keep')", uid)
    await db_conn.execute(
        """UPDATE conversations SET role_snapshot='{"v":8,"prompt":"future"}'::jsonb WHERE id=$1""", old
    )
    assert not await repo.switch_to_conversation(uid, old)
    assert await turns(db_conn, uid) == [("user", "keep")]


async def test_role_account_state_and_copy_keep_the_same_snapshot(db_conn, contract_pool, monkeypatch):
    uid = 93213
    await owner(db_conn, uid, "before")
    await db_conn.execute("UPDATE chats SET context_summary='first topic' WHERE user_id=$1", uid)
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','initial')", uid)
    saved_header = asyncio.Event()
    release = asyncio.Event()
    query = repo.db_query

    async def blocked(sql, *args, **kwargs):
        if sql.startswith("CALL save_chat_to_conversation"):
            saved_header.set()
            await release.wait()
        return await query(sql, *args, **kwargs)

    monkeypatch.setattr(repo, "db_query", blocked)
    job = asyncio.create_task(repo.save_conversation(uid, None))
    try:
        await asyncio.wait_for(saved_header.wait(), 4)
        async with contract_pool.acquire() as source:
            await source.execute(
                "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','only in the next snapshot')",
                uid,
            )
            source_pid = source.get_server_pid()
            changed = asyncio.create_task(
                source.execute(
                    "UPDATE chats SET system_prompt='after',context_summary='next topic' WHERE user_id=$1", uid
                )
            )
            try:
                async with asyncio.timeout(4):
                    while not await db_conn.fetchval("SELECT cardinality(pg_blocking_pids($1))>0", source_pid):
                        await asyncio.sleep(0)
            finally:
                release.set()
                await asyncio.wait_for(changed, 4)
        cid = await asyncio.wait_for(job, 4)
    finally:
        release.set()
        await asyncio.gather(job, return_exceptions=True)
    row = await db_conn.fetchrow(
        "SELECT title,role_snapshot,summary FROM conversations WHERE user_id=$1 AND id=$2", uid, cid
    )
    assert row["title"] == "initial" and row["role_snapshot"]["prompt"] == "before" and row["summary"] == "first topic"
    assert [r["content"] for r in await repo.get_conversation_messages(cid, uid)] == ["initial"]
    assert tuple(await db_conn.fetchrow("SELECT system_prompt,context_summary FROM chats WHERE user_id=$1", uid)) == (
        "after",
        "next topic",
    )
    await db_conn.execute("UPDATE chats SET private_data_blocked=true WHERE user_id=$1", uid)
    assert await repo.save_conversation(uid, None) is None
    assert await repo.get_conversation_count(uid) == 1
    assert not await repo.switch_to_conversation(uid, cid)
    assert [turn[1] for turn in await turns(db_conn, uid)] == ["initial", "only in the next snapshot"]


async def test_restricted_registered_owner_can_save_and_restore_without_global_role_write(
    db_conn, contract_database_url, monkeypatch
):
    uid = 93214
    await owner(db_conn, uid, "mine")
    await owner(db_conn, uid + 1, "other")
    forbidden = await db_conn.fetchval(
        "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'second','peer') RETURNING id", uid + 1
    )
    name = "saved_owner_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{name}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{name}"')
        await db_conn.execute(f'GRANT SELECT ON roles,user_roles TO "{name}"')
        await db_conn.execute(f'GRANT SELECT,UPDATE ON users,chats TO "{name}"')
        await db_conn.execute(
            f'GRANT SELECT,INSERT,DELETE ON conversations,conversation_messages,active_chat_messages TO "{name}"'
        )
        await db_conn.execute(f'GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO "{name}"')

        async def configure(sql, params=()):
            return await db_conn.fetch(sql, *params)

        for table in ("users", "chats", "conversations", "active_chat_messages", "conversation_messages", "user_roles"):
            await create_rls_policies(table, configure)
            assert await db_conn.fetchval("SELECT relrowsecurity FROM pg_class WHERE oid=to_regclass($1)", table)

        async def scoped(c):
            await c.execute(f'SET ROLE "{name}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=1, setup=scoped) as pool:
            monkeypatch.setattr(repo.db_manager, "pool", pool)
            assert not await pool.fetchval("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")
            assert await repo.save_conversation(uid, "invalid", "user_role", forbidden) is None
            cid = await repo.save_conversation(uid, "permitted")
            assert cid is not None and [r["id"] for r in await repo.get_user_conversations(uid)] == [cid]
            assert await repo.switch_to_conversation(uid, cid) and not await repo.switch_to_conversation(uid + 1, cid)
    finally:
        await db_conn.execute(f'DROP OWNED BY "{name}"')
        await db_conn.execute(f'DROP ROLE "{name}"')


async def test_additive_upgrade_does_not_backfill_and_ddl_can_roll_back(db_conn):
    assert (await db_conn.fetchval("SELECT current_database()")).startswith("gemaibot_test_contract_")
    uid = 93219
    await owner(db_conn, uid, "not historical")
    await db_conn.execute("ALTER TABLE public.conversations DROP COLUMN role_snapshot")
    cid = await db_conn.fetchval(
        "INSERT INTO conversations(user_id,title) VALUES($1,'predates upgrade') RETURNING id", uid
    )
    migration = (
        Path(__file__).resolve().parents[3] / "scripts/migrations/084_saved_conversation_role_snapshot.sql"
    ).read_text()
    tx = db_conn.transaction()
    await tx.start()
    try:
        await db_conn.execute(migration)
        assert await db_conn.fetchval("SELECT role_snapshot FROM conversations WHERE id=$1", cid) is None
    finally:
        await tx.rollback()
    col = "SELECT count(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='conversations' AND column_name='role_snapshot'"
    assert await db_conn.fetchval(col) == 0
    await db_conn.execute(migration)
    await db_conn.execute(migration)
    assert await db_conn.fetchval(col) == 1 and await repo.switch_to_conversation(uid, cid)
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", uid) == "not historical"
    assert await repo.save_conversation(uid, "new snapshot") is not None


@pytest.mark.parametrize("button", [False, True])
async def test_imported_archive_restores_before_any_chat_exists(db_conn, button):
    uid = 93221
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($1+1::bigint,1)", uid)
    rid = await db_conn.fetchval(
        "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'my role','my instruction') RETURNING id", uid
    )
    cid = await repo.save_conversation(uid, "Imported", "user_role", rid)
    await db_conn.execute(
        "INSERT INTO conversation_messages(conversation_id,owner_user_id,role,content) VALUES($1,$2,'user','restore the turn')",
        cid,
        uid,
    )
    assert not await db_conn.fetchval("SELECT EXISTS(SELECT FROM chats WHERE user_id=$1)", uid)
    app, wire = telegram()
    async with app:
        await switch(app, wire, uid + 1, cid, button)
        assert not await db_conn.fetchval("SELECT EXISTS(SELECT FROM chats WHERE user_id=$1)", uid + 1)
        await switch(app, wire, uid, cid, button)
    live = await chats.get_user_chat(uid)
    assert live._has_persisted_chat and live.system_prompt == "my instruction"
    assert live.history == [{"role": "user", "parts": ["restore the turn"]}]


@pytest.mark.parametrize("blocked", [False, True])
async def test_restore_waits_for_concurrent_first_initializer(db_conn, contract_pool, blocked):
    uid = 93222
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    cid = await db_conn.fetchval(
        """INSERT INTO conversations(user_id,title,role_snapshot)
                                  VALUES($1,'literal','{"v":1,"prompt":"saved literal"}'::jsonb) RETURNING id""",
        uid,
    )
    await db_conn.execute(
        "INSERT INTO conversation_messages(conversation_id,owner_user_id,role,content) VALUES($1,$2,'model','saved turn')",
        cid,
        uid,
    )
    async with contract_pool.acquire() as writer:
        tx = writer.transaction()
        await tx.start()
        try:
            await writer.execute(
                """INSERT INTO chats(user_id,model,search_enabled,private_data_blocked,system_prompt)
                                    VALUES($1,'independent choice',true,$2,'prior')""",
                uid,
                blocked,
            )
            await writer.execute(
                "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','prior turn')", uid
            )
            pid = writer.get_server_pid()
            task = asyncio.create_task(repo.switch_to_conversation(uid, cid))
            async with asyncio.timeout(4):
                while not await db_conn.fetchval(
                    "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE $1::int=ANY(pg_blocking_pids(pid)))", pid
                ):
                    await asyncio.sleep(0)
        finally:
            await tx.commit()
        assert await asyncio.wait_for(task, 4) is (not blocked)
    assert tuple(
        await db_conn.fetchrow("SELECT model,search_enabled,system_prompt FROM chats WHERE user_id=$1", uid)
    ) == ("independent choice", True, "prior" if blocked else "saved literal")
    assert await turns(db_conn, uid) == ([("user", "prior turn")] if blocked else [("model", "saved turn")])
