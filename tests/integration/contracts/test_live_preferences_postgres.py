"""Check the Live settings response against committed state on independent connections."""

import pytest

from app import web_miniapp
from app.repos import chats
from app.web import quart_app
from tests.factories import make_valid_init_data

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("change", ["none", "generation", "blocked"])
async def test_live_patch_reports_conflicting_save_without_false_success(change, contract_pool, db_conn, monkeypatch):
    user_id = 83271
    await db_conn.execute("INSERT INTO users(user_id, is_authorized) VALUES($1, 1)", user_id)
    epoch = await db_conn.fetchval(
        """INSERT INTO chats(user_id, live_voice_name, ltm_enabled)
           VALUES($1, 'Kore', true) RETURNING memory_epoch""",
        user_id,
    )
    original = chats.get_user_chat

    async def read_then_change(owner):
        state = await original(owner)
        assert state is not None and state.memory_epoch == epoch
        async with contract_pool.acquire() as peer:
            if change == "generation":
                assert (
                    await peer.fetchval(
                        "UPDATE chats SET ltm_enabled=false WHERE user_id=$1 RETURNING memory_epoch", owner
                    )
                    != epoch
                )
            elif change == "blocked":
                await peer.execute("UPDATE chats SET private_data_blocked=true WHERE user_id=$1", owner)
        return state

    monkeypatch.setattr(chats, "get_user_chat", read_then_change)
    headers = {"Authorization": "tma " + make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user_id=user_id)}
    client = quart_app.test_client()

    async def save_voice():
        return await client.patch("/webapp/api/live-settings", headers=headers, json={"live_voice_name": "Aoede"})

    response = await save_voice()
    stored = await db_conn.fetchval("SELECT live_voice_name FROM chats WHERE user_id=$1", user_id)
    if change == "none":
        assert response.status_code == 200 and stored == "Aoede"
        assert (await response.get_json())["live_settings"]["live_voice_name"] == stored
    else:
        assert stored == "Kore"
        assert response.status_code == 409 and await response.get_json() == {"error": "state_changed"}
        monkeypatch.setattr(chats, "get_user_chat", original)
        if change == "blocked":
            await db_conn.execute("UPDATE chats SET private_data_blocked=false WHERE user_id=$1", user_id)
        retry = await save_voice()
        assert retry.status_code == 200 and (await retry.get_json())["live_settings"]["live_voice_name"] == "Aoede"
        assert await db_conn.fetchval("SELECT live_voice_name FROM chats WHERE user_id=$1", user_id) == "Aoede"
