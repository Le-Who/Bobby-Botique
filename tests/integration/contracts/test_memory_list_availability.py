"""An unavailable private archive is not an empty page or the end of pagination."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest
from quart import Quart

from app.database import db_manager
from app.repos import memory, users
from app.web_miniapp import miniapp_blueprint
from tests.factories import make_valid_init_data

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
OWNER, OTHER = 87111, 87112


def client_for(monkeypatch):
    app = Quart(__name__)
    app.register_blueprint(miniapp_blueprint, url_prefix="/webapp")
    token = "synthetic-memory-list-token"
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    monkeypatch.setattr("app.web_miniapp.settings", SimpleNamespace(TELEGRAM_BOT_TOKEN=token))
    return app.test_client(), {"Authorization": "tma " + make_valid_init_data(token, user_id=OWNER)}


async def test_real_pool_failure_is_retryable_on_same_page_without_cross_user_or_expired_rows(
    db_conn, contract_database_url, monkeypatch
):
    client, auth = client_for(monkeypatch)
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", OWNER, OTHER)
    await db_conn.execute("INSERT INTO chats(user_id,ltm_enabled) VALUES($1,false),($2,true)", OWNER, OTHER)
    await db_conn.execute(
        """INSERT INTO long_term_memory(user_id,content,created_at)
           SELECT $1, 'row-'||n, '2026-01-01'::timestamptz + n * interval '1 second'
           FROM generate_series(1,56) n""",
        OWNER,
    )
    await db_conn.execute(
        "INSERT INTO long_term_memory(user_id,content,expires_at) VALUES($1,'expired',now()),($2,'other',NULL)",
        OWNER,
        OTHER,
    )
    path = "/webapp/api/memories?offset=50&limit=50"
    expected = ["row-" + str(n) for n in range(6, 0, -1)]
    good = await client.get(path, headers=auth)
    assert good.status_code == 200
    before = await good.get_json()
    assert [row["content"] for row in before["memories"]] == expected

    closed = await asyncpg.create_pool(contract_database_url, min_size=0, max_size=1)
    await closed.close()
    with monkeypatch.context() as broken:
        broken.setattr(memory, "db_manager", SimpleNamespace(pool=closed))
        unavailable = await client.get(path, headers=auth)
        assert await unavailable.get_json() == {"error": "temporarily_unavailable"}
        assert unavailable.status_code == 503
        assert (await client.get(path)).status_code == 401
        await db_conn.execute("UPDATE users SET is_authorized=0 WHERE user_id=$1", OWNER)
        await users.invalidate_user_auth_cache(OWNER)
        assert (await client.get(path, headers=auth)).status_code == 403
    await db_conn.execute("UPDATE users SET is_authorized=1 WHERE user_id=$1", OWNER)
    await users.invalidate_user_auth_cache(OWNER)
    recovered = await client.get(path, headers=auth)
    assert recovered.status_code == 200
    assert await recovered.get_json() == before
    empty = await client.get("/webapp/api/memories?offset=200&limit=50", headers=auth)
    assert empty.status_code == 200
    assert await empty.get_json() == {"memories": [], "offset": 200, "limit": 50}


@pytest.mark.parametrize("callback", [False, True])
async def test_unavailable_pool_is_not_a_fake_empty_telegram_page(contract_database_url, monkeypatch, callback):
    from app.handlers.memory_commands import memory_callback_handler, memory_command
    from tests.test_memory_commands import _update

    closed = await asyncpg.create_pool(contract_database_url, min_size=0, max_size=1)
    await closed.close()
    monkeypatch.setattr(memory, "db_manager", SimpleNamespace(pool=closed))
    monkeypatch.setattr(memory, "get_memory_stats", AsyncMock(return_value={"total_memories": 2}))
    update = _update(user_id=OWNER, data=f"mem:{OWNER}:page:2" if callback else None)
    target = update.message
    if callback:
        update.message = None
        await memory_callback_handler.__wrapped__(update, SimpleNamespace())
        update.callback_query.answer.assert_awaited_once_with()
    else:
        await memory_command.__wrapped__(update, SimpleNamespace())
    target.edit_text.assert_not_awaited()
    target.reply_text.assert_awaited_once_with("Не удалось загрузить воспоминания. Попробуйте ещё раз.")


async def test_unexpected_application_error_is_not_classified_as_storage_outage(db_conn, monkeypatch):
    client, auth = client_for(monkeypatch)
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", OWNER)
    monkeypatch.setattr(memory, "db_query", AsyncMock(side_effect=ValueError("local detail")))
    response = await client.get("/webapp/api/memories", headers=auth)
    assert response.status_code == 500
    assert await response.get_json() == {"error": "internal_error"}


async def test_invalid_page_is_not_a_storage_failure_but_zero_limit_is_valid(db_conn, monkeypatch):
    client, auth = client_for(monkeypatch)
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", OWNER)
    for query in ("offset=-1", "limit=-1", f"offset={2**63}"):
        response = await client.get("/webapp/api/memories?" + query, headers=auth)
        assert response.status_code == 400
        assert await response.get_json() == {"error": "invalid_pagination"}
    response = await client.get("/webapp/api/memories?limit=0", headers=auth)
    assert response.status_code == 200
    assert await response.get_json() == {"memories": [], "offset": 0, "limit": 0}


@pytest.mark.parametrize("time_groups", [1, 7])
async def test_repeated_pages_partition_equal_timestamps_without_losing_owner_records(db_conn, time_groups):
    await db_conn.execute("INSERT INTO users(user_id) VALUES($1),($2)", OWNER, OTHER)
    await db_conn.execute("INSERT INTO chats(user_id,ltm_enabled) VALUES($1,false),($2,true)", OWNER, OTHER)
    rows = await db_conn.fetch(
        """INSERT INTO long_term_memory(user_id,content,created_at)
           SELECT $1, n::text, '2026-01-01'::timestamptz + (n % $2) * interval '1 second'
           FROM generate_series(1,210) n RETURNING id, created_at""",
        OWNER,
        time_groups,
    )
    await db_conn.execute(
        "INSERT INTO long_term_memory(user_id,content,expires_at) VALUES($1,'expired',now()),($2,'other',NULL)",
        OWNER,
        OTHER,
    )
    await db_conn.execute("ANALYZE long_term_memory")
    expected = [r["id"] for r in sorted(rows, key=lambda r: (r["created_at"], r["id"]), reverse=True)]
    for size in (50, 17, 50):
        seen = []
        for offset in range(0, len(rows), size):
            page = await memory.list_memories(OWNER, offset=offset, limit=size)
            seen.extend(r["id"] for r in page)
        assert seen == expected
    assert [r["content"] for r in await memory.list_memories(OTHER)] == ["other"]
