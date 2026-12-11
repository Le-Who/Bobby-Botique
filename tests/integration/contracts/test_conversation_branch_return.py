"""Return the observed account's archived conversation without rewriting its preferences."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import pytest

from app.database import db_manager, set_user_context
from app.errors import DatabaseConnectionError
from app.handlers.cb_branches import branch_return_callback
from app.repos.branches import return_to_main
from app.repos.chat_turns import append_photo_turn
from app.repos.chats import get_photo_append_origin
from tests.integration.contracts.test_private_photo_completion import owner_pool as owner_pool
from tests.test_cb_branches import _make_update

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 982736
ORIGINAL = [{"role": "user", "parts": ["🍁 вопрос"]}, {"role": "model", "parts": ["Ответ"]}]
LIVE = [("user", "Branch only"), ("model", "Different answer")]
LEGACY = [
    {"content": ["старое", True, None], "parts": ["not used"]},
    {"role": "model", "parts": [{"text": "ответ"}, "🍁", False]},
    {"role": "user", "content": 42},
    {"role": "model", "parts": []},
]
CONVERTED = [("user", "старое True None"), ("model", "ответ 🍁 False"), ("user", "42"), ("model", "")]


async def seed(db, original=ORIGINAL, legacy_profile=False):
    await db.execute(
        "INSERT INTO users(user_id,is_authorized,is_deep_dive,deep_dive_thread_id) VALUES($1,1,true,'thread')", UID
    )
    await db.execute(
        "INSERT INTO conversation_branches(user_id,snapshot_history,label) VALUES($1,'[]','unrelated')", UID
    )
    branch = await db.fetchval(
        "INSERT INTO conversation_branches(user_id,snapshot_history,label) VALUES($1,$2,'whatif') RETURNING id",
        UID,
        original,
    )
    await db.execute(
        """INSERT INTO chats(user_id,branch_id,token_count,thinking_level,search_enabled,system_prompt,model,
     context_summary,ltm_enabled,temperature,voice_id,tts_temperature,live_voice_name,memory_epoch)
     VALUES($1,$2,$3,'low',false,'role','selected','summary',false,.3,'voice',.4,'live',0)""",
        UID,
        branch,
        None if legacy_profile else 71,
    )
    await db.executemany(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,$2,$3)", [(UID, *m) for m in LIVE]
    )
    return branch


async def physical(db):
    return (
        dict(await db.fetchrow("SELECT * FROM chats WHERE user_id=$1", UID)),
        [
            tuple(r)
            for r in await db.fetch(
                "SELECT id,role,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID
            )
        ],
        [
            tuple(r)
            for r in await db.fetch(
                "SELECT id,label,snapshot_history FROM conversation_branches WHERE user_id=$1 ORDER BY id", UID
            )
        ],
        dict(await db.fetchrow("SELECT * FROM users WHERE user_id=$1", UID)),
    )


async def test_return_replaces_same_length_persisted_history(db_conn, owner_pool):
    branch = await seed(db_conn)
    before = await physical(db_conn)
    update, query = _make_update(UID)
    await branch_return_callback(update, MagicMock())
    after = await physical(db_conn)
    assert "Вернулись" in query.message.reply_text.await_args.args[0]
    assert [(r, c) for _, r, c in after[1]] == [("user", "🍁 вопрос"), ("model", "Ответ")]
    assert after[0] == {**before[0], "branch_id": None} and after[3] == before[3]
    assert after[2] == [entry for entry in before[2] if entry[0] != branch]
    assert await return_to_main(UID) == "main" and await physical(db_conn) == after


@pytest.mark.parametrize(
    ("raw", "expected"), [(LEGACY, CONVERTED), (json.dumps(LEGACY), CONVERTED), ([], []), ("[]", [])]
)
async def test_archived_formats_without_access_to_active_bodies(db_conn, owner_pool, raw, expected):
    await seed(db_conn, raw)
    role = await db_manager.pool.fetchval("SELECT current_user")
    await db_conn.execute(
        f'REVOKE SELECT ON active_chat_messages FROM "{role}"; GRANT SELECT(user_id) ON active_chat_messages TO "{role}"'
    )
    await db_conn.execute(f'REVOKE UPDATE ON conversation_branches FROM "{role}"')
    assert not await db_manager.pool.fetchval(
        "SELECT has_table_privilege(current_user,'conversation_branches','UPDATE')"
    )
    assert not await db_manager.pool.fetchval(
        "SELECT has_column_privilege(current_user,'active_chat_messages','content','SELECT')"
    )
    assert await return_to_main(UID) == "restored"
    row, active, archive, _ = await physical(db_conn)
    assert row["branch_id"] is None and [(r, v) for _, r, v in active] == expected and len(archive) == 1


@pytest.mark.parametrize(
    "raw", [{}, [1], [{"role": None, "parts": ["not convertible"]}], "{invalid", json.dumps({"history": []}), "null"]
)
async def test_damaged_archive_keeps_current_branch_intact(db_conn, owner_pool, raw):
    await seed(db_conn, raw)
    before = await physical(db_conn)
    assert await return_to_main(UID) == "invalid" and await physical(db_conn) == before


async def test_hidden_legacy_pointer_is_not_a_visible_branch(db_conn, owner_pool):
    await seed(db_conn, legacy_profile=True)
    before = await physical(db_conn)
    assert await return_to_main(UID) == "main" and await physical(db_conn) == before


@pytest.mark.parametrize(
    ("target", "event", "condition"),
    [
        ("active_chat_messages", "DELETE", "OLD.role='model'"),
        ("active_chat_messages", "INSERT", "NEW.role='model'"),
        ("chats", "UPDATE OF branch_id", "NEW.branch_id IS NULL"),
        ("conversation_branches", "DELETE", "OLD.label='whatif'"),
    ],
)
async def test_rejected_step_rolls_back_every_part_of_the_return(db_conn, owner_pool, target, event, condition):
    await seed(db_conn)
    before = await physical(db_conn)
    await db_conn.execute(f"""CREATE FUNCTION skip_branch_fixture() RETURNS trigger LANGUAGE plpgsql AS $$
       BEGIN RETURN NULL; END $$;
       CREATE TRIGGER skip_branch_fixture BEFORE {event} ON {target}
       FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION skip_branch_fixture()""")
    assert await return_to_main(UID) == "changed" and await physical(db_conn) == before


@pytest.mark.parametrize("change", ["preferences", "branch", "generation"])
async def test_return_waits_for_committed_tip_without_retargeting(db_conn, owner_pool, change):
    branch = await seed(db_conn)
    async with db_manager.pool.acquire() as writer:
        async with writer.transaction():
            await set_user_context(UID, False, conn=writer)
            await writer.execute("SELECT pg_advisory_xact_lock($1)", UID)
            pid = await writer.fetchval("SELECT pg_backend_pid()")
            if change == "preferences":
                await writer.execute(
                    "UPDATE chats SET thinking_level='high',search_enabled=true,system_prompt='new',token_count=101 WHERE user_id=$1",
                    UID,
                )
                await writer.execute(
                    "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','latest branch turn')", UID
                )
            elif change == "branch":
                await writer.execute(
                    "UPDATE chats SET branch_id=(SELECT id FROM conversation_branches WHERE user_id=$1 AND label='unrelated') WHERE user_id=$1",
                    UID,
                )
            else:
                await writer.execute("UPDATE chats SET memory_epoch=memory_epoch+1 WHERE user_id=$1", UID)
            job = asyncio.create_task(return_to_main(UID))
            try:
                async with asyncio.timeout(4):
                    while not await db_conn.fetchval(
                        "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE datname=current_database() AND $1::int=ANY(pg_blocking_pids(pid)))",
                        pid,
                    ):
                        await asyncio.sleep(0.005)
            except BaseException:
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
                raise
    result = await job
    row, active, archive, _ = await physical(db_conn)
    if change == "preferences":
        assert result == "restored" and row["branch_id"] is None and row["token_count"] == 101
        assert (row["thinking_level"], row["search_enabled"], row["system_prompt"]) == ("high", True, "new")
        assert [v for _, _, v in active] == ["🍁 вопрос", "Ответ"] and len(archive) == 1
    else:
        assert result == "changed" and len(archive) == 2 and [(r, c) for _, r, c in active] == LIVE
        assert (row["branch_id"] != branch) == (change == "branch")


@pytest.mark.parametrize("committed", [False, True])
async def test_unknown_return_receipt_is_not_replayed(db_conn, owner_pool, monkeypatch, committed):
    await seed(db_conn)
    before = await physical(db_conn)
    pool = db_manager.pool
    attempts = []

    class Interrupted:
        def __getattr__(self, name):
            return getattr(pool, name)

        @asynccontextmanager
        async def acquire(self):
            attempts.append(True)
            async with pool.acquire() as conn:
                if committed:
                    yield conn
                else:
                    async with conn.transaction():
                        yield conn
                        raise DatabaseConnectionError("synthetic rollback")
            raise DatabaseConnectionError("synthetic lost acknowledgement")

    with monkeypatch.context() as m:
        m.setattr(db_manager, "pool", Interrupted())
        assert await return_to_main(UID) == "unconfirmed"
    after = await physical(db_conn)
    assert attempts == [True]
    if committed:
        assert (
            after[0]["branch_id"] is None
            and len(after[2]) == 1
            and [v for _, _, v in after[1]] == ["🍁 вопрос", "Ответ"]
        )
    else:
        assert before == after


async def test_pending_old_branch_turn_cannot_append_to_restored_main(db_conn, owner_pool):
    await seed(db_conn)
    origin = await get_photo_append_origin(UID)
    assert await return_to_main(UID) == "restored"
    assert await append_photo_turn(origin, expected_epoch=0, prompt="Late branch", answer="Do not append") == "stale"
    current = await get_photo_append_origin(UID)
    assert await append_photo_turn(current, expected_epoch=0, prompt="New main", answer="Append") == "saved"
    assert [v for _, _, v in (await physical(db_conn))[1]] == ["🍁 вопрос", "Ответ", "New main", "Append"]
