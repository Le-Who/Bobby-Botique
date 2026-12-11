"""A single blocked COUNT must not declare loaded memories empty or move the current page."""

import asyncio
from types import SimpleNamespace

import pytest

from app.handlers.memory_commands import memory_callback_handler
from app.repos import memory
from tests.integration.contracts.test_memory_list_availability import OWNER, client_for
from tests.test_memory_commands import _update

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_real_count_statement_timeout_keeps_page_and_recovers_actual_count(db_conn, contract_pool, monkeypatch):
    client, auth = client_for(monkeypatch)
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", OWNER)
    await db_conn.execute("INSERT INTO chats(user_id,ltm_enabled) VALUES($1,false)", OWNER)
    stats_path = "/webapp/api/memories/stats"
    good_empty = await client.get(stats_path, headers=auth)
    assert good_empty.status_code == 200
    assert (await good_empty.get_json())["total_memories"] == 0

    await db_conn.execute(
        """INSERT INTO long_term_memory(user_id,content,created_at)
           SELECT $1, 'row-'||n, '2026-01-01'::timestamptz + n * interval '1 second'
           FROM generate_series(1,15) n""",
        OWNER,
    )
    native_query = memory.db_query
    selected_offsets = []
    listed = asyncio.Event()
    listed.set()

    async def count_locked(sql, params, *, conn):
        if "COUNT(*) as total" in sql:
            await listed.wait()
            async with contract_pool.acquire() as blocker, blocker.transaction():
                await blocker.execute("LOCK TABLE long_term_memory IN ACCESS EXCLUSIVE MODE")
                await conn.execute("SET LOCAL statement_timeout = '40ms'")
                return await native_query(sql, params, conn=conn)
        rows = await native_query(sql, params, conn=conn)
        selected_offsets.append(params[2])
        listed.set()
        return rows

    with monkeypatch.context() as outage:
        outage.setattr(memory, "db_query", count_locked)
        failed = await client.get(stats_path, headers=auth)
        assert failed.status_code == 503
        assert await failed.get_json() == {"error": "temporarily_unavailable"}
        listed.clear()
        update = _update(user_id=OWNER, data=f"mem:{OWNER}:page:2")
        target = update.message
        update.message = None
        await asyncio.wait_for(memory_callback_handler.__wrapped__(update, SimpleNamespace()), 3)
        assert selected_offsets == [10]
        target.edit_text.assert_not_awaited()
        assert "Попробуйте ещё раз" in target.reply_text.await_args.args[0]
        update.callback_query.answer.assert_awaited_once_with()

    healthy = await client.get(stats_path, headers=auth)
    assert healthy.status_code == 200
    result = await healthy.get_json()
    assert result["total_memories"] == 15
    assert result["newest"] and result["oldest"] and result["limit"] >= 15
    await memory_callback_handler.__wrapped__(update, SimpleNamespace())
    rendered = target.edit_text.await_args.args[0]
    assert "15 всего" in rendered
    assert "row-5" in rendered and "row-15" not in rendered
