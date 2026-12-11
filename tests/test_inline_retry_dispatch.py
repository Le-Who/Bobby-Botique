"""Exercise inline selections and buttons through the bot's real PTB registration."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree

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
            assert endpoint in {"answerCallbackQuery", "answerInlineQuery", "editMessageText"}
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


@pytest.mark.parametrize("action", ["fresh", "expired", "noop", "feedback_noop"])
async def test_inline_click_has_one_nonblocking_owner(registered, monkeypatch, action):
    app, wire = registered
    monkeypatch.setattr(inline, "_retry_store", {})
    generation = AsyncMock()
    queue = Mock(side_effect=lambda coro: coro.close())
    monkeypatch.setattr(inline, "_generate_and_edit_inline", generation)
    monkeypatch.setattr("app.utils.background_tasks.get_task_manager", lambda: SimpleNamespace(submit=queue))
    no_op = action in {"noop", "feedback_noop"}
    data = "noop" if action == "feedback_noop" else "inline_noop"
    if not no_op:
        token = inline._store_retry_params("sample", "formal", 7)
        if action == "expired":
            inline._retry_store[token]["ts"] -= inline._RETRY_TTL_S + 1
        data = f"inl_retry:{token}"
    target = (
        {"message": {"message_id": 51, "date": 1, "chat": {"id": 7, "type": "private"}}}
        if action == "feedback_noop"
        else {"inline_message_id": "inline-one"}
    )
    update = Update.de_json(
        {
            "update_id": 1,
            "callback_query": {
                "id": "click",
                "chat_instance": "fixture",
                **target,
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

    assert [name for name, _ in wire.calls] == ["answerCallbackQuery"] + ([] if no_op else ["editMessageText"])
    assert nonblocking, "Telegram acknowledgement must not block the update dispatcher"
    assert wire.calls[0][1]["callback_query_id"] == "click"
    if not no_op:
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


@pytest.mark.parametrize(
    ("telegram_lang", "expected", "tone"),
    [("en-US", "en", "friendly"), ("ru-RU", "ru", "formal"), ("uk-UA", "en", "sarcastic"), (None, "en", "friendly")],
)
async def test_selected_tone_uses_the_language_of_its_preview(registered, monkeypatch, telegram_lang, expected, tone):
    app, wire = registered
    jobs = []
    monkeypatch.setattr("app.utils.background_tasks.get_task_manager", lambda: SimpleNamespace(submit=jobs.append))
    monkeypatch.setattr(inline, "_GEN_PROGRESS_AFTER_S", 0)
    monkeypatch.setattr(inline, "get_inline_model", AsyncMock(return_value="fixture-model"))
    monkeypatch.setattr(inline, "get_global_setting", AsyncMock(return_value="off"))
    monkeypatch.setattr(inline, "store_inline_context", AsyncMock(return_value=False))
    monkeypatch.setattr(inline, "api_logger", Mock())
    monkeypatch.setattr(inline, "metrics_collector", AsyncMock())

    async def answer_after_progress(**_):
        async with asyncio.timeout(3):
            while not any(endpoint == "editMessageText" for endpoint, _ in wire.calls):
                await asyncio.sleep(0)
        return "4", [], "fixture-model"

    generate = AsyncMock(side_effect=answer_after_progress)
    monkeypatch.setattr(inline, "_generate_inline_answer", generate)
    user = {"id": 7, "is_bot": False, "first_name": "Fixture"}
    if telegram_lang is not None:
        user["language_code"] = telegram_lang

    async def dispatch(kind, **fields):
        update = Update.de_json({"update_id": 1, kind: {"from": user, "query": "2 + 2", **fields}}, app.bot)
        await app.process_update(update)

    await dispatch("inline_query", id="choose", offset="")
    [(method, preview)] = wire.calls
    assert method == "answerInlineQuery"
    title = next(card["title"] for card in preview["results"] if card["id"] == tone)
    assert title == t(f"inline.tone_{tone}", expected)
    await dispatch("chosen_inline_result", result_id=tone, inline_message_id="selected")
    [job] = jobs
    assert len(wire.calls) == 1
    await job

    assert [ep for ep, _ in wire.calls] == ["answerInlineQuery", "editMessageText", "editMessageText"]
    progress, final = wire.calls[1][1], wire.calls[2][1]
    assert progress["inline_message_id"] == final["inline_message_id"] == "selected"
    assert progress["text"] == t("inline.delayed", expected, bot_name="Fixture")
    assert final["text"].startswith(f"<b>{title}</b>") and final["text"].endswith("4")
    assert final["reply_markup"]["inline_keyboard"][0][0]["text"] == t("inline.btn_ask_more", expected)
    generate.assert_awaited_once()
    assert t(f"inline.tone_hint_{tone}", expected) in generate.await_args.kwargs["system_instruction"]
    assert generate.await_args.kwargs["user_id"] == 7


@pytest.mark.parametrize("case", ["code", "long-emphasis", "escape-at-cut", "emoji"])
async def test_issued_details_button_edits_one_balanced_card(registered, monkeypatch, case):
    app, wire = registered
    jobs = []
    code = "\n".join(['print("A & B")'] * 160)
    content, expected = {
        "code": (f"```python\n{code}\n```", code),
        "long-emphasis": ("**" + "ж" * 4100 + "**", "ж" * 3997 + "…"),
        "escape-at-cut": ("а" * 3995 + " & дальше", "а" * 3995 + " &…"),
        "emoji": ("🧪" * 4000, "🧪" * 4000),
    }[case]
    answer = f"<tldr>Кратко</tldr><details>{content}</details><sources>Источник</sources>"
    generate = AsyncMock(return_value=(answer, [], "fixture-model"))
    monkeypatch.setattr("app.utils.background_tasks.get_task_manager", lambda: SimpleNamespace(submit=jobs.append))
    monkeypatch.setattr(inline, "_inline_tabs_store", {})
    monkeypatch.setattr(inline, "_generate_inline_answer", generate)
    monkeypatch.setattr(inline, "get_inline_model", AsyncMock(return_value="fixture-model"))
    monkeypatch.setattr(inline, "get_global_setting", AsyncMock(return_value="on"))
    monkeypatch.setattr(inline, "store_inline_context", AsyncMock(return_value=False))
    monkeypatch.setattr(inline, "api_logger", Mock())
    monkeypatch.setattr(inline, "metrics_collector", AsyncMock())
    user = {"id": 7, "is_bot": False, "first_name": "Fixture", "language_code": "ru"}
    question = "Поясни пример"

    async def dispatch(serial, field, **values):
        update = Update.de_json({"update_id": serial, field: {"from": user, **values}}, app.bot)
        await app.process_update(update)

    await dispatch(1, "inline_query", id="choose", query=question, offset="")
    article = next(card for card in wire.calls[0][1]["results"] if card["id"] == "friendly")
    await dispatch(2, "chosen_inline_result", result_id=article["id"], query=question, inline_message_id="example")
    [job] = jobs
    await job
    issued = wire.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]
    assert issued["text"] == "📑 Подробнее"
    wire.release.set()
    await dispatch(
        3,
        "callback_query",
        id="open",
        chat_instance="fixture",
        inline_message_id="example",
        data=issued["callback_data"],
    )
    await app.stop()

    assert [name for name, _ in wire.calls] == [
        "answerInlineQuery",
        "editMessageText",
        "answerCallbackQuery",
        "editMessageText",
    ]
    generate.assert_awaited_once()
    card = wire.calls[-1][1]
    assert card["inline_message_id"] == "example" and card["parse_mode"] == "HTML"
    assert [button["text"] for button in card["reply_markup"]["inline_keyboard"][0]] == ["🔼 TL;DR", "🔗 Источники"]
    root = ElementTree.fromstring(f"<root>{card['text']}</root>")
    assert "".join(root.itertext()) == "📑 Подробнее\n\n" + expected
    assert root[0].tag == "b"
    if case == "code":
        rendered = root.find("pre/code")
        assert rendered is not None and rendered.get("class") == "language-python" and rendered.text == code
    if case == "long-emphasis":
        assert root[-1].tag == "b" and root[-1].text == "ж" * 3997 and root[-1].tail == "…"
