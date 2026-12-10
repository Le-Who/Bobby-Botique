"""A retry button must have one non-blocking owner in the bot's real PTB registration."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from app.handlers import inline
from app.i18n import t


class CallbackTransport(BaseRequest):
    read_timeout = 1

    def __init__(self):
        self.acknowledging = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = []

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        if endpoint == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "Fixture"}
        else:
            assert endpoint in {"answerCallbackQuery", "editMessageText"}
            self.calls.append((endpoint, request_data.parameters))
            if endpoint == "answerCallbackQuery":
                self.acknowledging.set()
                await self.release.wait()
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()


@pytest.fixture
async def registered(monkeypatch):
    import bot

    wire = CallbackTransport()
    builder = Application.builder().updater(None).job_queue(None).get_updates_request(wire)
    registered_bot = Mock()
    monkeypatch.setattr(Application, "builder", lambda: builder)
    monkeypatch.setattr("telegram.request.HTTPXRequest", lambda **_: wire)
    monkeypatch.setattr("app.bot_instance.register_bot", registered_bot)
    monkeypatch.setattr("app.observability.load_metrics.register_ingress", Mock())
    monkeypatch.setattr("app.dashboard_sources.bot_lifecycle", Mock())
    monkeypatch.setattr("app.voice_engine.get_voice_reply_manager", lambda: SimpleNamespace(start=AsyncMock()))
    monkeypatch.setattr("app.bot_commands.install_public_command_menu", AsyncMock(side_effect=asyncio.CancelledError))
    monkeypatch.setattr(bot, "shutdown_event", asyncio.Event())
    with pytest.raises(asyncio.CancelledError):
        await bot.run_bot_with_retry()
    app = registered_bot.call_args.kwargs["application"]
    await app.start()
    try:
        yield app, wire
    finally:
        wire.release.set()
        if app.running:
            await app.stop()
        await app.shutdown()


@pytest.mark.parametrize("action", ["fresh", "expired", "noop"])
async def test_inline_click_has_one_nonblocking_owner(registered, monkeypatch, action):
    app, wire = registered
    monkeypatch.setattr(inline, "_retry_store", {})
    generation = AsyncMock()
    queue = Mock(side_effect=lambda coro: coro.close())
    monkeypatch.setattr(inline, "_generate_and_edit_inline", generation)
    monkeypatch.setattr("app.utils.background_tasks.get_task_manager", lambda: SimpleNamespace(submit=queue))
    data = "inline_noop"
    if action != "noop":
        token = inline._store_retry_params("sample", "formal", 7)
        if action == "expired":
            inline._retry_store[token]["ts"] -= inline._RETRY_TTL_S + 1
        data = f"inl_retry:{token}"
    update = Update.de_json(
        {
            "update_id": 1,
            "callback_query": {
                "id": "click",
                "chat_instance": "fixture",
                "inline_message_id": "inline-one",
                "from": {"id": 7, "is_bot": False, "first_name": "Test", "language_code": "ru"},
                "data": data,
            },
        },
        app.bot,
    )

    handled = asyncio.create_task(app.process_update(update))
    try:
        await asyncio.wait_for(wire.acknowledging.wait(), 3)
        nonblocking = handled.done()
    finally:
        wire.release.set()
        await handled
    await app.stop()

    assert [name for name, _ in wire.calls] == ["answerCallbackQuery"] + (
        [] if action == "noop" else ["editMessageText"]
    )
    assert nonblocking, "Telegram acknowledgement must not block the update dispatcher"
    assert wire.calls[0][1]["callback_query_id"] == "click"
    if action != "noop":
        edit = wire.calls[1][1]
        assert edit["inline_message_id"] == "inline-one"
        assert edit["text"] == (
            inline._placeholder_html("Fixture", "ru") if action == "fresh" else t("inline.retry_expired", "ru")
        )
    if action == "fresh":
        generation.assert_called_once_with(
            bot=app.bot, inline_message_id="inline-one", user_query="sample", tone_id="formal", user_id=7, lang="ru"
        )
        queue.assert_called_once()
    else:
        generation.assert_not_called()
        queue.assert_not_called()
