"""Saved pages and their issued buttons under an ordinary owner's database role."""

import asyncio
import re

import pytest
from telegram import Update

from app.database import db_manager
from app.handlers import callbacks, commands, menus
from app.repos import conversations
from tests.integration.contracts.test_private_photo_completion import owner_pool as owner_pool
from tests.integration.contracts.test_telegram_settings_reads import MenuWire, dispatch, make_application

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 920100


async def saved(db, number):
    await db.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    rows = await db.fetch(
        """INSERT INTO conversations(user_id,title,summary,token_budget,role_snapshot)
           SELECT $1, 'Chat ' || i, repeat('Лето 🌳', 800) || i, i,
                  jsonb_build_object('v',1,'title','Роль','prompt','Previous role')
           FROM generate_series(1,$2::integer) i RETURNING id""",
        UID,
        number,
    )
    return sorted((row["id"] for row in rows), reverse=True)


def page(card):
    ids = [int(n) for n in re.findall(r"🆔 \*(\d+)\*", card["text"])]
    buttons = [b["callback_data"] for row in card["reply_markup"]["inline_keyboard"] for b in row]
    return ids, buttons


async def test_ordinary_owner_pages_follow_issued_buttons_in_stable_order(db_conn, owner_pool):
    ids = await saved(db_conn, 11)
    wire = MenuWire()
    app = make_application(wire)
    commands.register(app)
    callbacks.register(app)
    who = {"id": UID, "first_name": "Fixture", "is_bot": False}

    async def click(card, data):
        assert data in page(card)[1]
        msg = {"message_id": 55, "date": 1, "chat": {"id": UID, "type": "private"}, "text": card["text"]}
        query = {"id": "local", "chat_instance": "local", "from": who, "message": msg, "data": data}
        wire.calls.clear()
        await app.process_update(Update.de_json({"update_id": 66, "callback_query": query}, app.bot))
        async with asyncio.timeout(3):
            while not any(op == "editMessageText" for op, _ in wire.calls):
                await asyncio.sleep(0)
        assert [op for op, _ in wire.calls] == ["answerCallbackQuery", "editMessageText"]
        return wire.calls[-1][1]

    async with app:
        await app.start()
        try:
            await dispatch(app, wire, UID, "conversations")
            first = wire.calls[-1][1]
            assert page(first)[0] == ids[:5] and "Роль" in first["text"]
            middle = await click(first, "conv_page:2")
            assert page(middle)[0] == ids[5:10] and "conv_page:1" in page(middle)[1]
            last = await click(middle, "conv_page:3")
            assert page(last)[0] == ids[10:] and "conv_page:4" not in page(last)[1]
            middle = await click(last, "conv_page:2")
            await db_conn.execute("DELETE FROM conversations WHERE id=$1", ids[-1])
            assert page(await click(middle, "conv_page:3")) == ([], ["start_menu"])
            await dispatch(app, wire, UID, "conversations 2")
            exact = wire.calls[-1][1]
            assert page(exact)[0] == ids[5:10] and "conv_page:3" not in page(exact)[1]
        finally:
            await app.stop()


async def test_only_the_page_can_render_without_reading_saved_summary(db_conn, owner_pool):
    ids = await saved(db_conn, 6)
    full = await conversations.get_user_conversations(UID)
    assert {entry["id"] for entry in full} == set(ids)
    assert {entry["summary"] for entry in full} == {"Лето 🌳" * 800 + str(i) for i in range(1, 7)}
    assert all(entry["role_title"] == "Роль" for entry in full)

    role = await db_manager.pool.fetchval("SELECT current_user")
    await db_conn.execute(f'REVOKE SELECT ON public.conversations FROM "{role}"')
    await db_conn.execute(
        f'GRANT SELECT (id,user_id,title,created_at,token_budget,role_id,role_type,role_snapshot) ON conversations TO "{role}"'
    )
    assert not await db_manager.pool.fetchval(
        "SELECT has_column_privilege(current_user,'conversations','summary','SELECT')"
    )
    text, _, keyboard = await menus.get_conversations_menu_content(UID)
    assert all(f"🆔 *{cid}*" in text for cid in ids[:5]) and f"🆔 *{ids[5]}*" not in text
    assert any(button.callback_data == "conv_page:2" for row in keyboard.inline_keyboard for button in row)
