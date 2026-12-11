"""Verify the Telegram voice input, the selected chat state, and transcription-only persistence."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.ext import Application

from app import state
from app.database import db_manager
from app.handlers import ai_chat, callbacks, cb_voice, messages, msg_voice
from app.middleware import dedup
from app.repos.chats import replace_context_summary
from app.utils import multimodal_processor
from tests.integration.contracts.test_group_regular_context import BOT, Wire, until
from tests.integration.contracts.test_group_regular_context import only_local_transports as only_local_transports

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

OWNER, ROOM, TOPIC = 794122, -10000981, 42
QUESTION = "Расскажи про учебный парус."
QUOTE = "Выбранная фраза ⚓"
PERSONAL = "ПРИМЕР_ЛИЧНОГО_ХОДА"


@pytest.mark.parametrize(
    "mode,private,other_topic",
    [
        ("auto", True, False),
        ("auto", False, False),
        ("auto", False, True),
        ("transcript", True, False),
        ("transcript", False, False),
        ("button", True, False),
        ("button", False, False),
    ],
)
async def test_spoken_turn_keeps_its_origin(db_conn, monkeypatch, mode, private, other_topic):
    owner_chat = {"id": OWNER if private else ROOM, "type": "private" if private else "supergroup"}
    actor = {"id": OWNER, "is_bot": False, "first_name": "Fixture", "language_code": "ru"}
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", OWNER)
    await db_conn.execute("INSERT INTO chats(user_id,ltm_enabled,token_count) VALUES($1,false,2)", OWNER)
    await db_conn.execute(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user',$2)", OWNER, PERSONAL
    )
    orig, reads, selected = msg_voice.get_user_chat, [], []

    async def observe(uid, *, include_history=True):
        snapshot = await orig(uid, include_history=include_history)
        reads.append((uid, include_history, len(snapshot.history)))
        if not include_history:
            assert await replace_context_summary(
                uid, expected_summary=None, new_summary="Уточнённый маршрут", expected_epoch=snapshot.memory_epoch
            )
        return snapshot

    monkeypatch.setattr(msg_voice, "get_user_chat", observe)
    monkeypatch.setattr(cb_voice, "get_user_chat", observe)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})

    async def asr(bits, *, mime_type):
        assert bits == b"synthetic audio" and mime_type == "audio/ogg"
        return QUESTION, "transcription" if mode == "transcript" else "conversational", None

    async def answer(destination, uid, question, context, *, user_parts, **kw):
        assert uid == OWNER and question == QUESTION
        selected.append((context.history, user_parts, kw["capture_text_memory"]))
        await destination.edit_text("Получен разговорный запрос.")

    class AudioWire(Wire):
        async def do_request(self, url, method, request_data=None, *args, **kwargs):
            if url.endswith("/getFile"):
                return 200, json.dumps(
                    {
                        "ok": True,
                        "result": {"file_id": "file", "file_unique_id": "unique", "file_path": "test/short.ogg"},
                    }
                ).encode()
            if method == "GET" and url.endswith("/short.ogg"):
                return 200, b"synthetic audio"
            return await super().do_request(url, method, request_data, *args, **kwargs)

    monkeypatch.setattr(multimodal_processor, "transcribe_voice", asr)
    monkeypatch.setattr("app.intent_router.try_direct_intent", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "app.voice_intent.detect_tts_intent", AsyncMock(return_value=SimpleNamespace(explicit_tts=False))
    )
    if mode == "button":
        monkeypatch.setattr(msg_voice, "_should_auto_route", lambda text: False)
    wire = AudioWire()
    app = (
        Application.builder()
        .token("123:fixture")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    messages.register(app)
    callbacks.register(app)
    monkeypatch.setattr(ai_chat, "_handle_regular_chat", answer)
    state.purge_user_runtime_state(OWNER)
    dedup.clear_user_dedup(OWNER)
    root = {"chat": owner_chat, "from": BOT, "date": 1, "message_id": 23, "text": f"Полное предложение: {QUOTE}"}
    msg = {
        "chat": owner_chat,
        "from": actor,
        "date": 1,
        "message_id": 24,
        "reply_to_message": root,
        "quote": {"text": QUOTE, "position": 20},
        "voice": {"file_id": "file", "file_unique_id": "unique", "duration": 1},
    }
    if not private:
        msg.update(message_thread_id=TOPIC, is_topic_message=True)
        root.update(message_thread_id=TOPIC + int(other_topic), is_topic_message=True)
    try:
        async with app:
            await app.start()
            try:
                await app.process_update(Update.de_json({"update_id": 24, "message": msg}, app.bot))
                await until(lambda: any(QUESTION in tx for _, _, _, tx in wire.ledger))
                await until(lambda: not state.get_active_task(OWNER) or state.get_active_task(OWNER).done())
                if mode == "button":
                    (cid, mid), _ = next((k, v) for k, v in wire.keyboards.items() if "voice:transcribe_only" in v)
                    click = {
                        "id": "clicked",
                        "chat_instance": "local",
                        "data": "voice:transcribe_only",
                        "from": actor,
                        "message": wire.out[cid, mid],
                    }
                    await app.process_update(Update.de_json({"update_id": 25, "callback_query": click}, app.bot))
                    await until(lambda: bool(wire.acks))
                assert {(cid, thread) for _, cid, thread, _ in wire.ledger} == {
                    (owner_chat["id"], None if private else TOPIC)
                }
            finally:
                await app.stop()
        personal_reads = [(OWNER, True, 1)] if mode == "auto" else [(OWNER, False, 0)]
        assert reads == (personal_reads if private else [])
        rows = [
            r[0]
            for r in await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", OWNER)
        ]
        assert rows[0] == PERSONAL
        if mode == "auto":
            assert len(selected) == 1
            history, parts, capture = selected[0]
            assert (PERSONAL in str(history)) is private
            assert QUESTION in "".join(parts)
            assert (QUOTE in "".join(parts)) == (not private and not other_topic)
            assert "Полное предложение" not in "".join(parts) and capture is False
        else:
            assert not selected
        assert len(rows) == 1 + int(private and mode != "auto")
        if len(rows) > 1:
            assert QUESTION in rows[-1]
            assert (
                await db_conn.fetchval("SELECT context_summary FROM chats WHERE user_id=$1", OWNER)
                == "Уточнённый маршрут"
            )
    finally:
        state.purge_user_runtime_state(OWNER)
        dedup.clear_user_dedup(OWNER)
