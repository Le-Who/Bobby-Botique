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


async def test_offer_page_is_selected_per_channel_before_priority_merge(db_conn):
    await db_conn.execute("""
        INSERT INTO users (user_id) SELECT generate_series(821001, 821004);
        INSERT INTO public.crocodile_daily_preferences (user_id, is_subscribed, discovery_snoozed_until, last_sent_puzzle_date)
            VALUES (821002, TRUE, '2099-03-07 18:30:00+02', DATE '2025-07-08'), (821004, TRUE, NULL, NULL);
        INSERT INTO horoscope_subscriptions (user_id, is_active, last_today_sent)
            VALUES (821001, TRUE, '2025-08-02 04:05:06-04'), (821004, TRUE, NULL);
        INSERT INTO public.tarot_daily_subscriptions (user_id, is_subscribed, discovery_last_sent_at)
            VALUES (821003, TRUE, '2024-05-06 15:25:35+03'), (821004, TRUE, NULL);
    """)
    client = quart_app.test_client()
    async with client.session_transaction() as session:
        session["authenticated"] = True
    query = {"channel": "all", "status": "subscribed", "limit": "1"}
    path = "/api/admin/broadcast/offer-history"
    page = await (await client.get(path, query_string=query)).get_json()
    assert page["total"] == 3
    game, horoscope, tarot = page["rows"]
    assert [(r["user_id"], r["channel_emoji"]) for r in page["rows"]] == [
        (821002, "🎮"),
        (821001, "⭐"),
        (821003, "🔮"),
    ]
    assert game["last_delivery"] == "2025-07-08" and game["snoozed_active"]
    assert game["snoozed_until"] == "2099-03-07T16:30:00+00:00"
    assert horoscope["last_delivery"] == "2025-08-02T08:05:06+00:00" and not horoscope["snoozed_active"]
    assert tarot["offer_sent_at"] == "2024-05-06T12:25:35+00:00" and tarot["snoozed_until"] is None
    next_page = await (await client.get(path, query_string={**query, "offset": "1"})).get_json()
    assert next_page["total"] == 1
    (overlap,) = next_page["rows"]
    assert (overlap["user_id"], overlap["channel"], overlap["last_delivery"]) == (821004, "daily_challenge", None)
