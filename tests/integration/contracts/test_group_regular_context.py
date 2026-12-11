"""Use opaque self-owned fixtures only; verify which families of context are requested, without any external service."""

import asyncio
import hashlib
import ipaddress
import json
import socket
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2 as httpx
import pytest
from openai import AsyncOpenAI
from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from app import state
from app.database import db_manager
from app.handlers import ai_chat, callbacks, commands, memory_commands, messages
from app.handlers.retry_requests import current_request
from app.middleware import dedup
from app.providers import openai as direct
from app.repos import memory, memory_autosave
from app.response_delivery.delivery import TelegramResponseDelivery
from app.runtime_settings import lifecycle
from app.runtime_settings.store import SettingsSnapshot
from tests.test_openai_provider import Stream, completed, frame

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
OWNER, OTHER = 726411, 726412
USER = {"id": OWNER, "first_name": "Fixture", "is_bot": False, "language_code": "ru"}
TEXT = "Почему учебный воздушный змей с яркой ленточкой держится в воздухе над полем?"
ANSWER = "Локальный ответ про учебного змея."
MODEL = "openai-direct/gpt-6.1-terra"

BOT = {"id": 7766, "is_bot": True, "first_name": "Fixture", "username": "closed_qa_bot"}


@pytest.fixture(autouse=True)
def only_local_transports(monkeypatch):
    original_connect = socket.socket.connect

    def local_connect(sock, address):
        if isinstance(address, tuple):
            assert ipaddress.ip_address(address[0]).is_loopback
        return original_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_connect)


async def until(check):
    async with asyncio.timeout(8):
        while not check():
            await asyncio.sleep(0.005)


class Wire(BaseRequest):
    read_timeout = 3

    def __init__(self):
        self.ledger = []
        self.out = {}
        self.keyboards = {}
        self.acks = []
        self.next = 200

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, *a, **kw):
        kind = url.rsplit("/", 1)[-1]
        p = dict(request_data.parameters) if request_data else {}
        if kind == "getMe":
            result = BOT
        elif kind in ("sendMessage", "editMessageText", "editMessageReplyMarkup"):
            chat = p["chat_id"]
            mid = p.get("message_id")
            if mid is None:
                mid = self.next
                self.next += 1
            prev = self.out.get((chat, mid), {})
            thread = p.get("message_thread_id", prev.get("message_thread_id"))
            result = {
                "date": 1,
                "message_id": mid,
                "from": BOT,
                "chat": {"id": chat, "type": "private" if chat > 0 else "supergroup"},
                "text": p.get("text", prev.get("text", "")),
            }
            if thread is not None:
                result.update(message_thread_id=thread, is_topic_message=True)
            if isinstance(kb := p.get("reply_markup"), dict):
                self.keyboards[chat, mid] = [
                    b["callback_data"] for row in kb["inline_keyboard"] for b in row if "callback_data" in b
                ]
            self.out[chat, mid] = result
            self.ledger.append((kind, chat, thread, result["text"]))
        elif kind == "answerCallbackQuery":
            self.acks.append((p["callback_query_id"], p.get("text")))
            result = True
        else:
            assert kind in ("sendChatAction", "setMessageReaction", "deleteMessage"), kind
            result = True
        return 200, json.dumps({"ok": True, "result": result}, ensure_ascii=False).encode()


@pytest.mark.parametrize(
    "case",
    [
        "private-on",
        "private-off",
        "shared-on",
        "shared-off",
        "quoted",
        "different-topic",
        "different-room",
        "topic-root",
        "repeat",
        "continue-twice",
        "continue-retry",
        "continue-expired",
        "continue-foreign",
        "continue-epoch",
        "continue-other-topic",
        "next-private",
    ],
)
async def test_registered_regular_turn_keeps_personal_and_visible_context_apart(
    db_conn, monkeypatch, case, single_text_windows
):
    from app.repos.chats import SharedTurnState

    single_text_windows(2 if case in ("next-private", "continue-other-topic") else 1, real_time=case == "private-on")

    writer = ai_chat.save_chat_turn
    written = []

    async def observe_writer(uid, snapshot, **kwargs):
        written.append((uid, isinstance(snapshot, SharedTurnState)))
        return await writer(uid, snapshot, **kwargs)

    monkeypatch.setattr(ai_chat, "save_chat_turn", observe_writer)
    enabled = not case.endswith("-off")
    for key in ("local-fixture", "fixture"):
        await db_conn.execute(
            "INSERT INTO api_keys(api_key,key_hash) VALUES($1,$2)", key, hashlib.sha256(key.encode()).hexdigest()
        )
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", OWNER)
    markers = ("OWNER_HISTORY_FIXTURE_40", "OWNER_SUMMARY_FIXTURE_41", "OWNER_ROLE_FIXTURE_42")
    await db_conn.execute(
        "INSERT INTO chats(user_id,ltm_enabled,model,token_count,context_summary,system_prompt) VALUES($1,$2,$3,11,$4,$5)",
        OWNER,
        enabled,
        MODEL,
        markers[1],
        markers[2],
    )
    await db_conn.execute(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user',$2)", OWNER, markers[0]
    )
    from app.context import compression

    raw_inject = compression.inject_memory_layers
    recalls = []

    async def observe(**kw):
        recalls.append(True)
        return await raw_inject(**kw)

    monkeypatch.setattr(compression, "inject_memory_layers", observe)
    state.purge_user_runtime_state(OWNER)
    dedup.clear_user_dedup(OWNER)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    monkeypatch.setattr("app.intent_router.try_direct_intent", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "app.voice_intent.detect_tts_intent", AsyncMock(return_value=SimpleNamespace(explicit_tts=False))
    )
    monkeypatch.setattr("app.repos.keys.get_available_gemini_key", AsyncMock(return_value={"api_key": "local-fixture"}))
    monkeypatch.setattr("app.repos.memory_extraction.extract_and_store_graph", AsyncMock())
    monkeypatch.setattr("app.repos.memory_consolidation.should_check_consolidation", lambda _: False)
    monkeypatch.setattr(memory, "_get_embedding", AsyncMock(return_value=[0.1] * 768))
    requested = []
    recovery = case.startswith("continue-")

    async def transport(req):
        requested.append(json.loads(req.content))
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=Stream(
                [
                    frame("response.output_text.delta", delta=f"{ANSWER} {len(requested)}"),
                    frame(
                        "response.incomplete",
                        response={"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
                    )
                    if recovery and (len(requested) == 1 or (case == "continue-twice" and len(requested) == 2))
                    else completed(
                        usage={
                            "input_tokens": 9,
                            "output_tokens": 3,
                            "total_tokens": 12,
                            "input_tokens_details": {"cached_tokens": 0},
                        }
                    ),
                ]
            ),
        )

    client = AsyncOpenAI(
        api_key="synthetic",
        base_url="http://127.0.0.1/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(transport), trust_env=False),
    )
    route = direct.OpenAIProvider("synthetic")

    class LocalRouter:
        async def stream(self, req):
            async with aclosing(route.stream(req, model_name=MODEL)) as events:
                async for e in events:
                    yield e

    monkeypatch.setattr(direct, "_get_sdk_client", lambda _: client)
    monkeypatch.setattr(
        ai_chat,
        "_resolve_ai_request",
        AsyncMock(return_value=({"api_key": "fixture", "key_hash": "fixture"}, MODEL, "direct")),
    )
    monkeypatch.setattr(
        "app.response_delivery.delivery.get_telegram_response_delivery", lambda: TelegramResponseDelivery(LocalRouter())
    )
    snap = lifecycle._operation_snapshot.set(SettingsSnapshot(1, {}))
    w = Wire()
    app = (
        Application.builder()
        .token("123:fixture")
        .request(w)
        .get_updates_request(w)
        .updater(None)
        .job_queue(None)
        .build()
    )
    commands.register(app)
    callbacks.register(app)
    messages.register(app)
    memory_commands.register(app)
    room = -100487261
    topic = 7
    quote = "VISIBLE_QUOTE_FIXTURE_46"
    second_text = "Обычная проверочная реплика про учебный глобус."
    is_private = case.startswith("private-")
    first_chat = (OWNER, None) if is_private else (room, topic)

    async def incoming(cid, tid, mid, question, refer=False):
        chat = {"id": cid, "type": "private" if cid > 0 else "supergroup"}
        msg = {"date": 1, "from": USER, "chat": chat, "text": question, "message_id": mid}
        if tid is not None:
            msg.update(message_thread_id=tid, is_topic_message=True)
        if refer:
            quote_chat = chat if case != "different-room" else {"id": room - 1, "type": "supergroup"}
            reply = {
                "message_id": topic if case == "topic-root" else 29,
                "date": 1,
                "from": BOT,
                "chat": quote_chat,
                "text": quote,
            }
            if case != "topic-root":
                reply.update(message_thread_id=topic + 1 if case == "different-topic" else topic, is_topic_message=True)
            msg["reply_to_message"] = reply
        await app.process_update(Update.de_json({"update_id": mid, "message": msg}, app.bot))

    async def wait_reply(n, expected_room):
        await until(lambda: any(f"{ANSWER} {n}" in text for _, _, _, text in w.ledger))
        assert {(cid, tid) for _, cid, tid, text in w.ledger if f"{ANSWER} {n}" in text} == {expected_room}
        await until(lambda: not state.get_active_task(OWNER) or state.get_active_task(OWNER).done())
        await memory_autosave.drain_pending_memory_writes(5)

    async def personal_history():
        return [
            r["content"]
            for r in await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", OWNER)
        ]

    async def memories():
        return [
            r["content"] for r in await db_conn.fetch("SELECT content FROM long_term_memory WHERE user_id=$1", OWNER)
        ]

    try:
        async with app:
            await app.start()
            try:
                await incoming(
                    *first_chat,
                    33,
                    TEXT,
                    recovery or case in ("quoted", "different-topic", "different-room", "topic-root", "repeat"),
                )
                await wait_reply(1, first_chat)
                sent = json.dumps(requested[0], ensure_ascii=False)
                assert TEXT in sent
                assert [m in sent for m in markers] == [is_private] * 3
                visible_quote = recovery or case in ("quoted", "topic-root", "repeat")
                assert (quote in sent) is visible_quote
                assert bool(recalls) is (enabled and is_private)
                assert await memories() == ([TEXT] if is_private and enabled else [])
                if is_private:
                    assert await personal_history() == [markers[0], TEXT, f"{ANSWER} 1"]
                else:
                    assert await personal_history() == [markers[0]]
                    unchanged = await db_conn.fetchrow(
                        "SELECT token_count,context_summary,system_prompt FROM chats WHERE user_id=$1", OWNER
                    )
                    assert tuple(unchanged) == (11, markers[1], markers[2])
                if recovery:

                    def button(prefix):
                        return next(
                            (w.out[cid, mid], b)
                            for (cid, mid), buttons in reversed(w.keyboards.items())
                            for b in buttons
                            if b.startswith(prefix)
                        )

                    async def click(choice, n, who=USER):
                        msg, data = choice
                        reply = {"id": str(n), "chat_instance": "closed", "from": who, "message": msg, "data": data}
                        await app.process_update(Update.de_json({"update_id": n, "callback_query": reply}, app.bot))

                    original = button("continue_stream")
                    if case in ("continue-twice", "continue-retry"):
                        await click(original, 36)
                        await wait_reply(2, first_chat)
                        follow = json.dumps(requested[1], ensure_ascii=False)
                        assert all(x in follow for x in (TEXT, quote, f"{ANSWER} 1"))
                        assert not any(m in follow for m in markers)
                        if case == "continue-twice":
                            await click(original, 37)
                            assert w.acks[-1][0] == "37" and w.acks[-1][1] and len(requested) == 2
                            await click(button("continue_stream"), 38)
                        else:
                            await click(button("retry_last:"), 38)
                        await wait_reply(3, first_chat)
                        last = json.dumps(requested[2], ensure_ascii=False)
                        assert all(x in last for x in (TEXT, quote))
                        assert all((f"{ANSWER} {n}" in last) is (case == "continue-twice") for n in (1, 2))
                        assert not any(m in last for m in markers)
                    else:
                        who = USER
                        if case == "continue-expired":
                            state.purge_user_runtime_state(OWNER)
                        elif case == "continue-foreign":
                            await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", OTHER)
                            who = {**USER, "id": OTHER}
                        elif case == "continue-epoch":
                            from app.repos.chats import set_ltm_enabled

                            await set_ltm_enabled(OWNER, False)
                        elif case == "continue-other-topic":
                            await incoming(room, topic + 1, 35, second_text)
                            await wait_reply(2, (room, topic + 1))
                        before = len(requested)
                        await click(original, 36, who)
                        await until(
                            lambda: all(
                                (task := state.get_active_task(uid)) is None or task.done() for uid in (OWNER, OTHER)
                            )
                        )
                        assert w.acks[-1][0] == "36" and w.acks[-1][1] and len(requested) == before
                    assert await personal_history() == [markers[0]] and not await memories()
                if case == "repeat":
                    replay = current_request(OWNER)
                    mid, cid = replay.response_ref
                    clicked = {
                        "id": "again",
                        "chat_instance": "test-room",
                        "from": USER,
                        "message": w.out[cid, mid],
                        "data": replay.callback_data,
                    }
                    await app.process_update(Update.de_json({"update_id": 34, "callback_query": clicked}, app.bot))
                    await wait_reply(2, first_chat)
                    repeat = json.dumps(requested[1], ensure_ascii=False)
                    assert TEXT in repeat and quote in repeat and not any(m in repeat for m in markers)
                    assert await personal_history() == [markers[0]] and not await memories()
                if case == "next-private":
                    await incoming(OWNER, None, 35, second_text)
                    await wait_reply(2, (OWNER, None))
                    dm = json.dumps(requested[1], ensure_ascii=False)
                    assert all(m in dm for m in markers) and second_text in dm and TEXT not in dm
                    assert await personal_history() == [markers[0], second_text, f"{ANSWER} 2"]
                assert written == ([(OWNER, False)] if is_private or case == "next-private" else [])
            finally:
                await app.stop()
    finally:
        await memory_autosave.cancel_user_memory_tasks(OWNER)
        lifecycle._operation_snapshot.reset(snap)
        state.purge_user_runtime_state(OWNER)
        dedup.clear_user_dedup(OWNER)
        await client.close()


async def test_group_projection_needs_no_personal_content_privileges(db_conn, contract_database_url, monkeypatch):
    from uuid import uuid4

    import asyncpg

    from app.repos.chats import get_shared_turn_state

    role = f"ordinary_group_reader_{uuid4().hex}"
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", OWNER, OTHER)
    await db_conn.execute(
        """INSERT INTO chats(user_id,model,token_count,memory_epoch,ltm_enabled,system_prompt,context_summary)
           VALUES($1,$2,NULL,0,true,'private role fixture','private summary fixture')""",
        OWNER,
        MODEL,
    )
    await db_conn.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT(user_id,is_authorized) ON users TO "{role}"')
        await db_conn.execute(
            f'GRANT SELECT(user_id,model,thinking_level,voice_id,tts_temperature,memory_epoch,private_data_blocked) ON chats TO "{role}"'
        )

        async def use_role(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=1, setup=use_role) as pool:
            assert not await pool.fetchval(
                "SELECT has_table_privilege(current_user,'active_chat_messages','SELECT') OR has_column_privilege(current_user,'chats','system_prompt','SELECT') OR has_column_privilege(current_user,'chats','context_summary','SELECT') OR has_table_privilege(current_user,'long_term_memory','SELECT')"
            )
            monkeypatch.setattr(db_manager, "pool", pool)
            audience = (-88773, 12)
            existing = await get_shared_turn_state(OWNER, audience)
            new = await get_shared_turn_state(OTHER, audience)
            absent = await get_shared_turn_state(OTHER + 1, audience)
            assert (existing.audience, existing.model, existing.memory_epoch, existing._has_persisted_chat) == (
                audience,
                MODEL,
                0,
                True,
            )
            for live in (existing, new):
                assert (
                    not live.ltm_enabled
                    and not live.history
                    and live.system_prompt is None
                    and live.context_summary is None
                    and not live.private_data_blocked
                )
            assert not new._has_persisted_chat and absent.private_data_blocked
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')
