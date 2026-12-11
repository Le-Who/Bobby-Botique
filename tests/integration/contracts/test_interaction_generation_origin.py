import pytest

from app import state
from app.handlers.interaction_work import private_interaction
from app.repos import chats

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("origin", ["fresh", "known", "supplied"])
async def test_interaction_origin_does_not_fetch_ordinary_history(db_conn, monkeypatch, origin):
    uid = 2781130
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute("INSERT INTO chats(user_id,token_count,memory_epoch) VALUES($1,42,7)", uid)
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','ordinary')", uid)
    snapshot = await chats.get_user_chat(uid) if origin == "supplied" else None
    state.purge_user_runtime_state(uid)
    owner = state.begin_interaction(uid, "tarot")
    if origin == "known":
        owner.epoch = 7
    read_columns = []
    query = chats.db_query

    async def observed(sql, *args, **kwargs):
        rows = await query(sql, *args, **kwargs)
        if rows and {"model", "token_count", "memory_epoch"}.issubset(rows[0].keys()):
            read_columns.append(set(rows[0].keys()))
        return rows

    monkeypatch.setattr(chats, "db_query", observed)
    try:
        async with private_interaction(owner, snapshot) as allowed:
            assert allowed and owner.epoch == 7
        assert len(read_columns) == int(origin == "fresh")
        assert all("messages" not in columns and "tail_id" not in columns for columns in read_columns)
        if snapshot is not None:
            assert snapshot.history == [{"role": "user", "parts": ["ordinary"]}]
        assert await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", uid) == 1
        assert await db_conn.fetchval("SELECT count(*) FROM private_data_leases WHERE user_id=$1", uid) == 0
    finally:
        await state.cancel_interaction(uid)
        state.purge_user_runtime_state(uid)
