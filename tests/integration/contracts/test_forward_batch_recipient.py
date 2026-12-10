"""Observe the media handoff after two native Telegram updates compete for one user's worker."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from app import state
from app.database import db_manager
from app.handlers import agent, ai_photo, messages
from app.middleware import debounce, dedup

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]
USER = 937012
BOT = {"id": 1337, "first_name": "Fixture", "username": "fixture_bot", "is_bot": True}


class CaptureWire(BaseRequest):
    read_timeout = 1

    def __init__(self):
        self.written = {}

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        action = url.rsplit("/", 1)[-1]
        p = request_data.parameters if request_data else {}
        if action == "getMe":
            val = BOT
        elif action in ("sendMessage", "editMessageText", "editMessageReplyMarkup"):
            room = p["chat_id"]
            mid = p.get("message_id", 400 + len(self.written))
            old = self.written.get((room, mid), {})
            topic = p.get("message_thread_id", old.get("message_thread_id"))
            val = {
                "date": 1,
                "message_id": mid,
                "from": BOT,
                "chat": {"id": room, "type": "private" if room > 0 else "supergroup"},
                "text": p.get("text", old.get("text", "")),
            }
            if topic is not None:
                val.update(message_thread_id=topic, is_topic_message=True)
            self.written[room, mid] = val
        else:
            assert action in ("sendChatAction", "setMessageReaction", "deleteMessage")
            val = True
        return 200, json.dumps({"ok": True, "result": val}).encode()


async def until(predicate):
    async with asyncio.timeout(8):
        while not predicate():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("winner_has_photo", [True, False])
async def test_second_audience_cannot_clear_or_lend_photos_to_the_accepted_worker(
    db_conn, monkeypatch, winner_has_photo
):
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", USER)
    await db_conn.execute("INSERT INTO chats(user_id,ltm_enabled,token_count) VALUES($1,false,0)", USER)
    owner = {"id": USER, "first_name": "Fixture", "is_bot": False}
    rooms = [(USER, None), (-100876, 17)]
    stages = []
    wire = CaptureWire()
    state.purge_user_runtime_state(USER)
    dedup.clear_user_dedup(USER)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    monkeypatch.setattr(debounce, "_DEFAULT_WINDOW_S", 45.0)
    monkeypatch.setattr(debounce, "_FORWARD_WINDOW_S", 45.0)
    monkeypatch.setattr("app.intent_router.try_direct_intent", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "app.voice_intent.detect_tts_intent", AsyncMock(return_value=SimpleNamespace(explicit_tts=False))
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    original = agent.process_long_request

    async def before_work(*args, **kwargs):
        entered.set()
        await release.wait()
        await original(*args, **kwargs)

    monkeypatch.setattr(agent, "process_long_request", before_work)

    async def downstream_text(target, uid, text, chat_state, **kwargs):
        stages.append((target.chat_id, target.message_thread_id, "text", None))
        await target.edit_text("Локальный итог: текст")

    async def downstream_photo(target, pictures, caption, chat_state):
        for msg in pictures:
            assert msg.photo[-1].file_unique_id == "ordinary-fixture"
            stages.append((target.chat_id, target.message_thread_id, "photo", (msg.chat_id, msg.message_thread_id)))
        await target.edit_text("Локальный итог: фото")

    monkeypatch.setattr(agent, "_handle_regular_chat", downstream_text)
    monkeypatch.setattr(ai_photo, "_handle_media_group_photos", downstream_photo)
    app = (
        Application.builder()
        .token("123:test")
        .request(wire)
        .get_updates_request(wire)
        .job_queue(None)
        .updater(None)
        .build()
    )
    messages.register(app)

    async def send(k, mid, photo=False):
        cid, topic = rooms[k]
        msg = {
            "date": 1,
            "chat": {"id": cid, "type": "private" if cid > 0 else "supergroup"},
            "from": owner,
            "message_id": mid,
        }
        if topic is not None:
            msg.update(message_thread_id=topic, is_topic_message=True)
        if photo:
            msg.update(
                caption="обычная учебная картинка",
                photo=[{"file_id": "photo-id", "file_unique_id": "ordinary-fixture", "width": 32, "height": 32}],
                forward_origin={"type": "hidden_user", "sender_user_name": "Fixture", "date": 1},
            )
        else:
            msg["text"] = "Посмотри на этот рисунок." if k == 0 else "Обычный вопрос про бумагу."
        await app.process_update(Update.de_json({"update_id": mid, "message": msg}, app.bot))

    try:
        async with app:
            await app.start()
            try:
                for k in range(2):
                    await send(k, 80 + k)
                    await until(lambda: len(debounce._debounce_slots) == k + 1)
                picture_room = 0 if winner_has_photo else 1
                await send(picture_room, 83, True)
                await until(lambda: any(len(s.entries) == 2 for s in debounce._debounce_slots.values()))
                slots = list(debounce._debounce_slots.values())
                slots[0].ready_event.set()
                await asyncio.wait_for(entered.wait(), 8)
                slots[1].ready_event.set()
                await until(
                    lambda: any(
                        m["chat"]["id"] == rooms[1][0]
                        and m.get("message_thread_id") == rooms[1][1]
                        and any(w in m["text"].lower() for w in ("занят", "обрабатыва", "дожд", "busy"))
                        for m in wire.written.values()
                    )
                )
                release.set()
                await until(lambda: any("Локальный итог:" in v["text"] for v in wire.written.values()))
                finals = [
                    (m["chat"]["id"], m.get("message_thread_id"), m["text"])
                    for m in wire.written.values()
                    if "Локальный итог:" in m["text"]
                ]
            finally:
                release.set()
                for s in list(debounce._debounce_slots.values()):
                    s.ready_event.set()
                await app.stop()
        expected_kind = "photo" if winner_has_photo else "text"
        assert stages == [(*rooms[0], expected_kind, rooms[0] if winner_has_photo else None)]
        assert finals == [(*rooms[0], "Локальный итог: " + ("фото" if winner_has_photo else "текст"))]
    finally:
        state.purge_user_runtime_state(USER)
        dedup.clear_user_dedup(USER)
