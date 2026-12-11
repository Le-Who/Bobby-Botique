import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from telegram import Update
from telegram.ext import Application

from app import state, voice_engine
from app.handlers import messages
from app.middleware import debounce
from app.repos import chats
from tests.integration.contracts.test_telegram_settings_reads import MenuWire

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class SpeechWire(MenuWire):
    def __init__(self):
        super().__init__()
        self.notice = asyncio.Event()

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        if endpoint == "getMe":
            return await super().do_request(url, method, request_data, *args, **kwargs)
        assert endpoint in {"sendMessage", "sendChatAction", "deleteMessage", "setMessageReaction", "editMessageText"}
        data = request_data.parameters
        self.calls.append((endpoint, data))
        if endpoint == "sendMessage":
            if data["text"].startswith("Собираю части"):
                self.notice.set()
            result = {
                "message_id": 784 + len(self.calls),
                "date": 1,
                "chat": {"id": data["chat_id"], "type": "private"},
                "text": data["text"],
            }
        else:
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()


@asynccontextmanager
async def speech_surface(uid, monkeypatch):
    wire = SpeechWire()
    app = (
        Application.builder()
        .token("123:synthetic")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    messages.register(app)
    errors = []
    manager = voice_engine.VoiceReplyManager()
    gate = asyncio.Event()

    async def collect(_update, context):
        errors.append(context.error)

    async def no_playback(_uid):
        await gate.wait()

    async def no_generated_response(*args, **kwargs):
        pytest.fail("Explicit source incorrectly reached chat generation")

    app.add_error_handler(collect)
    monkeypatch.setattr("app.handlers.agent.process_long_request", no_generated_response)
    monkeypatch.setattr(voice_engine, "_voice_reply_manager", manager)
    monkeypatch.setattr(manager, "_run_user_queue", no_playback)
    monkeypatch.setattr(manager, "_schedule_refresh", lambda _: None)
    monkeypatch.setattr(debounce, "_DEFAULT_WINDOW_S", 0)
    monkeypatch.setattr("app.cache.redis_client", None)
    try:
        async with app:
            await app.start()
            try:
                yield app, wire, manager
            finally:
                await app.stop()
    finally:
        await manager.close()
        state.purge_user_runtime_state(uid)
    assert not errors, errors


def envelope(app, uid, mid, text, *, room=None, reply_caption=None):
    person = {"id": uid, "first_name": "Fixture", "is_bot": False}
    chat = {"id": uid, "type": "private"} if room is None else {"id": room, "type": "supergroup", "title": "Fixture"}
    msg = {"message_id": mid, "date": 1, "from": person, "chat": chat, "text": text}
    if room is not None:
        msg.update(message_thread_id=26, is_topic_message=True)
    if reply_caption is not None:
        msg["reply_to_message"] = {
            "message_id": mid - 1,
            "date": 1,
            "chat": chat,
            "from": person,
            "caption": reply_caption,
            "document": {"file_id": "dummy-file", "file_unique_id": "dummy-id"},
        }
    return Update.de_json({"update_id": mid, "message": msg}, app.bot)


@pytest.mark.parametrize(
    ("label", "token", "epoch", "blocked", "want"),
    [
        ("custom", 9, 23, False, True),
        ("zero", 7, 0, False, True),
        ("legacy", None, 84, False, False),
        ("legacy-zero", None, 0, False, True),
        ("blocked", 9, 23, True, False),
        ("missing", None, None, False, False),
    ],
)
async def test_registered_speech_uses_the_right_source_and_generation(
    label, token, epoch, blocked, want, db_conn, monkeypatch
):
    uid = 871340 + ["custom", "zero", "legacy", "legacy-zero", "blocked", "missing"].index(label)
    room = -1008867
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", uid, uid + 25)
    await db_conn.execute("INSERT INTO chats(user_id,voice_id,tts_temperature) VALUES($1,'peer voice',0.91)", uid + 25)
    if epoch is not None:
        await db_conn.execute(
            "INSERT INTO chats(user_id,token_count,memory_epoch,private_data_blocked,voice_id,tts_temperature,context_summary,ltm_enabled) VALUES($1,$2,$3,$4,'voice-1',0.25,'private unrelated',false)",
            uid,
            token,
            epoch,
            blocked,
        )
        await db_conn.execute(
            "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','not the requested text')", uid
        )
    async with speech_surface(uid, monkeypatch) as (app, wire, manager):
        await app.process_update(
            envelope(app, uid, 38, "Озвучь это сообщение", room=room, reply_caption="Точный источник.")
        )
        await app.update_queue.join()
        async with asyncio.timeout(4):
            while not manager._queues.get(uid) and not any(
                k == "sendMessage" and not v["text"].startswith("Собираю") for k, v in wire.calls
            ):
                await asyncio.sleep(0.002)
        jobs = list(manager._queues.get(uid, ()))
        assert bool(jobs) == want, wire.calls
        assert not manager._queues.get(uid + 25)
        if want:
            assert len(jobs) == 1
            j = jobs[0]
            assert (j.user_id, j.chat_id, j.reply_to_message_id, j.response_text, j.expected_epoch) == (
                uid,
                room,
                37,
                "Точный источник.",
                epoch,
            )
            assert j.voice == ("voice-1" if token is not None else "")
            assert j.tts_temperature == (0.25 if token is not None else None)
        else:
            assert any(k == "sendMessage" and "недоступна" in v["text"] for k, v in wire.calls), wire.calls


@pytest.mark.parametrize("change", ["voice", "epoch"])
async def test_long_speech_keeps_the_first_generation_but_reads_current_playback_preferences(
    change, db_conn, monkeypatch
):
    uid = 871361 if change == "voice" else 871362
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute(
        "INSERT INTO chats(user_id,token_count,memory_epoch,voice_id,tts_temperature) VALUES($1,5,0,'first voice',0.3)",
        uid,
    )
    body = "тест " * 814 + "конец."
    actual = chats.db_query
    reads = []

    async def capture(sql, params=(), **opts):
        rows = await actual(sql, params, **opts)
        if "FROM public.users u" in sql and params == (uid,):
            reads.append(" ".join(sql.split()))
        return rows

    monkeypatch.setattr(chats, "db_query", capture)
    async with speech_surface(uid, monkeypatch) as (app, wire, manager):
        await app.process_update(envelope(app, uid, 46, "Озвучь: " + body))
        await asyncio.wait_for(wire.notice.wait(), 4)
        await db_conn.execute(
            "UPDATE chats SET voice_id='new voice',tts_temperature=0.75, memory_epoch=$2 WHERE user_id=$1",
            uid,
            1 if change == "epoch" else 0,
        )
        await app.process_update(envelope(app, uid, 47, "Готово"))
        async with asyncio.timeout(4):
            while debounce.has_open_speech_slot(uid, uid) or (
                not manager._queues.get(uid)
                and not any(k == "sendMessage" and "недоступна" in v["text"] for k, v in wire.calls)
            ):
                await asyncio.sleep(0.002)
        jobs = list(manager._queues.get(uid, ()))
        if change == "epoch":
            assert not jobs
        else:
            assert len(jobs) == 1
            j = jobs[0]
            assert (j.reply_to_message_id, j.response_text, j.voice, j.tts_temperature, j.expected_epoch) == (
                46,
                body,
                "new voice",
                0.75,
                0,
            )
    assert len(reads) == 2
    assert all(
        stmt.startswith("SELECT c.voice_id, c.tts_temperature, c.memory_epoch FROM public.users") for stmt in reads
    )
    assert all("active_chat_messages" not in stmt and "context_summary" not in stmt for stmt in reads)
