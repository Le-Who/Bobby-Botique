"""A registered private Tarot session is not an input mode for the user's other chats."""

import asyncio
import json
import time
from copy import deepcopy
from uuid import uuid4

import pytest
from telegram import Update

from app import state
from app.database import db_manager
from app.handlers import callbacks, commands, messages, tarot_chat
from app.providers.request_factory import generation_request_from_history
from tests.integration.contracts.test_telegram_settings_reads import MenuWire, make_application

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]
USER = 488053
GROUP = -100488053
FIRST = "Первый синтетический личный вопрос"
SECOND = "Второй синтетический личный вопрос"


class TarotWire(MenuWire):
    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        if url.endswith(("/deleteMessage", "/sendChatAction")):
            self.calls.append((url.rsplit("/", 1)[-1], request_data.parameters))
            return 200, json.dumps({"ok": True, "result": True}).encode()
        return await super().do_request(url, method, request_data, *args, **kwargs)


def _room_app(wire=None):
    wire = wire or TarotWire()
    app = make_application(wire)
    commands.register(app)
    callbacks.register(app)
    messages.register(app)
    user = {"id": USER, "is_bot": False, "first_name": "fixture"}
    seq = 0

    async def dispatch(text, chat_id=USER, chat_type="private", call=None, *, running=False, edit=False):
        nonlocal seq
        seq += 1
        msg = {"message_id": seq, "date": 1, "from": user, "chat": {"id": chat_id, "type": chat_type}, "text": text}
        if text == "/tarot":
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": 6}]
        if chat_type == "supergroup":
            msg.update(message_thread_id=12, is_topic_message=True)
        env = (
            {"update_id": seq, "edited_message" if edit else "message": msg}
            if not call
            else {
                "update_id": seq,
                "callback_query": {
                    "id": "fixture-id",
                    "from": user,
                    "chat_instance": "fixture",
                    "data": call,
                    "message": msg,
                },
            }
        )
        if not running:
            await app.start()
        try:
            await app.process_update(Update.de_json(env, app.bot))
        finally:
            if not running:
                await app.stop()  # Drain the registered non-blocking Telegram handler.

    return wire, app, dispatch


@pytest.mark.parametrize("operation", ["group_warm", "group_cold", "end", "idle_continue", "idle_llm", "wrong_private"])
async def test_private_tarot_does_not_consume_other_chats(operation, db_conn, monkeypatch):
    state.purge_user_runtime_state(USER)
    db_manager._user_auth_cache.pop(USER, None)
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", USER)
    epoch = await db_conn.fetchval(
        "INSERT INTO chats(user_id,ltm_enabled) VALUES($1,false) RETURNING memory_epoch", USER
    )
    calls, ordinary, misrouted = [], [], []

    async def local_process(process, _models, **kw):
        assert process == "tarot.chat"
        req = await generation_request_from_history(models=("fixture",), history=kw["history"])
        live = await db_conn.fetchval(
            "SELECT memory_epoch FROM private_data_leases WHERE user_id=$1 AND purpose='interaction:tarot'", USER
        )
        assert live == epoch
        calls.append((kw["chat_id"], [p.text for t in req.turns for p in t.parts]))
        return "Локальный ответ.", 1

    async def ordinary_rate_gate(uid):
        ordinary.append(uid)
        return False  # The real ordinary group route, intentionally stopped before external work.

    async def ordinary_callback(*args, **kw):
        misrouted.append(kw)

    monkeypatch.setattr(tarot_chat, "get_provider_router", lambda: object())
    monkeypatch.setattr("app.process_policies.execute_text_process", local_process)
    monkeypatch.setattr(messages, "check_user_rate_limit", ordinary_rate_gate)
    monkeypatch.setattr("app.handlers.agent.process_long_request", ordinary_callback)
    wire, app, dispatch = _room_app()
    pending_token = uuid4().hex[:16]
    try:
        async with app:
            await dispatch("/tarot")
            await dispatch(FIRST)
            assert len(calls) == 1 and calls[0] == (USER, [FIRST])
            session = deepcopy(state.get_tarot_session(USER))
            session.update(pending_idle_text=FIRST, pending_idle_token=pending_token, last_activity_at=time.time())
            state.set_tarot_session(USER, session)
            assert await state._persist(state.get_user_state(USER), retry_on_failure=False)
            if operation == "group_cold":
                state.purge_user_runtime_state(
                    USER
                )  # Test the fallback router after a real durable reload, not just its early filter.
            wire.calls.clear()
            cb = (
                "tarot_idle:" + operation.split("_", 1)[1] + ":" + pending_token
                if operation.startswith("idle_")
                else None
            )
            text = tarot_chat.TAROT_END_SESSION_TEXT if operation == "end" else "Синтетическое сообщение другой комнаты"
            await dispatch(
                text,
                USER + 1 if operation == "wrong_private" else GROUP,
                "private" if operation == "wrong_private" else "supergroup",
                cb,
            )
            assert calls == [(USER, [FIRST])] and not misrouted
            if cb:
                assert [event for event, _ in wire.calls] == ["answerCallbackQuery"]
                assert not ordinary
            else:
                assert ordinary == [USER]
            retained = state.get_tarot_session(USER)
            assert retained == session and state.is_in_tarot_mode(USER)
            await dispatch(SECOND)
            assert calls[-1] == (USER, [FIRST, "Локальный ответ.", SECOND])
            assert not await db_conn.fetchval("SELECT count(*) FROM private_data_leases WHERE user_id=$1", USER)
    finally:
        state.purge_user_runtime_state(USER)
        db_manager._user_auth_cache.pop(USER, None)


@pytest.mark.parametrize("order", ["private_first", "group_waiting", "edited", "explicit_private_stop"])
async def test_room_with_active_private_reading_receives_only_its_own_outcome(order, db_conn, monkeypatch):
    """Two normal simultaneous inputs. A busy reply must not cancel another room's accepted work."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.i18n import t
    from app.middleware import debounce, dedup

    state.purge_user_runtime_state(USER)
    dedup.clear_user_dedup(USER)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    monkeypatch.setattr(debounce, "_DEFAULT_WINDOW_S", 0.01)
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", USER)
    epoch = await db_conn.fetchval(
        "INSERT INTO chats(user_id,ltm_enabled) VALUES($1,false) RETURNING memory_epoch", USER
    )
    hold = asyncio.Event()
    entered = asyncio.Event()
    group_wait = asyncio.Event()
    group_go = asyncio.Event()
    group_replied = asyncio.Event()
    cancelled = []
    calls = []

    async def local_tarot(_process, _models, **kw):
        assert (
            kw["chat_id"] == USER
            and await db_conn.fetchval(
                "SELECT memory_epoch FROM private_data_leases WHERE user_id=$1 AND purpose='interaction:tarot'", USER
            )
            == epoch
        )
        entered.set()
        try:
            await hold.wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return "Личный расклад готов", 1

    async def draw_check(_text):
        if order == "group_waiting" and not group_go.is_set():
            group_wait.set()
            await group_go.wait()
        return None

    async def ordinary(text):
        calls.append(text)
        return SimpleNamespace(handled=True, text="Обычный ответ группе", context_data=None)

    class Wire(TarotWire):
        async def do_request(self, url, method, request_data=None, *args, **kw):
            result = await super().do_request(url, method, request_data, *args, **kw)
            if url.endswith("/sendMessage") and request_data.parameters["chat_id"] == GROUP:
                group_replied.set()
            return result

    monkeypatch.setattr(tarot_chat, "get_provider_router", lambda: object())
    monkeypatch.setattr("app.process_policies.execute_text_process", local_tarot)
    monkeypatch.setattr("app.handlers.cmd_image.check_draw_intent_async", draw_check)
    monkeypatch.setattr("app.intent_router.try_direct_intent", ordinary)
    monkeypatch.setattr(
        "app.voice_intent.detect_tts_intent", AsyncMock(return_value=SimpleNamespace(explicit_tts=False))
    )
    wire, app, send = _room_app(Wire())
    try:
        async with app:
            await send("/tarot")
            await app.start()
            try:
                if order == "group_waiting":
                    await send("Первый обычный вопрос", GROUP, "supergroup", running=True)
                    await asyncio.wait_for(group_wait.wait(), 5)
                await send(FIRST, running=True)
                await asyncio.wait_for(entered.wait(), 5)
                if order == "explicit_private_stop":
                    await send(tarot_chat.TAROT_END_SESSION_TEXT, running=True)
                else:
                    if order != "group_waiting":
                        await send("Первый обычный вопрос", GROUP, "supergroup", running=True, edit=order == "edited")
                    group_go.set()
                    await asyncio.wait_for(group_replied.wait(), 5)
                    hold.set()
            finally:
                group_go.set()
                if order != "explicit_private_stop":
                    hold.set()
                await asyncio.wait_for(app.stop(), 5)
            own = [d["text"] for m, d in wire.calls if m == "sendMessage" and d["chat_id"] == USER]
            group = [
                (d.get("message_thread_id"), d["text"])
                for m, d in wire.calls
                if m == "sendMessage" and d["chat_id"] == GROUP
            ]
            if order == "explicit_private_stop":
                assert cancelled == [True] and "Личный расклад готов" not in own and not state.is_in_tarot_mode(USER)
            else:
                assert (
                    not cancelled and own.count("Личный расклад готов") == 1 and group == [(12, t("busy.toast", "ru"))]
                )
                assert not calls
                await send("Другой обычный вопрос", GROUP, "supergroup")
                assert len(calls) == 1 and any(
                    m == "sendMessage" and d.get("chat_id") == GROUP and d["text"] == "Обычный ответ группе"
                    for m, d in wire.calls
                )
            assert not await db_conn.fetchval("SELECT count(*) FROM private_data_leases WHERE user_id=$1", USER)
    finally:
        hold.set()
        group_go.set()
        state.purge_user_runtime_state(USER)
        dedup.clear_user_dedup(USER)
