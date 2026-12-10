"""Drive registered Telegram menus and ordinary texts against only a disposable database."""

from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.ext import Application

from app import state
from app.database import db_manager
from app.handlers import agent, callbacks, commands, messages
from app.middleware import debounce, dedup
from tests.integration.contracts.test_group_regular_context import Wire, only_local_transports, until

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("only_local_transports")]

OWNER = 728617
DM = (OWNER, None)
TOPIC = (-10028621, 13)
SIBLING = (-10028621, 21)
OTHER = (-10028622, 13)
USER = {"id": OWNER, "first_name": "Fixture", "is_bot": False, "language_code": "ru"}
TITLE = "Подборка листьев"
NOTE = "Фиолетовый учебный компас"
QUESTION = "Куда осенью улетают ласточки?"
ANSWER = "Обычный ответ про ласточек."
CHOSEN = "Осенняя коллекция"


@pytest.mark.parametrize("kind", ["role", "conversation"])
@pytest.mark.parametrize(
    "origin, other, cancel",
    [
        (DM, TOPIC, None),
        (TOPIC, SIBLING, None),
        (TOPIC, OTHER, None),
        (TOPIC, DM, None),
        (DM, None, None),
        (DM, None, "current"),
        (DM, None, "old-room"),
        (TOPIC, None, "old-topic"),
        (DM, None, "same-menu"),
    ],
)
async def test_only_text_in_the_rename_menu_audience_edits_the_record(
    kind, origin, other, cancel, db_conn, monkeypatch
):
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", OWNER)
    await db_conn.execute("INSERT INTO chats(user_id,ltm_enabled,token_count) VALUES($1,false,4)", OWNER)
    if kind == "role":
        key = await db_conn.fetchval(
            "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,$2,$3) RETURNING id", OWNER, TITLE, NOTE
        )
        path = ["role_nav:my_roles", f"role_detail:user_role:{key}", f"role_rename_pick:{key}"]
        select = "SELECT title FROM user_roles WHERE user_id=$1 AND id=$2"
        command = "/roles"
    else:
        key = await db_conn.fetchval(
            "INSERT INTO conversations(user_id,title) VALUES($1,$2) RETURNING id", OWNER, TITLE
        )
        await db_conn.execute("INSERT INTO conversations(user_id,title) VALUES($1,$2)", OWNER, NOTE)
        path = ["conv_rename", f"conv_rename_ask:{key}"]
        select = "SELECT title FROM conversations WHERE user_id=$1 AND id=$2"
        command = "/conversations"
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    monkeypatch.setattr(debounce, "_DEFAULT_WINDOW_S", 0.02)
    monkeypatch.setattr("app.intent_router.try_direct_intent", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "app.voice_intent.detect_tts_intent", AsyncMock(return_value=SimpleNamespace(explicit_tts=False))
    )
    routed = []

    async def regular(placeholder, uid, text, chat_state, **kwargs):
        routed.append((placeholder.chat_id, placeholder.message_thread_id, text))
        await placeholder.edit_text(ANSWER)

    monkeypatch.setattr(agent, "_handle_regular_chat", regular)
    w = Wire()
    app = (
        Application.builder().token("123:test").request(w).get_updates_request(w).updater(None).job_queue(None).build()
    )
    commands.register(app)
    callbacks.register(app)
    messages.register(app)
    seq = count(50)

    async def post(address, text):
        cid, tid = address
        n = next(seq)
        msg = {
            "chat": {"id": cid, "type": "private" if cid > 0 else "supergroup"},
            "date": 1,
            "message_id": n,
            "from": USER,
            "text": text,
        }
        if tid is not None:
            msg.update(message_thread_id=tid, is_topic_message=True)
        if text.startswith("/"):
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
        await app.process_update(Update.de_json({"update_id": n, "message": msg}, app.bot))

    async def click(cid, mid, choice, *, previous=False):
        if not previous:
            await until(lambda: choice in w.keyboards[cid, mid])
        n = next(seq)
        cb = {"id": str(n), "from": USER, "message": w.out[cid, mid], "chat_instance": "synthetic", "data": choice}
        await app.process_update(Update.de_json({"update_id": n, "callback_query": cb}, app.bot))

    state.purge_user_runtime_state(OWNER)
    dedup.clear_user_dedup(OWNER)
    try:
        async with app:
            await app.start()
            try:

                async def menu(address):
                    existing = set(w.keyboards)
                    await post(address, command)
                    await until(lambda: bool(w.keyboards.keys() - existing))
                    cid, mid = (w.keyboards.keys() - existing).pop()
                    assert cid == address[0]
                    for item in path:
                        await click(cid, mid, item)
                    assert "введите новое название" in w.out[cid, mid]["text"].lower()
                    return mid, w.keyboards[cid, mid][0]

                if cancel in ("old-room", "old-topic"):
                    old_address = TOPIC if cancel == "old-room" else SIBLING
                    old_mid, old_cancel = await menu(old_address)
                    if old_address[0] != origin[0]:
                        w.next = old_mid
                mid, current_cancel = await menu(origin)
                if cancel == "same-menu":
                    old_address = origin
                    old_mid, old_cancel = mid, current_cancel
                    await click(origin[0], mid, current_cancel)
                    restart_path = path if kind == "role" else path[-1:]
                    for item in restart_path:
                        await click(origin[0], mid, item)
                start = len(w.ledger)
                if cancel == "current":
                    await click(origin[0], mid, current_cancel)
                    assert "отменено" in w.acks[-1][1].lower()
                elif cancel:
                    before = len(w.ledger)
                    await click(old_address[0], old_mid, old_cancel, previous=True)
                    assert len(w.ledger) == before
                    assert "устарел" in w.acks[-1][1].lower()
                if other is not None:
                    await post(other, QUESTION)
                    await until(
                        lambda: any(
                            (c, t) == other and (ANSWER == txt or NOTE in txt) for _, c, t, txt in w.ledger[start:]
                        )
                    )
                    await until(lambda: not state.get_active_task(OWNER) or state.get_active_task(OWNER).done())
                intermediate = await db_conn.fetchval(select, OWNER, key)
                replies = [(c, t, txt) for _, c, t, txt in w.ledger[start:] if (c, t) == other]
                await post(origin, CHOSEN)
                await until(
                    lambda: any(
                        (c, t) == origin and (ANSWER == txt or CHOSEN in txt) for _, c, t, txt in w.ledger[start:]
                    )
                )
                final = await db_conn.fetchval(select, OWNER, key)
                assert (intermediate, final) == (TITLE, TITLE if cancel == "current" else CHOSEN)
                assert all(NOTE not in txt for _, _, txt in replies)
                assert [(c, t) for c, t, txt in replies if txt == ANSWER] == ([other] if other else [])
                expected_turns = [(*other, QUESTION)] if other else []
                if cancel == "current":
                    expected_turns.append((*origin, CHOSEN))
                assert routed == expected_turns
            finally:
                await app.stop()
    finally:
        state.purge_user_runtime_state(OWNER)
        dedup.clear_user_dedup(OWNER)
