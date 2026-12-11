"""Atomic active-topic reset against real PostgreSQL using ordinary owner permissions."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from app.database import db_manager, set_user_context
from app.errors import DatabaseConnectionError
from app.repos.chat_reset import reset_active_topic
from app.repos.chats import _default_model, get_user_chat
from tests.integration.contracts.test_private_photo_completion import owner_pool as owner_pool

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 917227


async def seed(conn, kind):
    await conn.execute(
        """INSERT INTO users(user_id,is_authorized,is_deep_dive,deep_dive_thread_id)
           VALUES($1,1,true,'original thread'),($2,1,false,NULL)""",
        UID,
        UID + 1,
    )
    branch = await conn.fetchval(
        """INSERT INTO conversation_branches(user_id,label,snapshot_history)
           VALUES($1,'saved branch','[]') RETURNING id""",
        UID,
    )
    if kind != "missing":
        await conn.execute(
            """INSERT INTO chats(user_id,model,token_count,system_prompt,context_summary,search_enabled,
               thinking_level,ltm_enabled,temperature,voice_id,tts_temperature,live_voice_name,branch_id)
               VALUES($1,'selected',$2,'role','summary',true,'low',false,0.2,'voice',0.7,'live voice',$3)""",
            UID,
            None if kind == "legacy" else 31,
            branch,
        )
        await conn.execute("UPDATE chats SET memory_epoch=0 WHERE user_id=$1", UID)
    await conn.execute(
        """INSERT INTO active_chat_messages(user_id,role,content)
           VALUES($1,'model','prior'),($2,'user','other')""",
        UID,
        UID + 1,
    )
    return branch


@pytest.mark.parametrize("mode", ["keep", "disable_keep_thread", "disable_clear_thread"])
@pytest.mark.parametrize("kind", ["established", "missing", "legacy"])
async def test_reset_uses_no_old_body_and_preserves_current_settings(db_conn, owner_pool, mode, kind):
    branch = await seed(db_conn, kind)
    role = await db_manager.pool.fetchval("SELECT current_user")
    await db_conn.execute(f'REVOKE SELECT ON public.active_chat_messages FROM "{role}"')
    await db_conn.execute(f'GRANT SELECT(user_id) ON public.active_chat_messages TO "{role}"')
    for column in ("id", "role", "content"):
        assert not await db_manager.pool.fetchval(
            "SELECT has_column_privilege(current_user,'active_chat_messages',$1,'SELECT')", column
        )
    assert await reset_active_topic(UID, research=mode) is True
    assert await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", UID) == 0
    assert await db_conn.fetchval("SELECT content FROM active_chat_messages WHERE user_id=$1", UID + 1) == "other"
    assert await db_conn.fetchval("SELECT label FROM conversation_branches WHERE id=$1", branch) == "saved branch"
    head = await db_conn.fetchrow(
        """SELECT token_count,system_prompt,context_summary,model,search_enabled,thinking_level,
       ltm_enabled,memory_epoch,temperature,voice_id,tts_temperature,live_voice_name,branch_id
       FROM chats WHERE user_id=$1""",
        UID,
    )
    assert tuple(head)[:3] == (0, None, None)
    if kind == "established":
        assert tuple(head)[3:] == ("selected", True, "low", False, 0, 0.2, "voice", 0.7, "live voice", branch)
    elif kind == "legacy":
        assert tuple(head)[3:] == (_default_model(), False, None, False, 0, None, None, None, "live voice", None)
    else:
        assert head["model"] == _default_model() and head["search_enabled"] is False and head["branch_id"] is None
    user = await db_conn.fetchrow("SELECT is_deep_dive,deep_dive_thread_id FROM users WHERE user_id=$1", UID)
    assert tuple(user) == (mode == "keep", None if mode == "disable_clear_thread" else "original thread")


@pytest.mark.parametrize(
    "change", ["preferences", "promoted", "branch", "epoch", "competing_first", "account_replaced"]
)
async def test_reset_linearizes_with_committed_owner_state(db_conn, owner_pool, change):
    kind = (
        "missing"
        if change in ("competing_first", "account_replaced")
        else "legacy"
        if change == "promoted"
        else "established"
    )
    await seed(db_conn, kind)
    async with db_manager.pool.acquire() as writer:
        async with writer.transaction():
            await set_user_context(UID, False, conn=writer)
            await writer.execute("SELECT pg_advisory_xact_lock($1)", UID)
            pid = await writer.fetchval("SELECT pg_backend_pid()")
            if change in ("preferences", "promoted"):
                await writer.execute(
                    "UPDATE chats SET model='new choice',token_count=22,thinking_level='medium' WHERE user_id=$1", UID
                )
                await writer.execute(
                    "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'model','committed answer')", UID
                )
            elif change == "competing_first":
                await writer.execute(
                    "INSERT INTO chats(user_id,model,system_prompt) VALUES($1,'other origin','keep this')", UID
                )
            elif change == "branch":
                await writer.execute("UPDATE chats SET branch_id=NULL,system_prompt='new branch' WHERE user_id=$1", UID)
            elif change == "epoch":
                await writer.execute(
                    "UPDATE chats SET memory_epoch=memory_epoch+1,system_prompt='new generation' WHERE user_id=$1", UID
                )
            else:
                await writer.execute("DELETE FROM users WHERE user_id=$1", UID)
                await writer.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
            job = asyncio.create_task(reset_active_topic(UID, research="disable_clear_thread"))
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
    saved = await job
    live = await get_user_chat(UID)
    if change in ("preferences", "promoted"):
        assert saved is True and live.history == [] and live.token_count == 0
        assert (live.model, live.thinking_level, live.system_prompt) == ("new choice", "medium", None)
    else:
        assert saved is False
        if change == "account_replaced":
            assert not await db_conn.fetchval("SELECT EXISTS(SELECT FROM chats WHERE user_id=$1)", UID)
        else:
            assert (
                live.system_prompt
                == {"competing_first": "keep this", "branch": "new branch", "epoch": "new generation"}[change]
            )
            assert live.is_deep_dive and live.deep_dive_thread_id == "original thread"
            assert live.history == [{"role": "model", "parts": ["prior"]}]


@pytest.mark.parametrize("lost_ack", [False, True])
async def test_uncertain_reset_is_not_replayed(db_conn, owner_pool, monkeypatch, lost_ack):
    await seed(db_conn, "established")
    actual = db_manager.pool
    attempted = []

    class Interrupted:
        def __getattr__(self, name):
            return getattr(actual, name)

        @asynccontextmanager
        async def acquire(self):
            attempted.append(True)
            async with actual.acquire() as conn:
                if lost_ack:
                    yield conn
                else:
                    async with conn.transaction():
                        yield conn
                        raise DatabaseConnectionError("Synthetic rollback")
            raise DatabaseConnectionError("Synthetic loss after confirmed local commit")

    monkeypatch.setattr(db_manager, "pool", Interrupted())
    assert await reset_active_topic(UID, research="disable_clear_thread") is None
    assert attempted == [True]
    row = await db_conn.fetchrow("SELECT token_count,system_prompt FROM chats WHERE user_id=$1", UID)
    assert tuple(row) == ((0, None) if lost_ack else (31, "role"))
    assert await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", UID) == int(
        not lost_ack
    )
    assert await db_conn.fetchval("SELECT is_deep_dive FROM users WHERE user_id=$1", UID) is not lost_ack


@pytest.mark.parametrize("initially_empty", [False, True])
async def test_reset_keeps_existing_turn_generation_rules(db_conn, owner_pool, initially_empty):
    from app.repos.chat_turns import append_photo_turn
    from app.repos.chats import append_chat_exchange, get_photo_append_origin

    await seed(db_conn, "established")
    if initially_empty:
        await db_conn.execute("DELETE FROM active_chat_messages WHERE user_id=$1", UID)
    before = await get_photo_append_origin(UID)
    assert before.observed_epoch == 0
    assert await reset_active_topic(UID, research="keep") is True
    assert await append_photo_turn(before, expected_epoch=0, prompt="earlier input", answer="late result") == (
        "saved" if initially_empty else "stale"
    )
    assert await append_chat_exchange(UID, "new input", "new answer")
    rows = await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID)
    assert [r["content"] for r in rows] == (["earlier input", "late result"] if initially_empty else []) + [
        "new input",
        "new answer",
    ]
