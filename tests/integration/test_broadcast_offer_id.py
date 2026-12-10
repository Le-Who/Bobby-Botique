from unittest.mock import AsyncMock

import pytest

from app import database
from app.web import quart_app

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_admin_offer_id_never_binds_the_page_size(db_conn, monkeypatch):
    path = "/api/admin/broadcast/offer-history"
    await db_conn.execute("INSERT INTO users (user_id) VALUES (50), (77)")
    query = AsyncMock(wraps=database.db_query)
    monkeypatch.setattr(database, "db_query", query)
    client = quart_app.test_client()
    assert (await client.get(path, query_string={"user_id": "invalid"})).status_code == 401
    query.assert_not_awaited()
    async with client.session_transaction() as session:
        session["authenticated"] = True

    for channel in ("daily_challenge", "horoscope", "tarot", "all"):
        valid = await client.get(path, query_string={"user_id": "  +0077  ", "channel": channel})
        assert valid.status_code == 200
        assert [row["user_id"] for row in (await valid.get_json())["rows"]] == [77]
        assert query.await_count == (3 if channel == "all" else 1)
        query.reset_mock()
        for raw in ("bogus", "77.5", str(2**63), str(-(2**63) - 1)):
            response = await client.get(path, query_string={"user_id": raw, "channel": channel})
            assert response.status_code == 400
            assert await response.get_json() == {"error": "invalid_user_id"}
            query.assert_not_awaited()

    for raw in (str(-(2**63)), str(2**63 - 1), "0"):
        result = await client.get(path, query_string={"user_id": raw})
        assert result.status_code == 200
        assert await result.get_json() == {"rows": [], "total": 0}
    for raw in ("", "  "):
        result = await client.get(path, query_string={"user_id": raw})
        assert result.status_code == 200
        assert {50, 77} <= {row["user_id"] for row in (await result.get_json())["rows"]}
