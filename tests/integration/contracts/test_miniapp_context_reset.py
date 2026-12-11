"""Signed Mini App context reset acts on the active conversation, not a stale settings snapshot."""

import asyncio

import pytest

from app import web_miniapp
from app.database import db_manager, set_user_context
from app.web import quart_app
from tests.factories import make_valid_init_data
from tests.integration.contracts.test_active_topic_reset import UID, seed
from tests.integration.contracts.test_private_photo_completion import owner_pool as owner_pool

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def reset():
    headers = {"Authorization": "tma " + make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user_id=UID)}
    response = await quart_app.test_client().post("/webapp/api/context/reset", headers=headers)
    return response.status_code, await response.get_json()


@pytest.mark.parametrize(
    ("kind", "prompt"),
    [("established", ""), ("established", "   "), ("established", None), ("legacy", "hidden"), ("missing", None)],
)
async def test_web_reset_reads_no_previous_messages_or_hidden_prompt(db_conn, owner_pool, kind, prompt):
    branch = await seed(db_conn, kind)
    await db_conn.execute("UPDATE chats SET system_prompt=$2 WHERE user_id=$1", UID, prompt)
    role = await db_manager.pool.fetchval("SELECT current_user")
    await db_conn.execute(f'REVOKE SELECT ON active_chat_messages FROM "{role}"')
    await db_conn.execute(f'GRANT SELECT(user_id) ON active_chat_messages TO "{role}"')
    assert not await db_manager.pool.fetchval(
        "SELECT has_column_privilege(current_user,'active_chat_messages','content','SELECT')"
    )
    assert await reset() == (200, {"ok": True})
    assert not await db_conn.fetchval("SELECT EXISTS(SELECT FROM active_chat_messages WHERE user_id=$1)", UID)
    assert await db_conn.fetchval("SELECT content FROM active_chat_messages WHERE user_id=$1", UID + 1) == "other"
    row = await db_conn.fetchrow(
        "SELECT token_count,context_summary,system_prompt,branch_id FROM chats WHERE user_id=$1", UID
    )
    assert tuple(row) == (0, None, prompt if kind == "established" else None, branch if kind == "established" else None)
    assert tuple(
        await db_conn.fetchrow("SELECT is_deep_dive,deep_dive_thread_id FROM users WHERE user_id=$1", UID)
    ) == (True, "original thread")


@pytest.mark.parametrize("change", ["preferences", "promoted", "branch"])
async def test_web_reset_waits_for_current_owner_before_clearing(db_conn, owner_pool, change):
    branch = await seed(db_conn, "legacy" if change == "promoted" else "established")
    async with db_manager.pool.acquire() as peer:
        async with peer.transaction():
            await set_user_context(UID, False, conn=peer)
            pid = await peer.fetchval("SELECT pg_backend_pid()")
            await peer.execute(
                "UPDATE chats SET system_prompt='new role', token_count=82, thinking_level='medium' WHERE user_id=$1",
                UID,
            )
            if change == "branch":
                await peer.execute("UPDATE chats SET branch_id=NULL WHERE user_id=$1", UID)
            await peer.execute(
                "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'model','new answer')", UID
            )
            request = asyncio.create_task(reset())
            try:
                async with asyncio.timeout(5):
                    while not await db_conn.fetchval(
                        "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE datname=current_database() AND $1::int=ANY(pg_blocking_pids(pid)))",
                        pid,
                    ):
                        await asyncio.sleep(0.005)
            except BaseException:
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
                raise
    status = await request
    row = await db_conn.fetchrow(
        "SELECT system_prompt,thinking_level,branch_id,token_count FROM chats WHERE user_id=$1", UID
    )
    messages = await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID)
    if change == "branch":
        assert status == (409, {"error": "state_changed"})
        assert tuple(row) == ("new role", "medium", None, 82)
        assert [m["content"] for m in messages] == ["prior", "new answer"]
    else:
        assert status == (200, {"ok": True})
        assert tuple(row) == ("new role", "medium", branch, 0)
        assert not messages
