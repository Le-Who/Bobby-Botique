"""The what-if archive and its pointer are one operation for the current owner."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from app.database import db_manager, set_user_context
from app.errors import DatabaseConnectionError
from app.repos.branches import delete_branch, fork_current_chat, restore_branch
from app.repos.chats import _default_model
from tests.integration.contracts.test_private_photo_completion import owner_pool as owner_pool

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 982731
MESSAGES = [("user", "кавычки «🍁»\n{}"), ("model", ""), ("user", "три")]


async def seed(db, kind):
    await db.execute(
        "INSERT INTO users(user_id,is_authorized,is_deep_dive,deep_dive_thread_id) VALUES($1,1,true,'thread')", UID
    )
    if kind != "missing":
        await db.execute(
            """INSERT INTO chats(user_id,token_count,model,system_prompt,context_summary,search_enabled,thinking_level,
                      ltm_enabled,voice_id,tts_temperature,live_voice_name,memory_epoch)
               VALUES($1,$2,'selected','prompt','summary',true,'low',false,'voice',0.3,'live',0)""",
            UID,
            None if kind == "legacy" else 31,
        )
    await db.executemany(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,$2,$3)",
        [(UID, role, content) for role, content in MESSAGES],
    )


async def selected(db):
    return await db.fetchval("SELECT branch_id FROM chats WHERE user_id=$1", UID)


async def archives(db):
    return [r[0] for r in await db.fetch("SELECT id FROM conversation_branches WHERE user_id=$1 ORDER BY id", UID)]


def history(messages):
    return [{"role": role, "parts": [content]} for role, content in messages]


@pytest.mark.parametrize("kind", ["established", "missing", "legacy"])
async def test_fork_persists_visible_history_once_and_leaves_the_owner_settings_alone(db_conn, owner_pool, kind):
    await seed(db_conn, kind)
    before = await db_conn.fetchrow("SELECT * FROM chats WHERE user_id=$1", UID)
    assert await fork_current_chat(UID) == "created"
    branch = await selected(db_conn)
    assert branch and await archives(db_conn) == [branch]
    expected = history(MESSAGES) if kind == "established" else []
    assert await restore_branch(UID, branch) == expected
    after = dict(await db_conn.fetchrow("SELECT * FROM chats WHERE user_id=$1", UID))
    if kind == "established":
        assert after == {**before, "branch_id": branch}
    else:
        assert after["token_count"] == 0 and after["model"] == _default_model()
        assert not after["search_enabled"] and after["system_prompt"] is None
        if kind == "legacy":
            assert after["memory_epoch"] == 0 and not after["ltm_enabled"] and after["live_voice_name"] == "live"
    assert tuple(
        await db_conn.fetchrow("SELECT is_deep_dive,deep_dive_thread_id FROM users WHERE user_id=$1", UID)
    ) == (True, "thread")
    assert [
        tuple(r)
        for r in await db_conn.fetch("SELECT role,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID)
    ] == MESSAGES
    assert await fork_current_chat(UID) == "already" and await archives(db_conn) == [branch]
    assert await delete_branch(branch, UID)
    assert await selected(db_conn) is None and await archives(db_conn) == []


@pytest.mark.parametrize("change", ["settings-and-turn", "promoted-legacy", "branch", "epoch", "competing-first"])
async def test_fork_waits_for_owner_and_uses_only_the_same_generation(db_conn, owner_pool, change):
    kind = {"promoted-legacy": "legacy", "competing-first": "missing"}.get(change, "established")
    await seed(db_conn, kind)
    async with db_manager.pool.acquire() as writer:
        async with writer.transaction():
            await set_user_context(UID, False, conn=writer)
            await writer.execute("SELECT pg_advisory_xact_lock($1)", UID)
            pid = await writer.fetchval("SELECT pg_backend_pid()")
            if change in {"settings-and-turn", "promoted-legacy"}:
                await writer.execute(
                    "UPDATE chats SET thinking_level='high',system_prompt='new',token_count=72 WHERE user_id=$1", UID
                )
                await writer.execute(
                    "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'model','late')", UID
                )
            elif change == "epoch":
                await writer.execute("UPDATE chats SET memory_epoch=memory_epoch+1 WHERE user_id=$1", UID)
            elif change == "branch":
                other = await writer.fetchval(
                    "INSERT INTO conversation_branches(user_id,snapshot_history) VALUES($1,'[]') RETURNING id", UID
                )
                await writer.execute("UPDATE chats SET branch_id=$2 WHERE user_id=$1", UID, other)
            else:
                await writer.execute("INSERT INTO chats(user_id,model,system_prompt) VALUES($1,'other','retain')", UID)
            job = asyncio.create_task(fork_current_chat(UID))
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
    if change in {"settings-and-turn", "promoted-legacy"}:
        assert result == "created"
        assert await restore_branch(UID, await selected(db_conn)) == history([*MESSAGES, ("model", "late")])
        assert tuple(
            await db_conn.fetchrow("SELECT thinking_level,system_prompt,token_count FROM chats WHERE user_id=$1", UID)
        ) == ("high", "new", 72)
    elif change == "branch":
        assert result == "already" and await archives(db_conn) == [other] and await selected(db_conn) == other
    else:
        assert result == "changed" and not await archives(db_conn) and await selected(db_conn) is None
        if change == "competing-first":
            assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == "retain"


@pytest.mark.parametrize("committed", [False, True])
async def test_lost_fork_receipt_never_replays_the_snapshot(db_conn, owner_pool, monkeypatch, committed):
    await seed(db_conn, "established")
    pool = db_manager.pool
    attempted = []

    class Interrupted:
        def __getattr__(self, name):
            return getattr(pool, name)

        @asynccontextmanager
        async def acquire(self):
            attempted.append(True)
            async with pool.acquire() as conn:
                if committed:
                    yield conn
                else:
                    async with conn.transaction():
                        yield conn
                        raise DatabaseConnectionError("synthetic rollback")
            raise DatabaseConnectionError("synthetic lost acknowledgement")

    with monkeypatch.context() as changed:
        changed.setattr(db_manager, "pool", Interrupted())
        assert await fork_current_chat(UID) == "unconfirmed"
    branch = await selected(db_conn)
    assert attempted == [True] and await archives(db_conn) == ([branch] if committed else [])
    assert bool(branch) is committed
    assert await fork_current_chat(UID) == ("already" if committed else "created")
    assert await archives(db_conn) == [await selected(db_conn)]


async def test_unsettable_pointer_rolls_back_the_archive(db_conn, owner_pool):
    await seed(db_conn, "established")
    await db_conn.execute("""CREATE FUNCTION skip_fixture_pointer() RETURNS trigger LANGUAGE plpgsql AS $$
       BEGIN RETURN NULL; END $$;
       CREATE TRIGGER skip_fixture_pointer BEFORE UPDATE OF branch_id ON chats
       FOR EACH ROW EXECUTE FUNCTION skip_fixture_pointer()""")
    assert await fork_current_chat(UID) == "changed"
    assert await selected(db_conn) is None and not await archives(db_conn)
