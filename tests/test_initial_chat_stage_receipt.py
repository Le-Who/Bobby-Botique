import asyncio

import httpx
import pytest
from telegram import Bot, Message
from telegram.request import HTTPXRequest

from app.handlers.messages import show_long_wait_retry
from app.utils.heartbeat import InitialChatStage, register_heartbeat, unregister_heartbeat
from app.utils.stage_indicators import STAGES_CHAT, STAGES_SEARCH_QUICK, update_stage

INITIAL = "🤔 Думаю..."


@pytest.mark.parametrize(
    ("case", "first_edits"),
    [
        ("owner", 0),
        ("old-message", 1),
        ("other-chat", 1),
        ("old-owner", 1),
        ("unregistered", 1),
        ("keyboard", 1),
        ("formatted", 1),
        ("changed", 1),
        ("other-stage", 2),
        ("uncertain-notice", 2),
        ("notice", 2),
    ],
)
async def test_known_initial_chat_stage_is_one_use_and_fails_closed(case, first_edits):
    calls = []
    packet = {"message_id": 52, "date": 1, "chat": {"id": 72, "type": "private"}, "text": INITIAL}

    async def wire(req):
        method = req.url.path.rsplit("/", 1)[-1]
        if method == "getMe":
            result = {"id": 5, "is_bot": True, "first_name": "B", "username": "b_bot"}
        else:
            assert method == "editMessageText"
            calls.append(req.content)
            if case == "uncertain-notice" and len(calls) == 1:
                raise httpx.ReadError("unconfirmed write")
            result = packet
        return httpx.Response(200, json={"ok": True, "result": result})

    def transport():
        return HTTPXRequest(httpx_kwargs={"trust_env": False, "transport": httpx.MockTransport(wire)})

    class Address:
        id = 72

        def __bool__(self):
            return False

    async with Bot(
        "5:offline", base_url="https://telegram.invalid/bot", request=transport(), get_updates_request=transport()
    ) as bot:
        data = dict(packet)
        if case == "keyboard":
            data["reply_markup"] = {"inline_keyboard": [[{"text": "K", "callback_data": "callback"}]]}
        if case == "formatted":
            data["entities"] = [{"type": "bold", "offset": 0, "length": 2}]
        if case == "changed":
            data["text"] = "В очереди"
        message = Message.de_json(data, bot)
        event = InitialChatStage(message)
        replacement = asyncio.Event()
        register_heartbeat(52, event, Address())
        try:
            if case == "old-message":
                message = Message.de_json(data, bot)
            if case == "other-chat":
                message = Message.de_json({**data, "chat": {"id": 73, "type": "private"}}, bot)
            if case == "old-owner":
                register_heartbeat(52, replacement, Address())
            if case == "unregistered":
                unregister_heartbeat(52, event=event)
            if case == "other-stage":
                await update_stage(message, STAGES_SEARCH_QUICK, 0)
            if case in {"uncertain-notice", "notice"}:
                await show_long_wait_retry(message, event, delay_seconds=0.0)
            await update_stage(message, STAGES_CHAT, 0)
            assert len(calls) == first_edits
            await update_stage(message, STAGES_CHAT, 0)
            assert len(calls) == first_edits + 1
            assert httpx.QueryParams(calls[-1])["message_id"] == "52"
        finally:
            unregister_heartbeat(52, event=event)
            unregister_heartbeat(52, event=replacement)
