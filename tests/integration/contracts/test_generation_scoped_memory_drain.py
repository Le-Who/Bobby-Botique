"""An opt-out in one request cannot cancel work started after another signed opt-in."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from quart import Quart

from app import web_miniapp
from app.handlers import ai_chat
from app.repos import keys, memory, memory_autosave, memory_consent, memory_consolidation, memory_extraction
from tests.factories import make_valid_init_data

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_older_optout_wait_does_not_cancel_later_optin_work(db_conn, monkeypatch):
    user = 593031
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", user)
    epoch = await db_conn.fetchval(
        "INSERT INTO chats(user_id,ltm_enabled) VALUES($1,true) RETURNING memory_epoch", user
    )
    app = Quart(__name__)
    app.register_blueprint(web_miniapp.miniapp_blueprint, url_prefix="/webapp")
    headers = {"Authorization": "tma " + make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user)}

    async def toggle(enabled):
        r = await app.test_client().patch("/webapp/api/settings", json={"ltm_enabled": enabled}, headers=headers)
        assert (r.status_code, await r.get_json()) == (200, {"ok": True})

    started = asyncio.Event()
    allow_write = asyncio.Event()

    async def synthetic_key(**_):
        started.set()
        await allow_write.wait()
        return {"api_key": "test-only"}

    monkeypatch.setattr(keys, "get_available_gemini_key", synthetic_key)
    monkeypatch.setattr(memory, "_get_embedding", AsyncMock(return_value=[0.01] * 768))
    monkeypatch.setattr(memory_extraction, "extract_and_store_graph", AsyncMock())
    monkeypatch.setattr(memory_consolidation, "should_check_consolidation", lambda _: False)
    text = "Synthetic new user intent, created only after re-enabling memory."
    off = None
    try:
        async with memory_consent.private_data_lease(user, epoch, purpose="ltm:fixture", require_ltm=True) as acquired:
            assert acquired
            off = asyncio.create_task(toggle(False))
            async with asyncio.timeout(4):
                while True:
                    row = await db_conn.fetchrow("SELECT ltm_enabled,memory_epoch FROM chats WHERE user_id=$1", user)
                    if not row["ltm_enabled"] and row["memory_epoch"] > epoch:
                        break
                    await asyncio.sleep(0.01)
            assert not off.done()
            await toggle(True)
            ai_chat._store_memory_in_background(user, text, expected_epoch=row["memory_epoch"])
            await asyncio.wait_for(started.wait(), 3)
        await asyncio.wait_for(off, 4)
        allow_write.set()
        await memory_autosave.drain_pending_memory_writes(timeout=4)
        assert await db_conn.fetchval("SELECT ltm_enabled FROM chats WHERE user_id=$1", user)
        assert await db_conn.fetchval("SELECT content FROM long_term_memory WHERE user_id=$1", user) == text
        assert await db_conn.fetchval("SELECT count(*) FROM private_data_leases") == 0
    finally:
        allow_write.set()
        if off is not None:
            off.cancel()
            await asyncio.gather(off, return_exceptions=True)
        await memory_autosave.cancel_user_memory_tasks(user)
