"""Switching a private saved conversation selects the context for the next ordinary text."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from app import state
from app.handlers import ai_chat, tarot_chat
from app.middleware import debounce, dedup
from app.providers.stream_types import TextDelta
from app.response_delivery.delivery import TelegramResponseDelivery
from tests.integration.contracts.test_group_regular_context import only_local_transports as only_local_transports
from tests.integration.contracts.test_group_regular_context import until
from tests.integration.contracts.test_tarot_room_scope import GROUP, USER, _room_app
from tests.test_delivery_privacy_lifecycle import ScriptedRouter, completed

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("only_local_transports")]


@pytest.mark.parametrize(
    ("entry", "idle", "cold"),
    [
        ("command", False, False),
        ("command", True, True),
        ("button", False, False),
        ("button", True, True),
        ("missing", False, True),
        ("invalid", True, False),
        ("group", False, True),
    ],
)
async def test_next_private_turn_after_switching_a_saved_conversation(db_conn, monkeypatch, entry, idle, cold):
    question, ordinary_reply, tarot_reply = "Как играть вдвоём?", "Раздайте карты.", "Ответ таролога."
    saved, prior, reading = "Сохранённые правила игры", "Несохранённая беседа", "Прежний расклад"
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", USER)
    await db_conn.execute(
        "INSERT INTO chats(user_id,model,ltm_enabled,search_enabled) VALUES($1,'gemini-2.5-flash',false,false)", USER
    )
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user',$2)", USER, prior)
    cid = await db_conn.fetchval("INSERT INTO conversations(user_id,title) VALUES($1,$2) RETURNING id", USER, saved)
    await db_conn.execute(
        "INSERT INTO conversation_messages(conversation_id,owner_user_id,role,content) VALUES($1,$2,'user',$3)",
        cid,
        USER,
        saved,
    )
    session = {"history": [{"role": "user", "parts": [reading]}], "last_activity_at": 1 if idle else time.time()}
    await db_conn.execute("INSERT INTO user_state(user_id,tarot_mode,tarot_session) VALUES($1,true,$2)", USER, session)
    state.purge_user_runtime_state(USER)
    dedup.clear_user_dedup(USER)
    if not cold:
        assert (await state.ensure_state_loaded(USER)).tarot_session == session

    router, tarot = ScriptedRouter([TextDelta(ordinary_reply), completed()]), AsyncMock(return_value=(tarot_reply, 1))
    monkeypatch.setattr(tarot_chat, "get_provider_router", lambda: object())
    monkeypatch.setattr("app.process_policies.execute_text_process", tarot)
    monkeypatch.setattr(
        ai_chat, "_resolve_ai_request", AsyncMock(return_value=({"api_key": "fixture"}, "gemini-2.5-flash", "direct"))
    )
    monkeypatch.setattr(
        "app.response_delivery.delivery.get_telegram_response_delivery", lambda: TelegramResponseDelivery(router)
    )
    monkeypatch.setattr(debounce, "_DEFAULT_WINDOW_S", 0)
    wire, app, send = _room_app()
    try:
        async with app:
            if entry == "button":
                await send("Выберите беседу", call=f"conv_switch_to:{cid}")
                assert any(m == "answerCallbackQuery" and "✅" in d.get("text", "") for m, d in wire.calls)
            else:
                target = "не-ID" if entry == "invalid" else str(cid + 1 if entry == "missing" else cid)
                await send(
                    f"/switch {target}",
                    GROUP if entry == "group" else USER,
                    "supergroup" if entry == "group" else "private",
                )
                confirmation = (
                    "Использование: /switch"
                    if entry == "invalid"
                    else "❌ Беседа не найдена"
                    if entry == "missing"
                    else f"✅ Переключились на беседу {cid}"
                )
                assert any(m == "sendMessage" and d["text"].startswith(confirmation) for m, d in wire.calls)
            initial = prior if entry in {"invalid", "missing"} else saved
            assert await db_conn.fetchval("SELECT content FROM active_chat_messages WHERE user_id=$1", USER) == initial
            switch_messages = [d["text"] for m, d in wire.calls if m == "sendMessage"]
            removed = [
                d["chat_id"]
                for m, d in wire.calls
                if m == "sendMessage" and d.get("reply_markup", {}).get("remove_keyboard")
            ]
            wire.calls.clear()
            await send(question)
            await until(
                lambda: any(
                    d.get("text") in {ordinary_reply, tarot_reply} or "Как обработать" in d.get("text", "")
                    for _, d in wire.calls
                )
            )
            await until(lambda: not state.get_active_task(USER))
        ordinary = entry in {"command", "button"}
        rows = [
            r["content"]
            for r in await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", USER)
        ]
        if ordinary:
            assert not tarot.await_count and len(router.requests) == 1, (
                tarot.await_count,
                len(router.requests),
                wire.calls,
            )
            assert [p.text for turn in router.requests[0].turns for p in turn.parts] == [saved, question]
            assert rows == [saved, question, ordinary_reply]
            assert removed == [USER]
            if entry == "command":
                assert switch_messages == [f"✅ Переключились на беседу {cid}"]
            async with asyncio.timeout(5):
                while await db_conn.fetchval("SELECT tarot_mode FROM user_state WHERE user_id=$1", USER):
                    await asyncio.sleep(0.01)
            state.purge_user_runtime_state(USER)
            restored = await state.ensure_state_loaded(USER)
            assert not restored.tarot_mode and restored.tarot_session is None
        else:
            assert not router.requests and rows == [initial] and not removed
            if idle:
                assert not tarot.await_count and state.get_tarot_session(USER)["pending_idle_text"] == question
            else:
                assert tarot.await_args.args[0] == "tarot.chat" and tarot.await_args.kwargs["history"][0]["parts"] == [
                    reading
                ]
        assert state.is_in_tarot_mode(USER) is not ordinary
    finally:
        state.purge_user_runtime_state(USER)
        dedup.clear_user_dedup(USER)
