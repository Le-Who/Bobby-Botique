"""Saved history is restored inside the database without changing its ordering or appearance."""

import asyncio

import pytest

from app.database import db_manager, set_user_context
from app.repos import conversations
from tests.integration.contracts.test_private_photo_completion import owner_pool as owner_pool
from tests.integration.contracts.test_saved_role_snapshot import owner, switch, telegram, turns

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 920102


@pytest.mark.parametrize("button", [False, True], ids=["command", "button"])
async def test_restore_preserves_every_saved_turn_without_returning_its_body(db_conn, owner_pool, monkeypatch, button):
    await owner(db_conn, UID, "Departing role")
    cid = await db_conn.fetchval(
        """INSERT INTO conversations(user_id,title,summary,role_snapshot)
           VALUES($1,'Saved','Saved summary','{"v":1,"prompt":"Saved role"}') RETURNING id""",
        UID,
    )
    saved = [("assistant", "z\r\n🌿", 100), ("user", "", 30), ("system", "imported", None), ("model", "z\r\n🌿", 100)]
    await db_conn.executemany(
        """INSERT INTO conversation_messages(conversation_id,owner_user_id,role,content,created_at)
           VALUES($1,$2,$3,$4,to_timestamp($5))""",
        [(cid, UID, *row) for row in saved],
    )
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','departing')", UID)
    returned_bodies = []
    fetch = conversations.db_query

    async def observed(*args, **kwargs):
        rows = await fetch(*args, **kwargs)
        returned_bodies.extend(row["content"] for row in rows if "content" in row)
        return rows

    monkeypatch.setattr(conversations, "db_query", observed)
    app, wire = telegram()
    async with app:
        response = await switch(app, wire, UID, cid, button)
    assert any("✅" in str(data.get("text")) for _, data in response)
    expected = [(saved[i][0], saved[i][1]) for i in (1, 0, 3, 2)]
    assert await turns(db_conn, UID) == expected
    assert tuple(
        await db_conn.fetchrow("SELECT token_count,context_summary,system_prompt FROM chats WHERE user_id=$1", UID)
    ) == (
        0,
        "Saved summary",
        "Saved role",
    )
    assert not returned_bodies


@pytest.mark.parametrize("removed", [False, True], ids=["empty-source", "removed-before-copy"])
async def test_empty_and_concurrently_removed_archives_are_not_the_same(db_conn, owner_pool, monkeypatch, removed):
    await owner(db_conn, UID, "Current role")
    cid = await db_conn.fetchval(
        "INSERT INTO conversations(user_id,title,summary) VALUES($1,'Saved','Saved') RETURNING id", UID
    )
    await db_conn.execute("UPDATE chats SET context_summary='Current' WHERE user_id=$1", UID)
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','Keep me')", UID)
    observed, proceed = asyncio.Event(), asyncio.Event()
    original = conversations.db_query

    async def hold_after_metadata(*args, **kwargs):
        rows = await original(*args, **kwargs)
        if rows and "needs_chat" in rows[0]:
            observed.set()
            await proceed.wait()
        return rows

    monkeypatch.setattr(conversations, "db_query", hold_after_metadata)
    request = asyncio.create_task(conversations.switch_to_conversation(UID, cid))
    try:
        await asyncio.wait_for(observed.wait(), 4)
        if removed:
            async with db_manager.pool.acquire() as other, other.transaction():
                await set_user_context(UID, False, conn=other)
                assert (
                    await other.fetchval("DELETE FROM conversations WHERE id=$1 AND user_id=$2 RETURNING id", cid, UID)
                    == cid
                )
    finally:
        proceed.set()
    assert await asyncio.wait_for(request, 4) is not removed
    assert await turns(db_conn, UID) == ([("user", "Keep me")] if removed else [])
    assert await db_conn.fetchval("SELECT context_summary FROM chats WHERE user_id=$1", UID) == (
        "Current" if removed else "Saved"
    )
